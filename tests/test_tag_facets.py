"""Tests for admin-defined tag facets (#658)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

from rootcoz import storage
from rootcoz.config import (
    Settings,
    clear_db_settings_cache,
    clear_settings_cache,
)
from rootcoz.tag_facets import (
    MAX_FACET_NAME_LENGTH,
    MAX_FACET_OPTIONS,
    MAX_OPTION_TAGS,
    MAX_TAG_FACETS,
    TagFacet,
    diff_tag_facets,
    parse_tag_facets,
    partition_labels_by_facets,
)

_ADMIN_KEY = "test-admin-key-tag-facets-16ch"  # pragma: allowlist secret


@pytest.fixture
def temp_db_path(tmp_path: Path) -> Path:
    return tmp_path / "test_tag_facets.db"


@pytest.fixture
def facet_client(temp_db_path: Path):
    """TestClient backed by an isolated SQLite DB with clean settings cache."""
    env = {
        "ADMIN_KEY": _ADMIN_KEY,
        "ROOTCOZ_ENCRYPTION_KEY": "test-encryption-key-tag-facets",  # pragma: allowlist secret
        "DB_PATH": str(temp_db_path),
        "REQUIRE_APPROVAL": "false",
    }
    with (
        patch.dict(os.environ, env, clear=True),
        patch.object(storage, "DB_PATH", temp_db_path),
    ):
        clear_db_settings_cache()
        clear_settings_cache()
        from rootcoz.main import app

        with TestClient(
            app, headers={"Authorization": f"Bearer {_ADMIN_KEY}"}
        ) as client:
            yield client
        clear_db_settings_cache()
        clear_settings_cache()


async def _seed_runs(runs: list[tuple[str, str, list[str]]]) -> None:
    """Create job_metadata + completed results rows for filtering/count tests."""
    for job_id, job_name, labels in runs:
        await storage.set_job_metadata(job_name, labels=labels)
        await storage.save_result(
            job_id=job_id,
            build_url=f"https://ci.example.com/job/{job_name}/1/",
            status="completed",
            result={
                "job_name": job_name,
                "build_number": 1,
                "summary": "1 failure",
                "failures": [
                    {
                        "test_name": f"test_{job_id}",
                        "error": "AssertionError: boom",
                        "classification": "PRODUCT BUG",
                        "jira_matches": [],
                        "github_issues": [],
                    }
                ],
            },
        )


def _facet(fid: str, name: str, *opts: tuple[str, list[str]]) -> dict:
    return {
        "id": fid,
        "name": name,
        "options": [{"label": lbl, "tags": tags} for lbl, tags in opts],
    }


def _put_facets(client: TestClient, facets: list[dict] | str, *, as_json: bool = True):
    value = json.dumps(facets) if (as_json and not isinstance(facets, str)) else facets
    return client.put("/api/admin/settings", json={"settings": {"tag_facets": value}})


# ---------------------------------------------------------------------------
# Unit tests: schema validation, partitioning, diffing, startup safety
# ---------------------------------------------------------------------------


class TestTagFacetSchemaValidation:
    def test_valid_facets_dedup_and_startup_env_default(self) -> None:
        raw = json.dumps(
            [
                _facet(
                    "platform",
                    " Platform ",
                    (" AWS ", ["aws", "aws"]),
                    ("Bare metal", ["bare-metal"]),
                )
            ]
        )
        facets = parse_tag_facets(raw, strict=True)
        assert len(facets) == 1
        assert (facets[0].id, facets[0].name) == ("platform", "Platform")
        assert facets[0].options[0].label == "AWS"
        assert facets[0].options[0].tags == ["aws"]

        with patch.dict(os.environ, {"TAG_FACETS": raw}, clear=True):
            s = Settings()
            assert [f.id for f in s.parsed_tag_facets] == ["platform"]

        # Malformed env JSON degrades cleanly instead of crashing startup
        with patch.dict(os.environ, {"TAG_FACETS": "{not-valid-json"}, clear=True):
            assert Settings().parsed_tag_facets == []

    @pytest.mark.parametrize(
        ("payload", "match"),
        [
            ([_facet("", "Ok", ("A", ["a"]))], "facet id"),
            ([_facet("Platform", "Ok", ("A", ["a"]))], "facet id"),
            ([_facet("has_underscore", "Ok", ("A", ["a"]))], "facet id"),
            ([_facet("has space", "Ok", ("A", ["a"]))], "facet id"),
            ([_facet("a" * 33, "Ok", ("A", ["a"]))], "facet id"),
            (
                [_facet("platform", "P", ("A", ["a"]))] * 2,
                "duplicate facet id",
            ),
            (
                [
                    _facet("platform", "P", ("AWS", ["aws"])),
                    _facet("cloud", "C", ("AWS2", ["aws"])),
                ],
                "cannot belong to multiple facets",
            ),
            ([_facet("p", "   ", ("A", ["a"]))], "facet name"),
            (
                [_facet("p", "x" * (MAX_FACET_NAME_LENGTH + 1), ("A", ["a"]))],
                "facet name",
            ),
            (
                [
                    _facet(f"f-{i}", f"Facet {i}", ("A", ["a"]))
                    for i in range(MAX_TAG_FACETS + 1)
                ],
                f"at most {MAX_TAG_FACETS}",
            ),
            (
                [
                    _facet(
                        "p",
                        "P",
                        *((f"Opt {i}", ["a"]) for i in range(MAX_FACET_OPTIONS + 1)),
                    )
                ],
                f"at most {MAX_FACET_OPTIONS}",
            ),
            (
                [
                    _facet(
                        "p",
                        "P",
                        ("Opt", [f"tag-{i}" for i in range(MAX_OPTION_TAGS + 1)]),
                    )
                ],
                f"at most {MAX_OPTION_TAGS}",
            ),
            (
                [_facet("p", "P", ("AWS", ["aws"]), ("aws", ["aws-2"]))],
                "duplicate option label",
            ),
        ],
    )
    def test_invalid_facets_rejected(self, payload: list[dict], match: str) -> None:
        with pytest.raises(ValueError, match=match):
            parse_tag_facets(payload, strict=True)


class TestPartitionAndDiff:
    def test_partition_or_within_facet_and_across_facets(self) -> None:
        facets = [
            TagFacet(
                id="platform",
                name="Platform",
                options=[
                    {"label": "AWS", "tags": ["aws"]},
                    {"label": "Bare metal", "tags": ["bare-metal"]},
                ],
            ),
            TagFacet(
                id="storage",
                name="Storage",
                options=[
                    {"label": "OCS", "tags": ["ocs-rbd"]},
                    {"label": "io2", "tags": ["io2-csi"]},
                ],
            ),
        ]
        assert partition_labels_by_facets(["aws", "bare-metal"], facets) == [
            ["aws", "bare-metal"]
        ]
        assert partition_labels_by_facets(["aws", "io2-csi"], facets) == [
            ["aws"],
            ["io2-csi"],
        ]
        assert partition_labels_by_facets(
            ["aws", "bare-metal", "ocs-rbd", "io2-csi", "scheduled"], facets
        ) == [["aws", "bare-metal"], ["ocs-rbd", "io2-csi"], ["scheduled"]]
        assert partition_labels_by_facets(["nightly", "smoke"], []) == [
            ["nightly"],
            ["smoke"],
        ]

    def test_diff_tag_facets_create_update_reorder_delete(self) -> None:
        f_plat = TagFacet(
            id="platform", name="Platform", options=[{"label": "AWS", "tags": ["aws"]}]
        )
        f_stor = TagFacet(
            id="storage",
            name="Storage",
            options=[{"label": "io2", "tags": ["io2-csi"]}],
        )
        assert diff_tag_facets([], [f_plat]) == [
            {
                "op": "create",
                "facet_id": "platform",
                "changed_fields": ["name", "options"],
            }
        ]
        f_plat_renamed = TagFacet(
            id="platform",
            name="Cloud Platform",
            options=[{"label": "AWS", "tags": ["aws"]}],
        )
        assert diff_tag_facets([f_plat, f_stor], [f_stor, f_plat_renamed]) == [
            {"op": "update", "facet_id": "storage", "changed_fields": ["order"]},
            {
                "op": "update",
                "facet_id": "platform",
                "changed_fields": ["name", "order"],
            },
        ]
        assert diff_tag_facets([f_plat, f_stor], [f_stor]) == [
            {"op": "delete", "facet_id": "platform", "changed_fields": []}
        ]


# ---------------------------------------------------------------------------
# API + Storage integration: validation, counts, missing tags, Dashboard & Reports, Audit
# ---------------------------------------------------------------------------


class TestTagFacetsAPI:
    def test_put_rejects_unknown_tags_with_422(self, facet_client: TestClient) -> None:
        asyncio.run(_seed_runs([("r1", "job-aws", ["aws"])]))
        resp = _put_facets(
            facet_client,
            [
                _facet(
                    "platform",
                    "Platform",
                    ("AWS", ["aws"]),
                    ("Ghost", ["ghost-tag", "another-missing"]),
                )
            ],
        )
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert "ghost-tag" in detail
        assert "another-missing" in detail

    def test_get_filter_facets_counts_multi_tag_dedup_and_missing_tags(
        self, facet_client: TestClient
    ) -> None:
        asyncio.run(
            _seed_runs(
                [
                    ("r1", "job-aws-ocs", ["aws", "ocs-rbd"]),
                    ("r2", "job-aws-io2", ["aws", "io2-csi"]),
                    ("r3", "job-bm-io2", ["bare-metal", "io2-csi"]),
                    ("r4", "job-multi", ["aws", "gcp", "old-tag"]),
                ]
            )
        )
        facets_cfg = [
            _facet(
                "platform",
                "Platform",
                ("AWS", ["aws"]),
                ("Cloud", ["aws", "gcp"]),
                ("Bare metal", ["bare-metal"]),
                ("Legacy", ["old-tag"]),
            )
        ]
        assert _put_facets(facet_client, facets_cfg, as_json=False).status_code == 200

        # Non-admin viewer can read GET /api/filters/facets
        reg = facet_client.post("/api/auth/register", json={"username": "viewer1"})
        assert reg.status_code in (200, 201)
        viewer_resp = facet_client.get(
            "/api/filters/facets",
            headers={"Authorization": f"Bearer {reg.json()['api_key']}"},
        )
        assert viewer_resp.status_code == 200
        facets = viewer_resp.json()["facets"]
        assert len(facets) == 1
        by_label = {o["label"]: o for o in facets[0]["options"]}
        assert by_label["AWS"]["count"] == 3
        assert by_label["Cloud"]["count"] == 3  # r1, r2, r4 (deduped)
        assert by_label["Bare metal"]["count"] == 1
        assert by_label["Legacy"] == {
            "label": "Legacy",
            "tags": ["old-tag"],
            "count": 1,
            "missing_tags": [],
        }

        # Dropping "old-tag" from job metadata flags missing_tags without mutating setting
        asyncio.run(storage.set_job_metadata("job-multi", labels=["aws", "gcp"]))
        after = facet_client.get("/api/filters/facets").json()["facets"]
        legacy = {o["label"]: o for o in after[0]["options"]}["Legacy"]
        assert legacy["count"] == 0
        assert legacy["missing_tags"] == ["old-tag"]

    def test_or_within_facet_and_across_facets_on_dashboard_and_reports(
        self, facet_client: TestClient
    ) -> None:
        asyncio.run(
            _seed_runs(
                [
                    ("r-aws-ocs", "job-aws-ocs", ["aws", "ocs-rbd", "scheduled"]),
                    ("r-aws-io2", "job-aws-io2", ["aws", "io2-csi"]),
                    ("r-bm-ocs", "job-bm-ocs", ["bare-metal", "ocs-rbd"]),
                    ("r-vsphere-io2", "job-vs-io2", ["vsphere", "io2-csi"]),
                ]
            )
        )
        # Default tag_facets=[] preserves legacy OR semantics for ungrouped tags on /api/reports/totals.
        legacy_rep = facet_client.get(
            "/api/reports/totals", params={"tags": "aws,vsphere"}
        )
        assert legacy_rep.status_code == 200
        assert legacy_rep.json()["total_jobs"] == 3

        facets_cfg = [
            _facet(
                "platform",
                "Platform",
                ("AWS", ["aws"]),
                ("Bare metal", ["bare-metal"]),
                ("vSphere", ["vsphere"]),
            ),
            _facet(
                "storage",
                "Storage",
                ("OCS RBD", ["ocs-rbd"]),
                ("io2", ["io2-csi"]),
            ),
        ]
        assert _put_facets(facet_client, facets_cfg).status_code == 200

        cases = [
            (["aws", "bare-metal"], {"r-aws-ocs", "r-aws-io2", "r-bm-ocs"}),
            (["aws", "io2-csi"], {"r-aws-io2"}),
            (["aws", "bare-metal", "ocs-rbd"], {"r-aws-ocs", "r-bm-ocs"}),
            (["aws", "bare-metal", "scheduled"], {"r-aws-ocs"}),
        ]
        for labels, expected_ids in cases:
            dash = facet_client.get(
                "/api/dashboard/filtered", params=[("label", lbl) for lbl in labels]
            )
            assert dash.status_code == 200
            assert {j["job_id"] for j in dash.json()["jobs"]} == expected_ids

            rep = facet_client.get(
                "/api/reports/totals", params={"tags": ",".join(labels)}
            )
            assert rep.status_code == 200
            assert rep.json()["total_jobs"] == len(expected_ids)

        for endpoint in (
            "/api/reports/classification-overrides",
            "/api/reports/issues-created",
        ):
            assert (
                facet_client.get(endpoint, params={"tags": "aws,io2-csi"}).status_code
                == 200
            )

    def test_audit_rows_on_create_update_delete_and_reset(
        self, facet_client: TestClient
    ) -> None:
        asyncio.run(_seed_runs([("r1", "job-1", ["aws", "bare-metal", "io2-csi"])]))
        storage_facet = _facet("storage", "Storage", ("io2", ["io2-csi"]))
        initial = [_facet("platform", "Platform", ("AWS", ["aws"])), storage_facet]
        updated = [
            _facet(
                "platform",
                "Platform",
                ("AWS", ["aws"]),
                ("Bare metal", ["bare-metal"]),
            ),
            storage_facet,
        ]
        assert _put_facets(facet_client, initial).status_code == 200
        assert _put_facets(facet_client, updated).status_code == 200
        assert _put_facets(facet_client, [updated[0]]).status_code == 200
        assert facet_client.delete("/api/admin/settings/tag_facets").status_code == 200

        events = facet_client.get("/api/admin/audit", params={"limit": 50}).json()[
            "events"
        ]
        facet_events = [e for e in events if e["action"].startswith("tag_facet.")]
        facet_events.reverse()
        assert [(e["action"], e["target_id"], e["details"]) for e in facet_events] == [
            (
                "tag_facet.create",
                "platform",
                {"facet_id": "platform", "changed_fields": ["name", "options"]},
            ),
            (
                "tag_facet.create",
                "storage",
                {"facet_id": "storage", "changed_fields": ["name", "options"]},
            ),
            (
                "tag_facet.update",
                "platform",
                {"facet_id": "platform", "changed_fields": ["options"]},
            ),
            (
                "tag_facet.delete",
                "storage",
                {"facet_id": "storage", "changed_fields": []},
            ),
            (
                "tag_facet.delete",
                "platform",
                {"facet_id": "platform", "changed_fields": []},
            ),
        ]
        for event in facet_events:
            assert "aws" not in json.dumps(event["details"])

    def test_vanished_tag_editing_reordering_duplication_and_import(
        self, facet_client: TestClient
    ) -> None:
        asyncio.run(
            _seed_runs([("r1", "job-1", ["aws", "old-tag", "io2-csi", "d1", "d2"])])
        )
        initial = [
            _facet("platform", "Platform", ("AWS", ["aws"]), ("Legacy", ["old-tag"])),
            _facet("storage", "Storage", ("io2", ["io2-csi"])),
            _facet("dup", "Dup", ("Both", ["d1", "d2"]), ("First", ["d1"])),
        ]
        assert _put_facets(facet_client, initial).status_code == 200
        asyncio.run(storage.set_job_metadata("job-1", labels=["aws", "io2-csi"]))

        # Renaming untouched facet, renaming option/facet holding vanished tag,
        # and reordering overlapping vanished options all succeed
        edited = [
            _facet(
                "platform-v2",
                "Platform",
                ("AWS", ["aws"]),
                ("Legacy (deprecated)", ["old-tag"]),
            ),
            _facet("storage", "Storage class", ("io2", ["io2-csi"])),
            _facet("dup", "Dup", ("First", ["d1"]), ("Both", ["d1", "d2"])),
        ]
        assert _put_facets(facet_client, edited).status_code == 200

        # Duplicating vanished tag into an additional option is rejected with 422
        duplicated = [
            _facet(
                "platform-v2",
                "Platform",
                ("AWS", ["aws"]),
                ("Legacy (deprecated)", ["old-tag"]),
                ("Legacy copy", ["old-tag"]),
            ),
            edited[1],
            edited[2],
        ]
        reused_resp = _put_facets(facet_client, duplicated)
        assert reused_resp.status_code == 422
        assert "old-tag" in reused_resp.json()["detail"]

        # Brand-new unknown tag is rejected with 422
        bad = _put_facets(
            facet_client,
            [
                edited[0],
                _facet("storage", "Storage class", ("Bad", ["brand-new-unknown"])),
            ],
        )
        assert bad.status_code == 422
        assert "brand-new-unknown" in bad.json()["detail"]

        # Backup import allows missing tags while validating schema
        imp = facet_client.post(
            "/api/admin/settings/import",
            json={
                "version": 1,
                "settings": {
                    "tag_facets": json.dumps(
                        [_facet("imported", "Imported", ("Future", ["not-seen-yet"]))]
                    )
                },
            },
        )
        assert imp.status_code == 200

    def test_persist_admin_setting_validates_env_tag_facets(
        self, facet_client: TestClient
    ) -> None:
        with patch.dict(os.environ, {"TAG_FACETS": "{invalid-json"}):
            assert (
                facet_client.post("/api/admin/settings/tag_facets/persist").status_code
                == 422
            )

        asyncio.run(_seed_runs([("r1", "job-1", ["aws"])]))
        valid_env = json.dumps([_facet("platform", "Platform", ("AWS", ["aws"]))])
        with patch.dict(os.environ, {"TAG_FACETS": valid_env}):
            assert (
                facet_client.post("/api/admin/settings/tag_facets/persist").status_code
                == 200
            )

        # Env TAG_FACETS with no DB row and unknown tag cannot bypass 422
        assert facet_client.delete("/api/admin/settings/tag_facets").status_code == 200
        asyncio.run(storage.set_job_metadata("job-1", labels=["other"]))
        with patch.dict(os.environ, {"TAG_FACETS": valid_env}):
            clear_settings_cache()
            resp_persist = facet_client.post("/api/admin/settings/tag_facets/persist")
            assert resp_persist.status_code == 422
            assert "aws" in resp_persist.json()["detail"]
            assert _put_facets(facet_client, valid_env).status_code == 422

    def test_per_analysis_labels_counted_and_accepted_as_live_facet_tags(
        self, facet_client: TestClient
    ) -> None:
        """Tag facets count per-analysis labels without leaking job_metadata labels (#801)."""

        async def _seed() -> None:
            await storage.set_job_metadata("mta-cli", labels=["legacy-repo"])
            for jid, bnum in (
                ("r-stage", 1),
                ("r-ga", 2),
                ("r-empty", 3),
                ("r-leg", 4),
            ):
                await storage.save_result(
                    jid,
                    f"https://ci.example.com/job/mta-cli/{bnum}",
                    "completed",
                    {"job_name": "mta-cli", "build_number": bnum, "failures": []},
                )
            await storage.set_result_metadata("r-stage", labels=["repo-stage"])
            await storage.set_result_metadata("r-ga", labels=["repo-ga"])
            await storage.set_result_metadata("r-empty", labels=[])

        asyncio.run(_seed())
        facets_json = json.dumps(
            [
                _facet(
                    "repo",
                    "Repository",
                    ("Stage", ["repo-stage"]),
                    ("GA", ["repo-ga"]),
                    ("Legacy", ["legacy-repo"]),
                )
            ]
        )
        assert _put_facets(facet_client, facets_json).status_code == 200
        resp = facet_client.get("/api/filters/facets")
        assert resp.status_code == 200
        opts = {o["label"]: o for o in resp.json()["facets"][0]["options"]}
        assert opts["Stage"]["count"] == 1 and opts["Stage"]["missing_tags"] == []
        assert opts["GA"]["count"] == 1 and opts["GA"]["missing_tags"] == []
        # Only r-leg falls back to legacy-repo; r-stage, r-ga, and r-empty do not.
        assert opts["Legacy"]["count"] == 1 and opts["Legacy"]["missing_tags"] == []
