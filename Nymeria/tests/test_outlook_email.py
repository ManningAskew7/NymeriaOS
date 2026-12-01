"""Unit tests for Outlook email helper functions.

Covers the small extractions from optimization slice 16: the KQL suffix
builder (F5), the hoisted recipient parser (F7), the shared inline-image skip
predicate (F9), the symmetric body-truncation marker (F14), and the shared
account-selection helper plus no-op deletion (F13 steps 1+3).
"""

import time
from types import SimpleNamespace

import pytest

from nymeria.tools import outlook_email as oe
from nymeria.tools import outlook_graph as og
from nymeria.tools.auth_cache_utils import OAuthAccountSelectionError



def _stub_policy_client(monkeypatch, module, **handlers):
    """Point ``module._http_client`` at a stub exposing the given methods.

    These paths build a client from the policy factory and call it inside a
    ``with`` block, so the seam is the FACTORY, not ``httpx``. Patching httpx
    directly used to work and silently stopped meaning anything the moment the
    call went through the factory, which is why this helper exists rather than
    a per-test lambda: one place to change if the shape moves again.
    """
    captured_kwargs = {}

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    for name, fn in handlers.items():
        setattr(_Client, name, staticmethod(fn))

    def _factory(**kwargs):
        captured_kwargs.update(kwargs)
        return _Client()

    monkeypatch.setattr(module, "_http_client", _factory)
    return captured_kwargs

def test_build_kql_suffix_combines_structured_filters():
    suffix = oe._build_kql_suffix(
        sender="a@x.com", recipient="b@y.com", subject="Hello", has_attachments=True
    )
    assert suffix == "from:a@x.com to:b@y.com subject:Hello hasattachment:true"


def test_build_kql_suffix_quotes_multiword_values_as_phrases():
    # Unquoted, KQL would restrict the subject to the first word and match the
    # rest anywhere (every daily briefing matched a filter naming one day).
    assert oe._build_kql_suffix(subject="Acme sales desk morning briefing, Wed 28 Oct") == (
        'subject:"Acme sales desk morning briefing, Wed 28 Oct"'
    )
    assert oe._build_kql_suffix(subject="RFQ-123") == "subject:RFQ-123"
    assert oe._build_kql_suffix(sender="John Smith", recipient="Acme Pty") == 'from:"John Smith" to:"Acme Pty"'
    # KQL has no escape for a quote inside a phrase: the quote characters go.
    assert oe._build_kql_suffix(subject='say "hi" there') == 'subject:"say hi there"'
    # A KQL-significant character in a one-word value still needs the phrase.
    assert oe._build_kql_suffix(subject="re:quote") == 'subject:"re:quote"'


def test_build_kql_suffix_empty_when_no_filters():
    assert oe._build_kql_suffix() == ""


def test_build_kql_suffix_partial_filters():
    assert oe._build_kql_suffix(sender="a@x.com") == "from:a@x.com"
    assert oe._build_kql_suffix(has_attachments=True) == "hasattachment:true"


def test_parse_recipients_splits_and_wraps():
    assert oe._parse_recipients("a@x.com, b@y.com") == [
        {"emailAddress": {"address": "a@x.com"}},
        {"emailAddress": {"address": "b@y.com"}},
    ]


def test_parse_recipients_ignores_blanks_and_empty():
    assert oe._parse_recipients(" , a@x.com ,, ") == [{"emailAddress": {"address": "a@x.com"}}]
    assert oe._parse_recipients("") == []


def test_is_inline_signature_image_predicate():
    # Small inline image -> skipped.
    assert oe._is_inline_signature_image(is_inline=True, mime="image/png", size=1000) is True
    # Above the byte threshold -> kept.
    assert oe._is_inline_signature_image(is_inline=True, mime="image/png", size=60000) is False
    # Not inline -> kept.
    assert oe._is_inline_signature_image(is_inline=False, mime="image/png", size=1000) is False
    # Not an image -> kept.
    assert oe._is_inline_signature_image(is_inline=True, mime="application/pdf", size=1000) is False


def test_truncate_body_returns_short_text_unchanged():
    short = "hello world"
    assert oe._truncate_body(short) is short


def test_truncate_body_marks_when_trimmed():
    long = "x" * (oe._BODY_PREVIEW_CHARS + 500)
    out = oe._truncate_body(long)
    assert out.startswith("x" * oe._BODY_PREVIEW_CHARS)
    # No thread for this direct call, so nothing could be saved; the marker
    # still states the true length and says the rest is not shown.
    assert f"[Body truncated: showing {oe._BODY_PREVIEW_CHARS} of {len(long)} characters." in out
    assert "NOT shown" in out


def _email(content_type, content):
    return {
        "subject": "Subject",
        "from": {"emailAddress": {"address": "a@x.com", "name": "Alice"}},
        "receivedDateTime": "2026-06-21T10:00:00Z",
        "toRecipients": [{"emailAddress": {"address": "b@y.com"}}],
        "body": {"contentType": content_type, "content": content},
    }


def test_format_single_email_truncates_long_plain_text():
    # Plain-text bodies were previously not truncated at all (F14).
    long_body = "y" * (oe._BODY_PREVIEW_CHARS + 100)
    out = oe._format_single_email(_email("text", long_body))
    assert f"showing {oe._BODY_PREVIEW_CHARS} of {len(long_body)} characters" in out


def test_format_single_email_caps_html_after_conversion():
    long_html = "<p>" + ("z" * (oe._BODY_PREVIEW_CHARS + 50)) + "</p>"
    out = oe._format_single_email(_email("html", long_html))
    assert "[Body truncated: showing" in out


def test_format_single_email_keeps_short_body_intact():
    out = oe._format_single_email(_email("text", "just a short note"))
    assert "just a short note" in out
    assert "truncated" not in out


# ---------------------------------------------------------------------------
# outlook_search_emails / outlook_list_emails dispatch + render (slice 16 F11)
#
# The multi-mode search dispatcher and the shared message-render loop had no
# prior direct coverage. These lock the per-mode behavior (thread / kql /
# filters-only / single / batch / error) and the exact render spacing before
# the F11 extraction, then guard it after.
# ---------------------------------------------------------------------------

_CFG = {"configurable": {"user_id": "u1", "thread_id": "t1"}}


def _stub_summary(monkeypatch):
    """Make format_email_summary deterministic: ``S:<id>`` per message."""
    monkeypatch.setattr(oe, "format_email_summary", lambda m: f"S:{m.get('id', '')}")


def _bind_graph(monkeypatch, responses, calls):
    """Replace graph_request with a recorder yielding ``responses`` in order."""
    seq = iter(responses)

    def _fake(user_id, method, endpoint, account_id=None, json_data=None, params=None, **kwargs):
        calls.append({
            "user_id": user_id,
            "method": method,
            "endpoint": endpoint,
            "account_id": account_id,
            "params": dict(params or {}),
            "json_data": json_data,
            "mailbox": kwargs.get("mailbox"),
        })
        return next(seq)

    monkeypatch.setattr(oe, "graph_request", _fake)


def test_search_thread_mode_sorts_chronologically_and_renders(monkeypatch):
    _stub_summary(monkeypatch)
    calls = []
    # Returned out of order; the thread branch sorts by receivedDateTime asc.
    messages = [
        {"id": "b", "receivedDateTime": "2026-01-02T00:00:00Z"},
        {"id": "a", "receivedDateTime": "2026-01-01T00:00:00Z"},
    ]
    _bind_graph(monkeypatch, [(True, {"value": messages})], calls)

    out = oe.outlook_search_emails.invoke({"thread_id": "THREAD-XYZ"}, config=_CFG)

    assert out == (
        "[Success]: 2 email(s) in thread (chronological):\n\nS:a\n\nS:b\n"
    )
    # Thread mode queries /me/messages with a conversationId filter, no $search,
    # and the per-call limit cap (min(limit, 25)) reaches $top.
    assert calls[0]["endpoint"] == "/me/messages"
    assert calls[0]["params"]["$filter"] == "conversationId eq 'THREAD-XYZ'"
    assert calls[0]["params"]["$top"] == 10
    assert "$search" not in calls[0]["params"]


def test_search_thread_mode_empty(monkeypatch):
    _stub_summary(monkeypatch)
    _bind_graph(monkeypatch, [(True, {"value": []})], [])
    out = oe.outlook_search_emails.invoke({"thread_id": "abcdefghijklmnopqrstuvwxyz"}, config=_CFG)
    # Thread id is truncated to 20 chars in the info message.
    assert out == "[Info]: No emails found for thread 'abcdefghijklmnopqrst...'."


def test_search_thread_mode_error(monkeypatch):
    _stub_summary(monkeypatch)
    _bind_graph(monkeypatch, [(False, "graph boom")], [])
    out = oe.outlook_search_emails.invoke({"thread_id": "T1"}, config=_CFG)
    assert out == "[Error]: graph boom"


def test_search_single_query_renders_match_header(monkeypatch):
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [(True, {"value": [{"id": "m1"}, {"id": "m2"}]})], calls)

    out = oe.outlook_search_emails.invoke({"query": "foo"}, config=_CFG)

    assert out == "[Success]: Found 2 email(s) matching 'foo':\n\nS:m1\n\nS:m2\n"
    assert calls[0]["params"]["$search"] == '"(foo)"'


def test_search_filters_only_uses_kql_suffix_as_query(monkeypatch):
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [(True, {"value": [{"id": "m1"}]})], calls)

    # No query/queries, but a sender filter => kql_suffix becomes the query.
    out = oe.outlook_search_emails.invoke({"sender": "acme"}, config=_CFG)

    assert out == "[Success]: Found 1 email(s) matching 'from:acme':\n\nS:m1\n"
    assert calls[0]["params"]["$search"] == '"(from:acme)"'


def test_search_kql_mode_passes_raw_query(monkeypatch):
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [(True, {"value": [{"id": "m1"}]})], calls)

    out = oe.outlook_search_emails.invoke({"kql": "from:x OR from:y"}, config=_CFG)

    assert out == "[Success]: Found 1 email(s) matching 'from:x OR from:y':\n\nS:m1\n"
    assert calls[0]["params"]["$search"] == '"(from:x OR from:y)"'


def test_search_kql_phrase_quotes_are_escaped_for_graph(monkeypatch):
    # The $search value is one double-quoted string: an inner quote (a KQL
    # phrase) must be backslash-escaped or Graph answers 400 "character '"'
    # is not valid at position N".
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [(True, {"value": [{"id": "m1"}]})], calls)

    oe.outlook_search_emails.invoke({"kql": 'subject:(PO OR "purchase order" OR order)'}, config=_CFG)

    assert calls[0]["params"]["$search"] == '"(subject:(PO OR \\"purchase order\\" OR order))"'
    assert "$filter" not in calls[0]["params"]


def test_search_batch_mode_groups_with_delimiters(monkeypatch):
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(
        monkeypatch,
        [(True, {"value": [{"id": "a1"}]}), (True, {"value": [{"id": "b1"}]})],
        calls,
    )

    out = oe.outlook_search_emails.invoke({"queries": "alpha | beta"}, config=_CFG)

    assert out == (
        "=== Search 1/2: alpha ===\n"
        "[Success]: Found 1 email(s) matching 'alpha':\n\nS:a1\n"
        "\n\n"
        "=== Search 2/2: beta ===\n"
        "[Success]: Found 1 email(s) matching 'beta':\n\nS:b1\n"
    )
    assert [c["params"]["$search"] for c in calls] == ['"(alpha)"', '"(beta)"']


def test_search_no_criteria_error(monkeypatch):
    _stub_summary(monkeypatch)
    _bind_graph(monkeypatch, [], [])  # no graph call expected
    out = oe.outlook_search_emails.invoke({}, config=_CFG)
    assert out == "[Error]: Provide a query, filters, or both."


def test_list_emails_render_header_and_spacing(monkeypatch):
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [(True, {"value": [{"id": "m1"}, {"id": "m2"}]})], calls)

    out = oe.outlook_list_emails.invoke({"folder": "inbox"}, config=_CFG)

    assert out == "[Success]: Found 2 email(s) in inbox:\n\nS:m1\n\nS:m2\n"
    assert calls[0]["endpoint"] == "/me/mailFolders/inbox/messages"


def test_search_with_days_back_rides_the_date_in_kql_in_one_call(monkeypatch):
    # Graph refuses $filter and $orderby alongside $search (SearchWithFilter,
    # SearchWithOrderBy). The old code sent them anyway, ate a guaranteed 400,
    # then retried with the date dropped, so days_back never applied to a
    # keyword search. The date now rides inside the KQL, one call.
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [(True, {"value": [{"id": "m1"}]})], calls)
    monkeypatch.setattr(oe, "_days_back_date", lambda days: "2026-10-24")

    out = oe.outlook_search_emails.invoke({"query": "foo", "days_back": 7}, config=_CFG)

    assert out == "[Success]: Found 1 email(s) matching 'foo':\n\nS:m1\n"
    assert len(calls) == 1
    assert calls[0]["params"]["$search"] == '"(foo) AND received>=2026-10-24"'
    assert "$filter" not in calls[0]["params"]
    assert "$orderby" not in calls[0]["params"]


def test_search_with_category_rides_in_kql_as_a_phrase(monkeypatch):
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [(True, {"value": [{"id": "m1"}]}), (True, {"value": [{"id": "m1"}]})], calls)

    oe.outlook_search_emails.invoke({"query": "foo", "category": "Nymeria Read"}, config=_CFG)

    assert len(calls) == 1
    assert calls[0]["params"]["$search"] == '"(foo) AND category:\\"Nymeria Read\\""'
    assert "$filter" not in calls[0]["params"]

    # A one-word category is a bare KQL token (measured: category:Nymeria works).
    oe.outlook_search_emails.invoke({"query": "foo", "category": "Nymeria"}, config=_CFG)
    assert calls[1]["params"]["$search"] == '"(foo) AND category:Nymeria"'


def test_search_filters_only_without_text_keeps_the_filter_listing(monkeypatch):
    # No search text at all: a plain $filter listing is valid Graph and keeps
    # its $orderby.
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [(True, {"value": [{"id": "m1"}]})], calls)
    monkeypatch.setattr(oe, "_days_back_cutoff", lambda days: "2026-10-24T00:00:00Z")

    oe.outlook_search_emails.invoke({"days_back": 7}, config=_CFG)

    assert len(calls) == 1
    assert calls[0]["params"]["$filter"] == "receivedDateTime ge 2026-10-24T00:00:00Z"
    assert calls[0]["params"]["$orderby"] == "receivedDateTime desc"
    assert "$search" not in calls[0]["params"]


def test_search_error_is_returned_once_without_retry(monkeypatch):
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [(False, "API Error (400): boom")], calls)

    out = oe.outlook_search_emails.invoke({"query": "foo", "days_back": 7}, config=_CFG)

    assert out == "[Error]: API Error (400): boom"
    assert len(calls) == 1


def test_search_message_id_lookup_is_a_filter_and_names_the_folder(monkeypatch):
    # An exact folder query (no search index, so no lag), reporting where each
    # copy sits: that is what tells "not yet in Sent Items" from "never sent".
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [(True, {"value": [{"id": "m1", "parentFolderId": "F1"}]})], calls)
    monkeypatch.setattr(oe, "folder_display_name", lambda uid, seg, acct, **kw: {"F1": "Sent Items"}[seg])

    out = oe.outlook_search_emails.invoke(
        {"internet_message_id": "<a'b@x>", "query": "ignored", "days_back": 3}, config=_CFG,
    )

    assert out == "[Success]: 1 copy(ies) of Message-ID <a'b@x>:\n\nS:m1\n   Folder: Sent Items\n"
    assert len(calls) == 1
    assert calls[0]["endpoint"] == "/me/messages"
    assert calls[0]["params"]["$filter"] == "internetMessageId eq '<a''b@x>'"
    assert "$search" not in calls[0]["params"]


def test_search_literal_escapes_backslashes_and_quotes():
    assert oe._search_literal('a "b" c\\d') == '"a \\"b\\" c\\\\d"'
    assert oe._search_literal("plain") == '"plain"'


def test_search_message_id_lookup_lists_every_copy_with_its_folder(monkeypatch):
    # A self-sent message exists twice; each copy names its own folder, and a
    # bare Message-ID (angle brackets dropped) is normalised before the filter.
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [(True, {"value": [
        {"id": "m1", "parentFolderId": "F-sent"}, {"id": "m2", "parentFolderId": "F-inbox"},
    ]})], calls)
    looked_up = []

    def _name(uid, seg, acct, **kw):
        looked_up.append(seg)
        return {"F-sent": "Sent Items", "F-inbox": "Inbox"}[seg]

    monkeypatch.setattr(oe, "folder_display_name", _name)

    out = oe.outlook_search_emails.invoke({"internet_message_id": "x@y"}, config=_CFG)

    assert calls[0]["params"]["$filter"] == "internetMessageId eq '<x@y>'"
    assert out == (
        "[Success]: 2 copy(ies) of Message-ID <x@y>:\n\n"
        "S:m1\n   Folder: Sent Items\n\n"
        "S:m2\n   Folder: Inbox\n"
    )
    assert looked_up == ["F-sent", "F-inbox"]


def test_search_message_id_lookup_honours_a_folder(monkeypatch):
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [(True, {"value": []})], calls)
    monkeypatch.setattr(oe, "resolve_folder", lambda uid, folder, acct, **kw: (True, "sentitems"))

    out = oe.outlook_search_emails.invoke({"internet_message_id": "<x@y>", "folder": "sent"}, config=_CFG)

    assert calls[0]["endpoint"] == "/me/mailFolders/sentitems/messages"
    assert calls[0]["params"]["$filter"] == "internetMessageId eq '<x@y>'"
    assert out.startswith("[Info]: No message with Message-ID <x@y> in folder 'sent'.")


def test_search_message_id_lookup_miss_explains_the_sent_items_lag(monkeypatch):
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [(True, {"value": []})], calls)

    out = oe.outlook_search_emails.invoke({"internet_message_id": "<x@y>"}, config=_CFG)

    assert out.startswith("[Info]: No message with Message-ID <x@y> anywhere in the mailbox.")
    assert "Sent Items" in out
    assert "No emails found matching" not in out


def test_search_message_id_lookup_miss_never_claims_the_message_was_not_sent(monkeypatch):
    # A failed lookup cannot tell "never sent" from "wrong ID": an agent
    # verifying a send read the old closing sentence as proof and nearly
    # re-sent a customer email (harness report 2026-11-13).
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [(True, {"value": []})], calls)

    out = oe.outlook_search_emails.invoke({"internet_message_id": "<x@y>"}, config=_CFG)

    assert out == (
        "[Info]: No message with Message-ID <x@y> anywhere in the mailbox. That is no copy "
        "found, not proof that nothing was sent: a just-sent message appears in Sent Items only "
        "once Exchange has delivered it (usually seconds, occasionally longer), so if the send "
        "receipt is recent, check again shortly rather than re-sending. If you expected a copy, "
        "compare the Message-ID above with the receipt character for character."
    )


def test_search_message_id_lookup_miss_in_a_folder_points_at_the_whole_mailbox(monkeypatch):
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [(True, {"value": []})], calls)
    monkeypatch.setattr(oe, "resolve_folder", lambda uid, folder, acct, **kw: (True, "sentitems"))

    out = oe.outlook_search_emails.invoke({"internet_message_id": "<x@y>", "folder": "sent"}, config=_CFG)

    assert out.endswith(
        "compare the Message-ID above with the receipt character for character, and repeat the "
        "lookup without `folder` to search the whole mailbox."
    )


def test_search_message_id_lookup_miss_flags_a_value_with_no_at_sign(monkeypatch):
    # The likely mix-up is a Graph message ID passed as a Message-ID. It is
    # still queried (a broken sender can mint an ID with no "@"), but the miss
    # must say why it may be the wrong kind of ID.
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [(True, {"value": []}), (True, {"value": []})], calls)

    out = oe.outlook_search_emails.invoke({"internet_message_id": "AAMkAGI2Tk="}, config=_CFG)
    plain = oe.outlook_search_emails.invoke({"internet_message_id": "<x@y>"}, config=_CFG)

    assert calls[0]["params"]["$filter"] == "internetMessageId eq '<AAMkAGI2Tk=>'"
    hint = (
        ' This value has no "@", so it may not be a Message-ID at all: a Graph message ID '
        "(the `ID:` of a search result) is read with outlook_get_email."
    )
    assert out.endswith(hint)
    assert hint not in plain


@pytest.mark.parametrize(
    "given, queried",
    [
        ("&lt;x@y&gt;", "<x@y>"),
        ("&amp;lt;x@y&amp;gt;", "<x@y>"),  # an escape of an escape
        ("&amp;amp;amp;amp;lt;x@y&amp;amp;amp;amp;gt;", "<x@y>"),  # however deep
        ("&lt;a&amp;b@x&gt;", "<a&b@x>"),
        ("&#60;x@y&#x3E;", "<x@y>"),
        ("  &lt;x@y&gt;\n", "<x@y>"),
        ("&lt; x@y &gt;", "<x@y>"),
        ('"<x@y>"', "<x@y>"),  # quotes or backticks around the whole value
        ("`&lt;x@y&gt;`", "<x@y>"),
        ("'x@y'", "<x@y>"),
    ],
)
def test_search_message_id_lookup_decodes_an_html_escaped_id(monkeypatch, given, queried):
    # A model can write the receipt's <...> as &lt;...&gt; in a tool call. The
    # old code wrapped that in a second pair of brackets, missed, and reported
    # the miss as an absence (harness report 2026-11-13).
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [(True, {"value": [{"id": "m1", "parentFolderId": "F1"}]})], calls)
    monkeypatch.setattr(oe, "folder_display_name", lambda uid, seg, acct, **kw: "Sent Items")

    out = oe.outlook_search_emails.invoke({"internet_message_id": given}, config=_CFG)

    assert calls[0]["params"]["$filter"] == f"internetMessageId eq '{queried}'"
    assert out == f"[Success]: 1 copy(ies) of Message-ID {queried}:\n\nS:m1\n   Folder: Sent Items\n"


@pytest.mark.parametrize(
    "given", ["<a&b@x>", "<a&notb@x>", "<a&reg.b@x>", "<a&lt@x>", '<"John Doe"@example.com>', '<"a<b>"@x>'],
)
def test_search_message_id_lookup_leaves_a_bare_ampersand_alone(monkeypatch, given):
    # "&" is legal in a Message-ID and ";" is not, so only ";"-terminated
    # entities are decoded. A full html.unescape also decodes bare legacy names
    # ("&not" becomes a not sign), which would turn a real ID into a miss.
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [(True, {"value": []})], calls)

    oe.outlook_search_emails.invoke({"internet_message_id": given}, config=_CFG)

    assert calls[0]["params"]["$filter"] == f"internetMessageId eq '{given}'"


def test_search_message_id_lookup_quotes_a_decoded_apostrophe_for_odata(monkeypatch):
    # The decoded text, not the escaped input, is what reaches the OData
    # literal: an apostrophe that arrived as an entity is still doubled.
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [(True, {"value": []})], calls)

    oe.outlook_search_emails.invoke({"internet_message_id": "&lt;a&#39;b@x&gt;"}, config=_CFG)

    assert calls[0]["params"]["$filter"] == "internetMessageId eq '<a''b@x>'"


@pytest.mark.parametrize(
    "given",
    ["<>", '""', "&lt;&gt;", "Message-ID: <x@y>", "<a@b> <c@d>", "<a@b><c@d>", "<a b@x>", "<a&nbsp;b@x>"],
)
def test_search_message_id_lookup_refuses_what_cannot_be_one_message_id(monkeypatch, given):
    # "I could not parse what you gave me" and "it is not there" are different
    # answers: the first is an [Error] that searches nothing.
    _stub_summary(monkeypatch)
    calls = []
    _bind_graph(monkeypatch, [], calls)

    out = oe.outlook_search_emails.invoke({"internet_message_id": given}, config=_CFG)

    assert out == (
        f'[Error]: internet_message_id "{given}" is not a single Message-ID. Pass one value of the '
        "form <id@host> with no spaces, copied from a send receipt or outlook_get_email. Nothing "
        "was searched, so this says nothing about whether the message exists."
    )
    assert calls == []


def test_render_message_list_spacing_contract(monkeypatch):
    # The shared render helper is the single source of truth for spacing; the
    # header carries its own trailing newline and each message is followed by a
    # blank line.
    _stub_summary(monkeypatch)
    assert oe._render_message_list("HEAD:\n", []) == "HEAD:\n"
    assert oe._render_message_list("HEAD:\n", [{"id": "x"}]) == "HEAD:\n\nS:x\n"
    assert (
        oe._render_message_list("HEAD:\n", [{"id": "x"}, {"id": "y"}])
        == "HEAD:\n\nS:x\n\nS:y\n"
    )


# ---------------------------------------------------------------------------
# Account selection (slice 16 F13 steps 1+3)
#
# _select_account is the single "explicit > configured-default > first" helper
# shared by get_account and get_access_token. These lock the priority order and
# the (account_id, account) pair contract, the get_account/get_access_token
# wiring that routes through it, and the no-op .replace deletion (step 3).
# ---------------------------------------------------------------------------


def _patch_default(monkeypatch, default_id):
    """Pin outlook_default_account_id for the configured-default branch."""
    monkeypatch.setattr(
        "nymeria.config.get_settings",
        lambda: SimpleNamespace(outlook_default_account_id=default_id),
    )


def test_select_account_explicit_present_returns_pair():
    accounts = {"A": {"id": "A"}, "B": {"id": "B"}}
    assert oe._select_account(accounts, "B") == ("B", {"id": "B"})


def test_select_account_explicit_absent_is_refused():
    # An explicit id never falls back to default or another account; naming
    # one outside the visible view is an error that says so.
    accounts = {"A": {"id": "A"}}
    with pytest.raises(OAuthAccountSelectionError, match="'Z' is not available"):
        oe._select_account(accounts, "Z")


def test_select_account_uses_configured_default(monkeypatch):
    _patch_default(monkeypatch, "B")
    accounts = {"A": {"id": "A"}, "B": {"id": "B"}}
    assert oe._select_account(accounts) == ("B", {"id": "B"})


def test_select_account_default_missing_with_several_accounts_refuses(monkeypatch):
    _patch_default(monkeypatch, "Z")  # configured but not in the cache
    accounts = {"A": {"id": "A"}, "B": {"id": "B"}}
    with pytest.raises(OAuthAccountSelectionError, match="Several Outlook accounts"):
        oe._select_account(accounts)


def test_select_account_no_default_with_several_accounts_refuses(monkeypatch):
    # The old "first account" fallback is gone: with two mailboxes and nothing
    # choosing between them, guessing is how mail leaves the wrong mailbox.
    _patch_default(monkeypatch, None)
    accounts = {"A": {"id": "A"}, "B": {"id": "B"}}
    with pytest.raises(OAuthAccountSelectionError, match="Several Outlook accounts"):
        oe._select_account(accounts)


def test_select_account_single_account_needs_no_default(monkeypatch):
    _patch_default(monkeypatch, None)
    assert oe._select_account({"A": {"id": "A"}}) == ("A", {"id": "A"})


def test_select_account_settings_error_only_drops_the_default(monkeypatch):
    def _boom():
        raise RuntimeError("settings unavailable")

    monkeypatch.setattr("nymeria.config.get_settings", _boom)
    assert oe._select_account({"A": {"id": "A"}}) == ("A", {"id": "A"})
    with pytest.raises(OAuthAccountSelectionError):
        oe._select_account({"A": {"id": "A"}, "B": {"id": "B"}})


def test_select_account_binding_beats_the_configured_default(monkeypatch):
    # The thread's binding already narrowed the view to B; a global default of
    # A cannot reach past it.
    _patch_default(monkeypatch, "A")
    view = {"B": {"id": "B"}}
    assert oe._select_account(view, thread_id="t", thread_bound=True) == ("B", {"id": "B"})


def _bind_cache(monkeypatch, accounts):
    cache = {"accounts": dict(accounts)}
    source = SimpleNamespace(
        cache=cache,
        accounts=cache["accounts"],
        persist=lambda c: None,
        thread_bound=False,
    )
    monkeypatch.setattr(og.auth_utils, "resolve_oauth_cache", lambda *a, **k: source)
    return source


def test_get_account_routes_through_select_account(monkeypatch):
    _patch_default(monkeypatch, None)
    _bind_cache(monkeypatch, {"A": {"id": "A"}, "B": {"id": "B"}})
    assert oe.get_account("u1", "B") == {"id": "B"}  # explicit
    with pytest.raises(OAuthAccountSelectionError):
        oe.get_account("u1")  # two accounts, nothing selecting
    with pytest.raises(OAuthAccountSelectionError):
        oe.get_account("u1", "Z")  # explicit-missing


def test_get_account_empty_cache_returns_none(monkeypatch):
    _bind_cache(monkeypatch, {})
    assert oe.get_account("u1") is None


def test_get_access_token_selects_account_for_valid_token(monkeypatch):
    # A non-expired token short-circuits before any refresh; this confirms the
    # selection (default vs explicit) feeds the token read without touching the
    # security-sensitive refresh path.
    _patch_default(monkeypatch, "B")
    future = time.time() + 3600
    accounts = {
        "A": {"id": "A", "access_token": "tokA", "expires_at": future},
        "B": {"id": "B", "access_token": "tokB", "expires_at": future},
    }
    _bind_cache(monkeypatch, accounts)
    assert oe.get_access_token("u1") == "tokB"  # configured default
    assert oe.get_access_token("u1", "A") == "tokA"  # explicit override


def test_get_access_token_refreshes_and_persists_under_selected_key(monkeypatch):
    # An expired token drives the refresh branch; this locks that the resolved
    # account KEY (aid), not just the account value, threads into the write-back
    # cache["accounts"][aid] = account and the persist callback.
    _patch_default(monkeypatch, "B")
    past = time.time() - 10
    accounts = {
        "A": {"id": "A", "access_token": "oldA", "refresh_token": "rA", "expires_at": past},
        "B": {"id": "B", "access_token": "oldB", "refresh_token": "rB", "expires_at": past},
    }
    source = _bind_cache(monkeypatch, accounts)
    persisted = []
    source.persist = lambda cache: persisted.append(cache)

    _stub_policy_client(
        monkeypatch,
        og,
        post=lambda url, **kw: SimpleNamespace(
            status_code=200,
            json=lambda: {
                "access_token": "newB",
                "refresh_token": "rB2",
                "expires_in": 3600,
            },
        ),
    )

    assert oe.get_access_token("u1") == "newB"
    # The configured-default account "B" was refreshed and written back under
    # its own key; the unselected account "A" is untouched.
    assert persisted and persisted[-1]["accounts"]["B"]["access_token"] == "newB"
    assert persisted[-1]["accounts"]["A"]["access_token"] == "oldA"


def test_try_complete_pending_auth_posts_to_bare_token_url(monkeypatch):
    # Step 3 removed a no-op TOKEN_URL.replace("/token", "/token"); lock that the
    # device-code exchange still posts to the bare TOKEN_URL.
    monkeypatch.setattr(
        og.auth_utils,
        "load_token_cache",
        lambda *a, **k: {
            "pending_auth": {"device_code": "dc-1", "expires_at": time.time() + 100}
        },
    )
    posted = {}

    def _fake_post(url, **kwargs):
        posted["url"] = url
        return SimpleNamespace(status_code=400)  # non-200 short-circuits to False

    _stub_policy_client(monkeypatch, og, post=_fake_post)

    assert oe.try_complete_pending_auth("u1") is False
    assert posted["url"] == oe.TOKEN_URL


def test_try_complete_pending_auth_posts_to_the_tenant_token_url(monkeypatch):
    """The legacy device-code exchange follows MICROSOFT_TENANT_ID too: a
    single-tenant app registration 400s the /common endpoint (2026-10-08)."""
    monkeypatch.setattr(
        og.auth_utils,
        "load_token_cache",
        lambda *a, **k: {
            "pending_auth": {"device_code": "dc-1", "expires_at": time.time() + 100}
        },
    )
    posted = {}

    def _fake_post(url, **kwargs):
        posted["url"] = url
        return SimpleNamespace(status_code=400)

    _stub_policy_client(monkeypatch, og, post=_fake_post)
    monkeypatch.setenv("MICROSOFT_TENANT_ID", "contoso.onmicrosoft.com")

    assert oe.try_complete_pending_auth("u1") is False
    assert posted["url"] == "https://login.microsoftonline.com/contoso.onmicrosoft.com/oauth2/v2.0/token"
    assert posted["url"] != oe.TOKEN_URL


# ---------------------------------------------------------------------------
# A search that hits its limit says it is not a total (harness report
# 2026-11-10: "Found 25" hid two customer POs from a management count)
# ---------------------------------------------------------------------------


def test_search_at_the_limit_with_a_next_link_says_more_matches_exist(monkeypatch):
    _stub_summary(monkeypatch)
    _bind_graph(monkeypatch, [(True, {
        "value": [{"id": f"m{i}"} for i in range(3)],
        "@odata.nextLink": "https://graph.microsoft.com/v1.0/me/messages?$skiptoken=X",
    })], [])

    out = oe.outlook_search_emails.invoke({"query": "PO", "limit": 3}, config=_CFG)

    header = out.splitlines()[0]
    assert header.startswith("[Success]: Found 3 email(s) matching 'PO' (limit of 3 reached: more matches exist")
    assert "not a total" in header and "received>=" in header


def test_search_filling_the_limit_without_a_next_link_says_more_may_exist(monkeypatch):
    _stub_summary(monkeypatch)
    _bind_graph(monkeypatch, [(True, {"value": [{"id": f"m{i}"} for i in range(3)]})], [])
    out = oe.outlook_search_emails.invoke({"query": "PO", "limit": 3}, config=_CFG)
    assert "(limit of 3 reached: more matches may exist" in out


def test_search_under_the_limit_adds_no_note(monkeypatch):
    _stub_summary(monkeypatch)
    _bind_graph(monkeypatch, [(True, {"value": [{"id": "m1"}, {"id": "m2"}]})], [])
    out = oe.outlook_search_emails.invoke({"query": "PO", "limit": 3}, config=_CFG)
    assert "limit of" not in out


def test_search_queries_mode_notes_the_cap_per_query(monkeypatch):
    _stub_summary(monkeypatch)
    _bind_graph(monkeypatch, [
        (True, {"value": [{"id": "a1"}, {"id": "a2"}]}),
        (True, {"value": [{"id": "b1"}]}),
    ], [])
    out = oe.outlook_search_emails.invoke({"queries": "alpha | beta", "limit": 2}, config=_CFG)
    alpha, beta = out.split("matching 'alpha'")[1], out.split("matching 'beta'")[1]
    assert "(limit of 2 reached" in alpha.split("matching")[0]
    assert "limit of" not in beta
