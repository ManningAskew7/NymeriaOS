from __future__ import annotations

import asyncio
from typing import Any

from nymeria.triggers.whatsapp_bot import (
    NymeriaWhatsAppBot,
    WhatsAppCloudClient,
    WhatsAppCommand,
    WhatsAppInboundMessage,
    extract_inbound_messages,
    make_platform_chat_id,
    make_platform_user_id,
    make_thread_id,
)


class FakeWhatsAppCloud:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send_text(self, to: str, body: str, *, preview_url: bool = False) -> dict:
        self.sent.append((to, body))
        return {"ok": True}


class FakeNymeriaAPI:
    def __init__(self) -> None:
        self.resolved: dict[tuple[str, str], str | None] = {}
        self.bindings: list[dict[str, Any]] = []
        self.platform_claims: list[dict[str, str]] = []
        self.thread_claims: list[dict[str, str]] = []
        self.unbinds: list[dict[str, str | None]] = []
        self.stop_calls: list[tuple[str, str | None]] = []
        self.chat_stream_calls: list[tuple[str, str, str]] = []
        self.chat_calls: list[tuple[str, str, str]] = []
        self.command_calls: list[dict[str, Any]] = []
        self.command_result: dict[str, Any] = {
            "success": True,
            "markdown": "**backend says hi**",
        }

    async def execute_command(
        self,
        command: str,
        *,
        thread_id: str | None = None,
        source: str = "user",
        actor: str | None = None,
        surface: str | None = None,
        user_id: str | None = None,
        chat_private: bool | None = None,
    ) -> dict[str, Any]:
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

    async def resolve_platform_user(self, provider: str, provider_user_id: str) -> str | None:
        return self.resolved.get((provider, provider_user_id))

    async def list_chatapp_bindings(self, provider: str) -> list[dict[str, Any]]:
        return [entry for entry in self.bindings if entry["provider"] == provider]

    async def claim_platform_link_code(
        self,
        *,
        code: str,
        provider: str,
        platform_user_id: str,
    ) -> dict[str, Any]:
        self.platform_claims.append(
            {
                "code": code,
                "provider": provider,
                "platform_user_id": platform_user_id,
            }
        )
        return {"user_id": "owner", "provider": provider}

    async def claim_thread_bind_code(
        self,
        *,
        code: str,
        provider: str,
        platform_chat_id: str,
        expected_provider_user_id: str,
    ) -> dict[str, Any]:
        self.thread_claims.append(
            {
                "code": code,
                "provider": provider,
                "platform_chat_id": platform_chat_id,
                "expected_provider_user_id": expected_provider_user_id,
            }
        )
        return {"binding_id": 1, "thread_id": "desktop-thread", "user_id": "owner"}

    async def unbind_chatapp_by_chat(
        self,
        *,
        provider: str,
        platform_chat_id: str,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        self.unbinds.append(
            {
                "provider": provider,
                "platform_chat_id": platform_chat_id,
                "user_id": user_id,
            }
        )
        return {"unbound": True, "thread_id": "desktop-thread"}

    async def stop(self, thread_id: str, user_id: str | None = None) -> dict[str, Any]:
        self.stop_calls.append((thread_id, user_id))
        return {"status": "stopping", "thread_id": thread_id}

    def chat_stream(self, message: str, thread_id: str, user_id: str):
        self.chat_stream_calls.append((message, thread_id, user_id))

        async def events():
            yield {"type": "response", "content": "Hello "}
            yield {"type": "response", "content": "from Nymeria"}
            yield {"type": "done"}

        return events()

    async def chat(self, message: str, thread_id: str, user_id: str) -> dict[str, Any]:
        self.chat_calls.append((message, thread_id, user_id))
        return {"response": "fallback", "tool_call_count": 0}


class FakeHTTPResponse:
    status_code = 200
    content = b'{"ok":true}'

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return {"ok": True}


class FakeHTTPClient:
    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []
        self.closed = False

    async def post(self, url: str, **kwargs: Any) -> FakeHTTPResponse:
        self.posts.append({"url": url, **kwargs})
        return FakeHTTPResponse()

    async def aclose(self) -> None:
        self.closed = True


def _payload(*messages: dict[str, Any]) -> dict[str, Any]:
    return {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "metadata": {"phone_number_id": "phone-1"},
                            "contacts": [
                                {"wa_id": "15551234567", "profile": {"name": "Alex"}}
                            ],
                            "messages": list(messages),
                        }
                    }
                ]
            }
        ]
    }


def test_extract_inbound_messages_supports_text_buttons_and_interactive_replies() -> None:
    messages = extract_inbound_messages(
        _payload(
            {
                "id": "wamid.text",
                "from": "15551234567",
                "timestamp": "1",
                "type": "text",
                "text": {"body": "hello"},
            },
            {
                "id": "wamid.button",
                "from": "15551234567",
                "type": "button",
                "button": {"text": "Yes"},
            },
            {
                "id": "wamid.interactive",
                "from": "15551234567",
                "type": "interactive",
                "interactive": {"button_reply": {"id": "ok", "title": "OK"}},
            },
            {
                "id": "wamid.image",
                "from": "15551234567",
                "type": "image",
                "image": {"id": "media"},
            },
        )
    )

    assert [message.message_id for message in messages] == [
        "wamid.text",
        "wamid.button",
        "wamid.interactive",
    ]
    assert [message.text for message in messages] == ["hello", "Yes", "OK"]
    assert messages[0].contact_name == "Alex"


def test_ids_and_command_parser_are_stable() -> None:
    assert make_platform_user_id("+1 (555) 123-4567") == "15551234567"
    assert make_platform_chat_id("+1 (555) 123-4567") == "whatsapp:15551234567"
    assert make_thread_id("+1 (555) 123-4567") == "whatsapp_15551234567"

    assert WhatsAppCommand.parse("link abc").name == "link"
    assert WhatsAppCommand.parse("bind_code123").arg == "code123"
    assert WhatsAppCommand.parse("/stop").name == "stop"
    assert WhatsAppCommand.parse("hello") is None


def test_unlinked_sender_is_rejected_without_agent_call() -> None:
    async def run() -> None:
        api = FakeNymeriaAPI()
        cloud = FakeWhatsAppCloud()
        bot = NymeriaWhatsAppBot(api, cloud)

        await bot.handle_message(
            WhatsAppInboundMessage(
                message_id="wamid.1",
                sender_id="15551234567",
                text="hello",
                message_type="text",
            )
        )

        assert api.chat_stream_calls == []
        assert "isn't linked to this assistant" in cloud.sent[0][1]

    asyncio.run(run())


def test_link_bind_unbind_and_stop_commands_use_chatapp_api() -> None:
    async def run() -> None:
        api = FakeNymeriaAPI()
        api.resolved[("whatsapp", "15551234567")] = "owner"
        cloud = FakeWhatsAppCloud()
        bot = NymeriaWhatsAppBot(api, cloud)
        base = {
            "message_id": "wamid.1",
            "sender_id": "15551234567",
            "message_type": "text",
        }

        await bot.handle_message(WhatsAppInboundMessage(text="link abc", **base))
        await bot.handle_message(WhatsAppInboundMessage(text="bind def", **base))
        await bot.handle_message(WhatsAppInboundMessage(text="stop", **base))
        await bot.handle_message(WhatsAppInboundMessage(text="unbind", **base))

        assert api.platform_claims == [
            {
                "code": "abc",
                "provider": "whatsapp",
                "platform_user_id": "15551234567",
            }
        ]
        assert api.thread_claims[0]["platform_chat_id"] == "whatsapp:15551234567"
        assert api.thread_claims[0]["expected_provider_user_id"] == "15551234567"
        assert api.unbinds[0]["user_id"] == "owner"
        assert api.stop_calls == [("desktop-thread", "owner")]

    asyncio.run(run())


def test_webhook_dedupes_messages_and_streams_to_bound_thread() -> None:
    async def run() -> None:
        api = FakeNymeriaAPI()
        api.resolved[("whatsapp", "15551234567")] = "owner"
        api.bindings = [
            {
                "provider": "whatsapp",
                "platform_chat_id": "whatsapp:15551234567",
                "thread_id": "desktop-thread",
                "user_id": "owner",
            }
        ]
        cloud = FakeWhatsAppCloud()
        bot = NymeriaWhatsAppBot(api, cloud)
        payload = _payload(
            {
                "id": "wamid.1",
                "from": "15551234567",
                "type": "text",
                "text": {"body": "hello"},
            }
        )

        first = await bot.handle_webhook(payload)
        second = await bot.handle_webhook(payload)

        assert first == {"processed": 1, "skipped": 0}
        assert second == {"processed": 0, "skipped": 1}
        assert api.chat_stream_calls == [("hello", "desktop-thread", "owner")]
        assert cloud.sent == [("15551234567", "Hello from Nymeria")]

    asyncio.run(run())


def test_slash_command_is_forwarded_to_backend() -> None:
    async def run() -> None:
        api = FakeNymeriaAPI()
        api.resolved[("whatsapp", "15551234567")] = "owner"
        cloud = FakeWhatsAppCloud()
        bot = NymeriaWhatsAppBot(api, cloud)

        await bot.handle_message(
            WhatsAppInboundMessage(
                message_id="wamid.1",
                sender_id="15551234567",
                text="/status",
                message_type="text",
            )
        )

        assert api.command_calls == [
            {
                "command": "/status",
                "thread_id": "whatsapp_15551234567",
                "source": "user",
                "actor": "user",
                "surface": "whatsapp",
                "user_id": "owner",
                "chat_private": True,
            }
        ]
        # Handled by the backend registry, not the agent chat path.
        assert api.chat_stream_calls == []
        assert cloud.sent == [("15551234567", "**backend says hi**")]

    asyncio.run(run())


def test_chat_stream_kind_slash_command_falls_through_to_chat() -> None:
    async def run() -> None:
        api = FakeNymeriaAPI()
        api.resolved[("whatsapp", "15551234567")] = "owner"
        api.command_result = {
            "success": False,
            "markdown": "**Error:** `/skill` is handled outside the command service.",
            "data": {"execution_kind": "chat_stream"},
        }
        cloud = FakeWhatsAppCloud()
        bot = NymeriaWhatsAppBot(api, cloud)

        await bot.handle_message(
            WhatsAppInboundMessage(
                message_id="wamid.1",
                sender_id="15551234567",
                text="/skill research",
                message_type="text",
            )
        )

        # The refusal marker re-routes the raw text into the chat path.
        assert len(api.command_calls) == 1
        assert api.chat_stream_calls == [
            ("/skill research", "whatsapp_15551234567", "owner")
        ]
        assert cloud.sent == [("15551234567", "Hello from Nymeria")]

    asyncio.run(run())


def test_local_stop_command_still_wins_over_passthrough() -> None:
    async def run() -> None:
        api = FakeNymeriaAPI()
        api.resolved[("whatsapp", "15551234567")] = "owner"
        cloud = FakeWhatsAppCloud()
        bot = NymeriaWhatsAppBot(api, cloud)

        await bot.handle_message(
            WhatsAppInboundMessage(
                message_id="wamid.1",
                sender_id="15551234567",
                text="/stop",
                message_type="text",
            )
        )

        assert api.stop_calls == [("whatsapp_15551234567", "owner")]
        assert api.command_calls == []

    asyncio.run(run())


def test_unlinked_slash_command_is_rejected_without_backend_call() -> None:
    async def run() -> None:
        api = FakeNymeriaAPI()
        cloud = FakeWhatsAppCloud()
        bot = NymeriaWhatsAppBot(api, cloud)

        await bot.handle_message(
            WhatsAppInboundMessage(
                message_id="wamid.1",
                sender_id="15551234567",
                text="/status",
                message_type="text",
            )
        )

        assert api.command_calls == []
        assert api.chat_stream_calls == []
        assert "isn't linked to this assistant" in cloud.sent[0][1]

    asyncio.run(run())


def test_cloud_client_sends_graph_text_payload() -> None:
    async def run() -> None:
        http = FakeHTTPClient()
        client = WhatsAppCloudClient(
            access_token="token",
            phone_number_id="phone-1",
            base_url="https://graph.facebook.com/v19.0",
            client=http,  # type: ignore[arg-type]
        )

        await client.send_text("+1 (555) 123-4567", "hello")
        await client.close()

        assert http.posts[0]["url"] == "https://graph.facebook.com/v19.0/phone-1/messages"
        assert http.posts[0]["headers"]["Authorization"] == "Bearer token"
        assert http.posts[0]["json"] == {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": "15551234567",
            "type": "text",
            "text": {"preview_url": False, "body": "hello"},
        }
        assert http.closed is False

    asyncio.run(run())


def test_capacity_shed_429_skips_sync_fallback() -> None:
    # Backlog #83: a capacity-shed BotAPIError 429 from chat_stream must NOT
    # re-enter the admission gate via the sync fallback (that only doubles
    # the shed latency); the busy notice is relayed directly.
    async def run() -> None:
        from nymeria.core.interactive_admission import CAPACITY_DETAIL
        from nymeria.triggers.whatsapp_bot import BotAPIError, WhatsAppReplyTarget

        api = FakeNymeriaAPI()
        cloud = FakeWhatsAppCloud()
        bot = NymeriaWhatsAppBot(api, cloud)

        def shed_stream(message: str, thread_id: str, user_id: str):
            async def events():
                raise BotAPIError(CAPACITY_DETAIL, status_code=429)
                yield  # pragma: no cover - marks this as an async generator

            return events()

        api.chat_stream = shed_stream  # type: ignore[method-assign]

        await bot._stream_to_whatsapp(
            message="hello",
            thread_id="whatsapp_15551234567",
            user_id="owner",
            target=WhatsAppReplyTarget(to="15551234567"),
        )

        assert api.chat_calls == []
        assert cloud.sent == [("15551234567", CAPACITY_DETAIL)]

    asyncio.run(run())


def test_non_capacity_stream_error_still_falls_back_to_sync() -> None:
    # The 429 skip is scoped to the capacity shed: any other streaming
    # failure keeps the existing sync-fallback behavior.
    async def run() -> None:
        from nymeria.triggers.whatsapp_bot import WhatsAppReplyTarget

        api = FakeNymeriaAPI()
        cloud = FakeWhatsAppCloud()
        bot = NymeriaWhatsAppBot(api, cloud)

        def broken_stream(message: str, thread_id: str, user_id: str):
            async def events():
                raise RuntimeError("stream broke")
                yield  # pragma: no cover - marks this as an async generator

            return events()

        api.chat_stream = broken_stream  # type: ignore[method-assign]

        await bot._stream_to_whatsapp(
            message="hello",
            thread_id="whatsapp_15551234567",
            user_id="owner",
            target=WhatsAppReplyTarget(to="15551234567"),
        )

        assert api.chat_calls == [("hello", "whatsapp_15551234567", "owner")]
        assert cloud.sent == [("15551234567", "fallback")]

    asyncio.run(run())


# -- Mid-turn text segments (harness report #2) ------------------------------
#
# A turn's text between tool calls must reach WhatsApp as its own message, in
# order, the moment the next tool call starts (Telegram's discipline), never
# glued onto the next segment at `done` or posted after the tool marker it
# preceded. Skipped edge, named: the sync fallback (final text only, and a
# re-run on stream failure) is a separate deferred item.


def _tool_call(name: str, call_id: str) -> dict[str, Any]:
    return {"type": "tool_call", "name": name, "id": call_id, "args": {}}


def _tool_result(call_id: str, result: str = "ok") -> dict[str, Any]:
    return {"type": "tool_result", "id": call_id, "result": result}


def _run_scripted_turn(
    events: list[dict[str, Any]], *, show_tool_events: bool = False
) -> tuple[list[str], list[list[str]]]:
    """Run one turn over *events* through the bot's stream path.

    Returns the texts WhatsApp received, plus (per consumed event) the texts
    received by then, so a test can see what the user had mid-turn.
    """
    from nymeria.triggers.whatsapp_bot import WhatsAppReplyTarget

    api = FakeNymeriaAPI()
    cloud = FakeWhatsAppCloud()
    bot = NymeriaWhatsAppBot(
        api,  # type: ignore[arg-type]
        cloud,  # type: ignore[arg-type]
        show_tool_events=show_tool_events,
    )
    seen_after: list[list[str]] = []

    def chat_stream(message: str, thread_id: str, user_id: str):
        async def stream():
            for event in events:
                yield event
                seen_after.append([body for _to, body in cloud.sent])

        return stream()

    api.chat_stream = chat_stream  # type: ignore[method-assign]
    asyncio.run(
        bot._stream_to_whatsapp(
            message="what's on today?",
            thread_id="whatsapp_15551234567",
            user_id="owner",
            target=WhatsAppReplyTarget(to="15551234567"),
        )
    )
    # Every message went to the sender; no stray recipient.
    assert {to for to, _body in cloud.sent} <= {"15551234567"}
    assert api.chat_calls == []  # the stream path delivered; no sync re-run
    return [body for _to, body in cloud.sent], seen_after


def test_mid_turn_segment_posts_when_tool_starts_tools_hidden() -> None:
    texts, seen_after = _run_scripted_turn(
        [
            {"type": "response", "content": "Checking your calendar."},
            _tool_call("calendar_list", "c1"),
            _tool_result("c1", "3 events"),
            {"type": "response", "content": "You have 3 events today."},
            {"type": "done"},
        ]
    )

    assert texts == [
        "Checking your calendar.",
        "You have 3 events today.\n\nTool calls: 1",
    ]
    # The preamble was already in the user's hands while the tool ran.
    assert seen_after[1] == ["Checking your calendar."]


def test_mid_turn_segment_precedes_its_tool_marker_tools_shown() -> None:
    texts, seen_after = _run_scripted_turn(
        [
            {"type": "response", "content": "Checking your calendar."},
            _tool_call("calendar_list", "c1"),
            _tool_result("c1", "3 events"),
            {"type": "response", "content": "You have 3 events today."},
            {"type": "done"},
        ],
        show_tool_events=True,
    )

    assert texts == [
        "Checking your calendar.",
        "Tool #1: calendar_list",
        "Tool result: 3 events",
        "You have 3 events today.\n\nTool calls: 1",
    ]
    assert seen_after[1] == texts[:2]


def test_tool_call_with_nothing_buffered_posts_no_text_message() -> None:
    # Parallel calls (second call finds the buffer empty) and a
    # whitespace-only segment must not become empty WhatsApp messages; and a
    # turn that ends on a tool call sends no footer-only message, because its
    # text already went out when the tool started (Telegram parity).
    texts, _ = _run_scripted_turn(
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
        ]
    )

    assert texts == ["Let me look."]


def test_single_segment_turn_is_one_message_with_footer() -> None:
    texts, _ = _run_scripted_turn(
        [
            _tool_call("calendar_list", "c1"),
            _tool_result("c1"),
            {"type": "response", "content": "All "},
            {"type": "response", "content": "done."},
            {"type": "done"},
        ]
    )

    assert texts == ["All done.\n\nTool calls: 1"]


def test_oversized_mid_turn_segment_still_splits_at_whatsapp_limit() -> None:
    from nymeria.triggers.whatsapp_bot import WHATSAPP_TEXT_LIMIT

    # Enough ~800-char paragraphs that the limit flush fires mid-segment
    # (sending more than one message's worth) and one paragraph is still
    # buffered when the tool call starts.
    body = "word " * 160
    count = WHATSAPP_TEXT_LIMIT // len(body) + 2
    paragraphs = [f"Paragraph {i} " + body for i in range(count)]
    texts, seen_after = _run_scripted_turn(
        [
            *({"type": "response", "content": p.strip() + "\n\n"} for p in paragraphs),
            _tool_call("search", "c1"),
            _tool_result("c1"),
            {"type": "response", "content": "Second segment."},
            {"type": "done"},
        ]
    )

    before_tool = seen_after[len(paragraphs)]  # one response event per paragraph
    assert all(len(text) <= WHATSAPP_TEXT_LIMIT for text in texts)
    # The whole first segment went out (split across messages) before the
    # tool ran, and none of it is glued onto the second segment.
    assert len(before_tool) >= 2
    assert " ".join(" ".join(before_tool).split()) == " ".join(
        " ".join(p.strip() for p in paragraphs).split()
    )
    assert texts[len(before_tool):] == ["Second segment.\n\nTool calls: 1"]


def test_a_failed_mid_turn_send_keeps_the_segment_and_never_reruns_the_turn() -> None:
    # A segment whose send fails when the tool starts must not abort the
    # stream: the stream-error fallback would re-POST and run the whole turn
    # again (backlog #536). The segment goes out with the next one instead.
    from nymeria.triggers.whatsapp_bot import WhatsAppReplyTarget

    api = FakeNymeriaAPI()
    cloud = FakeWhatsAppCloud()
    bot = NymeriaWhatsAppBot(api, cloud)  # type: ignore[arg-type]
    events = [
        {"type": "response", "content": "Checking your calendar."},
        _tool_call("calendar_list", "c1"),
        _tool_result("c1", "3 events"),
        {"type": "response", "content": "You have 3 events today."},
        {"type": "done"},
    ]

    def chat_stream(message: str, thread_id: str, user_id: str):
        async def stream():
            for event in events:
                yield event

        return stream()

    api.chat_stream = chat_stream  # type: ignore[method-assign]
    real_send = bot._send_text
    failed: list[str] = []

    async def flaky_send(target: Any, content: str) -> None:
        if not failed:
            failed.append(content)
            raise RuntimeError("platform 503")
        await real_send(target, content)

    bot._send_text = flaky_send  # type: ignore[method-assign]
    asyncio.run(
        bot._stream_to_whatsapp(
            message="what's on today?",
            thread_id="whatsapp_15551234567",
            user_id="owner",
            target=WhatsAppReplyTarget(to="15551234567"),
        )
    )

    assert failed == ["Checking your calendar."]
    assert [body for _to, body in cloud.sent] == [
        "Checking your calendar.\n\nYou have 3 events today.\n\nTool calls: 1",
    ]
    assert api.chat_calls == []
