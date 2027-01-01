"""Load and validate ``.rootcoz/settings.json`` from a cloned test repo.

Priority for analysis settings (per field):
1. Explicit request (CLI / API / UI)
2. ``.rootcoz/settings.json`` from the cloned tests repo
3. Server default (env / Admin DB)
4. Fail when a required value is still missing
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from rootcoz import get_child_logger
from rootcoz.ai_client import (
    DEFAULT_THINKING_LEVEL,
    normalize_provider,
    normalize_thinking_level,
    validate_optional_thinking_level,
)
from rootcoz.config import (
    Settings,
    parse_additional_repos,
    parse_peer_configs,
    safe_parse_repo_ref,
)
from rootcoz.models import (
    AdditionalRepo,
    AiConfigEntry,
    BaseAnalysisRequest,
    NormalizedAiProvider,
    _apply_analysis_repos_alias,
    coerce_stored_additional_repos,
)
from rootcoz.url_utils import validate_https_repo_url

logger = get_child_logger(__name__)

ROOTCOZ_SETTINGS_FILENAME = "settings.json"
ROOTCOZ_SETTINGS_SCHEMA_PATH = (
    Path(__file__).resolve().parent / "schemas" / "rootcoz-settings.schema.json"
)
# Hard cap for untrusted .rootcoz/settings.json from a cloned tests repo.
MAX_SETTINGS_JSON_BYTES = 256 * 1024


# Allowed top-level keys — keep in sync with RootcozRepoSettings fields.
ROOTCOZ_SETTINGS_KEYS = frozenset(
    {
        "ai_provider",
        "ai_model",
        "ai_thinking_level",
        "ai_call_timeout",
        "max_concurrent_ai_calls",
        "peer_ai_configs",
        "peer_analysis_max_rounds",
        "analysis_repos",
        "fix_target_repos",
        "fix_target_include_analysis_repos",
        "issue_repo_url",
    }
)
# Deprecated top-level aliases still accepted and mapped to their canonical key.
_ACCEPTED_ALIAS_KEYS = frozenset({"additional_repos"})

RootcozThinkingLevel = Annotated[
    Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"] | None,
    BeforeValidator(validate_optional_thinking_level),
]

# Retired keys. They are no longer part of the schema (see
# rootcoz-settings.schema.json) but are deliberately tolerated and ignored so
# an existing .rootcoz/settings.json keeps working instead of failing every
# analysis; load_rootcoz_repo_settings drops them with one WARNING naming the
# file. Assembled from parts so the retired name is not resurrected as a
# searchable identifier.
_DEPRECATED_SETTINGS_KEYS = frozenset({"force_server_" + "credentials"})


class RootcozPeerConfig(BaseModel):
    """Peer AI entry for ``.rootcoz/settings.json`` (no secrets / unknown keys)."""

    model_config = ConfigDict(extra="forbid")

    ai_provider: NormalizedAiProvider
    ai_model: str = Field(min_length=1)
    thinking_level: RootcozThinkingLevel = None

    @field_validator("ai_model")
    @classmethod
    def _ai_model_not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("ai_model must not be blank")
        return v


class RootcozAdditionalRepo(BaseModel):
    """Analysis repo entry for ``.rootcoz/settings.json`` (no secrets, HTTPS only)."""

    model_config = ConfigDict(extra="forbid")
    _allow_http_url: ClassVar[bool] = False
    _url_field_name: ClassVar[str] = "analysis_repos"

    name: str = Field(min_length=1)
    url: str = Field(min_length=1)
    ref: str = Field(default="")

    @field_validator("name", "url", "ref")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        return AdditionalRepo.name_not_blank(v)

    @field_validator("url")
    @classmethod
    def _url_valid(cls, v: str) -> str:
        validated = validate_https_repo_url(
            v, field_name=cls._url_field_name, allow_http=cls._allow_http_url
        )
        if validated is None:
            raise ValueError("url must not be blank")
        # Ensure the URL is acceptable to AdditionalRepo (HttpUrl)
        try:
            AdditionalRepo.model_validate({"name": "x", "url": validated})
        except ValidationError as exc:
            # Never embed the raw URL — it may contain credentials in userinfo.
            raise ValueError(f"invalid {cls._url_field_name} url") from exc
        return validated


class RootcozFixTargetRepo(RootcozAdditionalRepo):
    """PR/MR fix-target repo entry for ``.rootcoz/settings.json`` (no secrets; allows http://)."""

    _allow_http_url: ClassVar[bool] = True
    _url_field_name: ClassVar[str] = "fix_target_repos"


class RootcozRepoSettings(BaseModel):
    """Schema for ``.rootcoz/settings.json``.

    All keys optional. Unknown keys and secret fields (e.g. ``token``) are
    rejected via ``extra='forbid'``. Legacy ``additional_repos`` is accepted as
    a deprecated alias for ``analysis_repos`` (canonical wins if both are set).
    """

    model_config = ConfigDict(extra="forbid")

    ai_provider: NormalizedAiProvider | None = None
    ai_model: str | None = None
    ai_thinking_level: RootcozThinkingLevel = None
    ai_call_timeout: int | None = Field(default=None, gt=0)
    max_concurrent_ai_calls: int | None = Field(default=None, gt=0)
    peer_ai_configs: list[RootcozPeerConfig] | None = None
    peer_analysis_max_rounds: int | None = Field(default=None, ge=1, le=10)
    analysis_repos: list[RootcozAdditionalRepo] | None = None
    fix_target_repos: list[RootcozFixTargetRepo] | None = None
    fix_target_include_analysis_repos: bool | None = None
    issue_repo_url: str | None = None

    @property
    def additional_repos(self) -> list[RootcozAdditionalRepo] | None:
        """Deprecated compatibility alias for ``analysis_repos``."""
        return self.analysis_repos

    @field_validator("issue_repo_url")
    @classmethod
    def _validate_target_repo_url(
        cls, v: str | None, info: ValidationInfo
    ) -> str | None:
        return validate_https_repo_url(
            v, field_name=info.field_name or "repo_url", allow_http=True
        )

    @field_validator("ai_model")
    @classmethod
    def _ai_model_strip(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        if not stripped:
            raise ValueError("ai_model must not be blank when set")
        return stripped

    @field_validator("analysis_repos", "fix_target_repos")
    @classmethod
    def _unique_additional_repo_names(
        cls,
        v: list[RootcozAdditionalRepo] | None,
        info: ValidationInfo,
    ) -> list[RootcozAdditionalRepo] | None:
        if v is None:
            return v
        names = [ar.name for ar in v]
        dupes = sorted(n for n, count in Counter(names).items() if count > 1)
        if dupes:
            label = (
                "fix target" if info.field_name == "fix_target_repos" else "additional"
            )
            raise ValueError(f"Duplicate {label} repo names: {', '.join(dupes)}")
        return v

    @model_validator(mode="before")
    @classmethod
    def _reject_unknown_and_normalize(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        unknown = sorted(set(data) - ROOTCOZ_SETTINGS_KEYS - _ACCEPTED_ALIAS_KEYS)
        if unknown:
            raise ValueError(
                f"Unknown keys in .rootcoz/settings.json: {', '.join(unknown)}"
            )
        return _apply_analysis_repos_alias(data)


_SETTINGS_ADAPTER: TypeAdapter[RootcozRepoSettings] = TypeAdapter(RootcozRepoSettings)

# Cap how many validation issues we surface (avoid huge error blobs).
_MAX_SETTINGS_VALIDATION_ERRORS = 10


class RootcozSettingsError(ValueError):
    """Invalid or unreadable ``.rootcoz/settings.json``."""


def _sanitized_validation_message(exc: ValidationError) -> str:
    """Build a settings.json error from loc + msg only (never input values)."""
    parts: list[str] = []
    for err in exc.errors()[:_MAX_SETTINGS_VALIDATION_ERRORS]:
        loc = ".".join(str(p) for p in err.get("loc", ()) if p != "__root__")
        msg = str(err.get("msg", "invalid value"))
        parts.append(f"{loc}: {msg}" if loc else msg)
    omitted = len(exc.errors()) - _MAX_SETTINGS_VALIDATION_ERRORS
    if omitted > 0:
        parts.append(f"...and {omitted} more")
    detail = "; ".join(parts) if parts else "invalid document"
    return f"JSON Schema validation failed for {ROOTCOZ_SETTINGS_FILENAME}: {detail}"


@dataclass(frozen=True)
class EffectiveRepoAnalysisSettings:
    """Resolved analysis knobs after request → settings.json → server merge."""

    settings: Settings
    ai_provider: str
    ai_model: str
    peer_ai_configs: list[AiConfigEntry] | None
    analysis_repos: list[AdditionalRepo]
    fix_target_repos: list[AdditionalRepo] = field(default_factory=list)
    fix_target_include_analysis_repos: bool = False
    ai_thinking_level: str = DEFAULT_THINKING_LEVEL
    issue_repo_url: str | None = None
    fix_target_repos_explicit: bool = False
    fix_target_include_analysis_repos_explicit: bool = False

    @property
    def additional_repos(self) -> list[AdditionalRepo]:
        """Deprecated compatibility alias for ``analysis_repos``."""
        return self.analysis_repos


def rootcoz_settings_json_schema() -> dict[str, Any]:
    """Return the JSON Schema for ``.rootcoz/settings.json``."""
    schema = _SETTINGS_ADAPTER.json_schema()
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["title"] = "rootcoz .rootcoz/settings.json"
    schema["description"] = (
        "Non-sensitive per-repo analysis settings. "
        "Priority for all keys: request (CLI/API/UI) > this file > server defaults."
    )
    schema["additionalProperties"] = False
    return schema


def load_rootcoz_repo_settings(tests_repo_path: Path) -> RootcozRepoSettings | None:
    """Load and validate ``.rootcoz/settings.json`` from a cloned test repo.

    Returns:
        Parsed settings, or ``None`` when the file is absent.

    Raises:
        RootcozSettingsError: File exists but is invalid JSON or fails schema,
            or the path is a symlink / escapes the repo tree.
    """
    rootcoz_dir = tests_repo_path / ".rootcoz"
    if rootcoz_dir.is_symlink():
        raise RootcozSettingsError(
            ".rootcoz must be a regular directory (symlinks are not allowed)"
        )
    path = rootcoz_dir / ROOTCOZ_SETTINGS_FILENAME
    # Untrusted clone: reject symlinks before exists() so dangling links fail
    # loudly instead of being treated as "file absent".
    if path.is_symlink():
        raise RootcozSettingsError(
            f"{ROOTCOZ_SETTINGS_FILENAME} must be a regular file "
            "(symlinks are not allowed)"
        )
    if not path.exists():
        return None
    if not path.is_file():
        raise RootcozSettingsError(
            f"{ROOTCOZ_SETTINGS_FILENAME} must be a regular file "
            "(directories and other non-file paths are not allowed)"
        )
    try:
        resolved = path.resolve(strict=True)
        repo_root = tests_repo_path.resolve(strict=True)
    except OSError as exc:
        raise RootcozSettingsError(
            f"Failed to resolve {ROOTCOZ_SETTINGS_FILENAME}"
        ) from exc
    if not resolved.is_relative_to(repo_root):
        raise RootcozSettingsError(
            f"{ROOTCOZ_SETTINGS_FILENAME} resolves outside the test repository"
        )
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise RootcozSettingsError(
            f"Failed to stat {ROOTCOZ_SETTINGS_FILENAME}"
        ) from exc
    if size > MAX_SETTINGS_JSON_BYTES:
        raise RootcozSettingsError(
            f"{ROOTCOZ_SETTINGS_FILENAME} exceeds maximum size "
            f"({MAX_SETTINGS_JSON_BYTES} bytes)"
        )
    try:
        # Read with an explicit byte cap to avoid TOCTOU growth after the size check.
        with path.open("rb") as fh:
            raw_bytes = fh.read(MAX_SETTINGS_JSON_BYTES + 1)
    except OSError as exc:
        raise RootcozSettingsError(
            f"Failed to read {ROOTCOZ_SETTINGS_FILENAME}"
        ) from exc
    if len(raw_bytes) > MAX_SETTINGS_JSON_BYTES:
        raise RootcozSettingsError(
            f"{ROOTCOZ_SETTINGS_FILENAME} exceeds maximum size "
            f"({MAX_SETTINGS_JSON_BYTES} bytes)"
        )
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeError as exc:
        raise RootcozSettingsError(
            f"Invalid encoding in {ROOTCOZ_SETTINGS_FILENAME}"
        ) from exc
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise RootcozSettingsError(
            f"Invalid JSON in {ROOTCOZ_SETTINGS_FILENAME}"
        ) from exc
    if isinstance(data, dict):
        retired = sorted(_DEPRECATED_SETTINGS_KEYS.intersection(data))
        if retired:
            logger.warning(
                "%s: ignoring retired keys %s (removed from the schema)",
                path,
                ", ".join(retired),
            )
            data = {k: v for k, v in data.items() if k not in retired}
    try:
        return _SETTINGS_ADAPTER.validate_python(data)
    except ValidationError as exc:
        # Surface loc + msg only — never embed input/ctx (may contain secrets).
        raise RootcozSettingsError(_sanitized_validation_message(exc)) from exc


def _request_set_ai_provider(body: BaseAnalysisRequest) -> bool:
    return bool(body.ai_provider and str(body.ai_provider).strip())


def _request_set_ai_model(body: BaseAnalysisRequest) -> bool:
    return bool(body.ai_model and str(body.ai_model).strip())


def _peer_configs_from_repo(repo: RootcozRepoSettings) -> list[AiConfigEntry] | None:
    if repo.peer_ai_configs is None:
        return None
    if not repo.peer_ai_configs:
        return None  # empty list in file = no peers
    return [
        AiConfigEntry(
            ai_provider=p.ai_provider,
            ai_model=p.ai_model,
            thinking_level=p.thinking_level,
        )
        for p in repo.peer_ai_configs
    ]


def _repos_from_repo_entries(
    entries: Sequence[RootcozAdditionalRepo] | None,
    field_name: str,
) -> list[AdditionalRepo] | None:
    if entries is None:
        return None
    try:
        return [
            AdditionalRepo.model_validate({"name": r.name, "url": r.url, "ref": r.ref})
            for r in entries
        ]
    except ValidationError as exc:
        raise RootcozSettingsError(
            f"Invalid {field_name} in .rootcoz/settings.json"
        ) from exc


def _resolve_merged_repo_list(
    body_repos: list[AdditionalRepo] | None,
    repo_entries: Sequence[RootcozAdditionalRepo] | None,
    fallback_repos: list[AdditionalRepo] | None,
    setting_raw: str,
    field_name: str,
) -> list[AdditionalRepo]:
    """Merge a repo list with priority: explicit request -> settings.json -> server."""
    if body_repos is not None:
        return list(body_repos)
    if repo_entries is not None:
        return _repos_from_repo_entries(repo_entries, field_name) or []
    if fallback_repos is not None:
        return list(fallback_repos)
    # A stored setting written before the write path validated it must not
    # crash the background task (Rule 2 of #562); a caller-supplied value is
    # still a 422 at the boundary.
    try:
        parsed = parse_additional_repos(setting_raw)
    except ValueError:
        logger.warning("Ignoring malformed stored %s setting", field_name)
        parsed = None
    return coerce_stored_additional_repos(parsed) if parsed else []


def assert_no_tests_repo_name_collision(
    tests_dir_name: str | None,
    additional_repos: list[AdditionalRepo],
) -> None:
    """Fail when an analysis repo name matches the tests clone directory.

    Called after ``settings.json`` may replace ``analysis_repos``, so the
    final list is checked against the already-cloned tests repo dirname.
    """
    if not tests_dir_name:
        return
    for ar in additional_repos:
        if ar.name == tests_dir_name:
            raise RootcozSettingsError(
                f"additional_repos contains name '{ar.name}' which collides "
                "with the tests repo clone directory; choose a different name"
            )


def apply_rootcoz_repo_settings(
    body: BaseAnalysisRequest,
    settings: Settings,
    repo: RootcozRepoSettings | None,
    *,
    ai_provider: str = "",
    ai_model: str = "",
    ai_thinking_level: str | None = None,
    peer_ai_configs: list[AiConfigEntry] | None = None,
    additional_repos: list[AdditionalRepo] | None = None,
    analysis_repos: list[AdditionalRepo] | None = None,
    fix_target_repos: list[AdditionalRepo] | None = None,
) -> EffectiveRepoAnalysisSettings:
    """Merge request → ``settings.json`` → server into effective analysis settings.

    ``ai_provider`` / ``ai_model`` / ``peer_ai_configs`` / ``additional_repos``
    arguments are the pre-resolved request|server values (may be empty when
    AI resolution was deferred until after clone).
    """
    overrides: dict[str, Any] = {}

    # --- AI provider / model ---
    # request (CLI/API/UI) → settings.json → server (DB/env). Same as other keys.
    if _request_set_ai_provider(body):
        resolved_provider = normalize_provider(str(body.ai_provider))
    elif repo is not None and repo.ai_provider:
        resolved_provider = normalize_provider(repo.ai_provider)
    elif (ai_provider or settings.ai_provider or "").strip():
        resolved_provider = normalize_provider(ai_provider or settings.ai_provider)
    else:
        resolved_provider = ""

    if _request_set_ai_model(body):
        resolved_model = str(body.ai_model).strip()
    elif repo is not None and repo.ai_model:
        resolved_model = repo.ai_model
    elif (ai_model or settings.ai_model or "").strip():
        resolved_model = (ai_model or settings.ai_model or "").strip()
    else:
        resolved_model = ""

    # --- thinking level: request → settings.json → server (DB/env) → "off" ---
    if body.ai_thinking_level is not None:
        resolved_thinking = normalize_thinking_level(body.ai_thinking_level)
    elif repo is not None and repo.ai_thinking_level is not None:
        resolved_thinking = normalize_thinking_level(repo.ai_thinking_level)
    elif ai_thinking_level is not None and ai_thinking_level.strip():
        resolved_thinking = normalize_thinking_level(ai_thinking_level)
    else:
        resolved_thinking = normalize_thinking_level(settings.ai_thinking_level)
    overrides["ai_thinking_level"] = resolved_thinking

    # --- timeouts / concurrency / peer rounds ---
    if body.ai_call_timeout is not None:
        overrides["ai_call_timeout"] = body.ai_call_timeout
    elif repo is not None and repo.ai_call_timeout is not None:
        overrides["ai_call_timeout"] = repo.ai_call_timeout

    if body.max_concurrent_ai_calls is not None:
        overrides["max_concurrent_ai_calls"] = body.max_concurrent_ai_calls
    elif repo is not None and repo.max_concurrent_ai_calls is not None:
        overrides["max_concurrent_ai_calls"] = repo.max_concurrent_ai_calls

    if "peer_analysis_max_rounds" in body.model_fields_set:
        overrides["peer_analysis_max_rounds"] = body.peer_analysis_max_rounds
    elif repo is not None and repo.peer_analysis_max_rounds is not None:
        overrides["peer_analysis_max_rounds"] = repo.peer_analysis_max_rounds

    # --- peer configs ---
    if body.peer_ai_configs is not None:
        resolved_peers: list[AiConfigEntry] | None = body.peer_ai_configs or None
    elif repo is not None and repo.peer_ai_configs is not None:
        resolved_peers = _peer_configs_from_repo(repo)
    elif peer_ai_configs is not None:
        resolved_peers = peer_ai_configs
    elif settings.peer_ai_configs:
        parsed_peers = parse_peer_configs(settings.peer_ai_configs)
        resolved_peers = (
            [AiConfigEntry.model_validate(c) for c in parsed_peers]
            if parsed_peers
            else None
        )
    else:
        resolved_peers = None

    # --- analysis_repos & fix_target_repos: request → settings.json → server ---
    effective_fallback_analysis = (
        analysis_repos if analysis_repos is not None else additional_repos
    )
    resolved_analysis = _resolve_merged_repo_list(
        body.analysis_repos,
        repo.analysis_repos if repo is not None else None,
        effective_fallback_analysis,
        settings.analysis_repos,
        "analysis_repos",
    )
    resolved_fix_target = _resolve_merged_repo_list(
        body.fix_target_repos,
        repo.fix_target_repos if repo is not None else None,
        fix_target_repos,
        settings.fix_target_repos,
        "fix_target_repos",
    )
    fix_target_repos_explicit = (
        body.fix_target_repos is not None
        or (repo is not None and repo.fix_target_repos is not None)
        or fix_target_repos is not None
        or bool(resolved_fix_target)
    )

    # --- fix_target_include_analysis_repos: request → settings.json → server ---
    if body.fix_target_include_analysis_repos is not None:
        resolved_include_analysis = body.fix_target_include_analysis_repos
        include_analysis_explicit = True
    elif repo is not None and repo.fix_target_include_analysis_repos is not None:
        resolved_include_analysis = repo.fix_target_include_analysis_repos
        include_analysis_explicit = True
    else:
        resolved_include_analysis = bool(
            getattr(settings, "fix_target_include_analysis_repos", False)
        )
        include_analysis_explicit = False
    if include_analysis_explicit:
        overrides["fix_target_include_analysis_repos"] = resolved_include_analysis

    # --- cross-forge issue target repo: request → settings.json → unset ---
    resolved_issue_repo_url = (
        body.issue_repo_url
        if body.issue_repo_url is not None
        else (repo.issue_repo_url if repo is not None else None)
    )

    merged = settings
    if overrides:
        merged_data = settings.model_dump(mode="python") | overrides
        merged = Settings(**merged_data)

    return EffectiveRepoAnalysisSettings(
        settings=merged,
        ai_provider=resolved_provider,
        ai_model=resolved_model,
        peer_ai_configs=resolved_peers,
        analysis_repos=resolved_analysis,
        fix_target_repos=resolved_fix_target,
        fix_target_include_analysis_repos=resolved_include_analysis,
        ai_thinking_level=resolved_thinking,
        issue_repo_url=resolved_issue_repo_url,
        fix_target_repos_explicit=fix_target_repos_explicit,
        fix_target_include_analysis_repos_explicit=include_analysis_explicit,
    )


# Fields from settings.json that enrichment (and other callers) must see on the
# same Settings instance passed into CI source analysis / process_analysis_with_id.
_REPO_SETTINGS_OVERLAY_FIELDS: tuple[str, ...] = (
    "ai_thinking_level",
    "ai_call_timeout",
    "max_concurrent_ai_calls",
    "peer_analysis_max_rounds",
)


def propagate_repo_settings_overlay(
    caller_settings: Settings, effective_settings: Settings
) -> None:
    """Copy settings.json overlay knobs onto the caller's Settings instance.

    Analysis rebinds a local ``settings`` to ``effective.settings``, which
    does not update the caller's reference. Enrichment in
    ``process_analysis_with_id`` still holds the original object — mutate it so
    timeouts / concurrency / peer rounds match analysis.
    """
    for field_name in _REPO_SETTINGS_OVERLAY_FIELDS:
        setattr(
            caller_settings,
            field_name,
            getattr(effective_settings, field_name),
        )


def effective_repo_settings_request_params_patch(
    effective: EffectiveRepoAnalysisSettings,
) -> dict[str, Any]:
    """Build ``request_params`` fields reflecting post-overlay effective values."""
    peers = effective.peer_ai_configs or []
    patch: dict[str, Any] = {
        "ai_provider": effective.ai_provider,
        "ai_model": effective.ai_model,
        "ai_thinking_level": effective.ai_thinking_level,
        "peer_ai_configs": [
            c.model_dump(exclude_none=True) if hasattr(c, "model_dump") else c
            for c in peers
        ],
        "analysis_repos": [
            ar.model_dump(mode="json") if hasattr(ar, "model_dump") else ar
            for ar in effective.analysis_repos
        ],
        "ai_call_timeout": effective.settings.ai_call_timeout,
        "max_concurrent_ai_calls": effective.settings.max_concurrent_ai_calls,
        "peer_analysis_max_rounds": effective.settings.peer_analysis_max_rounds,
    }
    if effective.fix_target_repos_explicit:
        patch["fix_target_repos"] = [
            ar.model_dump(mode="json") if hasattr(ar, "model_dump") else ar
            for ar in effective.fix_target_repos
        ]
    if effective.fix_target_include_analysis_repos_explicit:
        patch["fix_target_include_analysis_repos"] = (
            effective.fix_target_include_analysis_repos
        )
    if effective.issue_repo_url is not None:
        patch["issue_repo_url"] = effective.issue_repo_url
    return patch


async def persist_effective_repo_settings(
    job_id: str, effective: EffectiveRepoAnalysisSettings
) -> None:
    """Rewrite stored ``request_params`` with values after ``settings.json`` overlay.

    Enqueue-time ``request_params`` are a pre-clone snapshot. Without this patch,
    ``results show`` keeps looking like ``settings.json`` was ignored.

    Nested ``additional_repos[].token`` values are encrypted before write so the
    overlay path matches enqueue-time at-rest encryption.

    Best-effort: storage failures are logged and swallowed so analysis continues.
    """
    from rootcoz.encryption import encrypt_sensitive_fields
    from rootcoz.storage import patch_result_json

    patch = encrypt_sensitive_fields(
        effective_repo_settings_request_params_patch(effective)
    )

    def _apply(result: dict[str, Any]) -> None:
        params = result.get("request_params")
        if not isinstance(params, dict):
            params = {}
            result["request_params"] = params
        params.update(patch)

    try:
        await patch_result_json(job_id, _apply)
    except Exception:
        logger.warning(
            "Failed to persist settings.json overlay into request_params (job_id=%s)",
            job_id,
            exc_info=True,
        )


def write_rootcoz_settings_schema(path: Path | None = None) -> Path:
    """Write the JSON Schema file (used by tests / packaging)."""
    out = path or ROOTCOZ_SETTINGS_SCHEMA_PATH
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(rootcoz_settings_json_schema(), indent=2) + "\n",
        encoding="utf-8",
    )
    return out


def resolve_tests_repo_url(body: BaseAnalysisRequest, settings: Settings) -> str:
    """Resolve tests repo URL: explicit request value wins (even if empty).

    When ``tests_repo_url`` is present on the request body (including ``\"\"``),
    that value is authoritative and server settings are not used. When omitted,
    fall back to ``settings.tests_repo_url``.
    """
    if "tests_repo_url" in body.model_fields_set:
        return str(body.tests_repo_url or "").strip()
    return str(settings.tests_repo_url or "").strip()


def tests_repo_available(body: BaseAnalysisRequest, settings: Settings) -> bool:
    """True when a parseable tests repo URL is available (request or server)."""
    # A stored malformed URL must not falsely defer AI config (Rule 2 of #562).
    return bool(safe_parse_repo_ref(resolve_tests_repo_url(body, settings))[0])


async def resolve_repo_analysis_settings(
    job_id: str | None,
    tests_repo_path: Path | None,
    body: BaseAnalysisRequest,
    settings: Settings,
    *,
    ai_provider: str = "",
    ai_model: str = "",
    ai_thinking_level: str | None = None,
    peer_ai_configs: list[AiConfigEntry] | None = None,
    additional_repos: list[AdditionalRepo] | None = None,
    analysis_repos: list[AdditionalRepo] | None = None,
    fix_target_repos: list[AdditionalRepo] | None = None,
) -> EffectiveRepoAnalysisSettings:
    """Single entrypoint: load ``settings.json``, merge, propagate, persist.

    Used by every analysis path (Jenkins, file, raw, re-analyze). Sources must
    not implement their own merge — call this once after the tests repo clone.

    ``request_params`` are rewritten only when a ``settings.json`` file was
    actually loaded, so enqueue-time snapshots are not wiped on a no-op merge.

    Raises:
        RootcozSettingsError: when the file exists but fails validation.
    """
    repo = None
    if tests_repo_path is not None:
        repo = load_rootcoz_repo_settings(tests_repo_path)
        if repo is not None:
            logger.info(
                "Loaded .rootcoz/settings.json from %s",
                tests_repo_path / ".rootcoz" / ROOTCOZ_SETTINGS_FILENAME,
            )
    effective = apply_rootcoz_repo_settings(
        body,
        settings,
        repo,
        ai_provider=ai_provider,
        ai_model=ai_model,
        ai_thinking_level=ai_thinking_level,
        peer_ai_configs=peer_ai_configs,
        additional_repos=additional_repos,
        analysis_repos=analysis_repos,
        fix_target_repos=fix_target_repos,
    )
    propagate_repo_settings_overlay(settings, effective.settings)
    if job_id and repo is not None:
        await persist_effective_repo_settings(job_id, effective)
    return effective
