"""Tests for consume_autonomous_firehose (the shared bot SSE firehose loop).

These exercise the reconnect/parse loop that discord_bot and telegram_bot share
(slice 21 F7). The bots' own delegation is locked separately by the
inspect.getsource guards in test_discord_sse_migration.py /
test_telegram_sse_migration.py; here we drive the helper directly against a fake
httpx client so the loop's behavior (parse routing, status backoff, stop
semantics, reconnect logging) is pinned.
"""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

import httpx
import pytest

from nymeria.triggers import sse_consumer
from nymeria.triggers.api_client import NymeriaAPIClient
from nymeria.triggers.discord_bot import NymeriaDiscordBot
from nymeria.triggers.sse_consumer import consume_autonomous_firehose
from nymeria.triggers.telegram_bot import NymeriaTelegramBot


def _client(api_key: str = "key", *, on_disk: str | None = None) -> NymeriaAPIClient:
    """The real thin client the bots hold; ``on_disk`` is what its refresher finds."""
    return NymeriaAPIClient(
        base_url="http://api.test",
        api_key=api_key,
        token_refresher=(lambda: on_disk) if on_disk is not None else None,
    )


class _FakeResponse:
    def __init__(self, status_code: int, lines: list[str]):
        self.status_code = status_code
        self._lines = lines

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _RaisingStream:
    """A stream context manager whose entry raises (ConnectError/ReadTimeout)."""

    def __init__(self, exc: Exception):
        self._exc = exc

    async def __aenter__(self):
        raise self._exc

    async def __aexit__(self, *exc):
        return False


class _StreamCM:
    def __init__(self, response: _FakeResponse):
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, *exc):
        return False


class _FakeAsyncClient:
    def __init__(self, connections: list):
        self._connections = connections
        self.requests: list[tuple] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def stream(self, method, url, headers=None):
        self.requests.append((method, url, headers))
        conn = self._connections.pop(0)
        if isinstance(conn, Exception):
            return _RaisingStream(conn)
        return _StreamCM(conn)


def _install_fake_httpx(monkeypatch, connections: list) -> dict:
    """Point sse_consumer.httpx.AsyncClient at a fake replaying `connections`.

    Each while-loop iteration constructs a fresh AsyncClient, so the scripted
    connections are shared across the per-iteration clients via one list.
    """
    shared = list(connections)
    captured: dict = {"clients": []}

    def _factory(*args, **kwargs):
        client = _FakeAsyncClient(shared)
        captured["clients"].append(client)
        return client

    monkeypatch.setattr(sse_consumer.httpx, "AsyncClient", _factory)
    return captured


def _stop_on_sleep(monkeypatch) -> dict:
    """Replace asyncio.sleep with a no-op that records and flips a stop flag."""
    state = {"flag": False, "sleeps": []}

    async def _sleep(delay):
        state["sleeps"].append(delay)
        state["flag"] = True

    monkeypatch.setattr(sse_consumer.asyncio, "sleep", _sleep)
    return state


def _data(obj) -> str:
    return f"data: {json.dumps(obj)}"


def test_firehose_dispatches_events_and_skips_noise(monkeypatch, caplog):
    seen: list = []

    async def on_event(event):
        seen.append(event)

    lines = [
        _data({"type": "x", "n": 1}),
        ": keepalive comment frame",
        "",
        "data: :comment payload",
        _data({"type": "y"}),
    ]
    _install_fake_httpx(monkeypatch, [_FakeResponse(200, lines)])
    sleep_state = _stop_on_sleep(monkeypatch)

    with caplog.at_level(logging.INFO):
        asyncio.run(
            consume_autonomous_firehose(
                api=_client("key"),
                on_event=on_event,
                log_label="API",
                logger=logging.getLogger("test.firehose.api"),
                should_stop=lambda: sleep_state["flag"],
            )
        )

    # Only the two real data events are dispatched; comment/blank frames are
    # skipped via parse_sse_data_line.
    assert seen == [{"type": "x", "n": 1}, {"type": "y"}]
    assert "API SSE listener connecting to http://api.test/autonomous/stream" in caplog.text
    assert "API SSE connected, listening for events" in caplog.text
    assert "API SSE listener stopped" in caplog.text


def test_firehose_uses_admin_firehose_request(monkeypatch):
    async def on_event(event):
        pass

    captured = _install_fake_httpx(monkeypatch, [_FakeResponse(200, [])])
    sleep_state = _stop_on_sleep(monkeypatch)

    asyncio.run(
        consume_autonomous_firehose(
            api=_client("secret-key"),
            on_event=on_event,
            log_label="API",
            logger=logging.getLogger("test.firehose.req"),
            should_stop=lambda: sleep_state["flag"],
        )
    )

    method, url, headers = captured["clients"][0].requests[0]
    assert method == "GET"
    assert url == "http://api.test/autonomous/stream"
    assert headers == {"Authorization": "Bearer secret-key", "X-Nymeria-Act-As": "*"}


def test_firehose_backs_off_on_non_200(monkeypatch, caplog):
    calls: list = []

    async def on_event(event):
        calls.append(event)

    _install_fake_httpx(monkeypatch, [_FakeResponse(503, [])])
    sleep_state = _stop_on_sleep(monkeypatch)

    with caplog.at_level(logging.ERROR):
        asyncio.run(
            consume_autonomous_firehose(
                api=_client("key"),
                on_event=on_event,
                log_label="API",
                logger=logging.getLogger("test.firehose.status"),
                should_stop=lambda: sleep_state["flag"],
            )
        )

    assert calls == []
    assert "SSE connection failed: 503" in caplog.text
    assert sleep_state["sleeps"] == [3]  # one backoff sleep at the initial delay


def test_firehose_stop_mid_stream_skips_remaining_events(monkeypatch):
    seen: list = []

    async def on_event(event):
        seen.append(event)

    lines = [_data({"type": "first"}), _data({"type": "second"})]
    _install_fake_httpx(monkeypatch, [_FakeResponse(200, lines)])
    _stop_on_sleep(monkeypatch)

    # should_stop flips True once the first event has been dispatched, so the
    # mid-stream check returns before the second event.
    asyncio.run(
        consume_autonomous_firehose(
            api=_client("key"),
            on_event=on_event,
            log_label="API",
            logger=logging.getLogger("test.firehose.mid"),
            should_stop=lambda: len(seen) >= 1,
        )
    )

    assert seen == [{"type": "first"}]


def test_firehose_connect_error_backs_off_then_reconnects(monkeypatch, caplog):
    seen: list = []
    state = {"stop": False}

    async def on_event(event):
        seen.append(event)
        state["stop"] = True  # stop once the post-reconnect event arrives

    # Two failed connections, then a successful one delivering an event. Proves
    # the loop reconnects after errors and the 3->6 exponential backoff ramp.
    _install_fake_httpx(
        monkeypatch,
        [
            httpx.ConnectError("refused"),
            httpx.ConnectError("refused again"),
            _FakeResponse(200, [_data({"type": "after_reconnect"})]),
        ],
    )
    sleeps: list = []

    async def _sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(sse_consumer.asyncio, "sleep", _sleep)

    with caplog.at_level(logging.WARNING):
        asyncio.run(
            consume_autonomous_firehose(
                api=_client("key"),
                on_event=on_event,
                log_label="API",
                logger=logging.getLogger("test.firehose.connect"),
                should_stop=lambda: state["stop"],
            )
        )

    # The event only arrives if the loop reconnected past both ConnectErrors.
    assert seen == [{"type": "after_reconnect"}]
    # Exponential backoff ramp across the two failures.
    assert sleeps == [3, 6]
    # The warning names the bare base_url, not the full /autonomous/stream URL.
    assert "Cannot reach API at http://api.test, retrying in 3s" in caplog.text
    assert "autonomous/stream, retrying" not in caplog.text


class _CancellingResponse(_FakeResponse):
    async def aiter_lines(self):
        yield f"data: {json.dumps({'type': 't'})}"
        raise asyncio.CancelledError()


def test_firehose_without_should_stop_loops_until_cancelled(monkeypatch, caplog):
    seen: list = []

    async def on_event(event):
        seen.append(event)

    # Telegram shape: should_stop=None -> while True (stopped() always False).
    # CancelledError raised inside the stream is caught by the loop's
    # `except asyncio.CancelledError: return`, the clean exit telegram relies on.
    _install_fake_httpx(monkeypatch, [_CancellingResponse(200, [])])

    async def _sleep(delay):
        raise AssertionError("trailing sleep must not run; cancelled mid-stream")

    monkeypatch.setattr(sse_consumer.asyncio, "sleep", _sleep)

    with caplog.at_level(logging.INFO):
        asyncio.run(
            consume_autonomous_firehose(
                api=_client("key"),
                on_event=on_event,
                log_label="Telegram",
                logger=logging.getLogger("test.firehose.tg"),
                should_stop=None,
            )
        )

    assert seen == [{"type": "t"}]
    # No terminal "stopped" log: the while-True loop never falls through.
    assert "Telegram SSE listener stopped" not in caplog.text


def test_firehose_abandons_a_silent_stream_and_reconnects(monkeypatch, caplog):
    """A half-open stream (headers, then not one byte) is dropped after the
    read-silence bound and the loop reconnects, instead of waiting forever.

    Real loopback server and real httpx: the bound is enforced by the
    transport, which the fake client above cannot exercise. The API sends a
    keepalive every 10s, so total silence means the connection is dead.
    """
    monkeypatch.setattr(sse_consumer, "FIREHOSE_READ_TIMEOUT_SECONDS", 0.3)
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    seen: list = []
    accepted: list[int] = []
    state = {"stop": False}

    async def scenario() -> None:
        holds: list[asyncio.Event] = []

        async def handle(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            accepted.append(len(accepted) + 1)
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Connection: close\r\n\r\n"
            )
            if len(accepted) >= 2:
                writer.write(b'data: {"type": "after_reconnect"}\n\n')
            await writer.drain()
            hold = asyncio.Event()
            holds.append(hold)
            await hold.wait()  # never another byte: the half-open case
            writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        async def on_event(event):
            seen.append(event)
            state["stop"] = True

        try:
            await asyncio.wait_for(
                consume_autonomous_firehose(
                    api=NymeriaAPIClient(base_url=f"http://127.0.0.1:{port}", api_key="key"),
                    on_event=on_event,
                    log_label="API",
                    logger=logging.getLogger("test.firehose.silent"),
                    should_stop=lambda: state["stop"],
                    initial_delay=0.01,
                ),
                timeout=5,
            )
        finally:
            for hold in holds:
                hold.set()
            server.close()
            await server.wait_closed()

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())

    assert accepted == [1, 2]
    assert seen == [{"type": "after_reconnect"}]
    assert "API SSE stream silent for 0.3s" in caplog.text


# Service-token rotation. The firehose is how autonomous results (TODOs,
# triggers) reach chat, and it is the one bot connection that outlives a
# rotation: a captured token keeps the bot looking healthy while it polls fine
# and delivers nothing, retrying a 401 forever.


def _auth(client: _FakeAsyncClient) -> str:
    return client.requests[0][2]["Authorization"]


def _run_until(monkeypatch, api, connections, *, stop_after_events=1, sleep_stops=True):
    """Replay ``connections``; stop once ``stop_after_events`` arrived, or at a sleep if ``sleep_stops``."""
    events: list = []
    done = {"flag": False}

    async def on_event(event):
        events.append(event)
        if len(events) >= stop_after_events:
            done["flag"] = True

    captured = _install_fake_httpx(monkeypatch, connections)
    sleeps: list = []

    async def _sleep(delay):
        sleeps.append(delay)
        done["flag"] = done["flag"] or sleep_stops

    monkeypatch.setattr(sse_consumer.asyncio, "sleep", _sleep)
    asyncio.run(
        consume_autonomous_firehose(
            api=api,
            on_event=on_event,
            log_label="API",
            logger=logging.getLogger("test.firehose.rotation"),
            should_stop=lambda: done["flag"],
        )
    )
    return events, sleeps, captured


def test_firehose_reconnect_recovers_from_a_rotated_token_with_no_restart(monkeypatch):
    # The bot booted on the old token, the app re-minted, and the stream
    # dropped. The reconnect answers 401; the file holds the new token.
    api = _client("nym_old", on_disk="nym_new")
    events, sleeps, captured = _run_until(
        monkeypatch,
        api,
        [_FakeResponse(401, []), _FakeResponse(200, [_data({"type": "task_completed"})])],
    )

    assert events == [{"type": "task_completed"}], "delivery must resume on the same process"
    assert [_auth(c) for c in captured["clients"]] == ["Bearer nym_old", "Bearer nym_new"]
    assert sleeps == [], "a token that just rotated is retried at once, not after a backoff"
    assert api.api_key == "nym_new"


def test_firehose_reconnect_uses_a_token_another_call_already_refreshed(monkeypatch):
    # The usual order in a bot: the 60 s bindings poll hits the 401 first and
    # refreshes the shared client, so the firehose's next connect must simply
    # read the client, with no 401 at all.
    api = _client("nym_old")

    async def on_event(event):
        api.api_key = "nym_new"
        api._headers = {"Authorization": "Bearer nym_new"}

    captured = _install_fake_httpx(
        monkeypatch,
        [_FakeResponse(200, [_data({"type": "first"})]), _FakeResponse(200, [])],
    )
    sleep_count = {"n": 0}

    async def _sleep(delay):
        sleep_count["n"] += 1

    monkeypatch.setattr(sse_consumer.asyncio, "sleep", _sleep)
    asyncio.run(
        consume_autonomous_firehose(
            api=api,
            on_event=on_event,
            log_label="API",
            logger=logging.getLogger("test.firehose.rotation"),
            should_stop=lambda: sleep_count["n"] >= 2,
        )
    )

    assert [_auth(c) for c in captured["clients"]] == ["Bearer nym_old", "Bearer nym_new"]


def test_firehose_backs_off_when_the_401_token_is_also_what_is_on_disk(monkeypatch, caplog):
    # Nothing newer to try: reconnecting at once would hammer the API's
    # auth-failure rate limiter, so this stays an ordinary failed connect.
    api = _client("nym_old", on_disk="nym_old")
    with caplog.at_level(logging.ERROR):
        events, sleeps, captured = _run_until(monkeypatch, api, [_FakeResponse(401, [])])

    assert events == []
    assert sleeps == [3]
    assert len(captured["clients"]) == 1
    assert "SSE connection failed: 401" in caplog.text


def test_firehose_backs_off_on_a_401_with_no_refresher(monkeypatch):
    # An operator-pinned token: the client has nothing to refresh from.
    events, sleeps, captured = _run_until(monkeypatch, _client("nym_old"), [_FakeResponse(401, [])])

    assert events == []
    assert sleeps == [3]
    assert len(captured["clients"]) == 1


def test_firehose_only_a_401_touches_the_token(monkeypatch):
    # A 503 says nothing about credentials, even with a newer token on disk.
    api = _client("nym_current", on_disk="nym_newer")
    events, sleeps, captured = _run_until(monkeypatch, api, [_FakeResponse(503, [])])

    assert events == []
    assert sleeps == [3]
    assert len(captured["clients"]) == 1
    assert api.api_key == "nym_current"


def test_firehose_keeps_the_rotated_token_for_later_reconnects(monkeypatch):
    api = _client("nym_old", on_disk="nym_new")
    events, _, captured = _run_until(
        monkeypatch,
        api,
        [
            _FakeResponse(401, []),
            _FakeResponse(200, [_data({"type": "one"})]),
            _FakeResponse(200, [_data({"type": "two"})]),
        ],
        stop_after_events=2,
        sleep_stops=False,
    )

    assert [e["type"] for e in events] == ["one", "two"]
    assert [_auth(c) for c in captured["clients"]] == ["Bearer nym_old", "Bearer nym_new", "Bearer nym_new"]


def test_firehose_retries_when_the_client_refreshed_while_the_connect_was_in_flight(monkeypatch):
    # The 401 belongs to the token the request SENT. If another call swapped
    # the client's token during the connect, that token is the answer, not a
    # reason to back off.
    api = _client("nym_old", on_disk="nym_new")

    class _RefreshedMeanwhile(_FakeResponse):
        async def __aenter__(self):
            return self

        @property
        def status_code(self):
            api.api_key = "nym_new"
            api._headers = {"Authorization": "Bearer nym_new"}
            return 401

        @status_code.setter
        def status_code(self, _value):
            pass

    events, sleeps, captured = _run_until(
        monkeypatch,
        api,
        [_RefreshedMeanwhile(401, []), _FakeResponse(200, [_data({"type": "delivered"})])],
    )

    assert events == [{"type": "delivered"}]
    assert sleeps == []
    assert [_auth(c) for c in captured["clients"]] == ["Bearer nym_old", "Bearer nym_new"]


# The bots' real listeners against the real consumer: a call the consumer
# rejects kills the listener task, and the bot then looks healthy while
# delivering nothing, which is exactly what a source-text guard cannot see.


def test_discord_listener_delivers_through_the_real_consumer(monkeypatch):
    received: list = []

    async def on_event(event):
        received.append(event)
        state["closed"] = True

    state = {"closed": False}
    fake_bot = SimpleNamespace(
        api=_client("nym_old", on_disk="nym_new"),
        _handle_sse_event=on_event,
        is_closed=lambda: state["closed"],
    )
    captured = _install_fake_httpx(
        monkeypatch, [_FakeResponse(401, []), _FakeResponse(200, [_data({"type": "task_completed"})])]
    )

    asyncio.run(NymeriaDiscordBot._api_sse_listener(fake_bot))

    assert received == [{"type": "task_completed"}]
    assert [_auth(c) for c in captured["clients"]] == ["Bearer nym_old", "Bearer nym_new"]


def test_telegram_listener_delivers_through_the_real_consumer(monkeypatch):
    received: list = []

    async def on_event(event):
        received.append(event)

    fake_bot = SimpleNamespace(api=_client("nym_old", on_disk="nym_new"), _handle_firehose_event=on_event)
    captured = _install_fake_httpx(
        monkeypatch, [_FakeResponse(401, []), _FakeResponse(200, [_data({"type": "task_completed"})])]
    )

    async def _cancel_at_the_backoff(_delay):
        # Telegram passes no should_stop: its listener ends by cancellation.
        raise asyncio.CancelledError

    monkeypatch.setattr(sse_consumer.asyncio, "sleep", _cancel_at_the_backoff)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(NymeriaTelegramBot._api_sse_listener(fake_bot))

    assert received == [{"type": "task_completed"}]
    assert [_auth(c) for c in captured["clients"]] == ["Bearer nym_old", "Bearer nym_new"]
