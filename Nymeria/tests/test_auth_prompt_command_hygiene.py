"""Secret-bearing commands on the chat bots (``/auth set``, ``/env set``, ...).

A command a user types can carry a secret as its argument. Pinned here: the
arguments never reach a log line on any path; every relayed command tells the
backend whether the chat it was typed in is private (credential commands
refuse in a shared one); and when the backend stamps a result
``data.sensitive_input`` the bot removes the user's message where the
platform lets a bot do that (Telegram), or tells the user to remove it where
it does not.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any, Optional

import httpx
import pytest
from telegram.error import BadRequest

from nymeria.triggers.bot_helpers import SeenEventCache, forward_backend_command
from nymeria.triggers.telegram_bot import NymeriaTelegramBot
from tests.test_discord_command_wrappers import _FakeAPI as _DiscordFakeAPI  # shared fakes
from tests.test_discord_command_wrappers import _bot as _discord_bot
from tests.test_discord_command_wrappers import _FakeInteraction

SECRET = "sk-live-7f3a9c2e"
COMMAND = f"/auth set K7Q2 {SECRET}"
DELETE_IT_YOURSELF = (
    "Your message contains a secret and I can't delete it here. "
    "Delete it from this chat yourself."
)


def _result(*, success: bool = True, sensitive: Any = True, markdown: str = "Saved.") -> dict:
    return {
        "success": success,
        "markdown": markdown,
        "data": {"sensitive_input": sensitive},
    }


class _CommandAPI:
    """``execute_command`` that returns a scripted result or raises."""

    def __init__(self, result: Any = None, *, error: Optional[Exception] = None) -> None:
        self.result = result
        self.error = error
        self.commands: list[str] = []
        self.chat_private: list[Any] = []

    async def execute_command(self, command: str, **kwargs: Any) -> Any:
        self.commands.append(command)
        self.chat_private.append(kwargs.get("chat_private", "not sent"))
        if self.error is not None:
            raise self.error
        return self.result


class _Deleter:
    """The platform's delete call for the user's message."""

    def __init__(self, outcome: Any = True) -> None:
        self.outcome = outcome
        self.calls = 0

    async def __call__(self) -> Any:
        self.calls += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _forward(
    api: Any, *, delete: Any = None, command: str = COMMAND, chat_private: bool = True
) -> tuple[bool, list[str]]:
    sent: list[str] = []

    async def send(text: str) -> None:
        sent.append(text)

    handled = asyncio.run(
        forward_backend_command(
            api,
            command,
            thread_id="thread-1",
            user_id="user-1",
            surface="telegram",
            chat_private=chat_private,
            send=send,
            delete_invoking_message=delete,
        )
    )
    return handled, sent


def _http_500() -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://api.test/commands/execute")
    response = httpx.Response(500, json={"detail": "backend exploded"}, request=request)
    return httpx.HTTPStatusError("Server error", request=request, response=response)


# ---------------------------------------------------------------------------
# No arguments in any log line
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "api",
    [
        _CommandAPI(error=_http_500()),
        _CommandAPI(error=RuntimeError("connection reset")),
        _CommandAPI(result=None),
        _CommandAPI(result=_result(), error=None),
    ],
    ids=["http_error", "transport_error", "non_dict_result", "delete_refused"],
)
def test_passthrough_logs_name_the_command_but_never_its_arguments(
    api: _CommandAPI, caplog: pytest.LogCaptureFixture
) -> None:
    refuse = _Deleter(BadRequest("Message can't be deleted"))

    with caplog.at_level(logging.DEBUG):
        handled, _ = _forward(api, delete=refuse)

    assert handled is True
    assert api.commands == [COMMAND]  # the backend still gets the full line
    assert caplog.records, "each of these paths is expected to log"
    assert "/auth" in caplog.text
    assert SECRET not in caplog.text
    assert "K7Q2" not in caplog.text


def test_discord_command_failure_logs_no_arguments(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _FailingAPI(_DiscordFakeAPI):
        async def execute_command(self, command: str, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("connection reset")

    bot = _discord_bot(_FailingAPI())
    interaction = _FakeInteraction()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(bot._send_backend_command(interaction, "auth set", args=f"K7Q2 {SECRET}"))

    assert [m["content"] for m in interaction.messages] == ["Error: connection reset"]
    assert "/auth" in caplog.text
    assert SECRET not in caplog.text
    assert "K7Q2" not in caplog.text


# ---------------------------------------------------------------------------
# The backend is told whether the chat is private
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("chat_private", [True, False])
def test_passthrough_relays_the_bots_verdict_on_the_chat(chat_private: bool) -> None:
    api = _CommandAPI(_result())

    _forward(api, chat_private=chat_private)

    assert api.chat_private == [chat_private]


@pytest.mark.parametrize(
    "guild_id, ephemeral, expected",
    [(123, True, True), (123, False, False), (None, True, True), (None, False, True)],
    ids=["server_ephemeral", "server_public_reply", "dm_ephemeral", "dm_public_reply"],
)
def test_discord_interaction_is_private_when_ephemeral_or_in_a_dm(
    guild_id: Optional[int], ephemeral: bool, expected: bool
) -> None:
    """An ephemeral slash interaction shows its options and its reply to the
    sender alone, wherever it was run; a reply posted to a server channel is
    not that."""
    api = _DiscordFakeAPI()
    interaction = _FakeInteraction()
    interaction.guild_id = guild_id

    asyncio.run(
        _discord_bot(api)._send_backend_command(
            interaction, "auth show", args="K7Q2", ephemeral=ephemeral
        )
    )

    assert [call["chat_private"] for call in api.command_calls] == [expected]


def test_discord_relays_a_command_tail_exactly_as_given() -> None:
    """The generated ``/auth set`` passes its value unquoted (it is a
    credential, bound verbatim); the relay must not trim it either."""
    api = _DiscordFakeAPI()
    value = "  pass phrase with  two spaces "

    asyncio.run(
        _discord_bot(api)._send_backend_command(
            _FakeInteraction(), "auth set", args=f"K7Q2 {value}"
        )
    )

    assert [call["command"] for call in api.command_calls] == [f"/auth set K7Q2 {value}"]


# ---------------------------------------------------------------------------
# A result stamped sensitive_input: delete the user's message, or say so
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("success", [True, False], ids=["saved", "refused"])
def test_sensitive_result_deletes_the_invoking_message(success: bool) -> None:
    """The secret is in the chat whether or not the command worked."""
    delete = _Deleter()

    handled, sent = _forward(_CommandAPI(_result(success=success)), delete=delete)

    assert handled is True
    assert delete.calls == 1
    assert sent == ["Saved."]


@pytest.mark.parametrize(
    "delete",
    [None, _Deleter(False), _Deleter(BadRequest("Message can't be deleted"))],
    ids=["platform_cannot_delete", "delete_returned_false", "delete_refused"],
)
def test_sensitive_result_that_cannot_be_deleted_tells_the_user(delete: Any) -> None:
    handled, sent = _forward(_CommandAPI(_result()), delete=delete)

    assert handled is True
    assert sent == [f"Saved.\n\n{DELETE_IT_YOURSELF}"]


@pytest.mark.parametrize(
    "result",
    [
        {"success": True, "markdown": "All good."},
        {"success": True, "markdown": "All good.", "data": None},
        {"success": True, "markdown": "All good.", "data": {"sensitive_input": False}},
        {"success": False, "markdown": "All good.", "data": {"usage": "/status"}},
    ],
    ids=["no_data", "null_data", "flag_false", "other_data"],
)
def test_ordinary_result_never_deletes_and_adds_nothing(result: dict) -> None:
    delete = _Deleter()

    handled, sent = _forward(_CommandAPI(result), delete=delete, command="/status")

    assert handled is True
    assert delete.calls == 0
    assert sent == ["All good."]


def test_forgetting_a_seen_key_lets_it_be_marked_again() -> None:
    cache = SeenEventCache(ttl_seconds=60)

    assert cache.mark_seen("k") is False
    assert cache.mark_seen("k") is True
    cache.forget("k")
    cache.forget("never-seen")  # no error
    assert cache.mark_seen("k") is False


# ---------------------------------------------------------------------------
# Telegram: the one platform here where a bot can delete a user's message
# ---------------------------------------------------------------------------

PRIVATE_CHAT = 123
GROUP_CHAT = -1001234567890
BOT_ID = 999


class _UserMessage:
    """The user's command message as python-telegram-bot hands it over."""

    def __init__(self, text: str, *, deletable: bool = True, reply_to_bot: bool = False) -> None:
        self.text = text
        self.message_id = 77
        self.deletable = deletable
        self.deleted = False
        self.reply_to_message = (
            SimpleNamespace(from_user=SimpleNamespace(id=BOT_ID)) if reply_to_bot else None
        )

    async def delete(self) -> bool:
        if not self.deletable:
            raise BadRequest("Message can't be deleted")
        self.deleted = True
        return True


class _TelegramAPI(_CommandAPI):
    async def resolve_platform_user(self, platform: str, platform_user_id: str) -> str:
        return "user-1"


def _telegram_command(
    api: _TelegramAPI,
    text: str,
    *,
    chat_id: int = PRIVATE_CHAT,
    deletable: bool = True,
    native: Optional[str] = None,
    reply_to_bot: Optional[bool] = None,
) -> tuple[_UserMessage, list[str]]:
    """Send ``text`` as a command; returns the user's message and the replies.

    ``native`` names the backend command path of a registered handler (the
    ``/env_set`` style); otherwise the catch-all passthrough handles it.
    """
    private = chat_id > 0
    replies: list[str] = []

    async def send_message(chat_id: Any = None, text: str = "", **kwargs: Any) -> None:
        replies.append(text)

    message = _UserMessage(
        text, deletable=deletable, reply_to_bot=not private if reply_to_bot is None else reply_to_bot
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(id=chat_id, type="private" if private else "supergroup"),
        message=message,
        callback_query=None,
    )
    context = SimpleNamespace(
        bot=SimpleNamespace(id=BOT_ID, username="nymeria_bot", send_message=send_message),
        args=text.split()[1:],
    )
    bot = NymeriaTelegramBot(api=api, bot_token="test-token")
    if native is not None:
        asyncio.run(bot._send_backend_command(update, context, native))
    else:
        asyncio.run(bot._on_unregistered_command(update, context))
    return message, replies


@pytest.mark.parametrize(
    "text, native, forwarded",
    [
        (COMMAND, None, COMMAND),
        (f"/env_set OPENAI_API_KEY {SECRET}", "env set", f"/env set OPENAI_API_KEY {SECRET}"),
    ],
    ids=["catch_all", "native_handler"],
)
@pytest.mark.parametrize("success", [True, False], ids=["saved", "refused"])
def test_telegram_private_chat_deletes_the_message_that_carried_the_secret(
    text: str, native: Optional[str], forwarded: str, success: bool
) -> None:
    api = _TelegramAPI(_result(success=success))

    message, replies = _telegram_command(api, text, native=native)

    assert api.commands == [forwarded]
    assert message.deleted is True
    assert replies == ["Saved."]


def test_telegram_group_where_the_bot_may_not_delete_tells_the_user(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """In a group only an admin bot may delete; a refusal must not be silent."""
    api = _TelegramAPI(_result(success=False, markdown="Not in a shared chat."))

    with caplog.at_level(logging.DEBUG):
        message, replies = _telegram_command(
            api, COMMAND, chat_id=GROUP_CHAT, deletable=False
        )

    assert message.deleted is False
    assert replies == [f"Not in a shared chat.\n\n{DELETE_IT_YOURSELF}"]
    assert SECRET not in caplog.text


@pytest.mark.parametrize(
    "chat_id, expected", [(PRIVATE_CHAT, True), (GROUP_CHAT, False)], ids=["private", "group"]
)
@pytest.mark.parametrize(
    "text, native",
    [(COMMAND, None), (f"/env_set OPENAI_API_KEY {SECRET}", "env set")],
    ids=["catch_all", "native_handler"],
)
def test_telegram_tells_the_backend_whether_the_chat_is_private(
    chat_id: int, expected: bool, text: str, native: Optional[str]
) -> None:
    api = _TelegramAPI(_result())

    _telegram_command(api, text, chat_id=chat_id, native=native)

    assert api.chat_private == [expected]


@pytest.mark.parametrize(
    "chat_id, expected", [(PRIVATE_CHAT, True), (GROUP_CHAT, False)], ids=["private", "group"]
)
def test_telegram_restart_relay_also_says_whether_the_chat_is_private(
    chat_id: int, expected: bool
) -> None:
    """``/restart api`` is relayed by its own handler, not the shared relay."""

    class _AdminAPI(_TelegramAPI):
        async def get_me(self, act_as: Optional[str] = None) -> dict:
            return {"role": "admin"}

    api = _AdminAPI({"success": True, "markdown": "Restarting API server..."})
    replies: list[str] = []

    async def reply_text(text: str, **kwargs: Any) -> None:
        replies.append(text)

    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(id=chat_id, type="private" if chat_id > 0 else "supergroup"),
        message=SimpleNamespace(reply_text=reply_text),
        callback_query=None,
    )
    bot = NymeriaTelegramBot(api=api, bot_token="test-token")

    asyncio.run(bot._cmd_restart(update, SimpleNamespace(args=["api"])))

    assert api.commands == ["/restart api"]
    assert api.chat_private == [expected]
    assert replies == ["Restarting API server..."]


def test_telegram_catch_all_forwards_the_text_after_the_command_as_typed() -> None:
    """A credential is bound verbatim: quotes, doubled spaces and a second
    line all belong to the value."""
    api = _TelegramAPI(_result())
    typed = '/auth set K7Q2 {"key": "a  b",\n "n": 1} --not-an-option \'q\''

    _telegram_command(api, typed)

    assert api.commands == [typed]


@pytest.mark.parametrize(
    "typed",
    [COMMAND, f"/auth_set K7Q2 {SECRET}", f"/AUTH-test K7Q2 {SECRET}"],
    ids=["as_documented", "as_the_menu_spells_it", "dashed"],
)
def test_telegram_group_answers_a_bare_auth_command_nobody_addressed_to_it(typed: str) -> None:
    """`/auth set CODE <key>` typed in a group, not as a reply and without
    `@BotName`: the room has seen the key, so silence is the wrong answer."""
    api = _TelegramAPI(_result(success=False, markdown="Not in a shared chat."))

    message, replies = _telegram_command(api, typed, chat_id=GROUP_CHAT, reply_to_bot=False)

    assert api.commands == [typed]
    assert api.chat_private == [False]
    assert message.deleted is True
    assert replies == ["Not in a shared chat."]


def test_telegram_group_leaves_another_bots_bare_command_alone() -> None:
    api = _TelegramAPI(_result())

    for theirs in (f"/weather {SECRET}", f"/authorize {SECRET}", f"/author_set {SECRET}"):
        message, replies = _telegram_command(api, theirs, chat_id=GROUP_CHAT, reply_to_bot=False)
        assert (api.commands, replies, message.deleted) == ([], [], False), theirs

    assert api.commands == []
    assert replies == []
    assert message.deleted is False


def test_telegram_ordinary_command_keeps_the_users_message() -> None:
    api = _TelegramAPI({"success": True, "markdown": "All good.", "data": {}})

    message, replies = _telegram_command(api, "/status")

    assert message.deleted is False
    assert replies == ["All good."]
