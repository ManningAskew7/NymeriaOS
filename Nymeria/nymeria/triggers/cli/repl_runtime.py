"""Rich REPL runtime and prompt_toolkit shell.

Moved out of ``app.py`` in Phase 2b of the CLI-modernization plan.
``_RichReplRuntime`` holds the
Rich REPL's live state (busy/notice, the submission queue, slash/form panel
state, hook-approval forms, the autonomous and reconnect background tasks)
and delegates all scroll-region/pinned-footer terminal control to the
``FollowFooterEngine`` it owns (``runtime.footer``, see ``follow_footer.py``).
``_RichReplPromptToolkitShell`` hosts the prompt_toolkit ``Application`` that
drives the composer and key bindings.

``app.py`` re-exports the public names so existing imports keep working;
``CLIApp`` remains the orchestrator and the only production constructor of
these classes.
"""

from __future__ import annotations

import asyncio
import inspect
import math
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import Any, TYPE_CHECKING

from rich.cells import cell_len

from .autonomous import AutonomousStreamMonitor, thread_title_update
from .capabilities import TerminalCapabilities
from .events import (
    DoneEvent,
    ErrorEvent,
    PromptQueueEvent,
    TaskCompletedEvent,
    TurnRewoundEvent,
)
from .command_routing import (
    is_chat_stream_command as _is_chat_stream_command,
    queued_notice as _queued_notice,
)
from .follow_footer import FollowFooterEngine
from .rendering import form_panel
from .rendering.indicator import FRAME_INTERVAL_SECONDS
from .rendering.queued_panel import queued_panel_fragments, queued_panel_height
from .rendering.rich_repl import RichReplRenderer
from .rendering.slash_panel import (
    filter_commands,
    slash_panel_fragments,
    slash_panel_height,
    slash_panel_visible,
)
from .rendering.status_bar import (
    DEFAULT_SEGMENT_KEYS,
    EXTRA_SEGMENT_KEYS,
    SEGMENT_GROUPS,
    StatusBarContext,
    StatusBarRenderer,
    StatusNotice,
    TURN_LEVEL_STATS_KEYS,
    render_turn_summary_text,
)
from .script_segments import ScriptSegmentRunner
from .statusbar_config import (
    DEFAULT_TURN_SEGMENTS,
    StatusBarConfigError,
    StatusBarLayout,
    is_off_ref_list,
    load_statusbar_layout,
    normalize_bar_name,
    normalize_segment_ref,
    save_statusbar_layout,
)
from .state import reduce_stream_event, select_last_assistant_message
from .steering import CANCELLED, SteeringQueue
from .theme import CLITheme, DEFAULT_CLI_THEME, ptk_style
from .transport.disconnected import DISCONNECTED_MESSAGE, is_disconnected_client

if TYPE_CHECKING:
    from prompt_toolkit.formatted_text import StyleAndTextTuples
    from .app import CLIApp, _ReplRenderer


# What the autonomous feed carries for a turn that is running. Any of them on
# the active thread means a background turn holds that thread right now, also
# when its ``task_started`` came before this terminal was listening.
_BACKGROUND_TURN_EVENT_TYPES = frozenset(
    {"task_started", "thinking", "response", "tool_call", "tool_call_delta", "tool_result"}
)


# How long a background turn is still followed after a message sent into it
# took the thread (which proves it over). Its ``task_completed`` trails the
# lock release by a moment and carries the turn's whole reply: rendered after
# the next turn has started, that reply would land in the next turn's. Kept
# near the time a model takes to answer at all: when the belief was wrong
# (nothing was running), this is how long the message's own turn shows late.
_BACKGROUND_END_GRACE_SECONDS = 1.0


def _steerable(submission: Any) -> bool:
    """Whether the backend queue can carry ``submission`` into a running turn.

    It holds text only, and a leading ``@`` may address ANOTHER thread.
    """

    message = str(getattr(submission, "message", "") or "")
    return not getattr(submission, "attachments", None) and not (
        message.lstrip().startswith("@")
    )


def _task_id(event: Any) -> str:
    """The background task an autonomous-feed event belongs to, when it says."""

    task_id = getattr(event, "task_id", "")
    if not task_id:
        raw = getattr(event, "raw", None)
        if isinstance(raw, Mapping):
            task_id = raw.get("task_id") or raw.get("taskId") or ""
    return str(task_id or "")


def _turn_rewound_prompt(event: Any) -> str:
    """Return the refused prompt to restore, for an INTERACTIVE turn_rewound.

    Accepts a normalized ``TurnRewoundEvent``: both transports normalize
    before yielding, and the autonomous monitor normalizes via
    ``decide_autonomous_event``, so that is the only production shape. The
    raw wire ``Mapping`` branch is defensive (an un-normalized dict slipping
    through a future path must still never restore an autonomous prompt).
    Returns "" for any other event, and for AUTONOMOUS refusals: the prompt
    of a TODO/trigger/dream turn must never be pushed into the user's
    composer as if they typed it. Callers gate cheaply on the empty string.
    """
    if isinstance(event, TurnRewoundEvent):
        return "" if event.autonomous else event.prompt.strip()
    if isinstance(event, Mapping) and event.get("type") == "turn_rewound":
        if event.get("autonomous"):
            return ""
        prompt = event.get("prompt")
        return prompt.strip() if isinstance(prompt, str) else ""
    return ""


_RICH_REPL_COMPOSER_MAX_HEIGHT = 6
# How long the Escape KEY waits for a second key to make a chord (Escape
# then Enter, Ctrl-X then Ctrl-E) before a bare-Escape binding fires: stop
# the turn, cancel a form. prompt_toolkit's default is a full second, on top
# of the half second its input layer already holds a lone ESC byte to rule
# out an escape sequence. That first wait is left alone on purpose: the
# terminal answers cursor-position requests with ESC sequences during every
# turn, and a shorter wait would let one split by a slow link read as
# Escape and stop the turn.
_KEY_CHORD_TIMEOUT_SECONDS = 0.5
# Cadence of the in-transcript elapsed timer on live (running) tool rows.
_TOOL_ROW_TICK_SECONDS = 1.0
# How often the Rich REPL re-probes a saved-but-unreachable backend so it can
# auto-reconnect once the backend comes up (e.g. CLI started before the API).
_RECONNECT_POLL_INTERVAL_SECONDS = 3.0


class _RichReplRuntime:
    """Runtime services that only exist for the scrollback-native Rich REPL."""

    def __init__(
        self,
        *,
        app: "CLIApp",
        renderer: RichReplRenderer,
        capabilities: TerminalCapabilities,
    ) -> None:
        self.app = app
        self.renderer = renderer
        self.capabilities = capabilities
        self.status_bar_renderer = StatusBarRenderer()
        self.under_status_bar_renderer = StatusBarRenderer()
        # Third segment surface: the end-of-turn summary line printed into
        # the transcript (the "turn" bar of the statusbar layout). The source
        # callback reads the live layout at call time, so one bind suffices.
        self.turn_summary_bar_renderer = StatusBarRenderer()
        renderer.turn_summary_source = self._turn_summary_text
        self._statusbar_layout = StatusBarLayout()
        self._script_runner: ScriptSegmentRunner | None = None
        self.footer = FollowFooterEngine(
            renderer_getter=lambda: self.renderer,
            capabilities=capabilities,
            scroll_region_flag=lambda: bool(
                getattr(app.runtime_config, "rich_scroll_region", False)
            ),
            footer_height=self.footer_height,
            composer_input_height=self.composer_input_height,
            rebuild_header=app._render_current_header,
            console_getter=lambda: app.state.console,
        )
        # Live tool rows: the renderer needs the engine's pinned geometry to
        # rewrite still-visible running rows in place (print-on-call + flip),
        # and EVERY console that prints into the transcript region must feed
        # the shared line counter (the app console carries slash-command,
        # form, and header output) or flips would target the wrong row.
        renderer.live_row_context = self.footer.live_row_context
        renderer.attach_transcript_console(app.state.console)
        self._tool_row_ticker_task: asyncio.Task[None] | None = None
        self.composer_controller: Any | None = None
        self._busy = False
        self._status_notice: StatusNotice | None = None
        self._autonomous_client_id = f"cli-{uuid.uuid4().hex}"
        self._autonomous_task: asyncio.Task[None] | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._pending_submissions: deque[Any] = deque()
        # Messages handed to the backend while a turn runs (steering.py), and
        # the thread the rendered turn is on.
        self.steering = SteeringQueue(
            restore_texts=self.restore_texts_to_composer,
            set_notice=lambda message, level: self.set_status_notice(
                message, level=level
            ),
            on_change=self._on_steering_change,
        )
        self._turn_thread_id: str | None = None
        # How many turns have been opened in the transcript: the number a
        # turn is given when it opens says later whether it is still the
        # newest one there (see ``end_open_turn``).
        self._turns_opened = 0
        # Streams on screen whose request holds a thread right now, each
        # with the thread it holds (the user can switch away mid-turn).
        self._holder_streams: dict[object, str] = {}
        # The background turn the autonomous feed is rendering, as (thread
        # id, task id), and what stands in for its stream among the holders
        # (see ``background_turn_live``).
        self._background_turn: tuple[str, str] | None = None
        self._background_stream = object()
        self._background_end_timer: asyncio.TimerHandle | None = None
        self.current_turn_task: asyncio.Task[bool] | None = None
        # In-flight stop request (backlog #11): repeat Ctrl-C presses while a
        # stop is pending must not schedule duplicate backend stop calls.
        self._stop_task: asyncio.Task[None] | None = None
        # In-flight recall of the queue (Down in the composer): a repeat
        # press while one is out must not start a second.
        self._recall_task: asyncio.Task[None] | None = None
        self._slash_panel_filter_text = ""
        self._slash_panel_match_count = 0
        self._slash_panel_selected_index = 0
        self._active_form: form_panel.FormSpec | None = None
        self._form_state: form_panel.FormState | None = None
        # A half-typed chat message stashed when a form takes the composer
        # (text, cursor), restored when the form session ends. Forms opened
        # by events (hook approvals, consent prompts) land mid-typing; the
        # composer is the only text buffer, so without this the form EATS
        # the draft (the hermes snapshot idiom).
        self._chat_draft: tuple[str, int] | None = None
        # record_id of the require_approval hold whose decision form is open.
        self._pending_hook_approval_record: str | None = None
        self._pending_fallback_prompt_record: str | None = None
        self._autonomous_monitor = AutonomousStreamMonitor(
            client_getter=lambda: self.app._client,
            user_id_getter=lambda: self.app.state.user_id,
            thread_id_getter=lambda: self.app.state.thread_id,
            client_id=self._autonomous_client_id,
            apply_event=self._apply_autonomous_event,
            set_notice=lambda message, level, ttl_seconds: self.set_status_notice(
                message,
                level=level,
                ttl_seconds=ttl_seconds,
            ),
            on_stream_lost=lambda: self.end_background_turn(lost_sight=True),
        )
        self.apply_statusbar_layout(load_statusbar_layout())

    @property
    def busy(self) -> bool:
        return self._busy

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.invalidate()

    @property
    def queued_count(self) -> int:
        return len(self.steering.pending) + len(self._pending_submissions)

    def queue_submission(self, submission: Any) -> None:
        self._pending_submissions.append(submission)
        self.set_status_notice(_queued_notice(self.queued_count))

    def note_turn_started(self) -> None:
        """A turn is about to render on the active thread."""

        self._turn_thread_id = self.app.state.thread_id
        self.steering.turn_started()

    def note_turn_opened(self) -> int:
        """A request is about to add its turn to the transcript: its number."""

        self._turns_opened += 1
        return self._turns_opened

    def stream_took_thread(
        self, stream: object, thread_id: str, *, dispatched: bool = False
    ) -> None:
        """A stream on screen said its request took the thread it ran on.

        ``thread_id`` is the thread the request was sent to. ``dispatched``:
        the backend ran it on ANOTHER one (``/quick``, a thread mention),
        which this terminal does not follow. Otherwise that thread was free
        to take, so a background turn still believed live there is over.
        """

        if dispatched:
            return
        self._holder_streams[stream] = thread_id
        turn = self._background_turn
        if turn is not None and turn[0] == thread_id:
            self.end_background_turn()

    def stream_ended(self, stream: object) -> None:
        self._holder_streams.pop(stream, None)

    @property
    def background_turn_live(self) -> bool:
        """The feed is rendering a background turn on the active thread.

        A turn nobody at this terminal sent (a TODO, a trigger, a credential
        request completing) holds its thread like any other, and the backend
        queues a message typed meanwhile behind it. So that message is
        steered, as it is into a turn sent from here. Sent as a turn of its
        own it would be echoed before the running turn has read it, and its
        stream would replay the output the feed already renders.

        This is a belief: the feed's ``task_completed`` is the only word
        that the turn is over, and it can be missed. Still believed live
        after the turn ended, a steered message takes the idle thread, which
        proves the turn over (``_on_steering_change``), as does a stop the
        backend answers with nothing running or another task's output on
        the feed. Not yet known to be live, a request sent on the idle path
        is queued behind it and its mirror is left unrendered
        (``app._render_message_stream``).
        """

        turn = self._background_turn
        return turn is not None and turn[0] == self.app.state.thread_id

    @property
    def turn_on_screen(self) -> bool:
        """A turn is rendering that a message typed now queues behind."""

        return self._busy or self.background_turn_live

    def waits_for_background_turn(self, submission: Any) -> bool:
        """Whether ``submission`` is held for the background turn on screen.

        A plain message is: it is steered into that turn, or waits here for
        the moment it cannot go (an earlier one is unanswered, a stop or a
        recall is out). What the backend queue cannot carry is not. No turn
        sent from here is on screen whose end would send it, and the feed's
        word that the background turn ended can be missed, so it goes now
        as a turn of its own (the backend queues or dispatches it). Behind
        something already waiting here, it waits too.
        """

        return (
            bool(self._pending_submissions)
            or _steerable(submission)
            or self._winding_down()
        )

    def holds_local_queue_for_background_turn(self) -> bool:
        """Whether what waits here stays put while a background turn is live.

        The other side of ``waits_for_background_turn``, asked whenever
        something else would send the local queue on (a request's stream
        ending, a recall settling): the oldest waiting message goes now only
        if it never was waiting for that turn.
        """

        if not (self.background_turn_live and self._pending_submissions):
            return False
        return _steerable(self._pending_submissions[0]) or self._winding_down()

    def _winding_down(self) -> bool:
        """A stop or a recall is out: nothing new is sent until it settles."""

        return (
            self.steering.paused
            or _pending(self._stop_task)
            or _pending(self._recall_task)
        )

    def _note_background_turn(self, event: Any) -> None:
        """The feed delivered ``event`` for the active thread."""

        if getattr(event, "type", "") not in _BACKGROUND_TURN_EVENT_TYPES:
            return
        thread_id = self.app.state.thread_id
        if any(
            held == thread_id
            for stream, held in self._holder_streams.items()
            if stream is not self._background_stream
        ):
            # A request sent from here holds this thread, so no background
            # turn does: this is a straggler of one that already ended.
            return
        task_id = _task_id(event)
        turn = self._background_turn
        if turn is not None and turn[0] == thread_id:
            if task_id and task_id != turn[1]:
                # Another task's output. A thread has one holder, so the
                # turn tracked until now is over, reported or not.
                self._background_turn = (thread_id, task_id)
            return
        self._background_turn = (thread_id, task_id)
        self._holder_streams[self._background_stream] = thread_id
        self.note_turn_started()
        self.invalidate()

    def _note_background_task_completed(self, event: TaskCompletedEvent) -> None:
        turn = self._background_turn
        if turn is None:
            return
        task_id = _task_id(event)
        if task_id and turn[1] and task_id != turn[1]:
            return  # another task's end: the tracked turn is still running
        self.end_background_turn()

    def end_background_turn(self, *, lost_sight: bool = False) -> None:
        """The tracked background turn is over, or can no longer be followed.

        Over: the feed said it completed, a message steered into it took the
        thread, or a stop found nothing running. ``lost_sight``: it may
        still be running, but its completion can no longer arrive here (the
        feed dropped or was replaced, the active thread or user changed).
        Either way what was steered into it is settled now, the way a turn
        sent from here settles its own.
        """

        self._cancel_background_end_timer()
        if self._background_turn is None:
            return
        self._background_turn = None
        self._holder_streams.pop(self._background_stream, None)
        if lost_sight:
            self.steering.lost_sight_of_turn()
        self.app._settle_after_background_turn(self.renderer, runtime=self)
        self.invalidate()

    def steer_submission(self, submission: Any) -> bool:
        """Send a mid-turn message to the backend so the running turn absorbs it.

        The turn picks it up at its next tool boundary instead of after it
        ends. False means the message has to wait in the local queue:

        - no turn is rendering on the active thread to show it being absorbed
        - nothing on screen has proved it holds that thread (see
          ``_rendered_turn_holds_thread``)
        - an earlier message already waits locally and must not be overtaken
        - an earlier message sent this way has no answer yet (it goes on once
          that answer is in: ``_steer_what_waited``)
        - it carries attachments (the backend queue holds text only)
        - it leads with ``@``, which the backend may dispatch to ANOTHER thread
        - the client has no backend queue, or a stop is winding the turn down
        - the queue is being taken back to the composer (``_recall_queued``):
          what waits locally is part of that, and what is typed meanwhile
          goes on once it is done
        """

        if self._pending_submissions:
            return False
        return self._steer(submission)

    def _steer(self, submission: Any) -> bool:
        message = str(getattr(submission, "message", "") or "")
        if (
            not self.turn_on_screen
            or _pending(self._recall_task)
            or self.steering.unanswered
            or not _steerable(submission)
            or self.app.state.thread_id != self._turn_thread_id
            or not self._rendered_turn_holds_thread()
        ):
            return False
        if not self.steering.send(
            self.app._client,
            message,
            thread_id=self.app.state.thread_id,
            user_id=self.app.state.user_id,
        ):
            return False
        self.set_status_notice(_queued_notice(self.queued_count))
        return True

    def _rendered_turn_holds_thread(self) -> bool:
        """Whether a turn on screen is the one a new message queues behind.

        Only that turn's stream reports what it absorbs, and only its own
        word proves it is that turn: the marker a stream carries once its
        request has taken the thread (``PROMPT_QUEUE_PROMOTED``, noted in
        ``stream_took_thread``). Without it the request may not have
        reached the backend yet, may be waiting for the thread, may be
        queued behind another client's turn and mirroring it (the holder
        closes that stream before it picks up anything newer), or may be a
        command the backend answers without a turn (``/compact``, which
        takes no lock: a message sent now would run beside it). A turn
        dispatched to another thread (``/quick``, a thread mention) holds
        that thread, not this one, and is never among the holders
        (``stream_took_thread``). In each case the message waits and runs
        next. A background turn the feed renders is among them
        (``background_turn_live``). A turn left running on a thread the
        user has switched away from holds that thread, not the active one.
        """

        return self.app.state.thread_id in self._holder_streams.values()

    def next_queued_submission(self) -> Any | None:
        if not self._pending_submissions:
            return None
        submission = self._pending_submissions.popleft()
        self.invalidate()
        return submission

    def drain_pending_submissions(self) -> list[str]:
        """Pop every queued submission and return its text as typed (FIFO).

        The stop path (backlog #16) and the recall key hand queued messages
        back to the user instead of letting the turn's submission chain
        auto-send them when it drains the queue. The typed text is what
        goes back, not the parsed message: parsing strips ``@file`` tokens
        into attachments, and a message returned without them would be
        resent without its files.
        """
        drained = [typed_text(submission) for submission in self._pending_submissions]
        self._pending_submissions.clear()
        self.clear_queued_notice_if_idle()
        self.invalidate()
        return drained

    def take_pending_submissions(self, submissions: list[Any]) -> list[str]:
        """Take these submissions out of the local queue; their typed texts."""

        taken = [
            submission
            for submission in submissions
            if any(submission is queued for queued in self._pending_submissions)
        ]
        self._pending_submissions = deque(
            queued
            for queued in self._pending_submissions
            if not any(queued is submission for submission in taken)
        )
        self.clear_queued_notice_if_idle()
        self.invalidate()
        return [typed_text(submission) for submission in taken]

    def clear_status_notice(self, message: str) -> None:
        """Drop the status notice if it still reads ``message``."""

        if self._status_notice is not None and self._status_notice.message == message:
            self._status_notice = None
            self.invalidate()

    def restore_texts_to_composer(self, texts: list[str]) -> int:
        """Append restored prompt texts to the composer, `---` separated.

        Preserves anything already drafted. Returns how many texts were
        restored (0 when there is nothing to restore or no composer yet).

        While a form owns the composer its text is the form's input, and
        ``close_form`` puts the stashed chat draft back over it. The texts
        then join that stash and show when the form closes.
        """
        cleaned = [text.strip() for text in texts if text and text.strip()]
        if not cleaned:
            return 0
        controller = self.composer_controller
        buffer = getattr(getattr(controller, "text_area", None), "buffer", None)
        if buffer is None:
            return 0
        joined = "\n---\n".join(cleaned)
        in_form = self._active_form is not None
        existing = (self._chat_draft or ("", 0))[0] if in_form else buffer.text
        text = f"{existing}\n---\n{joined}" if existing.strip() else joined
        if in_form:
            self._chat_draft = (text, len(text))
        else:
            buffer.text = text
            buffer.cursor_position = len(text)
        self.invalidate()
        return len(cleaned)

    def clear_queued_notice_if_idle(self) -> None:
        if (
            self._status_notice is not None
            and self._status_notice.message.startswith("Queued message")
        ):
            self._status_notice = None
            self.invalidate()

    def _cancel_background_end_timer(self) -> None:
        timer, self._background_end_timer = self._background_end_timer, None
        if timer is not None:
            timer.cancel()

    def _on_steering_change(self) -> None:
        if (
            self._background_turn is not None
            and self._background_end_timer is None
            and self.steering.took_thread(self._background_turn[0])
        ):
            # A message sent into the background turn took the thread
            # instead, so that turn is over. Its end is usually still on its
            # way down the feed (see the grace constant): wait for it
            # briefly, then settle without it.
            self._background_end_timer = asyncio.get_running_loop().call_later(
                _BACKGROUND_END_GRACE_SECONDS, lambda: self.end_background_turn()
            )
        self._steer_what_waited()
        self._sync_queued_notice()

    def steer_what_waited(self) -> None:
        """Something else was about to send the local queue on, and held.

        What waits here for the background turn may be able to go into it
        now. Nothing else would try again before that turn ends, and if the
        belief in it is wrong, a message that takes the thread is what
        proves it.
        """

        self._steer_what_waited()

    def _steer_what_waited(self) -> None:
        """Send the local queue on, oldest first, once nothing sent is unanswered.

        At most one goes per answer, so they reach the backend in the order
        they were typed. The first that cannot go this way stops the rest.
        """

        while self._pending_submissions and not self.steering.unanswered:
            if not self._steer(self._pending_submissions[0]):
                return
            self._pending_submissions.popleft()

    def _sync_queued_notice(self) -> None:
        """A steered message landed or came back: keep a showing count true."""

        notice = self._status_notice
        if notice is not None and notice.message.startswith("Queued message"):
            if self.queued_count:
                self.set_status_notice(_queued_notice(self.queued_count))
                return
            self._status_notice = None
        self.invalidate()

    def set_status_notice(
        self,
        message: str,
        *,
        level: str = "info",
        ttl_seconds: float | None = None,
    ) -> None:
        self._status_notice = StatusNotice(
            message=message,
            level=level if level in {"info", "warning", "error"} else "info",
            created_at=time.monotonic(),
            ttl_seconds=ttl_seconds,
        )
        self.invalidate()

    def bind_application(self, application: Any, composer_controller: Any) -> None:
        self.composer_controller = composer_controller
        self.footer.bind_application(application)

    def note_atomic_repaint_support(self, supported: bool | None) -> None:
        """Record whether a burst of terminal writes paints as one frame.

        Resolved once by CLI startup (`app.py::_resolve_atomic_repaint`),
        before any startup I/O, because the probe behind it reads the
        terminal's reply off stdin and would otherwise swallow whatever the
        user typed while the backend connected. The verdict gates
        float-phase timer ticks (`FollowFooterEngine.float_tick_would_blink`).
        """

        self.footer.note_atomic_repaint_support(supported)

    # ----- follow-footer engine delegation (see follow_footer.py) ------- #
    # The engine owns the prompt_toolkit Application handle, the render
    # lock, and all scroll-region/pinned-footer/resize state. These thin
    # delegates keep the runtime as the single facade production callers
    # and the prompt_toolkit shell talk to.

    @property
    def application(self) -> Any | None:
        return self.footer.application

    @application.setter
    def application(self, value: Any | None) -> None:
        self.footer.application = value

    @property
    def render_lock(self) -> threading.RLock:
        return self.footer.render_lock

    def terminal_width(self) -> int:
        return self.footer.terminal_width()

    def terminal_height(self) -> int:
        return self.footer.terminal_height()

    def terminal_size(self) -> tuple[int, int]:
        return self.footer.terminal_size()

    def scroll_region_enabled(self) -> bool:
        return self.footer.scroll_region_enabled()

    def footer_is_visible(self) -> bool:
        return self.footer.footer_is_visible()

    def pinned_footer_active(self) -> bool:
        return self.footer.pinned_footer_active()

    def footer_height_is_known(self) -> bool:
        return self.footer.footer_height_is_known()

    def save_follow_footer_transcript_cursor(self) -> bool:
        return self.footer.save_follow_footer_transcript_cursor()

    def prepare_follow_footer_render(self) -> None:
        self.footer.prepare_follow_footer_render()

    def finish_follow_footer_render(self) -> None:
        self.footer.finish_follow_footer_render()

    def reset_follow_footer(self, *, prepare_shell_cursor: bool = False) -> None:
        self.footer.reset_follow_footer(prepare_shell_cursor=prepare_shell_cursor)

    def install_resize_handler(self) -> None:
        self.footer.install_resize_handler()

    def uninstall_resize_handler(self) -> None:
        self.footer.uninstall_resize_handler()

    def handle_terminal_resize(self) -> None:
        self.footer.handle_terminal_resize()

    def schedule_resize_redraw(self) -> None:
        self.footer.schedule_resize_redraw()

    async def render_above_prompt(self, callback: Callable[[], Any]) -> Any:
        return await self.footer.render_above_prompt(callback)

    async def render_event_above_prompt(self, event: Any) -> None:
        await self.footer.render_event_above_prompt(event)
        self._ensure_tool_row_ticker()
        if isinstance(event, PromptQueueEvent) and event.kind == "prompt_injected":
            # The transcript now shows what the turn absorbed; a steered
            # message among it stops being listed as queued.
            self.steering.note_injected(event.prompt_ids)
        # A refusal rewind (backlog #105) removed the refused exchange
        # server-side; the reducer trims the local transcript and the refused
        # prompt is handed back to the composer so the user can edit and
        # resend it. Nothing is auto-resent (the user asked for no auto
        # anything). Best-effort: no composer yet means nothing to restore.
        prompt = _turn_rewound_prompt(event)
        if prompt:
            self.restore_texts_to_composer([prompt])

    def turn_open_on_screen(self) -> bool:
        """The transcript's last reply is still marked as being written.

        That mark is what the activity indicator reads, so it has to come
        off when the turn is over, whichever way it ended.
        """

        message = select_last_assistant_message(self.renderer.state)
        return message is not None and message.status == "streaming"

    async def end_open_turn(self, *events: Any, opened: int | None = None) -> bool:
        """End a turn no stream will end, by rendering ``events`` as its last.

        For a turn whose own ending cannot arrive: its stream or its
        rendering raised, or a stop found nothing running behind it. False
        when there was no turn to end, and then nothing is rendered.

        Events land on the transcript's LAST reply, so a caller ending one
        particular turn passes the number ``note_turn_opened`` gave it. If
        another turn has opened since (a command rendering beside it), the
        last reply is that turn's and is left alone. So is the reply of a
        background turn the feed is rendering, which the feed ends.

        When an event cannot be rendered it still reaches the state. The
        failure that ended the turn may be the terminal refusing a write,
        and it then refuses this one as well.
        """

        if opened is not None and (
            opened != self._turns_opened or self.background_turn_live
        ):
            return False
        if not self.turn_open_on_screen():
            return False
        for event in events:
            before = self.renderer.state
            try:
                await self.render_event_above_prompt(event)
            except Exception:  # noqa: BLE001 - the turn ends whatever the terminal does.
                if self.renderer.state is before:
                    self.renderer.state = reduce_stream_event(
                        before, event, now=time.monotonic()
                    )
        self.invalidate()
        return True

    def _ensure_tool_row_ticker(self) -> None:
        """Start the elapsed-timer tick while live running tool rows exist."""

        task = self._tool_row_ticker_task
        if task is not None and not task.done():
            return
        if not self.renderer.has_live_tool_rows():
            return
        try:
            self._tool_row_ticker_task = asyncio.create_task(
                self._tool_row_ticker_loop(),
                name="NymeriaCLIToolRowTicker",
            )
        except RuntimeError:
            self._tool_row_ticker_task = None

    async def _tool_row_ticker_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(_TOOL_ROW_TICK_SECONDS)
                renderer = self.renderer
                if not renderer.has_live_tool_rows():
                    return
                # Settle any debounced resize first, mirroring
                # render_event_above_prompt: a tick must never rewrite rows
                # against pre-resize geometry the redraw is about to
                # rebuild.
                await self.footer.settle_pending_resize()
                if self.footer.float_tick_would_blink():
                    # Terminal without synchronized output, footer still
                    # floating: skip the tick (prune only, no writes) so the
                    # pre-pin timer never blinks the footer. Completion
                    # flips still land; the timer starts at the pin.
                    renderer.prune_live_tool_rows()
                    continue
                if self.footer.live_row_context() is None:
                    # Nothing paintable (no cursor knowledge yet, or the
                    # geometry gate is off): a dead-context tick writes
                    # nothing, so run it OUTSIDE a render window to clear
                    # stale slots without paying erase + CPR + repaint.
                    renderer.render_running_tick(time.monotonic())
                    continue
                # Float-phase ticks are safe again: the render window
                # repaints the pt layout synchronously inside its
                # synchronized-output bracket, so a tick no longer blinks
                # the footer while it floats.
                await self.footer.render_above_prompt(
                    partial(renderer.render_running_tick, time.monotonic())
                )
        finally:
            # Only release our own handle: a stop + immediate re-ensure can
            # have started a successor before this cancellation lands.
            if self._tool_row_ticker_task is asyncio.current_task():
                self._tool_row_ticker_task = None

    def stop_tool_row_ticker(self) -> None:
        task = self._tool_row_ticker_task
        self._tool_row_ticker_task = None
        if task is not None and not task.done():
            task.cancel()

    async def stop_tool_row_ticker_async(self) -> None:
        task = self._tool_row_ticker_task
        self.stop_tool_row_ticker()
        if task is not None and not task.done():
            with suppress(asyncio.CancelledError):
                await task

    async def render_from_screen_top(self, callback: Callable[[], Any]) -> Any:
        return await self.footer.render_from_screen_top(callback)

    async def redraw(self, *, rebuild_scrollback: bool = False) -> None:
        await self.footer.redraw(rebuild_scrollback=rebuild_scrollback)

    def invalidate(self) -> None:
        self.footer.invalidate()

    def exit(self) -> None:
        self.footer.exit()

    def bottom_toolbar(self):
        """Return prompt_toolkit toolbar fragments for the live Rich prompt."""

        return list(self.status_fragments())

    def status_fragments(self) -> "StyleAndTextTuples":
        return list(
            self.status_bar_renderer.render_fragments(
                self.renderer.state,
                capabilities=self.capabilities,
                context=self._status_context(),
                width=self.terminal_width(),
                now=time.monotonic(),
            )
        )

    # ----- configurable status bars (backlog #53, Phase 4) -------------- #

    @property
    def statusbar_layout(self) -> StatusBarLayout:
        return self._statusbar_layout

    def apply_statusbar_layout(self, layout: StatusBarLayout) -> None:
        """Apply a persisted layout to all three bars and the script runner."""

        self._statusbar_layout = layout
        self.status_bar_renderer.set_layout(layout.top)
        self.under_status_bar_renderer.set_layout(layout.under_prompt)
        self.turn_summary_bar_renderer.set_layout(layout.turn_refs())
        commands = layout.script_commands()
        if commands:
            self._ensure_script_runner().set_commands(commands)
        elif self._script_runner is not None:
            self._script_runner.set_commands(())
        self.invalidate()

    def _turn_summary_text(self, state: Any) -> str:
        """Render the end-of-turn summary line for the current turn layout."""

        if not self._statusbar_layout.turn_refs():
            return ""
        return render_turn_summary_text(
            self.turn_summary_bar_renderer,
            state,
            capabilities=self.capabilities,
            context=self._status_context(),
            width=self.terminal_width(),
            ascii_only=not bool(
                getattr(self.capabilities, "unicode_enabled", False)
            ),
        )

    def under_status_visible(self) -> bool:
        return bool(self._statusbar_layout.under_prompt)

    def under_status_height(self) -> int:
        return 1 if self.under_status_visible() else 0

    def under_status_fragments(self) -> "StyleAndTextTuples":
        return list(
            self.under_status_bar_renderer.render_fragments(
                self.renderer.state,
                capabilities=self.capabilities,
                context=self._status_context(),
                width=self.terminal_width(),
                now=time.monotonic(),
            )
        )

    def _ensure_script_runner(self) -> ScriptSegmentRunner:
        if self._script_runner is None:
            self._script_runner = ScriptSegmentRunner(
                snapshot_provider=self._script_snapshot,
                on_update=self.invalidate,
            )
            self.status_bar_renderer.set_script_source(self._script_runner.lookup)
            self.under_status_bar_renderer.set_script_source(
                self._script_runner.lookup
            )
            self.turn_summary_bar_renderer.set_script_source(
                self._script_runner.lookup
            )
        return self._script_runner

    def _script_snapshot(self) -> dict[str, Any]:
        """JSON-safe CLI state snapshot piped to ``script:`` segments."""

        state = self.renderer.state
        context = self._status_context()
        usage = state.session_usage
        return {
            "model": {"display_name": context.model},
            "workspace": {"current_dir": str(context.cwd or "")},
            "thread": {
                "id": str(self.app.state.thread_id or ""),
                "label": context.thread_label,
            },
            "connection": {
                "label": context.connection_label,
                "disconnected": context.disconnected,
            },
            "busy": context.busy,
            "context_stats": dict(state.context_stats or {}),
            "session_usage": {
                "total_input": usage.total_input,
                "total_output": usage.total_output,
                "turn_count": usage.turn_count,
            },
        }

    def stop_script_segments(self) -> None:
        if self._script_runner is not None:
            self._script_runner.stop()

    async def stop_script_segments_async(self) -> None:
        if self._script_runner is not None:
            await self._script_runner.stop_async()

    def prompt_fragments(self, prompt: str | None = None):
        label = str(prompt or ("Busy: " if self._busy else "You: "))
        prompt_style = "class:prompt.busy" if self._busy else "class:prompt"
        return list(self.status_fragments()) + [("", "\n"), (prompt_style, label)]

    def status_text(self) -> str:
        return self.status_bar_renderer.render_text(
            self.renderer.state,
            capabilities=self.capabilities,
            context=self._status_context(),
            width=self.terminal_width(),
            now=time.monotonic(),
        )

    def _status_context(self) -> StatusBarContext:
        return StatusBarContext(
            connection_label=self.app._status_connection_label(),
            thread_label=self._thread_label(),
            model=self._model_label(),
            disconnected=is_disconnected_client(self.app._client),
            reasoning_label=self.app._repl_reasoning_label,
            cwd=Path.cwd(),
            queued_count=self.queued_count,
            notice=self._status_notice,
            busy=self._busy,
            compact_settings=self.app._compact_settings(),
            connection_unhealthy=self.app._status_connection_unhealthy(),
        )

    def prompt_kwargs(self) -> dict[str, Any]:
        return {
            "refresh_interval": FRAME_INTERVAL_SECONDS,
            "style": _repl_prompt_style(self.capabilities, theme=self.app.theme),
        }

    def _thread_label(self) -> str:
        if self.app._repl_thread_label:
            return self.app._repl_thread_label
        if not self.app.thread_has_started:
            return "new thread"
        with suppress(Exception):
            return self.app.state.get_thread_title()
        return self.app.state.thread_id

    def _model_label(self) -> str:
        # An explicit /model override wins everywhere.
        if self.app._repl_model_label:
            return self.app._repl_model_label
        # Disconnected: no backend to report a model. Show nothing rather than
        # the client's local Settings default (dev-todo #37).
        if is_disconnected_client(self.app._client):
            return ""
        # Remote (thin client, no in-process agent): the model is backend state.
        # Report the fetched header-snapshot model; never the local default.
        if self.app.state.agent is None:
            snapshot = self.app._header_snapshot
            if snapshot is not None and snapshot.model:
                return snapshot.model
            return ""
        # Local-agent mode (slim): the in-process Settings model is authoritative.
        with suppress(Exception):
            return self.app.state.get_effective_model()
        return ""

    def composer_input_height(self) -> int:
        controller = self.composer_controller
        if controller is None:
            return 1
        buffer = getattr(getattr(controller, "text_area", None), "buffer", None)
        text = str(getattr(buffer, "text", "") or "")
        prompt_width = 0
        with suppress(Exception):
            prompt_width = sum(
                cell_len(fragment)
                for _style, fragment in controller.prompt_fragments()
            )
        content_width = max(1, self.terminal_width() - prompt_width)
        height = 0
        for line in text.split("\n"):
            cells = cell_len(line)
            height += max(1, math.ceil(cells / content_width))
        return max(1, min(_RICH_REPL_COMPOSER_MAX_HEIGHT, height))

    def footer_height(self) -> int:
        return (
            self.composer_input_height()
            + 4
            + self.under_status_height()
            + self.slash_panel_height()
            + self.form_height()
            + self.queued_panel_height()
        )

    # ----- Queued-prompt panel (see rendering/queued_panel.py) ---------- #

    def _queued_entries(self) -> tuple[Any, ...]:
        # Steered messages first: nothing is steered while a message waits
        # locally (steer_submission), so they are always the older ones.
        return (*self.steering.pending, *self._pending_submissions)

    def queued_panel_visible(self) -> bool:
        return self.queued_count > 0

    def queued_panel_height(self) -> int:
        return queued_panel_height(self._queued_entries())

    def queued_panel_fragments(self) -> list[Any]:
        return list(
            queued_panel_fragments(
                self._queued_entries(),
                width=self.terminal_width(),
            )
        )

    def _composer_text(self) -> str:
        controller = self.composer_controller
        if controller is None:
            return ""
        buffer = getattr(getattr(controller, "text_area", None), "buffer", None)
        return str(getattr(buffer, "text", "") or "")

    def slash_panel_visible(self) -> bool:
        if self.form_is_active():
            return False
        return slash_panel_visible(self._composer_text())

    def slash_panel_height(self) -> int:
        if not self.slash_panel_visible():
            return 0
        return slash_panel_height(self._composer_text(), self.app.registry)

    def slash_panel_fragments(self):
        self._sync_slash_panel_selection()
        return list(
            slash_panel_fragments(
                self._composer_text(),
                self.app.registry,
                width=self.terminal_width(),
                selected_index=self._slash_panel_selected_index,
            )
        )

    def slash_panel_selectable(self) -> bool:
        if self.form_is_active():
            return False
        return bool(self._sync_slash_panel_selection())

    def move_slash_panel_selection(self, delta: int) -> bool:
        matches = self._sync_slash_panel_selection()
        if not matches:
            return False
        self._slash_panel_selected_index = (
            self._slash_panel_selected_index + delta
        ) % len(matches)
        self.invalidate()
        return True

    def accept_slash_panel_selection(self, buffer: Any) -> bool:
        """Fill the composer with the selected row.

        A row that takes arguments or has subcommands gets the trailing
        space, so the next keystroke is the argument (and the panel moves
        on to the subcommands); a row complete as typed gets none.
        """
        matches = self._sync_slash_panel_selection()
        if not matches:
            return False
        row = matches[self._slash_panel_selected_index]
        selected = f"{row.text} " if row.takes_input else row.text
        buffer.text = selected
        buffer.cursor_position = len(selected)
        self.invalidate()
        return True

    def slash_panel_selection_needs_input(self) -> bool:
        """Whether the selected row's command needs typed input to run."""
        matches = self._sync_slash_panel_selection()
        if not matches:
            return False
        return matches[self._slash_panel_selected_index].on_enter == "args"

    def _sync_slash_panel_selection(self) -> list[Any]:
        text = self._composer_text()
        matches = filter_commands(text, self.app.registry)
        if text != self._slash_panel_filter_text:
            self._slash_panel_filter_text = text
            self._slash_panel_selected_index = 0
        if len(matches) != self._slash_panel_match_count:
            self._slash_panel_match_count = len(matches)
        if not matches:
            self._slash_panel_selected_index = 0
            return []
        self._slash_panel_selected_index = max(
            0,
            min(self._slash_panel_selected_index, len(matches) - 1),
        )
        return matches

    # ----- Interactive config form (see rendering/form_panel.py) -------- #

    def form_is_active(self) -> bool:
        return self._active_form is not None

    def form_visible(self) -> bool:
        return self._active_form is not None and self._form_state is not None

    def form_tab_enabled(self) -> bool:
        return self._active_form is not None and len(self._active_form.tabs) > 1

    def active_field_is_checkbox(self) -> bool:
        if self._active_form is None or self._form_state is None:
            return False
        return form_panel.active_field_is_checkbox(self._active_form, self._form_state)

    def form_has_navigable_list(self) -> bool:
        """True while the active step has an option list for Up/Down to drive."""

        if self._active_form is None or self._form_state is None:
            return False
        return form_panel.has_navigable_list(self._active_form, self._form_state)

    def active_field_label(self) -> str:
        """Label of the open form's composer-fed text field, or ""."""

        return form_panel.active_input_label(self._active_form, self._form_state)

    def active_field_is_secret(self) -> bool:
        """True while the open form's composer-fed field is a secret text
        field; the composer masks its display for the duration."""
        return form_panel.active_input_is_secret(self._active_form, self._form_state)

    def form_height(self) -> int:
        if self._active_form is None or self._form_state is None:
            return 0
        self._sync_form_filter()
        return form_panel.form_panel_height(self._active_form, self._form_state)

    def form_fragments(self) -> list[Any]:
        if self._active_form is None or self._form_state is None:
            return []
        self._sync_form_filter()
        return list(
            form_panel.form_panel_fragments(
                self._active_form,
                self._form_state,
                width=self.terminal_width(),
            )
        )

    def _sync_form_filter(self) -> None:
        if self._active_form is None or self._form_state is None:
            return
        if self._form_state.busy:
            # A submitted form is a frozen snapshot: the composer was reset
            # for the next step, and syncing "" over the submitted value
            # would blank the shape row and reflow the panel mid-await.
            return
        form_panel.sync_filter(self._active_form, self._form_state, self._composer_text())

    def form_is_busy(self) -> bool:
        return self._form_state is not None and self._form_state.busy

    def _reset_composer_buffer(self) -> None:
        self._set_composer_text("")

    def _set_composer_text(self, text: str) -> None:
        controller = self.composer_controller
        buffer = getattr(getattr(controller, "text_area", None), "buffer", None)
        if buffer is not None:
            buffer.text = text
            buffer.cursor_position = len(text)

    def _composer_cursor(self) -> int:
        controller = self.composer_controller
        buffer = getattr(getattr(controller, "text_area", None), "buffer", None)
        return int(getattr(buffer, "cursor_position", 0) or 0)

    def _set_composer_cursor(self, cursor: int) -> None:
        controller = self.composer_controller
        buffer = getattr(getattr(controller, "text_area", None), "buffer", None)
        if buffer is not None:
            buffer.cursor_position = max(0, min(cursor, len(buffer.text)))

    def open_form(self, spec: form_panel.FormSpec) -> None:
        if self._active_form is None:
            # A form is taking the composer over: stash any half-typed chat
            # message. A chain step replacing an active (busy) form keeps
            # the original stash: the whole chain is one form session.
            text = self._composer_text()
            if text:
                self._chat_draft = (text, self._composer_cursor())
        self._active_form = spec
        self._form_state = form_panel.init_state(spec)
        self._reset_composer_buffer()
        self.invalidate()

    def close_form(self) -> None:
        self._active_form = None
        self._form_state = None
        draft = self._chat_draft
        self._chat_draft = None
        if draft is not None:
            text, cursor = draft
            self._set_composer_text(text)
            self._set_composer_cursor(cursor)

    def move_form_selection(self, delta: int) -> bool:
        if self._active_form is None or self._form_state is None:
            return False
        if self.form_is_busy():
            return False
        self._sync_form_filter()
        moved = form_panel.move_selection(self._active_form, self._form_state, delta)
        if moved:
            self._maybe_form_change()
            self.invalidate()
        return moved

    def move_form_tab(self, delta: int) -> bool:
        # The composer is the live value (filter_text only tracks it as of the
        # last render), so hand it in and take the incoming step's draft back.
        if self._active_form is None or self._form_state is None:
            return False
        if self.form_is_busy():
            return False
        incoming = form_panel.move_tab(
            self._active_form,
            self._form_state,
            delta,
            typed=self._composer_text(),
        )
        if incoming is None:
            return False
        self._set_composer_text(incoming)
        self.invalidate()
        return True

    def toggle_form_option(self) -> bool:
        if self._active_form is None or self._form_state is None:
            return False
        if self.form_is_busy():
            return False
        self._sync_form_filter()
        toggled = form_panel.toggle_current(self._active_form, self._form_state)
        if toggled:
            self.invalidate()
        return toggled

    def schedule_form_submit(self) -> bool:
        if self._active_form is None or self._form_state is None:
            return False
        if self.form_is_busy():
            # Already submitted; a second Enter must not double-fire the
            # command. Returning True is what consumes the key here: the
            # Enter binding chains on return value (False means "fall
            # through to chat submit", which would send anything typed
            # during the busy window as a chat message under an open form).
            return True
        app = self.application
        if app is None:
            return False
        app.create_background_task(self._submit_form_async())
        return True

    def request_form_cancel(self) -> bool:
        if self._active_form is None:
            return False
        title = self._active_form.title
        # Drop the form-typed value FIRST: close_form restores any stashed
        # chat draft into the composer, and a reset after would eat it.
        self._reset_composer_buffer()
        self.close_form()
        # A dismissed approval/consent form is no longer "pending" for the
        # resolved-event close path: without clearing these, a later resolved
        # event for the dismissed record would close whatever UNRELATED form
        # is open at that moment.
        self._pending_hook_approval_record = None
        self._pending_fallback_prompt_record = None
        self.invalidate()
        app = self.application
        if app is not None:
            app.create_background_task(self._render_form_note(f"{title} - dismissed"))
        return True

    def _maybe_form_change(self) -> None:
        spec = self._active_form
        state = self._form_state
        if spec is None or state is None or spec.on_change is None:
            return
        try:
            outcome = spec.on_change(form_panel.build_result(spec, state))
        except Exception:  # noqa: BLE001 - a form callback must not kill the REPL.
            return
        if inspect.isawaitable(outcome):
            app = self.application
            if app is not None:
                app.create_background_task(outcome)

    async def _submit_form_async(self) -> None:
        spec = self._active_form
        state = self._form_state
        if spec is None or state is None or state.busy:
            return
        self._sync_form_filter()
        result = form_panel.build_result(spec, state)
        # Busy phase (the opencode dialog idiom): the panel STAYS UP as a
        # frozen snapshot with a "Working…" footer while the backend round
        # trip runs, so a multi-second confirm window (the OAuth paste step
        # polls for up to ~10s) reads as work in progress, not a dead
        # prompt. Interaction no-ops except Esc, which dismisses the panel
        # without cancelling the call. A follow-up step's open_form
        # replaces the panel in place; closing before the await also used
        # to shrink and regrow the pinned footer once per chain step.
        state.busy = True
        self._reset_composer_buffer()
        self.invalidate()
        try:
            command_result = await spec.on_confirm(result)
        except Exception as exc:  # noqa: BLE001 - a form callback must not kill the REPL.
            await self._render_form_note(f"Form error: {exc.__class__.__name__}: {exc}")
            return
        finally:
            # Close the submitted form unless the result already replaced it
            # (next chain step) or Esc dismissed it mid-flight. Reset the
            # composer FIRST (the reset-then-close ordering every close site
            # uses): the buffer stays live through the busy window, and
            # anything typed there would otherwise survive into the chat
            # composer UNMASKED the instant the spec (and its secret flag)
            # drops, one Enter from chat history. A busy-window paste is
            # discarded like form-typed text on cancel: predictable, and
            # never a leak.
            if self._active_form is spec:
                self._reset_composer_buffer()
                self.close_form()
            self.invalidate()
        messages = list(getattr(command_result, "messages", ()) or ())
        if messages:
            await self._render_form_messages(messages)

    async def _render_form_messages(self, messages: Sequence[Any]) -> None:
        from .rendering.command_output import RichConsoleCommandOutputSink

        def render() -> None:
            sink = RichConsoleCommandOutputSink(
                self.app.state.console, theme=self.app.theme
            )
            for message in messages:
                sink.emit(message)

        await self.render_above_prompt(render)

    async def _render_form_note(self, text: str) -> None:
        def render() -> None:
            self.app.state.console.print(f"[dim]{text}[/dim]")

        await self.render_above_prompt(render)

    def start_autonomous_listener(self) -> None:
        if self._autonomous_task is not None and not self._autonomous_task.done():
            return
        if not self._autonomous_monitor.can_start():
            return
        with suppress(RuntimeError):
            self._autonomous_task = asyncio.create_task(
                self._run_autonomous_listener(),
                name="NymeriaCLIRichAutonomousStream",
            )

    async def stop_autonomous_listener_async(self) -> None:
        # Stopped on purpose (the REPL is exiting): nothing is settled, now
        # or by a wait already running or one a message taking the thread
        # would start (a timer that fires finds no turn to end).
        self._background_turn = None
        self._holder_streams.pop(self._background_stream, None)
        task = self._autonomous_task
        self._autonomous_task = None
        if task is None or task.done():
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    def stop_autonomous_listener(self) -> None:
        task = self._autonomous_task
        self._autonomous_task = None
        if task is not None and not task.done():
            task.cancel()

    def restart_autonomous_listener(self) -> None:
        # The feed that would have reported the tracked turn's end is gone.
        self.end_background_turn(lost_sight=True)
        self.stop_autonomous_listener()
        self.start_autonomous_listener()

    def start_reconnect_watcher(self) -> None:
        """Poll a saved-but-unreachable backend so the CLI auto-reconnects.

        Only runs while the active client is a placeholder that retained a saved
        profile (CLI started before the backend). It self-exits the moment a
        live client is in place, so it is a no-op once connected.
        """

        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        client = self.app._client
        if not _can_retry_connection(client):
            return
        try:
            self._reconnect_task = asyncio.create_task(
                self._run_reconnect_watcher(),
                name="NymeriaCLIRichReconnectWatcher",
            )
        except RuntimeError:
            return
        # Only the Rich REPL reaches here, so the "automatically" promise is made
        # exactly where the watcher backs it up (the shared startup_error stays
        # neutral for the plain/full-screen paths, which rely on /reconnect).
        self.set_status_notice(
            _disconnected_notice_text(client, auto_reconnect=True),
            level="warning",
        )

    async def stop_reconnect_watcher_async(self) -> None:
        task = self._reconnect_task
        self._reconnect_task = None
        if task is None or task.done():
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    def stop_reconnect_watcher(self) -> None:
        task = self._reconnect_task
        self._reconnect_task = None
        if task is not None and not task.done():
            task.cancel()

    async def _run_reconnect_watcher(self) -> None:
        from .transport.api import (
            LOCAL_LOGIN_FAILED,
            APITransportStartupError,
            attempt_saved_reconnect,
            token_rejected_message,
        )

        while True:
            await asyncio.sleep(_RECONNECT_POLL_INTERVAL_SECONDS)
            client = self.app._client
            if not _can_retry_connection(client):
                return
            try:
                reconnected = await attempt_saved_reconnect(client)
            except asyncio.CancelledError:
                raise
            except APITransportStartupError as exc:
                # Saved token is no longer valid (expired overnight, or revoked
                # while we waited): stop polling and tell the user to
                # re-authenticate, and with what. Only 401 means that; a 403 is
                # the backend refusing the request itself, so it keeps the
                # generic rendering.
                if exc.code == LOCAL_LOGIN_FAILED:
                    # Already complete copy: it names /login itself.
                    notice = exc.message
                elif exc.status_code == 401:
                    notice = token_rejected_message(
                        exc.api_url, detail=str(exc.details.get("detail") or "")
                    )
                else:
                    notice = f"{exc.message} Run /login to reconnect."
                self.set_status_notice(notice, level="error")
                return
            except Exception:  # noqa: BLE001 - a background retry must never crash the REPL.
                continue
            if reconnected is not None:
                # The probe above awaited network I/O, during which the user may
                # have run /login, /logout, or switched connection. If the active
                # client is no longer the placeholder we set out to replace, drop
                # this result rather than clobbering their action.
                if self.app._client is not client:
                    with suppress(Exception):
                        await reconnected.close()
                    return
                await self.app._apply_reconnected_client(reconnected, runtime=self)
                return

    async def _run_autonomous_listener(self) -> None:
        await self._autonomous_monitor.run_forever()

    async def _consume_autonomous_stream(self) -> None:
        await self._autonomous_monitor.consume_once()

    async def _apply_autonomous_event(self, normalized: Any) -> bool:
        event_type = getattr(normalized, "type", "")
        if event_type == "hook_approval":
            await self._on_hook_approval_event(normalized)
            return True
        if event_type == "hook_approval_resolved":
            await self._on_hook_approval_resolved_event(normalized)
            return True
        if event_type == "fallback_prompt":
            await self._on_fallback_prompt_event(normalized)
            return True
        if event_type == "fallback_prompt_resolved":
            await self._on_fallback_prompt_resolved_event(normalized)
            return True
        if event_type == "cli_config":
            await self._on_cli_config_event(normalized)
            return True
        title = thread_title_update(normalized)
        if title is not None:
            self.app._thread_retitled(title)
            return True
        self._note_background_turn(normalized)
        await self.render_event_above_prompt(normalized)
        if isinstance(normalized, TaskCompletedEvent):
            self._note_background_task_completed(normalized)
        return True

    # -- cli_config commands (backlog #53 push half) --------------------------
    #
    # A cli_statusbar_* tool published a user-scoped command over the
    # autonomous stream. Every connected CLI applies and persists it, then
    # POSTs its outcome; the backend resolves the tool with the first ack.

    async def _on_cli_config_event(self, event: Any) -> None:
        command_id = str(getattr(event, "command_id", "") or "")
        if not command_id:
            return
        command_type = str(getattr(event, "command_type", "") or "")
        args = getattr(event, "args", None)
        result = self._execute_cli_config_command(
            command_type,
            dict(args) if isinstance(args, dict) else {},
        )
        client = self.app._client
        post_attr = getattr(client, "post_cli_config_result", None)
        if callable(post_attr):
            post: Any = post_attr
            try:
                await post(command_id, result, user_id=self.app.state.user_id)
            except Exception:  # noqa: BLE001 - ack is best effort; another CLI may answer.
                pass
        if command_type == "statusbar_set" and result.get("ok"):
            raw_bar = str(args.get("bar", "") or "") if isinstance(args, dict) else ""
            try:
                bar = normalize_bar_name(raw_bar)
            except StatusBarConfigError:
                bar = raw_bar or "status"
            label = "turn summary line" if bar == "turn" else f"{bar} bar"
            segments = args.get("segments") if isinstance(args, dict) else None
            summary = (
                " ".join(str(ref) for ref in segments)
                if isinstance(segments, list) and segments
                else "defaults"
            )
            from .rendering.markdown import truncate_cell_width

            self.set_status_notice(
                truncate_cell_width(f"Agent set {label}: {summary}", 70)
            )

    def _execute_cli_config_command(
        self,
        command_type: str,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        if command_type == "statusbar_get":
            return {
                "ok": True,
                "status": "success",
                "data": self._statusbar_layout_payload(self._statusbar_layout),
            }
        if command_type == "statusbar_set":
            return self._apply_statusbar_set_command(args)
        return {
            "ok": False,
            "status": "error",
            "error": f"Unknown cli_config command type: {command_type or '(missing)'}",
        }

    def _apply_statusbar_set_command(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_segments = args.get("segments")
        if not isinstance(raw_segments, list):
            return {
                "ok": False,
                "status": "error",
                "error": "segments must be a list of segment refs",
            }
        if any(str(ref).strip().startswith("script:") for ref in raw_segments):
            # Security boundary (defense in depth; the backend tool rejects
            # these too): a pushed script: ref would make this CLI execute a
            # command on this machine every few seconds. Script segments are
            # user-installed only, via the local /statusbar command.
            return {
                "ok": False,
                "status": "error",
                "error": (
                    "script: segments cannot be pushed remotely; add them "
                    "locally with /statusbar set"
                ),
            }
        try:
            bar = normalize_bar_name(str(args.get("bar", "")))
            explicit_off = is_off_ref_list([str(ref) for ref in raw_segments])
            if explicit_off and bar == "top":
                # top=() would pin a blank row, not hide one: the top bar's
                # row is fixed footer chrome. Mirrors the /statusbar command.
                return {
                    "ok": False,
                    "status": "error",
                    "error": (
                        "The top bar cannot be hidden; send an empty "
                        "segments list to reset it to the defaults instead."
                    ),
                }
            refs = (
                ()
                if explicit_off
                else tuple(normalize_segment_ref(str(ref)) for ref in raw_segments)
            )
        except StatusBarConfigError as exc:
            return {"ok": False, "status": "error", "error": str(exc)}

        layout = load_statusbar_layout()
        if refs or explicit_off:
            # An explicit off/none/hidden sentinel pins the bar empty
            # (hides it); a bare empty list resets it to defaults.
            layout = layout.with_bar(bar, refs)
        else:
            layout = layout.without_bar(bar)
        try:
            save_statusbar_layout(layout)
        except OSError as exc:
            return {
                "ok": False,
                "status": "error",
                "error": f"Could not persist the layout: {exc}",
            }
        self.apply_statusbar_layout(layout)
        return {
            "ok": True,
            "status": "success",
            "data": self._statusbar_layout_payload(layout),
        }

    @staticmethod
    def _statusbar_layout_payload(layout: StatusBarLayout) -> dict[str, Any]:
        return {
            "top": list(layout.top) if layout.top is not None else None,
            "under_prompt": list(layout.under_prompt),
            # None = default turn line; [] = hidden; list = pinned refs.
            "turn": list(layout.turn) if layout.turn is not None else None,
            "turn_default_segments": list(DEFAULT_TURN_SEGMENTS),
            # Listed in priority order: a narrow terminal drops from the end.
            "builtin_segments": list(DEFAULT_SEGMENT_KEYS),
            "extra_segments": list(EXTRA_SEGMENT_KEYS),
            "segment_groups": {
                key: list(members) for key, members in SEGMENT_GROUPS.items()
            },
        }

    # -- require_approval holds (backlog #77) --------------------------------
    #
    # These two events never reach the transcript reducer: the hold is a live
    # decision, not turn output. The prompt renders as a dim note above the
    # prompt, the decision surface is the form panel (Approve/Deny radio,
    # Enter confirms, Esc leaves it for `/hooks approvals`), and the resolved
    # event closes a stale form + notes the outcome from any surface.

    async def _on_hook_approval_event(self, event: Any) -> None:
        record_id = str(getattr(event, "record_id", "") or "")
        if not record_id:
            return
        tool_name = str(getattr(event, "tool_name", "") or "a tool")
        prompt = str(getattr(event, "prompt", "") or "").strip()
        preview = str(getattr(event, "tool_args_preview", "") or "").strip()
        note = f"Approval needed: {tool_name}"
        if prompt:
            note += f" ({prompt})"
        await self._render_form_note(note)
        self._pending_hook_approval_record = record_id
        self.open_form(self._hook_approval_form_spec(
            record_id=record_id,
            tool_name=tool_name,
            prompt=prompt,
            preview=preview,
        ))

    def _hook_approval_form_spec(
        self,
        *,
        record_id: str,
        tool_name: str,
        prompt: str,
        preview: str,
    ) -> form_panel.FormSpec:
        from .rendering.markdown import truncate_cell_width

        title = prompt or f"Approve tool call {tool_name}?"
        meta = truncate_cell_width(preview, 60) if preview else ""

        async def _confirm(result: form_panel.FormResult) -> Any:
            from .commands import CommandResult

            verdict = (result.radio_value or "").strip()
            if verdict not in ("approve", "deny"):
                return CommandResult.completed()
            self._pending_hook_approval_record = None
            await self.app._dispatch_command_async(  # noqa: SLF001 - runtime helper
                f"/hooks {verdict} {record_id}",
                self.capabilities,
                self.renderer,
                runtime=self,
            )
            return CommandResult.completed()

        return form_panel.FormSpec(
            title=title,
            tabs=(
                form_panel.FormTab(
                    label="Approval",
                    fields=(
                        form_panel.FormField(
                            kind="radio",
                            key="decision",
                            options=(
                                form_panel.FormOption(
                                    id="approve",
                                    label=f"Approve {tool_name}",
                                    meta=meta,
                                ),
                                form_panel.FormOption(
                                    id="deny",
                                    label="Deny",
                                    description="The agent is told not to retry.",
                                ),
                            ),
                        ),
                    ),
                ),
            ),
            on_confirm=_confirm,
            footer_hint=(
                "Enter decide · Esc later (/hooks approvals) · no answer = deny"
            ),
        )

    async def _on_hook_approval_resolved_event(self, event: Any) -> None:
        record_id = str(getattr(event, "record_id", "") or "")
        if record_id and self._pending_hook_approval_record == record_id:
            self._pending_hook_approval_record = None
            if self._active_form is not None:
                # Reset BEFORE close: close_form restores any stashed chat
                # draft, and a reset after would eat it (this event-opened
                # form is exactly the mid-typing case the stash exists for).
                self._reset_composer_buffer()
                self.close_form()
                self.invalidate()
        outcome = str(getattr(event, "outcome", "") or "")
        tool_name = str(getattr(event, "tool_name", "") or "tool call")
        resolved_by = str(getattr(event, "resolved_by", "") or "").strip()
        if outcome == "approved":
            line = f"Approved {tool_name}" + (f" ({resolved_by})" if resolved_by else "")
        elif outcome == "denied":
            line = f"Denied {tool_name}" + (f" ({resolved_by})" if resolved_by else "")
        elif outcome == "timeout":
            line = f"Approval timed out; {tool_name} was denied."
        elif outcome == "aborted":
            line = f"Turn cancelled; {tool_name} was denied."
        else:
            line = f"Approval for {tool_name} is no longer pending."
        await self._render_form_note(line)

    # -- fallback consent prompts (llm-fallback-consent Phase 3) -------------
    #
    # Same shape as the hook-approval flow above: the autonomous stream is
    # the only delivery, the decision surface is the under-composer form
    # panel (never transcript buttons), resolution re-dispatches the
    # /fallback slash commands, and the resolved event closes a stale form
    # from any surface. One deliberate inversion: no answer = AUTO-SWAP (a
    # fallback is a resilience action), so the footer says so.

    async def _on_fallback_prompt_event(self, event: Any) -> None:
        record_id = str(getattr(event, "record_id", "") or "")
        if not record_id:
            return
        kind = str(getattr(event, "kind", "") or "transport")
        from_model = str(getattr(event, "from_model", "") or "the model")
        if kind == "refusal":
            note = (
                f"Model swap consent: {from_model} refused this turn "
                "(safety classifier, often a false positive)"
            )
        else:
            note = f"Model swap consent: {from_model} is failing"
        await self._render_form_note(note)
        self._pending_fallback_prompt_record = record_id
        self.open_form(self._fallback_prompt_form_spec(event))

    def _fallback_prompt_form_spec(self, event: Any) -> form_panel.FormSpec:
        from ...core.fallback_approvals import HOLD_PRESET_SECONDS
        from ..sse_consumer import fallback_hold_phrase

        record_id = str(getattr(event, "record_id", "") or "")
        kind = str(getattr(event, "kind", "") or "transport")
        from_model = str(getattr(event, "from_model", "") or "the model")
        to_model = str(getattr(event, "to_model", "") or "the fallback model")
        reason = str(getattr(event, "reason", "") or "")
        http_status = getattr(event, "http_status", None)
        holds = tuple(getattr(event, "hold_options", ()) or ()) or HOLD_PRESET_SECONDS
        # None-vs-0 matters (0 = "this turn only" is a legitimate operator
        # default); when the default is not one of the offered rows, the
        # preselection falls back to the 2h row (desktop-card parity) rather
        # than silently landing on the first row.
        raw_hold = getattr(event, "default_hold_seconds", None)
        try:
            default_hold = 7200 if raw_hold is None else max(0, int(raw_hold))
        except (TypeError, ValueError):
            default_hold = 7200
        if default_hold not in holds:
            default_hold = 7200 if 7200 in holds else holds[0]
        allow_permanent = bool(getattr(event, "allow_permanent", True))

        if kind == "refusal":
            title = f"{from_model} refused this turn. Swap to {to_model}?"
            deny_description = (
                "Rewind and rephrase; if it still refuses, rewind further, "
                "compact the thread, or switch models."
            )
        else:
            detail = reason or "provider error"
            if http_status:
                detail = f"{detail}, HTTP {http_status}"
            title = f"{from_model} is failing ({detail}). Swap to {to_model}?"
            deny_description = "The turn fails with the original provider error."

        # The 2-D resolve (approve/deny x hold) flattens to ONE radio list
        # (a FormTab surfaces a single option list): each swap row carries
        # its hold, ids are the /fallback approve hold argument (minutes or
        # "permanent"). Row copy rides the shared hold-phrase authority.
        options: list[form_panel.FormOption] = [
            form_panel.FormOption(
                id=str(max(1, seconds // 60)),
                label=f"Swap {fallback_hold_phrase(seconds, False)}",
                current=seconds == default_hold,
            )
            for seconds in holds
        ]
        if allow_permanent:
            options.append(
                form_panel.FormOption(
                    id="permanent",
                    label="Swap until reverted",
                    description="Hold the fallback until /fallback revert.",
                )
            )
        options.append(
            form_panel.FormOption(
                id="deny",
                label="Don't swap",
                description=deny_description,
            )
        )

        async def _confirm(result: form_panel.FormResult) -> Any:
            from .commands import CommandResult

            choice = (result.radio_value or "").strip()
            if not choice:
                return CommandResult.completed()
            self._pending_fallback_prompt_record = None
            if choice == "deny":
                command = f"/fallback deny {record_id}"
            else:
                command = f"/fallback approve {record_id} {choice}"
            await self.app._dispatch_command_async(  # noqa: SLF001 - runtime helper
                command,
                self.capabilities,
                self.renderer,
                runtime=self,
            )
            return CommandResult.completed()

        return form_panel.FormSpec(
            title=title,
            tabs=(
                form_panel.FormTab(
                    label="Model swap",
                    fields=(
                        form_panel.FormField(
                            kind="radio",
                            key="decision",
                            options=tuple(options),
                        ),
                    ),
                ),
            ),
            on_confirm=_confirm,
            footer_hint=(
                "Enter decide - Esc later (/fallback approvals) - "
                "no answer = auto-swap"
            ),
        )

    async def _on_fallback_prompt_resolved_event(self, event: Any) -> None:
        record_id = str(getattr(event, "record_id", "") or "")
        if record_id and self._pending_fallback_prompt_record == record_id:
            self._pending_fallback_prompt_record = None
            if self._active_form is not None:
                # Reset BEFORE close: see _on_hook_approval_resolved_event.
                self._reset_composer_buffer()
                self.close_form()
                self.invalidate()
        outcome = str(getattr(event, "outcome", "") or "")
        resolved_by = str(getattr(event, "resolved_by", "") or "").strip()
        hold_permanent = bool(getattr(event, "hold_permanent", False))
        hold_seconds = getattr(event, "hold_seconds", None)
        if outcome == "approved":
            from ..sse_consumer import fallback_hold_phrase

            # hold_seconds None = "apply the configured default": no phrase
            # (the provider_fallback transcript line carries the applied
            # hold). Shared phrase authority for explicit holds.
            if hold_permanent or hold_seconds is not None:
                hold = " " + fallback_hold_phrase(hold_seconds, hold_permanent)
            else:
                hold = ""
            line = "Model swap approved" + (
                f" by {resolved_by}" if resolved_by else ""
            ) + f"; on the fallback{hold}."
        elif outcome == "declined":
            by = f" by {resolved_by}" if resolved_by else ""
            if str(getattr(event, "kind", "") or "") == "refusal":
                line = f"Model swap declined{by}; the refusal stands."
            else:
                line = (
                    f"Model swap declined{by}; the turn fails with the "
                    "original provider error."
                )
        elif outcome == "timeout":
            line = "No answer in time; auto-swapped to the fallback."
        elif outcome == "aborted":
            line = "Turn cancelled; the model-swap prompt was dropped."
        else:
            line = "The model-swap prompt is no longer pending."
        await self._render_form_note(line)


class _RichReplPromptToolkitShell:
    """Prompt_toolkit shell for the Rich REPL status bar and composer."""

    def __init__(
        self,
        *,
        cli_app: "CLIApp",
        runtime: _RichReplRuntime,
        renderer: _ReplRenderer,
        capabilities: TerminalCapabilities,
        history_path: Path,
    ) -> None:
        self.cli_app = cli_app
        self.runtime = runtime
        self.renderer = renderer
        self.capabilities = capabilities
        self.history_path = history_path
        self.composer_controller: Any | None = None
        self.application: Any | None = None

    def build_application(self) -> Any:
        from prompt_toolkit.application import Application
        from prompt_toolkit.filters import Condition, is_done
        from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
        from prompt_toolkit.layout import ConditionalContainer, Dimension, HSplit, Layout, Window
        from prompt_toolkit.layout.controls import FormattedTextControl

        from .input import create_rich_repl_composer

        controller = create_rich_repl_composer(
            command_registry=self.cli_app.registry,
            history_path=self.history_path,
            cwd=Path.cwd(),
            on_submit=self._handle_submission,
            on_error=self._handle_composer_error,
            on_stop=self._request_stop,
            on_recall=self._request_recall,
            is_busy=lambda: self.runtime.busy,
            queued_count=lambda: self.runtime.queued_count,
            slash_panel_is_active=self.runtime.slash_panel_selectable,
            on_slash_panel_move=self.runtime.move_slash_panel_selection,
            on_slash_panel_accept=self.runtime.accept_slash_panel_selection,
            slash_panel_needs_input=self.runtime.slash_panel_selection_needs_input,
            form_is_active=self.runtime.form_is_active,
            form_tab_enabled=self.runtime.form_tab_enabled,
            form_has_navigable_list=self.runtime.form_has_navigable_list,
            active_field_label=self.runtime.active_field_label,
            active_field_is_checkbox=self.runtime.active_field_is_checkbox,
            active_field_is_secret=self.runtime.active_field_is_secret,
            on_form_move=self.runtime.move_form_selection,
            on_form_tab=self.runtime.move_form_tab,
            on_form_toggle=self.runtime.toggle_form_option,
            on_form_submit=self.runtime.schedule_form_submit,
            on_form_cancel=self.runtime.request_form_cancel,
        )
        if self.runtime.scroll_region_enabled():
            controller.text_area.window.height = lambda: Dimension.exact(
                self.runtime.composer_input_height()
            )
        footer_visible = Condition(self.runtime.footer_is_visible) & ~is_done
        transcript_gap = ConditionalContainer(
            Window(
                height=Dimension.exact(1),
                dont_extend_height=True,
                char=" ",
            ),
            filter=footer_visible,
        )
        status_bar = ConditionalContainer(
            Window(
                FormattedTextControl(lambda: self.runtime.status_fragments()),
                height=Dimension.exact(1),
                dont_extend_height=True,
                style="class:status",
                wrap_lines=False,
                char=" ",
            ),
            filter=footer_visible,
        )
        under_status_filter = (
            Condition(self.runtime.under_status_visible) & footer_visible
        )
        under_status_bar = ConditionalContainer(
            Window(
                FormattedTextControl(lambda: self.runtime.under_status_fragments()),
                height=Dimension.exact(1),
                dont_extend_height=True,
                style="class:status",
                wrap_lines=False,
                char=" ",
            ),
            filter=under_status_filter,
        )
        slash_panel_filter = (
            Condition(self.runtime.slash_panel_visible) & footer_visible
        )
        slash_panel = ConditionalContainer(
            Window(
                FormattedTextControl(lambda: self.runtime.slash_panel_fragments()),
                height=lambda: Dimension.exact(max(1, self.runtime.slash_panel_height())),
                dont_extend_height=True,
                style="class:slash-panel",
                wrap_lines=False,
                char=" ",
            ),
            filter=slash_panel_filter,
        )
        form_panel_filter = Condition(self.runtime.form_visible) & footer_visible
        form_panel_container = ConditionalContainer(
            Window(
                FormattedTextControl(lambda: self.runtime.form_fragments()),
                height=lambda: Dimension.exact(max(1, self.runtime.form_height())),
                dont_extend_height=True,
                style="class:form-panel",
                wrap_lines=False,
                char=" ",
            ),
            filter=form_panel_filter,
        )
        queued_panel_filter = (
            Condition(self.runtime.queued_panel_visible) & footer_visible
        )
        queued_panel_container = ConditionalContainer(
            Window(
                FormattedTextControl(lambda: self.runtime.queued_panel_fragments()),
                height=lambda: Dimension.exact(
                    max(1, self.runtime.queued_panel_height())
                ),
                dont_extend_height=True,
                style="class:queued-panel",
                wrap_lines=False,
                char=" ",
            ),
            filter=queued_panel_filter,
        )
        top_border = ConditionalContainer(
            Window(
                height=Dimension.exact(1),
                dont_extend_height=True,
                char="─",
                style="class:input-border",
            ),
            filter=footer_visible,
        )
        bottom_border = ConditionalContainer(
            Window(
                height=Dimension.exact(1),
                dont_extend_height=True,
                char="─",
                style="class:input-border",
            ),
            filter=footer_visible,
        )
        input_area = HSplit(
            [top_border, controller.text_area, bottom_border],
            style="class:input-area",
        )
        footer_spacer = Window(height=Dimension(weight=1), char=" ")
        if self.runtime.scroll_region_enabled():
            body = HSplit(
                [
                    transcript_gap,
                    status_bar,
                    input_area,
                    under_status_bar,
                    slash_panel,
                    form_panel_container,
                    queued_panel_container,
                ],
                height=lambda: Dimension.exact(self.runtime.footer_height()),
            )
        else:
            body = HSplit(
                [
                    footer_spacer,
                    transcript_gap,
                    status_bar,
                    input_area,
                    under_status_bar,
                    slash_panel,
                    form_panel_container,
                    queued_panel_container,
                ]
            )
        bindings = KeyBindings()

        @bindings.add("c-d")
        def _exit(event: Any) -> None:
            self.cli_app.state.running = False
            event.app.exit()

        @bindings.add("c-l")
        def _redraw(event: Any) -> None:
            event.app.create_background_task(self.runtime.redraw())

        def _before_render(_app: Any) -> None:
            self.runtime.prepare_follow_footer_render()
            self.runtime.schedule_resize_redraw()

        def _after_render(_app: Any) -> None:
            self.runtime.finish_follow_footer_render()

        app = Application(
            layout=Layout(body, focused_element=controller.text_area),
            key_bindings=merge_key_bindings([bindings, controller.key_bindings]),
            full_screen=False,
            mouse_support=False,
            refresh_interval=FRAME_INTERVAL_SECONDS,
            style=_repl_prompt_style(self.capabilities, theme=self.cli_app.theme),
            before_render=_before_render,
            after_render=_after_render,
        )
        # A bare Escape answers after the chord wait (see the constant).
        app.timeoutlen = _KEY_CHORD_TIMEOUT_SECONDS
        self.composer_controller = controller
        self.application = app
        self.runtime.bind_application(app, controller)
        return app

    async def run_async(self) -> None:
        app = self.application or self.build_application()
        self.runtime.start_autonomous_listener()
        self.runtime.start_reconnect_watcher()
        try:
            pre_run = None
            if self.runtime.scroll_region_enabled():
                def pre_run_follow_footer() -> None:
                    self.runtime.save_follow_footer_transcript_cursor()

                pre_run = pre_run_follow_footer
            loop = asyncio.get_running_loop()
            previous_handler = loop.get_exception_handler()
            loop.set_exception_handler(partial(_loop_exception_handler, app))
            try:
                # Our handler replaces prompt_toolkit's, which it still calls
                # for every exception that is not a peer's connection reset.
                await app.run_async(pre_run=pre_run, set_exception_handler=False)
            finally:
                loop.set_exception_handler(previous_handler)
        finally:
            await self.runtime.stop_autonomous_listener_async()
            await self.runtime.stop_reconnect_watcher_async()
            await self.runtime.stop_tool_row_ticker_async()
            # The chain first: cancelling the steering watchers marks their
            # messages answered, which would let a chain still settling the
            # last turn take a queued message back out of the backend.
            task = self.runtime.current_turn_task
            if task is not None and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            await self.runtime.steering.aclose()
            self.runtime.reset_follow_footer(prepare_shell_cursor=True)
            self._write_resume_hint_after_exit()

    def _resume_hint_text(self) -> str | None:
        """How to come back to this thread, or None when there is none.

        A new thread nothing was sent to exists only if a command wrote to it.
        """

        state = self.cli_app.state
        thread_id = str(getattr(state, "thread_id", "") or "").strip()
        if not thread_id:
            return None
        if not self.cli_app.thread_has_started:
            return None
        return f"Use nymeria cli --resume {thread_id} to return to this thread."

    def _write_resume_hint_after_exit(self) -> None:
        hint = self._resume_hint_text()
        if not hint:
            return

        output = getattr(self.runtime.application, "output", None)
        if output is not None:
            try:
                output.write_raw(f"{hint}\r\n")
                output.flush()
                return
            except Exception:  # noqa: BLE001 - terminal shutdown hint is best effort.
                pass

        sys.stdout.write(f"{hint}\n")
        sys.stdout.flush()

    def _handle_submission(self, submission: Any) -> bool:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        loop.create_task(
            self._handle_submission_async(submission),
            name="NymeriaCLIRichComposerSubmission",
        )
        return True

    async def _handle_submission_async(self, submission: Any) -> None:
        message = str(getattr(submission, "message", "") or "").strip()
        if not message:
            return
        if message.split(None, 1)[0].lower() == "/stop":
            # The stop Ctrl-C and Escape request. Forwarded to the backend
            # as a command it would stop the turn behind this terminal's
            # back: what waits here would be sent the moment the turn ended.
            # Trailing words never block a stop (the backend command takes
            # none either).
            self._request_stop()
            return
        if message.startswith("/"):
            if _is_chat_stream_command(self.cli_app.registry, message):
                attachments = tuple(getattr(submission, "attachments", ()) or ())
                await self.cli_app._send_message_async(
                    message,
                    self.renderer,
                    attachments=attachments,
                    runtime=self.runtime,
                )
                return
            await self.cli_app._dispatch_command_async(
                message,
                self.capabilities,
                self.renderer,
                runtime=self.runtime,
            )
            return

        lower = message.lower()
        if lower in {"exit", "quit", "q"}:
            self.cli_app.state.running = False
            await self.runtime.render_above_prompt(
                lambda: self.cli_app.state.console.print("[dim]Goodbye![/dim]")
            )
            self.runtime.exit()
            return
        if lower == "clear":
            self.cli_app._reset_active_repl_state()
            await self.cli_app._refresh_header_snapshot_async(self.capabilities)
            if self.capabilities.renderer != "plain":
                await self.runtime.render_from_screen_top(
                    lambda: self.cli_app._render_current_header(self.capabilities)
                )
            else:
                await self.runtime.render_above_prompt(self.cli_app.state.console.clear)
            return
        if lower == "help":
            await self.cli_app._dispatch_command_async(
                "/help",
                self.capabilities,
                self.renderer,
                runtime=self.runtime,
            )
            return

        await self.cli_app._submit_rich_submission_async(
            submission,
            self.renderer,
            runtime=self.runtime,
        )

    def _handle_composer_error(self, message: str) -> None:
        self.runtime.set_status_notice(message, level="warning")

    def _request_stop(self) -> bool:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        stop_task = self.runtime._stop_task
        if stop_task is not None and not stop_task.done():
            # A stop is already in flight; swallow the repeat press instead
            # of stacking duplicate backend stop calls (backlog #11).
            return True
        self.runtime._stop_task = loop.create_task(
            self._stop_current_turn(),
            name="NymeriaCLIRichStopTurn",
        )
        return True

    async def _stop_current_turn(self) -> None:
        self.runtime.set_status_notice("Stopping...")
        self.runtime.steering.begin_stop()
        # A first message still waiting for its thread runs nowhere yet.
        unsent = self.cli_app.take_back_unsent_message()
        result = (
            await self.cli_app._stop_current_turn_async()
            if unsent is None
            else {"status": "unsent"}
        )

        # Hand queued messages back instead of auto-sending them
        # (backlog #16): the backend returns what it had queued (messages
        # steered into the turn from here included), and the client-side
        # deque holds what never reached it. Draining the deque also stops
        # _run_rich_submission_chain from picking the next entry up when
        # the halted turn ends (the chain additionally skips its drain
        # while this stop task is still pending).
        restored = self.runtime.steering.finish_stop(
            [
                prompt
                for prompt in (result.get("restored_prompts") or [])
                if isinstance(prompt, dict)
            ]
            if isinstance(result, Mapping)
            else []
        )
        if unsent is not None:
            restored.insert(0, unsent)
        controller = self.runtime.composer_controller
        buffer = getattr(getattr(controller, "text_area", None), "buffer", None)
        if buffer is not None:
            # Only drain the local deque when there is a composer to hand
            # the texts to; otherwise leave them queued rather than lose them.
            restored.extend(self.runtime.drain_pending_submissions())
        count = self.runtime.restore_texts_to_composer(restored)
        if isinstance(result, Mapping) and result.get("status") == "idle":
            # Nothing runs on the thread, so the turn the screen still
            # shows is over. First, because ending the background turn can
            # start rendering what was steered into it, which then reads as
            # a request in flight.
            await self._end_turn_nothing_runs_behind()
            # A background turn still believed live there is over as well
            # (its end never reached the feed).
            self.runtime.end_background_turn()
        # Terminal copy: never leave the in-progress "Stopping..." as the
        # resting state of the status bar.
        level = "info"
        if not isinstance(result, Mapping):
            outcome = "Could not reach the backend to stop the turn"
            level = "warning"
        elif unsent is not None:
            outcome = "Stopped before it was sent"
        elif result.get("status") == "idle":
            outcome = "Nothing is running on this thread"
        else:
            outcome = "Stop requested"
        if count:
            kind = "message" if unsent is not None else "queued message"
            plural = "s" if count != 1 else ""
            self.runtime.set_status_notice(
                f"{outcome}; {count} {kind}{plural} returned to the composer.",
                level=level,
            )
        else:
            self.runtime.set_status_notice(f"{outcome}.", level=level)

    async def _end_turn_nothing_runs_behind(self) -> None:
        """A stop found the thread idle: end the turn the screen still shows.

        Nothing runs, so no event will end it, and the stop is the one way
        out the user has. It ends as a stopped turn does. A request sent
        from this terminal is the exception: its own stream ends its turn,
        and the thread can read idle in the moment before that turn starts.
        """

        runtime = self.runtime
        chain = runtime.current_turn_task
        if runtime.busy or (chain is not None and not chain.done()):
            return
        # This ending reports nothing of its own. The context figures stay
        # the ones the last reported turn left; its rate and cost do not,
        # or the summary line would credit them to this turn, and its
        # usage is not counted a second time.
        carried = {
            key: value
            for key, value in runtime.renderer.state.context_stats.items()
            if key not in TURN_LEVEL_STATS_KEYS
        }
        await runtime.end_open_turn(
            ErrorEvent(code=CANCELLED),
            DoneEvent(
                status=CANCELLED,
                context_stats={**carried, "turn_recorded": False},
            ),
        )

    def _request_recall(self) -> bool:
        """Down in the composer: take everything queued back (see input.py)."""

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        recall_task = self.runtime._recall_task
        if recall_task is not None and not recall_task.done():
            return True
        self.runtime._recall_task = loop.create_task(
            self._recall_queued(),
            name="NymeriaCLIRichRecallQueued",
        )
        return True

    async def _recall_queued(self) -> None:
        """Return every message still waiting to the composer, oldest first.

        Messages already handed to the backend are older than the ones that
        wait here, so they come first, and taking them back needs a round
        trip (longer when one has no receipt yet). The local ones stay
        queued, and listed, until that is done: the submission chain holds
        off while this task is pending, so the turn ending meanwhile cannot
        send them. A message submitted after the key press is not part of
        the recall and goes on once it has settled.
        """

        runtime = self.runtime
        controller = runtime.composer_controller
        if getattr(getattr(controller, "text_area", None), "buffer", None) is None:
            return  # nowhere to put the texts: leave them queued
        if _pending(runtime._stop_task):
            return  # the stop is already handing the whole queue back
        waiting_here = list(runtime._pending_submissions)
        runtime.set_status_notice("Taking queued messages back...")
        steered, unreachable = await runtime.steering.recall()
        # A stop that began meanwhile returns the local queue itself, after
        # what the backend held.
        local = (
            []
            if _pending(runtime._stop_task)
            else runtime.take_pending_submissions(waiting_here)
        )
        count = runtime.restore_texts_to_composer([*steered, *local])
        plural = "s" if count != 1 else ""
        if unreachable:
            kept = "it is" if unreachable == 1 else "they are"
            subject = (
                "a queued message"
                if unreachable == 1
                else f"{unreachable} queued messages"
            )
            returned = (
                f"{count} queued message{plural} returned to the composer. "
                if count
                else ""
            )
            runtime.set_status_notice(
                f"{returned}Could not reach the backend to take {subject} back; "
                f"{kept} still queued.",
                level="warning",
            )
        elif count:
            runtime.set_status_notice(
                f"{count} queued message{plural} returned to the composer."
            )
        elif runtime.queued_count:
            runtime.set_status_notice(
                "The running turn has already taken what was queued."
            )
        else:
            runtime.clear_status_notice("Taking queued messages back...")
        # Whatever was submitted during the recall: send it on, or start it
        # if the turn ended while the chain was holding off.
        runtime._recall_task = None
        runtime._on_steering_change()
        if not runtime.busy:
            self.cli_app._send_what_waited_locally(self.renderer, runtime=runtime)


def _pending(task: asyncio.Task[Any] | None) -> bool:
    return task is not None and not task.done()


def typed_text(submission: Any) -> str:
    """A queued submission's text as the user typed it, ``@file`` tokens included."""

    return str(getattr(submission, "raw_text", "") or "").strip() or str(
        getattr(submission, "message", "") or ""
    )


def _repl_prompt_style(
    capabilities: TerminalCapabilities,
    *,
    theme: CLITheme | None = None,
):
    from prompt_toolkit.styles import Style

    selected_theme = theme or DEFAULT_CLI_THEME
    style_keys = _repl_prompt_style_dict(selected_theme)
    if not bool(getattr(capabilities, "color_enabled", False)):
        return Style.from_dict({key: "" for key in style_keys})
    return Style.from_dict(style_keys)


def _repl_prompt_style_dict(theme: CLITheme) -> dict[str, str]:
    return {
        "status": ptk_style(theme, "status_fg"),
        "status.separator": ptk_style(theme, "separator"),
        "status.accent": ptk_style(theme, "status_accent"),
        "status.spinner": ptk_style(theme, "spinner"),
        "status.notice.warning": ptk_style(theme, "prompt_busy"),
        "status.notice.error": ptk_style(theme, "error"),
        "prompt": ptk_style(theme, "prompt", bold=True),
        "prompt.busy": ptk_style(theme, "prompt_busy", bold=True),
        "prompt.error": ptk_style(theme, "prompt_error", bold=True),
        "composer": ptk_style(theme, "prompt", bold=True),
        "composer.busy": ptk_style(theme, "prompt_busy", bold=True),
        "composer.error": ptk_style(theme, "prompt_error", bold=True),
        "composer.queued": ptk_style(theme, "prompt_busy", bold=True),
        "composer.form": ptk_style(theme, "status_accent", bold=True),
        "input-border": ptk_style(theme, "input_border"),
        "input-area": "",
        "text-area": "",
        "text-area.prompt": "",
        "slash-hint": ptk_style(theme, "separator"),
        "slash-panel": ptk_style(theme, "status_fg"),
        "slash-panel.name": ptk_style(theme, "status_accent", bold=True),
        "slash-panel.desc": ptk_style(theme, "status_fg"),
        "slash-panel.selected": ptk_style(theme, "status_fg", bg_slot="input_border"),
        "slash-panel.selected.name": ptk_style(
            theme,
            "status_accent",
            bg_slot="input_border",
            bold=True,
        ),
        "slash-panel.selected.desc": ptk_style(
            theme,
            "status_fg",
            bg_slot="input_border",
        ),
        "slash-panel.empty": ptk_style(theme, "status_fg"),
        "slash-panel.more": ptk_style(theme, "separator"),
        # Composed after the row's own class (rendering/slash_panel.py), so
        # a selected row keeps its background under these.
        "slash-panel.hint": ptk_style(theme, "diagnostic"),
        "slash-panel.target": ptk_style(theme, "status_accent"),
        "slash-panel.marker": ptk_style(theme, "diagnostic"),
        "slash-panel.marker.mutates": ptk_style(theme, "warning", bold=True),
        "form-panel": ptk_style(theme, "status_fg"),
        "form-panel.title": ptk_style(theme, "status_accent", bold=True),
        "form-panel.tab": ptk_style(theme, "status_fg"),
        "form-panel.tab.active": ptk_style(
            theme,
            "status_accent",
            bg_slot="input_border",
            bold=True,
        ),
        "form-panel.search": ptk_style(theme, "status_fg"),
        "form-panel.placeholder": ptk_style(theme, "separator"),
        "form-panel.footer": ptk_style(theme, "separator"),
        "form-panel.more": ptk_style(theme, "separator"),
        "queued-panel": ptk_style(theme, "status_fg"),
        "queued-panel.index": ptk_style(theme, "prompt_busy", bold=True),
        "queued-panel.more": ptk_style(theme, "separator"),
    }


_PEER_RESET_ERRORS = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)


def _is_peer_connection_reset(context: Mapping[str, Any]) -> bool:
    """Whether a loop exception is only a peer closing a socket under us.

    On Windows the proactor loop's ``_call_connection_lost`` calls
    ``sock.shutdown()`` on a socket the server already reset and lets the
    ``WinError 10054`` escape to the loop handler (CPython gh-83413). It
    happens when the backend drops an idle keep-alive or stream connection,
    and the transport layer already handles the drop itself, so nothing is
    lost by staying quiet.
    """

    return isinstance(context.get("exception"), _PEER_RESET_ERRORS)


def _loop_exception_handler(
    app: Any, loop: asyncio.AbstractEventLoop, context: dict[str, Any]
) -> None:
    """Drop peer connection resets; hand everything else to prompt_toolkit.

    prompt_toolkit's own handler prints the traceback over the transcript and
    blocks on "Press ENTER to continue...", which a harmless reset should
    never trigger mid-turn.
    """

    if _is_peer_connection_reset(context):
        return
    handle = getattr(app, "_handle_exception", None)
    if callable(handle):
        handle(loop, context)
    else:
        loop.default_exception_handler(context)


def _can_retry_connection(client: Any) -> bool:
    """A placeholder the reconnect watcher can upgrade: a saved profile whose
    backend was down, or a tokenless launch waiting on its local backend."""

    return bool(getattr(client, "can_reconnect", False)) or bool(
        getattr(client, "can_local_login", False)
    )


def _disconnected_notice_text(client: Any, *, auto_reconnect: bool = False) -> str:
    """Notice text for a disconnected client.

    Precedence: a detected alternate backend (``suggested_url``) wins everywhere,
    since "your backend moved to <url>" is the most actionable thing to say. Then,
    when ``auto_reconnect`` is set (the Rich REPL, where the reconnect watcher
    runs) and the client retained a saved profile, promise the automatic retry so
    the user knows they can just wait. Otherwise fall back to the client's own
    ``startup_error`` (which, for the plain/full-screen paths, points at
    ``/reconnect``), or the generic disconnect prompt.
    """

    suggested = str(getattr(client, "suggested_url", "") or "")
    if suggested:
        failed = str(getattr(client, "reconnect_api_url", "") or "")
        where = f" (your saved connection points at {failed})" if failed else ""
        return (
            f"A Nymeria backend is running at {suggested}{where}. "
            f"Run /login {suggested} to switch to it."
        )
    if auto_reconnect and getattr(client, "can_local_login", False):
        from .transport.api import LOCAL_DOWN_THEN_AUTO, local_backend_down_message

        return local_backend_down_message(
            str(getattr(client, "local_login_url", "") or ""), then=LOCAL_DOWN_THEN_AUTO
        )
    if auto_reconnect and getattr(client, "can_reconnect", False):
        url = str(getattr(client, "reconnect_api_url", "") or "")
        return (
            f"Backend at {url} is not reachable yet; reconnecting automatically "
            "when it comes up (or run /reconnect)."
        )
    return str(getattr(client, "startup_error", "") or "") or DISCONNECTED_MESSAGE
