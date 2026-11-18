"""Credential requests and secret-bearing commands on Slack, Teams, WhatsApp.

These bots only read the turn's own stream (no bus listener), so a request
reaches them once. Pinned here: a link, code or command is rendered only in a
1:1 conversation with the bot; anywhere else the neutral notice goes out,
naming the command the way it is typed on that platform. A relayed command
tells the backend whether its chat is private and carries its arguments as
the user typed them (each platform's transport encoding undone, nothing
else). None of the three lets a bot delete a user's message, so a command
whose message carried a secret ends with a line telling the user to delete
it.
"""

from __future__ import annotations

import asyncio
import html
from typing import Any

import pytest

from nymeria.triggers.teams_bot import NymeriaTeamsBot
from nymeria.triggers.whatsapp_bot import NymeriaWhatsAppBot, WhatsAppInboundMessage
from tests.test_slack_bot import FakeAPI as _SlackFakeAPI  # shared fakes
from tests.test_slack_bot import _dm_event, make_bot
from tests.test_teams_bot import FakeTeamsAPI, FakeTeamsClient, payload  # shared fakes
from tests.test_whatsapp_bot import FakeNymeriaAPI, FakeWhatsAppCloud  # shared fakes

LINK = "https://nymeria.example.test/connect/credentials/prompt-1#one-time-token"
SECRET = "sk-live-7f3a9c2e"
DELETE_IT_YOURSELF = (
    "Your message contains a secret and I can't delete it here. "
    "Delete it from this chat yourself."
)


def _prompt(**overrides: Any) -> dict:
    event: dict = {
        "type": "auth_prompt",
        "prompt_id": "prompt-1",
        "credential_id": "cred-1",
        "provider": "github",
        "display_name": "GitHub",
        "mode": "api_key",
        "connect_url": LINK,
        "expires_at": "2026-11-18T12:00:00+00:00",
    }
    event.update(overrides)
    return event


_DEVICE_CODE = {
    "mode": "oauth_device",
    "connect_url": None,
    "user_code": "WDJB-MJHT",
    "verification_uri": "https://device.example.test/activate",
}
_SENSITIVE_RESULT = {
    "success": True,
    "markdown": "Saved.",
    "data": {"sensitive_input": True},
}


def _shared_notice(prefix: str = "/") -> str:
    return (
        "A credential request for GitHub is open. Setup details are never "
        f"posted in shared chats. Message me privately and send {prefix}auth "
        "to continue."
    )


# ---------------------------------------------------------------------------
# Slack
# ---------------------------------------------------------------------------


class _SlackAPI(_SlackFakeAPI):
    def __init__(self, stream: list[dict]) -> None:
        super().__init__()
        self.stream = stream

    async def chat_stream(self, message: Any, thread_id: Any, user_id: Any, **kwargs: Any):
        for event in self.stream:
            yield event


def _slack_texts(client: Any) -> list[str]:
    """Posts as a person reads them (Slack decodes the three entities)."""
    return [html.unescape(post["text"]) for post in client.posts]


def _slack_channel_event(channel_type: str, channel: str) -> dict:
    return {
        "type": "app_mention",
        "channel": channel,
        "channel_type": channel_type,
        "user": "U1",
        "team": "T1",
        "ts": "171.600",
        "text": "<@UBOT> connect my github",
    }


def test_slack_dm_gets_the_setup_link() -> None:
    bot, _, client = make_bot(_SlackAPI([_prompt(), {"type": "done"}]))

    asyncio.run(bot.handle_slack_event(_dm_event("connect my github"), source="message"))

    texts = _slack_texts(client)
    assert len(texts) == 1
    assert texts[0].startswith("Credential setup requested for GitHub.")
    assert LINK in texts[0]


def test_slack_dm_shows_the_command_exactly_as_it_must_be_typed() -> None:
    """The placeholder's angle brackets are Slack control characters; they
    must reach the reader intact, and the command leads with "!" as sent."""
    prompt = _prompt(
        connect_url=None, capture="command", command_line="!auth set K7Q2 <value>"
    )
    bot, _, client = make_bot(_SlackAPI([prompt, {"type": "done"}]))

    asyncio.run(bot.handle_slack_event(_dm_event("connect my github"), source="message"))

    assert _slack_texts(client) == [
        "Credential setup requested for GitHub.\n\n"
        "Send this command in this chat:\n"
        "!auth set K7Q2 <value>\n\n"
        "The value goes straight to the credential vault and is not shown to "
        "the assistant."
    ]


@pytest.mark.parametrize(
    "channel_type, channel",
    [("channel", "C1"), ("group", "G1"), ("mpim", "G2")],
    ids=["public_channel", "private_channel", "group_dm"],
)
@pytest.mark.parametrize(
    "fields, secrets",
    [({}, (LINK,)), (_DEVICE_CODE, ("WDJB-MJHT", "device.example.test"))],
    ids=["link", "device_code"],
)
def test_slack_shared_conversation_gets_the_notice_with_the_bang_command(
    channel_type: str, channel: str, fields: dict, secrets: tuple[str, ...]
) -> None:
    bot, _, client = make_bot(_SlackAPI([_prompt(**fields), {"type": "done"}]))

    asyncio.run(
        bot.handle_slack_event(
            _slack_channel_event(channel_type, channel), source="app_mention"
        )
    )

    texts = _slack_texts(client)
    assert texts == [_shared_notice("!")]
    for secret in secrets:
        assert secret not in texts[0]


def test_slack_command_that_carried_a_secret_asks_the_user_to_delete_it() -> None:
    bot, api, client = make_bot()
    api.command_result = dict(_SENSITIVE_RESULT)

    asyncio.run(
        bot.handle_slack_event(_dm_event(f"!auth set K7Q2 {SECRET}"), source="message")
    )

    assert api.command_calls[0]["command"] == f"/auth set K7Q2 {SECRET}"
    assert _slack_texts(client) == [f"Saved.\n\n{DELETE_IT_YOURSELF}"]


@pytest.mark.parametrize(
    "event, expected",
    [
        (_dm_event("!auth show K7Q2"), True),
        (
            {**_slack_channel_event("channel", "C1"), "text": "<@UBOT> !auth show K7Q2"},
            False,
        ),
        (
            {**_slack_channel_event("mpim", "G2"), "text": "<@UBOT> !auth show K7Q2"},
            False,
        ),
    ],
    ids=["dm", "channel", "group_dm"],
)
def test_slack_tells_the_backend_whether_the_conversation_is_private(
    event: dict, expected: bool
) -> None:
    bot, api, _ = make_bot()

    asyncio.run(bot.handle_slack_event(event, source="message"))

    assert [call["chat_private"] for call in api.command_calls] == [expected]


@pytest.mark.parametrize(
    "as_delivered, as_typed",
    [
        # Slack escapes its three control characters.
        ("!auth set K7Q2 P@ss&amp;word&lt;1&gt;", "/auth set K7Q2 P@ss&word<1>"),
        # A typed "&amp;" arrives double-escaped and must decode once only.
        ("!auth set K7Q2 a&amp;amp;b", "/auth set K7Q2 a&amp;b"),
        # Auto-linked: a pasted address, something that looks like an email
        # address, something that looks like a domain.
        (
            "!auth set K7Q2 <http://localhost:8080/cb?code=a&amp;state=b>",
            "/auth set K7Q2 http://localhost:8080/cb?code=a&state=b",
        ),
        ("!auth set K7Q2 <mailto:me@host.com|me@host.com>", "/auth set K7Q2 me@host.com"),
        ("!auth set K7Q2 <http://x.io|x.io>  two  spaces", "/auth set K7Q2 x.io  two  spaces"),
    ],
    ids=["entities", "double_escaped", "pasted_url", "email_like", "domain_like"],
)
def test_slack_command_arguments_arrive_as_the_user_typed_them(
    as_delivered: str, as_typed: str
) -> None:
    bot, api, _ = make_bot()

    asyncio.run(bot.handle_slack_event(_dm_event(as_delivered), source="message"))

    assert [call["command"] for call in api.command_calls] == [as_typed]


def test_slack_ordinary_command_reply_is_unchanged() -> None:
    bot, api, client = make_bot()
    api.command_result = {"success": True, "markdown": "All good.", "data": {}}

    asyncio.run(bot.handle_slack_event(_dm_event("!status"), source="message"))

    assert _slack_texts(client) == ["All good."]


# ---------------------------------------------------------------------------
# Teams
# ---------------------------------------------------------------------------


class _TeamsAPI(FakeTeamsAPI):
    def __init__(self, stream: list[dict]) -> None:
        super().__init__()
        self.stream = stream

    def chat_stream(self, message: str, thread_id: str, user_id: str):
        async def events():
            for event in self.stream:
                yield event

        return events()


def _teams_texts(client: FakeTeamsClient) -> list[str]:
    return [sent["text"] for sent in client.sent]


def test_teams_personal_chat_gets_the_setup_link() -> None:
    client = FakeTeamsClient()
    bot = NymeriaTeamsBot(api=_TeamsAPI([_prompt(), {"type": "done"}]), teams_client=client)

    asyncio.run(bot.handle_payload(payload(text="connect my github")))

    texts = _teams_texts(client)
    assert len(texts) == 1
    assert texts[0].startswith("Credential setup requested for GitHub.")
    assert LINK in texts[0]


@pytest.mark.parametrize("conversation_type", ["channel", "groupChat", ""])
@pytest.mark.parametrize(
    "fields, secrets",
    [({}, (LINK,)), (_DEVICE_CODE, ("WDJB-MJHT", "device.example.test"))],
    ids=["link", "device_code"],
)
def test_teams_shared_conversation_gets_the_notice(
    conversation_type: str, fields: dict, secrets: tuple[str, ...]
) -> None:
    client = FakeTeamsClient()
    bot = NymeriaTeamsBot(
        api=_TeamsAPI([_prompt(**fields), {"type": "done"}]), teams_client=client
    )

    asyncio.run(
        bot.handle_payload(
            payload(
                text="<at>Nymeria</at> connect my github",
                conversation_id="19:shared;messageid=root-1",
                conversation_type=conversation_type,
                mentioned=True,
            )
        )
    )

    texts = _teams_texts(client)
    assert texts == [_shared_notice()]
    for secret in secrets:
        assert secret not in texts[0]


def test_teams_command_that_carried_a_secret_asks_the_user_to_delete_it() -> None:
    api = FakeTeamsAPI()
    api.command_result = dict(_SENSITIVE_RESULT)
    client = FakeTeamsClient()
    bot = NymeriaTeamsBot(api=api, teams_client=client)

    asyncio.run(bot.handle_payload(payload(text=f"/auth set K7Q2 {SECRET}")))

    assert _teams_texts(client) == [f"Saved.\n\n{DELETE_IT_YOURSELF}"]


@pytest.mark.parametrize(
    "conversation_type, expected",
    # An activity that states no conversation type is routed as personal,
    # but nothing private rides on a guess.
    [("personal", True), ("channel", False), ("groupChat", False), ("", False)],
)
def test_teams_tells_the_backend_whether_the_conversation_is_private(
    conversation_type: str, expected: bool
) -> None:
    api = FakeTeamsAPI()
    bot = NymeriaTeamsBot(api=api, teams_client=FakeTeamsClient())

    asyncio.run(
        bot.handle_payload(
            payload(
                text="<at>Nymeria</at> /auth show K7Q2",
                conversation_id="19:any;messageid=root-1",
                conversation_type=conversation_type,
                mentioned=True,
            )
        )
    )

    assert [call["chat_private"] for call in api.command_calls] == [expected]


def test_teams_command_arguments_arrive_as_the_user_typed_them() -> None:
    """The reading-oriented cleanup collapses doubled spaces and removes the
    bot's own name wherever it appears, which would silently change a
    credential that happens to contain either."""
    api = FakeTeamsAPI()
    bot = NymeriaTeamsBot(api=api, teams_client=FakeTeamsClient())

    asyncio.run(
        bot.handle_payload(
            payload(text="/auth set K7Q2 nymeria_live_abc  def &amp; &lt;g&gt;")
        )
    )

    assert [call["command"] for call in api.command_calls] == [
        "/auth set K7Q2 nymeria_live_abc  def & <g>"
    ]


def test_teams_command_after_a_mention_is_forwarded_without_the_mention() -> None:
    api = FakeTeamsAPI()
    bot = NymeriaTeamsBot(api=api, teams_client=FakeTeamsClient())

    asyncio.run(
        bot.handle_payload(
            payload(
                text="<at>Nymeria</at>&nbsp;/memory save note about Nymeria",
                conversation_id="19:channel;messageid=root-1",
                conversation_type="channel",
                mentioned=True,
            )
        )
    )

    assert [call["command"] for call in api.command_calls] == [
        "/memory save note about Nymeria"
    ]


# ---------------------------------------------------------------------------
# WhatsApp
# ---------------------------------------------------------------------------

_WA_SENDER = "15551234567"


class _WhatsAppAPI(FakeNymeriaAPI):
    def __init__(self, stream: list[dict]) -> None:
        super().__init__()
        self.resolved[("whatsapp", _WA_SENDER)] = "owner"
        self.stream = stream

    def chat_stream(self, message: str, thread_id: str, user_id: str):
        async def events():
            for event in self.stream:
                yield event

        return events()


def _whatsapp_message(text: str) -> WhatsAppInboundMessage:
    return WhatsAppInboundMessage(
        message_id="wamid.1", sender_id=_WA_SENDER, text=text, message_type="text"
    )


def test_whatsapp_chat_gets_the_setup_link() -> None:
    """Every WhatsApp conversation the bot has is with one person."""
    cloud = FakeWhatsAppCloud()
    bot = NymeriaWhatsAppBot(_WhatsAppAPI([_prompt(), {"type": "done"}]), cloud)

    asyncio.run(bot.handle_message(_whatsapp_message("connect my github")))

    assert len(cloud.sent) == 1
    to, text = cloud.sent[0]
    assert to == _WA_SENDER
    assert text.startswith("Credential setup requested for GitHub.")
    assert LINK in text


def test_whatsapp_obeys_the_payloads_shared_space_flag() -> None:
    cloud = FakeWhatsAppCloud()
    bot = NymeriaWhatsAppBot(
        _WhatsAppAPI([_prompt(shared_space=True), {"type": "done"}]), cloud
    )

    asyncio.run(bot.handle_message(_whatsapp_message("connect my github")))

    assert cloud.sent == [
        (_WA_SENDER, "A credential request for GitHub is open. Send /auth here to see it.")
    ]


def test_whatsapp_command_that_carried_a_secret_asks_the_user_to_delete_it() -> None:
    api = _WhatsAppAPI([])
    api.command_result = dict(_SENSITIVE_RESULT)
    cloud = FakeWhatsAppCloud()
    bot = NymeriaWhatsAppBot(api, cloud)

    asyncio.run(bot.handle_message(_whatsapp_message(f"/auth set K7Q2 {SECRET}")))

    assert cloud.sent == [(_WA_SENDER, f"Saved.\n\n{DELETE_IT_YOURSELF}")]


def test_whatsapp_relays_the_command_as_typed_and_marks_the_chat_private() -> None:
    api = _WhatsAppAPI([])
    typed = '/auth set K7Q2 {"key": "a  b"} <not-a-tag> &amp;'
    bot = NymeriaWhatsAppBot(api, FakeWhatsAppCloud())

    asyncio.run(bot.handle_message(_whatsapp_message(typed)))

    assert [(call["command"], call["chat_private"]) for call in api.command_calls] == [
        (typed, True)
    ]


# ---------------------------------------------------------------------------
# Sync fallback: a refused message that carried a secret
# ---------------------------------------------------------------------------


def _broken_stream(self, message: str, thread_id: str, user_id: str):
    async def events():
        raise RuntimeError("stream down")
        yield  # pragma: no cover

    return events()


class _TeamsSyncAPI(FakeTeamsAPI):
    chat_stream = _broken_stream

    def __init__(self, reply: dict) -> None:
        super().__init__()
        self.reply = reply

    async def chat(self, message: str, thread_id: str, user_id: str) -> dict:
        return dict(self.reply)


class _WhatsAppSyncAPI(FakeNymeriaAPI):
    chat_stream = _broken_stream

    def __init__(self, reply: dict) -> None:
        super().__init__()
        self.resolved[("whatsapp", _WA_SENDER)] = "owner"
        self.reply = reply

    async def chat(self, message: str, thread_id: str, user_id: str) -> dict:
        return dict(self.reply)


_REFUSED = {"response": "Refused.", "tool_call_count": 0, "sensitive_input": True}
_ORDINARY = {"response": "Hello.", "tool_call_count": 0}


@pytest.mark.parametrize(
    "reply, expected",
    [(_REFUSED, f"Refused.\n\n{DELETE_IT_YOURSELF}"), (_ORDINARY, "Hello.")],
)
def test_teams_sync_fallback_asks_the_user_to_delete_a_refused_secret(
    reply: dict, expected: str
) -> None:
    client = FakeTeamsClient()
    bot = NymeriaTeamsBot(api=_TeamsSyncAPI(reply), teams_client=client)

    asyncio.run(bot.handle_payload(payload(text="hello")))

    assert _teams_texts(client) == [expected]


@pytest.mark.parametrize(
    "reply, expected",
    [(_REFUSED, f"Refused.\n\n{DELETE_IT_YOURSELF}"), (_ORDINARY, "Hello.")],
)
def test_whatsapp_sync_fallback_asks_the_user_to_delete_a_refused_secret(
    reply: dict, expected: str
) -> None:
    cloud = FakeWhatsAppCloud()
    bot = NymeriaWhatsAppBot(_WhatsAppSyncAPI(reply), cloud)

    asyncio.run(bot.handle_message(_whatsapp_message("hello")))

    assert cloud.sent == [(_WA_SENDER, expected)]
