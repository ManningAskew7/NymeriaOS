"""Tests for the notification channel registry: dispatch resolution,
profile lookup, auto-seed behaviour, and end-to-end webhook delivery.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from cryptography.fernet import Fernet

from nymeria.core.notification_channels import (
    SendContext,
    SendResult,
    dispatch_to_profile,
    ensure_seeded_destinations,
    get_channel_type,
    list_channel_type_names,
    resolve_profile_name,
)
from nymeria.core.notification_destinations import NotificationDestinationsRepo


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch) -> NotificationDestinationsRepo:
    monkeypatch.setenv("NYMERIA_SECRETS_KEY", Fernet.generate_key().decode())
    return NotificationDestinationsRepo(tmp_path / "accounts.db")


def _settings(**overrides):
    defaults = {
        "telegram_bot_token": None,
        "telegram_default_chat_id": None,
        "discord_webhook_url": None,
        "slack_webhook_url": None,
        "teams_team_id": None,
        "teams_channel_id": None,
        "teams_account_id": None,
        "fcm_enabled": False,
        "data_dir": "/tmp/test-data",
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


# -- registry --------------------------------------------------------------


def test_registry_has_builtin_types():
    names = list_channel_type_names()
    for builtin in ("telegram", "discord", "slack", "teams", "webhook", "fcm", "email_outlook"):
        assert builtin in names


# -- resolve_profile_name --------------------------------------------------


def test_resolve_profile_explicit_wins():
    assert resolve_profile_name(
        user_id="x", repo=MagicMock(),
        explicit="urgent", thread_default="quiet", user_default="default",
    ) == "urgent"


def test_resolve_profile_thread_over_user():
    assert resolve_profile_name(
        user_id="x", repo=MagicMock(),
        thread_default="thread-prof", user_default="user-prof",
    ) == "thread-prof"


def test_resolve_profile_falls_back_to_default():
    assert resolve_profile_name(user_id="x", repo=MagicMock()) == "default"


# -- dispatch_to_profile --------------------------------------------------


def test_dispatch_missing_profile_returns_empty(repo):
    ctx = SendContext(user_id="alice", thread_id="t", settings=_settings())
    result = dispatch_to_profile(
        message="hi", profile_name="default", ctx=ctx, repo=repo,
    )
    assert result.attempted == []
    assert result.delivered_to == []
    assert result.errors == {}


def test_dispatch_skips_disabled_destinations(repo):
    repo.create_destination(
        user_id="alice", name="hook", type="webhook",
        config={"url": "https://example.com"}, enabled=False,
    )
    repo.create_profile(
        user_id="alice", name="default", destination_names=["hook"],
    )
    ctx = SendContext(user_id="alice", thread_id="t", settings=_settings())
    result = dispatch_to_profile(
        message="hi", profile_name="default", ctx=ctx, repo=repo,
    )
    assert result.attempted == []  # disabled destinations are not even attempted
    assert result.delivered_to == []


def test_dispatch_records_missing_destination_as_error(repo):
    repo.create_profile(
        user_id="alice", name="default",
        destination_names=["gone"],
    )
    ctx = SendContext(user_id="alice", thread_id="t", settings=_settings())
    result = dispatch_to_profile(
        message="hi", profile_name="default", ctx=ctx, repo=repo,
    )
    assert "gone" in result.errors
    assert "not found" in result.errors["gone"]


def test_dispatch_webhook_round_trip(repo):
    repo.create_destination(
        user_id="alice", name="hook", type="webhook",
        config={"url": "https://example.com/hook"},
    )
    repo.create_profile(
        user_id="alice", name="default", destination_names=["hook"],
    )
    ctx = SendContext(user_id="alice", thread_id="t", settings=_settings())

    mock_response = MagicMock(status_code=200)
    with patch(
        "nymeria.core.notification_channels._send_with_egress_policy",
        return_value=mock_response,
    ):
        result = dispatch_to_profile(
            message="hi", profile_name="default", ctx=ctx, repo=repo,
        )
    assert result.delivered_to == ["hook"]
    assert result.errors == {}


def test_dispatch_webhook_sends_bearer_token_header(repo):
    repo.create_destination(
        user_id="alice", name="hook", type="webhook",
        config={"url": "https://example.com/hook"},
        secret_fields={"bearer_token": "secret-123"},
    )
    repo.create_profile(
        user_id="alice", name="default", destination_names=["hook"],
    )
    ctx = SendContext(user_id="alice", thread_id="t", settings=_settings())
    mock_response = MagicMock(status_code=200)
    captured = {}
    def fake_send(method, url, headers=None, json=None, timeout=None):
        captured["headers"] = headers
        captured["json"] = json
        captured["method"] = method
        captured["url"] = url
        return mock_response
    with patch(
        "nymeria.core.notification_channels._send_with_egress_policy",
        side_effect=fake_send,
    ):
        dispatch_to_profile(
            message="hello world", profile_name="default", ctx=ctx, repo=repo,
        )
    assert captured["headers"]["Authorization"] == "Bearer secret-123"
    assert captured["json"]["message"] == "hello world"
    assert captured["json"]["user_id"] == "alice"


def test_dispatch_records_send_error(repo):
    repo.create_destination(
        user_id="alice", name="hook", type="webhook",
        config={"url": "https://example.com/hook"},
    )
    repo.create_profile(
        user_id="alice", name="default", destination_names=["hook"],
    )
    ctx = SendContext(user_id="alice", thread_id="t", settings=_settings())
    with patch(
        "nymeria.core.notification_channels._send_with_egress_policy",
        return_value=MagicMock(status_code=500, text="oops"),
    ):
        result = dispatch_to_profile(
            message="hi", profile_name="default", ctx=ctx, repo=repo,
        )
    assert result.delivered_to == []
    assert "hook" in result.errors
    assert "500" in result.errors["hook"]


def test_dispatch_webhook_blocks_internal_url(repo):
    # H-1 regression: a webhook destination pointed at an internal/loopback
    # target must be blocked by the HTTP egress policy, surfacing as a send
    # error rather than an outbound SSRF request.
    repo.create_destination(
        user_id="alice", name="hook", type="webhook",
        config={"url": "http://127.0.0.1:8000/hook"},
    )
    repo.create_profile(
        user_id="alice", name="default", destination_names=["hook"],
    )
    ctx = SendContext(user_id="alice", thread_id="t", settings=_settings())
    result = dispatch_to_profile(
        message="hi", profile_name="default", ctx=ctx, repo=repo,
    )
    assert result.delivered_to == []
    assert "hook" in result.errors


# -- auto-seed --------------------------------------------------------------


def test_auto_seed_creates_destinations_from_env(repo):
    settings = _settings(
        discord_webhook_url="https://discord.example.com/webhook/abc",
        slack_webhook_url="https://hooks.slack.com/services/foo",
    )
    created = ensure_seeded_destinations(
        user_id="alice", settings=settings, repo=repo,
    )
    assert set(created) >= {"discord-default", "slack-default"}

    discord_dest = repo.get_destination_by_name(
        user_id="alice", name="discord-default",
    )
    assert discord_dest is not None
    assert discord_dest.type == "discord"
    assert repo.get_secret_field(
        dest_id=discord_dest.id, field_name="webhook_url",
    ) == "https://discord.example.com/webhook/abc"


def test_auto_seed_is_idempotent(repo):
    settings = _settings(
        discord_webhook_url="https://discord.example.com/webhook/abc",
    )
    first = ensure_seeded_destinations(
        user_id="alice", settings=settings, repo=repo,
    )
    second = ensure_seeded_destinations(
        user_id="alice", settings=settings, repo=repo,
    )
    assert first == ["discord-default"]
    assert second == []


def test_auto_seed_skips_when_no_env_config(repo):
    settings = _settings()
    created = ensure_seeded_destinations(
        user_id="alice", settings=settings, repo=repo,
    )
    assert created == []
    # No 'default' profile created either since nothing was seeded.
    assert repo.get_profile_by_name(user_id="alice", name="default") is None


def test_auto_seed_creates_default_profile(repo):
    settings = _settings(
        telegram_bot_token="123:abc",
        telegram_default_chat_id="999",
    )
    ensure_seeded_destinations(
        user_id="alice", settings=settings, repo=repo,
    )
    profile = repo.get_profile_by_name(user_id="alice", name="default")
    assert profile is not None
    assert "telegram-default" in profile.destination_names


def test_deleted_default_destination_is_not_reseeded(repo):
    """#263: a DELETE of a seeded default must stick across later listings."""
    settings = _settings(
        telegram_bot_token="123:abc",
        telegram_default_chat_id="999",
        discord_webhook_url="https://discord.example.com/webhook/abc",
    )
    ensure_seeded_destinations(user_id="alice", settings=settings, repo=repo)
    seeded = repo.get_destination_by_name(user_id="alice", name="telegram-default")
    assert seeded is not None
    assert repo.delete_destination(user_id="alice", dest_id=seeded.id) is True

    created = ensure_seeded_destinations(user_id="alice", settings=settings, repo=repo)

    assert created == []
    assert repo.get_destination_by_name(user_id="alice", name="telegram-default") is None
    profile = repo.get_profile_by_name(user_id="alice", name="default")
    assert profile is not None
    assert profile.destination_names == ["discord-default"]


def test_renamed_default_destination_is_not_reseeded(repo):
    settings = _settings(
        telegram_bot_token="123:abc",
        telegram_default_chat_id="999",
    )
    ensure_seeded_destinations(user_id="alice", settings=settings, repo=repo)
    seeded = repo.get_destination_by_name(user_id="alice", name="telegram-default")
    repo.update_destination(user_id="alice", dest_id=seeded.id, name="phone")

    created = ensure_seeded_destinations(user_id="alice", settings=settings, repo=repo)

    assert created == []
    assert repo.get_destination_by_name(user_id="alice", name="telegram-default") is None
    assert [d.name for d in repo.list_destinations(user_id="alice")] == ["phone"]
    profile = repo.get_profile_by_name(user_id="alice", name="default")
    assert profile.destination_names == ["phone"]


def test_tombstoned_default_is_left_out_of_a_fresh_default_profile(repo):
    settings = _settings(
        telegram_bot_token="123:abc",
        telegram_default_chat_id="999",
        discord_webhook_url="https://discord.example.com/webhook/abc",
    )
    ensure_seeded_destinations(user_id="alice", settings=settings, repo=repo)
    seeded = repo.get_destination_by_name(user_id="alice", name="telegram-default")
    repo.delete_destination(user_id="alice", dest_id=seeded.id)
    profile = repo.get_profile_by_name(user_id="alice", name="default")
    repo.delete_profile(user_id="alice", profile_id=profile.id)

    ensure_seeded_destinations(user_id="alice", settings=settings, repo=repo)

    fresh = repo.get_profile_by_name(user_id="alice", name="default")
    assert fresh is not None
    assert fresh.destination_names == ["discord-default"]


def test_no_default_profile_is_created_when_every_default_is_tombstoned(repo):
    settings = _settings(
        telegram_bot_token="123:abc",
        telegram_default_chat_id="999",
    )
    ensure_seeded_destinations(user_id="alice", settings=settings, repo=repo)
    seeded = repo.get_destination_by_name(user_id="alice", name="telegram-default")
    repo.delete_destination(user_id="alice", dest_id=seeded.id)
    profile = repo.get_profile_by_name(user_id="alice", name="default")
    repo.delete_profile(user_id="alice", profile_id=profile.id)

    assert ensure_seeded_destinations(user_id="alice", settings=settings, repo=repo) == []
    assert repo.get_profile_by_name(user_id="alice", name="default") is None


def test_tombstones_do_not_cross_users(repo):
    settings = _settings(
        telegram_bot_token="123:abc",
        telegram_default_chat_id="999",
    )
    ensure_seeded_destinations(user_id="alice", settings=settings, repo=repo)
    seeded = repo.get_destination_by_name(user_id="alice", name="telegram-default")
    repo.delete_destination(user_id="alice", dest_id=seeded.id)

    assert ensure_seeded_destinations(user_id="bob", settings=settings, repo=repo) == [
        "telegram-default"
    ]
    assert ensure_seeded_destinations(user_id="alice", settings=settings, repo=repo) == []


def test_explicit_recreate_is_honoured_and_a_second_delete_sticks(repo):
    settings = _settings(
        telegram_bot_token="123:abc",
        telegram_default_chat_id="999",
    )
    ensure_seeded_destinations(user_id="alice", settings=settings, repo=repo)
    seeded = repo.get_destination_by_name(user_id="alice", name="telegram-default")
    repo.delete_destination(user_id="alice", dest_id=seeded.id)
    manual = repo.create_destination(
        user_id="alice", name="telegram-default", type="telegram",
        config={"chat_id": "42"},
    )
    assert ensure_seeded_destinations(user_id="alice", settings=settings, repo=repo) == []
    assert repo.get_destination_by_name(
        user_id="alice", name="telegram-default",
    ).config == {"chat_id": "42"}

    repo.delete_destination(user_id="alice", dest_id=manual.id)
    assert ensure_seeded_destinations(user_id="alice", settings=settings, repo=repo) == []
    assert repo.get_destination_by_name(user_id="alice", name="telegram-default") is None


def test_a_delete_landing_after_the_seed_read_its_tombstones_still_wins(repo):
    """Race pin (#263 review): the seed reads tombstones, then creates. If a
    DELETE commits in between, the create must not resurrect the row nor
    lift the fresh tombstone. Simulated by feeding the seed a stale read.
    """
    settings = _settings(
        telegram_bot_token="123:abc",
        telegram_default_chat_id="999",
    )
    ensure_seeded_destinations(user_id="alice", settings=settings, repo=repo)
    seeded = repo.get_destination_by_name(user_id="alice", name="telegram-default")
    repo.delete_destination(user_id="alice", dest_id=seeded.id)

    real_read = repo.tombstoned_destination_names
    repo.tombstoned_destination_names = lambda **kw: set()  # type: ignore[method-assign]
    try:
        created = ensure_seeded_destinations(user_id="alice", settings=settings, repo=repo)
    finally:
        repo.tombstoned_destination_names = real_read  # type: ignore[method-assign]

    assert created == []
    assert repo.get_destination_by_name(user_id="alice", name="telegram-default") is None
    assert repo.tombstoned_destination_names(user_id="alice") == {"telegram-default"}


def test_a_live_destination_outranks_a_stale_tombstone_in_a_fresh_profile(repo):
    """Defensive: the invariant (no tombstone beside a live row) is kept by
    code, not a constraint. If it is ever broken, the live destination is
    authoritative and still lands in a freshly created default profile.
    """
    settings = _settings(
        telegram_bot_token="123:abc",
        telegram_default_chat_id="999",
    )
    ensure_seeded_destinations(user_id="alice", settings=settings, repo=repo)
    profile = repo.get_profile_by_name(user_id="alice", name="default")
    repo.delete_profile(user_id="alice", profile_id=profile.id)
    with repo._connect() as conn:
        conn.execute(
            "INSERT INTO notification_destination_tombstones (user_id, name, deleted_at) "
            "VALUES ('alice', 'telegram-default', 'x')"
        )
        conn.commit()

    assert ensure_seeded_destinations(user_id="alice", settings=settings, repo=repo) == []
    fresh = repo.get_profile_by_name(user_id="alice", name="default")
    assert fresh is not None
    assert fresh.destination_names == ["telegram-default"]


def test_send_result_helpers():
    assert SendResult.success("ok").ok is True
    assert SendResult.error("nope").ok is False
    assert SendResult.error("nope").detail == "nope"


def test_unknown_channel_type_returns_none():
    assert get_channel_type("nonexistent") is None


# -- Teams / Email: token arity (F1) + egress policy (F3) -------------------


def test_teams_channel_passes_user_id_then_account_id(repo):
    # F1 regression: get_access_token(user_id, account_id) -- the Nymeria user
    # id must be the FIRST positional arg and the Outlook account id the second.
    # The deleted legacy send_teams passed the Teams account id as user_id; this
    # asserts the surviving channel path resolves the token against the right
    # identity.
    repo.create_destination(
        user_id="alice", name="team", type="teams",
        config={"team_id": "T1", "channel_id": "C1", "account_id": "acct-9"},
    )
    repo.create_profile(
        user_id="alice", name="default", destination_names=["team"],
    )
    ctx = SendContext(user_id="alice", thread_id="t", settings=_settings())

    captured = {}

    def fake_token(user_id, account_id=None, *, thread_id=None):
        captured["args"] = (user_id, account_id)
        captured["thread_id"] = thread_id
        return "tok"

    with patch(
        "nymeria.tools.outlook_email.get_access_token", side_effect=fake_token,
    ), patch(
        "nymeria.core.notification_channels._send_with_egress_policy",
        return_value=MagicMock(status_code=201),
    ) as send_mock:
        result = dispatch_to_profile(
            message="hi", profile_name="default", ctx=ctx, repo=repo,
        )

    assert captured["args"] == ("alice", "acct-9")
    # Teams deliberately does NOT pass the sending thread: the Microsoft token
    # is shared with mail, but a thread's mail binding is not its Teams
    # identity, so the explicit account is the whole selection.
    assert captured["thread_id"] is None
    assert result.delivered_to == ["team"]
    # F3: Teams now goes through the screened egress helper, not raw httpx.
    assert send_mock.called


def test_email_outlook_uses_egress_policy(repo):
    # F3: the Email (Outlook) channel sends through the screened egress helper
    # rather than a raw httpx.Client.
    repo.create_destination(
        user_id="alice", name="mail", type="email_outlook",
        config={"to": "person@example.com"},
    )
    repo.create_profile(
        user_id="alice", name="default", destination_names=["mail"],
    )
    ctx = SendContext(user_id="alice", thread_id="t", settings=_settings())

    with patch(
        "nymeria.tools.outlook_email.get_access_token", return_value="tok",
    ), patch(
        "nymeria.core.notification_channels._send_with_egress_policy",
        return_value=MagicMock(status_code=202),
    ) as send_mock:
        result = dispatch_to_profile(
            message="hi", profile_name="default", ctx=ctx, repo=repo,
        )

    assert result.delivered_to == ["mail"]
    assert send_mock.called


def test_email_outlook_scopes_accounts_by_thread_and_reports_ambiguity(repo):
    # The channel hands the sending thread to the Outlook token lookup, so a
    # thread bound to one mailbox sends from that mailbox; when several are
    # visible and nothing selects one, the picker's message is the error,
    # not a generic "no account".
    from nymeria.tools.auth_cache_utils import OAuthAccountSelectionError

    repo.create_destination(
        user_id="alice", name="mail", type="email_outlook",
        config={"to": "person@example.com"},
    )
    repo.create_profile(
        user_id="alice", name="default", destination_names=["mail"],
    )
    ctx = SendContext(user_id="alice", thread_id="t", settings=_settings())
    seen = {}

    def fake_token(user_id, account_id=None, *, thread_id=None):
        seen["thread_id"] = thread_id
        raise OAuthAccountSelectionError("Several Outlook accounts are connected: sales; beta.")

    with patch(
        "nymeria.tools.outlook_email.get_access_token", side_effect=fake_token,
    ), patch(
        "nymeria.core.notification_channels._send_with_egress_policy",
    ) as send_mock:
        result = dispatch_to_profile(
            message="hi", profile_name="default", ctx=ctx, repo=repo,
        )

    assert seen["thread_id"] == "t"
    assert result.delivered_to == []
    assert "Several Outlook accounts are connected" in result.errors["mail"]
    assert not send_mock.called


# ---------------------------------------------------------------------------
# email_outlook: several recipients, cc, reply-to and a sender footer
# (harness reports 2026-11-30 "notify cannot CC" and 2026-11-22 "replies to
# alerts reach the wrong thread")
# ---------------------------------------------------------------------------


def _send_outlook(repo, config, *, thread_id="agent-securityanalyst-1"):
    repo.create_destination(user_id="alice", name="mail", type="email_outlook", config=config)
    repo.create_profile(user_id="alice", name="default", destination_names=["mail"])
    ctx = SendContext(user_id="alice", thread_id=thread_id, settings=_settings())
    with patch(
        "nymeria.tools.outlook_email.get_access_token", return_value="tok",
    ), patch(
        "nymeria.core.notification_channels._send_with_egress_policy",
        return_value=MagicMock(status_code=202),
    ) as send_mock:
        result = dispatch_to_profile(message="Alert body", profile_name="default", ctx=ctx, repo=repo)
    return result, send_mock.call_args.kwargs["json"]["message"]


def test_email_outlook_sends_one_message_to_several_recipients_with_cc(repo):
    result, mail = _send_outlook(repo, {"to": "alex@x.com, owner@x.com", "cc": "jordan@x.com"})
    assert result.delivered_to == ["mail"]
    assert mail["toRecipients"] == [
        {"emailAddress": {"address": "alex@x.com"}},
        {"emailAddress": {"address": "owner@x.com"}},
    ]
    assert mail["ccRecipients"] == [{"emailAddress": {"address": "jordan@x.com"}}]
    assert "replyTo" not in mail


def test_email_outlook_single_address_behaves_as_before(repo):
    _, mail = _send_outlook(repo, {"to": "person@example.com"})
    assert mail["toRecipients"] == [{"emailAddress": {"address": "person@example.com"}}]
    assert "ccRecipients" not in mail


def test_email_outlook_reply_to_routes_replies(repo):
    _, mail = _send_outlook(repo, {"to": "a@x.com", "reply_to": "triage@x.com"})
    assert mail["replyTo"] == [{"emailAddress": {"address": "triage@x.com"}}]
    assert "they go to triage@x.com" in mail["body"]["content"]


def test_email_outlook_footer_names_the_sending_thread_and_says_replies_do_not_reach_it(repo):
    _, mail = _send_outlook(repo, {"to": "a@x.com"})
    content = mail["body"]["content"]
    assert content.startswith("Alert body")
    assert 'Sent by Nymeria thread "agent-securityanalyst-1"' in content
    assert "Replies to this email are not read by that thread" in content


def test_email_outlook_footer_without_a_thread_names_nymeria(repo):
    _, mail = _send_outlook(repo, {"to": "a@x.com"}, thread_id="")
    assert "(Sent by Nymeria. Replies to this email are not read" in mail["body"]["content"]


def test_email_outlook_footer_with_reply_to_names_where_replies_go(repo):
    _, mail = _send_outlook(repo, {"to": "a@x.com", "reply_to": "triage@x.com"})
    content = mail["body"]["content"]
    assert "Replies to this email are not read by that thread: they go to triage@x.com." in content
    assert "sending mailbox's inbox" not in content
