"""Credential requests (``auth_prompt`` and its outcome events) on Discord.

Same contract as the Telegram suite: one render per announcement per
channel across the stream copy and the bus copies, no link or code outside a
DM, the request as its own message (never folded into, or dropped with, the
reply buffer), one confirmation line on resolution, and a send that joins
the scheduled-TODO delivery accounting.

Edge deliberately not covered: group DMs (bots cannot be added to them).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Optional

import discord
import pytest

from nymeria.triggers.discord_bot import NymeriaDiscordBot

DM_CHANNEL = 456
GUILD = 123
GUILD_CHANNEL = 789
DM_THREAD = f"discord_dm_{DM_CHANNEL}"
GUILD_THREAD = f"discord_{GUILD}_{GUILD_CHANNEL}"
LINK = "https://nymeria.example.test/connect/credentials/prompt-1#one-time-token"


class _Message:
    def __init__(self, content: str) -> None:
        self.content = content

    async def edit(self, content: Optional[str] = None, **kwargs: Any) -> None:
        if content is not None:
            self.content = content


class _Channel:
    """A Discord channel as the bot sees it: a DM, or a guild text channel."""

    def __init__(self, channel_id: int, *, dm: bool, fail_sends: bool = False) -> None:
        self.id = channel_id
        self.type = discord.ChannelType.private if dm else discord.ChannelType.text
        self.guild = None if dm else SimpleNamespace(id=GUILD)
        self.messages: list[_Message] = []
        self.fail_sends = fail_sends

    async def send(self, content: Optional[str] = None, **kwargs: Any) -> _Message:
        if self.fail_sends:
            raise RuntimeError("Missing Access")
        message = _Message(content or "")
        self.messages.append(message)
        return message

    async def trigger_typing(self) -> None:
        return None

    def texts(self) -> list[str]:
        return [message.content for message in self.messages]


class _API:
    def __init__(self, stream: Optional[list[dict]] = None) -> None:
        self.stream = stream or []
        self.base_url = "http://api.test"

    async def chat_stream(self, *args: Any, **kwargs: Any):
        for event in self.stream:
            yield event


def _bot(api: Any, *channels: _Channel) -> NymeriaDiscordBot:
    bot = NymeriaDiscordBot(api=api, respond_mode="mention")
    by_id = {channel.id: channel for channel in channels}
    bot.get_channel = by_id.get

    async def fetch_channel(channel_id: int) -> Optional[_Channel]:
        return by_id.get(channel_id)

    bot.fetch_channel = fetch_channel
    return bot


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


def _bus(event: dict, *, thread_id: str = DM_THREAD, task_id: str = "", **extra: Any) -> dict:
    """The event as the autonomous firehose carries it."""
    return {**event, "thread_id": thread_id, "user_id": "user-1", "task_id": task_id, **extra}


async def _interactive_turn(
    bot: NymeriaDiscordBot, channel: _Channel, *, thread_id: str = DM_THREAD
) -> None:
    await bot._stream_to_channel(
        channel=channel,
        first_send=channel.send,
        message="connect my github",
        thread_id=thread_id,
        user_id="user-1",
    )


def _with_link(texts: list[str]) -> list[str]:
    return [text for text in texts if LINK in text]


# ---------------------------------------------------------------------------
# One render per announcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bus_first", [False, True])
def test_interactive_turn_posts_the_request_once(bus_first: bool) -> None:
    """An interactive turn emits the request on its stream AND on the bus
    (the tool publishes both, back to back); the DM must get one message."""
    channel = _Channel(DM_CHANNEL, dm=True)
    api = _API(stream=[
        {"type": "response", "content": "Setting that up."},
        _prompt(),
        {"type": "done"},
    ])
    bot = _bot(api, channel)

    async def scenario() -> None:
        if bus_first:
            await bot._handle_sse_event(_bus(_prompt()))
        await _interactive_turn(bot, channel)
        if not bus_first:
            await bot._handle_sse_event(_bus(_prompt()))

    asyncio.run(scenario())

    assert len(_with_link(channel.texts())) == 1
    # The bus copy of an interactive turn belongs to no autonomous task, so
    # it must not leave per-thread autonomous state behind.
    assert bot._autonomous_state == {}


def test_a_new_announcement_of_the_same_request_renders_again() -> None:
    channel = _Channel(DM_CHANNEL, dm=True)
    bot = _bot(_API(), channel)
    second_link = LINK.replace("one-time-token", "second-token")

    async def scenario() -> None:
        first = _prompt(announce_id="a1")
        second = _prompt(announce_id="a2", connect_url=second_link)
        for event in (first, first, second, second):
            await bot._handle_sse_event(_bus(event))

    asyncio.run(scenario())

    texts = channel.texts()
    assert len(texts) == 2
    assert LINK in texts[0] and second_link in texts[1]


def test_a_failed_send_does_not_burn_the_announcement() -> None:
    """If the first copy's send fails, a later copy still gets to deliver."""
    channel = _Channel(DM_CHANNEL, dm=True, fail_sends=True)
    bot = _bot(_API(), channel)

    async def scenario() -> None:
        await bot._handle_sse_event(_bus(_prompt()))
        channel.fail_sends = False
        await bot._handle_sse_event(_bus(_prompt(), task_id="todo-1"))

    asyncio.run(scenario())

    assert len(_with_link(channel.texts())) == 1


def test_request_is_delivered_when_the_react_tool_suppressed_the_reply() -> None:
    """A suppressed reply drops the turn's text; the credential request is
    not reply text and must still arrive, as its own message."""
    channel = _Channel(DM_CHANNEL, dm=True)
    api = _API(stream=[
        {"type": "response", "content": "x" * 10},
        {"type": "reply_suppressed"},
        {"type": "response", "content": "never shown"},
        _prompt(),
        {"type": "done"},
    ])
    bot = _bot(api, channel)

    asyncio.run(_interactive_turn(bot, channel))

    with_link = _with_link(channel.texts())
    assert len(with_link) == 1
    assert with_link[0].startswith("Credential setup requested for GitHub.")
    assert not any("never shown" in text for text in channel.texts())


# ---------------------------------------------------------------------------
# Autonomous turns: once, and counted as the turn's output
# ---------------------------------------------------------------------------


class _TodoAPI(_API):
    """Adds the delivery-report endpoint a TODO-driven turn reports to."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.reports: list[dict] = []
        self.reported = asyncio.Event()

    async def report_todo_delivery(self, todo_id: str, **fields: Any) -> dict:
        self.reports.append({"todo_id": todo_id, **fields})
        self.reported.set()
        return {}


class _AttachTodoAPI(_TodoAPI):
    """A backend that also serves the turn's own stream for attach."""

    def __init__(self, attach_events: list[dict]) -> None:
        super().__init__()
        self.attach_events = attach_events

    async def reattach_turn_stream(
        self, thread_id: str, user_id: Any = None, *, turn_id: Any = None, from_seq: int = 0
    ):
        for event in self.attach_events:
            yield event


_TODO_STARTED = {
    "type": "task_started",
    "thread_id": DM_THREAD,
    "task_id": "todo-1",
    "todo_id": "todo-1",
}
_TODO_COMPLETED = {
    "type": "task_completed",
    "thread_id": DM_THREAD,
    "task_id": "todo-1",
    "todo_id": "todo-1",
    "content": "",
}


def test_todo_turn_on_the_firehose_posts_the_request_once_and_reports_delivered() -> None:
    """A self-invoke turn puts the request on the bus twice (the tool's
    direct copy and the mirrored stream chunk); with no attachable stream
    both reach the channel handler."""
    channel = _Channel(DM_CHANNEL, dm=True)

    async def scenario() -> _TodoAPI:
        api = _TodoAPI()
        bot = _bot(api, channel)
        for event in (
            _TODO_STARTED,
            _bus(_prompt()),
            _bus(_prompt(), task_id="todo-1"),
            _TODO_COMPLETED,
        ):
            await bot._handle_sse_event(event)
        await asyncio.wait_for(api.reported.wait(), timeout=5)
        assert bot._autonomous_state == {}
        return api

    api = asyncio.run(scenario())

    assert len(_with_link(channel.texts())) == 1
    assert [(r["todo_id"], r["outcome"]) for r in api.reports] == [("todo-1", "delivered")]


@pytest.mark.parametrize("bus_first", [False, True])
def test_attached_todo_turn_posts_the_request_once_and_reports_delivered(
    bus_first: bool,
) -> None:
    channel = _Channel(DM_CHANNEL, dm=True)

    async def scenario() -> _TodoAPI:
        api = _AttachTodoAPI([
            {"type": "turn_attach", "thread_id": DM_THREAD, "state": "live"},
            {**_prompt(), "seq": 1},
            {"type": "done", "seq": 2},
        ])
        bot = _bot(api, channel)
        await bot._handle_sse_event(_TODO_STARTED)
        attach_task = bot._autonomous_state[DM_THREAD]["attach_task"]
        if bus_first:
            await bot._handle_sse_event(_bus(_prompt()))
        await attach_task
        await bot._handle_sse_event(_bus(_prompt(), task_id="todo-1"))
        await bot._handle_sse_event(_TODO_COMPLETED)
        await asyncio.wait_for(api.reported.wait(), timeout=5)
        assert bot._autonomous_state == {}
        return api

    api = asyncio.run(scenario())

    assert len(_with_link(channel.texts())) == 1
    assert [(r["todo_id"], r["outcome"]) for r in api.reports] == [("todo-1", "delivered")]


def test_todo_turn_whose_request_cannot_be_sent_reports_failed() -> None:
    channel = _Channel(DM_CHANNEL, dm=True, fail_sends=True)

    async def scenario() -> _TodoAPI:
        api = _TodoAPI()
        bot = _bot(api, channel)
        for event in (_TODO_STARTED, _bus(_prompt()), _TODO_COMPLETED):
            await bot._handle_sse_event(event)
        await asyncio.wait_for(api.reported.wait(), timeout=5)
        return api

    api = asyncio.run(scenario())

    assert channel.messages == []
    assert [(r["todo_id"], r["outcome"]) for r in api.reports] == [("todo-1", "failed")]
    assert "Missing Access" in api.reports[0]["error"]


# ---------------------------------------------------------------------------
# Not a DM: no link, no code
# ---------------------------------------------------------------------------

_SECRET_PAYLOADS = {
    "link": ({"connect_url": LINK}, (LINK, "one-time-token")),
    "command": (
        {"connect_url": None, "capture": "command", "command_line": "/auth set K7Q2 <value>"},
        ("K7Q2",),
    ),
    "oauth": (
        {"mode": "oauth", "connect_url": None, "auth_url": "https://idp.example.test/a?state=opaque"},
        ("idp.example.test", "opaque"),
    ),
    "oauth_device": (
        {
            "mode": "oauth_device",
            "connect_url": None,
            "user_code": "WDJB-MJHT",
            "verification_uri": "https://device.example.test/activate",
            "verification_uri_complete": "https://device.example.test/activate?c=WDJB-MJHT",
        },
        ("WDJB-MJHT", "device.example.test"),
    ),
}
# Slash commands exist only in servers, and reply to their sender alone.
_SHARED_NOTICE = (
    "A credential request for GitHub is open. Setup details are never posted "
    "in shared chats. Use the /auth slash command to continue: only you will "
    "see its replies."
)


@pytest.mark.parametrize("kind", sorted(_SECRET_PAYLOADS))
@pytest.mark.parametrize("path", ["interactive", "bus"])
def test_guild_channel_gets_the_notice_never_the_link_or_code(kind: str, path: str) -> None:
    fields, secrets = _SECRET_PAYLOADS[kind]
    event = _prompt(**fields)
    channel = _Channel(GUILD_CHANNEL, dm=False)
    bot = _bot(_API(stream=[event, {"type": "done"}]), channel)

    async def scenario() -> None:
        if path == "interactive":
            await _interactive_turn(bot, channel, thread_id=GUILD_THREAD)
        else:
            await bot._handle_sse_event(_bus(event, thread_id=GUILD_THREAD))

    asyncio.run(scenario())

    assert channel.texts() == [_SHARED_NOTICE]
    for secret in secrets:
        assert not any(secret in text for text in channel.texts())


def test_dm_obeys_the_payloads_shared_space_flag() -> None:
    channel = _Channel(DM_CHANNEL, dm=True)
    bot = _bot(_API(), channel)

    asyncio.run(bot._handle_sse_event(_bus(_prompt(shared_space=True))))

    assert channel.texts() == [
        "A credential request for GitHub is open. Send /auth here to see it."
    ]


def test_a_channel_of_unknown_type_is_treated_as_shared() -> None:
    """A partial channel object carries no type; unknown must not mean DM."""
    channel = _Channel(DM_CHANNEL, dm=True)
    channel.type = None  # type: ignore[assignment]
    bot = _bot(_API(), channel)

    asyncio.run(bot._handle_sse_event(_bus(_prompt())))

    assert channel.texts() == [_SHARED_NOTICE]


# ---------------------------------------------------------------------------
# Outcome lines
# ---------------------------------------------------------------------------


def _resolved(**fields: Any) -> dict:
    return {
        "type": "auth_prompt_resolved",
        "prompt_id": "prompt-1",
        "provider": "github",
        "display_name": "GitHub",
        "verified": True,
        "via": "form",
        **fields,
    }


def _cancelled(reason: str, **fields: Any) -> dict:
    return {
        "type": "auth_prompt_cancelled",
        "prompt_id": "prompt-1",
        "provider": "github",
        "display_name": "GitHub",
        "request_code": "K7Q2",
        "reason": reason,
        # As the backend sets it: these two end a step, not the request.
        "request_open": reason in ("link_expired", "sign_in_failed"),
        **fields,
    }


def test_resolved_request_posts_one_line_however_often_the_event_arrives() -> None:
    channel = _Channel(DM_CHANNEL, dm=True)
    bot = _bot(_API(), channel)

    async def scenario() -> None:
        event = _bus(_resolved(resume=True))
        await bot._handle_sse_event(event)
        await bot._handle_sse_event({**event, "task_id": "todo-1"})

    asyncio.run(scenario())

    assert channel.texts() == [
        "GitHub connected and verified. The assistant will continue."
    ]
    assert bot._autonomous_state == {}


def test_ended_step_in_a_guild_channel_points_at_the_slash_command() -> None:
    channel = _Channel(GUILD_CHANNEL, dm=False)
    bot = _bot(_API(), channel)

    asyncio.run(
        bot._handle_sse_event(_bus(_cancelled("link_expired"), thread_id=GUILD_THREAD))
    )

    assert channel.texts() == [
        "The credential request for GitHub is still open, but its link or "
        "code expired. Use the slash command /auth show K7Q2 for a fresh one."
    ]


def test_one_ended_step_delivered_twice_is_announced_once() -> None:
    channel = _Channel(DM_CHANNEL, dm=True)
    bot = _bot(_API(), channel)

    async def scenario() -> None:
        for event in (
            _cancelled("sign_in_failed", event_id="e1"),
            _cancelled("sign_in_failed", event_id="e1"),
            _cancelled("sign_in_failed", event_id="e2"),
        ):
            await bot._handle_sse_event(_bus(event))

    asyncio.run(scenario())

    assert len(channel.texts()) == 2
    assert all("the sign-in did not go through" in text for text in channel.texts())


def test_each_ended_step_is_announced_and_the_request_can_still_close() -> None:
    """Steps can end more than once per request; a closing line is posted
    once however often it arrives."""
    channel = _Channel(DM_CHANNEL, dm=True)
    bot = _bot(_API(), channel)

    async def scenario() -> None:
        for event in (
            _cancelled("link_expired"),
            _cancelled("sign_in_failed"),
            _cancelled("expired"),
            _cancelled("expired"),
        ):
            await bot._handle_sse_event(_bus(event))

    asyncio.run(scenario())

    assert channel.texts() == [
        "The credential request for GitHub is still open, but its link or "
        "code expired. Send /auth show K7Q2 for a fresh one.",
        "The credential request for GitHub is still open, but the sign-in "
        "did not go through. Send /auth show K7Q2 for a fresh one.",
        "The credential request for GitHub expired.",
    ]


@pytest.mark.parametrize(
    "dm, channel_id, thread_id",
    [(True, DM_CHANNEL, DM_THREAD), (False, GUILD_CHANNEL, GUILD_THREAD)],
    ids=["dm", "guild_channel"],
)
def test_outcome_of_a_command_typed_in_this_channel_is_not_repeated(
    dm: bool, channel_id: int, thread_id: str
) -> None:
    channel = _Channel(channel_id, dm=dm)
    bot = _bot(_API(), channel)

    asyncio.run(
        bot._handle_sse_event(
            _bus(
                _resolved(via="command", resolved_in_thread=thread_id),
                thread_id=thread_id,
            )
        )
    )

    assert channel.messages == []


def test_outcome_of_a_command_typed_elsewhere_is_shown() -> None:
    channel = _Channel(DM_CHANNEL, dm=True)
    bot = _bot(_API(), channel)

    asyncio.run(
        bot._handle_sse_event(
            _bus(_resolved(via="command", resolved_in_thread="some-desktop-thread"))
        )
    )

    assert channel.texts() == ["GitHub connected and verified."]


def test_outcome_skip_follows_the_thread_the_channel_is_bound_to() -> None:
    """A channel bound to a desktop thread: a command typed there runs in the
    bound thread and was answered there, so the line would be an echo."""
    from nymeria.triggers.discord_bot import ChannelBinding

    channel = _Channel(GUILD_CHANNEL, dm=False)
    bot = _bot(_API(), channel)
    bot.set_channel_binding(GUILD_CHANNEL, ChannelBinding("desk-1", "user-1"))

    asyncio.run(
        bot._handle_sse_event(
            _bus(
                _cancelled("denied", via="command", resolved_in_thread="desk-1"),
                thread_id="desk-1",
            )
        )
    )

    assert channel.messages == []


def test_a_notification_leaves_no_turn_state_behind() -> None:
    """A notification belongs to no turn. State opened for it was never
    closed, and the next scheduled turn's delivery was then counted on it."""
    channel = _Channel(DM_CHANNEL, dm=True)
    bot = _bot(_API(), channel)

    asyncio.run(
        bot._handle_sse_event(_bus({"type": "notification", "message": "Backup finished."}))
    )

    assert channel.texts() == ["Backup finished."]
    assert bot._autonomous_state == {}
