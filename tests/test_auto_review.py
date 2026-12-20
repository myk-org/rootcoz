"""Tests for failure signatures (v1/v2), auto-review, and reserved usernames.

Covers:
- Signature normalization (timestamps, UUIDs, pod names, HTTP headers, pointers)
- Anchor/v2 dual-write, resolution, cross-era matching, and empty-signature guards
- Legacy message/trace fallback (strictly pre-v2 only)
- find_matching_previous_analysis() storage query (human-only, child scoping)
- _auto_review_matching_failures() and auto-push behavior
- rootcoz* username reservation on public registration and admin creation
"""

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiosqlite
import httpx
import pytest
from starlette.testclient import TestClient

from rootcoz import main as main_mod
from rootcoz import storage
from rootcoz.config import Settings, clear_settings_cache
from rootcoz.engine.core import (
    _expand_group_to_analyses,
    compute_legacy_signature,
    compute_pre_slash_signature,
    compute_signature,
    get_failure_signature,
    get_legacy_signature,
    normalize_for_signature,
    normalize_pre_slash_for_signature,
)
from rootcoz.main import _push_scopes
from rootcoz.models import AnalysisDetail, FailedTest
from rootcoz.sources.base import CISourceResult
from rootcoz.storage import AI_SYSTEM_USERNAME, _copy_failure_ids
from rootcoz.token_tracking import (
    attach_failure_usage,
    failure_group_usage,
    record_ai_usage,
)
from tests.conftest import build_test_env

# Two runs of the same failure differing only in per-request HTTP header noise
# (normalized away by v2 rules, kept distinct by frozen anchor rules).
HEADER_NOISE_A = (
    "HTTPError 502 Bad Gateway\nDate: Sun, 31 May 2026 06:50:48 GMT\n"
    "Content-Length: 812\nX-Request-Id: 9c1f7d2e-1111-2222-3333-444455556666"
)
HEADER_NOISE_B = (
    "HTTPError 502 Bad Gateway\nDate: Mon, 02 Jan 2027 23:59:01 GMT\n"
    "Content-Length: 4096\nX-Request-Id: aaaaaaaa-bbbb-cccc-dddd-eeeeffff0000"
)


def _ft(msg: str, trace: str = "", name: str = "test_gateway") -> FailedTest:
    return FailedTest(test_name=name, error_message=msg, stack_trace=trace)


def _failure_a() -> FailedTest:
    return _ft(HEADER_NOISE_A, "await r")


def _failure_b() -> FailedTest:
    return _ft(HEADER_NOISE_B, "await r")


def _dual_row(failure: FailedTest) -> dict[str, str]:
    return {
        "error_signature": get_legacy_signature(failure),
        "error_signature_v2": get_failure_signature(failure),
    }


def _legacy_row(failure: FailedTest) -> dict[str, str]:
    return {"error_signature": get_legacy_signature(failure)}


@pytest.fixture
async def db(temp_db_path: Path):
    """Initialized SQLite DB with storage.DB_PATH patched for the whole test."""
    with patch.object(storage, "DB_PATH", temp_db_path):
        await storage.init_db()
        yield temp_db_path


async def _seed_history(
    db_path: Path,
    job_id: str = "prev-job",
    test_name: str = "test_a",
    *,
    job_name: str = "my-job",
    build_number: int = 100,
    error_message: str = "",
    error_signature: str = "sig-a",
    error_signature_v2: str | None = None,
    classification: str = "",
    pattern: str = "",
    child_job_name: str = "",
    child_build_number: int = 0,
    analyzed_at: str | None = None,
    review_username: str | None = "human-reviewer",
    review_child_build_number: int | None = None,
) -> None:
    """Insert a failure_history row and optional failure_reviews row."""
    cols = (
        "job_id, job_name, build_number, test_name, error_message, "
        "error_signature, error_signature_v2, classification, pattern, "
        "child_job_name, child_build_number"
    )
    vals: list = [
        job_id,
        job_name,
        build_number,
        test_name,
        error_message,
        error_signature,
        error_signature_v2,
        classification,
        pattern,
        child_job_name,
        child_build_number,
    ]
    if analyzed_at is not None:
        cols += ", analyzed_at"
        vals.append(analyzed_at)
    placeholders = ", ".join("?" for _ in vals)
    async with aiosqlite.connect(db_path) as conn:
        await conn.execute(
            f"INSERT INTO failure_history ({cols}) VALUES ({placeholders})", vals
        )
        if review_username is not None:
            rev_build = (
                child_build_number
                if review_child_build_number is None
                else review_child_build_number
            )
            await conn.execute(
                "INSERT INTO failure_reviews "
                "(job_id, test_name, child_job_name, child_build_number, reviewed, username) "
                "VALUES (?, ?, ?, ?, 1, ?)",
                (job_id, test_name, child_job_name, rev_build, review_username),
            )
        await conn.commit()


def _settings(**overrides) -> Settings:
    return Settings(**{k.lower(): v for k, v in build_test_env(**overrides).items()})


def _result_data(
    test_name: str = "test_a",
    error_signature: str = "sig-a",
    error: str = "err",
    classification: str = "INFRASTRUCTURE",
) -> dict:
    return {
        "job_name": "my-job",
        "build_number": 101,
        "failures": [
            {
                "test_name": test_name,
                "error": error,
                "error_signature": error_signature,
                "analysis": {"classification": classification},
            }
        ],
    }


def _mock_exporter() -> MagicMock:
    exporter = MagicMock()
    exporter.push = AsyncMock(return_value=MagicMock(details={"pushed": 1}))
    exporter.__enter__ = MagicMock(return_value=exporter)
    exporter.__exit__ = MagicMock(return_value=False)
    return exporter


def _usage_record(**overrides) -> dict:
    record = {
        "ai_provider": "claude",
        "ai_model": "opus",
        "call_type": "primary",
        "credential_source": "user",
        "input_tokens": 10,
        "output_tokens": 5,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "total_tokens": 15,
        "cost_usd": 0.01,
        "duration_ms": 100,
        "error_signature": "",
        "error_signature_v2": "",
        "child_job_name": "",
        "child_build_number": 0,
    }
    record.update(overrides)
    return record


@pytest.fixture
async def setup_test_db(temp_db_path: Path):
    """Initialised DB the auto-review paths read their history from."""
    with patch.object(storage, "DB_PATH", temp_db_path):
        await storage.init_db()
        yield temp_db_path


# ---------------------------------------------------------------------------
# Signature normalization & hashing (v1/v2)
# ---------------------------------------------------------------------------
class TestAutoPushScopes:
    """Scope traversal shared by auto-push and the AI-review gate."""

    def test_root_only(self):
        result_data = {"failures": [{"test_name": "a"}]}
        assert _push_scopes(result_data) == [(None, None)]

    def test_root_and_direct_child(self):
        result_data = {
            "failures": [{"test_name": "a"}],
            "child_job_analyses": [
                {
                    "job_name": "child-job",
                    "build_number": 7,
                    "failures": [{"test_name": "b"}],
                }
            ],
        }
        assert _push_scopes(result_data) == [
            (None, None),
            ("child-job", 7),
        ]

    def test_nested_grandchild_scope(self):
        """Failures under failed_children get their own scope.

        A parent with only nested failures gets no scope of its own; the
        grandchild with failures does.
        """
        result_data = {
            "failures": [],
            "child_job_analyses": [
                {
                    "job_name": "parent-job",
                    "build_number": 3,
                    "failures": [],
                    "failed_children": [
                        {
                            "job_name": "grandchild-job",
                            "build_number": 9,
                            "failures": [{"test_name": "c"}],
                        }
                    ],
                }
            ],
        }
        assert _push_scopes(result_data) == [("grandchild-job", 9)]

    def test_child_without_build_number_skipped(self):
        """The scoped context requires a build number — skip without one."""
        result_data = {
            "failures": [],
            "child_job_analyses": [
                {
                    "job_name": "no-build",
                    "build_number": 0,
                    "failures": [{"test_name": "a"}],
                },
                {
                    "job_name": "bad-build",
                    "build_number": "not-a-number",
                    "failures": [{"test_name": "b"}],
                },
            ],
        }
        assert _push_scopes(result_data) == []

    def test_duplicate_name_build_pair_deduplicated(self):
        """Two nodes sharing (job_name, build) export once, not twice."""
        result_data = {
            "failures": [],
            "child_job_analyses": [
                {
                    "job_name": "dup-job",
                    "build_number": 4,
                    "failures": [{"test_name": "a"}],
                    "failed_children": [
                        {
                            "job_name": "dup-job",
                            "build_number": 4,
                            "failures": [{"test_name": "b"}],
                        }
                    ],
                }
            ],
        }
        assert _push_scopes(result_data) == [("dup-job", 4)]

    def test_empty_name_skipped(self):
        result_data = {
            "failures": [],
            "child_job_analyses": [
                {
                    "job_name": "",
                    "build_number": 5,
                    "failures": [{"test_name": "a"}],
                }
            ],
        }
        assert _push_scopes(result_data) == []

    def test_unscopable_failure_child_reported(self):
        """Failure-bearing children that cannot be scoped are reported.

        The scoped export context requires a strictly positive integer
        build number — a child without one cannot be pushed, so the
        traversal must surface it instead of silently dropping its
        failures.
        """
        from rootcoz.main import _unscopable_failure_children

        result_data = {
            "failures": [{"test_name": "a"}],
            "child_job_analyses": [
                {
                    "job_name": "zero-build",
                    "build_number": 0,
                    "failures": [{"test_name": "b"}],
                }
            ],
        }
        assert _push_scopes(result_data) == [(None, None)]
        unscopable = _unscopable_failure_children(result_data)
        assert len(unscopable) == 1
        assert "zero-build" in unscopable[0]
        assert "build_number=0" in unscopable[0]

    def test_build0_child_without_failures_not_reported(self):
        """A child with no failures cannot be pushed anyway — not a blocker."""
        from rootcoz.main import _unscopable_failure_children

        result_data = {
            "failures": [{"test_name": "a"}],
            "child_job_analyses": [
                {
                    "job_name": "no-failures",
                    "build_number": 0,
                    "failures": [],
                }
            ],
        }
        assert _push_scopes(result_data) == [(None, None)]
        assert _unscopable_failure_children(result_data) == []


class TestSignatureNormalization:
    """Signature normalization collapses volatile noise without merging distinct errors."""

    @pytest.mark.parametrize(
        ("text", "absent", "expected"),
        [
            (
                "Error at 2026-05-31T06:50:48.123Z in module",
                ["2026-05-31T06:50:48.123Z"],
                ["<TIMESTAMP>"],
            ),
            (
                "Error at 2026-05-31T06:50:48+05:30 in module",
                ["2026-05-31T06:50:48+05:30"],
                ["<TIMESTAMP>"],
            ),
            (
                "Occurred on 2026-05-31 06:50:48.123 UTC",
                ["2026-05-31 06:50:48"],
                ["<TIMESTAMP>"],
            ),
            (
                "STEP: Waiting for VM @ 12/14/26 05:11:06.7",
                ["12/14/26 05:11:06.7"],
                ["STEP: Waiting for VM @ <TIMESTAMP>"],
            ),
            (
                "12/14/26 05:46:59.942: Timed out after 300.000s",
                ["12/14/26 05:46:59.942"],
                ["<TIMESTAMP>: Timed out after 300.000s"],
            ),
            (
                "[FAILED] at 12/14/26 05:11:06.",
                ["12/14/26 05:11:06"],
                ["[FAILED] at <TIMESTAMP>."],
            ),
            (
                "12/14/2026 05:11:06.7 and 2026/12/14 05:11:06.123456 failed",
                ["12/14/2026 05:11:06.7", "2026/12/14 05:11:06.123456"],
                ["<TIMESTAMP> and <TIMESTAMP> failed"],
            ),
            (
                "Leap day 02/29/24 05:11:06.1 passed validation",
                ["02/29/24 05:11:06.1"],
                ["Leap day <TIMESTAMP> passed validation"],
            ),
            ("Failed on May 31 2026", ["May 31 2026"], ["<DATE>"]),
            ("Failed on 31 May 2026", ["31 May 2026"], ["<DATE>"]),
            ("Date 2026-05-31 was the day", ["2026-05-31"], []),
            (
                "Proxy stamped Sun, 31 May 2026 06:50:48 GMT before failing",
                ["06:50:48"],
                ["<DATE>"],
            ),
            (
                "Pod fd18d967-0f31-4c8d-ab74-b8cf463aa04f crashed",
                ["fd18d967-0f31-4c8d-ab74-b8cf463aa04f"],
                ["<UUID>"],
            ),
            ("virt-launcher-7f8b9c failed", ["-7f8b9c"], ["-<SUFFIX>"]),
            ("Build #1234 failed", ["#1234"], ["#<BUILD>"]),
            ("See build/456 and run/789", ["build/456", "run/789"], []),
            (
                "HTTPError 502\nDate: Sun, 31 May 2026 06:50:48 GMT\nbody",
                ["06:50:48"],
                ["HTTPError 502\ndate: <HEADER>\nbody"],
            ),
            (
                "Content-Length: 812\nX-Request-Id: 9c1f7d2e-1111-2222-3333-444455556666\nStatus: 502",
                ["812", "9c1f7d2e"],
                ["content-length: <HEADER>\nx-request-id: <HEADER>\nStatus: 502"],
            ),
            (
                "X-Amzn-Trace-Id: Root=1-67891234-abcdef012345678912345678\nStatus: 500",
                ["67891234"],
                ["x-amzn-trace-id: <HEADER>"],
            ),
            (
                "java.lang.NullPointerException at 0x7f3c8a1b2c40 in main",
                ["0x7f3c8a1b2c40"],
                ["<PTR>"],
            ),
            (
                "object 7f3c8a1b2c40 freed unexpectedly",  # pragma: allowlist secret
                ["7f3c8a1b2c40"],  # pragma: allowlist secret
                ["<HEX>"],
            ),
            (
                "Error at 2026-01-15T12:00:00Z on pod my-pod-abc123 uuid=fd18d967-0f31-4c8d-ab74-b8cf463aa04f build #42",
                ["2026-01-15T12:00:00Z", "fd18d967-0f31-4c8d-ab74-b8cf463aa04f", "#42"],
                ["<TIMESTAMP>", "<UUID>", "#<BUILD>"],
            ),
        ],
    )
    def test_strips_volatile_tokens(self, text, absent, expected):
        result = normalize_for_signature(text)
        for token in absent:
            assert token not in result
        for token in expected:
            assert token in result

    @pytest.mark.parametrize(
        "text",
        [
            "ratio 12/14/26 items",
            "/var/log/12/14/26 05:11:06 error",
            "path/12/14/26 05:11:06 error",
            "id12/14/26 05:11:06 error",
            "12/14/26 05:11:06abc error",
            "12/14/26 05:11:06/extra error",
            "12/14/26 05:11:06.7.8 error",
            "12/14/26 05:11:06.log not found",
            "12/14/26 05:11:06.7.log not found",
            "13/14/26 05:11:06 invalid month",
            "00/14/26 05:11:06 zero month",
            "12/32/26 05:11:06 invalid day",
            "02/30/26 05:11:06 impossible feb 30",
            "02/29/25 05:11:06 non-leap feb 29",
            "04/31/26 05:11:06 impossible apr 31",
            "2025/02/29 05:11:06 non-leap yyyy feb 29",
            "12/14/26 24:00:00 invalid hour",
            "12/14/26 05:60:00 invalid minute",
            "12/14/26 05:11:60 invalid second",
            "12/14/26 05:11 missing seconds",
            "12/14/26\n05:11:06 split across lines",
        ],
    )
    def test_leaves_non_timestamp_slash_strings_unchanged(self, text):
        assert normalize_for_signature(text) == text

    def test_preserves_stable_text_and_normalizes_header_case(self):
        code = "NullPointerException at com.example.MyClass.method(MyClass.java:42)"
        assert normalize_for_signature(code) == code
        assert (
            normalize_for_signature("deadbeef cafe 0x1f failed")
            == "deadbeef cafe 0x1f failed"
        )

        lower = normalize_for_signature("content-length: 812\nStatus: 502")
        mixed = normalize_for_signature("Content-Length: 4096\nStatus: 502")
        assert lower == mixed == "content-length: <HEADER>\nStatus: 502"

    @pytest.mark.parametrize(
        ("f1", "f2", "same"),
        [
            (
                _ft(
                    "Error at 2026-05-31T06:50:48Z in pod",
                    "Exception at 2026-05-31T06:50:48Z\n  at main()",
                    "t",
                ),
                _ft(
                    "Error at 2026-06-15T12:00:00Z in pod",
                    "Exception at 2026-06-15T12:00:00Z\n  at main()",
                    "t",
                ),
                True,
            ),
            (
                _ft("Pod fd18d967-0f31-4c8d-ab74-b8cf463aa04f crashed", "trace", "t"),
                _ft("Pod 11111111-2222-3333-4444-555555555555 crashed", "trace", "t"),
                True,
            ),
            (_failure_a(), _failure_b(), True),
            (
                _ft(
                    "Timed out after 300.000s",
                    "STEP: Waiting for VM @ 12/14/26 05:11:06.7\n  at spec.go:42",
                    "test_ginkgo",
                ),
                _ft(
                    "Timed out after 300.000s",
                    "STEP: Waiting for VM @ 12/14/26 05:46:59.942\n  at spec.go:42",
                    "test_ginkgo",
                ),
                True,
            ),
            (
                _ft(
                    "Timed out after 300.000s",
                    "STEP: Waiting for VM @ 12/14/26 05:11:06\n  at spec.go:42",
                    "test_ginkgo",
                ),
                _ft(
                    "Timed out after 300.000s",
                    "STEP: Waiting for VM @ 12/14/26 05:46:59\n  at spec.go:42",
                    "test_ginkgo",
                ),
                True,
            ),
            (
                _ft(
                    "Segfault at 0x7f3c8a1b2c40 (object 7f3c8a1b2c40)",
                    "frame 0x7f3c8a1b99f0",
                    "test_native",
                ),
                _ft(
                    "Segfault at 0x55d1a0c0d123 (object 55d1a0c0d123)",
                    "frame 0x55d1a0c0d432",
                    "test_native",
                ),
                True,
            ),
            (
                _ft("NullPointerException", "at main()", "t"),
                _ft("TimeoutException", "at main()", "t"),
                False,
            ),
            (
                _ft("Segfault at 0x7f3c8a1b2c40", "frame", "test_native"),
                _ft("NullPointerException", "frame", "test_native"),
                False,
            ),
        ],
    )
    def test_get_failure_signature_equality_and_sha256(self, f1, f2, same):
        sig1, sig2 = get_failure_signature(f1), get_failure_signature(f2)
        assert len(sig1) == 64
        int(sig1, 16)
        assert (sig1 == sig2) is same

    def test_v2_and_frozen_anchor_diverge_on_v2_noise_only(self):
        assert compute_signature(HEADER_NOISE_A, "await r") == compute_signature(
            HEADER_NOISE_B, "await r"
        )
        assert compute_legacy_signature(
            HEADER_NOISE_A, "await r"
        ) != compute_legacy_signature(HEADER_NOISE_B, "await r")
        assert get_legacy_signature(_failure_a()) == get_legacy_signature(_failure_a())
        assert get_legacy_signature(
            _ft("Error on pod my-pod-abc123 build/123")
        ) == get_legacy_signature(_ft("Error on pod my-pod-def456 build/456"))
        # Slash timestamps are a v2 rule: frozen legacy anchors stay distinct.
        assert compute_signature(
            "Timed out", "12/14/26 05:11:06.7 at spec.go:42"
        ) == compute_signature("Timed out", "12/14/26 05:46:59.942 at spec.go:42")
        assert compute_legacy_signature(
            "Timed out", "12/14/26 05:11:06.7 at spec.go:42"
        ) != compute_legacy_signature(
            "Timed out", "12/14/26 05:46:59.942 at spec.go:42"
        )
        # Console-only pre-slash normalization keeps slash timestamps intact
        # while still scrubbing pre-#799 v2 tokens (e.g. commit SHAs).
        console = "STEP: Waiting @ 12/14/26 05:11:06.7 commit 7f3c8a1b2c40deadbeef"
        pre_slash_console = normalize_pre_slash_for_signature(console)
        assert "12/14/26 05:11:06.7" in pre_slash_console
        assert "<HEX>" in pre_slash_console
        assert "12/14/26 05:11:06.7" not in normalize_for_signature(console)


# ---------------------------------------------------------------------------
# Signature resolution, matching & legacy message/trace fallback
# ---------------------------------------------------------------------------
class TestSignatureResolutionAndFallback:
    """Resolution, hash matching, and pre-v2-only message/trace fallback."""

    def test_resolve_signature_and_signature_hashes(self):
        fa = _failure_a()
        assert storage.resolve_signature(_dual_row(fa)) == get_failure_signature(fa)
        assert storage.resolve_signature(_legacy_row(fa)) == get_legacy_signature(fa)
        assert storage.resolve_signature({"error_signature_v2": "v2-only"}) == "v2-only"
        assert storage.signature_hashes(
            {"error_signature": "a", "error_signature_v2": None}
        ) == ["a"]
        assert storage.signature_hashes({}) == []

    @pytest.mark.parametrize(
        ("left", "right", "expected"),
        [
            (_legacy_row(_failure_a()), _dual_row(_failure_a()), True),
            (_legacy_row(_failure_a()), _legacy_row(_failure_a()), True),
            (
                {"error_signature_v2": get_failure_signature(_failure_b())},
                _dual_row(_failure_b()),
                True,
            ),
            (
                _legacy_row(_failure_a()),
                _dual_row(_ft("NullPointerException", name="other")),
                False,
            ),
            ({}, {"error_signature": "a"}, False),
        ],
    )
    def test_signatures_match(self, left, right, expected):
        assert storage.signatures_match(left, right) is expected

    @pytest.mark.parametrize(
        ("prev_failure", "curr_failure", "prev_has_message", "expected_fallback"),
        [
            (_failure_a(), _failure_b(), True, True),
            (
                _ft(
                    "AssertionError: expected 3 rows in report, got 4",
                    "await response.json()",
                ),
                _ft(
                    "AssertionError: expected 3 rows in report, got 4",
                    "await response.text()",
                ),
                True,
                True,
            ),
            (
                _ft("AssertionError: expected 3 rows in report, got 4"),
                _ft("AssertionError: expected 5 rows in report, got 6"),
                True,
                False,
            ),
            (_failure_a(), _ft("NullPointerException at Frame.java:12"), True, False),
            (_failure_a(), _failure_b(), False, False),
        ],
    )
    def test_legacy_message_fallback_cases(
        self, prev_failure, curr_failure, prev_has_message, expected_fallback
    ):
        previous = _legacy_row(prev_failure)
        if prev_has_message:
            previous = previous | {"error_message": prev_failure.error_message}
        current = _dual_row(curr_failure) | {"error": curr_failure.error_message}
        assert not storage.signatures_match(previous, current)
        assert storage.previous_analysis_matches(previous, current) is expected_fallback

    def test_message_fallback_stops_at_first_v2_hash(self):
        """A row with error_signature_v2 was compared under v2 rules and must not fall back."""
        earlier = _ft(
            "AssertionError: expected 3 rows in report, got 4", "await response.json()"
        )
        later = _ft(
            "AssertionError: expected 3 rows in report, got 4", "await response.text()"
        )
        current = _dual_row(later) | {"error": later.error_message}
        assert get_legacy_signature(earlier) != get_legacy_signature(later)

        prev_v2 = _dual_row(earlier) | {"error_message": earlier.error_message}
        assert not storage.signatures_match(prev_v2, current)
        assert not storage.previous_analysis_matches(prev_v2, current)

        prev_legacy = _legacy_row(earlier) | {"error_message": earlier.error_message}
        assert storage.previous_analysis_matches(prev_legacy, current)

    @pytest.mark.parametrize(
        ("prev_trace", "curr_trace", "expected"),
        [
            ("  at Frame.java:12", "  at Frame.java:12", True),
            (
                "  at Frame.java:12  (0x7f3c9a10)",
                "  at Frame.java:12  (0x118ab430)",
                True,
            ),
            ("  at Frame.java:12", "  at Other.java:99", False),
        ],
    )
    def test_trace_only_failures_reach_fallback(self, prev_trace, curr_trace, expected):
        earlier, later = _ft("", prev_trace), _ft("", curr_trace)
        history = _legacy_row(earlier) | {"error_message": earlier.stack_trace}
        current = {
            "error": "",
            "stack_trace": later.stack_trace,
            "error_signature": get_legacy_signature(later),
        }
        assert storage.failure_error_text(current) == later.stack_trace
        assert storage.previous_analysis_matches(history, current) is expected


# ---------------------------------------------------------------------------
# v2 schema, dual-write, cross-era search & empty-signature guards
# ---------------------------------------------------------------------------
class TestSignatureV2StorageAndDualWrite:
    """Schema migration, dual-writing, cross-era reads, grouping, and empty guards."""

    async def test_v2_columns_indexes_and_idempotent_migration(self, db: Path):
        await storage.init_db()
        async with aiosqlite.connect(db) as conn:
            for table in ("comments", "failure_history", "ai_token_usage"):
                cursor = await conn.execute(f"PRAGMA table_info({table})")
                cols = {row[1] for row in await cursor.fetchall()}
                assert {"error_signature", "error_signature_v2"} <= cols, table
            cursor = await conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
            indexes = {row[0] for row in await cursor.fetchall()}
        assert {
            "idx_comments_error_signature_v2",
            "idx_fh_error_signature_v2",
        } <= indexes

    async def test_existing_row_keeps_stored_anchor_on_migration(
        self, temp_db_path: Path
    ):
        async with aiosqlite.connect(temp_db_path) as conn:
            await conn.execute(
                "CREATE TABLE failure_history (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " job_id TEXT NOT NULL, job_name TEXT NOT NULL, build_number INTEGER,"
                " test_name TEXT NOT NULL, error_message TEXT NOT NULL DEFAULT '',"
                " error_signature TEXT NOT NULL DEFAULT '',"
                " classification TEXT NOT NULL DEFAULT '', pattern TEXT NOT NULL DEFAULT '',"
                " child_job_name TEXT NOT NULL DEFAULT '',"
                " child_build_number INTEGER NOT NULL DEFAULT 0,"
                " analyzed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
            )
            await conn.execute(
                "INSERT INTO failure_history (job_id, job_name, build_number, test_name,"
                " error_signature) VALUES ('old', 'my-job', 1, 'test_x', 'anchor-only')"
            )
            await conn.execute(
                "CREATE TABLE _migrations_applied (key TEXT PRIMARY KEY,"
                " applied_at TIMESTAMP)"
            )
            await conn.execute(
                "INSERT INTO _migrations_applied (key)"
                " VALUES ('recompute_normalized_signatures_v1')"
            )
            await conn.commit()

        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            async with aiosqlite.connect(temp_db_path) as conn:
                cursor = await conn.execute(
                    "SELECT error_signature, error_signature_v2 FROM failure_history"
                )
                assert [tuple(r) for r in await cursor.fetchall()] == [
                    ("anchor-only", None)
                ]

    async def test_slash_timestamp_historical_matching_without_rewriting_rows(
        self, db: Path
    ):
        ginkgo_prev_a = _ft(
            "Timed out after 300.000s",
            "STEP: Waiting for VM @ 12/14/26 05:11:06.7\n  at spec.go:42",
            "test_ginkgo_vm_a",
        )
        # Second failure in the same job & scope differing only by slash timestamp:
        # must keep its own archived group, usage, and override isolation.
        ginkgo_prev_b = _ft(
            "Timed out after 300.000s",
            "STEP: Waiting for VM @ 12/14/26 05:46:59.942\n  at spec.go:42",
            "test_ginkgo_vm_b",
        )
        # Rule-interaction case: ISO timestamp directly precedes slash timestamp.
        ginkgo_concat = _ft(
            "2026-12-14T05:00:00Z12/14/26 05:11:06.7 concatenated error",
            "at concat.go:1",
            "test_ginkgo_concat",
        )
        # Collision case: #13/14/26 (invalid month) and #12/14/26 shared the
        # exact same pre-#799 v2 hash (#<BUILD>/14/26 05:11:06). Only the valid
        # timestamp row may match a post-fix valid-timestamp rerun.
        invalid_build_date = _ft(
            "Failed #13/14/26 05:11:06",
            "at build.go:1",
            "test_build_date_invalid",
        )
        valid_build_date = _ft(
            "Failed #12/14/26 05:11:06",
            "at build.go:1",
            "test_build_date_valid",
        )
        ginkgo_child = _ft(
            "Child failure",
            "12/14/26 05:12:00 at child.go:9",
            "test_child_ginkgo",
        )
        pre_v2_failure = _ft(
            "Pre-v2 failure 12/14/26 05:10:00.1",
            "12/14/26 05:10:00.1 at legacy.go:1",
            "test_legacy_ginkgo",
        )

        old_v2_a = compute_pre_slash_signature(
            ginkgo_prev_a.error_message, ginkgo_prev_a.stack_trace
        )
        old_v2_b = compute_pre_slash_signature(
            ginkgo_prev_b.error_message, ginkgo_prev_b.stack_trace
        )
        old_v2_concat = compute_pre_slash_signature(
            ginkgo_concat.error_message, ginkgo_concat.stack_trace
        )
        old_v2_invalid = compute_pre_slash_signature(
            invalid_build_date.error_message, invalid_build_date.stack_trace
        )
        old_v2_valid = compute_pre_slash_signature(
            valid_build_date.error_message, valid_build_date.stack_trace
        )
        old_v2_child = compute_pre_slash_signature(
            ginkgo_child.error_message, ginkgo_child.stack_trace
        )
        assert old_v2_a != old_v2_b
        assert old_v2_invalid == old_v2_valid

        anchor_a = get_legacy_signature(ginkgo_prev_a)
        anchor_b = get_legacy_signature(ginkgo_prev_b)
        anchor_concat = get_legacy_signature(ginkgo_concat)
        anchor_invalid = get_legacy_signature(invalid_build_date)
        anchor_valid = get_legacy_signature(valid_build_date)
        anchor_child = get_legacy_signature(ginkgo_child)
        pre_v2_anchor = get_legacy_signature(pre_v2_failure)

        payload_affected = {
            "job_name": "my-job",
            "build_number": 100,
            "failures": [
                {
                    "test_name": ginkgo_prev_a.test_name,
                    "error": ginkgo_prev_a.error_message,
                    "stack_trace": ginkgo_prev_a.stack_trace,
                    "error_signature": anchor_a,
                    "error_signature_v2": old_v2_a,
                    "analysis": {"classification": "PRODUCT BUG", "pattern": "NEW"},
                },
                {
                    "test_name": ginkgo_prev_b.test_name,
                    "error": ginkgo_prev_b.error_message,
                    "stack_trace": ginkgo_prev_b.stack_trace,
                    "error_signature": anchor_b,
                    "error_signature_v2": old_v2_b,
                    "analysis": {"classification": "PRODUCT BUG", "pattern": "NEW"},
                },
                {
                    "test_name": ginkgo_concat.test_name,
                    "error": ginkgo_concat.error_message,
                    "stack_trace": ginkgo_concat.stack_trace,
                    "error_signature": anchor_concat,
                    "error_signature_v2": old_v2_concat,
                    "analysis": {"classification": "CODE ISSUE", "pattern": "NEW"},
                },
                {
                    "test_name": invalid_build_date.test_name,
                    "error": invalid_build_date.error_message,
                    "stack_trace": invalid_build_date.stack_trace,
                    "error_signature": anchor_invalid,
                    "error_signature_v2": old_v2_invalid,
                    "analysis": {"classification": "CODE ISSUE", "pattern": "NEW"},
                },
                {
                    "test_name": valid_build_date.test_name,
                    "error": valid_build_date.error_message,
                    "stack_trace": valid_build_date.stack_trace,
                    "error_signature": anchor_valid,
                    "error_signature_v2": old_v2_valid,
                    "analysis": {"classification": "CODE ISSUE", "pattern": "NEW"},
                },
            ],
            "child_job_analyses": [
                {
                    "job_name": "child-job",
                    "build_number": 7,
                    "failures": [
                        {
                            "test_name": ginkgo_child.test_name,
                            "error": ginkgo_child.error_message,
                            "stack_trace": ginkgo_child.stack_trace,
                            "error_signature": anchor_child,
                            "error_signature_v2": old_v2_child,
                            "analysis": {"classification": "CODE ISSUE"},
                        }
                    ],
                }
            ],
        }

        async with aiosqlite.connect(db) as conn:
            await conn.execute(
                "INSERT INTO results (job_id, status, result_json) VALUES (?, 'completed', ?)",
                ("job-pre799", json.dumps(payload_affected)),
            )
            for tname, anc, ov2 in (
                (ginkgo_prev_a.test_name, anchor_a, old_v2_a),
                (ginkgo_concat.test_name, anchor_concat, old_v2_concat),
                (invalid_build_date.test_name, anchor_invalid, old_v2_invalid),
            ):
                await conn.execute(
                    "INSERT INTO test_classifications "
                    "(job_id, test_name, job_name, parent_job_name, child_build_number, "
                    "classification, created_by, error_signature, error_signature_v2) "
                    "VALUES ('job-pre799', ?, '', 'my-job', 0, 'PRODUCT BUG', 'alice', ?, ?)",
                    (tname, anc, ov2),
                )
            await conn.execute(
                "INSERT INTO test_classifications "
                "(job_id, test_name, job_name, parent_job_name, child_build_number, "
                "classification, created_by, error_signature, error_signature_v2) "
                "VALUES ('job-pre799', ?, 'child-job', 'my-job', 7, 'PRODUCT BUG', 'alice', ?, ?)",
                (ginkgo_child.test_name, anchor_child, old_v2_child),
            )
            await conn.commit()

        for f, anc, ov2, cj, cb in (
            (ginkgo_prev_a, anchor_a, old_v2_a, "", 0),
            (ginkgo_prev_b, anchor_b, old_v2_b, "", 0),
            (ginkgo_concat, anchor_concat, old_v2_concat, "", 0),
            (invalid_build_date, anchor_invalid, old_v2_invalid, "", 0),
            (valid_build_date, anchor_valid, old_v2_valid, "", 0),
            (ginkgo_child, anchor_child, old_v2_child, "child-job", 7),
        ):
            await _seed_history(
                db,
                "job-pre799",
                f.test_name,
                error_message=f.error_message,
                error_signature=anc,
                error_signature_v2=ov2,
                child_job_name=cj,
                child_build_number=cb,
            )

        await storage.record_token_usage(
            "job-pre799",
            ai_provider="claude",
            ai_model="opus",
            call_type="primary",
            input_tokens=10,
            output_tokens=5,
            error_signature=anchor_a,
            error_signature_v2=old_v2_a,
        )
        await storage.record_token_usage(
            "job-pre799",
            ai_provider="claude",
            ai_model="opus",
            call_type="primary",
            input_tokens=20,
            output_tokens=8,
            error_signature=anchor_b,
            error_signature_v2=old_v2_b,
        )

        # 1. Archived report preserves distinct per-failure token usage AND
        #    overriding one card does NOT spill onto the sibling card.
        loaded = await storage.get_result("job-pre799")
        assert loaded is not None
        by_test = {f["test_name"]: f for f in loaded["result"]["failures"]}
        assert (
            by_test[ginkgo_prev_a.test_name]["token_usage"]["total_input_tokens"] == 10
        )
        assert (
            by_test[ginkgo_prev_b.test_name]["token_usage"]["total_input_tokens"] == 20
        )
        affected = await storage.override_classification(
            job_id="job-pre799",
            test_name=ginkgo_prev_a.test_name,
            classification="INFRASTRUCTURE",
            username="bob",
        )
        assert affected == [ginkgo_prev_a.test_name]

        # 2. Immediate carry-forward across the deploy boundary (zero migration):
        #    works for parent, concatenated ISO+slash, and child-job failures,
        #    while refusing to match the #13/14/26 invalid-date collision row.
        ginkgo_post = _ft(
            "Timed out after 300.000s",
            "STEP: Waiting for VM @ 12/14/26 06:01:02.333\n  at spec.go:42",
            ginkgo_prev_a.test_name,
        )
        concat_post = _ft(
            "2026-12-15T08:00:00Z12/15/26 09:00:00.5 concatenated error",
            "at concat.go:1",
            ginkgo_concat.test_name,
        )
        child_post = _ft(
            "Child failure",
            "12/15/26 09:30:00 at child.go:9",
            ginkgo_child.test_name,
        )
        valid_rerun_for_invalid_test = _ft(
            "Failed #12/15/26 09:00:00",
            "at build.go:1",
            invalid_build_date.test_name,
        )
        carried = await storage.carry_forward_user_overrides(
            "job-post799",
            {
                "job_name": "my-job",
                "build_number": 101,
                "failures": [
                    _dual_row(f)
                    | {
                        "test_name": f.test_name,
                        "error": f.error_message,
                        "stack_trace": f.stack_trace,
                    }
                    for f in (ginkgo_post, concat_post, valid_rerun_for_invalid_test)
                ],
                "child_job_analyses": [
                    {
                        "job_name": "child-job",
                        "build_number": 8,
                        "failures": [
                            _dual_row(child_post)
                            | {
                                "test_name": child_post.test_name,
                                "error": child_post.error_message,
                                "stack_trace": child_post.stack_trace,
                            }
                        ],
                    }
                ],
            },
        )
        # ginkgo_post + concat_post + child_post carry forward; invalid_build_date does NOT.
        assert carried == 3
        async with aiosqlite.connect(db) as conn:
            carried_tests = {
                r[0]
                for r in await (
                    await conn.execute(
                        "SELECT test_name FROM test_classifications "
                        "WHERE job_id = 'job-post799' AND is_carried_forward = 1"
                    )
                ).fetchall()
            }
        assert carried_tests == {
            ginkgo_prev_a.test_name,
            ginkgo_concat.test_name,
            ginkgo_child.test_name,
        }

        # 3. Pre-v2 row still matches via previous_analysis_matches message fallback.
        rerun_legacy = _ft(
            "Pre-v2 failure 12/14/26 05:59:59.9",
            "12/14/26 05:59:59.9 at legacy.go:1",
            "test_legacy_ginkgo",
        )
        assert storage.previous_analysis_matches(
            {
                "error_signature": pre_v2_anchor,
                "error_signature_v2": None,
                "error_message": pre_v2_failure.error_message,
            },
            _dual_row(rerun_legacy) | {"error": rerun_legacy.error_message},
        )

        # 4. Malformed historical payload (non-list failures) degrades cleanly
        #    without aborting lookups, and pre-indexed result_cache stores O(1)
        #    (test_name, child_job_name) buckets.
        async with aiosqlite.connect(db) as conn:
            await conn.execute(
                "INSERT INTO results (job_id, status, result_json) "
                "VALUES ('job-bad-shape', 'completed', ?)",
                (json.dumps({"failures": 1, "child_job_analyses": 2}),),
            )
            await conn.commit()
        cache: dict[str, storage.HistoricalFailureIndex | None] = {}
        assert (
            await storage.resolve_historical_v2_signatures(
                "job-bad-shape",
                ginkgo_prev_a.test_name,
                stored_sigs=({"error_signature_v2": old_v2_a},),
                result_cache=cache,
            )
            == []
        )
        assert await storage.resolve_historical_v2_signatures(
            "job-pre799",
            ginkgo_prev_a.test_name,
            stored_sigs=(
                {"error_signature": anchor_a, "error_signature_v2": old_v2_a},
            ),
            result_cache=cache,
        ) == [get_failure_signature(ginkgo_prev_a)]
        assert (ginkgo_prev_a.test_name, "") in (cache["job-pre799"] or {})

        # 5. Unsigned legacy wildcard child override spanning two child builds
        #    that shared old_v2 (#12/14/26 + hex1 vs #13/14/26 + hex2) must
        #    fail closed so the unchanged sibling vetoes partial carry-forward.
        wc_valid = _ft(
            "Failed #12/14/26 05:11:06 111111111111", "at w.go:1", "test_wc_ambig"
        )
        wc_invalid = _ft(
            "Failed #13/14/26 05:11:06 222222222222", "at w.go:1", "test_wc_ambig"
        )
        wc_old_v2 = compute_pre_slash_signature(
            wc_valid.error_message, wc_valid.stack_trace
        )
        assert wc_old_v2 == compute_pre_slash_signature(
            wc_invalid.error_message, wc_invalid.stack_trace
        )
        wc_anchor_valid = get_legacy_signature(wc_valid)
        wc_anchor_invalid = get_legacy_signature(wc_invalid)
        assert wc_anchor_valid != wc_anchor_invalid

        wc_payload = {
            "job_name": "my-job",
            "build_number": 200,
            "failures": [],
            "child_job_analyses": [
                {
                    "job_name": "wc-child",
                    "build_number": 1,
                    "failures": [
                        {
                            "test_name": "test_wc_ambig",
                            "error": wc_valid.error_message,
                            "stack_trace": wc_valid.stack_trace,
                            "error_signature": wc_anchor_valid,
                            "error_signature_v2": wc_old_v2,
                        }
                    ],
                },
                {
                    "job_name": "wc-child",
                    "build_number": 2,
                    "failures": [
                        {
                            "test_name": "test_wc_ambig",
                            "error": wc_invalid.error_message,
                            "stack_trace": wc_invalid.stack_trace,
                            "error_signature": wc_anchor_invalid,
                            "error_signature_v2": wc_old_v2,
                        }
                    ],
                },
            ],
        }
        async with aiosqlite.connect(db) as conn:
            await conn.execute(
                "INSERT INTO results (job_id, status, result_json) "
                "VALUES ('job-wc-old', 'completed', ?)",
                (json.dumps(wc_payload),),
            )
            await conn.execute(
                "INSERT INTO test_classifications "
                "(job_id, test_name, job_name, parent_job_name, child_build_number, "
                "classification, created_by, error_signature, error_signature_v2) "
                "VALUES ('job-wc-old', 'test_wc_ambig', 'wc-child', 'my-job', 0, "
                "'PRODUCT BUG', 'alice', '', NULL)"
            )
            await conn.commit()
        for f, anc, cb in (
            (wc_valid, wc_anchor_valid, 1),
            (wc_invalid, wc_anchor_invalid, 2),
        ):
            await _seed_history(
                db,
                "job-wc-old",
                "test_wc_ambig",
                error_message=f.error_message,
                error_signature=anc,
                error_signature_v2=wc_old_v2,
                child_job_name="wc-child",
                child_build_number=cb,
                review_username=None,
            )
        wc_rerun = _ft(
            "Failed #12/15/26 09:00:00 333333333333", "at w.go:1", "test_wc_ambig"
        )
        assert (
            await storage.carry_forward_user_overrides(
                "job-wc-new",
                {
                    "job_name": "my-job",
                    "build_number": 201,
                    "failures": [],
                    "child_job_analyses": [
                        {
                            "job_name": "wc-child",
                            "build_number": 3,
                            "failures": [
                                _dual_row(wc_rerun)
                                | {
                                    "test_name": "test_wc_ambig",
                                    "error": wc_rerun.error_message,
                                    "stack_trace": wc_rerun.stack_trace,
                                }
                            ],
                        }
                    ],
                },
            )
            == 0
        )

        # 6. Wildcard override across builds sharing (old_v2, anchor) where one
        #    build is missing from the stored payload (or payload lacks anchor)
        #    must fail closed; and a multi-build wildcard hashes each payload
        #    entry at most once (zero recomputations on a warm cache hit).
        shared_valid = _ft(
            "Failed #12/14/26 05:11:06", "at shared.go:1", "test_wc_shared"
        )
        shared_old_v2 = compute_pre_slash_signature(
            shared_valid.error_message, shared_valid.stack_trace
        )
        shared_anchor = get_legacy_signature(shared_valid)
        missing_build_payload = {
            "job_name": "my-job",
            "build_number": 210,
            "failures": [],
            "child_job_analyses": [
                {
                    "job_name": "wc-miss",
                    "build_number": 1,
                    "failures": [
                        {
                            "test_name": "test_wc_shared",
                            "error": shared_valid.error_message,
                            "stack_trace": shared_valid.stack_trace,
                            "error_signature": shared_anchor,
                            "error_signature_v2": shared_old_v2,
                        }
                    ],
                },
                # Build #2 has non-list failures (skipped) -> missing from index!
                {
                    "job_name": "wc-miss",
                    "build_number": 2,
                    "failures": 1,
                },
                # Build #3 has empty anchor -> must NOT satisfy an anchored source!
                {
                    "job_name": "wc-no-anchor",
                    "build_number": 3,
                    "failures": [
                        {
                            "test_name": "test_wc_shared",
                            "error": shared_valid.error_message,
                            "stack_trace": shared_valid.stack_trace,
                            "error_signature": "",
                            "error_signature_v2": shared_old_v2,
                        }
                    ],
                },
            ],
        }
        multi_build_payload = {
            "job_name": "my-job",
            "build_number": 211,
            "failures": [],
            "child_job_analyses": [
                {
                    "job_name": "wc-multi",
                    "build_number": b,
                    "failures": [
                        {
                            "test_name": "test_wc_shared",
                            "error": shared_valid.error_message,
                            "stack_trace": shared_valid.stack_trace,
                            "error_signature": shared_anchor,
                            "error_signature_v2": shared_old_v2,
                        }
                    ],
                }
                for b in range(1, 6)
            ],
        }
        async with aiosqlite.connect(db) as conn:
            await conn.execute(
                "INSERT INTO results (job_id, status, result_json) "
                "VALUES ('job-wc-miss', 'completed', ?)",
                (json.dumps(missing_build_payload),),
            )
            await conn.execute(
                "INSERT INTO results (job_id, status, result_json) "
                "VALUES ('job-wc-multi', 'completed', ?)",
                (json.dumps(multi_build_payload),),
            )
            await conn.commit()

        # Build #2 missing -> vetoed even though Build #1 shares (old_v2, anchor).
        assert (
            await storage.resolve_historical_v2_signatures(
                "job-wc-miss",
                "test_wc_shared",
                child_job_name="wc-miss",
                child_build_number=0,
                stored_sigs=(
                    {
                        "error_signature": shared_anchor,
                        "error_signature_v2": shared_old_v2,
                        "child_build_number": 1,
                    },
                    {
                        "error_signature": shared_anchor,
                        "error_signature_v2": shared_old_v2,
                        "child_build_number": 2,
                    },
                ),
            )
            == []
        )
        # Anchorless payload entry must not satisfy a source carrying an anchor.
        assert (
            await storage.resolve_historical_v2_signatures(
                "job-wc-miss",
                "test_wc_shared",
                child_job_name="wc-no-anchor",
                child_build_number=3,
                stored_sigs=(
                    {
                        "error_signature": shared_anchor,
                        "error_signature_v2": shared_old_v2,
                        "child_build_number": 3,
                    },
                ),
            )
            == []
        )

        # 5 wildcard builds with repeated signatures compute hashes once per
        # payload entry (5 total, never N^2=25) and 0 times on a warm cache hit.
        multi_cache: dict[str, storage.HistoricalFailureIndex | None] = {}
        multi_sources = tuple(
            {
                "error_signature": shared_anchor,
                "error_signature_v2": shared_old_v2,
                "child_build_number": b,
            }
            for b in range(1, 6)
        )
        with patch(
            "rootcoz.engine.core.compute_signature", wraps=compute_signature
        ) as spy_sig:
            expected_shared_v2 = get_failure_signature(shared_valid)
            spy_sig.reset_mock()
            assert await storage.resolve_historical_v2_signatures(
                "job-wc-multi",
                "test_wc_shared",
                child_job_name="wc-multi",
                child_build_number=0,
                stored_sigs=multi_sources,
                result_cache=multi_cache,
            ) == [expected_shared_v2]
            assert spy_sig.call_count == 5
            # Warm cache hit performs zero additional signature computations.
            assert await storage.resolve_historical_v2_signatures(
                "job-wc-multi",
                "test_wc_shared",
                child_job_name="wc-multi",
                child_build_number=0,
                stored_sigs=multi_sources,
                result_cache=multi_cache,
            ) == [expected_shared_v2]
            assert spy_sig.call_count == 5

    @pytest.mark.parametrize(
        "console_text",
        [
            "12/14/26 05:11:06.7 FATAL: cluster unreachable",
            "FATAL: build at commit 7f3c8a1b2c40deadbeef0123456789abcdef0123 failed",
        ],
        ids=["slash_timestamp_console", "commit_sha_console"],
    )
    async def test_console_only_anchor_override_survives_slash_timestamp_rule(
        self, db: Path, monkeypatch: pytest.MonkeyPatch, console_text: str
    ):
        from rootcoz.sources.base import run_console_only_analysis

        captured: list[FailedTest] = []

        async def _fake_group(failures, **_kwargs):
            captured.extend(failures)
            return _expand_group_to_analyses(
                get_failure_signature(failures[0]),
                failures,
                AnalysisDetail(classification="INFRASTRUCTURE", details="d"),
            )

        monkeypatch.setattr("rootcoz.engine.core.analyze_failure_group", _fake_group)
        success, rows, _ = await run_console_only_analysis(
            test_name="my-job#10",
            console_context=console_text,
            artifacts_context="",
            repo_path=None,
            ai_provider="claude",
            ai_model="opus",
            ai_call_timeout=None,
            custom_prompt="",
            server_url="",
            job_id="console-new",
            additional_repos=None,
            auth_header="",
        )
        assert success is True and len(rows) == 1
        # Anchor must stay byte-for-byte identical to pre-#799 console digests.
        pre_slash_digest = hashlib.sha256(
            normalize_pre_slash_for_signature(console_text).encode()
        ).hexdigest()
        expected_anchor = compute_legacy_signature(
            captured[0].error_message, f"console_sha256:{pre_slash_digest}"
        )
        assert rows[0].error_signature == expected_anchor

        async with aiosqlite.connect(db) as conn:
            await conn.execute(
                "INSERT INTO test_classifications "
                "(job_id, test_name, job_name, parent_job_name, child_build_number, "
                "classification, created_by, error_signature, error_signature_v2) "
                "VALUES ('console-old', 'my-job#10', '', 'my-job', 0, "
                "'PRODUCT BUG', 'alice', ?, NULL)",
                (expected_anchor,),
            )
            await conn.commit()

        carried = await storage.carry_forward_user_overrides(
            "console-new",
            {
                "job_name": "my-job",
                "build_number": 10,
                "failures": [rows[0].model_dump(mode="json")],
            },
        )
        assert carried == 1

    async def test_dual_write_storage_and_analysis_paths(self, db: Path):
        fa, fb = _failure_a(), _failure_b()
        expected_v2 = get_failure_signature(fa)
        expected_anchor_a = get_legacy_signature(fa)
        expected_anchor_b = get_legacy_signature(fb)

        await storage.populate_failure_history(
            "job-new",
            {
                "job_name": "my-job",
                "build_number": 2,
                "failures": [_dual_row(fa) | {"test_name": fa.test_name}],
            },
        )
        await storage.add_comment(
            "job-new",
            fa.test_name,
            comment="looks bad",
            error_signature=expected_anchor_a,
            error_signature_v2=expected_v2,
        )
        async with aiosqlite.connect(db) as conn:
            fh = await (
                await conn.execute(
                    "SELECT error_signature, error_signature_v2 FROM failure_history"
                )
            ).fetchall()
            cm = await (
                await conn.execute(
                    "SELECT error_signature, error_signature_v2 FROM comments"
                )
            ).fetchall()
        assert fh == [(expected_anchor_a, expected_v2)]
        assert cm == [(expected_anchor_a, expected_v2)]

        # Both analyzed and unanalyzed paths preserve per-member anchors + shared v2 hash.
        expanded = _expand_group_to_analyses(
            expected_v2, [fa, fb], AnalysisDetail(details="d")
        )
        unanalyzed = CISourceResult(
            build_url="https://ci.example/job/1", failures=[fa, fb]
        ).unanalyzed_failure_analyses()
        for rows in (expanded, unanalyzed):
            assert [r.error_signature_v2 for r in rows] == [expected_v2, expected_v2]
            assert [r.error_signature for r in rows] == [
                expected_anchor_a,
                expected_anchor_b,
            ]
        assert expected_anchor_a != expected_anchor_b

    async def test_empty_signature_never_matches_or_emits_empty_sql(self, db: Path):
        assert storage.signature_match([]) == ("", [])
        assert storage.signature_match(["", None]) == ("", [])

        fa = _failure_a()
        await _seed_history(
            db,
            "job-old",
            fa.test_name,
            error_signature=get_legacy_signature(fa),
            error_signature_v2=get_failure_signature(fa),
            review_username=None,
        )
        empty = await storage.search_by_signature("")
        assert empty["total_occurrences"] == 0
        assert empty["unique_tests"] == 0
        assert empty["tests"] == []
        assert empty["comments"] == []
        assert (await storage.search_by_signature("", exclude_job_id="job-old"))[
            "total_occurrences"
        ] == 0

        await storage.add_comment("job-old", fa.test_name, comment="note")
        assert await storage.get_historical_comments(error_signatures=[""]) == []
        assert await storage.get_historical_comments(
            test_names=[fa.test_name], error_signatures=[""]
        ) == await storage.get_historical_comments(test_names=[fa.test_name])

        await storage.populate_failure_history(
            "job-group",
            {
                "job_name": "my-job",
                "build_number": 2,
                "failures": [{"test_name": fa.test_name}],
            },
        )
        history = await storage.get_test_history(fa.test_name)
        assert [c["comment"] for c in history["comments"]] == ["note"]
        assert await storage.override_classification(
            job_id="job-group",
            test_name=fa.test_name,
            classification="PRODUCT BUG",
            username="tester",
        ) == [fa.test_name]

    async def test_cross_era_search_and_historical_comments(self, db: Path):
        fa, fb = _failure_a(), _failure_b()
        anchor_a = get_legacy_signature(fa)
        anchor_b = get_legacy_signature(fb)
        v2 = get_failure_signature(fa)

        await _seed_history(
            db, "job-old", fa.test_name, error_signature=anchor_a, review_username=None
        )
        await _seed_history(
            db,
            "job-new",
            fa.test_name,
            error_signature=anchor_a,
            error_signature_v2=v2,
            review_username=None,
        )
        await _seed_history(
            db,
            "job-other",
            fb.test_name,
            error_signature=anchor_b,
            review_username=None,
        )

        assert (await storage.search_by_signature(anchor_a))["total_occurrences"] == 2
        assert (await storage.search_by_signature(v2))["total_occurrences"] == 1
        multi = await storage.search_by_signature(f"{anchor_a}, {anchor_b}")
        assert multi["total_occurrences"] == 3
        single = await storage.search_by_signature(anchor_b)
        assert single["total_occurrences"] == 1
        assert anchor_a not in single["signature"]

        await storage.add_comment(
            "job-old", fa.test_name, comment="legacy note", error_signature=anchor_a
        )
        await storage.add_comment(
            "job-new",
            fa.test_name,
            comment="new note",
            error_signature=anchor_a,
            error_signature_v2=v2,
        )
        comments = await storage.get_historical_comments(error_signatures=[anchor_a])
        assert {c["comment"] for c in comments} == {"legacy note", "new note"}

    async def test_override_grouping_and_failure_id_preservation(self, db: Path):
        fa, fb = _failure_a(), _failure_b()
        await _seed_history(
            db,
            "job-group",
            "test_one",
            error_signature=get_legacy_signature(fa),
            error_signature_v2=get_failure_signature(fa),
            review_username=None,
        )
        await _seed_history(
            db,
            "job-group",
            "test_two",
            error_signature=get_legacy_signature(fb),
            error_signature_v2=get_failure_signature(fb),
            review_username=None,
        )
        group = await storage.override_classification(
            job_id="job-group",
            test_name="test_one",
            classification="PRODUCT BUG",
            username="tester",
        )
        assert group == ["test_one", "test_two"]
        async with aiosqlite.connect(db) as conn:
            rows = await (
                await conn.execute(
                    "SELECT classification FROM failure_history WHERE job_id = 'job-group'"
                )
            ).fetchall()
        assert rows == [("PRODUCT BUG",), ("PRODUCT BUG",)]

        # _copy_failure_ids preserves ids across dual->dual noise and legacy->dual.
        for prior_row, curr_row in [
            (_dual_row(fa), _dual_row(fb)),
            (_legacy_row(fa), _dual_row(fa)),
        ]:
            current = [curr_row | {"test_name": "test_gateway", "id": "fresh-id"}]
            _copy_failure_ids(
                [prior_row | {"test_name": "test_gateway", "id": "old-id"}], current
            )
            assert current[0]["id"] == "old-id"

    async def test_per_failure_usage_attaches_to_v2_group_and_records_both_hashes(
        self,
    ):
        fa, fb = _failure_a(), _failure_b()
        v2 = get_failure_signature(fa)
        dual_result = {
            "failures": [_dual_row(f) | {"test_name": f.test_name} for f in (fa, fb)]
        }
        attach_failure_usage(
            dual_result,
            [
                _usage_record(
                    error_signature=get_legacy_signature(fa), error_signature_v2=v2
                )
            ],
        )
        assert all(
            f["token_usage"]["total_calls"] == 1 for f in dual_result["failures"]
        )

        legacy_result = {"failures": [_legacy_row(fa) | {"test_name": "test_gateway"}]}
        attach_failure_usage(
            legacy_result, [_usage_record(error_signature=get_legacy_signature(fa))]
        )
        assert legacy_result["failures"][0]["token_usage"]["total_calls"] == 1

        usage = SimpleNamespace(
            provider="claude",
            model="opus",
            input_tokens=10,
            output_tokens=5,
            cache_read_tokens=0,
            cache_write_tokens=0,
            cost_usd=0.01,
            duration_ms=100,
        )
        with (
            patch(
                "rootcoz.token_tracking.storage.record_token_usage",
                new_callable=AsyncMock,
            ) as record,
            failure_group_usage("job-1", "anchor-hash", "v2-hash"),
        ):
            await record_ai_usage(
                "job-1",
                SimpleNamespace(success=True, usage=usage, text="ok"),
                "primary",
            )
        assert record.call_args.kwargs["error_signature"] == "anchor-hash"
        assert record.call_args.kwargs["error_signature_v2"] == "v2-hash"


# ---------------------------------------------------------------------------
# find_matching_previous_analysis
# ---------------------------------------------------------------------------
class TestFindMatchingPreviousAnalysis:
    """Tests for find_matching_previous_analysis() storage query."""

    async def test_finds_most_recent_human_reviewed_and_returns_both_signature_cols(
        self, db: Path
    ):
        await _seed_history(
            db,
            "old-job",
            "test_a",
            build_number=99,
            error_signature="old-sig",
            analyzed_at="2026-01-01 00:00:00",
        )
        await _seed_history(
            db,
            "new-job",
            "test_a",
            build_number=101,
            error_signature="new-sig",
            error_signature_v2=None,
            analyzed_at="2026-06-01 00:00:00",
        )
        result = await storage.find_matching_previous_analysis(
            job_name="my-job", test_name="test_a", current_job_id="current-job"
        )
        assert result is not None
        assert result["job_id"] == "new-job"
        assert result["build_number"] == 101
        assert result["error_signature"] == "new-sig"
        assert result["error_signature_v2"] is None

    @pytest.mark.parametrize(
        ("seed_kwargs", "current_job_id"),
        [
            ({"review_username": AI_SYSTEM_USERNAME}, "current-job"),
            ({"review_username": None}, "current-job"),
            ({"review_username": ""}, "current-job"),
            ({"job_id": "same-job"}, "same-job"),
            ({"job_name": "other-job"}, "current-job"),
            (None, "current-job"),
        ],
        ids=[
            "ai_only_reviewed",
            "unreviewed",
            "blank_username",
            "excludes_current_job_id",
            "different_job_name",
            "no_history",
        ],
    )
    async def test_rejects_ineligible_previous_analyses(
        self, db: Path, seed_kwargs, current_job_id
    ):
        if seed_kwargs is not None:
            await _seed_history(db, **seed_kwargs)
        result = await storage.find_matching_previous_analysis(
            job_name="my-job", test_name="test_a", current_job_id=current_job_id
        )
        assert result is None

    async def test_child_job_scoping_and_top_level_isolation(self, db: Path):
        await _seed_history(
            db,
            "prev-job",
            "test_a",
            error_signature="sig-child-A",
            child_job_name="child-job-A",
            child_build_number=1,
        )
        await _seed_history(
            db,
            "prev-job",
            "test_a",
            error_signature="sig-child-B",
            child_job_name="child-job-B",
            child_build_number=2,
        )

        res_a = await storage.find_matching_previous_analysis(
            "my-job", "test_a", "current-job", child_job_name="child-job-A"
        )
        res_b = await storage.find_matching_previous_analysis(
            "my-job", "test_a", "current-job", child_job_name="child-job-B"
        )
        res_top = await storage.find_matching_previous_analysis(
            "my-job", "test_a", "current-job"
        )
        assert res_a is not None and res_a["error_signature"] == "sig-child-A"
        assert res_b is not None and res_b["error_signature"] == "sig-child-B"
        assert res_top is None

    async def test_wildcard_child_build_number_matches(self, db: Path):
        await _seed_history(
            db,
            "prev-job",
            "test_a",
            error_signature="sig-child",
            child_job_name="child-job-A",
            child_build_number=5,
            review_child_build_number=0,
        )
        result = await storage.find_matching_previous_analysis(
            "my-job", "test_a", "current-job", child_job_name="child-job-A"
        )
        assert result is not None
        assert result["error_signature"] == "sig-child"

    async def test_legacy_lookup_matches_same_message_different_trace_end_to_end(
        self, db: Path
    ):
        left = FailedTest(
            test_name="test_gateway",
            error_message="AssertionError: expected 3 rows in report, got 4",
            stack_trace="await response.json()",
        )
        right = FailedTest(
            test_name="test_gateway",
            error_message="AssertionError: expected 3 rows in report, got 4",
            stack_trace="await response.text()",
        )
        await _seed_history(
            db,
            "job-old",
            left.test_name,
            error_message=left.error_message,
            error_signature=get_legacy_signature(left),
        )
        previous = await storage.find_matching_previous_analysis(
            "my-job", left.test_name, "job-new"
        )
        assert previous is not None
        current = _dual_row(right) | {
            "test_name": right.test_name,
            "error": right.error_message,
        }
        assert not storage.signatures_match(previous, current)
        assert storage.previous_analysis_matches(previous, current)


# ---------------------------------------------------------------------------
# Username reservation
# ---------------------------------------------------------------------------
class TestReservedUsername:
    """rootcoz* usernames are blocked on public registration and admin creation."""

    @pytest.fixture
    def client(self, temp_db_path: Path):
        with patch.dict(
            os.environ,
            {
                "ADMIN_KEY": "test-admin-key-16chars",  # pragma: allowlist secret
                "ROOTCOZ_ENCRYPTION_KEY": "test-encryption-key-for-hmac",  # pragma: allowlist secret
                "SECURE_COOKIES": "false",
                "DB_PATH": str(temp_db_path),
                "REQUIRE_APPROVAL": "false",
            },
        ):
            clear_settings_cache()
            with (
                patch.object(storage, "DB_PATH", temp_db_path),
                TestClient(main_mod.app) as c,
            ):
                yield c
            clear_settings_cache()

    @pytest.mark.parametrize(
        ("username", "expected_status"),
        [
            ("rootcoz-ai", 400),
            ("rootcoz", 400),
            ("RootCoz-Bot", 400),
            ("normaluser", 200),
        ],
    )
    def test_public_register_blocks_reserved_with_no_store(
        self, client, username, expected_status
    ):
        resp = client.post("/api/auth/register", json={"username": username})
        assert resp.status_code == expected_status
        if expected_status == 400:
            assert "reserved" in resp.json()["detail"].lower()
            assert resp.headers.get("cache-control") == "no-store"

    @pytest.mark.parametrize(
        ("username", "role"),
        [("rootcoz-ai", "reviewer"), ("rootcoz", "operator")],
    )
    def test_admin_create_blocks_reserved_usernames(self, client, username, role):
        login = client.post(
            "/api/auth/login",
            json={
                "username": "admin",
                "api_key": "test-admin-key-16chars",  # pragma: allowlist secret
            },
        )
        assert login.status_code == 200
        resp = client.post(
            "/api/admin/users/create",
            json={"username": username, "role": role},
            cookies=login.cookies,
        )
        assert resp.status_code == 400
        assert "reserved" in resp.json()["detail"].lower()


# ---------------------------------------------------------------------------
# Auto-review matching & auto-push logic
# ---------------------------------------------------------------------------
class TestAutoReviewMatchingFailures:
    """Tests for _auto_review_matching_failures() and cross-era auto-review chaining."""

    async def test_auto_reviews_matching_failure(self, db: Path):
        await _seed_history(
            db,
            "prev-job",
            "test_module.TestClass.test_method",
            error_message="Connection timeout",
            error_signature="matching-sig-hash",
            classification="INFRASTRUCTURE",
            pattern="PERSISTENT",
            analyzed_at="2026-01-01 00:00:00",
        )
        await main_mod._auto_review_matching_failures(
            "current-job",
            "my-job",
            101,
            _result_data(
                test_name="test_module.TestClass.test_method",
                error_signature="matching-sig-hash",
                error="Connection timeout",
            ),
            _settings(),
        )
        review = (await storage.get_reviews_for_job("current-job"))[
            "test_module.TestClass.test_method"
        ]
        assert review["reviewed"] is True and review["username"] == AI_SYSTEM_USERNAME
        comments = await storage.get_comments_for_job("current-job")
        assert len(comments) == 1
        assert "Auto-reviewed" in comments[0]["comment"]
        assert "prev-job" in comments[0]["comment"]
        assert comments[0]["username"] == AI_SYSTEM_USERNAME

    @pytest.mark.parametrize(
        ("seed_prev", "curr_sig", "enable_auto_review"),
        [
            (True, "new-different-sig", "true"),
            (False, "sig-a", "true"),
            (True, "sig-a", "false"),
        ],
        ids=["signature_differs", "no_previous_analysis", "feature_disabled"],
    )
    async def test_skips_auto_review_when_ineligible(
        self, db: Path, seed_prev, curr_sig, enable_auto_review
    ):
        if seed_prev:
            await _seed_history(db, "prev-job", "test_a", error_signature="sig-a")
        await main_mod._auto_review_matching_failures(
            "current-job",
            "my-job",
            101,
            _result_data(test_name="test_a", error_signature=curr_sig),
            _settings(ENABLE_AUTO_REVIEW=enable_auto_review),
        )
        assert await storage.get_reviews_for_job("current-job") == {}

    @pytest.mark.parametrize(
        ("prev_has_v2", "curr_failure", "expected_reviewed"),
        [
            (False, _failure_a(), 1),
            (True, _failure_b(), 1),
            (False, _failure_b(), 1),
            (False, _ft("NullPointerException"), 0),
            (
                False,
                _ft("HTTPError 502 Bad Gateway\nX-Request-Id: deadbeefcafe0001"),
                0,
            ),
        ],
        ids=[
            "legacy_to_dual_same_anchor",
            "v2_to_v2_noisy_rerun",
            "legacy_to_dual_moved_anchor_fallback",
            "unrelated_not_reviewed",
            "similar_distinct_defect_not_reviewed",
        ],
    )
    async def test_cross_era_auto_review_chaining(
        self, db: Path, prev_has_v2, curr_failure, expected_reviewed
    ):
        earlier = _failure_a()
        await _seed_history(
            db,
            "job-old",
            earlier.test_name,
            error_message=earlier.error_message,
            error_signature=get_legacy_signature(earlier),
            error_signature_v2=get_failure_signature(earlier) if prev_has_v2 else None,
        )
        reviewed, total = await main_mod._match_and_auto_review_failures(
            "job-new",
            "my-job",
            [
                _dual_row(curr_failure)
                | {
                    "test_name": curr_failure.test_name,
                    "error": curr_failure.error_message,
                }
            ],
        )
        assert (reviewed, total) == (expected_reviewed, 1)
        if (
            expected_reviewed
            and not prev_has_v2
            and curr_failure.error_message == earlier.error_message
        ):
            async with storage._connect_db() as conn:
                rows = await (
                    await conn.execute(
                        "SELECT error_signature, error_signature_v2 FROM comments"
                    )
                ).fetchall()
            assert [tuple(r) for r in rows] == [
                (get_legacy_signature(earlier), get_failure_signature(earlier))
            ]

    @pytest.mark.parametrize(
        ("prev_trace", "curr_trace", "pre_fix_stored", "expect_reviewed"),
        [
            (
                "STEP: Waiting for VM @ 12/14/26 05:11:06.7\n  at spec.go:42",
                "STEP: Waiting for VM @ 12/14/26 05:46:59.942\n  at spec.go:42",
                False,
                True,
            ),
            (
                "STEP: Waiting for VM @ 12/14/26 05:11:06.7\n  at spec.go:42",
                "STEP: Waiting for VM @ 12/14/26 05:46:59.942\n  at spec.go:42",
                True,
                True,
            ),
            (
                "STEP: Waiting for VM @ 12/14/26 05:11:06.7\n  at spec.go:42",
                "STEP: Waiting for VM @ 12/14/26 05:46:59.942\n  at different_spec.go:99",
                False,
                False,
            ),
            (
                "Failed #13/14/26 05:11:06\n  at spec.go:42",
                "Failed #12/14/26 05:46:59\n  at spec.go:42",
                True,
                False,
            ),
        ],
        ids=[
            "post_fix_different_slash_timestamps",
            "pre_fix_stored_immediate_on_demand_match",
            "same_message_different_stack_trace_not_reviewed",
            "pre_fix_invalid_date_collision_not_reviewed",
        ],
    )
    async def test_ginkgo_slash_timestamp_auto_review_preserves_new_pattern(
        self, db: Path, prev_trace, curr_trace, pre_fix_stored, expect_reviewed
    ):
        prev_failure = _ft("Timed out after 300.000s", prev_trace, "test_ginkgo_spec")
        curr_failure = _ft("Timed out after 300.000s", curr_trace, "test_ginkgo_spec")
        prev_v2 = (
            compute_pre_slash_signature(
                prev_failure.error_message, prev_failure.stack_trace
            )
            if pre_fix_stored
            else get_failure_signature(prev_failure)
        )
        prev_anchor = get_legacy_signature(prev_failure)

        await _seed_history(
            db,
            "prev-ginkgo",
            prev_failure.test_name,
            error_message=prev_failure.error_message,
            error_signature=prev_anchor,
            error_signature_v2=prev_v2,
            classification="INFRASTRUCTURE",
            pattern="NEW",
            analyzed_at="2026-12-14 05:11:06",
        )
        if pre_fix_stored:
            prev_payload = {
                "job_name": "my-job",
                "build_number": 100,
                "failures": [
                    {
                        "test_name": prev_failure.test_name,
                        "error": prev_failure.error_message,
                        "stack_trace": prev_failure.stack_trace,
                        "error_signature": prev_anchor,
                        "error_signature_v2": prev_v2,
                        "analysis": {
                            "classification": "INFRASTRUCTURE",
                            "pattern": "NEW",
                        },
                    }
                ],
            }
            async with aiosqlite.connect(db) as conn:
                await conn.execute(
                    "INSERT INTO results (job_id, status, result_json) "
                    "VALUES ('prev-ginkgo', 'completed', ?)",
                    (json.dumps(prev_payload),),
                )
                await conn.commit()

        result_data = {
            "job_name": "my-job",
            "build_number": 101,
            "failures": [
                _dual_row(curr_failure)
                | {
                    "test_name": curr_failure.test_name,
                    "error": curr_failure.error_message,
                    "stack_trace": curr_failure.stack_trace,
                    "analysis": {
                        "classification": "INFRASTRUCTURE",
                        "pattern": "NEW",
                    },
                }
            ],
        }
        await main_mod._auto_review_matching_failures(
            "curr-ginkgo", "my-job", 101, result_data, _settings()
        )
        reviews = await storage.get_reviews_for_job("curr-ginkgo")
        if expect_reviewed:
            review = reviews[curr_failure.test_name]
            assert review["reviewed"] is True
            assert review["username"] == AI_SYSTEM_USERNAME
        else:
            assert reviews == {}
        # Auto-review must never mutate pattern classification to REGRESSION.
        assert result_data["failures"][0]["analysis"]["pattern"] == "NEW"
        async with aiosqlite.connect(db) as conn:
            tc_rows = await (
                await conn.execute(
                    "SELECT pattern FROM test_classifications WHERE job_id = 'curr-ginkgo'"
                )
            ).fetchall()
        assert tc_rows == []

    async def test_wide_pipeline_auto_review_shares_historical_cache_across_children(
        self, db: Path
    ):
        prev_children = []
        curr_children = []
        for idx in range(1, 5):
            child_name = f"child-{idx}"
            prev_f = _ft(
                f"Timed out in {child_name}",
                f"STEP: Wait @ 12/14/26 05:11:0{idx}.7\n  at spec.go:{idx}",
                f"test_child_{idx}",
            )
            curr_f = _ft(
                f"Timed out in {child_name}",
                f"STEP: Wait @ 12/15/26 09:22:1{idx}.4\n  at spec.go:{idx}",
                f"test_child_{idx}",
            )
            prev_v2 = compute_pre_slash_signature(
                prev_f.error_message, prev_f.stack_trace
            )
            prev_anchor = get_legacy_signature(prev_f)
            await _seed_history(
                db,
                "prev-wide",
                prev_f.test_name,
                error_message=prev_f.error_message,
                error_signature=prev_anchor,
                error_signature_v2=prev_v2,
                child_job_name=child_name,
                child_build_number=idx,
            )
            prev_children.append(
                {
                    "job_name": child_name,
                    "build_number": idx,
                    "failures": [
                        {
                            "test_name": prev_f.test_name,
                            "error": prev_f.error_message,
                            "stack_trace": prev_f.stack_trace,
                            "error_signature": prev_anchor,
                            "error_signature_v2": prev_v2,
                        }
                    ],
                }
            )
            curr_children.append(
                {
                    "job_name": child_name,
                    "build_number": idx + 10,
                    "failures": [
                        _dual_row(curr_f)
                        | {
                            "test_name": curr_f.test_name,
                            "error": curr_f.error_message,
                            "stack_trace": curr_f.stack_trace,
                            "analysis": {
                                "classification": "INFRASTRUCTURE",
                                "pattern": "NEW",
                            },
                        }
                    ],
                }
            )

        async with aiosqlite.connect(db) as conn:
            await conn.execute(
                "INSERT INTO results (job_id, status, result_json) "
                "VALUES ('prev-wide', 'completed', ?)",
                (
                    json.dumps(
                        {
                            "job_name": "my-job",
                            "build_number": 100,
                            "failures": [],
                            "child_job_analyses": prev_children,
                        }
                    ),
                ),
            )
            await conn.commit()

        with patch(
            "rootcoz.storage._decode_and_index_historical_failures",
            wraps=storage._decode_and_index_historical_failures,
        ) as spy_decode:
            await main_mod._auto_review_matching_failures(
                "curr-wide",
                "my-job",
                101,
                {
                    "job_name": "my-job",
                    "build_number": 101,
                    "failures": [],
                    "child_job_analyses": curr_children,
                },
                _settings(),
            )
            assert spy_decode.call_count == 1

        reviews = await storage.get_reviews_for_job("curr-wide")
        assert len(reviews) == 4
        assert all(
            r["reviewed"] is True and r["username"] == AI_SYSTEM_USERNAME
            for r in reviews.values()
        )

        # Historical cache evicts LRU entries once it reaches its cap.
        bounded_cache: dict[str, storage.HistoricalFailureIndex | None] = {}
        total_jobs = storage._HISTORICAL_CACHE_MAX_JOBS + 4
        for idx in range(total_jobs):
            await storage.resolve_historical_v2_signatures(
                f"missing-job-{idx}",
                "test_any",
                stored_sigs=({"error_signature_v2": "v2-hash"},),
                result_cache=bounded_cache,
            )
        assert len(bounded_cache) == storage._HISTORICAL_CACHE_MAX_JOBS
        assert "missing-job-0" not in bounded_cache
        assert f"missing-job-{total_jobs - 1}" in bounded_cache

    @patch("rootcoz.main.logger")
    async def test_auto_push_reportportal_when_all_reviewed_logs_system_user(
        self, mock_logger, db: Path
    ):
        await _seed_history(db, "prev-job", "test_a", error_signature="sig-a")
        settings = _settings(
            ENABLE_REPORTPORTAL="true",
            REPORTPORTAL_URL="https://rp.example.com",
            REPORTPORTAL_API_TOKEN="test-token",
            REPORTPORTAL_PROJECT="test-project",
            AUTO_PUSH_EXPORTERS="reportportal",
        )
        with (
            patch(
                "rootcoz.main._create_exporter", return_value=_mock_exporter()
            ) as mock_create,
            patch("rootcoz.main._build_export_context", new_callable=AsyncMock),
        ):
            await main_mod._auto_review_matching_failures(
                "current-job", "my-job", 101, _result_data(), settings
            )
            mock_create.assert_called_once_with("reportportal", settings)

        info_calls = [
            c
            for c in mock_logger.info.call_args_list
            if c.args
            and "auto-reviewed" in c.args[0].lower()
            and "pushing to" in c.args[0].lower()
        ]
        assert info_calls, "Expected INFO log for auto-push trigger"
        log_args = info_calls[0].args
        assert (log_args[1], log_args[3], log_args[4]) == (
            "current-job",
            "reportportal",
            AI_SYSTEM_USERNAME,
        )

    async def test_auto_push_builds_one_context_per_scope(self, db: Path):
        result_data = {
            "job_name": "my-job",
            "build_number": 101,
            "failures": [],
            "child_job_analyses": [
                {
                    "job_name": "runner",
                    "build_number": 5,
                    "failures": [{"test_name": "child_a"}],
                }
            ],
        }
        settings = _settings(
            ENABLE_REPORTPORTAL="true",
            REPORTPORTAL_URL="http://rp.example.com",
            REPORTPORTAL_API_TOKEN="rp-token",
            REPORTPORTAL_PROJECT="proj",
            AUTO_PUSH_EXPORTERS="reportportal",
        )
        with (
            patch(
                "rootcoz.main._match_and_auto_review_failures",
                new_callable=AsyncMock,
                return_value=(0, 0),
            ),
            patch(
                "rootcoz.main._auto_review_child_failures",
                new_callable=AsyncMock,
                return_value=(1, 1),
            ),
            patch(
                "rootcoz.main._unreviewed_failure_count",
                new_callable=AsyncMock,
                return_value=0,
            ),
            # Attribution gate is covered by TestAutoPushAiReviewGate; this
            # test is about the scope list, so keep it open.
            patch("rootcoz.main._all_failures_ai_reviewed", return_value=True),
            patch(
                "rootcoz.main._build_export_context", new_callable=AsyncMock
            ) as mock_ctx,
            patch("rootcoz.main._create_exporter", return_value=_mock_exporter()),
        ):
            await main_mod._auto_review_matching_failures(
                "current-job", "my-job", 101, result_data, settings
            )
        scopes = [
            (c.kwargs.get("child_job_name"), c.kwargs.get("child_build_number"))
            for c in mock_ctx.call_args_list
        ]
        assert scopes == [("runner", 5)], scopes

    @pytest.mark.parametrize(
        ("auto_push_exporters", "side_effect", "expect_called"),
        [
            ("", None, False),
            ("reportportal", ValueError("Report Portal integration is disabled"), True),
        ],
        ids=["exporters_empty", "rp_disabled_handled"],
    )
    async def test_auto_push_skipped_when_unconfigured_or_disabled(
        self, db: Path, auto_push_exporters, side_effect, expect_called
    ):
        await _seed_history(db, "prev-job", "test_a", error_signature="sig-a")
        settings = (
            _settings(AUTO_PUSH_EXPORTERS=auto_push_exporters)
            if auto_push_exporters
            else _settings()
        )
        with patch(
            "rootcoz.main._create_exporter", side_effect=side_effect
        ) as mock_create:
            await main_mod._auto_review_matching_failures(
                "current-job", "my-job", 101, _result_data(), settings
            )
            if expect_called:
                mock_create.assert_called_once_with("reportportal", settings)
            else:
                mock_create.assert_not_called()


# ---------------------------------------------------------------------------
# Auto-push helpers (shared by the gating / audit classes below)
# ---------------------------------------------------------------------------
_VALID_GREENWAVE_WAIVER = {
    "subject_type": "product-build",
    "subject_identifier": "my-pkg-1.0.0-1",
    "product_version": "my-product-1.0",
    "testcases": ["suite.tier1.net"],
}


def _auto_push_settings(exporters: str) -> Settings:
    """Settings carrying only AUTO_PUSH_EXPORTERS=*exporters*."""
    return Settings(
        **{
            k.lower(): v
            for k, v in build_test_env(AUTO_PUSH_EXPORTERS=exporters).items()
        }
    )


def _greenwave_auto_push_settings(
    exporters: str = "greenwave",
    *,
    enabled: bool = True,
    auth_mode: str = "bearer",
) -> Settings:
    """Settings for Greenwave auto-push tests across enabled/disabled and auth modes."""
    env = build_test_env(AUTO_PUSH_EXPORTERS=exporters, ENABLE_AUTO_REVIEW="true")
    if enabled:
        env["ENABLE_GREENWAVE"] = "true"
        env["GREENWAVE_URL"] = "https://waiverdb.example.com"
        if auth_mode == "bearer":
            env["GREENWAVE_API_TOKEN"] = "gw-test-token"  # pragma: allowlist secret
        elif auth_mode == "sso":
            env["SSO_REDHAT_ISSUER"] = (
                "https://sso.redhat.com/auth/realms/redhat-external"
            )
            env["SSO_REDHAT_CLIENT_ID"] = "rootcoz"
            env["SSO_REDHAT_CLIENT_SECRET"] = "sec"  # pragma: allowlist secret
    return Settings(
        **{k.lower(): v for k, v in env.items()},
        greenwave_auth_mode=auth_mode if enabled else "",
    )


def _root_and_child_result() -> dict:
    """One root and one child failure, same test, same signature."""
    return {
        "job_name": "my-job",
        "build_number": 101,
        "failures": [
            {
                "test_name": "test_a",
                "error": "err",
                "error_signature": "sig-a",
                "analysis": {"classification": "INFRASTRUCTURE"},
            }
        ],
        "child_job_analyses": [
            {
                "job_name": "child-job",
                "build_number": 7,
                "failures": [
                    {
                        "test_name": "test_a",
                        "error": "err",
                        "error_signature": "sig-a",
                        "analysis": {"classification": "PRODUCT BUG"},
                    }
                ],
            }
        ],
    }


def _audit_rows(page) -> list:
    """Events of an audit page, whichever shape storage returns."""
    return page["events"] if isinstance(page, dict) else page


class TestAutoPushAiReviewGate:
    """Auto-push must gate on reviewer identity, not a reviewed count (#183)."""

    async def _seed_human_reviewed_history(self, temp_db_path: Path) -> None:
        """One root and one child failure, each with human-reviewed history."""
        await _seed_history(temp_db_path, "prev-job", "test_a")
        await _seed_history(
            temp_db_path, "prev-job2", "test_a", child_job_name="child-job"
        )

    async def test_push_when_every_failure_ai_reviewed(self, setup_test_db):
        """Every failure AI-reviewed → one push per scope, AI-attributed."""
        await self._seed_human_reviewed_history(setup_test_db)
        result_data = _root_and_child_result()
        settings = _auto_push_settings("reportportal")

        from rootcoz.main import _auto_review_matching_failures

        mock_exporter = _mock_exporter()
        with (
            patch.object(storage, "DB_PATH", setup_test_db),
            patch(
                "rootcoz.main._create_exporter", return_value=mock_exporter
            ) as mock_create,
            patch(
                "rootcoz.main._build_export_context", new_callable=AsyncMock
            ) as mock_context,
        ):
            await _auto_review_matching_failures(
                "current-job", "my-job", 101, result_data, settings
            )

            # One exporter construction per scope (root + child)
            assert mock_create.call_count == 2
            assert mock_exporter.push.call_count == 2
            # Every push context is attributed to the AI system identity
            pushed_by = {c.kwargs["pushed_by"] for c in mock_context.call_args_list}
            assert pushed_by == {AI_SYSTEM_USERNAME}

    async def test_no_push_when_human_and_ai_reviews_mixed(self, setup_test_db):
        """A human review reaching the reviewed count must not trigger a push."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            # test_a has human-reviewed history → auto-review marks it AI
            await _seed_history(setup_test_db, "prev-job", "test_a")
            # test_b carries a direct HUMAN review on the current job:
            # reviewed count reaches total, but not every review is AI
            async with aiosqlite.connect(setup_test_db) as db:
                await db.execute(
                    "INSERT INTO failure_reviews "
                    "(job_id, test_name, child_job_name, child_build_number, "
                    "reviewed, username) VALUES (?, ?, ?, ?, 1, 'human-reviewer')",
                    ("current-job", "test_b", "", 0),
                )
                await db.commit()

            result_data = {
                "job_name": "my-job",
                "build_number": 101,
                "failures": [
                    {
                        "test_name": "test_a",
                        "error": "err",
                        "error_signature": "sig-a",
                        "analysis": {"classification": "INFRASTRUCTURE"},
                    },
                    {
                        "test_name": "test_b",
                        "error": "err",
                        "error_signature": "sig-b",
                        "analysis": {"classification": "INFRASTRUCTURE"},
                    },
                ],
            }

            from rootcoz.main import _auto_review_matching_failures

            with (
                patch.object(storage, "DB_PATH", setup_test_db),
                patch("rootcoz.main._create_exporter") as mock_create,
            ):
                await _auto_review_matching_failures(
                    "current-job",
                    "my-job",
                    101,
                    result_data,
                    _auto_push_settings("reportportal"),
                )
                mock_create.assert_not_called()

    async def test_no_push_when_one_failure_unreviewed(self, setup_test_db):
        """One unreviewed failure → no push at all."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            # Only test_a has human-reviewed history; test_b stays unreviewed
            await _seed_history(setup_test_db, "prev-job", "test_a")

            result_data = {
                "job_name": "my-job",
                "build_number": 101,
                "failures": [
                    {
                        "test_name": "test_a",
                        "error": "err",
                        "error_signature": "sig-a",
                        "analysis": {"classification": "INFRASTRUCTURE"},
                    },
                    {
                        "test_name": "test_b",
                        "error": "err",
                        "error_signature": "sig-b",
                        "analysis": {"classification": "INFRASTRUCTURE"},
                    },
                ],
            }

            from rootcoz.main import _auto_review_matching_failures

            with (
                patch.object(storage, "DB_PATH", setup_test_db),
                patch("rootcoz.main._create_exporter") as mock_create,
            ):
                await _auto_review_matching_failures(
                    "current-job",
                    "my-job",
                    101,
                    result_data,
                    _auto_push_settings("reportportal"),
                )
                mock_create.assert_not_called()

    async def test_mixed_exporters_still_push_the_non_gating_one(self, setup_test_db):
        """reportportal,greenwave: the gating exporter must not block RP.

        Hoisting the requires_subject_identifier filter out of the loop exists
        for this case: with Greenwave merely listed, the context build would
        request classification overrides for every scope, and a failed read
        used to skip the whole scope — silently dropping Report Portal's push.
        """
        await self._seed_human_reviewed_history(setup_test_db)
        result_data = _root_and_child_result()
        # Greenwave is configured (and would need overrides) alongside RP.
        settings = _auto_push_settings("reportportal,greenwave")

        from rootcoz.main import _auto_review_matching_failures

        mock_exporter = _mock_exporter()
        with (
            patch.object(storage, "DB_PATH", setup_test_db),
            patch(
                "rootcoz.main._match_and_auto_review_failures",
                new_callable=AsyncMock,
                return_value=(0, 0),
            ),
            patch(
                "rootcoz.main._auto_review_child_failures",
                new_callable=AsyncMock,
                return_value=(1, 1),
            ),
            patch(
                "rootcoz.main._unreviewed_failure_count",
                new_callable=AsyncMock,
                return_value=0,
            ),
            patch("rootcoz.main._all_failures_ai_reviewed", return_value=True),
            # The override read fails outright — the case that used to abort
            # the whole scope.
            patch(
                "rootcoz.main.storage.get_all_effective_classifications",
                new_callable=AsyncMock,
                side_effect=RuntimeError("db down"),
            ),
            patch("rootcoz.main._create_exporter", return_value=mock_exporter) as mc,
            patch(
                "rootcoz.main._build_export_context", new_callable=AsyncMock
            ) as mock_ctx,
        ):
            await _auto_review_matching_failures(
                "current-job", "my-job", 101, result_data, settings
            )

        # Report Portal is still pushed for its scopes; Greenwave is not.
        assert mc.call_args_list, "expected the non-gating exporter to be pushed"
        assert {c.args[0] for c in mc.call_args_list} == {"reportportal"}
        assert mock_exporter.push.await_count == len(mock_ctx.call_args_list) > 0
        # And no scope was skipped for want of overrides.
        assert all(
            c.kwargs.get("fetch_effective_classifications") is False
            for c in mock_ctx.call_args_list
        )

    @pytest.mark.parametrize(
        (
            "result_data",
            "history_seeds",
            "child_override",
            "expected_classifications",
            "forbidden_substrings",
        ),
        [
            pytest.param(
                {
                    "job_name": "my-job",
                    "build_number": 101,
                    "failures": [
                        {
                            "test_name": "test_a",
                            "error": "err",
                            "error_signature": "sig-a",
                            "analysis": {"classification": "INFRASTRUCTURE"},
                        }
                    ],
                    "child_job_analyses": [
                        {
                            "job_name": "child-job",
                            "build_number": 7,
                            "failures": [
                                {
                                    "test_name": "test_b",
                                    "error": "err",
                                    "error_signature": "sig-b",
                                    "analysis": {"classification": "PRODUCT BUG"},
                                }
                            ],
                        }
                    ],
                },
                [
                    ("prev-job", "test_a", "sig-a", ""),
                    ("prev-job2", "test_b", "sig-b", "child-job"),
                ],
                ("test_b", "child-job", 7, "CODE ISSUE"),
                ("INFRASTRUCTURE", "CODE ISSUE"),
                ("PRODUCT BUG", "child-job", "#7", "results/current-job#"),
                id="root-and-child-with-child-override",
            ),
            pytest.param(
                {
                    "job_name": "my-job",
                    "build_number": 101,
                    "failures": [],
                    "child_job_analyses": [
                        {
                            "job_name": "child-alpha",
                            "build_number": 7,
                            "failures": [
                                {
                                    "test_name": "test_c1",
                                    "error": "err",
                                    "error_signature": "sig-c1",
                                    "analysis": {"classification": "INFRASTRUCTURE"},
                                }
                            ],
                        },
                        {
                            "job_name": "child-beta",
                            "build_number": 8,
                            "failures": [
                                {
                                    "test_name": "test_c2",
                                    "error": "err",
                                    "error_signature": "sig-c2",
                                    "analysis": {"classification": "PRODUCT BUG"},
                                }
                            ],
                        },
                    ],
                },
                [
                    ("prev-c1", "test_c1", "sig-c1", "child-alpha"),
                    ("prev-c2", "test_c2", "sig-c2", "child-beta"),
                ],
                None,
                ("INFRASTRUCTURE", "PRODUCT BUG"),
                (
                    "child-alpha",
                    "child-beta",
                    "#7",
                    "#8",
                    "results/current-job#",
                ),
                id="child-only-pipeline-two-children",
            ),
        ],
    )
    async def test_greenwave_auto_push_succeeds_once_across_multi_scope_pipeline(
        self,
        setup_test_db,
        result_data: dict,
        history_seeds: list[tuple[str, str, str, str]],
        child_override: tuple[str, str, int, str] | None,
        expected_classifications: tuple[str, ...],
        forbidden_substrings: tuple[str, ...],
    ):
        """Opt-in Greenwave auto-push aggregates the whole job tree into one waiver push."""
        from rootcoz.exporters.greenwave_exporter import GreenwaveExporter
        from rootcoz.main import _auto_review_matching_failures

        assert GreenwaveExporter.requires_subject_identifier is True

        for prev_job_id, test_name, sig, child_job_name in history_seeds:
            await _seed_history(
                setup_test_db,
                prev_job_id,
                test_name,
                error_signature=sig,
                child_job_name=child_job_name,
            )

        base_settings = _greenwave_auto_push_settings(
            "greenwave", enabled=True, auth_mode="bearer"
        )
        settings = base_settings.model_copy(
            update={
                "public_base_url": "https://rootcoz.example.com",
                "greenwave_default_waiver_comment": (
                    "{job_name} #{build_number} | {classification} | "
                    "{report_url} | {reviewed_by} | {waived_by}"
                ),
            }
        )
        assert settings.greenwave_enabled is True

        posted_payloads: list[dict] = []

        def _waiverdb_handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "POST"
            assert request.url.path.endswith("/waivers/")
            posted_payloads.append(json.loads(request.content))
            return httpx.Response(201, json={"id": 42})

        mock_transport = httpx.MockTransport(_waiverdb_handler)
        orig_client_kwargs = GreenwaveExporter._client_kwargs

        def _client_kwargs_with_transport(self_exp):
            kwargs = orig_client_kwargs(self_exp)
            kwargs["transport"] = mock_transport
            return kwargs

        with (
            patch.object(storage, "DB_PATH", setup_test_db),
            patch("rootcoz.main.get_settings", return_value=settings),
            patch.object(
                GreenwaveExporter,
                "_client_kwargs",
                _client_kwargs_with_transport,
            ),
        ):
            await storage.save_result(
                "current-job",
                "https://jenkins.example.com/job/my-job/101/",
                "completed",
                result_data,
                waiver=_VALID_GREENWAVE_WAIVER,
            )
            if child_override is not None:
                o_test, o_child_job, o_child_build, o_cls = child_override
                await storage.override_classification(
                    "current-job",
                    o_test,
                    o_cls,
                    child_job_name=o_child_job,
                    child_build_number=o_child_build,
                    username="alice",
                    parent_job_name="my-job",
                )
            await _auto_review_matching_failures(
                "current-job", "my-job", 101, result_data, settings
            )
            page = await storage.list_audit_events(action="export.push", limit=20)

        # Even across multi-scope or child-only pipelines, Greenwave pushes ONCE
        # with top-level job identity, top-level report URL, and whole-tree data.
        assert len(posted_payloads) == 1
        payload = posted_payloads[0]
        assert payload["subject_type"] == _VALID_GREENWAVE_WAIVER["subject_type"]
        assert (
            payload["subject_identifier"]
            == _VALID_GREENWAVE_WAIVER["subject_identifier"]
        )
        assert payload["product_version"] == _VALID_GREENWAVE_WAIVER["product_version"]
        assert payload["testcase"] == _VALID_GREENWAVE_WAIVER["testcases"][0]

        waiver_comment = payload["comment"]
        assert "my-job #101" in waiver_comment
        assert "https://rootcoz.example.com/results/current-job" in waiver_comment
        for expected_cls in expected_classifications:
            assert expected_cls in waiver_comment
        for forbidden in forbidden_substrings:
            assert forbidden not in waiver_comment

        rows = _audit_rows(page)
        assert len(rows) == 1
        row = rows[0]
        assert row["actor"] == AI_SYSTEM_USERNAME
        assert row["outcome"] == "success"
        assert row["target_id"] == "current-job"
        details = row["details"]
        assert details["plugin"] == "greenwave"
        assert details["trigger"] == "auto"
        assert details["waived"] == 1
        assert details["waiver_ids"] == [42]
        assert (
            details["subject_identifier"]
            == _VALID_GREENWAVE_WAIVER["subject_identifier"]
        )
        assert details["auto_reviewed_failures"] == 2
        assert "waiver_comment" not in details

    async def test_reportportal_auto_push_still_pushes(self, setup_test_db):
        """AUTO_PUSH_EXPORTERS=reportportal is unaffected by the skip flag."""
        await self._seed_human_reviewed_history(setup_test_db)
        result_data = _root_and_child_result()
        settings = _auto_push_settings("reportportal")

        from rootcoz.main import _auto_review_matching_failures

        mock_exporter = _mock_exporter()
        with (
            patch.object(storage, "DB_PATH", setup_test_db),
            patch(
                "rootcoz.main._create_exporter", return_value=mock_exporter
            ) as mock_create,
        ):
            await _auto_review_matching_failures(
                "current-job", "my-job", 101, result_data, settings
            )

            mock_create.assert_called_with("reportportal", settings)
            assert mock_exporter.push.call_count == 2


class TestAutoPushUnscopableChildren:
    """Un-scopable failure-bearing children refuse auto-push (#183).

    A child whose build number is not a strictly positive integer (or
    whose job name is empty) cannot get an export scope, so its
    failures would be silently dropped — the push must refuse instead.
    """

    async def _seed_human_reviewed_root(self, temp_db_path: Path) -> None:
        """Root failure with human-reviewed history → auto-reviewed."""
        await _seed_history(temp_db_path, "prev-job", "test_a")

    def _result_with_build0_child(self, child_failures: list) -> dict:
        return {
            "job_name": "my-job",
            "build_number": 101,
            "failures": [
                {
                    "test_name": "test_a",
                    "error": "err",
                    "error_signature": "sig-a",
                    "analysis": {"classification": "INFRASTRUCTURE"},
                }
            ],
            "child_job_analyses": [
                {
                    "job_name": "zero-build",
                    "build_number": 0,
                    "failures": child_failures,
                }
            ],
        }

    async def test_no_push_when_failure_child_cannot_be_scoped(self, setup_test_db):
        """Build-0 child carrying failures → no auto-push, refusal logged."""
        await self._seed_human_reviewed_root(setup_test_db)
        result_data = self._result_with_build0_child(
            [
                {
                    "test_name": "test_c",
                    "error": "err",
                    "error_signature": "sig-c",
                    "analysis": {"classification": "INFRASTRUCTURE"},
                }
            ]
        )
        settings = _auto_push_settings("reportportal")

        from rootcoz.main import _auto_review_matching_failures

        mock_exporter = _mock_exporter()
        with (
            patch.object(storage, "DB_PATH", setup_test_db),
            patch(
                "rootcoz.main._create_exporter", return_value=mock_exporter
            ) as mock_create,
            patch("rootcoz.main.logger") as mock_logger,
        ):
            await _auto_review_matching_failures(
                "current-job", "my-job", 101, result_data, settings
            )

            mock_create.assert_not_called()
            mock_exporter.push.assert_not_called()
            refusals = [
                c
                for c in mock_logger.warning.call_args_list
                if c.args and "cannot be scoped for export" in c.args[0]
            ]
            assert refusals, "Expected the un-scopable refusal log"
            assert "zero-build" in refusals[0].args[0]

    async def test_build0_child_without_failures_does_not_block(self, setup_test_db):
        """A child with no failures cannot be pushed anyway — root pushes."""
        await self._seed_human_reviewed_root(setup_test_db)
        result_data = self._result_with_build0_child([])
        settings = _auto_push_settings("reportportal")

        from rootcoz.main import _auto_review_matching_failures

        mock_exporter = _mock_exporter()
        with (
            patch.object(storage, "DB_PATH", setup_test_db),
            patch(
                "rootcoz.main._create_exporter", return_value=mock_exporter
            ) as mock_create,
        ):
            await _auto_review_matching_failures(
                "current-job", "my-job", 101, result_data, settings
            )

            mock_create.assert_called_once_with("reportportal", settings)
            assert mock_exporter.push.call_count == 1


class TestAutoPushSuppressionAudit:
    """A configured auto-push that does not run leaves a row, not just a log."""

    async def test_unreviewed_suppression_is_audited(self, setup_test_db):
        from rootcoz.main import _auto_review_matching_failures

        result_data = _root_and_child_result()
        settings = _auto_push_settings("reportportal")
        with (
            patch.object(storage, "DB_PATH", setup_test_db),
            patch(
                "rootcoz.main._match_and_auto_review_failures",
                new_callable=AsyncMock,
                return_value=(1, 1),
            ),
            patch(
                "rootcoz.main._auto_review_child_failures",
                new_callable=AsyncMock,
                return_value=(0, 0),
            ),
            patch(
                "rootcoz.main._unreviewed_failure_count",
                new_callable=AsyncMock,
                return_value=1,
            ),
            patch("rootcoz.main._create_exporter") as mock_create,
        ):
            await _auto_review_matching_failures(
                "current-job", "my-job", 101, result_data, settings
            )
            mock_create.assert_not_called()
            page = await storage.list_audit_events(action="export.push", limit=20)
            rows = _audit_rows(page)

        assert rows, "a suppressed auto-push must leave an audit row"
        row = rows[0]
        assert row["actor"] == "rootcoz-ai"
        assert row["details"]["trigger"] == "auto"
        assert row["details"]["reason"] == "unreviewed"
        assert row["details"]["plugin"] == "reportportal"
        assert row["target_id"] == "current-job"

    async def test_reviews_unavailable_suppression_is_audited(self, setup_test_db):
        from rootcoz.main import _auto_review_matching_failures

        result_data = _root_and_child_result()
        settings = _auto_push_settings("reportportal")
        with (
            patch.object(storage, "DB_PATH", setup_test_db),
            patch(
                "rootcoz.main._match_and_auto_review_failures",
                new_callable=AsyncMock,
                return_value=(1, 1),
            ),
            patch(
                "rootcoz.main._auto_review_child_failures",
                new_callable=AsyncMock,
                return_value=(0, 0),
            ),
            patch(
                "rootcoz.main.storage.get_reviews_for_job",
                new_callable=AsyncMock,
                side_effect=RuntimeError("db locked"),
            ),
            patch("rootcoz.main._create_exporter") as mock_create,
        ):
            await _auto_review_matching_failures(
                "current-job", "my-job", 101, result_data, settings
            )
            mock_create.assert_not_called()
            page = await storage.list_audit_events(action="export.push", limit=20)
            rows = _audit_rows(page)

        assert rows, "a review-outage auto-push suppression must leave an audit row"
        row = rows[0]
        assert row["actor"] == "rootcoz-ai"
        assert row["outcome"] == "failure"
        assert row["details"]["trigger"] == "auto"
        assert row["details"]["reason"] == "reviews_unavailable"
        assert row["details"]["plugin"] == "reportportal"
        assert row["target_id"] == "current-job"


class TestGatingOnlyAutoPushAudit:
    """Greenwave auto-push skips record exact reasons without constructing the exporter."""

    @pytest.mark.parametrize(
        ("enabled", "auth_mode", "waiver", "review_mode", "expected_reason"),
        [
            pytest.param(
                False,
                "",
                _VALID_GREENWAVE_WAIVER,
                "all_ai",
                "greenwave_disabled",
                id="greenwave-disabled",
            ),
            pytest.param(
                True,
                "sso",
                _VALID_GREENWAVE_WAIVER,
                "all_ai",
                "greenwave_sso_mode",
                id="greenwave-sso-mode",
            ),
            pytest.param(
                True,
                "bearer",
                None,
                "all_ai",
                "missing_waiver_metadata",
                id="missing-waiver-metadata",
            ),
            pytest.param(
                True,
                "bearer",
                {"subject_type": "product-build"},
                "all_ai",
                "invalid_waiver_metadata",
                id="invalid-waiver-metadata",
            ),
            pytest.param(
                True,
                "bearer",
                _VALID_GREENWAVE_WAIVER,
                "mixed_human",
                "not_ai_reviewed",
                id="mixed-human-stops-auto-push",
            ),
            pytest.param(
                True,
                "bearer",
                _VALID_GREENWAVE_WAIVER,
                "unreviewed",
                "unreviewed",
                id="unreviewed-stops-auto-push",
            ),
        ],
    )
    async def test_greenwave_auto_push_skip_reasons_are_audited(
        self,
        setup_test_db,
        enabled: bool,
        auth_mode: str,
        waiver: dict | None,
        review_mode: str,
        expected_reason: str,
    ):
        from rootcoz.main import _auto_review_matching_failures

        result_data = {
            "job_name": "my-job",
            "build_number": 101,
            "failures": [
                {
                    "test_name": "test_a",
                    "error": "err",
                    "error_signature": "sig-a",
                    "analysis": {"classification": "INFRASTRUCTURE"},
                },
                {
                    "test_name": "test_b",
                    "error": "err",
                    "error_signature": "sig-b",
                    "analysis": {"classification": "INFRASTRUCTURE"},
                },
            ],
        }
        settings = _greenwave_auto_push_settings(
            "greenwave", enabled=enabled, auth_mode=auth_mode
        )
        assert settings.greenwave_enabled is enabled

        with (
            patch.object(storage, "DB_PATH", setup_test_db),
            patch("rootcoz.main._create_exporter") as mock_create,
        ):
            await _seed_history(setup_test_db, "prev-job", "test_a")
            if review_mode == "all_ai":
                await _seed_history(
                    setup_test_db, "prev-job2", "test_b", error_signature="sig-b"
                )
            elif review_mode == "mixed_human":
                async with aiosqlite.connect(setup_test_db) as db:
                    await db.execute(
                        "INSERT INTO failure_reviews "
                        "(job_id, test_name, child_job_name, child_build_number, "
                        "reviewed, username) VALUES (?, ?, ?, ?, 1, 'human-reviewer')",
                        ("current-job", "test_b", "", 0),
                    )
                    await db.commit()
            await storage.save_result(
                "current-job",
                "https://jenkins.example.com/job/my-job/101/",
                "completed",
                result_data,
                waiver=waiver,
            )

            await _auto_review_matching_failures(
                "current-job", "my-job", 101, result_data, settings
            )
            mock_create.assert_not_called()
            page = await storage.list_audit_events(action="export.push", limit=20)

        rows = _audit_rows(page)
        assert rows, f"expected export.push audit row for {expected_reason}"
        row = rows[0]
        assert row["actor"] == AI_SYSTEM_USERNAME
        assert row["outcome"] == "failure"
        assert row["target_id"] == "current-job"
        assert row["details"]["plugin"] == "greenwave"
        assert row["details"]["trigger"] == "auto"
        assert row["details"]["reason"] == expected_reason

    @pytest.mark.parametrize(
        (
            "exporters",
            "seed_second_failure",
            "register_other_gating",
            "expected_other_plugin",
            "expected_other_reason",
        ),
        [
            pytest.param(
                "reportportal,greenwave",
                False,
                False,
                "reportportal",
                "unreviewed",
                id="rp-suppressed-by-unreviewed-gate",
            ),
            pytest.param(
                "other_gating,greenwave",
                True,
                True,
                "other_gating",
                "gating_exporter_only",
                id="other-gating-exporter-excluded",
            ),
        ],
    )
    async def test_greenwave_skip_audit_preserved_alongside_other_suppressions(
        self,
        setup_test_db,
        exporters: str,
        seed_second_failure: bool,
        register_other_gating: bool,
        expected_other_plugin: str,
        expected_other_reason: str,
    ):
        """Greenwave's missing_waiver_metadata audit row is preserved alongside other suppressions."""
        from rootcoz.main import _auto_review_matching_failures

        class _OtherGatingExporter:
            NAME = "other_gating"
            requires_subject_identifier = True

        result_data = {
            "job_name": "my-job",
            "build_number": 101,
            "failures": [
                {
                    "test_name": "test_a",
                    "error": "err",
                    "error_signature": "sig-a",
                    "analysis": {"classification": "INFRASTRUCTURE"},
                },
                {
                    "test_name": "test_b",
                    "error": "err",
                    "error_signature": "sig-b",
                    "analysis": {"classification": "INFRASTRUCTURE"},
                },
            ],
        }
        settings = _greenwave_auto_push_settings(
            exporters, enabled=True, auth_mode="bearer"
        )
        assert settings.greenwave_enabled is True

        exporter_map = (
            {**main_mod._EXPORTER_CLASSES, "other_gating": _OtherGatingExporter}
            if register_other_gating
            else main_mod._EXPORTER_CLASSES
        )
        with (
            patch.object(storage, "DB_PATH", setup_test_db),
            patch.object(main_mod, "_EXPORTER_CLASSES", exporter_map),
            patch("rootcoz.main._create_exporter") as mock_create,
        ):
            await _seed_history(setup_test_db, "prev-job", "test_a")
            if seed_second_failure:
                await _seed_history(
                    setup_test_db, "prev-job2", "test_b", error_signature="sig-b"
                )
            await storage.save_result(
                "current-job",
                "https://jenkins.example.com/job/my-job/101/",
                "completed",
                result_data,
                waiver=None,
            )

            await _auto_review_matching_failures(
                "current-job", "my-job", 101, result_data, settings
            )
            mock_create.assert_not_called()
            page = await storage.list_audit_events(action="export.push", limit=20)

        rows = _audit_rows(page)
        assert len(rows) == 2
        by_plugin = {r["details"]["plugin"]: r for r in rows}
        assert set(by_plugin) == {"greenwave", expected_other_plugin}

        gw_row = by_plugin["greenwave"]
        assert gw_row["actor"] == AI_SYSTEM_USERNAME
        assert gw_row["outcome"] == "failure"
        assert gw_row["target_id"] == "current-job"
        assert gw_row["details"]["trigger"] == "auto"
        assert gw_row["details"]["reason"] == "missing_waiver_metadata"
        assert gw_row["details"]["suppressed_exporters"] == "greenwave"

        other_row = by_plugin[expected_other_plugin]
        assert other_row["actor"] == AI_SYSTEM_USERNAME
        assert other_row["outcome"] == "failure"
        assert other_row["target_id"] == "current-job"
        assert other_row["details"]["trigger"] == "auto"
        assert other_row["details"]["reason"] == expected_other_reason
        if register_other_gating:
            assert other_row["details"]["suppressed_exporters"] == "other_gating"
