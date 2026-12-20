# Form contract fixtures

Command responses that carry a form (`data.form`, contract version 1) or
state hints (`data.state`), and what a terminal client must do with them:
the form it adapts to, or none; the client actions its hints ask for; and,
for sessions of panel actions, the state after each action and the command
line Enter sends. The Python CLI is the reference: every expectation is what
`Nymeria/nymeria/triggers/cli/commands/form_contract.py` and
`rendering/form_panel.py` do. The Rust client (`nymeria-cli`, `nym-core`
`form/` and `hints.rs`) reads the same files; where it differs on purpose, a
fixture says so (Deviations, below).

The contract itself is `Nymeria/nymeria/core/command_forms.py` (its module
docstring). This corpus is how a client consumes it.

Tests: `Nymeria/tests/test_cli_form_fixtures.py` (Python),
`nymeria-cli/crates/nym-core/tests/form_fixtures.rs` and `hints.rs` (Rust),
and the quoting unit tests in `nym-core` `form/quote.rs`.

## Layout

```
conformance/cli/forms/
  README.md            this contract
  fixtures/<id>.json   one response, its expectations and its sessions
  quote-vectors.json   Python's quoting and white space, for a client that quotes by hand
  tools/
    expect.py          the Python client's reading of every fixture (check, or --write)
    record.py          records the live fixtures from a backend
    synthesize.py      builds the synthetic fixtures and the quoting vectors
```

Every file is UTF-8 with LF line endings and a trailing newline, written
with sorted keys and two-space indent.

## A fixture

| Field | Meaning |
| --- | --- |
| `id` | Equal to the file name. |
| `description` | One sentence: what the response holds. |
| `source` | `recorded` (a live backend) or `synthetic` (built by the server's own producer functions, or derived from a recorded fixture). |
| `request` | Recorded only: `{line, thread_id, act_as}`, the typed line, the thread it ran on, and the non-admin account it ran as (null for the owner). |
| `backend`, `recorded` | Recorded only: `{version, checkout_commit}` and the date. |
| `code_path` | Synthetic only: the producer that built the payload. |
| `derived_from` | Derived only: the recorded fixture whose response was changed. `description` names the change; every other byte is the recording's. |
| `response` | The `POST /commands/execute` body: `success`, `markdown`, `level`, `command`, `data`. |
| `expected.form` | The adapted form, or null (below). |
| `expected.hints` | The client actions `data.state` asks for, as Python dispatches them, in order. |
| `sessions` | Panel actions and their outcomes (below). |

A client reads `data` only on a successful result (`success` true), as the
Python client does; an error result carries none anyway.

### `expected.form`

Null when the client shows no form and prints the markdown instead (EB36).
Otherwise:

```
{"title": str, "notes": [str], "start_tab": int,
 "tabs": [{"label": str, "view": VIEW}]}
```

`start_tab` is the tab the form opens on (the first one flagged `active`,
else 0). Each tab's `view` is what the panel draws on that tab when it is
first reached: open the form, then step right from `start_tab` with nothing
typed, once per tab.

```
VIEW = {"input": INPUT, "list": LIST, "footer": str}
INPUT = null                                      a tab that is only a list
      | {"kind": "filter", "placeholder": str}    typing filters the list
      | {"kind": "text", "label": str, "placeholder": str, "secret": bool}
      | {"kind": "action", "description": str}    no fields: Enter runs the command as it is
LIST = null | {"multiple": bool, "cursor": int,
               "rows": [{"id", "label", "meta", "description", "current", "checked"}]}
```

`multiple` is a checkbox list. `rows` are the rows the filter leaves;
`cursor` indexes them (0 when there are none). `current` is the server's
mark (a radio list draws it, and the cursor opens on it); `checked` is a
checkbox row's state. `footer` is the key hint row: the server's
`footer_hint` when it gave one, else the wording for the tab's kind.

### Sessions

```
{"description": str,
 "steps": [{"do": ACTION, ..., "view": STEP, "draft"?: str | null}],
 "dispatch": str | null}
```

A session starts from a freshly opened form with an empty composer. The
composer is the only place text is typed, and the form reads its text:

| `do` | Fields | What the client does |
| --- | --- | --- |
| `type` | `text` | The composer now holds `text` (it replaces, it does not append); the form is told. |
| `move` | `delta` | Up (`-1`) or Down (`+1`) in the list, wrapping. |
| `toggle` | | Space on the cursor's row of a checkbox list. |
| `tab` | `delta` | Step along the rail, wrapping, handing the composer's text to the form; `draft` is the text the composer holds afterwards (null when nothing moved: one tab only). |

After each step, `view` is:

```
STEP = {"tab": int, "text": str,
        "list": null | {"cursor": int, "visible": [id], "checked": [id]}}
```

`text` is the composer's text as the form reads it (line breaks dropped);
`visible` are the ids of the rows left; `checked` the visible rows checked.

At the end, Enter: `dispatch` is the exact line sent to
`POST /commands/execute` (with its leading `/`), or null when the form
closes without sending (every value the command needs is blank). Values
with white space inside are quoted as Python's `shlex.quote` quotes them.

Typing filters the list of any tab that has one, with or without a filter
line. A changed filter leaves the cursor on the row it was on while that row
is still listed, and otherwise puts it on the first row left (never on a row
number carried over from the longer list): the sessions pin it for both
clients.

## Deviations

An object (`expected`, a session or a step) may carry `"rust": {...}` and
`"deviation": "Dnn"`. Each key under `rust` replaces the same key of that
object for the Rust client; the Python client is held to the plain value.
`Dnn` names the file in `nymeria-cli/parity/deviations/`. The Python test
fails an override whose value equals Python's (the deviation no longer
shows) or whose deviation file does not exist.

## quote-vectors.json

`isspace`: every code point Python's `str.isspace` accepts, as hex.
`vectors`: for fixed and seeded random inputs, Python's `shlex.quote` and
the confirm's value quoting (`form_contract._quote_value`: trimmed, quoted
only when white space is left inside, blank gives ""). Regenerated by
`synthesize.py`.

## Recording and regenerating

From the repository root. `record.py` reads its token only from the
environment variable named by `--token-env` (default `NYMERIA_MCP_TOKEN`),
creates fresh threads titled `bugtest-nym-m3-forms-...` (one for the owner,
one more to switch to, one for the non-admin account `claude-test`), and
runs only commands that read or change those threads. It never confirms a
form, so no confirm question is answered and no chain goes past its first
step; the provider setup chain is started only when none is pending and is
cancelled at once.

```bash
python3 conformance/cli/forms/tools/record.py --api-url http://localhost:8000
python3 conformance/cli/forms/tools/synthesize.py
python3 conformance/cli/forms/tools/expect.py            # check, exit 1 on a difference
python3 conformance/cli/forms/tools/expect.py --write    # after a deliberate client change
```

Recordings are scrubbed with the corpus scrubber (`../tools/scrub.py`,
placeholder scheme in `../README.md`); the run's own thread ids become
`thread-N` and the title the label scenario sets becomes `scrubbed-1`. Model
names, skill names and subcommand lists are kept real: they identify no
one. Read a new recording before committing it.

A payload no live run reaches safely (a chain step past the first, a
checkbox list, which no command sends today) is built in `synthesize.py`
by calling the server's own producer with stand-in records; variants of a
recorded payload (an unknown version, a dropped part) are made there by
one named change to a copy. Never hand-write a payload.

## Fixtures

| Id | Source | Sessions | What |
| --- | --- | --- | --- |
| `model-picker` | recorded | 4 | Bare `/model`: a filter line over a radio list. |
| `think-picker` | recorded | 4 | Bare `/think`: two scope tabs of radio lists, current levels marked. |
| `generated-picker` | recorded | 2 | `/skills show` with no argument: the picker generated from the declared param. |
| `scope-picker` | recorded | 2 | `/skills enable` with no argument: one generated tab per scope. |
| `scope-picker-non-admin` | recorded | 1 | The same for a non-admin: no global tab. |
| `family-menu` | recorded | 2 | Bare `/thread`: the subcommand menu. |
| `confirm-question` | recorded | 2 | `/clear`: one action tab that sends the line with `--yes`. |
| `chain-first-step` | recorded | 3 | `/provider setup mistral`: the first step, a masked API key field. |
| `chain-text-step` | synthetic | 3 | A setup rail at a plain text step (model id). |
| `chain-later-step` | synthetic | 7 | A CLIProxy login rail: target list, masked paste field, status list, a note. |
| `checkbox-form` | synthetic | 5 | A checkbox list: ids quoted one by one, sorted, joined by one space. |
| `substitution-once` | synthetic | 2 | A typed value that spells a placeholder is sent as typed. |
| `repeated-key` | synthetic | 2 | Two fields with one key: the later field's value fills it. |
| `hint-model`, `hint-reasoning`, `hint-switch-thread`, `hint-thread-label` | recorded | 0 | One state hint each. |
| `hint-unknown-key` | recorded | 0 | A state key the client does not know. |
| `hints-every-key`, `hints-ignored-shapes` | synthetic | 0 | Every known hint with padding; each in a shape that is ignored. |
| `command-error` | recorded | 0 | An error result: no data. |
| `odd-*` | synthetic | 0 | Usable payloads with dropped parts, a float version, two active tabs, an action made from an unknown field. |
| `unusable-*` | synthetic | 0 | Ten payloads that give no form. |
| `deviation-*` | synthetic | 0 or 1 | The Rust client's deliberate differences (D85, D86). |
