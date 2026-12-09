"""Tests for versioned static documentation serving at /guide/ (#753)."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rootcoz import main as rootcoz_main
from rootcoz.config import clear_settings_cache

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = REPO_ROOT / "Dockerfile"


@pytest.fixture
def docs_site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Create a synthetic built docs site alongside an outside secret file."""
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("TOP_SECRET", encoding="utf-8")

    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "leak.html").write_text("LEAK", encoding="utf-8")

    site_dir = tmp_path / "docs-site"
    site_dir.mkdir()
    (site_dir / "index.html").write_text(
        "<!doctype html><title>RootCoz Docs</title><h1>RootCoz</h1>",
        encoding="utf-8",
    )
    (site_dir / "quickstart.html").write_text(
        "<!doctype html><h1>Quickstart</h1>",
        encoding="utf-8",
    )
    (site_dir / ".hidden.html").write_text("hidden page", encoding="utf-8")
    assets_dir = site_dir / "assets"
    assets_dir.mkdir()
    (assets_dir / "style.css").write_text("body { color: #111; }", encoding="utf-8")
    (assets_dir / ".secret").write_text("hidden asset", encoding="utf-8")
    (assets_dir / ".secret.css").write_text("hidden css", encoding="utf-8")
    (site_dir / "search-index.json").write_text('{"pages": []}', encoding="utf-8")
    (site_dir / "llms.txt").write_text("# RootCoz\n", encoding="utf-8")
    (site_dir / "llms-full.txt").write_text("# RootCoz Full\n", encoding="utf-8")
    (site_dir / ".hidden").write_text("hidden root", encoding="utf-8")

    nested_dir = site_dir / "nested"
    nested_dir.mkdir()
    (nested_dir / "index.html").write_text("<h1>Nested</h1>", encoding="utf-8")

    # Symlinks pointing outside docs_dir (file and directory)
    (site_dir / "escape.html").symlink_to(outside_file)
    (site_dir / "escape-dir").symlink_to(outside_dir)

    monkeypatch.setenv("ROOTCOZ_DOCS_SITE_DIR", str(site_dir))
    return site_dir, outside_file


@pytest.fixture
def anon_client() -> TestClient:
    """Unauthenticated TestClient against the rootcoz FastAPI app."""
    return TestClient(rootcoz_main.app)


def test_guide_bare_path_redirects_relative_307(
    anon_client: TestClient,
    docs_site: tuple[Path, Path],
) -> None:
    """GET /guide issues a relative 307 redirect to /guide/ without auth."""
    resp = anon_client.get("/guide", follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["location"] == "/guide/"


def test_guide_root_serves_index_html_unauthenticated(
    anon_client: TestClient,
    docs_site: tuple[Path, Path],
) -> None:
    """GET /guide/ serves index.html with hardening headers even when unauthenticated."""
    resp = anon_client.get("/guide/")
    assert resp.status_code == 200
    assert "RootCoz Docs" in resp.text
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("content-security-policy") == rootcoz_main._GUIDE_DOCS_CSP
    assert resp.headers.get("cache-control") == "no-cache"
    assert resp.headers.get("content-type", "").startswith("text/html")


@pytest.mark.parametrize(
    ("url_path", "expected_substring"),
    [
        ("/guide/quickstart.html", "Quickstart"),
        ("/guide/assets/style.css", "body { color: #111; }"),
        ("/guide/search-index.json", '{"pages": []}'),
        ("/guide/llms.txt", "# RootCoz"),
        ("/guide/llms-full.txt", "# RootCoz Full"),
    ],
)
def test_guide_serves_static_pages_and_assets(
    anon_client: TestClient,
    docs_site: tuple[Path, Path],
    url_path: str,
    expected_substring: str,
) -> None:
    """Flat *.html pages, assets, search index, and llms files serve with hardening headers."""
    resp = anon_client.get(url_path)
    assert resp.status_code == 200
    assert expected_substring in resp.text
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("content-security-policy") == rootcoz_main._GUIDE_DOCS_CSP
    assert resp.headers.get("cache-control") == "no-cache"


@pytest.mark.parametrize(
    "bad_path",
    [
        "../outside.txt",
        "nested/../../outside.txt",
        ".hidden",
        "assets/.secret",
        "assets\\style.css",
        "index.html\x00.txt",
        "/etc/passwd",
        "//index.html",
        "assets//style.css",
        "escape.html",
        "escape-dir/leak.html",
        "assets",
        "does-not-exist.html",
    ],
)
def test_resolve_guide_file_rejects_traversal_hidden_and_symlinks(
    docs_site: tuple[Path, Path],
    bad_path: str,
) -> None:
    """Path-jail helper refuses traversal, hidden files, backslashes, NULs, and symlinks."""
    site_dir, _ = docs_site
    assert rootcoz_main._resolve_guide_file(site_dir, bad_path) is None


@pytest.mark.parametrize(
    "url_path",
    [
        "/guide/admin",
        "/guide/api/secret",
        "/guide/nested/",
        "/guide/nested/index.html",
        "/guide/assets/nested/style.css",
        "/guide/assets/readme.txt",
        "/guide/.hidden",
    ],
)
def test_guide_non_doc_subpaths_require_auth(
    anon_client: TestClient,
    docs_site: tuple[Path, Path],
    url_path: str,
) -> None:
    """Anything under /guide/ that is not a static-doc shape stays behind auth (401)."""
    resp = anon_client.get(url_path, follow_redirects=False)
    assert resp.status_code == 401


@pytest.mark.parametrize(
    "url_path",
    [
        "/guide/escape.html",
        "/guide/.hidden.html",
        "/guide/assets/.secret.css",
        "/guide/does-not-exist.html",
    ],
)
def test_guide_http_rejects_public_shape_malicious_paths(
    anon_client: TestClient,
    docs_site: tuple[Path, Path],
    url_path: str,
) -> None:
    """Public-shape malicious paths (symlinks, dotfiles, missing) 404 without leaking."""
    resp = anon_client.get(url_path, follow_redirects=False)
    assert resp.status_code == 404
    assert "TOP_SECRET" not in resp.text
    assert "LEAK" not in resp.text


@pytest.mark.parametrize(
    "url_path",
    [
        "/guide/..%2foutside.txt",
        "/guide/nested/..%2f..%2foutside.txt",
        "/guide/%2e%2e/outside.txt",
        "/guide/.hidden",
        "/guide/assets/.secret",
        "/guide/assets%5cstyle.css",
        "/guide/escape-dir/leak.html",
    ],
)
def test_guide_http_rejects_traversal_smuggling_and_symlinks(
    anon_client: TestClient,
    docs_site: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    url_path: str,
) -> None:
    """Non-public-shape malicious paths 401 anonymously and stay 404 for admins.

    Defense-in-depth: even a valid ADMIN_KEY bearer cannot make _resolve_guide_file
    serve traversal, hidden, backslash, or symlink targets.
    """
    resp = anon_client.get(url_path, follow_redirects=False)
    assert resp.status_code == 401
    assert "TOP_SECRET" not in resp.text
    assert "LEAK" not in resp.text

    monkeypatch.setenv("ADMIN_KEY", "test-admin-key")  # pragma: allowlist secret
    clear_settings_cache()
    try:
        admin_client = TestClient(
            rootcoz_main.app,
            headers={"Authorization": "Bearer test-admin-key"},
        )
        resp = admin_client.get(url_path, follow_redirects=False)
        assert resp.status_code == 404
        assert "TOP_SECRET" not in resp.text
        assert "LEAK" not in resp.text
    finally:
        clear_settings_cache()


def test_guide_offloads_filesystem_lookup_to_thread(
    anon_client: TestClient,
    docs_site: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """serve_guide_docs runs the blocking docs lookup via asyncio.to_thread."""
    real_to_thread = asyncio.to_thread
    seen: list[object] = []

    async def spy_to_thread(func: object, *args: object, **kwargs: object) -> object:
        seen.append(func)
        return await real_to_thread(func, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(rootcoz_main.asyncio, "to_thread", spy_to_thread)
    resp = anon_client.get("/guide/index.html")
    assert resp.status_code == 200
    assert rootcoz_main._lookup_guide_target in seen, (
        "serve_guide_docs must offload _lookup_guide_target via asyncio.to_thread"
    )


def test_guide_http_raw_dotdot_cannot_escape(
    anon_client: TestClient,
    docs_site: tuple[Path, Path],
) -> None:
    """Raw ../ traversal never returns 200 or leaks files outside docs_dir."""
    resp = anon_client.get("/guide/../outside.txt", follow_redirects=False)
    assert resp.status_code in (401, 404)
    assert "TOP_SECRET" not in resp.text


def test_guide_missing_built_dir_redirects_root_and_404s_subpaths(
    anon_client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When no built docs site exists, /guide/ redirects 302 to hosted docs and assets 404."""
    monkeypatch.delenv("ROOTCOZ_DOCS_SITE_DIR", raising=False)
    monkeypatch.setattr(
        rootcoz_main,
        "_DEFAULT_DOCS_SITE_DIR",
        tmp_path / "nonexistent-docs-site",
    )

    resp_root = anon_client.get("/guide/", follow_redirects=False)
    assert resp_root.status_code == 302
    assert resp_root.headers["location"] == rootcoz_main.PUBLIC_DOCS_FALLBACK_URL
    assert resp_root.headers["location"] == "https://myk-org.github.io/rootcoz/"

    resp_index = anon_client.get("/guide/index.html", follow_redirects=False)
    assert resp_index.status_code == 302
    assert resp_index.headers["location"] == "https://myk-org.github.io/rootcoz/"

    resp_asset = anon_client.get("/guide/assets/missing.js", follow_redirects=False)
    assert resp_asset.status_code == 404


def test_dockerfile_builds_and_copies_docs_site() -> None:
    """Dockerfile builds docs with the pinned docs group and copies them read-only."""
    content = DOCKERFILE.read_text(encoding="utf-8")
    assert re.search(
        r"^FROM\s+ghcr\.io/astral-sh/uv:python3\.14-bookworm-slim\s+AS\s+docs-builder\b",
        content,
        re.MULTILINE,
    )
    assert "uv sync --frozen --no-install-project --only-group docs" in content
    assert "/docs-build/.venv/bin/pi-docsite --docs-dir /docs-src" in content
    assert "--project-name rootcoz" in content
    assert "chmod -R a+rX,go-w /docs-site" in content
    assert (
        "RUN mkdir -p /usr/share/rootcoz && chown root:0 /usr/share/rootcoz "
        "&& chmod 0755 /usr/share/rootcoz" in content
    )
    copy_line = "COPY --chown=root:0 --from=docs-builder /docs-site /usr/share/rootcoz/docs-site"
    assert copy_line in content
    assert content.index(copy_line) < content.index("ARG GIT_COMMIT=")
    assert rootcoz_main._DEFAULT_DOCS_SITE_DIR == Path("/usr/share/rootcoz/docs-site")
