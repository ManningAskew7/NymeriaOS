"""REST/SSE-backed CLI transport."""

from __future__ import annotations

import asyncio
import copy
import os
import uuid
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol
from urllib.parse import urlsplit

import httpx

from ....triggers.api_client import NymeriaAPIClient
from ..credentials import (
    CLIConnectionProfile,
    load_cli_config,
    local_auto_login_enabled,
    save_active_profile,
)
from ..events import (
    PROMPT_QUEUE_PROMOTED,
    DoneEvent,
    ErrorEvent,
    NormalizedEvent,
    PromptQueueEvent,
    normalize_stream_event,
)
from .base import AgentClient, Attachment, queue_observer_events
from .disconnected import DisconnectedAgentClient

if TYPE_CHECKING:
    from .local_login import LocalAccountStore, LocalInstall

TransportMode = Literal["api", "local", "auto"]

DEFAULT_API_URL = "http://localhost:8000"


def default_api_url(environ: Mapping[str, str] | None = None) -> str:
    """The loopback URL of the instance this project root is configured for.

    run.py loads the project's dotenv into the process environment before the
    CLI starts, so ``API_PORT`` here is the port `nymeria init` wrote (8010 on
    a non-default install). A bare install with nothing configured falls back
    to the conventional :8000.
    """

    env = os.environ if environ is None else environ
    port = _clean_optional(env.get("API_PORT"))
    if port and port.isdigit():
        return f"http://localhost:{port}"
    return DEFAULT_API_URL


def token_rejected_message(api_url: str, *, detail: str = "") -> str:
    """Actionable copy for a CLI token the backend rejected (HTTP 401 only).

    A rejected saved token is almost always an expired one (the 24-hour
    bootstrap token, or a personal token past its TTL); the backend answers a
    bare "Invalid API key" either way, so say what that means and where a
    replacement comes from. 401 is the ONLY code that means this: 403 is an
    authorization refusal against a perfectly good token ("Act-As requires
    admin", "Admin only", the admin-gated tool toggles), which every non-admin
    CLI user meets routinely because the client act-as headers every call.
    """

    reason = f" ({detail})" if detail else ""
    return (
        f"{api_url} rejected the CLI token{reason}: it has probably expired or "
        "been revoked. Run /login again with a new token (mint one with "
        "`nymeria users issue-token <user-id>` on the host)."
    )


def saved_token_refused_reason(
    api_url: str, *, status_code: int | None, detail: str, user_id: str
) -> str:
    """Why `/login` is asking for a token after trying the saved one (#101 entry 16).

    Shown AS PART OF the secret prompt, because the follow-footer REPL renders
    command output only after the command returns, i.e. after the prompt.
    401 alone means expired or revoked; 403 is an authorization refusal of a
    working token (usually Act-As without admin, see
    ``token_rejected_message``), so it never says "expired". Never carries the
    token itself.
    """

    if status_code == 401:
        reason = f" ({detail})" if detail else ""
        return (
            f"The saved token was rejected by {api_url}{reason}: it has probably "
            "expired or been revoked. Paste a new one (mint one on the host with "
            f"`nymeria users issue-token {user_id}`)."
        )
    if status_code == 403:
        reason = f" ({detail})" if detail else ""
        return (
            f"{api_url} refused the saved token for {user_id}{reason}. "
            "Enter a token for that account."
        )
    if status_code is not None:
        reason = f"HTTP {status_code}" + (f": {detail}" if detail else "")
        return f"{api_url} did not accept the saved token ({reason})."
    reason = f" ({detail})" if detail else ""
    return f"{api_url} did not accept the saved token{reason}."


def saved_token_refused_cancel_note(
    api_url: str, *, status_code: int | None, user_id: str
) -> str:
    """The sentence a cancelled `/login` adds after the saved token was refused."""

    if status_code == 401:
        return (
            f"The saved token no longer works for {api_url}; mint a new one on the "
            f"host with `nymeria users issue-token {user_id}`."
        )
    status = f" (HTTP {status_code})" if status_code is not None else ""
    return f"The saved token was not accepted by {api_url}{status}."


# Exception shapes that mean "the connection dropped", not "the request was
# rejected": these trigger the turn re-attach recovery path in stream_chat.
# httpx.TransportError covers connect/read/write errors and timeouts;
# HTTPStatusError deliberately stays on the plain error path.
CONNECTION_ERRORS: tuple[type[Exception], ...] = (httpx.TransportError,)

# Turn-recovery backoff (mirrors the GUI clients' reconnect posture).
RECOVERY_BASE_DELAY_SECONDS = 2.0
RECOVERY_MAX_DELAY_SECONDS = 15.0
RECOVERY_MAX_ATTEMPTS = 20


def _track_turn_cursor(
    raw_event: Mapping[str, Any],
    turn_id: str | None,
    last_seq: int,
) -> tuple[str | None, int]:
    """Advance the (turn_id, last_seq) re-attach cursor from a raw event."""

    if raw_event.get("type") == "turn_started":
        new_id = raw_event.get("turn_id")
        if isinstance(new_id, str) and new_id:
            turn_id = new_id
    seq = raw_event.get("seq")
    if isinstance(seq, int) and seq > last_seq:
        last_seq = seq
    return turn_id, last_seq

# Startup-failure codes that mean "the backend is not up yet" rather than "the
# credentials are wrong". Only these are worth retrying automatically from a
# saved profile; an auth failure needs a fresh /login, not a silent retry.
RECONNECTABLE_STARTUP_CODES = frozenset({"api_unavailable", "api_connection_error"})


class CLITransportRuntimeConfig(Protocol):
    """Subset of ``CLIRuntimeConfig`` needed for transport selection."""

    @property
    def transport(self) -> TransportMode: ...
    @property
    def api_url(self) -> str | None: ...
    @property
    def api_key(self) -> str | None: ...
    @property
    def user_id(self) -> str: ...
    @property
    def user_id_explicit(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class APIConnectionConfig:
    """Resolved API connection settings for the CLI transport."""

    api_url: str = DEFAULT_API_URL
    api_key: str | None = None
    user_id: str = "default"
    explicit_api_url: bool = False
    explicit_api_key: bool = False
    api_url_source: str = "default"
    api_key_source: str = ""
    user_id_source: str = "default"
    # The environment variable that supplied the key when its source is "env"
    # (one of three), so startup copy can name it and its file (#101 15a).
    api_key_env_var: str = ""

    @property
    def has_api_key(self) -> bool:
        return bool(self.api_key and self.api_key.strip())

    @property
    def explicitly_configured(self) -> bool:
        return self.explicit_api_url or self.explicit_api_key

    @property
    def from_saved_profile(self) -> bool:
        return self.api_key_source == "saved" or self.api_url_source == "saved"


@dataclass(slots=True)
class APITransportStartupError(RuntimeError):
    """Structured startup error for API transport selection failures."""

    message: str
    code: str
    api_url: str
    status_code: int | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        RuntimeError.__init__(self, self.message)

    def as_event(self, *, thread_id: str | None = None) -> ErrorEvent:
        """Represent the startup failure as a normalized CLI error event."""

        details = {
            "api_url": self.api_url,
            **copy.deepcopy(self.details),
        }
        if self.status_code is not None:
            details["status_code"] = self.status_code
        return ErrorEvent(
            thread_id=thread_id,
            content=self.message,
            code=self.code,
            details=details,
        )


class APIAgentClient:
    """CLI ``AgentClient`` implementation backed by ``NymeriaAPIClient``."""

    supports_autonomous_stream = True

    def __init__(
        self,
        api: NymeriaAPIClient,
        *,
        base_url: str | None = None,
        default_user_id: str = "default",
    ) -> None:
        self.api = api
        self.base_url = (base_url or getattr(api, "base_url", DEFAULT_API_URL)).rstrip("/")
        self.default_user_id = default_user_id or "default"
        # One line the REPL prints at startup (select_agent_client sets it when
        # the URL or token came from an env file, #101 15a); "" when silent.
        self.startup_notice = ""
        # True when this launch signed itself in to the local backend
        # (transport/local_login.py), so a one-shot also reports it.
        self.signed_in_locally = False

    @property
    def connection_label(self) -> str:
        return f"api {self.base_url}"

    async def close(self) -> None:
        """Close the wrapped API client's HTTP pool when supported."""

        close_attr = getattr(self.api, "close", None)
        if callable(close_attr):
            close: Any = close_attr
            await close()

    async def aclose(self) -> None:
        """httpx-style alias for close."""

        await self.close()

    async def stream_chat(
        self,
        message: str,
        thread_id: str,
        user_id: str = "default",
        attachments: Sequence[Attachment] | None = None,
        *,
        mark_thread_taken: bool = False,
        **options: Any,
    ) -> AsyncIterator[NormalizedEvent]:
        """Stream API SSE chat events as normalized CLI events.

        Connection drops mid-turn do not end the turn locally: the backend
        keeps executing and buffers the turn's events, so this generator
        re-attaches via GET /threads/{id}/turn/stream and resumes from the
        last seen ``seq`` (suffix-only replay: a terminal cannot unprint the
        prefix the way the GUI clients rebuild their reply bubble). Only when
        the turn is genuinely gone (API restart, buffer expired) does it
        yield an honest ``turn_lost`` error event.

        ``mark_thread_taken`` adds one ``PROMPT_QUEUE_PROMOTED`` event where
        the request takes the thread (see ``AgentClient.stream_chat``).
        """

        async for event in self._stream_request(
            message,
            thread_id,
            user_id,
            attachments,
            options,
            queue_observer=False,
            mark_thread_taken=mark_thread_taken,
        ):
            yield event

    async def stream_queued_prompt(
        self,
        message: str,
        thread_id: str,
        user_id: str = "default",
    ) -> AsyncIterator[NormalizedEvent]:
        """Send ``message`` to a thread whose turn is running and report its fate.

        The same POST /chat as ``stream_chat``: the backend queues the prompt
        and the running turn absorbs it at its next tool boundary. What comes
        back is narrowed by ``queue_observer_events`` (see it for the
        contract), because the running turn's own stream already renders the
        output this one mirrors.
        """

        async for event in queue_observer_events(
            self._stream_request(
                message,
                thread_id,
                user_id,
                None,
                {},
                queue_observer=True,
                mark_thread_taken=True,
            ),
            thread_id=thread_id,
        ):
            yield event

    async def _stream_request(
        self,
        message: str,
        thread_id: str,
        user_id: str,
        attachments: Sequence[Attachment] | None,
        options: Mapping[str, Any],
        *,
        queue_observer: bool,
        mark_thread_taken: bool,
    ) -> AsyncIterator[NormalizedEvent]:
        selected_user_id = self._selected_user_id(user_id)
        turn_id: str | None = None
        last_seq = 0
        terminal_seen = False
        prompt_queued_seen = False
        dispatched_to: dict[str, Any] | None = None
        try:
            async for raw_event in self.api.chat_stream(
                message=message,
                thread_id=thread_id,
                user_id=selected_user_id,
                attachments=_attachment_dicts(attachments),
                is_self_invoke=bool(options.get("is_self_invoke", False)),
                trigger_override=options.get("trigger_override"),
                force_unsupported_attachments=bool(
                    options.get("force_unsupported_attachments", False)
                ),
                # The CLI renders a fallback-hold reclaim offer (#439).
                supports_reclaim_offers=True,
                client="cli",
            ):
                turn_id, last_seq = _track_turn_cursor(raw_event, turn_id, last_seq)
                event_type = raw_event.get("type")
                if event_type == "turn_replay_gap":
                    from ....core.turn_stream_buffer import TURN_REPLAY_GAP_MESSAGE

                    yield ErrorEvent(thread_id=thread_id, content=TURN_REPLAY_GAP_MESSAGE,
                                     code="turn_replay_gap", details={"turn_id": raw_event.get("turn_id")})
                    return
                if event_type == "turn_started":
                    # Identity marker, not a renderable event. It is also the
                    # proof that this request took the thread.
                    if mark_thread_taken:
                        yield PromptQueueEvent(
                            thread_id=thread_id, kind=PROMPT_QUEUE_PROMOTED
                        )
                    continue
                if event_type in ("done", "error"):
                    terminal_seen = True
                elif event_type == "prompt_queued":
                    # ONLY prompt_queued proves the queued outcome. The legacy
                    # bare "queued" event also fires on paths that still become
                    # the holder (lock handoff / queue-closing races: queued,
                    # then turn_started, then a full holder turn), so treating
                    # it as a queue marker would re-suppress recovery for
                    # exactly the stuck-spinner case this path exists to fix.
                    prompt_queued_seen = True
                elif event_type == "dispatched":
                    raw_dispatch = raw_event.get("dispatched_to")
                    dispatched_to = (
                        dict(raw_dispatch) if isinstance(raw_dispatch, Mapping) else {}
                    )
                yield normalize_stream_event(raw_event, default_thread_id=thread_id)
        except CONNECTION_ERRORS as exc:
            if terminal_seen:
                # The turn already finished on the wire; a drop during the
                # server's stream close has nothing left to recover, and the
                # recovery loop would degrade it to a spurious turn_lost.
                return
            if queue_observer and turn_id is None:
                # Nothing of its own to re-attach to: with no turn id the
                # recovery below matches ANY live turn on the thread and
                # would replay the running turn into this stream.
                return
            recovery_cause = exc
        except Exception as exc:  # noqa: BLE001 - stream path must report errors.
            yield _error_event_from_exception(
                exc,
                api_url=self.base_url,
                thread_id=thread_id,
                default_code="api_transport_error",
            )
            return
        else:
            if terminal_seen or prompt_queued_seen or turn_id is None:
                # Nothing to recover: the turn ended properly, or this stream
                # was a queued/ack shape that never held a turn. A genuinely
                # queued composer also never sees a turn_started (the holder's
                # is route-synthesized on the holder stream only), so the
                # turn_id guard covers it; prompt_queued is defense in depth.
                return
            if dispatched_to is not None:
                # Dispatched turn (/quick, thread mention): the server buffers
                # it under the TARGET thread while this stream is tagged with
                # the origin thread, so re-attach recovery here would poll the
                # wrong thread and end in a spurious turn_lost AFTER output
                # already rendered. Finalize locally instead: a dispatched
                # done is ignored for context/usage accounting by the reducer,
                # so this only clears the streaming state.
                yield DoneEvent(
                    thread_id=thread_id,
                    status="complete",
                    dispatched_to=dispatched_to,
                )
                return
            # Clean stream end WITHOUT a terminal event on a holder turn we
            # were attached to (turn_started seen). The server buffers every
            # holder turn's tail including its done frame, and it withholds
            # the wire copy whenever a turn-end disconnect probe latched (a
            # probe that can misfire while the socket is actually fine), so
            # a silent end here does not mean the turn is over for the UI:
            # without a reduced terminal the spinner sticks on "Streaming".
            # Drain the buffered tail via the same re-attach recovery used
            # for dropped connections.
            recovery_cause = RuntimeError(
                "chat stream ended without a terminal event"
            )

        # Recovery: the POST /chat connection dropped mid-turn, or ended
        # cleanly while withholding the turn's terminal event.
        async for event in self._recover_interrupted_turn(
            thread_id=thread_id,
            user_id=selected_user_id,
            turn_id=turn_id,
            last_seq=last_seq,
            cause=recovery_cause,
        ):
            yield event

    async def _recover_interrupted_turn(
        self,
        *,
        thread_id: str,
        user_id: str,
        turn_id: str | None,
        last_seq: int,
        cause: Exception,
    ) -> AsyncIterator[NormalizedEvent]:
        """Re-attach to a dropped turn, resuming output from ``last_seq``.

        Bounded backoff loop: each pass polls thread status, re-attaches when
        the turn's buffer is available, and resets the attempt budget whenever
        replayed events actually flow (so a long turn surviving several drops
        is not abandoned). Ends silently after the turn's terminal event, or
        with a ``turn_lost`` error event when the turn cannot be recovered.
        """

        attempt = 0
        while attempt < RECOVERY_MAX_ATTEMPTS:
            attempt += 1
            status: Mapping[str, Any] | None = None
            try:
                raw_status = await self.api.get_thread_status(thread_id, user_id=user_id)
                status = raw_status if isinstance(raw_status, Mapping) else None
            except Exception:  # noqa: BLE001 - backend unreachable; keep retrying.
                status = None

            if status is not None:
                raw_turn = status.get("turn")
                turn = raw_turn if isinstance(raw_turn, Mapping) else None
                turn_matches = turn is not None and (
                    not turn_id or turn.get("turn_id") == turn_id
                )
                if turn is not None and turn_matches:
                    outcome: str | None = None
                    progressed = False
                    try:
                        async for raw_event in self.api.reattach_turn_stream(
                            thread_id,
                            user_id=user_id,
                            turn_id=str(turn.get("turn_id") or "") or None,
                            from_seq=last_seq,
                        ):
                            event_type = raw_event.get("type")
                            if event_type in ("turn_attach", "turn_started"):
                                continue
                            if event_type == "turn_replay_gap":
                                # Overflow evicted events past our cursor
                                # MID-stream (the attach-time 410 only covers
                                # pre-existing gaps); the remainder cannot be
                                # replayed faithfully. The server ends the
                                # stream right after this frame.
                                outcome = "gone"
                                continue
                            turn_id, last_seq = _track_turn_cursor(
                                raw_event, turn_id, last_seq
                            )
                            progressed = True
                            yield normalize_stream_event(
                                raw_event, default_thread_id=thread_id
                            )
                            if event_type in ("done", "error"):
                                outcome = "finished"
                    except CONNECTION_ERRORS:
                        outcome = None  # dropped again: back off and retry
                    except Exception as exc:  # noqa: BLE001
                        if _status_code(exc) in (404, 410):
                            # Buffer replaced/expired or replay gap: the rest
                            # of this turn cannot be recovered here.
                            outcome = "gone"
                        else:
                            outcome = None
                    else:
                        if outcome != "finished":
                            # Clean stream end without a terminal event: the
                            # turn's writer died without finishing.
                            outcome = "gone"
                    if outcome == "finished":
                        return
                    if outcome == "gone":
                        break
                    if progressed:
                        attempt = 0
                elif not status.get("processing"):
                    # Turn is gone (API restart, buffer expired, or another
                    # turn already ran).
                    break
                # else: thread busy with an unattachable turn; keep waiting.

            await asyncio.sleep(
                min(RECOVERY_BASE_DELAY_SECONDS * attempt, RECOVERY_MAX_DELAY_SECONDS)
            )

        yield ErrorEvent(
            thread_id=thread_id,
            content=(
                "Lost connection while this reply was streaming and could not "
                "rejoin it. The turn may still finish on the server; its result "
                "is saved to the thread history."
            ),
            code="turn_lost",
            details={"api_url": self.base_url, "cause": str(cause)},
        )

    async def stream_autonomous(
        self,
        user_id: str = "default",
        *,
        client_id: str | None = None,
    ) -> AsyncIterator[NormalizedEvent]:
        """Stream API autonomous SSE events as normalized CLI events."""

        selected_user_id = self._selected_user_id(user_id)
        try:
            async for raw_event in self.api.autonomous_stream(
                user_id=selected_user_id,
                act_as=selected_user_id,
                client_id=client_id,
            ):
                yield normalize_stream_event(raw_event)
        except Exception as exc:  # noqa: BLE001 - background stream reports status.
            yield _error_event_from_exception(
                exc,
                api_url=self.base_url,
                thread_id=None,
                default_code="api_autonomous_stream_error",
            )

    async def stop(
        self,
        thread_id: str,
        user_id: str | None = None,
    ) -> Mapping[str, Any]:
        return await self.api.stop(thread_id, user_id=self._selected_user_id(user_id))

    async def withdraw_queued_prompt(
        self,
        thread_id: str,
        prompt_id: str,
        user_id: str | None = None,
    ) -> bool:
        """Take a queued prompt back out of the backend's queue.

        True: it was still queued, and now no turn will ever read it. False:
        the backend no longer queues it (a turn absorbed it, or a stop or a
        failure removed it; the prompt's own stream says which). The backend
        decides this atomically against absorption. Raises when it gave no
        such answer.
        """

        try:
            await self.api.withdraw_queued_prompt(
                thread_id, prompt_id, user_id=self._selected_user_id(user_id)
            )
        except httpx.HTTPStatusError as exc:
            # Only the route's own 404 says "not queued": an unknown act-as
            # user and a backend without the route answer 404 as well.
            if _status_code(exc) == 404 and "prompt_not_queued" in _response_detail(exc):
                return False
            raise
        return True

    async def get_history(
        self,
        thread_id: str,
        user_id: str | None = None,
        *,
        include_internal: bool = False,
        **_options: Any,
    ) -> Mapping[str, Any]:
        return await self.api.get_history(
            thread_id,
            include_internal=include_internal,
            user_id=self._selected_user_id(user_id),
        )

    async def list_threads(
        self,
        user_id: str = "default",
    ) -> Sequence[Mapping[str, Any]]:
        return await self.api.list_threads(self._selected_user_id(user_id))

    async def list_thread_teams(
        self,
        user_id: str = "default",
    ) -> Sequence[Mapping[str, Any]]:
        return await self.api.list_thread_teams(self._selected_user_id(user_id))

    async def list_todos(
        self,
        user_id: str = "default",
        *,
        filter_status: str | None = None,
        thread_id: str | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        return await self.api.list_todos(
            self._selected_user_id(user_id),
            filter_status=filter_status,
            thread_id=thread_id,
        )

    async def list_triggers(
        self,
        user_id: str = "default",
        *,
        enabled_only: bool = False,
        thread_id: str | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        return await self.api.list_triggers(
            self._selected_user_id(user_id),
            enabled_only=enabled_only,
            thread_id=thread_id,
        )

    async def get_context_stats(
        self,
        thread_id: str,
        user_id: str | None = None,
    ) -> Mapping[str, Any]:
        return await self.api.get_context_stats(
            thread_id,
            user_id=self._selected_user_id(user_id),
        )

    async def create_thread(
        self,
        user_id: str = "default",
        *,
        thread_id: str | None = None,
        title: str | None = None,
    ) -> Mapping[str, Any]:
        selected_user_id = self._selected_user_id(user_id)
        selected_thread_id = thread_id or str(uuid.uuid4())[:8]
        claimed = await self.api.claim_thread(
            selected_thread_id,
            selected_user_id,
            title=title,
            platform="cli",
        )
        payload: dict[str, Any] = {
            "thread_id": selected_thread_id,
            "title": title or "New Chat",
            "title_source": "user" if title else "default",
            "platform": "cli",
        }
        payload.update(copy.deepcopy(dict(claimed)))
        return payload

    async def update_thread_metadata(
        self,
        thread_id: str,
        user_id: str | None = None,
        *,
        title: str | None = None,
        pinned: bool | None = None,
    ) -> Mapping[str, Any]:
        return await self.api.update_thread_metadata(
            thread_id,
            self._selected_user_id(user_id),
            title=title,
            pinned=pinned,
        )

    async def delete_thread(
        self,
        thread_id: str,
        user_id: str | None = None,
    ) -> Mapping[str, Any]:
        return await self.api.delete_thread(
            thread_id,
            user_id=self._selected_user_id(user_id),
        )

    async def branch_thread(
        self,
        thread_id: str,
        user_id: str | None = None,
        *,
        title: str | None = None,
        from_message_index: int | None = None,
    ) -> Mapping[str, Any]:
        return await self.api.branch_thread(
            thread_id,
            title=title,
            from_message_index=from_message_index,
            user_id=self._selected_user_id(user_id),
        )

    async def rewind_thread(
        self,
        thread_id: str,
        steps: int = 1,
        user_id: str | None = None,
    ) -> Mapping[str, Any]:
        return await self.api.rewind_thread(
            thread_id,
            steps=steps,
            user_id=self._selected_user_id(user_id),
        )

    async def execute_command(
        self,
        command: str,
        *,
        thread_id: str | None = None,
        source: str = "cli",
        actor: str | None = None,
        surface: str | None = None,
        user_id: str | None = None,
        supports_forms: bool = False,
    ) -> Mapping[str, Any]:
        selected_user_id = self._selected_user_id(user_id)
        return await self.api.execute_command(
            command,
            thread_id=thread_id,
            source=source,
            actor=actor,
            surface=surface,
            user_id=selected_user_id,
            supports_forms=supports_forms,
        )

    async def list_commands(
        self,
        *,
        source: str | None = None,
        actor: str | None = None,
        surface: str | None = None,
        user_id: str | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        return await self.api.list_commands(
            source=source,
            actor=actor,
            surface=surface,
            user_id=self._selected_user_id(user_id),
        )

    async def post_cli_config_result(
        self,
        command_id: str,
        result: Mapping[str, Any],
        user_id: str | None = None,
    ) -> Mapping[str, Any]:
        """Ack a ``cli_config`` autonomous event (first ack wins server-side)."""
        return await self.api.post_cli_config_result(
            command_id,
            dict(result),
            user_id=self._selected_user_id(user_id),
        )

    def _selected_user_id(self, user_id: str | None) -> str:
        if user_id and (user_id != "default" or self.default_user_id == "default"):
            return user_id
        return self.default_user_id


def resolve_api_connection_config(
    runtime_config: CLITransportRuntimeConfig | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    saved_profile: CLIConnectionProfile | None = None,
) -> APIConnectionConfig:
    """Resolve API URL/key from CLI flags, env, saved profile, then defaults."""

    env = os.environ if environ is None else environ
    if saved_profile is None and environ is None:
        saved_profile = load_cli_config().active

    cli_url = _clean_optional(getattr(runtime_config, "api_url", None))
    cli_key = _clean_optional(getattr(runtime_config, "api_key", None))
    env_url = _clean_optional(env.get("NYMERIA_API_URL"))
    env_key_var = next(
        (
            var
            for var in ("NYMERIA_CLI_API_KEY", "NYMERIA_SERVICE_TOKEN", "NYMERIA_API_KEY")
            if _clean_optional(env.get(var))
        ),
        "",
    )
    env_key = _clean_optional(env.get(env_key_var)) if env_key_var else None
    saved_url = _clean_optional(saved_profile.api_url if saved_profile else None)
    saved_key = _clean_optional(saved_profile.api_key if saved_profile else None)

    api_url, api_url_source = _select_value(
        (cli_url, "flag"),
        (env_url, "env"),
        (saved_url, "saved"),
        (default_api_url(env), "default"),
    )
    api_key, api_key_source = _select_value(
        (cli_key, "flag"),
        (env_key, "env"),
        (saved_key, "saved"),
    )

    runtime_user_id = getattr(runtime_config, "user_id", "default") or "default"
    user_id_explicit = bool(getattr(runtime_config, "user_id_explicit", False)) or (
        runtime_user_id != "default"
    )
    saved_user_id = _clean_optional(saved_profile.user_id if saved_profile else None)
    if user_id_explicit:
        user_id = runtime_user_id
        user_id_source = "flag"
    elif saved_user_id:
        user_id = saved_user_id
        user_id_source = "saved"
    else:
        user_id = runtime_user_id
        user_id_source = "default"

    return APIConnectionConfig(
        api_url=api_url.rstrip("/"),
        api_key=api_key,
        user_id=user_id,
        explicit_api_url=bool(cli_url or env_url),
        explicit_api_key=bool(cli_key or env_key),
        api_url_source=api_url_source,
        api_key_source=api_key_source,
        user_id_source=user_id_source,
        api_key_env_var=env_key_var if api_key_source == "env" else "",
    )


def _env_var_file(var: str, env: Mapping[str, str]) -> Path | None:
    """The env file the value of ``var`` came from; None for the shell or unset.

    ``config.settings`` is already loaded by the time the CLI runs (run.py's
    boot load goes through it), so this import costs nothing.
    """

    value = env.get(var) if var else None
    if not value:
        return None
    from ....config.settings import env_file_source

    return env_file_source(var, value)


def _env_file_parts(
    config: APIConnectionConfig, env: Mapping[str, str]
) -> list[tuple[str, Path]]:
    """``(variable, file)`` for each connection value an env FILE supplied."""

    names = ("NYMERIA_API_URL" if config.api_url_source == "env" else "", config.api_key_env_var)
    parts = []
    for var in names:
        source = _env_var_file(var, env)
        if source is not None:
            parts.append((var, source))
    return parts


def _provenance_suffix(parts: list[tuple[str, Path]]) -> str:
    """`` (VAR set in FILE; ...)`` for a failure message, or "" (#101 15a review).

    Every startup failure names the env files behind it, not only a rejected
    env token: an unreachable `http://nymeria-api:8000` from another install's
    `.env.docker` is the same trap as its token.
    """

    if not parts:
        return ""
    where = "; ".join(f"{var} set in {source}" for var, source in parts)
    return f" ({where}; if this is the wrong install, check NYMERIA_PROJECT_ROOT)"


def _stop_hint(var: str, source: Path | None) -> tuple[str, str]:
    """``(where, how to stop it)`` for a variable from a file or the shell."""

    if source is not None:
        return (
            f"{var} (set in {source})",
            f"remove it from {source}, or point NYMERIA_PROJECT_ROOT at the "
            "install you mean to use",
        )
    return f"{var} (from your shell environment)", "unset it"


def env_token_rejected_message(
    api_url: str, var: str, source: Path | None, *, detail: str = ""
) -> str:
    """A 401 for a token the CLI took from the environment (#101 15a).

    It wins over the saved /login connection on EVERY launch, so the copy
    names the variable, where it came from, and how to stop it, not just
    "/login": a /login fixes this session and the next launch fails again.
    """

    reason = f" ({detail})" if detail else ""
    where, permanent = _stop_hint(var, source)
    return (
        f"{api_url} rejected the token in {where}{reason}. That variable wins "
        "over your saved /login connection on every launch: run /reconnect if "
        "your saved connection still works, or /login with a token for this "
        f"backend, and {permanent} to stop this."
    )


def env_url_rejected_message(
    api_url: str, source: Path | None, *, detail: str = ""
) -> str:
    """A 401 for the saved token sent to a URL taken from the environment."""

    reason = f" ({detail})" if detail else ""
    where, permanent = _stop_hint("NYMERIA_API_URL", source)
    return (
        f"{api_url} rejected your saved token{reason}. That URL comes from "
        f"{where}, which wins over your saved /login connection on every "
        f"launch: run /reconnect to use your saved connection, and {permanent} "
        "to stop this."
    )


def _env_connection_notice(config: APIConnectionConfig, env: Mapping[str, str]) -> str:
    """Name a URL/token the CLI took from an env FILE, or "" (#101 15a).

    Values from a loaded env file are ambient: a lost NYMERIA_PROJECT_ROOT
    export silently swaps in another install's file and the CLI drives that
    install. Shell exports, flags, and the saved profile are deliberate and
    stay silent.
    """

    parts = [f"{var} from {source}" for var, source in _env_file_parts(config, env)]
    if not parts:
        return ""
    return (
        f"Connected to {config.api_url} using {', '.join(parts)}. Env-file values "
        "win over a saved /login connection; if this is the wrong backend, check "
        "NYMERIA_PROJECT_ROOT."
    )


def create_api_agent_client(
    runtime_config: CLITransportRuntimeConfig | None = None,
    *,
    api_client_factory: Callable[..., Any] = NymeriaAPIClient,
    environ: Mapping[str, str] | None = None,
    saved_profile: CLIConnectionProfile | None = None,
) -> APIAgentClient:
    """Create an API transport from resolved runtime configuration."""

    config = resolve_api_connection_config(
        runtime_config,
        environ=environ,
        saved_profile=saved_profile,
    )
    if not config.has_api_key:
        raise APITransportStartupError(
            "API transport requires an API token. Run /login or pass --api-key.",
            code="api_auth_missing",
            api_url=config.api_url,
        )

    api = api_client_factory(base_url=config.api_url, api_key=config.api_key)
    return APIAgentClient(
        api,
        base_url=config.api_url,
        default_user_id=config.user_id,
    )


async def validate_api_agent_client(
    config: APIConnectionConfig,
    *,
    api_client_factory: Callable[..., Any] = NymeriaAPIClient,
) -> APIAgentClient:
    """Create and validate an API client with health and identity checks."""

    if not config.has_api_key:
        raise APITransportStartupError(
            "API transport requires an API token. Run /login or pass --api-key.",
            code="api_auth_missing",
            api_url=config.api_url,
        )

    api = api_client_factory(base_url=config.api_url, api_key=config.api_key)
    api_client = APIAgentClient(
        api,
        base_url=config.api_url,
        default_user_id=config.user_id,
    )

    try:
        healthy = await api.health()
        if not healthy:
            raise APITransportStartupError(
                f"Nymeria API at {config.api_url} did not pass its health check.",
                code="api_unavailable",
                api_url=config.api_url,
            )

        await api.get_me(act_as=config.user_id or None)
    except APITransportStartupError:
        await _close_api_client(api)
        raise
    except Exception as exc:  # noqa: BLE001 - startup must surface structured errors.
        await _close_api_client(api)
        raise _startup_error_from_exception(exc, api_url=config.api_url) from exc

    return api_client


async def select_agent_client(
    runtime_config: CLITransportRuntimeConfig,
    *,
    local_client: AgentClient | None = None,
    api_client_factory: Callable[..., Any] = NymeriaAPIClient,
    environ: Mapping[str, str] | None = None,
    saved_profile: CLIConnectionProfile | None = None,
    local_install: LocalInstall | None = None,
) -> AgentClient:
    """Select API, disconnected, or explicit local transport.

    ``local_install`` (the real launch passes ``find_local_install()``) lets a
    launch with no usable token sign in to a backend on this machine by
    itself; see ``transport/local_login.py``. None keeps the old behavior.
    """

    mode = getattr(runtime_config, "transport", "auto")
    if mode == "local":
        if local_client is None:
            raise APITransportStartupError(
                "Local transport was requested but no local client is available.",
                code="local_transport_unavailable",
                api_url=DEFAULT_API_URL,
            )
        return local_client

    config = resolve_api_connection_config(
        runtime_config,
        environ=environ,
        saved_profile=saved_profile,
    )
    if not config.has_api_key:
        if local_install is not None and _local_sign_in_allowed(config):
            return await _sign_in_locally(
                config, local_install, api_client_factory=api_client_factory
            )
        return DisconnectedAgentClient(default_user_id=config.user_id)

    env = os.environ if environ is None else environ
    try:
        client = await validate_api_agent_client(
            config,
            api_client_factory=api_client_factory,
        )
    except APITransportStartupError as exc:
        detail = str(exc.details.get("detail") or "")
        parts = _env_file_parts(config, env)
        url_parts = [part for part in parts if part[0] == "NYMERIA_API_URL"]
        if exc.status_code == 401 and config.api_key_source == "env":
            # The same REPL a stale SAVED token gets, instead of a hard exit
            # with no /login path (#101 15a). 403 stays below: a permission
            # answer against a good token is not fixed by another token.
            var = config.api_key_env_var
            return DisconnectedAgentClient(
                default_user_id=config.user_id,
                startup_error=env_token_rejected_message(
                    config.api_url, var, _env_var_file(var, env), detail=detail
                )
                + _provenance_suffix(url_parts),
            )
        if exc.status_code == 401 and config.api_key_source == "flag":
            # Typed for this run: still an exit (scripts rely on the code),
            # but one that says what happened.
            raise APITransportStartupError(
                f"{config.api_url} rejected the token passed with --api-key"
                f"{f' ({detail})' if detail else ''}: check it, or mint one with "
                "`nymeria users issue-token <user-id>` on the host."
                + _provenance_suffix(url_parts),
                code=exc.code,
                api_url=exc.api_url,
                status_code=exc.status_code,
                details=exc.details,
            ) from exc
        if (
            exc.status_code == 401
            # Both from the saved profile: a URL from a flag or env var means
            # this token was sent somewhere its profile never pointed, and
            # replacing the profile would lose the real connection (review).
            and config.api_key_source == "saved"
            and config.api_url_source == "saved"
            and local_install is not None
            and local_install.accounts is not None
            and _local_sign_in_allowed(config)
        ):
            # A saved token this machine's backend no longer knows (a re-init
            # replaced its account store): sign in afresh, and say so. Only
            # with the backend up at launch; one found down keeps the saved
            # profile and its usual reconnect path.
            return await _sign_in_locally(
                config,
                local_install,
                api_client_factory=api_client_factory,
                replaced_saved_token=True,
            )
        if exc.status_code == 401 and config.api_url_source == "env":
            # The saved token sent to a URL from the environment: the saved
            # connection itself may be fine, and /reconnect uses it (review).
            return DisconnectedAgentClient(
                default_user_id=config.user_id,
                startup_error=env_url_rejected_message(
                    config.api_url, _env_var_file("NYMERIA_API_URL", env), detail=detail
                ),
            )
        if config.from_saved_profile and not config.explicitly_configured:
            if exc.code in RECONNECTABLE_STARTUP_CODES:
                # Backend is simply not up yet: keep the saved profile so the
                # CLI can auto-reconnect (or /reconnect) once it comes up,
                # instead of forcing a full /login with url + token re-entry.
                # On a real launch (environ is None), also sniff for a backend
                # that moved to a different local port and hint at it.
                suggested = ""
                if environ is None:
                    suggested = await suggest_reachable_backend(
                        config.api_url,
                        api_client_factory=api_client_factory,
                    ) or ""
                return DisconnectedAgentClient(
                    default_user_id=config.user_id,
                    startup_error=(
                        f"Backend at {config.api_url} is not reachable yet. "
                        "Run /reconnect once it is up."
                    ),
                    reconnect_api_url=config.api_url,
                    reconnect_api_key=config.api_key or "",
                    reconnect_user_id=config.user_id,
                    suggested_url=suggested,
                )
            startup_error = (
                token_rejected_message(
                    config.api_url, detail=str(exc.details.get("detail") or "")
                )
                if exc.status_code == 401
                else f"{exc.message} Run /login to reconnect."
            )
            return DisconnectedAgentClient(
                default_user_id=config.user_id,
                startup_error=startup_error,
            )
        if parts:
            raise APITransportStartupError(
                exc.message + _provenance_suffix(parts),
                code=exc.code,
                api_url=exc.api_url,
                status_code=exc.status_code,
                details=exc.details,
            ) from exc
        raise
    client.startup_notice = _env_connection_notice(config, env)
    return client


def _reconnect_config(client: DisconnectedAgentClient) -> APIConnectionConfig:
    """Rebuild a connection config from a placeholder's retained saved profile."""

    return APIConnectionConfig(
        api_url=client.reconnect_api_url,
        api_key=client.reconnect_api_key,
        user_id=client.reconnect_user_id,
        explicit_api_url=True,
        explicit_api_key=True,
        api_url_source="saved",
        api_key_source="saved",
        user_id_source="saved",
    )


async def attempt_saved_reconnect(
    client: AgentClient | None,
    *,
    api_client_factory: Callable[..., Any] = NymeriaAPIClient,
) -> APIAgentClient | None:
    """Re-validate the saved profile retained on a disconnected placeholder.

    Returns a live :class:`APIAgentClient` once the backend is reachable again,
    or ``None`` while it is still down (so a poller can try again later).
    Re-raises :class:`APITransportStartupError` for non-recoverable failures
    such as a revoked token, so the caller can stop polling and surface a
    "run /login" prompt rather than retrying a request that can only keep
    failing.
    """

    if isinstance(client, DisconnectedAgentClient) and client.local_login is not None:
        return await client.local_login()
    if not isinstance(client, DisconnectedAgentClient) or not client.can_reconnect:
        return None
    config = _reconnect_config(client)
    try:
        return await validate_api_agent_client(
            config,
            api_client_factory=api_client_factory,
        )
    except APITransportStartupError as exc:
        if exc.code in RECONNECTABLE_STARTUP_CODES:
            return None
        raise


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})

# A non-secret placeholder bearer for the unauthenticated /health probe. The
# user's saved token is never sent to a candidate; we only need a non-empty
# value because an empty api_key builds an illegal "Bearer " header (httpx
# rejects it, so health() would silently fail and find nothing).
_PROBE_API_KEY = "health-probe"


def is_loopback_url(url: str) -> bool:
    """Whether ``url`` points at this machine (so local-only logic is safe)."""

    try:
        host = (urlsplit(url).hostname or "").casefold()
    except ValueError:
        return False
    return host in LOOPBACK_HOSTS


def _candidate_backend_urls(
    failed_url: str,
    *,
    environ: Mapping[str, str],
    config_path: Path | str | None = None,
) -> list[str]:
    """Curated, deduped loopback backend URLs to probe, most-likely first."""

    failed = failed_url.strip().rstrip("/")
    ordered: list[str] = []

    def add(url: str | None) -> None:
        if not url:
            return
        norm = url.strip().rstrip("/")
        if norm and norm != failed and norm not in ordered and is_loopback_url(norm):
            ordered.append(norm)

    # 1. The project's configured API port: the most authoritative local signal.
    try:
        from ....config import get_settings

        port = getattr(get_settings(), "api_port", None)
    except Exception:  # noqa: BLE001 - settings are a best-effort hint here.
        port = None
    if port:
        add(f"http://127.0.0.1:{port}")
    # 2. An explicit env override, if the user set one.
    add(_clean_optional(environ.get("NYMERIA_API_URL")))
    # 3. The conventional default.
    add("http://127.0.0.1:8000")
    # 4. Other saved CLI profiles the user has connected to before.
    try:
        for profile in load_cli_config(config_path).profiles.values():
            add(profile.api_url)
    except Exception:  # noqa: BLE001 - saved config is a best-effort hint here.
        pass
    return ordered


async def suggest_reachable_backend(
    failed_url: str,
    *,
    api_client_factory: Callable[..., Any] = NymeriaAPIClient,
    environ: Mapping[str, str] | None = None,
    config_path: Path | str | None = None,
) -> str | None:
    """Find a live Nymeria backend on a different local port after a failure.

    Probes a small curated candidate set (the project's configured ``api_port``,
    ``NYMERIA_API_URL``, the default 8000, and other saved profiles) with an
    unauthenticated ``/health`` check and returns the first URL that answers as
    Nymeria, or ``None``. Only runs for loopback targets, so a remote outage
    never triggers a local probe. Intended for one-shot failure surfaces (boot,
    ``/login``, ``/reconnect``), never the reconnect poll loop.
    """

    if not is_loopback_url(failed_url):
        return None
    env = os.environ if environ is None else environ
    for url in _candidate_backend_urls(failed_url, environ=env, config_path=config_path):
        try:
            api = api_client_factory(base_url=url, api_key=_PROBE_API_KEY)
        except Exception:  # noqa: BLE001 - a bad candidate is just "not it".
            continue
        try:
            if await api.health():
                return url
        except Exception:  # noqa: BLE001 - an unreachable/erroring candidate is skipped.
            continue
        finally:
            await _close_api_client(api)
    return None


# The error code a local sign-in retry raises once retrying cannot help; its
# message is complete (it already names /login), so callers show it as is.
LOCAL_LOGIN_FAILED = "local_login_failed"

LOCAL_DOWN_THEN_RECONNECT = "then run /reconnect."
LOCAL_DOWN_THEN_AUTO = "this CLI signs in by itself once it is up (or run /reconnect)."
LOCAL_DOWN_THEN_RERUN = "then run this command again."


def local_backend_down_message(api_url: str, *, then: str = LOCAL_DOWN_THEN_RECONNECT) -> str:
    """No backend answers at the local URL a tokenless launch would sign in to.

    ``then`` says what happens next where the message is shown: the Rich
    REPL's watcher signs in by itself, the plain REPL needs /reconnect, and
    a one-shot has no REPL at all.
    """

    return (
        f"No Nymeria backend is answering at {api_url} yet. Start it "
        f"(`nymeria info` shows the command); {then}"
    )


def local_backend_needs_login_message(api_url: str, *, reason: str = "") -> str:
    """A local backend is up, but this process cannot sign in to it alone."""

    why = (
        f" This install's account store could not issue a token ({reason})."
        if reason
        else ""
    )
    return (
        f"A Nymeria backend is running at {api_url}.{why} Run /login to sign "
        "in; `nymeria info` shows its sign-in token."
    )


def local_not_this_install_message(api_url: str) -> str:
    """Something answers at ``api_url`` but does not use this install's store."""

    return (
        f"A Nymeria backend is running at {api_url}, but it did not check a "
        "token from this install's account store, so it is probably a "
        "different install. Run /login to sign in to it."
    )


def local_connected_notice(
    api_url: str, *, replaced_saved_token: bool = False, save_error: str = ""
) -> str:
    """The one line a local sign-in prints (connections after it are silent)."""

    why = (
        "Your saved CLI token was refused, so this install issued a new one. "
        if replaced_saved_token
        else ""
    )
    unsaved = (
        f" It could not be saved to the CLI profile ({save_error}), so the next "
        "launch signs in again."
        if save_error
        else ""
    )
    return (
        f"{why}Connected to the local backend at {api_url}. Not the one you "
        f"meant? /login connects to a different backend.{unsaved}"
    )


def _local_sign_in_allowed(config: APIConnectionConfig) -> bool:
    """A launch at this machine with no configured token, not opted out."""

    if not is_loopback_url(config.api_url):
        return False
    if config.api_key_source in ("flag", "env"):
        # A token the user configured is never replaced behind their back.
        return False
    try:
        return local_auto_login_enabled()
    except Exception:  # noqa: BLE001 - an unreadable cli.json is not an opt-out.
        return True


async def _backend_answers(api_url: str, *, api_client_factory: Callable[..., Any]) -> bool:
    """Unauthenticated /health: does anything answer as Nymeria at ``api_url``?"""

    try:
        api = api_client_factory(base_url=api_url, api_key=_PROBE_API_KEY)
    except Exception:  # noqa: BLE001 - an unbuildable client is "not up".
        return False
    try:
        return bool(await api.health())
    except Exception:  # noqa: BLE001 - unreachable is the common, quiet case.
        return False
    finally:
        await _close_api_client(api)


def _describe(exc: BaseException) -> str:
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


@dataclass(frozen=True, slots=True)
class LocalRoundTrip:
    """How one ``local_token_round_trip`` ended.

    ``kept``: ``client`` is connected with ``token``, a live token of this
    install's store. Every other outcome leaves no new live token behind:
    ``issue_failed`` (``message`` is why the store could not mint one),
    ``down`` (the backend stopped answering), ``not_this_install`` (whatever
    answered did not check the token against this store), ``refused``
    (``message`` is the backend's own).
    """

    outcome: Literal["kept", "issue_failed", "down", "not_this_install", "refused"]
    client: APIAgentClient | None = None
    token: str = field(default="", repr=False)
    message: str = ""


async def local_token_round_trip(
    config: APIConnectionConfig,
    accounts: LocalAccountStore,
    *,
    api_client_factory: Callable[..., Any] = NymeriaAPIClient,
    on_minted: Callable[[str], None] | None = None,
) -> LocalRoundTrip:
    """Mint a token, present it to ``config.api_url``, keep it only if this
    store saw it checked.

    The one sequence both the CLI's own sign-in and the ``nymeria cli-token``
    helper run. Accepted is not enough: whatever answered must have checked
    the token against THIS store (``checked_here``), or it is not this
    install's backend and the token is revoked. The revoke also runs when
    the caller is cancelled or times out partway, so an interrupted round
    trip leaves no live token with whoever was listening. A kept token
    replaces the profile file's earlier local tokens.

    ``on_minted`` is told the raw token the moment it exists, for a caller
    that must account for it even if this coroutine never returns (the
    helper command, which revokes whatever it could not hand over).
    """

    user_id = config.user_id
    try:
        raw_token = await asyncio.to_thread(accounts.issue_token, user_id)
    except Exception as exc:  # noqa: BLE001 - a locked store, the token cap, an unknown user.
        return LocalRoundTrip("issue_failed", message=_describe(exc))
    if on_minted is not None:
        on_minted(raw_token)

    client: APIAgentClient | None = None
    kept = False
    try:
        try:
            client = await validate_api_agent_client(
                replace(config, api_key=raw_token, explicit_api_key=True, api_key_source="local"),
                api_client_factory=api_client_factory,
            )
        except APITransportStartupError as exc:
            if exc.code in RECONNECTABLE_STARTUP_CODES:
                return LocalRoundTrip("down")
            if exc.status_code == 401:
                return LocalRoundTrip("not_this_install")
            return LocalRoundTrip("refused", message=exc.message)
        try:
            checked = await asyncio.to_thread(accounts.checked_here, raw_token)
        except Exception:  # noqa: BLE001 - an unreadable store cannot vouch for the backend.
            checked = False
        if not checked:
            return LocalRoundTrip("not_this_install")
        kept = True
    finally:
        if not kept:
            # The revoke first, and not awaited: one small write that a
            # second cancellation (the deadline, another signal) cannot
            # skip. Closing the connection can wait, and can be cut short.
            try:
                accounts.revoke_token(raw_token, user_id)
            except Exception:  # noqa: BLE001 - best effort; the token was never saved anywhere.
                pass
            if client is not None:
                try:
                    await client.close()
                except Exception:  # noqa: BLE001 - only a socket is left to the GC.
                    pass

    try:
        await asyncio.to_thread(accounts.keep_only, raw_token, user_id)
    except Exception:  # noqa: BLE001 - an extra live token is harmless; the sign-in stands.
        pass
    return LocalRoundTrip("kept", client=client, token=raw_token)


async def _sign_in_locally(
    config: APIConnectionConfig,
    local_install: LocalInstall,
    *,
    api_client_factory: Callable[..., Any],
    replaced_saved_token: bool = False,
) -> AgentClient:
    """Connect to this machine's backend with a token from its account store.

    Order matters:

    1. Nothing is minted unless the store exists and the backend answers.
    2. A token another terminal saved meanwhile is reused before minting, so
       two terminals waiting on one backend end up sharing one token.
    3. A minted token is kept only if the backend accepted it AND this store
       shows the backend checked it here; otherwise it is revoked (the URL
       serves something else), so no live token is left with a stranger
       (``local_token_round_trip``).
    4. Only then is it saved, exactly as /login saves one.

    The token is the profile's own user's (``default`` on a fresh launch),
    never an admin token standing in for someone else.
    """

    api_url = config.api_url
    user_id = config.user_id
    retry_lock: list[asyncio.Lock] = []

    async def retry() -> APIAgentClient | None:
        # The reconnect watcher's and /reconnect's contract: a live client,
        # None while the backend is still down, or an error once retrying
        # cannot help. Serialized: the watcher and a typed /reconnect share it.
        if not retry_lock:
            retry_lock.append(asyncio.Lock())
        async with retry_lock[0]:
            result = await _sign_in_locally(
                config,
                local_install,
                api_client_factory=api_client_factory,
                replaced_saved_token=replaced_saved_token,
            )
        if isinstance(result, APIAgentClient):
            return result
        if isinstance(result, DisconnectedAgentClient) and result.local_login is not None:
            return None
        raise APITransportStartupError(
            str(getattr(result, "startup_error", "") or local_backend_needs_login_message(api_url)),
            code=LOCAL_LOGIN_FAILED,
            api_url=api_url,
        )

    accounts = local_install.accounts
    up = await _backend_answers(api_url, api_client_factory=api_client_factory)
    if accounts is None:
        # Nothing here to sign in with: say a backend is up if one is, and
        # otherwise keep the plain "not connected" copy (no false promise of
        # an automatic sign-in, no watcher polling an empty port).
        if up:
            return DisconnectedAgentClient(
                default_user_id=user_id,
                startup_error=local_backend_needs_login_message(api_url),
            )
        return DisconnectedAgentClient(default_user_id=user_id)
    if not up:
        return DisconnectedAgentClient(
            default_user_id=user_id,
            startup_error=local_backend_down_message(api_url),
            local_login_url=api_url,
            local_login=retry,
        )

    def needs_login(message: str) -> DisconnectedAgentClient:
        return DisconnectedAgentClient(default_user_id=user_id, startup_error=message)

    # 2. Another terminal may have signed in while this one waited.
    saved = load_cli_config().active
    if (
        saved is not None
        and saved.has_token
        and saved.api_url.rstrip("/") == api_url
        and saved.api_key != (config.api_key or "")
    ):
        try:
            client = await validate_api_agent_client(
                replace(config, api_key=saved.api_key, explicit_api_key=True, api_key_source="saved"),
                api_client_factory=api_client_factory,
            )
        except APITransportStartupError:
            pass  # not usable here either: mint one below
        else:
            client.startup_notice = local_connected_notice(api_url)
            client.signed_in_locally = True
            return client

    trip = await local_token_round_trip(config, accounts, api_client_factory=api_client_factory)
    if trip.outcome == "issue_failed":
        return needs_login(local_backend_needs_login_message(api_url, reason=trip.message))
    if trip.outcome == "down":
        # It went down between the probe and the check: wait for it again.
        return DisconnectedAgentClient(
            default_user_id=user_id,
            startup_error=local_backend_down_message(api_url),
            local_login_url=api_url,
            local_login=retry,
        )
    if trip.outcome == "not_this_install":
        return needs_login(local_not_this_install_message(api_url))
    if trip.outcome == "refused" or trip.client is None:
        return needs_login(f"{trip.message} Run /login to connect.")
    client = trip.client
    raw_token = trip.token

    save_error = ""
    try:
        save_active_profile(api_url=api_url, api_key=raw_token, user_id=user_id)
    except OSError as exc:
        # Still connected for this session; never a crash, and never a mint
        # loop in the watcher (a live client ends the retries).
        save_error = _describe(exc)
    client.startup_notice = local_connected_notice(
        api_url, replaced_saved_token=replaced_saved_token, save_error=save_error
    )
    client.signed_in_locally = True
    return client


def _attachment_dicts(
    attachments: Sequence[Attachment] | None,
) -> list[dict[str, Any]] | None:
    if attachments is None:
        return None
    return [copy.deepcopy(dict(item)) for item in attachments]


def _clean_optional(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def _select_value(*candidates: tuple[str | None, str]) -> tuple[str, str]:
    for value, source in candidates:
        if value:
            return value, source
    return "", ""


async def _close_api_client(api: Any) -> None:
    close_attr = getattr(api, "close", None)
    if callable(close_attr):
        close: Any = close_attr
        await close()


def _startup_error_from_exception(exc: Exception, *, api_url: str) -> APITransportStartupError:
    status_code = _status_code(exc)
    if _is_auth_error(exc):
        return APITransportStartupError(
            _http_error_message(exc, fallback="API authentication failed."),
            code="api_auth_error",
            api_url=api_url,
            status_code=status_code,
            details=_exception_details(exc),
        )
    return APITransportStartupError(
        _http_error_message(exc, fallback=f"Could not connect to Nymeria API at {api_url}."),
        code="api_connection_error",
        api_url=api_url,
        status_code=status_code,
        details=_exception_details(exc),
    )


def _error_event_from_exception(
    exc: Exception,
    *,
    api_url: str,
    thread_id: str | None,
    default_code: str,
) -> ErrorEvent:
    code = "api_auth_error" if _is_auth_error(exc) else default_code
    if _status_code(exc) == 401:
        content = token_rejected_message(api_url, detail=_response_detail(exc))
    else:
        content = _http_error_message(exc, fallback="API transport stream failed.")
    return ErrorEvent(
        thread_id=thread_id,
        content=content,
        code=code,
        details={
            "api_url": api_url,
            **_exception_details(exc),
        },
    )


def _is_auth_error(exc: Exception) -> bool:
    return _status_code(exc) in {401, 403, 404}


def _status_code(exc: Exception) -> int | None:
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    return status_code if isinstance(status_code, int) else None


def _http_error_message(exc: Exception, *, fallback: str) -> str:
    status_code = _status_code(exc)
    detail = _response_detail(exc)
    if status_code in {401, 403}:
        return f"API authentication failed: {detail or 'check the configured API token.'}"
    if status_code == 404:
        return f"API identity check failed: {detail or 'act-as user was not found.'}"
    if status_code:
        return f"API request failed with HTTP {status_code}: {detail or str(exc)}"
    return str(exc) or fallback


def _response_detail(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    if response is None:
        return ""
    try:
        data = response.json()
    except Exception:  # noqa: BLE001 - best-effort diagnostic.
        text = getattr(response, "text", "")
        return str(text).strip()
    if isinstance(data, Mapping):
        detail = data.get("detail") or data.get("message") or data.get("error")
        return str(detail).strip() if detail is not None else ""
    return str(data).strip()


def _exception_details(exc: Exception) -> dict[str, Any]:
    details: dict[str, Any] = {"error_type": exc.__class__.__name__}
    status_code = _status_code(exc)
    if status_code is not None:
        details["status_code"] = status_code
    detail = _response_detail(exc)
    if detail:
        details["detail"] = detail
    return details


__all__ = [
    "APIAgentClient",
    "APIConnectionConfig",
    "APITransportStartupError",
    "DEFAULT_API_URL",
    "RECONNECTABLE_STARTUP_CODES",
    "attempt_saved_reconnect",
    "create_api_agent_client",
    "default_api_url",
    "is_loopback_url",
    "resolve_api_connection_config",
    "saved_token_refused_cancel_note",
    "saved_token_refused_reason",
    "select_agent_client",
    "suggest_reachable_backend",
    "token_rejected_message",
]
