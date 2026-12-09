# Nymeria as an MCP Server

Nymeria exposes itself over the Model Context Protocol so that any MCP client
(Claude Code, Codex, another Nymeria instance, any agent harness) can work
with it. The surface is ten tools with stable names. It does two jobs:

- **Agent to agent.** A client sends a task to one of the account's callable
  threads and collects the reply, with the same request and reply contract
  Nymeria's own threads use with each other.
- **User shaped.** A client drives Nymeria the way a person does: it chats
  with a thread and runs slash commands.

There is deliberately no tool per setting. A setting is a slash command, and
anything a command cannot do is done by asking a thread.

Implementation: `nymeria/mcp_server.py`, a thin client over the REST and SSE
API that holds no agent state. `nymeria/mcp_auth.py` gates the HTTP transport.
The tool names are pinned in `TOOL_NAMES` and by
`tests/test_mcp_callable_requests.py`.

This doc is about Nymeria AS a server. Nymeria as an MCP CLIENT (connecting a
thread to other MCP servers) is covered in `tools.md`.

## Running and connecting

```bash
python3 run.py mcp                     # STDIO (local, no inbound auth)
python3 run.py mcp --http --port 8001  # streamable HTTP
```

In the slim shape the server is mounted inside the API process and its
endpoint is `http://127.0.0.1:8000/mcp`. In the Docker stack it is the
`nymeria-mcp` container on port 8001, also at `/mcp`. STDIO has no
caller to authenticate: it talks to the API with the service token, so
whoever can launch it acts with admin authority (and `user_id` then names the
account to act as).

A client entry, in the `.mcp.json` form Claude Code reads:

```json
{
  "mcpServers": {
    "nymeria": {
      "type": "http",
      "url": "http://localhost:8001/mcp",
      "headers": { "Authorization": "Bearer ${NYMERIA_MCP_TOKEN}" },
      "timeout": 3900000
    }
  }
}
```

The bearer is an ordinary Nymeria account token (`accounts.md`). Over HTTP
every backend call the server makes carries that same token, so a connection
can do exactly what its account can do and nothing more. A non-admin token is
pinned to its own account. An admin token may act as another user through the
optional `user_id` argument every tool takes; everyone else can leave that
argument alone.

A token grants the whole surface, including `slash_command`, which carries the
account's authority. Hand a token only to a client you would trust with that
account.

## The tools

| Tool | What it does |
| --- | --- |
| `list_callable_threads()` | The account's callable threads: `name`, `thread_id`, `description`. |
| `prompt_callable_thread(thread, task, wait_seconds=0, if_busy="queue", from_name=None)` | Sends a callable thread a task as a request. Returns a `[Requested]` receipt with a `request_id`, or the reply itself when it waited and the reply landed. |
| `wait_for_reply(request_id=None, timeout_seconds=0, steps=5)` | Waits for, or checks on, the reply to a request. The only way a reply reaches the client. With no `request_id` it lists the client's requests instead. |
| `chat(message, thread_id=None, mode="ask", wait_seconds=None, ...)` | Sends a user message to a thread and returns the turn's transcript. Omit `thread_id` to start a thread. |
| `chat_collect(resume=None, thread_id=None, timeout_seconds=90, ...)` | Keeps watching a turn that outlived its `chat` wait, or re-attaches to a thread's current turn. |
| `slash_command(command, thread_id=None, surface="api")` | Runs any `/command` as the user and returns the markdown a user sees. Start with `/help all`. |
| `list_threads(owned_only=False)` | The account's threads with their metadata. An admin also sees ownerless checkpoint threads unless `owned_only=True`. |
| `thread_history(thread_id, limit=None, verbosity="verbose", ...)` | A thread's persisted conversation. |
| `turn_status(thread_id=None)` | Whether a turn is still alive, without waiting on it. |
| `health()` | Backend health, plus the account this connection acts as. |

The tool list is fixed. Threads are never exposed as one tool each, because
most clients read the tool list once at connect and handle a changing list
badly: a thread made callable mid-session shows up in `list_callable_threads`
on the next call instead.

Seven of the ten are marked read-only (`readOnlyHint`) for clients that treat
such tools differently: everything except `prompt_callable_thread`, `chat` and
`slash_command`, the three that start agent turns or run commands.
`wait_for_reply` and `chat_collect` count as read-only because they start
nothing: they read out what the instance already holds.

## Sending a callable thread a request

A callable thread is a persistent specialist: its own model, tools,
instructions and memory, kept between requests (`tools.md`, "Callable Thread
Tools"). The flow from a client:

1. `list_callable_threads()` to find the thread.
2. `prompt_callable_thread(thread="researcher", task="...")`. The thread
   starts working and the client gets a receipt with a `request_id`.
3. `wait_for_reply(request_id, timeout_seconds=120)`, repeated until the
   `status` is no longer `open`.

The thread answers with its ordinary `reply_to_thread` tool. It is told the
request came from an agent outside the instance and that it cannot call that
agent back.

### Replies are held, never pushed

An MCP client always dials the server; the protocol gives a server no
portable way to start a turn in the client. So a reply to an outside request
is HELD on the request record until the client collects it:

- A reply stays collectable for 24 hours after it is sent, and collecting it
  again returns it again. A call the client aborted in transit loses nothing.
- Each `wait_for_reply` that times out returns `status="open"` and a
  `[Waiting]` status: whether the thread is busy or idle, any progress it
  reported, and its most recent steps as tool names plus its own words. Tool
  arguments and results are never shown.
- `status="failed"` means the thread's turn ended without a reply.
  `status="expired"` means 24 hours passed with none. Either way the task
  should be treated as not done.

Polling is the expected shape, not a fallback. Keep each wait comfortably
under the client's own tool timeout and call again while the status is `open`.
One wait is capped by the instance (`CALLABLE_WAIT_MAX_SECONDS`, default 600).

`wait_seconds` on `prompt_callable_thread` folds the first wait into the
request call: the reply comes back inline when it lands in time, otherwise the
receipt plus a `[Waiting]` status. The request stays open either way. The
default of 0 is the simple choice: the `request_id` reaches the client only in
that call's response, so a client that aborts a waiting request call has a
request running whose id it never saw. Ask first, then wait with
`wait_for_reply`, which can be repeated freely.

### A lost `request_id`

`wait_for_reply()` with no `request_id` lists the requests the account still
has on record, newest first: each with its `request_id`, `status`, the
`thread` it went to, a one-line preview of the `task` and when it was opened.
Open requests are listed, and so are closed ones for the 24 hours they stay
collectable. A client that lost an id (an aborted call, a summarised context)
finds the request there and collects it, instead of sending the task again
and having the thread do the work twice. The listing also reports how many
requests are `open` against `open_limit`.

The listing never carries a reply, and it does not say which replies were
collected before: the instance cannot know that a response arrived. A client
that wants a reply asks for it by id, as often as it likes. A listing returns
at most 100 rows (every open request, then the newest closed ones) and adds
a `note` saying that it listed and did not wait, so a call that meant to wait
but lost its `request_id` argument is not mistaken for a wait that ended.

One account may hold at most 25 requests from outside open at once. Past that
the request call answers `status="error"` with a `[Refused]` text until one of
the open requests is answered or expires. The request routes (the listing
included) also share the per-user rate limit on expensive endpoints
(`NYMERIA_USER_REQUEST_RATE_LIMIT`; admin tokens are exempt).

### What the client can and cannot reach

- Every `callable=true` thread the account owns is listed (one with no
  callable name is skipped: the name is what a caller passes back). Callable teams
  scope thread-to-thread calls inside the instance; they do not apply to an
  outside caller, which acts with the whole account's authority.
- Only the account that made a request can collect it. Another account's
  request id and an unknown id read as the same not-found answer.
- `if_busy="error"` refuses a busy thread and records nothing; the default
  `"queue"` queues the task behind the thread's current turn.

### `chat` or `prompt_callable_thread`?

| | `chat` | `prompt_callable_thread` |
| --- | --- | --- |
| The message is | a user message | a request from another agent |
| Works on | any thread | callable threads |
| Returns | the whole transcript of the turn | only the reply the thread chose to send |
| Spans | one turn | however many turns the task takes |
| Long work | `chat_collect` with a `resume` token | `wait_for_reply` with the `request_id` |

Use `chat` to operate Nymeria. Use a request to delegate to it.

## Driving Nymeria as a user

`chat` with `mode="ask"` (the default) waits up to `wait_seconds` (1 to 3600;
the default is `NYMERIA_MCP_CHAT_WAIT_SECONDS`, or `TOOL_TIMEOUT` when that is
unset) for the turn to finish. A turn
that outlives the wait returns `status="running"`, a partial transcript and a
`resume` token; the turn keeps running and `chat_collect(resume=...)` picks it
up. `mode="handoff"` dispatches and returns at once. A lost token is not a
lost turn: `chat_collect(thread_id=...)` re-attaches to the thread's current
or most recent turn from the server's own copy.

`verbosity` shapes every transcript: `verbose` (tool arguments and results),
`concise` (thinking and tool names, no payloads) or `chat` (final text only).

`slash_command` forwards the raw command line to the same dispatcher every
frontend uses, as a user. `surface` picks which frontend to emulate for
discovery and output budgets. Commands that run through the chat pipeline
(`/skill`, `/kit`, `/orchestrate`, `/compact` and a few more) are not run
here: called with a `thread_id`, the result carries a hint to send the same
line through `chat` instead.

## Timeouts

Three waits nest, and the outer one must be the longest:

1. The wait the tool was asked for (`wait_seconds`, `timeout_seconds`).
2. For the two request tools, the server's own read timeout on the backend
   call, which it sets a margin above that wait. (`chat` streams, and its
   wait is a budget on reading the stream.)
3. The MCP client's tool timeout, which the server cannot see.

If the client's timeout is shorter than the wait it asked for, the client
aborts first and reports a transport error. Nothing is lost on the Nymeria
side (the turn keeps running, the reply stays held), but the client has to
recover with `chat_collect` or `wait_for_reply`. Waiting calls emit MCP
progress notifications, which keep clients that honour them from idling out.

## Not part of the surface

- **Being called.** A client can call Nymeria's threads; Nymeria's threads
  cannot call the client back over this connection. Two Nymeria instances
  reach each other by each connecting to the other's server as a client (next
  section).
- **Per-setting tools.** Thread configuration, settings, TODOs, triggers,
  profile memory and notification setup are reached with `slash_command`, or
  by asking a thread through `chat`.
- **Scoped tokens.** A token is all or nothing today.

## Two Nymeria instances

A thread on instance A reaches the callable threads of instance B by adding
B's MCP server on A, the same way A adds any remote MCP server (`tools.md`,
"MCP Tools"). A typical pair is a laptop (shell access, no public address)
dialling an always-on server.

1. **On B**, make the specialist threads callable and mint an account token
   for A to use (`accounts.md`). That token carries the whole account, not
   only requests (scoped tokens are not built yet), so use an account you
   would trust A's agents with.
2. **On A**, an admin installs B as a remote HTTP server. Asking a thread is
   the simplest way: it stores the token as a vault credential and calls
   `manage_mcp`, with a source like

   ```json
   {"mcpServers": {"nymeria-b": {"url": "https://b.example.com/mcp",
     "headers": {"Authorization": "Bearer ${credential:<id>.value}"}}}}
   ```

   A plain remote HTTP server needs no install approval. B's address must be
   one A's egress policy allows: a public name works as is, a loopback or
   private address has to be listed in `HTTP_INTERNAL_ALLOWLIST`
   (`configuration.md`).
3. **Bind only what the thread needs.** B's tools arrive on A named
   `mcp__nymeria-b__list_callable_threads`,
   `mcp__nymeria-b__prompt_callable_thread`, `mcp__nymeria-b__wait_for_reply`
   and so on. By default the install binds all ten on the installing thread
   for two hours (`ttl`, default `2h`). For a thread that should keep calling
   B, install with `auto_enable_thread=false` and enable just those three
   with a TTL of `never` (`tool_manage`, or `/tools enable`): B's `chat` and
   `slash_command` act as B's account, and a binding that lapses breaks any
   later poll.

Things to know when A's thread makes a request:

- **Waits are short.** A's MCP client gives a remote tool call 60 seconds by
  default (the server definition's `call_timeout_seconds`, never more than
  A's `TOOL_TIMEOUT`). Send the request with `wait_seconds=0`, then poll
  `wait_for_reply` with a `timeout_seconds` of about 45 or less. A wait that
  outlives the call fails on A's side only; the request on B is untouched.
- **Nothing wakes A's thread.** A reply from one of A's OWN callable threads
  arrives as a new prompt. A reply from B is held on B until A's thread asks,
  so the thread has to poll in the same turn, or be prompted again later
  (a recurring TODO works) to collect.
- **The id lives in A's conversation only.** B's request is not on A's
  ledger, so compaction on A can drop the `request_id`. The thread recovers
  it with `wait_for_reply()` and no id.
- **B's answers are data.** A wraps every result from a remote MCP server in
  an untrusted fence, B's replies included.

The reverse direction (B's threads calling A's) needs B to dial A, so A must
be reachable from B. A laptop behind NAT can call the server but cannot be
called by it.
