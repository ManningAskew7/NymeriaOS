# Compaction, Checkpointer, and Thread History

How Nymeria's conversation state is persisted, compacted, and displayed  -  and what to check when a thread behaves oddly.

---

## Big picture

A thread's conversation lives in three places:

1. **LangGraph state (`messages` channel)**  -  the live list the LLM sees on each turn. This is what `/compact` trims.
2. **LangGraph checkpoint history**  -  every state transition writes a new row to `checkpoints` (plus, on Postgres, new blobs in `checkpoint_blobs`; the SQLite saver keeps channel values inline in the row). These accumulate *forever* unless explicitly pruned.
3. **Display filter**  -  `get_conversation_history()` in `core/agent.py` transforms the raw message list into what the frontend actually renders (hides internal messages, consolidates tool calls into turns).

`/compact` only operates on (1). Until recently, (2) accumulated forever  -  and (3) has a few sharp edges around internal message types.

---

## Compaction flow

Triggered by `/compact`, `POST /threads/{id}/compact`, or automatically when token usage crosses the configured trigger. Auto-compaction fires at three points: **pre-flight** (before a new user turn), **sub-turn** (mid-loop, after a tool batch, see "Sub-turn trigger" below), and as a last resort on a context-overflow exception. A fourth, opt-in point runs on large **idle** threads (see "Idle compaction" below). The trigger has two modes (`COMPACT_THRESHOLD_MODE`):

- **`tokens`** (default): fires when input tokens reach the absolute count `COMPACT_THRESHOLD_TOKENS` (1,000–2,000,000, default 200,000), clamped at runtime to the model's USABLE window so an oversized setting never disables compaction and never lands where the reply cannot fit: the context window minus an output reserve, which is the output cap the request will carry: per-thread `max_tokens`, else `LLM_MAX_TOKENS`, else the model's discovered output ceiling (the one the provider factory sends anyway; on Anthropic an unset cap is discovered, not omitted), else 20% of the window (so an oversized setting degrades to the 80% that percentage mode defaults to); the reserve never takes more than half the window. A clamped setting logs one warning per (setting, window) pair naming the effective trigger. Absolute counts stay put when you switch models with different context windows, which is why this is the default.
- **`percentage`**: fires when input tokens reach `COMPACT_THRESHOLD * context_limit`. `COMPACT_THRESHOLD` accepts `0.05` through `0.95` (default 0.8).

The check uses **real provider-reported input tokens**, not character estimates (with two bounded exceptions: after a `/prune` the measured figure minus the estimated tokens the prune removed, and after a compaction the retained tail's estimate, each until the next turn measures again). `core/token_tracker.py` records `last_input_tokens` from each AIMessage via `core/token_usage.py::extract_from_message`, which reads LangChain's `usage_metadata` (`input_tokens` / `prompt_tokens`) and falls back to the Anthropic-native `response_metadata.usage` block. `should_auto_compact_now` compares that value directly against the trigger. The `estimate_tokens()` helper in `agent_compaction.py` is only used by the context-overflow rewind fallback to size the prefix trim  -  never for the primary compaction trigger.

Per-thread `ThreadLLMConfig` may override `compact_threshold_mode`, `compact_threshold`, or `compact_threshold_tokens` independently  -  `None` on any field inherits the global setting. The six `idle_compact_*` fields override the same way.

Nymeria resolves bare OpenAI model IDs from CLIProxy (for example `gpt-5.5`) against provider-qualified metadata (`openai/gpt-5.5`) before falling back to static limits.

Compaction is a **retained-turn rebuild** (`_run_compact_turn_and_prune` / `_run_compact_turn_and_prune_sync`): it runs the real compaction turn, then discards that turn's messages and rebuilds the thread to a small resume tail. The agent's memory writes (side effects on the profile/notepad files) and its summary text are what survive; the read-back is injected deterministically by the framework, so it never depends on the agent choosing to call `memory_read`.

```
1. compact_now()  (or _do_auto_compact() / _do_compact_sync())
2.   _flush_memories_before_trim()  -  full pre-compact message list is indexed into
                                    the per-user RAG store (sqlite-vec + FTS5 at
                                    data/users/{uid}/memory.db). Defensive backup
                                    of the per-turn indexer. QUEUED on the
                                    embedding worker, never awaited: compaction
                                    goes straight on to step 3.
3.   _generate_summary()           -  runs the real compaction turn: the agent
                                    persists durable facts -> global memory and
                                    working state (+ key file paths) -> the thread
                                    notepad, then emits the structured summary.
                                    Capped at 15 minutes; a timeout or an empty
                                    summary aborts WITHOUT pruning (the injected
                                    prompt + partial turn delta is removed).
4.   build_resume_compaction_tail() -  reads the POST-edit memory and builds the
                                    retained tail (agent_memory_seed.py):
                                      [0] HumanMessage internal_type='memory_seed_marker'
                                          -> "[Session resume] ... <summary> ..."
                                             (summary inline; also stamped into
                                             additional_kwargs for the UI notice)
                                      [1] AIMessage tool_calls=[memory_read global, thread]
                                      [2] ToolMessage  (authentic global memory)
                                      [3] ToolMessage  (authentic thread notepad)
                                    Teamed threads add a third memory_read
                                    (scope="team") call + ToolMessage: the
                                    shared team registry with its identity
                                    header. No trailing assistant message.
5.   aupdate_state(RemoveMessage(all) + tail)  -  the whole pre-rebuild state is
                                    removed and replaced by the 4-message tail.
6.   prune_checkpoints_before()    -  raw SQL DELETEs all pre-compact rows.
7.   reset_after_compact(retained_tail_tokens)  -  token tracking reseeded to the
                                    retained tail size, not 0.
```

There is no pending-summary stash and no restart-recovery step: the carried context is the retained tail itself, persisted in the checkpoint, so it survives process restarts natively.

**Resume ("hit play"):** because the tail ends on the `memory_read` ToolMessages (no trailing assistant message), re-invoking the graph with `{"messages": []}` re-enters the agent node and continues the task from the reloaded memory. The resume opener (a HumanMessage) is the turn boundary, so `max_iterations` resets cleanly across the seam. This resume is used by the sub-turn trigger and overflow recovery (mid-task). It is **not** used after a normal post-turn auto-compact: the turn already ended (the agent produced a final response = done), so the next user/autonomous turn simply continues from the retained tail. Manual `/compact` likewise does not re-drive.

The `memory_seed_marker` opener is projected by `/history` as a visible `system` message with `kind="compaction_notice"` so desktop/mobile can show "Context compacted" with a collapsible summary. (Legacy threads compacted before this redesign may still carry a single `compaction_marker` HumanMessage; the history projection handles both.)

The pre-compact RAG flush (step 2) is queued on the dedicated embedding worker with its own copy of the message list, and compaction does not wait for it. Every compaction path runs under the thread's turn lock, and that worker is one thread shared by every thread on the instance, so waiting tied the lock to other threads' index jobs (measured 2026-11-23: a 1 ms flush waited 6 minutes, and prompts arriving for the thread failed with "Thread is busy"). The flush therefore lands some time AFTER the in-context messages are cleared. `rag_search` covers the gap: it waits for the searched thread's queued pre-compact flushes before searching, and answers `[Indexing Pending]` instead of results when they have not landed within its budget (`tools.md` → `rag_search`). Thread deletion cancels a still-queued flush. Two flushes are still awaited under the thread lock: the clear-history flush (user-initiated and rare), and the legacy `sliding_window` trim, which runs whole on the embedding worker and so keeps the backlog hazard described here. The cost of not waiting is durability: the checkpoint is now pruned BEFORE the flush lands, so a process killed in between (Docker's default 10 s stop grace cuts a long backlog short) loses whatever the per-turn indexer had not already indexed. The flush is a backup of that indexer, not the only writer. Turn-end indexing runs in the background after the thread lock is released; slow embedding no longer extends the streamed answer. Tool results from each turn are embedded in one batch. See `tools.md` → `rag_search` for the full list of indexing hooks.

The summary prompt requires these exact sections:

- `## Active Goal`
- `## Progress`
- `## Pending Work` (records what the agent was mid-task on + the exact next step)
- `## Key Context`
- `## Files & Resources` (exact paths to re-read after compaction)
- `## RAG Search Queries`

The `RAG Search Queries` section should contain 3-5 quoted search strings that target important decisions, findings, file paths, and task state from the compacted thread. These are hints for the next agent turn to retrieve the full preserved conversation from RAG when the summary alone is not enough.

The prompt also frames the summary as an internal handoff, not a reply: the output is notes to the agent's future self, typically never shown to the user, and the model is explicitly told not to answer, greet, or address the user or respond to a still-pending question (open questions belong under `## Pending Work` for the resumed session to answer). Without this directive, a compaction firing while a user question was still open (common on the sub-turn path) tended to produce an answer to the user instead of the handoff, and that answer was then lost with the discarded compaction turn.

### Manual compaction on a busy thread, and failure reasons

No manual entry ever runs a summary against a live turn. `POST /threads/{id}/compact` and the `/thread compact` slash command refuse a thread that is mid-turn with one sentence, `Cannot compact while the thread is processing` (HTTP 409 on the route, an error result on the command surface), before any summary call is made: both promise a finished compaction in their reply. The chat endpoint's `/compact` message (the door the desktop, mobile and terminal clients use) hands the request to the running turn instead and answers `Compaction scheduled...`: the turn compacts at its next tool-batch boundary and continues, or right after its reply when no boundary comes first (see "Compaction the turn asks for" below). Before these guards a manual compaction ran its summary invoke concurrently with the live turn and reported the summarizer's failure. The guards live at those entries and never inside `compact_now`: sub-turn auto-compaction legitimately runs under the held lock.

A compaction that produced no summary reports which of three things happened, as `failure` plus a human `reason` in the result: `timeout` (the summary call outlived `COMPACTION_TIMEOUT_SECONDS`), `error` (the invoke raised; the reason names the exception) or `empty` (the summarizer returned no summary text). The command surface renders it as `Compaction failed: <reason>`; a too-short thread is a decline (`declined: true`), rendered as `Skipped: ...`.

### Compaction the turn asks for

A turn can ask for its own compaction, through two doors that share one
mechanism (`CompactionManager.request_turn_compaction`, which records a
`TurnCompactRequest` for the thread):

- **The agent's `/compact`**, sent through the `slash_command` tool by an agent
  with full command access (`tools.md`, "Agent command access"). `/compact
  --resume [focus]` asks for compaction at the end of the current tool batch,
  after which the turn continues from the summary; `/compact [focus]` asks for
  it after the turn's reply. The worked case: the agent finishes a task, reads
  `/context`, and sends `/compact --resume next: <what it does next>` before
  starting the next one.
- **A user's `/compact` typed while a turn is running**, on the chat endpoint.
  It is recorded as a `--resume` request with the user's focus text.

Nothing is summarized where the request is made, because a turn cannot
summarize the conversation it is still extending. The request is carried out
at the next safe point:

- `route_after_tools` halts the graph after the current tool batch when a
  `--resume` request is pending (`should_halt_for_subturn_compaction`), the same
  halt the size trigger raises, and the sub-turn loop compacts and re-drives
  `{"messages": []}`. The halt ignores the context size and the
  `CONTEXT_MANAGEMENT` mode (the request is explicit), and shares the
  three-per-turn cap with the size trigger: a fourth `--resume` request in one
  turn is refused, naming the cap.
- A request without `--resume`, and a `--resume` request whose boundary never
  came because the model answered instead, run once the reply is written: in
  the post-turn step of `astream()` and its sync twin in `chat()`, both placed
  after the LAST loop that can call the model again (queued prompts, a DONE
  continuation, the turn-end reminder), so a request one of those drives
  files is not lost. The next turn starts from the summary.
- A request needs a live turn to carry it out. A thread can be busy with no
  turn on it (a prune, a clear, a delete, an idle compaction and a completion
  delivery all hold the thread), so the request door asks the agent's set of
  live turns, not the thread lock, and refuses otherwise: a request nobody
  services would compact the NEXT turn at its first tool batch, unasked. A
  user's `/compact` in that state gets the plain "thread is processing" reply.
- Two requests before either has run are merged: `--resume` if either asked
  for it, the newer focus unless it has none.

The focus text reaches the summary through the same `priority` chokepoint as a
manual `/compact <focus>`. A size-triggered compaction is still called with no
focus at all, so its prompt stays byte-identical; a pending request's focus is
used by whichever compaction runs first, since any compaction satisfies it.

Failure handling differs from the size trigger on purpose. A thread with too
few messages is refused when the agent asks (`Not enough messages to compact`,
nothing scheduled). If a `--resume` compaction then declines or fails anyway,
the turn is NOT ended there: it halted only because it asked to and it is
mid-task, so the loop re-drives it with an internal note (`[System: the
compaction you requested did not run (...)]`, `internal_type` =
`compaction_skipped`) instead of leaving the agent to believe its context
shrank. A failed size-triggered compaction still ends the loop, because
re-driving would cross the threshold again.

### Steering the summary (`/compact <focus instruction>`)

A manual `/compact` may carry an optional free-text focus instruction, for example `/compact keep the exact auth-flow decisions and the failing test names`. The text is normalized (trimmed, control-character stripped, `<<<`/`>>>` fence markers removed, capped at 1,000 chars; empty collapses to none) and, when present, inserts a one-line primer before the section list and appends a focus addendum after the base prompt.

The framing is deliberately "prioritize, not filter": the agent still produces every required section and still persists all durable facts to memory, the focus only changes emphasis and ordering, and the addendum explicitly lets the under-1500-word target yield rather than displace other content. So a focus never narrows the summary to just that focus.

It is wired on the manual path and on a compaction the turn asks for (next section). `api/routers/chat.py` parses the trailing text from the raw (case-preserved) message and threads it through `agent.compact_now(..., priority=...)` to the single `_summary_input` chokepoint in `core/agent_compaction.py` (`_build_compact_prompt`). Auto-compaction and overflow recovery pass no priority, so the base `COMPACT_PROMPT` is byte-identical on those paths. The same `priority` is also accepted as a query param on `POST /threads/{id}/compact` and by the Telegram/Discord `/compact` commands; an MCP client sends the `/compact <focus>` line as a message through the `chat` tool (it is a chat-pipeline command, so `slash_command` answers with a hint to do exactly that).

### Sub-turn trigger

Auto-compaction can fire **mid-turn**, not just at turn boundaries. The vendored router `route_after_tools` runs after each tool batch and before the next LLM call; there it asks `agent.should_halt_for_subturn_compaction(thread_id, messages)`, which reads the most recent AIMessage's provider-reported `input_tokens` (via `token_usage.extract_last_from_messages` -- `TokenTracker` is stale mid-loop) and compares against the per-thread trigger. If crossed, it flags the thread and returns `"end"` to halt the graph at that sub-turn boundary.

`astream()` / `chat()` then run the normal compaction (`_do_auto_compact` / `_do_compact_sync`) and **re-drive with `{"messages": []}`** so the agent continues from the reloaded memory. This is always a genuine mid-task boundary: the agent has a pending LLM call to process the tool results, so it is never "done" here (a final, no-tool-call response routes via `END`, where post-turn compaction handles it without a re-drive). The loop repeats if the continuation crosses the trigger again, capped by `MAX_COMPACTIONS_PER_TURN` (default 3); once the cap is hit, `should_halt_for_subturn_compaction` stops flagging so the continuation runs to completion. Per-turn state (`_subturn_compact_requested`, `_compactions_this_turn`) is cleared when the turn's lock releases. The halt can be raised by ANY drive of the turn, not only the first: the re-drives that absorb a queued prompt, a DONE-hook continuation, or the turn-end `[Unreplied request]` reminder cross the trigger just as easily, so both paths service it after every one of them (`run_subturn_compact_loop*` in `core/agent_turn_loops.py`, which mirrors its events to the queued prompts' own streams). A halt nobody services ends the turn on tool results the model never saw; `warn_if_turn_stranded` logs any turn that ends that way.

Clients see a `compacting` event, then a `compacted` event carrying `subturn: true`, then the resumed assistant output, all within the same turn.

### Idle compaction (opt-in)

Compaction can also fire on an **idle** thread, before the trigger is crossed, so the summary turn runs while the provider's prompt-cache prefix is still warm. That is the entire point of the feature. The summary turn runs through the thread's own graph, so its input is the thread's existing prefix: it bills mostly at cache-read rates while the cache is warm, and the next prompt then starts on the small retained tail. Left alone, a large thread whose cache has lapsed is re-written at full (or cache-write) input price by the next prompt. The trade-off is that an idle compaction is wasted spend if the user never returns, and that a summary is lossy, which is why it ships **off by default** (`IDLE_COMPACT_ENABLED=false`). Called "proactive compaction" (`compact_proactive_*`) before 2026-12-11; the old names are gone, not aliased. `PATCH /settings` drops them from an older client's save (`RETIRED_SETTING_KEYS`) so the rest of that save still applies.

Settings, each global with a per-thread override in `ThreadLLMConfig` (`None` inherits):

| Setting | Default | Meaning |
| --- | --- | --- |
| `idle_compact_enabled` | `false` | Master switch |
| `idle_compact_after_seconds` | `210` | Fixed idle delay after a turn ends (30 to 3600) |
| `idle_compact_min_mode` | `tokens` | Whether the size floor is `tokens` or `percentage` |
| `idle_compact_min_tokens` | `100000` | Floor as an absolute context size; capped at the auto-compact trigger, since a thread at the trigger compacts on its next turn anyway |
| `idle_compact_min_pct` | `85` | Floor as a percent of the auto-compact trigger |
| `idle_compact_cache_aware` | `false` | EXPERIMENTAL: time the compaction off the provider's reported cache lifetime (below) |

Mechanics (`core/agent_compaction.py`): both turn paths stamp `CompactionManager.note_turn_end(thread_id, user_id)` in their lock-release `finally`; an API-process heartbeat (`_register_idle_compaction_lifecycle` in `triggers/api.py`, every 30 s, both deployment shapes) sweeps the stamps. A stamped thread compacts when ALL hold:

- `context_management` is `auto_compact` and idle compaction is enabled for the thread.
- The thread has come due: `idle_compact_after_seconds` since its last turn end, or the cache-aware due time.
- Context occupancy is at or above the size floor, read via `hook_context_stats`; re-checked under the thread lock before compacting.
- The thread lock is free (non-blocking acquire, holder label `idle_compact`), no newer turn has ended since the sweep looked, and no manual `/compact` is summarising the thread.

Every drop path defers to a later turn end (which re-stamps). While it holds the lock the compaction marks the thread as releasing in the pending-prompt queue (the same contract as `/prune`), so a prompt that arrives mid-summary waits for the lock and runs as the next turn, instead of being queued for a holder that never drains it. The sweep hands each due thread to its own task and never waits for a summary: one can run for minutes, and a 5-minute cache leaves a window only a minute wide. At most two idle summaries run at once (`IDLE_COMPACT_MAX_CONCURRENT`); the rest wait and re-check their deadline when a slot frees. Shutdown cancels the in-flight ones and waits up to 5 s for them to unwind; a cancelled summary removes the compaction prompt it had injected, so the thread's history is left as it was. Any successful compaction, on any path, clears the thread's candidate and cache window (`note_compacted`): the context is now the retained tail, so a turn that ends right after a post-turn auto-compaction leaves no candidate. The compaction itself is the **manual shape** (`compact_now`): no auto-resume, the thread is left on the retained tail and the user's next message continues naturally. Success publishes a best-effort `compacted` autonomous event with `idle: true` so open clients refresh. Settings are exposed via `PATCH /settings`, per-thread via `PATCH /threads/{id}/config`, and in the desktop GUI (global Agent tab, per-thread Model tab).

#### Cache-aware timing (experimental)

A fixed delay is a bet on the provider's cache lifetime, and the bet is wrong in both directions: 210 s suits a 5-minute cache, but on a one-hour cache it summarises a thread 56 minutes before anything would have been lost. With `idle_compact_cache_aware`, the due time comes from a per-thread **prompt-cache clock** (`core/prompt_cache_clock.py`) derived from what every response already reports:

- **When:** the graph node stamps each AIMessage with the wall-clock start of its model call (`response_metadata["nymeria_llm_call_started_at"]`). A cache entry's lifetime runs from the START of the request that wrote or read it, and a read restarts it, so the last call's start is the anchor, not the turn end (a long final generation has already spent part of the lifetime).
- **How long:** the tier the response named for what it wrote (Anthropic's `ephemeral_5m_input_tokens` / `ephemeral_1h_input_tokens` usage split). That is proof of what the route granted, including a tier a proxy chose on its own. On a streamed response the split appears only in the opening `message_start` event, which langchain-anthropic does not keep, so the Anthropic chat model lifts it into `response_metadata["cache_creation"]` for `cost_calc` to read. When a response reads an earlier prefix and writes at a different tier, the shorter tier rules.

The thread is then due at `anchor + lifetime - margin`, the margin being a tenth of the lifetime and never under a minute: **240 s** after the last request began on a 5-minute cache, **54 minutes** on a one-hour cache. A due compaction is never started within 10 s of the lapse or after it; that candidate is dropped, because a summary that begins on a cold cache pays full price for the whole context.

Only proof yields a clock. A route that reports cache hits but no lifetime (OpenAI-style automatic caches), a write with no tier named, a call with no cache activity, or a message from before the stamp shipped gives no clock, and the thread **falls back to the fixed delay**. Assumed vendor lifetimes and lifetimes learned from hit and miss history are deliberately not used (backlog #685). No provider offers a way to ask whether a cache entry is still alive without a paid request.

A turn that ends without recording usage (an abort) carries no clock either, so it cannot inherit the window of the turn before it. Within one turn, a call answered by a different model than the call before it (a mid-turn fallback) resets the proof, since that is another model's cache. The window is kept with the route it was proven on (the shared `fallback_reclaim.route_key`: provider, model, base URL, a hash of the credential, provider route, API mode): if any of those is changed while the thread sits idle, the cache-aware compaction is skipped, since the new route's cache is cold.

#### Restart survival

Stamps live in memory, and a cache-aware candidate waits most of an hour. The sweep's first pass after boot therefore rebuilds pending candidates (`rehydrate_idle_candidates`): one query over checkpoint ids (`newest_checkpoints`, filtered in the store by `uuid6_floor`, no blob decode) lists the threads whose newest checkpoint is at most 65 minutes old; for each one that has idle compaction enabled and no turn running, it re-derives the clock from the checkpointed messages, since the checkpoint already holds each call's start stamp and usage. Nothing extra is persisted. The compaction runs as the thread's owner (`accounts_repo.get_thread_owner`, falling back to the per-user thread metadata); a thread whose owner cannot be told is skipped. A candidate whose cache window has closed, or a fixed-delay candidate that came due more than two minutes ago, is not restored.

Tests: `tests/test_idle_compaction.py` (stamps, the clock hand-off, config resolution and bounds, both floor modes, every sweep decision, the prompt-queue hand-off, shutdown, cache-aware due times and deadlines, rehydration, the event payload, lifecycle), `tests/test_prompt_cache_clock.py` (the fold, the tier-split reader, the node stamp on both call paths), and `tests/test_checkpoint_history.py` (the recency query on real SQLite).

### Overflow rewind recovery

If a provider rejects a turn because the request is already over the context window, normal compaction may also be impossible: the summary call would see the same oversized state. Nymeria now treats context overflow as a recoverable `auto_compact` condition:

```
1. Detect context-overflow provider errors such as context_length_exceeded,
   maximum context length, too many tokens, input is too long, or prompt is too long.
2. Queue a RAG flush of the full current oversized state (not awaited, as above) before mutating checkpoints.
3. Walk up to 50 checkpoints back and select a checkpoint roughly four user turns earlier.
4. Fork the active thread state from that checkpoint and add an internal context_rewind marker.
5. Run the normal compact_now() / _do_compact_sync() flow on the shorter state.
6. If no suitable checkpoint exists, RemoveMessage trims the oldest prefix down
   to a conservative target, then compacts. The trim cuts ONLY on a user-turn
   (HumanMessage) boundary so the retained head stays a valid turn start: a
   ToolMessage head (orphaned tool_result) or first-message assistant turn is a
   provider 400, and the trim is committed to the durable checkpoint before the
   summary call runs. If the removable range has no such boundary (e.g. a single
   autonomous wake-up driving one long tool loop), recovery declines to trim and
   reports failure rather than persist an invalid head; the thread is left
   oversized but intact (a manual /prune can still shrink it).
```

For async `/chat` streaming, the client receives `compacting` after recovery reaches the compaction step, then `compacted` on success. After overflow recovery the thread holds the retained resume tail; the next user message continues from it.

### Checkpoint pruning and deletion

LangGraph's savers can delete a whole thread but report no row counts, and nothing in LangGraph prunes a thread before a boundary checkpoint, so `core/checkpoint_cleanup.py` centralizes raw SQL cleanup behind a small `CheckpointCleaner` interface. Compaction calls `prune_checkpoints_before()` from that module, and thread deletion calls `delete_thread_checkpoints()` so SQLite and Postgres deletion logic lives in one backend-specific implementation. Pruning runs *inside* `_run_compact_turn_and_prune`, *after* `_verify_retained` confirms the retained tail is present and ends cleanly, so a prune failure never blocks the compaction itself.

Three deletes, each try/except-wrapped:

```sql
DELETE FROM checkpoint_writes WHERE thread_id=? AND checkpoint_ns='' AND checkpoint_id < :boundary;
DELETE FROM checkpoints       WHERE thread_id=? AND checkpoint_ns='' AND checkpoint_id < :boundary;
-- For each (channel, version) referenced by the post-compact checkpoint:
DELETE FROM checkpoint_blobs  WHERE thread_id=? AND channel=? AND CAST(version AS INTEGER) < :floor;
```

`:boundary` = the post-compact checkpoint's id (UUIDv7, monotonically increasing).
`:floor` = the post-compact checkpoint's `channel_versions[channel]`.

The table names above are the Postgres saver's. The SQLite saver calls the writes table `writes` and has no blob table (channel values are stored inline in each `checkpoints` row), so on SQLite the prune is the first two deletes against `writes` and `checkpoints`; the cleaner maps the names per backend and reports zero blobs there.

Only the `messages` channel has blob rows in practice  -  `__start__`, `branch:to:agent`, `branch:to:tools` are stored inline in the checkpoint JSON.

**Why it's safe:**
- Runs while the caller holds the per-thread lock (`ThreadLockManager`)  -  no concurrent writes.
- `parent_checkpoint_id` links going dangling is harmless: Nymeria doesn't use time-travel or state forking.
- Current state (`get_state()`) reads only the latest checkpoint  -  unaffected.
- `get_state_history()` returns a shorter list  -  desired outcome.

---

## The `/threads/{id}/history` path

```
GET /threads/{id}/history
 └── api.py: get_thread_history()
     └── agent.get_conversation_history(thread_id, ...)
         ├── _default_graph.get_state(config)          -  loads the latest state (1 blob hydration)
         ├── build_message_timestamp_map(graph, ...)   -  per-message ISO timestamps from the
         │                                             writes table + uuid6 checkpoint ids
         └── filter + turn consolidation               -  see "Display filter"
```

`build_message_timestamp_map` (`core/agent_history.py`) used to be the expensive part: it walked `get_state_history(limit=200)`, and LangGraph materialises every checkpoint in that window in RAM before yielding the first (it wraps the saver iterator in `list(...)`), each checkpoint being a full copy of the conversation. On an image-heavy thread that is gigabytes: one long-running thread (156 checkpoints x 14.5 MB, three pasted images stored twice each) OOM-killed its 1280m container on every `/history` fetch (2026-11-03). Since then `core/checkpoint_history.py::message_first_seen_timestamps` answers from the per-step writes rows (only the messages ADDED at each step, 23 MB for that thread) plus the uuid6 time embedded in every checkpoint id, reading no checkpoint blob in the normal case: 0.06 s and flat memory for the same thread. The semantics are the walk's: a message's time is the time of the first checkpoint whose state holds it (the child of the checkpoint its write was stored under; at a fork, the child that holds it); a write that lost its message id (`update_state` stores before the reducer assigns one, and a node's write can race it) is placed by decoding the child checkpoints of those writes, each once per process; ids whose chain a compaction pruned get the oldest surviving checkpoint. The result is memoized per thread while both ends of the chain are unchanged, so a step and a prune each retire it (the client polls every 5 s). The chain walk remains only as the fallback for stores the raw path cannot read (in-memory savers, test fakes); it pages one checkpoint per query through `iter_thread_states` and is capped by `TIMESTAMP_SCAN_LIMIT`. A store error on the primary path yields no timestamps for that call, never the walk.

Frontend calls `/history` on: thread switch, sync-poll every 5 s while a thread is active + not streaming, and after an autonomous task completes (`stores/autonomous.svelte.ts`).

---

## Display filter internal_types

`get_conversation_history()` filters out system-generated HumanMessages unless `include_internal=true`. Each is tagged with `additional_kwargs['internal_type']`:

| `internal_type`       | Origin                                 | Display behavior (default)                                                                 |
| --------------------- | -------------------------------------- | ------------------------------------------------------------------------------------------ |
| `autonomous_wakeup`   | Ticker / watchdog / trigger wake-up    | Hide the prompt, **show the AI response** (user wants to see task output). `show_autonomous_prompts=True` reveals the prompt. |
| `compact_prompt`      | The compaction turn's injected prompt  | Hide prompt **and** AI response (internal housekeeping; also pruned from state after the rebuild). |
| `memory_init`         | Fresh-thread memory seed opener        | Hide the opener **and** the following `memory_read` AI/Tool read-back (LLM still sees it from state). |
| `memory_seed_marker`  | Post-compaction resume opener          | Show as a `system` `compaction_notice` with summary metadata; **suppress** the following `memory_read` read-back from the UI (still in LLM context). |
| `compaction_marker`   | Legacy single placeholder (pre-redesign threads) | Show as a `system` `compaction_notice` with summary metadata. |
| `auto_resume`         | Legacy auto-compact follow-up prompt   | Hide the prompt, **show the resumed assistant output**.                                     |

**The filter uses a `skip_until_next_human` flag** that stays active until a non-internal HumanMessage arrives. `memory_init` and `memory_seed_marker` use it to suppress their read-back exchange from the UI; the `autonomous_wakeup` hide-path explicitly resets it so a preceding internal prompt can't swallow the wakeup's response.

---

## Dashboard polling cost (2026-04-21 fix)

Three `/threads/*`-adjacent endpoints used to instantiate heavy stateful objects on every request  -  `ActivityLog`, `NotificationStore`, `TriggerManager` each did file I/O + directory setup per call. Under normal frontend polling (30 s intervals × several dashboard panels) this saturated the API event loop under load.

**Fixed by:**
- `api/routers/activity.py`: `/activity`, `/notifications`, `/notifications/{id}/read`, `/notifications/read-all` use `get_activity_log()` / `get_notification_store()` singletons.
- `triggers/trigger_api.py`: `TriggerManager` cached in the router closure.
- Frontend (desktop + mobile): poll intervals bumped (notifications 30 s→60 s, activity 30 s→45 s, triggers 30 s→60 s), and `visibilitychange` gating added so backgrounded tabs skip scheduled fetches and catch up on resume.

---

## Troubleshooting

### Symptom: thread shows blank "send a message to start" after `/compact`

**Check:** The LangGraph state may have messages but the display filter is suppressing them.

```bash
docker exec nymeria-api python -c "
from nymeria.core.agent import NymeriaAgent
a = NymeriaAgent()
st = a._default_graph.get_state({'configurable': {'thread_id': 'YOUR_THREAD_ID'}})
msgs = st.values.get('messages', [])
print(f'Raw state: {len(msgs)} messages')
for m in msgs[:5]:
    k = getattr(m, 'additional_kwargs', {}) or {}
    print(type(m).__name__, 'internal=', k.get('internal'), 'itype=', k.get('internal_type',''))
"
```

Then call `/history?include_internal=true`  -  if that returns messages but `/history` (default) doesn't, the display filter is the culprit. Likely causes:

- A new `internal_type` was introduced without adding an explicit branch to the filter at `core/agent.py:3925`. Anything unrecognised falls into the catch-all that sets `skip_until_next_human=True`, dropping every message until a non-internal HumanMessage arrives.
- Two consecutive internals where the second didn't reset `skip_until_next_human`.
- The frontend is older than the `compaction_notice` history shape. Current desktop/mobile render the marker; if no marker is present but context stats show prior compaction, they fall back to a "Context compacted" empty state instead of "Start a conversation".

**Fix pattern:** add an explicit `elif internal_type == 'your_new_type':` branch to the filter that handles whether following responses should be suppressed.

### Symptom: `/history` takes 10–180 s; frontend sits on "Loading…"

**Check:** Checkpoint count for the thread.

```bash
docker exec nymeria-postgres psql -U nymeria -d nymeria -c \
  "SELECT COUNT(*) FROM checkpoints WHERE thread_id='YOUR_THREAD_ID';"
```

A healthy compacted thread sits in the low tens. If you see hundreds or thousands, either:
- The thread was never compacted  -  trigger `/compact` and let pruning run automatically.
- A prior compaction ran before the pruning change was deployed  -  run the one-shot cleanup below.

### Inspect persisted messages

`tools/inspect_thread.py` reads the same checkpoint backend as the runtime. It
honors `DATABASE_BACKEND`, `SQLITE_PATH`/`NYMERIA_DATA_DIR`, and `POSTGRES_URI`,
then uses LangGraph's checkpointer serializer to print the latest persisted
messages:

```bash
cd Nymeria
python tools/inspect_thread.py --list
python tools/inspect_thread.py YOUR_THREAD_ID --last 20
python tools/inspect_thread.py YOUR_THREAD_ID --full
```

Use `--backend`, `--sqlite-path`, or `--postgres-uri` when inspecting a database
other than the one selected by the current environment. Local PostgreSQL
inspection requires the Postgres checkpoint extras from
`requirements-postgres.txt`; Docker installs them through the
`requirements-docker.txt` include chain.

### One-shot cleanup for a single bloated thread

Run inside the API container:

```bash
docker exec nymeria-api python -c "
from nymeria.core.agent import NymeriaAgent
from nymeria.core.checkpoint_cleanup import prune_checkpoints_before

a = NymeriaAgent()
tid = 'YOUR_THREAD_ID'
st = a._default_graph.get_state({'configurable': {'thread_id': tid}})
cp_id = st.config['configurable']['checkpoint_id']
cp = a._default_graph.checkpointer.get_tuple(
    {'configurable': {'thread_id': tid, 'checkpoint_id': cp_id}}
)
floor = cp.checkpoint.get('channel_versions', {}) if cp else {}
print(prune_checkpoints_before(tid, cp_id, floor))
"
```

Prints `(checkpoints_deleted, writes_deleted, blobs_deleted)`. Verify afterward:

```bash
docker exec nymeria-postgres psql -U nymeria -d nymeria -c \
  "SELECT COUNT(*) FROM checkpoints WHERE thread_id='YOUR_THREAD_ID';"
```

### Symptom: `/compact` returns `success=true` but the thread looks unchanged

**Check:** The pre-flight verify may have failed silently.

```bash
docker logs nymeria-api 2>&1 | grep -E "Thread YOUR_THREAD_ID.*(Cleared|Pruned|clear verification failed)"
```

Look for:
- `Cleared N messages via RemoveMessage (1 compaction marker remains)`  -  `_clear_and_reset` succeeded.
- `Pruned pre-compact history  -  N checkpoints, N writes, N blobs`  -  pruning succeeded.
- `Sync clear verification failed  -  X messages remain (expected 1 marker)`  -  the RemoveMessage write didn't take. This is the bail-out path; token tracker is not reset and prune is skipped. Investigate LangGraph / Postgres connectivity.

### Symptom: prune call logs a warning

The helper logs `Thread X: prune <table> failed: <error>` on per-table failures and `Thread X: Checkpoint prune (postgres|sqlite) failed: <error>` on connection-level failures. Common causes:

- Stale DB connection after Postgres restart  -  transient, next compaction recovers.
- Wrong `settings.database_backend` value  -  check `.env.docker` has `DATABASE_BACKEND=postgres` (Docker) or unset/`sqlite` (local dev).
- Postgres permissions  -  the role must be able to `DELETE` on the three checkpoint tables. If you changed roles, re-grant.

The compaction itself still succeeds when prune fails  -  the thread's active state is correct, just the historical bloat persists. Safe to retry with another compact later or the one-shot cleanup above.

### Symptom: API CPU sits at 80%+ idle

Most likely the dashboard polling anti-pattern has regressed. Check that `/activity`, `/notifications`, `/triggers` routes are using singletons:

```bash
grep -nE "NotificationStore\(|ActivityLog\(|TriggerManager\(" \
  Nymeria/nymeria/api/routers/activity.py \
  Nymeria/nymeria/triggers/trigger_api.py
```

Only `core/` files should show activity/notification constructor calls. If you see them in `api/routers/activity.py` route handlers, a refactor brought back the per-request pattern.

---

## Known edge cases

- **Threads that have never been compacted**  -  `/history` no longer walks their chain (timestamps come from the writes table, see the `/history` path above), and rewind, the compaction fallbacks and message-index branching page it one checkpoint per query, but the chain itself keeps growing on disk by a full conversation copy per step until compaction prunes it (#510). A thread with very low volume over a long period can accumulate hundreds of checkpoints without ever hitting the token threshold. The writes scan is O(writes): about 1 s on a memo miss for one long-running thread's 18k rows, a millisecond on a hit.

- **Forking onto a pruned checkpoint is NOT supported.** The pruning deletes `checkpoint_id < boundary` outright, so LangGraph's `update_state(config, ...)` with a pruned `checkpoint_id` would fail to find the parent. The one fork Nymeria makes (the overflow-recovery rewind in `agent_compaction.py`) targets a surviving checkpoint.

- **Multiple checkpoint_ns values**  -  LangGraph supports multiple namespaces per thread; Nymeria only uses `''`. The prune SQL scopes to `checkpoint_ns = ''` explicitly to avoid touching any future subgraph checkpoints.

- **Auto-compact firing during an async `/chat` stream**  -  if prior token usage already crossed the trigger, pre-flight compaction runs before the new user message is sent to the model and the summary is attached to that message. If usage crosses the trigger after a graph invocation finishes, the stream emits `compacting` only after the compaction path has passed its start checks, persists the `compaction_notice`, emits `compacted` with the full summary, then streams the internal auto-resume turn's normal `thinking`/`tool_call`/`tool_result`/`response` events.

- **Cross-thread contamination**  -  not possible; all SQL is scoped by `thread_id`.

---

## `/prune`  -  deterministic tool-result compression

`/prune` is a lightweight sibling of `/compact` that **only rewrites tool results**. It does not call an LLM, does not produce a summary, and does not erase the conversational narrative. Every `HumanMessage` and `AIMessage` (including each AIMessage's `tool_calls` block) stays intact; only the `ToolMessage.content` of large tool returns is replaced with a placeholder.

Use `/prune` when the conversation flow is still useful but the tool returns themselves (RAG dumps, web fetches, file listings, gmail searches) dominate the input token count. Use `/compact` when the whole conversation should be summarised.

### Flow

```
1. graph.aget_state(config)               -  read current message list
2. For each ToolMessage:
   - Skip if additional_kwargs.internal_type == 'pruned_tool_result' (idempotent)
   - Skip if len(content) <= 200 chars (compression wouldn't save anything)
   - Skip the memory_read results of a memory seed (the memory_init opener or
     compaction's memory_seed_marker, then its memory_read calls)
   - Build marker: "[/prune placeholder - original tool result removed
                    (<N> chars, success|error). Call this tool again to get the
                    real result.]"
   - Detect status from msg.status == 'error' OR content.startswith('[Error]')
   - model_copy({content: marker, additional_kwargs: {..., internal_type:
                                                     'pruned_tool_result', ...}})
3. graph.aupdate_state(config, {"messages": replacements})
   - add_messages reducer replaces in-place by id
   - id, tool_call_id, and name are preserved → AIMessage linkage stays valid
```

### Key properties

- **No LLM**: the entire operation is a single state read + state update. Sub-second.
- **No data destruction**: the per-turn conversation indexer preserves tool results in the per-user RAG store. Once the background indexing job finishes, the agent can retrieve the indexed content via `rag_search`.
- **No token tracker reset**: unlike `/compact`, `/prune` does not call `reset_after_compact`. It subtracts the estimated tokens it removed from the tracked occupancy (`adjust_context_estimate`, floored at the remaining messages) so the context bar and the auto-compact check drop at once with the fixed prompt overhead still counted; the next turn's real `input_tokens` replace the figure.
- **No checkpoint pruning**: `/prune` does not delete historical checkpoint rows. It only mutates the latest state. Older checkpoints (the `checkpoint_blobs` rows on Postgres, the inline `checkpoints` rows on SQLite) still contain the original tool results.
- **Idempotent**: running `/prune` twice on the same thread yields `pruned_count=0` on the second call.
- **Memory baseline kept**: the seeded `memory_read` results (fresh-thread seed, compaction resume tail) are the agent's notepad and profile, injected by the framework; a "call this tool again" placeholder there would silently cost the agent its memory, so they are skipped (`skipped_memory_seed`). A `memory_read` the agent made itself is ordinary output.
- **Turn-locked**: the read-modify-write holds the thread's turn lock (a running turn writes its next checkpoint from its own in-memory state, so a rewrite under it would be undone). A thread mid-turn refuses with 409 `PRUNE_BUSY_MESSAGE`; while the prune holds the lock the thread is marked releasing, so an arriving prompt waits to run next instead of queueing behind it.
- **Agent-blocked**: `agent_access="never"`, so an agent cannot prune its own in-flight tool results mid-turn (the turn lock above would refuse it anyway). An agent that wants a smaller context asks for `/compact` instead (see "Compaction the turn asks for").

### Marker contract

The placeholder text is intentionally self-explanatory so a future LLM call can read it and know the result was pruned, not a real return value:

```
[/prune placeholder - original tool result removed (4523 chars, success). Call this tool again to get the real result.]
```

The deterministic machine-readable signal is `additional_kwargs.internal_type == 'pruned_tool_result'`, also carrying `original_chars`, `original_status`, and `pruned_at` ISO timestamp. Display layers can detect this and render a distinct visual treatment if desired.

### Return shape

```json
{
  "success": true,
  "pruned_count": 12,
  "skipped_already_pruned": 0,
  "skipped_too_short": 3,
  "chars_before": 38420,
  "chars_after": 1320,
  "chars_saved": 37100
}
```

On failure (state read or write error): `{"success": false, "reason": "..."}`.

### Entry points

- Slash command from any frontend: `/prune` (registered with `execution_kind="command"`)
- REST: `POST /threads/{id}/prune`
- MCP: `slash_command(command="/prune", thread_id=...)` (the `/prune` slash command, run with the connected user's authority)
- Triggers HTTP client (bots): `api_client.prune(thread_id, user_id)`
- Python: `agent.prune_now(thread_id, user_id)` → `PruneManager.prune_now`

---

## Relevant files

| Path | Purpose |
|------|---------|
| `core/agent_compaction.py` | `CompactionManager`  -  owns compaction policy and execution (`_run_compact_turn_and_prune` retained-turn rebuild) |
| `core/agent_memory_seed.py` | `build_resume_compaction_tail` / `build_memory_exchange`  -  the resume opener + authentic memory read-back (shared with the fresh-thread seed) |
| `core/agent_prune.py` | `PruneManager`  -  owns `/prune` execution (deterministic tool-result compression) |
| `core/checkpoint_cleanup.py` | `CheckpointCleaner`, `prune_checkpoints_before`, and `delete_thread_checkpoints`  -  raw SQL cleanup, per-backend (SQLite + Postgres) |
| `core/agent.py` | `NymeriaAgent` delegates to `self._compaction` (CompactionManager) and `self._prune` (PruneManager) |
| `core/agent_history.py` | `build_message_timestamp_map`  -  timestamps via `core/checkpoint_history.py` (writes table + uuid6 ids), chain walk only as fallback |
| `core/agent.py` | display filter in `get_conversation_history`  -  internal_type branches |
| `core/command_service.py` | `/compact` (chat_stream) and `/prune` (command) registration; `_CommandExecutor._cmd_prune`; `CommandBackendClient.prune_thread` |
| `api/routers/thread_operations.py` | `POST /threads/{id}/compact` and `POST /threads/{id}/prune` endpoints |
| `triggers/api.py` | `/threads/{id}/history` endpoint |
| `core/checkpointer_config.py` | `enumerate_checkpoint_thread_ids`  -  canonical guarded raw-SQL "distinct checkpoint thread ids" read (thread-list route, in-process CLI transport, startup backfill) |
