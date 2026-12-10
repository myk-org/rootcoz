"""Tests for job metadata storage, API endpoints, and CLI commands."""

import asyncio
import json as json_mod
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import aiosqlite
import httpx
import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from rootcoz import storage
from rootcoz.cli.config import ServerConfig
from rootcoz.cli.main import app as cli_app
from tests.conftest import CLI_TEST_BASE_URL, make_test_client

_ADMIN_KEY = "test-admin-key-16chars"  # pragma: allowlist secret


@pytest.fixture
async def setup_test_db(temp_db_path: Path):
    """Set up a test database with the path patched."""
    with patch.object(storage, "DB_PATH", temp_db_path):
        await storage.init_db()
        yield temp_db_path


@pytest.fixture
def mock_settings(temp_db_path: Path):
    env = {
        "JENKINS_URL": "https://jenkins.example.com",
        "JENKINS_USER": "testuser",
        "JENKINS_PASSWORD": "testpassword",  # pragma: allowlist secret
        "GEMINI_API_KEY": "test-key",  # pragma: allowlist secret
        "ADMIN_KEY": _ADMIN_KEY,
        "ROOTCOZ_ENCRYPTION_KEY": "test-encryption-key-for-hmac",  # pragma: allowlist secret
        "DB_PATH": str(temp_db_path),
        "REQUIRE_APPROVAL": "false",
    }
    with patch.dict(os.environ, env, clear=True):
        from rootcoz.config import clear_settings_cache

        clear_settings_cache()
        try:
            yield
        finally:
            clear_settings_cache()


@pytest.fixture
def api_client(mock_settings, temp_db_path: Path):
    with patch.object(storage, "DB_PATH", temp_db_path):
        from rootcoz.main import app

        with TestClient(
            app, headers={"Authorization": f"Bearer {_ADMIN_KEY}"}
        ) as client:
            yield client


@pytest.fixture
def noauth_client(mock_settings, temp_db_path: Path):
    """Test client with NO admin credentials."""
    with patch.object(storage, "DB_PATH", temp_db_path):
        from rootcoz.main import app

        with TestClient(app) as client:
            yield client


# --- Storage tests ---


class TestJobMetadataStorage:
    """Tests for job_metadata CRUD and filtering in storage.py."""

    async def test_crud_defaults_and_empty_labels(self, setup_test_db: Path) -> None:
        with patch.object(storage, "DB_PATH", setup_test_db):
            assert await storage.get_job_metadata("nonexistent") is None
            assert await storage.delete_job_metadata("nonexistent") is False

            created = await storage.set_job_metadata(
                "my-job",
                team="platform",
                tier="critical",
                version="v1.0",
                labels=["nightly", "smoke"],
            )
            assert created["job_name"] == "my-job"
            assert created["team"] == "platform"
            assert created["labels"] == ["nightly", "smoke"]

            await storage.set_job_metadata("my-job", team="beta", tier="low")
            updated = await storage.get_job_metadata("my-job")
            assert updated is not None
            assert (updated["team"], updated["tier"]) == ("beta", "low")

            assert await storage.delete_job_metadata("my-job") is True
            assert await storage.get_job_metadata("my-job") is None

            # Sparse / None fields and explicit empty labels
            await storage.set_job_metadata("sparse-job", team="alpha")
            sparse = await storage.get_job_metadata("sparse-job")
            assert sparse is not None
            assert (
                sparse["team"],
                sparse["tier"],
                sparse["version"],
                sparse["labels"],
            ) == (
                "alpha",
                None,
                None,
                [],
            )

            await storage.set_job_metadata("empty-lbl-job", labels=[])
            empty_lbl = await storage.get_job_metadata("empty-lbl-job")
            assert empty_lbl is not None and empty_lbl["labels"] == []

    @pytest.mark.parametrize(
        ("filters", "expected_names"),
        [
            ({}, {"job-a", "job-b", "job-c"}),
            ({"team": "alpha"}, {"job-a", "job-b"}),
            ({"tier": "critical"}, {"job-a", "job-c"}),
            ({"version": "v1.0"}, {"job-a"}),
            ({"labels": ["nightly"]}, {"job-a", "job-b"}),
            ({"labels": ["nightly", "smoke"]}, {"job-a"}),
            ({"team": "alpha", "tier": "critical"}, {"job-a"}),
        ],
    )
    async def test_list_filter_combinations(
        self, setup_test_db: Path, filters: dict, expected_names: set[str]
    ) -> None:
        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.set_job_metadata(
                "job-a",
                team="alpha",
                tier="critical",
                version="v1.0",
                labels=["nightly", "smoke"],
            )
            await storage.set_job_metadata(
                "job-b", team="alpha", tier="low", version="v2.0", labels=["nightly"]
            )
            await storage.set_job_metadata(
                "job-c", team="beta", tier="critical", labels=["regression"]
            )

            filtered = await storage.list_jobs_with_metadata(**filters)
            assert {j["job_name"] for j in filtered} == expected_names

    async def test_bulk_set_metadata(self, setup_test_db: Path) -> None:
        with patch.object(storage, "DB_PATH", setup_test_db):
            res = await storage.bulk_set_metadata(
                [
                    {"job_name": "job-a", "team": "alpha", "labels": ["smoke"]},
                    {"job_name": "job-b", "team": "beta", "tier": "critical"},
                ]
            )
            assert res["updated"] == 2
            a = await storage.get_job_metadata("job-a")
            b = await storage.get_job_metadata("job-b")
            assert a is not None and (a["team"], a["labels"]) == ("alpha", ["smoke"])
            assert b is not None and (b["team"], b["tier"]) == ("beta", "critical")


# --- API endpoint tests ---


class TestJobMetadataAPI:
    """Tests for job metadata API endpoints."""

    def test_crud_partial_update_and_folder_job_name(self, api_client) -> None:
        assert api_client.get("/api/jobs/nonexistent/metadata").status_code == 404
        assert api_client.delete("/api/jobs/nonexistent/metadata").status_code == 404

        resp = api_client.put(
            "/api/jobs/my-job/metadata",
            json={"team": "platform", "tier": "critical", "labels": ["nightly"]},
        )
        assert resp.status_code == 200
        assert resp.json()["team"] == "platform"

        # Partial update preserves omitted tier and labels
        assert (
            api_client.put(
                "/api/jobs/my-job/metadata", json={"team": "beta"}
            ).status_code
            == 200
        )
        fetched = api_client.get("/api/jobs/my-job/metadata")
        assert fetched.status_code == 200
        assert (
            fetched.json()["team"],
            fetched.json()["tier"],
            fetched.json()["labels"],
        ) == ("beta", "critical", ["nightly"])

        deleted = api_client.delete("/api/jobs/my-job/metadata")
        assert deleted.status_code == 200 and deleted.json()["status"] == "deleted"
        assert api_client.get("/api/jobs/my-job/metadata").status_code == 404

        # Folder-style job name containing '/'
        folder = api_client.put(
            "/api/jobs/folder/subfolder/my-job/metadata", json={"team": "platform"}
        )
        assert folder.status_code == 200
        assert folder.json()["job_name"] == "folder/subfolder/my-job"
        assert (
            api_client.get("/api/jobs/folder/subfolder/my-job/metadata").json()["team"]
            == "platform"
        )

    def test_list_filters_and_bulk_import(self, api_client) -> None:
        bulk = api_client.put(
            "/api/jobs/metadata/bulk",
            json={
                "items": [
                    {
                        "job_name": "job-a",
                        "team": "alpha",
                        "labels": ["nightly", "smoke"],
                    },
                    {"job_name": "job-b", "team": "beta", "labels": ["nightly"]},
                ]
            },
        )
        assert bulk.status_code == 200 and bulk.json()["updated"] == 2

        assert len(api_client.get("/api/jobs/metadata").json()) == 2
        by_team = api_client.get("/api/jobs/metadata", params={"team": "alpha"}).json()
        assert [j["job_name"] for j in by_team] == ["job-a"]
        by_lbl = api_client.get(
            "/api/jobs/metadata", params={"label": ["nightly", "smoke"]}
        ).json()
        assert [j["job_name"] for j in by_lbl] == ["job-a"]

    def test_dashboard_filtered_by_metadata(
        self, api_client, temp_db_path: Path
    ) -> None:
        empty = api_client.get("/api/dashboard/filtered")
        assert empty.status_code == 200 and {"jobs", "total"} <= set(empty.json())

        async def _seed() -> None:
            with patch.object(storage, "DB_PATH", temp_db_path):
                for jid, name, build in [
                    ("id-alpha", "alpha-job", 1),
                    ("id-beta", "beta-job", 2),
                ]:
                    await storage.save_result(
                        jid,
                        f"https://jenkins.example.com/job/{name}/{build}",
                        "completed",
                        {"job_name": name, "build_number": build, "failures": []},
                    )

        asyncio.run(_seed())
        api_client.put("/api/jobs/alpha-job/metadata", json={"team": "alpha"})
        api_client.put("/api/jobs/beta-job/metadata", json={"team": "beta"})

        resp = api_client.get("/api/dashboard/filtered", params={"team": "alpha"})
        assert resp.status_code == 200
        jobs = resp.json()["jobs"]
        assert len(jobs) == 1
        assert jobs[0]["job_name"] == "alpha-job"
        assert jobs[0]["metadata"]["team"] == "alpha"

    def test_get_result_includes_metadata_and_tags(
        self, api_client, temp_db_path: Path
    ) -> None:
        """GET /results/{job_id} returns job metadata and per-job tags, including sparse fields."""

        async def _seed() -> None:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.save_result(
                    "res-with-meta",
                    "https://jenkins.example.com/job/mtv-gate/123",
                    "completed",
                    {
                        "job_name": "mtv-gate",
                        "build_number": 123,
                        "failures": [],
                        "tags": ["re-analyze", "alice"],
                    },
                )
                await storage.save_result(
                    "res-without-meta",
                    "https://jenkins.example.com/job/plain-job/1",
                    "completed",
                    {"job_name": "plain-job", "build_number": 1, "failures": []},
                )

        asyncio.run(_seed())
        expected_meta = {
            "job_name": "mtv-gate",
            "team": "mtv",
            "tier": "critical",
            "version": "2.12",
            "labels": ["gating", "vsphere8"],
        }
        api_client.put(
            "/api/jobs/mtv-gate/metadata",
            json={k: v for k, v in expected_meta.items() if k != "job_name"},
        )

        body = api_client.get("/results/res-with-meta").json()
        assert body["metadata"] == expected_meta
        assert body["result"]["tags"] == ["re-analyze", "alice"]
        assert api_client.get("/results/res-without-meta").json()["metadata"] is None

        fields_resp = api_client.get("/api/results/fields")
        assert fields_resp.status_code == 200
        assert {"metadata", "result.tags"} <= set(fields_resp.json()["fields"])

        sparse = api_client.get(
            "/results/res-with-meta", params={"fields": "metadata,result.tags"}
        )
        assert sparse.status_code == 200
        assert sparse.json() == {
            "metadata": expected_meta,
            "result": {"tags": ["re-analyze", "alice"]},
        }
        sparse_plain = api_client.get(
            "/results/res-without-meta", params={"fields": "metadata,result.tags"}
        )
        assert sparse_plain.status_code == 200
        assert sparse_plain.json() == {"metadata": None}


# --- Dashboard submitted_by filter tests ---


def _seed_dashboard_results(
    db_path: Path, rows: list[tuple[str, str]], *, status: str = "completed"
) -> None:
    async def _seed() -> None:
        with patch.object(storage, "DB_PATH", db_path):
            for job_id, submitted_by in rows:
                await storage.save_result(
                    job_id,
                    f"https://jenkins.example.com/job/{job_id}/1",
                    status,
                    {
                        "job_name": job_id,
                        "build_number": 1,
                        "failures": [],
                        "request_params": {"submitted_by": submitted_by},
                    },
                )

    asyncio.run(_seed())


def _insert_raw_result(db_path: Path, job_id: str, result_json: str) -> None:
    async def _insert() -> None:
        async with aiosqlite.connect(db_path) as db:
            await db.execute(
                "INSERT INTO results (job_id, build_url, status, result_json) "
                "VALUES (?, '', 'completed', ?)",
                (job_id, result_json),
            )
            await db.commit()

    asyncio.run(_insert())


class TestDashboardSubmitterFilter:
    """submitted_by filtering on GET /api/dashboard/filtered (#390)."""

    @pytest.mark.parametrize(
        ("params", "expected_jobs", "expected_total"),
        [
            ({"submitted_by": "yuva"}, {"job-yuval", "job-yuvalb", "job-failed"}, 3),
            ({"submitted_by": ["dana", "avi"]}, {"job-dana", "job-avi"}, 2),
            (
                {"submitted_by": "yuval", "status": "completed"},
                {"job-yuval", "job-yuvalb"},
                2,
            ),
            ({"submitted_by": "yuva", "limit": 1}, None, 3),
        ],
    )
    def test_filter_partial_or_and_pagination(
        self,
        api_client,
        temp_db_path: Path,
        params: dict,
        expected_jobs: set[str] | None,
        expected_total: int,
    ) -> None:
        _seed_dashboard_results(
            temp_db_path,
            [
                ("job-yuval", "yuval"),
                ("job-yuvalb", "yuvalb"),
                ("job-dana", "dana"),
                ("job-avi", "avi"),
            ],
        )
        _seed_dashboard_results(
            temp_db_path, [("job-failed", "yuval")], status="failed"
        )
        resp = api_client.get("/api/dashboard/filtered", params=params)
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == expected_total
        if expected_jobs is not None:
            assert {j["job_name"] for j in data["jobs"]} == expected_jobs
        else:
            assert len(data["jobs"]) == 1

    @pytest.mark.parametrize(
        "params",
        [
            None,
            {"submitted_by": ""},
            {"submitted_by": ["", ""]},
            {"submitted_by": ["  "]},
        ],
    )
    def test_empty_and_blank_values_mean_unfiltered(
        self, api_client, temp_db_path: Path, params
    ) -> None:
        _seed_dashboard_results(
            temp_db_path, [("job-yuval", "yuval"), ("job-dana", "dana")]
        )
        resp = api_client.get("/api/dashboard/filtered", params=params)
        assert resp.status_code == 200
        data = resp.json()
        assert {j["job_name"] for j in data["jobs"]} == {"job-yuval", "job-dana"}
        assert data["total"] == 2

    @pytest.mark.parametrize(
        ("submitted_by", "decoy"),
        [
            ("100%done", "100Xdone"),
            ("o'brien", "oXbrien"),
            ("dom\\user", "domuser"),
            ("trail\\", "trailX"),
            ("a_b", "aXb"),
        ],
    )
    def test_like_metacharacters_match_literally(
        self, api_client, temp_db_path: Path, submitted_by: str, decoy: str
    ) -> None:
        """%, _, ' and backslashes match literally instead of acting as wildcards."""
        _seed_dashboard_results(
            temp_db_path, [("job-target", submitted_by), ("job-decoy", decoy)]
        )
        resp = api_client.get(
            "/api/dashboard/filtered", params={"submitted_by": submitted_by}
        )
        assert resp.status_code == 200
        assert {j["job_name"] for j in resp.json()["jobs"]} == {"job-target"}

    def test_non_ascii_and_malformed_json_resilience(
        self, api_client, temp_db_path: Path
    ) -> None:
        _seed_dashboard_results(
            temp_db_path, [("job-anne", "Änne"), ("job-yuval", "yuval")]
        )
        _insert_raw_result(temp_db_path, "job-broken", "{not json")

        options = api_client.get("/api/dashboard/submitters")
        assert options.status_code == 200
        assert set(options.json()["submitters"]) == {"Änne", "yuval"}

        resp = api_client.get(
            "/api/dashboard/filtered", params={"submitted_by": "Änne"}
        )
        assert resp.status_code == 200
        assert {j["job_name"] for j in resp.json()["jobs"]} == {"job-anne"}

    async def test_submitter_helpers_dedup_sorting_and_older_rows(
        self, setup_test_db: Path
    ) -> None:
        with patch.object(storage, "DB_PATH", setup_test_db):
            for job_id, submitted_by in [
                ("job-old", "retired"),
                ("job-a", "Yuli"),
                ("job-b", "yuli"),
                ("job-c", "avi"),
                ("job-d", "   "),
                ("job-e", "x" * 65),
            ]:
                await storage.save_result(
                    job_id,
                    status="completed",
                    result={"request_params": {"submitted_by": submitted_by}},
                )
            await storage.save_result(
                "job-none", status="completed", result={"job_name": "no-submitter"}
            )
            assert await storage.get_job_submitters(
                ["job-c", "job-none", "missing"]
            ) == {"job-c": "avi", "job-none": ""}
            assert await storage.list_dashboard_submitters() == [
                "avi",
                "retired",
                "Yuli",
            ]

            # Deleting newer rows leaves rowid gaps; older submitter stays offered
            for jid in ("job-a", "job-b", "job-c", "job-d", "job-e"):
                await storage.delete_job(jid)
            assert await storage.list_dashboard_submitters() == ["retired"]

    async def test_list_dashboard_submitters_enumeration_uses_the_index(
        self, setup_test_db: Path
    ) -> None:
        """Enumeration reads the expression index, not stored JSON per row."""
        with patch.object(storage, "DB_PATH", setup_test_db):
            await storage.save_result(
                "job-1",
                status="completed",
                result={"request_params": {"submitted_by": "yuval"}},
            )
            async with storage._connect_db() as db:
                cursor = await db.execute(
                    f"EXPLAIN QUERY PLAN {storage._SUBMITTER_LIST_SQL}"
                )
                plan = " ".join(row["detail"] for row in await cursor.fetchall())
        assert "idx_results_submitted_by" in plan


# --- Non-admin / unauthenticated access gates ---


class TestJobMetadataNoAdmin:
    """Metadata endpoints must reject unauthenticated callers with 401."""

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("PUT", "/api/jobs/my-job/metadata", {"team": "alpha"}),
            ("DELETE", "/api/jobs/my-job/metadata", None),
            (
                "PUT",
                "/api/jobs/metadata/bulk",
                {"items": [{"job_name": "j", "team": "t"}]},
            ),
            ("GET", "/api/jobs/metadata", None),
        ],
    )
    def test_metadata_endpoints_require_auth(
        self, noauth_client, method: str, path: str, body: dict | None
    ) -> None:
        resp = noauth_client.request(method, path, json=body)
        assert resp.status_code == 401


# --- CLI client and command tests ---


def _metadata_handler(request: httpx.Request) -> httpx.Response:
    path, method = request.url.path, request.method
    if method == "GET" and path == "/api/jobs/metadata":
        return httpx.Response(
            200,
            json=[
                {
                    "job_name": "job-a",
                    "team": "alpha",
                    "tier": None,
                    "version": None,
                    "labels": [],
                }
            ],
        )
    if method == "GET" and path == "/api/jobs/my-job/metadata":
        return httpx.Response(
            200,
            json={
                "job_name": "my-job",
                "team": "platform",
                "tier": "critical",
                "version": None,
                "labels": ["smoke"],
            },
        )
    if method == "PUT" and path == "/api/jobs/my-job/metadata":
        body = json_mod.loads(request.content)
        body["job_name"] = "my-job"
        return httpx.Response(200, json=body)
    if method == "DELETE" and path == "/api/jobs/my-job/metadata":
        return httpx.Response(200, json={"status": "deleted", "job_name": "my-job"})
    if method == "PUT" and path == "/api/jobs/metadata/bulk":
        body = json_mod.loads(request.content)
        return httpx.Response(200, json={"updated": len(body.get("items", []))})
    return httpx.Response(404, json={"detail": "Not found"})


class TestJobMetadataCLI:
    """Tests for job metadata CLI client methods and commands."""

    def test_cli_client_methods(self) -> None:
        client = make_test_client(_metadata_handler)
        assert client.list_jobs_metadata()[0]["team"] == "alpha"
        got = client.get_job_metadata("my-job")
        assert (got["team"], got["labels"]) == ("platform", ["smoke"])
        assert (
            client.set_job_metadata("my-job", team="platform", labels=["ci"])[
                "job_name"
            ]
            == "my-job"
        )
        assert client.delete_job_metadata("my-job")["status"] == "deleted"
        assert (
            client.bulk_set_metadata(
                [
                    {"job_name": "job-a", "team": "alpha"},
                    {"job_name": "job-b", "team": "beta"},
                ]
            )["updated"]
            == 2
        )

    @pytest.mark.parametrize(
        ("args", "method_name", "return_value", "expected_sub", "expected_kwargs"),
        [
            (
                ["metadata", "list"],
                "list_jobs_metadata",
                [
                    {
                        "job_name": "job-a",
                        "team": "alpha",
                        "tier": None,
                        "version": None,
                        "labels": [],
                    }
                ],
                "job-a",
                None,
            ),
            (
                ["metadata", "list", "--team", "alpha", "--tier", "critical"],
                "list_jobs_metadata",
                [],
                "",
                {"team": "alpha", "tier": "critical", "version": "", "labels": None},
            ),
            (
                ["metadata", "list", "--json"],
                "list_jobs_metadata",
                [{"job_name": "j"}],
                '"job_name"',
                None,
            ),
            (
                ["metadata", "get", "my-job"],
                "get_job_metadata",
                {
                    "job_name": "my-job",
                    "team": "platform",
                    "tier": "critical",
                    "version": None,
                    "labels": [],
                },
                "platform",
                None,
            ),
            (
                ["metadata", "set", "my-job", "--team", "alpha"],
                "set_job_metadata",
                {"job_name": "my-job", "team": "alpha"},
                "Metadata set",
                None,
            ),
            (
                ["metadata", "delete", "my-job"],
                "delete_job_metadata",
                {"status": "deleted", "job_name": "my-job"},
                "Metadata deleted",
                None,
            ),
        ],
    )
    def test_cli_commands(
        self,
        args: list[str],
        method_name: str,
        return_value,
        expected_sub: str,
        expected_kwargs: dict | None,
    ) -> None:
        mock_client = MagicMock()
        getattr(mock_client, method_name).return_value = return_value
        with (
            patch.dict(os.environ, {"ROOTCOZ_SERVER": CLI_TEST_BASE_URL}, clear=True),
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=ServerConfig(url=CLI_TEST_BASE_URL),
            ),
            patch("rootcoz.cli.main._get_client", return_value=mock_client),
        ):
            result = CliRunner().invoke(cli_app, args)
        assert result.exit_code == 0
        if expected_sub:
            assert expected_sub in result.output
        if "--json" in args:
            assert isinstance(json_mod.loads(result.output), list)
        if expected_kwargs is not None:
            getattr(mock_client, method_name).assert_called_once_with(**expected_kwargs)

    def test_metadata_import_json(self, tmp_path: Path) -> None:
        mock_client = MagicMock()
        mock_client.bulk_set_metadata.return_value = {"updated": 2}
        f = tmp_path / "metadata.json"
        f.write_text(
            json_mod.dumps(
                [
                    {"job_name": "job-a", "team": "alpha"},
                    {"job_name": "job-b", "team": "beta"},
                ]
            )
        )
        with (
            patch.dict(os.environ, {"ROOTCOZ_SERVER": CLI_TEST_BASE_URL}, clear=True),
            patch(
                "rootcoz.cli.main.get_server_config",
                return_value=ServerConfig(url=CLI_TEST_BASE_URL),
            ),
            patch("rootcoz.cli.main._get_client", return_value=mock_client),
        ):
            result = CliRunner().invoke(cli_app, ["metadata", "import", str(f)])
        assert result.exit_code == 0
        assert "Imported 2" in result.output
