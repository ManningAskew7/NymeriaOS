"""SafeToolNode's per-call kill honours a tool's declared inline wait.

A callable-thread call with ``wait_seconds``, ``wait_for_reply``, and
``spawn_thread(prompt=, wait_seconds=)`` wait a caller-settable time for
ANOTHER thread's reply and return before that wait lapses. The node must not
kill them at ``tool_timeout``: a tool whose ``metadata["inline_wait_timeout"]``
callable returns a kill timeout for the call's arguments gets that timeout;
every other tool keeps ``tool_timeout``. Written from behaviour 16 of
``tmp/request-reply-plan.md``.

Same harness as the other tool-node tests: ``DEFAULT_RUNTIME`` injected
through ``config[configurable][__pregel_runtime]``.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph._internal._constants import CONFIG_KEY_RUNTIME
from langgraph.runtime import DEFAULT_RUNTIME

from nymeria.vendor.react_agent.nodes import SafeToolNode


def _config(thread_id: str = "t-wait", *, sequential: bool = False):
    configurable: dict = {
        CONFIG_KEY_RUNTIME: DEFAULT_RUNTIME,
        "thread_id": thread_id,
        "user_id": "u-wait",
    }
    if sequential:
        configurable["sequential_tools"] = True
    return {"configurable": configurable}


def _msg(tool_calls):
    return {"messages": [AIMessage(content="", tool_calls=tool_calls)]}


def _by_id(result):
    return {m.tool_call_id: m for m in result["messages"]}


def _sync_tools():
    @tool
    def waits(x: str = "") -> str:
        """Blocks past tool_timeout, as a call waiting on another thread does."""
        time.sleep(2.5)
        return "answered"

    @tool
    def plain(x: str = "") -> str:
        """Blocks past tool_timeout with no declared inline wait. It finishes
        BEFORE the waiting sibling on purpose: a node that judged calls in
        index order would find it already done when it got round to it and
        return its text; a per-call deadline kills it at tool_timeout."""
        time.sleep(2.0)
        return "should-not-finish"

    waits.metadata = {"inline_wait_timeout": lambda args: 6.0}
    return waits, plain


@pytest.mark.parametrize("sequential", [False, True])
def test_declared_inline_wait_outlives_tool_timeout_while_a_plain_tool_is_killed(sequential):
    waits, plain = _sync_tools()
    node = SafeToolNode([waits, plain], tool_timeout=1)
    calls = [
        {"name": "waits", "args": {}, "id": "a"},
        {"name": "plain", "args": {}, "id": "b"},
    ]

    result = node.invoke(_msg(calls), _config(sequential=sequential))

    by_id = _by_id(result)
    assert by_id["a"].content == "answered"
    assert "[Error]" in by_id["b"].content and "timed out after 1 seconds" in by_id["b"].content
    assert by_id["b"].status == "error"


def test_async_path_honours_the_declared_inline_wait():
    @tool
    async def waits(x: str = "") -> str:
        """Blocks past tool_timeout."""
        await asyncio.sleep(2.5)
        return "answered"

    @tool
    async def plain(x: str = "") -> str:
        """Blocks the same time, undeclared."""
        await asyncio.sleep(2.5)
        return "should-not-finish"

    waits.metadata = {"inline_wait_timeout": lambda args: 6.0}
    node = SafeToolNode([waits, plain], tool_timeout=1)
    calls = [
        {"name": "waits", "args": {}, "id": "a"},
        {"name": "plain", "args": {}, "id": "b"},
    ]

    result = asyncio.run(node.ainvoke(_msg(calls), _config()))

    by_id = _by_id(result)
    assert by_id["a"].content == "answered"
    assert "timed out after 1 seconds" in by_id["b"].content


def test_kill_timeout_is_derived_from_the_calls_own_arguments():
    seen_args: list[dict] = []

    @tool
    def waits(timeout_seconds: int = 0) -> str:
        """Records nothing; the derivation is what is under test."""
        return "ok"

    def derive(args):
        seen_args.append(dict(args))
        return float(args.get("timeout_seconds") or 0) + 60.0

    waits.metadata = {"inline_wait_timeout": derive}

    @tool
    def plain(x: str = "") -> str:
        """No declaration."""
        return "ok"

    node = SafeToolNode([waits, plain], tool_timeout=300)

    assert node._call_timeout({"name": "waits", "args": {"timeout_seconds": 7000}, "id": "a"}) == 7060.0
    assert seen_args == [{"timeout_seconds": 7000}]
    # A declared wait under tool_timeout never lowers the kill.
    assert node._call_timeout({"name": "waits", "args": {"timeout_seconds": 10}, "id": "a"}) == 300.0
    assert node._call_timeout({"name": "plain", "args": {}, "id": "b"}) == 300.0
    assert node._call_timeout({"name": "unknown-tool", "args": {}, "id": "c"}) == 300.0


def test_declaration_returning_none_or_raising_falls_back_to_tool_timeout():
    @tool
    def none_tool(x: str = "") -> str:
        """Declares, but this call is not a wait."""
        return "ok"

    @tool
    def raising_tool(x: str = "") -> str:
        """Its derivation is broken."""
        return "ok"

    none_tool.metadata = {"inline_wait_timeout": lambda args: None}

    def boom(args):
        raise ValueError("bad args")

    raising_tool.metadata = {"inline_wait_timeout": boom}
    node = SafeToolNode([none_tool, raising_tool], tool_timeout=45)

    assert node._call_timeout({"name": "none_tool", "args": {}, "id": "a"}) == 45.0
    assert node._call_timeout({"name": "raising_tool", "args": {}, "id": "b"}) == 45.0


def test_timeout_message_names_the_effective_seconds():
    @tool
    def waits(x: str = "") -> str:
        """Outlives even its declared wait."""
        time.sleep(4.0)
        return "never"

    waits.metadata = {"inline_wait_timeout": lambda args: 2.0}
    node = SafeToolNode([waits], tool_timeout=1)

    result = node.invoke(_msg([{"name": "waits", "args": {}, "id": "a"}]), _config())

    content = _by_id(result)["a"].content
    assert "timed out after 2 seconds" in content


@pytest.mark.parametrize(
    "transport, target_arg",
    [("tool_invoke", "name"), ("self_invoke_tool", "tool_name")],
)
def test_a_killed_by_name_call_names_its_target_and_how_to_recover(transport, target_arg):
    """#571: a by-name call is capped at tool_timeout whatever its target would
    get directly. The generic "do not retry this tool" would retire the
    transport for a limit that belongs to one call."""

    def body(**kwargs) -> str:
        time.sleep(3.0)
        return "never"

    from langchain_core.tools import StructuredTool

    stand_in = StructuredTool.from_function(
        func=body,
        name=transport,
        description="Stand-in for the by-name transport: outlives tool_timeout.",
        args_schema={
            "type": "object",
            "properties": {target_arg: {"type": "string"}},
            "required": [target_arg],
        },
    )
    node = SafeToolNode([stand_in], tool_timeout=1)

    result = node.invoke(
        _msg([{"name": transport, "args": {target_arg: "slow_target"}, "id": "a"}]), _config()
    )

    message = _by_id(result)["a"]
    assert message.status == "error" and message.name == transport
    assert (
        f"'slow_target', called through {transport}, did not finish within the 1 second "
        f"limit for a call made through {transport}, so the call was abandoned"
    ) in message.content
    # A sync target is not stopped by the kill, so the message must not say so.
    assert "may still be running or may already have taken effect" in message.content
    assert "check before repeating anything that changes state" in message.content
    assert "try again with a much shorter wait" in message.content
    assert "report the issue to the user" in message.content
    assert "Do NOT retry this tool" not in message.content and "was stopped" not in message.content


def test_a_directly_called_tool_keeps_the_generic_timeout_message():
    @tool
    def plain(name: str = "") -> str:
        """A direct call whose own argument happens to be called ``name``."""
        time.sleep(3.0)
        return "never"

    node = SafeToolNode([plain], tool_timeout=1)

    result = node.invoke(_msg([{"name": "plain", "args": {"name": "x"}, "id": "a"}]), _config())

    content = _by_id(result)["a"].content
    assert "Tool 'plain' timed out after 1 seconds" in content
    assert "Do NOT retry this tool" in content and "called through" not in content


def test_the_real_tools_declare_their_waits():
    """The production tools carry the declaration the node reads."""
    from nymeria.agents.tool_factory import create_callable_thread_tool
    from nymeria.core.thread_config import ThreadConfig
    from nymeria.tools.spawn_thread import spawn_thread
    from nymeria.tools.thread_requests import wait_for_reply

    callable_tool = create_callable_thread_tool(
        ThreadConfig(thread_id="t", callable=True, callable_name="Helper")
    )
    node = SafeToolNode([callable_tool, wait_for_reply, spawn_thread], tool_timeout=300)

    # A waiting call is killed at its wait plus the margin, never at tool_timeout.
    assert node._call_timeout({"name": "Helper", "args": {"task": "x", "wait_seconds": 500}, "id": "a"}) == 560.0
    assert node._call_timeout({"name": "wait_for_reply", "args": {"request_id": "r", "timeout_seconds": 400}, "id": "b"}) == 460.0
    assert node._call_timeout({"name": "spawn_thread", "args": {"title": "t", "prompt": "p", "wait_seconds": 500}, "id": "c"}) == 560.0
    # Calls that do not wait keep the plain tool_timeout.
    assert node._call_timeout({"name": "Helper", "args": {"task": "x"}, "id": "d"}) == 300.0
    assert node._call_timeout({"name": "wait_for_reply", "args": {"request_id": "r"}, "id": "e"}) == 300.0
    assert node._call_timeout({"name": "spawn_thread", "args": {"title": "t"}, "id": "f"}) == 300.0



# --- #571 end to end: the real node, the real tool_invoke, the real wait ----


class _LedgerAgent:
    """Enough agent for tool_invoke's gate and the request ledger's wait."""

    def __init__(self, tools):
        from types import SimpleNamespace

        from nymeria.core.thread_lock_manager import ThreadLockManager

        self._tools = list(tools)
        self._thread_locks = ThreadLockManager()
        self.accounts_repo = SimpleNamespace(get_thread_owner=lambda tid: "owner")
        self.thread_config_manager = SimpleNamespace(get_config=lambda tid: None)
        self._default_graph = SimpleNamespace(
            get_state=lambda config: SimpleNamespace(values={"messages": []})
        )
        self.edges: set = set()

    def _compute_tool_superset(self, user_id, thread_id):
        return list(self._tools), {t.name for t in self._tools}

    def register_callable_invocation(self, parent, child):
        self.edges.add((parent, child))

    def unregister_callable_invocation(self, parent, child):
        self.edges.discard((parent, child))


@pytest.fixture
def by_name_wait(monkeypatch):
    """A caller thread with one open request and tool_invoke wired to reach
    the real ``wait_for_reply``. Yields ``(agent, request, tool_invoke, tr)``."""
    import importlib
    import sys

    import nymeria.tools.tool_invoke  # noqa: F401 - ensure submodule import
    import nymeria.tools.utils as utils_mod
    from nymeria.core import thread_requests as tr
    from nymeria.core.agent import set_current_agent
    from nymeria.core.pending_prompt_queue import reset_pending_queue_for_tests
    from nymeria.tools.thread_requests import wait_for_reply

    ti = sys.modules["nymeria.tools.tool_invoke"]
    hooks = importlib.import_module("nymeria.core.hooks.dispatch")
    tr.reset_for_tests()
    reset_pending_queue_for_tests()
    hooks.reset()
    agent = _LedgerAgent([wait_for_reply])
    set_current_agent(agent)
    monkeypatch.setattr(ti, "current_agent", lambda: agent)
    monkeypatch.setattr(utils_mod, "current_agent", lambda: agent)
    monkeypatch.setattr(ti, "caller_role", lambda user_id: "user")
    monkeypatch.setattr(tr, "wait_cap", lambda: 600.0)
    req = tr.open_request(
        caller_thread_id="t-wait",
        caller_user_id="u-wait",
        caller_name="Coordinator",
        target_thread_id="callee-thread",
        callable_name="Helper",
        task="find it",
    )
    yield agent, req, ti.tool_invoke, tr
    tr.reset_for_tests()
    reset_pending_queue_for_tests()
    hooks.reset()
    set_current_agent(None)


def _by_name_wait_call(req, seconds: int = 30):
    return _msg(
        [
            {
                "name": "tool_invoke",
                "args": {
                    "name": "wait_for_reply",
                    "arguments": {"request_id": req.id, "timeout_seconds": seconds},
                },
                "id": "a",
            }
        ]
    )


@pytest.mark.parametrize("drive", ["sync", "async"])
@pytest.mark.parametrize("sequential", [False, True])
def test_a_wait_reached_through_tool_invoke_returns_its_status_before_the_node_kills_it(
    by_name_wait, monkeypatch, drive, sequential
):
    """Called directly, this 30 s wait would get a 90 s kill. By name the node
    kills the transport at tool_timeout (4 s here), so the wait must come back
    under the by-name limit with its own status, and leave nothing behind."""
    agent, req, tool_invoke, tr = by_name_wait
    monkeypatch.setattr(tr, "by_name_wait_limit", lambda: 1.0)
    node = SafeToolNode([tool_invoke], tool_timeout=4)

    started = time.monotonic()
    if drive == "sync":
        result = node.invoke(_by_name_wait_call(req), _config(sequential=sequential))
    else:
        result = asyncio.run(node.ainvoke(_by_name_wait_call(req), _config(sequential=sequential)))
    elapsed = time.monotonic() - started

    content = _by_id(result)["a"].content
    assert content.startswith("[Waiting]") and "waited 1s" in content
    assert "This wait was limited to 1s because the call was made by name" in content
    assert elapsed < 3.0  # the wait's own return, not the 4 s kill
    # Nothing lingers: the one waiter slot and the stop-cascade edge are free.
    assert req.waiter is None and req.state == tr.STATE_OPEN and not agent.edges


def test_a_hook_that_holds_a_by_name_call_eats_into_the_wait_not_past_the_kill(
    by_name_wait, monkeypatch
):
    """PRE hooks run inside the dispatch while the node's clock is running: a
    hold of 1.5 s against a 2 s by-name limit leaves the wait one second, not
    two more."""
    import importlib

    from nymeria.core.hooks import HookEvent

    agent, req, tool_invoke, tr = by_name_wait
    monkeypatch.setattr(tr, "by_name_wait_limit", lambda: 2.0)
    hooks = importlib.import_module("nymeria.core.hooks.dispatch")

    async def hold(ctx):
        await asyncio.sleep(1.5)
        return None

    hooks.register(HookEvent.PRE_TOOL_USE, hold, name="hold")
    node = SafeToolNode([tool_invoke], tool_timeout=6)

    started = time.monotonic()
    result = node.invoke(_by_name_wait_call(req), _config())
    elapsed = time.monotonic() - started

    content = _by_id(result)["a"].content
    assert content.startswith("[Waiting]") and "limited to 1s" in content
    assert 1.5 <= elapsed < 3.4  # held 1.5 s, then waited what was left
    assert req.waiter is None and not agent.edges

