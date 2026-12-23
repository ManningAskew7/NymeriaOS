"""The MCP server's agent-to-agent tools and its surface as a whole.

Written from the expected-behaviours list of the MCP rebuild pass
(``shipped/03``, 2026-12-09): the server exposes exactly ten stable tool names; a client finds a
callable thread with ``list_callable_threads``, sends it a request with
``prompt_callable_thread`` and collects the reply with ``wait_for_reply``.
The three tools are thin fronts over ``GET /agents/threads`` and the
``/thread-requests`` routes (covered in ``test_api_thread_requests_router.py``),
so what is under test here is the wire shape, the identity each call carries,
the liveness of a long wait, and that a refusal is a result, never a raise.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

import nymeria.mcp_server as mcp_server
from nymeria import mcp_auth
from nymeria.mcp_backend_client import NymeriaAPIError


class _Backend:
    """Fake backend client recording every call it is handed."""

    def __init__(self, *, get=None, post=None, post_delay: float = 0.0):
        self._get, self._post, self._post_delay = get, post, post_delay
        self.calls: list[dict] = []

    async def get(self, path, *, params=None, act_as=None):
        self.calls.append({"method": "GET", "path": path, "act_as": act_as})
        if isinstance(self._get, Exception):
            raise self._get
        return self._get

    async def post(self, path, *, json_body=None, params=None, act_as=None, timeout=None):
        self.calls.append(
            {"method": "POST", "path": path, "json_body": json_body, "act_as": act_as, "timeout": timeout}
        )
        if self._post_delay:
            await asyncio.sleep(self._post_delay)
        if isinstance(self._post, Exception):
            raise self._post
        return self._post


def _use(monkeypatch, backend: _Backend) -> _Backend:
    monkeypatch.setattr(mcp_server, "_get_client", lambda: backend)
    return backend


_RECEIPT = {
    "status": "open",
    "text": "[Requested]: request_id=req-1a2b3c4d target=Researcher ...",
    "request_id": "req-1a2b3c4d",
    "target_thread_id": "agent-researcher-1",
    "callable_name": "Researcher",
}


# --- 18: the surface -------------------------------------------------------------------


def test_the_server_registers_exactly_the_ten_documented_tools():
    registered = [tool.name for tool in asyncio.run(mcp_server.mcp.list_tools())]

    assert sorted(registered) == sorted(mcp_server.TOOL_NAMES)
    assert len(registered) == 10
    assert not [name for name in registered if name.startswith("nymeria_")]


def test_every_tool_describes_itself_and_the_server_teaches_the_request_flow():
    tools = {tool.name: tool for tool in asyncio.run(mcp_server.mcp.list_tools())}

    for name, tool in tools.items():
        assert len(tool.description or "") > 80, f"{name} has no real description"
    instructions = mcp_server.mcp.instructions or ""
    flow = [instructions.index(name) for name in mcp_server.TOOL_NAMES[:3]]
    assert flow == sorted(flow)  # list, then prompt, then wait, in that order
    assert "nothing is pushed" in instructions


# --- 19: list_callable_threads ---------------------------------------------------------


def test_listing_shows_name_id_and_description_and_nothing_else(monkeypatch):
    backend = _use(
        monkeypatch,
        _Backend(
            get={
                "threads": [
                    {
                        "thread_id": "agent-researcher-1",
                        "callable": True,
                        "callable_name": "Researcher",
                        "callable_description": "Finds and cites sources",
                        "system_prompt": "SECRET INSTRUCTIONS",
                        "enabled_tools": ["bash_execute"],
                    },
                    {"thread_id": "agent-coder-2", "callable_name": "Coder", "callable_description": None},
                ],
                "total": 2,
            }
        ),
    )

    result = asyncio.run(mcp_server.list_callable_threads())

    assert result == {
        "threads": [
            {"name": "Researcher", "thread_id": "agent-researcher-1", "description": "Finds and cites sources"},
            {"name": "Coder", "thread_id": "agent-coder-2", "description": ""},
        ],
        "total": 2,
    }
    assert backend.calls == [{"method": "GET", "path": "/agents/threads", "act_as": "default"}]


def test_a_listing_the_backend_refuses_comes_back_as_an_error_result(monkeypatch):
    _use(monkeypatch, _Backend(get=NymeriaAPIError(401, "Invalid token", {"detail": "Invalid token"})))

    result = asyncio.run(mcp_server.list_callable_threads())

    assert result["error"] == "Invalid token" and result["status_code"] == 401
    assert "threads" not in result


# --- 20: prompt_callable_thread --------------------------------------------------------


def test_a_request_reaches_the_backend_as_asked_and_its_answer_comes_back_whole(monkeypatch):
    backend = _use(monkeypatch, _Backend(post=dict(_RECEIPT)))

    result = asyncio.run(
        mcp_server.prompt_callable_thread(
            thread="  Researcher ", task="Summarise the Q3 incident log", from_name="Claude Code"
        )
    )

    assert result == _RECEIPT
    assert len(backend.calls) == 1
    call = backend.calls[0]
    assert call["path"] == "/thread-requests" and call["act_as"] == "default"
    assert call["json_body"] == {
        "target": "Researcher",
        "task": "Summarise the Q3 incident log",
        "wait_seconds": 0,
        "if_busy": "queue",
        "from_name": "Claude Code",
        "client": "mcp",
    }


def test_an_unnamed_caller_sends_no_name_at_all(monkeypatch):
    backend = _use(monkeypatch, _Backend(post=dict(_RECEIPT)))

    asyncio.run(mcp_server.prompt_callable_thread(thread="Researcher", task="t", if_busy="error"))

    body = backend.calls[0]["json_body"]
    assert "from_name" not in body and body["if_busy"] == "error"


@pytest.mark.parametrize(
    ("kwargs", "names"),
    [
        ({"thread": " ", "task": "t"}, "thread"),
        ({"thread": "Researcher", "task": "  "}, "task"),
        ({"thread": "Researcher", "task": "t", "if_busy": "steal"}, "if_busy"),
        ({"thread": "Researcher", "task": "t", "wait_seconds": -1}, "wait_seconds"),
        ({"thread": "Researcher", "task": "t", "wait_seconds": 99999}, "wait_seconds"),
    ],
)
def test_a_malformed_request_is_refused_before_the_backend_is_asked(monkeypatch, kwargs, names):
    backend = _use(monkeypatch, _Backend(post=dict(_RECEIPT)))

    result = asyncio.run(mcp_server.prompt_callable_thread(**kwargs))

    assert names in result["error"]
    assert backend.calls == []


def test_a_target_the_backend_does_not_know_is_an_error_result_not_a_raise(monkeypatch):
    detail = "No callable thread 'Nobody' on this account."
    _use(monkeypatch, _Backend(post=NymeriaAPIError(404, detail, {"detail": detail})))

    result = asyncio.run(mcp_server.prompt_callable_thread(thread="Nobody", task="t"))

    assert result["status_code"] == 404 and "Nobody" in result["error"]


# --- 20, 21: wait_for_reply ------------------------------------------------------------


def test_a_wait_asks_the_backend_about_that_request_and_returns_its_answer(monkeypatch):
    reply = {**_RECEIPT, "status": "replied", "text": "[Reply from Researcher] ...\nThree incidents."}
    backend = _use(monkeypatch, _Backend(post=reply))

    result = asyncio.run(mcp_server.wait_for_reply(request_id=" req-1a2b3c4d ", steps=99))

    assert result == reply
    call = backend.calls[0]
    assert call["path"] == "/thread-requests/req-1a2b3c4d/wait"
    assert call["json_body"] == {"timeout_seconds": 0, "steps": 20}  # steps clamped to the route's range


def test_a_request_id_cannot_steer_the_call_to_another_route(monkeypatch):
    backend = _use(monkeypatch, _Backend(post=dict(_RECEIPT)))

    asyncio.run(mcp_server.wait_for_reply(request_id="req-1/../../settings"))

    path = backend.calls[0]["path"]
    assert path == "/thread-requests/req-1%2F..%2F..%2Fsettings/wait"


_LISTING = {
    "requests": [
        {
            "request_id": "req-1a2b3c4d",
            "status": "open",
            "thread": "Researcher",
            "thread_id": "agent-researcher-1",
            "task": "summarise the incident",
        }
    ],
    "total": 1,
    "open": 1,
    "open_limit": 25,
}


@pytest.mark.parametrize("kwargs", [{}, {"request_id": None}, {"request_id": "  "}])
def test_a_wait_without_a_request_id_lists_the_callers_requests(monkeypatch, kwargs):
    """A lost id is found here, so the listing reads and never waits or asks."""
    backend = _use(monkeypatch, _Backend(get=dict(_LISTING), post=dict(_RECEIPT)))

    result = asyncio.run(mcp_server.wait_for_reply(timeout_seconds=30, **kwargs))

    note = result.pop("note")
    assert result == _LISTING
    # A caller that mistyped the argument must be able to tell it did not wait.
    assert "did not wait" in note and "request_id" in note
    assert backend.calls == [{"method": "GET", "path": "/thread-requests", "act_as": "default"}]


def test_a_listing_the_backend_refuses_is_the_error_result_with_no_note(monkeypatch):
    _use(monkeypatch, _Backend(get=NymeriaAPIError(429, "slow down", {})))

    result = asyncio.run(mcp_server.wait_for_reply())

    assert result["status_code"] == 429 and "note" not in result


def test_a_listing_is_read_as_the_connections_own_account(monkeypatch):
    backend = _use(monkeypatch, _Backend(get=dict(_LISTING)))

    _as(
        {"user_id": "bob", "role": "user"},
        lambda: mcp_server.wait_for_reply(user_id="someone-else"),
    )

    assert backend.calls[0]["act_as"] == "bob"


def test_the_read_only_tools_are_marked_and_the_three_that_act_are_not():
    tools = {tool.name: tool for tool in asyncio.run(mcp_server.mcp.list_tools())}

    marked = sorted(
        name for name, tool in tools.items() if tool.annotations and tool.annotations.readOnlyHint
    )

    assert marked == sorted(mcp_server.READ_ONLY_TOOL_NAMES)
    assert sorted(set(tools) - set(marked)) == ["chat", "prompt_callable_thread", "slash_command"]


def test_the_http_call_is_given_longer_than_the_wait_it_carries(monkeypatch):
    """The backend holds the call open for the whole wait: a read timeout at
    or under the wait would abort every wait that ran its course."""
    backend = _use(monkeypatch, _Backend(post=dict(_RECEIPT)))

    asyncio.run(mcp_server.wait_for_reply(request_id="req-1", timeout_seconds=120))
    asyncio.run(mcp_server.prompt_callable_thread(thread="Researcher", task="t", wait_seconds=300))

    waits = [call["timeout"].read for call in backend.calls]
    assert waits[0] > 120 and waits[1] > 300


def test_a_long_wait_proves_it_is_alive_and_a_check_stays_silent(monkeypatch):
    calls: list[tuple[float, float]] = []

    class _Reporter:
        async def report_progress(self, progress, total=None, message=None):
            calls.append((progress, total))

    monkeypatch.setattr(mcp_server.mcp, "get_context", lambda: _Reporter())
    monkeypatch.setattr(mcp_server, "_PROGRESS_INTERVAL_S", 0.02)
    _use(monkeypatch, _Backend(post=dict(_RECEIPT), post_delay=0.2))

    waited = asyncio.run(mcp_server.wait_for_reply(request_id="req-1", timeout_seconds=30))
    assert waited == _RECEIPT
    assert len(calls) >= 2, "a wait that outlives the interval must notify"

    calls.clear()
    asyncio.run(mcp_server.wait_for_reply(request_id="req-1"))  # timeout 0: a check
    assert calls == []


# --- 20: whose request it is -----------------------------------------------------------


def _as(identity: dict, coro_factory):
    token = mcp_auth.set_identity(identity)
    try:
        return asyncio.run(coro_factory())
    finally:
        mcp_auth.reset_identity(token)


def test_a_non_admin_connection_always_asks_as_itself(monkeypatch):
    backend = _use(monkeypatch, _Backend(get={"threads": []}, post=dict(_RECEIPT)))
    alice = {"user_id": "alice", "role": "user"}

    _as(alice, lambda: mcp_server.prompt_callable_thread(thread="R", task="t", user_id="bob"))
    _as(alice, lambda: mcp_server.wait_for_reply(request_id="req-1", user_id="bob"))
    _as(alice, lambda: mcp_server.list_callable_threads(user_id="bob"))

    assert [call["act_as"] for call in backend.calls] == ["alice", "alice", "alice"]


def test_an_admin_connection_may_act_as_a_named_user(monkeypatch):
    backend = _use(monkeypatch, _Backend(post=dict(_RECEIPT)))
    admin = {"user_id": "root", "role": "admin"}

    _as(admin, lambda: mcp_server.prompt_callable_thread(thread="R", task="t", user_id="bob"))
    _as(admin, lambda: mcp_server.prompt_callable_thread(thread="R", task="t"))

    assert [call["act_as"] for call in backend.calls] == ["bob", "root"]


# --- health carries the identity --------------------------------------------------------


def test_health_reports_the_backend_and_who_the_connection_acts_as(monkeypatch):
    class _HealthBackend(_Backend):
        async def get(self, path, *, params=None, act_as=None):
            self.calls.append({"method": "GET", "path": path, "act_as": act_as})
            if path == "/me":
                return {"user_id": "alice", "role": "user"}
            return {"status": "healthy"}

    backend = _use(monkeypatch, _HealthBackend())
    monkeypatch.setattr(mcp_server, "_resolve_api_url", lambda *a: "http://backend:8000")

    result = asyncio.run(mcp_server.health())

    assert result == {
        "status": "healthy",
        "api_url": "http://backend:8000",
        "identity": {"user_id": "alice", "role": "user"},
    }
    assert [call["path"] for call in backend.calls] == ["/health", "/me"]


def test_health_of_an_unreachable_backend_does_not_ask_who_you_are(monkeypatch):
    backend = _use(monkeypatch, _Backend(get=NymeriaAPIError(503, "backend unavailable")))
    monkeypatch.setattr(mcp_server, "_resolve_api_url", lambda *a: "http://backend:8000")

    result = asyncio.run(mcp_server.health())

    assert result["status_code"] == 503 and "identity" not in result
    assert [call["path"] for call in backend.calls] == ["/health"]


def test_health_with_a_token_that_does_not_resolve_keeps_health_and_flags_identity(monkeypatch):
    class _HealthBackend(_Backend):
        async def get(self, path, *, params=None, act_as=None):
            self.calls.append({"method": "GET", "path": path, "act_as": act_as})
            if path == "/me":
                raise NymeriaAPIError(401, "Invalid API key", {"detail": "Invalid API key"})
            return {"status": "healthy"}

    _use(monkeypatch, _HealthBackend())
    monkeypatch.setattr(mcp_server, "_resolve_api_url", lambda *a: "http://backend:8000")

    result = asyncio.run(mcp_server.health())

    assert result["status"] == "healthy" and "error" not in result
    assert result["identity"]["status_code"] == 401
    assert result["identity"]["error"] == "Invalid API key"


def test_health_of_a_backend_that_times_out_says_so_and_stops(monkeypatch):
    """An httpx timeout stringifies to "": it must not read as a healthy
    backend with an empty error."""
    backend = _use(monkeypatch, _Backend(get=httpx.ConnectTimeout("")))
    monkeypatch.setattr(mcp_server, "_resolve_api_url", lambda *a: "http://backend:8000")

    result = asyncio.run(mcp_server.health())

    assert "did not answer in time" in result["error"] and result["type"] == "ConnectTimeout"
    assert "identity" not in result
    assert [call["path"] for call in backend.calls] == ["/health"]


# --- a wait that is lost is not a request that is lost ----------------------------------


def test_a_wait_that_times_out_in_transit_says_the_request_is_unaffected(monkeypatch):
    _use(monkeypatch, _Backend(post=httpx.ReadTimeout("")))

    result = asyncio.run(mcp_server.wait_for_reply(request_id="req-1", timeout_seconds=5))

    assert "did not answer in time" in result["error"]
    assert "wait_for_reply(request_id) again" in result["hint"]
    assert "request itself is unaffected" in result["hint"]


def test_a_request_call_lost_in_transit_points_at_the_listing_not_at_a_resend(monkeypatch):
    """The id never arrived, so the way back is the listing."""
    _use(monkeypatch, _Backend(post=httpx.ReadTimeout("")))

    result = asyncio.run(
        mcp_server.prompt_callable_thread(thread="Researcher", task="t", wait_seconds=5)
    )

    assert "request_id" not in result
    assert "wait_for_reply with no request_id" in result["hint"]
    assert "before sending the task again" in result["hint"]


def test_a_refusal_that_is_not_a_timeout_carries_no_timeout_hint(monkeypatch):
    _use(monkeypatch, _Backend(post=NymeriaAPIError(404, "Unknown request_id", {})))

    result = asyncio.run(mcp_server.wait_for_reply(request_id="req-1", timeout_seconds=5))

    assert result["status_code"] == 404 and "hint" not in result


def test_a_cancelled_wait_does_not_leave_the_backend_call_running(monkeypatch):
    state = {"started": False, "cancelled": False}

    class _Held(_Backend):
        async def post(self, path, *, json_body=None, params=None, act_as=None, timeout=None):
            state["started"] = True
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                state["cancelled"] = True
                raise
            return dict(_RECEIPT)

    _use(monkeypatch, _Held())

    async def scenario():
        tool = asyncio.create_task(
            mcp_server.wait_for_reply(request_id="req-1", timeout_seconds=30)
        )
        for _ in range(200):
            if state["started"]:
                break
            await asyncio.sleep(0.01)
        tool.cancel()
        with pytest.raises(asyncio.CancelledError):
            await tool
        await asyncio.sleep(0.05)  # let the cancellation reach the held call
        # Read while the loop is still running: asyncio.run cancels every
        # leftover task as it closes, which would hide a call left behind.
        return dict(state)

    assert asyncio.run(scenario()) == {"started": True, "cancelled": True}


# --- the edges of the arguments ---------------------------------------------------------


def test_a_thread_marked_callable_but_unnamed_is_not_listed(monkeypatch):
    """A name is what a caller passes back; an entry without one is unusable."""
    _use(
        monkeypatch,
        _Backend(
            get={
                "threads": [
                    {"thread_id": "agent-a", "callable_name": "A", "callable_description": "x"},
                    {"thread_id": "agent-b", "callable_name": None},
                    {"thread_id": "agent-c", "callable_name": ""},
                ]
            }
        ),
    )

    result = asyncio.run(mcp_server.list_callable_threads())

    assert [t["thread_id"] for t in result["threads"]] == ["agent-a"] and result["total"] == 1


@pytest.mark.parametrize(
    ("kwargs", "sent"),
    [
        ({"timeout_seconds": 3600}, {"timeout_seconds": 3600, "steps": 5}),
        ({"steps": 0}, {"timeout_seconds": 0, "steps": 1}),
        ({"steps": -4}, {"timeout_seconds": 0, "steps": 1}),
        ({"timeout_seconds": "45", "steps": "3"}, {"timeout_seconds": 45, "steps": 3}),
    ],
)
def test_a_wait_sends_the_bounds_it_was_given_within_the_routes_range(monkeypatch, kwargs, sent):
    backend = _use(monkeypatch, _Backend(post=dict(_RECEIPT)))

    asyncio.run(mcp_server.wait_for_reply(request_id="req-1", **kwargs))

    assert backend.calls[0]["json_body"] == sent


@pytest.mark.parametrize(
    ("kwargs", "names"),
    [
        ({"timeout_seconds": -1}, "timeout_seconds must be between 0 and 3600"),
        ({"timeout_seconds": 3601}, "timeout_seconds must be between 0 and 3600"),
        ({"timeout_seconds": "soon"}, "whole numbers"),
    ],
)
def test_a_wait_outside_its_bounds_says_which_bound(monkeypatch, kwargs, names):
    backend = _use(monkeypatch, _Backend(post=dict(_RECEIPT)))

    result = asyncio.run(mcp_server.wait_for_reply(request_id="req-1", **kwargs))

    assert names in result["error"] and backend.calls == []


def test_an_admin_collects_as_the_user_the_request_was_made_for(monkeypatch):
    backend = _use(monkeypatch, _Backend(post=dict(_RECEIPT)))
    admin = {"user_id": "root", "role": "admin"}

    _as(admin, lambda: mcp_server.wait_for_reply(request_id="req-1", timeout_seconds=1, user_id="bob"))

    assert backend.calls[0]["act_as"] == "bob"


# --- nothing the server says names a tool that is gone ----------------------------------


def test_no_text_a_client_can_read_names_a_retired_tool():
    """The rebuild dropped the ``nymeria_`` prefix. Descriptions, the server
    instructions and every string in the module (error texts, hints) are what
    a client model acts on, so a stale name there sends it to a tool that does
    not exist. The only ``nymeria_*`` words left are setting names."""
    import inspect
    import re

    settings_names = {
        "nymeria_service_token",
        "nymeria_mcp_chat_wait_seconds",
        "nymeria_claude_code_block_seconds",
        "nymeria_data",
    }
    tools = asyncio.run(mcp_server.mcp.list_tools())
    client_visible = "\n".join([mcp_server.mcp.instructions or ""] + [t.description or "" for t in tools])

    assert re.findall(r"nymeria_[a-z0-9_]+", client_visible) == []
    in_module = set(re.findall(r"\bnymeria_[a-z0-9_]+", inspect.getsource(mcp_server)))
    assert in_module <= settings_names, sorted(in_module - settings_names)
