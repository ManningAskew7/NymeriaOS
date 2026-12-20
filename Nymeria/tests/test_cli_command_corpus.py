"""The command corpus in ``conformance/cli/commands/``, held to the Python CLI.

The Rust terminal client reads the same files (``nym-core`` tests
``command_*.rs``, ``nym-protocol`` test ``commands.rs``);
``conformance/cli/commands/README.md`` is the contract. Here the Python client
is held to what it can honestly be held to: where each recorded line goes
(its route class), what it sends when it forwards one, and the secret
vectors of the history rule. Where a registered deviation makes the two
clients differ, the fixture names it, and this file checks that the
difference is real, so a fixed deviation cannot stay listed.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Optional

import pytest

from cli_fixtures import run  # type: ignore[import-not-found]
from nymeria.triggers.cli.command_routing import (
    chat_stream_command_from_result,
    is_chat_stream_command,
)
from nymeria.triggers.cli.commands import (
    CommandContext,
    CommandRegistry,
    ListCommandOutputSink,
)
from nymeria.triggers.cli.commands import (
    account,
    activity,
    artifacts,
    clipboard,
    connection,
    context,
    conversation,
    doctor,
    export,
    mcp,
    memory,
    model,
    skills,
    statusbar,
    system,
    theme,
    toolicon,
    tools,
    triggers,
)
from nymeria.triggers.cli.commands.backend import BackendCommandProvider
from nymeria.triggers.cli.commands.registry import CommandParseError

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMANDS = REPO_ROOT / "conformance" / "cli" / "commands"
ENTITIES_RS = REPO_ROOT / "nymeria-cli" / "crates" / "nym-core" / "src" / "command" / "entities.rs"
sys.path.insert(0, str(COMMANDS))
sys.path.insert(0, str(REPO_ROOT / "conformance" / "cli" / "tools"))

import gen_entities  # noqa: E402  # type: ignore[import-not-found]

# The local modules in the order ``CLIApp._register_all_commands`` registers
# them, between the catalog and the user-alias proxies.
_LOCAL_MODULES = (
    system,
    connection,
    context,
    model,
    tools,
    skills,
    mcp,
    memory,
    account,
    triggers,
    activity,
    artifacts,
    doctor,
    theme,
    toolicon,
    statusbar,
    export,
    clipboard,
    conversation,
)


def _load(name: str) -> Any:
    return json.loads((COMMANDS / name).read_text(encoding="utf-8"))


def _registry(catalog: str) -> CommandRegistry:
    """The tree a running Python CLI resolves against for ``catalog``.

    ``none`` is a catalog that does not know the line (the Python client
    always fetches one before its prompt opens, so "none" stands for a
    stale one): the local commands alone.
    """

    registry = CommandRegistry()
    provider = BackendCommandProvider([] if catalog == "none" else _load(f"catalog-{catalog}.json"))
    provider.register(registry)
    for module in _LOCAL_MODULES:
        module.register(registry)
    provider.register_user_alias_proxies(registry)
    return registry


_REGISTRIES: dict[str, CommandRegistry] = {}


def registry_for(catalog: str) -> CommandRegistry:
    if catalog not in _REGISTRIES:
        _REGISTRIES[catalog] = _registry(catalog)
    return _REGISTRIES[catalog]


def python_route(registry: CommandRegistry, typed: str) -> str:
    """Where the Python REPL sends a submitted line
    (``repl_runtime.py`` ``_handle_submission_async``, then the registry)."""

    message = typed.strip()
    if not message.startswith("/"):
        return "message"
    if message.split(None, 1)[0].lower() == "/stop":
        return "stop"
    if is_chat_stream_command(registry, message):
        return "chat_stream"
    try:
        match = registry.resolve(message)
    except CommandParseError:
        # Refused before anything is sent; the fixture's deviation says so.
        return "forward"
    if match is None or match.command.metadata.get("backend_command"):
        return "forward"
    return "owned"


class _RecordingClient:
    """Answers every command with one recorded answer, and keeps what was sent."""

    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer = answer
        self.sent: list[str] = []

    async def execute_command(
        self,
        command: str,
        *,
        thread_id: Optional[str] = None,
        source: str = "cli",
        actor: Optional[str] = None,
        surface: Optional[str] = None,
        user_id: Optional[str] = None,
        supports_forms: bool = False,
    ) -> dict[str, Any]:
        self.sent.append(command)
        return self.answer


def _dispatch(registry: CommandRegistry, typed: str, answer: dict[str, Any]):
    client = _RecordingClient(answer)
    context_ = CommandContext(
        client=client,
        output=ListCommandOutputSink(),
        thread_id="thread-1",
        user_id="user-1",
    )
    result = run(registry.dispatch_async(context_, typed))
    return client.sent, result


EXCHANGES = _load("exchanges.json")
EXCHANGE_IDS = [exchange["id"] for exchange in EXCHANGES]


def test_the_corpus_holds_the_promised_exchanges() -> None:
    # A floor, so an emptied corpus cannot pass as green.
    assert len(EXCHANGES) >= 20
    routes = {exchange["route"] for exchange in EXCHANGES}
    assert routes == {"message", "stop", "owned", "chat_stream", "forward"}
    assert len(_load("catalog-admin.json")) > len(_load("catalog-user.json")) > 50


@pytest.mark.parametrize("exchange", EXCHANGES, ids=EXCHANGE_IDS)
def test_the_python_client_routes_each_line_as_the_fixture_says(exchange: dict) -> None:
    registry = registry_for(exchange["catalog"])

    assert python_route(registry, exchange["typed"]) == exchange["python"]["route"]


FORWARDED = [
    exchange
    for exchange in EXCHANGES
    if exchange["python"]["route"] == "forward"
    and (exchange["request"] or {}).get("path") == "/commands/execute"
]


@pytest.mark.parametrize("exchange", FORWARDED, ids=[e["id"] for e in FORWARDED])
def test_a_forwarded_line_is_sent_as_the_fixture_says(exchange: dict) -> None:
    typed = exchange["typed"]
    deviations = exchange["python"]["deviations"]
    answer = exchange["response"]["body"]

    sent, result = _dispatch(registry_for(exchange["catalog"]), typed, answer)

    if "D01" in deviations:
        # The Python client re-composes the line from its tokens, or refuses
        # it: either way the server does not get what was typed.
        assert sent != [typed]
    elif "D02" in deviations:
        assert sent and "--json" not in sent[0] and "--json" in typed
    else:
        assert sent == [typed]
    if "D79" in deviations:
        # The server's chat-stream answer is shown as an error, not sent on.
        assert result.ok is False
        assert chat_stream_command_from_result(result) == ""
    assert exchange.get("resend_as_chat", False) == ("D79" in deviations)


def test_every_deviation_a_fixture_names_has_its_file() -> None:
    deviations_dir = REPO_ROOT / "nymeria-cli" / "parity" / "deviations"
    named = {d for exchange in EXCHANGES for d in exchange["python"]["deviations"]}
    named |= {v["deviation"] for v in _load("secrets.json")["vectors"] if "deviation" in v}
    for deviation in named:
        assert list(deviations_dir.glob(f"{deviation}-*.md")), deviation


SECRET_VECTORS = [v for v in _load("secrets.json")["vectors"] if v["catalog"] != "none"]


@pytest.mark.parametrize(
    "vector",
    SECRET_VECTORS,
    ids=[f"{i}-{v['catalog']}" for i, v in enumerate(SECRET_VECTORS)],
)
def test_the_python_history_rule_answers_each_secret_vector(vector: dict) -> None:
    registry = registry_for(vector["catalog"])
    expected = vector.get("python", vector["secret"])

    assert registry.may_carry_secret(vector["line"]) is expected


def test_the_secret_vectors_cover_both_answers_and_the_reading_of_the_text() -> None:
    vectors = _load("secrets.json")["vectors"]
    assert {v["secret"] for v in vectors} == {True, False}
    lines = " ".join(v["line"] for v in vectors)
    # The text is read as the server reads it: references, NFKC, format
    # characters, mentions, wrappers and later lines.
    for marker in ("&#47;", "&sol;", "\u00ad", "\uff0f", "@", "/quick", "\n", "`"):
        assert marker in lines, marker


def test_the_rust_entity_table_is_generated_from_this_python() -> None:
    assert ENTITIES_RS.read_text(encoding="utf-8") == gen_entities.render()


def test_the_command_fixtures_carry_no_real_identifiers() -> None:
    from test_cli_conformance import leaks  # type: ignore[import-not-found]

    for path in sorted(COMMANDS.glob("*.json")):
        assert leaks(path.read_text(encoding="utf-8")) == [], path.name
