from __future__ import annotations

from dataclasses import replace

import pytest
from cli_fixtures import FakeTerminalCapabilities
from rich.cells import cell_len

from nymeria.triggers.cli.rendering.status_bar import (
    StatusBarContext,
    StatusBarRenderer,
    StatusNotice,
    context_usage_label,
    format_duration,
)
from nymeria.triggers.cli.state import (
    create_initial_state,
    reduce_stream_event,
    start_turn,
)


def test_ready_status_bar_includes_operational_context() -> None:
    renderer = StatusBarRenderer()
    caps = FakeTerminalCapabilities(width=160)
    state = create_initial_state(thread_id="thread-1", user_id="alice", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(
        state,
        {"type": "response", "content": "Hello"},
        now=1.1,
    )
    state = reduce_stream_event(
        state,
        {
            "type": "done",
            "model": "claude-test-model",
            "context_stats": {"used_tokens": 410, "max_tokens": 1000},
        },
        now=1.2,
    )

    text = renderer.render_text(
        state,
        capabilities=caps,
        context=StatusBarContext(
            connection_label="local agent",
            thread_label="Fixture thread",
            cwd="/opt/NymeriaOS",
        ),
        now=2.0,
    )

    assert text.startswith(
        "Nymeria | Ready | local agent | claude-test-model | "
        "thread Fixture thread | ctx 410/1.0k ["
    )
    assert text.endswith("] 41% | cwd /opt/NymeriaOS")


def test_activity_status_uses_desktop_label_duration_and_safe_detail() -> None:
    renderer = StatusBarRenderer()
    caps = FakeTerminalCapabilities(supports_unicode=False, width=120)
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "think", now=1.0)
    state = reduce_stream_event(
        state,
        {"type": "thinking", "content": "do not show raw thinking"},
        now=1.2,
    )

    text = renderer.render_text(
        state,
        capabilities=caps,
        context=StatusBarContext(connection_label="api ok 24ms"),
        now=1.6,
    )

    assert "Thinking..." in text
    assert "0.6s" in text
    assert "api ok 24ms" in text
    assert "do not show raw thinking" not in text


def test_status_bar_omits_model_when_disconnected() -> None:
    # dev-todo #37: a CLI started before the backend must not present its local
    # Settings default as the active model. The disconnected label carries the
    # state; no model segment is shown.
    renderer = StatusBarRenderer()
    caps = FakeTerminalCapabilities(width=120)
    state = create_initial_state(thread_id="thread-1", now=0.0)

    text = renderer.render_text(
        state,
        capabilities=caps,
        context=StatusBarContext(
            connection_label="disconnected",
            model="claude-sonnet-4-6",
            disconnected=True,
        ),
        now=0.0,
    )

    assert "disconnected" in text
    assert "claude-sonnet-4-6" not in text


def test_status_bar_shows_connected_backend_model() -> None:
    # When connected, the fetched backend model renders even before the first
    # turn streams an active_model.
    renderer = StatusBarRenderer()
    caps = FakeTerminalCapabilities(width=120)
    state = create_initial_state(thread_id="thread-1", now=0.0)

    text = renderer.render_text(
        state,
        capabilities=caps,
        context=StatusBarContext(
            connection_label="api ok 24ms",
            model="gpt-5.5",
            disconnected=False,
        ),
        now=0.0,
    )

    assert "gpt-5.5" in text


def test_quiet_activity_status_formulating_and_thinking_sticky() -> None:
    renderer = StatusBarRenderer()
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "think", now=1.0)

    # Quiet processing (nothing streamed yet) demotes to the warm-up label.
    text = renderer.render_text(
        state,
        capabilities=FakeTerminalCapabilities(supports_unicode=False, width=100),
        now=2.3,
    )
    assert "Formulating..." in text

    # Once thinking tokens have streamed, the label sticks through the
    # sparse delta gaps instead of flapping back to Formulating.
    state = reduce_stream_event(
        state,
        {"type": "thinking", "content": "private"},
        now=2.5,
    )
    text = renderer.render_text(
        state,
        capabilities=FakeTerminalCapabilities(supports_unicode=False, width=100),
        now=6.0,
    )
    assert "Thinking..." in text
    assert "private" not in text


def test_waiting_and_processing_results_labels_match_activity_indicator() -> None:
    renderer = StatusBarRenderer()
    caps = FakeTerminalCapabilities(supports_unicode=False, width=120)
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "tool", now=1.0)
    state = reduce_stream_event(
        state,
        {
            "type": "tool_call",
            "id": "call-1",
            "name": "search_memory",
            "args": {"query": "private"},
        },
        now=1.1,
    )

    waiting = renderer.render_text(state, capabilities=caps, now=1.2)
    assert "Waiting..." in waiting
    # The transcript already shows the call as a tool row, so the status bar
    # does not repeat its name or args beside the spinner.
    assert "search_memory" not in waiting
    assert "private" not in waiting

    state = reduce_stream_event(
        state,
        {
            "type": "tool_result",
            "id": "call-1",
            "name": "search_memory",
            "result": "done",
        },
        now=1.3,
    )

    results = renderer.render_text(state, capabilities=caps, now=1.4)
    assert "Processing results..." in results


@pytest.mark.parametrize(
    ("message", "shown"),
    [
        ("Compacting thread context...", False),
        ("", False),
        ("Summarising 40 messages", True),
    ],
)
def test_compacting_status_does_not_restate_its_label(message, shown) -> None:
    renderer = StatusBarRenderer()
    caps = FakeTerminalCapabilities(supports_unicode=False, width=120)
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(state, {"type": "compacting", "message": message}, now=1.1)

    text = renderer.render_text(state, capabilities=caps, now=8.3)

    assert text.count("Compacting") == 1
    assert ("Summarising 40 messages" in text) is shown


def test_queued_status_keeps_the_thread_lock_holder() -> None:
    # Only the running-tool copy left the status bar; a queued turn still says
    # who holds the thread, which nothing else on screen shows.
    renderer = StatusBarRenderer()
    caps = FakeTerminalCapabilities(supports_unicode=False, width=120)
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(state, {"type": "queued", "holder": "worker-1"}, now=1.1)

    text = renderer.render_text(state, capabilities=caps, now=1.2)

    assert "Waiting..." in text
    assert "thread lock: worker-1" in text


def test_status_notice_uses_ttl_and_prefixes_warning_or_error() -> None:
    renderer = StatusBarRenderer()
    caps = FakeTerminalCapabilities(width=120)
    state = create_initial_state(thread_id="thread-1", now=0.0)
    notice = StatusNotice(
        message="Backend unavailable",
        level="warning",
        created_at=10.0,
        ttl_seconds=5.0,
    )

    visible = renderer.render_text(
        state,
        capabilities=caps,
        context=StatusBarContext(notice=notice),
        now=14.0,
    )
    expired = renderer.render_text(
        state,
        capabilities=caps,
        context=StatusBarContext(notice=notice),
        now=16.0,
    )

    assert "Warning: Backend unavailable" in visible
    assert "Backend unavailable" not in expired

    state = reduce_stream_event(
        state,
        {
            "type": "error",
            "content": "Stream disconnected",
            "code": "connection_failed",
        },
        now=20.0,
    )

    error_visible = renderer.render_text(state, capabilities=caps, now=23.0)
    error_expired = renderer.render_text(state, capabilities=caps, now=27.0)

    assert "Error: Stream disconnected" in error_visible
    assert "Stream disconnected" not in error_expired


def test_long_thread_titles_truncate_instead_of_overflowing_width() -> None:
    renderer = StatusBarRenderer()
    caps = FakeTerminalCapabilities(width=70)
    state = create_initial_state(thread_id="thread-1", now=0.0)
    long_thread = "A very long thread title " + ("x" * 100)
    long_model = "provider/" + ("model-" * 20)

    text = renderer.render_text(
        state,
        capabilities=caps,
        context=StatusBarContext(
            connection_label="local agent",
            thread_label=long_thread,
            model=long_model,
            cwd="/opt/NymeriaOS/some/deep/path",
        ),
        width=70,
        now=0.0,
    )

    assert len(text) <= 70
    assert "thread" in text
    assert text.endswith("...")


def test_status_bar_fitting_uses_terminal_cell_width_for_unicode() -> None:
    renderer = StatusBarRenderer()
    caps = FakeTerminalCapabilities(width=42)
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "think", now=1.0)
    state = reduce_stream_event(
        state,
        {"type": "thinking", "content": "private"},
        now=1.1,
    )

    text = renderer.render_text(
        state,
        capabilities=caps,
        context=StatusBarContext(
            connection_label="api ok 24ms",
            thread_label="測試" * 20,
            model="provider/model-with-a-long-name",
            notice=StatusNotice(
                message="Queued follow-up ⠋",
                created_at=1.0,
                ttl_seconds=10.0,
            ),
            cwd="/opt/NymeriaOS",
        ),
        width=42,
        now=1.2,
    )

    assert "\n" not in text
    assert cell_len(text) <= 42


def test_status_bar_fragments_keep_text_fitted_and_semantic_styles() -> None:
    renderer = StatusBarRenderer()
    caps = FakeTerminalCapabilities(width=60)
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "think", now=1.0)
    state = reduce_stream_event(
        state,
        {"type": "thinking", "content": "private"},
        now=1.1,
    )

    rendered = renderer.render(
        state,
        capabilities=caps,
        context=StatusBarContext(
            connection_label="api ok 24ms",
            thread_label="Fixture thread",
            notice=StatusNotice(
                message="Queued follow-up",
                level="warning",
                created_at=1.0,
                ttl_seconds=10.0,
            ),
        ),
        width=60,
        now=1.2,
    )
    fragment_text = "".join(text for _style, text in rendered.fragments)
    fragment_styles = {style for style, _text in rendered.fragments}

    assert fragment_text == rendered.text
    assert cell_len(fragment_text) <= 60
    assert "class:status.spinner" in fragment_styles
    assert "class:status.separator" in fragment_styles
    assert "class:status.notice.warning" in fragment_styles


def test_context_usage_and_duration_format_helpers() -> None:
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(
        state,
        {
            "type": "done",
            "context_stats": {"total_tokens": 25, "context_window": 100},
        },
        now=1.1,
    )

    label = context_usage_label(state)
    assert label.startswith("ctx 25/100 [")
    assert label.endswith("] 25%")
    assert format_duration(4.24) == "4.2s"
    assert format_duration(12.6) == "13s"
    assert format_duration(65.0) == "1m05s"


def test_context_usage_label_caps_bar_at_compact_trigger_by_mode() -> None:
    from types import SimpleNamespace

    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(
        state,
        {
            "type": "done",
            "context_stats": {"total_tokens": 100, "context_window": 1000},
        },
        now=1.1,
    )

    tokens_settings = SimpleNamespace(
        compact_threshold_mode="tokens",
        compact_threshold_tokens=500,
        compact_threshold=0.8,
    )
    tokens_label = context_usage_label(state, compact_settings=tokens_settings)
    assert tokens_label.startswith("ctx 100/500 [")
    assert tokens_label.endswith("] 20% to compact, 10% of 1.0k")

    oversized_settings = SimpleNamespace(
        compact_threshold_mode="tokens",
        compact_threshold_tokens=5_000,
        compact_threshold=0.8,
    )
    # #115: an oversized setting clamps to the usable window (80% without a
    # known output cap), never to the window edge.
    clamped_label = context_usage_label(state, compact_settings=oversized_settings)
    assert clamped_label.startswith("ctx 100/800 [")

    capped_settings = SimpleNamespace(
        compact_threshold_mode="tokens",
        compact_threshold_tokens=5_000,
        compact_threshold=0.8,
        llm_max_tokens=300,
    )
    capped_label = context_usage_label(state, compact_settings=capped_settings)
    assert capped_label.startswith("ctx 100/700 [")

    percent_settings = SimpleNamespace(
        compact_threshold_mode="percentage",
        compact_threshold=0.5,
        compact_threshold_tokens=200_000,
    )
    percent_label = context_usage_label(state, compact_settings=percent_settings)
    assert percent_label.startswith("ctx 100/500 [")

    no_settings_label = context_usage_label(state)
    assert no_settings_label.startswith("ctx 100/1.0k [")


def test_compact_trigger_display_tokens_mirrors_the_backend_clamp() -> None:
    """The bar's local fallback and the backend trigger math must agree, or a
    client without a backend-resolved trigger draws the marker elsewhere."""
    from nymeria.core.agent_compaction import CompactionManager
    from nymeria.triggers.cli.rendering.status_bar import compact_trigger_display_tokens

    cases = [
        (128_000, 500_000, None),
        (64_000, 64_000, None),
        (200_000, 190_000, 32_000),
        (200_000, 500_000, 150_000),
        (200_000, 100_000, 32_000),
        (200_000, 500_000, 0),
    ]
    for limit, tokens, reserve in cases:
        snapshot = {
            "compact_threshold_mode": "tokens",
            "compact_threshold_tokens": tokens,
            "compact_threshold": 0.8,
            "llm_max_tokens": reserve,
        }
        assert compact_trigger_display_tokens(snapshot, limit) == (
            CompactionManager.compact_trigger_tokens(
                limit, mode="tokens", tokens=tokens, output_reserve=reserve
            )
        ), (limit, tokens, reserve)


def test_context_usage_label_prefers_backend_resolved_trigger() -> None:
    from types import SimpleNamespace

    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(
        state,
        {
            "type": "done",
            "context_stats": {
                "total_tokens": 100,
                "context_window": 1000,
                "compact_trigger_tokens": 500,
            },
        },
        now=1.1,
    )

    # Local settings disagree (800); the backend-resolved trigger wins.
    settings = SimpleNamespace(
        compact_threshold_mode="tokens",
        compact_threshold_tokens=800,
        compact_threshold=0.8,
    )
    label = context_usage_label(state, compact_settings=settings)
    assert label.startswith("ctx 100/500 [")


def test_context_usage_label_null_backend_trigger_disables_compact_cap() -> None:
    from types import SimpleNamespace

    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(
        state,
        {
            "type": "done",
            "context_stats": {
                "total_tokens": 100,
                "context_window": 1000,
                "compact_trigger_tokens": None,
            },
        },
        now=1.1,
    )

    # The key is present but null: auto-compact is off for this thread, so
    # the bar caps at the full limit even though local settings have one.
    settings = SimpleNamespace(
        compact_threshold_mode="tokens",
        compact_threshold_tokens=500,
        compact_threshold=0.8,
    )
    label = context_usage_label(state, compact_settings=settings)
    assert label.startswith("ctx 100/1.0k [")


def test_status_segments_come_from_keyed_registry_in_default_order() -> None:
    renderer = StatusBarRenderer()
    # Extras (turn_time, cost) live in a separate tier: resolvable by
    # explicit layout refs, never part of the default registry order.
    assert renderer.segment_keys == (
        "brand",
        "activity",
        "notice",
        "connection",
        "model",
        "reasoning",
        "thread",
        "context",
        "tps",
        "queued",
        "cwd",
    )


def test_extra_segments_render_only_when_a_layout_names_them() -> None:
    from nymeria.triggers.cli.rendering.status_bar import (
        DEFAULT_SEGMENT_KEYS,
        EXTRA_SEGMENT_KEYS,
    )

    assert "turn_time" in EXTRA_SEGMENT_KEYS
    assert "cost" in EXTRA_SEGMENT_KEYS
    assert not set(EXTRA_SEGMENT_KEYS) & set(DEFAULT_SEGMENT_KEYS)

    renderer = StatusBarRenderer()
    caps = FakeTerminalCapabilities(width=200)
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = replace(
        state,
        last_turn_duration_seconds=12.0,
        context_stats={"cost_usd_last": 0.0421},
    )

    # Default order: extras stay out of the bar.
    default_render = renderer.render(state, capabilities=caps, width=200, now=5.0)
    assert "12s" not in default_render.segments
    assert "$0.0421" not in default_render.segments

    # Explicit layout: extras render.
    renderer.set_layout(("turn_time", "cost"))
    pinned = renderer.render(state, capabilities=caps, width=200, now=5.0)
    assert pinned.segments == ("12s", "$0.0421")


def test_register_segment_supports_append_anchor_override_and_remove() -> None:
    from nymeria.triggers.cli.rendering.status_bar import StatusSegment

    renderer = StatusBarRenderer()
    caps = FakeTerminalCapabilities(width=200)
    state = create_initial_state(thread_id="thread-1", now=0.0)

    def latency_provider(r, s, capabilities, context, now):
        return StatusSegment(text="42 ms", priority=1, min_width=5)

    # Append by default.
    renderer.register_segment("latency", latency_provider)
    assert renderer.segment_keys[-1] == "latency"
    render = renderer.render(state, capabilities=caps, width=200, now=5.0)
    assert "42 ms" in render.segments

    # Re-register in place: order is unchanged.
    def latency_provider_v2(r, s, capabilities, context, now):
        return StatusSegment(text="99 ms", priority=1, min_width=5)

    keys_before = renderer.segment_keys
    renderer.register_segment("latency", latency_provider_v2)
    assert renderer.segment_keys == keys_before
    render = renderer.render(state, capabilities=caps, width=200, now=5.0)
    assert "99 ms" in render.segments

    # Anchored insertion.
    def flag_provider(r, s, capabilities, context, now):
        return StatusSegment(text="flag", priority=1, min_width=4)

    renderer.register_segment("flag", flag_provider, before="thread")
    keys = renderer.segment_keys
    assert keys.index("flag") == keys.index("thread") - 1

    # Removal by key.
    assert renderer.remove_segment("latency") is True
    assert renderer.remove_segment("latency") is False
    render = renderer.render(state, capabilities=caps, width=200, now=5.0)
    assert not any("ms" in segment for segment in render.segments)


def test_tokens_per_second_segment_shows_after_recorded_turn() -> None:
    """The built-in tps segment renders the server-computed rate from the
    done event's context_stats and hides when no rate is known (#63)."""
    renderer = StatusBarRenderer()
    caps = FakeTerminalCapabilities(width=200)
    state = create_initial_state(thread_id="thread-1", now=0.0)

    # No rate yet: segment hidden.
    render = renderer.render(state, capabilities=caps, width=200, now=1.0)
    assert not any("tok/s" in segment for segment in render.segments)

    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(
        state,
        {
            "type": "done",
            "model": "claude-test-model",
            "context_stats": {
                "used_tokens": 410,
                "max_tokens": 1000,
                "output_tokens": 300,
                "turn_recorded": True,
                "turn_llm_seconds": 7.1,
                "tokens_per_second": 42.3,
            },
        },
        now=2.0,
    )
    render = renderer.render(state, capabilities=caps, width=200, now=3.0)
    assert "42 tok/s" in render.segments

    # Sub-10 rates keep one decimal.
    state = start_turn(state, "again", now=4.0)
    state = reduce_stream_event(
        state,
        {
            "type": "done",
            "model": "claude-test-model",
            "context_stats": {
                "output_tokens": 30,
                "turn_recorded": True,
                "tokens_per_second": 6.4,
            },
        },
        now=5.0,
    )
    render = renderer.render(state, capabilities=caps, width=200, now=6.0)
    assert "6.4 tok/s" in render.segments


def test_turn_time_segment_formats_duration_and_cancel_variant() -> None:
    renderer = StatusBarRenderer()
    renderer.set_layout(("turn_time",))
    caps = FakeTerminalCapabilities(width=100)
    base = create_initial_state(thread_id="t", now=0.0)

    completed = replace(base, last_turn_duration_seconds=12.4)
    render = renderer.render(completed, capabilities=caps, width=100, now=1.0)
    assert render.segments == ("12s",)

    cancelled = replace(
        base,
        last_turn_duration_seconds=8.0,
        last_turn_outcome="cancelled",
    )
    render = renderer.render(cancelled, capabilities=caps, width=100, now=1.0)
    # Sub-10s durations keep one decimal, matching the activity clock.
    assert render.segments == ("stopped after 8.0s",)

    # Unknown duration renders nothing.
    render = renderer.render(base, capabilities=caps, width=100, now=1.0)
    assert render.segments == ()


def test_render_turn_summary_text_glyph_separator_and_ascii() -> None:
    from nymeria.triggers.cli.rendering.status_bar import render_turn_summary_text

    renderer = StatusBarRenderer()
    renderer.set_layout(("turn_time", "tps"))
    caps = FakeTerminalCapabilities(width=100)
    state = create_initial_state(thread_id="t", now=0.0)
    state = replace(
        state,
        last_turn_duration_seconds=12.0,
        context_stats={"tokens_per_second": 31.0},
    )

    line = render_turn_summary_text(renderer, state, capabilities=caps, width=100)
    assert line == "❋ 12s · 31 tok/s"

    ascii_line = render_turn_summary_text(
        renderer, state, capabilities=caps, width=100, ascii_only=True
    )
    assert ascii_line == "* 12s | 31 tok/s"

    # No producing segments: no line at all.
    empty = render_turn_summary_text(
        renderer,
        create_initial_state(thread_id="t", now=0.0),
        capabilities=caps,
        width=100,
    )
    assert empty == ""


def test_turn_time_segment_error_variant() -> None:
    renderer = StatusBarRenderer()
    renderer.set_layout(("turn_time",))
    caps = FakeTerminalCapabilities(width=100)
    errored = replace(
        create_initial_state(thread_id="t", now=0.0),
        last_turn_duration_seconds=4.0,
        last_turn_outcome="error",
    )
    render = renderer.render(errored, capabilities=caps, width=100, now=1.0)
    assert render.segments == ("failed after 4.0s",)


def test_turn_summary_omits_stale_stats_on_errored_turn() -> None:
    """An errored turn never refreshes context_stats, so the permanent
    transcript line must not credit the PREVIOUS turn's tps/cost to it."""
    from nymeria.triggers.cli.rendering.status_bar import render_turn_summary_text

    renderer = StatusBarRenderer()
    renderer.set_layout(("turn_time", "tps", "cost"))
    caps = FakeTerminalCapabilities(width=100)
    state = replace(
        create_initial_state(thread_id="t", now=0.0),
        last_turn_duration_seconds=4.0,
        last_turn_outcome="error",
        # Sticky stats from the previous successful turn.
        context_stats={"tokens_per_second": 30.0, "cost_usd_last": 0.01},
    )

    line = render_turn_summary_text(renderer, state, capabilities=caps, width=100)
    assert line == "❋ failed after 4.0s"

    # The strip is summary-line-only: the live bars keep the pre-existing
    # sticky semantics (transient staleness, replaced at the next done).
    live = renderer.render(state, capabilities=caps, width=100, now=1.0)
    assert "30 tok/s" in live.segments


def test_cost_segment_floors_sub_cent_costs() -> None:
    renderer = StatusBarRenderer()
    renderer.set_layout(("cost",))
    caps = FakeTerminalCapabilities(width=100)
    base = create_initial_state(thread_id="t", now=0.0)

    def cost_render(value):
        state = replace(base, context_stats={"cost_usd_last": value})
        return renderer.render(state, capabilities=caps, width=100, now=1.0).segments

    assert cost_render(0.0421) == ("$0.0421",)
    assert cost_render(0.5) == ("$0.50",)
    # Sub-0.1-cent costs floor instead of rendering as zero.
    assert cost_render(0.00002) == ("<$0.0001",)


def test_fitter_collapse_uses_the_callers_separator() -> None:
    """The last-resort collapsed record joins with the caller's separator,
    so a too-narrow turn-summary line never leaks the live bars' " | "."""
    from nymeria.triggers.cli.rendering.status_bar import (
        StatusSegment,
        _fit_status_segment_records,
    )

    segments = [
        StatusSegment(text="alpha", min_width=5, removable=False),
        StatusSegment(text="bravo", min_width=5, removable=False),
        StatusSegment(text="charlie", min_width=7, removable=False),
    ]
    fitted = _fit_status_segment_records(segments, 14, separator=" · ")
    assert len(fitted) == 1
    assert " | " not in fitted[0].text
    assert " · " in fitted[0].text


def _state_with_context(**context_stats: object):
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    return reduce_stream_event(
        state, {"type": "done", "context_stats": context_stats}, now=1.1
    )


def test_context_label_names_both_percentages_when_compaction_comes_first() -> None:
    """Used over the compaction point and used over the model's window are
    different numbers. One bare percentage next to a bar scaled to the other
    read as a contradiction (181k/400k, a bar near half, "18%")."""

    state = _state_with_context(
        total_tokens=181_234, context_limit=1_000_000, compact_trigger_tokens=400_000
    )

    assert context_usage_label(state) == (
        "ctx 181.2k/400.0k [█████░░░░░] 45% to compact, 18% of 1.0M"
    )


@pytest.mark.parametrize("trigger", [None, 1_000_000, 2_000_000])
def test_context_label_shows_one_percentage_when_the_window_is_the_limit(
    trigger: int | None,
) -> None:
    """Compaction off, or a trigger at or past the window: the window is all
    there is to fill, so there is one number and it needs no label."""

    state = _state_with_context(
        total_tokens=181_234, context_limit=1_000_000, compact_trigger_tokens=trigger
    )

    assert context_usage_label(state) == "ctx 181.2k/1.0M [██░░░░░░░░] 18%"


def test_context_label_stops_at_the_compaction_point() -> None:
    """A turn can run past the trigger before the next tool boundary."""

    state = _state_with_context(
        total_tokens=450_000, context_limit=1_000_000, compact_trigger_tokens=400_000
    )

    assert context_usage_label(state) == (
        "ctx 450.0k/400.0k [██████████] 100% to compact, 45% of 1.0M"
    )


def test_context_label_follows_a_live_usage_update() -> None:
    state = _state_with_context(
        total_tokens=100_000, context_limit=1_000_000, compact_trigger_tokens=400_000
    )
    state = start_turn(state, "next", now=2.0)

    state = reduce_stream_event(
        state,
        {
            "type": "context_usage",
            "total_tokens": 300_000,
            "context_limit": 1_000_000,
            "usage_percentage": 30.0,
            "compact_trigger_tokens": 400_000,
        },
        now=3.0,
    )

    assert context_usage_label(state) == (
        "ctx 300.0k/400.0k [████████░░] 75% to compact, 30% of 1.0M"
    )
