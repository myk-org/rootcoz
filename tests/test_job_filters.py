"""Unit and HTTP parity tests for canonical backend job_filters (#659)."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

from rootcoz import job_filters, storage
from rootcoz.tag_facets import TagFacet

_ADMIN_KEY = "test-admin-key-16chars"  # pragma: allowlist secret
_ADMIN_HEADERS = {"Authorization": f"Bearer {_ADMIN_KEY}"}


# ─── Unit tests: allowlist, parsing, legacy aliases, preset validation ───────


class TestFilterParsingAndAliases:
    def test_canonical_allowlist_and_preset_keys(self) -> None:
        expected_canonical = {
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
        assert job_filters.CANONICAL_JOB_FILTER_KEYS == expected_canonical
        assert job_filters.FILTER_PRESET_KEYS["dashboard"] == expected_canonical
        assert job_filters.FILTER_PRESET_KEYS["reports"] == expected_canonical | {
            "from",
            "to",
        }

    def test_parse_filter_list_handles_repeatable_csv_and_mixed(self) -> None:
        assert job_filters.parse_filter_list(None) == ()
        assert job_filters.parse_filter_list("") == ()
        assert job_filters.parse_filter_list(["", "  "]) == ()
        assert job_filters.parse_filter_list("alpha, beta , alpha") == ("alpha", "beta")
        assert job_filters.parse_filter_list(["alpha", "beta"]) == ("alpha", "beta")
        assert job_filters.parse_filter_list(["alpha,beta", "beta, gamma"]) == (
            "alpha",
            "beta",
            "gamma",
        )

    def test_parse_filter_list_rejects_oversized_or_too_many_entries(self) -> None:
        with pytest.raises(ValueError, match="Filter value too long"):
            job_filters.parse_filter_list(
                "x" * (job_filters.MAX_FILTER_LIST_TOTAL_LENGTH + 1)
            )
        # Cumulative length across repeated parameters is also bounded
        with pytest.raises(ValueError, match="Filter value too long"):
            job_filters.parse_filter_list(["x" * 1001, "y" * 1000])
        # Item count across repeated parameters is bounded
        with pytest.raises(ValueError, match="Too many filter values"):
            job_filters.parse_filter_list(
                [f"v{i}" for i in range(job_filters.MAX_FILTER_LIST_ITEMS + 1)]
            )

    def test_query_parser_normalizes_legacy_aliases_and_preserves_commas(self) -> None:
        # Legacy aliases work when canonical keys are omitted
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
        assert legacy.team == ("storage", "core")
        assert legacy.labels == ("aws", "bare-metal")
        assert legacy.exclude_labels == ("nightly", "flaky")
        assert legacy.date_from == "2025-01-01"
        assert legacy.date_to == "2025-12-31"
        assert legacy.review_status == ""
        assert legacy.analysis_state == ""

        # Dashboard mode (split_csv=False) preserves literal commas in labels/teams
        comma_bearing = job_filters.parse_job_filters_query(
            team=["platform,core"],
            label=["platform,aws"],
            split_csv=False,
        )
        assert comma_bearing.team == ("platform,core",)
        assert comma_bearing.labels == ("platform,aws",)

        # Canonical keys take precedence when both canonical and legacy are supplied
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
        assert both.labels == ("io2-csi",)
        assert both.exclude_labels == ("smoke",)
        assert both.date_from == "2026-01-01"
        assert both.date_to == "2026-06-01"

        # Explicitly empty canonical params do NOT revive legacy aliases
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
        assert cleared.labels == ()
        assert cleared.exclude_labels == ()
        assert cleared.date_from == ""
        assert cleared.date_to == ""

    def test_submitted_by_preserves_commas_and_enforces_caps(self) -> None:
        # Usernames may contain commas — never split on commas
        parsed = job_filters.parse_job_filters_query(
            submitted_by=["Doe, Jane", "  alice  ", ""]
        )
        assert parsed.submitters == frozenset({"Doe, Jane", "alice"})

        with pytest.raises(ValueError, match="Too many submitted_by values"):
            job_filters.normalize_submitters([f"u{i}" for i in range(51)])

        with pytest.raises(ValueError, match="submitted_by value too long"):
            job_filters.normalize_submitters(["x" * 65])

    def test_invalid_enum_values_raise_value_error(self) -> None:
        with pytest.raises(ValueError, match="Invalid review_status"):
            job_filters.parse_job_filters_query(review_status="bogus")

        with pytest.raises(ValueError, match="Invalid analysis_state"):
            job_filters.parse_job_filters_query(analysis_state="bogus")

        with pytest.raises(ValueError, match="Invalid test_name_mode"):
            job_filters.parse_job_filters_query(test_name_mode="regex")

        with pytest.raises(ValueError, match="Invalid test_result"):
            job_filters.parse_job_filters_query(test_result="bogus")

    def test_normalize_review_status(self) -> None:
        assert job_filters.normalize_review_status(None) == ""
        assert job_filters.normalize_review_status("") == ""
        assert job_filters.normalize_review_status("  ") == ""
        assert job_filters.normalize_review_status("all") == ""
        assert job_filters.normalize_review_status(" all ") == ""
        for val in (
            "reviewed",
            "not_reviewed",
            "partially_reviewed",
            "has_unreviewed",
            "fully_reviewed",
        ):
            assert job_filters.normalize_review_status(val) == val
            assert job_filters.normalize_review_status(f"  {val}  ") == val
            assert (
                job_filters.parse_job_filters_query(review_status=val).review_status
                == val
            )
        with pytest.raises(ValueError) as exc_info:
            job_filters.normalize_review_status("bogus")
        assert str(exc_info.value) == (
            "Invalid review_status 'bogus'. Must be one of: "
            "all, fully_reviewed, has_unreviewed, not_reviewed, "
            "partially_reviewed, reviewed"
        )

    def test_normalize_test_result(self) -> None:
        assert job_filters.normalize_test_result(None) == ""
        assert job_filters.normalize_test_result("") == ""
        assert job_filters.normalize_test_result("  ") == ""
        assert job_filters.normalize_test_result("all") == ""
        assert job_filters.normalize_test_result(" has_failures ") == "has_failures"
        assert job_filters.normalize_test_result("passed") == "passed"
        assert job_filters.normalize_test_result("no_failures") == "no_failures"
        assert (
            job_filters.parse_job_filters_query(test_result="has_failures").test_result
            == "has_failures"
        )
        assert job_filters.parse_job_filters_query(test_result="all").test_result == ""
        with pytest.raises(ValueError, match="Invalid test_result"):
            job_filters.normalize_test_result("bogus")


class TestFilterPresetValidationAndParsing:
    def test_validate_preset_rejects_unknown_keys_and_bad_types(self) -> None:
        job_filters.validate_filter_preset_filters(
            "dashboard", {"search": "ocp", "team": ["mtv"], "label": ["aws"]}
        )
        job_filters.validate_filter_preset_filters(
            "reports", {"from": "2026-01-01", "to": "2026-02-01"}
        )

        with pytest.raises(ValueError, match="page must be one of"):
            job_filters.validate_filter_preset_filters("unknown", {"team": ["mtv"]})

        with pytest.raises(ValueError, match="Unknown filter key"):
            job_filters.validate_filter_preset_filters("dashboard", {"from": "2026"})

        with pytest.raises(ValueError, match="must be a string"):
            job_filters.validate_filter_preset_filters(
                "dashboard", {"search": ["a", "b"]}
            )

        with pytest.raises(ValueError, match="Invalid test_name_mode"):
            job_filters.validate_filter_preset_filters(
                "reports", {"test_name_mode": "glob"}
            )

        with pytest.raises(ValueError, match="submitted_by value too long"):
            job_filters.validate_filter_preset_filters(
                "dashboard", {"submitted_by": ["x" * 65]}
            )

        job_filters.validate_filter_preset_filters(
            "dashboard", {"test_result": "has_failures"}
        )
        job_filters.validate_filter_preset_filters("reports", {"test_result": "passed"})
        job_filters.validate_filter_preset_filters(
            "dashboard", {"test_result": "no_failures"}
        )
        job_filters.validate_filter_preset_filters("dashboard", {"test_result": "all"})

        with pytest.raises(ValueError, match="must be a string"):
            job_filters.validate_filter_preset_filters(
                "dashboard", {"test_result": ["has_failures"]}
            )

        with pytest.raises(ValueError, match="Invalid test_result"):
            job_filters.validate_filter_preset_filters(
                "reports", {"test_result": "bogus"}
            )


# ─── Unit tests: shared SQL predicate compilation ───────────────────────────


class TestSQLPredicateCompilation:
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

    def test_facet_grouped_label_sql_or_within_and_across(self) -> None:
        facets = self._sample_facets()
        flt = job_filters.JobFilters.from_values(
            labels=["aws", "bare-metal", "ocs-rbd", "scheduled", "nightly"]
        )

        # Dashboard mode: ungrouped labels combine with AND (one IN subquery each)
        dash = job_filters.compile_job_filter_sql(
            flt, tag_facets=facets, ungrouped_label_mode="and"
        )
        assert len(dash.conditions) == 4
        assert dash.params == ["aws", "bare-metal", "ocs-rbd", "scheduled", "nightly"]

        # Reports mode: ungrouped labels combine with OR (one shared IN subquery)
        rep = job_filters.compile_job_filter_sql(
            flt, tag_facets=facets, ungrouped_label_mode="or"
        )
        assert len(rep.conditions) == 3
        assert rep.params == ["aws", "bare-metal", "ocs-rbd", "scheduled", "nightly"]

    def test_exclude_labels_preserves_null_job_names(self) -> None:
        flt = job_filters.JobFilters.from_values(exclude_labels=["nightly", "flaky"])
        compiled = job_filters.compile_job_filter_sql(flt, job_name_col="r.job_name")
        assert len(compiled.conditions) == 1
        assert "r.job_name IS NULL OR r.job_name NOT IN" in compiled.conditions[0]
        assert compiled.params == ["nightly", "flaky"]

    def test_status_predicate_handles_virtual_timeout_and_real_statuses(self) -> None:
        flt = job_filters.JobFilters.from_values(status=["completed", "timeout"])
        compiled = job_filters.compile_job_filter_sql(flt, results_alias="r")
        assert len(compiled.conditions) == 1
        clause = compiled.conditions[0]
        assert "r.status IN (?)" in clause
        assert "lower(r.error) LIKE '%timed out%'" in clause
        assert compiled.params == ["completed"]

    def test_optional_and_left_or_inner_results_join_modes(self) -> None:
        empty = job_filters.JobFilters()
        opt_empty = job_filters.compile_job_filter_sql(
            empty,
            job_name_col="tc.job_name",
            job_id_col="tc.job_id",
            results_alias="r_filter",
            results_join_col="tc.job_id",
            results_join_mode="optional_inner",
        )
        assert opt_empty.results_join == ""

        # Search triggers the optional results join on overrides
        with_search = job_filters.JobFilters.from_values(search="ocp")
        opt_search = job_filters.compile_job_filter_sql(
            with_search,
            job_name_col="tc.job_name",
            job_id_col="tc.job_id",
            results_alias="r_filter",
            results_join_col="tc.job_id",
            results_join_mode="optional_inner",
        )
        assert "JOIN results r_filter ON r_filter.job_id = tc.job_id" in (
            opt_search.results_join
        )
        assert "r_filter.display_name LIKE ?" in " ".join(opt_search.conditions)
        assert opt_search.params == ["%ocp%", "%ocp%", "%ocp%"]

        # Issues query uses LEFT JOIN when unfiltered, inner JOIN when filtered
        issues_empty = job_filters.compile_job_filter_sql(
            empty,
            job_name_col="r.job_name",
            job_id_col="c.job_id",
            results_alias="r",
            results_join_col="c.job_id",
            results_join_mode="left_or_inner",
        )
        assert "LEFT JOIN results r ON r.job_id = c.job_id" in issues_empty.results_join

        issues_filtered = job_filters.compile_job_filter_sql(
            job_filters.JobFilters.from_values(team=["mtv"]),
            job_name_col="r.job_name",
            job_id_col="c.job_id",
            results_alias="r",
            results_join_col="c.job_id",
            results_join_mode="left_or_inner",
        )
        assert issues_filtered.results_join.strip().startswith("JOIN results r")
        assert "JOIN job_metadata jm ON jm.job_name = r.job_name" in (
            issues_filtered.meta_join
        )

    def test_like_escape_in_test_name_and_submitter_predicates(self) -> None:
        clause, params = job_filters.build_failed_test_name_predicate(
            "exact", r"100%_a\b", job_column="tc.job_id"
        )
        assert "te.job_id = tc.job_id" in clause
        assert params == [r"100\%\_a\\b"]

        sub_clause, sub_params = job_filters.build_submitted_by_predicate(
            frozenset({"a_b%c"}), column="r.submitted_by"
        )
        assert "r.submitted_by" in sub_clause
        assert sub_params == [r"%a\_b\%c%"]

    def test_test_result_predicate_and_join_promotion(self) -> None:
        v = job_filters.TEST_COUNTS_DENORM_VERSION
        assert v == 3
        assert storage._RESULTS_DENORM_VERSION == v
        assert job_filters.build_test_result_predicate("") == ""
        assert job_filters.build_test_result_predicate("all") == ""

        hf_r = job_filters.build_test_result_predicate(
            "has_failures", results_alias="r"
        )
        assert "+r.status = 'completed'" not in hf_r
        assert "r.failure_count > 0" in hf_r
        assert "r.result_json IS NULL OR typeof(r.result_json) != 'text'" in hf_r
        assert f"r.denorm_version < {v} AND typeof(r.result_json) = 'blob'" in hf_r
        assert "r.denorm_version >= 0 AND typeof(r.result_json) = 'text'" in hf_r
        assert (
            "json_valid(r.result_json) AND json_type(r.result_json) IS 'object'" in hf_r
        )
        assert "json_tree(r.result_json, '$.child_job_analyses')" in hf_r

        passed_rf = job_filters.build_test_result_predicate(
            "passed", results_alias="r_f"
        )
        assert passed_rf.startswith("(+r_f.status = 'completed' AND (")
        assert "r_f.failure_count = 0 AND r_f.passed_count > 0" in passed_rf
        assert (
            f"r_f.denorm_version < {v} AND typeof(r_f.result_json) = 'blob'"
            in passed_rf
        )
        assert (
            "r_f.denorm_version >= 0 AND typeof(r_f.result_json) = 'text'" in passed_rf
        )
        assert "json_extract(r_f.result_json, '$.passed_count')" in passed_rf
        assert "te_tr.job_id = r_f.job_id AND te_tr.status = 'passed'" in passed_rf

        nf_r = job_filters.build_test_result_predicate("no_failures", results_alias="r")
        assert nf_r.startswith("(+r.status = 'completed' AND (")
        assert "r.failure_count = 0" in nf_r
        assert f"r.denorm_version >= {v}" in nf_r
        assert "r.denorm_version >= 0 AND typeof(r.result_json) = 'text'" in nf_r
        assert (
            "json_valid(r.result_json) AND json_type(r.result_json) IS 'object'" in nf_r
        )

        # Reports optional_inner (e.g. _count_reviewed_tests / overrides) joins results
        opt = job_filters.compile_job_filter_sql(
            job_filters.JobFilters(test_result="has_failures"),
            job_name_col="tc.job_name",
            job_id_col="tc.job_id",
            results_alias="r_filter",
            results_join_col="tc.job_id",
            results_join_mode="optional_inner",
        )
        assert (
            "JOIN results r_filter ON r_filter.job_id = tc.job_id" in opt.results_join
        )
        assert opt.conditions == [
            job_filters.build_test_result_predicate(
                "has_failures", results_alias="r_filter"
            )
        ]
        assert opt.params == []

        # Reports left_or_inner (issues-created) promotes LEFT JOIN to inner JOIN
        issues = job_filters.compile_job_filter_sql(
            job_filters.JobFilters(test_result="passed"),
            job_name_col="r.job_name",
            job_id_col="c.job_id",
            results_alias="r",
            results_join_col="c.job_id",
            results_join_mode="left_or_inner",
        )
        assert issues.results_join.strip().startswith("JOIN results r")
        assert issues.conditions == [
            job_filters.build_test_result_predicate("passed", results_alias="r")
        ]

    def test_review_status_predicate_join_promotion_dedup_and_validation(self) -> None:
        assert job_filters.build_review_status_predicate("") == ""
        assert job_filters.build_review_status_predicate("all") == ""

        reviewed_pred = job_filters.build_review_status_predicate(
            "reviewed", job_id_col="tc.job_id", results_alias="r_filter"
        )
        assert reviewed_pred == (
            "EXISTS (SELECT 1 FROM failure_reviews fr_rs "
            "WHERE fr_rs.job_id = tc.job_id AND fr_rs.reviewed = 1)"
        )

        not_reviewed_pred = job_filters.build_review_status_predicate(
            "not_reviewed", job_id_col="tc.job_id", results_alias="r_filter"
        )
        expected_hf = job_filters.build_test_result_predicate(
            "has_failures", results_alias="r_filter"
        )
        assert not_reviewed_pred == (
            f"({expected_hf} AND NOT EXISTS (SELECT 1 FROM failure_reviews fr_rs "
            "WHERE fr_rs.job_id = tc.job_id AND fr_rs.reviewed = 1))"
        )

        # Identifier validation runs BEFORE early return on empty/"all"
        for bad_jid in ("", "1col", "r; DROP TABLE results", "r.a.b", "r.job_id\n"):
            for status in ("", "all", "reviewed", "not_reviewed"):
                with pytest.raises(ValueError, match="Invalid SQL identifier"):
                    job_filters.build_review_status_predicate(
                        status, job_id_col=bad_jid
                    )
        for bad_alias in ("", "1r", "r.sub", "r; DROP TABLE results", "r\n"):
            for status in ("", "all", "reviewed", "not_reviewed"):
                with pytest.raises(ValueError, match="Invalid SQL identifier"):
                    job_filters.build_review_status_predicate(
                        status, results_alias=bad_alias
                    )

        # optional_inner: not_reviewed joins results, reviewed does NOT
        opt_not_rev = job_filters.compile_job_filter_sql(
            job_filters.JobFilters(review_status="not_reviewed"),
            job_name_col="tc.job_name",
            job_id_col="tc.job_id",
            results_alias="r_filter",
            results_join_col="tc.job_id",
            results_join_mode="optional_inner",
        )
        assert (
            "JOIN results r_filter ON r_filter.job_id = tc.job_id"
            in opt_not_rev.results_join
        )
        assert opt_not_rev.conditions == [not_reviewed_pred]

        opt_rev = job_filters.compile_job_filter_sql(
            job_filters.JobFilters(review_status="reviewed"),
            job_name_col="tc.job_name",
            job_id_col="tc.job_id",
            results_alias="r_filter",
            results_join_col="tc.job_id",
            results_join_mode="optional_inner",
        )
        assert opt_rev.results_join == ""
        assert opt_rev.conditions == [reviewed_pred]

        # left_or_inner: not_reviewed promotes LEFT JOIN -> inner JOIN; reviewed keeps LEFT JOIN
        issues_not_rev = job_filters.compile_job_filter_sql(
            job_filters.JobFilters(review_status="not_reviewed"),
            job_name_col="r.job_name",
            job_id_col="c.job_id",
            results_alias="r",
            results_join_col="c.job_id",
            results_join_mode="left_or_inner",
        )
        assert issues_not_rev.results_join.strip().startswith("JOIN results r")

        issues_rev = job_filters.compile_job_filter_sql(
            job_filters.JobFilters(review_status="reviewed"),
            job_name_col="r.job_name",
            job_id_col="c.job_id",
            results_alias="r",
            results_join_col="c.job_id",
            results_join_mode="left_or_inner",
        )
        assert issues_rev.results_join.strip().startswith("LEFT JOIN results r")

        # Deduplication: not_reviewed + has_failures emits ONLY review_clause (no duplicate)
        deduped = job_filters.compile_job_filter_sql(
            job_filters.JobFilters(
                review_status="not_reviewed", test_result="has_failures"
            ),
            results_alias="r",
        )
        assert deduped.conditions == [
            job_filters.build_review_status_predicate(
                "not_reviewed", job_id_col="r.job_id", results_alias="r"
            )
        ]

        # NOT deduplicated when combined with passed / no_failures
        for tr in ("passed", "no_failures"):
            combined = job_filters.compile_job_filter_sql(
                job_filters.JobFilters(review_status="not_reviewed", test_result=tr),
                results_alias="r",
            )
            assert len(combined.conditions) == 2
            assert combined.conditions == [
                job_filters.build_review_status_predicate(
                    "not_reviewed", job_id_col="r.job_id", results_alias="r"
                ),
                job_filters.build_test_result_predicate(tr, results_alias="r"),
            ]

        # Direct JobFilters whitespace & "all" normalization without from_values()
        ws_compiled = job_filters.compile_job_filter_sql(
            job_filters.JobFilters(
                review_status="  not_reviewed  ", test_result="  has_failures  "
            ),
            job_name_col="tc.job_name",
            job_id_col="tc.job_id",
            results_alias="r_filter",
            results_join_col="tc.job_id",
            results_join_mode="optional_inner",
        )
        assert (
            "JOIN results r_filter ON r_filter.job_id = tc.job_id"
            in ws_compiled.results_join
        )
        assert ws_compiled.conditions == [not_reviewed_pred]

        all_compiled = job_filters.compile_job_filter_sql(
            job_filters.JobFilters(review_status=" all ", test_result=" all "),
            job_name_col="tc.job_name",
            job_id_col="tc.job_id",
            results_alias="r_filter",
            results_join_col="tc.job_id",
            results_join_mode="optional_inner",
        )
        assert all_compiled.results_join == ""
        assert all_compiled.conditions == []

    def test_review_status_progress_predicates_join_promotion_and_dedup(self) -> None:
        """Issue #746: SQL shape, identifier validation, join promotion, and has_failures dedup."""
        expected_hf = job_filters.build_test_result_predicate(
            "has_failures", results_alias="r_filter"
        )
        expected_rev = job_filters.reviewed_failure_count_sql("tc.job_id", "r_filter")
        expected_fail = job_filters.effective_failure_count_sql("r_filter")

        assert job_filters.build_review_status_predicate(
            "partially_reviewed", job_id_col="tc.job_id", results_alias="r_filter"
        ) == (f"({expected_hf} AND {expected_rev} BETWEEN 1 AND ({expected_fail}) - 1)")
        assert (
            job_filters.build_review_status_predicate(
                "has_unreviewed", job_id_col="tc.job_id", results_alias="r_filter"
            )
            == f"({expected_hf} AND {expected_rev} < {expected_fail})"
        )
        full_pred = job_filters.build_review_status_predicate(
            "fully_reviewed", job_id_col="tc.job_id", results_alias="r_filter"
        )
        assert full_pred == (
            f"({expected_hf} AND {expected_rev} >= MAX(1, COALESCE({expected_fail}, 0)))"
        )
        # Single evaluation of reviewed_failure_count_sql (no duplicate count subquery)
        assert full_pred.count(expected_rev) == 1

        # Identifier validation on helpers and new statuses
        for bad_alias in ("", "1r", "r.sub", "r; DROP TABLE results", "r\n"):
            with pytest.raises(ValueError, match="Invalid SQL identifier"):
                job_filters.effective_failure_count_sql(bad_alias)
            with pytest.raises(ValueError, match="Invalid SQL identifier"):
                job_filters.reviewed_failure_count_sql("r.job_id", bad_alias)
            with pytest.raises(ValueError, match="Invalid SQL identifier"):
                job_filters.failure_history_mismatch_sql("r.job_id", bad_alias)
            for status in ("partially_reviewed", "has_unreviewed", "fully_reviewed"):
                with pytest.raises(ValueError, match="Invalid SQL identifier"):
                    job_filters.build_review_status_predicate(
                        status, results_alias=bad_alias
                    )
        for bad_jid in ("", "1col", "r; DROP TABLE results", "r.a.b", "r.job_id\n"):
            with pytest.raises(ValueError, match="Invalid SQL identifier"):
                job_filters.reviewed_failure_count_sql(bad_jid, "r")
            with pytest.raises(ValueError, match="Invalid SQL identifier"):
                job_filters.failure_history_mismatch_sql(bad_jid)

        for status in ("partially_reviewed", "has_unreviewed", "fully_reviewed"):
            expected_pred = job_filters.build_review_status_predicate(
                status, job_id_col="tc.job_id", results_alias="r_filter"
            )
            # optional_inner promotes JOIN results
            opt = job_filters.compile_job_filter_sql(
                job_filters.JobFilters(review_status=status),
                job_name_col="tc.job_name",
                job_id_col="tc.job_id",
                results_alias="r_filter",
                results_join_col="tc.job_id",
                results_join_mode="optional_inner",
            )
            assert (
                "JOIN results r_filter ON r_filter.job_id = tc.job_id"
                in opt.results_join
            )
            assert opt.conditions == [expected_pred]

            # left_or_inner promotes LEFT JOIN -> inner JOIN
            promoted = job_filters.compile_job_filter_sql(
                job_filters.JobFilters(review_status=status),
                job_name_col="r.job_name",
                job_id_col="c.job_id",
                results_alias="r",
                results_join_col="c.job_id",
                results_join_mode="left_or_inner",
            )
            assert promoted.results_join.strip().startswith("JOIN results r")

            # Deduplication with test_result="has_failures" (including whitespace)
            deduped = job_filters.compile_job_filter_sql(
                job_filters.JobFilters(
                    review_status=f"  {status}  ", test_result="  has_failures  "
                ),
                results_alias="r",
            )
            assert deduped.conditions == [
                job_filters.build_review_status_predicate(
                    status, job_id_col="r.job_id", results_alias="r"
                )
            ]

            # NOT deduplicated with passed / no_failures
            for tr in ("passed", "no_failures"):
                combined = job_filters.compile_job_filter_sql(
                    job_filters.JobFilters(review_status=status, test_result=tr),
                    results_alias="r",
                )
                assert len(combined.conditions) == 2
                assert combined.conditions == [
                    job_filters.build_review_status_predicate(
                        status, job_id_col="r.job_id", results_alias="r"
                    ),
                    job_filters.build_test_result_predicate(tr, results_alias="r"),
                ]


# ─── HTTP + DB Parity Tests across Dashboard, Reports, and Presets ──────────


@pytest.fixture
def _init_db(temp_db_path: Path):
    with patch.object(storage, "DB_PATH", temp_db_path):
        asyncio.run(storage.init_db())
        yield


@pytest.fixture
def seeded_client(_init_db, temp_db_path: Path):
    """Seed realistic jobs, metadata, facets, overrides, reviews, and issues."""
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

    async def _seed() -> None:
        with patch.object(storage, "DB_PATH", temp_db_path):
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
                job_id,
                job_name,
                team,
                tier,
                version,
                labels,
                submitter,
                state,
                created_at,
                reviewed,
                test_name,
            ) in rows:
                await storage.save_result(
                    job_id,
                    f"https://jenkins.example.com/job/{job_name}/1/",
                    "completed",
                    {
                        "job_name": job_name,
                        "build_number": 1,
                        "failures": [],
                        "request_params": {"submitted_by": submitter},
                        "analysis_state": state,
                    },
                )
                await storage.set_job_metadata(
                    job_name,
                    team=team,
                    tier=tier,
                    version=version,
                    labels=labels,
                )
                await storage.save_test_entries(
                    job_id, [{"test_name": test_name, "status": "failed"}]
                )
                async with storage._connect_db() as db:
                    await db.execute(
                        "UPDATE results SET created_at = ? WHERE job_id = ?",
                        (created_at, job_id),
                    )
                    await db.execute(
                        "INSERT INTO failure_history "
                        "(job_id, job_name, build_number, test_name, "
                        "error_message, error_signature, classification, "
                        "child_job_name, child_build_number) "
                        "VALUES (?, ?, 1, ?, 'err', 'sig', 'FLAKY', ?, 1)",
                        (job_id, job_name, test_name, job_name),
                    )
                    if reviewed:
                        await db.execute(
                            "INSERT INTO failure_reviews "
                            "(job_id, test_name, reviewed, username, updated_at) "
                            "VALUES (?, ?, 1, 'reviewer', ?)",
                            (job_id, test_name, created_at),
                        )
                        await db.execute(
                            "INSERT INTO test_classifications "
                            "(job_id, job_name, test_name, child_build_number, "
                            "classification, pattern, original_classification, "
                            "original_pattern, created_by, created_at, visible) "
                            "VALUES (?, ?, ?, 1, 'PRODUCT BUG', '', 'FLAKY', '', "
                            "'reviewer', ?, 1)",
                            (job_id, job_name, test_name, created_at),
                        )
                    await db.commit()
                await storage.add_comment(
                    job_id,
                    test_name,
                    f"GitHub Issue: [bug {job_name}](https://github.com/org/repo/issues/1)",
                    username=submitter,
                )
                async with storage._connect_db() as db:
                    await db.execute(
                        "UPDATE comments SET created_at = ? WHERE job_id = ?",
                        (created_at, job_id),
                    )
                    await db.commit()

    asyncio.run(_seed())

    with patch.dict(os.environ, env, clear=True):
        clear_settings_cache()
        clear_db_settings_cache()
        from rootcoz.main import app

        with TestClient(app, headers=_ADMIN_HEADERS) as client:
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
            resp = client.put(
                "/api/admin/settings",
                json={"settings": {"tag_facets": json.dumps(facets_cfg)}},
            )
            assert resp.status_code == 200, resp.text
            yield client
    clear_settings_cache()
    clear_db_settings_cache()


class TestDashboardAndReportsParity:
    def test_dashboard_accepts_canonical_and_legacy_shapes(
        self, seeded_client: TestClient
    ) -> None:
        # Canonical repeatable shape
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
        # Legacy tags + from/to shape with repeatable team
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
        assert canonical.status_code == 200, canonical.text
        assert legacy.status_code == 200, legacy.text
        assert {j["job_id"] for j in canonical.json()["jobs"]} == {
            "job-aws-ocs",
            "job-bm-ocs",
        }
        assert canonical.json() == legacy.json()

    def test_dashboard_preserves_comma_bearing_labels_and_rejects_oversized_lists(
        self, seeded_client: TestClient, temp_db_path: Path
    ) -> None:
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
        resp = seeded_client.get(
            "/api/dashboard/filtered",
            params={"team": "team,one", "label": "platform,aws"},
        )
        assert resp.status_code == 200, resp.text
        assert [j["job_id"] for j in resp.json()["jobs"]] == ["job-comma"]

        # Empty canonical param overrides legacy alias (does not revive legacy tags)
        cleared = seeded_client.get(
            "/api/dashboard/filtered",
            params=[("label", ""), ("tags", "aws")],
        )
        assert cleared.status_code == 200, cleared.text
        assert len(cleared.json()["jobs"]) == 4

        # Too many repeated filter params are rejected with 400
        too_many = seeded_client.get(
            "/api/reports/totals",
            params=[("team", f"t{i}") for i in range(101)],
        )
        assert too_many.status_code == 400, too_many.text

    def test_dashboard_same_day_date_matches_sqlite_timestamp(
        self, seeded_client: TestClient
    ) -> None:
        resp = seeded_client.get(
            "/api/dashboard/filtered",
            params={"date_from": "2026-03-10", "date_to": "2026-03-10"},
        )
        assert resp.status_code == 200, resp.text
        assert {j["job_id"] for j in resp.json()["jobs"]} == {
            "job-aws-ocs",
            "job-aws-io2",
        }

    def test_reports_accept_both_canonical_and_legacy_dialects(
        self, seeded_client: TestClient
    ) -> None:
        endpoints = (
            "/api/reports/totals",
            "/api/reports/classification-overrides",
            "/api/reports/issues-created",
        )
        for path in endpoints:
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
            assert canonical.status_code == 200, (path, canonical.text)
            assert legacy.status_code == 200, (path, legacy.text)
            assert canonical.json() == legacy.json(), path

        # Verify the narrowed result set matches only job-aws-ocs across all three
        totals = seeded_client.get(
            "/api/reports/totals",
            params=[
                ("label", "aws"),
                ("label", "bare-metal"),
                ("exclude_label", "nightly"),
            ],
        ).json()
        assert {j["job_id"] for j in totals["jobs"]} == {"job-aws-ocs", "job-aws-io2"}

    def test_reports_support_search_filter(self, seeded_client: TestClient) -> None:
        totals = seeded_client.get("/api/reports/totals", params={"search": "cnv-bm"})
        assert totals.status_code == 200
        assert [j["job_id"] for j in totals.json()["jobs"]] == ["job-bm-ocs"]

        overrides = seeded_client.get(
            "/api/reports/classification-overrides", params={"search": "cnv-bm"}
        )
        assert overrides.status_code == 200
        assert [d["job_id"] for d in overrides.json()["details"]] == ["job-bm-ocs"]
        assert overrides.json()["total_reviewed"] == 1

        issues = seeded_client.get(
            "/api/reports/issues-created", params={"search": "mtv-aws-io2"}
        )
        assert issues.status_code == 200
        assert [i["job_id"] for i in issues.json()["issues"]] == ["job-aws-io2"]

    def test_dashboard_and_reports_facet_parity(
        self, seeded_client: TestClient
    ) -> None:
        # (AWS OR Bare metal) AND OCS RBD -> job-aws-ocs, job-bm-ocs
        dash = seeded_client.get(
            "/api/dashboard/filtered",
            params=[("label", "aws"), ("label", "bare-metal"), ("label", "ocs-rbd")],
        )
        rep = seeded_client.get(
            "/api/reports/totals",
            params=[("label", "aws"), ("label", "bare-metal"), ("label", "ocs-rbd")],
        )
        assert dash.status_code == 200 and rep.status_code == 200
        assert (
            {j["job_id"] for j in dash.json()["jobs"]}
            == {j["job_id"] for j in rep.json()["jobs"]}
            == {"job-aws-ocs", "job-bm-ocs"}
        )

    def test_dashboard_metadata_attached_only_from_matching_jobs(
        self, seeded_client: TestClient
    ) -> None:
        resp = seeded_client.get(
            "/api/dashboard/filtered",
            params={"team": "mtv", "tier": "tier1"},
        )
        assert resp.status_code == 200
        jobs = resp.json()["jobs"]
        assert len(jobs) == 1
        assert jobs[0]["job_id"] == "job-aws-ocs"
        assert jobs[0]["metadata"]["team"] == "mtv"
        assert jobs[0]["metadata"]["tier"] == "tier1"
        assert set(jobs[0]["metadata"]["labels"]) == {"aws", "ocs-rbd", "scheduled"}


class TestTestResultFilterHTTPParity:
    """End-to-end HTTP + SQLite tests for ``test_result`` across dashboard and reports."""

    def test_dashboard_and_reports_test_result_semantics_and_pre_limit_sql(
        self, temp_db_path: Path
    ) -> None:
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

        async def _seed() -> None:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                # Older failing jobs first, newer zero-failure jobs last so that
                # ORDER BY created_at DESC puts 0-failure jobs ahead of failing
                # jobs — proving LIMIT runs AFTER test_result SQL filtering.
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
                for job_id, job_name, created_at, payload, has_test_entry in specs:
                    await storage.save_result(
                        job_id,
                        f"https://jenkins.example.com/job/{job_name}/1/",
                        "completed",
                        payload,
                    )
                    if has_test_entry:
                        await storage.save_test_entries(
                            job_id, [{"test_name": "test_top_fail", "status": "failed"}]
                        )
                    async with storage._connect_db() as db:
                        await db.execute(
                            "UPDATE results SET created_at = ? WHERE job_id = ?",
                            (created_at, job_id),
                        )
                        await db.execute(
                            "INSERT INTO failure_history "
                            "(job_id, job_name, build_number, test_name, "
                            "error_message, error_signature, classification, "
                            "child_job_name, child_build_number) "
                            "VALUES (?, ?, 1, ?, 'err', 'sig', 'FLAKY', ?, 1)",
                            (job_id, job_name, f"t_{job_id}", job_name),
                        )
                        await db.execute(
                            "INSERT INTO failure_reviews "
                            "(job_id, test_name, reviewed, username, updated_at) "
                            "VALUES (?, ?, 1, 'rev', ?)",
                            (job_id, f"t_{job_id}", created_at),
                        )
                        await db.execute(
                            "INSERT INTO test_classifications "
                            "(job_id, job_name, test_name, child_build_number, "
                            "classification, pattern, original_classification, "
                            "original_pattern, created_by, created_at, visible) "
                            "VALUES (?, ?, ?, 1, 'PRODUCT BUG', '', 'FLAKY', '', "
                            "'rev', ?, 1)",
                            (job_id, job_name, f"t_{job_id}", created_at),
                        )
                        await db.commit()
                    await storage.add_comment(
                        job_id,
                        f"t_{job_id}",
                        f"GitHub Issue: [bug {job_id}](https://github.com/org/repo/issues/1)",
                        username="rev",
                    )

        asyncio.run(_seed())

        with (
            patch.object(storage, "DB_PATH", temp_db_path),
            patch.dict(os.environ, env, clear=True),
        ):
            clear_settings_cache()
            clear_db_settings_cache()
            from rootcoz.main import app

            with TestClient(app, headers=_ADMIN_HEADERS) as client:
                # 1. has_failures with limit=2: must return the 2 newest failing
                # jobs (skipping the 2 newer 0-failure jobs BEFORE LIMIT) and total=3.
                hf_page = client.get(
                    "/api/dashboard/filtered",
                    params={"test_result": "has_failures", "limit": 2},
                )
                assert hf_page.status_code == 200, hf_page.text
                assert hf_page.json()["total"] == 3
                assert [j["job_id"] for j in hf_page.json()["jobs"]] == [
                    "job-child-fail",
                    "job-console-fail",
                ]

                hf_all = client.get(
                    "/api/dashboard/filtered",
                    params={"test_result": "has_failures"},
                )
                assert {j["job_id"] for j in hf_all.json()["jobs"]} == {
                    "job-top-fail",
                    "job-console-fail",
                    "job-child-fail",
                }

                # 2. passed: failure_count == 0 AND passed_count > 0
                passed = client.get(
                    "/api/dashboard/filtered",
                    params={"test_result": "passed"},
                )
                assert passed.status_code == 200, passed.text
                assert [j["job_id"] for j in passed.json()["jobs"]] == [
                    "job-passed-only"
                ]

                # 3. no_failures: failure_count == 0 (passed + skipped-only/zero-test)
                nf = client.get(
                    "/api/dashboard/filtered",
                    params={"test_result": "no_failures"},
                )
                assert nf.status_code == 200, nf.text
                assert {j["job_id"] for j in nf.json()["jobs"]} == {
                    "job-passed-only",
                    "job-zero-tests",
                }

                # 4. all: no filter
                all_resp = client.get(
                    "/api/dashboard/filtered",
                    params={"test_result": "all"},
                )
                assert all_resp.status_code == 200, all_resp.text
                assert all_resp.json()["total"] == 5

                # 5. Invalid test_result -> 400 on dashboard and reports
                assert (
                    client.get(
                        "/api/dashboard/filtered", params={"test_result": "bogus"}
                    ).status_code
                    == 400
                )
                for rpath in (
                    "/api/reports/totals",
                    "/api/reports/classification-overrides",
                    "/api/reports/issues-created",
                ):
                    assert (
                        client.get(rpath, params={"test_result": "bogus"}).status_code
                        == 400
                    ), rpath

                # 6. Reports parity across all three endpoints
                rep_totals_hf = client.get(
                    "/api/reports/totals", params={"test_result": "has_failures"}
                )
                assert rep_totals_hf.status_code == 200, rep_totals_hf.text
                assert {j["job_id"] for j in rep_totals_hf.json()["jobs"]} == {
                    "job-top-fail",
                    "job-console-fail",
                    "job-child-fail",
                }

                rep_totals_passed = client.get(
                    "/api/reports/totals", params={"test_result": "passed"}
                )
                assert rep_totals_passed.status_code == 200, rep_totals_passed.text
                assert [j["job_id"] for j in rep_totals_passed.json()["jobs"]] == [
                    "job-passed-only"
                ]

                rep_overrides_hf = client.get(
                    "/api/reports/classification-overrides",
                    params={"test_result": "has_failures"},
                )
                assert rep_overrides_hf.status_code == 200, rep_overrides_hf.text
                assert {d["job_id"] for d in rep_overrides_hf.json()["details"]} == {
                    "job-top-fail",
                    "job-console-fail",
                    "job-child-fail",
                }

                rep_overrides_passed = client.get(
                    "/api/reports/classification-overrides",
                    params={"test_result": "passed"},
                )
                assert rep_overrides_passed.status_code == 200, (
                    rep_overrides_passed.text
                )
                assert [
                    d["job_id"] for d in rep_overrides_passed.json()["details"]
                ] == ["job-passed-only"]

                rep_issues_hf = client.get(
                    "/api/reports/issues-created",
                    params={"test_result": "has_failures"},
                )
                assert rep_issues_hf.status_code == 200, rep_issues_hf.text
                assert {i["job_id"] for i in rep_issues_hf.json()["issues"]} == {
                    "job-top-fail",
                    "job-console-fail",
                    "job-child-fail",
                }

                rep_issues_passed = client.get(
                    "/api/reports/issues-created",
                    params={"test_result": "passed"},
                )
                assert rep_issues_passed.status_code == 200, rep_issues_passed.text
                assert [i["job_id"] for i in rep_issues_passed.json()["issues"]] == [
                    "job-passed-only"
                ]

                # 7. Zero writes during GET /api/dashboard/filtered
                async def _data_version() -> int:
                    with patch.object(storage, "DB_PATH", temp_db_path):
                        async with storage._connect_db() as db:
                            row = await (
                                await db.execute("PRAGMA data_version")
                            ).fetchone()
                            return row[0]

                before_ver = asyncio.run(_data_version())
                assert (
                    client.get(
                        "/api/dashboard/filtered",
                        params={"test_result": "has_failures"},
                    ).status_code
                    == 200
                )
                after_ver = asyncio.run(_data_version())
                assert after_ver == before_ver
        clear_settings_cache()
        clear_db_settings_cache()

    def test_legacy_unbackfilled_rows_filtered_accurately_before_backfill(
        self, temp_db_path: Path
    ) -> None:
        """Before backfill runs, denorm_version=2 rows with 0/0 counts filter accurately."""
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

        async def _seed_legacy() -> None:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                legacy_rows = [
                    (
                        "legacy-test-fail",
                        "svc-legacy-test-fail",
                        "2026-04-01 10:00:00",
                        {
                            "job_name": "svc-legacy-test-fail",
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
                        "svc-legacy-console-fail",
                        "2026-04-02 10:00:00",
                        {
                            "job_name": "svc-legacy-console-fail",
                            "build_number": 2,
                            "passed_count": 0,
                            "failures": [{"id": "f-2", "test_name": "console_error"}],
                        },
                        [],
                        True,
                    ),
                    (
                        "legacy-passed-only",
                        "svc-legacy-passed-only",
                        "2026-04-03 10:00:00",
                        {
                            "job_name": "svc-legacy-passed-only",
                            "build_number": 3,
                            "passed_count": 3,
                            "failures": [],
                        },
                        [{"test_name": "test_green", "status": "passed"}],
                        False,
                    ),
                    (
                        "legacy-zero-tests",
                        "svc-legacy-zero-tests",
                        "2026-04-04 10:00:00",
                        {
                            "job_name": "svc-legacy-zero-tests",
                            "build_number": 4,
                            "passed_count": 0,
                            "skipped_count": 2,
                            "failures": [],
                        },
                        [{"test_name": "test_skip", "status": "skipped"}],
                        False,
                    ),
                ]
                for (
                    job_id,
                    job_name,
                    created_at,
                    payload,
                    entries,
                    add_fh,
                ) in legacy_rows:
                    async with storage._connect_db() as db:
                        await db.execute(
                            "INSERT INTO results"
                            " (job_id, build_url, status, result_json, created_at,"
                            " job_name, build_number, failure_count, passed_count,"
                            " denorm_version)"
                            " VALUES (?, ?, 'completed', ?, ?, ?, ?, 0, 0, 2)",
                            (
                                job_id,
                                f"https://jenkins.example.com/job/{job_name}/1/",
                                json.dumps(payload),
                                created_at,
                                job_name,
                                payload["build_number"],
                            ),
                        )
                        if add_fh:
                            await db.execute(
                                "INSERT INTO failure_history"
                                " (job_id, job_name, build_number, test_name,"
                                " error_message, error_signature, classification,"
                                " child_job_name, child_build_number)"
                                " VALUES (?, ?, 1, ?, 'err', 'sig',"
                                " 'INFRASTRUCTURE', ?, 1)",
                                (job_id, job_name, f"t_{job_id}", job_name),
                            )
                            await db.execute(
                                "INSERT INTO test_classifications"
                                " (job_id, job_name, test_name, child_build_number,"
                                " classification, pattern, original_classification,"
                                " original_pattern, created_by, created_at, visible)"
                                " VALUES (?, ?, ?, 1, 'PRODUCT BUG', '', 'FLAKY', '',"
                                " 'rev', ?, 1)",
                                (job_id, job_name, f"t_{job_id}", created_at),
                            )
                        await db.execute(
                            "INSERT INTO failure_reviews"
                            " (job_id, test_name, reviewed, username, updated_at)"
                            " VALUES (?, ?, 1, 'rev', ?)",
                            (job_id, f"t_{job_id}", created_at),
                        )
                        await db.commit()
                    if entries:
                        await storage.save_test_entries(job_id, entries)
                    await storage.add_comment(
                        job_id,
                        f"t_{job_id}",
                        f"GitHub Issue: [bug {job_id}](https://github.com/org/repo/issues/1)",
                        username="rev",
                    )

        asyncio.run(_seed_legacy())

        async def _noop_backfill(*_args, **_kwargs) -> int:
            return 0

        with (
            patch.object(storage, "DB_PATH", temp_db_path),
            patch.dict(os.environ, env, clear=True),
        ):
            clear_settings_cache()
            clear_db_settings_cache()
            import rootcoz.main as main_mod

            # Keep legacy rows at denorm_version=2 (and keep legacy-test-fail
            # without failure_history so both fallback paths are tested separately).
            with (
                patch.object(main_mod, "backfill_results_denorm", _noop_backfill),
                patch.object(storage, "backfill_failure_history", _noop_backfill),
                TestClient(main_mod.app, headers=_ADMIN_HEADERS) as client,
            ):
                expected = {
                    "has_failures": {"legacy-test-fail", "legacy-console-fail"},
                    "passed": {"legacy-passed-only"},
                    "no_failures": {"legacy-passed-only", "legacy-zero-tests"},
                }
                expected_override_jobs = {
                    "has_failures": {"legacy-console-fail"},
                    "passed": set(),
                    "no_failures": set(),
                }
                for mode, expected_ids in expected.items():
                    dash = client.get(
                        "/api/dashboard/filtered", params={"test_result": mode}
                    )
                    assert dash.status_code == 200, (mode, dash.text)
                    assert {j["job_id"] for j in dash.json()["jobs"]} == expected_ids, (
                        f"dashboard mismatch for {mode}"
                    )

                    totals = client.get(
                        "/api/reports/totals", params={"test_result": mode}
                    )
                    assert totals.status_code == 200, (mode, totals.text)
                    assert {
                        j["job_id"] for j in totals.json()["jobs"]
                    } == expected_ids, f"reports/totals mismatch for {mode}"

                    overrides = client.get(
                        "/api/reports/classification-overrides",
                        params={"test_result": mode},
                    )
                    assert overrides.status_code == 200, (mode, overrides.text)
                    assert {
                        d["job_id"] for d in overrides.json()["details"]
                    } == expected_override_jobs[mode], (
                        f"reports/overrides mismatch for {mode}"
                    )
                    assert overrides.json()["total_reviewed"] == len(expected_ids), (
                        f"reports/overrides total_reviewed mismatch for {mode}"
                    )

                    issues = client.get(
                        "/api/reports/issues-created", params={"test_result": mode}
                    )
                    assert issues.status_code == 200, (mode, issues.text)
                    assert {
                        i["job_id"] for i in issues.json()["issues"]
                    } == expected_ids, f"reports/issues mismatch for {mode}"

        async def _verify_still_unbackfilled() -> tuple[
            list[tuple[str, int, int, int]], list[str]
        ]:
            with patch.object(storage, "DB_PATH", temp_db_path):
                async with storage._connect_db() as db:
                    rows = await (
                        await db.execute(
                            "SELECT job_id, denorm_version, failure_count, passed_count"
                            " FROM results ORDER BY job_id"
                        )
                    ).fetchall()
                    fh_rows = await (
                        await db.execute("SELECT job_id FROM failure_history")
                    ).fetchall()
                    return [tuple(r) for r in rows], [r[0] for r in fh_rows]

        states, fh_jobs = asyncio.run(_verify_still_unbackfilled())
        assert len(states) == 4
        assert all((ver, fc, pc) == (2, 0, 0) for _, ver, fc, pc in states)
        assert fh_jobs == ["legacy-console-fail"]
        clear_settings_cache()
        clear_db_settings_cache()

    def test_test_result_query_plans_use_test_count_and_pending_indexes(
        self, temp_db_path: Path
    ) -> None:
        """EXPLAIN QUERY PLAN uses MULTI-INDEX OR both before and after ANALYZE on a mixed-status DB."""

        async def _check_plans() -> dict[tuple[str, str, str], list[str]]:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                blob_payload = storage._encode_result_text(
                    json.dumps({"job_name": "j", "failures": [], "pad": "x" * 2048})
                )
                assert isinstance(blob_payload, bytes)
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
                        status = statuses[idx % len(statuses)]
                        fc = 0 if idx % 20 == 0 else 1
                        pc = 5 if idx % 40 == 0 else 0
                        await db.execute(
                            "INSERT INTO results"
                            " (job_id, status, result_json, failure_count,"
                            " passed_count, denorm_version)"
                            " VALUES (?, ?, ?, ?, ?, ?)",
                            (
                                f"plan-job-{idx}",
                                status,
                                blob_payload,
                                fc,
                                pc,
                                storage._RESULTS_DENORM_VERSION,
                            ),
                        )
                    # Add inline TEXT and pending BLOB rows so ANALYZE sees
                    # realistic non-empty partial index distributions.
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, status, result_json, failure_count,"
                        " passed_count, denorm_version)"
                        " VALUES ('plan-text-0', 'completed', '{\"failures\": [], \"passed_count\": 2}', 0, 2, ?)",
                        (storage._RESULTS_DENORM_VERSION,),
                    )
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, status, result_json, failure_count,"
                        " passed_count, denorm_version)"
                        " VALUES ('plan-pending-blob-0', 'completed', ?, 0, 0, 2)",
                        (blob_payload,),
                    )
                    await db.commit()

                    plans: dict[tuple[str, str, str], list[str]] = {}
                    for stage in ("pre_analyze", "post_analyze"):
                        if stage == "post_analyze":
                            await db.execute("ANALYZE")
                        for mode in ("has_failures", "passed", "no_failures"):
                            pred = job_filters.build_test_result_predicate(mode)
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
                                rows = await (await db.execute(sql)).fetchall()
                                plans[(stage, qkind, mode)] = [
                                    row["detail"] for row in rows
                                ]
                    return plans

        plans = asyncio.run(_check_plans())
        for stage in ("pre_analyze", "post_analyze"):
            for mode in ("has_failures", "passed", "no_failures"):
                count_joined = "\n".join(plans[(stage, "count", mode)])
                ctx = (stage, "count", mode, count_joined)
                assert "SCAN r" not in count_joined, ctx
                assert "idx_results_status_created" not in count_joined, ctx
                assert "MULTI-INDEX OR" in count_joined, ctx
                assert "idx_results_test_counts" in count_joined, ctx
                assert "idx_results_text_payload" in count_joined, ctx
                if mode in ("has_failures", "passed"):
                    assert "idx_results_denorm_pending_v3" in count_joined, ctx

            for mode in ("passed", "no_failures"):
                page_lines = plans[(stage, "page", mode)]
                page_joined = "\n".join(page_lines)
                ctx = (stage, "page", mode, page_joined)
                assert not any(line.strip() == "SCAN r" for line in page_lines), ctx
                assert "idx_results_status_created" not in page_joined, ctx
                assert (
                    "MULTI-INDEX OR" in page_joined
                    or "SCAN r USING INDEX idx_results_created_at" in page_joined
                ), ctx

        # Selective ordered-page queries keep MULTI-INDEX OR (never idx_results_status_created)
        assert "MULTI-INDEX OR" in "\n".join(plans[("post_analyze", "page", "passed")])
        assert "MULTI-INDEX OR" in "\n".join(
            plans[("pre_analyze", "page", "no_failures")]
        )

    def test_text_row_stale_failure_history_mixed_version_and_legacy_passed_no_entries(
        self, temp_db_path: Path
    ) -> None:
        """Findings #1, #3, #5: TEXT rows trust result_json before backfill runs."""

        async def _query_modes() -> dict[str, set[str]]:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                pending_blob = storage._encode_result_text(
                    json.dumps(
                        {
                            "job_name": "blob-pending",
                            "failures": [{"test_name": "t_blob_fail"}],
                            "pad": "x" * 2048,
                        }
                    )
                )
                assert isinstance(pending_blob, bytes)
                async with storage._connect_db() as db:
                    # Finding #1: Pending TEXT row whose result_json has NO failures,
                    # even with a leftover stale failure_history row from an older build.
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, status, result_json, failure_count, passed_count, denorm_version)"
                        " VALUES ('text-stale-fh', 'completed', ?, 0, 0, 2)",
                        (
                            json.dumps(
                                {
                                    "failures": [],
                                    "child_job_analyses": [],
                                    "passed_count": 5,
                                }
                            ),
                        ),
                    )
                    await db.execute(
                        "INSERT INTO failure_history"
                        " (job_id, job_name, build_number, test_name)"
                        " VALUES ('text-stale-fh', 'j', 1, 'old_resolved_test')"
                    )

                    # Finding #3a: Mixed-version denorm_version=3 TEXT row rewritten
                    # behind the version's back (columns say passed=5/fail=0, JSON has failure).
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, status, result_json, failure_count, passed_count, denorm_version)"
                        " VALUES ('mixed-now-failing', 'completed', ?, 0, 5, 3)",
                        (
                            json.dumps(
                                {
                                    "failures": [{"test_name": "new_failure"}],
                                    "passed_count": 5,
                                }
                            ),
                        ),
                    )

                    # Finding #3b: Mixed-version denorm_version=3 TEXT row with nested
                    # child_job_analyses failure while columns say passed=3/fail=0.
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, status, result_json, failure_count, passed_count, denorm_version)"
                        " VALUES ('mixed-child-failing', 'completed', ?, 0, 3, 3)",
                        (
                            json.dumps(
                                {
                                    "failures": [],
                                    "passed_count": 3,
                                    "child_job_analyses": [
                                        {
                                            "job_name": "child-1",
                                            "failures": [],
                                            "failed_children": [
                                                {
                                                    "job_name": "grandchild",
                                                    "failures": [
                                                        {"test_name": "nested_fail"}
                                                    ],
                                                }
                                            ],
                                        }
                                    ],
                                }
                            ),
                        ),
                    )

                    # Finding #3c: Mixed-version denorm_version=3 TEXT row rewritten
                    # to passing (columns say fail=2/passed=0, JSON has failures=[], passed_count=4).
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, status, result_json, failure_count, passed_count, denorm_version)"
                        " VALUES ('mixed-now-passing', 'completed', ?, 2, 0, 3)",
                        (
                            json.dumps(
                                {
                                    "failures": [],
                                    "passed_count": 4,
                                }
                            ),
                        ),
                    )

                    # Finding #5: Older historical passing job (denorm_version=0,
                    # columns 0/0, JSON passed_count=7, ZERO rows in test_entries).
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, status, result_json, failure_count, passed_count, denorm_version)"
                        " VALUES ('legacy-v0-passed-no-entries', 'completed', ?, 0, 0, 0)",
                        (json.dumps({"failures": [], "passed_count": 7}),),
                    )

                    # String passed_count="7" on TEXT row (also matches passed).
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, status, result_json, failure_count, passed_count, denorm_version)"
                        " VALUES ('legacy-v0-passed-str', 'completed', ?, 0, 0, 0)",
                        (json.dumps({"failures": [], "passed_count": "7"}),),
                    )

                    # TEXT row omitting failures and child_job_analyses keys entirely
                    # (must not trip SQL NULL three-valued logic on NOT text_has_fail).
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, status, result_json, failure_count, passed_count, denorm_version)"
                        " VALUES ('text-omitted-keys', 'completed', ?, 0, 0, 0)",
                        (json.dumps({"passed_count": 6}),),
                    )

                    # Malformed JSON TEXT row: must not raise; falls back to columns.
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, status, result_json, failure_count, passed_count, denorm_version)"
                        " VALUES ('malformed-text-fail', 'completed', '{not-json', 1, 0, 3)"
                    )

                    # Pending v2 BLOB row (not TEXT): uses test_entries/failure_history fallback.
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, status, result_json, failure_count, passed_count, denorm_version)"
                        " VALUES ('pending-blob-fail', 'completed', ?, 0, 0, 2)",
                        (pending_blob,),
                    )
                    await db.execute(
                        "INSERT INTO test_entries (job_id, test_name, status)"
                        " VALUES ('pending-blob-fail', 't_blob_fail', 'failed')"
                    )
                    await db.commit()

                    results: dict[str, set[str]] = {}
                    for mode in ("has_failures", "passed", "no_failures"):
                        pred = job_filters.build_test_result_predicate(mode)
                        rows = await (
                            await db.execute(
                                f"SELECT r.job_id FROM results r WHERE {pred}"
                            )
                        ).fetchall()
                        results[mode] = {row["job_id"] for row in rows}
                    return results

        matched = asyncio.run(_query_modes())
        assert matched["has_failures"] == {
            "mixed-now-failing",
            "mixed-child-failing",
            "malformed-text-fail",
            "pending-blob-fail",
        }
        assert matched["passed"] == {
            "text-stale-fh",
            "mixed-now-passing",
            "legacy-v0-passed-no-entries",
            "legacy-v0-passed-str",
            "text-omitted-keys",
        }
        assert matched["no_failures"] == {
            "text-stale-fh",
            "mixed-now-passing",
            "legacy-v0-passed-no-entries",
            "legacy-v0-passed-str",
            "text-omitted-keys",
        }

    def test_sql_identifier_validation_and_standalone_text_passed_count_sql(
        self, temp_db_path: Path
    ) -> None:
        """Invalid SQL identifiers raise ValueError; text_passed_count_sql handles edge JSON safely."""
        for bad in (
            "",
            "1col",
            "r; DROP TABLE results",
            "r.a.b",
            "r.result_json\n",
            "r -- comment",
        ):
            with pytest.raises(ValueError, match="Invalid SQL identifier"):
                job_filters.text_passed_count_sql(bad)

        for bad_alias in (
            "",
            "1r",
            "r.sub",
            "r; DROP TABLE results",
            "r\n",
        ):
            with pytest.raises(ValueError, match="Invalid SQL identifier"):
                job_filters.build_test_result_predicate(
                    "passed", results_alias=bad_alias
                )
            with pytest.raises(ValueError, match="Invalid SQL identifier"):
                job_filters.build_test_result_predicate("all", results_alias=bad_alias)

        assert job_filters.text_passed_count_sql("result_json")
        assert job_filters.text_passed_count_sql("r.result_json")

        async def _eval_cases() -> dict[str, int]:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                blob_payload = storage._encode_result_text(
                    json.dumps({"passed_count": 99, "pad": "x" * 2048})
                )
                assert isinstance(blob_payload, bytes)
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
                    ("blob-val", blob_payload),
                ]
                expr = job_filters.text_passed_count_sql("r.result_json")
                async with storage._connect_db() as db:
                    for jid, payload in cases:
                        await db.execute(
                            "INSERT INTO results (job_id, status, result_json)"
                            " VALUES (?, 'completed', ?)",
                            (jid, payload),
                        )
                    await db.commit()
                    rows = await (
                        await db.execute(
                            f"SELECT r.job_id, {expr} AS pc FROM results r"
                        )
                    ).fetchall()
                    return {row["job_id"]: row["pc"] for row in rows}

        got = asyncio.run(_eval_cases())
        assert got == {
            "pos-int": 4,
            "zero-int": 0,
            "neg-int": 0,
            "pos-str": 9,
            "zero-str": 0,
            "neg-str": 0,
            "alpha-str": 0,
            "blank-str": 0,
            "missing-key": 0,
            "malformed-json": 0,
            "json-array": 0,
            "json-scalar": 0,
            "null-val": 0,
            "blob-val": 0,
        }

    def test_test_result_non_completed_exclusion_and_dashboard_reports_parity(
        self, temp_db_path: Path
    ) -> None:
        """Issue #688: passed & no_failures exclude all 6 non-completed statuses across Dashboard and Reports."""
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

        async def _seed() -> None:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                jobs: list[tuple[str, str, dict[str, Any]]] = [
                    (
                        "completed-passed",
                        "completed",
                        {
                            "job_name": "job-completed-passed",
                            "build_number": 1,
                            "failures": [],
                            "passed_count": 3,
                        },
                    ),
                    (
                        "completed-zero",
                        "completed",
                        {
                            "job_name": "job-completed-zero",
                            "build_number": 2,
                            "failures": [],
                            "passed_count": 0,
                        },
                    ),
                    (
                        "completed-fail",
                        "completed",
                        {
                            "job_name": "job-completed-fail",
                            "build_number": 3,
                            "failures": [{"test_name": "t_comp_fail"}],
                            "passed_count": 1,
                        },
                    ),
                    (
                        "failed-zero-err",
                        "failed",
                        {
                            "job_name": "job-failed-zero",
                            "build_number": 4,
                            "error": "Jenkins unreachable",
                        },
                    ),
                    (
                        "failed-with-fail",
                        "failed",
                        {
                            "job_name": "job-failed-with-fail",
                            "build_number": 5,
                            "failures": [{"test_name": "t_failed_run"}],
                        },
                    ),
                    (
                        "aborted-zero",
                        "aborted",
                        {"job_name": "job-aborted", "build_number": 6},
                    ),
                    (
                        "running-passed",
                        "running",
                        {
                            "job_name": "job-running",
                            "build_number": 7,
                            "failures": [],
                            "passed_count": 2,
                        },
                    ),
                    (
                        "pending-zero",
                        "pending",
                        {"job_name": "job-pending", "build_number": 8},
                    ),
                    (
                        "waiting-zero",
                        "waiting",
                        {"job_name": "job-waiting", "build_number": 9},
                    ),
                    (
                        "timeout-zero",
                        "timeout",
                        {"job_name": "job-timeout", "build_number": 10},
                    ),
                ]
                for job_id, status, payload in jobs:
                    await storage.save_result(job_id, status=status, result=payload)
                    await storage.add_comment(
                        job_id,
                        "test_x",
                        f"GitHub Issue: [bug](https://github.com/org/repo/issues/{payload['build_number']})",
                        username="tester",
                    )

                async with storage._connect_db() as db:
                    # Stale failing test_entries row on failed-zero-err
                    await db.execute(
                        "INSERT INTO test_entries (job_id, test_name, status)"
                        " VALUES ('failed-zero-err', 'stale_test', 'failed')"
                    )
                    # Override + review + failure_history rows on every job so
                    # classification-overrides sees all candidates unless filtered out
                    for job_id, _status, payload in jobs:
                        await db.execute(
                            "INSERT INTO failure_history"
                            " (job_id, job_name, build_number, test_name,"
                            " child_job_name, child_build_number)"
                            " VALUES (?, ?, ?, 'test_x', '', 0)",
                            (job_id, payload["job_name"], payload["build_number"]),
                        )
                        await db.execute(
                            "INSERT INTO failure_reviews"
                            " (job_id, test_name, reviewed, username)"
                            " VALUES (?, 'test_x', 1, 'reviewer')",
                            (job_id,),
                        )
                        await db.execute(
                            "INSERT INTO test_classifications"
                            " (job_id, job_name, test_name, child_build_number,"
                            " classification, pattern, original_classification,"
                            " original_pattern, created_by, visible)"
                            " VALUES (?, '', 'test_x', 0, 'PRODUCT BUG', '',"
                            " 'FLAKY', '', 'reviewer', 1)",
                            (job_id,),
                        )
                    await db.commit()

        with (
            patch.object(storage, "DB_PATH", temp_db_path),
            patch.dict(os.environ, env, clear=True),
        ):
            clear_settings_cache()
            clear_db_settings_cache()
            from rootcoz.main import app

            with TestClient(app, headers=_ADMIN_HEADERS) as client:
                # Seed AFTER lifespan startup so running/pending/waiting jobs
                # are not converted to 'failed' by startup orphan recovery.
                asyncio.run(_seed())

                async def _check_statuses() -> set[str]:
                    async with storage._connect_db() as db:
                        rows = await (
                            await db.execute("SELECT DISTINCT status FROM results")
                        ).fetchall()
                        return {row["status"] for row in rows}

                assert asyncio.run(_check_statuses()) == {
                    "completed",
                    "failed",
                    "aborted",
                    "running",
                    "pending",
                    "waiting",
                    "timeout",
                }
                # 1. no_failures excludes all 6 non-completed statuses and matches Reports totals
                dash_nf = client.get(
                    "/api/dashboard/filtered", params={"test_result": "no_failures"}
                )
                assert dash_nf.status_code == 200, dash_nf.text
                dash_nf_ids = {j["job_id"] for j in dash_nf.json()["jobs"]}
                assert dash_nf_ids == {"completed-passed", "completed-zero"}

                rep_nf = client.get(
                    "/api/reports/totals", params={"test_result": "no_failures"}
                )
                assert rep_nf.status_code == 200, rep_nf.text
                rep_nf_ids = {j["job_id"] for j in rep_nf.json()["jobs"]}
                assert dash_nf_ids == rep_nf_ids

                # 2. passed excludes the running job with passed_count=2
                dash_passed = client.get(
                    "/api/dashboard/filtered", params={"test_result": "passed"}
                )
                assert dash_passed.status_code == 200, dash_passed.text
                assert {j["job_id"] for j in dash_passed.json()["jobs"]} == {
                    "completed-passed"
                }

                rep_passed = client.get(
                    "/api/reports/totals", params={"test_result": "passed"}
                )
                assert rep_passed.status_code == 200, rep_passed.text
                assert {j["job_id"] for j in rep_passed.json()["jobs"]} == {
                    "completed-passed"
                }

                # 3. has_failures retains non-completed failed job with failure_count=1
                dash_hf = client.get(
                    "/api/dashboard/filtered", params={"test_result": "has_failures"}
                )
                assert dash_hf.status_code == 200, dash_hf.text
                assert {j["job_id"] for j in dash_hf.json()["jobs"]} == {
                    "completed-fail",
                    "failed-with-fail",
                }

                # 4. status=failed&test_result=no_failures -> empty
                contradiction = client.get(
                    "/api/dashboard/filtered",
                    params={"status": "failed", "test_result": "no_failures"},
                )
                assert contradiction.status_code == 200, contradiction.text
                assert contradiction.json()["total"] == 0
                assert contradiction.json()["jobs"] == []

                # 5. classification-overrides and issues-created exclude non-completed runs
                # even when status is omitted
                for rpath, list_key in (
                    ("/api/reports/classification-overrides", "details"),
                    ("/api/reports/issues-created", "issues"),
                ):
                    r_nf = client.get(rpath, params={"test_result": "no_failures"})
                    assert r_nf.status_code == 200, (rpath, r_nf.text)
                    assert {item["job_id"] for item in r_nf.json()[list_key]} == {
                        "completed-passed",
                        "completed-zero",
                    }, rpath

                    r_passed = client.get(rpath, params={"test_result": "passed"})
                    assert r_passed.status_code == 200, (rpath, r_passed.text)
                    assert {item["job_id"] for item in r_passed.json()[list_key]} == {
                        "completed-passed"
                    }, rpath

        clear_settings_cache()
        clear_db_settings_cache()


class TestReviewStatusNotReviewed:
    """Issue #695: review_status=not_reviewed excludes zero-failure runs and keeps index plans."""

    def test_review_status_not_reviewed_excludes_zero_failure_jobs(
        self, temp_db_path: Path
    ) -> None:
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

        async def _seed() -> None:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                # 1-3: Completed zero-failure runs
                await storage.save_result(
                    "all-passed-skipped",
                    status="completed",
                    result={
                        "job_name": "job-all-passed-skipped",
                        "build_number": 1,
                        "passed_count": 5,
                        "skipped_count": 2,
                        "failures": [],
                    },
                )
                await storage.save_result(
                    "skipped-only",
                    status="completed",
                    result={
                        "job_name": "job-skipped-only",
                        "build_number": 2,
                        "passed_count": 0,
                        "skipped_count": 4,
                        "failures": [],
                    },
                )
                await storage.save_result(
                    "zero-tests",
                    status="completed",
                    result={
                        "job_name": "job-zero-tests",
                        "build_number": 3,
                        "passed_count": 0,
                        "skipped_count": 0,
                        "failures": [],
                    },
                )
                # 7-12: Failing runs across shapes and review states
                await storage.save_result(
                    "unreviewed-top-fail",
                    status="completed",
                    result={
                        "job_name": "job-unreviewed-top-fail",
                        "build_number": 7,
                        "passed_count": 3,
                        "failures": [{"test_name": "test_top"}],
                    },
                )
                await storage.save_result(
                    "unreviewed-child-fail",
                    status="completed",
                    result={
                        "job_name": "job-unreviewed-child-fail",
                        "build_number": 8,
                        "passed_count": 0,
                        "failures": [],
                        "child_job_analyses": [
                            {
                                "job_name": "child-1",
                                "failures": [],
                                "failed_children": [
                                    {
                                        "job_name": "grandchild-1",
                                        "failures": [{"test_name": "test_nested"}],
                                    }
                                ],
                            }
                        ],
                    },
                )
                await storage.save_result(
                    "failed-with-fail",
                    status="failed",
                    result={
                        "job_name": "job-failed-with-fail",
                        "build_number": 9,
                        "failures": [{"test_name": "test_failed_run"}],
                    },
                )
                await storage.save_result(
                    "submitted-with-fail",
                    status="completed",
                    result={
                        "job_name": "job-submitted-with-fail",
                        "build_number": 10,
                        "analysis_state": "submitted",
                        "failures": [{"test_name": "test_submitted"}],
                    },
                )
                await storage.save_result(
                    "reviewed-fail",
                    status="completed",
                    result={
                        "job_name": "job-reviewed-fail",
                        "build_number": 11,
                        "failures": [{"test_name": "test_reviewed"}],
                    },
                )
                await storage.save_result(
                    "unmarked-fail",
                    status="completed",
                    result={
                        "job_name": "job-unmarked-fail",
                        "build_number": 12,
                        "failures": [{"test_name": "test_unmarked"}],
                    },
                )

                pending_blob_fail = storage._encode_result_text(
                    json.dumps(
                        {
                            "job_name": "job-v2-blob-fail",
                            "build_number": 14,
                            "failures": [{"test_name": "test_v2_fail"}],
                            "pad": "x" * 2048,
                        }
                    )
                )
                pending_blob_pass = storage._encode_result_text(
                    json.dumps(
                        {
                            "job_name": "job-v2-blob-pass",
                            "build_number": 15,
                            "passed_count": 4,
                            "failures": [],
                            "pad": "y" * 2048,
                        }
                    )
                )
                assert isinstance(pending_blob_fail, bytes)
                assert isinstance(pending_blob_pass, bytes)

                async with storage._connect_db() as db:
                    # 4-6: NULL payload pending/running/failed rows
                    for jid, st in (
                        ("null-pending", "pending"),
                        ("null-running", "running"),
                        ("null-failed", "failed"),
                    ):
                        await db.execute(
                            "INSERT INTO results (job_id, job_name, status, result_json,"
                            " failure_count, passed_count, denorm_version)"
                            " VALUES (?, ?, ?, NULL, 0, 0, ?)",
                            (jid, f"job-{jid}", st, storage._RESULTS_DENORM_VERSION),
                        )

                    # Review rows: reviewed=1 for reviewed-fail, reviewed=0 for unmarked-fail
                    await db.execute(
                        "INSERT INTO failure_reviews (job_id, test_name, reviewed, username)"
                        " VALUES ('reviewed-fail', 'test_reviewed', 1, 'reviewer')"
                    )
                    await db.execute(
                        "INSERT INTO failure_reviews (job_id, test_name, reviewed, username)"
                        " VALUES ('unmarked-fail', 'test_unmarked', 0, 'reviewer')"
                    )

                    # 13: Inline TEXT 0-failure row with stale failure_history
                    await db.execute(
                        "INSERT INTO results (job_id, job_name, status, result_json,"
                        " failure_count, passed_count, denorm_version)"
                        " VALUES ('text-zero-stale-fh', 'job-text-zero', 'completed', ?, 0, 0, 2)",
                        (
                            json.dumps(
                                {
                                    "job_name": "job-text-zero",
                                    "failures": [],
                                    "child_job_analyses": [],
                                    "passed_count": 3,
                                }
                            ),
                        ),
                    )
                    await db.execute(
                        "INSERT INTO failure_history (job_id, job_name, build_number, test_name)"
                        " VALUES ('text-zero-stale-fh', 'job-text-zero', 13, 'stale_old_test')"
                    )

                    # 14-15: Legacy v2 BLOB failing vs passing
                    await db.execute(
                        "INSERT INTO results (job_id, job_name, status, result_json,"
                        " failure_count, passed_count, denorm_version)"
                        " VALUES ('pending-v2-blob-fail', 'job-v2-blob-fail', 'completed', ?, 0, 0, 2)",
                        (pending_blob_fail,),
                    )
                    await db.execute(
                        "INSERT INTO test_entries (job_id, test_name, status)"
                        " VALUES ('pending-v2-blob-fail', 'test_v2_fail', 'failed')"
                    )
                    await db.execute(
                        "INSERT INTO results (job_id, job_name, status, result_json,"
                        " failure_count, passed_count, denorm_version)"
                        " VALUES ('pending-v2-blob-pass', 'job-v2-blob-pass', 'completed', ?, 0, 0, 2)",
                        (pending_blob_pass,),
                    )
                    await db.execute(
                        "INSERT INTO test_entries (job_id, test_name, status)"
                        " VALUES ('pending-v2-blob-pass', 'test_v2_pass', 'passed')"
                    )
                    await db.commit()

        with (
            patch.object(storage, "DB_PATH", temp_db_path),
            patch.dict(os.environ, env, clear=True),
        ):
            clear_settings_cache()
            clear_db_settings_cache()
            from rootcoz.main import app

            with TestClient(app, headers=_ADMIN_HEADERS) as client:
                # Seed after lifespan startup so pending/running rows stay intact
                asyncio.run(_seed())

                expected_not_reviewed = {
                    "unreviewed-top-fail",
                    "unreviewed-child-fail",
                    "failed-with-fail",
                    "submitted-with-fail",
                    "unmarked-fail",
                    "pending-v2-blob-fail",
                }

                # not_reviewed excludes all 0-failure runs (and reviewed runs)
                resp_nr = client.get(
                    "/api/dashboard/filtered",
                    params={"review_status": "not_reviewed"},
                )
                assert resp_nr.status_code == 200, resp_nr.text
                assert resp_nr.json()["total"] == len(expected_not_reviewed)
                assert {
                    j["job_id"] for j in resp_nr.json()["jobs"]
                } == expected_not_reviewed

                # Combined with passed / no_failures -> empty set
                for tr in ("passed", "no_failures"):
                    resp_empty = client.get(
                        "/api/dashboard/filtered",
                        params={"review_status": "not_reviewed", "test_result": tr},
                    )
                    assert resp_empty.status_code == 200, resp_empty.text
                    assert resp_empty.json()["total"] == 0
                    assert resp_empty.json()["jobs"] == []

                # Combined with has_failures -> same unreviewed failing jobs
                resp_hf = client.get(
                    "/api/dashboard/filtered",
                    params={
                        "review_status": "not_reviewed",
                        "test_result": "has_failures",
                    },
                )
                assert resp_hf.status_code == 200, resp_hf.text
                assert resp_hf.json()["total"] == len(expected_not_reviewed)
                assert {
                    j["job_id"] for j in resp_hf.json()["jobs"]
                } == expected_not_reviewed

                # reviewed still returns only reviewed-fail
                resp_rev = client.get(
                    "/api/dashboard/filtered",
                    params={"review_status": "reviewed"},
                )
                assert resp_rev.status_code == 200, resp_rev.text
                assert resp_rev.json()["total"] == 1
                assert [j["job_id"] for j in resp_rev.json()["jobs"]] == [
                    "reviewed-fail"
                ]

                # all returns all 15 rows
                resp_all = client.get(
                    "/api/dashboard/filtered",
                    params={"review_status": "all"},
                )
                assert resp_all.status_code == 200, resp_all.text
                assert resp_all.json()["total"] == 15

                # invalid value returns 400
                resp_bad = client.get(
                    "/api/dashboard/filtered",
                    params={"review_status": "bogus"},
                )
                assert resp_bad.status_code == 400

        clear_settings_cache()
        clear_db_settings_cache()

    def test_review_status_not_reviewed_query_plans(self, temp_db_path: Path) -> None:
        """EXPLAIN QUERY PLAN for not_reviewed avoids bare SCAN r pre- and post-ANALYZE."""

        async def _check_plans() -> dict[tuple[str, str], list[str]]:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                blob_payload = storage._encode_result_text(
                    json.dumps({"job_name": "j", "failures": [], "pad": "x" * 2048})
                )
                assert isinstance(blob_payload, bytes)
                async with storage._connect_db() as db:
                    for idx in range(500):
                        fc = 1 if idx % 10 == 0 else 0
                        pc = 0 if fc else 5
                        await db.execute(
                            "INSERT INTO results"
                            " (job_id, status, result_json, failure_count,"
                            " passed_count, denorm_version)"
                            " VALUES (?, 'completed', ?, ?, ?, ?)",
                            (
                                f"nr-plan-job-{idx}",
                                blob_payload,
                                fc,
                                pc,
                                storage._RESULTS_DENORM_VERSION,
                            ),
                        )
                        if fc and idx % 20 == 0:
                            await db.execute(
                                "INSERT INTO failure_reviews"
                                " (job_id, test_name, reviewed, username)"
                                " VALUES (?, 'test_f', 1, 'rev')",
                                (f"nr-plan-job-{idx}",),
                            )
                    # Add inline TEXT and pending v2 BLOB rows for realistic ANALYZE stats
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, status, result_json, failure_count,"
                        " passed_count, denorm_version)"
                        " VALUES ('nr-plan-text-0', 'completed', '{\"failures\": [{\"test_name\": \"t\"}]}', 1, 0, ?)",
                        (storage._RESULTS_DENORM_VERSION,),
                    )
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, status, result_json, failure_count,"
                        " passed_count, denorm_version)"
                        " VALUES ('nr-plan-pending-blob-0', 'completed', ?, 0, 0, 2)",
                        (blob_payload,),
                    )
                    await db.commit()

                    pred = job_filters.build_review_status_predicate("not_reviewed")
                    plans: dict[tuple[str, str], list[str]] = {}
                    for stage in ("pre_analyze", "post_analyze"):
                        if stage == "post_analyze":
                            await db.execute("ANALYZE")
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
                            rows = await (await db.execute(sql)).fetchall()
                            plans[(stage, qkind)] = [row["detail"] for row in rows]
                    return plans

        plans = asyncio.run(_check_plans())
        for stage in ("pre_analyze", "post_analyze"):
            count_lines = plans[(stage, "count")]
            count_joined = "\n".join(count_lines)
            ctx_count = (stage, "count", count_joined)
            assert not any(line.strip() == "SCAN r" for line in count_lines), ctx_count
            assert "MULTI-INDEX OR" in count_joined, ctx_count
            assert "idx_results_test_counts" in count_joined, ctx_count
            assert "idx_results_denorm_pending_v3" in count_joined, ctx_count
            assert "idx_results_text_payload" in count_joined, ctx_count
            assert "sqlite_autoindex_failure_reviews_1" in count_joined, ctx_count

            page_lines = plans[(stage, "page")]
            page_joined = "\n".join(page_lines)
            ctx_page = (stage, "page", page_joined)
            assert not any(line.strip() == "SCAN r" for line in page_lines), ctx_page
            assert "sqlite_autoindex_failure_reviews_1" in page_joined, ctx_page
            assert (
                "MULTI-INDEX OR" in page_joined
                or "SCAN r USING INDEX idx_results_created_at" in page_joined
            ), ctx_page


class TestReviewStatusProgressFilters:
    """Issue #746: partially_reviewed, has_unreviewed, and fully_reviewed across all row classes."""

    def test_review_status_progress_e2e_all_row_classes_and_count_parity(
        self, temp_db_path: Path
    ) -> None:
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

        pad = "x" * 2048
        v3_payloads: dict[str, dict[str, Any]] = {
            "v3-zero-fail": {
                "job_name": "job-v3-zero",
                "build_number": 1,
                "passed_count": 5,
                "failures": [],
                "pad": pad,
            },
            "v3-zero-fail-stray-rev": {
                "job_name": "job-v3-zero-stray",
                "build_number": 2,
                "passed_count": 4,
                "failures": [],
                "pad": pad,
            },
            "v3-fail3-rev0": {
                "job_name": "job-v3-f3-r0",
                "build_number": 3,
                "failures": [
                    {"test_name": "t1"},
                    {"test_name": "t2"},
                    {"test_name": "t3"},
                ],
                "pad": pad,
            },
            "v3-fail3-rev1": {
                "job_name": "job-v3-f3-r1",
                "build_number": 4,
                "failures": [
                    {"test_name": "t1"},
                    {"test_name": "t2"},
                    {"test_name": "t3"},
                ],
                "pad": pad,
            },
            "v3-fail3-rev2": {
                "job_name": "job-v3-f3-r2",
                "build_number": 5,
                "failures": [
                    {"test_name": "t1"},
                    {"test_name": "t2"},
                    {"test_name": "t3"},
                ],
                "pad": pad,
            },
            "v3-fail3-rev3": {
                "job_name": "job-v3-f3-r3",
                "build_number": 6,
                "failures": [
                    {"test_name": "t1"},
                    {"test_name": "t2"},
                    {"test_name": "t3"},
                ],
                "pad": pad,
            },
            "v3-fail2-over-rev3": {
                "job_name": "job-v3-over",
                "build_number": 7,
                "failures": [{"test_name": "t1"}, {"test_name": "t2"}],
                "pad": pad,
            },
            "v3-fail1-rev1": {
                "job_name": "job-v3-f1-r1",
                "build_number": 8,
                "failures": [{"test_name": "t1"}],
                "pad": pad,
            },
            "v3-fail1-unmarked": {
                "job_name": "job-v3-f1-unmarked",
                "build_number": 9,
                "failures": [{"test_name": "t1"}],
                "pad": pad,
            },
        }
        v2_blob_payloads: dict[str, dict[str, Any]] = {
            "v2-blob-fh-console-partial": {
                "job_name": "job-v2-fh-partial",
                "build_number": 10,
                "failures": [
                    {"test_name": "t_test"},
                    {"test_name": "console_err"},
                ],
                "child_job_analyses": [
                    {
                        "job_name": "child-1",
                        "failures": [{"test_name": "child_fail"}],
                    }
                ],
                "pad": pad,
            },
            "v2-blob-fh-full": {
                "job_name": "job-v2-fh-full",
                "build_number": 11,
                "failures": [{"test_name": "t1"}, {"test_name": "console_err"}],
                "pad": pad,
            },
            "v2-blob-te-only-partial": {
                "job_name": "job-v2-te-partial",
                "build_number": 12,
                "analysis_state": "submitted",
                "failures": [{"test_name": "t1"}, {"test_name": "t2"}],
                "pad": pad,
            },
            "v2-blob-te-only-full": {
                "job_name": "job-v2-te-full",
                "build_number": 13,
                "analysis_state": "submitted",
                "failures": [{"test_name": "t1"}, {"test_name": "t2"}],
                "pad": pad,
            },
        }
        text_payloads: dict[str, dict[str, Any]] = {
            "text-top-partial": {
                "job_name": "job-text-top",
                "build_number": 14,
                "failures": [
                    {"test_name": "t1"},
                    {"test_name": "t2"},
                    {"test_name": "t3"},
                ],
            },
            # Missing $.failures key completely — guards NULL-safe sum
            "text-child-only-missing-top-partial": {
                "job_name": "job-text-child-only",
                "build_number": 15,
                "child_job_analyses": [
                    {
                        "job_name": "child-a",
                        "failures": [{"test_name": "c1"}, {"test_name": "c2"}],
                    }
                ],
            },
            "text-nested-failed-children-partial": {
                "job_name": "job-text-nested-partial",
                "build_number": 16,
                "failures": [{"test_name": "top1"}],
                "child_job_analyses": [
                    {
                        "job_name": "child-b",
                        "failures": [],
                        "failed_children": [
                            {
                                "job_name": "grandchild-b",
                                "failures": [
                                    {"test_name": "gc1"},
                                    {"test_name": "gc2"},
                                ],
                            }
                        ],
                    }
                ],
            },
            "text-nested-failed-children-full": {
                "job_name": "job-text-nested-full",
                "build_number": 17,
                "failures": [{"test_name": "top1"}],
                "child_job_analyses": [
                    {
                        "job_name": "child-c",
                        "failures": [],
                        "failed_children": [
                            {
                                "job_name": "grandchild-c",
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
        all_payloads: dict[str, dict[str, Any]] = {
            **v3_payloads,
            **v2_blob_payloads,
            **text_payloads,
        }

        async def _seed() -> dict[str, int]:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                for jid, payload in v3_payloads.items():
                    await storage.save_result(jid, status="completed", result=payload)
                    await storage.populate_failure_history(jid, payload)

                async with storage._connect_db() as db:
                    # Verify v3 rows are stored as compressed BLOBs
                    for jid in v3_payloads:
                        row = await (
                            await db.execute(
                                "SELECT typeof(result_json) AS t, denorm_version FROM results WHERE job_id = ?",
                                (jid,),
                            )
                        ).fetchone()
                        assert row["t"] == "blob", jid
                        assert row["denorm_version"] == storage._RESULTS_DENORM_VERSION

                    # Pending legacy v2 BLOBs with stale failure_count=0
                    for jid, payload in v2_blob_payloads.items():
                        blob = storage._encode_result_text(json.dumps(payload))
                        assert isinstance(blob, bytes)
                        await db.execute(
                            "INSERT INTO results (job_id, job_name, status, result_json,"
                            " failure_count, passed_count, denorm_version)"
                            " VALUES (?, ?, 'completed', ?, 0, 0, 2)",
                            (jid, payload["job_name"], blob),
                        )

                    # v2-blob-fh-console-partial: 3 failure_history rows (incl. console+child) vs only 1 failed test_entry
                    for tname, cjob in (
                        ("t_test", ""),
                        ("console_err", ""),
                        ("child_fail", "child-1"),
                    ):
                        await db.execute(
                            "INSERT INTO failure_history"
                            " (job_id, job_name, build_number, test_name, child_job_name, child_build_number)"
                            " VALUES ('v2-blob-fh-console-partial', 'job-v2-fh-partial', 10, ?, ?, 0)",
                            (tname, cjob),
                        )
                    await db.execute(
                        "INSERT INTO test_entries (job_id, test_name, status)"
                        " VALUES ('v2-blob-fh-console-partial', 't_test', 'failed')"
                    )

                    # v2-blob-fh-full: 2 failure_history rows
                    for tname in ("t1", "console_err"):
                        await db.execute(
                            "INSERT INTO failure_history"
                            " (job_id, job_name, build_number, test_name)"
                            " VALUES ('v2-blob-fh-full', 'job-v2-fh-full', 11, ?)",
                            (tname,),
                        )

                    # v2-blob-te-only-partial & full: ingest-only runs (no failure_history, only test_entries)
                    for jid in ("v2-blob-te-only-partial", "v2-blob-te-only-full"):
                        for tname in ("t1", "t2"):
                            await db.execute(
                                "INSERT INTO test_entries (job_id, test_name, status)"
                                " VALUES (?, ?, 'failed')",
                                (jid, tname),
                            )

                    # Inline TEXT rows with stale failure_count=0 to prove JSON expression is evaluated
                    for jid, payload in text_payloads.items():
                        await db.execute(
                            "INSERT INTO results (job_id, job_name, status, result_json,"
                            " failure_count, passed_count, denorm_version)"
                            " VALUES (?, ?, 'completed', ?, 0, 0, 2)",
                            (jid, payload["job_name"], json.dumps(payload)),
                        )

                    # Seed failure_reviews with proper child scoping matching each failure
                    reviews: list[tuple[str, str, str, int, int]] = [
                        ("v3-zero-fail-stray-rev", "stray", "", 0, 1),
                        ("v3-fail3-rev1", "t1", "", 0, 1),
                        ("v3-fail3-rev2", "t1", "", 0, 1),
                        ("v3-fail3-rev2", "t2", "", 0, 1),
                        ("v3-fail3-rev3", "t1", "", 0, 1),
                        ("v3-fail3-rev3", "t2", "", 0, 1),
                        ("v3-fail3-rev3", "t3", "", 0, 1),
                        ("v3-fail2-over-rev3", "t1", "", 0, 1),
                        ("v3-fail2-over-rev3", "t2", "", 0, 1),
                        ("v3-fail2-over-rev3", "t3_extra", "", 0, 1),
                        ("v3-fail1-rev1", "t1", "", 0, 1),
                        ("v3-fail1-unmarked", "t1", "", 0, 0),
                        ("v2-blob-fh-console-partial", "t_test", "", 0, 1),
                        ("v2-blob-fh-full", "t1", "", 0, 1),
                        ("v2-blob-fh-full", "console_err", "", 0, 1),
                        ("v2-blob-te-only-partial", "t1", "", 0, 1),
                        ("v2-blob-te-only-full", "t1", "", 0, 1),
                        ("v2-blob-te-only-full", "t2", "", 0, 1),
                        ("text-top-partial", "t1", "", 0, 1),
                        ("text-child-only-missing-top-partial", "c1", "child-a", 0, 1),
                        ("text-nested-failed-children-partial", "top1", "", 0, 1),
                        (
                            "text-nested-failed-children-partial",
                            "gc1",
                            "grandchild-b",
                            0,
                            1,
                        ),
                        ("text-nested-failed-children-full", "top1", "", 0, 1),
                        (
                            "text-nested-failed-children-full",
                            "gc1",
                            "grandchild-c",
                            0,
                            1,
                        ),
                        (
                            "text-nested-failed-children-full",
                            "gc2",
                            "grandchild-c",
                            0,
                            1,
                        ),
                    ]
                    for jid, tname, cjob, cbn, rev in reviews:
                        await db.execute(
                            "INSERT INTO failure_reviews"
                            " (job_id, test_name, child_job_name, child_build_number, reviewed, username)"
                            " VALUES (?, ?, ?, ?, ?, 'reviewer')",
                            (jid, tname, cjob, cbn, rev),
                        )
                    await db.commit()

                    # Parity check: SQL effective_failure_count_sql == storage.count_all_failures()
                    fail_expr = job_filters.effective_failure_count_sql("r")
                    rows = await (
                        await db.execute(
                            f"SELECT r.job_id, {fail_expr} AS fc FROM results r"
                        )
                    ).fetchall()
                    return {row["job_id"]: row["fc"] for row in rows}

        with (
            patch.object(storage, "DB_PATH", temp_db_path),
            patch.dict(os.environ, env, clear=True),
        ):
            clear_settings_cache()
            clear_db_settings_cache()
            from rootcoz.main import app

            with TestClient(app, headers=_ADMIN_HEADERS) as client:
                sql_counts = asyncio.run(_seed())

                # Exact parity with storage.count_all_failures() across all 17 rows
                for jid, payload in all_payloads.items():
                    assert sql_counts[jid] == storage.count_all_failures(payload), jid

                expected_not_reviewed = {
                    "v3-fail3-rev0",
                    "v3-fail1-unmarked",
                }
                expected_partially_reviewed = {
                    "v3-fail3-rev1",
                    "v3-fail3-rev2",
                    "v2-blob-fh-console-partial",
                    "v2-blob-te-only-partial",
                    "text-top-partial",
                    "text-child-only-missing-top-partial",
                    "text-nested-failed-children-partial",
                }
                expected_has_unreviewed = (
                    expected_not_reviewed | expected_partially_reviewed
                )
                expected_fully_reviewed = {
                    "v3-fail3-rev3",
                    "v3-fail2-over-rev3",
                    "v3-fail1-rev1",
                    "v2-blob-fh-full",
                    "v2-blob-te-only-full",
                    "text-nested-failed-children-full",
                }
                # #136 backward compatibility: reviewed = any job with >= 1 review record
                expected_reviewed = (
                    expected_partially_reviewed
                    | expected_fully_reviewed
                    | {"v3-zero-fail-stray-rev"}
                )

                for status_val, expected_ids in (
                    ("all", set(all_payloads)),
                    ("reviewed", expected_reviewed),
                    ("not_reviewed", expected_not_reviewed),
                    ("partially_reviewed", expected_partially_reviewed),
                    ("has_unreviewed", expected_has_unreviewed),
                    ("fully_reviewed", expected_fully_reviewed),
                ):
                    resp = client.get(
                        "/api/dashboard/filtered",
                        params={"review_status": status_val},
                    )
                    assert resp.status_code == 200, (status_val, resp.text)
                    got_ids = {j["job_id"] for j in resp.json()["jobs"]}
                    assert got_ids == expected_ids, status_val
                    assert resp.json()["total"] == len(expected_ids), status_val

                # Partition invariants: not_reviewed, partially_reviewed, fully_reviewed are disjoint
                assert not (expected_not_reviewed & expected_partially_reviewed)
                assert not (expected_not_reviewed & expected_fully_reviewed)
                assert not (expected_partially_reviewed & expected_fully_reviewed)

                # Invalid review_status -> 400
                bad = client.get(
                    "/api/dashboard/filtered",
                    params={"review_status": "bogus"},
                )
                assert bad.status_code == 400

        clear_settings_cache()
        clear_db_settings_cache()

    def test_review_status_progress_query_plans(self, temp_db_path: Path) -> None:
        """EXPLAIN QUERY PLAN confirms MULTI-INDEX OR pre- and post-ANALYZE for new review statuses."""

        async def _check_plans() -> dict[tuple[str, str, str], list[str]]:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                blob_payload = storage._encode_result_text(
                    json.dumps({"job_name": "j", "failures": [], "pad": "x" * 2048})
                )
                assert isinstance(blob_payload, bytes)
                async with storage._connect_db() as db:
                    # Selective failing distribution: 8% failing (40/500)
                    for idx in range(500):
                        fc = 3 if idx % 12 == 0 else 0
                        pc = 0 if fc else 5
                        await db.execute(
                            "INSERT INTO results"
                            " (job_id, status, result_json, failure_count,"
                            " passed_count, denorm_version)"
                            " VALUES (?, 'completed', ?, ?, ?, ?)",
                            (
                                f"rs-plan-job-{idx}",
                                blob_payload,
                                fc,
                                pc,
                                storage._RESULTS_DENORM_VERSION,
                            ),
                        )
                        if fc:
                            rev_n = (idx // 12) % 4  # 0, 1, 2, 3 reviews
                            for r_i in range(rev_n):
                                await db.execute(
                                    "INSERT INTO failure_reviews"
                                    " (job_id, test_name, reviewed, username)"
                                    " VALUES (?, ?, 1, 'rev')",
                                    (f"rs-plan-job-{idx}", f"test_f_{r_i}"),
                                )
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, status, result_json, failure_count,"
                        " passed_count, denorm_version)"
                        " VALUES ('rs-plan-text-0', 'completed',"
                        ' \'{"failures": [{"test_name": "t1"}, {"test_name": "t2"}]}\', 2, 0, ?)',
                        (storage._RESULTS_DENORM_VERSION,),
                    )
                    await db.execute(
                        "INSERT INTO results"
                        " (job_id, status, result_json, failure_count,"
                        " passed_count, denorm_version)"
                        " VALUES ('rs-plan-pending-blob-0', 'completed', ?, 0, 0, 2)",
                        (blob_payload,),
                    )
                    await db.commit()

                    statuses = (
                        "partially_reviewed",
                        "has_unreviewed",
                        "fully_reviewed",
                    )
                    plans: dict[tuple[str, str, str], list[str]] = {}
                    for stage in ("pre_analyze", "post_analyze"):
                        if stage == "post_analyze":
                            await db.execute("ANALYZE")
                        for status in statuses:
                            pred = job_filters.build_review_status_predicate(status)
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
                                rows = await (await db.execute(sql)).fetchall()
                                plans[(stage, status, qkind)] = [
                                    row["detail"] for row in rows
                                ]
                    return plans

        plans = asyncio.run(_check_plans())
        for stage in ("pre_analyze", "post_analyze"):
            for status in ("partially_reviewed", "has_unreviewed", "fully_reviewed"):
                count_lines = plans[(stage, status, "count")]
                count_joined = "\n".join(count_lines)
                ctx_count = (stage, status, "count", count_joined)
                assert not any(line.strip() == "SCAN r" for line in count_lines), (
                    ctx_count
                )
                assert "MULTI-INDEX OR" in count_joined, ctx_count
                assert "idx_results_test_counts" in count_joined, ctx_count
                assert "idx_results_denorm_pending_v3" in count_joined, ctx_count
                assert "idx_results_text_payload" in count_joined, ctx_count
                assert "sqlite_autoindex_failure_reviews_1" in count_joined, ctx_count

                page_lines = plans[(stage, status, "page")]
                page_joined = "\n".join(page_lines)
                ctx_page = (stage, status, "page", page_joined)
                assert not any(line.strip() == "SCAN r" for line in page_lines), (
                    ctx_page
                )
                assert "sqlite_autoindex_failure_reviews_1" in page_joined, ctx_page
                assert (
                    "MULTI-INDEX OR" in page_joined
                    or "SCAN r USING INDEX idx_results_created_at" in page_joined
                ), ctx_page

    def test_review_status_scoping_stale_reviews_and_duplicate_occurrences(
        self, temp_db_path: Path
    ) -> None:
        """Stale reviews after re-analysis, child scoping, blank username, and repeated occurrences."""
        pad = "p" * 2048

        async def _check() -> dict[str, set[str]]:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()

                # 1. Re-analyzed BLOB (failure_history): old t1 reviewed, re-analysis replaced with t2 -> 0/1 reviewed
                stale_blob_payload = {
                    "job_name": "reanalyzed-blob",
                    "build_number": 1,
                    "failures": [{"test_name": "t2"}],
                    "pad": pad,
                }
                await storage.save_result(
                    "stale-blob-0of1", status="completed", result=stale_blob_payload
                )
                await storage.populate_failure_history(
                    "stale-blob-0of1", stale_blob_payload
                )

                # 2. Re-analyzed BLOB (failure_history): 2 current failures (t1, t2), t1 reviewed + stale t_old reviewed -> 1/2 partial
                stale_partial_payload = {
                    "job_name": "reanalyzed-partial",
                    "build_number": 2,
                    "failures": [{"test_name": "t1"}, {"test_name": "t2"}],
                    "pad": pad,
                }
                await storage.save_result(
                    "stale-blob-1of2", status="completed", result=stale_partial_payload
                )
                await storage.populate_failure_history(
                    "stale-blob-1of2", stale_partial_payload
                )

                # 3. Ingest-only submitted BLOB (test_entries only): stale review t_old vs current t_curr -> 0/1 unreviewed
                submitted_stale_payload = {
                    "job_name": "submitted-stale",
                    "build_number": 3,
                    "analysis_state": "submitted",
                    "failures": [{"test_name": "t_curr"}],
                    "pad": pad,
                }
                await storage.save_result(
                    "stale-submitted-te",
                    status="completed",
                    result=submitted_stale_payload,
                )

                # 4. Inline TEXT: stale review t_old vs current t_new -> 0/1 unreviewed
                text_stale_payload = {
                    "job_name": "text-stale",
                    "build_number": 4,
                    "failures": [{"test_name": "t_new"}],
                }

                # 5. Repeated occurrences sharing 1 valid review (BLOB + failure_history) -> 2/2 fully_reviewed
                dup_blob_payload = {
                    "job_name": "dup-blob",
                    "build_number": 5,
                    "failures": [{"test_name": "t_dup"}, {"test_name": "t_dup"}],
                    "pad": pad,
                }
                await storage.save_result(
                    "dup-blob-full", status="completed", result=dup_blob_payload
                )
                await storage.populate_failure_history(
                    "dup-blob-full", dup_blob_payload
                )

                # 6. Repeated occurrences sharing 1 valid review (inline TEXT) -> 2/2 fully_reviewed
                dup_text_payload = {
                    "job_name": "dup-text",
                    "build_number": 6,
                    "failures": [{"test_name": "t_dup"}, {"test_name": "t_dup"}],
                }

                # 7. Child scoping: top-level review must NOT satisfy child failure -> 0/1 unreviewed
                child_wrong_scope_payload = {
                    "job_name": "child-wrong-scope",
                    "build_number": 7,
                    "failures": [],
                    "child_job_analyses": [
                        {
                            "job_name": "child-a",
                            "build_number": 5,
                            "failures": [{"test_name": "c1"}],
                        }
                    ],
                    "pad": pad,
                }
                await storage.save_result(
                    "child-wrong-scope",
                    status="completed",
                    result=child_wrong_scope_payload,
                )
                await storage.populate_failure_history(
                    "child-wrong-scope", child_wrong_scope_payload
                )

                # 8. Child scoping: wrong build number must NOT satisfy child failure -> 0/1 unreviewed
                child_wrong_bn_payload = {
                    "job_name": "child-wrong-bn",
                    "build_number": 8,
                    "failures": [],
                    "child_job_analyses": [
                        {
                            "job_name": "child-a",
                            "build_number": 5,
                            "failures": [{"test_name": "c1"}],
                        }
                    ],
                    "pad": pad,
                }
                await storage.save_result(
                    "child-wrong-bn",
                    status="completed",
                    result=child_wrong_bn_payload,
                )
                await storage.populate_failure_history(
                    "child-wrong-bn", child_wrong_bn_payload
                )

                # 9. Child scoping: wildcard build 0 DOES satisfy child build 5 -> 1/1 fully_reviewed
                child_wildcard_payload = {
                    "job_name": "child-wildcard",
                    "build_number": 9,
                    "failures": [],
                    "child_job_analyses": [
                        {
                            "job_name": "child-a",
                            "build_number": 5,
                            "failures": [{"test_name": "c1"}],
                        }
                    ],
                    "pad": pad,
                }
                await storage.save_result(
                    "child-wildcard-full",
                    status="completed",
                    result=child_wildcard_payload,
                )
                await storage.populate_failure_history(
                    "child-wildcard-full", child_wildcard_payload
                )

                # 10. Child scoping: exact build 5 DOES satisfy child build 5 -> 1/1 fully_reviewed
                child_exact_payload = {
                    "job_name": "child-exact",
                    "build_number": 10,
                    "failures": [],
                    "child_job_analyses": [
                        {
                            "job_name": "child-a",
                            "build_number": 5,
                            "failures": [{"test_name": "c1"}],
                        }
                    ],
                    "pad": pad,
                }
                await storage.save_result(
                    "child-exact-full",
                    status="completed",
                    result=child_exact_payload,
                )
                await storage.populate_failure_history(
                    "child-exact-full", child_exact_payload
                )

                # 11. Blank username (legacy incomplete review) must NOT count as reviewed -> 0/1 unreviewed
                blank_user_payload = {
                    "job_name": "blank-user",
                    "build_number": 11,
                    "failures": [{"test_name": "t1"}],
                    "pad": pad,
                }
                await storage.save_result(
                    "blank-username", status="completed", result=blank_user_payload
                )
                await storage.populate_failure_history(
                    "blank-username", blank_user_payload
                )

                async with storage._connect_db() as db:
                    await db.execute(
                        "INSERT INTO test_entries (job_id, test_name, status)"
                        " VALUES ('stale-submitted-te', 't_curr', 'failed')"
                    )
                    for jid, payload in (
                        ("stale-text-0of1", text_stale_payload),
                        ("dup-text-full", dup_text_payload),
                    ):
                        await db.execute(
                            "INSERT INTO results"
                            " (job_id, job_name, status, result_json, failure_count, passed_count, denorm_version)"
                            " VALUES (?, ?, 'completed', ?, 0, 0, 2)",
                            (jid, payload["job_name"], json.dumps(payload)),
                        )

                    review_rows = [
                        ("stale-blob-0of1", "t1", "", 0, 1, "alice"),
                        ("stale-blob-1of2", "t1", "", 0, 1, "alice"),
                        ("stale-blob-1of2", "t_old", "", 0, 1, "alice"),
                        ("stale-submitted-te", "t_old", "", 0, 1, "alice"),
                        ("stale-text-0of1", "t_old", "", 0, 1, "alice"),
                        ("dup-blob-full", "t_dup", "", 0, 1, "alice"),
                        ("dup-text-full", "t_dup", "", 0, 1, "alice"),
                        ("child-wrong-scope", "c1", "", 0, 1, "alice"),
                        ("child-wrong-bn", "c1", "child-a", 99, 1, "alice"),
                        ("child-wildcard-full", "c1", "child-a", 0, 1, "alice"),
                        ("child-exact-full", "c1", "child-a", 5, 1, "alice"),
                        ("blank-username", "t1", "", 0, 1, ""),
                    ]
                    await db.executemany(
                        "INSERT INTO failure_reviews"
                        " (job_id, test_name, child_job_name, child_build_number, reviewed, username)"
                        " VALUES (?, ?, ?, ?, ?, ?)",
                        review_rows,
                    )
                    await db.commit()

                results_by_status: dict[str, set[str]] = {}
                for status_val in (
                    "partially_reviewed",
                    "has_unreviewed",
                    "fully_reviewed",
                ):
                    listing = await storage.list_results_for_dashboard_filtered(
                        review_status=status_val, limit=0
                    )
                    results_by_status[status_val] = {
                        j["job_id"] for j in listing["jobs"]
                    }
                return results_by_status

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
        # Disjointness between has_unreviewed and fully_reviewed
        assert not (got["has_unreviewed"] & got["fully_reviewed"])

    def test_stale_failure_history_never_hides_unreviewed_runs(
        self, temp_db_path: Path
    ) -> None:
        """Stale failure_history after failed rewrite never hides unreviewed runs (e336ebf2)."""
        from rootcoz import main as main_mod

        pad = "p" * 2048

        async def _check() -> tuple[dict[str, set[str]], dict[str, int], int]:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()

                # 1. Exact Qodo scenario: reviewed t1 replaced by unreviewed t2, stale failure_history keeps t1 (count 1 == 1)
                p1 = {
                    "job_name": "stale-fh-replaced",
                    "build_number": 1,
                    "failures": [{"test_name": "t2"}],
                    "pad": pad,
                }
                await storage.save_result(
                    "stale-fh-replaced", status="completed", result=p1
                )

                # 2. Mixed new failures (t3 + console_err, count=2) with stale failure_history {t1, t2} (same count 2!)
                p2 = {
                    "job_name": "stale-fh-mixed-new",
                    "build_number": 2,
                    "failures": [
                        {"test_name": "t3"},
                        {"test_name": "Console failure"},
                    ],
                    "pad": pad,
                }
                await storage.save_result(
                    "stale-fh-mixed-new", status="completed", result=p2
                )

                # 3. Multiplicity changed: fresh {t1, t2, t2} vs stale failure_history {t1, t1, t2}, only t1 reviewed -> 1/3 partial
                p3 = {
                    "job_name": "stale-fh-multiplicity",
                    "build_number": 3,
                    "failures": [
                        {"test_name": "t1"},
                        {"test_name": "t2"},
                        {"test_name": "t2"},
                    ],
                    "pad": pad,
                }
                await storage.save_result(
                    "stale-fh-multiplicity", status="completed", result=p3
                )

                # 4. Re-analysis resolved all failures (failure_count=0) while stale failure_history keeps t1
                p4 = {
                    "job_name": "stale-fh-zero",
                    "build_number": 4,
                    "failures": [],
                    "pad": pad,
                }
                await storage.save_result(
                    "stale-fh-zero", status="completed", result=p4
                )

                # 5. Control: genuine fresh mixed JUnit + console run (both reviewed) -> fully_reviewed
                p5 = {
                    "job_name": "fresh-fh-mixed",
                    "build_number": 5,
                    "failures": [
                        {"test_name": "t1"},
                        {"test_name": "Console failure"},
                    ],
                    "pad": pad,
                }
                await storage.save_result(
                    "fresh-fh-mixed", status="completed", result=p5
                )
                await storage.populate_failure_history("fresh-fh-mixed", p5)

                async with storage._connect_db() as db:
                    await db.executemany(
                        "INSERT INTO failure_history"
                        " (job_id, job_name, build_number, test_name, error_signature)"
                        " VALUES (?, 'j', 1, ?, 'sig')",
                        [
                            ("stale-fh-replaced", "t1"),
                            ("stale-fh-mixed-new", "t1"),
                            ("stale-fh-mixed-new", "t2"),
                            ("stale-fh-multiplicity", "t1"),
                            ("stale-fh-multiplicity", "t1"),
                            ("stale-fh-multiplicity", "t2"),
                            ("stale-fh-zero", "t1"),
                        ],
                    )
                    await db.executemany(
                        "INSERT INTO test_entries (job_id, test_name, status)"
                        " VALUES (?, ?, 'failed')",
                        [
                            ("stale-fh-replaced", "t2"),
                            ("stale-fh-mixed-new", "t3"),
                            ("stale-fh-multiplicity", "t1"),
                            ("stale-fh-multiplicity", "t2"),
                            ("stale-fh-multiplicity", "t2"),
                            ("fresh-fh-mixed", "t1"),
                        ],
                    )
                    await db.executemany(
                        "INSERT INTO failure_reviews"
                        " (job_id, test_name, child_job_name, child_build_number, reviewed, username)"
                        " VALUES (?, ?, '', 0, 1, 'alice')",
                        [
                            ("stale-fh-replaced", "t1"),
                            ("stale-fh-mixed-new", "t1"),
                            ("stale-fh-mixed-new", "t2"),
                            ("stale-fh-multiplicity", "t1"),
                            ("stale-fh-zero", "t1"),
                            ("fresh-fh-mixed", "t1"),
                            ("fresh-fh-mixed", "Console failure"),
                        ],
                    )
                    await db.commit()

                results_by_status: dict[str, set[str]] = {}
                for status_val in (
                    "partially_reviewed",
                    "has_unreviewed",
                    "fully_reviewed",
                ):
                    listing = await storage.list_results_for_dashboard_filtered(
                        review_status=status_val, limit=0
                    )
                    results_by_status[status_val] = {
                        j["job_id"] for j in listing["jobs"]
                    }

                totals = await storage.get_report_totals(limit=0)
                reviewed_by_id = {
                    j["job_id"]: j["reviewed_count"] for j in totals["jobs"]
                }

                # Write-side guard: failed populate_failure_history defers to
                # atomic sync inside update_status so stale rows are replaced
                # with the fresh payload's failures (never cleared & left empty).
                with patch.object(
                    main_mod,
                    "populate_failure_history",
                    side_effect=RuntimeError("simulated insert failure"),
                ):
                    fh_synced = await main_mod._try_populate_failure_history(
                        "stale-fh-replaced", p1
                    )
                assert fh_synced is False
                await storage.update_status(
                    "stale-fh-replaced",
                    "completed",
                    p1,
                    sync_failure_history=not fh_synced,
                )
                async with storage._connect_db() as db:
                    synced_fh_tests = [
                        r[0]
                        for r in await (
                            await db.execute(
                                "SELECT test_name FROM failure_history WHERE job_id = 'stale-fh-replaced'"
                            )
                        ).fetchall()
                    ]

                return results_by_status, reviewed_by_id, synced_fh_tests

        got, reviewed_by_id, synced_fh_tests = asyncio.run(_check())
        assert got["partially_reviewed"] == {"stale-fh-multiplicity"}
        assert got["fully_reviewed"] == {"fresh-fh-mixed"}
        assert got["has_unreviewed"] == {
            "stale-fh-replaced",
            "stale-fh-mixed-new",
            "stale-fh-multiplicity",
        }
        assert not (got["has_unreviewed"] & got["fully_reviewed"])
        assert reviewed_by_id == {
            "stale-fh-replaced": 0,
            "stale-fh-mixed-new": 0,
            "stale-fh-multiplicity": 1,
            "stale-fh-zero": 0,
            "fresh-fh-mixed": 2,
        }
        assert synced_fh_tests == ["t2"]

    def test_nested_pipeline_reviewed_console_descendant_leaves_triage(
        self, temp_db_path: Path
    ) -> None:
        """Reviewed console-only leaf under intermediate JUnit child lands in fully_reviewed (8c9eabc7)."""
        pad = "p" * 2048

        async def _check() -> tuple[dict[str, set[str]], dict[str, int]]:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()

                # Exact Qodo 8c9eabc7 shape:
                # Intermediate child `mid-job#10` has 1 failed JUnit test entry
                # (delegates, so `failures=[]`), while its console-only leaf
                # `leaf-job#20` has 1 analyzed failure (`leaf-job#20`) and 0 failed test_entries.
                # Equal count (1 == 1) with disjoint scopes must NOT substitute test_entries.
                nested_payload = {
                    "job_name": "top-pipeline",
                    "build_number": 1,
                    "failures": [],
                    "child_job_analyses": [
                        {
                            "job_name": "mid-job",
                            "build_number": 10,
                            "failures": [],
                            "failed_children": [
                                {
                                    "job_name": "leaf-job",
                                    "build_number": 20,
                                    "failures": [{"test_name": "leaf-job#20"}],
                                }
                            ],
                        }
                    ],
                    "pad": pad,
                }
                await storage.save_result(
                    "nested-console-leaf", status="completed", result=nested_payload
                )
                await storage.populate_failure_history(
                    "nested-console-leaf", nested_payload
                )
                await storage.replace_job_test_entries(
                    "nested-console-leaf",
                    [],
                    [
                        (
                            "mid-job",
                            10,
                            [
                                {
                                    "test_name": "test_intermediate_fail",
                                    "duration": 1.0,
                                    "status": "failed",
                                }
                            ],
                        )
                    ],
                )

                # Multi-child variant: top-level failed test_entry + intermediate failed test_entry
                # + one JUnit leaf + one console-only leaf (both leaves reviewed -> fully_reviewed).
                mixed_nested_payload = {
                    "job_name": "top-pipeline-mixed",
                    "build_number": 2,
                    "failures": [],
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
                    "pad": pad,
                }
                await storage.save_result(
                    "nested-mixed-leaves",
                    status="completed",
                    result=mixed_nested_payload,
                )
                await storage.populate_failure_history(
                    "nested-mixed-leaves", mixed_nested_payload
                )
                await storage.replace_job_test_entries(
                    "nested-mixed-leaves",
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

                async with storage._connect_db() as db:
                    await db.executemany(
                        "INSERT INTO failure_reviews"
                        " (job_id, test_name, child_job_name, child_build_number, reviewed, username)"
                        " VALUES (?, ?, ?, ?, 1, 'alice')",
                        [
                            ("nested-console-leaf", "leaf-job#20", "leaf-job", 20),
                            (
                                "nested-mixed-leaves",
                                "test_leaf_junit",
                                "leaf-junit",
                                21,
                            ),
                            (
                                "nested-mixed-leaves",
                                "leaf-console#22",
                                "leaf-console",
                                22,
                            ),
                        ],
                    )
                    await db.commit()

                results_by_status: dict[str, set[str]] = {}
                for status_val in (
                    "partially_reviewed",
                    "has_unreviewed",
                    "fully_reviewed",
                ):
                    listing = await storage.list_results_for_dashboard_filtered(
                        review_status=status_val, limit=0
                    )
                    results_by_status[status_val] = {
                        j["job_id"] for j in listing["jobs"]
                    }

                totals = await storage.get_report_totals(limit=0)
                reviewed_by_id = {
                    j["job_id"]: j["reviewed_count"] for j in totals["jobs"]
                }
                return results_by_status, reviewed_by_id

        got, reviewed_by_id = asyncio.run(_check())
        assert got["fully_reviewed"] == {
            "nested-console-leaf",
            "nested-mixed-leaves",
        }
        assert got["has_unreviewed"] == set()
        assert got["partially_reviewed"] == set()
        assert reviewed_by_id == {
            "nested-console-leaf": 1,
            "nested-mixed-leaves": 2,
        }

    def test_new_child_scope_failures_remain_in_triage(
        self, temp_db_path: Path
    ) -> None:
        """Re-analysis moving failures to a new child scope never hides them from triage (1b1b3474)."""
        from rootcoz import main as main_mod

        pad = "p" * 2048

        async def _check() -> tuple[dict[str, set[str]], dict[str, int], int]:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()

                # 1. Read-side defense-in-depth: child-a#10 reviewed failure replaced by
                #    unreviewed child-b#20 failure (equal count 1 == 1) with stale failure_history.
                child_b_payload = {
                    "job_name": "pipe-child-swap",
                    "build_number": 1,
                    "failures": [],
                    "child_job_analyses": [
                        {
                            "job_name": "child-b",
                            "build_number": 20,
                            "failures": [{"test_name": "t_new_b"}],
                        }
                    ],
                    "pad": pad,
                }
                await storage.save_result(
                    "stale-child-swap", status="completed", result=child_b_payload
                )

                # 2. Read-side defense-in-depth: child-a#10 reviewed failure replaced by
                #    unreviewed top-level failure (equal count 1 == 1) with stale failure_history.
                top_new_payload = {
                    "job_name": "pipe-child-to-top",
                    "build_number": 2,
                    "failures": [{"test_name": "t_new_top"}],
                    "pad": pad,
                }
                await storage.save_result(
                    "stale-child-to-top", status="completed", result=top_new_payload
                )

                # 3. Read-side defense-in-depth: nested pipeline mid-job#10 -> leaf-old#20
                #    replaced by mid-job#10 -> leaf-new#30 (equal count 1 == 1).
                nested_new_leaf_payload = {
                    "job_name": "pipe-leaf-swap",
                    "build_number": 3,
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
                    "pad": pad,
                }
                await storage.save_result(
                    "stale-leaf-swap",
                    status="completed",
                    result=nested_new_leaf_payload,
                )

                # 4. Write-side atomic guard: same child job name, new build number
                #    (child-a#10 -> child-a#11) when pre-save populate_failure_history
                #    fails; update_status syncs failure_history atomically with results.
                old_same_child_payload = {
                    "job_name": "pipe-same-child-build",
                    "build_number": 4,
                    "failures": [],
                    "child_job_analyses": [
                        {
                            "job_name": "child-a",
                            "build_number": 10,
                            "failures": [{"test_name": "t_old_a10"}],
                        }
                    ],
                    "pad": pad,
                }
                await storage.save_result(
                    "atomic-same-child-build",
                    status="completed",
                    result=old_same_child_payload,
                )
                await storage.populate_failure_history(
                    "atomic-same-child-build", old_same_child_payload
                )

                new_same_child_payload = {
                    "job_name": "pipe-same-child-build",
                    "build_number": 4,
                    "failures": [],
                    "child_job_analyses": [
                        {
                            "job_name": "child-a",
                            "build_number": 11,
                            "failures": [{"test_name": "t_new_a11"}],
                        }
                    ],
                    "pad": pad,
                }
                with patch.object(
                    main_mod,
                    "populate_failure_history",
                    side_effect=RuntimeError("simulated rewrite failure"),
                ):
                    fh_synced = await main_mod._try_populate_failure_history(
                        "atomic-same-child-build", new_same_child_payload
                    )
                assert fh_synced is False
                await storage.replace_job_test_entries(
                    "atomic-same-child-build",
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
                    "atomic-same-child-build",
                    "completed",
                    new_same_child_payload,
                    sync_failure_history=not fh_synced,
                )

                async with storage._connect_db() as db:
                    synced_atomic_fh = [
                        (r[0], r[1], r[2])
                        for r in await (
                            await db.execute(
                                "SELECT test_name, child_job_name, child_build_number"
                                " FROM failure_history"
                                " WHERE job_id = 'atomic-same-child-build'"
                            )
                        ).fetchall()
                    ]
                    await db.executemany(
                        "INSERT INTO failure_history"
                        " (job_id, job_name, build_number, test_name,"
                        " child_job_name, child_build_number, error_signature)"
                        " VALUES (?, 'j', 1, ?, ?, ?, 'sig')",
                        [
                            ("stale-child-swap", "t_old_a", "child-a", 10),
                            ("stale-child-to-top", "t_old_a", "child-a", 10),
                            ("stale-leaf-swap", "t_leaf_old", "leaf-old", 20),
                        ],
                    )
                    await db.executemany(
                        "INSERT INTO test_entries"
                        " (job_id, child_job_name, child_build_number, test_name, status)"
                        " VALUES (?, ?, ?, ?, 'failed')",
                        [
                            ("stale-child-swap", "child-b", 20, "t_new_b"),
                            ("stale-child-to-top", "", 0, "t_new_top"),
                            ("stale-leaf-swap", "mid-job", 10, "t_mid"),
                            ("stale-leaf-swap", "leaf-new", 30, "t_leaf_new"),
                        ],
                    )
                    await db.executemany(
                        "INSERT INTO failure_reviews"
                        " (job_id, test_name, child_job_name, child_build_number, reviewed, username)"
                        " VALUES (?, ?, ?, ?, 1, 'alice')",
                        [
                            ("stale-child-swap", "t_old_a", "child-a", 10),
                            ("stale-child-to-top", "t_old_a", "child-a", 10),
                            ("stale-leaf-swap", "t_leaf_old", "leaf-old", 20),
                            ("atomic-same-child-build", "t_old_a10", "child-a", 10),
                        ],
                    )
                    await db.commit()

                results_by_status: dict[str, set[str]] = {}
                for status_val in (
                    "partially_reviewed",
                    "has_unreviewed",
                    "fully_reviewed",
                ):
                    listing = await storage.list_results_for_dashboard_filtered(
                        review_status=status_val, limit=0
                    )
                    results_by_status[status_val] = {
                        j["job_id"] for j in listing["jobs"]
                    }

                totals = await storage.get_report_totals(limit=0)
                reviewed_by_id = {
                    j["job_id"]: j["reviewed_count"] for j in totals["jobs"]
                }
                return results_by_status, reviewed_by_id, synced_atomic_fh

        got, reviewed_by_id, synced_atomic_fh = asyncio.run(_check())
        expected_ids = {
            "stale-child-swap",
            "stale-child-to-top",
            "stale-leaf-swap",
            "atomic-same-child-build",
        }
        assert synced_atomic_fh == [("t_new_a11", "child-a", 11)]
        assert got["has_unreviewed"] == expected_ids
        assert got["fully_reviewed"] == set()
        assert got["partially_reviewed"] == set()
        assert reviewed_by_id == dict.fromkeys(expected_ids, 0)

    def test_failure_history_mismatch_sql_linear_plan_and_large_pipeline_perf(
        self, temp_db_path: Path
    ) -> None:
        """Large pipelines with many intermediate failed test_entries stay linear and fast (c984cea9)."""
        pad = "p" * 2048

        async def _check() -> tuple[dict[str, list[str]], set[str], set[str], float]:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()
                # 5 large pipelines x (600 intermediate failed test_entries + 500 leaf failures)
                for idx in range(5):
                    jid = f"large-pipe-{idx}"
                    leaf_failures = [{"test_name": f"leaf_f_{k}"} for k in range(500)]
                    payload = {
                        "job_name": f"top-large-{idx}",
                        "build_number": idx + 1,
                        "failures": [],
                        "child_job_analyses": [
                            {
                                "job_name": "mid-stage",
                                "build_number": 100 + idx,
                                "failures": [],
                                "failed_children": [
                                    {
                                        "job_name": "leaf-console",
                                        "build_number": 200 + idx,
                                        "failures": leaf_failures,
                                    }
                                ],
                            }
                        ],
                        "pad": pad,
                    }
                    await storage.save_result(jid, status="completed", result=payload)
                    await storage.populate_failure_history(jid, payload)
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
                                    for k in range(600)
                                ],
                            )
                        ],
                    )
                async with storage._connect_db() as db:
                    await db.executemany(
                        "INSERT INTO failure_reviews"
                        " (job_id, test_name, child_job_name, child_build_number, reviewed, username)"
                        " VALUES (?, ?, 'leaf-console', ?, 1, 'alice')",
                        [
                            (f"large-pipe-{idx}", f"leaf_f_{k}", 200 + idx)
                            for idx in range(5)
                            for k in range(500)
                        ],
                    )
                    await db.commit()

                    plans: dict[str, list[str]] = {}
                    mismatch_sql = job_filters.failure_history_mismatch_sql(
                        "r.job_id", "r"
                    )
                    for stage in ("pre_analyze", "post_analyze"):
                        if stage == "post_analyze":
                            await db.execute("ANALYZE")
                        rows = await (
                            await db.execute(
                                f"EXPLAIN QUERY PLAN SELECT r.job_id FROM results r WHERE {mismatch_sql}"
                            )
                        ).fetchall()
                        plans[stage] = [row["detail"] for row in rows]

                t0 = time.perf_counter()
                full_listing = await storage.list_results_for_dashboard_filtered(
                    review_status="fully_reviewed", limit=0
                )
                unrev_listing = await storage.list_results_for_dashboard_filtered(
                    review_status="has_unreviewed", limit=0
                )
                elapsed = time.perf_counter() - t0
                return (
                    plans,
                    {j["job_id"] for j in full_listing["jobs"]},
                    {j["job_id"] for j in unrev_listing["jobs"]},
                    elapsed,
                )

        plans, full_ids, unrev_ids, elapsed = asyncio.run(_check())
        for stage, lines in plans.items():
            joined = "\n".join(lines)
            assert (
                "SEARCH te_chk USING INDEX idx_test_entries_job_status"
                " (job_id=? AND child_job_name=? AND child_build_number=? AND status=?)"
                in joined
            ), (stage, joined)
            assert (
                "SEARCH rcj USING COVERING INDEX sqlite_autoindex_result_child_jobs_1"
                " (job_id=? AND child_job_name=?)" in joined
            ), (stage, joined)
            assert (
                "SEARCH fh_chk USING COVERING INDEX idx_fh_job_context"
                " (job_id=? AND test_name=? AND child_job_name=? AND child_build_number=?)"
                in joined
            ), (stage, joined)
            assert (
                "SEARCH te_chk USING INDEX idx_test_entries_job_status (job_id=?)"
                not in joined
            ), (
                stage,
                joined,
            )
        assert full_ids == {f"large-pipe-{idx}" for idx in range(5)}
        assert unrev_ids == set()
        assert elapsed < 1.0, (
            f"Expected sub-second linear execution, got {elapsed:.3f}s"
        )

    def test_reprocessed_compressed_mixed_run_stays_fully_reviewed_on_history_retry(
        self, temp_db_path: Path
    ) -> None:
        """Reprocessing a compressed run with a reviewed console + JUnit failure must
        never publish without failure_history or drop back into triage (88d5d121)."""
        from rootcoz import main as main_mod

        pad = "p" * 2048

        async def _check() -> tuple[
            dict[str, set[str]], dict[str, tuple[int, int]], set[str], str, set[str]
        ]:
            with patch.object(storage, "DB_PATH", temp_db_path):
                await storage.init_db()

                mixed_payload = {
                    "job_name": "mixed-reprocess-job",
                    "build_number": 7,
                    "failures": [
                        {"test_name": "t_junit"},
                        {"test_name": "Console log failure"},
                    ],
                    "pad": pad,
                }
                await storage.save_result(
                    "mixed-reprocess", status="completed", result=mixed_payload
                )
                await storage.populate_failure_history("mixed-reprocess", mixed_payload)
                await storage.replace_job_test_entries(
                    "mixed-reprocess",
                    [{"test_name": "t_junit", "duration": 1.0, "status": "failed"}],
                    [],
                )
                async with storage._connect_db() as db:
                    await db.executemany(
                        "INSERT INTO failure_reviews"
                        " (job_id, test_name, child_job_name, child_build_number, reviewed, username)"
                        " VALUES ('mixed-reprocess', ?, '', 0, 1, 'alice')",
                        [("t_junit",), ("Console log failure",)],
                    )
                    await db.commit()

                # 1. Transient history rewrite failure during reprocessing:
                #    _try_populate_failure_history returns False WITHOUT deleting
                #    failure_history, and update_status(..., sync_failure_history=True)
                #    rewrites failure_history atomically with results.
                with patch.object(
                    main_mod,
                    "populate_failure_history",
                    side_effect=RuntimeError("transient history write error"),
                ):
                    fh_synced = await main_mod._try_populate_failure_history(
                        "mixed-reprocess", mixed_payload
                    )
                assert fh_synced is False
                await storage.update_status(
                    "mixed-reprocess",
                    "completed",
                    mixed_payload,
                    sync_failure_history=not fh_synced,
                )

                results_by_status: dict[str, set[str]] = {}
                for status_val in (
                    "fully_reviewed",
                    "has_unreviewed",
                    "partially_reviewed",
                ):
                    listing = await storage.list_results_for_dashboard_filtered(
                        review_status=status_val, limit=0
                    )
                    results_by_status[status_val] = {
                        j["job_id"] for j in listing["jobs"]
                    }

                totals = await storage.get_report_totals(limit=0)
                report_by_id = {
                    j["job_id"]: (j["failure_count"], j["reviewed_count"])
                    for j in totals["jobs"]
                }

                async with storage._connect_db() as db:
                    fh_names = {
                        r[0]
                        for r in await (
                            await db.execute(
                                "SELECT test_name FROM failure_history"
                                " WHERE job_id = 'mixed-reprocess'"
                            )
                        ).fetchall()
                    }

                # 2. Persistent history sync failure inside update_status rolls
                #    back the transaction instead of completing with empty history.
                await storage.update_status("mixed-reprocess", "running")
                with (
                    patch.object(
                        storage,
                        "_replace_failure_history_rows",
                        side_effect=RuntimeError("persistent db write error"),
                    ),
                    pytest.raises(RuntimeError, match="persistent db write error"),
                ):
                    await storage.update_status(
                        "mixed-reprocess",
                        "completed",
                        mixed_payload,
                        sync_failure_history=True,
                    )

                async with storage._connect_db() as db:
                    row_status = (
                        await (
                            await db.execute(
                                "SELECT status FROM results WHERE job_id = 'mixed-reprocess'"
                            )
                        ).fetchone()
                    )[0]
                    fh_after_rollback = {
                        r[0]
                        for r in await (
                            await db.execute(
                                "SELECT test_name FROM failure_history"
                                " WHERE job_id = 'mixed-reprocess'"
                            )
                        ).fetchall()
                    }

                return (
                    results_by_status,
                    report_by_id,
                    fh_names,
                    row_status,
                    fh_after_rollback,
                )

        got, report_by_id, fh_names, row_status, fh_after_rollback = asyncio.run(
            _check()
        )
        assert fh_names == {"t_junit", "Console log failure"}
        assert got["fully_reviewed"] == {"mixed-reprocess"}
        assert got["has_unreviewed"] == set()
        assert got["partially_reviewed"] == set()
        assert report_by_id == {"mixed-reprocess": (2, 2)}
        assert row_status == "running"
        assert fh_after_rollback == {"t_junit", "Console log failure"}
