"""CLIApp: main REPL loop and orchestrator."""

from __future__ import annotations

import asyncio
import getpass
import logging
import sys
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import nullcontext, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, Optional, Protocol, TYPE_CHECKING


from ...terminal_client import nym_install_command, nym_install_shell, nym_is_installed
from .capabilities import (
    TerminalCapabilities,
    detect_terminal_capabilities,
    replace_unencodable_output,
    resolve_atomic_repaint_support,
)
from .command_routing import (
    chat_stream_command_from_result as _chat_stream_command_from_result,
)
from .commands import (
    CommandContext,
    ListCommandOutputSink,
    CommandMessage,
    CommandRegistry,
)
from .commands._shared import UNTITLED_THREAD_TITLE
from .rendering.command_output import RichConsoleCommandOutputSink
from .events import (
    PROMPT_QUEUE_PROMOTED,
    DoneEvent,
    ErrorEvent,
    PromptQueueEvent,
    normalize_stream_event,
)
from .follow_footer import _RICH_SCROLL_REGION_MIN_ROWS
from .repl_runtime import (
    _RichReplPromptToolkitShell,
    _RichReplRuntime,
    _disconnected_notice_text,
    _repl_prompt_style,
    typed_text,
)
from .header import (
    CLIHeaderSnapshot,
    build_header_snapshot,
    concise_connection_label,
    connection_is_unhealthy,
)
from .rendering import form_panel
from .rendering.welcome import render_welcome
from .rendering.plain import PlainRenderer, strip_ansi
from .rendering.rich_repl import RichReplRenderer
from .state import CLIState, create_initial_state
from .statusbar_config import StatusBarLayout
from .steering import CANCELLED
from .terminal_title import APP_TITLE, TerminalTitle, clean_title, terminal_title_for
from .theme import CLITheme, DEFAULT_TOOL_ICON, load_cli_theme, load_tool_icon
from .transport.base import AgentClient, Attachment
from .transport.disconnected import is_disconnected_client

# Human-readable forms of the `renderer_reason` values that can veto an
# explicit `--renderer rich` (only the tty facts can; see
# `capabilities.resolve_renderer_mode`).
_RENDERER_FALLBACK_REASONS = {
    "stdout-not-tty": "stdout is not a terminal",
    "stdin-not-tty": "stdin is not a terminal",
}

# How long a first message waits for its thread to be registered: the send
# makes the thread too, only unlabelled.
THREAD_CLAIM_TIMEOUT_SECONDS = 5.0

if TYPE_CHECKING:
    from ...core.agent import NymeriaAgent
    from .commands import CommandResult
    from .transport.in_process import InProcessAgentClient


logger = logging.getLogger(__name__)

RETIRED_NOTICE = (
    "This terminal client is retired and no longer maintained. "
    "Use nym, the new Nymeria terminal client, instead."
)

TransportMode = Literal["api", "local", "auto"]
RendererMode = Literal["rich", "plain", "auto"]
ColorMode = Literal["auto", "always", "never"]


class _MessageTakenBack(Exception):
    """A stop reached the message before any of it was sent."""


@dataclass(frozen=True, slots=True)
class CLIRuntimeConfig:
    """Launch-time CLI options shared by future transport and renderer tasks."""

    transport: TransportMode = "api"
    renderer: RendererMode = "auto"
    api_url: Optional[str] = None
    api_key: Optional[str] = None
    user_id: str = "default"
    user_id_explicit: bool = False
    animation: bool = True
    ascii_only: bool = False
    color: ColorMode = "auto"
    rich_scroll_region: bool = False
    startup_thread_ref: str | None = None
    list_threads_on_startup: bool = False
    continue_last: bool = False
    resume_ref: str | None = None
    oneshot_message: str | None = None
    oneshot_format: str = "plain"


class _ReplRenderer(Protocol):
    def start_turn(
        self,
        message: str,
        *,
        thread_id: str | None = None,
        user_id: str | None = None,
        attachments: Any = None,
        now: float | None = None,
    ) -> Any:
        """Start a visible chat turn."""

    async def render_async_events(
        self,
        events: Any,
        *,
        now: float | None = None,
    ) -> Any:
        """Render an async normalized event stream."""


class PlainCommandOutputSink:
    """Plain output adapter for slash-command results in non-Rich modes."""

    def __init__(self, file: Any = None) -> None:
        self.file = file or sys.stderr

    def emit(self, message: CommandMessage) -> None:
        content = strip_ansi(str(message.content or ""))
        if content:
            self.file.write(f"{content}\n")
            self.file.flush()


class CLIApp:
    """
    The main CLI application.

    Manages the REPL loop, dispatching commands and chat messages.
    """

    def __init__(
        self,
        agent: "NymeriaAgent | None",
        thread_id: Optional[str] = None,
        user_id: str = "default",
        runtime_config: CLIRuntimeConfig | None = None,
    ) -> None:
        self.runtime_config = runtime_config or CLIRuntimeConfig(user_id=user_id)
        self.state = CLIState(
            agent,
            thread_id=thread_id,
            user_id=self.runtime_config.user_id,
        )
        self.registry = CommandRegistry()
        self._local_client: InProcessAgentClient | None = None
        self._client: AgentClient | None = None
        self._active_repl_renderer: _ReplRenderer | None = None
        self._active_rich_runtime: _RichReplRuntime | None = None
        self._active_capabilities: TerminalCapabilities | None = None
        self._repl_thread_label: str | None = None
        # Does nothing until the REPL starts on a terminal that has a title.
        self._terminal_title = TerminalTitle()
        self._repl_model_label: str | None = None
        self._repl_reasoning_label: str = ""
        self._header_snapshot: CLIHeaderSnapshot | None = None
        self._header_refresh_pending = False
        self._startup_history_thread_id: str | None = None
        # A first message whose thread is still being registered: nothing of
        # it is sent yet, so a stop takes it back (take_back_unsent_message).
        self._unsent_message: str | None = None
        self._thread_claim: asyncio.Future[Any] | None = None
        self._chain_submission: Any | None = None
        self.theme = load_cli_theme()
        self.tool_icon = load_tool_icon()
        self._register_all_commands()

    def _register_all_commands(self) -> None:
        """Import and register all command modules."""
        from .commands import (
            account,
            activity,
            artifacts,
            backend,
            clipboard,
            connection,
            context,
            conversation,
            doctor,
            export,
            mcp,
            memory,
            model,
            skills,
            statusbar,
            system,
            theme,
            toolicon,
            tools,
            triggers,
        )

        # Backend commands register first so they always win at the root
        # level. Local CLI commands either target a name the backend never
        # claims (truly frontend-local: theme, clipboard, etc.) or contribute
        # subcommands that get merged under a backend-owned root. See
        # CommandRegistry.register for the merge rules.
        backend_provider = backend.register(
            self.registry, user_id=self.state.user_id
        )

        system.register(self.registry)
        connection.register(self.registry)
        context.register(self.registry)
        model.register(self.registry)
        tools.register(self.registry)
        skills.register(self.registry)
        mcp.register(self.registry)
        memory.register(self.registry)
        account.register(self.registry)
        triggers.register(self.registry)
        activity.register(self.registry)
        artifacts.register(self.registry)
        doctor.register(self.registry)
        theme.register(self.registry)
        toolicon.register(self.registry)
        statusbar.register(self.registry)
        export.register(self.registry)
        clipboard.register(self.registry)
        conversation.register(self.registry)

        # User-alias proxies come LAST: only now can the name-collision
        # guard see every local command, so an alias spelled like one can
        # never displace it (the backend-wins merge would otherwise discard
        # the local root arriving second).
        backend_provider.register_user_alias_proxies(self.registry)

    def _mark_commands_for(self, capabilities: TerminalCapabilities) -> None:
        """Match the slash panel's Enter markers to this renderer.

        Commands registered with the markers of a client that renders no
        forms. The Rich REPL does render them (it is the one renderer whose
        backend calls send ``supports_forms``), so there a bare ``/model``
        opens a panel and a bare family root a menu, and its catalog is
        re-read to say so.
        """
        if capabilities.renderer != "rich":
            return
        from .commands import backend

        backend.mark_for_forms(self.registry)

    def run(self) -> None:
        """Main REPL loop, or oneshot mode if a message was provided."""
        if self.runtime_config.oneshot_message is not None:
            sys.exit(0 if self.run_oneshot() else 1)

        capabilities = detect_terminal_capabilities(self.runtime_config)
        self._warn_renderer_fallback(capabilities)
        self._run_repl(capabilities)

    def _warn_renderer_fallback(self, capabilities: TerminalCapabilities) -> None:
        """Say why an explicit ``--renderer rich`` still landed on plain.

        Only the tty facts can veto an explicit request (the `TERM` and CI
        heuristics steer ``auto`` alone), so this fires when stdin or stdout
        is not a terminal; the default is silent about its own choice.
        """

        if capabilities.requested_renderer != "rich" or capabilities.renderer == "rich":
            return
        reason = _RENDERER_FALLBACK_REASONS.get(
            capabilities.renderer_reason, capabilities.renderer_reason
        )
        sys.stderr.write(f"Rich renderer unavailable ({reason}); using the plain renderer.\n")
        sys.stderr.flush()

    def run_oneshot(self) -> bool:
        """Send a single message, stream the response to stdout, and return success."""
        from .rendering.oneshot import OneshotRenderer

        message = self.runtime_config.oneshot_message or ""
        if message == "-":
            message = sys.stdin.read()
        if not message.strip():
            sys.stderr.write("Error: empty message\n")
            return False

        output_format = self.runtime_config.oneshot_format
        if output_format not in ("plain", "json"):
            output_format = "plain"

        renderer = OneshotRenderer(
            output_format=output_format,
            verbose=True,
        )

        async def _run() -> bool:
            try:
                client = await self._select_agent_client()
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"Error: {exc}\n")
                return False
            if is_disconnected_client(client):
                # The REPL's own notice (a rejected token, a backend that is
                # down, a detected alternate backend) instead of the
                # placeholder's generic "Not connected" chat error.
                if getattr(client, "can_local_login", False):
                    # No REPL here, so no /reconnect to point at.
                    from .transport.api import LOCAL_DOWN_THEN_RERUN, local_backend_down_message

                    notice = local_backend_down_message(
                        str(getattr(client, "local_login_url", "") or ""),
                        then=LOCAL_DOWN_THEN_RERUN,
                    )
                else:
                    notice = _disconnected_notice_text(client)
                sys.stderr.write(f"Error: {notice}\n")
                return False
            # A one-shot that just signed itself in says so where a script's
            # parsed stdout never sees it.
            notice = str(getattr(client, "startup_notice", "") or "")
            if notice and getattr(client, "signed_in_locally", False):
                sys.stderr.write(f"{notice}\n")
            self._client = client
            try:
                if self._session_resume_requested():
                    resolved = await self._resolve_session_resume_flags()
                    if resolved is None:
                        return False
                    self.state.switch_thread(resolved["thread_id"])
                else:
                    await self._start_draft_thread()
                events = client.stream_chat(
                    message.strip(),
                    self.state.thread_id,
                    self.state.user_id,
                )
                return await renderer.consume(events)
            finally:
                await self._close_selected_client()

        return asyncio.run(_run())

    def _resolve_atomic_repaint(self, capabilities: TerminalCapabilities) -> bool:
        """One-shot: does a burst of terminal writes paint as ONE frame?

        Gates float-phase timer ticks (see `follow_footer.py`). Only the
        STATIC conditions for a follow footer qualify a session for the
        probe; terminal HEIGHT is deliberately not one of them, because the
        verdict never re-resolves and a terminal that starts too short to
        pin a footer can be resized into one.
        """

        if capabilities.renderer != "rich" or not capabilities.is_interactive:
            return False
        if not bool(getattr(self.runtime_config, "rich_scroll_region", False)):
            return False
        # The verdict only matters to the pinned footer; a console that
        # cannot host one (a bare Windows conhost) skips the probe.
        if not bool(getattr(capabilities, "scroll_region_safe", True)):
            return False
        try:
            return resolve_atomic_repaint_support()
        except Exception:  # noqa: BLE001 - a probe fault must not block startup.
            return False

    def _run_repl(self, capabilities: TerminalCapabilities) -> None:
        """Run the prompt_toolkit REPL with reducer-backed rich/plain rendering."""
        from .transport.api import APITransportStartupError

        # A transcript prints whatever a model, a tool or a paste produced.
        replace_unencodable_output(sys.stdout, sys.stderr)
        self._active_capabilities = capabilities
        # FIRST, before any startup I/O: the probe reads the terminal's reply
        # off stdin, and everything typed before that reply lands is consumed
        # with it. Backend selection below can take seconds against a remote
        # or sleeping backend, which is exactly when someone blind-types their
        # first message.
        atomic_repaint = self._resolve_atomic_repaint(capabilities)
        self._mark_commands_for(capabilities)
        try:
            self._client = asyncio.run(self._select_agent_client())
        except APITransportStartupError as exc:
            self._render_startup_error(exc.message, capabilities)
            self._active_capabilities = None
            return
        if asyncio.run(self._handle_startup_thread_intents_async(capabilities)):
            # `nymeria cli list` exits before the REPL's startup notice; a
            # sign-in that just saved a profile still says so, on stderr.
            if getattr(self._client, "signed_in_locally", False):
                notice = str(getattr(self._client, "startup_notice", "") or "")
                sys.stderr.write(f"{strip_ansi(notice)}\n")
            asyncio.run(self._close_selected_client())
            self._active_capabilities = None
            return

        # Try to use prompt_toolkit; fall back to basic input if unavailable
        try:
            from .input import create_session

            data_dir = self.state.settings.data_dir
            session = create_session(
                data_dir,
                self.registry,
                erase_when_done=capabilities.renderer == "rich",
            )
            use_prompt_toolkit = True
        except ImportError:
            session = None
            use_prompt_toolkit = False

        if capabilities.renderer != "plain":
            self._refresh_header_snapshot(capabilities)
            render_welcome(
                self.state,
                self._header_snapshot,
                theme=self.theme,
                capabilities=capabilities,
            )
        self._render_retired_notice(capabilities)
        self._render_disconnected_notice(self._client, capabilities)
        self._render_startup_notice(self._client, capabilities)

        # patch_stdout intercepts background-thread writes (ticker, watchdog)
        # and redraws the prompt after they finish.
        use_follow_footer_stdout = (
            use_prompt_toolkit
            and bool(getattr(self.runtime_config, "rich_scroll_region", False))
            and capabilities.renderer == "rich"
            and bool(getattr(capabilities, "scroll_region_safe", True))
            and capabilities.is_interactive
            and capabilities.height >= _RICH_SCROLL_REGION_MIN_ROWS
        )
        if use_prompt_toolkit and not use_follow_footer_stdout:
            from prompt_toolkit.patch_stdout import patch_stdout

            stdout_ctx = patch_stdout(raw=True)
        else:
            stdout_ctx = nullcontext()

        renderer: _ReplRenderer | None = None
        runtime: _RichReplRuntime | None = None
        try:
            self._terminal_title = terminal_title_for(capabilities)
            self._sync_terminal_title()
            with stdout_ctx:
                renderer = self._create_repl_renderer(capabilities)
                if isinstance(renderer, RichReplRenderer):
                    runtime = _RichReplRuntime(
                        app=self,
                        renderer=renderer,
                        capabilities=capabilities,
                    )
                    runtime.install_resize_handler()
                    runtime.note_atomic_repaint_support(atomic_repaint)
                    if is_disconnected_client(self._client):
                        runtime.set_status_notice(
                            _disconnected_notice_text(
                                self._client,
                                auto_reconnect=True,
                            ),
                            level="warning",
                        )
                self._active_repl_renderer = renderer
                self._active_rich_runtime = runtime
                if isinstance(renderer, RichReplRenderer):
                    asyncio.run(self._load_startup_history_into_renderer(renderer))
                if use_prompt_toolkit and runtime is not None:
                    shell = _RichReplPromptToolkitShell(
                        cli_app=self,
                        runtime=runtime,
                        renderer=renderer,
                        capabilities=capabilities,
                        history_path=self.state.settings.data_dir / "cli_history",
                    )
                    asyncio.run(
                        shell.run_async()
                    )
                else:
                    self._repl_loop(
                        session,
                        use_prompt_toolkit,
                        capabilities,
                        renderer,
                        runtime=runtime,
                    )
        finally:
            # First: nothing below may keep the old title from coming back.
            self._terminal_title.restore()
            if runtime is not None:
                runtime.uninstall_resize_handler()
                runtime.stop_autonomous_listener()
                runtime.stop_reconnect_watcher()
                runtime.stop_script_segments()
            self._active_capabilities = None
            self._active_rich_runtime = None
            self._active_repl_renderer = None
            asyncio.run(self._close_selected_client())

    async def _select_agent_client(self) -> AgentClient:
        from .transport.api import APITransportStartupError, DEFAULT_API_URL, select_agent_client

        local_client = None
        if self.runtime_config.transport == "local":
            if self.state.agent is None:
                raise APITransportStartupError(
                    "Local transport requested without a NymeriaAgent.",
                    code="local_transport_unavailable",
                    api_url=DEFAULT_API_URL,
                )
            # Imported here, not at module scope. This is cheap today (~12ms)
            # only because `core/__init__.py` is lazy; it reaches into
            # `nymeria.core`, which is one careless eager re-export away from
            # dragging the agent runtime back in. Only the fat CLI reaches
            # this branch, so the thin client should never load it at all.
            # Pinned by `tests/test_cli_startup_imports.py`.
            from .transport.in_process import InProcessAgentClient

            self._local_client = InProcessAgentClient(
                self.state.agent,
                default_user_id=self.state.user_id,
            )
            local_client = self._local_client
        # Lets a tokenless launch at this machine sign itself in
        # (transport/local_login.py); NYMERIA_CLI_LOCAL_LOGIN=0 turns it off.
        from .transport import local_login

        selected = await select_agent_client(
            self.runtime_config,
            local_client=local_client,
            local_install=local_login.find_local_install(),
        )
        self._apply_selected_client_user(selected)
        return selected

    async def _handle_startup_thread_intents_async(
        self,
        capabilities: TerminalCapabilities,
    ) -> bool:
        """Handle ``nymeria cli list`` and startup thread refs before the REPL."""

        if self.runtime_config.list_threads_on_startup:
            await self._render_startup_thread_list_async(capabilities)
            return True

        if self.runtime_config.continue_last:
            resolved = await self._resolve_most_recent_thread()
            if resolved is None:
                return True
            self.state.switch_thread(resolved["thread_id"])
            self._repl_thread_label = resolved["title"]
            self._startup_history_thread_id = resolved["thread_id"]
            return False

        resume_ref = str(self.runtime_config.resume_ref or "").strip()
        if resume_ref:
            resolved = await self._resolve_startup_thread_ref(resume_ref)
            if resolved is None:
                return True
            self.state.switch_thread(resolved["thread_id"])
            self._repl_thread_label = resolved["title"]
            self._startup_history_thread_id = resolved["thread_id"]
            return False

        ref = str(self.runtime_config.startup_thread_ref or "").strip()
        if not ref:
            # A new session: its thread starts with its first message, so a
            # terminal that is opened and closed again leaves nothing behind.
            return False

        resolved = await self._resolve_startup_thread_ref(ref)
        if resolved is None:
            return True
        self.state.switch_thread(resolved["thread_id"])
        self._repl_thread_label = resolved["title"]
        self._startup_history_thread_id = resolved["thread_id"]
        return False

    async def _start_draft_thread(self) -> None:
        """Register this session's thread, right before its first message.

        The claim is what files the thread as a terminal one; the send alone
        would create it too, unlabelled, so a claim that fails or hangs never
        holds the message back. It is then tried again (_settle_draft_thread).
        """

        state = self.state
        client, user_id, thread_id = self._client, state.user_id, state.thread_id
        if not state.thread_is_draft or client is None or is_disconnected_client(client):
            return
        create_thread_attr = getattr(client, "create_thread", None)
        if not callable(create_thread_attr):
            return
        create_thread: Any = create_thread_attr
        claim = asyncio.ensure_future(create_thread(user_id, thread_id=thread_id))
        self._thread_claim = claim
        try:
            await asyncio.wait({claim}, timeout=THREAD_CLAIM_TIMEOUT_SECONDS)
        finally:
            self._thread_claim = None
            answered = claim.done()
            claim.cancel()
        if not answered or claim.cancelled() or claim.exception() is not None:
            logger.debug("Failed to register the new thread")
            return
        # The thread is this user's, on this backend: a session that moved on
        # meanwhile has another one ahead of it.
        if (client, user_id, thread_id) == (self._client, state.user_id, state.thread_id):
            state.thread_is_draft = False

    def take_back_unsent_message(self) -> str | None:
        """Stop a first message whose thread is still being registered.

        Returns it as typed: nothing of it was sent, so nothing runs that a
        stop could reach. None when no message waits.
        """

        message, self._unsent_message = self._unsent_message, None
        if message is not None and self._thread_claim is not None:
            self._thread_claim.cancel()
        return message

    @property
    def thread_has_started(self) -> bool:
        """Whether the backend holds this session's thread."""

        return not self.state.thread_is_draft or bool(
            getattr(self._header_snapshot, "thread_exists", False)
        )

    async def _settle_draft_thread(self) -> None:
        """Take the reserved thread as begun once anything has written to it.

        A command can (``/notepad write``, ``/todos add``), and so does a
        message whose claim failed. Only the backend knows, so it is asked
        after each of them until the thread is there.
        """

        if not self.state.thread_is_draft:
            return
        if not self.thread_has_started:
            await self._refresh_header_snapshot_async()
        if self.thread_has_started:
            await self._start_draft_thread()

    async def _render_startup_thread_list_async(
        self,
        capabilities: TerminalCapabilities,
    ) -> None:
        output = ListCommandOutputSink()
        context = CommandContext(
            client=self._client,
            output=output,
            dispatch_state=self._dispatch_repl_action,
            thread_id=self.state.thread_id,
            user_id=self.state.user_id,
            registry=self.registry,
            metadata={"capabilities": capabilities},
        )
        result = await self.registry.dispatch_async(context, "/thread list")
        sink = self._command_output_sink(capabilities)
        for message in result.messages or output.messages:
            sink.emit(message)
        if not result.messages and not output.messages and not result.ok:
            sink.emit(CommandMessage("Thread list failed.", level="error"))

    def _startup_capabilities(self) -> TerminalCapabilities:
        """Resolve capabilities for a startup-error render, lazily.

        Prefers the active REPL capabilities and only probes the terminal when
        none are active, preserving the prior inline ``self._active_capabilities
        or detect_terminal_capabilities(...)`` short-circuit that each startup
        error branch used.
        """
        return self._active_capabilities or detect_terminal_capabilities(self.runtime_config)

    async def _load_threads_for_startup(self, error_prefix: str) -> list[Mapping[str, Any]] | None:
        """Fetch and coerce the thread list for startup selection.

        Shared preamble of ``_resolve_startup_thread_ref`` and
        ``_resolve_most_recent_thread``: builds the command context, calls
        ``list_threads``, and on a missing client method or any failure renders a
        startup error (using ``error_prefix`` for the message) and returns
        ``None``. On success returns the coerced list of Mapping threads (possibly
        empty); each caller applies its own selection.
        """
        from .commands._shared import CommandClientMethodUnavailable, call_client_method

        context = CommandContext(
            client=self._client,
            output=ListCommandOutputSink(),
            thread_id=self.state.thread_id,
            user_id=self.state.user_id,
            registry=self.registry,
        )
        try:
            raw_threads = await call_client_method(context, "list_threads", self.state.user_id)
        except CommandClientMethodUnavailable as exc:
            self._render_startup_error(
                f"{error_prefix}: missing client method {exc.method_name}.",
                self._startup_capabilities(),
            )
            return None
        except Exception as exc:  # noqa: BLE001 - startup selection should explain and exit.
            self._render_startup_error(
                f"{error_prefix}: {exc or exc.__class__.__name__}",
                self._startup_capabilities(),
            )
            return None

        if not isinstance(raw_threads, Sequence) or isinstance(raw_threads, (str, bytes)):
            raw_threads = []
        return [thread for thread in raw_threads if isinstance(thread, Mapping)]

    async def _resolve_startup_thread_ref(self, ref: str) -> dict[str, str] | None:
        # Startup `--resume <ref>` resolution runs before the REPL and command
        # loop exist, so it uses the shared resolver directly rather than a
        # slash command. The backend module is the single source of the
        # reference-matching logic (also used by /thread switch|delete|pin).
        from ...core.command_executor_threads import (
            _format_thread_resolution_ambiguity,
            resolve_thread_reference,
        )
        from .commands._shared import normalize_thread_id, thread_title

        threads = await self._load_threads_for_startup(f"Cannot open thread '{ref}'")
        if threads is None:
            return None
        resolution = resolve_thread_reference(threads, ref)
        if resolution.matched and resolution.thread is not None:
            thread_id = normalize_thread_id(resolution.thread)
            return {"thread_id": thread_id, "title": thread_title(resolution.thread)}
        if resolution.status == "ambiguous":
            message = _format_thread_resolution_ambiguity(ref, resolution.matches)
        else:
            message = f"No thread matching '{ref}'."
        self._render_startup_error(message, self._startup_capabilities())
        return None

    async def _resolve_most_recent_thread(self) -> dict[str, str] | None:
        """Find the most recently updated thread for ``--continue``."""
        from .commands._shared import normalize_thread_id, thread_title

        threads = await self._load_threads_for_startup("Cannot continue")
        if threads is None:
            return None
        if not threads:
            self._render_startup_error(
                "No threads found to continue.",
                self._startup_capabilities(),
            )
            return None

        most_recent = max(
            threads,
            key=lambda t: str(t.get("updated_at") or t.get("created_at") or ""),
        )
        tid = normalize_thread_id(most_recent)
        if not tid:
            self._render_startup_error(
                "No threads found to continue.",
                self._startup_capabilities(),
            )
            return None
        return {"thread_id": tid, "title": thread_title(most_recent)}

    def _session_resume_requested(self) -> bool:
        return self.runtime_config.continue_last or bool(self.runtime_config.resume_ref)

    async def _resolve_session_resume_flags(self) -> dict[str, str] | None:
        """Resolve ``--continue`` or ``--resume`` to a thread, if either was set."""
        if self.runtime_config.continue_last:
            return await self._resolve_most_recent_thread()
        resume_ref = str(self.runtime_config.resume_ref or "").strip()
        if resume_ref:
            return await self._resolve_startup_thread_ref(resume_ref)
        return None

    def _compact_settings(self) -> Any | None:
        """Settings-like object for resolving the compact trigger in displays."""
        try:
            return self.state.settings
        except Exception:  # noqa: BLE001
            logger.debug("Failed to resolve settings for compact display", exc_info=True)
            return None

    def _status_connection_label(self) -> str:
        return concise_connection_label(self._header_snapshot, self._client)

    def _status_connection_unhealthy(self) -> bool:
        return connection_is_unhealthy(self._header_snapshot, self._client)

    def _render_current_header(self, capabilities: TerminalCapabilities | None = None) -> None:
        selected_capabilities = capabilities or self._active_capabilities
        render_welcome(
            self.state,
            self._header_snapshot,
            theme=self.theme,
            capabilities=selected_capabilities,
        )

    def _refresh_header_snapshot(
        self,
        capabilities: TerminalCapabilities | None = None,
    ) -> CLIHeaderSnapshot | None:
        """Sync wrapper over the async twin (plain REPL path, no running loop)."""
        return asyncio.run(self._refresh_header_snapshot_async(capabilities))

    async def _refresh_header_snapshot_async(
        self,
        capabilities: TerminalCapabilities | None = None,
    ) -> CLIHeaderSnapshot | None:
        del capabilities
        if self._client is None:
            self._header_snapshot = None
            return None
        snapshot = await build_header_snapshot(
            self.state,
            self._client,
            runtime_config=self.runtime_config,
        )
        self._header_snapshot = snapshot
        self._header_refresh_pending = False
        runtime = self._active_rich_runtime
        if runtime is not None:
            runtime.invalidate()
        return snapshot

    def _mark_header_refresh_pending(self) -> None:
        self._header_refresh_pending = True

    def _refresh_and_render_pending_header(
        self,
        capabilities: TerminalCapabilities,
    ) -> None:
        if not self._header_refresh_pending or capabilities.renderer == "plain":
            return
        self._refresh_header_snapshot(capabilities)
        self._render_current_header(capabilities)

    async def _refresh_and_render_pending_header_async(
        self,
        runtime: _RichReplRuntime,
    ) -> None:
        if not self._header_refresh_pending or runtime.capabilities.renderer == "plain":
            return
        await self._refresh_header_snapshot_async(runtime.capabilities)
        await runtime.render_above_prompt(
            lambda: self._render_current_header(runtime.capabilities)
        )

    async def _close_selected_client(self) -> None:
        client = self._client
        self._client = None
        close_attr = getattr(client, "close", None)
        if callable(close_attr):
            close: Any = close_attr
            await close()

    def _create_repl_renderer(
        self,
        capabilities: TerminalCapabilities,
    ) -> _ReplRenderer:
        width = getattr(capabilities, "width", None)
        if capabilities.renderer == "plain":
            return PlainRenderer(width=width)
        return RichReplRenderer(
            capabilities=capabilities,
            width=width,
            theme=self.theme,
            stream_rich_response_lines=bool(
                getattr(self.runtime_config, "rich_scroll_region", False)
            ),
            download_base_url=getattr(self._client, "base_url", "") or "",
            tool_icon=self.tool_icon,
        )

    def _repl_loop(
        self,
        session,
        use_prompt_toolkit: bool,
        capabilities: TerminalCapabilities,
        renderer: _ReplRenderer,
        *,
        runtime: _RichReplRuntime | None = None,
    ) -> None:
        """Inner REPL loop, run inside patch_stdout context."""
        while self.state.running:
            try:
                if use_prompt_toolkit:
                    from .input import get_prompt

                    prompt = get_prompt(
                        self.state,
                        busy=bool(runtime and runtime.busy),
                        theme=self.theme,
                    )
                    prompt_kwargs = runtime.prompt_kwargs() if runtime else {}
                    user_input = session.prompt(prompt, **prompt_kwargs)
                else:
                    user_input = self.state.console.input(
                        "[bold cyan]You:[/bold cyan] "
                    )

                if not user_input.strip():
                    continue

                stripped = user_input.strip()

                # Dispatch /commands
                if stripped.startswith("/"):
                    self._dispatch_command(
                        stripped,
                        capabilities,
                        renderer,
                        session=session if use_prompt_toolkit else None,
                    )
                    continue

                # Legacy bare commands (no / prefix)
                lower = stripped.lower()
                if lower in ("exit", "quit", "q"):
                    self.state.running = False
                    self.state.console.print("[dim]Goodbye![/dim]")
                    continue
                if lower == "clear":
                    self.state.console.clear()
                    if capabilities.renderer != "plain":
                        self._refresh_header_snapshot(capabilities)
                        self._render_current_header(capabilities)
                    continue
                if lower == "help":
                    self._dispatch_command("/help", capabilities, renderer)
                    continue

                # Chat message
                self._submit_repl_message(stripped, renderer, runtime=runtime)

            except KeyboardInterrupt:
                # At the prompt, Ctrl+C clears input (prompt_toolkit handles it).
                # If we get here, just continue.
                self.state.console.print()
                continue
            except EOFError:
                self.state.running = False
                self.state.console.print("[dim]Goodbye![/dim]")

    def _dispatch_command(
        self,
        raw_input: str,
        capabilities: TerminalCapabilities,
        renderer: _ReplRenderer,
        session: Any | None = None,
    ) -> None:
        """Dispatch one slash command through the v2 command context."""

        context = CommandContext(
            client=self._client,
            output=self._command_output_sink(capabilities),
            dispatch_state=self._dispatch_repl_action,
            # The command runs under asyncio.run below, so a prompt it awaits
            # (/login's token) is served INSIDE that loop: the async twin
            # (session.prompt_async) is the only prompt that can run there.
            # prompt_toolkit's sync session.prompt starts its own loop and
            # refuses with "asyncio.run() cannot be called from a running event
            # loop" (first public-beta Windows test, 2026-09-07).
            prompt_handler=lambda prompt: self._prompt_for_input_async(
                prompt,
                session=session,
            ),
            secret_prompt_handler=lambda prompt: self._prompt_for_input_async(
                prompt,
                secret=True,
                session=session,
            ),
            thread_id=self.state.thread_id,
            user_id=self.state.user_id,
            registry=self.registry,
            metadata={
                "capabilities": capabilities,
                "ui_state": getattr(renderer, "state", None),
                "transcript_verbose": bool(
                    getattr(renderer, "transcript_verbose", False)
                ),
            },
        )
        result = asyncio.run(self.registry.dispatch_async(context, raw_input))
        self._apply_repl_command_result(result, capabilities)
        if self.state.thread_is_draft and self.state.running:
            asyncio.run(self._settle_draft_thread())

        chat_stream_command = _chat_stream_command_from_result(result)
        if chat_stream_command:
            self._send_message(chat_stream_command, renderer)
            return

        retry_message = result.payload.get("retry_message")
        if retry_message and isinstance(retry_message, str):
            self._send_message(retry_message, renderer)

    async def _dispatch_command_async(
        self,
        raw_input: str,
        capabilities: TerminalCapabilities,
        renderer: _ReplRenderer,
        *,
        session: Any | None = None,
        runtime: _RichReplRuntime | None = None,
    ) -> None:
        """Dispatch one slash command from the async Rich prompt loop."""

        output_sink = (
            ListCommandOutputSink()
            if runtime is not None and capabilities.renderer != "plain"
            else self._command_output_sink(capabilities)
        )
        context = CommandContext(
            client=self._client,
            output=output_sink,
            dispatch_state=self._dispatch_repl_action,
            prompt_handler=lambda prompt: self._prompt_for_input_async(
                prompt,
                session=session,
                runtime=runtime,
            ),
            secret_prompt_handler=lambda prompt: self._prompt_for_input_async(
                prompt,
                secret=True,
                session=session,
                runtime=runtime,
            ),
            thread_id=self.state.thread_id,
            user_id=self.state.user_id,
            registry=self.registry,
            metadata={
                "capabilities": capabilities,
                "ui_state": getattr(renderer, "state", None),
                "transcript_verbose": bool(
                    getattr(renderer, "transcript_verbose", False)
                ),
            },
        )
        result = await self.registry.dispatch_async(context, raw_input)
        if runtime is not None:
            await self._apply_repl_command_result_async(result, capabilities, runtime)
        else:
            self._apply_repl_command_result(result, capabilities)
        if runtime is not None and bool(result.payload.get("thread_switched")):
            if result.messages:
                runtime.set_status_notice(result.messages[0].content)
            await self._render_current_thread_history_above_prompt(runtime)
            return
        if runtime is not None and isinstance(output_sink, ListCommandOutputSink):
            await self._render_command_messages_above_prompt(output_sink.messages, runtime)
        if runtime is not None:
            await self._refresh_and_render_pending_header_async(runtime)
        if self.state.thread_is_draft and self.state.running:
            await self._settle_draft_thread()

        chat_stream_command = _chat_stream_command_from_result(result)
        if chat_stream_command:
            if runtime is not None:
                await self._send_message_async(
                    chat_stream_command,
                    renderer,
                    runtime=runtime,
                )
            else:
                self._send_message(chat_stream_command, renderer)
            return

        retry_message = result.payload.get("retry_message")
        if retry_message and isinstance(retry_message, str):
            if runtime is not None:
                await self._send_message_async(retry_message, renderer, runtime=runtime)
            else:
                self._send_message(retry_message, renderer)

    def _command_output_sink(self, capabilities: TerminalCapabilities):
        if capabilities.renderer == "plain":
            return PlainCommandOutputSink()
        return RichConsoleCommandOutputSink(self.state.console, theme=self.theme)

    async def _dispatch_repl_action(self, action: Any) -> None:
        if not isinstance(action, dict):
            return
        action_type = action.get("type")
        refresh_header = False
        if action_type == "switch_thread":
            thread_id = str(action.get("thread_id") or self.state.thread_id)
            self.state.switch_thread(thread_id)
            self._repl_thread_label = str(action.get("thread_label") or thread_id)
            if action.get("model"):
                self._repl_model_label = str(action.get("model"))
            self._reset_active_repl_state()
            self._stop_following_background_turn()
            refresh_header = True
        elif action_type == "switch_user":
            user_id = str(action.get("user_id") or self.state.user_id)
            self.state.user_id = user_id
            if self.state.thread_is_draft:
                # The id may be the other user's thread by now.
                self.state.reserve_thread()
            self._repl_thread_label = None
            self._repl_model_label = None
            if self._local_client is not None:
                self._local_client.default_user_id = user_id
            self.runtime_config = replace(
                self.runtime_config,
                user_id=user_id,
                user_id_explicit=True,
            )
            self._reset_active_repl_state()
            self._stop_following_background_turn()
            refresh_header = True
        elif action_type == "replace_client":
            await self._replace_repl_client(action)
            runtime = self._active_rich_runtime
            if runtime is not None:
                if is_disconnected_client(self._client):
                    runtime.set_status_notice(
                        _disconnected_notice_text(
                            self._client,
                            auto_reconnect=True,
                        ),
                        level="warning",
                    )
                runtime.restart_autonomous_listener()
                runtime.start_reconnect_watcher()
            refresh_header = True
        elif action_type == "set_thread_label":
            self._repl_thread_label = str(
                action.get("thread_label")
                or self._repl_thread_label
                or self.state.thread_id
            )
            refresh_header = True
        elif action_type == "set_model":
            self._repl_model_label = str(action.get("model") or "")
            refresh_header = True
        elif action_type == "set_reasoning":
            enabled = bool(action.get("enabled"))
            effort = str(action.get("effort") or "")
            if enabled:
                self._repl_reasoning_label = f"think {effort}" if effort else "think on"
            else:
                self._repl_reasoning_label = ""
            refresh_header = True
        elif action_type == "thread_config_updated":
            refresh_header = True
        elif action_type in {
            "thread_metadata_updated",
            "thread_context_updated",
            "tools_updated",
            "skills_updated",
            "mcp_updated",
            "triggers_updated",
        }:
            refresh_header = True
        elif action_type == "set_transcript_verbose":
            renderer = self._active_repl_renderer
            if renderer is not None and hasattr(renderer, "transcript_verbose"):
                setattr(renderer, "transcript_verbose", bool(action.get("enabled")))
        elif action_type == "theme_updated":
            theme = action.get("theme")
            if isinstance(theme, CLITheme):
                self.theme = theme
                renderer = self._active_repl_renderer
                if renderer is not None and hasattr(renderer, "set_theme"):
                    renderer.set_theme(theme)
                runtime = self._active_rich_runtime
                if runtime is not None and runtime.application is not None:
                    runtime.application.style = _repl_prompt_style(
                        runtime.capabilities,
                        theme=theme,
                    )
                    runtime.invalidate()
                refresh_header = True
        elif action_type == "tool_icon_updated":
            icon = str(action.get("icon") or "") or DEFAULT_TOOL_ICON
            self.tool_icon = icon
            renderer = self._active_repl_renderer
            if renderer is not None and hasattr(renderer, "set_tool_icon"):
                renderer.set_tool_icon(icon)
        elif action_type == "statusbar_updated":
            layout = action.get("layout")
            if isinstance(layout, StatusBarLayout):
                runtime = self._active_rich_runtime
                if runtime is not None:
                    runtime.apply_statusbar_layout(layout)
            return
        elif action_type == "clear_transcript":
            self._reset_active_repl_state()
            runtime = self._active_rich_runtime
            if runtime is not None:
                await runtime.render_from_screen_top(lambda: None)
            else:
                self.state.console.clear()
            refresh_header = True
        elif action_type == "undo_last_exchange":
            self._undo_last_exchange_from_renderer()
            refresh_header = True
        elif action_type == "redraw":
            runtime = self._active_rich_runtime
            if runtime is not None:
                await runtime.redraw()
            return
        elif action_type == "open_form":
            spec = action.get("spec")
            runtime = self._active_rich_runtime
            if runtime is not None and isinstance(spec, form_panel.FormSpec):
                runtime.open_form(spec)
            return
        elif action_type == "close_form":
            runtime = self._active_rich_runtime
            if runtime is not None:
                runtime.close_form()
                runtime.invalidate()
            return
        if refresh_header:
            self._mark_header_refresh_pending()
        # Every action that changes which thread is open, or what it is
        # called, ends here; showing an unchanged title writes nothing.
        self._sync_terminal_title()

    def _sync_terminal_title(self) -> None:
        """Name the terminal after the open thread."""

        self._terminal_title.show(self._open_thread_title() or APP_TITLE)

    def _open_thread_title(self) -> str:
        """The open thread's own title, or nothing when it has none."""

        thread_id = self.state.thread_id
        # A thread known only by its id is labelled with that id.
        placeholders = {"", UNTITLED_THREAD_TITLE, thread_id, thread_id[:8]}
        label = str(self._repl_thread_label or "").strip()
        if label in placeholders and self.state.agent is not None:
            # The in-process client: titles live in the local store, which
            # is where the status bar reads an unlabelled thread's name too.
            with suppress(Exception):
                label = self.state.get_thread_title()
        return "" if label in placeholders else clean_title(label)

    def _thread_retitled(self, title: str) -> None:
        """The open thread has a new title that no command here gave it."""

        self._repl_thread_label = title
        self._sync_terminal_title()
        runtime = self._active_rich_runtime
        if runtime is not None:
            runtime.invalidate()

    def _adopt_first_turn_title(self, event: Any, thread_id: str) -> None:
        """Take the title a thread's first turn gave it.

        The backend names an untitled thread after its first message and says
        so on that turn's done event. Without this the open thread would keep
        its placeholder label until the next start.
        """

        if isinstance(event, Mapping) and event.get("type") == "done":
            event = normalize_stream_event(event)
        if not isinstance(event, DoneEvent) or event.dispatched_to:
            return
        title = event.title.strip()
        if not title or thread_id != self.state.thread_id:
            return
        self._thread_retitled(title)

    def _apply_repl_command_result(
        self,
        result: "CommandResult",
        capabilities: TerminalCapabilities,
    ) -> None:
        if result.status == "exit":
            self.state.running = False
        elif result.status == "clear" and capabilities.renderer != "plain":
            self.state.console.clear()
            self._refresh_header_snapshot(capabilities)
            self._render_current_header(capabilities)
        self._refresh_and_render_pending_header(capabilities)

    async def _apply_repl_command_result_async(
        self,
        result: "CommandResult",
        capabilities: TerminalCapabilities,
        runtime: _RichReplRuntime,
    ) -> None:
        if result.status == "exit":
            self.state.running = False
            runtime.exit()
            return
        if result.status == "clear" and capabilities.renderer != "plain":
            self._reset_active_repl_state()

            def clear_and_welcome() -> None:
                self._render_current_header(capabilities)

            await self._refresh_header_snapshot_async(capabilities)
            await runtime.render_from_screen_top(clear_and_welcome)
            return

    async def _render_command_messages_above_prompt(
        self,
        messages: Sequence[CommandMessage],
        runtime: _RichReplRuntime,
    ) -> None:
        if not messages:
            return

        def render_messages() -> None:
            sink = RichConsoleCommandOutputSink(self.state.console, theme=self.theme)
            for message in messages:
                sink.emit(message)

        await runtime.render_above_prompt(render_messages)

    async def _load_startup_history_into_renderer(
        self,
        renderer: RichReplRenderer,
    ) -> None:
        if self._startup_history_thread_id != self.state.thread_id:
            return
        try:
            history_state = await self._load_current_thread_history_state()
        except Exception as exc:  # noqa: BLE001 - history load must not kill REPL.
            self.state.console.print(
                f"[yellow]Could not load thread history: "
                f"{exc or exc.__class__.__name__}[/yellow]"
            )
            return
        renderer.reset_state(history_state)
        renderer.render_state()
        self._startup_history_thread_id = None

    async def _render_current_thread_history_above_prompt(
        self,
        runtime: _RichReplRuntime,
    ) -> None:
        try:
            history_state = await self._load_current_thread_history_state()
        except Exception as exc:  # noqa: BLE001 - keep the interactive prompt alive.
            runtime.set_status_notice(
                f"Could not load history: {exc or exc.__class__.__name__}",
                level="warning",
            )
            history_state = create_initial_state(
                thread_id=self.state.thread_id,
                user_id=self.state.user_id,
                now=time.monotonic(),
            )

        await self._refresh_header_snapshot_async(runtime.capabilities)

        def render_thread() -> None:
            self._render_current_header(runtime.capabilities)
            runtime.renderer.reset_state(history_state)
            runtime.renderer.render_state()

        await runtime.render_from_screen_top(render_thread)
        runtime.invalidate()

    async def _load_current_thread_history_state(self):
        from .history import cli_state_from_history

        if self._client is None:
            return create_initial_state(
                thread_id=self.state.thread_id,
                user_id=self.state.user_id,
                now=time.monotonic(),
            )
        history = await self._client.get_history(
            self.state.thread_id,
            self.state.user_id,
        )
        return cli_state_from_history(
            history,
            thread_id=self.state.thread_id,
            user_id=self.state.user_id,
        )

    def _submit_repl_message(
        self,
        raw_input: str,
        renderer: _ReplRenderer,
        *,
        runtime: _RichReplRuntime | None = None,
    ) -> None:
        from .input import parse_composer_submission

        submission = parse_composer_submission(raw_input, cwd=Path.cwd())
        if submission.attachment_errors:
            message = submission.attachment_errors[0]
            if runtime is not None:
                runtime.set_status_notice(message, level="warning")
            elif isinstance(renderer, PlainRenderer):
                sys.stderr.write(f"{message}\n")
                sys.stderr.flush()
            else:
                self.state.console.print(f"[yellow]{message}[/yellow]")
            return
        self._send_message(
            submission.message,
            renderer,
            attachments=submission.attachments,
            runtime=runtime,
        )

    async def _submit_rich_submission_async(
        self,
        submission: Any,
        renderer: _ReplRenderer,
        *,
        runtime: _RichReplRuntime,
    ) -> None:
        active_task = runtime.current_turn_task
        if (
            runtime.busy
            or (active_task is not None and not active_task.done())
            # Or only a background turn is on screen, rendered from the
            # autonomous feed (see waits_for_background_turn for what does
            # not wait for one).
            or (
                runtime.background_turn_live
                and runtime.waits_for_background_turn(submission)
            )
        ):
            # A turn is running. A plain message goes to the backend now, so
            # the turn absorbs it at its next tool boundary; whatever cannot
            # go that way (see steer_submission) waits in the local queue and
            # is sent, in order, once what is on screen has ended.
            if not runtime.steer_submission(submission):
                runtime.queue_submission(submission)
            return

        self._start_submission_chain(submission, renderer, runtime=runtime)

    def _start_submission_chain(
        self,
        submission: Any,
        renderer: _ReplRenderer,
        *,
        runtime: _RichReplRuntime,
    ) -> None:
        runtime.current_turn_task = asyncio.create_task(
            self._run_rich_submission_chain(
                submission,
                renderer,
                runtime=runtime,
            ),
            name="NymeriaCLIRichSubmission",
        )

    def _stop_following_background_turn(self) -> None:
        """The active thread or user changed: the feed stops reporting on it."""

        runtime = self._active_rich_runtime
        if runtime is not None:
            runtime.end_background_turn(lost_sight=True)

    def _settle_after_background_turn(
        self,
        renderer: _ReplRenderer,
        *,
        runtime: _RichReplRuntime,
    ) -> None:
        """A background turn the feed rendered is over: settle what it left.

        Messages typed while it ran were steered into it or kept waiting
        here, as during a turn sent from this terminal, and they are owed the
        same ending: one that took the thread renders as the next turn, one
        the turn never read comes back to the composer, and what waited
        locally is sent. A turn sent from here that is still on screen does
        all of that itself when it ends (``_send_message_async``).
        """

        chain = runtime.current_turn_task
        if (chain is not None and not chain.done()) or runtime.busy:
            return
        if not runtime.steering.pending:
            self._send_what_waited_locally(renderer, runtime=runtime)
            return
        # Busy from here, not from the task's first step: a command handled
        # in between would settle the same messages a second time.
        runtime.set_busy(True)
        runtime.current_turn_task = asyncio.create_task(
            self._settle_steered_messages(renderer, runtime=runtime),
            name="NymeriaCLIRichBackgroundSettle",
        )

    async def _settle_steered_messages(
        self,
        renderer: _ReplRenderer,
        *,
        runtime: _RichReplRuntime,
    ) -> bool:
        """What a submission chain does once its turn has ended, with no turn."""

        try:
            await self._render_steered_turns(renderer, runtime=runtime)
        finally:
            runtime.set_busy(False)
            runtime.current_turn_task = None
        self._send_what_waited_locally(renderer, runtime=runtime)
        return True

    async def _render_steered_turns(
        self,
        renderer: _ReplRenderer,
        *,
        runtime: _RichReplRuntime,
    ) -> None:
        """Render each steered message that became a turn of its own, in order.

        ``steering.next_turn`` also settles what the turn before left behind,
        so this runs after every turn that messages could be steered into.
        """

        while (steered := await runtime.steering.next_turn()) is not None:
            await self._render_turn_async(
                steered.message,
                renderer,
                runtime=runtime,
                events=steered.turn_stream(),
                thread_id=steered.thread_id,
            )

    def _send_what_waited_locally(
        self,
        renderer: _ReplRenderer,
        *,
        runtime: _RichReplRuntime,
    ) -> None:
        """Start a chain for the local queue when no chain is there to drain it.

        A chat-stream command (``/skill``, ``/compact``, ...) renders through
        the turn seam without a submission chain. A message queued while it
        ran would otherwise sit there until some later message started a
        chain, and then run after that newer message.
        """

        chain = runtime.current_turn_task
        if (
            (chain is not None and not chain.done())
            or _returning_queue(runtime)
            # What waits here is headed into the background turn on screen,
            # or goes when that turn ends (_settle_after_background_turn).
            or runtime.holds_local_queue_for_background_turn()
        ):
            return
        submission = runtime.next_queued_submission()
        if submission is not None:
            self._start_submission_chain(submission, renderer, runtime=runtime)

    async def _run_rich_submission_chain(
        self,
        submission: Any,
        renderer: _ReplRenderer,
        *,
        runtime: _RichReplRuntime,
    ) -> bool:
        current = submission
        ran_turn = False
        try:
            while current is not None:
                self._chain_submission = current
                ran_turn = await self._send_message_async(
                    current.message,
                    renderer,
                    attachments=current.attachments,
                    runtime=runtime,
                )
                if runtime.holds_local_queue_for_background_turn():
                    runtime.steer_what_waited()
                    break
                if _returning_queue(runtime):
                    # A stop is in flight (backlog #16): the halted turn may
                    # end before the stop RPC resolves, and popping the queue
                    # here would auto-send an entry the stop is about to hand
                    # back to the composer. Leave the deque for the drain.
                    # The same holds while a recall is taking the queue back.
                    # (Above: while a background turn runs, because the
                    # request that just ended was queued behind it or ran
                    # elsewhere, what waits here goes into that turn or
                    # when it ends.)
                    break
                current = runtime.next_queued_submission()
        finally:
            self._chain_submission = None
            runtime.clear_queued_notice_if_idle()
            runtime.current_turn_task = None
        return ran_turn

    def _send_message(
        self,
        message: str,
        renderer: _ReplRenderer,
        *,
        attachments: Sequence[Attachment] | None = None,
        runtime: _RichReplRuntime | None = None,
    ) -> None:
        """Send a chat message through the selected client and render it."""

        if self._client is None:
            raise RuntimeError("CLI agent client has not been selected")

        render_context = runtime.render_lock if runtime is not None else nullcontext()
        if runtime is not None:
            runtime.set_busy(True)
        try:
            with render_context:
                if not isinstance(renderer, PlainRenderer):
                    self.state.console.print()

                renderer.start_turn(
                    message,
                    thread_id=self.state.thread_id,
                    user_id=self.state.user_id,
                    attachments=attachments,
                )
                try:
                    asyncio.run(
                        self._render_message_stream(
                            message,
                            renderer,
                            attachments=attachments,
                        )
                    )
                except KeyboardInterrupt:
                    self._stop_current_turn()
                    self._render_cancelled(renderer)
                    return
        finally:
            if runtime is not None:
                runtime.set_busy(False)

        # Auto-title on first message
        if self._client is self._local_client:
            self._maybe_auto_title(message)
            self._sync_terminal_title()

    async def _send_message_async(
        self,
        message: str,
        renderer: _ReplRenderer,
        *,
        attachments: Sequence[Attachment] | None = None,
        runtime: _RichReplRuntime,
    ) -> bool:
        """Send a chat message while the Rich prompt remains active.

        The single seam every Rich REPL turn passes through, with or without
        a submission chain. A message steered into the turn (sent to the
        backend while it ran) is normally absorbed by it; one that arrived
        too late for that takes the thread and runs as a turn of its own.
        Each of those renders here, in order, before the prompt goes idle
        (``_render_steered_turns``).

        A request that arrives while one is already on screen (a chat-stream
        command typed mid-turn) only renders. The running turn still owns
        the busy state and what was steered into it, and settles both when
        IT ends: this stream ending says nothing about that turn.
        """

        if self._client is None:
            raise RuntimeError("CLI agent client has not been selected")

        if runtime.busy:
            return await self._render_turn_async(
                message,
                renderer,
                attachments=attachments,
                runtime=runtime,
                beside_running_turn=True,
            )

        runtime.set_busy(True)
        try:
            ran_turn = await self._render_turn_async(
                message,
                renderer,
                attachments=attachments,
                runtime=runtime,
            )
            if not runtime.background_turn_live:
                # (Live: this request was queued behind a background turn
                # and its stream, a mirror the backend closes once its batch
                # is absorbed, ended first. Messages steered meanwhile are
                # in that turn's queue, and it settles them when it ends.)
                await self._render_steered_turns(renderer, runtime=runtime)
        finally:
            runtime.set_busy(False)
        if ran_turn:
            await self._settle_draft_thread()
        self._send_what_waited_locally(renderer, runtime=runtime)
        return ran_turn

    async def _render_turn_async(
        self,
        message: str,
        renderer: _ReplRenderer,
        *,
        attachments: Sequence[Attachment] | None = None,
        runtime: _RichReplRuntime,
        events: AsyncIterator[Any] | None = None,
        thread_id: str | None = None,
        beside_running_turn: bool = False,
    ) -> bool:
        """Render one turn: the echo of ``message``, then its stream.

        ``events`` is the stream of a turn that is already running (a steered
        message that took the thread, on ``thread_id``); without it the
        message is sent now, to the active thread.
        ``beside_running_turn`` leaves the turn already on screen as the one
        steering belongs to.
        """

        if not beside_running_turn:
            runtime.note_turn_started()
        opened: int | None = None
        try:
            def start_visible_turn() -> None:
                nonlocal opened
                if not isinstance(renderer, PlainRenderer):
                    self.state.console.print()
                # From here the transcript holds this turn, even when
                # echoing the message is what fails.
                opened = runtime.note_turn_opened()
                renderer.start_turn(
                    message,
                    thread_id=self.state.thread_id,
                    user_id=self.state.user_id,
                    attachments=attachments,
                )

            await runtime.render_above_prompt(start_visible_turn)
            await self._render_message_stream(
                message,
                renderer,
                attachments=attachments,
                runtime=runtime,
                events=events,
                thread_id=thread_id,
            )
        except asyncio.CancelledError:
            raise
        except _MessageTakenBack:
            await runtime.end_open_turn(
                ErrorEvent(code=CANCELLED), DoneEvent(status=CANCELLED), opened=opened
            )
            return False
        except Exception as exc:  # noqa: BLE001 - keep the interactive prompt alive.
            failure = f"Stream failed: {exc or exc.__class__.__name__}"
            runtime.set_status_notice(failure, level="error")
            if opened is not None:
                # This stream is gone, so nothing it carried can end the
                # turn it opened. Left open, that turn keeps reading as in
                # progress for as long as the terminal runs.
                await runtime.end_open_turn(
                    ErrorEvent(content=failure, code="stream_failed"),
                    opened=opened,
                )
            return False
        finally:
            if isinstance(renderer, RichReplRenderer):
                # The turn is over, so no tool result can arrive to flip a
                # still-registered live row. This sits on the single turn
                # seam rather than on the submission chain, because
                # chat_stream slash commands (/skill, /orchestrate, /continue,
                # ...) run full agentic turns straight through here without
                # a chain. Turn STATUS is not the signal either: a mid-turn
                # `compacted` event reads as complete while results are
                # still arriving.
                renderer.drop_live_tool_rows()

        if self._client is self._local_client:
            self._maybe_auto_title(message)
            self._sync_terminal_title()
        return True

    async def _render_message_stream(
        self,
        message: str,
        renderer: _ReplRenderer,
        *,
        attachments: Sequence[Attachment] | None = None,
        runtime: _RichReplRuntime | None = None,
        events: AsyncIterator[Any] | None = None,
        thread_id: str | None = None,
    ) -> None:
        # Whose request this is and the thread it runs on: the user can
        # switch away while the thread is registered or its stream lasts.
        client, user_id = self._client, self.state.user_id
        held_thread = thread_id or self.state.thread_id
        assert client is not None
        if events is None and self.state.thread_is_draft:
            await self._start_thread_for(message)
        if runtime is None:
            if events is None:
                events = client.stream_chat(
                    message,
                    held_thread,
                    user_id,
                    attachments=attachments,
                )
            await renderer.render_async_events(events)
            return

        if events is None:
            events = client.stream_chat(
                message,
                held_thread,
                user_id,
                attachments=attachments,
                mark_thread_taken=True,
            )
        # The marker is the stream's proof that it holds the thread, which is
        # what lets a message typed now be sent into this turn. It holds only
        # while this stream lasts, and it is not something to render.
        stream = object()
        # A request the backend queued behind a running turn is answered with
        # a receipt, and once that turn picks it up its stream MIRRORS the
        # turn (core/agent.astream fans the holder's events into it). When
        # the holder is a background turn, the autonomous feed renders the
        # same events: a second copy would print every chunk twice. The
        # request was sent as a turn of its own because the terminal had not
        # seen that background turn yet (``background_turn_live``).
        queued = mirroring = feed_renders_it = dispatched = False
        try:
            async for event in events:
                self._adopt_first_turn_title(event, held_thread)
                if getattr(event, "type", "") == "dispatched":
                    # Ahead of the marker on the wire: the turn that follows
                    # runs on another thread, and holds that one.
                    dispatched = True
                if isinstance(event, PromptQueueEvent):
                    if event.kind == PROMPT_QUEUE_PROMOTED:
                        runtime.stream_took_thread(
                            stream, held_thread, dispatched=dispatched
                        )
                        continue
                    if event.kind == "prompt_queued":
                        queued = True
                    elif queued and event.kind in _MIRROR_STARTS:
                        mirroring = True
                if mirroring:
                    # Latched: the feed's ``task_completed`` can overtake the
                    # tail of this mirror, which is still that turn's output.
                    feed_renders_it = feed_renders_it or runtime.background_turn_live
                    if feed_renders_it:
                        continue
                await runtime.render_event_above_prompt(event)
        finally:
            runtime.stream_ended(stream)

    async def _start_thread_for(self, message: str) -> None:
        """Register the thread ``message`` starts; a stop meanwhile raises."""

        typed = self._chain_submission
        self._unsent_message = message if typed is None else typed_text(typed)
        try:
            await self._start_draft_thread()
            taken_back = self._unsent_message is None
        finally:
            self._unsent_message = None
        if taken_back:
            raise _MessageTakenBack

    def _reset_active_repl_state(self) -> None:
        renderer = self._active_repl_renderer
        if renderer is None or not hasattr(renderer, "reset_state"):
            return
        renderer.reset_state(
            create_initial_state(
                thread_id=self.state.thread_id,
                user_id=self.state.user_id,
                now=time.monotonic(),
            )
        )

    def _undo_last_exchange_from_renderer(self) -> None:
        """Remove the last user+assistant message pair from the renderer state."""
        from .state.model import AssistantMessage, UserMessage

        renderer = self._active_repl_renderer
        if renderer is None or not hasattr(renderer, "state") or not hasattr(renderer, "reset_state"):
            return
        ui_state = renderer.state
        messages = list(ui_state.messages)
        found_assistant = False
        cut_index = len(messages)
        for i in range(len(messages) - 1, -1, -1):
            msg = messages[i]
            if isinstance(msg, AssistantMessage) and not found_assistant:
                found_assistant = True
                cut_index = i
            elif isinstance(msg, UserMessage) and found_assistant:
                cut_index = i
                break
        if cut_index < len(messages):
            new_state = replace(ui_state, messages=tuple(messages[:cut_index]))
            renderer.reset_state(new_state)


    def _stop_current_turn(self) -> None:
        """Sync wrapper over the async twin (plain REPL path, no running loop)."""
        try:
            asyncio.run(self._stop_current_turn_async())
        except Exception:  # noqa: BLE001 - cancellation feedback is best effort.
            logger.debug("Failed to stop the current turn", exc_info=True)
            return

    async def _stop_current_turn_async(self) -> Mapping[str, Any] | None:
        """Ask the backend to stop; returns the stop response when available.

        The response carries ``restored_prompts`` (queued user prompts the
        backend handed back instead of discarding, backlog #16); the rich
        REPL restores them to the composer. None means the stop could not
        be delivered (no client / network failure).
        """
        if self._client is None:
            return None
        try:
            return await self._client.stop(self.state.thread_id, self.state.user_id)
        except Exception:  # noqa: BLE001 - cancellation feedback is best effort.
            logger.debug("Failed to stop the current turn", exc_info=True)
            return None

    def _render_cancelled(self, renderer: _ReplRenderer) -> None:
        if isinstance(renderer, PlainRenderer):
            sys.stderr.write("Cancelled.\n")
            sys.stderr.flush()
            return
        self.state.console.print("[dim]Cancelled.[/dim]")

    def _render_startup_error(
        self,
        message: str,
        capabilities: TerminalCapabilities,
    ) -> None:
        if capabilities.renderer == "plain":
            sys.stderr.write(f"Error: {strip_ansi(message)}\n")
            sys.stderr.flush()
            return
        self.state.console.print(f"[red]Error: {message}[/red]")

    def _maybe_auto_title(self, first_message: str) -> None:
        """Auto-generate a thread title if this looks like the first message."""
        store = self.state.thread_metadata_manager.get_store(self.state.user_id)
        meta = store.threads.get(self.state.thread_id)
        if meta and meta.title_source != "default":
            return  # Already titled

        # Use the first message as a rough title
        title = first_message[:50].strip()
        if len(first_message) > 50:
            title += "..."

        self.state.thread_metadata_manager.upsert_thread(
            self.state.user_id,
            self.state.thread_id,
            title=title,
            title_source="auto",
        )

    async def _replace_repl_client(self, action: Any) -> None:
        next_client = action.get("client") if isinstance(action, dict) else None
        if next_client is None:
            return
        old_client = self._client
        self._client = next_client
        self._apply_selected_client_user(next_client, action.get("user_id"))
        if old_client is not None and old_client is not next_client:
            close_attr = getattr(old_client, "close", None)
            if callable(close_attr):
                close: Any = close_attr
                await close()

    async def _apply_reconnected_client(
        self,
        client: AgentClient,
        *,
        runtime: "_RichReplRuntime | None" = None,
    ) -> None:
        """Swap in a live client after a background reconnect, and surface it.

        Reuses the same ``replace_client`` path as /login so the old placeholder
        is closed, the header refreshes, and the autonomous stream restarts; then
        announces the recovered connection in the status bar.
        """

        user_id = str(
            getattr(client, "default_user_id", None) or self.state.user_id or "default"
        )
        api_url = str(getattr(client, "base_url", "") or "")
        await self._dispatch_repl_action(
            {
                "type": "replace_client",
                "client": client,
                "user_id": user_id,
                "api_url": api_url,
            }
        )
        if runtime is not None:
            runtime.set_status_notice(
                str(getattr(client, "startup_notice", "") or "")
                if getattr(client, "signed_in_locally", False)
                else f"Reconnected to {api_url or 'backend'} as {user_id}.",
                level="info",
            )
            await self._refresh_and_render_pending_header_async(runtime)

    def _apply_selected_client_user(
        self,
        client: Any,
        user_id: Any | None = None,
    ) -> None:
        selected_user_id = str(
            user_id
            or getattr(client, "default_user_id", None)
            or self.state.user_id
            or "default"
        )
        self.state.user_id = selected_user_id
        if self._local_client is not None:
            self._local_client.default_user_id = selected_user_id
        self.runtime_config = replace(
            self.runtime_config,
            user_id=selected_user_id,
            user_id_explicit=True,
        )

    async def _prompt_for_input_async(
        self,
        prompt: str,
        *,
        secret: bool = False,
        session: Any | None = None,
        runtime: _RichReplRuntime | None = None,
    ) -> str:
        if session is not None:
            prompt_kwargs = runtime.prompt_kwargs() if runtime is not None else {}
            prompt_message = (
                runtime.prompt_fragments(prompt)
                if runtime is not None
                else prompt
            )
            # prompt_toolkit persists every kwarg on the session (is_password
            # included), and the REPL's own next prompt passes none of its
            # own, so a secret prompt left as-is would mask the rest of the
            # session as asterisks. Restore what the session had.
            previous_is_password = getattr(session, "is_password", False)
            try:
                return await session.prompt_async(
                    prompt_message,
                    is_password=secret,
                    **prompt_kwargs,
                )
            finally:
                session.is_password = previous_is_password
        if runtime is not None and runtime.application is not None:
            from prompt_toolkit.application import run_in_terminal

            def read_prompt() -> str:
                if secret:
                    return getpass.getpass(prompt)
                return input(prompt)

            return str(await run_in_terminal(read_prompt, in_executor=True))
        if secret:
            return await asyncio.to_thread(getpass.getpass, prompt)
        return await asyncio.to_thread(self.state.console.input, prompt)

    def _render_retired_notice(self, capabilities: TerminalCapabilities) -> None:
        """Say at an interactive start that ``nym`` replaces this client.

        One-shot, list and export runs say nothing: scripts read those.
        """
        lines = [RETIRED_NOTICE]
        if not nym_is_installed():
            lines.append(f"Install it{nym_install_shell()} with: {nym_install_command()}")
        for line in lines:
            if capabilities.renderer == "plain":
                sys.stderr.write(f"{line}\n")
                sys.stderr.flush()
            else:
                # As typed and on one line: the command has square brackets,
                # which are markup to Rich, and is there to be copied.
                self.state.console.print(
                    line, style="yellow", markup=False, highlight=False, soft_wrap=True
                )

    def _render_startup_notice(
        self,
        client: Any,
        capabilities: TerminalCapabilities,
    ) -> None:
        """Print a connected client's one startup line, if it has one (#101 15a)."""
        notice = str(getattr(client, "startup_notice", "") or "")
        if not notice:
            return
        if capabilities.renderer == "plain":
            sys.stderr.write(f"{strip_ansi(notice)}\n")
            sys.stderr.flush()
            return
        from rich.markup import escape

        self.state.console.print(f"[dim]{escape(notice)}[/dim]")

    def _render_disconnected_notice(
        self,
        client: AgentClient | None,
        capabilities: TerminalCapabilities,
    ) -> None:
        if not is_disconnected_client(client):
            return
        # Only the Rich REPL runs the auto-reconnect watcher, so only it should
        # promise automatic recovery; plain/full-screen point at /reconnect.
        message = _disconnected_notice_text(
            client,
            auto_reconnect=capabilities.renderer == "rich",
        )
        if capabilities.renderer == "plain":
            sys.stderr.write(f"{strip_ansi(message)}\n")
            sys.stderr.flush()
            return
        from rich.markup import escape

        # escape: the copy can carry a file path, and a `[` in it is markup.
        self.state.console.print(f"[yellow]{escape(message)}[/yellow]")


# What a queued request's stream carries first once a turn has picked it up:
# the injection, the stand-in the backend sends when it dropped that event,
# or the notice that its buffer for this request overflowed (which drops the
# oldest events, the injection first).
_MIRROR_STARTS = frozenset({"prompt_injected", "prompt_absorbed", "fanout_dropped"})


def _returning_queue(runtime: Any) -> bool:
    """Whether a stop or a recall is about to hand the local queue back.

    Until it has, nothing may send what waits there.
    """

    for name in ("_stop_task", "_recall_task"):
        task = getattr(runtime, name, None)
        if task is not None and not task.done():
            return True
    return False
