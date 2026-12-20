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

The reading is ``core/command_split.py`` (a command line is not a shell
line): words split on white space with quotes for grouping, a quote groups
only where a word starts (or after ``=``, or after a closing quote) and
closes only where a word can end, a backslash escapes only inside double
quotes, a quoted word is a value and never an option, and a rest param's free
text arrives as typed. The server misreadings this file first found under
the old shell reading (two apostrophes pairing up and vanishing, an inch mark
refused, backslashes eaten, a quoted ``--json`` read as an option, a key
saved as ``Bob's`` that could not be deleted by the same spelling) are
ordinary passing cases here now. The end of the file drives every server
and client producer of a command line through the same route: what each
emits for awkward values must come back as the same values.

Edges left out on purpose: a non-breaking space between command words (the
server answers with its own "did you mean"), typographic double quotes (plain
characters, they never group), and upper-case flags such as ``--YES`` (flags
are case sensitive, only command words fold).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cli_fixtures import run
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nymeria.api.routers import commands as commands_router
from nymeria.core import command_hooks
from nymeria.core.accounts import AuthenticatedUser
from nymeria.core.command_params import BoundArgs, CommandParam
from nymeria.core.command_service import (
    CommandBackendClient,
    CommandService,
    _CommandExecutor,
)
from nymeria.core.command_service import CommandContext as ExecutionContext
from nymeria.triggers.cli.commands import CommandContext, ListCommandOutputSink
from nymeria.triggers.cli.commands.form_contract import form_spec_from_payload
from nymeria.triggers.cli.rendering.form_panel import FormResult

THREAD = "thread-raw-line"

# Handlers replaced by a recorder of their bound arguments: their real bodies
# reach the credential-request store, the tools API, the settings writer and
# Claude Code on the host.
_RECORDED_HANDLERS = ("auth.test", "tools.list", "background.set_url", "code")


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
            '/thread rename "Q3  plan"',
            ("update_thread_metadata", {"title": "Q3  plan"}),
            id="quoted-title",
        ),
        pytest.param(
            '/memory save k "  padded  "',
            ("save_memory", "k", "  padded  "),
            id="outer-spaces-kept-inside-quotes",
        ),
        pytest.param(
            "/memory save k ''", ("save_memory", "k", ""), id="empty-quoted-value"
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
    """A free tail that is exactly one quoted word is that word's content:
    the way a form submit, and a user, sends a value with outer spaces."""
    result = server.send(line)

    assert result["success"] is True, result["markdown"]
    assert server.doors == [door]


@pytest.mark.parametrize(
    ("line", "door"),
    [
        pytest.param(
            "/memory save k a  b", ("save_memory", "k", "a  b"), id="run-of-spaces"
        ),
        pytest.param(
            "/title New  name",
            ("update_thread_metadata", {"title": "New name"}),
            id="run-in-a-title-via-alias",
        ),
        pytest.param(
            "/memory save q one\ntwo\n\nthree",
            ("save_memory", "q", "one\ntwo\n\nthree"),
            id="line-breaks",
        ),
        pytest.param(
            "/memory save q a\tb", ("save_memory", "q", "a\tb"), id="tab"
        ),
        pytest.param(
            '/memory save q He said "go now" loudly',
            ("save_memory", "q", 'He said "go now" loudly'),
            id="quoted-phrase-in-the-middle",
        ),
        pytest.param(
            '/thread rename "Q3  plan" final',
            ("update_thread_metadata", {"title": '"Q3 plan" final'}),
            id="leading-quoted-phrase",
        ),
        pytest.param(
            "/memory save q it's 'quoted' C:\\x\\ y",
            ("save_memory", "q", "it's 'quoted' C:\\x\\ y"),
            id="quotes-and-backslashes",
        ),
        pytest.param(
            "/memory save q a  b  \t ",
            ("save_memory", "q", "a  b"),
            id="outer-white-space-is-not-content",
        ),
    ],
)
def test_free_text_arrives_as_typed(
    server: _Server, line: str, door: tuple[Any, ...]
) -> None:
    """A rest param takes its source text from the first word to the last,
    exactly as typed. The shell reading folded every run (``a  b`` became
    ``a b``, a line break a space) and dropped grouping quotes from the
    middle of a sentence (``He said go now loudly``)."""
    result = server.send(line)

    assert result["success"] is True, result["markdown"]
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


@pytest.mark.parametrize(
    ("line", "door"),
    [
        pytest.param(
            "/thread rename Bob's and Sue's plan",
            ("update_thread_metadata", {"title": "Bob's and Sue's plan"}),
            id="two-inside-words",
        ),
        pytest.param(
            "/memory save note it's Bob's plan",
            ("save_memory", "note", "it's Bob's plan"),
            id="two-in-a-rest-value",
        ),
        pytest.param(
            "/memory save k 'tis the season, isn't it",
            ("save_memory", "k", "'tis the season, isn't it"),
            id="one-opening-a-word-and-one-inside-a-later-word",
        ),
        pytest.param(
            "/memory save k 'it's here'",
            ("save_memory", "k", "it's here"),
            id="inside-a-single-quoted-value",
        ),
    ],
)
def test_two_apostrophes_in_free_text_are_kept(
    server: _Server, line: str, door: tuple[Any, ...]
) -> None:
    """A quote groups only where a word starts and closes only where a word
    can end, so the apostrophes of English never pair up as quotes (the
    shell reading turned the first line into ``Bobs and Sues plan``)."""
    result = server.send(line)

    assert result["success"] is True, result["markdown"]
    assert server.doors == [door]


@pytest.mark.parametrize(
    ("line", "door"),
    [
        ('/memory save tv 55" screen', ("save_memory", "tv", '55" screen')),
        ("/memory save height 6'2\"", ("save_memory", "height", "6'2\"")),
        ('/memory delete 55" --yes', ("forget_memory", '55"')),
    ],
)
def test_a_quote_inside_a_word_is_an_ordinary_character(
    server: _Server, line: str, door: tuple[Any, ...]
) -> None:
    """The shell reading refused an inch mark as an unbalanced quote."""
    result = server.send(line)

    assert result["success"] is True, result["markdown"]
    assert server.doors == [door]


@pytest.mark.parametrize(
    ("line", "door"),
    [
        ("/memory save dir C:\\Users\\me", ("save_memory", "dir", "C:\\Users\\me")),
        ("/thread rename a\\b", ("update_thread_metadata", {"title": "a\\b"})),
        ("/memory save C:\\temp v", ("save_memory", "C:\\temp", "v")),
        pytest.param(
            '/memory save k "C:\\Users\\me"',
            ("save_memory", "k", "C:\\Users\\me"),
            id="kept-inside-double-quotes-before-other-characters",
        ),
        pytest.param(
            '/memory save k "say \\"hi\\" \\\\ bye"',
            ("save_memory", "k", 'say "hi" \\ bye'),
            id="escapes-a-quote-or-a-backslash-inside-double-quotes",
        ),
        pytest.param(
            "/memory save k 'a\\\"b'",
            ("save_memory", "k", 'a\\"b'),
            id="literal-inside-single-quotes",
        ),
    ],
)
def test_backslashes_in_arguments_are_kept(
    server: _Server, line: str, door: tuple[Any, ...]
) -> None:
    """Outside quotes a backslash is an ordinary character (the shell
    reading turned ``C:\\Users\\me`` into ``C:Usersme``). Inside double
    quotes it escapes only a double quote or a backslash, which is how a
    client that quotes with double quotes and backslashes is read."""
    result = server.send(line)

    assert result["success"] is True, result["markdown"]
    assert server.doors == [door]


@pytest.mark.parametrize(
    "line",
    [
        pytest.param("/memory delete 'tis --yes", id="apostrophe-single-word"),
        pytest.param('/memory delete "my key --yes', id="double-quote-single-word"),
        pytest.param(
            '/memory save "my key some value', id="before-the-free-text-starts"
        ),
    ],
)
def test_a_quote_that_never_closes_where_words_are_expected_fails_without_running(
    server: _Server, line: str
) -> None:
    """Where the declaration expects single words, an opening quote that
    never closes is grouping gone wrong: nothing runs, and the error says
    why. A real word-opening apostrophe is quoted to get through."""
    refused = server.send(line)

    assert refused["success"] is False
    assert refused["markdown"].startswith("**Error:** Unbalanced quote in arguments.")
    assert server.doors == []

    quoted = server.send("/memory delete \"'tis\" --yes")

    assert quoted["success"] is True, quoted["markdown"]
    assert server.doors == [("forget_memory", "'tis")]


@pytest.mark.parametrize(
    ("line", "door"),
    [
        pytest.param(
            "/memory save k 'tis the season",
            ("save_memory", "k", "'tis the season"),
            id="apostrophe",
        ),
        pytest.param(
            '/memory save k He said "go',
            ("save_memory", "k", 'He said "go'),
            id="double-quote",
        ),
        pytest.param(
            "/memory save 'tis v",
            ("save_memory", "'tis", "v"),
            id="apostrophe-before-the-free-text",
        ),
    ],
)
def test_a_quote_that_never_closes_in_free_text_is_an_ordinary_character(
    server: _Server, line: str, door: tuple[Any, ...]
) -> None:
    result = server.send(line)

    assert result["success"] is True, result["markdown"]
    assert server.doors == [door]


def test_a_key_saved_with_an_apostrophe_deletes_by_the_same_spelling(
    server: _Server,
) -> None:
    """The shell reading stored ``Bob's`` and then refused to delete it."""
    server.send("/memory save Bob's v")
    assert server.doors == [("save_memory", "Bob's", "v")]

    result = server.send("/memory delete Bob's --yes")

    assert result["success"] is True, result["markdown"]
    assert server.doors[-1] == ("forget_memory", "Bob's")


# -- a literal --json, and quoted words that look like options -----------------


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


@pytest.mark.parametrize(
    ("line", "door"),
    [
        ('/memory save k "--json"', ("save_memory", "k", "--json")),
        ('/memory search "--force"', ("search_memories", "--force")),
        ("/memory save '-y' v", ("save_memory", "-y", "v")),
    ],
)
def test_a_quoted_value_starting_with_dashes_is_a_value(
    server: _Server, line: str, door: tuple[Any, ...]
) -> None:
    """Quoting is how a user says "this is a value". The shell reading lost
    the quotes before binding and answered ``Unknown option``."""
    result = server.send(line)

    assert result["success"] is True, result["markdown"]
    assert server.doors == [door]


@pytest.mark.parametrize(
    ("line", "values"),
    [
        pytest.param(
            '/code --dir="C:\\My Projects\\app" --mode plan fix it',
            {
                "new": False,
                "resume": False,
                "dir": "C:\\My Projects\\app",
                "mode": "plan",
                "prompt": "fix it",
            },
            id="quote-opening-after-equals",
        ),
        pytest.param(
            "/code --dir='it'\"'\"'s here' go",
            {"new": False, "resume": False, "dir": "it's here", "prompt": "go"},
            id="shlex-quoted-apostrophe-after-equals",
        ),
        pytest.param(
            '/code --dir "--weird" go',
            {"new": False, "resume": False, "dir": "--weird", "prompt": "go"},
            id="quoted-dashes-as-an-option-value",
        ),
        pytest.param(
            '/code "--new"',
            {"new": False, "resume": False, "prompt": "--new"},
            id="quoted-flag-spelling-is-the-prompt",
        ),
        pytest.param(
            '/code --new say "--new" twice',
            {"new": True, "resume": False, "prompt": 'say "--new" twice'},
            id="unquoted-flag-then-free-text",
        ),
    ],
)
def test_options_read_quoted_values_and_never_a_quoted_word(
    server: _Server, line: str, values: dict[str, Any]
) -> None:
    server.send(line)

    assert server.ran == [("code", values)]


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


@pytest.mark.parametrize(
    ("typed", "key"),
    [
        pytest.param("\"'tis\"", "'tis", id="word-opening-apostrophe"),
        pytest.param("C:\\temp\\", "C:\\temp\\", id="trailing-backslash"),
        pytest.param('55"', '55"', id="inch-mark"),
        pytest.param("'it'\"'\"'s  x'", "it's  x", id="shlex-quoted"),
        pytest.param('"a \\"b\\""', 'a "b"', id="double-quoted-with-escapes"),
        pytest.param('"--yes"', "--yes", id="quoted-confirm-spelling"),
    ],
)
def test_the_confirm_line_reads_back_as_the_same_key(
    server: _Server, typed: str, key: str
) -> None:
    """The confirm form's submit line is the typed line plus ``--yes``: it
    must name the same key when it comes back. A quoted ``--yes`` is the
    key, not a confirmation, so it is asked about first."""
    asked = server.send(f"/memory delete {typed}")

    assert server.doors == []
    confirm_line = _form_submit(asked)
    assert confirm_line == f"memory delete {typed} --yes"

    server.send("/" + confirm_line)

    assert server.doors == [("forget_memory", key)]


def test_a_confirmation_is_cut_cleanly_out_of_free_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unquoted ``--yes`` leaves free text with the white space before it
    (runs elsewhere stay), and a quoted one is part of the text. No shipped
    confirm-gated command has free text yet, so a synthetic one stands in."""
    service = CommandService()
    service.register(
        "zzwipe",
        description="synthetic confirm-gated command with free text",
        category="Test",
        confirm=True,
        params=(CommandParam("note", kind="rest", multiline=True),),
    )
    seen: list[str] = []

    async def _wipe(self: Any, bound: BoundArgs) -> str:
        seen.append(bound.get("note"))
        return "wiped"

    monkeypatch.setattr(_CommandExecutor, "_cmd_zzwipe", _wipe, raising=False)
    context = ExecutionContext(
        user_id="u", thread_id=THREAD, surface="cli", is_admin=True, supports_forms=True
    )

    result = run(
        service.execute(context, '/zzwipe keep  this --yes and "--yes" too', api=object())
    )

    assert result.success is True, result.markdown
    assert seen == ['keep  this and "--yes" too']


# -- every producer of a command line reads back --------------------------------


def test_the_confirmation_cut_reads_the_rest_it_is_given() -> None:
    """A command hook may rewrite ``rest`` after the line was parsed. The cut
    works on offsets in ``rest``, so it must read the words from that text
    and not trust words read from an older one."""
    import dataclasses

    from nymeria.core.command_service import _take_confirmation

    service = CommandService()
    service.register(
        "zzwipe",
        description="synthetic confirm-gated command with free text",
        category="Test",
        confirm=True,
        params=(CommandParam("note", kind="rest"),),
    )
    parsed = service._parse_for_registry("/zzwipe aaaa --yes")
    assert parsed.definition is not None
    rewritten = dataclasses.replace(parsed, rest="b --yes cccc")

    probe, confirmed = _take_confirmation(parsed.definition, rewritten)

    assert confirmed is True
    assert probe.rest == "b cccc"
    assert [str(word) for word in probe.args] == ["b", "cccc"]


def test_an_alias_cannot_store_a_quoted_dash_value(server: _Server) -> None:
    """A stored token is spelled back bare when it reads back as itself, so
    a quoted ``"-y"`` (a value) would run as the flag: ``/d key`` would
    delete without asking. Refused when the alias is made."""
    created = server.send('/alias create d memory delete "-y"')
    assert created["success"] is False
    assert "starts with a dash" in created["markdown"]
    # The unquoted flag is an option the user chose to store: still allowed.
    created = server.send("/alias create dy memory delete -y")
    assert created["success"] is True, created["markdown"]


def test_quoted_phrases_inside_a_sentence_are_kept_as_typed(server: _Server) -> None:
    """A comma after a closing quote must not make the first phrase run on
    to the last quote of the line (it stored `milk", "eggs`)."""
    saved = server.send('/memory save shopping "milk", "eggs" and \'bread\'.')
    assert saved["success"] is True, saved["markdown"]
    assert server.backend.calls == [
        ("save_memory", "shopping", '"milk", "eggs" and \'bread\'.')
    ]


def test_a_stored_alias_token_comes_back_as_the_same_word(server: _Server) -> None:
    """Alias tokens are stored as plain words and spelled back at expansion,
    so a token that opens with an apostrophe is not re-read as an opening
    quote (an unquoted join refused it as unbalanced)."""
    created = server.send("/alias create d memory delete \"'tis\"")
    assert created["success"] is True, created["markdown"]
    created = server.send("/alias create bk memory save Bob's")
    assert created["success"] is True, created["markdown"]
    server.clear()

    deleted = server.send("/d --yes")
    saved = server.send("/bk 'a  b'")

    assert deleted["success"] is True, deleted["markdown"]
    assert saved["success"] is True, saved["markdown"]
    assert server.doors == [("forget_memory", "'tis"), ("save_memory", "Bob's", "a  b")]


@pytest.mark.parametrize(
    "tail",
    [
        "it's  \"x\" C:\\y",
        "'tis\tthe  season",
        "\"one quoted\"",
    ],
)
def test_a_chat_stream_alias_keeps_its_tail_as_typed(tail: str) -> None:
    """The chat route receives the canonical line; only the command word is
    respelled, the rest is the typed text untouched."""
    service = CommandService()

    assert service.canonical_chat_stream_line("u", f"/btw {tail}") == f"/quick {tail}"


@pytest.mark.parametrize(
    ("value", "door"),
    [
        pytest.param("deep blue", ("save_memory", "k", "deep blue"), id="space"),
        pytest.param("Bob's plan", ("save_memory", "k", "Bob's plan"), id="apostrophe"),
        pytest.param("'tis", ("save_memory", "k", "'tis"), id="opening-apostrophe"),
        pytest.param('a "b" c', ("save_memory", "k", 'a "b" c'), id="double-quotes"),
        pytest.param('55"', ("save_memory", "k", '55"'), id="inch-mark"),
        pytest.param("C:\\Users\\me", ("save_memory", "k", "C:\\Users\\me"), id="backslash"),
        pytest.param(
            "C:\\My Files\\", ("save_memory", "k", "C:\\My Files\\"), id="backslash-space"
        ),
        pytest.param(
            "x --json", ("save_memory", "k", "x --json"), id="dashes-inside"
        ),
        pytest.param(
            "--json",
            ("save_memory", "k", "--json"),
            id="leading-dashes",
            marks=pytest.mark.xfail(
                strict=True,
                reason=(
                    "Client gap, both readings: the Python terminal client's "
                    "form_contract._quote_value quotes only values with white "
                    "space, so a bare --json arrives at an option position."
                ),
            ),
        ),
        pytest.param(
            "a  b",
            ("save_memory", "k", "a  b"),
            id="run-of-spaces",
            marks=pytest.mark.xfail(
                strict=True,
                reason=(
                    "Client gap, both readings: form_contract._confirm splits "
                    "the substituted line on white space and joins it again, "
                    "which folds a run inside the quoted value."
                ),
            ),
        ),
    ],
)
def test_a_value_the_terminal_client_substitutes_reads_back(
    server: _Server, value: str, door: tuple[Any, ...]
) -> None:
    """The Python terminal client fills a form's submit template (the shape
    the server's generated pickers emit, ``<command words> {key}``) with its
    own quoting and sends the line; the server must read the same value."""
    class _Forward:
        async def execute_command(self, command: str, **_kwargs: Any) -> dict[str, Any]:
            return server.send(command)

    context = CommandContext(
        client=_Forward(),
        output=ListCommandOutputSink(),
        dispatch_state=lambda action: None,
        thread_id=THREAD,
        user_id="raw-line-owner",
        metadata={"capabilities": SimpleNamespace(renderer="plain")},
    )
    spec = form_spec_from_payload(
        {
            "version": 1,
            "title": "/memory save",
            "tabs": [
                {"label": "Value", "fields": [{"kind": "text", "key": "value"}]}
            ],
            "submit": {"command": "memory save k {value}"},
        },
        context=context,
    )
    assert spec is not None

    run(
        spec.on_confirm(
            FormResult(spec_title="/memory save", tab_label="Value", filter_text=value)
        )
    )

    assert server.doors == [door]
