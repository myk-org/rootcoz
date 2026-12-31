"""Every anonymous route is on the documented allow-list, and vice versa (#197).

Sign-in has to work before a session exists, so the SSO surfaces are public by
design. That is exactly why the list is checked here: a route that becomes public
without being written down — or a documented public route that quietly stops being
public — is the drift this test exists to catch.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from rootcoz.main import AuthMiddleware, app
from tests.conftest import make_app_client

REPO_ROOT = Path(__file__).resolve().parents[1]
AUTH_RULES = (REPO_ROOT / "dev-docs" / "auth.md").read_text()
API_REFERENCE = (REPO_ROOT / "docs" / "api-reference.md").read_text()


def _app_paths() -> set[str]:
    """Every path the app serves, ignoring the SPA catch-all and static mounts."""
    paths = set()
    for route in app.routes:
        path = getattr(route, "path", "")
        if not path or path.startswith(("/assets", "/static")):
            continue
        if "{" in path and not path.startswith("/api/auth/sso/"):
            continue  # parametrised API routes are not auth surfaces
        paths.add(path)
    return paths


def _public(path: str) -> bool:
    """Whether the middleware treats this path as anonymous."""
    return AuthMiddleware._is_public_path(path)


def test_every_public_api_route_is_documented() -> None:
    """A public route an operator cannot find in the docs is a silent hole."""
    undocumented = sorted(
        path
        for path in _app_paths()
        if path.startswith("/api/") and _public(path) and path not in API_REFERENCE
    )
    assert not undocumented, (
        "these routes are anonymous (`_PUBLIC_PATHS` / shape match) but absent from "
        f"docs/api-reference.md: {undocumented}"
    )


def test_the_sso_surfaces_stay_public() -> None:
    """Sign-in cannot require a session, so these must not lose their exemption."""
    expected = [
        "/api/auth/sso/providers",
        "/api/auth/sso/ticket",
        "/api/auth/sso/create",
        "/api/auth/sso/link",
        "/api/auth/sso/device/start",
        "/api/auth/sso/device/poll",
        "/api/auth/sso/google/login",
        "/api/auth/sso/google/callback",
        # Keeps /login/device as return destination for signed-out CLI visitors.
        "/login/device",
    ]
    for path in expected:
        assert _public(path), f"{path} must stay public — it runs before a session"
    for doc_path in (
        "/api/auth/sso/providers",
        "/api/auth/sso/{provider}/login",
        "/api/auth/sso/ticket",
        "/api/auth/sso/create",
        "/api/auth/sso/link",
        "/api/auth/sso/device/start",
        "/api/auth/sso/device/poll",
        "/login/device",
    ):
        assert doc_path in AUTH_RULES, (
            f"{doc_path} is public but not named in dev-docs/auth.md"
        )


@pytest.fixture
def _public_client(temp_db_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    yield from make_app_client(
        temp_db_path,
        env_overrides={
            "PUBLIC_BASE_URL": "",
            "SSO_GOOGLE_CLIENT_ID": "",
            "SSO_GOOGLE_CLIENT_SECRET": "",
        },
    )


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/auth/sso/providers"),
        ("POST", "/api/auth/sso/ticket"),
        ("POST", "/api/auth/sso/device/start"),
        ("GET", "/api/auth/sso/google/login"),
        ("GET", "/api/auth/sso/google/callback"),
    ],
)
def test_a_public_sso_route_answers_without_a_session(
    _public_client, method: str, path: str
) -> None:
    """Exempted SSO routes reach their handlers anonymously (never rejected with 401)."""
    resp = _public_client.request(method, path, follow_redirects=False)
    assert resp.status_code != 401, f"{method} {path} unexpectedly required auth"


def test_the_device_approval_surfaces_stay_authenticated() -> None:
    """Approval acts on an account, so it must never be reachable anonymously."""
    for path in (
        "/api/auth/sso/device/approve",
        "/api/auth/sso/device/approve/lookup",
        "/api/user/identities",
        "/api/user/token-usage",
        "/api/results/job-1/greenwave-status",
    ):
        assert not _public(path), f"{path} must require a session"


def test_the_guide_docs_routes_stay_public_and_documented() -> None:
    """Versioned static docs under /guide stay public and named in the docs."""
    for path in (
        "/guide",
        "/guide/",
        "/guide/quickstart.html",
        "/guide/assets/style.css",
        "/guide/assets/search.js",
        "/guide/search-index.json",
        "/guide/llms.txt",
        "/guide/llms-full.txt",
    ):
        assert _public(path), f"{path} must stay public — static product docs"
    for path in (
        "/guide-private",
        "/guide/admin",
        "/guide/api/secret",
        "/guide/nested/page.html",
        "/guide/assets/nested/style.css",
        "/guide/assets/evil.txt",
        "/guide/.hidden",
    ):
        assert not _public(path), f"{path} must stay authenticated — not a doc shape"
    assert "`/guide`" in API_REFERENCE
    assert "`/guide/{path}`" in API_REFERENCE
    for doc in (
        "/guide",
        "/guide/<page>.html",
        "/guide/assets/<asset>",
        "/guide/search-index.json",
        "/guide/llms.txt",
        "/guide/llms-full.txt",
    ):
        assert doc in AUTH_RULES, f"{doc} must be named in dev-docs/auth.md"
