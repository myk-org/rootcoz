"""Pydantic request and response models."""

import json
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Any, Literal, Self
from uuid import uuid4

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    Field,
    HttpUrl,
    SecretStr,
    Strict,
    StringConstraints,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic_core.core_schema import SerializerFunctionWrapHandler

from rootcoz import get_child_logger
from rootcoz.ai_client import validate_optional_thinking_level
from rootcoz.config import (
    JENKINS_ARTIFACTS_MAX_SIZE_MB_MAX,
    MAX_GREENWAVE_TESTCASES,
    MAX_SAFE_BUILD_NUMBER,
    MAX_WAIVER_TESTCASE_LEN,
    Settings,
    atlassian_cloud_id_error,
    jira_site_url_error,
    validate_tests_repo_url,
)
from rootcoz.prow_validation import (
    normalize_gcs_bucket,
    normalize_gcs_prefix,
    normalize_prow_url,
    validate_gcs_prefix_suffix,
    validate_prow_build_id,
    validate_prow_job_name,
)
from rootcoz.repository import RESERVED_REPO_NAMES
from rootcoz.url_utils import (
    MAX_BUILD_URL_LENGTH,
    is_sidecar_placeholder,
    mask_stored_url,
    normalize_build_url,
    sanitize_http_href,
    sanitize_sidecar_placeholder,
    strip_url_credentials,
    strip_url_userinfo,
    validate_http_url,
    validate_https_repo_url,
    validate_public_https_url,
)
from rootcoz.utils import sanitize_gating_identifier

logger = get_child_logger(__name__)

_SYSTEM_TAGS: frozenset[str] = frozenset({"re-analyze"})


def _apply_build_url_aliases[T: HttpUrl | str | None](
    build_url: T,
    jenkins_url: T,
) -> tuple[T, T]:
    """Keep build_url and deprecated jenkins_url alias in sync."""
    url = build_url or jenkins_url
    if url:
        return url, url
    return build_url, jenkins_url


def _uuid_str() -> str:
    """Return a new UUID4 as a string.  Shared default-factory."""
    return str(uuid4())


def _normalize_string_list(
    items: object,
    *,
    field_name: str = "items",
    lowercase: bool = False,
    blocked: frozenset[str] = frozenset(),
) -> list[str]:
    """Strip, deduplicate, and remove blanks from a list of strings.

    Args:
        items: Raw input (must be list/tuple/set).
        field_name: Name for error messages.
        lowercase: When True, normalize to lowercase before dedup.
        blocked: Set of values to exclude (matched after case normalization).

    Returns:
        Order-preserved, deduplicated list.
    """
    if not isinstance(items, (list, tuple, set)):
        raise TypeError(f"{field_name} must be a list")

    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        t = item.strip()
        if lowercase:
            t = t.lower()
        if t and t not in seen and t not in blocked:
            seen.add(t)
            result.append(t)
    return result


def _normalize_tags_list(tags: object) -> list[str]:
    """Strip, lowercase, deduplicate, remove blanks and reserved system tags."""
    return _normalize_string_list(
        tags, field_name="tags", lowercase=True, blocked=_SYSTEM_TAGS
    )


def _normalize_labels(labels: object) -> list[str]:
    """Strip, deduplicate, remove blanks; preserve case (job-side labels)."""
    return _normalize_string_list(labels, field_name="labels")


MAX_METADATA_TEAM_LENGTH = 64
MAX_METADATA_TIER_LENGTH = 32
MAX_METADATA_VERSION_LENGTH = 64

_METADATA_SCALAR_LIMITS: dict[str, int] = {
    "team": MAX_METADATA_TEAM_LENGTH,
    "tier": MAX_METADATA_TIER_LENGTH,
    "version": MAX_METADATA_VERSION_LENGTH,
}


def _validate_metadata_scalar(
    value: str | None, *, field_name: str, max_length: int
) -> str | None:
    """Trim and validate an optional job metadata scalar (team/tier/version).

    Empty or whitespace-only strings normalize to ``None`` (unset).
    Rejects control/non-printable characters and values exceeding *max_length*.
    Never echoes the raw untrusted value in error messages.
    """
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        # Standard ASCII whitespace ("", "   ", " \t ") means unset; non-whitespace
        # control characters stripped by str.strip() (e.g. \x1c-\x1f, \x0b, \x0c)
        # are still rejected.
        if any(ord(ch) < 32 and ch not in ("\t", "\n", "\r") for ch in value):
            raise ValueError(
                f"{field_name} must not contain control or non-printable characters"
            )
        return None
    if not stripped.isprintable():
        raise ValueError(
            f"{field_name} must not contain control or non-printable characters"
        )
    if len(stripped) > max_length:
        raise ValueError(f"{field_name} must be at most {max_length} characters")
    return stripped


def _coerce_ai_provider(v: object) -> object:
    """Normalize provider spelling; Pi-sidecar validates catalog membership."""
    if not isinstance(v, str):
        return v
    from rootcoz.ai_client import normalize_provider

    return normalize_provider(v).strip()


NormalizedAiProvider = Annotated[str, BeforeValidator(_coerce_ai_provider)]
NormalizedThinkingLevel = Annotated[
    str | None, BeforeValidator(validate_optional_thinking_level)
]


class AiConfigEntry(BaseModel):
    """Single AI provider/model configuration for peer analysis."""

    ai_provider: NormalizedAiProvider = Field(description="AI provider")
    ai_model: str = Field(min_length=1, description="AI model identifier")
    thinking_level: NormalizedThinkingLevel = Field(
        default=None,
        description=(
            "Optional per-peer thinking level override "
            "(off, minimal, low, medium, high, xhigh, max). "
            "Omit to inherit the primary ai_thinking_level."
        ),
    )

    @field_validator("ai_model")
    @classmethod
    def ai_model_not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("ai_model must not be blank")
        return v


def _is_stored_replay(info: ValidationInfo) -> bool:
    """True when the model is built from stored params, not a caller's body.

    Rule 2 of #562: a value already persisted must degrade, never turn into a
    validation error, so every URL validator is bypassed under this context.
    """
    return bool(isinstance(info.context, dict) and info.context.get("stored_replay"))


def _validate_unique_additional_repos(
    v: list[AdditionalRepo] | None,
    *,
    label: str = "additional",
) -> list[AdditionalRepo] | None:
    """Reject a repeated repository ``name`` (the clone directory)."""
    if v is None:
        return v
    names = [ar.name for ar in v]
    dupes = [n for n in names if names.count(n) > 1]
    if dupes:
        raise ValueError(
            f"Duplicate {label} repo names: {', '.join(sorted(set(dupes)))}"
        )
    return v


def _apply_analysis_repos_alias(data: Any) -> Any:
    """Accept legacy ``additional_repos`` as alias for ``analysis_repos`` (canonical wins)."""
    if isinstance(data, dict) and "additional_repos" in data:
        data = dict(data)
        legacy = data.pop("additional_repos")
        if "analysis_repos" not in data:
            data["analysis_repos"] = legacy
    return data


def stored_analysis_repos(params: Mapping[str, Any]) -> Any:
    """Return stored analysis repos from ``request_params``, falling back to legacy ``additional_repos``."""
    if "analysis_repos" in params and params["analysis_repos"] is not None:
        return params["analysis_repos"]
    return params.get("additional_repos")


def resolve_stored_fix_target_repos(
    params: Mapping[str, Any] | None,
    settings: Any,
    *,
    failed: list[str] | None = None,
    refuse_invalid: bool = False,
) -> list[AdditionalRepo]:
    """Resolve effective ``fix_target_repos`` for a stored job: stored params -> ``settings.fix_target_repos``."""
    raw = params.get("fix_target_repos") if params is not None else None
    if raw is not None:
        return coerce_stored_additional_repos(raw, failed=failed)
    setting_raw = str(getattr(settings, "fix_target_repos", "") or "")
    if not setting_raw.strip():
        return []
    from rootcoz.config import parse_additional_repos

    try:
        parsed = parse_additional_repos(setting_raw)
    except ValueError:
        if refuse_invalid:
            raise
        logger.warning("Ignoring malformed stored fix_target_repos setting")
        return []
    return coerce_stored_additional_repos(parsed, failed=failed)


def resolve_effective_fix_target_repos(
    request_params: Mapping[str, Any] | None,
    settings: Settings,
    *,
    failed: list[str] | None = None,
    refuse_invalid: bool = False,
) -> list[dict[str, Any]]:
    """Single source of truth for repositories allowed as PR/MR targets.

    Always starts with ``fix_target_repos`` (stored/request -> ``settings.fix_target_repos``)
    and always appends ``tests_repo_url`` (stored/request ->
    ``settings.tests_repo_url``). When ``fix_target_include_analysis_repos`` is
    enabled (stored/request -> ``settings.fix_target_include_analysis_repos``),
    also appends ``analysis_repos`` (stored/request -> ``settings.analysis_repos``).

    Deduplicates by ``canonical_repo_url_key`` while preserving ``fix_target_repos``
    entry metadata first.
    """
    from rootcoz.config import parse_additional_repos, safe_parse_repo_ref
    from rootcoz.url_utils import canonical_repo_url_key

    params = request_params or {}
    result: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    def _append_repo(
        name: str, url: str, ref: str = "", token: str | None = None
    ) -> None:
        clean_url, parsed_ref = safe_parse_repo_ref(url)
        effective_url = clean_url or url.strip()
        if not effective_url:
            return
        key = canonical_repo_url_key(effective_url)
        if key and key in seen_keys:
            return
        if key:
            seen_keys.add(key)
        entry: dict[str, Any] = {
            "name": name,
            "url": effective_url,
            "ref": (ref or parsed_ref or "").strip(),
        }
        if token:
            entry["token"] = token
        result.append(entry)

    for repo in resolve_stored_fix_target_repos(
        params, settings, failed=failed, refuse_invalid=refuse_invalid
    ):
        _append_repo(repo.name, str(repo.url), repo.ref, repo.token)

    raw_include = params.get("fix_target_include_analysis_repos")
    include_analysis = (
        bool(raw_include)
        if raw_include is not None
        else bool(getattr(settings, "fix_target_include_analysis_repos", False))
    )
    if include_analysis:
        raw_analysis = stored_analysis_repos(params)
        if raw_analysis is not None:
            analysis_repos = coerce_stored_additional_repos(raw_analysis, failed=failed)
        else:
            raw_setting = getattr(settings, "analysis_repos", "")
            if not isinstance(raw_setting, str):
                raw_setting = getattr(settings, "additional_repos", "")
            if str(raw_setting or "").strip():
                try:
                    parsed_analysis = parse_additional_repos(str(raw_setting))
                except ValueError:
                    if refuse_invalid:
                        raise
                    logger.warning("Ignoring malformed stored analysis_repos setting")
                    parsed_analysis = []
                analysis_repos = coerce_stored_additional_repos(
                    parsed_analysis, failed=failed
                )
            else:
                analysis_repos = []

        for repo in analysis_repos:
            _append_repo(repo.name, str(repo.url), repo.ref, repo.token)

    if "tests_repo_url" in params and params["tests_repo_url"] is not None:
        raw_tests_url = str(params["tests_repo_url"]).strip()
        raw_tests_ref = str(params.get("tests_repo_ref") or "").strip()
        raw_tests_token = str(params.get("tests_repo_token") or "").strip() or None
    else:
        raw_tests_url = str(getattr(settings, "tests_repo_url", "") or "").strip()
        raw_tests_ref = ""
        tests_tok_obj = getattr(settings, "tests_repo_token", None)
        if tests_tok_obj is not None and hasattr(tests_tok_obj, "get_secret_value"):
            raw_tests_token = tests_tok_obj.get_secret_value() or None
        else:
            raw_tests_token = str(tests_tok_obj or "").strip() or None

    if raw_tests_url:
        clean_tests_url, parsed_tests_ref = safe_parse_repo_ref(raw_tests_url)
        if clean_tests_url:
            from rootcoz.repository import derive_test_repo_name

            tests_name = derive_test_repo_name(clean_tests_url, []) or "tests-repo"
            _append_repo(
                tests_name,
                clean_tests_url,
                raw_tests_ref or parsed_tests_ref,
                raw_tests_token,
            )

    return result


def _stored_repo_label(item: Any, index: int) -> str:
    """One path-component-safe, printable label for a skipped stored repo.

    The label is what the chat's ``Not in this workspace: …`` notice shows and
    what ``(workspace / label).exists()`` probes, so it may never escape the
    workspace or forge a log line. ``RESERVED_REPO_NAMES`` is deliberately not
    part of this rule — a reserved *name* is a single, safe path component.
    """
    name = item.get("name") if isinstance(item, dict) else None
    label = str(name or "").strip()
    safe = (
        bool(label)
        and label.isprintable()
        and "/" not in label
        and "\\" not in label
        and ".." not in label
        and not label.startswith(".")
    )
    return label if safe else f"additional-repo-{index + 1}"


def coerce_stored_additional_repos(
    raw: Any, *, failed: list[str] | None = None
) -> list[AdditionalRepo]:
    """Stored ``additional_repos`` → the entries that are still usable.

    Rule 2 of #562: a malformed stored entry is skipped with one
    credential-free warning (and, when *failed* is given, its label collected)
    instead of raising out of a background task, chat preparation, or replay.
    """
    repos: list[AdditionalRepo] = []
    names: set[str] = set()
    for i, item in enumerate(raw or ()):
        repo: AdditionalRepo | None = item if isinstance(item, AdditionalRepo) else None
        if repo is None and isinstance(item, dict):
            try:
                repo = AdditionalRepo(**item)
            except ValidationError:
                repo = None
        if repo is not None and (repo.name in names or not repo.name.isprintable()):
            repo = None
        if repo is None:
            label = _stored_repo_label(item, i)
            url = (
                item.get("url", "")
                if isinstance(item, dict)
                else getattr(item, "url", "")
            )
            logger.warning(
                "Ignoring malformed stored additional repo %s: %s",
                label,
                mask_stored_url(str(url)),
            )
            if failed is not None:
                failed.append(label)
            continue
        names.add(repo.name)
        repos.append(repo)
    return repos


class AdditionalRepo(BaseModel):
    """A named additional repository for AI analysis context."""

    name: str = Field(
        min_length=1, description="Descriptive name (used as cloned directory name)"
    )
    url: HttpUrl = Field(description="Repository URL to clone")
    ref: str = Field(
        default="",
        description="Git ref (branch/tag) for clone checkout and UI file links; empty = remote default branch",
    )
    token: str | None = Field(
        default=None,
        description="Authentication token for cloning private repos",
        json_schema_extra={"format": "password"},
    )

    @field_validator("ref")
    @classmethod
    def ref_strip(cls, v: str) -> str:
        return v.strip()

    @field_validator("name")
    @classmethod
    def name_not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("name must not be blank")
        if "/" in v or "\\" in v:
            raise ValueError("name must not contain path separators ('/' or '\\')")
        if ".." in v:
            raise ValueError("name must not contain '..'")
        if v.startswith("."):
            raise ValueError("name must not start with '.'")
        if v in RESERVED_REPO_NAMES:
            raise ValueError(f"name '{v}' is reserved and cannot be used")
        return v


class WaiverConfig(BaseModel):
    """WaiverDB gating metadata attached to an analysis job."""

    subject_type: str = Field(
        description="WaiverDB subject_type (e.g. 'koji_build', 'product-build')."
    )
    subject_identifier: str = Field(
        description="WaiverDB subject_identifier (e.g. build NVR)."
    )
    product_version: str = Field(
        description="WaiverDB product_version (e.g. 'rhel-9', 'my-product-4.2')."
    )
    testcases: list[str] = Field(
        description="Non-empty list of WaiverDB gating testcase names for this job."
    )

    @field_validator("subject_type", "subject_identifier", "product_version")
    @classmethod
    def _validate_waiver_identifier(cls, v: str, info: ValidationInfo) -> str:
        field_name = info.field_name or "field"
        max_len = 512 if field_name == "subject_identifier" else 256
        cleaned = sanitize_gating_identifier(v)
        if not cleaned:
            raise ValueError(f"{field_name} must not be blank")
        if len(cleaned) > max_len:
            raise ValueError(f"{field_name} must be at most {max_len} characters")
        return cleaned

    @field_validator("testcases")
    @classmethod
    def _validate_waiver_testcases(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("testcases must not be empty")
        if len(v) > MAX_GREENWAVE_TESTCASES:
            raise ValueError(
                f"testcases supports at most {MAX_GREENWAVE_TESTCASES} entries "
                f"(got {len(v)})"
            )
        cleaned_list: list[str] = []
        for entry in v:
            cleaned = sanitize_gating_identifier(entry)
            if not cleaned:
                raise ValueError("testcases must not contain blank or invalid entries")
            if len(cleaned) > MAX_WAIVER_TESTCASE_LEN:
                raise ValueError(
                    f"testcases entries must be at most {MAX_WAIVER_TESTCASE_LEN} characters"
                )
            cleaned_list.append(cleaned)
        return list(dict.fromkeys(cleaned_list))


class BaseAnalysisRequest(BaseModel):
    """Shared fields for all analysis request types."""

    tests_repo_url: str | None = Field(
        default=None,
        description="URL of the tests repository (overrides env var default)",
    )
    tests_repo_token: str | None = Field(
        default=None,
        description="Authentication token for cloning private tests repo (overrides TESTS_REPO_TOKEN env var)",
        json_schema_extra={"format": "password"},
    )
    ai_provider: NormalizedAiProvider | None = Field(
        default=None,
        description=(
            "Exact Pi-sidecar-discovered provider ID to use "
            "(overrides env var default)."
        ),
    )
    ai_model: str | None = Field(
        default=None,
        description="AI model to use (overrides env var default)",
    )
    ai_thinking_level: NormalizedThinkingLevel = Field(
        default=None,
        description=(
            "Thinking effort for reasoning models "
            "(off, minimal, low, medium, high, xhigh, max). "
            "Overrides .rootcoz/settings.json and server default."
        ),
    )
    enable_jira: bool | None = Field(
        default=None,
        description="Enable Jira bug search (default: true when Jira is configured, set false to skip)",
    )
    ai_call_timeout: Annotated[int, Field(gt=0)] | None = Field(
        default=None,
        description="AI timeout in minutes (overrides AI_CALL_TIMEOUT env var)",
    )
    max_concurrent_ai_calls: Annotated[int, Field(gt=0)] | None = Field(
        default=None,
        description="Max concurrent AI calls (overrides MAX_CONCURRENT_AI_CALLS env var)",
    )
    atlassian_oauth_cloud_id: str | None = Field(
        default=None,
        description="Atlassian cloud ID for the service account connection (overrides ATLASSIAN_OAUTH_CLOUD_ID env var)",
    )
    jira_site_url: str | None = Field(
        default=None,
        description=(
            "Atlassian site URL for Jira browse links, e.g. "
            "https://<site>.atlassian.net — never the api.atlassian.com "
            "gateway (overrides JIRA_SITE_URL env var)"
        ),
    )
    jira_project_key: str | None = Field(
        default=None,
        description="Jira project key to scope searches (overrides JIRA_PROJECT_KEY env var)",
    )
    jira_max_results: Annotated[int, Field(gt=0)] | None = Field(
        default=None,
        description="Max Jira search results (overrides JIRA_MAX_RESULTS env var)",
    )
    raw_prompt: str | None = Field(
        default=None,
        description="Raw prompt to append as additional AI instructions (overrides repo-level .rootcoz/ROOTCOZ_PROMPT.md)",
    )
    issue_prompt: str | None = Field(
        default=None,
        description="Custom issue generation prompt. Overrides .rootcoz/ROOTCOZ_ISSUE_PROMPT.md from the test repo.",
    )
    pr_prompt: str | None = Field(
        default=None,
        description="Custom PR/MR creation prompt. Overrides .rootcoz/ROOTCOZ_PR_PROMPT.md from the target/test repo.",
    )
    issue_repo_url: str | None = Field(
        default=None,
        description="Optional target repository URL for issue creation (e.g. a GitLab project when tests_repo_url is on GitHub).",
    )
    github_token: str | None = Field(
        default=None,
        description="GitHub API token for private repo PR status in comments (overrides GITHUB_TOKEN env var)",
        json_schema_extra={"format": "password"},
    )
    peer_ai_configs: list[AiConfigEntry] | None = Field(
        default=None,
        description=(
            "List of peer AI configs for consensus analysis. "
            "Omit to inherit the server default; send [] to disable peer analysis "
            "for this request. Each peer reviews the main AI's analysis."
        ),
    )
    peer_analysis_max_rounds: Annotated[int, Field(ge=1, le=10)] = Field(
        default=3,
        description="Maximum debate rounds for peer analysis",
    )
    analysis_repos: list[AdditionalRepo] | None = Field(
        default=None,
        description=(
            "Additional repository URLs for AI analysis context (deprecated alias: "
            "additional_repos). Each entry has a name (used as subdirectory name) "
            "and URL. Omit to inherit the server default; send [] to disable."
        ),
    )
    fix_target_repos: list[AdditionalRepo] | None = Field(
        default=None,
        description=(
            "Repositories allowed as PR/MR targets (cloned only for chat and "
            "LLM-Assisted Fix, not analysis). Each entry has a name (used as "
            "subdirectory name) and URL. Omit to inherit .rootcoz/settings.json "
            "or server default; send [] to disable."
        ),
    )
    fix_target_include_analysis_repos: bool | None = Field(
        default=None,
        description=(
            "Automatically include analysis_repos in the allowed "
            "fix_target_repos list for PR/MR creation (tests_repo_url is "
            "always included). Omit to inherit .rootcoz/settings.json or "
            "server default."
        ),
    )
    team: str | None = Field(
        default=None,
        description=(
            "Per-analysis owning team stored on this run (at most 64 chars, "
            "trimmed; empty string treated as omitted and falls back to "
            "job_metadata / metadata-rules.yaml). Never overwrites shared job_metadata."
        ),
    )
    tier: str | None = Field(
        default=None,
        description=(
            "Per-analysis service tier stored on this run (at most 32 chars, "
            "trimmed; empty string treated as omitted and falls back to "
            "job_metadata / metadata-rules.yaml). Never overwrites shared job_metadata."
        ),
    )
    version: str | None = Field(
        default=None,
        description=(
            "Per-analysis version or release label stored on this run (at most "
            "64 chars, trimmed; empty string treated as omitted and falls back "
            "to job_metadata / metadata-rules.yaml). Never overwrites shared job_metadata."
        ),
    )
    labels: list[str] = Field(
        default_factory=list,
        description=(
            "Per-analysis metadata labels stored on this run (deduplicated, "
            "merged with rule labels for this run only; never accumulated into "
            "shared job_metadata). Omit to inherit fallback labels; send [] to "
            "explicitly clear labels for this run."
        ),
    )
    waiver: WaiverConfig | None = Field(
        default=None,
        description=(
            "Optional WaiverDB gating metadata (subject_type, subject_identifier, "
            "product_version, testcases) persisted with the job for Greenwave waiver pushes."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _migrate_metadata_labels(cls, data: Any) -> Any:
        """Accept legacy ``metadata_labels`` -> ``labels`` and ``additional_repos`` -> ``analysis_repos``."""
        if isinstance(data, dict):
            data = _apply_analysis_repos_alias(data)
            if "metadata_labels" in data:
                data = dict(data)
                data.setdefault("labels", data.pop("metadata_labels"))
        return data

    @property
    def additional_repos(self) -> list[AdditionalRepo] | None:
        """Deprecated compatibility alias for ``analysis_repos``."""
        return self.analysis_repos

    @field_validator("atlassian_oauth_cloud_id")
    @classmethod
    def _cloud_id_not_account_id(cls, v: str | None) -> str | None:
        """Reject account-ID-shaped (org:uuid) cloud IDs with a 422."""
        if (error := atlassian_cloud_id_error(v)) is not None:
            raise ValueError(error)
        return v

    @field_validator("tests_repo_token")
    @classmethod
    def _normalize_tests_repo_token(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        return stripped or None

    @field_validator("team", "tier", "version")
    @classmethod
    def _validate_metadata_scalar_field(
        cls, v: str | None, info: ValidationInfo
    ) -> str | None:
        field_name = info.field_name or ""
        return _validate_metadata_scalar(
            v,
            field_name=field_name,
            max_length=_METADATA_SCALAR_LIMITS[field_name],
        )

    @field_validator("labels", mode="before")
    @classmethod
    def _normalize_labels_field(cls, v: object) -> list[str]:
        return _normalize_labels(v)

    @field_validator("analysis_repos", "fix_target_repos")
    @classmethod
    def _unique_additional_repo_names(
        cls,
        v: list[AdditionalRepo] | None,
        info: ValidationInfo,
    ) -> list[AdditionalRepo] | None:
        label = "fix target" if info.field_name == "fix_target_repos" else "additional"
        return _validate_unique_additional_repos(v, label=label)

    @field_validator("tests_repo_url", mode="after")
    @classmethod
    def _validate_tests_repo_url_field(
        cls, v: str | None, info: ValidationInfo
    ) -> str | None:
        return v if _is_stored_replay(info) else validate_tests_repo_url(v)

    @field_validator("issue_repo_url", mode="after")
    @classmethod
    def _validate_target_repo_url_field(
        cls, v: str | None, info: ValidationInfo
    ) -> str | None:
        if _is_stored_replay(info):
            return v
        return validate_https_repo_url(
            v, field_name=info.field_name or "repo_url", allow_http=True
        )

    @field_validator("jira_site_url", mode="after")
    @classmethod
    def _validate_jira_site_url_field(
        cls, v: str | None, info: ValidationInfo
    ) -> str | None:
        if _is_stored_replay(info):
            return v
        if (error := jira_site_url_error(v)) is not None:
            raise ValueError(error)
        return v


MAX_FILE_JOB_NAME_LENGTH = 500
# Letters, digits, spaces, and safe punctuation (no path separators, control
# chars, or shell/HTML/URL/log-tag metacharacters). Must start with an
# alphanumeric character to reject leading '.' segments and '-' flags.
FILE_JOB_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._:()+-]*$")


def validate_file_job_name(value: object) -> str:
    """Validate a file-analysis job name.

    Enforces length, printable characters, no path separators (``/``, ``\\``),
    no ``..`` traversal sequences, no leading ``.``, and the allowed character
    set. Never echoes the raw untrusted value in error messages.
    """
    if not isinstance(value, str):
        raise TypeError("job_name must be a string")
    name = value.strip()
    if not name:
        raise ValueError("job_name cannot be blank")
    if len(name) > MAX_FILE_JOB_NAME_LENGTH:
        raise ValueError(
            f"job_name must be at most {MAX_FILE_JOB_NAME_LENGTH} characters"
        )
    if not name.isprintable():
        raise ValueError(
            "job_name must not contain control or non-printable characters"
        )
    if "/" in name or "\\" in name:
        raise ValueError("job_name must not contain path separators ('/' or '\\')")
    if ".." in name:
        raise ValueError("job_name must not contain '..'")
    if name.startswith("."):
        raise ValueError("job_name must not start with '.'")
    if not FILE_JOB_NAME_PATTERN.fullmatch(name):
        raise ValueError(
            "job_name contains invalid characters "
            "(must start with a letter or digit; allowed: letters, digits, "
            "spaces, and . _ - : ( ) +)"
        )
    return name


class _JenkinsParamsMixin(BaseModel):
    """Shared Jenkins connection and polling fields."""

    @field_validator("job_name", mode="before", check_fields=False)
    @classmethod
    def _strip_job_name(cls, v: str | None) -> str | None:
        if v is not None:
            if not isinstance(v, str):
                return v
            v = v.strip()
            if not v:
                raise ValueError("job_name cannot be blank")
        return v

    wait_for_completion: bool = Field(
        default=True,
        description="Wait for Jenkins job to complete before analyzing",
    )
    poll_interval_minutes: Annotated[int, Field(gt=0)] = Field(
        default=2,
        description="Minutes between Jenkins status polls when waiting",
    )
    max_wait_minutes: Annotated[int, Field(ge=0)] = Field(
        default=0,
        description="Maximum minutes to wait for job completion (0 = no limit)",
    )
    jenkins_url: str | None = Field(
        default=None,
        description="Jenkins server URL (overrides JENKINS_URL env var)",
    )
    jenkins_user: str | None = Field(
        default=None,
        description="Jenkins username (overrides JENKINS_USER env var)",
    )
    jenkins_password: str | None = Field(
        default=None,
        description="Jenkins password or API token (overrides JENKINS_PASSWORD env var)",
        json_schema_extra={"format": "password"},
    )
    jenkins_ssl_verify: bool | None = Field(
        default=None,
        description="Jenkins SSL verification (overrides JENKINS_SSL_VERIFY env var)",
    )
    jenkins_timeout: Annotated[int, Field(gt=0)] | None = Field(
        default=None,
        description="Jenkins API request timeout in seconds (overrides JENKINS_TIMEOUT env var)",
    )
    jenkins_artifacts_max_size_mb: (
        Annotated[int, Field(gt=0, le=JENKINS_ARTIFACTS_MAX_SIZE_MB_MAX)] | None
    ) = Field(
        default=None,
        description=(
            "Maximum Jenkins artifacts size in MB "
            f"(1–{JENKINS_ARTIFACTS_MAX_SIZE_MB_MAX}; capped at the server "
            "JENKINS_ARTIFACTS_MAX_SIZE_MB limit)"
        ),
    )
    get_job_artifacts: bool | None = Field(
        default=None,
        description="Download all build artifacts for AI context (default: true, overrides GET_JOB_ARTIFACTS env var)",
    )

    @field_validator("jenkins_artifacts_max_size_mb", mode="before")
    @classmethod
    def _clamp_stored_jenkins_artifacts_max_size_mb(
        cls, v: object, info: ValidationInfo
    ) -> object:
        """Degrade legacy stored values above the ceiling on replay instead of raising."""
        if not _is_stored_replay(info) or v is None or isinstance(v, bool):
            return v
        try:
            number = int(v) if isinstance(v, int) else int(str(v).strip())
        except TypeError, ValueError:
            return None
        if number <= 0:
            return None
        return min(number, JENKINS_ARTIFACTS_MAX_SIZE_MB_MAX)

    @field_validator("jenkins_url", mode="after")
    @classmethod
    def _validate_jenkins_url_field(
        cls, v: str | None, info: ValidationInfo
    ) -> str | None:
        if _is_stored_replay(info):
            return v
        return validate_http_url(v, field_name="jenkins_url")


class _NameTagsMixin(BaseModel):
    """Shared name and tags fields with tag normalization."""

    name: str | None = Field(
        default=None,
        max_length=500,
        description="Custom display name for this analysis job (overrides auto-generated name)",
    )
    tags: list[str] = Field(
        default_factory=list,
        description="User tags for categorization (e.g. 'regression', 'flaky')",
    )

    @field_validator("tags", mode="before")
    @classmethod
    def _normalize_tags(cls, v: list[Any]) -> list[str]:
        return _normalize_tags_list(v)


class AnalyzeRequest(_JenkinsParamsMixin, _NameTagsMixin, BaseAnalysisRequest):
    """Request payload for analysis endpoint."""

    job_name: str = Field(
        description="Jenkins job name (can include folders like 'folder/job-name')"
    )
    build_number: int = Field(description="Build number to analyze")


class BaseTestEntry(BaseModel):
    """A single test entry (passed, skipped, or failed)."""

    test_name: str = Field(
        max_length=2000,
        description="Fully qualified test name (className.methodName)",
    )
    duration: float = Field(default=0.0, ge=0, description="Test duration in seconds")
    status: str = Field(
        max_length=50, description="Normalized test status (passed, skipped, failed)"
    )


class FailedTest(BaseTestEntry):
    """A single test failure extracted from Jenkins test report."""

    test_name: str = Field(
        description="Fully qualified test name (className.methodName)"
    )
    error_message: str = Field(default="", description="Error details/message")
    stack_trace: str = Field(default="", description="Full stack trace if available")
    status: str = Field(
        default="FAILED", description="Test status (FAILED, REGRESSION, etc.)"
    )


class JiraMatch(BaseModel):
    """A Jira issue that potentially matches a product bug."""

    key: str = Field(description="Jira issue key (e.g., PROJ-123)")
    summary: str = Field(description="Issue summary/title")
    status: str = Field(
        default="", description="Issue status (e.g., Open, In Progress)"
    )
    priority: str = Field(default="", description="Issue priority (e.g., High, Medium)")
    url: str = Field(default="", description="Full URL to the Jira issue")
    score: float = Field(default=0.0, description="Relevance score (0.0-1.0)")


class ProductBugReport(BaseModel):
    """Structured product bug report from AI analysis."""

    title: str = Field(default="", description="Concise bug title")
    severity: str = Field(
        default="", description="Bug severity: critical/high/medium/low"
    )
    component: str = Field(default="", description="Affected component")
    description: str = Field(default="", description="What product behavior is broken")
    evidence: str = Field(default="", description="Relevant log snippets")
    jira_search_keywords: list[str] = Field(
        default_factory=list,
        description=(
            "AI-suggested keywords for finding an already-filed duplicate. "
            "Tracker-neutral terms used by both the Jira and the GitHub search."
        ),
    )
    jira_matches: list[JiraMatch] = Field(
        default_factory=list,
        description="Matched Jira issues (populated in post-processing)",
    )
    github_matches: list[SimilarIssue] = Field(
        default_factory=list,
        description=(
            "Matched GitHub issues already filed for this bug (populated in "
            "post-processing) — the duplicate question, distinct from "
            "CodeFix.tests_repo_matches"
        ),
    )


class CodeFix(BaseModel):
    """Structured code fix suggestion from AI analysis."""

    file: str = Field(default="", description="File path to fix")
    line: str = Field(default="", description="Line number")
    change: str = Field(default="", description="Specific code change")
    original_code: str | None = Field(
        default=None,
        description="Optional complete original file content for diff/editor display (raw string, no markdown)",
    )
    suggested_code: str | None = Field(
        default=None,
        description="Complete replacement file content after applying the suggested fix (raw string, no markdown)",
    )
    tests_repo_search_keywords: list[str] = Field(
        default_factory=list,
        description="AI-suggested keywords for searching related issues in the tests repository",
    )
    tests_repo_matches: list[SimilarIssue] = Field(
        default_factory=list,
        description="Matched issues from the tests repository (populated in post-processing)",
    )

    @field_validator("tests_repo_search_keywords")
    @classmethod
    def _normalize_tests_repo_search_keywords(cls, v: list[str]) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for item in v:
            stripped = item.strip()
            if stripped and stripped not in seen:
                seen.add(stripped)
                result.append(stripped)
        return result


ANALYSIS_PLACEHOLDER = "Analysis failed; check server logs for details"


class AnalysisDetail(BaseModel):
    """Structured AI analysis broken into sections."""

    classification: str = Field(
        default="", description="Root cause: CODE ISSUE, PRODUCT BUG, or INFRASTRUCTURE"
    )
    pattern: str = Field(
        default="",
        description="Failure pattern: NEW, REGRESSION, FLAKY, INTERMITTENT, KNOWN_BUG, or PERSISTENT",
    )
    affected_tests: list[str] = Field(
        default_factory=list, description="List of affected test names"
    )
    details: str = Field(default="", description="Detailed analysis text")
    artifacts_evidence: str = Field(
        default="",
        description=(
            "Evidence from build artifacts supporting the analysis: verbatim text "
            "lines and/or image observations from read (not a vague summary)"
        ),
    )
    code_fix: CodeFix | bool | None = Field(
        default=False, description="Code fix (if CODE ISSUE)"
    )
    product_bug_report: ProductBugReport | bool | None = Field(
        default=False, description="Bug report (if PRODUCT BUG)"
    )
    placeholder: bool = Field(
        default=False,
        description=(
            "True only on the sentinel rootcoz writes when a failure group could not be "
            "analyzed; never set from AI output"
        ),
    )

    @model_validator(mode="after")
    def check_mutual_exclusivity(self) -> AnalysisDetail:
        if self.code_fix and self.product_bug_report:
            raise ValueError("code_fix and product_bug_report are mutually exclusive")
        return self

    @model_serializer(mode="wrap")
    def _exclude_falsy_optionals(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        d = handler(self)
        if not d.get("code_fix"):
            d.pop("code_fix", None)
        if not d.get("product_bug_report"):
            d.pop("product_bug_report", None)
        if not d.get("placeholder"):
            d.pop("placeholder", None)
        return d


class PeerRound(BaseModel):
    """One participant's contribution in a single debate round."""

    round: int  # Debate round number (1-indexed)
    ai_provider: str
    ai_model: str
    role: Literal["orchestrator", "peer"]
    classification: str
    pattern: str = ""
    details: str
    agrees_with_orchestrator: bool | None = (
        None  # None = failed/excluded from consensus
    )
    # Sanitized failure cause when this participant contributed no usable review
    # (``agrees_with_orchestrator`` is None). Legacy rows deserialize as None.
    error: str | None = None
    # Sanitized transient mid-turn warning for a turn that still produced a usable
    # review (the sidecar recorded an error alongside a completed answer).
    warning: str | None = None
    token_usage: TokenUsageEntry | None = None


class PeerDebate(BaseModel):
    """Full debate trail for a peer-analyzed failure group."""

    debate_id: str = Field(
        default_factory=_uuid_str,
        description=(
            "Identifies one debate execution. Shared by every failure that received "
            "the same debate, and new on re-analysis, so consumers can tell two "
            "independent debates apart even when their content is identical."
        ),
    )
    consensus_reached: bool
    rounds_used: int
    max_rounds: int
    ai_configs: list[AiConfigEntry]
    rounds: list[PeerRound]


class FailureAnalysis(BaseModel):
    """Analysis result for a single test failure."""

    id: str = Field(
        default_factory=_uuid_str,
        description="Stable UUID for referencing this failure",
    )
    test_name: str = Field(description="Name of the failed test")
    error: str = Field(
        description=(
            "Error message or exception, exactly as the failure carried it -- "
            "it is a signature input. Use :attr:`display_error` for a "
            "human-readable value; a trace-only failure stores an empty "
            "message here, and putting the trace in its place would change the "
            "signatures computed from it."
        )
    )
    stack_trace: str = Field(
        default="",
        description=(
            "Stack trace text. Persisted alongside 'error' because both feed "
            "error_signature: 'error' alone is not enough -- a signature built "
            "with an empty trace differs from one built with the real trace."
        ),
    )
    analysis: AnalysisDetail = Field(description="Structured AI analysis output")
    analysis_error: str = Field(
        default="",
        description=(
            "Explanatory text for why this failure has no real analysis (e.g. "
            "the AI returned no usable classification). It is not what marks a "
            "row incomplete -- that is an empty effective classification, so a "
            "reviewer override still completes the row."
        ),
    )
    error_signature: str = Field(
        default="",
        description=(
            "Anchor signature: SHA-256 of error + stack trace under the frozen "
            "pre-v2 normalization rules. Written once and never rewritten, so a "
            "failure keeps matching its own history from before those rules "
            "changed."
        ),
    )
    error_signature_v2: str = Field(
        default="",
        description=(
            "Current-rules signature: same inputs, current normalization rules "
            "(HTTP header noise, pointer/hex tokens). Empty on rows stored "
            "before the v2 rules existed; resolve with "
            "rootcoz.storage.resolve_signature rather than comparing it."
        ),
    )
    peer_debate: PeerDebate | None = Field(
        default=None,
        description="Peer debate trail (present only when peer analysis was used)",
    )
    token_usage: TokenUsageSummary | None = Field(
        default=None,
        description="Primary AI usage for this failure's signature; shared by group members",
    )

    @property
    def display_error(self) -> str:
        """Return the text to show for this failure.

        The trace stands in for the message when the source reported no message
        at all (some CI formats carry only a trace). Never stored back into
        :attr:`error`, which is a signature input.
        """
        return self.error or self.stack_trace

    @field_validator("analysis", mode="before")
    @classmethod
    def _coerce_legacy_analysis(cls, v: object) -> object:
        """Accept legacy string format for backward compatibility.

        Data stored before the AnalysisDetail model was introduced has the
        analysis field as a plain string.  Wrap it in a dict so Pydantic can
        construct an AnalysisDetail with the text in the ``details`` field.
        """
        if isinstance(v, str):
            return {"details": v}
        return v


def is_failed_analysis(failure: FailureAnalysis) -> bool:
    """Identify a group whose analysis is missing, not merely unclassified.

    Two shapes mean the same thing: the ``_failed_group_analyses`` placeholder
    (a provider error, flagged by ``AnalysisDetail.placeholder``) and a row
    carrying ``analysis_error`` (our own answer was unclassified, e.g. a peer
    group no peer could classify). Without the second, such a group looked like a
    completed analysis and the whole job was reported as analysed.

    Neither disjunct reads ``details``: the producing site says it with the typed
    ``placeholder`` flag instead, so a sentence in ``details`` never decides this.
    """
    if failure.analysis.classification:
        return False
    return bool(failure.analysis_error) or failure.analysis.placeholder


class ChildJobAnalysis(BaseModel):
    """Analysis result for a failed child job in a pipeline."""

    id: str = Field(
        default_factory=_uuid_str,
        description="Stable UUID for referencing this child job analysis",
    )
    job_name: str = Field(description="Name of the child job")
    build_number: int = Field(description="Build number of the child job")
    build_url: str | None = Field(
        default=None, description="URL of the child job build"
    )
    jenkins_url: str | None = Field(
        default=None,
        description="Deprecated alias for build_url",
        json_schema_extra={"deprecated": True},
    )
    summary: str | None = Field(
        default=None, description="Summary of the child job failure analysis"
    )
    failures: list[FailureAnalysis] = Field(
        default_factory=list, description="List of analyzed failures in child job"
    )
    failed_children: list[ChildJobAnalysis] = Field(
        default_factory=list, description="Nested failed child jobs"
    )
    note: str | None = Field(
        default=None, description="Additional notes (e.g., max depth reached)"
    )
    all_groups_failed: bool = Field(
        default=False, description="Every attempted AI group for this child failed"
    )
    passed_count: int = Field(default=0, description="Number of passed tests")
    skipped_count: int = Field(default=0, description="Number of skipped tests")
    failed_count: int = Field(default=0, description="Number of failed tests")

    @model_validator(mode="after")
    def _sync_build_url_aliases(self) -> ChildJobAnalysis:
        build_url, jenkins_url = _apply_build_url_aliases(
            self.build_url, self.jenkins_url
        )
        if build_url:
            build_url = strip_url_userinfo(build_url)
        if jenkins_url:
            jenkins_url = strip_url_userinfo(jenkins_url)
        self.build_url, self.jenkins_url = build_url, jenkins_url
        return self


class TokenUsageEntry(BaseModel):
    """Token usage for a single AI call."""

    provider: str = ""
    model: str = ""
    call_type: str = ""
    error_signature: str = ""
    success: bool | None = None
    cost_partial: bool = False
    credential_source: str = "unknown"
    thinking_level: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float | None = None
    duration_ms: int | None = None


class TokenUsageSummary(BaseModel):
    """Aggregated token usage for an entire analysis job."""

    cost_partial: bool = Field(
        default=False,
        description=(
            "True when the recorded cost is a lower bound because a turn "
            "reported no cost (model without a catalog price)."
        ),
    )

    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cache_read_tokens: int = 0
    total_cache_write_tokens: int = 0
    total_tokens: int = 0
    total_cost_usd: float | None = None
    total_duration_ms: int = 0
    total_calls: int = 0
    credential_source: str = "unknown"
    calls: list[TokenUsageEntry] = Field(default_factory=list)


class AnalysisResult(BaseModel):
    """Complete analysis result for a CI job."""

    job_id: str = Field(description="Unique identifier for the analysis job")
    job_name: str = Field(default="", description="CI job name")
    display_name: str = Field(
        default="",
        description="Human-readable display name (defaults to job_name when unset)",
    )
    build_number: int = Field(default=0, description="CI build number")
    build_id: str = Field(
        default="",
        description="Prow build ID as numeric string (exceeds JS MAX_SAFE_INTEGER)",
    )
    build_url: HttpUrl | None = Field(
        default=None,
        description="URL of the analyzed CI build",
    )
    jenkins_url: HttpUrl | None = Field(
        default=None,
        description="Deprecated alias for build_url",
        json_schema_extra={"deprecated": True},
    )
    status: Literal[
        "pending", "waiting", "running", "completed", "failed", "aborted"
    ] = Field(description="Current status of the analysis")
    summary: str = Field(description="Summary of the analysis findings")
    ai_provider: str = Field(default="", description="AI provider used for analysis")
    ai_model: str = Field(default="", description="AI model used for analysis")
    ai_thinking_level: str = Field(
        default="", description="Effective AI thinking level used for analysis"
    )
    failures: list[FailureAnalysis] = Field(
        default_factory=list, description="List of analyzed failures"
    )
    child_job_analyses: list[ChildJobAnalysis] = Field(
        default_factory=list,
        description="Analyses of failed child jobs in pipeline",
    )
    token_usage: TokenUsageSummary | None = Field(
        default=None,
        description="Aggregated token usage across all AI calls in this analysis",
    )
    passed_count: int = Field(default=0, description="Number of passed tests")
    skipped_count: int = Field(default=0, description="Number of skipped tests")
    failed_count: int = Field(default=0, description="Number of failed tests")
    cross_failure_patterns: list[CrossFailurePattern] = Field(
        default_factory=list,
        description="Patterns detected across multiple failure groups",
    )

    @model_validator(mode="after")
    def _sync_build_url_aliases(self) -> AnalysisResult:
        self.build_url, self.jenkins_url = _apply_build_url_aliases(
            self.build_url, self.jenkins_url
        )
        return self


class JobStatus(BaseModel):
    """Status information for a queued analysis job."""

    job_id: str = Field(description="Unique identifier for the analysis job")
    status: Literal[
        "pending", "waiting", "running", "completed", "failed", "aborted"
    ] = Field(description="Current status of the analysis")
    created_at: datetime = Field(description="Timestamp when the job was created")


class UnifiedAnalyzeRequest(_JenkinsParamsMixin, _NameTagsMixin, BaseAnalysisRequest):
    """Unified request payload for all analysis types."""

    type: Literal["jenkins", "file", "raw", "prow"] = Field(
        description="Analysis type: jenkins (CI job), file (JUnit XML), raw (failure list), or prow (Prow CI job)"
    )

    # Jenkins/file/raw job name (required for type="jenkins", optional for type="file" or "raw")
    job_name: str | None = Field(
        default=None,
        description=(
            "Job name (required for type=jenkins; optional for type=file, "
            "overrides JUnit <testsuite name>; optional for type=raw, "
            "falling back to name or raw-analysis-<id> when omitted)"
        ),
    )
    build_number: int | None = Field(
        default=None,
        description=(
            "Build number to analyze (required for type=jenkins; "
            "optional positive integer for type=file or type=raw)"
        ),
    )
    build_url: str | None = Field(
        default=None,
        description=(
            "Optional CI build URL (http:// or https://; "
            "supported for type=file and type=raw)"
        ),
    )

    # File-specific fields (required when type="file")
    raw_xml: Annotated[str, Field(max_length=50_000_000)] | None = Field(
        default=None,
        description="Raw JUnit XML content (required for type=file)",
    )

    # Raw-specific fields (required when type="raw")
    failures: list[FailedTest] | None = Field(
        default=None,
        description="Raw test failures to analyze (required for type=raw)",
    )
    # Passed/skipped tests (optional for type="raw", rejected for other types)
    passed_tests: list[BaseTestEntry] | None = Field(
        default=None,
        description="Passed test entries (only for type=raw)",
    )
    skipped_tests: list[BaseTestEntry] | None = Field(
        default=None,
        description="Skipped test entries (only for type=raw)",
    )

    # Prow-specific fields (required when type="prow")
    prow_job_name: str | None = Field(
        default=None,
        description="Prow job name (required for type=prow)",
    )
    build_id: str | None = Field(
        default=None,
        description="Prow build ID, numeric string (required for type=prow)",
    )
    prow_url: str = Field(
        default="",
        description=(
            "Prow Deck URL (overrides PROW_URL env var / Server Settings default)"
        ),
    )
    gcs_bucket: str = Field(
        default="",
        description=(
            "GCS bucket for Prow artifacts (overrides GCS_BUCKET env var / "
            "Server Settings default)"
        ),
    )
    gcs_prefix: str = Field(
        default="",
        description=(
            "GCS object prefix for the build (e.g. 'logs/job/build' or 'pr-logs/pull/org_repo/pr/job/build'). "
            "When empty, auto-resolves via prowjob.json or pr-logs/directory pointer."
        ),
    )

    @field_validator("prow_job_name", mode="before")
    @classmethod
    def _validate_prow_job_name(cls, v: str | None) -> str | None:
        if v is None:
            return v
        return validate_prow_job_name(v)

    @field_validator("build_id", mode="before")
    @classmethod
    def _validate_build_id(cls, v: str | None) -> str | None:
        if v is None:
            return v
        return validate_prow_build_id(v)

    @field_validator("gcs_bucket", mode="before")
    @classmethod
    def _validate_gcs_bucket(cls, v: object) -> str:
        return normalize_gcs_bucket(v)

    @field_validator("gcs_prefix", mode="before")
    @classmethod
    def _validate_gcs_prefix(cls, v: object) -> str:
        return normalize_gcs_prefix(v)

    @field_validator("build_number", mode="before")
    @classmethod
    def _reject_bool_build_number(cls, v: object, info: ValidationInfo) -> object:
        if isinstance(v, bool):
            if _is_stored_replay(info):
                return None
            raise ValueError("build_number must be an integer")
        return v

    @field_validator("build_url", mode="before")
    @classmethod
    def _validate_build_url(cls, v: object, info: ValidationInfo) -> object:
        # Never echo raw input in errors; /analyze, /submit, and
        # _mask_pydantic_error also redact rejected build_url values.
        if v is None:
            return None
        if _is_stored_replay(info):
            if not isinstance(v, str):
                return None
            cleaned = sanitize_http_href(strip_url_credentials(v))
            if not cleaned or len(cleaned) > MAX_BUILD_URL_LENGTH:
                return None
            return cleaned
        if not isinstance(v, str):
            return v
        return normalize_build_url(v, field_name="build_url")

    @field_validator("prow_url", mode="before")
    @classmethod
    def _validate_prow_url(cls, v: object, info: ValidationInfo) -> str:
        if _is_stored_replay(info):
            return str(v or "").strip()
        return normalize_prow_url(v)

    @model_validator(mode="after")
    def _validate_by_type(self, info: ValidationInfo) -> UnifiedAnalyzeRequest:
        """Validate required fields based on analysis type."""
        stored_replay = _is_stored_replay(info)
        if self.type == "jenkins":
            if not self.job_name:
                raise ValueError("job_name is required for type=jenkins")
            if self.build_number is None:
                raise ValueError("build_number is required for type=jenkins")
            if self.build_url and not stored_replay:
                raise ValueError(
                    "build_url is only supported for type=file and type=raw "
                    "(derived automatically for type=jenkins)"
                )
            if self.passed_tests is not None or self.skipped_tests is not None:
                raise ValueError(
                    "passed_tests/skipped_tests cannot be provided for type=jenkins "
                    "(extracted from source automatically)"
                )
        elif self.type == "file":
            if not self.raw_xml:
                raise ValueError("raw_xml is required for type=file")
            if self.job_name is not None and not stored_replay:
                self.job_name = validate_file_job_name(self.job_name)
            if self.build_number is not None and (
                self.build_number <= 0 or self.build_number > MAX_SAFE_BUILD_NUMBER
            ):
                if stored_replay:
                    self.build_number = None
                else:
                    raise ValueError(
                        f"build_number must be between 1 and {MAX_SAFE_BUILD_NUMBER}"
                    )
            if self.failures is not None:
                raise ValueError(
                    "failures cannot be provided for type=file (use type=raw)"
                )
            if self.passed_tests is not None or self.skipped_tests is not None:
                raise ValueError(
                    "passed_tests/skipped_tests cannot be provided for type=file "
                    "(extracted from source automatically)"
                )
        elif self.type == "raw":
            if self.job_name is not None and not stored_replay:
                self.job_name = validate_file_job_name(self.job_name)
            if self.build_number is not None and (
                self.build_number <= 0 or self.build_number > MAX_SAFE_BUILD_NUMBER
            ):
                if stored_replay:
                    self.build_number = None
                else:
                    raise ValueError(
                        f"build_number must be between 1 and {MAX_SAFE_BUILD_NUMBER}"
                    )
            has_failures = bool(self.failures)
            has_passed = bool(self.passed_tests)
            has_skipped = bool(self.skipped_tests)
            if not (has_failures or has_passed or has_skipped):
                raise ValueError(
                    "At least one test list (failures, passed_tests, or skipped_tests) "
                    "must be provided for type=raw"
                )
            if self.raw_xml is not None:
                raise ValueError(
                    "raw_xml cannot be provided for type=raw (use type=file)"
                )
        elif self.type == "prow":
            if not self.prow_job_name:
                raise ValueError("prow_job_name is required for type=prow")
            if not self.build_id:
                raise ValueError("build_id is required for type=prow")
            if self.build_url and not stored_replay:
                raise ValueError(
                    "build_url is only supported for type=file and type=raw "
                    "(derived automatically for type=prow)"
                )
            if self.passed_tests is not None or self.skipped_tests is not None:
                raise ValueError(
                    "passed_tests/skipped_tests cannot be provided for type=prow "
                    "(extracted from source automatically)"
                )
            if self.gcs_prefix:
                validate_gcs_prefix_suffix(
                    self.gcs_prefix, self.prow_job_name, self.build_id
                )
        return self


class ReAnalyzeRequest(_JenkinsParamsMixin, _NameTagsMixin, BaseAnalysisRequest):
    """Override fields for ``POST /re-analyze/{job_id}``."""


class CrossFailurePattern(BaseModel):
    """A pattern detected across multiple failure groups in the same job."""

    pattern: str = Field(description="Description of the cross-failure pattern")
    affected_tests: list[str] = Field(
        default_factory=list, description="Test names exhibiting this pattern"
    )
    suggested_root_cause: str = Field(
        default="", description="Suggested root cause for the pattern"
    )


class FailureAnalysisResult(BaseModel):
    """Analysis result for direct failure analysis (no Jenkins context)."""

    job_id: str = Field(description="Unique identifier for the analysis job")
    status: Literal["completed", "failed"] = Field(description="Analysis status")
    summary: str = Field(description="Summary of the analysis findings")
    ai_provider: str = Field(default="", description="AI provider used")
    ai_model: str = Field(default="", description="AI model used")
    ai_thinking_level: str = Field(
        default="", description="Effective AI thinking level used"
    )
    failures: list[FailureAnalysis] = Field(
        default_factory=list, description="Analyzed failures"
    )
    enriched_xml: str | None = Field(
        default=None,
        description=(
            "Enriched JUnit XML with analysis results (only when raw_xml was "
            "provided in request); a document above the 1,048,576-character "
            "inline limit is not stored, and GET /results/{job_id} reports "
            "enriched_xml: null with enriched_xml_omitted (characters, limit)."
        ),
    )
    token_usage: TokenUsageSummary | None = Field(
        default=None, description="Token usage summary for this analysis"
    )
    passed_count: int = Field(default=0, description="Number of passed tests")
    skipped_count: int = Field(default=0, description="Number of skipped tests")
    failed_count: int = Field(default=0, description="Number of failed tests")
    analysis_state: Literal["submitted", "analyzed"] = Field(
        default="analyzed",
        description="Whether AI analysis has run (analyzed) or only CI ingest (submitted)",
    )
    cross_failure_patterns: list[CrossFailurePattern] = Field(
        default_factory=list,
        description="Patterns detected across multiple failure groups",
    )


class _ChildJobFieldsValidator(BaseModel):
    """Mixin providing child_job_name + child_build_number cross-validation.

    child_build_number uses 0 as a wildcard meaning "not specified".
    Negative values are rejected.
    """

    child_job_name: str = Field(default="", max_length=500)
    child_build_number: Annotated[int, Field(ge=0)] = 0

    @model_validator(mode="after")
    def validate_child_fields(self) -> Self:
        if not self.child_job_name and self.child_build_number > 0:
            raise ValueError(
                "child_job_name is required when child_build_number is set"
            )
        return self


class AddCommentRequest(_ChildJobFieldsValidator):
    """Request body for adding a comment to a test failure."""

    test_name: str
    comment: str
    # NOTE: error_signature is NOT sent by the browser.
    # It is read server-side from the pre-computed FailureAnalysis.error_signature
    # stored in the result data (computed during analysis when stack traces are available).


class SetReviewedRequest(_ChildJobFieldsValidator):
    """Request body for toggling the reviewed state of a test failure."""

    # Unbounded like the stored failure name (``FailureAnalysis.test_name``): a
    # cap here would make an already-stored name permanently unreviewable.
    test_name: str
    reviewed: bool


class CommentResponse(BaseModel):
    """A single comment entry."""

    id: int
    job_id: str
    test_name: str
    child_job_name: str = ""
    child_build_number: int = 0
    comment: str
    username: str = ""
    created_at: str


class ReviewState(BaseModel):
    """Reviewed state for a single failure."""

    reviewed: bool
    updated_at: str


class CommentsAndReviewsResponse(BaseModel):
    """Combined response for all comments and review states for a job."""

    comments: list[CommentResponse]
    reviews: dict[str, ReviewState]


class ReviewStatusResponse(BaseModel):
    """Lightweight review summary for dashboard cards."""

    total_failures: int
    reviewed_count: int
    comment_count: int


class _TrackerChoiceMixin(BaseModel):
    """Shared tracker destination/choice fields for issue preview/create requests."""

    jira_project_key: str = Field(
        default="", description="Override Jira project key for bug creation"
    )
    jira_security_level: str = Field(
        default="", description="Jira security level name for restricted issues"
    )
    gitlab_repo_url: str = Field(
        default="",
        description="Override GitLab repository URL for issue preview/creation",
    )

    @field_validator("jira_project_key", "jira_security_level", "gitlab_repo_url")
    @classmethod
    def _strip_tracker_overrides(cls, v: str) -> str:
        return v.strip() if isinstance(v, str) else v


# NOTE: Preview/create request models intentionally do NOT inherit
# BaseAnalysisRequest. Their bodies carry CHOICES ONLY — the issue text and
# the tracker destination (Jira project/security level/issue type). The
# tracker credential is always the caller's stored account token, resolved by
# the server when the request is handled; a body token is ignored, and a
# deployment credential is never reachable from these paths. Analysis
# overrides remain out of scope.
class PreviewIssueRequest(_ChildJobFieldsValidator, _TrackerChoiceMixin):
    """Request body for previewing a GitHub issue or Jira bug."""

    test_name: str
    include_links: bool = False
    ai_provider: str = Field(
        default="", description="AI provider for content generation"
    )
    ai_model: str = Field(default="", description="AI model for content generation")
    issue_prompt: str = Field(
        default="",
        description="Additional AI instructions for issue generation",
    )


def _require_issue_title(v: str) -> str:
    if not v.strip():
        raise ValueError("title must not be empty")
    return v


def _default_issue_type(v: str) -> str:
    stripped = v.strip()
    return stripped if stripped else "Bug"


#: Issue-creation text rules, shared by every body that files an issue.
IssueTitle = Annotated[str, AfterValidator(_require_issue_title)]
IssueTypeName = Annotated[str, AfterValidator(_default_issue_type)]


class IssueAttachmentUpload(BaseModel):
    """Evidence supplied explicitly by the caller."""

    model_config = {"extra": "forbid"}
    filename: str
    data_b64: str


class IssueAttachmentFileSummary(BaseModel):
    """Delivery state with a fixed reason code."""

    filename: str
    id: str
    delivery: Literal[
        "hosted", "native_and_hosted", "fallback_only", "native_outcome_unknown"
    ]
    reason: str = ""


class IssueAttachmentSummary(BaseModel):
    """Counts and per-file delivery outcomes."""

    count: int
    types: list[str]
    native_attached: int
    linked: int
    failed_count: int
    files: list[IssueAttachmentFileSummary]


class CreateIssueRequest(_ChildJobFieldsValidator, _TrackerChoiceMixin):
    """Request body for creating a GitHub issue or Jira bug."""

    test_name: str
    title: IssueTitle
    body: str
    attachments: list[IssueAttachmentUpload] = Field(default_factory=list)
    jira_issue_type: IssueTypeName = Field(
        default="Bug", description="Jira issue type name (e.g. Bug, Story, Task)"
    )


#: ``owner/name`` shape of a GitHub repository slug (never a URL). GitHub allows
#: ``[A-Za-z0-9._-]`` in each half, an owner starts with a letter or digit, and
#: neither half may be a dot path (``.`` or ``..``, which a checkout would treat
#: as a directory) nor start with ``-``; an owner is at most 39 characters while
#: a repository name is at most 100.
_REPO_SLUG_RE = re.compile(
    # Owner: GitHub caps it at 39 characters, and it starts with a letter or digit.
    r"[A-Za-z0-9][A-Za-z0-9._-]{0,38}/"
    # Name: at most 100, no leading '-', and not a dot path ('.' / '..'), which a
    # checkout reads as a directory rather than a repository.
    r"(?!-)(?!\.{1,2}\Z)[A-Za-z0-9._-]{1,100}"
)

_REPO_SLUG_ERROR = (
    "repo must be a bare 'owner/name' GitHub repository (for example "
    "'org/repo') — pass the slug, not a URL and not a repository name alone"
)


def _validate_repo_slug(v: str) -> str:
    """Accept an empty value (the run's test repo) or a bare ``owner/name``.

    Applied by the chat-issue endpoints, which answer a malformed value with a
    400 whose detail the chat model relays to the user.
    """
    slug = v.strip() if isinstance(v, str) else v
    if slug and not _REPO_SLUG_RE.fullmatch(slug):
        raise ValueError(_REPO_SLUG_ERROR)
    return slug


class ChatIssueProposeRequest(BaseModel):
    """Request body for drafting a chat issue the user has to approve.

    Nothing is filed here: the server keeps the scrubbed title and body as a
    single-use draft and returns the id and confirmation code the create call
    must present. ``repo`` is the draft's target repository, so the preview
    shows where it would file.

    Every destination field (``repo``, ``job_id``, the Jira overrides) is bound
    into the draft — as the value it RESOLVES to, not as sent — because a
    confirmation id approves this text for THIS destination.

    ``conversation`` is the chat the draft belongs to, and the chat tools inject
    it server-side (a job's id, or the admin chat's); the model cannot set it,
    and an empty value means a direct, non-chat caller (the CLI), which confirms
    with the code itself.
    """

    target: Literal["github", "gitlab", "jira"]
    title: IssueTitle
    body: str
    repo: str = ""
    job_id: str = ""
    attachments: list[IssueAttachmentUpload] = Field(default_factory=list)
    conversation: str = ""
    jira_project_key: str = ""
    jira_security_level: str = ""
    jira_issue_type: IssueTypeName = "Bug"

    @field_validator(
        "repo",
        "job_id",
        "conversation",
        "jira_project_key",
        "jira_security_level",
    )
    @classmethod
    def _strip_destination(cls, v: str) -> str:
        return v.strip() if isinstance(v, str) else v


class ChatIssueRequest(BaseModel):
    """Request body for opening a tracker issue from a chat conversation.

    No credentials and no ``test_name``: there is no failure to name, and the
    credential is the caller's saved account token — never the request's.
    ``confirmation_id`` is the id of a draft the user approved and
    ``confirmation_code`` is the code its preview showed (see
    ``POST /api/chat-issue/propose``); a missing, unknown or unconfirmed pair
    files nothing.

    ``repo`` is a bare ``owner/name`` GitHub slug or a GitLab project
    slug/URL, empty for the run's test repo; ``job_id`` is the run that bounds
    which repos a non-admin may name.
    """

    target: Literal["github", "gitlab", "jira"]
    title: IssueTitle
    body: str
    repo: str = ""
    job_id: str = ""
    attachments: list[IssueAttachmentUpload] = Field(default_factory=list)
    confirmation_id: str = ""
    confirmation_code: str = ""
    jira_project_key: str = ""
    jira_security_level: str = ""
    jira_issue_type: IssueTypeName = "Bug"

    @field_validator(
        "jira_project_key",
        "jira_security_level",
        "confirmation_id",
        "confirmation_code",
        "job_id",
        "repo",
    )
    @classmethod
    def _strip_overrides(cls, v: str) -> str:
        return v.strip() if isinstance(v, str) else v


MAX_PR_FILES = 30
MAX_PR_FILE_BYTES = 512 * 1024
MAX_PR_EDITS_PER_FILE = 50


class PrFileHunk(BaseModel):
    """One unique exact-text replacement hunk inside a modified file."""

    old_text: str
    new_text: str

    @field_validator("old_text")
    @classmethod
    def _old_text_not_empty(cls, v: str) -> str:
        if not v:
            raise ValueError("old_text must not be empty")
        return v


class PrFileChange(BaseModel):
    """One file-level change in a proposed PR/MR."""

    path: str
    action: Literal["modify", "create", "delete"]
    hunks: list[PrFileHunk] = Field(
        default_factory=list, max_length=MAX_PR_EDITS_PER_FILE
    )
    content: str | None = None

    @model_validator(mode="after")
    def _validate_action_payload(self) -> Self:
        if self.action == "modify":
            if not self.hunks:
                raise ValueError("modify action requires at least one hunk")
            if self.content is not None:
                raise ValueError("modify action must use hunks, not full content")
        elif self.action == "create":
            if self.content is None:
                raise ValueError("create action requires content")
            if self.hunks:
                raise ValueError("create action must use content, not hunks")
        else:
            if self.hunks or self.content is not None:
                raise ValueError("delete action must not include hunks or content")
        return self


def _strip_optional_pr_str(value: str) -> str:
    if not isinstance(value, str):
        return value
    return sanitize_sidecar_placeholder(value).strip()


class _ChatPrBaseRequest(BaseModel):
    """Shared fields and validators for PR/MR propose and create requests."""

    target: Literal["github", "gitlab"]
    title: IssueTitle
    body: str
    head_branch: str
    base_branch: str = ""
    commit_message: str = ""
    repo: str = ""
    job_id: str = ""
    fork_repo_url: str = ""

    @field_validator("head_branch")
    @classmethod
    def _strip_head_branch(cls, v: str) -> str:
        return v.strip() if isinstance(v, str) else v

    @field_validator(
        "base_branch",
        "commit_message",
        "repo",
        "job_id",
        "fork_repo_url",
    )
    @classmethod
    def _strip_optional_fields(cls, v: str) -> str:
        return _strip_optional_pr_str(v)


class ChatPrProposeRequest(_ChatPrBaseRequest):
    """Request body for drafting a GitHub PR or GitLab MR for user approval."""

    conversation: str = ""
    draft: bool = True
    use_fork: bool = False
    changes: list[PrFileChange] = Field(min_length=1, max_length=MAX_PR_FILES)

    @field_validator("conversation")
    @classmethod
    def _strip_conversation(cls, v: str) -> str:
        return _strip_optional_pr_str(v)

    @field_validator("draft", mode="before")
    @classmethod
    def _coerce_draft_placeholder(cls, v: Any) -> Any:
        # Sidecar omits optional args as literal "{draft}"; match propose_pr default True.
        return True if is_sidecar_placeholder(v) else v

    @field_validator("use_fork", mode="before")
    @classmethod
    def _coerce_use_fork_placeholder(cls, v: Any) -> Any:
        return False if is_sidecar_placeholder(v) else v

    @field_validator("changes", mode="before")
    @classmethod
    def _parse_changes_json(cls, v: Any) -> Any:
        # Sidecar body_template only JSON-escapes string params; direct API callers pass a list.
        if not isinstance(v, str):
            return v
        if is_sidecar_placeholder(v):
            raise ValueError("changes is required")
        try:
            parsed = json.loads(v)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "changes must be a valid JSON array of file change objects"
            ) from exc
        if not isinstance(parsed, list):
            raise ValueError(  # noqa: TRY004
                "changes must be a JSON array of file change objects"
            )
        return parsed


class ChatPrCreateRequest(_ChatPrBaseRequest):
    """Request body for creating a confirmed GitHub PR or GitLab MR."""

    draft: bool | None = None
    use_fork: bool | None = None
    confirmation_id: str = ""
    confirmation_code: str = ""
    changes: list[PrFileChange] | None = Field(default=None, max_length=MAX_PR_FILES)

    @field_validator("confirmation_id", "confirmation_code")
    @classmethod
    def _strip_confirmation_fields(cls, v: str) -> str:
        return v.strip() if isinstance(v, str) else v

    @field_validator("draft", "use_fork", mode="before")
    @classmethod
    def _coerce_optional_bool_placeholders(cls, v: Any) -> Any:
        return None if is_sidecar_placeholder(v) else v


OverrideClassificationLiteral = Literal["CODE ISSUE", "PRODUCT BUG", "INFRASTRUCTURE"]
PatternLiteral = Literal[
    "NEW", "REGRESSION", "FLAKY", "INTERMITTENT", "KNOWN_BUG", "PERSISTENT"
]
# Legacy alias — kept for backward compatibility with existing data.
# New code should use PatternLiteral instead.
HistoryClassificationLiteral = Literal[
    "FLAKY", "REGRESSION", "INFRASTRUCTURE", "KNOWN_BUG", "INTERMITTENT"
]


class OverrideClassificationRequest(_ChildJobFieldsValidator):
    """Request body for overriding a failure's classification (root cause axis)."""

    test_name: str
    classification: OverrideClassificationLiteral


class OverridePatternRequest(_ChildJobFieldsValidator):
    """Request body for overriding a failure's pattern axis."""

    test_name: str
    pattern: PatternLiteral


class SimilarIssue(BaseModel):
    """A similar issue found during duplicate detection."""

    number: int | None = Field(default=None, description="Issue number (GitHub)")
    key: str = Field(default="", description="Issue key (Jira)")
    title: str = Field(default="", description="Issue title/summary")
    url: str = Field(default="", description="URL to the issue")
    status: str = Field(default="", description="Issue status")


class PreviewIssueResponse(BaseModel):
    """Response from preview-github-issue or preview-jira-bug."""

    title: str = Field(description="Generated issue title")
    body: str = Field(description="Generated issue body (markdown)")
    similar_issues: list[SimilarIssue] = Field(
        default_factory=list,
        description="Similar existing issues found",
    )


class CreateIssueResponse(BaseModel):
    """Response from create-github-issue or create-jira-bug."""

    attachments: IssueAttachmentSummary | None = None

    url: str = Field(description="URL to the created issue")
    key: str = Field(default="", description="Issue key (e.g., PROJ-123 for Jira)")
    number: int = Field(default=0, description="Issue number (GitHub)")
    title: str = Field(description="Issue title as created")
    comment_id: int = Field(
        default=0,
        description="ID of the auto-created comment linking to the issue",
    )


class SetTrackedInRequest(_ChildJobFieldsValidator):
    """Request body for setting/clearing the tracked-in URL on a failure."""

    test_name: str = Field(description="Full test name")
    url: str = Field(default="", description="Tracking issue URL (empty to clear)")
    type: str = Field(
        default="",
        description="Tracker type: 'jira', 'github', 'gitlab', or '' to clear",
    )

    @field_validator("type")
    @classmethod
    def validate_tracked_type(cls, v: str) -> str:
        v = v.strip().lower()
        if v and v not in ("jira", "github", "gitlab"):
            raise ValueError("type must be 'jira', 'github', 'gitlab', or empty")
        return v

    @field_validator("url")
    @classmethod
    def validate_url(cls, v: str) -> str:
        validated = (
            validate_http_url(v, field_name="url", allowed_schemes=("http", "https"))
            or ""
        )
        return strip_url_userinfo(validated) if validated else ""


class ClassifyTestRequest(BaseModel):
    """Request body for classifying a test pattern (e.g., FLAKY, REGRESSION).

    Despite the field name ``classification``, the value is actually a pattern
    label.  The name is kept for backward compatibility with existing API
    consumers (AI history analysis, CLI ``classify`` command).
    """

    test_name: str
    classification: PatternLiteral
    reason: str = ""
    job_name: str = ""
    references: str = ""
    job_id: str
    child_build_number: Annotated[int, Field(ge=0)] = 0
    source: str = ""

    @field_validator("job_id")
    @classmethod
    def job_id_not_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("job_id must not be empty")
        return v

    @field_validator("classification", mode="before")
    @classmethod
    def normalize_classification(cls, v: str) -> str:
        return v.upper() if isinstance(v, str) else v


class ReAnalyzeFailureRequest(BaseModel):
    """Optional overrides for per-failure re-analysis.

    Fields mirror BaseAnalysisRequest but are all optional since
    unset values fall back to the parent job's stored settings.
    """

    ai_provider: str | None = None
    ai_model: str | None = None
    ai_thinking_level: NormalizedThinkingLevel = None
    ai_call_timeout: int | None = None
    raw_prompt: str | None = None
    peer_ai_configs: list[dict[str, Any]] | None = None
    peer_analysis_max_rounds: int | None = None
    tests_repo_url: str | None = None
    enable_jira: bool | None = None
    jira_project_key: str | None = None
    analysis_repos: list[AdditionalRepo] | None = None

    @model_validator(mode="before")
    @classmethod
    def _alias_additional_repos(cls, data: Any) -> Any:
        return _apply_analysis_repos_alias(data)

    @property
    def additional_repos(self) -> list[AdditionalRepo] | None:
        """Deprecated compatibility alias for ``analysis_repos``."""
        return self.analysis_repos

    @field_validator("tests_repo_url", mode="after")
    @classmethod
    def _validate_tests_repo_url_field(cls, v: str | None) -> str | None:
        return validate_tests_repo_url(v)

    @field_validator("analysis_repos")
    @classmethod
    def _unique_additional_repo_names(
        cls, v: list[AdditionalRepo] | None
    ) -> list[AdditionalRepo] | None:
        return _validate_unique_additional_repos(v)


class ReportPortalPushResult(BaseModel):
    """Result from pushing classifications to Report Portal."""

    pushed: int = Field(description="Number of items successfully updated")
    unmatched: list[str] = Field(
        default_factory=list,
        description=(
            "Always empty since #397: an item whose classification maps to no "
            "RP defect type is pushed under TO_INVESTIGATE and named in "
            "'defaulted', never left out, and an item that could not be pushed "
            "at all is reported through 'errors'. Kept so existing clients that "
            "read it keep working."
        ),
    )
    defaulted: list[str] = Field(
        default_factory=list,
        description=(
            "Items whose classification maps to no RP defect type, naming each "
            "item and its classification. They WERE pushed, under the neutral "
            "TO_INVESTIGATE defect type -- informational, not skipped."
        ),
    )
    errors: list[str] = Field(
        default_factory=list,
        description="Error messages from failed RP API calls",
    )
    launch_id: int | None = Field(default=None, description="Report Portal launch ID")


class ExporterInfo(BaseModel):
    """Metadata for an available exporter plugin."""

    name: str = Field(description="Machine-readable exporter identifier")
    display_name: str = Field(description="Human-readable exporter name")
    enabled: bool = Field(description="Whether this exporter is configured and ready")
    allow_unreviewed_push: bool = Field(
        description=(
            "Whether this exporter's per-plugin toggle allows pushing jobs "
            "with unreviewed failures (false when the exporter has no toggle)"
        )
    )


class _PushEndpointMixin(BaseModel):
    """Shared length-bounded HTTPS endpoint field for Web Push models."""

    endpoint: str = Field(max_length=2048, description="Push service endpoint URL")

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint_url(cls, v: str) -> str:
        if not v.startswith("https://"):
            raise ValueError("Push endpoint must use HTTPS")
        return v


class PushSubscriptionRequest(_PushEndpointMixin):
    """Request body for subscribing to Web Push notifications."""

    p256dh_key: str = Field(
        max_length=256, description="Client public key for message encryption"
    )
    auth_key: str = Field(max_length=256, description="Client authentication secret")

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint_url(cls, v: str) -> str:
        return validate_public_https_url(v, field_name="Push endpoint")


class UnsubscribeRequest(_PushEndpointMixin):
    """Request body for unsubscribing from Web Push notifications.

    Retains the legacy HTTPS-prefix check so subscriptions stored prior to
    public-host enforcement can still be removed cleanly.
    """


class BulkDeleteRequest(BaseModel):
    """Request body for bulk-deleting jobs."""

    job_ids: list[str] = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Job IDs to delete (1-500 per request).",
    )


class _JobMetadataFields(BaseModel):
    """Shared metadata fields for job metadata request/response models."""

    team: str | None = Field(default=None, description="Team owning this job")
    tier: str | None = Field(
        default=None, description="Service tier (e.g. critical, standard, low)"
    )
    version: str | None = Field(default=None, description="Version or release label")
    labels: list[str] = Field(
        default_factory=list, description="Arbitrary labels for categorization"
    )


class JobMetadata(_JobMetadataFields):
    """Metadata for a Jenkins job used for filtering and organization."""

    job_name: str = Field(description="Jenkins job name (primary key)")


class JobMetadataInput(_JobMetadataFields):
    """Input model for setting job metadata (no job_name — taken from URL path)."""


class BulkJobMetadataEntry(JobMetadata):
    """A single entry in a bulk metadata import."""


class BulkJobMetadataRequest(BaseModel):
    """Request body for bulk-importing job metadata."""

    items: list[BulkJobMetadataEntry] = Field(
        ...,
        min_length=1,
        max_length=1000,
        description="Metadata entries to import (1-1000 per request).",
    )


class AnalyzeCommentRequest(BaseModel):
    """Request body for AI-driven comment intent analysis."""

    comment: str
    job_id: str = ""  # Used to resolve AI config from the analyzed job
    ai_provider: str | None = None
    ai_model: str | None = None


class AnalyzeCommentResponse(BaseModel):
    """Response from comment intent analysis."""

    suggests_reviewed: bool
    reason: str = ""


class FailedApiCall(BaseModel):
    """A single failed API call captured by the frontend."""

    status: int = Field(default=0, description="HTTP status code")
    endpoint: str = Field(default="", max_length=500, description="API endpoint path")
    error: str = Field(
        default="", max_length=2000, description="Error message or response body"
    )


class PageState(BaseModel):
    """Current page state when feedback was submitted."""

    url: str = Field(default="", max_length=500, description="Current page URL")
    active_filters: str = Field(
        default="", max_length=1000, description="Active filter selections"
    )
    report_id: str = Field(default="", max_length=200, description="Current report ID")


class FeedbackRequest(BaseModel):
    """User feedback submission (bug or feature request)."""

    feedback_type: str = Field(
        default="feedback",
        description="Type of feedback (auto-determined by AI if not specified)",
    )
    description: str = Field(
        min_length=1, max_length=10000, description="Natural language description"
    )
    console_errors: list[Annotated[str, Field(max_length=5000)]] = Field(
        default_factory=list, max_length=50, description="Browser console errors"
    )
    failed_api_calls: list[FailedApiCall] = Field(
        default_factory=list,
        description="Recent failed API responses",
    )
    page_state: PageState = Field(
        default_factory=PageState,
        description="Current page state when feedback was submitted",
    )
    user_agent: str = Field(
        default="", max_length=500, description="Browser user agent string"
    )
    ai_provider: str | None = Field(
        default=None,
        description="AI provider for preview generation (server default if unset)",
    )
    ai_model: str | None = Field(
        default=None,
        description="AI model for preview generation (server default if unset)",
    )


class FeedbackPreviewResponse(BaseModel):
    """Response from feedback preview (AI-generated title + body)."""

    title: str = Field(description="Generated issue title")
    body: str = Field(description="Generated issue body (markdown)")
    labels: list[str] = Field(default_factory=list, description="Issue labels")
    ai_provider: str = Field(
        default="", description="Server-resolved AI provider used for the preview"
    )
    ai_model: str = Field(
        default="", description="Server-resolved AI model used for the preview"
    )
    ai_generated: bool = Field(
        default=False,
        description="False when the non-AI fallback template was used instead",
    )


class FeedbackCreateRequest(BaseModel):
    """Request to create a GitHub issue from a previewed feedback."""

    attachments: list[IssueAttachmentUpload] = Field(default_factory=list)

    title: str = Field(min_length=1, max_length=500, description="Issue title")
    body: str = Field(
        min_length=1, max_length=50000, description="Issue body (markdown)"
    )
    labels: list[str] = Field(default_factory=list, description="Issue labels")


class FeedbackResponse(BaseModel):
    """Response from feedback submission."""

    attachments: IssueAttachmentSummary | None = None

    issue_url: str = Field(description="URL to the created GitHub issue")
    issue_number: int = Field(description="GitHub issue number")
    title: str = Field(description="Issue title as created")


class ChatInitRequest(BaseModel):
    """Explicit credential selection for a new job or admin chat session."""

    ai_provider: str = Field(min_length=1)
    ai_model: str = Field(min_length=1)
    thinking_level: NormalizedThinkingLevel = Field(
        default=None,
        description=(
            "Thinking effort for this chat session "
            "(off, minimal, low, medium, high, xhigh, max). Defaults to off."
        ),
    )
    pr_prompt: str | None = Field(
        default=None,
        description=(
            "Optional custom PR/MR workflow prompt written to workspace "
            "pr-prompt.md for this chat session."
        ),
    )


class ChatMessageRequest(BaseModel):
    """Request to send a chat message about an analyzed job."""

    message: str = Field(
        description="User's message text",
        min_length=1,
        max_length=50000,
    )

    @field_validator("message")
    @classmethod
    def message_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Message cannot be blank")
        return v

    ai_provider: str | None = Field(
        default=None,
        description="Selected chat provider (must match the active session)",
    )
    ai_model: str | None = Field(
        default=None,
        description="Selected chat model (must match the active session)",
    )
    thinking_level: NormalizedThinkingLevel = Field(
        default=None,
        description="Selected chat thinking level (must match the active session when supplied)",
    )


class ChatMessageResponse(BaseModel):
    """A single chat message."""

    id: int
    job_id: str
    role: str = Field(
        description=(
            "Writer of the row: `user`, `assistant`, or `system` — server-authored "
            "notices (an issue preview, a repository the chat could not clone, a "
            "preparation failure, and a `This reply may be incomplete` turn warning)"
        )
    )
    content: str
    username: str = ""
    ai_provider: str = ""
    ai_model: str = ""
    status: str = "completed"
    created_at: str


class ChatHistoryResponse(BaseModel):
    """Chat history for a job."""

    messages: list[ChatMessageResponse]
    total: int


CanViewReportsFlag = Annotated[
    bool,
    Strict(),
    Field(
        description=(
            "Stored DB flag for /api/reports/* access. Orthogonal to role: "
            "admins always have effective access even when this is false "
            "(so demotion does not leave an accidental grant)."
        ),
    ),
]


class AdminCreateUserRequest(BaseModel):
    """Admin POST /api/admin/users/create body."""

    username: str
    role: str = "reviewer"
    can_view_reports: CanViewReportsFlag = False
    can_use_server_providers: Annotated[bool, Strict()] = False


class SetCanUseServerProvidersRequest(BaseModel):
    """Admin grant for server AI credentials."""

    can_use_server_providers: Annotated[bool, Strict()]


class SetUserDisabledRequest(BaseModel):
    """Admin PUT /api/admin/users/{username}/disabled body (#379 §I.2)."""

    disabled: Annotated[bool, Strict()]


class FreeAiModelEntry(BaseModel):
    """One admin-declared free pair; provider alone is never free."""

    provider: Annotated[str, Strict(), StringConstraints(min_length=1)]
    model: Annotated[str, Strict(), StringConstraints(min_length=1)]


class SetFreeAiModelsRequest(BaseModel):
    """Admin PUT /api/admin/free-models body — replaces the full list."""

    models: list[FreeAiModelEntry]
    # Fingerprint from the caller's GET; mismatch rejects the write (409)
    # instead of silently erasing a concurrent admin's change. Omitted
    # keeps last-write-wins for callers that did not read first.
    expected_version: str | None = None


class ServerProviderKeyInput(BaseModel):
    """Admin server-provider add/rotate body — the key is verified before storing."""

    provider: Annotated[str, Strict(), StringConstraints(min_length=1)]
    api_key: SecretStr
    # Omitted or empty: the model is discovered from the key's own listing
    # (#378) — a provider with no catalog model template can still be keyed.
    verification_model: Annotated[str, Strict()] | None = None


class StoreDeploymentProviderKeyRequest(BaseModel):
    """Admin store-deployment-key body (#378).

    Carries no key: the credential is the one the deployment already resolves
    (manifest ``"$VAR"`` or an ambient ``<PROVIDER_ID>_API_KEY``), promoted
    into the encrypted store server-side. The verification model is the
    caller's choice when supplied; omitted, it comes from the credential's own
    key-scoped listing (#378).
    """

    verification_model: Annotated[str, Strict()] | None = None


# Which credential a provider's key-scoped model listing was captured with
# (#372): the stored server key, or the deployment env's env-referenced
# models.json key. ``None`` means no key-scoped listing was captured.
ServerProviderKeyScopedSource = Literal["deployment", "stored"]

# Whether ``POST /api/admin/server-providers/{provider}/refresh-models`` can
# act for a provider (#376): it has a stored server key, or a deployment
# credential sits in the capturable scope the listing capture writes with.
# False for an ambient/env-only provider with no per-provider refresh path.
ServerProviderCanRefreshModels = Annotated[
    bool,
    Field(
        description=(
            "True when refresh-models can act for this provider: a stored "
            "server key, or a deployment credential eligible for key-scoped "
            "capture. Boolean only, never key material."
        ),
    ),
]


# Whether the deployment env resolves a credential for a provider (#378): a
# models.json ``"$VAR"`` reference or an ambient ``<PROVIDER_ID>_API_KEY``.
# Independent of any captured key-scoped listing, so the UI can offer "store
# this deployment key" before a listing exists.
ServerProviderHasDeploymentCredential = Annotated[
    bool,
    Field(
        description=(
            "True when the deployment env resolves a credential for this "
            "provider and no key is stored. Boolean only, never key material."
        ),
    ),
]

# Whether any source holds a server credential for a provider (#586): a stored
# key, a deployment/ambient credential, or the sidecar's own ``models.json``
# ``apiKey``. The membership rule the admin picker and the Server providers
# card share — a catalog-only provider is False. Independent of the two flags
# above: a sidecar-declared key is a credential but is neither stored here nor
# resolvable by the deployment env.
ServerProviderHoldsCredential = Annotated[
    bool,
    Field(
        description=(
            "True when the provider holds a server credential from any "
            "source: stored key, deployment credential, or the sidecar's own "
            "manifest apiKey. Boolean only, never key material."
        ),
    ),
]


class ServerProviderModelEntry(BaseModel):
    """One model in a per-provider server model selection (#347)."""

    id: Annotated[str, Strict(), StringConstraints(min_length=1)]
    included: Annotated[bool, Strict()] = False
    free: Annotated[bool, Strict()] = False


class SetServerProviderModelsRequest(BaseModel):
    """Admin PUT /api/admin/server-providers/{provider}/models body."""

    models: list[ServerProviderModelEntry]


class SetCanViewReportsRequest(BaseModel):
    """Admin PUT /api/admin/users/{username}/can-view-reports body."""

    can_view_reports: CanViewReportsFlag


# ─── Filter presets (#179) ─────────────────────────────────────────


# Bounds for stored preset payloads: presets are returned on every list
# call and server presets to every user, so values must stay small. The per-value
# cap is 1000 rather than 200 because real failing test names run to 405
# characters (546 distinct names exceed 200): a value the filtered endpoint
# accepts must also be bookmarkable. The list cap and the serialized budget are
# what bound the payload.
MAX_FILTER_PRESET_VALUE_LENGTH = 1000
MAX_FILTER_PRESET_LIST_LENGTH = 100
MAX_FILTER_PRESET_JSON_LENGTH = 10_000


def _validate_filter_preset_values(
    filters: dict[str, str | list[str]],
) -> dict[str, str | list[str]]:
    """Bound stored preset filters: per-value length, list length, total JSON.

    Also rejects presets that apply nothing: an empty filter set is
    indistinguishable from a clean URL, which breaks the menu's
    selection-follows-URL behavior (a clean page would show the preset
    as selected, and applying it would drop the selection entirely).
    """
    if not any(
        (value if isinstance(value, str) else [v for v in value if v])
        for value in filters.values()
    ):
        raise ValueError("filters must contain at least one filter with a value")
    if len(json.dumps(filters)) > MAX_FILTER_PRESET_JSON_LENGTH:
        raise ValueError(
            f"filters must serialize to at most {MAX_FILTER_PRESET_JSON_LENGTH} characters"
        )
    for key, value in filters.items():
        if isinstance(value, str):
            if len(value) > MAX_FILTER_PRESET_VALUE_LENGTH:
                raise ValueError(
                    f"filter value for '{key}' exceeds"
                    f" {MAX_FILTER_PRESET_VALUE_LENGTH} characters"
                )
        else:
            if len(value) > MAX_FILTER_PRESET_LIST_LENGTH:
                raise ValueError(
                    f"filter '{key}' exceeds {MAX_FILTER_PRESET_LIST_LENGTH} values"
                )
            if any(len(item) > MAX_FILTER_PRESET_VALUE_LENGTH for item in value):
                raise ValueError(
                    f"filter value in '{key}' exceeds"
                    f" {MAX_FILTER_PRESET_VALUE_LENGTH} characters"
                )
    return filters


FilterPresetFilters = Annotated[
    dict[str, str | list[str]],
    Field(max_length=50),
    AfterValidator(_validate_filter_preset_values),
]


class CreateFilterPresetRequest(BaseModel):
    """POST /api/user/filter-presets body — save the current filter combination."""

    name: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    page: Literal["dashboard", "reports"]
    scope: Literal["user", "server"] = "user"
    filters: FilterPresetFilters


class UpdateFilterPresetRequest(BaseModel):
    """PUT /api/user/filter-presets/{id} body — rename and/or replace filters."""

    name: Annotated[str, StringConstraints(min_length=1, max_length=100)] | None = None
    filters: FilterPresetFilters | None = None


class FilterPresetResponse(BaseModel):
    """One saved filter preset (personal or server scope)."""

    id: int
    name: str
    page: str
    scope: str
    filters: dict[str, str | list[str]]
    created_at: str
    updated_at: str


# Resolve forward references (AnalysisResult → CrossFailurePattern; CodeFix → SimilarIssue)
AnalysisResult.model_rebuild()
CodeFix.model_rebuild()
