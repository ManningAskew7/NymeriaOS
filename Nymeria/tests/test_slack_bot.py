from __future__ import annotations

import asyncio
from types import SimpleNamespace

from nymeria.triggers.slack_bot import (
    NymeriaSlackBot,
    SlackCommand,
    make_platform_chat_id,
    make_platform_user_id,
    make_thread_id,
    slack_markdown,
    strip_bot_mention,
)


class FakeSlackClient:
    def __init__(self) -> None:
        self.posts: list[dict] = []

    async def chat_postMessage(self, **kwargs):
        self.posts.append(kwargs)
        return {"ok": True, "ts": f"bot.{len(self.posts)}"}


class FakeAPI:
    def __init__(self, *, resolved_user: str | None = "user-1") -> None:
        self.resolved_user = resolved_user
        self.chat_stream_calls: list[dict] = []
        self.claimed_links: list[dict] = []
        self.claimed_binds: list[dict] = []
        self.unbound: list[dict] = []
        self.stopped: list[dict] = []
        self.last_resolve: dict | None = None
        self.command_calls: list[dict] = []
        self.command_result: dict = {"success": True, "markdown": "**backend says hi**"}

    async def execute_command(
        self,
        command,
        *,
        thread_id=None,
        source="user",
        actor=None,
        surface=None,
        user_id=None,
        chat_private=None,
    ):
        self.command_calls.append(
            {
                "command": command,
                "thread_id": thread_id,
                "source": source,
                "actor": actor,
                "surface": surface,
                "user_id": user_id,
                "chat_private": chat_private,
            }
        )
        return self.command_result

    async def resolve_platform_user(self, platform: str, platform_user_id: str):
        self.last_resolve = {
            "platform": platform,
            "platform_user_id": platform_user_id,
        }
        return self.resolved_user

    async def list_chatapp_bindings(self, provider: str):
        self.last_bindings_provider = provider
        return []

    async def chat_stream(
        self,
        message,
        thread_id,
        user_id,
        attachments=None,
        force_unsupported_attachments=False,
        platform_origin=None,
    ):
        self.chat_stream_calls.append(
            {
                "message": message,
                "thread_id": thread_id,
                "user_id": user_id,
                "attachments": attachments,
                "force_unsupported_attachments": force_unsupported_attachments,
                "platform_origin": platform_origin,
            }
        )
        yield {"type": "response", "content": "hello "}
        yield {"type": "response", "content": "from Nymeria"}
        yield {"type": "done"}

    async def chat(self, *args, **kwargs):
        self.sync_chat_kwargs = kwargs
        return {"response": "fallback", "tool_call_count": 0}

    async def claim_platform_link_code(self, *, code, provider, platform_user_id):
        self.claimed_links.append(
            {
                "code": code,
                "provider": provider,
                "platform_user_id": platform_user_id,
            }
        )
        return {"user_id": "user-1"}

    async def claim_thread_bind_code(
        self,
        *,
        code,
        provider,
        platform_chat_id,
        expected_provider_user_id,
    ):
        self.claimed_binds.append(
            {
                "code": code,
                "provider": provider,
                "platform_chat_id": platform_chat_id,
                "expected_provider_user_id": expected_provider_user_id,
            }
        )
        return {"thread_id": "desktop-thread", "user_id": "user-1"}

    async def unbind_chatapp_by_chat(self, **kwargs):
        self.unbound.append(kwargs)
        return {"unbound": True, "thread_id": "desktop-thread"}

    async def stop(self, thread_id: str, user_id: str | None = None):
        self.stopped.append({"thread_id": thread_id, "user_id": user_id})
        return {"stopped": True}

    async def health(self):
        return True

    async def close(self):
        return None


def make_bot(api: FakeAPI | None = None) -> tuple[NymeriaSlackBot, FakeAPI, FakeSlackClient]:
    fake_api = api or FakeAPI()
    client = FakeSlackClient()
    bot = NymeriaSlackBot(
        fake_api,  # type: ignore[arg-type]
        bot_token="xoxb-test",
        app_token="xapp-test",
    )
    bot._app = SimpleNamespace(client=client)
    bot._bot_user_id = "UBOT"
    bot._team_id = "T1"
    return bot, fake_api, client


def test_slack_ids_are_team_scoped_and_sanitized():
    assert make_platform_user_id("T 1", "U/1") == "T-1:U-1"
    assert make_platform_chat_id("T1", "C1", "171.123") == "T1:C1:171-123"
    assert make_thread_id("T1", "D1", user_id="U1", is_dm=True) == "slack_dm_T1_U1"
    assert (
        make_thread_id("T1", "C1", thread_ts="171.123")
        == "slack_T1_C1_thread_171-123"
    )


def test_slack_command_parser_handles_link_bind_and_exact_stop():
    assert SlackCommand.parse("link abc").name == "link"
    assert SlackCommand.parse("link_abc").arg == "abc"
    assert SlackCommand.parse("<@UBOT> bind code-1", "UBOT").arg == "code-1"
    assert SlackCommand.parse("stop").name == "stop"
    assert SlackCommand.parse("stop making noise") is None


def test_slack_markdown_escapes_control_chars_and_maps_bold():
    assert slack_markdown("**bold** <bad> & ok") == "*bold* &lt;bad&gt; &amp; ok"
    assert strip_bot_mention("<@UBOT> hello", "UBOT") == "hello"


def test_dm_message_streams_to_native_slack_dm_thread():
    bot, api, client = make_bot()

    asyncio.run(
        bot.handle_slack_event(
            {
                "type": "message",
                "channel": "D1",
                "channel_type": "im",
                "user": "U1",
                "team": "T1",
                "ts": "171.100",
                "text": "hello",
            },
            source="message",
        )
    )

    assert api.last_resolve == {
        "platform": "slack",
        "platform_user_id": "T1:U1",
    }
    assert api.chat_stream_calls == [
        {
            "message": "hello",
            "thread_id": "slack_dm_T1_U1",
            "user_id": "user-1",
            "attachments": None,
            "force_unsupported_attachments": False,
            # Stamps the turn-origin registry: the fallback-consent park gate
            # must see slack turns as bot-origin on a button-less platform
            # (instant auto-swap, never a silent park).
            "platform_origin": {
                "platform": "slack",
                "channel_id": "D1",
                "message_id": "171.100",
                "kind": "message",
            },
        }
    ]
    assert client.posts == [
        {
            "channel": "D1",
            "text": "hello from Nymeria",
            "mrkdwn": True,
        }
    ]


def test_channel_app_mention_replies_in_slack_thread_and_allows_followup():
    bot, api, client = make_bot()

    async def run():
        await bot.handle_slack_event(
            {
                "type": "app_mention",
                "channel": "C1",
                "channel_type": "channel",
                "user": "U1",
                "team": "T1",
                "ts": "171.200",
                "text": "<@UBOT> hello",
            },
            source="app_mention",
        )
        await bot.handle_slack_event(
            {
                "type": "message",
                "channel": "C1",
                "channel_type": "channel",
                "user": "U1",
                "team": "T1",
                "ts": "171.201",
                "thread_ts": "171.200",
                "text": "follow up",
            },
            source="message",
        )

    asyncio.run(run())

    assert len(api.chat_stream_calls) == 2
    assert api.chat_stream_calls[0]["message"] == "[Slack <@U1> in C1]\nhello"
    assert api.chat_stream_calls[0]["thread_id"] == "slack_T1_C1_thread_171-200"
    assert api.chat_stream_calls[1]["message"] == "[Slack <@U1> in C1]\nfollow up"
    assert client.posts[0]["thread_ts"] == "171.200"
    assert client.posts[1]["thread_ts"] == "171.200"


def test_unlinked_user_gets_rejection_without_agent_call():
    bot, api, client = make_bot(FakeAPI(resolved_user=None))

    asyncio.run(
        bot.handle_slack_event(
            {
                "type": "app_mention",
                "channel": "C1",
                "channel_type": "channel",
                "user": "U1",
                "team": "T1",
                "ts": "171.300",
                "text": "<@UBOT> hello",
            },
            source="app_mention",
        )
    )

    assert api.chat_stream_calls == []
    assert "isn't linked to this assistant" in client.posts[0]["text"]
    assert "T1:U1" in client.posts[0]["text"]


def test_resolver_failure_gets_infra_copy_not_link_instructions():
    # Backlog #108: a backend auth failure (expired service token) must render
    # infrastructure copy, never account-link instructions.
    import httpx

    class _AuthDownAPI(FakeAPI):
        async def resolve_platform_user(self, platform: str, platform_user_id: str):
            request = httpx.Request("GET", "http://api.test/platform/resolve")
            response = httpx.Response(401, request=request)
            raise httpx.HTTPStatusError("401", request=request, response=response)

    bot, api, client = make_bot(_AuthDownAPI())

    asyncio.run(
        bot.handle_slack_event(
            {
                "type": "app_mention",
                "channel": "C1",
                "channel_type": "channel",
                "user": "U1",
                "team": "T1",
                "ts": "171.300",
                "text": "<@UBOT> hello",
            },
            source="app_mention",
        )
    )

    assert api.chat_stream_calls == []
    text = client.posts[0]["text"]
    assert "isn't linked" not in text
    assert "service token" in text


def test_link_and_bind_commands_claim_codes():
    bot, api, client = make_bot()

    async def run():
        await bot.handle_slack_event(
            {
                "type": "message",
                "channel": "D1",
                "channel_type": "im",
                "user": "U1",
                "team": "T1",
                "ts": "171.400",
                "text": "link abc123",
            },
            source="message",
        )
        await bot.handle_slack_event(
            {
                "type": "app_mention",
                "channel": "C1",
                "channel_type": "channel",
                "user": "U1",
                "team": "T1",
                "ts": "171.401",
                "text": "<@UBOT> bind bind123",
            },
            source="app_mention",
        )

    asyncio.run(run())

    assert api.claimed_links == [
        {
            "code": "abc123",
            "provider": "slack",
            "platform_user_id": "T1:U1",
        }
    ]
    assert api.claimed_binds == [
        {
            "code": "bind123",
            "provider": "slack",
            "platform_chat_id": "T1:C1:171-401",
            "expected_provider_user_id": "T1:U1",
        }
    ]
    assert "Linked this Slack account" in client.posts[0]["text"]
    assert "Bound this Slack conversation" in client.posts[1]["text"]


def _dm_event(text: str, *, ts: str = "171.500") -> dict:
    return {
        "type": "message",
        "channel": "D1",
        "channel_type": "im",
        "user": "U1",
        "team": "T1",
        "ts": ts,
        "text": text,
    }


def test_dm_slash_command_is_forwarded_to_backend():
    bot, api, client = make_bot()

    asyncio.run(bot.handle_slack_event(_dm_event("/status"), source="message"))

    assert api.command_calls == [
        {
            "command": "/status",
            "thread_id": "slack_dm_T1_U1",
            "source": "user",
            "actor": "user",
            "surface": "slack",
            "user_id": "user-1",
            "chat_private": True,
        }
    ]
    # The command was handled by the backend registry, not the agent.
    assert api.chat_stream_calls == []
    # Result markdown is rendered through the normal Slack send path (mrkdwn).
    assert client.posts == [{"channel": "D1", "text": "*backend says hi*", "mrkdwn": True}]


def test_channel_slash_command_forwards_clean_text_without_platform_prefix():
    bot, api, client = make_bot()

    asyncio.run(
        bot.handle_slack_event(
            {
                "type": "app_mention",
                "channel": "C1",
                "channel_type": "channel",
                "user": "U1",
                "team": "T1",
                "ts": "171.600",
                "text": "<@UBOT> /todos list",
            },
            source="app_mention",
        )
    )

    assert len(api.command_calls) == 1
    # No "[Slack ...]" chat prefix on the forwarded command.
    assert api.command_calls[0]["command"] == "/todos list"
    assert api.command_calls[0]["surface"] == "slack"
    assert api.chat_stream_calls == []


def test_the_sync_fallback_carries_the_same_origin_as_the_stream():
    """Without it the retried turn names no client (#322) and clears the
    origin the stream call had stamped."""
    bot, api, _client = make_bot()

    async def refused(*_args, **_kwargs):
        raise RuntimeError("stream refused")
        yield  # an async generator, like the real one

    api.chat_stream = refused
    asyncio.run(
        bot.handle_slack_event(
            {
                "type": "message", "channel": "D1", "channel_type": "im",
                "user": "U1", "team": "T1", "ts": "171.100", "text": "hello",
            },
            source="message",
        )
    )

    assert api.sync_chat_kwargs["platform_origin"] == {
        "platform": "slack", "channel_id": "D1", "message_id": "171.100", "kind": "message",
    }


def test_chat_stream_kind_slash_command_falls_through_to_chat():
    bot, api, client = make_bot()
    api.command_result = {
        "success": False,
        "markdown": "**Error:** `/skill` is handled outside the command service.",
        "data": {"execution_kind": "chat_stream"},
    }

    asyncio.run(bot.handle_slack_event(_dm_event("/skill research"), source="message"))

    # The refusal marker re-routes the raw text into the normal chat path.
    assert len(api.command_calls) == 1
    assert len(api.chat_stream_calls) == 1
    assert api.chat_stream_calls[0]["message"] == "/skill research"
    assert client.posts[-1]["text"] == "hello from Nymeria"


def test_bang_prefix_is_normalized_to_slash_for_slack():
    # Slack's client swallows leading-"/" messages as Slack-native slash
    # commands, so "!" is the reachable DM prefix; it forwards as "/".
    bot, api, client = make_bot()

    asyncio.run(bot.handle_slack_event(_dm_event("!todos list"), source="message"))

    assert len(api.command_calls) == 1
    assert api.command_calls[0]["command"] == "/todos list"
    assert api.chat_stream_calls == []


def test_bang_without_command_word_is_ordinary_chat():
    bot, api, client = make_bot()

    asyncio.run(bot.handle_slack_event(_dm_event("!! nice work"), source="message"))

    assert api.command_calls == []
    assert len(api.chat_stream_calls) == 1
    assert api.chat_stream_calls[0]["message"] == "!! nice work"


def test_local_stop_command_still_wins_over_passthrough():
    bot, api, client = make_bot()

    asyncio.run(bot.handle_slack_event(_dm_event("/stop"), source="message"))

    assert api.stopped == [{"thread_id": "slack_dm_T1_U1", "user_id": "user-1"}]
    assert api.command_calls == []


def test_unlinked_user_slash_command_is_rejected_without_backend_call():
    bot, api, client = make_bot(FakeAPI(resolved_user=None))

    asyncio.run(bot.handle_slack_event(_dm_event("/status"), source="message"))

    assert api.command_calls == []
    assert api.chat_stream_calls == []
    assert "isn't linked to this assistant" in client.posts[0]["text"]


def test_bang_chat_stream_command_falls_through_normalized():
    # "!skill x" must reach the chat route as "/skill x": the route detects
    # chat_stream commands by first token, and "!" is Slack-only spelling.
    bot, api, client = make_bot()
    api.command_result = {
        "success": False,
        "markdown": "**Error:** `/skill` is handled outside the command service.",
        "data": {"execution_kind": "chat_stream"},
    }

    asyncio.run(bot.handle_slack_event(_dm_event("!skill research"), source="message"))

    assert len(api.chat_stream_calls) == 1
    assert api.chat_stream_calls[0]["message"] == "/skill research"


def test_channel_chat_stream_command_falls_through_without_context_prefix():
    # The "[Slack <@U> in C]" prefix would hide the command token
    # mid-string, so a fell-through command must not carry it.
    bot, api, client = make_bot()
    api.command_result = {
        "success": False,
        "markdown": "**Error:** `/skill` is handled outside the command service.",
        "data": {"execution_kind": "chat_stream"},
    }

    asyncio.run(
        bot.handle_slack_event(
            {
                "type": "app_mention",
                "channel": "C1",
                "channel_type": "channel",
                "user": "U1",
                "team": "T1",
                "ts": "171.600",
                "text": "<@UBOT> /skill research",
            },
            source="app_mention",
        )
    )

    assert len(api.chat_stream_calls) == 1
    assert api.chat_stream_calls[0]["message"] == "/skill research"


def test_slack_command_results_rewrite_help_mentions_to_bang():
    # Slack swallows leading-"/" messages, so "Use `/help`." is untypeable
    # advice there; the send wrapper rewrites it to the reachable prefix.
    bot, api, client = make_bot()
    api.command_result = {
        "success": False,
        "markdown": "**Error:** Unknown command `/provder`. Did you mean `/provider`? Use `/help`.",
        "data": None,
    }

    asyncio.run(bot.handle_slack_event(_dm_event("!provder list"), source="message"))

    assert "`!help`" in client.posts[-1]["text"]
    assert "`/help`" not in client.posts[-1]["text"]
    # The rewrite covers EVERY backticked command reference, not just /help:
    # the did-you-mean suggestion must also be typeable on Slack.
    assert "`!provider`" in client.posts[-1]["text"]


def test_slack_command_result_rewrite_covers_usage_and_spares_paths():
    bot, api, client = make_bot()
    api.command_result = {
        "success": False,
        "markdown": (
            "[Error]: Usage: `/provider [setup|list]`. See `/help provider`. "
            "Log at `/opt/nymeria/api.log`."
        ),
        "data": None,
    }

    asyncio.run(bot.handle_slack_event(_dm_event("!provider bogus"), source="message"))

    text = client.posts[-1]["text"]
    assert "`!provider [setup|list]`" in text
    assert "`!help provider`" in text
    # Backticked file paths keep their slash: the first segment continues
    # with "/" rather than ending at whitespace or the closing backtick.
    assert "`/opt/nymeria/api.log`" in text


def test_slack_markdown_leaves_a_link_exactly_as_written():
    """A one-time credential link is random url-safe text: `__` and `~~`
    inside it are part of the address, not emphasis."""
    link = "https://nymeria.example/connect/credentials/a__b__c#tok~~en~~x__y__z"

    rendered = slack_markdown(f"__Open__ this: {link} then **reply**")

    assert rendered == f"*Open* this: {link} then *reply*"


# -- Mid-turn text segments (harness report #2) ------------------------------
#
# A turn's text between tool calls must reach Slack as its own message, in
# order, the moment the next tool call starts (Telegram's discipline), never
# glued onto the next segment at `done` or posted after the tool marker it
# preceded. Skipped edge, named: the sync fallback (final text only) is a
# separate deferred item, not this handler's contract.


def _tool_call(name: str, call_id: str, args: dict | None = None) -> dict:
    return {"type": "tool_call", "name": name, "id": call_id, "args": args or {}}


def _tool_result(call_id: str, result: str = "ok") -> dict:
    return {"type": "tool_result", "id": call_id, "result": result}


def _script_stream(api: FakeAPI, client: FakeSlackClient, events: list[dict]):
    """Serve *events* as the turn's SSE stream.

    Returns a list that receives, after each event is consumed, the texts
    Slack has received so far, so a test can see what the user had in hand
    while the turn was still running.
    """
    seen_after: list[list[str]] = []

    async def chat_stream(message, thread_id, user_id, **kwargs):
        for event in events:
            yield event
            seen_after.append([post["text"] for post in client.posts])

    api.chat_stream = chat_stream  # type: ignore[method-assign]
    return seen_after


def _run_dm_turn(bot: NymeriaSlackBot) -> None:
    asyncio.run(bot.handle_slack_event(_dm_event("what's on today?"), source="message"))


def test_mid_turn_segment_posts_when_tool_starts_tools_hidden():
    bot, api, client = make_bot()
    seen_after = _script_stream(
        api,
        client,
        [
            {"type": "response", "content": "Checking your calendar."},
            _tool_call("calendar_list", "c1"),
            _tool_result("c1", "3 events"),
            {"type": "response", "content": "You have 3 events today."},
            {"type": "done"},
        ],
    )

    _run_dm_turn(bot)

    assert [post["text"] for post in client.posts] == [
        "Checking your calendar.",
        "You have 3 events today.\n\n_Tool calls: 1_",
    ]
    # The preamble was already in the user's hands while the tool ran.
    assert seen_after[1] == ["Checking your calendar."]


def test_mid_turn_segment_precedes_its_tool_marker_tools_shown():
    bot, api, client = make_bot()
    bot.show_tool_events = True
    seen_after = _script_stream(
        api,
        client,
        [
            {"type": "response", "content": "Checking your calendar."},
            _tool_call("calendar_list", "c1", {"day": "today"}),
            _tool_result("c1", "3 events"),
            {"type": "response", "content": "You have 3 events today."},
            {"type": "done"},
        ],
    )

    _run_dm_turn(bot)

    texts = [post["text"] for post in client.posts]
    assert len(texts) == 4, texts
    assert texts[0] == "Checking your calendar."
    assert texts[1].startswith("*Tool:* `calendar_list`")
    assert '"day": "today"' in texts[1]
    assert texts[2].startswith("*Result:*") and "3 events" in texts[2]
    assert texts[3] == "You have 3 events today.\n\n_Tool calls: 1_"
    assert seen_after[1] == texts[:2]


def test_tool_call_with_nothing_buffered_posts_no_text_message():
    # Parallel calls (second call finds the buffer empty) and a
    # whitespace-only segment must not become empty Slack posts; and a turn
    # that ends on a tool call sends no footer-only message, because its text
    # already went out when the tool started (Telegram parity).
    bot, api, client = make_bot()
    _script_stream(
        api,
        client,
        [
            {"type": "response", "content": "Let me look."},
            _tool_call("search", "c1"),
            _tool_call("fetch", "c2"),
            _tool_result("c1"),
            _tool_result("c2"),
            {"type": "response", "content": "\n\n"},
            _tool_call("memory_add", "c3"),
            _tool_result("c3"),
            {"type": "done"},
        ],
    )

    _run_dm_turn(bot)

    assert [post["text"] for post in client.posts] == ["Let me look."]


def test_single_segment_turn_is_one_message_with_footer():
    bot, api, client = make_bot()
    _script_stream(
        api,
        client,
        [
            _tool_call("calendar_list", "c1"),
            _tool_result("c1"),
            {"type": "response", "content": "All "},
            {"type": "response", "content": "done."},
            {"type": "done"},
        ],
    )

    _run_dm_turn(bot)

    assert [post["text"] for post in client.posts] == ["All done.\n\n_Tool calls: 1_"]


def test_oversized_mid_turn_segment_still_splits_at_slack_limit(monkeypatch):
    from nymeria.triggers import slack_bot as slack_module

    waits: list[float] = []

    async def no_wait(delay, *args, **kwargs):
        waits.append(delay)

    monkeypatch.setattr(slack_module.asyncio, "sleep", no_wait)
    bot, api, client = make_bot()
    # Enough ~800-char paragraphs that the limit flush fires mid-segment
    # (sending more than one message's worth) and one paragraph is still
    # buffered when the tool call starts.
    body = "word " * 160
    count = slack_module.SLACK_TEXT_LIMIT // len(body) + 2
    paragraphs = [f"Paragraph {i} " + body for i in range(count)]
    seen_after = _script_stream(
        api,
        client,
        [
            *({"type": "response", "content": p.strip() + "\n\n"} for p in paragraphs),
            _tool_call("search", "c1"),
            _tool_result("c1"),
            {"type": "response", "content": "Second segment."},
            {"type": "done"},
        ],
    )

    _run_dm_turn(bot)

    texts = [post["text"] for post in client.posts]
    tool_index = len(paragraphs)  # one response event per paragraph
    before_tool = seen_after[tool_index]
    assert all(len(text) <= slack_module.SLACK_TEXT_LIMIT for text in texts)
    # The whole first segment went out (split across messages) before the
    # tool ran, and none of it is glued onto the second segment.
    assert len(before_tool) >= 2
    assert " ".join(" ".join(before_tool).split()) == " ".join(
        " ".join(p.strip() for p in paragraphs).split()
    )
    assert texts[len(before_tool):] == ["Second segment.\n\n_Tool calls: 1_"]


def test_a_failed_mid_turn_send_keeps_the_segment_and_never_reruns_the_turn():
    # A segment whose send fails when the tool starts must not abort the
    # stream: the stream-error fallback would re-POST and run the whole turn
    # again (backlog #536). The segment goes out with the next one instead.
    bot, api, client = make_bot()
    _script_stream(
        api,
        client,
        [
            {"type": "response", "content": "Checking your calendar."},
            _tool_call("calendar_list", "c1"),
            _tool_result("c1", "3 events"),
            {"type": "response", "content": "You have 3 events today."},
            {"type": "done"},
        ],
    )
    reruns: list[tuple] = []

    async def chat(*args, **kwargs):
        reruns.append(args)
        return {"response": "fallback", "tool_call_count": 0}

    api.chat = chat  # type: ignore[method-assign]
    real_send = bot._send_text
    failed: list[str] = []

    async def flaky_send(target, content):
        if not failed:
            failed.append(content)
            raise RuntimeError("platform 503")
        await real_send(target, content)

    bot._send_text = flaky_send  # type: ignore[method-assign]
    _run_dm_turn(bot)

    assert failed == ["Checking your calendar."]
    assert [post["text"] for post in client.posts] == [
        "Checking your calendar.\n\nYou have 3 events today.\n\n_Tool calls: 1_",
    ]
    assert reruns == []
