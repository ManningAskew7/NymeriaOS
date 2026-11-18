"""A secret-carrying command that arrives as an ordinary chat message.

``/auth set <code> <value>`` can reach the backend's chat route instead of
its command route: a line typed into a Discord server channel is chat text
(commands there come from the slash picker), Telegram's ``/ask`` and a photo
caption carry free text, and ``/quick <line>`` is relayed as a turn
everywhere. The backend refuses such a message without running a turn and
marks its reply ``sensitive_input``. Pinned here: the bot then removes the
user's message where the platform lets it, tells the user to where it does
not, posts the refusal either way, leaves every other message alone, and
never logs the text.

Also pinned: a Discord DM has no slash picker, so a command typed there is
relayed to the command route like on the other chat platforms, and is never
treated that way in a server channel.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any, Optional

import discord
import httpx
import pytest
from telegram.error import BadRequest

from nymeria.triggers.discord_bot import NymeriaDiscordBot
from nymeria.triggers.sse_consumer import dispatch_event
from nymeria.triggers.telegram_bot import NymeriaTelegramBot
from tests.test_auth_prompt_command_hygiene import _Deleter  # shared fakes
from tests.test_auth_prompt_discord import _Channel
from tests.test_auth_prompt_telegram import _TelegramWire
from tests.test_slack_bot import FakeAPI as _SlackFakeAPI
from tests.test_slack_bot import _dm_event, make_bot

SECRET = "sk-live-7f3a9c2e"
COMMAND = f"/auth set K7Q2 {SECRET}"
REFUSAL = "That command takes a secret, so this message was not passed to the assistant."
DELETE_IT_YOURSELF = (
    "Your message contains a secret and I can't delete it here. "
    "Delete it from this chat yourself."
)
REFUSAL_AND_NOTICE = f"{REFUSAL}\n\n{DELETE_IT_YOURSELF}"

_REFUSED_STREAM = [
    {
        "type": "response",
        "content": REFUSAL,
        "level": "error",
        "thread_id": "thread-1",
        "sensitive_input": True,
    },
    {"type": "done", "thread_id": "thread-1"},
]
_REFUSED_SYNC = {
    "response": REFUSAL,
    "thread_id": "thread-1",
    "tool_call_count": 0,
    "suppress_reply": False,
    "sensitive_input": True,
}
_ORDINARY_STREAM = [
    {"type": "response", "content": "Hello."},
    {"type": "done", "thread_id": "thread-1"},
]
_ORDINARY_SYNC = {
    "response": "Hello.",
    "thread_id": "thread-1",
    "tool_call_count": 0,
    "suppress_reply": False,
    "sensitive_input": False,
}


class _ChatAPI:
    """The backend's chat route: a scripted stream, or (with ``stream=None``,
    the stream being unreachable) the sync reply the bot falls back to."""

    def __init__(self, *, stream: Optional[list[dict]] = None, sync: Optional[dict] = None) -> None:
        self.stream = stream
        self.sync = sync
        self.base_url = "http://api.test"
        self.messages: list[str] = []
        self.commands: list[dict] = []
        # The command service's answer for a line that is a chat-pipeline
        # command (``/quick``, ``/compact``): "run it as a turn".
        self.command_result: dict = {
            "success": False,
            "markdown": "",
            "data": {"execution_kind": "chat_stream"},
        }

    async def resolve_platform_user(self, platform: str, platform_user_id: str) -> str:
        return "user-1"

    async def execute_command(self, command: str, **kwargs: Any) -> dict:
        self.commands.append({"command": command, **kwargs})
        return self.command_result

    async def get_history(self, thread_id: str) -> dict:
        return {"messages": []}

    async def chat_stream(self, message: str, *args: Any, **kwargs: Any):
        self.messages.append(message)
        if self.stream is None:
            raise httpx.ConnectError("connection refused")
        for event in self.stream:
            yield event

    async def chat(self, message: str, *args: Any, **kwargs: Any) -> Any:
        self.messages.append(message)
        return self.sync


def _api(route: str, *, refused: bool = True) -> _ChatAPI:
    """A backend that answers on the stream, or only on the sync route."""
    if route == "stream":
        return _ChatAPI(stream=_REFUSED_STREAM if refused else _ORDINARY_STREAM)
    return _ChatAPI(sync=_REFUSED_SYNC if refused else _ORDINARY_SYNC)


_ROUTES = pytest.mark.parametrize("route", ["stream", "sync"])


# ---------------------------------------------------------------------------
# The shared stream dispatcher
# ---------------------------------------------------------------------------


class _Replies:
    """A stream handler on a platform where a bot cannot delete."""

    def __init__(self) -> None:
        self.chunks: list[str] = []

    async def on_response_chunk(self, content: str) -> None:
        self.chunks.append(content)


class _DeletingReplies(_Replies):
    def __init__(self, delete: _Deleter) -> None:
        super().__init__()
        self.delete_invoking_message = delete


def _dispatch(handler: Any, frame: dict) -> None:
    asyncio.run(dispatch_event(frame, handler, 0))  # type: ignore[arg-type]


def test_refused_message_is_deleted_and_the_refusal_posted() -> None:
    delete = _Deleter()
    handler = _DeletingReplies(delete)

    _dispatch(handler, _REFUSED_STREAM[0])

    assert delete.calls == 1
    assert handler.chunks == [REFUSAL]


@pytest.mark.parametrize(
    "delete",
    [None, _Deleter(False), _Deleter(BadRequest("Message can't be deleted"))],
    ids=["platform_cannot_delete", "delete_returned_false", "delete_refused"],
)
def test_refused_message_that_stays_in_the_chat_tells_the_user(
    delete: Optional[_Deleter],
) -> None:
    handler = _Replies() if delete is None else _DeletingReplies(delete)

    _dispatch(handler, _REFUSED_STREAM[0])

    assert handler.chunks == [REFUSAL_AND_NOTICE]


@pytest.mark.parametrize(
    "frame",
    [
        {"type": "response", "content": "Hello."},
        {"type": "response", "content": "Hello.", "sensitive_input": False},
        {"type": "response", "content": "Hello.", "level": "error"},
    ],
    ids=["key_absent", "key_false", "an_error_reply"],
)
def test_ordinary_reply_never_deletes_and_adds_nothing(frame: dict) -> None:
    delete = _Deleter()
    handler = _DeletingReplies(delete)

    _dispatch(handler, frame)

    assert delete.calls == 0
    assert handler.chunks == ["Hello."]


# ---------------------------------------------------------------------------
# Discord: a line typed in a server channel is chat text
# ---------------------------------------------------------------------------

DISCORD_CHANNEL = 789


class _TypedMessage:
    """A message a person typed in a Discord channel or DM."""

    def __init__(self, channel: _Channel, content: str, *, deletable: bool = True) -> None:
        self.id = 888
        self.channel = channel
        self.guild = channel.guild
        self.content = content
        self.author = SimpleNamespace(id=42, bot=False, display_name="Alice", name="alice")
        self.mentions: list[Any] = []
        self.attachments: list[Any] = []
        self.deletable = deletable
        self.deleted = False

    async def delete(self) -> None:
        if not self.deletable:
            raise discord.Forbidden(
                SimpleNamespace(status=403, reason="Forbidden"),  # type: ignore[arg-type]
                "Missing Permissions",
            )
        self.deleted = True


def _discord_typed(
    api: _ChatAPI, content: str, *, dm: bool = False, deletable: bool = True
) -> tuple[_TypedMessage, _Channel]:
    channel = _Channel(DISCORD_CHANNEL, dm=dm)
    message = _TypedMessage(channel, content, deletable=deletable)
    bot = NymeriaDiscordBot(api=api, respond_mode="all")
    asyncio.run(bot.on_message(message))  # type: ignore[arg-type]
    return message, channel


@_ROUTES
def test_discord_deletes_a_typed_command_that_carried_a_secret(route: str) -> None:
    api = _api(route)

    message, channel = _discord_typed(api, COMMAND)

    # Sent bare, so the backend can recognise the command for what it is.
    assert set(api.messages) == {COMMAND}
    assert message.deleted is True
    assert channel.texts() == [REFUSAL]


@pytest.mark.parametrize(
    "dm, line",
    [(False, COMMAND), (True, f"/quick {COMMAND}")],
    ids=["server_without_manage_messages", "dm"],
)
@_ROUTES
def test_discord_says_so_when_it_may_not_delete_the_message(
    route: str, dm: bool, line: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A server needs Manage Messages and a DM never lets a bot delete the
    other person's message; the secret must not sit there unremarked."""
    with caplog.at_level(logging.DEBUG):
        message, channel = _discord_typed(_api(route), line, dm=dm, deletable=False)

    assert message.deleted is False
    assert channel.texts() == [REFUSAL_AND_NOTICE]
    assert "Could not delete" in caplog.text
    assert SECRET not in caplog.text
    assert "K7Q2" not in caplog.text


@_ROUTES
def test_discord_ask_that_carried_a_secret_removes_its_own_trace(route: str) -> None:
    """`/ask` leaves no user message to delete. What tells the room it was
    used is the bot's pending response, so that is what goes; the user is
    not told to delete something they cannot."""
    from nymeria.triggers.discord_cogs.chat import ChatCog

    channel = _Channel(DISCORD_CHANNEL, dm=False)
    bot = NymeriaDiscordBot(api=_api(route), respond_mode="all")
    removed: list[bool] = []

    async def _resolved(interaction: Any, **kwargs: Any) -> str:
        return "user-1"

    async def _thread(interaction: Any, user_id: str) -> str:
        return f"discord_1_{DISCORD_CHANNEL}"

    async def _defer(**kwargs: Any) -> None:
        return None

    async def _delete_original_response() -> None:
        removed.append(True)

    async def _followup(content: str, **kwargs: Any) -> Any:
        return await channel.send(content)

    bot._resolve_or_reject_interaction = _resolved  # type: ignore[method-assign]
    bot._interaction_thread_id = _thread  # type: ignore[method-assign]
    interaction = SimpleNamespace(
        response=SimpleNamespace(defer=_defer),
        followup=SimpleNamespace(send=_followup),
        delete_original_response=_delete_original_response,
        channel=channel,
        channel_id=channel.id,
        guild_id=1,
        user=SimpleNamespace(id=42, display_name="Alice", name="alice"),
    )

    asyncio.run(ChatCog.cmd_ask.callback(ChatCog(bot), interaction, COMMAND))

    assert removed == [True]
    assert channel.texts() == [REFUSAL]


@_ROUTES
def test_discord_keeps_an_ordinary_message(route: str) -> None:
    message, channel = _discord_typed(_api(route, refused=False), "hello there")

    assert message.deleted is False
    assert channel.texts() == ["Hello."]


def test_discord_server_channel_never_relays_typed_text_as_a_command() -> None:
    """A relayed command is vouched for as typed in private; a server
    channel is not that, whatever the line says."""
    api = _api("stream")

    _discord_typed(api, COMMAND)

    assert api.commands == []


# ---------------------------------------------------------------------------
# Discord DM: no slash picker, so a typed command is relayed as a command
# ---------------------------------------------------------------------------


def test_discord_dm_runs_a_typed_command_through_the_command_route() -> None:
    api = _api("stream")
    api.command_result = {
        "success": True,
        "markdown": "Saved.",
        "data": {"sensitive_input": True},
    }

    message, channel = _discord_typed(api, COMMAND, dm=True, deletable=False)

    assert api.commands == [
        {
            "command": COMMAND,
            "thread_id": f"discord_dm_{DISCORD_CHANNEL}",
            "source": "user",
            "actor": "user",
            "surface": "discord",
            "user_id": "user-1",
            "chat_private": True,
        }
    ]
    assert api.messages == []  # never offered to the model
    # Discord cannot delete the other person's DM message, and is not asked to.
    assert message.deleted is False
    assert channel.texts() == [f"Saved.\n\n{DELETE_IT_YOURSELF}"]


def test_discord_dm_command_that_runs_as_a_turn_still_reaches_the_chat_route() -> None:
    api = _api("stream", refused=False)

    _, channel = _discord_typed(api, "/compact keep the plan", dm=True)

    assert [call["command"] for call in api.commands] == ["/compact keep the plan"]
    assert api.messages == ["/compact keep the plan"]
    assert channel.texts() == ["Hello."]


def test_discord_dm_ordinary_message_is_not_offered_to_the_command_route() -> None:
    api = _api("stream", refused=False)

    _, channel = _discord_typed(api, "hello there", dm=True)

    assert api.commands == []
    assert api.messages == ["hello there"]
    assert channel.texts() == ["Hello."]


# ---------------------------------------------------------------------------
# Telegram: /ask, a relayed /quick, and free text (a caption)
# ---------------------------------------------------------------------------

PRIVATE_CHAT = 123
GROUP_CHAT = -1001234567890


class _TelegramMessage:
    """The user's message as python-telegram-bot hands it over."""

    def __init__(
        self,
        *,
        text: Optional[str] = None,
        caption: Optional[str] = None,
        deletable: bool = True,
        reply_to_bot_id: Optional[int] = None,
    ) -> None:
        self.text = text
        self.caption = caption
        self.message_id = 77
        self.photo = self.document = self.voice = self.audio = None
        self.deletable = deletable
        self.deleted = False
        self.reply_to_message = (
            SimpleNamespace(from_user=SimpleNamespace(id=reply_to_bot_id))
            if reply_to_bot_id is not None
            else None
        )

    async def delete(self) -> bool:
        if not self.deletable:
            raise BadRequest("Message can't be deleted")
        self.deleted = True
        return True


def _telegram(
    api: _ChatAPI,
    entry: str,
    line: str = COMMAND,
    *,
    chat_id: int = PRIVATE_CHAT,
    deletable: bool = True,
) -> tuple[_TelegramMessage, list[str]]:
    """Send ``line`` through one of the bot's routes to the chat path.

    ``ask`` is ``/ask <line>``, ``quick`` is ``/quick <line>`` (unregistered
    on Telegram, so the catch-all relays it and the command service hands it
    back for the chat path), ``caption`` is a media caption.
    """
    wire = _TelegramWire()
    wire.username = "nymeria_bot"  # type: ignore[attr-defined]
    private = chat_id > 0
    reply_to_bot_id = None if private else wire.id
    if entry == "caption":
        message = _TelegramMessage(
            caption=line, deletable=deletable, reply_to_bot_id=reply_to_bot_id
        )
    else:
        message = _TelegramMessage(
            text=f"/{entry} {line}", deletable=deletable, reply_to_bot_id=reply_to_bot_id
        )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(id=chat_id, type="private" if private else "supergroup"),
        message=message,
        callback_query=None,
    )
    context = SimpleNamespace(bot=wire, args=line.split())
    bot = NymeriaTelegramBot(api=api, bot_token="test-token")  # type: ignore[arg-type]
    handler = {
        "ask": bot._cmd_ask,
        "quick": bot._on_unregistered_command,
        "caption": bot._on_message,
    }[entry]
    asyncio.run(handler(update, context))  # type: ignore[arg-type]
    return message, wire.texts(chat_id)


_TELEGRAM_ENTRIES = pytest.mark.parametrize("entry", ["ask", "quick", "caption"])


@_TELEGRAM_ENTRIES
@_ROUTES
def test_telegram_deletes_the_message_that_carried_the_secret(route: str, entry: str) -> None:
    api = _api(route)

    message, texts = _telegram(api, entry)

    assert api.messages, "the line was expected to reach the chat route"
    assert message.deleted is True
    assert texts == [REFUSAL]


@_ROUTES
def test_telegram_group_where_the_bot_may_not_delete_tells_the_user(
    route: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        message, texts = _telegram(
            _api(route), "ask", chat_id=GROUP_CHAT, deletable=False
        )

    assert message.deleted is False
    assert texts == [REFUSAL_AND_NOTICE]
    assert "Could not delete" in caplog.text
    assert SECRET not in caplog.text
    assert "K7Q2" not in caplog.text


@_TELEGRAM_ENTRIES
@_ROUTES
def test_telegram_keeps_an_ordinary_message(route: str, entry: str) -> None:
    message, texts = _telegram(_api(route, refused=False), entry, "hello there")

    assert message.deleted is False
    assert texts == ["Hello."]


# ---------------------------------------------------------------------------
# Slack: a bot can delete only its own messages
# ---------------------------------------------------------------------------


class _SlackChatAPI(_SlackFakeAPI):
    def __init__(self, route: str) -> None:
        super().__init__()
        self.route = route
        self.command_result = {
            "success": False,
            "markdown": "",
            "data": {"execution_kind": "chat_stream"},
        }

    async def chat_stream(self, message: Any, thread_id: Any, user_id: Any, **kwargs: Any):
        if self.route != "stream":
            raise httpx.ConnectError("connection refused")
        for event in _REFUSED_STREAM:
            yield event

    async def chat(self, message: Any, thread_id: Any, user_id: Any, **kwargs: Any) -> dict:
        return _REFUSED_SYNC


@_ROUTES
def test_slack_tells_the_user_to_delete_the_message(route: str) -> None:
    bot, _, client = make_bot(_SlackChatAPI(route))

    asyncio.run(bot.handle_slack_event(_dm_event(f"!quick {COMMAND}"), source="message"))

    assert [post["text"] for post in client.posts] == [REFUSAL_AND_NOTICE]
