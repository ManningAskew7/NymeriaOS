"""Record the command fixtures from a live backend.

Writes, beside this file: the catalog an admin and a non-admin see
(`GET /commands`), and the command exchanges of `SCENARIOS` (each line sent
the way the Rust client sends it, with the server's answer). Everything is
scrubbed with the corpus scrubber (`../tools/scrub.py`) before it is
written. `secrets.json` is not recorded: it is the shared spec of the
history rule.

The token is read only from the variable `--token-env` names (default
`NYMERIA_CONFORMANCE_TOKEN`); it is never printed, written, or an argument.
A run creates its own fresh thread `bugtest-nym-m3-commands-<random>` and one
user alias, `/nymcorpusshow` for `/thread show`, which it deletes again.
Every line it sends only reads, or changes that thread alone (its title,
which it sets back to the thread's id at the end); the confirm question of
`/clear` is never answered. From the repository root:

    NYMERIA_CONFORMANCE_TOKEN=... python3 conformance/cli/commands/record.py \\
        --api-url http://localhost:8000 --non-admin <a non-admin account id>
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))

from scrub import Scrubber  # noqa: E402

DEFAULT_TOKEN_ENV = "NYMERIA_CONFORMANCE_TOKEN"
USER_ALIAS = "nymcorpusshow"
CATALOG_QUERY = "actor=user&surface=cli&supports_forms=true"

# Each exchange: the line typed, the catalog the client holds when it is
# typed, where the Rust client sends it (`route`), how it is sent (`send`:
# `execute`, `chat`, or none for a line that never leaves the client), and
# what the Python client does with the same line (`python`: its route and
# the deviations that make it differ).
SCENARIOS: list[dict[str, Any]] = [
    {
        "id": "plain-forward",
        "description": "A catalog command is forwarded as typed.",
        "typed": "/thread show",
        "catalog": "admin",
        "route": "forward",
        "send": "execute",
        "python": {"route": "forward", "deviations": []},
    },
    {
        "id": "quoted-spaces",
        "description": "Quotes and a run of spaces reach the server as typed; the title keeps both spaces.",
        "typed": '/thread rename "corpus  two  spaces"',
        "catalog": "admin",
        "route": "forward",
        "send": "execute",
        "python": {"route": "forward", "deviations": ["D01"]},
    },
    {
        "id": "apostrophe",
        "description": "An apostrophe in prose is sent as typed; the Python client refuses the line before sending it.",
        "typed": "/thread rename corpus don't panic",
        "catalog": "admin",
        "route": "forward",
        "send": "execute",
        "python": {"route": "forward", "deviations": ["D01"]},
    },
    {
        "id": "json-token",
        "description": "A `--json` token is the user's text, not a flag: it reaches the server.",
        "typed": "/thread rename corpus --json",
        "catalog": "admin",
        "route": "forward",
        "send": "execute",
        "python": {"route": "forward", "deviations": ["D02"]},
    },
    {
        "id": "root-alias",
        "description": "A single-word alias of a root is sent as typed; the server expands it and answers with a form.",
        "typed": "/effort",
        "catalog": "admin",
        "route": "forward",
        "send": "execute",
        "python": {"route": "forward", "deviations": ["D01"]},
    },
    {
        "id": "alias-of-a-subcommand",
        "description": "A root-shaped alias of a deeper command (`/title` for `/thread rename`), with a state hint back.",
        "typed": "/title corpus-alias",
        "catalog": "admin",
        "route": "forward",
        "send": "execute",
        "python": {"route": "forward", "deviations": []},
    },
    {
        "id": "user-alias",
        "description": "The user's own alias is forwarded as typed and the server expands it.",
        "typed": f"/{USER_ALIAS}",
        "catalog": "admin",
        "route": "forward",
        "send": "execute",
        "python": {"route": "forward", "deviations": []},
    },
    {
        "id": "chat-stream",
        "description": "A chat-stream command is sent as a chat message and answered as a turn.",
        "typed": "/compact",
        "catalog": "admin",
        "route": "chat_stream",
        "send": "chat",
        "python": {"route": "chat_stream", "deviations": []},
    },
    {
        "id": "unknown-command",
        "description": "A word nobody knows is forwarded; the server answers it.",
        "typed": "/nosuchcommand foo",
        "catalog": "admin",
        "route": "forward",
        "send": "execute",
        "python": {"route": "forward", "deviations": []},
    },
    {
        "id": "stale-chat-stream",
        "description": "With no catalog a chat-stream command is forwarded; the server says it runs in a turn, so it is sent again as chat.",
        "typed": "/continue",
        "catalog": "none",
        "route": "forward",
        "send": "execute",
        "resend_as_chat": True,
        "python": {"route": "forward", "deviations": ["D79"]},
    },
    {
        "id": "flat-alias-chat-stream",
        "description": "A flat alias of a chat-stream command is not keyed; the server's answer sends it on as chat.",
        "typed": "/orchestrate_clear",
        "catalog": "admin",
        "route": "forward",
        "send": "execute",
        "resend_as_chat": True,
        "python": {"route": "forward", "deviations": ["D79"]},
    },
    {
        "id": "error-level",
        "description": "A refused argument comes back at the error level.",
        "typed": "/think bogus",
        "catalog": "admin",
        "route": "forward",
        "send": "execute",
        "python": {"route": "forward", "deviations": []},
    },
    {
        "id": "state-hint",
        "description": "A rename answers with a `thread_label` state hint.",
        "typed": "/thread rename corpus-hints",
        "catalog": "admin",
        "route": "forward",
        "send": "execute",
        "python": {"route": "forward", "deviations": []},
    },
    {
        "id": "confirm-question",
        "description": "A destructive command asks first: a confirm form whose submit adds `--yes`. Never answered.",
        "typed": "/clear",
        "catalog": "admin",
        "route": "forward",
        "send": "execute",
        "python": {"route": "forward", "deviations": []},
    },
    {
        "id": "forward-without-catalog",
        "description": "Before any catalog arrived a command is still forwarded.",
        "typed": "/thread show",
        "catalog": "none",
        "route": "forward",
        "send": "execute",
        "python": {"route": "forward", "deviations": []},
    },
    {
        "id": "non-admin-refused",
        "description": "A command the non-admin catalog does not list is forwarded; the server refuses it.",
        "typed": "/env show",
        "catalog": "user",
        "route": "forward",
        "send": "execute",
        "act_as": "non-admin",
        "python": {"route": "forward", "deviations": []},
    },
    {
        "id": "stop",
        "description": "`/stop` is the client's own, whatever follows it.",
        "typed": "/STOP please",
        "catalog": "admin",
        "route": "stop",
        "python": {"route": "stop", "deviations": []},
    },
    {
        "id": "owned-root",
        "description": "A command the client owns never leaves it.",
        "typed": "/theme set accent #ffffff",
        "catalog": "admin",
        "route": "owned",
        "python": {"route": "owned", "deviations": []},
    },
    {
        "id": "owned-family-subcommand",
        "description": "A client-owned subcommand under the family's server alias.",
        "typed": "/acct su someone",
        "catalog": "admin",
        "route": "owned",
        "python": {"route": "owned", "deviations": []},
    },
    {
        "id": "owned-help",
        "description": "`/help` is the client's: it shows the server's cards and adds its own commands.",
        "typed": "/h think",
        "catalog": "admin",
        "route": "owned",
        "python": {"route": "owned", "deviations": ["D04"]},
    },
    {
        "id": "server-subcommand-of-an-owned-family",
        "description": "A server subcommand of a family the client also owns subcommands of.",
        "typed": "/doctor auth",
        "catalog": "admin",
        "route": "forward",
        "send": "execute",
        "python": {"route": "forward", "deviations": []},
    },
    {
        "id": "endpoint-wrapper",
        "description": "A spelling the Python client handles itself (`/model set`) is the server's here.",
        "typed": "/model set some-model",
        "catalog": "admin",
        "route": "forward",
        "python": {"route": "owned", "deviations": ["D03"]},
    },
    {
        "id": "message",
        "description": "A line without a leading slash is a chat message.",
        "typed": "summarise /auth for me",
        "catalog": "admin",
        "route": "message",
        "python": {"route": "message", "deviations": []},
    },
]


class Backend:
    def __init__(self, api_url: str, token: str, non_admin: str) -> None:
        self.api_url = api_url.rstrip("/")
        self._token = token
        self.non_admin = non_admin

    def call(
        self, method: str, path: str, body: Any = None, *, act_as: str | None = None
    ) -> tuple[int, bytes]:
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.api_url + path, data=data, method=method)
        request.add_header("Authorization", f"Bearer {self._token}")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if act_as:
            request.add_header("X-Nymeria-Act-As", act_as)
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def stream(self, body: dict[str, Any]) -> tuple[int, list[str]]:
        request = urllib.request.Request(
            self.api_url + "/chat", data=json.dumps(body).encode(), method="POST"
        )
        request.add_header("Authorization", f"Bearer {self._token}")
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "text/event-stream")
        lines = []
        with urllib.request.urlopen(request, timeout=300) as response:
            for raw in response:
                line = raw.decode("utf-8").rstrip("\n").rstrip("\r")
                if line.startswith("data: "):
                    lines.append(line[len("data: ") :])
            return response.status, lines


def execute_body(line: str, thread_id: str | None) -> dict[str, Any]:
    """The body the Rust client sends (`nym-protocol` `execute_command`)."""
    return {
        "command": line,
        "thread_id": thread_id,
        "source": "cli",
        "actor": "user",
        "surface": "cli",
        "supports_forms": True,
    }


def chat_body(line: str, thread_id: str) -> dict[str, Any]:
    """The body the Rust client sends (`nym-protocol` `chat`)."""
    return {"message": line, "thread_id": thread_id, "client": "cli", "supports_reclaim_offers": True}


def must(status: int, body: bytes, what: str) -> Any:
    if status != 200:
        sys.exit(f"{what}: HTTP {status}: {body[:300]!r}")
    return json.loads(body)


def write_json(path: Path, value: Any) -> None:
    path.write_text(
        json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--api-url", default="http://localhost:8000")
    parser.add_argument("--token-env", default=DEFAULT_TOKEN_ENV)
    parser.add_argument("--non-admin", required=True, help="a non-admin account to act as")
    parser.add_argument("--scrub-literal", action="append", default=[])
    args = parser.parse_args()
    token = os.environ.get(args.token_env, "")
    if not token:
        sys.exit(f"set {args.token_env} to an admin token")
    backend = Backend(args.api_url, token, args.non_admin)

    version = must(*backend.call("GET", "/health"), "GET /health").get("version")
    thread_id = f"bugtest-nym-m3-commands-{secrets.token_hex(4)}"
    must(*backend.call("POST", f"/threads/{thread_id}/claim", {"platform": "cli"}), "claim")
    must(
        *backend.call(
            "POST", "/commands/execute", execute_body(f"/thread rename {thread_id}", thread_id)
        ),
        "title the thread",
    )
    scrubber = Scrubber(thread_ids=[thread_id], literals=[*args.scrub_literal, args.non_admin])
    recorded: list[dict[str, Any]] = []
    catalogs: dict[str, Any] = {}
    try:
        must(
            *backend.call(
                "POST",
                "/commands/execute",
                execute_body(f"/alias create {USER_ALIAS} thread show", thread_id),
            ),
            "create the user alias",
        )
        for name, act_as in (("admin", None), ("user", backend.non_admin)):
            status, body = backend.call("GET", f"/commands?{CATALOG_QUERY}", act_as=act_as)
            must(status, body, f"GET /commands ({name})")
            catalogs[name] = json.loads(scrubber.scrub(body.decode("utf-8")))
        for scenario in SCENARIOS:
            exchange = {key: value for key, value in scenario.items() if key != "act_as"}
            exchange["request"] = None
            exchange["response"] = None
            if scenario.get("send") == "execute":
                act_as = backend.non_admin if scenario.get("act_as") else None
                request_thread = None if act_as else thread_id
                body = execute_body(scenario["typed"], request_thread)
                status, answer = backend.call("POST", "/commands/execute", body, act_as=act_as)
                exchange["request"] = {
                    "method": "POST",
                    "path": "/commands/execute",
                    "acting": "non-admin" if act_as else "admin",
                    "body": json.loads(scrubber.scrub(json.dumps(body))),
                }
                exchange["response"] = {
                    "status": status,
                    "body": json.loads(scrubber.scrub(answer.decode("utf-8"))),
                }
            elif scenario.get("send") == "chat":
                body = chat_body(scenario["typed"], thread_id)
                status, lines = backend.stream(body)
                exchange["request"] = {
                    "method": "POST",
                    "path": "/chat",
                    "acting": "admin",
                    "body": json.loads(scrubber.scrub(json.dumps(body))),
                }
                exchange["response"] = {
                    "status": status,
                    "stream": [json.loads(scrubber.scrub(line)) for line in lines],
                }
            recorded.append(exchange)
    finally:
        backend.call(
            "POST",
            "/commands/execute",
            execute_body(f"/alias delete {USER_ALIAS}", thread_id),
        )
        backend.call(
            "POST", "/commands/execute", execute_body(f"/thread rename {thread_id}", thread_id)
        )

    commit = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, cwd=HERE
    ).stdout.strip()
    write_json(HERE / "catalog-admin.json", catalogs["admin"])
    write_json(HERE / "catalog-user.json", catalogs["user"])
    write_json(HERE / "exchanges.json", recorded)
    write_json(
        HERE / "meta.json",
        {
            "backend": {"version": version, "checkout_commit": commit},
            "recorded": date.today().isoformat(),
            "source": "recorded",
            "catalogs": {
                "admin": {
                    "request": f"GET /commands?{CATALOG_QUERY}",
                    "acting": "the owner account (admin)",
                    "user_alias": f"/{USER_ALIAS} for /thread show, created for the recording",
                },
                "user": {
                    "request": f"GET /commands?{CATALOG_QUERY}",
                    "acting": "a non-admin account, through X-Nymeria-Act-As",
                },
            },
            "scrubbed": dict(sorted(scrubber.counts.items())),
        },
    )
    print(f"wrote {len(recorded)} exchanges and two catalogs; scrubbed {scrubber.counts}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
