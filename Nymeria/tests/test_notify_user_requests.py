"""``@thread`` requests answered through ``notify`` (2026-12-01 pass).

A user who addresses a thread with ``@`` is not watching it. The chat route
records a request (``core/user_requests.py``) and the thread answers with
``notify(request_id=...)``, which goes back to the chat the request came
from. Every ``notify`` is labelled with the sending thread's name (plus its
id when the name is shared), behind the ``show_sender_label`` preference.

These tests drive the real store, label resolution, profile dispatch and
tool, and assert what was published, sent, or recorded.
"""

from __future__ import annotations

import importlib
import json
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest
from cryptography.fernet import Fernet

import nymeria.core.event_bus as event_bus
import nymeria.core.notification_destinations as nd
from nymeria.core import user_requests
from nymeria.core.accounts import AccountsRepo
from nymeria.core.mention import (
    MentionAmbiguity,
    MentionCandidate,
    ambiguity_message,
    mention_required_message,
    thread_label,
)
from nymeria.core.notification_channels import SendContext, dispatch_to_profile
from nymeria.core.notification_destinations import NotificationDestinationsRepo
from nymeria.core.thread_config import ThreadConfig, ThreadConfigManager
from nymeria.core.thread_metadata import ThreadMetadataManager
from nymeria.core.time_utils import utc_now
from nymeria.tools.notify import notify

notify_mod = importlib.import_module("nymeria.tools.notify")
dispatch_mod = importlib.import_module("nymeria.core.notification_dispatch")


# -- the request store ------------------------------------------------------


def _record(**overrides: str) -> user_requests.UserRequest:
    fields = {
        "user_id": "alice",
        "origin_thread_id": "telegram_111",
        "origin_platform": "telegram",
        "target_thread_id": "analyst",
    }
    fields.update(overrides)
    return user_requests.record_user_request(**fields)


def test_a_recorded_request_routes_only_its_own_user_and_thread() -> None:
    req = _record()
    assert req.id.startswith("ureq-")

    found, reason = user_requests.lookup_for(req.id, user_id="alice", thread_id="analyst")
    assert found is not None and reason == ""
    assert (found.origin_thread_id, found.origin_platform) == ("telegram_111", "telegram")

    other_thread, why = user_requests.lookup_for(req.id, user_id="alice", thread_id="other")
    assert other_thread is None and "not addressed to this thread" in why
    other_user, why = user_requests.lookup_for(req.id, user_id="bob", thread_id="analyst")
    assert other_user is None and "not addressed to this thread" in why


def test_the_same_request_id_routes_any_number_of_times() -> None:
    req = _record()
    for _ in range(3):
        found, _ = user_requests.lookup_for(req.id, user_id="alice", thread_id="analyst")
        assert found is not None


@pytest.mark.parametrize("bad", ["", "req-abc", "ureq-../../x", "ureq-nope"])
def test_unknown_or_malformed_ids_do_not_route(bad: str) -> None:
    found, why = user_requests.lookup_for(bad, user_id="alice", thread_id="analyst")
    assert found is None
    assert "unknown or expired" in why


def test_an_expired_request_does_not_route_and_is_removed() -> None:
    req = _record()
    path = user_requests._STORE.record_path(req.id)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["expires_at"] = (utc_now() - timedelta(seconds=1)).isoformat()
    path.write_text(json.dumps(record), encoding="utf-8")

    found, why = user_requests.lookup_for(req.id, user_id="alice", thread_id="analyst")

    assert found is None and "unknown or expired" in why
    assert not path.exists()


def test_the_request_block_names_the_id_and_the_one_rule() -> None:
    block = user_requests.format_user_request_block(_record())
    assert block.startswith("[User Request]")
    assert "Telegram" in block
    assert 'request_id="ureq-' in block
    assert "only what you send with the notify tool" in block


# -- notify gets bound on an @-addressed thread that lacks it ----------------


class _Tool(SimpleNamespace):
    pass


def _bind_agent(tmp_path: Path, monkeypatch, bound: List[str]):
    import nymeria.core.agent_graph as agent_graph

    manager = ThreadConfigManager(tmp_path)
    invalidated: List[str] = []
    agent = SimpleNamespace(
        thread_config_manager=manager,
        invalidate_thread_config_cache=invalidated.append,
    )
    monkeypatch.setattr(
        agent_graph,
        "select_tools_for_graph",
        lambda _agent, _user, thread_id, persist_evictions=True: (
            [_Tool(name=n) for n in bound], manager.get_config(thread_id),
        ),
    )
    return agent, manager, invalidated


def test_notify_is_bound_permanently_on_a_thread_that_turned_it_off(tmp_path, monkeypatch):
    agent, manager, invalidated = _bind_agent(tmp_path, monkeypatch, ["file_read"])
    manager.save_config(ThreadConfig(thread_id="analyst", disabled_tools=["notify", "bash_execute"]))

    assert user_requests.ensure_notify_bound(agent, "alice", "analyst") is True

    tc = manager.get_config("analyst")
    assert tc is not None
    assert "notify" in tc.enabled_tools
    assert tc.disabled_tools == ["bash_execute"]
    assert tc.temporary_tools == {}
    assert invalidated == ["analyst"]


def test_a_thread_that_has_notify_is_left_alone(tmp_path, monkeypatch):
    agent, manager, invalidated = _bind_agent(tmp_path, monkeypatch, ["notify"])
    manager.save_config(ThreadConfig(thread_id="analyst"))

    assert user_requests.ensure_notify_bound(agent, "alice", "analyst") is False

    tc = manager.get_config("analyst")
    assert tc is not None and tc.enabled_tools == []
    assert invalidated == []


# -- labels -----------------------------------------------------------------


def _label_world(tmp_path: Path):
    metadata = ThreadMetadataManager(tmp_path)
    accounts = AccountsRepo(tmp_path / "accounts.db")
    accounts.create_user("alice", "alice@example.com", "Alice")
    config = ThreadConfigManager(tmp_path)
    return metadata, accounts, config


def test_a_unique_label_shows_alone_and_a_shared_one_carries_the_id(tmp_path):
    metadata, accounts, config = _label_world(tmp_path)
    for tid, title in (("t-a", "New Chat"), ("t-b", "New Chat"), ("t-c", "Research")):
        accounts.claim_thread(tid, "alice")
        metadata.upsert_thread("alice", tid, title=title)
    accounts.claim_thread("analyst", "alice")
    metadata.upsert_thread("alice", "analyst", title="Old title")
    config.save_config(ThreadConfig(thread_id="analyst", callable=True, callable_name="SecurityAnalyst"))

    def display(tid: str) -> str:
        label = thread_label(
            tid, user_id="alice", thread_metadata_manager=metadata,
            accounts_repo=accounts, thread_config_manager=config,
        )
        assert label is not None
        return label.display

    assert display("t-c") == "Research"
    assert display("t-a") == "New Chat (t-a)"
    assert display("t-b") == "New Chat (t-b)"
    # The label is what @ resolves: the callable name, not the stale title.
    assert display("analyst") == "SecurityAnalyst"
    assert thread_label(
        "not-mine", user_id="alice", thread_metadata_manager=metadata,
        accounts_repo=accounts, thread_config_manager=config,
    ) is None


def test_an_ambiguous_mention_names_every_match_with_its_id_and_says_use_the_id():
    text = ambiguity_message(MentionAmbiguity(
        reference="New",
        candidates=(MentionCandidate("t-a", "New Chat"), MentionCandidate("t-b", "New Chat")),
    ))
    assert "New Chat (t-a)" in text and "New Chat (t-b)" in text
    assert "Nothing was sent" in text
    assert "@t-a" in text


def test_mention_required_copy_says_what_was_wrong():
    assert "must start with @" in mention_required_message("hello there")
    assert "No thread of yours matches @Nope" in mention_required_message("@Nope hi")
    assert "Write your message after" in mention_required_message("@Analyst")


# -- labels through profile dispatch ----------------------------------------


@pytest.fixture()
def destinations(tmp_path: Path, monkeypatch) -> NotificationDestinationsRepo:
    monkeypatch.setenv("NYMERIA_SECRETS_KEY", Fernet.generate_key().decode())
    return NotificationDestinationsRepo(tmp_path / "accounts.db")


def _settings(**overrides: Any) -> SimpleNamespace:
    base = {"telegram_bot_token": None, "telegram_default_chat_id": None, "fcm_enabled": False}
    base.update(overrides)
    return SimpleNamespace(**base)


def test_a_webhook_destination_gets_the_label_as_the_first_line(destinations):
    destinations.create_destination(
        user_id="alice", name="hook", type="webhook", config={"url": "https://example.com/h"},
    )
    destinations.create_profile(user_id="alice", name="default", destination_names=["hook"])
    sent: List[Dict[str, Any]] = []

    def _post(method, url, **kwargs):
        sent.append(kwargs["json"])
        return MagicMock(status_code=200)

    with patch("nymeria.core.notification_channels._send_with_egress_policy", _post):
        for label in ("SecurityAnalyst", ""):
            dispatch_to_profile(
                message="body text", profile_name="default", repo=destinations,
                ctx=SendContext(user_id="alice", thread_id="analyst",
                                settings=_settings(), sender_label=label),
            )

    assert sent[0]["message"] == "[SecurityAnalyst]\nbody text"
    assert sent[1]["message"] == "body text"


def test_the_email_footer_names_the_label_and_the_id(destinations, monkeypatch):
    import nymeria.core.notification_channels as channels

    destinations.create_destination(
        user_id="alice", name="mail", type="email_outlook", config={"to": "a@example.com"},
    )
    destinations.create_profile(user_id="alice", name="default", destination_names=["mail"])
    monkeypatch.setattr("nymeria.tools.outlook_email.get_access_token", lambda *a, **k: "token")
    bodies: List[str] = []

    def _post(method, url, **kwargs):
        bodies.append(kwargs["json"]["message"]["body"]["content"])
        return MagicMock(status_code=202)

    monkeypatch.setattr(channels, "_send_with_egress_policy", _post)
    for label in ("SecurityAnalyst", ""):
        dispatch_to_profile(
            message="body text", profile_name="default", repo=destinations,
            ctx=SendContext(user_id="alice", thread_id="analyst",
                            settings=_settings(), sender_label=label),
        )

    assert len(bodies) == 2, bodies
    assert bodies[0].startswith("body text\n\n(Sent by Nymeria thread \"SecurityAnalyst\" (analyst).")
    assert bodies[1].startswith("body text\n\n(Sent by Nymeria thread \"analyst\".")


# -- Telegram routes ---------------------------------------------------------


@pytest.fixture()
def tg_world(tmp_path: Path, monkeypatch):
    from nymeria.core import chat_bindings as chat_bindings_module
    from nymeria.core.chat_bindings import ChatBindingsRepo

    monkeypatch.setenv("NYMERIA_SECRETS_KEY", Fernet.generate_key().decode())
    db = tmp_path / "accounts.db"
    monkeypatch.setattr(chat_bindings_module, "_default_db_path", lambda: db)
    monkeypatch.setitem(sys.modules, "nymeria.core.agent",
                        SimpleNamespace(get_current_agent=lambda: None))
    accounts = AccountsRepo(db)
    accounts.create_user("alice", "alice@test.com", "Alice")
    destinations = NotificationDestinationsRepo(db)
    destinations.create_destination(user_id="alice", name="tg", type="telegram", config={})
    destinations.create_profile(user_id="alice", name="default", destination_names=["tg"])
    published: List[Dict[str, Any]] = []
    monkeypatch.setattr(event_bus, "publish_autonomous_event", lambda **kw: published.append(kw))
    direct: List[str] = []
    monkeypatch.setattr(dispatch_mod, "send_telegram_default",
                        lambda message, settings: direct.append(message) or "Sent to Telegram (message_id: 1)")
    return SimpleNamespace(accounts=accounts, bindings=ChatBindingsRepo(db),
                           destinations=destinations, published=published, direct=direct)


def _tg_send(world, *, thread_id: str, label: str, **settings: Any):
    return dispatch_to_profile(
        message="body text", profile_name="default", repo=world.destinations,
        ctx=SendContext(user_id="alice", thread_id=thread_id,
                        settings=_settings(**settings), sender_label=label),
    )


def test_the_owner_dm_fallback_carries_the_label_as_event_fields(tg_world):
    tg_world.accounts.link_platform("telegram", "111", "alice")

    result = _tg_send(tg_world, thread_id="analyst", label="SecurityAnalyst", telegram_bot_token="x")

    assert result.delivered_to == ["tg"]
    (event,) = tg_world.published
    assert event["thread_id"] == "telegram_111"
    assert event["data"]["message"] == "body text"
    assert event["data"]["sender_label"] == "SecurityAnalyst"
    assert event["data"]["sender_thread_id"] == "analyst"


def test_an_unlabelled_send_keeps_the_old_event_shape(tg_world):
    tg_world.accounts.link_platform("telegram", "111", "alice")

    _tg_send(tg_world, thread_id="analyst", label="", telegram_bot_token="x")

    (event,) = tg_world.published
    assert set(event["data"]) == {"message", "summary"}


def test_the_senders_own_chat_gets_no_label(tg_world):
    tg_world.bindings.create_thread_binding(
        thread_id="analyst", provider="telegram", platform_chat_id="111", user_id="alice",
    )

    _tg_send(tg_world, thread_id="analyst", label="SecurityAnalyst")

    (event,) = tg_world.published
    assert event["thread_id"] == "analyst"
    assert set(event["data"]) == {"message", "summary"}


def test_an_explicit_chat_gets_the_label_on_the_first_line(tg_world):
    _tg_send(tg_world, thread_id="analyst", label="SecurityAnalyst",
             telegram_bot_token="x", telegram_default_chat_id="999")

    assert tg_world.direct == ["[SecurityAnalyst]\nbody text"]
    assert tg_world.published == []


# -- explicit-chat sends are split under Telegram's limit --------------------


def test_split_keeps_short_text_whole_and_cuts_long_text_on_breaks():
    assert dispatch_mod.split_telegram_text("short") == ["short"]
    para = "x" * 3000
    parts = dispatch_mod.split_telegram_text(f"{para}\n\n{para}\n\n{para}")
    assert parts == [para, para, para]
    hard = dispatch_mod.split_telegram_text("y" * 9000)
    assert [len(p) for p in hard] == [4000, 4000, 1000]


def test_a_long_explicit_chat_send_goes_out_in_parts(monkeypatch):
    posted: List[str] = []

    class _Client:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, json):
            posted.append(json["text"])
            return MagicMock(status_code=200, json=lambda: {"ok": True, "result": {"message_id": len(posted)}})

    monkeypatch.setattr(dispatch_mod.httpx, "Client", _Client)
    text = ("line of text\n" * 700).strip()
    assert len(text) > 4096

    result = dispatch_mod.send_telegram_default(
        text, SimpleNamespace(telegram_bot_token="t", telegram_default_chat_id="1"),
    )

    assert len(posted) == 3
    assert all(len(p) <= 4096 for p in posted)
    assert "".join(posted).replace("\n", "") == text.replace("\n", "")
    assert result.startswith("Sent to Telegram in 3 parts")


# -- the notify tool ---------------------------------------------------------


@pytest.fixture()
def notify_env(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("NYMERIA_SECRETS_KEY", Fernet.generate_key().decode())
    nd.reset_destinations_repo_for_tests()
    repo = NotificationDestinationsRepo(tmp_path / "accounts.db")
    monkeypatch.setattr(nd, "_repo", repo)
    settings = SimpleNamespace(
        data_dir=tmp_path, telegram_bot_token=None, telegram_default_chat_id=None,
        discord_webhook_url=None, slack_webhook_url=None, teams_team_id=None,
        teams_channel_id=None, teams_account_id=None, fcm_enabled=False,
    )
    monkeypatch.setattr(notify_mod, "get_settings", lambda: settings)

    from nymeria.core.notifications import NotificationStore
    import nymeria.core.notifications as notifications_mod

    store = NotificationStore(tmp_path)
    monkeypatch.setattr(notifications_mod, "_notification_store", store)

    metadata = ThreadMetadataManager(tmp_path)
    accounts = AccountsRepo(tmp_path / "accounts-users.db")
    accounts.create_user("alice", "alice@example.com", "Alice")
    for tid, title in (("analyst", "Analyst"), ("telegram_111", "DM")):
        accounts.claim_thread(tid, "alice")
        metadata.upsert_thread("alice", tid, title=title)
    thread_config_manager = MagicMock()
    thread_config_manager.get_config.return_value = SimpleNamespace(
        in_app_notification_level="notify_only", notification_profile=None,
        callable=False,
    )
    prefs: Dict[str, Any] = {"default_profile": "default", "show_sender_label": True}
    profile_manager = MagicMock()
    profile_manager.get_profile.return_value = SimpleNamespace(
        get_notification_preferences=lambda: dict(prefs),
    )
    agent = SimpleNamespace(
        thread_config_manager=thread_config_manager, profile_manager=profile_manager,
        thread_metadata_manager=metadata, accounts_repo=accounts,
    )
    import nymeria.core.agent as agent_mod

    monkeypatch.setattr(agent_mod, "get_current_agent", lambda: agent)
    published: List[Dict[str, Any]] = []
    monkeypatch.setattr(event_bus, "publish_autonomous_event", lambda **kw: published.append(kw))

    repo.create_destination(user_id="alice", name="hook", type="webhook",
                            config={"url": "https://example.com/h"})
    repo.create_profile(user_id="alice", name="default", destination_names=["hook"])
    hooked: List[Dict[str, Any]] = []

    def _post(method, url, **kwargs):
        hooked.append(kwargs["json"])
        return MagicMock(status_code=200)

    monkeypatch.setattr("nymeria.core.notification_channels._send_with_egress_policy", _post)
    return SimpleNamespace(store=store, published=published, hooked=hooked, prefs=prefs)


def _notify(thread_id: str = "analyst", **args: Any) -> str:
    return notify.invoke(
        {"message": "done: 3 findings", **args},
        config={"configurable": {"user_id": "alice", "thread_id": thread_id}},
    )


def test_notify_with_a_request_id_answers_in_the_origin_chat_not_the_profile(notify_env):
    req = _record(origin_thread_id="telegram_111", origin_platform="telegram")

    result = _notify(request_id=req.id)

    assert result.startswith("[Success]: delivered to Telegram chat")
    assert notify_env.hooked == []  # the profile was not used
    bus = [e for e in notify_env.published if not e["data"].get("in_app_only")]
    assert len(bus) == 1
    assert bus[0]["thread_id"] == "telegram_111"
    assert bus[0]["data"]["message"] == "done: 3 findings"
    assert bus[0]["data"]["sender_label"] == "Analyst"
    assert bus[0]["data"]["sender_thread_id"] == "analyst"
    rows = notify_env.store.get_all("alice")
    assert [(r.thread_id, r.summary) for r in rows] == [("telegram_111", "[Analyst]\ndone: 3 findings")]


def test_a_desktop_origin_is_answered_in_the_in_app_feed(notify_env):
    req = _record(origin_thread_id="desk-1", origin_platform="")

    result = _notify(request_id=req.id)

    assert result.startswith("[Success]: delivered to in-app feed")
    assert notify_env.hooked == []
    assert [e for e in notify_env.published if not e["data"].get("in_app_only")] == []
    rows = notify_env.store.get_all("alice")
    assert [(r.thread_id, r.summary) for r in rows] == [("desk-1", "[Analyst]\ndone: 3 findings")]


def test_a_request_reply_is_labelled_even_with_the_preference_off(notify_env):
    notify_env.prefs["show_sender_label"] = False
    req = _record()

    _notify(request_id=req.id)

    (bus,) = [e for e in notify_env.published if not e["data"].get("in_app_only")]
    assert bus["data"]["sender_label"] == "Analyst"


@pytest.mark.parametrize("which", ["unknown", "other-thread"])
def test_a_request_id_that_does_not_route_falls_back_to_the_profile(notify_env, which):
    rid = "ureq-000000000000" if which == "unknown" else _record(target_thread_id="someone-else").id

    result = _notify(request_id=rid)

    assert result.startswith("[Note]: request_id")
    assert "went through the notification profile instead" in result
    assert "[Success]: delivered to hook" in result
    assert [h["message"] for h in notify_env.hooked] == ["[Analyst]\ndone: 3 findings"]


def test_notify_without_a_request_id_is_labelled_through_the_profile(notify_env):
    result = _notify()

    assert result == "[Success]: delivered to hook"
    assert [h["message"] for h in notify_env.hooked] == ["[Analyst]\ndone: 3 findings"]
    (row,) = notify_env.store.get_all("alice")
    assert row.summary == "[Analyst]\ndone: 3 findings"


def test_the_label_preference_off_restores_the_unlabelled_message(notify_env):
    notify_env.prefs["show_sender_label"] = False

    _notify()

    assert [h["message"] for h in notify_env.hooked] == ["done: 3 findings"]
    (row,) = notify_env.store.get_all("alice")
    assert row.summary == "done: 3 findings"


def test_the_notify_description_carries_the_writing_and_reply_guidance():
    doc = notify.description
    assert "Message the user" in doc
    assert "Lead with the point" in doc
    assert "bullet points" in doc
    assert "full picture at a high level" in doc
    assert "no hard length" in doc
    assert "do not sign it" in doc
    assert "[User Request]" in doc and "request_id" in doc
    assert "request_id" in notify.args


def test_the_sweep_removes_expired_keys_and_keeps_live_ones() -> None:
    live = _record()
    stale = _record(target_thread_id="old")
    path = user_requests._STORE.record_path(stale.id)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["expires_at"] = (utc_now() - timedelta(seconds=1)).isoformat()
    path.write_text(json.dumps(record), encoding="utf-8")

    assert user_requests.sweep_expired() == 1

    assert not path.exists()
    assert user_requests.lookup(live.id) is not None

