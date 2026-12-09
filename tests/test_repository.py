"""Tests for repository management."""

import contextlib
import os
import select
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

import git.cmd
import git.exc
import pytest
from git.exc import GitCommandError

from rootcoz.repository import (
    CloneRefUnavailableError,
    RepositoryManager,
    _clone_by_ref_type,
    _git_clone,
    _git_fetch,
    _is_commit_sha,
    _is_full_commit_sha,
    _ref_message,
    clone_failure_reason,
    repo_name_from_url,
)
from rootcoz.url_utils import sanitize_clone_url

# -c only for the calls that create a commit: commit-tree needs an author, and
# spelling it out keeps the fixture independent of any ambient git identity.
_IDENTITY = ("-c", "user.name=rootcoz-test", "-c", "user.email=test@example.invalid")


def _run_git(cwd: Path, *args: str, stdin: str = "") -> str:
    """Run one git plumbing command in *cwd* and return its stripped stdout."""
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _pin_protocol(monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    """Pin the fetch protocol version via git's own config-from-env.

    Not a fixture of the image's git version, and v0 is the deterministic local
    way to produce a server that refuses an object id.
    """
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "protocol.version")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", version)


@pytest.fixture
def ref_repo(tmp_path: Path) -> dict:
    """A bare repo with a real history, a 40-hex branch name and a commit on no ref."""
    bare = tmp_path / "served.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    shas: list[str] = []
    for index in range(60):
        blob = _run_git(bare, "hash-object", "-w", "--stdin", stdin=f"line {index}\n")
        tree = _run_git(bare, "mktree", stdin=f"100644 blob {blob}\tfile-{index}.txt\n")
        parents = ["-p", shas[-1]] if shas else []
        shas.append(
            _run_git(
                bare, *_IDENTITY, "commit-tree", tree, *parents, "-m", f"commit {index}"
            )
        )
    _run_git(bare, "update-ref", "refs/heads/main", shas[-1])
    _run_git(bare, "symbolic-ref", "HEAD", "refs/heads/main")
    hex_branch = "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
    _run_git(bare, "update-ref", f"refs/heads/{hex_branch}", shas[58])
    blob = _run_git(bare, "hash-object", "-w", "--stdin", stdin="dangling\n")
    tree = _run_git(bare, "mktree", stdin=f"100644 blob {blob}\tdangling.txt\n")
    dangling = _run_git(
        bare, *_IDENTITY, "commit-tree", tree, "-p", shas[-1], "-m", "on no ref at all"
    )
    return {
        "url": f"file://{bare}",
        "shas": shas,
        "hex_branch": hex_branch,
        "dangling": dangling,
    }


def _init_creating_leaf(mock_repo_cls: MagicMock):
    """Make the mocked ``Repo.init`` create a real git dir with an origin remote."""

    def init(directory, **_kwargs):
        subprocess.run(["git", "init", "-q", str(directory)], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(directory),
                "remote",
                "add",
                "origin",
                "https://placeholder.invalid/repo",
            ],
            check=True,
        )
        return mock_repo_cls.init.return_value

    return init


def staging_of(target: Path) -> Path:
    """Where ``clone_into`` clones before renaming onto ``target``."""
    return target.parent / ".staging" / target.name


def clone_fails_then_succeeds(error: Exception):
    """A ``git clone`` stand-in that raises ``error`` once, then clones.

    An iterable ``side_effect`` yields *return values*, it does not call them, so
    the retry path needs a callable to create the staging leaf.
    """

    def clone(url, directory, **_kwargs) -> None:
        if not clone.failed:  # type: ignore[attr-defined]
            clone.failed = True  # type: ignore[attr-defined]
            raise error
        clone_into_staging(url, directory)

    clone.failed = False  # type: ignore[attr-defined]
    return clone


def clone_into_staging(url, directory, **_kwargs) -> MagicMock:
    """A ``git clone`` stand-in that creates the staging leaf it clones into.

    ``clone_into`` never pre-creates the repository directory -- only its
    ``.staging`` parent -- so every fake has to.
    """
    Path(directory).mkdir(parents=True, exist_ok=True)
    return MagicMock()


class TestRepositoryManager:
    """Tests for RepositoryManager lifecycle, cleanup, workspace, and URL scheme guards."""

    @patch("rootcoz.repository._git_clone")
    def test_clone_workspace_and_cleanup_lifecycle(self, mock_git: MagicMock) -> None:
        """Init starts empty; clone/workspace track dirs under rootcoz temp; cleanup removes them."""
        manager = RepositoryManager()
        assert manager.temp_dirs == []

        path1 = manager.clone("https://github.com/example/repo1", depth=100)
        path2 = manager.clone("https://github.com/example/repo2")
        workspace = manager.create_workspace()

        assert path1 != path2
        assert path1.parent.name == "rootcoz"
        assert workspace.parent == manager.base_path
        assert "workspace-" in workspace.name
        assert manager.temp_dirs == [path1, path2, workspace]
        assert mock_git.call_count == 2
        assert mock_git.call_args_list[0][1]["depth"] == 100

        # Manually removing one dir beforehand must not break cleanup.
        path2.rmdir()
        manager.cleanup()
        assert not path1.exists()
        assert not workspace.exists()
        assert manager.temp_dirs == []

    def test_cleanup_keeps_a_dir_it_could_not_delete(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A partial cleanup keeps the survivor tracked so the next one retries it."""
        import errno

        manager = RepositoryManager()
        kept = tmp_path / "kept"
        gone = tmp_path / "gone"
        kept.mkdir()
        gone.mkdir()
        (kept / "stuck.txt").write_text("x")
        (gone / "ok.txt").write_text("x")
        manager.temp_dirs.extend([kept, gone])
        real_unlink = os.unlink

        def refuse_stuck(path, *args, **kwargs):
            if Path(os.fspath(path)).name == "stuck.txt":
                raise PermissionError(
                    errno.EACCES, "Permission denied", os.fspath(path)
                )
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "unlink", refuse_stuck)
        result = manager.cleanup()
        assert result.failed >= 1
        assert manager.temp_dirs == [kept], "a failed dir must stay tracked for retry"
        assert not gone.exists()

    @pytest.mark.parametrize("raise_in_body", [False, True])
    @patch("rootcoz.repository._git_clone")
    def test_context_manager_cleans_up(
        self, _mock_git: MagicMock, raise_in_body: bool
    ) -> None:
        """Context manager returns self and removes temp dirs on normal exit or exception."""
        path: Path | None = None
        mgr = RepositoryManager()
        try:
            with mgr as ctx:
                assert ctx is mgr
                path = ctx.clone("https://github.com/example/repo")
                assert path.exists()
                if raise_in_body:
                    raise ValueError("Test exception")
        except ValueError:
            assert raise_in_body
        assert path is not None and not path.exists()

    @pytest.mark.parametrize(
        "bad_url",
        ["file:///etc/passwd", "ssh://git@github.com/org/repo"],
    )
    @patch("rootcoz.repository._git_clone")
    def test_clone_and_clone_into_reject_disallowed_schemes(
        self, _mock_git: MagicMock, bad_url: str, tmp_path: Path
    ) -> None:
        """Both clone() and clone_into() reject file:// and ssh:// URLs."""
        manager = RepositoryManager()
        with pytest.raises(ValueError, match="Only https:// and git://"):
            manager.clone(bad_url)
        with pytest.raises(ValueError, match="Only https:// and git://"):
            manager.clone_into(bad_url, tmp_path / "repo")

    @patch("rootcoz.repository._git_clone")
    def test_clone_failure_propagates_and_cleanup_works(
        self, mock_git: MagicMock
    ) -> None:
        mock_git.side_effect = git.exc.GitCommandError("clone", 128)
        manager = RepositoryManager()
        with pytest.raises(git.exc.GitCommandError):
            manager.clone("https://invalid-url-that-does-not-exist.example.com/repo")
        manager.cleanup()

    @patch("rootcoz.repository._git_clone")
    def test_clone_into_stages_target_without_tracking_cleanup(
        self, mock_git: MagicMock, tmp_path: Path
    ) -> None:
        """clone_into clones via staging onto target and does not add target to temp_dirs."""
        manager = RepositoryManager()
        target = tmp_path / "my-repo"
        mock_git.side_effect = clone_into_staging
        result = manager.clone_into("https://github.com/org/repo", target, depth=1)
        assert result == target
        assert target.exists()
        assert target not in manager.temp_dirs
        mock_git.assert_called_once_with(
            "https://github.com/org/repo",
            staging_of(target),
            depth=1,
            kill_after_timeout=ANY,
        )


class TestCloneWithSslRetry:
    """Tests for SSL certificate retry logic."""

    @pytest.mark.parametrize(
        ("method", "stderr"),
        [
            pytest.param(
                "clone_into",
                "server verification failed: certificate signer not trusted",
                id="clone_into_ssl",
            ),
            pytest.param(
                "clone",
                "SSL certificate problem: unable to get local issuer certificate",
                id="clone_ssl_problem",
            ),
            pytest.param(
                "clone",
                "fatal: unable to access: certificate verify failed",
                id="clone_cert_keyword",
            ),
        ],
    )
    def test_retries_with_ssl_no_verify_on_cert_errors(
        self, tmp_path: Path, method: str, stderr: str
    ) -> None:
        manager = RepositoryManager()
        err = GitCommandError("git clone", 128, stderr=stderr)
        with patch("rootcoz.repository._git_clone") as mock_clone:
            if method == "clone_into":
                mock_clone.side_effect = clone_fails_then_succeeds(err)
                target = tmp_path / "repo"
                manager.clone_into("https://example.com/repo", target)
                assert target.exists()
            else:
                mock_clone.side_effect = [err, MagicMock()]
                manager.clone("https://example.com/repo")
                manager.cleanup()
            assert mock_clone.call_count == 2
            assert (
                mock_clone.call_args[1].get("env", {}).get("GIT_SSL_NO_VERIFY") == "1"
            )

    @pytest.mark.parametrize("method", ["clone_into", "clone"])
    def test_non_ssl_error_does_not_retry(self, tmp_path: Path, method: str) -> None:
        """Non-SSL errors are never retried with GIT_SSL_NO_VERIFY."""
        manager = RepositoryManager()
        with patch("rootcoz.repository._git_clone") as mock_clone:
            mock_clone.side_effect = GitCommandError(
                "git clone", 128, stderr="repository not found"
            )
            with pytest.raises(GitCommandError):
                if method == "clone_into":
                    manager.clone_into("https://example.com/repo", tmp_path / "repo")
                else:
                    manager.clone("https://example.com/repo")
            assert mock_clone.call_count == 1
        manager.cleanup()


class TestRepoNameAndDerivation:
    """Tests for repo_name_from_url and derive_test_repo_name."""

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://github.com/org/my-repo.git", "my-repo"),
            ("https://github.com/org/my-repo", "my-repo"),
            ("https://github.com/org/my-repo/", "my-repo"),
            ("https://github.com/org/my-repo.git/", "my-repo"),
            ("git://github.com/org/my-repo.git", "my-repo"),
            ("https://github.com/org/my.git-tools.git", "my.git-tools"),
            ("https://github.com/org/my.git-tools", "my.git-tools"),
        ],
    )
    def test_repo_name_from_url(self, url: str, expected: str) -> None:
        assert repo_name_from_url(url) == expected

    def test_repo_name_from_pydantic_httpurl(self) -> None:
        from pydantic import HttpUrl

        assert (
            repo_name_from_url(HttpUrl("https://github.com/org/my-repo.git"))
            == "my-repo"
        )

    @pytest.mark.parametrize(
        ("url", "additional_names", "expected", "expected_prefix"),
        [
            pytest.param(
                "https://github.com/org/my-tests.git",
                [],
                "my-tests",
                None,
                id="empty_additional",
            ),
            pytest.param(
                "https://github.com/org/repo", None, "repo", None, id="none_additional"
            ),
            pytest.param(
                "https://github.com/org/my-tests.git",
                ["infra"],
                "my-tests",
                None,
                id="no_collision",
            ),
            pytest.param(
                "https://github.com/org/my-tests.git",
                ["my-tests"],
                "tests-repo-1",
                None,
                id="collision",
            ),
            pytest.param(
                "https://github.com/org/my-repo",
                ["my-repo", "tests-repo-1"],
                None,
                "tests-repo-",
                id="fallback_avoids_collision",
            ),
            pytest.param(
                "https://github.com/org/build-artifacts",
                [],
                None,
                "tests-repo-",
                id="reserved_name_empty_additional",
            ),
            pytest.param(
                "https://github.com/org/build-artifacts",
                None,
                None,
                "tests-repo-",
                id="reserved_name_none_additional",
            ),
        ],
    )
    def test_derive_test_repo_name_cases(
        self,
        url: str,
        additional_names: list[str] | None,
        expected: str | None,
        expected_prefix: str | None,
    ) -> None:
        from rootcoz.models import AdditionalRepo
        from rootcoz.repository import derive_test_repo_name

        additional = (
            None
            if additional_names is None
            else [
                AdditionalRepo.model_validate(
                    {"name": n, "url": f"https://github.com/org/{n}"}
                )
                for n in additional_names
            ]
        )
        result = derive_test_repo_name(url, additional)
        if expected is not None:
            assert result == expected
        else:
            assert expected_prefix is not None
            assert result.startswith(expected_prefix)
            assert result not in (additional_names or [])
            assert result != "build-artifacts"

    def test_uuid_fallback_logs_warning(self) -> None:
        """When all 99 numeric candidates are taken, UUID fallback logs a warning."""
        from rootcoz.models import AdditionalRepo
        from rootcoz.repository import derive_test_repo_name

        repos = [
            AdditionalRepo.model_validate(
                {"name": "my-repo", "url": "https://github.com/org/my-repo"}
            ),
            *(
                AdditionalRepo.model_validate(
                    {"name": f"tests-repo-{i}", "url": f"https://github.com/org/r{i}"}
                )
                for i in range(1, 100)
            ),
        ]
        with patch("rootcoz.repository.logger") as mock_logger:
            result = derive_test_repo_name("https://github.com/org/my-repo", repos)

        assert result.startswith("tests-repo-")
        assert result not in {f"tests-repo-{i}" for i in range(1, 100)}
        mock_logger.warning.assert_called_once()
        assert "exhausted" in mock_logger.warning.call_args[0][0].lower()


class TestCloneWithSslRetryCleanup:
    """Tests for Finding 2: partial clone cleanup before SSL retry."""

    def test_partial_clone_cleaned_before_retry(self, tmp_path) -> None:
        """The SSL retry cleans the staging residue, not a caller's target.

        The failed clone lives in ``<workspace>/.staging/<name>`` now, so that is
        the tree the retry has to clear before cloning again.
        """
        manager = RepositoryManager()
        target = tmp_path / "repo"
        staging = staging_of(target)

        def clone(url, directory, **_kwargs) -> None:
            directory = Path(directory)
            if clone.retried:  # type: ignore[attr-defined]
                assert not (directory / "partial-object").exists(), (
                    "the retry cloned into the residue"
                )
                clone_into_staging(url, directory)
                return
            clone.retried = True  # type: ignore[attr-defined]
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "partial-object").write_text("partial data")
            raise GitCommandError(
                "git clone",
                128,
                stderr="server verification failed: certificate signer not trusted",
            )

        clone.retried = False  # type: ignore[attr-defined]

        with patch("rootcoz.repository._git_clone") as mock_git_cls:
            mock_git_cls.side_effect = clone
            manager.clone_into("https://example.com/repo", target)

        assert not staging.exists()
        assert target.exists()

    @pytest.mark.parametrize(
        "reported", [True, False], ids=["delete-reported-failed", "delete-no-op"]
    )
    def test_retry_refused_when_the_partial_clone_survives(
        self, tmp_path, reported: bool
    ) -> None:
        """A delete that left the tree behind must fail the retry, not clone into it.

        ``delete_tree`` reports failures instead of raising, so a dropped
        ``DeleteResult`` let the retry clone into the residue it could not remove
        (#424). Both halves of the guard are checked: a reported ``failed`` count
        and a delete that silently removed nothing.
        """
        from rootcoz.repository import DeleteResult, _clone_with_ssl_retry

        target = tmp_path / "repo"
        target.mkdir()
        residue = target / "residue"
        residue.write_text("stuck")
        result = DeleteResult(0, 1, 1) if reported else DeleteResult(0, 0, 0)
        delete = patch("rootcoz.repository.delete_tree", return_value=result)

        with (
            delete as mock_delete,
            patch("rootcoz.repository._git_clone") as mock_git_cls,
        ):
            mock_clone = mock_git_cls
            mock_clone.side_effect = [
                GitCommandError(
                    "git clone",
                    128,
                    stderr="server verification failed: certificate signer not trusted",
                ),
                MagicMock(),
            ]
            with pytest.raises(OSError, match="could not be removed"):
                _clone_with_ssl_retry("https://example.com/repo", target)

        mock_delete.assert_called_once_with(target)
        assert mock_clone.call_count == 1, "retried the clone into the residue"
        assert residue.exists()


class TestUrlCredentialsAndShaHelpers:
    """Tests for redact_url, _inject_token_into_url, _is_commit_sha, and _is_full_commit_sha."""

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://github.com/org/repo", "https://github.com/org/repo"),
            (
                "https://user:pass@github.com/org/repo",  # pragma: allowlist secret
                "https://***@github.com/org/repo",
            ),
            ("https://token@github.com/org/repo", "https://***@github.com/org/repo"),
            (
                "https://user:pass@github.com:8443/org/repo",  # pragma: allowlist secret
                "https://***@github.com:8443/org/repo",
            ),
            ("git://github.com/org/repo", "git://github.com/org/repo"),
        ],
    )
    def test_redact_url(self, url: str, expected: str) -> None:
        from rootcoz.repository import redact_url

        assert redact_url(url) == expected

    @pytest.mark.parametrize(
        ("url", "token", "expected"),
        [
            (
                "https://github.com/org/repo",
                "tok123",  # pragma: allowlist secret
                "https://x-token-auth:tok123@github.com/org/repo",  # pragma: allowlist secret
            ),
            (
                "https://user:pass@github.com/org/repo",  # pragma: allowlist secret
                "new_token",  # pragma: allowlist secret
                "https://x-token-auth:new_token@github.com/org/repo",  # pragma: allowlist secret
            ),
            (
                "https://gitlab.internal:8443/org/repo",
                "tok123",  # pragma: allowlist secret
                "https://x-token-auth:tok123@gitlab.internal:8443/org/repo",  # pragma: allowlist secret
            ),
            (
                "git://github.com/org/repo",
                "tok123",  # pragma: allowlist secret
                "git://github.com/org/repo",
            ),
            ("https://github.com/org/repo", "", "https://github.com/org/repo"),
            (
                "https://github.com/org/repo.git",
                "tok",  # pragma: allowlist secret
                "https://x-token-auth:tok@github.com/org/repo.git",  # pragma: allowlist secret
            ),
        ],
    )
    def test_inject_token_into_url(self, url: str, token: str, expected: str) -> None:
        from rootcoz.repository import _inject_token_into_url

        assert _inject_token_into_url(url, token) == expected

    @pytest.mark.parametrize(
        ("ref", "is_sha", "is_full"),
        [
            ("a" * 40, True, True),
            (
                "aBcDeF1234567890aBcDeF1234567890aBcDeF12",  # pragma: allowlist secret
                True,
                True,
            ),
            ("1234567890abcdef1234", True, False),  # pragma: allowlist secret
            ("a" * 39, True, False),
            ("a" * 14, True, False),
            ("abc1234", True, False),
            ("abc123", False, False),
            ("a" * 41, False, False),
            ("xyz1234", False, False),
            ("main", False, False),
            ("feature/my-branch", False, False),
            ("v1.2.3", False, False),
            ("release-1.8", False, False),
            ("", False, False),
        ],
    )
    def test_commit_sha_predicates(self, ref: str, is_sha: bool, is_full: bool) -> None:
        assert _is_commit_sha(ref) is is_sha
        assert _is_full_commit_sha(ref) is is_full


class TestCloneBranchParameter:
    """Tests for passing branch parameter through clone functions."""

    @pytest.mark.parametrize(
        ("entrypoint", "branch", "expected_branch"),
        [
            ("helper", "develop", "develop"),
            ("helper", "", None),
            ("helper", None, None),
            ("clone_into", "feature-x", "feature-x"),
            ("clone_into", "", None),
            ("clone", "release-1.0", "release-1.0"),
            ("clone", "", None),
        ],
    )
    @patch("rootcoz.repository._git_clone")
    def test_branch_forwarding(
        self,
        mock_git: MagicMock,
        tmp_path: Path,
        entrypoint: str,
        branch: str | None,
        expected_branch: str | None,
    ) -> None:
        from rootcoz.repository import _clone_with_ssl_retry

        kwargs = {} if branch is None else {"branch": branch}
        manager = RepositoryManager()
        if entrypoint == "helper":
            clone_dir = tmp_path / "repo"
            clone_dir.mkdir()
            _clone_with_ssl_retry(
                "https://example.com/repo", clone_dir, depth=1, **kwargs
            )
        elif entrypoint == "clone_into":
            mock_git.side_effect = clone_into_staging
            manager.clone_into(
                "https://github.com/org/repo", tmp_path / "my-repo", depth=1, **kwargs
            )
        else:
            manager.clone("https://github.com/org/repo", depth=50, **kwargs)
            manager.cleanup()

        call_kwargs = mock_git.call_args[1]
        if expected_branch is None:
            assert "branch" not in call_kwargs
        else:
            assert call_kwargs["branch"] == expected_branch

    def test_clone_with_ssl_retry_passes_branch_on_ssl_retry(self, tmp_path) -> None:
        """branch is passed in BOTH the initial and the SSL retry git clone call."""
        from rootcoz.repository import _clone_with_ssl_retry

        with patch("rootcoz.repository._git_clone") as mock_clone:
            mock_clone.side_effect = [
                GitCommandError("git clone", 128, stderr="SSL certificate problem"),
                MagicMock(),
            ]
            target = tmp_path / "repo"
            target.mkdir()
            _clone_with_ssl_retry(
                "https://example.com/repo", target, depth=1, branch="main"
            )
            assert mock_clone.call_count == 2
            assert mock_clone.call_args_list[0][1].get("branch") == "main"
            assert mock_clone.call_args_list[1][1].get("branch") == "main"
            assert (
                mock_clone.call_args_list[1][1].get("env", {}).get("GIT_SSL_NO_VERIFY")
                == "1"
            )


class TestCloneFailureReasonAcrossGitVersions:
    """git versions word an absent ref differently; the label must not follow git."""

    @pytest.mark.parametrize(
        "stderr",
        [
            pytest.param(f"fatal: reference is not a tree: {'a' * 40}", id="git-2.39"),
            pytest.param(f"fatal: unable to read tree ({'a' * 40})", id="git-2.56"),
        ],
    )
    def test_an_absent_ref_is_commit_or_ref_not_found(self, stderr: str) -> None:
        exc = GitCommandError("git checkout", 128, stderr=stderr)
        assert clone_failure_reason(exc) == "Commit or ref not found"


class TestCloneShaFlow:
    """Mocked SHA fallback behaviors not directly observable in local real-git tests."""

    @patch("rootcoz.repository._git_checkout")
    @patch("rootcoz.repository.Repo")
    @patch("rootcoz.repository._git_fetch")
    @patch("rootcoz.repository._git_clone")
    def test_clone_with_sha_falls_back_when_the_remote_refuses_the_id(
        self,
        mock_git: MagicMock,
        mock_fetch: MagicMock,
        mock_repo_cls: MagicMock,
        mock_checkout: MagicMock,
    ) -> None:
        """A server that refuses the object id is recovered by a blobless --no-checkout clone."""
        manager = RepositoryManager()
        sha = ("abc1234def5678" * 3)[:40]  # pragma: allowlist secret
        mock_fetch.side_effect = GitCommandError(
            "git fetch",
            1,
            stderr="error: Server does not allow request for unadvertised object",
        )
        seen: list[bool] = []

        def clone(_url, directory, **_kwargs) -> None:
            seen.append(any(Path(directory).iterdir()))
            clone_into_staging(_url, directory)

        mock_git.side_effect = clone
        manager.clone("https://github.com/org/repo", depth=50, branch=sha)

        mock_git.assert_called_once()
        assert mock_git.call_args[1]["filter_spec"] == "blob:none"
        assert mock_git.call_args[1]["no_checkout"] is True
        assert seen == [False]
        mock_checkout.assert_called_once()
        assert mock_checkout.call_args[0][1] == sha
        manager.cleanup()

    @patch("rootcoz.repository._has_remote_branch", return_value=False)
    @patch("rootcoz.repository._git_checkout")
    @patch("rootcoz.repository.Repo")
    @patch("rootcoz.repository._git_fetch")
    @patch("rootcoz.repository._git_clone")
    def test_clone_with_sha_raises_a_specific_error_when_the_commit_is_unavailable(
        self,
        mock_git: MagicMock,
        mock_fetch: MagicMock,
        mock_repo_cls: MagicMock,
        mock_checkout: MagicMock,
        _mock_has_remote_branch: MagicMock,
    ) -> None:
        """An absent commit names the repository, the ref and the cause -- no token."""
        manager = RepositoryManager()
        sha = ("abc1234def5678" * 3)[:40]  # pragma: allowlist secret
        mock_fetch.side_effect = GitCommandError(
            "git fetch", 128, stderr="fatal: git upload-pack: not our ref"
        )
        mock_checkout.side_effect = GitCommandError(
            "git checkout", 128, stderr=f"fatal: unable to read tree ({sha})"
        )

        with pytest.raises(CloneRefUnavailableError) as excinfo:
            manager.clone(
                "https://x-token-auth:tok123@github.com/org/repo",  # pragma: allowlist secret
                depth=50,
                branch=sha,
            )

        error = excinfo.value
        assert error.label == "Commit or ref not found"
        assert sha in str(error)
        assert "https://github.com/org/repo" in str(error)
        assert "no branch of that name was found" in str(error)
        assert "not reachable from any branch or tag" not in str(error)
        assert "tok123" not in str(error)  # pragma: allowlist secret
        manager.cleanup()

    @pytest.mark.parametrize(
        ("method", "fetch_stderr"),
        [
            pytest.param(
                "clone",
                "server verification failed: certificate signer not trusted",
                id="clone_ssl_fallback",
            ),
            pytest.param(
                "clone_into",
                "error: Server does not allow request for unadvertised object",
                id="clone_into_refusal_then_ssl",
            ),
        ],
    )
    @patch("rootcoz.repository._git_checkout")
    @patch("rootcoz.repository.Repo")
    @patch("rootcoz.repository._git_fetch")
    @patch("rootcoz.repository._git_clone")
    def test_sha_fallback_retries_ssl_and_propagates_to_checkout(
        self,
        mock_git: MagicMock,
        mock_fetch: MagicMock,
        mock_repo_cls: MagicMock,
        mock_checkout: MagicMock,
        tmp_path: Path,
        method: str,
        fetch_stderr: str,
    ) -> None:
        """Full-clone SHA fallback retries with GIT_SSL_NO_VERIFY and propagates it to checkout."""
        manager = RepositoryManager()
        sha = ("abc1234def5678" * 3)[:40]  # pragma: allowlist secret
        mock_fetch.side_effect = GitCommandError("git fetch", 128, stderr=fetch_stderr)
        mock_git.side_effect = clone_fails_then_succeeds(
            GitCommandError(
                "git clone",
                128,
                stderr="server verification failed: certificate signer not trusted",
            )
        )

        if method == "clone_into":
            mock_repo_cls.init.side_effect = _init_creating_leaf(mock_repo_cls)
            manager.clone_into(
                "https://example.com/repo", tmp_path / "repo", branch=sha
            )
        else:
            manager.clone("https://example.com/repo", depth=1, branch=sha)
            manager.cleanup()

        assert mock_git.call_count == 2
        for call in mock_git.call_args_list:
            assert "depth" not in call[1] and "branch" not in call[1]
            assert call[1]["filter_spec"] == "blob:none"
            assert call[1]["no_checkout"] is True
        assert mock_git.call_args[1]["env"] == {"GIT_SSL_NO_VERIFY": "1"}
        assert mock_checkout.call_args[0][1] == sha
        assert mock_checkout.call_args[1]["env"] == {"GIT_SSL_NO_VERIFY": "1"}

    @patch("rootcoz.repository.Repo")
    @patch("rootcoz.repository._git_fetch")
    @patch("rootcoz.repository._git_clone")
    def test_a_timeout_raises_and_does_not_fall_back(
        self, mock_git: MagicMock, mock_fetch: MagicMock, mock_repo_cls: MagicMock
    ) -> None:
        """A hung remote fails at once: a second rung would spend a second deadline."""
        manager = RepositoryManager()
        sha = ("abc1234def5678" * 3)[:40]  # pragma: allowlist secret
        mock_fetch.side_effect = GitCommandError(
            "git fetch",
            -9,
            stderr='Timeout: the command "git fetch" did not complete in 900 secs.',
        )

        with pytest.raises(CloneRefUnavailableError) as excinfo:
            manager.clone("https://example.com/repo", depth=1, branch=sha)

        assert excinfo.value.label == "Clone timed out"
        mock_git.assert_not_called()
        manager.cleanup()


class TestCloneByRefTypeRealGit:
    """The ladder against real git -- no mocks, ``file://`` bare repos."""

    def test_a_commit_on_no_branch_is_fetched_by_id(
        self, ref_repo, tmp_path, monkeypatch
    ) -> None:
        """A commit no ref advertises: today ``unable to read tree``, after: HEAD is it."""
        _pin_protocol(monkeypatch, "2")
        target = tmp_path / "clone"

        _clone_by_ref_type(
            ref_repo["url"], target, branch=ref_repo["dangling"], depth=1
        )

        assert _run_git(target, "rev-parse", "HEAD") == ref_repo["dangling"]
        assert _run_git(target, "rev-list", "--count", "HEAD") == "1"
        assert ref_repo["dangling"] in (target / ".git" / "shallow").read_text()

    @pytest.mark.parametrize(
        ("version", "depth_bounded"),
        [("2", True), ("0", False)],
        ids=["protocol-v2-fetch-rung", "protocol-v0-full-clone-rung"],
    )
    def test_an_unadvertised_ancestor_is_obtained_either_way(
        self, ref_repo, tmp_path, monkeypatch, version: str, depth_bounded: bool
    ) -> None:
        """v2 fetches the id; v0 refuses it and the full-clone rung recovers the commit."""
        _pin_protocol(monkeypatch, version)
        target = tmp_path / "clone"
        ancestor = ref_repo["shas"][-5]

        _clone_by_ref_type(ref_repo["url"], target, branch=ancestor, depth=1)

        assert _run_git(target, "rev-parse", "HEAD") == ancestor
        count = int(_run_git(target, "rev-list", "--count", "HEAD"))
        assert (count == 1) is depth_bounded

    def test_a_commit_the_remote_does_not_have_raises_and_names_it(
        self, ref_repo, tmp_path, monkeypatch
    ) -> None:
        """A ref that is nowhere raises the specific error, naming the repo and the ref."""
        _pin_protocol(monkeypatch, "2")
        absent = "1" * 40
        target = tmp_path / "clone"

        with pytest.raises(CloneRefUnavailableError) as excinfo:
            _clone_by_ref_type(ref_repo["url"], target, branch=absent, depth=1)

        assert excinfo.value.label == "Commit or ref not found"
        assert absent in str(excinfo.value)
        assert sanitize_clone_url(ref_repo["url"]) in str(excinfo.value)

    def test_a_40_hex_branch_name_resolves_to_the_branch(
        self, ref_repo, tmp_path, monkeypatch
    ) -> None:
        """git never DWIMs 40 hex as a ref name; ``origin/<ref>`` is what resolves it."""
        _pin_protocol(monkeypatch, "2")
        target = tmp_path / "clone"

        _clone_by_ref_type(
            ref_repo["url"], target, branch=ref_repo["hex_branch"], depth=1
        )

        assert _run_git(target, "rev-parse", "HEAD") == ref_repo["shas"][58]

    def test_a_branch_ref_stays_shallow(self, ref_repo, tmp_path, monkeypatch) -> None:
        """A branch ref keeps the shallow path: fewer commits, not ``--depth`` of them."""
        _pin_protocol(monkeypatch, "2")
        target = tmp_path / "clone"
        full = tmp_path / "full"

        _clone_by_ref_type(ref_repo["url"], target, branch="main", depth=10)
        _clone_by_ref_type(ref_repo["url"], full, branch="main")

        assert _run_git(target, "rev-parse", "HEAD") == ref_repo["shas"][-1]
        assert (target / ".git" / "shallow").read_text().strip()
        shallow = int(_run_git(target, "rev-list", "--count", "HEAD"))
        assert shallow < int(_run_git(full, "rev-list", "--count", "HEAD"))

    def test_an_abbreviated_id_resolves_through_local_resolution(
        self, ref_repo, tmp_path, monkeypatch
    ) -> None:
        """A 7-39 hex ref keeps today's behaviour: full clone, then a local checkout."""
        _pin_protocol(monkeypatch, "2")
        target = tmp_path / "clone"
        abbreviated = ref_repo["shas"][-5][:8]

        _clone_by_ref_type(ref_repo["url"], target, branch=abbreviated, depth=1)

        assert _run_git(target, "rev-parse", "HEAD") == ref_repo["shas"][-5]


class TestCloneTimeoutIsEnforced:
    """A remote that stops answering must not hold the clone open past the deadline."""

    def test_the_clone_runs_in_its_own_group_and_the_deadline_is_labelled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The clone gets a session of its own, and a timeout carries the label.

        GitPython's watchdog SIGKILLs the ``git`` parent only. ``git-remote-https``
        inherits stdout/stderr, so ``communicate()`` never sees EOF -- measured,
        ``git.clone(..., kill_after_timeout=3)`` against a listener that accepts and
        never answers was still blocked past 25 s on ``https://`` (``git://``
        returned at 3.06 s) with the helper surviving. Its own process group is what
        makes a kill reach the helper; without it the group below is the caller's.
        """
        pgid_file = tmp_path / "pgid"
        fake_git = tmp_path / "fake-git"
        # The group comes from the kernel, not from ``ps``: a minimal container has
        # none, and the redirection alone would leave an empty file behind. The
        # interpreter already running this test is sleeping, so no ``sleep`` binary
        # either -- and it reports the group itself, because the shim is SIGKILLed
        # as a group and its pid is gone by the time the assertion runs.
        fake_git.write_text(
            "#!/bin/sh\n"
            f'exec "{sys.executable}" -c "\n'
            "import os, sys, time\n"
            "open(sys.argv[1], 'w').write(str(os.getpgid(0)))\n"
            "time.sleep(60)\n"  # hangs like a remote that accepts and never answers
            f'" "{pgid_file}"\n'
        )
        fake_git.chmod(0o755)
        monkeypatch.setattr(git.cmd.Git, "GIT_PYTHON_GIT_EXECUTABLE", str(fake_git))

        started = time.monotonic()
        with pytest.raises(GitCommandError) as excinfo:
            _git_clone(
                "https://example.invalid/repo.git",
                tmp_path / "clone",
                kill_after_timeout=1,
                depth=1,
                branch="main",
            )
        elapsed = time.monotonic() - started

        assert elapsed < 10, f"the deadline did not fire: {elapsed:.1f}s"
        assert clone_failure_reason(excinfo.value) == "Clone timed out"
        recorded_group = pgid_file.read_text().strip()
        assert recorded_group, "the fake git never ran: it recorded no process group"
        assert int(recorded_group) != os.getpgid(0), (
            "the clone shares the caller's process group, so the timeout cannot "
            "kill a git-remote-https helper holding the pipes"
        )

    @pytest.mark.parametrize("scheme", ["https", "git"])
    def test_clone_into_sha_against_silent_listener_times_out_and_kills_helpers(
        self,
        scheme: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A silent listener on commit-ID fetch times out, never falls back, and leaves no open socket."""
        for var in (
            "HTTPS_PROXY",
            "https_proxy",
            "HTTP_PROXY",
            "http_proxy",
            "ALL_PROXY",
            "all_proxy",
        ):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        budget = 2.0
        monkeypatch.setattr("rootcoz.repository._clone_timeout", lambda: budget)

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        srv.settimeout(0.1)
        port = srv.getsockname()[1]

        accepted: list[socket.socket] = []
        stop_event = threading.Event()

        def _accept_loop() -> None:
            while not stop_event.is_set():
                try:
                    conn, _ = srv.accept()
                except TimeoutError, OSError:
                    continue
                accepted.append(conn)

        accept_thread = threading.Thread(target=_accept_loop, daemon=True)
        accept_thread.start()

        target = tmp_path / "repo"
        caught: list[BaseException] = []

        def _run_clone() -> None:
            try:
                RepositoryManager().clone_into(
                    f"{scheme}://127.0.0.1:{port}/org/repo.git",
                    target,
                    branch="a" * 40,
                )
            except BaseException as exc:  # noqa: BLE001
                caught.append(exc)

        worker = threading.Thread(target=_run_clone, daemon=True)
        try:
            started = time.monotonic()
            worker.start()
            worker.join(timeout=budget + 5.0)
            elapsed = time.monotonic() - started

            assert not worker.is_alive(), (
                f"clone_into hung past {elapsed:.2f}s against silent {scheme}:// listener"
            )
            assert elapsed < budget + 5.0, (
                f"expected timeout within {budget + 5.0:.1f}s, got {elapsed:.2f}s"
            )
            assert len(caught) == 1
            assert isinstance(caught[0], CloneRefUnavailableError)
            assert caught[0].label == "Clone timed out"

            stop_event.set()
            accept_thread.join(timeout=2.0)
            srv.setblocking(False)
            while True:
                try:
                    conn, _ = srv.accept()
                except BlockingIOError:
                    break
                accepted.append(conn)
            srv.close()

            assert len(accepted) == 1, (
                f"expected 1 connection (no full-clone fallback), got {len(accepted)}"
            )
            for conn in accepted:
                conn.settimeout(1.0)
                while conn.recv(4096):
                    pass

            assert not target.exists()
            assert not (tmp_path / ".staging" / "repo").exists()
        finally:
            stop_event.set()
            with contextlib.suppress(OSError):
                srv.close()
            accept_thread.join(timeout=2.0)
            for conn in accepted:
                with contextlib.suppress(OSError):
                    conn.shutdown(socket.SHUT_RDWR)
                with contextlib.suppress(OSError):
                    conn.close()
            if worker.is_alive():
                worker.join(timeout=5.0)

    def test_git_fetch_runs_in_its_own_group_and_passes_stderr_on_nonzero_exit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_git_fetch isolates and kills grandchild helpers on timeout, and preserves stderr labels."""
        fifo_path = tmp_path / "child.fifo"
        os.mkfifo(fifo_path)
        pgid_file = tmp_path / "pgid"
        argv_file = tmp_path / "argv"
        fake_git = tmp_path / "fake-git"
        fake_git.write_text(
            f"#!{sys.executable}\n"
            "import os, subprocess, sys, time\n"
            f"open({str(pgid_file)!r}, 'w').write(str(os.getpgid(0)))\n"
            f"open({str(argv_file)!r}, 'w').write('\\n'.join(sys.argv[1:]))\n"
            "subprocess.Popen(\n"
            "    [\n"
            "        sys.executable,\n"
            "        '-c',\n"
            '        \'import sys, time; f = open(sys.argv[1], "wb", buffering=0); f.write(b"1"); time.sleep(60)\',\n'
            f"        {str(fifo_path)!r},\n"
            "    ],\n"
            "    stdin=subprocess.DEVNULL,\n"
            "    stdout=subprocess.DEVNULL,\n"
            "    stderr=subprocess.DEVNULL,\n"
            ")\n"
            "time.sleep(60)\n"
        )
        fake_git.chmod(0o755)
        monkeypatch.setattr(git.cmd.Git, "GIT_PYTHON_GIT_EXECUTABLE", str(fake_git))

        read_fd = os.open(fifo_path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            started = time.monotonic()
            with pytest.raises(GitCommandError) as excinfo:
                _git_fetch(tmp_path, "a" * 40, depth=2, kill_after_timeout=2)
            elapsed = time.monotonic() - started

            assert elapsed < 5.0, f"_git_fetch timeout took {elapsed:.2f}s"
            assert clone_failure_reason(excinfo.value) == "Clone timed out"
            assert argv_file.read_text().splitlines() == [
                "fetch",
                "--depth",
                "2",
                "--",
                "origin",
                "a" * 40,
            ]
            recorded_group = pgid_file.read_text().strip()
            assert recorded_group
            assert int(recorded_group) != os.getpgid(0)

            ready, _, _ = select.select([read_fd], [], [], 1.0)
            assert ready, "grandchild never wrote readiness marker to child.fifo"
            assert os.read(read_fd, 1) == b"1"
            eof_ready, _, _ = select.select([read_fd], [], [], 1.0)
            assert eof_ready, (
                "grandchild still holds child.fifo open after group SIGKILL"
            )
            assert os.read(read_fd, 16) == b""
        finally:
            os.close(read_fd)

        ssl_git = tmp_path / "ssl-git"
        ssl_git.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "sys.stderr.write('server verification failed: certificate signer not trusted\\n')\n"
            "sys.exit(128)\n"
        )
        ssl_git.chmod(0o755)
        monkeypatch.setattr(git.cmd.Git, "GIT_PYTHON_GIT_EXECUTABLE", str(ssl_git))

        with pytest.raises(GitCommandError) as ssl_exc:
            _git_fetch(tmp_path, "a" * 40, depth=2, kill_after_timeout=5)
        assert clone_failure_reason(ssl_exc.value) == "SSL verification failed"


class TestCloneIntoWithToken:
    """Tests for clone_into with token parameter."""

    @pytest.mark.parametrize(
        ("extra_kwargs", "expected_url"),
        [
            pytest.param(
                {"token": "tok123"},  # pragma: allowlist secret
                "https://x-token-auth:tok123@github.com/org/repo",  # pragma: allowlist secret
                id="with_token",
            ),
            pytest.param({}, "https://github.com/org/repo", id="without_token"),
            pytest.param(
                {"token": None}, "https://github.com/org/repo", id="none_token"
            ),
        ],
    )
    @patch("rootcoz.repository._git_clone")
    def test_clone_into_token_handling(
        self,
        mock_git: MagicMock,
        tmp_path: Path,
        extra_kwargs: dict,
        expected_url: str,
    ) -> None:
        manager = RepositoryManager()
        target = tmp_path / "my-repo"
        mock_git.side_effect = clone_into_staging
        manager.clone_into(
            "https://github.com/org/repo", target, depth=1, **extra_kwargs
        )
        mock_git.assert_called_once_with(
            expected_url,
            staging_of(target),
            depth=1,
            kill_after_timeout=ANY,
        )


class TestSharedPrintableDiagnostic:
    """#569: one printable helper, no private copy in this module.

    ``clone_failure_reason`` answers a closed-set label; the message it feeds is
    built by ``_ref_message`` (the second former ``_printable`` call site).
    """

    def test_clone_failure_reason_keeps_its_label(self) -> None:
        exc = GitCommandError(
            ["git", "clone"], 128, stderr="fatal: couldn't find remote ref main"
        )
        assert clone_failure_reason(exc) == "Commit or ref not found"

    @pytest.mark.parametrize("ref", ["main", "0" * 40])
    def test_ref_message_is_one_printable_line(self, ref: str) -> None:
        exc = GitCommandError(
            ["git", "checkout"], 128, stderr="\x1b[31mremote: nope\x1b[0m\r\n"
        )
        message = _ref_message("https://example.invalid/repo.git", ref, exc)
        assert message.startswith("Cannot clone https://example.invalid/repo.git")
        assert "\n" not in message
        assert "\r" not in message
        assert "\x1b" not in message
        assert all(ch.isprintable() for ch in message)
        # The ANSI sequence collapses to a space, not to the literal "[31m".
        assert "[31m" not in message


class TestCredentialScrubbingHardening:
    """Regression tests for #615 — scrub embedded URL credentials from .git/config."""

    def test_clone_into_scrubs_embedded_url_credentials_without_token(
        self, ref_repo: dict, tmp_path: Path
    ) -> None:
        """Embedded userinfo and query credentials are scrubbed even when token=None."""
        cred_url = (
            "https://alice:DUMMY_URL_PASS@git.example.com/org/repo.git"  # pragma: allowlist secret
            "?token=DUMMY_QUERY_SECRET#frag"
        )

        def fake_git_clone(url: str, clone_dir: Path, **_kwargs) -> None:
            subprocess.run(
                ["git", "clone", "-q", "--depth", "1", ref_repo["url"], str(clone_dir)],
                check=True,
            )
            # Simulate git clone recording the credentialed URL in .git/config
            subprocess.run(
                ["git", "-C", str(clone_dir), "remote", "set-url", "origin", url],
                check=True,
            )

        target = tmp_path / "workspace" / "repo"
        target.parent.mkdir()
        with patch("rootcoz.repository._git_clone", side_effect=fake_git_clone):
            RepositoryManager().clone_into(cred_url, target, depth=1, token=None)

        config_text = (target / ".git" / "config").read_text(encoding="utf-8")
        assert "https://git.example.com/org/repo.git" in config_text
        assert "DUMMY_URL_PASS" not in config_text
        assert "DUMMY_QUERY_SECRET" not in config_text
        assert "alice:" not in config_text

        # Non-authenticated local git operations still work
        status = subprocess.run(
            ["git", "-C", str(target), "status", "--porcelain"],
            check=True,
            capture_output=True,
            text=True,
        )
        assert status.returncode == 0
        log = subprocess.run(
            ["git", "-C", str(target), "log", "-1", "--oneline"],
            check=True,
            capture_output=True,
            text=True,
        )
        assert log.stdout.strip()

    def test_clone_into_scrubs_embedded_url_credentials_with_token(
        self, ref_repo: dict, tmp_path: Path
    ) -> None:
        """Both injected token and embedded URL userinfo/query are scrubbed from .git/config."""
        cred_url = (
            "https://alice:DUMMY_URL_PASS@git.example.com/org/repo.git"  # pragma: allowlist secret
            "?token=DUMMY_QUERY_SECRET"
        )

        def fake_git_clone(url: str, clone_dir: Path, **_kwargs) -> None:
            subprocess.run(
                ["git", "clone", "-q", "--depth", "1", ref_repo["url"], str(clone_dir)],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(clone_dir), "remote", "set-url", "origin", url],
                check=True,
            )

        target = tmp_path / "workspace" / "repo"
        target.parent.mkdir()
        with patch("rootcoz.repository._git_clone", side_effect=fake_git_clone):
            RepositoryManager().clone_into(
                cred_url,
                target,
                depth=1,
                token="DUMMY_ARG_TOKEN",  # pragma: allowlist secret
            )

        config_text = (target / ".git" / "config").read_text(encoding="utf-8")
        assert "https://git.example.com/org/repo.git" in config_text
        assert "DUMMY_URL_PASS" not in config_text
        assert "DUMMY_QUERY_SECRET" not in config_text
        assert "DUMMY_ARG_TOKEN" not in config_text
        assert "x-token-auth" not in config_text

    @patch("rootcoz.repository._git_checkout")
    @patch("rootcoz.repository.Repo")
    @patch("rootcoz.repository._git_fetch")
    def test_clone_into_sha_with_token_scrubs_credentials(
        self,
        mock_fetch: MagicMock,
        mock_repo_cls: MagicMock,
        _mock_checkout: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Full-commit clone injects token on fetch remote and scrubs it in staging."""
        manager = RepositoryManager()
        sha = ("abc1234def5678" * 3)[:40]  # pragma: allowlist secret
        target = tmp_path / "my-repo"
        staging = staging_of(target)
        mock_repo_cls.init.side_effect = _init_creating_leaf(mock_repo_cls)

        with (
            patch("shutil.which", return_value="/usr/bin/git"),
            patch("rootcoz.repository.subprocess") as mock_subprocess,
        ):
            mock_subprocess.run.return_value.returncode = 0
            manager.clone_into(
                "https://github.com/org/repo",
                target,
                depth=1,
                branch=sha,
                token="tok123",  # pragma: allowlist secret
            )

        remote_url = mock_repo_cls.init.return_value.create_remote.call_args[0][1]
        assert "tok123" in remote_url  # pragma: allowlist secret
        mock_fetch.assert_called_once()
        assert mock_fetch.call_args[0] == (staging, sha)
        assert mock_fetch.call_args[1]["depth"] == 1
        assert mock_fetch.call_args[1]["kill_after_timeout"] > 0
        mock_subprocess.run.assert_called_once()
        assert mock_subprocess.run.call_args[1]["cwd"] == staging
        assert mock_subprocess.run.call_args[0][0][-1] == "https://github.com/org/repo"

    def test_clone_into_scrubs_credentials_on_error_path(
        self, ref_repo: dict, tmp_path: Path
    ) -> None:
        """On clone failure after .git/config is written, credentials are scrubbed before cleanup."""
        cred_url = "https://alice:DUMMY_ERR_PASS@git.example.com/org/repo.git?token=ERR_Q"  # pragma: allowlist secret
        observed_before_delete: list[str] = []

        def fake_clone_fail(url: str, staging_dir: Path, **_kwargs) -> None:
            subprocess.run(
                [
                    "git",
                    "clone",
                    "-q",
                    "--depth",
                    "1",
                    ref_repo["url"],
                    str(staging_dir),
                ],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(staging_dir), "remote", "set-url", "origin", url],
                check=True,
            )
            raise GitCommandError(["git", "clone"], 128, stderr="fatal: simulated")

        from rootcoz import repository as repo_module

        real_delete_tree = repo_module.delete_tree

        def spy_delete_tree(path: Path):
            cfg = path / ".git" / "config"
            if cfg.is_file():
                observed_before_delete.append(cfg.read_text(encoding="utf-8"))
            return real_delete_tree(path)

        target = tmp_path / "workspace" / "repo"
        target.parent.mkdir()
        with (
            patch("rootcoz.repository._git_clone", side_effect=fake_clone_fail),
            patch("rootcoz.repository.delete_tree", side_effect=spy_delete_tree),
            pytest.raises(GitCommandError),
        ):
            RepositoryManager().clone_into(cred_url, target, depth=1, token=None)

        assert observed_before_delete, "Expected .git/config to exist before delete"
        assert "DUMMY_ERR_PASS" not in observed_before_delete[0]
        assert "ERR_Q" not in observed_before_delete[0]
        assert "https://git.example.com/org/repo.git" in observed_before_delete[0]
        assert not target.exists()

    def test_clone_scrubs_embedded_url_credentials(
        self, ref_repo: dict, tmp_path: Path
    ) -> None:
        """RepositoryManager.clone() also scrubs embedded credentials from .git/config."""
        cred_url = "https://bob:DUMMY_CLONE_PASS@git.example.com/org/repo.git?token=CLONE_Q"  # pragma: allowlist secret

        def fake_git_clone(url: str, clone_dir: Path, **_kwargs) -> None:
            subprocess.run(
                ["git", "clone", "-q", "--depth", "1", ref_repo["url"], str(clone_dir)],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(clone_dir), "remote", "set-url", "origin", url],
                check=True,
            )

        manager = RepositoryManager()
        try:
            with patch("rootcoz.repository._git_clone", side_effect=fake_git_clone):
                cloned = manager.clone(cred_url, depth=1)

            config_text = (cloned / ".git" / "config").read_text(encoding="utf-8")
            assert "https://git.example.com/org/repo.git" in config_text
            assert "DUMMY_CLONE_PASS" not in config_text
            assert "CLONE_Q" not in config_text
        finally:
            manager.cleanup()

    def test_clone_into_sha_scrubs_fetch_head_and_reflogs(
        self, ref_repo: dict, tmp_path: Path
    ) -> None:
        """SHA fetch path leaves no credentials in .git/config, FETCH_HEAD, or .git/logs."""
        cred_url = (
            "https://alice:DUMMY_SHA_PASS@git.example.com/org/repo.git"  # pragma: allowlist secret
            "?token=DUMMY_SHA_QUERY"
        )
        sha = ref_repo["shas"][-1]

        def fake_fetch_by_id(
            url: str, target_dir: Path, fetch_sha: str, depth: int | None, _deadline
        ) -> bool:
            subprocess.run(["git", "init", "-q", str(target_dir)], check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(target_dir),
                    "remote",
                    "add",
                    "origin",
                    ref_repo["url"],
                ],
                check=True,
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(target_dir),
                    "fetch",
                    "-q",
                    "--depth",
                    str(depth or 1),
                    "origin",
                    fetch_sha,
                ],
                check=True,
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(target_dir),
                    "checkout",
                    "-q",
                    "--detach",
                    "FETCH_HEAD",
                ],
                check=True,
            )
            # Simulate credentialed URL recorded in .git/config and FETCH_HEAD
            subprocess.run(
                ["git", "-C", str(target_dir), "remote", "set-url", "origin", url],
                check=True,
            )
            fetch_head = target_dir / ".git" / "FETCH_HEAD"
            fetch_head.write_text(f"{fetch_sha}\t\t'{fetch_sha}' of {url}\n")
            return True

        target = tmp_path / "workspace" / "repo"
        target.parent.mkdir()
        with patch(
            "rootcoz.repository._fetch_commit_by_id", side_effect=fake_fetch_by_id
        ):
            RepositoryManager().clone_into(cred_url, target, depth=1, branch=sha)

        for git_file in (target / ".git").rglob("*"):
            if git_file.is_file():
                content = git_file.read_text(errors="ignore")
                assert "DUMMY_SHA_PASS" not in content, f"Leaked in {git_file}"
                assert "DUMMY_SHA_QUERY" not in content, f"Leaked in {git_file}"
        assert "https://git.example.com/org/repo.git" in (
            target / ".git" / "config"
        ).read_text(encoding="utf-8")

    def test_scrub_uses_git_python_executable_when_path_lacks_git(
        self, ref_repo: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_scrub_credentials falls back to Git.GIT_PYTHON_GIT_EXECUTABLE when PATH lacks git."""
        import shutil

        real_git = shutil.which("git")
        assert real_git is not None
        cred_url = "https://alice:DUMMY_PATH_PASS@git.example.com/org/repo.git"  # pragma: allowlist secret

        def fake_git_clone(url: str, clone_dir: Path, **_kwargs) -> None:
            subprocess.run(
                [
                    real_git,
                    "clone",
                    "-q",
                    "--depth",
                    "1",
                    ref_repo["url"],
                    str(clone_dir),
                ],
                check=True,
            )
            subprocess.run(
                [real_git, "-C", str(clone_dir), "remote", "set-url", "origin", url],
                check=True,
            )

        target = tmp_path / "workspace" / "repo"
        target.parent.mkdir()
        monkeypatch.setattr(git.cmd.Git, "GIT_PYTHON_GIT_EXECUTABLE", real_git)
        with (
            patch("rootcoz.repository._git_clone", side_effect=fake_git_clone),
            patch("rootcoz.repository.shutil.which", return_value=None),
        ):
            RepositoryManager().clone_into(cred_url, target, depth=1)

        config_text = (target / ".git" / "config").read_text(encoding="utf-8")
        assert "DUMMY_PATH_PASS" not in config_text
        assert "https://git.example.com/org/repo.git" in config_text

    def test_clone_into_fails_closed_when_scrub_fails(
        self, ref_repo: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """If scrubbing fails after a clone, staging is deleted and target_dir is never populated."""
        cred_url = "https://alice:DUMMY_FAIL_PASS@git.example.com/org/repo.git"  # pragma: allowlist secret

        def fake_git_clone(url: str, clone_dir: Path, **_kwargs) -> None:
            subprocess.run(
                ["git", "clone", "-q", "--depth", "1", ref_repo["url"], str(clone_dir)],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(clone_dir), "remote", "set-url", "origin", url],
                check=True,
            )

        target = tmp_path / "workspace" / "repo"
        target.parent.mkdir()
        monkeypatch.setattr(git.cmd.Git, "GIT_PYTHON_GIT_EXECUTABLE", None)
        with (
            patch("rootcoz.repository._git_clone", side_effect=fake_git_clone),
            patch("rootcoz.repository.shutil.which", return_value=None),
            pytest.raises(RuntimeError, match="git executable not found"),
        ):
            RepositoryManager().clone_into(cred_url, target, depth=1)

        assert not target.exists()
        assert not staging_of(target).exists()

    def test_clone_into_deletes_staging_when_scrub_errors_on_failed_clone(
        self, ref_repo: dict, tmp_path: Path
    ) -> None:
        """A scrub error after a failed clone must not mask the clone error or strand staging."""
        cred_url = "https://alice:DUMMY_STRAND_PASS@git.example.com/org/repo.git"  # pragma: allowlist secret

        def fake_clone_fail(url: str, staging_dir: Path, **_kwargs) -> None:
            subprocess.run(
                [
                    "git",
                    "clone",
                    "-q",
                    "--depth",
                    "1",
                    ref_repo["url"],
                    str(staging_dir),
                ],
                check=True,
            )
            raise GitCommandError(
                ["git", "clone"], 128, stderr="fatal: simulated clone error"
            )

        target = tmp_path / "workspace" / "repo"
        target.parent.mkdir()
        with (
            patch("rootcoz.repository._git_clone", side_effect=fake_clone_fail),
            patch(
                "rootcoz.repository._scrub_credentials",
                side_effect=OSError("git spawn failed"),
            ),
            pytest.raises(GitCommandError, match="simulated clone error"),
        ):
            RepositoryManager().clone_into(cred_url, target, depth=1)

        assert not target.exists()
        assert not staging_of(target).exists()


class TestPartialCloneAndFallbacks:
    """Issue #702: blobless partial cloning, promisor/filter fallback, SSL gating, and checkout timeout."""

    @staticmethod
    def _make_distinct_blob_repo(tmp_path: Path, count: int = 20) -> dict:
        """Create a bare repo with *count* commits, each holding one unique blob."""
        bare = tmp_path / "partial-served.git"
        subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
        subprocess.run(
            ["git", "-C", str(bare), "config", "uploadpack.allowFilter", "true"],
            check=True,
        )
        work = tmp_path / "seed-work"
        subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True)
        shas: list[str] = []
        for idx in range(count):
            if idx > 0:
                (work / f"blob_{idx - 1}.txt").unlink()
            (work / f"blob_{idx}.txt").write_text(f"payload-{idx}-" + ("x" * 2048))
            _run_git(work, "add", "-A")
            _run_git(work, *_IDENTITY, "commit", "-q", "-m", f"commit {idx}")
            shas.append(_run_git(work, "rev-parse", "HEAD"))
        _run_git(work, "push", "-q", "origin", "HEAD:main")
        _run_git(bare, "symbolic-ref", "HEAD", "refs/heads/main")
        return {"bare": bare, "url": f"file://{bare}", "shas": shas}

    @staticmethod
    def _blob_count(repo_dir: Path) -> int:
        lines = _run_git(
            repo_dir,
            "cat-file",
            "--batch-check=%(objecttype)",
            "--batch-all-objects",
        ).splitlines()
        return lines.count("blob")

    def test_abbreviated_sha_fallback_uses_blobless_no_checkout_and_fetches_one_blob(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Abbreviated-SHA fallback transfers only the target commit's blobs, not all history."""
        _pin_protocol(monkeypatch, "2")
        fixture = self._make_distinct_blob_repo(tmp_path, count=20)
        target = tmp_path / "clone-short-sha"
        short_sha = fixture["shas"][5][:12]

        _clone_by_ref_type(fixture["url"], target, branch=short_sha, depth=1)

        assert _run_git(target, "rev-parse", "HEAD") == fixture["shas"][5]
        assert self._blob_count(target) == 1
        assert (target / "blob_5.txt").is_file()
        assert not (target / "blob_19.txt").exists()

    def test_multi_commit_shallow_clone_keeps_blobs_for_offline_history_after_scrub(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Bounded depth > 1 keeps blobs so git show/log -p work offline on scrubbed private repos."""
        _pin_protocol(monkeypatch, "2")
        fixture = self._make_distinct_blob_repo(tmp_path, count=20)
        target = tmp_path / "clone-depth-10"

        _clone_by_ref_type(fixture["url"], target, branch="main", depth=10)
        # Simulate credential scrubbing removing remote access
        _run_git(
            target,
            "remote",
            "set-url",
            "origin",
            "https://offline.invalid/org/repo.git",
        )

        assert _run_git(target, "rev-list", "--count", "HEAD") == "10"
        assert self._blob_count(target) == 10
        assert (target / "blob_19.txt").is_file()
        # Historical commit diff/show works completely offline without promisor fetch
        shown = _run_git(target, "show", "HEAD~5")
        assert "payload-14-" in shown

    def test_fetch_commit_by_id_depth_none_uses_blobless_filter_and_bounded_keeps_blobs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Full-SHA by-id fetch uses --filter=blob:none when depth=None, and keeps blobs when bounded."""
        _pin_protocol(monkeypatch, "2")
        fixture = self._make_distinct_blob_repo(tmp_path, count=20)

        t_unbounded = tmp_path / "fetch-depth-none"
        _clone_by_ref_type(
            fixture["url"], t_unbounded, branch=fixture["shas"][15], depth=None
        )
        assert _run_git(t_unbounded, "rev-parse", "HEAD") == fixture["shas"][15]
        assert self._blob_count(t_unbounded) == 1
        assert (t_unbounded / "blob_15.txt").is_file()

        t_bounded = tmp_path / "fetch-depth-10"
        _clone_by_ref_type(
            fixture["url"], t_bounded, branch=fixture["shas"][15], depth=10
        )
        assert _run_git(t_bounded, "rev-parse", "HEAD") == fixture["shas"][15]
        assert _run_git(t_bounded, "rev-list", "--count", "HEAD") == "10"
        assert self._blob_count(t_bounded) == 10
        assert (t_bounded / "blob_15.txt").is_file()

    def test_depth_1_branch_and_sha_omit_filter_spec(self, tmp_path: Path) -> None:
        """depth=1 omits --filter=blob:none on both branch clone and full-SHA by-id fetch."""
        sha = "a" * 40
        with patch(
            "rootcoz.repository._git_clone", side_effect=clone_into_staging
        ) as mock_clone:
            RepositoryManager().clone_into(
                "https://github.com/org/repo",
                tmp_path / "branch-d1",
                depth=1,
                branch="main",
            )
            assert "filter_spec" not in mock_clone.call_args[1]

        with (
            patch("rootcoz.repository.Repo") as mock_repo_cls,
            patch("rootcoz.repository._git_fetch") as mock_fetch,
            patch("rootcoz.repository._git_checkout") as mock_checkout,
        ):
            mock_repo_cls.init.side_effect = _init_creating_leaf(mock_repo_cls)
            RepositoryManager().clone_into(
                "https://github.com/org/repo",
                tmp_path / "sha-d1",
                depth=1,
                branch=sha,
            )
            assert "filter_spec" not in mock_fetch.call_args[1]
            mock_checkout.assert_called_once()

    def test_real_git_allowfilter_false_succeeds_for_shallow_and_sha_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When remote disables uploadpack.allowFilter, clones still succeed cleanly."""
        _pin_protocol(monkeypatch, "2")
        fixture = self._make_distinct_blob_repo(tmp_path, count=10)
        _run_git(fixture["bare"], "config", "uploadpack.allowFilter", "false")

        t_branch = tmp_path / "allowfilter-false-branch"
        _clone_by_ref_type(fixture["url"], t_branch, branch="main", depth=5)
        assert _run_git(t_branch, "rev-parse", "HEAD") == fixture["shas"][-1]
        assert (t_branch / "blob_9.txt").is_file()

        t_sha = tmp_path / "allowfilter-false-sha"
        _clone_by_ref_type(
            fixture["url"], t_sha, branch=fixture["shas"][3][:10], depth=1
        )
        assert _run_git(t_sha, "rev-parse", "HEAD") == fixture["shas"][3]
        assert (t_sha / "blob_3.txt").is_file()

    def test_real_git_promisor_checkout_refusal_falls_back_cleanly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """protocol.version=0 + allowFilter=true + allowAnySHA1InWant=false hard-fails promisor checkout and recovers."""
        _pin_protocol(monkeypatch, "0")
        fixture = self._make_distinct_blob_repo(tmp_path, count=8)
        _run_git(fixture["bare"], "config", "uploadpack.allowFilter", "true")
        _run_git(fixture["bare"], "config", "uploadpack.allowAnySHA1InWant", "false")

        t_branch = tmp_path / "promisor-fail-branch"
        _clone_by_ref_type(fixture["url"], t_branch, branch="main", depth=None)
        assert _run_git(t_branch, "rev-parse", "HEAD") == fixture["shas"][-1]
        assert (t_branch / "blob_7.txt").is_file()

        t_sha = tmp_path / "promisor-fail-sha"
        _clone_by_ref_type(
            fixture["url"], t_sha, branch=fixture["shas"][2][:10], depth=1
        )
        assert _run_git(t_sha, "rev-parse", "HEAD") == fixture["shas"][2]
        assert (t_sha / "blob_2.txt").is_file()

    def test_explicit_filter_error_retries_without_filter_and_redacts_query_credentials(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Explicit filter rejection resets target, drops filter_spec, and strips query/fragment in logs."""
        from rootcoz.repository import _clone_with_ssl_retry

        caplog.set_level("INFO", logger="rootcoz.repository")
        target = tmp_path / "repo"
        target.mkdir()
        cred_url = (
            "https://alice:DUMMY_PASS_702@git.example.com/org/repo.git"  # pragma: allowlist secret
            "?token=QUERY_SECRET_702#frag_secret"
        )
        with patch("rootcoz.repository._git_clone") as mock_clone:
            mock_clone.side_effect = [
                GitCommandError("git clone", 128, stderr="fatal: invalid filter-spec"),
                None,
            ]
            ssl_no_verify = _clone_with_ssl_retry(
                cred_url, target, depth=10, branch="main", filter_spec="blob:none"
            )

        assert ssl_no_verify is False
        assert mock_clone.call_count == 2
        assert mock_clone.call_args_list[0][1]["filter_spec"] == "blob:none"
        assert "filter_spec" not in mock_clone.call_args_list[1][1]
        log_text = caplog.text
        assert "QUERY_SECRET_702" not in log_text
        assert "DUMMY_PASS_702" not in log_text
        assert "frag_secret" not in log_text

    def test_ssl_error_during_promisor_checkout_retries_ssl_before_dropping_filter(
        self, tmp_path: Path
    ) -> None:
        """An SSL error during promisor checkout sets GIT_SSL_NO_VERIFY=1 before dropping --filter."""
        from rootcoz.repository import _clone_with_ssl_retry

        target = tmp_path / "repo"
        target.mkdir()
        with patch("rootcoz.repository._git_clone") as mock_clone:
            mock_clone.side_effect = [
                GitCommandError(
                    "git clone",
                    128,
                    stderr=(
                        "fatal: unable to access: SSL certificate problem: self signed certificate\n"
                        "fatal: could not fetch abc from promisor remote"
                    ),
                ),
                None,
            ]
            ssl_no_verify = _clone_with_ssl_retry(
                "https://git.example.com/org/repo.git",
                target,
                depth=10,
                branch="main",
                filter_spec="blob:none",
            )

        assert ssl_no_verify is True
        assert mock_clone.call_count == 2
        assert mock_clone.call_args_list[1][1]["filter_spec"] == "blob:none"
        assert mock_clone.call_args_list[1][1]["env"] == {"GIT_SSL_NO_VERIFY": "1"}

    def test_non_ssl_error_on_openssl_url_or_git_scheme_never_retries_with_ssl_no_verify(
        self, tmp_path: Path
    ) -> None:
        """Repo/branch names containing 'ssl'/'certificate' or git:// URLs never trigger GIT_SSL_NO_VERIFY=1."""
        from rootcoz.repository import _clone_with_ssl_retry

        target = tmp_path / "repo"
        target.mkdir()
        with patch("rootcoz.repository._git_clone") as mock_clone:
            mock_clone.side_effect = GitCommandError(
                "git clone",
                128,
                stderr="fatal: repository 'https://github.com/org/openssl-certificate.git' not found",
            )
            with pytest.raises(GitCommandError):
                _clone_with_ssl_retry(
                    "https://github.com/org/openssl-certificate.git", target, depth=1
                )
            assert mock_clone.call_count == 1

        with patch("rootcoz.repository._git_clone") as mock_clone:
            mock_clone.side_effect = GitCommandError(
                "git clone",
                128,
                stderr="fatal: SSL certificate problem",
            )
            with pytest.raises(GitCommandError):
                _clone_with_ssl_retry("git://example.com/org/repo.git", target, depth=1)
            assert mock_clone.call_count == 1

    def test_sha_fallback_checkout_promisor_failure_preserves_ssl_no_verify_on_retry(
        self, tmp_path: Path
    ) -> None:
        """When SHA-fallback checkout hits a promisor rejection, the unfiltered retry preserves ssl_no_verify."""
        target = tmp_path / "repo"
        target.mkdir()
        short_sha = "abcdef123456"  # pragma: allowlist secret
        with (
            patch(
                "rootcoz.repository._clone_with_ssl_retry",
                side_effect=[True, True],
            ) as mock_clone_retry,
            patch(
                "rootcoz.repository._checkout_ref",
                side_effect=[
                    GitCommandError(
                        "git checkout",
                        128,
                        stderr=(
                            "error: Server does not allow request for unadvertised object 1234\n"
                            "fatal: could not fetch 1234 from promisor remote"
                        ),
                    ),
                    None,
                ],
            ) as mock_checkout_ref,
        ):
            _clone_by_ref_type(
                "https://selfsigned.example.com/org/repo.git?token=SECRET_Q",
                target,
                branch=short_sha,
                depth=1,
            )

        assert mock_clone_retry.call_count == 2
        assert mock_clone_retry.call_args_list[0][1]["filter_spec"] == "blob:none"
        assert mock_clone_retry.call_args_list[0][1]["no_checkout"] is True
        assert mock_clone_retry.call_args_list[1][1].get("filter_spec", "") == ""
        assert mock_clone_retry.call_args_list[1][1]["no_checkout"] is True
        assert mock_clone_retry.call_args_list[1][1]["ssl_no_verify"] is True
        assert mock_checkout_ref.call_count == 2
        assert mock_checkout_ref.call_args_list[0][1]["ssl_no_verify"] is True
        assert mock_checkout_ref.call_args_list[1][1]["ssl_no_verify"] is True

    @pytest.mark.parametrize(
        "transport_stderr",
        [
            "error: RPC failed; curl 56 Recv failure: Connection reset by peer\nfatal: could not fetch abc from promisor remote",
            "fatal: early EOF\nfatal: could not fetch abc from promisor remote",
            "fatal: unable to access 'https://example.com/repo': Failed to connect to example.com port 443\nfatal: could not fetch abc from promisor remote",
            "error: The requested URL returned error: 503\nfatal: could not fetch abc from promisor remote",
        ],
    )
    def test_transient_network_error_during_promisor_fetch_fails_fast_without_full_reclone(
        self, tmp_path: Path, transport_stderr: str
    ) -> None:
        """Transient network blips during promisor checkout must NOT trigger an unfiltered full-history re-clone."""
        target = tmp_path / "repo"
        target.mkdir()
        short_sha = "abcdef123456"  # pragma: allowlist secret
        with (
            patch(
                "rootcoz.repository._clone_with_ssl_retry",
                return_value=False,
            ) as mock_clone_retry,
            patch(
                "rootcoz.repository._checkout_ref",
                side_effect=GitCommandError(
                    "git checkout", 128, stderr=transport_stderr
                ),
            ),
            pytest.raises(CloneRefUnavailableError),
        ):
            _clone_by_ref_type(
                "https://example.com/org/repo.git",
                target,
                branch=short_sha,
                depth=1,
            )

        assert mock_clone_retry.call_count == 1

    def test_git_checkout_runs_in_its_own_group_and_kills_grandchildren_on_timeout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_git_checkout isolates and kills grandchild transport helpers on timeout."""
        from rootcoz.repository import _git_checkout

        fifo_path = tmp_path / "checkout.fifo"
        os.mkfifo(fifo_path)
        pgid_file = tmp_path / "pgid"
        fake_git = tmp_path / "fake-git"
        fake_git.write_text(
            f"#!{sys.executable}\n"
            "import os, subprocess, sys, time\n"
            f"open({str(pgid_file)!r}, 'w').write(str(os.getpgid(0)))\n"
            "subprocess.Popen(\n"
            "    [\n"
            "        sys.executable,\n"
            "        '-c',\n"
            '        \'import sys, time; f = open(sys.argv[1], "wb", buffering=0); f.write(b"1"); time.sleep(60)\',\n'
            f"        {str(fifo_path)!r},\n"
            "    ],\n"
            "    stdin=subprocess.DEVNULL,\n"
            "    stdout=subprocess.DEVNULL,\n"
            "    stderr=subprocess.DEVNULL,\n"
            ")\n"
            "time.sleep(60)\n"
        )
        fake_git.chmod(0o755)
        monkeypatch.setattr(git.cmd.Git, "GIT_PYTHON_GIT_EXECUTABLE", str(fake_git))

        read_fd = os.open(fifo_path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            started = time.monotonic()
            with pytest.raises(GitCommandError) as excinfo:
                _git_checkout(tmp_path, "--detach", "FETCH_HEAD", kill_after_timeout=2)
            elapsed = time.monotonic() - started

            assert elapsed < 5.0
            assert clone_failure_reason(excinfo.value) == "Clone timed out"
            assert int(pgid_file.read_text().strip()) != os.getpgid(0)
            ready, _, _ = select.select([read_fd], [], [], 1.0)
            assert ready and os.read(read_fd, 1) == b"1"
            eof_ready, _, _ = select.select([read_fd], [], [], 1.0)
            assert eof_ready and os.read(read_fd, 16) == b""
        finally:
            os.close(read_fd)

    def test_partial_clone_scrubs_credentials_and_stays_usable_offline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A blobless partial clone scrubs all credentials and stays offline-readable."""
        from rootcoz import repository as repo_module

        _pin_protocol(monkeypatch, "2")
        fixture = self._make_distinct_blob_repo(tmp_path, count=10)
        short_sha = fixture["shas"][4][:12]
        cred_url = (
            "https://alice:DUMMY_PASS_PARTIAL@git.example.com/org/repo.git"  # pragma: allowlist secret
            "?token=QUERY_PARTIAL_702#frag"
        )

        def fake_git_clone(
            _url: str,
            clone_dir: Path,
            *,
            filter_spec: str = "",
            no_checkout: bool = False,
            **_kwargs,
        ) -> None:
            cmd = ["git", "clone", "-q"]
            if filter_spec:
                cmd.append(f"--filter={filter_spec}")
            if no_checkout:
                cmd.append("--no-checkout")
            cmd += [fixture["url"], str(clone_dir)]
            subprocess.run(cmd, check=True)

        target = tmp_path / "workspace" / "repo"
        target.parent.mkdir()
        real_scrub = repo_module._scrub_credentials

        def inject_then_scrub(path: Path, repo_url: str) -> None:
            if (path / ".git").is_dir():
                _run_git(path, "remote", "set-url", "origin", cred_url)
                (path / ".git" / "FETCH_HEAD").write_text(
                    f"{fixture['shas'][4]}\t\t'main' of {cred_url}\n"
                )
            real_scrub(path, repo_url)

        with (
            patch("rootcoz.repository._git_clone", side_effect=fake_git_clone),
            patch(
                "rootcoz.repository._scrub_credentials", side_effect=inject_then_scrub
            ),
        ):
            RepositoryManager().clone_into(
                cred_url,
                target,
                depth=1,
                branch=short_sha,
                token="tok-partial",  # pragma: allowlist secret
            )

        config_text = (target / ".git" / "config").read_text(encoding="utf-8")
        assert "https://git.example.com/org/repo.git" in config_text
        assert "DUMMY_PASS_PARTIAL" not in config_text
        assert "QUERY_PARTIAL_702" not in config_text
        assert "tok-partial" not in config_text
        assert not (target / ".git" / "FETCH_HEAD").exists()
        assert not (target / ".git" / "logs").exists()
        assert (target / "blob_4.txt").is_file()
        assert _run_git(target, "rev-parse", "HEAD") == fixture["shas"][4]
        assert _run_git(target, "status", "--porcelain") == ""

    def test_fetch_commit_by_id_explicit_filter_error_retries_without_filter(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """_fetch_commit_by_id resets target and retries without filter_spec on filter rejection."""
        from rootcoz.repository import _fetch_commit_by_id

        caplog.set_level("INFO", logger="rootcoz.repository")
        target = tmp_path / "repo"
        target.mkdir()
        sha = "a" * 40
        cred_url = (
            "https://alice:$$URLPASS_fetch702$$@git.example.com/org/repo.git"  # pragma: allowlist secret
            "?token=FETCH_QUERY_702#frag"
        )
        with (
            patch("rootcoz.repository.Repo") as mock_repo_cls,
            patch("rootcoz.repository._git_fetch") as mock_fetch,
            patch("rootcoz.repository._git_checkout") as mock_checkout,
        ):
            mock_repo_cls.init.side_effect = _init_creating_leaf(mock_repo_cls)
            mock_fetch.side_effect = [
                GitCommandError("git fetch", 128, stderr="fatal: invalid filter-spec"),
                None,
            ]
            ok = _fetch_commit_by_id(cred_url, target, sha, depth=None, deadline=None)

        assert ok is True
        assert mock_fetch.call_count == 2
        assert mock_fetch.call_args_list[0][1]["filter_spec"] == "blob:none"
        assert "filter_spec" not in mock_fetch.call_args_list[1][1]
        mock_checkout.assert_called_once()
        assert "FETCH_QUERY_702" not in caplog.text
        assert "$$URLPASS_fetch702$$" not in caplog.text

    def test_partial_clone_checkout_failure_scrubs_and_removes_staging(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """If checkout fails after a partial clone, staging is scrubbed and deleted."""
        from rootcoz import repository as repo_module

        _pin_protocol(monkeypatch, "2")
        fixture = self._make_distinct_blob_repo(tmp_path, count=5)
        cred_url = (
            "https://alice:DUMMY_PASS_ABORT@git.example.com/org/repo.git"  # pragma: allowlist secret
            "?token=QUERY_ABORT_702"
        )
        observed_before_delete: list[str] = []

        def fake_git_clone(
            url: str,
            clone_dir: Path,
            *,
            filter_spec: str = "",
            no_checkout: bool = False,
            **_kwargs,
        ) -> None:
            cmd = ["git", "clone", "-q"]
            if filter_spec:
                cmd.append(f"--filter={filter_spec}")
            if no_checkout:
                cmd.append("--no-checkout")
            cmd += [fixture["url"], str(clone_dir)]
            subprocess.run(cmd, check=True)
            _run_git(clone_dir, "remote", "set-url", "origin", url)

        real_delete_tree = repo_module.delete_tree

        def spy_delete_tree(path: Path):
            cfg = path / ".git" / "config"
            if cfg.is_file():
                observed_before_delete.append(cfg.read_text(encoding="utf-8"))
            return real_delete_tree(path)

        target = tmp_path / "workspace" / "repo"
        target.parent.mkdir()
        with (
            patch("rootcoz.repository._git_clone", side_effect=fake_git_clone),
            patch("rootcoz.repository.delete_tree", side_effect=spy_delete_tree),
            pytest.raises(CloneRefUnavailableError),
        ):
            RepositoryManager().clone_into(
                cred_url,
                target,
                depth=1,
                branch="deadbeef9999",
                token="tok-abort",  # pragma: allowlist secret
            )

        assert observed_before_delete
        assert "DUMMY_PASS_ABORT" not in observed_before_delete[0]
        assert "QUERY_ABORT_702" not in observed_before_delete[0]
        assert "tok-abort" not in observed_before_delete[0]
        assert "https://git.example.com/org/repo.git" in observed_before_delete[0]
        assert not target.exists()
        assert not staging_of(target).exists()
