"""Discord channel <-> thread bindings (the Telegram /switch precedent).

A Discord channel can be bound to an existing user-owned thread, so the
channel IS that thread: inbound messages, slash commands, reactions and
autocomplete act on it, and autonomous events for it are delivered to the
channel. Only the binding's account may use a bound channel; admins bind
with /bind and unbind with /unbind. The B-numbers group the tests by the
behaviour they pin (routing, ownership, commands, delivery, bind, unbind,
refresh, autocomplete, sidebar, export).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Optional

import httpx

from nymeria.triggers.discord_bot import NymeriaDiscordBot
from nymeria.triggers.discord_cogs.binding import BindingCog
from nymeria.triggers.discord_cogs.chat import ChatCog
from nymeria.triggers.discord_cogs.info import InfoCog
from nymeria.triggers.discord_cogs.autocomplete import AUTOCOMPLETE_RESOLVERS

GUILD = 100000000000000001
CHANNEL = 100000000000000002
OTHER_CHANNEL = 777
NOVA = 100000000000000003  # linked to "default", the binding's account
STRANGER = 42  # linked to a different account
UNLINKED = 99

LINKS = {NOVA: "default", STRANGER: "someone-else"}

THREADS = [
    {"thread_id": "youtube_seo", "title": "YouTube SEO: @ExampleCreator"},
    {"thread_id": "ideas-1", "title": "Ideas"},
    {"thread_id": "ideas-2", "title": "IDEAS"},
    {"thread_id": "twitch_nova", "title": "Twitch mod bot: #nova"},
]


def _status_error(status: int, detail: str) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://test/admin/chatapp/bindings/switch")
    response = httpx.Response(status, json={"detail": detail}, request=request)
    return httpx.HTTPStatusError(detail, request=request, response=response)


class _FakeAPI:
    def __init__(self, *, role: str = "admin") -> None:
        self.role = role
        self.bindings: list[dict[str, Any]] = []
        self.list_fails = False
        self.switch_error: Optional[httpx.HTTPStatusError] = None
        self.unbind_error: Optional[httpx.HTTPStatusError] = None
        self.switch_calls: list[dict[str, Any]] = []
        self.unbind_calls: list[dict[str, Any]] = []
        self.command_calls: list[dict[str, Any]] = []
        self.history_calls: list[str] = []
        self.option_calls: list[dict[str, Any]] = []
        self.options: list[dict[str, Any]] = []

    async def list_chatapp_bindings(self, provider: str) -> list[dict[str, Any]]:
        assert provider == "discord"
        if self.list_fails:
            raise httpx.ConnectError("backend down")
        return list(self.bindings)

    async def switch_chatapp_binding(self, **kwargs: Any) -> dict[str, Any]:
        self.switch_calls.append(kwargs)
        if self.switch_error is not None:
            raise self.switch_error
        return {
            "binding_id": 1,
            "thread_id": kwargs["thread_id"],
            "user_id": kwargs["user_id"],
            "previous_thread_id": None,
        }

    async def unbind_chatapp_by_chat(self, **kwargs: Any) -> dict[str, Any]:
        self.unbind_calls.append(kwargs)
        if self.unbind_error is not None:
            raise self.unbind_error
        for binding in self.bindings:
            if binding["platform_chat_id"] == kwargs["platform_chat_id"]:
                self.bindings.remove(binding)
                return {"unbound": True, "thread_id": binding["thread_id"]}
        return {"unbound": False}

    async def list_threads(self, user_id: str) -> list[dict[str, Any]]:
        return [dict(t) for t in THREADS]

    async def get_me(self, *, act_as: Optional[str] = None) -> dict[str, Any]:
        return {"id": act_as, "role": self.role}

    async def execute_command(self, command: str, **kwargs: Any) -> dict[str, Any]:
        self.command_calls.append({"command": command, **kwargs})
        return {"success": True, "markdown": "ok"}

    async def get_history(self, thread_id: str, **kwargs: Any) -> dict[str, Any]:
        self.history_calls.append(thread_id)
        return {"messages": [{"role": "user", "content": "hi"}]}

    async def list_command_options(self, ref: str, **kwargs: Any) -> list[dict]:
        self.option_calls.append({"ref": ref, **kwargs})
        return list(self.options)


def _bot(api: _FakeAPI) -> NymeriaDiscordBot:
    """A bot built without __init__ (no gateway), like the sibling suites."""
    bot = NymeriaDiscordBot.__new__(NymeriaDiscordBot)
    bot.api = api
    bot.respond_mode = "all"
    bot._context_enabled = {}
    bot._connection = SimpleNamespace(user=SimpleNamespace(id=1))

    async def resolve_user_id(discord_user_id: int, *, guild_id: Optional[int]):
        return LINKS.get(discord_user_id)

    async def _collect_attachments(message):
        return [], []

    bot.resolve_user_id = resolve_user_id
    bot._collect_attachments = _collect_attachments
    bot.streamed = []

    async def _stream_to_channel(**kwargs):
        bot.streamed.append(kwargs)

    bot._stream_to_channel = _stream_to_channel
    return bot


def _bound_bot(api: Optional[_FakeAPI] = None) -> NymeriaDiscordBot:
    api = api or _FakeAPI()
    api.bindings = [
        {
            "id": 1,
            "thread_id": "youtube_seo",
            "provider": "discord",
            "platform_chat_id": str(CHANNEL),
            "user_id": "default",
            "created_at": "2026-10-20T00:00:00+00:00",
            "user_telegram_bot_id": None,
        }
    ]
    bot = _bot(api)
    asyncio.run(bot._refresh_bindings())
    return bot


class _Channel:
    def __init__(self, channel_id: int = CHANNEL):
        self.id = channel_id
        self.sent: list[str] = []

    async def send(self, content=None, **kwargs):
        self.sent.append(content)
        return SimpleNamespace(content=content, id=len(self.sent))


def _message(author: int, channel: _Channel, guild: Optional[int] = GUILD):
    return SimpleNamespace(
        id=888,
        author=SimpleNamespace(id=author, bot=False, display_name="Nova"),
        guild=SimpleNamespace(id=guild) if guild is not None else None,
        content="rewrite my last title",
        channel=channel,
        mentions=[],
    )


class _Response:
    def __init__(self, interaction: "_Interaction") -> None:
        self._interaction = interaction
        self._done = False

    def is_done(self) -> bool:
        return self._done

    async def defer(self, *, ephemeral: bool = False, **_: Any) -> None:
        self._done = True

    async def send_message(self, content=None, *, ephemeral: bool = False, **_: Any):
        self._done = True
        self._interaction.replies.append({"content": content, "ephemeral": ephemeral})


class _Followup:
    def __init__(self, interaction: "_Interaction") -> None:
        self._interaction = interaction

    async def send(self, content=None, *, ephemeral: bool = False, **_: Any):
        self._interaction.replies.append({"content": content, "ephemeral": ephemeral})
        return SimpleNamespace(content=content)


class _Interaction:
    def __init__(self, user: int = NOVA, channel_id: int = CHANNEL) -> None:
        self.user = SimpleNamespace(id=user, display_name="Nova")
        self.guild_id = GUILD
        self.channel_id = channel_id
        self.channel = _Channel(channel_id)
        self.response = _Response(self)
        self.followup = _Followup(self)
        self.replies: list[dict[str, Any]] = []

    def text(self) -> str:
        return "\n".join(str(r["content"]) for r in self.replies)

    async def delete_original_response(self) -> None:
        return None


# --- B1, B2: inbound routing --------------------------------------------------


def test_message_in_bound_channel_runs_on_the_bound_thread():
    bot = _bound_bot()
    channel = _Channel()
    asyncio.run(bot.on_message(_message(NOVA, channel)))
    assert [s["thread_id"] for s in bot.streamed] == ["youtube_seo"]
    assert [s["user_id"] for s in bot.streamed] == ["default"]
    assert channel.sent == []


def test_unbound_channel_keeps_its_native_thread():
    bot = _bound_bot()
    channel = _Channel(OTHER_CHANNEL)
    asyncio.run(bot.on_message(_message(NOVA, channel)))
    assert [s["thread_id"] for s in bot.streamed] == [f"discord_{GUILD}_{OTHER_CHANNEL}"]


def test_unbound_dm_routes_from_its_native_thread():
    """An unbound DM is a router (``test_discord_router_dm.py``): an
    ``@thread`` message leaves on the DM's own native thread id, flagged
    ``require_mention`` so the backend refuses an unresolved one."""
    bot = _bound_bot()
    channel = _Channel(OTHER_CHANNEL)
    message = _message(NOVA, channel, guild=None)
    message.content = "@Research rewrite my last title"
    asyncio.run(bot.on_message(message))
    assert [s["thread_id"] for s in bot.streamed] == [f"discord_dm_{OTHER_CHANNEL}"]
    assert [s["require_mention"] for s in bot.streamed] == [True]


# --- B3, B4: only the binding's account may use a bound channel --------------


def test_other_account_is_refused_in_a_bound_channel():
    bot = _bound_bot()
    channel = _Channel()
    asyncio.run(bot.on_message(_message(STRANGER, channel)))
    assert bot.streamed == []
    assert len(channel.sent) == 1
    assert "different Nymeria account" in channel.sent[0]


def test_other_account_is_not_refused_in_an_unbound_channel():
    bot = _bound_bot()
    channel = _Channel(OTHER_CHANNEL)
    asyncio.run(bot.on_message(_message(STRANGER, channel)))
    assert [s["user_id"] for s in bot.streamed] == ["someone-else"]


def test_unlinked_sender_in_bound_channel_gets_the_link_notice():
    bot = _bound_bot()
    channel = _Channel()
    asyncio.run(bot.on_message(_message(UNLINKED, channel)))
    assert bot.streamed == []
    assert len(channel.sent) == 1
    assert "isn't linked to this assistant" in channel.sent[0]


def test_other_account_slash_command_is_refused_ephemerally():
    api = _FakeAPI()
    bot = _bound_bot(api)
    interaction = _Interaction(user=STRANGER)
    asyncio.run(bot._send_backend_command(interaction, "model"))
    assert api.command_calls == []
    assert interaction.replies and all(r["ephemeral"] for r in interaction.replies)
    assert "different Nymeria account" in interaction.text()


def test_other_account_reaction_in_bound_channel_is_ignored(monkeypatch):
    from nymeria.config.settings import get_settings

    monkeypatch.setenv("DISCORD_REACTION_TRIGGER_ENABLED", "true")
    get_settings.cache_clear()
    try:
        bot = _bound_bot()
        channel = _Channel()

        async def _fetch_message(message_id):
            return SimpleNamespace(author=SimpleNamespace(id=1), content="hello")

        channel.fetch_message = _fetch_message
        bot.get_channel = lambda channel_id: channel
        bot.get_user = lambda user_id: None
        payload = SimpleNamespace(
            user_id=STRANGER,
            guild_id=GUILD,
            channel_id=CHANNEL,
            message_id=5,
            message_author_id=1,
            member=None,
            emoji="👍",
        )
        asyncio.run(bot.on_raw_reaction_add(payload))
        assert bot.streamed == []
        # The owner's reaction on the same message does fire, on the bound thread.
        payload.user_id = NOVA
        payload.message_id = 6
        asyncio.run(bot.on_raw_reaction_add(payload))
        assert [s["thread_id"] for s in bot.streamed] == ["youtube_seo"]
    finally:
        get_settings.cache_clear()


# --- B5: slash commands, export and autocomplete act on the bound thread ------


def test_backend_command_in_bound_channel_targets_the_bound_thread():
    api = _FakeAPI()
    bot = _bound_bot(api)
    asyncio.run(bot._send_backend_command(_Interaction(), "model"))
    assert [c["thread_id"] for c in api.command_calls] == ["youtube_seo"]


def test_ask_in_bound_channel_targets_the_bound_thread():
    bot = _bound_bot()
    cog = ChatCog(bot)
    asyncio.run(ChatCog.cmd_ask.callback(cog, _Interaction(), "hello"))
    assert [s["thread_id"] for s in bot.streamed] == ["youtube_seo"]


def test_export_in_bound_channel_reads_the_bound_thread():
    api = _FakeAPI()
    bot = _bound_bot(api)
    cog = InfoCog(bot)
    asyncio.run(InfoCog.cmd_export.callback(cog, _Interaction(), None))
    assert api.history_calls == ["youtube_seo"]


def test_export_by_other_account_in_bound_channel_is_refused():
    api = _FakeAPI()
    bot = _bound_bot(api)
    cog = InfoCog(bot)
    interaction = _Interaction(user=STRANGER)
    asyncio.run(InfoCog.cmd_export.callback(cog, interaction, None))
    assert api.history_calls == []
    assert "different Nymeria account" in interaction.text()


def test_export_by_unlinked_user_gets_link_notice_not_history():  # B14
    api = _FakeAPI()
    bot = _bot(api)
    cog = InfoCog(bot)
    interaction = _Interaction(user=UNLINKED, channel_id=OTHER_CHANNEL)
    asyncio.run(InfoCog.cmd_export.callback(cog, interaction, None))
    assert api.history_calls == []
    assert "isn't linked to this assistant" in interaction.text()


def test_autocomplete_in_bound_channel_asks_about_the_bound_thread():
    api = _FakeAPI()
    bot = _bound_bot(api)
    asyncio.run(AUTOCOMPLETE_RESOLVERS["tools"](bot, _Interaction(), ""))
    assert [c["thread_id"] for c in api.option_calls] == ["youtube_seo"]


# --- B6: autonomous delivery ---------------------------------------------------


def _delivery_bot(channels: dict[int, _Channel]) -> NymeriaDiscordBot:
    bot = _bound_bot()
    bot._autonomous_state = {}
    bot._show_tool_calls = {}
    bot.get_channel = lambda channel_id: channels.get(channel_id)

    async def _fetch_channel(channel_id: int):
        return channels.get(channel_id)

    bot.fetch_channel = _fetch_channel
    return bot


def test_event_for_bound_thread_is_delivered_to_its_channel():
    channel = _Channel()
    bot = _delivery_bot({CHANNEL: channel})
    event = {"type": "notification", "thread_id": "youtube_seo", "message": "Done"}
    asyncio.run(bot._handle_sse_event(event))
    assert channel.sent == ["Done"]


def test_event_for_unbound_non_discord_thread_is_dropped():
    channel = _Channel()
    bot = _delivery_bot({CHANNEL: channel})
    event = {"type": "notification", "thread_id": "ideas-1", "message": "Done"}
    asyncio.run(bot._handle_sse_event(event))
    assert channel.sent == []


def test_event_for_native_discord_thread_still_delivers():
    channel = _Channel(OTHER_CHANNEL)
    bot = _delivery_bot({OTHER_CHANNEL: channel})
    event = {
        "type": "notification",
        "thread_id": f"discord_{GUILD}_{OTHER_CHANNEL}",
        "message": "Done",
    }
    asyncio.run(bot._handle_sse_event(event))
    assert channel.sent == ["Done"]


# --- B7..B9: /bind --------------------------------------------------------------


def _bind(bot: NymeriaDiscordBot, thread: str, *, user: int = NOVA) -> _Interaction:
    interaction = _Interaction(user=user)
    asyncio.run(BindingCog.cmd_bind.callback(BindingCog(bot), interaction, thread))
    return interaction


def test_bind_by_non_admin_is_refused():
    api = _FakeAPI(role="user")
    bot = _bot(api)
    interaction = _bind(bot, "youtube_seo")
    assert api.switch_calls == []
    assert "Admin only" in interaction.text()
    assert bot.thread_id_for_channel(GUILD, CHANNEL) == f"discord_{GUILD}_{CHANNEL}"


def test_bind_by_admin_routes_the_channel_at_once():
    api = _FakeAPI()
    bot = _bot(api)
    interaction = _bind(bot, "youtube_seo")
    assert api.switch_calls == [
        {
            "provider": "discord",
            "platform_chat_id": str(CHANNEL),
            "thread_id": "youtube_seo",
            "user_id": "default",
        }
    ]
    # No refresh needed: the very next message lands on the bound thread.
    assert bot.thread_id_for_channel(GUILD, CHANNEL) == "youtube_seo"
    # A public notice in the channel names the thread.
    assert any("YouTube SEO: @ExampleCreator" in s for s in interaction.channel.sent)


def test_bind_accepts_an_exact_title_case_insensitively():
    api = _FakeAPI()
    bot = _bot(api)
    _bind(bot, "youtube seo: @examplecreator")
    assert [c["thread_id"] for c in api.switch_calls] == ["youtube_seo"]


def test_bind_with_ambiguous_title_does_not_bind():
    api = _FakeAPI()
    bot = _bot(api)
    interaction = _bind(bot, "ideas")
    assert api.switch_calls == []
    assert "more than one" in interaction.text().lower()


def test_bind_to_unknown_thread_does_not_bind():
    api = _FakeAPI()
    bot = _bot(api)
    interaction = _bind(bot, "not-a-thread")
    assert api.switch_calls == []
    assert "No thread" in interaction.text()
    assert bot.thread_id_for_channel(GUILD, CHANNEL) == f"discord_{GUILD}_{CHANNEL}"


def test_bind_to_platform_thread_does_not_bind():
    api = _FakeAPI()
    bot = _bot(api)
    interaction = _bind(bot, "twitch_nova")
    assert api.switch_calls == []
    assert "can't be connected" in interaction.text()


def test_bind_conflict_reports_the_backend_reason_and_keeps_routing():
    api = _FakeAPI()
    api.switch_error = _status_error(409, "That thread is already bound to another chat")
    bot = _bot(api)
    interaction = _bind(bot, "youtube_seo")
    assert "already bound to another chat" in interaction.text()
    assert bot.thread_id_for_channel(GUILD, CHANNEL) == f"discord_{GUILD}_{CHANNEL}"
    assert interaction.channel.sent == []


# --- B10: /unbind -----------------------------------------------------------------


def _unbind(bot: NymeriaDiscordBot, *, user: int = NOVA) -> _Interaction:
    interaction = _Interaction(user=user)
    asyncio.run(BindingCog.cmd_unbind.callback(BindingCog(bot), interaction))
    return interaction


def test_unbind_returns_the_channel_to_its_own_thread():
    api = _FakeAPI()
    bot = _bound_bot(api)
    _unbind(bot)
    assert api.unbind_calls == [
        {"provider": "discord", "platform_chat_id": str(CHANNEL), "user_id": "default"}
    ]
    assert bot.thread_id_for_channel(GUILD, CHANNEL) == f"discord_{GUILD}_{CHANNEL}"
    # The reverse map is cleared too: events for the old thread stop arriving.
    assert bot.channel_for_thread("youtube_seo") is None


def test_unbind_of_unbound_channel_says_so():
    api = _FakeAPI()
    bot = _bot(api)
    interaction = _unbind(bot)
    assert "isn't connected" in interaction.text()


def test_unbind_by_non_admin_is_refused():
    api = _FakeAPI(role="user")
    bot = _bound_bot(api)
    interaction = _unbind(bot)
    assert api.unbind_calls == []
    assert "Admin only" in interaction.text()
    assert bot.thread_id_for_channel(GUILD, CHANNEL) == "youtube_seo"


# --- B11: refresh ------------------------------------------------------------------


def test_refresh_picks_up_a_binding_made_elsewhere():
    api = _FakeAPI()
    bot = _bot(api)
    assert bot.thread_id_for_channel(GUILD, CHANNEL) == f"discord_{GUILD}_{CHANNEL}"
    api.bindings = [
        {"thread_id": "youtube_seo", "platform_chat_id": str(CHANNEL), "user_id": "default"}
    ]
    asyncio.run(bot._refresh_bindings())
    assert bot.thread_id_for_channel(GUILD, CHANNEL) == "youtube_seo"
    assert bot.channel_for_thread("youtube_seo") == CHANNEL


def test_failed_refresh_keeps_the_previous_cache():
    api = _FakeAPI()
    bot = _bound_bot(api)
    api.list_fails = True
    asyncio.run(bot._refresh_bindings())
    assert bot.thread_id_for_channel(GUILD, CHANNEL) == "youtube_seo"


def test_refresh_drops_a_binding_removed_elsewhere():
    api = _FakeAPI()
    bot = _bound_bot(api)
    api.bindings = []
    asyncio.run(bot._refresh_bindings())
    assert bot.thread_id_for_channel(GUILD, CHANNEL) == f"discord_{GUILD}_{CHANNEL}"
    assert bot.channel_for_thread("youtube_seo") is None


# --- B12: /bind autocomplete ------------------------------------------------------


def test_bind_autocomplete_hides_platform_threads():
    api = _FakeAPI()
    api.options = [
        {"id": "youtube_seo", "label": "YouTube SEO: @ExampleCreator"},
        {"id": "twitch_nova", "label": "Twitch mod bot: #nova"},
        {"id": f"discord_{GUILD}_{CHANNEL}", "label": "New Chat"},
    ]
    bot = _bot(api)
    cog = BindingCog(bot)
    choices = asyncio.run(cog._thread_autocomplete(_Interaction(), ""))
    assert [c.value for c in choices] == ["youtube_seo"]
    assert [c["ref"] for c in api.option_calls] == ["threads"]


# --- B13: sidebar platform -----------------------------------------------------------


def test_discord_bound_thread_shows_as_discord_in_the_sidebar():
    from nymeria.api.thread_overview import resolve_display_platform

    class _Repo:
        def lookup_thread_binding_by_thread(self, provider: str, thread_id: str):
            return provider == "discord" and thread_id == "youtube_seo"

    agent = SimpleNamespace(chat_bindings_repo=_Repo())
    assert resolve_display_platform(agent, "youtube_seo") == "discord"


def test_bound_channel_refusal_only_for_a_different_account():
    bot = _bound_bot()
    assert bot.bound_channel_refusal(CHANNEL, "default") is None
    assert bot.bound_channel_refusal(OTHER_CHANNEL, "someone-else") is None
    assert bot.bound_channel_refusal(None, "someone-else") is None
    assert "different Nymeria account" in (
        bot.bound_channel_refusal(CHANNEL, "someone-else") or ""
    )


def test_rebinding_a_thread_moves_it_off_its_old_channel():
    # The API binds a thread to at most one Discord channel; the cache keeps
    # that invariant so outbound events never go to a channel left behind.
    from nymeria.triggers.discord_bot import ChannelBinding

    bot = _bound_bot()
    bot.set_channel_binding(OTHER_CHANNEL, ChannelBinding("youtube_seo", "default"))
    assert bot.channel_for_thread("youtube_seo") == OTHER_CHANNEL
    assert bot.thread_id_for_channel(GUILD, CHANNEL) == f"discord_{GUILD}_{CHANNEL}"
    assert bot.thread_id_for_channel(GUILD, OTHER_CHANNEL) == "youtube_seo"


# --- review follow-ups: buttons, refresh race, recovered rows -------------------


class _ViewChannel:
    """A channel that keeps each sent message's view, for button tests."""

    def __init__(self, channel_id: int = CHANNEL) -> None:
        self.id = channel_id
        self.messages: list[SimpleNamespace] = []

    async def send(self, content: str = "", **kwargs: Any) -> SimpleNamespace:
        msg = SimpleNamespace(content=content, view=kwargs.get("view"), edits=[])

        async def _edit(**edit_kwargs: Any) -> None:
            msg.edits.append(edit_kwargs)

        msg.edit = _edit
        self.messages.append(msg)
        return msg


def _button_bot(api: _FakeAPI) -> tuple[NymeriaDiscordBot, _ViewChannel]:
    bot = _bound_bot(api)
    channel = _ViewChannel()
    bot._autonomous_state = {}
    bot._hook_approval_messages = {}
    bot._fallback_prompt_messages = {}
    bot.get_channel = lambda channel_id: channel if channel_id == CHANNEL else None

    async def _fetch_channel(channel_id: int):
        return channel if channel_id == CHANNEL else None

    bot.fetch_channel = _fetch_channel
    return bot, channel


def test_approval_button_in_bound_channel_refuses_another_account():
    api = _FakeAPI()
    resolved: list[tuple] = []

    async def resolve_hook_approval(record_id, approved, *, note=None, user_id=None):
        resolved.append((record_id, approved, user_id))
        return {"status": "resolved"}

    api.resolve_hook_approval = resolve_hook_approval
    bot, channel = _button_bot(api)
    asyncio.run(
        bot._handle_sse_event(
            {
                "type": "hook_approval",
                "thread_id": "youtube_seo",
                "record_id": "rec-1",
                "user_id": "default",
                "tool_name": "youtube_studio_update",
                "tool_args_preview": "{}",
                "prompt": "Approve?",
                "created_at": "2026-10-21T10:00:00+00:00",
                "expires_at": "2026-10-21T10:03:00+00:00",
            }
        )
    )
    # The bound thread's approval prompt reached the bound channel.
    view = channel.messages[0].view
    stranger = _Interaction(user=STRANGER)
    asyncio.run(view._resolve(stranger, True))
    assert resolved == []
    assert stranger.replies == [{"content": stranger.replies[0]["content"], "ephemeral": True}]
    assert "different Nymeria account" in stranger.text()
    owner = _Interaction(user=NOVA)
    asyncio.run(view._resolve(owner, True))
    assert resolved == [("rec-1", True, "default")]


def test_fallback_swap_button_in_bound_channel_refuses_another_account():
    api = _FakeAPI()
    resolved: list[tuple] = []

    async def resolve_fallback_approval(record_id, approved, **kwargs):
        resolved.append((record_id, approved, kwargs.get("user_id")))
        return {"status": "resolved"}

    api.resolve_fallback_approval = resolve_fallback_approval
    bot, channel = _button_bot(api)
    asyncio.run(
        bot._handle_sse_event(
            {
                "type": "fallback_prompt",
                "thread_id": "youtube_seo",
                "record_id": "fb-1",
                "user_id": "default",
                "kind": "transport",
                "from_provider": "anthropic",
                "from_model": "claude-opus-5-5",
                "to_provider": "anthropic",
                "to_model": "claude-opus-4-8",
                "reason": "provider_server_error",
                "http_status": 529,
                "timeout_seconds": 180,
                "hold_options": [600, 3600],
                "allow_permanent": True,
                "default_hold_seconds": 3600,
                "created_at": "2026-10-21T10:00:00+00:00",
                "expires_at": "2026-10-21T10:03:00+00:00",
            }
        )
    )
    view = channel.messages[0].view
    stranger = _Interaction(user=STRANGER)
    asyncio.run(view.swap.callback(stranger))
    assert resolved == []
    assert "different Nymeria account" in stranger.text()


def test_refresh_overtaken_by_a_local_bind_does_not_revert_it():
    from nymeria.triggers.discord_bot import ChannelBinding

    api = _FakeAPI()  # the server view predates the bind: no bindings
    bot = _bot(api)
    real_list = api.list_chatapp_bindings

    async def list_then_bind(provider: str):
        rows = await real_list(provider)
        # /bind lands while the refresh's read is in flight.
        bot.set_channel_binding(CHANNEL, ChannelBinding("youtube_seo", "default"))
        return rows

    api.list_chatapp_bindings = list_then_bind
    assert asyncio.run(bot._refresh_bindings()) is False
    assert bot.thread_id_for_channel(GUILD, CHANNEL) == "youtube_seo"


def test_first_successful_refresh_marks_the_cache_loaded():
    api = _FakeAPI()
    bot = _bot(api)
    api.list_fails = True
    assert asyncio.run(bot._refresh_bindings()) is False
    assert bot._bindings_loaded is False  # the loop keeps retrying quickly
    api.list_fails = False
    assert asyncio.run(bot._refresh_bindings()) is True
    assert bot._bindings_loaded is True


def test_bind_ignores_recovered_rows():
    api = _FakeAPI()

    async def list_threads(user_id: str):
        return [{"thread_id": "orphan-1", "title": "Recovered", "recovered": True}]

    api.list_threads = list_threads
    bot = _bot(api)
    interaction = _bind(bot, "orphan-1")
    assert api.switch_calls == []
    assert "No thread" in interaction.text()
