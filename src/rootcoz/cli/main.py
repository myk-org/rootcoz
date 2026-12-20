"""rootcoz -- CLI tool for the rootcoz REST API."""

import csv
import errno
import json as json_mod
import logging
import os
import shlex
import socket
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

import click
import typer
import yaml
from click.core import ParameterSource

from rootcoz.cli.client import RootCozClient, RootCozError, sanitize_terminal_text
from rootcoz.cli.config import (
    CONFIG_FILE,
    ServerConfig,
    get_default_server_name,
    get_server_config,
    list_servers,
    load_config,
)
from rootcoz.cli.output import print_output
from rootcoz.config import (
    MAX_GREENWAVE_TESTCASES,
    MAX_SAFE_BUILD_NUMBER,
    MAX_WAIVER_TESTCASE_LEN,
    RESULTS_RETENTION_DAYS_MAX,
    SQLITE_INT_MAX,
    parse_additional_repos,
    parse_peer_configs,
)
from rootcoz.custom_actions import INPUT_NAME_RE
from rootcoz.job_filters import FILTER_PRESET_PAGES, TEST_NAME_MODES
from rootcoz.storage import (
    MAX_INCOMPLETE_LIST_LIMIT,
    VALID_CREDENTIAL_SOURCES,
    VALID_ROLES,
)
from rootcoz.utils import default_backup_filename, single_line_diagnostic

# -- App and sub-command groups -----------------------------------------------


class _RootCozGroup(typer.core.TyperGroup):
    """Preserve subcommand args across Click's Group.invoke clear so --help works config-free."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        rest = super().parse_args(ctx, args)
        ctx.meta["subcommand_args"] = list(ctx.args)
        return rest


app = typer.Typer(
    name="rootcoz",
    help="CLI for the rootcoz REST API.",
    no_args_is_help=True,
    cls=_RootCozGroup,
)

results_app = typer.Typer(help="Manage analysis results.", no_args_is_help=True)
history_app = typer.Typer(help="Query failure history.", no_args_is_help=True)
comments_app = typer.Typer(
    help="Manage comments on test failures.", no_args_is_help=True
)
classifications_app = typer.Typer(
    help="List test classifications.", no_args_is_help=True
)
config_app = typer.Typer(help="Manage rootcoz configuration.")
filter_presets_app = typer.Typer(
    help="Manage saved filter presets (personal and server).",
    no_args_is_help=True,
)
auth_app = typer.Typer(help="Authentication commands.", no_args_is_help=True)
ai_keys_app = typer.Typer(help="Manage your AI provider keys.", no_args_is_help=True)
user_app = typer.Typer(help="Manage your own account.", no_args_is_help=True)
user_tokens_app = typer.Typer(
    help="Manage and test tracker tokens saved in your account.", no_args_is_help=True
)
admin_app = typer.Typer(help="Admin management commands.", no_args_is_help=True)
admin_users_app = typer.Typer(help="Manage admin users.", no_args_is_help=True)
admin_settings_app = typer.Typer(help="Manage server settings.", no_args_is_help=True)
admin_tag_facets_app = typer.Typer(
    help="Manage admin-defined tag facets.", no_args_is_help=True
)
admin_custom_actions_app = typer.Typer(
    help="Manage admin custom HTTP actions.", no_args_is_help=True
)
filters_app = typer.Typer(
    help="Inspect filter dimensions and tag facets.", no_args_is_help=True
)
admin_models_app = typer.Typer(help="Manage AI models.", no_args_is_help=True)
admin_server_providers_app = typer.Typer(
    help="Manage server AI provider keys.", no_args_is_help=True
)

metadata_app = typer.Typer(help="Manage job metadata.", no_args_is_help=True)
failure_app = typer.Typer(
    help="Look up and re-analyze individual failures.", no_args_is_help=True
)
chat_app = typer.Typer(help="Chat with AI about analyzed jobs.", no_args_is_help=True)
reports_app = typer.Typer(
    help="Analytics reports (requires admin or can_view_reports).",
    no_args_is_help=True,
)

app.add_typer(results_app, name="results")
app.add_typer(history_app, name="history")
app.add_typer(comments_app, name="comments")
app.add_typer(classifications_app, name="classifications")
app.add_typer(metadata_app, name="metadata")
app.add_typer(failure_app, name="failure")
app.add_typer(chat_app, name="chat")
app.add_typer(reports_app, name="reports")
app.add_typer(filters_app, name="filters")
app.add_typer(config_app, name="config")
config_app.add_typer(filter_presets_app, name="filter-presets")
app.add_typer(auth_app, name="auth")
auth_app.add_typer(ai_keys_app, name="ai-keys")
app.add_typer(user_app, name="user")
user_app.add_typer(user_tokens_app, name="tokens")
app.add_typer(admin_app, name="admin")
admin_app.add_typer(admin_users_app, name="users")
admin_app.add_typer(admin_settings_app, name="settings")
admin_app.add_typer(admin_tag_facets_app, name="tag-facets")
admin_app.add_typer(admin_custom_actions_app, name="custom-actions")
admin_app.add_typer(admin_models_app, name="models")
admin_app.add_typer(admin_server_providers_app, name="server-providers")

# -- Global state managed via app callback ------------------------------------

_state: dict[str, Any] = {}

# Shared option definition reused across leaf commands so --json works
# both globally (before the subcommand) and per-command (after it).
_JSON_OPTION = typer.Option(False, "--json", help="Output as JSON instead of table.")

# Settings export/import options (#361) — module-level singletons so ruff's
# B008 accepts them as argument defaults (None/... defaults get flagged).
_EXPORT_OUTPUT_OPTION = typer.Option(
    None, "--output", "-o", help="Write the JSON document to a file instead of stdout."
)
_IMPORT_INPUT_OPTION = typer.Option(
    ..., "--input", "-i", help="Settings export JSON file to import."
)

# Config subcommands that require a server connection (all others are local-only).
_SERVER_CONFIG_SUBCOMMANDS = frozenset({"defaults", "filter-presets"})


def _split_csv(value: str) -> list[str]:
    """Split a comma-separated string into a stripped, non-empty list."""
    return [part.strip() for part in value.split(",") if part.strip()]


_TAG_OPTION = typer.Option([], "--tag", help="Tag for categorization (repeatable).")
_AUDIT_ACTION_OPTION = typer.Option(
    [], "--action", help="Filter by action id (repeatable)."
)
_ANALYZE_LABEL_OPTION = typer.Option(
    [],
    "--label",
    "-l",
    help="Job metadata label to merge on analyze (repeatable). Distinct from --tag.",
)
_WAIVER_TESTCASE_OPTION = typer.Option(
    [],
    "--waiver-testcase",
    help=(
        "WaiverDB gating testcase name to attach to this job (repeatable; "
        "requires all 4 --waiver-* options)."
    ),
)

# ---------------------------------------------------------------------------
# Shared analysis option types (used by analyze and future CI source backends)
# ---------------------------------------------------------------------------
_NameOpt = Annotated[
    str,
    typer.Option(
        "--name",
        "-n",
        help="Display name for this analysis on the dashboard.",
    ),
]
_ProviderOpt = Annotated[
    str,
    typer.Option(
        "--provider",
        help="Exact AI provider ID discovered from Pi-sidecar.",
    ),
]
_ModelOpt = Annotated[str, typer.Option("--model", help="AI model to use.")]
_AiThinkingLevelOpt = Annotated[
    str,
    typer.Option(
        "--ai-thinking-level",
        envvar="AI_THINKING_LEVEL",
        help="AI thinking level for reasoning models (off, minimal, low, medium, high, xhigh, max).",
    ),
]
_JiraToggleOpt = Annotated[
    bool | None,
    typer.Option(
        "--jira/--no-jira",
        help="Enable/disable Jira integration.",
    ),
]
_TestsRepoUrlOpt = Annotated[
    str,
    typer.Option(
        "--tests-repo-url",
        envvar="TESTS_REPO_URL",
        help="Tests repository URL.",
    ),
]
_TestsRepoTokenOpt = Annotated[
    str,
    typer.Option(
        "--tests-repo-token",
        envvar="TESTS_REPO_TOKEN",
        help="Token for cloning private tests repository.",
    ),
]
# NOTE: no per-request Jira credential or URL options here — each Jira
# auth method's URL and credentials are Server Settings only. Per-user
# tokens for bug creation/listing commands use their own
# --jira-token/--jira-email/--jira-sa-token options.
_AtlassianCloudIdOpt = Annotated[
    str,
    typer.Option(
        "--atlassian-oauth-cloud-id",
        envvar="ATLASSIAN_OAUTH_CLOUD_ID",
        help="Atlassian cloud ID for the service account connection.",
    ),
]
_JiraSiteUrlOpt = Annotated[
    str,
    typer.Option(
        "--jira-site-url",
        envvar="JIRA_SITE_URL",
        help=(
            "Atlassian site URL for Jira browse links "
            "(e.g. https://<site>.atlassian.net — never the api.atlassian.com gateway)."
        ),
    ),
]
_JiraProjectKeyOpt = Annotated[
    str,
    typer.Option(
        "--jira-project-key",
        envvar="JIRA_PROJECT_KEY",
        help="Jira project key to scope searches.",
    ),
]
_JiraMaxResultsOpt = Annotated[
    int | None,
    typer.Option(
        "--jira-max-results",
        help="Max Jira search results.",
    ),
]
_GithubTokenOpt = Annotated[
    str,
    typer.Option(
        "--github-token",
        envvar="GITHUB_TOKEN",
        help="GitHub API token.",
    ),
]
_AiCallTimeoutOpt = Annotated[
    int | None,
    typer.Option(
        "--ai-call-timeout",
        help="AI timeout in minutes.",
    ),
]
_RawPromptOpt = Annotated[
    str,
    typer.Option(
        "--raw-prompt",
        help="Raw prompt to append as additional AI instructions.",
    ),
]
_IssuePromptOpt = Annotated[
    str,
    typer.Option(
        "--issue-prompt",
        help="Custom issue generation prompt (overrides .rootcoz/ROOTCOZ_ISSUE_PROMPT.md from test repo)",
    ),
]
_PeersOpt = Annotated[
    str,
    typer.Option(
        "--peers",
        help='Peer AI configs as "provider:model[:thinking=level],..." '
        '(e.g. "claude:claude-sonnet-4-6:thinking=high,gemini:gemini-2.5-pro").',
    ),
]
_PeerMaxRoundsOpt = Annotated[
    int | None,
    typer.Option(
        "--peer-analysis-max-rounds",
        help="Maximum debate rounds (1-10, default: 3).",
    ),
]
_AdditionalReposOpt = Annotated[
    str,
    typer.Option(
        "--additional-repos",
        help='Additional repos for AI context as "name:url,name:url" '
        '(e.g. "infra:https://github.com/org/infra,product:https://github.com/org/product").',
    ),
]
_MaxConcurrentOpt = Annotated[
    int,
    typer.Option(
        "--max-concurrent",
        help="Max concurrent AI calls (0 = no CLI override; config or server default will be used).",
    ),
]
_LABEL_FILTER_OPTION = typer.Option(
    [], "--label", "-l", help="Filter by label (can repeat)."
)
_LABEL_SET_OPTION = typer.Option([], "--label", "-l", help="Label (can repeat).")
_STATUS_FILTER_OPTION = typer.Option(
    [],
    "--status",
    "-s",
    help="Filter by status (passed, skipped, failed). Can repeat.",
)
_JOB_IDS_ARGUMENT = typer.Argument(default=None, help="Job ID(s) to delete.")
_HTML_FILE_ARGUMENT = typer.Argument(help="Path to the HTML file to upload.")
_BULK_DELETE_BATCH_SIZE = 500


def _set_json(json_output: bool) -> None:
    """Set JSON mode from a per-command --json flag."""
    if json_output:
        _state["json"] = True


def _get_client(server_url: str = "", username: str = "") -> RootCozClient:
    """Build (or return cached) RootCozClient from global state."""
    url = server_url or _state.get("server_url", "")
    uname = username or _state.get("username", "")
    verify_ssl = not _state.get("no_verify_ssl", False)
    api_key = _state.get("api_key", "")
    return RootCozClient(
        server_url=url, username=uname, verify_ssl=verify_ssl, api_key=api_key
    )


def _handle_error(err: RootCozError, *, admin_only: bool = True) -> None:
    """Print a RootCozError and exit with code 1."""
    typer.echo(f"Error: {err}", err=True)
    if err.status_code == 401:
        hint = (
            "Hint: Use --api-key or set ROOTCOZ_API_KEY to authenticate as admin."
            if admin_only
            else "Hint: Use --api-key or set ROOTCOZ_API_KEY to authenticate."
        )
        typer.echo(hint, err=True)
    elif err.status_code == 403:
        detail = err.detail.lower() if err.detail else ""
        if "allow list" in detail:
            typer.echo(
                "Hint: Your user is not on the server's allow list. Contact an administrator.",
                err=True,
            )
        elif "can_view_reports" in detail:
            typer.echo(
                "Hint: Ask an administrator to grant can_view_reports "
                "(CLI: rootcoz admin users set-can-view-reports).",
                err=True,
            )
        elif (
            "operator" in detail
            or "reviewer" in detail
            or "authentication required" in detail
        ):
            typer.echo(
                "Hint: This action requires a higher role. Contact an administrator to upgrade your role.",
                err=True,
            )
        elif admin_only:
            typer.echo(
                "Hint: This action requires admin access. Use --api-key or set ROOTCOZ_API_KEY.",
                err=True,
            )
        else:
            typer.echo(
                "Hint: Check your account credentials or permissions with an administrator.",
                err=True,
            )
    raise typer.Exit(code=1)


def _echo_api_key_warning(api_key: str) -> None:
    """Print the one-time API key save warning."""
    typer.echo("\n\u26a0\ufe0f  Save this API key \u2014 you won't see it again!")
    typer.echo(f"API Key: {api_key}")


def _validate_child_scope(child_job_name: str, child_build_number: int) -> None:
    """Validate the ``--child-job`` / ``--child-build`` pair.

    ``--child-build`` is only meaningful with ``--child-job``: the client drops
    the build number when no child job is given, so an unpaired ``--child-build``
    would silently write parent-scoped data.  Every command accepting both
    flags must call this so the guard cannot drift between commands.
    """
    if child_build_number < 0:
        typer.echo("Error: --child-build must be non-negative.", err=True)
        raise typer.Exit(1)
    if child_build_number > 0 and not child_job_name:
        typer.echo("Error: --child-build requires --child-job.", err=True)
        raise typer.Exit(1)


def _require_api_key(key: str, action: str = "Operation") -> None:
    """Exit with error if API key is missing from response."""
    if not key:
        typer.echo(f"Error: {action} succeeded but no API key was returned.", err=True)
        raise typer.Exit(1)


def _run_client_command(
    json_output: bool,
    request_fn: Callable[[RootCozClient], Any],
    *,
    columns: list[str] | None = None,
    labels: dict[str, str] | None = None,
    emit_output: bool = True,
    quiet: bool = False,
) -> Any:
    """Execute a client request with standard json/table scaffolding.

    Handles ``_set_json``, ``_get_client``, ``RootCozError`` handling, and output
    formatting.  Returns the response data for callers that need post-processing.

    When *emit_output* is ``False``, JSON output is still emitted (``--json``
    mode) but human-readable table output is suppressed so callers can print
    bespoke messages instead.  When *quiet* is ``True`` nothing is emitted at
    all — for internal reads (e.g. read-modify-write fetches) whose output
    would otherwise produce a second top-level JSON document.
    """
    _set_json(json_output)
    try:
        data = request_fn(_get_client())
    except RootCozError as err:
        _handle_error(err)
    if quiet:
        return data
    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    elif emit_output:
        print_output(data, columns=columns or [], labels=labels, as_json=False)
    return data


def _resolve_server(
    server: str | None,
    username: str,
    no_verify_ssl: bool | None,
) -> tuple[str, str, bool, ServerConfig | None]:
    """Resolve server URL, username, and SSL setting from CLI/env/config.

    Priority (highest to lowest):
      1. CLI flags / environment variables
      2. Config file ($XDG_CONFIG_HOME/rootcoz/config.toml)

    Args:
        server: Value from --server / ROOTCOZ_SERVER (may be a URL or
            a config server name, or empty).
        username: Value from --user / ROOTCOZ_USERNAME.
        no_verify_ssl: Value from --no-verify-ssl / ROOTCOZ_NO_VERIFY_SSL.
            None means "inherit from config profile".

    Returns:
        (server_url, username, no_verify_ssl, server_config) with config
        defaults applied where CLI/env did not provide a value.
        server_config is the resolved ServerConfig (or None).

    Raises:
        typer.Exit: If no server can be determined.
    """
    if server and server.startswith(("http://", "https://")):
        # Explicit URL -- treat as self-contained; do not inherit profile config.
        return server, username, no_verify_ssl or False, None

    if server:
        # Treat as a config server name.
        cfg = get_server_config(server)
        if not cfg:
            available = ", ".join(list_servers().keys()) or "(none)"
            typer.echo(
                f"Error: Server '{server}' not found in config. "
                f"Available servers: {available}",
                err=True,
            )
            raise typer.Exit(1)
        if not username:
            username = cfg.username
        if no_verify_ssl is None:
            no_verify_ssl = cfg.no_verify_ssl
        return cfg.url, username, no_verify_ssl, cfg

    # No --server / env -- try default from config.
    cfg = get_server_config()
    if cfg:
        if not username:
            username = cfg.username
        if no_verify_ssl is None:
            no_verify_ssl = cfg.no_verify_ssl
        return cfg.url, username, no_verify_ssl, cfg

    typer.echo(
        "Error: No server specified. Use --server, set ROOTCOZ_SERVER, "
        f"or configure {CONFIG_FILE}",
        err=True,
    )
    raise typer.Exit(1)


def _is_subcommand_help_invocation(ctx: typer.Context) -> bool:
    """Return True when Click is completing or rendering help for a subcommand."""
    if ctx.resilient_parsing:
        return True
    if not ctx.invoked_subcommand or not isinstance(ctx.command, click.Group):
        return False
    help_flags = set(ctx.help_option_names) | {"--help", "-h"}
    cmd = ctx.command.get_command(ctx, ctx.invoked_subcommand)
    rem = list(ctx.meta.get("subcommand_args", ctx.args))
    while cmd is not None:
        if not rem and getattr(cmd, "no_args_is_help", False):
            return True
        value_opts: dict[str, int] = {}
        for param in cmd.params:
            if (
                isinstance(param, click.Option)
                and not param.is_flag
                and param.nargs > 0
            ):
                for opt in param.opts:
                    value_opts[opt] = param.nargs
        idx = 0
        next_sub: tuple[click.Command | None, list[str]] | None = None
        while idx < len(rem):
            arg = rem[idx]
            if arg == "--":
                return False
            if arg in help_flags:
                return True
            if arg in value_opts:
                idx += 1 + value_opts[arg]
                continue
            if (
                isinstance(cmd, click.Group)
                and not arg.startswith("-")
                and next_sub is None
            ):
                next_sub = (cmd.get_command(ctx, arg), rem[idx + 1 :])
                break
            idx += 1
        if next_sub is None:
            return False
        cmd, rem = next_sub
    return False


@app.callback()
def main_callback(
    ctx: typer.Context,
    server: str = typer.Option(
        None,
        "--server",
        "-s",
        envvar="ROOTCOZ_SERVER",
        help="Server name from config or URL (required unless configured in config).",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Output as JSON instead of table.",
    ),
    username: str = typer.Option(
        "",
        "--user",
        envvar="ROOTCOZ_USERNAME",
        help="Username displayed in comments and reviews.",
    ),
    api_key: str = typer.Option(
        "",
        "--api-key",
        envvar="ROOTCOZ_API_KEY",
        help="API key for Bearer token authentication (user or admin).",
    ),
    no_verify_ssl: bool | None = typer.Option(
        None,
        "--no-verify-ssl",
        envvar="ROOTCOZ_NO_VERIFY_SSL",
        help="Disable SSL certificate verification for HTTPS connections.",
    ),
    verify_ssl: bool | None = typer.Option(
        None,
        "--verify-ssl",
        help="Force SSL certificate verification on (overrides config profile).",
    ),
    insecure: bool = typer.Option(
        False,
        "--insecure",
        help="Alias for --no-verify-ssl.",
    ),
) -> None:
    """rootcoz -- CLI for the rootcoz REST API."""
    _state["json"] = json_output

    # Merge --insecure / --verify-ssl into no_verify_ssl.
    # --verify-ssl explicitly forces verification on (no_verify_ssl=False).
    # --insecure unconditionally disables verification, overriding env/config.
    if verify_ssl and insecure:
        typer.echo(
            "Error: --verify-ssl and --insecure are mutually exclusive.",
            err=True,
        )
        raise typer.Exit(1)
    if verify_ssl:
        no_verify_ssl = False
    elif insecure:
        no_verify_ssl = True

    if _is_subcommand_help_invocation(ctx):
        return

    # Local-only config subcommands do not require a server connection.
    # 'defaults' needs a server to fetch analysis defaults from the API.
    if ctx.invoked_subcommand == "config":
        # sys.argv parsing: strip flags AND their values by finding
        # positional args (words not starting with '-' that don't follow a flag).
        # NOTE: Keep this flag list in sync with main_callback value-bearing options.
        positional = []
        skip_next = False
        for arg in sys.argv[1:]:
            if skip_next:
                skip_next = False
                continue
            if arg.startswith("-"):
                # Flags like --server, --user take a value argument
                if arg in ("--server", "-s", "--user", "--api-key"):
                    skip_next = True
                continue
            positional.append(arg)
        # positional is e.g. ["config", "defaults"] or ["config", "show"]
        config_sub = positional[1] if len(positional) > 1 else None
        if config_sub not in _SERVER_CONFIG_SUBCOMMANDS:
            return

    server_url, username, no_verify_ssl, cfg = _resolve_server(
        server, username, no_verify_ssl
    )

    _state["server_url"] = server_url
    _state["username"] = username
    _state["no_verify_ssl"] = no_verify_ssl
    _state["server_config"] = cfg

    if api_key:
        _state["api_key"] = api_key
    elif cfg and cfg.api_key:
        _state["api_key"] = cfg.api_key
    else:
        _state["api_key"] = ""


# -- Register -----------------------------------------------------------------


@app.command()
def register(
    username: str = typer.Argument(help="Username to register."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Register a new user and get an API key."""
    result = _run_client_command(
        json_output,
        lambda c: c.register(username=username),
        emit_output=False,
    )
    api_key = result.get("api_key", "")
    _require_api_key(api_key, "Registration")
    if not _state.get("json", False):
        typer.echo(f"Registered: {result.get('username', username)}")
        _echo_api_key_warning(api_key)


# -- Health -------------------------------------------------------------------


@app.command()
def health(
    json_output: bool = _JSON_OPTION,
) -> None:
    """Check server health."""
    _set_json(json_output)
    try:
        data = _get_client().health()
    except RootCozError as exc:
        _handle_error(exc)
    except OSError:
        if _state.get("json", False):
            print_output(
                {"status": "unreachable", "detail": "Server is down or unreachable"},
                columns=[],
                as_json=True,
            )
        else:
            typer.echo("Status: unreachable\n\nServer is down or unreachable.")
        raise typer.Exit(code=1)
    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
        return
    if not _state.get("json", False):
        status = data.get("status", "unknown")
        typer.echo(f"Status: {status}")
        checks = data.get("checks", {})
        if checks:
            typer.echo("\nChecks:")
            for name, check in checks.items():
                detail = check.get("detail", "")
                suffix = f" ({detail})" if detail else ""
                typer.echo(f"  {name}: {check.get('status', 'unknown')}{suffix}")
        error_rates = data.get("error_rates", {})
        if error_rates:
            typer.echo(
                f"\nError rate: {error_rates.get('error_rate', 0):.1%} "
                f"({error_rates.get('total_errors', 0)}/"
                f"{error_rates.get('total_requests', 0)} in "
                f"{error_rates.get('window_seconds', 0):.0f}s window)"
            )


@admin_app.command("component-versions")
def component_versions_cmd(json_output: bool = _JSON_OPTION) -> None:
    """Show installed AI-sidecar component versions. Admin only."""
    _set_json(json_output)
    try:
        data = _get_client().admin_component_versions()
    except RootCozError as exc:
        _handle_error(exc)
    components = data.get("components", {})
    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
        return
    typer.echo("Components:")
    for name, version in components.items():
        typer.echo(f"  {name}: {version if version else 'not installed'}")


admin_db_backup_app = typer.Typer(
    help="Database backup download, schedule status, manual runs, and stored archive management (admin only).",
    invoke_without_command=True,
)
admin_app.add_typer(admin_db_backup_app, name="db-backup")


@admin_db_backup_app.callback()
def admin_db_backup_cmd(
    ctx: typer.Context,
    output: str = typer.Option(
        "",
        "--output",
        "-o",
        help="Destination file path (default: ./rootcoz-results-<UTC>.db.gz), or - for stdout.",
    ),
) -> None:
    """Download an on-demand gzip-compressed SQLite database backup (.db.gz), or run a subcommand."""
    if ctx.invoked_subcommand is not None:
        return
    output_path = output or default_backup_filename()
    try:
        client = _get_client()
        written = client.admin_download_db_backup(output_path)
    except RootCozError as exc:
        _handle_error(exc)
        raise typer.Exit(1)
    if output_path != "-":
        typer.echo(
            f"Saved database backup to {sanitize_terminal_text(output_path)} ({written} bytes)"
        )


@admin_db_backup_app.command("destinations")
def admin_db_backup_destinations_cmd(json_output: bool = _JSON_OPTION) -> None:
    """List registered DB backup destination plugins and readiness. Admin only."""
    _set_json(json_output)
    try:
        items = _get_client().admin_list_db_backup_destinations()
    except RootCozError as exc:
        _handle_error(exc)
    if _state.get("json", False):
        print_output(items, columns=[], as_json=True)
        return
    for item in items:
        state_str = "configured" if item.get("configured") else "unconfigured"
        line = f"{item.get('name')} ({item.get('display_name')}) — {state_str}"
        if item.get("config_error"):
            line += f": {item['config_error']}"
        typer.echo(line)


@admin_db_backup_app.command("status")
def admin_db_backup_status_cmd(json_output: bool = _JSON_OPTION) -> None:
    """Show scheduled DB backup configuration, next run preview, and last run status. Admin only."""
    _set_json(json_output)
    try:
        data = _get_client().admin_get_db_backup_status()
    except RootCozError as exc:
        _handle_error(exc)
    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
        return
    typer.echo(f"Enabled: {'yes' if data.get('enabled') else 'no'}")
    typer.echo(
        f"Destination: {data.get('destination')} "
        f"({'configured' if data.get('destination_configured') else 'unconfigured'})"
    )
    if data.get("destination_config_error"):
        typer.echo(f"Destination error: {data['destination_config_error']}")
    mode = data.get("schedule_mode")
    cadence_detail = (
        f"every {data.get('interval_minutes')}m"
        if mode == "minutes"
        else f"every {data.get('interval_hours')}h"
        if mode == "hourly"
        else f"every {data.get('interval_days')}d at {data.get('schedule_time')} UTC"
        if mode == "daily"
        else f"{data.get('schedule_weekday')} at {data.get('schedule_time')} UTC"
        if mode == "weekly"
        else str(mode or "unknown")
    )
    typer.echo(
        f"Schedule: {mode} ({cadence_detail}, "
        f"retain {data.get('retention_count')}, next: {data.get('next_run_at') or 'disabled'})"
    )
    typer.echo(
        f"Last run: {data.get('last_status') or 'never'} "
        f"(at {data.get('last_run_at') or '—'}, file: {data.get('last_filename') or '—'})"
    )
    if data.get("last_error"):
        typer.echo(f"Last error: {data['last_error']}")


@admin_db_backup_app.command("test-destination")
def admin_db_backup_test_destination_cmd(
    destination: str | None = typer.Option(
        None, "--destination", help="Override destination plugin name to test."
    ),
    backup_dir: str | None = typer.Option(
        None, "--dir", help="Override local backup directory path to test."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Probe the configured (or overridden) DB backup destination. Admin only."""
    _set_json(json_output)
    try:
        data = _get_client().admin_test_db_backup_destination(
            destination=destination,
            db_backup_dir=backup_dir,
        )
    except RootCozError as exc:
        _handle_error(exc)
    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
        return
    typer.echo(
        f"Destination '{data.get('destination')}': "
        f"{'OK' if data.get('ok') else 'FAILED'} — {data.get('detail', '')}"
    )


@admin_db_backup_app.command("run")
def admin_db_backup_run_cmd(json_output: bool = _JSON_OPTION) -> None:
    """Trigger an immediate DB backup to the active destination. Admin only."""
    _set_json(json_output)
    try:
        data = _get_client().admin_run_db_backup()
    except RootCozError as exc:
        _handle_error(exc)
    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
        return
    typer.echo(
        f"Backup {data.get('status')} -> {data.get('destination')}: "
        f"{data.get('filename') or '—'} ({data.get('size_bytes') or 0} bytes, "
        f"pruned {data.get('pruned_count', 0)})"
    )


@admin_db_backup_app.command("list")
def admin_db_backup_list_cmd(json_output: bool = _JSON_OPTION) -> None:
    """List verified DB backups stored at the active destination. Admin only."""
    _set_json(json_output)
    try:
        data = _get_client().admin_list_stored_db_backups()
    except RootCozError as exc:
        _handle_error(exc)
    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
        return
    if not data.get("configured"):
        typer.echo(
            f"Destination '{data.get('destination')}' is not configured: "
            f"{data.get('config_error') or 'missing configuration'}"
        )
        return
    items = data.get("backups") or []
    if not items:
        typer.echo(f"No stored backups at destination '{data.get('destination')}'.")
        return
    for item in items:
        typer.echo(
            f"{item.get('filename')}  {item.get('size_bytes')} bytes  {item.get('created_at')}"
        )


@admin_db_backup_app.command("download")
def admin_db_backup_download_cmd(
    filename: str = typer.Argument(..., help="Stored backup filename to download."),
    output: str = typer.Option(
        "",
        "--output",
        "-o",
        help="Local destination file path (default: ./<filename>), or - for stdout.",
    ),
) -> None:
    """Download one stored DB backup archive from the active destination. Admin only."""
    output_path = output or filename
    try:
        written = _get_client().admin_download_stored_db_backup(filename, output_path)
    except RootCozError as exc:
        _handle_error(exc)
        raise typer.Exit(1)
    if output_path != "-":
        typer.echo(
            f"Downloaded {sanitize_terminal_text(filename)} to "
            f"{sanitize_terminal_text(output_path)} ({written} bytes)"
        )


@admin_db_backup_app.command("delete")
def admin_db_backup_delete_cmd(
    filename: str = typer.Argument(..., help="Stored backup filename to delete."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Delete one stored DB backup archive from the active destination. Admin only."""
    _set_json(json_output)
    if not yes and not typer.confirm(f"Delete stored backup {filename}?"):
        raise typer.Abort()
    try:
        data = _get_client().admin_delete_stored_db_backup(filename)
    except RootCozError as exc:
        _handle_error(exc)
    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
        return
    typer.echo(
        f"Deleted {sanitize_terminal_text(filename)} from {data.get('destination', 'destination')}."
    )


@admin_app.command("server-status")
def server_status_cmd(json_output: bool = _JSON_OPTION) -> None:
    """Show live server status: disk, CPU, memory, process, DB, sidecar.

    Admin only. Every block reports whether it could be read; a probe that
    could not reach its source says so instead of printing a zero.
    """
    _set_json(json_output)
    try:
        data = _get_client().server_status()
    except RootCozError as exc:
        _handle_error(exc)
    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
        return

    process = data.get("process", {})
    typer.echo(
        f"Process: rootcoz {process.get('version', 'unknown')} "
        f"(pid {process.get('pid', '?')}, "
        f"up {float(process.get('uptime_seconds') or 0):.0f}s, "
        f"restarts {_status_value(process.get('restart_count'))}, "
        f"loop lag {_status_value(process.get('loop_lag_ms'))} ms)"
    )
    disk = data.get("disk", {})
    _echo_status_block(
        "Disk",
        disk,
        f"{_status_ratio(disk.get('used_ratio'))}% used, "
        f"{_status_bytes(disk.get('used_bytes'))} of "
        f"{_status_bytes(disk.get('capacity_bytes'))} "
        f"(database {_status_bytes(disk.get('database_bytes'))}, "
        f"{_status_transcripts(disk)}, "
        f"logs {_status_bytes(disk.get('logs_bytes'))})",
    )
    cpu = data.get("cpu", {})
    _echo_status_block(
        "CPU",
        cpu,
        f"{_status_value(cpu.get('process_percent'))}% of a core, "
        f"{_status_cpu_quota(cpu)}",
    )
    memory = data.get("memory", {})
    _echo_status_block(
        "Memory",
        memory,
        f"{_status_bytes(memory.get('rss_bytes'))} resident, "
        f"{_status_value(memory.get('percent_of_limit'))}% of "
        f"{_status_memory_limit(memory)}",
    )
    database = data.get("database", {})
    _echo_status_block(
        "Database",
        database,
        f"{_status_bytes(database.get('size_bytes'))} — "
        f"{database.get('results', '?')} results, "
        f"{database.get('failures', '?')} failures, "
        f"{database.get('test_entries', '?')} test entries",
    )
    sidecar = data.get("sidecar", {})
    typer.echo(
        f"Sidecar: {'reachable' if sidecar.get('reachable') else 'unreachable'} — "
        f"{_status_value(sidecar.get('models'))} models, "
        f"{_status_value(sidecar.get('free_models'))} free"
    )
    activity = data.get("activity", {})
    if activity:
        typer.echo(
            "Activity: "
            f"{_status_value(activity.get('analyses_running'))} analyses running, "
            f"{_status_value(activity.get('chat_turns_in_flight'))} chat turns in "
            f"flight, {_status_value(activity.get('sse_clients'))} SSE clients"
        )
        for running in activity.get("analyses") or []:
            typer.echo(
                f"  {running.get('job_name') or running.get('job_id')} "
                f"#{running.get('build_number')} {running.get('status')} "
                f"for {_status_value(running.get('elapsed_seconds'))}s"
            )
    # An absent block is a server of another version: print nothing rather than
    # fabricate "disabled, interval 0s".
    monitor = data.get("health_monitor")
    if monitor:
        _echo_status_block("Health monitor", monitor, _health_monitor_detail(monitor))
        for condition in monitor.get("conditions") or []:
            if condition.get("state") != "firing":
                continue
            if condition.get("key") == "stuck_analysis":
                measured = f"age {_status_value(condition.get('age_seconds'))}s"
            else:
                measured = f"held {_status_value(condition.get('held_seconds'))}s"
            typer.echo(
                f"  {condition.get('label')}: firing — {measured}, "
                f"threshold {_status_value(condition.get('threshold_seconds'))}s"
            )
    backup_block = data.get("db_backup")
    if backup_block:
        b_state = "enabled" if backup_block.get("enabled") else "disabled"
        b_last = backup_block.get("last_status") or "never"
        b_dest = backup_block.get("destination") or "local"
        _echo_status_block(
            "Scheduled DB backups",
            backup_block,
            f"{b_state}, destination {b_dest}, last run {b_last}",
        )
    for warning in data.get("warnings", []):
        typer.echo(f"[{warning.get('level', 'warn')}] {warning.get('message', '')}")


def _health_monitor_detail(monitor: dict[str, Any]) -> str:
    """The monitor's line: its state and how long ago it last sampled."""
    interval = _status_value(monitor.get("interval_seconds"))
    if not monitor.get("enabled"):
        return f"disabled, interval {interval}s"
    ago = monitor.get("last_sample_ago_seconds")
    sampled = "not sampled yet" if ago is None else f"last sample {ago}s ago"
    return f"enabled, interval {interval}s, {sampled}"


def _echo_status_block(label: str, block: dict[str, Any], detail: str) -> None:
    """Print one status block, or why it could not be read."""
    if block.get("available", True):
        typer.echo(f"{label}: {detail}")
    else:
        typer.echo(f"{label}: unavailable ({block.get('reason', 'no reason given')})")


def _status_value(value: Any) -> str:
    """Format a status number; a missing one reads as ``?``, never as zero."""
    if value is None:
        return "?"
    return f"{value}"


def _status_ratio(value: Any) -> str:
    """Format a 0..1 ratio as whole percent; ``?`` when it is unknown."""
    if value is None:
        return "?"
    return f"{float(value) * 100:.0f}"


def _status_bytes(value: Any) -> str:
    """Format a byte count for humans; ``?`` when the probe had no number."""
    if value is None:
        return "?"
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TiB"


def _status_age(seconds: Any) -> str:
    """Format an age in seconds at ``formatUptime``'s scale; ``?`` if unknown."""
    if seconds is None:
        return "?"
    total = int(seconds)
    if total >= 86400:
        return f"{total // 86400}d {total % 86400 // 3600}h"
    if total >= 3600:
        return f"{total // 3600}h {total % 3600 // 60}m"
    if total >= 60:
        return f"{total // 60}m {total % 60}s"
    return f"{total}s"


def _status_transcripts(disk: dict[str, Any]) -> str:
    """Transcript usage with file count and oldest-file age when reported.

    A server older than this field sends no ``transcripts_files``, so the
    byte total stays exactly what it printed before.
    """
    summary = f"transcripts {_status_bytes(disk.get('transcripts_bytes'))}"
    files = disk.get("transcripts_files")
    if files is None:
        return summary
    count = f"{files} file" if files == 1 else f"{files} files"
    age = disk.get("transcripts_oldest_age_seconds")
    if files and age is not None:
        return f"{summary} ({count}, oldest {_status_age(age)})"
    return f"{summary} ({count})"


def _status_cpu_quota(cpu: dict[str, Any]) -> str:
    """CPU quota with the same three states the page shows.

    ``quota_state`` separates an unlimited cgroup from a ``cpu.max`` that could
    not be read, so neither renders as a bare ``?`` that reads as unknown.
    """
    cores = cpu.get("quota_cores")
    if cores is not None:
        return f"quota {cores} cores"
    if cpu.get("quota_state") == "unlimited":
        return "no CPU quota (unlimited)"
    return "quota unknown"


def _status_memory_limit(memory: dict[str, Any]) -> str:
    """Memory limit with ``set`` / ``unlimited`` / ``unknown`` kept distinct."""
    limit = memory.get("limit_bytes")
    if limit is not None:
        return f"limit {_status_bytes(limit)}"
    if memory.get("limit_state") == "unlimited":
        return "no limit (unlimited)"
    return "limit unknown"


@app.command()
def version(
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show server version."""
    _set_json(json_output)
    try:
        data = _get_client().version()
    except RootCozError as exc:
        _handle_error(exc)
    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        # The same line the sidebar footer shows: #520 compares the CLI against the
        # footer, and the server composes the build suffix once for both.
        label = (data.get("build") or {}).get("label")
        typer.echo(
            "RootCoz v"
            + data.get("version", "unknown")
            + (f" · {label}" if label else "")
        )


# -- Results ------------------------------------------------------------------


@results_app.command("list")
def results_list(
    limit: int = typer.Option(50, "--limit", "-l", help="Max results to return."),
    analysis_state: str = typer.Option(
        "",
        "--analysis-state",
        help="Filter: submitted, analyzed.",
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """List recent analyzed jobs."""

    def _list(c: RootCozClient) -> Any:
        data = c.list_results(limit=limit, analysis_state=analysis_state)
        if isinstance(data, list):
            for row in data:
                if isinstance(row, dict) and not row.get("build_url"):
                    row["build_url"] = row.get("jenkins_url") or ""
        return data

    _run_client_command(
        json_output,
        _list,
        columns=["job_id", "status", "analysis_state", "build_url", "created_at"],
        labels={
            "job_id": "JOB ID",
            "build_url": "BUILD URL",
            "created_at": "CREATED",
        },
    )


_EXCLUDE_TAG_OPTION = typer.Option(
    [], "--exclude-tag", help="Exclude results with this tag (can repeat)."
)
_SUBMITTED_BY_OPTION = typer.Option(
    [], "--submitted-by", help="Filter by submitter (can repeat, substring match)."
)
_REVIEW_STATUS_HELP = (
    "Filter: all, reviewed (at least 1 saved review record), "
    "not_reviewed (jobs with failures and no reviews yet; excludes 0-failure runs), "
    "partially_reviewed (some, but not all, failures reviewed), "
    "has_unreviewed (jobs with unreviewed failures remaining: not_reviewed + partially_reviewed), "
    "fully_reviewed (all failures reviewed)."
)


@results_app.command("dashboard")
def dashboard(
    label: list[str] = _LABEL_FILTER_OPTION,
    exclude_tag: list[str] = _EXCLUDE_TAG_OPTION,
    submitted_by: list[str] = _SUBMITTED_BY_OPTION,
    search: str = typer.Option("", "--search", "-s", help="Search job name or ID."),
    review_status: str = typer.Option(
        "all",
        "--review-status",
        help=_REVIEW_STATUS_HELP,
    ),
    analysis_state: str = typer.Option(
        "",
        "--analysis-state",
        help="Filter: submitted, analyzed.",
    ),
    test_result: str = typer.Option(
        "all",
        "--test-result",
        help=(
            "Filter: all, has_failures, passed (completed only), "
            "no_failures (completed only)."
        ),
    ),
    test_name: str = typer.Option(
        "",
        "--test-name",
        help="Only jobs with a failing test whose name matches this text.",
    ),
    test_name_mode: str = typer.Option(
        "contains",
        "--test-name-mode",
        help="Match mode: " + ", ".join(TEST_NAME_MODES) + ".",
    ),
    limit: int = typer.Option(500, "--limit", help="Max results (0 = no limit)."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """List analysis jobs with dashboard metadata (failure counts, review progress)."""
    use_filtered = bool(
        label
        or exclude_tag
        or submitted_by
        or search
        or review_status != "all"
        or analysis_state
        or test_result != "all"
        or test_name
        or limit != 500
    )

    def _fetch(c: RootCozClient) -> Any:
        if use_filtered:
            result = c.dashboard_filtered(
                labels=label or None,
                exclude_labels=exclude_tag or None,
                search=search,
                review_status=review_status,
                analysis_state=analysis_state,
                test_result=test_result,
                submitted_by=submitted_by or None,
                test_name=test_name,
                test_name_mode=test_name_mode,
                limit=limit,
            )
            # dashboard_filtered returns {jobs, total}
            return result.get("jobs", result) if isinstance(result, dict) else result
        return c.dashboard(limit=limit)

    _run_client_command(
        json_output,
        _fetch,
        columns=[
            "job_id",
            "job_name",
            "build_number",
            "status",
            "analysis_state",
            "failure_count",
            "reviewed_count",
            "comment_count",
            "created_at",
        ],
    )


@results_app.command("show")
def results_show(
    job_id: str = typer.Argument(help="Job ID to show."),
    full: bool = typer.Option(False, "--full", "-f", help="Show complete JSON result."),
    fields: str | None = typer.Option(
        None,
        "--fields",
        help=(
            "Comma-separated allowlisted field paths for a sparse response "
            "(see `rootcoz results fields`). Unknown paths are rejected."
        ),
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show analysis result for a job."""
    _set_json(json_output)
    try:
        client = _get_client()
        data = client.get_result(job_id, fields=fields)
    except RootCozError as err:
        _handle_error(err)

    if fields or full or _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        summary = {
            "job_id": data.get("job_id", ""),
            "status": data.get("status", ""),
            "jenkins_url": data.get("jenkins_url", ""),
            "created_at": data.get("created_at", ""),
            "graft_estimated_tokens_saved": data.get("graft_estimated_tokens_saved", 0),
        }
        result = data.get("result")
        if isinstance(result, dict):
            summary["summary"] = result.get("summary", "")
            summary["ai_provider"] = result.get("ai_provider", "")
            summary["failures"] = len(result.get("failures", []))
            summary["children"] = len(result.get("child_job_analyses", []))
        print_output(
            summary,
            columns=[
                "job_id",
                "status",
                "summary",
                "failures",
                "children",
                "ai_provider",
                "created_at",
                "graft_estimated_tokens_saved",
            ],
            labels={"ai_provider": "AI PROVIDER", "created_at": "CREATED"},
            as_json=False,
        )
        # Show tracked-in links if present
        tracked_in = data.get("tracked_in")
        if tracked_in:
            typer.echo("\nTracked In:")
            for test_name, links in tracked_in.items():
                for link in links:
                    typer.echo(
                        f"  {test_name}: {link.get('tracked_in_url', '')} "
                        f"({link.get('tracked_in_type', '')}) "
                        f"by {link.get('tracked_in_by', '')}"
                    )
        reanalyzed_to = data.get("reanalyzed_to_job_ids") or []
        if reanalyzed_to:
            typer.echo(
                f"\nRe-analyzed into: {', '.join(str(j) for j in reanalyzed_to)}"
            )


@results_app.command("fields")
def results_fields(
    json_output: bool = _JSON_OPTION,
) -> None:
    """List allowlisted field paths for sparse GET /results/{job_id}."""
    data = _run_client_command(
        json_output,
        lambda c: c.list_result_fields(),
        emit_output=False,
    )
    if not _state.get("json", False):
        fields_list = data.get("fields", [])
        for field in fields_list:
            typer.echo(field)


@results_app.command("incomplete")
def results_incomplete(
    limit: int = typer.Option(
        100, "--limit", min=1, help="Max jobs to list (the server caps it)."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """List jobs with failures that have no usable classification."""
    data = _run_client_command(
        json_output,
        lambda c: c.list_incomplete_analyses(limit=limit),
        emit_output=False,
    )
    if _state.get("json", False):
        return
    jobs = data.get("jobs", []) if isinstance(data, dict) else data
    print_output(
        jobs,
        columns=["job_id", "job_name", "build_number", "incomplete_count"],
    )
    if isinstance(data, dict) and data.get("truncated"):
        scanned = data.get("scanned", 0)
        if data.get("truncated_by") == "scan_ceiling":
            typer.echo(
                f"Listing truncated after {scanned} row(s); "
                "the server's scan ceiling stopped the scan, so older jobs "
                "were not examined.",
                err=True,
            )
        elif limit > MAX_INCOMPLETE_LIST_LIMIT:
            # The server clamps to the cap, so a larger --limit returns nothing.
            typer.echo(
                f"Listing truncated after {scanned} row(s); --limit {limit} "
                f"exceeds the server's cap of {MAX_INCOMPLETE_LIST_LIMIT}, so "
                "a larger value returns no more jobs.",
                err=True,
            )
        else:
            typer.echo(
                f"Listing truncated after {scanned} row(s); raise --limit to see more.",
                err=True,
            )


@results_app.command("submitters")
def results_submitters(
    json_output: bool = _JSON_OPTION,
) -> None:
    """List submitter names shown on the dashboard."""
    data = _run_client_command(
        json_output,
        lambda c: c.dashboard_submitters(),
        emit_output=False,
    )
    if not _state.get("json", False):
        for name in data:
            typer.echo(name)


@results_app.command("test-names")
def results_test_names(
    query: str = typer.Option(
        "", "--query", "-q", help="Filter by name fragment (literal, case-insensitive)."
    ),
    limit: int = typer.Option(20, "--limit", help="Max names to return (1-100)."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """List the most frequent failing test names matching a query."""
    data = _run_client_command(
        json_output,
        lambda c: c.failed_test_names(q=query, limit=limit),
        emit_output=False,
    )
    if not _state.get("json", False):
        for row in data:
            typer.echo(f"{row['failure_count']}\t{row['test_name']}")


@results_app.command("delete")
def results_delete(
    job_ids: list[str] | None = _JOB_IDS_ARGUMENT,
    all_jobs: bool = typer.Option(False, "--all", help="Delete all jobs."),
    confirm: bool = typer.Option(
        False, "--confirm", help="Confirm deleting all jobs (required with --all)."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Delete one or more jobs and all related data."""
    _set_json(json_output)
    try:
        client = _get_client()
        if all_jobs and job_ids:
            typer.echo(
                "Error: --all cannot be combined with explicit JOB_ID values.", err=True
            )
            raise typer.Exit(code=1)
        if all_jobs:
            if not confirm:
                typer.echo("Error: --all requires --confirm.", err=True)
                raise typer.Exit(code=1)
            # Fetch all job IDs from the dashboard
            dashboard_jobs = client.dashboard()
            job_ids = [j["job_id"] for j in dashboard_jobs]
            if not job_ids:
                if _state.get("json", False):
                    print_output(
                        {"deleted": [], "failed": [], "total": 0},
                        columns=[],
                        as_json=True,
                    )
                else:
                    typer.echo("No jobs to delete.")
                raise typer.Exit()
        elif not job_ids:
            typer.echo("Error: provide at least one JOB_ID or use --all.", err=True)
            raise typer.Exit(code=1)

        job_ids = list(dict.fromkeys(job_ids))

        if len(job_ids) == 1:
            data = client.delete_job(job_ids[0])
            if _state.get("json", False):
                print_output(data, columns=[], as_json=True)
            else:
                typer.echo(f"Deleted job {data.get('job_id', job_ids[0])}")
        else:
            deleted: list[str] = []
            failed: list[dict[str, Any]] = []
            for start in range(0, len(job_ids), _BULK_DELETE_BATCH_SIZE):
                chunk = job_ids[start : start + _BULK_DELETE_BATCH_SIZE]
                try:
                    chunk_data = client.delete_jobs_bulk(chunk)
                    deleted.extend(chunk_data.get("deleted", []))
                    failed.extend(chunk_data.get("failed", []))
                except RootCozError as err:
                    if err.status_code in (401, 403):
                        raise
                    failed.extend(
                        {"job_id": jid, "reason": "batch request failed"}
                        for jid in chunk
                    )
            data = {"deleted": deleted, "failed": failed, "total": len(job_ids)}
            if _state.get("json", False):
                print_output(data, columns=[], as_json=True)
            else:
                typer.echo(
                    f"Deleted {len(deleted)} of {data.get('total', len(job_ids))} jobs"
                )
                for f in failed:
                    typer.echo(f"  Failed: {f['job_id']} - {f['reason']}", err=True)
    except RootCozError as err:
        _handle_error(err)


# -- Review -------------------------------------------------------------------


@results_app.command("review-status")
def review_status(
    job_id: str = typer.Argument(help="Job ID."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show review status for an analysis."""
    _run_client_command(
        json_output,
        lambda c: c.get_review_status(job_id),
        columns=["total_failures", "reviewed_count", "comment_count"],
    )


@results_app.command("set-reviewed")
def set_reviewed_cmd(
    job_id: str = typer.Argument(help="Job ID."),
    test_name: str = typer.Option(..., "--test", "-t", help="Test name."),
    reviewed: bool = typer.Option(
        ..., "--reviewed/--not-reviewed", help="Mark as reviewed or not."
    ),
    child_job_name: str = typer.Option("", "--child-job"),
    child_build_number: int = typer.Option(0, "--child-build"),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Set or clear the reviewed state for a test failure."""
    _validate_child_scope(child_job_name, child_build_number)

    data = _run_client_command(
        json_output,
        lambda c: c.set_reviewed(
            job_id=job_id,
            test_name=test_name,
            reviewed=reviewed,
            child_job_name=child_job_name,
            child_build_number=child_build_number,
        ),
        emit_output=False,
    )
    if not _state.get("json", False):
        state = "reviewed" if reviewed else "not reviewed"
        reviewer = data.get("reviewed_by", "")
        reviewed_at = data.get("reviewed_at") or ""
        msg = f"Marked as {state}"
        if reviewer:
            # The moment is the first review's — a later marker may be someone else.
            msg += f" ({reviewer}"
            msg += f", first reviewed {reviewed_at}" if reviewed_at else ""
            msg += ")"
        typer.echo(msg)


@results_app.command("set-tracked-in")
def set_tracked_in_cmd(
    job_id: str = typer.Argument(help="Job ID."),
    test_name: str = typer.Option(..., "--test", "-t", help="Test name."),
    url: str = typer.Option(
        ..., "--url", "-u", help="Tracking issue URL (empty to clear)."
    ),
    tracked_type: str = typer.Option(
        "", "--type", help="Tracker type: jira, github, or omit to auto-detect."
    ),
    child_job_name: str = typer.Option("", "--child-job"),
    child_build_number: int = typer.Option(0, "--child-build"),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Set or clear the tracked-in URL for a test failure."""
    _validate_child_scope(child_job_name, child_build_number)

    data = _run_client_command(
        json_output,
        lambda c: c.set_tracked_in(
            job_id,
            test_name,
            url,
            tracked_type,
            child_job_name=child_job_name,
            child_build_number=child_build_number,
        ),
        emit_output=False,
    )
    if not _state.get("json", False):
        if url:
            typer.echo(
                f"Tracked in: {data.get('tracked_in_url', url)} ({data.get('tracked_in_type', 'unknown')})"
            )
        else:
            typer.echo("Tracked-in cleared.")


@results_app.command("delete-tracked-in")
def delete_tracked_in_cmd(
    job_id: str = typer.Argument(help="Job ID."),
    link_id: int = typer.Option(..., "--link-id", help="Tracked-in link ID to delete."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Delete a tracked-in link by ID."""
    data = _run_client_command(
        json_output,
        lambda c: c.delete_tracked_in(job_id, link_id),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Deleted tracked-in link {data.get('deleted_id', link_id)}.")


@results_app.command("tests")
def results_tests(
    job_id: str = typer.Argument(help="Job ID to get test entries for."),
    status: list[str] = _STATUS_FILTER_OPTION,
    child_job_name: str = typer.Option(
        None, "--child-job", help="Filter by child job name."
    ),
    child_build_number: int = typer.Option(
        None, "--child-build", help="Filter by child build number."
    ),
    offset: int = typer.Option(0, "--offset", help="Pagination offset."),
    limit: int = typer.Option(50, "--limit", help="Page size (max 200)."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """List test entries (passed/skipped/failed) for a job."""
    _set_json(json_output)
    try:
        client = _get_client()
        data = client.get_test_entries(
            job_id,
            status=status or None,
            child_job_name=child_job_name,
            child_build_number=child_build_number,
            offset=offset,
            limit=limit,
        )
    except RootCozError as err:
        _handle_error(err)

    if _state.get("json"):
        print_output(data, columns=[], as_json=True)
        return

    entries = data.get("entries", [])
    total = data.get("total", 0)
    has_more = data.get("has_more", False)

    if not entries:
        typer.echo("No test entries found.")
        return

    typer.echo(f"Test entries ({len(entries)} of {total}):")
    for entry in entries:
        status_str = entry.get("status", "")
        name = entry.get("test_name", "")
        duration = entry.get("duration", 0.0)
        icon = {"passed": "✓", "skipped": "⊘", "failed": "✗"}.get(status_str, "?")
        typer.echo(f"  {icon} {name} ({duration:.2f}s)")

    if has_more:
        remaining = total - len(entries) - offset
        typer.echo(f"\n  ... {remaining} more (use --offset {offset + limit})")


@results_app.command("greenwave-status")
def results_greenwave_status(
    job_id: str = typer.Argument(help="Job ID to check WaiverDB waiver status for."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show WaiverDB waiver status for a job's configured testcases."""
    data = _run_client_command(
        json_output,
        lambda c: c.get_greenwave_status(job_id),
        emit_output=False,
    )
    if _state.get("json", False):
        return

    typer.echo(f"Job ID: {data.get('job_id', job_id)}")
    typer.echo(f"Subject type: {data.get('subject_type', '')}")
    typer.echo(f"Subject identifier: {data.get('subject_identifier', '')}")
    typer.echo(f"Product version: {data.get('product_version', '')}")
    testcases = data.get("testcases") or []
    if not testcases:
        typer.echo("No testcases.")
        return
    typer.echo(f"Testcases ({len(testcases)}):")
    for entry in testcases:
        tc = sanitize_terminal_text(str(entry.get("testcase", "")))
        if entry.get("waived"):
            waiver_id = entry.get("waiver_id")
            username = sanitize_terminal_text(str(entry.get("username") or "unknown"))
            details = [
                f"waiver #{waiver_id}" if waiver_id is not None else "waived",
                f"by {username}",
            ]
            if timestamp := entry.get("timestamp"):
                details.append(sanitize_terminal_text(str(timestamp)))
            typer.echo(f"  [waived] {tc} ({', '.join(details)})")
        else:
            typer.echo(f"  [unwaived] {tc}")


_CLI_BOOL_VALUES: dict[str, bool] = {
    "true": True,
    "1": True,
    "yes": True,
    "false": False,
    "0": False,
    "no": False,
}


def _parse_action_inputs(
    input_pairs: list[str] | None,
    input_json: str | None,
    *,
    bool_input_pairs: list[str] | None = None,
    secret_inputs: list[str] | None = None,
    input_file: str | None = None,
) -> dict[str, Any]:
    """Parse ``--input-file``, ``--input-json``, ``--input``, ``--bool-input``, and ``--secret-input``."""
    parsed: dict[str, Any] = {}

    # Validate secret input names up front before reading files or prompting.
    validated_secret_names: list[str] = []
    for raw_name in secret_inputs or ():
        if "=" in raw_name:
            # Never echo raw_name; the caller may have put a secret value after '='.
            typer.echo(
                "Error: --secret-input takes only the input NAME (not NAME=VALUE).",
                err=True,
            )
            raise typer.Exit(code=1)
        name = raw_name.strip()
        if not name or not INPUT_NAME_RE.fullmatch(name):
            typer.echo(
                "Error: Invalid --secret-input name; must start with a letter or "
                "underscore and contain only letters, digits, hyphens, or underscores.",
                err=True,
            )
            raise typer.Exit(code=1)
        validated_secret_names.append(name)

    if input_file is not None:
        file_spec = input_file.strip()
        if not file_spec:
            typer.echo("Error: --input-file path must not be empty.", err=True)
            raise typer.Exit(code=1)
        if file_spec == "-":
            if validated_secret_names:
                typer.echo(
                    "Error: Cannot combine --input-file - with --secret-input "
                    "(both read from stdin).",
                    err=True,
                )
                raise typer.Exit(code=1)
            raw_text = sys.stdin.read()
        else:
            try:
                raw_text = Path(file_spec).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                typer.echo(
                    f"Error reading --input-file {sanitize_terminal_text(file_spec)}: {exc}",
                    err=True,
                )
                raise typer.Exit(code=1) from exc
        try:
            file_obj = json_mod.loads(raw_text)
        except json_mod.JSONDecodeError as exc:
            # Never echo raw file content; it may contain password-type inputs.
            typer.echo(f"Error: Invalid --input-file JSON: {exc.msg}", err=True)
            raise typer.Exit(code=1) from exc
        if not isinstance(file_obj, dict):
            typer.echo("Error: --input-file must contain a JSON object.", err=True)
            raise typer.Exit(code=1)
        parsed.update(file_obj)

    if input_json is not None:
        try:
            obj = json_mod.loads(input_json)
        except json_mod.JSONDecodeError as exc:
            # Never echo raw input_json; it may contain password-type inputs.
            typer.echo(f"Error: Invalid --input-json: {exc.msg}", err=True)
            raise typer.Exit(code=1) from exc
        if not isinstance(obj, dict):
            typer.echo("Error: --input-json must be a JSON object.", err=True)
            raise typer.Exit(code=1)
        parsed.update(obj)

    for raw_pair in input_pairs or ():
        if "=" not in raw_pair:
            # Never echo raw_pair; it may contain secret input values.
            typer.echo("Error: --input must be in KEY=VALUE format.", err=True)
            raise typer.Exit(code=1)
        key, val = raw_pair.split("=", 1)
        key = key.strip()
        if not key:
            typer.echo("Error: --input key must not be empty.", err=True)
            raise typer.Exit(code=1)
        parsed[key] = val

    for raw_pair in bool_input_pairs or ():
        if "=" not in raw_pair:
            typer.echo("Error: --bool-input must be in KEY=VALUE format.", err=True)
            raise typer.Exit(code=1)
        key, raw_val = raw_pair.split("=", 1)
        key = key.strip()
        if not key:
            typer.echo("Error: --bool-input key must not be empty.", err=True)
            raise typer.Exit(code=1)
        bool_val = _CLI_BOOL_VALUES.get(raw_val.strip().lower())
        if bool_val is None:
            typer.echo(
                f"Error: Invalid --bool-input value for '{sanitize_terminal_text(key)}': "
                "expected true/false/1/0/yes/no.",
                err=True,
            )
            raise typer.Exit(code=1)
        parsed[key] = bool_val

    if validated_secret_names:
        is_tty = sys.stdin.isatty()
        for name in validated_secret_names:
            if is_tty:
                val = typer.prompt(f"{name}", hide_input=True)
            else:
                line = sys.stdin.readline()
                if line == "":
                    typer.echo(
                        f"Error: Missing stdin value for --secret-input '{name}'.",
                        err=True,
                    )
                    raise typer.Exit(code=1)
                val = line.rstrip("\r\n")
            parsed[name] = val

    return parsed


def _format_action_line(action: dict[str, Any]) -> str:
    """Format one custom action summary line safely for terminal output."""
    action_id = sanitize_terminal_text(action.get("id") or "")
    label = sanitize_terminal_text(action.get("label") or "")
    min_role = sanitize_terminal_text(action.get("min_role") or "")
    desc = sanitize_terminal_text(action.get("description") or "")
    line = f"{action_id}: {label}"
    if min_role:
        line += f" [min_role={min_role}]"
    if desc:
        line += f" — {desc}"
    return line


def _print_action_list(title: str, actions: list[dict[str, Any]]) -> None:
    """Render a section of matching custom actions in human-readable mode."""
    typer.echo(f"{title} ({len(actions)}):")
    for action in actions:
        typer.echo(f"  {_format_action_line(action)}")


def _format_action_link(link: dict[str, Any]) -> str:
    """Format a single custom action link safely for terminal output."""
    action_label = sanitize_terminal_text(
        link.get("action_label") or link.get("action_id") or ""
    )
    label = sanitize_terminal_text(link.get("label") or "")
    url = sanitize_terminal_text(link.get("url") or "")
    prefix = f"[{action_label}] " if action_label else ""
    return f"{prefix}{label}: {url}" if label else f"{prefix}{url}"


@results_app.command("actions")
def results_actions(
    job_id: Annotated[str, typer.Argument(help="Job ID.")],
    json_output: bool = _JSON_OPTION,
) -> None:
    """List matching custom HTTP actions and attached links for a job."""
    data = _run_client_command(
        json_output,
        lambda c: c.list_job_actions(job_id),
        emit_output=False,
    )
    if _state.get("json", False):
        return

    job_actions = list(data.get("job_actions") or [])
    raw_failure_actions = data.get("failure_actions")
    failure_actions_by_key: dict[str, list[dict[str, Any]]] = (
        dict(raw_failure_actions) if isinstance(raw_failure_actions, dict) else {}
    )
    failure_actions: list[dict[str, Any]] = (
        list(raw_failure_actions) if isinstance(raw_failure_actions, list) else []
    )
    if (
        not job_actions
        and not failure_actions
        and not failure_actions_by_key
        and isinstance(data.get("actions"), list)
    ):
        for action in data["actions"]:
            if action.get("scope") == "failure":
                failure_actions.append(action)
            else:
                job_actions.append(action)

    links = data.get("links") or {}
    job_links = list(links.get("job") or []) if isinstance(links, dict) else []
    failure_links = dict(links.get("failures") or {}) if isinstance(links, dict) else {}

    if (
        not job_actions
        and not failure_actions
        and not failure_actions_by_key
        and not job_links
        and not failure_links
    ):
        typer.echo("No custom actions or links available for this job.")
        return

    if job_actions:
        _print_action_list("Job actions", job_actions)
    if failure_actions:
        _print_action_list("Failure actions", failure_actions)
    if failure_actions_by_key:
        typer.echo("Failure actions:")
        for key, items in failure_actions_by_key.items():
            typer.echo(f"  {sanitize_terminal_text(key)}:")
            for action in items or []:
                typer.echo(f"    {_format_action_line(action)}")
    if job_links:
        typer.echo(f"Job links ({len(job_links)}):")
        for link in job_links:
            typer.echo(f"  {_format_action_link(link)}")
    if failure_links:
        typer.echo("Failure links:")
        for key, items in failure_links.items():
            typer.echo(f"  {sanitize_terminal_text(key)}:")
            for link in items or []:
                typer.echo(f"    {_format_action_link(link)}")


@results_app.command("run-action")
def results_run_action(
    job_id: Annotated[str, typer.Argument(help="Job ID.")],
    action_id: Annotated[str, typer.Argument(help="Custom action ID.")],
    test_name: Annotated[
        str,
        typer.Option(
            "--test-name", help="Failure test name (for failure-scoped actions)."
        ),
    ] = "",
    child_job_name: Annotated[
        str, typer.Option("--child-job", help="Child job name.")
    ] = "",
    child_build_number: Annotated[
        int, typer.Option("--child-build", help="Child build number.")
    ] = 0,
    inputs: Annotated[
        list[str] | None,
        typer.Option(
            "--input",
            help="Action input as KEY=VALUE (repeatable; overrides --input-file/--input-json).",
        ),
    ] = None,
    bool_inputs: Annotated[
        list[str] | None,
        typer.Option(
            "--bool-input",
            help="Boolean action input as KEY=VALUE (true/false/1/0/yes/no; repeatable).",
        ),
    ] = None,
    secret_inputs: Annotated[
        list[str] | None,
        typer.Option(
            "--secret-input",
            help="Sensitive input NAME read via hidden TTY prompt or piped stdin (repeatable).",
        ),
    ] = None,
    input_file: Annotated[
        str | None,
        typer.Option(
            "--input-file",
            help="Path to JSON object of action inputs (or '-' for stdin).",
        ),
    ] = None,
    input_json: Annotated[
        str | None,
        typer.Option(
            "--input-json",
            help="JSON object of typed action inputs (e.g. '{\"dry_run\": true}').",
        ),
    ] = None,
    json_output: bool = _JSON_OPTION,
) -> None:
    """Execute a custom HTTP action on a job or test failure."""
    _validate_child_scope(child_job_name, child_build_number)
    parsed_inputs = _parse_action_inputs(
        inputs,
        input_json,
        bool_input_pairs=bool_inputs,
        secret_inputs=secret_inputs,
        input_file=input_file,
    )

    data = _run_client_command(
        json_output,
        lambda c: c.execute_job_action(
            job_id,
            action_id,
            inputs=parsed_inputs,
            test_name=test_name,
            child_job_name=child_job_name,
            child_build_number=child_build_number,
        ),
        emit_output=False,
    )
    ok = bool(data.get("ok"))
    if not _state.get("json", False):
        status = "OK" if ok else "FAILED"
        msg = sanitize_terminal_text(data.get("message") or "")
        safe_action_id = sanitize_terminal_text(action_id)
        typer.echo(f"{safe_action_id}: {status}" + (f" - {msg}" if msg else ""))
        for link in data.get("links") or []:
            typer.echo(f"  {_format_action_link(link)}")
    if not ok:
        raise typer.Exit(code=1)


@results_app.command("full")
def results_full(
    ctx: typer.Context,
    job_ids: Annotated[list[str] | None, typer.Argument(help="Job id(s).")] = None,
    status: list[str] = _STATUS_FILTER_OPTION,
    child_job_name: str = typer.Option(
        None, "--child-job", help="Filter the tests section by child job name."
    ),
    child_build_number: int = typer.Option(
        None, "--child-build", help="Filter the tests section by child build number."
    ),
    offset: int = typer.Option(0, "--offset", help="Tests section pagination offset."),
    limit: int = typer.Option(50, "--limit", help="Tests section page size (max 200)."),
    job_ids_option: Annotated[
        list[str] | None,
        typer.Option(
            "--job-ids", help="Job ids for a batch — comma-separated, and repeatable."
        ),
    ] = None,
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show complete job data: failures, reviews, classifications, tests.

    One id renders the single-job payload (including its tests section).
    Several ids (positionally or via ``--job-ids``) are read in one batch call;
    each job is rendered the same way minus the tests section, and unknown ids
    are listed by ``missing``.
    """
    _set_json(json_output)
    # Positionals are taken verbatim (an id may contain a comma); option values
    # are comma-split like every other list option here. Dedupe keeps order.
    ids = list(job_ids or [])
    for value in job_ids_option or []:
        ids.extend(_split_csv(value))
    ids = list(dict.fromkeys(ids))
    if not ids:
        typer.echo("Error: name at least one job id.", err=True)
        raise typer.Exit(1)

    if len(ids) == 1:
        try:
            client = _get_client()
            data = client.get_full_result(
                ids[0],
                status=status or None,
                child_job_name=child_job_name,
                child_build_number=child_build_number,
                offset=offset,
                limit=limit,
            )
        except RootCozError as err:
            _handle_error(err)

        if _state.get("json"):
            print_output(data, columns=[], as_json=True)
            return
        _render_full_result(data, offset=offset, limit=limit)
        return

    # Ask whether the flag was *passed*, not whether it differs from its
    # default: `--child-build 0` and `--limit 50` are real intent (build 0 is a
    # valid build number) and must be refused, not silently ignored.
    tests_filters = [
        flag
        for name, flag in (
            ("status", "--status"),
            ("child_job_name", "--child-job"),
            ("child_build_number", "--child-build"),
            ("offset", "--offset"),
            ("limit", "--limit"),
        )
        if ctx.get_parameter_source(name) == ParameterSource.COMMANDLINE
    ]
    if tests_filters:
        typer.echo(
            f"Error: {'/'.join(tests_filters)} scope the single-job tests "
            "section; run `rootcoz results tests JOB_ID` instead.",
            err=True,
        )
        raise typer.Exit(1)

    try:
        client = _get_client()
        envelope = client.get_full_results(ids)
    except RootCozError as err:
        _handle_error(err)

    if _state.get("json"):
        print_output(envelope, columns=[], as_json=True)
        return

    for data in envelope.get("jobs", []):
        _render_full_result(data, offset=offset, limit=limit)
        typer.echo("")
    missing = envelope.get("missing", [])
    if missing:
        typer.echo(f"Missing ids: {', '.join(missing)}")


def _render_full_result(data: dict[str, Any], *, offset: int, limit: int) -> None:
    """Render one ``/full`` payload as text (shared by both CLI paths).

    Skips the tests block when the payload carries no ``tests`` key, which is
    exactly the batch case.
    """
    job = data.get("job", {})
    counts = data.get("counts", {})
    summary = data.get("summary", {})

    typer.echo(
        f"Job {job.get('job_id', '')} — {job.get('job_name', '')} "
        f"#{job.get('build_number', '')} [{job.get('status', '')}/"
        f"{job.get('analysis_state', '')}]"
    )
    typer.echo(
        f"Tests: {counts.get('passed', 0)} passed, "
        f"{counts.get('skipped', 0)} skipped, {counts.get('failed', 0)} failed"
    )
    typer.echo(
        f"Failures: {summary.get('total_failures', 0)} "
        f"({summary.get('reviewed_count', 0)} reviewed)"
    )
    classifications = summary.get("classifications", {})
    if classifications:
        dist = ", ".join(
            f"{name}: {count}" for name, count in sorted(classifications.items())
        )
        typer.echo(f"Classifications: {dist}")

    failures = data.get("failures", [])
    if failures:
        typer.echo("\nFailures:")
        for f in failures:
            scope = (
                f" ({f.get('child_job_name', '')}#{f.get('child_build_number', 0)})"
                if f.get("child_job_name")
                else ""
            )
            reviewed = "✓" if f.get("reviewed") else "✗"
            reviewed_by = f" by {f.get('reviewed_by', '')}" if f.get("reviewed") else ""
            if f.get("reviewed") and f.get("reviewed_at"):
                reviewed_by += f", first reviewed {f['reviewed_at']}"
            typer.echo(
                f"  {reviewed} {f.get('test_name', '')}{scope} — "
                f"{f.get('classification', '')} / {f.get('pattern', '')}{reviewed_by}"
            )

    if "tests" in data:
        tests = data.get("tests") or {}
        entries = tests.get("entries", [])
        total = tests.get("total", 0)
        typer.echo(f"\nTests ({len(entries)} of {total}):")
        for entry in entries:
            icon = {"passed": "✓", "skipped": "⊘", "failed": "✗"}.get(
                entry.get("status", ""), "?"
            )
            typer.echo(
                f"  {icon} {entry.get('test_name', '')} "
                f"({entry.get('duration', 0.0):.2f}s)"
            )
        if tests.get("has_more"):
            typer.echo(
                f"\n  ... {total - len(entries) - offset} more "
                f"(use --offset {offset + limit})"
            )

    comments = data.get("comments", [])
    if comments:
        typer.echo(f"\nComments ({len(comments)}):")
        for c in comments:
            typer.echo(
                f"  [{c.get('username', '')}] {c.get('test_name', '')}: "
                f"{c.get('comment', '')}"
            )

    tracked_in = data.get("tracked_in") or {}
    if tracked_in:
        typer.echo("\nTracked In:")
        for test_key, links in tracked_in.items():
            for link in links:
                typer.echo(
                    f"  {test_key}: {link.get('tracked_in_url', '')} "
                    f"({link.get('tracked_in_type', '')}) "
                    f"by {link.get('tracked_in_by', '')}"
                )


@results_app.command("enrich-comments")
def enrich_comments_cmd(
    job_id: str = typer.Argument(help="Job ID."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Refresh PR/ticket statuses from GitHub and Jira; a result may be served from the server's 60 s per-job cache."""
    data = _run_client_command(
        json_output,
        lambda c: c.enrich_comments(job_id),
        emit_output=False,
    )
    if not _state.get("json", False):
        # Server sends {comment_id: [badges]}; count the comments and their badges.
        enrichments = data.get("enrichments") or {}
        comments = len(enrichments)
        badges = sum(len(badge_list) for badge_list in enrichments.values())
        typer.echo(f"Enriched {comments} comment(s).")
        typer.echo(f"Status badges: {badges}.")
        # An empty mapping is also what a failed lookup returns (#452).
        if data.get("failed"):
            typer.echo("Some lookups failed; these counts may be incomplete.")


# -- Analyze ------------------------------------------------------------------


def _apply_common_config_defaults(
    cfg: ServerConfig | None,
    extras: dict[str, Any],
    *,
    include_jenkins: bool = False,
) -> None:
    """Apply config-file defaults to the extras dict (lowest priority).

    String, integer, and boolean config fields for AI, Jira, tests repo, and
    GitHub are merged.  When *include_jenkins* is True, Jenkins-specific fields
    (URL, user, password, SSL, timeout, poll, wait) are also included.
    """
    if not cfg:
        return

    # String fields from config — only set if non-empty
    _cfg_str_fields: dict[str, str] = {
        "tests_repo_url": cfg.tests_repo_url,
        "tests_repo_token": cfg.tests_repo_token,
        "atlassian_oauth_cloud_id": cfg.atlassian_oauth_cloud_id,
        "jira_site_url": cfg.jira_site_url,
        "jira_project_key": cfg.jira_project_key,
        "github_token": cfg.github_token,
        "ai_provider": cfg.ai_provider,
        "ai_model": cfg.ai_model,
        "ai_thinking_level": cfg.ai_thinking_level,
    }
    if include_jenkins:
        _cfg_str_fields.update(
            {
                "jenkins_url": cfg.jenkins_url,
                "jenkins_user": cfg.jenkins_user,
                "jenkins_password": cfg.jenkins_password,
            }
        )
    for key, value in _cfg_str_fields.items():
        if value:
            extras[key] = value

    # Integer fields — only forward non-default values
    _cfg_int_fields: dict[str, int] = {
        "ai_call_timeout": cfg.ai_call_timeout,
        "max_concurrent_ai_calls": cfg.max_concurrent_ai_calls,
        "jira_max_results": cfg.jira_max_results,
    }
    _cfg_int_defaults: dict[str, int] = {
        "ai_call_timeout": ServerConfig.ai_call_timeout,
        "max_concurrent_ai_calls": ServerConfig.max_concurrent_ai_calls,
        "jira_max_results": ServerConfig.jira_max_results,
    }
    if include_jenkins:
        _cfg_int_fields.update(
            {
                "jenkins_timeout": cfg.jenkins_timeout,
                "poll_interval_minutes": cfg.poll_interval_minutes,
                "max_wait_minutes": cfg.max_wait_minutes,
            }
        )
        _cfg_int_defaults.update(
            {
                "jenkins_timeout": ServerConfig.jenkins_timeout,
                "poll_interval_minutes": ServerConfig.poll_interval_minutes,
                "max_wait_minutes": ServerConfig.max_wait_minutes,
            }
        )
    for int_key, int_value in _cfg_int_fields.items():
        if int_value == _cfg_int_defaults[int_key]:
            continue
        if int_key == "max_wait_minutes":
            if int_value < 0:
                typer.echo(f"Error: config {int_key} must be non-negative.", err=True)
                raise typer.Exit(1)
        elif int_value <= 0:
            typer.echo(f"Error: config {int_key} must be greater than 0.", err=True)
            raise typer.Exit(1)
        extras[int_key] = int_value

    # Boolean fields — forward when they differ from the dataclass default
    if cfg.enable_jira is not None:
        extras["enable_jira"] = cfg.enable_jira
    if include_jenkins:
        if cfg.jenkins_ssl_verify is not None:
            extras["jenkins_ssl_verify"] = cfg.jenkins_ssl_verify
        if cfg.wait_for_completion is not None:
            extras["wait_for_completion"] = cfg.wait_for_completion


def _parse_cli_thinking_level(raw: str) -> str:
    """Validate an optional CLI thinking-level flag and exit cleanly on error."""
    if not raw:
        return ""
    from rootcoz.ai_client import validate_optional_thinking_level

    try:
        return validate_optional_thinking_level(raw) or ""
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from None


def _apply_common_cli_overrides(
    extras: dict[str, Any],
    *,
    provider: str,
    model: str,
    jira: bool | None,
    str_fields: dict[str, str],
    int_fields: dict[str, int | None],
    bool_fields: dict[str, bool | None],
    max_concurrent: int,
) -> None:
    """Apply CLI flag overrides (highest priority) to the extras dict."""
    if provider:
        extras["ai_provider"] = provider
    if model:
        extras["ai_model"] = model
    if jira is not None:
        extras["enable_jira"] = jira

    for str_key, str_value in str_fields.items():
        if str_value:
            extras[str_key] = str_value

    for int_key, int_value in int_fields.items():
        if int_value is not None:
            extras[int_key] = int_value

    for bool_key, bool_value in bool_fields.items():
        if bool_value is not None:
            extras[bool_key] = bool_value

    if max_concurrent > 0:
        extras["max_concurrent_ai_calls"] = max_concurrent


def _apply_peer_and_repos(
    extras: dict[str, Any],
    *,
    peers: str,
    peer_analysis_max_rounds: int | None,
    additional_repos: str,
    cfg: ServerConfig | None,
) -> None:
    """Parse peer AI configs and additional repos into the extras dict."""
    peers_raw = (peers.strip() if peers else "") or (cfg.peers if cfg else "")
    if peers_raw and peers_raw.strip():
        try:
            extras["peer_ai_configs"] = parse_peer_configs(peers_raw)
        except ValueError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=1) from None
    if peer_analysis_max_rounds is not None:
        if not 1 <= peer_analysis_max_rounds <= 10:
            typer.echo(
                "Error: --peer-analysis-max-rounds must be between 1 and 10.", err=True
            )
            raise typer.Exit(1) from None
        extras["peer_analysis_max_rounds"] = peer_analysis_max_rounds
    elif cfg and cfg.peer_analysis_max_rounds:
        if not 1 <= cfg.peer_analysis_max_rounds <= 10:
            typer.echo(
                "Error: config peer_analysis_max_rounds must be between 1 and 10.",
                err=True,
            )
            raise typer.Exit(1) from None
        extras["peer_analysis_max_rounds"] = cfg.peer_analysis_max_rounds

    additional_repos_raw = (additional_repos.strip() if additional_repos else "") or (
        cfg.additional_repos if cfg else ""
    )
    if additional_repos_raw and additional_repos_raw.strip():
        try:
            extras["additional_repos"] = parse_additional_repos(additional_repos_raw)
        except ValueError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=1) from None


def _emit_queued_output(data: dict[str, Any]) -> None:
    """Print queued-job output — JSON or human-readable."""
    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        _echo_queued_job(data)


def _build_waiver_payload(
    *,
    subject_type: str = "",
    subject_identifier: str = "",
    product_version: str = "",
    testcases: Sequence[str] | None = None,
) -> dict[str, Any] | None:
    """Validate and build the optional ``waiver`` dict for analyze/submit."""
    raw_testcases = list(testcases) if testcases is not None else []
    if not (subject_type or subject_identifier or product_version or raw_testcases):
        return None

    st = subject_type.strip()
    si = subject_identifier.strip()
    pv = product_version.strip()

    missing: list[str] = []
    if not st:
        missing.append("--waiver-subject-type")
    if not si:
        missing.append("--waiver-subject-identifier")
    if not pv:
        missing.append("--waiver-product-version")
    if not raw_testcases:
        missing.append("--waiver-testcase")
    if missing:
        raise click.UsageError(
            "All 4 waiver options (--waiver-subject-type, "
            "--waiver-subject-identifier, --waiver-product-version, "
            f"--waiver-testcase) are required together; missing: {', '.join(missing)}."
        )

    if len(raw_testcases) > MAX_GREENWAVE_TESTCASES:
        raise click.UsageError(
            f"--waiver-testcase supports at most {MAX_GREENWAVE_TESTCASES} entries "
            f"(got {len(raw_testcases)})."
        )

    cleaned_testcases: list[str] = []
    for entry in raw_testcases:
        cleaned = entry.strip()
        if not cleaned:
            raise click.UsageError("--waiver-testcase must not contain blank entries.")
        if len(cleaned) > MAX_WAIVER_TESTCASE_LEN:
            raise click.UsageError(
                f"--waiver-testcase entries must be at most "
                f"{MAX_WAIVER_TESTCASE_LEN} characters."
            )
        cleaned_testcases.append(cleaned)

    return {
        "subject_type": st,
        "subject_identifier": si,
        "product_version": pv,
        "testcases": list(dict.fromkeys(cleaned_testcases)),
    }


@app.command()
def analyze(
    ctx: typer.Context,
    source: str = typer.Option(
        "jenkins",
        "--source",
        help="Analysis source: jenkins, file, prow, or raw.",
    ),
    job_name: str = typer.Option(
        "",
        "--job-name",
        "-j",
        help=(
            "Job name (required when --source jenkins or prow; "
            "optional override for --source file or raw)."
        ),
    ),
    build_number: str = typer.Option(
        "",
        "--build-number",
        "-b",
        help=(
            "Build number (Jenkins; optional positive integer for file/raw) "
            "or Prow build ID as numeric string (required for jenkins and prow sources)."
        ),
    ),
    build_url: str = typer.Option(
        "",
        "--build-url",
        "--ci-build-url",
        help=(
            "Optional CI build URL for file/raw uploads (http:// or https://; "
            "linked in RootCoz UI and Datadog events)."
        ),
    ),
    xml_file: str = typer.Option(
        "",
        "--file",
        "-f",
        help="Path to JUnit XML file (required when --source file).",
    ),
    prow_url: str = typer.Option(
        "",
        "--prow-url",
        envvar="PROW_URL",
        help="Prow Deck URL (overrides server PROW_URL default).",
    ),
    gcs_bucket: str = typer.Option(
        "",
        "--gcs-bucket",
        envvar="GCS_BUCKET",
        help="GCS bucket for Prow artifacts (overrides server GCS_BUCKET default).",
    ),
    gcs_prefix: str = typer.Option(
        "",
        "--gcs-prefix",
        help=(
            "GCS object prefix; must end with /{job_name}/{build_id} "
            "(e.g. pr-logs/pull/org_repo/123/my-job/456). "
            "Leave empty for auto-resolution."
        ),
    ),
    name: _NameOpt = "",
    provider: _ProviderOpt = "",
    model: _ModelOpt = "",
    ai_thinking_level: _AiThinkingLevelOpt = "",
    jira: _JiraToggleOpt = None,
    jenkins_url: str = typer.Option(
        "", "--jenkins-url", envvar="JENKINS_URL", help="Jenkins server URL."
    ),
    jenkins_user: str = typer.Option(
        "", "--jenkins-user", envvar="JENKINS_USER", help="Jenkins username."
    ),
    jenkins_password: str = typer.Option(
        "",
        "--jenkins-password",
        envvar="JENKINS_PASSWORD",
        help="Jenkins password or API token.",
    ),
    jenkins_ssl_verify: bool | None = typer.Option(
        None,
        "--jenkins-ssl-verify/--no-jenkins-ssl-verify",
        help="Jenkins SSL certificate verification.",
    ),
    jenkins_timeout: int | None = typer.Option(
        None,
        "--jenkins-timeout",
        help="Jenkins API request timeout in seconds.",
    ),
    jenkins_artifacts_max_size_mb: int | None = typer.Option(
        None,
        "--jenkins-artifacts-max-size-mb",
        help="Maximum Jenkins artifacts size in MB.",
    ),
    get_job_artifacts: bool | None = typer.Option(
        None,
        "--get-job-artifacts/--no-get-job-artifacts",
        help="Download all build artifacts for AI context.",
    ),
    tests_repo_url: _TestsRepoUrlOpt = "",
    tests_repo_token: _TestsRepoTokenOpt = "",
    atlassian_oauth_cloud_id: _AtlassianCloudIdOpt = "",
    jira_site_url: _JiraSiteUrlOpt = "",
    jira_project_key: _JiraProjectKeyOpt = "",
    jira_max_results: _JiraMaxResultsOpt = None,
    github_token: _GithubTokenOpt = "",
    ai_call_timeout: _AiCallTimeoutOpt = None,
    raw_prompt: _RawPromptOpt = "",
    issue_prompt: _IssuePromptOpt = "",
    peers: _PeersOpt = "",
    peer_analysis_max_rounds: _PeerMaxRoundsOpt = None,
    additional_repos: _AdditionalReposOpt = "",
    wait_for_completion: bool | None = typer.Option(
        None,
        "--wait/--no-wait",
        help="Wait for Jenkins job to complete before analyzing.",
    ),
    poll_interval: int = typer.Option(
        None, "--poll-interval", help="Minutes between Jenkins polls."
    ),
    max_wait: int = typer.Option(
        None, "--max-wait", help="Maximum minutes to wait for completion."
    ),
    max_concurrent: _MaxConcurrentOpt = 0,
    failures: str = typer.Option(
        "",
        "--failures",
        help='JSON list of failed test entries (for type=raw). Format: \'[{"test_name": "...", "error_message": "..."}]\'',
    ),
    passed_tests: str = typer.Option(
        "",
        "--passed-tests",
        help='JSON list of passed test entries (for type=raw). Format: \'[{"test_name": "...", "duration": 0.1, "status": "passed"}]\'',
    ),
    skipped_tests: str = typer.Option(
        "",
        "--skipped-tests",
        help='JSON list of skipped test entries (for type=raw). Format: \'[{"test_name": "...", "duration": 0.0, "status": "skipped"}]\'',
    ),
    tags: list[str] = _TAG_OPTION,
    label: list[str] = _ANALYZE_LABEL_OPTION,
    team: str = typer.Option(
        "",
        "--team",
        help=(
            "Owning team for job metadata (<=64 chars; takes precedence over "
            "metadata-rules.yaml when unset)."
        ),
    ),
    tier: str = typer.Option(
        "",
        "--tier",
        help=(
            "Service tier for job metadata (<=32 chars; takes precedence over "
            "metadata-rules.yaml when unset)."
        ),
    ),
    version: str = typer.Option(
        "",
        "--version",
        help=(
            "Version label for job metadata (<=64 chars; takes precedence over "
            "metadata-rules.yaml when unset)."
        ),
    ),
    waiver_subject_type: str = typer.Option(
        "",
        "--waiver-subject-type",
        help=(
            "WaiverDB subject_type (e.g. 'koji_build', 'product-build'); "
            "requires all 4 --waiver-* options."
        ),
    ),
    waiver_subject_identifier: str = typer.Option(
        "",
        "--waiver-subject-identifier",
        help=(
            "WaiverDB subject_identifier (e.g. build NVR); "
            "requires all 4 --waiver-* options."
        ),
    ),
    waiver_product_version: str = typer.Option(
        "",
        "--waiver-product-version",
        help=(
            "WaiverDB product_version (e.g. 'rhel-9', 'my-product-4.2'); "
            "requires all 4 --waiver-* options."
        ),
    ),
    waiver_testcase: list[str] = _WAIVER_TESTCASE_OPTION,
    json_output: bool = _JSON_OPTION,
) -> None:
    """Submit an analysis job (Jenkins, JUnit XML file, Prow CI, or raw failures)."""
    _set_json(json_output)

    if source not in ("jenkins", "file", "prow", "raw"):
        typer.echo(
            "Error: --source must be 'jenkins', 'file', 'prow', or 'raw'.", err=True
        )
        raise typer.Exit(1)

    if source in ("jenkins", "prow"):
        if not job_name:
            typer.echo(
                f"Error: --job-name is required when --source {source}.", err=True
            )
            raise typer.Exit(1)
        if not build_number:
            typer.echo(
                f"Error: --build-number is required when --source {source}.", err=True
            )
            raise typer.Exit(1)

        if source == "prow":
            from rootcoz.prow_validation import (
                validate_prow_build_id,
                validate_prow_job_name,
            )

            try:
                job_name = validate_prow_job_name(job_name)
            except ValueError as exc:
                typer.echo(f"Error: invalid Prow job name: {exc}", err=True)
                raise typer.Exit(1) from None
            try:
                build_number = validate_prow_build_id(build_number)
            except ValueError as exc:
                typer.echo(f"Error: invalid Prow build ID: {exc}", err=True)
                raise typer.Exit(1) from None
    elif source == "file":
        if not xml_file:
            typer.echo("Error: --file is required when --source file.", err=True)
            raise typer.Exit(1)
        xml_path = Path(xml_file)
        if not xml_path.exists() or not xml_path.is_file():
            typer.echo(f"Error: file not found: {xml_file}", err=True)
            raise typer.Exit(1)

    job_name_explicit = (
        ctx.get_parameter_source("job_name") == ParameterSource.COMMANDLINE
    )
    if source in ("file", "raw") and (job_name or job_name_explicit):
        from rootcoz.models import validate_file_job_name

        try:
            job_name = validate_file_job_name(job_name)
        except ValueError as exc:
            typer.echo(f"Error: invalid job name: {exc}", err=True)
            raise typer.Exit(1) from None

    _positive_int_fields: dict[str, int | None] = {
        "--jira-max-results": jira_max_results,
        "--ai-call-timeout": ai_call_timeout,
    }
    jenkins_build_number = 0
    file_or_raw_build_number: int | None = None
    clean_build_url = ""
    build_number_explicit = (
        ctx.get_parameter_source("build_number") == ParameterSource.COMMANDLINE
    )
    if source == "jenkins":
        try:
            jenkins_build_number = int(build_number)
        except ValueError:
            typer.echo(
                "Error: --build-number must be a positive integer for Jenkins.",
                err=True,
            )
            raise typer.Exit(1) from None
        if jenkins_build_number <= 0:
            typer.echo("Error: --build-number must be greater than 0.", err=True)
            raise typer.Exit(1)
        _positive_int_fields["--poll-interval"] = poll_interval
        _positive_int_fields["--jenkins-artifacts-max-size-mb"] = (
            jenkins_artifacts_max_size_mb
        )
        _positive_int_fields["--jenkins-timeout"] = jenkins_timeout
    elif source in ("file", "raw") and (build_number or build_number_explicit):
        try:
            file_or_raw_build_number = int(build_number)
        except ValueError:
            typer.echo(
                "Error: --build-number must be a positive integer.",
                err=True,
            )
            raise typer.Exit(1) from None
        if (
            file_or_raw_build_number <= 0
            or file_or_raw_build_number > MAX_SAFE_BUILD_NUMBER
        ):
            typer.echo(
                f"Error: --build-number must be between 1 and {MAX_SAFE_BUILD_NUMBER}.",
                err=True,
            )
            raise typer.Exit(1)

    if build_url:
        if source not in ("file", "raw"):
            typer.echo(
                "Error: --build-url is only supported for --source file and --source raw.",
                err=True,
            )
            raise typer.Exit(1)
        from rootcoz.url_utils import normalize_build_url

        try:
            clean_build_url = (
                normalize_build_url(build_url, field_name="--build-url") or ""
            )
        except ValueError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(1) from None
    for flag_name, flag_value in _positive_int_fields.items():
        if flag_value is not None and flag_value <= 0:
            typer.echo(f"Error: {flag_name} must be greater than 0.", err=True)
            raise typer.Exit(1)
    if source == "jenkins" and max_wait is not None and max_wait < 0:
        typer.echo("Error: --max-wait must be non-negative.", err=True)
        raise typer.Exit(1)
    if max_concurrent < 0:
        typer.echo("Error: --max-concurrent must be non-negative.", err=True)
        raise typer.Exit(1)

    # Start from config defaults (lowest priority), then overlay CLI flags.
    extras: dict[str, Any] = {}
    cfg = _state.get("server_config")
    _apply_common_config_defaults(cfg, extras, include_jenkins=(source == "jenkins"))

    ai_thinking_level = _parse_cli_thinking_level(ai_thinking_level)

    # CLI flags override config (highest priority).
    _apply_common_cli_overrides(
        extras,
        provider=provider,
        model=model,
        jira=jira,
        str_fields={
            "ai_thinking_level": ai_thinking_level,
            "jenkins_url": jenkins_url,
            "jenkins_user": jenkins_user,
            "jenkins_password": jenkins_password,
            "tests_repo_url": tests_repo_url,
            "tests_repo_token": tests_repo_token,
            "atlassian_oauth_cloud_id": atlassian_oauth_cloud_id,
            "jira_site_url": jira_site_url,
            "jira_project_key": jira_project_key,
            "github_token": github_token,
            "raw_prompt": raw_prompt,
            "issue_prompt": issue_prompt,
            "team": team,
            "tier": tier,
            "version": version,
        },
        int_fields={
            "jira_max_results": jira_max_results,
            "ai_call_timeout": ai_call_timeout,
            "jenkins_artifacts_max_size_mb": jenkins_artifacts_max_size_mb,
            "jenkins_timeout": jenkins_timeout,
            "poll_interval_minutes": poll_interval,
            "max_wait_minutes": max_wait,
        },
        bool_fields={
            "jenkins_ssl_verify": jenkins_ssl_verify,
            "get_job_artifacts": get_job_artifacts,
            "wait_for_completion": wait_for_completion,
        },
        max_concurrent=max_concurrent,
    )

    # An explicitly passed empty --tests-repo-url clears the server default;
    # the option's "" default keeps its "unset" meaning (#562).
    if ctx.get_parameter_source("tests_repo_url") == ParameterSource.COMMANDLINE:
        extras["tests_repo_url"] = tests_repo_url

    _apply_peer_and_repos(
        extras,
        peers=peers,
        peer_analysis_max_rounds=peer_analysis_max_rounds,
        additional_repos=additional_repos,
        cfg=cfg,
    )

    if tags:
        extras["tags"] = tags

    waiver_payload = _build_waiver_payload(
        subject_type=waiver_subject_type,
        subject_identifier=waiver_subject_identifier,
        product_version=waiver_product_version,
        testcases=waiver_testcase,
    )
    if waiver_payload is not None:
        extras["waiver"] = waiver_payload

    # Raw test lists (type=raw only — API validates and rejects for other types)
    for raw_field, raw_json in (
        ("failures", failures),
        ("passed_tests", passed_tests),
        ("skipped_tests", skipped_tests),
    ):
        if raw_json:
            try:
                extras[raw_field] = json_mod.loads(raw_json)
            except json_mod.JSONDecodeError:
                typer.echo(
                    f"Error: --{raw_field.replace('_', '-')} must be valid JSON.",
                    err=True,
                )
                raise typer.Exit(1)

    if label:
        extras["labels"] = label
    elif cfg and cfg.labels.strip():
        extras["labels"] = _split_csv(cfg.labels)

    # Strip Jenkins-specific fields for non-Jenkins sources
    if source in ("file", "prow", "raw"):
        for key in (
            "jenkins_url",
            "jenkins_user",
            "jenkins_password",
            "jenkins_ssl_verify",
            "jenkins_timeout",
            "jenkins_artifacts_max_size_mb",
            "wait_for_completion",
            "poll_interval_minutes",
            "max_wait_minutes",
        ):
            extras.pop(key, None)
    # Prow honours --get-job-artifacts, so only file/raw drop it
    if source in ("file", "raw"):
        extras.pop("get_job_artifacts", None)
    # Strip Prow-specific fields for non-Prow sources
    if source != "prow":
        for key in ("prow_url", "gcs_bucket", "gcs_prefix"):
            extras.pop(key, None)

    try:
        client = _get_client()
        data: dict[str, Any]
        ingest_only = ctx.info_name == "submit"
        if source == "jenkins":
            post = client.submit if ingest_only else client.analyze
            data = post(job_name, jenkins_build_number, name=name, **extras)
        elif source == "raw":
            if not any(
                extras.get(k) for k in ("failures", "passed_tests", "skipped_tests")
            ):
                typer.echo(
                    "Error: --source raw requires at least one of --failures, "
                    "--passed-tests, or --skipped-tests.",
                    err=True,
                )
                raise typer.Exit(1)
            post = client.submit if ingest_only else client.analyze
            data = post(
                job_name=job_name if (job_name or job_name_explicit) else None,
                build_number=file_or_raw_build_number,
                name=name,
                build_url=clean_build_url,
                type="raw",
                **extras,
            )
        elif source == "prow":
            extras["prow_job_name"] = job_name
            extras["build_id"] = build_number
            # Apply config defaults for prow-specific fields (CLI flag overrides config)
            effective_prow_url = prow_url or (cfg.prow_url if cfg else "")
            effective_gcs_bucket = gcs_bucket or (cfg.gcs_bucket if cfg else "")
            if effective_prow_url:
                extras["prow_url"] = effective_prow_url
            if effective_gcs_bucket:
                extras["gcs_bucket"] = effective_gcs_bucket
            if gcs_prefix:
                extras["gcs_prefix"] = gcs_prefix
            post = client.submit if ingest_only else client.analyze
            data = post(name=name, type="prow", **extras)
        else:
            try:
                raw_xml = Path(xml_file).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                typer.echo(f"Error: cannot read XML file '{xml_file}': {exc}", err=True)
                raise typer.Exit(1) from None
            post_file = client.submit_file if ingest_only else client.analyze_file
            data = post_file(
                raw_xml,
                name=name,
                job_name=job_name,
                build_number=file_or_raw_build_number,
                build_url=clean_build_url,
                **extras,
            )
    except RootCozError as err:
        _handle_error(err)

    _emit_queued_output(data)


app.command("submit", help="Queue CI ingest without AI (same flags as analyze).")(
    analyze
)


@results_app.command("analyze")
def results_analyze(
    job_id: str = typer.Argument(help="Submitted job ID to analyze in place."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Run AI analysis on a submitted job (same job_id)."""
    data = _run_client_command(
        json_output,
        lambda c: c.analyze_submitted(job_id),
        emit_output=False,
    )
    if not _state.get("json", False):
        _echo_queued_job(data, prefix="Analysis")


def _echo_queued_job(data: dict[str, Any], prefix: str = "Job") -> None:
    """Print queued-job confirmation lines (shared by re-analyze commands)."""
    typer.echo(f"{prefix} queued: {data.get('job_id', '')}")
    typer.echo(f"Status: {data.get('status', '')}")
    typer.echo(f"Poll: {data.get('result_url', '')}")


@app.command("re-analyze")
def re_analyze_cmd(
    job_id: str = typer.Argument(help="Job ID of the analysis to re-run."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Re-analyze a previously analyzed job with the same settings."""
    data = _run_client_command(
        json_output,
        lambda c: c.re_analyze(job_id),
        emit_output=False,
    )
    if not _state.get("json", False):
        _echo_queued_job(data, prefix="Re-analysis")


# -- Failure ------------------------------------------------------------------


def _echo_peer_debate(peer_debate: dict[str, Any]) -> None:
    """Print the peer debate trail, with per-peer causes kept control-safe."""
    consensus = "reached" if peer_debate.get("consensus_reached") else "not reached"
    typer.echo(
        f"\nPeer Debate: consensus {consensus}, "
        f"rounds {peer_debate.get('rounds_used', 0)}/{peer_debate.get('max_rounds', 0)}"
    )
    for entry in peer_debate.get("rounds") or []:
        agrees = entry.get("agrees_with_orchestrator")
        outcome = (
            "Agrees" if agrees is True else "Disagrees" if agrees is False else "Failed"
        )
        line = (
            f"  Round {entry.get('round', '')} {entry.get('role', '')}"
            f" {entry.get('ai_provider', '')}/{entry.get('ai_model', '')}"
            f" [{entry.get('classification', '')}] {outcome}"
        )
        if entry.get("warning"):
            line += " Turn warning"
        typer.echo(single_line_diagnostic(line))
        if entry.get("error"):
            typer.echo(f"    Error: {single_line_diagnostic(str(entry['error']))}")
        if entry.get("warning"):
            typer.echo(f"    Warning: {single_line_diagnostic(str(entry['warning']))}")


@failure_app.command("show")
def failure_show(
    failure_uuid: str = typer.Argument(help="UUID of the failure to look up."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show a failure analysis by its UUID."""
    data = _run_client_command(
        json_output,
        lambda c: c.get_failure(failure_uuid),
        emit_output=False,
    )
    if not _state.get("json", False):
        failure = data.get("failure", {})
        typer.echo(f"Job ID: {data.get('job_id', '')}")
        typer.echo(f"Test: {failure.get('test_name', '')}")
        typer.echo(f"Error: {failure.get('error', '')}")
        analysis = failure.get("analysis", {})
        if analysis.get("classification"):
            typer.echo(f"Classification: {analysis['classification']}")
        if analysis.get("details"):
            typer.echo(f"\nDetails:\n{analysis['details']}")
        if failure.get("peer_debate"):
            _echo_peer_debate(failure["peer_debate"])


@failure_app.command("re-analyze")
def failure_re_analyze_cmd(
    failure_uuid: str = typer.Argument(help="UUID of the failure to re-analyze."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Re-analyze a single failure by its UUID."""
    data = _run_client_command(
        json_output,
        lambda c: c.re_analyze_failure(failure_uuid),
        emit_output=False,
    )
    if not _state.get("json", False):
        _echo_queued_job(data, prefix="Re-analysis")


# -- Abort --------------------------------------------------------------------


@app.command()
def abort(
    job_id: str = typer.Argument(help="Job ID to abort."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Abort a running or waiting analysis."""
    data = _run_client_command(
        json_output,
        lambda c: c.abort_job(job_id=job_id),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Job {job_id}: {data.get('status', 'unknown')}")
        if data.get("message"):
            typer.echo(f"  {data['message']}")


# -- Status -------------------------------------------------------------------


@app.command()
def status(
    job_id: str = typer.Argument(help="Job ID to check."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Check analysis status for a job."""
    _set_json(json_output)
    try:
        client = _get_client()
        data = client.get_result(job_id)
    except RootCozError as err:
        _handle_error(err)
    if _state.get("json"):
        print_output(data, columns=[], as_json=True)
    else:
        print_output(
            {"job_id": data.get("job_id", ""), "status": data.get("status", "")},
            columns=["job_id", "status"],
            as_json=False,
        )
        origin_id = data.get("reanalyzed_from_job_id", "")
        if origin_id:
            origin_name = data.get("origin_job_name", "")
            label = (
                f"{origin_id} ({origin_name})"
                if origin_name and origin_name != origin_id
                else origin_id
            )
            typer.echo(f"Reanalyzed from: {label}")
        queue = data.get("queue")
        if queue:
            typer.echo(f"Queue: {queue.get('message', '')}")


# -- History ------------------------------------------------------------------


@history_app.command("test")
def history_test(
    test_name: str = typer.Argument(help="Fully qualified test name."),
    limit: int = typer.Option(20, "--limit", "-l"),
    job_name: str = typer.Option("", "--job-name", "-j"),
    exclude_job_id: str = typer.Option(
        "", "--exclude-job-id", help="Exclude results from this job ID."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show failure history for a specific test."""
    _set_json(json_output)
    try:
        client = _get_client()
        data = client.get_test_history(
            test_name, limit=limit, job_name=job_name, exclude_job_id=exclude_job_id
        )
    except RootCozError as err:
        _handle_error(err)

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        failure_rate = data.get("failure_rate")
        rate_str = f"{failure_rate:.1%}" if failure_rate is not None else "N/A"
        typer.echo(f"Test: {data.get('test_name', '')}")
        if "total_runs" in data:
            typer.echo(f"Total runs: {data['total_runs']}")
        if data.get("passes") is not None:
            typer.echo(f"Passes: {data['passes']}")
        typer.echo(f"Failures: {data.get('failures', 0)}")
        if data.get("skipped", 0) > 0:
            typer.echo(f"Skipped: {data['skipped']}")
        typer.echo(f"Failure rate: {rate_str}")
        if "consecutive_failures" in data:
            typer.echo(f"Consecutive failures: {data['consecutive_failures']}")
        typer.echo(f"Last classification: {data.get('last_classification') or 'N/A'}")
        runs = data.get("recent_runs", [])
        if runs:
            typer.echo("\nRecent runs:")
            print_output(
                runs,
                columns=["job_name", "build_number", "classification", "analyzed_at"],
                labels={"build_number": "BUILD", "analyzed_at": "DATE"},
                as_json=False,
            )
        comments = data.get("comments", [])
        if comments:
            typer.echo("\nComments:")
            print_output(
                comments,
                columns=["username", "comment", "created_at"],
                labels={"created_at": "DATE"},
                as_json=False,
            )


@history_app.command("search")
def history_search(
    signature: str = typer.Option(
        ..., "--signature", "-s", help="Error signature hash."
    ),
    exclude_job_id: str = typer.Option(
        "", "--exclude-job-id", help="Exclude results from this job ID."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Find tests that failed with the same error signature."""
    _set_json(json_output)
    try:
        client = _get_client()
        data = client.search_by_signature(signature, exclude_job_id=exclude_job_id)
    except RootCozError as err:
        _handle_error(err)

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        typer.echo(f"Signature: {data.get('signature', '')}")
        typer.echo(f"Total occurrences: {data.get('total_occurrences', 0)}")
        typer.echo(f"Unique tests: {data.get('unique_tests', 0)}")
        tests = data.get("tests", [])
        if tests:
            print_output(
                tests,
                columns=["test_name", "occurrences"],
                as_json=False,
            )


@history_app.command("stats")
def history_stats(
    job_name: str = typer.Argument(help="CI job name (top-level or child job name)."),
    exclude_job_id: str = typer.Option(
        "", "--exclude-job-id", help="Exclude results from this job ID."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show aggregate statistics for a job."""
    _set_json(json_output)
    try:
        client = _get_client()
        data = client.get_job_stats(job_name, exclude_job_id=exclude_job_id)
    except RootCozError as err:
        _handle_error(err)

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        overall_rate = data.get("overall_failure_rate")
        overall_rate_str = f"{overall_rate:.1%}" if overall_rate is not None else "N/A"
        typer.echo(f"Job: {data.get('job_name', '')}")
        typer.echo(f"Builds analyzed: {data.get('total_builds_analyzed', 0)}")
        typer.echo(f"Builds with failures: {data.get('builds_with_failures', 0)}")
        typer.echo(f"Failure rate: {overall_rate_str}")
        failures = data.get("most_common_failures", [])
        if failures:
            typer.echo("\nMost common failures:")
            print_output(
                failures,
                columns=["test_name", "count", "classification"],
                as_json=False,
            )


@history_app.command("failures")
def history_failures(
    limit: int = typer.Option(50, "--limit", "-l"),
    offset: int = typer.Option(0, "--offset", "-o"),
    search: str = typer.Option(
        "",
        "--search",
        "-s",
        help="Search test names, error messages, and top-level or child job names.",
    ),
    classification: str = typer.Option("", "--classification", "-c"),
    job_name: str = typer.Option("", "--job-name", "-j"),
    json_output: bool = _JSON_OPTION,
) -> None:
    """List paginated failure history."""
    _set_json(json_output)
    try:
        client = _get_client()
        data = client.get_all_failures(
            search=search,
            job_name=job_name,
            classification=classification,
            limit=limit,
            offset=offset,
        )
    except RootCozError as err:
        _handle_error(err)

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        failures = data.get("failures", [])
        typer.echo(
            f"Total: {data.get('total', 0)} (showing {len(failures)}, offset {data.get('offset', 0)})"
        )
        if failures:
            print_output(
                failures,
                columns=["test_name", "job_name", "classification", "analyzed_at"],
                labels={"analyzed_at": "DATE"},
                as_json=False,
            )


# -- Classify -----------------------------------------------------------------


@app.command()
def classify(
    test_name: str = typer.Argument(help="Fully qualified test name."),
    classification: str = typer.Option(
        ...,
        "--type",
        "-t",
        help="FLAKY, REGRESSION, INFRASTRUCTURE, KNOWN_BUG, or INTERMITTENT.",
    ),
    job_id: str = typer.Option(
        ..., "--job-id", help="Job ID this classification applies to."
    ),
    reason: str = typer.Option("", "--reason", "-r", help="Reason for classification."),
    job_name: str = typer.Option("", "--job-name", "-j"),
    references: str = typer.Option("", "--references", help="Bug URLs or ticket keys."),
    child_job: str = typer.Option("", "--child-job", help="Child job name."),
    child_build: int = typer.Option(0, "--child-build", help="Child build number."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Classify a test failure."""
    _validate_child_scope(child_job, child_build)
    _set_json(json_output)
    try:
        client = _get_client()
        data = client.classify_test(
            test_name=test_name,
            classification=classification.upper(),
            job_id=job_id,
            reason=reason,
            job_name=child_job if child_job else job_name,
            references=references,
            child_build_number=child_build,
        )
    except RootCozError as err:
        _handle_error(err)
    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        typer.echo(f"Classification created (id: {data.get('id', '')})")


# -- Classifications ---------------------------------------------------------


@classifications_app.command("list")
def classifications_list(
    job_id: str = typer.Option("", "--job-id"),
    test_name: str = typer.Option("", "--test-name", "-t"),
    classification: str = typer.Option("", "--type", "-c"),
    job_name: str = typer.Option("", "--job-name", "-j"),
    parent_job_name: str = typer.Option(
        "", "--parent-job-name", help="Filter by parent job name."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """List test classifications."""
    _set_json(json_output)
    try:
        client = _get_client()
        data = client.get_classifications(
            test_name=test_name,
            classification=classification.upper() if classification else "",
            job_name=job_name,
            parent_job_name=parent_job_name,
            job_id=job_id,
        )
    except RootCozError as err:
        _handle_error(err)

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        items = data.get("classifications", [])
        if items:
            rows = [
                {
                    **item,
                    "is_carried_forward": (
                        ""
                        if item.get("is_carried_forward") is None
                        else "yes"
                        if item["is_carried_forward"]
                        else "no"
                    ),
                    "error_signature": item.get("error_signature") or "",
                    "error_signature_v2": item.get("error_signature_v2") or "",
                }
                for item in items
            ]
            print_output(
                rows,
                columns=[
                    "test_name",
                    "classification",
                    "reason",
                    "created_by",
                    "is_carried_forward",
                    "error_signature",
                    "error_signature_v2",
                    "created_at",
                ],
                labels={
                    "created_by": "BY",
                    "is_carried_forward": "CARRIED FORWARD",
                    "error_signature": "SIGNATURE",
                    "error_signature_v2": "SIGNATURE V2",
                    "created_at": "DATE",
                },
                as_json=False,
            )
        else:
            typer.echo("No classifications found.")


# -- Comments -----------------------------------------------------------------


@comments_app.command("list")
def comments_list(
    job_id: str = typer.Argument(help="Job ID to list comments for."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """List comments for a job."""
    _set_json(json_output)
    try:
        client = _get_client()
        data = client.get_comments(job_id)
    except RootCozError as err:
        _handle_error(err)

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        items = data.get("comments", [])
        if items:
            print_output(
                items,
                columns=["id", "test_name", "comment", "username", "created_at"],
                labels={"created_at": "DATE"},
                as_json=False,
            )
        else:
            typer.echo("No comments for this job.")


@comments_app.command("add")
def comments_add(
    job_id: str = typer.Argument(help="Job ID."),
    test_name: str = typer.Option(..., "--test", "-t", help="Test name to comment on."),
    message: str = typer.Option(..., "--message", "-m", help="Comment text."),
    child_job_name: str = typer.Option("", "--child-job"),
    child_build_number: int = typer.Option(0, "--child-build"),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Add a comment to a test failure."""
    _validate_child_scope(child_job_name, child_build_number)
    _set_json(json_output)
    try:
        client = _get_client()
        data = client.add_comment(
            job_id=job_id,
            test_name=test_name,
            comment=message,
            child_job_name=child_job_name,
            child_build_number=child_build_number,
        )
    except RootCozError as err:
        _handle_error(err)
    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        typer.echo(f"Comment added (id: {data.get('id', '')})")


@comments_app.command("delete")
def comments_delete(
    job_id: str = typer.Argument(help="Job ID."),
    comment_id: int = typer.Argument(help="Comment ID to delete."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Delete a comment."""
    _set_json(json_output)
    try:
        client = _get_client()
        data = client.delete_comment(job_id, comment_id)
    except RootCozError as err:
        _handle_error(err)
    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        typer.echo("Comment deleted.")


# -- AI Configs ---------------------------------------------------------------


@app.command()
def capabilities(
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show which post-analysis automation features the server supports.

    Reports whether the server is configured to create GitHub issues
    and Jira bugs automatically. Requires server-level credentials.
    """
    data = _run_client_command(
        json_output,
        lambda c: c.capabilities(),
        emit_output=False,
    )
    if not _state.get("json", False):
        print_output(data, columns=[], as_json=True)


@app.command("jira-projects")
def jira_projects_cmd(
    query: str = typer.Option("", help="Search query to filter projects."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """List available Jira projects.

    The tracker credential is the account token saved in Profile Settings; this
    command sends none.
    """
    data = _run_client_command(
        json_output,
        lambda c: c.jira_projects(query=query),
        emit_output=False,
    )
    if not _state.get("json", False):
        if not data:
            typer.echo("No Jira projects found.")
        else:
            print_output(
                data,
                columns=["key", "name"],
                labels={"key": "KEY", "name": "NAME"},
                as_json=False,
            )


@app.command("jira-security-levels")
def jira_security_levels_cmd(
    project_key: str = typer.Argument(help="Jira project key."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """List security levels for a Jira project.

    The tracker credential is the account token saved in Profile Settings; this
    command sends none.
    """
    data = _run_client_command(
        json_output,
        lambda c: c.jira_security_levels(project_key=project_key),
        emit_output=False,
    )
    if not _state.get("json", False):
        if not data:
            typer.echo("No security levels found.")
        else:
            print_output(
                data,
                columns=["name", "description"],
                labels={"name": "NAME", "description": "DESCRIPTION"},
                as_json=False,
            )


# -- AI Models ----------------------------------------------------------------


def _print_ai_model_rows(models: list[dict[str, Any]]) -> None:
    """Render an id/name/session table for AI model rows.

    ``print_output`` has no derived columns, so the session cell is mapped onto
    each row here: an unsessionable id must not read as runnable.
    """
    rows = [
        {
            **m,
            "session": (
                "unknown"
                if "session_supported" not in m
                else "yes"
                if m["session_supported"]
                else "no"
            ),
        }
        for m in models
    ]
    print_output(
        rows,
        columns=["id", "name", "verified", "credential_sources", "session"],
        labels={
            "id": "MODEL ID",
            "name": "DISPLAY NAME",
            "verified": "VERIFIED",
            "credential_sources": "CREDENTIALS",
            "session": "SESSION",
        },
        as_json=False,
    )


@app.command("ai-models")
def ai_models_cmd(
    provider: str = typer.Option(
        "",
        "--provider",
        "-p",
        help="Filter by an exact Pi-sidecar provider identifier.",
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """List available AI models per provider."""
    _set_json(json_output)
    try:
        client = _get_client()
        data = client.list_ai_models(provider=provider)
    except RootCozError as err:
        _handle_error(err)

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        if provider:
            models = data.get("models", [])
            if not models:
                if data.get("modelListingSupported") is False:
                    typer.echo(
                        "This provider cannot list models for your key. Enter a model ID manually; it is unverified and may fail."
                    )
                else:
                    typer.echo(f"No models found for provider '{provider}'.")
                raise typer.Exit()
            typer.echo(f"Models for {provider}:")
            _print_ai_model_rows(models)
            if data.get("modelListingSupported") is False:
                typer.echo(
                    "Suggestions are unverified. You may enter a model ID manually; the AI call may fail."
                )
        else:
            providers_data = data.get("providers", {})
            if not providers_data:
                typer.echo("No models found.")
                raise typer.Exit()
            for prov, models in sorted(providers_data.items()):
                typer.echo(f"\n{prov} ({len(models)} models):")
                if models:
                    _print_ai_model_rows(models)


# -- Users ----------------------------------------------------------------
# Note: /api/notifications/subscribe, /api/notifications/unsubscribe, and
# /api/notifications/vapid-public-key are intentionally browser-only (Web Push
# subscriptions require a browser service worker). No CLI equivalent needed.
# See AGENTS.md CLI Parity exceptions.


@app.command("mentionable-users")
def mentionable_users_cmd(
    json_output: bool = _JSON_OPTION,
) -> None:
    """List users that can be mentioned in comments."""
    data = _run_client_command(
        json_output,
        lambda c: c.get_mentionable_users(),
        emit_output=False,
    )
    if not _state.get("json", False):
        usernames = data.get("usernames", [])
        if usernames:
            for name in usernames:
                typer.echo(name)
        else:
            typer.echo("No mentionable users found.")


@app.command("mentions")
def mentions_cmd(
    limit: int = typer.Option(50, "--limit", "-l", help="Max mentions to return."),
    offset: int = typer.Option(0, "--offset", "-o", help="Offset for pagination."),
    unread: bool = typer.Option(False, "--unread", help="Show only unread mentions."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """List your @mentions across all reports."""
    _set_json(json_output)
    try:
        client = _get_client()
        data = client.get_mentions(limit=limit, offset=offset, unread_only=unread)
    except RootCozError as err:
        _handle_error(err)

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        mentions = data.get("mentions", [])
        total = data.get("total", 0)
        unread_count = data.get("unread_count", 0)
        typer.echo(f"Total: {total} mention(s), {unread_count} unread")
        if mentions:
            print_output(
                mentions,
                columns=[
                    "id",
                    "job_id",
                    "test_name",
                    "comment",
                    "username",
                    "is_read",
                    "created_at",
                ],
                labels={"username": "BY", "is_read": "READ", "created_at": "DATE"},
                as_json=False,
            )
        else:
            typer.echo("No mentions found.")


@app.command("mentions-mark-read")
def mentions_mark_read_cmd(
    ids: str = typer.Option(
        ..., "--ids", help="Comma-separated comment IDs to mark as read."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Mark specific mentions as read."""
    raw_parts = _split_csv(ids)
    if not raw_parts:
        typer.echo("Error: --ids must contain at least one integer ID.", err=True)
        raise typer.Exit(1)
    comment_ids = []
    for part in raw_parts:
        try:
            cid = int(part)
        except ValueError:
            cid = -1
        if cid <= 0:
            typer.echo(
                f"Error: invalid ID '{part}' — must be a positive integer.", err=True
            )
            raise typer.Exit(1)
        comment_ids.append(cid)
    _run_client_command(
        json_output,
        lambda c: c.mark_mentions_read(comment_ids),
    )


@app.command("mentions-mark-all-read")
def mentions_mark_all_read_cmd(
    json_output: bool = _JSON_OPTION,
) -> None:
    """Mark all mentions as read."""
    _run_client_command(
        json_output,
        lambda c: c.mark_all_mentions_read(),
    )


# -- Bug Creation -------------------------------------------------------------


def _resolve_tracker_tokens(
    jira_project_key: str = "",
    github_repo_url: str = "",
    jira_security_level: str = "",
) -> tuple[str, str, str]:
    """Resolve the tracker destination choices with config fallback.

    Only choices are resolved: the credential is the account token saved in
    Profile Settings, which the server reads itself.
    """
    cfg = _state.get("server_config")
    return (
        jira_project_key.strip()
        or ((cfg.jira_project_key or "").strip() if cfg else ""),
        github_repo_url.strip() or ((cfg.github_repo_url or "").strip() if cfg else ""),
        jira_security_level.strip()
        or ((cfg.jira_security_level or "").strip() if cfg else ""),
    )


def _validate_issue_type(issue_type: str, option: str = "--type") -> str:
    """Validate and normalize issue type, exit on invalid input."""
    normalized = issue_type.lower()
    if normalized not in ("github", "jira"):
        typer.echo(
            f"Error: {option} must be 'github' or 'jira', got '{issue_type}'",
            err=True,
        )
        raise typer.Exit(code=1)
    return normalized


@app.command("preview-issue")
def preview_issue(
    job_id: str = typer.Argument(help="Job ID."),
    test_name: str = typer.Option(..., "--test", "-t", help="Test name."),
    issue_type: str = typer.Option(..., "--type", help="github or jira."),
    child_job_name: str = typer.Option("", "--child-job"),
    child_build_number: int = typer.Option(0, "--child-build"),
    include_links: bool = typer.Option(
        False, "--include-links", help="Include full URLs as clickable links."
    ),
    ai_provider: str = typer.Option(
        "", "--ai-provider", help="AI provider for content generation."
    ),
    ai_model: str = typer.Option(
        "", "--ai-model", help="AI model for content generation."
    ),
    github_repo_url: str = typer.Option(
        "",
        "--github-repo-url",
        help="GitHub repository URL (overrides server config).",
    ),
    jira_project_key: str = typer.Option(
        "",
        "--jira-project-key",
        help="Jira project key for bug creation (overrides server config).",
    ),
    jira_security_level: str = typer.Option(
        "",
        "--jira-security-level",
        help="Jira security level name for restricted issues.",
    ),
    issue_prompt: str = typer.Option(
        "",
        "--issue-prompt",
        help="Custom issue generation prompt (overrides .rootcoz/ROOTCOZ_ISSUE_PROMPT.md from test repo)",
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Preview generated issue content (GitHub or Jira).

    The tracker credential is the account token saved in Profile Settings; this
    command sends none.
    """
    _validate_child_scope(child_job_name, child_build_number)
    _set_json(json_output)
    normalized_type = _validate_issue_type(issue_type)
    (
        _jira_project_key,
        _github_repo_url,
        _jira_security_level,
    ) = _resolve_tracker_tokens(
        jira_project_key,
        github_repo_url,
        jira_security_level,
    )
    try:
        client = _get_client()
        if normalized_type == "github":
            data = client.preview_github_issue(
                job_id=job_id,
                test_name=test_name,
                child_job_name=child_job_name,
                child_build_number=child_build_number,
                include_links=include_links,
                ai_provider=ai_provider,
                ai_model=ai_model,
                github_repo_url=_github_repo_url,
                issue_prompt=issue_prompt,
            )
        else:
            data = client.preview_jira_bug(
                job_id=job_id,
                test_name=test_name,
                child_job_name=child_job_name,
                child_build_number=child_build_number,
                include_links=include_links,
                ai_provider=ai_provider,
                ai_model=ai_model,
                jira_project_key=_jira_project_key,
                jira_security_level=_jira_security_level,
                issue_prompt=issue_prompt,
            )
    except RootCozError as err:
        _handle_error(err)

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        typer.echo(f"Title: {data.get('title', '')}")
        typer.echo(f"\nBody:\n{data.get('body', '')}")
        similar = data.get("similar_issues", [])
        if similar:
            typer.echo(f"\nSimilar issues ({len(similar)}):")
            for s in similar:
                label = s.get("key") or f"#{s.get('number', '')}"
                typer.echo(f"  {label}: {s.get('title', '')} ({s.get('url', '')})")


@app.command("get-issue-prompt")
def get_issue_prompt(
    job_id: str = typer.Argument(help="Job ID."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Get the issue prompt from the test repo associated with a job."""
    _set_json(json_output)
    try:
        client = _get_client()
        data = client.get_issue_prompt(job_id=job_id)
    except RootCozError as err:
        _handle_error(err)

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        prompt = data.get("prompt", "")
        if prompt:
            typer.echo(prompt)
        else:
            typer.echo("No issue prompt found.")


_ATTACH_OPTION = typer.Option(
    None,
    "--attach",
    help=(
        "Local file path to attach (repeatable; max 3 files, 5 MiB each, 10 MiB total). "
        "Browser chat cannot upload files because chat has no local byte-approval flow; "
        "use this terminal command instead."
    ),
)
_FEEDBACK_TITLE_OPTION = typer.Option(..., "--title", help="Feedback issue title.")
_FEEDBACK_BODY_OPTION = typer.Option(
    ...,
    "--body",
    help=(
        "Feedback issue body (markdown). Direct text uses ai_used=false without a preview token; "
        "an unmodified preview body preserves its signed AI provenance."
    ),
)
_FEEDBACK_LABEL_OPTION = typer.Option(
    None,
    "--label",
    help="Feedback issue label, e.g. bug or enhancement (repeatable).",
)
_DOWNLOAD_ATTACHMENT_ID_ARGUMENT = typer.Argument(help="Attachment ID (UUID).")
_DOWNLOAD_ATTACHMENT_OUTPUT_OPTION = typer.Option(
    ...,
    "--output",
    "-o",
    help="Destination file path, or - for raw binary stdout.",
)
_DELETE_ATTACHMENT_ID_ARGUMENT = typer.Argument(help="Attachment ID (UUID) to delete.")
_DELETE_ATTACHMENT_FORCE_OPTION = typer.Option(
    False,
    "--force",
    "-f",
    help="Skip confirmation prompt.",
)


def _print_attachment_summary(data: dict[str, Any]) -> None:
    """Print per-file delivery states and safe guidance without inviting duplicate creates."""
    summary = data.get("attachments")
    if not isinstance(summary, dict):
        return
    raw_types = summary.get("types", [])
    types_display = (
        ", ".join(sanitize_terminal_text(t) for t in raw_types)
        if isinstance(raw_types, list) and raw_types
        else "none"
    )
    typer.echo(
        f"Attachments: {summary.get('count', 0)} "
        f"(types: {types_display}; native: {summary.get('native_attached', 0)}; "
        f"linked: {summary.get('linked', 0)}; failed: {summary.get('failed_count', 0)})"
    )
    has_fallback_only = False
    has_native_unknown = False
    files = summary.get("files", [])
    if isinstance(files, list):
        for item in files:
            if not isinstance(item, dict):
                continue
            filename = sanitize_terminal_text(item.get("filename", ""))
            att_id = sanitize_terminal_text(item.get("id", ""))
            delivery = sanitize_terminal_text(item.get("delivery", ""))
            reason = sanitize_terminal_text(item.get("reason", ""))
            if delivery == "hosted":
                detail = "hosted link in issue body"
            elif delivery == "native_and_hosted":
                detail = "native_and_hosted (Jira native attachment + hosted link)"
            elif delivery == "fallback_only":
                has_fallback_only = True
                reason_suffix = f" ({reason})" if reason else ""
                detail = (
                    f"fallback_only{reason_suffix} — hosted link included in issue body"
                )
            elif delivery == "native_outcome_unknown":
                has_native_unknown = True
                reason_suffix = f" ({reason})" if reason else ""
                detail = (
                    f"native_outcome_unknown{reason_suffix} — "
                    "Jira native outcome unknown; hosted link included in issue body"
                )
            else:
                detail = f"{delivery} ({reason})" if reason else delivery
            typer.echo(f"  - {filename} [{att_id}]: {detail}")
    if has_fallback_only:
        typer.echo(
            "Warning: One or more Jira native uploads were unavailable; "
            "the issue was created with hosted fallback links. Do not re-run create."
        )
    if has_native_unknown:
        typer.echo(
            "Warning: Jira native attachment outcome is unknown (timed out or ambiguous); "
            "the issue is already created with hosted fallback links. "
            "Never retry create, or you will file a duplicate issue."
        )


def _print_proposal_manifest(data: dict[str, Any]) -> None:
    """Print ordered attachment manifest items returned by propose-chat-issue."""
    raw_manifest = (
        data.get("attachment_manifest")
        or data.get("attachments")
        or data.get("manifest")
    )
    if not isinstance(raw_manifest, list) or not raw_manifest:
        return
    typer.echo(f"Attachments ({len(raw_manifest)}):")
    for item in raw_manifest:
        if not isinstance(item, dict):
            continue
        name = sanitize_terminal_text(
            item.get("filename") or item.get("display_name") or item.get("name") or ""
        )
        media_type = sanitize_terminal_text(
            item.get("media_type") or item.get("type") or ""
        )
        size_bytes = item.get("size_bytes", item.get("size", 0))
        typer.echo(f"  - {name} ({media_type}, {size_bytes} bytes)")


def _handle_issue_create_error(err: RootCozError) -> None:
    """Emit duplicate-filing warnings on known-created or ambiguous errors, then exit 1."""
    detail_lower = (err.detail or "").lower()
    if (
        err.status_code != 0
        and ("https://" in detail_lower or "http://" in detail_lower)
        and ("already" in detail_lower or "created" in detail_lower)
    ):
        typer.echo(
            "Warning: Issue was already created on the tracker — do not retry create.",
            err=True,
        )
    elif (
        (err.status_code in {502, 504} and "unreachable" not in detail_lower)
        or "timed out" in detail_lower
        or "may have been filed" in detail_lower
        or "may already have been filed" in detail_lower
    ):
        typer.echo(
            "Warning: Tracker write outcome is uncertain — check the tracker before retrying "
            "so you do not create a duplicate issue.",
            err=True,
        )
    _handle_error(err)


@app.command("feedback-create")
def feedback_create(
    title: str = _FEEDBACK_TITLE_OPTION,
    body: str = _FEEDBACK_BODY_OPTION,
    label: list[str] | None = _FEEDBACK_LABEL_OPTION,
    attach: list[str] | None = _ATTACH_OPTION,
    json_output: bool = _JSON_OPTION,
) -> None:
    """Create a feedback GitHub issue from direct or previewed text.

    Uses the GitHub token saved in your account profile (never a CLI token flag).
    Direct text carries no preview token, so the server attributes it with
    ai_used=false; an unmodified preview body retains its signed AI provenance.
    """
    _set_json(json_output)
    try:
        data = _get_client().feedback_create(
            title,
            body,
            labels=label,
            **({"attachments": attach} if attach else {}),
        )
    except RootCozError as err:
        _handle_issue_create_error(err)
    logging.getLogger(__name__).info("Submitted feedback issue via CLI")
    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        issue_num = data.get("issue_number") or data.get("number")
        if issue_num:
            typer.echo(f"Created: #{issue_num}")
        typer.echo(f"URL: {data.get('issue_url', data.get('url', ''))}")
        _print_attachment_summary(data)


@app.command("download-attachment")
def download_attachment(
    attachment_id: str = _DOWNLOAD_ATTACHMENT_ID_ARGUMENT,
    output: str = _DOWNLOAD_ATTACHMENT_OUTPUT_OPTION,
    json_output: bool = _JSON_OPTION,
) -> None:
    """Download an authorised issue attachment to a file or raw binary stdout (-)."""
    _set_json(json_output)
    try:
        written = _get_client().download_issue_attachment(attachment_id, output)
    except RootCozError as err:
        _handle_error(err)
    if output == "-":
        return
    if _state.get("json", False):
        print_output(
            {
                "attachment_id": attachment_id,
                "output": output,
                "bytes_written": written,
            },
            columns=[],
            as_json=True,
        )
    else:
        typer.echo(f"Downloaded {written} bytes to {sanitize_terminal_text(output)}")


@app.command("delete-attachment")
def delete_attachment(
    attachment_id: str = _DELETE_ATTACHMENT_ID_ARGUMENT,
    force: bool = _DELETE_ATTACHMENT_FORCE_OPTION,
    json_output: bool = _JSON_OPTION,
) -> None:
    """Delete an issue attachment you uploaded (or any attachment as admin) to free quota."""
    safe_id = sanitize_terminal_text(attachment_id)
    if not force and not typer.confirm(f"Delete issue attachment '{safe_id}'?"):
        raise typer.Abort()
    data = _run_client_command(
        json_output,
        lambda c: c.delete_issue_attachment(attachment_id),
        emit_output=False,
    )
    if not _state.get("json", False):
        freed = data.get("freed_bytes")
        suffix = f" ({freed} bytes freed)" if isinstance(freed, int) else ""
        deleted_id = sanitize_terminal_text(
            str(data.get("attachment_id", attachment_id))
        )
        typer.echo(f"Deleted attachment {deleted_id}{suffix}")


@app.command("create-issue")
def create_issue(
    job_id: str = typer.Argument(help="Job ID."),
    test_name: str = typer.Option(..., "--test", "-t", help="Test name."),
    issue_type: str = typer.Option(..., "--type", help="github or jira."),
    title: str = typer.Option(..., "--title", help="Issue title."),
    body: str = typer.Option(..., "--body", help="Issue body."),
    child_job_name: str = typer.Option("", "--child-job"),
    child_build_number: int = typer.Option(0, "--child-build"),
    github_repo_url: str = typer.Option(
        "",
        "--github-repo-url",
        help="GitHub repository URL (overrides server config).",
    ),
    jira_project_key: str = typer.Option(
        "",
        "--jira-project-key",
        help="Jira project key for bug creation (overrides server config).",
    ),
    jira_security_level: str = typer.Option(
        "",
        "--jira-security-level",
        help="Jira security level name for restricted issues.",
    ),
    jira_issue_type: str = typer.Option(
        "Bug",
        "--jira-issue-type",
        help="Jira issue type name (e.g. Bug, Story, Task). Default: Bug.",
    ),
    attach: list[str] | None = _ATTACH_OPTION,
    json_output: bool = _JSON_OPTION,
) -> None:
    """Create a GitHub issue or Jira bug from a failure analysis.

    The tracker credential is the account token saved in Profile Settings; this
    command sends none. Browser chat cannot attach local files; pass repeatable
    --attach PATH here to include evidence.
    """
    _validate_child_scope(child_job_name, child_build_number)
    _set_json(json_output)
    normalized_type = _validate_issue_type(issue_type)
    (
        _jira_project_key,
        _github_repo_url,
        _jira_security_level,
    ) = _resolve_tracker_tokens(
        jira_project_key,
        github_repo_url,
        jira_security_level,
    )
    try:
        client = _get_client()
        if normalized_type == "github":
            data = client.create_github_issue(
                job_id=job_id,
                test_name=test_name,
                title=title,
                body=body,
                child_job_name=child_job_name,
                child_build_number=child_build_number,
                github_repo_url=_github_repo_url,
                **({"attachments": attach} if attach else {}),
            )
        else:
            data = client.create_jira_bug(
                job_id=job_id,
                test_name=test_name,
                title=title,
                body=body,
                child_job_name=child_job_name,
                child_build_number=child_build_number,
                jira_project_key=_jira_project_key,
                jira_security_level=_jira_security_level,
                jira_issue_type=jira_issue_type,
                **({"attachments": attach} if attach else {}),
            )
    except RootCozError as err:
        _handle_issue_create_error(err)

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        key_or_number = data.get("key") or f"#{data.get('number', '')}"
        typer.echo(f"Created: {key_or_number}")
        typer.echo(f"URL: {data.get('url', '')}")
        if data.get("comment_id"):
            typer.echo(f"Comment added (id: {data['comment_id']})")
        _print_attachment_summary(data)


@app.command("propose-chat-issue")
def propose_chat_issue(
    target: str = typer.Option(..., "--target", help="github or jira."),
    title: str = typer.Option(..., "--title", help="Issue title."),
    body: str = typer.Option(..., "--body", help="Issue body."),
    repo: str = typer.Option(
        "",
        "--repo",
        help="GitHub repository to file in, as owner/name (empty: the default).",
    ),
    job_id: str = typer.Option(
        "",
        "--job-id",
        help="Job whose repos bound a non-admin GitHub issue.",
    ),
    jira_project_key: str = typer.Option(
        "",
        "--jira-project-key",
        help="Jira project key for bug creation (overrides server config).",
    ),
    jira_security_level: str = typer.Option(
        "",
        "--jira-security-level",
        help="Jira security level name for restricted issues.",
    ),
    jira_issue_type: str = typer.Option(
        "Bug",
        "--jira-issue-type",
        help="Jira issue type name (e.g. Bug, Story, Task). Default: Bug.",
    ),
    attach: list[str] | None = _ATTACH_OPTION,
    json_output: bool = _JSON_OPTION,
) -> None:
    """Draft an issue from chat text and print the confirmation id and code.

    Files nothing. Browser chat and AI chat tools refuse attachments because
    chat has no local byte-approval flow; direct terminal proposals bind an
    ordered attachment manifest that `create-chat-issue` verifies against the
    reread files before filing.
    """
    _set_json(json_output)
    normalized_target = _validate_issue_type(target, option="--target")
    try:
        client = _get_client()
        data = client.propose_chat_issue(
            target=normalized_target,
            title=title,
            body=body,
            repo=repo,
            job_id=job_id,
            jira_project_key=jira_project_key,
            jira_security_level=jira_security_level,
            jira_issue_type=jira_issue_type,
            **({"attachments": attach} if attach else {}),
        )
    except RootCozError as err:
        _handle_error(err)

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        typer.echo(f"Confirmation id: {data.get('confirmation_id', '')}")
        typer.echo(f"Confirmation code: {data.get('confirmation_code', '')}")
        typer.echo(f"Title: {data.get('title', '')}")
        typer.echo("Body:")
        typer.echo(data.get("body", ""))
        _print_proposal_manifest(data)
        # Every option the create command needs to redeem this draft, so the
        # command printed here can be copied and run as-is.
        suggested = [
            "rootcoz",
            "create-chat-issue",
            "--target",
            normalized_target,
            "--confirmation-id",
            str(data.get("confirmation_id", "")),
            "--confirmation-code",
            str(data.get("confirmation_code", "")),
            "--title",
            shlex.quote(str(data.get("title", ""))),
            "--body",
            shlex.quote(str(data.get("body", ""))),
        ]
        if repo:
            suggested.extend(["--repo", shlex.quote(repo)])
        if job_id:
            suggested.extend(["--job-id", shlex.quote(job_id)])
        if jira_project_key:
            suggested.extend(["--jira-project-key", shlex.quote(jira_project_key)])
        if jira_security_level:
            suggested.extend(
                ["--jira-security-level", shlex.quote(jira_security_level)]
            )
        if jira_issue_type != "Bug":
            suggested.extend(["--jira-issue-type", shlex.quote(jira_issue_type)])
        for path in attach or []:
            suggested.extend(["--attach", shlex.quote(path)])
        typer.echo("\nReview it, then file it with: " + " ".join(suggested))


@app.command("create-chat-issue")
def create_chat_issue(
    target: str = typer.Option(..., "--target", help="github or jira, as proposed."),
    confirmation_id: str = typer.Option(
        ...,
        "--confirmation-id",
        help="Id from `rootcoz propose-chat-issue` for this exact title and body.",
    ),
    confirmation_code: str = typer.Option(
        ...,
        "--confirmation-code",
        help="Code `propose-chat-issue` printed and the user read in the preview.",
    ),
    title: str = typer.Option(..., "--title", help="Issue title, as proposed."),
    body: str = typer.Option(..., "--body", help="Issue body, as proposed."),
    repo: str = typer.Option(
        "",
        "--repo",
        help="GitHub repository to file in, as proposed (empty: the default).",
    ),
    job_id: str = typer.Option(
        "",
        "--job-id",
        help="Job whose repos bound a non-admin GitHub issue, as proposed.",
    ),
    jira_project_key: str = typer.Option(
        "",
        "--jira-project-key",
        help="Jira project key for bug creation (overrides server config).",
    ),
    jira_security_level: str = typer.Option(
        "",
        "--jira-security-level",
        help="Jira security level name for restricted issues.",
    ),
    jira_issue_type: str = typer.Option(
        "Bug",
        "--jira-issue-type",
        help="Jira issue type name (e.g. Bug, Story, Task). Default: Bug.",
    ),
    attach: list[str] | None = _ATTACH_OPTION,
    json_output: bool = _JSON_OPTION,
) -> None:
    """File an issue drafted with `propose-chat-issue`.

    Tracker credentials are the ones saved in your account: this command
    deliberately has no token options, so it can never file an issue under a
    server token. Browser chat cannot attach files; here `--attach` rereads the
    approved local files, and any byte or order change requires a new proposal.
    """
    _set_json(json_output)
    normalized_target = _validate_issue_type(target, option="--target")
    try:
        client = _get_client()
        data = client.create_chat_issue(
            target=normalized_target,
            title=title,
            body=body,
            confirmation_id=confirmation_id,
            confirmation_code=confirmation_code,
            repo=repo,
            job_id=job_id,
            jira_project_key=jira_project_key,
            jira_security_level=jira_security_level,
            jira_issue_type=jira_issue_type,
            **({"attachments": attach} if attach else {}),
        )
    except RootCozError as err:
        _handle_issue_create_error(err)

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        key_or_number = data.get("key") or f"#{data.get('number', '')}"
        typer.echo(f"Created: {key_or_number}")
        typer.echo(f"URL: {data.get('url', '')}")
        _print_attachment_summary(data)


@app.command("validate-token")
def validate_token_cmd(
    token_type: str = typer.Argument(help="Token type: 'github' or 'jira'"),
    token: str = typer.Option(
        ..., help="Token value to validate", prompt=True, hide_input=True
    ),
    email: str = typer.Option("", help="Email for Jira Cloud auth"),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Validate a GitHub or Jira token."""
    token_type = _validate_issue_type(token_type)
    data = _run_client_command(
        json_output,
        lambda c: c.validate_token(token_type=token_type, token=token, email=email),
        emit_output=False,
    )
    if data.get("valid"):
        if not _state.get("json", False):
            typer.echo(f"\u2713 Valid \u2014 {data.get('message', '')}")
        return

    if not _state.get("json", False):
        typer.echo(f"\u2717 Invalid \u2014 {data.get('message', '')}")
    raise typer.Exit(code=1)


@app.command("push-reportportal")
@app.command("push-rp", hidden=True)
def push_rp_cmd(
    job_id: str = typer.Argument(help="Job ID to push classifications for."),
    child_job_name: str | None = typer.Option(
        None, "--child-job-name", help="Child job name (for pipeline child push)."
    ),
    child_build_number: int | None = typer.Option(
        None,
        "--child-build-number",
        help="Child build number (for pipeline child push).",
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Push rootcoz classifications into Report Portal test items."""
    data = _run_client_command(
        json_output,
        lambda c: c.push_reportportal(
            job_id,
            child_job_name=child_job_name,
            child_build_number=child_build_number,
        ),
        emit_output=False,
    )
    if not _state.get("json", False):
        pushed = data.get("pushed", 0)
        errors = data.get("errors", [])
        unmatched = data.get("unmatched", [])
        defaulted = data.get("defaulted", [])
        launch_id = data.get("launch_id")
        typer.echo(f"Pushed {pushed} classification(s) to Report Portal")
        if launch_id is not None:
            typer.echo(f"Launch ID: {launch_id}")
        if defaulted:
            typer.echo(f"Pushed as TO INVESTIGATE: {', '.join(defaulted)}")
        if unmatched:
            typer.echo(f"Unmatched: {', '.join(unmatched)}")
        if errors:
            typer.echo(f"Errors: {len(errors)}")
            for err in errors:
                typer.echo(f"  - {err}")


@app.command("push")
def push_cmd(
    job_id: str = typer.Argument(help="Job ID to push results for."),
    plugin: str = typer.Option(
        ...,
        "--plugin",
        "-p",
        help="Exporter plugin name: 'reportportal', 'datadog' or 'greenwave'.",
    ),
    child_job_name: str | None = typer.Option(
        None, "--child-job-name", help="Child job name (for pipeline child push)."
    ),
    child_build_number: int | None = typer.Option(
        None,
        "--child-build-number",
        help="Child build number (for pipeline child push).",
    ),
    waiver_comment: str | None = typer.Option(
        None,
        "--waiver-comment",
        help=(
            "Optional additional WaiverDB comment. When non-empty, appended on "
            "a new line after the admin-generated waiver comment rendered from "
            "server GREENWAVE_DEFAULT_WAIVER_COMMENT. When omitted, uses "
            "greenwave_waiver_comment from config.toml if configured; pass "
            'blank ("") to suppress config.toml and send only the '
            "admin-generated waiver comment."
        ),
    ),
    testcase: Annotated[
        list[str] | None,
        typer.Option(
            "--testcase",
            help=(
                "Optional subset of gating testcase name(s) from the job's "
                "waiver metadata to waive in WaiverDB (repeatable). Omit to "
                "waive all testcases configured on the job."
            ),
        ),
    ] = None,
    json_output: bool = _JSON_OPTION,
) -> None:
    """Push analysis results to an exporter plugin."""
    cfg = _state.get("server_config")
    if waiver_comment is not None:
        effective_waiver_comment: str | None = waiver_comment.strip()
    elif plugin == "greenwave":
        effective_waiver_comment = (
            (cfg.greenwave_waiver_comment or "").strip() if cfg else ""
        ) or None
    else:
        effective_waiver_comment = None
    data = _run_client_command(
        json_output,
        lambda c: c.push_to_exporter(
            job_id,
            plugin,
            child_job_name=child_job_name,
            child_build_number=child_build_number,
            waiver_comment=effective_waiver_comment,
            testcase=list(testcase) if testcase else None,
        ),
        emit_output=False,
    )
    if not _state.get("json", False):
        # Generic output for any exporter
        message = data.get("message", "")
        if message:
            typer.echo(message)
        # Same fallback the dedicated push-reportportal command reports: an item
        # sent under TO INVESTIGATE was pushed, but its classification was lost.
        defaulted = data.get("defaulted", [])
        if defaulted:
            typer.echo(f"Pushed as TO INVESTIGATE: {', '.join(defaulted)}")
        errors = data.get("errors", [])
        if errors:
            typer.echo(f"Errors: {len(errors)}")
            for err in errors:
                typer.echo(f"  - {err}")


@app.command("release")
def release_cmd(
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show the latest release and whether the server is up to date."""
    data = _run_client_command(
        json_output,
        lambda c: c.get_latest_release(),
        emit_output=False,
    )
    if _state.get("json", False):
        return
    if not data.get("version"):
        typer.echo("Latest release: unavailable (GitHub unreachable)")
        return
    typer.echo(f"Latest release: {data['version']}")
    typer.echo(f"Server version: {data.get('server_version') or 'unknown'}")
    update = data.get("update_available")
    if update is True:
        typer.echo("Update available: yes")
    elif update is None:
        typer.echo("Update available: unknown (server version not determined)")
    else:
        typer.echo("Update available: no")
    if data.get("html_url"):
        typer.echo(f"Release notes: {data['html_url']}")


@app.command("exporters")
def exporters_cmd(
    json_output: bool = _JSON_OPTION,
) -> None:
    """List available exporter plugins and their status."""
    data = _run_client_command(
        json_output,
        lambda c: c.list_exporters(),
        emit_output=False,
    )
    if not _state.get("json", False):
        if not data:
            typer.echo("No exporters available.")
            return
        for exporter in data:
            status = "enabled" if exporter.get("enabled") else "disabled"
            typer.echo(
                f"  {exporter['name']}: {exporter.get('display_name', '')} [{status}]"
            )


@app.command("override-classification")
def override_classification_cmd(
    job_id: str = typer.Argument(help="Job ID."),
    test_name: str = typer.Option(..., "--test", "-t", help="Test name."),
    classification: str = typer.Option(
        ...,
        "--classification",
        "-c",
        help="CODE ISSUE, PRODUCT BUG, or INFRASTRUCTURE.",
    ),
    child_job_name: str = typer.Option("", "--child-job"),
    child_build_number: int = typer.Option(0, "--child-build"),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Override the classification of a failure."""
    _validate_child_scope(child_job_name, child_build_number)
    _set_json(json_output)
    try:
        client = _get_client()
        data = client.override_classification(
            job_id=job_id,
            test_name=test_name,
            classification=classification,
            child_job_name=child_job_name,
            child_build_number=child_build_number,
        )
    except RootCozError as err:
        _handle_error(err)

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        typer.echo(f"Classification overridden to: {data.get('classification', '')}")


@app.command("override-pattern")
def override_pattern_cmd(
    job_id: str = typer.Argument(help="Job ID."),
    test_name: str = typer.Option(..., "--test", "-t", help="Test name."),
    pattern: str = typer.Option(
        ...,
        "--pattern",
        "-p",
        help="NEW, REGRESSION, FLAKY, INTERMITTENT, KNOWN_BUG, or PERSISTENT.",
    ),
    child_job_name: str = typer.Option("", "--child-job"),
    child_build_number: int = typer.Option(0, "--child-build"),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Override the pattern of a failure."""
    _validate_child_scope(child_job_name, child_build_number)
    _set_json(json_output)
    try:
        client = _get_client()
        data = client.override_pattern(
            job_id=job_id,
            test_name=test_name,
            pattern=pattern.upper(),
            child_job_name=child_job_name,
            child_build_number=child_build_number,
        )
    except RootCozError as err:
        _handle_error(err)

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        typer.echo(f"Pattern overridden to: {data.get('pattern', '')}")


@app.command("analyze-comment-intent")
def analyze_comment_intent_cmd(
    comment: str = typer.Argument(help="Comment text to analyze."),
    job_id: str = typer.Option(
        "", "--job-id", help="Job ID to resolve AI config from the analyzed job."
    ),
    ai_provider: str = typer.Option(
        "", "--ai-provider", help="AI provider for content generation."
    ),
    ai_model: str = typer.Option(
        "", "--ai-model", help="AI model for content generation."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Analyze whether a comment suggests a failure has been reviewed/resolved."""
    _set_json(json_output)
    try:
        client = _get_client()
        data = client.analyze_comment_intent(
            comment=comment, job_id=job_id, ai_provider=ai_provider, ai_model=ai_model
        )
    except RootCozError as err:
        _handle_error(err)

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        reviewed = data.get("suggests_reviewed", False)
        reason = data.get("reason", "")
        typer.echo(f"Suggests reviewed: {reviewed}")
        if reason:
            typer.echo(f"Reason: {reason}")


# -- Auth ---------------------------------------------------------------------


@ai_keys_app.command("list")
def ai_keys_list(json_output: bool = _JSON_OPTION) -> None:
    """List AI providers and whether your key is configured."""
    data = _run_client_command(
        json_output,
        lambda c: {
            "providers": [
                {
                    "provider": p["provider"],
                    "configured": p["configured"],
                    # Older servers predate the field; every provider they
                    # list was key-capable, so default to True.
                    "supports_user_keys": p.get("supports_user_keys", True),
                }
                for p in c.list_ai_credentials()["providers"]
            ]
        },
        emit_output=False,
    )
    logging.getLogger(__name__).info("Listed AI credential providers")
    if not _state.get("json", False):
        print_output(
            data["providers"],
            columns=["provider", "configured", "supports_user_keys"],
        )


@ai_keys_app.command("set")
def ai_keys_set(
    provider: str = typer.Argument(help="Exact AI provider ID."),
    model: str = typer.Option(
        ..., "--model", help="Model ID to verify the key against."
    ),
    stdin: bool = typer.Option(False, "--stdin", help="Read key from standard input."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Set your AI key securely via hidden prompt or standard input."""
    if stdin:
        api_key = sys.stdin.readline().rstrip("\r\n")
    else:
        api_key = typer.prompt("AI API key", hide_input=True)
    if not api_key:
        typer.echo("Error: AI API key cannot be empty.", err=True)
        raise typer.Exit(1)
    _set_json(json_output)
    try:
        response = _get_client().set_ai_credential(provider, api_key, model)
    except RootCozError as err:
        _handle_error(
            RootCozError(err.status_code, err.detail.replace(api_key, "[REDACTED]"))
        )
    outcome = response.get("outcome", "inconclusive")
    logging.getLogger(__name__).info(
        "AI credential verification for provider %s: %s", provider, outcome
    )
    message = {
        "rejected": "Check the key and selected model; existing credential unchanged.",
        "inconclusive": "Try again when the provider is available; existing credential unchanged.",
    }.get(outcome)
    print_output(
        {"status": outcome, **({"message": message} if message else {})},
        columns=["status", "message"] if message else ["status"],
        as_json=_state.get("json", False),
    )
    if outcome != "accepted":
        raise typer.Exit(1)


@ai_keys_app.command("delete")
def ai_keys_delete(
    provider: str = typer.Argument(help="Exact AI provider ID."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Delete your AI key for a provider."""
    _set_json(json_output)
    try:
        _get_client().delete_ai_credential(provider)
    except RootCozError as err:
        _handle_error(err)
    logging.getLogger(__name__).info("Deleted AI credential for provider %s", provider)
    print_output(
        {"status": "deleted"}, columns=["status"], as_json=_state.get("json", False)
    )


@user_tokens_app.command("show")
def user_tokens_show(
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show configured status of tracker tokens saved in your account."""
    data = _run_client_command(
        json_output,
        lambda c: c.get_user_tokens(),
        emit_output=False,
    )
    if _state.get("json", False):
        return

    jira_email = sanitize_terminal_text(data.get("jira_email") or "")
    rows = [
        {
            "token": "github_token",
            "status": "set"
            if (data.get("github_token_set") or data.get("github_token"))
            else "unset",
        },
        {
            "token": "gitlab_token",
            "status": "set"
            if (data.get("gitlab_token_set") or data.get("gitlab_token"))
            else "unset",
        },
        {
            "token": "jira_email",
            "status": jira_email or "unset",
        },
        {
            "token": "jira_token",
            "status": "set"
            if (data.get("jira_token_set") or data.get("jira_token"))
            else "unset",
        },
        {
            "token": "jira_sa_token",
            "status": "set"
            if (data.get("jira_sa_token_set") or data.get("jira_sa_token"))
            else "unset",
        },
    ]
    print_output(rows, columns=["token", "status"], as_json=False)


@user_tokens_app.command("set")
def user_tokens_set(
    github_token: Annotated[
        str | None, typer.Option("--github-token", help="Set GitHub personal token.")
    ] = None,
    clear_github_token: Annotated[
        bool, typer.Option("--clear-github-token", help="Clear saved GitHub token.")
    ] = False,
    gitlab_token: Annotated[
        str | None, typer.Option("--gitlab-token", help="Set GitLab personal token.")
    ] = None,
    clear_gitlab_token: Annotated[
        bool, typer.Option("--clear-gitlab-token", help="Clear saved GitLab token.")
    ] = False,
    jira_email: Annotated[
        str | None, typer.Option("--jira-email", help="Set Jira account email.")
    ] = None,
    clear_jira_email: Annotated[
        bool, typer.Option("--clear-jira-email", help="Clear saved Jira email.")
    ] = False,
    jira_token: Annotated[
        str | None, typer.Option("--jira-token", help="Set Jira API token.")
    ] = None,
    clear_jira_token: Annotated[
        bool, typer.Option("--clear-jira-token", help="Clear saved Jira token.")
    ] = False,
    jira_sa_token: Annotated[
        str | None,
        typer.Option("--jira-sa-token", help="Set Jira service-account token."),
    ] = None,
    clear_jira_sa_token: Annotated[
        bool,
        typer.Option(
            "--clear-jira-sa-token", help="Clear saved Jira service-account token."
        ),
    ] = False,
    json_output: bool = _JSON_OPTION,
) -> None:
    """Set or clear tracker tokens saved in your account."""
    specs = (
        ("github_token", "github-token", github_token, clear_github_token),
        ("gitlab_token", "gitlab-token", gitlab_token, clear_gitlab_token),
        ("jira_email", "jira-email", jira_email, clear_jira_email),
        ("jira_token", "jira-token", jira_token, clear_jira_token),
        ("jira_sa_token", "jira-sa-token", jira_sa_token, clear_jira_sa_token),
    )
    kwargs: dict[str, str] = {}
    for field, flag, value, clear_flag in specs:
        if value is not None and clear_flag:
            typer.echo(f"Error: Cannot combine --{flag} and --clear-{flag}.", err=True)
            raise typer.Exit(code=1)
        if clear_flag:
            kwargs[field] = ""
        elif value is not None:
            kwargs[field] = value

    if not kwargs:
        typer.echo(
            "Error: Specify at least one token option to set or clear.", err=True
        )
        raise typer.Exit(code=1)

    _run_client_command(
        json_output,
        lambda c: c.save_user_tokens(**kwargs),
        emit_output=False,
    )
    if not _state.get("json", False):
        changes = [
            f"{field} ({'cleared' if val == '' else 'set'})"
            for field, val in kwargs.items()
        ]
        typer.echo(f"Updated user tokens: {', '.join(changes)}")


@user_tokens_app.command("test")
def user_tokens_test(
    integration: str = typer.Argument(help="Integration to test (github, jira)."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Test the tracker token saved in your account (tests what is SAVED)."""
    integration = integration.lower()
    data = _run_client_command(
        json_output,
        lambda c: c.test_user_token(integration),
        emit_output=False,
    )
    logging.getLogger(__name__).info(
        "Tested saved %s credential: ok=%s", integration, data.get("ok")
    )
    if not _state.get("json", False):
        status = "OK" if data.get("ok") else "FAILED"
        typer.echo(f"{integration}: {status} - {data.get('message', '')}")
        for detail_key, value in (data.get("details") or {}).items():
            typer.echo(f"  {detail_key}: {value}")
    if not data.get("ok"):
        # The endpoint always returns HTTP 200 — a nonzero exit is the only
        # machine-readable failure signal for scripts.
        raise typer.Exit(code=1)


@auth_app.command("login")
def auth_login(
    username: str = typer.Option(..., "--username", "-u", help="Username."),
    api_key: str = typer.Option(..., "--api-key", "-k", help="API key."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Validate credentials. This does not persist a session.

    For persistent auth, set api_key in ~/.config/rootcoz/config.toml or use
    --api-key / ROOTCOZ_API_KEY on each command.
    """
    data = _run_client_command(
        json_output,
        lambda c: c.login(username, api_key),
        emit_output=False,
    )
    if not _state.get("json", False):
        role = data.get("role", "user")
        is_admin = data.get("is_admin", False)
        typer.echo(
            f"Logged in as {data.get('username', username)} (role: {role}, admin: {is_admin})"
        )


@auth_app.command("rotate-key")
def auth_rotate_key(
    json_output: bool = _JSON_OPTION,
) -> None:
    """Rotate your own API key. The new key is shown once \u2014 save it."""
    result = _run_client_command(
        json_output,
        lambda c: c.rotate_key(),
        emit_output=False,
    )
    new_key = result.get("new_api_key", "")
    _require_api_key(new_key, "Key rotation")
    if not _state.get("json", False):
        typer.echo(f"Key rotated for: {result.get('username', '')}")
        _echo_api_key_warning(new_key)


@auth_app.command("logout")
def auth_logout(
    json_output: bool = _JSON_OPTION,
) -> None:
    """Logout (clear admin session)."""
    _run_client_command(json_output, lambda c: c.logout())


@auth_app.command("whoami")
def auth_whoami(
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show current authenticated user info."""
    _run_client_command(
        json_output,
        lambda c: c.auth_me(),
        columns=["username", "role", "is_admin", "can_view_reports"],
    )


@auth_app.command("sso")
def auth_sso(
    provider: str = typer.Option(
        "", "--provider", help="Pin the flow to one provider (google, github, ...)."
    ),
    client_name: str = typer.Option(
        "", "--client-name", help="Label shown on the approval page."
    ),
    list_providers: bool = typer.Option(
        False, "--list-providers", help="Show the providers this server offers."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Sign in with SSO from the terminal (device flow).

    Prints a code and a URL: open the URL in any browser, sign in, and approve
    the code. The token that comes back is a session token — bounded, and
    revocable on its own — and it is shown once: put it in the server's
    ``api_key`` in config.toml or export ROOTCOZ_API_KEY. Nothing on disk is
    rewritten, and your existing API key is not rotated.
    """
    _set_json(json_output)
    as_json = _state.get("json", False)
    client = _get_client()
    try:
        offered = client.sso_providers().get("providers", [])
    except RootCozError as err:
        _handle_error(err)
        return
    if list_providers:
        print_output({"providers": offered}, columns=["providers"], as_json=as_json)
        return
    if provider and provider not in {p.get("name") for p in offered}:
        # Fail here rather than after printing a code nobody could approve.
        names = ", ".join(sorted(p.get("name", "") for p in offered)) or "none"
        typer.echo(
            f"Unknown provider '{provider}'. This server offers: {names}", err=True
        )
        raise typer.Exit(1)
    try:
        start = client.sso_device_start(
            provider=provider, client_name=client_name or socket.gethostname()
        )
    except RootCozError as err:
        _handle_error(err)
        return
    device_code = start.get("device_code", "")
    user_code = start.get("user_code", "")
    interval = int(start.get("interval") or 5)
    verification_uri = start.get("verification_uri", "")
    if verification_uri.startswith("/"):
        # Without PUBLIC_BASE_URL the server answers with the bare path: it will
        # not build an absolute URL from request headers a caller controls, so
        # joining it here — where the address the user actually reached is
        # known — is the only honest way to point them at the page.
        verification_uri = f"{client.server_url.rstrip('/')}{verification_uri}"
    # Always on stderr: stdout stays machine-readable under --json, and the code
    # is the one thing a human cannot proceed without.
    typer.echo(f"Open {verification_uri} and enter the code: {user_code}", err=True)
    if not as_json:
        typer.echo("Waiting for approval...", err=True)

    deadline = time.monotonic() + int(start.get("expires_in") or 600)
    token = ""
    username = ""
    while True:
        # Reserve a second of the remaining lifetime for the poll itself: a wait
        # allowed to reach the deadline would doze through the whole budget and
        # then find the code already gone, so an approved code looked expired.
        wait = min(interval, deadline - time.monotonic() - 1)
        if wait <= 0:
            break
        time.sleep(wait)
        try:
            polled = client.sso_device_poll(device_code)
        except RootCozError as err:
            _handle_error(err)
            return
        status = str(polled.get("status", ""))
        if status == "approved":
            token = str(polled.get("token", ""))
            username = str(polled.get("username", ""))
            break
        if status == "slow_down":
            # The server refuses polls inside its window; back off further rather
            # than hammer it, as RFC 8628 asks.
            interval += 5
            continue
        if status in ("expired", "denied"):
            typer.echo(
                "The code expired before it was approved."
                if status == "expired"
                else "That account cannot be used to sign in.",
                err=True,
            )
            raise typer.Exit(1)

    if not token:
        typer.echo("Timed out waiting for approval.", err=True)
        raise typer.Exit(1)

    if as_json:
        print_output(
            {"username": username, "token": token},
            columns=["username", "token"],
            as_json=True,
        )
        return
    typer.echo(f"Signed in as {username}")
    typer.echo("Session token (shown once):")
    typer.echo(token)
    typer.echo(
        "Store it as api_key in your rootcoz config.toml, or export it as "
        "ROOTCOZ_API_KEY. It expires; run this again when it does."
    )


def _print_identities(payload: dict[str, Any], *, as_json: bool) -> None:
    """Print one row per linked provider, or the raw payload as JSON.

    The API answers ``{"identities": [...], "unlinkable": bool}``; handing that
    list to a table printer as one cell renders a stringified array, which is what
    the command used to do.

    Args:
        payload: The identities response from the API.
        as_json: True to print the payload unchanged.
    """
    identities = payload.get("identities") or []
    if as_json:
        print_output(payload, columns=["identities", "unlinkable"], as_json=True)
        return
    if not identities:
        typer.echo("No provider is connected to this account.")
        return
    # provider-reported values (the address above all) reach a table formatter
    # that does not escape terminal controls, so an IdP-supplied string could
    # rewrite the operator's terminal. Same escaper as every other untrusted cell.
    printable = [
        {
            key: sanitize_terminal_text(value) if isinstance(value, str) else value
            for key, value in identity.items()
        }
        for identity in identities
    ]
    print_output(
        printable,
        columns=["provider", "email", "created_at"],
        as_json=False,
    )
    if not payload.get("unlinkable", True):
        typer.echo("This is the only sign-in method, so it cannot be removed.")


@auth_app.command("sso-identities")
def auth_sso_identities(
    json_output: bool = _JSON_OPTION,
) -> None:
    """List the SSO providers linked to your account."""
    _set_json(json_output)
    as_json = _state.get("json", False)
    try:
        payload = _get_client().user_identities()
    except RootCozError as err:
        _handle_error(err)
        return
    _print_identities(payload, as_json=as_json)


@auth_app.command("sso-unlink")
def auth_sso_unlink(
    provider: str = typer.Argument(help="Provider to unlink, e.g. google."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Unlink one SSO provider from your account.

    If this is your only SSO provider and your account has no local API key
    (keyless account), the server refuses with 409 — removing the only
    sign-in method would lock you out.  When the account holds a local API
    key, unlinking succeeds and local username + API-key login remains as
    the only sign-in method.
    """
    _set_json(json_output)
    if not yes:
        if _state.get("json", False):
            # No prompt in a machine-readable run: consent has to be explicit,
            # so the caller must have asked for it.
            typer.echo("Refusing to unlink under --json without --yes.", err=True)
            raise typer.Exit(1)
        if not typer.confirm(
            f"Unlink {provider} from this account? If this is your only"
            " SSO provider, make sure you have your RootCoz API key saved."
        ):
            typer.echo("Not unlinked.", err=True)
            raise typer.Exit(1)
    _run_client_command(
        json_output,
        lambda c: c.delete_user_identity(provider),
        columns=["ok", "provider"],
    )


@auth_app.command("sso-approve")
def auth_sso_approve(
    user_code: str = typer.Argument(help="The code shown by the waiting client."),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Approve without asking for confirmation."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Approve a device code from the terminal you are signed in on.

    The browser page is the normal way; this is the same action for someone
    already authenticated here.

    What is asking is shown *before* approval and has to be confirmed, exactly
    as on the page: the client name is the only defence against approving a code
    somebody else sent you, so approving unseen would defeat it. ``--yes`` skips
    the prompt for scripts that have already shown it.
    """
    _set_json(json_output)
    as_json = _state.get("json", False)
    client = _get_client()
    try:
        info = client.sso_device_approve_info(user_code)
        if not as_json:
            client_name = info.get("client_name") or "an unnamed client"
            typer.echo(f"Code {info.get('user_code', user_code)} for {client_name}")
            typer.echo(
                f"Provider: {info.get('provider') or 'any configured provider'}"
                f" · expires {info.get('expires_at', '')}"
            )
        if not yes:
            if as_json:
                # No prompt in a machine-readable run: consent has to be explicit,
                # so the caller must have shown the client name itself.
                typer.echo("Refusing to approve under --json without --yes.", err=True)
                raise typer.Exit(1)
            if not typer.confirm("Approve this sign-in?"):
                typer.echo("Not approved.", err=True)
                raise typer.Exit(1)
        result = client.sso_device_approve(user_code)
    except RootCozError as err:
        _handle_error(err)
        return
    print_output(result, columns=["ok", "user_code", "provider"], as_json=as_json)


# -- Admin --------------------------------------------------------------------


def _lockout_threshold(client: RootCozClient) -> int | None:
    """The configured lockout limit, for the ``locked (3/5)`` state cell.

    Read on demand (only when a row is locked) and ``None`` when unreadable: the
    state still says ``locked``, just without the denominator.
    """
    try:
        settings = client.admin_list_settings()
    except RootCozError:
        return None
    value = next(
        (
            str(entry.get("value") or "")
            for entry in settings
            if entry.get("key") == "login_lockout_threshold"
        ),
        "",
    )
    try:
        return int(value)
    except TypeError, ValueError:
        return None


def _user_state(user: dict[str, Any], threshold: int | None) -> str:
    """One cell answering "can this account log in": active/disabled/locked."""
    if user.get("disabled"):
        return "disabled"
    if user.get("locked"):
        attempts = user.get("failed_login_count", 0)
        return (
            f"locked ({attempts}/{threshold})" if threshold else f"locked ({attempts})"
        )
    return "active"


@admin_users_app.command("list")
def admin_users_list(
    limit: int | None = typer.Option(
        None, "--limit", min=1, max=500, help="Page size (omit for every user)."
    ),
    offset: int = typer.Option(0, "--offset", min=0, help="Pagination offset."),
    query: str = typer.Option(
        "", "--query", help="Case-insensitive substring search over the username."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """List all users (admin and regular), with lock and disable state."""

    def _fetch(c: RootCozClient) -> Any:
        data = c.admin_list_users(limit=limit, offset=offset, q=query)
        users = data.get("users", [])
        threshold = (
            _lockout_threshold(c) if any(u.get("locked") for u in users) else None
        )
        for user in users:
            user["state"] = _user_state(user, threshold)
        return data

    data = _run_client_command(
        json_output,
        _fetch,
        emit_output=False,
    )
    if not _state.get("json", False):
        users = data.get("users", [])
        if users:
            print_output(
                users,
                columns=[
                    "username",
                    "role",
                    "state",
                    "can_view_reports",
                    "can_use_server_providers",
                    "created_at",
                    "last_seen",
                ],
                labels={
                    "created_at": "CREATED",
                    "last_seen": "LAST SEEN",
                    "can_view_reports": "REPORTS",
                    "can_use_server_providers": "SERVER AI",
                },
                as_json=False,
            )
            first = data.get("offset", 0) + 1
            typer.echo(
                f"\nShowing {first}–{first + len(users) - 1}"
                f" of {data.get('total', len(users))} user(s)"
            )
        else:
            typer.echo("No users found.")


@admin_users_app.command("create")
def admin_users_create(
    username: str = typer.Argument(..., help="Username for the new user."),
    role: str = typer.Option(
        ..., "--role", help="Role: viewer, reviewer, operator, or admin."
    ),
    can_view_reports: bool = typer.Option(
        False,
        "--can-view-reports/--no-can-view-reports",
        help="Grant access to /api/reports/* (orthogonal to role).",
    ),
    can_use_server_providers: bool = typer.Option(
        False,
        "--can-use-server-providers/--no-can-use-server-providers",
        help="Grant access to server AI credentials.",
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Create a new user with the specified role. The API key is shown once \u2014 save it."""
    if role not in VALID_ROLES:
        typer.echo(
            f"Error: role must be one of: {', '.join(sorted(VALID_ROLES))}",
            err=True,
        )
        raise typer.Exit(1)
    data = _run_client_command(
        json_output,
        lambda c: c.admin_create_user(
            username,
            role=role,
            can_view_reports=can_view_reports,
            can_use_server_providers=can_use_server_providers,
        ),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Created {role} user: {data.get('username', username)}")
        api_key = data.get("api_key", "")
        if api_key:
            _echo_api_key_warning(api_key)


@admin_users_app.command("delete")
def admin_users_delete(
    username: str = typer.Argument(..., help="Username of the admin to delete."),
    json_output: bool = _JSON_OPTION,
    force: bool = typer.Option(
        False, "--force", "-f", help="Skip confirmation prompt."
    ),
) -> None:
    """Delete an admin user."""
    if not force:
        confirm = typer.confirm(f"Delete admin user '{username}'?")
        if not confirm:
            raise typer.Abort()
    _run_client_command(
        json_output,
        lambda c: c.admin_delete_user(username),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Deleted admin user: {username}")


@admin_users_app.command("rotate-key")
def admin_users_rotate_key(
    username: str = typer.Argument(
        ..., help="Username of the admin to rotate key for."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Rotate an admin user's API key. The new key is shown once."""
    data = _run_client_command(
        json_output,
        lambda c: c.admin_rotate_key(username),
        emit_output=False,
    )
    new_key = data.get("new_api_key", "")
    _require_api_key(new_key, "Key rotation")
    if not _state.get("json", False):
        typer.echo(f"Rotated API key for: {data.get('username', username)}")
        _echo_api_key_warning(new_key)


@admin_users_app.command("change-role")
def admin_users_change_role(
    username: str = typer.Argument(..., help="Username to change role for."),
    role: str = typer.Argument(
        ..., help="New role: 'viewer', 'reviewer', 'operator', or 'admin'."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Change a user's role. Promoting to admin generates an API key."""
    data = _run_client_command(
        json_output,
        lambda c: c.admin_change_role(username, role),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Changed role of '{data.get('username', username)}' to '{role}'")
        api_key = data.get("api_key")
        if api_key:
            _echo_api_key_warning(api_key)


@admin_users_app.command("set-can-view-reports")
def admin_users_set_can_view_reports(
    username: str = typer.Argument(..., help="Username to update."),
    value: str = typer.Argument(..., help="true or false (also accepts 1/0, yes/no)."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Grant or revoke access to /api/reports/* for a user."""
    normalized = value.strip().lower()
    if normalized in ("true", "1", "yes", "on"):
        flag = True
    elif normalized in ("false", "0", "no", "off"):
        flag = False
    else:
        typer.echo("Error: value must be true or false", err=True)
        raise typer.Exit(1)
    data = _run_client_command(
        json_output,
        lambda c: c.admin_set_can_view_reports(username, flag),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(
            f"Set can_view_reports={data.get('can_view_reports', flag)}"
            f" for '{data.get('username', username)}'"
        )


@admin_users_app.command("set-can-use-server-providers")
def admin_users_set_can_use_server_providers(
    username: str = typer.Argument(...),
    value: bool = typer.Argument(..., help="true or false"),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Grant or revoke server AI credentials for a managed user."""
    data = _run_client_command(
        json_output,
        lambda c: c.admin_set_can_use_server_providers(username, value),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(
            f"Set can_use_server_providers={data.get('can_use_server_providers', value)} for '{username}'"
        )


@admin_users_app.command("pending")
def admin_users_pending(
    json_output: bool = _JSON_OPTION,
) -> None:
    """List users awaiting admin approval."""
    data = _run_client_command(
        json_output,
        lambda c: c.list_pending_users(),
        emit_output=False,
    )
    if not _state.get("json", False):
        users = data.get("users", [])
        if users:
            print_output(
                users,
                columns=["username", "status", "created_at"],
                labels={"created_at": "CREATED"},
                as_json=False,
            )
        else:
            typer.echo("No pending users.")


@admin_users_app.command("approve")
def admin_users_approve(
    username: str = typer.Argument(..., help="Username to approve."),
    can_use_server_providers: bool | None = typer.Option(
        None, "--can-use-server-providers/--no-can-use-server-providers"
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Approve a pending user registration."""
    data = _run_client_command(
        json_output,
        lambda c: c.approve_user(
            username, can_use_server_providers=can_use_server_providers
        ),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Approved user: {data.get('username', username)}")


@admin_users_app.command("reject")
def admin_users_reject(
    username: str = typer.Argument(..., help="Username to reject."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Reject a pending user registration."""
    data = _run_client_command(
        json_output,
        lambda c: c.reject_user(username),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Rejected user: {data.get('username', username)}")


@admin_users_app.command("unlock")
def admin_users_unlock(
    username: str = typer.Argument(..., help="Username to unlock."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Clear an account lock and its consecutive-failure counter."""
    data = _run_client_command(
        json_output,
        lambda c: c.admin_unlock_user(username),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Unlocked user: {data.get('username', username)}")


@admin_users_app.command("identities")
def admin_users_identities(
    username: str = typer.Argument(help="Account to inspect."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """List the SSO providers linked to any account."""
    _set_json(json_output)
    as_json = _state.get("json", False)
    try:
        payload = _get_client().admin_user_identities(username)
    except RootCozError as err:
        _handle_error(err)
        return
    _print_identities(payload, as_json=as_json)


@admin_users_app.command("unlink-identity")
def admin_users_unlink_identity(
    username: str = typer.Argument(help="Account to modify."),
    provider: str = typer.Argument(help="Provider to unlink."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Unlink one SSO provider from any account.

    The last one is refused here too: the owner may never have seen their API
    key, so removing it would lock them out. Use ``admin users disable`` to cut
    access instead, and rotate their key if they need to get back in.
    """
    _set_json(json_output)
    if not yes:
        if _state.get("json", False):
            typer.echo("Refusing to unlink under --json without --yes.", err=True)
            raise typer.Exit(1)
        if not typer.confirm(f"Unlink {provider} from {username}?"):
            typer.echo("Not unlinked.", err=True)
            raise typer.Exit(1)
    _run_client_command(
        json_output,
        lambda c: c.admin_delete_user_identity(username, provider),
        columns=["ok", "username", "provider"],
    )


@admin_users_app.command("disable")
def admin_users_disable(
    username: str = typer.Argument(..., help="Username to disable."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Disable an account: it can no longer log in, and keeps its data."""
    data = _run_client_command(
        json_output,
        lambda c: c.admin_set_user_disabled(username, True),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Disabled user: {data.get('username', username)}")


@admin_users_app.command("enable")
def admin_users_enable(
    username: str = typer.Argument(..., help="Username to enable."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Re-enable a disabled account."""
    data = _run_client_command(
        json_output,
        lambda c: c.admin_set_user_disabled(username, False),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Enabled user: {data.get('username', username)}")


# -- Admin Settings -----------------------------------------------------------


@admin_settings_app.command("list")
def admin_settings_list(
    category: str = typer.Option("", "--category", "-c", help="Filter by category."),
    reveal: bool = typer.Option(
        False, "--reveal", help="Show sensitive values (default: masked)."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """List all server settings with current values and sources."""

    def _fetch(c: RootCozClient) -> Any:
        data = c.admin_list_settings(reveal=reveal)
        if category:
            data = [
                d for d in data if d.get("category", "").lower() == category.lower()
            ]
        return data

    _run_client_command(
        json_output,
        _fetch,
        columns=["env_var", "value", "source", "category"],
        labels={
            "env_var": "ENV VAR",
            "value": "VALUE",
            "source": "SOURCE",
            "category": "CATEGORY",
        },
    )


@admin_settings_app.command("set")
def admin_settings_set(
    key: str = typer.Argument(help="Setting key (e.g., jenkins_url or JENKINS_URL)."),
    value: str = typer.Argument(help="New value for the setting."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Set a server setting (persisted to DB)."""
    key = key.lower()
    _run_client_command(
        json_output,
        lambda c: c.admin_set_setting(key, value),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Updated: {key}")


@admin_settings_app.command("history")
def admin_settings_history(
    key: str = typer.Option("", "--key", "-k", help="Filter by setting key."),
    limit: int = typer.Option(50, "--limit", "-l", help="Max entries to return."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show server settings change history."""
    _run_client_command(
        json_output,
        lambda c: c.admin_settings_history(key=key.lower() if key else "", limit=limit),
        columns=["changed_at", "key", "action", "changed_by"],
        labels={
            "changed_at": "TIME",
            "key": "SETTING",
            "action": "ACTION",
            "changed_by": "BY",
        },
    )


@admin_settings_app.command("reset")
def admin_settings_reset(
    key: str = typer.Argument(help="Setting key to reset to env/default."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Reset a server setting to env/default (removes DB override)."""
    key = key.lower()
    _run_client_command(
        json_output,
        lambda c: c.admin_reset_setting(key),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Reset: {key}")


@admin_settings_app.command("persist")
def admin_settings_persist(
    key: str = typer.Argument(
        help="Setting key whose current env value is saved to the DB store."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Persist an env-sourced setting's value to DB (source flips env -> db)."""
    key = key.lower()
    _run_client_command(
        json_output,
        lambda c: c.admin_persist_setting(key),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Persisted to DB: {key}")


@admin_settings_app.command("export")
def admin_settings_export(
    include_sensitive: bool = typer.Option(
        False,
        "--include-sensitive",
        help="Include decrypted sensitive settings (the file will contain secrets).",
    ),
    output: Path = _EXPORT_OUTPUT_OPTION,
    json_output: bool = _JSON_OPTION,
) -> None:
    """Export DB-stored server settings to a JSON document."""
    data = _run_client_command(
        json_output,
        lambda c: c.admin_export_settings(include_sensitive=include_sensitive),
        emit_output=False,
        quiet=bool(output),
    )
    if output:
        payload = json_mod.dumps(data, indent=2) + "\n"
        try:
            # 0600: the file can hold decrypted secrets (--include-sensitive)
            # and must not be readable by other local users. The temp file is
            # created 0600 by mkstemp and os.replace carries that mode onto
            # the destination, so a pre-existing group-readable file is
            # tightened too.
            # A symlink output is refused up front — following it would write
            # through the link (#361 Qodo r2); os.replace itself never follows
            # symlinks either.
            if output.is_symlink():
                raise OSError(errno.ELOOP, "output is a symlink", str(output))
            # Atomic write: a failed write must leave an existing export
            # untouched, not truncated (PR #362 Qodo finding).
            fd, tmp_name = tempfile.mkstemp(
                dir=output.parent, prefix=f"{output.name}.", suffix=".tmp"
            )
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "w") as fh:
                    fh.write(payload)
                os.replace(tmp_path, output)
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                raise
        except OSError as exc:
            typer.echo(f"Error writing {output}: {exc}", err=True)
            raise typer.Exit(1)
        if not _state.get("json", False):
            typer.echo(f"Exported {len(data.get('settings', {}))} settings to {output}")
            if data.get("warning"):
                typer.echo(f"Warning: {data['warning']}")
    elif not _state.get("json", False):
        typer.echo(json_mod.dumps(data, indent=2))


@admin_settings_app.command("import")
def admin_settings_import(
    input: Path = _IMPORT_INPUT_OPTION,
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Validate and show the diff without applying anything.",
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Import a settings export document (validated, atomic, with a diff)."""
    try:
        document = json_mod.loads(input.read_text())
    except (OSError, UnicodeDecodeError, json_mod.JSONDecodeError) as exc:
        typer.echo(f"Error reading {input}: {exc}", err=True)
        raise typer.Exit(1)
    data = _run_client_command(
        json_output,
        lambda c: c.admin_import_settings(document, dry_run=dry_run),
        emit_output=False,
    )
    if not _state.get("json", False):
        applied = data.get("applied", {})
        unchanged = data.get("unchanged", [])
        for key, diff in sorted(applied.items()):
            typer.echo(f"  {key}: {diff.get('from')!r} -> {diff.get('to')!r}")
        typer.echo(
            f"{len(applied)} setting(s) "
            f"{'would be ' if dry_run else ''}applied, {len(unchanged)} unchanged"
        )
        if data.get("restart_required"):
            typer.echo(f"Restart required for: {', '.join(data['restart_required'])}")
        for warning in data.get("warnings", []):
            typer.echo(f"Warning: {warning}")


@admin_settings_app.command("test")
def admin_settings_test(
    integration: str = typer.Argument(
        help="Integration to test (jenkins, jira, github, reportportal, datadog, greenwave, prow)."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Test connection to an integration using current effective settings."""
    integration = integration.lower()
    data = _run_client_command(
        json_output,
        lambda c: c.test_integration(integration),
        emit_output=False,
    )
    if not _state.get("json", False):
        status = "OK" if data.get("ok") else "FAILED"
        typer.echo(f"{integration}: {status} - {data.get('message', '')}")
        for detail_key, value in (data.get("details") or {}).items():
            typer.echo(f"  {detail_key}: {value}")
    if not data.get("ok"):
        # The endpoint always returns HTTP 200 — a nonzero exit is the only
        # machine-readable failure signal for scripts.
        raise typer.Exit(code=1)


# -- Tag Facets (Filters & Admin) --------------------------------------------


def _format_filter_facets_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten GET /api/filters/facets response for table rendering."""
    rows: list[dict[str, Any]] = []
    for facet in data.get("facets", []):
        options = facet.get("options", [])
        option_parts = []
        missing_all: list[str] = []
        for opt in options:
            option_parts.append(f"{opt.get('label', '')} ({opt.get('count', 0)})")
            missing_all.extend(opt.get("missing_tags") or [])
        rows.append(
            {
                "id": facet.get("id", ""),
                "name": facet.get("name", ""),
                "options": ", ".join(option_parts),
                "missing_tags": ", ".join(dict.fromkeys(missing_all)),
            }
        )
    return rows


def _emit_filter_facets(json_output: bool) -> None:
    """Fetch and render filter facets (shared by filters & admin commands)."""
    data = _run_client_command(
        json_output,
        lambda c: c.get_filter_facets(),
        emit_output=False,
    )
    if _state.get("json", False):
        return
    rows = _format_filter_facets_rows(data)
    if not rows:
        typer.echo("No tag facets configured.")
        return
    print_output(
        rows,
        columns=["id", "name", "options", "missing_tags"],
        labels={
            "id": "ID",
            "name": "NAME",
            "options": "OPTIONS",
            "missing_tags": "MISSING TAGS",
        },
        as_json=False,
    )


@filters_app.command("facets")
def filters_facets(
    json_output: bool = _JSON_OPTION,
) -> None:
    """List admin-defined tag facets with per-option match counts."""
    _emit_filter_facets(json_output)


@admin_tag_facets_app.command("list")
def admin_tag_facets_list(
    json_output: bool = _JSON_OPTION,
) -> None:
    """List configured tag facets with per-option counts and missing tags."""
    _emit_filter_facets(json_output)


@admin_tag_facets_app.command("set")
def admin_tag_facets_set(
    facets_spec: str = typer.Argument(
        help="JSON array of facets, or '@path/to/facets.json' to read from a file."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Replace configured tag facets (validates schema and live tags)."""
    raw_text = facets_spec
    if facets_spec.startswith("@"):
        file_path = Path(facets_spec[1:])
        try:
            raw_text = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            typer.echo(f"Error reading {file_path}: {exc}", err=True)
            raise typer.Exit(code=1) from exc
    try:
        parsed = json_mod.loads(raw_text)
    except json_mod.JSONDecodeError as exc:
        typer.echo(f"Invalid JSON for tag facets: {exc.msg}", err=True)
        raise typer.Exit(code=1) from exc
    if not isinstance(parsed, list):
        typer.echo("Tag facets must be a JSON array.", err=True)
        raise typer.Exit(code=1)
    _run_client_command(
        json_output,
        lambda c: c.admin_set_tag_facets(parsed),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Updated tag_facets ({len(parsed)} facet(s)).")


@admin_tag_facets_app.command("reset")
def admin_tag_facets_reset(
    json_output: bool = _JSON_OPTION,
) -> None:
    """Reset tag_facets DB override back to env/default."""
    _run_client_command(
        json_output,
        lambda c: c.admin_reset_tag_facets(),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo("Reset: tag_facets")


# -- Custom Actions (Admin) ---------------------------------------------------


@admin_custom_actions_app.command("list")
def admin_custom_actions_list(
    json_output: bool = _JSON_OPTION,
) -> None:
    """List configured custom HTTP actions (DB and file-backed)."""
    data = _run_client_command(
        json_output,
        lambda c: c.admin_list_custom_actions(),
        emit_output=False,
    )
    if _state.get("json", False):
        return

    raw_actions = (
        data
        if isinstance(data, list)
        else (data.get("actions") or data.get("custom_actions") or [])
    )
    rows = [
        {
            "id": sanitize_terminal_text(action.get("id") or ""),
            "label": sanitize_terminal_text(action.get("label") or ""),
            "scope": sanitize_terminal_text(action.get("scope") or ""),
            "min_role": sanitize_terminal_text(action.get("min_role") or ""),
            "source": sanitize_terminal_text(action.get("source") or ""),
            "has_secret": "yes"  # pragma: allowlist secret
            if action.get("has_secret")
            else "no",
            "url": sanitize_terminal_text(action.get("url") or ""),
        }
        for action in raw_actions
    ]
    print_output(
        rows,
        columns=["id", "label", "scope", "min_role", "source", "has_secret", "url"],
        as_json=False,
    )


@admin_custom_actions_app.command("set")
def admin_custom_actions_set(
    action_id: Annotated[str, typer.Argument(help="Custom action ID.")],
    file_path: Annotated[
        Path | None,
        typer.Option(
            "--file",
            "-f",
            help="Path to YAML or JSON file containing the action definition.",
        ),
    ] = None,
    json_payload: Annotated[
        str | None,
        typer.Option(
            "--json-payload",
            help="Inline JSON object containing the action definition.",
        ),
    ] = None,
    secret: Annotated[
        str | None,
        typer.Option("--secret", help="Set or replace the action secret."),
    ] = None,
    clear_secret: Annotated[
        bool,
        typer.Option("--clear-secret", help="Clear any stored action secret."),
    ] = False,
    json_output: bool = _JSON_OPTION,
) -> None:
    """Create or update a DB-managed custom HTTP action."""
    if file_path is not None and json_payload is not None:
        typer.echo("Error: Cannot combine --file and --json-payload.", err=True)
        raise typer.Exit(code=1)
    if file_path is None and json_payload is None:
        typer.echo("Error: Provide either --file or --json-payload.", err=True)
        raise typer.Exit(code=1)
    if secret is not None and clear_secret:
        typer.echo("Error: Cannot combine --secret and --clear-secret.", err=True)
        raise typer.Exit(code=1)

    if file_path is not None:
        try:
            raw_text = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            typer.echo(
                f"Error reading {sanitize_terminal_text(file_path)}: {exc}", err=True
            )
            raise typer.Exit(code=1) from exc
        try:
            parsed = yaml.safe_load(raw_text)
        except yaml.YAMLError as exc:
            # Never echo raw file content; it may include an action secret.
            typer.echo("Error: Invalid YAML/JSON in custom action file.", err=True)
            raise typer.Exit(code=1) from exc
    elif json_payload is not None:
        try:
            parsed = json_mod.loads(json_payload)
        except json_mod.JSONDecodeError as exc:
            # Never echo raw json_payload; it may include an action secret.
            typer.echo(f"Error: Invalid --json-payload: {exc.msg}", err=True)
            raise typer.Exit(code=1) from exc
    else:
        raise typer.Exit(code=1)

    if not isinstance(parsed, dict):
        typer.echo(
            "Error: Custom action definition must be a mapping/object.", err=True
        )
        raise typer.Exit(code=1)

    payload: dict[str, Any] = dict(parsed)
    payload["id"] = action_id
    if clear_secret:
        payload["secret"] = ""
    elif secret is not None:
        payload["secret"] = secret

    data = _run_client_command(
        json_output,
        lambda c: c.admin_upsert_custom_action(action_id, payload),
        emit_output=False,
    )
    if not _state.get("json", False):
        action_obj = (
            data.get("action")
            if isinstance(data, dict) and isinstance(data.get("action"), dict)
            else data
        )
        saved_id = sanitize_terminal_text(
            (action_obj.get("id") or action_id)
            if isinstance(action_obj, dict)
            else action_id
        )
        scope = sanitize_terminal_text(
            (action_obj.get("scope") or "") if isinstance(action_obj, dict) else ""
        )
        has_secret = (
            bool(action_obj.get("has_secret"))
            if isinstance(action_obj, dict)
            else False
        )
        details = [f"has_secret={'yes' if has_secret else 'no'}"]
        if scope:
            details.insert(0, f"scope={scope}")
        typer.echo(f"Saved custom action '{saved_id}' ({', '.join(details)}).")


@admin_custom_actions_app.command("delete")
def admin_custom_actions_delete(
    action_id: Annotated[str, typer.Argument(help="Custom action ID to delete.")],
    json_output: bool = _JSON_OPTION,
) -> None:
    """Delete a DB-managed custom HTTP action."""
    _run_client_command(
        json_output,
        lambda c: c.admin_delete_custom_action(action_id),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Deleted custom action '{sanitize_terminal_text(action_id)}'.")


# -- AI Models (Admin) --------------------------------------------------------


@admin_models_app.command("refresh")
def admin_models_refresh(
    json_output: bool = _JSON_OPTION,
) -> None:
    """Refresh AI model list from sidecar."""
    _run_client_command(
        json_output,
        lambda c: c.refresh_ai_models(),
        columns=["count"],
    )


@admin_models_app.command("free-list")
def admin_models_free_list(
    json_output: bool = _JSON_OPTION,
) -> None:
    """List admin-declared free provider+model pairs."""
    data = _run_client_command(
        json_output,
        lambda c: c.admin_list_free_models(),
        emit_output=False,
    )
    if not _state.get("json", False):
        models = data.get("models", [])
        if models:
            print_output(
                models,
                columns=["provider", "model", "created_by"],
                as_json=False,
            )
        else:
            typer.echo("No free models declared.")


@admin_models_app.command("free-add")
def admin_models_free_add(
    provider: str = typer.Option(..., "--provider", help="Exact sidecar provider ID."),
    model: str = typer.Option(..., "--model", help="Exact model ID."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Declare one provider+model pair as free (validated against the catalog)."""
    current = _run_client_command(
        json_output,
        lambda c: c.admin_list_free_models(),
        quiet=True,
    )
    pairs = [
        {"provider": entry["provider"], "model": entry["model"]}
        for entry in current.get("models", [])
        if entry.get("provider") and entry.get("model")
    ]
    if any(
        entry["provider"].lower() == provider.lower() and entry["model"] == model
        for entry in pairs
    ):
        if not _state.get("json", False):
            typer.echo(f"{provider}/{model} is already declared free")
        return
    pairs.append({"provider": provider, "model": model})
    _run_client_command(
        json_output,
        lambda c: c.admin_set_free_models(pairs, current.get("version")),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Declared {provider}/{model} as free")


@admin_models_app.command("free-remove")
def admin_models_free_remove(
    provider: str = typer.Option(..., "--provider", help="Exact sidecar provider ID."),
    model: str = typer.Option(..., "--model", help="Exact model ID."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Remove one provider+model pair from the free list."""
    current = _run_client_command(
        json_output,
        lambda c: c.admin_list_free_models(),
        quiet=True,
    )
    pairs = [
        {"provider": entry["provider"], "model": entry["model"]}
        for entry in current.get("models", [])
        if entry.get("provider")
        and entry.get("model")
        and not (
            entry["provider"].lower() == provider.lower() and entry["model"] == model
        )
    ]
    _run_client_command(
        json_output,
        lambda c: c.admin_set_free_models(pairs, current.get("version")),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Removed {provider}/{model} from the free list")


# -- Server providers (Admin, #347) -------------------------------------------


def _parse_server_provider_models(models: str, free: str = "") -> list[dict[str, Any]]:
    """Parse a ``--models``/``--free`` selection into API entries.

    Model IDs pass through verbatim — real IDs may genuinely end in
    ``:free`` (OpenRouter free variants like
    ``meta-llama/llama-3-8b-instruct:free``) or contain colons, so no
    marker syntax is allowed; free pairs are selected with the separate
    ``--free`` option and auto-included (free ⊆ included, matching the
    API's normalization). Models absent from the selection are deselected.
    """
    included = [part.strip() for part in models.split(",") if part.strip()]
    free_ids = {part.strip() for part in free.split(",") if part.strip()}
    entries = [
        {"id": model, "included": True, "free": model in free_ids} for model in included
    ]
    # A --free entry not repeated in --models is auto-included.
    entries.extend(
        {"id": model, "included": True, "free": True}
        for model in sorted(free_ids - set(included))
    )
    return entries


@admin_server_providers_app.command("list")
def admin_server_providers_list(json_output: bool = _JSON_OPTION) -> None:
    """List server provider key state and per-model selection."""
    data = _run_client_command(
        json_output,
        lambda c: c.admin_list_server_providers(),
        emit_output=False,
    )
    if _state.get("json", False):
        return
    for provider in data.get("providers", []):
        models = provider.get("models", [])
        included = [m for m in models if m.get("included")]
        free = [m for m in models if m.get("free")]
        typer.echo(
            f"{provider['provider']}: key={'yes' if provider.get('has_key') else 'no'}"
            f" verified={'yes' if provider.get('verified') else 'no'}"
            f" key-scoped={'yes' if provider.get('key_scoped') else 'no'}"
            # Older servers lack these fields; '-' keeps the line parseable.
            f" key-scoped-status={provider.get('key_scoped_status') or '-'}"
            f" key-scoped-source={provider.get('key_scoped_source') or '-'}"
            f" can-refresh={'yes' if provider.get('can_refresh_models') else 'no'}"
            f" models={len(models)} included={len(included)} free={len(free)}"
        )


@admin_server_providers_app.command("add")
def admin_server_providers_add(
    provider: str = typer.Option(..., "--provider", help="Exact sidecar provider ID."),
    api_key: str = typer.Option(
        ...,
        "--api-key",
        help=(
            "Provider API key (verified with a real sidecar turn before "
            "storing); prompted hidden when the flag is omitted."
        ),
        prompt=True,
        hide_input=True,
    ),
    verification_model: str = typer.Option(
        ..., "--verification-model", help="Model used to test the key."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Add a server provider key (rejected when verification fails)."""
    data = _run_client_command(
        json_output,
        lambda c: c.admin_add_server_provider(provider, api_key, verification_model),
        emit_output=False,
    )
    if data.get("ok"):
        if not _state.get("json", False):
            typer.echo(f"Stored verified key for {provider}")
        return
    # A rejected/inconclusive key check fails the command in BOTH output
    # modes — --json still prints the payload, then exits 1.
    if not _state.get("json", False):
        typer.echo(f"Key NOT stored ({data.get('outcome')}): {data.get('message', '')}")
    raise typer.Exit(code=1)


@admin_server_providers_app.command("store-deployment-key")
def admin_server_providers_store_deployment_key(
    provider: str = typer.Option(..., "--provider", help="Exact sidecar provider ID."),
    model: str = typer.Option(
        ...,
        "--model",
        help="Model used to verify the deployment credential before storing it.",
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Store the deployment credential as a server key (#378)."""
    data = _run_client_command(
        json_output,
        lambda c: c.admin_store_deployment_server_provider_key(provider, model),
        emit_output=False,
    )
    if data.get("ok"):
        if not _state.get("json", False):
            # Older servers omit the count; "- model(s)" would read as none.
            count = data.get("model_count")
            typer.echo(
                f"Stored the deployment credential for {provider}"
                + (f" ({count} key-scoped model(s))" if count is not None else "")
            )
        return
    # A rejected/inconclusive check fails the command in BOTH output modes —
    # --json still prints the payload, then exits 1.
    if not _state.get("json", False):
        typer.echo(f"Key NOT stored ({data.get('outcome')}): {data.get('message', '')}")
    raise typer.Exit(code=1)


@admin_server_providers_app.command("rotate-key")
def admin_server_providers_rotate(
    provider: str = typer.Option(..., "--provider", help="Exact sidecar provider ID."),
    api_key: str = typer.Option(
        ...,
        "--api-key",
        help="New provider API key; prompted hidden when the flag is omitted.",
        prompt=True,
        hide_input=True,
    ),
    verification_model: str = typer.Option(
        ..., "--verification-model", help="Model used to test the new key."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Replace a server provider key (re-verified before storing)."""
    data = _run_client_command(
        json_output,
        lambda c: c.admin_rotate_server_provider_key(
            provider, api_key, verification_model
        ),
        emit_output=False,
    )
    if data.get("ok"):
        if not _state.get("json", False):
            typer.echo(f"Rotated key for {provider}")
        return
    # A rejected/inconclusive key check fails the command in BOTH output
    # modes — --json still prints the payload, then exits 1.
    if not _state.get("json", False):
        typer.echo(
            f"Key NOT rotated ({data.get('outcome')}): {data.get('message', '')}"
        )
    raise typer.Exit(code=1)


@admin_server_providers_app.command("refresh-models")
def admin_server_providers_refresh_models(
    provider: str = typer.Option(..., "--provider", help="Exact sidecar provider ID."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Re-run key-scoped model discovery with the stored key (#350)."""
    data = _run_client_command(
        json_output,
        lambda c: c.admin_refresh_server_provider_models(provider),
        emit_output=False,
    )
    if not _state.get("json", False):
        status = data.get("status")
        if status == "supported":
            typer.echo(
                f"Refreshed key-scoped models for {provider}:"
                f" {data.get('model_count', 0)} model(s)"
            )
        elif status == "unavailable":
            # A failed refresh keeps the last captured listing (#350 r3) —
            # the notice must not imply a static-catalog fallback when a
            # snapshot is still in use.
            typer.echo(
                f"Key-scoped model listing unavailable for {provider};"
                " the previous captured listing is still in use"
                " (static catalog when none exists)"
            )
        elif status == "superseded":
            typer.echo(
                f"Key-scoped model listing superseded for {provider};"
                " a concurrent credential change owns the stored listing"
            )
        else:
            typer.echo(
                f"Key-scoped model listing {status} for {provider};"
                " selection falls back to the static catalog"
            )


@admin_server_providers_app.command("models")
def admin_server_providers_models(
    provider: str = typer.Option(..., "--provider", help="Exact sidecar provider ID."),
    models: str = typer.Option(
        ...,
        "--models",
        help=(
            "Full selection: comma-separated model ids, passed verbatim. "
            "Models not listed are deselected."
        ),
    ),
    free: str = typer.Option(
        "",
        "--free",
        help=(
            "Comma-separated model ids to declare free (subset of --models; "
            "entries not in --models are auto-included)."
        ),
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Set which models a provider exposes on server credentials."""
    entries = _parse_server_provider_models(models, free)
    _run_client_command(
        json_output,
        lambda c: c.admin_set_server_provider_models(provider, entries),
        emit_output=False,
    )
    if not _state.get("json", False):
        free_count = sum(1 for e in entries if e["free"])
        typer.echo(f"Set {len(entries)} model(s) for {provider} ({free_count} free)")


@admin_server_providers_app.command("remove")
def admin_server_providers_remove(
    provider: str = typer.Option(..., "--provider", help="Exact sidecar provider ID."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Remove a provider's key, selected models, and free pairs."""
    data = _run_client_command(
        json_output,
        lambda c: c.admin_delete_server_provider(provider),
        emit_output=False,
    )
    if not _state.get("json", False):
        warnings = data.get("warnings", {})
        typer.echo(
            f"Removed {provider}"
            f" (selected: {', '.join(warnings.get('selected_models', [])) or 'none'};"
            f" free: {', '.join(warnings.get('free_models', [])) or 'none'})"
        )


# -- Token Usage (Admin) ------------------------------------------------------


def _date_offset(days: int = 0) -> str:
    return (datetime.now(UTC).date() - timedelta(days=days)).isoformat()


def _format_cost(value: float | None, precision: int = 2) -> str:
    """Format a USD cost. Unpriced calls count as $0, so a total is always shown."""
    if value is None:
        value = 0.0
    return f"${value:.{precision}f}"


def _format_call_cost(record: dict[str, Any]) -> str:
    """Format ONE recorded call's cost.

    A missing price is unknown, not free, so a per-call line must say which it is.
    Only aggregate totals coerce unpriced calls to $0, and those carry
    ``_partial_note`` to disclose it.
    """
    value = record.get("cost_usd")
    if value is None:
        return "$0.0000 (no recorded price)"
    return _format_cost(value, precision=4)


def _partial_note(row: dict[str, Any]) -> str:
    """Mark a total that is a floor rather than a complete sum.

    Two reasons a total can be incomplete: pi-sidecar flagged a prompt that
    covered only some turns, or calls with no recorded price were counted as $0.
    """
    if not row.get("cost_partial"):
        return ""
    priced = row.get("priced_calls")
    total = row.get("total_calls", row.get("calls"))
    if priced is not None and total is not None and priced < total:
        return f"  (lower bound: {total - priced} of {total} calls had no recorded price and were counted as $0)"
    return "  (partial: some AI turns had no catalog price, so this is a lower bound)"


def _priced_note(row: dict[str, Any]) -> str:
    """Disclose how many calls contributed a real price to a total."""
    priced = row.get("priced_calls")
    total = row.get("total_calls", row.get("calls"))
    if priced is None or total is None or priced >= total:
        return ""
    return f"  ({priced}/{total} calls have a recorded price)"


def _print_token_summary(data: dict[str, Any]) -> None:
    """Print dashboard summary."""
    for period_name in ["today", "this_week", "this_month"]:
        period = data.get(period_name, {})
        label = period_name.replace("_", " ").title()
        typer.echo(f"\n{label}:")
        typer.echo(f"  Calls: {period.get('calls', 0)}")
        typer.echo(f"  Tokens: {period.get('tokens', 0):,}")
        typer.echo(
            f"  Cost: {_format_cost(period.get('cost_usd'))}"
            f"{_priced_note(period)}{_partial_note(period)}"
        )

    top_models = data.get("top_models", [])
    if top_models:
        typer.echo("\nTop Models (30 days):")
        for m in top_models:
            typer.echo(
                f"  {m.get('model', 'unknown')}: {m.get('calls', 0)} calls, "
                f"{_format_cost(m.get('cost_usd'))}{_priced_note(m)}{_partial_note(m)}"
            )


def _format_usage_group_label(row: dict[str, Any]) -> str:
    """Render readable job name + build id when job metadata is present."""
    job_name = row.get("job_name") or ""
    if job_name:
        build_display = row.get("build_id") or (
            str(row["build_number"]) if row.get("build_number") else ""
        )
        return f"{job_name} #{build_display}" if build_display else job_name
    return str(row.get("group_key", "N/A"))


def _print_token_usage_table(data: dict[str, Any]) -> None:
    """Print aggregated token usage."""
    typer.echo(f"Total calls: {data.get('total_calls', 0)}")
    typer.echo(f"Input tokens: {data.get('total_input_tokens', 0):,}")
    typer.echo(f"Output tokens: {data.get('total_output_tokens', 0):,}")
    typer.echo(f"Cache read: {data.get('total_cache_read_tokens', 0):,}")
    typer.echo(f"Cache write: {data.get('total_cache_write_tokens', 0):,}")
    if data.get("total_cache_hit_pct") is not None:
        typer.echo(f"Cache hit: {data['total_cache_hit_pct']:.1f}%")
    typer.echo(f"Cost: {_format_cost(data.get('total_cost_usd'))}{_priced_note(data)}")
    typer.echo(_partial_note(data))
    typer.echo(f"Duration: {data.get('total_duration_ms', 0):,}ms")

    breakdown = data.get("breakdown", [])
    if breakdown:
        typer.echo("\nBreakdown:")
        for row in breakdown:
            cache_part = (
                f", cache {row['cache_hit_pct']:.1f}%"
                if row.get("cache_hit_pct") is not None
                else ""
            )
            share_part = (
                f", share {row['share_pct']:.1f}%"
                if row.get("share_pct") is not None
                else ""
            )
            typer.echo(
                f"  {_format_usage_group_label(row)}: "
                f"{row.get('call_count', 0)} calls, "
                f"{_format_cost(row.get('cost_usd'))}, "
                f"avg {row.get('avg_duration_ms', 0)}ms"
                f"{cache_part}{share_part}"
                + (
                    f" ({row.get('priced_calls', 0)}/{row.get('call_count', 0)} priced)"
                    if row.get("priced_calls") is not None
                    and row.get("priced_calls") != row.get("call_count")
                    else ""
                )
                + _partial_note(row)
            )


def _print_job_token_usage(data: dict[str, Any]) -> None:
    """Print per-job token usage."""
    typer.echo(f"Job: {data.get('job_id', 'N/A')}")
    records = data.get("records", [])
    for rec in records:
        typer.echo(
            f"\n  [{rec.get('call_type', '')}] "
            f"{rec.get('ai_provider', '')}/{rec.get('ai_model', '')} "
            f"({rec.get('credential_source') or 'unknown'})"
        )
        typer.echo(
            f"    Input: {rec.get('input_tokens', 0):,}  "
            f"Output: {rec.get('output_tokens', 0):,}"
        )
        typer.echo(
            f"    Cost: {_format_call_cost(rec)}  Duration: {rec.get('duration_ms', 0)}ms"
        )


def _print_token_usage_csv(rows: list[dict[str, Any]]) -> None:
    """Print token usage as CSV."""
    if not rows:
        typer.echo("No data", err=True)
        return
    writer = csv.DictWriter(sys.stdout, fieldnames=rows[0].keys())
    writer.writeheader()
    for row in rows:
        writer.writerow({k: row.get(k, "") for k in rows[0]})


transcripts_app = typer.Typer(help="Session transcript commands. Admin only.")
admin_app.add_typer(transcripts_app, name="transcripts")

audit_app = typer.Typer(help="Browse the audit trail. Admin only.")
admin_app.add_typer(audit_app, name="audit")

retention_app = typer.Typer(
    help="Results retention — dry runs only, changes nothing.", no_args_is_help=True
)
admin_app.add_typer(retention_app, name="retention")


@retention_app.command("preview")
def admin_retention_preview(
    retention_days: int | None = typer.Option(
        None,
        "--retention-days",
        min=0,
        max=RESULTS_RETENTION_DAYS_MAX,
        help="Age limit to preview (default: the server's current setting).",
    ),
    max_rows: int | None = typer.Option(
        None,
        "--max-rows",
        min=0,
        max=SQLITE_INT_MAX,
        help="Row cap to preview (default: the server's current setting).",
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show what results retention would delete right now. Deletes nothing."""
    _set_json(json_output)
    try:
        client = _get_client()
        data = client.admin_results_retention_preview(
            retention_days=retention_days, max_rows=max_rows
        )
    except RootCozError as exc:
        _handle_error(exc)
        raise typer.Exit(1)
    if _state.get("json", False):
        typer.echo(json_mod.dumps(data, indent=2))
        return
    if not data.get("enabled"):
        typer.echo(
            "Results retention is off (results_retention_days=0 and"
            " results_max_rows=0): nothing would be deleted."
        )
        return
    typer.echo(
        f"{data.get('jobs', 0)} job(s) would be deleted"
        f" (retention_days={data.get('retention_days')},"
        f" max_rows={data.get('max_rows')})"
    )
    oldest = data.get("oldest_created_at") or "-"
    newest = data.get("newest_created_at") or "-"
    typer.echo(f"Window: {oldest} .. {newest}")
    if data.get("truncated"):
        typer.echo("Note: more jobs than one pass deletes; the rest waits.")
    rows = data.get("rows") or {}
    if rows:
        width = max(len(name) for name in rows)
        for table, count in rows.items():
            typer.echo(f"  {table.ljust(width)}  {count}")


def _audit_target_label(event: dict[str, Any]) -> str:
    """``label (id)`` when the list resolved one, else ``job:job-1``/``-``.

    A by-name target's own text is the label, so only the resolved job id adds
    anything there: print it once, never ``my-job (my-job)``. Comment targets
    read ``comment on <label> (comment <id>)`` so the job the comment belongs
    to is recognised. With no ``target_label`` (an older server, or a target
    type with no human name) the raw ids are printed.
    """
    target_type = str(event.get("target_type") or "")
    target_id = str(event.get("target_id") or "")
    label = event.get("target_label")
    if label and target_id:
        if target_type == "comment":
            return f"comment on {label} (comment {target_id})"
        job_id = str(event.get("target_job_id") or "") or target_id
        return label if job_id == label else f"{label} ({job_id})"
    return ":".join(bit for bit in (target_type, target_id) if bit) or "-"


@audit_app.command("list")
def admin_audit_list(
    actor: str = typer.Option(
        "", "--actor", help="Exact actor username (case-insensitive)."
    ),
    action: list[str] = _AUDIT_ACTION_OPTION,
    target_type: str = typer.Option(
        "", "--target-type", help="Filter by target type, e.g. job."
    ),
    target_id: str = typer.Option(
        "", "--target-id", help="Filter by target id, e.g. a job id."
    ),
    outcome: str = typer.Option(
        "", "--outcome", help="Filter by outcome: success, failure, denied."
    ),
    q: str = typer.Option(
        "",
        "--q",
        help="Case-insensitive substring search over actor, target, action and details.",
    ),
    since: str = typer.Option("", "--since", help="ISO 8601 lower bound (inclusive)."),
    until: str = typer.Option("", "--until", help="ISO 8601 upper bound (inclusive)."),
    event_id: int | None = typer.Option(
        None, "--id", min=1, help="Show only this event id (the evidence link target)."
    ),
    limit: int = typer.Option(50, "--limit", min=1, max=500),
    offset: int = typer.Option(0, "--offset", min=0),
    json_output: bool = _JSON_OPTION,
) -> None:
    """List recorded audit events, newest first."""
    data = _run_client_command(
        json_output,
        lambda c: c.admin_list_audit(
            actor=actor,
            action=action,
            target_type=target_type,
            target_id=target_id,
            outcome=outcome,
            q=q,
            since=since,
            until=until,
            event_id=event_id,
            limit=limit,
            offset=offset,
        ),
        emit_output=False,
    )
    if _state.get("json", False):
        return
    events = data.get("events", [])
    print_output(
        [
            {
                "time": event.get("created_at", ""),
                "actor": event.get("actor", ""),
                "action": event.get("action", ""),
                "target": _audit_target_label(event),
                "outcome": event.get("outcome", ""),
            }
            for event in events
        ],
        columns=["time", "actor", "action", "target", "outcome"],
    )
    typer.echo(
        f"\nShowing {len(events)} of {data.get('total', len(events))} event(s)"
        f" (limit {data.get('limit', limit)}, offset {data.get('offset', offset)})"
    )


@audit_app.command("actions")
def admin_audit_actions(json_output: bool = _JSON_OPTION) -> None:
    """List recorded action ids with event counts."""
    data = _run_client_command(
        json_output,
        lambda c: c.admin_audit_actions(),
        emit_output=False,
    )
    if _state.get("json", False):
        return
    actions = data.get("actions", [])
    if actions:
        print_output(
            actions,
            columns=["action", "label", "count", "last_seen"],
            labels={"last_seen": "LAST SEEN"},
        )
    else:
        typer.echo("No audit events recorded.")


@audit_app.command("verify")
def admin_audit_verify(
    limit: int | None = typer.Option(
        None, "--limit", min=1, help="Verify only the newest N chained events."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Recompute the audit hash chain and report the first broken event.

    A broken chain exits non-zero in every output mode, JSON included, so a
    script can rely on the exit code. A trail truncated by retention is not
    broken and exits zero.
    """
    data = _run_client_command(
        json_output,
        lambda c: c.admin_verify_audit(limit=limit),
        emit_output=False,
    )
    ok = bool(data.get("ok"))
    if _state.get("json", False):
        if not ok:
            raise typer.Exit(1)
        return
    checked = data.get("checked", 0)
    legacy = data.get("legacy", 0)
    legacy_note = f", {legacy} legacy row(s) skipped" if legacy else ""
    truncated_note = (
        f", truncated before event {data['truncated_before_id']}"
        if data.get("truncated")
        else ""
    )
    if ok:
        typer.echo(
            f"Audit chain OK: {checked} event(s) verified{legacy_note}{truncated_note}"
        )
        return
    typer.echo(
        f"Audit chain BROKEN at event {data.get('first_broken_id')}"
        f" ({checked} event(s) checked{legacy_note})",
        err=True,
    )
    raise typer.Exit(1)


@audit_app.command("export")
def admin_audit_export(
    output_format: str = typer.Option(
        "json", "--format", help="Export format: json or csv."
    ),
    output: str = typer.Option(
        "-", "--output", "-o", help="Write to a file, or - for stdout."
    ),
    actor: str = typer.Option(
        "", "--actor", help="Exact actor username (case-insensitive)."
    ),
    action: list[str] = _AUDIT_ACTION_OPTION,
    target_type: str = typer.Option(
        "", "--target-type", help="Filter by target type, e.g. job."
    ),
    target_id: str = typer.Option(
        "", "--target-id", help="Filter by target id, e.g. a job id."
    ),
    outcome: str = typer.Option(
        "", "--outcome", help="Filter by outcome: success, failure, denied."
    ),
    q: str = typer.Option(
        "",
        "--q",
        help="Case-insensitive substring search over actor, target, action and details.",
    ),
    since: str = typer.Option("", "--since", help="ISO 8601 lower bound (inclusive)."),
    until: str = typer.Option("", "--until", help="ISO 8601 upper bound inclusive."),
) -> None:
    """Export the matching audit events before retention deletes them."""
    if output_format not in {"json", "csv"}:
        typer.echo("Invalid --format. Valid: json, csv", err=True)
        raise typer.Exit(1)
    try:
        client = _get_client()
        written = client.admin_export_audit(
            fmt=output_format,
            output=output,
            actor=actor,
            action=action,
            target_type=target_type,
            target_id=target_id,
            outcome=outcome,
            q=q,
            since=since,
            until=until,
        )
    except RootCozError as exc:
        _handle_error(exc)
        raise typer.Exit(1)
    if output != "-":
        typer.echo(f"Saved {written} bytes to {output}")


@transcripts_app.command("list")
def transcripts_list_cmd(
    job_id: str = typer.Option("", "--job", help="Filter to transcripts of one run"),
    output_format: str = typer.Option(
        "table", "--format", help="Output format: table, json"
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """List recorded AI session transcripts."""
    _set_json(json_output)
    effective_format = "json" if _state.get("json", False) else output_format
    if effective_format not in {"table", "json"}:
        typer.echo("Invalid --format: Valid: table, json", err=True)
        raise typer.Exit(1)
    try:
        client = _get_client()
        data = client.admin_list_transcripts(job_id=job_id)
    except RootCozError as exc:
        _handle_error(exc)
        raise typer.Exit(1)
    if effective_format == "json":
        print_output(data, columns=[], as_json=True)
        return
    if not data.get("recording_enabled"):
        typer.echo(
            "Note: transcript recording is disabled (Server Settings → AI → Record transcripts — applies immediately, no restart)",
            err=True,
        )
    items = data.get("items", [])
    typer.echo(f"Transcripts: {data.get('count', len(items))}")
    for item in items:
        ctx = item.get("context", {})
        context_bits = []
        if ctx.get("job_id"):
            context_bits.append(f"job={ctx['job_id']}")
        if ctx.get("call_type"):
            context_bits.append(ctx["call_type"])
        if ctx.get("chat_username"):
            context_bits.append(f"chat:{ctx['chat_username']}")
        if ctx.get("ai_model"):
            context_bits.append(ctx["ai_model"])
        context_str = " ".join(context_bits) if context_bits else "-"
        typer.echo(
            f"  {item['session_id']}  {item['turns']:>4} turns  "
            f"{item['size_bytes']:>9} bytes  {context_str}"
        )


@transcripts_app.command("show")
def transcripts_show_cmd(
    session_id: str = typer.Argument(help="Sidecar session id (UUID)"),
    output: str = typer.Option(
        "", "--output", "-o", help="Write JSONL to a file instead of stdout"
    ),
) -> None:
    """Download one AI session transcript (JSONL)."""
    try:
        client = _get_client()
        if output:
            written = client.admin_download_transcript_to_file(session_id, output)
            # A '-' target is a pipe: the status line would corrupt the JSONL.
            if output != "-":
                typer.echo(f"Saved {written} bytes to {output}")
            return
        content = client.admin_download_transcript(session_id)
    except RootCozError as exc:
        _handle_error(exc)
        raise typer.Exit(1)
    # No extra newline when the JSONL already ends with one — piping to a
    # line-by-line consumer must not synthesize an empty trailing record.
    typer.echo(content, nl=not content.endswith("\n"))


def _execute_token_usage(
    *,
    mode: str,
    period: str | None,
    start_date: str | None,
    end_date: str | None,
    provider: str | None,
    model: str | None,
    call_type: str | None,
    group_by: str | None,
    job_id: str | None,
    output_format: str,
    json_output: bool,
    credential_source: str | None = None,
    username: str | None = None,
    search: str | None = None,
) -> None:
    """Shared implementation for `admin token-usage` and `user token-usage`."""
    _set_json(json_output)
    # --json flag overrides --format
    effective_format = "json" if _state.get("json", False) else output_format

    valid_periods = {"today", "week", "month", "all"}
    valid_formats = {"table", "json", "csv"}
    if period and period not in valid_periods:
        typer.echo(
            f"Invalid --period: {period}. Valid: {', '.join(sorted(valid_periods))}",
            err=True,
        )
        raise typer.Exit(1)
    if effective_format not in valid_formats:
        typer.echo(
            f"Invalid --format: {effective_format}. Valid: {', '.join(sorted(valid_formats))}",
            err=True,
        )
        raise typer.Exit(1)
    if credential_source and credential_source not in VALID_CREDENTIAL_SOURCES:
        typer.echo(
            f"Invalid --credential-source: {credential_source}. "
            f"Valid: {', '.join(sorted(VALID_CREDENTIAL_SOURCES))}",
            err=True,
        )
        raise typer.Exit(1)

    try:
        client = _get_client()

        if job_id:
            if period == "today":
                start_date = start_date or _date_offset(0)
            elif period == "week":
                start_date = start_date or _date_offset(7)
            elif period == "month":
                start_date = start_date or _date_offset(30)
            if mode == "admin":
                if credential_source or username or start_date or end_date or search:
                    data = client.get_token_usage_for_job(
                        job_id,
                        credential_source=credential_source,
                        username=username,
                        start_date=start_date,
                        end_date=end_date,
                        search=search,
                    )
                else:
                    data = client.get_token_usage_for_job(job_id)
            else:
                if start_date or end_date or search:
                    data = client.get_user_token_usage_for_job(
                        job_id,
                        start_date=start_date,
                        end_date=end_date,
                        search=search,
                    )
                else:
                    data = client.get_user_token_usage_for_job(job_id)
            if effective_format == "json":
                print_output(data, columns=[], as_json=True)
            elif effective_format == "csv":
                _print_token_usage_csv(data.get("records", []))
            else:
                _print_job_token_usage(data)
            return

        if period == "today":
            start_date = start_date or _date_offset(0)
        elif period == "week":
            start_date = start_date or _date_offset(7)
        elif period == "month":
            start_date = start_date or _date_offset(30)
        # period == "all" — no date filter, falls through to main query

        if (
            mode == "admin"
            and period is None
            and not start_date
            and not end_date
            and not provider
            and not model
            and not call_type
            and not group_by
            and not username
            and not search
        ):
            # Summary dashboard mode — only when no period or filters specified
            if credential_source:
                data = client.get_token_usage_summary(
                    credential_source=credential_source
                )
            else:
                data = client.get_token_usage_summary()
            if effective_format == "json":
                print_output(data, columns=[], as_json=True)
            elif effective_format == "csv":
                # Flatten period rows for CSV output
                rows = []
                for period_name in ["today", "this_week", "this_month"]:
                    period_data = data.get(period_name, {})
                    if isinstance(period_data, dict):
                        rows.append({"period": period_name, **period_data})
                _print_token_usage_csv(rows)
            else:
                _print_token_summary(data)
            return

        if mode == "admin":
            data = client.get_token_usage(
                start_date=start_date,
                end_date=end_date,
                ai_provider=provider,
                ai_model=model,
                call_type=call_type,
                group_by=group_by,
                credential_source=credential_source,
                username=username,
                search=search,
            )
        else:
            data = client.get_user_token_usage(
                start_date=start_date,
                end_date=end_date,
                ai_provider=provider,
                ai_model=model,
                call_type=call_type,
                search=search,
                group_by=group_by,
            )
        if effective_format == "json":
            print_output(data, columns=[], as_json=True)
        elif effective_format == "csv":
            breakdown = data.get("breakdown", [])
            if breakdown:
                _print_token_usage_csv(breakdown)
            else:
                # No group_by — output the totals row as CSV
                totals = {k: v for k, v in data.items() if k != "breakdown"}
                _print_token_usage_csv([totals] if totals else [])
        else:
            _print_token_usage_table(data)
    except RootCozError as err:
        _handle_error(err, admin_only=(mode == "admin"))


@admin_app.command("token-usage")
def token_usage_cmd(
    period: str | None = typer.Option(None, help="Period: today, week, month, all"),
    start_date: str | None = typer.Option(
        None, "--start-date", help="Start date (YYYY-MM-DD)"
    ),
    end_date: str | None = typer.Option(
        None, "--end-date", help="End date (YYYY-MM-DD)"
    ),
    provider: str | None = typer.Option(None, help="Filter by AI provider"),
    model: str | None = typer.Option(None, help="Filter by AI model"),
    call_type: str | None = typer.Option(None, help="Filter by call type"),
    credential_source: str | None = typer.Option(
        None,
        "--credential-source",
        help="Filter by credential source: server, user, unknown",
    ),
    username: str | None = typer.Option(
        None, "--username", help="Filter by attributed username"
    ),
    search: str | None = typer.Option(
        None, "--search", help="Search provider, model, job ID, or job name"
    ),
    group_by: str | None = typer.Option(
        None,
        help="Group by: provider, model, call_type, credential_source, user, day, week, month, job",
    ),
    job_id: str | None = typer.Option(None, help="Get usage for specific job"),
    output_format: str = typer.Option(
        "table", "--format", help="Output format: table, json, csv"
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """View AI token usage and costs. Admin only."""
    _execute_token_usage(
        mode="admin",
        period=period,
        start_date=start_date,
        end_date=end_date,
        provider=provider,
        model=model,
        call_type=call_type,
        credential_source=credential_source,
        username=username,
        search=search,
        group_by=group_by,
        job_id=job_id,
        output_format=output_format,
        json_output=json_output,
    )


@user_app.command("token-usage")
def user_token_usage_cmd(
    period: str | None = typer.Option(None, help="Period: today, week, month, all"),
    start_date: str | None = typer.Option(
        None, "--start-date", help="Start date (YYYY-MM-DD)"
    ),
    end_date: str | None = typer.Option(
        None, "--end-date", help="End date (YYYY-MM-DD)"
    ),
    provider: str | None = typer.Option(None, help="Filter by AI provider"),
    model: str | None = typer.Option(None, help="Filter by AI model"),
    call_type: str | None = typer.Option(None, help="Filter by call type"),
    search: str | None = typer.Option(
        None, "--search", help="Search provider, model, job ID, or job name"
    ),
    group_by: str | None = typer.Option(
        None,
        help="Group by: provider, model, call_type, day, week, month, job",
    ),
    job_id: str | None = typer.Option(None, help="Get usage for specific job"),
    output_format: str = typer.Option(
        "table", "--format", help="Output format: table, json, csv"
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """View your own non-server AI token usage and costs."""
    _execute_token_usage(
        mode="user",
        period=period,
        start_date=start_date,
        end_date=end_date,
        provider=provider,
        model=model,
        call_type=call_type,
        search=search,
        group_by=group_by,
        job_id=job_id,
        output_format=output_format,
        json_output=json_output,
    )


# -- Metadata -----------------------------------------------------------------


_METADATA_COLUMNS = ["job_name", "team", "tier", "version", "labels"]
_METADATA_COLUMN_LABELS = {"job_name": "JOB NAME"}


@metadata_app.command("list")
def metadata_list(
    team: str = typer.Option("", "--team", help="Filter by team."),
    tier: str = typer.Option("", "--tier", help="Filter by tier."),
    version: str = typer.Option("", "--version", help="Filter by version."),
    label: list[str] = _LABEL_FILTER_OPTION,
    json_output: bool = _JSON_OPTION,
) -> None:
    """List job metadata with optional filters."""
    _run_client_command(
        json_output,
        lambda c: c.list_jobs_metadata(
            team=team, tier=tier, version=version, labels=label or None
        ),
        columns=_METADATA_COLUMNS,
        labels=_METADATA_COLUMN_LABELS,
    )


@metadata_app.command("get")
def metadata_get(
    job_name: str = typer.Argument(help="Job name."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show metadata for a specific job."""
    _run_client_command(
        json_output,
        lambda c: c.get_job_metadata(job_name),
        columns=_METADATA_COLUMNS,
    )


@metadata_app.command("set")
def metadata_set(
    job_name: str = typer.Argument(help="Job name."),
    team: str = typer.Option("", "--team", help="Team owning this job."),
    tier: str = typer.Option("", "--tier", help="Service tier."),
    version: str = typer.Option("", "--version", help="Version label."),
    label: list[str] = _LABEL_SET_OPTION,
    json_output: bool = _JSON_OPTION,
) -> None:
    """Set or update metadata for a job."""
    data = _run_client_command(
        json_output,
        lambda c: c.set_job_metadata(
            job_name, team=team, tier=tier, version=version, labels=label or None
        ),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Metadata set for {data.get('job_name', job_name)}")


@metadata_app.command("delete")
def metadata_delete(
    job_name: str = typer.Argument(help="Job name."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Delete metadata for a job."""
    data = _run_client_command(
        json_output,
        lambda c: c.delete_job_metadata(job_name),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Metadata deleted for {data.get('job_name', job_name)}")


@metadata_app.command("import")
def metadata_import(
    file_path: str = typer.Argument(help="Path to JSON or YAML file."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Bulk import metadata from a JSON or YAML file.

    File format: a list of objects with job_name, team, tier, version, labels.
    """
    _set_json(json_output)
    path = Path(file_path)
    if not path.exists():
        typer.echo(f"Error: file not found: {file_path}", err=True)
        raise typer.Exit(code=1)

    content = path.read_text(encoding="utf-8")
    items: list[dict[str, Any]] = []

    if path.suffix.lower() in (".yaml", ".yml"):
        try:
            items = yaml.safe_load(content)
        except yaml.YAMLError as exc:
            typer.echo(f"Error: invalid YAML: {exc}", err=True)
            raise typer.Exit(code=1) from None
    else:
        try:
            items = json_mod.loads(content)
        except json_mod.JSONDecodeError as exc:
            typer.echo(f"Error: invalid JSON: {exc}", err=True)
            raise typer.Exit(code=1) from None

    if not isinstance(items, list):
        typer.echo("Error: file must contain a JSON/YAML array of objects.", err=True)
        raise typer.Exit(code=1)

    try:
        client = _get_client()
        data = client.bulk_set_metadata(items)
    except RootCozError as err:
        _handle_error(err)

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        typer.echo(f"Imported {data.get('updated', 0)} metadata entries.")


@metadata_app.command("rules")
def metadata_rules(
    json_output: bool = _JSON_OPTION,
) -> None:
    """List configured metadata rules for auto-assignment."""
    data = _run_client_command(
        json_output,
        lambda c: c.list_metadata_rules(),
        emit_output=False,
    )
    if not _state.get("json", False):
        rules = data.get("rules", [])
        rules_file = data.get("rules_file")
        if rules_file:
            typer.echo(f"Rules file: {rules_file}")
        if not rules:
            typer.echo("No metadata rules configured.")
        else:
            typer.echo(f"{len(rules)} rule(s):")
            for i, rule in enumerate(rules, 1):
                parts = [f"  {i}. pattern={rule['pattern']!r}"]
                for key in ("team", "tier", "version"):
                    if key in rule:
                        parts.append(f"{key}={rule[key]!r}")
                if "labels" in rule:
                    parts.append(f"labels={rule['labels']}")
                typer.echo(", ".join(parts))


@metadata_app.command("preview")
def metadata_preview(
    job_name: str = typer.Argument(help="Job name to preview rules against."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Preview what metadata rules would assign to a job name."""
    data = _run_client_command(
        json_output,
        lambda c: c.preview_metadata_rules(job_name),
        emit_output=False,
    )
    if not _state.get("json", False):
        if data.get("matched"):
            meta = data.get("metadata", {})
            typer.echo(f"Match for '{job_name}':")
            for key in ("team", "tier", "version"):
                if meta.get(key):
                    typer.echo(f"  {key}: {meta[key]}")
            if meta.get("labels"):
                typer.echo(f"  labels: {meta['labels']}")
        else:
            typer.echo(f"No rules matched '{job_name}'.")


@metadata_app.command("options")
def metadata_options(
    json_output: bool = _JSON_OPTION,
) -> None:
    """List distinct metadata filter options across analyses and jobs."""
    data = _run_client_command(
        json_output,
        lambda c: c.get_filter_metadata_options(),
        emit_output=False,
    )
    if not _state.get("json", False):
        for key in ("teams", "tiers", "versions", "labels"):
            values = data.get(key) or []
            typer.echo(f"{key}: {', '.join(values) if values else '(none)'}")


# -- Chat ---------------------------------------------------------------------


#: Chat history statuses that end the wait instead of being retried: unauthorized,
#: forbidden and a job that is gone are answers, not hiccups.
_CHAT_FATAL_STATUSES = frozenset({401, 403, 404})

#: How long the CLI waits for a chat to become ready, or for a reply. Derived
#: from clone headroom for a 17-repository workspace plus
#: ``CHAT_INDEX_DEADLINE_SECONDS + graft.graph_build_timeout_seconds()`` plus session creation.
#: It was 120 s per command before preparation moved off the request.
CHAT_WAIT_SECONDS = 600


def _echo_chat_start(data: dict[str, Any], label: str, *, started: bool) -> None:
    """Report the terminal payload of a chat start."""
    logging.getLogger(__name__).info("%s init completed: started=%s", label, started)
    if data.get("error"):
        typer.echo(f"{label} failed: {data['error']}", err=True)
        return
    if started:
        typer.echo("Ready: True")
        typer.echo(
            f"{label} started ({data.get('ai_provider')} / {data.get('ai_model')}). "
            "You can now send messages."
        )
    else:
        typer.echo(f"{label} not started (no active session).")


def _await_chat(
    fetch: Callable[[], dict[str, Any]],
    predicate: Callable[[dict[str, Any]], dict[str, Any] | None],
    *,
    budget: int,
    timeout_message: str,
) -> dict[str, Any] | None:
    """Poll chat history until ``predicate`` returns a terminal payload.

    One waiter for ``chat init``, ``chat send`` and ``admin-chat send``: they
    differ only in what "terminal" means and how long they may wait.
    """
    import time

    for _ in range(budget):
        time.sleep(1)
        try:
            history = fetch()
        except RootCozError as exc:
            if exc.status_code in _CHAT_FATAL_STATUSES:
                # A revoked grant or a deleted job does not heal by waiting, and
                # a timeout sentence would name the wrong cause.
                _handle_error(exc)
            continue
        payload = predicate(history)
        if payload is not None:
            return payload
    # stderr: ``chat init --json`` still prints a JSON document on stdout.
    typer.echo(timeout_message, err=True)
    return None


def _last_page(
    fetch: Callable[[int], dict[str, Any]], history: dict[str, Any]
) -> dict[str, Any]:
    """The last 200 messages, so a long conversation still shows the newest row."""
    total = history.get("total", 0)
    return fetch(max(total - 200, 0)) if total > 200 else history


def _init_terminal(history: dict[str, Any]) -> dict[str, Any] | None:
    """``preparing is None`` **and** a session, or a failed row, or keep waiting."""
    if history.get("preparing"):
        return None
    session = history.get("active_session")
    if session:
        return {"ready": True, "error": None}
    failed = [
        m
        for m in history.get("messages", [])
        if m.get("role") == "assistant" and m.get("status") == "failed"
    ]
    if failed:
        return {"ready": False, "error": failed[-1].get("content", "")}
    return None


def _reply_terminal(
    user_msg_id: int | None,
    *,
    assistant_msg_id: int | None = None,
) -> Callable[[dict[str, Any]], dict[str, Any] | None]:
    """The assistant row for this turn that stopped being pending."""

    def predicate(history: dict[str, Any]) -> dict[str, Any] | None:
        messages = history.get("messages", [])
        if assistant_msg_id is not None:
            for message in reversed(messages):
                if (
                    message.get("role") == "assistant"
                    and message.get("id") == assistant_msg_id
                ):
                    if message.get("status") in ("completed", "failed"):
                        return message
                    return None
            return None
        for message in reversed(messages):
            if (
                message.get("role") == "assistant"
                and user_msg_id
                and message.get("id", 0) > user_msg_id
            ):
                if message.get("status") in ("completed", "failed"):
                    return message
                return None
        return None

    return predicate


def _echo_chat_reply(message: dict[str, Any]) -> None:
    if message.get("status") == "failed":
        typer.echo(f"\nError: {message.get('content', '')}", err=True)
    else:
        typer.echo(f"\n{message.get('content', '')}")


def _echo_turn_warning(
    fetch: Callable[[int], dict[str, Any]], reply: dict[str, Any]
) -> None:
    """Print the server notice the reply's turn added under the answer.

    A turn the server accepted with a recorded error keeps its whole answer and
    gains one ``system`` row, written just after the answer row completes; a
    reader who sees only the answer would read a partial reply as finished.

    The rows that matter are the newest ones, so the read takes the last page —
    on a long transcript the notice is nowhere near the first page.
    """
    reply_id = reply.get("id", 0)
    try:
        history = _last_page(fetch, fetch(0))
    except RootCozError:
        # The answer is already on screen: a failed page read must not undo it.
        logging.getLogger(__name__).debug("turn warning lookup failed", exc_info=True)
        return
    for message in history.get("messages", []):
        if message.get("role") == "system" and message.get("id", 0) > reply_id:
            typer.echo(f"\nNote: {message.get('content', '')}")


@chat_app.command("init")
def chat_init(
    job_id: str = typer.Argument(help="Job ID to initialize chat for."),
    ai_provider: str = typer.Option(..., "--provider", "-p", help="AI provider."),
    ai_model: str = typer.Option(..., "--model", "-m", help="AI model."),
    thinking_level: str = typer.Option(
        "",
        "--thinking-level",
        help="Thinking level (off, minimal, low, medium, high, xhigh, max).",
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Start chat with an explicit model, and wait for it to be ready."""
    thinking_level = _parse_cli_thinking_level(thinking_level)
    _run_client_command(
        json_output,
        lambda c: (
            c.init_chat(job_id, ai_provider, ai_model, thinking_level=thinking_level)
            if thinking_level
            else c.init_chat(job_id, ai_provider, ai_model)
        ),
        emit_output=False,
        quiet=True,
    )
    # The POST answers 202: the workspace is prepared in the background and
    # "ready" means no preparation is running *and* a session exists — a re-used
    # session keeps its row while a second Start still clones for minutes.
    client = _get_client()
    payload = _await_chat(
        lambda: _last_page(
            lambda offset: client.get_chat_history(job_id, offset=offset),
            client.get_chat_history(job_id),
        ),
        _init_terminal,
        budget=CHAT_WAIT_SECONDS,
        timeout_message=(
            "Timed out waiting for the chat to become ready. "
            "Use 'rootcoz chat history' to check later."
        ),
    ) or {
        "ready": False,
        "error": None,
    }
    payload = {"ai_provider": ai_provider, "ai_model": ai_model, **payload}
    if _state.get("json", False):
        print_output(payload, columns=[], as_json=True)
    else:
        _echo_chat_start(payload, "Chat", started=bool(payload["ready"]))
    if not payload["ready"]:
        # A reported failure and a spent budget both mean no chat was started,
        # and a script chaining `chat init && chat send` must stop here.
        raise typer.Exit(code=1)


@chat_app.command("history")
def chat_history(
    job_id: str = typer.Argument(help="Job ID to get chat history for."),
    limit: int = typer.Option(200, "--limit", "-l", help="Maximum messages to return."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show chat history for an analyzed job."""
    data = _run_client_command(
        json_output,
        lambda c: c.get_chat_history(job_id, limit=limit),
        emit_output=False,
    )
    if not _state.get("json", False):
        messages = data.get("messages", [])
        if not messages:
            typer.echo("No chat messages.")
            return
        for msg in messages:
            role = msg.get("role", "unknown").upper()
            ts = msg.get("created_at", "")
            content = msg.get("content", "")
            header = f"[{role}]"
            if ts:
                header += f" {ts}"
            typer.echo(header)
            typer.echo(content)
            typer.echo("")


@chat_app.command("send")
def chat_send(
    job_id: str = typer.Argument(help="Job ID to chat about."),
    message: str = typer.Argument(help="Message to send."),
    ai_provider: str = typer.Option("", "--provider", "-p", help="AI provider."),
    ai_model: str = typer.Option("", "--model", "-m", help="AI model."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Send a chat message and queue AI processing."""

    data = _run_client_command(
        json_output,
        lambda c: c.send_chat_message(
            job_id,
            message,
            ai_provider=ai_provider,
            ai_model=ai_model,
        ),
        emit_output=False,
    )
    if not _state.get("json", False):
        user_msg_id = data.get("user_message", {}).get("id")
        typer.echo("Message queued. Waiting for AI response...")
        client = _get_client()
        reply = _await_chat(
            lambda: _last_page(
                lambda offset: client.get_chat_history(job_id, offset=offset),
                client.get_chat_history(job_id),
            ),
            _reply_terminal(user_msg_id),
            budget=CHAT_WAIT_SECONDS,
            timeout_message=(
                "\nTimed out waiting for response. "
                "Use 'rootcoz chat history' to check later."
            ),
        )
        if reply is not None:
            _echo_chat_reply(reply)
            # shortcut: reads the newest page once, so a notice written after
            # that read can be missed; upgrade to a short retry if a warned turn
            # ever prints without its notice.
            _echo_turn_warning(
                lambda offset: client.get_chat_history(job_id, offset=offset), reply
            )


@chat_app.command("abort")
def chat_abort(
    job_id: str = typer.Argument(help="Job ID to abort chat for."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Abort the currently processing chat message."""
    data = _run_client_command(
        json_output,
        lambda c: c.abort_chat(job_id),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Aborted {data.get('aborted', 0)} pending message(s)")


@chat_app.command("clear")
def chat_clear(
    job_id: str = typer.Argument(help="Job ID to clear chat for."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Clear chat history for an analyzed job."""
    data = _run_client_command(
        json_output,
        lambda c: c.clear_chat(job_id),
        emit_output=False,
    )
    if not _state.get("json", False):
        deleted = data.get("deleted", 0)
        typer.echo(f"Deleted {deleted} message(s) for job {job_id}.")


@chat_app.command("close")
def chat_close(
    job_id: str = typer.Argument(help="Job ID to close chat for."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Signal that you left the chat page."""
    _run_client_command(
        json_output,
        lambda c: c.close_chat(job_id),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Chat closed for job {job_id}.")


# -- Admin Chat ---------------------------------------------------------------

admin_chat_app = typer.Typer(help="Admin server-wide chat.", no_args_is_help=True)
app.add_typer(admin_chat_app, name="admin-chat")


@admin_chat_app.command("init")
def admin_chat_init(
    ai_provider: str = typer.Option(..., "--provider", "-p"),
    ai_model: str = typer.Option(..., "--model", "-m"),
    thinking_level: str = typer.Option(
        "",
        "--thinking-level",
        help="Thinking level (off, minimal, low, medium, high, xhigh, max).",
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Start an admin chat explicitly."""
    thinking_level = _parse_cli_thinking_level(thinking_level)
    data = _run_client_command(
        json_output,
        lambda c: (
            c.init_admin_chat(ai_provider, ai_model, thinking_level=thinking_level)
            if thinking_level
            else c.init_admin_chat(ai_provider, ai_model)
        ),
        emit_output=False,
    )
    if not _state.get("json", False):
        _echo_chat_start(
            data,
            "Admin chat",
            started=bool(data.get("session_id")) and bool(data.get("ready")),
        )


@admin_chat_app.command("send")
def admin_chat_send(
    message: str = typer.Argument(help="Message to send."),
    ai_provider: str = typer.Option("", "--provider", "-p", help="AI provider."),
    ai_model: str = typer.Option("", "--model", "-m", help="AI model."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Send a message to the admin server chat."""

    client = _get_client()
    data = _run_client_command(
        json_output,
        lambda c: c.send_admin_chat_message(
            message,
            ai_provider=ai_provider,
            ai_model=ai_model,
        ),
        emit_output=False,
    )
    if not _state.get("json", False):
        user_msg_id = data.get("user_message", {}).get("id")
        typer.echo("Message queued. Waiting for AI response...")
        # Admin chat has no preparation to wait for, so its budget stays at 120 s.
        reply = _await_chat(
            lambda: _last_page(
                lambda offset: client.get_admin_chat_history(offset=offset),
                client.get_admin_chat_history(),
            ),
            _reply_terminal(user_msg_id),
            budget=120,
            timeout_message=(
                "\nTimed out waiting for response. "
                "Use 'rootcoz admin-chat history' to check later."
            ),
        )
        if reply is not None:
            _echo_chat_reply(reply)
            # shortcut: one newest-page read, as in ``chat send``.
            _echo_turn_warning(
                lambda offset: client.get_admin_chat_history(offset=offset), reply
            )


@admin_chat_app.command("history")
def admin_chat_history(
    limit: int = typer.Option(200, "--limit", "-l", help="Maximum messages to return."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show admin chat history."""
    data = _run_client_command(
        json_output,
        lambda c: c.get_admin_chat_history(limit=limit),
        emit_output=False,
    )
    if not _state.get("json", False):
        messages = data.get("messages", [])
        if not messages:
            typer.echo("No admin chat history.")
            return
        for msg in messages:
            role = msg.get("role", "unknown").upper()
            ts = msg.get("created_at", "")
            content = msg.get("content", "")
            status = msg.get("status", "")
            header = f"[{role}]"
            if status == "failed":
                header = "[ASSISTANT (failed)]"
            if ts:
                header += f" {ts}"
            typer.echo(header)
            typer.echo(content)
            typer.echo("")


@admin_chat_app.command("clear")
def admin_chat_clear(
    json_output: bool = _JSON_OPTION,
) -> None:
    """Clear admin chat history."""
    data = _run_client_command(
        json_output,
        lambda c: c.clear_admin_chat(),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Cleared {data.get('deleted', 0)} messages.")


@admin_chat_app.command("save-artifact")
def admin_chat_save_artifact(
    html_file: Path = _HTML_FILE_ARGUMENT,
    filename: str = typer.Option(
        "",
        "--filename",
        "-f",
        help="Artifact filename. Defaults to the input file name.",
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Save an HTML file as an admin chat report artifact."""
    if not html_file.is_file():
        typer.echo(f"Error: File not found: {html_file}", err=True)
        raise typer.Exit(1)

    try:
        html_content = html_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        typer.echo(f"Error: Cannot read {html_file}: {exc}", err=True)
        raise typer.Exit(1) from None

    artifact_filename = filename or html_file.name

    data = _run_client_command(
        json_output,
        lambda c: c.save_admin_chat_artifact(html_content, artifact_filename),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Artifact saved: {data.get('download_url', '')}")
        typer.echo(f"Filename: {data.get('filename', '')}")


@admin_chat_app.command("download-artifact")
def admin_chat_download_artifact(
    artifact_id: str = typer.Argument(help="Artifact UUID to download."),
    output: str = typer.Option(
        "", "--output", "-o", help="Output file path. Defaults to report-<id>.html."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Download an admin chat report artifact."""
    _set_json(json_output)
    client = _get_client()
    try:
        content = client.download_admin_chat_artifact(artifact_id)
    except RootCozError as err:
        _handle_error(err)

    out_path = Path(output) if output else Path(f"report-{artifact_id[:8]}.html")
    out_path.write_bytes(content)
    if _state.get("json", False):
        print_output(
            {"path": str(out_path), "size": len(content)}, columns=[], as_json=True
        )
    else:
        typer.echo(f"Downloaded to {out_path} ({len(content)} bytes)")


# -- Admin Support Chat (#752) ------------------------------------------------

admin_support_chat_app = typer.Typer(
    help="Admin Support Chat assistant.", no_args_is_help=True
)
admin_app.add_typer(admin_support_chat_app, name="support-chat")


@admin_support_chat_app.command("config")
def admin_support_chat_config(
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show Support Chat server configuration."""
    data = _run_client_command(
        json_output,
        lambda c: c.get_support_chat_config(),
        emit_output=False,
    )
    if not _state.get("json", False):
        mode = "Read / Write" if data.get("allow_writes") else "Read-only"
        typer.echo(f"Enabled:      {data.get('enabled', False)}")
        typer.echo(f"Configured:   {data.get('configured', False)}")
        typer.echo(f"Provider:     {data.get('provider') or '(unset)'}")
        typer.echo(f"Model:        {data.get('model') or '(unset)'}")
        typer.echo(f"Mode:         {mode}")


@admin_support_chat_app.command("init")
def admin_support_chat_init(
    json_output: bool = _JSON_OPTION,
) -> None:
    """Initialize a Support Chat session using Server Settings."""
    data = _run_client_command(
        json_output,
        lambda c: c.init_support_chat(),
        emit_output=False,
    )
    if not _state.get("json", False):
        _echo_chat_start(
            data,
            "Support chat",
            started=bool(data.get("session_id")) and bool(data.get("ready")),
        )


@admin_support_chat_app.command("send")
def admin_support_chat_send(
    message: str = typer.Argument(help="Message to send."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Send a message to Support Chat and wait for the reply."""
    client = _get_client()
    data = _run_client_command(
        json_output,
        lambda c: c.send_support_chat_message(message),
        emit_output=False,
    )
    if not _state.get("json", False):
        user_msg_id = data.get("user_message", {}).get("id")
        assistant_msg_id = data.get("assistant_message_id")
        typer.echo("Message queued. Waiting for AI response...")
        reply = _await_chat(
            lambda: _last_page(
                lambda offset: client.get_support_chat_history(offset=offset),
                client.get_support_chat_history(),
            ),
            _reply_terminal(user_msg_id, assistant_msg_id=assistant_msg_id),
            budget=120,
            timeout_message=(
                "\nTimed out waiting for response. "
                "Use 'rootcoz admin support-chat history' to check later."
            ),
        )
        if reply is not None:
            _echo_chat_reply(reply)
            _echo_turn_warning(
                lambda offset: client.get_support_chat_history(offset=offset), reply
            )


@admin_support_chat_app.command("history")
def admin_support_chat_history(
    limit: int = typer.Option(200, "--limit", "-l", help="Maximum messages to return."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show Support Chat history."""
    data = _run_client_command(
        json_output,
        lambda c: c.get_support_chat_history(limit=limit),
        emit_output=False,
    )
    if not _state.get("json", False):
        messages = data.get("messages", [])
        if not messages:
            typer.echo("No Support Chat history.")
            return
        for msg in messages:
            role = msg.get("role", "unknown").upper()
            ts = msg.get("created_at", "")
            content = msg.get("content", "")
            status = msg.get("status", "")
            header = f"[{role}]"
            if status == "failed":
                header = "[ASSISTANT (failed)]"
            if ts:
                header += f" {ts}"
            typer.echo(header)
            typer.echo(content)
            typer.echo("")


@admin_support_chat_app.command("abort")
def admin_support_chat_abort(
    json_output: bool = _JSON_OPTION,
) -> None:
    """Abort the active Support Chat turn."""
    data = _run_client_command(
        json_output,
        lambda c: c.abort_support_chat(),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Aborted {data.get('aborted', 0)} turn(s).")


@admin_support_chat_app.command("clear")
def admin_support_chat_clear(
    json_output: bool = _JSON_OPTION,
) -> None:
    """Clear Support Chat history and proposals."""
    data = _run_client_command(
        json_output,
        lambda c: c.clear_support_chat(),
        emit_output=False,
    )
    if not _state.get("json", False):
        typer.echo(f"Cleared {data.get('deleted', 0)} messages.")


@admin_support_chat_app.command("proposals")
def admin_support_chat_proposals(
    session_version: str = typer.Option(
        "", "--session-version", help="Filter proposals by session version."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """List Support Chat setting proposals."""
    data = _run_client_command(
        json_output,
        lambda c: c.list_support_chat_proposals(session_version=session_version),
        emit_output=False,
    )
    if not _state.get("json", False):
        proposals = data.get("proposals", [])
        if not proposals:
            typer.echo("No Support Chat proposals.")
            return
        for p in proposals:
            change = (
                "reset to env/default"
                if p.get("action") == "reset"
                else f"{p.get('current_value', '')!r} -> {p.get('proposed_value', '')!r}"
            )
            typer.echo(
                f"{p.get('id')}  [{p.get('status')}]  {p.get('setting_key')}: {change}"
            )


@admin_support_chat_app.command("apply")
def admin_support_chat_apply(
    proposal_id: str = typer.Argument(help="Proposal UUID to apply."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Apply a pending Support Chat setting proposal."""
    data = _run_client_command(
        json_output,
        lambda c: c.apply_support_chat_proposal(proposal_id),
        emit_output=False,
    )
    if not _state.get("json", False):
        proposal = data.get("proposal", {})
        typer.echo(
            f"Applied proposal {proposal.get('id', proposal_id)} "
            f"({proposal.get('action', '')} {proposal.get('setting_key', '')})."
        )
        for warning in data.get("warnings") or []:
            typer.echo(f"Warning: {warning}")


@admin_support_chat_app.command("cancel")
def admin_support_chat_cancel(
    proposal_id: str = typer.Argument(help="Proposal UUID to cancel."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Cancel a pending Support Chat setting proposal."""
    data = _run_client_command(
        json_output,
        lambda c: c.cancel_support_chat_proposal(proposal_id),
        emit_output=False,
    )
    if not _state.get("json", False):
        proposal = data.get("proposal", {})
        typer.echo(
            f"Cancelled proposal {proposal.get('id', proposal_id)} "
            f"({proposal.get('setting_key', '')})."
        )


# -- Reports ------------------------------------------------------------------

_REPORT_TEAM_OPTION = typer.Option("", "--team", help="Filter by team.")
_REPORT_TIER_OPTION = typer.Option("", "--tier", help="Filter by tier.")
_REPORT_VERSION_OPTION = typer.Option("", "--version", help="Filter by version.")
_REPORT_FROM_OPTION = typer.Option(
    "", "--from", "--date-from", help="From date (YYYY-MM-DD)."
)
_REPORT_TO_OPTION = typer.Option("", "--to", "--date-to", help="To date (YYYY-MM-DD).")
_REPORT_STATUS_OPTION = typer.Option("", "--status", help="Filter by job status.")
_REPORT_TAGS_OPTION = typer.Option("", "--tags", help="Comma-separated tags filter.")
_REPORT_EXCLUDE_TAGS_OPTION = typer.Option(
    "", "--exclude-tags", help="Comma-separated tags to exclude."
)
_REPORT_REVIEW_STATUS_OPTION = typer.Option(
    "",
    "--review-status",
    help=_REVIEW_STATUS_HELP,
)
_REPORT_SUBMITTED_BY_OPTION = typer.Option(
    [], "--submitted-by", help="Filter by submitter (can repeat, substring match)."
)
_REPORT_ANALYSIS_STATE_OPTION = typer.Option(
    "", "--analysis-state", help="Filter: submitted, analyzed."
)
_REPORT_TEST_RESULT_OPTION = typer.Option(
    "",
    "--test-result",
    help="Filter: has_failures, passed (completed only), no_failures (completed only).",
)
_REPORT_TEST_NAME_OPTION = typer.Option(
    "",
    "--test-name",
    help="Keep only jobs with a failing test whose name matches this text.",
)
_REPORT_TEST_NAME_MODE_OPTION = typer.Option(
    "contains",
    "--test-name-mode",
    help="How --test-name matches: " + ", ".join(TEST_NAME_MODES) + ".",
)


@reports_app.command("totals")
def reports_totals(
    team: str = _REPORT_TEAM_OPTION,
    tier: str = _REPORT_TIER_OPTION,
    version: str = _REPORT_VERSION_OPTION,
    date_from: str = _REPORT_FROM_OPTION,
    date_to: str = _REPORT_TO_OPTION,
    status: str = _REPORT_STATUS_OPTION,
    tags: str = _REPORT_TAGS_OPTION,
    exclude_tags: str = _REPORT_EXCLUDE_TAGS_OPTION,
    review_status: str = _REPORT_REVIEW_STATUS_OPTION,
    submitted_by: list[str] = _REPORT_SUBMITTED_BY_OPTION,
    analysis_state: str = _REPORT_ANALYSIS_STATE_OPTION,
    test_result: str = _REPORT_TEST_RESULT_OPTION,
    test_name: str = _REPORT_TEST_NAME_OPTION,
    test_name_mode: str = _REPORT_TEST_NAME_MODE_OPTION,
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show aggregate totals: jobs, failures, reviewed."""
    _set_json(json_output)
    tag_list = _split_csv(tags) if tags else None
    exclude_tag_list = _split_csv(exclude_tags) if exclude_tags else None
    client = _get_client()
    try:
        data = client.report_totals(
            team=team,
            tier=tier,
            version=version,
            date_from=date_from,
            date_to=date_to,
            status=status,
            tags=tag_list,
            exclude_tags=exclude_tag_list,
            review_status=review_status,
            submitted_by=submitted_by or None,
            analysis_state=analysis_state,
            test_result=test_result,
            test_name=test_name,
            test_name_mode=test_name_mode,
        )
    except RootCozError as err:
        _handle_error(err)
        return

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        typer.echo(
            f"Total jobs: {data['total_jobs']}  "
            f"Failures: {data['total_failures']}  "
            f"Reviewed: {data['total_reviewed']}"
        )
        if data.get("jobs"):
            print_output(
                data["jobs"],
                columns=[
                    "job_name",
                    "build_number",
                    "failure_count",
                    "passed_count",
                    "reviewed_count",
                    "created_at",
                ],
                labels={
                    "build_number": "BUILD",
                    "failure_count": "FAILURES",
                    "passed_count": "PASSED",
                    "reviewed_count": "REVIEWED",
                },
                as_json=False,
            )


@reports_app.command("overrides")
def reports_overrides(
    team: str = _REPORT_TEAM_OPTION,
    tier: str = _REPORT_TIER_OPTION,
    version: str = _REPORT_VERSION_OPTION,
    date_from: str = _REPORT_FROM_OPTION,
    date_to: str = _REPORT_TO_OPTION,
    status: str = _REPORT_STATUS_OPTION,
    tags: str = _REPORT_TAGS_OPTION,
    exclude_tags: str = _REPORT_EXCLUDE_TAGS_OPTION,
    review_status: str = _REPORT_REVIEW_STATUS_OPTION,
    submitted_by: list[str] = _REPORT_SUBMITTED_BY_OPTION,
    analysis_state: str = _REPORT_ANALYSIS_STATE_OPTION,
    test_result: str = _REPORT_TEST_RESULT_OPTION,
    test_name: str = _REPORT_TEST_NAME_OPTION,
    test_name_mode: str = _REPORT_TEST_NAME_MODE_OPTION,
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show classification overrides grouped by from->to."""
    _set_json(json_output)
    tag_list = _split_csv(tags) if tags else None
    exclude_tag_list = _split_csv(exclude_tags) if exclude_tags else None
    client = _get_client()
    try:
        data = client.report_classification_overrides(
            team=team,
            tier=tier,
            version=version,
            date_from=date_from,
            date_to=date_to,
            status=status,
            tags=tag_list,
            exclude_tags=exclude_tag_list,
            review_status=review_status,
            submitted_by=submitted_by or None,
            analysis_state=analysis_state,
            test_result=test_result,
            test_name=test_name,
            test_name_mode=test_name_mode,
        )
    except RootCozError as err:
        _handle_error(err)
        return

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        has_breakdown = "human_reviewed" in data or "reviewed_groups" in data
        total_suffix = " (by override date)" if has_breakdown else ""
        typer.echo(f"Total overrides: {data['total']}{total_suffix}")
        if "human_reviewed" in data:
            human_reviewed = data["human_reviewed"]
            auto_reviewed = data.get("auto_reviewed", 0)
            total_reviewed = data.get("total_reviewed", human_reviewed + auto_reviewed)
            human_acc = data.get("human_ai_accuracy_pct", 0)
            typer.echo(
                f"Human reviewed (by review date): {human_reviewed} "
                f"(auto-reviewed: {auto_reviewed}, total reviewed: {total_reviewed})"
            )
            typer.echo(f"Human AI accuracy: {human_acc}%")
        if "reviewed_groups" in data:
            reviewed_groups = data["reviewed_groups"]
            overridden_groups = data.get("overridden_groups", 0)
            group_correct = max(reviewed_groups - overridden_groups, 0)
            group_acc = data.get("group_accuracy_pct", 0)
            typer.echo(
                f"Error-group accuracy (by review date): {group_acc}% "
                f"({group_correct}/{reviewed_groups} groups correct, "
                f"{overridden_groups} overridden)"
            )
        for g in data.get("groups", []):
            typer.echo(f"  {g['from']} \u2192 {g['to']}: {g['count']}")
        if data.get("details"):
            print_output(
                data["details"],
                columns=[
                    "test_name",
                    "job_name",
                    "from_classification",
                    "to_classification",
                    "overridden_by",
                    "overridden_at",
                ],
                labels={
                    "from_classification": "FROM",
                    "to_classification": "TO",
                    "overridden_by": "BY",
                    "overridden_at": "DATE",
                },
                as_json=False,
            )


@reports_app.command("issues")
def reports_issues(
    team: str = _REPORT_TEAM_OPTION,
    tier: str = _REPORT_TIER_OPTION,
    version: str = _REPORT_VERSION_OPTION,
    date_from: str = _REPORT_FROM_OPTION,
    date_to: str = _REPORT_TO_OPTION,
    status: str = _REPORT_STATUS_OPTION,
    tags: str = _REPORT_TAGS_OPTION,
    exclude_tags: str = _REPORT_EXCLUDE_TAGS_OPTION,
    review_status: str = _REPORT_REVIEW_STATUS_OPTION,
    submitted_by: list[str] = _REPORT_SUBMITTED_BY_OPTION,
    analysis_state: str = _REPORT_ANALYSIS_STATE_OPTION,
    test_result: str = _REPORT_TEST_RESULT_OPTION,
    test_name: str = _REPORT_TEST_NAME_OPTION,
    test_name_mode: str = _REPORT_TEST_NAME_MODE_OPTION,
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show GitHub/Jira issues created from analyses."""
    _set_json(json_output)
    tag_list = _split_csv(tags) if tags else None
    exclude_tag_list = _split_csv(exclude_tags) if exclude_tags else None
    client = _get_client()
    try:
        data = client.report_issues_created(
            team=team,
            tier=tier,
            version=version,
            date_from=date_from,
            date_to=date_to,
            status=status,
            tags=tag_list,
            exclude_tags=exclude_tag_list,
            review_status=review_status,
            submitted_by=submitted_by or None,
            analysis_state=analysis_state,
            test_result=test_result,
            test_name=test_name,
            test_name_mode=test_name_mode,
        )
    except RootCozError as err:
        _handle_error(err)
        return

    if _state.get("json", False):
        print_output(data, columns=[], as_json=True)
    else:
        typer.echo(f"Total issues created: {data['total']}")
        if data.get("issues"):
            print_output(
                data["issues"],
                columns=["issue_type", "title", "job_name", "created_by", "created_at"],
                labels={"issue_type": "TYPE", "created_by": "BY", "created_at": "DATE"},
                as_json=False,
            )


# -- Config -------------------------------------------------------------------


@config_app.callback(invoke_without_command=True)
def config_callback(ctx: typer.Context) -> None:
    """Manage rootcoz configuration."""
    if ctx.invoked_subcommand is None:
        ctx.invoke(config_show)


@config_app.command("show")
def config_show() -> None:
    """Show current configuration."""
    config = load_config()
    if not config:
        typer.echo(f"No config file found at {CONFIG_FILE}")
        typer.echo(
            "\nCreate one with:\n"
            f"  mkdir -p {CONFIG_FILE.parent}\n"
            f"  cat > {CONFIG_FILE} << 'EOF'\n"
            "  [default]\n"
            '  server = "dev"\n\n'
            "  [servers.dev]\n"
            '  url = "http://localhost:8000"\n'
            '  username = "myuser"\n'
            "  EOF"
        )
        return

    default_name = get_default_server_name(config)
    typer.echo(f"Config file: {CONFIG_FILE}")
    typer.echo(f"Default server: {default_name or '(not set)'}")
    servers = list_servers(config)
    if servers:
        typer.echo(f"\nServers ({len(servers)}):")
        for name, cfg in servers.items():
            marker = " *" if name == default_name else ""
            ssl_note = " (no-verify-ssl)" if cfg.no_verify_ssl else ""
            user_note = f" user={cfg.username}" if cfg.username else ""
            typer.echo(f"  {name}{marker}: {cfg.url}{user_note}{ssl_note}")


@config_app.command("completion")
def config_completion(
    shell: str = typer.Argument("zsh", help="Shell type: bash or zsh"),
) -> None:
    """Show shell completion setup instructions."""
    if shell not in ("zsh", "bash"):
        typer.echo(f"Unsupported shell: {shell}. Use 'bash' or 'zsh'.")
        raise typer.Exit(1)

    rc_file = "~/.zshrc" if shell == "zsh" else "~/.bashrc"
    typer.echo(f"# Add to {rc_file}:")
    typer.echo("if command -v rootcoz &> /dev/null; then")
    typer.echo(f'  eval "$(rootcoz --show-completion {shell})"')
    typer.echo("fi")


@config_app.command("servers")
def config_servers(
    json_output: bool = _JSON_OPTION,
) -> None:
    """List configured servers."""
    _set_json(json_output)
    config = load_config()
    servers = list_servers(config)
    default_name = get_default_server_name(config)

    if _state.get("json", False):
        out: dict[str, Any] = {}
        for name, cfg in servers.items():
            out[name] = {
                "url": cfg.url,
                "username": cfg.username,
                "no_verify_ssl": cfg.no_verify_ssl,
                "default": name == default_name,
            }
        print_output(out, columns=[], as_json=True)
    else:
        if not servers:
            typer.echo("No servers configured.")
            return
        rows = []
        for name, cfg in servers.items():
            rows.append(
                {
                    "name": name,
                    "url": cfg.url,
                    "username": cfg.username or "",
                    "no_verify_ssl": str(cfg.no_verify_ssl),
                    "default": "*" if name == default_name else "",
                }
            )
        print_output(
            rows,
            columns=["name", "url", "username", "no_verify_ssl", "default"],
            labels={"no_verify_ssl": "NO VERIFY SSL"},
            as_json=False,
        )


@config_app.command("defaults")
def config_defaults(
    json_output: bool = _JSON_OPTION,
) -> None:
    """Show server default settings (non-sensitive)."""
    data = _run_client_command(
        json_output,
        lambda c: c.get_default_server_settings(),
        emit_output=False,
    )
    if _state.get("json", False) or data is None:
        return
    # Human-readable display
    typer.echo("Server Analysis Defaults:")
    for key, value in data.items():
        if isinstance(value, list):
            if not value:
                typer.echo(f"  {key}: (none)")
            else:
                typer.echo(f"  {key}:")
                for item in value:
                    if isinstance(item, dict):
                        parts = [f"{k}={v}" for k, v in item.items()]
                        typer.echo(f"    - {', '.join(parts)}")
                    else:
                        typer.echo(f"    - {item}")
        else:
            typer.echo(f"  {key}: {value}")


# ─── Filter presets (config filter-presets) ─────────────────────────


@filter_presets_app.command("list")
def filter_presets_list(
    page: str = typer.Option(
        "dashboard", "--page", help="Preset page: dashboard or reports."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """List saved filter presets (yours + server) for a page."""
    if page not in FILTER_PRESET_PAGES:
        typer.echo("Page must be 'dashboard' or 'reports'.")
        raise typer.Exit(1)
    _run_client_command(
        json_output,
        lambda c: c.list_filter_presets(page),
        columns=["id", "name", "scope", "page", "created_at"],
        labels={"created_at": "CREATED"},
    )


@filter_presets_app.command("add")
def filter_presets_add(
    name: str = typer.Argument(..., help="Preset name (unique per page)."),
    page: str = typer.Option(
        "dashboard", "--page", help="Preset page: dashboard or reports."
    ),
    scope: str = typer.Option(
        "user", "--scope", help="Preset scope: user (personal) or server (operator+)."
    ),
    filters_json: str = typer.Argument(
        ..., help='Filters as JSON, e.g. \'{"team": ["storage"], "tier": ["2"]}\''
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Save a filter preset from a JSON filter object."""
    if page not in FILTER_PRESET_PAGES:
        typer.echo("Page must be 'dashboard' or 'reports'.")
        raise typer.Exit(1)
    if scope not in ("user", "server"):
        typer.echo("Scope must be 'user' or 'server'.")
        raise typer.Exit(1)
    try:
        filters = json_mod.loads(filters_json)
    except ValueError as exc:
        typer.echo(f"Invalid JSON filters: {exc}")
        raise typer.Exit(1) from exc
    if not isinstance(filters, dict):
        typer.echo("Filters must be a JSON object of key to string or list of strings.")
        raise typer.Exit(1)
    _run_client_command(
        json_output,
        lambda c: c.create_filter_preset(name, page, filters, scope),
        columns=["id", "name", "scope", "page"],
    )


@filter_presets_app.command("update")
def filter_presets_update(
    preset_id: int = typer.Argument(..., help="Preset ID."),
    name: str = typer.Option(None, "--name", help="New preset name."),
    filters_json: str = typer.Option(
        None, "--filters", help="Replacement filters as JSON object."
    ),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Rename a preset and/or replace its filters."""
    filters = None
    if filters_json is not None:
        try:
            filters = json_mod.loads(filters_json)
        except ValueError as exc:
            typer.echo(f"Invalid JSON filters: {exc}")
            raise typer.Exit(1) from exc
        if not isinstance(filters, dict):
            typer.echo(
                "Filters must be a JSON object of key to string or list of strings."
            )
            raise typer.Exit(1)
    if name is None and filters is None:
        typer.echo("Nothing to update — pass --name and/or --filters.")
        raise typer.Exit(1)
    _run_client_command(
        json_output,
        lambda c: c.update_filter_preset(preset_id, name, filters),
        columns=["id", "name", "scope", "page"],
    )


@filter_presets_app.command("delete")
def filter_presets_delete(
    preset_id: int = typer.Argument(..., help="Preset ID."),
    json_output: bool = _JSON_OPTION,
) -> None:
    """Delete a preset you own (personal) or any server preset (operator+)."""
    _set_json(json_output)
    _run_client_command(
        False,
        lambda c: c.delete_filter_preset(preset_id),
        quiet=True,
    )
    if _state.get("json", False):
        print_output({"deleted": preset_id}, columns=[], as_json=True)
    else:
        typer.echo(f"Preset {preset_id} deleted.")
