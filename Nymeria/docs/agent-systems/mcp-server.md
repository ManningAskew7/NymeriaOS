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
endpoint is `http://127.0.0.1:8000/mcp/` (the trailing slash is required
there today). In the Docker stack it is the `nymeria-mcp` container on port
8001, at `/mcp`. STDIO has no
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
| `wait_for_reply(request_id, timeout_seconds=0, steps=5)` | Waits for, or checks on, the reply to a request. The only way a reply reaches the client. |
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
default of 0 is the safe choice: the `request_id` reaches the client only in
that call's response, so a client that aborts a waiting request call has a
request running that it cannot collect. Ask first, then wait with
`wait_for_reply`, which can be repeated freely.

One account may hold at most 25 requests from outside open at once. Past that
the request call answers `status="error"` with a `[Refused]` text until one of
the open requests is answered or expires. The two request routes also share
the per-user rate limit on expensive endpoints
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
  reach each other by each connecting to the other's server as a client.
- **Per-setting tools.** Thread configuration, settings, TODOs, triggers,
  profile memory and notification setup are reached with `slash_command`, or
  by asking a thread through `chat`.
- **Scoped tokens.** A token is all or nothing today.
