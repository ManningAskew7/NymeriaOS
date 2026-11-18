"""Credential requests (``auth_prompt`` and its outcome events) on Telegram.

A request reaches the bot up to three times: on the turn's own stream, as the
tool's direct bus copy, and (self-invoke turns) as the mirrored bus copy. The
contract pinned here: one render per announcement per chat, no link or code
outside a private chat, delivery whatever the thread's autonomous delivery
mode, one confirmation line when the request resolves, and a send that joins
the scheduled-TODO delivery accounting.

Edges deliberately not covered here: the sync ``/chat`` fallback (no stream
copy exists there; the bus copy alone delivers, which the bus tests cover)
and user-owned BYO bots (same code path, one more routing hop).
"""

from __future__ import annotations

import asyncio
import html
import re
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from telegram.error import BadRequest

from nymeria.triggers.telegram_bot import NymeriaTelegramBot

PRIVATE_CHAT = 123
GROUP_CHAT = -1001234567890
LINK = "https://nymeria.example.test/connect/credentials/prompt-1#one-time-token"

# The Bot API's HTML parse mode accepts exactly these tags ("Only the tags
# mentioned above are currently supported", Formatting options, HTML style).
_TELEGRAM_HTML_TAGS = frozenset({
    "b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "span",
    "tg-spoiler", "a", "tg-emoji", "tg-time", "code", "pre", "blockquote",
})


class _SentMessage:
    """A delivered bot message: the streaming handler edits it in place."""

    def __init__(self, text: str) -> None:
        self.text = text

    async def edit_text(self, text: str = "", **kwargs: Any) -> None:
        self.text = text

    async def edit_reply_markup(self, reply_markup: Any = None) -> None:
        return None


class _TelegramWire:
    """What Telegram would accept from the bot, and what the chat then shows.

    ``shown`` holds ``(chat_id, text)`` as a person reads it: with
    ``parse_mode`` set, an unsupported tag is rejected the way the real API
    rejects it, supported tags are dropped, and entities are decoded.
    """

    def __init__(self, *, unreachable: bool = False) -> None:
        self.id = 999
        self.shown: list[tuple[int, str]] = []
        self.unreachable = unreachable

    async def send_message(
        self, chat_id: Any = None, text: str = "", parse_mode: Any = None, **kwargs: Any
    ) -> Any:
        if self.unreachable:
            raise BadRequest("Chat not found")
        if parse_mode is not None:
            for tag in re.findall(r"</?([A-Za-z][A-Za-z0-9-]*)[^>]*>", text):
                if tag.lower() not in _TELEGRAM_HTML_TAGS:
                    raise BadRequest(
                        f'Can\'t parse entities: unsupported start tag "{tag}"'
                    )
            text = html.unescape(re.sub(r"<[^>]+>", "", text))
        self.shown.append((chat_id, text))
        return _SentMessage(text)

    async def send_chat_action(self, chat_id: Any = None, action: Any = None) -> None:
        return None

    def texts(self, chat_id: int = PRIVATE_CHAT) -> list[str]:
        return [text for chat, text in self.shown if chat == chat_id]


class _API:
    """Bot API fake: a scripted interactive stream plus thread config."""

    def __init__(
        self, *, mode: str = "full", stream: Optional[list[dict]] = None
    ) -> None:
        self.mode = mode
        self.stream = stream or []

    async def get_thread_config(self, thread_id: str) -> dict:
        return {"telegram_autonomous_delivery": self.mode}

    async def chat_stream(self, *args: Any, **kwargs: Any):
        for event in self.stream:
            yield event


def _bot(api: Any, wire: _TelegramWire) -> NymeriaTelegramBot:
    bot = NymeriaTelegramBot(api=api, bot_token="test-token")
    bot._application = SimpleNamespace(bot=wire)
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


def _bus(event: dict, *, chat_id: int = PRIVATE_CHAT, task_id: str = "", **extra: Any) -> dict:
    """The event as the autonomous firehose carries it."""
    return {
        **event,
        "thread_id": f"telegram_{chat_id}",
        "user_id": "user-1",
        "task_id": task_id,
        **extra,
    }


async def _interactive_turn(
    bot: NymeriaTelegramBot, wire: _TelegramWire, *, chat_id: int = PRIVATE_CHAT
) -> None:
    await bot._stream_to_chat(
        chat_id=chat_id,
        message="connect my github",
        thread_id=f"telegram_{chat_id}",
        user_id="user-1",
        context=SimpleNamespace(bot=wire),
    )


def _with_link(texts: list[str]) -> list[str]:
    return [text for text in texts if LINK in text]


# ---------------------------------------------------------------------------
# One render per announcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bus_first", [False, True])
def test_interactive_turn_posts_the_request_once(bus_first: bool) -> None:
    """An interactive turn emits the request on its stream AND on the bus
    (the tool publishes both, back to back); the chat must get one message."""
    wire = _TelegramWire()
    api = _API(stream=[
        {"type": "response", "content": "Setting that up."},
        _prompt(),
        {"type": "done"},
    ])
    bot = _bot(api, wire)

    async def scenario() -> None:
        if bus_first:
            await bot._handle_firehose_event(_bus(_prompt()))
        await _interactive_turn(bot, wire)
        if not bus_first:
            await bot._handle_firehose_event(_bus(_prompt()))

    asyncio.run(scenario())

    assert len(_with_link(wire.texts())) == 1
    # The bus copy of an interactive turn belongs to no autonomous task, so
    # it must not leave per-thread autonomous state behind.
    assert bot._autonomous_state == {}


def test_a_new_announcement_of_the_same_request_renders_again() -> None:
    """The guard is per announcement: a re-announce (fresh link, new
    ``announce_id``) is a new message, its bus duplicate is not."""
    wire = _TelegramWire()
    bot = _bot(_API(), wire)
    second_link = LINK.replace("one-time-token", "second-token")

    async def scenario() -> None:
        first = _prompt(announce_id="a1")
        second = _prompt(announce_id="a2", connect_url=second_link)
        for event in (first, first, second, second):
            await bot._handle_firehose_event(_bus(event))

    asyncio.run(scenario())

    texts = wire.texts()
    assert len(texts) == 2
    assert LINK in texts[0] and second_link in texts[1]


def test_two_requests_in_one_chat_both_render() -> None:
    wire = _TelegramWire()
    bot = _bot(_API(), wire)

    async def scenario() -> None:
        await bot._handle_firehose_event(_bus(_prompt()))
        await bot._handle_firehose_event(
            _bus(_prompt(prompt_id="prompt-2", display_name="Todoist"))
        )

    asyncio.run(scenario())

    texts = wire.texts()
    assert len(texts) == 2
    assert "GitHub" in texts[0] and "Todoist" in texts[1]


def test_a_failed_send_does_not_burn_the_announcement() -> None:
    """If the first copy's send fails, a later copy still gets to deliver."""
    wire = _TelegramWire(unreachable=True)
    bot = _bot(_API(), wire)

    async def scenario() -> None:
        await bot._handle_firehose_event(_bus(_prompt()))
        wire.unreachable = False
        await bot._handle_firehose_event(_bus(_prompt(), task_id="todo-1"))

    asyncio.run(scenario())

    assert len(_with_link(wire.texts())) == 1


# ---------------------------------------------------------------------------
# Autonomous turns: once, readable, and counted as the turn's output
# ---------------------------------------------------------------------------


class _TodoAPI(_API):
    """Adds the delivery-report endpoint a TODO-driven turn reports to."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.reports: list[dict] = []

    async def report_todo_delivery(self, todo_id: str, **fields: Any) -> dict:
        self.reports.append({"todo_id": todo_id, **fields})
        return {}


class _AttachTodoAPI(_TodoAPI):
    """A backend that also serves the turn's own stream for attach."""

    def __init__(self, attach_events: list[dict], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.attach_events = attach_events

    async def reattach_turn_stream(
        self, thread_id: str, user_id: Any = None, *, turn_id: Any = None, from_seq: int = 0
    ):
        for event in self.attach_events:
            yield event


_TODO_STARTED = {
    "type": "task_started",
    "thread_id": f"telegram_{PRIVATE_CHAT}",
    "task_id": "todo-1",
    "todo_id": "todo-1",
}
_TODO_COMPLETED = {
    "type": "task_completed",
    "thread_id": f"telegram_{PRIVATE_CHAT}",
    "task_id": "todo-1",
    "todo_id": "todo-1",
    "content": "",
}


async def _settle(bot: NymeriaTelegramBot) -> None:
    """Let the bot's fire-and-forget work (delivery reports) finish."""
    for task in list(bot._background_tasks):
        await task


def test_todo_turn_on_the_firehose_posts_the_request_once_and_reports_delivered() -> None:
    """A self-invoke turn puts the request on the bus twice (the tool's
    direct copy and the mirrored stream chunk). With no attachable stream
    both reach the chat handler; the request is still one message, and it
    is the turn's output as far as the TODO's delivery report goes."""
    wire = _TelegramWire()
    api = _TodoAPI()
    bot = _bot(api, wire)

    async def scenario() -> None:
        for event in (
            _TODO_STARTED,
            _bus(_prompt()),
            _bus(_prompt(), task_id="todo-1"),
            _TODO_COMPLETED,
        ):
            await bot._handle_firehose_event(event)
        await _settle(bot)

    asyncio.run(scenario())

    assert len(_with_link(wire.texts())) == 1
    assert [(r["todo_id"], r["outcome"]) for r in api.reports] == [("todo-1", "delivered")]
    assert bot._autonomous_state == {}


@pytest.mark.parametrize("bus_first", [False, True])
def test_attached_todo_turn_posts_the_request_once_and_reports_delivered(
    bus_first: bool,
) -> None:
    """Attach-preferred delivery: the turn's own stream carries the request
    and so does the bus. Whichever copy arrives first delivers, and counts.

    The stream deliberately carries no ``tool_call``: its "Tool calls: N"
    footer bubble is itself a counted send, which would hide whether the
    request was."""
    wire = _TelegramWire()
    thread = f"telegram_{PRIVATE_CHAT}"
    api = _AttachTodoAPI([
        {"type": "turn_attach", "thread_id": thread, "state": "live"},
        {**_prompt(), "seq": 1},
        {"type": "done", "seq": 2},
    ])
    bot = _bot(api, wire)

    async def scenario() -> None:
        await bot._handle_firehose_event(_TODO_STARTED)
        attach_task = bot._autonomous_state[thread]["attach_task"]
        if bus_first:
            await bot._handle_firehose_event(_bus(_prompt()))
        await attach_task
        await bot._handle_firehose_event(_bus(_prompt(), task_id="todo-1"))
        await bot._handle_firehose_event(_TODO_COMPLETED)
        await _settle(bot)

    asyncio.run(scenario())

    assert len(_with_link(wire.texts())) == 1
    assert [(r["todo_id"], r["outcome"]) for r in api.reports] == [("todo-1", "delivered")]
    assert bot._autonomous_state == {}


def test_todo_turn_whose_request_cannot_be_sent_reports_failed() -> None:
    """The other half of the accounting: an unreachable chat is a FAILED
    delivery, not a turn with "no deliverable output"."""
    wire = _TelegramWire(unreachable=True)
    api = _TodoAPI()
    bot = _bot(api, wire)

    async def scenario() -> None:
        for event in (_TODO_STARTED, _bus(_prompt()), _TODO_COMPLETED):
            await bot._handle_firehose_event(event)
        await _settle(bot)

    asyncio.run(scenario())

    assert wire.shown == []
    assert [(r["todo_id"], r["outcome"]) for r in api.reports] == [("todo-1", "failed")]
    assert "Chat not found" in api.reports[0]["error"]


def test_autonomous_request_arrives_with_its_line_breaks_and_link_intact() -> None:
    """Telegram's HTML mode has no ``<br>``; sending one gets the message
    rejected, and the plain-text retry used to collapse every paragraph and
    leave ``&amp;`` in the sign-in URL."""
    wire = _TelegramWire()
    bot = _bot(_API(), wire)
    auth_url = "https://accounts.example.test/authorize?client_id=x&state=y"
    event = _prompt(
        mode="oauth", connect_url=None, auth_url=auth_url, timeout_seconds=180
    )

    async def scenario() -> None:
        for started in (_TODO_STARTED, _bus(event, task_id="todo-1")):
            await bot._handle_firehose_event(started)

    asyncio.run(scenario())

    assert wire.texts() == [
        f"Sign in to GitHub: {auth_url}\n\n"
        "This link expires in 3 minutes. Do not share it."
    ]


def test_private_chat_shows_the_command_exactly_as_it_must_be_typed() -> None:
    """The placeholder's angle brackets are markup to Telegram's HTML mode:
    unescaped, the message is rejected and the plain-text retry drops the
    placeholder from the command."""
    wire = _TelegramWire()
    bot = _bot(_API(), wire)
    event = _prompt(
        connect_url=None, capture="command", command_line="/auth set K7Q2 <value>"
    )

    asyncio.run(bot._handle_firehose_event(_bus(event)))

    assert wire.texts() == [
        "Credential setup requested for GitHub.\n\n"
        "Send this command in this chat:\n"
        "/auth set K7Q2 <value>\n\n"
        "The value goes straight to the credential vault and is not shown to "
        "the assistant."
    ]


# ---------------------------------------------------------------------------
# Not a private chat: no link, no code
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
_SHARED_NOTICE = (
    "A credential request for GitHub is open. Setup details are never posted "
    "in shared chats. Message me privately and send /auth to continue."
)


@pytest.mark.parametrize("kind", sorted(_SECRET_PAYLOADS))
@pytest.mark.parametrize("path", ["interactive", "bus"])
def test_group_chat_gets_the_notice_never_the_link_or_code(kind: str, path: str) -> None:
    fields, secrets = _SECRET_PAYLOADS[kind]
    event = _prompt(**fields)
    wire = _TelegramWire()
    bot = _bot(_API(stream=[event, {"type": "done"}]), wire)

    async def scenario() -> None:
        if path == "interactive":
            await _interactive_turn(bot, wire, chat_id=GROUP_CHAT)
        else:
            await bot._handle_firehose_event(_bus(event, chat_id=GROUP_CHAT))

    asyncio.run(scenario())

    assert wire.texts(GROUP_CHAT) == [_SHARED_NOTICE]
    for secret in secrets:
        assert not any(secret in text for _, text in wire.shown)


def test_thread_bound_to_a_group_gets_the_notice() -> None:
    """A desktop thread bound to a group chat: the request was made
    elsewhere, the group still must not receive the link."""
    wire = _TelegramWire()
    bot = _bot(_API(), wire)
    bot._set_local_binding(GROUP_CHAT, "desk-1")

    asyncio.run(
        bot._handle_firehose_event({**_prompt(), "thread_id": "desk-1", "task_id": ""})
    )

    assert wire.texts(GROUP_CHAT) == [_SHARED_NOTICE]


def test_private_chat_obeys_the_payloads_shared_space_flag() -> None:
    wire = _TelegramWire()
    bot = _bot(_API(), wire)

    asyncio.run(bot._handle_firehose_event(_bus(_prompt(shared_space=True))))

    # Nothing that completes the request, and no "message me privately":
    # this chat already is private, the payload just could not know it.
    assert wire.texts() == [
        "A credential request for GitHub is open. Send /auth here to see it."
    ]


# ---------------------------------------------------------------------------
# A muted thread still shows the request and its outcome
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


@pytest.mark.parametrize("mode", ["off", "notify_only"])
def test_muted_thread_still_shows_the_request_and_its_outcome(mode: str) -> None:
    wire = _TelegramWire()
    bot = _bot(_API(mode=mode), wire)

    async def scenario() -> None:
        for event in (
            _TODO_STARTED,
            _bus({"type": "response", "content": "muted transcript"}, task_id="todo-1"),
            _bus(_prompt(), task_id="todo-1"),
            _TODO_COMPLETED,
            _bus(_resolved()),
        ):
            await bot._handle_firehose_event(event)

    asyncio.run(scenario())

    texts = wire.texts()
    assert len(texts) == 2
    assert LINK in texts[0]
    assert texts[1] == "GitHub connected and verified."
    # The mute itself still holds for the turn's transcript.
    assert not any("muted transcript" in text for text in texts)


@pytest.mark.parametrize("mode", ["off", "notify_only"])
def test_muted_thread_still_shows_a_cancellation(mode: str) -> None:
    wire = _TelegramWire()
    bot = _bot(_API(mode=mode), wire)

    asyncio.run(bot._handle_firehose_event(_bus(_cancelled("expired"))))

    assert wire.texts() == ["The credential request for GitHub expired."]


# ---------------------------------------------------------------------------
# Outcome lines
# ---------------------------------------------------------------------------


def test_resolved_request_posts_one_line_however_often_the_event_arrives() -> None:
    wire = _TelegramWire()
    bot = _bot(_API(), wire)

    async def scenario() -> None:
        event = _bus(_resolved(resume=True))
        await bot._handle_firehose_event(event)
        await bot._handle_firehose_event({**event, "task_id": "todo-1"})

    asyncio.run(scenario())

    assert wire.texts() == ["GitHub connected and verified. The assistant will continue."]


def test_outcome_line_shows_a_name_with_markup_characters_as_written() -> None:
    """The line is sent as HTML: a name holding `<`, `>` or `&` must arrive
    as text, not be rejected by Telegram or read as a tag."""
    wire = _TelegramWire()
    bot = _bot(_API(), wire)

    asyncio.run(
        bot._handle_firehose_event(_bus(_resolved(display_name="Acme <Cloud> & Co", resume=True)))
    )

    assert wire.texts() == [
        "Acme <Cloud> & Co connected and verified. The assistant will continue."
    ]


def test_closed_request_posts_one_line_however_often_the_event_arrives() -> None:
    wire = _TelegramWire()
    bot = _bot(_API(), wire)

    async def scenario() -> None:
        event = _bus(_cancelled("denied"))
        await bot._handle_firehose_event(event)
        await bot._handle_firehose_event(event)

    asyncio.run(scenario())

    assert wire.texts() == ["The credential request for GitHub was declined."]


def test_each_ended_step_is_announced_and_the_request_can_still_close() -> None:
    """A request outlives its links: one can expire, ``/auth show`` mints
    another, a sign-in can fail, and the request can still expire for good.
    Every one of those is news, and none may swallow the next."""
    wire = _TelegramWire()
    bot = _bot(_API(), wire)
    still_open = (
        "The credential request for GitHub is still open, but {}. "
        "Send /auth show K7Q2 for a fresh one."
    )

    async def scenario() -> None:
        for event in (
            _cancelled("link_expired"),
            _cancelled("link_expired"),
            _cancelled("sign_in_failed"),
            _cancelled("expired"),
        ):
            await bot._handle_firehose_event(_bus(event))

    asyncio.run(scenario())

    assert wire.texts() == [
        still_open.format("its link or code expired"),
        still_open.format("its link or code expired"),
        still_open.format("the sign-in did not go through"),
        "The credential request for GitHub expired.",
    ]


def test_one_ended_step_delivered_twice_is_announced_once() -> None:
    """The backend names each step-ended event, so a second copy of one is
    dropped while the next ended step (its own id) is still news."""
    wire = _TelegramWire()
    bot = _bot(_API(), wire)

    async def scenario() -> None:
        for event in (
            _cancelled("link_expired", event_id="e1"),
            _cancelled("link_expired", event_id="e1"),
            _cancelled("link_expired", event_id="e2"),
        ):
            await bot._handle_firehose_event(_bus(event))

    asyncio.run(scenario())

    assert len(wire.texts()) == 2
    assert all("its link or code expired" in text for text in wire.texts())


def test_a_request_whose_step_ended_can_still_resolve() -> None:
    wire = _TelegramWire()
    bot = _bot(_API(), wire)

    async def scenario() -> None:
        await bot._handle_firehose_event(_bus(_cancelled("sign_in_failed")))
        await bot._handle_firehose_event(_bus(_resolved(verified=False)))

    asyncio.run(scenario())

    assert len(wire.texts()) == 2
    assert wire.texts()[1] == "GitHub connected."


def test_outcome_of_a_command_typed_in_this_chat_is_not_repeated() -> None:
    """``/auth set`` answered in this chat already; the event would echo it."""
    wire = _TelegramWire()
    bot = _bot(_API(), wire)
    thread = f"telegram_{PRIVATE_CHAT}"

    asyncio.run(
        bot._handle_firehose_event(
            _bus(_resolved(via="command", resolved_in_thread=thread))
        )
    )

    assert wire.shown == []


def test_outcome_of_a_command_typed_elsewhere_is_shown() -> None:
    wire = _TelegramWire()
    bot = _bot(_API(), wire)

    asyncio.run(
        bot._handle_firehose_event(
            _bus(_resolved(via="command", resolved_in_thread="some-desktop-thread"))
        )
    )

    assert wire.texts() == ["GitHub connected and verified."]


def test_outcome_skip_follows_the_thread_the_chat_is_bound_to() -> None:
    """The request lives on the chat's native thread, but the chat has since
    been bound to another one: a command typed here runs in the BOUND
    thread, and its reply landed here, so the line is still an echo."""
    wire = _TelegramWire()
    bot = _bot(_API(), wire)
    bot._set_local_binding(PRIVATE_CHAT, "desk-1")

    asyncio.run(
        bot._handle_firehose_event(
            _bus(_cancelled("denied", via="command", resolved_in_thread="desk-1"))
        )
    )

    assert wire.shown == []


def test_outcome_line_in_a_group_sends_the_person_to_a_private_chat() -> None:
    wire = _TelegramWire()
    bot = _bot(_API(), wire)

    asyncio.run(
        bot._handle_firehose_event(_bus(_cancelled("link_expired"), chat_id=GROUP_CHAT))
    )

    assert wire.texts(GROUP_CHAT) == [
        "The credential request for GitHub is still open, but its link or "
        "code expired. Message me privately and send /auth show K7Q2 for a "
        "fresh one."
    ]
