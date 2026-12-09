"""Tests for failure signatures (v1/v2), auto-review, and reserved usernames.

Covers:
- Signature normalization (timestamps, UUIDs, pod names, HTTP headers, pointers)
- Anchor/v2 dual-write, resolution, cross-era matching, and empty-signature guards
- Legacy message/trace fallback (strictly pre-v2 only)
- find_matching_previous_analysis() storage query (human-only, child scoping)
- _auto_review_matching_failures() and auto-push behavior
- rootcoz* username reservation on public registration and admin creation
"""

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiosqlite
import pytest
from starlette.testclient import TestClient

from rootcoz import main as main_mod
from rootcoz import storage
from rootcoz.config import Settings, clear_settings_cache
from rootcoz.engine.core import (
    _expand_group_to_analyses,
    compute_legacy_signature,
    compute_signature,
    get_failure_signature,
    get_legacy_signature,
    normalize_for_signature,
)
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


# ---------------------------------------------------------------------------
# Signature normalization & hashing (v1/v2)
# ---------------------------------------------------------------------------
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
