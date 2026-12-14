"""Discord bot trigger for two-way Nymeria communication.

Thin client architecture: the bot calls the Nymeria REST API for all
operations (chat, tools, memory, etc.) instead of running its own
NymeriaAgent. This ensures Discord always reflects the same state as
the frontend app — one agent, one source of truth.

Supports slash commands, @mention responses, DMs, and SSE streaming
for autonomous task results.
"""

# Annotations are kept lazy (PEP 563) so signatures like
# ``message: discord.Message`` do not evaluate the SDK at import time on a lean
# install that omits discord.py.
from __future__ import annotations

import asyncio
import io
import json as _json
import logging
import re
import time
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, NamedTuple, Optional

import httpx

from . import attachment_helpers
from .api_client import NymeriaAPIClient
from .bot_helpers import (
    RESOLVER_UNAVAILABLE_MESSAGE,
    UNLINKED_BUTTON_NOTICE,
    PlatformResolveUnavailableError,
    SeenEventCache,
    UserResolver,
    command_name,
    forward_backend_command,
    scrub_sensitive_message,
    unlinked_sender_notice,
)
from .message_splitter import split_discord_message as split_message
from .sse_consumer import (
    AUTH_PROMPT_EVENT_TYPES,
    AUTH_PROMPT_SEEN_TTL_SECONDS,
    AutonomousTurnAttach,
    NotificationReplyRoutes,
    auth_prompt_dedupe_key,
    auth_prompt_outcome_echoes_command,
    consume_autonomous_firehose,
    consume_chat_stream_with_recovery,
    dispatch_event,
    dispatched_target_thread_id,
    finish_autonomous_delivery,
    fallback_hold_phrase,
    format_auth_prompt_message,
    format_auth_prompt_outcome_message,
    format_dispatched_ack,
    format_fallback_prompt_message,
    format_hook_approval_message,
    format_fallback_hold_reclaimed_message,
    format_provider_fallback_message,
    mention_for_label_line,
    parse_attach_paths,
    prefix_reply_with_mention,
    starts_with_mention,
    unbound_private_chat_notice,
)
from ..core.command_text import has_command_line
from ..core.service_health import HEARTBEAT_INTERVAL_SECONDS, write_service_heartbeat

try:  # pragma: no cover - discord.py ships in the optional nymeriaos[discord] extra.
    import discord
    from discord.ext import commands
except ImportError:  # pragma: no cover - lean installs omit discord.py.
    # Fallback is typed Any (not None) so type-checking treats these as the
    # imported SDK symbols; at runtime they are None, which SDK_AVAILABLE detects.
    _MISSING: Any = None
    discord = _MISSING
    commands = _MISSING

#: True when discord.py is importable. run.py checks this for a friendly error.
SDK_AVAILABLE = discord is not None

logger = logging.getLogger(__name__)


# =============================================================================
# Thread ID Helpers
# =============================================================================


def make_thread_id(guild_id: Optional[int], channel_id: int) -> str:
    """Generate a Nymeria thread ID from Discord IDs."""
    if guild_id:
        return f"discord_{guild_id}_{channel_id}"
    return f"discord_dm_{channel_id}"


# How often the channel <-> thread binding cache is re-read from the API
# (the Telegram bot's interval). /bind and /unbind in THIS process update the
# cache at once; the refresh catches bindings changed anywhere else.
BINDING_REFRESH_INTERVAL_SECONDS = 60
# Until the first read succeeds the cache is empty and bound channels run on
# their native threads, so retry that first read sooner.
BINDING_RETRY_SECONDS = 10

BOUND_CHANNEL_REFUSAL = (
    "This channel is connected to a thread that belongs to a different "
    "Nymeria account, so I can't reply to you here."
)


class ChannelBinding(NamedTuple):
    """A Discord channel bound to an existing Nymeria thread."""

    thread_id: str
    # The account that made the binding (and owns the thread): the only
    # account allowed to use the channel while it is bound.
    user_id: str


CONTEXT_MESSAGE_COUNT = 10

# Approve/Deny views outlive the backend hold (window ceiling 600s) by a
# margin, so a click on a just-expired prompt gets a clean "no longer
# pending" answer; on view timeout the buttons are dropped as a fallback if
# the resolved event never reached this process.
HOOK_APPROVAL_VIEW_TIMEOUT_SECONDS = 30 * 60
# Fallback-consent Swap/Don't-swap views share the same short window; the
# Revert view left on resolved prompts and swap notices stays clickable for
# the whole hold (hours, or permanent), so it lives a day. A click after the
# hold lapsed is an idempotent no-op PATCH.
FALLBACK_PROMPT_VIEW_TIMEOUT_SECONDS = 30 * 60
FALLBACK_REVERT_VIEW_TIMEOUT_SECONDS = 24 * 60 * 60


# Discord shows "<bot> is typing" for about ten seconds per call, so a working
# turn re-sends it; this is the shortest gap between two sends on one stream.
# The callbacks that ask for it fire per streamed reasoning or tool-argument
# chunk, many a second, and an unthrottled send would run into Discord's rate
# limit, which discord.py waits out INSIDE the call, stalling the stream.
TYPING_REFRESH_SECONDS = 8.0


def typing_cleared_by_message(handler: Any) -> None:
    """Note that ``handler`` just POSTED a new message to its channel.

    Discord drops a bot's typing indicator the moment the bot's own message
    arrives (an edit does not), so the throttle below must not swallow the
    next request for one: a turn that writes a short preface and then runs a
    tool would otherwise show nothing for the whole tool run, the very
    stretch the indicator is for (review of #652). Call it after every send
    that creates a message; never after an edit.
    """
    handler._typing_sent_at = float("-inf")


async def show_typing(handler: Any, what: str = "typing indicator") -> None:
    """Show the typing indicator for ``handler``'s channel, throttled.

    ``handler`` is one of the stream handlers below (it carries ``_channel``
    and ``_typing_sent_at``; its message-creating sends call
    ``typing_cleared_by_message``). A refused or failed send is cosmetic and logged
    quietly; anything else is a programming error and logged LOUDLY, because
    the quiet handler is what hid a call discord.py removed in 2.0
    (``trigger_typing``) for the whole life of this bot (#652).
    """
    now = time.monotonic()
    if now - handler._typing_sent_at < TYPING_REFRESH_SECONDS:
        return
    handler._typing_sent_at = now
    try:
        await handler._channel.typing()
    except discord.HTTPException:
        logger.debug("Failed to send %s", what, exc_info=True)
    except Exception:
        logger.warning("Could not send %s", what, exc_info=True)


async def fetch_channel_context(
    channel: Any,
    limit: int = CONTEXT_MESSAGE_COUNT,
    before: Any = None,
    bot_user_id: Optional[int] = None,
) -> str:
    """Fetch recent messages from a Discord channel and format them as context."""
    try:
        messages: List[discord.Message] = []
        async for msg in channel.history(limit=limit, before=before):
            if bot_user_id and msg.author.id == bot_user_id:
                continue
            messages.append(msg)

        if not messages:
            return ""

        messages.reverse()

        lines = []
        for msg in messages:
            text = msg.content
            if not text:
                continue
            # A typed command line is never context. It may hold a
            # credential (`/auth set CODE <value>`, `/env set KEY <value>`)
            # that the bot could not delete, and prepending it here would
            # hand that value to the model on the user's next message.
            # Read exactly as the backend's own check reads a message
            # (every line, through a mention of the bot, copied markdown and
            # look-alike characters), so nothing it would refuse slips in
            # here and nothing here can make it refuse the next message.
            if has_command_line(text):
                continue
            name = msg.author.display_name or msg.author.name
            timestamp = msg.created_at.strftime("%H:%M")
            lines.append(f"[{timestamp}] {name}: {text}")

        if not lines:
            return ""

        context = "\n".join(lines)
        return (
            f"[Discord Channel Context: last {len(lines)} messages]\n"
            f"{context}\n"
            f"[End of channel context]\n\n"
        )
    except Exception as e:
        logger.warning(f"Failed to fetch channel context: {e}")
        return ""


def is_backend_command(text: str) -> bool:
    """Does this message lead with a slash, so nothing may precede it?

    The chat route intercepts a set of commands by FIRST TOKEN
    (``api/routers/chat.py``: /compact, /continue, /quick, /done, /skill,
    /kit, /orchestrate), so anything prepended hides the token mid-string
    and the command is silently demoted to prose. The check is a LEADING
    SLASH rather than that exact set, deliberately: the set lives in the
    backend and grows there, and a copy here would drift silently back
    into the bug. The cost is that a message merely starting with a slash
    (a path, a subreddit) also forwards bare. Same predicate, and same
    reason, as ``slack_bot.py``'s.
    """
    return text.lstrip().startswith("/")


def is_private_channel(channel: Any) -> bool:
    """Whether a channel is a 1:1 DM with one person.

    Everything else (guild channels, threads, group DMs, a channel whose
    type is unknown) is treated as shared.
    """
    return getattr(channel, "type", None) == discord.ChannelType.private


def sender_display_name(author: Any) -> str:
    """The name to print for a message's author.

    Server nickname / global display name, falling back to the username,
    exactly as ``fetch_channel_context`` names prior speakers so the agent
    sees ONE name per person.
    """
    return author.display_name or author.name


def compose_incoming_prompt(
    text: str,
    *,
    sender_name: str,
    context: str = "",
    is_dm: bool = False,
) -> str:
    """Compose what the backend receives for an incoming Discord question.

    The channel-context block names prior speakers but not the person being
    answered, which on a shared-account deployment
    (``DISCORD_DEFAULT_ACCOUNT``) leaves the agent unable to tell who is
    asking at all. The identity line sits between the context block and the
    user's text so the live question still stands out from the history.

    DMs are exempt: the conversation is 1:1 and the account already
    identifies the sender. A DM message leading with ``@thread`` is also
    sent bare: the backend reads the mention only as the message's first
    token, so a context block in front would silently demote it to prose.
    """
    if is_backend_command(text):
        return text
    if is_dm:
        if starts_with_mention(text):
            return text
        return f"{context}{text}"
    return f"{context}[Message from {sender_name}]\n{text}"


def describe_discord_send_error(e: Exception) -> str:
    """Actionable copy for a failed Discord send (#247).

    Forbidden / NotFound are PERMANENT until someone acts (permissions,
    blocked bot, deleted channel), so the description says what has to
    change instead of implying a retry could work.
    """
    text = f"{type(e).__name__}: {e}"
    if discord is not None:
        if isinstance(e, discord.Forbidden):
            return (
                f"{text} (the bot lacks permission to post in this channel, "
                f"or the recipient has blocked it)"
            )
        if isinstance(e, discord.NotFound):
            return (
                f"{text} (the channel no longer exists or is not visible "
                f"to the bot)"
            )
    return text


def parse_thread_id(thread_id: str) -> Dict[str, Any]:
    """Parse a Discord-originated thread ID back into its components."""
    if thread_id.startswith("discord_dm_"):
        return {"type": "dm", "channel_id": thread_id[len("discord_dm_"):]}
    if thread_id.startswith("discord_"):
        parts = thread_id.split("_")
        if len(parts) >= 3:
            return {"type": "guild", "guild_id": parts[1], "channel_id": parts[2]}
    return {"type": "unknown"}


# =============================================================================
# Discord Bot Client
# =============================================================================


# Fall back to ``object`` so this module still imports on a lean install without
# discord.py. run.py refuses to start the bot (via SDK_AVAILABLE) before this
# class is ever instantiated, so the object base is never actually used.
# Typed Any so the dynamic base class is accepted by the type checker.
_BotBase: Any = commands.Bot if commands is not None else object


class NymeriaDiscordBot(_BotBase):
    """Discord bot client — thin API client for Nymeria."""

    # Channel <-> thread bindings (the Discord half of the chat-app bindings
    # Telegram has: a bound channel IS an existing thread). Read-only empty
    # defaults here; every change REPLACES both maps (copy-on-write, never an
    # in-place mutation), so a lookup racing a refresh or a /bind always sees
    # one consistent pair.
    _channel_bindings: Mapping[int, ChannelBinding] = MappingProxyType({})
    _thread_channels: Mapping[str, int] = MappingProxyType({})
    # Bumped by every local /bind or /unbind, so a refresh whose read began
    # before one does not overwrite it with the older server view.
    _bindings_generation: int = 0
    # True once any refresh has succeeded (the cache reflects the server).
    _bindings_loaded: bool = False

    def __init__(
        self,
        api: NymeriaAPIClient,
        respond_mode: str = "mention",
    ):
        """
        Initialize the Discord bot.

        Args:
            api: NymeriaAPIClient for all backend operations.
            respond_mode: 'mention' (only @Nymeria in guilds) or 'all' (every message).
        """
        intents = discord.Intents.default()
        intents.message_content = True
        intents.guilds = True
        intents.dm_messages = True
        intents.guild_messages = True
        # Reaction events (guild + DM) for the emoji-reaction trigger.
        # Enabled unconditionally (intents cannot be flipped after login);
        # the DISCORD_REACTION_TRIGGER_ENABLED toggle gates the handler.
        intents.reactions = True

        super().__init__(command_prefix="!", intents=intents)

        self.api = api
        self.respond_mode = respond_mode
        # Opt-in default account for unlinked senders in allowlisted guilds
        # (DISCORD_DEFAULT_ACCOUNT + DISCORD_DEFAULT_ACCOUNT_GUILDS). Both
        # must be set; explicit platform links always win; DMs never fall
        # back. The allowlist is deliberately explicit: Discord apps are
        # Public Bot by default, so any guild could invite the bot.
        from ..config import get_settings

        _settings = get_settings()
        self._default_account: Optional[str] = (
            (_settings.discord_default_account or "").strip() or None
        )
        _raw_guilds = _settings.discord_default_account_guilds or ""
        # isdecimal, not isdigit: isdigit() accepts Unicode digits (e.g.
        # superscripts) that int() then refuses, crashing construction.
        self._default_account_guilds: set[int] = {
            int(part)
            for part in map(str.strip, _raw_guilds.split(","))
            if part.isdecimal()
        }
        # A half-configured fallback silently behaves like no fallback, so
        # make the misconfiguration visible instead of leaving senders on
        # link instructions with no clue why.
        if bool(self._default_account) != bool(self._default_account_guilds):
            logger.warning(
                "Discord default-account fallback is HALF-configured and "
                "therefore OFF: DISCORD_DEFAULT_ACCOUNT=%r, parsed guild "
                "allowlist=%s (both must be set; guild ids must be numeric)",
                self._default_account,
                sorted(self._default_account_guilds),
            )
        self._start_time = time.time()
        self._context_enabled: Dict[int, bool] = {}
        self._show_tool_calls: Dict[int, bool] = {}
        self._autonomous_state: Dict[str, Dict[str, Any]] = {}
        # record_id -> (message, view, monotonic deadline) for pending
        # hook-approval prompts, so the resolved event can edit the message.
        self._hook_approval_messages: Dict[str, tuple[Any, Any, float]] = {}
        # Same shape for pending fallback-consent prompts.
        self._fallback_prompt_messages: Dict[str, tuple[Any, Any, float]] = {}
        # Credential-request renders already made, so the copies of one
        # announcement (turn stream, direct bus, mirrored bus) post once.
        self._auth_prompt_seen = SeenEventCache(
            ttl_seconds=AUTH_PROMPT_SEEN_TTL_SECONDS
        )
        # (channel_id, message_id) of each labelled notification this bot
        # posted -> the thread it came from, so a reply routes there.
        self._notification_routes = NotificationReplyRoutes()
        self._user_resolver = UserResolver(self.api, "discord", logger=logger)
        self._health_task: Optional[asyncio.Task] = None
        # The ONE autonomous firehose listener (see _start_sse_listener).
        self._sse_task: Optional[asyncio.Task] = None
        # The ONE binding-cache refresh loop (see _start_bindings_refresh).
        self._bindings_task: Optional[asyncio.Task] = None
        # Short-lived tasks that outlive the handler that started them (a
        # dispatched turn's prompt drain), cancelled on close().
        self._background_tasks: set[asyncio.Task] = set()

    def _spawn_background_task(self, coro: Any) -> asyncio.Task:
        """Start a background task and keep a handle for graceful shutdown."""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def _cancel_background_tasks(self) -> None:
        current = asyncio.current_task()
        tasks = [
            task
            for task in self._background_tasks
            if task is not current and not task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._background_tasks.difference_update(tasks)

    async def close(self) -> None:
        await self._cancel_background_tasks()
        await super().close()

    async def _request_self_restart(self) -> None:
        """Gracefully stop this bot process so the supervisor restarts it."""
        try:
            await self.api.close()
        finally:
            await self.close()

    async def setup_hook(self) -> None:
        """Load Cog modules that register all slash commands."""
        from .discord_cogs import ALL_COGS

        for cog_cls in ALL_COGS:
            await self.add_cog(cog_cls(self))
        # Without this, an app-command failure (e.g. an embed over Discord's
        # limits, or a backend error) surfaces only Discord's generic
        # "The application did not respond" and a server-side traceback.
        self.tree.on_error = self._on_app_command_error

    async def _on_app_command_error(
        self, interaction: "discord.Interaction", error: Exception
    ) -> None:
        """Render app-command failures honestly instead of Discord's generic copy."""
        logger.error(
            "App command failed: %s",
            getattr(interaction.command, "name", "?"),
            exc_info=error,
        )
        try:
            message = "Command failed. Check the bot logs for details."
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not send app-command error notice: %s", e)

    async def on_guild_join(self, guild: "discord.Guild") -> None:
        """Sync slash commands to a guild joined after startup.

        ``on_ready`` syncs per-guild only, so without this a guild joined
        mid-run has no slash commands (not even /help) until a restart.
        """
        try:
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            logger.info("Slash commands synced to newly joined guild: %s", guild.name)
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not sync commands to joined guild %s: %s", guild, e)

    # =========================================================================
    # Channel <-> thread bindings
    # =========================================================================

    def thread_id_for_channel(self, guild_id: Optional[int], channel_id: int) -> str:
        """The thread a channel's messages and commands act on.

        A bound channel uses its bound thread; anything else keeps the native
        ``discord_<guild>_<channel>`` / ``discord_dm_<channel>`` id, so an
        unbound channel behaves exactly as before bindings existed.
        """
        binding = self._channel_bindings.get(int(channel_id))
        if binding is not None:
            return binding.thread_id
        return make_thread_id(guild_id, channel_id)

    def channel_for_thread(self, thread_id: str) -> Optional[int]:
        """Outbound: the channel an event for ``thread_id`` belongs in, or None.

        Native Discord ids carry their channel; any other thread reaches
        Discord only through a binding. Everything else belongs to another
        integration (or none) and is not ours to deliver.
        """
        if thread_id.startswith("discord_"):
            channel_id = parse_thread_id(thread_id).get("channel_id")
            try:
                return int(channel_id) if channel_id else None
            except ValueError:
                return None
        return self._thread_channels.get(thread_id)

    def _is_unbound_dm(self, message: "discord.Message") -> bool:
        """A DM with no thread bound to it: a ROUTER.

        Its messages each lead with ``@<thread>`` and go to that thread
        (``require_mention``); the DM's own ``discord_dm_<channel>`` thread
        is never run. Guild channels and bound DMs keep the ordinary flow,
        and so does every DM until the binding cache has loaded once: an
        empty cache would otherwise read a bound DM as a router and refuse it.
        """
        return (
            self._bindings_loaded
            and message.guild is None
            and int(message.channel.id) not in self._channel_bindings
        )

    async def _reply_route_mention(
        self, message: "discord.Message", *, unbound_dm: bool
    ) -> Optional[str]:
        """``@<thread>`` for the thread a replied-to notification came from,
        or None when the message is not such a reply.

        A reply to a notification this bot posted routes to its recorded
        sender thread. That record dies with the process, so in a router DM
        (where a bot message worth replying to is a notification) the
        replied message's first line, the label, stands in after a restart.
        In a bound chat an unrecorded bot message is an ordinary reply and
        is left alone.
        """
        reference = getattr(message, "reference", None)
        if reference is None or reference.message_id is None:
            return None
        replied_id = reference.message_id
        sender = self._notification_routes.sender_for((int(message.channel.id), replied_id))
        if sender:
            return f"@{sender}"
        if not unbound_dm:
            return None
        replied = reference.resolved
        if getattr(replied, "content", None) is None:
            # Not in the gateway payload (a deleted or uncached message).
            try:
                replied = await message.channel.fetch_message(replied_id)
            except Exception:  # noqa: BLE001 - then there is nothing to route by
                return None
        author_id = getattr(getattr(replied, "author", None), "id", None)
        if self.user is None or author_id != self.user.id:
            return None
        first_line = str(replied.content or "").split("\n", 1)[0].strip()
        if first_line.startswith("**") and first_line.endswith("**") and len(first_line) > 4:
            first_line = first_line[2:-2]
        # Undo the escape_markdown the label was rendered with.
        return mention_for_label_line(re.sub(r"\\(.)", r"\1", first_line))

    def bound_channel_refusal(
        self, channel_id: Optional[int], user_id: str
    ) -> Optional[str]:
        """Refusal copy when ``user_id`` may not use a bound channel, else None.

        A bound channel acts on one account's thread, so a sender resolved to
        any OTHER account (admins included: an admin's backend access would
        otherwise bypass the thread's ownership) is turned away rather than
        allowed to read or drive that thread.
        """
        if channel_id is None:
            return None
        binding = self._channel_bindings.get(int(channel_id))
        if binding is None or binding.user_id == user_id:
            return None
        return BOUND_CHANNEL_REFUSAL

    async def _interaction_thread_id(
        self, interaction: "discord.Interaction", user_id: str
    ) -> Optional[str]:
        """The thread an interaction acts on, or None after an ephemeral refusal."""
        if interaction.channel_id is None:
            return None
        refusal = self.bound_channel_refusal(interaction.channel_id, user_id)
        if refusal is not None:
            try:
                await self._send_interaction_text(interaction, refusal)
            except Exception as e:  # noqa: BLE001
                logger.warning("Could not send bound-channel refusal: %s", e)
            return None
        return self.thread_id_for_channel(interaction.guild_id, interaction.channel_id)

    def set_channel_binding(
        self, channel_id: int, binding: Optional[ChannelBinding]
    ) -> None:
        """Bind (or with None, unbind) a channel in the local cache, at once.

        Copy-on-write so readers never see a half-updated pair. A thread binds
        to at most one Discord channel (the API's unique constraint), so any
        other channel still mapped to the same thread is dropped too.
        """
        channel_id = int(channel_id)
        bindings = {
            cid: b
            for cid, b in self._channel_bindings.items()
            if cid != channel_id
            and (binding is None or b.thread_id != binding.thread_id)
        }
        if binding is not None:
            bindings[channel_id] = binding
        self._channel_bindings = MappingProxyType(bindings)
        self._thread_channels = MappingProxyType(
            {b.thread_id: cid for cid, b in bindings.items()}
        )
        self._bindings_generation += 1

    async def _refresh_bindings(self) -> bool:
        """Re-read every Discord binding from the API into the local cache.

        Returns True when the cache was replaced. A failed read keeps the
        current cache: losing every binding on a backend blip would silently
        re-route bound channels to fresh threads. A read that a local /bind or
        /unbind overtook is discarded (the next tick re-reads), so it cannot
        revert that change for a whole interval.
        """
        generation = self._bindings_generation
        try:
            entries = await self.api.list_chatapp_bindings(provider="discord")
        except Exception:  # noqa: BLE001
            logger.exception("Failed to refresh Discord channel bindings; keeping cache")
            return False
        if self._bindings_generation != generation:
            logger.debug("Discord binding refresh overtaken by a local change; skipped")
            return False
        bindings: Dict[int, ChannelBinding] = {}
        for entry in entries or []:
            thread_id = str(entry.get("thread_id") or "")
            user_id = str(entry.get("user_id") or "")
            try:
                channel_id = int(str(entry.get("platform_chat_id") or ""))
            except ValueError:
                continue
            if thread_id and user_id:
                bindings[channel_id] = ChannelBinding(thread_id, user_id)
        self._channel_bindings = MappingProxyType(bindings)
        self._thread_channels = MappingProxyType(
            {b.thread_id: cid for cid, b in bindings.items()}
        )
        self._bindings_loaded = True
        logger.debug("Discord channel bindings refreshed: %d", len(bindings))
        return True

    async def _bindings_refresh_loop(self) -> None:
        """Background task: re-read the binding cache every minute (sooner
        until the first read has succeeded)."""
        while not self.is_closed():
            try:
                await asyncio.sleep(
                    BINDING_REFRESH_INTERVAL_SECONDS
                    if self._bindings_loaded
                    else BINDING_RETRY_SECONDS
                )
                await self._refresh_bindings()
            except asyncio.CancelledError:
                return
            except Exception:  # noqa: BLE001
                logger.exception("Discord binding refresh tick failed")

    def _start_bindings_refresh(self) -> None:
        """Start the refresh loop unless one is already live (on_ready re-fires)."""
        if self._bindings_task is not None and not self._bindings_task.done():
            return
        self._bindings_task = self.loop.create_task(self._bindings_refresh_loop())

    # =========================================================================
    # Platform identity resolution
    # =========================================================================

    async def resolve_user_id(
        self, discord_user_id: int, *, guild_id: Optional[int]
    ) -> Optional[str]:
        """
        Resolve a Discord user id to the Nymeria account it's linked to.
        Returns ``None`` only for confirmed-unlinked Discord users; raises
        ``PlatformResolveUnavailableError`` (never cached) when the lookup
        itself failed, e.g. the backend rejected the bot's service token.
        Callers must render infra copy for that, not link instructions.

        When ``DISCORD_DEFAULT_ACCOUNT`` and ``DISCORD_DEFAULT_ACCOUNT_GUILDS``
        are both configured, an unlinked sender whose ``guild_id`` is in the
        allowlist resolves to the configured account instead of ``None``
        (stateless per-message fallback; no platform link is created).
        Explicit links always win because the linked lookup runs first, and
        DMs (``guild_id=None``) never fall back. A resolver outage still
        raises rather than falling back: a backend fault must not silently
        remap identities. ``guild_id`` is keyword-REQUIRED so a new call
        site must state its guild context and cannot silently opt out of
        the fallback.
        """
        user_id = await self._user_resolver.resolve(discord_user_id)
        if (
            user_id is None
            and self._default_account is not None
            and guild_id is not None
            and guild_id in self._default_account_guilds
        ):
            return self._default_account
        return user_id

    async def _send_resolver_unavailable(self, interaction: "discord.Interaction") -> None:
        """Shared infra copy for interactions when resolution itself failed.

        Handles both pre-defer and post-defer states like the funnel's
        ``_send`` does; the button views reuse this so they cannot drift from
        that handling.
        """
        try:
            if interaction.response.is_done():
                await interaction.followup.send(
                    RESOLVER_UNAVAILABLE_MESSAGE, ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    RESOLVER_UNAVAILABLE_MESSAGE, ephemeral=True
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not send resolver-unavailable notice: %s", e)

    async def _reject_unlinked(self, message: "discord.Message") -> None:
        """Reply to an unlinked Discord user with a polite rejection."""
        try:
            await message.channel.send(
                unlinked_sender_notice("discord", message.author.id, logger=logger)
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not send unlinked rejection: %s", e)

    async def _resolve_or_reject_interaction(
        self,
        interaction: "discord.Interaction",
        *,
        require_admin: bool = False,
    ) -> Optional[str]:
        """Resolve the slash-command caller's Nymeria user_id.

        Returns ``user_id`` on success. On failure (unlinked Discord user, or
        ``require_admin=True`` and caller isn't an admin) sends an ephemeral
        rejection through the interaction and returns ``None``. The caller
        should ``return`` immediately when this returns ``None``.

        Handles both pre-defer and post-defer states — if the interaction has
        already been responded to (e.g. ``defer(ephemeral=True)``), uses
        followup; otherwise responds directly.
        """
        async def _send(msg: str) -> None:
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(msg, ephemeral=True)
                else:
                    await interaction.response.send_message(msg, ephemeral=True)
            except Exception as e:  # noqa: BLE001
                logger.warning("Could not send rejection: %s", e)

        try:
            user_id = await self.resolve_user_id(
                interaction.user.id, guild_id=interaction.guild_id
            )
        except PlatformResolveUnavailableError:
            await self._send_resolver_unavailable(interaction)
            return None

        if user_id is None:
            await _send(
                unlinked_sender_notice("discord", interaction.user.id, logger=logger)
            )
            return None

        if require_admin:
            try:
                me = await self.api.get_me(act_as=user_id)
                if me.get("role") != "admin":
                    await _send("Admin only.")
                    return None
            except Exception as e:  # noqa: BLE001
                logger.warning("Admin check failed for %s: %s", user_id, e)
                await _send("Couldn't verify permissions; try again later.")
                return None

        return user_id

    async def _button_user_id(
        self, interaction: "discord.Interaction"
    ) -> Optional[str]:
        """Resolve a button clicker, or answer them ephemerally and return None.

        Shared by the approval, fallback-consent and revert views: unlinked
        clickers get the button notice, and in a bound channel a clicker on
        another account is refused like any other input there, so they cannot
        approve a tool call or swap the model on someone else's thread.
        """
        try:
            user_id = await self.resolve_user_id(
                interaction.user.id, guild_id=interaction.guild_id
            )
        except PlatformResolveUnavailableError:
            await self._send_resolver_unavailable(interaction)
            return None
        if user_id is None:
            await interaction.response.send_message(
                UNLINKED_BUTTON_NOTICE,
                ephemeral=True,
            )
            return None
        refusal = self.bound_channel_refusal(interaction.channel_id, user_id)
        if refusal is not None:
            await interaction.response.send_message(refusal, ephemeral=True)
            return None
        return user_id

    async def _send_interaction_text(
        self,
        interaction: "discord.Interaction",
        content: str,
        *,
        ephemeral: bool = True,
    ) -> None:
        """Send text through either the initial interaction response or followup."""
        if interaction.response.is_done():
            await interaction.followup.send(content, ephemeral=ephemeral)
        else:
            await interaction.response.send_message(content, ephemeral=ephemeral)

    async def _send_backend_command(
        self,
        interaction: "discord.Interaction",
        command: str,
        *,
        args: str = "",
        require_admin: bool = False,
        ephemeral: bool = True,
    ) -> Optional[dict]:
        """Execute a global backend slash command for a Discord interaction."""
        user_id = await self._resolve_or_reject_interaction(
            interaction,
            require_admin=require_admin,
        )
        if user_id is None:
            return None

        command_text = command if command.startswith("/") else f"/{command}"
        if args.strip():
            # Unstripped: a verbatim tail (a credential) is forwarded as typed.
            command_text = f"{command_text} {args}"
        thread_id = await self._interaction_thread_id(interaction, user_id)
        if thread_id is None:
            return None

        try:
            result = await self.api.execute_command(
                command_text,
                thread_id=thread_id,
                source="user",
                actor="user",
                surface="discord",
                user_id=user_id,
                # An ephemeral interaction is private wherever it happens:
                # only the sender sees the options they typed and the reply.
                chat_private=ephemeral or interaction.guild_id is None,
            )
        except httpx.HTTPStatusError as e:
            detail = str(e)
            if e.response is not None:
                try:
                    detail = str(e.response.json().get("detail", detail))
                except Exception:  # noqa: BLE001
                    detail = e.response.text or detail
            await self._send_interaction_text(
                interaction,
                f"Error: {detail}",
                ephemeral=ephemeral,
            )
            return None
        except Exception as e:  # noqa: BLE001
            # First token only: the arguments may be a secret.
            logger.error(
                "Discord backend command failed: %s",
                command_name(command_text),
                exc_info=True,
            )
            await self._send_interaction_text(
                interaction,
                f"Error: {e}",
                ephemeral=ephemeral,
            )
            return None

        markdown = str(result.get("markdown") or "").strip()
        if not markdown:
            markdown = "Done." if result.get("success", True) else "Command returned no output."

        for chunk in split_message(markdown):
            await self._send_interaction_text(
                interaction,
                chunk,
                ephemeral=ephemeral,
            )
        return result

    # =========================================================================
    # SSE handler for interactive chat (implements SSEEventHandler protocol)
    # =========================================================================

    class _InteractiveChatHandler:
        """SSE event handler for Discord interactive chat.

        Implements :class:`~triggers.sse_consumer.SSEEventHandler` and owns
        the per-stream buffer, progressive-edit, and typing state.
        """

        EDIT_INTERVAL = 1.5

        def __init__(
            self,
            bot: "NymeriaDiscordBot",
            channel: Any,
            first_send,
            thread_id: str = "",
            invoking_message: Optional[discord.Message] = None,
            delete_invocation: Any = None,
        ) -> None:
            self._bot = bot
            self._channel = channel
            self._first_send = first_send
            self._thread_id = thread_id
            self._invoking_message = invoking_message
            self._delete_invocation = delete_invocation

            self._text_buffer = ""
            self._current_msg: Optional[discord.Message] = None
            self._last_edit = 0.0
            self._first_sent = False
            self._tool_msgs: Dict[str, discord.Message] = {}
            self._reply_suppressed = False
            self._typing_sent_at = float("-inf")

        async def delete_invoking_message(self) -> bool:
            """Delete the user's message this stream answers.

            Raises when Discord refuses: deleting someone else's message
            needs Manage Messages in a server and is never possible in a DM.
            A slash interaction (`/ask`) leaves no user message: what shows
            the room that it was used is the bot's own pending response,
            which ``delete_invocation`` removes. False when there is neither.
            """
            if self._invoking_message is not None:
                await self._invoking_message.delete()
                return True
            if self._delete_invocation is not None:
                await self._delete_invocation()
                return True
            return False

        async def _send(self, content: str) -> discord.Message:
            if not self._first_sent:
                self._first_sent = True
                sent = await self._first_send(content)
            else:
                sent = await self._channel.send(content)
            typing_cleared_by_message(self)
            return sent

        async def flush_text(self, final: bool = False) -> None:
            if self._reply_suppressed:
                self._text_buffer = ""
                if final:
                    self._current_msg = None
                return
            if not self._text_buffer:
                if final:
                    self._current_msg = None
                return
            try:
                if self._current_msg is None:
                    self._current_msg = await self._send(self._text_buffer)
                    self._last_edit = time.monotonic()
                else:
                    await self._current_msg.edit(content=self._text_buffer)
                    self._last_edit = time.monotonic()
            except discord.HTTPException:
                try:
                    self._current_msg = await self._channel.send(self._text_buffer)
                    typing_cleared_by_message(self)
                    self._last_edit = time.monotonic()
                except Exception:
                    logger.warning("Failed to send fallback Discord message", exc_info=True)
            if final:
                self._text_buffer = ""
                self._current_msg = None

        async def _send_compaction_embed(
            self,
            summary: Any,
            messages_removed: int = 0,
            title: str = "Context compacted",
        ) -> None:
            summary_text = str(summary or "").strip()
            if len(summary_text) > 1000:
                summary_text = summary_text[:997].rstrip() + "..."
            embed = discord.Embed(color=discord.Color.dark_grey())
            embed.set_author(name=title)
            if messages_removed:
                embed.description = f"{messages_removed} messages summarized."
            if summary_text:
                embed.add_field(name="Summary", value=summary_text, inline=False)
            try:
                await self._channel.send(embed=embed)
                typing_cleared_by_message(self)
            except Exception as e:
                logger.warning("Failed to send compaction embed: %s", e)

        # -- SSEEventHandler callbacks ----------------------------------------

        async def on_thinking(self) -> None:
            await show_typing(self)

        async def on_response_chunk(self, content: str) -> None:
            if self._reply_suppressed:
                return
            self._text_buffer += content
            if len(self._text_buffer) > 1800:
                await self.flush_text(final=True)
            elif time.monotonic() - self._last_edit >= self.EDIT_INTERVAL:
                await self.flush_text()

        async def on_reply_suppressed(self) -> None:
            # The react tool asked to hide the reply: drop the pending buffer
            # and ignore any later response text. Text already flushed to the
            # channel stays (suppression is forward-looking).
            self._reply_suppressed = True
            self._text_buffer = ""

        async def on_compacting(self, message: str) -> None:
            await self._send(message)

        async def on_compacted(
            self,
            summary: str,
            messages_removed: int,
            title: str,
        ) -> None:
            await self._send_compaction_embed(summary, messages_removed, title)

        async def on_tool_call(
            self,
            name: str,
            args: Dict[str, Any],
            call_id: str,
            count: int,
        ) -> None:
            show_tools = self._bot._show_tool_calls.get(self._channel.id, False)
            if show_tools:
                await self.flush_text(final=True)
                args_str = _json.dumps(args, indent=2, ensure_ascii=False) if args else "—"
                if len(args_str) > 1000:
                    args_str = args_str[:997] + "..."
                embed = discord.Embed(
                    title=f"🔧 {name}",
                    description=f"```json\n{args_str}\n```" if args else None,
                    color=discord.Color.blue(),
                )
                try:
                    tool_msg = await self._channel.send(embed=embed)
                    self._tool_msgs[call_id] = tool_msg
                    typing_cleared_by_message(self)
                except Exception as e:
                    logger.warning(f"Failed to send tool call embed: {e}")
            await show_typing(self)

        async def on_tool_result(
            self,
            call_id: str,
            result: str,
            attachments: List[str],
        ) -> None:
            show_tools = self._bot._show_tool_calls.get(self._channel.id, False)
            if not show_tools:
                if self._text_buffer and "──────" not in self._text_buffer[-20:]:
                    self._text_buffer += "\n\n──────────────────────────────\n\n"
            else:
                tool_msg = self._tool_msgs.get(call_id)
                if tool_msg:
                    result_str = str(result)
                    if len(result_str) > 1000:
                        result_str = result_str[:997] + "..."
                    try:
                        old_embed = tool_msg.embeds[0] if tool_msg.embeds else discord.Embed()
                        old_embed.color = discord.Color.green()
                        old_embed.add_field(
                            name="Result",
                            value=f"```\n{result_str}\n```" if result_str else "*(empty)*",
                            inline=False,
                        )
                        await tool_msg.edit(embed=old_embed)
                    except Exception as e:
                        logger.warning(f"Failed to edit tool result: {e}")
            for attach_path in attachments:
                await self._send_workspace_attachment(attach_path)

        async def on_tool_reload(self, tools: List[str], ttl: str) -> None:
            names = ", ".join(tools) if tools else "tools"
            embed = discord.Embed(
                description=f"**{names}** ({ttl})",
                color=discord.Color.dark_grey(),
            )
            embed.set_author(name="⚙️ Tool Binding")
            try:
                await self._channel.send(embed=embed)
                typing_cleared_by_message(self)
            except Exception as e:
                logger.warning(f"Failed to send tool reload embed: {e}")

        async def _send_workspace_attachment(self, path: str) -> None:
            if await self._bot._send_workspace_attachment(self._channel, path):
                typing_cleared_by_message(self)

        async def on_workspace_artifact(self, path: str) -> None:
            await self._send_workspace_attachment(path)

        async def on_error(self, content: str) -> None:
            try:
                await self._send(f"Sorry, I encountered an error: {content}")
            except Exception:
                logger.warning("Failed to send error notification to Discord", exc_info=True)

        async def on_iteration_limit(self, content: str) -> None:
            try:
                await self._channel.send(f"⚠️ {content}")
                typing_cleared_by_message(self)
            except Exception:
                logger.warning("Failed to send iteration-limit warning to Discord", exc_info=True)

        async def on_turn_rewound(self, content: str) -> None:
            # A provider refusal was rewound server-side (backlog #105);
            # deliver the explanation (this chat surface has no composer to
            # restore the prompt to).
            try:
                await self._channel.send(content)
            except Exception:
                logger.warning("Failed to send turn-rewound notice to Discord", exc_info=True)

        async def on_auth_prompt(self, event: Dict[str, Any]) -> None:
            # Its own message, never the reply buffer: a credential request
            # must not be merged into the answer, nor dropped with it when
            # the react tool suppressed the reply.
            await self._bot._announce_auth_prompt(self._channel, event)

        async def on_dispatched(self, event: Dict[str, Any]) -> None:
            # The prompt went to another thread: the ack is this channel's
            # whole reply (the consumer renders nothing more of the stream).
            # Its own message, so a reply to it routes to that thread like a
            # reply to one of the thread's notifications.
            await self.flush_text(final=True)
            sent = await self._send(format_dispatched_ack(event))
            self._bot._notification_routes.remember(
                (int(self._channel.id), sent.id), dispatched_target_thread_id(event)
            )

        async def on_provider_fallback(self, event: Dict[str, Any]) -> None:
            # Applied model swap mid-turn: notice + Revert button.
            await self._bot._send_fallback_swap_notice(
                self._channel, self._thread_id, event
            )
            typing_cleared_by_message(self)

        async def on_fallback_hold_reclaimed(self, event: Dict[str, Any]) -> None:
            # Primary reclaim (#439): an offer carries Revert, an end does not.
            await self._bot._send_fallback_reclaim_notice(
                self._channel, self._thread_id, event
            )
            typing_cleared_by_message(self)

        async def on_done(self, tool_call_count: int) -> None:
            if self._reply_suppressed:
                await self.flush_text(final=True)
                return
            if tool_call_count and self._text_buffer:
                self._text_buffer += f"\n\n-# Tool calls: {tool_call_count}"
            elif tool_call_count and self._current_msg:
                try:
                    old_content = self._current_msg.content or ""
                    await self._current_msg.edit(
                        content=old_content + f"\n\n-# Tool calls: {tool_call_count}"
                    )
                except Exception:
                    logger.debug("Failed to edit Discord message with tool-call footer")
            await self.flush_text(final=True)

        async def on_stream_end(self, tool_call_count: int) -> None:
            if self._reply_suppressed:
                return
            if self._text_buffer:
                if tool_call_count:
                    self._text_buffer += f"\n\n-# Tool calls: {tool_call_count}"
                await self.flush_text(final=True)

    # =========================================================================
    # Streaming chat dispatcher
    # =========================================================================

    async def _stream_to_channel(
        self,
        channel: Any,
        first_send,  # Callable[[str], Awaitable[discord.Message]]
        message: str,
        thread_id: str,
        user_id: str,
        attachments: Optional[List[Dict[str, Any]]] = None,
        platform_origin: Optional[Dict[str, Any]] = None,
        is_self_invoke: bool = False,
        trigger_override: Optional[str] = None,
        source: Optional[str] = None,
        source_label: Optional[str] = None,
        publish_autonomous_events: Optional[bool] = None,
        invoking_message: Optional[discord.Message] = None,
        delete_invocation: Any = None,
        require_mention: bool = False,
    ) -> None:
        """Stream SSE chat events to a Discord channel as multiple messages.

        ``platform_origin`` stamps the turn's originating Discord message for
        the ``react`` tool; the self-invoke kwargs are set by the reaction
        trigger (`on_raw_reaction_add`), which dispatches its synthetic prompt
        through this same path with ``publish_autonomous_events=False`` so the
        interactive stream rendered here is the turn's only delivery.

        ``invoking_message`` is the user's typed message when there is one:
        the backend refuses a message that is really a command carrying a
        secret (``/auth set ...`` typed as text; slash commands are a
        separate Discord feature), and the bot then deletes it if it may.

        ``require_mention`` (a router DM, ``_is_unbound_dm``) has the backend
        refuse a message whose leading ``@thread`` resolves to nothing
        instead of running it on the DM's own thread. A dispatched prompt's
        stream is handed to a background task after the ack (``spawn_task``)
        so the target turn's credential and approval prompts still reach
        this channel while nothing waits on its turn.
        """
        router_kwargs = {"require_mention": True} if require_mention else {}
        handler = self._InteractiveChatHandler(
            self,
            channel,
            first_send,
            thread_id,
            invoking_message=invoking_message,
            delete_invocation=delete_invocation,
        )
        try:
            # Dropped-turn recovery (#88): a mid-turn connection drop
            # re-attaches and delivers the tail instead of raising into the
            # sync fallback below, which would re-POST the prompt and run
            # the turn a SECOND time. A request the server never answered
            # (no stream event) still raises into that fallback; so does a
            # self-invoke turn that fails mid-turn (no wire turn identity),
            # which the except below therefore guards against re-posting.
            # A drop after the prompt was queued behind a running turn, or
            # after the turn's terminal event, ends in the consumer (#663).
            await consume_chat_stream_with_recovery(
                self.api,
                handler,
                message=message,
                thread_id=thread_id,
                user_id=user_id,
                chat_kwargs=dict(
                    is_self_invoke=is_self_invoke,
                    trigger_override=trigger_override,
                    attachments=attachments,
                    force_unsupported_attachments=bool(attachments),
                    source=source,
                    source_label=source_label,
                    publish_autonomous_events=publish_autonomous_events,
                    platform_origin=platform_origin,
                    **router_kwargs,
                ),
                spawn_task=self._spawn_background_task,
            )
        except Exception as e:
            if is_self_invoke:
                # Self-invoke turns (reaction triggers) get no wire
                # turn_started, so a mid-turn drop raises here WITHOUT the
                # consumer having owned it; a sync re-POST would run the
                # turn a second time, as a user turn. Log and stop.
                logger.error(
                    f"Self-invoke stream failed; not re-posting (the turn "
                    f"may still finish server-side): {e}",
                    exc_info=True,
                )
                return
            logger.error(f"Streaming failed, falling back to sync: {e}", exc_info=True)
            try:
                data = await self.api.chat(
                    message,
                    thread_id,
                    user_id,
                    attachments=attachments,
                    force_unsupported_attachments=bool(attachments),
                    trigger_override=trigger_override,
                    platform_origin=platform_origin,
                    **router_kwargs,
                )
                if data.get("suppress_reply"):
                    # The turn's react call hid the reply; the reaction was
                    # delivered via the reaction_request event.
                    return
                response = data.get("response", "")
                if data.get("sensitive_input"):
                    response = await scrub_sensitive_message(
                        response, handler.delete_invoking_message, logger=logger
                    )
                tc = data.get("tool_call_count", 0)
                if tc:
                    response += f"\n\n-# Tool calls: {tc}"
                chunks = split_message(response)
                for chunk in chunks:
                    if not handler._first_sent:
                        handler._first_sent = True
                        await first_send(chunk)
                    else:
                        await channel.send(chunk)
                await self._send_latest_history_artifacts(channel, thread_id)
            except Exception as e2:
                logger.error(f"Sync fallback also failed: {e2}", exc_info=True)
                try:
                    if not handler._first_sent:
                        handler._first_sent = True
                        await first_send(f"Sorry, I encountered an error: {e2}")
                    else:
                        await channel.send(f"Sorry, I encountered an error: {e2}")
                except Exception:
                    logger.warning("Failed to send last-resort error notification to Discord", exc_info=True)

    async def _send_workspace_attachment(self, channel: Any, file_path: str) -> bool:
        """Download a workspace file from the API and upload it to Discord."""
        result = await self.api.download_workspace_file(file_path)
        if result is None:
            return False

        raw_bytes, filename, _content_type = result
        buf = io.BytesIO(raw_bytes)
        buf.name = filename

        try:
            await channel.send(
                content=f"Generated file: `{filename}`",
                file=discord.File(buf, filename=filename),
            )
            return True
        except Exception as e:
            logger.warning("Failed to send Discord workspace attachment %s: %s", file_path, e)
            return False

    async def _send_latest_history_artifacts(self, channel: Any, thread_id: str) -> None:
        """Send artifact attachments from the latest assistant turn after sync fallback."""
        try:
            history = await self.api.get_history(thread_id)
        except Exception as e:
            logger.warning("Failed to load history for artifact fallback on %s: %s", thread_id, e)
            return

        messages = history.get("messages", [])
        if not isinstance(messages, list):
            return

        for message in reversed(messages):
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue

            tool_calls = message.get("tool_calls") or []
            sent_paths: set[str] = set()

            if isinstance(tool_calls, list):
                for tool_call in tool_calls:
                    if not isinstance(tool_call, dict):
                        continue

                    artifacts = tool_call.get("artifacts") or []
                    if isinstance(artifacts, list):
                        for artifact in artifacts:
                            if not isinstance(artifact, dict):
                                continue
                            path = artifact.get("path")
                            if isinstance(path, str) and path and path not in sent_paths:
                                if await self._send_workspace_attachment(channel, path):
                                    sent_paths.add(path)

                    result = tool_call.get("result", "")
                    for path in parse_attach_paths(result):
                        if path not in sent_paths and await self._send_workspace_attachment(channel, path):
                            sent_paths.add(path)
            break


    async def on_ready(self) -> None:
        """Called when the bot is connected and ready."""
        assert self.user is not None, "Bot user must be set after login"
        logger.info(f"Discord bot ready as {self.user} (ID: {self.user.id})")
        print(f"\nDiscord bot ready as {self.user}")
        print(f"  Bot ID: {self.user.id}")
        print(f"  Guilds: {len(self.guilds)}")
        print(f"  Respond mode: {self.respond_mode}")
        if self._default_account is not None and self._default_account_guilds:
            guilds_str = ", ".join(str(g) for g in sorted(self._default_account_guilds))
            print(
                f"  Default account for unlinked senders: {self._default_account} "
                f"(guilds: {guilds_str})"
            )
            logger.info(
                "Unlinked Discord senders in guilds [%s] resolve to account %s",
                guilds_str,
                self._default_account,
            )
        print(f"  API: {self.api.base_url}")
        for guild in self.guilds:
            print(f"  - {guild.name} (ID: {guild.id})")

        self._start_health_heartbeat()
        # Bindings before the listener and the command sync: a bound channel's
        # first message or event must not land on its native thread, and a
        # Discord error in the sync aborts on_ready.
        await self._refresh_bindings()
        self._start_bindings_refresh()
        # Before the command sync: a Discord error there aborts on_ready, and
        # autonomous delivery must not depend on slash-command registration.
        self._start_sse_listener()

        # Sync per-guild only (instant updates, no duplicates).
        assert self.application_id is not None, "application_id must be set after login"
        await self.http.bulk_upsert_global_commands(self.application_id, payload=[])
        logger.info("Global commands cleared from Discord")
        for guild in self.guilds:
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            logger.info(f"Slash commands synced to guild: {guild.name}")

    def _start_health_heartbeat(self) -> None:
        if self._health_task is not None and not self._health_task.done():
            return
        self._health_task = self.loop.create_task(self._health_heartbeat_loop())

    def _start_sse_listener(self) -> None:
        """Start the autonomous firehose listener unless one is already live.

        discord.py re-fires ``on_ready`` whenever a gateway reconnect cannot
        RESUME, and the listener outlives the gateway session. Spawning one
        per ``on_ready`` stacked a live ``/autonomous/stream`` subscriber per
        re-identify, and every subscriber delivers its own copy of each
        event: on the mates instance eight listeners posted one TODO result
        eight times (2026-10-09). A listener that has ended is replaced at
        the next ``on_ready``. In practice it ends only on ``close()``: the
        consumer survives every error and reconnects on its own, including
        out of a silent half-open stream (``FIREHOSE_READ_TIMEOUT_SECONDS``),
        which is what makes trusting a live task safe.
        """
        if self._sse_task is not None and not self._sse_task.done():
            logger.info(
                "Discord session re-established; autonomous event listener "
                "already running, not starting another"
            )
            return
        print(f"  Event source: API SSE ({self.api.base_url}/autonomous/stream)")
        self._sse_task = self.loop.create_task(self._api_sse_listener())

    async def _health_heartbeat_loop(self) -> None:
        """Publish health only while Discord and the Nymeria API are usable."""
        while not self.is_closed():
            try:
                api_ok = await self.api.health()
                client_connected = self.is_ready() and not self.is_closed()
                latency = getattr(self, "latency", None)
                write_service_heartbeat(
                    "discord-bot",
                    status="ok" if api_ok and client_connected else "unhealthy",
                    details={
                        "api_ok": api_ok,
                        "client_connected": client_connected,
                        "guild_count": len(self.guilds),
                        "latency_ms": round(latency * 1000, 2)
                        if isinstance(latency, (int, float))
                        else None,
                    },
                )
            except Exception:
                logger.warning("Discord health heartbeat failed", exc_info=True)
            await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)

    async def on_message(self, message: discord.Message) -> None:
        """Handle incoming messages."""
        if message.author == self.user or message.author.bot:
            return

        is_dm = message.guild is None
        content = message.content

        if is_dm or self.respond_mode == "all":
            pass
        elif not self.user or self.user not in message.mentions:
            return

        # Strip the bot's own mention in EVERY mode, not just the one where
        # it is the trigger: the raw <@id> token means nothing to the agent,
        # and while it leads the text it hides the first token of a backend
        # command from is_backend_command below (and from the chat route).
        if self.user:
            content = re.sub(rf"<@!?{self.user.id}>\s*", "", content).strip()

        attachments, attach_errors = await self._collect_attachments(message)

        for err in attach_errors:
            try:
                await message.channel.send(err)
            except Exception:
                logger.warning("Failed to send attachment error to Discord", exc_info=True)

        if not content.strip() and not attachments:
            return

        if not content.strip() and attachments:
            content = "[attachment]" if len(attachments) == 1 else "[attachments]"

        guild_id = message.guild.id if message.guild else None
        try:
            user_id = await self.resolve_user_id(message.author.id, guild_id=guild_id)
        except PlatformResolveUnavailableError:
            try:
                await message.channel.send(RESOLVER_UNAVAILABLE_MESSAGE)
            except Exception as e:  # noqa: BLE001
                logger.warning("Could not send backend-unavailable notice: %s", e)
            return
        if user_id is None:
            await self._reject_unlinked(message)
            return
        refusal = self.bound_channel_refusal(message.channel.id, user_id)
        if refusal is not None:
            try:
                await message.channel.send(refusal)
            except Exception as e:  # noqa: BLE001
                logger.warning("Could not send bound-channel refusal: %s", e)
            return
        thread_id = self.thread_id_for_channel(guild_id, message.channel.id)

        unbound_dm = self._is_unbound_dm(message)
        route = await self._reply_route_mention(message, unbound_dm=unbound_dm)
        if route is not None:
            content = prefix_reply_with_mention(content, route)
        if (
            unbound_dm
            and not starts_with_mention(content)
            and not has_command_line(content)
        ):
            # A router DM runs no thread of its own: say how to address one
            # instead of running the message nowhere. Text carrying a slash
            # command still reaches the backend: a leading one takes the
            # relay below, any other line (``/auth set <key>`` under a
            # sentence) the chat route, whose secret refusal comes first.
            try:
                await message.channel.send(unbound_private_chat_notice("/bind or /switch"))
            except Exception as e:  # noqa: BLE001
                logger.warning("Could not send router notice: %s", e)
            return

        if is_private_channel(message.channel) and is_backend_command(content):
            # A DM has no slash-command picker (commands are registered per
            # server), so a command typed there is relayed as one, as on the
            # other chat platforms; one that runs through the chat pipeline
            # falls through to it. No delete callback: Discord never lets a
            # bot delete the other person's message in a DM.
            async def send_result(text: str) -> None:
                for chunk in split_message(text):
                    await message.channel.send(chunk)

            if await forward_backend_command(
                self.api,
                content,
                thread_id=thread_id,
                user_id=user_id,
                surface="discord",
                chat_private=True,
                send=send_result,
                logger=logger,
            ):
                return

        # Fetch recent channel messages as context (if enabled). Skipped for
        # backend commands and DM thread mentions: the composer discards it
        # there, so fetching is a wasted history call.
        context = ""
        if (
            not is_backend_command(content)
            and not (is_dm and starts_with_mention(content))
            and self._context_enabled.get(message.channel.id, True)
        ):
            bot_id = self.user.id if self.user else None
            context = await fetch_channel_context(
                message.channel, before=message, bot_user_id=bot_id
            )
        content_with_context = compose_incoming_prompt(
            content,
            sender_name=sender_display_name(message.author),
            context=context,
            is_dm=is_dm,
        )

        await self._stream_to_channel(
            channel=message.channel,
            first_send=lambda content: message.channel.send(content),
            message=content_with_context,
            thread_id=thread_id,
            user_id=user_id,
            attachments=attachments or None,
            platform_origin={
                "platform": "discord",
                "channel_id": str(message.channel.id),
                "message_id": str(message.id),
                "kind": "message",
            },
            invoking_message=message,
            require_mention=unbound_dm,
        )

    # =========================================================================
    # Emoji-reaction trigger (inbound half of backlog #45)
    # =========================================================================

    @staticmethod
    def _reaction_emoji_text(emoji: Any) -> str:
        """Render a reaction emoji for the synthetic prompt and the wire.

        Unicode emojis pass through; custom guild emojis render as ``:name:``
        (their id is meaningless to the model).
        """
        try:
            if getattr(emoji, "id", None):
                name = getattr(emoji, "name", None) or "custom"
                return f":{name}:"
            return str(emoji)
        except Exception:  # noqa: BLE001 - never fail the handler on rendering
            return "an emoji"

    @staticmethod
    def _reaction_excerpt(text: str, limit: int = 200) -> str:
        """Whitespace-collapsed excerpt of the reacted-to message."""
        collapsed = " ".join(str(text or "").split())
        if len(collapsed) > limit:
            collapsed = collapsed[: limit - 3].rstrip() + "..."
        return collapsed

    async def on_raw_reaction_add(self, payload: Any) -> None:
        """Fire an agent turn when a user reacts to one of the bot's messages.

        Mirrors the Hermes Feishu pattern: drop bot-origin reactions (the loop
        guard), gate to reactions on the BOT'S OWN messages, then route a
        synthetic prompt through the same guarded chat path a real message
        uses. Any emoji fires; gated by DISCORD_REACTION_TRIGGER_ENABLED
        (default off).
        """
        from ..config import get_settings
        from ..core.bot_reactions import debounce_reaction_fire

        try:
            if not get_settings().discord_reaction_trigger_enabled:
                return
        except Exception:  # noqa: BLE001 - settings failure means stay off
            return

        # Loop guard: ignore our own reactions and other guild bots. (DM
        # payloads carry no member; foreign bots there are unlinked and drop
        # at the resolve step below.)
        if self.user is None or payload.user_id == self.user.id:
            return
        member = getattr(payload, "member", None)
        if member is not None and getattr(member, "bot", False):
            return

        # Cheap own-message pre-gate: the raw payload carries the reacted
        # message's author id on REACTION_ADD, so with the toggle on, a
        # reaction to someone else's message costs no message fetch. The
        # authoritative gate below (on the fetched message) stays as the
        # backstop for payloads without the field.
        author_id = getattr(payload, "message_author_id", None)
        if author_id is not None and author_id != self.user.id:
            return

        emoji_text = self._reaction_emoji_text(payload.emoji)

        # Short-TTL dedupe: emoji toggling or gateway replays must not fire
        # repeated full agent turns for the same (message, reactor, emoji).
        if debounce_reaction_fire(
            platform="discord",
            channel_id=str(payload.channel_id),
            message_id=str(payload.message_id),
            reactor_id=str(payload.user_id),
            emoji=emoji_text,
        ):
            return

        try:
            user_id = await self.resolve_user_id(
                payload.user_id, guild_id=payload.guild_id
            )
        except PlatformResolveUnavailableError:
            # A reaction is a one-tap gesture; no reply spam on infra faults
            # either (the resolver already logged at ERROR).
            logger.debug(
                "Reaction trigger: resolution unavailable for Discord user %s",
                payload.user_id,
            )
            return
        if user_id is None:
            # A reaction is a one-tap gesture; replying with link-your-account
            # onboarding would let anyone spam the channel by tapping emojis.
            logger.debug(
                "Reaction trigger: unlinked Discord user %s ignored", payload.user_id
            )
            return
        if self.bound_channel_refusal(payload.channel_id, user_id) is not None:
            # Same one-tap reasoning: no refusal reply, just no turn.
            logger.debug(
                "Reaction trigger: Discord user %s is not the bound thread's account",
                payload.user_id,
            )
            return

        try:
            channel = self.get_channel(payload.channel_id)
            if channel is None:
                channel = await self.fetch_channel(payload.channel_id)
            if channel is None or not hasattr(channel, "fetch_message"):
                return
            reacted_message = await channel.fetch_message(payload.message_id)
        except Exception as e:  # noqa: BLE001 - deleted message, missing perms
            logger.debug("Reaction trigger: could not fetch message: %s", e)
            return

        # Scope: only reactions on the bot's own messages fire (Hermes gate;
        # authoritative form of the payload pre-gate above).
        if reacted_message.author.id != self.user.id:
            return
        reactor = member.display_name if member is not None else None
        if not reactor:
            user_obj = self.get_user(payload.user_id)
            reactor = getattr(user_obj, "display_name", None) or "The user"
        excerpt = self._reaction_excerpt(reacted_message.content)
        if excerpt:
            prompt = (
                f"[Reaction] {reactor} reacted with {emoji_text} to your "
                f'message: "{excerpt}"'
            )
        else:
            prompt = (
                f"[Reaction] {reactor} reacted with {emoji_text} to one of "
                "your messages."
            )

        thread_id = self.thread_id_for_channel(payload.guild_id, payload.channel_id)
        logger.info(
            "Reaction trigger: %s on message %s -> thread %s",
            emoji_text,
            payload.message_id,
            thread_id,
        )
        await self._stream_to_channel(
            channel=channel,
            first_send=lambda content: channel.send(content),
            message=prompt,
            thread_id=thread_id,
            user_id=user_id,
            is_self_invoke=True,
            trigger_override="reaction",
            source="trigger",
            source_label=f"reaction {emoji_text}",
            publish_autonomous_events=False,
            platform_origin={
                "platform": "discord",
                "channel_id": str(payload.channel_id),
                "message_id": str(payload.message_id),
                "kind": "reaction",
            },
        )

    async def _collect_attachments(
        self, message: discord.Message
    ) -> "tuple[List[Dict[str, Any]], List[str]]":
        """Download and validate Discord message attachments.

        Returns ``(attachments, errors)``. Mirrors the desktop frontend's
        MIME / size constraints via ``attachment_helpers``. Oversized or
        unsupported files are skipped with a short user-facing error
        instead of failing the whole message.
        """
        attachments: List[Dict[str, Any]] = []
        errors: List[str] = []

        for att in message.attachments:
            ok, size_err = attachment_helpers.size_within_limit(
                att.size, att.content_type, att.filename
            )
            if not ok and size_err:
                errors.append(size_err)
                continue
            try:
                raw = await att.read()
            except Exception as e:
                logger.warning(f"Failed to download Discord attachment {att.filename}: {e}")
                errors.append(f"Couldn't download {att.filename}. Try resending.")
                continue
            built, err = attachment_helpers.build_attachment(
                raw, att.content_type, att.filename
            )
            if built:
                attachments.append(built)
            elif err:
                errors.append(err)

        return attachment_helpers.finalize_attachments(attachments, errors)

    async def _api_sse_listener(self) -> None:
        """
        Background task that connects to the API's /autonomous/stream SSE
        endpoint to receive task completion events.
        """
        # Subscribe to the firehose — every user's autonomous events reach
        # this listener and we route them to Discord channels by decoding
        # the event's thread_id prefix (`discord_<guild>_<channel>`). Works
        # because the service token is admin-role; non-admin tokens can't
        # request the wildcard and get HTTP 403. The reconnect/parse loop is
        # shared with the other bots via consume_autonomous_firehose; passing
        # self.is_closed preserves the close-aware exit and trailing-sleep guard.
        await consume_autonomous_firehose(
            api=self.api,
            on_event=self._handle_sse_event,
            log_label="API",
            logger=logger,
            should_stop=self.is_closed,
        )

    # =========================================================================
    # SSE handler for autonomous stream (implements SSEEventHandler protocol)
    # =========================================================================

    class _AutonomousSSEHandler:
        """SSE event handler for Discord autonomous task delivery.

        Implements :class:`~triggers.sse_consumer.SSEEventHandler` and owns
        per-thread buffer state, progressive editing, and artifact dedup.
        """

        EDIT_INTERVAL = 1.5

        def __init__(
            self,
            bot: "NymeriaDiscordBot",
            channel: Any,
            channel_id: int,
            thread_id: str = "",
        ) -> None:
            self._bot = bot
            self._channel = channel
            self._channel_id = channel_id
            self._thread_id = thread_id

            self._text_buffer = ""
            self._current_msg: Optional[discord.Message] = None
            self._last_edit = 0.0
            self._tool_msgs: Dict[str, discord.Message] = {}
            self._tool_count = 0
            self._response_seen = False
            self._sent_artifacts: set = set()
            self._reply_suppressed = False
            self._typing_sent_at = float("-inf")
            # Delivery accounting (#247): content-bearing sends only (text
            # flushes plus the completion error bubble), so the outcome
            # reflects whether the turn's OUTPUT reached the channel.
            self._sends_attempted = 0
            self._sends_ok = 0
            self._first_send_error: Optional[str] = None
            # Set by on_error: the turn itself errored, so the completion
            # must not ALSO file a delivery report (the occurrence already
            # joined the #154 execution accounting). Covers the attach
            # path, which has no completed event to read `error` from.
            self._error_seen = False

        async def _send_text(self, content: str) -> Optional[discord.Message]:
            last_msg = None
            for chunk in split_message(content):
                last_msg = await self._channel.send(chunk)
                typing_cleared_by_message(self)
            return last_msg

        async def send_accounted(self, content: str) -> Optional[discord.Message]:
            """``_send_text`` that feeds the delivery accounting (#247).

            Raises like ``_send_text`` so call sites keep their handling.
            """
            self._sends_attempted += 1
            try:
                msg = await self._send_text(content)
            except Exception as e:
                if self._first_send_error is None:
                    self._first_send_error = describe_discord_send_error(e)
                raise
            self._sends_ok += 1
            return msg

        async def flush_text(self, final: bool = False) -> None:
            if self._reply_suppressed:
                self._text_buffer = ""
                if final:
                    self._current_msg = None
                return
            if not self._text_buffer:
                if final:
                    self._current_msg = None
                return
            self._sends_attempted += 1
            try:
                if len(self._text_buffer) > 2000:
                    self._current_msg = await self._send_text(self._text_buffer)
                elif self._current_msg is None:
                    self._current_msg = await self._channel.send(self._text_buffer)
                    typing_cleared_by_message(self)
                else:
                    await self._current_msg.edit(content=self._text_buffer)
                self._last_edit = time.monotonic()
                self._sends_ok += 1
            except discord.HTTPException:
                try:
                    self._current_msg = await self._send_text(self._text_buffer)
                    self._last_edit = time.monotonic()
                    self._sends_ok += 1
                except Exception as e:
                    # Swallowed (delivery must not kill the event loop) but
                    # counted (#247), so the completion line stays honest.
                    if self._first_send_error is None:
                        self._first_send_error = describe_discord_send_error(e)
                    logger.warning("Failed to send fallback autonomous Discord message", exc_info=True)
            except Exception as e:
                if self._first_send_error is None:
                    self._first_send_error = describe_discord_send_error(e)
                raise
            if final:
                self._text_buffer = ""
                self._current_msg = None

        async def _send_compaction_embed(
            self,
            summary: Any,
            messages_removed: int = 0,
            title: str = "Context compacted",
        ) -> None:
            summary_text = str(summary or "").strip()
            if len(summary_text) > 1000:
                summary_text = summary_text[:997].rstrip() + "..."
            embed = discord.Embed(color=discord.Color.dark_grey())
            embed.set_author(name=title)
            if messages_removed:
                embed.description = f"{messages_removed} messages summarized."
            if summary_text:
                embed.add_field(name="Summary", value=summary_text, inline=False)
            await self._channel.send(embed=embed)
            typing_cleared_by_message(self)

        async def _send_workspace_attachment_once(self, path: str) -> None:
            if not path or path in self._sent_artifacts:
                return
            if await self._bot._send_workspace_attachment(self._channel, path):
                self._sent_artifacts.add(path)
                typing_cleared_by_message(self)

        # -- SSEEventHandler callbacks ----------------------------------------

        async def on_thinking(self) -> None:
            await show_typing(self, "autonomous typing indicator")

        async def on_response_chunk(self, content: str) -> None:
            self._response_seen = True
            if self._reply_suppressed:
                return
            self._text_buffer += content
            if len(self._text_buffer) > 1800:
                await self.flush_text(final=True)
            elif time.monotonic() - self._last_edit >= self.EDIT_INTERVAL:
                await self.flush_text()

        async def on_reply_suppressed(self) -> None:
            self._reply_suppressed = True
            self._text_buffer = ""

        async def on_compacting(self, message: str) -> None:
            await self._send_text(message)

        async def on_compacted(
            self,
            summary: str,
            messages_removed: int,
            title: str,
        ) -> None:
            await self._send_compaction_embed(summary, messages_removed, title)

        async def on_tool_call(
            self,
            name: str,
            args: Dict[str, Any],
            call_id: str,
            count: int,
        ) -> None:
            self._tool_count = count
            show_tools = self._bot._show_tool_calls.get(self._channel_id, False)
            if show_tools:
                await self.flush_text(final=True)
                args_str = _json.dumps(args, indent=2, ensure_ascii=False) if args else ""
                if len(args_str) > 1000:
                    args_str = args_str[:997] + "..."
                embed = discord.Embed(
                    title=f"🔧 {name}",
                    description=f"```json\n{args_str}\n```" if args_str else None,
                    color=discord.Color.blue(),
                )
                tool_msg = await self._channel.send(embed=embed)
                self._tool_msgs[call_id] = tool_msg
                typing_cleared_by_message(self)
            await show_typing(self, "autonomous typing indicator")

        async def on_tool_result(
            self,
            call_id: str,
            result: str,
            attachments: List[str],
        ) -> None:
            show_tools = self._bot._show_tool_calls.get(self._channel_id, False)
            if not show_tools:
                if self._text_buffer and "──────" not in self._text_buffer[-20:]:
                    self._text_buffer += "\n\n──────────────────────────────\n\n"
            else:
                tool_msg = self._tool_msgs.get(call_id)
                if tool_msg:
                    result_str = str(result)
                    if len(result_str) > 1000:
                        result_str = result_str[:997] + "..."
                    try:
                        old_embed = tool_msg.embeds[0] if tool_msg.embeds else discord.Embed()
                        old_embed.color = discord.Color.green()
                        old_embed.add_field(
                            name="Result",
                            value=f"```\n{result_str}\n```" if result_str else "*(empty)*",
                            inline=False,
                        )
                        await tool_msg.edit(embed=old_embed)
                    except Exception as e:
                        logger.warning(f"Failed to edit autonomous tool result: {e}")
            for attach_path in attachments:
                await self._send_workspace_attachment_once(attach_path)

        async def on_tool_reload(self, tools: List[str], ttl: str) -> None:
            names = ", ".join(str(tool) for tool in tools) if tools else "tools"
            embed = discord.Embed(
                description=f"**{names}**{f' ({ttl})' if ttl else ''}",
                color=discord.Color.dark_grey(),
            )
            embed.set_author(name="Tool Binding")
            await self._channel.send(embed=embed)
            typing_cleared_by_message(self)

        async def on_workspace_artifact(self, path: str) -> None:
            await self._send_workspace_attachment_once(path)

        async def on_error(self, content: str) -> None:
            self._error_seen = True
            await self._send_text(f"Sorry, I encountered an error: {content}")

        async def on_iteration_limit(self, content: str) -> None:
            await self._channel.send(f"⚠️ {content}")
            typing_cleared_by_message(self)

        async def on_turn_rewound(self, content: str) -> None:
            await self._channel.send(content)

        async def on_auth_prompt(self, event: Dict[str, Any]) -> None:
            await self._bot._announce_auth_prompt(self._channel, event, handler=self)

        async def on_provider_fallback(self, event: Dict[str, Any]) -> None:
            # Applied model swap on an autonomous/attached turn: notice +
            # Revert button. Bus copies carry thread_id; fall back to the
            # handler's bound thread when a payload lacks it.
            thread_id = str(event.get("thread_id") or self._thread_id or "")
            await self._bot._send_fallback_swap_notice(
                self._channel, thread_id, event
            )
            typing_cleared_by_message(self)

        async def on_fallback_hold_reclaimed(self, event: Dict[str, Any]) -> None:
            # Primary reclaim on an autonomous/attached turn (#439).
            thread_id = str(event.get("thread_id") or self._thread_id or "")
            await self._bot._send_fallback_reclaim_notice(
                self._channel, thread_id, event
            )
            typing_cleared_by_message(self)

        async def on_done(self, tool_call_count: int) -> None:
            pass  # autonomous uses task_completed, not done

        async def on_stream_end(self, tool_call_count: int) -> None:
            pass  # autonomous stream is event-by-event, not consumed as stream

    async def _announce_auth_prompt(
        self,
        channel: Any,
        event: Dict[str, Any],
        *,
        handler: Optional["NymeriaDiscordBot._AutonomousSSEHandler"] = None,
    ) -> None:
        """Post a credential request to a channel, once per announcement.

        Every copy of an ``auth_prompt`` lands here (the interactive stream,
        the turn attach, the bus), so one delivers and the rest are dropped;
        a copy whose send fails leaves the announcement for the next. Outside
        a DM the render withholds the link or code. With ``handler`` (an
        autonomous turn in flight) the send joins that turn's delivery
        accounting (#247).
        """
        key = auth_prompt_dedupe_key(channel.id, event)
        if key is None:
            return
        private = is_private_channel(channel)
        # Slash commands exist only in servers (synced per guild), where
        # their replies are ephemeral; a DM has none.
        text = format_auth_prompt_message(
            event, private=private, ephemeral_commands=not private
        )

        async def _send() -> None:
            if handler is not None:
                await handler.send_accounted(text)
            else:
                for chunk in split_message(text):
                    await channel.send(chunk)

        try:
            await self._auth_prompt_seen.send_once(key, _send)
        except Exception as e:  # noqa: BLE001
            # Not delivered, so a later copy of this announcement may try.
            logger.warning("Failed to send credential request to Discord: %s", e)

    async def _announce_auth_prompt_outcome(
        self, channel: Any, event: Dict[str, Any]
    ) -> None:
        """One line when a credential request resolves, closes, or loses
        its current step."""
        guild = getattr(channel, "guild", None)
        if auth_prompt_outcome_echoes_command(
            event, self.thread_id_for_channel(guild.id if guild else None, channel.id)
        ):
            return
        key = auth_prompt_dedupe_key(channel.id, event)
        if key is not None and self._auth_prompt_seen.mark_seen(key):
            return
        private = is_private_channel(channel)
        text = format_auth_prompt_outcome_message(
            event, private=private, ephemeral_commands=not private
        )
        try:
            await channel.send(text)
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to send credential request outcome: %s", e)

    def _make_hook_approval_view(self, record_id: str) -> Any:
        """Build an Approve/Deny button view for a hook-approval hold.

        Defined lazily (inside the method) so the module still imports on a
        lean install without discord.py. The backend is the authorization
        authority: the click resolves via the REST endpoint under the
        clicker's identity, so owner-or-admin is enforced server-side (404 =
        not yours, 409 = no longer pending). The public message edit happens
        via the ``hook_approval_resolved`` firehose event, giving every
        resolution surface one shared edit path; the click itself only gets
        an ephemeral acknowledgement.
        """
        bot = self

        class _HookApprovalView(discord.ui.View):
            def __init__(self) -> None:
                super().__init__(timeout=HOOK_APPROVAL_VIEW_TIMEOUT_SECONDS)
                self.resolved = False
                self._message: Any = None

            async def on_timeout(self) -> None:
                # Fallback only: the resolved event normally retracts the
                # buttons long before the view times out.
                message = self._message
                if message is None:
                    return
                try:
                    await message.edit(view=None)
                except Exception:  # noqa: BLE001
                    pass

            async def _resolve(
                self, interaction: "discord.Interaction", approved: bool
            ) -> None:
                if self.resolved:
                    await interaction.response.send_message(
                        "Already resolved.", ephemeral=True
                    )
                    return
                user_id = await bot._button_user_id(interaction)
                if user_id is None:
                    return
                try:
                    await bot.api.resolve_hook_approval(
                        record_id, approved, user_id=user_id
                    )
                except httpx.HTTPStatusError as e:
                    status = e.response.status_code
                    if status == 404:
                        await interaction.response.send_message(
                            "Only the requester or an admin can resolve this.",
                            ephemeral=True,
                        )
                    elif status == 409:
                        self.resolved = True
                        await interaction.response.send_message(
                            "No longer pending.", ephemeral=True
                        )
                        try:
                            if interaction.message is not None:
                                await interaction.message.edit(view=None)
                        except Exception:  # noqa: BLE001
                            pass
                    else:
                        logger.warning("Hook approval resolve failed: %s", e)
                        await interaction.response.send_message(
                            "Couldn't resolve the approval.", ephemeral=True
                        )
                    return
                except Exception as e:  # noqa: BLE001
                    logger.warning("Hook approval resolve failed: %s", e)
                    await interaction.response.send_message(
                        "Couldn't resolve the approval.", ephemeral=True
                    )
                    return
                self.resolved = True
                await interaction.response.send_message(
                    "Approved." if approved else "Denied.", ephemeral=True
                )

            @discord.ui.button(label="Approve", style=discord.ButtonStyle.green)
            async def approve(
                self, interaction: "discord.Interaction", button: "discord.ui.Button"
            ) -> None:
                await self._resolve(interaction, True)

            @discord.ui.button(label="Deny", style=discord.ButtonStyle.red)
            async def deny(
                self, interaction: "discord.Interaction", button: "discord.ui.Button"
            ) -> None:
                await self._resolve(interaction, False)

        return _HookApprovalView()

    def _prune_hook_approval_messages(self) -> None:
        now = time.monotonic()
        expired = [
            record_id
            for record_id, (_, _, deadline) in self._hook_approval_messages.items()
            if deadline <= now
        ]
        for record_id in expired:
            self._hook_approval_messages.pop(record_id, None)

    async def _on_hook_approval_event(self, channel: Any, event: Dict[str, Any]) -> None:
        """Post an approval prompt with Approve/Deny buttons.

        The body is the shared text fallback (it carries the ``/hook approve
        <id>`` commands, so the hold stays resolvable even if buttons fail).
        """
        record_id = str(event.get("record_id") or "")
        if not record_id:
            return
        self._prune_hook_approval_messages()
        view = self._make_hook_approval_view(record_id)
        text = format_hook_approval_message(event)
        try:
            message = await channel.send(text[:2000], view=view)
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to send hook approval prompt: %s", e)
            return
        view._message = message
        self._hook_approval_messages[record_id] = (
            message,
            view,
            time.monotonic() + HOOK_APPROVAL_VIEW_TIMEOUT_SECONDS,
        )

    async def _on_hook_approval_resolved_event(self, event: Dict[str, Any]) -> None:
        """Edit the original prompt on resolution: outcome line, no buttons.

        Fires for every resolution shape (button, /hook command, REST,
        desktop, timeout, abort), so the buttons are always retracted no
        matter where the decision came from.
        """
        record_id = str(event.get("record_id") or "")
        entry = self._hook_approval_messages.pop(record_id, None)
        if entry is None:
            return
        message, view, _ = entry
        outcome = str(event.get("outcome") or "")
        resolved_by = str(event.get("resolved_by") or "").strip()
        note = str(event.get("note") or "").strip()
        if outcome == "approved":
            line = "✅ Approved" + (f" by {resolved_by}" if resolved_by else "")
        elif outcome == "denied":
            line = "\U0001f6ab Denied" + (f" by {resolved_by}" if resolved_by else "")
        elif outcome == "timeout":
            line = "⏰ No answer in time; the tool call was denied."
        elif outcome == "aborted":
            line = "Turn cancelled; the tool call was denied."
        else:
            line = "No longer pending."
        if note:
            line += f": {note}"
        tool_name = str(event.get("tool_name") or "tool call")
        try:
            view.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            await message.edit(
                content=f"Approval request for {tool_name}.\n\n{line}"[:2000],
                view=None,
            )
        except Exception as e:  # noqa: BLE001
            logger.debug("Failed to edit hook approval message: %s", e)

    def _make_fallback_prompt_view(
        self,
        record_id: str,
        *,
        default_hold_seconds: int,
        allow_permanent: bool,
    ) -> Any:
        """Build a Swap/Don't-swap button view for a fallback-consent prompt.

        Mirrors the hook-approval view: defined lazily so the module imports
        without discord.py, the backend is the authorization authority (the
        click resolves via the REST approval endpoint under the clicker's
        identity, 404 = not yours, 409 = no longer pending), and the public
        message edit happens via the ``fallback_prompt_resolved`` firehose
        event. A plain Swap press applies the prompt's advertised default
        hold; "until reverted" resolves with ``hold_permanent``.
        """
        bot = self

        if default_hold_seconds >= 3600 and default_hold_seconds % 3600 == 0:
            swap_label = f"Swap ({default_hold_seconds // 3600}h)"
        elif default_hold_seconds >= 60:
            swap_label = f"Swap ({default_hold_seconds // 60}m)"
        else:
            swap_label = "Swap"

        class _FallbackPromptView(discord.ui.View):
            def __init__(self) -> None:
                super().__init__(timeout=FALLBACK_PROMPT_VIEW_TIMEOUT_SECONDS)
                self.resolved = False
                self._message: Any = None
                self.swap.label = swap_label
                if not allow_permanent:
                    self.remove_item(self.swap_permanent)

            async def on_timeout(self) -> None:
                # Fallback only: the resolved event normally retracts the
                # buttons long before the view times out.
                message = self._message
                if message is None:
                    return
                try:
                    await message.edit(view=None)
                except Exception:  # noqa: BLE001
                    pass

            async def _resolve(
                self,
                interaction: "discord.Interaction",
                approved: bool,
                *,
                hold_seconds: Optional[int] = None,
                hold_permanent: bool = False,
            ) -> None:
                if self.resolved:
                    await interaction.response.send_message(
                        "Already resolved.", ephemeral=True
                    )
                    return
                user_id = await bot._button_user_id(interaction)
                if user_id is None:
                    return
                try:
                    await bot.api.resolve_fallback_approval(
                        record_id,
                        approved,
                        hold_seconds=hold_seconds,
                        hold_permanent=hold_permanent,
                        user_id=user_id,
                    )
                except httpx.HTTPStatusError as e:
                    status = e.response.status_code
                    if status == 404:
                        await interaction.response.send_message(
                            "Only the requester or an admin can resolve this.",
                            ephemeral=True,
                        )
                    elif status == 409:
                        self.resolved = True
                        await interaction.response.send_message(
                            "No longer pending.", ephemeral=True
                        )
                        try:
                            if interaction.message is not None:
                                await interaction.message.edit(view=None)
                        except Exception:  # noqa: BLE001
                            pass
                    else:
                        logger.warning("Fallback consent resolve failed: %s", e)
                        await interaction.response.send_message(
                            "Couldn't resolve the prompt.", ephemeral=True
                        )
                    return
                except Exception as e:  # noqa: BLE001
                    logger.warning("Fallback consent resolve failed: %s", e)
                    await interaction.response.send_message(
                        "Couldn't resolve the prompt.", ephemeral=True
                    )
                    return
                self.resolved = True
                await interaction.response.send_message(
                    "Swapping." if approved else "Staying on the primary model.",
                    ephemeral=True,
                )

            @discord.ui.button(label="Swap", style=discord.ButtonStyle.green)
            async def swap(
                self, interaction: "discord.Interaction", button: "discord.ui.Button"
            ) -> None:
                await self._resolve(
                    interaction, True, hold_seconds=default_hold_seconds
                )

            @discord.ui.button(
                label="Swap until reverted", style=discord.ButtonStyle.grey
            )
            async def swap_permanent(
                self, interaction: "discord.Interaction", button: "discord.ui.Button"
            ) -> None:
                await self._resolve(interaction, True, hold_permanent=True)

            @discord.ui.button(label="Don't swap", style=discord.ButtonStyle.red)
            async def deny(
                self, interaction: "discord.Interaction", button: "discord.ui.Button"
            ) -> None:
                await self._resolve(interaction, False)

        return _FallbackPromptView()

    def _make_fallback_revert_view(self, thread_id: str) -> Any:
        """Build a one-button Revert view for a thread now ON its fallback.

        The click clears the thread's active fallback through the standard
        thread-config PATCH as the clicker, so ownership is enforced
        server-side exactly like ``/fallback revert``. Reverting an
        already-lapsed hold is an idempotent no-op.
        """
        bot = self

        class _FallbackRevertView(discord.ui.View):
            def __init__(self) -> None:
                super().__init__(timeout=FALLBACK_REVERT_VIEW_TIMEOUT_SECONDS)
                self._message: Any = None

            async def on_timeout(self) -> None:
                message = self._message
                if message is None:
                    return
                try:
                    await message.edit(view=None)
                except Exception:  # noqa: BLE001
                    pass

            @discord.ui.button(label="Revert", style=discord.ButtonStyle.grey)
            async def revert(
                self, interaction: "discord.Interaction", button: "discord.ui.Button"
            ) -> None:
                user_id = await bot._button_user_id(interaction)
                if user_id is None:
                    return
                try:
                    await bot.api.update_thread_config(
                        thread_id, clear_active_fallback=True, user_id=user_id
                    )
                except httpx.HTTPStatusError as e:
                    status = e.response.status_code
                    if status in (403, 404):
                        await interaction.response.send_message(
                            "Only the thread owner or an admin can revert.",
                            ephemeral=True,
                        )
                    else:
                        logger.warning("Fallback revert failed: %s", e)
                        await interaction.response.send_message(
                            "Couldn't revert. Use /fallback revert.",
                            ephemeral=True,
                        )
                    return
                except Exception as e:  # noqa: BLE001
                    logger.warning("Fallback revert failed: %s", e)
                    await interaction.response.send_message(
                        "Couldn't revert. Use /fallback revert.", ephemeral=True
                    )
                    return
                await interaction.response.send_message(
                    "Reverted to the primary model.", ephemeral=True
                )
                try:
                    if interaction.message is not None:
                        await interaction.message.edit(view=None)
                except Exception:  # noqa: BLE001
                    pass

        return _FallbackRevertView()

    def _prune_fallback_prompt_messages(self) -> None:
        now = time.monotonic()
        expired = [
            record_id
            for record_id, (_, _, deadline) in self._fallback_prompt_messages.items()
            if deadline <= now
        ]
        for record_id in expired:
            self._fallback_prompt_messages.pop(record_id, None)

    async def _on_fallback_prompt_event(
        self, channel: Any, event: Dict[str, Any]
    ) -> None:
        """Post a model-swap consent prompt with Swap/Don't-swap buttons.

        The body is the shared text fallback (it carries the ``/fallback
        approve <id>`` commands, so the prompt stays resolvable even if
        buttons fail).
        """
        record_id = str(event.get("record_id") or "")
        if not record_id:
            return
        self._prune_fallback_prompt_messages()
        # None-vs-0 matters: 0 is a legitimate operator choice ("swap for
        # this turn only, no cross-turn hold") and must pass through, so
        # only an ABSENT value falls back to the 2h preset.
        raw_hold = event.get("default_hold_seconds")
        try:
            default_hold = 7200 if raw_hold is None else max(0, int(raw_hold))
        except (TypeError, ValueError):
            default_hold = 7200
        view = self._make_fallback_prompt_view(
            record_id,
            default_hold_seconds=default_hold,
            allow_permanent=bool(event.get("allow_permanent", True)),
        )
        text = format_fallback_prompt_message(event)
        try:
            message = await channel.send(text[:2000], view=view)
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to send fallback consent prompt: %s", e)
            return
        view._message = message
        self._fallback_prompt_messages[record_id] = (
            message,
            view,
            time.monotonic() + FALLBACK_PROMPT_VIEW_TIMEOUT_SECONDS,
        )

    async def _on_fallback_prompt_resolved_event(
        self, event: Dict[str, Any]
    ) -> None:
        """Edit the original consent prompt on resolution, any surface.

        When the thread ends up ON the fallback (approved or the timeout
        auto-swap), the edited message keeps a Revert button so undoing the
        swap stays one tap; decline/abort just retract the buttons.
        """
        record_id = str(event.get("record_id") or "")
        entry = self._fallback_prompt_messages.pop(record_id, None)
        if entry is None:
            return
        message, view, _ = entry
        outcome = str(event.get("outcome") or "")
        resolved_by = str(event.get("resolved_by") or "").strip()
        if outcome == "approved":
            # hold_seconds is the resolver's REQUEST, forwarded verbatim;
            # None means "apply the configured default", so no phrase is
            # rendered for it (the provider_fallback notice that follows
            # carries the hold actually applied). Mirrors the desktop card.
            if event.get("hold_permanent") or event.get("hold_seconds") is not None:
                hold = " " + fallback_hold_phrase(
                    event.get("hold_seconds"), event.get("hold_permanent")
                )
            else:
                hold = ""
            line = "✅ Swapped to the fallback" + hold + (
                f" (by {resolved_by})" if resolved_by else ""
            ) + "."
        elif outcome == "declined":
            by = f" (by {resolved_by})" if resolved_by else ""
            if str(event.get("kind") or "") == "refusal":
                line = f"\U0001f6ab Not swapped{by}; the refusal stands."
            else:
                line = (
                    f"\U0001f6ab Not swapped{by}; the turn fails with the "
                    "original provider error."
                )
        elif outcome == "timeout":
            line = "⏰ No answer in time; auto-swapped to the fallback."
        elif outcome == "aborted":
            line = "Turn cancelled; the model-swap prompt was dropped."
        else:
            line = "No longer pending."
        try:
            view.stop()
        except Exception:  # noqa: BLE001
            pass
        next_view = None
        if outcome in ("approved", "timeout"):
            thread_id = str(event.get("thread_id") or "")
            if thread_id:
                next_view = self._make_fallback_revert_view(thread_id)
        try:
            edited = await message.edit(
                content=f"Model swap prompt.\n\n{line}"[:2000],
                view=next_view,
            )
            if next_view is not None:
                next_view._message = edited if edited is not None else message
        except Exception as e:  # noqa: BLE001
            logger.debug("Failed to edit fallback prompt message: %s", e)

    async def _send_fallback_reclaim_notice(
        self, channel: Any, thread_id: str, event: Dict[str, Any]
    ) -> None:
        """Send a primary-reclaim notice (``fallback_hold_reclaimed``, #439).

        An OFFER (the hold stays) carries the same Revert view as a swap
        notice; an ENDED hold needs none."""
        text = format_fallback_hold_reclaimed_message(event)
        if str(event.get("outcome") or "") != "offered":
            try:
                await channel.send(text[:2000])
            except Exception as e:  # noqa: BLE001
                logger.warning("Failed to send fallback reclaim notice: %s", e)
            return
        await self._send_fallback_swap_notice(channel, thread_id, event, text=text)

    async def _send_fallback_swap_notice(
        self,
        channel: Any,
        thread_id: str,
        event: Dict[str, Any],
        *,
        text: Optional[str] = None,
    ) -> None:
        """Send an applied model-swap notice with a Revert button.

        Shared by the interactive and autonomous handlers'
        ``on_provider_fallback`` callbacks; the text body keeps ``/fallback
        revert`` as the buttonless management path. The reclaim offer
        passes its own ``text``.
        """
        # On a dispatched turn (@mention routing, /quick) the wire chunks are
        # stamped with the ORIGINATING thread id while the hold is activated
        # on the dispatch TARGET, which rides along as dispatched_to; Revert
        # must PATCH the thread that actually holds the fallback.
        dispatched = event.get("dispatched_to")
        hold_thread = (
            str((dispatched or {}).get("thread_id") or "")
            if isinstance(dispatched, dict)
            else ""
        ) or thread_id
        view = self._make_fallback_revert_view(hold_thread) if hold_thread else None
        text = text or format_provider_fallback_message(event)
        try:
            message = await channel.send(text[:2000], view=view)
            if view is not None:
                view._message = message
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to send fallback swap notice: %s", e)

    async def _on_reaction_request_event(self, event: Dict[str, Any]) -> None:
        """Execute an outbound ``react`` tool send: add the emoji reaction.

        The API process has no Discord connection, so the react tool
        publishes a ``reaction_request`` event and this bot performs the
        platform call. Best-effort: failures (deleted message, unknown
        emoji, missing permission) log and drop, matching notifications.
        """
        emoji = str(event.get("emoji") or "").strip()
        try:
            channel_id = int(event.get("channel_id") or 0)
            message_id = int(event.get("message_id") or 0)
        except (TypeError, ValueError):
            return
        if not emoji or not channel_id or not message_id:
            return
        try:
            channel = self.get_channel(channel_id)
            if channel is None:
                channel = await self.fetch_channel(channel_id)
            if channel is None or not hasattr(channel, "fetch_message"):
                return
            message = await channel.fetch_message(message_id)
            await message.add_reaction(emoji)
            logger.info(
                "Posted reaction %s to Discord message %s", emoji, message_id
            )
        except Exception as e:  # noqa: BLE001 - reaction delivery is best-effort
            logger.warning(
                "Failed to post Discord reaction %s to message %s: %s",
                emoji,
                message_id,
                e,
            )

    async def _handle_sse_event(self, event: Dict[str, Any]) -> None:
        """Process a single event from the API SSE autonomous stream.

        Routes Discord-prefixed thread events through the shared
        :func:`dispatch_event` for standard SSE types and handles
        autonomous-specific types (notification, task_started,
        task_completed) directly.
        """
        event_type = event.get("type", "")
        thread_id = event.get("thread_id", "")

        # Outbound reaction sends are platform-keyed (the event carries its
        # own channel/message ids), so route them before the thread gate.
        if event_type == "reaction_request":
            if event.get("platform") == "discord":
                await self._on_reaction_request_event(event)
            return

        # Native discord_* ids carry their channel; any other thread reaches
        # Discord only through a channel binding (the Telegram precedent).
        channel_id = self.channel_for_thread(thread_id)
        if channel_id is None:
            return

        # Fanout-mirror events (stream_bridge fanout marker) replay a holder
        # turn this bot already delivers via the holder's own task (a prompt
        # queued into a busy thread observes and republishes the holder's
        # output under its own task id). Rendering both interleaves two
        # copies of the same turn, so drop the mirror wholesale.
        if event.get("fanout"):
            return

        try:
            channel = self.get_channel(channel_id)
            if not channel:
                channel = await self.fetch_channel(channel_id)

            if not channel or not hasattr(channel, "send"):
                return

            # Approval holds are time-critical and independent of the
            # autonomous handler state, so route them before it.
            if event_type == "hook_approval":
                await self._on_hook_approval_event(channel, event)
                return
            if event_type == "hook_approval_resolved":
                await self._on_hook_approval_resolved_event(event)
                return

            # Fallback-consent prompts route the same way for the inverse
            # stake: an unanswered prompt AUTO-SWAPS the thread's model. The
            # pair is bus-only (never on the turn stream), so this also sits
            # ahead of the attach firehose suppression by construction.
            if event_type == "fallback_prompt":
                await self._on_fallback_prompt_event(channel, event)
                return
            if event_type == "fallback_prompt_resolved":
                await self._on_fallback_prompt_resolved_event(event)
                return

            # Credential requests and their outcomes also route ahead of the
            # handler state and the attach suppression: every copy funnels
            # into one once-per-announcement send, so whichever arrives
            # first delivers and none is lost when an attach falls back.
            if event_type in AUTH_PROMPT_EVENT_TYPES:
                if event_type != "auth_prompt":
                    await self._announce_auth_prompt_outcome(channel, event)
                    return
                turn = self._autonomous_state.get(thread_id)
                await self._announce_auth_prompt(
                    channel, event, handler=turn["handler"] if turn else None
                )
                return

            state: Optional[Dict[str, Any]] = self._autonomous_state.get(
                thread_id
            )

            # Autonomous-only event types not in the shared SSE protocol.
            # A notification belongs to no turn, so it must not open
            # per-thread turn state: nothing would ever close it, and a
            # later credential request or scheduled turn would then be
            # accounted on that stale handler.
            if event_type == "notification":
                if event.get("in_app_only"):
                    return
                message = (
                    event.get("message")
                    or event.get("summary")
                    or event.get("content")
                    or ""
                )
                if not str(message).strip():
                    return
                # The sending thread's label leads every chunk, so the
                # reader knows which thread speaks; a reply to any chunk is
                # then addressed to that thread (``_reply_route_mention``).
                label = str(event.get("sender_label") or "").strip()
                header = f"**{discord.utils.escape_markdown(label)}**\n" if label else ""
                sender_thread_id = str(event.get("sender_thread_id") or "")
                for chunk in split_message(str(message), 2000 - len(header)):
                    sent = await channel.send(header + chunk)
                    self._notification_routes.remember(
                        (channel_id, sent.id), sender_thread_id
                    )
                return

            # Get or create handler for this thread
            if state is None:
                handler = self._AutonomousSSEHandler(self, channel, channel_id, thread_id)
                state = {"handler": handler, "prompt": event.get("prompt", "")}
                self._autonomous_state[thread_id] = state
            else:
                handler = state["handler"]
                handler._channel = channel
                if event.get("prompt") and not state.get("prompt"):
                    state["prompt"] = event.get("prompt", "")

            attach = state.get("attach")

            if event_type == "task_started":
                # Attach-preferred delivery (#91): render the holder turn
                # byte-identically from GET /threads/{id}/turn/stream instead
                # of reconstructing it from converted bus events. Guarded on
                # client capability so older fakes and adapters keep the
                # legacy firehose path.
                new_task_id = event.get("task_id")
                if (
                    attach is not None
                    and new_task_id
                    and new_task_id != state.get("task_id")
                ):
                    # A NEW holder turn started while the previous turn's
                    # entry is still settling. Orphan the old entry (its
                    # attach keeps its own handler and an identity-guarded
                    # pop); cancel a still-pending old attach so it cannot
                    # open onto THIS turn's buffer and double-render it.
                    old_task = state.get("attach_task")
                    if (
                        attach.state == "pending"
                        and old_task is not None
                        and not old_task.done()
                    ):
                        old_task.cancel()
                    self._autonomous_state.pop(thread_id, None)
                    handler = self._AutonomousSSEHandler(
                        self, channel, channel_id, thread_id
                    )
                    state = {"handler": handler}
                    self._autonomous_state[thread_id] = state
                    attach = None
                if new_task_id:
                    state["task_id"] = new_task_id
                # TODO-driven turns carry their todo_id (#247): remember it
                # so the delivery report can join the failure accounting.
                if event.get("todo_id"):
                    state["todo_id"] = event.get("todo_id")
                api = getattr(self, "api", None)
                if attach is None and callable(
                    getattr(api, "reattach_turn_stream", None)
                ):
                    attach = AutonomousTurnAttach(
                        api=api,
                        thread_id=thread_id,
                        handler=handler,
                        task_id=new_task_id,
                        pop_state=lambda bound=state: (
                            self._autonomous_state.pop(thread_id, None)
                            if self._autonomous_state.get(thread_id) is bound
                            else None
                        ),
                        log_delivered=lambda h=handler, bound=state: (
                            self._finish_autonomous_delivery(
                                channel_id,
                                thread_id,
                                h,
                                via="attach",
                                todo_id=bound.get("todo_id"),
                            )
                        ),
                        deliver_fallback_completed=(
                            lambda evt, h=handler: (
                                self._deliver_autonomous_completed(
                                    channel_id, thread_id, h, evt
                                )
                            )
                        ),
                        finalize=lambda h=handler: (
                            self._finalize_autonomous_delivery(h)
                        ),
                    )
                    state["attach"] = attach
                    state["attach_task"] = asyncio.create_task(attach.run())
                return

            if event_type == "task_completed":
                if attach is not None and attach.note_task_completed(event):
                    return
                await self._deliver_autonomous_completed(
                    channel_id, thread_id, handler, event
                )
                return

            if attach is not None and attach.suppresses_firehose:
                # The attach stream renders this turn; bus transcript events
                # would double it.
                return

            # Standard SSE event types — delegate to shared dispatcher
            handler._tool_count = await dispatch_event(
                event, handler, handler._tool_count
            )

        except Exception as e:
            logger.error(f"Error posting SSE event to Discord: {e}", exc_info=True)
            stale = self._autonomous_state.pop(thread_id, None)
            # An attach left running after its state is popped would race a
            # recreated legacy-path state for the same turn (partial double
            # delivery); one renderer only.
            stale_task = stale.get("attach_task") if stale else None
            if stale_task is not None and not stale_task.done():
                stale_task.cancel()

    async def _finalize_autonomous_delivery(self, handler: Any) -> None:
        """Discord-shaped flush + tool-call footer for turn-attach delivery."""
        if handler._reply_suppressed:
            await handler.flush_text(final=True)
            return
        tc = handler._tool_count
        if tc and handler._text_buffer:
            handler._text_buffer += f"\n\n-# Tool calls: {tc}"
        elif tc and handler._current_msg:
            try:
                old_content = handler._current_msg.content or ""
                await handler._current_msg.edit(
                    content=old_content + f"\n\n-# Tool calls: {tc}"
                )
            except Exception:
                logger.debug(
                    "Failed to edit autonomous message with tool-call footer"
                )
        await handler.flush_text(final=True)

    async def _deliver_autonomous_completed(
        self,
        channel_id: int,
        thread_id: str,
        handler: Any,
        event: Dict[str, Any],
    ) -> None:
        """Legacy firehose completion delivery; also the turn-attach fallback
        when a turn is not attachable."""
        try:
            if event.get("error"):
                await handler.flush_text(final=True)
                err = (
                    event.get("content")
                    or event.get("error_message")
                    or "Unknown error"
                )
                # Content-bearing bubble: counted (#247) so a turn whose
                # only output was its error notice still logs honestly.
                # Caught here (matching Telegram) so a failed send still
                # reaches the honest completion line below instead of
                # surfacing only the generic event-handler error.
                try:
                    await handler.send_accounted(
                        f"Autonomous task error: {err}"
                    )
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"Failed to send autonomous error: {e}")
            elif handler._reply_suppressed:
                # The turn's react call hid the reply; drop the
                # aggregate content and footer.
                await handler.flush_text(final=True)
            else:
                if not handler._response_seen and not handler._text_buffer:
                    fallback = event.get("content") or ""
                    if fallback:
                        handler._text_buffer = fallback
                await self._finalize_autonomous_delivery(handler)
            self._finish_autonomous_delivery(
                channel_id,
                thread_id,
                handler,
                via="firehose",
                todo_id=event.get("todo_id"),
                # An errored turn already joined the ticker's #154 execution
                # accounting; its send outcome is logged but not reported,
                # so one bad occurrence cannot feed both streaks.
                report=not bool(event.get("error")),
            )
        finally:
            self._autonomous_state.pop(thread_id, None)

    def _finish_autonomous_delivery(
        self,
        channel_id: int,
        thread_id: str,
        handler: Any,
        *,
        via: str,
        todo_id: Optional[str] = None,
        report: bool = True,
    ) -> None:
        """Honest completion line + delivery report (#247).

        Shared body: :func:`sse_consumer.finish_autonomous_delivery`. This
        supplies the Discord strings and this module's logger; report tasks
        ride the shared strong-ref spawn (no bot-level task registry here).
        """
        finish_autonomous_delivery(
            handler,
            getattr(self, "api", None),
            platform="discord",
            label=f"Discord channel {channel_id}",
            target=f"channel {channel_id}",
            thread_id=thread_id,
            via=via,
            todo_id=todo_id,
            report=report,
            log=logger,
        )
