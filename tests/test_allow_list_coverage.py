"""Structural guard for ALLOWED_USERS enforcement (#299).

``ALLOWED_USERS`` is enforced per handler, which makes it forgettable: a
mutating handler that calls ``_require_reviewer`` but not
``_check_allow_list`` lets an off-list user write data. That is exactly the
gap this module locks down — the check itself lives in the handlers, and
this test fails when a new one is forgotten.
"""

import ast
import re
from pathlib import Path

import pytest

MAIN_PY = Path(__file__).resolve().parents[1] / "src" / "rootcoz" / "main.py"

# Mutating routes that do not create or modify stored data, and so are not
# gated by the allow list. Each is listed because it is a deliberate decision,
# not because it was overlooked. The list is exact: a blanket prefix rule was
# tried and removed, because it let any future ``/api/auth/*`` write escape
# the guard.
#
# - ``/api/auth/*``: authentication itself, which every user must reach
#   regardless of list membership. Login creates a session, logout deletes
#   one, and registration is separately gated by its own registration check
#   (an off-list user is rejected with a different 403 there).
# - ``/api/jira-projects``, ``/api/jira-security-levels``,
#   ``/api/validate-token``: POST used to carry a request body, but they only
#   read from Jira/GitHub and persist nothing.
# - ``/api/jobs/metadata/rules/preview``: evaluates rules without writing.
# - ``DELETE /api/user/ai-credentials/{provider}``: self-service revocation.
#   A user removed from the list must still be able to delete a key they
#   already stored, or removing them leaves a live credential they cannot
#   remove. Writing a key (``PUT``) is gated; deleting one is not.
ALLOW_LIST_EXEMPT_ROUTES = {
    ("POST", "/api/auth/login"),
    ("POST", "/api/auth/logout"),
    ("POST", "/api/auth/register"),
    # First-login choice screen (SSO): both are the tail of a login, before a
    # session exists, and both enforce the list themselves on the name they are
    # about to write (`create` on the chosen name, `link` on the proven username),
    # so they self-gate exactly like `register` does for its own name.
    ("POST", "/api/auth/sso/create"),
    ("POST", "/api/auth/sso/link"),
    # A POST for the same reason: the ticket is the credential, and the route
    # only reads what it stands for (no write, so no allow-list question).
    ("POST", "/api/auth/sso/ticket"),
    # CLI device flow (issue #197): both are authentication, and neither can
    # widen what the caller may do. `start` runs before any account is known and
    # writes only a device-code row that expires on its own; `approve` records
    # the *calling* account, so an off-list user can only approve their own —
    # already restricted — access, exactly like `login`.
    ("POST", "/api/auth/sso/device/start"),
    ("POST", "/api/auth/sso/device/approve"),
    # Poll is a POST so the live device code never lands in an access log; it
    # writes only a throttle timestamp and belongs to no account yet.
    ("POST", "/api/auth/sso/device/poll"),
    # POST for the same transport reason, and it only reads: the code lookup
    # that the approval page runs before it writes anything.
    ("POST", "/api/auth/sso/device/approve/lookup"),
    ("POST", "/api/jira-projects"),
    ("POST", "/api/jira-security-levels"),
    ("POST", "/api/validate-token"),
    ("POST", "/api/jobs/metadata/rules/preview"),
    ("DELETE", "/api/user/ai-credentials/{provider:path}"),
    # Public-by-shape SSO start route (no request.state populated by middleware);
    # the authoritative ALLOWED_USERS check runs in `_sso_finish_link` via
    # `_sso_link_allow_list_refused` when the callback writes the link.
    ("POST", "/api/auth/sso/{provider}/login"),
    # Internal Support Chat tool routes (#752): authenticate exclusively via the
    # ephemeral per-turn X-Rootcoz-Support-Token and enforce live admin status
    # via `_require_support_tool_context` -> `_ai_admin_role_current` (admins
    # always bypass ALLOWED_USERS, matching `_require_admin` routes).
    ("POST", "/api/internal/support-chat/models/refresh"),
    ("POST", "/api/internal/support-chat/test/{integration}"),
    ("POST", "/api/internal/support-chat/proposals/set"),
    ("POST", "/api/internal/support-chat/proposals/reset"),
}

MUTATING_METHODS = {"post", "put", "delete", "patch"}


def _module_functions(
    tree: ast.Module,
) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


_MAIN_TREE = ast.parse(MAIN_PY.read_text())
_MAIN_FUNCTIONS = _module_functions(_MAIN_TREE)


def _mutating_routes() -> list[tuple[str, str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """Return (verb, path, handler) for every mutating route in main.py."""
    routes: list[tuple[str, str, ast.FunctionDef | ast.AsyncFunctionDef]] = []
    for node in ast.walk(_MAIN_TREE):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
                continue
            verb = dec.func.attr.lower()
            if verb not in MUTATING_METHODS:
                continue
            # Accept both forms: @app.post("/x") and @app.post(path="/x").
            path = None
            for arg in dec.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    path = arg.value
                    break
            for kw in dec.keywords:
                if kw.arg == "path" and isinstance(kw.value, ast.Constant):
                    path = kw.value.value
            if path is None:
                raise AssertionError(
                    f"mutating route {verb.upper()} has no literal path; the "
                    f"guard cannot classify it: {node.name}"
                )
            routes.append((verb.upper(), path, node))
    return routes


def _calls(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    name: str,
    *,
    _seen: set[str] | None = None,
) -> bool:
    seen = _seen if _seen is not None else set()
    if func.name in seen:
        return False
    seen.add(func.name)
    for n in ast.walk(func):
        if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Name)):
            continue
        callee = n.func.id
        if callee == name:
            return True
        if (
            callee.startswith("_")
            and callee in _MAIN_FUNCTIONS
            and _calls(_MAIN_FUNCTIONS[callee], name, _seen=seen)
        ):
            return True
    return False


@pytest.mark.parametrize(
    "verb,path,handler", _mutating_routes(), ids=lambda v: str(v)[:60]
)
def test_mutating_route_enforces_allow_list_or_is_exempt(
    verb: str, path: str, handler: ast.FunctionDef
):
    """Every mutating route must gate on the allow list, or be a listed exemption.

    Admin-only handlers need no check: ``_require_admin`` already rejects a
    non-admin, and ``_check_allow_list`` bypasses admins. Every other route is
    matched against the exact exemption list.
    """
    if _calls(handler, "_require_admin") or _calls(
        handler, "_require_admin_db_backup_access"
    ):
        return
    if (verb, path) in ALLOW_LIST_EXEMPT_ROUTES:
        return
    assert _calls(handler, "_check_allow_list"), (
        f"{verb} {path} ({handler.name}) can modify data but does not call "
        f"_check_allow_list, so an off-list user can write. Call it, or add the "
        f"route to ALLOW_LIST_EXEMPT_ROUTES with a reason."
    )


def test_exemptions_are_all_real_routes():
    """An exemption that names a route which no longer exists hides a real gap."""
    actual = {(v, p) for v, p, _ in _mutating_routes()}
    assert ALLOW_LIST_EXEMPT_ROUTES <= actual, (
        f"stale exemptions: {ALLOW_LIST_EXEMPT_ROUTES - actual}"
    )


def test_handler_count_is_sane():
    """Guards against the parser silently finding nothing and passing vacuously."""
    assert len(_mutating_routes()) > 50, "route discovery broke; guard is vacuous"
    assert re.search(r'@app\.post\("/analyze"', MAIN_PY.read_text())
