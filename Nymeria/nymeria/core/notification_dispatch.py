"""Notification dispatch orchestration.

Reads per-thread notification settings, creates in-app notification-center
rows, and routes outbound delivery through the channel-type registry in
:mod:`nymeria.core.notification_channels` (profiles + destinations). The only
direct platform sender kept here is the Telegram default-chat helper, which
``TelegramChannel`` reuses for its default-chat fallback.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Dict, List, Optional

import httpx

from .notifications import NOTIFICATION_SUMMARY_MAX_CHARS

if TYPE_CHECKING:
    from .notification_channels import DispatchResult
    from .thread_config import ThreadConfigManager

logger = logging.getLogger(__name__)

HTTP_TIMEOUT = 30.0


# ── Per-thread notification settings ─────────────────────────────────────────


def get_in_app_notification_level(
    thread_id: str,
    thread_config_manager: "ThreadConfigManager",
) -> str:
    """Return the ``in_app_notification_level`` for *thread_id*.

    Returns ``"notify_only"`` (the default) when the thread has no config or
    when an error occurs.
    """
    if not thread_id:
        return "notify_only"
    try:
        tc = thread_config_manager.get_config(thread_id)
        if tc is None:
            return "notify_only"
        return getattr(tc, "in_app_notification_level", "notify_only") or "notify_only"
    except Exception as e:
        logger.debug("Could not read notification level for %s: %s", thread_id, e)
        return "notify_only"


def should_notify_autonomous(
    thread_id: str,
    thread_config_manager: "ThreadConfigManager",
) -> bool:
    """Whether autonomous completions should create in-app + FCM notifications."""
    return get_in_app_notification_level(thread_id, thread_config_manager) == "all_autonomous"


# ── Telegram default-chat sender ─────────────────────────────────────────────
#
# The one direct-HTTP sender kept outside the channel registry: TelegramChannel
# reuses it for the default-chat fallback. Every other platform delivery goes
# through the channel registry in notification_channels.py.


#: Telegram rejects a message over 4096 characters; parts stay under this.
TELEGRAM_PART_MAX_CHARS = 4000


def split_telegram_text(text: str, limit: int = TELEGRAM_PART_MAX_CHARS) -> List[str]:
    """Split ``text`` into parts Telegram accepts, preferring a paragraph
    break, then a line break, then a space, then a hard cut. Short text is
    one part, unchanged."""
    parts: List[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        cut = max(window.rfind("\n\n"), window.rfind("\n"))
        if cut < limit // 2:
            cut = window.rfind(" ")
        if cut < limit // 2:
            cut = limit
        parts.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip("\n ")
    if rest or not parts:
        parts.append(rest)
    return parts


def send_telegram_default(message: str, settings) -> Optional[str]:
    """Send via the configured default Telegram chat (direct HTTP, no bot).

    A message over Telegram's length limit goes as several parts, in order;
    the send stops at the first part that fails (later parts would read out
    of context) and says how many were delivered.
    """
    bot_token = settings.telegram_bot_token
    if not bot_token:
        return None
    chat_id = settings.telegram_default_chat_id
    if not chat_id:
        return None

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    parts = split_telegram_text(message)
    message_ids: List[str] = []
    try:
        with httpx.Client(timeout=HTTP_TIMEOUT) as client:
            for part in parts:
                response = client.post(url, json={"chat_id": chat_id, "text": part})
                failure = None
                if response.status_code != 200:
                    failure = f"Telegram HTTP error: {response.status_code}"
                else:
                    result = response.json()
                    if not result.get("ok"):
                        failure = f"Telegram API error: {result.get('description', 'Unknown')}"
                    else:
                        message_ids.append(str(result.get("result", {}).get("message_id")))
                if failure:
                    if message_ids:
                        return f"{failure} (after {len(message_ids)} of {len(parts)} parts were sent)"
                    return failure
    except Exception as e:
        logger.error("Telegram notification failed: %s", e)
        if message_ids:
            return f"Telegram error: {e} (after {len(message_ids)} of {len(parts)} parts were sent)"
        return f"Telegram error: {e}"
    logger.info("Telegram notification sent: message_ids=%s", message_ids)
    if len(message_ids) == 1:
        return f"Sent to Telegram (message_id: {message_ids[0]})"
    return f"Sent to Telegram in {len(message_ids)} parts (message_ids: {', '.join(message_ids)})"


def thread_has_telegram_route(thread_id: str) -> bool:
    """Return True if *thread_id* can be delivered through the Telegram bot.

    Works in every process shape (the binding lookup no longer needs an
    in-process agent, so the Docker worker's owner alerts see bindings too).
    """
    if not thread_id:
        return False
    if thread_id.startswith("telegram_"):
        return True
    try:
        from .chat_bindings import get_chat_bindings_repo

        repo = get_chat_bindings_repo()
        return repo.lookup_thread_binding_by_thread("telegram", thread_id) is not None
    except Exception as e:
        logger.debug("Could not resolve Telegram route for %s: %s", thread_id, e)
        return False


def own_telegram_chat_thread(user_id: str, settings) -> Optional[str]:
    """The thread that reaches *user_id*'s own Telegram chat, or None.

    The fallback for a notification aimed at the user from a thread with no
    Telegram route of its own (a trigger's or a TODO's thread) when no
    default chat id is configured. Best-effort like every bus-queued
    Telegram send: "queued" means published, not seen.

    Only an account with EXACTLY ONE linked Telegram identity has an "own"
    chat. Several identities on one account (a deployment where two people
    share the owner account) give no basis for choosing, and a guess would
    send one person's alerts to the other, so there is no fallback then.

    A Telegram private chat's id IS the user's Telegram id, so the DM is the
    chat whose id is that identity. Its bound thread is used when the user
    owns the binding and the bot serving it (shared, or a user-owned bot
    that is enabled) can deliver; otherwise, when the shared bot is
    configured, the legacy per-sender thread ``telegram_<id>``, which only
    the shared bot serves. A group chat never qualifies (its id is never a
    user id). Never raises.
    """
    if not user_id:
        return None
    try:
        from .chat_bindings import get_chat_bindings_repo

        repo = get_chat_bindings_repo()
        linked = repo.linked_telegram_ids(user_id)
        if len(linked) != 1:
            return None
        telegram_id = linked[0]
        binding = repo.lookup_thread_binding_by_chat("telegram", telegram_id)
        if binding is not None and binding.user_id == user_id:
            bot_id = binding.user_telegram_bot_id
            if bot_id is None:
                return binding.thread_id
            bot = repo.get_user_telegram_bot(bot_id)
            if bot is not None and bot.enabled:
                return binding.thread_id
        if not getattr(settings, "telegram_bot_token", None):
            return None
        return f"telegram_{telegram_id}"
    except Exception as e:
        logger.debug("Could not resolve an own Telegram chat for %s: %s", user_id, e)
        return None


def notification_event_data(
    message: str, *, sender_label: str = "", sender_thread_id: str = "",
) -> Dict[str, str]:
    """The bus ``notification`` payload a chat bot renders.

    ``message`` is the body WITHOUT the label; ``sender_label`` (the sending
    thread's display label) is rendered by the bot on every chunk it posts,
    and ``sender_thread_id`` is what a swipe-reply to that post routes to.
    Both keys are omitted when there is no label, so an unlabelled event is
    byte-identical to the pre-label shape.
    """
    data = {
        "message": message,
        "summary": message[:NOTIFICATION_SUMMARY_MAX_CHARS],
    }
    if sender_label:
        data["sender_label"] = sender_label
        data["sender_thread_id"] = sender_thread_id
    return data


def publish_telegram_thread_notification(
    message: str,
    user_id: str,
    thread_id: str,
    *,
    sender_label: str = "",
    sender_thread_id: str = "",
) -> Optional[str]:
    """Queue a ``notification`` autonomous event for a Telegram-bound thread."""
    if not thread_has_telegram_route(thread_id):
        return None
    try:
        from .event_bus import publish_autonomous_event

        publish_autonomous_event(
            event_type="notification",
            thread_id=thread_id,
            user_id=user_id,
            task_id="",
            data=notification_event_data(
                message, sender_label=sender_label, sender_thread_id=sender_thread_id,
            ),
        )
        logger.info("Telegram thread notification queued for thread=%s", thread_id)
        return "Queued to Telegram thread"
    except Exception as e:
        logger.error("Telegram thread notification failed: %s", e)
        return f"Telegram thread error: {e}"


# ── Composite dispatch helpers ───────────────────────────────────────────────


def create_in_app_notification(
    message: str,
    user_id: str,
    thread_id: str,
    *,
    task_id: Optional[str] = None,
    in_app_level: Optional[str] = None,
    profile: Optional[str] = None,
    attempted: Optional[List[str]] = None,
    delivered_to: Optional[List[str]] = None,
    errors: Optional[Dict[str, str]] = None,
) -> Optional[str]:
    """Create an unread notification-center item and publish an ``in_app_only`` event.

    *in_app_level* may be passed to avoid re-reading thread config when the
    caller already knows it. If ``"off"``, the call is skipped.

    The ``profile`` / ``attempted`` / ``delivered_to`` / ``errors`` fields are
    audit-log metadata: when the notify tool dispatches through a profile,
    this is how the frontend shows badges like "sent to telegram, email" on
    the in-app row even though only the in-app channel goes through this
    helper.
    """
    if in_app_level == "off":
        return "Skipped Desktop notification (disabled for thread)"
    try:
        # Late-bound on purpose, unlike the constant above: callers' tests
        # swap the module (sys.modules) or its create_notification.
        from .notifications import create_notification

        summary = message[:NOTIFICATION_SUMMARY_MAX_CHARS]
        notification = create_notification(
            user_id=user_id,
            summary=summary,
            thread_id=thread_id if thread_id and thread_id != "default" else None,
            task_id=task_id,
            profile=profile,
            attempted=attempted,
            delivered_to=delivered_to,
            errors=errors,
        )
        try:
            from .event_bus import publish_autonomous_event

            publish_autonomous_event(
                event_type="notification",
                thread_id=thread_id if thread_id else "default",
                user_id=user_id,
                task_id=task_id or "",
                data={"summary": summary, "in_app_only": True},
            )
        except Exception:
            logger.warning("Failed to publish notification event to event bus", exc_info=True)
        logger.info("In-app notification created: id=%s user=%s", notification.id, user_id)
        return f"Sent to Desktop (notification_id: {notification.id})"
    except Exception as e:
        logger.error("In-app notification failed: %s", e)
        return f"Desktop error: {e}"


def send_via_profile(
    *,
    message: str,
    user_id: str,
    thread_id: str,
    task_id: Optional[str] = None,
    profile_name: Optional[str] = None,
    thread_default_profile: Optional[str] = None,
    user_default_profile: Optional[str] = None,
    in_app_level: Optional[str] = None,
    settings=None,
    subject: Optional[str] = None,
    sender_label: str = "",
) -> "DispatchResult":
    """Resolve a notification profile and dispatch to every destination it
    references, then write a single in-app audit-log row capturing the
    outcome.

    ``sender_label`` is the sending thread's display label (the ``notify``
    tool passes it when the user's ``show_sender_label`` preference is on);
    each channel places it (``SendContext.sender_label``). Harness alerts
    pass none: they are about a thread, not from it.

    Resolution order: explicit ``profile_name`` arg > per-thread default >
    per-user default > built-in ``"default"`` profile (auto-seeded from env
    config on first use).

    ``subject`` is an optional caller-supplied subject line, flattened to one
    line and clipped. Email uses it (behind the destination's prefix) as the
    mail subject over the full message body; every other channel, and the
    in-app row, carries it as the message's first line. Without one, email
    derives a short subject from the message and nothing else changes.
    """
    from ..config import get_settings
    from .notification_channels import (
        SendContext,
        clean_subject,
        dispatch_to_profile,
        ensure_seeded_destinations,
        resolve_profile_name,
        with_label_line,
        with_subject_line,
    )
    from .notification_destinations import get_destinations_repo

    settings = settings or get_settings()
    repo = get_destinations_repo()
    ensure_seeded_destinations(user_id=user_id, settings=settings, repo=repo)

    chosen_profile = resolve_profile_name(
        user_id=user_id,
        repo=repo,
        explicit=profile_name,
        thread_default=thread_default_profile,
        user_default=user_default_profile,
    )

    cleaned_subject = clean_subject(subject)
    ctx = SendContext(
        user_id=user_id,
        thread_id=thread_id or "",
        settings=settings,
        task_id=task_id or "",
        subject=cleaned_subject,
        sender_label=sender_label or "",
    )
    result = dispatch_to_profile(
        message=message,
        profile_name=chosen_profile,
        ctx=ctx,
        repo=repo,
    )

    if in_app_level != "off":
        create_in_app_notification(
            with_label_line(with_subject_line(message, cleaned_subject), sender_label or ""),
            user_id=user_id,
            thread_id=thread_id,
            task_id=task_id,
            in_app_level=in_app_level,
            profile=chosen_profile,
            attempted=result.attempted,
            delivered_to=result.delivered_to,
            errors=result.errors,
        )

    return result


def send_to_request_origin(
    *,
    message: str,
    user_id: str,
    sender_thread_id: str,
    sender_label: str,
    origin_thread_id: str,
    origin_platform: str,
    subject: Optional[str] = None,
) -> "DispatchResult":
    """Answer a user's ``@thread`` request in the chat it came from.

    The notification profile is NOT used: the user asked from a specific
    place and the answer goes back there. A Telegram or Discord origin gets
    a bus ``notification`` on the origin thread (the bot serving that chat
    posts it, labelled); every origin also gets an in-app row on the origin
    thread, which is the delivery itself for a desktop, CLI or MCP origin
    and the audit trail otherwise. Always labelled: an unlabelled reply in a
    chat several threads answer into is unreadable. Never raises.
    """
    from .notification_channels import DispatchResult, clean_subject, with_label_line, with_subject_line
    from .user_requests import REQUEST_REPLY_SURFACES

    text = with_subject_line(message, clean_subject(subject))
    # Only Telegram and Discord origins get requests (REQUEST_REPLY_SURFACES);
    # the in-app branch covers a record from any other origin defensively.
    surface = REQUEST_REPLY_SURFACES.get((origin_platform or "").lower())
    target = f"{surface} chat" if surface else "in-app feed"
    result = DispatchResult(profile_name="")
    result.attempted.append(target)
    if surface:
        try:
            from .event_bus import publish_autonomous_event

            publish_autonomous_event(
                event_type="notification",
                thread_id=origin_thread_id,
                user_id=user_id,
                task_id="",
                data=notification_event_data(
                    text, sender_label=sender_label, sender_thread_id=sender_thread_id,
                ),
            )
            result.delivered_to.append(target)
        except Exception as e:  # noqa: BLE001 - reported in the result
            logger.error("Request reply to %s failed: %s", origin_thread_id, e)
            result.errors[target] = str(e)
    outcome = create_in_app_notification(
        with_label_line(text, sender_label),
        user_id=user_id,
        thread_id=origin_thread_id,
        delivered_to=list(result.delivered_to),
        errors=dict(result.errors),
    )
    if not surface:
        if outcome and outcome.startswith("Sent"):
            result.delivered_to.append(target)
        else:
            result.errors[target] = outcome or "in-app notification failed"
    return result


def create_autonomous_notification(
    *,
    user_id: str,
    thread_id: str,
    task_id: Optional[str] = None,
    summary: str,
    settings,
    thread_config_manager: "ThreadConfigManager",
) -> None:
    """Create in-app notification + FCM push for an autonomous completion.

    Called by the ticker and API chat endpoint.  Checks
    ``in_app_notification_level`` before creating; always attempts FCM if
    enabled and there is content to push.
    """
    if not should_notify_autonomous(thread_id, thread_config_manager):
        return

    try:
        from .notifications import create_notification

        create_notification(
            user_id=user_id,
            summary=summary[:NOTIFICATION_SUMMARY_MAX_CHARS],
            thread_id=thread_id,
            task_id=task_id,
        )
    except Exception as e:
        logger.error("Failed to create autonomous notification: %s", e)

    if summary and settings.fcm_enabled:
        try:
            from .fcm import send_to_all_devices

            send_to_all_devices(
                data_dir=str(settings.data_dir),
                text=summary,
                thread_id=thread_id,
                task_id=task_id or "",
                summary="",
                user_id=user_id,
            )
        except Exception as e:
            logger.warning("FCM push failed during autonomous notification: %s", e)


def send_owner_alert(
    message: str,
    settings,
    *,
    user_id: str,
    thread_id: str = "",
    task_id: Optional[str] = None,
) -> None:
    """Owner-directed escalation alert (one :func:`send_via_profile` call).

    Used by the recurring-failure policy (#154: ticker consecutive-failure
    alerts, trigger health entering \"failing\"): the external destinations
    of the user's resolved profile, plus an in-app row with delivery badges
    and the live ``in_app_only`` event. Deliberately NOT
    :func:`create_autonomous_notification`: an escalation alert must not be
    silenced by ``in_app_notification_level`` or the per-thread autonomous
    gate (no ``in_app_level`` is passed, so the in-app half always lands).
    Never raises; delivery failure must not break a ticker cycle or a
    trigger fire.

    Copy convention for every caller (#406): the in-app row is the message
    cut at ``NOTIFICATION_SUMMARY_MAX_CHARS``, and a user without external
    destinations reads only that. So lead with the ``[TAG]``, the subject
    clipped by ``notifications.alert_subject`` (its tail repeats the full
    subject at the end), the verdict and the remedy with its exact command;
    put the variable detail (task text, full names, errors, paths) last.
    The instance label, when one is configured, is appended after all of it
    by :func:`_dispatch_owner_alert`; callers never add their own.
    """
    _dispatch_owner_alert(
        message, settings, user_id=user_id, thread_id=thread_id, task_id=task_id
    )


def with_instance_label(message: str, settings) -> str:
    """``message`` with ``Instance: <label>.`` appended when the deployment
    has one (``harness_report_instance_label``).

    An operator running several instances against one notification
    destination cannot otherwise tell which one is alerting (the 2026-11-23
    trigger alert that was chased on the wrong box). Deliberately no
    hostname fallback here, unlike the harness_report file stamp: a single
    instance gains nothing from "Instance: nymeria-api" on every alert.
    """
    label = str(getattr(settings, "harness_report_instance_label", None) or "").strip()
    if not label:
        return message
    return f"{message} Instance: {label}."


# One profile-store reader per data dir: building one logs at INFO and
# touches the directory, too much for every notify call.
_profile_stores: dict = {}


def _profile_store(data_dir):
    key = str(data_dir)
    store = _profile_stores.get(key)
    if store is None:
        from .user_profile import UserProfileManager

        store = _profile_stores[key] = UserProfileManager(data_dir)
    return store


class DiskThreadStores:
    """The stores a send reads a thread's notification facts from, over the data dir.

    The same four attributes the agent carries, so a caller can use either.
    Each store is built on first use and independently: the accounts store
    is only needed for the label, and a failure to open it must not also
    lose the thread's profile and in-app level, which need the config store
    alone. A store that fails to open reads as None, is logged once, and is
    retried after ``_RETRY_SECONDS`` (not on every send: opening a locked
    SQLite file can wait out its whole busy timeout).
    """

    _RETRY_SECONDS = 300.0

    def __init__(self, settings) -> None:
        self._settings = settings
        self._data_dir = _stores_data_dir(settings)
        self._built: dict = {}
        self._retry_at: dict = {}

    def _store(self, name: str, build):
        store = self._built.get(name)
        if store is not None:
            return store
        if time.monotonic() < self._retry_at.get(name, 0.0):
            return None
        try:
            store = build()
        except Exception:  # noqa: BLE001 - a send must not fail on these reads
            logger.warning(
                "Could not open the %s store under %s; notifications keep their defaults for it",
                name, self._data_dir, exc_info=True,
            )
            self._retry_at[name] = time.monotonic() + self._RETRY_SECONDS
            return None
        # setdefault so a concurrent first use keeps one instance.
        return self._built.setdefault(name, store)

    @property
    def thread_config_manager(self):
        def build():
            from .thread_config import ThreadConfigManager

            return ThreadConfigManager(self._data_dir)

        return self._store("thread config", build)

    @property
    def thread_metadata_manager(self):
        def build():
            from .thread_metadata import ThreadMetadataManager

            return ThreadMetadataManager(self._data_dir)

        return self._store("thread metadata", build)

    @property
    def accounts_repo(self):
        def build():
            from .accounts import AccountsRepo

            return AccountsRepo.from_settings(self._settings, self._data_dir / "accounts.db")

        return self._store("accounts", build)

    @property
    def profile_manager(self):
        return self._store("user profile", lambda: _profile_store(self._data_dir))


_disk_thread_stores: dict = {}


def _stores_data_dir(settings):
    """The data dir the disk stores read (a seam the test suite pins)."""
    from pathlib import Path

    return Path(settings.data_dir)


def disk_thread_stores(settings) -> Optional[DiskThreadStores]:
    """Readers for a thread's notification facts in a process with no agent.

    The Docker worker fires poll triggers' ``notify`` action and builds no
    agent, so a thread's ``notification_profile``, its
    ``in_app_notification_level`` and its label all read as their defaults
    there while the same trigger honoured them on slim (#677). These read
    the same files the API's managers write (each read goes to disk, so a
    change made in the API process is seen on the next send). One set per
    data dir: building a store logs and touches directories. None when the
    data dir is unknown; a store that cannot be opened is None on the
    returned object. Callers then keep the defaults. Never raises.
    """
    if getattr(settings, "data_dir", None) is None:
        return None
    key = str(settings.data_dir)
    stores = _disk_thread_stores.get(key)
    if stores is None:
        stores = _disk_thread_stores.setdefault(key, DiskThreadStores(settings))
    return stores


def user_default_profile(user_id: str, settings) -> Optional[str]:
    """The notification profile ``user_id`` chose as their default, or None.

    The one reader of that preference, for the harness's own sends (owner
    alerts, the watchdog's external delivery), the ``notify`` tool and the
    ``nym.notify`` workflow verb. It reads the profile store on disk, not
    the in-process agent: the Docker worker has no agent, and it raises the
    #154 alerts and fires poll triggers' ``notify`` action. Without it those
    fell straight to the built-in ``default`` profile, and a user whose
    destinations live in a differently named default profile got them in
    app only (#522).

    None means "use the built-in default", and is the answer whenever the
    choice cannot be honoured: no preference, an unreadable profile store, or
    a chosen profile that no longer exists (a deleted profile must not
    swallow an escalation). Never raises.

    A THREAD's profile is deliberately not consulted by these callers: it may
    point at a customer-facing channel, and an operator escalation does not
    belong there.
    """
    data_dir = getattr(settings, "data_dir", None)
    if not user_id or data_dir is None:
        return None
    try:
        from .notification_destinations import get_destinations_repo

        prefs = _profile_store(data_dir).get_profile(user_id).get_notification_preferences()
        chosen = str(prefs.get("default_profile") or "").strip()
        if not chosen or chosen == "default":
            return None
        if get_destinations_repo().get_profile_by_name(user_id=user_id, name=chosen) is None:
            logger.warning(
                "User %s's default notification profile %r does not exist; "
                "using the built-in default profile",
                user_id,
                chosen,
            )
            return None
        return chosen
    except Exception as e:
        logger.warning("Default notification profile lookup failed for %s: %s", user_id, e)
        return None


def _dispatch_owner_alert(
    message: str,
    settings,
    *,
    user_id: str,
    thread_id: str,
    task_id: Optional[str],
) -> Optional["DispatchResult"]:
    """The one owner-alert send: profile destinations plus the in-app row.

    Returns the dispatch result, or ``None`` when the profile machinery
    itself failed (the destinations store unreadable, a seeding fault). In
    that case the in-app row is still written here: an escalation the
    operator can find nowhere is the failure this path exists to prevent,
    and the row needs nothing the dispatch needs. Never raises.
    """
    message = with_instance_label(message, settings)
    try:
        return send_via_profile(
            message=message,
            user_id=user_id,
            thread_id=thread_id,
            task_id=task_id,
            user_default_profile=user_default_profile(user_id, settings),
            settings=settings,
        )
    except Exception as e:
        logger.error("Owner-alert dispatch failed: %s", e)
    try:
        create_in_app_notification(message, user_id, thread_id, task_id=task_id)
    except Exception as e:
        logger.error("Owner-alert in-app fallback failed: %s", e)
    return None


def send_owner_alert_with_push(
    message: str,
    settings=None,
    *,
    user_id: str,
    thread_id: str = "",
    task_id: Optional[str] = None,
) -> None:
    """:func:`send_owner_alert`, plus the FCM push the admin watches always sent.

    For the admin watches that used to call
    ``notifications.notify_user_best_effort(push=True)`` (the CLIProxy login
    watch, the service-token expiry sweep): the profile dispatch and in-app
    row of an owner alert, AND a push to every device the user registered
    when ``settings.fcm_enabled``. The push is needed because FCM never
    auto-seeds a destination, so a profile reaches a phone only if the user
    added an ``fcm`` destination by hand. It is skipped only when the profile
    already pushed to ALL the user's devices; a profile push pinned to one
    device leaves the others unreached, so the broadcast still goes (that
    one device then hears about an outage twice, the cheaper mistake).
    Exactly one in-app row is written. Never raises.
    """
    from ..config import get_settings

    settings = settings or get_settings()
    result = _dispatch_owner_alert(
        message, settings, user_id=user_id, thread_id=thread_id, task_id=task_id
    )
    if result is not None and result.pushed_all_devices:
        return
    if not getattr(settings, "fcm_enabled", False):
        return
    try:
        from .fcm import send_to_all_devices

        send_to_all_devices(
            data_dir=str(settings.data_dir),
            # The same text the profile destinations got, label included.
            text=with_instance_label(message, settings),
            thread_id=thread_id or "",
            task_id=task_id or "",
            user_id=user_id,
        )
    except Exception as e:
        logger.warning("Owner-alert push failed: %s", e)


def send_external_notifications(
    message: str,
    settings,
    *,
    user_id: str = "default",
    thread_id: str = "",
) -> List[str]:
    """Deliver to the external destinations of the user's default
    notification profile: the one they chose, else the built-in ``default``
    (the same channel-registry path the ``notify`` tool uses).

    Unlike :func:`send_via_profile`, this does NOT write an in-app notification
    row: the callers (the watchdog sweep, ``POST /notifications/external``)
    want external delivery only. Returns the destination names that accepted
    delivery; per-destination failures are isolated inside
    :func:`dispatch_to_profile` and simply omitted from the result.
    """
    from .notification_channels import (
        SendContext,
        dispatch_to_profile,
        ensure_seeded_destinations,
        resolve_profile_name,
    )
    from .notification_destinations import get_destinations_repo

    try:
        repo = get_destinations_repo()
        ensure_seeded_destinations(user_id=user_id, settings=settings, repo=repo)
        profile_name = resolve_profile_name(
            user_id=user_id,
            repo=repo,
            user_default=user_default_profile(user_id, settings),
        )
        ctx = SendContext(
            user_id=user_id, thread_id=thread_id or "", settings=settings,
        )
        result = dispatch_to_profile(
            message=message, profile_name=profile_name, ctx=ctx, repo=repo,
        )
    except Exception as e:
        logger.debug("External notifications via profile failed: %s", e)
        return []

    for name in result.delivered_to:
        logger.info("External notification delivered via destination %s", name)
    return list(result.delivered_to)
