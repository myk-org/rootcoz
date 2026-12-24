"""Shared GitHub Pull Request and GitLab Merge Request engine.

Two-phase workflow:
1. ``prepare_github_pr`` / ``prepare_gitlab_mr`` — strictly READ-ONLY. Resolves
   the target and head (direct vs fork) repositories, reads base files, applies
   exact-match hunks in memory, computes a unified diff, and checks for open
   PRs/MRs. Never forks, pushes branches, or creates commits.
2. ``create_github_pr`` / ``create_gitlab_mr`` — WRITE. Enforces caller-only
   credentials (never the deployment's own token), applies AI attribution,
   creates a fork if needed, commits changes atomically on a new branch
   (without force-pushing), and opens the PR/MR.
"""

from __future__ import annotations

import asyncio
import base64
import difflib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import quote

import httpx

from rootcoz import get_child_logger
from rootcoz.attribution import AiProvenance, apply_ai_attribution
from rootcoz.bug_creation import parse_github_repo_url
from rootcoz.config import is_sendable_bearer_value, require_caller_forge_token
from rootcoz.feedback import scrub_sensitive_data
from rootcoz.gitlab import (
    is_ssl_error,
    parse_gitlab_repo_url,
    require_caller_gitlab_token,
)
from rootcoz.models import MAX_PR_EDITS_PER_FILE, MAX_PR_FILE_BYTES, MAX_PR_FILES
from rootcoz.url_utils import mask_stored_url

logger = get_child_logger(__name__)

_GITHUB_API_BASE = "https://api.github.com"
_BRANCH_NAME_RE = re.compile(r"\A[A-Za-z0-9._/-]{1,128}\Z")
_FORK_POLL_ATTEMPTS = 15
_FORK_POLL_DELAY_SECONDS = 1.0
SIMILAR_PRS_LIMIT = 10
_REGULAR_FILE_MODES = frozenset({"100644", "100755"})


class GitHubDeploymentCredentialRefused(ValueError):
    """A GitHub WRITE presented the deployment's own ``GITHUB_TOKEN``.

    Subclasses ``ValueError`` so refusal mapping answers 400 with ``str(exc)``
    and ``_create_may_have_filed`` classifies it as provably not filed, while
    allowing audit handlers to record ``outcome="denied"``.
    """


def require_caller_github_token(github_token: str) -> None:
    """Refuse a GitHub write whose token equals the deployment's own GitHub token.

    Resolves :func:`rootcoz.config.get_settings` inside the guard so callers
    cannot weaken the check by passing a stripped ``Settings`` object. Never
    echoes the token value.
    """
    require_caller_forge_token(
        github_token,
        settings_attr="github_token",
        forge_label="GitHub",
        resource_noun="pull request",
        exc_cls=GitHubDeploymentCredentialRefused,
        guidance="Supply a personal GitHub token and try again.",
    )


def validate_repo_relative_path(path: str) -> str:
    """Validate a safe repository-relative POSIX file path.

    Rejects blank paths, leading/trailing slashes, backslashes, ``..``/``.``/
    ``.git`` path components, duplicate slashes, and control/NUL characters.
    """
    if not isinstance(path, str):
        raise TypeError("File path must be a string")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or not ch.isprintable() for ch in path):
        raise ValueError("File path contains invalid control characters")
    if not path or not path.strip():
        raise ValueError("File path must not be blank")
    if path.startswith("/") or path.endswith("/") or "\\" in path or "//" in path:
        raise ValueError(f"Invalid repository-relative file path: {path!r}")
    parts = path.split("/")
    for part in parts:
        if not part or part in (".", "..") or part.lower() == ".git":
            raise ValueError(
                f"Invalid path component in repository file path: {path!r}"
            )
    return path


def validate_branch_name(branch: str) -> str:
    """Validate a safe git branch name (1-128 chars, restricted alphabet)."""
    if not isinstance(branch, str):
        raise TypeError("Branch name must be a string")
    raw = branch.strip()
    if not _BRANCH_NAME_RE.fullmatch(raw):
        raise ValueError(
            "Branch name must be 1-128 characters using only letters, digits, '.', '_', '/', or '-'"
        )
    if ".." in raw or "//" in raw or "@{" in raw:
        raise ValueError(f"Invalid git branch name: {raw!r}")
    if raw[0] in ("-", ".", "/") or raw.endswith(("/", ".")):
        raise ValueError(f"Invalid git branch name: {raw!r}")
    if raw.endswith(".lock"):
        raise ValueError(f"Branch name must not end with '.lock': {raw!r}")
    for segment in raw.split("/"):
        if not segment or segment.startswith(".") or segment.endswith(".lock"):
            raise ValueError(f"Invalid git branch name segment: {raw!r}")
    return raw


def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    """Read *name* from either a mapping or a Pydantic/dataclass object."""
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _normalize_changes(
    changes: Sequence[Any],
) -> list[
    tuple[str, Literal["modify", "create", "delete"], list[tuple[str, str]], str | None]
]:
    """Validate change list bounds, unique paths, and per-action shapes."""
    if not changes:
        raise ValueError("At least one file change is required")
    if len(changes) > MAX_PR_FILES:
        raise ValueError(f"Too many files in PR (maximum {MAX_PR_FILES})")

    normalized: list[
        tuple[
            str,
            Literal["modify", "create", "delete"],
            list[tuple[str, str]],
            str | None,
        ]
    ] = []
    seen_paths: set[str] = set()
    for change in changes:
        path = validate_repo_relative_path(_get_field(change, "path", ""))
        if path in seen_paths:
            raise ValueError(f"Duplicate file path in changes: {path}")
        seen_paths.add(path)

        action = _get_field(change, "action", "")
        if action not in ("modify", "create", "delete"):
            raise ValueError(f"Unsupported change action for '{path}': {action!r}")

        raw_hunks = _get_field(change, "hunks", None) or []
        content = _get_field(change, "content", None)

        if action == "modify":
            if not raw_hunks:
                raise ValueError(
                    f"Action 'modify' for '{path}' requires at least one hunk"
                )
            if len(raw_hunks) > MAX_PR_EDITS_PER_FILE:
                raise ValueError(
                    f"Too many edits for '{path}' (maximum {MAX_PR_EDITS_PER_FILE})"
                )
            hunks: list[tuple[str, str]] = []
            for hunk in raw_hunks:
                old_text = _get_field(hunk, "old_text", None)
                new_text = _get_field(hunk, "new_text", None)
                if not isinstance(old_text, str) or not old_text:
                    raise ValueError(
                        f"Each hunk for '{path}' requires non-empty old_text"
                    )
                if not isinstance(new_text, str):
                    raise TypeError(f"Each hunk for '{path}' requires string new_text")
                hunks.append((old_text, new_text))
            normalized.append((path, "modify", hunks, None))
        elif action == "create":
            if not isinstance(content, str):
                raise ValueError(
                    f"Action 'create' for '{path}' requires string content"
                )
            if len(content.encode("utf-8")) > MAX_PR_FILE_BYTES:
                raise ValueError(
                    f"File '{path}' exceeds maximum size of {MAX_PR_FILE_BYTES} bytes"
                )
            normalized.append((path, "create", [], content))
        else:
            normalized.append((path, "delete", [], None))
    return normalized


def apply_pr_changes(
    changes: Sequence[Any],
    base_contents: Mapping[str, str | None],
) -> tuple[dict[str, str | None], str]:
    """Apply exact-match file changes against *base_contents* and compute a unified diff.

    Returns:
        ``(resolved_files, unified_diff)`` where ``resolved_files[path]`` is the
        new file content or ``None`` for a deletion.
    """
    normalized = _normalize_changes(changes)
    resolved_files: dict[str, str | None] = {}
    diff_chunks: list[str] = []

    for path, action, hunks, content in normalized:
        existing = base_contents.get(path)
        if action == "modify":
            if existing is None:
                raise ValueError(
                    f"Cannot modify '{path}': file does not exist on base branch"
                )
            if len(existing.encode("utf-8")) > MAX_PR_FILE_BYTES:
                raise ValueError(
                    f"File '{path}' exceeds maximum size of {MAX_PR_FILE_BYTES} bytes"
                )
            current = existing
            for idx, (old_text, new_text) in enumerate(hunks, start=1):
                count = current.count(old_text)
                if count == 0:
                    raise ValueError(
                        f"Cannot modify '{path}' (hunk {idx}): old_text not found"
                    )
                if count > 1:
                    raise ValueError(
                        f"Cannot modify '{path}' (hunk {idx}): old_text matched "
                        f"{count} times (must match uniquely)"
                    )
                current = current.replace(old_text, new_text, 1)
            if len(current.encode("utf-8")) > MAX_PR_FILE_BYTES:
                raise ValueError(
                    f"Modified file '{path}' exceeds maximum size of {MAX_PR_FILE_BYTES} bytes"
                )
            if current == existing:
                raise ValueError(f"Changes to '{path}' produced no diff")
            new_content: str | None = current
        elif action == "create":
            if existing is not None:
                raise ValueError(
                    f"Cannot create '{path}': file already exists on base branch"
                )
            assert content is not None
            new_content = content
        else:
            if existing is None:
                raise ValueError(
                    f"Cannot delete '{path}': file does not exist on base branch"
                )
            new_content = None

        resolved_files[path] = new_content

        old_lines = [] if existing is None else existing.splitlines(keepends=True)
        new_lines = [] if new_content is None else new_content.splitlines(keepends=True)
        diff_lines = list(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
            )
        )
        if diff_lines:
            chunk = "".join(diff_lines)
            if not chunk.endswith("\n"):
                chunk += "\n"
            diff_chunks.append(chunk)

    return resolved_files, "".join(diff_chunks)


@dataclass
class PreparedPrPlan:
    """Read-only prepared plan for creating a GitHub PR or GitLab MR."""

    target: Literal["github", "gitlab"]
    target_repo: str
    target_repo_url: str
    head_repo: str
    head_repo_url: str
    base_branch: str
    base_sha: str
    head_branch: str
    using_fork: bool
    fork_exists: bool
    target_project_id: int | None
    fork_project_id: int | None
    unified_diff: str
    resolved_files: dict[str, str | None]
    similar_prs: list[dict[str, Any]] = field(default_factory=list)
    file_actions: dict[str, Literal["create", "update", "delete"]] = field(
        default_factory=dict
    )
    file_modes: dict[str, str] = field(default_factory=dict)


def _clean_bearer_token(token: str, label: str) -> str:
    clean = (token or "").strip()
    if not clean or not is_sendable_bearer_value(clean):
        raise ValueError(f"Invalid {label} token format")
    return clean


def _github_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {_clean_bearer_token(token, 'GitHub')}",
        "Accept": "application/vnd.github+json",
    }


def _gitlab_headers(token: str) -> dict[str, str]:
    return {"PRIVATE-TOKEN": _clean_bearer_token(token, "GitLab")}


def _check_no_redirect(resp: httpx.Response, label: str) -> None:
    if 300 <= resp.status_code < 400:
        raise httpx.HTTPStatusError(
            f"{label} API returned unexpected redirect (HTTP {resp.status_code})",
            request=resp.request,
            response=resp,
        )


def _check_head_not_base_or_default(
    head_branch: str, base_branch: str, default_branch: str
) -> None:
    if head_branch == base_branch or head_branch == default_branch:
        raise ValueError(
            f"Head branch '{head_branch}' cannot be the base or default branch"
        )


def _file_actions_map(
    normalized: Sequence[
        tuple[
            str,
            Literal["modify", "create", "delete"],
            list[tuple[str, str]],
            str | None,
        ]
    ],
) -> dict[str, Literal["create", "update", "delete"]]:
    return {
        path: ("update" if action == "modify" else action)
        for path, action, _, _ in normalized
    }


def _similar_prs_from(
    items: Any,
    *,
    id_key: str,
    url_key: str,
    default_status: str,
) -> list[dict[str, Any]]:
    """Extract normalized open PR/MR summary entries from a forge list payload."""
    if not isinstance(items, list):
        return []
    return [
        {
            "number": item[id_key],
            "title": item["title"],
            "url": item[url_key],
            "status": item.get("state", default_status),
        }
        for item in items[:SIMILAR_PRS_LIMIT]
        if isinstance(item, dict)
        and id_key in item
        and "title" in item
        and url_key in item
    ]


def _gitlab_access_level(proj_data: Mapping[str, Any]) -> int:
    """Return the effective GitLab access level from a project payload."""
    perms = proj_data.get("permissions") or {}
    proj_access = (perms.get("project_access") or {}).get("access_level") or 0
    group_access = (perms.get("group_access") or {}).get("access_level") or 0
    return max(int(proj_access), int(group_access))


async def _fetch_github_file_modes(
    client: httpx.AsyncClient,
    *,
    owner: str,
    repo: str,
    base_sha: str,
    paths: set[str],
    headers: dict[str, str],
) -> dict[str, str]:
    """Fetch Git tree modes for *paths* at *base_sha* (including non-regular modes)."""
    if not paths:
        return {}
    file_modes: dict[str, str] = {}
    tree_resp = await client.get(
        f"{_GITHUB_API_BASE}/repos/{owner}/{repo}/git/trees/{base_sha}",
        params={"recursive": "1"},
        headers=headers,
    )
    _check_no_redirect(tree_resp, "GitHub")
    need_per_parent = False
    if tree_resp.status_code == 200:
        tree_data = tree_resp.json()
        for entry in tree_data.get("tree") or ():
            if not isinstance(entry, dict):
                continue
            entry_path = str(entry.get("path") or "")
            entry_mode = str(entry.get("mode") or "")
            if entry_path in paths and entry_mode:
                file_modes[entry_path] = entry_mode
        need_per_parent = bool(tree_data.get("truncated"))
    else:
        need_per_parent = True

    missing = paths - set(file_modes)
    if missing and need_per_parent:
        by_parent: dict[str, set[str]] = {}
        for path in missing:
            parent = path.rsplit("/", 1)[0] if "/" in path else ""
            by_parent.setdefault(parent, set()).add(path)
        for parent, wanted in by_parent.items():
            tree_ref = f"{base_sha}:{parent}" if parent else base_sha
            sub_resp = await client.get(
                f"{_GITHUB_API_BASE}/repos/{owner}/{repo}/git/trees/{quote(tree_ref, safe='')}",
                headers=headers,
            )
            _check_no_redirect(sub_resp, "GitHub")
            if sub_resp.status_code != 200:
                continue
            for entry in sub_resp.json().get("tree") or ():
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("path") or "")
                full_path = f"{parent}/{name}" if parent else name
                entry_mode = str(entry.get("mode") or "")
                if full_path in wanted and entry_mode:
                    file_modes[full_path] = entry_mode
    return file_modes


async def prepare_github_pr(
    repo_url: str,
    head_branch: str,
    changes: Sequence[Any],
    github_token: str,
    *,
    base_branch: str = "",
    use_fork: bool = False,
    fork_repo_url: str = "",
) -> PreparedPrPlan:
    """Strictly READ-ONLY preparation for a GitHub Pull Request."""
    require_caller_github_token(github_token)
    owner, repo = parse_github_repo_url(repo_url)
    clean_head = validate_branch_name(head_branch)
    normalized = _normalize_changes(changes)
    headers = _github_headers(github_token)
    target_repo = f"{owner}/{repo}"
    target_repo_url = f"https://github.com/{target_repo}"

    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
        repo_resp = await client.get(
            f"{_GITHUB_API_BASE}/repos/{owner}/{repo}", headers=headers
        )
        _check_no_redirect(repo_resp, "GitHub")
        repo_resp.raise_for_status()
        repo_data = repo_resp.json()

        default_branch = str(repo_data.get("default_branch") or "").strip()
        if not default_branch:
            raise ValueError(f"GitHub repository '{target_repo}' has no default branch")
        resolved_base = (
            validate_branch_name(base_branch)
            if (base_branch or "").strip()
            else default_branch
        )
        _check_head_not_base_or_default(clean_head, resolved_base, default_branch)

        can_push = bool((repo_data.get("permissions") or {}).get("push"))

        clean_fork_url = (fork_repo_url or "").strip()
        if clean_fork_url:
            fork_owner, fork_repo = parse_github_repo_url(clean_fork_url)
            head_repo = f"{fork_owner}/{fork_repo}"
            fork_check = await client.get(
                f"{_GITHUB_API_BASE}/repos/{fork_owner}/{fork_repo}",
                headers=headers,
            )
            _check_no_redirect(fork_check, "GitHub")
            if fork_check.status_code == 404:
                raise ValueError(f"Fork repository '{head_repo}' does not exist")
            fork_check.raise_for_status()
            fork_data = fork_check.json()
            parent_name = str((fork_data.get("parent") or {}).get("full_name") or "")
            if parent_name.lower() != target_repo.lower():
                raise ValueError(
                    f"Repository '{head_repo}' is not a fork of '{target_repo}'"
                )
            if not bool((fork_data.get("permissions") or {}).get("push")):
                raise ValueError(
                    f"Authenticated GitHub user does not have push access to fork '{head_repo}'"
                )
            fork_exists = True
            using_fork = True
            head_repo_url = f"https://github.com/{head_repo}"
        elif use_fork or not can_push:
            user_resp = await client.get(f"{_GITHUB_API_BASE}/user", headers=headers)
            _check_no_redirect(user_resp, "GitHub")
            user_resp.raise_for_status()
            login = str(user_resp.json().get("login") or "").strip()
            if not login:
                raise ValueError("Could not determine authenticated GitHub username")

            fork_check = await client.get(
                f"{_GITHUB_API_BASE}/repos/{login}/{repo}", headers=headers
            )
            _check_no_redirect(fork_check, "GitHub")
            if fork_check.status_code == 200:
                fork_data = fork_check.json()
                parent_name = str(
                    (fork_data.get("parent") or {}).get("full_name") or ""
                )
                if parent_name.lower() != target_repo.lower():
                    raise ValueError(
                        f"Repository '{login}/{repo}' already exists and is not a fork of '{target_repo}'"
                    )
                fork_exists = True
            elif fork_check.status_code == 404:
                fork_exists = False
            else:
                fork_check.raise_for_status()
                fork_exists = False
            using_fork = True
            head_repo = f"{login}/{repo}"
            head_repo_url = f"https://github.com/{head_repo}"
        else:
            using_fork = False
            fork_exists = True
            head_repo = target_repo
            head_repo_url = target_repo_url

        ref_resp = await client.get(
            f"{_GITHUB_API_BASE}/repos/{owner}/{repo}/git/ref/heads/{quote(resolved_base, safe='/')}",
            headers=headers,
        )
        _check_no_redirect(ref_resp, "GitHub")
        ref_resp.raise_for_status()
        base_sha = str((ref_resp.json().get("object") or {}).get("sha") or "")
        if not base_sha:
            raise ValueError(
                f"Could not resolve HEAD SHA for branch '{resolved_base}' on '{target_repo}'"
            )

        target_paths = {path for path, _action, _hunks, _content in normalized}
        tree_modes = await _fetch_github_file_modes(
            client,
            owner=owner,
            repo=repo,
            base_sha=base_sha,
            paths=target_paths,
            headers=headers,
        )
        for path, _action, _hunks, _content in normalized:
            mode = tree_modes.get(path)
            if mode is not None and mode not in _REGULAR_FILE_MODES:
                kind = (
                    "symlink"
                    if mode == "120000"
                    else ("submodule" if mode == "160000" else "non-regular file")
                )
                raise ValueError(
                    f"'{path}' is a {kind}, not a regular file on base branch "
                    f"(mode={mode})"
                )

        base_contents: dict[str, str | None] = {}
        for path, _action, _hunks, _content in normalized:
            file_resp = await client.get(
                f"{_GITHUB_API_BASE}/repos/{owner}/{repo}/contents/{quote(path, safe='/')}",
                params={"ref": base_sha},
                headers=headers,
            )
            _check_no_redirect(file_resp, "GitHub")
            if file_resp.status_code == 404:
                base_contents[path] = None
                continue
            file_resp.raise_for_status()
            file_data = file_resp.json()
            if not isinstance(file_data, dict) or file_data.get("type") != "file":
                raise ValueError(f"'{path}' is not a regular file on base branch")
            if int(file_data.get("size") or 0) > MAX_PR_FILE_BYTES:
                raise ValueError(
                    f"File '{path}' exceeds maximum size of {MAX_PR_FILE_BYTES} bytes"
                )
            encoded = str(file_data.get("content") or "")
            raw_bytes = base64.b64decode(encoded)
            if len(raw_bytes) > MAX_PR_FILE_BYTES:
                raise ValueError(
                    f"File '{path}' exceeds maximum size of {MAX_PR_FILE_BYTES} bytes"
                )
            try:
                base_contents[path] = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(f"File '{path}' is not a UTF-8 text file") from exc

        for path, content in base_contents.items():
            if content is None:
                continue
            mode = tree_modes.get(path)
            if mode not in _REGULAR_FILE_MODES:
                raise ValueError(
                    f"Could not verify Git file mode for existing file '{path}' "
                    f"on base branch '{resolved_base}'"
                )

        resolved_files, unified_diff = apply_pr_changes(changes, base_contents)

        file_modes = {
            path: mode
            for path, mode in tree_modes.items()
            if mode in _REGULAR_FILE_MODES
        }

        similar_prs: list[dict[str, Any]] = []
        try:
            pulls_resp = await client.get(
                f"{_GITHUB_API_BASE}/repos/{owner}/{repo}/pulls",
                params={"state": "open", "per_page": SIMILAR_PRS_LIMIT},
                headers=headers,
            )
            if pulls_resp.status_code == 200:
                similar_prs = _similar_prs_from(
                    pulls_resp.json(),
                    id_key="number",
                    url_key="html_url",
                    default_status="open",
                )
        except Exception:
            logger.debug("Best-effort GitHub open PR listing failed", exc_info=True)

    return PreparedPrPlan(
        target="github",
        target_repo=target_repo,
        target_repo_url=target_repo_url,
        head_repo=head_repo,
        head_repo_url=head_repo_url,
        base_branch=resolved_base,
        base_sha=base_sha,
        head_branch=clean_head,
        using_fork=using_fork,
        fork_exists=fork_exists,
        target_project_id=None,
        fork_project_id=None,
        unified_diff=unified_diff,
        resolved_files=resolved_files,
        similar_prs=similar_prs,
        file_actions=_file_actions_map(normalized),
        file_modes=file_modes,
    )


async def create_github_pr(
    plan: PreparedPrPlan,
    title: str,
    body: str,
    github_token: str,
    *,
    commit_message: str = "",
    draft: bool = False,
    attribution: AiProvenance | None = None,
) -> dict[str, Any]:
    """Commit prepared changes on a new branch and open a GitHub Pull Request."""
    require_caller_github_token(github_token)
    headers = _github_headers(github_token)

    owner, repo = parse_github_repo_url(plan.target_repo_url)
    push_owner, push_repo = parse_github_repo_url(plan.head_repo_url)
    clean_head = validate_branch_name(plan.head_branch)
    clean_base = validate_branch_name(plan.base_branch)
    _check_head_not_base_or_default(clean_head, clean_base, clean_base)

    attributed_body = apply_ai_attribution(
        scrub_sensitive_data(body), attribution or AiProvenance(ai_used=False)
    )
    clean_title = scrub_sensitive_data(title)
    effective_commit_msg = scrub_sensitive_data((commit_message or "").strip() or title)

    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
        parent_sha = plan.base_sha
        if plan.using_fork:
            if not plan.fork_exists:
                fork_resp = await client.post(
                    f"{_GITHUB_API_BASE}/repos/{owner}/{repo}/forks",
                    headers=headers,
                )
                _check_no_redirect(fork_resp, "GitHub")
                fork_resp.raise_for_status()
                fork_data = fork_resp.json()
                full_name = str(fork_data.get("full_name") or "").strip()
                if "/" in full_name:
                    push_owner, push_repo = full_name.split("/", 1)
                if fork_resp.status_code == 202:
                    fork_ready = False
                    for _ in range(_FORK_POLL_ATTEMPTS):
                        await asyncio.sleep(_FORK_POLL_DELAY_SECONDS)
                        poll = await client.get(
                            f"{_GITHUB_API_BASE}/repos/{push_owner}/{push_repo}",
                            headers=headers,
                        )
                        _check_no_redirect(poll, "GitHub")
                        if poll.status_code == 200:
                            fork_ready = True
                            break
                    if not fork_ready:
                        raise ValueError(
                            f"Timed out waiting for GitHub fork '{push_owner}/{push_repo}' "
                            "to become ready. Retry creating the PR shortly."
                        )

            try:
                await client.post(
                    f"{_GITHUB_API_BASE}/repos/{push_owner}/{push_repo}/merge-upstream",
                    json={"branch": clean_base},
                    headers=headers,
                )
            except Exception:
                logger.debug("Best-effort fork merge-upstream failed", exc_info=True)

            fork_ref = await client.get(
                f"{_GITHUB_API_BASE}/repos/{push_owner}/{push_repo}/git/ref/heads/{quote(clean_base, safe='/')}",
                headers=headers,
            )
            _check_no_redirect(fork_ref, "GitHub")
            fork_ref.raise_for_status()
            fork_sha = str((fork_ref.json().get("object") or {}).get("sha") or "")
            if not fork_sha or fork_sha != plan.base_sha:
                raise ValueError(
                    f"Fork '{push_owner}/{push_repo}' branch '{clean_base}' is at "
                    f"{fork_sha or 'unknown'}, which does not match the proposed upstream "
                    f"base commit {plan.base_sha}. Sync your fork with '{plan.target_repo}' "
                    "and propose the PR again."
                )
            parent_sha = fork_sha

        commit_resp = await client.get(
            f"{_GITHUB_API_BASE}/repos/{push_owner}/{push_repo}/git/commits/{parent_sha}",
            headers=headers,
        )
        _check_no_redirect(commit_resp, "GitHub")
        commit_resp.raise_for_status()
        base_tree_sha = str((commit_resp.json().get("tree") or {}).get("sha") or "")
        if not base_tree_sha:
            raise ValueError("Could not resolve base tree SHA for commit")

        tree_entries: list[dict[str, Any]] = []
        for path, content in plan.resolved_files.items():
            mode = plan.file_modes.get(path, "100644")
            if mode not in _REGULAR_FILE_MODES:
                mode = "100644"
            if content is None:
                tree_entries.append(
                    {"path": path, "mode": mode, "type": "blob", "sha": None}
                )
            else:
                tree_entries.append(
                    {"path": path, "mode": mode, "type": "blob", "content": content}
                )

        tree_resp = await client.post(
            f"{_GITHUB_API_BASE}/repos/{push_owner}/{push_repo}/git/trees",
            json={"base_tree": base_tree_sha, "tree": tree_entries},
            headers=headers,
        )
        _check_no_redirect(tree_resp, "GitHub")
        tree_resp.raise_for_status()
        new_tree_sha = tree_resp.json()["sha"]

        new_commit_resp = await client.post(
            f"{_GITHUB_API_BASE}/repos/{push_owner}/{push_repo}/git/commits",
            json={
                "message": effective_commit_msg,
                "tree": new_tree_sha,
                "parents": [parent_sha],
            },
            headers=headers,
        )
        _check_no_redirect(new_commit_resp, "GitHub")
        new_commit_resp.raise_for_status()
        commit_sha = new_commit_resp.json()["sha"]

        ref_create_resp = await client.post(
            f"{_GITHUB_API_BASE}/repos/{push_owner}/{push_repo}/git/refs",
            json={"ref": f"refs/heads/{clean_head}", "sha": commit_sha},
            headers=headers,
        )
        _check_no_redirect(ref_create_resp, "GitHub")
        if ref_create_resp.status_code == 422:
            raise ValueError(
                f"Branch '{clean_head}' already exists on '{push_owner}/{push_repo}'. "
                "Choose a different branch name."
            )
        ref_create_resp.raise_for_status()

        head_ref = f"{push_owner}:{clean_head}" if plan.using_fork else clean_head
        pr_resp = await client.post(
            f"{_GITHUB_API_BASE}/repos/{owner}/{repo}/pulls",
            json={
                "title": clean_title,
                "body": attributed_body,
                "base": clean_base,
                "head": head_ref,
                "draft": draft,
            },
            headers=headers,
        )
        _check_no_redirect(pr_resp, "GitHub")
        pr_resp.raise_for_status()
        data = pr_resp.json()

    head_repo_name = f"{push_owner}/{push_repo}"
    logger.info(
        "Created GitHub PR #%s on %s from %s:%s",
        data["number"],
        plan.target_repo,
        head_repo_name,
        clean_head,
    )
    return {
        "url": data["html_url"],
        "number": data["number"],
        "title": data["title"],
        "head_branch": clean_head,
        "base_branch": clean_base,
        "head_repo": head_repo_name,
        "target_repo": plan.target_repo,
        "using_fork": plan.using_fork,
        "draft": bool(data.get("draft", draft)),
    }


async def prepare_gitlab_mr(
    repo_url: str,
    gitlab_url: str,
    head_branch: str,
    changes: Sequence[Any],
    gitlab_token: str,
    *,
    base_branch: str = "",
    use_fork: bool = False,
    fork_repo_url: str = "",
    verify_ssl: bool = True,
) -> PreparedPrPlan:
    """Strictly READ-ONLY preparation for a GitLab Merge Request."""
    require_caller_gitlab_token(gitlab_token, resource="merge request")
    base_url, project_path = parse_gitlab_repo_url(repo_url, gitlab_url)
    clean_head = validate_branch_name(head_branch)
    normalized = _normalize_changes(changes)
    headers = _gitlab_headers(gitlab_token)
    target_repo_url = f"{base_url}/{project_path}"

    try:
        async with httpx.AsyncClient(
            verify=verify_ssl, timeout=20, follow_redirects=False
        ) as client:
            proj_resp = await client.get(
                f"{base_url}/api/v4/projects/{quote(project_path, safe='')}",
                headers=headers,
            )
            _check_no_redirect(proj_resp, "GitLab")
            proj_resp.raise_for_status()
            proj_data = proj_resp.json()

            project_id = int(proj_data["id"])
            default_branch = str(proj_data.get("default_branch") or "").strip()
            if not default_branch:
                raise ValueError(
                    f"GitLab project '{project_path}' has no default branch"
                )
            resolved_base = (
                validate_branch_name(base_branch)
                if (base_branch or "").strip()
                else default_branch
            )
            _check_head_not_base_or_default(clean_head, resolved_base, default_branch)

            access_level = _gitlab_access_level(proj_data)

            clean_fork_url = (fork_repo_url or "").strip()
            fork_project_id: int | None = None
            if clean_fork_url:
                _, fork_path = parse_gitlab_repo_url(clean_fork_url, gitlab_url)
                fork_check = await client.get(
                    f"{base_url}/api/v4/projects/{quote(fork_path, safe='')}",
                    headers=headers,
                )
                _check_no_redirect(fork_check, "GitLab")
                if fork_check.status_code == 404:
                    raise ValueError(f"Fork repository '{fork_path}' does not exist")
                fork_check.raise_for_status()
                fork_data = fork_check.json()
                forked_from = fork_data.get("forked_from_project") or {}
                forked_from_id = forked_from.get("id")
                if forked_from_id is None or int(forked_from_id) != project_id:
                    raise ValueError(
                        f"Repository '{fork_path}' is not a fork of '{project_path}'"
                    )
                if _gitlab_access_level(fork_data) < 30:
                    raise ValueError(
                        f"Authenticated GitLab user does not have push access to fork '{fork_path}'"
                    )
                fork_project_id = int(fork_data["id"])
                fork_exists = True
                using_fork = True
                head_repo = fork_path
                head_repo_url = f"{base_url}/{fork_path}"
            elif use_fork or access_level < 30:
                user_resp = await client.get(f"{base_url}/api/v4/user", headers=headers)
                _check_no_redirect(user_resp, "GitLab")
                user_resp.raise_for_status()
                gl_username = str(user_resp.json().get("username") or "").strip()
                if not gl_username:
                    raise ValueError(
                        "Could not determine authenticated GitLab username"
                    )

                forks_resp = await client.get(
                    f"{base_url}/api/v4/projects/{project_id}/forks",
                    params={"owned": "true"},
                    headers=headers,
                )
                _check_no_redirect(forks_resp, "GitLab")
                forks_resp.raise_for_status()
                forks_list = forks_resp.json()
                matched_fork: dict[str, Any] | None = None
                if isinstance(forks_list, list):
                    for candidate in forks_list:
                        if not isinstance(candidate, dict):
                            continue
                        ns = str((candidate.get("namespace") or {}).get("path") or "")
                        if ns.lower() == gl_username.lower():
                            matched_fork = candidate
                            break
                    if (
                        matched_fork is None
                        and forks_list
                        and isinstance(forks_list[0], dict)
                    ):
                        matched_fork = forks_list[0]

                if matched_fork is not None:
                    fork_project_id = int(matched_fork["id"])
                    head_repo = str(matched_fork["path_with_namespace"])
                    fork_exists = True
                else:
                    project_name = project_path.rsplit("/", 1)[-1]
                    head_repo = f"{gl_username}/{project_name}"
                    fork_exists = False
                using_fork = True
                head_repo_url = f"{base_url}/{head_repo}"
            else:
                using_fork = False
                fork_exists = True
                head_repo = project_path
                head_repo_url = target_repo_url

            branch_resp = await client.get(
                f"{base_url}/api/v4/projects/{project_id}/repository/branches/{quote(resolved_base, safe='')}",
                headers=headers,
            )
            _check_no_redirect(branch_resp, "GitLab")
            branch_resp.raise_for_status()
            base_sha = str((branch_resp.json().get("commit") or {}).get("id") or "")
            if not base_sha:
                raise ValueError(
                    f"Could not resolve HEAD SHA for branch '{resolved_base}' on '{project_path}'"
                )

            # Reject symlinks (120000), submodules (160000), and trees (040000)
            # before reading raw blobs or applying hunks/deletes.
            parent_dirs = sorted(
                {
                    path.rsplit("/", 1)[0] if "/" in path else ""
                    for path, _action, _hunks, _content in normalized
                }
            )
            tree_entries_by_path: dict[str, dict[str, Any]] = {}
            for parent_dir in parent_dirs:
                page = 1
                while True:
                    tree_params: dict[str, Any] = {
                        "ref": base_sha,
                        "per_page": 100,
                        "page": page,
                    }
                    if parent_dir:
                        tree_params["path"] = parent_dir
                    tree_resp = await client.get(
                        f"{base_url}/api/v4/projects/{project_id}/repository/tree",
                        params=tree_params,
                        headers=headers,
                    )
                    _check_no_redirect(tree_resp, "GitLab")
                    if tree_resp.status_code == 404:
                        break
                    tree_resp.raise_for_status()
                    items = tree_resp.json()
                    if not isinstance(items, list):
                        break
                    for entry in items:
                        if isinstance(entry, dict) and entry.get("path"):
                            tree_entries_by_path[str(entry["path"])] = entry
                    next_page = str(tree_resp.headers.get("x-next-page") or "").strip()
                    if not next_page or not next_page.isdigit():
                        break
                    page = int(next_page)

            for path, _action, _hunks, _content in normalized:
                entry = tree_entries_by_path.get(path)
                if entry is not None:
                    mode = str(entry.get("mode") or "")
                    entry_type = str(entry.get("type") or "")
                    if mode not in _REGULAR_FILE_MODES or (
                        entry_type and entry_type != "blob"
                    ):
                        raise ValueError(
                            f"'{path}' is not a regular file on base branch "
                            f"(mode={mode or 'unknown'})"
                        )

            base_contents: dict[str, str | None] = {}
            for path, _action, _hunks, _content in normalized:
                raw_resp = await client.get(
                    f"{base_url}/api/v4/projects/{project_id}/repository/files/{quote(path, safe='')}/raw",
                    params={"ref": base_sha},
                    headers=headers,
                )
                _check_no_redirect(raw_resp, "GitLab")
                if raw_resp.status_code == 404:
                    base_contents[path] = None
                    continue
                raw_resp.raise_for_status()
                if len(raw_resp.content) > MAX_PR_FILE_BYTES:
                    raise ValueError(
                        f"File '{path}' exceeds maximum size of {MAX_PR_FILE_BYTES} bytes"
                    )
                try:
                    base_contents[path] = raw_resp.content.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ValueError(f"File '{path}' is not a UTF-8 text file") from exc

            resolved_files, unified_diff = apply_pr_changes(changes, base_contents)

            similar_prs: list[dict[str, Any]] = []
            try:
                mrs_resp = await client.get(
                    f"{base_url}/api/v4/projects/{project_id}/merge_requests",
                    params={"state": "opened", "per_page": SIMILAR_PRS_LIMIT},
                    headers=headers,
                )
                if mrs_resp.status_code == 200:
                    similar_prs = _similar_prs_from(
                        mrs_resp.json(),
                        id_key="iid",
                        url_key="web_url",
                        default_status="opened",
                    )
            except Exception:
                logger.debug("Best-effort GitLab open MR listing failed", exc_info=True)
    except httpx.InvalidURL:
        logger.warning(
            "GitLab MR preparation failed for %s: InvalidURL",
            mask_stored_url(repo_url),
        )
        raise ValueError("GitLab URL is invalid") from None
    except httpx.RequestError as exc:
        if is_ssl_error(exc):
            logger.warning(
                "GitLab MR preparation SSL verification failed for %s",
                project_path,
            )
        raise

    return PreparedPrPlan(
        target="gitlab",
        target_repo=project_path,
        target_repo_url=target_repo_url,
        head_repo=head_repo,
        head_repo_url=head_repo_url,
        base_branch=resolved_base,
        base_sha=base_sha,
        head_branch=clean_head,
        using_fork=using_fork,
        fork_exists=fork_exists,
        target_project_id=project_id,
        fork_project_id=fork_project_id,
        unified_diff=unified_diff,
        resolved_files=resolved_files,
        similar_prs=similar_prs,
        file_actions=_file_actions_map(normalized),
    )


async def create_gitlab_mr(
    plan: PreparedPrPlan,
    gitlab_url: str,
    title: str,
    body: str,
    gitlab_token: str,
    *,
    commit_message: str = "",
    draft: bool = False,
    verify_ssl: bool = True,
    attribution: AiProvenance | None = None,
) -> dict[str, Any]:
    """Commit prepared changes on a new branch and open a GitLab Merge Request."""
    require_caller_gitlab_token(gitlab_token, resource="merge request")
    headers = _gitlab_headers(gitlab_token)
    base_url, project_path = parse_gitlab_repo_url(plan.target_repo_url, gitlab_url)
    if plan.target_project_id is None:
        raise ValueError("Missing target GitLab project ID")
    project_id = plan.target_project_id

    clean_head = validate_branch_name(plan.head_branch)
    clean_base = validate_branch_name(plan.base_branch)
    _check_head_not_base_or_default(clean_head, clean_base, clean_base)

    attributed_body = apply_ai_attribution(
        scrub_sensitive_data(body), attribution or AiProvenance(ai_used=False)
    )
    clean_title = scrub_sensitive_data(title)
    mr_title = (
        f"Draft: {clean_title}"
        if draft and not clean_title.lower().startswith("draft:")
        else clean_title
    )
    effective_commit_msg = scrub_sensitive_data((commit_message or "").strip() or title)

    actions: list[dict[str, Any]] = []
    for path, content in plan.resolved_files.items():
        if content is None:
            actions.append({"action": "delete", "file_path": path})
        else:
            gl_action = plan.file_actions.get(path, "update")
            if gl_action not in ("create", "update"):
                gl_action = "update"
            actions.append({"action": gl_action, "file_path": path, "content": content})

    try:
        async with httpx.AsyncClient(
            verify=verify_ssl, timeout=20, follow_redirects=False
        ) as client:
            branch_resp = await client.get(
                f"{base_url}/api/v4/projects/{project_id}/repository/branches/{quote(clean_base, safe='')}",
                headers=headers,
            )
            _check_no_redirect(branch_resp, "GitLab")
            branch_resp.raise_for_status()
            current_base_sha = str(
                (branch_resp.json().get("commit") or {}).get("id") or ""
            )
            if not current_base_sha or current_base_sha != plan.base_sha:
                raise ValueError(
                    f"Base branch '{clean_base}' on '{project_path}' moved from "
                    f"{plan.base_sha} to {current_base_sha or 'unknown'}. "
                    "Propose the MR again."
                )

            head_repo = plan.head_repo
            push_project_id = project_id
            commit_payload: dict[str, Any] = {
                "branch": clean_head,
                "start_sha": plan.base_sha,
                "commit_message": effective_commit_msg,
                "actions": actions,
            }
            mr_payload: dict[str, Any] = {
                "source_branch": clean_head,
                "target_branch": clean_base,
                "title": mr_title,
                "description": attributed_body,
            }
            if plan.using_fork:
                fork_project_id = plan.fork_project_id
                if not plan.fork_exists or fork_project_id is None:
                    fork_resp = await client.post(
                        f"{base_url}/api/v4/projects/{project_id}/fork",
                        headers=headers,
                    )
                    _check_no_redirect(fork_resp, "GitLab")
                    fork_resp.raise_for_status()
                    fork_data = fork_resp.json()
                    fork_project_id = int(fork_data["id"])
                    head_repo = str(fork_data.get("path_with_namespace") or head_repo)
                    fork_ready = False
                    for attempt in range(_FORK_POLL_ATTEMPTS):
                        if attempt > 0:
                            await asyncio.sleep(_FORK_POLL_DELAY_SECONDS)
                        poll = await client.get(
                            f"{base_url}/api/v4/projects/{fork_project_id}",
                            headers=headers,
                        )
                        _check_no_redirect(poll, "GitLab")
                        if poll.status_code == 404:
                            continue
                        poll.raise_for_status()
                        status = (
                            str(poll.json().get("import_status") or "").strip().lower()
                        )
                        if status == "failed":
                            raise ValueError(
                                f"GitLab fork '{head_repo}' import failed. "
                                "Check the fork in GitLab and try again."
                            )
                        if status in ("", "none", "finished"):
                            fork_ready = True
                            break
                    if not fork_ready:
                        raise ValueError(
                            f"Timed out waiting for GitLab fork '{head_repo}' to finish "
                            "importing. Retry creating the MR shortly."
                        )
                push_project_id = fork_project_id
                commit_payload["start_project"] = project_id
                mr_payload["target_project_id"] = project_id

            head_branch_resp = await client.get(
                f"{base_url}/api/v4/projects/{push_project_id}/repository/branches/{quote(clean_head, safe='')}",
                headers=headers,
            )
            _check_no_redirect(head_branch_resp, "GitLab")
            if head_branch_resp.status_code == 200:
                raise ValueError(
                    f"Branch '{clean_head}' already exists on '{head_repo}'. "
                    "Choose a new branch name."
                )
            if head_branch_resp.status_code != 404:
                head_branch_resp.raise_for_status()
                raise ValueError(
                    f"Unexpected status {head_branch_resp.status_code} checking branch "
                    f"'{clean_head}' on '{head_repo}'"
                )

            commit_resp = await client.post(
                f"{base_url}/api/v4/projects/{push_project_id}/repository/commits",
                json=commit_payload,
                headers=headers,
            )
            _check_no_redirect(commit_resp, "GitLab")
            commit_resp.raise_for_status()

            mr_resp = await client.post(
                f"{base_url}/api/v4/projects/{push_project_id}/merge_requests",
                json=mr_payload,
                headers=headers,
            )
            _check_no_redirect(mr_resp, "GitLab")
            mr_resp.raise_for_status()
            data = mr_resp.json()
    except httpx.InvalidURL:
        logger.warning(
            "GitLab MR creation failed for %s: InvalidURL",
            project_path,
        )
        raise ValueError("GitLab URL is invalid") from None
    except httpx.RequestError as exc:
        if is_ssl_error(exc):
            logger.warning(
                "GitLab MR creation SSL verification failed for %s",
                project_path,
            )
        raise

    logger.info(
        "Created GitLab MR !%s on %s from %s:%s",
        data["iid"],
        project_path,
        head_repo,
        clean_head,
    )
    return {
        "url": data["web_url"],
        "number": data["iid"],
        "title": data["title"],
        "head_branch": clean_head,
        "base_branch": clean_base,
        "head_repo": head_repo,
        "target_repo": project_path,
        "using_fork": plan.using_fork,
        "draft": draft,
    }
