"""Notify subject lines (2026-11-10, intake "notify email uses the entire
message text as the subject").

The email channel used the whole first line (up to 200 characters) as the
subject, so a one-paragraph notify produced a subject that was the message.
These tests pin the contract from the plan: a short derived subject or a
caller-supplied one on email (full text always in the body), the caller's
subject as the first line on every other surface, and byte-identical
behaviour everywhere else when no subject is given. Every assertion reads
what actually left the process: the Graph sendMail payload, the webhook
JSON, the text a registered channel received, the in-app row.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from cryptography.fernet import Fernet

import nymeria.core.notification_channels as nc
import nymeria.core.notification_destinations as nd
import nymeria.core.notifications as notifications_mod
from nymeria.core.notification_channels import SendResult, _BaseChannel
from nymeria.core.notification_destinations import NotificationDestinationsRepo
from nymeria.core.notifications import NotificationStore

notify_mod = importlib.import_module("nymeria.tools.notify")
dispatch_mod = importlib.import_module("nymeria.core.notification_dispatch")

PREFIX = "[Nymeria Ops]"


def _message_part(mail: dict) -> str:
    """The email body up to the sender footer every Outlook alert ends with
    (2026-12-01); the message itself must still arrive whole and unchanged."""
    content = mail["body"]["content"]
    message, sep, footer = content.rpartition("\n\n(Sent by Nymeria")
    assert sep and footer.endswith("Message the thread directly to answer it.)"), content
    return message


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setenv("NYMERIA_SECRETS_KEY", Fernet.generate_key().decode())
    nd.reset_destinations_repo_for_tests()
    repo = NotificationDestinationsRepo(tmp_path / "accounts.db")
    monkeypatch.setattr(nd, "_repo", repo)

    settings = SimpleNamespace(
        data_dir=tmp_path,
        telegram_bot_token=None,
        telegram_default_chat_id=None,
        discord_webhook_url=None,
        slack_webhook_url=None,
        teams_team_id=None,
        teams_channel_id=None,
        teams_account_id=None,
        fcm_enabled=False,
    )
    monkeypatch.setattr(notify_mod, "get_settings", lambda: settings)

    store = NotificationStore(tmp_path)
    monkeypatch.setattr(notifications_mod, "_notification_store", store)

    thread_config_manager = MagicMock()
    thread_config_manager.get_config.return_value = SimpleNamespace(
        in_app_notification_level="notify_only", notification_profile=None,
    )
    profile = SimpleNamespace(get_notification_preferences=lambda: {})
    profile_manager = MagicMock()
    profile_manager.get_profile.return_value = profile
    agent = SimpleNamespace(
        thread_config_manager=thread_config_manager, profile_manager=profile_manager,
    )
    import nymeria.core.agent as agent_mod

    monkeypatch.setattr(agent_mod, "get_current_agent", lambda: agent)

    # Every outbound HTTP send is captured; Graph token lookups succeed.
    sends: list[dict[str, Any]] = []

    def fake_send(method, url, headers=None, json=None, timeout=None):
        sends.append({"method": method, "url": url, "json": json})
        return MagicMock(status_code=202 if "sendMail" in url else 200)

    monkeypatch.setattr(nc, "_send_with_egress_policy", fake_send)
    monkeypatch.setattr(
        "nymeria.tools.outlook_email.get_access_token",
        lambda user_id, account_id=None, *, thread_id=None: "tok",
    )
    return SimpleNamespace(repo=repo, store=store, settings=settings, sends=sends)


def _email_profile(env, *, prefix: str = PREFIX, extra: tuple[str, ...] = ()) -> None:
    env.repo.create_destination(
        user_id="alice", name="mail", type="email_outlook",
        config={"to": "owner@example.com", "subject_prefix": prefix},
    )
    env.repo.create_profile(
        user_id="alice", name="default", destination_names=["mail", *extra],
    )


def _notify(message: str, **kwargs) -> str:
    return notify_mod.notify.invoke(
        {"message": message, **kwargs},
        config={"configurable": {"user_id": "alice", "thread_id": "t1"}},
    )


def _mail(env) -> dict[str, Any]:
    mails = [s["json"]["message"] for s in env.sends if s["url"].endswith("/me/sendMail")]
    assert len(mails) == 1
    return mails[0]


def _core(subject: str) -> str:
    """The subject without the destination prefix (asserting it is there once)."""
    assert subject.startswith(PREFIX + " ")
    assert subject.count(PREFIX) == 1
    return subject[len(PREFIX) + 1:]


# ── 14: a long single paragraph gets a short subject, full body ────────────

FIRST_SENTENCE = "Weekly sales summary for the week ending 7 November is ready."
FILLER = (
    " Seventeen quotes went out, four orders landed, and two customers are"
    " still waiting on Acme lead times that the distributor has not yet"
    " confirmed in writing, so those threads stay open."
)


def _paragraph(lead: str) -> str:
    text = lead
    while len(text) < 500:
        text += FILLER
    return text[:500]


def test_long_paragraph_subject_cuts_at_a_sentence_end_and_body_is_whole(env) -> None:
    assert 40 <= len(FIRST_SENTENCE) <= 80  # precondition: a sentence end in range
    message = _paragraph(FIRST_SENTENCE)
    assert "\n" not in message and len(message) == 500
    _email_profile(env)

    _notify(message)

    mail = _mail(env)
    assert _core(mail["subject"]) == FIRST_SENTENCE
    assert _message_part(mail) == message


def test_long_paragraph_without_a_sentence_end_cuts_at_a_word_with_ellipsis(env) -> None:
    lead = (
        "Checked forty two open quotes across the sales inbox and found three"
        " customers waiting on pricing for controller modules and two more on freight"
    )
    message = _paragraph(lead)
    _email_profile(env)

    _notify(message)

    mail = _mail(env)
    core = _core(mail["subject"])
    assert core.endswith("...")
    assert len(core) <= 80
    kept = core[:-3]
    assert len(kept) >= 40
    # A whole-word cut: the kept text is the message's start and the next
    # character in the message is the space that ended the last kept word.
    assert message.startswith(kept)
    assert message[len(kept)] == " "
    assert _message_part(mail) == message


# ── 15: a short first line is the subject unchanged ────────────────────────


def test_short_first_line_is_the_subject_unchanged(env) -> None:
    message = "Backup finished: 3 warnings\n\nDetails follow on the next lines.\nMore."
    _email_profile(env)

    _notify(message)

    mail = _mail(env)
    assert _core(mail["subject"]) == "Backup finished: 3 warnings"
    assert _message_part(mail) == message


# ── 16: an explicit subject wins; the body is the message only ─────────────


def test_explicit_subject_is_the_email_subject_and_body_is_the_message(env) -> None:
    message = _paragraph(FIRST_SENTENCE)
    _email_profile(env)

    _notify(message, subject="Sales week 45")

    mail = _mail(env)
    assert mail["subject"] == f"{PREFIX} Sales week 45"
    assert _message_part(mail) == message


# ── 17: the prefix appears once ────────────────────────────────────────────


def test_derived_subject_already_carrying_the_prefix_is_not_prefixed_twice(env) -> None:
    message = f"{PREFIX} Daily brief ready\n\nThree items need you today."
    _email_profile(env)

    _notify(message)

    assert _mail(env)["subject"] == f"{PREFIX} Daily brief ready"


def test_explicit_subject_already_carrying_the_prefix_is_not_prefixed_twice(env) -> None:
    _email_profile(env)

    _notify("body text", subject=f"{PREFIX} Quote overdue")

    assert _mail(env)["subject"] == f"{PREFIX} Quote overdue"


# ── 18: an explicit subject is flattened and clipped ───────────────────────


def test_explicit_subject_with_newlines_is_flattened_to_one_line(env) -> None:
    _email_profile(env)

    _notify("body", subject="Quote overdue\n  for   ACME\r\nreply today")

    assert _mail(env)["subject"] == f"{PREFIX} Quote overdue for ACME reply today"


def test_explicit_subject_over_the_cap_is_clipped(env) -> None:
    long_subject = " ".join(["overdue"] * 60)  # 479 characters
    _email_profile(env)

    _notify("body", subject=long_subject)

    core = _core(_mail(env)["subject"])
    assert len(core) <= nc.EXPLICIT_SUBJECT_MAX_CHARS
    assert core.endswith("...")
    assert long_subject.startswith(core[:-3])


# ── 19 / 20: subject-less surfaces ─────────────────────────────────────────


class _Recorder(_BaseChannel):
    """A registered third-party channel with no subject concept."""

    name = "recorder"

    def __init__(self) -> None:
        self.texts: list[str] = []

    def send(self, message, destination, ctx, repo):
        self.texts.append(message)
        return SendResult.success("recorded")


@pytest.fixture()
def recorder(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    channel = _Recorder()
    monkeypatch.setitem(nc._REGISTRY, "recorder", channel)
    return channel


def _mixed_profile(env) -> None:
    env.repo.create_destination(
        user_id="alice", name="hook", type="webhook",
        config={"url": "https://hooks.example.com/n"},
    )
    env.repo.create_destination(
        user_id="alice", name="rec", type="recorder", config={},
    )
    _email_profile(env, extra=("hook", "rec"))


def _webhook_json(env) -> dict[str, Any]:
    hooks = [s["json"] for s in env.sends if s["url"] == "https://hooks.example.com/n"]
    assert len(hooks) == 1
    return hooks[0]


def test_explicit_subject_leads_the_text_on_non_email_surfaces(env, recorder) -> None:
    message = "Two customers are waiting on Acme lead times."
    _mixed_profile(env)

    _notify(message, subject="Lead times overdue")

    expected = "Lead times overdue\n\n" + message
    assert recorder.texts == [expected]
    assert _webhook_json(env)["message"] == expected
    rows = env.store.get_all("alice")
    assert len(rows) == 1
    assert rows[0].summary == expected
    # Email keeps them apart: subject line, plain body.
    mail = _mail(env)
    assert mail["subject"] == f"{PREFIX} Lead times overdue"
    assert _message_part(mail) == message


def test_explicit_subject_leads_the_push_text(env) -> None:
    env.settings.fcm_enabled = True
    env.repo.create_destination(user_id="alice", name="phone", type="fcm", config={})
    env.repo.create_profile(user_id="alice", name="default", destination_names=["phone"])
    pushes: list[dict[str, Any]] = []
    with patch("nymeria.core.fcm.send_to_all_devices", lambda **kw: pushes.append(kw)):
        _notify("Order 4471 shipped.", subject="Shipped")

    assert len(pushes) == 1
    assert pushes[0]["text"] == "Shipped\n\nOrder 4471 shipped."


def test_no_subject_leaves_non_email_surfaces_byte_identical(env, recorder) -> None:
    message = "  Line one of the report\nline two\n\n trailing "
    _mixed_profile(env)

    _notify(message)

    assert recorder.texts == [message]
    hook = _webhook_json(env)
    assert hook["message"] == message
    assert hook["summary"] == message[:200]
    rows = env.store.get_all("alice")
    assert len(rows) == 1
    assert rows[0].summary == message


def test_no_subject_long_message_in_app_row_is_the_message_cut_at_the_cap(env) -> None:
    message = _paragraph(FIRST_SENTENCE)

    _notify(message)

    rows = env.store.get_all("alice")
    assert len(rows) == 1
    assert rows[0].summary == message[: notifications_mod.NOTIFICATION_SUMMARY_MAX_CHARS]


# ── 21: an owner alert's email subject is its derived short subject ────────


def test_owner_alert_email_subject_is_the_short_derived_subject(env) -> None:
    message = (
        "[SCHEDULED TASK ALERT] Recurring TODO [98ceb835] has failed 2 consecutive"
        " runs; it pauses after 5. Check the run errors with /todo show 98ceb835."
        ' Task: "Sales inbox hourly READ-ONLY observation and learning pass".'
    )
    _email_profile(env)

    dispatch_mod.send_owner_alert(message, env.settings, user_id="alice")

    mail = _mail(env)
    core = _core(mail["subject"])
    assert core.startswith("[SCHEDULED TASK ALERT] Recurring TODO [98ceb835]")
    assert len(core) <= 80
    assert core != message
    assert _message_part(mail) == message


# ── nym.notify passes the subject through ─────────────────────────────────


@pytest.mark.asyncio
async def test_workflow_notify_verb_delivers_the_subject(env) -> None:
    from nymeria.core.workflows import verbs_effects

    _email_profile(env)
    ctx = SimpleNamespace(user_id="alice", thread_id="t1", run_id="run-1")

    with patch("nymeria.config.get_settings", lambda: env.settings):
        await verbs_effects._notify_verb(
            ctx, "notify", {"message": "Watcher saw a change.", "subject": "URL changed"}
        )

    mail = _mail(env)
    assert mail["subject"] == f"{PREFIX} URL changed"
    assert _message_part(mail) == "Watcher saw a change."


# ── the [Logged] hint names only things that exist ─────────────────────────


def test_logged_hint_names_no_nonexistent_command_or_tool(env) -> None:
    result = _notify("nothing configured")

    assert result.startswith("[Logged]")
    assert "/notifications settings" not in result
    # No command, agent tool or MCP tool adds a destination (the MCP
    # notification tools were removed in the 2026-12 rebuild), so the hint
    # names none: only the desktop settings tab and the REST routes.
    assert "nymeria_notification" not in result
    assert "MCP" not in result
    assert "Settings, Notifications tab" in result

    # Every REST route the hint names is one the notifications router serves.
    from nymeria.api.routers.notifications_config import (
        create_notifications_config_router,
    )

    router = create_notifications_config_router(
        lambda: None, lambda: None, lambda: None, lambda: None
    )
    served = {
        (method, route.path)
        for route in router.routes
        for method in getattr(route, "methods", ())
    }
    named = [
        ("POST", "/notifications/destinations"),
        ("POST", "/notifications/profiles"),
        ("PATCH", "/notifications/profiles/{id}"),
    ]
    for method, path in named:
        assert f"{method} {path}" in result
        served_path = path.replace("{id}", "{profile_id}")
        assert (method, served_path) in served, (method, path)


# ── Review round: edge cases of the subject line ───────────────────────────


def test_the_reported_subject_with_an_agent_written_family_tag_is_not_doubled(env) -> None:
    # The 2026-11-10 report verbatim: the destination prefix is "[Nymeria Ops]"
    # and the agent opened its own message with "[Nymeria Ops / <thread>]".
    _email_profile(env)

    _notify("[Nymeria Ops / NymeriaEmailManager] Alert channel verification, Tue 10 Nov 2026.")

    subject = _mail(env)["subject"]
    assert subject == (
        "[Nymeria Ops / NymeriaEmailManager] Alert channel verification, Tue 10 Nov 2026."
    )
    assert subject.count("[Nymeria Ops") == 1


@pytest.mark.parametrize(
    ("prefix", "message", "expected"),
    [
        # A plain-word prefix must end on a word boundary to count as present.
        ("Nym", "Nymph colony report is ready", "Nym Nymph colony report is ready"),
        ("Nym", "Nym: colony report is ready", "Nym: colony report is ready"),
        # A different tag that merely shares leading letters is not the family.
        ("[Nymeria Ops]", "[Nymeria Opsec] updated", "[Nymeria Ops] [Nymeria Opsec] updated"),
        # Case differences do not defeat the check.
        ("[Nymeria Ops]", "[nymeria ops] lower-case tag", "[nymeria ops] lower-case tag"),
        # The subject is exactly the prefix.
        ("[Nymeria Ops]", "[Nymeria Ops]", "[Nymeria Ops]"),
        # Regex-special characters in a prefix are plain text.
        ("(a.b)*", "(a.b)* status", "(a.b)* status"),
        ("(a.b)*", "(axb)* status", "(a.b)* (axb)* status"),
    ],
)
def test_prefix_is_added_exactly_when_the_subject_does_not_already_open_with_it(
    env, prefix, message, expected
) -> None:
    _email_profile(env, prefix=prefix)

    _notify(message)

    assert _mail(env)["subject"] == expected


@pytest.mark.parametrize("message", ["\n\n  \nReal first line here.\nSecond line.", "  Real first line here.  "])
def test_subject_comes_from_the_first_line_that_has_text(env, message) -> None:
    _email_profile(env)

    _notify(message)

    mail = _mail(env)
    assert _core(mail["subject"]) == "Real first line here."
    assert _message_part(mail) == message


def test_whitespace_only_explicit_subject_falls_back_to_the_derived_one(env) -> None:
    _email_profile(env)

    _notify("Short alert body.", subject="  \n\t ")

    assert _core(_mail(env)["subject"]) == "Short alert body."


def test_an_early_sentence_end_does_not_truncate_the_subject_to_a_greeting(env) -> None:
    # "Hi." ends a sentence at character 3. Cutting there would throw away
    # the whole subject, so a sentence end only counts in the back half.
    _email_profile(env)
    message = "Hi. " + "The quarterly stock reconciliation for the main warehouse found " * 3

    _notify(message.strip())

    core = _core(_mail(env)["subject"])
    assert core.startswith("Hi. The quarterly stock reconciliation")
    assert 40 <= len(core) <= 83 and core.endswith("...")


def test_one_very_long_word_is_cut_inside_the_limit_without_splitting_an_emoji(env) -> None:
    _email_profile(env)
    word = "x" * 78 + "\U0001F600" + "y" * 60  # the emoji straddles the cut

    _notify(word)

    core = _core(_mail(env)["subject"])
    assert len(core) <= 83
    assert core.startswith("x" * 70)
    core.encode("utf-8")  # no lone surrogate
    assert _message_part(_mail(env)) == word
