"""Layer 2 full-stack E2E suite exercising a live RootCoz container against mock servers.

Executed via ``./e2e/run.sh test`` (or ``./e2e/run.sh test --fullstack-only``) after
booting the stack with ``./e2e/run.sh up --detach [--with-github]``.

Reads connection details from environment variables loaded from
``${XDG_RUNTIME_DIR:-$HOME/.cache}/rootcoz-e2e/<container>.env``:
- ``E2E_API_PORT``
- ``E2E_ADMIN_KEY`` (used ONLY to provision/delete throwaway users; never logged)
- ``MOCK_SERVERS_RUN_ID``
- ``E2E_CONTAINER_NAME``

Covers T5.1 through T5.7 of ``e2e/TESTPLAN.md``.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import time
from collections.abc import Generator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
import pytest

MOCK_SERVERS = "https://rootcoz-mock-servers:9911"
CA_BUNDLE = "/etc/rootcoz-mock-servers/ca-bundle.crt"
SSO_ORIGIN = "http://localhost:18085"


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        pytest.fail(
            f"Missing required environment variable {name}. "
            "Run via './e2e/run.sh test' after './e2e/run.sh up --detach'."
        )
    return value


def _docker_exec(
    container: str,
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    cmd = ["docker", "exec"]
    if env:
        for key, val in env.items():
            cmd.extend(["-e", f"{key}={val}"])
    cmd.append(container)
    cmd.extend(args)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _mock_request(
    container: str,
    method: str,
    path: str,
    params: dict[str, str] | None = None,
) -> dict[str, Any]:
    url = f"{MOCK_SERVERS}{path}"
    if params:
        url = f"{url}?{urlencode(params)}"
    proc = _docker_exec(
        container,
        ["curl", "-fsS", "--cacert", CA_BUNDLE, "-X", method, url],
    )
    assert proc.returncode == 0, (
        f"mock-servers {method} {path} failed (rc={proc.returncode}): {proc.stderr}"
    )
    return json.loads(proc.stdout)


def _github_aliased(container: str) -> bool:
    proc = _docker_exec(
        container,
        [
            "/app/.venv/bin/python",
            "-c",
            (
                "import socket, sys; "
                "sys.exit(0 if socket.gethostbyname('api.github.com') == "
                "socket.gethostbyname('rootcoz-mock-servers') else 1)"
            ),
        ],
    )
    return proc.returncode == 0


@dataclass
class E2EContext:
    """Shared live-stack context with secret fields excluded from repr."""

    base_url: str
    container: str
    run_id: str
    admin_username: str
    viewer_username: str
    github_aliased: bool
    _admin_key: str = field(repr=False)
    _viewer_key: str = field(repr=False)
    _modified_settings: set[str] = field(default_factory=set, repr=False)

    @property
    def admin_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._admin_key}"}

    @property
    def viewer_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._viewer_key}"}

    def update_settings(self, client: httpx.Client, updates: dict[str, Any]) -> None:
        resp = client.put(
            f"{self.base_url}/api/admin/settings",
            headers=self.admin_headers,
            json={"settings": updates},
        )
        assert resp.status_code == 200, (
            f"PUT /api/admin/settings failed ({resp.status_code}): {resp.text}"
        )
        self._modified_settings.update(updates.keys())

    def reset_settings(self, client: httpx.Client, keys: list[str]) -> None:
        for key in keys:
            resp = client.delete(
                f"{self.base_url}/api/admin/settings/{key}",
                headers=self.admin_headers,
            )
            assert resp.status_code in (200, 404), (
                f"DELETE /api/admin/settings/{key} failed ({resp.status_code}): {resp.text}"
            )
            self._modified_settings.discard(key)


@pytest.fixture(scope="session")
def ctx() -> Generator[E2EContext]:
    api_port = _require_env("E2E_API_PORT")
    bootstrap_key = _require_env("E2E_ADMIN_KEY")
    run_id = _require_env("MOCK_SERVERS_RUN_ID")
    container = _require_env("E2E_CONTAINER_NAME")
    base_url = f"http://localhost:{api_port}"

    suffix = secrets.token_hex(4)
    admin_user = f"e2e-fs-admin-{suffix}"
    viewer_user = f"e2e-fs-viewer-{suffix}"
    bootstrap_headers = {"Authorization": f"Bearer {bootstrap_key}"}

    created_users: list[str] = []
    context: E2EContext | None = None

    with httpx.Client(timeout=20.0) as client:
        try:
            r_admin = client.post(
                f"{base_url}/api/admin/users/create",
                headers=bootstrap_headers,
                json={"username": admin_user, "role": "admin"},
            )
            assert r_admin.status_code == 200, (
                f"Failed to provision throwaway admin ({r_admin.status_code})"
            )
            created_users.append(admin_user)
            admin_api_key = r_admin.json()["api_key"]

            r_viewer = client.post(
                f"{base_url}/api/admin/users/create",
                headers=bootstrap_headers,
                json={"username": viewer_user, "role": "viewer"},
            )
            assert r_viewer.status_code == 200, (
                f"Failed to provision throwaway viewer ({r_viewer.status_code})"
            )
            created_users.append(viewer_user)
            viewer_api_key = r_viewer.json()["api_key"]

            context = E2EContext(
                base_url=base_url,
                container=container,
                run_id=run_id,
                admin_username=admin_user,
                viewer_username=viewer_user,
                github_aliased=_github_aliased(container),
                _admin_key=admin_api_key,
                _viewer_key=viewer_api_key,
            )
            yield context
        finally:
            if context is not None and context._modified_settings:
                for key in list(context._modified_settings):
                    client.delete(
                        f"{base_url}/api/admin/settings/{key}",
                        headers=bootstrap_headers,
                    )
                context._modified_settings.clear()
            for username in created_users:
                client.delete(
                    f"{base_url}/api/admin/users/{username}",
                    headers=bootstrap_headers,
                )


def _poll_job_completed(
    client: httpx.Client,
    ctx: E2EContext,
    job_id: str,
    *,
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last_payload: dict[str, Any] = {}
    while time.monotonic() < deadline:
        resp = client.get(
            f"{ctx.base_url}/results/{job_id}",
            headers=ctx.admin_headers,
        )
        assert resp.status_code in (200, 202), (
            f"GET /results/{job_id} returned {resp.status_code}: {resp.text}"
        )
        last_payload = resp.json()
        status = last_payload.get("status")
        if status == "completed":
            return last_payload
        if status in ("failed", "aborted"):
            pytest.fail(f"Job {job_id} terminated with status={status}: {last_payload}")
        time.sleep(0.5)
    pytest.fail(
        f"Timed out waiting for job {job_id} to complete; last status={last_payload.get('status')}"
    )


def _walk_browser_sso_flow(
    base_url: str,
    provider: str,
    expected_auth_prefix: str,
) -> dict[str, Any]:
    """Walk the full browser SSO redirect dance and return POST /api/auth/sso/ticket JSON."""
    with httpx.Client(follow_redirects=False, timeout=20.0) as browser:
        login_resp = browser.get(f"{base_url}/api/auth/sso/{provider}/login")
        assert login_resp.status_code == 303, (
            f"Expected 303 from SSO login, got {login_resp.status_code}: {login_resp.text}"
        )
        auth_url = login_resp.headers["location"]
        assert auth_url.startswith(expected_auth_prefix), (
            f"Unexpected authorize redirect: {auth_url}"
        )

        sep = "&" if "?" in auth_url else "?"
        idp_resp = browser.get(f"{auth_url}{sep}user=alice")
        assert idp_resp.status_code == 302, (
            f"Expected 302 from mock IdP authorize, got {idp_resp.status_code}: {idp_resp.text}"
        )
        callback_url = idp_resp.headers["location"]
        assert f"/api/auth/sso/{provider}/callback" in callback_url, (
            f"Unexpected callback redirect: {callback_url}"
        )

        cb_resp = browser.get(callback_url)
        assert cb_resp.status_code == 303, (
            f"Expected 303 from SSO callback, got {cb_resp.status_code}: {cb_resp.text}"
        )
        final_loc = cb_resp.headers["location"]
        parsed = urlparse(final_loc)
        assert parsed.path == "/login", f"Unexpected final redirect: {final_loc}"
        fragment = parse_qs(parsed.fragment)
        assert "sso_ticket" in fragment and fragment["sso_ticket"][0], (
            f"Missing sso_ticket fragment in redirect: {final_loc}"
        )
        ticket = fragment["sso_ticket"][0]

        ticket_resp = browser.post(
            f"{base_url}/api/auth/sso/ticket",
            json={"ticket": ticket},
        )
        assert ticket_resp.status_code == 200, (
            f"POST /api/auth/sso/ticket failed ({ticket_resp.status_code}): {ticket_resp.text}"
        )
        return ticket_resp.json()


# ---------------------------------------------------------------------------
# T5.1 — Health & dynamic throwaway RBAC
# ---------------------------------------------------------------------------


def test_health_and_dynamic_rbac(ctx: E2EContext) -> None:
    with httpx.Client(timeout=15.0) as client:
        assert client.get(f"{ctx.base_url}/health").status_code == 200
        api_health = client.get(f"{ctx.base_url}/api/health")
        assert api_health.status_code == 200
        ai_check = api_health.json()["checks"]["ai_provider"]
        assert ai_check["status"] in ("ok", "not_configured"), ai_check

        users_resp = client.get(
            f"{ctx.base_url}/api/admin/users",
            headers=ctx.admin_headers,
        )
        assert users_resp.status_code == 200
        usernames = {u["username"] for u in users_resp.json()["users"]}
        assert ctx.admin_username in usernames
        assert ctx.viewer_username in usernames

        assert (
            client.get(
                f"{ctx.base_url}/api/admin/users",
                headers=ctx.viewer_headers,
            ).status_code
            == 403
        )
        assert (
            client.put(
                f"{ctx.base_url}/api/admin/settings",
                headers=ctx.viewer_headers,
                json={"settings": {"enable_datadog": False}},
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"{ctx.base_url}/api/admin/users/create",
                headers=ctx.viewer_headers,
                json={"username": "e2e-viewer-denied", "role": "viewer"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"{ctx.base_url}/submit",
                headers=ctx.viewer_headers,
                json={
                    "type": "jenkins",
                    "job_name": "demo-app-e2e-failed",
                    "build_number": 5,
                },
            ).status_code
            == 403
        )


# ---------------------------------------------------------------------------
# T5.2 — Admin integration probes
# ---------------------------------------------------------------------------


def test_admin_integration_probes(ctx: E2EContext) -> None:
    _mock_request(ctx.container, "POST", "/__meta/reset", {"ns": ctx.run_id})
    modified: list[str] = []
    with httpx.Client(timeout=20.0) as client:
        try:
            for integration in ("jenkins", "reportportal", "prow"):
                resp = client.post(
                    f"{ctx.base_url}/api/admin/settings/test/{integration}",
                    headers=ctx.admin_headers,
                )
                assert resp.status_code == 200
                body = resp.json()
                assert body["ok"] is True, f"{integration} probe failed: {body}"

            jira_settings = {
                "enable_jira": True,
                "jira_auth_mode": "basic",
                "jira_cloud_url": f"{MOCK_SERVERS}/jira",
                "jira_email": "e2e@example.test",
                "jira_api_token": ctx.run_id,
                "jira_cloud_ssl_verify": True,
            }
            ctx.update_settings(client, jira_settings)
            modified.extend(jira_settings.keys())

            jira_probe = client.post(
                f"{ctx.base_url}/api/admin/settings/test/jira",
                headers=ctx.admin_headers,
            )
            assert jira_probe.status_code == 200
            assert jira_probe.json()["ok"] is True, jira_probe.json()

            dd_settings = {
                "enable_datadog": True,
                "datadog_site": "datadoghq.eu",
                "datadog_api_key": ctx.run_id,
                "datadog_app_key": ctx.run_id,
            }
            ctx.update_settings(client, dd_settings)
            modified.extend(dd_settings.keys())

            dd_probe = client.post(
                f"{ctx.base_url}/api/admin/settings/test/datadog",
                headers=ctx.admin_headers,
            )
            assert dd_probe.status_code == 200
            assert dd_probe.json()["ok"] is True, dd_probe.json()

            gl_settings = {
                "gitlab_url": f"{MOCK_SERVERS}/gitlab",
                "gitlab_token": ctx.run_id,
                "gitlab_ssl_verify": True,
            }
            ctx.update_settings(client, gl_settings)
            modified.extend(gl_settings.keys())

            gl_probe = client.post(
                f"{ctx.base_url}/api/admin/settings/test/gitlab",
                headers=ctx.admin_headers,
            )
            assert gl_probe.status_code == 200
            gl_body = gl_probe.json()
            assert gl_body["ok"] is True, gl_body
            assert gl_body["details"]["username"] == "mock-gitlab-user"

            if ctx.github_aliased:
                gh_settings = {"github_token": ctx.run_id}
                ctx.update_settings(client, gh_settings)
                modified.extend(gh_settings.keys())

                gh_probe = client.post(
                    f"{ctx.base_url}/api/admin/settings/test/github",
                    headers=ctx.admin_headers,
                )
                assert gh_probe.status_code == 200
                assert gh_probe.json()["ok"] is True, gh_probe.json()

            req_log = _mock_request(
                ctx.container, "GET", "/__meta/requests", {"ns": ctx.run_id}
            )
            recorded_routes = {r["route"] for r in req_log["requests"]}
            assert "/prow/api/jobs" in recorded_routes, recorded_routes
            assert "/storage/v1/b/{bucket}/o" in recorded_routes, recorded_routes
            assert "/gitlab/api/v4/user" in recorded_routes, recorded_routes
        finally:
            if modified:
                ctx.reset_settings(client, modified)


# ---------------------------------------------------------------------------
# T5.3 — Jira security levels & GitHub releases
# ---------------------------------------------------------------------------


def test_jira_security_levels_and_releases(ctx: E2EContext) -> None:
    modified: list[str] = []
    with httpx.Client(timeout=20.0) as client:
        try:
            jira_settings = {
                "enable_jira": True,
                "jira_auth_mode": "basic",
                "jira_cloud_url": f"{MOCK_SERVERS}/jira",
                "jira_cloud_ssl_verify": True,
            }
            ctx.update_settings(client, jira_settings)
            modified.extend(jira_settings.keys())

            save_tok = client.put(
                f"{ctx.base_url}/api/user/tokens",
                headers=ctx.admin_headers,
                json={"jira_token": ctx.run_id, "jira_email": "e2e@example.test"},
            )
            assert save_tok.status_code == 200, save_tok.text

            sec_resp = client.post(
                f"{ctx.base_url}/api/jira-security-levels",
                headers=ctx.admin_headers,
                json={"project_key": "DEMO"},
            )
            assert sec_resp.status_code == 200, sec_resp.text
            level_names = {lv["name"] for lv in sec_resp.json()}
            assert {"Internal", "Confidential"}.issubset(level_names), level_names

            if ctx.github_aliased:
                gh_settings = {"github_token": ctx.run_id}
                ctx.update_settings(client, gh_settings)
                modified.extend(gh_settings.keys())

                rel_resp = client.get(f"{ctx.base_url}/api/releases/latest")
                assert rel_resp.status_code == 200, rel_resp.text
                assert rel_resp.json()["version"] == "0.1.0-e2e", rel_resp.json()
        finally:
            client.put(
                f"{ctx.base_url}/api/user/tokens",
                headers=ctx.admin_headers,
                json={"jira_token": "", "jira_email": ""},
            )
            if modified:
                ctx.reset_settings(client, modified)


# ---------------------------------------------------------------------------
# T5.4 — Jenkins failed build & pipeline child-job ingest
# ---------------------------------------------------------------------------


def test_jenkins_failed_and_pipeline_child_ingest(ctx: E2EContext) -> None:
    created_jobs: list[str] = []
    modified: list[str] = []
    saved_gitlab_token = False
    with httpx.Client(timeout=20.0) as client:
        try:
            sub_failed = client.post(
                f"{ctx.base_url}/submit",
                headers=ctx.admin_headers,
                json={
                    "type": "jenkins",
                    "job_name": "demo-app-e2e-failed",
                    "build_number": 5,
                },
            )
            assert sub_failed.status_code == 202, sub_failed.text
            failed_job_id = sub_failed.json()["job_id"]
            created_jobs.append(failed_job_id)

            failed_data = _poll_job_completed(client, ctx, failed_job_id)
            result_obj = failed_data["result"]
            assert result_obj["analysis_state"] == "submitted"
            assert result_obj["failed_count"] == 3
            assert result_obj["passed_count"] == 2

            tests_resp = client.get(
                f"{ctx.base_url}/api/results/{failed_job_id}/tests",
                headers=ctx.admin_headers,
            )
            assert tests_resp.status_code == 200
            tests_data = tests_resp.json()
            assert tests_data["total"] == 5
            assert len(tests_data["entries"]) == 5

            metadata = failed_data.get("metadata") or {}
            assert "e2e" in (metadata.get("labels") or []), metadata

            # Live GitLab issue preview & creation against the mock /gitlab mount
            gl_settings = {
                "gitlab_url": f"{MOCK_SERVERS}/gitlab",
                "gitlab_token": ctx.run_id,
                "gitlab_ssl_verify": True,
                "enable_gitlab_issues": True,
            }
            ctx.update_settings(client, gl_settings)
            modified.extend(gl_settings.keys())

            user_gl_token = f"{ctx.run_id}-user"
            _mock_request(ctx.container, "POST", "/__meta/reset", {"ns": user_gl_token})
            save_gl = client.put(
                f"{ctx.base_url}/api/user/tokens",
                headers=ctx.admin_headers,
                json={"gitlab_token": user_gl_token},
            )
            assert save_gl.status_code == 200, save_gl.text
            saved_gitlab_token = True

            failed_test = result_obj["failures"][0]["test_name"]
            repo_url = f"{MOCK_SERVERS}/gitlab/demo-group/demo-repo"
            prev_gl = client.post(
                f"{ctx.base_url}/results/{failed_job_id}/preview-gitlab-issue",
                headers=ctx.admin_headers,
                json={"test_name": failed_test, "gitlab_repo_url": repo_url},
            )
            assert prev_gl.status_code == 200, prev_gl.text
            prev_body = prev_gl.json()
            assert prev_body["title"] and prev_body["body"]
            assert isinstance(prev_body["similar_issues"], list)

            create_gl = client.post(
                f"{ctx.base_url}/results/{failed_job_id}/create-gitlab-issue",
                headers=ctx.admin_headers,
                json={
                    "test_name": failed_test,
                    "title": "E2E GitLab failure report",
                    "body": "Filed against mock GitLab mount.",
                    "gitlab_repo_url": repo_url,
                },
            )
            assert create_gl.status_code == 201, create_gl.text
            gl_created = create_gl.json()
            assert gl_created["number"] >= 2, gl_created
            assert gl_created["url"].startswith(f"{repo_url}/-/issues/"), gl_created
            assert gl_created["comment_id"] > 0, gl_created

            req_log = _mock_request(
                ctx.container, "GET", "/__meta/requests", {"ns": user_gl_token}
            )
            recorded_routes = {r["route"] for r in req_log["requests"]}
            assert (
                "/gitlab/api/v4/projects/demo-group/demo-repo/issues" in recorded_routes
            ), recorded_routes

            sub_pipe = client.post(
                f"{ctx.base_url}/submit",
                headers=ctx.admin_headers,
                json={
                    "type": "jenkins",
                    "job_name": "demo-app-pipeline",
                    "build_number": 7,
                },
            )
            assert sub_pipe.status_code == 202, sub_pipe.text
            pipe_job_id = sub_pipe.json()["job_id"]
            created_jobs.append(pipe_job_id)

            pipe_data = _poll_job_completed(client, ctx, pipe_job_id)
            children = pipe_data["result"].get("child_job_analyses") or []
            child_match = [
                c
                for c in children
                if c.get("job_name") == "demo-app-child" and c.get("build_number") == 3
            ]
            assert len(child_match) == 1, children
            assert child_match[0]["failed_count"] == 2
            assert child_match[0]["passed_count"] == 2
        finally:
            if saved_gitlab_token:
                client.put(
                    f"{ctx.base_url}/api/user/tokens",
                    headers=ctx.admin_headers,
                    json={"gitlab_token": ""},
                )
            if modified:
                ctx.reset_settings(client, modified)
            for job_id in created_jobs:
                client.delete(
                    f"{ctx.base_url}/results/{job_id}",
                    headers=ctx.admin_headers,
                )


# ---------------------------------------------------------------------------
# T5.5 — Real RootCoz OpenShift & OIDC SSO flows
# ---------------------------------------------------------------------------


def test_real_rootcoz_openshift_sso_flow(ctx: E2EContext) -> None:
    os_settings = {
        "sso_openshift_issuer": SSO_ORIGIN,
        "sso_openshift_api_url": SSO_ORIGIN,
        "sso_openshift_client_id": "rootcoz-e2e",
        "sso_openshift_client_secret": "e2e-os-secret",  # pragma: allowlist secret
    }
    with httpx.Client(timeout=20.0) as client:
        try:
            ctx.update_settings(client, os_settings)

            providers_resp = client.get(f"{ctx.base_url}/api/auth/sso/providers")
            assert providers_resp.status_code == 200
            pdata = providers_resp.json()
            assert pdata["browser_login"] is True
            assert "openshift" in {p["name"] for p in pdata["providers"]}

            ticket_data = _walk_browser_sso_flow(
                ctx.base_url,
                "openshift",
                f"{SSO_ORIGIN}/oauth/authorize?",
            )
            assert ticket_data["provider"] == "openshift"
            assert ticket_data["suggested_username"] == "alice"
        finally:
            ctx.reset_settings(client, list(os_settings.keys()))


def test_real_rootcoz_oidc_sso_flow(ctx: E2EContext) -> None:
    with httpx.Client(timeout=20.0) as client:
        settings_resp = client.get(
            f"{ctx.base_url}/api/admin/settings",
            headers=ctx.admin_headers,
        )
        assert settings_resp.status_code == 200
        oidc_issuer_keys = [
            entry["key"]
            for entry in settings_resp.json()
            if entry["key"].startswith("sso_")
            and entry["key"].endswith("_issuer")
            and entry["key"] != "sso_openshift_issuer"
        ]
        assert oidc_issuer_keys, "No configurable OIDC SSO issuer setting found"
        issuer_key = oidc_issuer_keys[0]
        provider = issuer_key.removeprefix("sso_").removesuffix("_issuer")

        oidc_settings = {
            issuer_key: f"{SSO_ORIGIN}/oidc",
            f"sso_{provider}_client_id": "rootcoz-e2e",
            f"sso_{provider}_client_secret": "e2e-oidc-secret",  # pragma: allowlist secret
        }
        try:
            ctx.update_settings(client, oidc_settings)

            providers_resp = client.get(f"{ctx.base_url}/api/auth/sso/providers")
            assert providers_resp.status_code == 200
            pdata = providers_resp.json()
            assert pdata["browser_login"] is True
            assert provider in {p["name"] for p in pdata["providers"]}

            ticket_data = _walk_browser_sso_flow(
                ctx.base_url,
                provider,
                f"{SSO_ORIGIN}/oidc/authorize?",
            )
            assert ticket_data["provider"] == provider
            assert ticket_data["suggested_username"] == "alice"
        finally:
            ctx.reset_settings(client, list(oidc_settings.keys()))


# ---------------------------------------------------------------------------
# T5.6 — In-container Git smart-HTTP clone (public & private)
# ---------------------------------------------------------------------------


def test_in_container_git_clone_public_and_private(ctx: E2EContext) -> None:
    pub_dir = "/tmp/e2e-clone-pub"
    priv_dir = "/tmp/e2e-clone-priv"
    try:
        _docker_exec(ctx.container, ["rm", "-rf", pub_dir, priv_dir])

        pub_clone = _docker_exec(
            ctx.container,
            [
                "git",
                "clone",
                "--filter=blob:none",
                "--depth",
                "1",
                f"{MOCK_SERVERS}/git/demo-repo.git",
                pub_dir,
            ],
        )
        assert pub_clone.returncode == 0, pub_clone.stderr

        check_files = _docker_exec(
            ctx.container,
            [
                "sh",
                "-c",
                f"test -f {pub_dir}/.rootcoz/settings.json && test -f {pub_dir}/.rootcoz/ROOTCOZ_PROMPT.md",
            ],
        )
        assert check_files.returncode == 0, "Expected .rootcoz files missing in clone"

        priv_unauth = _docker_exec(
            ctx.container,
            [
                "git",
                "clone",
                f"{MOCK_SERVERS}/git/private-demo-repo.git",
                priv_dir,
            ],
            env={"GIT_TERMINAL_PROMPT": "0"},
        )
        assert priv_unauth.returncode != 0, (
            "Unauthenticated clone of private repo unexpectedly succeeded"
        )

        _docker_exec(ctx.container, ["rm", "-rf", priv_dir])
        priv_auth = _docker_exec(
            ctx.container,
            [
                "/app/.venv/bin/python",
                "-c",
                (
                    "import os, subprocess, sys; "
                    "from urllib.parse import urlunsplit; "
                    "netloc = 'e2e:' + os.environ['E2E_GIT_PASS'] + '@rootcoz-mock-servers:9911'; "
                    "url = urlunsplit(('https', netloc, '/git/private-demo-repo.git', '', '')); "
                    "sys.exit(subprocess.run(['git', 'clone', url, sys.argv[1]], check=False).returncode)"
                ),
                priv_dir,
            ],
            env={"E2E_GIT_PASS": ctx.run_id, "GIT_TERMINAL_PROMPT": "0"},
        )
        assert priv_auth.returncode == 0, priv_auth.stderr

        check_priv = _docker_exec(
            ctx.container,
            ["test", "-f", f"{priv_dir}/.rootcoz/settings.json"],
        )
        assert check_priv.returncode == 0
    finally:
        _docker_exec(ctx.container, ["rm", "-rf", pub_dir, priv_dir])


# ---------------------------------------------------------------------------
# T5.7 — Alerting sinks (Slack & SMTP) from inside RootCoz container
# ---------------------------------------------------------------------------


def test_alerting_slack_and_smtp_from_rootcoz_container(ctx: E2EContext) -> None:
    _mock_request(ctx.container, "POST", "/__meta/reset", {"ns": ctx.run_id})

    slack_proc = _docker_exec(
        ctx.container,
        [
            "/app/.venv/bin/python",
            "-c",
            (
                "import asyncio, os, sys; "
                "from rootcoz.monitoring import send_slack_alert; "
                "run_id = os.environ['E2E_RUN_ID']; "
                "ok = asyncio.run(send_slack_alert('e2e slack', "
                "webhook_url=f'https://rootcoz-mock-servers:9911/slack/webhook/{run_id}')); "
                "sys.exit(0 if ok else 1)"
            ),
        ],
        env={"E2E_RUN_ID": ctx.run_id},
    )
    assert slack_proc.returncode == 0, slack_proc.stderr

    req_log = _mock_request(
        ctx.container, "GET", "/__meta/requests", {"ns": ctx.run_id}
    )
    assert any(
        p["route"] == "/slack/webhook" and p["payload"].get("text") == "e2e slack"
        for p in req_log.get("payloads", [])
    ), req_log

    smtp_script = (
        "import os, smtplib\n"
        "from email.message import EmailMessage\n"
        "run_id = os.environ['E2E_RUN_ID']\n"
        "msg = EmailMessage()\n"
        "msg['Subject'] = f'RootCoz Fullstack Alert [{run_id}]'\n"
        "msg['From'] = 'alerts@example.test'\n"
        "msg['To'] = 'oncall@example.test'\n"
        "msg.set_content(f'Full-stack SMTP check for {run_id}')\n"
        "with smtplib.SMTP('rootcoz-mock-servers', 1025, timeout=10) as s:\n"
        "    s.login('e2e-user', run_id)\n"
        "    s.send_message(msg)\n"
    )
    smtp_proc = _docker_exec(
        ctx.container,
        ["/app/.venv/bin/python", "-c", smtp_script],
        env={"E2E_RUN_ID": ctx.run_id},
    )
    assert smtp_proc.returncode == 0, smtp_proc.stderr

    emails_data = _mock_request(
        ctx.container, "GET", "/__meta/emails", {"ns": ctx.run_id}
    )
    emails = emails_data.get("emails", [])
    assert len(emails) == 1, emails
    assert ctx.run_id in emails[0]["subject"]
    assert emails[0]["mail_from"] == "alerts@example.test"

    _mock_request(ctx.container, "POST", "/__meta/reset", {"ns": ctx.run_id})
    cleared = _mock_request(ctx.container, "GET", "/__meta/emails", {"ns": ctx.run_id})
    assert cleared.get("emails", []) == []


# ---------------------------------------------------------------------------
# T5.8 — GitLab token instance binding, TOCTOU guards, URL normalization,
#         deployment-token refusal, and chat issue PAT scrubbing
# ---------------------------------------------------------------------------


def test_gitlab_end_to_end_flows(ctx: E2EContext) -> None:
    created_jobs: list[str] = []
    modified: list[str] = []
    gitlab_base_url = f"{MOCK_SERVERS}/gitlab"
    gitlab_other_url = f"{MOCK_SERVERS}/gitlab-other"
    deploy_gl_token = f"{ctx.run_id}-gl-deploy-t58"
    user_gl_token = f"{ctx.run_id}-gl-t58"

    def _record_modified(updates: dict[str, Any]) -> None:
        for key in updates:
            if key not in modified:
                modified.append(key)

    with httpx.Client(timeout=20.0) as client:
        try:
            # 1. Deployment gitlab_token instance binding
            _mock_request(
                ctx.container, "POST", "/__meta/reset", {"ns": deploy_gl_token}
            )
            gl_settings: dict[str, Any] = {
                "gitlab_url": gitlab_base_url,
                "gitlab_token": deploy_gl_token,
                "gitlab_ssl_verify": True,
                "enable_gitlab_issues": True,
            }
            ctx.update_settings(client, gl_settings)
            _record_modified(gl_settings)

            test_ok = client.post(
                f"{ctx.base_url}/api/admin/settings/test/gitlab",
                headers=ctx.admin_headers,
            )
            assert test_ok.status_code == 200, test_ok.text
            ok_body = test_ok.json()
            assert ok_body["ok"] is True, ok_body
            assert ok_body["details"]["username"] == "mock-gitlab-user", ok_body

            deploy_before = len(
                _mock_request(
                    ctx.container, "GET", "/__meta/requests", {"ns": deploy_gl_token}
                )["requests"]
            )
            ctx.update_settings(client, {"gitlab_url": gitlab_other_url})
            _record_modified({"gitlab_url": gitlab_other_url})

            test_mismatch = client.post(
                f"{ctx.base_url}/api/admin/settings/test/gitlab",
                headers=ctx.admin_headers,
            )
            assert test_mismatch.status_code == 200, test_mismatch.text
            assert test_mismatch.json()["ok"] is False, test_mismatch.json()
            deploy_after = len(
                _mock_request(
                    ctx.container, "GET", "/__meta/requests", {"ns": deploy_gl_token}
                )["requests"]
            )
            assert deploy_after == deploy_before

            # Export with secrets while gitlab_url is changed, reset, and re-import:
            # original gitlab_token_url binding must survive and still refuse with 0 probes.
            exp_resp = client.get(
                f"{ctx.base_url}/api/admin/settings/export",
                headers=ctx.admin_headers,
                params={"include_sensitive": "true"},
            )
            assert exp_resp.status_code == 200, exp_resp.text
            export_doc = exp_resp.json()
            assert export_doc.get("metadata") == {
                "gitlab_token_url": gitlab_base_url
            }, export_doc

            ctx.reset_settings(client, ["gitlab_token", "gitlab_url"])
            imp_resp = client.post(
                f"{ctx.base_url}/api/admin/settings/import",
                headers=ctx.admin_headers,
                json=export_doc,
            )
            assert imp_resp.status_code == 200, imp_resp.text

            test_imported_mismatch = client.post(
                f"{ctx.base_url}/api/admin/settings/test/gitlab",
                headers=ctx.admin_headers,
            )
            assert test_imported_mismatch.status_code == 200, (
                test_imported_mismatch.text
            )
            assert test_imported_mismatch.json()["ok"] is False, (
                test_imported_mismatch.json()
            )
            deploy_after_import = len(
                _mock_request(
                    ctx.container, "GET", "/__meta/requests", {"ns": deploy_gl_token}
                )["requests"]
            )
            assert deploy_after_import == deploy_before

            ctx.update_settings(client, {"gitlab_url": gitlab_base_url})
            test_restored = client.post(
                f"{ctx.base_url}/api/admin/settings/test/gitlab",
                headers=ctx.admin_headers,
            )
            assert test_restored.status_code == 200, test_restored.text
            assert test_restored.json()["ok"] is True, test_restored.json()

            # 2. Personal GitLab PAT expected_gitlab_url TOCTOU guards & binding
            _mock_request(ctx.container, "POST", "/__meta/reset", {"ns": user_gl_token})
            val_mismatch = client.post(
                f"{ctx.base_url}/api/validate-token",
                headers=ctx.admin_headers,
                json={
                    "token_type": "gitlab",
                    "token": user_gl_token,
                    "expected_gitlab_url": "https://other.gitlab.example",
                },
            )
            assert val_mismatch.status_code == 200, val_mismatch.text
            assert val_mismatch.json()["valid"] is False, val_mismatch.json()
            assert (
                _mock_request(
                    ctx.container, "GET", "/__meta/requests", {"ns": user_gl_token}
                )["requests"]
                == []
            )

            val_match = client.post(
                f"{ctx.base_url}/api/validate-token",
                headers=ctx.admin_headers,
                json={
                    "token_type": "gitlab",
                    "token": user_gl_token,
                    "expected_gitlab_url": gitlab_base_url,
                },
            )
            assert val_match.status_code == 200, val_match.text
            val_match_body = val_match.json()
            assert val_match_body["valid"] is True, val_match_body
            assert val_match_body["username"] == "mock-gitlab-user", val_match_body

            save_mismatch = client.put(
                f"{ctx.base_url}/api/user/tokens",
                headers=ctx.admin_headers,
                json={
                    "gitlab_token": user_gl_token,
                    "expected_gitlab_url": "https://other.gitlab.example",
                },
            )
            assert save_mismatch.status_code == 409, save_mismatch.text

            save_ok = client.put(
                f"{ctx.base_url}/api/user/tokens",
                headers=ctx.admin_headers,
                json={
                    "gitlab_token": user_gl_token,
                    "expected_gitlab_url": gitlab_base_url,
                },
            )
            assert save_ok.status_code == 200, save_ok.text
            user_test_ok = client.post(
                f"{ctx.base_url}/api/user/tokens/test/gitlab",
                headers=ctx.admin_headers,
            )
            assert user_test_ok.status_code == 200, user_test_ok.text
            assert user_test_ok.json()["ok"] is True, user_test_ok.json()

            save_multi = client.put(
                f"{ctx.base_url}/api/user/tokens",
                headers=ctx.admin_headers,
                json={
                    "gitlab_token": user_gl_token,
                    "jira_email": "e2e@example.test",
                },
            )
            assert save_multi.status_code == 200, save_multi.text
            user_test_multi = client.post(
                f"{ctx.base_url}/api/user/tokens/test/gitlab",
                headers=ctx.admin_headers,
            )
            assert user_test_multi.status_code == 200, user_test_multi.text
            assert user_test_multi.json()["ok"] is True, user_test_multi.json()

            user_before = len(
                _mock_request(
                    ctx.container, "GET", "/__meta/requests", {"ns": user_gl_token}
                )["requests"]
            )
            ctx.update_settings(client, {"gitlab_url": gitlab_other_url})
            user_test_mismatch = client.post(
                f"{ctx.base_url}/api/user/tokens/test/gitlab",
                headers=ctx.admin_headers,
            )
            assert user_test_mismatch.status_code == 200, user_test_mismatch.text
            assert user_test_mismatch.json()["ok"] is False, user_test_mismatch.json()
            user_after = len(
                _mock_request(
                    ctx.container, "GET", "/__meta/requests", {"ns": user_gl_token}
                )["requests"]
            )
            assert user_after == user_before
            ctx.update_settings(client, {"gitlab_url": gitlab_base_url})

            # 3. Percent-encoded GitLab repo URL normalization, tracked-in & reports
            sub_resp = client.post(
                f"{ctx.base_url}/submit",
                headers=ctx.admin_headers,
                json={
                    "type": "jenkins",
                    "job_name": "demo-app-e2e-failed",
                    "build_number": 5,
                },
            )
            assert sub_resp.status_code == 202, sub_resp.text
            job_id = sub_resp.json()["job_id"]
            created_jobs.append(job_id)

            job_data = _poll_job_completed(client, ctx, job_id)
            failed_test = job_data["result"]["failures"][0]["test_name"]
            encoded_repo_url = f"{gitlab_base_url}/demo-group/demo%2Drepo"
            canonical_issue_prefix = f"{gitlab_base_url}/demo-group/demo-repo/-/issues/"

            prev_resp = client.post(
                f"{ctx.base_url}/results/{job_id}/preview-gitlab-issue",
                headers=ctx.admin_headers,
                json={"test_name": failed_test, "gitlab_repo_url": encoded_repo_url},
            )
            assert prev_resp.status_code == 200, prev_resp.text
            prev_body = prev_resp.json()
            assert prev_body["title"] and prev_body["body"], prev_body

            create_resp = client.post(
                f"{ctx.base_url}/results/{job_id}/create-gitlab-issue",
                headers=ctx.admin_headers,
                json={
                    "test_name": failed_test,
                    "title": "E2E GitLab normalized repo issue",
                    "body": "Filed against percent-encoded mock GitLab repo URL.",
                    "gitlab_repo_url": encoded_repo_url,
                },
            )
            assert create_resp.status_code == 201, create_resp.text
            created_issue = create_resp.json()
            assert created_issue["url"].startswith(canonical_issue_prefix), (
                created_issue
            )

            report_resp = client.get(
                f"{ctx.base_url}/api/reports/issues-created",
                headers=ctx.admin_headers,
            )
            assert report_resp.status_code == 200, report_resp.text
            report_body = report_resp.json()
            assert report_body["gitlab_total"] >= 1, report_body

            # 4. Deployment-token refusal on issue creation
            save_deploy = client.put(
                f"{ctx.base_url}/api/user/tokens",
                headers=ctx.admin_headers,
                json={
                    "gitlab_token": deploy_gl_token,
                    "expected_gitlab_url": gitlab_base_url,
                },
            )
            assert save_deploy.status_code == 200, save_deploy.text

            refused_resp = client.post(
                f"{ctx.base_url}/results/{job_id}/create-gitlab-issue",
                headers=ctx.admin_headers,
                json={
                    "test_name": failed_test,
                    "title": "E2E deployment token refusal",
                    "body": "Should be refused because caller token matches server token.",
                    "gitlab_repo_url": encoded_repo_url,
                },
            )
            assert refused_resp.status_code == 400, refused_resp.text

            restore_user = client.put(
                f"{ctx.base_url}/api/user/tokens",
                headers=ctx.admin_headers,
                json={
                    "gitlab_token": user_gl_token,
                    "expected_gitlab_url": gitlab_base_url,
                },
            )
            assert restore_user.status_code == 200, restore_user.text

            # 5. GitLab chat issue propose + create with standalone glpat- scrubbing
            candidate = "glpat-" + "a1b2c3d4e5f6g7h8i9j-"
            propose_payload = {
                "target": "gitlab",
                "job_id": job_id,
                "repo": "demo-group/demo-repo",
                "title": "E2E chat GitLab issue",
                "body": f"Observed value {candidate} in log.",
            }
            propose_resp = client.post(
                f"{ctx.base_url}/api/chat-issue/propose",
                headers=ctx.admin_headers,
                json=propose_payload,
            )
            assert propose_resp.status_code == 201, propose_resp.text
            draft = propose_resp.json()
            assert candidate not in draft["preview"], draft
            assert "[REDACTED_GITLAB_TOKEN]" in draft["preview"], draft

            create_chat_resp = client.post(
                f"{ctx.base_url}/api/chat-issue",
                headers=ctx.admin_headers,
                json={
                    **propose_payload,
                    "confirmation_id": draft["confirmation_id"],
                    "confirmation_code": draft["confirmation_code"],
                },
            )
            assert create_chat_resp.status_code == 201, create_chat_resp.text
            created_chat = create_chat_resp.json()
            assert created_chat["url"].startswith(canonical_issue_prefix), created_chat
            assert candidate not in create_chat_resp.text, create_chat_resp.text
        finally:
            client.put(
                f"{ctx.base_url}/api/user/tokens",
                headers=ctx.admin_headers,
                json={"gitlab_token": "", "jira_email": ""},
            )
            if modified:
                ctx.reset_settings(client, modified)
            for jid in created_jobs:
                client.delete(
                    f"{ctx.base_url}/results/{jid}",
                    headers=ctx.admin_headers,
                )
