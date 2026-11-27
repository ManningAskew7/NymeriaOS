"""Structural gate on the bundled skills' own text.

A kit body is instructions to a model that has only its tool list and the
body to go on. Each check here is a way a body has gone wrong before: it
named a tool under a name it no longer has (``mcp_manage``), told the reader
to call a tool it had no way to reach, pointed at a kit that was renamed or retired, or
a manifest quietly lost a tool. None of these fail at activation, so nothing
else in the suite notices.

The checks read the REAL files under ``skills_bundled/``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import nymeria
from nymeria.core.user_profile import (
    DEFAULT_GLOBAL_KITS,
    DEFAULT_GLOBAL_SKILLS,
    LEGACY_TOOL_RENAMES,
    RETIRED_BUNDLED_SKILLS,
)
from nymeria.skills import SkillManager, load_skill_directory
from nymeria.skills.meta_tool import create_skill_meta_tool
from nymeria.tools import fresh_default_thread_tool_names, static_tool_catalog

BUNDLED = Path(nymeria.__file__).resolve().parent / "skills_bundled"
SKILL_DIRS = sorted(p for p in BUNDLED.iterdir() if (p / "SKILL.md").is_file())
SKILL_NAMES = [p.name for p in SKILL_DIRS]

# Skills that used to ship. A body, a prompt or a tool description that still
# names one sends the model to a skill-not-found.
RETIRED_SKILL_NAMES = tuple(sorted(RETIRED_BUNDLED_SKILLS))

# Call-form names in prose that are not catalog tools: the Skill meta-tool
# and the workflow SDK verbs (documented in workflow-authoring).
_NON_CATALOG_CALLABLES = {"Skill"}

# Backticked kebab-case tokens in the bodies that are not skill names: an
# HTML attribute, and the example names skill-management uses for a skill the
# reader would write. A new one is added here on purpose, or it is a typo.
_KEBAB_NOT_A_SKILL = {"aria-label", "check-sydney-weather-today", "weather-alerts"}

# What each default kit bound before the 2026-11 correction pass. A kit may
# gain tools; losing one is a decision that has to edit this table, never a
# side effect of rewording a manifest.
MANIFEST_FLOOR: dict[str, set[str]] = {
    "tool-management": {
        "tool_search", "tool_manage", "tool_create", "api_discover", "http_request",
    },
    "skill-management": {"skill_manage", "skill_write", "skill_edit"},
    "mcp-management": {"manage_mcp"},
    "credential-management": {
        "auth_inspect", "auth_cleanup", "auth_bindings", "auth_test", "auth_write",
        "request_credential",
        "chrome_request_login", "chrome_await_login", "chrome_cancel_login",
    },
    "callable-thread-builder": {"spawn_thread", "team_manage"},
    "trigger-management": {"trigger_config", "trigger_info"},
    "hook-management": {"hook_config", "hook_info"},
    "workflow-authoring": {"tool_create", "workflow_info"},
    "browser-control": {
        "chrome_tabs", "chrome_navigate", "chrome_read_page", "chrome_read_text",
        "chrome_find", "chrome_act", "chrome_screenshot", "chrome_batch",
        "chrome_console", "chrome_network", "chrome_dialog", "chrome_health",
        "chrome_cdp", "chrome_reload_extension", "chrome_request_login",
        "chrome_await_login", "chrome_cancel_login", "chrome_target",
        "chrome_browsers",
    },
}


def _load(name: str):
    skill = load_skill_directory(BUNDLED / name, scope="bundled")
    assert skill is not None, f"{name}: SKILL.md failed to load"
    return skill


def _raw(name: str) -> str:
    return (BUNDLED / name / "SKILL.md").read_text(encoding="utf-8")


def _prose(text: str) -> str:
    """The text with fenced code blocks removed.

    Fenced blocks are worked examples (workflow source, JSON arguments) whose
    identifiers are illustrative by design; the claims a reader acts on are in
    the prose and its inline code.
    """
    return re.sub(r"```.*?```", "", text, flags=re.S)


def _inline_code(text: str) -> list[str]:
    return re.findall(r"`([^`\n]+)`", _prose(text))


def _tools_named(text: str, catalog: set[str]) -> set[str]:
    """Catalog tools the text names in inline code, bare or in call form."""
    named = set()
    for token in _inline_code(text):
        head = re.match(r"[A-Za-z_][A-Za-z0-9_]*", token)
        if head and head.group(0) in catalog and (
            token == head.group(0) or token[head.end():].startswith("(")
        ):
            named.add(head.group(0))
    return named


def _kit_tools(name: str) -> set[str]:
    """Everything activating ``name`` binds, nested kits included."""
    skill = _load(name)
    tools = set(skill.required_tools)
    for nested in skill.required_skills:
        if nested in SKILL_NAMES:
            tools |= set(_load(nested).required_tools)
    return tools


@pytest.fixture(scope="module")
def catalog() -> set[str]:
    return set(static_tool_catalog())


@pytest.fixture(scope="module")
def always_there() -> set[str]:
    """Tools a fresh profile's thread has without activating anything."""
    return set(fresh_default_thread_tool_names())


def test_the_suite_sees_the_bundled_skills():
    # Guards the parametrized tests below against collecting nothing.
    assert set(DEFAULT_GLOBAL_SKILLS) <= set(SKILL_NAMES)
    assert len(SKILL_NAMES) >= len(DEFAULT_GLOBAL_SKILLS)


@pytest.mark.parametrize("name", SKILL_NAMES)
def test_no_bundled_skill_declares_allowed_tools(name: str):
    """``allowed-tools`` is portable advisory metadata the bundled skills do
    not use; a stray ``allowed-tools: Read`` names a tool Nymeria does not
    have and renders as an advisory on activation."""
    frontmatter = _raw(name).split("---", 2)[1]
    assert "allowed-tools" not in frontmatter
    assert "allowed_tools" not in frontmatter
    assert _load(name).allowed_tools == []


@pytest.mark.parametrize("name", SKILL_NAMES)
def test_every_call_a_body_shows_is_to_a_real_tool(name: str, catalog: set[str]):
    """A call written out in prose (``tool_x(action=...)``) is copied by the
    reader verbatim, so the name in front of the bracket has to exist."""
    unknown = set()
    for token in _inline_code(_raw(name)):
        call = re.match(r"([A-Za-z_][A-Za-z0-9_.]*)\(", token)
        if not call:
            continue
        callee = call.group(1)
        if callee in catalog or callee in _NON_CATALOG_CALLABLES:
            continue
        if callee.startswith("nym."):
            continue  # workflow SDK verbs, not tools
        unknown.add(callee)
    assert not unknown, f"{name}: calls to names that are not tools: {sorted(unknown)}"


@pytest.mark.parametrize("name", SKILL_NAMES)
def test_no_body_uses_a_renamed_tool_name(name: str):
    """A legacy name still migrates in stored tool LISTS, which is exactly why
    it reads as plausible in prose; as a call it is an unknown tool.

    The whole prose is searched, not just inline code: the ``mcp_manage`` that
    prompted this gate was written without backticks. A name after a dot is an
    attribute of something else (``nym.todo.add``), not the old tool."""
    prose = _prose(_raw(name))
    stale = sorted(
        old
        for old in LEGACY_TOOL_RENAMES
        if re.search(rf"(?<![A-Za-z0-9_.]){re.escape(old)}(?![A-Za-z0-9_])", prose)
    )
    assert not stale, f"{name}: names a renamed tool: {stale}"


@pytest.mark.parametrize("name", SKILL_NAMES)
def test_every_tool_a_body_names_is_reachable_from_it(
    name: str, catalog: set[str], always_there: set[str]
):
    """A tool a body names must be one the reader can get to: bound by this
    kit, already on a fresh thread, or bound by another kit that the body
    names, so the reader knows what to activate. Anything else is an
    instruction the reader cannot follow.

    Attribution is per BODY, not per sentence: once a body names a kit, any
    tool that kit binds is accepted anywhere in it. That catches the stranded
    name, which is the failure seen; it does not prove the pointer sits next
    to the tool."""
    raw = _raw(name)
    named = _tools_named(raw, catalog)
    own = _kit_tools(name)
    kits_named = {kit for kit in SKILL_NAMES if kit != name and f"`{kit}`" in raw}
    attributed: set[str] = set()
    for kit in kits_named:
        attributed |= _kit_tools(kit)

    stranded = sorted(named - own - always_there - attributed)
    assert not stranded, (
        f"{name}: names {stranded}, which it does not bind, a fresh thread does "
        "not have, and no kit named in the body binds"
    )


@pytest.mark.parametrize("name", SKILL_NAMES)
def test_every_kit_a_body_points_at_exists(name: str):
    """Handoffs ("use the `x-management` kit", ``Skill(name="x")``) must land
    on a bundled skill. Every backticked kebab-case token is treated as a
    skill name unless it is listed in ``_KEBAB_NOT_A_SKILL``, so a dead name
    cannot hide in a table or behind an unusual suffix."""
    raw = _raw(name)
    pointed = set(re.findall(r'Skill\(name="([a-z0-9-]+)"', raw))
    pointed |= {
        token
        for token in _inline_code(raw)
        if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)+", token)
    }
    missing = sorted(pointed - set(SKILL_NAMES) - _KEBAB_NOT_A_SKILL)
    assert not missing, f"{name}: points at skills that are not bundled: {missing}"


@pytest.mark.parametrize("kit", sorted(MANIFEST_FLOOR))
def test_no_default_kit_lost_a_tool(kit: str):
    assert kit in DEFAULT_GLOBAL_KITS
    lost = sorted(MANIFEST_FLOOR[kit] - set(_load(kit).required_tools))
    assert not lost, f"{kit} no longer binds {lost}"
    assert set(MANIFEST_FLOOR) == set(DEFAULT_GLOBAL_KITS)


# --- retirement --------------------------------------------------------------


# The one file that may name a retired skill: where the retirement is recorded.
_RETIREMENT_RECORD = "core/user_profile.py"


def _package_texts() -> dict[str, str]:
    """Every text file in the package, plus the assembled Skill description.

    The whole package, not a list of known prompt files: a retired name has
    turned up in kit bodies, the system prompt, tool and argument
    descriptions, refusal strings and wizard copy, and any of them reaches a
    model or a user verbatim. Built frontend assets are someone else's output.
    """
    package = Path(nymeria.__file__).resolve().parent
    texts: dict[str, str] = {}
    for path in sorted(package.rglob("*")):
        relative = path.relative_to(package)
        if (
            not path.is_file()
            or path.suffix not in {".py", ".md", ".json", ".yaml", ".yml", ".txt"}
            or relative.parts[0] in {"frontend", "__pycache__"}
            or relative.as_posix() == _RETIREMENT_RECORD
        ):
            continue
        texts[relative.as_posix()] = path.read_text(encoding="utf-8", errors="replace")
    skills = [_load(name) for name in DEFAULT_GLOBAL_SKILLS]
    texts["Skill tool description"] = create_skill_meta_tool(skills).description
    return texts


@pytest.mark.parametrize("retired", RETIRED_SKILL_NAMES)
def test_a_retired_skill_is_gone_everywhere_a_model_reads(retired: str):
    assert retired not in SKILL_NAMES
    assert retired not in DEFAULT_GLOBAL_SKILLS
    # "self-improvement" is ordinary prose, not the skill.
    pattern = re.compile(re.escape(retired) + r"(?![a-z])")
    texts = _package_texts()
    assert len(texts) > 200, "the package scan found almost nothing"
    still = sorted(where for where, text in texts.items() if pattern.search(text))
    assert not still, f"{retired!r} is still named in: {still}"


@pytest.mark.parametrize("retired", RETIRED_SKILL_NAMES)
def test_a_retired_name_in_an_enabled_list_is_skipped_and_answers_not_found(
    retired: str, tmp_path: Path
):
    """Existing profiles are not rewritten, so the old name stays in their
    enabled list. It must drop out of the index quietly, and a call to it must
    answer with the not-found text rather than raise. (This pins how an
    unknown name is read; the reconfigure half of "existing profiles" is in
    ``test_setup_wizard_reconfigure.py``.)"""
    manager = SkillManager(bundled_dir=BUNDLED, data_skills_dir=tmp_path / "skills")
    active = manager.list_for_thread(
        user_id="alice",
        enabled_global_skills=[retired, "tool-management", "nymeria-resources"],
        thread_enabled_skills=[],
        thread_disabled_skills=[],
    )
    assert sorted(skill.name for skill in active) == ["nymeria-resources", "tool-management"]

    skill_tool = create_skill_meta_tool(active, skill_manager=manager, user_id="alice")
    assert f'name="{retired}"' not in skill_tool.description
    answer = skill_tool.func(  # type: ignore[misc]
        retired,
        ttl="1h",
        tool_call_id="call-1",
        config={"configurable": {"thread_id": "thread-a", "user_id": "alice"}},
    )
    assert isinstance(answer, str) and answer.startswith("[skill not found]")
    assert "skill-management" in answer
