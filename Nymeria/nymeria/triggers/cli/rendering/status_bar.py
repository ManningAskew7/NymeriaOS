"""Renderer-agnostic status bar formatting for the full-screen CLI."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from rich.cells import cell_len

from ..state import CLIUIState, select_context_usage
from .markdown import ELLIPSIS, coerce_width, truncate_cell_width
from .indicator import (
    ActivityIndicator,
    PHASE_LABELS,
    activity_state_from_ui_state,
    normalize_detail,
    spinner_frames,
)

NoticeLevel = Literal["info", "warning", "error"]

DEFAULT_NOTICE_TTL_SECONDS = 6.0
STATUS_SEPARATOR = " | "

# Segment-ref grammar shared with statusbar_config (defined here so the
# layout module can import them without a circular dependency).
TEXT_REF_PREFIX = "text:"
SCRIPT_REF_PREFIX = "script:"

# Width caps, in terminal cells, for the free-text built-in segments. Each is
# elided INSIDE the segment before fitting, so one long value (a thread title,
# an error) cannot push every segment after it off the bar. The cwd keeps the
# END of the path, the others their start. The cli-customization kit lists
# these numbers.
THREAD_TITLE_MAX_CELLS = 30
MODEL_MAX_CELLS = 40
NOTICE_MAX_CELLS = 60
CWD_PATH_MAX_CELLS = 30
# A notice never vanishes: cut to the room left, it keeps at least this many
# cells (see StatusSegment.min_cells).
NOTICE_MIN_CELLS = 20


@dataclass(frozen=True, slots=True, kw_only=True)
class StatusNotice:
    """Short-lived message for the status bar warning/error slot."""

    message: str
    level: NoticeLevel = "info"
    created_at: float = 0.0
    ttl_seconds: float | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class StatusBarContext:
    """Runtime labels that do not live in reducer state."""

    connection_label: str = ""
    thread_label: str = ""
    model: str = ""
    disconnected: bool = False
    reasoning_label: str = ""
    cwd: str | Path | None = None
    queued_count: int = 0
    notice: StatusNotice | None = None
    busy: bool = False
    compact_settings: Any | None = None
    # The connection label reports a broken connection (disconnected, api
    # error): the default bar then moves it right after the activity.
    connection_unhealthy: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class StatusSegment:
    """One logical status bar segment before fitting to terminal width.

    A segment has no priority of its own: its place in the bar is its
    priority (leftmost is most important), and fitting keeps or drops it
    whole (see ``_fit_status_segment_records``).

    ``min_cells`` marks a segment that must not vanish (the notice): when it
    does not fit whole it is cut with an ellipsis to the room left, and the
    segments before it, never the first, are dropped until at least
    ``min_cells`` cells are free for it.
    """

    text: str
    style_class: str = "status"
    min_cells: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class StatusBarRender:
    """Rendered status bar text plus the surviving fitted segments."""

    text: str
    width: int
    segments: tuple[str, ...]
    fragments: tuple[tuple[str, str], ...] = ()


# A segment provider builds one keyed StatusSegment (or None to omit it this
# frame). Signature: (renderer, state, capabilities, context, now).
SegmentProvider = Callable[
    ["StatusBarRenderer", CLIUIState, Any, StatusBarContext, float],
    "StatusSegment | None",
]

# A script source resolves a ``script:<command>`` ref to its cached first
# stdout line (or None while unavailable). It must never block: execution
# happens off the render loop (see ``script_segments.ScriptSegmentRunner``).
ScriptSource = Callable[[str], "str | None"]


class StatusBarRenderer:
    """Render a stable one-line status bar from keyed segment providers.

    The built-in segments register in a keyed, ordered provider registry
    (``DEFAULT_SEGMENT_KEYS``). Later phases plug into the same registry:
    layout config reorders or removes by key, and script or agent-pushed
    segments register alongside the built-ins via ``register_segment``.

    Order is priority, for the default registry order and a configured
    layout alike: the leftmost segment is the most important, and a terminal
    too narrow for the whole bar drops segments from the right, one at a
    time, so the least important go first.
    """

    def __init__(
        self,
        *,
        indicator: ActivityIndicator | None = None,
        default_notice_ttl_seconds: float = DEFAULT_NOTICE_TTL_SECONDS,
    ) -> None:
        self.indicator = indicator or ActivityIndicator()
        self.default_notice_ttl_seconds = max(0.0, default_notice_ttl_seconds)
        self._segment_providers: dict[str, SegmentProvider] = dict(
            _DEFAULT_SEGMENT_PROVIDERS
        )
        # Extras: resolvable by explicit layout refs only, never part of the
        # default order (and so never in ``segment_keys``); a
        # ``register_segment`` with the same key shadows the extra.
        self._extra_providers: dict[str, SegmentProvider] = dict(
            _EXTRA_SEGMENT_PROVIDERS
        )
        self._layout: tuple[str, ...] | None = None
        self._script_source: ScriptSource | None = None

    @property
    def segment_keys(self) -> tuple[str, ...]:
        """Registered segment keys in render order."""

        return tuple(self._segment_providers)

    @property
    def layout(self) -> tuple[str, ...] | None:
        """Configured segment refs, or None for the registry default order."""

        return self._layout

    def set_layout(self, refs: tuple[str, ...] | None) -> None:
        """Pin the bar to an explicit ordered ref list (None = default).

        Refs follow the statusbar_config grammar: a registered segment key,
        a group key (``SEGMENT_GROUPS``, expanded in place to its members),
        ``text:<literal>``, or ``script:<command>``. Unknown keys and script
        refs without a source resolve to nothing at render time. The list's
        order is its priority order, exactly as for the default bar.
        """

        self._layout = tuple(refs) if refs is not None else None

    def set_script_source(self, source: ScriptSource | None) -> None:
        """Install the resolver for ``script:`` refs (must not block)."""

        self._script_source = source

    def register_segment(
        self,
        key: str,
        provider: SegmentProvider,
        *,
        before: str | None = None,
        after: str | None = None,
    ) -> None:
        """Register or replace a segment provider by key.

        Re-registering an existing key replaces it in place. A new key is
        appended, or inserted relative to ``before``/``after`` when the
        anchor key exists (unknown anchors fall back to append).
        """

        if before is not None and after is not None:
            raise ValueError("register_segment takes before or after, not both")
        providers = self._segment_providers
        if key in providers:
            providers[key] = provider
            return
        anchor = before or after
        if anchor is None or anchor not in providers:
            providers[key] = provider
            return
        reordered: dict[str, SegmentProvider] = {}
        for existing_key, existing in providers.items():
            if before is not None and existing_key == anchor:
                reordered[key] = provider
            reordered[existing_key] = existing
            if after is not None and existing_key == anchor:
                reordered[key] = provider
        self._segment_providers = reordered

    def remove_segment(self, key: str) -> bool:
        """Remove a segment provider by key; True when it existed."""

        return self._segment_providers.pop(key, None) is not None

    def render(
        self,
        state: CLIUIState,
        *,
        capabilities: Any,
        context: StatusBarContext | None = None,
        width: int | None = None,
        now: float | None = None,
        separator: str = STATUS_SEPARATOR,
    ) -> StatusBarRender:
        """Render a fitted status bar for the current state.

        ``separator`` joins the surviving segments, in the plain text and the
        styled fragments alike, and its cell width is what the fitter
        reserves per joint; the turn-summary line passes its quieter
        middle-dot variant.
        """

        selected_context = context or StatusBarContext()
        current_time = time.monotonic() if now is None else now
        render_width = coerce_width(
            width if width is not None else getattr(capabilities, "width", 80)
        )
        segments = self._segments(
            state,
            capabilities=capabilities,
            context=selected_context,
            now=current_time,
        )
        fitted_segments = _fit_status_segment_records(
            segments, render_width, separator=separator
        )
        fitted = [segment.text for segment in fitted_segments]
        return StatusBarRender(
            text=separator.join(fitted),
            width=render_width,
            segments=tuple(fitted),
            fragments=tuple(
                _status_fragments(fitted_segments, capabilities, separator)
            ),
        )

    def render_text(
        self,
        state: CLIUIState,
        *,
        capabilities: Any,
        context: StatusBarContext | None = None,
        width: int | None = None,
        now: float | None = None,
    ) -> str:
        """Convenience wrapper for prompt_toolkit controls."""

        return self.render(
            state,
            capabilities=capabilities,
            context=context,
            width=width,
            now=now,
        ).text

    def render_fragments(
        self,
        state: CLIUIState,
        *,
        capabilities: Any,
        context: StatusBarContext | None = None,
        width: int | None = None,
        now: float | None = None,
    ) -> list[tuple[str, str]]:
        """Return prompt_toolkit fragments for styled live status controls."""

        return list(
            self.render(
                state,
                capabilities=capabilities,
                context=context,
                width=width,
                now=now,
            ).fragments
        )

    def _segments(
        self,
        state: CLIUIState,
        *,
        capabilities: Any,
        context: StatusBarContext,
        now: float,
    ) -> list[StatusSegment]:
        segments: list[StatusSegment] = []
        if self._layout is None:
            for key in self._default_keys(context):
                provider = self._segment_providers[key]
                segment = provider(self, state, capabilities, context, now)
                if segment is not None:
                    segments.append(segment)
            return segments
        shown_keys: set[str] = set()
        for ref in self._expand_layout_refs(self._layout):
            if ref in self._segment_providers or ref in self._extra_providers:
                # A key named twice (directly and through a group) shows once,
                # at its first, highest-priority place.
                if ref in shown_keys:
                    continue
                shown_keys.add(ref)
            segment = self._segment_for_ref(
                ref,
                state,
                capabilities=capabilities,
                context=context,
                now=now,
            )
            if segment is not None:
                segments.append(segment)
        return segments

    def _default_keys(self, context: StatusBarContext) -> list[str]:
        """The default bar's order for this frame.

        The registry order, except that a broken connection (disconnected,
        api error) ranks right after the activity: once the disconnect notice
        expires it is the only lasting sign, while a healthy latency reading
        is decoration. A pinned layout keeps ``connection`` where it is.
        """

        keys = list(self._segment_providers)
        if context.connection_unhealthy and "connection" in keys and "activity" in keys:
            keys.remove("connection")
            keys.insert(keys.index("activity") + 1, "connection")
        return keys

    def _expand_layout_refs(self, refs: tuple[str, ...]) -> list[str]:
        """Replace each group key with its member keys, in place.

        A segment registered under a group's name shadows the group.
        """

        expanded: list[str] = []
        for ref in refs:
            members = SEGMENT_GROUPS.get(ref)
            if members is None or ref in self._segment_providers:
                expanded.append(ref)
            else:
                expanded.extend(members)
        return expanded

    def _segment_for_ref(
        self,
        ref: str,
        state: CLIUIState,
        *,
        capabilities: Any,
        context: StatusBarContext,
        now: float,
    ) -> StatusSegment | None:
        if ref.startswith(TEXT_REF_PREFIX):
            # One row: an agent-pushed label's newlines and tabs collapse.
            literal = normalize_detail(ref[len(TEXT_REF_PREFIX):])
            if not literal:
                return None
            return StatusSegment(text=literal)
        if ref.startswith(SCRIPT_REF_PREFIX):
            command = ref[len(SCRIPT_REF_PREFIX):].strip()
            if not command or self._script_source is None:
                return None
            try:
                text = self._script_source(command)
            except Exception:
                return None
            if not text:
                return None
            return StatusSegment(text=text)
        provider = self._segment_providers.get(ref) or self._extra_providers.get(ref)
        if provider is None:
            return None
        return provider(self, state, capabilities, context, now)

    def activity_segment(
        self,
        state: CLIUIState,
        *,
        capabilities: Any,
        now: float | None = None,
        busy: bool = False,
    ) -> str:
        current_time = time.monotonic() if now is None else now
        activity = activity_state_from_ui_state(
            state, now=current_time, include_running_tools=False
        )
        if activity is None:
            return PHASE_LABELS["processing"] if busy else "Ready"

        frame = self.indicator.tick(current_time, capabilities=capabilities)
        label = PHASE_LABELS[activity.phase]
        duration = format_duration(current_time - activity.started_at)
        detail = normalize_detail(activity.detail)
        return " ".join(part for part in (frame, label, duration, detail) if part)


# ----- built-in segment providers ----------------------------------------- #
#
# Registration order below is the default bar's left-to-right order, which is
# also its priority order (see _DEFAULT_SEGMENT_PROVIDERS).


def _brand_provider(
    renderer: StatusBarRenderer,
    state: CLIUIState,
    capabilities: Any,
    context: StatusBarContext,
    now: float,
) -> StatusSegment | None:
    return StatusSegment(text="Nymeria", style_class="status.accent")


def _activity_provider(
    renderer: StatusBarRenderer,
    state: CLIUIState,
    capabilities: Any,
    context: StatusBarContext,
    now: float,
) -> StatusSegment | None:
    return StatusSegment(
        text=renderer.activity_segment(
            state,
            capabilities=capabilities,
            now=now,
            busy=context.busy,
        ),
        style_class="status.activity",
    )


def _notice_provider(
    renderer: StatusBarRenderer,
    state: CLIUIState,
    capabilities: Any,
    context: StatusBarContext,
    now: float,
) -> StatusSegment | None:
    notice = select_status_notice(
        state,
        context.notice,
        now=now,
        default_ttl_seconds=renderer.default_notice_ttl_seconds,
    )
    if not notice:
        return None
    return StatusSegment(
        text=truncate_cell_width(notice, NOTICE_MAX_CELLS),
        min_cells=NOTICE_MIN_CELLS,
        style_class=_notice_style_class(
            context.notice,
            state,
            now=now,
            default_ttl_seconds=renderer.default_notice_ttl_seconds,
        ),
    )


def _connection_provider(
    renderer: StatusBarRenderer,
    state: CLIUIState,
    capabilities: Any,
    context: StatusBarContext,
    now: float,
) -> StatusSegment | None:
    if not context.connection_label:
        return None
    return StatusSegment(text=context.connection_label)


def _model_provider(
    renderer: StatusBarRenderer,
    state: CLIUIState,
    capabilities: Any,
    context: StatusBarContext,
    now: float,
) -> StatusSegment | None:
    # Disconnected bars omit the model segment entirely; the "disconnected"
    # connection label already conveys state, and there is no backend model
    # to report (the local Settings default must never surface as active).
    model = "" if context.disconnected else (state.active_model or context.model)
    if not model:
        return None
    return StatusSegment(text=truncate_cell_width(str(model), MODEL_MAX_CELLS))


def _reasoning_provider(
    renderer: StatusBarRenderer,
    state: CLIUIState,
    capabilities: Any,
    context: StatusBarContext,
    now: float,
) -> StatusSegment | None:
    if not context.reasoning_label:
        return None
    return StatusSegment(text=context.reasoning_label, style_class="status.accent")


def _thread_provider(
    renderer: StatusBarRenderer,
    state: CLIUIState,
    capabilities: Any,
    context: StatusBarContext,
    now: float,
) -> StatusSegment | None:
    # The title alone: its place after the context figures says what it is.
    thread = context.thread_label or state.thread_id or ""
    if not thread:
        return None
    return StatusSegment(text=truncate_cell_width(thread, THREAD_TITLE_MAX_CELLS))


def _context_piece_segment(
    state: CLIUIState,
    context: StatusBarContext,
    piece: Literal["percent", "window", "tokens", "bar"],
) -> StatusSegment | None:
    usage = context_usage_segments(state, compact_settings=context.compact_settings)
    text = getattr(usage, piece)
    if not text:
        return None
    return StatusSegment(
        text=text,
        style_class=_context_style_class(usage.window_percent),
    )


def _context_percent_provider(
    renderer: StatusBarRenderer,
    state: CLIUIState,
    capabilities: Any,
    context: StatusBarContext,
    now: float,
) -> StatusSegment | None:
    return _context_piece_segment(state, context, "percent")


def _context_window_provider(
    renderer: StatusBarRenderer,
    state: CLIUIState,
    capabilities: Any,
    context: StatusBarContext,
    now: float,
) -> StatusSegment | None:
    return _context_piece_segment(state, context, "window")


def _context_tokens_provider(
    renderer: StatusBarRenderer,
    state: CLIUIState,
    capabilities: Any,
    context: StatusBarContext,
    now: float,
) -> StatusSegment | None:
    return _context_piece_segment(state, context, "tokens")


def _context_bar_provider(
    renderer: StatusBarRenderer,
    state: CLIUIState,
    capabilities: Any,
    context: StatusBarContext,
    now: float,
) -> StatusSegment | None:
    return _context_piece_segment(state, context, "bar")


def _tokens_per_second_provider(
    renderer: StatusBarRenderer,
    state: CLIUIState,
    capabilities: Any,
    context: StatusBarContext,
    now: float,
) -> StatusSegment | None:
    """Last turn's output rate (output tokens / LLM-stream seconds).

    Server-computed on the done event's ``context_stats``
    (``tokens_per_second``); a post-turn average that excludes tool
    execution. Hidden until the first recorded turn supplies a rate.
    """
    stats = state.context_stats or {}
    rate = stats.get("tokens_per_second")
    if not isinstance(rate, (int, float)) or isinstance(rate, bool) or rate <= 0:
        return None
    label = f"{rate:.0f}" if rate >= 10 else f"{rate:.1f}"
    return StatusSegment(text=f"{label} t/s")


def _queued_provider(
    renderer: StatusBarRenderer,
    state: CLIUIState,
    capabilities: Any,
    context: StatusBarContext,
    now: float,
) -> StatusSegment | None:
    if context.queued_count <= 0:
        return None
    return StatusSegment(text=f"queued {context.queued_count}")


def _cwd_provider(
    renderer: StatusBarRenderer,
    state: CLIUIState,
    capabilities: Any,
    context: StatusBarContext,
    now: float,
) -> StatusSegment | None:
    cwd = cwd_label(context.cwd, max_path_cells=CWD_PATH_MAX_CELLS)
    if not cwd:
        return None
    return StatusSegment(text=cwd)


def _turn_time_provider(
    renderer: StatusBarRenderer,
    state: CLIUIState,
    capabilities: Any,
    context: StatusBarContext,
    now: float,
) -> StatusSegment | None:
    """Last turn's total wall time: submit to done, tool execution included.

    Client-stamped by the reducer (``last_turn_duration_seconds``); absent
    until a turn completes in this session, so history replays and mid-turn
    viewer attaches never show a misleading partial time.
    """
    duration = state.last_turn_duration_seconds
    if duration is None:
        return None
    text = format_duration(duration)
    if state.last_turn_outcome == "cancelled":
        text = f"stopped after {text}"
    elif state.last_turn_outcome == "error":
        text = f"failed after {text}"
    return StatusSegment(text=text)


def _cost_provider(
    renderer: StatusBarRenderer,
    state: CLIUIState,
    capabilities: Any,
    context: StatusBarContext,
    now: float,
) -> StatusSegment | None:
    """Last turn's LLM cost, when the backend priced it (``cost_usd_last``)."""
    stats = state.context_stats or {}
    if stats.get("cost_unavailable"):
        return None
    cost = stats.get("cost_usd_last")
    if not isinstance(cost, (int, float)) or isinstance(cost, bool) or cost <= 0:
        return None
    if cost < 0.095:
        text = f"${cost:.4f}"
        if text == "$0.0000":
            # A sub-0.1-cent cost would render as zero; show a floor instead.
            text = "<$0.0001"
    else:
        text = f"${cost:.2f}"
    return StatusSegment(text=text)


# The default bar, most important first: a narrow terminal drops from the
# bottom of this list up. Turn state leads, then notices (an error the user
# cannot see is worse than a missing percentage; a notice is also never
# dropped, only cut, see StatusSegment.min_cells), then the context figure
# the user watches (how close compaction is); identity (thread, model,
# effort) and the token count follow; decoration (rate, latency, cwd) goes
# first. A broken connection moves up to right after the activity
# (StatusBarRenderer._default_keys).
_DEFAULT_SEGMENT_PROVIDERS: dict[str, SegmentProvider] = {
    "activity": _activity_provider,
    "notice": _notice_provider,
    "context_percent": _context_percent_provider,
    "queued": _queued_provider,
    "thread": _thread_provider,
    "model": _model_provider,
    "reasoning": _reasoning_provider,
    "context_tokens": _context_tokens_provider,
    "tps": _tokens_per_second_provider,
    "connection": _connection_provider,
    "cwd": _cwd_provider,
}

# Built-in segments that are valid layout refs everywhere but deliberately
# NOT part of the default bar order (layout None): the turn-summary line's
# defaults, and segments a pinned layout can bring back (the window share
# and fill graphic repeat what context_percent and context_tokens say; the
# brand says nothing).
_EXTRA_SEGMENT_PROVIDERS: dict[str, SegmentProvider] = {
    "turn_time": _turn_time_provider,
    "cost": _cost_provider,
    "context_window": _context_window_provider,
    "context_bar": _context_bar_provider,
    "brand": _brand_provider,
}

# Group keys: a layout ref naming one expands, in place, to its members in
# this order. ``context`` was one all-or-nothing segment before it was split,
# so a layout saved with it still shows every context figure, now as
# separate segments that a narrow terminal drops one at a time.
SEGMENT_GROUPS: dict[str, tuple[str, ...]] = {
    "context": ("context_percent", "context_window", "context_tokens", "context_bar"),
}

DEFAULT_SEGMENT_KEYS: tuple[str, ...] = tuple(_DEFAULT_SEGMENT_PROVIDERS)
EXTRA_SEGMENT_KEYS: tuple[str, ...] = tuple(_EXTRA_SEGMENT_PROVIDERS)
GROUP_SEGMENT_KEYS: tuple[str, ...] = tuple(SEGMENT_GROUPS)
ALL_SEGMENT_KEYS: tuple[str, ...] = (
    DEFAULT_SEGMENT_KEYS + EXTRA_SEGMENT_KEYS + GROUP_SEGMENT_KEYS
)


def select_status_notice(
    state: CLIUIState,
    explicit_notice: StatusNotice | None = None,
    *,
    now: float | None = None,
    default_ttl_seconds: float = DEFAULT_NOTICE_TTL_SECONDS,
) -> str:
    """Return the active TTL-bound status notice text, if any."""

    current_time = time.monotonic() if now is None else now
    if explicit_notice is not None and _notice_is_active(
        explicit_notice,
        now=current_time,
        default_ttl_seconds=default_ttl_seconds,
    ):
        return _notice_text(explicit_notice)

    if not state.errors:
        return ""
    error = state.errors[-1]
    notice = StatusNotice(
        message=error.content or error.code,
        level="error",
        created_at=error.timestamp,
        ttl_seconds=default_ttl_seconds,
    )
    if not _notice_is_active(
        notice,
        now=current_time,
        default_ttl_seconds=default_ttl_seconds,
    ):
        return ""
    return _notice_text(notice)


def _fmt_tokens(n: float) -> str:
    """A token count in as few cells as keep its size: 999, 4.5k, 381k, 1.2M.

    Whole thousands from 10k up; one decimal below 10k and for millions,
    with a ".0" dropped (5k, 1M). Digits are cut, never rounded up, so the
    bar never shows more use than there is (381.7k reads 381k, 9 999 reads
    9.9k). Status-bar only: ``/usage`` keeps its own, finer formatter.
    """

    count = max(0, int(n))
    if count >= 1_000_000:
        return f"{_tenths_label(count // 100_000)}M"
    if count >= 10_000:
        return f"{count // 1_000}k"
    if count >= 1_000:
        return f"{_tenths_label(count // 100)}k"
    return str(count)


def _tenths_label(tenths: int) -> str:
    whole, tenth = divmod(tenths, 10)
    return f"{whole}.{tenth}" if tenth else str(whole)


def _setting_value(settings: Any, key: str, default: Any = None) -> Any:
    """Read one field from a live Settings object or a settings mapping."""

    if isinstance(settings, Mapping):
        return settings.get(key, default)
    return getattr(settings, key, default)


def compact_trigger_display_tokens(
    settings: Any,
    context_limit: float | int | None,
) -> int | None:
    """Resolve the auto-compact trigger (in tokens) for display surfaces.

    Mirrors ``core/agent_compaction.py::compact_trigger_tokens`` semantics
    (a parity test pins the two): ``compact_threshold_mode="percentage"``
    multiplies the context limit by ``compact_threshold``; ``"tokens"``
    clamps ``compact_threshold_tokens`` to the shared
    ``usable_context_ceiling`` with ``llm_max_tokens`` as the reserve. This
    is a settings-only approximation: the backend also reserves a model's
    discovered output ceiling, which the bar cannot see, so the backend's
    ``compact_trigger_tokens`` in ``context_stats`` wins whenever present.
    Accepts a live Settings object or a settings mapping snapshot. Returns
    ``None`` when the trigger cannot be resolved (missing settings, unusable
    values, or an unknown context limit).
    """

    if settings is None or not context_limit or context_limit <= 0:
        return None
    mode = _setting_value(settings, "compact_threshold_mode", "tokens")
    if mode == "percentage":
        try:
            threshold = float(_setting_value(settings, "compact_threshold", 0.0))
        except (TypeError, ValueError):
            return None
        if not 0 < threshold < 1:
            return None
        return max(1, int(context_limit * threshold))
    try:
        tokens = int(_setting_value(settings, "compact_threshold_tokens", 0))
    except (TypeError, ValueError):
        return None
    if tokens <= 0:
        return None
    try:
        reserve = int(_setting_value(settings, "llm_max_tokens", None) or 0)
    except (TypeError, ValueError):
        reserve = 0
    from ....config.model_capabilities import usable_context_ceiling

    return max(1, min(tokens, usable_context_ceiling(int(context_limit), reserve)))


def _trigger_fraction(trigger: int | None, limit: float | None) -> float | None:
    """Bar-scaling fraction when the trigger sits below the context limit."""

    if trigger is None or not limit or limit <= 0:
        return None
    if 0 < trigger < limit:
        return trigger / limit
    return None


def _percentage_mode_fraction(settings: Any | None) -> float | None:
    """Raw percentage threshold for bars rendered without a known limit."""

    if settings is None:
        return None
    if _setting_value(settings, "compact_threshold_mode", "tokens") != "percentage":
        return None
    try:
        threshold = float(_setting_value(settings, "compact_threshold", 0.0))
    except (TypeError, ValueError):
        return None
    return threshold if 0 < threshold < 1 else None


def _ctx_bar(
    percent: float,
    width: int = 10,
    *,
    compact_threshold: float | None = None,
) -> str:
    """Return a filled/empty block bar scaled to the compact threshold.

    When *compact_threshold* is set the bar represents 0 → threshold so a
    full bar means auto-compact is about to fire.  Without a threshold the
    bar spans 0–100 % of the raw context window.
    """

    if compact_threshold is not None and 0 < compact_threshold < 1:
        scaled = min(100.0, max(0.0, percent / (compact_threshold * 100) * 100))
    else:
        scaled = max(0.0, min(100.0, percent))
    filled = round((scaled / 100) * width)
    return "█" * filled + "░" * (width - filled)


@dataclass(frozen=True, slots=True, kw_only=True)
class ContextUsageSegments:
    """The context-window figures, one string per status-bar segment.

    An empty string means that segment has nothing to show. ``window_percent``
    (share of the model's window in use) picks the warning colour for every
    piece: reaching the compaction trigger is routine, filling the window is
    the risk.
    """

    percent: str = ""
    window: str = ""
    tokens: str = ""
    bar: str = ""
    window_percent: float | None = None


def context_usage_segments(
    state: CLIUIState,
    *,
    compact_settings: Any | None = None,
) -> ContextUsageSegments:
    """Split the context usage into the separate status-bar figures.

    ``percent`` is the figure the user watches ("ctx 45%"). With an
    auto-compact trigger below the model's window it is the way to
    COMPACTION, ``window`` then gives the share of the MODEL'S window ("18%
    of 1M"), and ``tokens`` ("181k/400k") and ``bar`` both measure up to the
    trigger (a full bar means compaction is about to fire). Without such a
    trigger the window is the only limit: ``percent`` is the window share
    and ``window`` stays empty rather than repeat it.
    """

    usage = select_context_usage(state)
    percent = usage.get("percent_used")
    used = _first_number(usage, "used_tokens", "total_tokens", "input_tokens")
    limit = _first_number(usage, "max_tokens", "context_limit", "context_window", "limit")
    has_percent = isinstance(percent, (int, float)) and not isinstance(percent, bool)

    if used is not None and limit and has_percent:
        # Prefer the backend-resolved trigger (honors per-thread threshold
        # overrides; null means auto-compact is off). The local settings
        # derivation remains the fallback for payloads without the key.
        if "compact_trigger_tokens" in usage:
            raw_trigger = usage.get("compact_trigger_tokens")
            trigger = (
                int(raw_trigger)
                if isinstance(raw_trigger, (int, float))
                and not isinstance(raw_trigger, bool)
                and raw_trigger > 0
                else None
            )
        else:
            trigger = compact_trigger_display_tokens(compact_settings, limit)
        fraction = _trigger_fraction(trigger, limit)
        window = f"{percent:.0f}% of {_fmt_tokens(limit)}"
        tokens = f"{_fmt_tokens(used)}/{_bar_cap_label(limit, trigger)}"
        bar = f"[{_ctx_bar(percent, compact_threshold=fraction)}]"
        if trigger is not None and fraction is not None:
            to_compact = min(100.0, max(0.0, used / trigger * 100))
            return ContextUsageSegments(
                percent=f"ctx {to_compact:.0f}%",
                window=window,
                tokens=tokens,
                bar=bar,
                window_percent=float(percent),
            )
        return ContextUsageSegments(
            percent=f"ctx {percent:.0f}%",
            tokens=tokens,
            bar=bar,
            window_percent=float(percent),
        )

    if has_percent:
        bar = _ctx_bar(
            percent, compact_threshold=_percentage_mode_fraction(compact_settings)
        )
        return ContextUsageSegments(
            percent=f"ctx {percent:.0f}%", bar=f"[{bar}]", window_percent=float(percent)
        )

    if used is not None:
        # No percentage segment to say what a bare "45k" counts.
        return ContextUsageSegments(tokens=f"ctx {_fmt_tokens(used)}")
    return ContextUsageSegments()


def _bar_cap_label(limit: float, trigger: int | None) -> str:
    """Label for the bar's right edge: the compact point or the full limit."""

    if trigger is not None and 0 < trigger < limit:
        return _fmt_tokens(trigger)
    return _fmt_tokens(limit)


def cwd_label(
    cwd: str | Path | None = None,
    *,
    max_path_cells: int | None = None,
) -> str:
    """Return the current working directory as a status-bar segment.

    The path alone, home shortened to ``~``: a path reads as one without a
    label. With ``max_path_cells`` a longer path keeps its END, the part that
    names where you are, behind an ellipsis.
    """

    raw = str(cwd if cwd is not None else Path.cwd())
    if not raw:
        return ""

    home = str(Path.home())
    display = raw
    if raw == home:
        display = "~"
    elif raw.startswith(f"{home}{os.sep}"):
        display = f"~{os.sep}{raw[len(home) + 1 :]}"
    if max_path_cells is not None:
        display = _elide_path_start(display, max_path_cells)
    return display


def _elide_path_start(path: str, max_cells: int) -> str:
    """Keep the longest tail of ``path`` that fits ``max_cells`` with an ellipsis.

    The tail starts at a path separator when one falls inside it, so the
    leftmost directory shown is whole.
    """

    if cell_len(path) <= max_cells:
        return path
    budget = max_cells - len(ELLIPSIS)
    if budget <= 0:
        return truncate_cell_width(path, max_cells)
    tail = ""
    at_separator = ""
    for index in range(len(path) - 1, -1, -1):
        candidate = path[index:]
        if cell_len(candidate) > budget:
            break
        tail = candidate
        if candidate[0] in ("/", "\\"):
            at_separator = candidate
    return f"{ELLIPSIS}{at_separator or tail}"


def format_duration(seconds: float) -> str:
    """Format a short activity duration for status surfaces."""

    seconds = max(0.0, float(seconds))
    if seconds < 10:
        return f"{seconds:.1f}s"
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes, remaining = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m{remaining:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def fit_status_segments(
    segments: list[StatusSegment] | tuple[StatusSegment, ...],
    width: int,
) -> list[str]:
    """Texts of the leading segments that fit on one line (see the records twin)."""

    return [
        segment.text
        for segment in _fit_status_segment_records(segments, width)
    ]


def _fit_status_segment_records(
    segments: list[StatusSegment] | tuple[StatusSegment, ...],
    width: int,
    *,
    separator: str = STATUS_SEPARATOR,
) -> list[StatusSegment]:
    """Keep the longest run of leading segments that fits on one line.

    ``segments`` arrive in priority order, most important first, so a width
    too narrow for all of them drops the least important, one at a time from
    the right. A segment is shown whole or not at all and a dropped segment
    takes its separator with it. One that does not fit ends the bar there
    even when a shorter one after it would fit: a less important segment
    never shows in place of a more important one. (Free-text segments are
    already capped by their providers.)

    Two exceptions:

    - A segment that must not vanish (``min_cells`` set: the notice) is cut
      with an ellipsis to the room left instead of dropped, after dropping
      the segments before it, never the first, until it has at least
      ``min_cells`` cells. Nothing follows it then. The limit: with less
      than ``len(ELLIPSIS) + 1`` cells left beside the first segment it is
      not shown.
    - The bar is never blank: when the FIRST segment alone is wider than
      the line it is cut to the width, ending in an ellipsis from 4 cells
      up and cut bare below that; a double-width first character that
      cannot fit a one-cell line shows as the ellipsis's first dot.
    """

    render_width = coerce_width(width)
    joint = _cell_width(separator)
    shown = [segment for segment in segments if normalize_detail(segment.text)]
    if not shown:
        return []
    fitted: list[StatusSegment] = []
    used = 0
    for segment in shown:
        cost = _cell_width(segment.text) + (joint if fitted else 0)
        if used + cost > render_width:
            break
        fitted.append(segment)
        used += cost
    if not fitted:
        return [_cut_first_segment(shown[0], render_width)]
    keeper = next(
        (segment for segment in shown[len(fitted):] if segment.min_cells is not None),
        None,
    )
    if keeper is None:
        return fitted
    return _fit_with_keeper(fitted, keeper, render_width, joint)


def _fit_with_keeper(
    fitted: list[StatusSegment],
    keeper: StatusSegment,
    width: int,
    joint: int,
) -> list[StatusSegment]:
    """Append a must-not-vanish segment, cut to the room left (see the caller)."""

    def room(run: list[StatusSegment]) -> int:
        used = sum(_cell_width(segment.text) for segment in run)
        return width - used - joint * len(run)

    wanted = min(_cell_width(keeper.text), keeper.min_cells or 0)
    run = list(fitted)
    while len(run) > 1 and room(run) < wanted:
        run.pop()
    space = room(run)
    if space <= len(ELLIPSIS):
        return fitted
    return run + [replace(keeper, text=truncate_cell_width(keeper.text, space))]


def _cut_first_segment(segment: StatusSegment, width: int) -> StatusSegment:
    """The first segment cut to a line it does not fit (never blank)."""

    # Rich pads a double-width character that does not fit the last cell
    # with a space; drop that padding.
    text = truncate_cell_width(segment.text, width).rstrip()
    if not text:
        # A double-width first character cannot be drawn in a one-cell line:
        # show the start of the ellipsis instead.
        text = ELLIPSIS[:width]
    return replace(segment, text=text)


# ----- turn-summary line (rendered into the transcript at turn end) ------- #

TURN_SUMMARY_GLYPH = "❋"
TURN_SUMMARY_GLYPH_ASCII = "*"
_TURN_SUMMARY_SEPARATOR = " · "
_TURN_SUMMARY_SEPARATOR_ASCII = " | "

# context_stats keys that describe the LAST RECORDED turn (stamped by the
# done event) rather than the thread. An errored turn never refreshes them,
# so the summary line must not attribute the previous turn's numbers to it.
TURN_LEVEL_STATS_KEYS = ("tokens_per_second", "cost_usd_last")


def render_turn_summary_text(
    renderer: StatusBarRenderer,
    state: CLIUIState,
    *,
    capabilities: Any,
    context: StatusBarContext | None = None,
    width: int | None = None,
    now: float | None = None,
    ascii_only: bool = False,
) -> str:
    """Render the end-of-turn summary line: glyph + configured segments.

    Reuses the status-bar segment registry and width fitting; the renderer's
    layout holds the turn bar's refs. The join separator differs from the
    live bars (middle dot, quieter); the fitter reserves its own width per
    joint, so the line still fits. Returns "" when no segment produced
    text, in which case nothing should be printed.
    """
    glyph = TURN_SUMMARY_GLYPH_ASCII if ascii_only else TURN_SUMMARY_GLYPH
    separator = (
        _TURN_SUMMARY_SEPARATOR_ASCII if ascii_only else _TURN_SUMMARY_SEPARATOR
    )
    if state.last_turn_outcome == "error":
        # An errored turn produced no fresh turn-level stats: context_stats
        # still carries the PREVIOUS turn's rate and cost, and this line is
        # a permanent transcript record. Strip those keys so tps/cost go
        # silent instead of crediting the old turn's numbers to this one
        # (thread-level stats like context occupancy stay).
        stripped = {
            key: value
            for key, value in (state.context_stats or {}).items()
            if key not in TURN_LEVEL_STATS_KEYS
        }
        state = replace(state, context_stats=stripped)
    render_width = coerce_width(
        width if width is not None else getattr(capabilities, "width", 80)
    )
    body_width = max(1, render_width - _cell_width(glyph) - 1)
    result = renderer.render(
        state,
        capabilities=capabilities,
        context=context,
        width=body_width,
        now=now,
        separator=separator,
    )
    if not result.segments:
        return ""
    return f"{glyph} {separator.join(result.segments)}"


def _context_style_class(percent: float | int | None) -> str:
    """Return style class for context usage based on fill level."""

    if not isinstance(percent, (int, float)):
        return "status"
    if percent >= 95:
        return "status.notice.error"
    if percent >= 80:
        return "status.notice.warning"
    return "status"


def _notice_is_active(
    notice: StatusNotice,
    *,
    now: float,
    default_ttl_seconds: float,
) -> bool:
    ttl_seconds = (
        default_ttl_seconds if notice.ttl_seconds is None else notice.ttl_seconds
    )
    if ttl_seconds <= 0:
        return False
    return now - notice.created_at <= ttl_seconds


def _notice_text(notice: StatusNotice) -> str:
    message = normalize_detail(notice.message)
    if not message:
        return ""
    if notice.level == "error":
        return f"Error: {message}"
    if notice.level == "warning":
        return f"Warning: {message}"
    return message


def _notice_style_class(
    explicit_notice: StatusNotice | None,
    state: CLIUIState,
    *,
    now: float,
    default_ttl_seconds: float,
) -> str:
    if explicit_notice is not None and _notice_is_active(
        explicit_notice,
        now=now,
        default_ttl_seconds=default_ttl_seconds,
    ):
        if explicit_notice.level == "error":
            return "status.notice.error"
        if explicit_notice.level == "warning":
            return "status.notice.warning"
        return "status.accent"
    if state.errors:
        return "status.notice.error"
    return "status.accent"


def _status_fragments(
    segments: list[StatusSegment] | tuple[StatusSegment, ...],
    capabilities: Any,
    separator: str = STATUS_SEPARATOR,
) -> list[tuple[str, str]]:
    fragments: list[tuple[str, str]] = []
    for index, segment in enumerate(segments):
        if index:
            fragments.append(("class:status.separator", separator))
        fragments.extend(_segment_fragments(segment, capabilities))
    return fragments or [("class:status", "")]


def _segment_fragments(
    segment: StatusSegment,
    capabilities: Any,
) -> list[tuple[str, str]]:
    if segment.style_class != "status.activity":
        return [(f"class:{segment.style_class}", segment.text)]
    return _activity_fragments(segment.text, capabilities)


def _activity_fragments(text: str, capabilities: Any) -> list[tuple[str, str]]:
    if not text:
        return []
    frames = {frame for frame in spinner_frames(capabilities) if frame}
    for frame in frames:
        prefix = f"{frame} "
        if text == frame:
            return [("class:status.spinner", text)]
        if text.startswith(prefix):
            return [
                ("class:status.spinner", frame),
                ("class:status", " "),
                ("class:status.accent", text[len(prefix):]),
            ]
    return [("class:status.accent", text)]


def _cell_width(text: str) -> int:
    try:
        return cell_len(str(text or ""))
    except Exception:  # noqa: BLE001 - status rendering must be defensive.
        return len(str(text or ""))


def _first_number(payload: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            return float(value)
    return None


__all__ = [
    "ALL_SEGMENT_KEYS",
    "CWD_PATH_MAX_CELLS",
    "ContextUsageSegments",
    "DEFAULT_NOTICE_TTL_SECONDS",
    "DEFAULT_SEGMENT_KEYS",
    "EXTRA_SEGMENT_KEYS",
    "GROUP_SEGMENT_KEYS",
    "MODEL_MAX_CELLS",
    "NOTICE_MAX_CELLS",
    "NoticeLevel",
    "SCRIPT_REF_PREFIX",
    "SEGMENT_GROUPS",
    "TURN_LEVEL_STATS_KEYS",
    "STATUS_SEPARATOR",
    "ScriptSource",
    "TEXT_REF_PREFIX",
    "THREAD_TITLE_MAX_CELLS",
    "TURN_SUMMARY_GLYPH",
    "TURN_SUMMARY_GLYPH_ASCII",
    "StatusBarContext",
    "StatusBarRender",
    "StatusBarRenderer",
    "StatusNotice",
    "StatusSegment",
    "context_usage_segments",
    "cwd_label",
    "fit_status_segments",
    "format_duration",
    "render_turn_summary_text",
    "select_status_notice",
]
