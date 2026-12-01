"""Live tool rows must survive a pinned-footer resize.

Regression for a dogfood report (2026-12-01): submitting a prompt while
tools ran opened the queued-prompt panel, the footer grew, and the resize
bumped the transcript generation. Every live row died at once: its elapsed
timer froze ("running 6.0s") and its completion was appended as a second
row below, leaving the stale running row in the transcript forever.

A footer resize moves content and write cursor in lockstep (grow scrolls the
region up by the delta, shrink scrolls it down), so the relative geometry the
rows rely on is preserved; only rows the resize pushes off screen (grow) or
rows that were already off screen (shrink exposes blank rows at the top) must
not be flipped.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

from cli_fixtures import CapturedRenderOutput, FakeTerminalCapabilities

from nymeria.triggers.cli.app import CLIApp, CLIRuntimeConfig, _RichReplRuntime
from nymeria.triggers.cli.rendering.rich_repl import RichReplRenderer
from test_cli_rich_renderer import FakePromptOutput, FakePromptRenderer

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
WIDTH = 20
HEIGHT = 24


def _pinned_runtime() -> tuple[_RichReplRuntime, CapturedRenderOutput, SimpleNamespace]:
    app = CLIApp(
        agent=None,
        thread_id="thread-1",
        runtime_config=CLIRuntimeConfig(renderer="rich", rich_scroll_region=True),
    )
    prompt_output = FakePromptOutput(columns=WIDTH, rows=HEIGHT, rows_below_cursor=99)
    captured = CapturedRenderOutput()
    caps = FakeTerminalCapabilities(width=WIDTH, height=HEIGHT, renderer="rich")
    runtime = _RichReplRuntime(
        app=app,
        renderer=RichReplRenderer(
            capabilities=caps,
            stdout=captured.stdout,
            stderr=captured.stderr,
            width=WIDTH,
        ),
        capabilities=caps,
    )
    controller = SimpleNamespace(
        text_area=SimpleNamespace(buffer=SimpleNamespace(text="")),
        prompt_fragments=lambda: [("class:composer", "> ")],
    )
    runtime.bind_application(
        SimpleNamespace(
            output=prompt_output,
            renderer=FakePromptRenderer(prompt_output),
            layout=SimpleNamespace(),
            is_running=True,
            _on_resize=lambda: None,
        ),
        controller,
    )
    footer = runtime.footer
    footer._follow_footer_transcript_cursor_saved = True
    footer._pinned_footer_active = True
    footer._pinned_footer_height = 5
    footer._pinned_scroll_bottom = HEIGHT - 5
    footer._pinned_terminal_size = (WIDTH, HEIGHT)
    return runtime, captured, controller


def _call(runtime: _RichReplRuntime, tool_id: str, now: float) -> None:
    runtime.renderer.render_event(
        {"type": "tool_call", "id": tool_id, "name": "rag", "args": {}},
        now=now,
    )


def _result(runtime: _RichReplRuntime, tool_id: str, now: float) -> None:
    runtime.renderer.render_event(
        {"type": "tool_result", "id": tool_id, "name": "rag", "result": "ok"},
        now=now,
    )


def test_live_row_survives_footer_grow_and_flips_in_place() -> None:
    runtime, captured, controller = _pinned_runtime()
    runtime.renderer.start_turn("t", thread_id="thread-1", now=0.0)
    _call(runtime, "call-1", 1.0)
    assert runtime.renderer.has_live_tool_rows()

    # The user types a long line mid-turn: the composer wraps, footer grows.
    controller.text_area.buffer.text = "abcdefghij " * 4
    runtime.footer._prepare_pinned_footer_render()
    assert runtime.footer._pinned_footer_height == 7

    runtime.renderer.render_running_tick(now=7.0)
    assert runtime.renderer.has_live_tool_rows(), "resize killed the live row"

    before = captured.stdout_text
    _result(runtime, "call-1", 12.0)
    tail = captured.stdout_text[len(before):]
    assert "\x1b[1A\r\x1b[2K" in tail  # flipped in place
    assert "\n" not in tail  # nothing appended


def test_live_row_survives_footer_shrink_and_flips_in_place() -> None:
    runtime, captured, controller = _pinned_runtime()
    controller.text_area.buffer.text = "abcdefghij " * 4
    runtime.footer._prepare_pinned_footer_render()
    assert runtime.footer._pinned_footer_height == 7
    runtime.renderer.start_turn("t", thread_id="thread-1", now=0.0)
    _call(runtime, "call-1", 1.0)

    # Prompt submitted: composer clears, footer shrinks back.
    controller.text_area.buffer.text = ""
    runtime.footer._prepare_pinned_footer_render()
    assert runtime.footer._pinned_footer_height == 5
    assert runtime.renderer.has_live_tool_rows()

    before = captured.stdout_text
    _result(runtime, "call-1", 3.0)
    tail = captured.stdout_text[len(before):]
    assert "\x1b[1A\r\x1b[2K" in tail
    assert "\n" not in tail


def test_footer_shrink_drops_rows_already_off_screen() -> None:
    # A row that left the screen before the shrink must not be "flipped"
    # onto the blank rows the shrink slides in at the top of the region.
    runtime, captured, controller = _pinned_runtime()
    controller.text_area.buffer.text = "abcdefghij " * 4
    runtime.footer._prepare_pinned_footer_render()
    scroll_bottom_before = runtime.footer._pinned_scroll_bottom  # 17
    runtime.renderer.start_turn("t", thread_id="thread-1", now=0.0)
    _call(runtime, "call-1", 1.0)
    # Exactly off the old screen, but inside the larger post-shrink region.
    runtime.renderer._line_counter.count += scroll_bottom_before - 1

    controller.text_area.buffer.text = ""
    runtime.footer._prepare_pinned_footer_render()
    assert runtime.footer._pinned_scroll_bottom > scroll_bottom_before

    before = captured.stdout_text
    _result(runtime, "call-1", 3.0)
    tail = captured.stdout_text[len(before):]
    assert "\x1b[2K" not in tail  # no in-place write
    assert "rag" in ANSI_RE.sub("", tail)  # appended instead
