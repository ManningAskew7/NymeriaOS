"""User-configurable notification dispatch tool.

The agent calls ``notify(message)`` and Nymeria routes the message through
the user's currently-configured notification *profile* -- a named bundle of
destinations (Telegram chat, email, webhook, FCM push, etc.). The user
configures destinations and profiles in settings; the tool itself never
sees the underlying delivery types, so adding new ones doesn't grow the
tool schema.

Resolution order for which profile is used:
1. ``profile`` arg on the call (per-call override).
2. ``ThreadConfig.notification_profile`` (per-thread override).
3. ``UserProfile.preferences['notifications']['default_profile']``
   (user-level default).
4. The built-in ``"default"`` profile, auto-seeded from any existing global
   webhook env config (TELEGRAM_BOT_TOKEN, DISCORD_WEBHOOK_URL, etc.).

Every successful or attempted call also writes an in-app audit-log row
visible in the notifications panel -- regardless of which external channels
received the message -- so the user has a single feed of everything Nymeria
has notified them about. Pre-existing ``platform=...`` callers (kept for
backward compatibility with the old enum and with trigger configs in the
wild) are mapped onto the new model with a deprecation log line.
"""

import logging
from typing import Annotated, Optional

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import InjectedToolArg, tool

from ..config import get_settings
from ..core.notification_dispatch import (
    get_in_app_notification_level,
    send_via_profile,
)
from .utils import get_thread_id, get_user_id

logger = logging.getLogger(__name__)


# Map the legacy ``platform`` arg to its auto-seeded destination name so
# existing trigger configs and old prompts keep working without edits.
_LEGACY_PLATFORM_TO_DESTINATION = {
    "telegram": "telegram-default",
    "discord": "discord-default",
    "slack": "slack-default",
    "teams": "teams-default",
}


def _resolve_thread_default_profile(thread_id: str) -> Optional[str]:
    """Read the per-thread ``notification_profile`` override, if any."""
    if not thread_id:
        return None
    try:
        from ..core.agent import get_current_agent

        agent = get_current_agent()
        if agent is None:
            return None
        tc = agent.thread_config_manager.get_config(thread_id)
        if tc is None:
            return None
        return getattr(tc, "notification_profile", None) or None
    except Exception as exc:
        logger.debug("notify: thread profile resolution failed for %s: %s", thread_id, exc)
        return None


def _resolve_user_default_profile(user_id: str) -> Optional[str]:
    """Read the user-level ``default_profile`` notification preference."""
    if not user_id:
        return None
    try:
        from ..core.agent import get_current_agent

        agent = get_current_agent()
        if agent is None:
            return None
        profile_manager = getattr(agent, "profile_manager", None)
        if profile_manager is None:
            return None
        prof = profile_manager.get_profile(user_id)
        prefs = prof.get_notification_preferences()
        return prefs.get("default_profile")
    except Exception as exc:
        logger.debug("notify: user profile resolution failed for %s: %s", user_id, exc)
        return None


def _resolve_thread_in_app_level(thread_id: str) -> str:
    if not thread_id:
        return "notify_only"
    try:
        from ..core.agent import get_current_agent

        agent = get_current_agent()
        if agent is None:
            return "notify_only"
        return get_in_app_notification_level(thread_id, agent.thread_config_manager)
    except Exception as exc:
        logger.debug("notify: in-app level lookup failed for %s: %s", thread_id, exc)
        return "notify_only"


def _format_result(result, profile_name: str) -> str:
    """Render the dispatch outcome as a single status line for the tool log."""
    if result.delivered_to:
        delivered = ", ".join(result.delivered_to)
        if result.errors:
            err = "; ".join(f"{k}: {v}" for k, v in result.errors.items())
            return f"[Partial]: delivered to {delivered}; errors {err}"
        return f"[Success]: delivered to {delivered}"
    if result.errors:
        err = "; ".join(f"{k}: {v}" for k, v in result.errors.items())
        return f"[Error]: profile '{profile_name}' delivered nothing - {err}"
    # There is no slash command or agent tool that adds a destination: the
    # user does it in the desktop app (Settings, Notifications tab), over
    # REST (POST /notifications/destinations, then a profile listing it), or
    # from an MCP client (nymeria_notification_destination_add).
    return (
        f"[Logged]: notification recorded in the in-app feed only; profile "
        f"'{profile_name}' has no destinations configured, so nothing left "
        "the app. The user can add one in the desktop app (Settings, "
        "Notifications tab), over REST (POST /notifications/destinations, "
        "then add it to a profile), or from an MCP client "
        "(nymeria_notification_destination_add)."
    )


def _sender_label(user_id: str, thread_id: str) -> str:
    """This thread's display label for the user (``Label``, or ``Label (id)``
    when another of their threads shares it), or "" when it has none."""
    if not thread_id or thread_id == "default":
        return ""
    try:
        from ..core.agent import get_current_agent
        from ..core.mention import thread_label

        agent = get_current_agent()
        if agent is None:
            return ""
        label = thread_label(
            thread_id,
            user_id=user_id,
            thread_metadata_manager=agent.thread_metadata_manager,
            accounts_repo=agent.accounts_repo,
            thread_config_manager=agent.thread_config_manager,
        )
        return label.display if label is not None else ""
    except Exception as exc:  # noqa: BLE001 - a label is decoration
        logger.debug("notify: sender label failed for %s: %s", thread_id, exc)
        return ""


def _show_sender_label(user_id: str) -> bool:
    """The user's ``show_sender_label`` preference (default on)."""
    try:
        from ..core.agent import get_current_agent

        agent = get_current_agent()
        profile_manager = getattr(agent, "profile_manager", None) if agent else None
        if profile_manager is None:
            return True
        prefs = profile_manager.get_profile(user_id).get_notification_preferences()
        return bool(prefs.get("show_sender_label", True))
    except Exception as exc:  # noqa: BLE001
        logger.debug("notify: label preference lookup failed for %s: %s", user_id, exc)
        return True


def _format_origin_result(result) -> str:
    """Status line for a reply sent to a request's origin chat."""
    if result.delivered_to:
        where = ", ".join(result.delivered_to)
        return f"[Success]: delivered to {where} (where the request came from)"
    err = "; ".join(f"{k}: {v}" for k, v in result.errors.items()) or "nothing was delivered"
    return f"[Error]: the reply to the request did not go out - {err}"


@tool
def notify(
    message: str,
    request_id: Optional[str] = None,
    profile: Optional[str] = None,
    platform: Optional[str] = None,
    subject: Optional[str] = None,
    *,
    config: Annotated[RunnableConfig, InjectedToolArg] = None,
) -> str:
    """
    Message the user. This is how a thread reaches the user when they are
    not watching it: results, key progress, alerts, questions for them.

    Write for someone reading on a phone. Lead with the point, then short
    bullet points carrying enough for the full picture at a high level:
    what happened, why it matters, what you did or what you need from them.
    Be succinct without dropping context they need; there is no hard length
    limit. The message is labelled with this thread's name automatically, so
    do not sign it or introduce yourself. The user can answer by starting a
    message with @ and that name, which arrives here as a new prompt.

    Answering a user request: when the user addressed this thread with @
    from a chat or app, the prompt opens with a [User Request] block holding
    a request_id. The user sees only what you send with this tool, not your
    ordinary replies. Pass that request_id to answer in the chat they wrote
    from, and reuse it for every message about that request. Without it the
    message still reaches them through their notification channels.

    Every call also creates a row in the in-app notifications feed.

    Args:
        message: The message text. Always delivered in full (it is the email
            body on email destinations).
        request_id: The id from a [User Request] block ("ureq-..."). Sends to
            the chat that request came from instead of the notification
            profile. An unknown or expired id falls back to the profile and
            the result says so.
        profile: Optional notification profile name to route through instead
            of the default ("urgent", "quiet", etc.). Not used with a valid
            request_id.
        subject: Optional short headline, one line (newlines are flattened,
            anything past 150 characters is cut). On email destinations it
            is the mail's subject line, after the destination's own subject
            prefix (do not repeat that prefix yourself; a subject already
            starting with it is not prefixed twice). On every other channel
            and in the in-app feed it is shown as the first line, followed
            by the message. Omit it and email derives a subject from the
            message's first line (cut to about 80 characters), while other
            channels show the message alone. Pass one when the message is
            long or its first line is not a good headline.
        platform: Deprecated, ignored. Kept so old trigger configs still
            validate; use ``profile``.

    Returns:
        Status string describing which destinations succeeded or failed.
        "[Logged]" means only the in-app feed got it: the profile has no
        destinations.
    """
    user_id = get_user_id(config)
    thread_id = get_thread_id(config)
    settings = get_settings()

    # Backward compatibility: log a hint for old callers passing ``platform``.
    if platform and not profile:
        if platform in _LEGACY_PLATFORM_TO_DESTINATION:
            logger.info(
                "notify: legacy platform=%s mapped to destination %s",
                platform,
                _LEGACY_PLATFORM_TO_DESTINATION[platform],
            )

    fallback_note = ""
    if request_id and str(request_id).strip():
        from ..core.notification_dispatch import send_to_request_origin
        from ..core.user_requests import lookup_for

        request, reason = lookup_for(
            str(request_id).strip(), user_id=user_id, thread_id=thread_id,
        )
        if request is not None:
            logger.info(
                "notify called: user=%s thread=%s request=%s origin=%s msg=%s...",
                user_id, thread_id, request.id, request.origin_thread_id, message[:50],
            )
            origin_result = send_to_request_origin(
                message=message,
                user_id=user_id,
                sender_thread_id=thread_id,
                sender_label=_sender_label(user_id, thread_id) or thread_id,
                origin_thread_id=request.origin_thread_id,
                origin_platform=request.origin_platform,
                subject=subject,
            )
            return _format_origin_result(origin_result)
        fallback_note = (
            f"[Note]: {reason}, so this went through the notification profile instead. "
        )

    in_app_level = _resolve_thread_in_app_level(thread_id)
    thread_default = _resolve_thread_default_profile(thread_id)
    user_default = _resolve_user_default_profile(user_id)
    sender_label = _sender_label(user_id, thread_id) if _show_sender_label(user_id) else ""

    logger.info(
        "notify called: user=%s thread=%s profile=%s thread_default=%s user_default=%s msg=%s...",
        user_id, thread_id, profile, thread_default, user_default, message[:50],
    )

    result = send_via_profile(
        message=message,
        user_id=user_id,
        thread_id=thread_id,
        profile_name=profile,
        thread_default_profile=thread_default,
        user_default_profile=user_default,
        in_app_level=in_app_level,
        settings=settings,
        subject=subject,
        sender_label=sender_label,
    )

    if result.delivered_to:
        try:
            from ..core.activity_log import ActivityType, log_activity

            log_activity(
                ActivityType.NOTIFICATION_SENT,
                f"Notification sent via profile '{result.profile_name}' to: "
                + ", ".join(result.delivered_to),
                user_id=user_id,
                thread_id=thread_id if thread_id != "default" else None,
                metadata={
                    "profile": result.profile_name,
                    "delivered_to": result.delivered_to,
                    "errors": result.errors,
                },
            )
        except Exception:
            logger.debug("Activity logging failed for notification")

    return fallback_note + _format_result(result, result.profile_name)


# Single unified tool. Exported list kept for tools/__init__.py registration.
NOTIFY_TOOLS = [notify]
