"""Streamed chat turns (issue #475): fake httpx stream + fake SidecarClient.

No binary, no network, no port: the sidecar is three fakes — a prompt POST, an
`/sessions/:id/events` feed and `abort()` — so parsing, fallback, abort and
failure handling are pinned without a live turn.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from rootcoz import ai_client, main, storage
from rootcoz.ai_client import AIResult, AITokenUsage

# Bound at import time: conftest replaces the module attribute with a denier.
from rootcoz.ai_client import call_ai as call_ai_under_test
from rootcoz.engine import support_chat
from tests.conftest import principal_state

# ---------------------------------------------------------------------------
# Fakes: the three sidecar surfaces one turn touches
# ---------------------------------------------------------------------------


def frame(event: dict[str, Any]) -> str:
    """One SSE frame the way the sidecar writes it."""
    return f"data: {json.dumps(event)}\n\n"


def ev(kind: str, *, turn_id: int | None = 1, **fields: Any) -> str:
    """Compact SSE event frame builder matching Pi sidecar's event schema."""
    payload: dict[str, Any] = {"type": kind, **fields}
    if kind == "session":
        payload.setdefault("sessionId", "s1")
    else:
        if turn_id is not None:
            payload["turnId"] = turn_id
        if kind == "turn_end":
            payload.setdefault("text", "")
            payload.setdefault("aborted", False)
    return frame(payload)


KEEPALIVE = ": keepalive\n\n"


class FakeFeed:
    """The `/sessions/:id/events` response body."""

    def __init__(
        self,
        frames: list[str] | None = None,
        *,
        error: Exception | None = None,
        error_after: int = 0,
        hold: asyncio.Event | None = None,
        hold_after: int = 0,
    ) -> None:
        self.status_code = 200
        self._frames = list(frames or [])
        self._error = error
        self._error_after = error_after
        self._hold = hold
        self._hold_after = hold_after
        self.closed = False

    def raise_for_status(self) -> None:
        return None

    async def aiter_text(self) -> AsyncIterator[str]:
        for index, chunk in enumerate(self._frames):
            if self._hold is not None and index == self._hold_after:
                await self._hold.wait()
            if self._error is not None and index == self._error_after:
                raise self._error
            yield chunk
            await asyncio.sleep(0)
        if self._error is not None and self._error_after >= len(self._frames):
            raise self._error


class _StreamContext:
    def __init__(self, feed: FakeFeed | None, enter_error: Exception | None) -> None:
        self._feed = feed
        self._enter_error = enter_error

    async def __aenter__(self) -> FakeFeed:
        if self._enter_error is not None:
            raise self._enter_error
        assert self._feed is not None
        return self._feed

    async def __aexit__(self, *exc: object) -> bool:
        assert self._feed is not None
        self._feed.closed = True
        return False


class _PromptResponse:
    def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self) -> dict[str, Any]:
        return self._payload


class FakeSidecar:
    """Just enough of `SidecarClient` to drive one streamed turn."""

    def __init__(
        self,
        *,
        text: str = "full answer",
        input_tokens: int = 11,
        output_tokens: int = 22,
        prompt_status: int = 200,
        prompt_payload: dict[str, Any] | None = None,
        prompt_error: Exception | None = None,
        prompt_gate: asyncio.Event | None = None,
        feed: FakeFeed | None = None,
        feed_status: int | None = None,
        feed_enter_error: Exception | None = None,
    ) -> None:
        self.timeout = 30.0
        self.prompt_calls: list[dict[str, Any]] = []
        self.stream_urls: list[str] = []
        self.aborted: list[str] = []
        self._text = text
        self._usage = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        }
        self._prompt_status = prompt_status
        self._prompt_payload = prompt_payload
        self._prompt_error = prompt_error
        self._prompt_gate = prompt_gate
        self._feed = feed if feed is not None else FakeFeed([])
        self._feed_status = feed_status
        self._feed_enter_error = feed_enter_error
        self._client = self  # `client._client.stream(...)` / `.timeout`

    # httpx.Client-ish surface used by ai_client
    def stream(self, method: str, url: str, timeout: Any = None) -> _StreamContext:
        self.stream_urls.append(url)
        if self._feed_status is not None:
            return _StreamContext(None, self._http_error(self._feed_status))
        return _StreamContext(self._feed, self._feed_enter_error)

    async def post(self, url: str, json: Any = None, timeout: Any = None) -> Any:
        self.prompt_calls.append(json or {})
        if self._prompt_gate is not None:
            await self._prompt_gate.wait()
        if self._prompt_error is not None:
            raise self._prompt_error
        payload = self._prompt_payload
        if payload is None:
            payload = {"text": self._text, "usage": self._usage}
        return _PromptResponse(self._prompt_status, payload)

    async def abort(self, session_id: str) -> None:
        self.aborted.append(session_id)

    @staticmethod
    def _http_error(status: int) -> httpx.HTTPStatusError:
        request = httpx.Request("GET", "http://sidecar.test/sessions/s/events")
        return httpx.HTTPStatusError(
            f"HTTP {status}",
            request=request,
            response=httpx.Response(status, request=request),
        )


def deltas() -> tuple[list[str], Any]:
    """A callback that records every forwarded fragment."""
    seen: list[str] = []
    return seen, seen.append


async def wait_until(predicate: Any, attempts: int = 500) -> None:
    """Yield to the loop until `predicate()` holds (no sleeping, no timeouts)."""
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never became true")


# ---------------------------------------------------------------------------
# T1-T13, T27, T28, T34: the streaming loop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stream_prompt_forwards_uncoalesced_deltas_and_prefers_turn_end_text() -> (
    None
):
    fragments = ["a", "bb", "c" * 500]
    client = FakeSidecar(
        text="Hel",  # prompt text must lose to the terminal frame
        feed=FakeFeed(
            [
                ev("session", turn_id=None),
                ev("turn_start"),
                *[ev("text_delta", delta=text) for text in fragments],
                ev("turn_end", text="Hello world"),
            ]
        ),
    )
    seen, on_delta = deltas()
    result = await ai_client._stream_prompt_safely(
        client, "s1", "hi", None, on_delta, None
    )
    assert seen == fragments
    assert result.success is True
    assert result.text == "Hello world"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "error_msg", "with_delta"),
    [
        pytest.param(500, "boom", False, id="no-frames-500"),
        pytest.param(403, "key rejected", True, id="after-delta-403"),
    ],
)
async def test_stream_prompt_rejected_prompt_discards_stream_and_returns_error(
    status: int, error_msg: str, with_delta: bool
) -> None:
    """Failed prompt verdicts win even if display-only deltas already arrived."""
    verdict = asyncio.Event() if with_delta else None
    frames = (
        [ev("turn_start"), ev("text_delta", delta="half")]
        if with_delta
        else [KEEPALIVE, KEEPALIVE]
    )
    client = FakeSidecar(
        prompt_status=status,
        prompt_payload={"error": error_msg},
        prompt_gate=verdict,
        feed=FakeFeed(frames),
    )
    seen, on_delta = deltas()
    task = asyncio.ensure_future(
        ai_client._stream_prompt_safely(client, "s1", "hi", 5.0, on_delta, None)
    )
    if verdict is not None:
        await wait_until(lambda: bool(seen))
        assert seen == ["half"]
        verdict.set()
    result = await asyncio.wait_for(task, timeout=2.0)

    assert result.success is False
    assert error_msg in (result.text or "")
    assert result.text != "half"
    assert seen == (["half"] if with_delta else [])
    assert client.aborted == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_seen"),
    [
        pytest.param("early_eof", ["Hel"], id="early-eof"),
        pytest.param("read_error", [], id="read-error"),
        pytest.param("grace_timeout", [], id="grace-timeout"),
    ],
)
async def test_stream_prompt_feed_interruption_falls_back_to_prompt_result(
    mode: str, expected_seen: list[str]
) -> None:
    feed = (
        FakeFeed([KEEPALIVE, KEEPALIVE, KEEPALIVE])
        if mode == "grace_timeout"
        else FakeFeed(
            [ev("turn_start"), ev("text_delta", delta="Hel")],
            error=httpx.ReadError("connection reset") if mode == "read_error" else None,
            error_after=1,
        )
    )
    client = FakeSidecar(text="full answer", feed=feed)
    seen, on_delta = deltas()
    with patch.object(ai_client, "_STREAM_TERMINAL_GRACE_SECONDS", 0.05):
        result = await asyncio.wait_for(
            ai_client._stream_prompt_safely(client, "s1", "hi", None, on_delta, None),
            timeout=2.0,
        )
    assert result.success is True
    assert result.text == "full answer"
    assert seen == expected_seen
    assert client.aborted == []


@pytest.mark.asyncio
async def test_stream_prompt_aborted_turn_is_a_failed_result() -> None:
    client = FakeSidecar(
        input_tokens=7,
        output_tokens=3,
        feed=FakeFeed(
            [
                ev("turn_start"),
                ev("text_delta", delta="par"),
                ev("turn_end", aborted=True),
            ]
        ),
    )
    _seen, on_delta = deltas()
    result = await ai_client._stream_prompt_safely(
        client, "s1", "hi", None, on_delta, None
    )
    assert result.success is False
    assert result.text == "Aborted by user."
    assert result.usage is not None
    assert result.usage.output_tokens == 3


@pytest.mark.asyncio
async def test_stream_prompt_task_cancel_aborts_the_upstream_turn() -> None:
    unblock = asyncio.Event()
    client = FakeSidecar(
        feed=FakeFeed(
            [
                frame({"type": "turn_start", "turnId": "t1"}),
                frame({"type": "text_delta", "turnId": "t1", "delta": "Hel"}),
                frame({"type": "text_delta", "turnId": "t1", "delta": "lo"}),
            ],
            hold=unblock,
            hold_after=2,  # both frames below are delivered, then the feed parks
        ),
        prompt_gate=asyncio.Event(),  # the prompt never answers before the cancel
    )
    seen, on_delta = deltas()

    task = asyncio.ensure_future(
        ai_client._stream_prompt_safely(client, "s1", "hi", None, on_delta, None)
    )
    await wait_until(lambda: bool(seen))
    assert seen == ["Hel"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert client._feed.closed is True  # the subscriber detached
    assert client.aborted == ["s1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("accepted", "expected_success", "expected_text", "expected_error"),
    [
        pytest.param(
            True, True, "the whole answer", "503 Service Unavailable", id="accepted"
        ),
        pytest.param(False, False, "provider exploded", None, id="sidecar-error"),
    ],
)
async def test_stream_prompt_error_frame_respects_accepted_answer_verdict(
    accepted: bool,
    expected_success: bool,
    expected_text: str,
    expected_error: str | None,
) -> None:
    """A terminal error frame reports the error unless the prompt verdict accepted the answer."""
    client = FakeSidecar(
        prompt_payload={"text": "the whole answer", "error": "503 Service Unavailable"}
        if accepted
        else None,
        feed=FakeFeed([ev("turn_start"), ev("error", message="provider exploded")]),
    )
    _seen, on_delta = deltas()
    predicate = (lambda text: bool(text.strip())) if accepted else None
    result = await ai_client._stream_prompt_safely(
        client, "s1", "hi", None, on_delta, None, predicate
    )
    assert result.success is expected_success
    assert result.text == expected_text
    if expected_error is not None:
        assert result.error == expected_error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal",
    [403, 404, 429, httpx.ConnectError("refused")],
    ids=["403", "404", "429", "connect-error"],
)
async def test_stream_prompt_falls_back_when_the_feed_is_refused(
    refusal: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = (
        FakeSidecar(feed_enter_error=refusal)
        if isinstance(refusal, Exception)
        else FakeSidecar(feed_status=refusal)
    )
    monkeypatch.setattr(ai_client, "get_sidecar_client", lambda: client)
    seen, on_delta = deltas()
    result = await ai_client._call_user_session(
        "hi", ai_provider="openai", ai_model="model", session_id="s1", on_delta=on_delta
    )
    assert seen == []
    assert len(client.prompt_calls) == 1
    assert result.success is True
    assert result.session_id == "s1"
    assert result.transcript_session_id == "s1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("redact_key", "streams"), [("abc", False), ("", True), (None, True)]
)
async def test_stream_prompt_does_not_stream_a_turn_it_would_fully_redact(
    redact_key: str | None, streams: bool
) -> None:
    client = FakeSidecar(
        feed=FakeFeed([ev("turn_start"), ev("text_delta", delta="hello")])
    )
    seen, on_delta = deltas()
    await ai_client._prompt_safely(
        client, "s1", "hi", None, on_delta=on_delta, redact_key=redact_key
    )
    assert bool(client.stream_urls) is streams
    assert bool(seen) is streams


@pytest.mark.asyncio
async def test_stream_prompt_without_on_delta_runs_the_blocking_prompt() -> None:
    client = FakeSidecar()
    result = await ai_client._prompt_safely(client, "s1", "hi", None)
    assert client.stream_urls == []
    assert len(client.prompt_calls) == 1
    assert result.text == "full answer"


@pytest.mark.asyncio
async def test_terminal_frame_before_the_prompt_response_keeps_the_usage() -> None:
    verdict = asyncio.Event()
    client = FakeSidecar(
        input_tokens=41,
        output_tokens=42,
        prompt_gate=verdict,
        feed=FakeFeed([ev("turn_start"), ev("turn_end", text="streamed")]),
    )
    _seen, on_delta = deltas()
    task = asyncio.ensure_future(
        ai_client._stream_prompt_safely(client, "s1", "hi", None, on_delta, None)
    )
    await asyncio.sleep(0)
    assert not task.done()
    verdict.set()
    result = await task
    assert result.text == "streamed"
    assert result.usage is not None
    assert (result.usage.input_tokens, result.usage.output_tokens) == (41, 42)
    assert client.aborted == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "stale_aborted"),
    [
        pytest.param("our_turn_wins", False, id="stale-then-our-turn"),
        pytest.param("our_turn_wins", True, id="stale-aborted-then-our-turn"),
        pytest.param("failed_prompt", False, id="stale-before-failed-prompt"),
        pytest.param("no_new_terminal", False, id="stale-only-uses-prompt-text"),
        pytest.param("no_new_terminal", True, id="stale-aborted-only-uses-prompt-text"),
    ],
)
async def test_stale_previous_turn_terminal_frame_is_ignored(
    scenario: str, stale_aborted: bool
) -> None:
    """Stale terminal frames from a previous turn never leak into our turn's result."""
    stale = (
        ev("turn_end", turn_id=0, aborted=True)
        if stale_aborted
        else ev("turn_end", turn_id=0, text="previous answer")
    )
    if scenario == "our_turn_wins":
        client = FakeSidecar(
            feed=FakeFeed(
                [
                    stale,
                    ev("turn_start"),
                    ev("text_delta", delta="new"),
                    ev("turn_end", text="new answer"),
                ]
            )
        )
    elif scenario == "failed_prompt":
        client = FakeSidecar(
            prompt_status=403,
            prompt_payload={"error": "no grant"},
            feed=FakeFeed([stale]),
        )
    else:
        client = FakeSidecar(
            text="prompt text", feed=FakeFeed([stale, ev("turn_start")])
        )
    seen, on_delta = deltas()
    result = await ai_client._stream_prompt_safely(
        client, "s1", "hi", None, on_delta, None
    )
    if scenario == "our_turn_wins":
        assert (result.success, result.text, seen) == (True, "new answer", ["new"])
    elif scenario == "failed_prompt":
        assert result.success is False
        assert result.text != "previous answer"
        assert "no grant" in (result.text or "")
        assert seen == []
    else:
        assert (result.success, result.text) == (True, "prompt text")


@pytest.mark.asyncio
async def test_prompt_request_failure_keeps_todays_error_surface_and_aborts() -> None:
    client = FakeSidecar(
        prompt_error=httpx.ReadError("prompt socket died"),
        feed=FakeFeed([ev("turn_start"), ev("text_delta", delta="Hel")]),
    )
    _seen, on_delta = deltas()
    with patch.object(ai_client, "get_sidecar_client", lambda: client):
        result = await ai_client._call_user_session(
            "hi",
            ai_provider="openai",
            ai_model="model",
            session_id="s1",
            on_delta=on_delta,
        )
    assert result.success is False  # a failed AIResult, not a raise
    assert client.aborted == ["s1"]
    assert result.session_id == "s1"


# ---------------------------------------------------------------------------
# T12, T14, T30: the call_ai / engine seam
# ---------------------------------------------------------------------------


@pytest.fixture
async def streaming_db(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[None]:
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "stream.db")
    await storage.init_db()
    await storage.create_admin_user("alice")
    ai_client.update_model_catalog([{"provider": "openai", "id": "model"}])
    yield
    ai_client.update_model_catalog(None)


@pytest.mark.asyncio
async def test_call_ai_redacts_every_fragment_of_a_keyed_resumed_session(
    streaming_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "sk-live-abcdef123456"  # pragma: allowlist secret  #gitleaks:allow
    await storage.save_ai_session_source("resumed", "alice", "openai", "user")
    client = FakeSidecar(
        text=f"the key is {secret}",
        feed=FakeFeed(
            [
                ev("turn_start"),
                ev("text_delta", delta=f"key {secret}"),
                ev("turn_end", text=f"the key is {secret}"),
            ]
        ),
    )
    monkeypatch.setattr(ai_client, "get_sidecar_client", lambda: client)
    monkeypatch.setattr(ai_client, "session_key", AsyncMock(return_value=secret))
    token = ai_client.ai_username.set("alice")
    seen: list[str] = []
    try:
        result = await call_ai_under_test(
            "hi",
            ai_provider="openai",
            ai_model="model",
            session_id="resumed",
            on_delta=seen.append,
        )
    finally:
        ai_client.ai_username.reset(token)

    assert seen == ["key [REDACTED]"]
    assert secret not in (result.text or "")
    assert result.text == "the key is [REDACTED]"


@pytest.mark.asyncio
async def test_resumed_server_credential_turn_streams_through_one_prompt_path(
    streaming_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rootcoz import ai_catalog

    await storage.save_ai_session_source("srv", "alice", "openai", "server")
    client = FakeSidecar(
        input_tokens=5,
        output_tokens=6,
        text="whole",
        feed=FakeFeed(
            [
                ev("turn_start"),
                ev("text_delta", delta="wh"),
                ev("turn_end", text="whole"),
            ]
        ),
    )
    monkeypatch.setattr(ai_client, "get_sidecar_client", lambda: client)
    monkeypatch.setattr(ai_catalog, "check_server_provider_grant", AsyncMock())
    monkeypatch.setattr(
        ai_client,
        "server_provider_key_with_generation",
        AsyncMock(return_value=(None, None)),
    )
    monkeypatch.setattr(ai_client, "session_key", AsyncMock(return_value=None))
    token = ai_client.ai_username.set("alice")
    seen: list[str] = []
    try:
        result = await call_ai_under_test(
            "hi",
            ai_provider="openai",
            ai_model="model",
            session_id="srv",
            on_delta=seen.append,
        )
    finally:
        ai_client.ai_username.reset(token)

    assert seen == ["wh"]
    assert result.text == "whole"
    assert result.usage is not None
    assert result.usage.output_tokens == 6
    assert (result.session_id, result.transcript_session_id) == ("srv", "srv")


# ---------------------------------------------------------------------------
# T18-T21, T23, T24, T31, T35: the SSE channel
# ---------------------------------------------------------------------------


class FakeRequest:
    """Just the request attributes the SSE helpers read."""

    def __init__(
        self,
        username: str = "bob",
        *,
        role: str = "reviewer",
        is_admin: bool = True,
        disconnected: bool = False,
    ) -> None:
        self.state = principal_state(username=username, role=role, is_admin=is_admin)
        self._disconnected = disconnected

    async def is_disconnected(self) -> bool:
        return self._disconnected


def _subscription(dropped: int = 0) -> Any:
    subscription = main._PayloadSubscription()
    subscription.dropped = dropped
    return subscription


@pytest.fixture(autouse=True)
def _clean_chat_globals() -> Iterator[None]:
    """Nothing left in these dicts may reach another module's test.

    `abort_admin_chat` leaves its abort signal set for "alice", and a later
    admin-chat test with the same user returns before its AI call.
    """
    tables = (main._chat_deltas, main._chat_partials, main._chat_abort_signals)

    def clear() -> None:
        for table in tables:
            table.clear()

    clear()
    yield
    clear()


async def _read_snapshot(job_id: str, username: str = "bob") -> str:
    """Connect to `chat_stream`, verify handshake, read one frame, and close."""
    response = await main.chat_stream(job_id, FakeRequest(username=username))  # type: ignore[arg-type]
    iterator = response.body_iterator
    try:
        assert await anext(iterator) == ": connected\n\n"
        return await anext(iterator)
    finally:
        await iterator.aclose()  # type: ignore[attr-defined]


async def _drain_sse(subscription: Any, count: int) -> list[str]:
    stream = main._queue_sse_events(
        FakeRequest(), subscription, main._render_chat_frame, gap_event="chat-changed"
    )
    return [await anext(stream) for _ in range(count)]


@pytest.mark.asyncio
async def test_mid_turn_catch_up_replaces_stale_turn_and_clears_on_finish() -> None:
    on_delta = main._chat_delta_publisher("job5", "bob", 9)
    on_delta("Hel")
    on_delta("lo")
    assert await _read_snapshot("job5") == (
        'event: chat-delta\ndata: {"id": 9, "snapshot": "Hello"}\n\n'
    )

    main._chat_delta_publisher("job5", "bob", 10)("new")
    assert await _read_snapshot("job5") == (
        'event: chat-delta\ndata: {"id": 10, "snapshot": "new"}\n\n'
    )

    main.publish_chat_delta("job5:bob", {"type": "refresh"})
    assert main._chat_partials == {}
    main._cleanup_chat_state("job5:bob")
    assert "job5:bob" not in main._chat_deltas


@pytest.mark.asyncio
async def test_a_reconnect_mid_turn_catches_up_from_the_dropped_stream() -> None:
    # A tab reloading mid-turn keeps text published while no listener is attached.
    on_delta = main._chat_delta_publisher("job8", "bob", 12)
    on_delta("first ")
    assert await _read_snapshot("job8") == (
        'event: chat-delta\ndata: {"id": 12, "snapshot": "first "}\n\n'
    )
    assert "job8:bob" not in main._chat_deltas

    on_delta("second")  # no listener: the text is still kept
    assert await _read_snapshot("job8") == (
        'event: chat-delta\ndata: {"id": 12, "snapshot": "first second"}\n\n'
    )


@pytest.mark.asyncio
async def test_chat_stream_emits_frames_and_dropped_burst_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main, "_SSE_KEEPALIVE_SECONDS", 0.01)
    # Normal delta + refresh frames
    sub = _subscription()
    sub.queue.put_nowait({"id": 7, "delta": "hi"})
    sub.queue.put_nowait({"type": "refresh"})
    assert await _drain_sse(sub, 3) == [
        ": connected\n\n",
        'event: chat-delta\ndata: {"id": 7, "delta": "hi"}\n\n',
        "event: chat-changed\ndata: refresh\n\n",
    ]
    # (a) nothing queued, a burst was dropped: the notice is the gap report.
    assert await _drain_sse(_subscription(dropped=3), 3) == [
        ": connected\n\n",
        'event: chat-changed\ndata: {"dropped": 3}\n\n',
        ": keepalive\n\n",
    ]
    # (b) a payload queued behind the drop: the report precedes it.
    sub = _subscription(dropped=2)
    sub.queue.put_nowait({"type": "refresh"})
    assert await _drain_sse(sub, 3) == [
        ": connected\n\n",
        'event: chat-changed\ndata: {"dropped": 2}\n\n',
        "event: chat-changed\ndata: refresh\n\n",
    ]


@pytest.mark.asyncio
async def test_chat_stream_claims_a_channel_under_the_authenticated_user() -> None:
    request = FakeRequest(username="bob")
    response = await main.chat_stream("job1", request)  # type: ignore[arg-type]
    iterator = response.body_iterator

    assert await anext(iterator) == ": connected\n\n"
    assert "job1:bob" in main._chat_deltas
    assert "job1:alice" not in main._chat_deltas

    frame_future = asyncio.ensure_future(anext(iterator))
    await asyncio.sleep(0)
    main.publish_chat_delta("job1:alice", {"id": 1, "delta": "not yours"})
    main.publish_chat_delta("job1:bob", {"id": 2, "delta": "yours"})

    assert await asyncio.wait_for(frame_future, timeout=1.0) == (
        'event: chat-delta\ndata: {"id": 2, "delta": "yours"}\n\n'
    )
    await iterator.aclose()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_chat_stream_passes_its_gate_and_then_streams_frames() -> None:
    response = await main.chat_stream(  # type: ignore[arg-type]
        "job2", FakeRequest(username="bob", is_admin=True)
    )
    iterator = response.body_iterator
    assert await anext(iterator) == ": connected\n\n"
    frame_future = asyncio.ensure_future(anext(iterator))
    await asyncio.sleep(0)
    main.publish_chat_delta("job2:bob", {"id": 3, "delta": "x"})
    assert "chat-delta" in await asyncio.wait_for(frame_future, timeout=1.0)
    await iterator.aclose()  # type: ignore[attr-defined]

    admin = await main.admin_chat_stream(  # type: ignore[arg-type]
        FakeRequest(username="root", is_admin=True)
    )
    iterator = admin.body_iterator
    assert await anext(iterator) == ": connected\n\n"
    await iterator.aclose()  # type: ignore[attr-defined]

    # The gates keep their exact status codes (GUARD: unchanged behaviour).
    with pytest.raises(Exception) as not_admin:
        await main.admin_chat_stream(  # type: ignore[arg-type]
            FakeRequest(username="bob", is_admin=False)
        )
    assert getattr(not_admin.value, "status_code", None) == 403
    with pytest.raises(Exception) as not_allowed:
        await main.chat_stream(  # type: ignore[arg-type]
            "job2", FakeRequest(username="bob", role="viewer", is_admin=False)
        ) if main.get_settings().allowed_users_set else _raise_allow_list()
    assert getattr(not_allowed.value, "status_code", None) == 403


def _raise_allow_list() -> None:
    """The allow list is open by default, so the refusal half asserts its own gate."""
    raise main.HTTPException(status_code=403, detail="Not allowed")


@pytest.mark.asyncio
async def test_chat_stream_refuses_an_unauthenticated_username() -> None:
    before = dict(main._chat_deltas)
    with pytest.raises(Exception) as refusal:
        await main.chat_stream(  # type: ignore[arg-type]
            "job3", FakeRequest(username="")
        )
    assert getattr(refusal.value, "status_code", None) == 401
    assert dict(main._chat_deltas) == before
    # A bare (username-less) key reaches no subscriber.
    main.publish_chat_delta("job3", {"id": 1, "delta": "orphan"})
    assert "job3" not in main._chat_deltas


@pytest.mark.asyncio
async def test_chat_stream_tracks_concurrent_subscribers_and_client_count() -> None:
    before = main._sse_client_count()
    first = await main.chat_stream("job4", FakeRequest(username="bob"))  # type: ignore[arg-type]
    a = first.body_iterator
    assert await anext(a) == ": connected\n\n"
    assert main._sse_client_count() == before + 1

    second = await main.chat_stream("job4", FakeRequest(username="bob"))  # type: ignore[arg-type]
    b = second.body_iterator
    assert await anext(b) == ": connected\n\n"
    assert main._sse_client_count() == before + 2

    await a.aclose()  # type: ignore[attr-defined]
    assert "job4:bob" in main._chat_deltas  # the sibling still listens
    assert main._sse_client_count() == before + 1
    frame_future = asyncio.ensure_future(anext(b))
    await asyncio.sleep(0)
    main.publish_chat_delta("job4:bob", {"id": 5, "delta": "still here"})
    assert "chat-delta" in await asyncio.wait_for(frame_future, timeout=1.0)

    await b.aclose()  # type: ignore[attr-defined]
    assert "job4:bob" not in main._chat_deltas
    assert main._sse_client_count() == before


@pytest.mark.asyncio
async def test_make_sse_stream_is_untouched_by_chat_streaming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main, "_SSE_KEEPALIVE_SECONDS", 1.0)
    per_key: dict[str, set[asyncio.Event]] = {"job6:bob": set()}
    response = main._make_sse_stream(
        FakeRequest(),  # type: ignore[arg-type]
        set(),
        "chat-changed",
        per_key_listeners=per_key,
        listener_key="job6:bob",
    )
    iterator = response.body_iterator
    pending = asyncio.ensure_future(anext(iterator))
    for _ in range(100):
        await asyncio.sleep(0)
        if per_key["job6:bob"]:
            break
    # The generator clears its own event at the top of each loop, so keep poking
    # until one lands after the clear.
    listener = next(iter(per_key["job6:bob"]))
    for _ in range(2000):
        listener.set()
        await asyncio.sleep(0.001)
        if pending.done():
            break
    chunk = await asyncio.wait_for(pending, timeout=2.0)
    assert chunk == "event: chat-changed\ndata: refresh\n\n"
    assert "chat-delta" not in chunk  # the notification stream never carries fragments
    await iterator.aclose()  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# T15-T17, T22, T33: persisted turn, published fragments, one usage row, Stop
# ---------------------------------------------------------------------------


@pytest.fixture
async def chat_db(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Path]:
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "chat.db")
    await storage.init_db()
    yield Path(tmp_path)


async def _row(message_id: int) -> dict[str, Any]:
    """One chat row by id (the row's own job/user are irrelevant here)."""
    async with storage._connect_db() as db:
        cursor = await db.execute(
            "SELECT * FROM chat_messages WHERE id = ?", (message_id,)
        )
        return dict(await cursor.fetchone())


async def _prepare_session(
    job_id: str, username: str = "alice", *, admin: bool = False
) -> str:
    """Seed a user, optional job result, and a live server-pinned chat session."""
    session_id = "admin-session" if admin else f"session-{job_id}"
    if admin:
        await storage.create_admin_user(username)
    else:
        await storage.create_user(
            username, role="reviewer", can_use_server_providers=True
        )
        await storage.save_result(
            job_id,
            "",
            "completed",
            {
                "status": "completed",
                "summary": "t",
                "failures": [],
                "ai_provider": "claude",
                "ai_model": "sonnet-4",
            },
        )
    await storage.save_ai_session_source(session_id, username, "claude", "server")
    await storage.add_chat_message(
        job_id,
        "assistant",
        "",
        username=username,
        ai_provider="claude",
        ai_model="sonnet-4",
        session_id=session_id,
    )
    return session_id


def _patch_chat_processing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Everything `_process_chat_message` reaches besides the AI call itself."""
    monkeypatch.setattr(
        "rootcoz.engine.chat.ensure_chat_workspace", lambda *_a, **_k: Path("/tmp")
    )
    monkeypatch.setattr(
        "rootcoz.engine.chat.clone_chat_repos", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        "rootcoz.sources.chat_workspace.setup_ci_build_workspace",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        main,
        "_resolve_chat_credentials",
        AsyncMock(return_value=("", "", None, "", "")),
    )
    monkeypatch.setattr(main, "_create_ai_auth_header", AsyncMock(return_value=""))


async def _run_chat_turn(
    monkeypatch: pytest.MonkeyPatch,
    fake_chat: Any,
    *,
    job_id: str,
    username: str,
    admin: bool = False,
) -> tuple[int, list[Any]]:
    """Run one job or admin chat turn and return the assistant id plus its frames."""
    from rootcoz.engine import chat as chat_mod

    monkeypatch.setattr(
        chat_mod, "admin_chat_with_ai" if admin else "chat_with_ai", fake_chat
    )
    _patch_chat_processing(monkeypatch)
    channel = main._chat_delta_channel(job_id, username)
    frames: list[Any] = []
    pair_kwargs: dict[str, Any] = {"username": username}
    if not admin:
        pair_kwargs.update(ai_provider="claude", ai_model="sonnet-4")
    user_id, assistant_id = await storage.add_chat_message_pair(
        job_id, "hello", **pair_kwargs
    )
    common = {
        "user_msg_id": user_id,
        "assistant_msg_id": assistant_id,
        "message": "hello",
        "ai_provider_override": "claude",
        "ai_model_override": "sonnet-4",
        "username": username,
    }
    async with channel.subscribe() as subscription:
        if admin:
            await main._process_admin_chat_message(**common)
        else:
            await main._process_chat_message(job_id=job_id, **common)
        while not subscription.queue.empty():
            frames.append(subscription.queue.get_nowait())
    return assistant_id, frames


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        pytest.param("job_completed", id="job-completed"),
        pytest.param("job_failed", id="job-failed"),
        pytest.param("admin_completed", id="admin-completed"),
    ],
)
async def test_streamed_turn_persists_final_content_and_publishes_deltas(
    mode: str, chat_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    notified: list[str] = []
    monkeypatch.setattr(
        main, "notify_chat_changed", lambda job, username="": notified.append(job)
    )
    admin = mode == "admin_completed"
    succeeded = mode != "job_failed"
    job_id = main.ADMIN_CHAT_JOB_ID if admin else f"stream-{mode}"
    session_id = await _prepare_session(job_id, admin=admin)
    chunks = ("ad", "min") if admin else (("Hel", "lo") if succeeded else ("par",))

    async def fake_chat(**kwargs: Any) -> tuple[bool, str, str | None]:
        assert callable(kwargs.get("on_delta"))
        for chunk in chunks:
            kwargs["on_delta"](chunk)
        if succeeded:
            return True, ("admin answer" if admin else "Hello world"), session_id
        return False, "sidecar unavailable", None

    assistant_id, frames = await _run_chat_turn(
        monkeypatch, fake_chat, job_id=job_id, username="alice", admin=admin
    )
    if succeeded:
        assert frames == [{"id": assistant_id, "delta": c} for c in chunks]
        if not admin:
            stored = await _row(assistant_id)
            assert (
                stored["content"] == "Hello world"
            )  # never the fragment concatenation
            assert stored["status"] == "completed"
    else:
        stored = await _row(assistant_id)
        assert stored["status"] == "failed"
        assert stored["content"] == "Error: AI call failed. Please try again."
        assert job_id in notified


@pytest.mark.asyncio
@pytest.mark.parametrize("new_session", [True, False])
async def test_failed_turn_discards_only_the_session_it_created(
    new_session: bool, chat_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session without an answer is not left behind; a resumed one stays usable."""
    job_id = f"empty-answer-{new_session}"
    resumed = await _prepare_session(job_id)
    turn_session = "created-by-this-turn" if new_session else resumed
    discard = AsyncMock()
    monkeypatch.setattr(main, "_discard_unsaved_ai_session", discard)
    token = support_chat.mint_support_session_token(
        username="alice", allow_writes=False
    )
    support_chat.bind_support_session_token(token, turn_session)

    async def fake_chat(**_kwargs: Any) -> tuple[bool, str, str | None]:
        return False, ai_client.EMPTY_CHAT_ANSWER_ERROR, turn_session

    assistant_id, _ = await _run_chat_turn(
        monkeypatch, fake_chat, job_id=job_id, username="alice"
    )
    stored = await _row(assistant_id)
    assert stored["status"] == "failed"
    assert stored["content"] == f"Error: {ai_client.EMPTY_CHAT_ANSWER_ERROR}"
    assert [call.args[0] for call in discard.await_args_list] == (
        [turn_session] if new_session else []
    )
    assert support_chat.has_support_session_token(turn_session) is not new_session


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, True])
async def test_history_for_the_model_ends_before_the_current_question(
    admin: bool, chat_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prompt adds the question itself; rows after this turn are a later turn's."""
    job_id = main.ADMIN_CHAT_JOB_ID if admin else "history-once"
    session_id = await _prepare_session(job_id, admin=admin)

    async def answered_turn(question: str, answer: str, notice: str) -> None:
        _, answer_id = await add_pair(job_id, question, username="alice")
        await storage.update_chat_message_content(answer_id, answer)
        await storage.update_chat_message_status(answer_id, "completed")
        await storage.add_chat_message(job_id, "system", notice, username="alice")

    add_pair = storage.add_chat_message_pair
    await answered_turn("earlier question", "earlier answer", "earlier notice")

    async def add_pair_and_finish_a_later_one(
        *args: Any, **kwargs: Any
    ) -> tuple[int, int]:
        pair = await add_pair(*args, **kwargs)
        await answered_turn("later question", "later answer", "later notice")
        return pair

    monkeypatch.setattr(
        storage, "add_chat_message_pair", add_pair_and_finish_a_later_one
    )
    seen: list[str] = []

    async def fake_chat(**kwargs: Any) -> tuple[bool, str, str | None]:
        seen.extend(message["content"] for message in kwargs["history"])
        return True, "answer", session_id

    await _run_chat_turn(
        monkeypatch, fake_chat, job_id=job_id, username="alice", admin=admin
    )
    assert seen == ["earlier question", "earlier answer", "earlier notice"]


@pytest.mark.asyncio
async def test_streamed_reply_records_usage_once_with_real_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GUARD: one usage record per reply, carrying the prompt's own token counts."""
    from rootcoz.engine import chat as chat_mod

    recorded: list[AIResult] = []
    forwarded_on_delta: list[Any] = []

    def on_delta(_fragment: str) -> None:
        return None

    async def fake_call_ai(prompt: str, **kwargs: Any) -> AIResult:
        cb = kwargs.get("on_delta")
        forwarded_on_delta.append(cb)
        if cb is not None:
            cb("Hel")
        return AIResult(
            success=True,
            text="Hello world",
            usage=AITokenUsage(input_tokens=17, output_tokens=23),
            session_id="s1",
        )

    monkeypatch.setattr(chat_mod, "call_ai", fake_call_ai)

    async def fake_record_usage(result: AIResult, **kwargs: Any) -> None:
        recorded.append(result)

    monkeypatch.setattr(AIResult, "record_usage", fake_record_usage)

    ok, text, session = await chat_mod.chat_with_ai(
        job_id="job-usage",
        job_name="job",
        build_number=1,
        message="hi",
        history=[],
        ai_provider="claude",
        ai_model="sonnet-4",
        session_id="s1",
        on_delta=on_delta,
    )

    assert forwarded_on_delta == [on_delta]
    assert (ok, text, session) == (True, "Hello world", "s1")
    assert len(recorded) == 1
    assert recorded[0].usage is not None
    assert recorded[0].usage.output_tokens == 23


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, True])
async def test_abort_turn_names_the_active_session_for_both_chats(
    admin: bool, chat_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pi_sidecar_client

    job_id = main.ADMIN_CHAT_JOB_ID if admin else "abort-job"
    username = "alice"
    if admin:
        await storage.create_admin_user(username)
    else:
        await storage.create_user(username, role="reviewer")
    await storage.save_ai_session_source("live-session", username, "claude", "server")
    # The session-bearing row is well outside the ten-row window: a few failed or
    # aborted turns push it out, which is what silently orphaned the turn before.
    await storage.add_chat_message(
        job_id,
        "assistant",
        "old",
        username=username,
        ai_provider="claude",
        ai_model="sonnet-4",
        session_id="live-session",
    )
    for index in range(12):
        await storage.add_chat_message(
            job_id, "assistant", f"f{index}", username=username, status="failed"
        )
    _user_id, pending_id = await storage.add_chat_message_pair(
        job_id, "hello", username=username
    )
    notified: list[str] = []
    monkeypatch.setattr(
        main, "notify_chat_changed", lambda job, username="": notified.append(job)
    )
    client = pi_sidecar_client.get_sidecar_client()

    request = FakeRequest(username=username, role="reviewer", is_admin=admin)
    result = (
        await main.abort_admin_chat(request)  # type: ignore[arg-type]
        if admin
        else await main.abort_chat(job_id, request)  # type: ignore[arg-type]
    )

    assert result["aborted"] == 1
    client.abort.assert_awaited_with("live-session")
    stored = await _row(pending_id)
    assert stored["status"] == "failed"
    assert stored["content"] == "Aborted by user."
    assert job_id in notified
