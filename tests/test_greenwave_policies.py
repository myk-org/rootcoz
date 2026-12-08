"""Tests for Greenwave policy discovery, testcase suggestions, and API routes."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Self
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from rootcoz import settings_registry, storage
from rootcoz.config import (
    Settings,
    clear_db_settings_cache,
    clear_settings_cache,
)
from rootcoz.exporters import greenwave_policies as gw_policies
from rootcoz.exporters.base import ExporterPrerequisiteError
from rootcoz.exporters.greenwave_policies import (
    GreenwavePolicyFetchError,
    clear_policy_cache,
    inspect_greenwave_policies,
    normalize_greenwave_policy_api_base,
    suggest_greenwave_testcases,
)
from tests.conftest import admin_login, make_app_client

POLICY_BASE = "https://greenwave.example.com"
POLICY_API = f"{POLICY_BASE}/api/v1.0"


@pytest.fixture(autouse=True)
def _clean_policy_cache():
    """Keep tests isolated from module-level TTL cache state."""
    clear_policy_cache()
    yield
    clear_policy_cache()


def _make_settings(**overrides: Any) -> Settings:
    """Create a Settings instance without reading ambient .env files."""
    return Settings(_env_file=None, **overrides)


@contextmanager
def _mock_async_http(
    handler: Callable[[httpx.Request], httpx.Response],
):
    """Patch ``httpx.AsyncClient`` in greenwave_policies to use an in-memory MockTransport."""
    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def _factory(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("verify", None)
        kwargs.pop("cert", None)
        return real_async_client(transport=transport, **kwargs)

    with patch.object(gw_policies.httpx, "AsyncClient", side_effect=_factory):
        yield


SAMPLE_POLICIES: list[dict[str, Any]] = [
    {
        "id": "cnv-420-gating",
        "decision_context": "cvp_default",
        "subject_type": "product-build",
        "product_versions": ["hco-bundle-registry-container-v4.20.*"],
        "rules": [
            {
                "type": "PassingTestCaseRule",
                "test_case_name": "cnv-qe.product-build.tier-2.network-gating",
            },
            {
                "type": "PassingTestCaseRule",
                "test_case_name": "cnv-qe.product-build.tier-1.storage-gating",
            },
            {"type": "RemoteRule", "test_case_name": None},
            {"type": "RemoteRule"},
            None,
        ],
    },
    {
        "id": "cnv-50-gating",
        "decision_context": "cvp_release",
        "subject_type": "product-build",
        "product_versions": ["hco-bundle-registry-container-v5.0.*", "*"],
        "rules": [
            {
                "type": "PassingTestCaseRule",
                "test_case_name": "cnv-qe.product-build.tier-2.compute-gating",
            },
        ],
    },
    {
        "id": "fedora-koji-gating",
        "decision_context": "bodhi_update_push_stable",
        "subject_type": "koji_build",
        "product_versions": ["fedora-42"],
        "rules": [
            {
                "type": "PassingTestCaseRule",
                "test_case_name": "fedora-ci.koji-build.rpminspect.static-analysis",
            },
        ],
    },
]


class TestPolicyUrlNormalizationAndValidation:
    """URL normalization and unsafe URL rejection."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("https://gw.example.com", "https://gw.example.com/api/v1.0"),
            ("https://gw.example.com/", "https://gw.example.com/api/v1.0"),
            ("https://gw.example.com/api/v1.0", "https://gw.example.com/api/v1.0"),
            ("https://gw.example.com/api/v1.0/", "https://gw.example.com/api/v1.0"),
            (
                "https://gw.example.com/api/v1.0/policies",
                "https://gw.example.com/api/v1.0",
            ),
            (
                "https://gw.example.com/api/v1.0/policies/",
                "https://gw.example.com/api/v1.0",
            ),
            (
                "https://gw.example.com/api/v1.0/decision",
                "https://gw.example.com/api/v1.0",
            ),
            (
                "https://gw.example.com/api/v1.0/decision/",
                "https://gw.example.com/api/v1.0",
            ),
            ("https://gw.example.com/policies", "https://gw.example.com/api/v1.0"),
            ("https://gw.example.com/decision", "https://gw.example.com/api/v1.0"),
            ("http://127.0.0.1:8080", "http://127.0.0.1:8080/api/v1.0"),
        ],
    )
    def test_normalize_greenwave_policy_api_base(self, raw: str, expected: str):
        assert normalize_greenwave_policy_api_base(raw) == expected

    @pytest.mark.parametrize(
        "bad_url",
        [
            "",
            "   ",
            "https://user:secret@gw.example.com",  # pragma: allowlist secret
            "https://gw.example.com?token=abc",
            "https://gw.example.com#frag",
            "http://gw.example.com",
            "ftp://gw.example.com",
            "not-a-url",
        ],
    )
    @pytest.mark.asyncio
    async def test_inspect_rejects_invalid_or_unsafe_policy_url(self, bad_url: str):
        settings = _make_settings()
        with pytest.raises(ExporterPrerequisiteError, match="GREENWAVE_POLICY_URL"):
            await inspect_greenwave_policies(settings, policy_url=bad_url)

    @pytest.mark.asyncio
    async def test_inspect_requires_policy_url_when_settings_unset(self):
        settings = _make_settings(greenwave_policy_url=None)
        with pytest.raises(ExporterPrerequisiteError, match="not configured"):
            await inspect_greenwave_policies(settings)


class TestPolicyCache:
    """TTL caching, LRU bounded eviction, and explicit cache clearing."""

    @pytest.mark.asyncio
    async def test_second_call_hits_cache_and_clear_refetches(self):
        call_count = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal call_count
            call_count += 1
            assert str(request.url) == f"{POLICY_API}/policies"
            return httpx.Response(200, json={"policies": SAMPLE_POLICIES})

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            first = await inspect_greenwave_policies(settings)
            second = await inspect_greenwave_policies(settings, query="cnv")
            assert call_count == 1
            assert first["total_policies"] == 3
            assert second["matched_policies"] == 2

            clear_policy_cache()
            await inspect_greenwave_policies(settings)
            assert call_count == 2

    @pytest.mark.asyncio
    async def test_ttl_expiration_refetches(self, monkeypatch: pytest.MonkeyPatch):
        call_count = 0
        now = [1000.0]
        monkeypatch.setattr(gw_policies.time, "monotonic", lambda: now[0])

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal call_count
            call_count += 1
            return httpx.Response(200, json={"policies": []})

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            await inspect_greenwave_policies(settings)
            assert call_count == 1
            # Still within TTL
            now[0] += gw_policies._POLICY_CACHE_TTL_SECONDS - 1
            await inspect_greenwave_policies(settings)
            assert call_count == 1
            # Past TTL
            now[0] += 2
            await inspect_greenwave_policies(settings)
            assert call_count == 2

    @pytest.mark.asyncio
    async def test_bounded_lru_eviction(self):
        requested_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested_urls.append(str(request.url))
            return httpx.Response(200, json={"policies": []})

        settings = _make_settings()
        max_entries = gw_policies._POLICY_CACHE_MAX_ENTRIES
        with _mock_async_http(handler):
            for idx in range(max_entries + 2):
                await inspect_greenwave_policies(
                    settings, policy_url=f"https://gw-{idx}.example.com"
                )
            assert len(gw_policies._policy_cache) == max_entries
            # Oldest entries (0 and 1) were evicted; newest remains cached
            assert (
                "https://gw-0.example.com/api/v1.0",
                True,
                "",
            ) not in gw_policies._policy_cache
            assert (
                "https://gw-1.example.com/api/v1.0",
                True,
                "",
            ) not in gw_policies._policy_cache
            assert (
                f"https://gw-{max_entries + 1}.example.com/api/v1.0",
                True,
                "",
            ) in gw_policies._policy_cache
            # Re-fetching evicted gw-0 triggers a fresh HTTP request
            before = len(requested_urls)
            await inspect_greenwave_policies(
                settings, policy_url="https://gw-0.example.com"
            )
            assert len(requested_urls) == before + 1

    @pytest.mark.asyncio
    async def test_tls_settings_change_misses_policy_cache(self, tmp_path: Path):
        call_count = 0
        ca_dir_a = tmp_path / "ca-a"
        ca_dir_b = tmp_path / "ca-b"
        ca_dir_a.mkdir()
        ca_dir_b.mkdir()

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal call_count
            call_count += 1
            return httpx.Response(200, json={"policies": []})

        base_tls = _make_settings(
            greenwave_policy_url=POLICY_BASE,
            greenwave_verify_ssl=True,
            greenwave_ca_bundle=None,
        )
        no_verify = _make_settings(
            greenwave_policy_url=POLICY_BASE,
            greenwave_verify_ssl=False,
            greenwave_ca_bundle=None,
        )
        ca_a = _make_settings(
            greenwave_policy_url=POLICY_BASE,
            greenwave_verify_ssl=True,
            greenwave_ca_bundle=str(ca_dir_a),
        )
        ca_b = _make_settings(
            greenwave_policy_url=POLICY_BASE,
            greenwave_verify_ssl=True,
            greenwave_ca_bundle=str(ca_dir_b),
        )

        with _mock_async_http(handler):
            await inspect_greenwave_policies(base_tls)
            await inspect_greenwave_policies(base_tls)
            assert call_count == 1

            await inspect_greenwave_policies(no_verify)
            assert call_count == 2

            await inspect_greenwave_policies(ca_a)
            assert call_count == 3

            await inspect_greenwave_policies(ca_b)
            assert call_count == 4

            # Prior TLS key remains cached
            await inspect_greenwave_policies(ca_a)
            assert call_count == 4

        assert set(gw_policies._policy_cache) == {
            (POLICY_API, True, ""),
            (POLICY_API, False, ""),
            (POLICY_API, True, str(ca_dir_a)),
            (POLICY_API, True, str(ca_dir_b)),
        }

    @pytest.mark.asyncio
    async def test_settings_save_and_reset_invalidate_policy_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        db_path = tmp_path / "policy_cache_invalidation.db"
        ca_dir = tmp_path / "ca-bundle"
        ca_dir.mkdir()
        monkeypatch.setattr(storage, "DB_PATH", db_path)
        clear_db_settings_cache()
        clear_settings_cache()
        await storage.init_db()

        hooks = settings_registry.SettingsRuntimeHooks(
            apply_log_file=lambda: None,
            sync_transcript_recording=AsyncMock(return_value=True),
            broadcast_change=lambda: None,
            exporter_names=list,
            live_provider_spellings=AsyncMock(return_value={}),
            deployment_authenticated_providers=AsyncMock(return_value=frozenset()),
        )

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"policies": SAMPLE_POLICIES})

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        try:
            with _mock_async_http(handler):
                for key, value in (
                    ("greenwave_policy_url", "https://gw-updated.example.com"),
                    ("greenwave_verify_ssl", "false"),
                    ("greenwave_ca_bundle", str(ca_dir)),
                ):
                    await inspect_greenwave_policies(settings)
                    assert len(gw_policies._policy_cache) == 1

                    await settings_registry.save_settings_to_db(
                        {key: value}, "admin", hooks=hooks
                    )
                    assert gw_policies._policy_cache == {}, key

                    await inspect_greenwave_policies(settings)
                    assert len(gw_policies._policy_cache) == 1

                    await settings_registry.reset_setting(key, "admin", hooks=hooks)
                    assert gw_policies._policy_cache == {}, key

                # Unrelated settings do not flush the policy cache
                await inspect_greenwave_policies(settings)
                assert len(gw_policies._policy_cache) == 1
                await settings_registry.save_settings_to_db(
                    {"greenwave_subject_type": "koji_build"}, "admin", hooks=hooks
                )
                assert len(gw_policies._policy_cache) == 1
                await settings_registry.reset_setting(
                    "greenwave_subject_type", "admin", hooks=hooks
                )
                assert len(gw_policies._policy_cache) == 1
        finally:
            clear_db_settings_cache()
            clear_settings_cache()


class TestInspectGreenwavePolicies:
    """inspect_greenwave_policies filtering, synthesis, sanitization, and error handling."""

    @pytest.mark.asyncio
    async def test_synthesizes_cnv_prefix_skips_remote_rules_and_keeps_testcase_blank(
        self,
    ):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "GET"
            assert str(request.url) == f"{POLICY_API}/policies"
            return httpx.Response(200, json={"policies": SAMPLE_POLICIES})

        settings = _make_settings(greenwave_policy_url=POLICY_API)
        with _mock_async_http(handler):
            res = await inspect_greenwave_policies(settings, query="hco-bundle")

        assert res["policy_url"] == POLICY_API
        assert res["query"] == "hco-bundle"
        assert res["matched_policies"] == 2
        assert res["total_policies"] == 3
        assert res["subject_types"] == ["product-build"]
        # Wildcard "*" dropped when specific patterns exist
        assert res["product_version_patterns"] == [
            "hco-bundle-registry-container-v4.20.*",
            "hco-bundle-registry-container-v5.0.*",
        ]
        # None and RemoteRule entries are skipped cleanly
        assert res["testcases"] == [
            "cnv-qe.product-build.tier-1.storage-gating",
            "cnv-qe.product-build.tier-2.compute-gating",
            "cnv-qe.product-build.tier-2.network-gating",
        ]
        assert res["suggested_defaults"] == {
            "greenwave_subject_type": "product-build",
            "greenwave_default_subject_identifier": (
                "hco-bundle-registry-container-{tag}"
            ),
            "greenwave_default_product_version": (
                "hco-bundle-registry-container-{ver}"
            ),
            "greenwave_default_testcase": "",
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("query", "expected_matched"),
        [
            ("CNV-420-GATING", 1),  # matches id
            ("bodhi_update_push", 1),  # matches decision_context
            ("fedora-42", 1),  # matches product_versions
            ("storage-gating", 1),  # matches test_case_name
            ("nonexistent-xyz", 0),
        ],
    )
    async def test_query_filters_across_all_policy_fields(
        self, query: str, expected_matched: int
    ):
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"policies": SAMPLE_POLICIES})

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            res = await inspect_greenwave_policies(settings, query=query)
        assert res["matched_policies"] == expected_matched
        assert res["total_policies"] == 3

    @pytest.mark.asyncio
    async def test_zero_match_query_clears_all_suggested_defaults(self):
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"policies": SAMPLE_POLICIES})

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            res = await inspect_greenwave_policies(settings, query="no-such-project")

        assert res["matched_policies"] == 0
        assert res["total_policies"] == len(SAMPLE_POLICIES)
        assert res["subject_types"] == []
        assert res["product_version_patterns"] == []
        assert res["testcases"] == []
        assert res["suggested_defaults"] == {
            "greenwave_subject_type": "",
            "greenwave_default_subject_identifier": "",
            "greenwave_default_product_version": "",
            "greenwave_default_testcase": "",
        }

    @pytest.mark.asyncio
    async def test_malformed_upstream_policy_types_handled_cleanly(self):
        malformed_policies: list[Any] = [
            "not-a-dict",
            123,
            None,
            {
                "id": 999,
                "decision_context": ["bad-ctx"],
                "subject_type": {"nested": "bad"},
                "product_versions": "not-a-list",
                "rules": "not-a-list",
            },
            {
                "id": ["list-id"],
                "decision_context": 42,
                "subject_type": 7,
                "product_versions": [123, None, {"pv": "bad"}],
                "rules": ["not-a-dict", 42, None, {"test_case_name": 123}],
            },
            {
                "id": "valid-policy",
                "decision_context": "cvp_default",
                "subject_type": "product-build",
                "product_versions": [None, "acme-pkg-v1.0.*", 456],
                "rules": [
                    "bad-rule",
                    {"test_case_name": ["not-a-str"]},
                    {"test_case_name": "acme.tier-1.smoke"},
                ],
            },
        ]

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"policies": malformed_policies})

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            unfiltered = await inspect_greenwave_policies(settings)
            filtered = await inspect_greenwave_policies(settings, query="valid-policy")

        assert unfiltered["total_policies"] == 3
        assert unfiltered["subject_types"] == ["product-build"]
        assert unfiltered["product_version_patterns"] == ["acme-pkg-v1.0.*"]
        assert unfiltered["testcases"] == ["acme.tier-1.smoke"]
        assert filtered["matched_policies"] == 1
        assert filtered["testcases"] == ["acme.tier-1.smoke"]

    @pytest.mark.asyncio
    async def test_dominant_subject_type_and_sanitization(self):
        dirty_policies = [
            {
                "id": "p1",
                "subject_type": "product-build\u200b\x00",
                "product_versions": [
                    "https://u:p@pkg.example/v1.0-*"
                ],  # pragma: allowlist secret
                "rules": [
                    {"test_case_name": "tc.one\x07\n"},
                    {"test_case_name": None},
                ],
            },
            {
                "id": "p2",
                "subject_type": "product-build",
                "product_versions": [
                    "https://u:p@pkg.example/v2.0-*"
                ],  # pragma: allowlist secret
                "rules": [{"test_case_name": "tc.two"}],
            },
            {
                "id": "p3",
                "subject_type": "koji_build",
                "product_versions": ["*"],
                "rules": [{"test_case_name": "tc.three"}],
            },
        ]

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=dirty_policies)

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            res = await inspect_greenwave_policies(settings)

        assert res["suggested_defaults"]["greenwave_subject_type"] == "product-build"
        assert res["subject_types"] == ["koji_build", "product-build"]
        assert "tc.one" in res["testcases"]
        # Control chars and embedded URL credentials stripped
        serialized = str(res)
        assert "\x00" not in serialized
        assert "\u200b" not in serialized
        assert "u:p@" not in serialized

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("response_factory", "match_msg"),
        [
            (lambda: httpx.Response(503, text="down"), "HTTP 503"),
            (lambda: httpx.Response(200, content=b"{not-json"), "invalid JSON"),
            (
                lambda: httpx.Response(200, json={"unexpected": "shape"}),
                "did not contain a 'policies' list",
            ),
        ],
    )
    async def test_upstream_errors_raise_policy_fetch_error(
        self, response_factory: Callable[[], httpx.Response], match_msg: str
    ):
        def handler(_request: httpx.Request) -> httpx.Response:
            return response_factory()

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with (
            _mock_async_http(handler),
            pytest.raises(GreenwavePolicyFetchError, match=match_msg),
        ):
            await inspect_greenwave_policies(settings)

    @pytest.mark.asyncio
    async def test_network_error_scrubs_paths_and_credentials(self):
        settings = _make_settings(
            greenwave_policy_url=POLICY_BASE,
            greenwave_keytab_path="/etc/krb5/secret/service.keytab",
        )

        def handler(_request: httpx.Request) -> httpx.Response:
            bad_url = "https://" + "bob:s3cr3t" + "@gw.example.com"
            raise httpx.ConnectError(
                f"failed {bad_url} with /etc/krb5/secret/service.keytab"
            )

        with (
            _mock_async_http(handler),
            pytest.raises(GreenwavePolicyFetchError) as exc_info,
        ):
            await inspect_greenwave_policies(settings)
        msg = str(exc_info.value)
        assert "Failed to fetch Greenwave policies" in msg
        assert "bob:s3cr3t" not in msg
        assert "/etc/krb5/secret/service.keytab" not in msg


class TestSuggestGreenwaveTestcases:
    """suggest_greenwave_testcases filtering, parallel /decision ranking, and fail-soft."""

    @pytest.mark.asyncio
    async def test_unconfigured_returns_immediately_without_http(self):
        settings = _make_settings(greenwave_policy_url=None)
        with patch.object(gw_policies.httpx, "AsyncClient") as mock_client:
            res = await suggest_greenwave_testcases(
                settings,
                job_name="cnv-network-tier2",
                product_version="hco-bundle-registry-container-v4.20.0",
                subject_identifier="hco-bundle-registry-container-v4.20.0.rhel9-12",
            )
        mock_client.assert_not_called()
        assert res == {
            "configured": False,
            "recommended_testcase": "",
            "candidates": [],
            "decision_checked": False,
        }

    @pytest.mark.asyncio
    async def test_prefers_specific_product_version_over_wildcard_and_filters_subject_type(
        self,
    ):
        policies = [
            {
                "id": "specific-cnv",
                "decision_context": "ctx_specific",
                "subject_type": "product-build",
                "product_versions": ["hco-bundle-registry-container-v4.20.*"],
                "rules": [{"test_case_name": "cnv.specific.network"}],
            },
            {
                "id": "wildcard-pb",
                "decision_context": "ctx_wildcard",
                "subject_type": "product-build",
                "product_versions": ["*"],
                "rules": [{"test_case_name": "generic.wildcard.check"}],
            },
            {
                "id": "other-subject-type",
                "decision_context": "ctx_koji",
                "subject_type": "koji_build",
                "product_versions": ["hco-bundle-registry-container-v4.20.*"],
                "rules": [{"test_case_name": "koji.wrong.subject"}],
            },
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            return httpx.Response(200, json={"unsatisfied_requirements": []})

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            specific = await suggest_greenwave_testcases(
                settings,
                job_name="network-gating",
                subject_type="product-build",
                product_version="hco-bundle-registry-container-v4.20.5",
                subject_identifier="hco-bundle-registry-container-v4.20.5.rhel9-1",
            )
            # Falls back to "*" when no specific pattern matches
            fallback = await suggest_greenwave_testcases(
                settings,
                job_name="generic-check",
                subject_type="product-build",
                product_version="unrelated-product-v1.0",
                subject_identifier="unrelated-product-v1.0-1",
            )

        assert [c["testcase"] for c in specific["candidates"]] == [
            "cnv.specific.network"
        ]
        assert specific["candidates"][0]["policy_id"] == "specific-cnv"
        assert specific["recommended_testcase"] == "cnv.specific.network"
        assert [c["testcase"] for c in fallback["candidates"]] == [
            "generic.wildcard.check"
        ]
        assert fallback["candidates"][0]["policy_id"] == "wildcard-pb"

    @pytest.mark.asyncio
    async def test_parallel_decision_ranking_and_token_tier_tiebreakers(self):
        policies = [
            {
                "id": "p-ctx-a",
                "decision_context": "ctx_a",
                "subject_type": "product-build",
                "product_versions": ["hco-bundle-registry-container-v5.0.*"],
                "rules": [
                    {"test_case_name": "cnv.tier-1.storage-gating"},
                    {"test_case_name": "cnv.tier-2.network-gating"},
                    {"test_case_name": "cnv.tier-2.storage-gating"},
                    {"test_case_name": "cnv.tier-3.compute-gating"},
                ],
            },
            {
                "id": "p-ctx-b",
                "decision_context": "ctx_b",
                "subject_type": "product-build",
                "product_versions": ["hco-bundle-registry-container-v5.0.*"],
                "rules": [
                    {"test_case_name": "cnv.tier-2.network-gating"},
                    {"test_case_name": "cnv.tier-1.smoke"},
                ],
            },
        ]
        decision_contexts_called: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            assert request.method == "POST"
            assert request.url.path.endswith("/decision")
            body = request.read()
            import json

            payload = json.loads(body)
            ctx = payload["decision_context"]
            decision_contexts_called.append(ctx)
            if ctx == "ctx_a":
                return httpx.Response(
                    200,
                    json={
                        "policies_satisfied": False,
                        "unsatisfied_requirements": [
                            {
                                "type": "test-result-missing",
                                "testcase": "cnv.tier-2.network-gating",
                            },
                            {
                                "type": "test-result-missing",
                                "testcase": "cnv.tier-2.storage-gating",
                            },
                            {
                                "type": "test-result-failed",
                                "testcase": "cnv.tier-1.storage-gating",
                            },
                        ],
                    },
                )
            # ctx_b upgrades network-gating to failed (should win over missing in ctx_a)
            return httpx.Response(
                200,
                json={
                    "policies_satisfied": False,
                    "unsatisfied_requirements": [
                        {
                            "type": "test-result-failed",
                            "testcase": "cnv.tier-2.network-gating",
                        },
                        {
                            "type": "test-result-missing",
                            "testcase": "cnv.tier-1.smoke",
                        },
                        {
                            "type": "test-result-missing",
                            "testcase": "cnv.remote.decision-only",
                        },
                    ],
                },
            )

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            res = await suggest_greenwave_testcases(
                settings,
                job_name="cnv-5.0-network-suite",
                tier="2",
                team="network",
                subject_type="product-build",
                product_version="hco-bundle-registry-container-v5.0.1",
                subject_identifier="hco-bundle-registry-container-v5.0.1.rhel9-32",
            )

        assert sorted(decision_contexts_called) == ["ctx_a", "ctx_b"]
        assert res["configured"] is True
        assert res["decision_checked"] is True
        assert all("policy_id" in c for c in res["candidates"])
        ordered = [
            (c["testcase"], c["status"], c["policy_id"]) for c in res["candidates"]
        ]
        # failed > missing > policy; within failed, tier-2 + network token beats tier-1 storage
        # /decision-only candidates carry an empty policy_id
        assert ordered == [
            ("cnv.tier-2.network-gating", "failed", "p-ctx-b"),
            ("cnv.tier-1.storage-gating", "failed", "p-ctx-a"),
            ("cnv.tier-2.storage-gating", "missing", "p-ctx-a"),
            ("cnv.tier-1.smoke", "missing", "p-ctx-b"),
            ("cnv.remote.decision-only", "missing", ""),
            ("cnv.tier-3.compute-gating", "policy", "p-ctx-a"),
        ]
        assert res["recommended_testcase"] == "cnv.tier-2.network-gating"
        # Verify tier-2 bonus gave tier-2.storage-gating a higher score than tier-1.smoke
        scores = {c["testcase"]: c["score"] for c in res["candidates"]}
        assert scores["cnv.tier-2.network-gating"] > scores["cnv.tier-1.storage-gating"]
        assert scores["cnv.tier-2.storage-gating"] > scores["cnv.tier-1.smoke"]

    @pytest.mark.asyncio
    async def test_fail_soft_when_decision_fails_or_times_out(self):
        policies = [
            {
                "id": "p1",
                "decision_context": "ctx_timeout",
                "subject_type": "product-build",
                "product_versions": ["hco-bundle-registry-container-v5.0.*"],
                "rules": [
                    {"test_case_name": "cnv.tier-2.network-gating"},
                ],
            }
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            raise httpx.ReadTimeout("decision timed out")

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            res = await suggest_greenwave_testcases(
                settings,
                job_name="network-gating",
                tier="tier-2",
                subject_type="product-build",
                product_version="hco-bundle-registry-container-v5.0.1",
                subject_identifier="hco-bundle-registry-container-v5.0.1.rhel9-32",
            )

        assert res["configured"] is True
        assert res["decision_checked"] is False
        assert len(res["candidates"]) == 1
        assert res["candidates"][0]["testcase"] == "cnv.tier-2.network-gating"
        assert res["candidates"][0]["status"] == "policy"
        assert res["candidates"][0]["policy_id"] == "p1"
        assert res["candidates"][0]["score"] > 0
        assert res["recommended_testcase"] == "cnv.tier-2.network-gating"

    @pytest.mark.asyncio
    async def test_recommended_testcase_blank_when_only_zero_score_policy_candidates(
        self,
    ):
        policies = [
            {
                "id": "p1",
                "decision_context": "ctx_a",
                "subject_type": "product-build",
                "product_versions": ["hco-bundle-registry-container-v5.0.*"],
                "rules": [
                    {"test_case_name": "alpha.unrelated.check"},
                    {"test_case_name": "beta.other.check"},
                ],
            }
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            return httpx.Response(
                200, json={"policies_satisfied": True, "unsatisfied_requirements": []}
            )

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            res = await suggest_greenwave_testcases(
                settings,
                job_name="completely-different-pipeline",
                team="storage",
                subject_type="product-build",
                product_version="hco-bundle-registry-container-v5.0.1",
                subject_identifier="hco-bundle-registry-container-v5.0.1.rhel9-32",
            )

        assert res["decision_checked"] is True
        assert len(res["candidates"]) == 2
        assert all(
            c["status"] == "policy" and c["score"] == 0 and c["policy_id"] == "p1"
            for c in res["candidates"]
        )
        assert res["recommended_testcase"] == ""

    @pytest.mark.asyncio
    async def test_malformed_upstream_types_in_policies_and_decision_handled_cleanly(
        self,
    ):
        import json

        policies: list[Any] = [
            "not-a-dict",
            None,
            {
                "id": 123,
                "decision_context": 456,
                "subject_type": ["product-build"],
                "product_versions": "v5.0.*",
                "rules": "not-a-list",
            },
            {
                "id": ["bad-id"],
                "decision_context": "ctx_nonlist_reqs",
                "subject_type": "product-build",
                "product_versions": [None, "hco-bundle-v5.0.*", 99],
                "rules": ["bad-rule", {"test_case_name": 789}],
            },
            {
                "id": "valid-p",
                "decision_context": "ctx_mixed_reqs",
                "subject_type": "product-build",
                "product_versions": ["hco-bundle-v5.0.*"],
                "rules": [
                    None,
                    {"test_case_name": ["not-a-str"]},
                    {"test_case_name": "cnv.valid.network"},
                ],
            },
            {
                "id": "valid-list-body",
                "decision_context": "ctx_list_body",
                "subject_type": "product-build",
                "product_versions": ["hco-bundle-v5.0.*"],
                "rules": [],
            },
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            ctx = json.loads(request.read())["decision_context"]
            if ctx == "ctx_nonlist_reqs":
                return httpx.Response(
                    200, json={"unsatisfied_requirements": "not-a-list"}
                )
            if ctx == "ctx_list_body":
                return httpx.Response(200, json=["not-a-dict"])
            return httpx.Response(
                200,
                json={
                    "unsatisfied_requirements": [
                        "not-a-dict",
                        None,
                        42,
                        {"type": 123, "testcase": "ignored.bad.type"},
                        {"type": "test-result-failed", "testcase": 456},
                        {"type": "test-result-missing", "testcase": ["not-a-str"]},
                        {
                            "type": "test-result-failed",
                            "testcase": "cnv.valid.network",
                        },
                        {
                            "type": "test-result-missing",
                            "testcase": "cnv.decision.only",
                        },
                    ]
                },
            )

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            res = await suggest_greenwave_testcases(
                settings,
                job_name="network-job",
                subject_type="product-build",
                product_version="hco-bundle-v5.0.1",
                subject_identifier="hco-bundle-v5.0.1.rhel9-1",
            )

        assert res["configured"] is True
        assert res["decision_checked"] is True
        assert [
            (c["testcase"], c["status"], c["policy_id"]) for c in res["candidates"]
        ] == [
            ("cnv.valid.network", "failed", "valid-p"),
            ("cnv.decision.only", "missing", ""),
        ]

    @pytest.mark.asyncio
    async def test_decision_probe_propagates_cancelled_error(self):
        class _CancellingClient:
            async def __aenter__(self) -> Self:
                return self

            async def __aexit__(self, *_args: object) -> None:
                return None

            async def post(self, *_args: Any, **_kwargs: Any) -> httpx.Response:
                raise asyncio.CancelledError()

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with (
            patch.object(
                gw_policies.httpx,
                "AsyncClient",
                return_value=_CancellingClient(),
            ),
            pytest.raises(asyncio.CancelledError),
        ):
            await gw_policies._query_decision_contexts(
                settings,
                api_base=POLICY_API,
                decision_contexts=["ctx_a", "ctx_b"],
                subject_type="product-build",
                product_version="hco-bundle-v5.0.1",
                subject_identifier="hco-bundle-v5.0.1.rhel9-1",
            )


def _create_viewer_and_login(client) -> None:
    """Create a viewer user as admin and switch the client session to that viewer."""
    admin_login(client)
    created = client.post(
        "/api/admin/users/create",
        json={"username": "viewer1", "role": "viewer"},
    )
    assert created.status_code in (200, 201), created.text
    api_key = created.json()["api_key"]
    client.post("/api/auth/logout")
    resp = client.post(
        "/api/auth/login", json={"username": "viewer1", "api_key": api_key}
    )
    assert resp.status_code == 200, resp.text


class TestGreenwavePolicyApiEndpoints:
    """Integration tests for /api/admin/greenwave/policies, /greenwave-suggestions, and /api/capabilities."""

    def test_admin_policies_endpoint_auth_and_validation_and_upstream_errors(
        self, tmp_path: Path
    ):
        db_path = tmp_path / "gw_admin_policies.db"
        env = {
            "GREENWAVE_POLICY_URL": POLICY_BASE,
            "GREENWAVE_KEYTAB_PATH": "/etc/krb5/private/secret.keytab",
        }
        for client in make_app_client(db_path, env):
            # 1. Unauthenticated -> 403 (admin middleware check)
            assert client.get("/api/admin/greenwave/policies").status_code == 403

            # 2. Viewer -> 403
            _create_viewer_and_login(client)
            assert client.get("/api/admin/greenwave/policies").status_code == 403

            # 3. Admin -> 200 with query + policy_url override
            admin_login(client)

            def ok_handler(request: httpx.Request) -> httpx.Response:
                assert (
                    str(request.url) == "https://override.example.com/api/v1.0/policies"
                )
                return httpx.Response(200, json={"policies": SAMPLE_POLICIES})

            with _mock_async_http(ok_handler):
                resp = client.get(
                    "/api/admin/greenwave/policies",
                    params={
                        "query": "hco-bundle",
                        "policy_url": "https://override.example.com",
                    },
                )
            assert resp.status_code == 200
            data = resp.json()
            assert data["policy_url"] == "https://override.example.com/api/v1.0"
            assert data["matched_policies"] == 2
            assert data["suggested_defaults"]["greenwave_default_testcase"] == ""

            # 4. Invalid / unsafe policy_url -> 422
            bad_resp = client.get(
                "/api/admin/greenwave/policies",
                params={
                    "policy_url": "https://" + "u:pass" + "@evil.example.com",
                },
            )
            assert bad_resp.status_code == 422
            assert "GREENWAVE_POLICY_URL" in bad_resp.json()["detail"]

            # 5. Upstream fetch error -> 502 with scrubbed error (no secrets/paths)
            clear_policy_cache()
            fake_pw = "pw-token-for-test"

            def fail_handler(
                _request: httpx.Request, pw: str = fake_pw
            ) -> httpx.Response:
                bad_url = "https://" + "alice:" + pw + "@gw.example.com"
                raise httpx.ConnectError(
                    f"connect failed {bad_url} using /etc/krb5/private/secret.keytab"
                )

            with _mock_async_http(fail_handler):
                err_resp = client.get("/api/admin/greenwave/policies")
            assert err_resp.status_code == 502
            detail = err_resp.json()["detail"]
            assert fake_pw not in detail
            assert "alice:" not in detail
            assert "/etc/krb5/private/secret.keytab" not in detail

        # 6. Missing CA bundle TLS setup failure -> 502 with scrubbed CA path
        db_bad_ca = tmp_path / "gw_admin_bad_ca.db"
        env_bad_ca = {
            "GREENWAVE_POLICY_URL": POLICY_BASE,
            "GREENWAVE_CA_BUNDLE": "/etc/pki/private/nonexistent-ca.pem",
        }
        for client in make_app_client(db_bad_ca, env_bad_ca):
            admin_login(client)
            tls_resp = client.get("/api/admin/greenwave/policies")
            assert tls_resp.status_code == 502
            assert (
                "/etc/pki/private/nonexistent-ca.pem" not in tls_resp.json()["detail"]
            )

    def test_results_greenwave_suggestions_auth_child_scope_fail_soft_and_ignores_caller_url(
        self, tmp_path: Path
    ):
        db_path = tmp_path / "gw_suggestions.db"
        env = {
            "GREENWAVE_POLICY_URL": POLICY_BASE,
            "GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER": (
                "hco-bundle-registry-container-{tag}"
            ),
            "GREENWAVE_DEFAULT_PRODUCT_VERSION": (
                "hco-bundle-registry-container-{ver}"
            ),
        }

        async def _seed() -> None:
            await storage.save_result(
                job_id="job-gw-1",
                jenkins_url="https://jenkins.example.com/job/cnv-pipe/10/",
                status="completed",
                result={
                    "job_name": "cnv-pipe",
                    "build_number": 10,
                    "tags": ["ruthn", "v5.0.1.rhel9-32"],
                    "failures": [],
                    "child_job_analyses": [
                        {
                            "job_name": "cnv-5.0-network-gating",
                            "build_number": 42,
                            "failures": [],
                        }
                    ],
                },
            )

        for client in make_app_client(db_path, env):
            asyncio.run(_seed())

            # 1. Unauthenticated -> 401
            assert (
                client.get("/api/results/job-gw-1/greenwave-suggestions").status_code
                == 401
            )

            # 2. Viewer+ auth succeeds & ignores caller-supplied policy_url query param
            _create_viewer_and_login(client)
            seen_hosts: list[str] = []

            def ok_handler(
                request: httpx.Request, hosts: list[str] = seen_hosts
            ) -> httpx.Response:
                hosts.append(request.url.host)
                if request.url.path.endswith("/policies"):
                    return httpx.Response(
                        200,
                        json={
                            "policies": [
                                {
                                    "id": "cnv-50",
                                    "decision_context": "cvp_release",
                                    "subject_type": "product-build",
                                    "product_versions": [
                                        "hco-bundle-registry-container-v5.0.*"
                                    ],
                                    "rules": [
                                        {
                                            "test_case_name": "cnv-qe.tier-2.network-gating"
                                        }
                                    ],
                                }
                            ]
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "policies_satisfied": False,
                        "unsatisfied_requirements": [
                            {
                                "type": "test-result-failed",
                                "testcase": "cnv-qe.tier-2.network-gating",
                            }
                        ],
                    },
                )

            with (
                _mock_async_http(ok_handler),
                patch(
                    "rootcoz.main.storage.get_job_metadata",
                    new_callable=AsyncMock,
                    return_value={"tier": "2", "team": "network"},
                ),
            ):
                resp = client.get(
                    "/api/results/job-gw-1/greenwave-suggestions",
                    params={
                        "child_job_name": "cnv-5.0-network-gating",
                        "child_build_number": 42,
                        # Must be ignored — server uses settings.greenwave_policy_url only
                        "policy_url": "https://evil.attacker.example.com",
                    },
                )
            assert resp.status_code == 200
            body = resp.json()
            assert seen_hosts and all(h == "greenwave.example.com" for h in seen_hosts)
            assert body["configured"] is True
            assert body["decision_checked"] is True
            assert (
                body["subject_identifier"]
                == "hco-bundle-registry-container-v5.0.1.rhel9-32"
            )
            assert body["product_version"] == "hco-bundle-registry-container-v5.0.1"
            assert body["recommended_testcase"] == "cnv-qe.tier-2.network-gating"

            # 3. Unknown job -> 404; invalid child scope -> 400
            assert (
                client.get(
                    "/api/results/does-not-exist/greenwave-suggestions"
                ).status_code
                == 404
            )
            bad_child = client.get(
                "/api/results/job-gw-1/greenwave-suggestions",
                params={"child_job_name": "nonexistent-child"},
            )
            assert bad_child.status_code == 400

            # 4. Fail-soft HTTP 200 on upstream Greenwave failure
            clear_policy_cache()

            def fail_handler(_request: httpx.Request) -> httpx.Response:
                return httpx.Response(503, text="upstream down")

            with _mock_async_http(fail_handler):
                soft = client.get(
                    "/api/results/job-gw-1/greenwave-suggestions",
                    params={
                        "subject_identifier": "override-subj",
                        "product_version": "override-pv",
                    },
                )
            assert soft.status_code == 200
            soft_body = soft.json()
            assert soft_body["configured"] is True
            assert soft_body["subject_identifier"] == "override-subj"
            assert soft_body["product_version"] == "override-pv"
            assert soft_body["candidates"] == []
            assert soft_body["recommended_testcase"] == ""
            assert soft_body["decision_checked"] is False
            assert "HTTP 503" in soft_body["error"]

    def test_capabilities_exposes_greenwave_policy_configured(self, tmp_path: Path):
        db_unset = tmp_path / "caps_unset.db"
        for client in make_app_client(db_unset):
            admin_login(client)
            resp = client.get("/api/capabilities")
            assert resp.status_code == 200
            assert resp.json()["greenwave_policy_configured"] is False

        db_set = tmp_path / "caps_set.db"
        for client in make_app_client(db_set, {"GREENWAVE_POLICY_URL": POLICY_BASE}):
            admin_login(client)
            resp = client.get("/api/capabilities")
            assert resp.status_code == 200
            assert resp.json()["greenwave_policy_configured"] is True
