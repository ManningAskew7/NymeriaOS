"""Discord DMs with no bound thread are ROUTERS (2026-12-01 plan, behaviors
12 to 17 for Discord).

In such a DM every message must lead with ``@<thread>``: it is sent with
``require_mention`` so the backend refuses an unresolved mention, a message
without one gets the local notice and no API chat call. Bound DMs and guild
channels keep the ordinary flow. After ``dispatched`` the channel gets one
ack and none of the target's turn. Notifications a thread sends carry its
label as a bold first line on every chunk, and a reply to one is addressed
back to that thread.

Skipped edges, named: a guild-channel ``@thread`` message is composed as
before (context block and sender label in front), which the backend's
first-token mention parser does not read as a mention; that pre-existing
gap is out of this contract. The sync ``/chat/sync`` fallback cannot tell a
dispatched reply apart (no marker in the response schema).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import discord
from discord.ext import commands

from nymeria.triggers import discord_bot as discord_bot_module
from nymeria.triggers.bot_helpers import SeenEventCache
from nymeria.triggers.discord_bot import ChannelBinding, NymeriaDiscordBot
from nymeria.triggers.sse_consumer import NotificationReplyRoutes

BOT_USER_ID = 1
DM_CHANNEL = 555
GUILD = 77
GUILD_CHANNEL = 556


class _Message:
    def __init__(self, content: str, message_id: int, author_id: int = BOT_USER_ID) -> None:
        self.content = content
        self.id = message_id
        self.author = SimpleNamespace(id=author_id)


class _Channel:
    def __init__(self, channel_id: int = DM_CHANNEL, *, dm: bool = True) -> None:
        self.id = channel_id
        self.type = discord.ChannelType.private if dm else discord.ChannelType.text
        self.sent: List[_Message] = []
        self.fetched: List[int] = []
        self.history_calls = 0

    async def send(self, content: Optional[str] = None, **kwargs: Any) -> _Message:
        message = _Message(content or "", len(self.sent) + 1)
        self.sent.append(message)
        return message

    async def fetch_message(self, message_id: int) -> _Message:
        self.fetched.append(message_id)
        for message in self.sent:
            if message.id == message_id:
                return message
        raise RuntimeError("Unknown Message")

    async def trigger_typing(self) -> None:
        return None

    def history(self, **kwargs: Any) -> Any:
        self.history_calls += 1

        class _Empty:
            def __aiter__(self):
                return self

            async def __anext__(self):
                raise StopAsyncIteration

        return _Empty()

    def texts(self) -> List[str]:
        return [message.content for message in self.sent]


def _user_message(
    channel: _Channel,
    content: str = "hello",
    *,
    guild_id: Optional[int] = None,
    reference: Any = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=888,
        author=SimpleNamespace(id=42, bot=False, display_name="Alice", name="alice"),
        guild=SimpleNamespace(id=guild_id) if guild_id is not None else None,
        content=content,
        channel=channel,
        mentions=[],
        reference=reference,
    )


def _reference(message_id: int, resolved: Any = None) -> SimpleNamespace:
    """A Discord message reference: the id always, the message when cached."""
    return SimpleNamespace(message_id=message_id, resolved=resolved)


class _CaptureAPI:
    def __init__(self, events: Optional[List[dict]] = None) -> None:
        self.events = events or [{"type": "done"}]
        self.chat_calls: List[Dict[str, Any]] = []

    async def chat_stream(self, message: str, thread_id: str, user_id: str, **kwargs: Any):
        self.chat_calls.append(
            {"message": message, "thread_id": thread_id, "user_id": user_id, **kwargs}
        )
        for event in self.events:
            yield event


def _make_bot(
    channel: _Channel,
    *,
    bound_thread: Optional[str] = None,
    capture_turns: bool = True,
    api: Optional[_CaptureAPI] = None,
) -> tuple[NymeriaDiscordBot, List[Dict[str, Any]]]:
    """A bot without a gateway (``__new__``, as the sibling suites do)."""
    bot = NymeriaDiscordBot.__new__(NymeriaDiscordBot)
    bot.api = api or _CaptureAPI()
    bot.respond_mode = "all"
    bot._default_account = None
    bot._default_account_guilds = set()
    bot._context_enabled = {}
    bot._show_tool_calls = {}
    bot._autonomous_state = {}
    bot._notification_routes = NotificationReplyRoutes()
    bot._background_tasks = set()
    bot._auth_prompt_seen = SeenEventCache()
    bot._connection = SimpleNamespace(user=SimpleNamespace(id=BOT_USER_ID))

    async def _resolve(discord_user_id: int) -> str:
        return "user-1"

    bot._user_resolver = SimpleNamespace(resolve=_resolve)

    async def _collect_attachments(message: Any) -> tuple[list, list]:
        return getattr(message, "fake_attachments", []), []

    bot._collect_attachments = _collect_attachments
    bot.get_channel = lambda channel_id: channel if channel_id == channel.id else None
    if bound_thread is not None:
        bot.set_channel_binding(channel.id, ChannelBinding(bound_thread, "user-1"))
    # The state after the on_ready refresh succeeded (see the pre-load test).
    bot._bindings_loaded = True

    turns: List[Dict[str, Any]] = []
    if capture_turns:

        async def _stream_to_channel(**kwargs: Any) -> None:
            turns.append(kwargs)

        bot._stream_to_channel = _stream_to_channel
    return bot, turns


def _deliver(bot: NymeriaDiscordBot, message: Any) -> None:
    asyncio.run(bot.on_message(message))


def _notify(
    bot: NymeriaDiscordBot,
    *,
    thread_id: str = f"discord_dm_{DM_CHANNEL}",
    message: str = "The report is ready.",
    **data: Any,
) -> None:
    asyncio.run(
        bot._handle_sse_event(
            {"type": "notification", "thread_id": thread_id, "message": message, **data}
        )
    )


# -- 12: an unbound DM routes or refuses ----------------------------------------


def test_unbound_dm_plain_text_gets_the_notice_and_no_turn():
    channel = _Channel()
    bot, turns = _make_bot(channel)

    _deliver(bot, _user_message(channel, "hello"))

    [notice] = channel.texts()
    assert notice.startswith("This chat isn't bound to a thread.")
    assert "@<thread name or id>" in notice
    assert "/bind or /switch" in notice
    assert turns == []


def test_unbound_dm_mention_is_sent_bare_with_require_mention():
    channel = _Channel()
    bot, turns = _make_bot(channel)
    bot._context_enabled = {channel.id: True}

    _deliver(bot, _user_message(channel, "@Research summarize the notes"))

    [turn] = turns
    assert turn["message"] == "@Research summarize the notes"
    assert turn["thread_id"] == f"discord_dm_{DM_CHANNEL}"
    assert turn["require_mention"] is True
    assert channel.history_calls == 0  # a context block would hide the mention
    assert channel.texts() == []


def test_unbound_dm_renders_the_mention_required_error():
    refusal = "No thread of yours matches @Nope. Nothing was sent."
    api = _CaptureAPI(
        [
            {"type": "error", "code": "mention_required", "content": refusal},
            {"type": "done", "status": "error"},
        ]
    )
    channel = _Channel()
    bot, _ = _make_bot(channel, capture_turns=False, api=api)

    _deliver(bot, _user_message(channel, "@Nope hi"))

    assert api.chat_calls[0]["require_mention"] is True
    assert [text for text in channel.texts() if refusal in text]


def test_unbound_dm_attachment_only_gets_the_notice():
    channel = _Channel()
    bot, turns = _make_bot(channel)
    message = _user_message(channel, "")
    message.fake_attachments = [{"file_type": "image", "data_url": "data:image/png;base64,AA=="}]

    _deliver(bot, message)

    assert turns == []
    assert channel.texts()[0].startswith("This chat isn't bound to a thread.")


def test_unbound_dm_typed_slash_command_is_still_relayed(monkeypatch):
    """Slash commands are outside the router rule: a typed ``/`` line in a
    DM keeps its backend relay."""
    channel = _Channel()
    bot, turns = _make_bot(channel)
    relayed: List[str] = []

    async def _forward(api: Any, command: str, **kwargs: Any) -> bool:
        relayed.append(command)
        return True

    monkeypatch.setattr(discord_bot_module, "forward_backend_command", _forward)

    _deliver(bot, _user_message(channel, "/status"))

    assert relayed == ["/status"]
    assert turns == []
    assert channel.texts() == []


def test_before_the_bindings_have_loaded_a_dm_runs_as_before():
    """An empty cache means "unknown", not "unbound": a bound DM must not be
    refused while the first refresh is still failing."""
    api = _CaptureAPI()
    channel = _Channel()
    bot, _ = _make_bot(channel, capture_turns=False, api=api)
    bot._bindings_loaded = False

    _deliver(bot, _user_message(channel, "hello"))

    [call] = api.chat_calls
    assert call["thread_id"] == f"discord_dm_{DM_CHANNEL}"
    assert "require_mention" not in call
    assert channel.texts() == []


# -- 13, 14: bound DMs and guild channels are unchanged -----------------------------


def test_bound_dm_is_unchanged():
    api = _CaptureAPI()
    channel = _Channel()
    bot, _ = _make_bot(channel, bound_thread="desk-thread", capture_turns=False, api=api)

    _deliver(bot, _user_message(channel, "hello"))

    [call] = api.chat_calls
    assert call["message"] == "hello"
    assert call["thread_id"] == "desk-thread"
    assert "require_mention" not in call
    assert channel.texts() == []


def test_guild_channel_is_unchanged():
    api = _CaptureAPI()
    channel = _Channel(GUILD_CHANNEL, dm=False)
    bot, _ = _make_bot(channel, capture_turns=False, api=api)

    _deliver(bot, _user_message(channel, "hello", guild_id=GUILD))

    [call] = api.chat_calls
    assert call["message"] == "[Message from Alice]\nhello"
    assert call["thread_id"] == f"discord_{GUILD}_{GUILD_CHANNEL}"
    assert "require_mention" not in call
    assert channel.texts() == []


# -- 15: one ack after dispatched, nothing of the target's turn -----------------


def test_stream_posts_only_the_dispatch_ack():
    api = _CaptureAPI(
        [
            {"type": "dispatched", "title": "Research", "target_thread_id": "thr-1"},
            {"type": "turn_started", "turn_id": "t-research"},
            {"type": "tool_call", "id": "c1", "name": "web_search", "args": {}},
            {"type": "tool_result", "id": "c1", "result": "found"},
            {"type": "response", "content": "Done."},
            {"type": "done"},
        ]
    )
    channel = _Channel()
    bot, _ = _make_bot(channel, capture_turns=False, api=api)

    _deliver(bot, _user_message(channel, "@Research compare notes"))

    assert channel.texts() == ["Sent to Research."]


# -- 16: a labelled notification -------------------------------------------------


def test_notification_label_leads_every_chunk_in_bold():
    channel = _Channel()
    bot, _ = _make_bot(channel)
    body = " ".join(f"word{i}" for i in range(400))  # splits into two messages
    assert len(body) > 2000

    _notify(bot, message=body, sender_label="Research", sender_thread_id="thr-1")

    texts = channel.texts()
    assert len(texts) == 2
    assert all(text.startswith("**Research**\n") for text in texts)
    assert all(len(text) <= 2000 for text in texts)
    assert "".join(text[len("**Research**\n"):] for text in texts).split() == body.split()


def test_notification_label_markdown_is_escaped():
    channel = _Channel()
    bot, _ = _make_bot(channel)

    _notify(bot, sender_label="Re_search *x*", sender_thread_id="thr-1")

    [text] = channel.texts()
    assert text.startswith("**Re\\_search \\*x\\***\n")


def test_notification_without_a_label_is_byte_identical_to_today():
    channel = _Channel()
    bot, _ = _make_bot(channel)

    _notify(bot, message="Plain **done**.")

    assert channel.texts() == ["Plain **done**."]


# -- 17: reply routing -------------------------------------------------------------


def test_reply_to_a_posted_notification_is_addressed_to_its_thread():
    channel = _Channel()
    bot, turns = _make_bot(channel)
    _notify(bot, sender_label="Research", sender_thread_id="thr-1")
    posted = channel.sent[-1]

    _deliver(
        bot,
        _user_message(channel, "thanks, now draft the reply", reference=_reference(posted.id, posted)),
    )

    [turn] = turns
    assert turn["message"] == "@thr-1 thanks, now draft the reply"
    assert turn["require_mention"] is True


def test_reply_already_addressed_to_a_thread_is_left_alone():
    channel = _Channel()
    bot, turns = _make_bot(channel)
    _notify(bot, sender_label="Research", sender_thread_id="thr-1")
    posted = channel.sent[-1]

    _deliver(bot, _user_message(channel, "@Ops take this over", reference=_reference(posted.id, posted)))

    assert turns[0]["message"] == "@Ops take this over"


def test_after_a_restart_an_unbound_dm_reply_falls_back_to_the_label_line():
    """The route map is in-memory; after a restart the replied message's
    first line (the rendered label, markdown undone) is all the bot has."""
    channel = _Channel()
    bot, turns = _make_bot(channel)
    with_id = _Message("**Research (thr-1)**\nThe body.", 5)
    escaped = _Message("**Re\\_search Notes**\nThe body.", 6)

    _deliver(bot, _user_message(channel, "and then?", reference=_reference(5, with_id)))
    _deliver(bot, _user_message(channel, "and then?", reference=_reference(6, escaped)))

    assert [turn["message"] for turn in turns] == [
        "@thr-1 and then?",
        '@"Re_search Notes" and then?',
    ]


def test_restart_fallback_fetches_an_uncached_replied_message():
    channel = _Channel()
    bot, turns = _make_bot(channel)
    channel.sent.append(_Message("**Research (thr-1)**\nThe body.", 9))

    _deliver(bot, _user_message(channel, "and then?", reference=_reference(9, None)))

    assert channel.fetched == [9]
    assert turns[0]["message"] == "@thr-1 and then?"


def test_reply_to_the_users_own_message_is_not_a_route():
    channel = _Channel()
    bot, turns = _make_bot(channel)
    theirs = _Message("Research (thr-1)", 5, author_id=42)

    _deliver(bot, _user_message(channel, "hello", reference=_reference(5, theirs)))

    assert turns == []
    assert channel.texts()[0].startswith("This chat isn't bound to a thread.")


def test_in_a_bound_dm_a_reply_to_an_ordinary_bot_message_is_untouched():
    api = _CaptureAPI()
    channel = _Channel()
    bot, _ = _make_bot(channel, bound_thread="desk-thread", capture_turns=False, api=api)
    ordinary = _Message("Shall I send it?\nDetails.", 5)

    _deliver(bot, _user_message(channel, "yes please", reference=_reference(5, ordinary)))

    [call] = api.chat_calls
    assert call["message"] == "yes please"
    assert call["thread_id"] == "desk-thread"
    assert "require_mention" not in call


def test_in_a_bound_dm_a_reply_to_a_posted_notification_still_routes():
    api = _CaptureAPI()
    channel = _Channel()
    bot, _ = _make_bot(channel, bound_thread="desk-thread", capture_turns=False, api=api)
    _notify(bot, thread_id="desk-thread", sender_label="Research", sender_thread_id="thr-1")
    posted = channel.sent[-1]

    _deliver(bot, _user_message(channel, "ship it", reference=_reference(posted.id, posted)))

    [call] = api.chat_calls
    assert call["message"] == "@thr-1 ship it"
    assert call["thread_id"] == "desk-thread"
    assert "require_mention" not in call


# -- 15 + 17: the dispatch ack, its reply route, and the target's prompts ------

_DISPATCHED = {"type": "dispatched", "title": "Research", "target_thread_id": "thr-2"}


def _deliver_and_drain(bot: NymeriaDiscordBot, message: Any) -> None:
    """Deliver a message, then let the background drain of a dispatched
    stream run to its end (the part that waits on the turn has returned)."""

    async def go() -> None:
        await bot.on_message(message)
        await asyncio.gather(*bot._background_tasks)

    asyncio.run(go())


def test_a_reply_to_the_dispatch_ack_is_addressed_to_the_target_thread():
    api = _CaptureAPI([_DISPATCHED, {"type": "turn_started", "turn_id": "t"},
                       {"type": "response", "content": "Done."}, {"type": "done"}])
    channel = _Channel()
    bot, _ = _make_bot(channel, capture_turns=False, api=api)

    _deliver_and_drain(bot, _user_message(channel, "@Research start the review"))
    assert channel.texts() == ["Sent to Research."]
    ack = channel.sent[-1]

    _deliver(
        bot,
        _user_message(channel, "and include the budget", reference=_reference(ack.id, ack)),
    )

    assert api.chat_calls[1]["message"] == "@thr-2 and include the budget"
    assert api.chat_calls[1]["require_mention"] is True


def test_a_dispatched_turns_prompts_still_reach_the_dm():
    """The target turn's credential request and approval prompt are rendered
    from the dispatched stream in the background; its reply text is not."""
    api = _CaptureAPI(
        [
            _DISPATCHED,
            {"type": "turn_started", "turn_id": "t"},
            {"type": "auth_prompt", "prompt_id": "p1", "display_name": "GitHub",
             "connect_url": "https://example.test/connect/p1"},
            {"type": "hook_approval", "record_id": "r1", "tool_name": "web_search"},
            {"type": "response", "content": "Done."},
            {"type": "done"},
        ]
    )
    channel = _Channel()
    bot, _ = _make_bot(channel, capture_turns=False, api=api)

    _deliver_and_drain(bot, _user_message(channel, "@Research start"))

    texts = channel.texts()
    assert texts[0] == "Sent to Research."
    assert [t for t in texts if "https://example.test/connect/p1" in t]
    assert [t for t in texts if "web_search" in t and "/hook approve r1" in t]
    assert not [t for t in texts if "Done." in t]


def test_close_cancels_a_running_dispatched_drain(monkeypatch):
    channel = _Channel()
    bot, _ = _make_bot(channel)
    closed: List[bool] = []

    async def _super_close(self: Any) -> None:
        closed.append(True)

    monkeypatch.setattr(commands.Bot, "close", _super_close)

    async def go() -> None:
        started = asyncio.Event()

        async def forever() -> None:
            started.set()
            await asyncio.sleep(3600)

        task = bot._spawn_background_task(forever())
        await started.wait()
        await bot.close()
        assert task.cancelled()
        assert closed == [True]
        assert bot._background_tasks == set()

    asyncio.run(go())


# -- a command under a sentence still reaches the backend's secret refusal -----


def test_a_dm_command_under_a_sentence_reaches_the_backend():
    """A key typed after a sentence is still a command carrying a secret: the
    backend's refusal must see it rather than the router notice."""
    channel = _Channel()
    bot, turns = _make_bot(channel)
    bot._context_enabled = {channel.id: False}

    _deliver(bot, _user_message(channel, "here is the key\n/auth set K7Q2"))

    [turn] = turns
    assert turn["message"] == "here is the key\n/auth set K7Q2"
    assert turn["require_mention"] is True
    assert channel.texts() == []
