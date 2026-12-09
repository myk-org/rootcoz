"""Tests for Greenwave policy discovery, testcase suggestions, and API routes."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Self
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from rootcoz import settings_registry, storage
from rootcoz.config import (
    GREENWAVE_PRODUCT_MAX_LENGTH,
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
from tests.conftest import admin_login, capture_main_logs, make_app_client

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
                "hco-bundle-registry-container-v{ver}"
            ),
            "greenwave_default_testcase": "",
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("patterns", "expected_subject", "expected_pv"),
        [
            (
                ["foo-v4.19.*", "foo-v5.0.*"],
                "foo-{tag}",
                "foo-v{ver}",
            ),
            (
                ["foo-v4.19.*", "foo-v4.20.*"],
                "foo-{tag}",
                "foo-v{ver}",
            ),
            (
                ["foo-v4.19.*"],
                "foo-{tag}",
                "foo-v{ver}",
            ),
            (
                ["foo_v4.19.*"],
                "foo_{tag}",
                "foo_v{ver}",
            ),
            (
                ["rhel-9.*", "rhel-10.*"],
                "rhel-{tag}",
                "rhel-{ver}",
            ),
            (
                ["rhel-9.*"],
                "rhel-{tag}",
                "rhel-{ver}",
            ),
            (
                ["foo-value-1", "foo-version-2"],
                "foo-{tag}",
                "foo-{ver}",
            ),
            (
                ["foo-v4.19.*", "foo-5.0.*"],
                "foo-{tag}",
                "foo-{ver}",
            ),
        ],
    )
    async def test_inspect_derives_subject_and_pv_prefixes_generically(
        self,
        patterns: list[str],
        expected_subject: str,
        expected_pv: str,
    ):
        policies = [
            {
                "id": f"pol-{idx}",
                "decision_context": "ctx_release",
                "subject_type": "product-build",
                "product_versions": [pat],
                "rules": [{"test_case_name": f"gate.tc.{idx}"}],
            }
            for idx, pat in enumerate(patterns)
        ]

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"policies": policies})

        settings = _make_settings(greenwave_policy_url=POLICY_API)
        with _mock_async_http(handler):
            res = await inspect_greenwave_policies(settings)

        assert res["suggested_defaults"]["greenwave_default_subject_identifier"] == (
            expected_subject
        )
        assert res["suggested_defaults"]["greenwave_default_product_version"] == (
            expected_pv
        )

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
    async def test_greenwave_product_default_and_explicit_query_overrides(self):
        policies = [
            {
                "id": "alpha-v1-gating",
                "decision_context": "alpha_release",
                "subject_type": "product-build",
                "product_versions": ["alpha-bundle-v1.0.*"],
                "rules": [{"test_case_name": "alpha.tier-1.smoke"}],
            },
            {
                "id": "beta-v2-gating",
                "decision_context": "beta_release",
                "subject_type": "product-build",
                "product_versions": ["beta-bundle-v2.0.*"],
                "rules": [{"test_case_name": "beta.tier-1.smoke"}],
            },
        ]

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"policies": policies})

        settings = _make_settings(
            greenwave_policy_url=POLICY_BASE,
            greenwave_product="alpha-bundle",
        )
        with _mock_async_http(handler):
            default_res = await inspect_greenwave_policies(settings)
            unfiltered_res = await inspect_greenwave_policies(settings, query="")
            override_res = await inspect_greenwave_policies(settings, query="beta")

        assert default_res["query"] == "alpha-bundle"
        assert default_res["matched_policies"] == 1
        assert default_res["total_policies"] == 2
        assert default_res["testcases"] == ["alpha.tier-1.smoke"]

        assert unfiltered_res["query"] == ""
        assert unfiltered_res["matched_policies"] == 2
        assert unfiltered_res["total_policies"] == 2
        assert unfiltered_res["testcases"] == [
            "alpha.tier-1.smoke",
            "beta.tier-1.smoke",
        ]

        assert override_res["query"] == "beta"
        assert override_res["matched_policies"] == 1
        assert override_res["total_policies"] == 2
        assert override_res["testcases"] == ["beta.tier-1.smoke"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bad_query",
        [
            "alpha\x00beta",
            "alpha\u2028beta",
            "alpha\nbeta",
            "a" * (GREENWAVE_PRODUCT_MAX_LENGTH + 1),
        ],
    )
    async def test_invalid_explicit_query_raises_prerequisite_error(
        self, bad_query: str
    ):
        fetch_calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal fetch_calls
            fetch_calls += 1
            return httpx.Response(200, json={"policies": SAMPLE_POLICIES})

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with (
            _mock_async_http(handler),
            pytest.raises(ExporterPrerequisiteError),
        ):
            await inspect_greenwave_policies(settings, query=bad_query)
        assert fetch_calls == 0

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
            "recommendation_reason": "",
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
        assert specific["candidates"][0]["in_policy"] is True
        assert specific["candidates"][0]["matched_job"] is False
        assert specific["recommended_testcase"] == ""
        assert specific["recommendation_reason"] == "ambiguous"
        assert [c["testcase"] for c in fallback["candidates"]] == [
            "generic.wildcard.check"
        ]
        assert fallback["candidates"][0]["policy_id"] == "wildcard-pb"
        assert fallback["recommended_testcase"] == ""
        assert fallback["recommendation_reason"] == "ambiguous"

    @pytest.mark.asyncio
    async def test_minor_version_product_version_matches_patch_glob_narrowly(self):
        """Minor-version product_version (e.g. foo-v4.19) matches foo-v4.19.* and foo-v4.*, not siblings."""
        policies = [
            {
                "id": "major-4",
                "decision_context": "ctx_4",
                "subject_type": "product-build",
                "product_versions": ["foo-v4.*"],
                "rules": [{"test_case_name": "foo.major.gate"}],
            },
            {
                "id": "minor-4-19",
                "decision_context": "ctx_419",
                "subject_type": "product-build",
                "product_versions": ["foo-v4.19.*"],
                "rules": [{"test_case_name": "foo.419.gate"}],
            },
            {
                "id": "minor-4-20",
                "decision_context": "ctx_420",
                "subject_type": "product-build",
                "product_versions": ["foo-v4.20.*"],
                "rules": [{"test_case_name": "foo.420.gate"}],
            },
            {
                "id": "minor-4-190",
                "decision_context": "ctx_4190",
                "subject_type": "product-build",
                "product_versions": ["foo-v4.190.*"],
                "rules": [{"test_case_name": "foo.4190.gate"}],
            },
            {
                "id": "minor-5-0",
                "decision_context": "ctx_50",
                "subject_type": "product-build",
                "product_versions": ["foo-v5.0.*"],
                "rules": [{"test_case_name": "foo.50.gate"}],
            },
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            return httpx.Response(200, json={"unsatisfied_requirements": []})

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            minor_res = await suggest_greenwave_testcases(
                settings,
                job_name="foo-job",
                subject_type="product-build",
                product_version="foo-v4.19",
            )
            patch_res = await suggest_greenwave_testcases(
                settings,
                job_name="foo-job",
                subject_type="product-build",
                product_version="foo-v4.19.1",
            )
            prefix_only_res = await suggest_greenwave_testcases(
                settings,
                job_name="foo-job",
                subject_type="product-build",
                product_version="foo-v4.1",
            )

        assert {c["testcase"] for c in minor_res["candidates"]} == {
            "foo.419.gate",
            "foo.major.gate",
        }
        assert {c["testcase"] for c in patch_res["candidates"]} == {
            "foo.419.gate",
            "foo.major.gate",
        }
        # foo-v4.1 matches foo-v4.* only — never foo-v4.19.* or foo-v4.190.*
        assert {c["testcase"] for c in prefix_only_res["candidates"]} == {
            "foo.major.gate",
        }

    @pytest.mark.parametrize(
        ("product_version", "pattern", "expected"),
        [
            ("foo-v4.19", "foo-v4.19.*", True),
            ("foo-4.19", "foo-4.19.*", True),
            ("foo_4.19", "foo_4.19.*", True),
            ("4.19", "4.19.*", True),
            ("foo", "foo.*", False),
            ("foo-v4", "foo-v4.*", False),
            ("foo-4", "foo-4.*", False),
            ("foo-v4.19.1", "foo-v4.19.*", True),
            ("foo-v4.19.1", "foo-v4.19.1.*", False),
        ],
    )
    def test_product_version_matches_pattern_patch_fallback_requires_minor_version(
        self,
        product_version: str,
        pattern: str,
        expected: bool,
    ):
        """Patch ``.0`` fallback applies only when pv ends in a major.minor version."""
        assert (
            gw_policies._product_version_matches_pattern(product_version, pattern)
            is expected
        )

    @pytest.mark.asyncio
    async def test_greenwave_product_scopes_subject_policies_and_decision_probes(self):
        policies = [
            {
                "id": "alpha-specific",
                "decision_context": "ctx_alpha_specific",
                "subject_type": "product-build",
                "product_versions": ["alpha-bundle-v1.0.*"],
                "rules": [{"test_case_name": "alpha.tier-1.smoke"}],
            },
            {
                "id": "alpha-wildcard",
                "decision_context": "ctx_alpha_wildcard",
                "subject_type": "product-build",
                "product_versions": ["*"],
                "rules": [{"test_case_name": "alpha.tier-2.regression"}],
            },
            {
                "id": "beta-specific",
                "decision_context": "ctx_beta_specific",
                "subject_type": "product-build",
                "product_versions": ["beta-bundle-v2.0.*"],
                "rules": [{"test_case_name": "beta.tier-1.smoke"}],
            },
            {
                "id": "beta-wildcard",
                "decision_context": "ctx_beta_wildcard",
                "subject_type": "product-build",
                "product_versions": ["*"],
                "rules": [{"test_case_name": "beta.tier-2.regression"}],
            },
        ]
        probed_contexts: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            if request.url.path.endswith("/decision"):
                payload = json.loads(request.content.decode())
                ctx = payload["decision_context"]
                probed_contexts.append(ctx)
                unsatisfied = (
                    [
                        {
                            "type": "test-result-failed",
                            "testcase": "alpha.tier-1.smoke",
                        }
                    ]
                    if ctx == "ctx_alpha_specific"
                    else []
                )
                return httpx.Response(
                    200,
                    json={
                        "policies_satisfied": not unsatisfied,
                        "unsatisfied_requirements": unsatisfied,
                        "satisfied_requirements": [],
                    },
                )
            raise AssertionError(f"Unexpected path: {request.url.path}")

        settings = _make_settings(
            greenwave_policy_url=POLICY_BASE,
            greenwave_product="alpha",
        )
        with _mock_async_http(handler):
            # Specific match on alpha-bundle-v1.0.5: only ctx_alpha_specific probed
            specific = await suggest_greenwave_testcases(
                settings,
                job_name="alpha-smoke",
                subject_type="product-build",
                product_version="alpha-bundle-v1.0.5",
                subject_identifier="alpha-bundle-v1.0.5-1",
            )
            # Even with beta's product_version, beta policies are excluded before
            # product_versions matching, so only alpha-wildcard is matched/probed.
            beta_pv_res = await suggest_greenwave_testcases(
                settings,
                job_name="beta-smoke",
                subject_type="product-build",
                product_version="beta-bundle-v2.0.1",
                subject_identifier="beta-bundle-v2.0.1-1",
            )

        assert probed_contexts == ["ctx_alpha_specific", "ctx_alpha_wildcard"]
        assert "ctx_beta_specific" not in probed_contexts
        assert "ctx_beta_wildcard" not in probed_contexts
        assert [c["testcase"] for c in specific["candidates"]] == ["alpha.tier-1.smoke"]
        assert [c["testcase"] for c in beta_pv_res["candidates"]] == [
            "alpha.tier-2.regression"
        ]

    @pytest.mark.asyncio
    async def test_greenwave_product_zero_match_emits_warning(
        self, caplog: pytest.LogCaptureFixture
    ):
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"policies": SAMPLE_POLICIES})

        settings = _make_settings(
            greenwave_policy_url=POLICY_BASE,
            greenwave_product="typo-product",
        )
        with (
            capture_main_logs(caplog, logging.WARNING, gw_policies.logger.name),
            _mock_async_http(handler),
        ):
            res = await suggest_greenwave_testcases(
                settings,
                job_name="some-job",
                subject_type="product-build",
            )

        assert res["candidates"] == []
        warnings = [
            rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING
        ]
        assert warnings == [
            "Greenwave product filter 'typo-product' matched 0 of 2 'product-build' policies"
        ]

        # When no policies existed for the subject_type before filtering, no warning is emitted.
        caplog.clear()
        with (
            capture_main_logs(caplog, logging.WARNING, gw_policies.logger.name),
            _mock_async_http(handler),
        ):
            empty_st = await suggest_greenwave_testcases(
                settings,
                job_name="some-job",
                subject_type="no-such-subject-type",
            )
        assert empty_st["candidates"] == []
        assert not [rec for rec in caplog.records if rec.levelno == logging.WARNING]

    @pytest.mark.asyncio
    async def test_empty_subject_type_derives_unique_or_skips_decision_probe(self):
        """Empty subject_type keeps policies and only probes /decision when matched policies agree on one."""
        import json

        # 1. All matched policies agree on one unique non-empty subject_type -> probes /decision
        agreed_policies = [
            {
                "id": "p-koji-1",
                "decision_context": "bodhi_update_push_testing",
                "subject_type": "koji_build",
                "product_versions": ["fedora-42"],
                "rules": [{"test_case_name": "fedora-ci.koji-build.tier0"}],
            },
            {
                "id": "p-koji-2",
                "decision_context": "bodhi_update_push_stable",
                "subject_type": "koji_build",
                "product_versions": ["fedora-42"],
                "rules": [{"test_case_name": "fedora-ci.koji-build.installability"}],
            },
        ]
        decision_payloads: list[dict[str, object]] = []

        def agreed_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": agreed_policies})
            payload = json.loads(request.content.decode())
            decision_payloads.append(payload)
            return httpx.Response(
                200,
                json={
                    "policies_satisfied": False,
                    "unsatisfied_requirements": [
                        {
                            "type": "test-result-failed",
                            "testcase": "fedora-ci.koji-build.tier0",
                        }
                    ],
                },
            )

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        assert settings.greenwave_subject_type == ""
        with _mock_async_http(agreed_handler):
            res_agreed = await suggest_greenwave_testcases(
                settings,
                job_name="koji-tier0",
                product_version="fedora-42",
                subject_identifier="foo-1.0-1.fc42",
            )
        assert res_agreed["configured"] is True
        assert res_agreed["subject_type"] == "koji_build"
        assert res_agreed["decision_checked"] is True
        assert {p["decision_context"] for p in decision_payloads} == {
            "bodhi_update_push_testing",
            "bodhi_update_push_stable",
        }
        assert all(p["subject_type"] == "koji_build" for p in decision_payloads)
        assert {c["testcase"] for c in res_agreed["candidates"]} == {
            "fedora-ci.koji-build.tier0",
            "fedora-ci.koji-build.installability",
        }

        # 2. Matched policies disagree on subject_type -> returns static candidates, skips /decision
        clear_policy_cache()
        mixed_policies = [
            {
                "id": "p-koji",
                "decision_context": "ctx_koji",
                "subject_type": "koji_build",
                "product_versions": ["release-1.0"],
                "rules": [{"test_case_name": "gate.koji.check"}],
            },
            {
                "id": "p-compose",
                "decision_context": "ctx_compose",
                "subject_type": "compose",
                "product_versions": ["release-1.0"],
                "rules": [{"test_case_name": "gate.compose.check"}],
            },
        ]
        mixed_decision_calls: list[str] = []

        def mixed_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": mixed_policies})
            mixed_decision_calls.append(str(request.url))
            return httpx.Response(200, json={"policies_satisfied": True})

        with _mock_async_http(mixed_handler):
            res_mixed = await suggest_greenwave_testcases(
                settings,
                job_name="release-gate",
                product_version="release-1.0",
                subject_identifier="artifact-1.0",
            )
        assert res_mixed["configured"] is True
        assert res_mixed["subject_type"] == ""
        assert res_mixed["decision_checked"] is False
        assert mixed_decision_calls == []
        assert {c["testcase"] for c in res_mixed["candidates"]} == {
            "gate.koji.check",
            "gate.compose.check",
        }

        # 3. With greenwave_product scoping mixed policies down to one subject_type -> probes /decision
        clear_policy_cache()
        scoped_settings = _make_settings(
            greenwave_policy_url=POLICY_BASE,
            greenwave_product="compose",
        )
        scoped_decision_payloads: list[dict[str, object]] = []

        def scoped_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": mixed_policies})
            scoped_decision_payloads.append(json.loads(request.content.decode()))
            return httpx.Response(200, json={"policies_satisfied": True})

        with _mock_async_http(scoped_handler):
            res_scoped = await suggest_greenwave_testcases(
                scoped_settings,
                job_name="release-gate",
                product_version="release-1.0",
                subject_identifier="artifact-1.0",
            )
        assert res_scoped["subject_type"] == "compose"
        assert res_scoped["decision_checked"] is True
        assert len(scoped_decision_payloads) == 1
        assert scoped_decision_payloads[0]["subject_type"] == "compose"
        assert [c["testcase"] for c in res_scoped["candidates"]] == [
            "gate.compose.check"
        ]

        # 4. Matched policies where one lacks subject_type -> skips /decision
        clear_policy_cache()
        partial_policies = [
            {
                "id": "p-koji",
                "decision_context": "ctx_koji",
                "subject_type": "koji_build",
                "product_versions": ["release-1.0"],
                "rules": [{"test_case_name": "gate.koji.check"}],
            },
            {
                "id": "p-missing-st",
                "decision_context": "ctx_other",
                "subject_type": "",
                "product_versions": ["release-1.0"],
                "rules": [{"test_case_name": "gate.other.check"}],
            },
        ]
        partial_decision_calls: list[str] = []

        def partial_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": partial_policies})
            partial_decision_calls.append(str(request.url))
            return httpx.Response(200, json={"policies_satisfied": True})

        with _mock_async_http(partial_handler):
            res_partial = await suggest_greenwave_testcases(
                settings,
                job_name="release-gate",
                product_version="release-1.0",
                subject_identifier="artifact-1.0",
            )
        assert res_partial["subject_type"] == ""
        assert res_partial["decision_checked"] is False
        assert partial_decision_calls == []
        assert {c["testcase"] for c in res_partial["candidates"]} == {
            "gate.koji.check",
            "gate.other.check",
        }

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

        assert set(decision_contexts_called) == {"ctx_a", "ctx_b"}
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
        assert res["recommendation_reason"] == "failed_gate_match"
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
        assert res["recommended_testcase"] == ""
        assert res["recommendation_reason"] == "ambiguous"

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
        assert res["recommendation_reason"] == "ambiguous"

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
        assert res["recommended_testcase"] == "cnv.valid.network"
        assert res["recommendation_reason"] == "failed_gate_match"

    @pytest.mark.parametrize(
        ("ref_url", "job_name", "build_number", "expected"),
        [
            (
                "https://jenkins.example.com/job/ci-gating-net/42/",
                "ci-gating-net",
                42,
                (True, True),
            ),
            (
                "https://jenkins.example.com/job/CI-Gating-Net/41/",
                "ci-gating-net",
                42,
                (True, False),
            ),
            (
                "https://jenkins.example.com/job/my%20encoded%20job/99/console",
                "my encoded job",
                99,
                (True, True),
            ),
            (
                "https://ci.example.com/pipelines/ci-gating-net",
                "ci-gating-net",
                42,
                (True, False),
            ),
            (
                "https://jenkins.example.com/job/ci-gating-net/42/",
                "ci-gating-net",
                None,
                (True, False),
            ),
            (
                "https://jenkins.example.com/job/ci-gating-net-extended/42/",
                "ci-gating-net",
                42,
                (False, False),
            ),
            (
                "ftp://jenkins.example.com/job/ci-gating-net/42/",
                "ci-gating-net",
                42,
                (False, False),
            ),
            (
                "/job/ci-gating-net/42/",
                "ci-gating-net",
                42,
                (False, False),
            ),
            (
                "http://[invalid/job/ci-gating-net/42/",
                "ci-gating-net",
                42,
                (False, False),
            ),
            (
                "https://jenkins.example.com/job/ci-gating-net/42/",
                "   ",
                42,
                (False, False),
            ),
            # Jenkins folder jobs (interleaved /job/ and direct slash paths)
            (
                "https://jenkins.example.com/job/mtv-base/job/mtv-deploy-dynamic/42/",
                "mtv-base/mtv-deploy-dynamic",
                42,
                (True, True),
            ),
            (
                "https://jenkins.example.com/job/mtv-base/job/mtv-deploy-dynamic/41/",
                "mtv-base/mtv-deploy-dynamic",
                42,
                (True, False),
            ),
            (
                "https://ci.example.com/mtv-base/mtv-deploy-dynamic/42/",
                "mtv-base/mtv-deploy-dynamic",
                42,
                (True, True),
            ),
            (
                "https://ci.example.com/mtv-base/mtv-deploy-dynamic/41/",
                "mtv-base/mtv-deploy-dynamic",
                42,
                (True, False),
            ),
            # Hostless and whitespace/control-char URLs rejected
            (
                "https:///job/ci-gating-net/42/",
                "ci-gating-net",
                42,
                (False, False),
            ),
            (
                "https://jenkins.example.com/job/ci-gating-net/42/\x00",
                "ci-gating-net",
                42,
                (False, False),
            ),
            (
                "https://jenkins.example.com/job/ci-gating-net/42/\nfoo",
                "ci-gating-net",
                42,
                (False, False),
            ),
            (
                "https://jenkins.example.com/job/ci-gating-net/42/",
                "///",
                42,
                (False, False),
            ),
        ],
    )
    def test_ref_url_matches_job(
        self,
        ref_url: str,
        job_name: str,
        build_number: int | None,
        expected: tuple[bool, bool],
    ):
        assert (
            gw_policies._ref_url_matches_job(ref_url, job_name, build_number)
            == expected
        )

    @pytest.mark.asyncio
    async def test_verbose_sent_only_on_first_context_and_satisfied_requirements_parsed(
        self,
    ):
        import json

        policies = [
            {
                "id": "pol-a",
                "decision_context": "ctx_a",
                "subject_type": "product-build",
                "product_versions": ["acme-v1.*"],
                "rules": [
                    {"test_case_name": "acme.gate.passed-only"},
                    {"test_case_name": "acme.gate.waived-failed"},
                    {"test_case_name": "acme.gate.waived-missing"},
                    {"test_case_name": "acme.gate.static-policy"},
                ],
            },
            {
                "id": "pol-b",
                "decision_context": "ctx_b",
                "subject_type": "product-build",
                "product_versions": ["acme-v1.*"],
                "rules": [
                    {"test_case_name": "acme.gate.passed-only"},
                    {"test_case_name": "acme.gate.waived-plain"},
                ],
            },
        ]
        seen_payloads: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            payload = json.loads(request.read())
            seen_payloads.append(payload)
            if payload["decision_context"] == "ctx_a":
                return httpx.Response(
                    200,
                    json={
                        "policies_satisfied": True,
                        "unsatisfied_requirements": [],
                        "satisfied_requirements": [
                            {
                                "type": "test-result-passed",
                                "testcase": "acme.gate.passed-only",
                            },
                            {
                                "type": "test-result-failed-waived",
                                "testcase": "acme.gate.waived-failed",
                            },
                            {
                                "type": "test-result-missing-waived",
                                "testcase": "acme.gate.waived-missing",
                            },
                        ],
                        "results": [
                            {
                                "ref_url": "https://ci.example.com/job/some-other-job/1/",
                                "outcome": "PASSED",
                                "testcase": {"name": "acme.gate.passed-only"},
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "policies_satisfied": True,
                    "unsatisfied_requirements": [],
                    "satisfied_requirements": [
                        {
                            "type": "waived",
                            "testcase": "acme.gate.waived-plain",
                        },
                        {
                            "type": "test-result-passed",
                            "testcase": "acme.gate.waived-failed",
                        },
                    ],
                },
            )

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            res = await suggest_greenwave_testcases(
                settings,
                job_name="unrelated-job",
                subject_type="product-build",
                product_version="acme-v1.0",
                subject_identifier="acme-v1.0-1",
            )

        by_ctx = {p["decision_context"]: p for p in seen_payloads}
        assert by_ctx["ctx_a"].get("verbose") is True
        assert "verbose" not in by_ctx["ctx_b"]
        status_by_tc = {c["testcase"]: c["status"] for c in res["candidates"]}
        assert status_by_tc == {
            "acme.gate.passed-only": "passed",
            "acme.gate.waived-failed": "waived",  # waived outranks passed
            "acme.gate.waived-missing": "waived",
            "acme.gate.waived-plain": "waived",
            "acme.gate.static-policy": "policy",
        }
        assert res["recommended_testcase"] == ""
        assert res["recommendation_reason"] == "ambiguous"

    @pytest.mark.asyncio
    async def test_ref_url_matched_job_in_policy_failed_autofills_top_candidate(self):
        policies = [
            {
                "id": "pol-gate",
                "decision_context": "ctx_release",
                "subject_type": "product-build",
                "product_versions": ["acme-v2.*"],
                "rules": [
                    {"test_case_name": "acme.gate.storage-suite"},
                    {"test_case_name": "acme.gate.obscure-alpha"},
                ],
            }
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            return httpx.Response(
                200,
                json={
                    "policies_satisfied": False,
                    "unsatisfied_requirements": [
                        {
                            "type": "test-result-failed",
                            "testcase": "acme.gate.storage-suite",
                        },
                        {
                            "type": "test-result-failed",
                            "testcase": "acme.gate.obscure-alpha",
                        },
                    ],
                    "results": [
                        {
                            "ref_url": "https://ci.example.com/job/storage-suite-runner/77/",
                            "outcome": "FAILED",
                            "testcase": {"name": "acme.gate.obscure-alpha"},
                        }
                    ],
                },
            )

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            res = await suggest_greenwave_testcases(
                settings,
                job_name="storage-suite-runner",
                build_number=77,
                subject_type="product-build",
                product_version="acme-v2.0",
                subject_identifier="acme-v2.0-1",
            )

        assert res["candidates"][0]["testcase"] == "acme.gate.obscure-alpha"
        assert res["candidates"][0]["matched_job"] is True
        assert res["candidates"][0]["in_policy"] is True
        assert res["candidates"][0]["status"] == "failed"
        assert res["recommended_testcase"] == "acme.gate.obscure-alpha"
        assert res["recommendation_reason"] == "matched_job_blocking"

    @pytest.mark.asyncio
    async def test_ref_url_matched_job_passed_does_not_guess_unrelated_missing_gate(
        self,
    ):
        policies = [
            {
                "id": "pol-gate",
                "decision_context": "ctx_release",
                "subject_type": "product-build",
                "product_versions": ["acme-v2.*"],
                "rules": [
                    {"test_case_name": "acme.gate.network"},
                    {"test_case_name": "acme.gate.other-missing"},
                ],
            }
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            return httpx.Response(
                200,
                json={
                    "policies_satisfied": False,
                    "unsatisfied_requirements": [
                        {
                            "type": "test-result-missing",
                            "testcase": "acme.gate.other-missing",
                        }
                    ],
                    "satisfied_requirements": [
                        {
                            "type": "test-result-passed",
                            "testcase": "acme.gate.network",
                        }
                    ],
                    "results": [
                        {
                            "ref_url": "https://ci.example.com/job/network-gating/55/",
                            "outcome": "PASSED",
                            "testcase": {"name": "acme.gate.network"},
                        }
                    ],
                },
            )

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            res = await suggest_greenwave_testcases(
                settings,
                job_name="network-gating",
                build_number=55,
                subject_type="product-build",
                product_version="acme-v2.0",
                subject_identifier="acme-v2.0-1",
            )

        by_tc = {c["testcase"]: c for c in res["candidates"]}
        assert by_tc["acme.gate.network"]["matched_job"] is True
        assert by_tc["acme.gate.network"]["in_policy"] is True
        assert by_tc["acme.gate.network"]["status"] == "passed"
        assert res["recommended_testcase"] == ""
        assert res["recommendation_reason"] == "matched_job_passed"

    @pytest.mark.asyncio
    async def test_ref_url_non_policy_match_and_exact_build_preference(self):
        policies = [
            {
                "id": "pol-gate",
                "decision_context": "ctx_release",
                "subject_type": "product-build",
                "product_versions": ["acme-v2.*"],
                "rules": [
                    {"test_case_name": "acme.gate.unrelated-missing"},
                ],
            }
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            return httpx.Response(
                200,
                json={
                    "policies_satisfied": False,
                    "unsatisfied_requirements": [
                        {
                            "type": "test-result-missing",
                            "testcase": "acme.gate.unrelated-missing",
                        }
                    ],
                    "results": [
                        # Older build failed, exact build passed -> exact build wins
                        {
                            "ref_url": "https://ci.example.com/job/extra-non-gating/11/",
                            "outcome": "FAILED",
                            "testcase": {"name": "acme.non-policy.exact-build"},
                        },
                        {
                            "ref_url": "https://ci.example.com/job/extra-non-gating/12/",
                            "outcome": "PASSED",
                            "testcase": {"name": "acme.non-policy.exact-build"},
                        },
                        # Failed non-policy result from this job
                        {
                            "ref_url": "https://ci.example.com/job/extra-non-gating/12/",
                            "outcome": "ERROR",
                            "testcase": {"name": "acme.non-policy.failed-check"},
                        },
                    ],
                },
            )

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            res = await suggest_greenwave_testcases(
                settings,
                job_name="extra-non-gating",
                build_number=12,
                subject_type="product-build",
                product_version="acme-v2.0",
                subject_identifier="acme-v2.0-1",
            )

        ordered = [
            (c["testcase"], c["status"], c["in_policy"], c["matched_job"])
            for c in res["candidates"]
        ]
        # Bucket order: failed non-policy matched_job (4) > missing in_policy (2) > passed non-policy matched_job (-2)
        assert ordered == [
            ("acme.non-policy.failed-check", "failed", False, True),
            ("acme.gate.unrelated-missing", "missing", True, False),
            ("acme.non-policy.exact-build", "passed", False, True),
        ]
        assert res["recommended_testcase"] == ""
        assert res["recommendation_reason"] == "matched_job_non_policy"

    @pytest.mark.asyncio
    async def test_decision_probe_propagates_cancelled_error(self):
        class _CancellingStream:
            async def __aenter__(self) -> Self:
                raise asyncio.CancelledError()

            async def __aexit__(self, *_args: object) -> None:
                return None

        class _CancellingClient:
            async def __aenter__(self) -> Self:
                return self

            async def __aexit__(self, *_args: object) -> None:
                return None

            def stream(self, *_args: Any, **_kwargs: Any) -> _CancellingStream:
                return _CancellingStream()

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

    @pytest.mark.asyncio
    async def test_matched_job_passed_and_non_policy_take_precedence_over_unrelated_failed_gate(
        self,
    ):
        policies = [
            {
                "id": "pol-gate",
                "decision_context": "ctx_release",
                "subject_type": "product-build",
                "product_versions": ["acme-v2.*"],
                "rules": [
                    {"test_case_name": "acme.gate.network-alpha"},
                    {"test_case_name": "acme.gate.network-beta"},
                ],
            }
        ]

        # 1. matched_job_passed beats unrelated in_policy failed gate with score > 0
        def passed_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            return httpx.Response(
                200,
                json={
                    "policies_satisfied": False,
                    "unsatisfied_requirements": [
                        {
                            "type": "test-result-failed",
                            "testcase": "acme.gate.network-beta",
                        }
                    ],
                    "satisfied_requirements": [
                        {
                            "type": "test-result-passed",
                            "testcase": "acme.gate.network-alpha",
                        }
                    ],
                    "results": [
                        {
                            "ref_url": "https://ci.example.com/job/network-beta-runner/10/",
                            "outcome": "PASSED",
                            "testcase": {"name": "acme.gate.network-alpha"},
                        }
                    ],
                },
            )

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(passed_handler):
            res_passed = await suggest_greenwave_testcases(
                settings,
                job_name="network-beta-runner",
                build_number=10,
                subject_type="product-build",
                product_version="acme-v2.0",
                subject_identifier="acme-v2.0-1",
            )
        assert res_passed["recommended_testcase"] == ""
        assert res_passed["recommendation_reason"] == "matched_job_passed"

        # 2. matched_job_non_policy beats unrelated in_policy failed gate with score > 0
        clear_policy_cache()

        def non_policy_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            return httpx.Response(
                200,
                json={
                    "policies_satisfied": False,
                    "unsatisfied_requirements": [
                        {
                            "type": "test-result-failed",
                            "testcase": "acme.gate.network-beta",
                        }
                    ],
                    "results": [
                        {
                            "ref_url": "https://ci.example.com/job/network-beta-runner/10/",
                            "outcome": "FAILED",
                            "testcase": {"name": "acme.extra.non-policy-check"},
                        }
                    ],
                },
            )

        with _mock_async_http(non_policy_handler):
            res_non_policy = await suggest_greenwave_testcases(
                settings,
                job_name="network-beta-runner",
                build_number=10,
                subject_type="product-build",
                product_version="acme-v2.0",
                subject_identifier="acme-v2.0-1",
            )
        assert res_non_policy["recommended_testcase"] == ""
        assert res_non_policy["recommendation_reason"] == "matched_job_non_policy"

    @pytest.mark.asyncio
    async def test_ties_in_matched_job_blocking_and_failed_gate_match_return_ambiguous(
        self,
    ):
        policies = [
            {
                "id": "pol-gate",
                "decision_context": "ctx_release",
                "subject_type": "product-build",
                "product_versions": ["acme-v2.*"],
                "rules": [
                    {"test_case_name": "acme.gate.network-a"},
                    {"test_case_name": "acme.gate.network-b"},
                ],
            }
        ]

        # 1. Tie in matched_job_blocking (same bucket + same score) -> ambiguous
        def blocking_tie_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            return httpx.Response(
                200,
                json={
                    "policies_satisfied": False,
                    "unsatisfied_requirements": [
                        {
                            "type": "test-result-failed",
                            "testcase": "acme.gate.network-a",
                        },
                        {
                            "type": "test-result-failed",
                            "testcase": "acme.gate.network-b",
                        },
                    ],
                    "results": [
                        {
                            "ref_url": "https://ci.example.com/job/network-suite/42/",
                            "outcome": "FAILED",
                            "testcase": {"name": "acme.gate.network-a"},
                        },
                        {
                            "ref_url": "https://ci.example.com/job/network-suite/42/",
                            "outcome": "FAILED",
                            "testcase": {"name": "acme.gate.network-b"},
                        },
                    ],
                },
            )

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(blocking_tie_handler):
            res_blocking_tie = await suggest_greenwave_testcases(
                settings,
                job_name="network-suite",
                build_number=42,
                subject_type="product-build",
                product_version="acme-v2.0",
                subject_identifier="acme-v2.0-1",
            )
        assert res_blocking_tie["recommended_testcase"] == ""
        assert res_blocking_tie["recommendation_reason"] == "ambiguous"

        # 2. Tie in failed_gate_match (no matched_job, equal score > 0) -> ambiguous
        clear_policy_cache()

        def heuristic_tie_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            return httpx.Response(
                200,
                json={
                    "policies_satisfied": False,
                    "unsatisfied_requirements": [
                        {
                            "type": "test-result-failed",
                            "testcase": "acme.gate.network-a",
                        },
                        {
                            "type": "test-result-failed",
                            "testcase": "acme.gate.network-b",
                        },
                    ],
                },
            )

        with _mock_async_http(heuristic_tie_handler):
            res_heuristic_tie = await suggest_greenwave_testcases(
                settings,
                job_name="network-suite",
                build_number=42,
                subject_type="product-build",
                product_version="acme-v2.0",
                subject_identifier="acme-v2.0-1",
            )
        assert res_heuristic_tie["recommended_testcase"] == ""
        assert res_heuristic_tie["recommendation_reason"] == "ambiguous"

    @pytest.mark.asyncio
    async def test_exact_build_filtering_drops_stale_build_distinct_testcase(self):
        policies = [
            {
                "id": "pol-gate",
                "decision_context": "ctx_release",
                "subject_type": "product-build",
                "product_versions": ["acme-v2.*"],
                "rules": [
                    {"test_case_name": "acme.gate.stale-build-tc"},
                    {"test_case_name": "acme.gate.exact-build-tc"},
                ],
            }
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            return httpx.Response(
                200,
                json={
                    "policies_satisfied": False,
                    "unsatisfied_requirements": [
                        {
                            "type": "test-result-failed",
                            "testcase": "acme.gate.stale-build-tc",
                        },
                        {
                            "type": "test-result-failed",
                            "testcase": "acme.gate.exact-build-tc",
                        },
                    ],
                    "results": [
                        {
                            "ref_url": "https://ci.example.com/job/ci-runner/41/",
                            "outcome": "FAILED",
                            "testcase": {"name": "acme.gate.stale-build-tc"},
                        },
                        {
                            "ref_url": "https://ci.example.com/job/ci-runner/42/",
                            "outcome": "FAILED",
                            "testcase": {"name": "acme.gate.exact-build-tc"},
                        },
                    ],
                },
            )

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            res = await suggest_greenwave_testcases(
                settings,
                job_name="ci-runner",
                build_number=42,
                subject_type="product-build",
                product_version="acme-v2.0",
                subject_identifier="acme-v2.0-1",
            )

        by_tc = {c["testcase"]: c for c in res["candidates"]}
        assert by_tc["acme.gate.exact-build-tc"]["matched_job"] is True
        assert by_tc["acme.gate.stale-build-tc"]["matched_job"] is False
        assert res["recommended_testcase"] == "acme.gate.exact-build-tc"
        assert res["recommendation_reason"] == "matched_job_blocking"

    @pytest.mark.asyncio
    async def test_verbose_fallback_on_first_context_failure_or_empty_results_and_skip_when_job_empty(
        self,
    ):
        policies = [
            {
                "id": "pol-a",
                "decision_context": "ctx_a",
                "subject_type": "product-build",
                "product_versions": ["acme-v2.*"],
                "rules": [{"test_case_name": "acme.gate.a"}],
            },
            {
                "id": "pol-b",
                "decision_context": "ctx_b",
                "subject_type": "product-build",
                "product_versions": ["acme-v2.*"],
                "rules": [{"test_case_name": "acme.gate.b"}],
            },
            {
                "id": "pol-c",
                "decision_context": "ctx_c",
                "subject_type": "product-build",
                "product_versions": ["acme-v2.*"],
                "rules": [{"test_case_name": "acme.gate.c"}],
            },
        ]

        # 1. ctx_a fails (HTTP 500), ctx_b succeeds without requirements, ctx_c succeeds WITH requirements
        #    -> single verbose fallback prefers ctx_c!
        seen_fail: list[dict[str, Any]] = []

        def fail_first_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            payload = json.loads(request.read())
            seen_fail.append(payload)
            ctx = payload["decision_context"]
            if ctx == "ctx_a":
                return httpx.Response(500, text="boom")
            if ctx == "ctx_b":
                return httpx.Response(
                    200,
                    json={
                        "policies_satisfied": True,
                        "unsatisfied_requirements": [],
                        "satisfied_requirements": [],
                    },
                )
            body: dict[str, Any] = {
                "policies_satisfied": False,
                "unsatisfied_requirements": [
                    {"type": "test-result-failed", "testcase": "acme.gate.c"}
                ],
            }
            if payload.get("verbose"):
                body["results"] = [
                    {
                        "ref_url": "https://ci.example.com/job/target-job/7/",
                        "outcome": "FAILED",
                        "testcase": {"name": "acme.gate.c"},
                    }
                ]
            return httpx.Response(200, json=body)

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(fail_first_handler):
            res_fb = await suggest_greenwave_testcases(
                settings,
                job_name="target-job",
                build_number=7,
                subject_type="product-build",
                product_version="acme-v2.0",
                subject_identifier="acme-v2.0-1",
            )

        verbose_ctxs = [
            p["decision_context"] for p in seen_fail if p.get("verbose") is True
        ]
        assert verbose_ctxs == ["ctx_a", "ctx_c"]
        assert res_fb["recommended_testcase"] == "acme.gate.c"
        assert res_fb["recommendation_reason"] == "matched_job_blocking"

        # 2. ctx_a returns 200 with results: [], ctx_b succeeds with requirements -> fallback to ctx_b
        clear_policy_cache()
        seen_empty: list[dict[str, Any]] = []

        def empty_results_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies[:2]})
            payload = json.loads(request.read())
            seen_empty.append(payload)
            ctx = payload["decision_context"]
            if ctx == "ctx_a":
                return httpx.Response(
                    200,
                    json={
                        "policies_satisfied": True,
                        "unsatisfied_requirements": [],
                        "results": [],
                    },
                )
            body: dict[str, Any] = {
                "policies_satisfied": False,
                "unsatisfied_requirements": [
                    {"type": "test-result-failed", "testcase": "acme.gate.b"}
                ],
            }
            if payload.get("verbose"):
                body["results"] = [
                    {
                        "ref_url": "https://ci.example.com/job/target-job/8/",
                        "outcome": "FAILED",
                        "testcase": {"name": "acme.gate.b"},
                    }
                ]
            return httpx.Response(200, json=body)

        with _mock_async_http(empty_results_handler):
            res_empty = await suggest_greenwave_testcases(
                settings,
                job_name="target-job",
                build_number=8,
                subject_type="product-build",
                product_version="acme-v2.0",
                subject_identifier="acme-v2.0-1",
            )
        assert [
            p["decision_context"] for p in seen_empty if p.get("verbose") is True
        ] == ["ctx_a", "ctx_b"]
        assert res_empty["recommended_testcase"] == "acme.gate.b"
        assert res_empty["recommendation_reason"] == "matched_job_blocking"

        # 3. Empty job_name -> NEVER sends verbose: True
        clear_policy_cache()
        seen_no_job: list[dict[str, Any]] = []

        def no_job_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies[:2]})
            payload = json.loads(request.read())
            seen_no_job.append(payload)
            return httpx.Response(200, json={"unsatisfied_requirements": []})

        with _mock_async_http(no_job_handler):
            await suggest_greenwave_testcases(
                settings,
                job_name="",
                subject_type="product-build",
                product_version="acme-v2.0",
                subject_identifier="acme-v2.0-1",
            )
        assert len(seen_no_job) == 2
        assert all("verbose" not in p for p in seen_no_job)

    @pytest.mark.asyncio
    async def test_explicit_requirement_types_and_non_terminal_resultsdb_outcomes(self):
        policies = [
            {
                "id": "pol-gate",
                "decision_context": "ctx_release",
                "subject_type": "product-build",
                "product_versions": ["acme-v2.*"],
                "rules": [
                    {"test_case_name": "acme.gate.errored"},
                    {"test_case_name": "acme.gate.excluded-ok"},
                ],
            }
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            return httpx.Response(
                200,
                json={
                    "policies_satisfied": False,
                    "unsatisfied_requirements": [
                        {
                            "type": "test-result-errored",
                            "testcase": "acme.gate.errored",
                        },
                        {
                            "type": "invalid-gating-yaml",
                            "testcase": "acme.ignored.invalid-yaml",
                        },
                        {
                            "type": "blacklisted",
                            "testcase": "acme.ignored.blacklisted",
                        },
                        {
                            "type": "unknown-future-type",
                            "testcase": "acme.ignored.unknown",
                        },
                    ],
                    "satisfied_requirements": [
                        {
                            "type": "excluded",
                            "testcase": "acme.gate.excluded-ok",
                        },
                        {
                            "type": "fetched-gating-yaml",
                            "testcase": "acme.ignored.fetched-yaml",
                        },
                    ],
                    "results": [
                        {
                            "ref_url": "https://ci.example.com/job/my-job/5/",
                            "outcome": "QUEUED",
                            "testcase": {"name": "acme.non-policy.queued"},
                        },
                        {
                            "ref_url": "https://ci.example.com/job/my-job/5/",
                            "outcome": "RUNNING",
                            "testcase": {"name": "acme.non-policy.running"},
                        },
                        {
                            "ref_url": "https://ci.example.com/job/my-job/5/",
                            "outcome": 12345,
                            "testcase": {"name": "acme.non-policy.non-string"},
                        },
                        {
                            "ref_url": "https://ci.example.com/job/my-job/5/",
                            "outcome": "",
                            "testcase": {"name": "acme.non-policy.blank"},
                        },
                    ],
                },
            )

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            res = await suggest_greenwave_testcases(
                settings,
                job_name="my-job",
                build_number=5,
                subject_type="product-build",
                product_version="acme-v2.0",
                subject_identifier="acme-v2.0-1",
            )

        by_tc = {c["testcase"]: c for c in res["candidates"]}
        assert set(by_tc) == {"acme.gate.errored", "acme.gate.excluded-ok"}
        assert by_tc["acme.gate.errored"]["status"] == "failed"
        # "excluded" in satisfied_requirements was ignored, so status remains "policy"
        assert by_tc["acme.gate.excluded-ok"]["status"] == "policy"
        assert all(not c["matched_job"] for c in res["candidates"])

    @pytest.mark.asyncio
    async def test_oversized_policies_raises_and_oversized_decision_fails_soft(self):
        settings = _make_settings(greenwave_policy_url=POLICY_BASE)

        # 1a. /policies fast-fails on Content-Length > cap
        def cl_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Length": "999999999"},
                content=b"{}",
            )

        with (
            patch.object(gw_policies, "_MAX_POLICY_RESPONSE_BYTES", 64),
            _mock_async_http(cl_handler),
            pytest.raises(GreenwavePolicyFetchError, match="exceeded"),
        ):
            await inspect_greenwave_policies(settings)

        # 1b. /policies enforces streamed byte cap when Content-Length is absent
        class _ChunkedStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"policies": ['
                yield b" " * 100
                yield b"]}"

        def streamed_policies_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=_ChunkedStream())

        with (
            patch.object(gw_policies, "_MAX_POLICY_RESPONSE_BYTES", 64),
            _mock_async_http(streamed_policies_handler),
            pytest.raises(GreenwavePolicyFetchError, match="exceeded"),
        ):
            await inspect_greenwave_policies(settings)

        # 2. Oversized /decision fails soft (returns policy candidates, decision_checked=False)
        clear_policy_cache()
        policies = [
            {
                "id": "pol-gate",
                "decision_context": "ctx_release",
                "subject_type": "product-build",
                "product_versions": ["acme-v2.*"],
                "rules": [{"test_case_name": "acme.gate.network"}],
            }
        ]

        def oversized_decision_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            return httpx.Response(
                200,
                content=b'{"unsatisfied_requirements": [], "pad": "'
                + (b"x" * 200)
                + b'"}',
            )

        with (
            patch.object(gw_policies, "_MAX_DECISION_RESPONSE_BYTES", 64),
            _mock_async_http(oversized_decision_handler),
        ):
            res = await suggest_greenwave_testcases(
                settings,
                job_name="network-job",
                subject_type="product-build",
                product_version="acme-v2.0",
                subject_identifier="acme-v2.0-1",
            )
        assert res["configured"] is True
        assert res["decision_checked"] is False
        assert [c["testcase"] for c in res["candidates"]] == ["acme.gate.network"]

    @pytest.mark.asyncio
    async def test_verbose_too_large_retries_first_context_non_verbose_and_skips_verbose_fallback(
        self,
    ):
        policies = [
            {
                "id": "pol-a",
                "decision_context": "ctx_a",
                "subject_type": "product-build",
                "product_versions": ["acme-v2.*"],
                "rules": [{"test_case_name": "acme.gate.a"}],
            },
            {
                "id": "pol-b",
                "decision_context": "ctx_b",
                "subject_type": "product-build",
                "product_versions": ["acme-v2.*"],
                "rules": [{"test_case_name": "acme.gate.b"}],
            },
        ]
        seen: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            payload = json.loads(request.read())
            seen.append(payload)
            ctx = payload["decision_context"]
            if ctx == "ctx_a" and payload.get("verbose"):
                return httpx.Response(
                    200,
                    content=b'{"results": [], "pad": "' + (b"x" * 512) + b'"}',
                )
            if ctx == "ctx_a":
                return httpx.Response(
                    200,
                    json={
                        "unsatisfied_requirements": [
                            {"type": "test-result-failed", "testcase": "acme.gate.a"}
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "unsatisfied_requirements": [
                        {"type": "test-result-missing", "testcase": "acme.gate.b"}
                    ]
                },
            )

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with (
            patch.object(gw_policies, "_MAX_DECISION_RESPONSE_BYTES", 256),
            _mock_async_http(handler),
        ):
            res = await suggest_greenwave_testcases(
                settings,
                job_name="target-job",
                build_number=7,
                subject_type="product-build",
                product_version="acme-v2.0",
                subject_identifier="acme-v2.0-1",
            )

        assert res["decision_checked"] is True
        calls = [(p["decision_context"], bool(p.get("verbose"))) for p in seen]
        assert calls.count(("ctx_a", True)) == 1
        assert calls.count(("ctx_a", False)) == 1
        assert calls.count(("ctx_b", False)) == 1
        assert ("ctx_b", True) not in calls
        by_tc = {c["testcase"]: c for c in res["candidates"]}
        assert by_tc["acme.gate.a"]["status"] == "failed"
        assert by_tc["acme.gate.b"]["status"] == "missing"

    @pytest.mark.asyncio
    async def test_verbose_timeout_retries_first_context_non_verbose_and_recovers_requirements(
        self,
    ):
        policies = [
            {
                "id": "pol-a",
                "decision_context": "ctx_a",
                "subject_type": "product-build",
                "product_versions": ["acme-v2.*"],
                "rules": [
                    {"test_case_name": "acme.gate.a-fail"},
                    {"test_case_name": "acme.gate.a-pass"},
                ],
            },
            {
                "id": "pol-b",
                "decision_context": "ctx_b",
                "subject_type": "product-build",
                "product_versions": ["acme-v2.*"],
                "rules": [{"test_case_name": "acme.gate.b"}],
            },
        ]
        seen: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            payload = json.loads(request.read())
            seen.append(payload)
            ctx = payload["decision_context"]
            if ctx == "ctx_a" and payload.get("verbose"):
                raise httpx.ReadTimeout("timed out", request=request)
            if ctx == "ctx_a":
                return httpx.Response(
                    200,
                    json={
                        "unsatisfied_requirements": [
                            {
                                "type": "test-result-failed",
                                "testcase": "acme.gate.a-fail",
                            }
                        ],
                        "satisfied_requirements": [
                            {
                                "type": "test-result-passed",
                                "testcase": "acme.gate.a-pass",
                            }
                        ],
                    },
                )
            return httpx.Response(200, json={"unsatisfied_requirements": []})

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            res = await suggest_greenwave_testcases(
                settings,
                job_name="target-job",
                build_number=7,
                subject_type="product-build",
                product_version="acme-v2.0",
                subject_identifier="acme-v2.0-1",
            )

        assert res["decision_checked"] is True
        calls = [(p["decision_context"], bool(p.get("verbose"))) for p in seen]
        assert calls.count(("ctx_a", True)) == 1
        assert calls.count(("ctx_a", False)) == 1
        assert calls.count(("ctx_b", False)) == 1
        assert ("ctx_b", True) not in calls
        by_tc = {c["testcase"]: c for c in res["candidates"]}
        assert by_tc["acme.gate.a-fail"]["status"] == "failed"
        assert by_tc["acme.gate.a-pass"]["status"] == "passed"

    @pytest.mark.asyncio
    async def test_matched_job_in_policy_status_policy_ranks_above_unmatched_policy(
        self,
    ):
        matched_bucket = gw_policies._candidate_sort_bucket(
            {
                "testcase": "acme.gate.matched",
                "status": "policy",
                "score": 0,
                "decision_context": "ctx_release",
                "policy_id": "pol-gate",
                "in_policy": True,
                "matched_job": True,
            }
        )
        unmatched_bucket = gw_policies._candidate_sort_bucket(
            {
                "testcase": "acme.gate.unmatched",
                "status": "policy",
                "score": 100,
                "decision_context": "ctx_release",
                "policy_id": "pol-gate",
                "in_policy": True,
                "matched_job": False,
            }
        )
        assert matched_bucket == 1
        assert unmatched_bucket == 0
        assert matched_bucket > unmatched_bucket

        policies = [
            {
                "id": "pol-gate",
                "decision_context": "ctx_release",
                "subject_type": "product-build",
                "product_versions": ["acme-v2.*"],
                "rules": [
                    {"test_case_name": "acme.gate.target-unrelated"},
                    {"test_case_name": "acme.gate.matched-only"},
                ],
            }
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            return httpx.Response(
                200,
                json={
                    "policies_satisfied": True,
                    "unsatisfied_requirements": [],
                    "satisfied_requirements": [],
                    "results": [
                        {
                            "ref_url": "https://ci.example.com/job/target-job/9/",
                            "outcome": "PASSED",
                            "testcase": {"name": "acme.gate.matched-only"},
                        }
                    ],
                },
            )

        settings = _make_settings(greenwave_policy_url=POLICY_BASE)
        with _mock_async_http(handler):
            res = await suggest_greenwave_testcases(
                settings,
                job_name="target-job",
                build_number=9,
                subject_type="product-build",
                product_version="acme-v2.0",
                subject_identifier="acme-v2.0-1",
            )

        assert [c["testcase"] for c in res["candidates"]] == [
            "acme.gate.matched-only",
            "acme.gate.target-unrelated",
        ]
        assert res["candidates"][0]["matched_job"] is True
        assert res["candidates"][0]["status"] == "policy"
        assert res["candidates"][1]["matched_job"] is False
        assert res["candidates"][1]["status"] == "policy"
        assert res["candidates"][1]["score"] > res["candidates"][0]["score"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("subject_identifier", "product_version", "expected_subject", "expected_pv"),
        [
            ("pkg-{tag}", "pkg-v{ver}", "", ""),
            ("pkg-{TAG}", "pkg-v{VER}", "", ""),
            (
                "pkg-{tag}",
                "hco-bundle-registry-container-v4.20.1",
                "",
                "hco-bundle-registry-container-v4.20.1",
            ),
            (
                "hco-bundle-registry-container-v4.20.1-1",
                "pkg-v{ver}",
                "hco-bundle-registry-container-v4.20.1-1",
                "",
            ),
        ],
    )
    async def test_placeholder_inputs_ignored_for_matching_and_decision_probe(
        self,
        subject_identifier: str,
        product_version: str,
        expected_subject: str,
        expected_pv: str,
    ):
        """Literal {placeholder} inputs are treated as empty and never sent to POST /decision."""
        decision_calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": SAMPLE_POLICIES})
            decision_calls.append(str(request.url))
            raise AssertionError(f"POST /decision must not be called: {request.url}")

        settings = _make_settings(
            greenwave_policy_url=POLICY_BASE,
            greenwave_subject_type="product-build",
        )
        with _mock_async_http(handler):
            res = await suggest_greenwave_testcases(
                settings,
                job_name="cnv-network-tier2",
                product_version=product_version,
                subject_identifier=subject_identifier,
            )

        assert decision_calls == []
        assert res["decision_checked"] is False
        assert res["subject_identifier"] == expected_subject
        assert res["product_version"] == expected_pv
        # When product_version had a placeholder, it wasn't used to filter out matching policies.
        expected_testcases = (
            {
                "cnv-qe.product-build.tier-2.network-gating",
                "cnv-qe.product-build.tier-1.storage-gating",
            }
            if expected_pv
            else {
                "cnv-qe.product-build.tier-2.network-gating",
                "cnv-qe.product-build.tier-1.storage-gating",
                "cnv-qe.product-build.tier-2.compute-gating",
            }
        )
        assert {c["testcase"] for c in res["candidates"]} == expected_testcases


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

    def test_admin_policies_endpoint_uses_greenwave_product_and_allows_empty_query_override(
        self, tmp_path: Path
    ):
        db_path = tmp_path / "gw_admin_product_filter.db"
        env = {
            "GREENWAVE_POLICY_URL": POLICY_BASE,
            "GREENWAVE_PRODUCT": "hco-bundle",
        }

        def ok_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"policies": SAMPLE_POLICIES})

        for client in make_app_client(db_path, env):
            admin_login(client)
            with _mock_async_http(ok_handler):
                # Omitting ?query= uses settings.greenwave_product
                default_resp = client.get("/api/admin/greenwave/policies")
                # Explicit ?query= (empty) overrides to unfiltered
                empty_resp = client.get("/api/admin/greenwave/policies?query=")
                # Explicit ?query=fedora overrides to "fedora"
                other_resp = client.get(
                    "/api/admin/greenwave/policies", params={"query": "fedora"}
                )
                # Over-length query rejected by FastAPI max_length=256
                too_long_resp = client.get(
                    "/api/admin/greenwave/policies", params={"query": "a" * 257}
                )

            assert default_resp.status_code == 200
            default_data = default_resp.json()
            assert default_data["query"] == "hco-bundle"
            assert default_data["matched_policies"] == 2
            assert default_data["total_policies"] == 3

            assert empty_resp.status_code == 200
            empty_data = empty_resp.json()
            assert empty_data["query"] == ""
            assert empty_data["matched_policies"] == 3
            assert empty_data["total_policies"] == 3

            assert other_resp.status_code == 200
            other_data = other_resp.json()
            assert other_data["query"] == "fedora"
            assert other_data["matched_policies"] == 1
            assert other_data["total_policies"] == 3

            assert too_long_resp.status_code == 422

    @pytest.mark.parametrize(
        "bad_query",
        [
            "alpha\x00beta",
            "alpha\u2028beta",
            "alpha\nbeta",
            "a" * (GREENWAVE_PRODUCT_MAX_LENGTH + 1),
        ],
    )
    def test_admin_policies_endpoint_rejects_invalid_query_with_422(
        self, tmp_path: Path, bad_query: str
    ):
        db_path = tmp_path / "gw_admin_bad_query.db"
        env = {"GREENWAVE_POLICY_URL": POLICY_BASE}
        fetch_calls = 0

        def ok_handler(_request: httpx.Request) -> httpx.Response:
            nonlocal fetch_calls
            fetch_calls += 1
            return httpx.Response(200, json={"policies": SAMPLE_POLICIES})

        for client in make_app_client(db_path, env):
            admin_login(client)
            with _mock_async_http(ok_handler):
                resp = client.get(
                    "/api/admin/greenwave/policies", params={"query": bad_query}
                )
            assert resp.status_code == 422
        assert fetch_calls == 0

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
                "hco-bundle-registry-container-v{ver}"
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
            assert body["recommendation_reason"] == "failed_gate_match"

            # 2b. Child build_number is forwarded so verbose ref_url matches this job
            clear_policy_cache()

            def verbose_handler(request: httpx.Request) -> httpx.Response:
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
                                        {"test_case_name": "acme.unrelated.gate-name"}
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
                                "testcase": "acme.unrelated.gate-name",
                            }
                        ],
                        "results": [
                            {
                                "ref_url": "https://jenkins.example.com/job/cnv-5.0-network-gating/42/",
                                "outcome": "FAILED",
                                "testcase": {"name": "acme.unrelated.gate-name"},
                            }
                        ],
                    },
                )

            with _mock_async_http(verbose_handler):
                matched_resp = client.get(
                    "/api/results/job-gw-1/greenwave-suggestions",
                    params={
                        "child_job_name": "cnv-5.0-network-gating",
                        "child_build_number": 42,
                    },
                )
            assert matched_resp.status_code == 200
            matched_body = matched_resp.json()
            assert matched_body["recommended_testcase"] == "acme.unrelated.gate-name"
            assert matched_body["recommendation_reason"] == "matched_job_blocking"
            assert matched_body["candidates"][0]["matched_job"] is True
            assert matched_body["candidates"][0]["in_policy"] is True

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
            assert soft_body["recommendation_reason"] == ""
            assert soft_body["decision_checked"] is False
            assert "HTTP 503" in soft_body["error"]

    def test_results_greenwave_suggestions_prow_build_id_and_non_ascii_digit_safety(
        self, tmp_path: Path
    ):
        db_path = tmp_path / "gw_prow_build_id.db"
        env = {
            "GREENWAVE_POLICY_URL": POLICY_BASE,
            "GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER": "acme-{tag}",
            "GREENWAVE_DEFAULT_PRODUCT_VERSION": "acme-v{ver}",
        }

        async def _seed() -> None:
            # Prow job: build_number=0, numeric ASCII build_id
            await storage.save_result(
                job_id="job-prow-1",
                jenkins_url="https://prow.example.com/view/gs/logs/prow-net-job/1894561234567890123",
                status="completed",
                result={
                    "job_name": "prow-net-job",
                    "build_number": 0,
                    "build_id": "1894561234567890123",
                    "tags": ["v2.0.1-1"],
                    "failures": [],
                },
            )
            # Non-ASCII Unicode digit build_id ('²'.isdigit() is True, int('²') raises ValueError)
            await storage.save_result(
                job_id="job-unicode-1",
                jenkins_url="https://ci.example.com/job/unicode-job/2",
                status="completed",
                result={
                    "job_name": "unicode-job",
                    "build_number": 0,
                    "build_id": "²",
                    "tags": ["v2.0.1-1"],
                    "failures": [],
                },
            )

        policies = [
            {
                "id": "acme-pol",
                "decision_context": "ctx_release",
                "subject_type": "product-build",
                "product_versions": ["acme-v2.*"],
                "rules": [
                    {"test_case_name": "acme.gate.stale-prow"},
                    {"test_case_name": "acme.gate.exact-prow"},
                ],
            }
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/policies"):
                return httpx.Response(200, json={"policies": policies})
            return httpx.Response(
                200,
                json={
                    "policies_satisfied": False,
                    "unsatisfied_requirements": [
                        {
                            "type": "test-result-failed",
                            "testcase": "acme.gate.stale-prow",
                        },
                        {
                            "type": "test-result-failed",
                            "testcase": "acme.gate.exact-prow",
                        },
                    ],
                    "results": [
                        {
                            "ref_url": "https://prow.example.com/view/gs/logs/prow-net-job/1894561234567890122/",
                            "outcome": "FAILED",
                            "testcase": {"name": "acme.gate.stale-prow"},
                        },
                        {
                            "ref_url": "https://prow.example.com/view/gs/logs/prow-net-job/1894561234567890123/",
                            "outcome": "FAILED",
                            "testcase": {"name": "acme.gate.exact-prow"},
                        },
                    ],
                },
            )

        for client in make_app_client(db_path, env):
            asyncio.run(_seed())
            _create_viewer_and_login(client)

            # 1. Prow numeric build_id resolves to exact build match
            with _mock_async_http(handler):
                prow_resp = client.get("/api/results/job-prow-1/greenwave-suggestions")
            assert prow_resp.status_code == 200
            prow_body = prow_resp.json()
            assert prow_body["recommended_testcase"] == "acme.gate.exact-prow"
            assert prow_body["recommendation_reason"] == "matched_job_blocking"

            # 2. Non-ASCII digit '²' does not raise 500; passes build_number=None cleanly
            clear_policy_cache()
            with _mock_async_http(handler):
                uni_resp = client.get(
                    "/api/results/job-unicode-1/greenwave-suggestions"
                )
            assert uni_resp.status_code == 200
            assert uni_resp.json()["configured"] is True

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
