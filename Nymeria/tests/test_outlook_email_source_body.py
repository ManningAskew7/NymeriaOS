"""The Outlook email trigger never hands an agent a silently cut body.

Harness report 2026-11-06: ``{body_preview}`` is Graph's ``bodyPreview``,
capped by Graph at 255 chars, and it reached the trigger prompt with no
marker. One delivered instruction ended "Send this daily summary to
pat@example.co", an address severed mid-string inside text that read as
complete. These tests drive ``OutlookEmailSource.check`` against a stubbed
Graph listing and assert on the event, on what an agent's prompt renders from
it, and (through a real ``TriggerManager``) on which consumers see the cut
marker: the agent prompt does, conditions and the other actions never do.
"""

from __future__ import annotations

import importlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from nymeria.core import activity_log as activity_log_module
from nymeria.core.activity_log import ActivityLog
from nymeria.core.pending_prompt_queue import (
    create_pending_queue,
    reset_pending_queue_for_tests,
    set_pending_queue,
)
from nymeria.core.text_format import safe_format
from nymeria.core.trigger_manager import (
    TriggerAction,
    TriggerCondition,
    TriggerDefinition,
    TriggerManager,
)
from nymeria.triggers.sources.outlook_email_source import OutlookEmailSource

EMAIL_ID = "AAMkAD-msg-1"
LONG_BODY = (
    "Hi Nymeria,\r\n\r\nFrom tomorrow please start the daily ops summary. "
    + "Context line. " * 20
    + "Send this daily summary to pat@example.com every weekday at 7am, "
    "but ONLY if the overnight queue is non-empty.\r\n\r\nThanks,\r\nAlex"
)


def _graph_message(*, body: dict | None, preview: str) -> dict:
    msg = {
        "id": EMAIL_ID,
        "subject": "Daily summary",
        "from": {"emailAddress": {"name": "Alex", "address": "m@example.com"}},
        "receivedDateTime": "2026-11-06T10:41:00Z",
        "isRead": False,
        "hasAttachments": False,
        "bodyPreview": preview,
        "conversationId": "conv-1",
        "webLink": "https://outlook.example/msg",
        "toRecipients": [],
        "flag": {"flagStatus": "notFlagged"},
        "categories": [],
    }
    if body is not None:
        msg["body"] = body
    return msg


def _check(messages: list[dict]):
    """Run one poll; return (events, the kwargs Graph was called with)."""
    calls = []

    def fake_get(url, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(status_code=200, json=lambda: {"value": messages})

    source = OutlookEmailSource()
    state = {"last_check_time": "2026-11-06T10:00:00Z", "seen_ids": []}
    with patch("nymeria.tools.outlook_email.get_access_token", return_value="tok"), patch(
        "httpx.get", side_effect=fake_get
    ):
        events = source.check(
            {"account_id": "acct", "processed_category": ""}, state, user_id="owner"
        )
    return events, calls


def _graph_preview(text: str) -> str:
    """What Graph puts in bodyPreview: collapsed whitespace, first 255 chars."""
    return " ".join(text.split())[:255]


def _prompt_preview(event: dict) -> str:
    """``{body_preview}`` as an agent prompt renders it."""
    return OutlookEmailSource().prompt_view(event)["body_preview"]


def test_a_cut_preview_says_so_and_names_the_full_length_and_the_fetch():
    events, _ = _check(
        [_graph_message(body={"contentType": "text", "content": LONG_BODY}, preview=_graph_preview(LONG_BODY))]
    )

    preview = _prompt_preview(events[0])
    full_len = len(" ".join(LONG_BODY.split()))
    assert preview.startswith(_graph_preview(LONG_BODY))
    assert f"the full body is {full_len} chars" in preview
    assert f'outlook_get_email(email_id="{EMAIL_ID}")' in preview
    assert preview.endswith("before acting on it]")


def test_the_event_field_stays_exactly_what_graph_sent():
    # Conditions match on the event and notify/create_todo/workflows consume
    # it: a marker written into the field would read as the sender's words.
    events, _ = _check(
        [_graph_message(body={"contentType": "text", "content": LONG_BODY}, preview=_graph_preview(LONG_BODY))]
    )

    assert events[0]["body_preview"] == _graph_preview(LONG_BODY)


def test_a_missing_preview_is_an_empty_string_not_a_crash():
    # Should Graph ever send bodyPreview: null: the batch is already tagged
    # processed by then, so raising here would lose it for good.
    msg = _graph_message(body={"contentType": "text", "content": "Hi"}, preview="x")
    msg["bodyPreview"] = None

    events, _ = _check([msg])

    assert events[0]["body_preview"] == ""
    assert _prompt_preview(events[0]) == ""


def test_a_preview_cut_inside_emoji_text_is_still_marked():
    # If Graph counts its 255 in UTF-16 units (the .NET way; unmeasured), an
    # emoji is two, so a preview cut at the cap is shorter than 250 Python
    # characters once it holds a few of them. Counting units errs safe.
    body = "\U0001f389" * 12 + " " + "launch notes " * 40
    preview = "\U0001f389" * 12 + " " + ("launch notes " * 40)[:230]
    assert len(preview) < 250
    events, _ = _check([_graph_message(body={"contentType": "text", "content": body}, preview=preview)])

    assert "[preview cut by Outlook" in _prompt_preview(events[0])


def test_a_template_renders_the_full_body_with_the_address_intact():
    events, calls = _check(
        [_graph_message(body={"contentType": "text", "content": LONG_BODY}, preview=_graph_preview(LONG_BODY))]
    )

    rendered = safe_format("New mail from {from_name}:\n{body}", events[0])
    assert "Send this daily summary to pat@example.com every weekday" in rendered
    assert "ONLY if the overnight queue is non-empty" in rendered
    # The body is requested in the same listing call, as plain text.
    assert "body" in calls[0]["params"]["$select"].split(",")
    assert calls[0]["headers"]["Prefer"] == 'outlook.body-content-type="text"'


def test_a_body_that_fits_the_preview_carries_no_marker():
    short = "Lunch at 1?\r\nM"
    events, _ = _check(
        [_graph_message(body={"contentType": "text", "content": short}, preview=_graph_preview(short))]
    )

    assert _prompt_preview(events[0]) == "Lunch at 1? M"
    assert events[0]["body"] == short


def test_a_short_email_whose_text_body_spells_out_links_is_not_called_cut():
    # Exchange's text body writes links as text<url>; bodyPreview omits the
    # url, so the body is longer although the preview is the whole email.
    body = "See the agenda<https://example.com/agenda/2026/11/ops-review> before 9."
    events, _ = _check(
        [_graph_message(body={"contentType": "text", "content": body}, preview="See the agenda before 9.")]
    )

    assert _prompt_preview(events[0]) == "See the agenda before 9."


def test_an_html_body_is_reduced_to_text():
    html = "<html><body><p>Hello <b>there</b></p><p>Second para</p></body></html>"
    events, _ = _check(
        [_graph_message(body={"contentType": "html", "content": html}, preview="Hello there Second para")]
    )

    assert "<" not in events[0]["body"]
    assert "Hello" in events[0]["body"] and "Second para" in events[0]["body"]
    assert _prompt_preview(events[0]) == "Hello there Second para"


def test_a_body_over_the_read_cap_keeps_the_explicit_truncation_marker():
    huge = "word " * 3000  # 15000 chars
    events, _ = _check(
        [_graph_message(body={"contentType": "text", "content": huge}, preview=_graph_preview(huge))]
    )

    body = events[0]["body"]
    assert body.startswith("word word")
    assert f"showing 8000 of {len(huge.strip())} characters" in body
    # The stored body is cut, so its length is not the email's: the preview
    # marker must not pass it off as the full size.
    assert "the full body is more than 8000 chars" in _prompt_preview(events[0])


@pytest.mark.parametrize(
    "preview, marked",
    [("x" * 255, True), ("x" * 250, True), ("x" * 249, False), ("x" * 120, False)],
)
def test_without_a_body_a_preview_at_graphs_cap_is_flagged_as_possibly_cut(preview, marked):
    events, _ = _check([_graph_message(body=None, preview=preview)])

    out = _prompt_preview(events[0])
    assert out.startswith(preview)
    assert ("[preview may be cut" in out) is marked
    # With no body in the event, the fetch tool is the only way to the rest.
    assert (f'outlook_get_email(email_id="{EMAIL_ID}")' in out) is marked
    assert events[0]["body"] == ""


def test_a_preview_at_the_cap_whose_body_is_no_longer_is_complete():
    # 255 chars exactly, and that IS the whole email: nothing was cut.
    whole = ("word " * 51).strip() + "!"
    assert len(whole) == 255
    events, _ = _check([_graph_message(body={"contentType": "text", "content": whole}, preview=whole)])

    assert _prompt_preview(events[0]) == whole


def test_an_event_parked_before_events_carried_a_body_is_flagged_not_trusted():
    # A retried event stored by older code has no "body" key at all.
    out = _prompt_preview({"email_id": EMAIL_ID, "body_preview": "y" * 255})

    assert out.startswith("y" * 255)
    assert "[preview may be cut" in out


def test_body_is_an_advertised_template_variable():
    source = OutlookEmailSource()
    assert "body" in source.template_variables
    assert "body" in source.get_sample_event({})


# --- which consumers see the marker (through a real TriggerManager) -----------


class _Turns:
    """Stand-in for ``TriggerManager._stream_live``: records each prompt."""

    def __init__(self):
        self.prompts: list[str] = []

    def __call__(self, agent, prompt, thread_id, user_id, task_id, **kw):
        self.prompts.append(prompt)
        return (["done"], [], False, False)


class _BusyAgent:
    class _Locks:
        def is_thread_busy(self, thread_id):
            return True

        def get_lock_info(self, thread_id):
            return {"holder": "autonomous", "held_seconds": 5.0}

    _thread_locks = _Locks()


@pytest.fixture
def manager(monkeypatch, tmp_path):
    class _Settings:
        data_dir = tmp_path
        user_timezone = "UTC"
        trigger_failure_alert_after = 2
        trigger_failure_pause_after = 5
        trigger_failure_alert_cooldown_minutes = 0
        notification_level = "none"

    import nymeria.config as config_pkg
    from nymeria.triggers import sources as sources_module

    monkeypatch.setattr(config_pkg, "get_settings", lambda: _Settings())
    monkeypatch.setattr(activity_log_module, "_activity_log", ActivityLog(tmp_path))
    monkeypatch.setattr(sources_module, "get_source", lambda name: OutlookEmailSource())
    return TriggerManager(tmp_path)


_ACTION_CONFIGS = {
    "agent_prompt": {"prompt_template": "Mail: {body_preview}"},
    "notify": {"message_template": "Mail: {body_preview}"},
    "create_todo": {"task_template": "Mail: {body_preview}"},
    "run_workflow": {"workflow_id": "wf_demo"},
}


def _trigger(action_type: str = "agent_prompt", conditions=()) -> TriggerDefinition:
    config = dict(_ACTION_CONFIGS[action_type])
    return TriggerDefinition(
        id="trig-1",
        name="Mail sweep",
        source_type="outlook_email",
        source_config={"account_id": "acct", "processed_category": ""},
        action=TriggerAction(type=action_type, config=config),  # type: ignore[arg-type]
        thread_id="mail-thread",
        conditions=list(conditions),
        # A poll with no cursor only sets its baseline and returns nothing.
        state={"last_check_time": "2026-11-06T10:00:00Z", "seen_ids": []},
        enabled=True,
    )


def _long_event() -> dict:
    events, _ = _check(
        [_graph_message(body={"contentType": "text", "content": LONG_BODY}, preview=_graph_preview(LONG_BODY))]
    )
    return events[0]


def test_one_event_reaches_the_agent_prompt_marked(manager, monkeypatch):
    turns = _Turns()
    monkeypatch.setattr(manager, "_stream_live", turns)

    manager.fire_action(_trigger(), _long_event(), object(), "owner")  # type: ignore[arg-type]

    assert turns.prompts[0].startswith(f"Mail: {_graph_preview(LONG_BODY)} [preview cut by Outlook")


def test_a_batch_reaches_the_agent_prompt_marked(manager, monkeypatch):
    turns = _Turns()
    monkeypatch.setattr(manager, "_stream_live", turns)

    manager.fire_action_batch(_trigger(), [_long_event(), _long_event()], object(), "owner")  # type: ignore[arg-type]

    assert turns.prompts[0].count("[preview cut by Outlook") == 2


def test_an_event_queued_behind_a_busy_thread_is_marked_too(manager):
    backend = create_pending_queue(None)
    set_pending_queue(backend)
    try:
        with manager.atomic_update("owner") as store:
            store.triggers.append(_trigger())
        message = _graph_message(
            body={"contentType": "text", "content": LONG_BODY}, preview=_graph_preview(LONG_BODY)
        )
        with patch("nymeria.tools.outlook_email.get_access_token", return_value="tok"), patch(
            "httpx.get",
            side_effect=lambda url, **kw: SimpleNamespace(
                status_code=200, json=lambda: {"value": [message]}
            ),
        ):
            manager.check_triggers(user_id="owner", agent=_BusyAgent())  # type: ignore[arg-type]

        queued = backend.drain("mail-thread")
    finally:
        reset_pending_queue_for_tests()

    assert len(queued) == 1
    assert "[preview cut by Outlook" in queued[0].message


def test_a_notification_carries_the_senders_text_only(manager, monkeypatch):
    sent: list[dict] = []

    class _Notify:
        @staticmethod
        def invoke(args, config=None):
            sent.append(args)
            return "[Sent]"

    # ``nymeria.tools.notify`` the attribute is the tool; import the module.
    notify_module = importlib.import_module("nymeria.tools.notify")
    monkeypatch.setattr(notify_module, "notify", _Notify)

    manager.fire_action(_trigger("notify"), _long_event(), object(), "owner")  # type: ignore[arg-type]

    assert sent[0]["message"] == f"Mail: {_graph_preview(LONG_BODY)}"


@pytest.mark.parametrize("word", ["outlook", "trigger", "template", "acting"])
def test_a_condition_matches_the_senders_words_never_the_marker(word):
    # Every one of these words is in the cut marker and none is in the email.
    assert word not in LONG_BODY.lower()
    condition = TriggerCondition(field="body_preview", operator="contains", value=word)

    assert TriggerManager._evaluate_conditions(_long_event(), [condition]) is False


def test_a_condition_still_matches_text_the_sender_wrote():
    condition = TriggerCondition(field="body_preview", operator="contains", value="daily ops summary")

    assert TriggerManager._evaluate_conditions(_long_event(), [condition]) is True


def test_a_todo_carries_the_senders_text_only(manager, monkeypatch, tmp_path):
    from nymeria.core.todo_manager import TodoManager
    from nymeria.tools import todo as todo_tools

    store = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", store)

    manager.fire_action(_trigger("create_todo"), _long_event(), object(), "owner")  # type: ignore[arg-type]

    (item,) = store.get_todos("owner").items
    assert item.task == f"Mail: {_graph_preview(LONG_BODY)}"


def test_a_workflow_receives_the_event_as_stored(manager, monkeypatch):
    from nymeria.core.workflows import tool_runtime as tool_runtime_module

    monkeypatch.setattr(tool_runtime_module, "workflow_declares_event", lambda _wf: True)
    calls: list[dict] = []

    class _Executor:
        is_remote = False

        async def run_workflow(self, workflow_id, params=None, *, user_id, thread_id=None):
            calls.append(dict(params or {}))
            return {"ok": True, "status": "ok"}

    event = _long_event()
    manager.fire_action(_trigger("run_workflow"), event, _Executor(), "owner")  # type: ignore[arg-type]

    assert calls[0]["event"]["body_preview"] == _graph_preview(LONG_BODY)
    assert calls[0]["event"] == event


# --- the prompt_view seam itself (any source, not only Outlook) ----------------


def _fire_with_source(manager, monkeypatch, source, *, fail: bool = False):
    """Fire one stored agent-prompt trigger whose source is ``source``; return
    (the prompt the agent got, the event as parked after a failed turn)."""
    from nymeria.triggers import sources as sources_module

    monkeypatch.setattr(sources_module, "get_source", lambda name: source)
    prompts: list[str] = []

    def turn(agent, prompt, thread_id, user_id, task_id, **kw):
        prompts.append(prompt)
        if fail:
            raise RuntimeError("relay 502")
        return (["done"], [], False, False)

    monkeypatch.setattr(manager, "_stream_live", turn)
    trigger = _trigger()
    with manager.atomic_update("owner") as store:
        store.triggers.append(trigger)

    manager.fire_action(trigger, {"email_id": EMAIL_ID, "body_preview": "plain"}, object(), "owner")  # type: ignore[arg-type]

    # Read back through a FRESH manager: what is on disk, not an in-memory copy.
    stored = TriggerManager(manager.triggers_dir.parent).get_trigger("owner", "trig-1")
    assert stored is not None
    parked = stored.failed_events[0].event if stored.failed_events else None
    return prompts[0], parked


def test_a_source_that_decorates_in_place_cannot_reach_the_stored_event(manager, monkeypatch):
    class _InPlace:
        def prompt_view(self, event):
            event["body_preview"] += " [decorated]"
            return event

    prompt, parked = _fire_with_source(manager, monkeypatch, _InPlace(), fail=True)

    assert prompt == "Mail: plain [decorated]"
    # The failed fire parked the event for a retry: as the source produced it.
    assert parked is not None and parked["body_preview"] == "plain"


@pytest.mark.parametrize("behaviour", ["raises", "returns-a-string", "has-no-hook"])
def test_a_broken_or_absent_prompt_view_renders_the_plain_event(manager, monkeypatch, behaviour):
    class _Raises:
        def prompt_view(self, event):
            raise ValueError("plugin bug")

    class _NotADict:
        def prompt_view(self, event):
            return "Mail: forged"

    class _Bare:
        pass

    source = {"raises": _Raises(), "returns-a-string": _NotADict(), "has-no-hook": _Bare()}[behaviour]

    prompt, _ = _fire_with_source(manager, monkeypatch, source)

    assert prompt == "Mail: plain"


# ---------------------------------------------------------------------------
# A reply or forward points at its conversation (harness report 2026-11-23:
# a forwarded chain was invisible behind its sender's one-line question)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("subject", ["Fw: Data Analyst", "RE: quote", "FWD: x", "re[2]: y"])
def test_a_reply_or_forward_names_its_conversation_in_the_prompt(subject):
    event = {**_long_event(), "subject": subject}
    view = OutlookEmailSource().prompt_view(event)
    for key in ("body_preview", "body"):
        assert 'outlook_get_conversation(conversation_id="conv-1")' in view[key]
    # The stored event never carries harness wording.
    assert "outlook_get_conversation" not in event["body_preview"] + event["body"]


@pytest.mark.parametrize("subject", ["Daily summary", "Reminder: renew", "Forward planning"])
def test_a_fresh_email_gets_no_thread_note(subject):
    event = {**_long_event(), "subject": subject}
    assert "outlook_get_conversation" not in str(OutlookEmailSource().prompt_view(event))


def test_a_body_over_the_read_cap_says_how_to_read_the_rest():
    huge = "word " * 3000
    events, _ = _check(
        [_graph_message(body={"contentType": "text", "content": huge}, preview=_graph_preview(huge))]
    )
    body = events[0]["body"]
    assert f"[Body truncated: showing 8000 of {len(huge.strip())} characters." in body
    assert f'outlook_get_email(email_id="{EMAIL_ID}")' in body
    # {body} is cut at this size, so the preview note must not offer it as whole.
    assert "{body} in a trigger template" not in _prompt_preview(events[0])


def test_an_agent_prompt_without_a_template_renders_the_sources_default(manager, monkeypatch):
    turns = _Turns()
    monkeypatch.setattr(manager, "_stream_live", turns)
    trigger = _trigger()
    trigger.action.config.clear()
    event = {**_long_event(), "subject": "Fw: Data Analyst"}

    manager.fire_action(trigger, event, object(), "owner")  # type: ignore[arg-type]

    prompt = turns.prompts[0]
    assert "From: Alex <m@example.com>" in prompt and "Subject: Fw: Data Analyst" in prompt
    assert f"Email ID: {EMAIL_ID}" in prompt and "Conversation ID: conv-1" in prompt
    assert "pat@example.com" in prompt  # {body}, not the cut preview
    assert 'outlook_get_conversation(conversation_id="conv-1")' in prompt


def test_an_explicit_template_is_kept_as_given(manager, monkeypatch):
    turns = _Turns()
    monkeypatch.setattr(manager, "_stream_live", turns)
    manager.fire_action(_trigger(), _long_event(), object(), "owner")  # type: ignore[arg-type]
    assert turns.prompts[0].startswith("Mail: ") and "Conversation ID:" not in turns.prompts[0]


def test_the_trigger_tool_accepts_an_outlook_agent_prompt_without_a_template():
    from nymeria.tools.triggers import _action_config_error

    assert _action_config_error("agent_prompt", {}, "outlook_email") is None
    assert _action_config_error("agent_prompt", {}, "webhook") is not None
    assert _action_config_error("agent_prompt", {}) is not None
