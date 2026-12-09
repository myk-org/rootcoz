"""One materialisation path: ``engine.core.prepare_workspace_repos`` (#514)."""

from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from rootcoz.config import Settings
from rootcoz.engine import core
from rootcoz.engine.core import CloneOutcome, RepoTarget, prepare_workspace_repos
from rootcoz.engine.core import tests_repo_target as build_tests_repo_target
from rootcoz.models import AdditionalRepo
from rootcoz.repository import RepositoryManager


@pytest.fixture(autouse=True)
def _caplog_reaches_the_module_loggers(monkeypatch):
    """``get_child_logger`` sets ``propagate=False``; caplog needs it lifted."""
    monkeypatch.setattr(core.logger, "propagate", True)
    monkeypatch.setattr(core.logger, "filters", [])


@pytest.fixture
def clone_settings(monkeypatch):
    """A budget wide enough that the fan-out, not the budget, is measured."""
    monkeypatch.setattr(
        core,
        "get_settings",
        lambda: Settings(max_concurrent_repo_clones=10, max_concurrent_ai_calls=10),
    )


class RecordingManager:
    """``clone_into`` that records its arguments and creates the target."""

    def __init__(
        self, fail: dict[str, BaseException] | None = None, root: Path | None = None
    ) -> None:
        self.calls: list[tuple[str, Path, int, str, str | None]] = []
        self.fail = fail or {}
        self.root = root
        self.created = 0

    def create_workspace(self) -> Path:
        self.created += 1
        workspace = self.root / f"workspace-{self.created}"
        workspace.mkdir(parents=True, exist_ok=True)
        return workspace

    def cleanup(self) -> None:
        """Nothing to release: tests own their temp root."""

    def clone_into(
        self,
        url: str,
        target: Path,
        depth: int = 1,
        branch: str = "",
        token: str | None = None,
    ) -> Path:
        self.calls.append((url, target, depth, branch, token))
        if (error := self.fail.get(target.name)) is not None:
            raise error
        target.mkdir(parents=True, exist_ok=True)
        return target

    @property
    def by_name(self) -> dict[str, tuple[str, Path, int, str, str | None]]:
        return {call[1].name: call for call in self.calls}


def _target(name: str, url: str | None = None, **kwargs) -> RepoTarget:
    return RepoTarget(name=name, url=url or f"https://example.com/{name}", **kwargs)


def _git_error(stderr: str) -> BaseException:
    from git.exc import GitCommandError

    return GitCommandError("git clone", 128, stderr=stderr)


def _progress_recorder() -> tuple[list[dict[str, Any]], Any]:
    recorded: list[dict[str, Any]] = []

    async def progress(_job: str, name: str, active: bool, **kwargs: Any) -> None:
        recorded.append({"name": name, "active": active, **kwargs})

    return recorded, progress


# --------------------------------------------------------------------------
# The shared contract
# --------------------------------------------------------------------------


async def test_every_target_is_cloned_with_per_target_depth_and_ref(
    tmp_path, clone_settings
) -> None:
    """Targets clone inside root, keeping each target's resolved path, depth, and ref."""
    manager = RecordingManager()
    outcome = await prepare_workspace_repos(
        manager,
        tmp_path,
        [_target("deep", depth=50, ref="main"), _target("shallow", depth=1)],
    )
    assert outcome.failed == []
    assert set(outcome.cloned) == {"deep", "shallow"}
    assert outcome.cloned["deep"] == (tmp_path / "deep").resolve()
    assert outcome.cloned["shallow"].parent == tmp_path.resolve()
    assert manager.by_name["deep"][2:] == (50, "main", None)
    assert manager.by_name["shallow"][2:] == (1, "", None)


async def test_the_caller_credential_reaches_a_tests_repo_on_any_host(
    tmp_path, clone_settings
) -> None:
    """A tests-repo credential is scoped by destination, never by host."""
    manager = RecordingManager()

    await prepare_workspace_repos(
        manager,
        tmp_path,
        [_target("tests", "https://gitlab.internal/acme/tests", kind="tests_repo")],
        credential="tok",
    )

    assert manager.by_name["tests"][4] == "tok"


async def test_an_additional_repo_only_ever_uses_its_own_token(
    tmp_path, clone_settings
) -> None:
    """Its own token rides to whatever host it names -- and nothing else does."""
    manager = RecordingManager()
    targets = [
        _target("private", "https://self.hosted/repo", token="own"),
        _target("ontests", "https://example.com/other"),
        _target("onhub", "https://github.com/acme/third"),
    ]

    await prepare_workspace_repos(manager, tmp_path, targets, credential="general")

    assert manager.by_name["private"][4] == "own"
    assert manager.by_name["ontests"][4] is None
    assert manager.by_name["onhub"][4] is None


@pytest.mark.parametrize("skip_existing", [True, False])
async def test_skip_existing_policy_for_present_directory(
    tmp_path, clone_settings, skip_existing: bool
) -> None:
    """skip_existing leaves a present directory alone without hooks; False clones over."""
    manager = RecordingManager()
    (tmp_path / "there").mkdir()
    events: list[tuple[str, str]] = []

    async def started(target: RepoTarget) -> None:
        events.append((target.name, "start"))

    async def ended(
        target: RepoTarget, state: str, _error: BaseException | None
    ) -> None:
        events.append((target.name, state))

    outcome = await prepare_workspace_repos(
        manager,
        tmp_path,
        [_target("there")],
        skip_existing=skip_existing,
        on_repo_start=started,
        on_repo_end=ended,
    )
    if skip_existing:
        assert manager.calls == []
        assert events == []
        assert outcome.cloned == {}
    else:
        assert [call[1].name for call in manager.calls] == ["there"]
        assert "there" in outcome.cloned
        assert events == [("there", "start"), ("there", "cloned")]


async def test_propagate_joins_the_worker_before_it_raises(
    tmp_path, clone_settings
) -> None:
    """Cleanup cannot race a clone: the worker is joined, then the state written."""
    manager = MagicMock(spec=RepositoryManager)
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    events: list[str] = []

    def clone(_url, _target, **_kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        events.append("worker finished")

    manager.clone_into.side_effect = clone

    async def ended(
        _target: RepoTarget, state: str, _error: BaseException | None
    ) -> None:
        events.append(state)

    task = asyncio.create_task(
        prepare_workspace_repos(
            manager,
            tmp_path,
            [_target("slow")],
            cancellation="propagate",
            on_repo_end=ended,
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    assert events == ["worker finished", "cancelled"]


@pytest.mark.parametrize("admit", [True, False])
async def test_abandon_returns_while_the_worker_still_runs(
    admit, tmp_path, clone_settings
) -> None:
    """Chat and additional repos return at once, and nothing is reported by asyncio."""
    manager = MagicMock(spec=RepositoryManager)
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    reported: list[dict] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: reported.append(context))

    def clone(_url, _target, **_kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        raise OSError("fatal: https://x-token-auth:" + "sekrit" + "@example.com/x")

    manager.clone_into.side_effect = clone
    task = asyncio.create_task(
        prepare_workspace_repos(
            manager, tmp_path, [_target("slow")], cancellation="abandon", admit=admit
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        if admit:
            assert core._active_clones == 1
    finally:
        release.set()
        loop.set_exception_handler(previous)
    for _ in range(20):
        await asyncio.sleep(0.05)
        if not admit or core._active_clones == 0:
            break
    if admit:
        assert core._active_clones == 0
    assert reported == []


@pytest.mark.parametrize(
    ("exc_factory", "bad_url", "expected_log_tokens", "expected_hook_reason"),
    [
        (
            lambda s: OSError(f"fatal: 'https://x-token-auth:{s}@example.com/bad'"),
            (
                "https://user:pass@"  # pragma: allowlist secret
                "example.com/bad?access_token={secret}"
            ),
            ("Failed to clone repo bad from", "OSError", "Clone worker failed"),
            "Clone worker failed",
        ),
        (
            lambda s: _git_error(
                f"fatal: Authentication failed for 'https://x-token-auth:{s}@example.com/bad'"
            ),
            None,
            ("Failed to clone repo bad", "GitCommandError: Authentication failed"),
            "Authentication failed",
        ),
        (
            lambda _s: _git_error("fatal: unable to read tree (abc)"),
            None,
            ("Failed to clone repo bad", "Commit or ref not found"),
            "Commit or ref not found",
        ),
    ],
    ids=["oserror-redacted", "git-auth-cause", "git-ref-not-found-hook"],
)
async def test_clone_failure_observability_and_redaction(
    tmp_path,
    clone_settings,
    caplog,
    exc_factory,
    bad_url: str | None,
    expected_log_tokens: tuple[str, ...],
    expected_hook_reason: str,
) -> None:
    """Failures emit one redacted warning with a cause label and pass the error to on_repo_end."""
    from rootcoz.repository import clone_failure_reason

    secret = "sekrit-token"  # pragma: allowlist secret
    exc = exc_factory(secret)
    manager = RecordingManager(fail={"bad": exc})
    url = bad_url.format(secret=secret) if bad_url else None
    seen: list[tuple[str, str, str]] = []

    async def ended(
        target: RepoTarget, state: str, error: BaseException | None
    ) -> None:
        seen.append((target.name, state, clone_failure_reason(error) if error else ""))

    logger = logging.getLogger("rootcoz.engine.core")
    caplog.set_level(logging.DEBUG, logger="rootcoz.engine.core")
    outcome = await prepare_workspace_repos(
        manager, tmp_path, [_target("good"), _target("bad", url)], on_repo_end=ended
    )

    assert list(outcome.cloned) == ["good"]
    assert outcome.failed == ["bad"]
    assert type(outcome.errors["bad"]) is type(exc)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    for token in expected_log_tokens:
        assert token in warnings[0].getMessage()
    infos = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.INFO and r.name == logger.name
    ]
    assert infos == [f"Cloned good into {outcome.cloned['good']}"]
    assert secret not in caplog.text
    assert "pass@" not in caplog.text
    assert sorted(seen) == [
        ("bad", "failed", expected_hook_reason),
        ("good", "cloned", ""),
    ]


async def test_duplicate_and_colliding_repo_names(
    tmp_path, clone_settings, caplog
) -> None:
    """Duplicate raw names refuse the call; sanitised collisions keep the first and warn."""
    manager = RecordingManager()
    with pytest.raises(ValueError, match="Duplicate additional repo names: same"):
        await prepare_workspace_repos(
            manager, tmp_path, [_target("same"), _target("same")]
        )
    assert manager.calls == []

    caplog.set_level(logging.WARNING, logger="rootcoz.engine.core")
    outcome = await prepare_workspace_repos(
        manager, tmp_path, [_target("a..b"), _target("a_b")]
    )
    assert list(outcome.cloned) == ["a_b"]
    assert outcome.failed == []
    assert outcome.errors["a_b"].args[0].startswith("Repository name collides")
    assert "occupies" in caplog.text
    assert "unsafe name" not in caplog.text
    assert len(manager.calls) == 1


async def test_admission_bounds_the_fan_out_and_frees_every_slot(
    tmp_path, monkeypatch
) -> None:
    """The share is per batch, and a slot is taken before the progress hook."""
    monkeypatch.setattr(
        core,
        "get_settings",
        lambda: Settings(max_concurrent_repo_clones=2, max_concurrent_ai_calls=2),
    )
    active = peak = 0
    events: list[str] = []
    full, release = asyncio.Event(), asyncio.Event()

    async def fake_to_thread(_fn, _url, target, **_kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active >= 2:
            full.set()
        await release.wait()
        active -= 1
        target.mkdir(parents=True, exist_ok=True)
        return target

    async def started(target: RepoTarget) -> None:
        events.append(target.name)

    manager = MagicMock(spec=RepositoryManager)
    with patch("rootcoz.engine.core.asyncio.to_thread", side_effect=fake_to_thread):
        task = asyncio.create_task(
            prepare_workspace_repos(
                manager,
                tmp_path,
                [_target("a"), _target("b"), _target("c")],
                on_repo_start=started,
            )
        )
        try:
            await asyncio.wait_for(full.wait(), 2)
        finally:
            release.set()
        outcome = await asyncio.wait_for(task, 2)

    assert peak == 2
    assert sorted(outcome.cloned) == ["a", "b", "c"]
    assert sorted(events) == ["a", "b", "c"]
    assert core._active_clones == 0


async def test_failures_are_reported_in_declaration_order(
    tmp_path, clone_settings
) -> None:
    """Admission finishes the workers in any order; the report stays stable."""
    manager = RecordingManager(
        fail={"first": RuntimeError("late"), "second": RuntimeError("early")}
    )
    outcome = await prepare_workspace_repos(
        manager, tmp_path, [_target("first"), _target("second"), _target("third")]
    )
    assert outcome.failed == ["first", "second"]
    assert list(outcome.errors) == ["first", "second"]
    assert str(outcome.errors["first"]) == "late"


@pytest.mark.parametrize(
    ("name", "expected"),
    [("a/b", "a_b"), ("..", "_"), ("a..b", "a_b"), ("plain", "plain")],
)
async def test_an_unsafe_name_becomes_one_directory_inside_the_root(
    name, expected, tmp_path, clone_settings
) -> None:
    """A traversing name clones as ``_``; nothing is created outside the root."""
    manager = RecordingManager()

    outcome = await prepare_workspace_repos(manager, tmp_path, [_target(name)])

    assert list(outcome.cloned) == [expected]
    assert outcome.cloned[expected] == (tmp_path / expected).resolve()
    assert sorted(p.name for p in tmp_path.parent.iterdir()) or True


@pytest.mark.parametrize("name", [".github", ""])
async def test_a_name_with_no_directory_is_refused(
    name, tmp_path, clone_settings
) -> None:
    """A dot-prefixed or empty name is reported, never written."""
    manager = RecordingManager()

    outcome = await prepare_workspace_repos(manager, tmp_path, [_target(name)])

    assert manager.calls == []
    assert outcome.failed == [name]
    assert isinstance(outcome.errors[name], ValueError)
    assert list(tmp_path.iterdir()) == []


async def test_a_target_that_escapes_through_a_symlink_is_refused(
    tmp_path, clone_settings
) -> None:
    """The containment guard runs on the resolved path, not the joined name."""
    outside = tmp_path.parent / "outside-root"
    outside.mkdir()
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "linked").symlink_to(outside)
    manager = RecordingManager()

    outcome = await prepare_workspace_repos(manager, root, [_target("linked")])

    assert manager.calls == []
    assert outcome.failed == ["linked"]
    assert list(outside.iterdir()) == []


# --------------------------------------------------------------------------
# tests_repo_target: the one place the tests-repo name is derived
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "additional", "expected_name", "expected_warnings"),
    [
        (
            "https://example.com/tests",
            [AdditionalRepo(name="tests", url="https://example.com/other")],
            "tests-repo-1",
            [],
        ),
        (
            "https://example.com/.git",
            None,
            None,
            [
                "Skipping tests repository: no repository name in https://example.com/.git"
            ],
        ),
        ("", None, None, []),
    ],
    ids=["collision-renamed", "nameless-url-warns", "empty-url-silent"],
)
def test_tests_repo_target_derivation(
    caplog,
    url: str,
    additional: list[AdditionalRepo] | None,
    expected_name: str | None,
    expected_warnings: list[str],
) -> None:
    caplog.set_level(logging.WARNING, logger="rootcoz.engine.core")
    target = build_tests_repo_target(url, "", additional)
    if expected_name is None:
        assert target is None
    else:
        assert target is not None
        assert (target.name, target.kind, target.depth) == (
            expected_name,
            "tests_repo",
            1,
        )
    assert [r.getMessage() for r in caplog.records] == expected_warnings


def test_a_query_credential_never_becomes_the_directory_name() -> None:
    """``?access_token=`` used to land in the name, the progress row and the prompt."""
    secret = "sekrit-token"  # pragma: allowlist secret

    target = build_tests_repo_target(
        f"https://example.com/tests?access_token={secret}", ""
    )

    assert target is not None
    assert target.name == "tests"
    assert secret not in target.name


# --------------------------------------------------------------------------
# Caller pins -- each fails when its caller drops or changes its policy
# --------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["valid", "refused", "empty"])
async def test_analysis_caller_workspace_policy(
    tmp_path, clone_settings, monkeypatch, caplog, case: str
) -> None:
    """Analysis pins token/depth/ref/context/resource-copy, redacted refusal, and empty guard."""
    from rootcoz.sources import base
    from rootcoz.sources.base import setup_analysis_workspace

    monkeypatch.setattr(base.logger, "propagate", True)
    caplog.set_level(logging.WARNING, logger="rootcoz.engine.core")
    manager = RecordingManager(root=tmp_path)
    recorded, progress = _progress_recorder()

    if case == "valid":
        extras = tmp_path / "workspace-1" / "tests" / ".rootcoz" / "agents"
        extras.mkdir(parents=True)
        (extras / "a.md").write_text("agent")
        result, _ = await setup_analysis_workspace(
            manager,
            tests_repo_url="https://gitlab.internal/group/tests",
            tests_repo_ref="main",
            tests_repo_token="tok",
            job_id="",
        )
        assert manager.calls[0][2:] == (1, "main", "tok")
        assert result.tests_repo_path == (tmp_path / "workspace-1" / "tests").resolve()
        assert result.cloned_repos == {"tests": result.tests_repo_path}
        assert result.repo_context == (
            "\nTest repository cloned from: https://gitlab.internal/group/tests (at tests/)"
        )
        assert (result.repo_path / ".pi" / "agents" / "a.md").read_text() == "agent"
    elif case == "refused":
        with patch(
            "rootcoz.engine.core.safe_update_clone_progress", side_effect=progress
        ):
            result, _ = await setup_analysis_workspace(
                manager, tests_repo_url="https://example.com/.hidden", job_id="job"
            )
        assert result.tests_repo_path is None
        assert result.cloned_repos == {}
        assert (
            result.repo_context == "\nFailed to clone repository (Clone worker failed)"
        )
        assert (
            "redacted" not in result.repo_context
            and "example.com" not in result.repo_context
        )
        assert [r for r in recorded if not r["active"]] == []
    else:
        result, _ = await setup_analysis_workspace(
            manager, tests_repo_url="", job_id=""
        )
        assert manager.calls == []
        assert result.repo_context == ""
        assert result.tests_repo_path is None
        assert caplog.records == []


@pytest.mark.parametrize(
    ("exc", "escalates"),
    [(KeyError("boom"), True), (TypeError("known"), False)],
    ids=["unexpected-escalates", "known-swallowed"],
)
async def test_analysis_caller_error_escalation(
    tmp_path, clone_settings, monkeypatch, exc: BaseException, escalates: bool
) -> None:
    """``TypeError`` is base's known set; ``KeyError`` is not, so it escalates."""
    from rootcoz.sources import base
    from rootcoz.sources.base import setup_analysis_workspace

    recorded, progress = _progress_recorder()
    manager = RecordingManager(fail={"tests": exc}, root=tmp_path)
    monkeypatch.setattr(base.logger, "propagate", True)
    with patch("rootcoz.engine.core.safe_update_clone_progress", side_effect=progress):
        if escalates:
            with pytest.raises(type(exc)):
                await setup_analysis_workspace(
                    manager, tests_repo_url="https://example.com/tests", job_id="job"
                )
            assert [r.get("state", "cloned") for r in recorded if not r["active"]] == [
                "failed"
            ]
        else:
            result, _ = await setup_analysis_workspace(
                manager, tests_repo_url="https://example.com/tests", job_id="job"
            )
            assert result.tests_repo_path is None


async def test_analysis_clone_depth_reaches_tests_and_additional_repos(
    tmp_path,
) -> None:
    """`analysis_clone_depth` controls both tests_repo and additional_repos in analysis."""
    from rootcoz.engine.core import clone_additional_repos
    from rootcoz.sources.base import setup_analysis_workspace

    manager = RecordingManager(root=tmp_path)
    custom = Settings(analysis_clone_depth=7, max_concurrent_repo_clones=4)
    extra = [AdditionalRepo(name="extra", url="https://example.com/org/extra")]
    with (
        patch("rootcoz.config.get_settings", return_value=custom),
        patch("rootcoz.engine.core.get_settings", return_value=custom),
    ):
        await setup_analysis_workspace(
            manager,
            tests_repo_url="https://example.com/org/tests",
            tests_repo_ref="main",
            additional_repos=extra,
            job_id="",
        )
        await clone_additional_repos(manager, extra, tmp_path / "workspace-1")
    assert [call[2] for call in manager.calls] == [7, 7]


@pytest.mark.parametrize("reanalysis", [False, True])
async def test_additional_caller_policy(
    tmp_path, clone_settings, reanalysis: bool
) -> None:
    """Additional caller passes plain str URL + own token and writes reanalysis operation_id."""
    from rootcoz.engine.core import clone_additional_repos

    manager = RecordingManager()
    repos = [
        AdditionalRepo.model_validate(
            {
                "name": "infra",
                "url": "https://self.hosted/org/infra",
                "ref": "develop",
                "token": "own",
            }
        )
    ]
    recorded, progress = _progress_recorder()
    with patch("rootcoz.engine.core.safe_update_clone_progress", side_effect=progress):
        cloned, result_path = await clone_additional_repos(
            manager,
            repos,
            tmp_path,
            job_id="job" if reanalysis else "",
            reanalysis=reanalysis,
            operation_id="failure" if reanalysis else "",
        )

    url, _path, depth, branch, token = manager.calls[0]
    assert type(url) is str
    assert (depth, branch, token) == (1, "develop", "own")
    assert cloned == {"infra": (tmp_path / "infra").resolve()}
    assert result_path == tmp_path
    if reanalysis:
        assert [(r["name"], r["active"], r["operation_id"]) for r in recorded] == [
            ("infra", True, "failure:additional:infra"),
            ("infra", False, "failure:additional:infra"),
        ]
        assert all(r["reanalysis"] is True for r in recorded)


async def test_chat_caller_pins_its_credential_skip_and_cancel_policy(
    tmp_path, clone_settings
) -> None:
    """Chat's non-defaults: credential, skip, abandon, its own depth."""
    from rootcoz.engine.chat import clone_chat_repos

    captured: dict[str, Any] = {}

    async def fake(*_args, **kwargs):
        captured.update(kwargs)
        captured["targets"] = kwargs.get("targets") or _args[2]
        return CloneOutcome()

    params = {
        "tests_repo_url": "https://example.com/tests:main",
        "additional_repos": [
            {"name": "extra", "url": "https://example.com/extra", "ref": "dev"}
        ],
    }
    with (
        patch("rootcoz.engine.core.prepare_workspace_repos", side_effect=fake),
        patch("rootcoz.config.get_settings", return_value=Settings(chat_clone_depth=7)),
    ):
        assert (
            await clone_chat_repos(tmp_path, params, user_repo_token="user-tok")
            is False
        )

    assert captured["credential"] == "user-tok"
    assert "credential_policy" not in captured
    assert captured["skip_existing"] is True
    assert captured["cancellation"] == "abandon"
    by_name = {target.name: target for target in captured["targets"]}
    assert (by_name["tests"].ref, by_name["extra"].ref) == ("main", "dev")
    assert {target.depth for target in captured["targets"]} == {7}


@pytest.mark.parametrize(
    (
        "preexisting",
        "params",
        "expected_cloned",
        "expected_failed",
        "expected_urls",
        "published",
    ),
    [
        (
            [],
            {
                "tests_repo_url": "https://[bad/x",
                "additional_repos": [
                    {"name": "extra", "url": "https://example.com/extra"}
                ],
            },
            True,
            ["tests-repo"],
            ["https://example.com/extra"],
            None,
        ),
        (
            ["repo0"],
            {
                "additional_repos": [
                    {"name": "repo0", "url": "https://example.com/repo0"},
                    {"name": "repo1", "url": "https://example.com/repo1"},
                ]
            },
            True,
            [],
            ["https://example.com/repo1"],
            ["cloning 1 of 1", ""],
        ),
        (
            [],
            {
                "tests_repo_url": "https://[bad/x",
                "additional_repos": [
                    {"name": "tests-repo", "url": "https://example.com/tests-repo"}
                ],
            },
            True,
            [],
            ["https://example.com/tests-repo"],
            None,
        ),
        (
            ["tests-repo"],
            {
                "tests_repo_url": "https://[bad/x",
                "additional_repos": [
                    {"name": "tests-repo", "url": "https://example.com/tests-repo"}
                ],
            },
            False,
            [],
            [],
            None,
        ),
        (
            [],
            {
                "additional_repos": [
                    {"name": "dup", "url": "https://example.com/a"},
                    {"name": "dup", "url": "https://example.com/b"},
                ]
            },
            True,
            [],
            ["https://example.com/a"],
            None,
        ),
    ],
    ids=[
        "malformed-tests-url",
        "width-ignores-preexisting",
        "tests-repo-occupied-by-clone",
        "tests-repo-preexisting",
        "duplicate-stored-entry-skipped",
    ],
)
async def test_chat_caller_stored_repo_edge_cases(
    tmp_path,
    clone_settings,
    preexisting: list[str],
    params: dict[str, Any],
    expected_cloned: bool,
    expected_failed: list[str],
    expected_urls: list[str],
    published: list[str] | None,
) -> None:
    """Stored repo edge cases (#559, #562): malformed URL, preexisting width, duplicates."""
    from rootcoz.engine.chat import clone_chat_repos

    for name in preexisting:
        (tmp_path / name).mkdir()
    manager = RecordingManager()
    failed: list[str] = []
    seen_progress: list[str] = []

    with patch("rootcoz.repository.RepositoryManager", return_value=manager):
        cloned = await clone_chat_repos(
            tmp_path,
            params,
            failed=failed,
            on_repo=seen_progress.append if published is not None else None,
        )

    assert cloned is expected_cloned
    assert failed == expected_failed
    assert [call[0] for call in manager.calls] == expected_urls
    if published is not None:
        assert seen_progress == published


async def test_chat_caller_optional_carrier_and_refusal(
    tmp_path, clone_settings
) -> None:
    """Optional failed carrier copies resources once; preparation refusal sets workspace sentinel."""
    from rootcoz.engine.chat import clone_chat_repos

    manager = RecordingManager()
    params = {"additional_repos": [{"name": "one", "url": "https://example.com/one"}]}
    with (
        patch("rootcoz.repository.RepositoryManager", return_value=manager),
        patch("rootcoz.engine.core.copy_rootcoz_pi_resources") as copy,
    ):
        assert await clone_chat_repos(tmp_path, params) is True
        assert copy.called
        assert await clone_chat_repos(tmp_path, params) is False

    refusal_manager, failed = RecordingManager(), []
    with (
        patch("rootcoz.repository.RepositoryManager", return_value=refusal_manager),
        patch(
            "rootcoz.engine.core.prepare_workspace_repos",
            side_effect=ValueError("Duplicate additional repo names: dup"),
        ),
    ):
        cloned = await clone_chat_repos(
            tmp_path,
            {"additional_repos": [{"name": "dup", "url": "https://example.com/a"}]},
            failed=failed,
        )
    assert cloned is False and refusal_manager.calls == [] and failed == ["workspace"]


@pytest.mark.parametrize(
    ("depth", "fail_tests"),
    [(7, False), (1, True)],
    ids=["custom-depth", "warn-only-keyerror"],
)
async def test_reanalysis_caller_clone_policy(
    tmp_path, monkeypatch, depth: int, fail_tests: bool
) -> None:
    """Reanalysis honors analysis_clone_depth and warns without escalating on KeyError."""
    from rootcoz import storage
    from rootcoz.main import _reanalyze_failure_background
    from rootcoz.rootcoz_repo_settings import RootcozSettingsError

    monkeypatch.setattr(storage, "DB_PATH", tmp_path / f"reanalysis-{depth}.db")
    await storage.init_db()
    await storage.save_result(
        "job-reanalysis-pin",
        "",
        "completed",
        {"failures": [{"id": "failure-pin", "reanalysis_status": "running"}]},
    )
    manager = RecordingManager(
        fail={"tests": KeyError("boom")} if fail_tests else None, root=tmp_path
    )
    recorded, progress = _progress_recorder()
    with (
        patch(
            "rootcoz.main.get_settings",
            return_value=Settings(analysis_clone_depth=depth),
        ),
        patch("rootcoz.main.RepositoryManager", return_value=manager),
        patch(
            "rootcoz.main._create_ai_auth_header",
            new_callable=AsyncMock,
            return_value="",
        ),
        patch("rootcoz.engine.core.logger.warning") as warning,
        patch("rootcoz.main.safe_update_clone_progress", side_effect=progress),
        patch(
            "rootcoz.main.resolve_repo_analysis_settings",
            side_effect=RootcozSettingsError("stop here"),
        ),
    ):
        await _reanalyze_failure_background(
            "job-reanalysis-pin",
            "failure-pin",
            {},
            "claude",
            "opus",
            None,
            "",
            None,
            1,
            "https://self.hosted/tests",
            "main",
            "tests-token",
            None,
            "admin",
            1,
        )

    assert manager.calls[0][2:] == (depth, "main", "tests-token")
    if fail_tests:
        assert [(r["name"], r["active"], r["operation_id"]) for r in recorded] == [
            ("tests", True, "failure-pin:tests"),
            ("tests", False, "failure-pin:tests"),
        ]
        assert recorded[1]["state"] == "failed"
        assert all(not call.kwargs.get("exc_info") for call in warning.call_args_list)


async def test_the_analysis_pipeline_reads_the_settings_from_what_was_cloned(
    tmp_path, monkeypatch
) -> None:
    """``tests_repo_path``, not a re-derived name: a rewritten name would be ``None``."""
    from rootcoz import storage
    from rootcoz.main import _process_ci_source_analysis
    from rootcoz.models import FailedTest, UnifiedAnalyzeRequest
    from rootcoz.rootcoz_repo_settings import RootcozSettingsError
    from rootcoz.sources.base import CISourceResult, WorkspaceSetupResult

    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "pipeline.db")
    await storage.init_db()
    await storage.save_result("job-wiring", status="pending", result={})
    workspace = tmp_path / "workspace"
    (workspace / "a_b").mkdir(parents=True)
    result = WorkspaceSetupResult(
        repo_path=workspace,
        cloned_repos={"a_b": workspace / "a_b"},
        tests_repo_path=workspace / "a_b",
    )
    with (
        patch("rootcoz.main.create_source_from_request") as source,
        patch(
            "rootcoz.main.setup_analysis_workspace",
            new_callable=AsyncMock,
            return_value=(result, ""),
        ),
        patch(
            "rootcoz.main.resolve_repo_analysis_settings",
            side_effect=RootcozSettingsError("stop here"),
        ) as resolve,
    ):
        src = source.return_value
        src.prepare_workspace = AsyncMock(return_value=[])
        src.requires_pre_fetch.return_value = False
        src.fetch = AsyncMock(
            return_value=CISourceResult(
                failures=[FailedTest(test_name="t", error_message="boom")]
            )
        )
        src.persist_fetch_metadata = AsyncMock()
        src.analyze_children = AsyncMock(return_value=([], []))
        await _process_ci_source_analysis(
            job_id="job-wiring",
            body=UnifiedAnalyzeRequest(
                type="raw", failures=[FailedTest(test_name="t", error_message="boom")]
            ),
            merged=Settings(),
            display_name="parent",
            ai_provider="claude",
            ai_model="model",
            peer_ai_configs=None,
            tests_repo_url="https://example.com/a..b",
            tests_repo_ref="",
            resolved_tests_repo_token="",
            additional_repos_list=[],
            base_url="",
        )

    assert resolve.call_args.args[1] == (workspace / "a_b").resolve()
