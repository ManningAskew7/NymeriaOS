"""Record the live form fixtures from a backend.

Each scenario sends one typed command line through the Python client's own
``execute_command`` (the body the terminal client sends: ``source``,
``actor`` and ``surface`` cli or user, ``supports_forms`` true) on a fresh
thread created for this run, scrubs the response with the corpus scrubber
(``../../tools/scrub.py``), and writes it with the scenario's sessions as
``fixtures/<id>.json``; ``expect.py`` then fills the expectations.

Safety, by construction: every command either only reads or changes only
this run's own threads (titled ``bugtest-nym-m3-forms-...``); no form is
ever confirmed here, so no confirm question is answered and no chain goes
past its first step. The provider setup chain is started only when no setup
is pending for the account, and cancelled again at once.

The token is read only from the variable named by ``--token-env`` (default
``NYMERIA_MCP_TOKEN``), never printed, written or taken as an argument.

From the repository root::

    python3 conformance/cli/forms/tools/record.py --api-url http://localhost:8000
    python3 conformance/cli/forms/tools/record.py think-picker family-menu
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_DIR))
sys.path.insert(0, str(TOOLS_DIR.parent.parent / "tools"))

import expect  # noqa: E402  (also puts the backend package on sys.path)
from scrub import Scrubber  # noqa: E402

DEFAULT_TOKEN_ENV = "NYMERIA_MCP_TOKEN"
PREFIX = "bugtest-nym-m3-forms"
# The title the label hint scenario gives its own thread (scrubbed, like
# every other run-specific name).
RENAMED = f"{PREFIX}-renamed"
NON_ADMIN = "claude-test"

# A provider that needs an API key, used for the first step of the setup
# chain. With no key on the server that step is a masked text field.
SETUP_PROVIDER = "mistral"

# id, description, typed line, thread ("main", "other" or "guest", the
# non-admin account's own thread), sessions. ``{other}`` in a line is the
# second thread's id.
SCENARIOS: list[dict[str, Any]] = [
    {
        "id": "model-picker",
        "description": "Bare /model: the model picker, a filter line over a radio list.",
        "line": "/model",
        "sessions": [
            {"description": "Enter at once applies the row the cursor opened on.", "steps": []},
            {
                "description": "A filter narrows the list; the second match is applied.",
                "steps": [{"do": "type", "text": "opus"}, {"do": "move", "delta": 1}],
            },
            {
                "description": "A filter nothing matches leaves nothing to apply: a quiet close.",
                "steps": [{"do": "type", "text": "zz-no-such-model"}],
            },
            {
                "description": "Up from the first row wraps to the last.",
                "steps": [{"do": "move", "delta": -1}],
            },
        ],
    },
    {
        "id": "think-picker",
        "description": "Bare /think: two scope tabs, each a radio list with its current level marked.",
        "line": "/think",
        "sessions": [
            {"description": "The opening tab's current level, applied.", "steps": []},
            {
                "description": "The second tab, one row down.",
                "steps": [{"do": "tab", "delta": 1}, {"do": "move", "delta": 1}],
            },
            {
                "description": "Typing filters a list that has no filter line; the match is applied.",
                "steps": [{"do": "type", "text": "hig"}],
            },
            {
                "description": "A step to the other tab and back keeps each tab's typed text.",
                "steps": [
                    {"do": "type", "text": "me"},
                    {"do": "tab", "delta": 1},
                    {"do": "type", "text": "lo"},
                    {"do": "tab", "delta": -1},
                ],
            },
        ],
    },
    {
        "id": "generated-picker",
        "description": "/skills show without its argument: the picker generated from the declared param.",
        "line": "/skills show",
        "sessions": [
            {"description": "The first skill.", "steps": []},
            {
                "description": "Filtered, then two rows down.",
                "steps": [{"do": "type", "text": "an"}, {"do": "move", "delta": 2}],
            },
        ],
    },
    {
        "id": "scope-picker",
        "description": "/skills enable without its argument: a generated picker with one tab per scope.",
        "line": "/skills enable",
        "sessions": [
            {"description": "This thread's tab, first row.", "steps": []},
            {
                "description": "The global tab uses its own template and key.",
                "steps": [{"do": "tab", "delta": 1}, {"do": "move", "delta": 1}],
            },
        ],
    },
    {
        "id": "scope-picker-non-admin",
        "description": "The same picker for a non-admin account: the global tab is not offered.",
        "line": "/skills enable",
        "thread": "guest",
        "sessions": [
            {
                "description": "One tab: stepping does nothing and the draft stays.",
                "steps": [{"do": "type", "text": "a"}, {"do": "tab", "delta": 1}],
            },
        ],
    },
    {
        "id": "family-menu",
        "description": "Bare /thread: the family menu, a filter over the subcommands it may run.",
        "line": "/thread",
        "sessions": [
            {"description": "The first subcommand.", "steps": []},
            {
                "description": "Filtered to one subcommand.",
                "steps": [{"do": "type", "text": "renam"}],
            },
        ],
    },
    {
        "id": "confirm-question",
        "description": "/clear: the confirm question, one action tab that sends the line with --yes.",
        "line": "/clear",
        "sessions": [
            {"description": "Enter sends the typed line with --yes.", "steps": []},
            {
                "description": "Typing on an action tab changes nothing that is sent.",
                "steps": [{"do": "type", "text": "anything"}],
            },
        ],
    },
    {
        "id": "chain-first-step",
        "description": "The first step of /provider setup: a one-tab rail with a masked API key field.",
        "line": f"/provider setup {SETUP_PROVIDER}",
        "setup_chain": True,
        "sessions": [
            {
                "description": "A value with no white space is sent as typed.",
                "steps": [{"do": "type", "text": "test-not-a-key"}],
            },
            {
                "description": "A value with white space is quoted.",
                "steps": [{"do": "type", "text": "  not a key  "}],
            },
            {"description": "A blank value: a quiet close.", "steps": [{"do": "type", "text": "   "}]},
        ],
    },
    {
        "id": "hint-thread-label",
        "description": "/thread rename: a label hint and no form.",
        "line": f"/thread rename {RENAMED}",
    },
    {
        "id": "hint-switch-thread",
        "description": "/thread switch to another thread: a switch hint naming it.",
        "line": "/thread switch {other}",
    },
    {
        "id": "hint-reasoning",
        "description": "/think high thread: a reasoning hint.",
        "line": "/think high thread",
    },
    {
        "id": "hint-model",
        "description": "/model <name> thread: a model hint.",
        "line": "/model {model} thread",
    },
    {
        "id": "hint-unknown-key",
        "description": "/think display updates thread: a state key the client does not know, ignored.",
        "line": "/think display updates thread",
    },
    {
        "id": "command-error",
        "description": "An unknown skill: an error result, which carries no data.",
        "line": "/skills show no-such-skill-nym-m3",
    },
]


async def _record(args: argparse.Namespace, token: str) -> int:
    from nymeria.triggers.api_client import NymeriaAPIClient

    api = NymeriaAPIClient(base_url=args.api_url, api_key=token)
    tag = secrets.token_hex(3)
    threads = {
        "main": (f"{PREFIX}-{tag}", "default"),
        "other": (f"{PREFIX}-other-{tag}", "default"),
        "guest": (f"{PREFIX}-guest-{tag}", NON_ADMIN),
    }
    wanted = [s for s in SCENARIOS if not args.ids or s["id"] in args.ids]
    try:
        health = await api._get("/health")  # noqa: SLF001 - the one unauthenticated read
        for thread_id, user_id in threads.values():
            await api.claim_thread(thread_id, user_id, title=thread_id, platform="cli")
            print(f"thread {thread_id} ({user_id})")
        model = await _current_model(api, threads["main"][0])
        scrubber = Scrubber(
            thread_ids=[thread_id for thread_id, _user in threads.values()],
            literals=[RENAMED],
        )
        for scenario in wanted:
            thread_id, user_id = threads[scenario.get("thread", "main")]
            line = scenario["line"].format(other=threads["other"][0], model=model)
            if scenario.get("setup_chain"):
                body = await _setup_chain_first_step(api, line, thread_id, user_id)
                if body is None:
                    continue
            else:
                body = await _execute(api, line, thread_id, user_id)
            fixture = {
                "id": scenario["id"],
                "description": scenario["description"],
                "source": "recorded",
                "recorded": date.today().isoformat(),
                "backend": {"version": health.get("version", ""), "checkout_commit": _commit()},
                "request": {
                    "line": line,
                    "thread_id": thread_id,
                    "act_as": user_id if user_id != "default" else None,
                },
                "response": body,
                "sessions": scenario.get("sessions", []),
            }
            fixture = json.loads(scrubber.scrub(json.dumps(fixture, ensure_ascii=False)))
            fixture = await expect.recompute(fixture)
            path = expect.FIXTURES_DIR / f"{scenario['id']}.json"
            expect.write_json(path, fixture)
            form = fixture["expected"]["form"]
            print(f"wrote {path.name}: form {'yes' if form else 'no'}, hints {len(fixture['expected']['hints'])}")
        print(f"scrubbed: {dict(sorted(scrubber.counts.items()))}")
    finally:
        await api.close()
    return 0


async def _execute(api: Any, line: str, thread_id: str, user_id: str) -> dict[str, Any]:
    return await api.execute_command(
        line,
        thread_id=thread_id,
        source="cli",
        actor="user",
        surface="cli",
        user_id=user_id,
        supports_forms=True,
    )


async def _current_model(api: Any, thread_id: str) -> str:
    """The model the thread runs now, from the picker's current row, so the
    model hint scenario writes back the value it already has."""

    body = await _execute(api, "/model", thread_id, "default")
    form = (body.get("data") or {}).get("form") or {}
    for tab in form.get("tabs") or []:
        for field in tab.get("fields") or []:
            for option in field.get("options") or []:
                if option.get("current"):
                    return str(option["id"])
    raise SystemExit("the model picker marks no current model; pass on the model hint scenario")


async def _setup_chain_first_step(
    api: Any, line: str, thread_id: str, user_id: str
) -> dict[str, Any] | None:
    """Start the setup chain only when none is pending, then cancel it."""

    pending = await _execute(api, "/provider setup", thread_id, user_id)
    if pending.get("success", True) and (pending.get("data") or {}).get("form"):
        print("a provider setup is pending for this account: chain-first-step skipped")
        return None
    try:
        return await _execute(api, line, thread_id, user_id)
    finally:
        cancelled = await _execute(api, "/provider setup cancel", thread_id, user_id)
        print(f"provider setup cancel: {cancelled.get('markdown', '')!r}")


def _commit() -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(expect.REPO_ROOT), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--api-url", default="http://localhost:8000")
    parser.add_argument("--token-env", default=DEFAULT_TOKEN_ENV)
    parser.add_argument("ids", nargs="*", help="scenario ids (default: all)")
    args = parser.parse_args(argv)
    token = os.environ.get(args.token_env, "")
    if not token:
        print(f"error: the environment variable {args.token_env} is not set", file=sys.stderr)
        return 2
    return asyncio.run(_record(args, token))


if __name__ == "__main__":
    raise SystemExit(main())
