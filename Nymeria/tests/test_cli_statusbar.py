"""Configurable status bars (backlog #53, CLI modernization Phase 4).

Covers the layout value object and cli.json persistence
(``statusbar_config.py``), the renderer's layout-driven segment selection
(builtin keys, ``text:`` literals, ``script:`` refs), the ``/statusbar``
command, the ScriptSegmentRunner, and the Rich REPL under-prompt bar wiring.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from cli_fixtures import FakeTerminalCapabilities, run

from nymeria.triggers.cli.app import CLIApp, _RichReplRuntime
from nymeria.triggers.cli.commands import (
    CommandContext,
    CommandRegistry,
    ListCommandOutputSink,
)
from nymeria.triggers.cli.commands import statusbar as statusbar_commands
from nymeria.triggers.cli.header import (
    CLIHeaderSnapshot,
    HeaderHealthSnapshot,
    HeaderHealthStatus,
)
from nymeria.triggers.cli.rendering.rich_repl import RichReplRenderer
from nymeria.triggers.cli.rendering.status_bar import (
    CWD_PATH_MAX_CELLS,
    DEFAULT_SEGMENT_KEYS,
    StatusBarContext,
    StatusBarRenderer,
    cwd_label,
)
from nymeria.triggers.cli.script_segments import ScriptSegmentRunner
from nymeria.triggers.cli.state import create_initial_state
from nymeria.triggers.cli.statusbar_config import (
    StatusBarConfigError,
    StatusBarLayout,
    load_statusbar_layout,
    normalize_bar_name,
    normalize_segment_ref,
    save_statusbar_layout,
)
from nymeria.triggers.cli.theme import THEME_CONFIG_ENV


# ---------------------------------------------------------------------------
# Layout value object + persistence
# ---------------------------------------------------------------------------


def test_layout_roundtrip_preserves_other_config_keys(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "cli.json"
    monkeypatch.setenv(THEME_CONFIG_ENV, str(config_path))
    config_path.write_text(
        json.dumps({"theme": {"prompt": "#123456"}}),
        encoding="utf-8",
    )

    layout = StatusBarLayout(
        top=("model", "context"),
        under_prompt=("tps", "text:hi"),
    )
    save_statusbar_layout(layout)

    data = json.loads(config_path.read_text(encoding="utf-8"))
    assert data["theme"] == {"prompt": "#123456"}
    assert data["status_bar"] == {
        "top": ["model", "context"],
        "under_prompt": ["tps", "text:hi"],
    }
    assert load_statusbar_layout() == layout


def test_default_layout_removes_config_section(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "cli.json"
    monkeypatch.setenv(THEME_CONFIG_ENV, str(config_path))

    save_statusbar_layout(StatusBarLayout(top=("model",)))
    assert "status_bar" in json.loads(config_path.read_text(encoding="utf-8"))

    save_statusbar_layout(StatusBarLayout())
    assert json.loads(config_path.read_text(encoding="utf-8")) == {}
    assert load_statusbar_layout().is_default


def test_load_drops_malformed_refs_and_sections(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "cli.json"
    monkeypatch.setenv(THEME_CONFIG_ENV, str(config_path))
    config_path.write_text(
        json.dumps(
            {
                "status_bar": {
                    "top": ["model", "no-such-segment", 42, "text:ok"],
                    "under_prompt": "not-a-list",
                }
            }
        ),
        encoding="utf-8",
    )

    layout = load_statusbar_layout()
    assert layout.top == ("model", "text:ok")
    assert layout.under_prompt == ()


def test_all_invalid_top_list_falls_back_to_default_order(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """A hand-edited or downgraded config whose pinned top refs are ALL
    unknown must not pin a blank bar; it falls back to the default order."""
    config_path = tmp_path / "cli.json"
    monkeypatch.setenv(THEME_CONFIG_ENV, str(config_path))
    config_path.write_text(
        json.dumps({"status_bar": {"top": ["bogus-one", "bogus-two", 99]}}),
        encoding="utf-8",
    )

    layout = load_statusbar_layout()
    assert layout.top is None
    assert layout.is_default


def test_ref_and_bar_validation() -> None:
    assert normalize_bar_name("TOP") == "top"
    assert normalize_bar_name("bottom") == "under"
    assert normalize_bar_name("under_prompt") == "under"
    with pytest.raises(StatusBarConfigError):
        normalize_bar_name("sideways")

    assert normalize_segment_ref("Model") == "model"
    assert normalize_segment_ref("text:hello world") == "text:hello world"
    assert normalize_segment_ref("script:~/bin/x.sh") == "script:~/bin/x.sh"
    for bad in ("", "text:", "script:  ", "no-such-segment"):
        with pytest.raises(StatusBarConfigError):
            normalize_segment_ref(bad)


def test_script_commands_deduped_across_bars() -> None:
    layout = StatusBarLayout(
        top=("model", "script:one", "script:two"),
        under_prompt=("script:one", "text:x"),
    )
    assert layout.script_commands() == ("one", "two")
    assert StatusBarLayout().script_commands() == ()


# ---------------------------------------------------------------------------
# Renderer layout-driven segments
# ---------------------------------------------------------------------------


def _render(renderer: StatusBarRenderer, **context_kwargs: Any) -> str:
    state = create_initial_state(thread_id="thread-1", now=0.0)
    return renderer.render_text(
        state,
        capabilities=FakeTerminalCapabilities(width=160),
        context=StatusBarContext(**context_kwargs),
        now=0.0,
    )


def test_explicit_layout_pins_order_and_renders_text_literals() -> None:
    renderer = StatusBarRenderer()
    renderer.set_layout(("model", "text:release-42", "brand"))

    text = _render(renderer, model="claude-test", connection_label="local agent")

    assert text == "claude-test | release-42 | Nymeria"
    # The connection segment is registered but not in the layout.
    assert "local agent" not in text


def test_script_ref_uses_source_and_skips_when_unavailable() -> None:
    renderer = StatusBarRenderer()
    renderer.set_layout(("brand", "script:my-status.sh"))

    # No source installed: the ref renders nothing.
    assert _render(renderer) == "Nymeria"

    renderer.set_script_source(lambda command: f"ran {command}")
    assert _render(renderer) == "Nymeria | ran my-status.sh"

    renderer.set_script_source(lambda command: None)
    assert _render(renderer) == "Nymeria"

    def _boom(_command: str) -> str:
        raise RuntimeError("script source failure")

    renderer.set_script_source(_boom)
    assert _render(renderer) == "Nymeria"


def test_unknown_layout_key_is_skipped_and_none_restores_default() -> None:
    renderer = StatusBarRenderer()
    renderer.set_layout(("brand", "no-such-key"))
    assert _render(renderer) == "Nymeria"

    renderer.set_layout(None)
    assert renderer.layout is None
    text = _render(renderer, connection_label="local agent")
    assert text.startswith("Ready | thread-1 | local agent | ")
    # The default bar ends at the working directory: no brand.
    assert text.split(" | ")[-1] == cwd_label(max_path_cells=CWD_PATH_MAX_CELLS)


def test_empty_layout_renders_nothing() -> None:
    renderer = StatusBarRenderer()
    renderer.set_layout(())
    assert _render(renderer, model="claude-test") == ""


# ---------------------------------------------------------------------------
# /statusbar command
# ---------------------------------------------------------------------------


def _command_context() -> tuple[CommandContext, ListCommandOutputSink, list[Any]]:
    sink = ListCommandOutputSink()
    actions: list[Any] = []
    return CommandContext(output=sink, dispatch_state=actions.append), sink, actions


def test_statusbar_command_show_set_reset(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(THEME_CONFIG_ENV, str(tmp_path / "cli.json"))
    registry = CommandRegistry(include_builtins=False)
    statusbar_commands.register(registry)
    context, sink, actions = _command_context()

    show = run(registry.dispatch_async(context, "/statusbar show"))
    set_under = run(
        registry.dispatch_async(
            context,
            '/statusbar set under tps "text:hello world"',
        )
    )
    assert load_statusbar_layout().under_prompt == ("tps", "text:hello world")
    set_top = run(registry.dispatch_async(context, "/statusbar set top model context"))
    assert load_statusbar_layout().top == ("model", "context")
    reset_under = run(registry.dispatch_async(context, "/statusbar reset under"))
    assert load_statusbar_layout().under_prompt == ()
    reset_all = run(registry.dispatch_async(context, "/statusbar reset"))

    assert show.ok is True
    assert "Default segments: activity, notice, context_percent" in (
        sink.messages[0].content
    )
    assert (
        "Extra segments (pinned layouts only): turn_time, cost, context_window, "
        "context_bar, brand"
    ) in sink.messages[0].content
    assert all(result.ok for result in (set_under, set_top, reset_under, reset_all))
    assert load_statusbar_layout().is_default
    assert [action["type"] for action in actions] == ["statusbar_updated"] * 4
    assert all(
        isinstance(action["layout"], StatusBarLayout) for action in actions
    )


def test_statusbar_command_rejects_invalid_input(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv(THEME_CONFIG_ENV, str(tmp_path / "cli.json"))
    registry = CommandRegistry(include_builtins=False)
    statusbar_commands.register(registry)

    bad_bar = run(
        registry.dispatch_async(CommandContext(), "/statusbar set sideways model")
    )
    bad_ref = run(
        registry.dispatch_async(CommandContext(), "/statusbar set top no-such-segment")
    )
    missing_refs = run(
        registry.dispatch_async(CommandContext(), "/statusbar set top")
    )

    assert bad_bar.status == "error"
    assert "Unknown bar" in bad_bar.messages[0].content
    assert bad_ref.status == "error"
    assert "Unknown segment" in bad_ref.messages[0].content
    assert missing_refs.status == "error"


# ---------------------------------------------------------------------------
# ScriptSegmentRunner
# ---------------------------------------------------------------------------


def _snapshot() -> dict[str, Any]:
    return {"model": {"display_name": "claude-test"}}


@pytest.mark.asyncio
async def test_refresh_pipes_snapshot_and_caches_first_line() -> None:
    runner = ScriptSegmentRunner(snapshot_provider=_snapshot)
    command = (
        'python3 -c "import sys,json; d=json.load(sys.stdin); '
        "print('model=' + d['model']['display_name']); print('junk')\""
    )

    changed = await runner._refresh_command(command)

    assert changed is True
    assert runner.lookup(command) == "model=claude-test"
    # Same output again: cached value unchanged.
    assert await runner._refresh_command(command) is False


@pytest.mark.asyncio
async def test_failing_and_empty_scripts_render_nothing() -> None:
    runner = ScriptSegmentRunner(snapshot_provider=_snapshot)

    assert await runner._refresh_command("exit 3") is False
    assert runner.lookup("exit 3") is None
    assert await runner._refresh_command("true") is False  # no output
    assert runner.lookup("true") is None


@pytest.mark.asyncio
async def test_oversized_output_is_bounded_not_buffered() -> None:
    """The runner must never buffer a chatty script's whole stdout: it reads
    to the first newline, EOF, or the 16KB bound, and the shown segment is
    capped at 200 chars."""
    runner = ScriptSegmentRunner(snapshot_provider=_snapshot)

    changed = await runner._refresh_command("python3 -c \"print('x' * 30000)\"")

    assert changed is True
    cached = runner.lookup("python3 -c \"print('x' * 30000)\"")
    assert cached == "x" * 200


@pytest.mark.asyncio
async def test_timed_out_script_is_killed_and_raises() -> None:
    runner = ScriptSegmentRunner(
        snapshot_provider=_snapshot,
        timeout_seconds=0.2,
    )
    with pytest.raises(asyncio.TimeoutError):
        await runner._refresh_command("sleep 30")
    assert runner.lookup("sleep 30") is None


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe batch-file launch")
async def test_windows_multiline_script_runs_every_line(tmp_path, monkeypatch) -> None:
    import tempfile

    from nymeria.windows_shell import BATCH_PREFIX

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    runner = ScriptSegmentRunner(snapshot_provider=_snapshot)
    # The first line prints nothing, so a /c run that stopped there would
    # show no segment at all.
    command = "set SEGMENT=from-line-two\necho %SEGMENT%"

    assert await runner._refresh_command(command) is True
    assert runner.lookup(command) == "from-line-two"
    assert not list(tmp_path.glob(f"{BATCH_PREFIX}*"))


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe batch-file launch")
async def test_windows_quoted_line_break_script_shows_nothing() -> None:
    runner = ScriptSegmentRunner(snapshot_provider=_snapshot)
    command = 'python -c "import sys\nprint(1)"'

    assert await runner._refresh_command(command) is False
    assert runner.lookup(command) is None


@pytest.mark.asyncio
async def test_watcher_lifecycle_and_on_update() -> None:
    updated = asyncio.Event()
    runner = ScriptSegmentRunner(
        snapshot_provider=_snapshot,
        on_update=updated.set,
        interval_seconds=30.0,
    )
    runner.set_commands(("printf 'live'",))
    assert runner._task is not None

    await asyncio.wait_for(updated.wait(), timeout=5.0)
    assert runner.lookup("printf 'live'") == "live"

    runner.set_commands(())
    assert runner.lookup("printf 'live'") is None  # cache pruned
    await runner.stop_async()


# ---------------------------------------------------------------------------
# Rich REPL runtime wiring (under-prompt bar + apply)
# ---------------------------------------------------------------------------


def _make_runtime(tmp_path: Path, monkeypatch) -> _RichReplRuntime:
    monkeypatch.setenv(THEME_CONFIG_ENV, str(tmp_path / "cli.json"))
    capabilities = FakeTerminalCapabilities(width=100)
    cli_app = CLIApp(None, thread_id="thread-1")
    renderer = RichReplRenderer(capabilities=capabilities, width=100)
    return _RichReplRuntime(
        app=cli_app,
        renderer=renderer,
        capabilities=capabilities,
    )


def test_runtime_under_bar_hidden_by_default(tmp_path: Path, monkeypatch) -> None:
    runtime = _make_runtime(tmp_path, monkeypatch)
    assert runtime.statusbar_layout.is_default
    assert runtime.under_status_visible() is False
    assert runtime.under_status_height() == 0
    assert runtime.status_bar_renderer.layout is None


def test_runtime_applies_layout_and_footer_grows(
    tmp_path: Path,
    monkeypatch,
) -> None:
    runtime = _make_runtime(tmp_path, monkeypatch)
    base_height = runtime.footer_height()

    runtime.apply_statusbar_layout(
        StatusBarLayout(top=("model", "context"), under_prompt=("text:under-bar",))
    )

    assert runtime.under_status_visible() is True
    assert runtime.under_status_height() == 1
    assert runtime.footer_height() == base_height + 1
    assert runtime.status_bar_renderer.layout == ("model", "context")
    assert runtime.under_status_bar_renderer.layout == ("text:under-bar",)
    fragments_text = "".join(text for _style, text in runtime.under_status_fragments())
    assert "under-bar" in fragments_text

    runtime.apply_statusbar_layout(StatusBarLayout())
    assert runtime.footer_height() == base_height
    assert runtime.under_status_visible() is False


def test_runtime_startup_load_applies_persisted_layout(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "cli.json"
    config_path.write_text(
        json.dumps({"status_bar": {"under_prompt": ["text:persisted"]}}),
        encoding="utf-8",
    )
    runtime = _make_runtime(tmp_path, monkeypatch)

    assert runtime.under_status_visible() is True
    assert runtime.under_status_bar_renderer.layout == ("text:persisted",)
    # No script refs: the runner is never created.
    assert runtime._script_runner is None


@pytest.mark.parametrize(
    ("status", "latency_ms", "expected_start"),
    [
        ("error", None, "Ready | api error | thread-1 | "),
        ("disconnected", None, "Ready | disconnected | thread-1 | "),
        # The bar drops "ok"; the header's Backend row keeps it.
        ("ok", 249, "Ready | thread-1 | api 249ms | "),
    ],
)
def test_runtime_bar_ranks_a_broken_connection_right_after_activity(
    tmp_path: Path,
    monkeypatch,
    status: HeaderHealthStatus,
    latency_ms: int | None,
    expected_start: str,
) -> None:
    """The live bar judges health from the same header snapshot as the
    label: a broken connection moves up, a healthy one stays after the
    thread name."""

    runtime = _make_runtime(tmp_path, monkeypatch)
    runtime.app._header_snapshot = CLIHeaderSnapshot(
        thread_id="thread-1",
        user_id="u",
        health=HeaderHealthSnapshot(status=status, latency_ms=latency_ms),
    )

    assert runtime.status_text().startswith(expected_start)


@pytest.mark.parametrize(("effort", "label"), [("high", "think high"), ("", "think on")])
def test_runtime_bar_shows_the_reasoning_effort_compactly(
    tmp_path: Path, monkeypatch, effort: str, label: str
) -> None:
    runtime = _make_runtime(tmp_path, monkeypatch)

    run(
        runtime.app._dispatch_repl_action(
            {"type": "set_reasoning", "enabled": True, "effort": effort}
        )
    )

    shown = runtime.status_text().split(" | ")
    assert label in shown
    assert not any(segment.startswith("thinking") for segment in shown)


def test_a_saved_layout_naming_the_retired_fast_segment_still_loads(tmp_path: Path) -> None:
    """B20: the FAST segment went with the fast tier. A layout saved before
    that keeps loading: the stale ref is dropped, the rest survives."""
    config_path = tmp_path / "cli.json"
    config_path.write_text(
        json.dumps({"status_bar": {"top": ["brand", "model", "fast", "thread"]}}),
        encoding="utf-8",
    )
    layout = load_statusbar_layout(config_path)
    assert layout.top == ("brand", "model", "thread")


def test_runtime_script_layout_creates_and_stops_runner(
    tmp_path: Path,
    monkeypatch,
) -> None:
    runtime = _make_runtime(tmp_path, monkeypatch)

    runtime.apply_statusbar_layout(
        StatusBarLayout(top=("brand", "script:echo hi"))
    )
    runner = runtime._script_runner
    assert runner is not None
    assert runner.commands == ("echo hi",)

    runtime.apply_statusbar_layout(StatusBarLayout())
    assert runner.commands == ()
    runtime.stop_script_segments()


def test_default_segment_keys_are_the_documented_builtins() -> None:
    # /statusbar's validation and help text both key off this tuple, and its
    # order is the default bar's priority order (the cli-customization kit
    # and the cli_statusbar_set description list it).
    assert DEFAULT_SEGMENT_KEYS == (
        "activity",
        "notice",
        "context_percent",
        "queued",
        "thread",
        "model",
        "reasoning",
        "context_tokens",
        "tps",
        "connection",
        "cwd",
    )


def test_statusbar_show_lists_the_groups_and_the_priority_rule() -> None:
    from nymeria.triggers.cli.statusbar_config import format_statusbar_show

    shown = format_statusbar_show(StatusBarLayout())

    assert (
        "Groups (expand in place): context = context_percent context_window "
        "context_tokens context_bar"
    ) in shown
    assert "drops whole segments from the right first" in shown


def test_a_layout_saved_with_the_old_context_key_shows_every_context_figure(
    tmp_path: Path,
) -> None:
    """``context`` was one segment before the split. A layout saved with it
    keeps loading, and the key now expands in place to the four context
    segments, in its own position in the user's order."""
    from dataclasses import replace

    config_path = tmp_path / "cli.json"
    config_path.write_text(
        json.dumps({"status_bar": {"top": ["model", "context", "thread"]}}),
        encoding="utf-8",
    )
    layout = load_statusbar_layout(config_path)
    assert layout.top == ("model", "context", "thread")

    renderer = StatusBarRenderer()
    renderer.set_layout(layout.top)
    state = replace(
        create_initial_state(thread_id="thread-1", now=0.0),
        context_stats={
            "total_tokens": 181_234,
            "context_limit": 1_000_000,
            "compact_trigger_tokens": 400_000,
        },
    )
    text = renderer.render_text(
        state,
        capabilities=FakeTerminalCapabilities(width=160),
        context=StatusBarContext(model="claude-test", thread_label="Main"),
        now=0.0,
    )
    assert text == (
        "claude-test | ctx 45% | 18% of 1M | 181k/400k | [█████░░░░░] | Main"
    )


# ---------------------------------------------------------------------------
# Turn-summary line bar (the third segment surface)
# ---------------------------------------------------------------------------


def test_turn_bar_roundtrip_pinned_hidden_and_default(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "cli.json"
    monkeypatch.setenv(THEME_CONFIG_ENV, str(config_path))

    # Pinned refs persist.
    save_statusbar_layout(StatusBarLayout(turn=("turn_time", "cost")))
    data = json.loads(config_path.read_text(encoding="utf-8"))
    assert data["status_bar"] == {"turn": ["turn_time", "cost"]}
    assert load_statusbar_layout().turn == ("turn_time", "cost")

    # Explicit empty persists as the hidden pin.
    save_statusbar_layout(StatusBarLayout(turn=()))
    data = json.loads(config_path.read_text(encoding="utf-8"))
    assert data["status_bar"] == {"turn": []}
    loaded = load_statusbar_layout()
    assert loaded.turn == ()
    assert loaded.turn_refs() == ()

    # Default (None) removes the section entirely.
    save_statusbar_layout(StatusBarLayout())
    assert json.loads(config_path.read_text(encoding="utf-8")) == {}
    loaded = load_statusbar_layout()
    assert loaded.turn is None
    assert loaded.turn_refs() == ("turn_time", "tps")


def test_turn_bar_all_invalid_refs_fall_back_to_default(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "cli.json"
    monkeypatch.setenv(THEME_CONFIG_ENV, str(config_path))
    config_path.write_text(
        json.dumps({"status_bar": {"turn": ["bogus", 7]}}),
        encoding="utf-8",
    )
    layout = load_statusbar_layout()
    assert layout.turn is None
    assert layout.turn_refs() == ("turn_time", "tps")


def test_turn_bar_name_aliases_and_off_sentinel() -> None:
    from nymeria.triggers.cli.statusbar_config import is_off_ref_list

    assert normalize_bar_name("turn") == "turn"
    assert normalize_bar_name("SUMMARY") == "turn"
    assert normalize_segment_ref("turn_time") == "turn_time"
    assert normalize_segment_ref("Cost") == "cost"

    assert is_off_ref_list(["off"])
    assert is_off_ref_list([" None "])
    assert is_off_ref_list(["hidden"])
    assert not is_off_ref_list([])
    assert not is_off_ref_list(["off", "tps"])
    assert not is_off_ref_list(["tps"])


def test_statusbar_command_set_turn_off_and_reset(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "cli.json"
    monkeypatch.setenv(THEME_CONFIG_ENV, str(config_path))
    dispatched: list[Any] = []

    async def dispatch(action: Any) -> None:
        dispatched.append(action)

    context = CommandContext(
        client=None,
        output=ListCommandOutputSink(),
        dispatch_state=dispatch,
        registry=CommandRegistry(),
    )

    result = run(
        statusbar_commands._handle_statusbar_set(
            context, ["turn", "turn_time", "cost"]
        )
    )
    assert result.ok
    assert load_statusbar_layout().turn == ("turn_time", "cost")

    result = run(statusbar_commands._handle_statusbar_set(context, ["turn", "off"]))
    assert result.ok
    assert "Hid the turn summary line" in result.messages[0].content
    assert load_statusbar_layout().turn == ()

    result = run(statusbar_commands._handle_statusbar_reset(context, ["turn"]))
    assert result.ok
    assert load_statusbar_layout().turn is None
    assert len(dispatched) == 3
    assert all(a["type"] == "statusbar_updated" for a in dispatched)


def test_runtime_wires_turn_summary_into_renderer(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from dataclasses import replace as dc_replace

    runtime = _make_runtime(tmp_path, monkeypatch)
    renderer = runtime.renderer
    assert renderer.turn_summary_source is not None

    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = dc_replace(
        state,
        last_turn_duration_seconds=12.0,
        context_stats={"tokens_per_second": 31.0},
    )

    # Default layout: glyph + turn_time + tps.
    line = renderer.turn_summary_source(state)
    assert line == "❋ 12s · 31 t/s"

    # Hidden turn bar: no line.
    runtime.apply_statusbar_layout(StatusBarLayout(turn=()))
    assert renderer.turn_summary_source(state) == ""

    # Pinned custom refs apply live.
    runtime.apply_statusbar_layout(StatusBarLayout(turn=("tps",)))
    assert renderer.turn_summary_source(state) == "❋ 31 t/s"


def test_statusbar_command_rejects_off_for_top_bar(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv(THEME_CONFIG_ENV, str(tmp_path / "cli.json"))
    context = CommandContext(
        client=None,
        output=ListCommandOutputSink(),
        registry=CommandRegistry(),
    )
    result = run(statusbar_commands._handle_statusbar_set(context, ["top", "off"]))
    assert not result.ok
    assert "cannot be hidden" in result.messages[0].content
    assert load_statusbar_layout().is_default
