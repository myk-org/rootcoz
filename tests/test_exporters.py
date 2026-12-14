"""Tests for the exporter plugin architecture."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from rootcoz import main
from rootcoz.exporters.base import ExportContext, Exporter, ExporterResult


def _reviewed_map(*test_names: str) -> dict[str, dict]:
    """Review-state map marking every named test as reviewed."""
    return {
        name: {"reviewed": True, "username": "admin", "updated_at": ""}
        for name in test_names
    }


def _make_mock_exporter(
    *,
    result: ExporterResult | None = None,
    side_effect: Exception | None = None,
) -> MagicMock:
    mock_exporter = MagicMock()
    if side_effect is not None:
        mock_exporter.push = AsyncMock(side_effect=side_effect)
    else:
        mock_exporter.push = AsyncMock(
            return_value=result
            or ExporterResult(
                success=True,
                message="Pushed 2 items",
                details={"pushed": 2},
            )
        )
    mock_exporter.__enter__ = MagicMock(return_value=mock_exporter)
    mock_exporter.__exit__ = MagicMock(return_value=False)
    return mock_exporter


def _default_export_ctx(failures: list[dict] | None = None) -> ExportContext:
    return ExportContext(
        job_id="job-1",
        job_name="test-job",
        build_number="1",
        jenkins_url="https://jenkins.example.com/job/test-job/1/",
        failures=failures if failures is not None else [{"test_name": "t"}],
        report_url="https://rootcoz.example.com/results/job-1",
    )


@pytest.fixture
def _init_db(temp_db_path):
    """Initialize the storage schema at the temp DB path."""
    from rootcoz import storage

    with patch.object(storage, "DB_PATH", temp_db_path):
        asyncio.run(storage.init_db())
        yield


#: Stored result for the review-gate tests: two failures, no reviews.
_GATE_STORED = {
    "result": {
        "job_name": "test-job",
        "build_number": "1",
        "failures": [{"test_name": "t1"}, {"test_name": "t2"}],
    }
}

# Job with one top-level failure plus two child failures, for scoped-review tests.
_GATE_CHILD_STORED = {
    "result": {
        "job_name": "test-job",
        "build_number": "1",
        "failures": [{"test_name": "top"}],
        "child_job_analyses": [
            {
                "job_name": "runner",
                "build_number": 5,
                "failures": [{"test_name": "c1"}, {"test_name": "c2"}],
            }
        ],
    }
}

# Same test name in two builds of one child job: both share the review key
# ``runner#0::dup`` under a wildcard (build 0) review.
_GATE_SHARED_STORED = {
    "result": {
        "job_name": "test-job",
        "build_number": "1",
        "failures": [],
        "child_job_analyses": [
            {
                "job_name": "runner",
                "build_number": 5,
                "failures": [{"test_name": "dup"}],
            },
            {
                "job_name": "runner",
                "build_number": 6,
                "failures": [{"test_name": "dup"}],
            },
        ],
    }
}


def _rp_settings(**overrides) -> MagicMock:
    settings = MagicMock()
    settings.reportportal_enabled = overrides.get("enabled", True)
    settings.rp.url = overrides.get("url", "https://rp.example.com")
    if "api_token" in overrides:
        settings.rp.api_token = overrides["api_token"]
    else:
        settings.rp.api_token.get_secret_value.return_value = overrides.get(
            "token_value", "test-token"
        )
    settings.rp.project = overrides.get("project", "test-project")
    settings.rp.verify_ssl = True
    settings.rp.push_classifications = overrides.get("push_classifications", True)
    settings.rp.push_rootcoz_url = overrides.get("push_rootcoz_url", True)
    settings.rp.push_tracker_links = overrides.get("push_tracker_links", True)
    return settings


class TestCreateExporter:
    """Tests for _create_exporter() factory and _available_exporters() in main.py."""

    def test_create_reportportal_exporter(self):
        from rootcoz.exporters.reportportal import ReportPortalClient
        from rootcoz.main import _create_exporter

        with (
            patch("rootcoz.exporters.reportportal.RPClient"),
            patch(
                "rootcoz.main._extract_base_url",
                return_value="https://rootcoz.example.com",
            ),
        ):
            exporter = _create_exporter("reportportal", _rp_settings())
            assert isinstance(exporter, ReportPortalClient)
            exporter.close()

    @pytest.mark.parametrize(
        ("plugin", "overrides", "base_url", "match"),
        [
            ("reportportal", {"enabled": False}, "https://rc.example.com", "disabled"),
            ("reportportal", {"push_rootcoz_url": True}, "", "PUBLIC_BASE_URL"),
            ("nonexistent", {}, "https://rc.example.com", "Unknown exporter plugin"),
            (
                "reportportal",
                {"url": None, "push_rootcoz_url": False},
                "",
                "reportportal_url is required",
            ),
            (
                "reportportal",
                {"api_token": None, "push_rootcoz_url": False},
                "",
                "reportportal_api_token is required",
            ),
            (
                "reportportal",
                {"token_value": "", "push_rootcoz_url": False},
                "",
                "reportportal_api_token is required",
            ),
            (
                "reportportal",
                {"project": None, "push_rootcoz_url": False},
                "",
                "reportportal_project is required",
            ),
            (
                "reportportal",
                {
                    "push_classifications": False,
                    "push_rootcoz_url": False,
                    "push_tracker_links": False,
                },
                "",
                "push content toggles are disabled",
            ),
        ],
    )
    def test_create_exporter_validation_errors(
        self, plugin, overrides, base_url, match
    ):
        from rootcoz.main import _create_exporter

        with (
            patch("rootcoz.main._extract_base_url", return_value=base_url),
            pytest.raises(ValueError, match=match),
        ):
            _create_exporter(plugin, _rp_settings(**overrides))

    def test_available_exporters_disabled_when_all_toggles_off(self):
        from rootcoz.main import _available_exporters

        settings = _rp_settings(
            push_classifications=False,
            push_rootcoz_url=False,
            push_tracker_links=False,
        )
        exporters = _available_exporters(settings)
        rp = next(e for e in exporters if e.name == "reportportal")
        assert rp.enabled is False


class TestExporterEndpoints:
    """Tests for the generic exporter API endpoints."""

    @pytest.fixture
    def temp_db_path(self, tmp_path):
        return tmp_path / "test.db"

    @staticmethod
    def _post_reviewed_push(
        temp_db_path,
        *,
        create_mock,
        plugin: str = "reportportal",
    ):
        from tests.conftest import admin_login, make_app_client

        for client in make_app_client(temp_db_path):
            admin_login(client)
            with (
                patch("rootcoz.main.get_result", new_callable=AsyncMock) as mock_get,
                patch("rootcoz.main._create_exporter", create_mock),
                patch(
                    "rootcoz.main._build_export_context", new_callable=AsyncMock
                ) as mock_ctx,
                patch(
                    "rootcoz.main.storage.get_reviews_for_job",
                    new_callable=AsyncMock,
                    return_value=_reviewed_map("t"),
                ),
            ):
                mock_get.return_value = {"result": {"failures": [{"test_name": "t"}]}}
                mock_ctx.return_value = _default_export_ctx()
                return client.post(f"/results/job-1/push/{plugin}")
        raise AssertionError("no client yielded")  # pragma: no cover

    @pytest.mark.parametrize(
        ("env_overrides", "expected_rp", "expected_dd"),
        [
            (None, False, False),
            ({"RP_ALLOW_UNREVIEWED_PUSH": "true"}, True, False),
            ({"DD_ALLOW_UNREVIEWED_PUSH": "true"}, False, True),
        ],
    )
    def test_list_exporters_and_per_plugin_unreviewed_toggles(
        self, _init_db, temp_db_path, env_overrides, expected_rp, expected_dd
    ):
        """GET /api/exporters lists exporters with isolated allow_unreviewed_push flags."""
        from tests.conftest import admin_login, make_app_client

        for client in make_app_client(temp_db_path, env_overrides=env_overrides):
            admin_login(client)
            response = client.get("/api/exporters")
            assert response.status_code == 200
            data = response.json()
            assert isinstance(data, list) and len(data) >= 2
            rp = next(e for e in data if e["name"] == "reportportal")
            dd = next(e for e in data if e["name"] == "datadog")
            assert rp["display_name"] == "Report Portal"
            assert "enabled" in rp
            assert rp["allow_unreviewed_push"] is expected_rp
            assert dd["allow_unreviewed_push"] is expected_dd

    def test_unknown_plugin_has_no_unreviewed_push_escape_hatch(self):
        """Plugins without a toggle entry are gated (false), never open."""
        from rootcoz.config import Settings
        from rootcoz.main import _allows_unreviewed_push

        settings = Settings(
            rp_allow_unreviewed_push=True, dd_allow_unreviewed_push=True
        )
        assert _allows_unreviewed_push("unknown-exporter", settings) is False
        assert _allows_unreviewed_push("reportportal", settings) is True
        assert _allows_unreviewed_push("datadog", settings) is True

    @pytest.mark.parametrize(
        ("plugin", "stored", "expected_status", "detail_substr"),
        [
            (
                "nonexistent",
                {"result": {"failures": []}},
                400,
                "Unknown exporter plugin",
            ),
            ("INVALID!", None, 422, None),
            ("reportportal", None, 404, None),
        ],
    )
    def test_push_to_exporter_client_errors(
        self, _init_db, temp_db_path, plugin, stored, expected_status, detail_substr
    ):
        from tests.conftest import admin_login, make_app_client

        for client in make_app_client(temp_db_path):
            admin_login(client)
            with patch(
                "rootcoz.main.get_result", new_callable=AsyncMock, return_value=stored
            ):
                response = client.post(f"/results/job-1/push/{plugin}")
            assert response.status_code == expected_status
            if detail_substr:
                assert detail_substr in response.json()["detail"]

    def test_push_to_exporter_success(self, _init_db, temp_db_path):
        """POST /push/{plugin_name} dispatches to exporter and returns result."""
        mock_exporter = _make_mock_exporter(
            result=ExporterResult(
                success=True,
                message="Pushed 3 items",
                details={"pushed": 3, "errors": [], "launch_id": 42},
            )
        )
        response = self._post_reviewed_push(
            temp_db_path, create_mock=MagicMock(return_value=mock_exporter)
        )
        assert response.status_code == 200
        data = response.json()
        assert data["pushed"] == 3
        assert data["launch_id"] == 42

    def test_push_to_exporter_viewer_forbidden(self, _init_db, temp_db_path):
        """POST /push/{plugin_name} returns 403 for viewer role."""
        from tests.conftest import admin_login, make_app_client

        for client in make_app_client(temp_db_path):
            reg = client.post("/api/auth/register", json={"username": "viewer1"})
            api_key = reg.json().get("api_key", "")
            client.post(
                "/api/auth/login",
                json={"username": "viewer1", "api_key": api_key},
            )
            admin_login(client)
            client.put("/api/admin/users/viewer1/role", json={"role": "viewer"})
            client.post(
                "/api/auth/login",
                json={"username": "viewer1", "api_key": api_key},
            )
            response = client.post("/results/job-1/push/reportportal")
            assert response.status_code == 403

    def test_push_to_exporter_details_cannot_overwrite_envelope(
        self, _init_db, temp_db_path
    ):
        """Details keys must not overwrite standardized success/message fields."""
        mock_exporter = _make_mock_exporter(
            result=ExporterResult(
                success=True,
                message="Pushed 1 item",
                details={"pushed": 1, "success": False, "message": "overwritten"},
            )
        )
        response = self._post_reviewed_push(
            temp_db_path, create_mock=MagicMock(return_value=mock_exporter)
        )
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert data["message"] == "Pushed 1 item"
        assert data["pushed"] == 1

    @pytest.mark.parametrize(
        ("create_mock", "expected_detail"),
        [
            (
                MagicMock(
                    return_value=_make_mock_exporter(side_effect=RuntimeError("boom"))
                ),
                "failed unexpectedly",
            ),
            (
                MagicMock(side_effect=OSError("connection refused")),
                "connection refused",
            ),
        ],
    )
    def test_push_to_exporter_upstream_errors_return_502(
        self, _init_db, temp_db_path, create_mock, expected_detail
    ):
        """Unexpected push() or constructor OSError failures map to controlled 502."""
        response = self._post_reviewed_push(temp_db_path, create_mock=create_mock)
        assert response.status_code == 502
        assert expected_detail in response.json()["detail"]


class TestUnreviewedPushGating:
    """Manual exporter pushes require all failures reviewed, per exporter.

    The gate mirrors the auto-push review-completion check; the escape
    hatch is a separate server-level toggle per exporter
    (``rp_allow_unreviewed_push`` / ``dd_allow_unreviewed_push``).
    """

    def _post(
        self,
        temp_db_path,
        plugin: str,
        *,
        env: dict[str, str] | None = None,
        reviews: dict | None = None,
        stored: dict | None = None,
        path: str | None = None,
    ) -> tuple:
        """POST a push for a 2-failure job; returns (response, create_mock)."""
        from tests.conftest import admin_login, make_app_client

        for client in make_app_client(temp_db_path, env_overrides=env):
            admin_login(client)
            mock_create = MagicMock(return_value=_make_mock_exporter())
            with (
                patch("rootcoz.main.get_result", new_callable=AsyncMock) as mock_get,
                patch("rootcoz.main._create_exporter", mock_create),
                patch(
                    "rootcoz.main._build_export_context", new_callable=AsyncMock
                ) as mock_ctx,
            ):
                mock_get.return_value = stored or _GATE_STORED
                mock_ctx.return_value = _default_export_ctx(
                    failures=[{"test_name": "t1"}, {"test_name": "t2"}]
                )
                url = path or f"/results/job-1/push/{plugin}"
                if reviews is None:
                    response = client.post(url)
                else:
                    with patch(
                        "rootcoz.main.storage.get_reviews_for_job",
                        new_callable=AsyncMock,
                        return_value=reviews,
                    ):
                        response = client.post(url)
            return response, mock_create
        raise AssertionError("no client yielded")  # pragma: no cover

    @pytest.mark.parametrize(
        ("plugin", "env", "reviews", "expected_status", "detail_substrings"),
        [
            pytest.param(
                "reportportal",
                None,
                None,
                409,
                [
                    "job has 2 unreviewed failure(s) — review them before pushing — an admin can allow this with RP_ALLOW_UNREVIEWED_PUSH=true"
                ],
                id="rp-unreviewed-409-names-escape-hatch",
            ),
            pytest.param(
                "datadog",
                None,
                None,
                409,
                ["2 unreviewed failure(s)"],
                id="dd-unreviewed-409",
            ),
            pytest.param(
                "reportportal",
                None,
                _reviewed_map("t1"),
                409,
                ["1 unreviewed failure(s)"],
                id="partial-reviews-409",
            ),
            pytest.param(
                "datadog",
                {"RP_ALLOW_UNREVIEWED_PUSH": "true"},
                None,
                409,
                [],
                id="rp-toggle-does-not-ungate-dd",
            ),
            pytest.param(
                "reportportal",
                {"DD_ALLOW_UNREVIEWED_PUSH": "true"},
                None,
                409,
                [],
                id="dd-toggle-does-not-ungate-rp",
            ),
            pytest.param(
                "nonexistent", None, None, 409, [], id="unknown-plugin-gated-by-default"
            ),
            pytest.param(
                "reportportal",
                None,
                _reviewed_map("gone-test", "another-gone"),
                409,
                ["2 unreviewed failure(s)"],
                id="unrelated-reviews",
            ),
            pytest.param(
                "reportportal",
                None,
                _reviewed_map("t1", "t2"),
                200,
                [],
                id="all-reviewed-succeeds",
            ),
            pytest.param(
                "datadog",
                {"DD_ALLOW_UNREVIEWED_PUSH": "true"},
                None,
                200,
                [],
                id="own-toggle-allows-unreviewed",
            ),
        ],
    )
    def test_unreviewed_push_gating_matrix(
        self,
        _init_db,
        temp_db_path,
        plugin,
        env,
        reviews,
        expected_status,
        detail_substrings,
    ):
        response, mock_create = self._post(
            temp_db_path, plugin, env=env, reviews=reviews
        )
        assert response.status_code == expected_status
        if expected_status == 200:
            assert response.json()["pushed"] == 2
            mock_create.assert_called_once()
        else:
            mock_create.assert_not_called()
            detail = response.json()["detail"]
            for substr in detail_substrings:
                assert substr in detail

    @pytest.mark.parametrize(
        ("stored", "reviews", "path", "expected_status", "detail_substrings"),
        [
            pytest.param(
                _GATE_CHILD_STORED,
                _reviewed_map("runner#0::c1"),
                None,
                409,
                ["2 unreviewed failure(s)"],
                id="wildcard-one-child-leaves-others-gated",
            ),
            pytest.param(
                _GATE_SHARED_STORED,
                _reviewed_map("runner#5::dup"),
                None,
                409,
                ["1 unreviewed failure(s)"],
                id="exact-build-does-not-cover-other-builds",
            ),
            pytest.param(
                _GATE_SHARED_STORED,
                _reviewed_map("runner#0::dup"),
                None,
                200,
                [],
                id="shared-wildcard-covers-both-builds",
            ),
            pytest.param(
                _GATE_CHILD_STORED,
                _reviewed_map("top", "runner#5::c1", "runner#5::c2"),
                None,
                200,
                [],
                id="child-scoped-job-fully-reviewed",
            ),
            pytest.param(
                _GATE_CHILD_STORED,
                _reviewed_map("runner#5::c1", "runner#5::c2"),
                "/results/job-1/push/reportportal?child_job_name=runner&child_build_number=5",
                200,
                [],
                id="reviewed-child-pushes-while-parent-unreviewed",
            ),
            pytest.param(
                _GATE_CHILD_STORED,
                _reviewed_map("top"),
                "/results/job-1/push/reportportal?child_job_name=runner&child_build_number=5",
                409,
                ["child job 'runner' #5", "2 unreviewed failure(s)"],
                id="unreviewed-child-blocks-child-push",
            ),
        ],
    )
    def test_child_and_wildcard_review_gating(
        self,
        _init_db,
        temp_db_path,
        stored,
        reviews,
        path,
        expected_status,
        detail_substrings,
    ):
        response, mock_create = self._post(
            temp_db_path,
            "reportportal",
            reviews=reviews,
            stored=stored,
            path=path,
        )
        assert response.status_code == expected_status, response.text
        if expected_status == 200:
            mock_create.assert_called_once()
        else:
            mock_create.assert_not_called()
            detail = response.json()["detail"]
            for substr in detail_substrings:
                assert substr in detail

    @pytest.mark.parametrize(
        ("path", "detail_substr"),
        [
            (
                "/results/job-1/push/reportportal?child_job_name=nope&child_build_number=9",
                "not found",
            ),
            (
                "/results/job-1/push/reportportal?child_job_name=runner",
                None,
            ),
        ],
    )
    def test_invalid_child_scope_returns_400(
        self, _init_db, temp_db_path, path, detail_substr
    ):
        """Invalid scope parameters are client errors, caught before the exporter."""
        response, mock_create = self._post(
            temp_db_path, "reportportal", stored=_GATE_CHILD_STORED, path=path
        )
        assert response.status_code == 400
        if detail_substr:
            assert detail_substr in response.json()["detail"]
        mock_create.assert_not_called()


class TestPushScopes:
    """Auto-push builds one context per scope, so scope enumeration is a contract."""

    @pytest.mark.parametrize(
        ("result", "expected"),
        [
            pytest.param(
                _GATE_CHILD_STORED["result"],
                [(None, None), ("runner", 5)],
                id="parent-and-child",
            ),
            pytest.param(
                {
                    "job_name": "p",
                    "build_number": "1",
                    "failures": [],
                    "child_job_analyses": [
                        {
                            "job_name": "runner",
                            "build_number": 5,
                            "failures": [{"test_name": "c"}],
                        }
                    ],
                },
                [("runner", 5)],
                id="child-only",
            ),
            pytest.param(
                {
                    "failures": [],
                    "child_job_analyses": [
                        {
                            "job_name": "runner",
                            "build_number": 5,
                            "failures": [{"test_name": "c"}],
                            "failed_children": [
                                {
                                    "job_name": "inner",
                                    "build_number": 7,
                                    "failures": [{"test_name": "d"}],
                                }
                            ],
                        },
                        {
                            "job_name": "runner",
                            "build_number": 5,
                            "failures": [{"test_name": "c"}],
                        },
                    ],
                },
                [("runner", 5), ("inner", 7)],
                id="nested-and-deduplicated",
            ),
        ],
    )
    def test_push_scopes(self, result, expected):
        assert main._push_scopes(result) == expected


class TestExporterCapabilities:
    """Tests for exporter capability flags and gating helpers."""

    @pytest.mark.parametrize(
        ("plugins", "expected"),
        [
            (["reportportal"], True),
            (["datadog"], True),
            (["nonexistent"], False),
            ([], False),
            (["nonexistent", "reportportal"], True),
        ],
    )
    def test_needs_history_classifications(self, plugins, expected):
        from rootcoz.exporters.datadog import DatadogExporter
        from rootcoz.exporters.reportportal import ReportPortalClient
        from rootcoz.main import _exporter_needs_history_classifications

        assert Exporter.needs_history_classifications is False
        assert ReportPortalClient.needs_history_classifications is True
        assert DatadogExporter.needs_history_classifications is True
        assert _exporter_needs_history_classifications(plugins) is expected

    @pytest.mark.parametrize(
        ("plugins", "rp_toggle", "dd_toggle", "expected"),
        [
            (["reportportal"], True, False, True),
            (["reportportal"], False, True, False),
            (["datadog"], False, True, True),
            (["datadog"], True, False, False),
            (["nonexistent"], True, True, False),
        ],
    )
    def test_needs_tracked_in_links(self, plugins, rp_toggle, dd_toggle, expected):
        from rootcoz.exporters.datadog import DatadogExporter
        from rootcoz.exporters.reportportal import ReportPortalClient
        from rootcoz.main import _exporter_needs_tracked_in_links

        assert Exporter.needs_tracked_in_links is False
        assert ReportPortalClient.needs_tracked_in_links is True
        assert DatadogExporter.needs_tracked_in_links is True
        settings = MagicMock()
        settings.rp_push_tracker_links = rp_toggle
        settings.dd_push_tracker_links = dd_toggle
        assert _exporter_needs_tracked_in_links(plugins, settings) is expected


class TestBuildExportContext:
    """Tests for _build_export_context() history, review, tracked-in, and metadata."""

    @staticmethod
    def _build_ctx(
        *,
        result_data: dict | None = None,
        fetch_history: bool = False,
        fetch_tracked_in_links: bool = False,
        reviews: dict | None = None,
        metadata_rows: dict | None = None,
        metadata_error: Exception | None = None,
        child_job_name: str | None = None,
    ):
        from rootcoz.main import _build_export_context

        if result_data is None:
            result_data = {
                "job_name": "parent",
                "jenkins_url": "https://jenkins.example.com/job/parent/1/",
                "failures": [{"test_name": "t1"}, {"test_name": "t2"}],
            }
        if child_job_name and "child_job_analyses" not in result_data:
            result_data = {
                **result_data,
                "child_job_analyses": [
                    {"job_name": child_job_name, "build_number": 7, "failures": []}
                ],
            }

        if metadata_error is not None:
            meta_mock = AsyncMock(side_effect=metadata_error)
        else:
            rows = metadata_rows or {}

            async def _lookup(job_name):
                return rows.get(job_name)

            meta_mock = AsyncMock(side_effect=_lookup)

        async def _effective_lookup(_job_id, job_name=None):
            return await meta_mock(job_name)

        with (
            patch(
                "rootcoz.main._extract_base_url",
                return_value="https://rc.example.com",
            ),
            patch(
                "rootcoz.main.get_history_classification",
                new_callable=AsyncMock,
                return_value="PRODUCT BUG",
            ) as mock_hist,
            patch(
                "rootcoz.storage.get_all_effective_classifications",
                new_callable=AsyncMock,
                return_value={},
            ),
            patch(
                "rootcoz.main.storage.get_tracked_in_for_scope",
                new_callable=AsyncMock,
                return_value={"t1": [{"url": "https://example.com/1"}]},
            ) as mock_tracked,
            patch(
                "rootcoz.main.storage.get_reviews_for_job",
                new_callable=AsyncMock,
                return_value=reviews or {},
            ),
            patch("rootcoz.main.storage.get_job_metadata", new=meta_mock),
            patch(
                "rootcoz.main.storage.get_effective_result_metadata",
                new=AsyncMock(side_effect=_effective_lookup),
            ),
        ):
            ctx = asyncio.run(
                _build_export_context(
                    job_id="job-1",
                    result_data=result_data,
                    settings=MagicMock(),
                    child_job_name=child_job_name,
                    child_build_number=7 if child_job_name else None,
                    fetch_history=fetch_history,
                    fetch_tracked_in_links=fetch_tracked_in_links,
                )
            )
        return ctx, mock_hist, mock_tracked, meta_mock

    @pytest.mark.parametrize(
        ("fetch_history", "expected_calls", "expected_map"),
        [
            (True, 2, {"t1": "PRODUCT BUG", "t2": "PRODUCT BUG"}),
            (False, 0, {}),
        ],
    )
    def test_fetch_history_flag(self, fetch_history, expected_calls, expected_map):
        ctx, mock_hist, _, _ = self._build_ctx(fetch_history=fetch_history)
        assert mock_hist.await_count == expected_calls
        assert ctx.history_classifications == expected_map

    @pytest.mark.parametrize(
        ("reviews", "expected_reviewed_by"),
        [
            (
                {
                    "t1": {"reviewed": True, "username": "bob"},
                    "t2": {"reviewed": True, "username": "alice"},
                },
                {"t1": "bob", "t2": "alice"},
            ),
            ({"t1": {"reviewed": False, "username": ""}}, {}),
        ],
    )
    def test_reviewed_by_population(self, reviews, expected_reviewed_by):
        ctx, _, _, _ = self._build_ctx(reviews=reviews)
        assert ctx.reviewed_by == expected_reviewed_by

    @pytest.mark.parametrize("fetch_tracked", [True, False])
    def test_fetch_tracked_in_flag(self, fetch_tracked):
        ctx, _, mock_tracked, _ = self._build_ctx(fetch_tracked_in_links=fetch_tracked)
        assert mock_tracked.await_count == (1 if fetch_tracked else 0)
        assert ("t1" in ctx.tracked_in_links) is fetch_tracked

    @pytest.mark.parametrize(
        ("rows", "child_job_name", "expected_team", "expected_calls"),
        [
            pytest.param(
                {
                    "parent": {
                        "team": "mgmt",
                        "tier": "1",
                        "version": "v1",
                        "labels": [],
                    }
                },
                None,
                "mgmt",
                1,
                id="parent-only",
            ),
            pytest.param(
                {
                    "child": {"team": "linux", "tier": "", "version": "", "labels": []},
                    "parent": {"team": "mgmt", "tier": "", "version": "", "labels": []},
                },
                "child",
                "linux",
                1,
                id="child-preferred-over-parent",
            ),
            pytest.param(
                {"parent": {"team": "mgmt", "tier": "", "version": "", "labels": []}},
                "child",
                "mgmt",
                2,
                id="parent-fallback-when-child-missing",
            ),
            pytest.param(
                {
                    "child": {"team": "", "tier": "", "version": "", "labels": ["x"]},
                    "parent": {"team": "mgmt", "tier": "", "version": "", "labels": []},
                },
                "child",
                "mgmt",
                2,
                id="label-only-child-does-not-shadow-parent",
            ),
        ],
    )
    def test_job_metadata_resolution(
        self, rows, child_job_name, expected_team, expected_calls
    ):
        ctx, _, _, meta_mock = self._build_ctx(
            result_data={"job_name": "parent", "failures": []},
            metadata_rows=rows,
            child_job_name=child_job_name,
        )
        assert ctx.job_metadata["team"] == expected_team
        assert meta_mock.await_count == expected_calls

    def test_job_metadata_storage_failure_leaves_empty(self):
        ctx, _, _, _ = self._build_ctx(
            result_data={"job_name": "parent", "failures": []},
            metadata_error=RuntimeError("db down"),
        )
        assert ctx.job_metadata == {}

    def test_per_analysis_metadata_wins_over_job_metadata_in_export_context(
        self, temp_db_path
    ):
        """Two runs sharing job_name push their own per-analysis version/team to Datadog (#801)."""
        from rootcoz import storage
        from rootcoz.exporters.datadog import _metadata_tags
        from rootcoz.main import _build_export_context

        async def _run():
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                await storage.set_job_metadata(
                    "mta-ops-cli-tests",
                    team="mta",
                    tier="t1",
                    version="8.0.0",
                    labels=["legacy"],
                )
                await storage.set_result_metadata(
                    "run-113", version="8.2.4", labels=["mta-8.2.4", "repo-stage"]
                )
                await storage.set_result_metadata(
                    "run-115", version="8.3.4", labels=["mta-8.3.4", "repo-ga"]
                )
                settings = MagicMock()
                settings.metadata_rules = []
                ctx_113 = await _build_export_context(
                    job_id="run-113",
                    result_data={"job_name": "mta-ops-cli-tests", "failures": []},
                    settings=settings,
                    fetch_history=False,
                    fetch_tracked_in_links=False,
                )
                ctx_115 = await _build_export_context(
                    job_id="run-115",
                    result_data={"job_name": "mta-ops-cli-tests", "failures": []},
                    settings=settings,
                    fetch_history=False,
                    fetch_tracked_in_links=False,
                )
                ctx_legacy = await _build_export_context(
                    job_id="run-100-legacy",
                    result_data={"job_name": "mta-ops-cli-tests", "failures": []},
                    settings=settings,
                    fetch_history=False,
                    fetch_tracked_in_links=False,
                )
                return ctx_113, ctx_115, ctx_legacy

        ctx_113, ctx_115, ctx_legacy = asyncio.run(_run())
        assert _metadata_tags(ctx_113.job_metadata) == [
            "team:mta",
            "tier:t1",
            "version:8.2.4",
        ]
        assert _metadata_tags(ctx_115.job_metadata) == [
            "team:mta",
            "tier:t1",
            "version:8.3.4",
        ]
        assert _metadata_tags(ctx_legacy.job_metadata) == [
            "team:mta",
            "tier:t1",
            "version:8.0.0",
        ]


class TestChildReportAnchor:
    """_child_report_anchor must mirror frontend childJobHash.ts (#183).

    The report page assigns each child the id
    ``child-<encodeURIComponent(job_name)>-<build>``, prefixed with every
    ancestor's id joined by ``--`` — the server-built anchor must match
    so pushed report links resolve.
    """

    @staticmethod
    def _tree() -> list[dict]:
        return [
            {
                "job_name": "parent-job",
                "build_number": 3,
                "failures": [],
                "failed_children": [
                    {
                        "job_name": "nested-child",
                        "build_number": 5,
                        "failures": [],
                        "failed_children": [],
                    }
                ],
            }
        ]

    def test_nested_child_gets_parent_qualified_anchor(self):
        from rootcoz.main import _child_report_anchor

        assert (
            _child_report_anchor(self._tree(), "nested-child", 5)
            == "child-parent-job-3--child-nested-child-5"
        )

    def test_direct_child_gets_single_segment(self):
        from rootcoz.main import _child_report_anchor

        children = [{"job_name": "child-job", "build_number": 10}]
        assert _child_report_anchor(children, "child-job", 10) == "child-child-job-10"

    def test_special_characters_match_encode_uri_component(self):
        """Encoding matches encodeURIComponent, not bare percent-encoding.

        ``!`` stays literal under encodeURIComponent (and thus on the
        report page) but is percent-encoded by ``quote(safe='')``;
        ``/`` and spaces are percent-encoded by both.
        """
        from rootcoz.main import _child_report_anchor

        children = [{"job_name": "a b/c!d", "build_number": 7}]
        assert _child_report_anchor(children, "a b/c!d", 7) == "child-a%20b%2Fc!d-7"

    def test_missing_child_falls_back_to_single_segment(self):
        from rootcoz.main import _child_report_anchor

        assert _child_report_anchor([], "ghost job", 4) == "child-ghost%20job-4"

    def test_build_export_context_uses_qualified_anchor(self):
        """The pushed report_url carries the qualified fragment."""
        import asyncio

        from rootcoz.main import _build_export_context

        result_data = {
            "job_name": "j",
            "jenkins_url": "https://jenkins.example.com/job/j/1/",
            "failures": [],
            "child_job_analyses": self._tree(),
        }
        with (
            patch(
                "rootcoz.main._extract_base_url",
                return_value="https://rc.example.com",
            ),
            patch(
                "rootcoz.main.get_history_classification",
                new_callable=AsyncMock,
            ),
            patch(
                "rootcoz.storage.get_tracked_in_for_scope",
                new_callable=AsyncMock,
                return_value={},
            ),
            patch(
                "rootcoz.storage.get_reviews_for_job",
                new_callable=AsyncMock,
                return_value={},
            ),
            # The push pipeline also resolves the job's declared metadata now;
            # a row-less job is the case this test does not care about.
            patch(
                "rootcoz.main.storage.get_job_metadata",
                new=AsyncMock(return_value=None),
            ),
        ):
            ctx = asyncio.run(
                _build_export_context(
                    job_id="job-1",
                    result_data=result_data,
                    settings=MagicMock(),
                    child_job_name="nested-child",
                    child_build_number=5,
                    fetch_history=False,
                    fetch_tracked_in_links=False,
                )
            )
        assert (
            ctx.report_url == "https://rc.example.com/results/job-1"
            "#child-parent-job-3--child-nested-child-5"
        )


class TestExportUrlCredentialStripping:
    """Regression tests for #600: strip embedded URL userinfo across export paths."""

    def test_export_context_strips_userinfo_from_all_urls(self):
        ctx = ExportContext(
            job_id="job-600",
            job_name="child-suite",
            build_number="5",
            jenkins_url="https://ci_user:ci_secret_pw@jenkins.example.com/job/child-suite/5/",  # pragma: allowlist secret
            failures=[{"test_name": "test_a"}],
            report_url="https://rc_user:rc_secret@rootcoz.example.com/results/job-600",  # pragma: allowlist secret
            tracked_in_links={
                "test_a": [
                    {
                        "tracked_in_url": "https://jira_user:jira_secret@jira.example.com/browse/PROJ-1",  # pragma: allowlist secret
                        "tracked_in_type": "jira",
                    },
                    {
                        "url": "https://gh_user:gh_secret@github.com/org/repo/issues/9",  # pragma: allowlist secret
                    },
                ]
            },
        )
        assert ctx.jenkins_url == "https://jenkins.example.com/job/child-suite/5/"
        assert ctx.report_url == "https://rootcoz.example.com/results/job-600"
        assert (
            ctx.tracked_in_links["test_a"][0]["tracked_in_url"]
            == "https://jira.example.com/browse/PROJ-1"
        )
        assert (
            ctx.tracked_in_links["test_a"][1]["url"]
            == "https://github.com/org/repo/issues/9"
        )
        for secret in (
            "ci_secret_pw",
            "rc_secret",
            "jira_secret",
            "gh_secret",
        ):
            assert secret not in repr(ctx)

    def test_build_export_context_strips_child_jenkins_url_and_tracked_in_credentials(
        self,
    ):
        from rootcoz.main import _build_export_context

        result_data = {
            "job_name": "parent-pipeline",
            "build_number": 10,
            "jenkins_url": "https://jenkins.example.com/job/parent-pipeline/10/",
            "failures": [],
            "child_job_analyses": [
                {
                    "job_name": "child-suite",
                    "build_number": 5,
                    "jenkins_url": "https://ci_user:ci_secret_pw@jenkins.example.com/job/child-suite/5/",  # pragma: allowlist secret
                    "failures": [{"test_name": "test_child_fail"}],
                }
            ],
        }
        with (
            patch(
                "rootcoz.main._extract_base_url",
                return_value="https://rc_user:rc_secret@rootcoz.example.com",  # pragma: allowlist secret
            ),
            patch(
                "rootcoz.main.storage.get_tracked_in_for_scope",
                new_callable=AsyncMock,
                return_value={
                    "test_child_fail": [
                        {
                            "tracked_in_url": "https://jira_user:jira_secret@jira.example.com/browse/PROJ-1",  # pragma: allowlist secret
                            "tracked_in_type": "jira",
                            "tracked_in_by": "reviewer",
                        }
                    ]
                },
            ),
            patch(
                "rootcoz.main.storage.get_reviews_for_job",
                new_callable=AsyncMock,
                return_value={},
            ),
            patch(
                "rootcoz.main.storage.get_job_metadata",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            ctx = asyncio.run(
                _build_export_context(
                    job_id="job-child-600",
                    result_data=result_data,
                    settings=MagicMock(),
                    child_job_name="child-suite",
                    child_build_number=5,
                    fetch_history=False,
                    fetch_tracked_in_links=True,
                    # The classification overrides need a DB this test does not
                    # set up.
                    fetch_effective_classifications=False,
                )
            )

        assert ctx.jenkins_url == "https://jenkins.example.com/job/child-suite/5/"
        assert (
            ctx.report_url
            == "https://rootcoz.example.com/results/job-child-600#child-child-suite-5"
        )
        assert (
            ctx.tracked_in_links["test_child_fail"][0]["tracked_in_url"]
            == "https://jira.example.com/browse/PROJ-1"
        )
        for secret in (
            "ci_user",
            "ci_secret_pw",
            "rc_secret",
            "jira_secret",
        ):
            assert secret not in repr(ctx)

    def test_build_export_context_strips_parent_build_url_credentials(self):
        from rootcoz.main import _build_export_context

        result_data = {
            "job_name": "parent-pipeline",
            "build_number": 10,
            "build_url": "https://ci_user:ci_secret_pw@jenkins.example.com/job/parent-pipeline/10/",  # pragma: allowlist secret
            "failures": [],
        }
        with (
            patch("rootcoz.main._extract_base_url", return_value=""),
            patch(
                "rootcoz.main.storage.get_job_metadata",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            ctx = asyncio.run(
                _build_export_context(
                    job_id="job-parent-600",
                    result_data=result_data,
                    settings=MagicMock(),
                    fetch_history=False,
                    fetch_tracked_in_links=False,
                )
            )

        assert ctx.jenkins_url == "https://jenkins.example.com/job/parent-pipeline/10/"
        assert ctx.report_url == ""

    def test_child_job_analysis_jenkins_source_and_tracked_in_request_strip_userinfo(
        self,
    ):
        from rootcoz.config import Settings
        from rootcoz.models import ChildJobAnalysis, SetTrackedInRequest
        from rootcoz.sources.jenkins_source import JenkinsSource, build_jenkins_url

        assert (
            build_jenkins_url(
                "https://ci_user:ci_secret@jenkins.example.com",  # pragma: allowlist secret
                "folder/child",
                5,
            )
            == "https://jenkins.example.com/job/folder/job/child/5/"
        )

        settings = Settings(
            jenkins_url="https://ci_user:ci_secret@jenkins.example.com",  # pragma: allowlist secret
        )
        source = JenkinsSource(
            job_name="child-suite", build_number=5, settings=settings
        )
        assert source.build_url == "https://jenkins.example.com/job/child-suite/5/"

        child = ChildJobAnalysis(
            job_name="child-suite",
            build_number=5,
            jenkins_url="https://ci_user:ci_secret@jenkins.example.com/job/child-suite/5/",  # pragma: allowlist secret
        )
        assert child.build_url == "https://jenkins.example.com/job/child-suite/5/"
        assert child.jenkins_url == "https://jenkins.example.com/job/child-suite/5/"

        req = SetTrackedInRequest(
            test_name="test_a",
            url="https://jira_user:jira_secret@jira.example.com/browse/PROJ-1",  # pragma: allowlist secret
            type="jira",
        )
        assert req.url == "https://jira.example.com/browse/PROJ-1"

    async def test_storage_tracked_in_link_strips_userinfo(self, tmp_path):
        from rootcoz import storage

        db_path = tmp_path / "test_tracked_in.db"
        with patch.object(storage, "DB_PATH", db_path):
            await storage.init_db()
            await storage.save_result(
                "job-til-600", status="completed", result={"summary": "s"}
            )
            await storage.add_tracked_in_link(
                job_id="job-til-600",
                test_name="test_new",
                url="https://jira_user:jira_secret@jira.example.com/browse/PROJ-1",  # pragma: allowlist secret
                tracked_type="jira",
            )
            # Simulate a pre-existing legacy DB row that retained credentials
            async with storage._connect_db() as db:
                await db.execute(
                    "INSERT INTO tracked_in_links "
                    "(job_id, test_name, child_job_name, child_build_number, url, type, created_by) "
                    "VALUES (?, ?, '', 0, ?, 'jira', 'legacy')",
                    (
                        "job-til-600",
                        "test_legacy",
                        "https://old_user:old_secret@jira.example.com/browse/PROJ-2",  # pragma: allowlist secret
                    ),
                )
                await db.commit()

            scoped = await storage.get_tracked_in_for_scope("job-til-600")
            assert (
                scoped["test_new"][0]["tracked_in_url"]
                == "https://jira.example.com/browse/PROJ-1"
            )
            assert (
                scoped["test_legacy"][0]["tracked_in_url"]
                == "https://jira.example.com/browse/PROJ-2"
            )
            assert "jira_secret" not in repr(scoped)
            assert "old_secret" not in repr(scoped)

            # History lookup must also strip credentials from legacy tracked_in_links rows
            await storage.populate_failure_history(
                "job-til-600",
                {
                    "job_name": "suite-600",
                    "build_number": 1,
                    "failures": [
                        {
                            "test_name": "test_legacy",
                            "error": "boom",
                            "analysis": {"classification": "PRODUCT BUG"},
                        }
                    ],
                },
            )
            history = await storage.get_test_history("test_legacy")
            assert history["recent_runs"]
            assert (
                history["recent_runs"][0]["tracked_urls"]
                == "https://jira.example.com/browse/PROJ-2"
            )
            assert "old_secret" not in repr(history)

            # Re-adding the same link updates the legacy row in place (no duplicate)
            updated_id = await storage.add_tracked_in_link(
                job_id="job-til-600",
                test_name="test_legacy",
                url="https://jira.example.com/browse/PROJ-2",
                tracked_type="jira",
                tracked_by="reviewer1",
            )
            assert updated_id > 0
            scoped_after = await storage.get_tracked_in_for_scope("job-til-600")
            assert len(scoped_after["test_legacy"]) == 1
            assert (
                scoped_after["test_legacy"][0]["tracked_in_url"]
                == "https://jira.example.com/browse/PROJ-2"
            )
            async with storage._connect_db() as db:
                cursor = await db.execute(
                    "SELECT url FROM tracked_in_links "
                    "WHERE job_id = 'job-til-600' AND test_name = 'test_legacy'"
                )
                raw_urls = [row["url"] for row in await cursor.fetchall()]
            assert raw_urls == ["https://jira.example.com/browse/PROJ-2"]
