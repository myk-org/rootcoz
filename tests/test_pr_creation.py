"""Tests for shared PR/MR creation engine and chat PR/MR + GitLab chat-issue endpoints."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from rootcoz import main, storage
from rootcoz.attribution import AiProvenance
from rootcoz.config import Settings
from rootcoz.gitlab import (
    GitLabDeploymentCredentialRefused,
    require_caller_gitlab_token,
)
from rootcoz.pr_creation import (
    MAX_PR_EDITS_PER_FILE,
    MAX_PR_FILE_BYTES,
    MAX_PR_FILES,
    GitHubDeploymentCredentialRefused,
    PreparedPrPlan,
    apply_pr_changes,
    create_github_pr,
    create_gitlab_mr,
    prepare_github_pr,
    prepare_gitlab_mr,
    require_caller_github_token,
    validate_branch_name,
    validate_repo_relative_path,
)
from tests.conftest import make_app_client


@pytest.mark.parametrize(
    ("path", "ok"),
    [
        ("src/app.py", True),
        ("tests/test_foo.py", True),
        ("README.md", True),
        ("", False),
        ("   ", False),
        ("/etc/passwd", False),
        ("src/app.py/", False),
        ("src\\app.py", False),
        ("../escape.py", False),
        ("a/../b.py", False),
        (".git/config", False),
        ("sub/.GIT/hooks", False),
        ("bad\x00path.py", False),
        ("bad\npath.py", False),
    ],
)
def test_validate_repo_relative_path(path: str, ok: bool) -> None:
    if ok:
        assert validate_repo_relative_path(path) == path
    else:
        with pytest.raises(ValueError):
            validate_repo_relative_path(path)


@pytest.mark.parametrize(
    ("branch", "ok"),
    [
        ("fix/test-timeout", True),
        ("feat_issue-829.v1", True),
        ("", False),
        ("a" * 129, False),
        ("bad branch", False),
        ("bad..branch", False),
        ("bad//branch", False),
        ("bad@{1}", False),
        ("-leading-dash", False),
        (".leading-dot", False),
        ("/leading-slash", False),
        ("trailing/", False),
        ("branch.lock", False),
        ("feat/.hidden", False),
    ],
)
def test_validate_branch_name(branch: str, ok: bool) -> None:
    if ok:
        assert validate_branch_name(branch) == branch
    else:
        with pytest.raises(ValueError):
            validate_branch_name(branch)


def test_apply_pr_changes_modify_create_delete_and_errors() -> None:
    resolved, diff = apply_pr_changes(
        [
            {
                "path": "a.py",
                "action": "modify",
                "hunks": [{"old_text": "timeout = 5", "new_text": "timeout = 30"}],
            },
            {"path": "new.py", "action": "create", "content": "x = 1\n"},
            {"path": "old.py", "action": "delete"},
        ],
        {"a.py": "timeout = 5\n", "new.py": None, "old.py": "obsolete\n"},
    )
    assert resolved == {"a.py": "timeout = 30\n", "new.py": "x = 1\n", "old.py": None}
    assert "--- a/a.py" in diff and "+++ b/a.py" in diff
    assert "-timeout = 5" in diff and "+timeout = 30" in diff
    assert "+++ b/new.py" in diff and "--- a/old.py" in diff

    with pytest.raises(ValueError, match="does not exist"):
        apply_pr_changes(
            [
                {
                    "path": "missing.py",
                    "action": "modify",
                    "hunks": [{"old_text": "a", "new_text": "b"}],
                }
            ],
            {"missing.py": None},
        )
    with pytest.raises(ValueError, match="old_text not found"):
        apply_pr_changes(
            [
                {
                    "path": "a.py",
                    "action": "modify",
                    "hunks": [{"old_text": "nope", "new_text": "b"}],
                }
            ],
            {"a.py": "hello\n"},
        )
    with pytest.raises(ValueError, match="matched 2 times"):
        apply_pr_changes(
            [
                {
                    "path": "a.py",
                    "action": "modify",
                    "hunks": [{"old_text": "dup", "new_text": "x"}],
                }
            ],
            {"a.py": "dup\ndup\n"},
        )
    with pytest.raises(ValueError, match="already exists"):
        apply_pr_changes(
            [{"path": "a.py", "action": "create", "content": "x"}],
            {"a.py": "existing"},
        )
    with pytest.raises(ValueError, match="does not exist"):
        apply_pr_changes([{"path": "gone.py", "action": "delete"}], {"gone.py": None})

    # Bounds enforcement: file count, edits per file, and file size
    with pytest.raises(ValueError, match="Too many files"):
        apply_pr_changes(
            [
                {"path": f"f{i}.py", "action": "create", "content": "x\n"}
                for i in range(MAX_PR_FILES + 1)
            ],
            {},
        )
    with pytest.raises(ValueError, match="Too many edits"):
        apply_pr_changes(
            [
                {
                    "path": "a.py",
                    "action": "modify",
                    "hunks": [
                        {"old_text": "x", "new_text": "y"}
                        for _ in range(MAX_PR_EDITS_PER_FILE + 1)
                    ],
                }
            ],
            {"a.py": "x\n"},
        )
    with pytest.raises(ValueError, match="exceeds maximum size"):
        apply_pr_changes(
            [
                {
                    "path": "big.txt",
                    "action": "create",
                    "content": "a" * (MAX_PR_FILE_BYTES + 1),
                }
            ],
            {"big.txt": None},
        )


def test_require_caller_github_and_gitlab_token_refuses_deployment_token() -> None:
    settings = Settings(
        _env_file=None,
        github_token="ghp_deploy_secret_token",  # pragma: allowlist secret
        gitlab_token="glpat_deploy_secret_token",  # pragma: allowlist secret
    )
    with patch("rootcoz.config.get_settings", return_value=settings):
        with pytest.raises(GitHubDeploymentCredentialRefused, match="pull request"):
            require_caller_github_token(
                "ghp_deploy_secret_token"
            )  # pragma: allowlist secret
        require_caller_github_token(
            "ghp_caller_personal_token"
        )  # pragma: allowlist secret
        with pytest.raises(GitLabDeploymentCredentialRefused, match="GitLab issue"):
            require_caller_gitlab_token(
                "glpat_deploy_secret_token"
            )  # pragma: allowlist secret
        with pytest.raises(
            GitLabDeploymentCredentialRefused, match="GitLab merge request"
        ):
            require_caller_gitlab_token(
                "glpat_deploy_secret_token",  # pragma: allowlist secret
                resource="merge request",
            )
        require_caller_gitlab_token(
            "glpat_caller_personal_token"
        )  # pragma: allowlist secret


def _mock_async_client(handler):
    transport = httpx.MockTransport(handler)

    class _PatchedClient(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    return _PatchedClient


@pytest.mark.asyncio
@pytest.mark.parametrize("can_push", [True, False])
async def test_github_prepare_and_create_direct_and_fork(can_push: bool) -> None:
    calls: list[tuple[str, str]] = []
    encoded = base64.b64encode(b"value = 1\n").decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        path = request.url.path
        if request.method == "GET" and path == "/repos/org/app":
            return httpx.Response(
                200,
                json={"default_branch": "main", "permissions": {"push": can_push}},
            )
        if request.method == "GET" and path == "/user":
            return httpx.Response(200, json={"login": "alice"})
        if request.method == "GET" and path == "/repos/alice/app":
            return httpx.Response(404)
        if request.method == "GET" and path == "/repos/org/app/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "base111"}})
        if request.method == "GET" and path == "/repos/org/app/contents/foo.py":
            return httpx.Response(
                200, json={"type": "file", "size": 10, "content": encoded}
            )
        if request.method == "GET" and path == "/repos/org/app/git/trees/base111":
            return httpx.Response(
                200,
                json={
                    "sha": "base111",
                    "tree": [{"path": "foo.py", "mode": "100755", "type": "blob"}],
                    "truncated": False,
                },
            )
        if request.method == "GET" and path == "/repos/org/app/pulls":
            return httpx.Response(
                200,
                json=[
                    {
                        "number": 7,
                        "title": "Existing PR",
                        "html_url": "https://github.com/org/app/pull/7",
                        "state": "open",
                    }
                ],
            )
        if request.method == "POST" and path == "/repos/org/app/forks":
            return httpx.Response(201, json={"full_name": "alice/app"})
        if request.method == "POST" and path == "/repos/alice/app/merge-upstream":
            return httpx.Response(200, json={})
        if request.method == "GET" and path == "/repos/alice/app/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "base111"}})
        if request.method == "GET" and "/git/commits/" in path:
            return httpx.Response(200, json={"tree": {"sha": "tree000"}})
        if request.method == "POST" and path.endswith("/git/trees"):
            payload = json.loads(request.content.decode())
            assert payload["tree"][0]["mode"] == "100755"
            return httpx.Response(201, json={"sha": "tree222"})
        if request.method == "POST" and path.endswith("/git/commits"):
            payload = json.loads(request.content.decode())
            assert payload["message"] == "fix: custom commit message"
            return httpx.Response(201, json={"sha": "commit333"})
        if request.method == "POST" and path.endswith("/git/refs"):
            return httpx.Response(201, json={"ref": "refs/heads/fix/foo"})
        if request.method == "POST" and path == "/repos/org/app/pulls":
            payload = json.loads(request.content.decode())
            assert payload["draft"] is True
            assert "AI" in payload["body"] or "Assisted-by" in payload["body"]
            return httpx.Response(
                201,
                json={
                    "html_url": "https://github.com/org/app/pull/99",
                    "number": 99,
                    "title": "Fix foo",
                    "draft": True,
                },
            )
        raise AssertionError(f"Unexpected {request.method} {path}")

    with (
        patch("rootcoz.pr_creation.httpx.AsyncClient", _mock_async_client(handler)),
        patch(
            "rootcoz.config.get_settings",
            return_value=Settings(
                _env_file=None, github_token="ghp_server_only"
            ),  # pragma: allowlist secret
        ),
    ):
        plan = await prepare_github_pr(
            repo_url="https://github.com/org/app",
            head_branch="fix/foo",
            changes=[
                {
                    "path": "foo.py",
                    "action": "modify",
                    "hunks": [{"old_text": "value = 1", "new_text": "value = 2"}],
                }
            ],
            github_token="ghp_caller_tok",  # pragma: allowlist secret
        )
        # Strictly read-only during prepare
        assert all(method == "GET" for method, _ in calls)
        assert plan.using_fork is (not can_push)
        assert plan.fork_exists is can_push
        assert plan.head_repo == ("org/app" if can_push else "alice/app")
        assert plan.file_modes == {"foo.py": "100755"}
        assert len(plan.similar_prs) == 1

        created = await create_github_pr(
            plan=plan,
            title="Fix foo",
            body="Fixes value",
            github_token="ghp_caller_tok",  # pragma: allowlist secret
            commit_message="fix: custom commit message",
            draft=True,
            attribution=AiProvenance(ai_used=True),
        )
        assert created["url"] == "https://github.com/org/app/pull/99"
        assert created["number"] == 99
        assert created["using_fork"] is (not can_push)
        assert created["draft"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("access_level", [30, 20])
async def test_gitlab_prepare_and_create_direct_and_fork(access_level: int) -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode("ascii").split("?", 1)[0]
        calls.append((request.method, path))
        if request.method == "GET" and path == "/api/v4/projects/team%2Fapp":
            return httpx.Response(
                200,
                json={
                    "id": 42,
                    "default_branch": "main",
                    "permissions": {
                        "project_access": {"access_level": access_level},
                        "group_access": None,
                    },
                },
            )
        if request.method == "GET" and path == "/api/v4/user":
            return httpx.Response(200, json={"username": "bob"})
        if request.method == "GET" and path == "/api/v4/projects/42/forks":
            return httpx.Response(200, json=[])
        if (
            request.method == "GET"
            and path == "/api/v4/projects/42/repository/branches/main"
        ):
            return httpx.Response(200, json={"commit": {"id": "glbase111"}})
        if request.method == "GET" and path.endswith("/repository/branches/fix%2Ffoo"):
            return httpx.Response(404, json={"message": "404 Branch Not Found"})
        if request.method == "GET" and path == "/api/v4/projects/42/repository/tree":
            return httpx.Response(
                200,
                json=[{"path": "foo.py", "mode": "100644", "type": "blob"}],
            )
        if (
            request.method == "GET"
            and path == "/api/v4/projects/42/repository/files/foo.py/raw"
        ):
            return httpx.Response(200, text="value = 1\n")
        if request.method == "GET" and path == "/api/v4/projects/42/merge_requests":
            return httpx.Response(200, json=[])
        if request.method == "POST" and path == "/api/v4/projects/42/fork":
            return httpx.Response(
                201, json={"id": 84, "path_with_namespace": "bob/app"}
            )
        if request.method == "GET" and path == "/api/v4/projects/84":
            return httpx.Response(200, json={"id": 84, "import_status": "finished"})
        if request.method == "POST" and path.endswith("/repository/commits"):
            payload = json.loads(request.content.decode())
            assert payload["start_sha"] == "glbase111"
            assert "start_branch" not in payload
            return httpx.Response(201, json={"id": "glcommit222"})
        if request.method == "POST" and path.endswith("/merge_requests"):
            payload = json.loads(request.content.decode())
            assert payload["title"] == "Draft: Fix foo"
            assert (
                "AI" in payload["description"]
                or "Assisted-by" in payload["description"]
            )
            if access_level < 30:
                assert payload["target_project_id"] == 42
            return httpx.Response(
                201,
                json={
                    "web_url": "http://gitlab.local:8080/team/app/-/merge_requests/12",
                    "iid": 12,
                    "title": "Draft: Fix foo",
                },
            )
        raise AssertionError(f"Unexpected {request.method} {path}")

    with (
        patch("rootcoz.pr_creation.httpx.AsyncClient", _mock_async_client(handler)),
        patch(
            "rootcoz.config.get_settings",
            return_value=Settings(
                _env_file=None, gitlab_token="glpat-server-only"
            ),  # pragma: allowlist secret
        ),
    ):
        plan = await prepare_gitlab_mr(
            repo_url="http://gitlab.local:8080/team/app",
            gitlab_url="http://gitlab.local:8080",
            head_branch="fix/foo",
            changes=[
                {
                    "path": "foo.py",
                    "action": "modify",
                    "hunks": [{"old_text": "value = 1", "new_text": "value = 2"}],
                }
            ],
            gitlab_token="glpat-caller-tok",  # pragma: allowlist secret
        )
        assert all(method == "GET" for method, _ in calls)
        assert plan.using_fork is (access_level < 30)
        assert plan.target_project_id == 42

        created = await create_gitlab_mr(
            plan=plan,
            gitlab_url="http://gitlab.local:8080",
            title="Fix foo",
            body="Fixes value",
            gitlab_token="glpat-caller-tok",  # pragma: allowlist secret
            draft=True,
            attribution=AiProvenance(ai_used=True),
        )
        assert created["url"] == "http://gitlab.local:8080/team/app/-/merge_requests/12"
        assert created["number"] == 12
        assert created["using_fork"] is (access_level < 30)


@pytest.mark.asyncio
async def test_chat_issue_gitlab_and_chat_pr_endpoints_e2e_api(
    temp_db_path: Path,
) -> None:
    env = {
        "GITLAB_URL": "http://gitlab.local:8080",
        "ENABLE_GITLAB_ISSUES": "true",
        "ENABLE_LLM_ASSISTED_FIX": "true",
        "TESTS_REPO_URL": "https://github.com/org/tests",
    }
    fake_plan = PreparedPrPlan(
        target="github",
        target_repo="org/product",
        target_repo_url="https://github.com/org/product",
        head_repo="alice/product",
        head_repo_url="https://github.com/alice/product",
        base_branch="main",
        base_sha="abc123",
        head_branch="fix/timeout",
        using_fork=True,
        fork_exists=False,
        target_project_id=None,
        fork_project_id=None,
        unified_diff="--- a/foo.py\n+++ b/foo.py\n@@ -1 +1 @@\n-old\n+new\n",
        resolved_files={"foo.py": "new\n"},
        similar_prs=[
            {
                "number": 7,
                "title": "Existing PR",
                "url": "https://github.com/org/product/pull/7",
                "status": "open",
            }
        ],
        file_actions={"foo.py": "update"},
    )

    for client in make_app_client(temp_db_path, env):
        # Register an admin first so alice stays a non-admin reviewer.
        client.post("/api/auth/register", json={"username": "boss"})
        _, api_key = await storage.create_user("alice", role="reviewer")
        headers = {"Authorization": f"Bearer {api_key}"}
        await storage.save_user_tokens(
            "alice",
            github_token="ghp_alice_personal",  # pragma: allowlist secret
            gitlab_token="glpat-alice-personal",  # pragma: allowlist secret
        )
        job_id = "11111111-2222-3333-4444-555555555555"
        await storage.save_result(
            job_id,
            status="completed",
            result={
                "job_name": "ci",
                "build_number": 1,
                "request_params": {
                    "tests_repo_url": "https://github.com/org/tests",
                    "issue_repo_url": "http://gitlab.local:8080/team/issues",
                    "fix_target_repos": [
                        {"name": "product", "url": "https://github.com/org/product"}
                    ],
                },
            },
        )

        # 1. Chat issue with target="gitlab" resolves issue_repo_url from job
        with patch.object(
            main,
            "create_gitlab_issue",
            AsyncMock(
                return_value={
                    "url": "http://gitlab.local:8080/team/issues/-/issues/5",
                    "number": 5,
                    "title": "Flaky test",
                }
            ),
        ) as mock_gl_issue:
            prop = client.post(
                "/api/chat-issue/propose",
                json={
                    "target": "gitlab",
                    "title": "Flaky test",
                    "body": "Details",
                    "job_id": job_id,
                },
                headers=headers,
            )
            assert prop.status_code == 201, prop.text
            pdata = prop.json()
            assert pdata["repo"] == "team/issues"

            # Non-admin cannot escape job's GitLab allow-list (with OR without chat-tool header)
            for extra_hdrs in ({}, {"X-Rootcoz-Chat-Tool": "1"}):
                escaped = client.post(
                    "/api/chat-issue/propose",
                    json={
                        "target": "gitlab",
                        "title": "Escape",
                        "body": "Body",
                        "repo": "other/project",
                        "job_id": job_id,
                        "conversation": job_id,
                    },
                    headers={**headers, **extra_hdrs},
                )
                assert escaped.status_code == 400
                assert "not available" in escaped.json()["detail"].lower()

            # Defense-in-depth: X-RootCoz-Chat-Tool: 1 with empty conversation is rejected
            no_conv_issue = client.post(
                "/api/chat-issue/propose",
                json={
                    "target": "gitlab",
                    "title": "No conv",
                    "body": "Body",
                    "job_id": job_id,
                },
                headers={**headers, "X-RootCoz-Chat-Tool": "1"},
            )
            assert no_conv_issue.status_code == 400
            assert "conversation" in no_conv_issue.json()["detail"].lower()

            created_issue = client.post(
                "/api/chat-issue",
                json={
                    "target": "gitlab",
                    "title": "Flaky test",
                    "body": "Details",
                    "job_id": job_id,
                    "confirmation_id": pdata["confirmation_id"],
                    "confirmation_code": pdata["confirmation_code"],
                },
                headers=headers,
            )
            assert created_issue.status_code == 201, created_issue.text
            assert created_issue.json()["number"] == 5
            mock_gl_issue.assert_awaited_once()

        # 2. Chat PR propose -> consent gate -> create -> audit row
        with (
            patch.object(main, "prepare_github_pr", AsyncMock(return_value=fake_plan)),
            patch.object(
                main,
                "create_github_pr",
                AsyncMock(
                    return_value={
                        "url": "https://github.com/org/product/pull/101",
                        "number": 101,
                        "title": "Increase timeout",
                        "head_branch": "fix/timeout",
                        "base_branch": "main",
                        "head_repo": "alice/product",
                        "target_repo": "org/product",
                        "using_fork": True,
                        "draft": False,
                    }
                ),
            ) as mock_gh_pr,
        ):
            pr_prop = client.post(
                "/api/chat-pr/propose",
                json={
                    "target": "github",
                    "repo": "org/product",
                    "title": "Increase timeout",
                    "body": "Fixes flaky timeout",
                    "head_branch": "fix/timeout",
                    "job_id": job_id,
                    "conversation": job_id,
                    "changes": [
                        {
                            "path": "foo.py",
                            "action": "modify",
                            "hunks": [{"old_text": "old", "new_text": "new"}],
                        }
                    ],
                },
                headers=headers,
            )
            assert pr_prop.status_code == 201, pr_prop.text
            pr_data = pr_prop.json()
            assert pr_data["target_repo"] == "org/product"
            assert pr_data["draft"] is True
            assert "Proposal id:" not in pr_data["preview"]
            assert "Confirmation code:" in pr_data["preview"]
            assert "Open PRs on org/product (showing up to 10):" in pr_data["preview"]

            # Creating before user replies with code in conversation is refused
            unconfirmed = client.post(
                "/api/chat-pr",
                json={
                    "target": "github",
                    "repo": "org/product",
                    "title": "Increase timeout",
                    "body": "Fixes flaky timeout",
                    "head_branch": "fix/timeout",
                    "job_id": job_id,
                    "confirmation_id": pr_data["confirmation_id"],
                    "confirmation_code": pr_data["confirmation_code"],
                },
                headers=headers,
            )
            assert unconfirmed.status_code == 400
            mock_gh_pr.assert_not_awaited()

            # User replies with confirmation code in chat -> succeeds
            await storage.add_chat_message(
                job_id,
                role="user",
                content=pr_data["confirmation_code"],
                username="alice",
            )
            created_pr = client.post(
                "/api/chat-pr",
                json={
                    "target": "github",
                    "repo": "org/product",
                    "title": "Increase timeout",
                    "body": "Fixes flaky timeout",
                    "head_branch": "fix/timeout",
                    "job_id": job_id,
                    "confirmation_id": pr_data["confirmation_id"],
                    "confirmation_code": pr_data["confirmation_code"],
                },
                headers=headers,
            )
            assert created_pr.status_code == 201, created_pr.text
            assert created_pr.json()["url"] == "https://github.com/org/product/pull/101"
            mock_gh_pr.assert_awaited_once()

            audit_rows = (await storage.list_audit_events(action="pr.create"))["events"]
            success_rows = [r for r in audit_rows if r["outcome"] == "success"]
            propose_row = next(
                r for r in success_rows if r["details"].get("step") == "propose"
            )
            assert propose_row["details"]["repo"] == "org/product"
            assert propose_row["details"]["head_repo"] == "alice/product"
            assert propose_row["details"]["draft"] is True
            assert "Fixes flaky timeout" not in str(propose_row)
            assert "ghp_alice_personal" not in str(propose_row)

            create_row = next(r for r in success_rows if "url" in r["details"])
            assert (
                create_row["details"]["url"]
                == "https://github.com/org/product/pull/101"
            )
            assert "Fixes flaky timeout" not in str(create_row)
            assert "ghp_alice_personal" not in str(create_row)


@pytest.mark.asyncio
async def test_chat_pr_feature_toggle_bootstrap_admin_and_deployment_token_guards(
    temp_db_path: Path,
) -> None:
    """Chat PR endpoints enforce feature toggles, non-bootstrap callers, and caller-only tokens."""
    admin_key = "test-admin-key-16chars"  # pragma: allowlist secret
    env = {
        "ADMIN_KEY": admin_key,
        "GITLAB_URL": "http://gitlab.local:8080",
        "GITHUB_TOKEN": "ghp_deploy_server_tok",  # pragma: allowlist secret
        "ENABLE_LLM_ASSISTED_FIX": "false",
        "TESTS_REPO_URL": "https://github.com/org/tests",
    }
    job_id = "job-pr-guard"
    pr_payload = {
        "target": "github",
        "title": "Test PR",
        "body": "Body",
        "head_branch": "fix/guard",
        "job_id": job_id,
        "changes": [{"path": "a.py", "action": "create", "content": "x = 1\n"}],
    }
    for client in make_app_client(temp_db_path, env):
        client.post("/api/auth/register", json={"username": "boss"})
        _, api_key = await storage.create_user("alice", role="reviewer")
        headers = {"Authorization": f"Bearer {api_key}"}
        await storage.save_result(
            job_id,
            status="completed",
            result={
                "job_name": "ci",
                "build_number": 1,
                "request_params": {
                    "tests_repo_url": "https://github.com/org/tests",
                    "fix_target_repos": [
                        {"name": "tests", "url": "https://github.com/org/tests"}
                    ],
                },
            },
        )

        # Disabled feature toggle refuses both github and gitlab proposals with 403
        for target in ("github", "gitlab"):
            resp = client.post(
                "/api/chat-pr/propose",
                json={**pr_payload, "target": target},
                headers=headers,
            )
            assert resp.status_code == 403
            detail = resp.json()["detail"]
            assert "Enable LLM-Assisted Fix" in detail
            assert "AI & Workflows → LLM-Assisted Fix" in detail

        # Enable LLM-Assisted Fix; bootstrap admin (Bearer ADMIN_API_KEY, no user account) must be refused
        admin_headers = {"Authorization": f"Bearer {admin_key}"}
        toggle_resp = client.put(
            "/api/admin/settings",
            json={"settings": {"enable_llm_assisted_fix": "true"}},
            headers=admin_headers,
        )
        assert toggle_resp.status_code == 200, toggle_resp.text
        boot = client.post(
            "/api/chat-pr/propose",
            json=pr_payload,
            headers=admin_headers,
        )
        assert boot.status_code == 400
        assert (
            "personal" in boot.json()["detail"].lower()
            or "account" in boot.json()["detail"].lower()
        )

        # Caller whose saved token equals the deployment GITHUB_TOKEN is refused EARLY on propose
        # AND audited with outcome="denied"
        await storage.save_user_tokens(
            "alice",
            github_token="ghp_deploy_server_tok",  # pragma: allowlist secret
        )
        fake_plan = PreparedPrPlan(
            target="github",
            target_repo="org/tests",
            target_repo_url="https://github.com/org/tests",
            head_repo="org/tests",
            head_repo_url="https://github.com/org/tests",
            base_branch="main",
            base_sha="abc123",
            head_branch="fix/guard",
            using_fork=False,
            fork_exists=True,
            target_project_id=None,
            fork_project_id=None,
            unified_diff="+++ b/a.py\n+x = 1\n",
            resolved_files={"a.py": "x = 1\n"},
            similar_prs=[],
            file_actions={"a.py": "create"},
        )
        with patch(
            "rootcoz.main.prepare_github_pr",
            AsyncMock(return_value=fake_plan),
        ):
            early_refused = client.post(
                "/api/chat-pr/propose", json=pr_payload, headers=headers
            )
        assert early_refused.status_code == 400
        assert "deployment" in early_refused.json()["detail"].lower()
        pr_audit = (await storage.list_audit_events(action="pr.create"))["events"]
        assert any(
            row["outcome"] == "denied" and row["details"].get("step") == "propose"
            for row in pr_audit
        )

        # If caller switches to a personal token to propose, then swaps back to the deployment
        # token before create, create ALSO refuses and audits outcome="denied"
        await storage.save_user_tokens(
            "alice",
            github_token="ghp_alice_personal_ok",  # pragma: allowlist secret
        )
        with patch(
            "rootcoz.main.prepare_github_pr",
            AsyncMock(return_value=fake_plan),
        ):
            prop = client.post("/api/chat-pr/propose", json=pr_payload, headers=headers)
        assert prop.status_code == 201, prop.text
        prop_data = prop.json()

        await storage.save_user_tokens(
            "alice",
            github_token="ghp_deploy_server_tok",  # pragma: allowlist secret
        )
        deploy_tok = client.post(
            "/api/chat-pr",
            json={
                "target": "github",
                "title": "Test PR",
                "body": "Body",
                "head_branch": "fix/guard",
                "job_id": job_id,
                "confirmation_id": prop_data["confirmation_id"],
                "confirmation_code": prop_data["confirmation_code"],
            },
            headers=headers,
        )
        assert deploy_tok.status_code == 400
        assert "deployment" in deploy_tok.json()["detail"].lower()
        pr_audit2 = (await storage.list_audit_events(action="pr.create"))["events"]
        assert any(
            row["outcome"] == "denied" and row["details"].get("step") == "create"
            for row in pr_audit2
        )


@pytest.mark.asyncio
async def test_explicit_fork_validation_sha_pinning_polling_and_symlink_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify explicit fork checks, fork SHA pinning, polling timeouts, and GitLab symlink rejection."""
    from rootcoz import pr_creation

    monkeypatch.setattr(pr_creation, "_FORK_POLL_ATTEMPTS", 2)
    monkeypatch.setattr(pr_creation, "_FORK_POLL_DELAY_SECONDS", 0.0)
    settings = Settings(_env_file=None)
    changes = [
        {
            "path": "foo.py",
            "action": "modify",
            "hunks": [{"old_text": "a = 1", "new_text": "a = 2"}],
        }
    ]

    # 1. GitHub explicit fork_repo_url: 404, non-fork parent, and no push access all raise ValueError
    for fork_resp in (
        httpx.Response(404),
        httpx.Response(
            200,
            json={
                "parent": {"full_name": "other/unrelated"},
                "permissions": {"push": True},
            },
        ),
        httpx.Response(
            200,
            json={
                "parent": {"full_name": "org/app"},
                "permissions": {"push": False},
            },
        ),
    ):

        def _gh_fork_handler(
            request: httpx.Request, resp: httpx.Response = fork_resp
        ) -> httpx.Response:
            if request.url.path == "/repos/org/app":
                return httpx.Response(
                    200, json={"default_branch": "main", "permissions": {"push": True}}
                )
            if request.url.path == "/repos/alice/app":
                return resp
            raise AssertionError(f"Unexpected {request.method} {request.url.path}")

        with (
            patch(
                "rootcoz.pr_creation.httpx.AsyncClient",
                _mock_async_client(_gh_fork_handler),
            ),
            patch("rootcoz.config.get_settings", return_value=settings),
            pytest.raises(ValueError),
        ):
            await prepare_github_pr(
                repo_url="https://github.com/org/app",
                head_branch="fix/x",
                changes=changes,
                github_token="ghp_caller",  # pragma: allowlist secret
                fork_repo_url="https://github.com/alice/app",
            )

    # 2. GitHub fork SHA mismatch & 202 polling timeout both raise clear ValueError
    fork_plan = PreparedPrPlan(
        target="github",
        target_repo="org/app",
        target_repo_url="https://github.com/org/app",
        head_repo="alice/app",
        head_repo_url="https://github.com/alice/app",
        base_branch="main",
        base_sha="base111",
        head_branch="fix/x",
        using_fork=True,
        fork_exists=True,
        target_project_id=None,
        fork_project_id=None,
        unified_diff="diff",
        resolved_files={"foo.py": "a = 2\n"},
    )

    def _stale_fork_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/alice/app/merge-upstream":
            return httpx.Response(200, json={})
        if request.url.path == "/repos/alice/app/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "stale999"}})
        raise AssertionError(f"Unexpected {request.method} {request.url.path}")

    with (
        patch(
            "rootcoz.pr_creation.httpx.AsyncClient",
            _mock_async_client(_stale_fork_handler),
        ),
        patch("rootcoz.config.get_settings", return_value=settings),
        pytest.raises(ValueError, match="Sync your fork"),
    ):
        await create_github_pr(
            plan=fork_plan,
            title="Fix",
            body="Body",
            github_token="ghp_caller",  # pragma: allowlist secret
        )

    fork_plan_new = PreparedPrPlan(**{**fork_plan.__dict__, "fork_exists": False})

    def _gh_timeout_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/repos/org/app/forks":
            return httpx.Response(202, json={"full_name": "alice/app"})
        if request.method == "GET" and request.url.path == "/repos/alice/app":
            return httpx.Response(404)
        raise AssertionError(f"Unexpected {request.method} {request.url.path}")

    with (
        patch(
            "rootcoz.pr_creation.httpx.AsyncClient",
            _mock_async_client(_gh_timeout_handler),
        ),
        patch("rootcoz.config.get_settings", return_value=settings),
        pytest.raises(ValueError, match="Timed out waiting for GitHub fork"),
    ):
        await create_github_pr(
            plan=fork_plan_new,
            title="Fix",
            body="Body",
            github_token="ghp_caller",  # pragma: allowlist secret
        )

    # 3. GitLab explicit fork_repo_url: 404, wrong forked_from_project, low access_level
    for fork_resp in (
        httpx.Response(404),
        httpx.Response(
            200,
            json={
                "id": 99,
                "forked_from_project": {"id": 999},
                "permissions": {"project_access": {"access_level": 40}},
            },
        ),
        httpx.Response(
            200,
            json={
                "id": 99,
                "forked_from_project": {"id": 42},
                "permissions": {"project_access": {"access_level": 20}},
            },
        ),
    ):

        def _gl_fork_handler(
            request: httpx.Request, resp: httpx.Response = fork_resp
        ) -> httpx.Response:
            path = request.url.raw_path.decode("ascii").split("?", 1)[0]
            if path == "/api/v4/projects/team%2Fapp":
                return httpx.Response(
                    200,
                    json={
                        "id": 42,
                        "default_branch": "main",
                        "permissions": {"project_access": {"access_level": 40}},
                    },
                )
            if path == "/api/v4/projects/bob%2Fapp":
                return resp
            raise AssertionError(f"Unexpected {request.method} {path}")

        with (
            patch(
                "rootcoz.pr_creation.httpx.AsyncClient",
                _mock_async_client(_gl_fork_handler),
            ),
            patch("rootcoz.config.get_settings", return_value=settings),
            pytest.raises(ValueError),
        ):
            await prepare_gitlab_mr(
                repo_url="http://gitlab.local:8080/team/app",
                gitlab_url="http://gitlab.local:8080",
                head_branch="fix/x",
                changes=changes,
                gitlab_token="glpat_caller",  # pragma: allowlist secret
                fork_repo_url="http://gitlab.local:8080/bob/app",
            )

    # 4. GitLab symlink rejection (mode 120000) in prepare_gitlab_mr
    def _gl_symlink_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode("ascii").split("?", 1)[0]
        if path == "/api/v4/projects/team%2Fapp":
            return httpx.Response(
                200,
                json={
                    "id": 42,
                    "default_branch": "main",
                    "permissions": {"project_access": {"access_level": 40}},
                },
            )
        if path == "/api/v4/projects/42/repository/branches/main":
            return httpx.Response(200, json={"commit": {"id": "glbase111"}})
        if path == "/api/v4/projects/42/repository/tree":
            return httpx.Response(
                200,
                json=[{"path": "foo.py", "mode": "120000", "type": "blob"}],
            )
        raise AssertionError(f"Unexpected {request.method} {path}")

    with (
        patch(
            "rootcoz.pr_creation.httpx.AsyncClient",
            _mock_async_client(_gl_symlink_handler),
        ),
        patch("rootcoz.config.get_settings", return_value=settings),
        pytest.raises(ValueError, match="not a regular file"),
    ):
        await prepare_gitlab_mr(
            repo_url="http://gitlab.local:8080/team/app",
            gitlab_url="http://gitlab.local:8080",
            head_branch="fix/x",
            changes=changes,
            gitlab_token="glpat_caller",  # pragma: allowlist secret
        )

    # 5. GitLab moved base branch & fork import failure/timeout in create_gitlab_mr
    gl_plan = PreparedPrPlan(
        target="gitlab",
        target_repo="team/app",
        target_repo_url="http://gitlab.local:8080/team/app",
        head_repo="bob/app",
        head_repo_url="http://gitlab.local:8080/bob/app",
        base_branch="main",
        base_sha="glbase111",
        head_branch="fix/x",
        using_fork=True,
        fork_exists=False,
        target_project_id=42,
        fork_project_id=None,
        unified_diff="diff",
        resolved_files={"foo.py": "a = 2\n"},
        file_actions={"foo.py": "update"},
    )

    def _gl_moved_base_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode("ascii").split("?", 1)[0]
        if path == "/api/v4/projects/42/repository/branches/main":
            return httpx.Response(200, json={"commit": {"id": "glmoved999"}})
        raise AssertionError(f"Unexpected {request.method} {path}")

    with (
        patch(
            "rootcoz.pr_creation.httpx.AsyncClient",
            _mock_async_client(_gl_moved_base_handler),
        ),
        patch("rootcoz.config.get_settings", return_value=settings),
        pytest.raises(ValueError, match="moved from glbase111"),
    ):
        await create_gitlab_mr(
            plan=gl_plan,
            gitlab_url="http://gitlab.local:8080",
            title="Fix",
            body="Body",
            gitlab_token="glpat_caller",  # pragma: allowlist secret
        )

    for import_status, match in (("failed", "import failed"), ("started", "Timed out")):

        def _gl_poll_handler(
            request: httpx.Request, status: str = import_status
        ) -> httpx.Response:
            path = request.url.raw_path.decode("ascii").split("?", 1)[0]
            if path == "/api/v4/projects/42/repository/branches/main":
                return httpx.Response(200, json={"commit": {"id": "glbase111"}})
            if request.method == "POST" and path == "/api/v4/projects/42/fork":
                return httpx.Response(
                    201, json={"id": 84, "path_with_namespace": "bob/app"}
                )
            if request.method == "GET" and path == "/api/v4/projects/84":
                return httpx.Response(200, json={"id": 84, "import_status": status})
            raise AssertionError(f"Unexpected {request.method} {path}")

        with (
            patch(
                "rootcoz.pr_creation.httpx.AsyncClient",
                _mock_async_client(_gl_poll_handler),
            ),
            patch("rootcoz.config.get_settings", return_value=settings),
            pytest.raises(ValueError, match=match),
        ):
            await create_gitlab_mr(
                plan=gl_plan,
                gitlab_url="http://gitlab.local:8080",
                title="Fix",
                body="Body",
                gitlab_token="glpat_caller",  # pragma: allowlist secret
            )


@pytest.mark.asyncio
async def test_fetch_rootcoz_prompt_file_override_never_uses_deployment_token() -> None:
    """Override repo outside tests_repo_url/additional_repos must never attach deployment tokens."""
    seen_headers: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append((str(request.url), request.headers.get("authorization")))
        return httpx.Response(404)

    settings = Settings(
        _env_file=None,
        github_token="ghp_deploy_secret",  # pragma: allowlist secret
        gitlab_url="http://gitlab.local:8080",
        gitlab_token="glpat_deploy_secret",  # pragma: allowlist secret
    )
    result_data = {
        "request_params": {
            "tests_repo_url": "https://github.com/org/run-tests",
            "additional_repos": [
                {"name": "lib", "url": "https://github.com/org/run-lib"}
            ],
        }
    }

    with patch("rootcoz.main.httpx.AsyncClient", _mock_async_client(handler)):
        # Unrelated override without personal token -> unauthenticated on override, deploy token on tests_repo
        await main._fetch_rootcoz_prompt_file(
            settings,
            result_data,
            "ROOTCOZ_PR_PROMPT.md",
            repo_url_override="https://github.com/unrelated/private-repo",
            user_tokens={},
        )
        assert seen_headers[0][0].startswith(
            "https://api.github.com/repos/unrelated/private-repo/"
        )
        assert seen_headers[0][1] is None
        assert seen_headers[1][0].startswith(
            "https://api.github.com/repos/org/run-tests/"
        )
        assert seen_headers[1][1] == "Bearer ghp_deploy_secret"

        # Unrelated override WITH personal token -> uses caller's personal token ONLY
        seen_headers.clear()
        await main._fetch_rootcoz_prompt_file(
            settings,
            result_data,
            "ROOTCOZ_PR_PROMPT.md",
            repo_url_override="https://github.com/unrelated/private-repo",
            user_tokens={
                "github_token": "ghp_caller_personal"
            },  # pragma: allowlist secret
        )
        assert seen_headers[0][1] == "Bearer ghp_caller_personal"

        # Override that IS in additional_repos -> allowed to use deployment read token
        seen_headers.clear()
        await main._fetch_rootcoz_prompt_file(
            settings,
            result_data,
            "ROOTCOZ_PR_PROMPT.md",
            repo_url_override="https://github.com/org/run-lib",
            user_tokens={},
        )
        assert seen_headers[0][0].startswith(
            "https://api.github.com/repos/org/run-lib/"
        )
        assert seen_headers[0][1] == "Bearer ghp_deploy_secret"

    # GitLab override never passes settings.gitlab_token when unrelated
    captured_gl_tokens: list[str] = []

    async def fake_fetch_gl(repo_url, file_path, gitlab_url, token, **kwargs):
        captured_gl_tokens.append(token)

    with patch.object(main, "fetch_gitlab_raw_file", fake_fetch_gl):
        await main._fetch_rootcoz_prompt_file(
            settings,
            result_data,
            "ROOTCOZ_PR_PROMPT.md",
            repo_url_override="http://gitlab.local:8080/unrelated/private",
            user_tokens={},
        )
        assert captured_gl_tokens == [""]

        captured_gl_tokens.clear()
        await main._fetch_rootcoz_prompt_file(
            settings,
            result_data,
            "ROOTCOZ_PR_PROMPT.md",
            repo_url_override="http://gitlab.local:8080/unrelated/private",
            user_tokens={
                "gitlab_token": "glpat_caller_personal"
            },  # pragma: allowlist secret
        )
        assert captured_gl_tokens == ["glpat_caller_personal"]


@pytest.mark.asyncio
async def test_create_chat_issue_records_denied_on_gitlab_deployment_token(
    temp_db_path: Path,
) -> None:
    """create_chat_issue audits outcome='denied' when GitLab deployment credential is refused."""
    env = {
        "GITLAB_URL": "http://gitlab.local:8080",
        "GITLAB_TOKEN": "glpat_deploy_only_tok",  # pragma: allowlist secret
        "ENABLE_GITLAB_ISSUES": "true",
    }
    job_id = "job-gl-deny-audit"
    for client in make_app_client(temp_db_path, env):
        client.post("/api/auth/register", json={"username": "boss"})
        _, api_key = await storage.create_user("alice", role="reviewer")
        headers = {"Authorization": f"Bearer {api_key}"}
        await storage.save_user_tokens(
            "alice",
            gitlab_token="glpat_deploy_only_tok",  # pragma: allowlist secret
        )
        await storage.save_result(
            job_id,
            status="completed",
            result={
                "job_name": "ci",
                "build_number": 1,
                "request_params": {
                    "issue_repo_url": "http://gitlab.local:8080/team/issues",
                },
            },
        )
        prop = client.post(
            "/api/chat-issue/propose",
            json={
                "target": "gitlab",
                "title": "Test issue",
                "body": "Body",
                "job_id": job_id,
            },
            headers=headers,
        )
        assert prop.status_code == 201, prop.text
        pdata = prop.json()

        created = client.post(
            "/api/chat-issue",
            json={
                "target": "gitlab",
                "title": "Test issue",
                "body": "Body",
                "job_id": job_id,
                "confirmation_id": pdata["confirmation_id"],
                "confirmation_code": pdata["confirmation_code"],
            },
            headers=headers,
        )
        assert created.status_code == 400
        assert "deployment" in created.json()["detail"].lower()
        audit_rows = (await storage.list_audit_events(action="issue.create"))["events"]
        assert any(
            row["outcome"] == "denied" and row["details"].get("step") == "create"
            for row in audit_rows
        )


@pytest.mark.asyncio
async def test_create_gitlab_mr_refuses_existing_head_branch() -> None:
    settings = Settings(
        _env_file=None,
        gitlab_token="glpat-server-only",  # pragma: allowlist secret
    )
    gl_plan = PreparedPrPlan(
        target="gitlab",
        target_repo="team/app",
        target_repo_url="http://gitlab.local:8080/team/app",
        head_repo="team/app",
        head_repo_url="http://gitlab.local:8080/team/app",
        base_branch="main",
        base_sha="glbase111",
        head_branch="fix/existing",
        using_fork=False,
        fork_exists=True,
        target_project_id=42,
        fork_project_id=None,
        unified_diff="diff",
        resolved_files={"foo.py": "value = 2\n"},
        file_actions={"foo.py": "update"},
    )
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode("ascii").split("?", 1)[0]
        calls.append((request.method, path))
        if (
            request.method == "GET"
            and path == "/api/v4/projects/42/repository/branches/main"
        ):
            return httpx.Response(200, json={"commit": {"id": "glbase111"}})
        if (
            request.method == "GET"
            and path == "/api/v4/projects/42/repository/branches/fix%2Fexisting"
        ):
            return httpx.Response(
                200, json={"name": "fix/existing", "commit": {"id": "existing999"}}
            )
        raise AssertionError(f"Unexpected {request.method} {path}")

    with (
        patch("rootcoz.pr_creation.httpx.AsyncClient", _mock_async_client(handler)),
        patch("rootcoz.config.get_settings", return_value=settings),
        pytest.raises(ValueError, match="already exists"),
    ):
        await create_gitlab_mr(
            plan=gl_plan,
            gitlab_url="http://gitlab.local:8080",
            title="Fix",
            body="Body",
            gitlab_token="glpat-caller-tok",  # pragma: allowlist secret
        )

    assert not any(path.endswith("/repository/commits") for _, path in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_mode", ["120000", "160000"])
async def test_prepare_github_pr_rejects_symlink_even_when_contents_reports_file(
    bad_mode: str,
) -> None:
    encoded = base64.b64encode(b"target.py\n").decode("ascii")
    settings = Settings(
        _env_file=None,
        github_token="ghp_server_only",  # pragma: allowlist secret
    )

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/repos/org/app":
            return httpx.Response(
                200,
                json={"default_branch": "main", "permissions": {"push": True}},
            )
        if request.method == "GET" and path == "/repos/org/app/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "base111"}})
        if request.method == "GET" and path == "/repos/org/app/git/trees/base111":
            return httpx.Response(
                200,
                json={
                    "sha": "base111",
                    "tree": [{"path": "link.py", "mode": bad_mode, "type": "blob"}],
                    "truncated": False,
                },
            )
        if request.method == "GET" and path == "/repos/org/app/contents/link.py":
            return httpx.Response(
                200, json={"type": "file", "size": 10, "content": encoded}
            )
        raise AssertionError(f"Unexpected {request.method} {path}")

    with (
        patch("rootcoz.pr_creation.httpx.AsyncClient", _mock_async_client(handler)),
        patch("rootcoz.config.get_settings", return_value=settings),
        pytest.raises(ValueError, match=f"not a regular file.*{bad_mode}"),
    ):
        await prepare_github_pr(
            repo_url="https://github.com/org/app",
            head_branch="fix/link",
            changes=[
                {
                    "path": "link.py",
                    "action": "modify",
                    "hunks": [{"old_text": "target.py", "new_text": "other.py"}],
                }
            ],
            github_token="ghp_caller_tok",  # pragma: allowlist secret
        )


@pytest.mark.asyncio
async def test_prepare_github_pr_tree_fallback_and_fail_closed() -> None:
    """Recursive tree failure falls back to per-parent fetch and fails closed if unresolved."""
    encoded = base64.b64encode(b"#!/bin/sh\necho old\n").decode("ascii")
    settings = Settings(
        _env_file=None,
        github_token="ghp_server_only",  # pragma: allowlist secret
    )

    # 1. Recursive 409 falls back to per-parent tree fetch and preserves 100755
    tree_calls: list[tuple[str, str]] = []

    def fallback_ok_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        query = request.url.query.decode("ascii")
        if request.method == "GET" and path == "/repos/org/app":
            return httpx.Response(
                200,
                json={"default_branch": "main", "permissions": {"push": True}},
            )
        if request.method == "GET" and path == "/repos/org/app/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "base111"}})
        if request.method == "GET" and path.startswith("/repos/org/app/git/trees/"):
            tree_calls.append((path, query))
            if path == "/repos/org/app/git/trees/base111" and query == "recursive=1":
                return httpx.Response(409, json={"message": "Git Repository too large"})
            if path == "/repos/org/app/git/trees/base111:scripts" and not query:
                return httpx.Response(
                    200,
                    json={
                        "sha": "tree-scripts",
                        "tree": [{"path": "run.sh", "mode": "100755", "type": "blob"}],
                        "truncated": False,
                    },
                )
            if path == "/repos/org/app/git/trees/base111" and not query:
                return httpx.Response(
                    200,
                    json={
                        "sha": "base111",
                        "tree": [{"path": "root.sh", "mode": "100755", "type": "blob"}],
                        "truncated": False,
                    },
                )
        if request.method == "GET" and path in {
            "/repos/org/app/contents/scripts/run.sh",
            "/repos/org/app/contents/root.sh",
        }:
            return httpx.Response(
                200, json={"type": "file", "size": 19, "content": encoded}
            )
        if request.method == "GET" and path == "/repos/org/app/pulls":
            return httpx.Response(200, json=[])
        raise AssertionError(f"Unexpected {request.method} {path}?{query}")

    with (
        patch(
            "rootcoz.pr_creation.httpx.AsyncClient",
            _mock_async_client(fallback_ok_handler),
        ),
        patch("rootcoz.config.get_settings", return_value=settings),
    ):
        plan = await prepare_github_pr(
            repo_url="https://github.com/org/app",
            head_branch="fix/fallback",
            changes=[
                {
                    "path": "scripts/run.sh",
                    "action": "modify",
                    "hunks": [{"old_text": "echo old", "new_text": "echo new"}],
                },
                {
                    "path": "root.sh",
                    "action": "modify",
                    "hunks": [{"old_text": "echo old", "new_text": "echo new"}],
                },
            ],
            github_token="ghp_caller_tok",  # pragma: allowlist secret
        )

    assert plan.file_modes == {"scripts/run.sh": "100755", "root.sh": "100755"}
    assert ("/repos/org/app/git/trees/base111", "recursive=1") in tree_calls
    assert ("/repos/org/app/git/trees/base111:scripts", "") in tree_calls
    assert ("/repos/org/app/git/trees/base111", "") in tree_calls

    # 2. Recursive 409 falls back to per-parent tree fetch and rejects 120000 symlink
    def fallback_symlink_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        query = request.url.query.decode("ascii")
        if request.method == "GET" and path == "/repos/org/app":
            return httpx.Response(
                200,
                json={"default_branch": "main", "permissions": {"push": True}},
            )
        if request.method == "GET" and path == "/repos/org/app/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "base111"}})
        if (
            request.method == "GET"
            and path == "/repos/org/app/git/trees/base111"
            and query == "recursive=1"
        ):
            return httpx.Response(409)
        if (
            request.method == "GET"
            and path == "/repos/org/app/git/trees/base111:scripts"
        ):
            return httpx.Response(
                200,
                json={
                    "sha": "tree-scripts",
                    "tree": [{"path": "link.sh", "mode": "120000", "type": "blob"}],
                    "truncated": False,
                },
            )
        raise AssertionError(f"Unexpected {request.method} {path}?{query}")

    with (
        patch(
            "rootcoz.pr_creation.httpx.AsyncClient",
            _mock_async_client(fallback_symlink_handler),
        ),
        patch("rootcoz.config.get_settings", return_value=settings),
        pytest.raises(ValueError, match=r"symlink.*120000"),
    ):
        await prepare_github_pr(
            repo_url="https://github.com/org/app",
            head_branch="fix/symlink",
            changes=[
                {
                    "path": "scripts/link.sh",
                    "action": "modify",
                    "hunks": [{"old_text": "echo old", "new_text": "echo new"}],
                }
            ],
            github_token="ghp_caller_tok",  # pragma: allowlist secret
        )

    # 3. Both recursive and per-parent tree fetches failing for an existing file fails closed
    def both_fail_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/repos/org/app":
            return httpx.Response(
                200,
                json={"default_branch": "main", "permissions": {"push": True}},
            )
        if request.method == "GET" and path == "/repos/org/app/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "base111"}})
        if request.method == "GET" and path.startswith("/repos/org/app/git/trees/"):
            return httpx.Response(409)
        if request.method == "GET" and path == "/repos/org/app/contents/scripts/run.sh":
            return httpx.Response(
                200, json={"type": "file", "size": 19, "content": encoded}
            )
        raise AssertionError(f"Unexpected {request.method} {path}")

    with (
        patch(
            "rootcoz.pr_creation.httpx.AsyncClient",
            _mock_async_client(both_fail_handler),
        ),
        patch("rootcoz.config.get_settings", return_value=settings),
        pytest.raises(ValueError, match="Could not verify Git file mode"),
    ):
        await prepare_github_pr(
            repo_url="https://github.com/org/app",
            head_branch="fix/fail-closed",
            changes=[
                {
                    "path": "scripts/run.sh",
                    "action": "modify",
                    "hunks": [{"old_text": "echo old", "new_text": "echo new"}],
                }
            ],
            github_token="ghp_caller_tok",  # pragma: allowlist secret
        )


@pytest.mark.asyncio
async def test_chat_multistep_issue_then_pr_workflow_and_cross_draft_isolation(
    temp_db_path: Path,
) -> None:
    """Single chat conversation: issue -> PR/MR with cross-code isolation and clean audit logs."""
    env = {
        "GITLAB_URL": "http://gitlab.local:8080",
        "ENABLE_GITLAB_ISSUES": "true",
        "ENABLE_LLM_ASSISTED_FIX": "true",
        "TESTS_REPO_URL": "https://github.com/org/tests",
    }
    job_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    issue_body_text = "Issue body detail must never appear in audit rows"
    pr_body_text = "PR body detail referencing #42 must never appear in audit rows"
    gh_token = "ghp_alice_multistep_tok"  # pragma: allowlist secret
    gl_token = "glpat_alice_multistep_tok"  # pragma: allowlist secret

    for client in make_app_client(temp_db_path, env):
        client.post("/api/auth/register", json={"username": "boss"})
        _, api_key = await storage.create_user("alice", role="reviewer")
        headers = {
            "Authorization": f"Bearer {api_key}",
            "X-RootCoz-Chat-Tool": "1",
        }
        await storage.save_user_tokens(
            "alice",
            github_token=gh_token,
            gitlab_token=gl_token,
        )
        await storage.save_result(
            job_id,
            status="completed",
            result={
                "job_name": "ci",
                "build_number": 9,
                "request_params": {
                    "tests_repo_url": "https://github.com/org/tests",
                    "issue_repo_url": "http://gitlab.local:8080/team/issues",
                    "fix_target_repos": [
                        {"name": "product", "url": "https://github.com/org/product"}
                    ],
                },
            },
        )

        # Step 1: Propose GitLab issue in job chat conversation
        issue_prop = client.post(
            "/api/chat-issue/propose",
            json={
                "target": "gitlab",
                "title": "Flaky login timeout",
                "body": issue_body_text,
                "job_id": job_id,
                "conversation": job_id,
            },
            headers=headers,
        )
        assert issue_prop.status_code == 201, issue_prop.text
        issue_data = issue_prop.json()

        # User confirms the GitLab issue in chat
        await storage.add_chat_message(
            job_id,
            role="user",
            content=issue_data["confirmation_code"],
            username="alice",
        )

        # Issue confirmation id/code cannot unlock the PR endpoint
        wrong_endpoint_pr = client.post(
            "/api/chat-pr",
            json={
                "target": "github",
                "title": "Flaky login timeout",
                "body": issue_body_text,
                "head_branch": "fix/login-timeout",
                "job_id": job_id,
                "confirmation_id": issue_data["confirmation_id"],
                "confirmation_code": issue_data["confirmation_code"],
            },
            headers=headers,
        )
        assert wrong_endpoint_pr.status_code == 400

        # Step 2: Create the GitLab issue
        created_issue_url = "http://gitlab.local:8080/team/issues/-/issues/42"
        with patch.object(
            main,
            "create_gitlab_issue",
            AsyncMock(
                return_value={
                    "url": created_issue_url,
                    "number": 42,
                    "title": "Flaky login timeout",
                }
            ),
        ) as mock_gl_issue:
            created_issue = client.post(
                "/api/chat-issue",
                json={
                    "target": "gitlab",
                    "title": "Flaky login timeout",
                    "body": issue_body_text,
                    "job_id": job_id,
                    "confirmation_id": issue_data["confirmation_id"],
                    "confirmation_code": issue_data["confirmation_code"],
                },
                headers=headers,
            )
        assert created_issue.status_code == 201, created_issue.text
        issue_ref = f"#{created_issue.json()['number']}"
        assert issue_ref == "#42"
        mock_gl_issue.assert_awaited_once()

        # Step 3: Propose PR whose hunk embeds the newly created issue reference
        captured_changes: list = []

        async def _fake_prepare_gh(
            *,
            _captured: list = captured_changes,
            _issue_url: str = created_issue_url,
            _issue_ref: str = issue_ref,
            **kwargs,
        ):
            _captured.extend(kwargs["changes"])
            return PreparedPrPlan(
                target="github",
                target_repo="org/product",
                target_repo_url="https://github.com/org/product",
                head_repo="alice/product",
                head_repo_url="https://github.com/alice/product",
                base_branch="main",
                base_sha="base42",
                head_branch="fix/login-timeout",
                using_fork=True,
                fork_exists=True,
                target_project_id=None,
                fork_project_id=None,
                unified_diff=(
                    "--- a/login.py\n+++ b/login.py\n@@ -1 +1 @@\n"
                    f"-TIMEOUT = 5\n+TIMEOUT = 30  # see {_issue_url} ({_issue_ref})\n"
                ),
                resolved_files={
                    "login.py": f"TIMEOUT = 30  # see {_issue_url} ({_issue_ref})\n"
                },
                similar_prs=[],
                file_actions={"login.py": "update"},
            )

        with (
            patch.object(main, "prepare_github_pr", side_effect=_fake_prepare_gh),
            patch.object(
                main,
                "create_github_pr",
                AsyncMock(
                    return_value={
                        "url": "https://github.com/org/product/pull/88",
                        "number": 88,
                        "title": f"Fix login timeout ({issue_ref})",
                        "head_branch": "fix/login-timeout",
                        "base_branch": "main",
                        "head_repo": "alice/product",
                        "target_repo": "org/product",
                        "using_fork": True,
                        "draft": True,
                    }
                ),
            ) as mock_gh_pr,
        ):
            pr_prop = client.post(
                "/api/chat-pr/propose",
                json={
                    "target": "github",
                    "repo": "org/product",
                    "title": f"Fix login timeout ({issue_ref})",
                    "body": pr_body_text,
                    "head_branch": "fix/login-timeout",
                    "job_id": job_id,
                    "conversation": job_id,
                    "changes": [
                        {
                            "path": "login.py",
                            "action": "modify",
                            "hunks": [
                                {
                                    "old_text": "TIMEOUT = 5",
                                    "new_text": f"TIMEOUT = 30  # see {created_issue_url} ({issue_ref})",
                                }
                            ],
                        }
                    ],
                },
                headers=headers,
            )
            assert pr_prop.status_code == 201, pr_prop.text
            pr_data = pr_prop.json()
            assert issue_ref in pr_data["unified_diff"]
            assert issue_ref in captured_changes[0].hunks[0].new_text

            # Issue's confirmation code cannot unlock the PR draft, nor can PR's draft unlock chat-issue
            cross_code_pr = client.post(
                "/api/chat-pr",
                json={
                    "target": "github",
                    "title": f"Fix login timeout ({issue_ref})",
                    "body": pr_body_text,
                    "head_branch": "fix/login-timeout",
                    "job_id": job_id,
                    "confirmation_id": pr_data["confirmation_id"],
                    "confirmation_code": issue_data["confirmation_code"],
                },
                headers=headers,
            )
            assert cross_code_pr.status_code == 400

            wrong_endpoint_issue = client.post(
                "/api/chat-issue",
                json={
                    "target": "gitlab",
                    "title": f"Fix login timeout ({issue_ref})",
                    "body": pr_body_text,
                    "job_id": job_id,
                    "confirmation_id": pr_data["confirmation_id"],
                    "confirmation_code": pr_data["confirmation_code"],
                },
                headers=headers,
            )
            assert wrong_endpoint_issue.status_code == 400

            # PR creation still refuses before the user posts the PR confirmation code
            unconfirmed_pr = client.post(
                "/api/chat-pr",
                json={
                    "target": "github",
                    "repo": "org/product",
                    "title": f"Fix login timeout ({issue_ref})",
                    "body": pr_body_text,
                    "head_branch": "fix/login-timeout",
                    "job_id": job_id,
                    "confirmation_id": pr_data["confirmation_id"],
                    "confirmation_code": pr_data["confirmation_code"],
                },
                headers=headers,
            )
            assert unconfirmed_pr.status_code == 400
            mock_gh_pr.assert_not_awaited()

            # Step 4: User posts PR confirmation reply and PR creation succeeds
            await storage.add_chat_message(
                job_id,
                role="user",
                content=pr_data["confirmation_code"],
                username="alice",
            )
            created_pr = client.post(
                "/api/chat-pr",
                json={
                    "target": "github",
                    "repo": "org/product",
                    "title": f"Fix login timeout ({issue_ref})",
                    "body": pr_body_text,
                    "head_branch": "fix/login-timeout",
                    "job_id": job_id,
                    "confirmation_id": pr_data["confirmation_id"],
                    "confirmation_code": pr_data["confirmation_code"],
                },
                headers=headers,
            )
            assert created_pr.status_code == 201, created_pr.text
            assert created_pr.json()["url"] == "https://github.com/org/product/pull/88"
            mock_gh_pr.assert_awaited_once()

        # Audit logs contain both issue.create and pr.create success rows with zero tokens/body text
        issue_audit = (await storage.list_audit_events(action="issue.create"))["events"]
        pr_audit = (await storage.list_audit_events(action="pr.create"))["events"]
        assert any(
            row["outcome"] == "success"
            and row["details"].get("url") == created_issue_url
            for row in issue_audit
        )
        assert any(
            row["outcome"] == "success"
            and row["details"].get("url") == "https://github.com/org/product/pull/88"
            for row in pr_audit
        )
        for row in [*issue_audit, *pr_audit]:
            serialized = json.dumps(row)
            assert gh_token not in serialized
            assert gl_token not in serialized
            assert issue_body_text not in serialized
            assert pr_body_text not in serialized


def _make_allowed_pr_plan(target: str, slug: str, repo_url: str) -> PreparedPrPlan:
    return PreparedPrPlan(
        target=target,
        target_repo=slug,
        target_repo_url=repo_url,
        head_repo=f"alice/{slug.split('/')[-1]}",
        head_repo_url=repo_url,
        base_branch="main",
        base_sha="sha123",
        head_branch="fix/allowed",
        using_fork=True,
        fork_exists=True,
        target_project_id=77 if target == "gitlab" else None,
        fork_project_id=88 if target == "gitlab" else None,
        unified_diff="--- a/svc.py\n+++ b/svc.py\n@@ -1 +1 @@\n-old\n+new\n",
        resolved_files={"svc.py": "new\n"},
        similar_prs=[],
        file_actions={"svc.py": "update"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["reviewer", "admin"])
async def test_fix_target_repos_strict_403_for_reviewer_and_admin_propose_and_create(
    temp_db_path: Path,
    role: str,
) -> None:
    """BOTH reviewer and admin get strict 403 + audited denial outside the effective fix target set (tests repo always allowed, analysis repos only with the toggle), including post-propose removal."""
    env = {
        "GITLAB_URL": "http://gitlab.local:8080",
        "ENABLE_LLM_ASSISTED_FIX": "true",
        "TESTS_REPO_URL": "https://github.com/org/tests",
    }
    job_id = f"job-strict-{role}"
    empty_job_id = f"job-empty-{role}"
    service_url = "http://gitlab.local:8080/cross-team/service"
    changes = [
        {
            "path": "svc.py",
            "action": "modify",
            "hunks": [{"old_text": "old", "new_text": "new"}],
        }
    ]

    for client in make_app_client(temp_db_path, env):
        client.post("/api/auth/register", json={"username": "boss"})
        username = f"actor-{role}"
        _, api_key = await storage.create_user(username, role=role)
        headers = {
            "Authorization": f"Bearer {api_key}",
            "X-RootCoz-Chat-Tool": "1",
        }
        await storage.save_user_tokens(
            username,
            github_token="ghp_actor_strict_tok",  # pragma: allowlist secret
            gitlab_token="glpat_actor_strict_tok",  # pragma: allowlist secret
        )
        await storage.save_result(
            job_id,
            status="completed",
            result={
                "job_name": "ci",
                "build_number": 3,
                "request_params": {
                    "tests_repo_url": "https://github.com/org/tests",
                    "analysis_repos": [
                        {"name": "infra", "url": "https://github.com/org/infra"}
                    ],
                    "fix_target_repos": [
                        {"name": "service", "url": service_url},
                    ],
                },
            },
        )
        await storage.save_result(
            empty_job_id,
            status="completed",
            result={
                "job_name": "ci-empty",
                "build_number": 4,
                "request_params": {
                    "tests_repo_url": "https://github.com/org/tests",
                    "fix_target_repos": [],
                },
            },
        )

        # Analysis repos (toggle off) and unbound repos are strictly refused
        # with 403 + audited denial
        denied_propose_cases = (
            (job_id, "github", "org/infra"),
            (job_id, "gitlab", "other-team/unbound"),
        )
        for case_job_id, target, repo_slug in denied_propose_cases:
            before = len(
                (await storage.list_audit_events(action="pr.create", limit=200))[
                    "events"
                ]
            )
            payload: dict[str, object] = {
                "target": target,
                "title": "Blocked PR",
                "body": "Must be denied",
                "head_branch": "fix/blocked",
                "job_id": case_job_id,
                "conversation": case_job_id,
                "changes": changes,
            }
            if repo_slug:
                payload["repo"] = repo_slug
            resp = client.post("/api/chat-pr/propose", json=payload, headers=headers)
            assert resp.status_code == 403, (role, target, repo_slug, resp.text)
            assert "fix_target_repos" in resp.json()["detail"]
            events = (await storage.list_audit_events(action="pr.create", limit=200))[
                "events"
            ]
            assert len(events) == before + 1
            latest = events[0]
            assert latest["outcome"] == "denied"
            assert latest["details"]["reason"] == "repo_not_in_fix_target_repos"
            assert latest["details"]["step"] == "propose"

        # The tests repo is always a valid fix target, even with the toggle off
        allowed_propose_cases = (
            (job_id, "github", "org/tests"),
            (empty_job_id, "github", "org/tests"),
            (empty_job_id, "github", ""),
        )
        for case_job_id, target, repo_slug in allowed_propose_cases:
            payload = {
                "target": target,
                "title": "Allowed PR",
                "body": "Tests repo is always allowed",
                "head_branch": "fix/allowed",
                "job_id": case_job_id,
                "conversation": case_job_id,
                "changes": changes,
            }
            if repo_slug:
                payload["repo"] = repo_slug
            with patch.object(
                main,
                "prepare_github_pr",
                AsyncMock(
                    return_value=_make_allowed_pr_plan(
                        "github", "org/tests", "https://github.com/org/tests"
                    )
                ),
            ):
                resp = client.post(
                    "/api/chat-pr/propose", json=payload, headers=headers
                )
            assert resp.status_code == 201, (role, target, repo_slug, resp.text)

        # Direct POST /api/chat-pr against disallowed repo also fails 403 + audited denial
        before_direct = len(
            (await storage.list_audit_events(action="pr.create", limit=200))["events"]
        )
        direct_create = client.post(
            "/api/chat-pr",
            json={
                "target": "github",
                "repo": "org/infra",
                "title": "Blocked create",
                "body": "Must be denied",
                "head_branch": "fix/blocked",
                "job_id": job_id,
                "confirmation_id": "nonexistent-id",
                "confirmation_code": "CONFIRM-0000",
            },
            headers=headers,
        )
        assert direct_create.status_code == 403, direct_create.text
        events_after_direct = (
            await storage.list_audit_events(action="pr.create", limit=200)
        )["events"]
        assert len(events_after_direct) == before_direct + 1
        assert events_after_direct[0]["outcome"] == "denied"
        assert (
            events_after_direct[0]["details"]["reason"]
            == "repo_not_in_fix_target_repos"
        )
        assert events_after_direct[0]["details"]["step"] == "create"

        # Create-time re-check: propose succeeds, repo is then removed from fix_target_repos,
        # and POST /api/chat-pr MUST refuse with 403 + audited denial without calling upstream.
        plan = _make_allowed_pr_plan("gitlab", "cross-team/service", service_url)
        with (
            patch.object(main, "prepare_gitlab_mr", AsyncMock(return_value=plan)),
            patch.object(main, "create_gitlab_mr", AsyncMock()) as mock_create_gl,
        ):
            prop = client.post(
                "/api/chat-pr/propose",
                json={
                    "target": "gitlab",
                    "repo": "cross-team/service",
                    "title": "Fix svc",
                    "body": "Body",
                    "head_branch": "fix/allowed",
                    "job_id": job_id,
                    "conversation": job_id,
                    "changes": changes,
                },
                headers=headers,
            )
            assert prop.status_code == 201, prop.text
            pdata = prop.json()
            await storage.add_chat_message(
                job_id,
                role="user",
                content=pdata["confirmation_code"],
                username=username,
            )
            # Remove cross-team/service from fix_target_repos AFTER propose
            await storage.save_result(
                job_id,
                status="completed",
                result={
                    "job_name": "ci",
                    "build_number": 3,
                    "request_params": {
                        "tests_repo_url": "https://github.com/org/tests",
                        "fix_target_repos": [],
                    },
                },
            )
            before_recheck = len(
                (await storage.list_audit_events(action="pr.create", limit=200))[
                    "events"
                ]
            )
            rechecked = client.post(
                "/api/chat-pr",
                json={
                    "target": "gitlab",
                    "repo": "cross-team/service",
                    "title": "Fix svc",
                    "body": "Body",
                    "head_branch": "fix/allowed",
                    "job_id": job_id,
                    "confirmation_id": pdata["confirmation_id"],
                    "confirmation_code": pdata["confirmation_code"],
                },
                headers=headers,
            )
            assert rechecked.status_code == 403, rechecked.text
            mock_create_gl.assert_not_awaited()
            events_recheck = (
                await storage.list_audit_events(action="pr.create", limit=200)
            )["events"]
            assert len(events_recheck) == before_recheck + 1
            assert events_recheck[0]["outcome"] == "denied"
            assert (
                events_recheck[0]["details"]["reason"] == "repo_not_in_fix_target_repos"
            )
            assert events_recheck[0]["details"]["step"] == "create"


@pytest.mark.asyncio
@pytest.mark.parametrize("include_analysis", [False, True])
async def test_fix_target_include_analysis_repos_toggle_and_deduplication(
    temp_db_path: Path,
    include_analysis: bool,
) -> None:
    """Tests repo is always a fix target; fix_target_include_analysis_repos gates only analysis repos (and deduplicates them)."""
    from rootcoz.models import resolve_effective_fix_target_repos

    env = {
        "GITLAB_URL": "http://gitlab.local:8080",
        "ENABLE_LLM_ASSISTED_FIX": "true",
        "TESTS_REPO_URL": "https://github.com/org/tests",
    }
    job_id = f"job-toggle-{include_analysis}"
    service_url = "http://gitlab.local:8080/cross-team/service"
    shared_url = "https://github.com/org/shared"
    request_params: dict[str, object] = {
        "tests_repo_url": "https://github.com/org/tests",
        "analysis_repos": [
            {"name": "infra", "url": "https://github.com/org/infra"},
            {"name": "shared-read", "url": shared_url},
        ],
        "fix_target_repos": [
            {"name": "shared-fix", "url": shared_url},
            {"name": "service", "url": service_url},
        ],
        "fix_target_include_analysis_repos": include_analysis,
    }

    # Verify effective list deduplicates org/shared cleanly across both modes
    effective = resolve_effective_fix_target_repos(
        request_params, Settings(_env_file=None)
    )
    effective_urls = [entry["url"] for entry in effective]
    assert effective_urls.count(shared_url) == 1
    if include_analysis:
        assert effective_urls == [
            shared_url,
            service_url,
            "https://github.com/org/infra",
            "https://github.com/org/tests",
        ]
    else:
        assert effective_urls == [
            shared_url,
            service_url,
            "https://github.com/org/tests",
        ]

    changes = [
        {
            "path": "svc.py",
            "action": "modify",
            "hunks": [{"old_text": "old", "new_text": "new"}],
        }
    ]
    for client in make_app_client(temp_db_path, env):
        client.post("/api/auth/register", json={"username": "boss"})
        _, api_key = await storage.create_user("alice", role="reviewer")
        tool_headers = {
            "Authorization": f"Bearer {api_key}",
            "X-RootCoz-Chat-Tool": "1",
        }
        await storage.save_user_tokens(
            "alice",
            github_token="ghp_alice_cross_tok",  # pragma: allowlist secret
            gitlab_token="glpat_alice_cross_tok",  # pragma: allowlist secret
        )
        await storage.save_result(
            job_id,
            status="completed",
            result={
                "job_name": "gh-only-ci",
                "build_number": 3,
                "request_params": request_params,
            },
        )

        # Unbound arbitrary repo is always 403 regardless of toggle
        unbound = client.post(
            "/api/chat-pr/propose",
            json={
                "target": "github",
                "repo": "other-org/unbound",
                "title": "Escape",
                "body": "Body",
                "head_branch": "fix/escape",
                "job_id": job_id,
                "conversation": job_id,
                "changes": changes,
            },
            headers=tool_headers,
        )
        assert unbound.status_code == 403

        analysis_cases = (
            ("github", "org/infra", "https://github.com/org/infra", "pull/12"),
        )
        # org/tests comes from tests_repo_url and is allowed in BOTH modes
        base_cases = (
            ("github", "org/tests", "https://github.com/org/tests", "pull/11"),
            ("github", "org/shared", shared_url, "pull/13"),
            ("gitlab", "cross-team/service", service_url, "-/merge_requests/19"),
        )

        allowed_cases = (
            (*base_cases, *analysis_cases) if include_analysis else base_cases
        )
        blocked_cases = () if include_analysis else analysis_cases

        for target, slug, _repo_url, _suffix in blocked_cases:
            blocked = client.post(
                "/api/chat-pr/propose",
                json={
                    "target": target,
                    "repo": slug,
                    "title": f"Fix {slug}",
                    "body": "Body",
                    "head_branch": "fix/blocked",
                    "job_id": job_id,
                    "conversation": job_id,
                    "changes": changes,
                },
                headers=tool_headers,
            )
            assert blocked.status_code == 403, (slug, blocked.text)

        for target, slug, repo_url, suffix in allowed_cases:
            plan = _make_allowed_pr_plan(target, slug, repo_url)
            prep_name = (
                "prepare_github_pr" if target == "github" else "prepare_gitlab_mr"
            )
            create_name = (
                "create_github_pr" if target == "github" else "create_gitlab_mr"
            )
            expected_url = f"{repo_url}/{suffix}"
            with (
                patch.object(main, prep_name, AsyncMock(return_value=plan)),
                patch.object(
                    main,
                    create_name,
                    AsyncMock(
                        return_value={
                            "url": expected_url,
                            "number": 19,
                            "title": f"Fix {slug}",
                            "head_branch": "fix/allowed",
                            "base_branch": "main",
                            "head_repo": plan.head_repo,
                            "target_repo": slug,
                            "using_fork": True,
                            "draft": True,
                        }
                    ),
                ) as mock_create,
            ):
                prop = client.post(
                    "/api/chat-pr/propose",
                    json={
                        "target": target,
                        "repo": slug,
                        "title": f"Fix {slug}",
                        "body": "Fixes failure",
                        "head_branch": "fix/allowed",
                        "job_id": job_id,
                        "conversation": job_id,
                        "changes": changes,
                    },
                    headers=tool_headers,
                )
                assert prop.status_code == 201, (slug, prop.text)
                pdata = prop.json()
                assert pdata["target_repo"] == slug

                await storage.add_chat_message(
                    job_id,
                    role="user",
                    content=pdata["confirmation_code"],
                    username="alice",
                )
                created = client.post(
                    "/api/chat-pr",
                    json={
                        "target": target,
                        "repo": slug,
                        "title": f"Fix {slug}",
                        "body": "Fixes failure",
                        "head_branch": "fix/allowed",
                        "job_id": job_id,
                        "confirmation_id": pdata["confirmation_id"],
                        "confirmation_code": pdata["confirmation_code"],
                    },
                    headers=tool_headers,
                )
                assert created.status_code == 201, (slug, created.text)
                assert created.json()["url"] == expected_url
                mock_create.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["github", "gitlab"])
async def test_explicit_use_fork_with_push_access_and_non_draft(target: str) -> None:
    """Explicit use_fork=True forks even with push/maintainer access, and draft=False opens non-draft."""
    calls: list[tuple[str, str]] = []
    submitted_payload: dict[str, object] = {}
    changes = [
        {
            "path": "foo.py",
            "action": "modify",
            "hunks": [{"old_text": "value = 1", "new_text": "value = 2"}],
        }
    ]

    if target == "github":
        encoded = base64.b64encode(b"value = 1\n").decode("ascii")

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append((request.method, request.url.path))
            path = request.url.path
            if request.method == "GET" and path == "/repos/org/app":
                return httpx.Response(
                    200, json={"default_branch": "main", "permissions": {"push": True}}
                )
            if request.method == "GET" and path == "/user":
                return httpx.Response(200, json={"login": "alice"})
            if request.method == "GET" and path == "/repos/alice/app":
                return httpx.Response(404)
            if request.method == "GET" and path == "/repos/org/app/git/ref/heads/main":
                return httpx.Response(200, json={"object": {"sha": "base111"}})
            if request.method == "GET" and path == "/repos/org/app/contents/foo.py":
                return httpx.Response(
                    200, json={"type": "file", "size": 10, "content": encoded}
                )
            if request.method == "GET" and path == "/repos/org/app/git/trees/base111":
                return httpx.Response(
                    200,
                    json={
                        "sha": "base111",
                        "tree": [{"path": "foo.py", "mode": "100644", "type": "blob"}],
                        "truncated": False,
                    },
                )
            if request.method == "GET" and path == "/repos/org/app/pulls":
                return httpx.Response(200, json=[])
            if request.method == "POST" and path == "/repos/org/app/forks":
                return httpx.Response(201, json={"full_name": "alice/app"})
            if request.method == "POST" and path == "/repos/alice/app/merge-upstream":
                return httpx.Response(200, json={})
            if (
                request.method == "GET"
                and path == "/repos/alice/app/git/ref/heads/main"
            ):
                return httpx.Response(200, json={"object": {"sha": "base111"}})
            if request.method == "GET" and "/git/commits/" in path:
                return httpx.Response(200, json={"tree": {"sha": "tree000"}})
            if request.method == "POST" and path == "/repos/alice/app/git/trees":
                return httpx.Response(201, json={"sha": "tree222"})
            if request.method == "POST" and path == "/repos/alice/app/git/commits":
                return httpx.Response(201, json={"sha": "commit333"})
            if request.method == "POST" and path == "/repos/alice/app/git/refs":
                return httpx.Response(201, json={"ref": "refs/heads/fix/foo"})
            if request.method == "POST" and path == "/repos/org/app/pulls":
                submitted_payload.update(json.loads(request.content.decode()))
                return httpx.Response(
                    201,
                    json={
                        "html_url": "https://github.com/org/app/pull/55",
                        "number": 55,
                        "title": "Fix foo",
                        "draft": False,
                    },
                )
            raise AssertionError(f"Unexpected {request.method} {path}")

        with (
            patch("rootcoz.pr_creation.httpx.AsyncClient", _mock_async_client(handler)),
            patch("rootcoz.config.get_settings", return_value=Settings(_env_file=None)),
        ):
            plan = await prepare_github_pr(
                repo_url="https://github.com/org/app",
                head_branch="fix/foo",
                changes=changes,
                github_token="ghp_caller_tok",  # pragma: allowlist secret
                use_fork=True,
            )
            assert all(method == "GET" for method, _ in calls)
            assert plan.using_fork is True
            assert plan.head_repo == "alice/app"

            created = await create_github_pr(
                plan=plan,
                title="Fix foo",
                body="Fixes value",
                github_token="ghp_caller_tok",  # pragma: allowlist secret
                draft=False,
            )
        assert ("POST", "/repos/org/app/forks") in calls
        assert submitted_payload["draft"] is False
        assert submitted_payload["title"] == "Fix foo"
        assert submitted_payload["head"] == "alice:fix/foo"
        assert created["using_fork"] is True
        assert created["draft"] is False
        return

    def gl_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode("ascii").split("?", 1)[0]
        calls.append((request.method, path))
        if request.method == "GET" and path == "/api/v4/projects/team%2Fapp":
            return httpx.Response(
                200,
                json={
                    "id": 42,
                    "default_branch": "main",
                    "permissions": {
                        "project_access": {"access_level": 40},
                        "group_access": None,
                    },
                },
            )
        if request.method == "GET" and path == "/api/v4/user":
            return httpx.Response(200, json={"username": "bob"})
        if request.method == "GET" and path == "/api/v4/projects/42/forks":
            return httpx.Response(200, json=[])
        if (
            request.method == "GET"
            and path == "/api/v4/projects/42/repository/branches/main"
        ):
            return httpx.Response(200, json={"commit": {"id": "glbase111"}})
        if request.method == "GET" and path == "/api/v4/projects/42/repository/tree":
            return httpx.Response(
                200, json=[{"path": "foo.py", "mode": "100644", "type": "blob"}]
            )
        if (
            request.method == "GET"
            and path == "/api/v4/projects/42/repository/files/foo.py/raw"
        ):
            return httpx.Response(200, text="value = 1\n")
        if request.method == "GET" and path == "/api/v4/projects/42/merge_requests":
            return httpx.Response(200, json=[])
        if request.method == "POST" and path == "/api/v4/projects/42/fork":
            return httpx.Response(
                201, json={"id": 84, "path_with_namespace": "bob/app"}
            )
        if request.method == "GET" and path == "/api/v4/projects/84":
            return httpx.Response(200, json={"id": 84, "import_status": "finished"})
        if (
            request.method == "GET"
            and path == "/api/v4/projects/84/repository/branches/fix%2Ffoo"
        ):
            return httpx.Response(404, json={"message": "404 Branch Not Found"})
        if (
            request.method == "POST"
            and path == "/api/v4/projects/84/repository/commits"
        ):
            return httpx.Response(201, json={"id": "glcommit222"})
        if request.method == "POST" and path == "/api/v4/projects/84/merge_requests":
            submitted_payload.update(json.loads(request.content.decode()))
            return httpx.Response(
                201,
                json={
                    "web_url": "http://gitlab.local:8080/team/app/-/merge_requests/22",
                    "iid": 22,
                    "title": submitted_payload["title"],
                },
            )
        raise AssertionError(f"Unexpected {request.method} {path}")

    with (
        patch("rootcoz.pr_creation.httpx.AsyncClient", _mock_async_client(gl_handler)),
        patch("rootcoz.config.get_settings", return_value=Settings(_env_file=None)),
    ):
        plan = await prepare_gitlab_mr(
            repo_url="http://gitlab.local:8080/team/app",
            gitlab_url="http://gitlab.local:8080",
            head_branch="fix/foo",
            changes=changes,
            gitlab_token="glpat_caller_tok",  # pragma: allowlist secret
            use_fork=True,
        )
        assert all(method == "GET" for method, _ in calls)
        assert plan.using_fork is True
        assert plan.head_repo == "bob/app"

        created = await create_gitlab_mr(
            plan=plan,
            gitlab_url="http://gitlab.local:8080",
            title="Fix foo",
            body="Fixes value",
            gitlab_token="glpat_caller_tok",  # pragma: allowlist secret
            draft=False,
        )
    assert ("POST", "/api/v4/projects/42/fork") in calls
    assert submitted_payload["title"] == "Fix foo"
    assert not str(submitted_payload["title"]).startswith("Draft: ")
    assert submitted_payload["target_project_id"] == 42
    assert created["using_fork"] is True
    assert created["draft"] is False


@pytest.mark.parametrize(
    "changes_input",
    [
        [
            {
                "path": "tests/foo.py",
                "action": "modify",
                "hunks": [
                    {
                        "old_text": "def test_x():",
                        "new_text": '@pytest.mark.jira("CNV-123", run=False)\ndef test_x():',
                    }
                ],
            },
            {
                "path": "config.json",
                "action": "create",
                "content": '{"nested": "value", "path": "a\\\\b"}\n',
            },
        ],
        json.dumps(
            [
                {
                    "path": "tests/foo.py",
                    "action": "modify",
                    "hunks": [
                        {
                            "old_text": "def test_x():",
                            "new_text": '@pytest.mark.jira("CNV-123", run=False)\ndef test_x():',
                        }
                    ],
                },
                {
                    "path": "config.json",
                    "action": "create",
                    "content": '{"nested": "value", "path": "a\\\\b"}\n',
                },
            ]
        ),
    ],
    ids=["native_list", "json_encoded_string"],
)
def test_chat_pr_propose_request_accepts_list_and_json_string(
    changes_input: object,
) -> None:
    """ChatPrProposeRequest accepts both native arrays and sidecar JSON-encoded strings."""
    from rootcoz.models import ChatPrProposeRequest

    req = ChatPrProposeRequest.model_validate(
        {
            "target": "github",
            "head_branch": "fix/quarantine",
            "title": "Quarantine test_x",
            "body": "Adds jira marker",
            "changes": changes_input,
        }
    )
    assert len(req.changes) == 2
    assert req.changes[0].path == "tests/foo.py"
    assert (
        req.changes[0].hunks[0].new_text
        == '@pytest.mark.jira("CNV-123", run=False)\ndef test_x():'
    )
    assert req.changes[1].content == '{"nested": "value", "path": "a\\\\b"}\n'


@pytest.mark.parametrize(
    ("bad_changes", "error_fragment"),
    [
        ("{changes}", "changes is required"),
        ("not valid json [", "valid JSON array"),
        ('{"path": "foo.py", "action": "delete"}', "JSON array"),
        ('"just a string"', "JSON array"),
    ],
    ids=["sidecar_placeholder", "malformed_json", "json_object", "json_string"],
)
def test_chat_pr_propose_request_rejects_invalid_changes_string(
    bad_changes: str, error_fragment: str
) -> None:
    """ChatPrProposeRequest rejects malformed, non-array, or placeholder changes strings."""
    from pydantic import ValidationError

    from rootcoz.models import ChatPrProposeRequest

    with pytest.raises(ValidationError, match=error_fragment):
        ChatPrProposeRequest.model_validate(
            {
                "target": "github",
                "head_branch": "fix/quarantine",
                "title": "Quarantine test_x",
                "body": "Adds jira marker",
                "changes": bad_changes,
            }
        )


@pytest.mark.asyncio
async def test_get_chat_pr_draft_lifecycle_and_owner_isolation(
    temp_db_path: Path,
) -> None:
    """GET /api/chat-pr/drafts/{id} enforces owner/role/allow-list gates and pending->expired->consumed states."""
    env = {
        "ENABLE_LLM_ASSISTED_FIX": "true",
        "TESTS_REPO_URL": "https://github.com/org/tests",
        "ALLOWED_USERS": "alice,bob",
    }
    job_id = "11111111-2222-3333-4444-555555555555"
    gh_token = "ghp_alice_draft_read_tok"  # pragma: allowlist secret

    plan = PreparedPrPlan(
        target="github",
        target_repo="org/product",
        target_repo_url="https://github.com/org/product",
        head_repo="alice/product",
        head_repo_url="https://github.com/alice/product",
        base_branch="main",
        base_sha="base123",
        head_branch="fix/draft-read",
        using_fork=True,
        fork_exists=True,
        target_project_id=None,
        fork_project_id=None,
        unified_diff="--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+new\n",
        resolved_files={"app.py": "new\n"},
        similar_prs=[
            {
                "number": 12,
                "title": "Related PR",
                "url": "https://github.com/org/product/pull/12",
            }
        ],
        file_actions={"app.py": "update"},
    )

    draft_id = ""
    try:
        for client in make_app_client(temp_db_path, env):
            client.post("/api/auth/register", json={"username": "boss"})
            _, alice_key = await storage.create_user("alice", role="reviewer")
            _, bob_key = await storage.create_user("bob", role="reviewer")
            _, viewer_key = await storage.create_user("carol", role="viewer")
            _, offlist_key = await storage.create_user("dave", role="reviewer")
            alice_headers = {"Authorization": f"Bearer {alice_key}"}
            bob_headers = {"Authorization": f"Bearer {bob_key}"}
            viewer_headers = {"Authorization": f"Bearer {viewer_key}"}
            offlist_headers = {"Authorization": f"Bearer {offlist_key}"}

            await storage.save_user_tokens("alice", github_token=gh_token)
            await storage.save_result(
                job_id,
                status="completed",
                result={
                    "job_name": "ci",
                    "build_number": 1,
                    "request_params": {
                        "tests_repo_url": "https://github.com/org/tests",
                        "fix_target_repos": [
                            {"name": "product", "url": "https://github.com/org/product"}
                        ],
                    },
                },
            )

            with (
                patch.object(main, "prepare_github_pr", AsyncMock(return_value=plan)),
                patch.object(
                    main,
                    "create_github_pr",
                    AsyncMock(
                        return_value={
                            "url": "https://github.com/org/product/pull/99",
                            "number": 99,
                            "title": "Fix draft read",
                            "head_branch": "fix/draft-read",
                            "base_branch": "main",
                            "head_repo": "alice/product",
                            "target_repo": "org/product",
                            "using_fork": True,
                            "draft": True,
                        }
                    ),
                ) as mock_create_gh,
            ):
                proposed = client.post(
                    "/api/chat-pr/propose",
                    json={
                        "target": "github",
                        "repo": "org/product",
                        "title": "Fix draft read",
                        "body": "Body details",
                        "commit_message": "fix: draft read",
                        "head_branch": "fix/draft-read",
                        "job_id": job_id,
                        "changes": [
                            {
                                "path": "app.py",
                                "action": "modify",
                                "hunks": [{"old_text": "old", "new_text": "new"}],
                            }
                        ],
                    },
                    headers=alice_headers,
                )
                assert proposed.status_code == 201, proposed.text
                draft_id = proposed.json()["confirmation_id"]
                draft_code = proposed.json()["confirmation_code"]

                # Owner gets full pending draft contract with no credentials leaked
                own_resp = client.get(
                    f"/api/chat-pr/drafts/{draft_id}", headers=alice_headers
                )
                assert own_resp.status_code == 200, own_resp.text
                data = own_resp.json()
                assert data == {
                    "confirmation_id": draft_id,
                    "confirmation_code": draft_code,
                    "status": "pending",
                    "job_id": job_id,
                    "target": "github",
                    "target_repo": "org/product",
                    "head_repo": "alice/product",
                    "base_branch": "main",
                    "head_branch": "fix/draft-read",
                    "using_fork": True,
                    "fork_exists": True,
                    "draft": True,
                    "title": "Fix draft read",
                    "body": "Body details",
                    "commit_message": "fix: draft read",
                    "unified_diff": plan.unified_diff,
                    "similar_prs": plan.similar_prs,
                }
                assert gh_token not in own_resp.text

                # Different reviewer, unknown ID, viewer, and off-allow-list reviewer gates
                other_resp = client.get(
                    f"/api/chat-pr/drafts/{draft_id}", headers=bob_headers
                )
                unknown_resp = client.get(
                    "/api/chat-pr/drafts/does-not-exist", headers=alice_headers
                )
                assert other_resp.status_code == 404
                assert unknown_resp.status_code == 404
                assert other_resp.json()["detail"] == unknown_resp.json()["detail"]
                assert (
                    client.get(
                        f"/api/chat-pr/drafts/{draft_id}", headers=viewer_headers
                    ).status_code
                    == 403
                )
                assert (
                    client.get(
                        f"/api/chat-pr/drafts/{draft_id}", headers=offlist_headers
                    ).status_code
                    == 403
                )

                # Expired pending draft returns status="expired" with empty confirmation_code
                saved_expiry = main._chat_pr_drafts[draft_id]["expires_at"]
                main._chat_pr_drafts[draft_id]["expires_at"] = 0.0
                expired_resp = client.get(
                    f"/api/chat-pr/drafts/{draft_id}", headers=alice_headers
                )
                assert expired_resp.status_code == 200
                assert expired_resp.json()["status"] == "expired"
                assert expired_resp.json()["confirmation_code"] == ""
                assert (
                    client.get(
                        f"/api/chat-pr/drafts/{draft_id}", headers=bob_headers
                    ).status_code
                    == 404
                )
                main._chat_pr_drafts[draft_id]["expires_at"] = saved_expiry

                # Consume the draft via POST /api/chat-pr
                create_payload = {
                    "target": "github",
                    "repo": "org/product",
                    "title": "Fix draft read",
                    "body": "Body details",
                    "commit_message": "fix: draft read",
                    "head_branch": "fix/draft-read",
                    "job_id": job_id,
                    "confirmation_id": draft_id,
                    "confirmation_code": draft_code,
                }
                created = client.post(
                    "/api/chat-pr", json=create_payload, headers=alice_headers
                )
                assert created.status_code == 201, created.text
                mock_create_gh.assert_awaited_once()

                # Consumed draft stays readable by owner with status="consumed", empty code, and
                # does not occupy a pending slot in _chat_pr_drafts
                assert draft_id not in main._chat_pr_drafts
                consumed_resp = client.get(
                    f"/api/chat-pr/drafts/{draft_id}", headers=alice_headers
                )
                assert consumed_resp.status_code == 200, consumed_resp.text
                consumed_data = consumed_resp.json()
                assert consumed_data["status"] == "consumed"
                assert consumed_data["confirmation_code"] == ""
                assert consumed_data["unified_diff"] == plan.unified_diff
                assert (
                    client.get(
                        f"/api/chat-pr/drafts/{draft_id}", headers=bob_headers
                    ).status_code
                    == 404
                )

                # A second POST /api/chat-pr for the consumed draft still fails with 400
                replay = client.post(
                    "/api/chat-pr", json=create_payload, headers=alice_headers
                )
                assert replay.status_code == 400
                mock_create_gh.assert_awaited_once()
    finally:
        if draft_id:
            main._chat_pr_drafts.pop(draft_id, None)
            main._consumed_pr_drafts.pop(draft_id, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored_prompt", "gh_reply", "gl_reply", "expected"),
    [
        ("Stored PR instructions", "GH prompt", "GL prompt", "Stored PR instructions"),
        (
            "",
            "GH tests-repo PR prompt",
            "GL pr-repo PR prompt",
            "GH tests-repo PR prompt",
        ),
        ("", None, "GL pr-repo PR prompt", "GL pr-repo PR prompt"),
        ("", None, None, ""),
    ],
    ids=["stored_wins", "tests_repo_prompt", "fix_target_repos_fallback", "none_found"],
)
async def test_get_pr_prompt_resolution_order(
    temp_db_path: Path,
    stored_prompt: str,
    gh_reply: str | None,
    gl_reply: str | None,
    expected: str,
) -> None:
    """GET /results/{job_id}/pr-prompt resolves stored pr_prompt -> tests_repo_url / fix_target_repos."""
    env = {
        "GITLAB_URL": "https://gitlab.example.com",
        "GITLAB_TOKEN": "glpat-read-deploy",  # pragma: allowlist secret
        "GITHUB_TOKEN": "ghp_read_deploy_tok",  # pragma: allowlist secret
    }
    job_id = "cccccccc-dddd-eeee-ffff-000000000001"
    for client in make_app_client(temp_db_path, env):
        client.post("/api/auth/register", json={"username": "boss"})
        _, api_key = await storage.create_user("viewer-u", role="viewer")
        headers = {"Authorization": f"Bearer {api_key}"}
        await storage.save_result(
            job_id,
            status="completed",
            result={
                "job_name": "ci",
                "build_number": 1,
                "request_params": {
                    "tests_repo_url": "https://github.com/org/tests",
                    "pr_prompt": stored_prompt,
                    "fix_target_repos": [
                        {"name": "app", "url": "https://gitlab.example.com/team/app"}
                    ],
                },
            },
        )
        gh_mock = AsyncMock(
            return_value=httpx.Response(
                200 if gh_reply is not None else 404,
                text=gh_reply or "Not Found",
                request=httpx.Request("GET", "https://api.github.com"),
            )
        )
        gl_mock = AsyncMock(return_value=gl_reply)
        with (
            patch.object(main, "fetch_gitlab_raw_file", gl_mock),
            patch("rootcoz.main.httpx.AsyncClient") as MockClient,
        ):
            MockClient.return_value.__aenter__.return_value.get = gh_mock
            resp = client.get(f"/results/{job_id}/pr-prompt", headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"prompt": expected}
        if stored_prompt:
            gh_mock.assert_not_called()
            gl_mock.assert_not_called()
        elif gh_reply is not None:
            gh_mock.assert_awaited_once()
            gl_mock.assert_not_called()
        else:
            gh_mock.assert_awaited_once()
            gl_mock.assert_awaited_once()
            assert gl_mock.call_args.args[0] == "https://gitlab.example.com/team/app"
            assert gl_mock.call_args.args[1] == ".rootcoz/ROOTCOZ_PR_PROMPT.md"
