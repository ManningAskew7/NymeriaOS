"""Channel binding commands: /bind, /unbind.

A bound channel IS an existing Nymeria thread (the Discord half of the
chat-app bindings Telegram has): its messages, slash commands and autonomous
deliveries act on that thread instead of the channel's own
``discord_<guild>_<channel>`` thread, so the same conversation continues in
the app and in Discord. Admin only, because a guild channel is shared: while
it is bound only the binding's account can use it (the bot refuses everyone
else, see ``NymeriaDiscordBot.bound_channel_refusal``).

The binding itself lives in the API (``thread_platform_bindings``, provider
``discord``); the API enforces that the target is a non-platform thread the
binder owns and that a thread is bound to at most one channel. The bot keeps
a cache (``thread_id_for_channel``), updated here at once and re-read every
minute.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, List, Mapping, Optional

import discord
import httpx
from discord import app_commands
from discord.ext import commands

from ...core.command_executor_threads import _normalize_thread_id, _thread_title
from ...core.thread_classification import is_native_platform_thread
from ..discord_bot import ChannelBinding
from .autocomplete import AUTOCOMPLETE_RESOLVERS

if TYPE_CHECKING:
    from ..discord_bot import NymeriaDiscordBot

logger = logging.getLogger(__name__)

PLATFORM_THREAD_REFUSAL = (
    "That thread belongs to a chat platform (a Discord channel, Telegram "
    "chat, Twitch channel and so on), so it can't be connected here. Pick a "
    "thread you started in the app."
)


def _http_detail(error: httpx.HTTPStatusError) -> str:
    try:
        detail = error.response.json().get("detail")
    except Exception:  # noqa: BLE001
        detail = None
    return str(detail or error.response.text or error)


def match_bind_target(
    threads: List[Mapping[str, Any]], text: str
) -> tuple[Optional[Mapping[str, Any]], Optional[str]]:
    """Resolve /bind's argument to one of the caller's threads.

    An exact thread id wins (what the autocomplete sends); otherwise an exact
    title, case-insensitively, when it names exactly one thread. Returns
    ``(thread, None)`` or ``(None, error_text)``.
    """
    wanted = text.strip()
    if not wanted:
        return None, "Pick a thread from the list."
    for thread in threads:
        if _normalize_thread_id(thread) == wanted:
            return thread, None
    folded = wanted.casefold()
    titled = [t for t in threads if _thread_title(t).casefold() == folded]
    if len(titled) == 1:
        return titled[0], None
    if len(titled) > 1:
        return None, (
            f"More than one of your threads is called '{wanted}'. "
            "Pick it from the list instead."
        )
    return None, f"No thread of yours matched '{wanted}'. Pick one from the list."


async def _post_notice(interaction: discord.Interaction, text: str) -> None:
    """Tell the whole channel its routing changed (best effort)."""
    send = getattr(interaction.channel, "send", None)
    if send is None:
        return
    try:
        await send(text)
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not post the channel binding notice: %s", e)


class BindingCog(commands.Cog):
    def __init__(self, bot: NymeriaDiscordBot):
        self.bot = bot

    @app_commands.command(
        name="bind",
        description="Connect this channel to one of your threads (admin)",
    )
    @app_commands.describe(
        thread="The thread this channel should use: pick from the list or type its exact title"
    )
    async def cmd_bind(self, interaction: discord.Interaction, thread: str):
        await interaction.response.defer(ephemeral=True)
        user_id = await self.bot._resolve_or_reject_interaction(
            interaction, require_admin=True
        )
        if user_id is None or interaction.channel_id is None:
            return
        channel_id = int(interaction.channel_id)

        try:
            threads = await self.bot.api.list_threads(user_id)
        except Exception as e:  # noqa: BLE001
            logger.exception("thread list failed for /bind")
            await self.bot._send_interaction_text(interaction, f"Couldn't list your threads: {e}")
            return
        # An admin's thread list also carries "recovered" rows (orphaned
        # threads nobody owns); the API would refuse them, so they are not
        # candidates.
        match, error = match_bind_target(
            [
                t
                for t in threads or []
                if isinstance(t, Mapping) and not t.get("recovered")
            ],
            thread,
        )
        if match is None:
            await self.bot._send_interaction_text(interaction, error or "No match.")
            return
        target = _normalize_thread_id(match)
        title = _thread_title(match)
        if is_native_platform_thread(target):
            await self.bot._send_interaction_text(interaction, PLATFORM_THREAD_REFUSAL)
            return

        try:
            await self.bot.api.switch_chatapp_binding(
                provider="discord",
                platform_chat_id=str(channel_id),
                thread_id=target,
                user_id=user_id,
            )
        except httpx.HTTPStatusError as e:
            await self.bot._send_interaction_text(
                interaction, f"Couldn't connect this channel: {_http_detail(e)}"
            )
            return
        except Exception as e:  # noqa: BLE001
            logger.exception("Discord /bind failed")
            await self.bot._send_interaction_text(
                interaction, f"Couldn't connect this channel: {e}"
            )
            return

        # Route the very next message without waiting for the refresh loop.
        self.bot.set_channel_binding(channel_id, ChannelBinding(target, user_id))
        await self.bot._send_interaction_text(interaction, f"Connected to {title}.")
        notice = (
            f"This channel is now connected to **{title}**. Messages here go to "
            "that thread, the same conversation as in the app. The account "
            "that connected it can run /unbind to undo this."
        )
        await _post_notice(interaction, notice)

    @cmd_bind.autocomplete("thread")
    async def _thread_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> List[app_commands.Choice[str]]:
        """The caller's threads, minus platform threads the API would refuse."""
        choices = await AUTOCOMPLETE_RESOLVERS["threads"](self.bot, interaction, current)
        return [c for c in choices if not is_native_platform_thread(str(c.value))]

    @app_commands.command(
        name="unbind",
        description="Give this channel its own thread again (admin)",
    )
    async def cmd_unbind(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        user_id = await self.bot._resolve_or_reject_interaction(
            interaction, require_admin=True
        )
        if user_id is None or interaction.channel_id is None:
            return
        channel_id = int(interaction.channel_id)
        try:
            result = await self.bot.api.unbind_chatapp_by_chat(
                provider="discord",
                platform_chat_id=str(channel_id),
                user_id=user_id,
            )
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 403:
                message = (
                    "This channel was connected by a different Nymeria "
                    "account; only that account can disconnect it."
                )
            else:
                message = f"Couldn't disconnect this channel: {_http_detail(e)}"
            await self.bot._send_interaction_text(interaction, message)
            return
        except Exception as e:  # noqa: BLE001
            logger.exception("Discord /unbind failed")
            await self.bot._send_interaction_text(
                interaction, f"Couldn't disconnect this channel: {e}"
            )
            return

        # Clear the cache either way: an API that says "not bound" is the
        # truth, and a stale local entry would keep routing to the old thread.
        self.bot.set_channel_binding(channel_id, None)
        if not result.get("unbound"):
            await self.bot._send_interaction_text(
                interaction, "This channel isn't connected to a thread."
            )
            return
        await self.bot._send_interaction_text(interaction, "Disconnected.")
        await _post_notice(
            interaction,
            "This channel is no longer connected to a thread; it has its own "
            "Discord thread again.",
        )
