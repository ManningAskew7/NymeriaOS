"""Scroll-region streaming must render exactly what a replay from history does.

Regression for dogfood reports (2026-12-01): live replies showed mixed
indentation inside one paragraph, paragraphs hard-broken at sentence ends or
72 columns, and a missing (or doubled) blank line around lists, all of which
vanished when the thread was re-opened and re-rendered from history. The
scroll-region path used to stream partial lines through a separate plain
wrapper; it now emits the same stable Markdown blocks a replay does, plus
early rows of the in-progress paragraph.
"""

from __future__ import annotations

import random
import re

import pytest
from cli_fixtures import CapturedRenderOutput, FakeTerminalCapabilities

from nymeria.triggers.cli.rendering.rich_repl import RichReplRenderer

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

REPLY = """It appears because the file picker glances at D: and finds no filesystem on the stick. Rufus formats the stick itself when it writes the image.

1. Click **Cancel** on the prompt. If it reappears, cancel it again.
2. Pick `ubuntu.iso` (top of the list in your screenshot) and click Open.
The Windows format failing instantly is a mild warning sign: it may just be Rufus holding the drive open; see [the FAQ](https://example.com/faq) and **send me the error** if that happens.

From then on:
- the timers stopped ticking, so they froze at the last tick (6.0s);
- the old running row stayed on screen.

Anything else that changes the footer height does the same thing: opening the `/` list, or typing a long line. A *dangling* asterisk * and some_snake_case and a [bracket] stay safe.

## Summary

| Step | Result |
|---|---|
| Cancel | ok |

```powershell
Get-Disk | Where-Object BusType -eq USB
```
Closing paragraph right after the fence.
"""


def _render(chunks: list[str], *, width: int, stream_lines: bool) -> str:
    output = CapturedRenderOutput()
    renderer = RichReplRenderer(
        capabilities=FakeTerminalCapabilities(width=width, height=40, renderer="rich"),
        stdout=output.stdout,
        stderr=output.stderr,
        width=width,
        stream_rich_response_lines=stream_lines,
    )
    renderer.start_turn("q", thread_id="thread-1", now=0.0)
    for chunk in chunks:
        renderer.render_event({"type": "response", "content": chunk}, now=1.0)
    renderer.render_event({"type": "done", "content": "".join(chunks)}, now=2.0)
    return ANSI_RE.sub("", output.stdout_text)


def _chunks(seed: int) -> list[str]:
    rng = random.Random(seed)
    chunks: list[str] = []
    index = 0
    while index < len(REPLY):
        size = rng.randint(1, 16)
        chunks.append(REPLY[index : index + size])
        index += size
    return chunks


@pytest.mark.parametrize("width", [60, 100, 150])
def test_streamed_reply_matches_replay_render(width: int) -> None:
    replay = _render([REPLY], width=width, stream_lines=False)
    assert _render([REPLY], width=width, stream_lines=True) == replay
    for seed in range(12):
        assert _render(_chunks(seed), width=width, stream_lines=True) == replay, seed


def test_list_gets_exactly_one_blank_line_on_each_side() -> None:
    text = "Intro paragraph here.\n\n1. one\n2. two\n\nAfter the list.\n"
    chunks = [text[i : i + 3] for i in range(0, len(text), 3)]
    rendered = _render(chunks, width=80, stream_lines=True)
    lines = [line.rstrip() for line in rendered.splitlines()]
    intro = next(i for i, line in enumerate(lines) if "Intro paragraph" in line)
    first = next(i for i, line in enumerate(lines) if "one" in line)
    last = next(i for i, line in enumerate(lines) if "two" in line)
    after = next(i for i, line in enumerate(lines) if "After the list" in line)
    assert first - intro == 2 and lines[intro + 1] == ""
    assert after - last == 2 and lines[last + 1] == ""


def test_provisional_row_streams_words_and_rewrites_in_place() -> None:
    # With a live-row context the growing last row is printed immediately
    # and rewritten in place (one row up, clear, reprint, back down) as text
    # arrives, instead of waiting for the row to fill.
    output = CapturedRenderOutput()
    renderer = RichReplRenderer(
        capabilities=FakeTerminalCapabilities(no_color=True),
        stdout=output.stdout,
        stderr=output.stderr,
        width=80,
        stream_rich_response_lines=True,
    )
    renderer.live_row_context = lambda: (20, 1)
    renderer.start_turn("q", thread_id="thread-1", now=0.0)

    renderer.render_event({"type": "response", "content": "Streaming words "}, now=1.0)
    assert "Streaming words" in output.stdout_text
    before = output.stdout_text

    renderer.render_event({"type": "response", "content": "appear live"}, now=1.1)
    tail = output.stdout_text[len(before) :]
    assert tail.startswith("\x1b[1A\r\x1b[2K")
    assert "Streaming words appear live" in tail
    assert "\n" not in tail  # rewritten in place, nothing appended

    before = output.stdout_text
    renderer.render_event({"type": "done", "tool_call_count": 0}, now=2.0)
    tail = output.stdout_text[len(before) :]
    # The final row is committed IN PLACE over the provisional row, never
    # appended as a second copy.
    assert tail.startswith("\x1b[1A\r\x1b[2K")
    assert "Streaming words appear live\n" not in ANSI_RE.sub("", tail)


def test_ambiguous_block_start_waits_before_live_rows() -> None:
    # "| St" could still become a table and "1" a numbered list: no
    # provisional row (and no paragraph separator) until the start settles.
    output = CapturedRenderOutput()
    renderer = RichReplRenderer(
        capabilities=FakeTerminalCapabilities(no_color=True),
        stdout=output.stdout,
        stderr=output.stderr,
        width=80,
        stream_rich_response_lines=True,
    )
    renderer.live_row_context = lambda: (20, 1)
    renderer.start_turn("q", thread_id="thread-1", now=0.0)
    before = output.stdout_text
    renderer.render_event({"type": "response", "content": "| St"}, now=1.0)
    assert output.stdout_text == before
    renderer.render_event({"type": "response", "content": "\n\n- a\n1"}, now=1.1)
    before = output.stdout_text  # "| St" was a complete paragraph; fine
    renderer.render_event({"type": "response", "content": "0"}, now=1.2)
    assert output.stdout_text == before
