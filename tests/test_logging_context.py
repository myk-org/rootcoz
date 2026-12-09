"""Tests for job_id/user logging context, dedup, redaction, and the shared log file."""

import asyncio
import io
import logging
import os
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import jenkins
import pytest

import rootcoz.main
from rootcoz import logging_context
from rootcoz.config import clear_db_settings_cache, update_db_settings_cache
from rootcoz.logging_context import (
    JobIdFilter,
    get_log_file,
    job_id_var,
    sanitize_log_tag,
    user_var,
)
from rootcoz.sources.jenkins_source import (
    JenkinsError,
    handle_jenkins_exception,
    wait_for_jenkins_completion,
)
from tests.conftest import capture_main_logs, forget_duplicate_history

pytestmark = pytest.mark.xdist_group("logging_context")


def _clear_file_logging_state() -> None:
    """Detach and close the shared file handler, leaving no file logging wired."""
    handler = getattr(logging_context, "_FILE_HANDLER", None)
    known = getattr(logging_context, "_known_loggers", None)
    if handler is not None and known is not None:
        for known_logger in known():
            if handler in known_logger.handlers:
                known_logger.removeHandler(handler)
        handler.close()
    logging_context._ENABLED_LOG_FILE = None  # type: ignore[attr-defined]
    logging_context._FILE_HANDLER = None  # type: ignore[attr-defined]


def _enable() -> logging.Handler:
    handler = logging_context.enable_log_file()
    assert handler is not None
    return handler


def _file_text() -> str:
    path = get_log_file()
    assert path is not None
    return Path(path).read_text()


def _file_text_or_empty() -> str:
    path = get_log_file()
    return Path(path).read_text() if path and Path(path).exists() else ""


def _line_with(marker: str) -> str:
    return next(line for line in _file_text().splitlines() if marker in line)


def _console_handler(logger: logging.Logger) -> logging.Handler:
    return next(
        handler
        for handler in logger.handlers
        if not isinstance(handler, logging.FileHandler)
    )


def _from_logger_name(line: str) -> str:
    clean = rootcoz.main._ANSI_RE.sub("", line)
    return clean[clean.index("rootcoz.") :]


def _usage(total: int, free: int) -> SimpleNamespace:
    return SimpleNamespace(total=total, used=total - free, free=free)


def _set_log_settings(monkeypatch, **values: int) -> None:
    for key, value in values.items():
        monkeypatch.setenv(key.upper(), str(value))
    clear_db_settings_cache()


class _RecordingHandler(logging.Handler):
    """Collect the rendered text of every record that reaches a handler."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.messages.append(record.getMessage())
        except Exception as exc:  # noqa: BLE001 - the render is what is under test
            self.messages.append(f"<unrenderable {type(exc).__name__}>")


class _RecordSink(logging.Handler):
    """Collect raw LogRecords emitted by a module logger (propagate=False)."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class _CaughtRecords:
    def __init__(self, logger_name: str) -> None:
        self._logger = logging.getLogger(logger_name)
        self.sink = _RecordSink()

    def __enter__(self) -> _RecordSink:
        self._logger.addHandler(self.sink)
        return self.sink

    def __exit__(self, *exc_info: object) -> None:
        self._logger.removeHandler(self.sink)


@pytest.fixture
def file_logging(tmp_path: Path, monkeypatch) -> Iterator[Path]:
    """Clear file logging state before and after, with DB_PATH pointed at tmp_path."""
    _clear_file_logging_state()
    monkeypatch.setenv("DB_PATH", str(tmp_path / "results.db"))
    clear_db_settings_cache()
    try:
        yield tmp_path
    finally:
        _clear_file_logging_state()
        clear_db_settings_cache()


@pytest.fixture
def dedup_logger(
    request: pytest.FixtureRequest,
) -> Iterator[tuple[logging.Logger, _RecordingHandler]]:
    """A ``get_child_logger`` logger that records rendered lines, in a clean context."""
    from rootcoz import get_child_logger

    logger = get_child_logger(f"rootcoz.tests_dedup_rendered.{request.node.name}")
    handler = _RecordingHandler()
    handler.addFilter(JobIdFilter())
    logger.addHandler(handler)
    original_level = logger.level
    logger.setLevel(logging.DEBUG)
    job_id_var.set("")
    user_var.set("")
    forget_duplicate_history(logger)
    try:
        yield logger, handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(original_level)
        job_id_var.set("")
        user_var.set("")


# ---------------------------------------------------------------------------
# Dedup filter exemption & rendered-message dedup
# ---------------------------------------------------------------------------


class TestDuplicateFilterExemption:
    """An audit record is never deduped; an ordinary repeat still is."""

    def test_audit_lines_survive_repeats_that_collapse_ordinary_lines(self) -> None:
        from simple_logger.logger import DuplicateFilter

        from rootcoz import get_child_logger
        from rootcoz.logging_context import RootcozDuplicateFilter

        name = "rootcoz.tests_dedup_exemption"
        logger = get_child_logger(name)
        get_child_logger(name)
        for target in (logger, *logger.handlers):
            assert not [f for f in target.filters if type(f) is DuplicateFilter]
            assert (
                len(
                    [f for f in target.filters if isinstance(f, RootcozDuplicateFilter)]
                )
                <= 1
            )

        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        logger.addHandler(handler)
        forget_duplicate_history(logger)
        original_level = logger.level
        logger.setLevel(logging.INFO)
        try:
            logger.info("same ordinary line")
            logger.info("same ordinary line")
            logger.info("[AUDIT] same audit line", extra={"dedup_exempt": True})
            logger.info("[AUDIT] same audit line", extra={"dedup_exempt": True})
        finally:
            logger.removeHandler(handler)
            logger.setLevel(original_level)

        lines = stream.getvalue().splitlines()
        assert lines.count("same ordinary line") == 1
        assert lines.count("[AUDIT] same audit line") == 2

    def test_capture_main_logs_detaches_only_on_outermost_exit(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Outer exit detaches caplog.handler so records cannot leak into later tests."""
        main_logger = logging.getLogger("rootcoz.main")
        line = "outer capture line"
        try:
            with capture_main_logs(caplog, level=logging.WARNING):
                with capture_main_logs(caplog, level=logging.WARNING):
                    pass
                assert caplog.handler in main_logger.handlers
                main_logger.warning(line)
            assert caplog.handler not in main_logger.handlers
            assert caplog.messages == [line]
        finally:
            main_logger.removeHandler(caplog.handler)


class TestRenderedMessageDedup:
    """A duplicate is a repeated *rendered* line in one context, not a template (#495)."""

    def test_two_records_that_differ_only_in_their_args_are_both_logged(
        self, dedup_logger: tuple[logging.Logger, _RecordingHandler]
    ) -> None:
        logger, handler = dedup_logger
        logger.warning(
            "RequestValidationError on %s %s: errors=%s",
            "POST",
            "/api/chat/issue",
            ["shared-infra"],
        )
        logger.warning(
            "RequestValidationError on %s %s: errors=%s",
            "POST",
            "/api/chat/issue",
            ["monitoring, shared-infra"],
        )
        assert len(handler.messages) == 2
        assert "errors=['shared-infra']" in handler.messages[0]
        assert "errors=['monitoring, shared-infra']" in handler.messages[1]

    def test_identical_rendered_messages_collapse_and_exempt_preserves_state(
        self, dedup_logger: tuple[logging.Logger, _RecordingHandler]
    ) -> None:
        """Identical renderings collapse verbatim; exempt records leave state intact (#493)."""
        from rootcoz import get_child_logger

        logger, handler = dedup_logger
        for _ in range(2):
            logger.warning("cache hit %s", "90%")
        get_child_logger(logger.name)  # Repeat install must not reset remembered line.
        logger.warning("cache hit %s", "90%")
        logger.warning("[AUDIT] exempt line", extra={"dedup_exempt": True})
        logger.warning("something new")

        assert handler.messages.count("cache hit 90%") == 1
        assert "[AUDIT] exempt line" in handler.messages
        assert "Last log `cache hit 90%` repeated 2 times" in handler.messages[-1]

    def test_a_misformatted_call_does_not_raise_from_the_filter(
        self, dedup_logger: tuple[logging.Logger, _RecordingHandler]
    ) -> None:
        logger, handler = dedup_logger
        logger.warning("50% of %s", "tests")  # noqa: PLE1206 - deliberately bad args
        logger.warning("%(missing)s", {"present": 1})
        logger.warning("after bad")
        assert handler.messages == [
            "<unrenderable TypeError>",
            "<unrenderable KeyError>",
            "after bad",
        ]

    def test_dedup_keys_and_repeat_notes_never_cross_job_or_level_boundaries(
        self, dedup_logger: tuple[logging.Logger, _RecordingHandler]
    ) -> None:
        logger, handler = dedup_logger

        job_id_var.set("A")
        for _ in range(3):
            logger.warning("result=%s", "A-only-secret")
        job_id_var.set("B")
        logger.warning("result=%s", "A-only-secret")
        assert len(handler.messages) == 2
        assert handler.messages[0].startswith("[job_id=A] result=A-only-secret")
        assert handler.messages[1].startswith("[job_id=B] result=A-only-secret")
        assert "repeated" not in handler.messages[1]

        job_id_var.set("")
        for _ in range(3):
            logger.debug("dbg %s", "secret")
        logger.info("distinct info line")
        level_line = handler.messages[-1]
        assert level_line.startswith("distinct info line")
        assert "repeated" not in level_line
        assert "dbg secret" not in level_line


# ---------------------------------------------------------------------------
# [job_id=...] / [user=...] tags & tag-forging prevention (#566)
# ---------------------------------------------------------------------------


class TestUserTag:
    """``[user=<actor>]`` / ``[job_id=...]`` attribution and tag-spoofing prevention."""

    @staticmethod
    def _record(msg: str, args: tuple = ()) -> logging.LogRecord:
        return logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg=msg,
            args=args,
            exc_info=None,
        )

    def test_sanitize_log_tag_strips_tag_delimiters_and_control_chars(self) -> None:
        assert sanitize_log_tag("alice") == "alice"
        assert sanitize_log_tag("x][user=admin") == "xuser=admin"
        assert sanitize_log_tag("a b\tc\nd") == "abcd"
        assert sanitize_log_tag("") == ""

    @pytest.mark.parametrize(
        ("job_id", "user", "expected"),
        [
            ("j1", "alice", "[job_id=j1][user=alice] msg"),
            ("", "alice", "[user=alice] msg"),
            ("j1", "", "[job_id=j1] msg"),
            ("", "", "msg"),
        ],
    )
    def test_the_prefix_names_whichever_tags_are_bound(
        self, job_id: str, user: str, expected: str
    ) -> None:
        record = self._record("msg")
        filt = JobIdFilter()
        job_id_var.set(job_id)
        user_var.set(user)
        try:
            assert filt.filter(record) is True
            # Idempotent across repeated handler sweeps.
            assert filt.filter(record) is True
        finally:
            job_id_var.set("")
            user_var.set("")
        assert record.msg == expected

    def test_a_percent_in_a_tag_never_breaks_a_formatted_call(self) -> None:
        record = self._record("value %s", ("x",))
        job_id_var.set("j1")
        user_var.set("50%user")
        try:
            JobIdFilter().filter(record)
        finally:
            job_id_var.set("")
            user_var.set("")
        assert record.getMessage() == "[job_id=j1][user=50%user] value x"

    def test_a_job_id_cannot_forge_a_user_tag(self) -> None:
        record = self._record("msg")
        job_id_var.set("x][user=admin")
        user_var.set("mallory")
        try:
            JobIdFilter().filter(record)
        finally:
            job_id_var.set("")
            user_var.set("")
        assert record.msg == "[job_id=xuser=admin][user=mallory] msg"

    def test_dedup_and_repeat_notes_never_cross_users(
        self, dedup_logger: tuple[logging.Logger, _RecordingHandler]
    ) -> None:
        logger, handler = dedup_logger
        user_var.set("alice")
        for _ in range(3):
            logger.warning("result=%s", "alice-only-secret")
        user_var.set("bob")
        logger.warning("result=%s", "alice-only-secret")

        assert len(handler.messages) == 2
        assert handler.messages[0].startswith("[user=alice] result=alice-only-secret")
        assert handler.messages[1].startswith("[user=bob] result=alice-only-secret")
        assert "repeated" not in handler.messages[1]


# ---------------------------------------------------------------------------
# Log file creation, level authority & shared file handler
# ---------------------------------------------------------------------------


class TestGetLogFileAndLevelAuthority:
    def test_get_log_file_creates_file_or_returns_none_when_unwritable(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("DB_PATH", str(tmp_path / "results.db"))
        path = get_log_file()
        assert path == str(tmp_path / "logs" / "rootcoz.log")
        assert Path(path).is_file()

        ro_dir = tmp_path / "ro"
        ro_logs = ro_dir / "logs"
        ro_logs.mkdir(parents=True)
        ro_logs.chmod(0o555)
        monkeypatch.setenv("DB_PATH", str(ro_dir / "results.db"))
        try:
            assert get_log_file() is None
        finally:
            ro_logs.chmod(0o755)

    def test_engine_core_debug_reaches_handler_with_debug_parent(self) -> None:
        from rootcoz.engine.core import logger as engine_logger

        parent = logging.getLogger("rootcoz")
        previous_level = parent.level
        sink = _RecordSink()
        sink.setLevel(logging.DEBUG)
        engine_logger.addHandler(sink)
        parent.setLevel(logging.DEBUG)
        try:
            engine_logger.debug("engine debug probe")
        finally:
            parent.setLevel(previous_level)
            engine_logger.removeHandler(sink)

        assert any(record.levelno == logging.DEBUG for record in sink.records)


class TestFileLogging:
    """Every module's records reach the one shared file handler."""

    def test_only_enable_log_file_attaches_the_one_shared_handler(
        self, file_logging: Path
    ) -> None:
        """Child loggers stay off the file until enable_log_file(), then share one handler."""
        from rootcoz import get_child_logger

        def _rfh_ids() -> set[int]:
            return {
                id(held)
                for known in logging_context._known_loggers()  # type: ignore[attr-defined]
                for held in known.handlers
                if isinstance(held, logging.handlers.RotatingFileHandler)
            }

        before_ids = _rfh_ids()
        child = get_child_logger("rootcoz.tests_child_gate")
        child.warning("baseline-before-marker")
        assert "baseline-before-marker" not in _file_text_or_empty()
        assert logging_context.get_log_file_handler() is None
        assert _rfh_ids() == before_ids

        handler = _enable()
        child.warning("baseline-after-marker")
        assert "baseline-after-marker" in _file_text()

        # Every rootcoz logger holds at most this one shared RotatingFileHandler.
        for known in logging_context._known_loggers():  # type: ignore[attr-defined]
            if known.name != "rootcoz" and not known.name.startswith("rootcoz."):
                continue
            for held in known.handlers:
                if isinstance(held, logging.handlers.RotatingFileHandler):
                    assert held is handler, known.name
                    assert known.handlers.count(held) == 1
        for name in ("rootcoz.main", "rootcoz.engine.core", "rootcoz.storage"):
            assert handler in logging.getLogger(name).handlers, name

    @pytest.mark.parametrize(
        "logger_name",
        [
            "rootcoz.storage",
            "rootcoz.tests_lazy",
            "rootcoz.main",
            "rootcoz.engine.core",
            "rootcoz.sources.base",
            "rootcoz.sources.chat_workspace",
            "rootcoz.xml_enrichment",
        ],
    )
    def test_every_logger_population_writes_once_to_file_and_console(
        self, file_logging: Path, monkeypatch, logger_name: str
    ) -> None:
        """Pre-imported, lazy, server, and plain-logging modules each emit once."""
        from rootcoz import get_child_logger

        handler = _enable()
        target = (
            get_child_logger(logger_name)
            if logger_name == "rootcoz.tests_lazy"
            else logging.getLogger(logger_name)
        )
        buffer = io.StringIO()
        monkeypatch.setattr(_console_handler(target), "stream", buffer)

        marker = f"once-marker-{logger_name.rsplit('.', 1)[-1]}"
        target.warning(marker)

        assert _file_text().count(marker) == 1
        console_lines = [ln for ln in buffer.getvalue().splitlines() if marker in ln]
        assert len(console_lines) == 1
        assert _from_logger_name(_line_with(marker)) == _from_logger_name(
            console_lines[0]
        )
        parent = logging.getLogger("rootcoz")
        holders = [
            held
            for chain in (target, parent, logging.root)
            for held in chain.handlers
            if held is handler
        ]
        assert len(holders) == 1

    def test_parent_level_and_db_override_reach_plain_logging_module(
        self, file_logging: Path
    ) -> None:
        _enable()
        module_logger = logging.getLogger("rootcoz.sources.base")
        assert module_logger.level == logging.NOTSET
        parent = logging.getLogger("rootcoz")
        previous_level = parent.level
        parent.setLevel(logging.DEBUG)
        try:
            module_logger.debug("plain-module-debug-marker")
            assert "plain-module-debug-marker" in _file_text()
            update_db_settings_cache({"log_level": "ERROR"})
            try:
                rootcoz.main._apply_log_level_setting()
                assert module_logger.getEffectiveLevel() == logging.ERROR
            finally:
                clear_db_settings_cache()
        finally:
            parent.setLevel(previous_level)

    def test_job_id_prefix_reaches_file_for_existing_and_late_loggers(
        self, file_logging: Path
    ) -> None:
        from rootcoz import get_child_logger, storage

        _enable()
        rootcoz.main._install_job_id_filter()
        late = get_child_logger("rootcoz.tests_late")

        job_id_var.set("job-42")
        try:
            storage.logger.warning("existing-jid-marker")
            late.warning("late-jid-marker")
        finally:
            job_id_var.set("")

        assert "[job_id=job-42]" in _line_with("existing-jid-marker")
        assert "[job_id=job-42]" in _line_with("late-jid-marker")

    def test_unwritable_dir_warns_once_detaches_old_handler_and_cache_avoids_fs(
        self, file_logging: Path, monkeypatch, caplog
    ) -> None:
        from rootcoz import get_child_logger

        # 1. Cached handler short-circuits without touching get_log_file().
        handler = _enable()
        with monkeypatch.context() as mp:
            mp.setattr(
                logging_context,
                "get_log_file",
                lambda: (_ for _ in ()).throw(AssertionError("unexpected fs call")),
            )
            child = get_child_logger("rootcoz.tests_after_enable")
            assert handler in child.handlers

        # 2. Re-pointing DB_PATH to an unwritable blocker detaches the old handler
        #    and logs exactly one root warning.
        blocker = file_logging / "blocked"
        blocker.write_text("not a directory")
        monkeypatch.setenv("DB_PATH", str(blocker / "results.db"))
        with caplog.at_level(logging.WARNING):
            assert logging_context.enable_log_file() is None

        assert getattr(logging_context, "_FILE_HANDLER", None) is None
        assert handler not in child.handlers
        disabled_child = get_child_logger("rootcoz.tests_disabled")
        assert not any(
            isinstance(h, logging.handlers.RotatingFileHandler)
            for h in disabled_child.handlers
        )
        warnings = [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING and r.name == "root"
        ]
        assert len(warnings) == 1
        assert str(blocker / "logs") in warnings[0].getMessage()

    async def test_the_sse_handler_still_serves_the_file_text(
        self, file_logging: Path
    ) -> None:
        from rootcoz import storage

        handler = _enable()
        rootcoz.main._sse_log_handler = None
        rootcoz.main._install_sse_log_handler()
        sse_handler = rootcoz.main._sse_log_handler
        try:
            assert sse_handler is not None
            assert sse_handler.formatter is handler.formatter
            assert rootcoz.main._job_id_filter in sse_handler.filters

            job_id_var.set("job-sse")
            user_var.set("alice")
            try:
                marker = "sse-file-text-marker"
                async with rootcoz.main._log_broadcast.subscribe() as subscription:
                    storage.logger.warning(marker)
                    for _ in range(3):
                        await asyncio.sleep(0)
                    payload = subscription.queue.get_nowait()
            finally:
                job_id_var.set("")
                user_var.set("")
            assert payload == rootcoz.main._ANSI_RE.sub("", _line_with(marker))
            assert f"[job_id=job-sse][user=alice] {marker}" in payload
        finally:
            for known in logging_context._known_loggers():  # type: ignore[attr-defined]
                if sse_handler is not None and sse_handler in known.handlers:
                    known.removeHandler(sse_handler)
            rootcoz.main._sse_log_handler = None


# ---------------------------------------------------------------------------
# #481 — log budget, free-space floor, permissions & live reconfigure
# ---------------------------------------------------------------------------


class TestLogBudget:
    """The file's bound comes from the filesystem, overridden by explicit settings."""

    @pytest.mark.parametrize(
        ("capacity", "expected"),
        [
            (50 << 20, (104_857, 4)),
            (1 << 30, (2_147_483, 4)),
            (100 << 30, (51_130_563, 20)),
            (220 << 30, (104_857_600, 20)),
        ],
    )
    def test_derive_log_budget(self, capacity: int, expected: tuple[int, int]) -> None:
        max_bytes, backups = logging_context._derive_log_budget(capacity)
        assert (max_bytes, backups) == expected
        assert max_bytes > 0
        assert max_bytes * (backups + 1) <= capacity * 0.01

    @pytest.mark.parametrize(
        ("capacity", "expected_floor"),
        [
            (1 << 30, 53_687_091),
            (5 << 30, 268_435_456),
            (100 << 30, 536_870_912),
        ],
    )
    def test_derive_min_free_bytes(self, capacity: int, expected_floor: int) -> None:
        assert logging_context._derive_min_free_bytes(capacity) == expected_floor

    def test_handler_uses_derived_budget_unless_overridden(
        self, file_logging: Path, monkeypatch
    ) -> None:
        monkeypatch.setattr(
            logging_context.shutil, "disk_usage", lambda _p: _usage(1 << 30, 1 << 30)
        )
        derived = _enable()
        assert derived.maxBytes == 2_147_483
        assert derived.backupCount == 4
        floor = next(h for h in derived.filters if isinstance(h, logging.Filter))
        assert floor.min_free_bytes == 53_687_091  # type: ignore[attr-defined]

        _clear_file_logging_state()
        _set_log_settings(monkeypatch, log_max_bytes=1_000_000, log_backup_count=3)
        explicit = _enable()
        assert explicit.maxBytes == 1_000_000
        assert explicit.backupCount == 3


class TestFreeSpaceFloor:
    """The file stops accepting records before the filesystem fills, and fails open."""

    def test_a_record_below_the_floor_reaches_the_console_and_not_the_file(
        self, file_logging: Path, monkeypatch
    ) -> None:
        _set_log_settings(monkeypatch, log_min_free_bytes=1 << 62)
        _enable()
        from rootcoz import get_child_logger

        child = get_child_logger("rootcoz.tests_floor")
        buffer = io.StringIO()
        monkeypatch.setattr(_console_handler(child), "stream", buffer)
        marker = "below-floor-marker"
        child.warning(marker)
        assert marker not in _file_text()
        assert marker in buffer.getvalue()

    def test_the_floor_warns_once_per_crossing_and_announces_recovery(
        self, file_logging: Path
    ) -> None:
        """One WARNING on pause, one INFO on resume, surviving LOG_LEVEL=ERROR."""
        floor_filter = logging_context._FreeSpaceFilter(
            file_logging, 1 << 62, probe_interval=0.0
        )
        with _CaughtRecords("rootcoz.logging_context") as sink:
            assert [floor_filter.check() for _ in range(3)] == [False, False, False]
            warnings = [r for r in sink.records if r.levelno == logging.WARNING]
            assert len(warnings) == 1
            assert "File logging paused" in warnings[0].getMessage()
            assert "log_min_free_bytes" in warnings[0].getMessage()

            floor_filter.min_free_bytes = 1
            assert floor_filter.check() is True
            infos = [r for r in sink.records if r.levelno == logging.INFO]
            assert len(infos) == 1
            assert "resumed" in infos[0].getMessage()

        # LOG_LEVEL=ERROR must still allow pause/resume notices through.
        floor_filter2 = logging_context._FreeSpaceFilter(
            file_logging, 1 << 62, probe_interval=0.0
        )
        tree = logging.getLogger("rootcoz")
        previous = tree.level
        tree.setLevel(logging.ERROR)
        try:
            with _CaughtRecords("rootcoz.logging_context") as sink:
                assert floor_filter2.check() is False
                floor_filter2.min_free_bytes = 1
                assert floor_filter2.check() is True
        finally:
            tree.setLevel(previous)
        messages = [r.getMessage() for r in sink.records]
        assert any("File logging paused" in m for m in messages)
        assert any("resumed" in m for m in messages)

    def test_a_failing_probe_keeps_logging(
        self, file_logging: Path, monkeypatch
    ) -> None:
        """A probe that cannot stat the filesystem fails open and keeps logging."""
        _set_log_settings(monkeypatch, log_min_free_bytes=1 << 62)
        monkeypatch.setattr(
            logging_context.shutil,
            "disk_usage",
            lambda _p: (_ for _ in ()).throw(OSError("cannot stat")),
        )
        _enable()
        from rootcoz import get_child_logger

        marker = "failing-probe-marker"
        get_child_logger("rootcoz.tests_probe").warning(marker)
        assert marker in _file_text()


class TestLogFilePermissions:
    """Group-write (0770/0660) and symlink refusal invariants."""

    def test_the_log_dir_and_file_are_group_writable_under_a_hostile_umask(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("DB_PATH", str(tmp_path / "results.db"))
        previous = os.umask(0o077)
        try:
            path = get_log_file()
        finally:
            os.umask(previous)
        assert path is not None
        assert (tmp_path / "logs").stat().st_mode & 0o777 == 0o770
        assert Path(path).stat().st_mode & 0o777 == 0o660

    def test_a_symlinked_log_path_is_refused(self, tmp_path: Path, monkeypatch) -> None:
        """A planted symlink must not be appended to or chmod-widened."""
        victim = tmp_path / "victim"
        victim.write_text("secret\n")
        victim.chmod(0o600)
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "rootcoz.log").symlink_to(victim)
        monkeypatch.setenv("DB_PATH", str(tmp_path / "results.db"))
        assert get_log_file() is None
        assert victim.read_text() == "secret\n"
        assert victim.stat().st_mode & 0o777 == 0o600

    def test_the_rotated_file_keeps_the_mode(
        self, file_logging: Path, monkeypatch
    ) -> None:
        _set_log_settings(monkeypatch, log_max_bytes=1024, log_backup_count=2)
        previous = os.umask(0o022)
        try:
            handler = _enable()
            for index in range(40):
                handler.emit(
                    logging.LogRecord(
                        name="rootcoz.tests_rotate",
                        level=logging.WARNING,
                        pathname="",
                        lineno=0,
                        msg="rotation-filler-%d %s",  # type: ignore[arg-type]
                        args=(index, "x" * 100),
                        exc_info=None,
                    )
                )
        finally:
            os.umask(previous)
        log_dir = file_logging / "logs"
        assert (log_dir / "rootcoz.log.1").exists()
        assert (log_dir / "rootcoz.log").stat().st_mode & 0o777 == 0o660

    def test_a_failed_chmod_is_reported_only_once_the_stream_exists(
        self, file_logging: Path, monkeypatch
    ) -> None:
        _set_log_settings(monkeypatch, log_max_bytes=1024, log_backup_count=2)
        handler = _enable()
        stream_missing: list[bool] = []
        real_debug = logging_context._debug

        def _record_stream_state(message: str, *args: object) -> None:
            stream_missing.append(getattr(handler, "stream", None) is None)
            real_debug(message, *args)

        monkeypatch.setattr(logging_context, "_debug", _record_stream_state)
        monkeypatch.setattr(
            logging_context.os,
            "fchmod",
            lambda *_a, **_k: (_ for _ in ()).throw(OSError("not the owner")),
        )
        for index in range(40):
            handler.emit(
                logging.LogRecord(
                    name="rootcoz.tests_chmod",
                    level=logging.WARNING,
                    pathname="",
                    lineno=0,
                    msg="chmod-filler-%d %s",  # type: ignore[arg-type]
                    args=(index, "x" * 100),
                    exc_info=None,
                )
            )
        assert stream_missing
        assert not any(stream_missing)
        assert "chmod-filler-39" in _file_text()


class TestLogFileReconfigure:
    """Live settings reconfiguration preserves single-handler and tag invariants."""

    def test_reconfigure_applies_new_budget_and_keeps_job_id_prefix(
        self, file_logging: Path, monkeypatch
    ) -> None:
        from rootcoz import storage

        monkeypatch.setattr(
            logging_context.shutil, "disk_usage", lambda _p: _usage(1 << 30, 1 << 30)
        )
        before = _enable()
        _set_log_settings(monkeypatch, log_max_bytes=2_000_000)
        after = logging_context.enable_log_file(reconfigure=True)
        assert after is not None and after is not before
        assert after.maxBytes == 2_000_000
        holders = [
            held
            for known in logging_context._known_loggers()  # type: ignore[attr-defined]
            for held in known.handlers
            if isinstance(held, logging.handlers.RotatingFileHandler)
        ]
        assert {id(held) for held in holders} == {id(after)}

        rootcoz.main._apply_log_file_settings()
        job_id_var.set("job-reconf")
        try:
            storage.logger.warning("reconfigured-jid-marker")
        finally:
            job_id_var.set("")
        assert "[job_id=job-reconf]" in _line_with("reconfigured-jid-marker")

    def test_a_lower_budget_prunes_excess_backup_files(
        self, file_logging: Path, monkeypatch
    ) -> None:
        log_dir = file_logging / "logs"
        log_dir.mkdir(exist_ok=True)
        for suffix in (1, 2, 9, 21):
            (log_dir / f"rootcoz.log.{suffix}").write_text("old\n")
        _set_log_settings(monkeypatch, log_backup_count=2)
        assert _enable() is not None
        assert sorted(p.name for p in log_dir.glob("rootcoz.log.*")) == [
            "rootcoz.log.1",
            "rootcoz.log.2",
        ]

    def test_unwritable_reconfigure_degrades_gracefully_and_keeps_console_job_id(
        self, file_logging: Path, monkeypatch
    ) -> None:
        from rootcoz import get_child_logger

        _enable()
        with monkeypatch.context() as mp:
            mp.setattr(
                logging_context,
                "_GroupWritableRotatingFileHandler",
                lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk went away")),
            )
            assert logging_context.enable_log_file(reconfigure=True) is None
            assert logging_context.get_log_file_handler() is None

        child = get_child_logger("rootcoz.tests_console_only")
        buffer = io.StringIO()
        monkeypatch.setattr(_console_handler(child), "stream", buffer)
        for known in logging_context._known_loggers():  # type: ignore[attr-defined]
            for held in known.handlers:
                while rootcoz.main._job_id_filter in held.filters:
                    held.removeFilter(rootcoz.main._job_id_filter)
        read_only = file_logging / "read-only"
        read_only.mkdir()
        read_only.chmod(0o555)
        monkeypatch.setenv("DB_PATH", str(read_only / "results.db"))
        try:
            rootcoz.main._apply_log_file_settings()
            assert logging_context.get_log_file_handler() is None
            job_id_var.set("job-console")
            try:
                child.warning("console-only-marker")
            finally:
                job_id_var.set("")
        finally:
            read_only.chmod(0o755)
        assert "[job_id=job-console]" in buffer.getvalue()

    def test_the_three_settings_are_server_settings_applied_at_runtime(self) -> None:
        from rootcoz import settings_registry

        metadata = {
            entry["key"]: entry for entry in settings_registry.get_settings_metadata()
        }
        assert settings_registry.LOG_FILE_SETTINGS == {
            "log_max_bytes",
            "log_backup_count",
            "log_min_free_bytes",
        }
        for key in sorted(settings_registry.LOG_FILE_SETTINGS):
            entry = metadata[key]
            assert entry["category"] == "Logging", key
            assert entry["type"] == "integer", key
            assert entry["restart_required"] is False, key
            assert entry["default"] == "0", key
            assert entry["label"] != key and entry["description"], key


# ---------------------------------------------------------------------------
# Credential redaction in Jenkins & repository logs
# ---------------------------------------------------------------------------


class TestRedaction:
    """Call sites that feed the shared log file must never render credentials."""

    _USERINFO_URL = (
        "https://ci-user:s3cr3t@jenkins.example.com/"  # pragma: allowlist secret
    )
    _TOKENISED = f"Error communicating with server[{_USERINFO_URL}]"

    @pytest.mark.parametrize(
        ("exc", "check_log"),
        [
            (jenkins.JenkinsException(_TOKENISED), False),
            (OSError(f"Connection refused for {_TOKENISED}"), True),
        ],
    )
    def test_handle_jenkins_exception_redacts_credentials(
        self, exc: Exception, check_log: bool
    ) -> None:
        with (
            _CaughtRecords("rootcoz.sources.jenkins_source") as sink,
            pytest.raises(JenkinsError) as raised,
        ):
            handle_jenkins_exception(exc, "my-job", 7)

        texts = (
            [r.getMessage() for r in sink.records] if check_log else [str(raised.value)]
        )
        assert any("jenkins.example.com" in t for t in texts)
        assert not any("ci-user" in t or "s3cr3t" in t for t in texts)

    @pytest.mark.parametrize("branch", ["poll_error", "preflight", "exhaustion"])
    async def test_wait_for_jenkins_completion_redacts_credentials(
        self, branch: str
    ) -> None:
        with patch("rootcoz.sources.jenkins_source.JenkinsClient") as mock_cls:
            if branch == "poll_error":
                mock_cls.return_value.get_build_info_safe.side_effect = (
                    jenkins.JenkinsException(self._TOKENISED)
                )
                url, extra = "https://jenkins.example.com", {}
            elif branch == "preflight":
                mock_cls.return_value.get_whoami.side_effect = OSError("timed out")
                url, extra = self._USERINFO_URL, {}
            else:
                mock_cls.return_value.get_build_info_safe.side_effect = OSError(
                    "connection refused"
                )
                url, extra = self._USERINFO_URL, {"max_consecutive_failures": 1}

            with _CaughtRecords("rootcoz.sources.jenkins_source") as sink:
                result, _error = await wait_for_jenkins_completion(
                    jenkins_url=url,
                    job_name="my-job",
                    build_number=1,
                    jenkins_user="user",
                    jenkins_password="",
                    jenkins_ssl_verify=True,
                    poll_interval_minutes=1,
                    max_wait_minutes=5,
                    **extra,
                )

        assert result is False
        if branch == "poll_error":
            matches = [
                r
                for r in sink.records
                if r.levelno == logging.ERROR and "JenkinsException" in r.getMessage()
            ]
            assert len(matches) == 1
            assert matches[0].exc_info is None
        else:
            matches = [
                r for r in sink.records if "Cannot reach Jenkins at" in r.getMessage()
            ]
            assert len(matches) == 1
            assert "jenkins.example.com" in matches[0].getMessage()
        assert "ci-user" not in matches[0].getMessage()
        assert "s3cr3t" not in matches[0].getMessage()

    def test_an_invalid_repo_url_reports_the_url_without_credentials(self) -> None:
        from rootcoz.repository import _validate_repo_url

        with pytest.raises(ValueError) as raised:
            _validate_repo_url("ftp://u:p@example.com/x?access_token=s")
        message = str(raised.value)
        assert message.startswith("Invalid repository URL scheme.")
        assert "ftp://example.com/x" in message
        assert "u:p" not in message
        assert "access_token" not in message
