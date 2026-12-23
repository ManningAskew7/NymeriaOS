"""Telegram bot trigger for two-way Nymeria communication.

Thin client architecture: the bot calls the Nymeria REST API for all
operations (chat, tools, memory, etc.) instead of running its own
NymeriaAgent. This mirrors the Discord bot pattern — one agent, one
source of truth.

Supports bot commands, DM responses, reply-to-bot in groups, and SSE
streaming for progressive message editing and autonomous task delivery.
"""

# Keep annotations lazy (PEP 563) so signatures such as
# ``context: ContextTypes.DEFAULT_TYPE`` never evaluate the Telegram SDK at
# import time on a lean install that omits the optional nymeriaos[telegram] extra.
from __future__ import annotations

import asyncio
import io
import logging
import re
import secrets
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Coroutine, Dict, List, Mapping, Optional, Sequence

import httpx

from nymeria.core.thread_classification import NATIVE_PLATFORM_PREFIXES as _NATIVE_SWITCH_THREAD_PREFIXES
from nymeria.core.thread_classification import own_private_chat_thread

from . import attachment_helpers
from .api_client import NymeriaAPIClient
from .body_limit import CHAT_BODY_LIMIT_BYTES
from .bot_helpers import (
    RESOLVER_UNAVAILABLE_MESSAGE,
    RESOLVER_UNAVAILABLE_SHORT,
    UNLINKED_BUTTON_NOTICE,
    PlatformResolveUnavailableError,
    SeenEventCache,
    UserResolver,
    forward_backend_command,
    http_error_detail,
    scrub_sensitive_message,
    unlinked_sender_notice,
)
from .telegram_format import (
    escape_html,
    export_messages_json,
    export_messages_md,
    export_messages_txt,
    format_compaction_notice_html,
    format_tool_call_html,
    format_tool_result_html,
    format_tool_search_html,
    markdown_to_html,
)
from .message_splitter import split_telegram_message as split_message
from .voice_helpers import is_voice_message_mime, strip_markdown_for_speech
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
    prefix_reply_with_mention,
    starts_with_mention,
    unbound_private_chat_notice,
)
from ..core.command_text import has_command_line
from ..core.service_health import HEARTBEAT_INTERVAL_SECONDS, write_service_heartbeat

try:  # pragma: no cover - python-telegram-bot ships in nymeriaos[telegram].
    from telegram import (
        BotCommand,
        InlineKeyboardButton,
        InlineKeyboardMarkup,
        Message,
        Update,
    )
    from telegram.constants import ChatAction, ParseMode, ReactionEmoji
    from telegram.error import BadRequest, RetryAfter, TimedOut
    from telegram.ext import (
        AIORateLimiter,
        ApplicationBuilder,
        CallbackQueryHandler,
        CommandHandler,
        ContextTypes,
        MessageHandler,
        MessageReactionHandler,
        filters,
    )
except ImportError:  # pragma: no cover - lean installs omit python-telegram-bot.
    # Fallback is typed Any (not None) so type-checking treats these as the
    # imported SDK symbols; at runtime they are None, which SDK_AVAILABLE detects.
    _MISSING: Any = None
    BotCommand = InlineKeyboardButton = InlineKeyboardMarkup = _MISSING
    Message = Update = _MISSING
    ChatAction = ParseMode = ReactionEmoji = _MISSING
    BadRequest = RetryAfter = TimedOut = _MISSING
    AIORateLimiter = ApplicationBuilder = CallbackQueryHandler = _MISSING
    CommandHandler = ContextTypes = MessageHandler = filters = _MISSING
    MessageReactionHandler = _MISSING

#: True when python-telegram-bot is importable. run.py checks this for a friendly error.
SDK_AVAILABLE = Update is not None

logger = logging.getLogger(__name__)


# =============================================================================
# Telegram Formatting Helpers
# =============================================================================
#
# The pure HTML formatters (escape_html, markdown_to_html, format_tool_*_html,
# format_compaction_notice_html) live in ``telegram_format`` and are imported at
# the top of this module, then re-exported here so existing call sites and tests
# keep importing them from ``telegram_bot``.


# =============================================================================
# Thread / User ID Helpers
# =============================================================================


def make_thread_id(chat_id: int) -> str:
    """Generate a Nymeria thread ID from a Telegram chat ID."""
    return f"telegram_{chat_id}"


def is_private_chat_id(chat_id: int) -> bool:
    """Whether a chat id is a 1:1 chat with one person.

    Bot API dialog ids are positive for users and negative for every group,
    supergroup and channel (core.telegram.org/api/bots/ids), so the sign IS
    the chat type. That matters because the autonomous paths only ever send
    to a chat: they have no update to read ``chat.type`` from.
    """
    return int(chat_id) > 0


def describe_telegram_send_error(e: Exception) -> str:
    """Actionable copy for a failed Telegram send (#247).

    'Chat not found' and blocked-bot failures are PERMANENT until the peer
    acts (Telegram refuses bot-initiated first contact), so the description
    says what has to happen instead of implying a retry could work.
    """
    text = str(e)
    lowered = text.lower()
    if "chat not found" in lowered:
        return (
            f"{text} (the recipient has never started this bot, or the chat "
            f"id is wrong; Telegram refuses sends until they message the "
            f"bot first)"
        )
    if "blocked" in lowered:
        return f"{text} (the recipient has blocked this bot)"
    return text


# How often to re-fetch the full per-thread chat<->thread binding map from
# the API. Direct cache mutation on /bind and /unbind makes those changes
# feel instant; this loop catches bindings created from the desktop wizard.
_BINDING_REFRESH_INTERVAL_SECONDS = 60
_THREAD_CONFIG_CACHE_TTL_SECONDS = 60

# How often the shared bot reconciles its set of running user-owned bots
# against the API. Determines how long a freshly-registered BYO bot takes
# to come online (the wizard polls /me/telegram-bots/{id} for last_seen_at
# during this window). 15s is the floor that keeps the wizard's UX snappy
# without hammering the API.
_USER_BOT_SUPERVISOR_INTERVAL_SECONDS = 15

# Telegram accepts up to 4096 characters in a text message. Keep generated
# chunks below that to leave room for HTML tags/entities added by formatting.
TELEGRAM_TEXT_LIMIT = 4096
TELEGRAM_SAFE_CHUNK_LENGTH = 3500
THREAD_PICKER_CACHE_TTL_SECONDS = 10 * 60
THREAD_PICKER_LIMIT = 15
STOP_BUTTON_TOKEN_TTL_SECONDS = 60 * 60
# Hook-approval buttons outlive the backend hold by a margin so a click on a
# just-expired message still gets a clean "no longer pending" answer instead
# of "expired button". The backend window ceiling is 600s.
HOOK_APPROVAL_TOKEN_TTL_SECONDS = 30 * 60
# Fallback-consent tokens back both the Swap/Don't-swap prompt buttons and
# the Revert button left on resolved/notice messages. Reverts stay useful for
# the whole hold (hours, or permanent), so the TTL is a day, not the approval
# window; a click after the hold lapsed is an idempotent no-op PATCH.
FALLBACK_TOKEN_TTL_SECONDS = 24 * 60 * 60
# Reaction set on a message that arrives while its chat's turn is in flight
# (it waits on the chat turn lock): "seen, queued". One of Telegram's
# standard bot reactions (ReactionEmoji.EYES).
QUEUED_MESSAGE_REACTION = "👀"
# Albums. Telegram delivers a multi-photo (or multi-file) message as one
# update PER ITEM, tied together only by a shared ``media_group_id``, with the
# caption on one of them. The first part to arrive owns the turn and waits for
# the rest: until no part has arrived for the settle window, and never longer
# than the cap from the first arrival. Parts normally land in one getUpdates
# batch, so the window is short; the cap bounds a group that keeps trickling.
MEDIA_GROUP_SETTLE_SECONDS = 1.0
MEDIA_GROUP_MAX_WAIT_SECONDS = 5.0
# An album is ONE user message, so it is not held to the bot's 4-file cap
# (which would drop photos the user chose; Telegram itself stops at 10 items,
# one file each). What bounds it is the request: every file rides inline as
# base64 in one ``/chat`` body, which the API refuses above
# CHAT_BODY_LIMIT_BYTES. The budget is therefore counted in ENCODED bytes and
# leaves room for the rest of the body. It still admits the largest single
# file a message may carry (20 MB is 26.7 MB encoded), so no file that could
# be sent alone is refused for being in an album by itself.
MEDIA_GROUP_MAX_ENCODED_BYTES = CHAT_BODY_LIMIT_BYTES - 4 * 1024 * 1024

COMMAND_ACCESS_PUBLIC = "public"
COMMAND_ACCESS_LINKED = "linked"
COMMAND_ACCESS_ADMIN = "admin"

# Keys are the NATIVE Telegram command names registered in
# `_register_handlers`, not backend command ids: this is a pre-gate that runs
# before the handler, and it can only see a name a `CommandHandler` claimed.
# Any other spelling (a backend alias, a menu entry with no native handler)
# reaches the backend through `_on_unregistered_command`, where the command
# service's own `requires_admin` is the gate. The settings rows below were
# `config_show`/`config_get`/`config_set` until backlog #131 folded the config
# family into `settings`; the flat names the "/" menu advertises moved with it,
# so the keys move too and the ADMIN value is unchanged (Telegram is
# deliberately stricter than the backend for global controls, as `think`
# already shows).
TELEGRAM_COMMAND_ACCESS: Mapping[str, str] = {
    # Public onboarding/help commands.
    "start": COMMAND_ACCESS_PUBLIC,
    "help": COMMAND_ACCESS_PUBLIC,
    "bind": COMMAND_ACCESS_PUBLIC,
    # Admin-only global controls.
    "think": COMMAND_ACCESS_ADMIN,
    "restart": COMMAND_ACCESS_ADMIN,
    "settings": COMMAND_ACCESS_ADMIN,
    "settings_get": COMMAND_ACCESS_ADMIN,
    "settings_set": COMMAND_ACCESS_ADMIN,
    "env_show": COMMAND_ACCESS_ADMIN,
    "env_set": COMMAND_ACCESS_ADMIN,
    # Everything else requires a linked Telegram identity.
}

TELEGRAM_LOCAL_COMMANDS: tuple[tuple[str, str, str], ...] = (
    ("Chat", "ask", "Send a message to Nymeria"),
    ("Chat", "stop", "Abort current operation"),
    ("Chat", "clear", "Clear conversation history"),
    ("Chat", "compact", "Compress conversation context"),
    ("Chat", "export", "Export conversation history"),
    ("Chat", "restart", "Restart bot or API"),
    ("Chat", "showtools", "Toggle tool call display"),
    ("Chat", "help", "Show all commands"),
    ("Thread Binding", "bind", "Bind this chat to a desktop thread"),
    ("Thread Binding", "threads", "List switchable threads"),
    ("Thread Binding", "switch", "Switch this chat to a thread"),
    ("Thread Binding", "new", "Start a fresh thread"),
    ("Thread Binding", "unbind", "Remove this chat's thread binding"),
    ("Tools", "tools_search", "Search tools"),
)


def _service_command_catalog(*, is_admin: bool = True) -> list[dict[str, Any]]:
    from ..core.command_service import get_command_service

    return [
        asdict(info)
        for info in get_command_service().list_commands(
            actor="user",
            surface="telegram",
            is_admin=is_admin,
        )
    ]


def _telegram_command_name(info: Mapping[str, Any]) -> str:
    path_value = info.get("path")
    if isinstance(path_value, Sequence) and not isinstance(path_value, (str, bytes)):
        path = [str(part).strip().lower() for part in path_value if str(part).strip()]
    else:
        path = [part for part in str(info.get("name") or "").lower().split() if part]
    if not path:
        return ""
    if len(path) == 1:
        return path[0]
    if path[0] == "todos":
        return f"todo_{path[1]}"

    aliases = info.get("aliases") or []
    if isinstance(aliases, Sequence) and not isinstance(aliases, (str, bytes)):
        for alias in aliases:
            normalized = str(alias).strip().lstrip("/")
            if normalized and " " not in normalized:
                return normalized
    return "_".join(path)


def _telegram_global_catalog_entries(
    commands: Sequence[Mapping[str, Any]],
) -> list[tuple[str, str, str]]:
    entries: list[tuple[str, str, str]] = []
    for info in commands:
        if str(info.get("execution_kind") or "command") != "command":
            continue
        name = _telegram_command_name(info)
        if not name or name in {"help"}:
            continue
        description = str(info.get("description") or "")
        category = str(info.get("category") or "Global")
        entries.append((category, name, description))
    return entries


def _merged_telegram_catalog(
    commands: Sequence[Mapping[str, Any]],
) -> list[tuple[str, str, str]]:
    entries: dict[str, tuple[str, str, str]] = {}
    for category, name, description in _telegram_global_catalog_entries(commands):
        entries[name] = (category, name, description)
    for category, name, description in TELEGRAM_LOCAL_COMMANDS:
        entries[name] = (category, name, description)
    return sorted(entries.values(), key=lambda item: (item[0].casefold(), item[1]))


# Telegram rejects set_my_commands with more than 100 entries
# (Bot_commands_too_much), and the backend command catalog has grown past
# that. Registration only powers the client's "/" autocomplete menu; the
# command passthrough works for every command regardless, so capping is
# cosmetic-only.
TELEGRAM_MAX_BOT_COMMANDS = 100


def _telegram_bot_commands_from_catalog(
    commands: Sequence[Mapping[str, Any]],
) -> list[BotCommand]:
    merged = _merged_telegram_catalog(commands)
    if len(merged) > TELEGRAM_MAX_BOT_COMMANDS:
        logger.warning(
            "Command catalog has %d entries; registering only the first %d "
            "with Telegram (menu autocomplete only, all commands still work)",
            len(merged),
            TELEGRAM_MAX_BOT_COMMANDS,
        )
        merged = merged[:TELEGRAM_MAX_BOT_COMMANDS]
    return [
        BotCommand(name, description[:256] or "Nymeria command")
        for _category, name, description in merged
    ]


@dataclass(slots=True)
class _PendingMediaGroup:
    """The parts of one Telegram album collected so far (``_on_message``)."""

    updates: List[Update]
    first_arrival: float
    last_arrival: float

    def add(self, update: Update) -> None:
        self.updates.append(update)
        self.last_arrival = time.monotonic()

    def ordered_updates(self) -> List[Update]:
        """Parts in the order the user arranged them, not the order they
        arrived: handlers run as tasks, so arrival order is not guaranteed,
        while message ids are assigned in album order."""
        return sorted(
            self.updates,
            key=lambda u: getattr(u.message, "message_id", None) or 0,
        )


@dataclass(frozen=True, slots=True)
class _StopButtonToken:
    chat_id: int
    thread_id: str
    nymeria_user_id: str
    telegram_user_id: Optional[int]
    expires_at: float


@dataclass(frozen=True, slots=True)
class _HookApprovalToken:
    """Server-side state behind an approve/deny inline-keyboard token.

    Telegram callback data is client-visible and capped at 64 bytes, so the
    button carries only an opaque token; the record id and ownership live
    here. ``message_id`` lets the resolved-event handler edit the original
    prompt message (drop the keyboard, show the outcome)."""

    record_id: str
    chat_id: int
    nymeria_user_id: str
    message_id: Optional[int]
    expires_at: float


@dataclass(frozen=True, slots=True)
class _FallbackToken:
    """Server-side state behind fallback-consent inline-keyboard tokens.

    Same opaque-token pattern as :class:`_HookApprovalToken` (Telegram
    callback data is client-visible, 64-byte cap). One dataclass backs both
    button families: the Swap/Don't-swap prompt (``fbap:``, resolved via the
    REST approval endpoint) and the Revert button (``fbrv:``) minted onto
    resolved prompts and swap notices, which clears the thread's active
    fallback via a thread-config PATCH. ``default_hold_seconds`` is the hold
    a plain Swap press applies (the prompt's advertised default)."""

    record_id: str
    thread_id: str
    chat_id: int
    nymeria_user_id: str
    message_id: Optional[int]
    default_hold_seconds: int
    expires_at: float


def _thread_title(thread: dict) -> str:
    title = str(thread.get("title") or "").strip()
    return title or "New Chat"


def _normalize_thread_label(value: Any) -> str:
    return " ".join(str(value or "").casefold().split())


def _is_switchable_thread(thread: dict, own_thread_id: Optional[str] = None) -> bool:
    """Platform threads are out, except the asking private chat's own one.

    So are the "recovered" rows an admin's list carries (orphans nobody owns):
    the API refuses them as a target.
    """
    thread_id = str(thread.get("thread_id") or "")
    if thread.get("recovered"):
        return False
    if own_thread_id is not None and thread_id == own_thread_id:
        return True
    return bool(thread_id) and not thread_id.startswith(_NATIVE_SWITCH_THREAD_PREFIXES)


def _thread_sort_key(thread: dict) -> tuple:
    return (
        bool(thread.get("pinned")),
        str(thread.get("updated_at") or thread.get("created_at") or ""),
        _normalize_thread_label(_thread_title(thread)),
        str(thread.get("thread_id") or ""),
    )


def _sorted_switchable_threads(
    threads: List[dict], own_thread_id: Optional[str] = None
) -> List[dict]:
    """Newest first, the chat's own thread ahead of all (the picker is cut)."""
    return sorted(
        [thread for thread in threads if _is_switchable_thread(thread, own_thread_id)],
        key=lambda thread: (
            own_thread_id is not None and thread.get("thread_id") == own_thread_id,
            _thread_sort_key(thread),
        ),
        reverse=True,
    )


def _find_thread_match(
    threads: List[dict],
    query: str,
    cached_threads: Optional[List[dict]] = None,
    own_thread_id: Optional[str] = None,
) -> tuple[Optional[dict], List[dict], str]:
    """Find a switch target by number, title, or thread id.

    Returns ``(match, ambiguous_matches, reason)``.
    """
    needle = query.strip()
    if not needle:
        return None, [], "empty"

    if needle.isdigit():
        index = int(needle) - 1
        choices = cached_threads or _sorted_switchable_threads(threads, own_thread_id)
        if 0 <= index < len(choices):
            return choices[index], [], "number"
        if cached_threads is not None:
            return None, [], "number_out_of_range"

    candidates = _sorted_switchable_threads(threads, own_thread_id)
    exact_id = [t for t in candidates if str(t.get("thread_id") or "") == needle]
    if exact_id:
        return exact_id[0], [], "exact_id"

    normalized = _normalize_thread_label(needle)
    exact_title = [
        t for t in candidates
        if _normalize_thread_label(_thread_title(t)) == normalized
    ]
    if len(exact_title) == 1:
        return exact_title[0], [], "exact_title"
    if len(exact_title) > 1:
        return None, exact_title, "ambiguous"

    # The chat's own thread answers to its whole id only: any start of the word
    # "telegram" is a prefix of it, and would beat a title that contains it.
    id_prefix = [
        t for t in candidates
        if str(t.get("thread_id") or "").startswith(needle)
        and t.get("thread_id") != own_thread_id
    ]
    if len(id_prefix) == 1:
        return id_prefix[0], [], "id_prefix"
    if len(id_prefix) > 1:
        return None, id_prefix, "ambiguous"

    title_contains = [
        t for t in candidates
        if normalized in _normalize_thread_label(_thread_title(t))
    ]
    if len(title_contains) == 1:
        return title_contains[0], [], "title_contains"
    if len(title_contains) > 1:
        return None, title_contains, "ambiguous"

    return None, [], "not_found"


# =============================================================================
# Telegram Bot Client
# =============================================================================


# `/auth`, `/auth_set`, `/auth-test`: the credential commands as a person
# types them or as the command menu spells them.
_AUTH_COMMAND = re.compile(r"/auth(?:[_-][A-Za-z_-]+)?", re.IGNORECASE)


class NymeriaTelegramBot:
    """Telegram bot client -- thin API client for Nymeria."""

    def __init__(
        self,
        api: NymeriaAPIClient,
        bot_token: str,
        default_chat_id: Optional[str] = None,
        *,
        user_telegram_bot_id: Optional[int] = None,
        bot_owner_user_id: Optional[str] = None,
        owns_api_client: bool = True,
    ):
        self.api = api
        self.bot_token = bot_token
        self.default_chat_id = default_chat_id
        self._owns_api_client = owns_api_client
        # Multi-bot identity. ``user_telegram_bot_id is None`` is the shared
        # bot; non-None means this instance serves a user-owned BYO bot
        # whose token came from the wizard. The shared bot also acts as the
        # supervisor for user-owned bots — it owns the SSE listener and the
        # ``_user_bots`` registry; user-owned bots skip those.
        self.user_telegram_bot_id = user_telegram_bot_id
        self.bot_owner_user_id = bot_owner_user_id
        self._start_time = time.time()
        self._show_tool_calls: Dict[int, bool] = {}  # chat_id -> show
        # Per-thread streaming state for autonomous task delivery.
        # thread_id -> { "handler": _AutonomousSSEHandler } (owns the per-thread
        # response buffer, tool count, and response-seen flag).
        self._autonomous_state: Dict[str, Dict[str, Any]] = {}
        self._application = None
        self._user_resolver = UserResolver(self.api, "telegram", logger=logger)
        # thread_id -> (telegram_autonomous_delivery, expires_at)
        self._thread_delivery_cache: Dict[str, tuple[str, float]] = {}
        # Per-thread chat-app bindings — populated by _refresh_bindings on
        # startup and refreshed every _BINDING_REFRESH_INTERVAL_SECONDS to
        # absorb bindings created from the desktop wizard. Direct mutation
        # in /bind and /unbind handlers makes those changes feel instant.
        # Filtered to bindings served by THIS bot (user_telegram_bot_id matches).
        self._bindings: Dict[int, str] = {}              # chat_id -> thread_id
        self._reverse_bindings: Dict[str, int] = {}      # thread_id -> chat_id
        # True once a refresh has succeeded: until then "no binding" means
        # "unknown", and a private chat is not judged a router on it.
        self._bindings_loaded = False
        # chat_id -> (expires_at_monotonic, thread choices). Lets users run
        # /threads first, then /switch 2 without relying on fragile titles.
        self._thread_picker_cache: Dict[int, tuple[float, List[dict]]] = {}
        # Opaque stop-button callback tokens. Telegram callback data is visible
        # to clients, so store thread/user authorization server-side.
        self._stop_button_tokens: Dict[str, _StopButtonToken] = {}
        # Hook-approval buttons: token -> record state, plus a record_id index
        # so hook_approval_resolved events can edit the original message.
        self._hook_approval_tokens: Dict[str, _HookApprovalToken] = {}
        self._hook_approval_by_record: Dict[str, str] = {}
        # Fallback-consent buttons (Swap/Don't-swap prompts + Revert), same
        # opaque-token pattern; the record index lets fallback_prompt_resolved
        # events edit the original prompt message.
        self._fallback_tokens: Dict[str, _FallbackToken] = {}
        self._fallback_by_record: Dict[str, str] = {}
        # Credential-request renders already made, so the copies of one
        # announcement (turn stream, direct bus, mirrored bus) post once.
        self._auth_prompt_seen = SeenEventCache(
            ttl_seconds=AUTH_PROMPT_SEEN_TTL_SECONDS
        )
        # (chat_id, message_id) of each labelled notification this bot
        # posted -> the thread it came from, so a swipe-reply routes there.
        self._notification_routes = NotificationReplyRoutes()
        # Per-chat turn locks: handlers run as tasks (``_register_handlers``),
        # so this is what keeps one chat's interactive turns from overlapping
        # while buttons and commands stay answerable mid-turn.
        self._chat_turn_locks: Dict[int, asyncio.Lock] = {}
        # Albums still collecting their parts, keyed (chat_id, media_group_id).
        # An entry lives from the first part's arrival until that part's
        # handler pops it to run the album as one turn.
        self._pending_media_groups: Dict[tuple[int, str], _PendingMediaGroup] = {}
        # Shared-bot only: subordinate user-owned bots, keyed by row id.
        # Always empty on user-owned bot instances.
        self._user_bots: Dict[int, "NymeriaTelegramBot"] = {}
        self._background_tasks: set[asyncio.Task] = set()
        self._health_task: Optional[asyncio.Task] = None

    async def _get_telegram_autonomous_delivery(self, thread_id: str) -> str:
        """Read and cache this thread's Telegram autonomous delivery mode."""
        now = time.time()
        cached = self._thread_delivery_cache.get(thread_id)
        if cached and cached[1] > now:
            return cached[0]
        mode = "full"
        try:
            cfg = await self.api.get_thread_config(thread_id)
            candidate = (cfg or {}).get("telegram_autonomous_delivery")
            if candidate in ("full", "notify_only", "off"):
                mode = candidate
        except Exception as e:
            logger.debug("Failed to load Telegram delivery mode for %s: %s", thread_id, e)
        self._thread_delivery_cache[thread_id] = (
            mode,
            now + _THREAD_CONFIG_CACHE_TTL_SECONDS,
        )
        return mode

    @property
    def is_shared_bot(self) -> bool:
        return self.user_telegram_bot_id is None

    async def resolve_user_id(self, telegram_user_id: int) -> Optional[str]:
        """Resolve a Telegram user id to a linked Nymeria account, or None.

        Caches the result; a confirmed-unlinked ``None`` only briefly, so a
        link made right after a sender's first rejected message takes effect
        on their retry, and a hit for the usual 30 minutes. Raises
        ``PlatformResolveUnavailableError`` (never cached) when the lookup
        itself failed, e.g. the backend rejected the bot's service token;
        callers must render infra copy for that, not link instructions.
        """
        return await self._user_resolver.resolve(telegram_user_id)

    async def _answer_resolver_unavailable(self, query) -> None:
        """Shared infra copy for button callbacks when resolution failed.

        Uses the short variant: Telegram caps ``query.answer`` alerts at 200
        characters.
        """
        try:
            await query.answer(RESOLVER_UNAVAILABLE_SHORT, show_alert=True)
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not send resolver-unavailable alert: %s", e)

    # =========================================================================
    # Per-thread chat-app bindings (Telegram chat <-> Nymeria thread)
    # =========================================================================

    def resolve_thread_id_for_chat(self, chat_id: int) -> str:
        """Return the thread id for inbound messages from this chat.

        If the chat has been bound via the desktop wizard or the ``/bind``
        command, returns the bound thread. Otherwise falls back to the
        native ``telegram_<chat_id>`` id: the thread an unbound group runs,
        and the one commands act on in an unbound private chat, whose plain
        messages run nothing (``_is_unbound_private_chat``).
        """
        bound = self._bindings.get(int(chat_id))
        return bound if bound is not None else make_thread_id(chat_id)

    def _own_thread_id(self, chat_id: int) -> Optional[str]:
        """The ``telegram_<chat_id>`` thread /switch may give this chat back.

        Private chats of the shared bot only: a group runs its own thread
        whenever it is unbound, and a user-owned bot does not serve these.
        """
        if not self.is_shared_bot:
            return None
        return own_private_chat_thread("telegram", str(chat_id))

    def _current_thread_id(self, chat_id: int) -> str:
        """The thread /switch and /threads call this chat's current one.

        "" for a private chat with no known binding: it runs none, or the
        bindings have not loaded yet, and /switch must not answer "already
        using" to either.
        """
        if is_private_chat_id(chat_id) and int(chat_id) not in self._bindings:
            return ""
        return self.resolve_thread_id_for_chat(chat_id)

    def resolve_chat_id_for_thread(self, thread_id: str) -> Optional[int]:
        """Reverse lookup: bound chat_id for an outbound thread, or None.

        Used by the autonomous-event SSE listener to dispatch events whose
        ``thread_id`` is a non-default UUID (i.e. a desktop-created thread
        bound to a Telegram chat).
        """
        return self._reverse_bindings.get(thread_id)

    def _is_unbound_private_chat(self, chat_id: int) -> bool:
        """A 1:1 chat with no thread bound to it: a ROUTER.

        Its messages each lead with ``@<thread>`` and go to that thread
        (``require_mention``); the chat's own ``telegram_<chat_id>`` thread
        is never run. Groups and bound chats keep the ordinary flow, and so
        does every chat until the binding cache has loaded once: an empty
        cache would otherwise read a bound chat as a router and refuse it.
        """
        return (
            self._bindings_loaded
            and is_private_chat_id(chat_id)
            and int(chat_id) not in self._bindings
        )

    def _reply_route_mention(
        self,
        message: Message,
        *,
        chat_id: int,
        bot_id: Optional[int],
        unbound_private: bool,
    ) -> Optional[str]:
        """``@<thread>`` for the thread a swipe-replied notification came
        from, or None when the message is not such a reply.

        A reply to a notification this bot posted routes to its recorded
        sender thread. That record dies with the process, so in a router
        chat (where a bot message worth replying to is a notification) the
        replied message's first line, the label, stands in after a restart.
        In a bound chat an unrecorded bot message is an ordinary reply and
        is left alone.
        """
        reply = message.reply_to_message
        if reply is None or reply.from_user is None or reply.from_user.id != bot_id:
            return None
        sender = self._notification_routes.sender_for((int(chat_id), reply.message_id))
        if sender:
            return f"@{sender}"
        if not unbound_private:
            return None
        return mention_for_label_line((reply.text or "").split("\n", 1)[0])

    async def _refresh_bindings(self) -> None:
        """Pull the current chat<->thread map from the API into local cache.

        Each bot only caches bindings it serves: the shared bot keeps rows
        with ``user_telegram_bot_id IS NULL``; a user-owned bot keeps rows
        with its own id. This keeps inbound resolution clean — a chat from
        a different bot's polling never resolves to anything in this cache.

        Builds new dicts locally and atomically swaps them in to avoid
        partial-state reads from concurrent lookups.
        """
        try:
            entries = await self.api.list_chatapp_bindings(provider="telegram")
        except Exception:  # noqa: BLE001
            logger.exception("Failed to refresh chat-app bindings; keeping current cache")
            return
        new_chat_to_thread: Dict[int, str] = {}
        new_thread_to_chat: Dict[str, int] = {}
        for e in entries:
            # Filter to bindings this bot serves. The API returns
            # user_telegram_bot_id as None or an integer.
            entry_bot_id = e.get("user_telegram_bot_id")
            if entry_bot_id != self.user_telegram_bot_id:
                continue
            raw_chat_id = e.get("platform_chat_id")
            if raw_chat_id is None:
                continue
            try:
                chat_id = int(raw_chat_id)
            except (TypeError, ValueError):
                continue
            thread_id = e.get("thread_id")
            if not thread_id:
                continue
            new_chat_to_thread[chat_id] = thread_id
            new_thread_to_chat[thread_id] = chat_id
        # Atomic swap (no awaits between the two assignments).
        self._bindings = new_chat_to_thread
        self._reverse_bindings = new_thread_to_chat
        self._bindings_loaded = True
        logger.debug(
            "chat-app bindings refreshed for bot=%s: %d entries",
            self.user_telegram_bot_id,
            len(new_chat_to_thread),
        )

    async def _bindings_refresh_loop(self) -> None:
        """Background task: refresh the binding cache every minute."""
        while True:
            try:
                await asyncio.sleep(_BINDING_REFRESH_INTERVAL_SECONDS)
                await self._refresh_bindings()
            except asyncio.CancelledError:
                return
            except Exception:  # noqa: BLE001
                logger.exception("bindings refresh loop tick failed")

    # =========================================================================
    # User-owned bot supervision (shared-bot only)
    # =========================================================================

    async def _user_bots_supervisor_loop(self) -> None:
        """Periodically reconcile our running set of user-owned bots with
        the API's view of registered bots. Runs only on the shared bot.
        """
        if not self.is_shared_bot:
            return
        while True:
            try:
                await self._refresh_user_bots()
            except asyncio.CancelledError:
                return
            except Exception:  # noqa: BLE001
                logger.exception("user-bot supervisor refresh failed")
            await asyncio.sleep(_USER_BOT_SUPERVISOR_INTERVAL_SECONDS)

    async def _refresh_user_bots(self) -> None:
        """Diff registered bots against the running set; start new bots,
        stop deleted ones, leave unchanged ones alone.
        """
        try:
            entries = await self.api.list_admin_telegram_bots()
        except Exception:  # noqa: BLE001
            logger.exception("Failed to list user-owned bots from API")
            return
        wanted = {int(e["id"]): e for e in entries if e.get("enabled")}
        # Stop bots that have disappeared
        for bot_id in list(self._user_bots.keys()):
            if bot_id not in wanted:
                logger.info("Stopping user-owned bot id=%s (removed)", bot_id)
                try:
                    await self._user_bots[bot_id].stop_async()
                except Exception:  # noqa: BLE001
                    logger.exception("Error stopping user-owned bot id=%s", bot_id)
                self._user_bots.pop(bot_id, None)
        # Start bots that appeared
        for bot_id, entry in wanted.items():
            if bot_id in self._user_bots:
                continue
            sub = NymeriaTelegramBot(
                api=self.api,
                bot_token=entry["bot_token"],
                user_telegram_bot_id=bot_id,
                bot_owner_user_id=entry.get("owner_user_id"),
                owns_api_client=False,
            )
            try:
                await sub.start_async()
            except Exception:  # noqa: BLE001
                logger.exception(
                    "Failed to start user-owned bot id=%s @%s",
                    bot_id,
                    entry.get("bot_username"),
                )
                continue
            self._user_bots[bot_id] = sub
            logger.info(
                "Started user-owned bot id=%s @%s",
                bot_id,
                entry.get("bot_username"),
            )
            # Heartbeat so the wizard can detect "bot is alive"
            try:
                await self.api.report_telegram_bot_seen(bot_id)
            except Exception:  # noqa: BLE001
                logger.warning("Heartbeat after start failed for bot=%s", bot_id)

    # =========================================================================
    # Async lifecycle for non-blocking bot startup (used by sub-bots)
    # =========================================================================

    async def start_async(self) -> None:
        """Build the Application and start polling, non-blocking.

        Used for user-owned bots managed by a supervisor. The shared bot
        still uses the blocking ``run()`` path because it owns the asyncio
        event loop. This method assumes it's called from inside an already-
        running event loop.
        """
        if self._application is not None:
            return  # already started
        app = (
            ApplicationBuilder()
            .token(self.bot_token)
            .rate_limiter(AIORateLimiter())
            .post_shutdown(self._post_shutdown)
            .build()
        )
        self._application = app
        self._register_handlers(app)
        await app.initialize()
        await self._post_init(app)
        await app.start()
        assert app.updater is not None, "Application.updater must be set after build()"
        await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)

    async def stop_async(self) -> None:
        """Graceful teardown — opposite of ``start_async``."""
        app = self._application
        if app is None:
            return
        try:
            if app.updater is not None:
                await app.updater.stop()
            if app.running:
                # Updates already fetched must spawn their handler tasks
                # while the app still counts as running: PTB's stop() flips
                # running=False before it drains the queue, and a task
                # spawned after that is untracked, so shutdown() would close
                # the API client under a turn. Safe here because every
                # handler is block=False (the fetcher never waits on one).
                await app.update_queue.join()
                await app.stop()
            await app.shutdown()
        finally:
            await self._cleanup_after_shutdown(close_api=self._owns_api_client)

    def _spawn_background_task(self, coro) -> asyncio.Task:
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

    async def _cleanup_after_shutdown(self, *, close_api: bool) -> None:
        await self._cancel_background_tasks()
        for bot_id, bot in list(self._user_bots.items()):
            try:
                await bot.stop_async()
            except Exception:  # noqa: BLE001
                logger.exception("Error stopping user-owned bot id=%s", bot_id)
        self._user_bots.clear()

        if close_api:
            close = getattr(self.api, "close", None)
            if close is not None:
                try:
                    await close()
                except Exception:  # noqa: BLE001
                    logger.warning("Failed to close Telegram API client", exc_info=True)
        self._application = None

    async def _post_shutdown(self, application) -> None:
        """Close Nymeria-side resources after python-telegram-bot stops."""
        await self._cleanup_after_shutdown(close_api=self._owns_api_client)

    async def _request_self_restart(self) -> None:
        """Gracefully stop polling so the process can exit and be restarted."""
        app = self._application
        if app is None:
            await self._cleanup_after_shutdown(close_api=self._owns_api_client)
            raise SystemExit(0)
        # Same drain as stop_async: let already-fetched updates spawn tracked
        # handler tasks before PTB's own stop() runs (see there).
        await app.update_queue.join()
        app.stop_running()

    async def _resolve_or_reject_update(
        self,
        update: "Update",
        *,
        require_admin: bool = False,
    ) -> Optional[str]:
        """Resolve the slash-command caller's Nymeria user_id.

        Returns ``user_id`` on success. On failure (unlinked Telegram user, or
        ``require_admin=True`` and caller isn't an admin) replies with a
        rejection and returns ``None``. The caller should ``return``
        immediately when this returns ``None``.
        """
        tg_user = update.effective_user
        if tg_user is None:
            return None

        async def _reply(msg: str) -> None:
            try:
                if update.message is not None:
                    await update.message.reply_text(msg)
                elif update.effective_chat is not None:
                    await update.effective_chat.send_message(msg)
            except Exception as e:  # noqa: BLE001
                logger.warning("Could not send rejection: %s", e)

        try:
            user_id = await self.resolve_user_id(tg_user.id)
        except PlatformResolveUnavailableError:
            await _reply(RESOLVER_UNAVAILABLE_MESSAGE)
            return None

        if user_id is None:
            await _reply(
                unlinked_sender_notice("telegram", tg_user.id, logger=logger)
            )
            return None

        if require_admin:
            try:
                me = await self.api.get_me(act_as=user_id)
                if me.get("role") != "admin":
                    await _reply("Admin only.")
                    return None
            except Exception as e:  # noqa: BLE001
                logger.warning("Admin check failed for %s: %s", user_id, e)
                await _reply("Couldn't verify permissions; try again later.")
                return None

        return user_id

    def _command_access_for(self, name: str) -> str:
        """Return the access policy for a Telegram command."""
        return TELEGRAM_COMMAND_ACCESS.get(name, COMMAND_ACCESS_LINKED)

    async def _check_command_access(
        self,
        name: str,
        update: "Update",
    ) -> bool:
        """Apply the command access policy before a handler runs."""
        access = self._command_access_for(name)
        if access == COMMAND_ACCESS_PUBLIC:
            return True
        user_id = await self._resolve_or_reject_update(
            update,
            require_admin=access == COMMAND_ACCESS_ADMIN,
        )
        return user_id is not None

    def _guarded_command(
        self,
        name: str,
        handler: Callable[[Update, ContextTypes.DEFAULT_TYPE], Coroutine[Any, Any, None]],
    ) -> Callable[[Update, ContextTypes.DEFAULT_TYPE], Coroutine[Any, Any, None]]:
        """Wrap a command handler with the central Telegram access policy."""

        async def guarded(
            update: Update,
            context: ContextTypes.DEFAULT_TYPE,
        ) -> None:
            if await self._check_command_access(name, update):
                await handler(update, context)

        return guarded

    def _chat_turn_lock(self, chat_id: int) -> asyncio.Lock:
        """The lock that serializes interactive turns within one chat.

        Handlers run as tasks (``_register_handlers``), so without this a
        chat's second message would start a second turn mid-stream. One
        lock per chat, never per bot: a long turn in one chat must not stall
        another chat, and control updates (buttons, ``/stop``, ``/fallback``,
        passthrough commands) never take it, which is the whole point.
        """
        key = int(chat_id)
        lock = self._chat_turn_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._chat_turn_locks[key] = lock
        return lock

    def _ack_if_turn_in_flight(
        self, chat_id: int, message: Any, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """React to a message that is about to wait on the chat's turn lock.

        Fire-and-forget on purpose: the caller must still take the lock
        before its first await so arrival order holds, so the reaction
        rides a background task. Nothing is sent when the chat is idle (the
        turn itself is the acknowledgement), and a failed reaction is
        logged and dropped, like every reaction.
        """
        if not self._chat_turn_lock(chat_id).locked():
            return
        message_id = getattr(message, "message_id", None)
        if message_id is None:
            return
        self._spawn_background_task(
            self._react_queued(context.bot, int(chat_id), int(message_id))
        )

    async def _react_queued(self, bot: Any, chat_id: int, message_id: int) -> None:
        try:
            await bot.set_message_reaction(
                chat_id=chat_id,
                message_id=message_id,
                reaction=QUEUED_MESSAGE_REACTION,
            )
        except Exception as e:  # noqa: BLE001 - reaction delivery is best-effort
            logger.debug(
                "Queued-message reaction on %s/%s not set: %s", chat_id, message_id, e
            )

    def _prune_stop_button_tokens(self) -> None:
        now = time.monotonic()
        expired = [
            token
            for token, record in self._stop_button_tokens.items()
            if record.expires_at <= now
        ]
        for token in expired:
            self._stop_button_tokens.pop(token, None)

    def _create_stop_button_token(
        self,
        *,
        chat_id: int,
        thread_id: str,
        nymeria_user_id: str,
        telegram_user_id: Optional[int],
    ) -> str:
        """Create an opaque callback token for a streaming stop button."""
        self._prune_stop_button_tokens()
        token = secrets.token_urlsafe(16)
        self._stop_button_tokens[token] = _StopButtonToken(
            chat_id=int(chat_id),
            thread_id=thread_id,
            nymeria_user_id=nymeria_user_id,
            telegram_user_id=telegram_user_id,
            expires_at=time.monotonic() + STOP_BUTTON_TOKEN_TTL_SECONDS,
        )
        return token

    def _prune_hook_approval_tokens(self) -> None:
        now = time.monotonic()
        expired = [
            token
            for token, record in self._hook_approval_tokens.items()
            if record.expires_at <= now
        ]
        for token in expired:
            record = self._hook_approval_tokens.pop(token, None)
            if record is not None:
                self._hook_approval_by_record.pop(record.record_id, None)

    def _pop_hook_approval_token(self, token: str) -> Optional[_HookApprovalToken]:
        record = self._hook_approval_tokens.pop(token, None)
        if record is not None:
            self._hook_approval_by_record.pop(record.record_id, None)
        return record

    def _prune_fallback_tokens(self) -> None:
        now = time.monotonic()
        expired = [
            token
            for token, record in self._fallback_tokens.items()
            if record.expires_at <= now
        ]
        for token in expired:
            record = self._fallback_tokens.pop(token, None)
            if record is not None and self._fallback_by_record.get(
                record.record_id
            ) == token:
                self._fallback_by_record.pop(record.record_id, None)

    def _pop_fallback_token(self, token: str) -> Optional[_FallbackToken]:
        record = self._fallback_tokens.pop(token, None)
        if record is not None and self._fallback_by_record.get(
            record.record_id
        ) == token:
            self._fallback_by_record.pop(record.record_id, None)
        return record

    def run(self) -> None:
        """Build the Application, register handlers, and start polling."""
        app = (
            ApplicationBuilder()
            .token(self.bot_token)
            .rate_limiter(AIORateLimiter())
            .post_init(self._post_init)
            .post_shutdown(self._post_shutdown)
            .build()
        )
        self._application = app
        self._register_handlers(app)
        app.run_polling(allowed_updates=Update.ALL_TYPES)

    async def _post_init(self, application) -> None:
        """Register command menu with Telegram and start SSE listener."""
        commands = _telegram_bot_commands_from_catalog(_service_command_catalog())
        try:
            await application.bot.set_my_commands(commands)
            logger.info(
                "Registered %d bot commands with Telegram (bot=%s)",
                len(commands),
                self.user_telegram_bot_id if not self.is_shared_bot else "shared",
            )
        except Exception as e:  # noqa: BLE001 - menu sugar must never kill startup
            # An unhandled post_init exception is fatal to run_polling and
            # crash-loops the container (seen 2026-07-19 as
            # Bot_commands_too_much); the menu is autocomplete-only.
            logger.warning("Telegram command-menu registration failed: %s", e)

        # Populate this bot's binding cache before any listener starts.
        await self._refresh_bindings()
        logger.info(
            "Loaded %d chat-app binding(s) for bot=%s",
            len(self._bindings),
            self.user_telegram_bot_id if not self.is_shared_bot else "shared",
        )

        # Start the per-bot binding refresh.
        self._spawn_background_task(self._bindings_refresh_loop())

        # The SSE listener and the user-bot supervisor live ONLY on the
        # shared bot. User-owned bots receive autonomous events via the
        # shared bot dispatching to their `_handle_sse_event`.
        if self.is_shared_bot:
            self._start_health_heartbeat()
            self._spawn_background_task(self._api_sse_listener())
            self._spawn_background_task(self._user_bots_supervisor_loop())

    def _start_health_heartbeat(self) -> None:
        if self._health_task is not None and not self._health_task.done():
            return
        self._health_task = self._spawn_background_task(self._health_heartbeat_loop())

    async def _health_heartbeat_loop(self) -> None:
        """Publish health only while polling and the Nymeria API are usable."""
        while True:
            try:
                app = self._application
                updater = getattr(app, "updater", None) if app is not None else None
                app_running = bool(getattr(app, "running", False))
                polling_running = bool(getattr(updater, "running", False))
                api_ok = await self.api.health()
                write_service_heartbeat(
                    "telegram-bot",
                    status="ok" if api_ok and app_running and polling_running else "unhealthy",
                    details={
                        "api_ok": api_ok,
                        "app_running": app_running,
                        "polling_running": polling_running,
                        "user_bot_count": len(self._user_bots),
                    },
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Telegram health heartbeat failed", exc_info=True)
            await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)

    def _register_handlers(self, app) -> None:
        """Register all command and message handlers.

        Two names are in play per row and they are NOT the same thing. The
        registered name is what a Telegram user types, so it tracks the "/"
        menu, which `_telegram_command_name` derives from each command's first
        single-token alias; backlog #131 deliberately kept those aliases first
        so no menu entry was renamed by the rename wave. The relay string
        inside each handler is the BACKEND path, and that one always speaks the
        canon spelling: `tools list core`, not the `tools core` alias.

        Consequences worth knowing before editing a row: a name registered
        here wins over the catch-all, answers a BARE invocation in a group
        (the catch-all needs an @mention or a reply), and is the only kind of
        name `TELEGRAM_COMMAND_ACCESS` can pre-gate. So a legacy spelling stays
        registered even after its menu entry folded away (`tasks`, the four
        `tools_*` filters): dropping it would quietly change group behavior
        for a command that still works.

        Every handler is registered ``block=False``: python-telegram-bot's
        update fetcher otherwise awaits a handler before dequeuing the next
        update, and a chat turn runs INSIDE its handler, so a parked consent
        prompt, the Stop button, ``/stop`` and every other chat on this bot
        waited for the turn to end (2026-10-26: a ``/fallback deny`` could
        never beat the 180s auto-swap). Per-chat ordering comes from
        ``_chat_turn_lock`` on the turn-running paths, not from the fetcher.
        ``tests/test_telegram_update_concurrency.py`` gates both.
        """
        def command(name: str, handler) -> None:
            app.add_handler(
                CommandHandler(name, self._guarded_command(name, handler), block=False)
            )

        # Chat commands
        command("ask", self._cmd_ask)
        command("stop", self._cmd_stop)
        command("clear", self._cmd_clear)
        command("compact", self._cmd_compact)
        command("thread", self._cmd_thread)
        command("status", self._cmd_status)
        command("model", self._cmd_model)
        command("models", self._cmd_models)
        command("think", self._cmd_think)
        command("context", self._cmd_context)
        command("tasks", self._cmd_tasks)
        command("export", self._cmd_export)
        command("restart", self._cmd_restart)
        command("showtools", self._cmd_showtools)
        command("help", self._cmd_help)
        command("start", self._cmd_start)

        # TODO commands
        command("todo_add", self._cmd_todo_add)
        command("todo_list", self._cmd_todo_list)
        command("todo_edit", self._cmd_todo_edit)
        command("todo_schedule", self._cmd_todo_schedule)
        command("todo_repeat", self._cmd_todo_repeat)
        command("todo_complete", self._cmd_todo_complete)
        command("todo_delete", self._cmd_todo_delete)

        # Lifecycle-hook commands (single /hooks token; subcommands ride as
        # args and the backend longest-prefix path match routes them). The
        # family was /hook before it took the industry plural; both resolve.
        command("hooks", self._cmd_hook)
        command("hook", self._cmd_hook)

        # LLM fallback-consent commands (single /fallback token, same backend
        # path-match routing; the consent prompt copy advertises these, so
        # they must resolve here and not fall into Telegram's silent drop of
        # unregistered slash commands).
        command("fallback", self._cmd_fallback)

        # Settings commands (the /config family folded into /settings in
        # backlog #131; these three names are what the "/" menu now shows, and
        # every old /config_* spelling still resolves through the catch-all).
        command("settings", self._cmd_settings)
        command("settings_get", self._cmd_settings_get)
        command("settings_set", self._cmd_settings_set)

        # Env commands
        command("env_show", self._cmd_env_show)
        command("env_set", self._cmd_env_set)

        # Tools commands. The four filter spellings folded into `tools list`
        # in backlog #131 and each now relays its filter VALUE, which is more
        # than the backend alias can do (an alias substitutes a path, it cannot
        # inject a value, so /tools core alone renders the enabled view).
        command("tools_list", self._cmd_tools_list)
        command("tools_core", self._cmd_tools_core)
        command("tools_optional", self._cmd_tools_optional)
        command("tools_enabled", self._cmd_tools_enabled)
        command("tools_search", self._cmd_tools_search)
        command("tools_category", self._cmd_tools_category)
        command("tools_enable", self._cmd_tools_enable)
        command("tools_disable", self._cmd_tools_disable)

        # Memory commands
        command("memory_list", self._cmd_memory_list)
        command("memory_save", self._cmd_memory_save)
        command("memory_forget", self._cmd_memory_forget)
        command("memory_search", self._cmd_memory_search)

        # Notepad commands
        command("notepad_read", self._cmd_notepad_read)
        command("notepad_write", self._cmd_notepad_write)
        command("notepad_clear", self._cmd_notepad_clear)

        # Chat-app binding commands
        command("bind", self._cmd_bind)
        command("threads", self._cmd_threads)
        command("switch", self._cmd_switch)
        # The industry word for the same thing; without it `/resume x` falls
        # to the passthrough, which cannot move this chat's binding.
        command("resume", self._cmd_switch)
        command("new", self._cmd_new)
        command("unbind", self._cmd_unbind)

        # Callback query handlers (stop button, hook-approval buttons,
        # fallback-consent Swap/Don't-swap and Revert buttons)
        app.add_handler(
            CallbackQueryHandler(self._on_stop_button, pattern=r"^stop:", block=False)
        )
        app.add_handler(
            CallbackQueryHandler(
                self._on_hook_approval_button, pattern=r"^hkap:", block=False
            )
        )
        app.add_handler(
            CallbackQueryHandler(
                self._on_fallback_prompt_button, pattern=r"^fbap:", block=False
            )
        )
        app.add_handler(
            CallbackQueryHandler(
                self._on_fallback_revert_button, pattern=r"^fbrv:", block=False
            )
        )

        # Plain text messages, photos, document uploads, voice notes, and
        # audio files (DMs and replies-to-bot in groups). Captions on
        # photos/documents are surfaced via update.message.caption inside
        # the handler; voice/audio is transcribed via the backend STT.
        app.add_handler(MessageHandler(
            (filters.TEXT | filters.PHOTO | filters.Document.ALL
             | filters.VOICE | filters.AUDIO) & ~filters.COMMAND,
            self._on_message,
            block=False,
        ))

        # Catch-all backend passthrough for every command WITHOUT a native
        # CommandHandler above. Must be registered after them: within a
        # handler group the first match wins, so the named handlers keep
        # their behavior and only unclaimed commands land here. Without
        # this, Telegram silently drops unregistered slash commands while
        # the "/" menu advertises the full backend catalog.
        app.add_handler(
            MessageHandler(filters.COMMAND, self._on_unregistered_command, block=False)
        )

        # Emoji reactions (message_reaction updates already arrive because
        # polling requests Update.ALL_TYPES). Registered unconditionally; the
        # TELEGRAM_REACTION_TRIGGER_ENABLED toggle gates inside the handler.
        app.add_handler(MessageReactionHandler(
            self._on_message_reaction,
            message_reaction_types=MessageReactionHandler.MESSAGE_REACTION_UPDATED,
            block=False,
        ))

        # Error handler
        app.add_error_handler(self._error_handler)

    # =========================================================================
    # Helpers
    # =========================================================================

    async def _send_html(
        self,
        chat_id: int,
        text: str,
        context: Optional[ContextTypes.DEFAULT_TYPE] = None,
        **kwargs,
    ) -> Message:
        """Send a message with HTML parse mode, falling back to plain text.

        If ``context`` is omitted, the bot is taken from ``self._application``
        so background tasks (e.g. the autonomous SSE listener) can use this
        helper without a Telegram update context.
        """
        if context is not None:
            bot = context.bot
        elif self._application is not None:
            bot = self._application.bot
        else:
            raise RuntimeError("Application not initialized")
        try:
            return await bot.send_message(
                chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, **kwargs
            )
        except BadRequest:
            # HTML parsing failed — send as plain text
            # Strip HTML tags for readable fallback
            plain = re.sub(r"<[^>]+>", "", text)
            return await bot.send_message(
                chat_id=chat_id, text=plain or text, **kwargs
            )

    async def _edit_html(
        self, msg: Message, text: str, **kwargs
    ) -> None:
        """Edit a message with HTML parse mode, falling back to plain text.

        Flood control (``RetryAfter``) is retried ONCE after the advertised
        wait: a segment's final flush is an edit carrying its tail, so
        dropping it would leave the bubble at its last progressive snapshot.
        """
        for attempt in range(2):
            try:
                await msg.edit_text(text=text, parse_mode=ParseMode.HTML, **kwargs)
            except BadRequest as e:
                if "message is not modified" in str(e).lower():
                    return
                if "can't parse" in str(e).lower():
                    plain = re.sub(r"<[^>]+>", "", text)
                    try:
                        await msg.edit_text(text=plain or text, **kwargs)
                    except BadRequest:
                        pass  # HTML fallback to plain text already handled above
                # Other BadRequest (message too old, etc.): ignore
            except RetryAfter as e:
                _retry_value: Any = e.retry_after
                _retry_secs = _retry_value.total_seconds() if hasattr(_retry_value, "total_seconds") else _retry_value
                await asyncio.sleep(float(_retry_secs))
                if attempt == 0:
                    continue
            except TimedOut:
                pass  # timeout during retry-after wait is benign
            return

    async def _send_file_attachment(
        self,
        chat_id: int,
        file_path: str,
        context: Optional[ContextTypes.DEFAULT_TYPE] = None,
    ) -> bool:
        """Download a workspace file and send it to the Telegram chat.

        Every failure (download refused, Telegram timeout, rate limit) is
        logged AND surfaced to the chat as a one-line notice naming the
        file: callers discard the return value, and the agent's reply has
        typically says "attached above" regardless, so without the notice
        the user is the only one who never learns the file did not arrive.
        The bot is resolved before the download so the notice has somewhere
        to go; with no bot at all this raises RuntimeError up front (the
        old code raised the same error after a successful download).
        """
        if context is not None:
            bot = context.bot
        elif self._application is not None:
            bot = self._application.bot
        else:
            raise RuntimeError("Application not initialized")
        result = await self.api.download_workspace_file(file_path)
        if result is None:
            # Refused by the API (missing, outside the workspace, or over the
            # Telegram size cap): a resend would fail the same way, so the
            # notice must not suggest one.
            logger.warning("Failed to send file attachment %s: download refused", file_path)
            await self._notify_attachment_failed(
                bot, chat_id, Path(file_path).name or file_path, resend_hint=False
            )
            return False
        raw_bytes, filename, content_type = result
        buf = io.BytesIO(raw_bytes)
        buf.name = filename
        try:
            if content_type.startswith("image/") and len(raw_bytes) < 10 * 1024 * 1024:
                await bot.send_photo(chat_id=chat_id, photo=buf, caption=filename)
            else:
                await bot.send_document(chat_id=chat_id, document=buf, caption=filename)
            return True
        except RetryAfter as e:
            _retry_value: Any = e.retry_after
            _retry_secs = _retry_value.total_seconds() if hasattr(_retry_value, "total_seconds") else _retry_value
            logger.warning("Failed to send file attachment %s: rate limited (%ss)", file_path, _retry_secs)
            await asyncio.sleep(float(_retry_secs))
            await self._notify_attachment_failed(bot, chat_id, filename)
            return False
        except Exception as e:
            logger.warning("Failed to send file attachment %s: %s", file_path, e)
            await self._notify_attachment_failed(bot, chat_id, filename)
            return False

    @staticmethod
    async def _notify_attachment_failed(
        bot: Any, chat_id: int, name: str, *, resend_hint: bool = True
    ) -> None:
        """Best-effort one-line notice that a file did not make it into the
        chat, naming it as the send would have (``filename`` from the API,
        which may come from content-disposition rather than the path). Plain
        text (no parse mode) so a filename can never break the markup; a
        failure here is logged and swallowed because the caller has already
        lost the attachment and must not lose the reply as well."""
        text = (
            f"(Attachment failed to send: {name}. Ask me to resend it.)"
            if resend_hint
            else f"(Attachment could not be sent: {name}.)"
        )
        try:
            await bot.send_message(chat_id=chat_id, text=text)
        except Exception as e:  # noqa: BLE001 - notice is best-effort
            logger.warning("Failed to post attachment-failure notice for %s: %s", name, e)

    def _parse_args(self, context: ContextTypes.DEFAULT_TYPE) -> str:
        """Get the text after the command."""
        return " ".join(context.args) if context.args else ""

    async def _send_backend_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        command_path: str,
        *,
        require_admin: bool = False,
    ) -> None:
        """Execute a global backend command and relay its markdown result."""
        user_id = await self._resolve_or_reject_update(
            update,
            require_admin=require_admin,
        )
        if user_id is None:
            return
        if update.effective_chat is None or update.message is None:
            return
        args = self._parse_args(context)
        raw_command = f"/{command_path}"
        if args:
            raw_command += f" {args}"
        await self._forward_command(
            update.message,
            context,
            raw_command,
            chat_id=update.effective_chat.id,
            user_id=user_id,
        )

    async def _forward_command(
        self,
        message: Message,
        context: ContextTypes.DEFAULT_TYPE,
        raw_command: str,
        *,
        chat_id: int,
        user_id: str,
    ) -> bool:
        """Run a backend command typed as ``message`` and relay its result.

        The one Telegram door to ``forward_backend_command`` (whose return
        value this passes on), so the named handlers and the catch-all share
        its hygiene: a command whose message carried a secret has that
        message deleted.
        """

        async def send(markdown: str) -> None:
            for chunk in split_message(markdown, TELEGRAM_TEXT_LIMIT):
                await context.bot.send_message(chat_id=chat_id, text=chunk)

        async def delete_invoking_message() -> bool:
            # Telegram lets a bot delete an incoming message in a private
            # chat (for 48 hours); in a group only an admin bot may, and a
            # refusal raises, which the helper turns into a notice.
            return await message.delete()

        return await forward_backend_command(
            self.api,
            raw_command,
            thread_id=self.resolve_thread_id_for_chat(chat_id),
            user_id=user_id,
            surface="telegram",
            chat_private=is_private_chat_id(chat_id),
            send=send,
            logger=logger,
            delete_invoking_message=delete_invoking_message,
        )

    async def _on_unregistered_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Generic backend passthrough for commands with no native handler.

        Telegram silently drops a command update no ``CommandHandler``
        claims, so before this handler existed a typo (``/provder``) and
        most of the backend catalog (``/provider``, ``/skills``, ...)
        produced nothing at all, while the "/" autocomplete menu advertised
        them. Registered LAST in the group: the native handlers keep
        winning, and everything else forwards to the backend command
        service, which owns unknown-command copy ("Did you mean ...") and
        every gate (admin, blocked surfaces). ``chat_stream`` commands
        (``/skill``, ``/quick``, ...) fall through to the normal chat
        stream, matching the Slack/WhatsApp/Teams generic passthrough.
        """
        if update.message is None or update.effective_chat is None:
            return
        text = (update.message.text or "").strip()
        if not text.startswith("/"):
            return
        first, _, remainder = text.partition(" ")
        addressed = False
        if "@" in first:
            # "/status@nymeria_bot" in groups: answer only when addressed to
            # this bot (or when the suffix is empty/unknowable).
            name, _, target_bot = first.partition("@")
            bot_username = getattr(context.bot, "username", "") or ""
            if target_bot and bot_username and target_bot.casefold() != bot_username.casefold():
                return
            addressed = bool(target_bot)
            first = name
        raw_command = f"{first} {remainder}".strip()

        # In groups, claim only commands explicitly addressed to this bot
        # (@suffix) or sent as a reply to it, mirroring _on_message's gate:
        # a catch-all that answered every bare "/othercmd" would collide
        # with other bots sharing the chat. DMs keep the full passthrough.
        # The one exception is `/auth` (and its menu spellings, `/auth_set`
        # and so on), this harness's own credential
        # command: whatever follows it in a group has been shown to the
        # room, so it must be answered (refused, reported as exposed and
        # deleted where the bot may) rather than left standing in silence.
        if (
            update.effective_chat.type != "private"
            and not addressed
            and not _AUTH_COMMAND.fullmatch(first)
        ):
            reply = update.message.reply_to_message
            if not (reply and reply.from_user and reply.from_user.id == context.bot.id):
                return

        user_id = await self._resolve_or_reject_update(update)
        if user_id is None:
            return
        chat_id = update.effective_chat.id
        if await self._forward_command(
            update.message, context, raw_command, chat_id=chat_id, user_id=user_id
        ):
            return
        # Chat-stream commands ride the normal chat path, so they carry the
        # same platform_origin as _on_message: omitting it CLEARS the
        # per-thread origin registry (chat.py::_apply_platform_origin) and
        # would kill the emoji-reaction path for exactly these turns.
        message_id = getattr(update.message, "message_id", None)
        # Only the chat-stream fall-through takes the chat's turn lock: the
        # passthrough above must answer while a turn is in flight.
        self._ack_if_turn_in_flight(chat_id, update.message, context)
        async with self._chat_turn_lock(chat_id):
            thread_id = self.resolve_thread_id_for_chat(chat_id)
            await self._stream_to_chat(
                chat_id=chat_id,
                message=raw_command,
                thread_id=thread_id,
                user_id=user_id,
                context=context,
                telegram_user_id=update.effective_user.id if update.effective_user else None,
                platform_origin={
                    "platform": "telegram",
                    "channel_id": str(chat_id),
                    "message_id": str(message_id),
                    "kind": "message",
                } if message_id is not None else None,
                invoking_message=update.message,
            )

    def _set_local_binding(self, chat_id: int, thread_id: str) -> None:
        """Update this bot's in-memory chat<->thread maps after an API move."""
        chat_id = int(chat_id)
        for existing_thread_id, existing_chat_id in list(self._reverse_bindings.items()):
            if existing_chat_id == chat_id and existing_thread_id != thread_id:
                self._reverse_bindings.pop(existing_thread_id, None)
        self._bindings[chat_id] = thread_id
        self._reverse_bindings[thread_id] = chat_id

    def _get_cached_thread_choices(self, chat_id: int) -> Optional[List[dict]]:
        cached = self._thread_picker_cache.get(int(chat_id))
        if cached is None:
            return None
        expires_at, threads = cached
        if time.monotonic() >= expires_at:
            self._thread_picker_cache.pop(int(chat_id), None)
            return None
        return threads

    def _cache_thread_choices(self, chat_id: int, threads: List[dict]) -> List[dict]:
        choices = threads[:THREAD_PICKER_LIMIT]
        self._thread_picker_cache[int(chat_id)] = (
            time.monotonic() + THREAD_PICKER_CACHE_TTL_SECONDS,
            choices,
        )
        return choices

    def _format_thread_choices(
        self,
        threads: List[dict],
        current_thread_id: str,
        *,
        own_thread_id: Optional[str] = None,
        heading: str = "Switchable Threads",
        hint: str = "Use /switch 2 or /switch thread title.",
    ) -> str:
        lines = [f"<b>{escape_html(heading)}</b>"]
        for index, thread in enumerate(threads[:THREAD_PICKER_LIMIT], start=1):
            thread_id = str(thread.get("thread_id") or "")
            title = _thread_title(thread)
            marker = " <i>(this chat's own thread)</i>" if thread_id == own_thread_id else ""
            if thread_id == current_thread_id:
                marker += " <i>(current)</i>"
            lines.append(
                f"{index}. {escape_html(title[:80])}{marker}\n"
                f"   <code>{escape_html(thread_id)}</code>"
            )
        if len(threads) > THREAD_PICKER_LIMIT:
            lines.append(f"\n<i>Showing {THREAD_PICKER_LIMIT} of {len(threads)}</i>")
        lines.append(f"\n<i>{escape_html(hint)}</i>")
        return "\n".join(lines)

    # =========================================================================
    # Streaming chat dispatcher
    # =========================================================================

    class _ChatSSEHandler:
        """SSE event handler for Telegram interactive chat.

        Implements :class:`~triggers.sse_consumer.SSEEventHandler` and
        owns the per-stream buffer, progressive-edit, and typing state.
        """

        EDIT_INTERVAL = 1.5  # seconds between message edits

        def __init__(
            self,
            bot: "NymeriaTelegramBot",
            chat_id: int,
            thread_id: str,
            user_id: str,
            telegram_user_id: Optional[int],
            context: ContextTypes.DEFAULT_TYPE,
            invoking_message: Optional[Message] = None,
        ) -> None:
            self._bot = bot
            self._chat_id = chat_id
            self._thread_id = thread_id
            self._user_id = user_id
            self._telegram_user_id = telegram_user_id
            self._context = context
            self._invoking_message = invoking_message

            self._text_buffer = ""
            self._current_msg: Optional[Message] = None
            self._stop_button_msg: Optional[Message] = None
            self._last_edit = 0.0
            self._first_msg_sent = False
            # Full response text across all flushes (no tool-call footers),
            # kept for the optional voice-note reply after the stream ends.
            self._full_response = ""
            # An error event mid-stream means _full_response is a truncated
            # non-answer; the voice reply is skipped in that case.
            self._saw_error = False
            # Set by the reply_suppressed event (the react tool asked to hide
            # this turn's reply text); drops the buffer and the voice reply.
            self._reply_suppressed = False

            self._typing_task: Optional[asyncio.Task] = asyncio.create_task(
                self._keep_typing()
            )

        def cleanup(self) -> None:
            if self._typing_task:
                self._typing_task.cancel()

        async def delete_invoking_message(self) -> bool:
            """Delete the user's message this stream answers.

            Raises when Telegram refuses (in a group the bot must be an
            admin allowed to delete messages).
            """
            if self._invoking_message is None:
                return False
            return await self._invoking_message.delete()

        # -- internal helpers -------------------------------------------------

        async def _keep_typing(self) -> None:
            while True:
                try:
                    await self._context.bot.send_chat_action(
                        chat_id=self._chat_id, action=ChatAction.TYPING
                    )
                except Exception:
                    logger.debug("Failed to send typing indicator")
                await asyncio.sleep(4)

        async def flush_text(self, final: bool = False) -> None:
            if self._reply_suppressed:
                self._text_buffer = ""
                if final:
                    await self._remove_stop_button()
                    self._current_msg = None
                return
            if not self._text_buffer:
                if final:
                    self._current_msg = None
                return

            raw_chunks = (
                split_message(self._text_buffer, TELEGRAM_SAFE_CHUNK_LENGTH)
                if final
                else [self._text_buffer]
            )

            try:
                for idx, raw_chunk in enumerate(raw_chunks):
                    display = markdown_to_html(raw_chunk)
                    if len(display) > TELEGRAM_TEXT_LIMIT:
                        logger.debug(
                            "Formatted Telegram chunk exceeded %d chars; splitting formatted text",
                            TELEGRAM_TEXT_LIMIT,
                        )
                        display_chunks = split_message(display, TELEGRAM_SAFE_CHUNK_LENGTH)
                    else:
                        display_chunks = [display]

                    for sub_idx, display_chunk in enumerate(display_chunks):
                        is_first_piece = idx == 0 and sub_idx == 0
                        if self._current_msg is not None and is_first_piece:
                            await self._bot._edit_html(self._current_msg, display_chunk)
                            self._last_edit = time.monotonic()
                            continue

                        reply_markup = None
                        if not self._first_msg_sent:
                            stop_token = self._bot._create_stop_button_token(
                                chat_id=self._chat_id,
                                thread_id=self._thread_id,
                                nymeria_user_id=self._user_id,
                                telegram_user_id=self._telegram_user_id,
                            )
                            reply_markup = InlineKeyboardMarkup([[
                                InlineKeyboardButton(
                                    "\u23f9 Stop",
                                    callback_data=f"stop:{stop_token}",
                                )
                            ]])
                        self._current_msg = await self._bot._send_html(
                            self._chat_id, display_chunk, self._context,
                            reply_markup=reply_markup,
                        )
                        if reply_markup is not None:
                            self._stop_button_msg = self._current_msg
                        self._first_msg_sent = True
                        self._last_edit = time.monotonic()
            except Exception:
                logger.warning(
                    "Telegram flush failed for %d chars; retrying as plain chunks",
                    len(self._text_buffer),
                    exc_info=True,
                )
                for raw_chunk in split_message(self._text_buffer, TELEGRAM_SAFE_CHUNK_LENGTH):
                    try:
                        self._current_msg = await self._context.bot.send_message(
                            chat_id=self._chat_id, text=raw_chunk
                        )
                        self._first_msg_sent = True
                        self._last_edit = time.monotonic()
                    except Exception:
                        logger.warning(
                            "Telegram plain chunk send failed (%d chars)",
                            len(raw_chunk),
                            exc_info=True,
                        )

            if final:
                await self._remove_stop_button()
                self._text_buffer = ""
                self._current_msg = None

        async def _remove_stop_button(self) -> None:
            button_msg = self._stop_button_msg or self._current_msg
            if button_msg:
                try:
                    await button_msg.edit_reply_markup(reply_markup=None)
                except Exception:
                    logger.debug("Failed to remove stop button from message")
            self._stop_button_msg = None

        # -- SSEEventHandler callbacks ----------------------------------------

        async def on_thinking(self) -> None:
            pass  # typing indicator already running via _keep_typing

        async def on_response_chunk(self, content: str) -> None:
            if self._reply_suppressed:
                return
            self._text_buffer += content
            self._full_response += content
            if len(self._text_buffer) > TELEGRAM_SAFE_CHUNK_LENGTH:
                await self.flush_text(final=True)
            elif time.monotonic() - self._last_edit >= self.EDIT_INTERVAL:
                await self.flush_text()

        async def on_reply_suppressed(self) -> None:
            # The react tool asked to hide the reply: drop the pending buffer
            # and ignore any later response text (already-sent bubbles stay).
            self._reply_suppressed = True
            self._text_buffer = ""

        async def on_compacting(self, message: str) -> None:
            try:
                await self._bot._send_html(
                    self._chat_id,
                    f"<i>{escape_html(message)}</i>",
                    self._context,
                )
            except Exception as e:
                logger.warning(f"Failed to send compacting status: {e}")

        async def on_compacted(
            self,
            summary: str,
            messages_removed: int,
            title: str = "Context compacted",
        ) -> None:
            try:
                await self._bot._send_html(
                    self._chat_id,
                    format_compaction_notice_html(
                        summary, messages_removed, title=title,
                    ),
                    self._context,
                )
            except Exception as e:
                logger.warning(f"Failed to send compaction notice: {e}")

        async def on_tool_call(
            self,
            name: str,
            args: Dict[str, Any],
            call_id: str,
            count: int,
        ) -> None:
            await self.flush_text(final=True)
            show_tools = self._bot._show_tool_calls.get(self._chat_id, False)
            if show_tools:
                tool_text = format_tool_call_html(name, args)
                try:
                    await self._bot._send_html(self._chat_id, tool_text, self._context)
                except Exception as e:
                    logger.warning(f"Failed to send tool call: {e}")

        async def on_tool_result(
            self,
            call_id: str,
            result: str,
            attachments: List[str],
        ) -> None:
            show_tools = self._bot._show_tool_calls.get(self._chat_id, False)
            if show_tools:
                result_text = format_tool_result_html(result)
                try:
                    await self._bot._send_html(self._chat_id, result_text, self._context)
                except Exception as e:
                    logger.warning(f"Failed to send tool result: {e}")
            for attach_path in attachments:
                await self._bot._send_file_attachment(
                    self._chat_id, attach_path, self._context,
                )

        async def on_tool_reload(self, tools: List[str], ttl: str) -> None:
            names = ", ".join(tools) if tools else "tools"
            try:
                await self._bot._send_html(
                    self._chat_id,
                    f"<i>⚙️ Tool Binding: <b>{names}</b> ({ttl})</i>",
                    self._context,
                )
            except Exception as e:
                logger.warning(f"Failed to send tool reload message: {e}")

        async def on_workspace_artifact(self, path: str) -> None:
            await self._bot._send_file_attachment(
                self._chat_id, path, self._context,
            )

        async def on_auth_prompt(self, event: Dict[str, Any]) -> None:
            # Own message, never part of the response buffer: a voice reply
            # must not read a one-time credential link aloud.
            await self._bot._announce_auth_prompt(
                self._chat_id, event, context=self._context
            )

        async def on_dispatched(self, event: Dict[str, Any]) -> None:
            # The prompt went to another thread: the ack is this chat's whole
            # reply (the consumer renders nothing more of the stream). Its
            # own message, so a swipe-reply to it routes to that thread like
            # a reply to one of the thread's notifications; no Stop button,
            # since the turn runs on a thread this chat does not own, and
            # not in the response buffer, so no voice note reads it out.
            await self.flush_text(final=True)
            self._first_msg_sent = True
            sent = await self._context.bot.send_message(
                chat_id=self._chat_id, text=format_dispatched_ack(event)
            )
            self._bot._notification_routes.remember(
                (self._chat_id, sent.message_id), dispatched_target_thread_id(event)
            )

        async def on_provider_fallback(self, event: Dict[str, Any]) -> None:
            # Applied model swap mid-turn: notice + inline Revert button.
            await self._bot._send_fallback_swap_notice(
                self._chat_id, self._thread_id, event
            )

        async def on_fallback_hold_reclaimed(self, event: Dict[str, Any]) -> None:
            # Primary reclaim (#439): an offer carries Revert, an end does not.
            await self._bot._send_fallback_reclaim_notice(
                self._chat_id, self._thread_id, event
            )

        async def on_error(self, content: str) -> None:
            self._saw_error = True
            try:
                await self._context.bot.send_message(
                    chat_id=self._chat_id,
                    text=f"Sorry, I encountered an error: {content}",
                )
            except Exception:
                logger.warning("Failed to send error notification to Telegram", exc_info=True)

        async def on_iteration_limit(self, content: str) -> None:
            try:
                await self._context.bot.send_message(
                    chat_id=self._chat_id, text=f"⚠️ {content}"
                )
            except Exception:
                logger.warning("Failed to send iteration-limit warning to Telegram", exc_info=True)

        async def on_turn_rewound(self, content: str) -> None:
            # A provider refusal was rewound server-side (backlog #105).
            try:
                await self._context.bot.send_message(
                    chat_id=self._chat_id, text=content
                )
            except Exception:
                logger.warning("Failed to send turn-rewound notice to Telegram", exc_info=True)

        async def on_done(self, tool_call_count: int) -> None:
            if self._reply_suppressed:
                await self.flush_text(final=True)
                return
            if tool_call_count and self._text_buffer:
                self._text_buffer += f"\n\n_Tool calls: {tool_call_count}_"
            elif tool_call_count and self._current_msg:
                try:
                    old_text = self._current_msg.text or ""
                    await self._current_msg.edit_text(
                        text=old_text + f"\n\nTool calls: {tool_call_count}"
                    )
                except Exception:
                    logger.debug("Failed to edit Telegram message with tool-call footer")
            await self.flush_text(final=True)

        async def on_stream_end(self, tool_call_count: int) -> None:
            if self._reply_suppressed:
                return
            if self._text_buffer:
                if tool_call_count:
                    self._text_buffer += f"\n\n_Tool calls: {tool_call_count}_"
                await self.flush_text(final=True)

    async def _stream_to_chat(
        self,
        chat_id: int,
        message: str,
        thread_id: str,
        user_id: str,
        context: ContextTypes.DEFAULT_TYPE,
        attachments: Optional[List[Dict[str, Any]]] = None,
        telegram_user_id: Optional[int] = None,
        voice_reply: bool = False,
        platform_origin: Optional[Dict[str, Any]] = None,
        is_self_invoke: bool = False,
        trigger_override: Optional[str] = None,
        source: Optional[str] = None,
        source_label: Optional[str] = None,
        publish_autonomous_events: Optional[bool] = None,
        invoking_message: Optional[Message] = None,
        require_mention: bool = False,
    ) -> None:
        """Stream SSE chat events to a Telegram chat with progressive editing.

        Text segments are sent as separate messages at tool boundaries,
        giving natural visual separation via Telegram's chat bubbles.
        ``voice_reply=True`` (set when the user sent a voice message) also
        sends the final response as a voice note, best-effort.

        ``platform_origin`` stamps the turn's originating Telegram message
        for the ``react`` tool; the self-invoke kwargs are set by the
        reaction trigger (``_on_message_reaction``), which dispatches its
        synthetic prompt through this same path with
        ``publish_autonomous_events=False`` so the interactive stream
        rendered here is the turn's only delivery.

        ``invoking_message`` is the user's message behind ``message``: the
        backend refuses text that is really a command carrying a secret
        (``/ask /auth set ...``, a photo captioned with one), and the bot
        then deletes that message if it may.

        ``require_mention`` (a router chat, ``_is_unbound_private_chat``)
        has the backend refuse a message whose leading ``@thread`` resolves
        to nothing instead of running it on this chat's own thread. A
        dispatched prompt's stream is handed to a background task after the
        ack (``spawn_task``) so the target turn's credential and approval
        prompts still reach this chat while its turn lock is free.
        """
        router_kwargs = {"require_mention": True} if require_mention else {}
        handler = self._ChatSSEHandler(
            self,
            chat_id,
            thread_id,
            user_id,
            telegram_user_id,
            context,
            invoking_message=invoking_message,
        )
        if trigger_override is None and voice_reply:
            trigger_override = (
                "The user sent this as a voice message; your reply will also "
                "be spoken aloud as a voice note, so keep it conversational."
            )
        streamed_ok = False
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
            streamed_ok = True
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
                    trigger_override=trigger_override,
                    attachments=attachments,
                    force_unsupported_attachments=bool(attachments),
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
                    response += f"\n\nTool calls: {tc}"
                for chunk in split_message(response, 4096):
                    await context.bot.send_message(chat_id=chat_id, text=chunk)
                if voice_reply:
                    await self._send_voice_reply(
                        chat_id, data.get("response", ""), user_id, context
                    )
            except Exception as e2:
                logger.error(f"Sync fallback also failed: {e2}", exc_info=True)
                try:
                    await context.bot.send_message(
                        chat_id=chat_id, text=f"Error: {e2}"
                    )
                except Exception:
                    logger.warning("Failed to send last-resort error notification to Telegram", exc_info=True)
        finally:
            handler.cleanup()
        # Outside the try block: a voice-send hiccup must never trip the
        # sync fallback into re-running the whole turn. Skipped after a
        # mid-stream error event: _full_response would be a truncated
        # non-answer delivered right after an error notice. Also skipped
        # when the react tool suppressed the reply (voice would leak it).
        if (
            voice_reply
            and streamed_ok
            and not handler._saw_error
            and not handler._reply_suppressed
        ):
            await self._send_voice_reply(
                chat_id, handler._full_response, user_id, context
            )

    async def _send_voice_reply(
        self,
        chat_id: int,
        response_text: str,
        user_id: str,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Speak the final response as a Telegram voice note (best-effort).

        The text reply has already been delivered, so every failure here only
        logs: a missing TTS provider (503) must not degrade text chat.
        """
        spoken = strip_markdown_for_speech(response_text or "")
        if not spoken:
            return
        try:
            await context.bot.send_chat_action(
                chat_id=chat_id, action=ChatAction.RECORD_VOICE
            )
        except Exception:
            logger.debug("Failed to send record-voice indicator")
        try:
            audio, content_type = await self.api.synthesize_speech(
                spoken, voice_note=True, user_id=user_id
            )
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 503:
                logger.info("Voice reply skipped: no TTS provider configured")
            else:
                logger.warning(f"Voice reply synthesis failed: {e}")
            return
        except Exception as e:
            logger.warning(f"Voice reply synthesis failed: {e}")
            return
        if not audio:
            return

        mime = (content_type or "").split(";")[0].strip().lower()
        filename = "reply.ogg" if mime in ("audio/ogg", "audio/opus") else "reply.mp3"
        try:
            if is_voice_message_mime(content_type):
                try:
                    await context.bot.send_voice(chat_id=chat_id, voice=audio)
                    return
                except Exception:
                    # Some recipients block voice messages (privacy setting);
                    # an audio file is the closest fallback.
                    logger.info("send_voice failed; retrying as audio file", exc_info=True)
            await context.bot.send_audio(
                chat_id=chat_id, audio=audio, filename=filename, title="Nymeria"
            )
        except Exception as e:
            logger.warning(f"Failed to send voice reply to Telegram: {e}")


    # =========================================================================
    # Chat Commands
    # =========================================================================

    async def _cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /start — Telegram's default entry point.

        Deep-link payloads (passed by the desktop wizard's ``t.me/<bot>?start=...``
        URLs) get dispatched here:

          * ``/start link_<code>`` — claim a self-service Telegram-account link
            code so the user becomes a recognized Nymeria account on this bot.
          * ``/start bind_<code>`` — claim a thread-bind code, attaching the
            current Telegram chat to a desktop thread.

        With no payload, behave as the original welcome message.
        """
        if update.message is None:
            return
        args = context.args or []
        if args:
            payload = args[0]
            if payload.startswith("link_"):
                await self._handle_link_payload(update, payload[len("link_"):])
                return
            if payload.startswith("bind_"):
                await self._handle_bind_payload(update, payload[len("bind_"):])
                return

        chat = update.effective_chat
        unbound = chat is not None and self._is_unbound_private_chat(chat.id)
        start_here = (
            "Use /new to start a conversation here, or /threads to pick one you have."
            if unbound
            else "Send me a message or use /ask to start chatting."
        )
        await update.message.reply_text(
            "Hello! I'm <b>Nymeria</b>, your AI assistant.\n\n"
            f"{start_here}\n"
            "Use /help to see all available commands.",
            parse_mode=ParseMode.HTML,
        )

    async def _handle_link_payload(self, update: Update, code: str) -> None:
        """Claim a self-service platform-link code (from /start link_<code>).

        The code was issued by the desktop wizard; consuming it links the
        invoking Telegram user to the issuing Nymeria account, replacing
        the previously admin-only ``users link-platform`` CLI step.
        """
        tg_user = update.effective_user
        if tg_user is None or update.message is None:
            return
        try:
            result = await self.api.claim_platform_link_code(
                code=code.strip(),
                provider="telegram",
                platform_user_id=str(tg_user.id),
            )
        except httpx.HTTPStatusError as e:
            detail = http_error_detail(e)
            if e.response.status_code == 400:
                await update.message.reply_text(
                    f"That link code is invalid or expired: {detail}\n"
                    "Open the desktop app and try again."
                )
            elif e.response.status_code == 409:
                await update.message.reply_text(
                    "Your Telegram account is already linked to a different "
                    "Nymeria user. Ask an admin to resolve the conflict."
                )
            else:
                await update.message.reply_text(f"Couldn't link account: {detail}")
            return
        except Exception as e:  # noqa: BLE001
            logger.exception("link_payload claim failed")
            await update.message.reply_text(f"Unexpected error: {e}")
            return
        # Invalidate any cached "not linked" entry for this Telegram user so
        # the next message uses the fresh link.
        self._user_resolver.invalidate(tg_user.id)
        await update.message.reply_text(
            f"Linked! Your Telegram account is now connected to Nymeria user "
            f"<b>{result.get('user_id')}</b>.\n\n"
            "Next, give this chat a thread: finish the desktop wizard's next "
            "step, or use /new to start one here or /threads to pick one.",
            parse_mode=ParseMode.HTML,
        )

    async def _handle_bind_payload(self, update: Update, code: str) -> None:
        """Claim a thread-bind code (from /start bind_<code> or /bind <code>)."""
        await self._do_bind(update, code.strip())

    async def _cmd_bind(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /bind <code>. Attach this Telegram chat to a desktop thread."""
        if update.message is None:
            return
        args = context.args or []
        if not args:
            await update.message.reply_text(
                "Usage: /bind <code>\n\n"
                "Get a code from the desktop app: open Thread Settings → "
                "Chat App → Connect Telegram."
            )
            return
        await self._do_bind(update, args[0].strip())

    async def _do_bind(self, update: Update, code: str) -> None:
        if update.message is None or update.effective_chat is None:
            return
        tg_user = update.effective_user
        if tg_user is None:
            return
        chat_id = update.effective_chat.id
        try:
            if self.is_shared_bot:
                # Shared-bot path: the API verifies the issuing Nymeria user
                # matches the calling Telegram user via platform_identities.
                result = await self.api.claim_thread_bind_code(
                    code=code,
                    provider="telegram",
                    platform_chat_id=str(chat_id),
                    expected_provider_user_id=str(tg_user.id),
                )
            else:
                # User-owned-bot path: the bot's registration is the
                # credential — the API verifies the bind code's issuer
                # matches the bot's owner_user_id, no platform_identity
                # needed. This means the wizard's "paste token → bind"
                # flow works even for users with no Telegram identity
                # linked to their Nymeria account.
                assert self.user_telegram_bot_id is not None
                result = await self.api.claim_thread_bind_code_via_bot(
                    code=code,
                    provider="telegram",
                    platform_chat_id=str(chat_id),
                    via_user_telegram_bot_id=int(self.user_telegram_bot_id),
                )
        except httpx.HTTPStatusError as e:
            detail = http_error_detail(e)
            status = e.response.status_code
            if status == 400:
                await update.message.reply_text(
                    f"That bind code is invalid or expired: {detail}\n"
                    "Open the desktop app's Connect Telegram wizard and try again."
                )
            elif status == 403:
                await update.message.reply_text(
                    "That bind code was issued by a different Nymeria account. "
                    "Make sure you're using the code from your own desktop app."
                )
            elif status == 409:
                await update.message.reply_text(
                    f"Already bound: {detail}\n"
                    "Use /unbind first if you want to bind a different thread."
                )
            else:
                await update.message.reply_text(f"Couldn't bind: {detail}")
            return
        except Exception as e:  # noqa: BLE001
            logger.exception("bind claim failed")
            await update.message.reply_text(f"Unexpected error: {e}")
            return
        thread_id = result.get("thread_id", "?")
        # Update local cache immediately so the very next message routes to
        # the bound thread without waiting for the periodic refresh.
        self._bindings[int(chat_id)] = thread_id
        self._reverse_bindings[thread_id] = int(chat_id)
        await update.message.reply_text(
            f"Bound this chat to thread <code>{thread_id}</code>.\n\n"
            "Messages here now feed into your desktop thread, and replies "
            "stream both ways.",
            parse_mode=ParseMode.HTML,
        )

    async def _cmd_threads(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /threads [query]. List threads this chat can switch to."""
        if update.message is None or update.effective_chat is None:
            return
        chat_id = int(update.effective_chat.id)
        user_id = await self._resolve_or_reject_update(update)
        if user_id is None:
            return
        query = self._parse_args(context).strip()
        try:
            threads = _sorted_switchable_threads(
                await self.api.list_threads(user_id), self._own_thread_id(chat_id)
            )
        except Exception as e:  # noqa: BLE001
            logger.exception("thread list failed")
            await update.message.reply_text(f"Couldn't list threads: {e}")
            return

        if query:
            needle = _normalize_thread_label(query)
            threads = [
                thread for thread in threads
                if needle in _normalize_thread_label(_thread_title(thread))
                or needle in _normalize_thread_label(thread.get("thread_id"))
            ]

        if not threads:
            await update.message.reply_text(
                f"No switchable threads matching '{query}'."
                if query
                else "No switchable threads yet. Use /new to start one here."
            )
            return

        self._cache_thread_choices(chat_id, threads)
        await self._send_html(
            chat_id,
            self._format_thread_choices(
                threads,
                self._current_thread_id(chat_id),
                own_thread_id=self._own_thread_id(chat_id),
            ),
            context,
        )

    async def _cmd_switch(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /switch <title|number|id>. Move this chat to another thread."""
        if update.message is None or update.effective_chat is None:
            return
        chat_id = int(update.effective_chat.id)
        user_id = await self._resolve_or_reject_update(update)
        if user_id is None:
            return
        query = self._parse_args(context).strip()
        if not query:
            usage = (
                "Usage: /switch <thread title, list number, or thread id>\n"
                "Use /threads to see numbered choices."
            )
            typed = (update.message.text or "").strip().lower()
            if typed.split("@", 1)[0] == "/resume":
                # The spelling the old iteration-limit notice taught: say
                # where the re-drive went (plain text, so no backticks).
                usage = (
                    "/resume opens another thread now. To continue a turn that "
                    "stopped at its iteration limit, send /continue.\n\n" + usage
                )
            await update.message.reply_text(usage)
            return

        try:
            threads = await self.api.list_threads(user_id)
        except Exception as e:  # noqa: BLE001
            logger.exception("thread list failed for switch")
            await update.message.reply_text(f"Couldn't list threads: {e}")
            return

        match, ambiguous, reason = _find_thread_match(
            threads,
            query,
            self._get_cached_thread_choices(chat_id),
            self._own_thread_id(chat_id),
        )
        if ambiguous:
            self._cache_thread_choices(chat_id, ambiguous)
            await self._send_html(
                chat_id,
                self._format_thread_choices(
                    ambiguous,
                    self._current_thread_id(chat_id),
                    own_thread_id=self._own_thread_id(chat_id),
                    heading="Multiple Matches",
                    hint="Use /switch 1, /switch 2, etc. to choose one.",
                ),
                context,
            )
            return
        if match is None:
            if reason == "number_out_of_range":
                await update.message.reply_text(
                    "That number isn't in the current /threads list."
                )
            else:
                await update.message.reply_text(
                    f"No switchable thread matched '{query}'. Use /threads <query>."
                )
            return

        target_thread_id = str(match.get("thread_id") or "")
        if target_thread_id == self._current_thread_id(chat_id):
            await update.message.reply_text(
                f"This chat is already using {_thread_title(match)}."
            )
            return

        try:
            await self.api.switch_chatapp_binding(
                provider="telegram",
                platform_chat_id=str(chat_id),
                thread_id=target_thread_id,
                user_id=user_id,
                user_telegram_bot_id=self.user_telegram_bot_id,
            )
        except httpx.HTTPStatusError as e:
            await update.message.reply_text(f"Couldn't switch: {http_error_detail(e)}")
            return
        except Exception as e:  # noqa: BLE001
            logger.exception("thread switch failed")
            await update.message.reply_text(f"Couldn't switch: {e}")
            return

        self._set_local_binding(chat_id, target_thread_id)
        await self._send_html(
            chat_id,
            f"Switched this chat to <b>{escape_html(_thread_title(match))}</b>.",
            context,
        )

    async def _cmd_new(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /new [title]. Create and switch to a fresh thread."""
        if update.message is None or update.effective_chat is None:
            return
        chat_id = int(update.effective_chat.id)
        user_id = await self._resolve_or_reject_update(update)
        if user_id is None:
            return
        title = self._parse_args(context).strip()
        thread_id = str(uuid.uuid4())
        try:
            await self.api.claim_thread(thread_id, user_id)
            if title:
                await self.api.update_thread_metadata(thread_id, user_id, title=title)
            await self.api.switch_chatapp_binding(
                provider="telegram",
                platform_chat_id=str(chat_id),
                thread_id=thread_id,
                user_id=user_id,
                user_telegram_bot_id=self.user_telegram_bot_id,
            )
        except httpx.HTTPStatusError as e:
            await update.message.reply_text(f"Couldn't create thread: {http_error_detail(e)}")
            return
        except Exception as e:  # noqa: BLE001
            logger.exception("new thread failed")
            await update.message.reply_text(f"Couldn't create thread: {e}")
            return

        self._set_local_binding(chat_id, thread_id)
        display_title = title or "New Chat"
        await self._send_html(
            chat_id,
            f"Started a fresh thread: <b>{escape_html(display_title)}</b>.\n"
            f"<code>{escape_html(thread_id)}</code>",
            context,
        )

    async def _cmd_unbind(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /unbind. Remove this chat's thread binding."""
        if update.message is None or update.effective_chat is None:
            return
        chat_id = int(update.effective_chat.id)
        user_id = await self._resolve_or_reject_update(update)
        if user_id is None:
            return
        try:
            result = await self.api.unbind_chatapp_by_chat(
                provider="telegram",
                platform_chat_id=str(chat_id),
                user_id=user_id,
                user_telegram_bot_id=self.user_telegram_bot_id,
            )
        except Exception as e:  # noqa: BLE001
            logger.exception("unbind failed")
            await update.message.reply_text(f"Couldn't unbind: {e}")
            return
        if not result.get("unbound"):
            await update.message.reply_text("This chat isn't bound to a desktop thread.")
            return
        thread_id = result.get("thread_id")
        if isinstance(thread_id, str):
            self._reverse_bindings.pop(thread_id, None)
        self._bindings.pop(chat_id, None)
        if is_private_chat_id(chat_id):
            await update.message.reply_text(
                "Unbound. Messages here no longer go to a thread by "
                "themselves: start one with @<thread name or id>, or use "
                "/threads or /new to give this chat a thread again."
            )
            return
        await update.message.reply_text(
            "Unbound. Future messages here will use this group's own thread again."
        )

    async def _cmd_ask(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /ask <message>."""
        if update.message is None or update.effective_chat is None:
            return
        message_text = self._parse_args(context)
        if not message_text:
            await update.message.reply_text("Usage: /ask <your message>")
            return

        user_id = await self._resolve_or_reject_update(update)
        if user_id is None:
            return

        chat_id = update.effective_chat.id
        message_id = getattr(update.message, "message_id", None)
        self._ack_if_turn_in_flight(chat_id, update.message, context)
        async with self._chat_turn_lock(chat_id):
            thread_id = self.resolve_thread_id_for_chat(chat_id)
            await self._stream_to_chat(
                chat_id=chat_id,
                message=message_text,
                thread_id=thread_id,
                user_id=user_id,
                context=context,
                telegram_user_id=update.effective_user.id if update.effective_user else None,
                # Same origin as _on_message: without it the turn names no
                # client and the react tool loses the message to react to.
                platform_origin={
                    "platform": "telegram",
                    "channel_id": str(chat_id),
                    "message_id": str(message_id),
                    "kind": "message",
                } if message_id is not None else None,
                invoking_message=update.message,
            )

    async def _cmd_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /stop."""
        await self._send_backend_command(update, context, "stop")

    async def _cmd_clear(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /clear."""
        await self._send_backend_command(update, context, "clear")

    async def _cmd_compact(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /compact [focus instruction]."""
        if update.message is None or update.effective_chat is None:
            return
        chat_id = update.effective_chat.id
        user_id = await self._resolve_or_reject_update(update)
        if user_id is None:
            return
        focus = " ".join(context.args) if context.args else ""
        compact_message = f"/compact {focus}".strip()
        self._ack_if_turn_in_flight(chat_id, update.message, context)
        async with self._chat_turn_lock(chat_id):
            thread_id = self.resolve_thread_id_for_chat(chat_id)
            await self._stream_to_chat(
                chat_id=chat_id,
                message=compact_message,
                thread_id=thread_id,
                user_id=user_id,
                context=context,
                telegram_user_id=update.effective_user.id if update.effective_user else None,
            )

    async def _cmd_thread(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /thread."""
        await self._send_backend_command(update, context, "thread")

    async def _cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /status."""
        await self._send_backend_command(update, context, "status")

    async def _cmd_model(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /model [name] [scope]."""
        await self._send_backend_command(update, context, "model")

    async def _cmd_models(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /models (the menu name for the backend's `model list`)."""
        await self._send_backend_command(update, context, "model list")

    async def _cmd_think(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /think [off|on|low|medium|high]."""
        await self._send_backend_command(
            update,
            context,
            "think",
            require_admin=True,
        )

    async def _cmd_context(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /context — detailed context breakdown."""
        await self._send_backend_command(update, context, "context")

    async def _cmd_tasks(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /tasks [status], the retired spelling of /todo_list."""
        await self._send_backend_command(update, context, "todos list")

    async def _cmd_export(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /export [markdown|json|txt]."""
        if update.message is None or update.effective_chat is None:
            return
        chat_id = update.effective_chat.id
        thread_id = self.resolve_thread_id_for_chat(chat_id)
        user_id = await self._resolve_or_reject_update(update)
        if user_id is None:
            return
        fmt = (context.args[0].lower() if context.args else "markdown")
        if fmt not in ("markdown", "json", "txt"):
            await update.message.reply_text("Usage: /export [markdown|json|txt]")
            return

        try:
            data = await self.api.get_history(thread_id, user_id=user_id)
            messages = data.get("messages", [])
            if not messages:
                await update.message.reply_text("No conversation history to export.")
                return

            # fmt is validated above, so this lookup cannot KeyError.
            serializers = {
                "json": (export_messages_json, "json"),
                "txt": (export_messages_txt, "txt"),
                "markdown": (export_messages_md, "md"),
            }
            serialize, ext = serializers[fmt]
            content = serialize(messages)

            # Build filename
            chat_name = update.effective_chat.title or "export"
            date_str = datetime.now(timezone.utc).strftime("%Y%m%d")
            filename = f"nymeria-{chat_name}-{date_str}.{ext}"

            encoded = content.encode("utf-8")
            # Telegram 50MB upload limit
            if len(encoded) > 50 * 1024 * 1024:
                await update.message.reply_text(
                    f"Export too large ({len(encoded) / 1024 / 1024:.1f} MB)."
                )
                return

            buf = io.BytesIO(encoded)
            buf.name = filename
            await context.bot.send_document(
                chat_id=chat_id,
                document=buf,
                caption=f"Exported {len(messages)} messages as {filename}",
            )
        except Exception as e:
            logger.error(f"Error exporting: {e}", exc_info=True)
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_restart(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /restart [bot|api] — admin-gated."""
        if update.message is None:
            return
        # Restart affects every user, so non-admins are rejected even if
        # they're linked Nymeria users.
        user_id = await self._resolve_or_reject_update(update, require_admin=True)
        if user_id is None:
            return

        target = (context.args[0].lower() if context.args else "bot")
        if target == "api":
            # API restart is centralized; suppress transient connection errors
            # raised when the server closes mid-response.
            try:
                result = await self.api.execute_command(
                    "/restart api",
                    source="user",
                    actor="user",
                    surface="telegram",
                    user_id=user_id,
                    chat_private=update.effective_chat is not None
                    and is_private_chat_id(update.effective_chat.id),
                )
                text = str(result.get("markdown") or "Restarting API server...").strip()
                await update.message.reply_text(text)
            except (httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError):
                pass  # Expected when the API restarts before sending a response.
            except Exception as e:
                await update.message.reply_text(f"Error: {e}")
        else:
            await update.message.reply_text(
                "Restarting bot: any turn still streaming finishes first, "
                "then it is back in a few seconds."
            )
            logger.info("Bot restart requested via /restart command")
            await self._request_self_restart()

    async def _cmd_showtools(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /showtools — toggle tool call display."""
        if update.message is None or update.effective_chat is None:
            return
        chat_id = update.effective_chat.id
        currently_shown = self._show_tool_calls.get(chat_id, False)
        new_state = not currently_shown
        self._show_tool_calls[chat_id] = new_state
        state_str = "shown" if new_state else "hidden"
        desc = (
            "Tool names, arguments, and results will appear as separate messages."
            if new_state else
            "Only response text will be shown, split into separate messages at tool boundaries."
        )
        await update.message.reply_text(f"Tool calls are now {state_str}.\n{desc}")

    async def _cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /help."""
        if update.effective_chat is None:
            return
        chat_id = update.effective_chat.id
        user_id = None
        if update.effective_user is not None:
            try:
                user_id = await self.resolve_user_id(update.effective_user.id)
            except PlatformResolveUnavailableError:
                # /help still works unauthenticated: degrade to the
                # service-command catalog, same as an unlinked caller.
                user_id = None

        try:
            if user_id:
                commands = await self.api.list_commands(
                    actor="user",
                    surface="telegram",
                    user_id=user_id,
                )
            else:
                commands = _service_command_catalog(is_admin=False)
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not fetch Telegram command catalog: %s", e)
            commands = _service_command_catalog(is_admin=False)

        by_category: dict[str, list[tuple[str, str]]] = {}
        for category, name, description in _merged_telegram_catalog(commands):
            by_category.setdefault(category, []).append((name, description))

        lines = ["<b>Nymeria Bot Commands</b>"]
        for category in sorted(by_category):
            lines.append("")
            lines.append(f"<b>{escape_html(category)}</b>")
            for name, description in by_category[category]:
                desc = escape_html(description.rstrip(".") or "Nymeria command")
                lines.append(f"/{escape_html(name)}: {desc}")
        lines.extend(
            [
                "",
                "<i>You can also send plain text in DMs or reply to me in groups.</i>",
                "<i>Prefix a message with @ThreadTitle or @\"Thread With Spaces\" "
                "to route one turn to another owned thread.</i>",
            ]
        )
        text = "\n".join(lines)
        await self._send_html(chat_id, text, context)

    # =========================================================================
    # TODO Commands
    # =========================================================================

    async def _cmd_todo_add(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /todo_add <task> [| <schedule>] [| <repeat>] [| <notes>]."""
        if update.message is None:
            return
        raw = self._parse_args(context)
        if not raw:
            await update.message.reply_text(
                "Usage: /todo_add <task> | <schedule> | <repeat> | <notes>\n"
                "or: /todo_add <task> --schedule 2h --repeat daily --notes ...\n"
                "Example: /todo_add Check logs | 2h | daily"
            )
            return

        await self._send_backend_command(update, context, "todos add")

    async def _cmd_todo_list(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /todo_list [active|pending|in_progress|done|all]."""
        await self._send_backend_command(update, context, "todos list")

    async def _cmd_todo_complete(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /todo_complete <id>."""
        if update.message is None:
            return
        todo_id = self._parse_args(context)
        if not todo_id:
            await update.message.reply_text("Usage: /todo_complete <todo_id>")
            return

        await self._send_backend_command(update, context, "todos complete")

    async def _cmd_todo_delete(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /todo_delete <id>."""
        if update.message is None:
            return
        todo_id = self._parse_args(context)
        if not todo_id:
            await update.message.reply_text("Usage: /todo_delete <todo_id>")
            return

        await self._send_backend_command(update, context, "todos delete")

    async def _cmd_todo_edit(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /todo_edit <id> [new task] [--flags] (#143 family port)."""
        # Pure relay: the backend's generated usage answers a bare call, so
        # no local usage copy to drift.
        await self._send_backend_command(update, context, "todos edit")

    async def _cmd_todo_schedule(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /todo_schedule <id> <when|clear>."""
        await self._send_backend_command(update, context, "todos schedule")

    async def _cmd_todo_repeat(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /todo_repeat <id> <interval|clear>."""
        await self._send_backend_command(update, context, "todos repeat")

    # =========================================================================
    # Lifecycle-hook Commands
    # =========================================================================

    async def _cmd_hook(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /hooks [list|create|show|edit|enable|disable|delete|test ...].

        A single ``/hooks`` token (``/hook`` is the same handler): the
        subcommand and its flags arrive as args and the backend command
        dispatcher does the longest-prefix path match, so the whole flag grammar (``--event``/``--action``/``--cond``/``--set`` ...) is
        authorable from a Telegram DM exactly as on the CLI.
        """
        await self._send_backend_command(update, context, "hooks")

    async def _cmd_fallback(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /fallback [status|revert|approvals|approve|deny ...].

        Same single-token passthrough as ``/hook``: the consent prompt copy
        advertises ``/fallback approve <id>`` as the buttonless resolve path,
        so the command must reach the backend dispatcher from Telegram too.
        """
        await self._send_backend_command(update, context, "fallback")

    # =========================================================================
    # Settings Commands
    # =========================================================================

    async def _cmd_settings(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /settings (was /config_show before backlog #131)."""
        await self._send_backend_command(
            update,
            context,
            "settings",
            require_admin=True,
        )

    async def _cmd_settings_get(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /settings_get <key> (was /config_get)."""
        if update.message is None:
            return
        if not self._parse_args(context):
            await update.message.reply_text("Usage: /settings_get <key>")
            return
        await self._send_backend_command(
            update,
            context,
            "settings get",
            require_admin=True,
        )

    async def _cmd_settings_set(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /settings_set <key> <value> (was /config_set)."""
        if update.message is None:
            return
        if len(context.args or []) < 2:
            await update.message.reply_text("Usage: /settings_set <key> <value>")
            return
        await self._send_backend_command(
            update,
            context,
            "settings set",
            require_admin=True,
        )

    # =========================================================================
    # Env Commands
    # =========================================================================

    async def _cmd_env_show(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /env_show — show all env vars with masked secrets."""
        await self._send_backend_command(
            update,
            context,
            "env show",
            require_admin=True,
        )

    async def _cmd_env_get(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Reject the removed /env_get command if called directly."""
        if update.message is None:
            return
        await update.message.reply_text("Unmasked environment reads are disabled in Telegram.")

    async def _cmd_env_set(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /env_set <key> <value>."""
        if update.message is None:
            return
        if len(context.args or []) < 2:
            await update.message.reply_text("Usage: /env_set <key> <value>")
            return
        await self._send_backend_command(
            update,
            context,
            "env set",
            require_admin=True,
        )

    # =========================================================================
    # Tools Commands
    # =========================================================================

    async def _cmd_tools_list(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /tools_list [enabled|optional|core|<category>]."""
        await self._send_backend_command(update, context, "tools list")

    async def _cmd_tools_core(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /tools_core."""
        await self._send_backend_command(update, context, "tools list core")

    async def _cmd_tools_optional(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /tools_optional."""
        await self._send_backend_command(update, context, "tools list optional")

    async def _cmd_tools_enabled(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /tools_enabled."""
        await self._send_backend_command(update, context, "tools list enabled")

    async def _cmd_tools_search(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /tools_search <query>."""
        if update.message is None or update.effective_chat is None:
            return
        user_id = await self._resolve_or_reject_update(update)
        if user_id is None:
            return
        query = self._parse_args(context)
        if not query:
            await update.message.reply_text("Usage: /tools_search <query>")
            return
        chat_id = update.effective_chat.id
        thread_id = self.resolve_thread_id_for_chat(chat_id)
        try:
            data = await self.api.search_tools(
                query,
                user_id=user_id,
                thread_id=thread_id,
                top_k=8,
            )
            await self._send_html(chat_id, format_tool_search_html(data), context)
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_tools_category(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /tools_category <name>."""
        if update.message is None:
            return
        cat_name = self._parse_args(context)
        if not cat_name:
            await update.message.reply_text("Usage: /tools_category <name>")
            return

        await self._send_backend_command(update, context, "tools list")

    async def _cmd_tools_enable(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /tools_enable <name>."""
        if update.message is None:
            return
        name = self._parse_args(context)
        if not name:
            await update.message.reply_text("Usage: /tools_enable <tool_or_category>")
            return

        await self._send_backend_command(update, context, "tools enable")

    async def _cmd_tools_disable(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /tools_disable <name>."""
        if update.message is None:
            return
        name = self._parse_args(context)
        if not name:
            await update.message.reply_text("Usage: /tools_disable <tool_or_category>")
            return

        await self._send_backend_command(update, context, "tools disable")

    # =========================================================================
    # Memory Commands
    # =========================================================================

    async def _cmd_memory_list(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /memory_list."""
        await self._send_backend_command(update, context, "memory list")

    async def _cmd_memory_save(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /memory_save <key> <value>."""
        if update.message is None:
            return
        args = context.args or []
        if len(args) < 2:
            await update.message.reply_text("Usage: /memory_save <key> <value>")
            return
        await self._send_backend_command(update, context, "memory save")

    async def _cmd_memory_forget(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /memory_forget <key> (the menu name for `memory delete`)."""
        if update.message is None:
            return
        key = self._parse_args(context)
        if not key:
            await update.message.reply_text("Usage: /memory_forget <key>")
            return
        await self._send_backend_command(update, context, "memory delete")

    async def _cmd_memory_search(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /memory_search <query>."""
        if update.message is None:
            return
        query = self._parse_args(context)
        if not query:
            await update.message.reply_text("Usage: /memory_search <query>")
            return

        await self._send_backend_command(update, context, "memory search")

    # =========================================================================
    # Notepad Commands
    # =========================================================================

    async def _cmd_notepad_read(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /notepad_read."""
        await self._send_backend_command(update, context, "notepad read")

    async def _cmd_notepad_write(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /notepad_write <content>.

        Appends by default. Use /notepad_write replace:<content> to overwrite.
        """
        raw = self._parse_args(context)
        if not raw:
            if update.message is not None:
                await update.message.reply_text("Usage: /notepad_write <content>")
            return

        await self._send_backend_command(update, context, "notepad write")

    async def _cmd_notepad_clear(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /notepad_clear."""
        await self._send_backend_command(update, context, "notepad clear")

    # =========================================================================
    # Callback Query Handlers
    # =========================================================================

    async def _on_stop_button(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle stop button press during streaming."""
        query = update.callback_query
        if query is None or not isinstance(query.data, str):
            return
        token = query.data.split(":", 1)[1] if ":" in query.data else ""
        self._prune_stop_button_tokens()
        record = self._stop_button_tokens.get(token)
        if record is None:
            await query.answer("That stop button expired.", show_alert=True)
            return

        callback_chat_id = None
        if query.message is not None and query.message.chat is not None:
            callback_chat_id = int(query.message.chat.id)
        elif update.effective_chat is not None:
            callback_chat_id = int(update.effective_chat.id)
        if callback_chat_id != record.chat_id:
            await query.answer("That stop button belongs to another chat.", show_alert=True)
            return

        tg_user = update.effective_user
        if tg_user is None:
            await query.answer("Couldn't verify who pressed the button.", show_alert=True)
            return
        if record.telegram_user_id is not None and int(tg_user.id) != record.telegram_user_id:
            await query.answer("Only the requester can stop this run.", show_alert=True)
            return

        try:
            user_id = await self.resolve_user_id(int(tg_user.id))
        except PlatformResolveUnavailableError:
            await self._answer_resolver_unavailable(query)
            return
        if user_id != record.nymeria_user_id:
            await query.answer("Only the requester can stop this run.", show_alert=True)
            return

        try:
            result = await self.api.stop(record.thread_id, user_id=record.nymeria_user_id)
            self._stop_button_tokens.pop(token, None)
            await query.answer("Abort signal sent.")
        except Exception as e:
            logger.warning(f"Failed to stop thread via button: {e}")
            await query.answer("Couldn't send abort signal.", show_alert=True)
            return

        # Queued user prompts are handed back on stop; echo them so the
        # user can copy/resend (bots have no composer to restore into).
        from ..core.pending_prompt_queue import restored_prompts_notice

        notice = restored_prompts_notice(result.get("restored_prompts") or [])
        if notice:
            try:
                await context.bot.send_message(chat_id=record.chat_id, text=notice)
            except Exception as e:  # noqa: BLE001 - echo is best-effort
                logger.warning(f"Failed to echo restored prompts after stop: {e}")

    # =========================================================================
    # Plain Message Handler
    # =========================================================================

    async def _on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle text messages, photos, documents, voice notes, and audio.

        In DMs: respond to all messages.
        In groups: only respond to replies to the bot's messages.

        Photos and documents are downloaded, validated against the same
        MIME / size constraints the desktop frontend enforces, and sent
        to the API as ``attachments``. Voice notes and audio (including
        audio sent as a document) are transcribed via the backend STT and
        become the message text; the reply is then also spoken back as a
        voice note. The message text is taken from the message's ``text``
        if present, else its ``caption``; if neither exists we substitute
        a placeholder so the API's ``min_length=1`` check on ``message``
        is satisfied.

        An album (several photos or files sent as one message) arrives as
        one update per item sharing a ``media_group_id``. Its parts are
        collected and run as ONE turn, by the first part's handler: without
        that the agent answers the first photo before it has seen the rest.
        """
        message = update.message
        if not message:
            return

        chat = update.effective_chat
        if chat is None or update.effective_user is None:
            return
        is_dm = chat.type == "private"

        # A later part of an album whose first part was already admitted
        # joins it and is done: that first part's handler runs the turn.
        # Checked before the group-chat gate on purpose, since the album as
        # a whole passed it.
        group_id = getattr(message, "media_group_id", None)
        group_key = (int(chat.id), str(group_id))
        if group_id:
            collecting = self._pending_media_groups.get(group_key)
            if collecting is not None:
                collecting.add(update)
                return

        if not is_dm:
            # In groups, only respond to replies to bot messages
            reply = message.reply_to_message
            if not reply or not reply.from_user:
                return
            if reply.from_user.id != context.bot.id:
                return

        pending: Optional[_PendingMediaGroup] = None
        if group_id:
            now = time.monotonic()
            pending = _PendingMediaGroup([update], first_arrival=now, last_arrival=now)
            self._pending_media_groups[group_key] = pending

        # One turn per chat at a time, in arrival order: handlers run as
        # tasks (``_register_handlers``), so this lock is what keeps a chat's
        # messages from overlapping. Taken before the first await so two
        # quick messages start in the order they arrived. An album waits for
        # its remaining parts INSIDE the lock for the same reason: a text
        # sent right after it must not overtake it.
        self._ack_if_turn_in_flight(chat.id, message, context)
        try:
            async with self._chat_turn_lock(chat.id):
                updates: List[Update] = [update]
                if pending is not None:
                    await self._settle_media_group(pending)
                    # Popped with no await since the settle check, so a part
                    # either made it into this turn or starts a new group.
                    self._pending_media_groups.pop(group_key, None)
                    updates = pending.ordered_updates()
                await self._handle_chat_message(
                    updates,
                    context,
                    message=self._lead_message(updates) or message,
                    chat_id=chat.id,
                    telegram_user_id=update.effective_user.id,
                )
        finally:
            # A cancelled or failed wait must not leave the group collecting
            # parts nobody will run.
            if pending is not None and self._pending_media_groups.get(group_key) is pending:
                del self._pending_media_groups[group_key]

    async def _settle_media_group(self, pending: _PendingMediaGroup) -> None:
        """Wait until an album has stopped growing (see the settle constants).

        Returns at once when the wait already happened elsewhere, for
        example behind a long turn on the chat's lock.
        """
        deadline = pending.first_arrival + MEDIA_GROUP_MAX_WAIT_SECONDS
        while True:
            settled_at = min(pending.last_arrival + MEDIA_GROUP_SETTLE_SECONDS, deadline)
            remaining = settled_at - time.monotonic()
            if remaining <= 0:
                return
            await asyncio.sleep(remaining)

    @staticmethod
    def _lead_message(updates: Sequence[Update]) -> Optional[Message]:
        """The message that stands for a whole album: its first captioned
        part (Telegram puts the caption on one item), else its first part.
        Replies, the ``react`` tool's target and the secret-scrub deletion
        all address this one."""
        messages = [u.message for u in updates if u.message is not None]
        for candidate in messages:
            if (candidate.text or candidate.caption or "").strip():
                return candidate
        return messages[0] if messages else None

    @staticmethod
    def _album_part_exceeds_budget(message: Message, encoded_so_far: int) -> bool:
        """Whether an album part's file, by the size Telegram declares, no
        longer fits the album's byte budget, so it can be skipped unfetched.

        False when no size is declared (the caller checks again after the
        download), and for a file ``_collect_attachments`` will refuse on
        its own account (an unsupported type, or over its OWN size limit):
        that refusal names the real reason, where "send it separately"
        would only have the user resend a file that still cannot go.
        """
        if message.photo:
            size, mime, name = message.photo[-1].file_size, "image/jpeg", "photo.jpg"
        elif message.document and not (message.document.mime_type or "").startswith("audio/"):
            doc = message.document
            size, mime, name = doc.file_size, doc.mime_type, doc.file_name
        else:
            return False
        if not size:
            return False
        if attachment_helpers.classify(attachment_helpers.infer_mime_type(mime, name)) is None:
            return False
        within_own_limit, _ = attachment_helpers.size_within_limit(size, mime, name)
        if not within_own_limit:
            return False
        encoded = 4 * ((size + 2) // 3)
        return encoded_so_far + encoded > MEDIA_GROUP_MAX_ENCODED_BYTES

    async def _handle_chat_message(
        self,
        updates: Sequence[Update],
        context: ContextTypes.DEFAULT_TYPE,
        *,
        message: Message,
        chat_id: int,
        telegram_user_id: int,
    ) -> None:
        """Resolve the sender, collect attachments and audio, run the turn.

        The body of ``_on_message`` after its gates (which narrowed the
        three keyword arguments); runs under the chat's turn lock, so a
        chat never has two interactive turns in flight. The thread is
        resolved right before the turn, as on the other turn paths, so a
        ``/switch`` processed while this message waited or downloaded
        applies to it.

        ``updates`` is the one update behind an ordinary message, or every
        part of an album in the user's order; ``message`` is the lead
        (``_lead_message``). An album's files are downloaded one at a time
        and kept only while they fit MEDIA_GROUP_MAX_ENCODED_BYTES, so the
        request it becomes stays under the API's body cap.
        """
        try:
            nymeria_user_id = await self.resolve_user_id(telegram_user_id)
        except PlatformResolveUnavailableError:
            try:
                await message.reply_text(RESOLVER_UNAVAILABLE_MESSAGE)
            except Exception:
                logger.warning(
                    "Failed to send backend-unavailable message to Telegram", exc_info=True
                )
            return
        if nymeria_user_id is None:
            try:
                await message.reply_text(
                    unlinked_sender_notice("telegram", telegram_user_id, logger=logger)
                )
            except Exception:
                logger.warning("Failed to send account-not-linked message to Telegram", exc_info=True)
            return

        is_album = len(updates) > 1
        if is_album:
            # Several downloads may pass before the turn's own typing loop
            # starts; say something is happening.
            try:
                await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
            except Exception:
                logger.debug("Failed to send typing indicator before album download")

        captions: List[str] = []
        transcripts: List[str] = []
        attachments: List[Dict[str, Any]] = []
        errors: List[str] = []
        album_encoded = 0  # base64 bytes of the album's attachments so far
        over_budget = 0
        for part in updates:
            part_message = part.message
            if part_message is None:
                continue
            caption = (part_message.text or part_message.caption or "").strip()
            if caption:
                captions.append(caption)

            if is_album and self._album_part_exceeds_budget(part_message, album_encoded):
                # Known too big for what is left: never downloaded.
                over_budget += 1
            else:
                part_attachments, part_errors = await self._collect_attachments(part, context)
                errors.extend(part_errors)
                for att in part_attachments:
                    encoded = len(att.get("data_url") or "")
                    # Second check on the real size: Telegram does not
                    # always declare one.
                    if is_album and album_encoded + encoded > MEDIA_GROUP_MAX_ENCODED_BYTES:
                        over_budget += 1
                        continue
                    album_encoded += encoded
                    attachments.append(att)

            # Voice notes / audio files: transcribe via the backend STT and
            # feed the transcript through the normal chat pipeline.
            transcript, voice_errors = await self._transcribe_inbound_audio(
                part, context, user_id=nymeria_user_id
            )
            errors.extend(voice_errors)
            if transcript:
                transcripts.append(transcript)

        if is_album:
            if over_budget:
                max_mb = MEDIA_GROUP_MAX_ENCODED_BYTES * 3 // 4 // (1024 * 1024)
                errors.append(
                    f"Skipped {over_budget} file(s): one message can carry "
                    f"about {max_mb} MB in total. Send the rest separately."
                )
            # One notice per distinct problem, not one per photo.
            errors = list(dict.fromkeys(errors))

        # A voice message in also means a voice note back (voice-in,
        # voice-out).
        voice_reply = bool(transcripts)
        text = "\n\n".join(captions + transcripts)

        for err in errors:
            try:
                await context.bot.send_message(chat_id=chat_id, text=err)
            except Exception:
                logger.warning("Failed to send attachment error to Telegram", exc_info=True)

        if not text and not attachments:
            return

        if not text and attachments:
            # API requires non-empty message text — give the agent a hint
            # that the user sent only attachment(s).
            text = "[attachment]" if len(attachments) == 1 else "[attachments]"

        unbound_private = self._is_unbound_private_chat(chat_id)
        route = self._reply_route_mention(
            message,
            chat_id=chat_id,
            bot_id=getattr(context.bot, "id", None),
            unbound_private=unbound_private,
        )
        if route is not None:
            text = prefix_reply_with_mention(text, route)
        if (
            unbound_private
            and not starts_with_mention(text)
            and not has_command_line(text)
        ):
            # A router chat runs no thread of its own: say how to address
            # one instead of running the message nowhere. Text carrying a
            # slash command (a photo captioned ``/auth set <key>``: typed
            # commands never reach here) still goes to the backend, whose
            # secret refusal comes first and has the message deleted.
            try:
                await context.bot.send_message(
                    chat_id=chat_id, text=unbound_private_chat_notice("/threads or /new")
                )
            except Exception:
                logger.warning("Failed to send router notice to Telegram", exc_info=True)
            return

        message_id = getattr(message, "message_id", None)
        thread_id = self.resolve_thread_id_for_chat(chat_id)
        await self._stream_to_chat(
            chat_id=chat_id,
            message=text,
            thread_id=thread_id,
            user_id=nymeria_user_id,
            context=context,
            attachments=attachments or None,
            telegram_user_id=telegram_user_id,
            voice_reply=voice_reply,
            platform_origin={
                "platform": "telegram",
                "channel_id": str(chat_id),
                "message_id": str(message_id),
                "kind": "message",
            } if message_id is not None else None,
            invoking_message=message,
            require_mention=unbound_private,
        )

    # =========================================================================
    # Emoji-reaction trigger (inbound half of backlog #45)
    # =========================================================================

    @staticmethod
    def _added_reaction_emojis(mr: Any) -> List[str]:
        """Emojis newly added by a ``message_reaction`` update.

        Computed as ``new_reaction - old_reaction`` so a removal (empty delta)
        never fires. Custom/paid reaction types render as ``a custom emoji``
        (their ids are meaningless to the model).
        """

        def _texts(reactions: Any) -> List[str]:
            texts = []
            for r in reactions or []:
                emoji = getattr(r, "emoji", None)
                texts.append(str(emoji) if emoji else "a custom emoji")
            return texts

        old = _texts(getattr(mr, "old_reaction", None))
        added = [e for e in _texts(getattr(mr, "new_reaction", None)) if e not in old]
        return added

    async def _on_message_reaction(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Fire an agent turn when a user adds an emoji reaction in a DM.

        Telegram's ``message_reaction`` update carries only chat + message id
        + emoji (no message text, no author, and bots cannot fetch messages),
        so the Hermes own-message gate is unimplementable here; instead the
        trigger is scoped to PRIVATE chats, where a reaction is always a
        direct signal to the bot. Reaction removals never fire. Gated by
        TELEGRAM_REACTION_TRIGGER_ENABLED (default off).
        """
        from ..config import get_settings
        from ..core.bot_reactions import debounce_reaction_fire

        try:
            if not get_settings().telegram_reaction_trigger_enabled:
                return
        except Exception:  # noqa: BLE001 - settings failure means stay off
            return

        mr = update.message_reaction
        if mr is None or mr.chat is None:
            return
        if getattr(mr.chat, "type", "") != "private":
            return

        # Loop guard (defensive: Telegram does not deliver bot-set reactions,
        # per Bot API docs, but keep the pattern explicit and cheap).
        user = mr.user
        if user is None or getattr(user, "is_bot", False):
            return
        if user.id == context.bot.id:
            return

        added = self._added_reaction_emojis(mr)
        if not added:
            return  # removal or no-op change
        emoji_text = added[0]

        # Short-TTL dedupe: toggling an emoji off and on again must not fire
        # repeated full agent turns for the same (message, reactor, emoji).
        if debounce_reaction_fire(
            platform="telegram",
            channel_id=str(mr.chat.id),
            message_id=str(mr.message_id),
            reactor_id=str(user.id),
            emoji=emoji_text,
        ):
            return

        try:
            nymeria_user_id = await self.resolve_user_id(user.id)
        except PlatformResolveUnavailableError:
            # A reaction is a one-tap gesture; no reply spam on infra faults
            # either (the resolver already logged at ERROR).
            logger.debug(
                "Reaction trigger: resolution unavailable for Telegram user %s", user.id
            )
            return
        if nymeria_user_id is None:
            # A reaction is a one-tap gesture; no onboarding reply spam.
            logger.debug(
                "Reaction trigger: unlinked Telegram user %s ignored", user.id
            )
            return

        chat_id = mr.chat.id
        thread_id = self.resolve_thread_id_for_chat(chat_id)
        reactor = getattr(user, "first_name", None) or "The user"
        prompt = (
            f"[Reaction] {reactor} reacted with {emoji_text} to one of your "
            "recent messages in this chat."
        )
        logger.info(
            "Reaction trigger: %s on message %s -> thread %s",
            emoji_text,
            mr.message_id,
            thread_id,
        )
        async with self._chat_turn_lock(chat_id):
            await self._stream_to_chat(
                chat_id=chat_id,
                message=prompt,
                thread_id=thread_id,
                user_id=nymeria_user_id,
                context=context,
                telegram_user_id=user.id,
                platform_origin={
                    "platform": "telegram",
                    "channel_id": str(chat_id),
                    "message_id": str(mr.message_id),
                    "kind": "reaction",
                },
                is_self_invoke=True,
                trigger_override="reaction",
                source="trigger",
                source_label=f"reaction {emoji_text}",
                publish_autonomous_events=False,
            )

    async def _collect_attachments(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> "tuple[List[Dict[str, Any]], List[str]]":
        """Download and validate attachments from a Telegram message.

        Returns ``(attachments, errors)``. ``attachments`` is the list of
        API-shaped dicts ready to send; ``errors`` is a list of short
        user-facing strings to post back into the chat (oversized files,
        unsupported MIME types, download failures).
        """
        msg = update.message
        if msg is None:
            return [], []
        attachments: List[Dict[str, Any]] = []
        errors: List[str] = []

        # ---- Photos --------------------------------------------------------
        # Telegram sends a list of PhotoSize objects sorted small → large.
        # The largest version is JPEG-encoded by Telegram regardless of the
        # original upload format.
        if msg.photo:
            best = msg.photo[-1]
            ok, size_err = attachment_helpers.size_within_limit(
                best.file_size, "image/jpeg", "photo.jpg"
            )
            if not ok and size_err:
                errors.append(size_err)
            else:
                try:
                    tg_file = await context.bot.get_file(best.file_id)
                    raw = bytes(await tg_file.download_as_bytearray())
                    att, err = attachment_helpers.build_attachment(
                        raw, "image/jpeg", "photo.jpg"
                    )
                    if att:
                        attachments.append(att)
                    elif err:
                        errors.append(err)
                except Exception as e:
                    logger.warning(f"Failed to download Telegram photo: {e}")
                    errors.append("Couldn't download that photo. Try resending.")

        # ---- Document (image-as-file, PDF, docx, xlsx, txt, md, csv) -------
        # Audio documents are handled by the voice path (_transcribe_inbound_audio),
        # so they must not fall through to the image/doc MIME allowlist here.
        if msg.document and not (msg.document.mime_type or "").startswith("audio/"):
            doc = msg.document
            ok, size_err = attachment_helpers.size_within_limit(
                doc.file_size, doc.mime_type, doc.file_name
            )
            if not ok and size_err:
                errors.append(size_err)
            else:
                try:
                    tg_file = await context.bot.get_file(doc.file_id)
                    raw = bytes(await tg_file.download_as_bytearray())
                    att, err = attachment_helpers.build_attachment(
                        raw, doc.mime_type, doc.file_name
                    )
                    if att:
                        attachments.append(att)
                    elif err:
                        errors.append(err)
                except Exception as e:
                    logger.warning(f"Failed to download Telegram document: {e}")
                    errors.append("Couldn't download that file. Try resending.")

        return attachment_helpers.finalize_attachments(attachments, errors)

    # Telegram's Bot API refuses getFile downloads above 20 MB, and STT
    # providers cap uploads around 25 MB, so gate at the Bot API limit.
    MAX_VOICE_BYTES = 20 * 1024 * 1024

    async def _transcribe_inbound_audio(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        user_id: str,
    ) -> "tuple[Optional[str], List[str]]":
        """Download and transcribe a voice note or audio file, if present.

        Returns ``(transcript, errors)``. ``transcript`` is ``None`` when the
        message has no audio, the server has no STT configured, or
        transcription failed; ``errors`` carries the user-facing explanation.
        """
        msg = update.message
        if msg is None:
            return None, []

        if msg.voice:
            media = msg.voice
            filename = "voice.ogg"
            mime = media.mime_type or "audio/ogg"
        elif msg.audio:
            media = msg.audio
            filename = msg.audio.file_name or "audio.mp3"
            mime = media.mime_type or "audio/mpeg"
        elif msg.document and (msg.document.mime_type or "").startswith("audio/"):
            # Forwarded/shared audio often arrives as a document.
            media = msg.document
            filename = msg.document.file_name or "audio"
            mime = msg.document.mime_type or "audio/mpeg"
        else:
            return None, []

        if media.file_size and media.file_size > self.MAX_VOICE_BYTES:
            max_mb = self.MAX_VOICE_BYTES // (1024 * 1024)
            return None, [f"That audio is too large to transcribe (max {max_mb} MB)."]

        try:
            await context.bot.send_chat_action(chat_id=msg.chat.id, action=ChatAction.TYPING)
        except Exception:
            logger.debug("Failed to send typing indicator before transcription")

        try:
            tg_file = await context.bot.get_file(media.file_id)
            raw = bytes(await tg_file.download_as_bytearray())
        except Exception as e:
            logger.warning(f"Failed to download Telegram voice/audio: {e}")
            return None, [
                "Couldn't download that audio (Telegram bots can only fetch "
                "files up to 20 MB)."
            ]

        try:
            transcript = await self.api.transcribe_audio(
                raw, filename=filename, content_type=mime, user_id=user_id
            )
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 503:
                return None, [
                    "Voice messages aren't enabled on this server yet: no "
                    "speech-to-text provider is configured (STT_PROVIDER)."
                ]
            logger.warning(f"Voice transcription failed: {e}")
            return None, ["Couldn't transcribe that voice message."]
        except Exception as e:
            logger.warning(f"Voice transcription failed: {e}")
            return None, ["Couldn't transcribe that voice message."]

        transcript = (transcript or "").strip()
        if not transcript:
            return None, ["I couldn't make out any speech in that audio."]
        return transcript, []

    # =========================================================================
    # Autonomous SSE Listener
    # =========================================================================

    async def _handle_firehose_event(self, event: dict) -> None:
        # Multi-bot dispatch: an event for a thread bound via a user-owned bot
        # must be delivered through *that* bot's Application (so the message
        # lands in @YourBot, not @NymeriaaaaaBot). The shared bot's
        # _handle_sse_event handles the legacy `telegram_<chat_id>` default and
        # its own bindings; subordinate bots handle theirs. Returning early
        # (target is None) skips the event, the same as the old loop's continue.
        target = self._dispatch_bot_for_thread(event.get("thread_id", ""))
        if target is None:
            return
        await target._handle_sse_event(event)

    async def _api_sse_listener(self) -> None:
        """Background task listening for autonomous task completion events."""
        # Firehose subscription: the service token is admin-role, so we pass
        # `X-Nymeria-Act-As: *` to receive every user's events. The handler
        # filters by thread_id prefix (`telegram_<chat_id>`) to decide which
        # chat to post to. The reconnect/parse loop is shared with the other
        # bots via consume_autonomous_firehose; omitting should_stop preserves
        # this listener's `while True` / cancellation-only exit.
        await consume_autonomous_firehose(
            api=self.api,
            on_event=self._handle_firehose_event,
            log_label="Telegram",
            logger=logger,
        )

    def _dispatch_bot_for_thread(
        self, thread_id: str
    ) -> Optional["NymeriaTelegramBot"]:
        """Pick which bot instance should deliver an SSE event for ``thread_id``.

        The legacy ``telegram_<chat_id>`` default goes through the shared
        bot. A bound thread routes through the bot whose ``_reverse_bindings``
        contains the thread id (filtered per-bot in ``_refresh_bindings``).
        Returns ``None`` for events on threads handled by another integration
        (Discord etc.) — caller drops the event.
        """
        if thread_id.startswith("telegram_"):
            return self
        if thread_id in self._reverse_bindings:
            return self
        for sub in self._user_bots.values():
            if thread_id in sub._reverse_bindings:
                return sub
        return None

    class _AutonomousSSEHandler:
        """SSE event handler for Telegram autonomous task delivery.

        Implements :class:`~triggers.sse_consumer.SSEEventHandler` and owns the
        per-thread response buffer, tool count, and response-seen flag. Mirrors
        the per-event splitting that ``_stream_to_chat`` does for regular chat:
        response chunks accumulate in the buffer and flush at every tool_call
        boundary, so preamble text, tool announcements, and post-tool replies
        each land in their own Telegram bubble. No wrapper header, no
        progressive editing, and no stop button: autonomous bubbles look like
        plain chat messages.

        Sends go through ``bot._send_html`` / ``bot._send_file_attachment``
        with no Telegram update context, so they fall back to
        ``bot._application.bot`` (the autonomous firehose has no update).
        """

        def __init__(
            self,
            bot: "NymeriaTelegramBot",
            chat_id: int,
            thread_id: str = "",
        ) -> None:
            self._bot = bot
            self._chat_id = chat_id
            self._thread_id = thread_id
            self._text_buffer = ""
            self._tool_count = 0
            self._response_seen = False
            self._reply_suppressed = False
            # Delivery accounting (#247): content-bearing sends only (text
            # flushes plus the completion error bubble), so the outcome
            # reflects whether the turn's OUTPUT reached the chat. Tool
            # markers and status bubbles stay warn-only and uncounted.
            self._sends_attempted = 0
            self._sends_ok = 0
            self._first_send_error: Optional[str] = None
            # Set by on_error: the turn itself errored, so the completion
            # must not ALSO file a delivery report (the occurrence already
            # joined the #154 execution accounting). Covers the attach
            # path, which has no completed event to read `error` from.
            self._error_seen = False

        async def send_accounted(self, text: str) -> None:
            """One content-bearing bubble, feeding the delivery accounting.

            Raises like ``_send_html`` so call sites keep their own warn
            copy; the counters and the first error are recorded here.
            """
            self._sends_attempted += 1
            try:
                await self._bot._send_html(self._chat_id, text)
            except Exception as e:
                if self._first_send_error is None:
                    self._first_send_error = describe_telegram_send_error(e)
                raise
            self._sends_ok += 1

        async def flush_text(self, final: bool = False) -> None:
            """Send the buffered response text as its own bubble, then reset.

            Renders the whole buffer through ``markdown_to_html`` then splits
            the formatted text at 4000 chars (Telegram's hard limit is 4096)
            as a safety net. ``final`` is accepted for the ``SSEEventHandler``
            protocol; the autonomous handler always fully flushes and resets.
            Send failures are swallowed (delivery must not kill the event
            loop) but counted, so the completion line and the delivery
            report (#247) stay honest.
            """
            if self._reply_suppressed:
                self._text_buffer = ""
                return
            buf = self._text_buffer
            if not buf.strip():
                self._text_buffer = ""
                return
            display = markdown_to_html(buf)
            for chunk in split_message(display, 4000):
                try:
                    await self.send_accounted(chunk)
                except Exception as e:
                    logger.warning(f"Failed to send autonomous chunk: {e}")
            self._text_buffer = ""

        # -- SSEEventHandler callbacks ----------------------------------------

        async def on_thinking(self) -> None:
            pass  # same as regular chat: silently ignored

        async def on_response_chunk(self, content: str) -> None:
            self._response_seen = True
            if self._reply_suppressed:
                return
            self._text_buffer += content
            # Flush early if a single segment grows large enough that we'd
            # otherwise risk hitting the 4096-char Telegram limit mid-stream.
            if len(self._text_buffer) > 3800:
                await self.flush_text()

        async def on_reply_suppressed(self) -> None:
            self._reply_suppressed = True
            self._text_buffer = ""

        async def on_compacting(self, message: str) -> None:
            try:
                await self._bot._send_html(
                    self._chat_id, f"<i>{escape_html(message)}</i>"
                )
            except Exception as e:
                logger.warning(f"Failed to send autonomous compacting status: {e}")

        async def on_compacted(
            self,
            summary: str,
            messages_removed: int,
            title: str = "Context compacted",
        ) -> None:
            try:
                await self._bot._send_html(
                    self._chat_id,
                    format_compaction_notice_html(
                        summary, messages_removed, title=title
                    ),
                )
            except Exception as e:
                logger.warning(f"Failed to send autonomous compaction notice: {e}")

        async def on_tool_call(
            self,
            name: str,
            args: Dict[str, Any],
            call_id: str,
            count: int,
        ) -> None:
            # Finalize preamble text as its own bubble so the tool call marker
            # (if shown) and any post-tool reply land in fresh ones.
            await self.flush_text(final=True)
            self._tool_count = count
            if self._bot._show_tool_calls.get(self._chat_id, False):
                try:
                    await self._bot._send_html(
                        self._chat_id, format_tool_call_html(name, args)
                    )
                except Exception as e:
                    logger.warning(f"Failed to send autonomous tool call: {e}")

        async def on_tool_result(
            self,
            call_id: str,
            result: str,
            attachments: List[str],
        ) -> None:
            if self._bot._show_tool_calls.get(self._chat_id, False):
                try:
                    await self._bot._send_html(
                        self._chat_id, format_tool_result_html(result)
                    )
                except Exception as e:
                    logger.warning(f"Failed to send autonomous tool result: {e}")
            for attach_path in attachments:
                await self._bot._send_file_attachment(self._chat_id, attach_path)

        async def on_tool_reload(self, tools: List[str], ttl: str) -> None:
            # dispatch_event passes the raw event values through, so a
            # present-but-null tools/ttl arrives as None, coerce as the old
            # inline copy did (``event.get("tools") or []``).
            tools = tools or []
            ttl = ttl or ""
            names = ", ".join(str(tool) for tool in tools) if tools else "tools"
            try:
                await self._bot._send_html(
                    self._chat_id,
                    (
                        f"<i>Tool Binding: <b>{escape_html(names)}</b>"
                        f"{f' ({escape_html(str(ttl))})' if ttl else ''}</i>"
                    ),
                )
            except Exception as e:
                logger.warning(f"Failed to send autonomous tool reload message: {e}")

        async def on_workspace_artifact(self, path: str) -> None:
            await self._bot._send_file_attachment(self._chat_id, path)

        async def on_auth_prompt(self, event: Dict[str, Any]) -> None:
            await self._bot._announce_auth_prompt(self._chat_id, event, handler=self)

        async def on_provider_fallback(self, event: Dict[str, Any]) -> None:
            # Applied model swap on an autonomous/attached turn: notice +
            # inline Revert. Bus copies carry thread_id; fall back to the
            # handler's bound thread when a payload lacks it.
            thread_id = str(event.get("thread_id") or self._thread_id or "")
            await self._bot._send_fallback_swap_notice(
                self._chat_id, thread_id, event
            )

        async def on_fallback_hold_reclaimed(self, event: Dict[str, Any]) -> None:
            # Primary reclaim on an autonomous/attached turn (#439).
            thread_id = str(event.get("thread_id") or self._thread_id or "")
            await self._bot._send_fallback_reclaim_notice(
                self._chat_id, thread_id, event
            )

        async def on_error(self, content: str) -> None:
            self._error_seen = True
            try:
                await self._bot._send_html(
                    self._chat_id, f"<i>{escape_html(str(content))}</i>"
                )
            except Exception as e:
                logger.warning(f"Failed to send autonomous error: {e}")

        async def on_iteration_limit(self, content: str) -> None:
            try:
                await self._bot._send_html(
                    self._chat_id, f"<i>{escape_html(str(content))}</i>"
                )
            except Exception as e:
                logger.warning(f"Failed to send autonomous iteration notice: {e}")

        async def on_turn_rewound(self, content: str) -> None:
            try:
                await self._bot._send_html(
                    self._chat_id, f"<i>{escape_html(str(content))}</i>"
                )
            except Exception as e:
                logger.warning(f"Failed to send autonomous turn-rewound notice: {e}")

        async def on_done(self, tool_call_count: int) -> None:
            pass  # autonomous uses task_completed, not done

        async def on_stream_end(self, tool_call_count: int) -> None:
            pass  # autonomous stream is event-by-event, not consumed as a stream

    async def _announce_auth_prompt(
        self,
        chat_id: int,
        event: Dict[str, Any],
        *,
        context: Optional[ContextTypes.DEFAULT_TYPE] = None,
        handler: Optional["NymeriaTelegramBot._AutonomousSSEHandler"] = None,
    ) -> None:
        """Post a credential request to a chat, once per announcement.

        Every copy of an ``auth_prompt`` lands here (the interactive stream,
        the turn attach, the bus), so the first to arrive delivers and the
        rest are dropped. Outside a private chat the render withholds the
        link or code. With ``handler`` (an autonomous turn in flight) the
        send joins that turn's delivery accounting (#247): a scheduled TODO
        whose only output was this request did deliver something.
        """
        key = auth_prompt_dedupe_key(chat_id, event)
        if key is None:
            return
        # Line breaks stay literal: Telegram's HTML mode has no <br> and
        # rejects any tag outside its short supported list.
        text = escape_html(
            format_auth_prompt_message(event, private=is_private_chat_id(chat_id))
        )

        async def _send() -> None:
            if handler is not None:
                await handler.send_accounted(text)
            else:
                await self._send_html(chat_id, text, context)

        try:
            await self._auth_prompt_seen.send_once(key, _send)
        except Exception as e:
            # Not delivered, so a later copy of this announcement may try.
            logger.warning(f"Failed to send credential request to Telegram: {e}")

    async def _announce_auth_prompt_outcome(
        self, chat_id: int, event: Dict[str, Any]
    ) -> None:
        """One line when a credential request resolves, closes, or loses
        its current step."""
        if auth_prompt_outcome_echoes_command(
            event, self.resolve_thread_id_for_chat(chat_id)
        ):
            return
        key = auth_prompt_dedupe_key(chat_id, event)
        if key is not None and self._auth_prompt_seen.mark_seen(key):
            return
        text = format_auth_prompt_outcome_message(
            event, private=is_private_chat_id(chat_id)
        )
        try:
            await self._send_html(chat_id, escape_html(text))
        except Exception as e:
            logger.warning(f"Failed to send credential request outcome: {e}")

    async def _on_hook_approval_event(
        self, chat_id: int, event: Dict[str, Any]
    ) -> None:
        """Post an approval prompt with inline Approve/Deny buttons.

        The message body is the shared text fallback (it carries the
        ``/hook approve <id>`` commands, so the hold stays resolvable even if
        the buttons fail). Authorization state lives server-side behind an
        opaque token (Telegram callback data is client-visible, 64-byte cap).
        """
        record_id = str(event.get("record_id") or "")
        owner = str(event.get("user_id") or "")
        if not record_id:
            return
        self._prune_hook_approval_tokens()
        token = secrets.token_urlsafe(16)
        reply_markup = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Approve", callback_data=f"hkap:a:{token}"),
            InlineKeyboardButton("\U0001f6ab Deny", callback_data=f"hkap:d:{token}"),
        ]])
        text = escape_html(format_hook_approval_message(event))
        message = None
        try:
            message = await self._send_html(chat_id, text, reply_markup=reply_markup)
        except Exception as e:
            logger.warning(f"Failed to send hook approval prompt: {e}")
        message_id = getattr(message, "message_id", None)
        self._hook_approval_tokens[token] = _HookApprovalToken(
            record_id=record_id,
            chat_id=int(chat_id),
            nymeria_user_id=owner,
            message_id=int(message_id) if message_id is not None else None,
            expires_at=time.monotonic() + HOOK_APPROVAL_TOKEN_TTL_SECONDS,
        )
        self._hook_approval_by_record[record_id] = token

    async def _on_hook_approval_resolved_event(self, event: Dict[str, Any]) -> None:
        """Edit the original prompt on resolution: outcome line, no keyboard.

        Fires for every resolution shape (button, /hook command, REST,
        desktop, timeout, abort), so the buttons are always retracted no
        matter where the decision came from.
        """
        record_id = str(event.get("record_id") or "")
        token = self._hook_approval_by_record.get(record_id)
        if token is None:
            return
        record = self._pop_hook_approval_token(token)
        if record is None or record.message_id is None:
            return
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
            line += f": {escape_html(note)}"
        tool_name = str(event.get("tool_name") or "tool call")
        application = self._application
        if application is None:
            return
        try:
            await application.bot.edit_message_text(
                chat_id=record.chat_id,
                message_id=record.message_id,
                text=f"Approval request for {escape_html(tool_name)}.\n\n{line}",
                parse_mode="HTML",
            )
        except Exception as e:
            logger.debug(f"Failed to edit hook approval message: {e}")

    async def _on_hook_approval_button(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle an Approve/Deny button press.

        The backend is the authorization authority (owner-or-admin via
        Act-As): a 404 means this clicker may not resolve the hold, a 409
        means it is no longer pending. The message edit happens via the
        ``hook_approval_resolved`` firehose event, not here, so every
        resolution surface shares one edit path.
        """
        query = update.callback_query
        if query is None or not isinstance(query.data, str):
            return
        parts = query.data.split(":", 2)
        if len(parts) != 3:
            return
        _, verdict, token = parts
        approved = verdict == "a"
        self._prune_hook_approval_tokens()
        record = self._hook_approval_tokens.get(token)
        if record is None:
            await query.answer("That approval request expired.", show_alert=True)
            return

        callback_chat_id = None
        if query.message is not None and query.message.chat is not None:
            callback_chat_id = int(query.message.chat.id)
        elif update.effective_chat is not None:
            callback_chat_id = int(update.effective_chat.id)
        if callback_chat_id != record.chat_id:
            await query.answer(
                "That approval belongs to another chat.", show_alert=True
            )
            return

        tg_user = update.effective_user
        if tg_user is None:
            await query.answer(
                "Couldn't verify who pressed the button.", show_alert=True
            )
            return
        try:
            user_id = await self.resolve_user_id(int(tg_user.id))
        except PlatformResolveUnavailableError:
            await self._answer_resolver_unavailable(query)
            return
        if user_id is None:
            await query.answer(UNLINKED_BUTTON_NOTICE, show_alert=True)
            return

        try:
            await self.api.resolve_hook_approval(
                record.record_id, approved, user_id=user_id
            )
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            if status == 404:
                await query.answer(
                    "Only the requester or an admin can resolve this.",
                    show_alert=True,
                )
            elif status == 409:
                self._pop_hook_approval_token(token)
                await query.answer("No longer pending.", show_alert=True)
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except Exception:
                    logger.debug("Failed to remove approval buttons from message")
            else:
                logger.warning(f"Hook approval resolve failed: {e}")
                await query.answer("Couldn't resolve the approval.", show_alert=True)
            return
        except Exception as e:
            logger.warning(f"Hook approval resolve failed: {e}")
            await query.answer("Couldn't resolve the approval.", show_alert=True)
            return
        await query.answer("Approved." if approved else "Denied.")

    def _fallback_swap_button_label(self, seconds: int) -> str:
        if seconds >= 3600 and seconds % 3600 == 0:
            return f"✅ Swap ({seconds // 3600}h)"
        if seconds >= 60:
            return f"✅ Swap ({seconds // 60}m)"
        return "✅ Swap"

    async def _on_fallback_prompt_event(
        self, chat_id: int, event: Dict[str, Any]
    ) -> None:
        """Post a model-swap consent prompt with inline Swap/Don't-swap buttons.

        Mirrors the hook-approval prompt: the body is the shared text
        fallback (it carries the ``/fallback approve <id>`` commands, so the
        prompt stays resolvable if the buttons fail), and authorization
        state lives server-side behind an opaque token. A plain Swap press
        applies the prompt's advertised default hold; "until reverted" rides
        the same token with ``hold_permanent``.
        """
        record_id = str(event.get("record_id") or "")
        owner = str(event.get("user_id") or "")
        thread_id = str(event.get("thread_id") or "")
        if not record_id:
            return
        self._prune_fallback_tokens()
        token = secrets.token_urlsafe(16)
        # None-vs-0 matters: 0 is a legitimate operator choice ("swap for
        # this turn only, no cross-turn hold") and must pass through, so
        # only an ABSENT value falls back to the 2h preset.
        raw_hold = event.get("default_hold_seconds")
        try:
            default_hold = 7200 if raw_hold is None else max(0, int(raw_hold))
        except (TypeError, ValueError):
            default_hold = 7200
        top_row = [
            InlineKeyboardButton(
                self._fallback_swap_button_label(default_hold),
                callback_data=f"fbap:a:{token}",
            ),
        ]
        if event.get("allow_permanent", True):
            top_row.append(
                InlineKeyboardButton(
                    "Swap until reverted", callback_data=f"fbap:p:{token}"
                )
            )
        reply_markup = InlineKeyboardMarkup([
            top_row,
            [InlineKeyboardButton("🚫 Don't swap", callback_data=f"fbap:d:{token}")],
        ])
        text = escape_html(format_fallback_prompt_message(event))
        message = None
        try:
            message = await self._send_html(chat_id, text, reply_markup=reply_markup)
        except Exception as e:
            logger.warning(f"Failed to send fallback consent prompt: {e}")
        message_id = getattr(message, "message_id", None)
        self._fallback_tokens[token] = _FallbackToken(
            record_id=record_id,
            thread_id=thread_id,
            chat_id=int(chat_id),
            nymeria_user_id=owner,
            message_id=int(message_id) if message_id is not None else None,
            default_hold_seconds=default_hold,
            expires_at=time.monotonic() + FALLBACK_TOKEN_TTL_SECONDS,
        )
        self._fallback_by_record[record_id] = token

    async def _on_fallback_prompt_resolved_event(
        self, event: Dict[str, Any]
    ) -> None:
        """Edit the original consent prompt on resolution, any surface.

        Same single-edit-path contract as hook approvals. When the thread
        ends up ON the fallback (approved or the timeout auto-swap), the
        edited message keeps a Revert button so undoing the swap stays one
        tap; decline/abort just retract the keyboard.
        """
        record_id = str(event.get("record_id") or "")
        token = self._fallback_by_record.get(record_id)
        if token is None:
            return
        record = self._pop_fallback_token(token)
        if record is None or record.message_id is None:
            return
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
                line = f"🚫 Not swapped{by}; the refusal stands."
            else:
                line = (
                    f"🚫 Not swapped{by}; the turn fails with the "
                    "original provider error."
                )
        elif outcome == "timeout":
            line = "⏰ No answer in time; auto-swapped to the fallback."
        elif outcome == "aborted":
            line = "Turn cancelled; the model-swap prompt was dropped."
        else:
            line = "No longer pending."
        reply_markup = None
        if outcome in ("approved", "timeout"):
            reply_markup = self._mint_fallback_revert_markup(
                thread_id=record.thread_id,
                chat_id=record.chat_id,
                record_id=record.record_id,
                nymeria_user_id=record.nymeria_user_id,
                message_id=record.message_id,
            )
        application = self._application
        if application is None:
            return
        try:
            await application.bot.edit_message_text(
                chat_id=record.chat_id,
                message_id=record.message_id,
                text=f"Model swap prompt.\n\n{line}",
                parse_mode="HTML",
                reply_markup=reply_markup,
            )
        except Exception as e:
            logger.debug(f"Failed to edit fallback prompt message: {e}")

    def _mint_fallback_revert_markup(
        self,
        *,
        thread_id: str,
        chat_id: int,
        record_id: str = "",
        nymeria_user_id: str = "",
        message_id: Optional[int] = None,
    ) -> "InlineKeyboardMarkup":
        """Mint a fresh Revert token for a thread now ON its fallback.

        Revert tokens live only in ``_fallback_tokens`` (never the by-record
        index; that tracks prompt messages for resolved-event edits)."""
        token = secrets.token_urlsafe(16)
        self._fallback_tokens[token] = _FallbackToken(
            record_id=record_id,
            thread_id=thread_id,
            chat_id=int(chat_id),
            nymeria_user_id=nymeria_user_id,
            message_id=message_id,
            default_hold_seconds=0,
            expires_at=time.monotonic() + FALLBACK_TOKEN_TTL_SECONDS,
        )
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("↩️ Revert", callback_data=f"fbrv:{token}")]
        ])

    async def _send_fallback_reclaim_notice(
        self, chat_id: int, thread_id: str, event: Dict[str, Any]
    ) -> None:
        """Send a primary-reclaim notice (``fallback_hold_reclaimed``, #439).

        An OFFER (the hold stays) carries the same inline Revert as a swap
        notice; an ENDED hold needs none (the thread is already back on its
        primary)."""
        text = format_fallback_hold_reclaimed_message(event)
        if str(event.get("outcome") or "") != "offered":
            try:
                await self._send_html(chat_id, escape_html(text))
            except Exception as e:
                logger.warning(f"Failed to send fallback reclaim notice: {e}")
            return
        await self._send_fallback_swap_notice(chat_id, thread_id, event, text=text)

    async def _send_fallback_swap_notice(
        self,
        chat_id: int,
        thread_id: str,
        event: Dict[str, Any],
        *,
        text: Optional[str] = None,
    ) -> None:
        """Send an applied model-swap notice with an inline Revert button.

        Shared by the interactive and autonomous SSE handlers'
        ``on_provider_fallback`` callbacks (locked decision: bots with
        buttons get notice + Revert; the text body keeps ``/fallback
        revert`` as the buttonless management path), and by the reclaim
        offer, which passes its own ``text``.
        """
        self._prune_fallback_tokens()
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
        reply_markup = None
        if hold_thread:
            reply_markup = self._mint_fallback_revert_markup(
                thread_id=hold_thread, chat_id=int(chat_id)
            )
        try:
            await self._send_html(
                chat_id,
                escape_html(text or format_provider_fallback_message(event)),
                reply_markup=reply_markup,
            )
        except Exception as e:
            logger.warning(f"Failed to send fallback swap notice: {e}")

    async def _on_fallback_prompt_button(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle a Swap / Swap-until-reverted / Don't-swap button press.

        The backend is the authorization authority (owner-or-admin via
        Act-As): a 404 means this clicker may not resolve the prompt, a 409
        means it is no longer pending. The message edit happens via the
        ``fallback_prompt_resolved`` firehose event, not here, so every
        resolution surface shares one edit path.
        """
        query = update.callback_query
        if query is None or not isinstance(query.data, str):
            return
        parts = query.data.split(":", 2)
        if len(parts) != 3:
            return
        _, verdict, token = parts
        if verdict not in ("a", "p", "d"):
            return
        self._prune_fallback_tokens()
        record = self._fallback_tokens.get(token)
        if record is None:
            await query.answer("That consent prompt expired.", show_alert=True)
            return

        callback_chat_id = None
        if query.message is not None and query.message.chat is not None:
            callback_chat_id = int(query.message.chat.id)
        elif update.effective_chat is not None:
            callback_chat_id = int(update.effective_chat.id)
        if callback_chat_id != record.chat_id:
            await query.answer(
                "That prompt belongs to another chat.", show_alert=True
            )
            return

        tg_user = update.effective_user
        if tg_user is None:
            await query.answer(
                "Couldn't verify who pressed the button.", show_alert=True
            )
            return
        try:
            user_id = await self.resolve_user_id(int(tg_user.id))
        except PlatformResolveUnavailableError:
            await self._answer_resolver_unavailable(query)
            return
        if user_id is None:
            await query.answer(UNLINKED_BUTTON_NOTICE, show_alert=True)
            return

        approved = verdict != "d"
        try:
            await self.api.resolve_fallback_approval(
                record.record_id,
                approved,
                hold_seconds=(
                    record.default_hold_seconds if verdict == "a" else None
                ),
                hold_permanent=verdict == "p",
                user_id=user_id,
            )
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            if status == 404:
                await query.answer(
                    "Only the requester or an admin can resolve this.",
                    show_alert=True,
                )
            elif status == 409:
                self._pop_fallback_token(token)
                await query.answer("No longer pending.", show_alert=True)
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except Exception:
                    logger.debug("Failed to remove fallback buttons from message")
            else:
                logger.warning(f"Fallback consent resolve failed: {e}")
                await query.answer("Couldn't resolve the prompt.", show_alert=True)
            return
        except Exception as e:
            logger.warning(f"Fallback consent resolve failed: {e}")
            await query.answer("Couldn't resolve the prompt.", show_alert=True)
            return
        await query.answer(
            "Swapping." if approved else "Staying on the primary model."
        )

    async def _on_fallback_revert_button(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle a Revert press: clear the thread's active fallback.

        Routes through the standard thread-config PATCH as the clicker, so
        ownership is enforced server-side exactly like ``/fallback revert``.
        Reverting an already-lapsed hold is an idempotent no-op.
        """
        query = update.callback_query
        if query is None or not isinstance(query.data, str):
            return
        parts = query.data.split(":", 1)
        if len(parts) != 2:
            return
        token = parts[1]
        self._prune_fallback_tokens()
        record = self._fallback_tokens.get(token)
        if record is None:
            await query.answer(
                "That button expired. Use /fallback revert.", show_alert=True
            )
            return

        callback_chat_id = None
        if query.message is not None and query.message.chat is not None:
            callback_chat_id = int(query.message.chat.id)
        elif update.effective_chat is not None:
            callback_chat_id = int(update.effective_chat.id)
        if callback_chat_id != record.chat_id:
            await query.answer(
                "That button belongs to another chat.", show_alert=True
            )
            return

        tg_user = update.effective_user
        if tg_user is None:
            await query.answer(
                "Couldn't verify who pressed the button.", show_alert=True
            )
            return
        try:
            user_id = await self.resolve_user_id(int(tg_user.id))
        except PlatformResolveUnavailableError:
            await self._answer_resolver_unavailable(query)
            return
        if user_id is None:
            await query.answer(UNLINKED_BUTTON_NOTICE, show_alert=True)
            return

        try:
            await self.api.update_thread_config(
                record.thread_id, clear_active_fallback=True, user_id=user_id
            )
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            if status in (403, 404):
                await query.answer(
                    "Only the thread owner or an admin can revert.",
                    show_alert=True,
                )
            else:
                logger.warning(f"Fallback revert failed: {e}")
                await query.answer(
                    "Couldn't revert. Use /fallback revert.", show_alert=True
                )
            return
        except Exception as e:
            logger.warning(f"Fallback revert failed: {e}")
            await query.answer(
                "Couldn't revert. Use /fallback revert.", show_alert=True
            )
            return
        self._pop_fallback_token(token)
        await query.answer("Reverted to the primary model.")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            logger.debug("Failed to remove revert button from message")

    async def _on_reaction_request_event(
        self, chat_id: int, event: Dict[str, Any]
    ) -> None:
        """Execute an outbound ``react`` tool send: set the message reaction.

        Telegram only accepts its standard reaction set from bots, so the
        emoji is validated against ``telegram.constants.ReactionEmoji`` and
        unsupported picks are dropped with a log line. Best-effort like
        notifications: failures log and drop.
        """
        emoji = str(event.get("emoji") or "").strip()
        try:
            target_chat_id = int(event.get("channel_id") or chat_id)
            message_id = int(event.get("message_id") or 0)
        except (TypeError, ValueError):
            return
        if not emoji or not message_id:
            return
        if ReactionEmoji is not None:
            allowed = {e.value for e in ReactionEmoji}
            if emoji not in allowed:
                logger.warning(
                    "Dropping Telegram reaction %r on message %s: not in the "
                    "standard reaction set",
                    emoji,
                    message_id,
                )
                return
        application = self._application
        if application is None:
            return
        try:
            await application.bot.set_message_reaction(
                chat_id=target_chat_id,
                message_id=message_id,
                reaction=emoji,
            )
            logger.info(
                "Posted reaction %s to Telegram message %s", emoji, message_id
            )
        except Exception as e:  # noqa: BLE001 - reaction delivery is best-effort
            logger.warning(
                "Failed to post Telegram reaction %s to message %s: %s",
                emoji,
                message_id,
                e,
            )

    async def _handle_sse_event(self, event: Dict[str, Any]) -> None:
        """Stream an autonomous-task event to the matching Telegram chat.

        Standard SSE event types are routed through the shared
        :func:`~triggers.sse_consumer.dispatch_event` (the same dispatcher the
        interactive ``_ChatSSEHandler`` and the Discord bot use) into a
        per-thread :class:`_AutonomousSSEHandler`. The autonomous-only event
        types (notification, task_started, task_completed) and the
        Telegram-specific delivery-mode gates are handled inline here.

        Two routing cases:
          1. ``thread_id`` starts with ``telegram_`` (the legacy default);
             chat_id is encoded in the suffix.
          2. ``thread_id`` is in ``self._reverse_bindings`` (the user has
             bound a desktop-created thread to a Telegram chat); chat_id
             comes from the binding map.
        Anything else is dispatched by another integration (Discord, etc.),
        so we silently drop it.
        """
        event_type = event.get("type", "")
        thread_id = event.get("thread_id", "")

        chat_id: Optional[int] = None
        if thread_id.startswith("telegram_"):
            try:
                chat_id = int(thread_id[len("telegram_"):])
            except ValueError:
                return
        else:
            chat_id = self.resolve_chat_id_for_thread(thread_id)
            if chat_id is None:
                return

        # Fanout-mirror events (stream_bridge fanout marker) replay a holder
        # turn that this bot already delivers via the holder's own task: a
        # prompt queued into a busy thread (e.g. a callable handoff landing
        # mid-briefing) observes and republishes the holder's output under
        # its own task id. Rendering both interleaves two copies of the same
        # turn into one chat buffer, so drop the mirror wholesale.
        if event.get("fanout"):
            return

        # Approval holds are time-critical and user-authored, so they bypass
        # the autonomous delivery-mode gate: dropping one silently would
        # guarantee a deny-on-timeout.
        if event_type == "hook_approval":
            await self._on_hook_approval_event(chat_id, event)
            return
        if event_type == "hook_approval_resolved":
            await self._on_hook_approval_resolved_event(event)
            return

        # Fallback-consent prompts bypass the same gates for the inverse
        # stake: an unanswered prompt AUTO-SWAPS the thread's model, so
        # muting a thread must not silently cost the user their say. The
        # pair is bus-only (never on the turn stream), so this is also
        # ahead of the attach firehose suppression by construction.
        if event_type == "fallback_prompt":
            await self._on_fallback_prompt_event(chat_id, event)
            return
        if event_type == "fallback_prompt_resolved":
            await self._on_fallback_prompt_resolved_event(event)
            return

        # Outbound reaction sends (the react tool) are explicit agent
        # requests like approval prompts, not autonomous transcript delivery,
        # so they also bypass the delivery-mode gates.
        if event_type == "reaction_request":
            if event.get("platform") == "telegram":
                await self._on_reaction_request_event(chat_id, event)
            return

        # Credential requests and their outcomes bypass the delivery-mode
        # gate for the approvals' reason: a muted thread must still show a
        # request its agent is waiting on. They also skip the attach
        # suppression below: every copy funnels into one once-per-
        # announcement send, so whichever arrives first delivers and none is
        # lost when an attach falls back mid-turn.
        if event_type in AUTH_PROMPT_EVENT_TYPES:
            if event_type != "auth_prompt":
                await self._announce_auth_prompt_outcome(chat_id, event)
                return
            turn = self._autonomous_state.get(thread_id)
            await self._announce_auth_prompt(
                chat_id, event, handler=turn["handler"] if turn else None
            )
            return

        delivery_mode = await self._get_telegram_autonomous_delivery(thread_id)

        if event_type == "notification":
            if event.get("in_app_only"):
                return
            if delivery_mode == "off":
                return
            message = (
                event.get("message")
                or event.get("summary")
                or event.get("content")
                or ""
            )
            if not str(message).strip():
                return
            # The sending thread's label leads every chunk, so the reader
            # knows which thread speaks; a swipe-reply to any chunk is then
            # addressed to that thread (``_reply_route_mention``).
            label = str(event.get("sender_label") or "").strip()
            header = f"<b>{escape_html(label)}</b>\n" if label else ""
            sender_thread_id = str(event.get("sender_thread_id") or "")
            for chunk in split_message(markdown_to_html(str(message)), 4000 - len(header)):
                try:
                    sent = await self._send_html(chat_id, header + chunk)
                except Exception as e:
                    logger.warning(f"Failed to send Telegram notification event: {e}")
                    continue
                self._notification_routes.remember(
                    (chat_id, sent.message_id), sender_thread_id
                )
            return

        if delivery_mode == "off":
            self._autonomous_state.pop(thread_id, None)
            return

        if delivery_mode == "notify_only":
            if event_type == "task_completed":
                self._autonomous_state.pop(thread_id, None)
                if event.get("error"):
                    err = event.get("content") or "Unknown error"
                    try:
                        await self._send_html(
                            chat_id,
                            f"<i>Autonomous task error:</i> {escape_html(str(err))}",
                        )
                    except Exception as e:
                        logger.warning(f"Failed to send autonomous error: {e}")
            return

        # Full delivery: get-or-create the per-thread handler, then route.
        state: Optional[Dict[str, Any]] = self._autonomous_state.get(thread_id)
        if state is None:
            handler = self._AutonomousSSEHandler(self, chat_id, thread_id)
            state = {"handler": handler}
            self._autonomous_state[thread_id] = state
        else:
            handler = state["handler"]

        try:
            attach = state.get("attach")

            if event_type == "task_started":
                # Attach-preferred delivery (#91): render the holder turn
                # byte-identically from GET /threads/{id}/turn/stream instead
                # of reconstructing it from converted bus events. Guarded on
                # client capability so in-process adapters and older fakes
                # keep the legacy firehose path.
                new_task_id = event.get("task_id")
                if (
                    attach is not None
                    and new_task_id
                    and new_task_id != state.get("task_id")
                ):
                    # A NEW holder turn started while the previous turn's
                    # entry is still settling (its task_completed never
                    # arrived, or the two turns' lifecycle events crossed).
                    # Orphan the old entry: the old attach keeps its own
                    # handler and an identity-guarded pop, so it cannot
                    # clobber the fresh state; a still-pending old attach
                    # is cancelled so it cannot open onto THIS turn's
                    # buffer and double-render it.
                    old_task = state.get("attach_task")
                    if (
                        attach.state == "pending"
                        and old_task is not None
                        and not old_task.done()
                    ):
                        old_task.cancel()
                    self._autonomous_state.pop(thread_id, None)
                    handler = self._AutonomousSSEHandler(self, chat_id, thread_id)
                    state = {"handler": handler}
                    self._autonomous_state[thread_id] = state
                    attach = None
                if new_task_id:
                    state["task_id"] = new_task_id
                # TODO-driven turns carry their todo_id (#247): remember it
                # so the delivery report can join the failure accounting.
                if event.get("todo_id"):
                    state["todo_id"] = event.get("todo_id")
                if attach is None and callable(
                    getattr(self.api, "reattach_turn_stream", None)
                ):
                    attach = AutonomousTurnAttach(
                        api=self.api,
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
                                chat_id,
                                thread_id,
                                h,
                                via="attach",
                                todo_id=bound.get("todo_id"),
                            )
                        ),
                        deliver_fallback_completed=(
                            lambda evt, h=handler: (
                                self._deliver_autonomous_completed(
                                    chat_id, thread_id, h, evt
                                )
                            )
                        ),
                    )
                    state["attach"] = attach
                    state["attach_task"] = asyncio.create_task(attach.run())
                return

            if event_type == "task_completed":
                if attach is not None and attach.note_task_completed(event):
                    return
                await self._deliver_autonomous_completed(
                    chat_id, thread_id, handler, event
                )
                return

            if attach is not None and attach.suppresses_firehose:
                # The attach stream renders this turn; bus transcript events
                # would double it.
                return

            # Standard SSE event types: delegate to the shared dispatcher.
            handler._tool_count = await dispatch_event(
                event, handler, handler._tool_count
            )

        except Exception as e:
            logger.error(f"Error handling autonomous event {event_type}: {e}", exc_info=True)
            # Drop state so the thread starts fresh on the next task.
            self._autonomous_state.pop(thread_id, None)

    async def _deliver_autonomous_completed(
        self,
        chat_id: int,
        thread_id: str,
        handler: "NymeriaTelegramBot._AutonomousSSEHandler",
        event: Dict[str, Any],
    ) -> None:
        """Legacy firehose completion delivery: flush or fall back to the
        aggregated content, then drop the per-thread state. Also reused as
        the turn-attach fallback when a turn is not attachable."""
        if event.get("error"):
            err = event.get("content") or "Unknown error"
            try:
                # Content-bearing bubble: counted (#247) so a turn whose
                # only output was its error notice still reports honestly.
                await handler.send_accounted(
                    f"<i>Autonomous task error:</i> {escape_html(str(err))}"
                )
            except Exception as e:
                logger.warning(f"Failed to send autonomous error: {e}")
        elif handler._reply_suppressed:
            # The turn's react call hid the reply; drop the aggregate
            # content and footer.
            pass
        else:
            # If we received no per-event responses (older API or
            # non-streaming task), fall back to the aggregated content.
            if (
                not handler._response_seen
                and not handler._text_buffer
                and not handler._tool_count
            ):
                fallback = event.get("content") or ""
                if fallback:
                    handler._text_buffer = fallback
            if handler._tool_count:
                footer = f"\n\n_Tool calls: {handler._tool_count}_"
                handler._text_buffer = (
                    handler._text_buffer + footer
                    if handler._text_buffer
                    else footer
                )
            await handler.flush_text(final=True)
        self._autonomous_state.pop(thread_id, None)
        self._finish_autonomous_delivery(
            chat_id,
            thread_id,
            handler,
            via="firehose",
            todo_id=event.get("todo_id"),
            # An errored turn already joined the ticker's #154 execution
            # accounting; only its send outcome is logged here, not
            # reported, so one bad occurrence cannot feed both streaks.
            report=not bool(event.get("error")),
        )

    def _finish_autonomous_delivery(
        self,
        chat_id: int,
        thread_id: str,
        handler: "NymeriaTelegramBot._AutonomousSSEHandler",
        *,
        via: str,
        todo_id: Optional[str] = None,
        report: bool = True,
    ) -> None:
        """Honest completion line + delivery report (#247).

        Shared body: :func:`sse_consumer.finish_autonomous_delivery`. This
        supplies the Telegram strings, this module's logger, and the bot's
        background-task machinery (strong ref + shutdown join).
        """
        finish_autonomous_delivery(
            handler,
            self.api,
            platform="telegram",
            label=f"Telegram chat {chat_id}",
            target=f"chat {chat_id}",
            thread_id=thread_id,
            via=via,
            todo_id=todo_id,
            report=report,
            spawn=self._spawn_background_task,
            log=logger,
        )

    # =========================================================================
    # Error Handler
    # =========================================================================

    async def _error_handler(self, update: object, context: ContextTypes.DEFAULT_TYPE):
        """Global error handler for unhandled exceptions."""
        logger.error("Unhandled exception:", exc_info=context.error)
        if isinstance(context.error, RetryAfter):
            logger.warning(f"Rate limited, retry after {context.error.retry_after}s")
