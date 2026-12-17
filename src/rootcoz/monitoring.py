"""Health monitoring, error rate tracking, and alerting for rootcoz.

Provides:
- Rolling-window error rate counters (thread-safe, in-memory)
- Health check logic with dependency checks
- Startup configuration validation
- Slack/email alerting with throttling
- Prometheus metrics exposition
"""

import asyncio
import json
import os
import pathlib
import shutil
import smtplib
import subprocess
import threading
import time
import weakref
from collections import deque
from dataclasses import dataclass, field
from email.message import EmailMessage
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as pkg_version
from typing import Any

import aiosqlite
import httpx

from rootcoz import get_child_logger

logger = get_child_logger(__name__)

_APP_STARTED_AT = time.monotonic()


def _get_app_version() -> str:
    """Return the application version string."""
    try:
        return pkg_version("rootcoz")
    except PackageNotFoundError:
        return "unknown"


# ---------------------------------------------------------------------------
# Rolling-window error rate tracker
# ---------------------------------------------------------------------------


@dataclass
class _RollingCounter:
    """Thread-safe rolling-window counter backed by a deque of timestamps."""

    window_seconds: float = 300.0  # 5 minutes default
    _timestamps: deque[float] = field(default_factory=deque)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def record(self, ts: float | None = None) -> None:
        ts = ts if ts is not None else time.monotonic()
        with self._lock:
            self._timestamps.append(ts)
            self._evict(ts)

    def count(self, now: float | None = None) -> int:
        now = now if now is not None else time.monotonic()
        with self._lock:
            self._evict(now)
            return len(self._timestamps)

    def _evict(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._timestamps and self._timestamps[0] < cutoff:
            self._timestamps.popleft()


class _SingleWindowTracker:
    """In-memory rolling-window request / error counters for a single window.

    All public methods are thread-safe.
    """

    def __init__(self, window_seconds: float = 300.0) -> None:
        self.window_seconds = window_seconds
        self._total = _RollingCounter(window_seconds)
        self._errors: dict[
            str, _RollingCounter
        ] = {}  # keyed by status class "4xx"/"5xx"
        self._lock = threading.Lock()

    def record_request(self, status_code: int, now: float | None = None) -> None:
        now = now if now is not None else time.monotonic()
        with self._lock:
            self._total.record(now)
            if status_code >= 400:
                bucket = "5xx" if status_code >= 500 else "4xx"
                if bucket not in self._errors:
                    self._errors[bucket] = _RollingCounter(self.window_seconds)
                self._errors[bucket].record(now)

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            total = self._total.count(now)
            error_counts: dict[str, int] = {}
            for bucket, counter in self._errors.items():
                error_counts[bucket] = counter.count(now)
        total_errors = sum(error_counts.values())
        error_rate = total_errors / total if total > 0 else 0.0
        return {
            "window_seconds": self.window_seconds,
            "total_requests": total,
            "error_counts": error_counts,
            "total_errors": total_errors,
            "error_rate": round(error_rate, 4),
        }


class ErrorRateTracker:
    """Dual rolling-window error rate tracker (5-minute and 1-hour).

    Records each request into both windows simultaneously.
    ``snapshot()`` returns the short (5m) window for backward compatibility.
    ``snapshot_all()`` returns both windows keyed as ``last_5m`` / ``last_1h``.
    """

    def __init__(
        self,
        window_seconds: float = 300.0,
        long_window_seconds: float = 3600.0,
    ) -> None:
        self._short = _SingleWindowTracker(window_seconds)
        self._long = _SingleWindowTracker(long_window_seconds)

    # Expose for backward compat (used by middleware alert logic)
    @property
    def window_seconds(self) -> float:
        return self._short.window_seconds

    def record_request(self, status_code: int, *, method: str = "") -> None:
        # Skip CORS preflight OPTIONS from error rate tracking
        if method == "OPTIONS":
            return
        now = time.monotonic()
        self._short.record_request(status_code, now)
        self._long.record_request(status_code, now)

    def snapshot(self) -> dict[str, Any]:
        """Return the short-window snapshot (backward compatible)."""
        return self._short.snapshot()

    def snapshot_all(self) -> dict[str, dict[str, Any]]:
        """Return both rolling-window snapshots."""
        return {
            "last_5m": self._short.snapshot(),
            "last_1h": self._long.snapshot(),
        }


# Singleton tracker used by the middleware
error_tracker = ErrorRateTracker()

#: Fewer requests than this in the window cannot measure a rate: the rolling window
#: evicts one request at a time, so a 100 % share on the last nine requests is a
#: draining storm, not a recovery (nor a condition). The in-process 5xx trigger and
#: the health monitor's ``error_rate`` condition both use this floor.
ERROR_RATE_MIN_REQUESTS = 10


def server_error_share(snapshot: dict[str, Any]) -> tuple[float, int, int]:
    """The 5xx share of a rolling-window snapshot, with its counts.

    One definition of "the server is erroring": read by the instantaneous 5xx
    trigger and by the health monitor's ``error_rate`` condition. The counts come
    back too because the trigger's message prints ``(5xx/total)``.

    Returns:
        ``(share, server_errors, total_requests)``; the share is ``0.0`` for an
        empty window rather than a ``ZeroDivisionError``.
    """
    total_requests = int(snapshot.get("total_requests") or 0)
    server_errors = int((snapshot.get("error_counts") or {}).get("5xx") or 0)
    if total_requests <= 0:
        return 0.0, server_errors, total_requests
    return server_errors / total_requests, server_errors, total_requests


# ---------------------------------------------------------------------------
# Health checks
# ---------------------------------------------------------------------------


async def check_db(db_path: str) -> dict[str, str]:
    """Check database connectivity and writability."""
    try:
        p = pathlib.Path(db_path)
        db_dir = p.parent

        # Check directory exists and is writable
        if not db_dir.is_dir():
            return {"status": "error", "detail": f"Directory does not exist: {db_dir}"}
        if not os.access(str(db_dir), os.W_OK):
            return {"status": "error", "detail": f"Directory is not writable: {db_dir}"}

        # Check file is writable if it already exists
        if p.exists() and not os.access(str(p), os.W_OK):
            return {
                "status": "error",
                "detail": f"Database file is not writable: {db_path}",
            }

        async with aiosqlite.connect(db_path) as db:
            # Read-only probe: never acquire a SQLite write lock (BEGIN IMMEDIATE)
            # from unauthenticated /api/health or /metrics requests. Reading
            # sqlite_master under query_only=ON verifies connectivity and a
            # non-corrupt schema without contending with writers; filesystem
            # writability was checked above.
            await db.execute("PRAGMA query_only = ON")
            async with db.execute("SELECT 1 FROM sqlite_master LIMIT 1") as cursor:
                await cursor.fetchone()
        return {"status": "ok"}
    except (aiosqlite.Error, OSError) as exc:
        # health check must return status, not raise
        return {"status": "error", "detail": str(exc)}


def read_data_usage(db_path: str) -> tuple[int, int] | None:
    """Return (used_bytes, capacity_bytes) for the filesystem backing db_path.

    One statvfs on the directory that holds the database. The probe is
    storage-agnostic: it measures whichever filesystem holds the data
    directory — a PVC, a Docker volume, a bind mount or a plain directory.
    Never raises; returns None when the probe fails so the caller can omit
    the gauges.
    """
    try:
        usage = shutil.disk_usage(pathlib.Path(db_path).parent)
    except OSError:
        logger.debug("Failed to read data usage for %s", db_path, exc_info=True)
        return None
    logger.debug(
        "Data usage for %s: %d used of %d bytes", db_path, usage.used, usage.total
    )
    return (usage.used, usage.total)


async def _check_http_service(
    url: str,
    *,
    verify_ssl: bool = True,
    headers: dict[str, str] | None = None,
    ok_below: int = 500,
) -> dict[str, str]:
    """Probe an HTTP service and return a health status dict.

    Args:
        url: URL to GET.
        verify_ssl: Whether to verify TLS certificates.
        headers: Optional request headers (e.g. auth).
        ok_below: Status codes below this value are considered healthy.

    Returns ``{"status": "ok"}``, ``{"status": "degraded", ...}``, or
    ``{"status": "error", ...}``.  Never raises.
    """
    try:
        async with httpx.AsyncClient(verify=verify_ssl, timeout=5.0) as client:
            resp = await client.get(url, headers=headers or {})
            if resp.status_code < ok_below:
                return {"status": "ok"}
            return {"status": "degraded", "detail": f"HTTP {resp.status_code}"}
    except (httpx.HTTPError, OSError, TimeoutError) as exc:
        # health check must return status, not raise
        return {"status": "error", "detail": str(exc)}


async def check_jenkins(settings: Any) -> dict[str, str]:
    """Check Jenkins reachability (lightweight HEAD/GET to base URL)."""
    if not settings.jenkins_url:
        return {"status": "not_configured"}
    return await _check_http_service(
        settings.jenkins_url, verify_ssl=settings.jenkins_ssl_verify
    )


async def check_ai_provider() -> dict[str, str]:
    """Check that an AI provider is configured and sidecar is reachable."""
    from rootcoz.config import get_settings

    settings = get_settings()
    provider = settings.ai_provider
    model = settings.ai_model
    config_issues = []
    error_issues = []

    if not provider:
        config_issues.append("AI_PROVIDER not set")
    if not model:
        config_issues.append("AI_MODEL not set")

    # Check sidecar health using shared helper. The probe URL follows the
    # effective listener: SIDECAR_URL when configured (the entrypoint and
    # _derive_sidecar_url_from_port keep it in sync with a DB sidecar_port
    # override), else SIDECAR_PORT — never a hardcoded port.
    sidecar_port = os.getenv("SIDECAR_PORT", "").strip() or "9100"
    sidecar_base = os.getenv("SIDECAR_URL", "").strip() or (
        f"http://127.0.0.1:{sidecar_port}"
    )
    sidecar_url = f"{sidecar_base.rstrip('/')}/health"
    sidecar_result = await _check_http_service(sidecar_url, ok_below=300)
    if sidecar_result["status"] == "error":
        error_issues.append(f"Sidecar unreachable: {sidecar_result.get('detail', '')}")
    elif sidecar_result["status"] == "degraded":
        error_issues.append(f"Sidecar unhealthy ({sidecar_result.get('detail', '')})")

    if error_issues:
        all_issues = config_issues + error_issues
        return {"status": "error", "detail": "; ".join(all_issues)}
    if config_issues:
        return {"status": "not_configured", "detail": "; ".join(config_issues)}
    return {"status": "ok", "provider": provider, "model": model}


async def check_reportportal(settings: Any) -> dict[str, str]:
    """Check Report Portal reachability, token validity, and project access.

    Uses the launch listing endpoint (``/api/v1/{project}/launch?page.size=1``)
    instead of the deprecated ``/api/v1/user`` so the health check also
    verifies that the configured project is accessible.
    """
    if not settings.reportportal_enabled:
        return {"status": "not_configured"}
    token = (
        settings.reportportal_api_token.get_secret_value()
        if settings.reportportal_api_token
        else ""
    )
    project = settings.reportportal_project or ""
    if not project:
        return {"status": "error", "detail": "REPORTPORTAL_PROJECT is not set"}
    return await _check_http_service(
        f"{settings.reportportal_url.rstrip('/')}/api/v1/{project}/launch?page.size=1",
        verify_ssl=settings.reportportal_verify_ssl,
        headers={"Authorization": f"Bearer {token}"},
        ok_below=400,
    )


# ---------------------------------------------------------------------------
# Sidecar component versions
# ---------------------------------------------------------------------------

# The sidecar runs in the same container as the backend, with its npm tree at a
# fixed path. Outside the container (dev), fall back to the repo checkout copy.
_SIDECAR_DIR_CANDIDATES = (
    pathlib.Path("/app/sidecar-helper"),
    pathlib.Path(__file__).resolve().parents[2] / "sidecar-helper",
)

# key -> npm package name exposed under /api/admin/component-versions "components"
_SIDECAR_COMPONENT_PACKAGES = {
    "pi": "@earendil-works/pi-coding-agent",
    "pi_sidecar": "@myk-org/pi-sidecar",
    "pi_vertex_claude": "@myk-org/pi-vertex-claude",
}

_component_versions_cache: dict[str, Any] | None = None


def _compute_component_versions() -> dict[str, Any]:
    """Read installed sidecar component versions from manifests and PATH."""
    versions: dict[str, Any] = {}
    node_modules = next(
        (
            d / "node_modules"
            for d in _SIDECAR_DIR_CANDIDATES
            if (d / "node_modules").is_dir()
        ),
        None,
    )
    if node_modules is not None:
        for key, pkg_name in _SIDECAR_COMPONENT_PACKAGES.items():
            try:
                manifest = json.loads(
                    (node_modules / pkg_name / "package.json").read_text()
                )
                # Valid JSON that is not an object (null, [], "...") has no
                # version mapping — report the component as unavailable.
                versions[key] = (
                    manifest.get("version") if isinstance(manifest, dict) else None
                )
            except OSError, ValueError:
                versions[key] = None
    else:
        versions.update(dict.fromkeys(_SIDECAR_COMPONENT_PACKAGES))

    for key, binary in (("node", "node"),):
        if shutil.which(binary) is None:
            versions[key] = None
            continue
        try:
            out = subprocess.run(
                [binary, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            ).stdout.strip()
            versions[key] = out.removeprefix("v") or None
        except OSError, subprocess.TimeoutExpired:
            versions[key] = None
    return versions


async def get_component_versions() -> dict[str, Any]:
    """Return installed AI-sidecar component versions (cached for process lifetime)."""
    global _component_versions_cache
    if _component_versions_cache is None:
        _component_versions_cache = await asyncio.to_thread(_compute_component_versions)
    return _component_versions_cache


# Audit writes that failed since process start (#379). A missing audit row is a
# compliance hole, not a transient warning, so it is counted here and surfaced
# in /api/health and /metrics instead of only in a log line.
_audit_write_failures = 0
# One lock for both in-process audit counters (write failures, suppressed
# auth events); they are only ever incremented together-held.
_audit_counters_lock = threading.Lock()


def record_audit_write_failure() -> int:
    """Count one failed audit write; return the new process-lifetime total."""
    global _audit_write_failures
    with _audit_counters_lock:
        _audit_write_failures += 1
        return _audit_write_failures


# Auth-failure events the volume guard dropped since process start (#379). A
# brute-force run must not fill the trail, but a silent drop would hide the
# attack, so the count is surfaced in health next to the write failures.
_audit_suppressed_auth_events = 0
# username -> (window_start_monotonic, suppressed in that window)
_audit_auth_suppression_windows: dict[str, tuple[float, int]] = {}
_AUDIT_AUTH_SUPPRESSION_WINDOW_SECONDS = 60
# Hard cap on tracked usernames: a flood of fresh junk names must not grow
# process memory without bound (the count above still records every drop).
_AUDIT_AUTH_SUPPRESSION_MAX_ACTORS = 1000


def record_audit_auth_suppression(actor: str, limit: int) -> int:
    """Count one throttled auth-failure row; log one summary line per window.

    Returns the new process-lifetime suppressed total. The per-actor window
    keeps the log honest without a line per attempt: the first drop of each
    minute explains itself, the rest are counted into the next summary. An
    entry is pruned one window *after* its own window rolled, so another
    actor's roll can never erase the count this actor's next summary reports;
    an entry whose actor is gone for longer than that is dropped. Tracking
    state is capped at ``_AUDIT_AUTH_SUPPRESSION_MAX_ACTORS`` (oldest windows
    dropped first), so a flood of distinct usernames cannot grow memory without
    bound.
    """
    global _audit_suppressed_auth_events
    now = time.monotonic()
    with _audit_counters_lock:
        _audit_suppressed_auth_events += 1
        total = _audit_suppressed_auth_events
        windows = _audit_auth_suppression_windows
        window_start, seen = windows.get(actor, (0.0, 0))
        if now - window_start < _AUDIT_AUTH_SUPPRESSION_WINDOW_SECONDS:
            windows[actor] = (window_start, seen + 1)
            return total
        # A window change is the only touch that adds an entry: drop the
        # entries whose window rolled more than one window ago first. The extra
        # window is deliberate: the count of the window that just ended is what
        # this actor's next summary reports, so another actor's roll must not
        # take it away.
        for name in [
            name
            for name, (started, _) in windows.items()
            if now - started >= 2 * _AUDIT_AUTH_SUPPRESSION_WINDOW_SECONDS
        ]:
            del windows[name]
        windows[actor] = (now, 1)
        # Dicts keep insertion order and every window is the same length, so
        # the front holds the oldest window: dropping from it bounds memory.
        while len(windows) > _AUDIT_AUTH_SUPPRESSION_MAX_ACTORS:
            del windows[next(iter(windows))]
    # Fully formatted on purpose: the wording is what log consumers match on.
    # ``dedup_exempt`` keeps a summary that repeats a previous window's text.
    logger.warning(
        f"[AUDIT] Auth-failure volume guard: suppressing further stored audit"
        f" rows for '{actor}' beyond {limit} per minute"
        f" (previous window dropped {seen})",
        extra={"dedup_exempt": True},
    )
    return total


def audit_health_check() -> dict[str, Any]:
    """Health entry for the audit trail: degraded once a write has failed."""
    failures = _audit_write_failures
    return {
        "status": "degraded" if failures else "ok",
        "write_failures": failures,
        "suppressed_auth_events": _audit_suppressed_auth_events,
    }


_HEALTH_CACHE_TTL_SECONDS = 5.0
_HEALTH_CHECK_TIMEOUT = 6.0


@dataclass(frozen=True, slots=True)
class _HealthProbeCacheEntry:
    """Cached dependency probe results for a specific settings/db_path key."""

    key: tuple[Any, ...]
    probes: dict[str, dict[str, Any]]
    fetched_at: float


_health_cache_state_lock = threading.Lock()
_health_probe_cache: _HealthProbeCacheEntry | None = None
_health_cache_generation = 0
_health_cache_locks: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Lock
] = weakref.WeakKeyDictionary()


def _get_health_cache_lock() -> asyncio.Lock:
    """Return the single-flight asyncio.Lock bound to the running event loop."""
    loop = asyncio.get_running_loop()
    lock = _health_cache_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _health_cache_locks[loop] = lock
    return lock


def _health_cache_key(settings: Any, db_path: str) -> tuple[Any, ...]:
    """Build a secret-free cache key for dependency health probes."""
    return (
        db_path,
        getattr(settings, "jenkins_url", ""),
        bool(getattr(settings, "jenkins_ssl_verify", True)),
        bool(getattr(settings, "reportportal_enabled", False)),
        getattr(settings, "reportportal_url", ""),
        getattr(settings, "reportportal_project", ""),
        bool(getattr(settings, "reportportal_verify_ssl", True)),
        getattr(settings, "ai_provider", ""),
        getattr(settings, "ai_model", ""),
        os.getenv("SIDECAR_URL", "").strip(),
        os.getenv("SIDECAR_PORT", "").strip(),
    )


def clear_health_cache() -> None:
    """Invalidate the cached health dependency probes.

    Bumps the cache generation so any probe already in flight will not publish
    a stale result once it finishes.
    """
    global _health_probe_cache, _health_cache_generation
    with _health_cache_state_lock:
        _health_probe_cache = None
        _health_cache_generation += 1
        generation = _health_cache_generation
    logger.debug("Cleared health probe cache (generation=%d)", generation)


def _get_cached_probes(key: tuple[Any, ...]) -> dict[str, dict[str, Any]] | None:
    """Return fresh cached probe results for key, or None on miss/expiry."""
    now = time.monotonic()
    with _health_cache_state_lock:
        entry = _health_probe_cache
        if (
            entry is not None
            and entry.key == key
            and (now - entry.fetched_at) < _HEALTH_CACHE_TTL_SECONDS
        ):
            return entry.probes
    return None


async def _run_dependency_probes(
    settings: Any, db_path: str
) -> dict[str, dict[str, Any]]:
    """Run all external/DB health probes concurrently with a bounded timeout."""
    try:
        db_check, jenkins_check, ai_check, rp_check = await asyncio.wait_for(
            asyncio.gather(
                check_db(db_path),
                check_jenkins(settings),
                check_ai_provider(),
                check_reportportal(settings),
                return_exceptions=True,
            ),
            timeout=_HEALTH_CHECK_TIMEOUT,
        )
    except TimeoutError:
        _timeout_result: dict[str, Any] = {
            "status": "error",
            "detail": "health check timed out",
        }
        db_check = jenkins_check = ai_check = rp_check = _timeout_result

    def _safe(result: Any) -> dict[str, Any]:
        if isinstance(result, Exception):
            return {"status": "error", "detail": str(result)}
        return result

    return {
        "database": _safe(db_check),
        "jenkins": _safe(jenkins_check),
        "ai_provider": _safe(ai_check),
        "reportportal": _safe(rp_check),
    }


async def _get_dependency_probes(
    settings: Any, db_path: str
) -> dict[str, dict[str, Any]]:
    """Return dependency probe results using single-flight coalescing and a short TTL."""
    global _health_probe_cache
    cache_key = _health_cache_key(settings, db_path)

    cached = _get_cached_probes(cache_key)
    if cached is not None:
        logger.debug("Health probe cache hit (fast path)")
        return {name: dict(result) for name, result in cached.items()}

    async with _get_health_cache_lock():
        cached = _get_cached_probes(cache_key)
        if cached is not None:
            logger.debug("Health probe cache hit (coalesced waiter)")
            return {name: dict(result) for name, result in cached.items()}

        with _health_cache_state_lock:
            start_generation = _health_cache_generation

        logger.debug(
            "Running health dependency probes (generation=%d)", start_generation
        )
        probes = await _run_dependency_probes(settings, db_path)

        with _health_cache_state_lock:
            if _health_cache_generation == start_generation:
                _health_probe_cache = _HealthProbeCacheEntry(
                    key=cache_key,
                    probes=probes,
                    fetched_at=time.monotonic(),
                )
            else:
                logger.debug(
                    "Skipped caching health probes from stale generation %d (current=%d)",
                    start_generation,
                    _health_cache_generation,
                )

        return {name: dict(result) for name, result in probes.items()}


async def build_health_response(settings: Any, db_path: str) -> dict[str, Any]:
    """Build full health response with checks and error rates.

    Returns a dict with:
    - status: "healthy", "degraded", or "unhealthy"
    - checks: results from individual dependency checks
    - error_rates: current rolling-window error statistics

    Dependency probes (database, Jenkins, sidecar/AI provider, ReportPortal)
    are coalesced behind a single-flight lock and cached for
    ``_HEALTH_CACHE_TTL_SECONDS`` so unauthenticated /api/health and /metrics
    bursts share one probe run. Cheap in-process checks (audit, result_json,
    uptime, error rates) are always evaluated fresh.

    Component versions are intentionally NOT included here: /api/health is
    public (unauthenticated) and exact versions aid fingerprinting. Admins
    get them via GET /api/admin/component-versions.
    """
    checks = await _get_dependency_probes(settings, db_path)
    # In-process state, no probe needed; a degraded entry makes the whole
    # response degraded without turning /api/health into a 503.
    checks["audit"] = audit_health_check()
    # Rows a startup scan could not decode (a build with result_json compression
    # wrote them). Degraded data, not a liveness failure: 200 with status
    # "degraded", never 503. Reads as {"status": "ok", "undecodable_rows": 0}
    # when nothing was skipped.
    from rootcoz import storage  # local: monitoring takes db_path, stays DB-free

    undecodable = storage.undecodable_result_count()
    checks["result_json"] = {
        "status": "degraded" if undecodable else "ok",
        "undecodable_rows": undecodable,
    }

    # Determine overall status. The sidecar is a hard dependency — every AI
    # feature routes through it and the container entrypoint tears the
    # whole container down when it dies — so an unreachable sidecar is
    # unhealthy (503), not degraded: deployment startup probes rely on
    # /api/health failing while the sidecar is down, without depending on
    # the sidecar's (possibly overridden) listener port.
    statuses = [c["status"] for c in checks.values()]
    if checks["database"]["status"] == "error" or (
        checks["ai_provider"]["status"] == "error"
    ):
        overall = "unhealthy"
    elif any(s == "error" for s in statuses) or any(s == "degraded" for s in statuses):
        overall = "degraded"
    else:
        overall = "healthy"

    return {
        "status": overall,
        "uptime_seconds": round(time.monotonic() - _APP_STARTED_AT, 3),
        "version": _get_app_version(),
        "checks": checks,
        "error_rates": error_tracker.snapshot_all(),
    }


# ---------------------------------------------------------------------------
# Startup config validation
# ---------------------------------------------------------------------------


@dataclass
class _ConfigFinding:
    """A single startup configuration finding with severity."""

    severity: str  # "error" or "warning"
    message: str


@dataclass
class StartupConfigResult:
    """Structured result from startup configuration validation."""

    findings: list[_ConfigFinding]

    @property
    def errors(self) -> list[str]:
        return [f.message for f in self.findings if f.severity == "error"]

    @property
    def warnings(self) -> list[str]:
        return [f.message for f in self.findings if f.severity == "warning"]


def validate_startup_config() -> StartupConfigResult:
    """Validate configuration at startup and return structured results.

    Returns a StartupConfigResult with findings categorised by severity.
    - 'error': critical issues (e.g. missing DB directory)
    - 'warning': optional integrations not configured
    Does NOT raise — startup should continue even with errors.
    """
    findings: list[_ConfigFinding] = []

    # AI provider (optional — can be passed per-request)
    from rootcoz.config import get_settings

    settings = get_settings()
    provider = settings.ai_provider
    model = settings.ai_model
    if not provider:
        findings.append(
            _ConfigFinding(
                "warning",
                "AI_PROVIDER is not set. Analysis requests will require ai_provider in the request body.",
            )
        )
    if not model:
        findings.append(
            _ConfigFinding(
                "warning",
                "AI_MODEL is not set. Analysis requests will require ai_model in the request body.",
            )
        )

    # Database path (critical)
    db_path = os.getenv("DB_PATH", "/data/results.db")
    db_dir = os.path.dirname(db_path) or "."
    if db_dir and not os.path.isdir(db_dir):
        findings.append(
            _ConfigFinding(
                "error",
                f"DB_PATH directory does not exist: {db_dir}. "
                "The database will be created but the parent directory must exist.",
            )
        )

    # Encryption key (critical for production)
    if not os.getenv("ROOTCOZ_ENCRYPTION_KEY"):
        findings.append(
            _ConfigFinding(
                "warning",
                "ROOTCOZ_ENCRYPTION_KEY is not set. A file-based key will be auto-generated. "
                "Set this env var for production deployments.",
            )
        )

    # Slack webhook (optional integration)
    slack_url = (
        settings.slack_webhook_url.get_secret_value()
        if settings.slack_webhook_url
        else ""
    )
    if slack_url and not slack_url.startswith("https://"):
        findings.append(
            _ConfigFinding(
                "warning",
                "SLACK_WEBHOOK_URL does not start with https://. "
                "Slack webhooks should use HTTPS.",
            )
        )

    # SMTP config partial check (optional integration)
    smtp_host = settings.smtp_host
    alert_email_to = settings.alert_email_to
    if smtp_host and not alert_email_to:
        findings.append(
            _ConfigFinding(
                "warning",
                "SMTP_HOST is set but ALERT_EMAIL_TO is not. Email alerts will not be sent.",
            )
        )
    if alert_email_to and not smtp_host:
        findings.append(
            _ConfigFinding(
                "warning",
                "ALERT_EMAIL_TO is set but SMTP_HOST is not. Email alerts will not be sent.",
            )
        )

    # Optional integration URLs (use settings — merged env + DB)
    if not settings.jenkins_url:
        findings.append(
            _ConfigFinding(
                "warning",
                "JENKINS_URL is not set. Jenkins-based analysis will require jenkins_url in the request body.",
            )
        )
    if not settings.jira_enabled:
        findings.append(
            _ConfigFinding(
                "warning",
                "Jira is not fully configured (no auth method selected or "
                "method fields missing). Jira enrichment will be disabled.",
            )
        )
    if not settings.reportportal_url:
        findings.append(
            _ConfigFinding(
                "warning",
                "REPORTPORTAL_URL is not set. Report Portal integration is disabled.",
            )
        )

    # Peer AI configs (optional)
    if not settings.peer_ai_configs:
        findings.append(
            _ConfigFinding(
                "warning",
                "PEER_AI_CONFIGS is not set. Peer analysis will be disabled unless provided per-request.",
            )
        )

    # Admin key (optional but recommended)
    if not settings.admin_key:
        findings.append(
            _ConfigFinding(
                "warning",
                "ADMIN_KEY is not set. Admin API access will require user-based admin authentication.",
            )
        )

    return StartupConfigResult(findings=findings)


# ---------------------------------------------------------------------------
# Alert throttling
# ---------------------------------------------------------------------------


class AlertThrottler:
    """Per-event-type cooldown to prevent alert storms.

    Tracks the last time an alert was sent for each event type and
    suppresses duplicates within the cooldown window.
    """

    def __init__(self, cooldown_seconds: float = 300.0) -> None:
        self.cooldown_seconds = cooldown_seconds
        self._last_sent: dict[str, float] = {}
        self._lock = threading.Lock()

    def should_alert(self, event_type: str) -> bool:
        now = time.monotonic()
        with self._lock:
            last = self._last_sent.get(event_type)
            if last is None or now - last >= self.cooldown_seconds:
                self._last_sent[event_type] = now
                return True
        return False

    def reset(self, event_type: str | None = None) -> None:
        with self._lock:
            if event_type:
                self._last_sent.pop(event_type, None)
            else:
                self._last_sent.clear()


# Singleton throttler
alert_throttler = AlertThrottler()


# ---------------------------------------------------------------------------
# Slack notifications
# ---------------------------------------------------------------------------


async def send_slack_alert(message: str, webhook_url: str | None = None) -> bool:
    """Send an alert to Slack via webhook.

    Args:
        message: Text message to send.
        webhook_url: Slack webhook URL. Falls back to the slack_webhook_url
            Server Setting (DB override over the SLACK_WEBHOOK_URL env default).

    Returns:
        True if sent successfully, False otherwise.
        Never raises — alerting failures are swallowed.
    """
    url = webhook_url
    if not url:
        from rootcoz.config import get_settings

        stored = get_settings().slack_webhook_url
        url = stored.get_secret_value() if stored else ""
    if not url:
        return False
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json={"text": message})
            if resp.status_code == 200:
                logger.debug("Slack alert sent successfully")
                return True
            logger.warning("Slack webhook returned HTTP %d", resp.status_code)
            return False
    except Exception:  # alerting failures must never propagate
        logger.debug("Failed to send Slack alert", exc_info=True)
        return False


# ---------------------------------------------------------------------------
# Email notifications
# ---------------------------------------------------------------------------


def send_email_alert(
    subject: str,
    body: str,
    *,
    smtp_host: str | None = None,
    smtp_port: int | None = None,
    smtp_user: str | None = None,
    smtp_password: str | None = None,
    smtp_from: str | None = None,
    alert_email_to: str | None = None,
) -> bool:
    """Send an email alert via SMTP.

    All parameters fall back to the SMTP Server Settings (DB override over
    the SMTP_* env defaults) when not provided.
    Never raises — alerting failures are swallowed.

    Returns:
        True if sent successfully, False otherwise.
    """
    try:
        from rootcoz.config import get_settings

        settings = get_settings()
        host = smtp_host or settings.smtp_host
        if not host:
            return False
        to_addr = alert_email_to or settings.alert_email_to
        if not to_addr:
            return False
        port = smtp_port or settings.smtp_port
        user = smtp_user or settings.smtp_user
        password = smtp_password or (
            settings.smtp_password.get_secret_value() if settings.smtp_password else ""
        )
        from_addr = smtp_from or settings.smtp_from or user or f"rootcoz@{host}"
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = from_addr
        msg["To"] = to_addr
        msg.set_content(body)
        with smtplib.SMTP(host, port, timeout=10) as smtp:
            if port == 587:
                smtp.starttls()
            if user and password:
                smtp.login(user, password)
            smtp.send_message(msg)
        logger.debug("Email alert sent successfully")
        return True
    except Exception:  # alerting failures must never propagate
        logger.debug("Failed to send email alert", exc_info=True)
        return False


async def send_email_alert_async(
    subject: str,
    body: str,
    **kwargs: Any,
) -> bool:
    """Async wrapper around send_email_alert (runs in thread pool)."""
    try:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, lambda: send_email_alert(subject, body, **kwargs)
        )
    except Exception:  # alerting failures must never propagate
        logger.debug("Failed to send async email alert", exc_info=True)
        return False


# ---------------------------------------------------------------------------
# Unified alert dispatch
# ---------------------------------------------------------------------------


async def dispatch_alert(
    event_type: str,
    message: str,
    *,
    subject: str | None = None,
    bypass_throttle: bool = False,
) -> None:
    """Send alert via all configured channels, respecting throttling.

    Args:
        event_type: Event type key for throttling (e.g. "high_error_rate").
        message: Alert message body.
        subject: Email subject line (defaults to event_type).
        bypass_throttle: Skip the per-event-type cooldown. The health monitor's
            state machine is its own dedup (it notifies on transitions only), and
            a time cooldown laid on top of it can drop a *recovery* — the very
            notice this is for.

    Never raises — all alerting failures are swallowed.
    """
    if not bypass_throttle and not alert_throttler.should_alert(event_type):
        logger.debug("Alert throttled for event_type=%s", event_type)
        return
    try:
        email_subject = subject or f"[rootcoz Alert] {event_type}"
        await asyncio.gather(
            send_slack_alert(message),
            send_email_alert_async(email_subject, message),
            return_exceptions=True,
        )
    except Exception:  # alerting failures must never propagate
        logger.debug("Failed to dispatch alert", exc_info=True)


# ---------------------------------------------------------------------------
# Prometheus metrics
# ---------------------------------------------------------------------------


def health_up_from_status(status: str) -> int:
    """Map a health status to the ``rootcoz_health_up`` gauge: only ``unhealthy`` is 0.

    ``degraded`` is up: a non-liveness probe failed (Jenkins, ReportPortal, the
    audit log or an undecodable row), and treating that as down would fire the
    health alert on every such degradation.
    """
    return 0 if status == "unhealthy" else 1


def render_prometheus_metrics(
    *,
    health_up: int | None = None,
    active_analyses: int | None = None,
    oldest_analysis_age_seconds: int | None = None,
    audit_write_failures: int | None = None,
    data_used_bytes: int | None = None,
    data_capacity_bytes: int | None = None,
    db_backup_metrics: dict[str, Any] | None = None,
) -> str:
    """Render metrics in Prometheus text exposition format.

    Args:
        health_up: 1 if healthy/degraded, 0 if unhealthy. When None the
            metric is omitted.
        active_analyses: Number of currently active (pending/running/waiting)
            analyses. When None the metric is omitted.
        oldest_analysis_age_seconds: Age of the longest-running analysis, from its
            analysis start. When None (nothing running, or the age could not be
            read) the metric is omitted — never a ``0`` that reads as "just started".
        audit_write_failures: Audit rows that could not be written since
            process start. When None the metric is omitted.
        data_used_bytes: Bytes used on the filesystem holding the data
            directory. When None the data-directory gauges are omitted.
        data_capacity_bytes: Capacity of that filesystem in bytes. When None
            (or 0 for the ratio) the corresponding gauge is omitted.

    Returns a string ready to serve from /metrics.
    """
    snap = error_tracker.snapshot()
    lines: list[str] = []

    lines.append("# HELP rootcoz_requests_total Total requests in the rolling window.")
    lines.append("# TYPE rootcoz_requests_total gauge")
    lines.append(f"rootcoz_requests_total {snap['total_requests']}")

    lines.append("# HELP rootcoz_errors_total Total errors in the rolling window.")
    lines.append("# TYPE rootcoz_errors_total gauge")
    lines.append(f"rootcoz_errors_total {snap['total_errors']}")

    lines.append("# HELP rootcoz_error_rate Error rate in the rolling window (0-1).")
    lines.append("# TYPE rootcoz_error_rate gauge")
    lines.append(f"rootcoz_error_rate {snap['error_rate']}")

    lines.append(
        "# HELP rootcoz_errors_by_class Errors by HTTP status class in the rolling window."
    )
    lines.append("# TYPE rootcoz_errors_by_class gauge")
    for cls, count in sorted(snap["error_counts"].items()):
        lines.append(f'rootcoz_errors_by_class{{status_class="{cls}"}} {count}')

    if health_up is not None:
        lines.append(
            "# HELP rootcoz_health_up Whether the application is healthy (1) or unhealthy (0)."
        )
        lines.append("# TYPE rootcoz_health_up gauge")
        lines.append(f"rootcoz_health_up {health_up}")

    if active_analyses is not None:
        lines.append(
            "# HELP rootcoz_active_analyses Number of currently active analyses."
        )
        lines.append("# TYPE rootcoz_active_analyses gauge")
        lines.append(f"rootcoz_active_analyses {active_analyses}")

    if oldest_analysis_age_seconds is not None:
        lines.append(
            "# HELP rootcoz_oldest_analysis_age_seconds Age of the longest-running "
            "analysis, measured from its analysis start."
        )
        lines.append("# TYPE rootcoz_oldest_analysis_age_seconds gauge")
        lines.append(
            f"rootcoz_oldest_analysis_age_seconds {oldest_analysis_age_seconds}"
        )

    if audit_write_failures is not None:
        lines.append(
            "# HELP rootcoz_audit_write_failures Audit rows that failed to persist since process start."
        )
        lines.append("# TYPE rootcoz_audit_write_failures gauge")
        lines.append(f"rootcoz_audit_write_failures {audit_write_failures}")

    if data_used_bytes is not None and data_capacity_bytes is not None:
        # The probe measures the filesystem that holds the data directory, so the same
        # series is correct for a PVC, a Docker volume, a bind mount or a plain
        # directory. On a shared node filesystem it may include other tenants' usage.
        lines.append(
            "# HELP rootcoz_data_used_bytes Bytes used on the filesystem holding the "
            "data directory (PVC, volume, bind mount or plain directory), not just "
            "RootCoz data and not the node disk."
        )
        lines.append("# TYPE rootcoz_data_used_bytes gauge")
        lines.append(f"rootcoz_data_used_bytes {data_used_bytes}")

        lines.append(
            "# HELP rootcoz_data_capacity_bytes Capacity of the filesystem holding the "
            "data directory (PVC, volume, bind mount or plain directory)."
        )
        lines.append("# TYPE rootcoz_data_capacity_bytes gauge")
        lines.append(f"rootcoz_data_capacity_bytes {data_capacity_bytes}")

        if data_capacity_bytes > 0:
            lines.append(
                "# HELP rootcoz_data_used_ratio Fraction of the filesystem holding the "
                "data directory that is used (0-1)."
            )
            lines.append("# TYPE rootcoz_data_used_ratio gauge")
            # Fixed four decimals, so the exposition never prints a bare "0.25".
            lines.append(
                f"rootcoz_data_used_ratio {data_used_bytes / data_capacity_bytes:.4f}"
            )

    if db_backup_metrics is not None:
        last_success_ts = db_backup_metrics.get("last_success_timestamp_seconds")
        if last_success_ts is not None:
            lines.append(
                "# HELP rootcoz_db_backup_last_success_timestamp_seconds "
                "Unix timestamp of the last successful scheduled or manual DB backup."
            )
            lines.append(
                "# TYPE rootcoz_db_backup_last_success_timestamp_seconds gauge"
            )
            lines.append(
                f"rootcoz_db_backup_last_success_timestamp_seconds {float(last_success_ts):.3f}"
            )

        last_status = db_backup_metrics.get("last_status")
        if last_status is not None:
            lines.append(
                "# HELP rootcoz_db_backup_last_status "
                "Status of the most recent DB backup run (1 = success, 0 = failure)."
            )
            lines.append("# TYPE rootcoz_db_backup_last_status gauge")
            lines.append(f"rootcoz_db_backup_last_status {int(last_status)}")

        failures_total = db_backup_metrics.get("failures_total")
        if failures_total is not None:
            lines.append(
                "# HELP rootcoz_db_backup_failures_total "
                "Total number of failed scheduled or manual DB backup runs."
            )
            lines.append("# TYPE rootcoz_db_backup_failures_total counter")
            lines.append(f"rootcoz_db_backup_failures_total {int(failures_total)}")

        stored_count = db_backup_metrics.get("stored_count")
        if stored_count is not None:
            lines.append(
                "# HELP rootcoz_db_backup_stored_count "
                "Number of verified DB backups currently stored at the active destination."
            )
            lines.append("# TYPE rootcoz_db_backup_stored_count gauge")
            lines.append(f"rootcoz_db_backup_stored_count {int(stored_count)}")

        stored_bytes = db_backup_metrics.get("stored_bytes")
        if stored_bytes is not None:
            lines.append(
                "# HELP rootcoz_db_backup_stored_bytes "
                "Total bytes of verified DB backups stored at the active destination."
            )
            lines.append("# TYPE rootcoz_db_backup_stored_bytes gauge")
            lines.append(f"rootcoz_db_backup_stored_bytes {int(stored_bytes)}")

    lines.append("")
    return "\n".join(lines)
