# Terminal client conformance corpus

Recorded `POST /chat` event streams and the state a terminal client must reach
after reading them. The corpus is language-neutral: plain JSON and JSONL files
that the Python CLI (`Nymeria/nymeria/triggers/cli/`) is tested against and that
any other terminal client reads the same way. That client is retired and
unmaintained (2026-12-26); its reducer stays the reference the expected files
are generated from, so it still learns a changed wire key. When two clients reduce
the same stream to the same projection, they agree on what the user saw.

The Python suite is `Nymeria/tests/test_cli_conformance.py` (replay, hygiene,
format) and `Nymeria/tests/test_cli_conformance_synthetic.py` (captures the
synthetic fixtures from server code).

## Layout

```
conformance/cli/
  README.md                this contract
  streams/<id>/            one scenario per directory, <id> == meta.json "id"
    meta.json              what was sent, where it came from
    stream.jsonl           the payloads, one per line, as the server sent them
    expected.json          the projection after every line, and at the end
    oneshot-json.jsonl     what `nymeria cli -m ... --format json` prints for the stream
    oneshot-plain.json     what plain `nymeria cli -m ...` writes: {stdout, stderr}
    history.json           optional: the thread's history after the turn
  tools/
    projection.py          the projection and its digest (Python reference)
    exporter.py            replays fixtures through the Python client
    record.py              records a live fixture
    scrub.py               the placeholder scheme
  commands/                command catalogs, typed lines and their exchanges, secret vectors (its README.md)
  forms/                   command results with forms and state hints, and panel sessions (its README.md)
  queues/                  steering scripts: messages typed during a turn, and what a client shows (Queue scripts below)
    <id>.json              one script, <id> == its "id"
    tools/build.py         writes every script (`--check` compares)
  attachments/             `@file` rules: types, caps and parse vectors (Attachments below)
  watch/<id>/              a turn this client did not start, opened mid-turn (Watch below)
    tools/build.py         scrubs recordings in, writes expected.json (`--check` compares)
```

Every file is UTF-8 with LF line endings and a trailing newline. JSON files
are written with sorted keys and two-space indent, so a regenerated file
diffs cleanly.

## stream.jsonl

One line per SSE payload, in arrival order:

```
{"delay_ms":211,"data":{"type": "turn_started", "turn_id": "00000000000000000000000000000001", "thread_id": "thread-1", "seq": 1}}
```

- `data` is the payload EXACTLY as the server wrote it after `data: `
  (Python `json.dumps` spacing, `\uXXXX` escapes and key order included),
  apart from scrubbed values. It is always the LAST key, so a reader takes
  the bytes from just after `"data":` to the line's final `}`. A reader must
  not re-serialize the payload: byte fidelity is the point. (In Rust,
  `serde_json::value::RawValue` keeps the bytes.)
- `delay_ms` is the gap in milliseconds since the previous line (since the
  request for the first line). It lives outside the payload so the payload
  stays byte-exact. Recorded fixtures carry it; synthetic ones omit it.
- No other keys. Comments, keepalive frames (`: keepalive`) and blank SSE
  lines are not stored: they carry no payload and the SSE grammar drops them.

To replay a line, serve it as the SSE frame `data: <payload bytes>\n\n`.

## history.json (optional)

The body of `GET /threads/<id>/history?include_internal=false`, the request a
client makes when it resumes a thread, read once the turn was over and
scrubbed with the same scrubber as the stream (so ids and times line up with
`stream.jsonl`). A fixture that carries one also pins, in `expected.json`,
what LOADING that history gives. Together the two halves say what a resumed
thread shows against what the live session showed.

Three things history does not give back, each pinned by a fixture:

- **A stopped turn's partial reply.** The server stores nothing of it: the
  history holds the user's message and no assistant message
  (`resume-stopped`). The live session showed the partial reply and a
  stopped notice.
- **The streamed tool duration.** A stored tool call carries a duration the
  server computed from its own start and end stamps, a few milliseconds off
  the `duration_ms` it streamed (`resume-thinking-tool`: 117 streamed, 119
  stored).
- **Everything outside the transcript.** The model name, context statistics
  and usage come from stream payloads; a loaded history leaves them empty
  and the turn `idle`. A client fills them from other requests.

Tool calls are identified differently in the two places: the stream uses a
UUID, the history the provider's own call id. The projection's `ref` (the
ordinal) hides that; do not match a live tool row to a stored one by id.

## oneshot-json.jsonl and oneshot-plain.json

What the Python client's one-shot mode (`nymeria cli -m`, the renderer in
`rendering/oneshot.py`, verbose as `run_oneshot` always sets it) writes when
the stream is the answer to its request. The exporter writes both, driving the
same live client path as the replay (turn protocol and re-attach recovery
included), so a cut stream ends the way a real run would.

- `oneshot-json.jsonl` is stdout of `--format json` exactly as printed: one
  object per line, Python `json.dumps` spacing, non-ASCII unescaped. A
  stream with nothing printable gives an empty file.
- `oneshot-plain.json` is `{"stderr": ..., "stdout": ...}` of the plain
  format: the reply text (progress notes as labelled paragraphs) on stdout;
  `[thinking]`, `> tool`, `< tool (status) preview`, `[dispatched]` and
  `Error:` lines on stderr.

A second client compares its own output for the same stream:

- JSON: every Python line must appear, in order and byte for byte, as the
  client's first lines. The Rust client then prints one more line when
  Python's last line is not a `done` object (deviation D49: a `done` is
  always last, `"status": "error"` after an error, `"cancelled"` after a
  stop); no other extra line is allowed.
- Plain: stdout and stderr equal byte for byte. A client that cleans what it
  writes (the Rust one does, deviation D53) differs only on text that
  cleaning changes, and no fixture holds any.

## meta.json

| Field | Meaning |
| --- | --- |
| `id` | Scenario id, equal to the directory name. |
| `description` | One sentence: what happens on the wire. |
| `source` | `recorded` (a live backend) or `synthetic` (captured from server code, see below). |
| `request` | `{method, path, body}`: the request as the Python client sent it, scrubbed. A replay starts its turn from `body.message` on thread `body.thread_id` as user `body.user_id` (default `default`). |
| `truncated` | `true` when the stream ends without a terminal payload (`done`, `error`, `turn_replay_gap`). The suite fails a fixture whose ending and flag disagree. |
| `backend` | `version` from `GET /health`; recorded fixtures add `checkout_commit`, the short commit the recorder ran from. |
| `recorded` | Recorded fixtures only: the recording date. |
| `code_path` | Synthetic fixtures only: the server code path that produced the payloads. |
| `derived_from` | Synthetic fixtures only, optional: the recorded fixture whose agent chunks were replayed into that code path. |
| `companion_of` | Optional: the fixture this one was recorded alongside (the second request of a concurrent pair). |
| `actions` | Optional: what the recorder did mid-stream, as `{after_line, method, path, fixture?}` where `after_line` counts the lines received by then. Informational only: the stream already holds the server's answer to the action, and a replay does not perform it. |

## expected.json

| Field | Meaning |
| --- | --- |
| `projection` | Version of the projection shape below. It changes only with the shape. |
| `start_digest` | Digest of the projection right after the client starts the turn, before any line. |
| `line_digests` | One digest per stream line: the projection after that line and everything before it has been reduced, before the next line arrives. |
| `final_digest` | Digest of `final`. |
| `final` | The projection when the client is done with the stream. |
| `history_final` | Only with a `history.json`: the projection of the state a client builds by loading that history and nothing else (the Python reference is `cli_state_from_history`). Compare its `transcript` and `artifacts`; the other fields are the idle defaults. |
| `history_digest` | Only with a `history.json`: digest of `history_final`. |

Events the client creates AFTER the body ends (the Python client's local
`done` for a dispatched stream that lacks one, re-attach recovery's
`turn_lost` for a truncated stream) are in `final` only. So for a stream that
ends on a terminal payload, the last line digest equals `final_digest`.

Compare `final` structurally first: a mismatch there names the field. The
digests then locate the first line where two clients diverge.

### Digests

`digest = sha256(canonical_bytes(projection))`, lowercase hex, first 16
characters. Canonical bytes are JSON with:

- object keys sorted by code point, at every depth;
- no whitespace (`,` and `:` separators);
- UTF-8 output, non-ASCII characters unescaped; only `"`, `\` and the
  control characters below U+0020 are escaped (`\b \f \n \r \t` short form,
  others `\u00xx` lowercase);
- integers as integers and floats as floats: a value that arrived as `0.0`
  stays `0.0`. Floats use the shortest round-trip digits in Python `repr`
  form: `4.8`, `1.0`, `1e-05`, `1e+16` (exponent form below 1e-4 and from
  1e16 up, two-digit minimum exponent with a sign). Most JSON libraries pick
  a different exponent spelling, so render floats yourself if you digest;
- no NaN or infinity (the projection never holds one).

## Replay contract

What a client harness does with one fixture, mirroring
`tools/exporter.py`:

1. Create the initial state for `request.body.thread_id`, then start a turn
   with `request.body.message` exactly as the client does when the user
   presses Enter (the user's message is echoed and an empty streaming
   assistant message opens). Project it: that is `start_digest`.
2. Answer `POST /chat` with the stream lines as SSE frames, through the
   client's real HTTP and SSE code. Answer `GET .../status` with
   `{"revision": 0, "processing": false, "turn": null}`: a fixture is a closed
   recording, so a client that re-attaches after a cut stream learns the
   turn is gone.
3. Run the client's real turn protocol and reducer over the events. Attribute
   each event to the line it came from, and project after the last event of
   each line.
4. Project the state once the client has finished with the stream: `final`.

Clock values do not matter: the projection holds no timestamps. The Python
exporter feeds each line's cumulative delay as its reduce time anyway.

## The projection

A deliberately small view of client state: what the transcript shows, how
the turn ended, and the state later behavior reads. Anything that is a
client implementation detail (internal ids, timestamps, caches, derived
copies) is left out, so a second client is not forced to mimic Python's
internals. The Python reference is `tools/projection.py`.

Server text is projected as the Python client holds it: raw. A client may
clean server text before it enters its state, as the Rust client does
(deviation D54: control sequences removed whole, every line break a line
feed, other controls and bidirectional controls removed), and then projects
the cleaned text. No fixture today contains a character that cleaning
changes, so both agree on every digest. D54 says how to compare a stream
that does: clean the Python side's display strings first (not `thread_id`,
`turn.queued_request_ids` or `dedupe_key`), and where that recipe stops
being exact.

### Top level

| Field | What it is | Left out, and why |
| --- | --- | --- |
| `thread_id` | Thread the state follows. | `user_id`: request input, not reduced. |
| `turn` | Turn lifecycle, table below. | Turn start time and last turn duration: wall clock. |
| `transcript` | Message list, in order, tables below. | Message ids and timestamps: client-generated. |
| `errors` | `[{code, text}]` per error notice, in order. `code` is the wire code (`""` when the wire had none). | `details`: for a local failure it holds the API URL and the client's own exception text, which no second client reproduces. Timestamps. |
| `diagnostics` | `[{source_type, message}]` per diagnostic notice. | Raw `payload` (wire echo); timestamps. |
| `context_stats` | Context statistics as received: a `context_usage` payload's fields merge in, a `done` payload's `context_stats` replaces them (not a dispatched `done`). `{}` until one arrives. | Nothing: wire data, passed through. |
| `model` | Active model name, `""` until a payload names one. | |
| `session_usage` | `{input, output, turns, per_model: {model: [input, output]}}`: token totals the client accumulates from recorded turns. | |
| `last_compaction` | `{summary, messages_removed, auto_resumed}` of the last `compacted`, else null. | Timestamp. |
| `context_attached` | The context-attached notice text, else null. | |
| `artifacts` | `[{path, name, mime_type, size_bytes}]` workspace artifacts announced in the turn. | Raw `payload` (wire echo). |

Left out of the top level entirely: the pending tool-call map and the
tool-call delta buffer (in-flight bookkeeping; their visible effect is the
tool steps), the current assistant message id, and the state's own update
time.

### `turn`

| Field | What it is |
| --- | --- |
| `status` | `idle`, `submitting`, `queued`, `streaming`, `cancelling`, `complete` or `error`. |
| `outcome` | How the last turn ended: `complete`, `cancelled`, `error`, or `""` while none has. |
| `tool_call_count` | The `done` payload's tool-call count, else null. |
| `queued` | True while this client's message waits behind another turn. |
| `queue` | `{message, holder, held_seconds}` while queued, else null. |
| `queued_request_ids` | Ids of this client's prompts the server accepted into the queue, in order. |
| `compacting` | The compaction progress message while a compaction runs, else null. |

### Transcript entries

User message:

| Field | What it is | Left out, and why |
| --- | --- | --- |
| `kind` | `user` | |
| `text` | The message text. | |
| `attachments` | Attachment count. | Attachment payloads: request input. |
| `context_summary` | The `context_attached` summary, set on the latest user message, `""` when none. | Status: always complete. |

Assistant message:

| Field | What it is | Left out, and why |
| --- | --- | --- |
| `kind` | `assistant` | |
| `status` | `pending`, `streaming`, `complete` or `error`. A stopped turn's message is `complete`; the stop shows in `turn.outcome` and a `turn_stopped` notice. | |
| `activity` | While `streaming` only: `{phase, reasoning_call}`, the spinner's phase and whether the current model call reasons. Null once the message settles. | On a settled message the activity is stale bookkeeping no client shows. |
| `steps` | Thinking, response and tool steps in display order, table below. | The message's flat `content`, `intermediate_content` and tool-call list: derived copies of `steps`. |
| `dispatch` | The `dispatched` payload's routing facts when the turn ran on another thread, else null. | |
| `tool_reload` | `{tools, ttl, ttl_seconds, source, skill_name, reason}` when tools were reloaded mid-turn, else null. | |

System notice:

| Field | What it is | Left out, and why |
| --- | --- | --- |
| `kind` | `system` | |
| `notice` | Notice kind, for example `turn_stopped`, `compaction_notice`. | |
| `text` | Notice text. | |
| `dedupe_key` | The wire `dedupe_key` of a notice that can arrive twice (shown once: a repeat is dropped), else null. | Generated ids of notices without one. |
| `details` | For `compaction_notice`: `{summary, messages_removed, auto_resumed}`. Otherwise the notice's wire details. | |

On `compacted` the transcript is RESET to the compaction notice (plus a fresh
streaming assistant message when `auto_resumed`). A client that keeps the
earlier output in terminal scrollback still projects the reset list: the
projection is client state, not screen content.

### Steps

| Kind | Fields | Left out, and why |
| --- | --- | --- |
| `thinking` | `text`: the accumulated reasoning text. | Start and update times. |
| `response` | `text`: accumulated reply text; `update`: true for a progress-update note rather than the reply. | Start and update times. |
| `tool` | `ref`, `name`, `status` (`pending`, `running`, `success`, `error`, `cancelled`), `args`, `result`, `duration_ms` (the server-reported duration, null if none), `artifacts` (paths). | The wire call id: replaced by `ref`, the call's ordinal by first appearance in the transcript (from 1), which proves results matched the right call without pinning an id format. Start, update and end times. |

## Placeholder scheme

Recordings are scrubbed before they are written (`tools/scrub.py`). The
scrubber edits payload TEXT, so every unreplaced byte is what the server sent.
One recording shares one scrubber: the same real value always maps to the same
placeholder, numbered in first-seen order, so ids still match across events.

| Category | Real value | Placeholder |
| --- | --- | --- |
| thread | a known thread id, or any value of a `*thread_id` key | `thread-N` |
| uuid | 8-4-4-4-12 hex (tool call ids) | `00000000-0000-0000-0000-NNNNNNNNNNNN` |
| hex32 | 32 hex digits (turn, prompt and batch ids) | 24 zeros then 8 digits |
| call | a provider's tool-call id (`toolu_...`, `call_...`; found in history, where the stream has a UUID) | `call-N` |
| user | value of a `user_id`, `owner` or `resolved_by` key | `user-N` |
| email | an email address | `user-N@example.invalid` |
| path | an absolute path under `/home`, `/opt`, `/root` | `/scrubbed/path-N` |
| secret | a bearer header or an API-key shaped string | `redacted-N` |
| literal | text the recorder was told to scrub (`--scrub-literal`) | `scrubbed-N` |
| time | an ISO-8601 timestamp, or an epoch number under a `*_at` key | rebased: the first one in the stream becomes 2000-01-01T00:00:00 UTC; gaps, precision and offset format are kept |
| zone | an IANA zone name (`Area/City`) | `Etc/UTC` |

Kept real on purpose: durations, token counts, sequence numbers, model names
and the backend version. The client reads them, and none identifies anyone.

`test_fixture_carries_no_real_identifiers` scans every fixture file with its
own patterns (not the scrubber's): no bearer tokens, API-key shapes, host
paths, non-placeholder emails, UUIDs, 32-hex ids, provider call ids, zone
names or un-rebased timestamps.

## Recording a fixture

`tools/record.py` sends the request through the Python client's own
`APIAgentClient`, tees the raw SSE lines with their arrival gaps, scrubs them,
and writes all three files (expected.json via the exporter). From the
repository root:

```bash
NYMERIA_CONFORMANCE_TOKEN=... python3 conformance/cli/tools/record.py \
    --api-url http://localhost:8000 --scenario tool-call \
    --description "One bash tool call and its result, then a short reply." \
    --prompt "Use the bash tool to run exactly \`echo conformance\`, then reply with exactly this sentence and nothing else: The command printed conformance." \
    --scrub-literal "<the account owner's name>"
```

- The token is read only from the variable named by `--token-env` (default
  `NYMERIA_CONFORMANCE_TOKEN`); it is never an argument and never written.
- Each run creates a fresh thread `<prefix>-<scenario>-<random>` (prefix
  `bugtest-conformance` by default) and never touches an existing one.
- `--with-history` also writes `history.json`: the thread history, read
  until two reads a second apart agree. A history cannot be added to an
  existing fixture afterwards (the placeholder numbering belongs to the
  recording), so record a new scenario instead.
- `--stop-on TYPE[:N]` stops the turn once N payloads of TYPE arrived;
  `--queue-on TYPE[:N] --queue-prompt ... --queue-fixture <id>` sends a second
  message into the running turn and writes its stream as a companion fixture;
  `--dispatch-target` creates a second thread for `{target}` in the prompt;
  `--truncated` marks a deliberately cut stream; `--force` overwrites.
- Pin the model's wording ("reply with exactly ...") so the fixture says
  nothing about the account, and keep prompts cheap and read-only.
- Read the written stream before committing it. Model text (thinking above
  all) can mention a name or place the patterns cannot know about: re-record
  with `--scrub-literal`.

### Synthetic fixtures

A scenario a live backend cannot produce on demand (a provider failure, a
crashed turn, a replay gap, a compaction) is captured from the real server
code with a fake model: `test_cli_conformance_synthetic.py` drives the real
`/chat` route and turn runner, replays agent chunks from a recorded fixture
(`derived_from`), and lets the real producer (for example the stream
exception classifier) write the frame under test. Such a fixture has
`source: synthetic` and names its `code_path`. Never hand-write payloads.

## Queue scripts

A stream fixture is one request. Steering (a message typed while a turn runs)
is several requests racing: the turn on screen, each message sent into it, a
stop, a withdrawal, each answered on its own connection. A queue script is
one such race written as inputs, with what a client must show after each.
Both clients' readers play every script: the Python suite
`Nymeria/tests/test_cli_queue_scripts.py` drives the real REPL and its
`SteeringQueue` against a client whose streams and answers the script
advances by hand; `nymeria-cli/crates/nym-core/tests/queue_scripts.rs`
drives the Rust steering machine (`nym-core` `steering/`). Behavior ids
(`Q1` to `Q9`, `S1` to `S6`) name the steering and stop behaviors the
table below lists.

A script is `{id, description, behaviors, steps}`; the thread is
`thread-1`. Each step is one input:

| `do` | Fields | Input |
| --- | --- | --- |
| `submit` | `text`, `typed`, `attachments` | The user submits `text` (`typed`: the line as typed, `@file` tokens kept; `attachments`: it carries a file). |
| `stream` | `of`, `events`, `end` | The server writes `events` (wire payloads) on the stream of the request whose message is `of`; `end` closes that stream. |
| `stop` | | Ctrl+C or Escape. |
| `stop_answer` | `status`, `restored` or `fails` | The oldest unanswered stop is answered (`restored`: `[{prompt_id, text}]`), or cannot be asked. |
| `withdraw_answer` | `prompt_id`, `answer` | The withdrawal of that prompt is answered `withdrawn`, `not_queued` or `fails`. |
| `recall` | | Down with messages queued: take them back. |
| `switch` | `thread` | The session switches to another thread. |

A step's `expect` says what the client did during that step. Four lists are
always checked, empty when absent: `requests` (in order: `{"turn": text}`
starts a turn, `{"steer": text}` sends into the running one,
`{"withdraw": {prompt_id, thread}}`, `{"stop": thread}`), `returned` (each
hand-back to the composer, a list of texts), `notices` (`[level, text]`; the
Python client's `Queued message (N)` count notice is left out, the panel
says it) and `rendered` (queued messages shown as turns of their own).
`panel` (the queued panel's texts, in order) and `busy` are checked when
present. Across the whole script, no text comes back twice, and none comes
back that the turn on screen showed picked up.

Where the clients differ on purpose, `rust` holds the Rust client's values
for the keys it names and `deviation` names the file in
`nymeria-cli/parity/deviations/`; a whole script for one client only says
so with `client` and `deviation`. Where the Python client breaks a rule,
`python` holds what it does and `defect` says what is wrong; its script is
excused from the whole-script rules. The Python suite checks every
override still differs from the shared value, so a fix fails it until the
override goes.

Payloads follow the recorded `queued-absorbed`, `queued-absorbed-queuer`,
`stop-mid-turn` and `dispatched` fixtures and the queue's server code
(`Nymeria/nymeria/core/pending_prompt_queue.py`, whose `restored` and
`withdrawn` texts the Python suite checks). Edit `tools/build.py`, never a
script, then:

```bash
python3 conformance/cli/queues/tools/build.py            # rewrite every script
python3 conformance/cli/queues/tools/build.py --check    # exit 1 on a difference
```

| Behavior | Scripts |
| --- | --- |
| Q1 to Q3: sent, absorbed, one at a time | `absorbed-at-a-boundary`, `picked-up-before-the-receipt`, `two-quick-messages`, `typed-before-the-turn-holds-the-thread`, `thread-switch-with-messages-outstanding` (`rust`, D106) |
| Q4: what waits here | `attachment-holds-the-line`, `mention-waits`, `failed-turn-with-messages-waiting` (`rust`, D72) |
| Q5: a message becomes its own turn | `message-becomes-its-own-turn`, `recall-across-a-rendered-turn` (`python`) |
| Q6: stranded at the turn's end | `stranded-withdrawn`, `stranded-withdrawn-stream-first`, `stranded-not-queued`, `stranded-unreachable`, `observer-lost-then-turn-ends` |
| Q7: a message's stream drops | `observer-lost-after-receipt`, `observer-lost-without-receipt`, `observer-lost-during-a-recall` (`python`) |
| Q8: picked up out of sight | `picked-up-out-of-sight` |
| S1: stop in every order | `stop-answer-first`, `stop-restore-first`, `stop-before-the-receipt`, `stop-without-a-receipt`, `other-clients-prompts-in-the-stop`, `stop-answer-before-a-lost-receipt` (`python`), `lost-receipt-before-the-stop-answer` (`python`), `typed-after-the-stop-answered` (`rust`, D72), `stop-before-the-turn-took-the-thread` (`rust`, D74) |
| S2: a late turn after a stop | `late-turn-after-stop`, `late-turn-that-ran`, `typed-while-a-late-turn-shows` (`python`) |
| S3, S4: Down | `recall-partial-failure`, `recall-racing-a-stop` |
| S5: Ctrl+C on a request only queued | `queued-only-request-withdrawn` (Rust only, D107) |

## Watch (`watch/`)

A turn the client did not start (another device's message, a scheduled
task) recorded by a second client on a dev stack, and what a client shows
when it opens the thread while that turn runs (plan-m5 W3). Both readers
reduce the same events: `Nymeria/tests/test_cli_watch_fixtures.py` through
the Python reducer (the Python client does not attach, but after its two
frames the attach stream is a chat stream), and
`nymeria-cli/crates/nym-core/tests/watch_fixtures.rs` through the Rust watch
machine (`nym-core` `watch/`), `turn::Rejoin::watch` and the reducer; the
Rust test also feeds the recorded feed to a machine watching the thread and
checks the turn is attached once, behind the right stand-in. The thread is
`thread-1`, the user `user-1`.

```
watch/<id>/
  meta.json      {id, description, thread_id, user_id, source}
  status.json    GET /threads/{id}/status while the turn ran: turn.state "live"
  history.json   GET /threads/{id}/history?include_hidden_anchors=true, recorded AFTER the turn
  feed.jsonl     the account feed's events for the thread, as stream lines
  attach.jsonl   GET /threads/{id}/turn/stream?from_seq=0&turn_id=..., as stream lines (no delays)
  expected.json  what a client opening the thread mid-turn shows
```

Stream lines are `streams/` lines: the payload bytes last, `delay_ms` the
gap since the previous line (feed only). The history holds the turn's own
reply, so the cut matters: a client that drew the whole history and then
the stream would show the reply twice.

`expected.json`:

| Key | Meaning |
| --- | --- |
| `trim_at` | The turn's anchor, `status.turn.user_message_id`. The history is drawn up to and including the entry holding it (a user entry's `message_id`, or one of a queued batch's inputs); an entry's `id` is positional (a hidden stub shifts it) and never an anchor. |
| `stand_in` | `null`, or the `task_started` drawn before the stream for a turn held for a task (`holder_kind` `autonomous`): its `prompt` is `source_label`. A user's turn needs none: the cut history ends at its message. |
| `start`, `start_digest` | The projection after the cut history (hidden stubs, `"hidden": true`, are never drawn) and the stand-in. |
| `line_digests` | The digest after each attach line. `turn_attach` and `turn_started` are the stream's frames, not events: the digest does not move. |
| `final`, `final_digest` | The projection after the last line. |
| `projection_version` | As for `streams/`. |

Recordings come from a capture script's layout (`feed.jsonl`,
`status.jsonl`, `attach-1.sse`, `history-anchors.json` per scenario); the
build scrubs each scenario with one `Scrubber` (status first, so the turn's
ids are numbered 1), the recording thread's name as a literal. Never edit a
fixture by hand:

```bash
python3 conformance/cli/watch/tools/build.py --import <capture dir>   # scrub a recording in
python3 conformance/cli/watch/tools/build.py                          # rewrite every expected.json
python3 conformance/cli/watch/tools/build.py --check                  # exit 1 on a difference
```

| Id | Turn | Anchor | Feed |
| --- | --- | --- | --- |
| `other-device-turn` | a message from another client (`holder_kind` `user`) | the message, in the default history | `message_added` only: an interactive turn's output is not mirrored |
| `scheduled-task` | a TODO firing (`autonomous`) | a hidden wakeup, a stub only with `include_hidden_anchors=true` | `task_started` (no `source`, no turn id), mirrored events with `task_id` and buffer `seq` (not `turn_started`, `llm_call_started` or `done`), then `task_completed` |

## Regenerating expectations

- Recorded fixtures, after a deliberate client or projection change:

  ```bash
  python3 conformance/cli/tools/exporter.py            # check, exit 1 on a difference
  python3 conformance/cli/tools/exporter.py --write    # rewrite every expected.json and one-shot file
  python3 conformance/cli/tools/exporter.py --write tool-call stop-mid-turn
  ```

  `record.py` and the synthetic capture below write `expected.json` and the
  one-shot files themselves.

- Synthetic fixtures (rewrites their meta, stream and expected), from
  `Nymeria/`:

  ```bash
  NYMERIA_CONFORMANCE_WRITE=1 python3 -m pytest tests/test_cli_conformance_synthetic.py
  ```

Review the diff before committing: a regenerated expectation is a claim that
the new behavior is right. stream.jsonl is never edited by hand.

## Rules

- A change to the wire contract (a new event type, a new field a client
  reads, a changed order or ending) lands in the same commit as a new or
  updated fixture that exercises it.
- A change to the projection's shape bumps `PROJECTION_VERSION` in
  `tools/projection.py`, updates this README, and regenerates every
  expected.json in the same commit.
- A client behavior change that moves an expectation regenerates it in the
  same commit and says why in the message.

## Fixtures

| Id | Source | Lines | Scenario |
| --- | --- | --- | --- |
| `plain-reply` | recorded | 6 | One-sentence reply, no tools. |
| `thinking-reply` | recorded | 15 | Thinking chunks, then a short reply. |
| `thinking-late-summary` | recorded | 26 | Claude 5.6: a `thinking` payload with empty content, the whole summary seconds later, then a tool call and a reply. |
| `markdown-reply` | recorded | 12 | Heading, list, table and code block over several chunks. |
| `tool-call` | recorded | 10 | One bash call and its result between two model calls. |
| `parallel-tools` | recorded | 12 | Two calls in one step, results arriving out of call order. |
| `stop-mid-turn` | recorded | 54 | Stop mid-reply: `error` code `cancelled`, then `done`. |
| `queued-absorbed` | recorded | 27 | Holder absorbs a mid-turn message (`turn_halted`, `prompt_injected`). |
| `queued-absorbed-queuer` | recorded | 23 | That message's own stream: `prompt_queued`, mirrored holder output, `prompt_absorbed`. |
| `command-ack` | recorded | 2 | A chat-stream command answered without a turn. |
| `dispatched` | recorded | 7 | `@thread` dispatch: `dispatched` leads, then the target's turn. |
| `error-mid-turn` | synthetic | 9 | Provider 529 after a tool step: `error` then `done`. |
| `turn-crash` | synthetic | 4 | Exception after the first chunk: runner `error`, no `done`. |
| `replay-gap` | synthetic | 1 | `turn_replay_gap` alone. |
| `compaction-auto-resume` | synthetic | 12 | `compacting`, `compacted` with auto-resume, resumed reply, `done`. |
| `resume-plain-reply` | recorded | 6 | One-sentence reply, with `history.json`: resumes to what the live turn showed. |
| `resume-thinking-tool` | recorded | 26 | Thinking, one bash call, a markdown list, with `history.json`: the stored tool duration differs. |
| `resume-stopped` | recorded | 71 | Stop mid-reply, with `history.json`: the history holds only the user's message. |

Not yet covered: provider fallback, a refused turn rewound
(`turn_rewound`), thinking progress updates, a queued prompt promoted to its
own turn, autonomous and background turns, hook approvals, and the
re-attach stream (`GET /threads/{id}/turn/stream`). The queuer fixture is
reduced as a plain chat stream from a fresh state.

## Attachments (`attachments/`)

The `@file` rules every terminal client follows: which files may be sent and
why one is refused, and how a typed message's `@` tokens become files, text
and errors. Not a stream contract: client inputs and the Python client's
answers. Tests: `Nymeria/tests/test_cli_attachment_fixtures.py` (holds every
file to `triggers/attachment_helpers.py` and `triggers/cli/input.py`
`parse_composer_submission`, on real files in a temporary directory) and
`nymeria-cli/crates/nym-core/tests/attach_fixtures.rs` (the Rust rules,
`nym-core` `attach.rs`). Same file format as the rest of the corpus.

```
attachments/
  types.json   the lists, the extension table, the caps, and per-file decisions
  parse.json   typed messages with what exists on disk, and what is sent
```

`types.json`: `image_types`, `document_types` (sorted), `extension_types`
(lower-case extension with its dot, to its type), `generic_types` (declared
types that defer to the extension), `max_image_bytes`, `max_document_bytes`,
and `supported` (the end of the unsupported-type refusal). Then
`check_vectors`, each `{declared, file_name, size, expected}`: `build_attachment`
on `size` bytes, where `expected` is `{file_type, mime_type}` or `{error}`;
and `unreadable_vectors`, `{file_name, reason, expected}` with the file under
`{cwd}`, the reason being the read error's text.

`parse.json` `vectors`, each:

| Field | Meaning |
| --- | --- |
| `id`, `description` | A name and one sentence. |
| `text` | The composer's text as submitted. |
| `files` | What exists, by path: under the working directory, or under the home directory for `~/...`; a size in bytes for a file, `"dir"` for a directory. Nothing else exists. |
| `expected.message` | The message sent (with errors, nothing is sent; the text is still Python's). |
| `expected.attachments` | `{file_name, file_type, mime_type, size}` per file sent, in order. |
| `expected.errors` | Every problem in token order, `{cwd}` and `{home}` standing for the two directories; the first is the one shown. |

Where the Rust client differs on purpose, `expected` carries `"rust": {...}`
and `"deviation": "Dnn"` (as in `forms/`): each key under `rust` replaces
that key for the Rust client. Two keys are the Rust client's alone: `kept`
(the `@` words it leaves in the text, as typed; empty unless given) and
`notice` (what it says once the message is sent; none unless given). The Python test fails an override equal to Python's value or one
naming no file in `nymeria-cli/parity/deviations/`.

Pick extensions no MIME database names for unsupported-type vectors (the
Python client asks the machine's database first: on the reference host
`.xyz` is `chemical/x-xyz`), and keep big sizes to the vectors that need
them: the Python test writes sparse files and reads them whole.
