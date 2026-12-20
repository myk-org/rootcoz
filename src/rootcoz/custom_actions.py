"""Admin-defined custom HTTP actions for jobs and failures.

Provides schema validation, YAML/JSON file loading and DB override merging,
role and ``when`` predicate matching, caller-only credential forwarding,
transport URL policy enforcement, and bounded async HTTP execution.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import httpx
import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictStr,
    ValidationError,
    field_validator,
    model_validator,
)

from rootcoz import get_child_logger
from rootcoz.error_messages import tracker_credential_message
from rootcoz.jira import classify_jira_secret
from rootcoz.url_utils import (
    _parse_valid_url,
    sanitize_http_href,
    strip_nonprintable,
    strip_url_userinfo,
)

if TYPE_CHECKING:
    from rootcoz.config import Settings

logger = get_child_logger(__name__)

# ---------------------------------------------------------------------------
# Constants & Typed Exceptions
# ---------------------------------------------------------------------------

ACTION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
INPUT_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")

ROLE_RANK: dict[str, int] = {
    "viewer": 0,
    "reviewer": 1,
    "operator": 2,
    "admin": 3,
}
ALLOWED_MIN_ROLES: tuple[Literal["reviewer", "operator", "admin"], ...] = (
    "reviewer",
    "operator",
    "admin",
)
ALLOWED_SCOPES: tuple[Literal["failure", "job"], ...] = ("failure", "job")
ALLOWED_INPUT_TYPES: tuple[Literal["text", "select", "checkbox", "password"], ...] = (
    "text",
    "select",
    "checkbox",
    "password",
)
ALLOWED_TOKEN_TYPES: tuple[Literal["jira", "github", "gitlab"], ...] = (
    "jira",
    "github",
    "gitlab",
)

DEFAULT_ACTION_TIMEOUT = 15
MIN_ACTION_TIMEOUT = 1
MAX_ACTION_TIMEOUT = 120
MAX_RESPONSE_BYTES = 1_048_576  # 1 MiB safety cap on external HTTP responses
ACTION_SECRET_HEADER = "X-Rootcoz-Action-Secret"  # pragma: allowlist secret

_TOKEN_DISPLAY_LABELS: dict[str, str] = {
    "github": "GitHub",
    "gitlab": "GitLab",
    "jira": "Jira",
}


class CustomActionError(Exception):
    """Base error for custom action operations."""


class CustomActionValidationError(CustomActionError):
    """Invalid custom action configuration, URL policy, or input payload (400/422)."""


class MissingCallerCredentialError(CustomActionValidationError):
    """Required caller-owned tracker credential is missing (400)."""


class CustomActionTransportError(CustomActionError):
    """Transport, protocol, or upstream error when invoking a custom action (502)."""


# ---------------------------------------------------------------------------
# Shared Normalization Helpers
# ---------------------------------------------------------------------------


def _matches_exact_re(pattern: re.Pattern[str], value: str) -> bool:
    """Match *value* strictly against *pattern* without allowing trailing newlines."""
    return (
        "\n" not in value and "\r" not in value and pattern.fullmatch(value) is not None
    )


def _dedup_ordered[T](items: Sequence[T]) -> list[T]:
    """Return unique elements from *items* preserving first-seen order."""
    seen: set[T] = set()
    result: list[T] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _strip_bounded(
    value: str, *, field_name: str, min_len: int = 0, max_len: int
) -> str:
    """Strip *value* and enforce ``min_len <= len(stripped) <= max_len``."""
    cleaned = value.strip()
    if len(cleaned) < min_len:
        raise ValueError(f"{field_name} must be at least {min_len} character(s)")
    if len(cleaned) > max_len:
        raise ValueError(f"{field_name} must be at most {max_len} characters")
    return cleaned


# ---------------------------------------------------------------------------
# Pydantic Models & Resolved Representation
# ---------------------------------------------------------------------------


class CustomActionInput(BaseModel):
    """Schema for one user-supplied input field on a custom action."""

    model_config = ConfigDict(extra="forbid")

    name: str
    label: str
    type: Literal["text", "select", "checkbox", "password"] = "text"
    required: bool = False
    default: StrictStr | StrictBool | None = None
    placeholder: str = ""
    description: str = ""
    options: list[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not _matches_exact_re(INPUT_NAME_RE, value):
            raise ValueError(
                "Input name must start with a letter or underscore and contain "
                "only letters, digits, hyphens, or underscores (max 64 chars)"
            )
        return value

    @field_validator("label")
    @classmethod
    def _validate_label(cls, value: str) -> str:
        return _strip_bounded(value, field_name="Input label", min_len=1, max_len=120)

    @field_validator("placeholder")
    @classmethod
    def _validate_placeholder(cls, value: str) -> str:
        return _strip_bounded(value, field_name="Input placeholder", max_len=200)

    @field_validator("description")
    @classmethod
    def _validate_description(cls, value: str) -> str:
        return _strip_bounded(value, field_name="Input description", max_len=300)

    @model_validator(mode="after")
    def _validate_type_rules(self) -> CustomActionInput:
        if self.type == "select":
            cleaned_options: list[str] = []
            seen: set[str] = set()
            for opt in self.options:
                stripped = opt.strip()
                if not stripped:
                    raise ValueError("Select input options must be non-empty strings")
                if stripped in seen:
                    raise ValueError(f"Duplicate select option: '{stripped}'")
                seen.add(stripped)
                cleaned_options.append(stripped)
            if not cleaned_options:
                raise ValueError("Select input requires at least one option")
            self.options = cleaned_options
            if self.default is not None and not isinstance(self.default, str):
                raise ValueError("Select input default must be a string or null")
            if (
                isinstance(self.default, str)
                and self.default != ""
                and self.default not in self.options
            ):
                raise ValueError("Select input default must match one of its options")
        elif self.type == "password":
            if self.default is not None and self.default != "":
                raise ValueError("Password inputs cannot define a default value")
        elif self.type == "checkbox":
            if self.default is not None and not isinstance(self.default, bool):
                raise ValueError("Checkbox input default must be a boolean or null")
        elif (
            self.type == "text"
            and self.default is not None
            and not isinstance(self.default, str)
        ):
            raise ValueError("Text input default must be a string or null")
        return self


class CustomActionWhen(BaseModel):
    """Visibility predicates controlling when a custom action applies."""

    model_config = ConfigDict(extra="forbid")

    tier: list[str] = Field(default_factory=list)
    team: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    classification: list[str] = Field(default_factory=list)
    analysis_type: list[str] = Field(default_factory=list)

    @field_validator(
        "tier",
        "team",
        "labels",
        "classification",
        "analysis_type",
        mode="before",
    )
    @classmethod
    def _normalize_str_list(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            stripped = value.strip()
            return [stripped] if stripped else []
        if isinstance(value, list):
            cleaned: list[str] = []
            for item in value:
                if not isinstance(item, str):
                    raise ValueError(  # noqa: TRY004
                        "Predicate list entries must be strings"
                    )
                stripped = item.strip()
                if stripped:
                    cleaned.append(stripped)
            return _dedup_ordered(cleaned)
        raise ValueError("Predicate field must be a string, list of strings, or null")


class CustomActionConfig(BaseModel):
    """Public configuration for a custom HTTP action (never stores secrets)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    label: str
    description: str = ""
    scope: Literal["failure", "job"]
    min_role: Literal["reviewer", "operator", "admin"] = "reviewer"
    when: CustomActionWhen = Field(default_factory=CustomActionWhen)
    confirm: str = ""
    inputs: list[CustomActionInput] = Field(default_factory=list)
    url: str
    timeout: int = Field(
        default=DEFAULT_ACTION_TIMEOUT,
        ge=MIN_ACTION_TIMEOUT,
        le=MAX_ACTION_TIMEOUT,
    )
    forward_caller_tokens: list[Literal["jira", "github", "gitlab"]] = Field(
        default_factory=list
    )

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        if not _matches_exact_re(ACTION_ID_RE, value):
            raise ValueError(
                "Action id must start with a lowercase letter or digit and "
                "contain only lowercase letters, digits, hyphens, or underscores "
                "(max 64 chars)"
            )
        return value

    @field_validator("label")
    @classmethod
    def _validate_label(cls, value: str) -> str:
        return _strip_bounded(value, field_name="Action label", min_len=1, max_len=100)

    @field_validator("description")
    @classmethod
    def _validate_description(cls, value: str) -> str:
        return _strip_bounded(value, field_name="Action description", max_len=500)

    @field_validator("confirm")
    @classmethod
    def _validate_confirm(cls, value: str) -> str:
        return _strip_bounded(value, field_name="Action confirm text", max_len=500)

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        raw = value.strip()
        if (
            not raw
            or _parse_valid_url(
                raw,
                allowed_schemes=("http", "https"),
                reject_userinfo=True,
            )
            is None
        ):
            raise ValueError(
                "Action URL must be a valid http:// or https:// URL without "
                "embedded credentials"
            )
        return raw

    @field_validator("inputs")
    @classmethod
    def _validate_unique_inputs(
        cls, value: list[CustomActionInput]
    ) -> list[CustomActionInput]:
        seen: set[str] = set()
        for inp in value:
            if inp.name in seen:
                raise ValueError(f"Duplicate input name: '{inp.name}'")
            seen.add(inp.name)
        return value

    @field_validator("forward_caller_tokens")
    @classmethod
    def _dedup_tokens(
        cls, value: list[Literal["jira", "github", "gitlab"]]
    ) -> list[Literal["jira", "github", "gitlab"]]:
        return _dedup_ordered(value)


class CustomActionUpsertPayload(CustomActionConfig):
    """Admin write payload accepting ``CustomActionConfig`` fields plus optional ``secret``."""

    secret: str | None = Field(default=None, repr=False)

    @field_validator("secret")
    @classmethod
    def _validate_secret(cls, value: str | None) -> str | None:
        if value is not None and ("\r" in value or "\n" in value):
            raise ValueError("Action secret must not contain newline characters")
        return value

    def to_config(self) -> CustomActionConfig:
        """Return a pure ``CustomActionConfig`` stripped of ``secret``."""
        return CustomActionConfig.model_validate(self.model_dump(exclude={"secret"}))


@dataclass(frozen=True, slots=True)
class ResolvedCustomAction:
    """Effective custom action pairing public config with its out-of-band secret."""

    config: CustomActionConfig
    secret: str = field(default="", repr=False)
    source: Literal["db", "file"] = "db"


def action_to_client_dict(
    resolved: ResolvedCustomAction,
    *,
    include_admin_fields: bool = False,
) -> dict[str, Any]:
    """Serialize *resolved* for API responses without ever exposing ``secret``."""
    data: dict[str, Any] = resolved.config.model_dump(mode="json", exclude={"secret"})
    data["url"] = strip_url_userinfo(data["url"])
    if include_admin_fields:
        data["has_secret"] = bool(resolved.secret)
        data["source"] = resolved.source
    return data


# ---------------------------------------------------------------------------
# URL & Transport Policy
# ---------------------------------------------------------------------------


def validate_action_target_url(
    url: str,
    *,
    http_allowlist: str = "",
    forward_caller_tokens: Sequence[str] = (),
) -> str:
    """Validate an action target URL against the HTTPS / HTTP allowlist policy.

    Args:
        url: Candidate action endpoint URL.
        http_allowlist: Comma-separated host, ``host:port``, or ``.suffix`` entries
            permitted over plaintext ``http://``.
        forward_caller_tokens: Caller token types forwarded by this action.

    Returns:
        The stripped, validated URL string.

    Raises:
        CustomActionValidationError: When the URL is invalid, carries embedded
            credentials, or uses plaintext ``http://`` outside *http_allowlist*.
    """
    raw = (url or "").strip()
    parsed = _parse_valid_url(
        raw,
        allowed_schemes=("http", "https"),
        reject_userinfo=True,
    )
    if parsed is None:
        raise CustomActionValidationError(
            "Custom action URL must be a valid http:// or https:// URL without "
            "embedded credentials"
        )
    if parsed.scheme == "https":
        return raw

    hostname = (parsed.hostname or "").lower()
    port = parsed.port or 80
    exact_candidates: set[str] = {hostname, f"{hostname}:{port}"}
    if ":" in hostname:
        exact_candidates.add(f"[{hostname}]")
        exact_candidates.add(f"[{hostname}]:{port}")

    entries = [
        entry.strip().lower()
        for entry in (http_allowlist or "").split(",")
        if entry.strip()
    ]
    for entry in entries:
        if entry.startswith("."):
            if len(entry) > 1 and hostname.endswith(entry):
                return raw
        elif entry in exact_candidates:
            return raw

    if forward_caller_tokens:
        raise CustomActionValidationError(
            "Custom action URLs that forward caller credentials require https:// "
            "or an explicit CUSTOM_ACTIONS_HTTP_ALLOWLIST entry"
        )
    raise CustomActionValidationError(
        "Custom action URLs require https:// or an explicit "
        "CUSTOM_ACTIONS_HTTP_ALLOWLIST entry"
    )


# ---------------------------------------------------------------------------
# File Loader & Merger
# ---------------------------------------------------------------------------


def load_custom_actions_file(path: str) -> list[ResolvedCustomAction]:
    """Load and validate custom actions from a YAML or JSON file.

    Accepts either ``{"custom_actions": [...]}`` or a bare list of action dicts.
    Extracts any optional ``secret`` before validating ``CustomActionConfig``.

    Raises:
        FileNotFoundError: When *path* does not exist.
        CustomActionValidationError: When the file is malformed or contains invalid
            or duplicate action definitions.
    """
    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(f"Custom actions file not found: {path}")

    content = file_path.read_text(encoding="utf-8")
    try:
        if file_path.suffix.lower() in (".yaml", ".yml"):
            raw: object = yaml.safe_load(content)
        else:
            raw = json.loads(content)
    except (yaml.YAMLError, json.JSONDecodeError) as exc:
        raise CustomActionValidationError(
            f"Failed to parse custom actions file: {exc}"
        ) from exc

    if raw is None and file_path.suffix.lower() in (".yaml", ".yml"):
        return []

    if isinstance(raw, dict):
        items = raw.get("custom_actions")
        if items is None:
            raise CustomActionValidationError(
                "Custom actions file must contain a 'custom_actions' key or be a list"
            )
    elif isinstance(raw, list):
        items = raw
    else:
        raise CustomActionValidationError(
            "Custom actions file must contain a 'custom_actions' mapping or a list"
        )

    if not isinstance(items, list):
        raise CustomActionValidationError("'custom_actions' must be a list")

    resolved: list[ResolvedCustomAction] = []
    seen_ids: set[str] = set()

    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise CustomActionValidationError(
                f"Custom action at index {idx} must be a mapping"
            )
        entry = dict(item)
        raw_secret = entry.pop("secret", None)
        if raw_secret is None:
            secret = ""
        elif isinstance(raw_secret, str):
            if "\r" in raw_secret or "\n" in raw_secret:
                raise CustomActionValidationError(
                    f"Custom action at index {idx}: 'secret' must not contain newlines"
                )
            secret = raw_secret
        else:
            raise CustomActionValidationError(
                f"Custom action at index {idx}: 'secret' must be a string"
            )

        try:
            config = CustomActionConfig.model_validate(entry)
        except ValidationError as exc:
            raise CustomActionValidationError(
                f"Invalid custom action at index {idx}: {exc}"
            ) from exc

        if config.id in seen_ids:
            raise CustomActionValidationError(
                f"Duplicate custom action id '{config.id}' in custom actions file"
            )
        seen_ids.add(config.id)
        resolved.append(
            ResolvedCustomAction(config=config, secret=secret, source="file")
        )

    logger.info("Loaded %d custom actions from %s", len(resolved), path)
    return resolved


def merge_custom_actions(
    file_actions: Sequence[ResolvedCustomAction],
    db_actions: Sequence[ResolvedCustomAction],
) -> list[ResolvedCustomAction]:
    """Merge file-defined and DB-defined actions by ``id``.

    A DB action with the same ``id`` replaces the file action in-place; remaining
    DB actions are appended in their original order.
    """
    db_by_id = {action.config.id: action for action in db_actions}
    merged: list[ResolvedCustomAction] = []
    seen: set[str] = set()

    for action in file_actions:
        action_id = action.config.id
        if action_id in seen:
            continue
        seen.add(action_id)
        merged.append(db_by_id.get(action_id, action))

    for action in db_actions:
        action_id = action.config.id
        if action_id not in seen:
            seen.add(action_id)
            merged.append(action)

    return merged


# ---------------------------------------------------------------------------
# Role & ``when`` Matching
# ---------------------------------------------------------------------------


def role_satisfies(caller_role: str, min_role: str) -> bool:
    """Return True when *caller_role* is at least *min_role* in ``ROLE_RANK``."""
    min_rank = ROLE_RANK.get((min_role or "").strip().lower())
    if min_rank is None:
        return False
    caller_rank = ROLE_RANK.get((caller_role or "").strip().lower(), -1)
    return caller_rank >= min_rank


def _norm_lower_set(values: Sequence[str]) -> set[str]:
    return {v.strip().lower() for v in values if isinstance(v, str) and v.strip()}


def matches_when(
    when: CustomActionWhen,
    *,
    tier: str | None,
    team: str | None,
    labels: Sequence[str],
    classifications: Sequence[str],
    analysis_type: str | None,
) -> bool:
    """Evaluate all non-empty predicates in *when* (AND across fields, OR within)."""
    scalar_checks: tuple[tuple[list[str], str | None], ...] = (
        (when.tier, tier),
        (when.team, team),
        (when.analysis_type, analysis_type),
    )
    for expected, actual in scalar_checks:
        if not expected:
            continue
        norm_actual = (actual or "").strip().lower()
        if not norm_actual or norm_actual not in _norm_lower_set(expected):
            return False

    sequence_checks: tuple[tuple[list[str], Sequence[str]], ...] = (
        (when.labels, labels),
        (when.classification, classifications),
    )
    for expected, actual_seq in sequence_checks:
        if not expected:
            continue
        if not _norm_lower_set(actual_seq).intersection(_norm_lower_set(expected)):
            return False

    return True


# ---------------------------------------------------------------------------
# Input Validation
# ---------------------------------------------------------------------------


def validate_action_inputs(
    action: CustomActionConfig,
    submitted: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Validate and normalize user-submitted inputs against *action.inputs*.

    Raises:
        CustomActionValidationError: On unknown keys, wrong types, invalid select
            options, or missing required inputs.
    """
    if submitted is None:
        raw_inputs: dict[str, Any] = {}
    elif isinstance(submitted, Mapping):
        raw_inputs = dict(submitted)
    else:
        raise CustomActionValidationError("Action inputs must be a JSON object")

    declared = {inp.name: inp for inp in action.inputs}
    unknown = sorted(key for key in raw_inputs if key not in declared)
    if unknown:
        raise CustomActionValidationError(
            f"Unknown action input(s): {', '.join(unknown)}"
        )

    validated: dict[str, Any] = {}
    for inp in action.inputs:
        provided = inp.name in raw_inputs and raw_inputs[inp.name] is not None
        raw_val = raw_inputs[inp.name] if provided else None

        if inp.type == "checkbox":
            if not provided:
                if inp.required:
                    raise CustomActionValidationError(
                        f"Input '{inp.label}' is required"
                    )
                validated[inp.name] = (
                    bool(inp.default) if inp.default is not None else False
                )
            else:
                if not isinstance(raw_val, bool):
                    raise CustomActionValidationError(
                        f"Input '{inp.label}' must be a boolean"
                    )
                validated[inp.name] = raw_val

        elif inp.type == "password":
            if not provided:
                val_str = ""
            else:
                if not isinstance(raw_val, str):
                    raise CustomActionValidationError(
                        f"Input '{inp.label}' must be a string"
                    )
                val_str = raw_val
            if inp.required and not val_str:
                raise CustomActionValidationError(f"Input '{inp.label}' is required")
            validated[inp.name] = val_str

        elif inp.type == "select":
            if not provided:
                val_str = inp.default if isinstance(inp.default, str) else ""
            else:
                if not isinstance(raw_val, str):
                    raise CustomActionValidationError(
                        f"Input '{inp.label}' must be a string"
                    )
                val_str = raw_val
            val_str = val_str.strip()
            if inp.required and not val_str:
                raise CustomActionValidationError(f"Input '{inp.label}' is required")
            if val_str and val_str not in inp.options:
                raise CustomActionValidationError(
                    f"Input '{inp.label}' must be one of: {', '.join(inp.options)}"
                )
            validated[inp.name] = val_str

        else:  # text
            if not provided:
                val_str = inp.default if isinstance(inp.default, str) else ""
            else:
                if not isinstance(raw_val, str):
                    raise CustomActionValidationError(
                        f"Input '{inp.label}' must be a string"
                    )
                val_str = raw_val
            val_str = val_str.strip()
            if inp.required and not val_str:
                raise CustomActionValidationError(f"Input '{inp.label}' is required")
            validated[inp.name] = val_str

    return validated


# ---------------------------------------------------------------------------
# Caller-Only Credentials Builder
# ---------------------------------------------------------------------------


def build_caller_credentials(
    action: CustomActionConfig,
    *,
    user_tokens: Mapping[str, str],
    has_profile: bool,
    settings: Settings,
) -> dict[str, Any]:
    """Assemble forwarded credentials exclusively from the caller's own tokens.

    Server settings supply only non-sensitive tracker configuration (URLs, cloud
    ID, OAuth client ID, project key) — never deployment secrets.

    Raises:
        MissingCallerCredentialError: When the caller lacks a profile or any
            requested tracker credential.
    """
    if not action.forward_caller_tokens:
        return {}

    creds: dict[str, Any] = {}
    for token_type in action.forward_caller_tokens:
        label = _TOKEN_DISPLAY_LABELS[token_type]
        if not has_profile:
            raise MissingCallerCredentialError(
                tracker_credential_message(label, has_profile=False)
            )

        if token_type == "github":
            token = (user_tokens.get("github_token") or "").strip()
            if not token:
                raise MissingCallerCredentialError(
                    tracker_credential_message("GitHub", has_profile=True)
                )
            creds["github"] = {"token": token}

        elif token_type == "gitlab":
            token = (user_tokens.get("gitlab_token") or "").strip()
            if not token:
                raise MissingCallerCredentialError(
                    tracker_credential_message("GitLab", has_profile=True)
                )
            creds["gitlab"] = {"token": token}

        elif token_type == "jira":
            jira_sa_token = (user_tokens.get("jira_sa_token") or "").strip()
            jira_token = (user_tokens.get("jira_token") or "").strip()
            jira_email = (user_tokens.get("jira_email") or "").strip()
            site_url = (settings.jira_site_url or "").strip()
            project_key = (settings.jira_project_key or "").strip()

            if jira_sa_token:
                kind = classify_jira_secret(jira_sa_token) or "sa"
                jira_entry: dict[str, str] = {
                    "auth_type": kind,
                    "sa_token": jira_sa_token,
                    "site_url": site_url,
                    "cloud_id": (settings.atlassian_oauth_cloud_id or "").strip(),
                    "project_key": project_key,
                }
                if kind == "oauth":
                    jira_entry["client_id"] = (
                        settings.atlassian_oauth_client_id or ""
                    ).strip()
                creds["jira"] = jira_entry
            elif jira_token and jira_email:
                creds["jira"] = {
                    "auth_type": "basic",
                    "email": jira_email,
                    "token": jira_token,
                    "url": (settings.jira_cloud_url or "").strip() or site_url,
                    "site_url": site_url,
                    "project_key": project_key,
                }
            elif jira_token:
                creds["jira"] = {
                    "auth_type": "pat",
                    "token": jira_token,
                    "url": (settings.jira_server_url or "").strip() or site_url,
                    "site_url": site_url,
                    "project_key": project_key,
                }
            else:
                raise MissingCallerCredentialError(
                    tracker_credential_message("Jira", has_profile=True)
                )

    return creds


# ---------------------------------------------------------------------------
# Async HTTP Executor
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ActionLink:
    """Validated HTTP(S) link returned by a custom action endpoint."""

    label: str
    url: str


@dataclass(frozen=True, slots=True)
class CustomActionExecutionResult:
    """Normalized response from invoking a custom action endpoint."""

    ok: bool
    message: str
    links: list[ActionLink]
    status_code: int


def _extract_error_message(raw_bytes: bytes) -> str:
    """Extract a sanitized ``message`` or ``detail`` field from a JSON error body."""
    if not raw_bytes:
        return ""
    try:
        parsed = json.loads(raw_bytes)
    except ValueError, UnicodeDecodeError:
        return ""
    if not isinstance(parsed, dict):
        return ""
    for key in ("message", "detail"):
        val = parsed.get(key)
        if val is not None and not isinstance(val, (dict, list)):
            cleaned = strip_nonprintable(str(val)).strip()
            if cleaned:
                return cleaned
    return ""


async def execute_custom_action(
    resolved: ResolvedCustomAction,
    *,
    actor: str,
    job_payload: dict[str, Any],
    failure_payload: dict[str, Any] | None,
    inputs: dict[str, Any],
    caller_credentials: dict[str, Any],
    http_allowlist: str = "",
) -> CustomActionExecutionResult:
    """POST the custom action payload to its configured endpoint and parse the reply.

    Validates the target URL immediately before dispatch, disables redirects,
    caps the response body at ``MAX_RESPONSE_BYTES``, sanitizes returned links,
    and never logs inputs, caller credentials, or action secrets.
    """
    config = resolved.config
    target_url = validate_action_target_url(
        config.url,
        http_allowlist=http_allowlist,
        forward_caller_tokens=config.forward_caller_tokens,
    )

    body: dict[str, Any] = {
        "action_id": config.id,
        "actor": actor,
        "job": job_payload,
        "inputs": inputs,
    }
    if failure_payload is not None:
        body["failure"] = failure_payload
    if config.forward_caller_tokens:
        body["caller_credentials"] = caller_credentials

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if resolved.secret:
        headers[ACTION_SECRET_HEADER] = resolved.secret

    job_id = job_payload.get("job_id") or job_payload.get("id") or ""

    try:
        async with (
            httpx.AsyncClient(
                timeout=config.timeout,
                follow_redirects=False,
            ) as client,
            client.stream(
                "POST",
                target_url,
                json=body,
                headers=headers,
            ) as resp,
        ):
            status_code = resp.status_code
            if 300 <= status_code < 400:
                raise CustomActionTransportError(
                    "Custom action endpoint returned a redirect, which is not permitted"
                )
            buf = bytearray()
            async for chunk in resp.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > MAX_RESPONSE_BYTES:
                    raise CustomActionTransportError(
                        f"Custom action endpoint response exceeded {MAX_RESPONSE_BYTES} bytes"
                    )
            raw_bytes = bytes(buf)
    except CustomActionError:
        raise
    except httpx.TimeoutException as exc:
        logger.warning(
            "Custom action timed out: action_id=%s job_id=%s timeout=%ds",
            config.id,
            job_id,
            config.timeout,
        )
        raise CustomActionTransportError(
            f"Custom action endpoint timed out after {config.timeout}s"
        ) from exc
    except httpx.HTTPError as exc:
        logger.warning(
            "Custom action connection failed: action_id=%s job_id=%s",
            config.id,
            job_id,
        )
        raise CustomActionTransportError(
            "Failed to connect to custom action endpoint"
        ) from exc

    if not (200 <= status_code < 300):
        err_msg = _extract_error_message(raw_bytes)
        logger.warning(
            "Custom action non-2xx: action_id=%s job_id=%s status=%d",
            config.id,
            job_id,
            status_code,
        )
        detail = (
            f"Custom action endpoint returned HTTP {status_code}: {err_msg}"
            if err_msg
            else f"Custom action endpoint returned HTTP {status_code}"
        )
        raise CustomActionTransportError(detail)

    try:
        data = json.loads(raw_bytes)
    except (ValueError, UnicodeDecodeError) as exc:
        raise CustomActionTransportError(
            "Custom action endpoint returned invalid JSON"
        ) from exc

    if not isinstance(data, dict):
        raise CustomActionTransportError(
            "Custom action endpoint response must be a JSON object"
        )

    ok = bool(data.get("ok", True))
    message = strip_nonprintable(str(data.get("message", "") or "")).strip()

    links: list[ActionLink] = []
    raw_links = data.get("links")
    if isinstance(raw_links, list):
        for item in raw_links:
            if not isinstance(item, dict):
                continue
            raw_label = item.get("label")
            raw_url = item.get("url")
            if not isinstance(raw_label, str) or not isinstance(raw_url, str):
                continue
            clean_label = strip_nonprintable(raw_label).strip()
            clean_url = sanitize_http_href(raw_url)
            if clean_label and clean_url:
                links.append(ActionLink(label=clean_label, url=clean_url))

    logger.info(
        "Custom action completed: action_id=%s job_id=%s status=%d ok=%s links=%d",
        config.id,
        job_id,
        status_code,
        ok,
        len(links),
    )
    return CustomActionExecutionResult(
        ok=ok,
        message=message,
        links=links,
        status_code=status_code,
    )
