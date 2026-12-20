"""The server reads a raw typed command line as the user typed it.

A terminal client may forward a slash line to ``POST /commands/execute``
exactly as typed. The shipped Python terminal client never did: it split the
line with ``shlex`` (an apostrophe failed there, before anything was sent),
dropped every ``--json`` token, and rebuilt the line from the catalog path,
so the quotes and runs of spaces a user typed never reached the server
(``/memory save k "a  b"`` arrived as ``/memory save k a  b`` and was
stored as ``a b``). This file pins the server's OWN reading of the raw line, through
the real route, before any client relies on forwarding byte for byte.

Each case asserts what reached the backend door (the value a handler stores,
searches or renames to) or the arguments a handler was bound with, never
only "no error". The memory, thread rename and notepad handlers run for real
against a recording backend. Three handlers whose real bodies reach further
(``/auth test``, ``/tools list``, ``/background set-url``) are swapped for a
recorder of their bound arguments, the seam the other command tests use.

Server misreadings found while writing this file are strict xfails that
state the reading the user meant, so a fix turns each into a failure that
points here: two apostrophes in prose pair up as quotes and vanish; an inch
mark in free text is refused as an unbalanced quote; backslashes are eaten
as escapes; a quoted value starting with two dashes is still read as an
option; and an apostrophe in a single-word argument is refused, so a memory
key saved as ``Bob's`` cannot be deleted by the same spelling.

Edges left out on purpose: a non-breaking space between command words (the
server answers with its own "did you mean"), typographic double quotes (plain
characters, they never group), upper-case flags such as ``--YES`` (flags are
case sensitive, only command words fold), and multi-line pastes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nymeria.api.routers import commands as commands_router
from nymeria.core import command_hooks
from nymeria.core.accounts import AuthenticatedUser
from nymeria.core.command_params import BoundArgs
from nymeria.core.command_service import (
    CommandBackendClient,
    CommandService,
    _CommandExecutor,
)

THREAD = "thread-raw-line"

# Handlers replaced by a recorder of their bound arguments: their real bodies
# reach the credential-request store, the tools API and the settings writer.
_RECORDED_HANDLERS = ("auth.test", "tools.list", "background.set_url")


class _RecordingBackend:
    """The backend doors the real memory, rename and notepad handlers call,
    recorded, with nothing behind them."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.gated: list[str] = []

    def require_thread_access(self, thread_id: str) -> None:
        self.gated.append(thread_id)

    async def save_memory(self, user_id: str, key: str, value: str) -> dict[str, Any]:
        self.calls.append(("save_memory", key, value))
        return {}

    async def forget_memory(self, user_id: str, key: str) -> dict[str, Any]:
        self.calls.append(("forget_memory", key))
        return {}

    async def search_memories(self, user_id: str, query: str) -> list[dict[str, Any]]:
        self.calls.append(("search_memories", query))
        return []

    async def update_thread_metadata(
        self, thread_id: str, user_id: str, **fields: Any
    ) -> dict[str, Any]:
        self.calls.append(("update_thread_metadata", fields))
        return {}

    async def write_thread_notepad(
        self, thread_id: str, content: str, mode: str = "append"
    ) -> str:
        self.calls.append(("write_thread_notepad", content, mode))
        return "[Saved]: Notepad updated."


@dataclass
class _Server:
    client: TestClient
    backend: _RecordingBackend
    ran: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    @property
    def doors(self) -> list[tuple[Any, ...]]:
        return self.backend.calls

    def send(self, line: str, *, forms: bool = True) -> dict[str, Any]:
        """POST the line as the terminal client does: the body of
        ``triggers/api_client.py`` ``execute_command`` with the line as is."""
        response = self.client.post(
            "/commands/execute",
            json={
                "command": line,
                "thread_id": THREAD,
                "source": "cli",
                "actor": "user",
                "surface": "cli",
                "supports_forms": forms,
            },
        )
        assert response.status_code == 200, response.text
        return response.json()

    def clear(self) -> None:
        self.backend.calls.clear()
        self.ran.clear()


def _record_handler(
    monkeypatch: pytest.MonkeyPatch,
    command_id: str,
    ran: list[tuple[str, dict[str, Any]]],
) -> None:
    method = "_cmd_" + command_id.replace(".", "_")
    # A renamed handler fails here instead of quietly recording nothing.
    assert hasattr(_CommandExecutor, method), method

    async def _recorder(self: Any, bound: BoundArgs) -> str:
        ran.append((command_id, dict(bound.values)))
        return f"ran {command_id}"

    monkeypatch.setattr(_CommandExecutor, method, _recorder)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Server:
    from nymeria.core import user_aliases

    # A per-test alias table: aliases are created through the route below.
    monkeypatch.setattr(
        user_aliases, "_repo", user_aliases.UserAliasesRepo(tmp_path / "accounts.db")
    )
    # Command hooks are per-user config under the checkout's data dir; none
    # may rewrite a line here.
    monkeypatch.setattr(
        command_hooks, "_resolve_registry", lambda user_id, thread_id: None
    )
    service = CommandService()
    monkeypatch.setattr(commands_router, "get_command_service", lambda: service)
    backend = _RecordingBackend()
    monkeypatch.setattr(
        CommandBackendClient,
        "from_context",
        classmethod(lambda cls, ctx, **kwargs: backend),
    )
    ran: list[tuple[str, dict[str, Any]]] = []
    for command_id in _RECORDED_HANDLERS:
        _record_handler(monkeypatch, command_id, ran)

    owner = AuthenticatedUser(
        id="raw-line-owner",
        email="owner@example.test",
        display_name="Owner",
        role="admin",
    )

    async def verify_api_key() -> AuthenticatedUser:
        return owner

    app = FastAPI()
    app.include_router(commands_router.create_commands_router(verify_api_key))
    return _Server(client=TestClient(app), backend=backend, ran=ran)


def _form_submit(result: dict[str, Any]) -> str:
    form = (result.get("data") or {}).get("form")
    assert form is not None, result["markdown"]
    return form["tabs"][0]["submit"]["command"]


# -- quotes and runs of spaces ---------------------------------------------


@pytest.mark.parametrize(
    ("line", "door"),
    [
        pytest.param(
            '/memory save k "a  b"', ("save_memory", "k", "a  b"), id="double-quoted"
        ),
        pytest.param(
            "/memory save k 'a  b'", ("save_memory", "k", "a  b"), id="single-quoted"
        ),
        pytest.param(
            '/memory save "my  key" some value',
            ("save_memory", "my  key", "some value"),
            id="quoted-key",
        ),
        pytest.param(
            '/memory search "two  spaces"',
            ("search_memories", "two  spaces"),
            id="quoted-query",
        ),
        pytest.param(
            '/thread rename "Q3  plan" final',
            ("update_thread_metadata", {"title": "Q3  plan final"}),
            id="quoted-words-in-a-title",
        ),
        pytest.param(
            '/notepad write "a  b"  c',
            ("write_thread_notepad", '"a  b"  c', "append"),
            id="raw-tail-keeps-quotes-and-runs",
        ),
    ],
)
def test_a_quoted_value_keeps_its_inner_spaces(
    server: _Server, line: str, door: tuple[Any, ...]
) -> None:
    result = server.send(line)

    assert result["success"] is True, result["markdown"]
    assert server.doors == [door]


@pytest.mark.parametrize(
    ("line", "door"),
    [
        ("/memory save k a  b", ("save_memory", "k", "a b")),
        ("/title New  name", ("update_thread_metadata", {"title": "New name"})),
    ],
)
def test_an_unquoted_run_of_spaces_in_free_text_folds_to_one(
    server: _Server, line: str, door: tuple[Any, ...]
) -> None:
    """Shell reading: words are split, then joined by one space. Quoting is
    how a run survives (the test above). The first line is also exactly what
    the Python client's rebuild sent for ``/memory save k "a  b"``."""
    server.send(line)

    assert server.doors == [door]


# -- apostrophes, unbalanced quotes, other punctuation ----------------------


@pytest.mark.parametrize(
    ("line", "door"),
    [
        pytest.param(
            "/memory save note Bob's plan",
            ("save_memory", "note", "Bob's plan"),
            id="apostrophe-in-a-rest-value",
        ),
        pytest.param(
            "/thread rename Bob's plan",
            ("update_thread_metadata", {"title": "Bob's plan"}),
            id="apostrophe-in-a-title",
        ),
        pytest.param(
            "/memory search don't",
            ("search_memories", "don't"),
            id="apostrophe-in-a-query",
        ),
        pytest.param(
            "/thread rename Bob\u2019s and Sue\u2019s plan",
            ("update_thread_metadata", {"title": "Bob\u2019s and Sue\u2019s plan"}),
            id="typographic-apostrophes",
        ),
        pytest.param(
            "/memory save k #tag here",
            ("save_memory", "k", "#tag here"),
            id="hash-is-not-a-comment",
        ),
        pytest.param(
            "/memory save dir C:\\Users\\",
            ("save_memory", "dir", "C:\\Users\\"),
            id="trailing-backslash",
        ),
        pytest.param(
            "/notepad write it's  Bob's \"draft\" C:\\tmp",
            ("write_thread_notepad", "it's  Bob's \"draft\" C:\\tmp", "append"),
            id="raw-tail-takes-anything",
        ),
    ],
)
def test_prose_punctuation_in_free_text_arrives_as_typed(
    server: _Server, line: str, door: tuple[Any, ...]
) -> None:
    result = server.send(line)

    assert result["success"] is True, result["markdown"]
    assert server.doors == [door]


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Server misreading: with two apostrophes the line is balanced for "
        "shlex, so they pair up as quotes and are deleted (one apostrophe "
        "fails shlex and the whitespace fallback keeps it). "
        "command_service._split_args and the whole-line split in "
        "_parse_for_registry."
    ),
)
@pytest.mark.parametrize(
    ("line", "door"),
    [
        (
            "/thread rename Bob's and Sue's plan",
            ("update_thread_metadata", {"title": "Bob's and Sue's plan"}),
        ),
        ("/memory save note it's Bob's plan", ("save_memory", "note", "it's Bob's plan")),
    ],
)
def test_two_apostrophes_in_free_text_are_kept(
    server: _Server, line: str, door: tuple[Any, ...]
) -> None:
    server.send(line)

    assert server.doors == [door]


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Server misreading: a free-text value with a lone double quote (an "
        "inch mark) is refused as 'Unbalanced quote in arguments.' even when "
        "the command declares no options for the quote to belong to. "
        "command_params.bind_args, the unbalanced-quote check."
    ),
)
@pytest.mark.parametrize(
    ("line", "door"),
    [
        ('/memory save tv 55" screen', ("save_memory", "tv", '55" screen')),
        ("/memory save height 6'2\"", ("save_memory", "height", "6'2\"")),
    ],
)
def test_an_unbalanced_double_quote_in_free_text_is_kept(
    server: _Server, line: str, door: tuple[Any, ...]
) -> None:
    server.send(line)

    assert server.doors == [door]


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Server misreading: POSIX shlex treats a backslash as an escape, so "
        "a Windows path loses its separators (C:\\Users\\me becomes "
        "C:Usersme); a TRAILING backslash makes shlex fail and every "
        "backslash survives. command_service._split_args."
    ),
)
@pytest.mark.parametrize(
    ("line", "door"),
    [
        ("/memory save dir C:\\Users\\me", ("save_memory", "dir", "C:\\Users\\me")),
        ("/thread rename a\\b", ("update_thread_metadata", {"title": "a\\b"})),
        ("/memory save C:\\temp v", ("save_memory", "C:\\temp", "v")),
    ],
)
def test_backslashes_in_arguments_are_kept(
    server: _Server, line: str, door: tuple[Any, ...]
) -> None:
    server.send(line)

    assert server.doors == [door]


def test_an_apostrophe_in_a_single_word_argument_fails_without_running(
    server: _Server,
) -> None:
    """A command whose arguments are all single words (no free tail) refuses
    an unbalanced quote outright: nothing runs, and the error says why.
    Quoting the word is the way through."""
    refused = server.send("/memory delete Bob's --yes")

    assert refused["success"] is False
    assert refused["markdown"].startswith(
        "**Error:** Unbalanced quote in arguments."
    )
    assert server.doors == []

    quoted = server.send("/memory delete \"Bob's\" --yes")

    assert quoted["success"] is True, quoted["markdown"]
    assert server.doors == [("forget_memory", "Bob's")]


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Server misreading: /memory save Bob's v stores the key Bob's (its "
        "rest param exempts apostrophes), but /memory delete Bob's is refused "
        "as an unbalanced quote (single positional, no exemption). "
        "command_params.bind_args, the has_free_tail exemption."
    ),
)
def test_a_key_saved_with_an_apostrophe_deletes_by_the_same_spelling(
    server: _Server,
) -> None:
    server.send("/memory save Bob's v")
    assert server.doors == [("save_memory", "Bob's", "v")]

    server.send("/memory delete Bob's --yes")

    assert server.doors[-1] == ("forget_memory", "Bob's")


# -- a literal --json ---------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "door", "markdown"),
    [
        pytest.param(
            "/memory save k note --json",
            ("save_memory", "k", "note --json"),
            "**Done.** Saved memory 'k'.",
            id="inside-a-rest-value",
        ),
        pytest.param(
            "/notepad write draft --json",
            ("write_thread_notepad", "draft --json", "append"),
            "**Done.** Notepad updated.",
            id="inside-a-raw-tail",
        ),
        pytest.param(
            "/memory search notes -- --json",
            ("search_memories", "notes -- --json"),
            "No memories matching 'notes -- --json'.",
            id="after-a-literal-double-dash",
        ),
    ],
)
def test_a_literal_json_token_is_an_ordinary_argument(
    server: _Server, line: str, door: tuple[Any, ...], markdown: str
) -> None:
    """``--json`` was the Python client's own output switch. The server has
    no such flag: inside free text it is just a word, and the answer is the
    usual human markdown."""
    result = server.send(line)

    assert result["markdown"] == markdown
    assert server.doors == [door]


def test_json_where_an_option_may_stand_is_an_unknown_option(server: _Server) -> None:
    """Before a free tail starts, a ``--word`` is read as an option, and
    ``--json`` gets the same answer as any option the command lacks."""
    result = server.send("/memory search --json")

    assert result["success"] is False
    assert result["markdown"].startswith("**Error:** Unknown option `--json`.")
    assert server.doors == []

    other = server.send("/memory search --jsonish")

    assert other["markdown"] == result["markdown"].replace("--json", "--jsonish")


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Server misreading: quotes are gone before binding, so a QUOTED "
        "value starting with two dashes is still read as an option "
        "('Unknown option'). command_params.bind_args reads the shlex "
        "tokens of command_service._split_args, which carry no quoted mark."
    ),
)
@pytest.mark.parametrize(
    ("line", "door"),
    [
        ('/memory save k "--json"', ("save_memory", "k", "--json")),
        ('/memory search "--force"', ("search_memories", "--force")),
    ],
)
def test_a_quoted_value_starting_with_two_dashes_is_a_value(
    server: _Server, line: str, door: tuple[Any, ...]
) -> None:
    server.send(line)

    assert server.doors == [door]


# -- spellings of the command words ----------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        pytest.param("/memory save k v", id="canonical"),
        pytest.param("/memory-save k v", id="hyphen-flat"),
        pytest.param("/memory_save k v", id="underscore-flat"),
        pytest.param("/MEMORY SAVE k v", id="upper-case"),
        pytest.param("/Memory Save k v", id="title-case"),
        pytest.param("/MEMORY-SAVE k v", id="upper-case-hyphen"),
        pytest.param("   /memory save k v   ", id="leading-and-trailing-spaces"),
        pytest.param("\t/memory save k v\n", id="leading-tab-trailing-newline"),
        pytest.param("/memory\tsave\tk\tv", id="tabs-between-words"),
        pytest.param("/memory save  k v", id="doubled-space-before-arguments"),
        pytest.param("/memory  save  k  v", id="doubled-spaces-everywhere"),
    ],
)
def test_every_spelling_of_the_command_words_runs_the_same_command(
    server: _Server, line: str
) -> None:
    result = server.send(line)

    assert result["success"] is True, result["markdown"]
    assert result["command"] == "memory save"
    assert server.doors == [("save_memory", "k", "v")]
    # Through the route's own thread gate, as a forwarded line always is.
    assert server.backend.gated == [THREAD]


@pytest.mark.parametrize(
    "line",
    [
        "/background set-url http://Llm.Example:8080/V1",
        "/background set_url http://Llm.Example:8080/V1",
        "/BACKGROUND SET-URL http://Llm.Example:8080/V1",
        "/background\tset-url  http://Llm.Example:8080/V1",
    ],
)
def test_hyphen_and_underscore_spellings_of_a_subcommand_agree(
    server: _Server, line: str
) -> None:
    result = server.send(line)

    assert result["command"] == "background set-url"
    # Command words fold; the argument keeps its case.
    assert server.ran == [
        ("background.set_url", {"base_url": "http://Llm.Example:8080/V1"})
    ]


def test_upper_case_command_words_leave_the_arguments_as_typed(server: _Server) -> None:
    server.send("/MEMORY SAVE Key Some Value")

    assert server.doors == [("save_memory", "Key", "Some Value")]


@pytest.mark.parametrize(
    ("line", "content"),
    [
        ("/notepad write  draft  note  ", "draft  note"),
        ("/notepad\twrite\tdraft  note", "draft  note"),
        ("/NOTEPAD WRITE draft", "draft"),
    ],
)
def test_a_raw_tail_starts_after_the_command_words_whatever_the_spacing(
    server: _Server, line: str, content: str
) -> None:
    """For a command that reads its raw tail, the spacing between the
    command words and the tail is not content; runs inside the tail are."""
    server.send(line)

    assert server.doors == [("write_thread_notepad", content, "append")]


# -- catalog aliases ---------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "command", "door"),
    [
        pytest.param(
            "/memory_forget k --yes",
            "memory delete",
            ("forget_memory", "k"),
            id="flat-whole-path-alias",
        ),
        pytest.param(
            "/memory forget k --yes",
            "memory delete",
            ("forget_memory", "k"),
            id="two-word-whole-path-alias",
        ),
        pytest.param(
            "/Memory-Forget k --yes",
            "memory delete",
            ("forget_memory", "k"),
            id="alias-hyphen-and-case",
        ),
        pytest.param(
            "/thread_rename New name",
            "thread rename",
            ("update_thread_metadata", {"title": "New name"}),
            id="flat-alias-of-a-subcommand",
        ),
        pytest.param(
            "/thread-rename New name",
            "thread rename",
            ("update_thread_metadata", {"title": "New name"}),
            id="flat-alias-hyphen",
        ),
        pytest.param(
            "/title New name",
            "thread rename",
            ("update_thread_metadata", {"title": "New name"}),
            id="root-shaped-alias-of-a-deeper-command",
        ),
        pytest.param(
            "/TITLE\tNew name",
            "thread rename",
            ("update_thread_metadata", {"title": "New name"}),
            id="root-shaped-alias-upper-case-tab",
        ),
        pytest.param(
            "/rename New name",
            "thread rename",
            ("update_thread_metadata", {"title": "New name"}),
            id="listed-alias",
        ),
    ],
)
def test_a_catalog_alias_runs_its_command(
    server: _Server, line: str, command: str, door: tuple[Any, ...]
) -> None:
    result = server.send(line)

    assert result["success"] is True, result["markdown"]
    assert result["command"] == command
    assert server.doors == [door]


@pytest.mark.parametrize("line", ["/tools_core", "/tools core", "/Tools-Core", "/TOOLS  CORE"])
def test_an_alias_that_carries_an_argument_supplies_it(server: _Server, line: str) -> None:
    result = server.send(line)

    assert result["command"] == "tools list"
    assert server.ran == [("tools.list", {"filter": "core", "all": False})]


# -- per-user aliases ---------------------------------------------------------


def test_an_alias_word_is_unknown_until_the_user_creates_it(server: _Server) -> None:
    before = server.send("/nk color blue")

    assert before["success"] is False
    assert "Unknown command `/nk`" in before["markdown"]
    assert server.doors == []

    created = server.send("/alias create nk memory save")
    assert created["success"] is True, created["markdown"]

    server.send("/nk color blue")

    assert server.doors == [("save_memory", "color", "blue")]


@pytest.fixture
def aliased(server: _Server) -> _Server:
    for line in (
        "/alias create nk memory save",
        "/alias create my-note memory save",
        "/alias create cb memory save color",
    ):
        created = server.send(line)
        assert created["success"] is True, created["markdown"]
    server.clear()
    return server


@pytest.mark.parametrize(
    ("line", "door"),
    [
        pytest.param(
            '/nk color "deep  blue"',
            ("save_memory", "color", "deep  blue"),
            id="quoted-tail",
        ),
        pytest.param("/NK color blue", ("save_memory", "color", "blue"), id="upper-case"),
        pytest.param(
            "/nk\tcolor  blue", ("save_memory", "color", "blue"), id="tab-and-run"
        ),
        pytest.param(
            "   /nk color blue  ", ("save_memory", "color", "blue"), id="outer-spaces"
        ),
        pytest.param(
            "/nk note Bob's plan",
            ("save_memory", "note", "Bob's plan"),
            id="apostrophe-tail",
        ),
        pytest.param("/my-note k v", ("save_memory", "k", "v"), id="hyphen-name"),
        pytest.param("/my_note k v", ("save_memory", "k", "v"), id="underscore-name"),
        pytest.param("/MY-NOTE k v", ("save_memory", "k", "v"), id="upper-hyphen-name"),
        pytest.param(
            '/cb "deep  blue"',
            ("save_memory", "color", "deep  blue"),
            id="alias-carrying-an-argument",
        ),
    ],
)
def test_a_user_alias_expands_with_its_tail_as_typed(
    aliased: _Server, line: str, door: tuple[Any, ...]
) -> None:
    result = aliased.send(line)

    assert result["success"] is True, result["markdown"]
    assert result["command"] == "memory save"
    assert aliased.doors == [door]


# -- verbatim rest parameter --------------------------------------------------


@pytest.mark.parametrize(
    ("line", "values"),
    [
        pytest.param(
            "/auth test K7Q2 pa\"ss  wo'rd --x",
            "pa\"ss  wo'rd --x",
            id="quotes-runs-and-dashes",
        ),
        pytest.param(
            '/auth test K7Q2 {"type": "sa",  "key": "a b"}',
            '{"type": "sa",  "key": "a b"}',
            id="json-key-file",
        ),
        pytest.param(
            '/auth test K7Q2 "quoted  value"', '"quoted  value"', id="quotes-kept"
        ),
        pytest.param("/auth test K7Q2 --json", "--json", id="literal-json-token"),
        pytest.param(
            "/auth test K7Q2 C:\\Users\\me", "C:\\Users\\me", id="backslashes"
        ),
        pytest.param(
            '/AUTH\tTEST K7Q2 "quoted  value"',
            '"quoted  value"',
            id="upper-case-and-tab",
        ),
        pytest.param(
            "/auth_test K7Q2 it's \"x", "it's \"x", id="flat-alias-unbalanced"
        ),
        pytest.param("/auth test  K7Q2  a  b", "a  b", id="doubled-spaces-around-code"),
    ],
)
def test_a_verbatim_tail_arrives_byte_for_byte(
    server: _Server, line: str, values: str
) -> None:
    result = server.send(line)

    assert result["command"] == "auth test"
    assert server.ran == [("auth.test", {"code": "K7Q2", "values": values})]


def test_a_verbatim_tail_loses_only_its_outer_whitespace(server: _Server) -> None:
    """The line is stripped before the tail is cut, so a value with
    leading or trailing spaces arrives without them."""
    server.send("/auth test K7Q2   two  words  ")

    assert server.ran == [("auth.test", {"code": "K7Q2", "values": "two  words"})]


# -- --yes on a confirm-gated command -----------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "/memory delete k --yes",
        "/memory delete k -y",
        "/memory delete --yes k",
        "/memory delete k\t--yes",
        "/memory_forget k -y",
        "/MEMORY DELETE k --yes",
    ],
)
def test_yes_is_stripped_and_skips_the_question(server: _Server, line: str) -> None:
    result = server.send(line)

    assert result["success"] is True, result["markdown"]
    assert not (result["data"] or {}).get("form")
    # Ran once, and the flag never reached the handler as part of the key.
    assert server.doors == [("forget_memory", "k")]


def test_a_form_capable_human_is_asked_and_nothing_runs(server: _Server) -> None:
    result = server.send("/memory delete k")

    assert server.doors == []
    assert result["success"] is True
    assert "cannot be undone" in result["markdown"]
    assert _form_submit(result) == "memory delete k --yes"


def test_the_confirm_question_resends_the_line_as_typed(server: _Server) -> None:
    asked = server.send('/MEMORY  DELETE "my  key"')

    assert server.doors == []
    confirm_line = _form_submit(asked)
    assert confirm_line == 'MEMORY  DELETE "my  key" --yes'

    server.send("/" + confirm_line)

    assert server.doors == [("forget_memory", "my  key")]


@pytest.mark.parametrize("line", ["/memory delete k", "/memory_forget k"])
def test_a_formless_caller_acts_at_once(server: _Server, line: str) -> None:
    result = server.send(line, forms=False)

    assert result["success"] is True, result["markdown"]
    assert not (result["data"] or {}).get("form")
    assert server.doors == [("forget_memory", "k")]
