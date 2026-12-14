"""Same-resource tool calls in one model step run in LISTED order (#704).

A model sends independent tool calls in parallel by default, and "click A,
click B" on one browser tab looks independent. It is not: the two press and
release pairs overlapped, Chrome synthesised one click on the buttons' common
ancestor, and both calls answered ``ok`` with ``input_delivered: "yes"``.

A tool can now name the resource a call acts on, through
``metadata["serial_key"]`` (a callable taking the call's arguments, the same
convention as ``inline_wait_timeout``). Calls that share a key run one after
another, in the order the model listed them; every other call in the batch
stays concurrent. These tests drive ``SafeToolNode`` the way the graph does,
on both the async and the sync dispatch paths.
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph._internal._constants import CONFIG_KEY_RUNTIME
from langgraph.errors import GraphBubbleUp
from langgraph.runtime import DEFAULT_RUNTIME

from nymeria.vendor.react_agent.nodes import SafeToolNode, call_serial_key


def _config():
    return {
        "configurable": {
            CONFIG_KEY_RUNTIME: DEFAULT_RUNTIME,
            "thread_id": "t-serial",
            "user_id": "u-serial",
        }
    }


def _msg(tool_calls):
    return {"messages": [AIMessage(content="", tool_calls=tool_calls)]}


def _tab_key(args):
    tab = args.get("tab")
    return f"tab:{tab}" if tab is not None else None


class _Log:
    """Start and end marks in the order they happened, thread-safe."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self._lock = threading.Lock()
        # event -> callable, run when that mark lands (a stop mid-call, say).
        self.on: dict = {}

    def mark(self, event: str) -> None:
        with self._lock:
            self.events.append(event)
        hook = self.on.get(event)
        if hook is not None:
            hook()

    def overlapped(self, a: str, b: str) -> bool:
        """True when ``b`` started before ``a`` ended (or the reverse)."""
        e = self.events
        return e.index(f"start:{b}") < e.index(f"end:{a}") and e.index(f"start:{a}") < e.index(
            f"end:{b}"
        )


def _allowance(args):
    """A call may declare a longer kill timeout than the node's default."""
    return args.get("allow")


def _async_tools(log: _Log):
    @tool
    async def act(
        tab: int | None = None, label: str = "", delay: float = 0.05, allow: float | None = None
    ) -> str:
        """Acts on a tab."""
        log.mark(f"start:{label}")
        await asyncio.sleep(delay)
        log.mark(f"end:{label}")
        return f"{label}-done"

    @tool
    async def bubble(tab: int | None = None, label: str = "") -> str:
        """Acts on a tab, then interrupts the graph."""
        log.mark(f"start:{label}")
        # Long enough that the call behind it is parked waiting, not still
        # queued: a queued call is trivially never started.
        await asyncio.sleep(0.15)
        raise GraphBubbleUp("pause")

    @tool
    async def other(label: str = "", delay: float = 0.05) -> str:
        """A tool that names no resource."""
        log.mark(f"start:{label}")
        await asyncio.sleep(delay)
        log.mark(f"end:{label}")
        return f"{label}-done"

    act.metadata = {"serial_key": _tab_key, "inline_wait_timeout": _allowance}
    bubble.metadata = {"serial_key": _tab_key}
    return act, other, bubble


def _sync_tools(log: _Log):
    @tool
    def act(
        tab: int | None = None, label: str = "", delay: float = 0.05, allow: float | None = None
    ) -> str:
        """Acts on a tab."""
        log.mark(f"start:{label}")
        time.sleep(delay)
        log.mark(f"end:{label}")
        return f"{label}-done"

    @tool
    def bubble(tab: int | None = None, label: str = "") -> str:
        """Acts on a tab, then interrupts the graph."""
        log.mark(f"start:{label}")
        time.sleep(0.15)
        raise GraphBubbleUp("pause")

    @tool
    def other(label: str = "", delay: float = 0.05) -> str:
        """A tool that names no resource."""
        log.mark(f"start:{label}")
        time.sleep(delay)
        log.mark(f"end:{label}")
        return f"{label}-done"

    act.metadata = {"serial_key": _tab_key, "inline_wait_timeout": _allowance}
    bubble.metadata = {"serial_key": _tab_key}
    return act, other, bubble


def _node(mode: str, log: _Log, *, tool_timeout: int | None = None, abort=None) -> SafeToolNode:
    tools = _async_tools(log) if mode == "async" else _sync_tools(log)
    kwargs = {"tool_timeout": tool_timeout} if tool_timeout is not None else {}
    node = SafeToolNode(list(tools), **kwargs)
    if abort is not None:
        # The node reaches the thread's stop flag through the running agent;
        # there is none here, so hand it the flag directly.
        node._abort_event_for = lambda config: abort
    return node


def _run(
    mode: str,
    calls,
    *,
    tool_timeout: int | None = None,
    log: _Log | None = None,
    abort=None,
    config: dict | None = None,
):
    log = log or _Log()
    node = _node(mode, log, tool_timeout=tool_timeout, abort=abort)
    config = config or _config()
    if mode == "async":
        result = asyncio.run(node.ainvoke(_msg(calls), config))
    else:
        result = node.invoke(_msg(calls), config)
    return log, result


def _call(name: str, call_id: str, **args):
    return {"name": name, "args": args, "id": call_id}


MODES = pytest.mark.parametrize("mode", ["async", "sync"])


# ---------------------------------------------------------------------------
# The behaviour
# ---------------------------------------------------------------------------


@MODES
def test_two_calls_on_one_tab_run_one_after_another_in_listed_order(mode):
    """The slow call is listed FIRST, so finishing order alone would be
    b then a: only a real wait puts a's end before b's start."""
    log, result = _run(
        mode,
        [
            _call("act", "a", tab=1, label="a", delay=0.25),
            _call("act", "b", tab=1, label="b", delay=0.01),
        ],
    )

    assert log.events == ["start:a", "end:a", "start:b", "end:b"]
    assert [m.content for m in result["messages"]] == ["a-done", "b-done"]


@MODES
def test_calls_on_different_tabs_still_overlap(mode):
    log, _ = _run(
        mode,
        [
            _call("act", "a", tab=1, label="a", delay=0.25),
            _call("act", "b", tab=2, label="b", delay=0.25),
        ],
    )

    assert log.overlapped("a", "b")


@MODES
def test_a_call_that_names_no_resource_does_not_wait_for_the_chain(mode):
    log, _ = _run(
        mode,
        [
            _call("act", "a", tab=1, label="a", delay=0.25),
            _call("act", "b", tab=1, label="b", delay=0.05),
            _call("other", "c", label="c", delay=0.05),
            _call("act", "d", label="d", delay=0.05),  # no tab: no key
        ],
    )

    e = log.events
    # The chain held: b after a.
    assert e.index("end:a") < e.index("start:b")
    # The unkeyed calls ran alongside a, not behind it.
    assert e.index("start:c") < e.index("end:a")
    assert e.index("start:d") < e.index("end:a")


@MODES
def test_three_calls_on_one_tab_keep_their_listed_order(mode):
    log, result = _run(
        mode,
        [
            _call("act", "a", tab=7, label="a", delay=0.15),
            _call("act", "b", tab=7, label="b", delay=0.08),
            _call("act", "c", tab=7, label="c", delay=0.01),
        ],
    )

    assert log.events == ["start:a", "end:a", "start:b", "end:b", "start:c", "end:c"]
    assert [m.tool_call_id for m in result["messages"]] == ["a", "b", "c"]


@MODES
def test_two_chains_run_side_by_side(mode):
    log, _ = _run(
        mode,
        [
            _call("act", "a1", tab=1, label="a1", delay=0.2),
            _call("act", "b1", tab=2, label="b1", delay=0.2),
            _call("act", "a2", tab=1, label="a2", delay=0.02),
            _call("act", "b2", tab=2, label="b2", delay=0.02),
        ],
    )

    e = log.events
    assert e.index("end:a1") < e.index("start:a2")
    assert e.index("end:b1") < e.index("start:b2")
    assert log.overlapped("a1", "b1")


@MODES
def test_a_later_call_still_runs_when_the_earlier_one_failed(mode):
    """Ordering is not stop-on-error: each call is still its own call, as it
    was when they ran side by side."""
    log = _Log()

    if mode == "async":

        @tool
        async def act(tab: int | None = None, label: str = "", fail: bool = False) -> str:
            """Acts on a tab."""
            log.mark(f"start:{label}")
            await asyncio.sleep(0.02)
            log.mark(f"end:{label}")
            if fail:
                raise RuntimeError("boom")
            return f"{label}-done"
    else:

        @tool
        def act(tab: int | None = None, label: str = "", fail: bool = False) -> str:
            """Acts on a tab."""
            log.mark(f"start:{label}")
            time.sleep(0.02)
            log.mark(f"end:{label}")
            if fail:
                raise RuntimeError("boom")
            return f"{label}-done"

    act.metadata = {"serial_key": _tab_key}
    node = SafeToolNode([act])
    calls = [
        _call("act", "a", tab=1, label="a", fail=True),
        _call("act", "b", tab=1, label="b"),
    ]
    result = (
        asyncio.run(node.ainvoke(_msg(calls), _config()))
        if mode == "async"
        else node.invoke(_msg(calls), _config())
    )

    assert log.events == ["start:a", "end:a", "start:b", "end:b"]
    by_id = {m.tool_call_id: m.content for m in result["messages"]}
    assert "boom" in by_id["a"]
    assert by_id["b"] == "b-done"


@MODES
def test_a_waiting_call_is_timed_from_its_own_start_not_the_batch(mode):
    """tool_timeout=2 and the first call takes 1.4s: a second call clocked
    from the batch start would have 0.6s left for 1.2s of work and be killed
    for the time it spent waiting its turn."""
    log, result = _run(
        mode,
        [
            _call("act", "a", tab=1, label="a", delay=1.4),
            _call("act", "b", tab=1, label="b", delay=1.2),
        ],
        tool_timeout=2,
    )

    by_id = {m.tool_call_id: m.content for m in result["messages"]}
    assert by_id == {"a": "a-done", "b": "b-done"}
    assert log.events == ["start:a", "end:a", "start:b", "end:b"]


@MODES
def test_a_call_waiting_behind_a_longer_allowed_one_is_not_killed_while_it_waits(mode):
    """The earlier call declares a longer allowance than the node default and
    uses it; the later one has only the default. Its clock must not run while
    it is still waiting: at 1s it has not started, and judged from the batch
    start it would be reported as timed out without ever running."""
    log, result = _run(
        mode,
        [
            _call("act", "a", tab=1, label="a", delay=1.6, allow=5),
            _call("act", "b", tab=1, label="b", delay=0.05),
        ],
        tool_timeout=1,
    )

    by_id = {m.tool_call_id: m.content for m in result["messages"]}
    assert by_id == {"a": "a-done", "b": "b-done"}
    assert log.events == ["start:a", "end:a", "start:b", "end:b"]


# ---------------------------------------------------------------------------
# A chain is a small ordered batch: it stops when the turn is stopped
# ---------------------------------------------------------------------------


@MODES
def test_a_stop_during_one_call_cancels_the_calls_still_waiting_behind_it(mode):
    """Click "Delete" then click "Confirm", sent together, and the user hits
    stop during the first: the second must not start after the stop."""
    abort = threading.Event()
    log = _Log()
    log.on["start:delete"] = abort.set

    _, result = _run(
        mode,
        [
            _call("act", "a", tab=1, label="delete", delay=0.2),
            _call("act", "b", tab=1, label="confirm", delay=0.01),
            _call("act", "c", tab=1, label="third", delay=0.01),
            # Already running on another tab when the stop landed: unaffected.
            _call("act", "d", tab=2, label="elsewhere", delay=0.2),
        ],
        log=log,
        abort=abort,
    )

    by_id = {m.tool_call_id: m.content for m in result["messages"]}
    assert "start:confirm" not in log.events
    assert "start:third" not in log.events
    assert "cancelled before this call ran" in by_id["b"]
    assert "cancelled before this call ran" in by_id["c"]
    # The call that was running finished its own way, as did the other tab's.
    assert by_id["a"] == "delete-done"
    assert by_id["d"] == "elsewhere-done"
    # Every call still gets its message, in the order sent.
    assert [m.tool_call_id for m in result["messages"]] == ["a", "b", "c", "d"]


@MODES
def test_no_stop_means_no_cancellation(mode):
    """The stop flag exists and stays clear: the chain runs whole."""
    _, result = _run(
        mode,
        [_call("act", "a", tab=1, label="a"), _call("act", "b", tab=1, label="b")],
        abort=threading.Event(),
    )

    assert [m.content for m in result["messages"]] == ["a-done", "b-done"]


@MODES
def test_a_call_waiting_behind_one_that_interrupts_the_graph_never_runs(mode):
    """The interrupt propagates and the batch's results are thrown away, so a
    call that had not started must not act for a result nobody will read."""
    log = _Log()
    node = _node(mode, log)
    calls = [
        _call("bubble", "a", tab=1, label="a"),
        _call("act", "b", tab=1, label="b", delay=0.01),
    ]

    if mode == "async":

        async def drive() -> None:
            with pytest.raises(GraphBubbleUp):
                await node.ainvoke(_msg(calls), _config())
            # Stay in the loop: a released waiter would run here.
            await asyncio.sleep(0.3)

        asyncio.run(drive())
    else:
        with pytest.raises(GraphBubbleUp):
            node.invoke(_msg(calls), _config())
        time.sleep(0.3)

    assert log.events == ["start:a"]


def test_a_call_reported_as_timed_out_before_it_started_never_runs_later():
    """One worker, held by a hung call past the deadline: the queued call is
    reported as timed out without having run. It must not then run once the
    worker frees up, after the model was already told it did not."""
    log = _Log()
    config = _config()
    config["max_concurrency"] = 1

    _, result = _run(
        "sync",
        [
            _call("other", "a", label="a", delay=1.5),
            _call("other", "b", label="b", delay=0.01),
        ],
        tool_timeout=1,
        log=log,
        config=config,
    )

    by_id = {m.tool_call_id: m.content for m in result["messages"]}
    assert "timed out" in by_id["a"] and "timed out" in by_id["b"]
    # Past the moment the hung call lets go of the worker.
    deadline = time.monotonic() + 3
    while "end:a" not in log.events and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.3)
    assert "end:a" in log.events
    assert "start:b" not in log.events


@MODES
def test_a_hung_call_is_killed_alone_and_lets_the_next_one_go(mode):
    """The chain must never wait forever: when the earlier call is killed at
    its own timeout, the later one runs (and is not charged for the wait)."""
    log, result = _run(
        mode,
        [
            _call("act", "a", tab=1, label="a", delay=5.0),
            _call("act", "b", tab=1, label="b", delay=0.05),
        ],
        tool_timeout=1,
    )

    by_id = {m.tool_call_id: m.content for m in result["messages"]}
    assert "timed out" in by_id["a"]
    assert by_id["b"] == "b-done"
    assert log.events.index("start:b") > log.events.index("start:a")
    assert "end:b" in log.events


@MODES
def test_a_single_call_and_an_unkeyed_batch_behave_as_before(mode):
    log, result = _run(mode, [_call("act", "a", tab=1, label="a")])
    assert [m.content for m in result["messages"]] == ["a-done"]

    log, result = _run(
        mode,
        [
            _call("other", "a", label="a", delay=0.2),
            _call("other", "b", label="b", delay=0.2),
        ],
    )
    assert log.overlapped("a", "b")
    assert [m.tool_call_id for m in result["messages"]] == ["a", "b"]


# ---------------------------------------------------------------------------
# The key itself
# ---------------------------------------------------------------------------


def test_the_key_comes_from_the_tools_metadata_and_these_arguments():
    assert call_serial_key({"serial_key": _tab_key}, {"tab": 4}) == "tab:4"
    assert call_serial_key({"serial_key": _tab_key}, {}) is None
    assert call_serial_key(None, {"tab": 4}) is None
    assert call_serial_key({}, {"tab": 4}) is None
    assert call_serial_key({"serial_key": "not callable"}, {"tab": 4}) is None


def test_a_resolver_that_raises_or_answers_nonsense_means_no_key():
    def boom(_args):
        raise RuntimeError("no")

    assert call_serial_key({"serial_key": boom}, {"tab": 4}) is None
    assert call_serial_key({"serial_key": lambda _a: ""}, {}) is None
    assert call_serial_key({"serial_key": lambda _a: 42}, {}) is None
    # Arguments that are not a mapping reach the resolver as an empty one.
    assert call_serial_key({"serial_key": _tab_key}, None) is None


@MODES
def test_different_tools_sharing_a_key_are_one_chain(mode):
    log = _Log()

    def make(name: str):
        if mode == "async":

            async def body(tab: int = 0, delay: float = 0.05) -> str:
                log.mark(f"start:{name}")
                await asyncio.sleep(delay)
                log.mark(f"end:{name}")
                return f"{name}-done"
        else:

            def body(tab: int = 0, delay: float = 0.05) -> str:
                log.mark(f"start:{name}")
                time.sleep(delay)
                log.mark(f"end:{name}")
                return f"{name}-done"

        body.__name__ = name
        body.__doc__ = f"{name} a tab."
        made = tool(body)
        made.metadata = {"serial_key": lambda args: f"tab:{args.get('tab')}"}
        return made

    node = SafeToolNode([make("click"), make("read")])
    calls = [
        _call("click", "a", tab=1, delay=0.25),
        _call("read", "b", tab=1, delay=0.01),
    ]
    if mode == "async":
        asyncio.run(node.ainvoke(_msg(calls), _config()))
    else:
        node.invoke(_msg(calls), _config())

    assert log.events == ["start:click", "end:click", "start:read", "end:read"]


# ---------------------------------------------------------------------------
# The browser tools declare their tab
# ---------------------------------------------------------------------------


def test_every_tab_addressed_chrome_tool_shares_one_key_per_tab():
    from nymeria.tools.chrome_browser import CHROME_BROWSER_TOOLS

    keyed = {}
    for chrome_tool in CHROME_BROWSER_TOOLS:
        if "tab_id" not in chrome_tool.args:
            continue
        key = call_serial_key(chrome_tool.metadata, {"tab_id": 5})
        assert key is not None, f"{chrome_tool.name} takes a tab_id and declares no serial key"
        keyed[chrome_tool.name] = key
    # The ones a model most often sends together.
    for name in ("chrome_act", "chrome_batch", "chrome_navigate", "chrome_read_page", "chrome_screenshot"):
        assert name in keyed
    assert len(set(keyed.values())) == 1, "one tab is one resource, whatever the tool"

    from nymeria.tools.chrome_browser import chrome_act

    assert call_serial_key(chrome_act.metadata, {"tab_id": 5}) != call_serial_key(
        chrome_act.metadata, {"tab_id": 6}
    )


@pytest.mark.parametrize("tab_id", [None, "", "abc", True, 1.5, [1], float("nan"), float("inf")])
def test_a_chrome_call_without_a_real_tab_id_names_no_resource(tab_id):
    from nymeria.tools.chrome_browser import chrome_act, chrome_tabs

    assert call_serial_key(chrome_act.metadata, {"tab_id": tab_id}) is None
    # A tab-free call (list, create) is not part of any tab's chain.
    assert call_serial_key(chrome_tabs.metadata, {"action": "list"}) is None


@pytest.mark.parametrize("tab_id", ["5", " 5 ", 5.0])
def test_a_tab_id_that_validates_as_the_number_is_the_same_tab(tab_id):
    """Models do send "5" or 5.0 for an integer argument, and both validate
    as tab 5; neither may open a second chain beside the real one."""
    from nymeria.tools.chrome_browser import chrome_act

    assert call_serial_key(chrome_act.metadata, {"tab_id": tab_id}) == call_serial_key(
        chrome_act.metadata, {"tab_id": 5}
    )


def test_the_act_docstring_says_same_tab_calls_run_in_order():
    from nymeria.tools.chrome_browser import chrome_act

    doc = " ".join((chrome_act.description or "").split())
    assert "run one after another, in the order you list them" in doc
    # And what ordering does NOT give, which is the trap left over.
    assert "still runs if an earlier one failed" in doc
    assert "TIMED OUT" in doc and "may still be finishing" in doc


# ---------------------------------------------------------------------------
# A target reached by name keeps its key
# ---------------------------------------------------------------------------


def test_a_chrome_call_made_through_tool_invoke_joins_the_same_tabs_chain():
    """The node reads the call as the model emitted it, which for a by-name
    call is `tool_invoke`, not the chrome tool. Without delegation two clicks
    on one tab sent that way would race where the direct pair runs in order."""
    from nymeria.tools.chrome_browser import chrome_act
    from nymeria.tools.tool_invoke import tool_invoke

    direct = call_serial_key(chrome_act.metadata, {"tab_id": 5})
    by_name = call_serial_key(
        tool_invoke.metadata,
        {"name": "chrome_act", "arguments": {"tab_id": 5, "action": "click", "ref": "@e1"}},
    )

    assert direct is not None
    assert by_name == direct
    # Another tab is another chain, by name as well.
    assert by_name != call_serial_key(
        tool_invoke.metadata, {"name": "chrome_act", "arguments": {"tab_id": 6}}
    )


def test_the_self_test_transport_keeps_its_targets_key_too():
    """`self_invoke_tool` is the other by-name door, with its own spelling."""
    from nymeria.core.self_agent import self_invoke_tool
    from nymeria.tools.chrome_browser import chrome_act

    assert call_serial_key(
        self_invoke_tool.metadata,
        {"tool_name": "chrome_act", "arguments_json": '{"tab_id": 5, "action": "click"}'},
    ) == call_serial_key(chrome_act.metadata, {"tab_id": 5})
    assert (
        call_serial_key(
            self_invoke_tool.metadata, {"tool_name": "bash_execute", "arguments_json": "{}"}
        )
        is None
    )


def test_tool_invoke_reads_arguments_a_provider_stringified():
    from nymeria.tools.chrome_browser import chrome_act
    from nymeria.tools.tool_invoke import tool_invoke

    assert call_serial_key(
        tool_invoke.metadata, {"name": " chrome_act ", "arguments": '{"tab_id": 5}'}
    ) == call_serial_key(chrome_act.metadata, {"tab_id": 5})


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"name": None, "arguments": {"tab_id": 5}},
        {"name": "no_such_tool", "arguments": {"tab_id": 5}},
        # A real tool that names no resource.
        {"name": "bash_execute", "arguments": {"command": "true"}},
        {"name": "chrome_act", "arguments": "not json"},
        {"name": "chrome_act", "arguments": [5]},
        {"name": "chrome_act"},
    ],
)
def test_tool_invoke_names_no_resource_when_the_target_names_none(args):
    from nymeria.tools.tool_invoke import tool_invoke

    assert call_serial_key(tool_invoke.metadata, args) is None


def test_two_by_name_clicks_on_one_tab_run_in_listed_order():
    """End to end through the node: a by-name pair is ordered exactly as the
    direct pair is. The stand-in carries the real tool_invoke's metadata."""
    from nymeria.tools.tool_invoke import tool_invoke as real_tool_invoke

    log = _Log()

    @tool("tool_invoke")
    async def stand_in(name: str, arguments: dict | None = None) -> str:
        """Runs a tool by name."""
        label = (arguments or {}).get("ref", "")
        log.mark(f"start:{label}")
        # The first listed call is the slow one, so finishing order alone
        # would put the second first.
        await asyncio.sleep(0.25 if label == "first" else 0.01)
        log.mark(f"end:{label}")
        return f"{label}-done"

    stand_in.metadata = dict(real_tool_invoke.metadata or {})
    node = SafeToolNode([stand_in])
    def by_name(call_id: str, tab_id: int, ref: str) -> dict:
        return {
            "name": "tool_invoke",
            "args": {"name": "chrome_act", "arguments": {"tab_id": tab_id, "ref": ref}},
            "id": call_id,
        }

    # Another tab is not held behind the pair.
    calls = [by_name("a", 5, "first"), by_name("b", 5, "second"), by_name("c", 6, "elsewhere")]

    asyncio.run(node.ainvoke(_msg(calls), _config()))

    events = log.events
    assert events.index("end:first") < events.index("start:second")
    assert events.index("start:elsewhere") < events.index("end:first")
