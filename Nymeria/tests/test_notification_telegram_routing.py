"""Telegram notification routing in every process shape (2026-10-19 incident).

A trigger's owner alert was sent from the Docker WORKER (no in-process
agent) for a thread with no Telegram route, with no default chat id set: the
route check could not see bindings without an agent, and nothing fell back
to the owner's own chat, so the "[TRIGGER PAUSED]" alert reached nobody and
the trigger stayed paused for a month. These tests drive the real profile
dispatch over a real ``accounts.db`` and assert what was published or sent.

Skipped edges, named: what happens after the bus. "Queued" means published,
the same best-effort contract as a thread's own Telegram route, so a stopped
bot, a never-started shared-bot DM, or a DM thread whose Telegram autonomous
delivery is ``off`` still reads as delivered here; the bot side owns those.
Two Telegram destinations in one profile that both fall back send twice.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from cryptography.fernet import Fernet

import nymeria.core.event_bus as event_bus
import nymeria.core.notification_dispatch as dispatch_module
from nymeria.core import chat_bindings as chat_bindings_module
from nymeria.core.accounts import AccountsRepo
from nymeria.core.chat_bindings import ChatBindingsRepo, get_chat_bindings_repo
from nymeria.core.notification_channels import SendContext, dispatch_to_profile
from nymeria.core.notification_destinations import NotificationDestinationsRepo


def _settings(**overrides: Any) -> SimpleNamespace:
    defaults = {
        "telegram_bot_token": None,
        "telegram_default_chat_id": None,
        "fcm_enabled": False,
        "data_dir": "/tmp/test-data",
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """One accounts.db shared by accounts, bindings and destinations, with
    no live agent (the Docker worker's shape) and the bus/direct sender
    captured."""
    monkeypatch.setenv("NYMERIA_SECRETS_KEY", Fernet.generate_key().decode())
    db = tmp_path / "accounts.db"
    # conftest already points the agent-less repo here; keep it explicit.
    monkeypatch.setattr(chat_bindings_module, "_default_db_path", lambda: db)
    monkeypatch.setitem(
        sys.modules,
        "nymeria.core.agent",
        SimpleNamespace(get_current_agent=lambda: None),
    )

    accounts = AccountsRepo(db)
    for uid in ("alice", "bob"):
        accounts.create_user(uid, f"{uid}@test.com", uid.title())
    bindings = ChatBindingsRepo(db)
    destinations = NotificationDestinationsRepo(db)
    for uid in ("alice", "bob"):
        destinations.create_destination(
            user_id=uid, name="tg", type="telegram", config={},
        )
        destinations.create_profile(
            user_id=uid, name="default", destination_names=["tg"],
        )

    published: List[Dict[str, Any]] = []
    monkeypatch.setattr(
        event_bus,
        "publish_autonomous_event",
        lambda **kwargs: published.append(kwargs),
    )
    direct: List[Dict[str, Any]] = []

    def _fake_direct(message: str, settings: Any) -> str:
        direct.append(
            {"message": message, "chat_id": settings.telegram_default_chat_id}
        )
        return "Sent to Telegram (message_id: 1)"

    monkeypatch.setattr(dispatch_module, "send_telegram_default", _fake_direct)
    return SimpleNamespace(
        db=db,
        accounts=accounts,
        bindings=bindings,
        destinations=destinations,
        published=published,
        direct=direct,
    )


def _send(world: SimpleNamespace, *, user_id: str, thread_id: str, **settings: Any):
    ctx = SendContext(user_id=user_id, thread_id=thread_id, settings=_settings(**settings))
    return dispatch_to_profile(
        message="[TRIGGER PAUSED] inbox watcher stopped",
        profile_name="default",
        ctx=ctx,
        repo=world.destinations,
    )


def _published_threads(world: SimpleNamespace) -> List[str]:
    return [event["thread_id"] for event in world.published]


# -- B1: a bound thread routes with no agent in the process -----------------


def test_bound_thread_routes_without_an_agent(world):
    world.bindings.create_thread_binding(
        thread_id="useragent", provider="telegram",
        platform_chat_id="111", user_id="alice",
    )

    result = _send(world, user_id="alice", thread_id="useragent")

    assert result.delivered_to == ["tg"]
    assert result.errors == {}
    assert _published_threads(world) == ["useragent"]
    event = world.published[0]
    assert event["event_type"] == "notification"
    assert event["user_id"] == "alice"
    assert event["data"]["message"] == "[TRIGGER PAUSED] inbox watcher stopped"


# -- B2/B3: an unrouted thread falls back to the owner's own chat -----------


def test_unrouted_thread_falls_back_to_the_owners_bound_dm(world):
    world.accounts.link_platform("telegram", "111", "alice")
    world.bindings.create_thread_binding(
        thread_id="useragent", provider="telegram",
        platform_chat_id="111", user_id="alice",
    )

    result = _send(world, user_id="alice", thread_id="outlook-agent")

    assert result.delivered_to == ["tg"]
    assert _published_threads(world) == ["useragent"]
    assert world.direct == []


def test_without_a_dm_binding_the_shared_bots_per_sender_thread_is_used(world):
    world.accounts.link_platform("telegram", "111", "alice")

    result = _send(
        world, user_id="alice", thread_id="outlook-agent", telegram_bot_token="tok",
    )

    assert result.delivered_to == ["tg"]
    assert _published_threads(world) == ["telegram_111"]


def test_the_per_sender_thread_needs_the_shared_bot(world):
    """Only the shared bot serves ``telegram_<id>``: without its token a
    queued event would be dropped, so the send must not claim delivery."""
    world.accounts.link_platform("telegram", "111", "alice")

    result = _send(world, user_id="alice", thread_id="outlook-agent")

    assert result.delivered_to == []
    assert "not configured" in result.errors["tg"]
    assert world.published == []


def test_an_account_shared_by_two_telegram_users_gets_no_guess(world):
    """Two people linked to one account (a shared owner account): either
    choice would send one person's alerts to the other, so no fallback."""
    world.accounts.link_platform("telegram", "111", "alice")
    world.accounts.link_platform("telegram", "112", "alice")
    world.bindings.create_thread_binding(
        thread_id="dm-111", provider="telegram",
        platform_chat_id="111", user_id="alice",
    )
    world.bindings.create_thread_binding(
        thread_id="dm-112", provider="telegram",
        platform_chat_id="112", user_id="alice",
    )

    result = _send(
        world, user_id="alice", thread_id="outlook-agent", telegram_bot_token="tok",
    )

    assert result.delivered_to == []
    assert "not configured" in result.errors["tg"]
    assert world.published == []


def test_a_relinked_identity_never_reaches_the_previous_owners_thread(world):
    """Chat 222 was alice's DM (her binding stays), then the Telegram user
    re-linked to bob. Neither account's alert may use the other's thread."""
    world.bindings.create_thread_binding(
        thread_id="alice-old-dm", provider="telegram",
        platform_chat_id="222", user_id="alice",
    )
    world.accounts.link_platform("telegram", "222", "bob")

    alice = _send(
        world, user_id="alice", thread_id="outlook-agent", telegram_bot_token="tok",
    )
    assert alice.delivered_to == []
    assert world.published == []

    bob = _send(world, user_id="bob", thread_id="bob-trigger", telegram_bot_token="tok")
    assert bob.delivered_to == ["tg"]
    assert _published_threads(world) == ["telegram_222"]


def test_a_dm_served_by_an_enabled_user_owned_bot_is_used(world):
    world.accounts.link_platform("telegram", "111", "alice")
    own_bot = world.bindings.register_user_telegram_bot(
        owner_user_id="alice", bot_username="AliceBot", bot_token_ciphertext="opaque",
    )
    world.bindings.create_thread_binding(
        thread_id="useragent", provider="telegram",
        platform_chat_id="111", user_id="alice",
        user_telegram_bot_id=own_bot.id,
    )

    result = _send(world, user_id="alice", thread_id="outlook-agent")

    assert result.delivered_to == ["tg"]
    assert _published_threads(world) == ["useragent"]


def test_a_dm_served_by_a_disabled_user_owned_bot_is_skipped(world):
    """No process serves a disabled bot's chats, so its binding would swallow
    the alert: the shared bot's per-sender thread is used instead, or none."""
    world.accounts.link_platform("telegram", "111", "alice")
    own_bot = world.bindings.register_user_telegram_bot(
        owner_user_id="alice", bot_username="AliceBot", bot_token_ciphertext="opaque",
    )
    # No repo verb disables a bot (the owner deletes it, an operator flips
    # the column); the supervisor runs only enabled ones.
    with sqlite3.connect(world.db) as conn:
        conn.execute("UPDATE user_telegram_bots SET enabled = 0 WHERE id = ?", (own_bot.id,))
    world.bindings.create_thread_binding(
        thread_id="useragent", provider="telegram",
        platform_chat_id="111", user_id="alice",
        user_telegram_bot_id=own_bot.id,
    )

    without_shared_bot = _send(world, user_id="alice", thread_id="outlook-agent")
    assert without_shared_bot.delivered_to == []
    assert world.published == []

    _send(world, user_id="alice", thread_id="outlook-agent", telegram_bot_token="tok")
    assert _published_threads(world) == ["telegram_111"]


# -- B4: an explicit default chat still wins --------------------------------


@pytest.mark.parametrize("where", ["destination", "setting"])
def test_an_explicit_default_chat_wins_over_the_own_chat_fallback(world, where):
    world.accounts.link_platform("telegram", "111", "alice")
    world.bindings.create_thread_binding(
        thread_id="useragent", provider="telegram",
        platform_chat_id="111", user_id="alice",
    )
    settings: Dict[str, Any] = {"telegram_bot_token": "tok"}
    if where == "destination":
        dest = world.destinations.get_destination_by_name(user_id="alice", name="tg")
        world.destinations.update_destination(
            dest_id=dest.id, user_id="alice", config={"chat_id": "999"},
        )
    else:
        settings["telegram_default_chat_id"] = "999"

    result = _send(world, user_id="alice", thread_id="outlook-agent", **settings)

    assert result.delivered_to == ["tg"]
    assert [d["chat_id"] for d in world.direct] == ["999"]
    assert world.published == []


# -- B5/B6: never another account's chat, never a group ---------------------


def test_another_accounts_chat_is_never_used(world):
    world.accounts.link_platform("telegram", "222", "bob")
    world.bindings.create_thread_binding(
        thread_id="bob-dm", provider="telegram",
        platform_chat_id="222", user_id="bob",
    )

    result = _send(
        world, user_id="alice", thread_id="outlook-agent", telegram_bot_token="tok",
    )

    assert result.delivered_to == []
    assert "not configured" in result.errors["tg"]
    assert world.published == []


def test_a_group_the_owner_bound_is_never_the_dm_fallback(world):
    world.accounts.link_platform("telegram", "111", "alice")
    world.bindings.create_thread_binding(
        thread_id="team-group", provider="telegram",
        platform_chat_id="-100500", user_id="alice",
    )

    without_shared_bot = _send(world, user_id="alice", thread_id="outlook-agent")
    assert without_shared_bot.delivered_to == []
    assert world.published == []

    _send(world, user_id="alice", thread_id="outlook-agent", telegram_bot_token="tok")
    assert _published_threads(world) == ["telegram_111"]


# -- B7: nothing to route to keeps the truthful error ----------------------


def test_no_linked_identity_and_no_chat_keeps_the_not_configured_error(world):
    result = _send(
        world, user_id="alice", thread_id="outlook-agent", telegram_bot_token="tok",
    )

    assert result.delivered_to == []
    assert result.errors["tg"] == "Telegram not configured (chat_id or bot_token missing)"
    assert world.published == []


# -- B9 and the queue outcome ----------------------------------------------


def test_a_lookup_fault_never_raises_out_of_the_send(world, monkeypatch):
    def _broken():
        raise RuntimeError("accounts.db unreadable")

    monkeypatch.setattr(chat_bindings_module, "get_chat_bindings_repo", _broken)

    result = _send(
        world, user_id="alice", thread_id="outlook-agent", telegram_bot_token="tok",
    )

    assert result.delivered_to == []
    assert "not configured" in result.errors["tg"]


def test_a_failed_queue_is_an_error_not_a_delivery(world, monkeypatch):
    """The publish helper's own except branch (an import or serialization
    fault before the bus) used to be recorded as a delivery. The buses
    themselves swallow transport faults, so this is the narrow case."""
    world.bindings.create_thread_binding(
        thread_id="useragent", provider="telegram",
        platform_chat_id="111", user_id="alice",
    )

    def _bus_down(**_kwargs):
        raise ConnectionError("redis down")

    monkeypatch.setattr(event_bus, "publish_autonomous_event", _bus_down)

    result = _send(world, user_id="alice", thread_id="useragent")

    assert result.delivered_to == []
    assert "redis down" in result.errors["tg"]


# -- the accessor itself -----------------------------------------------------


def test_the_accessor_prefers_a_live_agents_repo(monkeypatch):
    agent_repo = object()
    agent = SimpleNamespace(chat_bindings_repo=agent_repo)
    monkeypatch.setitem(
        sys.modules,
        "nymeria.core.agent",
        SimpleNamespace(get_current_agent=lambda: agent),
    )

    assert get_chat_bindings_repo() is agent_repo


def test_the_accessor_builds_one_shared_repo_without_an_agent(tmp_path, monkeypatch):
    db = tmp_path / "worker-accounts.db"
    monkeypatch.setattr(chat_bindings_module, "_default_db_path", lambda: db)
    monkeypatch.delitem(sys.modules, "nymeria.core.agent", raising=False)

    first = get_chat_bindings_repo()

    assert isinstance(first, ChatBindingsRepo)
    assert first.db_path == db
    assert get_chat_bindings_repo() is first


# -- the incident path, end to end -------------------------------------------


def test_owner_alert_from_an_unbound_thread_reaches_the_owners_chat(
    world, tmp_path, monkeypatch
):
    """The 2026-10-19 shape: the trigger policy's alert, sent with no agent in
    the process, for a thread with no Telegram route, through the AUTO-SEEDED
    ``telegram-default`` destination (``chat_id: ""``) and no default chat."""
    import nymeria.core.notification_destinations as destinations_module
    import nymeria.core.notifications as notifications_module
    from nymeria.core.notification_dispatch import send_owner_alert
    from nymeria.core.notifications import NotificationStore

    world.accounts.create_user("owner", "owner@test.com", "Owner")
    world.accounts.link_platform("telegram", "5551234567", "owner")
    world.bindings.create_thread_binding(
        thread_id="useragent", provider="telegram",
        platform_chat_id="5551234567", user_id="owner",
    )
    monkeypatch.setattr(destinations_module, "_repo", world.destinations)
    store = NotificationStore(tmp_path)
    monkeypatch.setattr(notifications_module, "_notification_store", store)
    message = '[TRIGGER PAUSED] Trigger "Inbox watcher" (6f92a575) stopped.'

    send_owner_alert(
        message,
        _settings(telegram_bot_token="tok", telegram_default_chat_id=""),
        user_id="owner",
        thread_id="outlook-agent",
        task_id="trigger-6f92a575",
    )

    seeded = world.destinations.get_destination_by_name(
        user_id="owner", name="telegram-default",
    )
    assert seeded is not None and seeded.config.get("chat_id") == ""
    telegram_events = [
        e for e in world.published
        if e["event_type"] == "notification" and e["thread_id"] == "useragent"
    ]
    assert [e["data"]["message"] for e in telegram_events] == [message]
    [row] = store.get_all("owner")
    assert row.delivered_to == ["telegram-default"]
    assert row.errors in ({}, None)


# -- the worker's cold import order ------------------------------------------


def test_route_check_works_when_nothing_imported_accounts_first(tmp_path):
    """The Docker worker never imports ``core.accounts`` before the route
    check does, and ``accounts`` re-exported ``chat_bindings`` names at its
    bottom: importing ``chat_bindings`` first raised a circular ImportError,
    which the never-raise guard turned into "no route" (measured live on the
    worker, 2026-11-19, after the first fix shipped). Every in-process test
    imports ``accounts`` first, so only a fresh interpreter sees the order."""
    import os
    import subprocess

    from nymeria.core.accounts import AccountsRepo

    data = tmp_path / "data"
    data.mkdir()
    db = data / "accounts.db"
    AccountsRepo(db).create_user("owner", "owner@test.com", "Owner")
    ChatBindingsRepo(db).create_thread_binding(
        thread_id="useragent", provider="telegram",
        platform_chat_id="111", user_id="owner",
    )
    code = (
        "import sys\n"
        "from nymeria.core.notification_dispatch import thread_has_telegram_route\n"
        "print('PRELOADED:', 'nymeria.core.accounts' in sys.modules)\n"
        "print('ROUTE:', thread_has_telegram_route('useragent'))\n"
    )
    env = dict(os.environ)
    env["NYMERIA_PROJECT_ROOT"] = str(tmp_path)
    env["NYMERIA_DATA_DIR"] = str(data)
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert "PRELOADED: False" in result.stdout, result.stdout
    assert "ROUTE: True" in result.stdout, result.stdout + result.stderr
