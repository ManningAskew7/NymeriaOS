"""Telegram private chats with no bound thread are ROUTERS (2026-12-01 plan,
behaviors 12 to 17 for Telegram).

In such a chat every message must lead with ``@<thread>``: it is sent with
``require_mention`` so the backend refuses an unresolved mention, a message
without one gets the local notice and no API chat call. Bound private chats
and groups keep the ordinary flow. Notifications a thread sends carry its
label as a bold first line on every chunk, and a swipe-reply to one is
addressed back to that thread.

Skipped edges, named: the sync ``/chat/sync`` fallback after a stream that
failed pre-turn cannot tell a dispatched reply from an ordinary one (the
response schema has no dispatch marker), so it renders the target's reply;
``/ask``, chat-stream slash commands and reaction turns are unchanged by
the contract and not re-tested here.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from nymeria.triggers.telegram_bot import NymeriaTelegramBot
from nymeria.triggers.telegram_format import markdown_to_html

BOT_ID = 999
DM = 123  # positive: a 1:1 chat
GROUP = -100500


class _FakeContextBot:
    id = BOT_ID

    def __init__(self) -> None:
        self.sent: List[tuple[int, str]] = []
        self.markups: List[Any] = []  # reply_markup per message (None: no buttons)

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        self.sent.append((chat_id, text))
        self.markups.append(kwargs.get("reply_markup"))
        return SimpleNamespace(message_id=len(self.sent), chat_id=chat_id, text=text)

    async def send_chat_action(self, chat_id: int, action: str) -> None:
        return None

    def texts(self) -> List[str]:
        return [text for _, text in self.sent]


class _FakeMessage:
    def __init__(
        self,
        text: Optional[str],
        *,
        chat_id: int = DM,
        message_id: int = 1,
        caption: Optional[str] = None,
        reply_to_message: Any = None,
    ) -> None:
        self.text = text
        self.caption = caption
        self.photo: list = []
        self.document = None
        self.voice = None
        self.audio = None
        self.message_id = message_id
        self.chat = SimpleNamespace(id=chat_id)
        self.reply_to_message = reply_to_message
        self.replies: List[str] = []

    async def reply_text(self, text: str, **kwargs: Any) -> None:
        self.replies.append(text)


def _bot_reply(message_id: int, text: str, *, author_id: int = BOT_ID) -> SimpleNamespace:
    """The message a user swipe-replied to, as Telegram attaches it."""
    return SimpleNamespace(
        message_id=message_id, text=text, from_user=SimpleNamespace(id=author_id)
    )


def _update(
    text: Optional[str] = "hello",
    *,
    chat_id: int = DM,
    chat_type: str = "private",
    reply_to_message: Any = None,
    caption: Optional[str] = None,
    message_id: int = 1,
) -> SimpleNamespace:
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
        message=_FakeMessage(
            text,
            chat_id=chat_id,
            message_id=message_id,
            caption=caption,
            reply_to_message=reply_to_message,
        ),
        callback_query=None,
    )


class _CaptureAPI:
    def __init__(self, events: Optional[List[dict]] = None) -> None:
        self.events = events or [{"type": "done"}]
        self.chat_calls: List[Dict[str, Any]] = []

    async def resolve_platform_user(self, platform: str, platform_user_id: str):
        return "user-1"

    async def get_thread_config(self, thread_id: str, user_id: Optional[str] = None):
        return {}

    async def chat_stream(self, message: str, thread_id: str, user_id: str, **kwargs: Any):
        self.chat_calls.append(
            {"message": message, "thread_id": thread_id, "user_id": user_id, **kwargs}
        )
        for event in self.events:
            yield event


def _make_bot(
    api: Optional[_CaptureAPI] = None, *, bound: Optional[Dict[int, str]] = None
) -> tuple[NymeriaTelegramBot, _FakeContextBot, SimpleNamespace]:
    api = api or _CaptureAPI()
    bot = NymeriaTelegramBot(api=api, bot_token="test-token")  # type: ignore[arg-type]
    for chat_id, thread_id in (bound or {}).items():
        bot._bindings[chat_id] = thread_id
        bot._reverse_bindings[thread_id] = chat_id
    # The state after the startup refresh succeeded (see the pre-load test).
    bot._bindings_loaded = True
    ctx_bot = _FakeContextBot()
    # Autonomous sends (notifications) have no update context.
    bot._application = SimpleNamespace(bot=ctx_bot)
    return bot, ctx_bot, SimpleNamespace(bot=ctx_bot)


def _deliver(bot: NymeriaTelegramBot, update: Any, context: Any) -> None:
    asyncio.run(bot._on_message(update, context))


def _notify(
    bot: NymeriaTelegramBot,
    *,
    thread_id: str = f"telegram_{DM}",
    message: str = "The report is ready.",
    **data: Any,
) -> None:
    asyncio.run(
        bot._handle_sse_event(
            {"type": "notification", "thread_id": thread_id, "message": message, **data}
        )
    )


# -- 12: an unbound private chat routes or refuses -----------------------------


def test_unbound_private_chat_plain_text_gets_the_notice_and_no_turn():
    bot, ctx_bot, context = _make_bot()

    _deliver(bot, _update("hello"), context)

    [(chat_id, notice)] = ctx_bot.sent
    assert chat_id == DM
    assert notice.startswith("This chat isn't bound to a thread.")
    assert "@<thread name or id>" in notice
    assert "/threads or /new" in notice
    assert bot.api.chat_calls == []


def test_unbound_private_chat_mention_is_sent_with_require_mention():
    api = _CaptureAPI()
    bot, ctx_bot, context = _make_bot(api)

    _deliver(bot, _update("@Research summarize the notes"), context)

    [call] = api.chat_calls
    assert call["message"] == "@Research summarize the notes"
    assert call["thread_id"] == f"telegram_{DM}"
    assert call["require_mention"] is True
    assert ctx_bot.texts() == []  # no notice: the backend judges the mention


def test_unbound_private_chat_renders_the_mention_required_error():
    refusal = "No thread of yours matches @Nope. Nothing was sent."
    api = _CaptureAPI(
        [
            {"type": "error", "code": "mention_required", "content": refusal},
            {"type": "done", "status": "error"},
        ]
    )
    bot, ctx_bot, context = _make_bot(api)

    _deliver(bot, _update("@Nope hi"), context)

    assert api.chat_calls[0]["require_mention"] is True
    assert [text for text in ctx_bot.texts() if refusal in text]


def test_unbound_private_chat_attachment_only_gets_the_notice():
    bot, ctx_bot, context = _make_bot()

    async def _collect(update: Any, context: Any) -> tuple[list, list]:
        return [{"file_type": "image", "data_url": "data:image/png;base64,AA==",
                 "mime_type": "image/png", "file_name": "a.png"}], []

    bot._collect_attachments = _collect  # type: ignore[method-assign]

    _deliver(bot, _update(None), context)

    assert bot.api.chat_calls == []
    assert len(ctx_bot.sent) == 1
    assert ctx_bot.texts()[0].startswith("This chat isn't bound to a thread.")


def test_unbound_private_chat_caption_counts_as_the_message():
    api = _CaptureAPI()
    bot, ctx_bot, context = _make_bot(api)
    attachment = {"file_type": "image", "data_url": "data:image/png;base64,AA==",
                  "mime_type": "image/png", "file_name": "a.png"}

    async def _collect(update: Any, context: Any) -> tuple[list, list]:
        return [attachment], []

    bot._collect_attachments = _collect  # type: ignore[method-assign]

    _deliver(bot, _update(None, caption="@Research what is this?"), context)

    [call] = api.chat_calls
    assert call["message"] == "@Research what is this?"
    assert call["attachments"] == [attachment]
    assert call["require_mention"] is True


def test_unbound_private_chat_voice_transcript_counts_as_the_message():
    bot, ctx_bot, context = _make_bot()

    async def _transcribe(update: Any, context: Any, *, user_id: str) -> tuple[str, list]:
        return "remind me tomorrow", []

    bot._transcribe_inbound_audio = _transcribe  # type: ignore[method-assign]

    _deliver(bot, _update(None), context)

    assert bot.api.chat_calls == []
    assert ctx_bot.texts()[0].startswith("This chat isn't bound to a thread.")


def test_before_the_bindings_have_loaded_a_private_chat_runs_as_before():
    """An empty cache means "unknown", not "unbound": a bound chat must not
    be refused while the first refresh is still failing."""
    api = _CaptureAPI()
    bot, ctx_bot, context = _make_bot(api)
    bot._bindings_loaded = False

    _deliver(bot, _update("hello"), context)

    [call] = api.chat_calls
    assert call["thread_id"] == f"telegram_{DM}"
    assert "require_mention" not in call
    assert ctx_bot.texts() == []


# -- 13, 14: bound chats and groups are unchanged -------------------------------


def test_bound_private_chat_is_unchanged():
    api = _CaptureAPI()
    bot, ctx_bot, context = _make_bot(api, bound={DM: "desk-thread"})

    _deliver(bot, _update("hello"), context)

    [call] = api.chat_calls
    assert call["message"] == "hello"
    assert call["thread_id"] == "desk-thread"
    assert "require_mention" not in call
    assert ctx_bot.texts() == []


def test_group_chat_is_unchanged():
    api = _CaptureAPI()
    bot, ctx_bot, context = _make_bot(api)
    # Groups only answer replies to the bot (the existing gate).
    reply = _bot_reply(7, "Earlier answer from the bot.")

    _deliver(
        bot,
        _update("hello", chat_id=GROUP, chat_type="supergroup", reply_to_message=reply),
        context,
    )

    [call] = api.chat_calls
    assert call["message"] == "hello"
    assert call["thread_id"] == f"telegram_{GROUP}"
    assert "require_mention" not in call
    assert ctx_bot.texts() == []


# -- 16: a labelled notification -------------------------------------------------


def test_notification_label_leads_every_chunk_in_bold():
    bot, ctx_bot, _ = _make_bot()
    body = " ".join(f"word{i}" for i in range(900))  # splits into two bubbles
    assert len(markdown_to_html(body)) > 4000

    _notify(
        bot, message=body, sender_label="Research", sender_thread_id="thr-1"
    )

    texts = ctx_bot.texts()
    assert len(texts) == 2
    assert all(text.startswith("<b>Research</b>\n") for text in texts)
    assert all(len(text) <= 4096 for text in texts)
    assert "".join(text[len("<b>Research</b>\n"):] for text in texts).split() == body.split()


def test_notification_label_is_html_escaped():
    bot, ctx_bot, _ = _make_bot()

    _notify(bot, sender_label="R&D <Ops>", sender_thread_id="thr-1")

    [text] = ctx_bot.texts()
    assert text.startswith("<b>R&amp;D &lt;Ops&gt;</b>\n")


def test_notification_without_a_label_is_byte_identical_to_today():
    bot, ctx_bot, _ = _make_bot()

    _notify(bot, message="Plain **done**.")

    assert ctx_bot.texts() == [markdown_to_html("Plain **done**.")]


def test_notification_with_an_empty_label_renders_no_header():
    bot, ctx_bot, _ = _make_bot()

    _notify(bot, message="Done.", sender_label="", sender_thread_id="thr-1")

    assert ctx_bot.texts() == [markdown_to_html("Done.")]


# -- 17: swipe-reply routing -------------------------------------------------------


def _posted_notification(
    bot: NymeriaTelegramBot, ctx_bot: _FakeContextBot, **data: Any
) -> SimpleNamespace:
    """Post a labelled notification and return it as a reply target."""
    _notify(bot, sender_label="Research", sender_thread_id="thr-1", **data)
    message_id = len(ctx_bot.sent)
    return _bot_reply(message_id, ctx_bot.texts()[-1])


def test_reply_to_a_posted_notification_is_addressed_to_its_thread():
    api = _CaptureAPI()
    bot, ctx_bot, context = _make_bot(api)
    target = _posted_notification(bot, ctx_bot)

    _deliver(bot, _update("thanks, now draft the reply", reply_to_message=target), context)

    [call] = api.chat_calls
    assert call["message"] == "@thr-1 thanks, now draft the reply"
    assert call["require_mention"] is True


def test_every_chunk_of_a_notification_is_a_reply_target():
    api = _CaptureAPI()
    bot, ctx_bot, context = _make_bot(api)
    body = " ".join(f"word{i}" for i in range(900))
    _notify(bot, message=body, sender_label="Research", sender_thread_id="thr-1")
    assert len(ctx_bot.sent) == 2
    second_chunk = _bot_reply(2, ctx_bot.texts()[1])

    _deliver(bot, _update("go on", reply_to_message=second_chunk), context)

    assert api.chat_calls[0]["message"] == "@thr-1 go on"


def test_reply_already_addressed_to_a_thread_is_left_alone():
    api = _CaptureAPI()
    bot, ctx_bot, context = _make_bot(api)
    target = _posted_notification(bot, ctx_bot)

    _deliver(bot, _update("@Ops take this over", reply_to_message=target), context)

    assert api.chat_calls[0]["message"] == "@Ops take this over"


def test_after_a_restart_an_unbound_chat_reply_falls_back_to_the_label_line():
    """The route map is in-memory; after a restart the replied message's
    first line (the label) is all the bot has."""
    api = _CaptureAPI()
    bot, ctx_bot, context = _make_bot(api)

    _deliver(
        bot,
        _update("and then?", reply_to_message=_bot_reply(5, "Research (thr-1)\nThe body.")),
        context,
    )
    _deliver(
        bot,
        _update("and then?", reply_to_message=_bot_reply(6, "Research Notes\nThe body.")),
        context,
    )
    # A direct-HTTP notification (sent as the bot itself) labels in brackets.
    _deliver(
        bot,
        _update("and then?", reply_to_message=_bot_reply(7, "[SecurityAnalyst]\nThe body.")),
        context,
    )

    assert [call["message"] for call in api.chat_calls] == [
        "@thr-1 and then?",
        '@"Research Notes" and then?',
        '@"SecurityAnalyst" and then?',
    ]


def test_reply_to_the_users_own_message_is_not_a_route():
    bot, ctx_bot, context = _make_bot()

    _deliver(
        bot,
        _update("hello", reply_to_message=_bot_reply(5, "Research (thr-1)", author_id=42)),
        context,
    )

    assert bot.api.chat_calls == []
    assert ctx_bot.texts()[0].startswith("This chat isn't bound to a thread.")


def test_in_a_bound_chat_a_reply_to_an_ordinary_bot_message_is_untouched():
    api = _CaptureAPI()
    bot, ctx_bot, context = _make_bot(api, bound={DM: "desk-thread"})

    _deliver(
        bot,
        _update("yes please", reply_to_message=_bot_reply(5, "Shall I send it?\nDetails.")),
        context,
    )

    [call] = api.chat_calls
    assert call["message"] == "yes please"
    assert call["thread_id"] == "desk-thread"
    assert "require_mention" not in call


def test_in_a_bound_chat_a_reply_to_a_posted_notification_still_routes():
    api = _CaptureAPI()
    bot, ctx_bot, context = _make_bot(api, bound={DM: "desk-thread"})
    target = _posted_notification(bot, ctx_bot, thread_id="desk-thread")

    _deliver(bot, _update("ship it", reply_to_message=target), context)

    [call] = api.chat_calls
    assert call["message"] == "@thr-1 ship it"
    assert call["thread_id"] == "desk-thread"
    assert "require_mention" not in call


def test_a_notification_without_a_sender_thread_is_not_a_reply_target():
    api = _CaptureAPI()
    bot, ctx_bot, context = _make_bot(api, bound={DM: "desk-thread"})
    _notify(bot, thread_id="desk-thread", message="Shall I send it?")
    target = _bot_reply(len(ctx_bot.sent), ctx_bot.texts()[-1])

    _deliver(bot, _update("yes", reply_to_message=target), context)

    assert api.chat_calls[0]["message"] == "yes"


# -- 15 + 17: the dispatch ack, its reply route, and the target's prompts ------

_DISPATCHED = {"type": "dispatched", "title": "Research", "target_thread_id": "thr-2"}


def _deliver_and_drain(bot: NymeriaTelegramBot, update: Any, context: Any) -> None:
    """Deliver a message, then let the background drain of a dispatched
    stream run to its end (the lock-holding part has returned already)."""

    async def go() -> None:
        await bot._on_message(update, context)
        await asyncio.gather(*bot._background_tasks)

    asyncio.run(go())


def test_a_reply_to_the_dispatch_ack_is_addressed_to_the_target_thread():
    api = _CaptureAPI([_DISPATCHED, {"type": "turn_started", "turn_id": "t"},
                       {"type": "response", "content": "Done."}, {"type": "done"}])
    bot, ctx_bot, context = _make_bot(api)

    _deliver_and_drain(bot, _update("@Research start the review"), context)
    assert ctx_bot.texts() == ["Sent to Research."]
    # No Stop button: the turn runs on a thread this chat does not own.
    assert ctx_bot.markups == [None]
    ack = _bot_reply(len(ctx_bot.sent), ctx_bot.texts()[-1])

    _deliver(bot, _update("and include the budget", reply_to_message=ack, message_id=2), context)

    assert api.chat_calls[1]["message"] == "@thr-2 and include the budget"
    assert api.chat_calls[1]["require_mention"] is True


def test_a_dispatched_turns_prompts_still_reach_the_chat():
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
    bot, ctx_bot, context = _make_bot(api)

    _deliver_and_drain(bot, _update("@Research start"), context)

    texts = ctx_bot.texts()
    assert texts[0] == "Sent to Research."
    assert [t for t in texts if "https://example.test/connect/p1" in t]
    assert [t for t in texts if "web_search" in t and "/hooks approve r1" in t]
    assert not [t for t in texts if "Done." in t]


class _GatedAPI(_CaptureAPI):
    """The first stream stays open after its events until released (a long
    target turn); later calls are plain."""

    def __init__(self, events: List[dict]) -> None:
        super().__init__(events)
        self.release = asyncio.Event()
        self.open_streams = 0

    async def chat_stream(self, message: str, thread_id: str, user_id: str, **kwargs: Any):
        first = not self.chat_calls
        self.chat_calls.append({"message": message, "thread_id": thread_id, **kwargs})
        if not first:
            yield {"type": "done"}
            return
        for event in self.events:
            yield event
        self.open_streams += 1
        try:
            await self.release.wait()
        finally:
            self.open_streams -= 1


def test_the_chat_is_free_while_a_dispatched_turn_runs_and_shutdown_ends_the_drain():
    api = _GatedAPI([_DISPATCHED])
    bot, ctx_bot, context = _make_bot(api)

    async def go() -> None:
        await bot._on_message(_update("@Research start"), context)
        assert ctx_bot.texts() == ["Sent to Research."]
        await asyncio.sleep(0)
        assert api.open_streams == 1  # the target's stream is still being drained
        assert len(bot._background_tasks) == 1
        # A second message is not queued behind that drain (it would hang here).
        await bot._on_message(_update("@Ops hello", message_id=2), context)
        assert len(api.chat_calls) == 2
        await bot._cancel_background_tasks()
        assert api.open_streams == 0

    asyncio.run(go())


# -- a captioned command still reaches the backend's secret refusal ------------


def test_a_captioned_command_in_an_unbound_chat_reaches_the_backend():
    """A photo captioned ``/auth set <key>`` carries a secret: the backend's
    refusal (which has the message deleted) must see it, not the router
    notice, which would leave the key standing in the chat."""
    api = _CaptureAPI()
    bot, ctx_bot, context = _make_bot(api)
    attachment = {"file_type": "image", "data_url": "data:image/png;base64,AA==",
                  "mime_type": "image/png", "file_name": "a.png"}

    async def _collect(update: Any, context: Any) -> tuple[list, list]:
        return [attachment], []

    bot._collect_attachments = _collect  # type: ignore[method-assign]

    _deliver(bot, _update(None, caption="/auth set K7Q2"), context)

    [call] = api.chat_calls
    assert call["message"] == "/auth set K7Q2"
    assert call["require_mention"] is True
    assert ctx_bot.texts() == []


def test_a_command_under_a_sentence_in_an_unbound_chat_reaches_the_backend():
    api = _CaptureAPI()
    bot, ctx_bot, context = _make_bot(api)

    _deliver(bot, _update("here is the key\n/auth set K7Q2"), context)

    [call] = api.chat_calls
    assert call["message"] == "here is the key\n/auth set K7Q2"
    assert ctx_bot.texts() == []


# -- giving a private chat its own thread back ----------------------------------
#
# A private chat that ran its own ``telegram_<chat_id>`` thread before bindings
# were required turned into a router with no way back from Telegram: /threads
# hid that thread, /switch refused it, and /unbind promised it.

OWN = f"telegram_{DM}"


class _BindingAPI(_CaptureAPI):
    """Threads the account owns, and the binding calls the bot makes."""

    def __init__(self, threads: List[dict]) -> None:
        super().__init__()
        self.threads = threads
        self.switched: List[Dict[str, Any]] = []

    async def list_threads(self, user_id: str) -> List[dict]:
        return self.threads

    async def switch_chatapp_binding(self, **kwargs: Any) -> dict:
        self.switched.append(kwargs)
        return {"thread_id": kwargs["thread_id"]}

    async def unbind_chatapp_by_chat(self, **kwargs: Any) -> dict:
        return {"unbound": True, "thread_id": OWN}


def _thread(thread_id: str, title: str, updated_at: str = "2026-01-01") -> dict:
    return {"thread_id": thread_id, "title": title, "updated_at": updated_at}


_THREADS = [
    _thread(OWN, "Project notes", "2026-01-01"),
    _thread("telegram_777", "Someone else", "2026-03-01"),
    _thread("discord_5_6", "A channel", "2026-03-01"),
    _thread("abc-research", "Research", "2026-02-01"),
]


def _run_command(handler: Any, context: Any, args: str, *, chat_id: int = DM) -> _FakeMessage:
    update = _update("/x", chat_id=chat_id)
    context.args = args.split()
    asyncio.run(handler(update, context))
    return update.message


def test_threads_offers_a_private_chat_its_own_thread_first():
    bot, ctx_bot, context = _make_bot(_BindingAPI(_THREADS))

    _run_command(bot._cmd_threads, context, "")

    [listing] = ctx_bot.texts()
    assert "1. Project notes <i>(this chat's own thread)</i>\n" in listing
    assert "2. Research\n" in listing
    assert "(current)" not in listing  # a router chat runs none of them
    assert "Someone else" not in listing and "A channel" not in listing


def test_switch_binds_a_private_chat_to_its_own_thread_and_the_next_message_runs_there():
    for query in (OWN, "1", "project notes"):
        api = _BindingAPI(_THREADS)
        bot, ctx_bot, context = _make_bot(api)

        message = _run_command(bot._cmd_switch, context, query)
        assert message.replies == [], query
        [call] = api.switched
        assert (call["platform_chat_id"], call["thread_id"]) == (str(DM), OWN)
        assert "Project notes" in ctx_bot.texts()[-1]

        _deliver(bot, _update("good morning"), context)
        [turn] = api.chat_calls
        assert turn["thread_id"] == OWN
        assert not turn.get("require_mention")


def test_switch_to_the_own_thread_works_before_the_bindings_have_loaded():
    api = _BindingAPI(_THREADS)
    bot, _, context = _make_bot(api)
    bot._bindings_loaded = False

    message = _run_command(bot._cmd_switch, context, OWN)

    assert message.replies == []
    assert len(api.switched) == 1


def test_switch_to_the_thread_already_bound_says_so():
    api = _BindingAPI(_THREADS)
    bot, _, context = _make_bot(api, bound={DM: OWN})

    message = _run_command(bot._cmd_switch, context, OWN)

    assert message.replies == ["This chat is already using Project notes."]
    assert api.switched == []


def test_another_chats_platform_thread_is_still_no_switch_target():
    for query in ("telegram_777", "Someone else", "discord_5_6"):
        api = _BindingAPI(_THREADS)
        bot, _, context = _make_bot(api)
        message = _run_command(bot._cmd_switch, context, query)
        assert message.replies[0].startswith("No switchable thread matched"), query
        assert api.switched == []


def test_the_own_threads_id_prefix_does_not_beat_a_title():
    """Any start of "telegram" is a prefix of the chat's own thread id."""
    for query in ("telegram", "tele"):
        api = _BindingAPI([*_THREADS, _thread("abc-bot", "Telegram bot work")])
        bot, _, context = _make_bot(api)
        _run_command(bot._cmd_switch, context, query)
        assert [call["thread_id"] for call in api.switched] == ["abc-bot"], query


def test_an_orphaned_thread_the_api_would_refuse_is_not_offered():
    threads = [{**_thread(OWN, "Recovered thread"), "recovered": True}, _THREADS[-1]]
    api = _BindingAPI(threads)
    bot, ctx_bot, context = _make_bot(api)

    _run_command(bot._cmd_threads, context, "")
    message = _run_command(bot._cmd_switch, context, OWN)

    assert "Recovered thread" not in ctx_bot.texts()[0]
    assert message.replies[0].startswith("No switchable thread matched")
    assert api.switched == []


def test_an_event_for_a_bound_own_thread_goes_out_once_through_the_shared_bot():
    """The thread reaches its chat both by its id and by the binding."""
    bot, ctx_bot, _ = _make_bot(bound={DM: OWN})

    assert bot._dispatch_bot_for_thread(OWN) is bot
    _notify(bot, thread_id=OWN, message="Standup at 8")

    assert ctx_bot.sent == [(DM, "Standup at 8")]


def test_a_new_user_is_told_how_to_begin():
    """A chat with no thread refuses plain messages, so neither /start nor an
    empty /threads may suggest sending one."""
    bot, ctx_bot, context = _make_bot(_BindingAPI([]))
    [start] = _run_command(bot._cmd_start, context, "").replies
    [threads] = _run_command(bot._cmd_threads, context, "").replies
    assert "/new" in start and "Send me a message" not in start
    assert "/new" in threads

    bot, _, context = _make_bot(_BindingAPI([]), bound={DM: "abc"})
    [start] = _run_command(bot._cmd_start, context, "").replies
    assert "Send me a message" in start


def test_a_group_and_a_user_owned_bot_are_not_offered_the_native_thread():
    group_threads = [_thread(f"telegram_{GROUP}", "The group"), _thread("abc", "Research")]
    bot, ctx_bot, context = _make_bot(_BindingAPI(group_threads))
    _run_command(bot._cmd_threads, context, "", chat_id=GROUP)
    assert "The group" not in ctx_bot.texts()[0]

    # ``telegram_<id>`` threads are served by the shared bot only.
    bot, ctx_bot, context = _make_bot(_BindingAPI(_THREADS))
    bot.user_telegram_bot_id = 4
    _run_command(bot._cmd_threads, context, "")
    assert "Project notes" not in ctx_bot.texts()[0]


def test_unbind_says_what_the_chat_does_next():
    """A private chat runs nothing once unbound; a group runs its own thread."""
    bot, _, context = _make_bot(_BindingAPI(_THREADS), bound={DM: OWN})
    [reply] = _run_command(bot._cmd_unbind, context, "").replies
    assert "no longer go to a thread by themselves" in reply
    assert "/threads or /new" in reply
    # And it is so: the next plain message runs nothing.
    _deliver(bot, _update("good morning"), context)
    assert bot.api.chat_calls == []

    bot, _, context = _make_bot(_BindingAPI([]), bound={GROUP: "abc"})
    [reply] = _run_command(bot._cmd_unbind, context, "", chat_id=GROUP).replies
    assert "group's own thread" in reply
