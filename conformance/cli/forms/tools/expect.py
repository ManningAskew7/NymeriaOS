"""The Python client's reading of every form fixture.

A fixture holds a command response (``response``) and sessions of panel
actions (``sessions[].steps[].do``). This module runs both through the
shipped Python client, ``form_contract.py`` for the adaptation, the confirm
and the state hints, and ``rendering/form_panel.py`` for the panel's state,
and produces what a fixture's expectations must be: ``expected.form``,
``expected.hints``, each step's ``view`` (and a tab step's ``draft``), and
each session's ``dispatch``.

Inputs are never rewritten: ``id``, ``description``, ``source``, the
request and recording facts, ``response``, the steps' actions, and every
``rust``/``deviation`` pair (``README.md``, "Deviations").

From the repository root::

    python3 conformance/cli/forms/tools/expect.py            # check, exit 1 on a difference
    python3 conformance/cli/forms/tools/expect.py --write    # rewrite the expectations
    python3 conformance/cli/forms/tools/expect.py --write think-picker
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
FORMS_DIR = TOOLS_DIR.parent
REPO_ROOT = FORMS_DIR.parent.parent.parent
FIXTURES_DIR = FORMS_DIR / "fixtures"
QUOTE_VECTORS_FILE = FORMS_DIR / "quote-vectors.json"
DEVIATIONS_DIR = REPO_ROOT / "nymeria-cli" / "parity" / "deviations"

try:
    import nymeria  # noqa: F401
except ImportError:
    sys.path.insert(0, str(REPO_ROOT / "Nymeria"))

from nymeria.triggers.cli.commands import CommandContext, ListCommandOutputSink  # noqa: E402
from nymeria.triggers.cli.commands.form_contract import (  # noqa: E402
    apply_state_hints,
    form_notes,
    form_spec_from_payload,
)
from nymeria.triggers.cli.rendering import form_panel as panel  # noqa: E402

# The thread the confirm's command is sent for: any value works, the
# recording client below only keeps the command line.
_THREAD = "thread-1"


class _RecordingClient:
    """Stands in for the API client: keeps each command line it is sent."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    async def execute_command(self, command: str, **_kwargs: Any) -> dict[str, Any]:
        self.lines.append(command)
        return {"success": True, "markdown": "Done.", "level": "success", "command": ""}


def _context(client: _RecordingClient, dispatched: list[Any]) -> CommandContext:
    return CommandContext(
        client=client,
        output=ListCommandOutputSink(),
        dispatch_state=dispatched.append,
        thread_id=_THREAD,
        user_id="default",
        metadata={"capabilities": SimpleNamespace(renderer="rich")},
    )


def _data(response: Any) -> dict[str, Any]:
    data = response.get("data") if isinstance(response, dict) else None
    return data if isinstance(data, dict) else {}


def _spec(response: Any, client: _RecordingClient | None = None) -> panel.FormSpec | None:
    context = _context(client or _RecordingClient(), [])
    return form_spec_from_payload(_data(response).get("form"), context=context)


def tab_view(spec: panel.FormSpec, state: panel.FormState) -> dict[str, Any]:
    """What the panel draws for the active tab, as plain data."""

    tab = panel.active_tab(spec, state)
    field = panel.input_field(tab)
    if field is not None and field.kind == "search":
        entry: dict[str, Any] | None = {"kind": "filter", "placeholder": field.placeholder}
    elif field is not None:
        entry = {
            "kind": "text",
            "label": field.label,
            "placeholder": field.placeholder,
            "secret": field.secret,
        }
    elif tab is not None and not tab.fields:
        entry = {"kind": "action", "description": tab.description}
    else:
        entry = None
    return {"input": entry, "list": _list_view(spec, state, full=True), "footer": _footer(spec, state)}


def step_view(spec: panel.FormSpec, state: panel.FormState) -> dict[str, Any]:
    """The state after one action: the tab, the typed text, the list."""

    return {
        "tab": state.active_tab,
        "text": state.filter_text,
        "list": _list_view(spec, state, full=False),
    }


def _footer(spec: panel.FormSpec, state: panel.FormState) -> str:
    return panel._footer_hint(spec, state)  # noqa: SLF001 - the panel's own wording


def _list_view(spec: panel.FormSpec, state: panel.FormState, *, full: bool) -> dict[str, Any] | None:
    field = panel.list_field(panel.active_tab(spec, state))
    if field is None:
        return None
    options = panel.visible_options(spec, state)
    chosen = state.toggled.get(field.key, set()) if field.kind == "checkbox" else set()
    cursor = panel.selected_index(spec, state)
    if not full:
        return {
            "cursor": cursor,
            "visible": [option.id for option in options],
            "checked": [option.id for option in options if option.id in chosen],
        }
    return {
        "multiple": field.kind == "checkbox",
        "cursor": cursor,
        "rows": [
            {
                "id": option.id,
                "label": option.label,
                "meta": option.meta,
                "description": option.description,
                "current": option.current,
                "checked": option.id in chosen,
            }
            for option in options
        ],
    }


def expected_form(response: Any) -> dict[str, Any] | None:
    """The adapted form: its title and notes, the tab it opens on, and each
    tab's view as the user first sees it (reached by stepping from the
    opening tab with nothing typed)."""

    spec = _spec(response)
    if spec is None:
        return None
    state = panel.init_state(spec)
    start = state.active_tab
    tabs: list[dict[str, Any]] = [{}] * len(spec.tabs)
    for _ in spec.tabs:
        tabs[state.active_tab] = {
            "label": spec.tabs[state.active_tab].label,
            "view": tab_view(spec, state),
        }
        panel.move_tab(spec, state, 1, typed="")
    return {
        "title": spec.title,
        "notes": form_notes(_data(response).get("form")),
        "start_tab": start,
        "tabs": tabs,
    }


async def expected_hints(response: Any) -> list[Any]:
    """The client actions ``data.state`` asks for, in the order applied."""

    dispatched: list[Any] = []
    await apply_state_hints(_data(response).get("state"), _context(_RecordingClient(), dispatched))
    return dispatched


async def run_session(response: Any, session: dict[str, Any]) -> dict[str, Any]:
    """Drive one session through the panel and the confirm, the way the
    REPL runtime does: the composer is synced into the filter before every
    action and after a tab change, and once more before the confirm."""

    client = _RecordingClient()
    spec = _spec(response, client)
    if spec is None:
        raise ValueError("a session needs a form")
    state = panel.init_state(spec)
    composer = ""
    result = {key: value for key, value in session.items() if key not in ("steps", "dispatch")}
    steps = []
    for raw in session["steps"]:
        step = {key: value for key, value in raw.items() if key not in ("view", "draft")}
        action = step["do"]
        if action == "type":
            composer = step["text"]
            panel.sync_filter(spec, state, composer)
        elif action == "move":
            panel.sync_filter(spec, state, composer)
            panel.move_selection(spec, state, step["delta"])
        elif action == "toggle":
            panel.sync_filter(spec, state, composer)
            panel.toggle_current(spec, state)
        elif action == "tab":
            incoming = panel.move_tab(spec, state, step["delta"], typed=composer)
            step["draft"] = incoming
            if incoming is not None:
                composer = incoming
            panel.sync_filter(spec, state, composer)
        else:
            raise ValueError(f"unknown action {action!r}")
        step["view"] = step_view(spec, state)
        steps.append(step)
    panel.sync_filter(spec, state, composer)
    await spec.on_confirm(panel.build_result(spec, state))
    if len(client.lines) > 1:
        raise AssertionError(f"one confirm sent {len(client.lines)} commands")
    result["steps"] = steps
    result["dispatch"] = client.lines[0] if client.lines else None
    return result


async def recompute(fixture: dict[str, Any]) -> dict[str, Any]:
    """The fixture with every expectation recomputed by the Python client."""

    out = copy.deepcopy(fixture)
    response = fixture["response"]
    expected = {
        key: value for key, value in fixture.get("expected", {}).items() if key in ("rust", "deviation")
    }
    expected["form"] = expected_form(response)
    expected["hints"] = await expected_hints(response)
    out["expected"] = expected
    out["sessions"] = [await run_session(response, session) for session in fixture.get("sessions", [])]
    return out


def fixture_paths(ids: list[str] | None = None) -> list[Path]:
    paths = sorted(FIXTURES_DIR.glob("*.json"))
    if ids:
        wanted = set(ids)
        paths = [path for path in paths if path.stem in wanted]
        missing = wanted - {path.stem for path in paths}
        if missing:
            raise SystemExit(f"no such fixture: {', '.join(sorted(missing))}")
    return paths


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    path.write_text(
        json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--write", action="store_true", help="rewrite expectations in place")
    parser.add_argument("ids", nargs="*", help="fixture ids (default: all)")
    args = parser.parse_args(argv)
    stale = []
    for path in fixture_paths(args.ids):
        fixture = read_json(path)
        actual = asyncio.run(recompute(fixture))
        if actual == fixture:
            continue
        if args.write:
            write_json(path, actual)
            print(f"wrote {path.relative_to(REPO_ROOT)}")
        else:
            stale.append(path.stem)
    if stale:
        print(f"expectations differ from the Python client: {', '.join(stale)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
