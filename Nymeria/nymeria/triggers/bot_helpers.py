"""Shared helpers for chat-platform bot thin clients."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, Optional, Protocol

import httpx


USER_CACHE_TTL_SECONDS = 30 * 60
# A confirmed "no binding" is cached far more briefly than a hit. The natural
# onboarding order is: the new user messages the bot to learn their id from the
# rejection, the admin links that id, the user tries again. With misses cached
# for the full 30 minutes that retry was always rejected too, with nothing
# saying a wait or a bot restart would fix it (#101 entry 20 of 2026-08-24).
# Short enough to feel immediate, long enough that a stranger spamming the bot
# costs one backend lookup per half minute.
NEGATIVE_USER_CACHE_TTL_SECONDS = 30

# Defaults for the shared event-dedupe cache. A platform event id stays
# "seen" for this long, and the cache evicts down to half capacity once it
# exceeds the cap. Values match the per-bot constants the cache replaced.
SEEN_EVENT_TTL_SECONDS = 10 * 60
SEEN_EVENT_MAX = 5000


class PlatformResolverAPI(Protocol):
    async def resolve_platform_user(self, platform: str, platform_user_id: str) -> Optional[str]:
        """Resolve a platform user id to a Nymeria user id."""


class PlatformResolveUnavailableError(Exception):
    """Platform-user resolution failed for infrastructure reasons.

    Raised by ``UserResolver.resolve`` when the lookup itself failed (backend
    auth rejected the bot's service token, backend unreachable, timeout),
    as opposed to resolving cleanly to "no binding" (``None``). Bots must
    render infrastructure copy for this, never account-link instructions
    (backlog #108: an expired service token read as "account isn't linked").
    """

    def __init__(self, platform: str, cause: Exception) -> None:
        self.status_code: Optional[int] = None
        if isinstance(cause, httpx.HTTPStatusError) and cause.response is not None:
            self.status_code = cause.response.status_code
        if self.status_code is not None:
            detail = f"HTTP {self.status_code}"
        else:
            # e.g. a bare httpx.ReadTimeout() stringifies to "", keep the type.
            detail = str(cause) or type(cause).__name__
        super().__init__(f"{platform} user resolution unavailable: {detail}")


# Shared user-facing copy for PlatformResolveUnavailableError. Deliberately
# the opposite of the link instructions: the account binding may be intact.
RESOLVER_UNAVAILABLE_MESSAGE = (
    "The bot can't reach or authenticate to the Nymeria backend right now, "
    "so your account can't be looked up. This is not an account-linking "
    "problem. Ask the admin to check the service token and the bot/worker "
    "logs, then try again."
)

# Compact variant for surfaces with tight length caps (e.g. Telegram button
# alerts are limited to 200 characters).
RESOLVER_UNAVAILABLE_SHORT = (
    "Backend unavailable: the bot can't authenticate to Nymeria. "
    "Ask the admin to check the service token, then try again."
)


_PLATFORM_LABELS = {
    "discord": "Discord",
    "slack": "Slack",
    "teams": "Microsoft Teams",
    "telegram": "Telegram",
    "whatsapp": "WhatsApp",
}


# Short form for a button press by an unlinked account (Telegram caps callback
# alerts at 200 characters; Discord shows it ephemerally). The full reply with
# the id is what the sender got on their first message.
UNLINKED_BUTTON_NOTICE = (
    "This account isn't linked to this assistant yet, so it can't use these "
    "buttons. Ask whoever runs the assistant to link it."
)


def unlinked_sender_notice(
    platform: str,
    platform_user_id: int | str,
    *,
    logger: logging.Logger,
    accepts_link_code: bool = False,
) -> str:
    """Reply for a sender with no linked account; logs the admin's fix.

    The reply is for the person who messaged, usually not the operator: plain
    words, the id they need to pass on, no CLI (#101 entry 14; it used to hand
    them ``python run.py users link-platform <email> ...``). The exact admin
    command goes to the bot's log instead, which is where the operator looks.
    ``accepts_link_code`` is for the bots that parse a typed ``link <code>``.
    ``UNLINKED_BUTTON_NOTICE`` is the short form for a button press.
    """
    label = _PLATFORM_LABELS.get(platform, platform)
    logger.info(
        "Turned away unlinked %s sender %s. To link them: "
        "nymeria users link-platform <user id or email> %s %s "
        "(python3 run.py users ... from a source checkout)",
        platform,
        platform_user_id,
        platform,
        platform_user_id,
    )
    lines = [
        f"This {label} account isn't linked to this assistant yet, so I can't "
        "reply to it.",
        f"To get set up, send this ID to whoever runs the assistant: {platform_user_id}",
    ]
    if accepts_link_code:
        # No angle-bracket placeholder: Teams renders markdown with inline
        # HTML, so a bare "<code>" is swallowed as a tag.
        lines.append(
            "If they gave you a link code, send the word link, a space, then the code."
        )
    return "\n".join(lines)


def fmt_tokens(n: Optional[int]) -> str:
    """Format token counts for compact bot status messages."""
    if not n:
        return "0"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def context_bar(usage_pct: float, width: int = 20, *, code: bool = False) -> str:
    """Render a text progress bar, optionally wrapped as inline code."""
    filled = int(width * usage_pct / 100) if usage_pct else 0
    bar = "\u2588" * filled + "\u2591" * (width - filled)
    if code:
        bar = f"`{bar}`"
    return f"{bar} {usage_pct}%"


def coerce_value(value_str: str) -> Any:
    """Auto-convert command string values to bool/None/int/float/str."""
    lower = value_str.lower()
    if lower in ("true", "false"):
        return lower == "true"
    if lower == "none":
        return None
    try:
        return int(value_str)
    except ValueError:
        pass  # not an integer, try float next
    try:
        return float(value_str)
    except ValueError:
        pass  # not a numeric value, return as string
    return value_str


def safe_id(value: Any) -> str:
    """Sanitize a value into a platform-safe id fragment.

    Collapses every run of characters outside ``[A-Za-z0-9_.-]`` to a single
    hyphen, trims leading/trailing hyphens, and falls back to ``"unknown"`` for
    empty or falsy input. This is the canonical builder for the native thread
    ids and platform-scoped keys every chat-platform bot generates, so the
    charset must stay stable. ``str(value or "")`` is the safe superset: any
    non-empty string is sanitized as-is, while ``None``/``0``/``""`` and other
    falsy inputs map to ``"unknown"`` rather than a literal ``"None"``.
    """
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value or "")).strip("-") or "unknown"


def normalize_base_url(base_url: str) -> str:
    """Strip a trailing slash from a self-hosted bot server base URL."""
    return base_url.rstrip("/")


def join_api_base(base_url: str, suffix: str) -> str:
    """Append an API ``suffix`` (e.g. ``"/api/v1"``) unless already present."""
    normalized = normalize_base_url(base_url)
    return normalized if normalized.endswith(suffix) else f"{normalized}{suffix}"


def http_error_detail(exc: httpx.HTTPStatusError, *, text_limit: int = 200) -> str:
    """Extract a concise user-facing detail from an HTTP status error."""
    response = exc.response
    if response is not None:
        try:
            body = response.json()
            if isinstance(body, dict) and "detail" in body:
                return str(body["detail"])
        except Exception:  # noqa: BLE001
            pass
        text = (response.text or "").strip()
        if text:
            return text[:text_limit]
        return f"HTTP {response.status_code}"
    return str(exc)


def command_name(raw_command: str) -> str:
    """The command's first token, the only part of it safe to log.

    Arguments can be secrets (``/auth set <code> <value>``, ``/env set KEY
    <value>``), so no log line may carry more of a command than this.
    """
    parts = raw_command.split(maxsplit=1)
    return parts[0] if parts else ""


# Appended to a reply when the user's message carried a secret and the bot
# could not delete it (most platforms let a bot delete only its own messages).
SENSITIVE_INPUT_NOTICE = (
    "Your message contains a secret and I can't delete it here. Delete it "
    "from this chat yourself."
)


async def scrub_sensitive_message(
    reply: str,
    delete_invoking_message: Callable[[], Awaitable[Any]] | None,
    *,
    logger: logging.Logger,
    what: str = "a message that carried a secret",
) -> str:
    """Scrub a user's message that carried a secret; return the reply to post.

    The backend marks such a message ``sensitive_input``, on a command result
    (``data.sensitive_input``) and on the chat door's refusal of a message
    that is really a secret-carrying command. ``delete_invoking_message`` is
    the platform's way to remove the message: it raises or returns falsy when
    the platform refuses, and is None where a bot cannot delete a user's
    message at all. Whenever the message is still in the chat, the reply
    ends with ``SENSITIVE_INPUT_NOTICE``. ``what`` names the message in the
    warning and must never carry any of its text.
    """
    deleted = False
    if delete_invoking_message is not None:
        try:
            deleted = bool(await delete_invoking_message())
        except Exception as exc:  # noqa: BLE001 - the platform refused
            logger.warning("Could not delete %s: %s", what, exc)
    return reply if deleted else f"{reply}\n\n{SENSITIVE_INPUT_NOTICE}"


async def forward_backend_command(
    api: Any,
    raw_command: str,
    *,
    thread_id: str,
    user_id: str,
    surface: str,
    chat_private: bool,
    send: Callable[[str], Awaitable[None]],
    logger: logging.Logger | None = None,
    delete_invoking_message: Callable[[], Awaitable[Any]] | None = None,
) -> bool:
    """Forward a slash command to the backend command service and relay the result.

    Generic passthrough shared by the chat-platform bots: ``api`` needs only an
    ``execute_command`` method with the ``NymeriaAPIClient`` signature (the
    in-process webhook adapter mirrors it). The command result's markdown (or a
    terse fallback) is delivered through ``send``, which is expected to handle
    platform chunking/length limits (every bot's ``_send_text`` does).

    ``chat_private`` is the bot's own verdict on the chat the command was
    typed in (True only for a 1:1 chat with the sender): the backend refuses
    credential-handling commands in a shared chat, and the bot knows which
    this is where a thread id may not say.

    A result stamped ``data.sensitive_input`` means the user's message carried
    a secret (the stamp is set whether or not the command succeeded: the
    secret is in the chat either way), so the reply goes through
    ``scrub_sensitive_message`` with the platform's
    ``delete_invoking_message``. A call that fails before any result arrives
    carries no stamp, so nothing is deleted on that path.

    Returns True when the command was handled here (output or error relayed).
    Returns False when the caller should fall through to its normal chat path:
    commands with ``execution_kind == "chat_stream"`` (e.g. ``/skill``) are not
    executable by the command service and run as regular agent messages, which
    is exactly what the chat path already does with their raw text.
    """
    log = logger or logging.getLogger(__name__)
    name = command_name(raw_command)
    try:
        result = await api.execute_command(
            raw_command,
            thread_id=thread_id,
            source="user",
            actor="user",
            surface=surface,
            user_id=user_id,
            chat_private=chat_private,
        )
    except httpx.HTTPStatusError as exc:
        log.error("Backend command failed on %s: %s", surface, name, exc_info=True)
        await send(f"Error: {http_error_detail(exc)}")
        return True
    except Exception as exc:  # noqa: BLE001
        log.error("Backend command failed on %s: %s", surface, name, exc_info=True)
        await send(f"Error: {exc}")
        return True

    if not isinstance(result, dict):
        log.error(
            "Backend command returned a non-dict result on %s: %s", surface, name
        )
        await send("Command returned no output.")
        return True

    data = result.get("data")
    if (
        not result.get("success")
        and isinstance(data, dict)
        and data.get("execution_kind") == "chat_stream"
    ):
        return False

    text = str(result.get("markdown") or "").strip()
    if not text:
        text = "Done." if result.get("success") else "Command returned no output."
    if isinstance(data, dict) and data.get("sensitive_input"):
        text = await scrub_sensitive_message(
            text,
            delete_invoking_message,
            logger=log,
            what=f"the message that invoked {name} on {surface}",
        )
    await send(text)
    return True


class UserResolver:
    """Cached platform-user resolver shared by bot thin clients."""

    def __init__(
        self,
        api: PlatformResolverAPI,
        platform: str,
        *,
        ttl_seconds: int = USER_CACHE_TTL_SECONDS,
        negative_ttl_seconds: int = NEGATIVE_USER_CACHE_TTL_SECONDS,
        logger: logging.Logger | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._api = api
        self._platform = platform
        self._ttl_seconds = ttl_seconds
        self._negative_ttl_seconds = min(negative_ttl_seconds, ttl_seconds)
        self._logger = logger or logging.getLogger(__name__)
        self._clock = clock
        self._cache: dict[str, tuple[Optional[str], float]] = {}

    async def resolve(self, platform_user_id: int | str) -> Optional[str]:
        """Resolve and cache a platform user id, including confirmed misses.

        Returns the Nymeria user id, or ``None`` for a confirmed "no binding"
        (cached too, but only for ``negative_ttl_seconds``, so a fresh link
        takes effect on the sender's next try). A lookup that FAILS (backend auth/unreachable)
        raises ``PlatformResolveUnavailableError`` instead of returning
        ``None`` and is never cached, so recovery after the backend heals is
        immediate.
        """
        key = str(platform_user_id)
        now = self._clock()
        cached = self._cache.get(key)
        if cached is not None:
            value, expires_at = cached
            if now < expires_at:
                return value
        try:
            user_id = await self._api.resolve_platform_user(self._platform, key)
        except Exception as exc:  # noqa: BLE001
            error = PlatformResolveUnavailableError(self._platform, exc)
            self._logger.error(
                "resolve_platform_user(%s, %s) failed (%s): %s",
                self._platform,
                key,
                f"HTTP {error.status_code}" if error.status_code is not None else "no status",
                exc,
                exc_info=True,
            )
            raise error from exc
        ttl = self._ttl_seconds if user_id is not None else self._negative_ttl_seconds
        self._cache[key] = (user_id, now + ttl)
        return user_id

    def invalidate(self, platform_user_id: int | str) -> None:
        """Drop one cached platform-user lookup."""
        self._cache.pop(str(platform_user_id), None)


class SeenEventCache:
    """TTL cache for deduping platform events by id, shared by bot clients.

    Used by the chat-platform bot thin clients and the API-hosted webhook
    routers to drop redelivered events. Keys expire after ``ttl_seconds`` and
    the cache evicts down to half ``max_items`` once it exceeds the cap.
    """

    def __init__(
        self,
        *,
        ttl_seconds: int = SEEN_EVENT_TTL_SECONDS,
        max_items: int = SEEN_EVENT_MAX,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_items = max_items
        self._clock = clock
        self._items: dict[str, float] = {}
        self._send_locks: dict[str, asyncio.Lock] = {}

    def was_seen(self, key: str) -> bool:
        """Read-only probe: True when *key* is remembered and still fresh."""
        expires_at = self._items.get(key)
        return bool(expires_at and expires_at > self._clock())

    def mark_seen(self, key: str) -> bool:
        """Return True when *key* was already seen and still fresh."""
        now = self._clock()
        expires_at = self._items.get(key)
        if expires_at and expires_at > now:
            return True
        self._items[key] = now + self._ttl_seconds
        self._prune(now)
        return False

    def forget(self, key: str) -> None:
        """Un-see *key*: what it guarded did not happen after all."""
        self._items.pop(key, None)

    async def send_once(self, key: str, send: Callable[[], Awaitable[Any]]) -> bool:
        """Run ``send`` unless *key* was already delivered; True if it ran.

        The key is marked only AFTER ``send`` returns, and copies of one key
        take turns: a copy that arrives while another is mid-send waits for
        it, then finds the key delivered and drops out, or (when that send
        raised) makes the attempt itself. Marking before the awaited send
        would let a failed first attempt swallow the copy that could have
        retried. ``send``'s exception propagates to its own caller.
        """
        lock = self._send_locks.get(key)
        if lock is None:
            if len(self._send_locks) > self._max_items:
                self._send_locks = {
                    k: held for k, held in self._send_locks.items() if held.locked()
                }
            lock = self._send_locks[key] = asyncio.Lock()
        async with lock:
            if self.was_seen(key):
                return False
            await send()
            self.mark_seen(key)
            return True

    def _prune(self, now: float) -> None:
        # Evict every expired key; when over the cap, also evict the oldest
        # insertion-ordered keys down to half capacity. Collect into a set (which
        # holds both the expired and the oldest-over-cap keys) so a key that is
        # both is listed, and popped, only once instead of twice.
        to_evict = {key for key, expiry in self._items.items() if expiry <= now}
        if len(self._items) > self._max_items:
            stale_count = len(self._items) - (self._max_items // 2)
            to_evict.update(list(self._items)[:stale_count])
        for key in to_evict:
            self._items.pop(key, None)
