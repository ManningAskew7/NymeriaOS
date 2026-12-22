"""``/tools test`` and the ``/tools defaults`` family (#745): the terminal
client's old wrappers over ``POST /tools/custom/{id}/test`` and
``GET|PUT|DELETE /tools/defaults``, now server commands every surface answers.

Everything runs through the real client doors: in process
(``CommandBackendClient``, the API's own command path) and over HTTP
(``CommandHttpClient`` against the real routes), on real stores under a temp
dir. Custom Python tools really run, in their child process, and leave a mark
on disk when they do, so "nothing ran" is read off the disk and not inferred
from the reply.

Edges skipped, by design: two defaults writes racing (a command reads the list
in one call and replaces it whole in another, so the later write wins; the
store's lock covers each call, not the pair), and how each kind of tool fails
(each runner has its own tests; here one failure of each reported form).
"""

from __future__ import annotations

import json
from functools import cached_property
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import httpx
import pytest

from cli_fixtures import run
from nymeria.core import agent_command_access, custom_tools
from nymeria.core.command_service import (
    CommandBackendClient,
    CommandContext,
    CommandHttpClient,
    CommandService,
    _CommandBackendUser,
)
from nymeria.core.custom_tool_gate import stamp_custom_tool_approval
from nymeria.core.python_custom_tools import approve_python_revision
from nymeria.tools import (
    ADMIN_ONLY_TOOL_NAMES,
    DEVELOPER_ONLY_TOOL_NAMES,
    SEED_TOOLS,
    fresh_default_thread_tool_names,
)
from nymeria.tools.definitions.custom_tool_schema import (
    CustomToolDefinition,
    HTTPToolConfig,
    PythonToolConfig,
    ToolParameter,
)
from nymeria.tools.definitions.mcp_schema import MCPToolConfig

SHAPES = ["in_process", "http"]
ROLES: dict[str, Literal["user", "admin"]] = {"boss": "admin", "owner": "user", "bob": "user"}


class _World:
    """The app, its stores, three accounts, and both command doors."""

    def __init__(self, tmp_path: Path, api_client_builder: Any) -> None:
        from tests.test_api_tools_router import FakeAgent, _create_user

        self.agent = FakeAgent(tmp_path)
        self.auth = api_client_builder.auth
        self._build = lambda: api_client_builder.client(
            self.agent, api_client_builder.settings(tmp_path)
        )
        self.tokens = {
            name: _create_user(self.agent, name, role=role) for name, role in ROLES.items()
        }
        self.loader = custom_tools.CustomToolLoader(tmp_path / "custom_tools")
        self.marks = tmp_path / "marks"
        self.marks.mkdir()

    @cached_property
    def client(self) -> Any:
        """The real app, built for the tests that go over HTTP (it is slow)."""
        return self._build()

    # -- typing a command ---------------------------------------------------

    def type(
        self,
        shape: str,
        user: str,
        command: str,
        *,
        actor: Literal["user", "agent"] = "user",
        forms: bool = False,
        surface: Any = "cli",
    ):
        """``relay`` is the HTTP door of a process with no agent of its own: the
        service token (``boss``, an admin), the sender's id in the act-as header,
        and a role nobody resolved."""
        ctx = CommandContext(
            user_id=user,
            thread_id="",
            actor=actor,
            surface=surface,
            is_admin=None if shape == "relay" else ROLES[user] == "admin",
            supports_forms=forms,
        )

        async def go():
            if shape == "in_process":
                door: Any = CommandBackendClient(
                    self.agent, user=_CommandBackendUser(id=user, role=ROLES[user])
                )
            else:
                door = self.http_door("boss" if shape == "relay" else user, shape == "relay")
            try:
                return await CommandService().execute(ctx, command, api=door)
            finally:
                await door.aclose()

        return run(go())

    def http_door(self, token_of: str, use_act_as: bool = False) -> CommandHttpClient:
        door = CommandHttpClient("http://api.test", self.tokens[token_of], use_act_as=use_act_as)
        door._client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.client.app), base_url="http://api.test"
        )
        return door

    # -- custom tools -------------------------------------------------------

    def save(self, definition: CustomToolDefinition) -> None:
        self.loader.save_definition(definition)

    def python_tool(
        self, tool_id: str, body: str, *, approved: bool = True, flags: Any = None
    ) -> None:
        """A Python tool that leaves a mark when it runs, then does ``body``.
        ``city`` is declared a string and ``days`` an integer; ``flags`` is
        declared as given, or not at all."""
        types: dict[str, Any] = {"city": "string", "days": "integer"}
        if flags:
            types["flags"] = flags
        parameters = {
            name: ToolParameter(type=kind, description=name) for name, kind in types.items()
        }
        mark = str(self.marks / tool_id)
        config = PythonToolConfig(
            source_code=(
                "def run(city=None, days=None, flags=None):\n"
                f"    open({mark!r}, 'a').write('x')\n"
                f"    {body}\n"
            )
        )
        if approved:
            config = approve_python_revision(config, parameters, approved_by="boss")
        self.save(
            CustomToolDefinition(
                id=tool_id,
                name=tool_id,
                description="a test tool",
                parameters=parameters,
                implementation_type="python",
                python_config=config,
            )
        )

    def runs(self, tool_id: str) -> int:
        mark = self.marks / tool_id
        return len(mark.read_text()) if mark.exists() else 0

    def route_test(self, user: str, tool_id: str, params: dict[str, Any]) -> httpx.Response:
        return self.client.post(
            f"/tools/custom/{tool_id}/test",
            headers=self.auth(self.tokens[user]),
            json={"params": params},
        )

    # -- the account's defaults ---------------------------------------------

    def prefs(self, user: str = "owner"):
        return self.agent.profile_manager.get_profile(user).tool_preferences

    def defaults(self, user: str = "owner") -> set[str]:
        return set(self.prefs(user).default_thread_tools or ())

    def store(self, *names: str, user: str = "owner") -> None:
        profile = self.agent.profile_manager.get_profile(user)
        profile.tool_preferences.default_thread_tools = list(names)
        self.agent.profile_manager.save_profile(profile)
        self.agent.default_graph_rebuilds = 0

    @property
    def writes(self) -> int:
        """Defaults writes since ``store``: each one rebuilds the graphs once."""
        return self.agent.default_graph_rebuilds


@pytest.fixture
def world(tmp_path: Path, api_client_builder, monkeypatch) -> _World:
    made = _World(tmp_path, api_client_builder)
    # What get_custom_tool_loader() hands to both doors.
    monkeypatch.setattr(custom_tools, "_loader", made.loader)
    return made


@pytest.fixture
def agent_level(monkeypatch):
    """Set the instance's agent command access: ``standard`` or ``full``."""

    def configure(level: str) -> None:
        monkeypatch.setattr(
            agent_command_access,
            "_instance_settings",
            lambda: SimpleNamespace(agent_command_access=level, agent_command_access_threads=""),
        )

    return configure


# ── /tools test ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("typed", "sent"),
    [
        ("", {}),
        ("city=Sydney days=3 flags=true", {"city": "Sydney", "days": 3, "flags": True}),
        # Declared a string: the text as typed, whatever it looks like.
        ("city=1.10 days=0", {"city": "1.10", "days": 0}),
        ("city=NaN", {"city": "NaN"}),
        ("city=null days=null", {"city": "null", "days": None}),
        # Not declared: JSON where it is JSON, and text otherwise.
        ('city="New York" flags=1.10', {"city": "New York", "flags": 1.1}),
        ("city=a=b flags=02139", {"city": "a=b", "flags": "02139"}),
        ("city= flags=[1,2]", {"city": "", "flags": [1, 2]}),
        # The JSON form goes as it is: bare as the server's reader takes it,
        # quoted as the terminal client sends one word, and over several lines.
        ('{"city": "New  York", "days": 3}', {"city": "New  York", "days": 3}),
        ("""'{"city": "Oslo", "days": "3"}'""", {"city": "Oslo", "days": "3"}),
        ('{"city": "Oslo",\n "flags": {"a": null}}', {"city": "Oslo", "flags": {"a": None}}),
    ],
)
def test_the_tool_runs_once_with_the_arguments_typed(world, typed, sent):
    world.python_tool("weather", "return repr((city, days, flags))")

    result = world.type("in_process", "boss", f"/tools test weather {typed}")

    assert result.success is True, result.markdown
    title, receipt, said, *_ = result.markdown.splitlines()
    assert title.endswith("Tool test passed: weather")
    assert receipt == f"Sent: `{json.dumps(sent)}`"
    assert said == repr(tuple(sent.get(name) for name in ("city", "days", "flags")))
    assert world.runs("weather") == 1


@pytest.mark.parametrize(
    ("declared", "word", "read"),
    [
        ("number", "1.50", 1.5),
        ("number", "3", 3),
        ("number", "true", None),
        ("integer", "3.0", None),
        ("integer", "three", None),
        ("boolean", "false", False),
        ("boolean", "yes", None),
        ("array", "[1]", [1]),
        ("array", "1", None),
        ("object", '{"a":1}', {"a": 1}),
        ("object", "[1]", None),
    ],
)
def test_a_declared_type_decides_how_a_word_is_read(world, declared, word, read):
    """And a word that is not of that type runs nothing."""
    world.python_tool("weather", "return repr(flags)", flags=declared)

    result = world.type("in_process", "boss", f"/tools test weather 'flags={word}'")

    if read is None:
        assert result.success is False
        assert f"`flags` is declared {declared}, got `{word}`." in result.markdown
        assert world.runs("weather") == 0
    else:
        assert result.success is True, result.markdown
        assert result.markdown.splitlines()[2] == repr(read)


def test_long_arguments_do_not_push_the_answer_out_of_the_receipt(world):
    world.python_tool("weather", "return len(city)")

    result = world.type(
        "in_process", "boss", f"/tools test weather city={'x' * 20_000}", surface="telegram"
    )

    assert result.markdown.splitlines()[2] == "20000"


@pytest.mark.parametrize("typed", ["flags=1e999", "flags=NaN", '{"city": [-Infinity]}'])
def test_a_number_json_cannot_carry_is_refused_alike_and_runs_nothing(world, typed):
    world.python_tool("weather", "return 'ran'")

    here, there = (
        world.type(shape, "boss", f"/tools test weather {typed}") for shape in SHAPES
    )

    assert (here.success, there.success) == (False, False)
    assert "JSON cannot carry" in here.markdown
    assert here.markdown == there.markdown
    assert world.runs("weather") == 0


@pytest.mark.parametrize("shape", SHAPES)
def test_an_unapproved_tool_never_runs_whoever_asks(world, shape):
    """The gate, on the one path both callers take: a record planted by a file
    write, then one edited after its approval."""
    world.python_tool("planted", "return 'ran'", approved=False)
    world.python_tool("edited", "return 'ran'")
    changed = world.loader.get_definition("edited")
    changed.python_config.source_code += "# edited on disk\n"
    world.save(changed)

    planted = world.type(shape, "boss", "/tools test planted")
    edited = world.type(shape, "boss", "/tools test edited")
    by_route = world.route_test("boss", "planted", {})

    assert planted.success is False
    assert "approval_required: this python tool is not approved" in planted.markdown
    assert edited.success is False
    assert "changed since its approval" in edited.markdown
    assert by_route.status_code == 409
    assert "approval_required" in by_route.json()["detail"]
    assert (world.runs("planted"), world.runs("edited")) == (0, 0)


@pytest.mark.parametrize("shape", [*SHAPES, "relay"])
def test_only_an_admin_runs_a_tool_test(world, shape):
    world.python_tool("weather", "return 'ran'")

    refused = world.type(shape, "owner", "/tools test weather")

    assert refused.success is False
    assert "admin" in refused.markdown.lower()
    assert world.runs("weather") == 0


@pytest.mark.parametrize("shape", [*SHAPES, "relay"])
def test_each_door_checks_the_admin_itself(world, shape):
    """The command's own admin rule sits in front of both doors, so each one is
    asked directly: neither may lean on the other."""
    world.python_tool("weather", "return 'ran'")

    async def go():
        if shape == "in_process":
            door: Any = CommandBackendClient(
                world.agent, user=_CommandBackendUser(id="owner", role="user")
            )
        else:
            # The relay's own token is an admin's: what counts is who it acts as.
            door = (
                world.http_door("boss", use_act_as=True)
                if shape == "relay"
                else world.http_door("owner")
            )
        codes = []
        for call in (
            door.test_custom_tool("weather", {}, "owner"),
            door.get_custom_tool("weather", "owner"),
        ):
            with pytest.raises(httpx.HTTPStatusError) as refused:
                await call
            codes.append(refused.value.response.status_code)
        await door.aclose()
        return codes

    assert run(go()) == [403, 403]
    assert world.runs("weather") == 0


@pytest.mark.parametrize("level", ["standard", "full"])
def test_no_agent_runs_a_tool_test_at_any_access_level(world, agent_level, level):
    world.python_tool("weather", "return 'ran'")
    agent_level(level)

    refused = world.type("in_process", "boss", "/tools test weather", actor="agent")

    assert refused.success is False
    assert "not available to the agent" in refused.markdown
    assert "call it yourself" in refused.markdown  # what to do instead
    assert world.runs("weather") == 0


@pytest.mark.parametrize("shape", SHAPES)
def test_a_tool_that_fails_is_reported_as_a_failure(world, shape):
    """A runner reports a failure as text, so the status alone reads as a pass
    (the terminal client's old wrapper said "passed" to exactly this)."""
    world.python_tool("broken", "raise ValueError('no such city')")

    result = world.type(shape, "boss", "/tools test broken city=Atlantis")

    assert world.runs("broken") == 1
    assert result.success is False
    assert "Tool test failed: broken" in result.markdown
    assert 'Sent: `{"city": "Atlantis"}`' in result.markdown
    assert "no such city" in result.markdown
    assert "passed" not in result.markdown


@pytest.mark.parametrize("shape", SHAPES)
def test_a_runner_that_raises_is_reported_as_a_failure_too(world, shape, monkeypatch):
    async def explode(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("the worker went away")

    monkeypatch.setattr("nymeria.core.python_custom_tools.execute_python_tool", explode)
    world.python_tool("weather", "return 'ran'")

    result = world.type(shape, "boss", "/tools test weather")

    assert result.success is False
    assert "Tool test failed: weather" in result.markdown
    assert "the worker went away" in result.markdown


@pytest.mark.parametrize("shape", SHAPES)
def test_an_unknown_tool_id_names_the_listing(world, shape):
    result = world.type(shape, "boss", "/tools test nothing_here")

    assert result.success is False
    assert "'nothing_here'" in result.markdown
    assert "/tools list custom" in result.markdown


@pytest.mark.parametrize(
    ("typed", "said"),
    [
        ("Sydney", "Expected key=value or one JSON object, got `Sydney`"),
        ("city=Sydney =3", "got `=3`"),
        ('{"city": Sydney}', "not valid JSON"),
    ],
)
def test_arguments_that_cannot_be_read_run_nothing(world, typed, said):
    world.python_tool("weather", "return 'ran'")

    result = world.type("in_process", "boss", f"/tools test weather {typed}")

    assert result.success is False
    assert said in result.markdown
    assert world.runs("weather") == 0


@pytest.mark.parametrize("forms", [True, False])
def test_the_bare_command_asks_for_an_id_and_offers_no_picker(world, forms):
    """A picker's Enter would run the tool it is parked on."""
    world.python_tool("weather", "return 'ran'")

    result = world.type("in_process", "boss", "/tools test", forms=forms)

    assert result.success is False
    assert "/tools test <custom-tool-id>" in result.markdown
    assert not (result.data or {}).get("form")
    assert world.runs("weather") == 0


def _http_tool() -> CustomToolDefinition:
    return stamp_custom_tool_approval(
        CustomToolDefinition(
            id="t_http",
            name="t",
            description="d",
            implementation_type="http",
            http_config=HTTPToolConfig(method="GET", url="https://api.example.test/x"),
        ),
        approved_by="boss",
    )


def _mcp_tool() -> CustomToolDefinition:
    return stamp_custom_tool_approval(
        CustomToolDefinition(
            id="t_mcp",
            name="t",
            description="d",
            implementation_type="mcp",
            mcp_config=MCPToolConfig(server_command="npx", tool_name="do_thing"),
        ),
        approved_by="boss",
    )


def _workflow_tool() -> CustomToolDefinition:
    from nymeria.core.workflows.authoring import approve_revision
    from nymeria.tools.definitions.custom_tool_schema import WorkflowToolConfig

    config = WorkflowToolConfig(source_code="def run(city=None):\n    return city\n")
    return CustomToolDefinition(
        id="t_workflow",
        name="t",
        description="d",
        implementation_type="workflow",
        workflow_config=approve_revision(config, {}, approved_by="boss"),
    )


@pytest.mark.parametrize("make", [_http_tool, _mcp_tool, _workflow_tool])
@pytest.mark.parametrize("shape", SHAPES)
def test_every_kind_of_custom_tool_reaches_its_own_runner(world, shape, make, monkeypatch):
    """The other three kinds, stopped at the door to the outside: each answers
    with what it was handed. The route says the same as the command."""
    from nymeria.core.workflows.envelope import WorkflowEnvelope

    async def http(config: Any, params: dict, *, actor: str, target_type: str, target_id: str):
        return f"http {config.url} {params} {actor} {target_type} {target_id}"

    async def mcp(config: Any, params: dict) -> str:
        return f"mcp {config.tool_name} {params}"

    async def workflow(**kwargs: Any):
        output = "workflow {params} {user_id} {workflow_id} on {thread_id!r}".format(**kwargs)
        return SimpleNamespace(envelope=WorkflowEnvelope(ok=True, status="ok", output=output))

    monkeypatch.setattr(custom_tools, "execute_http_tool", http)
    monkeypatch.setattr(
        "nymeria.core.mcp_manager.get_mcp_manager", lambda: SimpleNamespace(call_tool=mcp)
    )
    monkeypatch.setattr("nymeria.core.workflows.executor.execute_workflow", workflow)
    definition = make()
    world.save(definition)
    expected = {
        "t_http": "http https://api.example.test/x {'city': 'Oslo'} boss custom_tool t_http",
        "t_mcp": "mcp do_thing {'city': 'Oslo'}",
        # On no thread, like a REST run that names none: a test belongs to no
        # conversation, and no thread can have the empty name.
        "t_workflow": "workflow {'city': 'Oslo'} boss t_workflow on ''",
    }[definition.id]

    typed = world.type(shape, "boss", f"/tools test {definition.id} city=Oslo")
    routed = world.route_test("boss", definition.id, {"city": "Oslo"})

    assert typed.success is True, typed.markdown
    assert expected in typed.markdown
    assert routed.json()["status"] == "ok"
    assert routed.json()["result"].startswith(expected)


@pytest.mark.parametrize("make", [_http_tool, _mcp_tool, _workflow_tool])
def test_an_approval_that_lapsed_stops_every_kind_before_its_runner(world, make, monkeypatch):
    """The workflow runner checks its approval once more by itself, so only a
    runner that would answer shows that the shared gate stopped it."""
    ran: list[str] = []

    async def runner(*_: Any, **__: Any) -> str:
        ran.append("ran")
        return "ran"

    monkeypatch.setattr(custom_tools, "execute_http_tool", runner)
    monkeypatch.setattr(
        "nymeria.core.mcp_manager.get_mcp_manager", lambda: SimpleNamespace(call_tool=runner)
    )
    monkeypatch.setattr("nymeria.core.workflows.tool_runtime.run_workflow_by_id", runner)
    definition = make()
    if definition.http_config:
        definition.http_config.url = "https://elsewhere.test/"
    if definition.mcp_config:
        definition.mcp_config.server_args = ["--other"]
    if definition.workflow_config:
        definition.workflow_config.source_code += "# edited\n"
    world.save(definition)

    typed = world.type("in_process", "boss", f"/tools test {definition.id}")
    routed = world.route_test("boss", definition.id, {})

    assert typed.success is False
    assert "approval_required" in typed.markdown
    assert routed.status_code == 409
    assert ran == []


@pytest.mark.parametrize("shape", SHAPES)
def test_a_workflow_that_stops_for_approval_neither_passed_nor_failed(world, shape, monkeypatch):
    from nymeria.core.workflows.envelope import STATUS_NEEDS_APPROVAL, WorkflowEnvelope

    async def stopped(**_: Any):
        return SimpleNamespace(
            envelope=WorkflowEnvelope(
                ok=False,
                status=STATUS_NEEDS_APPROVAL,
                output={"record_id": "r1", "prompt": "Send it?"},
            )
        )

    monkeypatch.setattr("nymeria.core.workflows.executor.execute_workflow", stopped)
    world.save(_workflow_tool())

    result = world.type(shape, "boss", "/tools test t_workflow")

    assert result.success is True
    assert result.level == "info"
    assert "Tool test is waiting for approval: t_workflow" in result.markdown
    assert "Send it?" in result.markdown
    assert "passed" not in result.markdown and "failed" not in result.markdown


def test_the_catalog_labels_what_each_new_command_does():
    """What a client shows, or asks, before it sends one of these."""
    labels = {
        info.id: (info.mutates_state, info.danger_level)
        for info in CommandService().list_commands("user", surface="cli", is_admin=True)
        if info.id == "tools.test" or info.id.startswith("tools.defaults")
    }

    assert labels == {
        "tools.test": (True, "dangerous"),
        "tools.defaults": (False, "safe"),
        "tools.defaults.add": (True, "normal"),
        "tools.defaults.remove": (True, "normal"),
        "tools.defaults.set": (True, "dangerous"),
        "tools.defaults.reset": (True, "dangerous"),
    }


# ── /tools defaults: the view ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("shape", "spelling"),
    [
        ("in_process", "/tools defaults"),
        ("http", "/tools defaults"),
        ("in_process", "/tools defaults list"),
        ("in_process", "/tools defaults show"),
        ("in_process", "/tools_defaults"),
    ],
)
def test_the_view_lists_the_accounts_defaults_and_changes_nothing(world, shape, spelling):
    kept = SEED_TOOLS[0].name
    world.store(kept, "long_gone_tool")

    result = world.type(shape, "owner", spelling)

    assert result.success is True, result.markdown
    assert "Core Tools: 2 tools" in result.markdown
    assert f"\n  {kept}" in result.markdown
    # Counted, and named although nothing answers to it any more: it has to be
    # typed exactly to be removed.
    assert "Not available now (1): long_gone_tool" in result.markdown
    for verb in ("add", "remove", "set", "reset"):
        assert f"/tools defaults {verb}" in result.markdown
    assert world.defaults() == {kept, "long_gone_tool"}
    assert world.writes == 0


# ── /tools defaults add and remove ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("shape", "verb"), [("in_process", "add"), ("http", "add"), ("in_process", "enable")]
)
def test_add_takes_several_names_and_groups_in_one_write(world, shape, verb):
    from nymeria.tools.metadata import get_category_tools_summary

    images = set(get_category_tools_summary()["image"])
    assert len(images) > 1
    world.store("nym_todo")
    bob = world.defaults("bob")

    result = world.type(
        shape, "owner", f"/tools defaults {verb} web_search_ddgs image web_search_ddgs"
    )

    assert result.success is True, result.markdown
    assert world.defaults() == {"nym_todo", "web_search_ddgs"} | images
    assert world.writes == 1
    assert (
        f"Enabled tool 'web_search_ddgs', category 'image' ({len(images)} tools) "
        "on every thread of this account."
    ) in result.markdown
    assert world.defaults("bob") == bob


MCP_TOOL = "mcp__Docs__resolve-library-id"


@pytest.fixture
def mcp_tool(monkeypatch) -> str:
    """A tool of an installed MCP server: its name keeps hyphens and capitals."""
    from nymeria.tools import metadata

    monkeypatch.setattr(
        metadata, "MCP_SERVER_TOOL_METADATA", dict(metadata.MCP_SERVER_TOOL_METADATA)
    )
    metadata.register_mcp_server_tool_metadata(
        MCP_TOOL, "Find a library", server_id="Docs", server_name="Docs"
    )
    return MCP_TOOL


@pytest.mark.parametrize("typed", [MCP_TOOL, "mcp__docs__RESOLVE_library_id"])
@pytest.mark.parametrize("verb", ["add", "set"])
@pytest.mark.parametrize("shape", SHAPES)
def test_a_name_with_hyphens_or_capitals_is_stored_as_it_is_spelled(
    world, mcp_tool, shape, verb, typed
):
    world.store("nym_todo")

    result = world.type(shape, "owner", f"/tools defaults {verb} nym_todo {typed}")

    assert result.success is True, result.markdown
    assert world.defaults() == {"nym_todo", mcp_tool}


def test_the_exact_name_wins_over_one_that_only_looks_like_it(world, mcp_tool):
    """Two servers may offer names that differ in a hyphen; and a stale name on
    the list is the one removed, not the live tool it resembles."""
    from nymeria.tools import metadata

    twin = mcp_tool.replace("-", "_")
    metadata.register_mcp_server_tool_metadata(
        twin, "Find a library", server_id="Docs", server_name="Docs"
    )
    stale = mcp_tool.upper()
    world.store("nym_todo", stale)

    for typed in (twin, mcp_tool):
        world.type("in_process", "owner", f"/tools defaults add {typed}")
        assert typed in world.defaults()
    world.type("in_process", "owner", f"/tools defaults remove {stale}")

    assert world.defaults() == {"nym_todo", twin, mcp_tool}


@pytest.mark.parametrize("verb", ["add", "remove"])
def test_a_name_typed_several_ways_is_named_once(world, verb):
    world.store("nym_todo", *(["web_search_ddgs"] if verb == "remove" else []))

    result = world.type(
        "in_process",
        "owner",
        f"/tools defaults {verb} web_search_ddgs WEB_SEARCH_DDGS web-search-ddgs",
    )

    assert result.success is True, result.markdown
    assert result.markdown.count("web_search_ddgs") == 1


@pytest.mark.parametrize("verb", ["add", "remove", "set"])
def test_one_unknown_name_stops_the_whole_line(world, verb):
    world.store("nym_todo")

    result = world.type("in_process", "owner", f"/tools defaults {verb} nym_todo web_serch_ddgs")

    assert result.success is False
    assert "'web_serch_ddgs'" in result.markdown
    assert world.defaults() == {"nym_todo"}
    assert world.writes == 0


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("verb", ["add", "set"])
def test_an_admin_only_tool_reaches_an_admins_defaults_only(world, shape, verb):
    admin_only = sorted(ADMIN_ONLY_TOOL_NAMES - {tool.name for tool in SEED_TOOLS})[0]
    world.store("nym_todo")
    world.store("nym_todo", user="boss")

    refused = world.type(shape, "owner", f"/tools defaults {verb} nym_todo {admin_only}")
    allowed = world.type(shape, "boss", f"/tools defaults {verb} nym_todo {admin_only}")

    assert refused.success is False
    assert admin_only in refused.markdown
    assert world.defaults("owner") == {"nym_todo"}
    assert allowed.success is True, allowed.markdown
    assert world.defaults("boss") == {"nym_todo", admin_only}


@pytest.mark.parametrize(
    ("shape", "verb"),
    [
        ("in_process", "remove"),
        ("http", "remove"),
        ("in_process", "disable"),
        ("in_process", "rm"),
    ],
)
def test_remove_takes_several_names_a_stale_one_and_records_the_declines(world, shape, verb):
    seed, declined, kept = (tool.name for tool in SEED_TOOLS[:3])
    world.store(seed, kept, "long_gone_tool")

    result = world.type(
        shape,
        "owner",
        f"/tools defaults {verb} {seed} long_gone_tool {declined} web_search_ddgs",
    )

    assert result.success is True, result.markdown
    assert world.defaults() == {kept}
    assert world.writes == 1
    # A standard tool that is turned down is not offered as new again.
    assert {seed, declined} <= set(world.prefs().declined_core_tools)
    assert f"Removed tool '{seed}', tool 'long_gone_tool' from" in result.markdown
    assert f"Tool '{declined}' was not in this account's defaults; recorded" in result.markdown
    assert "Tool 'web_search_ddgs' is not in this account's defaults" in result.markdown


# ── /tools defaults set and reset ────────────────────────────────────────────


@pytest.mark.parametrize("shape", SHAPES)
def test_set_replaces_the_list_with_exactly_the_names_given(world, shape):
    kept, dropped = (tool.name for tool in SEED_TOOLS[:2])
    world.store(kept, dropped, "long_gone_tool")

    result = world.type(
        shape, "owner", f"/tools defaults set {kept} web_search_ddgs long_gone_tool"
    )

    assert result.success is True, result.markdown
    # A stored name whose tool is gone may be kept, as pasting the list back does.
    assert world.defaults() == {kept, "web_search_ddgs", "long_gone_tool"}
    assert world.writes == 1
    assert "Default tools saved (3 tools)." in result.markdown
    assert "Added (1): web_search_ddgs" in result.markdown
    assert f"Removed (1): {dropped}" in result.markdown

    again = world.type(
        shape, "owner", f"/tools defaults set long_gone_tool web_search_ddgs {kept}"
    )
    assert again.success is True
    assert "nothing changed" in again.markdown
    assert world.writes == 1


@pytest.mark.parametrize("shape", SHAPES)
def test_reset_brings_back_the_list_a_new_account_starts_with(world, shape):
    fresh = fresh_default_thread_tool_names()
    world.store(fresh[0], "long_gone_tool")
    world.type(shape, "owner", f"/tools defaults remove {fresh[1]}")
    assert fresh[1] in world.prefs().declined_core_tools

    result = world.type(shape, "owner", "/tools defaults reset")

    assert result.success is True, result.markdown
    assert world.prefs().default_thread_tools == fresh
    assert world.prefs().declined_core_tools == []
    assert f"fresh-install list ({len(fresh)} tools)" in result.markdown
    assert f"Added ({len(fresh) - 1}): " in result.markdown
    assert "Removed (1): long_gone_tool" in result.markdown


def test_a_relayed_reset_is_of_the_senders_list_not_the_relays(world):
    world.store("nym_todo", user="boss")
    world.store("nym_todo")

    result = world.type("relay", "owner", "/tools defaults reset")

    assert result.success is True, result.markdown
    assert world.prefs().default_thread_tools == fresh_default_thread_tool_names()
    assert world.defaults("boss") == {"nym_todo"}


@pytest.mark.parametrize("command", ["set nym_todo integrations", "remove {carrier}"])
def test_dropping_a_tool_a_capability_rests_on_says_so(world, command):
    """On a chat surface too, where the names of a thousand added tools would
    push it, and the one record of what was removed, past the cut."""
    from nymeria.core.command_service import output_budget
    from nymeria.tools.metadata import CAPABILITY_LOSS_NOTES

    carrier = next(
        name for name in sorted(CAPABILITY_LOSS_NOTES) if name in {t.name for t in SEED_TOOLS}
    )
    world.store(carrier, "nym_todo")

    result = world.type(
        "in_process",
        "owner",
        f"/tools defaults {command.format(carrier=carrier)}",
        surface="telegram",
    )

    assert carrier not in world.defaults()
    assert CAPABILITY_LOSS_NOTES[carrier] in result.markdown
    assert carrier in result.markdown
    assert len(result.markdown) < output_budget("telegram")
    if "integrations" in command:
        added = len(world.defaults()) - 1
        assert added > 1000
        assert f"Added ({added}): " in result.markdown
        assert f" and {added - 20} more" in result.markdown


def test_a_lost_capability_is_named_even_when_the_removed_names_are_cut(world):
    from nymeria.tools import CATALOG_TOOLS
    from nymeria.tools.metadata import CAPABILITY_LOSS_NOTES

    world.store("nym_todo", *CAPABILITY_LOSS_NOTES, *CATALOG_TOOLS)

    result = world.type(
        "in_process", "owner", "/tools defaults set nym_todo", surface="telegram"
    )

    assert world.defaults() == {"nym_todo"}
    assert "truncated" in result.markdown
    for note in CAPABILITY_LOSS_NOTES.values():
        assert note in result.markdown


@pytest.mark.parametrize("command", ["/tools defaults set nym_todo", "/tools defaults reset"])
def test_a_caller_that_can_be_asked_is_asked_first(world, command):
    world.store("web_search_ddgs")

    asked = world.type("in_process", "owner", command, forms=True)

    form = asked.data["form"]
    confirmed = form["tabs"][0]["submit"]["command"]
    assert confirmed == f"{command[1:]} --yes"
    assert world.defaults() == {"web_search_ddgs"}
    assert world.writes == 0

    done = world.type("in_process", "owner", f"/{confirmed}", forms=True)
    assert done.success is True, done.markdown
    assert "form" not in (done.data or {})
    assert "nym_todo" in world.defaults()
    assert "web_search_ddgs" not in world.defaults() or command.endswith("reset")


@pytest.mark.parametrize("command", ["/tools defaults set nym_todo", "/tools defaults reset"])
def test_an_agent_replaces_the_list_only_with_full_access(world, agent_level, command):
    world.store("web_search_ddgs", user="boss")

    agent_level("standard")
    refused = world.type("in_process", "boss", command, actor="agent")
    assert refused.success is False
    assert "needs full agent command access" in refused.markdown
    assert world.writes == 0

    # With full access it acts at once: an agent is never handed a form.
    agent_level("full")
    allowed = world.type("in_process", "boss", command, actor="agent", forms=True)
    assert allowed.success is True, allowed.markdown
    assert "nym_todo" in world.defaults("boss")
    assert world.writes == 1


def test_an_agent_adds_and_removes_one_as_it_does_with_the_global_scope(world, agent_level):
    """Neither spelling of the same one-entry write is the stricter one."""
    world.store("nym_todo", user="boss")
    agent_level("standard")

    for command in ("/tools defaults add web_search_ddgs", "/tools disable web_search_ddgs global"):
        result = world.type("in_process", "boss", command, actor="agent")
        assert result.success is True, result.markdown

    assert world.defaults("boss") == {"nym_todo"}
    assert world.writes == 2


# ── /tools defaults: the bare verbs ──────────────────────────────────────────


def _option_ids(result: Any) -> list[str]:
    fields = result.data["form"]["tabs"][0]["fields"]
    return [option["id"] for field in fields for option in field.get("options", [])]


def test_bare_add_and_remove_open_pickers_where_forms_work(world):
    world.store("nym_todo", "long_gone_tool")

    add = world.type("in_process", "owner", "/tools defaults add", forms=True)
    remove = world.type("in_process", "owner", "/tools defaults remove", forms=True)

    assert {"productivity", "web_search_ddgs"} <= set(_option_ids(add))
    # Only what is on the list, the name nothing answers to included.
    assert _option_ids(remove) == ["long_gone_tool", "nym_todo"]
    assert world.writes == 0


def test_the_add_picker_offers_only_what_add_accepts(world, monkeypatch):
    """A published custom tool binds per thread, so `add` refuses it.
    `/tools enable`, which can bind it to a thread, still offers it."""
    monkeypatch.setattr(
        world.agent, "tool_registry", SimpleNamespace(get_tool=lambda _: object()), raising=False
    )
    monkeypatch.setattr("nymeria.tools.metadata.CUSTOM_TOOL_METADATA", {})
    world.python_tool("weather", "return 'ran'")

    enable = world.type("in_process", "boss", "/tools enable", forms=True)
    account = world.type("in_process", "boss", "/tools defaults add", forms=True)
    chosen = world.type("in_process", "boss", "/tools defaults add weather")

    assert chosen.success is False
    assert "weather" in _option_ids(enable)
    assert "weather" not in _option_ids(account)


def test_the_add_picker_offers_a_regular_user_nothing_role_gated(world):
    """Nor a category with one such tool in it: `add` refuses the whole group."""
    from nymeria.tools.metadata import get_category_tools_summary

    offered = {
        user: set(_option_ids(world.type("in_process", user, "/tools defaults add", forms=True)))
        for user in ("owner", "boss")
    }
    gated = ADMIN_ONLY_TOOL_NAMES | DEVELOPER_ONLY_TOOL_NAMES
    groups = {
        category for category, names in get_category_tools_summary().items() if gated & set(names)
    }

    assert ADMIN_ONLY_TOOL_NAMES <= offered["boss"]
    assert offered["boss"] - offered["owner"] == (gated | groups) & offered["boss"]
    assert "self_modify" in groups & offered["boss"]


@pytest.mark.parametrize("forms", [True, False])
def test_bare_set_never_offers_a_one_tool_picker(world, forms):
    """Picking one row would leave the account with one tool."""
    world.store("nym_todo")

    result = world.type("in_process", "owner", "/tools defaults set", forms=forms)

    assert result.success is False
    assert "/tools defaults set <tool_or_category ...>" in result.markdown
    assert "form" not in (result.data or {})
    assert world.defaults() == {"nym_todo"}


@pytest.mark.parametrize("verb", ["add", "remove"])
def test_bare_add_and_remove_ask_for_a_name_elsewhere(world, verb):
    result = world.type("in_process", "owner", f"/tools defaults {verb}")

    assert result.success is False
    assert f"/tools defaults {verb} <tool_or_category ...>" in result.markdown
