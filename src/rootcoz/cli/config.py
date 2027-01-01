"""rootcoz CLI configuration file support.

Loads named server configurations from $XDG_CONFIG_HOME/rootcoz/config.toml
(defaults to ~/.config/rootcoz/config.toml when XDG_CONFIG_HOME is unset).
"""

import json
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_xdg = os.environ.get("XDG_CONFIG_HOME", "")
_XDG_CONFIG_HOME = Path(_xdg) if _xdg else Path.home() / ".config"
CONFIG_DIR = _XDG_CONFIG_HOME / "rootcoz"
CONFIG_FILE = CONFIG_DIR / "config.toml"


@dataclass
class ServerConfig:
    """A named server entry from the config file."""

    url: str
    username: str = ""
    no_verify_ssl: bool = False
    # Jenkins
    jenkins_url: str = ""
    jenkins_user: str = ""
    jenkins_password: str = ""
    jenkins_ssl_verify: bool | None = None
    jenkins_timeout: int = 0  # 0 means use server default
    # Tests
    tests_repo_url: str = ""
    tests_repo_token: str = ""
    # AI
    ai_provider: str = ""
    ai_model: str = ""
    ai_thinking_level: str = ""
    ai_call_timeout: int = 0  # 0 means use server default
    max_concurrent_ai_calls: int = 0  # 0 means use server default
    # Jira — per-method URLs are Server Settings only. The tracker credential
    # itself is never a config key: it is the account token saved in Profile
    # Settings, read by the server.
    atlassian_oauth_cloud_id: str = ""
    jira_site_url: str = ""
    jira_project_key: str = ""
    jira_security_level: str = ""
    jira_max_results: int = 0  # 0 means use server default
    enable_jira: bool | None = None
    # GitHub
    github_token: str = ""
    github_repo_url: str = ""
    # GitLab
    gitlab_repo_url: str = ""
    # Cross-forge default repo override for issue creation
    issue_repo_url: str = ""
    # Peer analysis
    peers: str = ""  # "provider:model,provider:model" format
    peer_analysis_max_rounds: int = 0  # 0 = not set, use server default
    # Additional repositories for AI analysis context (legacy key: additional_repos)
    analysis_repos: list[dict[str, Any]] | None = None
    # Target repositories for PR/MR creation in chat (cloned only in chat)
    fix_target_repos: list[dict[str, Any]] | None = None
    fix_target_include_analysis_repos: bool | None = None
    # Jenkins job monitoring
    wait_for_completion: bool | None = None
    poll_interval_minutes: int = 0  # 0 means use server default
    max_wait_minutes: int = 0  # 0 means use server default
    # Prow
    prow_url: str = ""
    gcs_bucket: str = ""
    # Greenwave exporter push default (optional additional WaiverDB comment
    # for `rootcoz push --plugin greenwave`, appended on a new line after the
    # server's admin-generated waiver comment; when `--waiver-comment` is
    # omitted, uses this value if non-empty; pass `--waiver-comment ""` to
    # suppress this value and send only the server's admin-generated comment)
    greenwave_waiver_comment: str = ""
    # Job metadata labels (comma-separated); merged into job_metadata.labels on analyze
    labels: str = ""
    # Authentication
    api_key: str = ""  # API key for authentication (user or admin)


def _validate_section_server_field(
    section: dict[str, Any], section_name: str, config_path: Path
) -> None:
    """Validate the ``server`` field inside a config section.

    Raises ``ValueError`` when the field is present but not a non-empty string.
    """
    server = section.get("server")
    if server is not None and (
        not isinstance(server, str) or not server.strip() or server != server.strip()
    ):
        raise ValueError(
            f"Invalid config in {config_path}: '{section_name}.server' must be a non-empty, trimmed string, "
            f"got {type(server).__name__}"
        )


def load_config(path: Path | None = None) -> dict[str, Any]:
    """Load config from TOML file.

    Args:
        path: Override config file path (used by tests). Defaults to
            ~/.config/rootcoz/config.toml.

    Returns:
        Parsed TOML as a dict, or empty dict if file does not exist.
    """
    config_path = path or CONFIG_FILE
    if not config_path.exists():
        return {}
    try:
        with open(config_path, "rb") as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"Invalid TOML in {config_path}: {e}") from e

    if not isinstance(data, dict):
        raise TypeError(
            f"Invalid config in {config_path}: top-level value must be a mapping, "
            f"got {type(data).__name__}"
        )

    default = data.get("default")
    if default is not None and not isinstance(default, dict):
        raise ValueError(
            f"Invalid config in {config_path}: 'default' must be a mapping, "
            f"got {type(default).__name__}"
        )
    if default is not None:
        _validate_section_server_field(default, "default", config_path)

    defaults = data.get("defaults")
    if defaults is not None and not isinstance(defaults, dict):
        raise ValueError(
            f"Invalid config in {config_path}: 'defaults' must be a mapping, "
            f"got {type(defaults).__name__}"
        )
    if defaults is not None and "server" in defaults:
        raise ValueError(
            f"Invalid config in {config_path}: 'defaults.server' is not supported; use [default].server"
        )

    servers = data.get("servers")
    if servers is not None:
        if not isinstance(servers, dict):
            raise ValueError(
                f"Invalid config in {config_path}: 'servers' must be a mapping, "
                f"got {type(servers).__name__}"
            )
        for name, entry in servers.items():
            if not isinstance(entry, dict):
                raise TypeError(
                    f"Invalid config in {config_path}: servers.{name} must be a mapping, "
                    f"got {type(entry).__name__}"
                )
            merged = _merge_server_dict(defaults or {}, entry)
            url = merged.get("url")
            if not isinstance(url, str) or not url.strip() or url != url.strip():
                raise ValueError(
                    f"Invalid config in {config_path}: servers.{name}.url must be a non-empty, trimmed string"
                )

    return data


def get_default_server_name(config: dict[str, Any] | None = None) -> str:
    """Return the default server name from config.

    Args:
        config: Pre-loaded config dict. If None, loads from disk.

    Returns:
        Default server name, or empty string if not set.
    """
    if config is None:
        config = load_config()
    return config.get("default", {}).get("server", "")


def _validated_str(data: dict[str, Any], key: str) -> str:
    """Extract a string value from *data*, raising on type mismatch.

    ``None`` is treated as the empty-string default so that explicit
    ``key = None`` in TOML doesn't crash downstream code.
    """
    value = data.get(key, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TypeError(f"Invalid config: '{key}' must be a string")
    return value


def _validated_int(data: dict[str, Any], key: str) -> int:
    """Extract an integer value from *data*, raising on type mismatch.

    ``None`` is treated as ``0`` (server default).  Booleans are rejected
    even though ``bool`` is a subclass of ``int`` in Python.
    """
    value = data.get(key, 0)
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"Invalid config: '{key}' must be an integer")
    return value


def _validated_non_negative_int(data: dict[str, Any], key: str) -> int:
    value = _validated_int(data, key)
    if value < 0:
        raise ValueError(f"Invalid config: '{key}' must be a non-negative integer")
    return value


def _validated_repo_list(data: dict[str, Any], key: str) -> list[dict[str, Any]] | None:
    """Extract a repo list from *data* (string spec or TOML list of dicts/strings)."""
    if key not in data or data[key] is None:
        return None
    from rootcoz.config import parse_additional_repos

    value = data[key]
    if isinstance(value, str):
        return parse_additional_repos(value) if value.strip() else []
    if isinstance(value, list):
        if not value:
            return []
        if all(isinstance(item, dict) for item in value):
            return parse_additional_repos(json.dumps(value))
        if all(isinstance(item, str) for item in value):
            parsed: list[dict[str, Any]] = []
            for raw_item in value:
                if not raw_item.strip():
                    raise ValueError(f"Invalid config: empty entry in '{key}'")
                parsed.extend(parse_additional_repos(raw_item))
            names = [entry["name"] for entry in parsed]
            dupes = sorted({n for n in names if names.count(n) > 1})
            if dupes:
                raise ValueError(f"Duplicate additional repo names: {', '.join(dupes)}")
            return parsed
        raise TypeError(
            f"Invalid config: '{key}' must be a string or list of repo entries"
        )
    raise TypeError(f"Invalid config: '{key}' must be a string or list of repo entries")


def _validated_optional_bool(data: dict[str, Any], key: str) -> bool | None:
    """Extract an optional boolean value from *data*, raising on type mismatch."""
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise TypeError(f"Invalid config: '{key}' must be a boolean")
    return value


def _server_config_from_dict(data: dict[str, Any]) -> ServerConfig:
    """Build a ServerConfig from a TOML server dict.

    Args:
        data: The TOML dict for a single ``[servers.<name>]`` section.

    Returns:
        A fully populated ServerConfig.
    """
    return ServerConfig(
        url=data.get("url", ""),
        username=data.get("username", ""),
        no_verify_ssl=data.get("no_verify_ssl", False),
        # Jenkins
        jenkins_url=data.get("jenkins_url", ""),
        jenkins_user=data.get("jenkins_user", ""),
        jenkins_password=data.get("jenkins_password", ""),
        jenkins_ssl_verify=data.get("jenkins_ssl_verify"),
        jenkins_timeout=_validated_non_negative_int(data, "jenkins_timeout"),
        # Tests
        tests_repo_url=data.get("tests_repo_url", ""),
        tests_repo_token=data.get("tests_repo_token", ""),
        # AI
        ai_provider=data.get("ai_provider", ""),
        ai_model=data.get("ai_model", ""),
        ai_thinking_level=_validated_str(data, "ai_thinking_level"),
        ai_call_timeout=data.get("ai_call_timeout", 0),
        max_concurrent_ai_calls=_validated_non_negative_int(
            data, "max_concurrent_ai_calls"
        ),
        # Peer analysis
        peers=_validated_str(data, "peers"),
        peer_analysis_max_rounds=_validated_int(data, "peer_analysis_max_rounds"),
        # Analysis repos (fall back to deprecated additional_repos key; canonical wins)
        analysis_repos=(
            _validated_repo_list(data, "analysis_repos")
            if "analysis_repos" in data
            else _validated_repo_list(data, "additional_repos")
        ),
        # Target repos for chat PR/MR creation
        fix_target_repos=_validated_repo_list(data, "fix_target_repos"),
        fix_target_include_analysis_repos=_validated_optional_bool(
            data, "fix_target_include_analysis_repos"
        ),
        # Jira
        atlassian_oauth_cloud_id=data.get("atlassian_oauth_cloud_id", ""),
        jira_site_url=data.get("jira_site_url", ""),
        jira_project_key=data.get("jira_project_key", ""),
        jira_security_level=_validated_str(data, "jira_security_level"),
        jira_max_results=data.get("jira_max_results", 0),
        enable_jira=data.get("enable_jira"),
        # GitHub
        github_token=data.get("github_token", ""),
        github_repo_url=_validated_str(data, "github_repo_url"),
        # GitLab
        gitlab_repo_url=_validated_str(data, "gitlab_repo_url"),
        # Cross-forge default repo override for issue creation
        issue_repo_url=_validated_str(data, "issue_repo_url"),
        # Jenkins job monitoring
        wait_for_completion=data.get("wait_for_completion"),
        poll_interval_minutes=data.get("poll_interval_minutes", 0),
        max_wait_minutes=data.get("max_wait_minutes", 0),
        # Prow
        prow_url=data.get("prow_url", ""),
        gcs_bucket=data.get("gcs_bucket", ""),
        # Greenwave push default (used by `rootcoz push --plugin greenwave`)
        greenwave_waiver_comment=_validated_str(data, "greenwave_waiver_comment"),
        # Job metadata labels (fall back to legacy metadata_labels key)
        labels=_validated_str(data, "labels")
        if "labels" in data
        else _validated_str(data, "metadata_labels"),
        # Admin authentication
        api_key=data.get("api_key", ""),
    )


def get_server_config(
    name: str | None = None,
    config: dict[str, Any] | None = None,
) -> ServerConfig | None:
    """Look up a named server, falling back to the default.

    Global ``[defaults]`` values are merged first, then server-specific
    values override them.

    Args:
        name: Server name to look up. If None, uses the default.
        config: Pre-loaded config dict. If None, loads from disk.

    Returns:
        ServerConfig if found, None otherwise.
    """
    if config is None:
        config = load_config()
    if not config:
        return None

    server_name = name or get_default_server_name(config)
    if not server_name:
        return None

    server_data = config.get("servers", {}).get(server_name)
    if server_data is None:
        return None

    return _build_server_config(config.get("defaults", {}), server_data)


def _merge_server_dict(
    defaults: dict[str, Any], overrides: dict[str, Any]
) -> dict[str, Any]:
    """Merge default settings with per-server overrides."""
    return {**defaults, **overrides}


def _build_server_config(
    defaults: dict[str, Any], overrides: dict[str, Any]
) -> ServerConfig:
    """Merge defaults with per-server overrides and build a ServerConfig."""
    return _server_config_from_dict(_merge_server_dict(defaults, overrides))


def list_servers(config: dict[str, Any] | None = None) -> dict[str, ServerConfig]:
    """Return all configured servers.

    Global ``[defaults]`` values are merged into each server entry.

    Args:
        config: Pre-loaded config dict. If None, loads from disk.

    Returns:
        Mapping of server name to ServerConfig.
    """
    if config is None:
        config = load_config()
    defaults = config.get("defaults", {})
    result: dict[str, ServerConfig] = {}
    for name, data in config.get("servers", {}).items():
        result[name] = _build_server_config(defaults, data)
    return result
