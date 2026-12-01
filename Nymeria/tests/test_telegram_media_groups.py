"""Telegram albums run as ONE turn.

Telegram delivers a multi-photo (or multi-file) message as one update per
item, tied together only by a shared ``media_group_id``, with the caption on
one of them. Before the fix (2026-11-24, pass note ``shipped/06``) the bot
ran each update as its own turn: the agent answered the first photo, then got
the second photo alone as a new prompt, and so on.

These tests drive the real ``_on_message`` and the real attachment collection
against a fake Telegram bot object, with ``_stream_to_chat`` replaced by a
recorder, so what they assert is what the backend would have been sent.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from telegram import Update
from telegram.ext import ApplicationBuilder

from nymeria.triggers import attachment_helpers
from nymeria.triggers import telegram_bot as telegram_bot_module
from nymeria.triggers.body_limit import CHAT_BODY_LIMIT_BYTES
from nymeria.triggers.telegram_bot import NymeriaTelegramBot, _PendingMediaGroup

BOT_ID = 999


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeContextBot:
    """``context.bot``: serves file bytes by file id, records what it sends."""

    id = BOT_ID

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.reactions: list[int] = []
        self.broken_files: set[str] = set()
        self.downloads: list[str] = []

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        self.sent.append(text)
        return SimpleNamespace(message_id=len(self.sent))

    async def send_chat_action(self, chat_id: int, action: str) -> None:
        return None

    async def set_message_reaction(
        self, chat_id: int, message_id: int, reaction: str, **kwargs: Any
    ) -> None:
        self.reactions.append(message_id)

    async def get_file(self, file_id: str) -> Any:
        if file_id in self.broken_files:
            raise RuntimeError("file is temporarily unavailable")
        self.downloads.append(file_id)
        # The file's content IS its id, so a test reads back which photo
        # landed where.
        data = file_id.encode()

        class _File:
            async def download_as_bytearray(self) -> bytearray:
                return bytearray(data)

        return _File()


class _FakeMessage:
    def __init__(
        self,
        message_id: int,
        *,
        chat_id: int = 1,
        text: Optional[str] = None,
        caption: Optional[str] = None,
        photo_id: Optional[str] = None,
        document: Any = None,
        voice: Any = None,
        audio: Any = None,
        media_group_id: Optional[str] = None,
        reply_to_bot: bool = False,
    ) -> None:
        self.message_id = message_id
        self.chat_id = chat_id
        self.chat = SimpleNamespace(id=chat_id)
        self.text = text
        self.caption = caption
        # Telegram's PhotoSize list, small to large; the bot takes the last.
        self.photo = (
            [
                SimpleNamespace(file_id=f"{photo_id}-thumb", file_size=1),
                SimpleNamespace(file_id=photo_id, file_size=len(photo_id)),
            ]
            if photo_id
            else []
        )
        self.document = document
        self.voice = voice
        self.audio = audio
        self.media_group_id = media_group_id
        self.reply_to_message = (
            SimpleNamespace(message_id=1, text="Earlier answer.", from_user=SimpleNamespace(id=BOT_ID))
            if reply_to_bot
            else None
        )
        self.replies: list[str] = []

    async def reply_text(self, text: str, **kwargs: Any) -> None:
        self.replies.append(text)


def _update(message: _FakeMessage, *, chat_type: str = "private", user_id: int = 42) -> Any:
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id, first_name="Tester"),
        effective_chat=SimpleNamespace(id=message.chat_id, type=chat_type),
        message=message,
        callback_query=None,
    )


def _photo(message_id: int, group: Optional[str] = "album-1", **kwargs: Any) -> Any:
    return _update(
        _FakeMessage(
            message_id, photo_id=f"photo-{message_id}", media_group_id=group, **kwargs
        )
    )


_UNSET: Any = object()


def _pdf(
    message_id: int, group: str, size: int, *, declared: Any = _UNSET, **kwargs: Any
) -> Any:
    """A PDF of ``size`` bytes. ``declared`` is the size Telegram reports for
    it, which defaults to the truth and may be ``None`` (not reported)."""
    document = SimpleNamespace(
        file_id=f"{message_id}:" + "x" * (size - len(f"{message_id}:")),
        file_size=size if declared is _UNSET else declared,
        mime_type="application/pdf",
        file_name=f"doc-{message_id}.pdf",
    )
    return _update(
        _FakeMessage(message_id, document=document, media_group_id=group, **kwargs)
    )


def _audio(message_id: int, group: Optional[str] = None, **kwargs: Any) -> Any:
    audio = SimpleNamespace(
        file_id=f"song-{message_id}",
        file_size=10,
        mime_type="audio/mpeg",
        file_name=f"song-{message_id}.mp3",
    )
    return _update(_FakeMessage(message_id, audio=audio, media_group_id=group, **kwargs))


class _FakeAPI:
    """The one backend call these paths make: speech to text. The
    "transcript" names the file, so a test sees which audio was heard."""

    async def transcribe_audio(
        self, raw: bytes, *, filename: str, content_type: str, user_id: str
    ) -> str:
        return f"heard {raw.decode()}"


class _Turns:
    """Stand-in for ``_stream_to_chat``: records each turn's arguments.

    ``hold`` names prompts whose turn parks until released, for the tests
    about ordering against other messages.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.hold: dict[str, asyncio.Event] = {}
        self.fail: set[str] = set()

    async def __call__(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)
        message = kwargs["message"]
        if message in self.fail:
            raise RuntimeError(f"turn failed: {message}")
        if message in self.hold:
            await self.hold[message].wait()

    @property
    def prompts(self) -> list[str]:
        return [call["message"] for call in self.calls]


def _files(call: dict[str, Any]) -> list[str]:
    """Each attachment's content, decoded: the file ids, in delivery order."""
    out = []
    for att in call.get("attachments") or []:
        out.append(base64.b64decode(att["data_url"].split(",", 1)[1]).decode())
    return out


def _make_bot(*, linked: bool = True) -> tuple[NymeriaTelegramBot, _Turns]:
    bot = NymeriaTelegramBot(api=_FakeAPI(), bot_token="test-token")  # type: ignore[arg-type]
    # Bound private chats: an UNBOUND one is a router whose every message
    # must lead with @thread (``test_telegram_router_dm.py``); these tests
    # are about the ordinary turn flow.
    bot._bindings.update({1: "thread-chat-1", 2: "thread-chat-2"})

    async def resolve_user_id(telegram_user_id: int) -> Optional[str]:
        return "user-1" if linked else None

    bot.resolve_user_id = resolve_user_id  # type: ignore[method-assign]
    turns = _Turns()
    bot._stream_to_chat = turns  # type: ignore[method-assign]
    return bot, turns


@pytest.fixture(autouse=True)
def _fast_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the album wait short. Parts sent together in a test join their
    group synchronously, so these tests do not depend on the value."""
    monkeypatch.setattr(telegram_bot_module, "MEDIA_GROUP_SETTLE_SECONDS", 0.02)
    monkeypatch.setattr(telegram_bot_module, "MEDIA_GROUP_MAX_WAIT_SECONDS", 1.0)


async def _yield(rounds: int = 25) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


async def _send(bot: NymeriaTelegramBot, ctx: Any, *updates: Any) -> list[asyncio.Task]:
    """Deliver updates the way the bot receives them: one task per update."""
    tasks = [asyncio.create_task(bot._on_message(u, ctx)) for u in updates]
    await _yield()
    return tasks


def _ctx() -> Any:
    return SimpleNamespace(bot=_FakeContextBot(), args=[])


# ---------------------------------------------------------------------------
# One album, one turn
# ---------------------------------------------------------------------------


def test_album_with_caption_runs_one_turn_carrying_every_photo():
    async def scenario() -> None:
        bot, turns = _make_bot()
        ctx = _ctx()
        tasks = await _send(
            bot,
            ctx,
            _photo(10, caption="compare these"),
            _photo(11),
            _photo(12),
        )
        await asyncio.gather(*tasks)

        assert turns.prompts == ["compare these"]
        assert _files(turns.calls[0]) == ["photo-10", "photo-11", "photo-12"]
        assert ctx.bot.sent == []

    asyncio.run(scenario())


def test_album_parts_arriving_out_of_order_are_delivered_in_album_order():
    async def scenario() -> None:
        bot, turns = _make_bot()
        tasks = await _send(
            bot, _ctx(), _photo(12), _photo(10, caption="in order please"), _photo(11)
        )
        await asyncio.gather(*tasks)

        assert turns.prompts == ["in order please"]
        assert _files(turns.calls[0]) == ["photo-10", "photo-11", "photo-12"]

    asyncio.run(scenario())


def test_album_without_caption_gets_the_plural_placeholder():
    async def scenario() -> None:
        bot, turns = _make_bot()
        tasks = await _send(bot, _ctx(), _photo(10), _photo(11))
        await asyncio.gather(*tasks)

        assert turns.prompts == ["[attachments]"]
        assert _files(turns.calls[0]) == ["photo-10", "photo-11"]

    asyncio.run(scenario())


def test_captions_on_several_parts_are_joined_in_album_order():
    async def scenario() -> None:
        bot, turns = _make_bot()
        tasks = await _send(
            bot, _ctx(), _photo(11, caption="and the back"), _photo(10, caption="the front")
        )
        await asyncio.gather(*tasks)

        assert turns.prompts == ["the front\n\nand the back"]

    asyncio.run(scenario())


def test_full_ten_photo_album_is_not_cut_to_the_per_message_cap():
    async def scenario() -> None:
        bot, turns = _make_bot()
        ctx = _ctx()
        tasks = await _send(bot, ctx, *[_photo(100 + i) for i in range(10)])
        await asyncio.gather(*tasks)

        assert len(turns.calls) == 1
        assert _files(turns.calls[0]) == [f"photo-{100 + i}" for i in range(10)]
        assert ctx.bot.sent == []  # nothing skipped, nothing to say

    asyncio.run(scenario())


# The album budget, in the unit it is enforced in: the base64 text that goes
# on the wire. A 30-byte PDF is 68 characters of data URL, so a budget of 150
# holds two of them and not a third.
_TWO_SMALL_PDFS = 150


def _wire_size(call: dict[str, Any]) -> int:
    return sum(len(att["data_url"]) for att in call["attachments"])


def test_album_over_the_byte_budget_keeps_what_fits_and_never_fetches_the_rest(monkeypatch):
    monkeypatch.setattr(telegram_bot_module, "MEDIA_GROUP_MAX_ENCODED_BYTES", _TWO_SMALL_PDFS)

    async def scenario() -> None:
        bot, turns = _make_bot()
        ctx = _ctx()
        updates = [_pdf(20 + i, "docs", size=30) for i in range(4)]
        tasks = await _send(bot, ctx, *updates)
        await asyncio.gather(*tasks)

        assert len(turns.calls) == 1
        kept = turns.calls[0]["attachments"]
        assert [att["file_name"] for att in kept] == ["doc-20.pdf", "doc-21.pdf"]
        assert _wire_size(turns.calls[0]) <= _TWO_SMALL_PDFS
        # Telegram declared the sizes, so the two that cannot fit were
        # skipped without being downloaded.
        assert ctx.bot.downloads == [u.message.document.file_id for u in updates[:2]]
        assert len(ctx.bot.sent) == 1
        assert ctx.bot.sent[0].startswith("Skipped 2 file(s)")

    asyncio.run(scenario())


def test_the_byte_budget_holds_when_telegram_declares_no_sizes(monkeypatch):
    monkeypatch.setattr(telegram_bot_module, "MEDIA_GROUP_MAX_ENCODED_BYTES", _TWO_SMALL_PDFS)

    async def scenario() -> None:
        bot, turns = _make_bot()
        ctx = _ctx()
        tasks = await _send(
            bot, ctx, *[_pdf(20 + i, "docs", size=30, declared=None) for i in range(4)]
        )
        await asyncio.gather(*tasks)

        kept = turns.calls[0]["attachments"]
        assert [att["file_name"] for att in kept] == ["doc-20.pdf", "doc-21.pdf"]
        assert _wire_size(turns.calls[0]) <= _TWO_SMALL_PDFS
        assert ctx.bot.sent[0].startswith("Skipped 2 file(s)")

    asyncio.run(scenario())


def test_a_file_over_its_own_limit_is_refused_by_name_not_as_album_overflow():
    async def scenario() -> None:
        bot, turns = _make_bot()
        ctx = _ctx()
        too_big = 30 * 1024 * 1024  # documents stop at 20 MB each
        tasks = await _send(
            bot,
            ctx,
            _pdf(20, "docs", size=30),
            _pdf(21, "docs", size=30, declared=too_big),
            _pdf(22, "docs", size=30),
        )
        await asyncio.gather(*tasks)

        kept = turns.calls[0]["attachments"]
        assert [att["file_name"] for att in kept] == ["doc-20.pdf", "doc-22.pdf"]
        assert len(ctx.bot.sent) == 1
        assert "doc-21.pdf is too large" in ctx.bot.sent[0]

    asyncio.run(scenario())


def test_an_unsupported_file_is_refused_as_unsupported_not_as_album_overflow(monkeypatch):
    monkeypatch.setattr(telegram_bot_module, "MEDIA_GROUP_MAX_ENCODED_BYTES", _TWO_SMALL_PDFS)

    async def scenario() -> None:
        bot, turns = _make_bot()
        ctx = _ctx()
        # Big enough that it could not fit the budget either; "send the rest
        # separately" would be wrong advice for a type that can never be sent.
        archive = SimpleNamespace(
            file_id="z" * 400, file_size=400, mime_type="application/zip", file_name="logs.zip"
        )
        tasks = await _send(
            bot,
            ctx,
            _pdf(20, "docs", size=30),
            _update(_FakeMessage(21, document=archive, media_group_id="docs")),
        )
        await asyncio.gather(*tasks)

        kept = turns.calls[0]["attachments"]
        assert [att["file_name"] for att in kept] == ["doc-20.pdf"]
        assert len(ctx.bot.sent) == 1
        assert "Unsupported file type" in ctx.bot.sent[0]
        assert "logs.zip" in ctx.bot.sent[0]

    asyncio.run(scenario())


def test_a_full_album_fits_the_request_the_api_accepts():
    """The budget exists because the API refuses a ``/chat`` body over its
    cap: an album filled to the budget must still be an acceptable request,
    and the budget must not refuse a file that could be sent on its own."""
    budget = telegram_bot_module.MEDIA_GROUP_MAX_ENCODED_BYTES
    # Everything in the request EXCEPT the files' contents, at its largest:
    # Telegram's longest text and a full ten-item album's metadata.
    everything_else = json.dumps(
        {
            "message": "c" * 4096,
            "thread_id": "telegram_123456789",
            "user_id": "user-1",
            "attachments": [
                {
                    "file_type": "document",
                    "data_url": "",
                    "mime_type": "application/pdf",
                    "file_name": "f" * 255,
                }
                for _ in range(10)
            ],
            "force_unsupported_attachments": True,
            "platform_origin": {
                "platform": "telegram",
                "channel_id": "123456789",
                "message_id": "1",
                "kind": "message",
            },
        }
    ).encode()
    assert len(everything_else) + budget < CHAT_BODY_LIMIT_BYTES

    largest_single, err = attachment_helpers.build_attachment(
        b"x" * attachment_helpers.MAX_DOC_BYTES, "application/pdf", "big.pdf"
    )
    assert err is None and largest_single is not None
    assert len(largest_single["data_url"]) <= budget


# ---------------------------------------------------------------------------
# Text, captions and voice compose the same for one message as for an album
# ---------------------------------------------------------------------------


def test_voice_note_becomes_the_prompt_and_asks_for_a_spoken_reply():
    async def scenario() -> None:
        bot, turns = _make_bot()
        voice = SimpleNamespace(file_id="voice-5", file_size=10, mime_type="audio/ogg")
        tasks = await _send(bot, _ctx(), _update(_FakeMessage(5, voice=voice)))
        await asyncio.gather(*tasks)

        assert turns.prompts == ["heard voice-5"]
        assert turns.calls[0]["voice_reply"] is True
        assert turns.calls[0]["attachments"] is None

    asyncio.run(scenario())


def test_captioned_audio_file_puts_the_caption_before_the_transcript():
    async def scenario() -> None:
        bot, turns = _make_bot()
        tasks = await _send(bot, _ctx(), _audio(6, caption="what song is this"))
        await asyncio.gather(*tasks)

        assert turns.prompts == ["what song is this\n\nheard song-6"]
        assert turns.calls[0]["voice_reply"] is True

    asyncio.run(scenario())


def test_typed_and_photo_messages_do_not_ask_for_a_spoken_reply():
    async def scenario() -> None:
        bot, turns = _make_bot()
        ctx = _ctx()
        tasks = await _send(bot, ctx, _update(_FakeMessage(1, text="hello")))
        await asyncio.gather(*tasks)
        tasks = await _send(bot, ctx, _photo(2, group=None, caption="a photo"))
        await asyncio.gather(*tasks)
        tasks = await _send(bot, ctx, _photo(3, caption="an album"), _photo(4))
        await asyncio.gather(*tasks)

        assert turns.prompts == ["hello", "a photo", "an album"]
        assert [call["voice_reply"] for call in turns.calls] == [False, False, False]

    asyncio.run(scenario())


def test_audio_album_is_one_turn_with_every_transcript_in_order():
    async def scenario() -> None:
        bot, turns = _make_bot()
        tasks = await _send(
            bot, _ctx(), _audio(8, "songs"), _audio(7, "songs", caption="these two")
        )
        await asyncio.gather(*tasks)

        assert turns.prompts == ["these two\n\nheard song-7\n\nheard song-8"]
        assert turns.calls[0]["voice_reply"] is True

    asyncio.run(scenario())


def test_photos_that_fail_to_download_cost_one_notice_and_the_rest_still_arrive():
    async def scenario() -> None:
        bot, turns = _make_bot()
        ctx = _ctx()
        ctx.bot.broken_files = {"photo-10", "photo-12"}
        tasks = await _send(
            bot, ctx, _photo(10, caption="what are these"), _photo(11), _photo(12)
        )
        await asyncio.gather(*tasks)

        assert turns.prompts == ["what are these"]
        assert _files(turns.calls[0]) == ["photo-11"]
        assert ctx.bot.sent == ["Couldn't download that photo. Try resending."]

    asyncio.run(scenario())


def test_the_turn_is_stamped_with_the_captioned_part():
    async def scenario() -> None:
        bot, turns = _make_bot()
        first, captioned = _photo(10), _photo(11, caption="look")
        tasks = await _send(bot, _ctx(), first, captioned)
        await asyncio.gather(*tasks)

        call = turns.calls[0]
        assert call["platform_origin"]["message_id"] == "11"
        assert call["invoking_message"] is captioned.message

    asyncio.run(scenario())


def test_an_unlinked_sender_gets_one_notice_for_the_whole_album():
    async def scenario() -> None:
        bot, turns = _make_bot(linked=False)
        updates = [_photo(10, caption="hi"), _photo(11), _photo(12)]
        tasks = await _send(bot, _ctx(), *updates)
        await asyncio.gather(*tasks)

        assert turns.calls == []
        assert sum(len(u.message.replies) for u in updates) == 1

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Ordering against other messages
# ---------------------------------------------------------------------------


def test_album_behind_a_running_turn_waits_then_runs_whole_and_before_later_text():
    async def scenario() -> None:
        bot, turns = _make_bot()
        ctx = _ctx()
        turns.hold["first"] = asyncio.Event()
        running = await _send(bot, ctx, _update(_FakeMessage(1, text="first")))
        album = await _send(bot, ctx, _photo(10, caption="album"), _photo(11))
        later = await _send(bot, ctx, _update(_FakeMessage(20, text="after the album")))
        assert turns.prompts == ["first"]

        turns.hold["first"].set()
        await asyncio.gather(*running, *album, *later)

        assert turns.prompts == ["first", "album", "after the album"]
        assert _files(turns.calls[1]) == ["photo-10", "photo-11"]
        # Only the part that owns the album's turn is marked "queued": the
        # other parts are not waiting on anything.
        assert ctx.bot.reactions == [10, 20]

    asyncio.run(scenario())


def test_two_albums_in_one_chat_stay_separate():
    async def scenario() -> None:
        bot, turns = _make_bot()
        tasks = await _send(
            bot,
            _ctx(),
            _photo(10, "album-a", caption="first set"),
            _photo(20, "album-b", caption="second set"),
            _photo(11, "album-a"),
            _photo(21, "album-b"),
        )
        await asyncio.gather(*tasks)

        assert turns.prompts == ["first set", "second set"]
        assert _files(turns.calls[0]) == ["photo-10", "photo-11"]
        assert _files(turns.calls[1]) == ["photo-20", "photo-21"]

    asyncio.run(scenario())


def test_the_same_group_id_in_two_chats_is_two_albums():
    async def scenario() -> None:
        bot, turns = _make_bot()
        tasks = await _send(
            bot,
            _ctx(),
            _photo(10, "same-id", chat_id=1, caption="chat one"),
            _photo(11, "same-id", chat_id=2, caption="chat two"),
        )
        await asyncio.gather(*tasks)

        assert sorted(turns.prompts) == ["chat one", "chat two"]
        assert sorted(_files(call) for call in turns.calls) == [["photo-10"], ["photo-11"]]

    asyncio.run(scenario())


def test_a_single_photo_does_not_wait_for_an_album(monkeypatch):
    # With the album wait this long, a lone photo that took the album path
    # would not have started its turn by the time the test looks.
    monkeypatch.setattr(telegram_bot_module, "MEDIA_GROUP_SETTLE_SECONDS", 60.0)
    monkeypatch.setattr(telegram_bot_module, "MEDIA_GROUP_MAX_WAIT_SECONDS", 60.0)

    async def scenario() -> None:
        bot, turns = _make_bot()
        tasks = await _send(bot, _ctx(), _photo(10, group=None, caption="just one"))
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)

        assert turns.prompts == ["just one"]
        assert _files(turns.calls[0]) == ["photo-10"]

    asyncio.run(scenario())


def test_a_part_arriving_after_the_album_ran_gets_its_own_turn():
    async def scenario() -> None:
        bot, turns = _make_bot()
        ctx = _ctx()
        tasks = await _send(bot, ctx, _photo(10, caption="album"), _photo(11))
        await asyncio.gather(*tasks)
        assert turns.prompts == ["album"]

        late = await _send(bot, ctx, _photo(12))
        await asyncio.gather(*late)

        assert turns.prompts == ["album", "[attachment]"]
        assert _files(turns.calls[1]) == ["photo-12"]

    asyncio.run(scenario())


def test_parts_arriving_while_the_album_turn_runs_form_one_follow_up_turn(monkeypatch):
    async def scenario() -> None:
        bot, turns = _make_bot()
        ctx = _ctx()
        turns.hold["album"] = asyncio.Event()
        album = await _send(bot, ctx, _photo(10, caption="album"), _photo(11))
        async with asyncio.timeout(5):
            while not turns.calls:
                await asyncio.sleep(0.01)
        assert turns.prompts == ["album"]  # running, parked

        # Two more parts of the same album turn up mid-turn: one before the
        # running turn ends, one right after. The end of the first turn must
        # not disturb the group the late parts are collecting in. The window
        # is a full second from here on, so the two late parts (nothing but
        # event-loop turns apart) are certainly inside one window.
        monkeypatch.setattr(telegram_bot_module, "MEDIA_GROUP_SETTLE_SECONDS", 1.0)
        monkeypatch.setattr(telegram_bot_module, "MEDIA_GROUP_MAX_WAIT_SECONDS", 5.0)
        late_one = await _send(bot, ctx, _photo(12))
        turns.hold["album"].set()
        await asyncio.gather(*album)
        late_two = await _send(bot, ctx, _photo(13))
        await asyncio.gather(*late_one, *late_two)

        assert turns.prompts == ["album", "[attachments]"]
        assert _files(turns.calls[1]) == ["photo-12", "photo-13"]
        assert bot._pending_media_groups == {}

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Group chats
# ---------------------------------------------------------------------------


def test_album_replying_to_the_bot_in_a_group_is_one_turn():
    async def scenario() -> None:
        bot, turns = _make_bot()
        # Whether Telegram repeats the reply on every part is not relied on:
        # once the album's first part is admitted, the rest belong to it.
        tasks = await _send(
            bot,
            _ctx(),
            _update(
                _FakeMessage(
                    10, photo_id="photo-10", media_group_id="g", caption="see", reply_to_bot=True
                ),
                chat_type="group",
            ),
            _update(
                _FakeMessage(11, photo_id="photo-11", media_group_id="g"), chat_type="group"
            ),
        )
        await asyncio.gather(*tasks)

        assert turns.prompts == ["see"]
        assert _files(turns.calls[0]) == ["photo-10", "photo-11"]

    asyncio.run(scenario())


def test_album_not_addressed_to_the_bot_in_a_group_is_ignored():
    async def scenario() -> None:
        bot, turns = _make_bot()
        tasks = await _send(
            bot,
            _ctx(),
            *[
                _update(
                    _FakeMessage(10 + i, photo_id=f"photo-{10 + i}", media_group_id="g"),
                    chat_type="group",
                )
                for i in range(3)
            ],
        )
        await asyncio.gather(*tasks)

        assert turns.calls == []
        assert bot._pending_media_groups == {}

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# The pending-group record never outlives its turn
# ---------------------------------------------------------------------------


def test_no_group_is_left_collecting_after_a_turn_or_a_failed_turn():
    async def scenario() -> None:
        bot, turns = _make_bot()
        ctx = _ctx()
        tasks = await _send(bot, ctx, _photo(10, caption="fine"), _photo(11))
        await asyncio.gather(*tasks)
        assert bot._pending_media_groups == {}

        turns.fail.add("boom")
        failing = await _send(bot, ctx, _photo(20, "album-2", caption="boom"), _photo(21, "album-2"))
        results = await asyncio.gather(*failing, return_exceptions=True)
        assert any(isinstance(r, RuntimeError) for r in results)
        assert bot._pending_media_groups == {}

        # And the chat is not left locked behind the failure.
        after = await _send(bot, ctx, _update(_FakeMessage(30, text="after")))
        await asyncio.wait_for(asyncio.gather(*after), timeout=5)
        assert turns.prompts[-1] == "after"

    asyncio.run(scenario())


def test_a_cancelled_wait_drops_the_group_so_later_parts_are_not_swallowed(monkeypatch):
    monkeypatch.setattr(telegram_bot_module, "MEDIA_GROUP_SETTLE_SECONDS", 60.0)
    monkeypatch.setattr(telegram_bot_module, "MEDIA_GROUP_MAX_WAIT_SECONDS", 60.0)

    async def scenario() -> None:
        bot, turns = _make_bot()
        ctx = _ctx()
        (owner,) = await _send(bot, ctx, _photo(10, caption="album"))
        assert len(bot._pending_media_groups) == 1
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        assert bot._pending_media_groups == {}

        # A part of the same album arriving now must still reach the agent
        # (as its own turn), not join a group nobody will run.
        monkeypatch.setattr(telegram_bot_module, "MEDIA_GROUP_SETTLE_SECONDS", 0.02)
        monkeypatch.setattr(telegram_bot_module, "MEDIA_GROUP_MAX_WAIT_SECONDS", 1.0)
        late = await _send(bot, ctx, _photo(11))
        await asyncio.wait_for(asyncio.gather(*late), timeout=5)
        assert _files(turns.calls[-1]) == ["photo-11"]

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# The settle wait itself
# ---------------------------------------------------------------------------


def _pending(*, first_arrival: float, last_arrival: float) -> _PendingMediaGroup:
    return _PendingMediaGroup([], first_arrival=first_arrival, last_arrival=last_arrival)


def test_each_new_part_restarts_the_settle_window(monkeypatch):
    monkeypatch.setattr(telegram_bot_module, "MEDIA_GROUP_SETTLE_SECONDS", 0.5)
    monkeypatch.setattr(telegram_bot_module, "MEDIA_GROUP_MAX_WAIT_SECONDS", 30.0)

    async def scenario() -> None:
        bot, _turns = _make_bot()
        start = time.monotonic()
        pending = _pending(first_arrival=start, last_arrival=start)
        waiter = asyncio.create_task(bot._settle_media_group(pending))
        # Early in the window, with 0.4 s to spare, so a busy machine cannot
        # let the first window lapse before the new part is recorded.
        await asyncio.sleep(0.1)
        pending.add(_photo(11))
        # Read independently of the record on purpose: taking the record's
        # own last_arrival would pass even if add() never moved it.
        arrived = time.monotonic()
        await waiter
        # Settled a full window (0.5 s) after the LAST arrival, not after the
        # first (which would be 0.4 s from here).
        assert time.monotonic() - arrived >= 0.45

    asyncio.run(scenario())


def test_the_settle_wait_is_capped_from_the_first_arrival(monkeypatch):
    monkeypatch.setattr(telegram_bot_module, "MEDIA_GROUP_SETTLE_SECONDS", 30.0)
    monkeypatch.setattr(telegram_bot_module, "MEDIA_GROUP_MAX_WAIT_SECONDS", 5.0)

    async def scenario() -> None:
        bot, _turns = _make_bot()
        now = time.monotonic()
        # A part just arrived, but the album has been collecting past the
        # cap (as when its first part waited out a long turn on the chat).
        pending = _pending(first_arrival=now - 6.0, last_arrival=now)
        await asyncio.wait_for(bot._settle_media_group(pending), timeout=1)

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Through a real python-telegram-bot Application
# ---------------------------------------------------------------------------


class _FakePTBBot(_FakeContextBot):
    """``_FakeContextBot`` with the extra surface an Application needs."""

    username = "nymeria_test_bot"
    defaults = None

    async def initialize(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None


def _ptb_photo_update(update_id: int, *, group: str, caption: Optional[str], bot: Any) -> Update:
    message: dict[str, Any] = {
        "message_id": update_id,
        "date": 1_700_000_000,
        "chat": {"id": 1, "type": "private"},
        "from": {"id": 42, "is_bot": False, "first_name": "Tester"},
        "media_group_id": group,
        "photo": [
            {
                "file_id": f"photo-{update_id}",
                "file_unique_id": f"unique-{update_id}",
                "width": 1280,
                "height": 960,
                "file_size": 9,
            }
        ],
    }
    if caption:
        message["caption"] = caption
    update = Update.de_json({"update_id": update_id, "message": message}, bot)
    assert update is not None
    return update


def test_real_application_delivers_an_album_as_one_turn(monkeypatch):
    """The reported bug, end to end: real ``Update`` objects, the registered
    handler and its filter, PTB's own dispatch. Each album item is its own
    update, exactly as Telegram sends them."""
    # Generous on purpose: the parts go through PTB's queue one by one, and
    # a short window could lapse between them on a busy machine.
    monkeypatch.setattr(telegram_bot_module, "MEDIA_GROUP_SETTLE_SECONDS", 0.5)

    async def scenario() -> None:
        ptb_bot = _FakePTBBot()
        app = ApplicationBuilder().bot(ptb_bot).updater(None).job_queue(None).build()
        bot, turns = _make_bot()
        bot._register_handlers(app)

        await app.initialize()
        await app.start()
        try:
            for update_id, caption in ((10, "which is better?"), (11, None), (12, None)):
                await app.update_queue.put(
                    _ptb_photo_update(update_id, group="album-777", caption=caption, bot=ptb_bot)
                )
            async with asyncio.timeout(5):
                while not turns.calls:
                    await asyncio.sleep(0.01)
        finally:
            await app.stop()
            await app.shutdown()

        assert turns.prompts == ["which is better?"]
        assert _files(turns.calls[0]) == ["photo-10", "photo-11", "photo-12"]

    asyncio.run(scenario())
