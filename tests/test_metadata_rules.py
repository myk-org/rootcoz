"""Tests for metadata_rules module, auto-assignment, API, and CLI."""

import asyncio
import json as json_mod
import os
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from typer.testing import CliRunner

from rootcoz import storage
from rootcoz.cli.main import app as cli_app
from rootcoz.metadata_rules import load_metadata_rules, match_job_metadata, merge_labels
from tests.conftest import make_test_client

_RULES_ADMIN_KEY = "test-admin-key-16chars"  # pragma: allowlist secret
_RULES_AUTH_HEADERS = {
    "Authorization": f"Bearer {_RULES_ADMIN_KEY}"
}  # pragma: allowlist secret


class TestLoadMetadataRules:
    """Tests for loading rules from YAML and JSON files."""

    @pytest.mark.parametrize(
        ("filename", "content", "expected_len", "first_check"),
        [
            (
                "rules.json",
                json_mod.dumps(
                    {
                        "metadata_rules": [
                            {"pattern": "test-*", "team": "qa", "labels": ["smoke"]},
                            {"pattern": "dev-*", "labels": ["dev"]},
                        ]
                    }
                ),
                2,
                {"pattern": "test-*", "team": "qa", "labels": ["smoke"]},
            ),
            (
                "rules.yaml",
                "metadata_rules:\n  - pattern: 'test-*'\n    team: qa\n    labels: [smoke]\n  - pattern: 'dev-*'\n    labels: [dev]\n",
                2,
                {"pattern": "test-*", "team": "qa"},
            ),
            (
                "bare.json",
                json_mod.dumps([{"pattern": "test-*", "team": "qa"}]),
                1,
                {"pattern": "test-*", "team": "qa"},
            ),
            (
                "single.json",
                json_mod.dumps([{"pattern": "test-*", "labels": "single"}]),
                1,
                {"labels": ["single"]},
            ),
        ],
    )
    def test_load_valid_formats(
        self,
        tmp_path: Path,
        filename: str,
        content: str,
        expected_len: int,
        first_check: dict,
    ) -> None:
        f = tmp_path / filename
        f.write_text(content)
        rules = load_metadata_rules(str(f))
        assert len(rules) == expected_len
        for key, val in first_check.items():
            assert rules[0][key] == val

    @pytest.mark.parametrize(
        ("content", "exc", "match"),
        [
            (None, FileNotFoundError, None),
            (json_mod.dumps([{"team": "qa"}]), ValueError, "missing 'pattern'"),
            ('"just a string"', TypeError, None),
            (json_mod.dumps(["not a dict"]), TypeError, "must be a dict"),
            (json_mod.dumps({"other_key": []}), ValueError, "metadata_rules"),
            (
                json_mod.dumps([{"pattern": "(?P<version>(\\d+)", "team": "qa"}]),
                ValueError,
                "Invalid regex pattern",
            ),
            (
                json_mod.dumps([{"pattern": "test-*", "labels": 123}]),
                ValueError,
                r"labels.*must be a list or string",
            ),
        ],
    )
    def test_load_invalid_inputs_raise(
        self,
        tmp_path: Path,
        content: str | None,
        exc: type[Exception],
        match: str | None,
    ) -> None:
        target = (
            "/nonexistent/rules.json"
            if content is None
            else str(
                (tmp_path / "rules.json").write_text(content)
                and (tmp_path / "rules.json")
            )
        )
        with pytest.raises(exc, match=match):
            load_metadata_rules(target)


class TestMatchJobMetadata:
    """Tests for pattern matching logic."""

    SAMPLE_RULES = (
        {
            "pattern": "test-kubevirt-console-t1-*",
            "team": "console",
            "tier": "t1",
            "labels": ["kubevirt-console"],
        },
        {
            "pattern": "test-pytest-cnv-*-storage-*",
            "team": "storage",
            "tier": "t2",
            "labels": ["pytest"],
        },
    )

    @pytest.mark.parametrize(
        ("job_name", "rules", "expected"),
        [
            (
                "test-kubevirt-console-t1-smoke",
                SAMPLE_RULES,
                {"team": "console", "tier": "t1", "labels": ["kubevirt-console"]},
            ),
            (
                "test-pytest-cnv-4.18-storage-nfs",
                SAMPLE_RULES,
                {"team": "storage", "tier": "t2", "labels": ["pytest"]},
            ),
            (
                "test-something",
                [
                    {"pattern": "test-*", "team": "first-team", "tier": "t1"},
                    {"pattern": "test-*", "team": "second-team", "tier": "t2"},
                ],
                {"team": "first-team", "tier": "t1"},
            ),
            (
                "test-smoke-gating",
                [
                    {"pattern": "test-*-gating", "team": "qa", "labels": ["test"]},
                    {"pattern": "*-gating", "labels": ["gating"]},
                ],
                {"team": "qa", "labels": ["test", "gating"]},
            ),
            (
                "test-foo",
                [
                    {"pattern": "test-*", "labels": ["smoke"]},
                    {"pattern": "test-*", "labels": ["smoke", "extra"]},
                ],
                {"labels": ["smoke", "extra"]},
            ),
            (
                "test-pytest-cnv-4.18z-storage-nfs",
                [
                    {
                        "pattern": r"test-pytest-cnv-(?P<version>[\d.]+z?)-.*",
                        "team": "cnv",
                        "labels": ["pytest"],
                    }
                ],
                {"version": "4.18z", "team": "cnv", "labels": ["pytest"]},
            ),
            (
                "test-42-something",
                [{"pattern": r"test-(?P<version>\d+)-.*", "version": "explicit-v1"}],
                {"version": "explicit-v1"},
            ),
            (
                "dev-my-branch",
                [{"pattern": "dev-*", "labels": ["dev"]}],
                {"team": None, "tier": None, "labels": ["dev"]},
            ),
        ],
    )
    def test_match_rules(self, job_name: str, rules, expected: dict) -> None:
        result = match_job_metadata(job_name, rules)
        assert result is not None
        for key, val in expected.items():
            assert result[key] == val

    @pytest.mark.parametrize(
        ("job_name", "rules"),
        [
            ("unrelated-job-name", SAMPLE_RULES),
            ("any-job", []),
            (
                "unrelated-job",
                [{"pattern": r"test-(?P<version>\d+)-.*", "team": "versioned"}],
            ),
        ],
    )
    def test_no_match_returns_none(self, job_name: str, rules) -> None:
        assert match_job_metadata(job_name, rules) is None


class TestMergeLabels:
    @pytest.mark.parametrize(
        ("inputs", "expected"),
        [
            ((["a", "b"], ["b", "c"], ["a", "d"]), ["a", "b", "c", "d"]),
            ((["Nightly"], ["nightly"]), ["Nightly", "nightly"]),
            ((), []),
            ((None,), []),
            (([],), []),
            ((None, [], ["a"], None, []), ["a"]),
            ((["a", "", "b"], [""]), ["a", "b"]),
        ],
    )
    def test_merge_labels(self, inputs: tuple, expected: list[str]) -> None:
        assert merge_labels(*inputs) == expected


@pytest.fixture
async def setup_test_db(temp_db_path: Path):
    with patch.object(storage, "DB_PATH", temp_db_path):
        await storage.init_db()
        yield temp_db_path


class TestAutoAssignJobMetadata:
    """Tests for auto_assign_job_metadata in storage."""

    RULES = (
        {
            "pattern": "test-*-storage-*",
            "team": "storage",
            "tier": "t2",
            "labels": ["pytest"],
        },
        {"pattern": "dev-*", "labels": ["dev"]},
    )

    @pytest.mark.parametrize(
        ("seed", "job_name", "rules", "extra_labels"),
        [
            (None, "unrelated-job", RULES, None),
            (None, "test-cnv-storage-nfs", [], None),
            (None, "", RULES, None),
            (("job-a", {"team": "t", "labels": ["a"]}), "job-a", RULES, []),
            (("job-x", {"labels": ["a", "b"]}), "job-x", [], ["a", "b"]),
        ],
    )
    async def test_noop_cases_return_none(
        self,
        setup_test_db: Path,
        seed: tuple[str, dict] | None,
        job_name: str,
        rules,
        extra_labels: list[str] | None,
    ) -> None:
        with patch.object(storage, "DB_PATH", setup_test_db):
            if seed:
                await storage.set_job_metadata(seed[0], **seed[1])
            assert (
                await storage.auto_assign_job_metadata(
                    job_name, rules, extra_labels=extra_labels
                )
                is None
            )

    @pytest.mark.parametrize(
        ("seed", "job_name", "rules", "extra_labels", "expected"),
        [
            (
                None,
                "test-cnv-storage-nfs",
                RULES,
                None,
                {"team": "storage", "tier": "t2", "labels": ["pytest"]},
            ),
            (
                None,
                "test-cnv-storage-nfs",
                RULES,
                ["Nightly", "CNV"],
                {
                    "team": "storage",
                    "tier": "t2",
                    "labels": ["pytest", "Nightly", "CNV"],
                },
            ),
            (
                None,
                "unrelated-job",
                [],
                ["Nightly"],
                {"team": None, "tier": None, "labels": ["Nightly"]},
            ),
            (
                {"team": "manual-team"},
                "test-cnv-storage-nfs",
                RULES,
                None,
                {"team": "manual-team", "tier": "t2", "labels": ["pytest"]},
            ),
            (
                {"team": "manual-team", "tier": "t1", "labels": ["existing"]},
                "test-cnv-storage-nfs",
                RULES,
                ["Nightly"],
                {
                    "team": "manual-team",
                    "tier": "t1",
                    "labels": ["existing", "pytest", "Nightly"],
                },
            ),
            (
                {"labels": ["Nightly", "smoke"]},
                "any-job",
                [],
                ["Nightly", "CNV"],
                {"team": None, "labels": ["Nightly", "smoke", "CNV"]},
            ),
            (
                {"labels": ["existing"]},
                "test-cnv-storage-nfs",
                RULES,
                ["Nightly", "CNV"],
                {
                    "team": "storage",
                    "tier": "t2",
                    "version": None,
                    "labels": ["existing", "pytest", "Nightly", "CNV"],
                },
            ),
        ],
    )
    async def test_rules_and_extras_assign_and_merge(
        self,
        setup_test_db: Path,
        seed: dict | None,
        job_name: str,
        rules,
        extra_labels: list[str] | None,
        expected: dict,
    ) -> None:
        with patch.object(storage, "DB_PATH", setup_test_db):
            if seed:
                await storage.set_job_metadata(job_name, **seed)
            result = await storage.auto_assign_job_metadata(
                job_name, rules, extra_labels=extra_labels
            )
            stored = await storage.get_job_metadata(job_name)
            assert result is not None and stored is not None
            for key, val in expected.items():
                assert result[key] == stored[key] == val

    async def test_rule_fills_labels_only_row_across_calls(
        self, setup_test_db: Path
    ) -> None:
        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.auto_assign_job_metadata(
                "test-cnv-storage-nfs", [], extra_labels=["Nightly"]
            )
            result = await storage.auto_assign_job_metadata(
                "test-cnv-storage-nfs", self.RULES
            )
            assert (
                result is not None
                and result["team"] == "storage"
                and result["labels"] == ["Nightly", "pytest"]
            )

    async def test_explicit_precedence_and_sources(self, setup_test_db: Path) -> None:
        rules = [
            {
                "pattern": "test-*-storage-*",
                "team": "rule-storage",
                "tier": "t2",
                "version": "5.0",
                "labels": ["pytest"],
            }
        ]
        with patch.object(storage, "DB_PATH", setup_test_db):
            req_only = await storage.auto_assign_job_metadata(
                "unmatched-pipeline-job",
                [],
                explicit={"team": "storage-platform", "tier": "2", "version": "5.1"},
            )
            assert req_only is not None and (
                req_only["team"],
                req_only["tier"],
                req_only["version"],
            ) == ("storage-platform", "2", "5.1")
            assert req_only["sources"] == {
                "team": "request",
                "tier": "request",
                "version": "request",
            }

            mixed = await storage.auto_assign_job_metadata(
                "test-cnv-storage-nfs",
                rules,
                extra_labels=["gating"],
                explicit={"team": "storage-platform", "tier": "", "version": None},
            )
            assert mixed is not None and (
                mixed["team"],
                mixed["tier"],
                mixed["version"],
                mixed["labels"],
            ) == ("storage-platform", "t2", "5.0", ["pytest", "gating"])
            assert mixed["sources"] == {
                "team": "request",
                "tier": "rules",
                "version": "rules",
                "labels": "request+rules",
            }

    @pytest.mark.parametrize(
        ("seed_team", "noop_explicit"),
        [
            ("manual-team", {"team": "other", "tier": "9", "version": "9.9"}),
            ("", {"team": "req-team"}),
        ],
    )
    async def test_existing_non_null_including_blank_preserved(
        self, setup_test_db: Path, seed_team: str, noop_explicit: dict[str, str]
    ) -> None:
        rules = [
            {
                "pattern": "test-*-storage-*",
                "team": "rule-team",
                "tier": "rule-tier",
                "version": "5.0",
            }
        ]
        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.set_job_metadata("test-cnv-storage-nfs", team=seed_team)
            res = await storage.auto_assign_job_metadata(
                "test-cnv-storage-nfs",
                rules,
                explicit={"team": "req-team", "tier": "2"},
            )
            assert res is not None and (res["team"], res["tier"], res["version"]) == (
                seed_team,
                "2",
                "5.0",
            )
            assert res["sources"] == {"tier": "request", "version": "rules"}
            assert (
                await storage.auto_assign_job_metadata(
                    "test-cnv-storage-nfs", rules, explicit=noop_explicit
                )
                is None
            )


# --- API, CLI client, CLI commands, Settings ---


def _make_mock_settings(**overrides):
    mock = MagicMock()
    mock.metadata_rules = overrides.get("metadata_rules", [])
    mock.metadata_rules_file = overrides.get("metadata_rules_file", "")
    mock.admin_key = _RULES_ADMIN_KEY
    mock.trust_proxy_headers = False
    mock.secure_cookies = False
    return mock


class TestMetadataRulesAPI:
    async def test_list_and_preview_rules_endpoints(self) -> None:
        mock_settings = _make_mock_settings(
            metadata_rules=[{"pattern": "test-*", "team": "qa", "labels": ["test"]}],
            metadata_rules_file="/data/rules.yaml",
        )
        with patch("rootcoz.main.get_settings", return_value=mock_settings):
            from rootcoz.main import app as fastapi_app

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=fastapi_app),
                base_url="http://test",
                headers=_RULES_AUTH_HEADERS,
            ) as client:
                lst = await client.get("/api/jobs/metadata/rules")
                assert (
                    lst.status_code == 200
                    and lst.json()["rules_file"] == "rules.yaml"
                    and len(lst.json()["rules"]) == 1
                )
                hit = await client.post(
                    "/api/jobs/metadata/rules/preview",
                    json={"job_name": "test-something"},
                )
                assert (
                    hit.status_code == 200
                    and hit.json()["matched"] is True
                    and hit.json()["metadata"]["team"] == "qa"
                )
                miss = await client.post(
                    "/api/jobs/metadata/rules/preview",
                    json={"job_name": "unrelated-job"},
                )
                assert (
                    miss.status_code == 200
                    and miss.json()["matched"] is False
                    and miss.json()["metadata"] is None
                )

    @pytest.mark.parametrize("payload", [{}, {"job_name": 12345}, {"job_name": "   "}])
    async def test_preview_invalid_job_name_returns_422(self, payload: dict) -> None:
        with patch("rootcoz.main.get_settings", return_value=_make_mock_settings()):
            from rootcoz.main import app as fastapi_app

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=fastapi_app),
                base_url="http://test",
                headers=_RULES_AUTH_HEADERS,
            ) as client:
                assert (
                    await client.post("/api/jobs/metadata/rules/preview", json=payload)
                ).status_code == 422


class TestMetadataRulesClientAndCLI:
    def _invoke(self, args: list[str], handler):
        with (
            patch.dict(os.environ, {"ROOTCOZ_SERVER": "http://test-server"}),
            patch("rootcoz.cli.main.get_server_config", return_value=None),
            patch(
                "rootcoz.cli.main._get_client", return_value=make_test_client(handler)
            ),
        ):
            return CliRunner().invoke(cli_app, args)

    def test_client_list_and_preview(self) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.url.path)
            if request.url.path == "/api/jobs/metadata/rules":
                return httpx.Response(
                    200,
                    json={
                        "rules_file": "/data/rules.yaml",
                        "rules": [{"pattern": "test-*", "team": "qa"}],
                    },
                )
            assert json_mod.loads(request.content)["job_name"] == "test-foo"
            return httpx.Response(
                200,
                json={
                    "job_name": "test-foo",
                    "matched": True,
                    "metadata": {"team": "qa"},
                },
            )

        client = make_test_client(handler)
        assert client.list_metadata_rules()["rules_file"] == "/data/rules.yaml"
        assert client.preview_metadata_rules("test-foo")["matched"] is True
        assert seen == ["/api/jobs/metadata/rules", "/api/jobs/metadata/rules/preview"]

    @pytest.mark.parametrize(
        ("args", "response_data", "expected_substrings", "is_json"),
        [
            (
                ["metadata", "rules"],
                {
                    "rules_file": "/data/rules.yaml",
                    "rules": [{"pattern": "test-*", "team": "qa", "labels": ["smoke"]}],
                },
                ["test-*", "qa", "/data/rules.yaml"],
                False,
            ),
            (
                ["metadata", "rules"],
                {"rules_file": None, "rules": []},
                ["No metadata rules configured"],
                False,
            ),
            (
                ["metadata", "rules", "--json"],
                {"rules_file": "/data/rules.yaml", "rules": [{"pattern": "test-*"}]},
                ["/data/rules.yaml"],
                True,
            ),
            (
                ["metadata", "preview", "test-smoke"],
                {
                    "job_name": "test-smoke",
                    "matched": True,
                    "metadata": {
                        "team": "qa",
                        "tier": "t1",
                        "version": None,
                        "labels": ["smoke"],
                    },
                },
                ["qa", "Match for"],
                False,
            ),
            (
                ["metadata", "preview", "unrelated"],
                {"job_name": "unrelated", "matched": False, "metadata": None},
                ["No rules matched"],
                False,
            ),
            (
                ["metadata", "preview", "--json", "test-foo"],
                {"job_name": "test-foo", "matched": True, "metadata": {"team": "qa"}},
                ["test-foo"],
                True,
            ),
        ],
    )
    def test_cli_commands(
        self,
        args: list[str],
        response_data: dict,
        expected_substrings: list[str],
        is_json: bool,
    ) -> None:
        result = self._invoke(
            args, lambda _req: httpx.Response(200, json=response_data)
        )
        assert result.exit_code == 0
        if is_json:
            assert json_mod.loads(result.output) == response_data
        for sub in expected_substrings:
            assert sub in result.output


class TestSettingsMetadataRules:
    @pytest.mark.parametrize("mode", ["empty", "valid", "missing"])
    def test_settings_metadata_rules(self, tmp_path: Path, mode: str) -> None:
        if mode == "valid":
            f = tmp_path / "rules.json"
            f.write_text(
                json_mod.dumps(
                    {"metadata_rules": [{"pattern": "test-*", "team": "qa"}]}
                )
            )
            path_val = str(f)
        else:
            path_val = "" if mode == "empty" else "/nonexistent/rules.json"

        with patch.dict(
            os.environ,
            {
                "JENKINS_URL": "https://jenkins.example.com",
                "JENKINS_USER": "u",
                "JENKINS_PASSWORD": "p",
                "METADATA_RULES_FILE": path_val,
            },
            clear=False,
        ):
            from rootcoz.config import Settings

            rules = Settings().metadata_rules
            assert (
                (len(rules) == 1 and rules[0]["team"] == "qa")
                if mode == "valid"
                else (rules == [])
            )


class TestAnalyzeAndSubmitMetadataAPI:
    """End-to-end API + audit tests for request team/tier/version (#657)."""

    @staticmethod
    def _wait_for_completion(client, job_id: str) -> dict:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            resp = client.get(f"/results/{job_id}")
            assert resp.status_code in (200, 202), resp.text
            data = resp.json()
            if data.get("status") in ("completed", "failed"):
                return data
            time.sleep(0.02)
        raise AssertionError(f"Job {job_id} did not complete in time")

    @classmethod
    def _api_client(cls, db_path: Path, *, metadata_rules_file: str = ""):
        from fastapi.testclient import TestClient

        from rootcoz import main as rootcoz_main
        from rootcoz.config import Settings

        @contextmanager
        def _ctx():
            with patch.object(storage, "DB_PATH", db_path):
                asyncio.run(storage.init_db())
            settings = Settings(
                admin_key=_RULES_ADMIN_KEY,
                metadata_rules_file=metadata_rules_file,
                secure_cookies=False,
            )
            rootcoz_main.app.dependency_overrides[rootcoz_main.get_settings] = lambda: (
                settings
            )
            try:
                with (
                    patch.object(storage, "DB_PATH", db_path),
                    patch.object(rootcoz_main, "get_settings", return_value=settings),
                    TestClient(rootcoz_main.app, headers=_RULES_AUTH_HEADERS) as client,
                ):
                    yield client
            finally:
                rootcoz_main.app.dependency_overrides.pop(
                    rootcoz_main.get_settings, None
                )

        return _ctx()

    def test_submit_request_only_populates_dashboard_filters_and_audits(
        self, temp_db_path: Path
    ) -> None:
        with self._api_client(temp_db_path) as client:
            xml = '<testsuite name="ci-unmatched-storage-job"><testcase name="test_one"><failure>boom</failure></testcase></testsuite>'
            r1 = client.post(
                "/submit",
                json={
                    "type": "file",
                    "job_name": "ci-unmatched-storage-job",
                    "raw_xml": xml,
                    "team": "storage-platform",
                    "tier": "2",
                    "version": "5.1",
                    "labels": ["gating"],
                },
            )
            assert r1.status_code == 202
            job_id = r1.json()["job_id"]
            assert self._wait_for_completion(client, job_id)["status"] == "completed"

            filtered = client.get(
                "/api/dashboard/filtered",
                params={"team": "storage-platform", "tier": "2", "version": "5.1"},
            )
            assert filtered.status_code == 200 and any(
                j["job_id"] == job_id for j in filtered.json()["jobs"]
            )

            audit = asyncio.run(storage.list_audit_events(action="job.metadata_set"))[
                "events"
            ]
            assert len(audit) == 1
            ev = audit[0]
            assert (
                ev["outcome"],
                ev["actor"],
                ev["actor_role"],
                ev["is_admin"],
                ev["target_type"],
                ev["target_id"],
            ) == ("success", "admin", "admin", True, "job", "ci-unmatched-storage-job")
            assert (
                ev["details"]["trigger"],
                ev["details"]["job_id"],
                ev["details"]["sources"],
            ) == (
                "ingest",
                job_id,
                {
                    "team": "request",
                    "tier": "request",
                    "version": "request",
                    "labels": "request",
                },
            )

            # Second submit for the same job_name stores its OWN per-analysis
            # metadata without overwriting run 1 or mutating shared job_metadata (#801).
            r2 = client.post(
                "/submit",
                json={
                    "type": "file",
                    "job_name": "ci-unmatched-storage-job",
                    "raw_xml": xml,
                    "team": "other-team",
                    "tier": "9",
                    "version": "9.9",
                    "labels": ["repo-ga"],
                },
            )
            assert r2.status_code == 202
            job_id_2 = r2.json()["job_id"]
            assert self._wait_for_completion(client, job_id_2)["status"] == "completed"

            # Shared job_metadata was never mutated by ingest.
            assert (
                asyncio.run(storage.get_job_metadata("ci-unmatched-storage-job"))
                is None
            )
            rm1 = asyncio.run(storage.get_result_metadata(job_id))
            rm2 = asyncio.run(storage.get_result_metadata(job_id_2))
            assert rm1 is not None and (
                rm1["team"],
                rm1["tier"],
                rm1["version"],
                rm1["labels"],
            ) == ("storage-platform", "2", "5.1", ["gating"])
            assert rm2 is not None and (
                rm2["team"],
                rm2["tier"],
                rm2["version"],
                rm2["labels"],
            ) == ("other-team", "9", "9.9", ["repo-ga"])

            # Dashboard filters match each run independently with zero label accumulation.
            v51 = client.get(
                "/api/dashboard/filtered", params={"version": "5.1"}
            ).json()
            v99 = client.get(
                "/api/dashboard/filtered", params={"version": "9.9"}
            ).json()
            assert [j["job_id"] for j in v51["jobs"]] == [job_id]
            assert [j["job_id"] for j in v99["jobs"]] == [job_id_2]
            assert (
                len(
                    asyncio.run(storage.list_audit_events(action="job.metadata_set"))[
                        "events"
                    ]
                )
                == 2
            )

    def test_submit_rules_only_regression_and_mixed_precedence_audit(
        self, temp_db_path: Path, tmp_path: Path
    ) -> None:
        rules_file = tmp_path / "metadata-rules.yaml"
        rules_file.write_text(
            "metadata_rules:\n  - pattern: 'test-cnv-*'\n    team: rule-team\n    tier: t1\n    version: '5.0'\n    labels: [pytest]\n",
            encoding="utf-8",
        )
        with self._api_client(
            temp_db_path, metadata_rules_file=str(rules_file)
        ) as client:
            r1 = client.post(
                "/submit",
                json={
                    "type": "raw",
                    "name": "test-cnv-rules-only",
                    "failures": [{"test_name": "t1", "error_message": "e"}],
                },
            )
            r2 = client.post(
                "/submit",
                json={
                    "type": "raw",
                    "name": "test-cnv-mixed",
                    "team": "override-team",
                    "tier": "   ",
                    "failures": [{"test_name": "t2", "error_message": "e"}],
                },
            )
            assert r1.status_code == r2.status_code == 202
            jid1, jid2 = r1.json()["job_id"], r2.json()["job_id"]
            self._wait_for_completion(client, jid1)
            self._wait_for_completion(client, jid2)

            m1 = asyncio.run(
                storage.get_effective_result_metadata(jid1, "test-cnv-rules-only")
            )
            m2 = asyncio.run(
                storage.get_effective_result_metadata(jid2, "test-cnv-mixed")
            )
            assert m1 is not None and (m1["team"], m1["tier"], m1["version"]) == (
                "rule-team",
                "t1",
                "5.0",
            )
            assert m2 is not None and (m2["team"], m2["tier"], m2["version"]) == (
                "override-team",
                "t1",
                "5.0",
            )
            # Ingest does not populate shared job_metadata
            assert asyncio.run(storage.get_job_metadata("test-cnv-rules-only")) is None
            assert asyncio.run(storage.get_job_metadata("test-cnv-mixed")) is None

            by_job = {
                e["target_id"]: e
                for e in asyncio.run(
                    storage.list_audit_events(action="job.metadata_set")
                )["events"]
            }
            assert by_job["test-cnv-rules-only"]["details"]["sources"] == {
                "team": "rules",
                "tier": "rules",
                "version": "rules",
                "labels": "rules",
            }
            assert by_job["test-cnv-mixed"]["details"]["sources"] == {
                "team": "request",
                "tier": "rules",
                "version": "rules",
                "labels": "rules",
            }

    @pytest.mark.parametrize("endpoint", ["/submit", "/analyze"])
    @pytest.mark.parametrize(
        "bad_payload",
        [
            {"team": "a" * 65},
            {"tier": "b" * 33},
            {"version": "c" * 65},
            {"team": "bad\x00team"},
            {"tier": "2\ninjected"},
        ],
    )
    def test_invalid_metadata_returns_422_at_boundary(
        self, temp_db_path: Path, endpoint: str, bad_payload: dict[str, str]
    ) -> None:
        with self._api_client(temp_db_path) as client:
            resp = client.post(
                endpoint,
                json={
                    "type": "raw",
                    "failures": [{"test_name": "t1", "error_message": "e"}],
                    **bad_payload,
                },
            )
            assert resp.status_code == 422, resp.text

    async def test_auto_assign_metadata_failure_is_audited_and_best_effort(
        self, setup_test_db: Path
    ) -> None:
        from rootcoz import main as rootcoz_main

        with (
            patch.object(storage, "DB_PATH", setup_test_db),
            patch.object(
                storage,
                "assign_result_metadata",
                AsyncMock(side_effect=RuntimeError("db locked")),
            ),
        ):
            await rootcoz_main._auto_assign_metadata(
                "failing-job",
                [],
                explicit={"team": "storage"},
                actor="alice",
                job_id="job-123",
            )
            events = (await storage.list_audit_events(action="job.metadata_set"))[
                "events"
            ]
            assert len(events) == 1 and (
                events[0]["outcome"],
                events[0]["actor"],
                events[0]["target_id"],
            ) == ("failure", "alice", "failing-job")
            assert events[0]["details"] == {
                "trigger": "ingest",
                "reason": "internal_error",
                "job_id": "job-123",
            }

    async def test_auto_assign_metadata_resolves_actor_role_and_admin(
        self, setup_test_db: Path
    ) -> None:
        from rootcoz import main as rootcoz_main

        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.create_user("op_user", role="operator")
            await storage.create_user("del_admin", role="admin")
            for jid, job, actor in (
                ("j1", "job-op", "op_user"),
                ("j2", "job-ad", "del_admin"),
                ("j3", "job-sys", ""),
            ):
                await storage.save_result(jid, "", "completed", {"job_name": job})
                await rootcoz_main._auto_assign_metadata(
                    job, [], explicit={"team": "t"}, actor=actor, job_id=jid
                )
            by_target = {
                e["target_id"]: e
                for e in (await storage.list_audit_events(action="job.metadata_set"))[
                    "events"
                ]
            }
            assert (
                by_target["job-op"]["actor"],
                by_target["job-op"]["actor_role"],
                by_target["job-op"]["is_admin"],
            ) == ("op_user", "operator", False)
            assert (
                by_target["job-ad"]["actor"],
                by_target["job-ad"]["actor_role"],
                by_target["job-ad"]["is_admin"],
            ) == ("del_admin", "admin", True)
            assert (
                by_target["job-sys"]["actor"],
                by_target["job-sys"]["actor_role"],
                by_target["job-sys"]["is_admin"],
            ) == ("system", "system", False)

    def test_reconstruct_from_params_round_trips_metadata_scalars(self) -> None:
        from rootcoz import main as rootcoz_main

        body, _ = rootcoz_main._reconstruct_from_params(
            {
                "job_name": "my-job",
                "build_number": 7,
                "request_params": {
                    "analysis_type": "jenkins",
                    "job_name": "my-job",
                    "build_number": 7,
                    "team": "storage-platform",
                    "tier": "2",
                    "version": "5.1",
                    "labels": ["gating"],
                },
            }
        )
        assert (body.team, body.tier, body.version, body.labels) == (
            "storage-platform",
            "2",
            "5.1",
            ["gating"],
        )
        assert "labels" in body.model_fields_set

        # Omitted labels stays absent from model_fields_set; explicit [] stays set.
        omitted, _ = rootcoz_main._reconstruct_from_params(
            {
                "job_name": "my-job",
                "build_number": 7,
                "request_params": {
                    "analysis_type": "jenkins",
                    "job_name": "my-job",
                    "build_number": 7,
                },
            }
        )
        assert omitted.labels == [] and "labels" not in omitted.model_fields_set

        cleared, _ = rootcoz_main._reconstruct_from_params(
            {
                "job_name": "my-job",
                "build_number": 7,
                "request_params": {
                    "analysis_type": "jenkins",
                    "job_name": "my-job",
                    "build_number": 7,
                    "labels": [],
                },
            }
        )
        assert cleared.labels == [] and "labels" in cleared.model_fields_set

    def test_reanalyze_and_submit_to_analyze_preserve_and_override_metadata(
        self, temp_db_path: Path
    ) -> None:
        """Per-analysis metadata survives submit -> in-place analyze and re-analyze (#801)."""
        with self._api_client(temp_db_path) as client:
            xml = (
                '<testsuite name="mta-ops-cli-tests">'
                '<testcase name="test_pass"/>'
                "</testsuite>"
            )
            r_sub = client.post(
                "/submit",
                json={
                    "type": "file",
                    "job_name": "mta-ops-cli-tests",
                    "build_number": 113,
                    "raw_xml": xml,
                    "team": "mta",
                    "tier": "t1",
                    "version": "8.2.4",
                    "labels": ["mta-8.2.4", "repo-stage"],
                },
            )
            assert r_sub.status_code == 202
            sub_id = r_sub.json()["job_id"]
            assert self._wait_for_completion(client, sub_id)["status"] == "completed"

            # In-place analyze preserves per-analysis metadata.
            r_in_place = client.post(
                f"/results/{sub_id}/analyze",
                json={"ai_provider": "gemini", "ai_model": "gemini-2.5-flash"},
            )
            assert r_in_place.status_code == 202
            in_place_res = self._wait_for_completion(client, sub_id)
            assert in_place_res["status"] == "completed"
            assert in_place_res["metadata"] == {
                "job_name": "mta-ops-cli-tests",
                "team": "mta",
                "tier": "t1",
                "version": "8.2.4",
                "labels": ["mta-8.2.4", "repo-stage"],
            }

            # Re-analyze with no metadata overrides carries metadata forward to new job_id.
            r_re1 = client.post(
                f"/re-analyze/{sub_id}",
                json={"ai_provider": "gemini", "ai_model": "gemini-2.5-flash"},
            )
            assert r_re1.status_code == 202
            re1_id = r_re1.json()["job_id"]
            re1_res = self._wait_for_completion(client, re1_id)
            assert re1_res["metadata"] == {
                "job_name": "mta-ops-cli-tests",
                "team": "mta",
                "tier": "t1",
                "version": "8.2.4",
                "labels": ["mta-8.2.4", "repo-stage"],
            }

            # Re-analyze overriding version and clearing labels=[] isolates new run
            # without mutating original run or job_metadata.
            r_re2 = client.post(
                f"/re-analyze/{sub_id}",
                json={
                    "ai_provider": "gemini",
                    "ai_model": "gemini-2.5-flash",
                    "version": "8.3.4",
                    "labels": [],
                },
            )
            assert r_re2.status_code == 202
            re2_id = r_re2.json()["job_id"]
            re2_res = self._wait_for_completion(client, re2_id)
            assert re2_res["metadata"] == {
                "job_name": "mta-ops-cli-tests",
                "team": "mta",
                "tier": "t1",
                "version": "8.3.4",
                "labels": [],
            }
            # Original job still untouched!
            assert (
                client.get(f"/results/{sub_id}").json()["metadata"]["version"]
                == "8.2.4"
            )
            assert client.get(f"/results/{sub_id}").json()["metadata"]["labels"] == [
                "mta-8.2.4",
                "repo-stage",
            ]

    def test_inplace_clear_deleted_guard_unnamed_enqueue_and_rule_snapshot_stability(
        self, temp_db_path: Path, tmp_path: Path
    ) -> None:
        """Covers clear-on-inplace, deleted-run guard, unnamed enqueue, and rule replay stability (#801)."""
        rules_file = tmp_path / "metadata-rules.yaml"
        rules_file.write_text(
            "metadata_rules:\n"
            "  - pattern: 'mta-*'\n"
            "    team: rule-v1\n"
            "    version: '8.2.4'\n"
            "    labels: [rule-lbl-v1]\n",
            encoding="utf-8",
        )
        with self._api_client(
            temp_db_path, metadata_rules_file=str(rules_file)
        ) as client:
            # 1. Seed stale startup-backfilled job_metadata; current rules must still win at ingest.
            asyncio.run(
                storage.set_job_metadata(
                    "mta-cli",
                    team="old-shared",
                    tier="t1",
                    version="8.0.0",
                    labels=["old-shared-lbl"],
                )
            )
            xml = '<testsuite name="mta-cli"><testcase name="test_ok"/></testsuite>'
            r_rules = client.post(
                "/submit",
                json={"type": "file", "job_name": "mta-cli", "raw_xml": xml},
            )
            assert r_rules.status_code == 202
            rules_id = r_rules.json()["job_id"]
            assert self._wait_for_completion(client, rules_id)["status"] == "completed"
            meta_rules = client.get(f"/results/{rules_id}").json()["metadata"]
            assert (
                meta_rules["team"],
                meta_rules["tier"],
                meta_rules["version"],
                meta_rules["labels"],
            ) == ("rule-v1", "t1", "8.2.4", ["rule-lbl-v1"])

            # 2. Mutate metadata-rules.yaml; re-analyze must preserve original rule snapshot
            #    verbatim and not audit untouched rule fields as "request".
            rules_file.write_text(
                "metadata_rules:\n"
                "  - pattern: 'mta-*'\n"
                "    team: rule-v2\n"
                "    version: '9.0.0'\n"
                "    labels: [rule-lbl-v2]\n",
                encoding="utf-8",
            )
            from rootcoz import main as rootcoz_main

            settings = rootcoz_main.get_settings()
            if hasattr(settings, "_metadata_rules_cache"):
                delattr(settings, "_metadata_rules_cache")

            audit_before = len(
                asyncio.run(storage.list_audit_events(action="job.metadata_set"))[
                    "events"
                ]
            )
            r_re = client.post(
                f"/re-analyze/{rules_id}",
                json={"ai_provider": "gemini", "ai_model": "gemini-2.5-flash"},
            )
            assert r_re.status_code == 202
            re_id = r_re.json()["job_id"]
            assert self._wait_for_completion(client, re_id)["status"] == "completed"
            re_meta = client.get(f"/results/{re_id}").json()["metadata"]
            assert (
                re_meta["team"],
                re_meta["version"],
                re_meta["labels"],
            ) == ("rule-v1", "8.2.4", ["rule-lbl-v1"])
            assert (
                len(
                    asyncio.run(storage.list_audit_events(action="job.metadata_set"))[
                        "events"
                    ]
                )
                == audit_before
            )

            # 3. Submit with only version, then clear via in-place analyze (version="") -> restores fallback.
            asyncio.run(
                storage.set_job_metadata(
                    "unmatched-clear", team="fallback-team", version="1.0"
                )
            )
            r_clr = client.post(
                "/submit",
                json={
                    "type": "raw",
                    "name": "unmatched-clear",
                    "version": "2.0",
                    "failures": [{"test_name": "t1", "error_message": "e"}],
                },
            )
            assert r_clr.status_code == 202
            clr_id = r_clr.json()["job_id"]
            assert self._wait_for_completion(client, clr_id)["status"] == "completed"
            assert (
                client.get(f"/results/{clr_id}").json()["metadata"]["version"] == "2.0"
            )

            r_clr_run = client.post(
                f"/results/{clr_id}/analyze",
                json={
                    "ai_provider": "gemini",
                    "ai_model": "gemini-2.5-flash",
                    "version": "",
                },
            )
            assert r_clr_run.status_code == 202
            self._wait_for_completion(client, clr_id)
            clr_rm = asyncio.run(storage.get_result_metadata(clr_id))
            assert clr_rm is not None and (
                clr_rm["team"],
                clr_rm["tier"],
                clr_rm["version"],
                clr_rm["labels"],
            ) == (None, None, None, None)
            assert (
                client.get(f"/results/{clr_id}").json()["metadata"]["version"] == "1.0"
            )

            # 3b. Clearing a rule-supplied version on in-place analyze must STAY cleared
            #     on a subsequent re-analyze (never re-applying metadata-rules.yaml).
            rules_file.write_text(
                "metadata_rules:\n  - pattern: 'rule-ver-*'\n    version: '9.1.0'\n",
                encoding="utf-8",
            )
            if hasattr(settings, "_metadata_rules_cache"):
                delattr(settings, "_metadata_rules_cache")

            r_rv = client.post(
                "/submit",
                json={
                    "type": "raw",
                    "name": "rule-ver-clear",
                    "failures": [{"test_name": "t1", "error_message": "e"}],
                },
            )
            assert r_rv.status_code == 202
            rv_id = r_rv.json()["job_id"]
            assert self._wait_for_completion(client, rv_id)["status"] == "completed"
            assert (
                client.get(f"/results/{rv_id}").json()["metadata"]["version"] == "9.1.0"
            )

            r_rv_clr = client.post(
                f"/results/{rv_id}/analyze",
                json={
                    "ai_provider": "gemini",
                    "ai_model": "gemini-2.5-flash",
                    "version": None,
                },
            )
            assert r_rv_clr.status_code == 202
            self._wait_for_completion(client, rv_id)
            assert client.get(f"/results/{rv_id}").json()["metadata"] is None

            r_rv_rerun = client.post(
                f"/re-analyze/{rv_id}",
                json={"ai_provider": "gemini", "ai_model": "gemini-2.5-flash"},
            )
            assert r_rv_rerun.status_code == 202
            rv_rerun_id = r_rv_rerun.json()["job_id"]
            self._wait_for_completion(client, rv_rerun_id)
            assert client.get(f"/results/{rv_rerun_id}").json()["metadata"] is None
            dash_v91 = client.get(
                "/api/dashboard/filtered", params={"version": "9.1.0"}
            ).json()
            assert rv_rerun_id not in {j["job_id"] for j in dash_v91["jobs"]}

            # 4. Deleted run guard: assign_result_metadata on a deleted job_id is a no-op.
            assert client.delete(f"/results/{rules_id}").status_code == 200
            assert (
                asyncio.run(
                    storage.assign_result_metadata(
                        rules_id,
                        "mta-cli",
                        [],
                        explicit={"version": "ghost-version"},
                        extra_labels=["ghost-label"],
                    )
                )
                is None
            )
            opts = client.get("/api/filters/metadata-options").json()
            assert "ghost-version" not in opts["versions"]
            assert "ghost-label" not in opts["labels"]

            # 5. Unnamed raw upload persists explicit metadata at enqueue even if background fails.
            with patch(
                "rootcoz.main._process_ci_source_analysis", new_callable=AsyncMock
            ):
                r_unnamed = client.post(
                    "/submit",
                    json={
                        "type": "raw",
                        "team": "unnamed-team",
                        "version": "7.7.7",
                        "labels": ["unnamed-lbl"],
                        "failures": [{"test_name": "t1", "error_message": "e"}],
                    },
                )
            assert r_unnamed.status_code == 202
            unnamed_id = r_unnamed.json()["job_id"]
            unnamed_meta = client.get(f"/results/{unnamed_id}").json()["metadata"]
            assert unnamed_meta is not None and (
                unnamed_meta["team"],
                unnamed_meta["version"],
                unnamed_meta["labels"],
            ) == ("unnamed-team", "7.7.7", ["unnamed-lbl"])
