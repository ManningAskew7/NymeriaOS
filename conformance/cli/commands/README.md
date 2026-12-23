# Command corpus

The slash-command half of the terminal-client corpus: the command catalog
two accounts see, recorded command exchanges, and the lines the input
history must never keep. Plain JSON, read by both clients:

- Rust: `nymeria-cli/crates/nym-core/tests/command_*.rs` (catalog, routing,
  slash panel, history rule) and `nymeria-cli/crates/nym-protocol/tests/commands.rs`
  (the requests, byte for byte, and the answers read back).
- Python: `Nymeria/tests/test_cli_command_corpus.py`, on what the Python
  client can honestly be held to: route classes, what it sends when it
  forwards, the secret vectors. Where a registered deviation makes the two
  clients differ, the fixture names it and the test checks the difference
  is real.

## Layout

```
conformance/cli/commands/
  README.md          this contract
  catalog-admin.json the catalog as an admin sees it
  catalog-user.json  the catalog as a non-admin sees it
  exchanges.json     typed lines: where each goes, what is sent, the answer
  secrets.json       the history rule's vectors
  meta.json          where the recorded files came from
  record.py          records the catalogs and exchanges from a live backend
  gen_entities.py    writes nym-core's HTML entity table from Python's
```

Files are UTF-8, two-space indent, sorted keys, a trailing newline.

## catalog-admin.json, catalog-user.json

The body of `GET /commands?actor=user&surface=cli&supports_forms=true`
exactly as the server answered, scrubbed: the owner account (an admin) and,
through `X-Nymeria-Act-As`, a non-admin one. The admin recording created one
user alias, `/nymcorpusshow` for `/thread show`, so the admin catalog lists
it under that entry's `user_aliases`; the non-admin catalog has none.

## exchanges.json

A list; each entry is one typed line.

| Field | Meaning |
| --- | --- |
| `id`, `description` | The scenario. |
| `typed` | The line exactly as the user submitted it. |
| `catalog` | The catalog the client holds: `admin`, `user`, or `none` (none fetched yet, or one that does not know the line). |
| `route` | Where a client sends it (below). |
| `send` | `execute` (`POST /commands/execute`), `chat` (`POST /chat`), or absent: the line never leaves the client. |
| `resend_as_chat` | `true` when the answer says the line runs inside a turn (`success` false, `data.execution_kind` `chat_stream`): it is sent again as chat, once (D79). |
| `python` | `{route, deviations}`: the Python client's route class for the same line, and the deviation files that make it differ. |
| `request` | `{method, path, acting, body}` as the Rust client sent it (`acting`: `admin` or `non-admin`); `null` when nothing is sent. |
| `response` | `{status, body}` for a command, `{status, stream}` (the SSE payloads in order) for chat; `null` when nothing is sent. |

Route classes:

- `message`: no leading `/`; a chat message.
- `stop`: `/stop` in any spelling of its first word, whatever follows, or any
  spelling the catalog resolves to `/stop`. Handled locally.
- `owned`: a command the client runs itself: the first word, or the first
  two for a subcommand of a server family (`/acct su`), under any spelling
  of the family the catalog knows.
- `chat_stream`: the catalog entry runs inside a turn; the line is sent as a
  chat message, as typed.
- `forward`: everything else, an unknown word included. The line is sent
  exactly as typed: `body.command` is `typed`, byte for byte.

The command body is `{command, thread_id, source: "cli", actor: "user",
surface: "cli", supports_forms: true}`; the chat body is `{message,
thread_id, client: "cli", supports_reclaim_offers: true}`.

## secrets.json

`{description, vectors}`; each vector is `{line, catalog, secret, why}`,
plus `python` and `deviation` where the Python client answers differently.
`secret` true means the line may carry a credential and must not enter the
input history (file or session memory). The rule is `registry.py`
`may_carry_secret`, reading the text as the server does
(`Nymeria/nymeria/core/command_text.py`). Vectors with catalog `none` are the
Rust client's alone: the Python client always holds a catalog.
`TYPED-SECRET-VALUE` stands for a typed credential.

## Recording

```
NYMERIA_CONFORMANCE_TOKEN=... python3 conformance/cli/commands/record.py \
    --api-url http://localhost:8000 --non-admin <a non-admin account id>
```

From the repository root, against a development backend only. The token is
read from the variable `--token-env` names, never from an argument. A run
creates a fresh thread `bugtest-nym-m3-commands-<random>`, renames it while
it runs and sets its title back to its id at the end, creates and deletes
the `/nymcorpusshow` alias, and never answers a confirm question. Everything
is scrubbed with `../tools/scrub.py`; the Python test also runs the corpus's
independent leak scan over every file here. `secrets.json` is written by
hand.

## gen_entities.py

`nym-core` decodes HTML references with Python's own table, so the reading
matches the server's:

```
python3 conformance/cli/commands/gen_entities.py > \
    nymeria-cli/crates/nym-core/src/command/entities.rs
```

The Python test fails when the committed file differs from what the script
writes.
