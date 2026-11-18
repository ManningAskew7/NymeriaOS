"""Shared text rendering for credential requests (``triggers/sse_consumer.py``).

The renderer is what stands between a one-time credential link and a shared
chat, so the first half of this file is negative space: every payload shape,
rendered for a chat that is not private, must carry nothing that could
complete the request.

Every case renders with only the fields a backend of that vintage sends, so
"field absent" is covered by construction rather than by a separate matrix.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict

import pytest

from nymeria.triggers.sse_consumer import (
    auth_prompt_dedupe_key,
    auth_prompt_outcome_echoes_command,
    dispatch_event,
    format_auth_prompt_message,
    format_auth_prompt_outcome_message,
)

LINK = "https://nymeria.example.test/connect/credentials/prompt-1#one-time-token"
AUTH_URL = "https://accounts.example.test/authorize?client_id=x&state=opaque-state"
DEVICE_URL = "https://device.example.test/activate"
DEVICE_URL_COMPLETE = "https://device.example.test/activate?user_code=WDJB-MJHT"
USER_CODE = "WDJB-MJHT"
COMMAND_LINE = "/auth set K7Q2 <value>"
INSTRUCTIONS = "Open the developer settings page and create a token."

# One payload per way a request can be completed, each with the strings that
# must never reach a shared chat.
_PAYLOADS: Dict[str, tuple[Dict[str, Any], tuple[str, ...]]] = {
    "link": (
        {"mode": "api_key", "capture": "link", "connect_url": LINK},
        (LINK, "one-time-token"),
    ),
    "legacy_link": (
        # A backend that predates capture/announce_id/shared_space.
        {"mode": "api_key", "connect_url": LINK, "expires_at": "2026-11-18T12:00:00+00:00"},
        (LINK, "one-time-token"),
    ),
    "command": (
        {"mode": "api_key", "capture": "command", "command_line": COMMAND_LINE},
        (COMMAND_LINE, "K7Q2"),
    ),
    "oauth": (
        {"mode": "oauth", "auth_url": AUTH_URL, "timeout_seconds": 180},
        (AUTH_URL, "opaque-state"),
    ),
    "oauth_device": (
        {
            "mode": "oauth_device",
            "user_code": USER_CODE,
            "verification_uri": DEVICE_URL,
            "verification_uri_complete": DEVICE_URL_COMPLETE,
            "expires_in": 900,
        },
        (USER_CODE, DEVICE_URL, DEVICE_URL_COMPLETE),
    ),
}


def _event(kind: str, **overrides: Any) -> Dict[str, Any]:
    payload, _ = _PAYLOADS[kind]
    return {
        "type": "auth_prompt",
        "prompt_id": "prompt-1",
        "provider": "github",
        "display_name": "GitHub",
        "instructions": INSTRUCTIONS,
        **payload,
        **overrides,
    }


# ---------------------------------------------------------------------------
# Not a private chat: nothing that completes the request
# ---------------------------------------------------------------------------


_SHARED_NOTICE = (
    "A credential request for GitHub is open. Setup details are never posted "
    "in shared chats. Message me privately and send /auth to continue."
)
# The chat is private but the payload could not know it (a bound chat).
_FLAGGED_PRIVATE_NOTICE = "A credential request for GitHub is open. Send /auth here to see it."


@pytest.mark.parametrize("kind", sorted(_PAYLOADS))
@pytest.mark.parametrize(
    "private, shared_space, notice",
    [
        (False, None, _SHARED_NOTICE),
        (False, False, _SHARED_NOTICE),
        (False, True, _SHARED_NOTICE),
        (True, True, _FLAGGED_PRIVATE_NOTICE),
    ],
    ids=[
        "chat_not_private",
        "chat_not_private_flag_false",
        "chat_not_private_flag_true",
        "private_chat_payload_says_shared",
    ],
)
def test_shared_chat_render_carries_nothing_that_completes_the_request(
    kind: str, private: bool, shared_space: Any, notice: str
) -> None:
    event = _event(kind)
    if shared_space is not None:
        event["shared_space"] = shared_space

    message = format_auth_prompt_message(event, private=private)

    for secret in _PAYLOADS[kind][1]:
        assert secret not in message
    assert INSTRUCTIONS not in message
    assert message == notice


def test_flagged_private_chat_notice_spells_the_command_for_slack() -> None:
    message = format_auth_prompt_message(
        _event("link", shared_space=True), private=True, command_prefix="!"
    )
    assert message == "A credential request for GitHub is open. Send !auth here to see it."


def test_shared_chat_notice_spells_the_command_for_slack() -> None:
    message = format_auth_prompt_message(
        _event("link"), private=False, command_prefix="!"
    )
    assert "send !auth to continue" in message
    assert "/auth" not in message


@pytest.mark.parametrize("kind", sorted(_PAYLOADS))
def test_shared_chat_notice_where_slash_commands_reply_privately(kind: str) -> None:
    """Discord: a slash command run in a server channel is answered to its
    sender alone, and a DM has no slash commands, so "message me privately"
    would point at a dead end."""
    message = format_auth_prompt_message(
        _event(kind), private=False, ephemeral_commands=True
    )

    assert message == (
        "A credential request for GitHub is open. Setup details are never "
        "posted in shared chats. Use the /auth slash command to continue: "
        "only you will see its replies."
    )


@pytest.mark.parametrize("flag", [None, False, "", 0])
def test_a_falsy_or_absent_shared_space_flag_does_not_hide_a_private_link(
    flag: Any,
) -> None:
    event = _event("legacy_link")
    if flag is not None:
        event["shared_space"] = flag
    assert LINK in format_auth_prompt_message(event, private=True)


def test_a_handler_that_says_nothing_about_its_chat_gets_the_shared_notice() -> None:
    """``dispatch_event``'s fallback serves handlers with no ``on_auth_prompt``;
    knowing nothing about their chat, it must not hand them a link."""

    class _Handler:
        def __init__(self) -> None:
            self.text = ""
            self.flushes = 0

        async def flush_text(self, final: bool = False) -> None:
            self.flushes += 1

        async def on_response_chunk(self, content: str) -> None:
            self.text += content

    handler = _Handler()
    asyncio.run(dispatch_event(_event("link"), handler, 0))  # type: ignore[arg-type]

    assert "GitHub" in handler.text
    assert LINK not in handler.text and "one-time-token" not in handler.text
    assert handler.flushes == 2  # before the notice, and to send it


# ---------------------------------------------------------------------------
# Private chat: the body follows the payload
# ---------------------------------------------------------------------------


def test_private_command_capture_shows_the_command_line_verbatim() -> None:
    message = format_auth_prompt_message(_event("command"), private=True)

    assert message == (
        "Credential setup requested for GitHub.\n\n"
        f"Send this command in this chat:\n{COMMAND_LINE}\n\n"
        "The value goes straight to the credential vault and is not shown "
        "to the assistant.\n\n"
        f"Steps:\n{INSTRUCTIONS}"
    )


def test_private_command_line_is_used_when_there_is_no_link() -> None:
    """No ``capture`` field, but a command line and no link: the command."""
    event = _event("command", connect_url=None)
    del event["capture"]

    message = format_auth_prompt_message(event, private=True)

    assert f"Send this command in this chat:\n{COMMAND_LINE}" in message
    assert "not shown to the assistant" in message


def test_private_command_line_is_not_respelled() -> None:
    """``command_line`` arrives spelled for its surface; the prefix argument
    only spells commands the renderer composes itself."""
    event = _event("command", command_line="!auth set K7Q2 <value>")
    message = format_auth_prompt_message(event, private=True, command_prefix="!")
    assert "\n!auth set K7Q2 <value>\n" in message


def test_private_link_capture_shows_the_link_and_the_links_own_expiry() -> None:
    event = _event(
        "link",
        command_line=COMMAND_LINE,
        link_expires_at="2026-11-18T03:15:00+00:00",
        expires_at="2026-11-19T03:00:00+00:00",
        instructions="",
    )

    message = format_auth_prompt_message(event, private=True)

    assert message == (
        "Credential setup requested for GitHub.\n\n"
        f"Open this secure one-time link: {LINK}\n\n"
        "Link expires: 2026-11-18T03:15:00+00:00\n\n"
        "Do not paste secrets into chat."
    )


def test_private_link_falls_back_to_the_request_expiry_field() -> None:
    message = format_auth_prompt_message(
        _event("legacy_link", instructions=""), private=True
    )
    assert "Link expires: 2026-11-18T12:00:00+00:00" in message


def test_private_link_without_any_expiry_says_nothing_about_expiry() -> None:
    event = _event("link", instructions="")
    message = format_auth_prompt_message(event, private=True)
    assert LINK in message
    assert "expires" not in message


def test_private_oauth_link_expiry_is_the_sign_in_steps_life_not_the_requests() -> None:
    """``timeout_seconds`` is how long this sign-in link lasts (15 minutes);
    the request itself (``expires_at``) stays open for a day."""
    event = _event(
        "oauth",
        timeout_seconds=900,
        expires_at="2026-11-19T03:00:00+00:00",
        link_expires_at="2026-11-18T03:15:00+00:00",
        instructions="",
    )

    message = format_auth_prompt_message(event, private=True)

    assert message == (
        f"Sign in to GitHub: {AUTH_URL}\n\n"
        "This link expires in 15 minutes. Do not share it."
    )


def test_private_oauth_device_prefers_the_complete_verification_url() -> None:
    message = format_auth_prompt_message(
        _event("oauth_device", instructions=""), private=True
    )
    assert message == (
        f"To connect GitHub, open {DEVICE_URL_COMPLETE} on any device and "
        f"enter this code:\n\n    {USER_CODE}\n\nThe code expires in 15 minutes."
    )


@pytest.mark.parametrize(
    "prefix, expected",
    [("/", "/auth show K7Q2"), ("!", "!auth show K7Q2")],
)
def test_private_request_with_neither_link_nor_command_points_at_show(
    prefix: str, expected: str
) -> None:
    event = {
        "type": "auth_prompt",
        "display_name": "GitHub",
        "mode": "api_key",
        "capture": "link",
        "connect_url": None,
        "request_code": "K7Q2",
    }
    message = format_auth_prompt_message(event, private=True, command_prefix=prefix)
    assert message == (
        f"Credential setup requested for GitHub. Send {expected} in this "
        "chat for a setup link or command."
    )


def test_private_legacy_request_without_a_link_is_honest_about_the_options() -> None:
    """An older backend with no public URL: the request exists, this chat
    cannot complete it, and the desktop app is not the only way out."""
    message = format_auth_prompt_message(
        {"type": "auth_prompt", "provider": "todoist", "connect_url": None},
        private=True,
    )
    assert message == (
        "Credential setup requested for todoist. No setup link is available "
        "in this chat. Finish it in a Nymeria app under Settings, "
        "Connections, or ask the server admin to set NYMERIA_PUBLIC_URL so "
        "setup links work here. Do not paste secrets into chat."
    )
    assert "desktop" not in message.lower()


def test_display_name_falls_back_to_provider_then_a_generic_noun() -> None:
    base = {"type": "auth_prompt", "connect_url": LINK}
    assert "for todoist." in format_auth_prompt_message(
        {**base, "display_name": "", "provider": "todoist"}, private=True
    )
    assert "for a service." in format_auth_prompt_message(
        {**base, "display_name": None}, private=True
    )


def test_long_instructions_are_capped_without_pointing_at_the_desktop() -> None:
    event = _event("link", instructions="step " * 400)
    message = format_auth_prompt_message(event, private=True)
    steps = message.split("\n\nSteps:\n", 1)[1]
    assert steps.endswith("\n\n(steps truncated)")
    assert len(steps) <= 800 + len("\n\n(steps truncated)")
    assert "desktop" not in message.lower()


# ---------------------------------------------------------------------------
# Outcome lines
# ---------------------------------------------------------------------------


def _resolved(**fields: Any) -> Dict[str, Any]:
    return {
        "type": "auth_prompt_resolved",
        "prompt_id": "prompt-1",
        "provider": "github",
        "display_name": "GitHub",
        **fields,
    }


def _cancelled(reason: Any, **fields: Any) -> Dict[str, Any]:
    return {
        "type": "auth_prompt_cancelled",
        "prompt_id": "prompt-1",
        "provider": "github",
        "display_name": "GitHub",
        "request_code": "K7Q2",
        "reason": reason,
        **fields,
    }


@pytest.mark.parametrize(
    "fields, expected",
    [
        ({}, "GitHub connected."),
        ({"verified": True}, "GitHub connected and verified."),
        ({"resume": True}, "GitHub connected. The assistant will continue."),
        (
            {"verified": True, "resume": True},
            "GitHub connected and verified. The assistant will continue.",
        ),
        ({"verified": False, "resume": False}, "GitHub connected."),
    ],
)
def test_resolved_line(fields: Dict[str, Any], expected: str) -> None:
    assert format_auth_prompt_outcome_message(_resolved(**fields), private=True) == expected


def test_resolved_line_from_a_backend_that_names_nothing() -> None:
    """Today's payload is ``{prompt_id, credential_id, status}`` only."""
    event = {"type": "auth_prompt_resolved", "prompt_id": "p", "status": "active"}
    assert format_auth_prompt_outcome_message(event, private=True) == "Credential connected."


@pytest.mark.parametrize(
    "reason, expected",
    [
        ("cancelled", "The credential request for GitHub was cancelled."),
        ("denied", "The credential request for GitHub was declined."),
        ("expired", "The credential request for GitHub expired."),
        # A reason this bot does not know (older or newer backend), and none.
        ("error", "The credential request for GitHub was closed."),
        (None, "The credential request for GitHub was closed."),
    ],
)
@pytest.mark.parametrize("request_open", [False, None], ids=["flag_false", "flag_absent"])
def test_closed_request_line_per_reason(
    reason: Any, expected: str, request_open: Any
) -> None:
    event = _cancelled(reason)
    if request_open is not None:
        event["request_open"] = request_open
    assert format_auth_prompt_outcome_message(event, private=True) == expected


@pytest.mark.parametrize(
    "reason, ended",
    [
        ("link_expired", "its link or code expired"),
        ("sign_in_failed", "the sign-in did not go through"),
        # A step-ended reason a newer backend may add still reads as open.
        ("something_new", "its link or code expired"),
    ],
)
def test_request_that_only_lost_its_current_step_is_not_reported_closed(
    reason: str, ended: str
) -> None:
    line = format_auth_prompt_outcome_message(
        _cancelled(reason, request_open=True), private=True
    )

    assert line == (
        f"The credential request for GitHub is still open, but {ended}. "
        "Send /auth show K7Q2 for a fresh one."
    )
    for closed_word in ("cancelled", "declined", "closed"):
        assert closed_word not in line


@pytest.mark.parametrize(
    "kwargs, how",
    [
        ({"command_prefix": "!"}, "Message me privately and send !auth show K7Q2"),
        ({}, "Message me privately and send /auth show K7Q2"),
        ({"ephemeral_commands": True}, "Use the slash command /auth show K7Q2"),
    ],
    ids=["slack", "default", "discord"],
)
def test_still_open_line_in_a_shared_chat_names_a_private_way_to_continue(
    kwargs: Dict[str, Any], how: str
) -> None:
    line = format_auth_prompt_outcome_message(
        _cancelled("link_expired", request_open=True), private=False, **kwargs
    )
    assert line == (
        "The credential request for GitHub is still open, but its link or "
        f"code expired. {how} for a fresh one."
    )


def test_cancelled_line_without_a_name() -> None:
    event = {"type": "auth_prompt_cancelled", "prompt_id": "p", "reason": "cancelled"}
    assert (
        format_auth_prompt_outcome_message(event, private=True)
        == "The credential request was cancelled."
    )


@pytest.mark.parametrize(
    "via, resolved_in, chat_thread, expected",
    [
        ("command", "thread-a", "thread-a", True),
        ("command", "thread-b", "thread-a", False),
        ("form", "thread-a", "thread-a", False),
        ("oauth", "thread-a", "thread-a", False),
        (None, None, "thread-a", False),
        # Missing ids on both sides must not read as "same thread".
        ("command", None, "", False),
        ("command", "", "", False),
    ],
)
def test_outcome_echoes_a_command_only_for_a_command_in_the_same_thread(
    via: Any, resolved_in: Any, chat_thread: str, expected: bool
) -> None:
    event = _resolved(via=via, resolved_in_thread=resolved_in)
    assert auth_prompt_outcome_echoes_command(event, chat_thread) is expected


# ---------------------------------------------------------------------------
# Dedupe key
# ---------------------------------------------------------------------------


def test_dedupe_key_identifies_one_announcement_in_one_chat() -> None:
    announce = {"type": "auth_prompt", "prompt_id": "p1", "announce_id": "a1"}
    same = dict(announce, connect_url=LINK, task_id="todo-1")

    assert auth_prompt_dedupe_key(123, announce) == auth_prompt_dedupe_key(123, same)
    assert auth_prompt_dedupe_key(123, announce) != auth_prompt_dedupe_key(
        123, dict(announce, announce_id="a2")
    )
    assert auth_prompt_dedupe_key(123, announce) != auth_prompt_dedupe_key(
        123, dict(announce, prompt_id="p2")
    )
    assert auth_prompt_dedupe_key(123, announce) != auth_prompt_dedupe_key(456, announce)


def test_dedupe_key_degrades_to_the_prompt_when_announce_id_is_absent() -> None:
    legacy = {"type": "auth_prompt", "prompt_id": "p1"}
    assert auth_prompt_dedupe_key(123, legacy) == auth_prompt_dedupe_key(
        123, dict(legacy, announce_id=None)
    )
    assert auth_prompt_dedupe_key(123, legacy) != auth_prompt_dedupe_key(
        123, {"type": "auth_prompt", "prompt_id": "p2"}
    )


def test_dedupe_key_for_an_ended_step_is_the_events_own_id() -> None:
    def step(**fields: Any) -> dict:
        return {
            "type": "auth_prompt_cancelled",
            "prompt_id": "p1",
            "request_open": True,
            **fields,
        }

    assert auth_prompt_dedupe_key(123, step(event_id="e1")) == auth_prompt_dedupe_key(
        123, step(event_id="e1")
    )
    assert auth_prompt_dedupe_key(123, step(event_id="e1")) != auth_prompt_dedupe_key(
        123, step(event_id="e2")
    )
    # An ended step never shares a key with the line that closes the request.
    assert auth_prompt_dedupe_key(123, step(event_id="e1")) != auth_prompt_dedupe_key(
        123, {"type": "auth_prompt_cancelled", "prompt_id": "p1"}
    )
    # A backend that names no event gives nothing to dedupe on: render each.
    assert auth_prompt_dedupe_key(123, step()) is None


def test_dedupe_key_separates_the_announcement_from_each_outcome() -> None:
    keys = {
        auth_prompt_dedupe_key(123, {"type": event_type, "prompt_id": "p1"})
        for event_type in ("auth_prompt", "auth_prompt_resolved", "auth_prompt_cancelled")
    }
    assert len(keys) == 3
    # An outcome is one line per request, whatever announcement it closes.
    assert auth_prompt_dedupe_key(
        123, {"type": "auth_prompt_resolved", "prompt_id": "p1", "announce_id": "a1"}
    ) == auth_prompt_dedupe_key(
        123, {"type": "auth_prompt_resolved", "prompt_id": "p1", "announce_id": "a2"}
    )
