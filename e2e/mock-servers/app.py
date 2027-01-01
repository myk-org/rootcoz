"""rootcoz-mock-servers — generic HTTPS mock servers for external systems RootCoz integrates with.

Serves all mounts defined in ``annotations.yaml`` plus the ``/__meta/*`` control plane
in a single process across ports 9911 (path-prefix mounts + control), 443 (Host-header
vendor mounts), 9912 (mTLS), 18085 (plain HTTP SSO), and 1025 (SMTP sink).

Control surface rules:

* ``ns`` is shape-checked everywhere — ``^e2e-[a-z0-9-]+$`` or 400.
* ``POST /__meta/reset`` is the only endpoint that creates a namespace.
* ``POST /__meta/fail`` and ``GET /__meta/requests`` require an existing namespace (404).
* Credential headers are never stored in clear text — only ``sha256(value)[:12]``.
* Inbound payloads are recorded only for Datadog series/events, Jira issue creation,
  Greenwave waiver creation, and Slack webhooks (all non-credential payloads needed by
  assertions).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import gzip
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import shutil
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Coroutine
from email.parser import BytesParser
from email.policy import HTTP as EMAIL_HTTP_POLICY
from email.policy import default as EMAIL_DEFAULT_POLICY
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import parse_qs, unquote, urlencode, urlparse, urlunparse

import spnego
import spnego.exceptions
import yaml
from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.routing import APIRoute
from joserfc import jwt as jose_jwt
from joserfc.jwk import RSAKey

LOG = logging.getLogger("rootcoz-mock-servers")

APP_DIR = Path(__file__).resolve().parent
FIXTURES = APP_DIR / "fixtures"
ANNOTATIONS: dict[str, Any] = yaml.safe_load(
    (APP_DIR / "annotations.yaml").read_text(encoding="utf-8")
)
MOUNTS: list[dict[str, Any]] = ANNOTATIONS["mounts"]

NS_PATTERN = re.compile(r"^e2e-[a-z0-9-]+$")
CREDENTIAL_HEADER = re.compile(r"(auth|token|key|secret|cookie)", re.IGNORECASE)
CONTROL_PORT = int(ANNOTATIONS.get("port", 9911))
MAX_OBJECTS_PER_NS = 500
MAX_REQUESTS_PER_NS = 500
MAX_PAYLOADS_PER_NS = 50
MAX_NAMESPACES = 100
MAX_ATTACHMENT_BODY_BYTES = 20 * 1024 * 1024
DEFAULT_REDIRECT_LOCATION = "https://redirect.example.invalid/login"

BUILDS: dict[tuple[str, int], str] = {
    ("demo-app-e2e-failed", 5): "jenkins-failed-tests",
    ("demo-team/demo-app-passing", 9): "jenkins-passing-tests",
    ("demo-app-console-only", 12): "jenkins-console-only",
    ("demo-app-gating", 11): "jenkins-gating",
    ("demo-app-pipeline", 7): "jenkins-pipeline",
    ("demo-app-child", 3): "jenkins-child",
}

ARTIFACTS: dict[str, str] = {
    "test-results.xml": "junit.xml",
    "tests/xunit_results.xml": "junit.xml",
    "build-info.json": "build-info.json",
    "run-info.json": "run-info.json",
}

JENKINS_ROOT_PATHS = ("/crumbIssuer/api/json", "/whoAmI/api/json", "/me/api/json")
JENKINS_JOB_ROOT = "/job/"

for (_job, _number), _sample in BUILDS.items():
    _captured = json.loads(
        (FIXTURES / _sample / "build.json").read_text(encoding="utf-8")
    )["number"]
    if _captured != _number:
        raise RuntimeError(
            f"{_sample}/build.json names #{_captured}, route says #{_number}"
        )

# In-memory namespace state (LRU-ordered): cleared on container restart or POST /__meta/reset.
_NAMESPACES: OrderedDict[str, dict[str, Any]] = OrderedDict()
MAX_SMTP_EMAILS = 200
_SMTP_EMAILS: list[dict[str, Any]] = []


def record_smtp_email(mail_from: str, rcpt_to: list[str], raw_data: bytes) -> None:
    """Parse and record an inbound SMTP message for ``GET /__meta/emails``."""
    parsed = BytesParser(policy=EMAIL_DEFAULT_POLICY).parsebytes(raw_data)
    if parsed.is_multipart():
        body_part = parsed.get_body(preferencelist=("plain", "html"))
        body = body_part.get_content() if body_part is not None else ""
    else:
        content = parsed.get_content()
        body = (
            content if isinstance(content, str) else raw_data.decode("utf-8", "replace")
        )
    entry = {
        "mail_from": mail_from,
        "rcpt_to": rcpt_to,
        "from": str(parsed.get("from") or mail_from),
        "to": str(parsed.get("to") or ", ".join(rcpt_to)),
        "subject": str(parsed.get("subject") or ""),
        "body": body.strip(),
        "received_at": time.time(),
        "_raw": raw_data.decode("utf-8", "replace"),
    }
    _SMTP_EMAILS.append(entry)
    del _SMTP_EMAILS[:-MAX_SMTP_EMAILS]
    LOG.info(
        "smtp: recorded email from=%s to=%s subject=%r",
        mail_from,
        rcpt_to,
        entry["subject"],
    )


def _new_ns_state() -> dict[str, Any]:
    return {
        "fails": {},
        "bodies": {},
        "faults": {},
        "sequences": {},
        "objects": {},
        "requests": [],
        "payloads": [],
    }


def _touch_ns(ns: str | None) -> dict[str, Any] | None:
    """Return namespace state if present and refresh its LRU recency."""
    if not ns:
        return None
    state = _NAMESPACES.get(ns)
    if state is not None:
        _NAMESPACES.move_to_end(ns)
    return state


def _evict_lru_namespaces(keep: str) -> None:
    """Evict least-recently-used namespaces beyond MAX_NAMESPACES, preserving ``keep``."""
    while len(_NAMESPACES) > MAX_NAMESPACES:
        evicted = next(iter(_NAMESPACES))
        if evicted == keep:
            break
        _NAMESPACES.pop(evicted, None)
        LOG.info("evicted LRU namespace %s (cap=%d)", evicted, MAX_NAMESPACES)


def _ensure_ns(ns: str) -> dict[str, Any]:
    """Return namespace state, creating it (and evicting LRU past cap) if absent."""
    _check_ns(ns)
    state = _touch_ns(ns)
    if state is None:
        state = _new_ns_state()
        _NAMESPACES[ns] = state
        _evict_lru_namespaces(ns)
    return state


def _email_mentions_ns(entry: dict[str, Any], ns: str) -> bool:
    """Return True when ``ns`` appears as a bounded token in envelope or message data."""
    pattern = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(ns)}(?![A-Za-z0-9_-])")
    if pattern.search(entry.get("mail_from", "")):
        return True
    if any(pattern.search(rcpt) for rcpt in entry.get("rcpt_to", ())):
        return True
    return any(
        pattern.search(str(entry.get(field, "")))
        for field in ("from", "to", "subject", "body", "_raw")
    )


def _check_ns(ns: str) -> str:
    if not NS_PATTERN.match(ns):
        raise HTTPException(status_code=400, detail="ns must match ^e2e-[a-z0-9-]+$")
    return ns


def _existing(ns: str) -> dict[str, Any]:
    _check_ns(ns)
    state = _touch_ns(ns)
    if state is None:
        raise HTTPException(status_code=404, detail=f"unknown namespace: {ns}")
    return state


def _host_guard(allowed: str) -> Callable[[Request], Coroutine[Any, Any, None]]:
    """Serve this router only when the Host: header matches the mount's vendor host."""

    async def guard(request: Request) -> None:
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].lower()
        if host != allowed:
            raise HTTPException(status_code=404, detail="no such host")

    return guard


def _mount_for_path(path: str) -> str | None:
    if path == "/__meta" or path.startswith("/__meta/"):
        return "control"
    for mount in MOUNTS:
        prefix = mount.get("prefix")
        if prefix and (path == prefix or path.startswith(prefix + "/")):
            return mount["mount"]
    if path in JENKINS_ROOT_PATHS or path.startswith(JENKINS_JOB_ROOT):
        return "jenkins"
    return None


# ---------------------------------------------------------------------------
# Credentials: the wire credential value IS the run's namespace
# ---------------------------------------------------------------------------


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Unauthorized",
        headers={"WWW-Authenticate": 'Basic realm="Jenkins"'},
    )


def _run_namespace(request: Request) -> str:
    scheme, _, payload = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "basic" or not payload:
        raise _unauthorized()
    try:
        decoded = base64.b64decode(payload, validate=True).decode("utf-8")
    except binascii.Error, UnicodeDecodeError:
        raise _unauthorized() from None
    password = decoded.partition(":")[2]
    if not NS_PATTERN.match(password) or password.endswith("-denied"):
        raise _unauthorized()
    return password


def _consume_fail(
    ns: str | None, route: str, kind: str = ""
) -> tuple[str, str, dict[str, Any]] | None:
    state = _touch_ns(ns) or {}
    fails = state.get("fails") or {}
    matched = route if fails.get(route) else (kind if kind and fails.get(kind) else "")
    if not matched:
        return None
    mode = str(fails[matched])
    detail = (state.get("bodies") or {}).get(matched) or f"forced {mode}"
    faults = state.get("faults") or {}
    opts = dict(faults.get(matched) or {})
    if "remaining" in opts:
        left = int(opts["remaining"]) - 1
        if left <= 0:
            fails.pop(matched, None)
            (state.get("bodies") or {}).pop(matched, None)
            faults.pop(matched, None)
        else:
            faults[matched]["remaining"] = left
    return mode, detail, opts


def _raise_fail(mode: str, detail: str, opts: dict[str, Any]) -> None:
    if mode.isdigit():
        status = int(mode)
        if status == 200:
            return
        headers: dict[str, str] | None = None
        if opts.get("location"):
            headers = {"Location": str(opts["location"])}
        elif status in {301, 302, 303, 307, 308}:
            headers = {"Location": DEFAULT_REDIRECT_LOCATION}
        raise HTTPException(status_code=status, detail=detail, headers=headers)
    raise HTTPException(status_code=500, detail=f"unsupported mode {mode}")


def _apply_fail(ns: str | None, route: str, kind: str = "") -> None:
    consumed = _consume_fail(ns, route, kind)
    if consumed is None:
        return
    mode, detail, opts = consumed
    _raise_fail(mode, detail, opts)


async def _apply_fail_async(ns: str | None, route: str, kind: str = "") -> None:
    consumed = _consume_fail(ns, route, kind)
    if consumed is None:
        return
    mode, detail, opts = consumed
    delay = float(opts.get("delay_seconds") or 0.0)
    if delay > 0:
        LOG.info("namespace %s: delaying %s by %.2fs before %s", ns, route, delay, mode)
        await asyncio.sleep(delay)
    _raise_fail(mode, detail, opts)


def _record(
    ns: str | None,
    route: str,
    request: Request | None = None,
    payload: bytes | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    state = _touch_ns(ns)
    if state is None:
        return
    entry: dict[str, Any] = {"route": route}
    if request is not None:
        prints = {
            name.lower(): f"sha256:{hashlib.sha256(value.encode()).hexdigest()[:12]}"
            for name, value in request.headers.items()
            if value and CREDENTIAL_HEADER.search(name)
        }
        if prints:
            entry["credentials"] = prints
    if extra:
        entry.update(extra)
    state["requests"].append(entry)
    del state["requests"][:-MAX_REQUESTS_PER_NS]
    if payload is not None:
        try:
            decoded: Any = json.loads(payload)
        except ValueError:
            decoded = payload.decode("utf-8", "replace")[:8192]
        state["payloads"].append({"route": route, "payload": decoded})
        del state["payloads"][:-MAX_PAYLOADS_PER_NS]


# ---------------------------------------------------------------------------
# Jenkins mount
# ---------------------------------------------------------------------------


def _fixture(sample: str) -> Path:
    return FIXTURES / sample


def _no_route(name: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"no such route: {name}")


def _build_info(fixture: Path, request: Request) -> dict[str, Any]:
    info = json.loads((fixture / "build.json").read_text(encoding="utf-8"))
    url = f"{request.url.scheme}://{request.url.netloc}{request.url.path.removesuffix('/api/json')}/"
    info["url"] = url
    report_path = fixture / "testReport.json"
    if report_path.is_file():
        report = json.loads(report_path.read_text(encoding="utf-8"))
        info["testResult"] = {
            "failCount": report["failCount"],
            "skipCount": report["skipCount"],
            "passCount": report["passCount"],
            "totalCount": report["totalCount"],
            "url": f"{url}testReport/api/json",
        }
    return info


jenkins = APIRouter(tags=["mount:jenkins"])


@jenkins.get("/crumbIssuer/api/json")
async def jenkins_crumb(ns: str = Depends(_run_namespace)) -> dict[str, str]:
    _record(ns, "/crumbIssuer/api/json")
    return {"crumbRequestField": "Jenkins-Crumb", "crumb": "e2e"}


@jenkins.get("/whoAmI/api/json")
async def jenkins_whoami(ns: str = Depends(_run_namespace)) -> dict[str, Any]:
    _record(ns, "/whoAmI/api/json")
    return {
        "name": "e2e",
        "authenticated": True,
        "anonymous": False,
        "authorities": ["authenticated"],
    }


@jenkins.get("/me/api/json")
async def jenkins_me(ns: str = Depends(_run_namespace)) -> dict[str, Any]:
    _record(ns, "/me/api/json")
    return {"name": "e2e", "anonymous": False}


@jenkins.get("/job/{rest:path}")
async def jenkins_build(
    rest: str, request: Request, ns: str = Depends(_run_namespace)
) -> Any:
    parts = rest.split("/")
    index = next((i for i, part in enumerate(parts) if i and part.isdigit()), None)
    if index is None:
        raise _no_route(f"job/{rest}")
    job = "/".join(part for part in parts[:index] if part != "job")
    number = int(parts[index])
    kind = "/".join(parts[index + 1 :])

    sample = BUILDS.get((job, number))
    if sample is None:
        raise _no_route(f"job/{rest}")

    _record(ns, f"/job/{rest}")
    _apply_fail(ns, f"/job/{rest}", kind)
    fixture = _fixture(sample)

    if kind == "api/json":
        return _build_info(fixture, request)
    if kind == "consoleText":
        return PlainTextResponse(
            (fixture / "consoleText.txt").read_text(encoding="utf-8", errors="replace"),
            media_type="text/plain; charset=utf-8",
        )
    if kind == "testReport/api/json":
        report = fixture / "testReport.json"
        if not report.is_file():
            raise HTTPException(
                status_code=404, detail=f"no test report for {job} #{number}"
            )
        return json.loads(report.read_text(encoding="utf-8"))
    if kind.startswith("artifact/"):
        source = ARTIFACTS.get(kind.removeprefix("artifact/"))
        if source is None or not (fixture / source).is_file():
            raise HTTPException(
                status_code=404, detail=f"no artifact {kind.removeprefix('artifact/')}"
            )
        artifact_path = fixture / source
        return PlainTextResponse(
            artifact_path.read_text(encoding="utf-8"),
            media_type=MEDIA_TYPES.get(artifact_path.suffix, "application/xml"),
        )
    raise _no_route(f"job/{rest}")


# ---------------------------------------------------------------------------
# Auth helpers, namespace extraction, and per-namespace write cap
# ---------------------------------------------------------------------------

DENIED_STATUS = {
    "jira": 401,
    "reportportal": 401,
    "greenwave": 401,
    "datadog": 403,
    "github": 403,
}

PATH_NS_PARAM = "ns"


def _denied(mount: str) -> HTTPException:
    status = DENIED_STATUS[mount]
    return HTTPException(
        status_code=status, detail="Unauthorized" if status == 401 else "Forbidden"
    )


def _declared_credential(request: Request, mount: str) -> str:
    scheme, _, payload = request.headers.get("authorization", "").partition(" ")
    scheme = scheme.lower()
    if scheme == "basic" and payload:
        try:
            decoded = base64.b64decode(payload, validate=True).decode("utf-8")
        except binascii.Error, UnicodeDecodeError:
            raise _denied(mount) from None
        return decoded.partition(":")[2]
    if scheme == "bearer" and payload:
        return payload
    if mount == "datadog":
        return request.headers.get("dd-api-key", "")
    return ""


def _mount_ns(request: Request, mount: str) -> str:
    value = _declared_credential(request, mount)
    if mount == "jira":
        for prefix in ("ATOA-", "ATST-"):
            if value.startswith(prefix):
                value = value.removeprefix(prefix)
                break
    if not NS_PATTERN.match(value) or value.endswith("-denied"):
        raise _denied(mount)
    return value


def _ns_dependency(mount: str) -> Callable[[Request], Coroutine[Any, Any, str]]:
    async def dependency(request: Request) -> str:
        return _mount_ns(request, mount)

    return dependency


jira_ns = _ns_dependency("jira")
reportportal_ns = _ns_dependency("reportportal")
datadog_ns = _ns_dependency("datadog")
github_ns = _ns_dependency("github")


async def greenwave_ns(request: Request) -> str:
    """Namespace for Greenwave/WaiverDB requests (Bearer, Basic, mTLS :9912, or ``?ns=``)."""
    if request.headers.get("authorization"):
        return _mount_ns(request, "greenwave")
    qp = request.query_params.get(PATH_NS_PARAM, "")
    if qp:
        if NS_PATTERN.match(qp) and not qp.endswith("-denied"):
            return qp
        raise _denied("greenwave")
    if request.url.port == 9912:
        # Port 9912 requires a valid CA-signed client cert at the TLS handshake layer.
        return "e2e-mtls"
    raise _denied("greenwave")


async def path_ns(request: Request) -> str | None:
    value = request.query_params.get(PATH_NS_PARAM, "")
    return value if NS_PATTERN.match(value) else None


def _reserve(ns: str | None, bucket: str, count: int) -> None:
    state = _touch_ns(ns)
    if state is None:
        return
    objects = state["objects"]
    used = int(objects.get(bucket, 0))
    if used + count > MAX_OBJECTS_PER_NS:
        raise HTTPException(
            status_code=400,
            detail=f"namespace {ns} write cap reached: {used} + {count} > {MAX_OBJECTS_PER_NS}",
        )
    objects[bucket] = used + count


def _int_param(value: str | None, default: int) -> int:
    try:
        return int(value) if value not in (None, "") else default
    except ValueError:
        return default


def _fixture_json(*parts: str) -> Any:
    return json.loads(FIXTURES.joinpath(*parts).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# GCS (host mount on storage.googleapis.com) and Prow Deck ping
# ---------------------------------------------------------------------------

GCS_HOST_ROOT = FIXTURES / "gcs"
BUCKET_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,220}$")
MEDIA_TYPES = {
    ".json": "application/json",
    ".xml": "application/xml",
    ".txt": "text/plain; charset=utf-8",
}


def _gcs_404(where: str) -> HTTPException:
    return HTTPException(
        status_code=404,
        detail={"error": {"code": 404, "message": [f"No such object: {where}"]}},
    )


def _gcs_file(bucket: str, obj: str) -> Path:
    if not BUCKET_PATTERN.match(bucket or ""):
        raise _gcs_404(f"{bucket}/{obj}")
    root = (GCS_HOST_ROOT / bucket).resolve()
    if not root.is_dir():
        raise _gcs_404(f"{bucket}/{obj}")
    target = (root / obj).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise _gcs_404(f"{bucket}/{obj}")
    return target


def _resolve_gcs_bucket(bucket: str, query_ns: str | None) -> tuple[str, str | None]:
    """Decode optional ``<bucket>--<ns>`` suffix so live GCS calls carry a run namespace."""
    if "--" in bucket:
        base_bucket, candidate = bucket.rsplit("--", 1)
        if base_bucket and NS_PATTERN.match(candidate):
            return base_bucket, query_ns or candidate
    return bucket, query_ns


gcs = APIRouter(tags=["mount:gcs"])


@gcs.get("/storage/v1/b/{bucket}/o")
async def gcs_list(
    bucket: str, request: Request, ns: str | None = Depends(path_ns)
) -> dict[str, Any]:
    real_bucket, effective_ns = _resolve_gcs_bucket(bucket, ns)
    _record(effective_ns, "/storage/v1/b/{bucket}/o")
    _apply_fail(effective_ns, "/gcs/listing")
    if (
        not BUCKET_PATTERN.match(real_bucket or "")
        or not (GCS_HOST_ROOT / real_bucket).is_dir()
    ):
        raise _gcs_404(f"{bucket}/")
    root = (GCS_HOST_ROOT / real_bucket).resolve()
    params = request.query_params
    prefix = params.get("prefix", "")
    page = _int_param(params.get("pageToken"), 0)
    size = max(1, min(_int_param(params.get("maxResults"), 500), 1000))
    names = sorted(
        path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()
    )
    matches = [name for name in names if name.startswith(prefix)]
    window = matches[page * size : (page + 1) * size]
    body: dict[str, Any] = {
        "kind": "storage#objects",
        "items": [
            {"name": name, "size": str((root / name).stat().st_size)} for name in window
        ],
    }
    if (page + 1) * size < len(matches):
        body["nextPageToken"] = str(page + 1)
    return body


@gcs.get("/{bucket}/{obj:path}")
async def gcs_object(
    bucket: str, obj: str, ns: str | None = Depends(path_ns)
) -> Response:
    real_bucket, effective_ns = _resolve_gcs_bucket(bucket, ns)
    _record(effective_ns, f"/{real_bucket}/{obj}")
    _apply_fail(effective_ns, "/gcs/object")
    path = _gcs_file(real_bucket, obj)
    content = path.read_bytes()
    if (
        bucket != real_bucket
        and path.suffix == ".txt"
        and obj.startswith("pr-logs/directory/")
    ):
        text = content.decode("utf-8").replace(
            f"gs://{real_bucket}/", f"gs://{bucket}/"
        )
        content = text.encode("utf-8")
    return Response(
        content=content,
        media_type=MEDIA_TYPES.get(path.suffix, "application/octet-stream"),
    )


prow = APIRouter(tags=["mount:prow"])


@prow.get("/api/jobs")
async def prow_jobs(ns: str | None = Depends(path_ns)) -> Any:
    _record(ns, "/prow/api/jobs")
    _apply_fail(ns, "/prow/api/jobs")
    return _fixture_json("prow", "jobs.json")


@prow.get("/{ns}/api/jobs")
async def prow_jobs_scoped(ns: str) -> Any:
    _check_ns(ns)
    _record(ns, "/prow/api/jobs")
    _apply_fail(ns, "/prow/api/jobs")
    return _fixture_json("prow", "jobs.json")


# ---------------------------------------------------------------------------
# Jira (path prefix, Atlassian gateway, and OAuth token mint)
# ---------------------------------------------------------------------------

JIRA_ISSUES: list[dict[str, Any]] = _fixture_json("jira", "issues.json")
JIRA_PROJECTS = [{"key": "DEMO", "name": "Demo Project"}]
JIRA_NOT_FOUND = {
    "errorMessages": ["Issue does not exist or you do not have permission to see it."],
    "errors": {},
}
JIRA_KEY_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*-[0-9]+$")


def _jql_slice(jql: str) -> list[dict[str, Any]]:
    keys = re.findall(r'key\s*=\s*"([^"]+)"', jql)
    if keys:
        return [issue for issue in JIRA_ISSUES if issue["key"] in keys]
    issues = JIRA_ISSUES
    project = re.search(r'project\s*=\s*"([^"]+)"', jql)
    if project:
        issues = [
            issue
            for issue in issues
            if issue["fields"]["project"]["key"] == project.group(1)
        ]
    terms = [t.lower() for t in re.findall(r'summary\s*~\s*"([^"]*)"', jql)]
    if terms:
        issues = [
            issue
            for issue in issues
            if any(term in issue["fields"]["summary"].lower() for term in terms)
        ]
    return issues


async def jira_search(request: Request, ns: str = Depends(jira_ns)) -> dict[str, Any]:
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/jira/search")
    params = request.query_params
    matched = _jql_slice(params.get("jql", ""))
    size = max(1, min(_int_param(params.get("maxResults"), 50), 100))
    start = (
        _int_param(params.get("nextPageToken"), 0) if "nextPageToken" in params else 0
    )
    start = _int_param(params.get("startAt"), start)
    window = matched[start : start + size]
    if "/rest/api/3" in request.url.path:
        body: dict[str, Any] = {
            "issues": window,
            "isLast": start + size >= len(matched),
        }
        if start + size < len(matched):
            body["nextPageToken"] = str(start + size)
        return body
    return {
        "startAt": start,
        "maxResults": size,
        "total": len(matched),
        "issues": window,
    }


async def jira_issue(key: str, request: Request, ns: str = Depends(jira_ns)) -> Any:
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/jira/issue")
    for issue in JIRA_ISSUES:
        if issue["key"] == key:
            return issue
    raise HTTPException(status_code=404, detail=JIRA_NOT_FOUND)


async def jira_myself(request: Request, ns: str = Depends(jira_ns)) -> dict[str, Any]:
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/jira/myself")
    return {
        "accountId": "5b10ac8d82e05b22cc7d4ef5",  # pragma: allowlist secret
        "displayName": "e2e Jira user",
        "name": "e2e",
        "emailAddress": "e2e@example.invalid",
        "active": True,
    }


async def jira_projects(request: Request, ns: str = Depends(jira_ns)) -> Any:
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/jira/projects")
    return JIRA_PROJECTS


async def jira_project_search(
    request: Request, ns: str = Depends(jira_ns)
) -> dict[str, Any]:
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/jira/projects")
    return {
        "startAt": 0,
        "maxResults": 50,
        "total": len(JIRA_PROJECTS),
        "values": JIRA_PROJECTS,
        "isLast": True,
    }


async def jira_security_levels(
    project_key: str, request: Request, ns: str = Depends(jira_ns)
) -> dict[str, Any]:
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/jira/securitylevel")
    LOG.debug("jira: returning security levels for project=%s", project_key)
    return {
        "levels": [
            {
                "id": "10000",
                "name": "Internal",
                "description": "Restricted to team members",
            },
            {
                "id": "10001",
                "name": "Confidential",
                "description": "Restricted security issue",
            },
        ]
    }


async def jira_create_issue(request: Request, ns: str = Depends(jira_ns)) -> Any:
    raw_body = await request.body()
    _record(ns, request.url.path, request, payload=raw_body)
    _apply_fail(ns, "/jira/create-issue")
    try:
        payload = json.loads(raw_body)
    except ValueError:
        raise HTTPException(
            status_code=400, detail={"errorMessages": ["bad JSON"]}
        ) from None
    fields = payload.get("fields") if isinstance(payload, dict) else None
    if not isinstance(fields, dict):
        raise HTTPException(
            status_code=400, detail={"errorMessages": ["fields is required"]}
        )
    project = (fields.get("project") or {}).get("key", "")
    if project not in ({p["key"] for p in JIRA_PROJECTS} | {"PROJ"}):
        raise HTTPException(
            status_code=400,
            detail={"errorMessages": [f"project is required (got {project!r})"]},
        )
    if not (fields.get("summary") or "").strip():
        raise HTTPException(
            status_code=400, detail={"errorMessages": ["summary is required"]}
        )
    description = fields.get("description")
    if not isinstance(description, str | dict):
        raise HTTPException(
            status_code=400,
            detail={"errorMessages": ["description must be a string or ADF document"]},
        )
    if not (fields.get("issuetype") or {}).get("name"):
        raise HTTPException(
            status_code=400, detail={"errorMessages": ["issuetype is required"]}
        )
    _reserve(ns, "jira:issues", 1)
    state = (_NAMESPACES.get(ns) if ns else None) or {}
    number = 9001 + int((state.get("objects") or {}).get("jira:issues", 1)) - 1
    key = f"{project}-{number}"
    self_url = f"{request.url.scheme}://{request.url.netloc}{request.url.path}/{key}"
    LOG.info("jira: created %s from a %s body", key, type(description).__name__)
    return PlainTextResponse(
        json.dumps({"id": str(number), "key": key, "self": self_url}),
        status_code=201,
        media_type="application/json",
    )


def _parse_multipart_files(
    content_type: str, body: bytes
) -> list[dict[str, Any]] | None:
    """Parse multipart/form-data ``file`` parts into filename/size/sha256 metadata."""
    if not content_type or "\r" in content_type or "\n" in content_type:
        return None
    msg = BytesParser(policy=EMAIL_HTTP_POLICY).parsebytes(
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode(
            "latin-1", "replace"
        )
        + body
    )
    if msg.get_content_type() != "multipart/form-data" or not msg.is_multipart():
        return None
    boundary = msg.get_boundary()
    if not boundary or f"--{boundary}--".encode("utf-8", "surrogateescape") not in body:
        return None
    uploaded: list[dict[str, Any]] = []
    for part in msg.iter_parts():
        if part.get_content_disposition() != "form-data":
            continue
        if part.get_param("name", header="content-disposition") != "file":
            continue
        filename = part.get_filename()
        if not filename:
            continue
        raw = part.get_payload(decode=True)
        data = raw if isinstance(raw, bytes) else b""
        mime_type = (
            part.get_content_type()
            if "content-type" in part
            else "application/octet-stream"
        )
        uploaded.append(
            {
                "filename": filename,
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "mimeType": mime_type,
            }
        )
    return uploaded or None


async def jira_issue_attachments(
    key: str, request: Request, ns: str = Depends(jira_ns)
) -> Any:
    body = await request.body()
    if len(body) > MAX_ATTACHMENT_BODY_BYTES:
        _record(ns, request.url.path, request, extra={"issue_key": key})
        raise HTTPException(
            status_code=413,
            detail={"errorMessages": ["attachment payload too large"]},
        )
    files = _parse_multipart_files(request.headers.get("content-type", ""), body)
    extra: dict[str, Any] = {"issue_key": key}
    if files is not None:
        extra["files"] = files
    _record(ns, request.url.path, request, extra=extra)
    await _apply_fail_async(ns, "/jira/issue-attachments")
    if request.headers.get("x-atlassian-token") != "no-check":
        LOG.debug(
            "jira: rejected attachment upload to %s (missing X-Atlassian-Token)", key
        )
        raise HTTPException(
            status_code=403,
            detail={"errorMessages": ["XSRF check failed"]},
        )
    if not JIRA_KEY_PATTERN.fullmatch(key) or key == "DEMO-0000":
        raise HTTPException(status_code=404, detail=JIRA_NOT_FOUND)
    if not files:
        raise HTTPException(
            status_code=400,
            detail={"errorMessages": ["multipart 'file' upload is required"]},
        )
    state = (_NAMESPACES.get(ns) if ns else None) or {}
    before = int((state.get("objects") or {}).get("jira:attachments", 0))
    _reserve(ns, "jira:attachments", len(files))
    created = [
        {
            "id": str(10001 + before + idx),
            "filename": item["filename"],
            "size": item["size"],
            "mimeType": item["mimeType"],
        }
        for idx, item in enumerate(files)
    ]
    LOG.info(
        "jira: attached %d file(s) (%d bytes) to %s",
        len(files),
        sum(item["size"] for item in files),
        key,
    )
    return created


async def jira_tenant_info(ns: str | None = Depends(path_ns)) -> dict[str, Any]:
    _record(ns, "/_edge/tenant_info")
    _apply_fail(ns, "/jira/tenant-info")
    return {
        "cloudId": "e2e-0000-0000-0000-000000000000",
        "baseUrl": "https://e2e.atlassian.net",
        "productType": "jira",
    }


jira = APIRouter(tags=["mount:jira-basic-pat"])
jira.get("/_edge/tenant_info")(jira_tenant_info)
for _version, _search in (("2", "/search"), ("3", "/search/jql")):
    _v = APIRouter(prefix=f"/rest/api/{_version}")
    _v.get(_search)(jira_search)
    _v.get("/issue/{key}")(jira_issue)
    _v.post("/issue")(jira_create_issue)
    _v.post("/issue/{key}/attachments")(jira_issue_attachments)
    _v.get("/myself")(jira_myself)
    _v.get("/project/search")(jira_project_search)
    _v.get("/project/{project_key}/securitylevel")(jira_security_levels)
    _v.get("/project")(jira_projects)
    jira.include_router(_v)

ATLASSIAN_GATEWAY_PREFIX = "/ex/jira/{cloud_id}"

atlassian_auth = APIRouter(tags=["mount:jira-token-mint"])


@atlassian_auth.post("/oauth/token")
async def atlassian_token(request: Request) -> Any:
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(
            status_code=400, detail={"error": "invalid_request"}
        ) from None
    secret = payload.get("client_secret") if isinstance(payload, dict) else ""
    ns = secret.removeprefix("ATOA-") if isinstance(secret, str) else ""
    if not NS_PATTERN.match(ns) or ns.endswith("-denied"):
        raise HTTPException(
            status_code=401,
            detail={"error": "invalid_client", "error_description": "unauthorized"},
        )
    _record(
        ns,
        request.url.path,
        request,
        extra={
            "grant_type": payload.get("grant_type"),
            "client_id": payload.get("client_id"),
            "client_secret": "<REDACTED>",
            "access_token": "<REDACTED>",
        },
    )
    await _apply_fail_async(ns, "/oauth/token")
    return {
        "access_token": ns,
        "expires_in": 3600,
        "token_type": "Bearer",
        "scope": "read:jira-work write:jira-work",
    }


# ---------------------------------------------------------------------------
# Report Portal (path prefix)
# ---------------------------------------------------------------------------

RP_LAUNCHES: list[dict[str, Any]] = _fixture_json("reportportal", "launches.json")
RP_ITEMS: list[dict[str, Any]] = _fixture_json("reportportal", "items.json")

reportportal = APIRouter(tags=["mount:reportportal"])


def _rp_page(items: list[Any], request: Request) -> dict[str, Any]:
    size = max(1, _int_param(request.query_params.get("page.size"), 50))
    number = max(1, _int_param(request.query_params.get("page.page"), 1))
    window = items[(number - 1) * size : number * size]
    total_pages = max(1, -(-len(items) // size))
    return {
        "content": window,
        "page": {
            "number": number,
            "size": size,
            "totalElements": len(items),
            "totalPages": total_pages,
        },
    }


@reportportal.get("/api/v1/project/{project}")
async def rp_project(
    project: str, request: Request, ns: str = Depends(reportportal_ns)
) -> dict[str, Any]:
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/rp/project")
    return {
        "projectName": project,
        "configuration": _fixture_json("reportportal", "settings.json"),
    }


@reportportal.get("/api/v1/{project}/settings")
async def rp_settings(
    project: str, request: Request, ns: str = Depends(reportportal_ns)
) -> Any:
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/rp/settings")
    return _fixture_json("reportportal", "settings.json")


@reportportal.get("/api/v1/{project}/launch")
async def rp_launches(
    project: str, request: Request, ns: str = Depends(reportportal_ns)
) -> dict[str, Any]:
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/rp/launch")
    needle = request.query_params.get("filter.cnt.description", "")
    launches = (
        [launch for launch in RP_LAUNCHES if needle in launch.get("description", "")]
        if needle
        else list(RP_LAUNCHES)
    )
    return _rp_page(launches, request)


@reportportal.post("/api/v1/{project}/launch")
async def rp_create_launch(
    project: str, request: Request, ns: str = Depends(reportportal_ns)
) -> Any:
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/rp/launch")
    _reserve(ns, "rp:launches", 1)
    return PlainTextResponse(
        json.dumps({"id": 42, "number": len(RP_LAUNCHES) + 1, "status": "IN_PROGRESS"}),
        status_code=201,
        media_type="application/json",
    )


@reportportal.get("/api/v1/{project}/item")
async def rp_items(
    project: str, request: Request, ns: str = Depends(reportportal_ns)
) -> dict[str, Any]:
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/rp/item")
    launch_id = request.query_params.get("filter.eq.launchId")
    status = request.query_params.get("filter.eq.status", "")
    item_type = request.query_params.get("filter.eq.type", "")
    items = [
        item
        for item in RP_ITEMS
        if (launch_id is None or str(item["launchId"]) == str(launch_id))
        and (not status or item["status"] == status)
        and (not item_type or item.get("type") == item_type)
    ]
    return _rp_page(items, request)


@reportportal.post("/api/v1/{project}/item")
async def rp_create_item(
    project: str, request: Request, ns: str = Depends(reportportal_ns)
) -> Any:
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/rp/item")
    _reserve(ns, "rp:items", 1)
    return PlainTextResponse(
        json.dumps({"id": 3000 + len(RP_ITEMS) + 1, "status": "FAILED"}),
        status_code=201,
        media_type="application/json",
    )


@reportportal.put("/api/v1/{project}/item")
async def rp_update_items(
    project: str, request: Request, ns: str = Depends(reportportal_ns)
) -> Any:
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/rp/item-batch")
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail={"message": "bad JSON"}) from None
    issues = payload.get("issues") if isinstance(payload, dict) else None
    if not isinstance(issues, list) or not issues:
        raise HTTPException(status_code=400, detail={"message": "issues[] is required"})
    try:
        _reserve(ns, "rp:item_updates", len(issues))
    except HTTPException:
        raise HTTPException(
            status_code=400, detail={"message": "namespace write cap reached"}
        ) from None
    LOG.info("rp: batch update of %d item(s)", len(issues))
    return {"message": f"Updated {len(issues)} item(s)"}


# ---------------------------------------------------------------------------
# Datadog (two host mounts, three routes)
# ---------------------------------------------------------------------------

datadog_series = APIRouter(tags=["mount:datadog-series"])
datadog_events = APIRouter(tags=["mount:datadog-events"])


@datadog_series.post("/api/v2/series")
async def dd_series(request: Request, ns: str = Depends(datadog_ns)) -> Response:
    _record(ns, "/api/v2/series", request, await request.body())
    _apply_fail(ns, "/dd/series")
    return Response(
        status_code=202, content=b'{"errors": []}', media_type="application/json"
    )


@datadog_series.get("/api/v1/validate")
async def dd_validate(request: Request, ns: str = Depends(datadog_ns)) -> Any:
    _record(ns, "/api/v1/validate", request)
    _apply_fail(ns, "/dd/validate")
    return {"valid": True}


@datadog_events.post("/api/v2/events")
async def dd_events(request: Request, ns: str = Depends(datadog_ns)) -> Response:
    _record(ns, "/api/v2/events", request, await request.body())
    _apply_fail(ns, "/dd/events")
    return Response(
        status_code=202, content=b'{"status": "ok"}', media_type="application/json"
    )


# ---------------------------------------------------------------------------
# GitHub (opt-in host mount, enabled only via --with-github)
# ---------------------------------------------------------------------------

GITHUB_REPO = "acme-org/demo-repo"
GITHUB_READONLY_REPO = "acme-org/readonly-repo"
GITHUB_SEEDED_REPOS = frozenset({GITHUB_REPO, GITHUB_READONLY_REPO})
GITHUB_RELEASE_REPOS = frozenset({GITHUB_REPO, "myk-org/rootcoz"})
GITHUB_ISSUES: list[dict[str, Any]] = _fixture_json("github", "issues.json")
GITHUB_CONTENTS = FIXTURES / "github" / "contents"
# Derived from fixture JSON so wiring code never contains a bare host literal.
GITHUB_HTML_BASE = GITHUB_ISSUES[0]["html_url"].rsplit("/issues/", 1)[0]
GITHUB_ORIGIN = GITHUB_HTML_BASE.rsplit("/", 2)[0]
GITHUB_BASE_SHA = "1111111111111111111111111111111111111111"
GITHUB_BASE_TREE_SHA = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
GITHUB_SAMPLE_DIFF = (
    "diff --git a/app.py b/app.py\n"
    "index 1111111..2222222 100644\n"
    "--- a/app.py\n"
    "+++ b/app.py\n"
    "@@ -1,4 +1,5 @@\n"
    " def get_cluster_version(raw: str) -> str:\n"
    "-    return raw\n"
    "+    # Strip pre-release suffix before parsing version\n"
    "+    return raw.split('-', 1)[0]\n"
)

_GITHUB_OAUTH_CODES: dict[str, dict[str, Any]] = {}
_GITHUB_OAUTH_TOKENS: dict[str, dict[str, Any]] = {}

github = APIRouter(tags=["mount:github"])


def _github_repo(owner: str, repo: str) -> None:
    if f"{owner}/{repo}" != GITHUB_REPO:
        raise HTTPException(status_code=404, detail="Not Found")


def _github_repo_info(owner: str, repo: str, ns: str | None) -> dict[str, Any]:
    full_name = f"{owner}/{repo}"
    if full_name == GITHUB_REPO:
        return {
            "full_name": full_name,
            "default_branch": "main",
            "permissions": {"push": True, "pull": True},
        }
    if full_name == GITHUB_READONLY_REPO:
        return {
            "full_name": full_name,
            "default_branch": "main",
            "permissions": {"push": False, "pull": True},
        }
    state = _touch_ns(ns)
    forks = (state["objects"].get("github:forks") or {}) if state else {}
    if full_name in forks:
        return forks[full_name]
    raise HTTPException(status_code=404, detail="Not Found")


def _github_repo_refs(ns: str | None, full_name: str) -> dict[str, str]:
    if ns is None:
        raise HTTPException(status_code=404, detail="Not Found")
    state = _ensure_ns(ns)
    by_repo: dict[str, dict[str, str]] = state["objects"].setdefault("github:refs", {})
    return by_repo.setdefault(full_name, {"main": GITHUB_BASE_SHA})


def _github_repo_commits(ns: str | None, full_name: str) -> dict[str, dict[str, Any]]:
    if ns is None:
        raise HTTPException(status_code=404, detail="Not Found")
    state = _ensure_ns(ns)
    by_repo: dict[str, dict[str, dict[str, Any]]] = state["objects"].setdefault(
        "github:commits_by_repo", {}
    )
    return by_repo.setdefault(
        full_name,
        {
            GITHUB_BASE_SHA: {
                "sha": GITHUB_BASE_SHA,
                "tree": {"sha": GITHUB_BASE_TREE_SHA},
            }
        },
    )


def _github_issue(number: int) -> dict[str, Any]:
    for issue in GITHUB_ISSUES:
        if issue["number"] == number:
            return issue
    raise HTTPException(status_code=404, detail="Not Found")


def _github_oauth_user(request: Request) -> dict[str, Any] | None:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() in ("bearer", "token") and token in _GITHUB_OAUTH_TOKENS:
        return _GITHUB_OAUTH_TOKENS[token]
    return None


@github.get("/user")
async def github_user(request: Request) -> Any:
    oauth_meta = _github_oauth_user(request)
    if oauth_meta is not None:
        u = OIDC_USERS[oauth_meta["user"]]
        uid = 1001 + list(OIDC_USERS).index(oauth_meta["user"])
        return {
            "login": u["preferred_username"],
            "id": uid,
            "type": "User",
            "email": u["email"],
        }
    ns = _mount_ns(request, "github")
    _record(ns, "/user", request)
    _apply_fail(ns, "/github/user")
    return {"login": f"e2e-{ns}", "id": 1, "type": "User"}


@github.get("/user/emails")
async def github_user_emails(request: Request) -> list[dict[str, Any]]:
    oauth_meta = _github_oauth_user(request)
    if oauth_meta is not None:
        u = OIDC_USERS[oauth_meta["user"]]
        if u["email_verified"]:
            return [
                {"email": u["email"], "primary": True, "verified": True},
                {
                    "email": "unverified@example.test",
                    "primary": False,
                    "verified": False,
                },
            ]
        return [{"email": u["email"], "primary": True, "verified": False}]
    ns = _mount_ns(request, "github")
    _record(ns, "/user/emails", request)
    _apply_fail(ns, "/github/user-emails")
    return [
        {"email": "alice@example.test", "primary": True, "verified": True},
        {"email": "unverified@example.test", "primary": False, "verified": False},
    ]


@github.get("/search/issues")
async def github_search(request: Request, ns: str = Depends(github_ns)) -> Response:
    _record(ns, "/search/issues", request)
    _apply_fail(ns, "/github/search")
    rl_fault = _consume_fail(ns, "/github/search-ratelimit")
    remaining = "0" if rl_fault is not None else "29"
    reset_epoch = str(int(time.time()) + (60 if rl_fault is not None else 3600))
    query = request.query_params.get("q", "").lower()
    per_page = _int_param(request.query_params.get("per_page"), 30)
    items = [
        issue
        for issue in GITHUB_ISSUES
        if not query or any(word in issue["title"].lower() for word in query.split())
    ]
    payload = {
        "total_count": len(items),
        "incomplete_results": False,
        "items": items[:per_page],
    }
    return Response(
        content=json.dumps(payload),
        status_code=200,
        media_type="application/json",
        headers={
            "X-RateLimit-Limit": "30",
            "X-RateLimit-Remaining": remaining,
            "X-RateLimit-Reset": reset_epoch,
            "X-RateLimit-Resource": "search",
        },
    )


@github.post("/repos/{owner}/{repo}/issues")
async def github_create_issue(
    owner: str, repo: str, request: Request, ns: str = Depends(github_ns)
) -> Any:
    _github_repo(owner, repo)
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/github/issue-create")
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="bad JSON") from None
    title = (payload.get("title") or "").strip() if isinstance(payload, dict) else ""
    if not title:
        raise HTTPException(status_code=422, detail="title is required")
    _reserve(ns, "github:issues", 1)
    state = (_NAMESPACES.get(ns) if ns else None) or {}
    number = 9001 + int((state.get("objects") or {}).get("github:issues", 1)) - 1
    LOG.info("github: created %s/%s#%d", owner, repo, number)
    return PlainTextResponse(
        json.dumps(
            {
                "number": number,
                "title": title,
                "state": "open",
                "html_url": f"{GITHUB_HTML_BASE}/issues/{number}",
            }
        ),
        status_code=201,
        media_type="application/json",
    )


@github.get("/repos/{owner}/{repo}/issues/{number}")
async def github_get_issue(
    owner: str, repo: str, number: int, request: Request, ns: str = Depends(github_ns)
) -> Any:
    _github_repo(owner, repo)
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/github/issue")
    return _github_issue(number)


@github.get("/repos/{owner}/{repo}")
async def github_get_repo(
    owner: str, repo: str, request: Request, ns: str = Depends(github_ns)
) -> Any:
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/github/repo")
    return _github_repo_info(owner, repo, ns)


@github.get("/repos/{owner}/{repo}/pulls")
async def github_list_pulls(
    owner: str, repo: str, request: Request, ns: str = Depends(github_ns)
) -> Any:
    info = _github_repo_info(owner, repo, ns)
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/github/pulls")
    full_name = info["full_name"]
    state = _touch_ns(ns)
    created = (
        list(
            reversed(
                (state["objects"].get("github:pulls_by_repo") or {}).get(full_name, [])
            )
        )
        if state
        else []
    )
    seeded = [
        {
            "number": 42,
            "state": "open",
            "draft": False,
            "title": "Seeded sample pull request",
            "html_url": f"{GITHUB_ORIGIN}/{full_name}/pull/42",
        }
    ]
    items = [*created, *seeded]
    pr_state = (request.query_params.get("state") or "open").strip().lower()
    if pr_state != "all":
        items = [item for item in items if item.get("state") == pr_state]
    per_page = max(0, _int_param(request.query_params.get("per_page"), 30))
    return items[:per_page]


@github.post("/repos/{owner}/{repo}/pulls")
async def github_create_pull(
    owner: str, repo: str, request: Request, ns: str = Depends(github_ns)
) -> Any:
    info = _github_repo_info(owner, repo, ns)
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/github/pull-create")
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="bad JSON") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="bad JSON")
    title = str(payload.get("title") or "").strip()
    head = str(payload.get("head") or "").strip()
    base = str(payload.get("base") or "").strip()
    if not title or not head or not base:
        raise HTTPException(
            status_code=422, detail="title, head, and base are required"
        )
    full_name = info["full_name"]
    state = _ensure_ns(ns)
    _reserve(ns, "github:pulls", 1)
    by_repo: dict[str, list[dict[str, Any]]] = state["objects"].setdefault(
        "github:pulls_by_repo", {}
    )
    repo_pulls = by_repo.setdefault(full_name, [])
    number = 100 + len(repo_pulls) + 1
    pr_obj = {
        "number": number,
        "title": title,
        "body": str(payload.get("body") or ""),
        "state": "open",
        "draft": bool(payload.get("draft", False)),
        "head": {"ref": head},
        "base": {"ref": base},
        "html_url": f"{GITHUB_ORIGIN}/{full_name}/pull/{number}",
    }
    repo_pulls.append(pr_obj)
    LOG.info(
        "github: created PR %s#%d (head=%s -> base=%s)", full_name, number, head, base
    )
    return JSONResponse(status_code=201, content=pr_obj)


@github.post("/repos/{owner}/{repo}/forks")
async def github_create_fork(
    owner: str, repo: str, request: Request, ns: str = Depends(github_ns)
) -> Any:
    info = _github_repo_info(owner, repo, ns)
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/github/forks")
    login = f"e2e-{ns}"
    fork_full_name = f"{login}/{repo}"
    state = _ensure_ns(ns)
    forks: dict[str, dict[str, Any]] = state["objects"].setdefault("github:forks", {})
    fork_obj = {
        "full_name": fork_full_name,
        "default_branch": info["default_branch"],
        "permissions": {"push": True, "pull": True},
        "parent": {"full_name": info["full_name"]},
    }
    forks[fork_full_name] = fork_obj
    _github_repo_refs(ns, fork_full_name)
    _github_repo_commits(ns, fork_full_name)
    return JSONResponse(status_code=201, content=fork_obj)


@github.post("/repos/{owner}/{repo}/merge-upstream")
async def github_merge_upstream(
    owner: str, repo: str, request: Request, ns: str = Depends(github_ns)
) -> Any:
    _github_repo_info(owner, repo, ns)
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/github/merge-upstream")
    return {
        "message": "Successfully fetched and fast-forwarded from upstream.",
        "merge_type": "fast-forward",
    }


@github.get("/repos/{owner}/{repo}/git/ref/heads/{branch:path}")
async def github_get_git_ref(
    owner: str, repo: str, branch: str, request: Request, ns: str = Depends(github_ns)
) -> Any:
    info = _github_repo_info(owner, repo, ns)
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/github/git-ref")
    refs = _github_repo_refs(ns, info["full_name"])
    sha = refs.get(branch)
    if not sha:
        raise HTTPException(status_code=404, detail="Not Found")
    return {"ref": f"refs/heads/{branch}", "object": {"sha": sha, "type": "commit"}}


@github.get("/repos/{owner}/{repo}/git/commits/{sha}")
async def github_get_git_commit(
    owner: str, repo: str, sha: str, request: Request, ns: str = Depends(github_ns)
) -> Any:
    info = _github_repo_info(owner, repo, ns)
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/github/git-commits")
    commits = _github_repo_commits(ns, info["full_name"])
    commit = commits.get(sha)
    if commit is None:
        raise HTTPException(status_code=404, detail="Not Found")
    return commit


@github.get("/repos/{owner}/{repo}/git/trees/{tree_sha:path}")
async def github_get_git_tree(
    owner: str,
    repo: str,
    tree_sha: str,
    request: Request,
    ns: str = Depends(github_ns),
) -> Any:
    _github_repo_info(owner, repo, ns)
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/github/git-trees")
    root = GITHUB_CONTENTS.resolve()
    entries: list[dict[str, Any]] = []
    for item in sorted(root.rglob("*")):
        rel = item.relative_to(root).as_posix()
        if item.is_file():
            mode = "100755" if os.access(item, os.X_OK) else "100644"
            entries.append(
                {
                    "path": rel,
                    "mode": mode,
                    "type": "blob",
                    "sha": hashlib.sha1(item.read_bytes()).hexdigest(),
                }
            )
    return {"sha": tree_sha, "tree": entries, "truncated": False}


@github.post("/repos/{owner}/{repo}/git/trees")
async def github_create_git_tree(
    owner: str, repo: str, request: Request, ns: str = Depends(github_ns)
) -> Any:
    info = _github_repo_info(owner, repo, ns)
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/github/git-trees")
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="bad JSON") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("tree"), list):
        raise HTTPException(status_code=422, detail="tree list is required")
    _reserve(ns, "github:trees", 1)
    tree_sha = hashlib.sha1(
        f"{ns}:{info['full_name']}:{json.dumps(payload, sort_keys=True)}".encode()
    ).hexdigest()
    return JSONResponse(
        status_code=201,
        content={"sha": tree_sha, "tree": payload["tree"]},
    )


@github.post("/repos/{owner}/{repo}/git/commits")
async def github_create_git_commit(
    owner: str, repo: str, request: Request, ns: str = Depends(github_ns)
) -> Any:
    info = _github_repo_info(owner, repo, ns)
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/github/git-commits")
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="bad JSON") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="bad JSON")
    message = str(payload.get("message") or "").strip()
    tree_sha = str(payload.get("tree") or "").strip()
    parents = payload.get("parents")
    if not message or not tree_sha or not isinstance(parents, list):
        raise HTTPException(
            status_code=422, detail="message, tree, and parents are required"
        )
    _reserve(ns, "github:commits", 1)
    commit_sha = hashlib.sha1(
        f"{ns}:{info['full_name']}:{tree_sha}:{message}:{time.time_ns()}".encode()
    ).hexdigest()
    commit_obj = {
        "sha": commit_sha,
        "message": message,
        "tree": {"sha": tree_sha},
        "parents": [{"sha": p} for p in parents],
    }
    _github_repo_commits(ns, info["full_name"])[commit_sha] = commit_obj
    return JSONResponse(status_code=201, content=commit_obj)


@github.post("/repos/{owner}/{repo}/git/refs")
async def github_create_git_ref(
    owner: str, repo: str, request: Request, ns: str = Depends(github_ns)
) -> Any:
    info = _github_repo_info(owner, repo, ns)
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/github/git-refs")
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="bad JSON") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="bad JSON")
    ref = str(payload.get("ref") or "").strip()
    sha = str(payload.get("sha") or "").strip()
    if not ref.startswith("refs/heads/") or not sha:
        raise HTTPException(status_code=422, detail="ref and sha are required")
    branch = ref.removeprefix("refs/heads/")
    refs = _github_repo_refs(ns, info["full_name"])
    if branch in refs:
        raise HTTPException(status_code=422, detail="Reference already exists")
    refs[branch] = sha
    return JSONResponse(
        status_code=201,
        content={"ref": ref, "object": {"sha": sha, "type": "commit"}},
    )


@github.get("/repos/{owner}/{repo}/pulls/{number}")
async def github_get_pull(
    owner: str, repo: str, number: int, request: Request, ns: str = Depends(github_ns)
) -> Any:
    info = _github_repo_info(owner, repo, ns)
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/github/pull")
    if (
        "application/vnd.github.v3.diff"
        in (request.headers.get("accept") or "").lower()
    ):
        return PlainTextResponse(
            GITHUB_SAMPLE_DIFF, media_type="text/plain; charset=utf-8"
        )
    return {
        "number": number,
        "state": "open",
        "merged": False,
        "title": "e2e pull request",
        "html_url": f"{GITHUB_ORIGIN}/{info['full_name']}/pull/{number}",
    }


@github.get("/repos/{owner}/{repo}/contents/{path:path}")
async def github_contents(
    owner: str, repo: str, path: str, request: Request, ns: str = Depends(github_ns)
) -> Any:
    _github_repo_info(owner, repo, ns)
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/github/contents")
    root = GITHUB_CONTENTS.resolve()
    target = (root / path).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise HTTPException(status_code=404, detail="Not Found")
    accept = (request.headers.get("accept") or "").lower()
    if "application/vnd.github+json" in accept and ".raw" not in accept:
        raw_bytes = target.read_bytes()
        return {
            "type": "file",
            "path": path,
            "size": len(raw_bytes),
            "encoding": "base64",
            "content": base64.b64encode(raw_bytes).decode("ascii"),
        }
    return PlainTextResponse(
        target.read_text(encoding="utf-8"), media_type="text/plain; charset=utf-8"
    )


def _github_optional_ns(request: Request) -> str | None:
    if request.headers.get("authorization"):
        return _mount_ns(request, "github")
    qp = request.query_params.get(PATH_NS_PARAM, "")
    return qp if NS_PATTERN.match(qp) else None


@github.get("/repos/{owner}/{repo}/releases/latest")
async def github_releases_latest(owner: str, repo: str, request: Request) -> Any:
    ns = _github_optional_ns(request)
    if f"{owner}/{repo}" not in GITHUB_RELEASE_REPOS:
        raise HTTPException(status_code=404, detail="Not Found")
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/github/releases")
    releases = _fixture_json("github", "releases.json")
    return releases[0]


@github.get("/repos/{owner}/{repo}/releases")
async def github_releases(owner: str, repo: str, request: Request) -> Any:
    ns = _github_optional_ns(request)
    if f"{owner}/{repo}" not in GITHUB_RELEASE_REPOS:
        raise HTTPException(status_code=404, detail="Not Found")
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/github/releases")
    return _fixture_json("github", "releases.json")


# ---------------------------------------------------------------------------
# Sidecar fault & streaming stub (path prefix)
# ---------------------------------------------------------------------------

sidecar = APIRouter(tags=["mount:sidecar-fault"])


def _sidecar_subscribers(
    ns: str,
) -> dict[str, list[asyncio.Queue[dict[str, Any] | None]]]:
    state = _NAMESPACES.get(ns)
    if state is None:
        return {}
    return state["objects"].setdefault("sidecar:subscribers", {})


def _sidecar_sessions(ns: str) -> dict[str, dict[str, Any]]:
    state = _NAMESPACES.get(ns)
    if state is None:
        return {}
    return state["objects"].setdefault("sidecar:sessions", {})


def _require_sidecar_session(ns: str, session_id: str) -> dict[str, Any]:
    _existing(ns)
    session = _sidecar_sessions(ns).get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"unknown session: {session_id}")
    return session


def _default_recording_enabled() -> bool:
    return os.environ.get("RECORD_TRANSCRIPTS", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _sidecar_publish(ns: str, session_id: str, event: dict[str, Any] | None) -> None:
    queues = _sidecar_subscribers(ns).get(session_id) or ()
    for q in list(queues):
        q.put_nowait(event)


async def _sidecar_answer(
    ns: str,
    route: str,
    request: Request,
    *,
    abort_event: asyncio.Event | None = None,
    on_turn_start: Callable[[], None] | None = None,
) -> Any:
    state = _existing(ns)
    _record(ns, f"sidecar:{route}", request)
    consumed = _consume_fail(ns, route)
    if consumed is None:
        pending = (state.get("sequences") or {}).get(route)
        if pending:
            LOG.info("namespace %s: sidecar %s answers sequence body", ns, route)
            return PlainTextResponse(
                pending.pop(0), status_code=200, media_type="text/plain"
            )
        return None
    mode, detail, opts = consumed
    status = int(mode) if str(mode).isdigit() else 500
    if status == 200 and on_turn_start is not None:
        on_turn_start()
    delay = float(opts.get("delay_seconds") or 0.0)
    if delay > 0:
        LOG.info(
            "namespace %s: delaying sidecar %s by %.2fs before %s",
            ns,
            route,
            delay,
            mode,
        )
        if abort_event is not None:
            try:
                await asyncio.wait_for(abort_event.wait(), timeout=delay)
            except TimeoutError:
                pass
        else:
            await asyncio.sleep(delay)
    if status == 200:
        return None
    headers: dict[str, str] | None = None
    if opts.get("location"):
        headers = {"Location": str(opts["location"])}
    elif status in {301, 302, 303, 307, 308}:
        headers = {"Location": DEFAULT_REDIRECT_LOCATION}
    LOG.info("namespace %s: sidecar %s answers %s", ns, route, status)
    return PlainTextResponse(
        detail,
        status_code=status,
        media_type="text/plain",
        headers=headers,
    )


@sidecar.get("/{ns}/health")
async def sidecar_health(ns: str, request: Request) -> dict[str, Any]:
    _check_ns(ns)
    _record(ns, "sidecar:/sidecar/health", request)
    _apply_fail(ns, "/sidecar/health", "health")
    return {"status": "ok", "sessions": len(_sidecar_sessions(ns))}


@sidecar.get("/{ns}/models")
async def sidecar_models(ns: str) -> Any:
    _check_ns(ns)
    return _fixture_json("sidecar", "models.json")


@sidecar.post("/{ns}/models/refresh")
async def sidecar_models_refresh(ns: str, request: Request) -> Any:
    _check_ns(ns)
    _record(ns, "sidecar:/sidecar/models-refresh", request)
    _apply_fail(ns, "/sidecar/models-refresh", "models-refresh")
    return _fixture_json("sidecar", "models.json")


@sidecar.get("/{ns}/models/{provider}/status")
async def sidecar_provider_status(
    ns: str, provider: str, request: Request
) -> dict[str, Any]:
    _check_ns(ns)
    _record(ns, "sidecar:/sidecar/provider-status", request)
    _apply_fail(ns, "/sidecar/provider-status", "provider-status")
    providers = _fixture_json("sidecar", "providers.json")["providers"]
    entry = next((p for p in providers if p.get("provider") == provider), None)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"unknown provider: {provider}")
    models = _fixture_json("sidecar", "models.json")["models"]
    count = sum(1 for m in models if m.get("provider") == provider)
    return {
        "provider": provider,
        "registered": True,
        "supportsSessionApiKey": bool(entry.get("supportsSessionApiKey", False)),
        "modelCount": count,
        "authStatus": {"configured": True},
        "authCheck": {"type": "api_key"},
    }


@sidecar.get("/{ns}/providers")
async def sidecar_providers(ns: str) -> Any:
    _check_ns(ns)
    return _fixture_json("sidecar", "providers.json")


@sidecar.post("/{ns}/models/for-api-key")
async def sidecar_models_for_api_key(ns: str, request: Request) -> Any:
    answer = await _sidecar_answer(ns, "models-for-api-key", request)
    if answer is not None:
        return answer
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="body must be JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    provider = str(body.get("provider") or "").strip()
    api_key = str(body.get("api_key") or "").strip()
    if not provider:
        raise HTTPException(status_code=400, detail="provider is required")
    if not api_key:
        raise HTTPException(status_code=400, detail="api_key is required")
    providers = _fixture_json("sidecar", "providers.json")["providers"]
    entry = next((p for p in providers if p.get("provider") == provider), None)
    if entry is None or not entry.get("supportsSessionApiKey", False):
        raise HTTPException(
            status_code=400,
            detail=f"Provider {provider!r} does not support session API keys",
        )
    models = [
        {
            "id": m["id"],
            "name": m.get("name") or m["id"],
            "provider": provider,
            "source": "listing",
        }
        for m in _fixture_json("sidecar", "models.json")["models"]
        if m.get("provider") == provider
    ]
    LOG.info(
        "namespace %s: sidecar key-scoped listing answers %d model(s) for provider=%s",
        ns,
        len(models),
        provider,
    )
    return {"models": models, "modelListingSupported": True}


@sidecar.get("/{ns}/transcripts/recording")
async def sidecar_get_recording(ns: str, request: Request) -> dict[str, Any]:
    _check_ns(ns)
    _record(ns, "sidecar:/sidecar/transcripts-recording", request)
    _apply_fail(ns, "/sidecar/transcripts-recording")
    state = _touch_ns(ns) or {}
    rec = (state.get("objects") or {}).get("sidecar:recording")
    if isinstance(rec, dict):
        return dict(rec)
    return {"enabled": _default_recording_enabled(), "source": "env"}


@sidecar.post("/{ns}/transcripts/recording")
async def sidecar_set_recording(ns: str, request: Request) -> dict[str, Any]:
    state = _existing(ns)
    _record(ns, "sidecar:/sidecar/transcripts-recording", request)
    _apply_fail(ns, "/sidecar/transcripts-recording")
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="body must be JSON") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("enabled"), bool):
        raise HTTPException(status_code=400, detail="enabled boolean is required")
    rec = {"enabled": payload["enabled"], "source": "override"}
    state["objects"]["sidecar:recording"] = rec
    LOG.info("namespace %s: sidecar recording set enabled=%s", ns, rec["enabled"])
    return dict(rec)


@sidecar.post("/{ns}/transcripts/recording/reset")
async def sidecar_reset_recording(ns: str, request: Request) -> dict[str, Any]:
    state = _existing(ns)
    _record(ns, "sidecar:/sidecar/transcripts-recording-reset", request)
    _apply_fail(ns, "/sidecar/transcripts-recording-reset")
    state["objects"].pop("sidecar:recording", None)
    rec = {"enabled": _default_recording_enabled(), "source": "env"}
    LOG.info(
        "namespace %s: sidecar recording reset to env default enabled=%s",
        ns,
        rec["enabled"],
    )
    return rec


@sidecar.post("/{ns}/sessions", status_code=201)
async def sidecar_create_session(ns: str, request: Request) -> Any:
    answer = await _sidecar_answer(ns, "sessions", request)
    if answer is not None:
        return answer
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="body must be JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    for field_name in ("provider", "model", "system_prompt"):
        val = body.get(field_name)
        if not isinstance(val, str) or not val.strip():
            raise HTTPException(status_code=400, detail=f"{field_name} is required")
    session_id = f"fault-{uuid.uuid4()}"
    _sidecar_sessions(ns)[session_id] = {
        "turn": 0,
        "provider": body["provider"].strip(),
        "model": body["model"].strip(),
        "messages": [],
        "in_flight": False,
        "turn_abort": None,
    }
    return JSONResponse({"session_id": session_id}, status_code=201)


@sidecar.delete("/{ns}/sessions/{session_id}")
async def sidecar_delete_session(ns: str, session_id: str) -> dict[str, Any]:
    _existing(ns)
    session = _sidecar_sessions(ns).pop(session_id, None)
    existed = session is not None
    if session is not None:
        turn_abort = session.get("turn_abort")
        if isinstance(turn_abort, asyncio.Event):
            turn_abort.set()
        _sidecar_publish(ns, session_id, None)
        _sidecar_subscribers(ns).pop(session_id, None)
    LOG.info(
        "namespace %s: sidecar session deleted session_id=%s existed=%s",
        ns,
        session_id,
        existed,
    )
    return {"deleted": True, "existed": existed}


@sidecar.get("/{ns}/sessions/{session_id}/events")
async def sidecar_session_events(
    ns: str, session_id: str, request: Request
) -> StreamingResponse:
    _require_sidecar_session(ns, session_id)
    _record(ns, "sidecar:/sidecar/events", request)
    _apply_fail(ns, "/sidecar/events", "events")
    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    subs = _sidecar_subscribers(ns).setdefault(session_id, [])
    subs.append(queue)

    async def stream() -> AsyncIterator[str]:
        try:
            init_frame = {"type": "session", "sessionId": session_id}
            yield f"event: session\ndata: {json.dumps(init_frame)}\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if event is None:
                    break
                etype = event.get("type", "message")
                yield f"event: {etype}\ndata: {json.dumps(event)}\n\n"
        finally:
            current = _sidecar_subscribers(ns).get(session_id)
            if current and queue in current:
                current.remove(queue)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@sidecar.post("/{ns}/sessions/{session_id}/abort")
async def sidecar_abort_session(
    ns: str, session_id: str, request: Request
) -> dict[str, Any]:
    session = _require_sidecar_session(ns, session_id)
    _record(ns, "sidecar:/sidecar/abort", request)
    _apply_fail(ns, "/sidecar/abort", "abort")
    turn_abort = session.get("turn_abort")
    if session.get("in_flight") and isinstance(turn_abort, asyncio.Event):
        turn_abort.set()
        LOG.info("namespace %s: sidecar session aborted session_id=%s", ns, session_id)
    else:
        LOG.info(
            "namespace %s: sidecar abort ignored on idle session session_id=%s",
            ns,
            session_id,
        )
    return {"aborted": True, "session_id": session_id}


@sidecar.post("/{ns}/sessions/{session_id}/prompt")
async def sidecar_prompt(ns: str, session_id: str, request: Request) -> Any:
    _existing(ns)
    raw_body = await request.body()
    if not raw_body:
        body: Any = {}
    else:
        try:
            body = json.loads(raw_body)
        except ValueError:
            _record(ns, "sidecar:prompt", request)
            LOG.info(
                "namespace %s: sidecar prompt rejected (invalid JSON) session_id=%s",
                ns,
                session_id,
            )
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
    if (
        not isinstance(body, dict)
        or not isinstance(body.get("message"), str)
        or not body["message"]
    ):
        _record(ns, "sidecar:prompt", request)
        LOG.info(
            "namespace %s: sidecar prompt rejected (missing message) session_id=%s",
            ns,
            session_id,
        )
        return JSONResponse({"error": "message is required"}, status_code=400)

    session = _require_sidecar_session(ns, session_id)
    if session.get("in_flight"):
        _record(ns, "sidecar:prompt", request)
        LOG.info(
            "namespace %s: sidecar prompt rejected (busy) session_id=%s",
            ns,
            session_id,
        )
        return JSONResponse(
            {
                "error": (
                    f"Session {session_id} is busy — concurrent prompts are not supported"
                )
            },
            status_code=409,
        )
    turn_abort = asyncio.Event()
    session["in_flight"] = True
    session["turn_abort"] = turn_abort
    turn_id: int | None = None

    def _start_turn() -> None:
        nonlocal turn_id
        if turn_id is not None:
            return
        session["turn"] += 1
        turn_id = session["turn"]
        _sidecar_publish(ns, session_id, {"type": "turn_start", "turnId": turn_id})

    try:
        answer = await _sidecar_answer(
            ns,
            "prompt",
            request,
            abort_event=turn_abort,
            on_turn_start=_start_turn,
        )
        if answer is not None:
            return answer

        _start_turn()
        assert turn_id is not None
        if turn_abort.is_set():
            _sidecar_publish(
                ns,
                session_id,
                {"type": "turn_end", "turnId": turn_id, "text": "", "aborted": True},
            )
            LOG.info(
                "namespace %s: sidecar prompt aborted session_id=%s turn=%d",
                ns,
                session_id,
                turn_id,
            )
            return {"text": "", "usage": {}, "stop_reason": None}

        text = "OK"
        chunks = [text[:1], text[1:]] if len(text) > 1 else [text]
        for delta in chunks:
            _sidecar_publish(
                ns,
                session_id,
                {"type": "text_delta", "turnId": turn_id, "delta": delta},
            )
        _sidecar_publish(
            ns,
            session_id,
            {"type": "turn_end", "turnId": turn_id, "text": text, "aborted": False},
        )
        return {"text": text, "usage": {}, "stop_reason": "stop"}
    finally:
        if session.get("turn_abort") is turn_abort:
            session["in_flight"] = False
            session["turn_abort"] = None


# ---------------------------------------------------------------------------
# Greenwave / WaiverDB (path prefix)
# ---------------------------------------------------------------------------

GW_ABOUT: dict[str, Any] = _fixture_json("greenwave", "about.json")
GW_CONFIG: dict[str, Any] = _fixture_json("greenwave", "config.json")
GW_WAIVERS: list[dict[str, Any]] = _fixture_json("greenwave", "waivers.json")


class WaiverDBRoute(APIRoute):
    """Answer API errors as WaiverDB does: ``{"message": "<text>"}``, not FastAPI's ``detail``."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def waiverdb_handler(request: Request) -> Response:
            try:
                return await handler(request)
            except HTTPException as exc:
                if "/api/v1.0/" not in request.url.path:
                    raise
                body = exc.detail
                return JSONResponse(
                    body if isinstance(body, dict) else {"message": body},
                    status_code=exc.status_code,
                    headers=exc.headers,
                )

        return waiverdb_handler


greenwave = APIRouter(tags=["mount:greenwave"], route_class=WaiverDBRoute)


@greenwave.get("/api/v1.0/about")
async def gw_about(
    request: Request, ns: str | None = Depends(path_ns)
) -> dict[str, Any]:
    if ns:
        _record(ns, request.url.path, request)
        _apply_fail(ns, "/greenwave/about")
    return dict(GW_ABOUT)


@greenwave.get("/api/v1.0/config")
async def gw_config(
    request: Request, ns: str | None = Depends(path_ns)
) -> dict[str, Any]:
    if ns:
        _record(ns, request.url.path, request)
        _apply_fail(ns, "/greenwave/config")
    return dict(GW_CONFIG)


def _gw_all_waivers(ns: str) -> list[dict[str, Any]]:
    state = _touch_ns(ns)
    created = list(reversed(state["objects"].get("waivers", []))) if state else []
    return created + list(GW_WAIVERS)


def _gw_list_waivers_data(request: Request, ns: str) -> dict[str, Any]:
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/greenwave/waivers-list")
    params = request.query_params
    items = _gw_all_waivers(ns)
    for field in (
        "subject_type",
        "subject_identifier",
        "testcase",
        "product_version",
        "username",
    ):
        needle = params.get(field)
        if needle:
            items = [w for w in items if w.get(field) == needle]
    limit = max(1, min(_int_param(params.get("limit"), 10), 100))
    page = max(1, _int_param(params.get("page"), 1))
    total_pages = (len(items) + limit - 1) // limit if items else 0
    start = (page - 1) * limit
    window = items[start : start + limit]
    base_url = f"{request.url.scheme}://{request.url.netloc}{request.url.path}"
    return {
        "data": window,
        "prev": f"{base_url}?page={page - 1}&limit={limit}" if page > 1 else None,
        "next": f"{base_url}?page={page + 1}&limit={limit}"
        if page < total_pages
        else None,
        "first": f"{base_url}?page=1&limit={limit}",
        "last": f"{base_url}?page={total_pages}&limit={limit}",
    }


def _gw_get_waiver_data(waiver_id: int, request: Request, ns: str) -> dict[str, Any]:
    _record(ns, request.url.path, request)
    _apply_fail(ns, "/greenwave/waivers-get")
    for waiver in _gw_all_waivers(ns):
        if waiver.get("id") == waiver_id:
            return waiver
    raise HTTPException(
        status_code=404, detail={"message": f"No such waiver: {waiver_id}"}
    )


async def _gw_create_waiver_data(
    request: Request, ns: str, *, username: str = "ci-automation"
) -> dict[str, Any]:
    raw_body = await request.body()
    _record(ns, request.url.path, request, raw_body)
    _apply_fail(ns, "/greenwave/waivers-create")
    try:
        payload = json.loads(raw_body)
    except ValueError, UnicodeDecodeError:
        raise HTTPException(
            status_code=400, detail={"message": "Invalid JSON body"}
        ) from None
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=400, detail={"message": "Request body must be a JSON object"}
        )
    for required in (
        "subject_type",
        "subject_identifier",
        "testcase",
        "product_version",
        "comment",
    ):
        val = payload.get(required)
        if not isinstance(val, str) or not val.strip():
            raise HTTPException(
                status_code=400,
                detail={
                    "message": f"Field '{required}' is required and must be a non-empty string"
                },
            )
    if not isinstance(payload.get("waived"), bool):
        raise HTTPException(
            status_code=400,
            detail={"message": "Field 'waived' is required and must be a boolean"},
        )
    state = _ensure_ns(ns)
    _reserve(ns, "greenwave:waivers", 1)
    waivers: list[dict[str, Any]] = state["objects"].setdefault("waivers", [])
    waiver_id = 314000 + len(waivers) + 1
    waiver = {
        "id": waiver_id,
        "subject_type": payload["subject_type"],
        "subject_identifier": payload["subject_identifier"],
        "subject": {
            "type": payload["subject_type"],
            "item": payload["subject_identifier"],
        },
        "testcase": payload["testcase"],
        "username": username,
        "scenario": payload.get("scenario"),
        "proxied_by": None,
        "product_version": payload["product_version"],
        "waived": payload["waived"],
        "comment": payload["comment"],
        "timestamp": "2026-02-07T14:07:13.492045",
    }
    waivers.append(waiver)
    LOG.info(
        "greenwave: created waiver id=%d user=%s subject=%s testcase=%s",
        waiver_id,
        username,
        waiver["subject_identifier"],
        waiver["testcase"],
    )
    return waiver


@greenwave.get("/api/v1.0/waivers/")
async def gw_list_waivers(
    request: Request, ns: str = Depends(greenwave_ns)
) -> dict[str, Any]:
    return _gw_list_waivers_data(request, ns)


@greenwave.get("/api/v1.0/waivers/{waiver_id}")
async def gw_get_waiver(
    waiver_id: int, request: Request, ns: str = Depends(greenwave_ns)
) -> dict[str, Any]:
    return _gw_get_waiver_data(waiver_id, request, ns)


@greenwave.post("/api/v1.0/waivers/")
async def gw_create_waiver(
    request: Request, ns: str = Depends(greenwave_ns)
) -> Response:
    waiver = await _gw_create_waiver_data(request, ns)
    return Response(
        content=json.dumps(waiver),
        status_code=201,
        media_type="application/json",
    )


# ---------------------------------------------------------------------------
# Greenwave / WaiverDB — Real Kerberos SPNEGO Negotiate verification
# ---------------------------------------------------------------------------


def _negotiate_401() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Unauthorized",
        headers={"WWW-Authenticate": "Negotiate"},
    )


def _kerberos_ns(request: Request) -> str:
    qp = request.query_params.get(PATH_NS_PARAM, "")
    if not qp:
        return "e2e-kerberos"
    if NS_PATTERN.match(qp) and not qp.endswith("-denied"):
        return qp
    raise _negotiate_401()


def _verify_spnego(request: Request) -> tuple[str, str | None]:
    """Verify an ``Authorization: Negotiate <b64>`` ticket against the KDC keytab."""
    scheme, _, payload = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "negotiate" or not payload:
        raise _negotiate_401()
    try:
        in_token = base64.b64decode(payload, validate=True)
    except binascii.Error:
        raise _negotiate_401() from None
    try:
        ctx = spnego.server(
            hostname="rootcoz-mock-servers",
            service="HTTP",
            protocol="negotiate",
        )
        out_token = ctx.step(in_token)
    except (spnego.exceptions.SpnegoError, OSError, ValueError) as exc:
        LOG.warning("kerberos: SPNEGO verification failed: %s", exc)
        raise _negotiate_401() from None
    principal = str(ctx.client_principal or "")
    if not ctx.complete or not principal:
        raise _negotiate_401()
    out_b64 = base64.b64encode(out_token).decode("ascii") if out_token else None
    LOG.info("kerberos: verified SPNEGO principal=%s", principal)
    return principal, out_b64


def _spnego_headers(out_b64: str | None) -> dict[str, str]:
    return {"WWW-Authenticate": f"Negotiate {out_b64}"} if out_b64 else {}


@greenwave.get("/kerberos/api/v1.0/about")
async def gw_krb_about(
    request: Request, ns: str | None = Depends(path_ns)
) -> dict[str, Any]:
    if ns:
        _record(ns, request.url.path, request)
        _apply_fail(ns, "/greenwave/about")
    return dict(GW_ABOUT)


@greenwave.get("/kerberos/api/v1.0/config")
async def gw_krb_config(
    request: Request, ns: str | None = Depends(path_ns)
) -> dict[str, Any]:
    if ns:
        _record(ns, request.url.path, request)
        _apply_fail(ns, "/greenwave/config")
    return dict(GW_CONFIG)


@greenwave.get("/kerberos/api/v1.0/waivers/")
async def gw_krb_list_waivers(request: Request) -> Response:
    _, out_b64 = _verify_spnego(request)
    ns = _kerberos_ns(request)
    body = _gw_list_waivers_data(request, ns)
    return Response(
        content=json.dumps(body),
        status_code=200,
        media_type="application/json",
        headers=_spnego_headers(out_b64),
    )


@greenwave.get("/kerberos/api/v1.0/waivers/{waiver_id}")
async def gw_krb_get_waiver(waiver_id: int, request: Request) -> Response:
    _, out_b64 = _verify_spnego(request)
    ns = _kerberos_ns(request)
    body = _gw_get_waiver_data(waiver_id, request, ns)
    return Response(
        content=json.dumps(body),
        status_code=200,
        media_type="application/json",
        headers=_spnego_headers(out_b64),
    )


@greenwave.post("/kerberos/api/v1.0/waivers/")
async def gw_krb_create_waiver(request: Request) -> Response:
    principal, out_b64 = _verify_spnego(request)
    ns = _kerberos_ns(request)
    waiver = await _gw_create_waiver_data(request, ns, username=principal)
    return Response(
        content=json.dumps(waiver),
        status_code=201,
        media_type="application/json",
        headers=_spnego_headers(out_b64),
    )


# ---------------------------------------------------------------------------
# Lightweight RS256 OIDC / SSO Identity Provider (/oidc)
# ---------------------------------------------------------------------------

OIDC_SIGNING_KEY_FILE = os.environ.get(
    "OIDC_SIGNING_KEY_FILE", "/run/mock-servers-tls/oidc-signing.pem"
)
OIDC_MAX_CODES = 500
OIDC_USERS: dict[str, dict[str, Any]] = {
    "alice": {
        "sub": "e2e-sub-alice",
        "preferred_username": "alice",
        "name": "Alice Example",
        "email": "alice@example.test",
        "email_verified": True,
    },
    "bob": {
        "sub": "e2e-sub-bob",
        "preferred_username": "bob",
        "name": "Bob Example",
        "email": "bob@example.test",
        "email_verified": True,
    },
    "unverified": {
        "sub": "e2e-sub-unverified",
        "preferred_username": "unverified",
        "name": "Unverified Example",
        "email": "unverified@example.test",
        "email_verified": False,
    },
}

_OIDC_SIGNING_KEY: tuple[RSAKey, str] | None = None
_OIDC_CODES: dict[str, dict[str, Any]] = {}
_OIDC_REFRESH_TOKENS: dict[str, dict[str, Any]] = {}
_OIDC_ACCESS_TOKENS: dict[str, dict[str, Any]] = {}


def _oidc_key() -> tuple[RSAKey, str]:
    global _OIDC_SIGNING_KEY
    if _OIDC_SIGNING_KEY is not None:
        return _OIDC_SIGNING_KEY
    key_path = Path(OIDC_SIGNING_KEY_FILE)
    if key_path.is_file():
        rsa_key = RSAKey.import_key(key_path.read_bytes())
    else:
        rsa_key = RSAKey.generate_key(2048, auto_kid=False)
    pub_json = json.dumps(rsa_key.as_dict(private=False), sort_keys=True).encode()
    kid = f"e2e-oidc-{hashlib.sha256(pub_json).hexdigest()[:12]}"
    _OIDC_SIGNING_KEY = (rsa_key, kid)
    return _OIDC_SIGNING_KEY


def _oidc_issuer(request: Request) -> str:
    return f"{request.url.scheme}://{request.url.netloc}/oidc"


def _oidc_safe_redirect(uri: str) -> str:
    parsed = urlparse(uri)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="invalid redirect_uri")
    return uri


def _oauth_render_login_form(
    title: str, action: str, hidden_fields: tuple[tuple[str, str], ...]
) -> HTMLResponse:
    hidden = "\n".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
        for k, v in hidden_fields
    )
    buttons = "\n".join(
        f'<button type="submit" name="user" value="{html.escape(uname)}">'
        f"Sign in as {html.escape(uname)} ({html.escape(u['email'])})"
        f"</button>"
        for uname, u in OIDC_USERS.items()
    )
    body = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"<title>{html.escape(title)}</title></head><body>"
        f"<h1>{html.escape(title)}</h1>"
        f"<form method='post' action='{html.escape(action)}'>{hidden}{buttons}</form>"
        "</body></html>"
    )
    return HTMLResponse(content=body, status_code=200)


async def _oauth_parse_form(request: Request) -> dict[str, str]:
    raw = (await request.body()).decode("utf-8", errors="replace")
    if (
        (request.headers.get("content-type") or "")
        .lower()
        .startswith("application/json")
    ):
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        return (
            {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
        )
    return {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items() if v}


def _oauth_verify_pkce(entry: dict[str, Any], verifier: str) -> None:
    expected_challenge = entry.get("code_challenge") or ""
    if not expected_challenge:
        return
    if entry.get("code_challenge_method", "S256") != "S256":
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_grant",
                "error_description": "unsupported code_challenge_method",
            },
        )
    computed = (
        base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode("ascii", errors="ignore")).digest()
        )
        .rstrip(b"=")
        .decode("ascii")
    )
    if not verifier or not hmac.compare_digest(computed, expected_challenge):
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_grant",
                "error_description": "PKCE verification failed",
            },
        )


def _oidc_append_query(uri: str, params: dict[str, str]) -> str:
    parsed = urlparse(uri)
    existing = parse_qs(parsed.query, keep_blank_values=True)
    for key, val in params.items():
        existing[key] = [val]
    return urlunparse(parsed._replace(query=urlencode(existing, doseq=True)))


def _oidc_mint_code(
    *,
    client_id: str,
    redirect_uri: str,
    nonce: str,
    code_challenge: str,
    code_challenge_method: str,
    user: str,
    issuer: str,
) -> str:
    if len(_OIDC_CODES) >= OIDC_MAX_CODES:
        oldest = next(iter(_OIDC_CODES))
        _OIDC_CODES.pop(oldest, None)
    code = secrets.token_urlsafe(24)
    _OIDC_CODES[code] = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": code_challenge_method or "S256",
        "user": user,
        "issuer": issuer,
        "created_at": time.time(),
    }
    return code


def _oidc_sign_id_token(
    *,
    issuer: str,
    client_id: str,
    user_info: dict[str, Any],
    nonce: str = "",
) -> str:
    rsa_key, kid = _oidc_key()
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": issuer,
        "sub": user_info["sub"],
        "aud": client_id,
        "azp": client_id,
        "iat": now,
        "exp": now + 3600,
        "preferred_username": user_info["preferred_username"],
        "name": user_info["name"],
        "email": user_info["email"],
        "email_verified": user_info["email_verified"],
    }
    if nonce:
        claims["nonce"] = nonce
    return jose_jwt.encode(
        {"alg": "RS256", "kid": kid, "typ": "JWT"},
        claims,
        rsa_key,
    )


def _oidc_client_creds(request: Request, form: dict[str, str]) -> tuple[str, str]:
    client_id = form.get("client_id", "")
    client_secret = form.get("client_secret", "")
    if not client_id or not client_secret:
        scheme, _, payload = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "basic" and payload:
            try:
                decoded = base64.b64decode(payload, validate=True).decode("utf-8")
            except binascii.Error, UnicodeDecodeError:
                decoded = ""
            if ":" in decoded:
                hdr_id, _, hdr_secret = decoded.partition(":")
                client_id = client_id or hdr_id
                client_secret = client_secret or hdr_secret
    return client_id, client_secret


oidc = APIRouter(tags=["mount:oidc"])


@oidc.get("/.well-known/openid-configuration")
async def oidc_discovery(request: Request) -> dict[str, Any]:
    issuer = _oidc_issuer(request)
    return {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/authorize",
        "token_endpoint": f"{issuer}/token",
        "jwks_uri": f"{issuer}/jwks.json",
        "end_session_endpoint": f"{issuer}/logout",
        "response_types_supported": ["code"],
        "subject_types_supported": ["public"],
        "scopes_supported": ["openid", "email", "profile"],
        "id_token_signing_alg_values_supported": ["RS256"],
        "code_challenge_methods_supported": ["S256"],
    }


@oidc.get("/jwks.json")
async def oidc_jwks() -> dict[str, Any]:
    rsa_key, kid = _oidc_key()
    pub = dict(rsa_key.as_dict(private=False))
    pub.update({"alg": "RS256", "use": "sig", "kid": kid})
    return {"keys": [pub]}


@oidc.get("/authorize")
async def oidc_authorize_get(request: Request) -> Response:
    params = request.query_params
    client_id = params.get("client_id", "").strip()
    redirect_uri = params.get("redirect_uri", "").strip()
    state = params.get("state", "")
    nonce = params.get("nonce", "")
    code_challenge = params.get("code_challenge", "")
    code_challenge_method = params.get("code_challenge_method", "S256")
    user = params.get("user", "").strip()
    if not client_id or not redirect_uri:
        raise HTTPException(
            status_code=400, detail="client_id and redirect_uri are required"
        )
    _oidc_safe_redirect(redirect_uri)

    if user:
        if user not in OIDC_USERS:
            raise HTTPException(status_code=400, detail=f"unknown user: {user}")
        code = _oidc_mint_code(
            client_id=client_id,
            redirect_uri=redirect_uri,
            nonce=nonce,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            user=user,
            issuer=_oidc_issuer(request),
        )
        redir_params = {"code": code}
        if state:
            redir_params["state"] = state
        LOG.info("oidc: issued auth code for user=%s client_id=%s", user, client_id)
        return RedirectResponse(
            url=_oidc_append_query(redirect_uri, redir_params), status_code=302
        )

    return _oauth_render_login_form(
        "RootCoz E2E OIDC Login",
        "/oidc/authorize",
        (
            ("client_id", client_id),
            ("redirect_uri", redirect_uri),
            ("state", state),
            ("nonce", nonce),
            ("code_challenge", code_challenge),
            ("code_challenge_method", code_challenge_method),
        ),
    )


@oidc.post("/authorize")
async def oidc_authorize_post(request: Request) -> RedirectResponse:
    form = await _oauth_parse_form(request)
    client_id = form.get("client_id", "").strip()
    redirect_uri = form.get("redirect_uri", "").strip()
    user = form.get("user", "").strip()
    if not client_id or not redirect_uri:
        raise HTTPException(
            status_code=400, detail="client_id and redirect_uri are required"
        )
    _oidc_safe_redirect(redirect_uri)
    if user not in OIDC_USERS:
        raise HTTPException(status_code=400, detail=f"unknown user: {user}")
    code = _oidc_mint_code(
        client_id=client_id,
        redirect_uri=redirect_uri,
        nonce=form.get("nonce", ""),
        code_challenge=form.get("code_challenge", ""),
        code_challenge_method=form.get("code_challenge_method", "S256"),
        user=user,
        issuer=_oidc_issuer(request),
    )
    redir_params = {"code": code}
    if form.get("state"):
        redir_params["state"] = form["state"]
    LOG.info("oidc: form issued auth code for user=%s client_id=%s", user, client_id)
    return RedirectResponse(
        url=_oidc_append_query(redirect_uri, redir_params), status_code=302
    )


@oidc.post("/token")
async def oidc_token(request: Request) -> dict[str, Any]:
    form = await _oauth_parse_form(request)
    grant_type = form.get("grant_type", "")
    client_id, client_secret = _oidc_client_creds(request, form)
    issuer = _oidc_issuer(request)

    if grant_type == "authorization_code":
        code = form.get("code", "")
        entry = _OIDC_CODES.pop(code, None)
        if entry is None:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "invalid_grant",
                    "error_description": "invalid or used authorization code",
                },
            )
        if not client_secret or client_secret.endswith("-denied"):
            raise HTTPException(
                status_code=401,
                detail={
                    "error": "invalid_client",
                    "error_description": "invalid client_secret",
                },
            )
        if client_id != entry["client_id"]:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "invalid_grant",
                    "error_description": "client_id mismatch",
                },
            )
        if form.get("redirect_uri", "") != entry["redirect_uri"]:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "invalid_grant",
                    "error_description": "redirect_uri mismatch",
                },
            )
        _oauth_verify_pkce(entry, form.get("code_verifier", ""))

        user_info = OIDC_USERS[entry["user"]]
        token_issuer = entry["issuer"] or issuer
        id_token = _oidc_sign_id_token(
            issuer=token_issuer,
            client_id=client_id,
            user_info=user_info,
            nonce=entry["nonce"],
        )
        access_token = f"e2e-oidc-at-{secrets.token_hex(12)}"
        refresh_token = f"e2e-oidc-rt-{secrets.token_hex(12)}"
        meta_entry = {
            "user": entry["user"],
            "client_id": client_id,
            "issuer": token_issuer,
        }
        if len(_OIDC_ACCESS_TOKENS) >= OIDC_MAX_CODES:
            _OIDC_ACCESS_TOKENS.pop(next(iter(_OIDC_ACCESS_TOKENS)), None)
        if len(_OIDC_REFRESH_TOKENS) >= OIDC_MAX_CODES:
            _OIDC_REFRESH_TOKENS.pop(next(iter(_OIDC_REFRESH_TOKENS)), None)
        _OIDC_ACCESS_TOKENS[access_token] = meta_entry
        _OIDC_REFRESH_TOKENS[refresh_token] = meta_entry
        LOG.info(
            "oidc: issued RS256 id_token for user=%s client_id=%s",
            entry["user"],
            client_id,
        )
        return {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "id_token": id_token,
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": "openid email profile",
        }

    if grant_type == "refresh_token":
        rt = form.get("refresh_token", "")
        refresh_meta = _OIDC_REFRESH_TOKENS.get(rt)
        if refresh_meta is not None:
            user_info = OIDC_USERS[refresh_meta["user"]]
            fresh_at = f"e2e-oidc-at-{secrets.token_hex(12)}"
            _OIDC_ACCESS_TOKENS[fresh_at] = refresh_meta
            return {
                "access_token": fresh_at,
                "refresh_token": rt,
                "id_token": _oidc_sign_id_token(
                    issuer=refresh_meta["issuer"],
                    client_id=refresh_meta["client_id"],
                    user_info=user_info,
                ),
                "token_type": "Bearer",
                "expires_in": 3600,
            }
        if NS_PATTERN.match(rt) and not rt.endswith("-denied"):
            return {
                "access_token": rt,
                "token_type": "Bearer",
                "expires_in": 3600,
            }
        raise HTTPException(
            status_code=401,
            detail={
                "error": "invalid_grant",
                "error_description": "invalid refresh_token",
            },
        )

    if grant_type == "urn:ietf:params:oauth:grant-type:token-exchange":
        subject_token = form.get("subject_token", "")
        if subject_token in _OIDC_ACCESS_TOKENS:
            meta_entry = _OIDC_ACCESS_TOKENS[subject_token]
            exchanged = f"e2e-oidc-ex-{secrets.token_hex(12)}"
            _OIDC_ACCESS_TOKENS[exchanged] = meta_entry
            return {
                "access_token": exchanged,
                "issued_token_type": "urn:ietf:params:oauth:token-type:access_token",
                "token_type": "Bearer",
                "expires_in": 3600,
            }
        if NS_PATTERN.match(subject_token) and not subject_token.endswith("-denied"):
            return {
                "access_token": subject_token,
                "issued_token_type": "urn:ietf:params:oauth:token-type:access_token",
                "token_type": "Bearer",
                "expires_in": 3600,
            }
        raise HTTPException(
            status_code=401,
            detail={
                "error": "invalid_grant",
                "error_description": "invalid subject_token",
            },
        )

    if grant_type == "client_credentials":
        if NS_PATTERN.match(client_secret) and not client_secret.endswith("-denied"):
            return {
                "access_token": client_secret,
                "token_type": "Bearer",
                "expires_in": 3600,
            }
        raise HTTPException(
            status_code=401,
            detail={"error": "invalid_client", "error_description": "unauthorized"},
        )

    raise HTTPException(
        status_code=400,
        detail={
            "error": "unsupported_grant_type",
            "error_description": f"unsupported grant_type: {grant_type}",
        },
    )


@oidc.get("/logout")
async def oidc_logout(request: Request) -> Response:
    post_logout = request.query_params.get("post_logout_redirect_uri", "").strip()
    if post_logout:
        _oidc_safe_redirect(post_logout)
        return RedirectResponse(url=post_logout, status_code=302)
    return Response(
        content=json.dumps({"logged_out": True}),
        status_code=200,
        media_type="application/json",
    )


# ---------------------------------------------------------------------------
# GitHub OAuth SSO (/github-oauth)
# ---------------------------------------------------------------------------

github_oauth = APIRouter(tags=["mount:github-oauth"])


def _gh_oauth_mint_code(*, client_id: str, redirect_uri: str, user: str) -> str:
    if len(_GITHUB_OAUTH_CODES) >= OIDC_MAX_CODES:
        _GITHUB_OAUTH_CODES.pop(next(iter(_GITHUB_OAUTH_CODES)), None)
    code = secrets.token_urlsafe(24)
    _GITHUB_OAUTH_CODES[code] = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "user": user,
    }
    return code


@github_oauth.get("/login/oauth/authorize")
async def gh_oauth_authorize_get(request: Request) -> Response:
    params = request.query_params
    client_id = params.get("client_id", "").strip()
    redirect_uri = params.get("redirect_uri", "").strip()
    state = params.get("state", "")
    user = params.get("user", "").strip()
    if not client_id or not redirect_uri:
        raise HTTPException(
            status_code=400, detail="client_id and redirect_uri are required"
        )
    _oidc_safe_redirect(redirect_uri)
    if user:
        if user not in OIDC_USERS:
            raise HTTPException(status_code=400, detail=f"unknown user: {user}")
        code = _gh_oauth_mint_code(
            client_id=client_id, redirect_uri=redirect_uri, user=user
        )
        redir_params = {"code": code}
        if state:
            redir_params["state"] = state
        LOG.info("github-oauth: issued code for user=%s client_id=%s", user, client_id)
        return RedirectResponse(
            url=_oidc_append_query(redirect_uri, redir_params), status_code=302
        )
    return _oauth_render_login_form(
        "RootCoz E2E GitHub OAuth Login",
        "/github-oauth/login/oauth/authorize",
        (("client_id", client_id), ("redirect_uri", redirect_uri), ("state", state)),
    )


@github_oauth.post("/login/oauth/authorize")
async def gh_oauth_authorize_post(request: Request) -> RedirectResponse:
    form = await _oauth_parse_form(request)
    client_id = form.get("client_id", "").strip()
    redirect_uri = form.get("redirect_uri", "").strip()
    user = form.get("user", "").strip()
    if not client_id or not redirect_uri:
        raise HTTPException(
            status_code=400, detail="client_id and redirect_uri are required"
        )
    _oidc_safe_redirect(redirect_uri)
    if user not in OIDC_USERS:
        raise HTTPException(status_code=400, detail=f"unknown user: {user}")
    code = _gh_oauth_mint_code(
        client_id=client_id, redirect_uri=redirect_uri, user=user
    )
    redir_params = {"code": code}
    if form.get("state"):
        redir_params["state"] = form["state"]
    return RedirectResponse(
        url=_oidc_append_query(redirect_uri, redir_params), status_code=302
    )


@github_oauth.post("/login/oauth/access_token")
async def gh_oauth_access_token(request: Request) -> dict[str, Any]:
    form = await _oauth_parse_form(request)
    client_id, client_secret = _oidc_client_creds(request, form)
    code = form.get("code", "")
    entry = _GITHUB_OAUTH_CODES.pop(code, None)
    if entry is None:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "bad_verification_code",
                "error_description": "The code passed is incorrect or expired.",
            },
        )
    if not client_secret or client_secret.endswith("-denied"):
        raise HTTPException(
            status_code=401,
            detail={
                "error": "incorrect_client_credentials",
                "error_description": "invalid client_secret",
            },
        )
    if client_id != entry["client_id"]:
        raise HTTPException(
            status_code=400,
            detail={"error": "incorrect_client_credentials"},
        )
    if form.get("redirect_uri") and form["redirect_uri"] != entry["redirect_uri"]:
        raise HTTPException(
            status_code=400,
            detail={"error": "redirect_uri_mismatch"},
        )
    access_token = f"e2e-gh-at-{secrets.token_hex(12)}"
    if len(_GITHUB_OAUTH_TOKENS) >= OIDC_MAX_CODES:
        _GITHUB_OAUTH_TOKENS.pop(next(iter(_GITHUB_OAUTH_TOKENS)), None)
    _GITHUB_OAUTH_TOKENS[access_token] = {
        "user": entry["user"],
        "client_id": client_id,
    }
    LOG.info(
        "github-oauth: issued access_token for user=%s client_id=%s",
        entry["user"],
        client_id,
    )
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "scope": "read:user,user:email",
    }


# ---------------------------------------------------------------------------
# OpenShift OAuth SSO (bare-origin: /.well-known/oauth-authorization-server,
# /oauth/*, /apis/user.openshift.io/v1/*)
# ---------------------------------------------------------------------------

_OPENSHIFT_CODES: dict[str, dict[str, Any]] = {}
_OPENSHIFT_TOKENS: dict[str, dict[str, Any]] = {}

openshift = APIRouter(tags=["mount:openshift"])


def _request_origin(request: Request) -> str:
    return f"{request.url.scheme}://{request.url.netloc}"


def _openshift_mint_code(
    *,
    client_id: str,
    redirect_uri: str,
    code_challenge: str,
    code_challenge_method: str,
    user: str,
) -> str:
    if len(_OPENSHIFT_CODES) >= OIDC_MAX_CODES:
        _OPENSHIFT_CODES.pop(next(iter(_OPENSHIFT_CODES)), None)
    code = secrets.token_urlsafe(24)
    _OPENSHIFT_CODES[code] = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": code_challenge,
        "code_challenge_method": code_challenge_method or "S256",
        "user": user,
    }
    return code


def _openshift_require_token(request: Request) -> dict[str, Any]:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or token not in _OPENSHIFT_TOKENS:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return _OPENSHIFT_TOKENS[token]


@openshift.get("/.well-known/oauth-authorization-server")
async def openshift_discovery(request: Request) -> dict[str, Any]:
    origin = _request_origin(request)
    return {
        "issuer": origin,
        "authorization_endpoint": f"{origin}/oauth/authorize",
        "token_endpoint": f"{origin}/oauth/token",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code"],
        "code_challenge_methods_supported": ["S256"],
    }


@openshift.get("/oauth/authorize")
async def openshift_authorize_get(request: Request) -> Response:
    params = request.query_params
    client_id = params.get("client_id", "").strip()
    redirect_uri = params.get("redirect_uri", "").strip()
    state = params.get("state", "")
    code_challenge = params.get("code_challenge", "")
    code_challenge_method = params.get("code_challenge_method", "S256")
    user = params.get("user", "").strip()
    if not client_id or not redirect_uri:
        raise HTTPException(
            status_code=400, detail="client_id and redirect_uri are required"
        )
    _oidc_safe_redirect(redirect_uri)
    if user:
        if user not in OIDC_USERS:
            raise HTTPException(status_code=400, detail=f"unknown user: {user}")
        code = _openshift_mint_code(
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            user=user,
        )
        redir_params = {"code": code}
        if state:
            redir_params["state"] = state
        LOG.info(
            "openshift: issued auth code for user=%s client_id=%s", user, client_id
        )
        return RedirectResponse(
            url=_oidc_append_query(redirect_uri, redir_params), status_code=302
        )
    return _oauth_render_login_form(
        "RootCoz E2E OpenShift OAuth Login",
        "/oauth/authorize",
        (
            ("client_id", client_id),
            ("redirect_uri", redirect_uri),
            ("state", state),
            ("code_challenge", code_challenge),
            ("code_challenge_method", code_challenge_method),
        ),
    )


@openshift.post("/oauth/authorize")
async def openshift_authorize_post(request: Request) -> RedirectResponse:
    form = await _oauth_parse_form(request)
    client_id = form.get("client_id", "").strip()
    redirect_uri = form.get("redirect_uri", "").strip()
    user = form.get("user", "").strip()
    if not client_id or not redirect_uri:
        raise HTTPException(
            status_code=400, detail="client_id and redirect_uri are required"
        )
    _oidc_safe_redirect(redirect_uri)
    if user not in OIDC_USERS:
        raise HTTPException(status_code=400, detail=f"unknown user: {user}")
    code = _openshift_mint_code(
        client_id=client_id,
        redirect_uri=redirect_uri,
        code_challenge=form.get("code_challenge", ""),
        code_challenge_method=form.get("code_challenge_method", "S256"),
        user=user,
    )
    redir_params = {"code": code}
    if form.get("state"):
        redir_params["state"] = form["state"]
    return RedirectResponse(
        url=_oidc_append_query(redirect_uri, redir_params), status_code=302
    )


@openshift.post("/oauth/token")
async def openshift_token(request: Request) -> Any:
    # Host-routed Atlassian OAuth token mint shares POST /oauth/token; dispatch
    # by Host header so auth.atlassian.com keeps reaching atlassian_token.
    host = (request.headers.get("host") or "").rsplit(":", 1)[0].lower()
    if host == "auth.atlassian.com":
        return await atlassian_token(request)
    form = await _oauth_parse_form(request)
    client_id, client_secret = _oidc_client_creds(request, form)
    code = form.get("code", "")
    entry = _OPENSHIFT_CODES.pop(code, None)
    if entry is None:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_grant",
                "error_description": "invalid or used authorization code",
            },
        )
    if not client_secret or client_secret.endswith("-denied"):
        raise HTTPException(
            status_code=401,
            detail={"error": "invalid_client", "error_description": "unauthorized"},
        )
    if client_id != entry["client_id"]:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_grant",
                "error_description": "client_id mismatch",
            },
        )
    if form.get("redirect_uri", "") != entry["redirect_uri"]:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_grant",
                "error_description": "redirect_uri mismatch",
            },
        )
    _oauth_verify_pkce(entry, form.get("code_verifier", ""))
    access_token = f"sha256~e2e-oc-{secrets.token_hex(12)}"
    if len(_OPENSHIFT_TOKENS) >= OIDC_MAX_CODES:
        _OPENSHIFT_TOKENS.pop(next(iter(_OPENSHIFT_TOKENS)), None)
    _OPENSHIFT_TOKENS[access_token] = {
        "user": entry["user"],
        "client_id": client_id,
    }
    LOG.info(
        "openshift: issued access_token for user=%s client_id=%s",
        entry["user"],
        client_id,
    )
    return {
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": 3600,
    }


@openshift.get("/apis/user.openshift.io/v1/users/~")
async def openshift_current_user(request: Request) -> dict[str, Any]:
    meta_entry = _openshift_require_token(request)
    uname = meta_entry["user"]
    u = OIDC_USERS[uname]
    return {
        "kind": "User",
        "apiVersion": "user.openshift.io/v1",
        "metadata": {
            "name": uname,
            "uid": f"e2e-oc-uid-{uname}",
        },
        "fullName": u["name"],
        "identities": [f"mock-idp:{uname}"],
    }


@openshift.get("/apis/user.openshift.io/v1/identities/{name:path}")
async def openshift_identity(name: str, request: Request) -> dict[str, Any]:
    _openshift_require_token(request)
    provider_name, sep, uname = name.partition(":")
    if not sep or provider_name != "mock-idp" or uname not in OIDC_USERS:
        raise HTTPException(status_code=404, detail=f"identity not found: {name}")
    u = OIDC_USERS[uname]
    return {
        "kind": "Identity",
        "apiVersion": "user.openshift.io/v1",
        "metadata": {
            "name": name,
            "uid": f"e2e-oc-id-{uname}",
        },
        "providerName": provider_name,
        "providerUserName": uname,
        "user": {
            "name": uname,
            "uid": f"e2e-oc-uid-{uname}",
        },
        "extra": {
            "email": u["email"],
            "name": u["name"],
        },
    }


# ---------------------------------------------------------------------------
# Offline Git Smart-HTTP Repository Mount (/git)
# ---------------------------------------------------------------------------

MOCK_GIT_ROOT = Path(os.environ.get("MOCK_GIT_ROOT", "/srv/mock-git"))
GIT_PUBLIC_REPOS = frozenset({"demo-repo.git"})
GIT_PRIVATE_REPOS = frozenset({"private-demo-repo.git"})
GIT_HTTP_BACKEND = (
    shutil.which("git-http-backend") or "/usr/lib/git-core/git-http-backend"
)

git_router = APIRouter(tags=["mount:git"])


def _git_unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Unauthorized",
        headers={"WWW-Authenticate": 'Basic realm="Git"'},
    )


def _git_auth_ns(request: Request, *, required: bool) -> str | None:
    raw_auth = request.headers.get("authorization", "")
    if raw_auth:
        scheme, _, payload = raw_auth.partition(" ")
        scheme = scheme.lower()
        cred = ""
        if scheme == "basic" and payload:
            try:
                decoded = base64.b64decode(payload, validate=True).decode("utf-8")
            except binascii.Error, UnicodeDecodeError:
                raise _git_unauthorized() from None
            cred = decoded.partition(":")[2]
        elif scheme == "bearer" and payload:
            cred = payload
        if not cred or not NS_PATTERN.match(cred) or cred.endswith("-denied"):
            raise _git_unauthorized()
        return cred
    if required:
        raise _git_unauthorized()
    qp = request.query_params.get(PATH_NS_PARAM, "")
    return qp if NS_PATTERN.match(qp) else None


@git_router.api_route("/{repo_path:path}", methods=["GET", "POST"])
async def git_smart_http(repo_path: str, request: Request) -> Response:
    repo_name = repo_path.split("/", 1)[0]
    if repo_name in GIT_PRIVATE_REPOS:
        ns = _git_auth_ns(request, required=True)
    elif repo_name in GIT_PUBLIC_REPOS:
        ns = _git_auth_ns(request, required=False)
    else:
        raise HTTPException(status_code=404, detail="Repository not found")

    _record(ns, f"/git/{repo_path}", request)
    _apply_fail(ns, "/git/http")

    if not (MOCK_GIT_ROOT / repo_name).is_dir():
        raise HTTPException(status_code=404, detail="Repository not found")

    body = await request.body()
    if (request.headers.get("content-encoding") or "").lower() == "gzip" and body:
        body = gzip.decompress(body)

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_PROJECT_ROOT": str(MOCK_GIT_ROOT),
        "GIT_HTTP_EXPORT_ALL": "1",
        "PATH_INFO": f"/{repo_path}",
        "REQUEST_METHOD": request.method,
        "QUERY_STRING": request.url.query,
        "CONTENT_TYPE": request.headers.get("content-type", ""),
        "CONTENT_LENGTH": str(len(body)),
        "REMOTE_ADDR": request.client.host if request.client else "127.0.0.1",
    }
    git_protocol = request.headers.get("git-protocol")
    if git_protocol:
        env["HTTP_GIT_PROTOCOL"] = git_protocol

    proc = await asyncio.create_subprocess_exec(
        GIT_HTTP_BACKEND,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    stdout, stderr = await proc.communicate(body)
    if proc.returncode != 0:
        LOG.warning(
            "git-http-backend failed rc=%d path=%s stderr=%s",
            proc.returncode,
            repo_path,
            stderr.decode("utf-8", "replace").strip(),
        )
        raise HTTPException(status_code=500, detail="git-http-backend failed")

    sep = b"\r\n\r\n" if b"\r\n\r\n" in stdout else b"\n\n"
    raw_headers, _, resp_body = stdout.partition(sep)
    status_code = 200
    headers: dict[str, str] = {}
    for line in raw_headers.decode("latin-1").splitlines():
        key, _, value = line.partition(":")
        if not key:
            continue
        k_lower = key.strip().lower()
        val = value.strip()
        if k_lower == "status":
            code_str = val.split(" ", 1)[0]
            if code_str.isdigit():
                status_code = int(code_str)
        else:
            headers[key.strip()] = val
    return Response(content=resp_body, status_code=status_code, headers=headers)


# ---------------------------------------------------------------------------
# Alerting Sink — Slack Webhook (/slack)
# ---------------------------------------------------------------------------

slack = APIRouter(tags=["mount:slack"])


async def _handle_slack_webhook(request: Request, ns: str | None) -> PlainTextResponse:
    raw_body = await request.body()
    try:
        payload = json.loads(raw_body)
    except ValueError, UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="invalid JSON body") from None
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("text"), str)
        or not payload["text"].strip()
    ):
        raise HTTPException(
            status_code=400, detail="non-empty 'text' field is required"
        )
    _record(ns, "/slack/webhook", request, payload=raw_body)
    _apply_fail(ns, "/slack/webhook")
    LOG.info("slack: recorded webhook message (ns=%s)", ns or "anonymous")
    return PlainTextResponse("ok", status_code=200)


@slack.post("/webhook")
async def slack_webhook_default(
    request: Request, ns: str | None = Depends(path_ns)
) -> PlainTextResponse:
    return await _handle_slack_webhook(request, ns)


@slack.post("/webhook/{ns}")
async def slack_webhook_ns(ns: str, request: Request) -> PlainTextResponse:
    _check_ns(ns)
    return await _handle_slack_webhook(request, ns)


@greenwave.get("/oidc/.well-known/openid-configuration")
async def gw_oidc_discovery(request: Request) -> dict[str, Any]:
    base = "https://rootcoz-mock-servers:9911/greenwave/oidc"
    qp = request.query_params.get(PATH_NS_PARAM, "")
    if NS_PATTERN.match(qp) and not qp.endswith("-denied"):
        _record(qp, request.url.path, request)
        _apply_fail(qp, "/greenwave/oidc-discovery")
    return {
        "issuer": base,
        "token_endpoint": f"{base}/token",
    }


@greenwave.post("/oidc/token")
async def gw_oidc_token(request: Request) -> dict[str, Any]:
    raw = (await request.body()).decode("utf-8", errors="replace")
    form = {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items() if v}
    grant_type = form.get("grant_type", "")
    candidate = (
        form.get("client_secret")
        or form.get("subject_token")
        or form.get("refresh_token")
        or ""
    )
    if not NS_PATTERN.match(candidate) or candidate.endswith("-denied"):
        raise HTTPException(
            status_code=401,
            detail={"error": "invalid_client", "error_description": "unauthorized"},
        )
    ns = candidate
    _record(
        ns,
        request.url.path,
        request,
        extra={
            "grant_type": grant_type,
            "client_id": form.get("client_id"),
            "audience": form.get("audience"),
            "client_secret": "<REDACTED>" if "client_secret" in form else None,
            "refresh_token": "<REDACTED>" if "refresh_token" in form else None,
            "subject_token": "<REDACTED>" if "subject_token" in form else None,
            "access_token": "<REDACTED>",
        },
    )
    _apply_fail(ns, "/greenwave/oidc-token")
    return {
        "access_token": ns,
        "expires_in": 3600,
        "token_type": "Bearer",
    }


# ---------------------------------------------------------------------------
# GitLab (path-prefix mount on /gitlab)
# ---------------------------------------------------------------------------

gitlab = APIRouter(tags=["mount:gitlab"])


def _gitlab_token(request: Request) -> str | None:
    token = request.headers.get("private-token", "")
    if not NS_PATTERN.match(token) or token.endswith("-denied"):
        return None
    return token


def _gitlab_unauthorized() -> JSONResponse:
    return JSONResponse(status_code=401, content={"message": "401 Unauthorized"})


def _gitlab_project_path(project_path: str) -> str:
    return unquote(project_path).strip("/")


def _gitlab_issue_url(request: Request, project_path: str, iid: int) -> str:
    return f"{request.url.scheme}://{request.url.netloc}/gitlab/{project_path}/-/issues/{iid}"


def _gitlab_seeded_issues(request: Request, project_path: str) -> list[dict[str, Any]]:
    return [
        {
            "id": 1001,
            "iid": 1,
            "title": "Seeded sample test failure issue",
            "description": "Default seeded GitLab issue for e2e search.",
            "state": "opened",
            "labels": ["bug"],
            "web_url": _gitlab_issue_url(request, project_path, 1),
        }
    ]


@gitlab.get("/api/v4/user")
async def gitlab_user(request: Request) -> Response:
    token = _gitlab_token(request)
    if token is None:
        return _gitlab_unauthorized()
    _record(token, request.url.path, request)
    await _apply_fail_async(token, "/gitlab/user", "gitlab")
    return JSONResponse(
        {"id": 1, "username": "mock-gitlab-user", "name": "Mock GitLab User"}
    )


@gitlab.get("/api/v4/projects/{project_path:path}/issues")
async def gitlab_list_issues(project_path: str, request: Request) -> Response:
    token = _gitlab_token(request)
    if token is None:
        return _gitlab_unauthorized()
    decoded = _gitlab_project_path(project_path)
    if not decoded:
        return JSONResponse(
            status_code=404, content={"message": "404 Project Not Found"}
        )
    _record(token, request.url.path, request)
    await _apply_fail_async(token, "/gitlab/issues", "gitlab")

    state = _touch_ns(token)
    created = (
        list(
            reversed(
                (state["objects"].get("gitlab:issues_by_project") or {}).get(
                    decoded, []
                )
            )
        )
        if state
        else []
    )
    items = [*created, *_gitlab_seeded_issues(request, decoded)]

    issue_state = (request.query_params.get("state") or "").strip().lower()
    if issue_state and issue_state != "all":
        items = [item for item in items if item.get("state") == issue_state]

    search = (request.query_params.get("search") or "").strip().lower()
    if search:
        terms = search.split()
        items = [
            item
            for item in items
            if search
            in f"{item.get('title', '')} {item.get('description', '')}".lower()
            or all(
                term in f"{item.get('title', '')} {item.get('description', '')}".lower()
                for term in terms
            )
        ]

    per_page = max(0, _int_param(request.query_params.get("per_page"), 20))
    return JSONResponse(items[:per_page])


@gitlab.post("/api/v4/projects/{project_path:path}/issues")
async def gitlab_create_issue(project_path: str, request: Request) -> Response:
    token = _gitlab_token(request)
    if token is None:
        return _gitlab_unauthorized()
    decoded = _gitlab_project_path(project_path)
    if not decoded:
        return JSONResponse(
            status_code=404, content={"message": "404 Project Not Found"}
        )
    _record(token, request.url.path, request)
    await _apply_fail_async(token, "/gitlab/issue-create", "gitlab")

    try:
        payload = await request.json()
    except ValueError:
        return JSONResponse(status_code=400, content={"message": "Invalid JSON body"})
    if not isinstance(payload, dict):
        return JSONResponse(
            status_code=400, content={"message": "Request body must be a JSON object"}
        )
    title = str(payload.get("title") or "").strip()
    if not title:
        return JSONResponse(status_code=400, content={"message": "title is required"})
    description = str(payload.get("description") or "")
    raw_labels = payload.get("labels")
    if isinstance(raw_labels, str):
        labels = [lbl.strip() for lbl in raw_labels.split(",") if lbl.strip()]
    elif isinstance(raw_labels, list):
        labels = [str(lbl).strip() for lbl in raw_labels if str(lbl).strip()]
    else:
        labels = []

    state = _ensure_ns(token)
    _reserve(token, "gitlab:issues", 1)
    by_project: dict[str, list[dict[str, Any]]] = state["objects"].setdefault(
        "gitlab:issues_by_project", {}
    )
    project_issues = by_project.setdefault(decoded, [])
    iid = len(project_issues) + 2  # iid 1 is the seeded default issue
    issue_id = 1001 + int(state["objects"]["gitlab:issues"])
    issue = {
        "id": issue_id,
        "iid": iid,
        "title": title,
        "description": description,
        "state": "opened",
        "labels": labels,
        "web_url": _gitlab_issue_url(request, decoded, iid),
    }
    project_issues.append(issue)
    LOG.info("gitlab: created %s#%d", decoded, iid)
    return JSONResponse(status_code=201, content=issue)


GITLAB_BASE_SHA = "2222222222222222222222222222222222222222"


def _gitlab_mr_url(request: Request, project_path: str, iid: int) -> str:
    return f"{request.url.scheme}://{request.url.netloc}/gitlab/{project_path}/-/merge_requests/{iid}"


def _gitlab_projects_state(token: str) -> dict[str, Any]:
    state = _ensure_ns(token)
    return state["objects"].setdefault(
        "gitlab:projects",
        {"by_path": {}, "by_id": {}, "next_id": 100},
    )


def _gitlab_resolve_project(token: str, project_ref: str) -> dict[str, Any] | None:
    decoded = _gitlab_project_path(project_ref)
    if not decoded:
        return None
    store = _gitlab_projects_state(token)
    if decoded.isdigit():
        return store["by_id"].get(int(decoded))
    existing = store["by_path"].get(decoded)
    if existing is not None:
        return existing
    # Only auto-seed generic org/* projects; personal namespace forks must be
    # created via POST .../fork so fork existence checks return 404 beforehand.
    if not decoded.startswith("org/") or "missing" in decoded:
        return None
    proj_id = int(store["next_id"])
    store["next_id"] = proj_id + 1
    access_level = 20 if "readonly" in decoded else 40
    proj = {
        "id": proj_id,
        "default_branch": "main",
        "path_with_namespace": decoded,
        "namespace": {"path": decoded.split("/", 1)[0]},
        "permissions": {
            "project_access": {"access_level": access_level},
            "group_access": None,
        },
        "branches": {"main": GITLAB_BASE_SHA},
        "forks": [],
    }
    store["by_path"][decoded] = proj
    store["by_id"][proj_id] = proj
    return proj


def _gitlab_project_payload(proj: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": proj["id"],
        "default_branch": proj["default_branch"],
        "path_with_namespace": proj["path_with_namespace"],
        "namespace": proj["namespace"],
        "permissions": proj["permissions"],
    }
    if "forked_from_project" in proj:
        payload["forked_from_project"] = proj["forked_from_project"]
    if "import_status" in proj:
        payload["import_status"] = proj["import_status"]
    return payload


@gitlab.get("/api/v4/projects/{project_ref:path}/forks")
async def gitlab_list_forks(project_ref: str, request: Request) -> Response:
    token = _gitlab_token(request)
    if token is None:
        return _gitlab_unauthorized()
    proj = _gitlab_resolve_project(token, project_ref)
    if proj is None:
        return JSONResponse(
            status_code=404, content={"message": "404 Project Not Found"}
        )
    _record(token, request.url.path, request)
    await _apply_fail_async(token, "/gitlab/forks", "gitlab")
    store = _gitlab_projects_state(token)
    fork_items = [
        _gitlab_project_payload(store["by_id"][fid])
        for fid in proj.get("forks", [])
        if fid in store["by_id"]
    ]
    return JSONResponse(fork_items)


@gitlab.post("/api/v4/projects/{project_ref:path}/fork")
async def gitlab_create_fork(project_ref: str, request: Request) -> Response:
    token = _gitlab_token(request)
    if token is None:
        return _gitlab_unauthorized()
    proj = _gitlab_resolve_project(token, project_ref)
    if proj is None:
        return JSONResponse(
            status_code=404, content={"message": "404 Project Not Found"}
        )
    _record(token, request.url.path, request)
    await _apply_fail_async(token, "/gitlab/fork", "gitlab")
    store = _gitlab_projects_state(token)
    project_name = proj["path_with_namespace"].rsplit("/", 1)[-1]
    fork_path = f"mock-gitlab-user/{project_name}"
    existing = store["by_path"].get(fork_path)
    if existing is not None:
        return JSONResponse(status_code=201, content=_gitlab_project_payload(existing))
    fork_id = int(store["next_id"])
    store["next_id"] = fork_id + 1
    fork_proj = {
        "id": fork_id,
        "default_branch": proj["default_branch"],
        "path_with_namespace": fork_path,
        "namespace": {"path": "mock-gitlab-user"},
        "permissions": {
            "project_access": {"access_level": 40},
            "group_access": None,
        },
        "forked_from_project": {"id": proj["id"]},
        "import_status": "finished",
        "branches": dict(proj["branches"]),
        "forks": [],
    }
    store["by_path"][fork_path] = fork_proj
    store["by_id"][fork_id] = fork_proj
    proj.setdefault("forks", []).append(fork_id)
    return JSONResponse(status_code=201, content=_gitlab_project_payload(fork_proj))


@gitlab.get("/api/v4/projects/{project_ref:path}/repository/branches/{branch:path}")
async def gitlab_get_branch(
    project_ref: str, branch: str, request: Request
) -> Response:
    token = _gitlab_token(request)
    if token is None:
        return _gitlab_unauthorized()
    proj = _gitlab_resolve_project(token, project_ref)
    if proj is None:
        return JSONResponse(
            status_code=404, content={"message": "404 Project Not Found"}
        )
    _record(token, request.url.path, request)
    await _apply_fail_async(token, "/gitlab/branches", "gitlab")
    decoded_branch = unquote(branch).strip("/")
    sha = proj["branches"].get(decoded_branch)
    if not sha:
        return JSONResponse(
            status_code=404, content={"message": "404 Branch Not Found"}
        )
    return JSONResponse({"name": decoded_branch, "commit": {"id": sha}})


@gitlab.get("/api/v4/projects/{project_ref:path}/repository/tree")
async def gitlab_get_repository_tree(project_ref: str, request: Request) -> Response:
    token = _gitlab_token(request)
    if token is None:
        return _gitlab_unauthorized()
    proj = _gitlab_resolve_project(token, project_ref)
    if proj is None:
        return JSONResponse(
            status_code=404, content={"message": "404 Project Not Found"}
        )
    _record(token, request.url.path, request)
    await _apply_fail_async(token, "/gitlab/tree", "gitlab")
    rel_dir = unquote(str(request.query_params.get("path") or "")).strip("/")
    root = GITHUB_CONTENTS.resolve()
    target_dir = (root / rel_dir).resolve() if rel_dir else root
    if not target_dir.is_relative_to(root) or not target_dir.is_dir():
        return JSONResponse(status_code=404, content={"message": "404 Tree Not Found"})
    entries: list[dict[str, Any]] = []
    for item in sorted(target_dir.iterdir(), key=lambda p: p.name):
        rel_posix = item.relative_to(root).as_posix()
        if item.is_symlink():
            mode = "120000"
            entry_type = "blob"
        elif item.is_dir():
            mode = "040000"
            entry_type = "tree"
        else:
            mode = "100755" if os.access(item, os.X_OK) else "100644"
            entry_type = "blob"
        entries.append(
            {
                "id": hashlib.sha1(rel_posix.encode("utf-8")).hexdigest(),
                "name": item.name,
                "type": entry_type,
                "path": rel_posix,
                "mode": mode,
            }
        )
    return JSONResponse(entries)


@gitlab.get("/api/v4/projects/{project_ref:path}/repository/files/{file_path:path}/raw")
async def gitlab_get_raw_file(
    project_ref: str, file_path: str, request: Request
) -> Response:
    token = _gitlab_token(request)
    if token is None:
        return _gitlab_unauthorized()
    proj = _gitlab_resolve_project(token, project_ref)
    if proj is None:
        return JSONResponse(
            status_code=404, content={"message": "404 Project Not Found"}
        )
    _record(token, request.url.path, request)
    await _apply_fail_async(token, "/gitlab/files", "gitlab")
    decoded_file = unquote(file_path).lstrip("/")
    root = GITHUB_CONTENTS.resolve()
    target = (root / decoded_file).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        return JSONResponse(status_code=404, content={"message": "404 File Not Found"})
    return PlainTextResponse(
        target.read_text(encoding="utf-8"), media_type="text/plain; charset=utf-8"
    )


@gitlab.post("/api/v4/projects/{project_ref:path}/repository/commits")
async def gitlab_create_commit(project_ref: str, request: Request) -> Response:
    token = _gitlab_token(request)
    if token is None:
        return _gitlab_unauthorized()
    proj = _gitlab_resolve_project(token, project_ref)
    if proj is None:
        return JSONResponse(
            status_code=404, content={"message": "404 Project Not Found"}
        )
    _record(token, request.url.path, request)
    await _apply_fail_async(token, "/gitlab/commits", "gitlab")
    try:
        payload = await request.json()
    except ValueError:
        return JSONResponse(status_code=400, content={"message": "Invalid JSON body"})
    if not isinstance(payload, dict):
        return JSONResponse(
            status_code=400, content={"message": "Request body must be a JSON object"}
        )
    branch = str(payload.get("branch") or "").strip()
    start_branch = str(payload.get("start_branch") or "").strip()
    start_sha = str(payload.get("start_sha") or "").strip()
    commit_message = str(payload.get("commit_message") or "").strip()
    actions = payload.get("actions")
    if (
        not branch
        or (not start_branch and not start_sha)
        or not commit_message
        or not isinstance(actions, list)
        or not actions
    ):
        return JSONResponse(
            status_code=400,
            content={
                "message": "branch, start_branch or start_sha, commit_message, and non-empty actions are required"
            },
        )
    for action in actions:
        if not isinstance(action, dict) or action.get("action") not in (
            "create",
            "update",
            "delete",
        ):
            return JSONResponse(
                status_code=400, content={"message": "Invalid commit action"}
            )
    if branch in proj["branches"]:
        return JSONResponse(
            status_code=400, content={"message": f"Branch '{branch}' already exists"}
        )
    _reserve(token, "gitlab:commits", 1)
    commit_sha = hashlib.sha1(
        f"{token}:{proj['id']}:{branch}:{commit_message}:{time.time_ns()}".encode()
    ).hexdigest()
    proj["branches"][branch] = commit_sha
    return JSONResponse(
        status_code=201,
        content={
            "id": commit_sha,
            "short_id": commit_sha[:8],
            "title": commit_message,
        },
    )


@gitlab.get("/api/v4/projects/{project_ref:path}/merge_requests")
async def gitlab_list_merge_requests(project_ref: str, request: Request) -> Response:
    token = _gitlab_token(request)
    if token is None:
        return _gitlab_unauthorized()
    proj = _gitlab_resolve_project(token, project_ref)
    if proj is None:
        return JSONResponse(
            status_code=404, content={"message": "404 Project Not Found"}
        )
    _record(token, request.url.path, request)
    await _apply_fail_async(token, "/gitlab/merge-requests", "gitlab")
    state = _touch_ns(token)
    project_path = proj["path_with_namespace"]
    created = (
        list(
            reversed(
                (state["objects"].get("gitlab:mrs_by_project") or {}).get(
                    project_path, []
                )
            )
        )
        if state
        else []
    )
    seeded = [
        {
            "id": 2001,
            "iid": 1,
            "title": "Seeded sample merge request",
            "state": "opened",
            "web_url": _gitlab_mr_url(request, project_path, 1),
        }
    ]
    items = [*created, *seeded]
    mr_state = (request.query_params.get("state") or "").strip().lower()
    if mr_state and mr_state != "all":
        items = [item for item in items if item.get("state") == mr_state]
    per_page = max(0, _int_param(request.query_params.get("per_page"), 20))
    return JSONResponse(items[:per_page])


@gitlab.post("/api/v4/projects/{project_ref:path}/merge_requests")
async def gitlab_create_merge_request(project_ref: str, request: Request) -> Response:
    token = _gitlab_token(request)
    if token is None:
        return _gitlab_unauthorized()
    source_proj = _gitlab_resolve_project(token, project_ref)
    if source_proj is None:
        return JSONResponse(
            status_code=404, content={"message": "404 Project Not Found"}
        )
    _record(token, request.url.path, request)
    await _apply_fail_async(token, "/gitlab/merge-request-create", "gitlab")
    try:
        payload = await request.json()
    except ValueError:
        return JSONResponse(status_code=400, content={"message": "Invalid JSON body"})
    if not isinstance(payload, dict):
        return JSONResponse(
            status_code=400, content={"message": "Request body must be a JSON object"}
        )
    title = str(payload.get("title") or "").strip()
    source_branch = str(payload.get("source_branch") or "").strip()
    target_branch = str(payload.get("target_branch") or "").strip()
    if not title or not source_branch or not target_branch:
        return JSONResponse(
            status_code=400,
            content={"message": "title, source_branch, and target_branch are required"},
        )
    target_project_id = payload.get("target_project_id")
    if target_project_id is not None:
        target_proj = _gitlab_resolve_project(token, str(target_project_id))
        if target_proj is None:
            return JSONResponse(
                status_code=404, content={"message": "404 Target Project Not Found"}
            )
    else:
        target_proj = source_proj

    state = _ensure_ns(token)
    _reserve(token, "gitlab:mrs", 1)
    by_project: dict[str, list[dict[str, Any]]] = state["objects"].setdefault(
        "gitlab:mrs_by_project", {}
    )
    target_path = target_proj["path_with_namespace"]
    project_mrs = by_project.setdefault(target_path, [])
    iid = len(project_mrs) + 2
    mr_id = 2001 + int(state["objects"]["gitlab:mrs"])
    mr = {
        "id": mr_id,
        "iid": iid,
        "title": title,
        "description": str(payload.get("description") or ""),
        "state": "opened",
        "draft": title.lower().startswith("draft:"),
        "source_branch": source_branch,
        "target_branch": target_branch,
        "source_project_id": source_proj["id"],
        "target_project_id": target_proj["id"],
        "web_url": _gitlab_mr_url(request, target_path, iid),
    }
    project_mrs.append(mr)
    LOG.info("gitlab: created MR %s!%d", target_path, iid)
    return JSONResponse(status_code=201, content=mr)


@gitlab.get("/api/v4/projects/{project_ref:path}")
async def gitlab_get_project(project_ref: str, request: Request) -> Response:
    token = _gitlab_token(request)
    if token is None:
        return _gitlab_unauthorized()
    proj = _gitlab_resolve_project(token, project_ref)
    if proj is None:
        return JSONResponse(
            status_code=404, content={"message": "404 Project Not Found"}
        )
    _record(token, request.url.path, request)
    await _apply_fail_async(token, "/gitlab/project", "gitlab")
    return JSONResponse(_gitlab_project_payload(proj))


# ---------------------------------------------------------------------------
# Control plane and router wiring
# ---------------------------------------------------------------------------

ROUTERS: dict[str, APIRouter] = {
    "jenkins": jenkins,
    "jira-basic-pat": jira,
    "jira-gateway": jira,
    "jira-token-mint": atlassian_auth,
    "reportportal": reportportal,
    "greenwave": greenwave,
    "oidc": oidc,
    "github-oauth": github_oauth,
    "openshift": openshift,
    "git": git_router,
    "slack": slack,
    "prow": prow,
    "gcs": gcs,
    "datadog-series": datadog_series,
    "datadog-events": datadog_events,
    "github": github,
    "gitlab": gitlab,
    "sidecar-fault": sidecar,
}


async def _require_control_port(request: Request) -> None:
    """Restrict /__meta/* strictly to the internal HTTPS control listener (:9911)."""
    server = request.scope.get("server")
    if server is not None and len(server) >= 2 and server[1] != CONTROL_PORT:
        raise HTTPException(
            status_code=403,
            detail=f"control plane is only available on internal HTTPS port {CONTROL_PORT}",
        )


app = FastAPI(
    title="rootcoz-mock-servers", docs_url=None, redoc_url=None, openapi_url=None
)
meta = APIRouter(
    prefix="/__meta",
    tags=["control"],
    dependencies=[Depends(_require_control_port)],
)


@meta.get("/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "namespaces": len(_NAMESPACES), "mounts": len(MOUNTS)}


def _mount_tag(route: Any) -> str | None:
    for tag in getattr(route, "tags", None) or ():
        if tag.startswith("mount:"):
            return tag.removeprefix("mount:")
    return None


@meta.get("/routes")
async def routes() -> dict[str, Any]:
    out = []
    for route in app.routes:
        path = getattr(route, "path", None)
        if path is None:
            continue
        out.append(
            {
                "path": path,
                "methods": sorted(getattr(route, "methods", None) or []),
                "name": getattr(route, "name", ""),
                "mount": _mount_tag(route) or _mount_for_path(path),
            }
        )
    return {"routes": out}


@meta.get("/requests")
async def requests_state(ns: str) -> dict[str, Any]:
    state = _existing(ns)
    return {"ns": ns, "requests": state["requests"], "payloads": state["payloads"]}


@meta.get("/emails")
async def smtp_emails(ns: str = "") -> dict[str, Any]:
    _check_ns(ns)
    items = [e for e in _SMTP_EMAILS if _email_mentions_ns(e, ns)]
    return {"emails": [{k: v for k, v in e.items() if k != "_raw"} for e in items]}


@meta.post("/reset")
async def reset(ns: str = "") -> dict[str, Any]:
    _check_ns(ns)
    created = ns not in _NAMESPACES
    _NAMESPACES[ns] = _new_ns_state()
    _NAMESPACES.move_to_end(ns)
    _evict_lru_namespaces(ns)
    before = len(_SMTP_EMAILS)
    _SMTP_EMAILS[:] = [e for e in _SMTP_EMAILS if not _email_mentions_ns(e, ns)]
    cleared = before - len(_SMTP_EMAILS)
    LOG.info(
        "namespace %s %s (cleared %d SMTP emails)",
        ns,
        "created" if created else "reset",
        cleared,
    )
    return {"ns": ns, "created": created}


@meta.delete("/ns")
async def retire_namespace(ns: str = "") -> dict[str, Any]:
    _check_ns(ns)
    existed = _NAMESPACES.pop(ns, None) is not None
    before = len(_SMTP_EMAILS)
    _SMTP_EMAILS[:] = [e for e in _SMTP_EMAILS if not _email_mentions_ns(e, ns)]
    cleared = before - len(_SMTP_EMAILS)
    LOG.info(
        "namespace %s retired (existed=%s, cleared %d SMTP emails)",
        ns,
        existed,
        cleared,
    )
    return {"ns": ns, "deleted": existed, "cleared_emails": cleared}


@meta.post("/fail")
async def fail(
    ns: str,
    route: str,
    mode: str = "",
    delay_seconds: float | None = None,
    remaining: int | None = None,
    location: str | None = None,
    body: Annotated[dict[str, Any] | None, Body()] = None,
) -> dict[str, Any]:
    state = _existing(ns)
    detail: str | None = None
    sequence: list[str] | None = None
    if body:
        if body.get("sequence") is not None:
            raw_sequence = body["sequence"]
            if not isinstance(raw_sequence, list) or not all(
                isinstance(item, str) for item in raw_sequence
            ):
                raise HTTPException(
                    status_code=400, detail="sequence must be a list of strings"
                )
            sequence = list(raw_sequence)
        if body.get("status") is not None:
            mode = str(body["status"])
        if isinstance(body.get("detail"), str):
            detail = body["detail"]
        if body.get("delay_seconds") is not None:
            try:
                delay_seconds = float(body["delay_seconds"])
            except TypeError, ValueError:
                raise HTTPException(
                    status_code=400, detail="delay_seconds must be numeric"
                ) from None
        if body.get("remaining") is not None:
            try:
                remaining = int(body["remaining"])
            except TypeError, ValueError:
                raise HTTPException(
                    status_code=400, detail="remaining must be an integer"
                ) from None
        raw_hdrs = body.get("headers")
        hdrs: dict[str, Any] = raw_hdrs if isinstance(raw_hdrs, dict) else {}
        loc = body.get("location") or hdrs.get("Location") or hdrs.get("location")
        if isinstance(loc, str) and loc:
            location = loc
    if delay_seconds is not None and not (0.0 <= delay_seconds <= 60.0):
        raise HTTPException(
            status_code=400, detail="delay_seconds must be between 0 and 60"
        )
    if remaining is not None and remaining < 1:
        raise HTTPException(status_code=400, detail="remaining must be >= 1")
    if not mode and delay_seconds:
        mode = "504"
    faults = state.setdefault("faults", {})
    if not mode and not sequence:
        state["fails"].pop(route, None)
        state["bodies"].pop(route, None)
        faults.pop(route, None)
        state.setdefault("sequences", {}).pop(route, None)
        LOG.info("namespace %s: route %s fault cleared", ns, route)
    else:
        state["fails"][route] = mode
        if detail is not None:
            state["bodies"][route] = detail
        else:
            state["bodies"].pop(route, None)
        opts: dict[str, Any] = {}
        if delay_seconds is not None:
            opts["delay_seconds"] = delay_seconds
        if remaining is not None:
            opts["remaining"] = remaining
        if location:
            opts["location"] = location
        elif mode.isdigit() and int(mode) in {301, 302, 303, 307, 308}:
            opts["location"] = DEFAULT_REDIRECT_LOCATION
        faults[route] = opts
        if sequence is not None:
            state.setdefault("sequences", {})[route] = list(sequence)
        LOG.info(
            "namespace %s: route %s will answer %s (opts=%s)", ns, route, mode, opts
        )
    result: dict[str, Any] = {
        "ns": ns,
        "route": route,
        "mode": mode,
        "body": state["bodies"].get(route),
    }
    if faults.get(route):
        result.update(faults[route])
    return result


# Control plane included first so /__meta/* is never shadowed by the GCS catch-all.
app.include_router(meta)

for _mount in MOUNTS:
    _router = ROUTERS[_mount["mount"]]
    if _mount["mount"] == "gcs":
        continue
    if _mount["mount"] == "jenkins":
        app.include_router(_router, prefix=_mount["prefix"])
        app.include_router(_router, dependencies=[Depends(_host_guard(_mount["host"]))])
    elif _mount["mount"] == "jira-gateway":
        app.include_router(
            _router,
            prefix=ATLASSIAN_GATEWAY_PREFIX,
            tags=[f"mount:{_mount['mount']}"],
            dependencies=[Depends(_host_guard(_mount["host"]))],
        )
    elif _mount["routing"] == "path_prefix":
        app.include_router(_router, prefix=_mount["prefix"])
    else:
        app.include_router(_router, dependencies=[Depends(_host_guard(_mount["host"]))])

# GCS object route `/{bucket}/{object}` registered last so it never shadows other mounts.
_gcs_mount = next(_m for _m in MOUNTS if _m["mount"] == "gcs")
app.include_router(gcs, dependencies=[Depends(_host_guard(_gcs_mount["host"]))])
