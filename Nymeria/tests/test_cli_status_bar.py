from __future__ import annotations

from dataclasses import replace

import pytest
from cli_fixtures import FakeTerminalCapabilities
from rich.cells import cell_len

from nymeria.triggers.cli.rendering.status_bar import (
    CWD_PATH_MAX_CELLS,
    MODEL_MAX_CELLS,
    NOTICE_MAX_CELLS,
    THREAD_TITLE_MAX_CELLS,
    ContextUsageSegments,
    StatusBarContext,
    StatusBarRenderer,
    StatusNotice,
    StatusSegment,
    context_usage_segments,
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

    # No compaction trigger: the window share is the context figure to watch.
    assert text == (
        "Ready | ctx 41% | Fixture thread | claude-test-model | 410/1k | "
        "local agent | /opt/NymeriaOS"
    )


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
        context=StatusBarContext(connection_label="api 24ms"),
        now=1.6,
    )

    assert "Thinking..." in text
    assert "0.6s" in text
    assert "api 24ms" in text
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
            connection_label="api 24ms",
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


def test_a_segment_too_wide_for_the_space_left_ends_the_bar_there() -> None:
    """Never cut short past the first segment, and never replaced by a less
    important one: a long static label (``text:`` refs are not capped) hides
    itself and everything after it, although the short model name after it
    would fit."""
    renderer = StatusBarRenderer()
    renderer.set_layout(("thread", "text:" + "release notes " * 5, "model"))
    state = create_initial_state(thread_id="thread-1", now=0.0)

    text = renderer.render_text(
        state,
        capabilities=FakeTerminalCapabilities(width=50),
        context=StatusBarContext(thread_label="Main", model="gpt-5.5"),
        width=50,
        now=0.0,
    )

    assert text == "Main"


def test_a_long_thread_title_is_elided_and_leaves_the_bar_behind_it() -> None:
    """The title is cut inside its own segment, so at a normal width the
    model, effort, token count, rate and latency after it still show."""

    renderer = StatusBarRenderer()
    long_title = "A very long thread title " + ("x" * 100)
    render = renderer.render(
        _after_a_turn(),
        capabilities=FakeTerminalCapabilities(width=120),
        context=StatusBarContext(
            connection_label="api 249ms",
            thread_label=long_title,
            reasoning_label="think high",
            cwd="/opt/NymeriaOS",
        ),
        width=120,
        now=2.0,
    )

    assert render.segments == (
        "Ready",
        "ctx 23%",
        "A very long thread title xx...",
        "claude-opus-5-5",
        "think high",
        "45k/200k",
        "48 t/s",
        "api 249ms",
    )


@pytest.mark.parametrize(
    ("field", "cap", "wrap"),
    [
        ("thread_label", 30, lambda value: value),
        ("model", 40, lambda value: value),
        ("notice", 60, lambda value: value),
    ],
)
def test_free_text_segments_are_capped_with_an_ellipsis_inside(
    field: str, cap: int, wrap
) -> None:
    """The documented caps (cli-customization kit): a value at the cap shows
    whole, one cell more is cut to the cap with "..." at its end."""

    assert (THREAD_TITLE_MAX_CELLS, MODEL_MAX_CELLS, NOTICE_MAX_CELLS) == (30, 40, 60)

    def shown(value: str) -> tuple[str, ...]:
        renderer = StatusBarRenderer()
        renderer.set_layout(({"thread_label": "thread"}.get(field, field),))
        if field == "notice":
            context = StatusBarContext(
                notice=StatusNotice(message=value, created_at=0.0, ttl_seconds=10.0)
            )
        elif field == "model":
            context = StatusBarContext(model=value)
        else:
            context = StatusBarContext(thread_label=value)
        return renderer.render(
            create_initial_state(thread_id="t", now=0.0),
            capabilities=FakeTerminalCapabilities(width=400),
            context=context,
            width=400,
            now=1.0,
        ).segments

    at_cap = "a" * cap
    assert shown(at_cap) == (wrap(at_cap),)
    assert shown(at_cap + "b") == (wrap("a" * (cap - 3) + "..."),)


def test_a_long_cwd_keeps_the_end_of_the_path() -> None:
    """The cwd cap (30 cells of path) keeps where you are, not where the
    path starts, and starts the kept tail at a whole directory."""

    assert CWD_PATH_MAX_CELLS == 30
    renderer = StatusBarRenderer()
    renderer.set_layout(("cwd",))

    def shown(path: str) -> tuple[str, ...]:
        return renderer.render(
            create_initial_state(thread_id="t", now=0.0),
            capabilities=FakeTerminalCapabilities(width=400),
            context=StatusBarContext(cwd=path),
            width=400,
            now=1.0,
        ).segments

    at_cap = "/opt/" + "a" * 25
    assert shown(at_cap) == (at_cap,)
    assert shown("/srv/projects/client/nymeria/backend") == (
        ".../client/nymeria/backend",
    )
    # The tail starts at a directory boundary even when a few more
    # characters would fit ("lient-work/..." is not shown).
    assert shown("/srv/projects/client-work/nymeria/backend") == (
        ".../nymeria/backend",
    )
    # A last directory longer than the cap keeps as much of its end as fits.
    assert shown("/srv/" + "d" * 40) == ("..." + "d" * 27,)


def test_a_first_segment_wider_than_the_terminal_is_cut_not_dropped() -> None:
    """The one exception to whole-or-absent: a bar is never blank. The
    working state with a thread-lock holder is the realistic case."""

    caps = FakeTerminalCapabilities(supports_unicode=False, width=400)
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(
        state, {"type": "queued", "holder": "telegram-worker-with-a-long-name"}, now=1.1
    )
    full = StatusBarRenderer().render(state, capabilities=caps, width=400, now=1.2)
    activity = full.segments[0]
    assert len(activity) > 30 and "thread lock" in activity

    narrow = StatusBarRenderer().render(state, capabilities=caps, width=20, now=1.2)

    assert narrow.segments == (activity[:17].rstrip() + "...",)
    assert len(narrow.text) <= 20


def test_a_configured_first_segment_is_cut_too() -> None:
    renderer = StatusBarRenderer()
    renderer.set_layout(("text:production-cluster-eu-west", "thread"))

    text = renderer.render_text(
        create_initial_state(thread_id="t", now=0.0),
        capabilities=FakeTerminalCapabilities(width=12),
        context=StatusBarContext(thread_label="Main"),
        width=12,
        now=0.0,
    )

    assert text == "productio..."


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
            connection_label="api 24ms",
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
            connection_label="api 24ms",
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

    assert context_usage_segments(state) == ContextUsageSegments(
        percent="ctx 25%",
        tokens="25/100",
        bar="[██░░░░░░░░]",
        window_percent=25.0,
    )
    assert format_duration(4.24) == "4.2s"
    assert format_duration(12.6) == "13s"
    assert format_duration(65.0) == "1m05s"


def test_context_figures_cap_at_compact_trigger_by_mode() -> None:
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
    tokens_figures = context_usage_segments(state, compact_settings=tokens_settings)
    assert tokens_figures.tokens == "100/500"
    assert tokens_figures.percent == "ctx 20%"
    assert tokens_figures.window == "10% of 1k"

    oversized_settings = SimpleNamespace(
        compact_threshold_mode="tokens",
        compact_threshold_tokens=5_000,
        compact_threshold=0.8,
    )
    # #115: an oversized setting clamps to the usable window (80% without a
    # known output cap), never to the window edge.
    clamped = context_usage_segments(state, compact_settings=oversized_settings)
    assert clamped.tokens == "100/800"

    capped_settings = SimpleNamespace(
        compact_threshold_mode="tokens",
        compact_threshold_tokens=5_000,
        compact_threshold=0.8,
        llm_max_tokens=300,
    )
    capped = context_usage_segments(state, compact_settings=capped_settings)
    assert capped.tokens == "100/700"

    percent_settings = SimpleNamespace(
        compact_threshold_mode="percentage",
        compact_threshold=0.5,
        compact_threshold_tokens=200_000,
    )
    by_percentage = context_usage_segments(state, compact_settings=percent_settings)
    assert by_percentage.tokens == "100/500"

    no_settings = context_usage_segments(state)
    assert no_settings.tokens == "100/1k"
    assert no_settings.percent == "ctx 10%"
    assert no_settings.window == ""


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


def test_context_figures_prefer_backend_resolved_trigger() -> None:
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
    assert context_usage_segments(state, compact_settings=settings).tokens == (
        "100/500"
    )


def test_context_figures_null_backend_trigger_disables_compact_cap() -> None:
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
    figures = context_usage_segments(state, compact_settings=settings)
    assert figures.tokens == "100/1k"
    assert figures.percent == "ctx 10%"


def test_status_segments_come_from_keyed_registry_in_default_order() -> None:
    renderer = StatusBarRenderer()
    # Extras (turn_time, cost, context_window, context_bar, brand) live in a
    # separate tier: resolvable by explicit layout refs, never part of the
    # default registry order. The registry order is the default bar's
    # priority order.
    assert renderer.segment_keys == (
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
        return StatusSegment(text="42 ms")

    # Append by default.
    renderer.register_segment("latency", latency_provider)
    assert renderer.segment_keys[-1] == "latency"
    render = renderer.render(state, capabilities=caps, width=200, now=5.0)
    assert "42 ms" in render.segments

    # Re-register in place: order is unchanged.
    def latency_provider_v2(r, s, capabilities, context, now):
        return StatusSegment(text="99 ms")

    keys_before = renderer.segment_keys
    renderer.register_segment("latency", latency_provider_v2)
    assert renderer.segment_keys == keys_before
    render = renderer.render(state, capabilities=caps, width=200, now=5.0)
    assert "99 ms" in render.segments

    # Anchored insertion.
    def flag_provider(r, s, capabilities, context, now):
        return StatusSegment(text="flag")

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
    assert "42 t/s" in render.segments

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
    assert "6.4 t/s" in render.segments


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
    assert line == "❋ 12s · 31 t/s"

    ascii_line = render_turn_summary_text(
        renderer, state, capabilities=caps, width=100, ascii_only=True
    )
    assert ascii_line == "* 12s | 31 t/s"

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
    assert "30 t/s" in live.segments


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


@pytest.mark.parametrize(
    ("separator", "width", "shown"),
    [
        (" · ", 13, ("alpha", "bravo")),
        (" · ", 12, ("alpha",)),
        # A wider joint costs its own width, not the live bars' 3 cells.
        (" ·· ", 14, ("alpha", "bravo")),
        (" ·· ", 13, ("alpha",)),
        # Too narrow for even the first: it is cut, never blank.
        (" · ", 4, ("a...",)),
    ],
)
def test_fitter_reserves_the_callers_separator_and_keeps_segments_whole(
    separator: str, width: int, shown: tuple[str, ...]
) -> None:
    from nymeria.triggers.cli.rendering.status_bar import (
        StatusSegment,
        _fit_status_segment_records,
    )

    segments = [
        StatusSegment(text="alpha"),
        StatusSegment(text="bravo"),
        StatusSegment(text="charlie"),
    ]
    fitted = _fit_status_segment_records(segments, width, separator=separator)
    assert tuple(segment.text for segment in fitted) == shown


def _state_with_context(**context_stats: object):
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    return reduce_stream_event(
        state, {"type": "done", "context_stats": context_stats}, now=1.1
    )


def test_context_figures_name_both_percentages_when_compaction_comes_first() -> None:
    """Used over the compaction point and used over the model's window are
    different numbers: the watched figure and the token count measure up to
    the compaction point, and the window share (a pinned-only segment) says
    which window it is."""

    state = _state_with_context(
        total_tokens=181_234, context_limit=1_000_000, compact_trigger_tokens=400_000
    )

    assert context_usage_segments(state) == ContextUsageSegments(
        percent="ctx 45%",
        window="18% of 1M",
        tokens="181k/400k",
        bar="[█████░░░░░]",
        window_percent=pytest.approx(18.1234),
    )


@pytest.mark.parametrize("trigger", [None, 1_000_000, 2_000_000])
def test_context_figures_show_one_percentage_when_the_window_is_the_limit(
    trigger: int | None,
) -> None:
    """Compaction off, or a trigger at or past the window: the window is all
    there is to fill, so the watched figure is the window share and there is
    no second percentage repeating it."""

    state = _state_with_context(
        total_tokens=181_234, context_limit=1_000_000, compact_trigger_tokens=trigger
    )

    assert context_usage_segments(state) == ContextUsageSegments(
        percent="ctx 18%",
        tokens="181k/1M",
        bar="[██░░░░░░░░]",
        window_percent=pytest.approx(18.1234),
    )


def test_context_figures_stop_at_the_compaction_point() -> None:
    """A turn can run past the trigger before the next tool boundary."""

    state = _state_with_context(
        total_tokens=450_000, context_limit=1_000_000, compact_trigger_tokens=400_000
    )

    figures = context_usage_segments(state)
    assert (figures.percent, figures.window, figures.tokens, figures.bar) == (
        "ctx 100%",
        "45% of 1M",
        "450k/400k",
        "[██████████]",
    )


def test_context_figures_follow_a_live_usage_update() -> None:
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

    figures = context_usage_segments(state)
    assert (figures.percent, figures.window, figures.tokens, figures.bar) == (
        "ctx 75%",
        "30% of 1M",
        "300k/400k",
        "[████████░░]",
    )


def test_context_figures_without_a_known_window() -> None:
    """A backend percentage with no window size: one figure plus the bar; a
    bare token count alone: just that count, labelled, since no percentage
    segment sits beside it to say what it counts."""

    percent_only = _state_with_context(usage_percentage=37.0)
    assert context_usage_segments(percent_only) == ContextUsageSegments(
        percent="ctx 37%", bar="[████░░░░░░]", window_percent=37.0
    )

    tokens_only = _state_with_context(total_tokens=45_200)
    assert context_usage_segments(tokens_only) == ContextUsageSegments(
        tokens="ctx 45k"
    )

    assert context_usage_segments(_state_with_context()) == ContextUsageSegments()


# ----- fitting a narrow terminal: order is priority, segments stay whole ---- #

# Every segment the bar can show for the fixture below, in the default
# priority order, most important first. (No notice and nothing queued.)
_FULL_BAR = (
    "Ready",
    "ctx 23%",
    "Main",
    "claude-opus-5-5",
    "think high",
    "45k/200k",
    "48 t/s",
    "api 249ms",
    "/opt/NymeriaOS",
)


def _after_a_turn():
    state = create_initial_state(thread_id="main", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(state, {"type": "response", "content": "Hi"}, now=1.1)
    return reduce_stream_event(
        state,
        {
            "type": "done",
            "model": "claude-opus-5-5",
            "context_stats": {
                "total_tokens": 45_200,
                "context_limit": 1_000_000,
                "compact_trigger_tokens": 200_000,
                "tokens_per_second": 48.0,
            },
        },
        now=1.2,
    )


_BAR_CONTEXT = StatusBarContext(
    connection_label="api 249ms",
    thread_label="Main",
    reasoning_label="think high",
    cwd="/opt/NymeriaOS",
)


def _bar_at(
    width: int,
    renderer: StatusBarRenderer | None = None,
    *,
    context: StatusBarContext = _BAR_CONTEXT,
):
    return (renderer or StatusBarRenderer()).render(
        _after_a_turn(),
        capabilities=FakeTerminalCapabilities(width=width),
        context=context,
        width=width,
        now=2.0,
    )


def test_a_full_width_bar_shows_every_segment_in_priority_order() -> None:
    """Every default segment shows when there is room: the model, the
    compaction figure and token count, the rate, latency and cwd. The window
    share, fill graphic and brand are not default segments any more."""

    assert _bar_at(400).segments == _FULL_BAR
    assert _bar_at(400).text == " | ".join(_FULL_BAR)


@pytest.mark.parametrize(
    ("width", "text"),
    [
        (
            120,
            "Ready | ctx 23% | Main | claude-opus-5-5 | think high | 45k/200k | "
            "48 t/s | api 249ms | /opt/NymeriaOS",
        ),
        (
            100,
            "Ready | ctx 23% | Main | claude-opus-5-5 | think high | 45k/200k | "
            "48 t/s | api 249ms",
        ),
        (80, "Ready | ctx 23% | Main | claude-opus-5-5 | think high | 45k/200k | 48 t/s"),
        (60, "Ready | ctx 23% | Main | claude-opus-5-5 | think high"),
        (40, "Ready | ctx 23% | Main | claude-opus-5-5"),
        (21, "Ready | ctx 23%"),
        (14, "Ready"),
        (4, "R..."),
    ],
)
def test_a_narrow_terminal_keeps_exactly_the_leading_segments_that_fit(
    width: int, text: str
) -> None:
    """The 2026-12-08 report: at ~100 columns the whole context group (and
    the model) vanished at once while the API latency stayed. Turn state and
    the compaction figure now outlast everything else."""

    assert _bar_at(width).text == text


def test_each_narrower_step_drops_the_lowest_priority_segment_first() -> None:
    """Sweep every width: the bar is always the full bar's longest leading run
    that fits, so a column less can only take segments off the right end, a
    segment is never cut short, and no separator is left dangling."""

    full_width = len(" | ".join(_FULL_BAR))
    previous = _FULL_BAR
    # Down to the first segment's own width; below it see the cut-first test.
    for width in range(full_width, len(_FULL_BAR[0]) - 1, -1):
        render = _bar_at(width)
        shown = render.segments
        assert shown == _FULL_BAR[: len(shown)], width
        assert len(render.text) <= width, width
        if len(shown) < len(_FULL_BAR):
            # The next segment really did not fit: nothing was dropped early.
            with_next = " | ".join(_FULL_BAR[: len(shown) + 1])
            assert len(with_next) > width, width
        assert previous[: len(shown)] == shown, width
        assert not render.text.endswith(("|", "| ", " ")), width
        previous = shown


def test_a_configured_bar_drops_from_the_right_of_its_own_order() -> None:
    """A pinned layout's order is its priority order. The ``context`` group
    (the key layouts saved before the split used) expands in place to every
    context figure, and each then drops on its own."""

    renderer = StatusBarRenderer()
    renderer.set_layout(("model", "context", "text:PROD", "thread"))
    expected = (
        "claude-opus-5-5",
        "ctx 23%",
        "5% of 1M",
        "45k/200k",
        "[██░░░░░░░░]",
        "PROD",
        "Main",
    )

    assert _bar_at(76, renderer).segments == expected
    assert _bar_at(75, renderer).segments == expected[:6]
    assert _bar_at(68, renderer).segments == expected[:5]
    assert _bar_at(61, renderer).segments == expected[:4]
    assert _bar_at(46, renderer).segments == expected[:3]
    assert _bar_at(35, renderer).segments == expected[:2]
    assert _bar_at(24, renderer).segments == expected[:1]
    # Narrower than the first segment: it is cut, the bar is never blank.
    assert _bar_at(14, renderer).segments == ("claude-opus...",)


def test_a_configured_bar_shows_a_segment_once_at_its_first_place() -> None:
    renderer = StatusBarRenderer()
    renderer.set_layout(("context_bar", "context", "context_bar"))

    assert _bar_at(200, renderer).segments == (
        "[██░░░░░░░░]",
        "ctx 23%",
        "5% of 1M",
        "45k/200k",
    )


def test_a_segment_registered_as_context_shadows_the_group() -> None:
    renderer = StatusBarRenderer()
    renderer.register_segment(
        "context", lambda *_args: StatusSegment(text="custom context")
    )
    renderer.set_layout(("context",))

    assert _bar_at(200, renderer).segments == ("custom context",)


def test_the_fitter_counts_terminal_cells_not_characters() -> None:
    """測試測試 is 4 characters but 8 cells: "Ready | 測試測試" is 12
    characters and 16 cells, so it does not fit 14 columns."""

    renderer = StatusBarRenderer()
    renderer.set_layout(("activity", "thread"))

    def text_at(width: int) -> str:
        return renderer.render_text(
            create_initial_state(thread_id="t", now=0.0),
            capabilities=FakeTerminalCapabilities(width=width),
            context=StatusBarContext(thread_label="測試測試"),
            width=width,
            now=0.0,
        )

    assert text_at(14) == "Ready"
    assert text_at(16) == "Ready | 測試測試"


def test_styled_fragments_use_the_separator_the_bar_was_fitted_with() -> None:
    """The fitter reserved one cell per joint for a one-space separator;
    fragments joined with the default three-cell one would draw 13 cells on
    an 11-cell line."""

    renderer = StatusBarRenderer()
    renderer.set_layout(("text:alpha", "text:bravo"))

    render = renderer.render(
        create_initial_state(thread_id="t", now=0.0),
        capabilities=FakeTerminalCapabilities(width=11),
        width=11,
        now=0.0,
        separator=" ",
    )

    assert render.text == "alpha bravo"
    assert "".join(text for _style, text in render.fragments) == "alpha bravo"


@pytest.mark.parametrize(
    ("width", "ready", "wide"),
    [
        (1, "R", "."),
        (2, "Re", "測"),
        (3, "Rea", "測"),
        (4, "R...", "..."),
        (5, "Ready", "測..."),
    ],
)
def test_a_first_segment_on_a_tiny_terminal_is_never_blank(
    width: int, ready: str, wide: str
) -> None:
    """1 to 3 cells: cut with no "..."; from 4 cells the cut ends in "...".
    A double-width first character cannot be drawn in one cell, so the bar
    shows "." there rather than nothing."""

    def shown(layout: tuple[str, ...]) -> str:
        renderer = StatusBarRenderer()
        renderer.set_layout(layout)
        return renderer.render_text(
            create_initial_state(thread_id="t", now=0.0),
            capabilities=FakeTerminalCapabilities(width=width),
            width=width,
            now=0.0,
        )

    assert shown(("activity",)) == ready
    assert shown(("text:測試測試",)) == wide
    assert cell_len(wide) <= width


def test_a_text_label_with_line_breaks_shows_on_one_line() -> None:
    """An agent-pushed label (cli_statusbar_set) can carry a newline or a
    tab; the one-line bar shows it with single spaces."""

    renderer = StatusBarRenderer()
    renderer.set_layout(("text:a\nb\tc  d", "thread"))

    text = renderer.render_text(
        create_initial_state(thread_id="t", now=0.0),
        capabilities=FakeTerminalCapabilities(width=80),
        context=StatusBarContext(thread_label="Main"),
        width=80,
        now=0.0,
    )

    assert text == "a b c d | Main"


# ----- alerts outrank the priority rule: notices, a broken connection ----- #

_LONG_ERROR = "Stream disconnected: connection reset by peer, retrying"
# "Error: " plus the message is 62 cells; the notice cap is 60.
_CAPPED_ERROR = "Error: Stream disconnected: connection reset by peer, ret..."
_NOTICE_CONTEXT = replace(
    _BAR_CONTEXT,
    notice=StatusNotice(
        message=_LONG_ERROR, level="error", created_at=1.5, ttl_seconds=10.0
    ),
)


@pytest.mark.parametrize(
    ("width", "shown"),
    [
        (
            120,
            (
                "Ready",
                _CAPPED_ERROR,
                "ctx 23%",
                "Main",
                "claude-opus-5-5",
                "think high",
            ),
        ),
        (100, ("Ready", _CAPPED_ERROR, "ctx 23%", "Main")),
        (80, ("Ready", _CAPPED_ERROR, "ctx 23%")),
        # Too narrow for the whole notice: cut to the room left, where a
        # whole-or-absent segment would vanish.
        (60, ("Ready", "Error: Stream disconnected: connection reset by p...")),
        (30, ("Ready", "Error: Stream disco...")),
        # The documented limit: 3 cells or fewer beside the first segment
        # leave no room to say anything.
        (10, ("Ready",)),
    ],
)
def test_an_error_notice_is_cut_to_the_room_left_never_dropped(
    width: int, shown: tuple[str, ...]
) -> None:
    assert _bar_at(width, context=_NOTICE_CONTEXT).segments == shown


def test_a_pinned_notice_takes_room_from_the_segments_just_before_it() -> None:
    """The notice keeps at least 20 cells by dropping what sits just before
    it, never the first segment; nothing after a cut notice shows."""

    renderer = StatusBarRenderer()
    renderer.set_layout(("model", "thread", "notice", "cwd"))

    assert _bar_at(200, renderer, context=_NOTICE_CONTEXT).segments == (
        "claude-opus-5-5",
        "Main",
        _CAPPED_ERROR,
        "/opt/NymeriaOS",
    )
    # Model and thread leave exactly 20 cells: both stay.
    assert _bar_at(45, renderer, context=_NOTICE_CONTEXT).segments == (
        "claude-opus-5-5",
        "Main",
        "Error: Stream dis...",
    )
    # One column less leaves 19, under 20: the thread name gives way.
    assert _bar_at(44, renderer, context=_NOTICE_CONTEXT).segments == (
        "claude-opus-5-5",
        "Error: Stream disconnec...",
    )


def test_a_notice_still_shows_after_a_segment_too_wide_to_fit() -> None:
    renderer = StatusBarRenderer()
    renderer.set_layout(("thread", "text:" + "x" * 80, "notice"))

    assert _bar_at(60, renderer, context=_NOTICE_CONTEXT).segments == (
        "Main",
        "Error: Stream disconnected: connection reset by pe...",
    )


@pytest.mark.parametrize(
    ("label", "disconnected", "full"),
    [
        (
            "disconnected",
            True,
            (
                "Ready",
                "disconnected",
                "ctx 23%",
                "Main",
                "think high",
                "45k/200k",
                "48 t/s",
                "/opt/NymeriaOS",
            ),
        ),
        (
            "api error",
            False,
            (
                "Ready",
                "api error",
                "ctx 23%",
                "Main",
                "claude-opus-5-5",
                "think high",
                "45k/200k",
                "48 t/s",
                "/opt/NymeriaOS",
            ),
        ),
    ],
)
def test_a_broken_connection_moves_up_behind_activity_in_the_default_bar(
    label: str, disconnected: bool, full: tuple[str, ...]
) -> None:
    """The disconnect notice expires after a few seconds and the connection
    label is then the only lasting sign, so it must outlast a narrow
    terminal. It shows once, at its new place. (A healthy reading stays
    late: see _FULL_BAR.)"""

    context = replace(
        _BAR_CONTEXT,
        connection_label=label,
        disconnected=disconnected,
        connection_unhealthy=True,
    )

    assert _bar_at(400, context=context).segments == full
    # A healthy bar this narrow keeps only Ready, ctx 23%, Main and the model.
    assert _bar_at(40, context=context).segments == full[:4]


def test_a_pinned_bar_keeps_connection_where_it_is_listed_even_when_broken() -> None:
    renderer = StatusBarRenderer()
    renderer.set_layout(("thread", "model", "connection"))
    context = replace(
        _BAR_CONTEXT, connection_label="api error", connection_unhealthy=True
    )

    assert _bar_at(400, renderer, context=context).segments == (
        "Main",
        "claude-opus-5-5",
        "api error",
    )


# ----- compact labels -------------------------------------------------------- #


@pytest.mark.parametrize(
    ("used", "shown"),
    [
        (999, "999"),
        (4_500, "4.5k"),
        (5_000, "5k"),
        (9_999, "9.9k"),
        (10_000, "10k"),
        (381_700, "381k"),
        (999_999, "999k"),
        (1_000_000, "1M"),
        (1_240_000, "1.2M"),
    ],
)
def test_token_counts_use_the_fewest_cells_that_keep_their_size(
    used: int, shown: str
) -> None:
    """Whole thousands from 10k up; one decimal below 10k and for millions,
    with a ".0" dropped. Digits are cut, never rounded up, so the bar never
    shows more use than there is: 381 700 is 381k, 9 999 is 9.9k (not 10k),
    999 999 is 999k (not 1000k or 1M). The 2M cap goes through the same
    formatter."""

    renderer = StatusBarRenderer()
    renderer.set_layout(("context_tokens",))
    state = _state_with_context(
        total_tokens=used, context_limit=2_000_000, compact_trigger_tokens=None
    )

    render = renderer.render(
        state, capabilities=FakeTerminalCapabilities(width=80), width=80, now=2.0
    )

    assert render.segments == (f"{shown}/2M",)


def test_window_share_fill_bar_and_brand_left_the_default_bar_but_can_be_pinned() -> None:
    default = _bar_at(400).segments
    for gone in ("5% of 1M", "[██░░░░░░░░]", "Nymeria"):
        assert gone not in default

    renderer = StatusBarRenderer()
    renderer.set_layout(("context_window", "context_bar", "brand"))

    assert _bar_at(400, renderer).segments == ("5% of 1M", "[██░░░░░░░░]", "Nymeria")
