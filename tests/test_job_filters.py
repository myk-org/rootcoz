"""Unit and HTTP parity tests for canonical backend job_filters (#659)."""

from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

from rootcoz import job_filters, storage
from rootcoz.tag_facets import TagFacet

_ADMIN_KEY = "test-admin-key-16chars"  # pragma: allowlist secret
_ADMIN_HEADERS = {"Authorization": f"Bearer {_ADMIN_KEY}"}
_PAD = "p" * 2048


def _make_blob(payload: dict[str, Any]) -> bytes:
    blob = storage._encode_result_text(json.dumps({"pad": _PAD, **payload}))
    assert isinstance(blob, bytes)
    return blob


@contextmanager
def _admin_client(temp_db_path: Path, *, extra_patches=()):
    """Context manager yielding an admin TestClient backed by temp_db_path."""
    from rootcoz.config import clear_db_settings_cache, clear_settings_cache

    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "ADMIN_KEY": _ADMIN_KEY,
        "ROOTCOZ_ENCRYPTION_KEY": "test-encryption-key-for-hmac",  # pragma: allowlist secret
        "SECURE_COOKIES": "false",
        "DB_PATH": str(temp_db_path),
        "REQUIRE_APPROVAL": "false",
    }
    with (
        patch.object(storage, "DB_PATH", temp_db_path),
        patch.dict(os.environ, env, clear=True),
    ):
        clear_settings_cache()
        clear_db_settings_cache()
        from rootcoz.main import app

        with ExitStack() as stack:
            for p in extra_patches:
                stack.enter_context(p)
            with TestClient(app, headers=_ADMIN_HEADERS) as client:
                yield client
    clear_settings_cache()
    clear_db_settings_cache()


async def _insert_raw_result(
    db,
    job_id: str,
    job_name: str,
    result_json: Any,
    *,
    status: str = "completed",
    failure_count: int = 0,
    passed_count: int = 0,
    denorm_version: int = 2,
    build_number: int = 1,
    created_at: str | None = None,
) -> None:
    cols = "job_id, job_name, build_number, status, result_json, failure_count, passed_count, denorm_version"
    vals: list[Any] = [
        job_id,
        job_name,
        build_number,
        status,
        result_json,
        failure_count,
        passed_count,
        denorm_version,
    ]
    if created_at is not None:
        cols += ", build_url, created_at"
        vals += [
            f"https://jenkins.example.com/job/{job_name}/{build_number}/",
            created_at,
        ]
    await db.execute(
        f"INSERT INTO results ({cols}) VALUES ({', '.join('?' for _ in vals)})", vals
    )


async def _seed_review_bundle(
    db,
    job_id: str,
    job_name: str,
    test_name: str,
    *,
    created_at: str | None = None,
    build_number: int = 1,
    child_job_name: str | None = None,
    child_build_number: int = 1,
    add_review: bool = True,
    add_override: bool = True,
) -> None:
    cjob = job_name if child_job_name is None else child_job_name
    await db.execute(
        "INSERT INTO failure_history (job_id, job_name, build_number, test_name, error_message,"
        " error_signature, classification, child_job_name, child_build_number)"
        " VALUES (?, ?, ?, ?, 'err', 'sig', 'FLAKY', ?, ?)",
        (job_id, job_name, build_number, test_name, cjob, child_build_number),
    )
    if add_review:
        cols = "job_id, test_name, reviewed, username" + (
            ", updated_at" if created_at else ""
        )
        vals: list[Any] = [job_id, test_name, 1, "reviewer"] + (
            [created_at] if created_at else []
        )
        await db.execute(
            f"INSERT INTO failure_reviews ({cols}) VALUES ({', '.join('?' for _ in vals)})",
            vals,
        )
    if add_override:
        cols = (
            "job_id, job_name, test_name, child_build_number, classification, pattern,"
            " original_classification, original_pattern, created_by, visible"
            + (", created_at" if created_at else "")
        )
        vals = [
            job_id,
            cjob,
            test_name,
            child_build_number,
            "PRODUCT BUG",
            "",
            "FLAKY",
            "",
            "reviewer",
            1,
        ] + ([created_at] if created_at else [])
        await db.execute(
            f"INSERT INTO test_classifications ({cols}) VALUES ({', '.join('?' for _ in vals)})",
            vals,
        )


async def _dashboard_review_buckets() -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for rs in ("partially_reviewed", "has_unreviewed", "fully_reviewed"):
        listing = await storage.list_results_for_dashboard_filtered(
            review_status=rs, limit=0
        )
        out[rs] = {j["job_id"] for j in listing["jobs"]}
    return out


# ─── Unit tests: allowlist, parsing, legacy aliases, preset validation ───────


class TestFilterParsingAndAliases:
    def test_canonical_allowlist_and_preset_validation(self) -> None:
        expected = {
            "search",
            "team",
            "tier",
            "version",
            "label",
            "exclude_label",
            "status",
            "review_status",
            "analysis_state",
            "test_result",
            "submitted_by",
            "date_from",
            "date_to",
            "test_name",
            "test_name_mode",
        }
        assert job_filters.CANONICAL_JOB_FILTER_KEYS == expected
        assert job_filters.FILTER_PRESET_KEYS["dashboard"] == expected
        assert job_filters.FILTER_PRESET_KEYS["reports"] == expected | {"from", "to"}

        for page, flt in (
            ("dashboard", {"search": "ocp", "team": ["mtv"], "label": ["aws"]}),
            ("reports", {"from": "2026-01-01", "to": "2026-02-01"}),
            ("dashboard", {"test_result": "has_failures"}),
            ("reports", {"test_result": "passed"}),
            ("dashboard", {"test_result": "no_failures"}),
            ("dashboard", {"test_result": "all"}),
        ):
            job_filters.validate_filter_preset_filters(page, flt)

        for page, bad_flt, match in (
            ("unknown", {"team": ["mtv"]}, "page must be one of"),
            ("dashboard", {"from": "2026"}, "Unknown filter key"),
            ("dashboard", {"search": ["a", "b"]}, "must be a string"),
            ("reports", {"test_name_mode": "glob"}, "Invalid test_name_mode"),
            ("dashboard", {"submitted_by": ["x" * 65]}, "submitted_by value too long"),
            ("dashboard", {"test_result": ["has_failures"]}, "must be a string"),
            ("reports", {"test_result": "bogus"}, "Invalid test_result"),
        ):
            with pytest.raises(ValueError, match=match):
                job_filters.validate_filter_preset_filters(page, bad_flt)

    def test_parse_filter_list_and_submitted_by_limits(self) -> None:
        assert job_filters.parse_filter_list(None) == ()
        assert job_filters.parse_filter_list("") == ()
        assert job_filters.parse_filter_list(["", "  "]) == ()
        assert job_filters.parse_filter_list("alpha, beta , alpha") == ("alpha", "beta")
        assert job_filters.parse_filter_list(["alpha,beta", "beta, gamma"]) == (
            "alpha",
            "beta",
            "gamma",
        )
        with pytest.raises(ValueError, match="Filter value too long"):
            job_filters.parse_filter_list(
                "x" * (job_filters.MAX_FILTER_LIST_TOTAL_LENGTH + 1)
            )
        with pytest.raises(ValueError, match="Filter value too long"):
            job_filters.parse_filter_list(["x" * 1001, "y" * 1000])
        with pytest.raises(ValueError, match="Too many filter values"):
            job_filters.parse_filter_list(
                [f"v{i}" for i in range(job_filters.MAX_FILTER_LIST_ITEMS + 1)]
            )

        parsed = job_filters.parse_job_filters_query(
            submitted_by=["Doe, Jane", "  alice  ", ""]
        )
        assert parsed.submitters == frozenset({"Doe, Jane", "alice"})
        with pytest.raises(ValueError, match="Too many submitted_by values"):
            job_filters.normalize_submitters([f"u{i}" for i in range(51)])
        with pytest.raises(ValueError, match="submitted_by value too long"):
            job_filters.normalize_submitters(["x" * 65])

    def test_query_parser_legacy_aliases_and_comma_preservation(self) -> None:
        legacy = job_filters.parse_job_filters_query(
            team="storage,core",
            tags="aws,bare-metal",
            exclude_tags="nightly,flaky",
            legacy_from="2025-01-01",
            legacy_to="2025-12-31",
            review_status="all",
            analysis_state="all",
            split_csv=True,
        )
        assert (
            legacy.team,
            legacy.labels,
            legacy.exclude_labels,
            legacy.date_from,
            legacy.date_to,
            legacy.review_status,
            legacy.analysis_state,
        ) == (
            ("storage", "core"),
            ("aws", "bare-metal"),
            ("nightly", "flaky"),
            "2025-01-01",
            "2025-12-31",
            "",
            "",
        )

        # Dashboard mode (split_csv=False) preserves literal commas
        comma = job_filters.parse_job_filters_query(
            team=["platform,core"], label=["platform,aws"], split_csv=False
        )
        assert (comma.team, comma.labels) == (("platform,core",), ("platform,aws",))

        # Canonical takes precedence over legacy; explicit empty canonical does NOT revive legacy
        both = job_filters.parse_job_filters_query(
            label=["io2-csi"],
            tags=["aws"],
            exclude_label=["smoke"],
            exclude_tags=["nightly"],
            date_from="2026-01-01",
            legacy_from="2025-01-01",
            date_to="2026-06-01",
            legacy_to="2025-12-31",
            split_csv=True,
        )
        assert (both.labels, both.exclude_labels, both.date_from, both.date_to) == (
            ("io2-csi",),
            ("smoke",),
            "2026-01-01",
            "2026-06-01",
        )

        cleared = job_filters.parse_job_filters_query(
            label=[""],
            tags=["aws"],
            exclude_label=[""],
            exclude_tags=["nightly"],
            date_from="",
            legacy_from="2025-01-01",
            date_to="",
            legacy_to="2025-12-31",
            split_csv=True,
        )
        assert (
            cleared.labels,
            cleared.exclude_labels,
            cleared.date_from,
            cleared.date_to,
        ) == ((), (), "", "")

    def test_enum_normalization_and_invalid_values(self) -> None:
        for fn in (
            job_filters.normalize_review_status,
            job_filters.normalize_test_result,
        ):
            for blank in (None, "", "  ", "all", " all "):
                assert fn(blank) == ""
        for val in (
            "reviewed",
            "not_reviewed",
            "partially_reviewed",
            "has_unreviewed",
            "fully_reviewed",
        ):
            assert job_filters.normalize_review_status(f"  {val}  ") == val
            assert (
                job_filters.parse_job_filters_query(review_status=val).review_status
                == val
            )
        for val in ("has_failures", "passed", "no_failures"):
            assert job_filters.normalize_test_result(f" {val} ") == val
            assert (
                job_filters.parse_job_filters_query(test_result=val).test_result == val
            )

        with pytest.raises(ValueError) as exc_info:
            job_filters.normalize_review_status("bogus")
        assert str(exc_info.value) == (
            "Invalid review_status 'bogus'. Must be one of: "
            "all, fully_reviewed, has_unreviewed, not_reviewed, partially_reviewed, reviewed"
        )
        for kwargs, match in (
            ({"review_status": "bogus"}, "Invalid review_status"),
            ({"analysis_state": "bogus"}, "Invalid analysis_state"),
            ({"test_name_mode": "regex"}, "Invalid test_name_mode"),
            ({"test_result": "bogus"}, "Invalid test_result"),
        ):
            with pytest.raises(ValueError, match=match):
                job_filters.parse_job_filters_query(**kwargs)


# ─── Unit tests: shared SQL predicate compilation ───────────────────────────


class TestSQLPredicateCompilation:
    _OPT_KW: ClassVar[dict[str, str]] = {
        "job_name_col": "tc.job_name",
        "job_id_col": "tc.job_id",
        "results_alias": "r_filter",
        "results_join_col": "tc.job_id",
        "results_join_mode": "optional_inner",
    }
    _ISS_KW: ClassVar[dict[str, str]] = {
        "job_name_col": "r.job_name",
        "job_id_col": "c.job_id",
        "results_alias": "r",
        "results_join_col": "c.job_id",
        "results_join_mode": "left_or_inner",
    }

    @staticmethod
    def _sample_facets() -> list[TagFacet]:
        return [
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
                    {"label": "OCS RBD", "tags": ["ocs-rbd"]},
                    {"label": "io2", "tags": ["io2-csi"]},
                ],
            ),
        ]

    def test_facet_exclude_status_and_results_join_modes(self) -> None:
        facets = self._sample_facets()
        flt = job_filters.JobFilters.from_values(
            labels=["aws", "bare-metal", "ocs-rbd", "scheduled", "nightly"]
        )
        dash = job_filters.compile_job_filter_sql(
            flt, tag_facets=facets, ungrouped_label_mode="and"
        )
        rep = job_filters.compile_job_filter_sql(
            flt, tag_facets=facets, ungrouped_label_mode="or"
        )
        assert len(dash.conditions) == 4 and len(rep.conditions) == 3
        assert dash.params == [
            "aws",
            "bare-metal",
            "aws",
            "bare-metal",
            "ocs-rbd",
            "ocs-rbd",
            "scheduled",
            "scheduled",
            "nightly",
            "nightly",
        ]
        assert rep.params == [
            "aws",
            "bare-metal",
            "aws",
            "bare-metal",
            "ocs-rbd",
            "ocs-rbd",
            "scheduled",
            "nightly",
            "scheduled",
            "nightly",
        ]

        exc = job_filters.compile_job_filter_sql(
            job_filters.JobFilters.from_values(exclude_labels=["nightly", "flaky"]),
            job_name_col="r.job_name",
        )
        assert (
            exc.conditions[0].startswith("NOT COALESCE((")
            and "result_metadata_labels" in exc.conditions[0]
            and "job_metadata_labels" in exc.conditions[0]
            and exc.params == ["nightly", "flaky", "nightly", "flaky"]
        )

        st = job_filters.compile_job_filter_sql(
            job_filters.JobFilters.from_values(status=["completed", "timeout"]),
            results_alias="r",
        )
        assert (
            "r.status IN (?)" in st.conditions[0]
            and "lower(r.error) LIKE '%timed out%'" in st.conditions[0]
            and st.params == ["completed"]
        )

        assert (
            job_filters.compile_job_filter_sql(
                job_filters.JobFilters(), **self._OPT_KW
            ).results_join
            == ""
        )
        opt_search = job_filters.compile_job_filter_sql(
            job_filters.JobFilters.from_values(search="ocp"), **self._OPT_KW
        )
        assert (
            "JOIN results r_filter ON r_filter.job_id = tc.job_id"
            in opt_search.results_join
            and opt_search.params == ["%ocp%", "%ocp%", "%ocp%"]
        )

        assert (
            "LEFT JOIN results r ON r.job_id = c.job_id"
            in job_filters.compile_job_filter_sql(
                job_filters.JobFilters(), **self._ISS_KW
            ).results_join
        )
        iss_team = job_filters.compile_job_filter_sql(
            job_filters.JobFilters.from_values(team=["mtv"]), **self._ISS_KW
        )
        assert (
            iss_team.results_join.strip().startswith("JOIN results r")
            and iss_team.meta_join == ""
            and "result_metadata rm_f" in iss_team.conditions[0]
            and "job_metadata jm_f" in iss_team.conditions[0]
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("flt", "expected_indexes"),
        [
            (
                job_filters.JobFilters.from_values(team=["rare-team"]),
                (
                    "MULTI-INDEX OR",
                    "idx_rm_team",
                    "idx_jm_team",
                    "idx_results_job_name",
                ),
            ),
            (
                job_filters.JobFilters.from_values(labels=["rare-label"]),
                (
                    "MULTI-INDEX OR",
                    "idx_rml_label",
                    "idx_jml_label",
                    "idx_results_job_name",
                ),
            ),
        ],
    )
    async def test_selective_metadata_and_label_filters_use_indexes(
        self,
        temp_db_path: Path,
        flt: job_filters.JobFilters,
        expected_indexes: tuple[str, ...],
    ) -> None:
        """Selective scalar and label filters drive from metadata indexes without scanning results."""
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            compiled = job_filters.compile_job_filter_sql(flt)
            where = " WHERE " + " AND ".join(compiled.conditions)
            async with storage._connect_db() as db:
                cur = await db.execute(
                    f"EXPLAIN QUERY PLAN SELECT COUNT(*) FROM results r{compiled.meta_join}{where}",
                    compiled.params,
                )
                plan = "\n".join(row["detail"] for row in await cur.fetchall())
        for needle in expected_indexes:
            assert needle in plan, plan
        assert "SCAN r" not in plan, plan

    def test_like_escape_in_test_name_and_submitter_predicates(self) -> None:
        clause, params = job_filters.build_failed_test_name_predicate(
            "exact", r"100%_a\b", job_column="tc.job_id"
        )
        assert "te.job_id = tc.job_id" in clause and params == [r"100\%\_a\\b"]

        sub_clause, sub_params = job_filters.build_submitted_by_predicate(
            frozenset({"a_b%c"}), column="r.submitted_by"
        )
        assert "r.submitted_by" in sub_clause and sub_params == [r"%a\_b\%c%"]

    def test_sql_identifier_validation_and_standalone_text_passed_count_sql(
        self, temp_db_path: Path
    ) -> None:
        """Invalid SQL identifiers raise ValueError across all SQL helpers; text_passed_count_sql handles edge JSON."""
        for bad in (
            "",
            "1col",
            "r; DROP TABLE results",
            "r.a.b",
            "r.result_json\n",
            "r -- comment",
        ):
            for fn in (
                job_filters.text_passed_count_sql,
                lambda c: job_filters.reviewed_failure_count_sql(c, "r"),
                job_filters.failure_history_mismatch_sql,
                *[
                    lambda c, st=s: job_filters.build_review_status_predicate(
                        st, job_id_col=c
                    )
                    for s in ("", "all", "reviewed", "not_reviewed")
                ],
            ):
                with pytest.raises(ValueError, match="Invalid SQL identifier"):
                    fn(bad)

        for bad_alias in ("", "1r", "r.sub", "r; DROP TABLE results", "r\n"):
            for fn in (
                job_filters.effective_failure_count_sql,
                lambda a: job_filters.reviewed_failure_count_sql("r.job_id", a),
                lambda a: job_filters.failure_history_mismatch_sql("r.job_id", a),
                lambda a: job_filters.build_test_result_predicate(
                    "passed", results_alias=a
                ),
                lambda a: job_filters.build_test_result_predicate(
                    "all", results_alias=a
                ),
                *[
                    lambda a, st=s: job_filters.build_review_status_predicate(
                        st, results_alias=a
                    )
                    for s in (
                        "",
                        "all",
                        "reviewed",
                        "not_reviewed",
                        "partially_reviewed",
                        "has_unreviewed",
                        "fully_reviewed",
                    )
                ],
            ):
                with pytest.raises(ValueError, match="Invalid SQL identifier"):
                    fn(bad_alias)

        assert job_filters.text_passed_count_sql(
            "result_json"
        ) and job_filters.text_passed_count_sql("r.result_json")

        async def _eval_cases() -> dict[str, int]:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                cases: list[tuple[str, str | bytes | None]] = [
                    ("pos-int", json.dumps({"passed_count": 4})),
                    ("zero-int", json.dumps({"passed_count": 0})),
                    ("neg-int", json.dumps({"passed_count": -3})),
                    ("pos-str", json.dumps({"passed_count": "  9 "})),
                    ("zero-str", json.dumps({"passed_count": "0"})),
                    ("neg-str", json.dumps({"passed_count": "-3"})),
                    ("alpha-str", json.dumps({"passed_count": "abc"})),
                    ("blank-str", json.dumps({"passed_count": "   "})),
                    ("missing-key", json.dumps({"failures": []})),
                    ("malformed-json", "{bad"),
                    ("json-array", "[1, 2]"),
                    ("json-scalar", "123"),
                    ("null-val", None),
                    ("blob-val", _make_blob({"passed_count": 99})),
                ]
                expr = job_filters.text_passed_count_sql("r.result_json")
                async with storage._connect_db() as db:
                    await db.executemany(
                        "INSERT INTO results (job_id, status, result_json) VALUES (?, 'completed', ?)",
                        cases,
                    )
                    await db.commit()
                    return {
                        r["job_id"]: r["pc"]
                        for r in await (
                            await db.execute(
                                f"SELECT r.job_id, {expr} AS pc FROM results r"
                            )
                        ).fetchall()
                    }

        got = asyncio.run(_eval_cases())
        expected = {**dict.fromkeys(got, 0), "pos-int": 4, "pos-str": 9}
        assert got == expected

    def test_test_result_and_review_status_predicates_join_promotion_and_dedup(
        self,
    ) -> None:
        v = job_filters.TEST_COUNTS_DENORM_VERSION
        assert v == 3 and storage._RESULTS_DENORM_VERSION == v
        assert (
            job_filters.build_test_result_predicate("") == ""
            and job_filters.build_test_result_predicate("all") == ""
        )
        assert (
            job_filters.build_review_status_predicate("") == ""
            and job_filters.build_review_status_predicate("all") == ""
        )

        hf_r = job_filters.build_test_result_predicate(
            "has_failures", results_alias="r"
        )
        assert "+r.status = 'completed'" not in hf_r and "r.failure_count > 0" in hf_r
        assert f"r.denorm_version < {v} AND typeof(r.result_json) = 'blob'" in hf_r
        assert "json_tree(r.result_json, '$.child_job_analyses')" in hf_r

        passed_rf = job_filters.build_test_result_predicate(
            "passed", results_alias="r_f"
        )
        assert (
            passed_rf.startswith("(+r_f.status = 'completed' AND (")
            and "r_f.failure_count = 0 AND r_f.passed_count > 0" in passed_rf
        )

        nf_r = job_filters.build_test_result_predicate("no_failures", results_alias="r")
        assert (
            nf_r.startswith("(+r.status = 'completed' AND (")
            and "r.failure_count = 0" in nf_r
            and f"r.denorm_version >= {v}" in nf_r
        )

        # reviewed does NOT promote results join
        assert (
            job_filters.compile_job_filter_sql(
                job_filters.JobFilters(review_status="reviewed"), **self._OPT_KW
            ).results_join
            == ""
        )
        assert (
            job_filters.compile_job_filter_sql(
                job_filters.JobFilters(review_status="reviewed"), **self._ISS_KW
            )
            .results_join.strip()
            .startswith("LEFT JOIN results r")
        )

        # Exact SQL shapes for progress predicates
        exp_hf = job_filters.build_test_result_predicate(
            "has_failures", results_alias="r_filter"
        )
        exp_rev = job_filters.reviewed_failure_count_sql("tc.job_id", "r_filter")
        exp_fail = job_filters.effective_failure_count_sql("r_filter")
        assert (
            job_filters.build_review_status_predicate(
                "partially_reviewed", job_id_col="tc.job_id", results_alias="r_filter"
            )
            == f"({exp_hf} AND {exp_rev} BETWEEN 1 AND ({exp_fail}) - 1)"
        )
        assert (
            job_filters.build_review_status_predicate(
                "has_unreviewed", job_id_col="tc.job_id", results_alias="r_filter"
            )
            == f"({exp_hf} AND {exp_rev} < {exp_fail})"
        )
        full_pred = job_filters.build_review_status_predicate(
            "fully_reviewed", job_id_col="tc.job_id", results_alias="r_filter"
        )
        assert (
            full_pred == f"({exp_hf} AND {exp_rev} >= MAX(1, COALESCE({exp_fail}, 0)))"
            and full_pred.count(exp_rev) == 1
        )

        # Failure-requiring review statuses promote joins and dedup has_failures (but not passed/no_failures)
        for status in (
            "not_reviewed",
            "partially_reviewed",
            "has_unreviewed",
            "fully_reviewed",
        ):
            assert (
                "JOIN results r_filter ON r_filter.job_id = tc.job_id"
                in job_filters.compile_job_filter_sql(
                    job_filters.JobFilters(review_status=f"  {status}  "),
                    **self._OPT_KW,
                ).results_join
            )
            assert (
                job_filters.compile_job_filter_sql(
                    job_filters.JobFilters(review_status=status), **self._ISS_KW
                )
                .results_join.strip()
                .startswith("JOIN results r")
            )
            deduped = job_filters.compile_job_filter_sql(
                job_filters.JobFilters(
                    review_status=f" {status} ", test_result=" has_failures "
                ),
                results_alias="r",
            )
            assert deduped.conditions == [
                job_filters.build_review_status_predicate(
                    status, job_id_col="r.job_id", results_alias="r"
                )
            ]
            for tr in ("passed", "no_failures"):
                assert (
                    len(
                        job_filters.compile_job_filter_sql(
                            job_filters.JobFilters(
                                review_status=status, test_result=tr
                            ),
                            results_alias="r",
                        ).conditions
                    )
                    == 2
                )

        all_compiled = job_filters.compile_job_filter_sql(
            job_filters.JobFilters(review_status=" all ", test_result=" all "),
            **self._OPT_KW,
        )
        assert all_compiled.results_join == "" and all_compiled.conditions == []


# ─── HTTP + DB Parity Tests across Dashboard, Reports, and Presets ──────────


@pytest.fixture
def seeded_client(temp_db_path: Path):
    """Seed realistic jobs, metadata, facets, overrides, reviews, and issues."""

    async def _seed() -> None:
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            rows = [
                (
                    "job-aws-ocs",
                    "mtv-aws-ocs",
                    "mtv",
                    "tier1",
                    "4.17",
                    ["aws", "ocs-rbd", "scheduled"],
                    "alice",
                    "analyzed",
                    "2026-03-10 12:00:00",
                    True,
                    "test_migrate_aws",
                ),
                (
                    "job-aws-io2",
                    "mtv-aws-io2",
                    "mtv",
                    "tier2",
                    "4.17",
                    ["aws", "io2-csi"],
                    "bob",
                    "analyzed",
                    "2026-03-10 15:30:00",
                    False,
                    "test_migrate_io2",
                ),
                (
                    "job-bm-ocs",
                    "cnv-bm-ocs",
                    "cnv",
                    "tier1",
                    "4.16",
                    ["bare-metal", "ocs-rbd", "nightly"],
                    "alice",
                    "submitted",
                    "2026-03-15 09:00:00",
                    True,
                    "test_network_bm",
                ),
            ]
            for (
                jid,
                jname,
                team,
                tier,
                ver,
                labels,
                sub,
                state,
                ts,
                reviewed,
                tname,
            ) in rows:
                await storage.save_result(
                    jid,
                    f"https://jenkins.example.com/job/{jname}/1/",
                    "completed",
                    {
                        "job_name": jname,
                        "build_number": 1,
                        "failures": [],
                        "request_params": {"submitted_by": sub},
                        "analysis_state": state,
                    },
                )
                await storage.set_job_metadata(
                    jname, team=team, tier=tier, version=ver, labels=labels
                )
                await storage.save_test_entries(
                    jid, [{"test_name": tname, "status": "failed"}]
                )
                async with storage._connect_db() as db:
                    await db.execute(
                        "UPDATE results SET created_at = ? WHERE job_id = ?", (ts, jid)
                    )
                    await _seed_review_bundle(
                        db,
                        jid,
                        jname,
                        tname,
                        created_at=ts,
                        add_review=reviewed,
                        add_override=reviewed,
                    )
                    await db.commit()
                await storage.add_comment(
                    jid,
                    tname,
                    f"GitHub Issue: [bug {jname}](https://github.com/org/repo/issues/1)",
                    username=sub,
                )
                async with storage._connect_db() as db:
                    await db.execute(
                        "UPDATE comments SET created_at = ? WHERE job_id = ?", (ts, jid)
                    )
                    await db.commit()

    asyncio.run(_seed())
    with _admin_client(temp_db_path) as client:
        facets_cfg = [
            {
                "id": "platform",
                "name": "Platform",
                "options": [
                    {"label": "AWS", "tags": ["aws"]},
                    {"label": "Bare metal", "tags": ["bare-metal"]},
                ],
            },
            {
                "id": "storage",
                "name": "Storage",
                "options": [
                    {"label": "OCS RBD", "tags": ["ocs-rbd"]},
                    {"label": "io2", "tags": ["io2-csi"]},
                ],
            },
        ]
        assert (
            client.put(
                "/api/admin/settings",
                json={"settings": {"tag_facets": json.dumps(facets_cfg)}},
            ).status_code
            == 200
        )
        yield client


class TestDashboardAndReportsParity:
    def test_dashboard_canonical_legacy_commas_date_and_metadata(
        self, seeded_client: TestClient, temp_db_path: Path
    ) -> None:
        canonical = seeded_client.get(
            "/api/dashboard/filtered",
            params=[
                ("team", "mtv"),
                ("team", "cnv"),
                ("label", "aws"),
                ("label", "bare-metal"),
                ("label", "ocs-rbd"),
                ("date_from", "2026-03-10"),
                ("date_to", "2026-03-15"),
                ("review_status", "all"),
            ],
        )
        legacy = seeded_client.get(
            "/api/dashboard/filtered",
            params=[
                ("team", "mtv"),
                ("team", "cnv"),
                ("tags", "aws,bare-metal,ocs-rbd"),
                ("from", "2026-03-10"),
                ("to", "2026-03-15"),
                ("review_status", ""),
            ],
        )
        assert (
            canonical.status_code == legacy.status_code == 200
            and canonical.json() == legacy.json()
        )
        assert {j["job_id"] for j in canonical.json()["jobs"]} == {
            "job-aws-ocs",
            "job-bm-ocs",
        }

        same_day = seeded_client.get(
            "/api/dashboard/filtered",
            params={"date_from": "2026-03-10", "date_to": "2026-03-10"},
        )
        assert {j["job_id"] for j in same_day.json()["jobs"]} == {
            "job-aws-ocs",
            "job-aws-io2",
        }

        meta = seeded_client.get(
            "/api/dashboard/filtered", params={"team": "mtv", "tier": "tier1"}
        ).json()["jobs"]
        assert (
            len(meta) == 1
            and meta[0]["job_id"] == "job-aws-ocs"
            and meta[0]["metadata"]["team"] == "mtv"
        )
        assert set(meta[0]["metadata"]["labels"]) == {"aws", "ocs-rbd", "scheduled"}

        async def _seed_comma() -> None:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.save_result(
                    "job-comma",
                    "https://jenkins.example.com/job/comma-job/1/",
                    "completed",
                    {"job_name": "comma-job", "build_number": 1, "failures": []},
                )
                await storage.set_job_metadata(
                    "comma-job", team="team,one", labels=["platform,aws"]
                )

        asyncio.run(_seed_comma())
        assert [
            j["job_id"]
            for j in seeded_client.get(
                "/api/dashboard/filtered",
                params={"team": "team,one", "label": "platform,aws"},
            ).json()["jobs"]
        ] == ["job-comma"]
        assert (
            len(
                seeded_client.get(
                    "/api/dashboard/filtered", params=[("label", ""), ("tags", "aws")]
                ).json()["jobs"]
            )
            == 4
        )
        assert (
            seeded_client.get(
                "/api/reports/totals", params=[("team", f"t{i}") for i in range(101)]
            ).status_code
            == 400
        )

    def test_reports_canonical_legacy_search_and_facet_parity(
        self, seeded_client: TestClient
    ) -> None:
        for path in (
            "/api/reports/totals",
            "/api/reports/classification-overrides",
            "/api/reports/issues-created",
        ):
            canonical = seeded_client.get(
                path,
                params=[
                    ("team", "mtv"),
                    ("team", "cnv"),
                    ("label", "aws"),
                    ("label", "bare-metal"),
                    ("label", "ocs-rbd"),
                    ("exclude_label", "nightly"),
                    ("date_from", "2026-03-01"),
                    ("date_to", "2026-03-31"),
                    ("review_status", "all"),
                    ("analysis_state", "all"),
                ],
            )
            legacy = seeded_client.get(
                path,
                params={
                    "team": "mtv,cnv",
                    "tags": "aws,bare-metal,ocs-rbd",
                    "exclude_tags": "nightly",
                    "from": "2026-03-01",
                    "to": "2026-03-31",
                },
            )
            assert (
                canonical.status_code == legacy.status_code == 200
                and canonical.json() == legacy.json()
            ), path

        totals = seeded_client.get(
            "/api/reports/totals",
            params=[
                ("label", "aws"),
                ("label", "bare-metal"),
                ("exclude_label", "nightly"),
            ],
        ).json()
        assert {j["job_id"] for j in totals["jobs"]} == {"job-aws-ocs", "job-aws-io2"}
        assert [
            j["job_id"]
            for j in seeded_client.get(
                "/api/reports/totals", params={"search": "cnv-bm"}
            ).json()["jobs"]
        ] == ["job-bm-ocs"]
        ov = seeded_client.get(
            "/api/reports/classification-overrides", params={"search": "cnv-bm"}
        ).json()
        assert [d["job_id"] for d in ov["details"]] == ["job-bm-ocs"] and ov[
            "total_reviewed"
        ] == 1
        assert [
            i["job_id"]
            for i in seeded_client.get(
                "/api/reports/issues-created", params={"search": "mtv-aws-io2"}
            ).json()["issues"]
        ] == ["job-aws-io2"]

        params = [("label", "aws"), ("label", "bare-metal"), ("label", "ocs-rbd")]
        dash_ids = {
            j["job_id"]
            for j in seeded_client.get("/api/dashboard/filtered", params=params).json()[
                "jobs"
            ]
        }
        rep_ids = {
            j["job_id"]
            for j in seeded_client.get("/api/reports/totals", params=params).json()[
                "jobs"
            ]
        }
        assert dash_ids == rep_ids == {"job-aws-ocs", "job-bm-ocs"}


class TestTestResultFilterHTTPParity:
    """End-to-end HTTP + SQLite tests for ``test_result`` across dashboard and reports."""

    def test_dashboard_and_reports_test_result_semantics_and_pre_limit_sql(
        self, temp_db_path: Path
    ) -> None:
        async def _seed() -> None:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                specs = [
                    (
                        "job-top-fail",
                        "svc-top-fail",
                        "2026-04-01 10:00:00",
                        {
                            "job_name": "svc-top-fail",
                            "build_number": 1,
                            "passed_count": 4,
                            "failures": [{"id": "f-top", "test_name": "test_top_fail"}],
                        },
                        True,
                    ),
                    (
                        "job-console-fail",
                        "svc-console-fail",
                        "2026-04-02 10:00:00",
                        {
                            "job_name": "svc-console-fail",
                            "build_number": 2,
                            "passed_count": 0,
                            "failures": [
                                {"id": "f-console", "test_name": "console_error"}
                            ],
                        },
                        False,
                    ),
                    (
                        "job-child-fail",
                        "svc-child-fail",
                        "2026-04-03 10:00:00",
                        {
                            "job_name": "svc-child-fail",
                            "build_number": 3,
                            "passed_count": 0,
                            "failures": [],
                            "child_job_analyses": [
                                {
                                    "id": "c-1",
                                    "failures": [
                                        {"id": "f-child", "test_name": "test_child"}
                                    ],
                                }
                            ],
                        },
                        False,
                    ),
                    (
                        "job-passed-only",
                        "svc-passed-only",
                        "2026-04-04 10:00:00",
                        {
                            "job_name": "svc-passed-only",
                            "build_number": 4,
                            "passed_count": 5,
                            "failures": [],
                        },
                        False,
                    ),
                    (
                        "job-zero-tests",
                        "svc-zero-tests",
                        "2026-04-05 10:00:00",
                        {
                            "job_name": "svc-zero-tests",
                            "build_number": 5,
                            "passed_count": 0,
                            "skipped_count": 3,
                            "failures": [],
                        },
                        False,
                    ),
                ]
                for jid, jname, ts, payload, has_te in specs:
                    await storage.save_result(
                        jid,
                        f"https://jenkins.example.com/job/{jname}/1/",
                        "completed",
                        payload,
                    )
                    if has_te:
                        await storage.save_test_entries(
                            jid, [{"test_name": "test_top_fail", "status": "failed"}]
                        )
                    async with storage._connect_db() as db:
                        await db.execute(
                            "UPDATE results SET created_at = ? WHERE job_id = ?",
                            (ts, jid),
                        )
                        await _seed_review_bundle(
                            db, jid, jname, f"t_{jid}", created_at=ts
                        )
                        await db.commit()
                    await storage.add_comment(
                        jid,
                        f"t_{jid}",
                        f"GitHub Issue: [bug {jid}](https://github.com/org/repo/issues/1)",
                        username="rev",
                    )

        asyncio.run(_seed())
        failing_ids = {"job-top-fail", "job-console-fail", "job-child-fail"}

        with _admin_client(temp_db_path) as client:
            # Pre-LIMIT SQL filtering: skips newer 0-failure jobs before applying limit=2
            hf_page = client.get(
                "/api/dashboard/filtered",
                params={"test_result": "has_failures", "limit": 2},
            )
            assert hf_page.status_code == 200 and hf_page.json()["total"] == 3
            assert [j["job_id"] for j in hf_page.json()["jobs"]] == [
                "job-child-fail",
                "job-console-fail",
            ]

            for mode, exp in (
                ("has_failures", failing_ids),
                ("passed", {"job-passed-only"}),
                ("no_failures", {"job-passed-only", "job-zero-tests"}),
                ("all", failing_ids | {"job-passed-only", "job-zero-tests"}),
            ):
                r = client.get("/api/dashboard/filtered", params={"test_result": mode})
                assert (
                    r.status_code == 200
                    and {j["job_id"] for j in r.json()["jobs"]} == exp
                )

            for path in (
                "/api/dashboard/filtered",
                "/api/reports/totals",
                "/api/reports/classification-overrides",
                "/api/reports/issues-created",
            ):
                assert (
                    client.get(path, params={"test_result": "bogus"}).status_code == 400
                )

            for path, key in (
                ("/api/reports/totals", "jobs"),
                ("/api/reports/classification-overrides", "details"),
                ("/api/reports/issues-created", "issues"),
            ):
                assert {
                    x["job_id"]
                    for x in client.get(
                        path, params={"test_result": "has_failures"}
                    ).json()[key]
                } == failing_ids, path
                assert {
                    x["job_id"]
                    for x in client.get(path, params={"test_result": "passed"}).json()[
                        key
                    ]
                } == {"job-passed-only"}, path

            # Zero writes during GET /api/dashboard/filtered
            async def _data_version() -> int:
                async with storage._connect_db() as db:
                    return (await (await db.execute("PRAGMA data_version")).fetchone())[
                        0
                    ]

            before = asyncio.run(_data_version())
            assert (
                client.get(
                    "/api/dashboard/filtered", params={"test_result": "has_failures"}
                ).status_code
                == 200
            )
            assert asyncio.run(_data_version()) == before

    def test_legacy_unbackfilled_rows_filtered_accurately_before_backfill(
        self, temp_db_path: Path
    ) -> None:
        """Before backfill runs, denorm_version=2 rows with 0/0 counts filter accurately."""
        import rootcoz.main as main_mod

        async def _seed_legacy() -> None:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                rows = [
                    (
                        "legacy-test-fail",
                        "svc-ltf",
                        "2026-04-01 10:00:00",
                        {
                            "job_name": "svc-ltf",
                            "build_number": 1,
                            "passed_count": 2,
                            "failures": [{"id": "f-1", "test_name": "test_boom"}],
                        },
                        [
                            {"test_name": "test_boom", "status": "failed"},
                            {"test_name": "test_ok", "status": "passed"},
                        ],
                        False,
                    ),
                    (
                        "legacy-console-fail",
                        "svc-lcf",
                        "2026-04-02 10:00:00",
                        {
                            "job_name": "svc-lcf",
                            "build_number": 2,
                            "passed_count": 0,
                            "failures": [{"id": "f-2", "test_name": "console_error"}],
                        },
                        [],
                        True,
                    ),
                    (
                        "legacy-passed-only",
                        "svc-lpo",
                        "2026-04-03 10:00:00",
                        {
                            "job_name": "svc-lpo",
                            "build_number": 3,
                            "passed_count": 3,
                            "failures": [],
                        },
                        [{"test_name": "test_green", "status": "passed"}],
                        False,
                    ),
                    (
                        "legacy-zero-tests",
                        "svc-lzt",
                        "2026-04-04 10:00:00",
                        {
                            "job_name": "svc-lzt",
                            "build_number": 4,
                            "passed_count": 0,
                            "skipped_count": 2,
                            "failures": [],
                        },
                        [{"test_name": "test_skip", "status": "skipped"}],
                        False,
                    ),
                ]
                for jid, jname, ts, payload, entries, add_fh in rows:
                    async with storage._connect_db() as db:
                        await _insert_raw_result(
                            db,
                            jid,
                            jname,
                            json.dumps(payload),
                            build_number=payload["build_number"],
                            created_at=ts,
                        )
                        if add_fh:
                            await _seed_review_bundle(
                                db, jid, jname, f"t_{jid}", created_at=ts
                            )
                        else:
                            await db.execute(
                                "INSERT INTO failure_reviews (job_id, test_name, reviewed, username, updated_at) VALUES (?, ?, 1, 'rev', ?)",
                                (jid, f"t_{jid}", ts),
                            )
                        await db.commit()
                    if entries:
                        await storage.save_test_entries(jid, entries)
                    await storage.add_comment(
                        jid,
                        f"t_{jid}",
                        f"GitHub Issue: [bug {jid}](https://github.com/org/repo/issues/1)",
                        username="rev",
                    )

        asyncio.run(_seed_legacy())

        async def _noop(*_a, **_kw) -> int:
            return 0

        with _admin_client(
            temp_db_path,
            extra_patches=(
                patch.object(main_mod, "backfill_results_denorm", _noop),
                patch.object(storage, "backfill_failure_history", _noop),
            ),
        ) as client:
            for mode, exp_ids in (
                ("has_failures", {"legacy-test-fail", "legacy-console-fail"}),
                ("passed", {"legacy-passed-only"}),
                ("no_failures", {"legacy-passed-only", "legacy-zero-tests"}),
            ):
                for path, key in (
                    ("/api/dashboard/filtered", "jobs"),
                    ("/api/reports/totals", "jobs"),
                    ("/api/reports/issues-created", "issues"),
                ):
                    r = client.get(path, params={"test_result": mode})
                    assert (
                        r.status_code == 200
                        and {x["job_id"] for x in r.json()[key]} == exp_ids
                    ), (path, mode)
                ov = client.get(
                    "/api/reports/classification-overrides",
                    params={"test_result": mode},
                ).json()
                assert ov["total_reviewed"] == len(exp_ids)
                assert {d["job_id"] for d in ov["details"]} == (
                    {"legacy-console-fail"} if mode == "has_failures" else set()
                )

        async def _verify_unbackfilled():
            with patch.object(storage, "DB_PATH", temp_db_path):
                async with storage._connect_db() as db:
                    states = [
                        tuple(r)
                        for r in await (
                            await db.execute(
                                "SELECT denorm_version, failure_count, passed_count FROM results"
                            )
                        ).fetchall()
                    ]
                    fh = [
                        r[0]
                        for r in await (
                            await db.execute("SELECT job_id FROM failure_history")
                        ).fetchall()
                    ]
                    return states, fh

        states, fh_jobs = asyncio.run(_verify_unbackfilled())
        assert (
            len(states) == 4
            and all(s == (2, 0, 0) for s in states)
            and fh_jobs == ["legacy-console-fail"]
        )

    def test_test_result_and_review_status_query_plans(
        self, temp_db_path: Path
    ) -> None:
        """EXPLAIN QUERY PLAN uses MULTI-INDEX OR / index lookups pre- and post-ANALYZE across test_result & review_status."""

        async def _check_plans() -> dict[tuple[str, str, str], list[str]]:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                blob = _make_blob({"job_name": "j", "failures": []})
                statuses = (
                    "completed",
                    "completed",
                    "completed",
                    "failed",
                    "aborted",
                    "running",
                    "pending",
                    "waiting",
                    "timeout",
                )
                async with storage._connect_db() as db:
                    for idx in range(500):
                        fc = 3 if idx % 12 == 0 else 0
                        pc = 5 if (fc == 0 and idx % 20 == 0) else 0
                        await _insert_raw_result(
                            db,
                            f"plan-job-{idx}",
                            f"j-{idx}",
                            blob,
                            status=statuses[idx % len(statuses)],
                            failure_count=fc,
                            passed_count=pc,
                            denorm_version=storage._RESULTS_DENORM_VERSION,
                        )
                        if fc:
                            await db.executemany(
                                "INSERT INTO failure_reviews (job_id, test_name, reviewed, username) VALUES (?, ?, 1, 'rev')",
                                [
                                    (f"plan-job-{idx}", f"test_f_{r}")
                                    for r in range((idx // 12) % 4)
                                ],
                            )
                    await _insert_raw_result(
                        db,
                        "plan-text-0",
                        "jt",
                        '{"failures": [{"test_name": "t1"}], "passed_count": 2}',
                        failure_count=1,
                        passed_count=2,
                        denorm_version=storage._RESULTS_DENORM_VERSION,
                    )
                    await _insert_raw_result(
                        db, "plan-pending-blob-0", "jp", blob, denorm_version=2
                    )
                    await db.commit()

                    predicates = {
                        **{
                            m: job_filters.build_test_result_predicate(m)
                            for m in ("has_failures", "passed", "no_failures")
                        },
                        **{
                            rs: job_filters.build_review_status_predicate(rs)
                            for rs in (
                                "not_reviewed",
                                "partially_reviewed",
                                "has_unreviewed",
                                "fully_reviewed",
                            )
                        },
                    }
                    plans: dict[tuple[str, str, str], list[str]] = {}
                    for stage in ("pre_analyze", "post_analyze"):
                        if stage == "post_analyze":
                            await db.execute("ANALYZE")
                        for name, pred in predicates.items():
                            for qkind, sql in (
                                (
                                    "count",
                                    f"EXPLAIN QUERY PLAN SELECT COUNT(*) FROM results r WHERE {pred}",
                                ),
                                (
                                    "page",
                                    f"EXPLAIN QUERY PLAN SELECT r.job_id FROM results r WHERE {pred} ORDER BY r.created_at DESC LIMIT 50",
                                ),
                            ):
                                plans[(stage, name, qkind)] = [
                                    r["detail"]
                                    for r in await (await db.execute(sql)).fetchall()
                                ]
                    return plans

        plans = asyncio.run(_check_plans())
        for stage in ("pre_analyze", "post_analyze"):
            for name in (
                "has_failures",
                "passed",
                "no_failures",
                "not_reviewed",
                "partially_reviewed",
                "has_unreviewed",
                "fully_reviewed",
            ):
                c_lines = plans[(stage, name, "count")]
                c_joined = "\n".join(c_lines)
                assert not any(line.strip() == "SCAN r" for line in c_lines), (
                    stage,
                    name,
                    c_joined,
                )
                assert (
                    "idx_results_status_created" not in c_joined
                    and "MULTI-INDEX OR" in c_joined
                ), (stage, name, c_joined)
                assert (
                    "idx_results_test_counts" in c_joined
                    and "idx_results_text_payload" in c_joined
                ), (stage, name, c_joined)
                if name != "no_failures":
                    assert "idx_results_denorm_pending_v3" in c_joined, (
                        stage,
                        name,
                        c_joined,
                    )
                if name not in ("has_failures", "passed", "no_failures"):
                    assert "sqlite_autoindex_failure_reviews_1" in c_joined, (
                        stage,
                        name,
                        c_joined,
                    )

                p_lines = plans[(stage, name, "page")]
                p_joined = "\n".join(p_lines)
                assert not any(line.strip() == "SCAN r" for line in p_lines), (
                    stage,
                    name,
                    p_joined,
                )
                if name in ("passed", "no_failures"):
                    assert "idx_results_status_created" not in p_joined, (
                        stage,
                        name,
                        p_joined,
                    )
                if name not in ("has_failures", "passed", "no_failures"):
                    assert "sqlite_autoindex_failure_reviews_1" in p_joined, (
                        stage,
                        name,
                        p_joined,
                    )
                assert (
                    "MULTI-INDEX OR" in p_joined
                    or "SCAN r USING INDEX idx_results_created_at" in p_joined
                ), (stage, name, p_joined)

    def test_text_row_stale_failure_history_mixed_version_and_legacy_passed_no_entries(
        self, temp_db_path: Path
    ) -> None:
        """TEXT rows trust result_json over stale columns/failure_history; malformed TEXT falls back to columns."""

        async def _query_modes() -> dict[str, set[str]]:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                pending_blob = _make_blob(
                    {
                        "job_name": "blob-pending",
                        "failures": [{"test_name": "t_blob_fail"}],
                    }
                )
                rows = [
                    (
                        "text-stale-fh",
                        json.dumps(
                            {
                                "failures": [],
                                "child_job_analyses": [],
                                "passed_count": 5,
                            }
                        ),
                        0,
                        0,
                        2,
                    ),
                    (
                        "mixed-now-failing",
                        json.dumps(
                            {"failures": [{"test_name": "new_fail"}], "passed_count": 5}
                        ),
                        0,
                        5,
                        3,
                    ),
                    (
                        "mixed-child-failing",
                        json.dumps(
                            {
                                "failures": [],
                                "passed_count": 3,
                                "child_job_analyses": [
                                    {
                                        "job_name": "c1",
                                        "failures": [],
                                        "failed_children": [
                                            {
                                                "job_name": "gc",
                                                "failures": [{"test_name": "nf"}],
                                            }
                                        ],
                                    }
                                ],
                            }
                        ),
                        0,
                        3,
                        3,
                    ),
                    (
                        "mixed-now-passing",
                        json.dumps({"failures": [], "passed_count": 4}),
                        2,
                        0,
                        3,
                    ),
                    (
                        "legacy-v0-passed-no-entries",
                        json.dumps({"failures": [], "passed_count": 7}),
                        0,
                        0,
                        0,
                    ),
                    (
                        "legacy-v0-passed-str",
                        json.dumps({"failures": [], "passed_count": "7"}),
                        0,
                        0,
                        0,
                    ),
                    ("text-omitted-keys", json.dumps({"passed_count": 6}), 0, 0, 0),
                    ("malformed-text-fail", "{not-json", 1, 0, 3),
                    ("pending-blob-fail", pending_blob, 0, 0, 2),
                ]
                async with storage._connect_db() as db:
                    for jid, payload, fc, pc, dv in rows:
                        await _insert_raw_result(
                            db,
                            jid,
                            jid,
                            payload,
                            failure_count=fc,
                            passed_count=pc,
                            denorm_version=dv,
                        )
                    await db.execute(
                        "INSERT INTO failure_history (job_id, job_name, build_number, test_name) VALUES ('text-stale-fh', 'j', 1, 'old_resolved_test')"
                    )
                    await db.execute(
                        "INSERT INTO test_entries (job_id, test_name, status) VALUES ('pending-blob-fail', 't_blob_fail', 'failed')"
                    )
                    await db.commit()
                    return {
                        mode: {
                            r["job_id"]
                            for r in await (
                                await db.execute(
                                    f"SELECT r.job_id FROM results r WHERE {job_filters.build_test_result_predicate(mode)}"
                                )
                            ).fetchall()
                        }
                        for mode in ("has_failures", "passed", "no_failures")
                    }

        matched = asyncio.run(_query_modes())
        assert matched["has_failures"] == {
            "mixed-now-failing",
            "mixed-child-failing",
            "malformed-text-fail",
            "pending-blob-fail",
        }
        exp_pass = {
            "text-stale-fh",
            "mixed-now-passing",
            "legacy-v0-passed-no-entries",
            "legacy-v0-passed-str",
            "text-omitted-keys",
        }
        assert matched["passed"] == exp_pass and matched["no_failures"] == exp_pass

    def test_test_result_non_completed_exclusion_and_dashboard_reports_parity(
        self, temp_db_path: Path
    ) -> None:
        """Issue #688: passed & no_failures exclude all 6 non-completed statuses across Dashboard and Reports."""

        async def _seed() -> None:
            jobs = [
                (
                    "completed-passed",
                    "completed",
                    {
                        "job_name": "j-cp",
                        "build_number": 1,
                        "failures": [],
                        "passed_count": 3,
                    },
                ),
                (
                    "completed-zero",
                    "completed",
                    {
                        "job_name": "j-cz",
                        "build_number": 2,
                        "failures": [],
                        "passed_count": 0,
                    },
                ),
                (
                    "completed-fail",
                    "completed",
                    {
                        "job_name": "j-cf",
                        "build_number": 3,
                        "failures": [{"test_name": "t1"}],
                        "passed_count": 1,
                    },
                ),
                (
                    "failed-zero-err",
                    "failed",
                    {
                        "job_name": "j-fz",
                        "build_number": 4,
                        "error": "Jenkins unreachable",
                    },
                ),
                (
                    "failed-with-fail",
                    "failed",
                    {
                        "job_name": "j-ff",
                        "build_number": 5,
                        "failures": [{"test_name": "t2"}],
                    },
                ),
                ("aborted-zero", "aborted", {"job_name": "j-ab", "build_number": 6}),
                (
                    "running-passed",
                    "running",
                    {
                        "job_name": "j-rn",
                        "build_number": 7,
                        "failures": [],
                        "passed_count": 2,
                    },
                ),
                ("pending-zero", "pending", {"job_name": "j-pn", "build_number": 8}),
                ("waiting-zero", "waiting", {"job_name": "j-wt", "build_number": 9}),
                ("timeout-zero", "timeout", {"job_name": "j-to", "build_number": 10}),
            ]
            for jid, st, payload in jobs:
                await storage.save_result(jid, status=st, result=payload)
                await storage.add_comment(
                    jid,
                    "test_x",
                    f"GitHub Issue: [bug](https://github.com/org/repo/issues/{payload['build_number']})",
                    username="tester",
                )
            async with storage._connect_db() as db:
                await db.execute(
                    "INSERT INTO test_entries (job_id, test_name, status) VALUES ('failed-zero-err', 'stale_test', 'failed')"
                )
                for jid, _st, payload in jobs:
                    await _seed_review_bundle(
                        db,
                        jid,
                        payload["job_name"],
                        "test_x",
                        build_number=payload["build_number"],
                        child_job_name="",
                        child_build_number=0,
                    )
                await db.commit()

        with _admin_client(temp_db_path) as client:
            asyncio.run(_seed())
            for path, key in (
                ("/api/dashboard/filtered", "jobs"),
                ("/api/reports/totals", "jobs"),
                ("/api/reports/classification-overrides", "details"),
                ("/api/reports/issues-created", "issues"),
            ):
                assert {
                    x["job_id"]
                    for x in client.get(
                        path, params={"test_result": "no_failures"}
                    ).json()[key]
                } == {"completed-passed", "completed-zero"}, path
                assert {
                    x["job_id"]
                    for x in client.get(path, params={"test_result": "passed"}).json()[
                        key
                    ]
                } == {"completed-passed"}, path
            assert {
                j["job_id"]
                for j in client.get(
                    "/api/dashboard/filtered", params={"test_result": "has_failures"}
                ).json()["jobs"]
            } == {"completed-fail", "failed-with-fail"}
            contradiction = client.get(
                "/api/dashboard/filtered",
                params={"status": "failed", "test_result": "no_failures"},
            ).json()
            assert contradiction["total"] == 0 and contradiction["jobs"] == []


class TestReviewStatusFiltering:
    """Issues #695 & #746: not_reviewed, progress statuses, scoping, stale history, and perf."""

    def test_review_status_not_reviewed_excludes_zero_failure_jobs(
        self, temp_db_path: Path
    ) -> None:
        """review_status=not_reviewed excludes all 0-failure runs across Dashboard and Reports."""

        async def _seed() -> None:
            for jid, st, payload in (
                (
                    "all-passed-skipped",
                    "completed",
                    {
                        "job_name": "j-aps",
                        "build_number": 1,
                        "passed_count": 5,
                        "skipped_count": 2,
                        "failures": [],
                    },
                ),
                (
                    "skipped-only",
                    "completed",
                    {
                        "job_name": "j-so",
                        "build_number": 2,
                        "passed_count": 0,
                        "skipped_count": 4,
                        "failures": [],
                    },
                ),
                (
                    "zero-tests",
                    "completed",
                    {
                        "job_name": "j-zt",
                        "build_number": 3,
                        "passed_count": 0,
                        "skipped_count": 0,
                        "failures": [],
                    },
                ),
                (
                    "unreviewed-top-fail",
                    "completed",
                    {
                        "job_name": "j-utf",
                        "build_number": 7,
                        "passed_count": 3,
                        "failures": [{"test_name": "test_top"}],
                    },
                ),
                (
                    "unreviewed-child-fail",
                    "completed",
                    {
                        "job_name": "j-ucf",
                        "build_number": 8,
                        "failures": [],
                        "child_job_analyses": [
                            {
                                "job_name": "c1",
                                "failures": [],
                                "failed_children": [
                                    {
                                        "job_name": "gc1",
                                        "failures": [{"test_name": "test_nested"}],
                                    }
                                ],
                            }
                        ],
                    },
                ),
                (
                    "failed-with-fail",
                    "failed",
                    {
                        "job_name": "j-fwf",
                        "build_number": 9,
                        "failures": [{"test_name": "test_failed_run"}],
                    },
                ),
                (
                    "submitted-with-fail",
                    "completed",
                    {
                        "job_name": "j-swf",
                        "build_number": 10,
                        "analysis_state": "submitted",
                        "failures": [{"test_name": "test_sub"}],
                    },
                ),
                (
                    "reviewed-fail",
                    "completed",
                    {
                        "job_name": "j-rf",
                        "build_number": 11,
                        "failures": [{"test_name": "test_rev"}],
                    },
                ),
                (
                    "unmarked-fail",
                    "completed",
                    {
                        "job_name": "j-uf",
                        "build_number": 12,
                        "failures": [{"test_name": "test_unm"}],
                    },
                ),
            ):
                await storage.save_result(jid, status=st, result=payload)
            for jid, n in (("all-passed-skipped", 1), ("unreviewed-top-fail", 7)):
                await storage.add_comment(
                    jid,
                    "t",
                    f"GitHub Issue [GH-{n}]: [Note](https://github.com/org/repo/issues/{n})",
                    username="creator",
                )

            async with storage._connect_db() as db:
                for jid, st in (
                    ("null-pending", "pending"),
                    ("null-running", "running"),
                    ("null-failed", "failed"),
                ):
                    await _insert_raw_result(
                        db,
                        jid,
                        f"j-{jid}",
                        None,
                        status=st,
                        denorm_version=storage._RESULTS_DENORM_VERSION,
                    )
                await db.execute(
                    "INSERT INTO failure_reviews (job_id, test_name, reviewed, username) VALUES ('reviewed-fail', 'test_rev', 1, 'reviewer')"
                )
                await db.execute(
                    "INSERT INTO failure_reviews (job_id, test_name, reviewed, username) VALUES ('unmarked-fail', 'test_unm', 0, 'reviewer')"
                )
                await _insert_raw_result(
                    db,
                    "text-zero-stale-fh",
                    "j-tz",
                    json.dumps(
                        {
                            "job_name": "j-tz",
                            "failures": [],
                            "child_job_analyses": [],
                            "passed_count": 3,
                        }
                    ),
                )
                await db.execute(
                    "INSERT INTO failure_history (job_id, job_name, build_number, test_name) VALUES ('text-zero-stale-fh', 'j-tz', 13, 'stale_old_test')"
                )
                await _insert_raw_result(
                    db,
                    "pending-v2-blob-fail",
                    "j-v2f",
                    _make_blob(
                        {"job_name": "j-v2f", "failures": [{"test_name": "t_v2f"}]}
                    ),
                )
                await db.execute(
                    "INSERT INTO test_entries (job_id, test_name, status) VALUES ('pending-v2-blob-fail', 't_v2f', 'failed')"
                )
                await _insert_raw_result(
                    db,
                    "pending-v2-blob-pass",
                    "j-v2p",
                    _make_blob(
                        {"job_name": "j-v2p", "passed_count": 4, "failures": []}
                    ),
                )
                await db.execute(
                    "INSERT INTO test_entries (job_id, test_name, status) VALUES ('pending-v2-blob-pass', 't_v2p', 'passed')"
                )
                await db.commit()

        with _admin_client(temp_db_path) as client:
            asyncio.run(_seed())
            exp_nr = {
                "unreviewed-top-fail",
                "unreviewed-child-fail",
                "failed-with-fail",
                "submitted-with-fail",
                "unmarked-fail",
                "pending-v2-blob-fail",
            }
            for params, exp in (
                ({"review_status": "not_reviewed"}, exp_nr),
                (
                    {"review_status": "not_reviewed", "test_result": "has_failures"},
                    exp_nr,
                ),
                ({"review_status": "not_reviewed", "test_result": "passed"}, set()),
                (
                    {"review_status": "not_reviewed", "test_result": "no_failures"},
                    set(),
                ),
                ({"review_status": "reviewed"}, {"reviewed-fail"}),
            ):
                r = client.get("/api/dashboard/filtered", params=params)
                assert (
                    r.status_code == 200
                    and r.json()["total"] == len(exp)
                    and {j["job_id"] for j in r.json()["jobs"]} == exp
                ), params

            assert (
                client.get(
                    "/api/dashboard/filtered", params={"review_status": "all"}
                ).json()["total"]
                == 15
            )
            assert (
                client.get(
                    "/api/dashboard/filtered", params={"review_status": "bogus"}
                ).status_code
                == 400
            )
            rep_t = client.get(
                "/api/reports/totals",
                params=[
                    ("review_status", "not_reviewed"),
                    ("status", "completed"),
                    ("status", "failed"),
                ],
            )
            assert {j["job_id"] for j in rep_t.json()["jobs"]} == exp_nr
            assert (
                client.get(
                    "/api/reports/classification-overrides",
                    params={"review_status": "not_reviewed"},
                ).json()["details"]
                == []
            )
            assert [
                i["job_id"]
                for i in client.get(
                    "/api/reports/issues-created",
                    params={"review_status": "not_reviewed"},
                ).json()["issues"]
            ] == ["unreviewed-top-fail"]

    def test_review_status_progress_e2e_all_row_classes_and_reports_parity(
        self, temp_db_path: Path
    ) -> None:
        """partially_reviewed, has_unreviewed, and fully_reviewed across v3 BLOB, v2 BLOB, TEXT, Dashboard & Reports."""
        v3 = {
            "v3-zero-fail": {
                "job_name": "j-v3-z",
                "build_number": 1,
                "passed_count": 5,
                "failures": [],
                "pad": _PAD,
            },
            "v3-zero-stray": {
                "job_name": "j-v3-zs",
                "build_number": 2,
                "passed_count": 4,
                "failures": [],
                "pad": _PAD,
            },
            "v3-f3-r0": {
                "job_name": "j-v3-30",
                "build_number": 3,
                "failures": [
                    {"test_name": "t1"},
                    {"test_name": "t2"},
                    {"test_name": "t3"},
                ],
                "pad": _PAD,
            },
            "v3-f3-r1": {
                "job_name": "j-v3-31",
                "build_number": 4,
                "failures": [
                    {"test_name": "t1"},
                    {"test_name": "t2"},
                    {"test_name": "t3"},
                ],
                "pad": _PAD,
            },
            "v3-f3-r2": {
                "job_name": "j-v3-32",
                "build_number": 5,
                "failures": [
                    {"test_name": "t1"},
                    {"test_name": "t2"},
                    {"test_name": "t3"},
                ],
                "pad": _PAD,
            },
            "v3-f3-r3": {
                "job_name": "j-v3-33",
                "build_number": 6,
                "failures": [
                    {"test_name": "t1"},
                    {"test_name": "t2"},
                    {"test_name": "t3"},
                ],
                "pad": _PAD,
            },
            "v3-f2-over": {
                "job_name": "j-v3-ov",
                "build_number": 7,
                "failures": [{"test_name": "t1"}, {"test_name": "t2"}],
                "pad": _PAD,
            },
            "v3-f1-r1": {
                "job_name": "j-v3-11",
                "build_number": 8,
                "failures": [{"test_name": "t1"}],
                "pad": _PAD,
            },
            "v3-f1-unm": {
                "job_name": "j-v3-1u",
                "build_number": 9,
                "failures": [{"test_name": "t1"}],
                "pad": _PAD,
            },
        }
        v2 = {
            "v2-fh-partial": {
                "job_name": "j-v2-fhp",
                "build_number": 10,
                "failures": [{"test_name": "t_test"}, {"test_name": "console_err"}],
                "child_job_analyses": [
                    {"job_name": "child-1", "failures": [{"test_name": "child_fail"}]}
                ],
            },
            "v2-fh-full": {
                "job_name": "j-v2-fhf",
                "build_number": 11,
                "failures": [{"test_name": "t1"}, {"test_name": "console_err"}],
            },
            "v2-te-partial": {
                "job_name": "j-v2-tep",
                "build_number": 12,
                "analysis_state": "submitted",
                "failures": [{"test_name": "t1"}, {"test_name": "t2"}],
            },
            "v2-te-full": {
                "job_name": "j-v2-tef",
                "build_number": 13,
                "analysis_state": "submitted",
                "failures": [{"test_name": "t1"}, {"test_name": "t2"}],
            },
        }
        text_p = {
            "text-top-partial": {
                "job_name": "j-tx-top",
                "build_number": 14,
                "failures": [
                    {"test_name": "t1"},
                    {"test_name": "t2"},
                    {"test_name": "t3"},
                ],
            },
            "text-child-only-partial": {
                "job_name": "j-tx-co",
                "build_number": 15,
                "child_job_analyses": [
                    {
                        "job_name": "child-a",
                        "failures": [{"test_name": "c1"}, {"test_name": "c2"}],
                    }
                ],
            },
            "text-nested-partial": {
                "job_name": "j-tx-np",
                "build_number": 16,
                "failures": [{"test_name": "top1"}],
                "child_job_analyses": [
                    {
                        "job_name": "cb",
                        "failures": [],
                        "failed_children": [
                            {
                                "job_name": "gcb",
                                "failures": [
                                    {"test_name": "gc1"},
                                    {"test_name": "gc2"},
                                ],
                            }
                        ],
                    }
                ],
            },
            "text-nested-full": {
                "job_name": "j-tx-nf",
                "build_number": 17,
                "failures": [{"test_name": "top1"}],
                "child_job_analyses": [
                    {
                        "job_name": "cc",
                        "failures": [],
                        "failed_children": [
                            {
                                "job_name": "gcc",
                                "failures": [
                                    {"test_name": "gc1"},
                                    {"test_name": "gc2"},
                                ],
                            }
                        ],
                    }
                ],
            },
        }
        all_p = {**v3, **v2, **text_p}

        async def _seed() -> dict[str, int]:
            for jid, p in v3.items():
                await storage.save_result(jid, status="completed", result=p)
                await storage.populate_failure_history(jid, p)
            async with storage._connect_db() as db:
                for jid, p in v2.items():
                    await _insert_raw_result(db, jid, p["job_name"], _make_blob(p))
                await db.executemany(
                    "INSERT INTO failure_history (job_id, job_name, build_number, test_name, child_job_name, child_build_number) VALUES (?, ?, ?, ?, ?, 0)",
                    [
                        ("v2-fh-partial", "j-v2-fhp", 10, "t_test", ""),
                        ("v2-fh-partial", "j-v2-fhp", 10, "console_err", ""),
                        ("v2-fh-partial", "j-v2-fhp", 10, "child_fail", "child-1"),
                        ("v2-fh-full", "j-v2-fhf", 11, "t1", ""),
                        ("v2-fh-full", "j-v2-fhf", 11, "console_err", ""),
                    ],
                )
                await db.executemany(
                    "INSERT INTO test_entries (job_id, test_name, status) VALUES (?, ?, 'failed')",
                    [
                        ("v2-fh-partial", "t_test"),
                        ("v2-te-partial", "t1"),
                        ("v2-te-partial", "t2"),
                        ("v2-te-full", "t1"),
                        ("v2-te-full", "t2"),
                    ],
                )
                for jid, p in text_p.items():
                    await _insert_raw_result(db, jid, p["job_name"], json.dumps(p))
                await db.executemany(
                    "INSERT INTO failure_reviews (job_id, test_name, child_job_name, child_build_number, reviewed, username) VALUES (?, ?, ?, ?, ?, 'reviewer')",
                    [
                        ("v3-zero-stray", "stray", "", 0, 1),
                        ("v3-f3-r1", "t1", "", 0, 1),
                        ("v3-f3-r2", "t1", "", 0, 1),
                        ("v3-f3-r2", "t2", "", 0, 1),
                        ("v3-f3-r3", "t1", "", 0, 1),
                        ("v3-f3-r3", "t2", "", 0, 1),
                        ("v3-f3-r3", "t3", "", 0, 1),
                        ("v3-f2-over", "t1", "", 0, 1),
                        ("v3-f2-over", "t2", "", 0, 1),
                        ("v3-f2-over", "t3_extra", "", 0, 1),
                        ("v3-f1-r1", "t1", "", 0, 1),
                        ("v3-f1-unm", "t1", "", 0, 0),
                        ("v2-fh-partial", "t_test", "", 0, 1),
                        ("v2-fh-full", "t1", "", 0, 1),
                        ("v2-fh-full", "console_err", "", 0, 1),
                        ("v2-te-partial", "t1", "", 0, 1),
                        ("v2-te-full", "t1", "", 0, 1),
                        ("v2-te-full", "t2", "", 0, 1),
                        ("text-top-partial", "t1", "", 0, 1),
                        ("text-child-only-partial", "c1", "child-a", 0, 1),
                        ("text-nested-partial", "top1", "", 0, 1),
                        ("text-nested-partial", "gc1", "gcb", 0, 1),
                        ("text-nested-full", "top1", "", 0, 1),
                        ("text-nested-full", "gc1", "gcc", 0, 1),
                        ("text-nested-full", "gc2", "gcc", 0, 1),
                    ],
                )
                await db.executemany(
                    "INSERT INTO test_classifications (test_name, job_name, classification, original_classification, created_by, job_id, visible) VALUES ('t1', '', 'PRODUCT BUG', 'CODE ISSUE', 'reviewer', ?, 1)",
                    [(jid,) for jid in all_p],
                )
                await db.commit()
                for jid, p in all_p.items():
                    await storage.add_comment(
                        jid,
                        "t1",
                        f"GitHub Issue [GH-{p['build_number']}]: [Bug](https://github.com/org/repo/issues/{p['build_number']})",
                        username="creator",
                    )
                fail_expr = job_filters.effective_failure_count_sql("r")
                return {
                    r["job_id"]: r["fc"]
                    for r in await (
                        await db.execute(
                            f"SELECT r.job_id, {fail_expr} AS fc FROM results r"
                        )
                    ).fetchall()
                }

        with _admin_client(temp_db_path) as client:
            sql_counts = asyncio.run(_seed())
            for jid, p in all_p.items():
                assert sql_counts[jid] == storage.count_all_failures(p), jid

            exp_nr = {"v3-f3-r0", "v3-f1-unm"}
            exp_part = {
                "v3-f3-r1",
                "v3-f3-r2",
                "v2-fh-partial",
                "v2-te-partial",
                "text-top-partial",
                "text-child-only-partial",
                "text-nested-partial",
            }
            exp_full = {
                "v3-f3-r3",
                "v3-f2-over",
                "v3-f1-r1",
                "v2-fh-full",
                "v2-te-full",
                "text-nested-full",
            }
            assert (
                not (exp_nr & exp_part)
                and not (exp_nr & exp_full)
                and not (exp_part & exp_full)
            )

            for st, exp_ids in (
                ("all", set(all_p)),
                ("reviewed", exp_part | exp_full | {"v3-zero-stray"}),
                ("not_reviewed", exp_nr),
                ("partially_reviewed", exp_part),
                ("has_unreviewed", exp_nr | exp_part),
                ("fully_reviewed", exp_full),
            ):
                for path, key in (
                    ("/api/dashboard/filtered", "jobs"),
                    ("/api/reports/totals", "jobs"),
                    ("/api/reports/issues-created", "issues"),
                ):
                    r = client.get(path, params={"review_status": st})
                    assert (
                        r.status_code == 200
                        and {x["job_id"] for x in r.json()[key]} == exp_ids
                    ), (path, st)
            assert (
                client.get(
                    "/api/dashboard/filtered", params={"review_status": "bogus"}
                ).status_code
                == 400
            )

    def test_review_status_scoping_stale_reviews_and_duplicate_occurrences(
        self, temp_db_path: Path
    ) -> None:
        """Stale reviews after re-analysis, child scoping, blank username, and repeated occurrences."""

        async def _check() -> dict[str, set[str]]:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()

                def child_p(bn: int) -> dict[str, Any]:
                    return {
                        "job_name": f"child-{bn}",
                        "build_number": bn,
                        "failures": [],
                        "child_job_analyses": [
                            {
                                "job_name": "child-a",
                                "build_number": 5,
                                "failures": [{"test_name": "c1"}],
                            }
                        ],
                        "pad": _PAD,
                    }

                for jid, p, pop_fh in (
                    (
                        "stale-blob-0of1",
                        {
                            "job_name": "sb0",
                            "build_number": 1,
                            "failures": [{"test_name": "t2"}],
                            "pad": _PAD,
                        },
                        True,
                    ),
                    (
                        "stale-blob-1of2",
                        {
                            "job_name": "sb1",
                            "build_number": 2,
                            "failures": [{"test_name": "t1"}, {"test_name": "t2"}],
                            "pad": _PAD,
                        },
                        True,
                    ),
                    (
                        "stale-submitted-te",
                        {
                            "job_name": "sst",
                            "build_number": 3,
                            "analysis_state": "submitted",
                            "failures": [{"test_name": "t_curr"}],
                            "pad": _PAD,
                        },
                        False,
                    ),
                    (
                        "dup-blob-full",
                        {
                            "job_name": "dbf",
                            "build_number": 5,
                            "failures": [
                                {"test_name": "t_dup"},
                                {"test_name": "t_dup"},
                            ],
                            "pad": _PAD,
                        },
                        True,
                    ),
                    ("child-wrong-scope", child_p(7), True),
                    ("child-wrong-bn", child_p(8), True),
                    ("child-wildcard-full", child_p(9), True),
                    ("child-exact-full", child_p(10), True),
                    (
                        "blank-username",
                        {
                            "job_name": "bu",
                            "build_number": 11,
                            "failures": [{"test_name": "t1"}],
                            "pad": _PAD,
                        },
                        True,
                    ),
                ):
                    await storage.save_result(jid, status="completed", result=p)
                    if pop_fh:
                        await storage.populate_failure_history(jid, p)

                async with storage._connect_db() as db:
                    await db.execute(
                        "INSERT INTO test_entries (job_id, test_name, status) VALUES ('stale-submitted-te', 't_curr', 'failed')"
                    )
                    await _insert_raw_result(
                        db,
                        "stale-text-0of1",
                        "st0",
                        json.dumps(
                            {"job_name": "st0", "failures": [{"test_name": "t_new"}]}
                        ),
                    )
                    await _insert_raw_result(
                        db,
                        "dup-text-full",
                        "dtf",
                        json.dumps(
                            {
                                "job_name": "dtf",
                                "failures": [
                                    {"test_name": "t_dup"},
                                    {"test_name": "t_dup"},
                                ],
                            }
                        ),
                    )
                    await db.executemany(
                        "INSERT INTO failure_reviews (job_id, test_name, child_job_name, child_build_number, reviewed, username) VALUES (?, ?, ?, ?, 1, ?)",
                        [
                            ("stale-blob-0of1", "t1", "", 0, "alice"),
                            ("stale-blob-1of2", "t1", "", 0, "alice"),
                            ("stale-blob-1of2", "t_old", "", 0, "alice"),
                            ("stale-submitted-te", "t_old", "", 0, "alice"),
                            ("stale-text-0of1", "t_old", "", 0, "alice"),
                            ("dup-blob-full", "t_dup", "", 0, "alice"),
                            ("dup-text-full", "t_dup", "", 0, "alice"),
                            ("child-wrong-scope", "c1", "", 0, "alice"),
                            ("child-wrong-bn", "c1", "child-a", 99, "alice"),
                            ("child-wildcard-full", "c1", "child-a", 0, "alice"),
                            ("child-exact-full", "c1", "child-a", 5, "alice"),
                            ("blank-username", "t1", "", 0, ""),
                        ],
                    )
                    await db.commit()
                return await _dashboard_review_buckets()

        got = asyncio.run(_check())
        assert got["partially_reviewed"] == {"stale-blob-1of2"}
        assert got["fully_reviewed"] == {
            "dup-blob-full",
            "dup-text-full",
            "child-wildcard-full",
            "child-exact-full",
        }
        assert got["has_unreviewed"] == {
            "stale-blob-0of1",
            "stale-blob-1of2",
            "stale-submitted-te",
            "stale-text-0of1",
            "child-wrong-scope",
            "child-wrong-bn",
            "blank-username",
        }
        assert not (got["has_unreviewed"] & got["fully_reviewed"])

    def test_stale_failure_history_and_child_scope_swaps_stay_in_triage(
        self, temp_db_path: Path
    ) -> None:
        """Stale failure_history (replaced/mixed/multiplicity/child-swap) never hides unreviewed runs."""
        from rootcoz import main as main_mod

        async def _check():
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                payloads = {
                    "stale-replaced": {
                        "job_name": "sr",
                        "build_number": 1,
                        "failures": [{"test_name": "t2"}],
                        "pad": _PAD,
                    },
                    "stale-mixed": {
                        "job_name": "sm",
                        "build_number": 2,
                        "failures": [
                            {"test_name": "t3"},
                            {"test_name": "Console failure"},
                        ],
                        "pad": _PAD,
                    },
                    "stale-mult": {
                        "job_name": "smu",
                        "build_number": 3,
                        "failures": [
                            {"test_name": "t1"},
                            {"test_name": "t2"},
                            {"test_name": "t2"},
                        ],
                        "pad": _PAD,
                    },
                    "stale-zero": {
                        "job_name": "sz",
                        "build_number": 4,
                        "failures": [],
                        "pad": _PAD,
                    },
                    "fresh-mixed": {
                        "job_name": "fm",
                        "build_number": 5,
                        "failures": [
                            {"test_name": "t1"},
                            {"test_name": "Console failure"},
                        ],
                        "pad": _PAD,
                    },
                    "stale-child-swap": {
                        "job_name": "scs",
                        "build_number": 6,
                        "failures": [],
                        "child_job_analyses": [
                            {
                                "job_name": "child-b",
                                "build_number": 20,
                                "failures": [{"test_name": "t_new_b"}],
                            }
                        ],
                        "pad": _PAD,
                    },
                    "stale-child-to-top": {
                        "job_name": "sct",
                        "build_number": 7,
                        "failures": [{"test_name": "t_new_top"}],
                        "pad": _PAD,
                    },
                    "stale-leaf-swap": {
                        "job_name": "sls",
                        "build_number": 8,
                        "failures": [],
                        "child_job_analyses": [
                            {
                                "job_name": "mid-job",
                                "build_number": 10,
                                "failures": [],
                                "failed_children": [
                                    {
                                        "job_name": "leaf-new",
                                        "build_number": 30,
                                        "failures": [{"test_name": "t_leaf_new"}],
                                    }
                                ],
                            }
                        ],
                        "pad": _PAD,
                    },
                }
                for jid, p in payloads.items():
                    await storage.save_result(jid, status="completed", result=p)
                await storage.populate_failure_history(
                    "fresh-mixed", payloads["fresh-mixed"]
                )

                # Atomic write-side guard: same child job name, new build number (10 -> 11)
                old_same = {
                    "job_name": "pscb",
                    "build_number": 9,
                    "failures": [],
                    "child_job_analyses": [
                        {
                            "job_name": "child-a",
                            "build_number": 10,
                            "failures": [{"test_name": "t_old_a10"}],
                        }
                    ],
                    "pad": _PAD,
                }
                new_same = {
                    "job_name": "pscb",
                    "build_number": 9,
                    "failures": [],
                    "child_job_analyses": [
                        {
                            "job_name": "child-a",
                            "build_number": 11,
                            "failures": [{"test_name": "t_new_a11"}],
                        }
                    ],
                    "pad": _PAD,
                }
                await storage.save_result(
                    "atomic-child", status="completed", result=old_same
                )
                await storage.populate_failure_history("atomic-child", old_same)
                with patch.object(
                    main_mod,
                    "populate_failure_history",
                    side_effect=RuntimeError("boom"),
                ):
                    assert (
                        await main_mod._try_populate_failure_history(
                            "atomic-child", new_same
                        )
                        is False
                    )
                await storage.replace_job_test_entries(
                    "atomic-child",
                    [],
                    [
                        (
                            "child-a",
                            11,
                            [
                                {
                                    "test_name": "t_new_a11",
                                    "duration": 1.0,
                                    "status": "failed",
                                }
                            ],
                        )
                    ],
                )
                await storage.update_status(
                    "atomic-child", "completed", new_same, sync_failure_history=True
                )

                async with storage._connect_db() as db:
                    synced_child = [
                        tuple(r)
                        for r in await (
                            await db.execute(
                                "SELECT test_name, child_job_name, child_build_number FROM failure_history WHERE job_id = 'atomic-child'"
                            )
                        ).fetchall()
                    ]
                    await db.executemany(
                        "INSERT INTO failure_history (job_id, job_name, build_number, test_name, child_job_name, child_build_number, error_signature) VALUES (?, 'j', 1, ?, ?, ?, 'sig')",
                        [
                            ("stale-replaced", "t1", "", 0),
                            ("stale-mixed", "t1", "", 0),
                            ("stale-mixed", "t2", "", 0),
                            ("stale-mult", "t1", "", 0),
                            ("stale-mult", "t1", "", 0),
                            ("stale-mult", "t2", "", 0),
                            ("stale-zero", "t1", "", 0),
                            ("stale-child-swap", "t_old_a", "child-a", 10),
                            ("stale-child-to-top", "t_old_a", "child-a", 10),
                            ("stale-leaf-swap", "t_leaf_old", "leaf-old", 20),
                        ],
                    )
                    await db.executemany(
                        "INSERT INTO test_entries (job_id, child_job_name, child_build_number, test_name, status) VALUES (?, ?, ?, ?, 'failed')",
                        [
                            ("stale-replaced", "", 0, "t2"),
                            ("stale-mixed", "", 0, "t3"),
                            ("stale-mult", "", 0, "t1"),
                            ("stale-mult", "", 0, "t2"),
                            ("stale-mult", "", 0, "t2"),
                            ("fresh-mixed", "", 0, "t1"),
                            ("stale-child-swap", "child-b", 20, "t_new_b"),
                            ("stale-child-to-top", "", 0, "t_new_top"),
                            ("stale-leaf-swap", "mid-job", 10, "t_mid"),
                            ("stale-leaf-swap", "leaf-new", 30, "t_leaf_new"),
                        ],
                    )
                    await db.executemany(
                        "INSERT INTO failure_reviews (job_id, test_name, child_job_name, child_build_number, reviewed, username) VALUES (?, ?, ?, ?, 1, 'alice')",
                        [
                            ("stale-replaced", "t1", "", 0),
                            ("stale-mixed", "t1", "", 0),
                            ("stale-mixed", "t2", "", 0),
                            ("stale-mult", "t1", "", 0),
                            ("stale-zero", "t1", "", 0),
                            ("fresh-mixed", "t1", "", 0),
                            ("fresh-mixed", "Console failure", "", 0),
                            ("stale-child-swap", "t_old_a", "child-a", 10),
                            ("stale-child-to-top", "t_old_a", "child-a", 10),
                            ("stale-leaf-swap", "t_leaf_old", "leaf-old", 20),
                            ("atomic-child", "t_old_a10", "child-a", 10),
                        ],
                    )
                    await db.commit()
                return (
                    await _dashboard_review_buckets(),
                    {
                        j["job_id"]: j["reviewed_count"]
                        for j in (await storage.get_report_totals(limit=0))["jobs"]
                    },
                    synced_child,
                )

        got, rev_by_id, synced_child = asyncio.run(_check())
        assert synced_child == [("t_new_a11", "child-a", 11)]
        assert got["partially_reviewed"] == {"stale-mult"} and got[
            "fully_reviewed"
        ] == {"fresh-mixed"}
        assert got["has_unreviewed"] == {
            "stale-replaced",
            "stale-mixed",
            "stale-mult",
            "stale-child-swap",
            "stale-child-to-top",
            "stale-leaf-swap",
            "atomic-child",
        }
        assert rev_by_id == {
            "stale-replaced": 0,
            "stale-mixed": 0,
            "stale-mult": 1,
            "stale-zero": 0,
            "fresh-mixed": 2,
            "stale-child-swap": 0,
            "stale-child-to-top": 0,
            "stale-leaf-swap": 0,
            "atomic-child": 0,
        }

    def test_nested_pipeline_console_leaf_and_large_pipeline_linear_plan(
        self, temp_db_path: Path
    ) -> None:
        """Reviewed console-only leaf leaves triage; large pipelines keep linear indexed plan and sub-second perf."""

        async def _check():
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                mixed_nested = {
                    "job_name": "top-mixed",
                    "build_number": 1,
                    "failures": [],
                    "pad": _PAD,
                    "child_job_analyses": [
                        {
                            "job_name": "mid-job",
                            "build_number": 11,
                            "failures": [],
                            "failed_children": [
                                {
                                    "job_name": "leaf-junit",
                                    "build_number": 21,
                                    "failures": [{"test_name": "test_leaf_junit"}],
                                },
                                {
                                    "job_name": "leaf-console",
                                    "build_number": 22,
                                    "failures": [{"test_name": "leaf-console#22"}],
                                },
                            ],
                        }
                    ],
                }
                await storage.save_result(
                    "nested-mixed", status="completed", result=mixed_nested
                )
                await storage.populate_failure_history("nested-mixed", mixed_nested)
                await storage.replace_job_test_entries(
                    "nested-mixed",
                    [
                        {
                            "test_name": "test_parent_fail",
                            "duration": 0.5,
                            "status": "failed",
                        }
                    ],
                    [
                        (
                            "mid-job",
                            11,
                            [
                                {
                                    "test_name": "test_mid_fail",
                                    "duration": 1.0,
                                    "status": "failed",
                                }
                            ],
                        ),
                        (
                            "leaf-junit",
                            21,
                            [
                                {
                                    "test_name": "test_leaf_junit",
                                    "duration": 2.0,
                                    "status": "failed",
                                }
                            ],
                        ),
                    ],
                )
                for idx in range(5):
                    jid = f"large-pipe-{idx}"
                    p = {
                        "job_name": f"top-large-{idx}",
                        "build_number": idx + 10,
                        "failures": [],
                        "pad": _PAD,
                        "child_job_analyses": [
                            {
                                "job_name": "mid-stage",
                                "build_number": 100 + idx,
                                "failures": [],
                                "failed_children": [
                                    {
                                        "job_name": "leaf-console",
                                        "build_number": 200 + idx,
                                        "failures": [
                                            {"test_name": f"leaf_f_{k}"}
                                            for k in range(500)
                                        ],
                                    }
                                ],
                            }
                        ],
                    }
                    await storage.save_result(jid, status="completed", result=p)
                    await storage.populate_failure_history(jid, p)
                    await storage.replace_job_test_entries(
                        jid,
                        [],
                        [
                            (
                                "mid-stage",
                                100 + idx,
                                [
                                    {
                                        "test_name": f"mid_fail_{k}",
                                        "duration": 0.1,
                                        "status": "failed",
                                    }
                                    for k in range(500)
                                ],
                            )
                        ],
                    )

                async with storage._connect_db() as db:
                    await db.executemany(
                        "INSERT INTO failure_reviews (job_id, test_name, child_job_name, child_build_number, reviewed, username) VALUES (?, ?, ?, ?, 1, 'alice')",
                        [
                            ("nested-mixed", "test_leaf_junit", "leaf-junit", 21),
                            ("nested-mixed", "leaf-console#22", "leaf-console", 22),
                            *[
                                (
                                    f"large-pipe-{i}",
                                    f"leaf_f_{k}",
                                    "leaf-console",
                                    200 + i,
                                )
                                for i in range(5)
                                for k in range(500)
                            ],
                        ],
                    )
                    await db.commit()
                    plans: dict[str, str] = {}
                    mismatch_sql = job_filters.failure_history_mismatch_sql(
                        "r.job_id", "r"
                    )
                    for stage in ("pre_analyze", "post_analyze"):
                        if stage == "post_analyze":
                            await db.execute("ANALYZE")
                        plans[stage] = "\n".join(
                            r["detail"]
                            for r in await (
                                await db.execute(
                                    f"EXPLAIN QUERY PLAN SELECT r.job_id FROM results r WHERE {mismatch_sql}"
                                )
                            ).fetchall()
                        )

                t0 = time.perf_counter()
                buckets = await _dashboard_review_buckets()
                totals = await storage.get_report_totals(limit=1, offset=0)
                return plans, buckets, totals, time.perf_counter() - t0

        plans, got, totals, elapsed = asyncio.run(_check())
        for stage, joined in plans.items():
            assert (
                "SEARCH te_chk USING INDEX idx_test_entries_job_status (job_id=? AND child_job_name=? AND child_build_number=? AND status=?)"
                in joined
            ), (stage, joined)
            assert (
                "SEARCH rcj USING COVERING INDEX sqlite_autoindex_result_child_jobs_1 (job_id=? AND child_job_name=?)"
                in joined
            ), (stage, joined)
            assert (
                "SEARCH fh_chk USING COVERING INDEX idx_fh_job_context (job_id=? AND test_name=? AND child_job_name=? AND child_build_number=?)"
                in joined
            ), (stage, joined)
            assert (
                "SEARCH te_chk USING INDEX idx_test_entries_job_status (job_id=?)"
                not in joined
            ), (stage, joined)
        assert got["fully_reviewed"] == {
            "nested-mixed",
            *(f"large-pipe-{i}" for i in range(5)),
        }
        assert got["has_unreviewed"] == set() and got["partially_reviewed"] == set()
        assert (
            totals["total_jobs"],
            totals["total_failures"],
            totals["total_reviewed"],
        ) == (6, 2502, 2502)
        assert elapsed < 1.0, (
            f"Expected sub-second linear execution, got {elapsed:.3f}s"
        )

    def test_reprocessed_compressed_mixed_run_stays_fully_reviewed_and_rolls_back_on_error(
        self, temp_db_path: Path
    ) -> None:
        """Reprocessing a compressed mixed console+JUnit run atomically syncs failure_history and rolls back on failure."""
        from rootcoz import main as main_mod

        async def _check():
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                mixed = {
                    "job_name": "mixed-reprocess-job",
                    "build_number": 7,
                    "failures": [
                        {"test_name": "t_junit"},
                        {"test_name": "Console log failure"},
                    ],
                    "pad": _PAD,
                }
                await storage.save_result(
                    "mixed-reprocess", status="completed", result=mixed
                )
                await storage.populate_failure_history("mixed-reprocess", mixed)
                await storage.replace_job_test_entries(
                    "mixed-reprocess",
                    [{"test_name": "t_junit", "duration": 1.0, "status": "failed"}],
                    [],
                )
                async with storage._connect_db() as db:
                    await db.executemany(
                        "INSERT INTO failure_reviews (job_id, test_name, child_job_name, child_build_number, reviewed, username) VALUES ('mixed-reprocess', ?, '', 0, 1, 'alice')",
                        [("t_junit",), ("Console log failure",)],
                    )
                    await db.commit()

                with patch.object(
                    main_mod,
                    "populate_failure_history",
                    side_effect=RuntimeError("transient"),
                ):
                    assert (
                        await main_mod._try_populate_failure_history(
                            "mixed-reprocess", mixed
                        )
                        is False
                    )
                await storage.update_status(
                    "mixed-reprocess", "completed", mixed, sync_failure_history=True
                )
                buckets = await _dashboard_review_buckets()
                report_counts = {
                    j["job_id"]: (j["failure_count"], j["reviewed_count"])
                    for j in (await storage.get_report_totals(limit=0))["jobs"]
                }

                await storage.update_status("mixed-reprocess", "running")
                with (
                    patch.object(
                        storage,
                        "_replace_failure_history_rows",
                        side_effect=RuntimeError("persistent"),
                    ),
                    pytest.raises(RuntimeError, match="persistent"),
                ):
                    await storage.update_status(
                        "mixed-reprocess", "completed", mixed, sync_failure_history=True
                    )

                async with storage._connect_db() as db:
                    row_status = (
                        await (
                            await db.execute(
                                "SELECT status FROM results WHERE job_id = 'mixed-reprocess'"
                            )
                        ).fetchone()
                    )[0]
                    fh_names = {
                        r[0]
                        for r in await (
                            await db.execute(
                                "SELECT test_name FROM failure_history WHERE job_id = 'mixed-reprocess'"
                            )
                        ).fetchall()
                    }
                return buckets, report_counts, row_status, fh_names

        got, report_counts, row_status, fh_names = asyncio.run(_check())
        assert (
            got["fully_reviewed"] == {"mixed-reprocess"}
            and got["has_unreviewed"] == set()
            and got["partially_reviewed"] == set()
        )
        assert (
            report_counts == {"mixed-reprocess": (2, 2)}
            and row_status == "running"
            and fh_names == {"t_junit", "Console log failure"}
        )
