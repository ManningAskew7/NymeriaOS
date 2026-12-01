"""Notification channel-type registry.

A *channel type* is a class of delivery target — Telegram, Discord, webhook,
FCM push, Outlook email, etc. Each type knows:

- The shape of its config (which keys, which are secret).
- How to send a message given a configured destination.
- Optionally, how to *auto-seed* a default destination from the global env
  config so existing webhook setups keep working without reconfiguration.

The :class:`~nymeria.tools.notify.notify` tool and the dispatch helpers in
:mod:`nymeria.core.notification_dispatch` resolve destination/profile names
through here. Adding a new delivery channel is just:

1. Subclass :class:`ChannelType`.
2. Register it via :func:`register_channel_type`.

The agent never sees the type list — it only sees user-defined *profile*
names — so growing the registry doesn't grow the agent's tool schema.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    List,
    Optional,
    Protocol,
    runtime_checkable,
)

if TYPE_CHECKING:
    from .notification_destinations import (
        NotificationDestination,
        NotificationDestinationsRepo,
    )

logger = logging.getLogger(__name__)

HTTP_TIMEOUT = 30.0


def _send_with_egress_policy(
    method: str,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    json: Optional[Any] = None,
    timeout: float = HTTP_TIMEOUT,
):
    """Send a notification request through the shared HTTP egress policy.

    Destination URLs are user-configured and therefore attacker-controllable,
    so every outbound notification is screened (private/loopback/link-local/
    metadata targets blocked, redirects re-validated, DNS pinned) before the
    request leaves the process. ``follow_redirects=False`` preserves the prior
    httpx default; a blocked target raises ``HTTPPolicyViolation`` (a
    ``RuntimeError``) which the callers already surface as a send error.
    """
    from .http_policy import httpx_request_with_policy

    response, _chain, _decision = httpx_request_with_policy(
        method,
        url,
        headers=headers,
        json=json,
        timeout=timeout,
        follow_redirects=False,
    )
    return response


# ---------------------------------------------------------------------------
# Send context + result
# ---------------------------------------------------------------------------


@dataclass
class SendContext:
    """Per-call delivery context shared with every channel type.

    ``settings`` is the global :class:`~nymeria.config.Settings` so legacy
    channel-type implementations can read shared config like
    ``telegram_bot_token`` during the auto-seed transition.

    ``subject`` is a CALLER-SUPPLIED subject line (the ``notify`` tool's
    ``subject`` argument), already normalized by :func:`clean_subject`, or
    ``""`` when the caller gave none. A channel that declares
    ``handles_subject = True`` (email) reads it here; for every other
    channel :func:`dispatch_to_profile` puts it on the message's first line
    instead, so the channel ``send`` signature never changes.

    ``sender_label`` is the sending thread's display label (``Label``, or
    ``Label (id)`` when another of the user's threads shares the label), or
    ``""`` for an unlabelled send. Same split as the subject: a channel that
    declares ``handles_label = True`` places it itself (Telegram renders it
    bold, and not at all in the sender's own chat; email names it in the
    footer); every other channel gets it as a ``[Label]`` first line.
    """

    user_id: str
    thread_id: str
    settings: Any
    task_id: str = ""
    subject: str = ""
    sender_label: str = ""


@dataclass
class SendResult:
    """Outcome of a single destination send.

    ``ok=True`` means the message reached the channel (or was reliably queued
    for it, e.g. Telegram-bound thread event). ``detail`` is a short human
    string suitable for the in-app audit-log row. ``all_devices`` is set by a
    push channel whose send went to EVERY device the user registered (not to
    one pinned device), so a caller that would otherwise broadcast a push of
    its own can tell the broadcast already happened.
    """

    ok: bool
    detail: str = ""
    all_devices: bool = False

    @classmethod
    def success(cls, detail: str = "") -> "SendResult":
        return cls(ok=True, detail=detail)

    @classmethod
    def error(cls, detail: str) -> "SendResult":
        return cls(ok=False, detail=detail)


def _queued_result(routed: str, detail: str = "") -> SendResult:
    """A Telegram event-bus queue attempt as a send outcome.

    ``publish_telegram_thread_notification`` answers "Queued ..." when the
    event went out and an error string when publishing raised; only the first
    is a delivery (the error used to be recorded as a success).
    """
    if routed.startswith("Queued"):
        return SendResult.success(detail or routed)
    return SendResult.error(routed)


# ---------------------------------------------------------------------------
# Subject lines
# ---------------------------------------------------------------------------

#: Target length of a subject derived from the message (email channel).
DERIVED_SUBJECT_MAX_CHARS = 80

#: Cap on a caller-supplied subject after it is flattened to one line.
EXPLICIT_SUBJECT_MAX_CHARS = 150

#: Used when the message has no non-blank line to derive a subject from.
DEFAULT_SUBJECT = "Nymeria notification"

_SENTENCE_ENDS = ".!?"


def _one_line(text: object) -> str:
    return " ".join(str(text or "").split())


def _clip_subject(flat: str, limit: int) -> str:
    """Cut a one-line ``flat`` to at most ``limit`` characters.

    A string within the limit is returned unchanged. Otherwise the cut lands
    on the last sentence end (``.``, ``!`` or ``?`` followed by a space) in
    the back half of the limit, else on the last word boundary there with
    "..." appended, else (one very long word) on a plain character cut that
    never splits a combining-mark cluster.
    """
    if len(flat) <= limit:
        return flat
    floor = limit // 2
    for end in range(limit, floor - 1, -1):
        # ``end`` is the subject length; flat[end] exists because len > limit.
        if flat[end - 1] in _SENTENCE_ENDS and flat[end].isspace():
            return flat[:end]
    space = flat.rfind(" ", floor, limit - 2)
    if space > 0:
        return flat[:space].rstrip(" ,;:") + "..."
    from .notifications import clip_alert_subject

    return clip_alert_subject(flat, limit)


def clean_subject(subject: object) -> str:
    """Normalize a caller-supplied subject: one line, at most
    :data:`EXPLICIT_SUBJECT_MAX_CHARS`. ``""`` means "no subject"."""
    return _clip_subject(_one_line(subject), EXPLICIT_SUBJECT_MAX_CHARS)


def derive_subject(message: str) -> str:
    """A short subject from the message itself: its first non-blank line,
    cut to about :data:`DERIVED_SUBJECT_MAX_CHARS` at a sentence end or a
    word boundary. A first line already within the limit is used as is."""
    for line in str(message or "").splitlines():
        flat = _one_line(line)
        if flat:
            return _clip_subject(flat, DERIVED_SUBJECT_MAX_CHARS)
    return DEFAULT_SUBJECT


def email_subject(message: str, *, subject: str = "", prefix: str = "") -> str:
    """The email subject: ``prefix`` plus the caller's subject (cleaned) or
    one derived from ``message``. A subject that already starts with the
    prefix (an agent often writes the tag into its own text) is not
    prefixed a second time."""
    chosen = clean_subject(subject) or derive_subject(message)
    prefix = (prefix or "").strip()
    if not prefix or _already_prefixed(chosen, prefix):
        return chosen
    return f"{prefix} {chosen}"


def _already_prefixed(subject: str, prefix: str) -> bool:
    """Whether ``subject`` already opens with the destination's ``prefix``.

    Two shapes count. The prefix itself, ending on a word boundary (prefix
    ``Nym`` does not claim ``Nymph ...``). And, for a bracket-tag prefix, a
    leading tag of the same family: with prefix ``[Nymeria Ops]`` a subject an
    agent opened with ``[Nymeria Ops / EmailManager]`` is already tagged, and
    prefixing it again produced the doubled subject of the 2026-11-10 report.
    Case-insensitive.
    """
    subject, prefix = subject.casefold(), prefix.casefold()

    def _opens_with(lead: str) -> bool:
        if not subject.startswith(lead):
            return False
        return len(subject) == len(lead) or not subject[len(lead)].isalnum()

    if _opens_with(prefix):
        return True
    if prefix.startswith("[") and prefix.endswith("]") and len(prefix) > 2:
        return _opens_with(prefix[:-1])
    return False


def with_label_line(message: str, label: str) -> str:
    """The text a channel without its own label placement carries: the
    sending thread's label as a ``[Label]`` first line, then the message.
    No label: the message, byte-identical."""
    if not label:
        return message
    return f"[{label}]\n{message}"


def with_subject_line(message: str, subject: str) -> str:
    """The text a subject-less surface carries: the subject as its first
    line, then the message. No subject: the message, byte-identical."""
    if not subject:
        return message
    return f"{subject}\n\n{message}"


# ---------------------------------------------------------------------------
# Protocol + base
# ---------------------------------------------------------------------------


@runtime_checkable
class ChannelType(Protocol):
    """Contract every registered channel type implements."""

    name: str
    description: str
    config_fields: List[Dict[str, Any]]  # UI hints: [{"key": "...", "label": "...", "secret": False, "required": True}]

    def send(
        self,
        message: str,
        destination: "NotificationDestination",
        ctx: SendContext,
        repo: "NotificationDestinationsRepo",
    ) -> SendResult: ...

    def auto_seed(self, settings: Any) -> Optional[Dict[str, Any]]: ...


class _BaseChannel:
    """Convenience base — concrete channels only override what they need."""

    name: str = ""
    description: str = ""
    config_fields: List[Dict[str, Any]] = []
    #: True when the channel places ``SendContext.sender_label`` itself.
    #: Otherwise :func:`dispatch_to_profile` puts it on the first line.
    handles_label: bool = False

    #: True when the channel has its own subject field and reads
    #: ``SendContext.subject`` itself. Otherwise (the default, and for any
    #: registered channel without the attribute) dispatch puts a caller
    #: subject on the message's first line.
    handles_subject: bool = False

    def auto_seed(self, settings: Any) -> Optional[Dict[str, Any]]:
        """Return ``{"config": {...}, "secret_fields": {...}}`` to bootstrap a
        default destination from existing env vars, or ``None`` to skip.
        """
        return None


# ---------------------------------------------------------------------------
# Concrete channel types
# ---------------------------------------------------------------------------


class TelegramChannel(_BaseChannel):
    """Telegram. Route order, first that applies wins:

    1. The current thread's own Telegram chat (a ``telegram_<chat>`` thread
       or a bound thread): queued on the event bus, and the bot serving that
       chat delivers it.
    2. An explicit default chat (the destination's ``chat_id`` or
       ``TELEGRAM_DEFAULT_CHAT_ID``): sent directly with the bot token.
    3. The user's OWN Telegram chat, when the account has exactly one linked
       Telegram identity
       (:func:`~.notification_dispatch.own_telegram_chat_thread`), queued
       like 1. Without it, a trigger or TODO alert from a thread with no
       Telegram route went nowhere whenever no default chat was set, even
       though the user talks to the bot every day (2026-10-19: a trigger
       paused for a month, its alert undelivered).

    The sender label (``ctx.sender_label``) is placed here, not by the
    dispatcher: routes 1 and 3 hand it to the bot as event fields so it is
    rendered bold on every chunk (and swipe-replies can route back), route 1
    drops it (the chat IS the sender's), route 2 puts it on the first line
    of the text it sends itself.
    """

    name = "telegram"
    handles_label = True
    description = "Send via the Telegram Bot API"
    config_fields = [
        {"key": "chat_id", "label": "Chat ID", "secret": False, "required": False,
         "help": "Optional default chat. Leave blank to use the thread's own Telegram chat, else your own chat with the bot."},
        {"key": "bot_token", "label": "Bot Token", "secret": True, "required": False,
         "help": "Override TELEGRAM_BOT_TOKEN for this destination."},
    ]

    def send(self, message, destination, ctx, repo):
        from .notification_dispatch import (
            own_telegram_chat_thread,
            publish_telegram_thread_notification,
            send_telegram_default,
        )

        # Route 1: the sender's own chat, so no label.
        routed = publish_telegram_thread_notification(
            message, ctx.user_id, ctx.thread_id,
        )
        if routed is not None:
            return _queued_result(routed)

        chat_id = destination.config.get("chat_id") or getattr(
            ctx.settings, "telegram_default_chat_id", None,
        )
        if not chat_id:
            own_thread = own_telegram_chat_thread(ctx.user_id, ctx.settings)
            if own_thread:
                routed = publish_telegram_thread_notification(
                    message, ctx.user_id, own_thread,
                    sender_label=ctx.sender_label,
                    sender_thread_id=ctx.thread_id if ctx.sender_label else "",
                )
                if routed is not None:
                    return _queued_result(routed, "Queued to your own Telegram chat")
        bot_token = repo.get_secret_field(
            dest_id=destination.id, field_name="bot_token",
        ) or getattr(ctx.settings, "telegram_bot_token", None)
        if not chat_id or not bot_token:
            return SendResult.error("Telegram not configured (chat_id or bot_token missing)")

        class _Shim:
            telegram_bot_token = bot_token
            telegram_default_chat_id = chat_id

        result = send_telegram_default(with_label_line(message, ctx.sender_label), _Shim())
        if result is None:
            return SendResult.error("Telegram not configured")
        if result.startswith("Sent") or result.startswith("Queued"):
            return SendResult.success(result)
        return SendResult.error(result)

    def auto_seed(self, settings):
        if not getattr(settings, "telegram_bot_token", None):
            return None
        return {
            "config": {
                "chat_id": getattr(settings, "telegram_default_chat_id", "") or "",
            },
            "secret_fields": {},
        }


class DiscordChannel(_BaseChannel):
    """Discord via incoming webhook URL."""

    name = "discord"
    description = "Send via a Discord channel webhook"
    config_fields = [
        {"key": "webhook_url", "label": "Webhook URL", "secret": True, "required": True,
         "help": "Discord channel incoming webhook URL"},
        {"key": "username", "label": "Display name", "secret": False, "required": False,
         "help": "Sender display name (default: Nymeria)"},
    ]

    def send(self, message, destination, ctx, repo):
        webhook_url = repo.get_secret_field(
            dest_id=destination.id, field_name="webhook_url",
        )
        if not webhook_url:
            webhook_url = getattr(ctx.settings, "discord_webhook_url", None)
        if not webhook_url:
            return SendResult.error("Discord webhook URL not configured")
        username = destination.config.get("username") or "Nymeria"
        try:
            response = _send_with_egress_policy(
                "POST",
                webhook_url,
                json={"content": message, "username": username},
            )
            if response.status_code in (200, 204):
                return SendResult.success("Sent to Discord")
            return SendResult.error(f"Discord HTTP {response.status_code}")
        except Exception as exc:
            logger.error("Discord notification failed: %s", exc)
            return SendResult.error(f"Discord error: {exc}")

    def auto_seed(self, settings):
        url = getattr(settings, "discord_webhook_url", None)
        if not url:
            return None
        return {"config": {}, "secret_fields": {"webhook_url": url}}


class SlackChannel(_BaseChannel):
    """Slack via incoming webhook URL."""

    name = "slack"
    description = "Send via a Slack incoming webhook"
    config_fields = [
        {"key": "webhook_url", "label": "Webhook URL", "secret": True, "required": True,
         "help": "Slack incoming webhook URL"},
        {"key": "username", "label": "Display name", "secret": False, "required": False,
         "help": "Sender display name (default: Nymeria)"},
    ]

    def send(self, message, destination, ctx, repo):
        webhook_url = repo.get_secret_field(
            dest_id=destination.id, field_name="webhook_url",
        )
        if not webhook_url:
            webhook_url = getattr(ctx.settings, "slack_webhook_url", None)
        if not webhook_url:
            return SendResult.error("Slack webhook URL not configured")
        username = destination.config.get("username") or "Nymeria"
        try:
            response = _send_with_egress_policy(
                "POST",
                webhook_url,
                json={"text": message, "username": username},
            )
            if response.status_code == 200 and response.text == "ok":
                return SendResult.success("Sent to Slack")
            return SendResult.error(f"Slack error: {response.text[:100]}")
        except Exception as exc:
            logger.error("Slack notification failed: %s", exc)
            return SendResult.error(f"Slack error: {exc}")

    def auto_seed(self, settings):
        url = getattr(settings, "slack_webhook_url", None)
        if not url:
            return None
        return {"config": {}, "secret_fields": {"webhook_url": url}}


class TeamsChannel(_BaseChannel):
    """Microsoft Teams via Graph API + Outlook OAuth token cache."""

    name = "teams"
    description = "Post to a Microsoft Teams channel via Graph API"
    config_fields = [
        {"key": "team_id", "label": "Team ID", "secret": False, "required": True},
        {"key": "channel_id", "label": "Channel ID", "secret": False, "required": True},
        {"key": "account_id", "label": "Outlook account ID", "secret": False, "required": False,
         "help": "Which authenticated Microsoft account to send as. Defaults to the user's primary."},
    ]

    def send(self, message, destination, ctx, repo):
        team_id = destination.config.get("team_id")
        channel_id = destination.config.get("channel_id")
        if not team_id or not channel_id:
            return SendResult.error("Teams team_id / channel_id missing")
        try:
            from ..tools.outlook_email import (
                GRAPH_BASE,
                OAuthAccountSelectionError,
                get_access_token,
            )
        except ImportError:
            return SendResult.error("outlook_email module unavailable")

        account_id = destination.config.get("account_id") or getattr(
            ctx.settings, "teams_account_id", None,
        )
        # Deliberately no thread_id: the Microsoft token is shared between mail
        # and Teams, but a thread's MAIL binding is not its Teams identity.
        # Teams picks by explicit account (destination or TEAMS_ACCOUNT_ID) and
        # fails closed only when several accounts exist and none is named.
        try:
            token = get_access_token(ctx.user_id, account_id)
        except OAuthAccountSelectionError as exc:
            return SendResult.error(str(exc))
        if not token:
            return SendResult.error("No authenticated Microsoft account")

        url = f"{GRAPH_BASE}/teams/{team_id}/channels/{channel_id}/messages"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        payload = {"body": {"contentType": "text", "content": message}}
        try:
            response = _send_with_egress_policy(
                "POST", url, headers=headers, json=payload,
            )
            if response.status_code == 201:
                return SendResult.success("Sent to Teams")
            try:
                err = response.json().get("error", {}).get("message", response.text[:200])
            except Exception:
                err = response.text[:200]
            return SendResult.error(f"Teams HTTP {response.status_code}: {err}")
        except Exception as exc:
            logger.error("Teams notification failed: %s", exc)
            return SendResult.error(f"Teams error: {exc}")

    def auto_seed(self, settings):
        team_id = getattr(settings, "teams_team_id", None)
        channel_id = getattr(settings, "teams_channel_id", None)
        if not team_id or not channel_id:
            return None
        return {
            "config": {
                "team_id": team_id,
                "channel_id": channel_id,
                "account_id": getattr(settings, "teams_account_id", "") or "",
            },
            "secret_fields": {},
        }


class WebhookChannel(_BaseChannel):
    """Generic JSON-POST webhook. Lets users wire to anything (ntfy.sh,
    Home Assistant, IFTTT, custom backends) without a per-service channel
    type. Payload schema:

    ``{"message": str, "summary": str, "user_id": str, "thread_id": str,
    "task_id": str}``

    Optional bearer token (secret) and a small dict of custom headers (also
    secret since auth headers are common) are sent on the request.
    """

    name = "webhook"
    description = "POST JSON to any URL"
    config_fields = [
        {"key": "url", "label": "URL", "secret": False, "required": True,
         "help": "POST endpoint"},
        {"key": "method", "label": "HTTP method", "secret": False, "required": False,
         "help": "POST (default) or PUT"},
        {"key": "bearer_token", "label": "Bearer token", "secret": True, "required": False,
         "help": "Sent as Authorization: Bearer <token>"},
        {"key": "extra_headers_json", "label": "Extra headers (JSON)", "secret": True, "required": False,
         "help": "JSON object of additional headers, e.g. {\"X-Auth\": \"...\"}"},
    ]

    def send(self, message, destination, ctx, repo):
        import json as _json

        url = destination.config.get("url")
        if not url:
            return SendResult.error("Webhook URL missing")
        method = (destination.config.get("method") or "POST").upper()
        headers: Dict[str, str] = {"Content-Type": "application/json"}

        token = repo.get_secret_field(dest_id=destination.id, field_name="bearer_token")
        if token:
            headers["Authorization"] = f"Bearer {token}"

        extra = repo.get_secret_field(
            dest_id=destination.id, field_name="extra_headers_json",
        )
        if extra:
            try:
                headers.update(_json.loads(extra))
            except Exception as exc:
                logger.warning("Webhook extra_headers_json parse failed: %s", exc)

        payload = {
            "message": message,
            "summary": message[:200],
            "user_id": ctx.user_id,
            "thread_id": ctx.thread_id,
            "task_id": ctx.task_id,
        }
        try:
            response = _send_with_egress_policy(method, url, headers=headers, json=payload)
            if 200 <= response.status_code < 300:
                return SendResult.success(f"Sent webhook to {url}")
            return SendResult.error(f"Webhook HTTP {response.status_code}: {response.text[:120]}")
        except Exception as exc:
            logger.error("Webhook notification failed: %s", exc)
            return SendResult.error(f"Webhook error: {exc}")


class FCMChannel(_BaseChannel):
    """Firebase Cloud Messaging push notifications.

    Reuses the per-user FCM token registry built for autonomous task
    completions (see :mod:`nymeria.core.fcm`). When ``device_token`` is set
    on the destination, sends to that specific device only; otherwise
    broadcasts to every device the user has registered.
    """

    name = "fcm"
    description = "Push to mobile / WearOS devices via Firebase Cloud Messaging"
    config_fields = [
        {"key": "device_token", "label": "Device token", "secret": True, "required": False,
         "help": "Send only to this device. Leave blank to broadcast to all the user's devices."},
    ]

    def send(self, message, destination, ctx, repo):
        if not getattr(ctx.settings, "fcm_enabled", False):
            return SendResult.error("FCM not enabled in settings")
        try:
            from .fcm import send_push, send_to_all_devices
        except ImportError as exc:
            return SendResult.error(f"FCM unavailable: {exc}")

        token = repo.get_secret_field(
            dest_id=destination.id, field_name="device_token",
        )
        try:
            if token:
                send_push(
                    token=token,
                    text=message,
                    thread_id=ctx.thread_id,
                    task_id=ctx.task_id,
                    summary=message[:200],
                )
                return SendResult.success("Sent FCM push to device")
            send_to_all_devices(
                data_dir=str(ctx.settings.data_dir),
                text=message,
                thread_id=ctx.thread_id,
                task_id=ctx.task_id,
                summary=message[:200],
                user_id=ctx.user_id,
            )
            return SendResult(
                ok=True, detail="Sent FCM push to all user devices", all_devices=True
            )
        except Exception as exc:
            logger.error("FCM notification failed: %s", exc)
            return SendResult.error(f"FCM error: {exc}")


def _email_footer(ctx: "SendContext", reply_to: str = "") -> str:
    """Who sent an alert email, and where a reply goes (never to it).

    The mail goes out as the Outlook account, so a reply lands in THAT
    mailbox's inbox (and whatever automation reads it), or at the
    destination's ``reply_to``, never back in the thread that raised the
    alert (harness report 2026-11-22).
    """
    if ctx.sender_label:
        sender = f'Nymeria thread "{ctx.sender_label}"'
        if ctx.thread_id and ctx.thread_id not in ctx.sender_label:
            sender += f" ({ctx.thread_id})"
    else:
        sender = f'Nymeria thread "{ctx.thread_id}"' if ctx.thread_id else "Nymeria"
    where = f"they go to {reply_to}" if reply_to else "they arrive in the sending mailbox's inbox"
    return (
        f"\n\n(Sent by {sender}. Replies to this email are not read by that thread: "
        f"{where}. Message the thread directly to answer it.)"
    )


class EmailOutlookChannel(_BaseChannel):
    """Email via the user's authenticated Outlook (Microsoft Graph) account.

    Reuses the OAuth token cache built for the ``outlook_*`` tools so users
    do NOT need to configure SMTP — if they have authenticated Outlook for
    any other Nymeria feature, this channel works immediately.
    """

    name = "email_outlook"
    description = "Send email via your authenticated Outlook account"
    # Subject: destination prefix + the caller's subject, or one derived
    # from the message (email_subject). The body is always the full message.
    handles_subject = True
    # The sender label goes in the footer (_email_footer), not the body.
    handles_label = True
    config_fields = [
        {"key": "to", "label": "Recipient email", "secret": False, "required": True,
         "help": "One or more addresses, comma-separated."},
        {"key": "cc", "label": "CC", "secret": False, "required": False,
         "help": "Addresses copied on every message, comma-separated."},
        {"key": "reply_to", "label": "Reply-To", "secret": False, "required": False,
         "help": "Where replies go instead of the sending mailbox, e.g. a person who triages alerts."},
        {"key": "subject_prefix", "label": "Subject prefix", "secret": False, "required": False,
         "help": "Prepended to the subject, e.g. '[Nymeria]'"},
        {"key": "account_id", "label": "Outlook account ID", "secret": False, "required": False,
         "help": "Which authenticated Outlook account to send from. Defaults to the user's primary."},
    ]

    def send(self, message, destination, ctx, repo):
        to_addr = str(destination.config.get("to") or "").strip()
        if not to_addr:
            return SendResult.error("Email 'to' missing")
        try:
            from ..tools.outlook_email import (
                GRAPH_BASE,
                OAuthAccountSelectionError,
                _parse_recipients,
                get_access_token,
            )
        except ImportError:
            return SendResult.error("outlook_email module unavailable")

        account_id = destination.config.get("account_id") or None
        try:
            token = get_access_token(ctx.user_id, account_id, thread_id=ctx.thread_id)
        except OAuthAccountSelectionError as exc:
            return SendResult.error(str(exc))
        if not token:
            return SendResult.error("No authenticated Outlook account")

        subject = email_subject(
            message,
            subject=ctx.subject,
            prefix=destination.config.get("subject_prefix") or "",
        )

        reply_to = str(destination.config.get("reply_to") or "").strip()
        mail: Dict[str, Any] = {
            "subject": subject,
            "body": {"contentType": "Text", "content": message + _email_footer(ctx, reply_to)},
            "toRecipients": _parse_recipients(to_addr),
        }
        cc = str(destination.config.get("cc") or "").strip()
        if cc:
            mail["ccRecipients"] = _parse_recipients(cc)
        if reply_to:
            mail["replyTo"] = _parse_recipients(reply_to)
        payload = {"message": mail, "saveToSentItems": True}
        try:
            response = _send_with_egress_policy(
                "POST",
                f"{GRAPH_BASE}/me/sendMail",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            if response.status_code in (200, 202):
                return SendResult.success(f"Sent email to {to_addr}")
            return SendResult.error(
                f"Email HTTP {response.status_code}: {response.text[:120]}",
            )
        except Exception as exc:
            logger.error("Email (Outlook) notification failed: %s", exc)
            return SendResult.error(f"Email error: {exc}")


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


_REGISTRY: Dict[str, ChannelType] = {}


def register_channel_type(channel: ChannelType) -> None:
    """Register a channel type. Idempotent — later registrations replace
    earlier ones for the same ``name``.
    """
    _REGISTRY[channel.name] = channel
    logger.debug("Registered notification channel type: %s", channel.name)


def get_channel_type(name: str) -> Optional[ChannelType]:
    return _REGISTRY.get(name)


def list_channel_types() -> List[ChannelType]:
    return list(_REGISTRY.values())


def list_channel_type_names() -> List[str]:
    return sorted(_REGISTRY.keys())


# Register built-ins on import.
for _ch in (
    TelegramChannel(),
    DiscordChannel(),
    SlackChannel(),
    TeamsChannel(),
    WebhookChannel(),
    FCMChannel(),
    EmailOutlookChannel(),
):
    register_channel_type(_ch)


# ---------------------------------------------------------------------------
# Auto-seed
# ---------------------------------------------------------------------------


_AUTO_SEED_DEFAULT_NAMES: Dict[str, str] = {
    "telegram": "telegram-default",
    "discord": "discord-default",
    "slack": "slack-default",
    "teams": "teams-default",
}


def ensure_seeded_destinations(
    *,
    user_id: str,
    settings: Any,
    repo: "NotificationDestinationsRepo",
    default_profile_name: str = "default",
) -> List[str]:
    """Idempotent: for every channel type with an ``auto_seed`` payload and
    no existing destination of the same default name, create one. If the
    user has no profile named *default_profile_name*, create one whose
    destination list is the freshly-seeded set merged with whatever already
    exists with the default names.

    A default name the user deleted or renamed away is tombstoned by the repo
    (#263) and is skipped here entirely: not re-created, and not listed in a
    freshly created default profile. This runs on every listing and notify,
    so without the tombstone a delete could never stick while the env config
    stayed set. An explicit re-create of the name lifts the tombstone.

    Returns the destination names that were created (empty if everything was
    already seeded). Safe to call on every startup or first notify call.
    """
    from .notification_destinations import (
        DestinationAlreadyExists,
        DestinationTombstoned,
    )

    created: List[str] = []
    seeded_names: List[str] = []
    candidates: List[tuple[ChannelType, Dict[str, Any], str]] = []
    for channel in list_channel_types():
        seed = channel.auto_seed(settings)
        default_name = _AUTO_SEED_DEFAULT_NAMES.get(channel.name)
        if seed and default_name:
            candidates.append((channel, seed, default_name))
    if not candidates:
        return created

    tombstoned = repo.tombstoned_destination_names(
        user_id=user_id, names=[name for _, _, name in candidates],
    )
    for channel, seed, default_name in candidates:
        # A live destination is authoritative: it belongs in a fresh default
        # profile even if a stale tombstone somehow shares its name. The
        # tombstone only decides whether to CREATE.
        existing = repo.get_destination_by_name(user_id=user_id, name=default_name)
        if existing is not None:
            seeded_names.append(default_name)
            continue
        if default_name in tombstoned:
            continue
        try:
            repo.create_destination(
                user_id=user_id,
                name=default_name,
                type=channel.name,
                config=seed.get("config") or {},
                secret_fields=seed.get("secret_fields") or {},
                enabled=True,
                seed=True,
            )
        except DestinationAlreadyExists:
            # Race: another caller (or a prior partial seed) created it
            # between get_destination_by_name and create_destination. Safe
            # to ignore; idempotency is the whole point of this function.
            logger.debug("ensure_seeded_destinations: race for %s", default_name)
            seeded_names.append(default_name)
            continue
        except DestinationTombstoned:
            # Race the other way: a delete landed after the tombstone read
            # above. The repo re-checked inside its own transaction, so the
            # user's delete stands and the seed steps aside.
            logger.debug("ensure_seeded_destinations: tombstoned %s", default_name)
            continue
        seeded_names.append(default_name)
        created.append(default_name)

    profile = repo.get_profile_by_name(user_id=user_id, name=default_profile_name)
    if profile is None and seeded_names:
        try:
            repo.create_profile(
                user_id=user_id,
                name=default_profile_name,
                destination_names=seeded_names,
            )
        except Exception:
            logger.debug(
                "ensure_seeded_destinations: profile creation race for user=%s",
                user_id,
            )
    elif profile is not None and created:
        # Existing profile -- append newly-seeded names that aren't yet listed.
        merged = list(profile.destination_names)
        for name in created:
            if name not in merged:
                merged.append(name)
        if merged != profile.destination_names:
            repo.update_profile(
                user_id=user_id,
                profile_id=profile.id,
                destination_names=merged,
            )

    return created


# ---------------------------------------------------------------------------
# Profile resolution + dispatch
# ---------------------------------------------------------------------------


@dataclass
class DispatchResult:
    """Aggregate outcome of sending a notification through a profile."""

    profile_name: str
    attempted: List[str] = field(default_factory=list)
    delivered_to: List[str] = field(default_factory=list)
    errors: Dict[str, str] = field(default_factory=dict)
    #: True when a delivered destination pushed to every device the user
    #: registered (``SendResult.all_devices``). A push pinned to one device
    #: does not set it: the user's other devices have not been reached.
    pushed_all_devices: bool = False

    def any_success(self) -> bool:
        return bool(self.delivered_to)


def resolve_profile_name(
    *,
    user_id: str,
    repo: "NotificationDestinationsRepo",
    explicit: Optional[str] = None,
    thread_default: Optional[str] = None,
    user_default: Optional[str] = None,
    fallback: str = "default",
) -> str:
    """Pick the active profile name in resolution order.

    Resolution: per-call ``explicit`` > thread override > user default >
    ``fallback`` (built-in "default"). Returned name is NOT validated to
    exist — :func:`dispatch_to_profile` handles missing profiles by treating
    them as empty (delivering nothing) so the caller's audit-log entry still
    records the attempt.
    """
    if explicit:
        return explicit
    if thread_default:
        return thread_default
    if user_default:
        return user_default
    return fallback


def dispatch_to_profile(
    *,
    message: str,
    profile_name: str,
    ctx: SendContext,
    repo: "NotificationDestinationsRepo",
) -> DispatchResult:
    """Look up *profile_name* and send to every destination it references.

    Disabled destinations are skipped (no error recorded). Missing
    destination names (referenced by the profile but deleted) ARE recorded
    as errors so the user can clean up stale references.

    A caller subject (``ctx.subject``) reaches a ``handles_subject`` channel
    through ``ctx``; every other channel gets it as the message's first
    line (:func:`with_subject_line`). With no subject every channel gets
    ``message`` unchanged.
    """
    result = DispatchResult(profile_name=profile_name)
    profile = repo.get_profile_by_name(user_id=ctx.user_id, name=profile_name)
    if profile is None:
        return result
    lined = with_subject_line(message, ctx.subject)

    for dest_name in profile.destination_names:
        destination = repo.get_destination_by_name(
            user_id=ctx.user_id, name=dest_name,
        )
        if destination is None:
            result.attempted.append(dest_name)
            result.errors[dest_name] = "destination not found"
            continue
        if not destination.enabled:
            continue
        result.attempted.append(dest_name)
        channel = get_channel_type(destination.type)
        if channel is None:
            result.errors[dest_name] = f"unknown channel type '{destination.type}'"
            continue
        text = message if getattr(channel, "handles_subject", False) else lined
        if not getattr(channel, "handles_label", False):
            text = with_label_line(text, ctx.sender_label)
        try:
            send_result = channel.send(text, destination, ctx, repo)
        except Exception as exc:
            logger.exception(
                "Channel %s raised while sending to destination %s",
                destination.type,
                dest_name,
            )
            result.errors[dest_name] = str(exc)
            continue
        if send_result.ok:
            result.delivered_to.append(dest_name)
            if getattr(send_result, "all_devices", False):
                result.pushed_all_devices = True
        else:
            result.errors[dest_name] = send_result.detail or "send failed"
    return result
