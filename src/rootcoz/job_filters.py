"""Canonical backend contract for job filtering, filter presets, and SQL compilation.

Owns the single source of truth for:
- The allowlisted job filter keys (shared by Dashboard, Reports, and Presets).
- Query and preset parsing with backwards-compatible legacy alias normalization
  (``from``/``to`` -> ``date_from``/``date_to``, ``tags``/``exclude_tags`` ->
  ``label``/``exclude_label``, repeatable and CSV list shapes, ``review_status="all"``).
- Shared SQL predicate compilation (including #658 facet-grouped OR-within /
  AND-across label predicates) consumed by Dashboard listing, Reports queries,
  and metadata listing.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from rootcoz.tag_facets import TagFacet, partition_labels_by_facets

# ─── Canonical constants & allowlists ───────────────────────────────────────

FILTER_PRESET_PAGES: tuple[str, ...] = ("dashboard", "reports")

# Canonical 15 dimensions matching frontend/src/lib/jobFilters.ts
# (JOB_FILTER_KEYS + TEST_NAME_FILTER_KEYS).
CANONICAL_JOB_FILTER_KEYS: frozenset[str] = frozenset(
    {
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
)

# URL query param names each page's presets may carry (validated on save).
# Legacy date keys stay accepted on reports so presets saved before the unified
# contract still replay; the UI writes the canonical pair.
FILTER_PRESET_KEYS: dict[str, frozenset[str]] = {
    "dashboard": CANONICAL_JOB_FILTER_KEYS,
    "reports": CANONICAL_JOB_FILTER_KEYS | frozenset({"from", "to"}),
}

# The four test-name match modes (#546). Literal text in every one: ``*``/``?``
# are not metacharacters here and are never interpreted.
TEST_NAME_MODES: tuple[str, ...] = ("contains", "exact", "starts_with", "ends_with")
DEFAULT_TEST_NAME_MODE: str = "contains"

# Longest stored test name measured on the reporter's dataset is 405 characters;
# 546 distinct failing names exceed 200, none exceed 1000. This equals
# models.MAX_FILTER_PRESET_VALUE_LENGTH (pinned by a test) so a name the filter
# accepts can also be bookmarked.
MAX_TEST_NAME_LENGTH: int = 1000

MAX_SUBMITTED_BY_COUNT: int = 50
# The filtered endpoint caps one submitted_by value at this many characters;
# storage also drops over-long historical values from the picker.
MAX_SUBMITTED_BY_LENGTH: int = 64
MAX_FILTER_LIST_TOTAL_LENGTH: int = 2000
MAX_FILTER_LIST_ITEMS: int = 100

ANALYSIS_STATE_SUBMITTED: Literal["submitted"] = "submitted"
ANALYSIS_STATE_ANALYZED: Literal["analyzed"] = "analyzed"
VALID_ANALYSIS_STATES: frozenset[str] = frozenset(
    {ANALYSIS_STATE_SUBMITTED, ANALYSIS_STATE_ANALYZED}
)
VALID_REVIEW_STATUSES: frozenset[str] = frozenset(
    {
        "",
        "all",
        "reviewed",
        "not_reviewed",
        "partially_reviewed",
        "has_unreviewed",
        "fully_reviewed",
    }
)
FAILURE_SCOPED_REVIEW_STATUSES: frozenset[str] = frozenset(
    {"not_reviewed", "partially_reviewed", "has_unreviewed", "fully_reviewed"}
)
_FAILURE_SCOPED_REVIEW_STATUSES = FAILURE_SCOPED_REVIEW_STATUSES
VALID_TEST_RESULTS: frozenset[str] = frozenset(
    {"", "all", "has_failures", "passed", "no_failures"}
)
# Denorm version that introduced failure_count and passed_count on results.
# Rows below this version fall back to test_entries/failure_history until backfilled.
TEST_COUNTS_DENORM_VERSION: int = 3


# ─── Canonical model & parsing / validation ─────────────────────────────────


def parse_filter_list(
    values: str | Sequence[str] | None,
    *,
    split_csv: bool = True,
    max_length: int = MAX_FILTER_LIST_TOTAL_LENGTH,
    max_items: int = MAX_FILTER_LIST_ITEMS,
) -> tuple[str, ...]:
    """Normalize a repeatable and/or comma-separated filter value into unique strings.

    Accepts ``None``, a bare string (optionally CSV), or a sequence of strings
    (each element optionally CSV when *split_csv* is True). Trims whitespace,
    drops empty entries, deduplicates while preserving order, and enforces
    cumulative character and item-count limits so SQL ``IN`` clauses remain bounded.
    """
    if not values:
        return ()
    raw_items: Sequence[str] = (values,) if isinstance(values, str) else values
    collected: list[str] = []
    total_chars = 0
    for raw in raw_items:
        if not isinstance(raw, str):
            raw = str(raw)
        total_chars += len(raw)
        if total_chars > max_length:
            raise ValueError(
                f"Filter value too long ({total_chars} chars, max {max_length})"
            )
        parts = raw.split(",") if split_csv else (raw,)
        for part in parts:
            cleaned = part.strip()
            if cleaned:
                collected.append(cleaned)
    deduped = tuple(dict.fromkeys(collected))
    if len(deduped) > max_items:
        raise ValueError(f"Too many filter values ({len(deduped)}, max {max_items})")
    return deduped


def normalize_submitters(values: str | Sequence[str] | None) -> frozenset[str]:
    """Normalize ``submitted_by`` filter values; empty means no filter.

    Values are trimmed and deduplicated but never lowercased and never split on
    commas: the case fold happens in SQL (ASCII ``lower()``), and usernames
    legitimately contain commas, ``+``, spaces, and non-ASCII characters.
    """
    if not values:
        return frozenset()
    raw_items: Sequence[str] = (values,) if isinstance(values, str) else values
    cleaned = [str(value).strip() for value in raw_items if str(value).strip()]
    if len(cleaned) > MAX_SUBMITTED_BY_COUNT:
        raise ValueError(
            f"Too many submitted_by values ({len(cleaned)}, max {MAX_SUBMITTED_BY_COUNT})"
        )
    too_long = [value for value in cleaned if len(value) > MAX_SUBMITTED_BY_LENGTH]
    if too_long:
        raise ValueError(
            f"submitted_by value too long ({len(too_long[0])} chars, "
            f"max {MAX_SUBMITTED_BY_LENGTH})"
        )
    return frozenset(cleaned)


def normalize_review_status(value: str | None) -> str:
    """Validate and normalize ``review_status`` (``""`` or ``"all"`` -> ``""``)."""
    cleaned = (value or "").strip()
    if cleaned not in VALID_REVIEW_STATUSES:
        valid = ", ".join(sorted(v for v in VALID_REVIEW_STATUSES if v))
        raise ValueError(f"Invalid review_status '{cleaned}'. Must be one of: {valid}")
    return "" if cleaned == "all" else cleaned


def normalize_analysis_state(value: str | None) -> str:
    """Validate and normalize ``analysis_state`` (``""`` or ``"all"`` -> ``""``)."""
    cleaned = (value or "").strip()
    if cleaned in ("", "all"):
        return ""
    if cleaned not in VALID_ANALYSIS_STATES:
        raise ValueError(
            f"Invalid analysis_state '{cleaned}'. "
            f"Must be {', '.join(sorted(VALID_ANALYSIS_STATES))}."
        )
    return cleaned


def normalize_test_result(value: str | None) -> str:
    """Validate and normalize ``test_result`` (``""`` or ``"all"`` -> ``""``)."""
    cleaned = (value or "").strip()
    if cleaned not in VALID_TEST_RESULTS:
        raise ValueError(
            f"Invalid test_result '{cleaned}'. "
            "Must be one of: all, has_failures, passed, no_failures."
        )
    return "" if cleaned == "all" else cleaned


def validate_test_name_mode(mode: str | None) -> str:
    """Validate ``test_name_mode`` against ``TEST_NAME_MODES``."""
    resolved = mode if mode is not None and mode != "" else DEFAULT_TEST_NAME_MODE
    if resolved not in TEST_NAME_MODES:
        raise ValueError(
            f"Invalid test_name_mode '{resolved}'. "
            f"Must be one of: {', '.join(TEST_NAME_MODES)}."
        )
    return resolved


@dataclass(frozen=True, slots=True)
class JobFilters:
    """Canonical, validated job filter contract shared across dashboard & reports."""

    team: tuple[str, ...] = ()
    tier: tuple[str, ...] = ()
    version: tuple[str, ...] = ()
    labels: tuple[str, ...] = ()
    exclude_labels: tuple[str, ...] = ()
    search: str = ""
    status: tuple[str, ...] = ()
    date_from: str = ""
    date_to: str = ""
    review_status: str = ""
    analysis_state: str = ""
    test_result: str = ""
    submitters: frozenset[str] = frozenset()
    test_name: str = ""
    test_name_mode: str = DEFAULT_TEST_NAME_MODE

    @classmethod
    def from_values(
        cls,
        *,
        team: str | Sequence[str] | None = None,
        tier: str | Sequence[str] | None = None,
        version: str | Sequence[str] | None = None,
        labels: str | Sequence[str] | None = None,
        exclude_labels: str | Sequence[str] | None = None,
        search: str = "",
        status: str | Sequence[str] | None = None,
        date_from: str = "",
        date_to: str = "",
        review_status: str = "",
        analysis_state: str = "",
        test_result: str = "",
        submitters: str | Sequence[str] | set[str] | frozenset[str] | None = None,
        test_name: str = "",
        test_name_mode: str = DEFAULT_TEST_NAME_MODE,
        split_csv: bool = True,
    ) -> JobFilters:
        """Build a validated ``JobFilters`` from Python-level arguments."""
        normalized_submitters = (
            normalize_submitters(sorted(submitters))
            if isinstance(submitters, (set, frozenset))
            else normalize_submitters(submitters)
        )
        return cls(
            team=parse_filter_list(team, split_csv=split_csv),
            tier=parse_filter_list(tier, split_csv=split_csv),
            version=parse_filter_list(version, split_csv=split_csv),
            labels=parse_filter_list(labels, split_csv=split_csv),
            exclude_labels=parse_filter_list(exclude_labels, split_csv=split_csv),
            search=search or "",
            status=parse_filter_list(status, split_csv=split_csv),
            date_from=(date_from or "").strip(),
            date_to=(date_to or "").strip(),
            review_status=normalize_review_status(review_status),
            analysis_state=normalize_analysis_state(analysis_state),
            test_result=normalize_test_result(test_result),
            submitters=normalized_submitters,
            test_name=test_name or "",
            test_name_mode=validate_test_name_mode(test_name_mode),
        )


def parse_job_filters_query(
    *,
    team: str | Sequence[str] | None = None,
    tier: str | Sequence[str] | None = None,
    version: str | Sequence[str] | None = None,
    label: str | Sequence[str] | None = None,
    exclude_label: str | Sequence[str] | None = None,
    tags: str | Sequence[str] | None = None,
    exclude_tags: str | Sequence[str] | None = None,
    search: str = "",
    status: str | Sequence[str] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    legacy_from: str = "",
    legacy_to: str = "",
    review_status: str = "",
    analysis_state: str = "",
    test_result: str = "",
    submitted_by: str | Sequence[str] | None = None,
    test_name: str = "",
    test_name_mode: str = DEFAULT_TEST_NAME_MODE,
    split_csv: bool = False,
) -> JobFilters:
    """Parse HTTP query parameters into canonical ``JobFilters``.

    *split_csv* controls whether canonical list parameters (``team``, ``tier``,
    ``version``, ``label``, ``exclude_label``, ``status``) split comma-delimited
    items (``True`` for Reports CSV compatibility, ``False`` for Dashboard so
    literal commas in metadata/label names stay intact). Legacy ``tags`` /
    ``exclude_tags`` aliases always accept CSV. ``submitted_by`` is never split
    on commas.

    When a canonical parameter is explicitly present (even if empty), it takes
    precedence over its legacy alias (``from``/``to``, ``tags``/``exclude_tags``).
    """
    resolved_labels = (
        parse_filter_list(label, split_csv=split_csv)
        if label is not None
        else parse_filter_list(tags, split_csv=True)
    )
    resolved_exclude = (
        parse_filter_list(exclude_label, split_csv=split_csv)
        if exclude_label is not None
        else parse_filter_list(exclude_tags, split_csv=True)
    )
    resolved_date_from = date_from if date_from is not None else legacy_from
    resolved_date_to = date_to if date_to is not None else legacy_to

    return JobFilters.from_values(
        team=team,
        tier=tier,
        version=version,
        labels=resolved_labels,
        exclude_labels=resolved_exclude,
        search=search,
        status=status,
        date_from=resolved_date_from,
        date_to=resolved_date_to,
        review_status=review_status,
        analysis_state=analysis_state,
        test_result=test_result,
        submitters=submitted_by,
        test_name=test_name,
        test_name_mode=test_name_mode,
        split_csv=split_csv,
    )


def validate_filter_preset_filters(page: str, filters: Mapping[str, Any]) -> None:
    """Validate saved preset filters for *page*, raising ``ValueError`` on error.

    Enforces the canonical per-page key allowlist (never silently dropping
    unknown keys), scalar ``search`` type, valid ``test_name_mode``, and the
    same ``submitted_by`` count/length caps enforced by query endpoints.
    """
    allowed = FILTER_PRESET_KEYS.get(page)
    if allowed is None:
        raise ValueError(f"page must be one of: {', '.join(FILTER_PRESET_PAGES)}")
    unknown = set(filters) - allowed
    if unknown:
        raise ValueError(
            f"Unknown filter key(s) for {page}: " + ", ".join(sorted(unknown))
        )
    search = filters.get("search")
    if search is not None and not isinstance(search, str):
        raise ValueError("Filter 'search' must be a string")
    test_name_mode = filters.get("test_name_mode")
    if test_name_mode is not None and test_name_mode not in TEST_NAME_MODES:
        raise ValueError(
            f"Invalid test_name_mode {test_name_mode!r}. "
            f"Must be one of: {', '.join(TEST_NAME_MODES)}"
        )
    test_result = filters.get("test_result")
    if test_result is not None:
        if not isinstance(test_result, str):
            raise ValueError("Filter 'test_result' must be a string")
        normalize_test_result(test_result)
    submitters = filters.get("submitted_by")
    if submitters is not None:
        values = [submitters] if isinstance(submitters, str) else list(submitters)
        normalize_submitters([str(value) for value in values])


# ─── Shared SQL predicate compilation ───────────────────────────────────────


def like_escape(fragment: str) -> str:
    """Escape SQLite LIKE metacharacters so *fragment* matches literally."""
    for char in ("\\", "%", "_"):
        fragment = fragment.replace(char, f"\\{char}")
    return fragment


def normalize_filter_datetime(value: str) -> str:
    """Normalize an ISO datetime string for SQLite text comparison.

    Parses offset-aware datetimes and converts to UTC so absolute-time
    semantics are preserved. Strips fractional seconds and formats the
    result as ``YYYY-MM-DD HH:MM:SS`` to match SQLite's ``CURRENT_TIMESTAMP``.
    """
    stripped = value.strip()
    try:
        dt = datetime.fromisoformat(stripped)
    except ValueError:
        normalized = stripped.replace("T", " ")
        normalized = re.sub(r"\.\d+", "", normalized)
        return normalized.strip()

    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC)

    return dt.replace(microsecond=0).strftime("%Y-%m-%d %H:%M:%S")


def build_date_filter(
    column: str,
    date_from: str,
    date_to: str,
    conditions: list[str],
    params: list[Any],
) -> None:
    """Append date-range conditions and params in-place.

    Date-only values (``YYYY-MM-DD``) are used as-is for ``date_from``;
    for ``date_to``, ``" 23:59:59"`` is appended to make the range inclusive
    of the entire day. Values containing a time component (``T`` or space)
    are normalized to ``YYYY-MM-DD HH:MM:SS`` (UTC for offset-aware inputs).
    """
    if date_from:
        conditions.append(f"{column} >= ?")
        if "T" in date_from or " " in date_from.strip():
            params.append(normalize_filter_datetime(date_from))
        else:
            params.append(date_from)
    if date_to:
        conditions.append(f"{column} <= ?")
        if "T" in date_to or " " in date_to.strip():
            params.append(normalize_filter_datetime(date_to))
        else:
            params.append(f"{date_to} 23:59:59")


def _effective_job_name_expr(
    job_name_col: str, fallback_job_name_col: str | None = None
) -> str:
    """Return validated SQL expression for job-level metadata fallback matching."""
    jname = _validate_sql_identifier(job_name_col, allow_qualified=True)
    if fallback_job_name_col is None:
        return jname
    fb = _validate_sql_identifier(fallback_job_name_col, allow_qualified=True)
    return f"COALESCE(NULLIF({jname}, ''), {fb})"


def build_metadata_join(
    team: str | Sequence[str] | None,
    tier: str | Sequence[str] | None,
    version: str | Sequence[str] | None,
    job_name_col: str,
    conditions: list[str],
    params: list[Any],
    *,
    job_id_col: str | None = None,
    fallback_job_name_col: str | None = None,
) -> str:
    """Return a JOIN clause for metadata filtering and append predicates.

    When *job_id_col* is provided, compiles index-drivable ``MULTI-INDEX OR``
    predicates matching per-analysis ``result_metadata`` via
    ``idx_rm_{team,tier,version}`` first and falling back to ``job_metadata``
    via ``idx_jm_{team,tier,version}`` only when the per-analysis column is
    NULL (omitted or legacy row). Returns ``""`` when *job_id_col* is used
    (no outer join needed) or when no scalar metadata filters are active.
    """
    team_list = parse_filter_list(team, split_csv=False)
    tier_list = parse_filter_list(tier, split_csv=False)
    version_list = parse_filter_list(version, split_csv=False)
    if not (team_list or tier_list or version_list):
        return ""
    if job_id_col is not None:
        jid = _validate_sql_identifier(job_id_col, allow_qualified=True)
        jname_expr = _effective_job_name_expr(job_name_col, fallback_job_name_col)
        for col, vals in (
            ("team", team_list),
            ("tier", tier_list),
            ("version", version_list),
        ):
            if vals:
                placeholders = ", ".join("?" for _ in vals)
                conditions.append(
                    f"({jid} IN (SELECT rm_f.job_id FROM result_metadata rm_f "
                    f"WHERE rm_f.{col} IN ({placeholders})) "
                    f"OR ({jname_expr} IN (SELECT jm_f.job_name FROM job_metadata jm_f "
                    f"WHERE jm_f.{col} IN ({placeholders})) "
                    f"AND NOT EXISTS (SELECT 1 FROM result_metadata rm_n "
                    f"WHERE rm_n.job_id = {jid} AND rm_n.{col} IS NOT NULL)))"
                )
                params.extend(vals)
                params.extend(vals)
        return ""
    jname = _validate_sql_identifier(job_name_col, allow_qualified=True)
    join_sql = f" JOIN job_metadata jm ON jm.job_name = {jname}"
    for col, vals in (
        ("team", team_list),
        ("tier", tier_list),
        ("version", version_list),
    ):
        if vals:
            placeholders = ", ".join("?" for _ in vals)
            conditions.append(f"jm.{col} IN ({placeholders})")
            params.extend(vals)
    return join_sql


def build_labels_subquery(labels: Sequence[str]) -> str:
    """Return the ``job_metadata_labels`` subquery for a sequence of labels."""
    placeholders = ", ".join("?" for _ in labels)
    return (
        "SELECT jml.job_name FROM job_metadata_labels jml "
        f"WHERE jml.label IN ({placeholders})"
    )


def _build_effective_labels_predicate(
    labels: Sequence[str],
    job_id_col: str,
    job_name_col: str,
    *,
    fallback_job_name_col: str | None = None,
) -> tuple[str, list[Any]]:
    """Index-drivable SQL predicate matching analyses whose effective labels include *labels*.

    Drives branch 1 from ``idx_rml_label`` and branch 2 from ``idx_jml_label``
    so selective label filters use ``MULTI-INDEX OR`` instead of scanning all
    results. Falls back to ``job_metadata_labels`` only when the analysis has
    no ``result_metadata`` row or ``result_metadata.labels IS NULL``. Explicit
    empty ``result_metadata.labels = '[]'`` suppresses fallback.
    """
    jid = _validate_sql_identifier(job_id_col, allow_qualified=True)
    jname_expr = _effective_job_name_expr(job_name_col, fallback_job_name_col)
    placeholders = ", ".join("?" for _ in labels)
    clause = (
        f"({jid} IN (SELECT rml.job_id FROM result_metadata_labels rml "
        f"WHERE rml.label IN ({placeholders})) "
        f"OR ({jname_expr} IN (SELECT jml.job_name FROM job_metadata_labels jml "
        f"WHERE jml.label IN ({placeholders})) "
        f"AND NOT EXISTS (SELECT 1 FROM result_metadata rm_l "
        f"WHERE rm_l.job_id = {jid} AND rm_l.labels IS NOT NULL)))"
    )
    return clause, [*labels, *labels]


def build_labels_filter(
    labels: Sequence[str] | None,
    job_name_col: str,
    conditions: list[str],
    params: list[Any],
    *,
    job_id_col: str | None = None,
    fallback_job_name_col: str | None = None,
    tag_facets: Sequence[TagFacet] = (),
    ungrouped_mode: Literal["and", "or"] = "and",
) -> None:
    """Append facet-grouped label-filtering conditions in-place.

    Tags in the same configured facet combine with OR; distinct facets combine
    with AND; tags outside any facet combine according to *ungrouped_mode*
    (``"and"`` for Dashboard, ``"or"`` for Reports).
    """
    if not labels:
        return
    for group in partition_labels_by_facets(
        labels, tag_facets, ungrouped_mode=ungrouped_mode
    ):
        if job_id_col is not None:
            clause, group_params = _build_effective_labels_predicate(
                group,
                job_id_col,
                job_name_col,
                fallback_job_name_col=fallback_job_name_col,
            )
            conditions.append(clause)
            params.extend(group_params)
        else:
            conditions.append(f"{job_name_col} IN ({build_labels_subquery(group)})")
            params.extend(group)


def build_exclude_labels_filter(
    exclude_labels: Sequence[str] | None,
    job_name_col: str,
    conditions: list[str],
    params: list[Any],
    *,
    job_id_col: str | None = None,
    fallback_job_name_col: str | None = None,
) -> None:
    """Append label-exclusion conditions in-place (OR semantics across excluded labels).

    Rows with NULL or empty *job_name_col* pass through when they have no
    per-analysis label associations — they must never be dropped by exclusion.
    """
    if not exclude_labels:
        return
    if job_id_col is not None:
        clause, excl_params = _build_effective_labels_predicate(
            exclude_labels,
            job_id_col,
            job_name_col,
            fallback_job_name_col=fallback_job_name_col,
        )
        # COALESCE(..., 0) turns SQL NULL (e.g. NULL job_name_col) into FALSE
        # so rows without a job_name pass through exclusion instead of dropping.
        conditions.append(f"NOT COALESCE({clause}, 0)")
        params.extend(excl_params)
        return
    conditions.append(
        f"({job_name_col} IS NULL OR {job_name_col} NOT IN ({build_labels_subquery(exclude_labels)}))"
    )
    params.extend(exclude_labels)


def build_status_predicate(
    statuses: Sequence[str] | None, *, results_alias: str = "r"
) -> tuple[str, list[Any]]:
    """Compile status filter, translating virtual ``timeout`` to its SQL predicate."""
    if not statuses:
        return "", []
    real_statuses = [s for s in statuses if s != "timeout"]
    has_timeout = "timeout" in statuses
    status_parts: list[str] = []
    params: list[Any] = []
    if real_statuses:
        placeholders = ", ".join("?" for _ in real_statuses)
        status_parts.append(f"{results_alias}.status IN ({placeholders})")
        params.extend(real_statuses)
    if has_timeout:
        status_parts.append(
            f"({results_alias}.status = 'failed' AND ("
            f"lower({results_alias}.error) LIKE '%timed out%' OR "
            f"lower({results_alias}.error) LIKE '%timeout%' OR "
            f"lower({results_alias}.summary) LIKE '%timed out%' OR "
            f"lower({results_alias}.summary) LIKE '%timeout%'"
            "))"
        )
    if len(status_parts) == 1:
        return status_parts[0], params
    return f"({' OR '.join(status_parts)})", params


def effective_failure_count_sql(
    results_alias: str, *, include_test_entries: bool = True
) -> str:
    """Return a SQL expression yielding total failure count across all 3 row classes.

    Matches :func:`build_test_result_predicate` and ``storage.count_all_failures``:
    - Inline TEXT JSON object: NULL-safe sum of top-level ``$.failures`` and
      recursive ``failures`` arrays under ``$.child_job_analyses``.
    - Pending legacy BLOB (``denorm_version < TEST_COUNTS_DENORM_VERSION``):
      ``failure_history`` count (covers console/infra/child failures), falling
      back to failed ``test_entries`` (when *include_test_entries* is True),
      then ``failure_count``.
    - Current-version non-TEXT BLOBs, NULL payloads, and non-object TEXT:
      ``failure_count``.
    """
    a = _validate_sql_identifier(results_alias, allow_qualified=False)
    v = TEST_COUNTS_DENORM_VERSION
    rj = f"{a}.result_json"
    text_obj = (
        f"typeof({rj}) = 'text' AND json_valid({rj}) AND json_type({rj}) IS 'object'"
    )
    text_count = (
        f"((CASE WHEN json_type({rj}, '$.failures') IS 'array'"
        f" THEN json_array_length({rj}, '$.failures') ELSE 0 END)"
        f" + (CASE WHEN json_type({rj}, '$.child_job_analyses') IS 'array'"
        f" AND json_array_length({rj}, '$.child_job_analyses') > 0"
        " THEN COALESCE("
        f"(SELECT SUM(json_array_length(jt.value))"
        f" FROM json_tree({rj}, '$.child_job_analyses') jt"
        " WHERE jt.key = 'failures' AND jt.type = 'array'), 0)"
        " ELSE 0 END))"
    )
    pending_blob = f"{a}.denorm_version < {v} AND typeof({rj}) = 'blob'"
    te_part = (
        f"NULLIF((SELECT COUNT(*) FROM test_entries te_rs WHERE te_rs.job_id = {a}.job_id AND te_rs.status = 'failed'), 0), "
        if include_test_entries
        else ""
    )
    pending_count = (
        "COALESCE("
        f"NULLIF((SELECT COUNT(*) FROM failure_history fh_rs WHERE fh_rs.job_id = {a}.job_id), 0), "
        f"{te_part}"
        f"{a}.failure_count)"
    )
    return (
        f"(CASE WHEN {text_obj} THEN {text_count}"
        f" WHEN {pending_blob} THEN {pending_count}"
        f" ELSE {a}.failure_count END)"
    )


def failure_history_mismatch_sql(
    job_id_col: str, results_alias: str | None = None
) -> str:
    """SQL predicate true when ``failure_history`` disagrees with current state.

    Combines two linear-time, index-backed checks:
    1. When *results_alias* is provided and ``child_jobs_synced = 1``, rejects
       ``failure_history`` rows referencing a ``child_job_name`` absent from
       ``result_child_jobs`` (covering scan on ``idx_fh_job_context`` + PK seek
       on ``result_child_jobs``).
    2. Drives from ``DISTINCT (child_job_name, child_build_number)`` scopes in
       ``failure_history`` via ``CROSS JOIN`` into
       ``idx_test_entries_job_status (job_id, child_job_name, child_build_number,
       status)`` so intermediate Jenkins pipeline scopes absent from
       ``failure_history`` are never scanned, while stale rows (missing tests or
       lower multiplicity in any analyzed scope) are rejected.
    """
    jid = _validate_sql_identifier(job_id_col, allow_qualified=True)
    scope_mismatch = (
        f"EXISTS (SELECT 1 FROM ("
        f"SELECT DISTINCT fh_s.child_job_name, fh_s.child_build_number"
        f" FROM failure_history fh_s WHERE fh_s.job_id = {jid}"
        f") fh_scopes"
        f" CROSS JOIN test_entries te_chk"
        f" WHERE te_chk.job_id = {jid}"
        f" AND te_chk.child_job_name = fh_scopes.child_job_name"
        f" AND te_chk.child_build_number = fh_scopes.child_build_number"
        f" AND te_chk.status = 'failed'"
        f" GROUP BY te_chk.child_job_name, te_chk.child_build_number, te_chk.test_name"
        f" HAVING COUNT(*) > ("
        f"SELECT COUNT(*) FROM failure_history fh_chk"
        f" WHERE fh_chk.job_id = {jid}"
        f" AND fh_chk.test_name = te_chk.test_name"
        f" AND fh_chk.child_job_name = te_chk.child_job_name"
        f" AND fh_chk.child_build_number = te_chk.child_build_number))"
    )
    if results_alias is None:
        return scope_mismatch
    a = _validate_sql_identifier(results_alias, allow_qualified=False)
    stale_child_job = (
        f"({a}.child_jobs_synced = 1 AND EXISTS ("
        f"SELECT 1 FROM failure_history fh_cj"
        f" WHERE fh_cj.job_id = {jid}"
        f" AND fh_cj.child_job_name != ''"
        f" AND NOT EXISTS ("
        f"SELECT 1 FROM result_child_jobs rcj"
        f" WHERE rcj.job_id = {jid}"
        f" AND rcj.child_job_name = fh_cj.child_job_name)))"
    )
    return f"({stale_child_job} OR {scope_mismatch})"


def reviewed_failure_count_sql(
    job_id_col: str,
    results_alias: str = "r",
    *,
    include_test_entries: bool = True,
) -> str:
    """Return a SQL expression counting current failures with a valid review.

    Mirrors ``main.resolve_failure_review``:
    - Matches each current failure occurrence against ``failure_reviews`` on
      ``(job_id, test_name, child_job_name)`` with exact or wildcard (``0``)
      ``child_build_number``, ``reviewed = 1``, and non-empty ``username``.
    - Stale/orphan review rows from before re-analysis are ignored, while
      repeated occurrences sharing one valid review all count as reviewed.
    - Short-circuits to ``0`` via PK probe when the job has no valid reviews.
    - Resolves current failures from inline TEXT ``result_json``, else
      ``failure_history`` (covering index ``idx_fh_job_context``), else failed
      ``test_entries`` (when *include_test_entries* is True), falling back to
      valid ``failure_reviews`` count only for failing compressed BLOBs lacking
      both tables.
    """
    jid = _validate_sql_identifier(job_id_col, allow_qualified=True)
    a = _validate_sql_identifier(results_alias, allow_qualified=False)
    v = TEST_COUNTS_DENORM_VERSION
    rj = f"{a}.result_json"

    has_any_review = (
        f"EXISTS (SELECT 1 FROM failure_reviews fr_rs "
        f"WHERE fr_rs.job_id = {jid} AND fr_rs.reviewed = 1 AND fr_rs.username != '')"
    )
    text_obj = (
        f"typeof({rj}) = 'text' AND json_valid({rj}) AND json_type({rj}) IS 'object'"
    )
    child_bn = f"MAX(0, COALESCE(CAST(json_extract({rj}, jt.path || '.build_number') AS INTEGER), 0))"
    text_rev_count = (
        f"((CASE WHEN json_type({rj}, '$.failures') IS 'array' THEN "
        f"(SELECT COUNT(*) FROM json_each({rj}, '$.failures') je "
        f"WHERE je.type = 'object' AND EXISTS ("
        f"SELECT 1 FROM failure_reviews fr_rs "
        f"WHERE fr_rs.job_id = {jid} "
        f"AND fr_rs.test_name = COALESCE(json_extract(je.value, '$.test_name'), '') "
        f"AND fr_rs.child_job_name = '' "
        f"AND fr_rs.child_build_number = 0 "
        f"AND fr_rs.reviewed = 1 AND fr_rs.username != '')) ELSE 0 END) "
        f"+ (CASE WHEN json_type({rj}, '$.child_job_analyses') IS 'array' "
        f"AND json_array_length({rj}, '$.child_job_analyses') > 0 THEN "
        f"COALESCE((SELECT COUNT(*) FROM json_tree({rj}, '$.child_job_analyses') jt "
        f"JOIN json_each(jt.value) je "
        f"WHERE jt.key = 'failures' AND jt.type = 'array' AND je.type = 'object' "
        f"AND EXISTS ("
        f"SELECT 1 FROM failure_reviews fr_rs "
        f"WHERE fr_rs.job_id = {jid} "
        f"AND fr_rs.test_name = COALESCE(json_extract(je.value, '$.test_name'), '') "
        f"AND fr_rs.child_job_name = COALESCE(json_extract({rj}, jt.path || '.job_name'), '') "
        f"AND fr_rs.child_build_number IN ({child_bn}, 0) "
        f"AND fr_rs.reviewed = 1 AND fr_rs.username != '')), 0) ELSE 0 END))"
    )
    zero_v3_failures = f"{a}.denorm_version >= {v} AND {a}.failure_count = 0"
    fh_count = (
        f"(SELECT COUNT(*) FROM failure_history fh_rs WHERE fh_rs.job_id = {jid})"
    )
    fh_rev_count = (
        f"(SELECT COUNT(*) FROM failure_history fh_rs "
        f"WHERE fh_rs.job_id = {jid} AND EXISTS ("
        f"SELECT 1 FROM failure_reviews fr_rs "
        f"WHERE fr_rs.job_id = fh_rs.job_id "
        f"AND fr_rs.test_name = fh_rs.test_name "
        f"AND fr_rs.child_job_name = fh_rs.child_job_name "
        f"AND fr_rs.child_build_number IN (fh_rs.child_build_number, 0) "
        f"AND fr_rs.reviewed = 1 AND fr_rs.username != ''))"
    )
    fh_consistent = f"{fh_count} > 0 AND ({a}.denorm_version < {v} OR {fh_count} = {a}.failure_count)"
    te_fallback_branch = ""
    if include_test_entries:
        te_rev_count = (
            f"(SELECT COUNT(*) FROM test_entries te_rs "
            f"WHERE te_rs.job_id = {jid} AND te_rs.status = 'failed' AND EXISTS ("
            f"SELECT 1 FROM failure_reviews fr_rs "
            f"WHERE fr_rs.job_id = te_rs.job_id "
            f"AND fr_rs.test_name = te_rs.test_name "
            f"AND fr_rs.child_job_name = te_rs.child_job_name "
            f"AND fr_rs.child_build_number IN (te_rs.child_build_number, 0) "
            f"AND fr_rs.reviewed = 1 AND fr_rs.username != ''))"
        )
        # Reject stale failure_history that references removed child jobs or
        # disagrees with current test_entries inside any analyzed scope (e.g.
        # after an in-place re-analysis whose failure_history rewrite failed),
        # without penalizing intermediate Jenkins pipeline scopes that delegate
        # analysis to descendants.
        fh_consistent += f" AND NOT {failure_history_mismatch_sql(jid, a)}"
        te_fallback_branch = (
            f" WHEN EXISTS (SELECT 1 FROM test_entries te_rs"
            f" WHERE te_rs.job_id = {jid} AND te_rs.status = 'failed')"
            f" THEN {te_rev_count}"
        )
    fallback_count = (
        f"(SELECT COUNT(*) FROM failure_reviews fr_rs "
        f"WHERE fr_rs.job_id = {jid} AND fr_rs.reviewed = 1 AND fr_rs.username != '')"
    )
    return (
        f"(CASE WHEN NOT {has_any_review} THEN 0"
        f" WHEN {text_obj} THEN {text_rev_count}"
        f" WHEN {zero_v3_failures} THEN 0"
        f" WHEN {fh_consistent} THEN {fh_rev_count}"
        f"{te_fallback_branch}"
        f" ELSE {fallback_count} END)"
    )


def build_review_status_predicate(
    review_status: str,
    *,
    job_id_col: str = "r.job_id",
    results_alias: str = "r",
) -> str:
    """Compile review_status into a SQL predicate (or empty string).

    ``reviewed`` matches any job with at least one saved review record (#136).
    ``not_reviewed``, ``partially_reviewed``, ``has_unreviewed``, and
    ``fully_reviewed`` require at least one failure (via
    :func:`build_test_result_predicate`) so zero-failure runs are excluded
    (#695, #746).
    """
    jid = _validate_sql_identifier(job_id_col, allow_qualified=True)
    alias = _validate_sql_identifier(results_alias, allow_qualified=False)
    normalized = normalize_review_status(review_status)
    if normalized == "reviewed":
        return (
            "EXISTS (SELECT 1 FROM failure_reviews fr_rs "
            f"WHERE fr_rs.job_id = {jid} AND fr_rs.reviewed = 1)"
        )
    if normalized == "not_reviewed":
        has_failures = build_test_result_predicate("has_failures", results_alias=alias)
        return (
            f"({has_failures} AND NOT EXISTS (SELECT 1 FROM failure_reviews fr_rs "
            f"WHERE fr_rs.job_id = {jid} AND fr_rs.reviewed = 1))"
        )
    if normalized == "partially_reviewed":
        has_failures = build_test_result_predicate("has_failures", results_alias=alias)
        rev_cnt = reviewed_failure_count_sql(jid, alias)
        fail_cnt = effective_failure_count_sql(alias)
        return f"({has_failures} AND {rev_cnt} BETWEEN 1 AND ({fail_cnt}) - 1)"
    if normalized == "has_unreviewed":
        has_failures = build_test_result_predicate("has_failures", results_alias=alias)
        rev_cnt = reviewed_failure_count_sql(jid, alias)
        fail_cnt = effective_failure_count_sql(alias)
        return f"({has_failures} AND {rev_cnt} < {fail_cnt})"
    if normalized == "fully_reviewed":
        has_failures = build_test_result_predicate("has_failures", results_alias=alias)
        rev_cnt = reviewed_failure_count_sql(jid, alias)
        fail_cnt = effective_failure_count_sql(alias)
        return f"({has_failures} AND {rev_cnt} >= MAX(1, COALESCE({fail_cnt}, 0)))"
    return ""


def build_analysis_state_predicate(
    analysis_state: str, *, column: str = "r.analysis_state"
) -> tuple[str, list[Any]]:
    """SQL fragment and params for an optional ``analysis_state`` filter."""
    normalized = normalize_analysis_state(analysis_state)
    if not normalized:
        return "", []
    return f"COALESCE({column}, 'analyzed') = ?", [normalized]


_SQL_IDENT_QUALIFIED_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?$"
)
_SQL_IDENT_UNQUALIFIED_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _validate_sql_identifier(ident: str, *, allow_qualified: bool = True) -> str:
    """Validate an interpolated SQL identifier (alias or ``alias.column``)."""
    pattern = _SQL_IDENT_QUALIFIED_RE if allow_qualified else _SQL_IDENT_UNQUALIFIED_RE
    if not isinstance(ident, str) or pattern.fullmatch(ident) is None:
        raise ValueError(f"Invalid SQL identifier: {ident!r}")
    return ident


def text_passed_count_sql(result_json_col: str) -> str:
    """Return a self-guarded, NULL-safe SQL expression extracting positive ``$.passed_count``."""
    col = _validate_sql_identifier(result_json_col, allow_qualified=True)
    guard = (
        f"typeof({col}) = 'text' AND json_valid({col}) AND json_type({col}) IS 'object'"
    )
    return (
        f"(CASE WHEN {guard} THEN ("
        f"CASE WHEN json_type({col}, '$.passed_count') IS 'integer'"
        f" AND json_extract({col}, '$.passed_count') > 0"
        f" THEN json_extract({col}, '$.passed_count')"
        f" WHEN json_type({col}, '$.passed_count') IS 'text'"
        f" AND trim(json_extract({col}, '$.passed_count')) != ''"
        f" AND trim(json_extract({col}, '$.passed_count')) NOT GLOB '*[^0-9]*'"
        f" AND CAST(trim(json_extract({col}, '$.passed_count')) AS INTEGER) > 0"
        f" THEN CAST(trim(json_extract({col}, '$.passed_count')) AS INTEGER)"
        f" ELSE 0 END) ELSE 0 END)"
    )


def build_test_result_predicate(test_result: str, *, results_alias: str = "r") -> str:
    """Compile ``test_result`` into an index-backed SQL predicate.

    Partitions rows into three disjoint classes served by ``MULTI-INDEX OR``:
    - Proven non-TEXT rows (compressed current-version BLOBs and NULL payloads)
      use ``idx_results_test_counts`` directly.
    - Pending legacy BLOB rows (``denorm_version < TEST_COUNTS_DENORM_VERSION``)
      use ``idx_results_denorm_pending_v3`` with ``test_entries`` /
      ``failure_history`` fallbacks.
    - Inline TEXT rows at any ``denorm_version >= 0`` use
      ``idx_results_text_payload`` and evaluate ``result_json`` directly so
      unbackfilled legacy rows (including passing rows with no ``test_entries``)
      and mixed-version older-build TEXT rewrites always match
      ``_parse_dashboard_row``.

    ``passed`` and ``no_failures`` additionally constrain
    ``+{alias}.status = 'completed'`` (using SQLite's unary ``+`` optimization
    barrier so ``MULTI-INDEX OR`` is preserved instead of falling back to
    ``idx_results_status_created``). ``has_failures`` matches any status.
    """
    a = _validate_sql_identifier(results_alias, allow_qualified=False)
    normalized = normalize_test_result(test_result)
    if not normalized:
        return ""
    v = TEST_COUNTS_DENORM_VERSION
    jid = f"{a}.job_id"
    rj = f"{a}.result_json"
    non_text = f"({rj} IS NULL OR typeof({rj}) != 'text')"
    pending_blob = f"{a}.denorm_version < {v} AND typeof({rj}) = 'blob'"
    text_row = f"{a}.denorm_version >= 0 AND typeof({rj}) = 'text'"
    legacy_fail = (
        f"(EXISTS (SELECT 1 FROM test_entries te_tr WHERE te_tr.job_id = {jid}"
        " AND te_tr.status = 'failed')"
        f" OR EXISTS (SELECT 1 FROM failure_history fh_tr WHERE fh_tr.job_id = {jid}))"
    )
    no_legacy_fail = (
        f"(NOT EXISTS (SELECT 1 FROM test_entries te_tr WHERE te_tr.job_id = {jid}"
        " AND te_tr.status = 'failed')"
        f" AND NOT EXISTS (SELECT 1 FROM failure_history fh_tr WHERE fh_tr.job_id = {jid}))"
    )
    legacy_pass = (
        f"EXISTS (SELECT 1 FROM test_entries te_tr WHERE te_tr.job_id = {jid}"
        " AND te_tr.status = 'passed')"
    )
    text_is_obj = f"(json_valid({rj}) AND json_type({rj}) IS 'object')"
    # Use NULL-safe `IS` comparisons so missing keys yield 0 (not SQL NULL),
    # keeping `NOT text_has_fail` strictly boolean under three-valued logic.
    text_has_fail = (
        f"((json_type({rj}, '$.failures') IS 'array'"
        f" AND json_array_length({rj}, '$.failures') > 0)"
        f" OR (json_type({rj}, '$.child_job_analyses') IS 'array'"
        f" AND json_array_length({rj}, '$.child_job_analyses') > 0"
        f" AND EXISTS (SELECT 1 FROM json_tree({rj}, '$.child_job_analyses') jt"
        " WHERE jt.key = 'failures' AND jt.type = 'array'"
        " AND json_array_length(jt.value) > 0)))"
    )
    text_has_pass = f"({text_passed_count_sql(rj)} > 0)"
    if normalized == "has_failures":
        return (
            f"(({a}.failure_count > 0 AND {non_text})"
            f" OR ({pending_blob} AND {legacy_fail})"
            f" OR ({text_row} AND CASE WHEN {text_is_obj}"
            f" THEN {text_has_fail} ELSE {a}.failure_count > 0 END))"
        )
    if normalized == "passed":
        return (
            f"(+{a}.status = 'completed' AND ("
            f"({a}.failure_count = 0 AND {a}.passed_count > 0 AND {non_text}"
            f" AND ({a}.denorm_version >= {v} OR {no_legacy_fail}))"
            f" OR ({pending_blob} AND +{a}.failure_count = 0"
            f" AND {no_legacy_fail} AND {legacy_pass})"
            f" OR ({text_row} AND CASE WHEN {text_is_obj}"
            f" THEN (NOT {text_has_fail} AND {text_has_pass})"
            f" ELSE ({a}.failure_count = 0 AND {a}.passed_count > 0) END)))"
        )
    if normalized == "no_failures":
        return (
            f"(+{a}.status = 'completed' AND ("
            f"({a}.failure_count = 0 AND {non_text}"
            f" AND ({a}.denorm_version >= {v} OR {no_legacy_fail}))"
            f" OR ({text_row} AND CASE WHEN {text_is_obj}"
            f" THEN NOT {text_has_fail} ELSE {a}.failure_count = 0 END)))"
        )
    return ""


def build_submitted_by_predicate(
    values: set[str] | frozenset[str], *, column: str = "submitted_by"
) -> tuple[str, list[str]]:
    """Build a LIKE-any predicate for ``submitted_by`` values, folded in SQL."""
    patterns = [f"%{like_escape(value.strip())}%" for value in sorted(values)]
    folded = f"lower(NULLIF({column}, ''))"
    clause = " OR ".join(f"{folded} LIKE lower(?) ESCAPE '\\'" for _ in patterns)
    return f"({clause})", patterns


def build_test_name_pattern(mode: str, text: str) -> str:
    """Build the literal LIKE pattern for one of ``TEST_NAME_MODES``."""
    if mode == "contains":
        return f"%{like_escape(text)}%"
    if mode == "starts_with":
        return f"{like_escape(text)}%"
    if mode == "ends_with":
        return f"%{like_escape(text)}"
    if mode == "exact":
        return like_escape(text)
    raise ValueError(
        f"Invalid test_name_mode '{mode}'. Must be {', '.join(TEST_NAME_MODES)}."
    )


def build_failed_test_name_predicate(
    mode: str, text: str, *, job_column: str = "r.job_id"
) -> tuple[str, list[str]]:
    """EXISTS clause selecting jobs with a **failing** test matching *text*."""
    if not text:
        return "", []
    pattern = build_test_name_pattern(mode, text)
    clause = (
        f"EXISTS (SELECT 1 FROM test_entries te WHERE te.job_id = {job_column}"
        " AND te.status = 'failed'"
        " AND lower(te.test_name) LIKE lower(?) ESCAPE '\\')"
    )
    return clause, [pattern]


@dataclass(frozen=True, slots=True)
class CompiledJobFilterSQL:
    """SQL joins, WHERE conditions, and bound parameters compiled from ``JobFilters``."""

    results_join: str
    meta_join: str
    conditions: list[str]
    params: list[Any]


def compile_job_filter_sql(
    filters: JobFilters,
    *,
    job_name_col: str = "r.job_name",
    fallback_job_name_col: str | None = None,
    job_id_col: str = "r.job_id",
    date_col: str = "r.created_at",
    results_alias: str = "r",
    results_join_col: str | None = None,
    results_join_mode: Literal[
        "none", "inner", "optional_inner", "left_or_inner"
    ] = "none",
    default_statuses: Sequence[str] = (),
    ungrouped_label_mode: Literal["and", "or"] = "and",
    tag_facets: Sequence[TagFacet] = (),
    include_test_name: bool = True,
) -> CompiledJobFilterSQL:
    """Compile a canonical ``JobFilters`` instance into SQL joins and WHERE clauses.

    Shared by Dashboard listing (``list_results_for_dashboard_filtered``) and
    all Reports queries (``get_report_totals``, ``_count_reviewed_tests``,
    ``get_report_classification_overrides``, ``get_report_issues_created``).
    """
    conditions: list[str] = []
    params: list[Any] = []

    effective_statuses: Sequence[str] = filters.status or default_statuses
    normalized_review_status = normalize_review_status(filters.review_status)
    normalized_test_result = normalize_test_result(filters.test_result)

    # Determine whether any predicate requires reading columns from `results`.
    job_name_uses_results = job_name_col.startswith(f"{results_alias}.") or (
        fallback_job_name_col is not None
        and fallback_job_name_col.startswith(f"{results_alias}.")
    )
    has_job_name_filters = bool(
        filters.team
        or filters.tier
        or filters.version
        or filters.labels
        or filters.exclude_labels
    )
    has_results_only_filters = bool(
        effective_statuses
        or filters.submitters
        or filters.analysis_state
        or normalized_test_result
        or normalized_review_status in _FAILURE_SCOPED_REVIEW_STATUSES
        or filters.search
    )
    needs_results_join = has_results_only_filters or (
        job_name_uses_results and has_job_name_filters
    )

    results_join = ""
    if results_join_mode == "inner":
        if not results_join_col:
            raise ValueError(
                "results_join_col is required when results_join_mode != 'none'"
            )
        results_join = (
            f" JOIN results {results_alias} "
            f"ON {results_alias}.job_id = {results_join_col}"
        )
    elif results_join_mode == "optional_inner":
        if needs_results_join:
            if not results_join_col:
                raise ValueError(
                    "results_join_col is required when results_join_mode != 'none'"
                )
            results_join = (
                f" JOIN results {results_alias} "
                f"ON {results_alias}.job_id = {results_join_col}"
            )
    elif results_join_mode == "left_or_inner":
        if not results_join_col:
            raise ValueError(
                "results_join_col is required when results_join_mode != 'none'"
            )
        join_kw = "JOIN" if needs_results_join else "LEFT JOIN"
        results_join = (
            f" {join_kw} results {results_alias} "
            f"ON {results_alias}.job_id = {results_join_col}"
        )

    if filters.search:
        conditions.append(
            f"({results_alias}.job_id LIKE ? OR {results_alias}.job_name LIKE ? "
            f"OR {results_alias}.display_name LIKE ?)"
        )
        like_param = f"%{filters.search}%"
        params.extend([like_param, like_param, like_param])

    status_clause, status_params = build_status_predicate(
        effective_statuses, results_alias=results_alias
    )
    if status_clause:
        conditions.append(status_clause)
        params.extend(status_params)

    build_date_filter(date_col, filters.date_from, filters.date_to, conditions, params)

    meta_join = build_metadata_join(
        filters.team,
        filters.tier,
        filters.version,
        job_name_col,
        conditions,
        params,
        job_id_col=job_id_col,
        fallback_job_name_col=fallback_job_name_col,
    )
    build_labels_filter(
        filters.labels,
        job_name_col,
        conditions,
        params,
        job_id_col=job_id_col,
        fallback_job_name_col=fallback_job_name_col,
        tag_facets=tag_facets,
        ungrouped_mode=ungrouped_label_mode,
    )
    build_exclude_labels_filter(
        filters.exclude_labels,
        job_name_col,
        conditions,
        params,
        job_id_col=job_id_col,
        fallback_job_name_col=fallback_job_name_col,
    )

    review_clause = build_review_status_predicate(
        normalized_review_status,
        job_id_col=job_id_col,
        results_alias=results_alias,
    )
    if review_clause:
        conditions.append(review_clause)

    analysis_clause, analysis_params = build_analysis_state_predicate(
        filters.analysis_state, column=f"{results_alias}.analysis_state"
    )
    if analysis_clause:
        conditions.append(analysis_clause)
        params.extend(analysis_params)

    # review_clause for failure-scoped statuses already embeds has_failures verbatim; skip the duplicate.
    if not (
        normalized_review_status in _FAILURE_SCOPED_REVIEW_STATUSES
        and normalized_test_result == "has_failures"
    ):
        test_result_clause = build_test_result_predicate(
            normalized_test_result, results_alias=results_alias
        )
        if test_result_clause:
            conditions.append(test_result_clause)

    if filters.submitters:
        sub_clause, sub_params = build_submitted_by_predicate(
            filters.submitters, column=f"{results_alias}.submitted_by"
        )
        conditions.append(sub_clause)
        params.extend(sub_params)

    if include_test_name and filters.test_name:
        test_clause, test_params = build_failed_test_name_predicate(
            filters.test_name_mode, filters.test_name, job_column=job_id_col
        )
        if test_clause:
            conditions.append(test_clause)
            params.extend(test_params)

    return CompiledJobFilterSQL(
        results_join=results_join,
        meta_join=meta_join,
        conditions=conditions,
        params=params,
    )
