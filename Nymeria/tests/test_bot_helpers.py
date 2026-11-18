from __future__ import annotations

import asyncio
import logging
from typing import Optional

import httpx

import pytest

from nymeria.triggers.bot_helpers import (
    NEGATIVE_USER_CACHE_TTL_SECONDS,
    SEEN_EVENT_MAX,
    SEEN_EVENT_TTL_SECONDS,
    USER_CACHE_TTL_SECONDS,
    PlatformResolveUnavailableError,
    SeenEventCache,
    UserResolver,
    coerce_value,
    context_bar,
    fmt_tokens,
    forward_backend_command,
    http_error_detail,
    join_api_base,
    normalize_base_url,
    safe_id,
    unlinked_sender_notice,
)


class FakePlatformAPI:
    def __init__(self, values: dict[str, Optional[str]]) -> None:
        self.values = values
        self.calls: list[tuple[str, str]] = []

    async def resolve_platform_user(self, platform: str, platform_user_id: str) -> Optional[str]:
        self.calls.append((platform, platform_user_id))
        return self.values.get(platform_user_id)


def _http_status_error(response: httpx.Response) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "http://api.test/platform/resolve")
    response.request = request
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        return exc
    raise AssertionError("response did not raise")


def test_fmt_tokens_matches_bot_display_contract() -> None:
    assert fmt_tokens(None) == "0"
    assert fmt_tokens(0) == "0"
    assert fmt_tokens(999) == "999"
    assert fmt_tokens(1_250) == "1.2k"
    assert fmt_tokens(1_000_000) == "1.0M"


def test_context_bar_can_render_plain_or_discord_code_style() -> None:
    assert context_bar(25, width=4) == "\u2588\u2591\u2591\u2591 25%"
    assert context_bar(50, width=4, code=True) == "`\u2588\u2588\u2591\u2591` 50%"


def test_coerce_value_matches_bot_command_settings_contract() -> None:
    assert coerce_value("true") is True
    assert coerce_value("FALSE") is False
    assert coerce_value("none") is None
    assert coerce_value("42") == 42
    assert coerce_value("3.25") == 3.25
    assert coerce_value("plain text") == "plain text"


def test_http_error_detail_prefers_fastapi_detail_then_text_then_status() -> None:
    assert http_error_detail(_http_status_error(httpx.Response(400, json={"detail": "bad key"}))) == "bad key"
    assert http_error_detail(_http_status_error(httpx.Response(502, text="upstream down"))) == "upstream down"
    assert http_error_detail(_http_status_error(httpx.Response(404))) == "HTTP 404"


def test_user_resolver_caches_hits_misses_and_invalidates() -> None:
    clock = [100.0]
    api = FakePlatformAPI({"123": "alice", "999": None})
    resolver = UserResolver(api, "telegram", ttl_seconds=30, clock=lambda: clock[0])

    async def run() -> None:
        assert await resolver.resolve(123) == "alice"
        assert await resolver.resolve(123) == "alice"
        assert await resolver.resolve(999) is None
        assert await resolver.resolve(999) is None

        clock[0] = 131.0
        assert await resolver.resolve(123) == "alice"

        resolver.invalidate(123)
        assert await resolver.resolve(123) == "alice"

    asyncio.run(run())

    assert api.calls == [
        ("telegram", "123"),
        ("telegram", "999"),
        ("telegram", "123"),
        ("telegram", "123"),
    ]


class FlakyPlatformAPI:
    """resolve_platform_user fake with a scripted per-call outcome queue."""

    def __init__(self, outcomes: list) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, str]] = []

    async def resolve_platform_user(self, platform: str, platform_user_id: str) -> Optional[str]:
        self.calls.append((platform, platform_user_id))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_user_resolver_raises_typed_error_on_lookup_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Backlog #108: a failed lookup (backend auth outage) must be
    # distinguishable from a confirmed "no binding" (None), must never be
    # cached, and must log at ERROR with the HTTP status.
    auth_error = _http_status_error(httpx.Response(401, json={"detail": "Invalid token"}))
    api = FlakyPlatformAPI([auth_error, "alice"])
    resolver = UserResolver(api, "telegram", ttl_seconds=30)

    async def run() -> None:
        with pytest.raises(PlatformResolveUnavailableError) as excinfo:
            await resolver.resolve(123)
        assert excinfo.value.status_code == 401
        assert excinfo.value.__cause__ is auth_error

        # The failure was not cached: the next call re-hits the API and
        # recovery after the backend heals is immediate.
        assert await resolver.resolve(123) == "alice"

    with caplog.at_level("ERROR", logger="nymeria.triggers.bot_helpers"):
        asyncio.run(run())

    assert api.calls == [("telegram", "123"), ("telegram", "123")]
    error_records = [r for r in caplog.records if r.levelname == "ERROR"]
    assert error_records, "resolver failure must log at ERROR"
    assert "HTTP 401" in error_records[0].getMessage()


def test_user_resolver_wraps_non_http_failures_without_status() -> None:
    api = FlakyPlatformAPI([httpx.ConnectError("connection refused")])
    resolver = UserResolver(api, "discord", ttl_seconds=30)

    async def run() -> None:
        with pytest.raises(PlatformResolveUnavailableError) as excinfo:
            await resolver.resolve(9)
        assert excinfo.value.status_code is None

    asyncio.run(run())


def test_seen_event_cache_default_constants_match_legacy_bot_values() -> None:
    # The shared cache replaced four per-bot copies that all used these values;
    # locking them guards against a silent default drift.
    assert SEEN_EVENT_TTL_SECONDS == 10 * 60
    assert SEEN_EVENT_MAX == 5000


def test_seen_event_cache_dedupes_within_ttl_and_re_admits_after_expiry() -> None:
    clock = [100.0]
    cache = SeenEventCache(ttl_seconds=30, max_items=100, clock=lambda: clock[0])

    # First sighting is novel; an immediate repeat is a duplicate.
    assert cache.mark_seen("evt-1") is False
    assert cache.mark_seen("evt-1") is True

    # A distinct key is independent.
    assert cache.mark_seen("evt-2") is False

    # Past the TTL the key is no longer fresh and is admitted again.
    clock[0] = 131.0
    assert cache.mark_seen("evt-1") is False
    assert cache.mark_seen("evt-1") is True


def test_seen_event_cache_evicts_to_half_capacity_when_over_max() -> None:
    clock = [0.0]
    cache = SeenEventCache(ttl_seconds=10_000, max_items=4, clock=lambda: clock[0])

    # Fill beyond the cap with still-fresh keys; eviction drops the oldest down
    # to half capacity rather than letting the cache grow unbounded.
    for i in range(6):
        clock[0] = float(i)
        assert cache.mark_seen(f"evt-{i}") is False

    assert len(cache._items) <= cache._max_items
    # The two oldest keys were evicted, so they read as novel again.
    assert cache.mark_seen("evt-0") is False
    # The most recent key is still tracked as seen.
    assert cache.mark_seen("evt-5") is True


def test_seen_event_cache_prunes_expired_keys_on_insert() -> None:
    clock = [0.0]
    cache = SeenEventCache(ttl_seconds=10, max_items=100, clock=lambda: clock[0])

    assert cache.mark_seen("stale") is False
    # Advance past the stale key's TTL, then insert a fresh key. The expired key
    # is pruned even though capacity was not exceeded.
    clock[0] = 50.0
    assert cache.mark_seen("fresh") is False
    assert "stale" not in cache._items
    assert "fresh" in cache._items


def test_seen_event_cache_over_capacity_with_expired_overlap_evicts_correctly() -> None:
    # Exercises the over-capacity prune branch when some of the oldest keys are
    # ALSO expired, so they fall into both eviction sets (the expired keys and
    # the oldest-down-to-half keys). The eviction set must be their union, with
    # each key dropped exactly once; the surviving keys must be the newest ones.
    clock = [0.0]
    cache = SeenEventCache(ttl_seconds=10, max_items=4, clock=lambda: clock[0])

    # Insert four keys one second apart, all fresh and within the cap.
    for i in range(4):
        clock[0] = float(i)
        assert cache.mark_seen(f"evt-{i}") is False
    assert set(cache._items) == {"evt-0", "evt-1", "evt-2", "evt-3"}

    # Advance so evt-0 (expires at 10) and evt-1 (expires at 11) are stale, then
    # insert a fifth key. The cache is now over the cap of 4, so prune runs the
    # over-capacity branch: stale_count = 5 - (4 // 2) = 3, so the three oldest
    # (evt-0, evt-1, evt-2) unioned with the expired set (evt-0, evt-1) are
    # evicted, leaving the two newest keys.
    clock[0] = 11.0
    assert cache.mark_seen("evt-4") is False

    assert set(cache._items) == {"evt-3", "evt-4"}
    # The evicted keys (two expired-and-oldest, one merely oldest) read as novel.
    assert cache.mark_seen("evt-0") is False
    assert cache.mark_seen("evt-1") is False
    assert cache.mark_seen("evt-2") is False


def test_safe_id_sanitizes_charset_and_trims_hyphens() -> None:
    # A-Z, a-z, 0-9, underscore, dot, and hyphen pass through untouched. Each
    # run of out-of-charset characters collapses to a single hyphen, and
    # leading/trailing hyphens are stripped. This charset is the stable contract
    # every bot relies on to build native thread ids and platform keys.
    assert safe_id("U123.abc_DE-9") == "U123.abc_DE-9"
    assert safe_id("user@host name!!") == "user-host-name"
    assert safe_id("a@@@b") == "a-b"
    assert safe_id("///lead-and-trail///") == "lead-and-trail"
    # An out-of-charset char adjacent to an in-charset hyphen is not merged with
    # it (only consecutive out-of-charset chars collapse).
    assert safe_id("café-99") == "caf--99"


def test_safe_id_falls_back_to_unknown_for_empty_or_falsy_input() -> None:
    # The canonical helper standardizes on the str(value or "") superset: empty
    # strings and any falsy/None input map to "unknown" rather than a literal
    # "None"/"0" (the convention the Meta-style webhook bots established).
    assert safe_id("") == "unknown"
    assert safe_id("!!!") == "unknown"
    assert safe_id(None) == "unknown"
    assert safe_id(0) == "unknown"


def test_safe_id_matches_legacy_plain_variant_for_all_string_inputs() -> None:
    # The 11 bots that used str(value) and the 2 that used str(value or "")
    # produce identical output for every in-contract string input, so the
    # consolidation is behavior-preserving for real ids.
    import re

    def legacy_plain(value: str) -> str:
        return re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value)).strip("-") or "unknown"

    for value in ["abc", "A.B_c-d", "  spaced  ", "", "0", "None", "x/y\\z", "té-1"]:
        assert safe_id(value) == legacy_plain(value)


class FakeCommandAPI:
    """execute_command fake matching the NymeriaAPIClient signature."""

    def __init__(self, result: Optional[dict] = None, error: Optional[Exception] = None) -> None:
        self.result = result if result is not None else {"success": True, "markdown": "ok"}
        self.error = error
        self.calls: list[dict] = []

    async def execute_command(
        self,
        command: str,
        *,
        thread_id: Optional[str] = None,
        source: str = "user",
        actor: Optional[str] = None,
        surface: Optional[str] = None,
        user_id: Optional[str] = None,
        chat_private: Optional[bool] = None,
    ) -> dict:
        self.calls.append(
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
        if self.error is not None:
            raise self.error
        return self.result


def _run_forward(api: FakeCommandAPI, command: str = "/status") -> tuple[bool, list[str]]:
    sent: list[str] = []

    async def send(text: str) -> None:
        sent.append(text)

    handled = asyncio.run(
        forward_backend_command(
            api,
            command,
            thread_id="thread-1",
            user_id="alice",
            surface="slack",
            chat_private=True,
            send=send,
        )
    )
    return handled, sent


def test_forward_backend_command_relays_markdown_with_wire_params() -> None:
    api = FakeCommandAPI(result={"success": True, "markdown": "**Status**: idle"})
    handled, sent = _run_forward(api, "/status verbose")

    assert handled is True
    assert sent == ["**Status**: idle"]
    assert api.calls == [
        {
            "command": "/status verbose",
            "thread_id": "thread-1",
            "source": "user",
            "actor": "user",
            "surface": "slack",
            "user_id": "alice",
            "chat_private": True,
        }
    ]


def test_forward_backend_command_falls_back_to_terse_copy_on_empty_markdown() -> None:
    handled, sent = _run_forward(FakeCommandAPI(result={"success": True, "markdown": ""}))
    assert handled is True
    assert sent == ["Done."]

    handled, sent = _run_forward(FakeCommandAPI(result={"success": False, "markdown": "  "}))
    assert handled is True
    assert sent == ["Command returned no output."]


def test_forward_backend_command_chat_stream_kind_falls_through_silently() -> None:
    # chat_stream commands (e.g. /skill) are not executable by the command
    # service; the structured refusal marker tells the caller to run the raw
    # text through its normal chat path instead. Nothing is sent here.
    api = FakeCommandAPI(
        result={
            "success": False,
            "markdown": "**Error:** `/skill` is handled outside the command service.",
            "data": {"execution_kind": "chat_stream"},
        }
    )
    handled, sent = _run_forward(api, "/skill research")
    assert handled is False
    assert sent == []


def test_forward_backend_command_relays_failed_refusals_without_marker() -> None:
    # Non-chat_stream refusals (unknown command, admin-gated, surface_local)
    # are terminal: the error markdown is relayed, no chat fall-through.
    api = FakeCommandAPI(
        result={
            "success": False,
            "markdown": "**Error:** Unknown command: /nope",
            "data": None,
        }
    )
    handled, sent = _run_forward(api, "/nope")
    assert handled is True
    assert sent == ["**Error:** Unknown command: /nope"]


def test_forward_backend_command_guards_non_dict_results() -> None:
    handled, sent = _run_forward(FakeCommandAPI(result="garbage"))  # type: ignore[arg-type]
    assert handled is True
    assert sent == ["Command returned no output."]


def test_forward_backend_command_renders_http_error_detail() -> None:
    error = _http_status_error(httpx.Response(403, json={"detail": "admin only"}))
    handled, sent = _run_forward(FakeCommandAPI(error=error))
    assert handled is True
    assert sent == ["Error: admin only"]


def test_forward_backend_command_renders_generic_errors() -> None:
    handled, sent = _run_forward(FakeCommandAPI(error=RuntimeError("backend down")))
    assert handled is True
    assert sent == ["Error: backend down"]


def test_normalize_base_url_strips_only_trailing_slash() -> None:
    assert normalize_base_url("https://chat.example.com/") == "https://chat.example.com"
    assert normalize_base_url("https://chat.example.com") == "https://chat.example.com"
    assert normalize_base_url("https://chat.example.com/api/") == "https://chat.example.com/api"


def test_join_api_base_appends_suffix_idempotently() -> None:
    # Appends the suffix to a normalized base, but never doubles it when already
    # present (covers both the /api/v1 and /api/v4 self-hosted bots).
    assert join_api_base("https://rc.example.com/", "/api/v1") == "https://rc.example.com/api/v1"
    assert (
        join_api_base("https://mm.example.com/api/v4", "/api/v4")
        == "https://mm.example.com/api/v4"
    )
    assert join_api_base("https://rc.example.com", "/api/v1") == "https://rc.example.com/api/v1"


def test_seen_event_cache_probe_does_not_record():
    from nymeria.triggers.bot_helpers import SeenEventCache

    clock = {"t": 100.0}
    cache = SeenEventCache(ttl_seconds=10, clock=lambda: clock["t"])
    assert cache.was_seen("k") is False
    assert cache.was_seen("k") is False  # a probe never records
    assert cache.mark_seen("k") is False and cache.was_seen("k") is True
    clock["t"] += 11
    assert cache.was_seen("k") is False  # expired


# --- #101 entry 20 (2026-08-24): a fresh link takes effect on the retry ------


def test_user_resolver_rechecks_a_miss_after_the_short_negative_ttl() -> None:
    # The live onboarding order: message the bot to learn your id, the admin
    # links it seconds later, you try again. Misses used to be cached for the
    # full 30 minutes, so the retry was rejected identically.
    clock = [100.0]
    api = FlakyPlatformAPI([None, "dana", "should-not-be-asked"])
    resolver = UserResolver(api, "telegram", clock=lambda: clock[0])

    async def run() -> None:
        assert await resolver.resolve(5559876543) is None
        clock[0] = 100.0 + NEGATIVE_USER_CACHE_TTL_SECONDS - 1
        assert await resolver.resolve(5559876543) is None  # still cached
        clock[0] = 100.0 + NEGATIVE_USER_CACHE_TTL_SECONDS
        assert await resolver.resolve(5559876543) == "dana"  # re-checked
        # A hit keeps the long TTL: 29 minutes on, no new lookup.
        clock[0] += USER_CACHE_TTL_SECONDS - 60
        assert await resolver.resolve(5559876543) == "dana"

    asyncio.run(run())

    assert len(api.calls) == 2
    assert NEGATIVE_USER_CACHE_TTL_SECONDS < USER_CACHE_TTL_SECONDS


# --- #101 entry 14: the unlinked-sender reply is for the sender --------------


@pytest.mark.parametrize(
    "platform,label",
    [
        ("telegram", "Telegram"),
        ("discord", "Discord"),
        ("slack", "Slack"),
        ("teams", "Microsoft Teams"),
        ("whatsapp", "WhatsApp"),
    ],
)
def test_unlinked_sender_notice_is_plain_copy_and_logs_the_admin_command(
    caplog: pytest.LogCaptureFixture, platform: str, label: str
) -> None:
    logger = logging.getLogger("test.unlinked")
    with caplog.at_level("INFO", logger="test.unlinked"):
        reply = unlinked_sender_notice(platform, 12345, logger=logger)

    assert f"This {label} account isn't linked to this assistant yet" in reply
    assert reply.rstrip().endswith("12345")
    for admin_only in ("run.py", "link-platform", "<email>", "`"):
        assert admin_only not in reply
    assert "link code" not in reply

    [record] = [r for r in caplog.records if r.name == "test.unlinked"]
    assert record.levelname == "INFO"
    assert (
        f"users link-platform <user id or email> {platform} 12345"
        in record.getMessage()
    )


def test_unlinked_sender_notice_offers_link_code_only_where_parsed() -> None:
    logger = logging.getLogger("test.unlinked")
    reply = unlinked_sender_notice(
        "slack", "T1:U2", logger=logger, accepts_link_code=True
    )

    assert reply.splitlines()[-1] == (
        "If they gave you a link code, send the word link, a space, then the code."
    )
    # Teams renders inline HTML, so an angle-bracket placeholder would vanish.
    assert "<" not in reply
    assert "T1:U2" in reply


def test_unlinked_button_notice_fits_a_telegram_alert_and_names_no_command() -> None:
    # Telegram caps callback alerts at 200 characters, and the old copy sent
    # unlinked users to /bind, which binds a thread and links no account.
    from nymeria.triggers.bot_helpers import UNLINKED_BUTTON_NOTICE

    assert len(UNLINKED_BUTTON_NOTICE) <= 200
    assert "/bind" not in UNLINKED_BUTTON_NOTICE
    assert "isn't linked to this assistant" in UNLINKED_BUTTON_NOTICE


def test_send_once_lets_an_overlapping_copy_retry_a_failed_send() -> None:
    """One announcement reaches a bot as several copies. A copy that arrives
    while the first is mid-send must not be dropped on the strength of a
    send that then fails: it makes the attempt itself."""
    import asyncio

    from nymeria.triggers.bot_helpers import SeenEventCache

    cache = SeenEventCache()
    attempts: list[str] = []

    async def scenario() -> list[object]:
        release = asyncio.Event()

        async def failing() -> None:
            attempts.append("first")
            await release.wait()
            raise RuntimeError("platform said no")

        async def working() -> None:
            attempts.append("second")

        first = asyncio.create_task(cache.send_once("k", failing))
        await asyncio.sleep(0)
        second = asyncio.create_task(cache.send_once("k", working))
        await asyncio.sleep(0)
        assert attempts == ["first"]  # the second copy waits, it is not dropped
        release.set()
        return list(await asyncio.gather(first, second, return_exceptions=True))

    first, second = asyncio.run(scenario())
    assert isinstance(first, RuntimeError)
    assert second is True
    assert attempts == ["first", "second"]


def test_send_once_delivers_a_key_once_however_many_copies_overlap() -> None:
    import asyncio

    from nymeria.triggers.bot_helpers import SeenEventCache

    cache = SeenEventCache()
    sent: list[int] = []

    async def scenario() -> list[bool]:
        async def send() -> None:
            await asyncio.sleep(0)
            sent.append(1)

        return list(await asyncio.gather(*(cache.send_once("k", send) for _ in range(3))))

    assert sorted(asyncio.run(scenario())) == [False, False, True]
    assert sent == [1]
