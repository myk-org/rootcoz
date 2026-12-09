"""Configuration settings from environment variables."""

import ipaddress
import json
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from re import _parser as sre_parse  # type: ignore[attr-defined]
from typing import Any, NamedTuple
from urllib.parse import urlparse, urlsplit, urlunsplit

from pydantic import Field, SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from rootcoz import get_child_logger
from rootcoz.ai_client import normalize_provider
from rootcoz.metadata_rules import load_metadata_rules
from rootcoz.tag_facets import TagFacet, parse_tag_facets
from rootcoz.url_utils import (
    _parse_valid_url,
    has_whitespace_or_control,
    is_safe_navigation_url,
    mask_stored_url,
    strip_nonprintable,
    validate_http_url,
)
from rootcoz.utils import normalize_identifier, strip_gating_text
from rootcoz.vapid import get_vapid_config

logger = get_child_logger(__name__)

#: Refresh a token this many seconds before its reported expiry. Shared by
#: every token consumer (browser Red Hat SSO session bundles, Greenwave's OIDC
#: client-credentials cache) so the margins cannot drift apart.
TOKEN_REFRESH_MARGIN_SECONDS: float = 60.0

# Defaults for the Prow artifact download limits (see ``Settings``).
# Single source of truth — ``rootcoz.sources.prow_source`` reuses them as
# fallback limits for callers that do not pass settings.
PROW_ARTIFACTS_MAX_SIZE_MB = 50
PROW_ARTIFACT_MAX_FILE_SIZE_MB = 10
PROW_ARTIFACTS_MAX_OBJECTS = 5_000

# Upper bound (in MB) for per-artifact Jenkins size cap (``jenkins_artifacts_max_size_mb``).
# Combined with ``EXTRACT_SIZE_MULTIPLIER`` (10x), this bounds peak extracted artifact
# storage per build to 20 GiB and prevents unbounded per-request memory/disk overrides.
JENKINS_ARTIFACTS_MAX_SIZE_MB_MAX = 2048

# Valid values for the explicit ``jira_auth_mode`` setting.
JIRA_AUTH_MODES = ("oauth", "basic", "pat", "atst")

# Valid values for the explicit ``greenwave_auth_mode`` setting.
GREENWAVE_AUTH_MODES = (
    "bearer",
    "oidc",
    "kerberos",
    "mtls",
    "basic",
    "none",
    "sso",
)

#: The recorded reason when no Jira connection can be resolved. Cause-free on
#: purpose: it is persisted on a result and replayed on re-analysis, and it is
#: also computed on per-request settings, where the deployment may well be
#: configured — the field detail belongs to ``jira_availability``'s DEBUG line.
_JIRA_NO_CONNECTION_REASON = (
    "Jira search cannot run: no Jira connection can be resolved from these settings"
)

# Roles a new registration may default to (``admin`` is granted, never default).
DEFAULT_USER_ROLES = ("viewer", "reviewer", "operator")

# Largest INTEGER SQLite can bind and store. A row-cap setting above it would be
# accepted by ``ge=0`` alone and then fail to bind in the retention keep-set's
# ``LIMIT ?``, so every pass would fail for ever on a value that looked legal.
SQLITE_INT_MAX = 2**63 - 1

# Ceiling for the results-retention age limit (100 years), the same order of
# magnitude the audit settings accept.
RESULTS_RETENTION_DAYS_MAX = 36500

# Ceilings for the pi-sidecar transcript retention budgets. The sidecar
# multiplies them by 86_400_000 and 1_048_576, so these keep its arithmetic
# inside Number.MAX_SAFE_INTEGER, and they match the Helm schema's digit
# limits one to one.
SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS = 999_999
SIDECAR_TRANSCRIPTS_MAX_SIZE_MB = 999_999_999

# Upper bound for ``max_concurrent_graft_builds`` (shared with ``engine/graft.py``
# so per-job worker pools can wake queued repos when the limit is raised live).
MAX_CONCURRENT_GRAFT_BUILDS_CEILING = 16

# Settings that live only in the DB store: no environment variable ever maps to
# them, so a stray env var (or dotenv entry) of the same name is ignored,
# matching the pydantic-settings source hook that drops them. Their writes stay
# on the PUT/import paths, the ones that record the mode-switch audit detail —
# the persist endpoint records its own action instead, and refuses a DB-only key
# outright because there is no env value to promote.
DB_ONLY_SETTINGS = frozenset({"jira_auth_mode", "greenwave_auth_mode"})

#: Built-in ReDoS-safe build-tag regex used when ``GREENWAVE_TAG_PATTERN`` is unset.
DEFAULT_GREENWAVE_TAG_PATTERN = (
    r"^v?(?P<ver>\d+\.\d+(?:\.\d+)?)(?:\.[A-Za-z0-9]+)?-\d+(?:\.[A-Za-z0-9_]+)?$"
)

#: Shared discovery hint for Greenwave/WaiverDB policy and permission endpoints.
GREENWAVE_DISCOVERY_HINT = (
    "Discover your deployment's exact subject_type, product_versions "
    "patterns, and test_case_name values via read-only "
    "GET <greenwave-url>/api/v1.0/policies and "
    "GET <waiverdb-url>/api/v1.0/permissions."
)


def normalize_greenwave_subject_type(value: str | None) -> str:
    """Normalize ``greenwave_subject_type``; blank/invisible values become ``""``."""
    return normalize_identifier(value) or ""


_GREENWAVE_KRB5_FORBIDDEN_CHARS = frozenset({"@", "/", "\\"})


def validate_greenwave_krb5_component(value: str | None, field_name: str) -> str | None:
    """Validate a Kerberos SPN component (service, hostname, or realm).

    Strips leading/trailing whitespace and returns ``None`` when blank.
    Rejects Kerberos principal delimiters (``@``, ``/``, ``\\``), internal
    whitespace, ASCII control characters, and Unicode invisible/non-printable
    characters so one setting cannot inject extra principal components or a
    realm override into ``service/hostname@REALM``.

    Raises:
        ValueError: When a non-empty value contains forbidden characters.
    """
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if (
        any(ch in _GREENWAVE_KRB5_FORBIDDEN_CHARS for ch in cleaned)
        or has_whitespace_or_control(cleaned)
        or strip_gating_text(cleaned) != cleaned
    ):
        raise ValueError(
            f"Invalid {field_name}: must not contain '@', '/', '\\', "
            "whitespace, or control/invisible characters"
        )
    return cleaned


def extract_greenwave_krb5_hostname(url: str) -> str:
    """Extract and validate the bare Kerberos target hostname from *url*.

    Strips leading/trailing whitespace, rejects blank or whitespace/control-
    bearing URLs, parses the hostname via :func:`urllib.parse.urlsplit`
    (catching malformed IPv6 URLs), and validates the bare hostname with
    :func:`validate_greenwave_krb5_component`.

    Raises:
        ValueError: When *url* has no valid hostname or contains forbidden
            SPN/control characters.
    """
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("Invalid greenwave_url hostname: URL must not be empty")
    if has_whitespace_or_control(cleaned):
        raise ValueError(
            "Invalid greenwave_url hostname: must not contain '@', '/', '\\', "
            "whitespace, or control/invisible characters"
        )
    try:
        host = (urlsplit(cleaned).hostname or "").strip()
    except ValueError as exc:
        raise ValueError("Invalid greenwave_url hostname: malformed URL") from exc
    if not host:
        raise ValueError("Invalid greenwave_url hostname: URL has no hostname")
    validated = validate_greenwave_krb5_component(host, "greenwave_url hostname")
    if not validated:
        raise ValueError("Invalid greenwave_url hostname: URL has no hostname")
    return validated


#: Maximum allowed length for ``GREENWAVE_TAG_PATTERN``.
GREENWAVE_TAG_PATTERN_MAX_LENGTH = 256

#: Maximum allowed length for ``GREENWAVE_PRODUCT``.
GREENWAVE_PRODUCT_MAX_LENGTH = 256

#: Maximum allowed length for ``GREENWAVE_SUBJECT_TYPE``.
GREENWAVE_SUBJECT_TYPE_MAX_LENGTH = 256

#: Cap on multiplicative backtracking paths (branches and bounded variable repeats).
_GREENWAVE_MAX_CHOICE_BUDGET = 64

#: Built-in placeholder names for Greenwave default templates.
GREENWAVE_TEMPLATE_VARS: tuple[str, ...] = (
    "job_name",
    "build_number",
    "team",
    "tier",
    "version",
    "tag",
)

#: Built-in Greenwave template variable names that ``GREENWAVE_TAG_PATTERN``
#: named capturing groups must not collide with.
GREENWAVE_RESERVED_TAG_GROUPS: frozenset[str] = frozenset(GREENWAVE_TEMPLATE_VARS)
_GREENWAVE_TAG_GROUP_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_GREENWAVE_REPEAT_OPS = frozenset(
    op
    for name in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT")
    if (op := getattr(sre_parse, name, None)) is not None
)
_GREENWAVE_FORBIDDEN_OPS = frozenset(
    op
    for name in ("GROUPREF", "GROUPREF_EXISTS", "ASSERT", "ASSERT_NOT", "ATOMIC_GROUP")
    if (op := getattr(sre_parse, name, None)) is not None
)
_GREENWAVE_CONSUMING_OPS = frozenset(
    (
        sre_parse.LITERAL,
        sre_parse.NOT_LITERAL,
        sre_parse.IN,
        sre_parse.ANY,
        sre_parse.CATEGORY,
    )
)


def _reject_disallowed_regex_extensions(pattern: str) -> None:
    """Reject inline regex comments/flags/extensions other than ``(?:...)`` and ``(?P<name>...)``."""
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[":
            i += 1
            if i < n and pattern[i] == "^":
                i += 1
            if i < n and pattern[i] == "]":
                i += 1
            while i < n and pattern[i] != "]":
                i += 2 if pattern[i] == "\\" else 1
            i += 1
            continue
        if ch == "(" and i + 1 < n and pattern[i + 1] == "?":
            if pattern.startswith("(?:", i):
                i += 3
                continue
            if pattern.startswith("(?P<", i):
                i += 4
                continue
            raise ValueError(
                "greenwave_tag_pattern only allows (?:...) and (?P<name>...) "
                "regex extensions (inline comments, flags, lookarounds, "
                "conditionals, and backreferences are not permitted)"
            )
        i += 1


class _AtomCharset(NamedTuple):
    """Positive character set of a single regex atom for disjointness checks."""

    ranges: tuple[tuple[int, int], ...]
    has_unicode_digit: bool = False


@dataclass(frozen=True, slots=True)
class _BroadPrev:
    """An active broad/unprovable variable-length repeat and concrete separators seen since."""

    separators: tuple[_AtomCharset, ...] = ()


type _PrevVarEntry = _AtomCharset | _BroadPrev


def _to_prev_entry(atom: _AtomCharset | None) -> _PrevVarEntry:
    """Convert an optional charset into a tracked ``prev_variable`` entry."""
    return atom if atom is not None else _BroadPrev()


def _union_atom_charsets(left: _AtomCharset, right: _AtomCharset) -> _AtomCharset:
    """Return the deduplicated union of two positive atom charsets."""
    return _AtomCharset(
        tuple(dict.fromkeys((*left.ranges, *right.ranges))),
        has_unicode_digit=(left.has_unicode_digit or right.has_unicode_digit),
    )


def _prev_entry_disjoint(
    prev_entry: _PrevVarEntry, target_atom: _AtomCharset | None
) -> bool:
    """Return True only when ``prev_entry`` is provably separated from ``target_atom``."""
    if target_atom is None:
        return False
    if isinstance(prev_entry, _BroadPrev):
        return any(
            _atoms_provably_disjoint(sep, target_atom) for sep in prev_entry.separators
        )
    return _atoms_provably_disjoint(prev_entry, target_atom)


def _single_atom_charset(subpattern: Any) -> _AtomCharset | None:
    """Return the exact positive charset if ``subpattern`` is a single provable atom."""
    nodes = subpattern
    while len(nodes) == 1 and nodes[0][0] == sre_parse.SUBPATTERN:
        nodes = nodes[0][1][3]
    if len(nodes) != 1:
        return None
    op, av = nodes[0]
    if op == sre_parse.LITERAL:
        return _AtomCharset(((av, av),))
    if op == sre_parse.CATEGORY:
        if av == sre_parse.CATEGORY_DIGIT:
            return _AtomCharset((), has_unicode_digit=True)
        return None
    if op == sre_parse.IN:
        ranges: list[tuple[int, int]] = []
        has_unicode_digit = False
        for item_op, item_av in av:
            if item_op == sre_parse.LITERAL:
                ranges.append((item_av, item_av))
            elif item_op == sre_parse.RANGE:
                ranges.append((item_av[0], item_av[1]))
            elif item_op == sre_parse.CATEGORY and item_av == sre_parse.CATEGORY_DIGIT:
                has_unicode_digit = True
            else:
                return None
        if not ranges and not has_unicode_digit:
            return None
        return _AtomCharset(tuple(ranges), has_unicode_digit=has_unicode_digit)
    return None


def _edge_atom_charset(subpattern: Any, *, trailing: bool) -> _AtomCharset | None:
    """Return the positive charset of the leading or trailing atom, or None if unprovable."""
    nodes = reversed(subpattern) if trailing else subpattern
    edge: tuple[Any, Any] | None = None
    for op, av in nodes:
        if op == sre_parse.AT:
            continue
        edge = (op, av)
        break
    if edge is None:
        return None
    edge_op, edge_av = edge
    if edge_op == sre_parse.SUBPATTERN:
        return _edge_atom_charset(edge_av[3], trailing=trailing)
    if edge_op == sre_parse.BRANCH:
        branch_atoms: list[_AtomCharset] = []
        for branch in edge_av[1]:
            atom = _edge_atom_charset(branch, trailing=trailing)
            if atom is None:
                return None
            branch_atoms.append(atom)
        if not branch_atoms:
            return None
        ranges = tuple(dict.fromkeys(r for atom in branch_atoms for r in atom.ranges))
        has_unicode_digit = any(atom.has_unicode_digit for atom in branch_atoms)
        return _AtomCharset(ranges, has_unicode_digit=has_unicode_digit)
    if edge_op in _GREENWAVE_REPEAT_OPS:
        min_r, _max_r, inner = edge_av
        if min_r == 0:
            return None
        return _edge_atom_charset(inner, trailing=trailing)
    return _single_atom_charset([(edge_op, edge_av)])


def _leading_atom_charset(subpattern: Any) -> _AtomCharset | None:
    """Return the positive charset of the first matching atom, or None if unprovable."""
    return _edge_atom_charset(subpattern, trailing=False)


def _trailing_atom_charset(subpattern: Any) -> _AtomCharset | None:
    """Return the positive charset of the last matching atom, or None if unprovable."""
    return _edge_atom_charset(subpattern, trailing=True)


def _range_overlaps_unicode_digit(lo: int, hi: int) -> bool:
    """Return True if any code point in ``[lo, hi]`` may match ``\\d`` under ``re.UNICODE``."""
    if hi <= 0x7F:
        return lo <= ord("9") and hi >= ord("0")
    if hi - lo > 256:
        # Conservatively assume overlap rather than scanning huge Unicode ranges.
        return True
    return any(chr(cp).isdigit() for cp in range(lo, hi + 1))


def _atoms_provably_disjoint(
    left: _AtomCharset | None, right: _AtomCharset | None
) -> bool:
    """Return True only when two single-atom charsets cannot share any character."""
    if left is None or right is None:
        return False
    if left.has_unicode_digit and right.has_unicode_digit:
        return False
    for a_lo, a_hi in left.ranges:
        for b_lo, b_hi in right.ranges:
            if a_lo <= b_hi and b_lo <= a_hi:
                return False
    if left.has_unicode_digit and any(
        _range_overlaps_unicode_digit(lo, hi) for lo, hi in right.ranges
    ):
        return False
    return not (
        right.has_unicode_digit
        and any(_range_overlaps_unicode_digit(lo, hi) for lo, hi in left.ranges)
    )


def _body_atom_charset(subpattern: Any) -> _AtomCharset | None:
    """Return the union positive charset of all consuming atoms, or None if broad/empty."""
    atoms: list[_AtomCharset] = []

    def _collect(nodes: Any) -> bool:
        for op, av in nodes:
            if op == sre_parse.AT:
                continue
            if op == sre_parse.SUBPATTERN:
                if not _collect(av[3]):
                    return False
            elif op == sre_parse.BRANCH:
                for branch in av[1]:
                    if not _collect(branch):
                        return False
            elif op in _GREENWAVE_REPEAT_OPS:
                if not _collect(av[2]):
                    return False
            else:
                atom = _single_atom_charset([(op, av)])
                if atom is None:
                    return False
                atoms.append(atom)
        return True

    if not _collect(subpattern) or not atoms:
        return None
    ranges = tuple(dict.fromkeys(r for atom in atoms for r in atom.ranges))
    has_unicode_digit = any(atom.has_unicode_digit for atom in atoms)
    return _AtomCharset(ranges, has_unicode_digit=has_unicode_digit)


def _validate_greenwave_regex_ast(pattern: str) -> None:
    """Walk Python's parsed regex AST to reject ReDoS constructs and unsafe ops."""
    parsed = sre_parse.parse(pattern)
    if parsed.state.flags != int(re.UNICODE):
        raise ValueError("greenwave_tag_pattern must not use inline regex flags")

    def _walk(
        nodes: Any,
        *,
        inside_repeater: bool,
        prev_variable: tuple[_PrevVarEntry, ...] = (),
    ) -> tuple[int, int, tuple[_PrevVarEntry, ...]]:
        """Return (unbounded broad repeater count, choice budget, trailing variable atoms).

        ``prev_variable`` carries the atoms a variable-length quantifier may
        still be backtracking over, so an overlapping adjacent quantifier is
        refused before it can blow up. ``choice_budget`` multiplies branching
        and bounded-variable choices across sequence items to block exponential
        alternation/optional chains.
        """
        broad_repeaters = 0
        choice_budget = 1
        for op, av in nodes:
            if op in _GREENWAVE_FORBIDDEN_OPS:
                raise ValueError(
                    "greenwave_tag_pattern must not use lookarounds, "
                    "backreferences, conditionals, or atomic groups"
                )
            if op == sre_parse.SUBPATTERN:
                _, add_flags, del_flags, subpattern = av
                if add_flags or del_flags:
                    raise ValueError(
                        "greenwave_tag_pattern must not use inline regex flags"
                    )
                child_broad, child_choices, prev_variable = _walk(
                    subpattern,
                    inside_repeater=inside_repeater,
                    prev_variable=prev_variable,
                )
                broad_repeaters += child_broad
                choice_budget *= child_choices
                if choice_budget > _GREENWAVE_MAX_CHOICE_BUDGET:
                    raise ValueError(
                        "greenwave_tag_pattern exceeds maximum backtracking "
                        "choice complexity (potential ReDoS)"
                    )
            elif op in _GREENWAVE_REPEAT_OPS:
                min_r, max_r, subpattern = av
                if inside_repeater:
                    raise ValueError(
                        "greenwave_tag_pattern must not contain nested "
                        "quantifiers (potential ReDoS)"
                    )
                if max_r == sre_parse.MAXREPEAT:
                    _walk(subpattern, inside_repeater=True, prev_variable=())
                    body_atom = _body_atom_charset(subpattern)
                    if body_atom is None:
                        broad_repeaters += 1
                    if broad_repeaters > 1:
                        raise ValueError(
                            "greenwave_tag_pattern must not contain multiple unbounded "
                            "wildcard/broad quantifiers in the same branch (potential ReDoS)"
                        )
                    lead_atom = _leading_atom_charset(subpattern)
                    if any(
                        not _prev_entry_disjoint(
                            prev_entry,
                            body_atom
                            if isinstance(prev_entry, _BroadPrev)
                            else lead_atom,
                        )
                        for prev_entry in prev_variable
                    ):
                        raise ValueError(
                            "greenwave_tag_pattern must not contain adjacent "
                            "variable-length quantifiers (potential ReDoS)"
                        )
                    prev_entry = _to_prev_entry(body_atom)
                    prev_variable = (
                        tuple(dict.fromkeys((*prev_variable, prev_entry)))
                        if min_r == 0
                        else (prev_entry,)
                    )
                elif max_r == 0:
                    _walk(
                        subpattern,
                        inside_repeater=inside_repeater,
                        prev_variable=(),
                    )
                elif min_r != max_r:
                    # A bounded but variable-length repeat (``a?``, ``a{0,3}``,
                    # ``a{2,5}``) backtracks like an unbounded one, so an
                    # overlapping or unprovable neighbour is rejected fail-closed.
                    lead_atom = _leading_atom_charset(subpattern)
                    body_atom = _body_atom_charset(subpattern) if max_r >= 2 else None
                    if any(
                        not _prev_entry_disjoint(
                            prev_entry,
                            body_atom
                            if max_r >= 2 and isinstance(prev_entry, _BroadPrev)
                            else lead_atom,
                        )
                        for prev_entry in prev_variable
                    ):
                        raise ValueError(
                            "greenwave_tag_pattern must not contain adjacent "
                            "variable-length quantifiers (potential ReDoS)"
                        )
                    span = max_r - min_r + 1
                    if span > _GREENWAVE_MAX_CHOICE_BUDGET:
                        raise ValueError(
                            "greenwave_tag_pattern exceeds maximum backtracking "
                            "choice complexity (potential ReDoS)"
                        )
                    child_broad, child_choices, after_body = _walk(
                        subpattern,
                        inside_repeater=(inside_repeater or max_r >= 2),
                        prev_variable=prev_variable,
                    )
                    if child_choices == 1:
                        repeat_choices = span
                    else:
                        repeat_choices = 0
                        for count in range(min_r, max_r + 1):
                            repeat_choices += child_choices**count
                            if repeat_choices > _GREENWAVE_MAX_CHOICE_BUDGET:
                                raise ValueError(
                                    "greenwave_tag_pattern exceeds maximum backtracking "
                                    "choice complexity (potential ReDoS)"
                                )
                    choice_budget *= repeat_choices
                    if choice_budget > _GREENWAVE_MAX_CHOICE_BUDGET:
                        raise ValueError(
                            "greenwave_tag_pattern exceeds maximum backtracking "
                            "choice complexity (potential ReDoS)"
                        )
                    broad_repeaters += child_broad
                    # Single-pass optional ``?`` only exposes its trailing edge;
                    # multi-pass bounded repeats (``max_r >= 2``) can loop back
                    # across their full body charset.
                    repeat_atom = (
                        _trailing_atom_charset(subpattern) if max_r == 1 else body_atom
                    )
                    prev_variable = tuple(
                        dict.fromkeys(
                            (
                                *(prev_variable if min_r == 0 else ()),
                                *after_body,
                                _to_prev_entry(repeat_atom),
                            )
                        )
                    )
                else:
                    # A fixed count consumes a determinate amount, so it is not
                    # an adjacency candidate itself, but the body's trailing
                    # variable atom still is. Fixed counts >= 2 iterate to a
                    # fixed point (capped) so transitive separator widening
                    # propagates across repeated atoms.
                    for step in range(min(min_r, 32)):
                        child_broad, child_choices, next_prev = _walk(
                            subpattern,
                            inside_repeater=(inside_repeater or max_r >= 2),
                            prev_variable=prev_variable,
                        )
                        if step == 0:
                            if child_broad > 0:
                                broad_repeaters += child_broad * min_r
                            choice_budget *= child_choices
                            if choice_budget > _GREENWAVE_MAX_CHOICE_BUDGET:
                                raise ValueError(
                                    "greenwave_tag_pattern exceeds maximum backtracking "
                                    "choice complexity (potential ReDoS)"
                                )
                        elif child_broad > 0:
                            broad_repeaters += child_broad * (min_r - step)
                        if broad_repeaters > 1:
                            raise ValueError(
                                "greenwave_tag_pattern must not contain multiple unbounded "
                                "wildcard/broad quantifiers in the same branch (potential ReDoS)"
                            )
                        if next_prev == prev_variable or not next_prev:
                            prev_variable = next_prev
                            break
                        prev_variable = next_prev
            elif op == sre_parse.BRANCH:
                if inside_repeater:
                    raise ValueError(
                        "greenwave_tag_pattern must not contain alternation "
                        "inside a repeating quantifier (potential ReDoS)"
                    )
                _, branches = av
                max_branch_broad = 0
                branch_choices = 0
                branch_outs: list[_PrevVarEntry] = []
                for branch in branches:
                    branch_broad, child_choices, branch_out = _walk(
                        branch,
                        inside_repeater=False,
                        prev_variable=prev_variable,
                    )
                    max_branch_broad = max(max_branch_broad, branch_broad)
                    branch_choices += child_choices
                    if branch_choices > _GREENWAVE_MAX_CHOICE_BUDGET:
                        raise ValueError(
                            "greenwave_tag_pattern exceeds maximum backtracking "
                            "choice complexity (potential ReDoS)"
                        )
                    branch_outs.extend(branch_out)
                broad_repeaters += max_branch_broad
                choice_budget *= branch_choices
                if choice_budget > _GREENWAVE_MAX_CHOICE_BUDGET:
                    raise ValueError(
                        "greenwave_tag_pattern exceeds maximum backtracking "
                        "choice complexity (potential ReDoS)"
                    )
                prev_variable = tuple(dict.fromkeys(branch_outs))
            elif op in _GREENWAVE_CONSUMING_OPS:
                if prev_variable:
                    op_atom = _single_atom_charset([(op, av)])
                    if op_atom is None:
                        broad_repeaters += 1
                        prev_variable = (_BroadPrev(),)
                    else:
                        next_entries: list[_PrevVarEntry] = []
                        for p in prev_variable:
                            if isinstance(p, _BroadPrev):
                                widened: list[_AtomCharset] = []
                                overlapped = False
                                for sep in p.separators:
                                    if _atoms_provably_disjoint(sep, op_atom):
                                        widened.append(sep)
                                    else:
                                        overlapped = True
                                        widened.append(
                                            _union_atom_charsets(sep, op_atom)
                                        )
                                if not overlapped:
                                    widened.append(op_atom)
                                next_entries.append(
                                    _BroadPrev(tuple(dict.fromkeys(widened)))
                                )
                            elif not _atoms_provably_disjoint(p, op_atom):
                                next_entries.append(_union_atom_charsets(p, op_atom))
                        prev_variable = tuple(dict.fromkeys(next_entries))
            elif op == sre_parse.AT:
                pass

            if broad_repeaters > 1:
                raise ValueError(
                    "greenwave_tag_pattern must not contain multiple unbounded "
                    "wildcard/broad quantifiers in the same branch (potential ReDoS)"
                )

        return broad_repeaters, choice_budget, prev_variable

    _walk(parsed, inside_repeater=False)


def validate_greenwave_tag_pattern(value: str) -> str:
    """Validate and strip ``GREENWAVE_TAG_PATTERN``.

    Empty string is valid (disables tag extraction). Non-empty values must be
    at most 256 characters, compile cleanly, avoid disallowed regex extensions
    and ReDoS constructs (validated against Python's parsed regex AST), and
    only use named capture groups matching ``^[a-z][a-z0-9_]*$`` that do not
    collide with reserved built-in variables.
    """
    cleaned = value.strip()
    if not cleaned:
        return ""
    if len(cleaned) > GREENWAVE_TAG_PATTERN_MAX_LENGTH:
        raise ValueError(
            "greenwave_tag_pattern must be at most "
            f"{GREENWAVE_TAG_PATTERN_MAX_LENGTH} characters"
        )
    try:
        compiled = re.compile(cleaned)
    except re.error as exc:
        raise ValueError(f"greenwave_tag_pattern is not a valid regex: {exc}") from exc
    _reject_disallowed_regex_extensions(cleaned)
    _validate_greenwave_regex_ast(cleaned)
    for group_name in compiled.groupindex:
        if group_name in GREENWAVE_RESERVED_TAG_GROUPS:
            raise ValueError(
                f"greenwave_tag_pattern capture group '{group_name}' collides "
                "with a reserved built-in variable "
                f"({', '.join(sorted(GREENWAVE_RESERVED_TAG_GROUPS))})"
            )
        if not _GREENWAVE_TAG_GROUP_NAME_RE.match(group_name):
            raise ValueError(
                f"greenwave_tag_pattern capture group '{group_name}' must match "
                "^[a-z][a-z0-9_]*$"
            )
    return cleaned


def _validate_greenwave_text(
    value: str | None, *, field_name: str, max_length: int
) -> str:
    """Validate and strip an optional single-line Greenwave text setting.

    Empty or whitespace-only values normalize to ``""``. Rejects non-string
    inputs (other than ``None``), control / non-printable / invisible /
    Unicode line-separator (U+2028, U+2029) characters, and stripped values
    longer than *max_length* characters.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    if strip_nonprintable(value) != value or strip_gating_text(value) != value:
        raise ValueError(
            f"{field_name} must not contain control or invisible characters"
        )
    cleaned = value.strip()
    if len(cleaned) > max_length:
        raise ValueError(f"{field_name} must be at most {max_length} characters")
    return cleaned


def validate_greenwave_product(value: str | None) -> str:
    """Validate and strip optional ``GREENWAVE_PRODUCT`` policy filter.

    Empty or whitespace-only values normalize to ``""`` (unscoped). Rejects
    non-string inputs, ASCII control / Unicode non-printable or invisible
    characters (CR, LF, NUL, tabs, bidi/zero-width chars, U+2028/U+2029),
    and stripped values longer than :data:`GREENWAVE_PRODUCT_MAX_LENGTH`
    characters.
    """
    return _validate_greenwave_text(
        value,
        field_name="GREENWAVE_PRODUCT",
        max_length=GREENWAVE_PRODUCT_MAX_LENGTH,
    )


def validate_greenwave_subject_type(value: str | None) -> str:
    """Validate and strip optional ``GREENWAVE_SUBJECT_TYPE`` setting.

    Empty or whitespace-only values normalize to ``""`` (unset). Rejects
    non-string inputs, ASCII control / Unicode non-printable or invisible
    characters (CR, LF, NUL, tabs, bidi/zero-width chars, U+2028/U+2029),
    and stripped values longer than :data:`GREENWAVE_SUBJECT_TYPE_MAX_LENGTH`
    characters.
    """
    return _validate_greenwave_text(
        value,
        field_name="GREENWAVE_SUBJECT_TYPE",
        max_length=GREENWAVE_SUBJECT_TYPE_MAX_LENGTH,
    )


def validate_greenwave_url_structure(
    value: str | None,
    env_name: str,
) -> None:
    """Structurally validate a Greenwave URL; never scheme-dependent.

    Raises for a syntactically invalid port, a missing hostname, or
    userinfo/query/fragment (credentials embedded in a URL would risk
    leaking into logs and errors). The URL itself is intentionally NOT
    echoed in the error message for the same reason.

    The scheme rule (credentials must not travel over plain HTTP) does NOT
    live in Settings construction: ``GREENWAVE_URL`` may come from the
    environment while ``greenwave_auth_mode`` is DB-only, and raising on
    the mismatch would make the merged config unvalidatable —
    ``get_settings()`` then falls back to env-only and silently drops
    every database override. The scheme rule is enforced where a
    credential would actually be sent: the settings write path
    (``_validate_settings_updates``) and ``build_greenwave_auth``.

    Raises:
        ValueError: When *value* is set but not a valid bare HTTP(S) URL
            (hostname required; userinfo, query, and fragment not allowed).
    """
    if not value:
        return
    # One shared parser with validate_http_url (rootcoz.url_utils):
    # whitespace/control characters, a malformed authority or port, a
    # non-HTTP(S) scheme, a missing hostname, userinfo, query, and fragment
    # all make it return None. HTTP and HTTPS both pass here on purpose —
    # the credential-aware scheme rule lives in validate_greenwave_url and
    # must stay out of Settings construction (see the class docstring).
    if (
        _parse_valid_url(
            value,
            allowed_schemes=("http", "https"),
            reject_userinfo=True,
            reject_query_fragment=True,
        )
        is None
    ):
        # Distinguish the one failure mode with its own actionable message.
        # urlsplit itself raises for a malformed authority (unmatched IPv6
        # bracket), while .port raises for a non-numeric port; the former
        # stays the generic structural message, never the raw urlsplit text.
        try:
            parts = urlsplit(value)
        except ValueError:
            parts = None
        if parts is not None and not has_whitespace_or_control(value):
            try:
                _ = parts.port
            except ValueError as exc:
                raise ValueError(
                    f"Invalid {env_name}: URL contains an invalid port"
                ) from exc
        raise ValueError(
            f"Invalid {env_name}: must be an "
            "HTTP(S) URL with a hostname "
            "(userinfo, query, and fragment are not allowed)"
        )


def _is_loopback_hostname(hostname: str | None) -> bool:
    """True when *hostname* refers to the local loopback interface."""
    if not hostname:
        return False
    if hostname.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def validate_greenwave_url(
    value: str | None,
    env_name: str,
    *,
    allow_http: bool = False,
) -> None:
    """Validate a Greenwave WaiverDB URL for a write or a push.

    Structural validation (see :func:`validate_greenwave_url_structure`)
    plus the scheme rule: these URLs are push targets for writes, so they
    must be strict HTTPS — plain ``http://`` is legal only when
    ``allow_http`` is set (the credential-less ``none`` auth mode) AND the
    target hostname is loopback (``localhost``, ``127.0.0.0/8``, ``::1``).
    This is the write-path/auth-build half of the scheme rule; Settings
    construction runs the structural half only.

    Raises:
        ValueError: When *value* is set but not a valid bare HTTPS URL
            (or loopback HTTP URL when *allow_http* is set).
    """
    validate_greenwave_url_structure(value, env_name)
    if not value:
        return
    parts = urlsplit(value)
    if parts.scheme == "https":
        return
    if allow_http and parts.scheme == "http" and _is_loopback_hostname(parts.hostname):
        return
    if allow_http:
        raise ValueError(
            f"Invalid {env_name}: must be an HTTPS URL "
            "(or loopback http:// in 'none' mode) with a hostname "
            "(userinfo, query, and fragment are not allowed)"
        )
    raise ValueError(
        f"Invalid {env_name}: must be an HTTPS URL with a hostname "
        "(userinfo, query, and fragment are not allowed)"
    )


def is_sendable_bearer_value(value: str) -> bool:
    """True when *value* can be sent as a ``Bearer`` credential.

    Non-empty printable ASCII with no whitespace, for two different reasons.
    Whitespace is legal in an HTTP field value but would silently split the
    scheme from the credential (``Authorization: Bearer a b`` is accepted by
    h11 and mangled), so it is refused. A control character is worse: HTTPX
    itself does not validate a header value, but the HTTP/1.1 transport under
    it (h11) rejects one with ``Illegal header value b'...'`` — a message that
    quotes the token — which the push error path would then carry into a
    result message and a warning log. Non-ASCII fails at the ascii encoding of
    the header.

    Punctuation is left unconstrained on purpose: an opaque token or a JWT is
    not this client's to police.
    """
    return bool(value) and all(33 <= ord(char) <= 126 for char in value)


def greenwave_scheme_error(settings: Settings, mode: str) -> str | None:
    """Why the configured targets cannot carry this mode's credentials, if so.

    The single predicate behind both the push boundary
    (:func:`rootcoz.exporters.greenwave_auth.build_greenwave_auth`, which
    refuses) and :attr:`Settings.greenwave_enabled` (which must not advertise
    an exporter whose every push is guaranteed to fail). Keeping it here means
    the two can never disagree, and keeps it OUT of Settings construction,
    which has to stay mergeable when the URL comes from the environment and
    the mode only from the database.

    Args:
        settings: Effective settings.
        mode: Normalised auth mode (an unset mode is inert — no error).

    Returns:
        A human-readable reason, or ``None`` when the targets are acceptable.
    """
    if not mode:
        return None
    allow_http = mode == "none"
    checks: list[tuple[str | None, str, bool]] = [
        (settings.greenwave_url, "GREENWAVE_URL", allow_http)
    ]
    # The token endpoint carries the client secret only in oidc mode.
    if mode == "oidc":
        checks.append(
            (settings.greenwave_oidc_token_url, "GREENWAVE_OIDC_TOKEN_URL", False)
        )
    for value, env_name, http_ok in checks:
        try:
            validate_greenwave_url(value, env_name, allow_http=http_ok)
        except ValueError as exc:
            return str(exc)
    return None


def invalid_bearer_token_error(key: str, value: str) -> str | None:
    """Return an error string if a non-empty bearer token cannot be sent in an HTTP header.

    Leading and trailing whitespace is stripped first (matching Settings
    normalization for secret fields). Empty or whitespace-only values
    return ``None`` (clearing a token is allowed).
    """
    stripped = value.strip()
    if not stripped or is_sendable_bearer_value(stripped):
        return None
    return (
        f"Invalid {key.upper()}: cannot be sent in an HTTP header "
        "(contains whitespace, control characters, or non-ASCII)"
    )


def greenwave_token_shape_error(settings: Settings, mode: str) -> str | None:
    """Why a configured bearer token cannot be sent, or ``None`` when it can.

    The readiness check consulted by :attr:`Settings.greenwave_enabled`, which
    must not advertise an exporter whose every push is guaranteed to fail.
    This check and the settings write path share
    :func:`invalid_bearer_token_error`; the push boundary
    (``_require_header_token``) enforces the same
    :func:`is_sendable_bearer_value` predicate on ``Settings``-normalized
    tokens, so the three cannot disagree.

    Only ``bearer`` puts a configured secret straight into a header. ``basic``
    encodes its credentials, ``kerberos``/``mtls`` do not send the secret as a
    header value, and ``oidc``'s token comes from the IdP at request time —
    that one is checked when it is fetched.

    Args:
        settings: Effective settings.
        mode: Normalised auth mode (an unset mode is inert — no error).

    Returns:
        A human-readable reason naming the setting, or ``None`` when every
        configured bearer token can be sent.
    """
    if mode != "bearer":
        return None
    secret = settings.greenwave_api_token
    if secret is None:
        return None
    return invalid_bearer_token_error("greenwave_api_token", secret.get_secret_value())


def greenwave_krb5_component_error(settings: Settings, mode: str) -> str | None:
    """Why configured Kerberos SPN components cannot be used, or ``None`` when valid.

    Readiness predicate consulted by :attr:`Settings.greenwave_enabled` so an
    exporter whose Kerberos SPN settings (realm, service, or target hostname)
    would be rejected at the push boundary is not advertised as enabled.

    Args:
        settings: Effective settings.
        mode: Normalised auth mode (only ``kerberos`` is checked).

    Returns:
        A human-readable reason, or ``None`` when every configured Kerberos
        SPN component is valid.
    """
    if mode != "kerberos":
        return None
    try:
        validate_greenwave_krb5_component(
            settings.greenwave_krb5_realm, "GREENWAVE_KRB5_REALM"
        )
        validate_greenwave_krb5_component(
            settings.greenwave_krb5_service, "GREENWAVE_KRB5_SERVICE"
        )
        if settings.greenwave_url:
            extract_greenwave_krb5_hostname(settings.greenwave_url)
    except ValueError as exc:
        return str(exc)
    return None


def _split_outside_brackets(raw: str) -> list[str]:
    """Split string on commas that are not inside square brackets."""
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    for ch in raw:
        if ch == "[":
            depth += 1
            current.append(ch)
        elif ch == "]":
            depth -= 1
            if depth < 0:
                raise ValueError("Unmatched closing bracket in peer config")
            current.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    if depth != 0:
        raise ValueError("Unmatched opening bracket in peer config")
    parts.append("".join(current))
    return parts


def parse_peer_configs(raw: str) -> list[dict[str, str]]:
    """Parse 'provider:model,provider:model' into list of dicts.

    Model names may contain commas inside square brackets
    (e.g. ``openai:gpt-5.4[context=272k,reasoning=medium]``).

    Raises ValueError on malformed input. Empty string returns [].
    """
    if not raw or not raw.strip():
        return []
    result = []
    for i, entry in enumerate(_split_outside_brackets(raw)):
        entry = entry.strip()
        if not entry:
            raise ValueError(f"Empty entry at position {i + 1} in peer config: '{raw}'")
        if ":" not in entry:
            raise ValueError(
                f"Invalid peer config at position {i + 1}: '{entry}' (expected 'provider:model')"
            )
        provider, model = entry.split(":", 1)
        provider, model = normalize_provider(provider.strip()), model.strip()
        if not provider:
            raise ValueError(f"Empty provider at position {i + 1}: '{entry}'")
        if not model:
            raise ValueError(f"Empty model at position {i + 1}: '{entry}'")
        result.append({"ai_provider": provider, "ai_model": model})
    return result


def parse_additional_repos(raw: str) -> list[dict[str, Any]]:
    """Parse 'name:url,name:url' or 'name:url:ref@token' into list of dicts.

    Token is separated from the URL (or URL:ref) by ``@token`` at the end.
    To specify a token without a ref, use ``name:https://host/repo@token``.
    To specify both ref and token, use ``name:https://host/repo:ref@token``.

    Raises ValueError on malformed input. Empty string returns [].
    """
    if not raw or not raw.strip():
        return []
    result = []
    for i, entry in enumerate(raw.split(",")):
        entry = entry.strip()
        if not entry:
            raise ValueError(f"Empty entry at position {i + 1} in additional repos")
        if ":" not in entry:
            raise ValueError(
                f"Invalid additional repo at position {i + 1} (expected 'name:url')"
            )
        name, url_raw = entry.split(":", 1)
        name = name.strip()
        url_raw = url_raw.strip()
        if not name:
            raise ValueError(f"Empty name at position {i + 1}")
        if not url_raw:
            raise ValueError(f"Empty URL at position {i + 1}")
        # Extract token: look for @token after the path (not in the netloc)
        try:
            token = _extract_token_from_url_spec(url_raw)
            if token:
                # Remove the @token suffix from url_raw
                url_raw = url_raw[: url_raw.rfind("@" + token)]
            url, ref = parse_repo_ref(url_raw)
        except ValueError as exc:
            # Position and name only — the URL itself may carry a credential.
            raise ValueError(
                f"Invalid additional repo URL at position {i + 1} for '{name}'"
            ) from exc
        entry_dict: dict[str, Any] = {"name": name, "url": url, "ref": ref}
        if token:
            entry_dict["token"] = token
        result.append(entry_dict)

    names = [r["name"] for r in result]
    dupes = [n for n in names if names.count(n) > 1]
    if dupes:
        raise ValueError(
            f"Duplicate additional repo names: {', '.join(sorted(set(dupes)))}"
        )

    return result


def duplicate_additional_repo_names(raw: str) -> list[str]:
    """Names declared more than once in an ``additional_repos`` string.

    The name is the clone directory, so a repeat loses one of the repos. Checked
    without the full parse, so a malformed entry cannot hide the collision.
    """
    names = [entry.split(":", 1)[0].strip() for entry in raw.split(",") if ":" in entry]
    return sorted({name for name in names if names.count(name) > 1})


def _extract_token_from_url_spec(url_spec: str) -> str:
    """Extract a token from a URL spec like 'https://host/repo@token'.

    The token is the part after the last '@' that appears after the
    URL's netloc (i.e., in the path portion). Returns empty string
    if no token is found.
    """
    parts = urlsplit(url_spec)
    # Check for @token in the path portion (after netloc)
    # The token is the last @-separated segment of the full path+ref portion
    full_after_netloc = url_spec
    if parts.scheme and parts.netloc:
        scheme_netloc = f"{parts.scheme}://{parts.netloc}"
        full_after_netloc = url_spec[len(scheme_netloc) :]

    if "@" not in full_after_netloc:
        return ""

    # The token is everything after the last '@' in the path portion
    candidate = full_after_netloc.rsplit("@", 1)[1]
    # Token should not contain '/' or ':' (those indicate it's part of the URL)
    if "/" in candidate or ":" in candidate or not candidate:
        return ""
    return candidate


def parse_repo_ref(raw: str) -> tuple[str, str]:
    """Extract git ref from a URL string.

    Format: 'url:ref' where ref is appended after the repo path with a colon.
    Examples:
        'https://github.com/org/repo:develop' -> ('https://github.com/org/repo', 'develop')
        'https://github.com/org/repo:feature/foo' -> ('https://github.com/org/repo', 'feature/foo')
        'https://github.com/org/repo' -> ('https://github.com/org/repo', '')
        'https://gitlab.internal:8443/org/repo:v1.0.0' -> ('https://gitlab.internal:8443/org/repo', 'v1.0.0')
        '' -> ('', '')
    """
    if not raw or not raw.strip():
        return ("", "")
    raw = raw.strip()

    parts = urlsplit(raw)
    path = parts.path or ""
    if ":" in path:
        repo_path, ref = path.split(":", 1)
        clean_url = urlunsplit(
            (parts.scheme, parts.netloc, repo_path, parts.query, parts.fragment)
        )
        return (clean_url, ref)
    return (raw, "")


def safe_parse_repo_ref(raw: str) -> tuple[str, str]:
    """``parse_repo_ref`` for a stored value: a malformed URL never raises.

    Rule 2 of #562: a value already persisted in the DB degrades per
    repository (logged once, credential-free, treated as absent) instead of
    breaking startup, re-analysis, or chat. A value no clone could use — one
    with no ``scheme://`` at all, which ``parse_repo_ref`` returns unchanged —
    is absent too, not an available repository (#581 Qodo r3). The schemes
    match what :func:`~rootcoz.repository.sanitize_clone_url` accepts, so a
    stored ``http://`` value still replays.
    """
    if not raw or not str(raw).strip():
        return ("", "")
    url, ref = "", ""
    try:
        url, ref = parse_repo_ref(raw)
    except ValueError:
        pass
    schemes = ("http", "https", "git")
    if not url or _parse_valid_url(url, allowed_schemes=schemes) is None:
        logger.warning(
            "Ignoring malformed repository URL: %s", mask_stored_url(str(raw))
        )
        return ("", "")
    return (url, ref)


def validate_tests_repo_url(value: str | None) -> str | None:
    """Validate a caller-supplied ``tests_repo_url`` at the request boundary.

    ``None``/``""`` mean "not set" / "clear the server default". Otherwise the
    value must be an ``https://`` or ``git://`` repository URL, optionally with
    a ``:ref`` suffix, and may not carry whitespace or a control character
    anywhere — the ref reaches ``git clone --branch`` and ``urlsplit`` would
    silently drop a tab or newline. Every failure mode gets one message that
    names the field and never echoes the input.
    """
    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return ""
    try:
        clean_url, _ref = parse_repo_ref(raw)
        if not clean_url:
            raise ValueError("empty repository URL")
        if has_whitespace_or_control(raw):
            raise ValueError("value contains whitespace or control characters")
        validate_http_url(
            clean_url, field_name="tests_repo_url", allowed_schemes=("https", "git")
        )
    except ValueError as exc:
        raise ValueError(
            "tests_repo_url must be a valid https:// or git:// repository URL "
            "(optionally with :ref)"
        ) from exc
    return raw


class ReportPortalConfig(NamedTuple):
    """Typed access to Report Portal settings.

    ``api_token`` is kept as :class:`SecretStr` to preserve redaction
    guarantees — callers must call ``.get_secret_value()`` at the point
    of use (e.g. when constructing the RP client).
    """

    url: str | None
    api_token: SecretStr | None
    project: str | None
    verify_ssl: bool
    enabled: bool
    push_classifications: bool
    push_rootcoz_url: bool
    push_tracker_links: bool


DEFAULT_FEEDBACK_REPO_URL = "https://github.com/myk-org/rootcoz"


def normalize_feedback_repo_url(value: str | None) -> str:
    """Normalize feedback_repo_url so blank/whitespace coerces to the upstream default."""
    return (value or "").strip() or DEFAULT_FEEDBACK_REPO_URL


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Vertex AI configuration (set by container environment)
    # These env vars are read by @myk-org/pi-vertex-claude in the sidecar, not by this application:
    # - CLOUD_ML_REGION=<region>
    # - ANTHROPIC_VERTEX_PROJECT_ID=<project>

    # Jenkins configuration (optional; can be provided per-request via API body).
    # Empty string means "not configured"; checked with `if not self.jenkins_url`.
    jenkins_url: str = Field(
        default="",
        description=(
            "Default Jenkins server URL, used when a request does not supply "
            "one. Empty means every request must name its Jenkins."
        ),
    )
    jenkins_user: str = Field(
        default="",
        description=(
            "Username paired with jenkins_password for the Jenkins API. "
            "Empty means unauthenticated Jenkins access."
        ),
    )
    jenkins_password: str = Field(
        default="",
        repr=False,
        description=(
            "Password or API token for jenkins_user. Empty means "
            "unauthenticated Jenkins access."
        ),
    )
    jenkins_ssl_verify: bool = Field(
        default=True,
        description=(
            "Verify TLS certificates for Jenkins connections. Turn off only "
            "for a Jenkins with a self-signed certificate."
        ),
    )
    jenkins_timeout: int = Field(
        default=30,
        gt=0,
        description=(
            "Timeout for a single Jenkins API request, in seconds. Default 30. "
            "Jenkins only."
        ),
    )

    # Optional defaults (can be overridden per-request in webhook)
    tests_repo_url: str | None = Field(
        default=None,
        description=(
            "Repository cloned for the tests under analysis, and the issue "
            "target for GitHub. Empty means a request must supply one."
        ),
    )
    tests_repo_token: SecretStr | None = Field(
        default=None,
        description=(
            "GitHub token for the tests repository, used when a request does "
            "not supply its own. Empty means a private repo needs a "
            "per-request token."
        ),
    )
    feedback_repo_url: str = Field(
        default=DEFAULT_FEEDBACK_REPO_URL,
        description=(
            "GitHub repository URL for user feedback issues "
            f"(blank falls back to {DEFAULT_FEEDBACK_REPO_URL})."
        ),
    )
    # Jira integration (optional). Each auth method is a fully
    # self-contained definition — its own URL and TLS verification. The
    # ONLY settings shared across methods: jira_project_key,
    # jira_max_results, jira_site_url, enable_jira, enable_jira_issues.
    jira_email: str | None = Field(
        default=None,
        description=(
            "Atlassian account email for the basic auth method, paired with "
            "the API token. Empty means basic auth cannot be used."
        ),
    )
    jira_api_token: SecretStr | None = Field(
        default=None,
        description=(
            "Atlassian API token for the basic auth method, paired with the "
            "email. Empty means basic auth cannot be used."
        ),
    )
    jira_pat: SecretStr | None = Field(
        default=None,
        description=(
            "Personal access token for Jira Server/Data Center (pat auth "
            "method). Empty means pat auth cannot be used."
        ),
    )
    jira_project_key: str | None = Field(
        default=None,
        description=(
            "Jira project new bug reports go to, and the scope of duplicate "
            "search (e.g. OCPBUGS). Empty disables Jira."
        ),
    )
    jira_max_results: int = Field(
        default=5,
        gt=0,
        description=(
            "How many candidate issues are fetched per search before relevance "
            "is judged."
        ),
    )
    # basic method (Jira Cloud email + API token)
    jira_cloud_url: str = Field(
        default="",
        description=(
            "Jira Cloud site URL for the basic auth method (email + API token)."
        ),
    )
    jira_cloud_ssl_verify: bool = Field(
        default=True,
        description=(
            "Verify TLS certificates for Jira Cloud basic-auth connections "
            "(basic method). Set to False for self-signed certs."
        ),
    )
    # pat method (Jira Server/DC bearer PAT)
    jira_server_url: str = Field(
        default="",
        description=(
            "Jira Server/Data Center base URL for the pat auth method "
            "(bearer personal access token)."
        ),
    )
    jira_server_ssl_verify: bool = Field(
        default=True,
        description=(
            "Verify TLS certificates for Jira Server/DC PAT connections "
            "(pat method). Set to False for self-signed certs."
        ),
    )
    # oauth method (Atlassian OAuth 2.0 credential)
    jira_oauth_ssl_verify: bool = Field(
        default=True,
        description=(
            "Verify TLS certificates for Atlassian OAuth 2.0 connections "
            "(oauth method: token minting and the api.atlassian.com "
            "gateway)."
        ),
    )
    # Atlassian "OAuth 2.0 credential for service accounts" — a third,
    # additional connection method alongside Cloud basic auth and Server/DC
    # PAT. The stored value is the credential's permanent CLIENT SECRET
    # (ATOA-prefixed); short-lived access tokens are minted from it via
    # client_credentials at auth.atlassian.com (see rootcoz.jira).
    jira_oauth_client_secret: SecretStr | None = Field(
        default=None,
        description=(
            "Permanent client secret (ATOA) of the Atlassian OAuth 2.0 "
            "credential; access tokens are minted from it. Empty means oauth "
            "auth cannot be used."
        ),
    )
    atlassian_oauth_cloud_id: str | None = Field(
        default=None,
        description=(
            "Atlassian cloud ID of the site — the sole API locator for the "
            "oauth and atst methods, whose gateway URLs carry no site name. "
            "Empty leaves both methods without an API endpoint."
        ),
    )
    # Client ID of the OAuth 2.0 credential — required together with the
    # client secret to mint access tokens for the oauth auth method.
    atlassian_oauth_client_id: str | None = Field(
        default=None,
        description=(
            "Client ID of the same OAuth 2.0 credential, required with its "
            "secret to mint access tokens. Empty means oauth auth cannot be "
            "used."
        ),
    )
    # atst method (Atlassian service-account scoped token, ATST-prefixed):
    # an already-minted access token sent as Bearer directly against the
    # scoped api.atlassian.com gateway — no token minting, unlike the
    # oauth method's ATOA client secret. Reuses atlassian_oauth_cloud_id
    # as the API locator and jira_oauth_ssl_verify for TLS.
    jira_atst_token: SecretStr | None = Field(
        default=None,
        description=(
            "Atlassian service-account scoped token (ATST) for the atst "
            "auth method — sent as Bearer against the scoped "
            "api.atlassian.com gateway."
        ),
    )
    # Site URL for browse links (shared across methods; the scoped
    # api.atlassian.com gateway URL of the oauth method cannot yield one).
    jira_site_url: str | None = Field(
        default=None,
        description=(
            "Jira site URL used for browse links in comments and issue bodies "
            "— the oauth and atst gateway URLs cannot yield one. Empty leaves "
            "links out."
        ),
    )
    # DB-only Jira auth method selection (Server Settings UI) — REQUIRED
    # for the Jira integration. When set, ONLY that method's fields are
    # used. Unset disables Jira entirely: no credentials are read, no
    # inference. Never read from the environment (see
    # settings_customise_sources); set via PUT /api/admin/settings.
    jira_auth_mode: str | None = Field(
        default=None,
        description=(
            "Explicit Jira auth method: 'oauth', 'basic', 'pat', or 'atst' "
            "(Server Settings only). Unset disables the Jira integration "
            "(no auto-detection)."
        ),
    )

    # Explicit Jira toggle (optional)
    enable_jira: bool | None = Field(
        default=None,
        description=(
            "Turn Jira on or off. Off disables every Jira read and write, "
            "whatever the credentials."
        ),
    )

    # Explicit GitHub issue creation toggle (optional)
    enable_github_issues: bool | None = Field(
        default=None,
        description=(
            "Enable GitHub issue creation."
            " When None, enabled if TESTS_REPO_URL and GITHUB_TOKEN are configured."
        ),
    )

    # Explicit Jira issue creation toggle (optional)
    enable_jira_issues: bool | None = Field(
        default=None,
        description="Enable Jira bug creation. When None, defaults to enabled. Independent of enable_jira.",
    )

    # AI timeout in minutes
    ai_call_timeout: int = Field(
        default=10,
        gt=0,
        description=(
            "Per-call limit in minutes (default 10). A slow call fails that "
            "one failure, not the job."
        ),
    )

    # Max concurrent AI calls
    max_concurrent_ai_calls: int = Field(
        default=3,
        gt=0,
        description=(
            "How many failures are analysed in parallel. Higher is faster and "
            "reaches provider rate limits sooner."
        ),
    )

    # Default AI provider (server-level default, can be overridden per-request)
    ai_provider: str = Field(
        default="",
        description=(
            "Default AI provider for analyses. Empty means every request must "
            "name its own provider."
        ),
    )
    # Default AI model (server-level default, can be overridden per-request)
    ai_model: str = Field(
        default="",
        description=(
            "Default AI model for analyses. Empty means every request must "
            "name its own model."
        ),
    )

    # pi-sidecar session transcript recording (sidecar >= 4.12.0).
    # Runtime-toggleable through the sidecar's /transcripts/recording
    # endpoint (pi-sidecar >= 4.14.0): a Server Settings change applies to
    # the running sidecar immediately. The env bridge still persists the
    # DB value for the next boot.
    record_transcripts: bool = Field(
        default=False,
        description=(
            "Record pi-sidecar session transcripts (JSONL, redacted) under "
            "/data for admin-only retrieval. Applies immediately via the "
            "sidecar runtime toggle (pi-sidecar >= 4.14.0) — no restart "
            "needed."
        ),
    )

    # Peer analysis configuration
    peer_ai_configs: str = Field(
        default="",
        description=(
            "Second-opinion models as provider:model, comma-separated. Each "
            "peer reviews the failure and its verdict is shown beside the "
            "primary analysis."
        ),
    )
    peer_analysis_max_rounds: int = Field(
        default=3,
        ge=1,
        le=10,
        description=(
            "Maximum debate rounds between the primary analysis and the peer models."
        ),
    )

    # Additional repositories for AI analysis context
    additional_repos: str = Field(
        default="",
        description=(
            "Extra repositories cloned beside the test repository so the AI "
            "can read the code under test, as name:URL entries — "
            "comma-separated, with optional :ref and @token suffixes."
        ),
    )
    max_workspace_graph_mb: int = Field(
        default=1024,
        ge=16,
        le=1_048_576,
        description=(
            "Disk budget, in MB, for the code-graph indexes of one analysis"
            " workspace (all cloned repositories together). The only graph size"
            " cap: raise it for very large repositories."
        ),
    )
    graft_build_timeout_seconds: int = Field(
        default=120,
        ge=30,
        le=1800,
        description=(
            "Per-repository timeout in seconds for building a code graph "
            "(starts after acquiring a build slot)."
        ),
    )
    max_concurrent_graft_builds: int = Field(
        default=4,
        ge=1,
        le=MAX_CONCURRENT_GRAFT_BUILDS_CEILING,
        description=(
            "Maximum number of code-graph builds running at once across "
            "the whole server."
        ),
    )
    max_concurrent_repo_clones: int = Field(
        default=10,
        gt=0,
        description=(
            "How many repository clones run at once across the whole server, "
            "tests repository included: every analysis and chat shares this "
            "one ceiling rather than each getting it."
        ),
    )
    max_concurrent_analyses: int = Field(
        default=10,
        gt=0,
        description=(
            "Maximum number of analyses running at once (default 10). Further"
            " submissions are accepted and queued as 'pending' until a slot frees."
        ),
    )
    analysis_clone_depth: int = Field(
        default=1,
        ge=1,
        description=(
            "Commits cloned per repository for an analysis workspace (tests "
            "repository and additional repositories). Defaults to 1 because "
            "analysis reads the working tree and code graph rather than git "
            "history; raise only if custom project tooling requires history."
        ),
    )
    chat_clone_depth: int = Field(
        default=1,
        ge=1,
        description=(
            "Commits cloned per repository for a chat workspace. Smaller is "
            "faster: the chat AI reads the working tree, not git history, so "
            "extra commits only serve a session that runs git log or git show."
        ),
    )
    repo_clone_timeout_seconds: int = Field(
        default=900,
        gt=0,
        description=(
            "Wall-clock ceiling, in seconds, for one repository clone -- the whole"
            " ladder (by-id fetch or clone, SSL retry, checkout) shares it. Both"
            " the by-id fetch and clone run in their own process group and are"
            " killed as a group at the ceiling, so a remote that accepts and then"
            " never answers fails the clone with a reason instead of holding the"
            " job. Raise this for a very large repository over a slow link."
        ),
    )

    # Jenkins artifacts configuration
    jenkins_artifacts_max_size_mb: int = Field(
        default=500,
        gt=0,
        le=JENKINS_ARTIFACTS_MAX_SIZE_MB_MAX,
        description=(
            "Size cap, in MB, for one Jenkins artifact (1–2048). A larger "
            "artifact is skipped, not truncated; total extracted artifact "
            "disk usage for a build is cumulatively capped at 10x this limit."
        ),
    )

    @field_validator("jenkins_artifacts_max_size_mb", mode="before")
    @classmethod
    def _clamp_legacy_jenkins_artifacts_max_size_mb(cls, v: object) -> object:
        """Clamp pre-existing env/DB values above the ceiling instead of failing boot.

        Deployments that set ``JENKINS_ARTIFACTS_MAX_SIZE_MB`` or saved a DB
        override above ``JENKINS_ARTIFACTS_MAX_SIZE_MB_MAX`` before #601 must
        still boot and retain their other DB settings. Admin write paths check
        ``Field(le=...)`` metadata before calling ``Settings.model_validate``,
        so new saves above the cap are still rejected with 400.
        """
        if isinstance(v, bool):
            return v
        try:
            number = int(v) if isinstance(v, int) else int(str(v).strip())
        except TypeError, ValueError:
            return v
        if number > JENKINS_ARTIFACTS_MAX_SIZE_MB_MAX:
            logger.warning(
                "Clamping jenkins_artifacts_max_size_mb (%d MB) to maximum "
                "allowed (%d MB)",
                number,
                JENKINS_ARTIFACTS_MAX_SIZE_MB_MAX,
            )
            return JENKINS_ARTIFACTS_MAX_SIZE_MB_MAX
        return v

    # Artifact download toggle
    get_job_artifacts: bool = Field(
        default=True,
        description=(
            "Download the build's artifacts (screenshots, logs, reports) into "
            "the job workspace so the AI can read them. It applies to Jenkins "
            "and Prow alike, which is why it lives with the analysis rather "
            "than under one source."
        ),
    )

    # Prow configuration (optional; can be provided per-request via API body)
    prow_url: str = Field(
        default="",
        description="Default Prow Deck URL (e.g. https://prow.ci.openshift.org)",
    )
    gcs_bucket: str = Field(
        default="",
        description="Default GCS bucket for Prow artifacts (e.g. test-platform-results)",
    )

    # Prow artifact download limits (server-level deployment settings).
    prow_artifacts_max_size_mb: int = Field(
        default=PROW_ARTIFACTS_MAX_SIZE_MB,
        gt=0,
        description="Total budget in MB for downloaded Prow artifacts",
    )
    prow_artifact_max_file_size_mb: int = Field(
        default=PROW_ARTIFACT_MAX_FILE_SIZE_MB,
        gt=0,
        description="Max size in MB of a single downloaded Prow artifact",
    )
    prow_artifacts_max_objects: int = Field(
        default=PROW_ARTIFACTS_MAX_OBJECTS,
        gt=0,
        description="Max number of GCS objects listed per Prow build",
    )

    # Jenkins job monitoring (wait for completion before analysis)
    wait_for_completion: bool = Field(
        default=True,
        description=(
            "Poll the Jenkins build until it finishes before analysing it. "
            "Off analyses the build in whatever state it is when the job is "
            "submitted. Jenkins only."
        ),
    )
    poll_interval_minutes: int = Field(
        default=2,
        gt=0,
        description=(
            "Minutes between build-status checks while waiting for a Jenkins "
            "build. Jenkins only."
        ),
    )
    max_wait_minutes: int = Field(
        default=0,
        ge=0,
        description=(
            "Stop waiting after this many minutes and analyse what exists. "
            "0 waits indefinitely. Jenkins only."
        ),
    )

    # Write allow-list — a layer ON TOP of roles, not a replacement for them:
    # with a non-empty value every authenticated non-admin who is not listed
    # gets 403 on the write routes even when their role would allow the
    # action, and empty removes only this extra restriction (each user's role
    # still decides what they may do). Admins always bypass. Admin-editable
    # in Server Settings (registered in settings_registry.py).
    allowed_users: str = Field(
        default="",
        description=(
            "Write allow-list for deployments where a wide population can "
            "authenticate (self-registration, or a trusted proxy/SSO): when "
            "set, only these usernames may create or modify data. Empty = no "
            "username restriction — each user's role decides what they may do. "
            "It never grants a permission, and admins always bypass it."
        ),
    )

    # Default role for new user registrations
    default_user_role: str = Field(
        default="reviewer",
        description=(
            "Default role assigned to new user registrations. "
            "Must be 'viewer', 'reviewer', or 'operator'. Defaults to 'reviewer'."
        ),
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Drop the DB-only auth-mode fields from the env/dotenv sources.

        The auth methods are selected ONLY in Server Settings (DB); the
        ``JIRA_AUTH_MODE`` and ``GREENWAVE_AUTH_MODE`` environment
        variables are deliberately ignored. Init kwargs (DB-override merge
        in ``get_settings()``, admin PUT validation) and ``model_copy``
        pinning are unaffected.
        """

        def _without_auth_mode(
            source: PydanticBaseSettingsSource,
        ) -> PydanticBaseSettingsSource:
            def _load() -> dict[str, Any]:
                data = source()
                for db_only in DB_ONLY_SETTINGS:
                    data.pop(db_only, None)

                def _alias_value(alias: str) -> str | None:
                    # Aliases resolve from os.environ (the env source) AND
                    # the source's own data: the dotenv source surfaces
                    # unknown keys from the .env file in ``data`` (later
                    # dropped by ``extra='ignore'``), so aliases present
                    # ONLY in .env are still readable here instead of being
                    # silently lost.
                    env_value = os.environ.get(alias)
                    if env_value is not None:
                        return env_value
                    return data.get(alias.lower()) or None

                # Deprecated alias: JIRA_OAUTH_ACCESS_TOKEN feeds the renamed
                # jira_oauth_client_secret when the canonical env var is
                # unset. The canonical name always wins once set.
                alias_secret = _alias_value("JIRA_OAUTH_ACCESS_TOKEN")
                if "jira_oauth_client_secret" not in data and alias_secret:
                    data["jira_oauth_client_secret"] = alias_secret
                # Deprecated aliases for the removed shared settings: JIRA_URL
                # feeds both per-method URL fields and JIRA_SSL_VERIFY all
                # three per-method verify flags, each only when its canonical
                # env var is unset. Canonical names always win once set.
                alias_url = _alias_value("JIRA_URL")
                if alias_url:
                    for target in ("jira_cloud_url", "jira_server_url"):
                        if target not in data:
                            data[target] = alias_url
                alias_ssl = _alias_value("JIRA_SSL_VERIFY")
                if alias_ssl:
                    for target in (
                        "jira_oauth_ssl_verify",
                        "jira_cloud_ssl_verify",
                        "jira_server_ssl_verify",
                    ):
                        if target not in data:
                            data[target] = alias_ssl
                return data

            return _load

        return (
            init_settings,
            _without_auth_mode(env_settings),
            _without_auth_mode(dotenv_settings),
            file_secret_settings,
        )

    @field_validator("jira_auth_mode")
    @classmethod
    def _validate_jira_auth_mode(cls, value: str | None) -> str | None:
        """Accept only the four known methods (or empty — Jira disabled)."""
        mode = (value or "").strip().lower()
        if mode and mode not in JIRA_AUTH_MODES:
            raise ValueError(
                f"jira_auth_mode must be one of {', '.join(JIRA_AUTH_MODES)} "
                f"(case-insensitive, got {value!r})"
            )
        return mode or None

    @field_validator("greenwave_auth_mode")
    @classmethod
    def _validate_greenwave_auth_mode(cls, value: str | None) -> str | None:
        """Accept only the seven known methods (or empty — disabled)."""
        mode = (value or "").strip().lower()
        if mode and mode not in GREENWAVE_AUTH_MODES:
            raise ValueError(
                f"greenwave_auth_mode must be one of "
                f"{', '.join(GREENWAVE_AUTH_MODES)} "
                f"(case-insensitive, got {value!r})"
            )
        return mode or None

    @field_validator("greenwave_product")
    @classmethod
    def _validate_greenwave_product(cls, value: str) -> str:
        """Validate optional product/policy filter for Greenwave discovery."""
        return validate_greenwave_product(value)

    @field_validator("greenwave_subject_type")
    @classmethod
    def _validate_greenwave_subject_type(cls, value: str) -> str:
        """Validate optional WaiverDB subject_type for Greenwave gating."""
        return validate_greenwave_subject_type(value)

    @field_validator("greenwave_tag_pattern")
    @classmethod
    def _validate_greenwave_tag_pattern(cls, value: str) -> str:
        """Validate optional regex for extracting Greenwave template vars from tags."""
        return validate_greenwave_tag_pattern(value)

    @field_validator("default_user_role")
    @classmethod
    def _validate_default_role(cls, v: str) -> str:
        if v not in DEFAULT_USER_ROLES:
            # Case-sensitive: the values are RBAC identifiers, not free text.
            raise ValueError(
                f"DEFAULT_USER_ROLE must be one of: "
                f"{', '.join(DEFAULT_USER_ROLES)} (case-sensitive)"
            )
        return v

    @field_validator("prow_url", mode="before")
    @classmethod
    def _validate_prow_url(cls, v: object) -> str:
        from rootcoz.prow_validation import normalize_prow_url

        try:
            return normalize_prow_url(v)
        except ValueError, TypeError:
            # Rule 2 of #562: a stored value degrades (one credential-free
            # line) instead of invalidating startup, settings import, or every
            # ``get_settings()`` refresh.
            logger.warning(
                "Ignoring malformed stored PROW_URL: %s", mask_stored_url(str(v))
            )
            return ""

    @field_validator("gcs_bucket", mode="before")
    @classmethod
    def _validate_gcs_bucket(cls, v: object) -> str:
        from rootcoz.prow_validation import normalize_gcs_bucket

        return normalize_gcs_bucket(v)

    # Admin authentication
    admin_key: str = Field(
        default="",
        repr=False,
        description=(
            "Bootstrap admin API key: signs in and authenticates as the admin "
            "superuser. Comes from the ADMIN_KEY deployment env and cannot be "
            "set here; empty means there is no bootstrap admin."
        ),
    )  # ROOTCOZ_ADMIN_KEY — bootstraps admin superuser
    secure_cookies: bool = Field(
        default=True,
        description=(
            "Mark session cookies Secure and HttpOnly. Turn off only for "
            "plain-HTTP local access."
        ),
    )  # Set to False for local HTTP dev

    # Trust reverse-proxy headers (e.g., X-Forwarded-User from OAuth proxy).
    # When enabled, auto-identifies users from the X-Forwarded-User header.
    # Only enable behind a trusted reverse proxy (e.g., OpenShift oauth-proxy).
    trust_proxy_headers: bool = Field(
        default=False,
        description=(
            "Accept X-Forwarded-User as the authenticated identity. Enable "
            "only behind a proxy that sets it, otherwise any caller can "
            "claim any username."
        ),
    )

    # Trusted public base URL — used for result_url and tracker links.
    # When set, _extract_base_url() returns this value verbatim.
    # When unset, _extract_base_url() returns an empty string (relative
    # URLs only) — request Host / X-Forwarded-* headers are never trusted.
    public_base_url: str | None = Field(
        default=None,
        description=(
            "Origin used in links rootcoz posts (comments, issues, "
            "pull-request notes). Must be reachable by whoever reads them."
        ),
    )

    # first-party SSO (issue #197). A provider is offered only when both its id
    # and its secret are set; PUBLIC_BASE_URL is required to build the callback,
    # because the redirect must never be derived from request headers.
    sso_google_client_id: str = Field(
        default="",
        description=(
            "OAuth client id from the Google Cloud Console. Google sign-in is"
            " offered only when this and the client secret are both set."
        ),
    )
    sso_google_client_secret: SecretStr | None = Field(
        default=None,
        description=(
            "OAuth client secret for that client. Stored encrypted and masked;"
            " clearing it hides the Google button."
        ),
    )

    # GitHub is OAuth2, not OIDC: no issuer, and the email comes from its API.
    sso_github_client_id: str = Field(
        default="",
        description=(
            "OAuth App client id from GitHub. GitHub sign-in is offered only when"
            " this and the client secret are both set; the app needs the"
            " 'user:email' scope so a verified address is available."
        ),
    )
    sso_github_client_secret: SecretStr | None = Field(
        default=None,
        description=(
            "OAuth App client secret from GitHub. Stored encrypted and masked."
        ),
    )

    # OpenShift needs two origins (its OAuth server and its API server), Red Hat
    # SSO one; both are per deployment rather than fixed like Google's.
    sso_openshift_client_id: str = Field(
        default="",
        description=(
            "OAuth client id from the cluster's OpenShift OAuth server."
            " OpenShift sign-in is offered only when the id, the secret,"
            " SSO_OPENSHIFT_ISSUER and SSO_OPENSHIFT_API_URL are all set."
        ),
    )
    sso_openshift_client_secret: SecretStr | None = Field(
        default=None,
        description=(
            "OAuth client secret for the OpenShift OAuth client. Stored encrypted"
            " and masked."
        ),
    )
    sso_openshift_issuer: str = Field(
        default="",
        description=(
            "OAuth-server origin of the cluster, used for the code exchange, e.g."
            " 'https://oauth-openshift.apps.example.com'. OpenShift issues opaque"
            " access tokens and no ID token, so there is no 'iss' claim to match:"
            " the account, its identities and the email are read from"
            " SSO_OPENSHIFT_API_URL. No '/.well-known/...' path and no trailing"
            " path. Must be https (http only for a loopback dev server); any other"
            " value is refused, so a misconfiguration cannot silently hide the"
            " button."
        ),
    )
    sso_openshift_api_url: str = Field(
        default="",
        description=(
            "URL of the cluster's API server, e.g. 'https://api.example.com:6443'."
            " The OAuth server above serves only '/oauth/*', so the account and"
            " identity reads go here. Must be https (http only for a loopback dev"
            " server); any other value is refused, so a misconfiguration cannot"
            " silently fail every login."
        ),
    )
    sso_redhat_client_id: str = Field(
        default="",
        description=(
            "Client id of the Red Hat SSO (Keycloak) realm client. Red Hat SSO"
            " sign-in is offered only when the id, the secret and"
            " SSO_REDHAT_ISSUER are all set."
        ),
    )
    sso_redhat_client_secret: SecretStr | None = Field(
        default=None,
        description=(
            "Client secret for the Red Hat SSO realm client. Stored encrypted and"
            " masked."
        ),
    )
    sso_redhat_issuer: str = Field(
        default="",
        description=(
            "Issuer of the Red Hat SSO realm — exactly the value it puts in its ID"
            " token's 'iss' claim, e.g."
            " 'https://sso.redhat.com/auth/realms/redhat-external'. Must be https"
            " (http only for a loopback dev server); any other value is refused, so"
            " a misconfiguration cannot silently hide the button."
        ),
    )

    #: Email domains allowed to sign in through any SSO provider, comma-separated.
    #: Unlike ``ALLOWED_USERS``, a malformed entry here is *rejected* at save time
    #: rather than silently dropped: a silently dropped domain would quietly widen
    #: or narrow who can sign in.
    #: (``redhat.com,example.org``). Empty means no restriction. An entry matches
    #: the domain itself and its subdomains, never a look-alike suffix.
    sso_allowed_domains: str = Field(
        default="",
        description=(
            "Comma-separated email domains allowed to sign in with SSO, e.g."
            " 'redhat.com,example.org' (a leading '@' is accepted). An entry"
            " admits that domain and its real subdomains — 'redhat.com' allows"
            " 'eng.redhat.com' but not 'notredhat.com'. Checked on every SSO"
            " login; a login whose address is missing or unverified is refused"
            " while this is set. Empty disables the check."
        ),
    )

    @field_validator("sso_allowed_domains")
    @classmethod
    def _validate_sso_allowed_domains(cls, value: str) -> str:
        """Reject a malformed allow-list where it is written, not at login.

        Args:
            value: The raw setting.

        Returns:
            The value unchanged; validation only.

        Raises:
            ValueError: When an entry is a wildcard, a scheme or a path.
        """
        normalize_domain_list(value)
        return value

    #: How long a login attempt's state (CSRF nonce + PKCE verifier) stays valid.
    sso_state_ttl_seconds: int = Field(
        default=600,
        gt=0,
        description="Lifetime of an SSO login attempt's state cookie, in seconds.",
    )
    sso_device_code_ttl_seconds: int = Field(
        default=600,
        gt=0,
        description=(
            "Lifetime of a CLI device-authorization code, in seconds. The human "
            "has this long to approve it in the browser."
        ),
    )
    sso_device_poll_interval_seconds: int = Field(
        default=5,
        gt=0,
        description=(
            "Minimum interval the CLI must wait between device-code polls, in "
            "seconds. The server refuses an earlier poll with 'slow_down'."
        ),
    )

    # GitHub (optional) -- for comment enrichment (PR status)
    github_token: SecretStr | None = Field(
        default=None,
        description=(
            "Server GitHub token for PR-status enrichment and issue creation. "
            "Empty disables both."
        ),
    )

    # Report Portal integration (optional)
    # Flat fields for env var + settings UI compatibility; use `rp` property for typed access.
    reportportal_url: str | None = Field(
        default=None,
        description=(
            "Base URL of the ReportPortal instance. Empty disables ReportPortal."
        ),
    )
    reportportal_api_token: SecretStr | None = Field(
        default=None,
        description=(
            "ReportPortal API token that authenticates the push. Empty "
            "disables ReportPortal."
        ),
    )
    reportportal_project: str | None = Field(
        default=None,
        description=(
            "ReportPortal project that receives the pushes. Empty disables "
            "ReportPortal."
        ),
    )
    reportportal_verify_ssl: bool = Field(
        default=True,
        description="Verify SSL certificates for Report Portal connections. Set to False for self-signed certs.",
    )
    enable_reportportal: bool | None = Field(
        default=None,
        description=(
            "Enable Report Portal integration."
            " When None, enabled if REPORTPORTAL_URL, REPORTPORTAL_API_TOKEN,"
            " and REPORTPORTAL_PROJECT are configured."
        ),
    )
    rp_push_classifications: bool = Field(
        default=True,
        description=(
            "Include classification (defect type mapping) when pushing to Report Portal. "
            "Maps rootcoz classifications to RP defect types (PRODUCT_BUG, AUTOMATION_BUG, SYSTEM_ISSUE)."
        ),
    )
    rp_push_rootcoz_url: bool = Field(
        default=True,
        description="Include rootcoz analysis URL as a comment on Report Portal test items.",
    )
    rp_push_tracker_links: bool = Field(
        default=True,
        description="Include Jira/GitHub issue links as external system issues on Report Portal test items.",
    )
    rp_allow_unreviewed_push: bool = Field(
        default=False,
        description=(
            "Allow manual Report Portal pushes of jobs that still have unreviewed"
            " failures. By default all failures must be reviewed before a manual push."
        ),
    )

    # Datadog Events integration (optional). Emits one event per failed
    # test when results are pushed to the 'datadog' exporter plugin.
    datadog_api_key: SecretStr | None = Field(
        default=None,
        description=(
            "Datadog API key that authenticates event submission. Empty "
            "disables the Datadog exporter."
        ),
    )
    datadog_app_key: SecretStr | None = Field(
        default=None,
        description=(
            "Datadog application key read by the events API. Empty disables "
            "the Datadog exporter."
        ),
    )
    datadog_site: str | None = Field(
        default=None,
        description=(
            "Datadog site hostname for the v2 event intake, e.g. datadoghq.eu."
            " Required to enable the exporter."
        ),
    )
    datadog_service: str | None = Field(
        default=None,
        description="Value of the service: tag on emitted Datadog events (optional).",
    )
    datadog_env: str | None = Field(
        default=None,
        description="Value of the env: tag on emitted Datadog events (optional).",
    )
    enable_datadog: bool | None = Field(
        default=None,
        description=(
            "Push each analysis to Datadog as one event per failed test."
            " When None, enabled if DATADOG_API_KEY, DATADOG_APP_KEY, and"
            " DATADOG_SITE are configured."
        ),
    )
    dd_push_classifications: bool = Field(
        default=True,
        description=(
            "Include classification in Datadog events. Adds the tfa.classification tag,"
            " the [classification] title prefix, and the classification line in the"
            " event text."
        ),
    )
    dd_push_rootcoz_url: bool = Field(
        default=True,
        description=(
            "Include the rootcoz report link in Datadog event text"
            " (only when PUBLIC_BASE_URL is set)."
        ),
    )
    dd_push_tracker_links: bool = Field(
        default=True,
        description="Include tracked-in Jira/GitHub issue links in Datadog event text.",
    )
    dd_allow_unreviewed_push: bool = Field(
        default=False,
        description=(
            "Allow manual Datadog pushes of jobs that still have unreviewed"
            " failures. By default all failures must be reviewed before a manual push."
        ),
    )

    # Greenwave / WaiverDB exporter integration (optional, runtime-editable
    # via Server Settings — waiver pushes take per-request parameters)
    enable_greenwave: bool | None = Field(
        default=None,
        description=(
            "Enable the Greenwave exporter. Requires an explicit"
            " GREENWAVE_AUTH_MODE selection; when None, enabled if a mode"
            " is configured and its required fields are configured."
        ),
    )
    greenwave_url: str | None = Field(
        default=None,
        description=(
            "WaiverDB base URL (e.g. https://waiverdb.example.com "
            "or https://waiverdb.example.com/api/v1.0)."
        ),
    )
    greenwave_policy_url: str | None = Field(
        default=None,
        description=(
            "Optional Greenwave API base URL for read-only policy and gating "
            "decision auto-discovery (e.g. https://greenwave.example.com "
            "or https://greenwave.example.com/api/v1.0)."
        ),
    )
    greenwave_product: str = Field(
        default="",
        description=(
            "Optional product or policy filter (e.g. my-product) used to scope "
            "Greenwave policy discovery, default import, and per-job suggestions."
        ),
    )
    greenwave_api_token: SecretStr | None = Field(
        default=None,
        description="WaiverDB bearer auth token (bearer auth mode).",
    )
    # DB-only Greenwave auth method selection (Server Settings UI) —
    # REQUIRED for the Greenwave exporter, mirroring jira_auth_mode. When
    # set, ONLY that method's fields are used. Unset disables the exporter
    # entirely: no credentials are read, no inference. Never read from the
    # environment (see settings_customise_sources); set via
    # PUT /api/admin/settings.
    greenwave_auth_mode: str | None = Field(
        default=None,
        description=(
            "Explicit Greenwave auth method: 'bearer', 'oidc', 'kerberos',"
            " 'mtls', 'basic', 'none', or 'sso' (Server Settings only). Unset"
            " disables the Greenwave exporter (no auto-detection)."
        ),
    )
    # oidc mode: client-credentials grant against the token URL.
    greenwave_oidc_token_url: str | None = Field(
        default=None,
        description="OIDC token endpoint URL for the oidc auth mode.",
    )
    greenwave_oidc_client_id: str | None = Field(
        default=None,
        description="OIDC client ID for the oidc auth mode.",
    )
    greenwave_oidc_client_secret: SecretStr | None = Field(
        default=None,
        description="OIDC client secret for the oidc auth mode.",
    )
    # kerberos mode: SPNEGO/Negotiate with a client keytab.
    greenwave_keytab_path: str | None = Field(
        default=None,
        description="Kerberos keytab file path for the kerberos auth mode.",
    )
    greenwave_keytab_principal: str | None = Field(
        default=None,
        description="Kerberos client principal (user@REALM) for the keytab.",
    )
    greenwave_krb5_realm: str | None = Field(
        default=None,
        description=(
            "Optional Kerberos service realm override for cross-realm SPN "
            "pinning (e.g. 'EXAMPLE.COM'). Unset lets krb5.conf resolve the "
            "service realm via hostbased service HTTP@host; setting "
            "GREENWAVE_KRB5_REALM pins the exact Kerberos service principal "
            "HTTP/host@REALM."
        ),
    )
    greenwave_krb5_service: str = Field(
        default="HTTP",
        description="Kerberos service class for the target SPN (default HTTP).",
    )
    # mtls mode: client certificate authentication at the TLS layer.
    greenwave_client_cert: str | None = Field(
        default=None,
        description="Client certificate (PEM) path for the mtls auth mode.",
    )
    greenwave_client_key: str | None = Field(
        default=None,
        description="Client key (PEM) path for the mtls auth mode.",
    )
    # Optional CA bundle (PEM file or OpenSSL-hashed directory) trusted by
    # WaiverDB and the OIDC token endpoint in EVERY auth mode.
    greenwave_ca_bundle: str | None = Field(
        default=None,
        description="CA bundle PEM file or OpenSSL-hashed CA directory (c_rehash) for WaiverDB and OIDC token endpoints (optional; falls back to GREENWAVE_VERIFY_SSL).",
    )
    # basic mode: HTTP Basic authentication.
    greenwave_basic_user: str | None = Field(
        default=None,
        description="Username for the basic auth mode.",
    )
    greenwave_basic_password: SecretStr | None = Field(
        default=None,
        description="Password for the basic auth mode.",
    )
    # sso mode: the requesting user's browser Red Hat SSO session token, with
    # an optional RFC 8693 audience exchange for WaiverDB.
    greenwave_sso_audience: str | None = Field(
        default=None,
        description=(
            "Optional target audience for RFC 8693 OIDC token exchange against "
            "Red Hat SSO for WaiverDB pushes (unset forwards the user's "
            "refreshed Red Hat SSO access token directly)."
        ),
    )
    greenwave_subject_type: str = Field(
        default="",
        description=(
            f"WaiverDB subject type for the gated artifact. {GREENWAVE_DISCOVERY_HINT}"
        ),
    )
    greenwave_tag_pattern: str = Field(
        default="",
        description=(
            "Optional regex matched against job tags (first match wins) to "
            "populate {tag} and any named capture groups (e.g. "
            "^release-(?P<release>\\d+\\.\\d+\\.\\d+)(?:-\\d+)?$) for "
            "GREENWAVE_DEFAULT_* templates. When unset, a built-in build-tag "
            "pattern extracts {tag} and {ver} automatically."
        ),
    )
    greenwave_default_subject_identifier: str = Field(
        default="",
        description=(
            "Optional template for the default Greenwave WaiverDB "
            "subject_identifier. Supports {job_name}, {build_number}, "
            "{team}, {tier}, {version}, {tag}, {ver} (from built-in "
            "build-tag extraction when GREENWAVE_TAG_PATTERN is unset, or "
            "from a custom GREENWAVE_TAG_PATTERN match), plus any named "
            "capture group from GREENWAVE_TAG_PATTERN. When configured, "
            "unresolved placeholders fail closed (HTTP 422). Only when unset "
            "falls back to a matched build tag (built-in or "
            "GREENWAVE_TAG_PATTERN), then <job_name>-<build_number> or "
            "<job_name>. "
            f"{GREENWAVE_DISCOVERY_HINT}"
        ),
    )
    greenwave_default_testcase: str = Field(
        default="",
        description=(
            "Optional template for the default Greenwave WaiverDB testcase. "
            "Supports {job_name}, {build_number}, {team}, {tier}, {version}, "
            "{tag}, {ver} (from built-in build-tag extraction when "
            "GREENWAVE_TAG_PATTERN is unset, or from a custom "
            "GREENWAVE_TAG_PATTERN match), plus any named capture group from "
            "GREENWAVE_TAG_PATTERN. When configured, unresolved placeholders "
            "fail closed (HTTP 422). Only when unset falls back to the scoped "
            "job_name. "
            f"{GREENWAVE_DISCOVERY_HINT}"
        ),
    )
    greenwave_default_product_version: str = Field(
        default="",
        description=(
            "Optional template for the default Greenwave WaiverDB "
            "product_version. Supports {job_name}, {build_number}, {team}, "
            "{tier}, {version}, {tag}, {ver} (from built-in build-tag "
            "extraction when GREENWAVE_TAG_PATTERN is unset, or from a custom "
            "GREENWAVE_TAG_PATTERN match), plus any named capture group from "
            "GREENWAVE_TAG_PATTERN. When configured, unresolved placeholders "
            "fail closed (HTTP 422). Only when unset falls back to "
            "job_metadata.version (HTTP 422 if unavailable). "
            f"{GREENWAVE_DISCOVERY_HINT}"
        ),
    )
    greenwave_default_waiver_comment: str = Field(
        default="",
        description=(
            "Optional template for an extra note appended on a new line below "
            "the 3-line base RootCoz WaiverDB comment when waiver_comment is "
            "omitted. Supports multi-line text (\\n preserved) and "
            "{job_name}, {build_number}, {team}, {tier}, {version}, {tag}, "
            "{ver} (from built-in build-tag extraction when "
            "GREENWAVE_TAG_PATTERN is unset, or from a custom "
            "GREENWAVE_TAG_PATTERN match), plus any named capture group from "
            "GREENWAVE_TAG_PATTERN. When empty or unresolved, or when a push "
            'passes an explicit blank waiver_comment (""), only the base '
            "RootCoz comment is sent."
        ),
    )
    greenwave_verify_ssl: bool = Field(
        default=True,
        description="Verify TLS certificates for WaiverDB connections.",
    )

    # Web Push (VAPID) configuration (optional, server-only)
    vapid_public_key: str = Field(
        default="",
        description=(
            "Web-push signing key (VAPID, public half) handed to the browser "
            "subscription."
        ),
    )
    vapid_private_key: str = Field(
        default="",
        repr=False,
        description=(
            "Web-push signing key (VAPID, private half); generated with the "
            "public key when left empty."
        ),
    )
    vapid_claim_email: str = Field(
        default="",
        description=(
            "Web-push contact claim (VAPID). Leave the three VAPID settings "
            "empty to disable browser push."
        ),
    )

    # Free AI models: when enabled, every user may run admin-declared free
    # provider+model pairs on server credentials (the free-pair list lives in
    # the free_ai_models table; users with the server-providers grant already
    # have the superset)
    enable_free_models: bool = Field(
        default=False,
        description=(
            "When enabled, all users may use the admin-declared free "
            "provider+model pairs with server credentials. Free pairs are "
            "managed on the Users page (Free AI models) or via "
            "rootcoz admin models free-list."
        ),
    )

    ambient_auth_providers: str = Field(
        default="google-vertex-claude",
        description=(
            "Comma-separated provider IDs that authenticate via ambient "
            "credentials (ADC, OAuth, CLI login) and never consume per-session "
            "user API keys. Excluded from the user credential flow regardless "
            "of sidecar capability reporting; their models remain available "
            "with server credentials."
        ),
    )

    active_server_providers: str = Field(
        default="",
        description=(
            "Providers whose models run on the server's own credentials. "
            "Empty means every provider is active. Uncheck a provider to stop "
            "offering its models on server credentials — users who add their "
            "own API key can still use those models. Providers that "
            "authenticate through the deployment (ambient auth) have no "
            "user-key fallback, so unchecking one hides it from users "
            "entirely."
        ),
    )

    # Auto-review: automatically mark failures as reviewed when they match
    # a previous human-reviewed failure with the same error signature
    enable_auto_review: bool = Field(
        default=True,
        description=(
            "When enabled, failures with the same job_name, test_name, and "
            "error_signature as a previous human-reviewed failure are "
            "automatically marked as reviewed."
        ),
    )

    auto_push_exporters: str = Field(
        default="",
        description=(
            "Comma-separated list of exporter plugin names to auto-push to when all "
            "failures are reviewed. Example: 'reportportal'. Empty string disables "
            "auto-push. Only takes effect when enable_auto_review is also enabled."
        ),
    )

    # Metadata rules file path (optional, server-only)
    metadata_rules_file: str = Field(
        default="",
        description="Path to a YAML/JSON file defining name-based metadata rules for auto-assignment",
    )

    # Admin-defined tag facets (#658): JSON list grouping job tags into named
    # filter dropdowns on Dashboard and Reports. Tag-existence checks run on
    # PUT/import saves — never at startup so an env default boots cleanly on
    # an empty database.
    tag_facets: str = Field(
        default="[]",
        description=(
            "JSON array of admin-defined tag facets grouping existing job tags "
            "into named filter dropdowns (e.g. Platform, Storage class)"
        ),
    )

    @field_validator("tag_facets", mode="before")
    @classmethod
    def _normalize_tag_facets(cls, value: Any) -> str:
        if value is None:
            return "[]"
        if isinstance(value, list):
            return json.dumps(value, separators=(",", ":"))
        text = str(value).strip()
        return text if text else "[]"

    # Log level for rootcoz loggers (restart-required: applied at startup).
    # Empty = LOG_LEVEL env / library default.
    log_level: str = Field(
        default="",
        description=(
            "Logging level for rootcoz loggers (DEBUG, INFO, WARNING, ERROR, "
            "CRITICAL). Applied at server startup — restart required."
        ),
    )

    # Application log file bound and free-space floor (#481). ``0`` means
    # "derive it from the filesystem holding the data directory" in all three:
    # one documented sentinel that keeps the field an int. Applied at runtime.
    log_max_bytes: int = Field(
        default=0,
        ge=0,
        description=(
            "Bytes per application log file before rotation. 0 derives it from "
            "the filesystem holding the data directory (1% of its capacity, "
            "never above 104857600)."
        ),
    )
    log_backup_count: int = Field(
        default=0,
        ge=0,
        description=(
            "Rotated log files kept on disk. 0 derives a count (4-20) from the "
            "data filesystem's size."
        ),
    )
    log_min_free_bytes: int = Field(
        default=0,
        ge=0,
        description=(
            "Free bytes below which the application log file stops accepting "
            "records, on the filesystem holding the data directory. 0 derives "
            "it (5% of capacity, 33554432-536870912). Console logging is "
            "unaffected."
        ),
    )

    # --- Sidecar settings (#347) ---
    # The sidecar starts once at container boot; these DB overrides reach it
    # through the /data/pi-sidecar/env bridge the entrypoint sources. Empty
    # string = no override: the deployment environment (compose/Helm) governs.
    # Restart required — the running processes keep their boot values.
    sidecar_host: str = Field(
        default="",
        description=(
            "Bind host for the pi-sidecar server (SIDECAR_HOST). Non-loopback "
            "values are warned about on save — same trust class as "
            "trust_proxy_headers. Restart required."
        ),
    )
    sidecar_port: str = Field(
        default="",
        description="Port for the pi-sidecar server (SIDECAR_PORT). Restart required.",
    )
    sidecar_url: str = Field(
        default="",
        description="Base URL rootcoz uses to reach the sidecar (SIDECAR_URL). Restart required.",
    )
    pi_sidecar_log_level: str = Field(
        default="",
        description="Log level for the pi-sidecar server (PI_SIDECAR_LOG_LEVEL). Restart required.",
    )
    node_binary: str = Field(
        default="",
        description=(
            "Node binary used to launch the pi-sidecar process (NODE_BINARY). "
            "Restart required. Controls the sidecar process only — nested "
            "processes spawned inside pi-config follow the sidecar's own "
            "binary (upstream behavior) and cannot be retargeted separately."
        ),
    )
    pi_sidecar_transcripts_dir: str = Field(
        default="",
        description=(
            "Directory for pi-sidecar session transcripts "
            "(PI_SIDECAR_TRANSCRIPTS_DIR). Restart required."
        ),
    )
    pi_sidecar_transcripts_max_age_days: int = Field(
        default=0,
        ge=0,
        le=SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS,
        description=(
            "Delete recorded pi-sidecar session transcripts older than this "
            "many days. 0 disables age-based pruning. Active sessions are "
            "never deleted. A deployment env value that is not a whole number "
            "in range is ignored with a warning and reads as 0. Restart required."
        ),
    )
    pi_sidecar_transcripts_max_size_mb: int = Field(
        default=0,
        ge=0,
        le=SIDECAR_TRANSCRIPTS_MAX_SIZE_MB,
        description=(
            "Maximum total size in MB for the pi-sidecar transcripts "
            "directory; oldest files are deleted first when exceeded. "
            "0 disables size-based pruning. Active sessions are never "
            "deleted. A deployment env value that is not a whole number "
            "in range is ignored with a warning and reads as 0. Restart required."
        ),
    )

    @field_validator(
        "pi_sidecar_transcripts_max_age_days",
        "pi_sidecar_transcripts_max_size_mb",
        mode="before",
    )
    @classmethod
    def _unusable_retention_budget_disables(
        cls, v: object, info: ValidationInfo
    ) -> object:
        """A blank, fractional or out-of-range value means 0 (disabled).

        Both budgets were env-only before #570 and the sidecar reads them with
        ``Number()``, so a deployment may already hold ``0.5``: a pre-existing
        env value must never keep ``Settings()`` (and the app) from booting.
        Anything that is not a whole number within the field's own bounds
        disables that budget with one warning. The admin-typed write paths stay
        strict — they check the same bounds first and answer 400, so a form
        value never reaches this validator.
        """
        if v == "":
            return 0
        try:
            number = None if isinstance(v, bool) else int(str(v).strip())
        except ValueError:
            number = None
        field = cls.model_fields[info.field_name]
        low = next(
            (m.ge for m in field.metadata if getattr(m, "ge", None) is not None), 0
        )
        high = next(
            (m.le for m in field.metadata if getattr(m, "le", None) is not None), None
        )
        if number is None or number < low or (high is not None and number > high):
            logger.warning(
                "Ignoring unusable %s value %r; using 0 (disabled)",
                info.field_name,
                v,
            )
            return 0
        return number

    # --- Notifications (#347) ---
    smtp_host: str = Field(
        default="", description="Hostname of the SMTP server that delivers alert email."
    )
    smtp_port: int = Field(
        default=587,
        gt=0,
        description=(
            "SMTP port. 587 also negotiates STARTTLS; every other port gets plain SMTP."
        ),
    )
    smtp_user: str = Field(
        default="", description="SMTP account username, usually the full email address."
    )
    smtp_password: SecretStr | None = Field(
        default=None,
        description=(
            "Password or app-specific token for the SMTP account above. "
            "Stored encrypted."
        ),
        repr=False,
    )
    smtp_from: str = Field(
        default="", description="From address for email alerts. Defaults to smtp_user."
    )

    @field_validator("smtp_port", mode="before")
    @classmethod
    def _coerce_smtp_port(cls, v: object) -> int:
        """Tolerate a malformed SMTP_PORT env instead of failing Settings().

        Mirrors ``_coerce_session_ttl``: a typo in the deployment env must
        not brick app-wide settings; fall back to 587 with a warning and
        let the (strict) field constraint reject bad admin-typed values.
        """
        if isinstance(v, bool):
            port: int | None = None
        elif isinstance(v, int):
            port = v
        elif isinstance(v, str):
            try:
                port = int(v)
            except ValueError:
                port = None
        else:
            port = None
        if port is None or port <= 0:
            logger.warning("Ignoring invalid SMTP_PORT value %r; using default 587", v)
            return 587
        return port

    slack_webhook_url: SecretStr | None = Field(
        default=None,
        description=(
            "Incoming-webhook URL alerts are posted to. Empty disables Slack alerts."
        ),
        repr=False,
    )
    alert_email_to: str = Field(
        default="", description="Recipient of alert email. Empty disables email alerts."
    )

    # --- Built-in health monitor (#464) ---
    # Opt-in, like the chart's alerts.enabled: a loop that emails/Slacks must be
    # asked for. Applied at runtime by the monitor's own settings poll.
    enable_health_monitor: bool = Field(
        default=False,
        description=(
            "Watch three health conditions in process and alert on their "
            "transitions. Applied without a restart."
        ),
    )
    health_monitor_interval_seconds: int = Field(
        default=60,
        ge=5,
        le=3600,
        description=(
            "How often the health monitor samples. Each tick runs the same probes "
            "/api/health runs."
        ),
    )
    health_alert_unhealthy_seconds: int = Field(
        default=300,
        ge=1,
        le=604800,
        description="How long the server must be unhealthy before Health down fires.",
    )
    health_alert_error_rate_percent: int = Field(
        default=10,
        ge=1,
        le=100,
        description=(
            "Share of 5xx responses in the rolling window that raises the "
            "error-rate alert."
        ),
    )
    health_alert_error_rate_seconds: int = Field(
        default=600,
        ge=1,
        le=604800,
        description="How long the 5xx share must stay above the threshold before Error rate fires.",
    )
    health_alert_stuck_analysis_seconds: int = Field(
        default=7200,
        ge=1,
        le=604800,
        description=(
            "How long a running analysis may run before Analysis stuck fires. "
            "The age is the duration: no hold is added on top of it."
        ),
    )

    # --- Auth (#347) ---
    # Upper bound keeps datetime arithmetic in create_session/renew_session
    # well inside datetime.max even for the longest-lived deployment
    # (10 years); without it an out-of-range value could brick every login.
    session_ttl_hours: int = Field(
        default=720,
        ge=1,
        le=87600,
        description="Login session lifetime in hours (SESSION_TTL_HOURS).",
    )

    @field_validator("session_ttl_hours", mode="before")
    @classmethod
    def _coerce_session_ttl(cls, v: object) -> int:
        """Tolerate bad values like the env parser always did (boot default).

        Env/DB values are clamped into the 1–87600 range so ``Settings()``
        never fails app-wide; the PUT path enforces the same bound with a
        400 via the field constraints.
        """
        if isinstance(v, bool):
            return 720
        if isinstance(v, int):
            return min(max(v, 1), 87600)
        if isinstance(v, str):
            try:
                return min(max(int(v), 1), 87600)
            except ValueError:
                return 720
        return 720

    # Explicit lockout switch (#379 E2E-I09) — the admin asked for a toggle
    # plus a number, not a magic threshold of 0. Lockout is active only when
    # this is true AND the threshold below is > 0.
    login_lockout_enabled: bool = Field(
        default=True,
        description=(
            "Lock an account after too many consecutive failed logins. "
            "Off means no counting and no lock, whatever the threshold."
        ),
    )

    # Consecutive failed logins before the account is locked (#379 §I.1).
    # There is no automatic expiry: "it unlocked itself after 15 minutes" is
    # exactly what an attacker waits for, so a lock needs an admin unlock.
    # A lock blocks new logins only — see rootcoz.auth.approval.account_block_reason.
    login_lockout_threshold: int = Field(
        default=5,
        ge=0,
        description=(
            "Lock an account after this many consecutive failed logins. "
            "0 also disables lockout. A locked account can only be "
            "unlocked by an admin — there is no automatic expiry. A lock "
            "blocks new logins; existing sessions and API keys keep working."
        ),
    )

    # How long the audit trail is kept. 0 = keep every event forever.
    audit_retention_days: int = Field(
        default=90,
        ge=0,
        le=36500,
        description=(
            "How many days of audit events to keep on this server. "
            "0 keeps them forever. Older events are deleted at most once "
            "a day."
        ),
    )

    # Size ceiling for the audit trail. 0 = no row cap.
    audit_max_rows: int = Field(
        default=0,
        ge=0,
        description=(
            "Maximum number of audit events to keep on this server. "
            "0 keeps every row. When set, the oldest rows beyond the cap "
            "are deleted at most once a day, together with retention "
            "pruning."
        ),
    )

    # Retention for stored analysis results (#455). Both 0 = keep every job, so
    # an upgrade changes no behaviour; the unit of retention is the whole job.
    results_retention_days: int = Field(
        default=0,
        ge=0,
        le=RESULTS_RETENTION_DAYS_MAX,
        description=(
            "Delete analysed jobs older than this many days — the result payload, "
            "its test entries, its discussion and its failure history. 0 keeps them "
            "forever. A job still being analysed is never deleted. Runs at most once "
            "a day; a pass that failed retries on the next hourly check."
        ),
    )
    results_max_rows: int = Field(
        default=0,
        ge=0,
        le=SQLITE_INT_MAX,  # must fit a bound SQLite INTEGER
        description=(
            "Keep at most this many analysed jobs, deleting the oldest first. 0 keeps "
            "every job. The two limits are alternatives, not a floor: a job older than "
            "results_retention_days is deleted even when it is inside this cap. A job "
            "still being analysed is never deleted. Runs at most once a day, with "
            "retention; a pass that failed retries on the next hourly check."
        ),
    )

    # Volume guard for failed/blocked logins (#379). A brute-force run would
    # otherwise fill the audit trail with one row per attempt.
    audit_auth_failure_max_per_minute: int = Field(
        default=20,
        ge=0,
        description=(
            "How many rows from the unauthenticated, per-request audit "
            "actions (failed or blocked logins, SSO refusals, an anonymous "
            "device-flow start, a refused proxy provisioning) may be recorded "
            "per minute — "
            "per username N, N×10 server-wide, plus at most "
            "N rescued rows per window for attempts against existing accounts. "
            "Cycling names does not reset the budget, no flood of junk "
            "usernames can starve the target's rows, and the total per window "
            "never exceeds N×11 rows however many accounts exist. Attempts "
            "beyond the limit are still logged and counted in health, but not "
            "stored as rows. 0 disables the limit."
        ),
    )

    # Admin approval for new user registrations
    require_approval: bool = Field(
        default=True,
        description=(
            "When True, new user registrations require admin approval. "
            "Users are created with 'pending' status and cannot access "
            "protected endpoints until approved."
        ),
    )
    admin_wait_approve_msg: str = Field(
        default="",
        description=(
            "Custom message appended to admin approval notices. "
            "Used to tell users how to get approved (e.g., 'Contact @admin in Slack')."
        ),
    )

    @model_validator(mode="after")
    def _normalize_optional_strings(self) -> Settings:
        """Strip whitespace from string and secret fields; a blank one is not set.

        A ``str | None`` field becomes ``None`` and an empty-default ``str``
        field becomes ``""`` — the shape each field already uses for "not
        configured". Non-empty-default ``str`` fields (``feedback_repo_url``)
        restore their default rather than becoming ``""``.
        """
        for field_name in (
            "tests_repo_url",
            "jira_email",
            "jira_project_key",
            "atlassian_oauth_cloud_id",
            "atlassian_oauth_client_id",
            "jira_site_url",
            "public_base_url",
            "reportportal_url",
            "reportportal_project",
            "greenwave_url",
            "greenwave_policy_url",
            "greenwave_oidc_token_url",
            "greenwave_oidc_client_id",
            "greenwave_keytab_path",
            "greenwave_keytab_principal",
            "greenwave_krb5_realm",
            "greenwave_client_cert",
            "greenwave_client_key",
            "greenwave_ca_bundle",
            "greenwave_basic_user",
            "greenwave_sso_audience",
        ):
            value = getattr(self, field_name)
            if isinstance(value, str):
                stripped = value.strip()
                object.__setattr__(self, field_name, stripped or None)
        # Validate Greenwave push-target URL STRUCTURE before anything can
        # use it — a malformed or credential-bearing URL is a startup error.
        # The SCHEME rule (credentials never over plain HTTP) lives in the
        # settings write path and in build_greenwave_auth instead: the URL
        # may come from the environment while the mode is DB-only, and
        # raising on that mismatch here would make the merged config
        # unvalidatable — get_settings() then falls back to env-only and
        # every database override is lost (credentials, roles, allow lists).
        validate_greenwave_url_structure(self.greenwave_url, "GREENWAVE_URL")
        validate_greenwave_url_structure(
            self.greenwave_policy_url, "GREENWAVE_POLICY_URL"
        )
        # The OIDC token endpoint receives the client secret on every push
        # and its response supplies the bearer token, so its HTTPS-only
        # scheme rule is likewise enforced at the write path and at the auth
        # build — never here, for the same DB-override-survival reason.
        validate_greenwave_url_structure(
            self.greenwave_oidc_token_url, "GREENWAVE_OIDC_TOKEN_URL"
        )
        # Strip whitespace from string fields with empty-string defaults
        for field_name in (
            "jenkins_url",
            "jenkins_user",
            "jenkins_password",
            "admin_wait_approve_msg",
            "ai_provider",
            "ai_model",
            "prow_url",
            "gcs_bucket",
            "jira_cloud_url",
            "jira_server_url",
            # Greenwave text fields that are optional: whitespace-only means
            # "not configured", the same rule SSO providers get from
            # settings_registry.validate_and_strip_sso_fields below.
            "greenwave_tag_pattern",
            "greenwave_default_subject_identifier",
            "greenwave_default_testcase",
            "greenwave_default_product_version",
            "greenwave_default_waiver_comment",
            "greenwave_krb5_service",
        ):
            value = getattr(self, field_name)
            if isinstance(value, str):
                object.__setattr__(self, field_name, value.strip())
        object.__setattr__(
            self,
            "feedback_repo_url",
            normalize_feedback_repo_url(self.feedback_repo_url),
        )
        # Normalize ai_provider (lowercase + legacy *-cli → canonical)
        if self.ai_provider:
            object.__setattr__(
                self, "ai_provider", normalize_provider(self.ai_provider)
            )
        # Strip whitespace from secret fields; blank becomes None
        for field_name in (
            "github_token",
            "tests_repo_token",
            "jira_api_token",
            "jira_pat",
            "jira_oauth_client_secret",
            "jira_atst_token",
            "reportportal_api_token",
            "datadog_api_key",
            "datadog_app_key",
            "greenwave_api_token",
            "greenwave_oidc_client_secret",
            "greenwave_basic_password",
        ):
            secret = getattr(self, field_name)
            if secret is not None:
                stripped = secret.get_secret_value().strip()
                object.__setattr__(
                    self,
                    field_name,
                    SecretStr(stripped) if stripped else None,
                )
        # Single-source SSO provider field stripping & URL validation:
        # derived from auth.sso.PROVIDER_CLASSES via settings_registry so
        # adding a provider requires no edits to hardcoded tuples here.
        from rootcoz.settings_registry import validate_and_strip_sso_fields

        validate_and_strip_sso_fields(self)
        # Auto-push depends on auto-review: failures are only pushed once
        # auto-review has marked them reviewed.  A deployment configuring
        # AUTO_PUSH_EXPORTERS with auto-review disabled is inert — warn,
        # never fail construction: raising here would hard-fail env-var
        # startups and, via get_settings()'s fallback, silently drop every
        # DB override.  The write path (_validate_settings_updates in
        # main.py) rejects the combination where it is actionable.
        if self.auto_push_exporters.strip() and self.enable_auto_review is False:
            logger.warning(
                "AUTO_PUSH_EXPORTERS is configured but ENABLE_AUTO_REVIEW is "
                "disabled — auto-push will not run; enable ENABLE_AUTO_REVIEW "
                "or clear AUTO_PUSH_EXPORTERS"
            )
        return self

    @model_validator(mode="after")
    def _validate_device_poll_interval(self) -> Settings:
        """Refuse a poll interval that outlives the code it polls for.

        The two settings are meaningful only against each other: a CLI that waits
        the configured interval between polls would never poll a device code
        before it expires, so the login could not complete.

        Raises:
            ValueError: When the interval is not strictly shorter than the TTL.
        """
        if self.sso_device_poll_interval_seconds >= self.sso_device_code_ttl_seconds:
            msg = (
                "sso_device_poll_interval_seconds"
                f" ({self.sso_device_poll_interval_seconds}s) must be shorter than"
                " sso_device_code_ttl_seconds"
                f" ({self.sso_device_code_ttl_seconds}s): the CLI could never poll"
                " the device code before it expires"
            )
            raise ValueError(msg)
        return self

    @property
    def sso_allowed_domains_set(self) -> frozenset[str]:
        """The SSO domain allow-list, normalised; empty means "no restriction"."""
        return normalize_domain_list(self.sso_allowed_domains)

    @property
    def allowed_users_set(self) -> frozenset[str]:
        """Parse ALLOWED_USERS into a frozen set of lowercase usernames.

        Returns an empty frozenset when unset (open access).
        """
        return frozenset(csv_entries(self.allowed_users))

    @property
    def jira_enabled(self) -> bool:
        """Check if Jira integration is enabled and configured with valid credentials."""
        reason = jira_unavailable_reason(self)
        if reason and self.enable_jira is True:
            logger.warning("enable_jira is True but Jira cannot be used: %s", reason)
        return not reason

    @property
    def github_issues_enabled(self) -> bool:
        """Check if GitHub issue creation is enabled and configured."""
        if self.enable_github_issues is False:
            return False
        tests_repo_url = str(self.tests_repo_url) if self.tests_repo_url else ""
        github_token = self.github_token.get_secret_value() if self.github_token else ""
        if self.enable_github_issues is True:
            if not tests_repo_url:
                logger.warning(
                    "enable_github_issues is True but TESTS_REPO_URL is not configured"
                )
            if not github_token:
                logger.warning(
                    "enable_github_issues is True but GITHUB_TOKEN is not configured"
                )
        return bool(tests_repo_url and github_token)

    @property
    def feedback_enabled(self) -> bool:
        """Check if feedback submission is enabled.

        Requires ENABLE_GITHUB_ISSUES to not be explicitly False.
        Unlike github_issues_enabled, does not require TESTS_REPO_URL
        or a server-level GITHUB_TOKEN since feedback uses user-scoped
        tokens and issues go to feedback_repo_url (defaulting to the
        upstream project repository).
        """
        return self.enable_github_issues is not False

    @property
    def web_push_enabled(self) -> bool:
        """Check if Web Push is enabled (configured keys or auto-generated keys)."""
        if hasattr(self, "_vapid_config_cache"):
            return bool(self._vapid_config_cache)

        if bool(self.vapid_public_key.strip()) != bool(self.vapid_private_key.strip()):
            logger.info(
                "Partial VAPID configuration: the public key is derived from the private key."
            )

        result = bool(get_vapid_config())
        object.__setattr__(self, "_vapid_config_cache", result)
        return result

    @property
    def metadata_rules(self) -> list[dict[str, Any]]:
        """Load and cache metadata rules from the configured file.

        Rules are cached for the process lifetime.  Changes to the rules
        file require a server restart to take effect.

        Returns an empty list when no file is configured or on load errors.
        """
        if hasattr(self, "_metadata_rules_cache"):
            return self._metadata_rules_cache

        path = self.metadata_rules_file.strip()
        if not path:
            object.__setattr__(self, "_metadata_rules_cache", [])
            return []

        try:
            rules = load_metadata_rules(path)
        except Exception:  # never crash the app on bad rule config
            logger.warning("Failed to load metadata rules from %s", path, exc_info=True)
            rules = []

        object.__setattr__(self, "_metadata_rules_cache", rules)
        return rules

    @property
    def parsed_tag_facets(self) -> list[TagFacet]:
        """Parse configured ``tag_facets`` safely (startup-safe, never raises)."""
        return parse_tag_facets(self.tag_facets, strict=False)

    @property
    def reportportal_enabled(self) -> bool:
        """Check if Report Portal integration is enabled and configured."""
        if self.enable_reportportal is False:
            return False
        if not self.reportportal_url:
            if self.enable_reportportal is True:
                logger.warning(
                    "enable_reportportal is True but REPORTPORTAL_URL is not configured"
                )
            return False
        if (
            not self.reportportal_api_token
            or not self.reportportal_api_token.get_secret_value()
        ):
            if self.enable_reportportal is True:
                logger.warning(
                    "enable_reportportal is True but REPORTPORTAL_API_TOKEN is not configured"
                )
            return False
        if not self.reportportal_project:
            if self.enable_reportportal is True:
                logger.warning(
                    "enable_reportportal is True but REPORTPORTAL_PROJECT is not configured"
                )
            return False
        return True

    @property
    def datadog_enabled(self) -> bool:
        """Check if the Datadog Events exporter is enabled and configured."""
        if self.enable_datadog is False:
            return False
        if not self.datadog_api_key or not self.datadog_api_key.get_secret_value():
            if self.enable_datadog is True:
                logger.warning(
                    "enable_datadog is True but DATADOG_API_KEY is not configured"
                )
            return False
        if not self.datadog_app_key or not self.datadog_app_key.get_secret_value():
            if self.enable_datadog is True:
                logger.warning(
                    "enable_datadog is True but DATADOG_APP_KEY is not configured"
                )
            return False
        if not self.datadog_site:
            if self.enable_datadog is True:
                logger.warning(
                    "enable_datadog is True but DATADOG_SITE is not configured"
                )
            return False
        return True

    @property
    def rp(self) -> ReportPortalConfig:
        """Typed access to all Report Portal settings."""
        return ReportPortalConfig(
            url=self.reportportal_url,
            api_token=self.reportportal_api_token,
            project=self.reportportal_project,
            verify_ssl=self.reportportal_verify_ssl,
            enabled=self.reportportal_enabled,
            push_classifications=self.rp_push_classifications,
            push_rootcoz_url=self.rp_push_rootcoz_url,
            push_tracker_links=self.rp_push_tracker_links,
        )

    @property
    def greenwave_enabled(self) -> bool:
        """Whether the Greenwave exporter is enabled and fully configured.

        Mirrors ``jira_enabled``: an unset ``greenwave_auth_mode`` disables
        the exporter outright (no credential inference), and the selected
        mode's required fields must all be configured.

        A target that would carry a credential over plain HTTP also counts as
        not enabled: construction must stay mergeable (see
        :func:`validate_greenwave_url_structure`), so the scheme rule is
        enforced at the push boundary — but advertising the exporter as
        available while every push is guaranteed to refuse would be a lie to
        the UI, so the same predicate is consulted here.
        """
        if self.enable_greenwave is False:
            return False
        mode = normalize_greenwave_auth_mode(self.greenwave_auth_mode)
        if not mode:
            # No method selected: the exporter is disabled — no inference.
            if self.enable_greenwave is True:
                logger.warning(
                    "enable_greenwave is True but no Greenwave auth method is "
                    "selected (choose one in Server Settings)"
                )
            return False
        missing = greenwave_method_missing_fields(self)
        if missing:
            if self.enable_greenwave is True:
                logger.warning(
                    "enable_greenwave is True but Greenwave auth method '%s' "
                    "is missing: %s",
                    mode,
                    ", ".join(missing),
                )
            return False
        scheme_error = greenwave_scheme_error(self, mode)
        if scheme_error:
            if self.enable_greenwave is True:
                logger.warning("enable_greenwave is True but %s", scheme_error)
            return False
        token_error = greenwave_token_shape_error(self, mode)
        if token_error:
            if self.enable_greenwave is True:
                logger.warning("enable_greenwave is True but %s", token_error)
            return False
        krb5_error = greenwave_krb5_component_error(self, mode)
        if krb5_error:
            if self.enable_greenwave is True:
                logger.warning("enable_greenwave is True but %s", krb5_error)
            return False
        return True


# Atlassian account IDs look like "712020:f0a60b32-\u2026" (digits:uuid) —
# a frequent mistaken value for the cloud ID, which is a plain UUID.
_ATLASSIAN_ACCOUNT_ID_RE = re.compile(r"^\d+:[0-9a-fA-F-]+$")


def atlassian_cloud_id_error(value: str | None) -> str | None:
    """Error message when a cloud ID value has the account-ID shape.

    Shared by every entry point that accepts ``atlassian_oauth_cloud_id``
    (Server Settings writes and per-request analysis payloads) so an
    Atlassian account ID (org:uuid) is rejected up front instead of
    failing later with a confusing HTTP 404 from the api.atlassian.com
    gateway. Returns None for acceptable values (plain UUID or empty).
    """
    if value and _ATLASSIAN_ACCOUNT_ID_RE.match(value.strip()):
        return (
            "atlassian_oauth_cloud_id looks like an Atlassian account ID "
            "(org:uuid) \u2014 the cloud ID is a plain UUID; get it from "
            "https://<your-site>.atlassian.net/_edge/tenant_info"
        )
    return None


def jira_site_url_error(value: str | None) -> str | None:
    """Error message when ``jira_site_url`` cannot serve as a browse base.

    Browse links are ``{jira_site_url}/browse/KEY``, so the value must be
    the Jira site URL. The scoped ``api.atlassian.com`` gateway is a
    frequent mistake — links built from it resolve to no ticket (#496).
    Returns None for a usable site URL (or empty), and an error — never an
    exception — for a value that cannot be parsed.
    """
    site = (value or "").strip()
    if not site:
        return None
    invalid = (
        "jira_site_url must be an absolute http(s) site URL "
        "(e.g. https://<site>.atlassian.net) — Jira browse links are built "
        "from it"
    )
    parts = _parse_valid_url(site, allowed_schemes=("http", "https"))
    if parts is None:
        return invalid
    # A trailing dot is the same DNS name, so the gateway is the gateway
    # either way.
    hostname = (parts.hostname or "").lower().rstrip(".")
    if hostname == "api.atlassian.com":
        return (
            "jira_site_url is the Atlassian API gateway, not a site URL — "
            "browse links built from it resolve to no ticket; use the site "
            "URL (e.g. https://<site>.atlassian.net), not "
            "https://api.atlassian.com/ex/jira/<cloudId>"
        )
    return None


def issuer_problem(
    url: str, *, noun: str = "issuer", allow_path: bool = True
) -> str | None:
    """Why a configured OIDC issuer or cluster API URL is unusable.

    Discovery is built by appending ``/.well-known/openid-configuration`` to an
    issuer, and the HTTP client parses it on every login — so a query string
    silently produces the wrong discovery URL and a non-numeric port raises inside
    the client. Neither is caught by a scheme/host check, which is why the shape is
    validated where an admin types it rather than at the first sign-in. A cluster
    API URL (OpenShift's second origin) is held to the same shape because the
    caller's token crosses it, even though nothing is discovered on it.

    Args:
        url: The value as configured.
        noun: What the setting is called, so a refusal names the field the admin
            actually typed into.
        allow_path: Whether the value may carry a path. A Keycloak realm issuer
            needs one (``/auth/realms/<realm>``); an origin the provider appends
            its own paths to must not have one.

    Returns:
        A human-readable reason to refuse it, or ``None``.
    """
    candidate = (url or "").strip()
    if not candidate:
        return f"a {noun} is required"
    if not issuer_is_secure(candidate):
        return f"the {noun} must be https (http is accepted only for a loopback host)"
    try:
        parsed = urlparse(candidate)
        # Accessing .port raises for a non-numeric port, so this is the check.
        _ = parsed.port
    except ValueError:
        return f"the {noun} has an invalid port"
    if parsed.query:
        return f"the {noun} must not carry a query string"
    if parsed.fragment:
        return f"the {noun} must not carry a fragment"
    if parsed.params:
        return f"the {noun} must not carry parameters"
    if "/.well-known/" in parsed.path:
        # A realm issuer legitimately carries a path (Keycloak:
        # ``/auth/realms/<realm>``); what is never right is pasting the discovery
        # URL itself, because discovery is appended to whatever is configured.
        return (
            f"the {noun} must be the value the provider puts in `iss`, not its"
            " /.well-known/openid-configuration URL"
        )
    if parsed.path.rstrip("/").endswith("/.well-known"):
        return f"the {noun} must not be the well-known discovery prefix"
    if not allow_path and parsed.path not in ("", "/"):
        # The OpenShift provider builds ``<origin>/oauth/authorize``, ``/oauth/token``
        # and ``<api url>/apis/...`` itself, so a path here is concatenated in front
        # of them and the sign-in silently targets a URL that does not exist.
        return (
            f"the {noun} must be a bare origin without a path, because the"
            " provider appends its own /oauth/... and /api/... paths to it"
        )
    return None


def issuer_is_secure(url: str) -> bool:
    """Whether an issuer URL protects the tokens that travel over it.

    Discovery, JWKS and the token exchange all cross this URL, so plaintext is
    refused — except for a loopback development server, where there is no network
    to intercept. The rule lives in :func:`rootcoz.url_utils.is_safe_navigation_url`
    because the IdP logout URL needs the same answer.

    Args:
        url: The configured issuer.

    Returns:
        True for https, and for http on a loopback host.
    """
    return is_safe_navigation_url(url, allow_loopback_http=True)


def csv_entries(value: str | None, *, lower: bool = True) -> list[str]:
    """Split a comma-separated setting into entries.

    One splitter for the settings layer, so every list-valued field strips,
    drops blanks and (by default) lower-cases the same way; the *policy* on top
    (wildcard rejection, ``@`` stripping, membership) stays with each setting.

    Args:
        value: The raw setting.
        lower: Lower-case the entries.

    Returns:
        The entries in the order written.
    """
    if not value:
        return []
    entries = [raw.strip() for raw in value.split(",")]
    entries = [entry for entry in entries if entry]
    return [entry.lower() for entry in entries] if lower else entries


#: One DNS label: 1-63 characters of a-z, 0-9 and '-', not starting or ending
#: with '-'. Applied to an already lower-cased entry, so no re.IGNORECASE.
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")

#: Longest DNS name: 253 characters (255 octets less the length bytes and the
#: root dot). A longer name can never be a real email domain, so the entry would
#: match nothing and, while it is the only one, refuse every SSO sign-in — the
#: same fail-closed lockout reason as the 63-character label limit.
_MAX_DOMAIN_LENGTH = 253


def canonical_domain(name: str) -> str | None:
    """The one form both sides of the allow-list compare in: IDNA ASCII.

    An IdP may return ``alice@münchen.de`` while the admin wrote either
    ``münchen.de`` or its punycode spelling, so the configured entry and the
    claim's domain are both converted here before they are compared. A trailing
    dot (the DNS root) is dropped first: ``redhat.com.`` is the same domain.

    Args:
        name: A domain, as an admin wrote it or as an IdP reported it.

    Returns:
        The lower-cased ASCII (punycode where needed) form, or ``None`` when the
        name cannot be encoded — an unencodable claim then matches no entry, so
        the login fails closed instead of raising inside the callback.
    """
    try:
        return name.strip().rstrip(".").lower().encode("idna").decode("ascii")
    except UnicodeError:
        return None


def domain_entry_is_valid(candidate: str) -> bool:
    """Whether a normalised allow-list entry can ever equal an email domain.

    A DNS label is one dot-separated piece of a host name: 1-63 characters drawn
    from ``a-z``, ``0-9`` and ``-``, and it may not begin or end with ``-``. A
    name needs at least two labels, so a single label such as ``com`` is refused:
    it admits nothing an operator means (a mail domain always has a registrable
    part) and is almost always a truncated paste. The whole name is bounded too
    (253 characters): five correctly sized labels add up to a name no email
    domain can satisfy, and an entry that admits nobody locks the deployment out.

    The check also swallows the wildcard, scheme, path, space and leading-dot
    cases: none of them is a legal label, so ``*``, ``https://redhat.com``,
    ``redhat.com/x`` and ``.redhat.com`` all fail here.

    Args:
        candidate: One entry, already lower-cased, stripped of ``@`` and in its
            IDNA ASCII form.

    Returns:
        True when the entry is a plausible email domain.
    """
    labels = candidate.split(".")
    # A one-label name (or none at all) can never match `local@domain`.
    if len(labels) < 2:
        return False
    if len(candidate) > _MAX_DOMAIN_LENGTH:
        return False
    return all(
        len(label) <= 63 and _DNS_LABEL.fullmatch(label) is not None for label in labels
    )


def normalize_domain_list(value: str | None) -> frozenset[str]:
    """Parse a comma-separated domain allow-list.

    Entries are trimmed, lower-cased, and a leading ``@`` is dropped, so
    ``@RedHat.com`` and ``redhat.com`` mean the same thing; a trailing dot (the
    DNS root) is stripped. Every entry must then be a real domain name (see
    :func:`domain_entry_is_valid`), and a list whose entries are all blank is
    refused because it would otherwise disable the policy.

    This setting is admission control, so an entry that no email address can
    match is a lockout, not a typo the operator will notice: while it is the only
    entry, every SSO sign-in is refused with ``domain_not_allowed``. Hence an
    entry such as ``alice@redhat.com`` (an address pasted whole) or
    ``redhat..com`` is rejected where it is saved.

    Every entry is stored in its IDNA ASCII form (see :func:`canonical_domain`),
    the same form the claim is compared in, so a ``münchen.de`` entry is kept as
    ``xn--mnchen-3ya.de`` and admits either spelling of the address.

    Args:
        value: The raw setting.

    Returns:
        The domains. Empty means "no restriction".

    Raises:
        ValueError: When an entry is not a real domain name (wildcard, scheme,
            path, a pasted address, a single label, a name that cannot be written
            as IDNA, a label or name that is too long), or when the value
            contains no usable domain at all.
    """
    if not value or not value.strip():
        # Unset (or whitespace alone) means "no restriction"; a list of bare
        # separators such as "," is refused below.
        return frozenset()
    entries = csv_entries(value)
    domains: set[str] = set()
    for entry in entries:
        candidate = entry.lstrip("@")
        if not candidate:
            continue
        # Validate the canonical form: it is the one a claim is compared against.
        canonical = canonical_domain(candidate)
        if canonical is None:
            msg = f"Invalid SSO domain entry: '{entry}': not a valid IDNA domain"
            raise ValueError(msg)
        if not domain_entry_is_valid(canonical):
            msg = f"Invalid SSO domain entry: '{entry}'"
            raise ValueError(msg)
        domains.add(canonical)
    if not domains:
        # A value was written but every entry was blank: treating that as "no
        # restriction" would silently disable the policy.
        msg = "Invalid SSO domain entry: no domain in the list"
        raise ValueError(msg)
    return frozenset(domains)


def normalize_jira_auth_mode(value: str | None) -> str:
    """Canonical ``jira_auth_mode`` value; ``""`` when unset or invalid.

    Lenient on purpose: ``Settings.model_copy`` (per-request overrides)
    bypasses field validators, so resolve paths normalize instead of
    crashing. Invalid values log a warning and disable Jira (empty mode).
    """
    mode = (value or "").strip().lower()
    if mode and mode not in JIRA_AUTH_MODES:
        logger.warning(
            "Ignoring invalid jira_auth_mode %r (expected one of: %s)",
            value,
            ", ".join(JIRA_AUTH_MODES),
        )
        return ""
    return mode


def jira_method_missing_fields(settings: Settings) -> list[str]:
    """Missing settings field names for the explicitly selected Jira auth method.

    Returns [] when ``jira_auth_mode`` is unset (Jira is disabled then —
    ``jira_enabled`` short-circuits before field checks) or when the
    configured method's fields are all present.
    """
    mode = normalize_jira_auth_mode(settings.jira_auth_mode)
    if not mode:
        return []
    required: dict[str, list[tuple[str, Any]]] = {
        "oauth": [
            ("jira_oauth_client_secret", settings.jira_oauth_client_secret),
            ("atlassian_oauth_client_id", settings.atlassian_oauth_client_id),
            ("atlassian_oauth_cloud_id", settings.atlassian_oauth_cloud_id),
        ],
        "basic": [
            ("jira_email", settings.jira_email),
            ("jira_api_token", settings.jira_api_token),
            ("jira_cloud_url", settings.jira_cloud_url),
        ],
        "pat": [
            ("jira_pat", settings.jira_pat),
            ("jira_server_url", settings.jira_server_url),
        ],
        "atst": [
            ("jira_atst_token", settings.jira_atst_token),
            ("atlassian_oauth_cloud_id", settings.atlassian_oauth_cloud_id),
        ],
    }
    return [name for name, value in required[mode] if not value]


def jira_availability(settings: Settings) -> tuple[bool, str]:
    """``(can this deployment use Jira, the operator's detail when it cannot)``.

    The ONE availability answer: available exactly when
    :func:`~rootcoz.jira.resolve_jira_connection` resolves a usable method
    (its credential material is present — for ``oauth``/``atst`` that is the
    cloud ID, the only thing that builds the gateway base) AND the connection
    carries an API base. The "usable auth after ``complete_jira_connection``"
    half of that requirement is satisfied by construction: the resolver is
    asked on the *pre-completion* connection, where the cloud ID really is
    the sole source of a gateway base.

    No ``jira_site_url`` fallback, deliberately: that value is a per-request
    field (``BaseAnalysisRequest``), so accepting it here would let an
    ordinary ``/analyze`` caller make Jira look available and turn the
    connector into an outbound tenant-info request to a caller-supplied URL.
    Availability therefore means "the deployment itself has an API base".

    Synchronous and network-free — no probe, no mint. A gateway deployment
    that is available still fails at request time when minting fails; this is
    a configuration answer, not a connectivity one.

    Returns:
        ``(True, "")`` when usable, else ``(False, detail)`` where *detail* is
        one lowercase operator clause naming the method and the missing field
        — never a page name, never advice, never shown to a user.
    """
    # Deferred import: ``rootcoz.jira`` imports from this module, so a
    # module-level import here would form a cycle.
    from rootcoz.jira import resolve_jira_connection

    connection = resolve_jira_connection(settings)
    if connection.mode != "none" and connection.api_base:
        return True, ""
    mode = normalize_jira_auth_mode(settings.jira_auth_mode)
    if not mode:
        detail = "no Jira auth method is configured"
    elif connection.mode == "none":
        # The method is chosen but the resolver could not use it: its
        # credential material is incomplete. The list is the method's own
        # fields, and it may include the locator too when that is missing as
        # well — rule 3 below is what covers a locator-only miss.
        detail = f"the '{mode}' Jira auth method needs " + (
            ", ".join(jira_method_missing_fields(settings)) or "its fields"
        )
    else:
        locator = {
            "basic": "jira_cloud_url",
            "pat": "jira_server_url",
            "oauth": "atlassian_oauth_cloud_id",
            "atst": "atlassian_oauth_cloud_id",
        }[mode]
        detail = (
            f"the '{mode}' Jira auth method cannot resolve an API base "
            f"({locator} is unset)"
        )
    logger.debug("Jira is not available on this deployment: %s", detail)
    return False, detail


def jira_unavailable_reason(settings: Settings) -> str:
    """Why analysis-time Jira search cannot run; ``""`` when it can.

    The single source of truth for ``Settings.jira_enabled`` and for the
    ``tracker_search.jira.reason`` recorded on a result.

    The connection sentence makes no claim about the deployment, on purpose:
    this also runs on per-request settings (``_merge_settings``), where a
    caller's own override can be what removed the connection — saying "this
    server has no Jira configuration" there would be false, and the string is
    persisted and replayed on re-analysis. The cause-free reason is enough;
    the field detail lives on :func:`jira_availability`'s DEBUG line.

    Returns text without network I/O. It does log: :func:`jira_availability`
    writes one DEBUG line per unavailable call, and the resolver behind it can
    warn about ``jira_site_url``. A caller recording the reason therefore adds
    no line of its own — that is the contract, not "nothing is logged".
    """
    if settings.enable_jira is False:
        return "Jira is disabled on this deployment (ENABLE_JIRA is false)"
    if not jira_availability(settings)[0]:
        return _JIRA_NO_CONNECTION_REASON
    if not settings.jira_project_key:
        return "JIRA_PROJECT_KEY is not configured"
    return ""


# Legacy auto-detection (ATST prefix sniffing, email-presence Cloud
# detection, pat/api-token fallback chain) was removed in #346:
# jira_auth_mode is required — unset disables Jira entirely. Each
# selected method's token is read directly by the resolver in jira.py.


def browser_provider_without_base_url(settings: Settings) -> str | None:
    """Name the provider that is configured but cannot complete a browser login.

    A provider is *configured* when its client id and secret (and its issuer,
    where it needs one) are set — :meth:`SSOProvider.from_settings` owns that
    question. Offering its button additionally needs ``PUBLIC_BASE_URL``,
    because the callback must never be derived from request headers; without it
    the login page hides the provider and nothing else says so.

    The device flow is deliberately out of scope: the CLI joins a relative
    verification URL itself, so a deployment with no base URL and no browser
    provider is correctly configured, and requiring one there would break it.

    Args:
        settings: Application settings to judge.

    Returns:
        The machine name of the first misconfigured provider in declaration
        order, or ``None`` when a base URL is set or no provider is configured.
    """
    if (settings.public_base_url or "").strip():
        return None
    # Imported here because ``rootcoz.auth.sso`` reads this module at import
    # time: a module-level import would be a cycle.
    from rootcoz.auth.sso import PROVIDER_CLASSES

    for provider_class in PROVIDER_CLASSES:
        if provider_class.from_settings(settings) is not None:
            return provider_class.name
    return None


#: Provider already reported by :func:`_warn_browser_provider_without_base_url`,
#: so a settings rebuild repeats neither the line nor its absence.
_warned_missing_base_url: str | None = None


def _warn_browser_provider_without_base_url(settings: Settings) -> None:
    """Log the base-URL misconfiguration once per state, without failing.

    Startup stays up on purpose: a deployment that upgrades into this state is
    env-configured and cannot be repaired from the shell of a process that
    refused to boot — Server Settings is where its administrator fixes it, and
    that page needs the process running.

    Args:
        settings: The settings that are about to be published.
    """
    global _warned_missing_base_url
    missing = browser_provider_without_base_url(settings)
    if missing == _warned_missing_base_url:
        return
    _warned_missing_base_url = missing
    if missing is not None:
        logger.warning(
            "SSO provider %r is configured but PUBLIC_BASE_URL is not set, so"
            " browser sign-in with it stays hidden until a public base URL is"
            " configured (Server Settings or the environment)",
            missing,
        )


def normalize_greenwave_auth_mode(value: str | None) -> str:
    """Canonical ``greenwave_auth_mode`` value; ``""`` when unset or invalid.

    Lenient on purpose: ``Settings.model_copy`` (per-request overrides)
    bypasses field validators, so resolve paths normalize instead of
    crashing. Invalid values log a warning and disable the exporter
    (empty mode).
    """
    mode = (value or "").strip().lower()
    if mode and mode not in GREENWAVE_AUTH_MODES:
        logger.warning(
            "Ignoring invalid greenwave_auth_mode %r (expected one of: %s)",
            value,
            ", ".join(GREENWAVE_AUTH_MODES),
        )
        return ""
    return mode


def greenwave_method_missing_fields(settings: Settings) -> list[str]:
    """Missing settings field names for the selected Greenwave auth method.

    Returns [] when ``greenwave_auth_mode`` is unset (the exporter is
    disabled then — ``greenwave_enabled`` short-circuits before field
    checks) or when the selected method's fields are all configured.
    """
    mode = normalize_greenwave_auth_mode(settings.greenwave_auth_mode)
    if not mode:
        return []
    required: dict[str, list[tuple[str, Any]]] = {
        "bearer": [
            ("greenwave_url", settings.greenwave_url),
            ("greenwave_api_token", settings.greenwave_api_token),
        ],
        "oidc": [
            ("greenwave_url", settings.greenwave_url),
            ("greenwave_oidc_token_url", settings.greenwave_oidc_token_url),
            ("greenwave_oidc_client_id", settings.greenwave_oidc_client_id),
            ("greenwave_oidc_client_secret", settings.greenwave_oidc_client_secret),
        ],
        "kerberos": [
            ("greenwave_url", settings.greenwave_url),
            ("greenwave_keytab_path", settings.greenwave_keytab_path),
            ("greenwave_keytab_principal", settings.greenwave_keytab_principal),
        ],
        "mtls": [
            ("greenwave_url", settings.greenwave_url),
            ("greenwave_client_cert", settings.greenwave_client_cert),
            ("greenwave_client_key", settings.greenwave_client_key),
        ],
        "basic": [
            ("greenwave_url", settings.greenwave_url),
            ("greenwave_basic_user", settings.greenwave_basic_user),
            ("greenwave_basic_password", settings.greenwave_basic_password),
        ],
        "none": [
            ("greenwave_url", settings.greenwave_url),
        ],
        # sso mode authenticates with the CALLING user's browser Red Hat SSO
        # session, so the deployment only needs the SSO client to refresh and
        # (optionally) exchange that session's token.
        "sso": [
            ("greenwave_url", settings.greenwave_url),
            ("sso_redhat_issuer", settings.sso_redhat_issuer),
            ("sso_redhat_client_id", settings.sso_redhat_client_id),
            ("sso_redhat_client_secret", settings.sso_redhat_client_secret),
        ],
    }
    return [name for name, value in required[mode] if not value]


# In-memory cache for DB settings overrides.
# Populated at startup by load_db_settings() and updated by admin settings endpoints.
_db_settings_cache: dict[str, str] = {}

# Memoised Settings. A plain lru_cache cannot express this: its insert is
# automatic, so a build that began before a clear would store its pre-clear
# result in the freshly cleared cache and the process would serve those stale
# settings to every later request. A generation counter lets such a build
# refuse to publish.
_settings_lock = threading.Lock()
_cached_settings: Settings | None = None
_settings_generation = 0


def clear_settings_cache() -> None:
    """Drop the memoised Settings so the next caller rebuilds it.

    A build already running under an older generation will not publish its
    result (see ``get_settings``), so the cleared value is never resurrected.
    Also invalidates the cached health probes if ``rootcoz.monitoring`` is
    loaded so setting changes take effect immediately on /api/health and /metrics.
    """
    global _cached_settings, _settings_generation
    with _settings_lock:
        _cached_settings = None
        _settings_generation += 1
    monitoring_mod = sys.modules.get("rootcoz.monitoring")
    if monitoring_mod is not None:
        monitoring_mod.clear_health_cache()


async def load_db_settings() -> None:
    """Load server_settings DB overrides into in-memory cache.

    Called once at startup before get_settings() is first invoked.
    DB values are NOT written to os.environ — the cache is merged
    by get_settings() via model_copy().
    """
    try:
        # Late import to avoid circular dependency
        from rootcoz import storage
        from rootcoz.encryption import decrypt_value

        db_settings = await storage.get_server_settings()
        if not db_settings:
            return

        _db_settings_cache.clear()
        for key, entry in db_settings.items():
            value = entry["value"]
            # Decrypt if encrypted (sensitive values are stored encrypted)
            try:
                value = decrypt_value(value)
            except (RuntimeError, OSError, UnicodeDecodeError, ValueError) as exc:
                # Not encrypted or decryption failed — use as-is
                logger.debug(
                    "Failed to decrypt setting %s; using raw value: %s",
                    key,
                    exc,
                )
            _db_settings_cache[key] = value

        if _db_settings_cache:
            # Only the Settings memo — the overrides just loaded must survive.
            clear_settings_cache()
            logger.info(
                "[startup] Loaded %d server setting(s) from DB",
                len(_db_settings_cache),
            )
    except Exception:
        logger.warning("Failed to load server settings from DB", exc_info=True)


def db_setting_is_set(key: str) -> bool:
    """True when the server_settings DB table holds an explicit value for key."""
    return key in _db_settings_cache


def get_db_setting(key: str) -> str:
    """Return a Server Settings DB override (decrypted), or "" when unset.

    Only DB overrides are returned — environment variables are not merged in.
    Callers that want "env > DB" precedence read the env var first.
    """
    return _db_settings_cache.get(key, "")


def update_db_settings_cache(updates: dict[str, str]) -> None:
    """Update in-memory cache when admin changes settings via the API."""
    _db_settings_cache.update(updates)
    clear_settings_cache()


def remove_from_db_settings_cache(keys: list[str]) -> None:
    """Remove keys from cache when admin deletes settings via the API."""
    for key in keys:
        _db_settings_cache.pop(key, None)
    clear_settings_cache()


def clear_db_settings_cache() -> None:
    """Clear the entire DB settings cache. Used by tests for isolation."""
    _db_settings_cache.clear()
    clear_settings_cache()


def _build_settings() -> Settings:
    base = Settings()
    if not _db_settings_cache:
        return base
    merged_data = base.model_dump()
    merged_data.update(_db_settings_cache)
    try:
        return Settings(**merged_data)
    except Exception:
        logger.warning(
            "Failed to validate merged settings with DB overrides",
            exc_info=True,
        )
        return base


# Test seam, not a setting: hold a build between build and publish so a
# ``clear_settings_cache()`` can land in that window (the #529 race). Env
# only — deliberately absent from Settings and from ``settings_registry``,
# so it can never be set through Server Settings or shown to a customer.
_SETTINGS_BUILD_HOLD_ENV = "ROOTCOZ_SETTINGS_BUILD_HOLD_MS"


def _settings_build_hold_seconds() -> float:
    """Seconds to hold a settings build before publishing it (default 0).

    Read from ``ROOTCOZ_SETTINGS_BUILD_HOLD_MS`` **on every call**, never
    cached at import: a container started with it behaves that way without
    reloading this module. Unset, empty or non-positive means ``0.0`` and
    ``get_settings`` skips the sleep entirely — the product path is unchanged.

    This exists only to make the #529 invariant reachable from a live test:
    the hold opens the build→publish window, and an admin save that clears the
    cache lands inside it. It is a test seam: env only, no Settings field, no
    Server Settings entry, and it never appears in a user-facing message or a
    metric.

    shortcut: one env-gated sleep is the entire fault-injection framework — it
    can hold the build and nothing else. Upgrade to a real injection seam if
    another step needs to be held.
    """
    raw = os.environ.get(_SETTINGS_BUILD_HOLD_ENV, "").strip()
    if not raw:
        return 0.0
    try:
        hold_ms = int(raw)
    except ValueError:
        logger.warning("Ignoring non-integer %s=%r", _SETTINGS_BUILD_HOLD_ENV, raw)
        return 0.0
    return max(hold_ms, 0) / 1000.0


def get_settings() -> Settings:
    """Get merged settings: env vars (base) + DB overrides.

    DB cache values are strings (same format as env vars).  Using
    ``Settings(**merged_data)`` triggers full pydantic validation and
    type coercion (str→int, str→bool, str→SecretStr, etc.).

    The build runs outside the lock so a concurrent clear is never blocked;
    it publishes only if no clear happened since it captured the generation.
    ``ROOTCOZ_SETTINGS_BUILD_HOLD_MS`` (test seam, default 0) pauses after the
    build and before the publish to make that window reachable from a live
    test.
    """
    global _cached_settings
    cached = _cached_settings
    if cached is not None:
        return cached
    with _settings_lock:
        if _cached_settings is not None:
            return _cached_settings
        generation = _settings_generation
    built = _build_settings()
    _warn_browser_provider_without_base_url(built)
    hold_seconds = _settings_build_hold_seconds()
    if hold_seconds:
        time.sleep(hold_seconds)
    with _settings_lock:
        if generation != _settings_generation:
            logger.debug(
                "Discarding settings built under generation %d (now %d)",
                generation,
                _settings_generation,
            )
            return built
        _cached_settings = built
        return built
