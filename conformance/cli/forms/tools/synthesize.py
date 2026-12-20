"""Write the synthetic form fixtures and the quoting vectors.

Three kinds of fixture come from here, never from a hand-typed payload:

- payloads a live run cannot safely reach (a later chain step, a secret
  step mid-chain, a checkbox list, which no command sends today), built by
  calling the server's own producer functions with stand-in records;
- variants of a recorded fixture with one documented change each (an
  unknown version, a missing title, a dropped part), made by ``_derive``
  from the recorded response, so every byte not named by the change is what
  the server sent;
- the cases where the Rust client deliberately differs, each carrying a
  ``rust`` override and its ``deviation`` id.

``quote-vectors.json`` holds what Python's ``shlex.quote``,
``form_contract._quote_value`` and ``str.isspace`` give on a fixed set of
inputs plus seeded random ones, for a client that quotes by hand.

From the repository root::

    python3 conformance/cli/forms/tools/synthesize.py
"""

from __future__ import annotations

import asyncio
import copy
import random
import shlex
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_DIR))

import expect  # noqa: E402  (also puts the backend package on sys.path)
from nymeria.cliproxy.catalog import get_cliproxy_provider  # noqa: E402
from nymeria.config.llm_providers import get_llm_provider_spec  # noqa: E402
from nymeria.core.command_executor_cliproxy import CliproxyCommandsMixin  # noqa: E402
from nymeria.core.command_executor_llm import custom_model_tab  # noqa: E402
from nymeria.core.command_executor_provider_setup import ProviderSetupCommandsMixin  # noqa: E402
from nymeria.core.command_form_generation import confirm_form  # noqa: E402
from nymeria.core.command_forms import (  # noqa: E402
    chain_form_output,
    checkbox_field,
    command_data,
    form_option,
    form_payload,
    form_tab,
    radio_field,
    text_field,
)
from nymeria.core.provider_setup import PendingCliproxyLogin, PendingProviderSetup  # noqa: E402
from nymeria.triggers.cli.commands.form_contract import _quote_value  # noqa: E402

# Producer methods that read nothing from ``self`` but its static helpers.
_CLIPROXY = object.__new__(CliproxyCommandsMixin)
_SETUP = object.__new__(ProviderSetupCommandsMixin)


def _response(output: Any, command: str) -> dict[str, Any]:
    """A ``POST /commands/execute`` body around a handler's ``CommandOutput``,
    as the dispatcher shapes it (``success`` follows the level)."""

    return {
        "success": output.level != "error",
        "markdown": output.text,
        "level": output.level,
        "command": command,
        "data": output.data,
    }


def _plain(data: dict[str, Any] | None, command: str, markdown: str = "Done.") -> dict[str, Any]:
    return {"success": True, "markdown": markdown, "level": "info", "command": command, "data": data}


def chain_later_step() -> dict[str, Any]:
    pending = PendingCliproxyLogin(
        target="claude",
        oauth_state="state-not-real",
        auth_url="https://auth.example.invalid/oauth/authorize?redirect_uri=http://localhost:54545/callback",
    )
    spec = get_cliproxy_provider("claude")
    output = _CLIPROXY._cliproxy_login_rail(  # noqa: SLF001 - the producer under test
        pending,
        spec,
        note_lines=["Callback delivered; waiting for the proxy to confirm the login."],
        active_step="input",
    )
    return _response(output, "provider cliproxy")


def two_active_tabs() -> dict[str, Any]:
    response = chain_later_step()
    response["data"]["form"]["tabs"][2]["active"] = True
    return response


def chain_text_step() -> dict[str, Any]:
    spec = get_llm_provider_spec("mistral")
    pending = PendingProviderSetup(
        provider="mistral",
        key_choice="keep",
        server_key_envs=("MISTRAL_API_KEY",),
        model_custom=True,
    )
    key_tab, _decided, _lines = _SETUP._setup_key_tab(pending, spec)  # noqa: SLF001
    model_tab = custom_model_tab(spec.default_model or "model-id", "provider setup model {model}")
    output = chain_form_output(
        f"Setup: {spec.label}",
        [key_tab, model_tab],
        model_tab,
        ["Type the model id to use.", "Type: /provider setup model <model-id>"],
        fallback_text=f"Configuring {spec.label}.",
    )
    return _response(output, "provider setup")


def checkbox_form() -> dict[str, Any]:
    options = [
        form_option("beta", label="Beta", meta="second"),
        form_option("alpha", label="Alpha", meta="first", current=True),
        form_option("two words", label="Two words", meta="an id with a space"),
        form_option("gamma", label="Gamma"),
    ]
    form = form_payload(
        "Pick tags",
        [form_tab("Tags", [checkbox_field("tags", options)])],
        submit_command="example tags {tags}",
    )
    return _plain(command_data(form=form), "example")


def substitution_once() -> dict[str, Any]:
    form = form_payload(
        "Tag a note",
        [
            form_tab(
                "Note",
                [
                    text_field("note", label="Note", placeholder="any text"),
                    checkbox_field("tags", [form_option("red"), form_option("blue")]),
                ],
            )
        ],
        submit_command="example note {tags} {note}",
    )
    return _plain(command_data(form=form), "example")


def repeated_key() -> dict[str, Any]:
    form = form_payload(
        "Repeated key",
        [
            form_tab(
                "Value",
                [radio_field("v", [form_option("listed")]), text_field("v", label="Value")],
            )
        ],
        submit_command="example {v}",
    )
    return _plain(command_data(form=form), "example")


def hints_every_key() -> dict[str, Any]:
    state = {
        "model": "  claude-example  ",
        "reasoning": {"enabled": 1, "effort": None},
        "switch_thread": {"thread_id": " thread-9 ", "thread_label": "   "},
        "thread_label": "A label",
        "thread_metadata_updated": "yes",
        "thread_context_updated": True,
        "thinking_display": {"mode": "updates"},
    }
    return _plain(command_data(state=state), "example")


def hints_ignored_shapes() -> dict[str, Any]:
    state = {
        "model": "   ",
        "reasoning": "high",
        "switch_thread": {"thread_id": "  ", "thread_label": "Nowhere"},
        "thread_label": 7,
        "thread_metadata_updated": 0,
        "thread_context_updated": [],
    }
    return _plain(command_data(state=state), "example")


def case_folding() -> dict[str, Any]:
    form = form_payload(
        "Streets",
        [
            form_tab(
                "Streets",
                [
                    radio_field(
                        "street",
                        [form_option("high-street", "High Street"), form_option("haupt", "Hauptstraße")],
                    )
                ],
            )
        ],
        submit_command="example street {street}",
    )
    return _plain(command_data(form=form), "example")


def folded_spaces() -> dict[str, Any]:
    typed = 'thread delete "my  old  thread" --yes'
    form = confirm_form("/thread delete", "Delete a thread permanently. This cannot be undone.", typed)
    return _plain(command_data(form=form), "thread delete", markdown="Confirm to continue.")


# Variants of recorded fixtures: (id, base, description, change).
def _form(response: dict[str, Any]) -> dict[str, Any]:
    return response["data"]["form"]


def _set(key: str, value: Any) -> Callable[[dict[str, Any]], None]:
    return lambda response: _form(response).__setitem__(key, value)


def _drop(key: str) -> Callable[[dict[str, Any]], None]:
    return lambda response: _form(response).pop(key)


def _search_only(response: dict[str, Any]) -> None:
    tab = _form(response)["tabs"][0]
    tab["fields"] = [field for field in tab["fields"] if field["kind"] == "search"]


def _placeholder_action(response: dict[str, Any]) -> None:
    _form(response)["tabs"][0]["submit"]["command"] = "clear {scope}"


def _not_an_object(response: dict[str, Any]) -> None:
    response["data"]["form"] = [_form(response)]


def _options_without_ids(response: dict[str, Any]) -> None:
    for tab in _form(response)["tabs"]:
        for field in tab["fields"]:
            for option in field.get("options", []):
                option.pop("id", None)


def _odd_parts(response: dict[str, Any]) -> None:
    form = _form(response)
    form["tabs"][0]["fields"].insert(0, {"kind": "textarea", "key": "notes"})
    form["tabs"][0]["fields"].append({"kind": "radio", "key": "", "options": [{"id": "lost"}]})
    form["tabs"][0]["fields"][1]["options"].insert(0, {"label": "no id", "current": True})
    form["tabs"][0]["fields"][1]["options"].append({"id": " bare ", "label": ""})
    form["tabs"][1]["active"] = True
    form["tabs"].insert(1, {"label": "   ", "fields": form["tabs"][0]["fields"]})
    form["tabs"].insert(0, "junk")
    form["notes"] = ["Step saved.", "   ", 5, "Next: pick a level."]


def _fieldless_without_template(response: dict[str, Any]) -> None:
    _form(response)["tabs"][0].pop("submit")


def _unknown_kind_only(response: dict[str, Any]) -> None:
    # Every field dropped and a placeholder-free tab template left: the tab
    # becomes an action tab.
    form = _form(response)
    form["tabs"][0]["fields"] = [{"kind": "textarea", "key": "notes"}]
    form["tabs"][0]["submit"] = {"command": "thread list"}
    form["tabs"][0]["description"] = "  Lists the threads.  "


def _same_labels(response: dict[str, Any]) -> None:
    form = _form(response)
    form["tabs"][1]["label"] = form["tabs"][0]["label"]


def _non_text_values(response: dict[str, Any]) -> None:
    form = _form(response)
    form["tabs"][0]["fields"][0]["options"].append({"id": 42, "label": "answer"})
    response["data"]["state"] = {"switch_thread": {"thread_id": 42}}


DERIVED: list[tuple[str, str, str, Callable[[dict[str, Any]], None]]] = [
    ("unusable-version-2", "think-picker", "Contract version 2: no form.", _set("version", 2)),
    ("unusable-version-text", "think-picker", 'The version as the text "1": no form.', _set("version", "1")),
    ("unusable-blank-title", "think-picker", "A blank title: no form.", _set("title", "   ")),
    ("unusable-no-submit", "think-picker", "No form-level submit template: no form.", _drop("submit")),
    ("unusable-no-tabs", "think-picker", "An empty tab list: no form.", _set("tabs", [])),
    ("unusable-search-only", "model-picker", "A tab whose only field is a search: no form.", _search_only),
    (
        "unusable-action-with-placeholder",
        "confirm-question",
        "A fieldless tab whose template still has a placeholder: dropped, so no form.",
        _placeholder_action,
    ),
    (
        "unusable-fieldless-without-template",
        "confirm-question",
        "A fieldless tab with no template of its own: dropped, so no form.",
        _fieldless_without_template,
    ),
    ("unusable-not-an-object", "think-picker", "The form is a list: no form.", _not_an_object),
    (
        "unusable-options-without-ids",
        "think-picker",
        "Every option lacks an id: the lists drop, the tabs drop, no form.",
        _options_without_ids,
    ),
    ("odd-version-float", "think-picker", "The version as the number 1.0: a form.", _set("version", 1.0)),
    (
        "odd-dropped-parts",
        "think-picker",
        "Unknown kinds, keyless fields, id-less options, unlabelled and non-object tabs are dropped; "
        "an option with a blank label shows its id; "
        "the second tab is flagged active; blank and non-text notes are dropped.",
        _odd_parts,
    ),
    (
        "odd-unknown-kind-becomes-action",
        "family-menu",
        "A tab whose only field has an unknown kind and that carries its own template: an action tab.",
        _unknown_kind_only,
    ),
]

SYNTHETIC: list[dict[str, Any]] = [
    {
        "id": "chain-later-step",
        "description": "A CLIProxy login rail past its first step: a target list, a masked paste "
        "field (active) and a status list, with a note line.",
        "build": chain_later_step,
        "code_path": "core/command_executor_cliproxy.py CliproxyCommandsMixin._cliproxy_login_rail",
        "sessions": [
            {
                "description": "A pasted code is sent as typed.",
                "steps": [{"do": "type", "text": "code-123"}],
            },
            {
                "description": "Steps to the status list and back keep the pasted value.",
                "steps": [
                    {"do": "type", "text": "code-123"},
                    {"do": "tab", "delta": 1},
                    {"do": "move", "delta": 1},
                    {"do": "tab", "delta": -1},
                ],
            },
            {
                "description": "The status tab sends its own template with the chosen action.",
                "steps": [{"do": "tab", "delta": 1}, {"do": "move", "delta": 1}],
            },
            {
                "description": "The target tab, reached leftwards, wraps past the start.",
                "steps": [{"do": "tab", "delta": -1}],
            },
            {
                "description": "A filter can match an id the label does not show.",
                "steps": [{"do": "tab", "delta": -1}, {"do": "type", "text": "login"}],
            },
            {
                "description": "Line breaks in the composer are not part of the value.",
                "steps": [{"do": "type", "text": "code\n-123\r\n"}],
            },
            {
                "description": "A value with a run of spaces keeps it.",
                "steps": [{"do": "type", "text": "a  b"}],
                "deviation": "D85",
                "rust": {"dispatch": "/provider cliproxy paste 'a  b'"},
            },
        ],
    },
    {
        "id": "odd-two-active-tabs",
        "description": "Two tabs flagged active: the form opens on the first of them.",
        "build": two_active_tabs,
        "code_path": "the chain-later-step producer, with its Status tab flagged active as well",
    },
    {
        "id": "chain-text-step",
        "description": "A provider setup rail at a plain text step: the key step decided, then a "
        "model id field (active).",
        "build": chain_text_step,
        "code_path": "core/command_executor_provider_setup.py _setup_key_tab + "
        "core/command_executor_llm.py custom_model_tab + core/command_forms.py chain_form_output",
        "sessions": [
            {
                "description": "A typed model id.",
                "steps": [{"do": "type", "text": "mistral-small-latest"}],
            },
            {
                "description": "An apostrophe and a space: quoted so one argument arrives.",
                "steps": [{"do": "type", "text": "it's mine"}],
            },
            {
                "description": "The key step to the left: keep is applied.",
                "steps": [{"do": "type", "text": "draft"}, {"do": "tab", "delta": -1}],
            },
        ],
    },
    {
        "id": "checkbox-form",
        "description": "A checkbox list (no command sends one today): ids each quoted, joined by "
        "one space, sorted.",
        "build": checkbox_form,
        "code_path": "core/command_forms.py builders (form_payload, form_tab, checkbox_field)",
        "sessions": [
            {"description": "The option marked current starts checked.", "steps": []},
            {
                "description": "Two more checked; the cursor wraps upwards.",
                "steps": [
                    {"do": "toggle"},
                    {"do": "move", "delta": -2},
                    {"do": "toggle"},
                ],
            },
            {
                "description": "Unchecking everything leaves nothing to send: a quiet close.",
                "steps": [{"do": "move", "delta": 1}, {"do": "toggle"}],
            },
            {
                "description": "A checked option hidden by the filter is still sent.",
                "steps": [{"do": "type", "text": "gam"}, {"do": "toggle"}],
            },
            {
                "description": "A filter can match a row's meta alone.",
                "steps": [{"do": "type", "text": "SECOND"}, {"do": "toggle"}],
            },
        ],
    },
    {
        "id": "substitution-once",
        "description": "A typed value that spells another field's placeholder is sent as typed, "
        "never expanded again.",
        "build": substitution_once,
        "code_path": "core/command_forms.py builders (form_payload, form_tab, text_field, checkbox_field)",
        "sessions": [
            {
                "description": "The note spells {tags}.",
                "steps": [{"do": "toggle"}, {"do": "type", "text": "{tags}"}],
            },
            {
                "description": "Nothing checked and nothing typed: a quiet close.",
                "steps": [],
            },
        ],
    },
    {
        "id": "repeated-key",
        "description": "Two fields of a tab share a key: the later field's value fills it.",
        "build": repeated_key,
        "code_path": "core/command_forms.py builders (form_payload, form_tab, radio_field, text_field)",
        "sessions": [
            {
                "description": "The typed value, not the listed row, is sent.",
                "steps": [{"do": "type", "text": "typed words"}],
            },
            {
                "description": "Nothing typed: the key is blank and the form closes quietly.",
                "steps": [],
            },
        ],
    },
    {
        "id": "hints-every-key",
        "description": "Every state hint a client knows, with padding to trim, plus one it does not.",
        "build": hints_every_key,
        "code_path": "core/command_forms.py command_data",
    },
    {
        "id": "hints-ignored-shapes",
        "description": "Each known hint in a shape the client ignores.",
        "build": hints_ignored_shapes,
        "code_path": "core/command_forms.py command_data",
    },
    {
        "id": "deviation-folded-spaces",
        "description": "A confirm question for a typed line with runs of spaces inside quotes.",
        "build": folded_spaces,
        "code_path": "core/command_form_generation.py confirm_form",
        "sessions": [
            {
                "description": "The line goes back as typed, with --yes.",
                "steps": [],
                "deviation": "D85",
                "rust": {"dispatch": '/thread delete "my  old  thread" --yes'},
            }
        ],
    },
    {
        "id": "deviation-case-folding",
        "description": "Filtering folds case: Python's casefold equates ss and the sharp s.",
        "build": case_folding,
        "code_path": "core/command_forms.py builders (form_payload, form_tab, radio_field)",
        "sessions": [
            {
                "description": "STRASSE finds Hauptstraße in Python only.",
                "steps": [{"do": "type", "text": "STRASSE"}],
                "deviation": "D86",
                "rust": {"dispatch": None, "steps": {"0": {"cursor": 0, "visible": [], "checked": []}}},
            },
            {
                "description": "Upper case finds lower case in both.",
                "steps": [{"do": "type", "text": "HAUPT"}],
            },
        ],
    },
]

# Variants of recorded fixtures where the Rust client differs on purpose;
# ``_rust_overrides`` writes their ``rust`` values once Python's are known.
DERIVED_DEVIATIONS: list[dict[str, Any]] = [
    {
        "id": "deviation-duplicate-labels",
        "base": "think-picker",
        "description": "Two tabs with the same label: the submitted tab is the one on screen.",
        "change": _same_labels,
        "sessions": [
            {
                "description": "On the second tab, Python sends the first tab's template.",
                "steps": [{"do": "tab", "delta": 1}],
                "deviation": "D86",
                "rust_dispatch_from_template": "think {global_level} global",
            }
        ],
    },
    {
        "id": "deviation-draft-line-break",
        "base": "think-picker",
        "description": "A tab's kept text with a line break inside it, entered again.",
        "change": lambda response: None,
        "sessions": [
            {
                "description": "Python puts the cursor on the first row; the Rust client keeps it.",
                # Up to "low", then a filter that keeps it as the second of
                # two rows: both clients agree until the tab is entered again.
                "steps": [
                    {"do": "move", "delta": -2},
                    {"do": "type", "text": "l\no"},
                    {"do": "tab", "delta": 1},
                    {"do": "tab", "delta": -1},
                ],
                "deviation": "D86",
                "rust": {
                    "dispatch": "/think low thread",
                    "steps": {"3": {"cursor": 1, "visible": ["off", "low"], "checked": []}},
                },
            }
        ],
    },
    {
        "id": "deviation-non-text-values",
        "base": "family-menu",
        "description": "An option id and a thread id given as numbers: Python reads them as text, "
        "the Rust client as absent.",
        "change": _non_text_values,
        "sessions": [],
        "rust_drops_numeric": True,
    },
]


def _fixture(
    fixture_id: str,
    description: str,
    response: dict[str, Any],
    sessions: list[dict[str, Any]],
    **facts: Any,
) -> dict[str, Any]:
    return {
        "id": fixture_id,
        "description": description,
        "source": "synthetic",
        "response": response,
        "sessions": copy.deepcopy(sessions),
        **facts,
    }


def _apply_step_overrides(fixture: dict[str, Any]) -> None:
    """Expand the shorthand ``rust.steps`` of a session into per-step
    ``rust`` views, once the Python views are known."""

    for session in fixture["sessions"]:
        rust = session.get("rust")
        if not rust or "steps" not in rust:
            continue
        for index, view_list in rust.pop("steps").items():
            step = session["steps"][int(index)]
            view = copy.deepcopy(step["view"])
            view["list"] = view_list
            step["rust"] = {"view": view}
            step["deviation"] = session["deviation"]


async def _write_all() -> None:
    recorded = {path.stem: expect.read_json(path) for path in expect.fixture_paths()}
    out: list[dict[str, Any]] = []
    for spec in SYNTHETIC:
        out.append(
            _fixture(
                spec["id"],
                spec["description"],
                spec["build"](),
                spec.get("sessions", []),
                code_path=spec["code_path"],
            )
        )
    for fixture_id, base, description, change in DERIVED:
        response = copy.deepcopy(recorded[base]["response"])
        change(response)
        out.append(_fixture(fixture_id, description, response, [], derived_from=base))
    for spec in DERIVED_DEVIATIONS:
        response = copy.deepcopy(recorded[spec["base"]]["response"])
        spec["change"](response)
        out.append(
            _fixture(spec["id"], spec["description"], response, spec["sessions"], derived_from=spec["base"])
        )

    for fixture in out:
        computed = await expect.recompute(fixture)
        _apply_step_overrides(computed)
        _rust_overrides(computed)
        expect.write_json(expect.FIXTURES_DIR / f"{computed['id']}.json", computed)
        print(f"wrote {computed['id']}: form {'yes' if computed['expected']['form'] else 'no'}")
    _write_quote_vectors()


def _rust_overrides(fixture: dict[str, Any]) -> None:
    spec = next((s for s in DERIVED_DEVIATIONS if s["id"] == fixture["id"]), None)
    if spec is None:
        return
    if spec.get("rust_drops_numeric"):
        form = copy.deepcopy(fixture["expected"]["form"])
        for tab in form["tabs"]:
            rows = tab["view"]["list"]["rows"]
            tab["view"]["list"]["rows"] = [row for row in rows if row["id"] != "42"]
        fixture["expected"]["rust"] = {"form": form, "hints": []}
        fixture["expected"]["deviation"] = "D86"
    for session in fixture["sessions"]:
        template = session.pop("rust_dispatch_from_template", None)
        if template is None:
            continue
        # The Python line is "/think <level> thread": keep the level it
        # picked from the screen, swap in the screen tab's own template.
        level = session["dispatch"].split()[1]
        session["rust"] = {"dispatch": "/" + template.replace("{global_level}", level)}


# The quoting vectors.

_FIXED_INPUTS = [
    "",
    " ",
    "\t\n",
    "plain",
    "a b",
    "  padded  ",
    "it's",
    "it's mine",
    "a'b'c d",
    "'",
    "' '",
    '"double quoted"',
    "back\\slash here",
    "tab\there",
    "new\nline",
    "safe_@%+=:,./-chars",
    "$HOME and more",
    "semi;colon",
    "glob*",
    "näive",
    "naïve word",
    "ünïcödé",
    "emoji 🙂 here",
    "\u00a0nbsp\u00a0inside",
    "ideographic\u3000space",
    "file\x1cseparator",
    "x\x1fy",
    "next\x85line",
    "zero\u200bwidth",
    "{braces} here",
    "--flag value",
    "-",
    "=",
    "a" * 300 + " " + "b",
]

_ALPHABET = [
    "a",
    "Z",
    "0",
    "_",
    "-",
    ".",
    "/",
    ":",
    "@",
    "%",
    "+",
    "=",
    ",",
    " ",
    "\t",
    "\n",
    "'",
    '"',
    "\\",
    "$",
    "`",
    "!",
    "*",
    "?",
    "#",
    "~",
    "é",
    "ß",
    "中",
    "🙂",
    "\u00a0",
    "\u2003",
    "\u3000",
    "\x1c",
    "\x85",
    "\u200b",
    "{",
    "}",
]


def _write_quote_vectors() -> None:
    rng = random.Random(20261220)
    inputs = list(_FIXED_INPUTS)
    for _ in range(400):
        inputs.append("".join(rng.choice(_ALPHABET) for _ in range(rng.randint(0, 12))))
    vectors = [{"input": text, "shlex_quote": shlex.quote(text), "quote_value": _quote_value(text)} for text in inputs]
    spaces = [f"{code:04x}" for code in range(0x110000) if chr(code).isspace()]
    expect.write_json(
        expect.QUOTE_VECTORS_FILE,
        {
            "python": sys.version.split()[0],
            "isspace": spaces,
            "vectors": vectors,
        },
    )
    print(f"wrote {expect.QUOTE_VECTORS_FILE.name}: {len(vectors)} vectors")


if __name__ == "__main__":
    asyncio.run(_write_all())
