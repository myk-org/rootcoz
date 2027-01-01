"""Shared fixtures for rootcoz tests."""

import asyncio
import atexit
import datetime
import logging
import os
import shutil
import sys
import tempfile
import types
from collections.abc import Awaitable, Callable, Generator, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

# pi_sidecar_client reads PI_SIDECAR_LOG_LEVEL at import time and passes the
# raw value to logging.setLevel(); Python >=3.12 rejects lowercase level names
# such as "debug". Normalize before that import runs.
os.environ["PI_SIDECAR_LOG_LEVEL"] = (
    os.environ.get("PI_SIDECAR_LOG_LEVEL", "INFO").upper() or "INFO"
)

# Pin DB_PATH to a throw-away directory before any rootcoz import: the import-time
# logging wiring derives the log file from it, so an exported DB_PATH would point the
# whole suite at a real data dir (and freeze storage.DB_PATH on a real database).
# Unconditional on purpose — setdefault would let an exported value win.
_TEST_DATA_DIR = tempfile.mkdtemp(prefix="rootcoz-tests-")
os.environ["DB_PATH"] = str(Path(_TEST_DATA_DIR) / "results.db")
atexit.register(shutil.rmtree, _TEST_DATA_DIR, True)

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from fastapi.testclient import TestClient
from pi_sidecar_client import AIResult

from rootcoz import analysis_slots, storage, temp_paths
from rootcoz.ai_client import _setup_usage_recorder
from rootcoz.cli.client import RootCozClient
from rootcoz.config import Settings
from rootcoz.models import (
    AnalysisDetail,
    AnalysisResult,
    AnalyzeRequest,
    FailureAnalysis,
    ProductBugReport,
)


def write_mtls_credentials(directory: Path) -> tuple[Path, Path, Path]:
    """Write a self-signed CA plus a client cert/key; return their paths.

    Real files are needed because the mTLS strategy now builds an
    ``ssl.SSLContext`` and loads the certificate chain itself.
    """
    now = datetime.datetime.now(datetime.UTC)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "rootcoz test CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    client_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    client_cert = (
        x509.CertificateBuilder()
        .subject_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "rootcoz test client")])
        )
        .issuer_name(ca_name)
        .public_key(client_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    ca_path = directory / "ca.pem"
    cert_path = directory / "client.crt"
    key_path = directory / "client.key"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(client_cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        client_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return ca_path, cert_path, key_path


@pytest.fixture(scope="session", autouse=True)
def _register_usage_recorder() -> None:
    """Ensure the pi-sidecar usage recorder is wired up for all tests."""
    _setup_usage_recorder()


@pytest.fixture(scope="session", autouse=True)
def _private_admin_artifact_root(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    """Give each worker its own admin-chat artifact tree.

    The product root is machine-global (``/tmp/rootcoz-admin-artifacts``) and
    clearing admin chat deletes a user's whole tree, so two workers writing and
    clearing the same path race: a save→download window in one worker loses its
    file to the other's clear (``test_download_artifact`` 404s). With
    ``--dist loadgroup`` and no ``xdist_group`` markers every test is its own
    xdist unit, so nothing keeps the artifact tests on one worker. pytest owns
    and removes ``tmp_path_factory``, which also stops the suite littering the
    machine's ``/tmp`` (#582).
    """
    from rootcoz import main

    original = main._ADMIN_ARTIFACTS_BASE
    main._ADMIN_ARTIFACTS_BASE = tmp_path_factory.mktemp("admin-artifacts")
    try:
        yield
    finally:
        main._ADMIN_ARTIFACTS_BASE = original


CLI_TEST_BASE_URL = "http://localhost:8700"

#: The product's machine-global admin-chat artifact root. No test may use it.
MACHINE_GLOBAL_ARTIFACT_ROOT = Path("/tmp/rootcoz-admin-artifacts")


class FakeSpnegoContext:
    """Records step() calls; emits a deterministic client token.

    Shared fake for the kerberos SPNEGO flow — no KDC exists in CI, so
    every kerberos test (auth unit tests and connection-endpoint tests
    alike) drives the real ``_KerberosAuth`` flow through this.
    """

    def __init__(self, record: dict[str, Any]) -> None:
        self._record = record

    def step(self, in_token: bytes | None) -> bytes:
        self._record["steps"].append(in_token)
        return b"client-token-" + (in_token or b"")


def fresh_spnego_record() -> dict[str, Any]:
    """A record dict shared by the fake spnego helpers."""
    return {"client_kwargs": [], "contexts": [], "steps": [], "keytabs": []}


def fake_spnego_module(record: dict[str, Any]) -> types.ModuleType:
    """A fake ``spnego`` module recording every client() construction."""

    class KerberosKeytab:
        def __init__(self, keytab: str, principal: str | None) -> None:
            record["keytabs"].append((keytab, principal))

    module = types.ModuleType("spnego")

    def client(**kwargs: Any) -> FakeSpnegoContext:
        record["client_kwargs"].append(kwargs)
        context = FakeSpnegoContext(record)
        record["contexts"].append(context)
        return context

    module.KerberosKeytab = KerberosKeytab
    module.client = client
    return module


def failing_spnego_module(exc: Exception) -> types.ModuleType:
    """A fake ``spnego`` whose client() raises *exc* (e.g. keytab open)."""

    class KerberosKeytab:
        def __init__(self, keytab: str, principal: str | None) -> None:
            pass

    module = types.ModuleType("spnego")

    def client(**kwargs: Any) -> FakeSpnegoContext:
        raise exc

    module.KerberosKeytab = KerberosKeytab
    module.client = client
    return module


# The host variables the app-under-test may legitimately see. An allowlist, never
# "real environment minus a denylist": a denylist leaks every credential the
# developer happens to export (JIRA_PAT, GEMINI_API_KEY, TESTS_REPO_TOKEN, ...)
# into TestClient(app), so the app then boots with real keys on a dev machine and
# behaves differently there than in CI. The denylist also has to be extended every
# time a credential is added to Settings, and nothing fails when someone forgets.
#
# HOME is deliberately absent: with DB_PATH unset, vapid/encryption fall back to
# ~/.local/share/rootcoz and would read the developer's real key files. TMPDIR
# covers the home-dir case there (the factories always set DB_PATH anyway).
HOST_ENV_ALLOWLIST = (
    "PATH",  # subprocess (git) lookups
    "TMPDIR",  # tempfile / sqlite spill files
    "TMP",  # ditto (Windows)
    "TEMP",  # ditto (Windows)
    "SYSTEMROOT",  # Windows temp dir resolution
    "LANG",  # locale-dependent formatting
    "LC_ALL",  # ditto
    "TZ",  # timestamp rendering
)


def host_env(**overrides: str) -> dict[str, str]:
    """Return the allowlisted host environment, with explicit overrides applied.

    Use this (never a copy of ``os.environ``) when handing an environment to the
    app under test via ``patch.dict(os.environ, ..., clear=True)``.
    """
    env = {k: os.environ[k] for k in HOST_ENV_ALLOWLIST if k in os.environ}
    env.update(overrides)
    return env


def build_test_env(**overrides: str) -> dict[str, str]:
    """Return baseline Jenkins env with per-test overrides applied.

    Shared by test_config.py, test_reportportal_config.py, and any test
    module that needs a minimal environment for ``Settings``.
    """
    base = {
        "JENKINS_URL": "https://jenkins.example.com",
        "JENKINS_USER": "testuser",
        "JENKINS_PASSWORD": "testpassword",  # pragma: allowlist secret
        "ADMIN_KEY": "test-admin-key-16chars",  # pragma: allowlist secret
        "ROOTCOZ_ENCRYPTION_KEY": "test-encryption-key-for-hmac",  # pragma: allowlist secret
        "REQUIRE_APPROVAL": "false",
    }
    base.update(overrides)
    return base


@pytest.fixture(autouse=True)
def _capture_reaper_logs(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """Put caplog on the reaper's own logger.

    It is a simple_logger child (``propagate=False``), so records never reach the
    root logger caplog listens on — without this the log assertions pass vacuously.
    Autouse in conftest because the startup reclaim tests assert per-tree reaper
    lines as well as its own. The duplicate filter is out of the way, not merely
    forgotten: the ``count(...) == 1`` assertions here count emits, and a filter
    that collapses a repeated line would turn a double emit into a passing one.
    """
    with capture_main_logs(
        caplog,
        level=logging.DEBUG,
        logger=temp_paths.logger,
        bypass_duplicate_filter=True,
    ):
        yield


@pytest.fixture(autouse=True)
def _reset_analysis_slots() -> Iterator[None]:
    """Leave no analysis slot or waiter behind for the next test (#544).

    Autouse suite-wide, not only in the limiter's own tests: a test that ends with
    a job still queued would otherwise hang the next one that needs a slot, and
    there is no per-test timeout to turn that into a failure.
    """
    analysis_slots.reset()
    try:
        yield
    finally:
        analysis_slots.reset()


@pytest.fixture
def slot_limit(monkeypatch: pytest.MonkeyPatch) -> Callable[[int], None]:
    """Set the analysis cap the slot limiter reads, without the real Settings cache."""

    def _set(limit: int) -> None:
        monkeypatch.setattr(
            analysis_slots,
            "get_settings",
            lambda: SimpleNamespace(max_concurrent_analyses=limit),
        )

    return _set


@pytest.fixture(autouse=True)
def _no_host_temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Aim the startup reclaim at ``tmp_path``, never at the host temp root.

    ``_reclaim_abandoned_workspaces`` is spawned from ``lifespan``, so it runs in
    every ``TestClient(app)`` test; on a machine that has run rootcoz the real
    temp root holds live chat workspaces this sweep would delete. The chat root is
    ``tmp_path`` itself — the base is a child of it, as in the product — so the
    chat tests that create symlink targets directly under ``tmp_path`` keep
    resolving inside the root.
    """
    from rootcoz.engine import chat

    base = tmp_path / "rootcoz"
    monkeypatch.setattr(temp_paths, "rootcoz_temp_base", lambda: base)
    monkeypatch.setattr(chat, "_tmp_root", lambda: tmp_path)
    return base


def forget_duplicate_history(logger: logging.Logger) -> None:
    """Clear the session-wide state the duplicate filter keeps per instance.

    The state outlives a test (one filter instance per logger and per handler,
    for the whole session), so a later test's identical line would be dropped.
    """
    for target in (logger, *logger.handlers):
        for log_filter in target.filters:
            vars(log_filter).pop("last_log", None)
            vars(log_filter).pop("repeated_number", None)


_MAIN_LOGGER = "rootcoz.main"
# How many open captures hold a logger. Nesting is real (autouse fixtures capture
# first), and ``Logger.addHandler`` refuses the duplicate attach while
# ``removeHandler`` does not refuse the mirrored detach.
_capture_depth: dict[logging.Logger, int] = {}


@contextmanager
def capture_main_logs(
    caplog: pytest.LogCaptureFixture,
    level: int = logging.WARNING,
    logger: str | logging.Logger | Iterable[str | logging.Logger] = _MAIN_LOGGER,
    *,
    bypass_duplicate_filter: bool = False,
) -> Generator[pytest.LogCaptureFixture]:
    """Capture ``rootcoz.main`` — or any simple_logger child — on its own handler.

    python-simple-logger sets ``propagate=False``, so caplog's root handler never
    sees these records; it is attached here instead and detached in the
    ``finally``, because ``caplog.handler`` is one session-wide instance: a test
    that leaves it attached to this logger would make every later capture here
    emit, and count, the same record twice (#513). ``propagate`` stays False for
    the same reason.

    The duplicate filter also remembers the last rendered line for the whole
    session and drops a repeat before any handler sees it, so an identical line
    another test logged would leave the capture empty and the assertion failing
    as if the product had not logged at all (#522).

    *logger* names another module's logger (or several) — every one of them is a
    ``propagate=False`` child, so each needs its own attach. *bypass_duplicate_filter*
    takes the filters off instead of just forgetting their state: an assertion that
    counts emits (``caplog.text.count(line) == 1``) must see a double emit, which a
    live filter would collapse into one line.

    Captures nest (an autouse fixture captures first), so the handler is detached
    only when the last open capture on that logger closes: an inner exit that took
    it would leave the outer capture empty, and every assertion after it vacuous.
    """
    named = (logger,) if isinstance(logger, (str, logging.Logger)) else tuple(logger)
    expanded: list[str | logging.Logger] = []
    for item in named:
        expanded.append(item)
        if item == _MAIN_LOGGER or (
            isinstance(item, logging.Logger) and item.name == _MAIN_LOGGER
        ):
            expanded.append("rootcoz.engine.chat_runtime")
    loggers = [
        logging.getLogger(item) if isinstance(item, str) else item for item in expanded
    ]
    handler_level = caplog.handler.level
    levels = {target: target.level for target in loggers}
    propagated = {target: target.propagate for target in loggers}
    filters = {target: list(target.filters) for target in loggers}
    for target in loggers:
        forget_duplicate_history(target)
        if bypass_duplicate_filter:
            for log_filter in filters[target]:
                target.removeFilter(log_filter)
        target.setLevel(level)
        target.propagate = False
        target.addHandler(caplog.handler)
        _capture_depth[target] = _capture_depth.get(target, 0) + 1
    caplog.handler.setLevel(level)
    try:
        yield caplog
    finally:
        caplog.handler.setLevel(handler_level)
        for target in loggers:
            _capture_depth[target] -= 1
            if _capture_depth[target] <= 0:
                # The outermost capture detaches — including a handler a leaking
                # test left behind (#513).
                del _capture_depth[target]
                target.removeHandler(caplog.handler)
            for log_filter in filters[target]:
                if log_filter not in target.filters:
                    target.addFilter(log_filter)
            target.setLevel(levels[target])
            target.propagate = propagated[target]
            # Entry alone is half the job: a line left remembered here would be
            # dropped for the next test on this worker, the same #522 symptom.
            forget_duplicate_history(target)


def make_test_client(
    handler: Callable[[httpx.Request], httpx.Response],
    username: str = "",
    api_key: str = "",
) -> RootCozClient:
    """Create a RootCozClient with a mock transport for testing.

    The mock httpx.Client is created with base_url set so that
    relative paths (e.g. "/health") resolve correctly.

    Shared by test_cli_client.py and test_reportportal_cli.py.
    """
    cookies = {}
    if username:
        cookies["rootcoz_username"] = username
    headers = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    mock_http = httpx.Client(
        transport=httpx.MockTransport(handler),
        base_url=CLI_TEST_BASE_URL,
        cookies=cookies,
        headers=headers,
    )
    client = RootCozClient(CLI_TEST_BASE_URL, username=username, api_key=api_key)
    client._client.close()
    client._client = mock_http
    return client


@pytest.fixture
def mock_env_vars() -> Generator[dict[str, str]]:
    """Provide minimal environment variables for Settings."""
    env = {
        "JENKINS_URL": "https://jenkins.example.com",
        "JENKINS_USER": "testuser",
        "JENKINS_PASSWORD": "testpassword",  # pragma: allowlist secret
    }
    with patch.dict(os.environ, env, clear=False):
        yield env


@pytest.fixture
def full_env_vars() -> Generator[dict[str, str]]:
    """Provide full environment variables including AI config."""
    env = {
        "JENKINS_URL": "https://jenkins.example.com",
        "JENKINS_USER": "testuser",
        "JENKINS_PASSWORD": "testpassword",  # pragma: allowlist secret
    }
    with patch.dict(os.environ, env, clear=False):
        yield env


@pytest.fixture
def settings(mock_env_vars: dict[str, str]) -> Settings:
    """Create Settings instance with mocked environment."""
    return Settings()


def make_app_client(temp_db_path: Path, env_overrides: dict[str, str] | None = None):
    """Generator factory to create a FastAPI TestClient with patched env and DB.

    Yields a ``TestClient`` instance with the given environment overrides
    applied on top of sensible defaults (admin key, encryption key, secure
    cookies off, approval off).  Clears the ``get_settings`` LRU cache on
    entry and exit.

    Usage in fixtures::

        @pytest.fixture
        def client(_init_db, temp_db_path):
            yield from make_app_client(temp_db_path)
    """
    from rootcoz.config import clear_db_settings_cache

    env: dict[str, str] = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "ADMIN_KEY": "test-admin-key-16chars",  # pragma: allowlist secret
        "ROOTCOZ_ENCRYPTION_KEY": "test-encryption-key-for-hmac",  # pragma: allowlist secret
        "SECURE_COOKIES": "false",
        "DB_PATH": str(temp_db_path),
        "REQUIRE_APPROVAL": "false",
    }
    if env_overrides:
        env.update(env_overrides)
    with patch.dict(os.environ, env, clear=True):
        clear_db_settings_cache()
        with patch.object(storage, "DB_PATH", temp_db_path):
            from rootcoz.main import app

            with TestClient(app) as c:
                yield c
    clear_db_settings_cache()


def admin_login(
    client,
    username: str = "admin",
    api_key: str = "test-admin-key-16chars",  # pragma: allowlist secret
):
    """Login as admin and return session cookies."""
    resp = client.post(
        "/api/auth/login", json={"username": username, "api_key": api_key}
    )
    assert resp.status_code == 200
    return resp.cookies


@pytest.fixture
async def initialized_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Use an isolated, schema-initialized DB for tests exercising AI persistence."""
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "results.db")
    await storage.init_db()


_SWEEP_NAMES = frozenset(
    {
        "_compress_stored_results",
        "backfill_results_denorm",
        "_derive_denorm_pages",
        "backfill_result_json_compression",
    }
)


def _task_name(task: asyncio.Task[Any]) -> str:
    """The coroutine name of a tracked task, for an assertion message."""
    return getattr(task.get_coro(), "__qualname__", "?")


def _tracked_tasks() -> set[asyncio.Task[Any]]:
    """Background work this process still tracks, without importing the app."""
    main = sys.modules.get("rootcoz.main")
    if main is not None:
        return set(main._background_tasks)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return set()  # no loop here: nothing of ours can be running
    return {t for t in asyncio.all_tasks() if _task_name(t) in _SWEEP_NAMES}


def assert_no_leaked_background_tasks(db_path: Path, before: set) -> None:
    """A test's database is removed only after the work that pins it has finished."""
    leaked = [
        t
        for t in _tracked_tasks() - before
        if not t.done() and not t.get_loop().is_closed()
    ]
    assert not leaked, (
        f"{db_path.name} is still owned by {len(leaked)} background task(s): "
        + ", ".join(_task_name(t) for t in leaked)
    )


# At shutdown the app waits for everything in ``main._background_tasks``. A fake task,
# or one of a second running app, never finishes in that event loop, so the test would
# wait for the whole ``SHUTDOWN_DRAIN_SECONDS`` (#912). The two checks below fail it.
_running_apps: list[Any] = []
_start_client, _stop_client = TestClient.__enter__, TestClient.__exit__


def _start_client_checked(self: TestClient) -> TestClient:
    """Refuse to start an app that is already running."""
    if any(app is self.app for app in _running_apps):
        pytest.fail(
            "This app is already running. A second client of it is TestClient(app) "
            "without `with`. For another environment, leave the first client before "
            "you start the next one."
        )
    client = _start_client(self)
    _running_apps.append(self.app)
    return client


def _stop_client_checked(self: TestClient, *args: Any) -> None:
    """Fail a test that left fake background tasks in the app."""
    _running_apps.remove(self.app)
    main = sys.modules.get("rootcoz.main")
    tracked = main._background_tasks if main and self.app is main.app else set()
    fakes = {t for t in tracked if not isinstance(t, asyncio.Task)}
    tracked -= fakes
    _stop_client(self, *args)
    if fakes and args[0] is None:  # never hide the test's own error
        pytest.fail(
            f"The app stopped with {len(fakes)} fake background task(s). A fake "
            "_spawn_background must return a real asyncio task."
        )


TestClient.__enter__ = _start_client_checked  # type: ignore[method-assign]
TestClient.__exit__ = _stop_client_checked  # type: ignore[method-assign]


@pytest.fixture
def temp_db_path() -> Generator[Path]:
    """Create a temporary database path for testing."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = Path(f.name)
    before = _tracked_tasks()  # what was already running when this test got the file
    yield db_path
    assert_no_leaked_background_tasks(db_path, before)
    if db_path.exists():
        db_path.unlink()


@pytest.fixture
def sample_analyze_request() -> AnalyzeRequest:
    """Create a sample analyze request for testing."""
    return AnalyzeRequest(
        job_name="my-job",
        build_number=123,
        tests_repo_url="https://github.com/example/repo",
    )


@pytest.fixture
def sample_failure_analysis() -> FailureAnalysis:
    """Create a sample failure analysis for testing."""
    return FailureAnalysis(
        test_name="test_login_success",
        error="AssertionError: Expected 200, got 500",
        analysis=AnalysisDetail(
            classification="PRODUCT BUG",
            affected_tests=["test_login_success"],
            details="The authentication service is returning an error.",
            product_bug_report=ProductBugReport(
                title="Login fails with valid credentials",
                severity="high",
                component="auth",
                description="Users cannot log in even with correct username and password",
                evidence="Error: Authentication service returned 500",
            ),
        ),
    )


@pytest.fixture
def sample_analysis_result(
    sample_failure_analysis: FailureAnalysis,
) -> AnalysisResult:
    """Create a sample analysis result for testing."""
    return AnalysisResult(
        job_id="test-job-123",
        job_name="my-job",
        build_number=123,
        jenkins_url="https://jenkins.example.com/job/my-job/123/",
        status="completed",
        summary="1 failure analyzed: 1 product bug found",
        ai_provider="claude",
        ai_model="test-model",
        failures=[sample_failure_analysis],
    )


class AdvancingClock:
    """Stand-in for a module's ``time``: sleeping advances a fake clock.

    Patch the module's own ``time`` attribute, never the real module's methods:
    ``monkeypatch.setattr(<module>, "time", AdvancingClock())``. ``step`` makes one
    sleep advance the clock by a fixed amount, for scripted pollers.
    """

    def __init__(self, step: float | None = None) -> None:
        self.now = 0.0
        self.step = step

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += self.step if self.step is not None else seconds


@pytest.fixture
def fake_clock() -> tuple[Callable[[], float], Callable[[float], Awaitable[None]]]:
    """Provide a controllable monotonic clock and async sleep for timer tests."""
    clock = AdvancingClock()

    async def sleep(seconds: float) -> None:
        clock.sleep(seconds)

    return clock.monotonic, sleep


@pytest.fixture
def mock_jenkins_client() -> MagicMock:
    """Create a mock Jenkins client."""
    mock = MagicMock()
    mock.get_build_console.return_value = (
        "Build started\nTest failed: test_example\nBuild finished"
    )
    mock.get_build_info_safe.return_value = {
        "result": "FAILURE",
        "building": False,
        "number": 123,
    }
    return mock


@pytest.fixture
def mock_ai() -> Generator[MagicMock]:
    """Mock the call_ai function."""
    with patch("rootcoz.engine.core.call_ai_once") as mock:
        mock.return_value = AIResult(
            success=True,
            text=(
                '{"classification": "CODE ISSUE", "affected_tests": ["test_example"],'
                ' "details": "The test failed due to a missing configuration.",'
                ' "code_fix": {"file": "tests/test_example.py", "line": "42",'
                ' "change": "Add the missing import statement"}}'
            ),
        )
        yield mock


@pytest.fixture(autouse=True)
def _clear_db_settings_cache():
    """Clear DB settings cache before each test to prevent state leakage."""
    from rootcoz.config import clear_db_settings_cache

    clear_db_settings_cache()
    yield
    clear_db_settings_cache()


@pytest.fixture(autouse=True)
def _restore_process_globals():
    """Undo the process-global leaks a test can leave for the next one.

    ``rootcoz.cli.main._state`` is module-global, so one ``--json`` invocation
    makes every later direct command call in the same worker print JSON. And
    ``tests/test_audit.py`` raises the ``rootcoz.main`` logger level to capture
    its log lines without lowering it again. The comment-enrichment cache is a
    60 s per-job dict, so a cached entry would hide the upstream calls the next
    test asserts on. Each only shows up depending on which tests share a
    worker, so reset them here rather than at call sites.
    """
    from rootcoz import main as rootcoz_main
    from rootcoz.cli import main as cli_main

    logger_level = rootcoz_main.logger.level
    cli_main._state.clear()
    rootcoz_main._enrichments_cache.clear()
    rootcoz_main._enrichments_inflight.clear()
    yield
    cli_main._state.clear()
    rootcoz_main._enrichments_cache.clear()
    rootcoz_main._enrichments_inflight.clear()
    rootcoz_main.logger.level = logger_level
    # Results retention keeps its throttle, its two retry sets and its in-flight
    # flag at module level, and a live re-analysis registry whose tasks a test
    # may leave registered. A stale stamp would silently disable the next test's
    # prune, so reset them all rather than at each call site.
    rootcoz_main._last_results_prune_at = 0.0
    rootcoz_main._results_retention_stuck_ids.clear()
    rootcoz_main._results_retention_cleanup_pending.clear()
    rootcoz_main._results_prune_in_flight = False
    rootcoz_main._failure_reanalysis_jobs.clear()


@pytest.fixture(autouse=True)
def _restore_audit_health_counters() -> Generator[None]:
    """Restore the in-process audit counters a test can leave behind.

    ``build_health_response`` reports ``degraded`` as soon as
    ``monitoring._audit_write_failures`` is non-zero, so a test whose audit
    write fails (any test hitting ``record_audit`` without a DB) flips
    ``test_build_health_response_healthy`` depending on which tests share its
    xdist worker. The same applies to the count of rows a startup scan could
    not decode. Snapshot and restore all of them around every test.
    """
    from rootcoz import monitoring, storage

    monitoring.clear_health_cache()
    failures = monitoring._audit_write_failures
    suppressed = monitoring._audit_suppressed_auth_events
    undecodable = set(storage._undecodable_result_ids)
    yield
    monitoring.clear_health_cache()
    monitoring._audit_write_failures = failures
    monitoring._audit_suppressed_auth_events = suppressed
    storage._undecodable_result_ids.clear()
    storage._undecodable_result_ids.update(undecodable)


_TEST_SIDECAR_CATALOG = [
    {"provider": provider, "id": model}
    for provider, model in (
        ("claude", "test-model"),
        ("claude", "opus"),
        ("claude", "claude-sonnet-4-20250514"),
        ("gemini", "test-model"),
        ("gemini", "m"),
        ("gemini", "pro"),
        ("gemini", "flash"),
        ("gemini", "gemini-2.5-flash"),
        ("cursor", "test-model"),
    )
]


@pytest.fixture(autouse=True)
def _mock_sidecar_calls():
    """Prevent ALL tests from hitting a real sidecar or any AI HTTP client.

    Patches every import site that can reach pi-sidecar (including
    ``rootcoz.ai_client`` bound names). Accidental AI calls raise
    AssertionError so tests fail loudly instead of talking to :9100.
    """

    def _deny_sidecar(*_a, **_kw):
        raise AssertionError(
            "Unexpected real sidecar/AI call in unit test — mock it explicitly"
        )

    from rootcoz import ai_client

    ai_client.update_model_catalog(_TEST_SIDECAR_CATALOG)
    mock_client = MagicMock()
    mock_client.delete_session = AsyncMock()
    mock_client.get_models = AsyncMock(return_value=_TEST_SIDECAR_CATALOG)
    mock_client.refresh_models = AsyncMock(return_value=_TEST_SIDECAR_CATALOG)
    mock_client.health = AsyncMock(return_value={"status": "ok"})
    mock_client.create_session = AsyncMock(return_value="mock-session")
    mock_client.prompt = AsyncMock(side_effect=_deny_sidecar)
    mock_client.abort = AsyncMock()

    # The server-keyed session path (a deployment provider key reaching chat)
    # posts through the raw client instead of ``create_session``. Stub it, or a
    # machine whose shell exports a provider key takes a different code path and
    # the suite fails on "'MagicMock' object can't be awaited".
    fake_session = MagicMock()
    fake_session.raise_for_status = MagicMock()
    fake_session.json = MagicMock(return_value={"session_id": "sess-123"})
    mock_client._client = MagicMock()
    mock_client._client.post = AsyncMock(return_value=fake_session)

    # Hermeticity: a provider key exported in the developer's shell must not
    # change which path the app takes. Blank every ambient ``*_API_KEY`` for the
    # duration of the test; tests that need one set it explicitly.
    ambient_keys = {name: "" for name in os.environ if name.endswith("_API_KEY")}

    deny_ai = AsyncMock(side_effect=_deny_sidecar)

    with (
        patch.dict(os.environ, ambient_keys),
        # --- clients (bound imports + package) ---
        patch("pi_sidecar_client.get_sidecar_client", return_value=mock_client),
        patch("rootcoz.engine.chat.get_sidecar_client", return_value=mock_client),
        patch("rootcoz.peer_analysis.get_sidecar_client", return_value=mock_client),
        # --- transcript runtime toggle (rootcoz.transcripts reaches the
        # sidecar through rootcoz.ai_client.get_sidecar_client, which must
        # NOT be patched globally — credential tests rely on the real
        # function. Neutralize at the transcripts boundary instead; tests
        # that exercise the real sync re-bind it (TestRuntimeSync). ---
        patch(
            "rootcoz.transcripts.sync_transcript_recording",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch(
            "rootcoz.transcripts.live_recording_enabled",
            new_callable=AsyncMock,
            return_value=None,
        ),
        # list_models is NOT stubbed: it runs against the mock client above
        # (get_models → []) so catalog/routing tests can still exercise it.
        # --- low-level AI calls inside ai_client ---
        patch("rootcoz.ai_client._call_ai", deny_ai),
        patch(
            "rootcoz.ai_client._list_models_raw",
            new_callable=AsyncMock,
            return_value=_TEST_SIDECAR_CATALOG,
        ),
        patch("rootcoz.ai_client.call_ai", deny_ai),
        patch("rootcoz.ai_client.call_ai_once", deny_ai),
        # --- call sites that import call_ai* by name ---
        patch("rootcoz.engine.chat.call_ai", deny_ai),
        patch("rootcoz.engine.core.call_ai_once", deny_ai),
        patch("rootcoz.engine.core.AI_RETRY_BACKOFF_SECONDS", 0.0),
        patch("rootcoz.peer_analysis.call_ai", deny_ai),
        patch("rootcoz.peer_analysis.call_ai_once", deny_ai),
        patch("pi_sidecar_client.call_ai", deny_ai),
        patch("pi_sidecar_client.call_ai_once", deny_ai),
        # --- health checks ---
        patch(
            "rootcoz.main.check_sidecar_available",
            new_callable=AsyncMock,
            return_value=(True, "mocked"),
        ),
        patch(
            "pi_sidecar_client.check_sidecar_available",
            new_callable=AsyncMock,
            return_value=(True, "mocked"),
        ),
    ):
        yield mock_client
    ai_client.update_model_catalog(None)


# ---------------------------------------------------------------------------
# Refused-session rigs (#423)
#
# A sidecar refuses to create a keyed session for a listed-but-undeclared model
# (it needs declared token limits), answering 400. Both chat routes must map
# that to a 422 instead of a 500, so the rig below drives a real Start down to
# ``create_session_safely`` with a sidecar stand-in that refuses.
# ---------------------------------------------------------------------------

REFUSAL_SECRET_KEY = "sk-live-never-echo-this"  # pragma: allowlist secret


@pytest.fixture
def refusal_secret_key() -> str:
    """The fake key the refusal rig stores, so a leak assertion cannot drift."""
    return REFUSAL_SECRET_KEY


@pytest.fixture
def refusing_sidecar():
    """Build a sidecar stand-in whose every session create answers one status."""

    def _build(status_code: int, *, json_body=None, raw_text: str = "") -> object:
        request = httpx.Request("POST", "http://sidecar.test/sessions")
        response = (
            httpx.Response(status_code, json=json_body, request=request)
            if json_body is not None
            else httpx.Response(status_code, text=raw_text, request=request)
        )

        class _Http:
            async def post(self, url, json=None):
                return response

        async def create_session(**kwargs):
            # The real client re-raises httpx.HTTPError untouched when no
            # api_key is supplied — the unkeyed create_session_safely branch.
            response.raise_for_status()
            return {"session_id": "never"}

        return SimpleNamespace(
            _client=_Http(), delete_session=AsyncMock(), create_session=create_session
        )

    return _build


@pytest.fixture
def install_start_rig(monkeypatch, tmp_path):
    """Wire a chat Start down to ``create_session_safely`` with a fake sidecar."""
    from rootcoz import ai_client, main, storage
    from rootcoz.config import Settings

    async def _install(*, credential_source, client, job_id, admin, header=None):
        from rootcoz.engine import chat, graft_http

        monkeypatch.setattr(storage, "DB_PATH", tmp_path / f"{job_id}-refusal.db")
        await storage.init_db()
        await storage.create_admin_user("alice")
        if not admin:
            await storage.save_result(
                job_id, "", "completed", {"status": "completed", "result": {}}
            )
        monkeypatch.setattr(main, "get_settings", lambda: Settings(ai_call_timeout=30))
        _install_common_chat_stubs(
            monkeypatch,
            workspace=tmp_path,
            header=header,
            credential_source=credential_source,
        )
        from rootcoz import ai_catalog

        monkeypatch.setattr(graft_http, "cloned_graph_roots", lambda workspace: {})
        monkeypatch.setattr(chat, "get_sidecar_client", lambda: client)
        monkeypatch.setattr(
            ai_catalog,
            "resolve_ai_selection",
            AsyncMock(
                return_value=ai_catalog.ResolvedAiSelection(
                    "openai", "undeclared", credential_source
                )
            ),
        )
        monkeypatch.setattr(ai_catalog, "check_server_provider_grant", AsyncMock())
        if credential_source == "user":
            await storage.update_user_ai_credential(
                "alice", "openai", REFUSAL_SECRET_KEY
            )
            monkeypatch.setattr(
                ai_client,
                "server_provider_key_with_generation",
                AsyncMock(return_value=(None, None)),
            )
            monkeypatch.setattr(
                ai_client,
                "supported_key_providers",
                AsyncMock(return_value=["openai"]),
            )
        else:
            monkeypatch.setattr(
                ai_client,
                "server_provider_key_with_generation",
                AsyncMock(return_value=(REFUSAL_SECRET_KEY, None)),
            )

    return _install


def _install_header(monkeypatch, header) -> None:
    """Choose what the internal-tools mint does inside a chat rig.

    ``None`` is today's stub — the mint answers ``""`` so a test about something
    else never reaches storage. ``"real"`` leaves the real helper in place, and a
    callable replaces it (a recording wrapper around the real helper, for a test
    that asserts what the mint returned).
    """
    from rootcoz import main

    if header is None:
        monkeypatch.setattr(main, "_create_ai_auth_header", AsyncMock(return_value=""))
    elif header == "real":
        return
    else:
        monkeypatch.setattr(main, "_create_ai_auth_header", header)


def _install_common_chat_stubs(
    monkeypatch, *, workspace, header, credential_source
) -> None:
    """Stub what every chat rig needs: no clone, no CI build, no credential lookup.

    Shared by ``install_start_rig`` and ``install_turn_rig`` so one edit reaches
    both; each rig adds only what its own path calls.
    """
    from rootcoz import ai_catalog, main
    from rootcoz.engine import chat
    from rootcoz.sources import chat_workspace

    monkeypatch.setattr(chat, "ensure_chat_workspace", lambda *a, **k: workspace)
    monkeypatch.setattr(chat, "clone_chat_repos", AsyncMock(return_value=False))
    monkeypatch.setattr(
        chat_workspace, "setup_ci_build_workspace", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        main,
        "_resolve_chat_credentials",
        AsyncMock(return_value=("", "", None, "", "")),
    )
    _install_header(monkeypatch, header)

    async def validate(provider, model, *, username=None):
        return ai_catalog.ResolvedAiSelection(provider, model, credential_source)

    monkeypatch.setattr(main, "_validate_catalog_selection", validate)


@contextmanager
def record_chat_pushes(
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[list[tuple[bool, None]]]:
    """Record, per ``notify_chat_changed`` call, whether the phase key was gone.

    ``set_chat_prep_phase`` notifies on every update, so "the listener fired" is
    true before the preparation does anything; the ending's push is the one that
    arrives with the phase already cleared. ``True`` marks that push.
    """
    from rootcoz import main

    seen: list[tuple[bool, None]] = []
    original = main.notify_chat_changed

    def record(job_id: str, username: str = "") -> None:
        seen.append((main._chat_prep_phases.get(f"{job_id}:{username}") is None, None))
        original(job_id, username=username)

    monkeypatch.setattr(main, "notify_chat_changed", record)
    try:
        yield seen
    finally:
        monkeypatch.setattr(main, "notify_chat_changed", original)


@pytest.fixture
def install_turn_rig(monkeypatch, tmp_path):
    """Wire one chat turn down to fakes, job chat or admin chat.

    ``header`` is the same knob ``install_start_rig`` takes (``None`` = the mint
    answers ``""``, ``"real"`` = the real helper, a callable = replace it), so a
    test can install the real mint and inject a storage fault behind it.
    """

    async def _install(
        *, admin: bool = False, header=None, workspace=None, credential_source="user"
    ):
        from rootcoz import main
        from rootcoz.engine import session_tools

        root = workspace
        if root is None:
            root = tmp_path / "workspace"
            root.mkdir(exist_ok=True)
        _install_common_chat_stubs(
            monkeypatch,
            workspace=root,
            header=header,
            credential_source=credential_source,
        )
        monkeypatch.setattr(
            session_tools,
            "build_session_tools",
            AsyncMock(return_value=SimpleNamespace(custom=[])),
        )
        monkeypatch.setattr(main, "_schedule_chat_index", lambda *a, **k: None)
        return root

    return _install


def principal_state(
    *,
    username: str = "",
    role: str = "reviewer",
    is_admin: bool | None = None,
    is_ai_session: bool = False,
    can_view_reports: bool | None = None,
    can_use_server_providers: bool = False,
    can_use_free_providers: bool = False,
    authenticated: bool | None = None,
    auth_session_token: str = "",
    auth_strategy: str = "",
    auth_provider: str | None = None,
    **extra: Any,
) -> SimpleNamespace:
    """Build a stub ``request.state`` carrying a typed :class:`Principal`."""
    from rootcoz.auth.principal import Principal

    resolved_admin = bool(is_admin) if is_admin is not None else False
    resolved_reports = (
        bool(can_view_reports) if can_view_reports is not None else resolved_admin
    )
    resolved_auth = bool(authenticated) if authenticated is not None else bool(username)
    principal = Principal(
        username=username,
        role=role,
        is_admin=resolved_admin,
        is_ai_session=is_ai_session,
        can_view_reports=resolved_reports,
        can_use_server_providers=can_use_server_providers,
        can_use_free_providers=can_use_free_providers,
        authenticated=resolved_auth,
        auth_session_token=auth_session_token,
        auth_strategy=auth_strategy,
        auth_provider=auth_provider,
    )
    return SimpleNamespace(principal=principal, **extra)
