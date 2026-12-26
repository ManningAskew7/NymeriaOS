# Nymeria Architecture

## Overview

Nymeria wraps LangGraph's ReAct (Reasoning + Acting) agent pattern with additional features for personal assistant use cases:

- **Persistent Memory**: Remembers user facts and preferences across conversations
- **Self-Modification**: Can add, remove, and fix its own tools at runtime
- **Autonomous Operation**: Operates 24/7 via scheduled TODOs (with `scheduled_for` parameter)
- **Multi-User Support**: Isolated profiles per user with thread-safe operations

```
┌─────────────────────────────────────────────────────────────────────┐
│                         USER INPUT                                   │
│                    (CLI or REST API)                                 │
└──────────────────────────┬──────────────────────────────────────────┘
                           │
                           ▼
┌─────────────────────────────────────────────────────────────────────┐
│                       NymeriaAgent                                   │
│  ┌───────────────────────────────────────────────────────────────┐  │
│  │                 Context Injection                              │  │
│  │   • Time context (configured user timezone)                   │  │
│  │   • User memories from profile                                │  │
│  │   • Personality preferences                                    │  │
│  └───────────────────────────────────────────────────────────────┘  │
│                           │                                          │
│                           ▼                                          │
│  ┌───────────────────────────────────────────────────────────────┐  │
│  │          LangGraph ReAct Loop (500-call safety budget)        │  │
│  │                                                                │  │
│  │   ┌─────────┐    ┌─────────┐    ┌─────────────────┐          │  │
│  │   │   LLM   │───▶│ Router  │───▶│     Tools       │          │  │
│  │   │ (Think) │    │         │    │ (core + optional│          │  │
│  │   └─────────┘    └─────────┘    └────────┬────────┘          │  │
│  │        ▲                                  │                   │  │
│  │        └──────────────────────────────────┘                   │  │
│  │              (loop until done)                                │  │
│  └───────────────────────────────────────────────────────────────┘  │
│                           │                                          │
│                           ▼                                          │
│  ┌───────────────────────────────────────────────────────────────┐  │
│  │              Auto-Compact Context Management                   │  │
│  │      (Summarizes at configured context threshold, saves memory) │  │
│  └───────────────────────────────────────────────────────────────┘  │
│                           │                                          │
│                           ▼                                          │
│  ┌───────────────────────────────────────────────────────────────┐  │
│  │                    Audit Logging                               │  │
│  │            (All tool executions logged)                        │  │
│  └───────────────────────────────────────────────────────────────┘  │
└──────────────────────────┬──────────────────────────────────────────┘
                           │
           ┌───────────────┼───────────────┬───────────────┐
           ▼               ▼               ▼               ▼
┌────────────────────┐ ┌──────────────┐ ┌──────────────┐ ┌──────────────┐
│ Conversation       │ │ User Profile │ │  TODO-based  │ │    Ticker    │
│ Checkpointer       │ │   Manager    │ │  Scheduling  │ │  (Polling)   │
│ SQLite local       │ │  (Memories)  │ │ (schedules)  │ │  (5s loop)   │
│ PostgreSQL Docker  │ │              │ │              │ │              │
└────────────────────┘ └──────────────┘ └──────────────┘ └──────────────┘
```

---

## Core Components

### 1. NymeriaAgent (`nymeria/core/agent.py`)

Main orchestrator that:
- Loads configuration from environment variables
- Initializes the LangGraph execution graph
- Manages tool registration and hot-reloading
- Injects time context and user memories into each conversation
- Provides `chat()` and `astream()` methods
- Caches user-specific graphs (rebuilds when memories change)

```python
from nymeria.tools import get_all_tools
agent = NymeriaAgent(tools=get_all_tools())
response = agent.chat("Hello", thread_id="user123", user_id="default")
```

**Key Features:**
- Per-thread graph caching: each (user, thread) gets its own compiled graph, rebuilt only when its freshness hash (memories, tool preferences, thread config, role, skills) changes
- Time context injection: Every message includes current time in the configured `USER_TIMEZONE`
- Dynamic callable tool sync: `sync_agent_tools()` refreshes callable-thread-backed tools when thread configs change
- Per-thread configuration: Custom instructions, tool overrides, and LLM settings per thread

---

### 1.1 Core Module Structure

The `nymeria/core/` directory contains modular components extracted for maintainability:

| Module | Purpose |
|--------|---------|
| `agent.py` | Main NymeriaAgent class (orchestrator) |
| `agent_history.py` | Conversation-history projection for API/frontend clients, including checkpoint timestamp recovery, internal-message filtering, reasoning/tool-step rendering, and attachment metadata |
| `agent_text_extract.py` | Leaf module of pure text/reasoning extraction primitives shared by `agent_history.py` and `agent_streaming.py`: the inline-thinking sanitizer (`InlineThinkingTextStripper`, `strip_inline_thinking_text`), reasoning-text extractors, content-part extraction, and the data-URL MIME helper |
| `agent_streaming.py` | `GraphStreamProcessor` for converting LangGraph stream events into Nymeria SSE chunks, plus helpers for classifying streamed model chunks and deduplicating reasoning deltas |
| `command_service.py` | Central slash-command registry, path metadata catalog, alias resolver, direct backend adapter, and markdown dispatcher used by REST, desktop/mobile command input, bots, and the `slash_command` agent tool. A family root's alias expands as a prefix (`/hook create` reaches `/hooks create`); listed aliases (`/new`, `/resume`, `/fork`, `/rename`) get menu rows of their own; the catalog (`core/registry_defaults.py`) also declares each command's disclosure tier and agent access |
| `thread_config.py` | Per-thread config (custom instructions, disabled/enabled tools, LLM overrides, callable thread settings) |
| `thread_metadata.py` | Server-authoritative thread metadata (titles, pins, platform). Replaces frontend-only localStorage titles. |
| `thread_deletion.py` | Cascade deletion for a thread  -  removes checkpoints, TODOs, triggers bound to the thread, callable-thread bindings, notepad, and activity entries in one transaction so `DELETE /threads/{id}` doesn't leave orphans. |
| `thread_agent_executor.py` | Delegates tasks to callable threads through `stream_and_collect()` over the sync `iter_agent_astream()` bridge. Publishes live SSE events. |
| `turn_runner.py`, `stream_bridge.py` | The runner owns HTTP and local worker turns. The bridge adapts synchronous workers to it on one process-local loop, preserving caller-thread callbacks; provider pools and graph caches remain loop-local. |
| `trigger_manager.py` | Event-driven trigger coordination, fires agent prompts or direct actions |
| `activity_log.py` | Per-thread activity feed with time-based retention |
| `prompts.py` | System prompt templates, mode-specific rules, time context generation |
| `time_utils.py` | Shared time parsing utilities (durations, schedules, deadlines) |
| `todo_constants.py` | Single source of truth for TODO display (status icons, priority markers) |
| `keyed_locks.py` | Shared keyed `RLock` factory used by JSON-backed stores to serialize per-user or per-thread file writes |
| `http_policy.py` | HTTP tool egress policy and redacted HTTP audit-event logging |

---

### 2. UserProfileManager (`nymeria/core/user_profile.py`)

Thread-safe persistent storage for user memories and preferences.

**Components:**
- `Memory`: Individual memory with key, value, timestamps, access count
- `UserProfile`: User's complete profile (memories, personality_overrides)
- `UserProfileManager`: Disk persistence with atomic updates

**Storage:** `data/users/{user_id}/profile.json`. A file that does not load
is repaired, never reset: every field and memory that validates is kept and
the original bytes are preserved in `quarantine/` beside it; an unreadable
file is never written (#400, `agent-systems/resource-filesystem.md`).

**Limits (defaults; all are settings):**
- 22000 characters across a user's memories (`GLOBAL_MEMORY_CHAR_LIMIT`)
- 1000 characters per memory value (`MEMORY_VALUE_MAX_CHARS`)
- 1000 memories per user (`MEMORY_MAX_ENTRIES`)

**Key Methods:**
```python
manager = UserProfileManager(data_path)
profile = manager.get_profile("user123")

# Thread-safe atomic updates
with manager.atomic_update("user123") as profile:
    profile.add_memory("name", "Alex")
```

**How Memories Work:**
1. User says "My name is Alex"
2. LLM calls `memory_add(scope="global", key="name", content="Alex")`
3. Profile saved to disk
4. Next conversation: memories automatically included in system prompt
5. LLM knows memories without needing to "recall" them

---

### 3. Callable Threads (`nymeria/agents/tool_factory.py`, `core/thread_agent_executor.py`)

Any thread with `callable=True` in its thread config becomes a directly invocable tool. This replaces the older separate sub-agent registry approach.

**How it works:**
1. User marks a thread as callable via thread settings and gives it a name (e.g., "ResearchAgent")
2. `tool_factory.create_callable_thread_tool()` creates a LangChain `BaseTool` wrapper
3. The tool appears as `ResearchAgent(task="...")` in the tool lists of the owner's other threads in the same callable-team bubble
4. Callable threads are configured entirely through thread config (system prompt, LLM overrides, enabled/disabled tools)

**Title/Name Sync:**
- A callable thread's listed title is DERIVED from its `callable_name` (the LLM-visible tool name)
- Renaming it in the sidebar changes only the stored title, not the tool name. Rename the tool with `PATCH /threads/{id}/config` (`callable_name`), which also rebuilds the tool registry via `sync_agent_tools()`
- Name collisions with core tools or other callables are rejected

Built-in callable behavior is configured through thread config and tool-factory wiring, rather than a separate hard-coded callable registry in this doc layer.

**Execution:**
```
User: "Research Python tutorials"
    ↓
LLM calls: ResearchAgent(task="Find Python tutorials")
    ↓
thread_agent_executor.request() opens a ledger record and returns a
[Requested] receipt at once
    ↓
Callable thread's turn runs on a worker (NymeriaAgent.astream() through
stream_and_collect() / iter_agent_astream()) with its own system prompt,
tools, and LLM settings
    ↓
SSE events published live (thinking, tool_call, tool_result, response)
    ↓
Callable thread answers with reply_to_thread
    ↓
Reply reaches the parent inline (wait_seconds / wait_for_reply) or as a new
prompt on the parent thread
```

---

### 4. TODO-based Scheduling (`nymeria/core/todo_*.py`, `ticker.py`)

Manages autonomous operation for 24/7 functionality through the **TODO system** with scheduled items.

**Key Concepts:**
- TODOs can have a `scheduled_for` datetime for future execution
- **Durable**: Scheduled TODOs persist across restarts (SQLite via `todo_schedule_db.py`)
- Global polling ticker instead of threading.Timer
- Parallel execution via thread pool (`MAX_CONCURRENT_AUTONOMOUS`, default 5)

**Components:**
- `TodoManager`: Manages user TODO lists with atomic updates (JSON files in `data/todos/`)
- `TodoScheduleDB`: SQLite index for efficient polling and cross-process active-execution markers (not source of truth - mirrors JSON)
- `Ticker`: Global daemon thread that executes due scheduled TODOs and removes completed TODOs older than `TODO_AUTO_ARCHIVE_DAYS`
- `EventBus`: Pub/sub system for streaming autonomous events to frontend (see Section 4.3)

**Scheduled TODO Flow:**
```
TODO with scheduled_for → ticker polls → executes when due → streams via EventBus → completes/reschedules
```

**Workflow:**
```
User creates TODO with scheduled time
    ↓
LLM calls: nym_todo("Check inbox", scheduled_for="30m")
    ↓
TodoManager:
    1. Creates TODO item with scheduled_for datetime (JSON file)
    2. Syncs to TodoScheduleDB (SQLite index)
    ↓
[Ticker polls every 5 seconds (configurable via TICKER_POLL_INTERVAL)...]
    ↓
Ticker finds due scheduled TODO:
    1. Claims an active-execution marker in TodoScheduleDB (skips duplicate claims)
    2. Reads the JSON TODO and marks it IN_PROGRESS
    3. Dispatches the turn through `TurnExecutor`
    4. Publishes "task_started" after the first stream chunk is available
    5. Streams tool_reload, tool_call, tool_result, thinking, response, and other supported events to frontend
    6. If recurring: calculates next execution, reschedules
    7. If not recurring: clears schedule
    8. Publishes "task_completed" event
    9. Auto-compacts context if needed (or trims if using legacy sliding window)
    10. Clears the active-execution marker when the run exits
```

The system prompt is source- and time-invariant: it does not change based on
whether a turn is user-driven or autonomous, and it embeds no timestamp. Time and
source are conveyed for every turn via the `[Time:]/[Trigger:]` metadata prepended
to the human message, which lives in the cache-stable tail. The `[Trigger:]`
label NAMES that source ("Scheduled TODO", "Event Trigger", "Watchdog", "User
Message", ...) from one table, `prompts.SOURCE_TRIGGER_LABELS`, shared with the
queued-prompt header, so a prompt reads the same whether it started a turn or
was absorbed into a running one; a caller-supplied trigger label (a dream, a
spawned or callable thread) overrides it. The same line names the client the
prompt came from (`| Client: CLI`, `Telegram`, ..., or `N/A (Internal)` for the
platform's own turns; `prompts.TURN_CLIENT_LABELS`). This keeps the
system-prompt prefix identical across mixed turns on a thread so the prompt cache
is not invalidated when the turn source changes. Callable threads with a custom
system prompt use that prompt alone (focused context, no profile/TODO injection
and no embedded time).

Behavioral guidance for autonomous turns rides on this same tail rather than the
system prompt. For any autonomous wake-up (scheduled TODO, watchdog nudge,
trigger fire, handoff, dream), `NymeriaAgent._prefix_turn_metadata` appends the
general autonomous run rules from `AUTONOMOUS_MODE_RULES`
(`get_autonomous_tail_guidance` in `core/prompts.py`) after the `[Time:]/[Trigger:]`
line. Interactive turns (user, MCP) get no extra guidance.
Source-specific guidance stays with its source: the watchdog bakes its
instructions into its nudge message, and thread requests carry their
`request_id`, source ids, and the reply contract (`reply_to_thread`) in the
`[Request Metadata]` block built by `core/thread_requests.py` (so both
immediate and scheduled requests receive it).

**Recovery on Restart:**
When Nymeria starts, the Ticker:
1. Rebuilds schedule index from TODO JSON files (`rebuild_from_todos()`)
2. Recovers any missed scheduled TODOs that were due during downtime

**Single Agent Runtime (Docker):**
In Docker, the `worker` container schedules TODOs, trigger polls, and the
watchdog sweep but does not construct a `NymeriaAgent`. Every turn it
dispatches is relayed to the `api` container via `POST /chat`, following
the same thin-client pattern as the chat bots. The `api` container is
therefore the single agent
runtime in both shapes (slim runs it in-process, Docker runs it in the
API container), which keeps the in-memory `ThreadLockManager` and
`PendingPromptQueue` authoritative for cross-source contention. The
abstraction lives in `nymeria/core/turn_executor.py`:

- `LocalAgentExecutor` (slim, API container)  -  calls `agent.astream(...)`
  directly.
- `APIClientExecutor` (Docker worker)  -  wraps `NymeriaAPIClient` and
  POSTs to `/chat` with `publish_autonomous_events=False`. The worker
  remains the sole publisher of autonomous SSE events for its own
  TODOs (using `todo.id` as the stable task id) and triggers (using
  `trigger-<id>`); the API would otherwise mint `f"autonomous-{thread_id}"`
  and emit duplicate events.

Spawned-thread idle cleanup (`sweep_idle_spawned_threads`) follows the
runtime: slim runs it from the ticker's housekeeping executor (via an
injected `spawn_sweeper` closure over the local agent); Docker runs it
from a 30-minute API-side housekeeping task registered by
`create_api_app` when the in-process ticker is disabled.

Automatic dream scheduling (`nymeria/core/dreaming/scheduler.py`,
`sweep_dreamable_threads`) follows the same runtime split: a periodic sweep
(default 10 minutes) reads each dream-enabled thread's gate fields and the
activity log, then fires `invoke_dream` for threads that pass all three gates
(interval since last dream, user turns since last dream, current idle time) and
are not mid-turn. It must run where the agent lives because `invoke_dream`
dispatches the dream turn in-process: slim injects a `dream_sweeper` closure
into the ticker; Docker runs it from an API-side heartbeat (the worker's ticker
gets `dream_sweeper=None`). `invoke_dream` writes `last_dream_at` synchronously
and holds a process-local single-flight slot per parent, so the interval gate
self-serializes successive sweeps and a manual trigger cannot race a scheduled
one.

Before the dream turn runs, `_seed_shadow_from_parent` forks the parent's full
conversation into the (empty) shadow checkpoint via the same row-level copy
`/thread branch` uses (`thread_branch.clone_thread_checkpoints`), then soft-prunes it
(`agent_prune.build_pruned_replacements(mode="soft")`, shared with the
`/prune soft` command) so bulky web/file tool results are truncated to their
gist. It deliberately does not compact (the dream reflects on the real
dialogue; size control is the soft-prune). Seeding is best-effort: a copy
failure leaves the dream to reflect from memory alone. Because shadow threads
inherit their memory from this copy and their memory tools resolve to the
parent, the fresh-thread memory seed is suppressed for them
(`_thread_skip_memory_seed`).

---

### 4.1 Watchdog sweep (ticker sub-loop, `nymeria/core/watchdog_sweep.py`)

The **watchdog sweep** nudges Nymeria when active TODOs haven't been touched for a while. It runs as a supervisory sub-loop inside the Ticker, alongside trigger polling, TODO archival, the spawned-thread idle sweep, and the dream sweep: in slim that is the agent's in-process ticker (the API process), in Docker the `worker` container's ticker. There is no separate watchdog process, container, or `run.py` subcommand.

**History:** the watchdog started inside `NymeriaAgent.__init__` (duplicated per agent-building container), was extracted to a standalone thin-client process to fix that, and was finally folded into the ticker once the worker stopped constructing its own agent: the scheduler-vs-supervisor distinction is a loop boundary, not a process boundary. The sweep keeps its own enable flag, interval, and kill switches so the supervisory role stays legible.

**Flow:**
```
ticker sub-loop (every watchdog_interval_minutes)
    │
    ├─ detection (housekeeping executor):
    │     TodoManager.get_all_users_with_todos() / get_todos(user)
    │     filter: active + not recurring + scheduled_for not in future
    │            + updated_at older than todo_staleness_minutes
    │            + no run owed in the ticker's schedule index
    │     group stale TODOs by thread_id
    │
    └─ per thread (autonomous worker pool):
          TurnExecutor.astream  { _is_self_invoke, _trigger_override: "watchdog" }
          (slim: agent.astream in-process; Docker: relayed to the API's /chat,
          the single agent runtime)
          ↓
          the sweep publishes task_started/tool_call/.../task_completed to
          /autonomous/stream subscribers (task id watchdog-<thread_id>)
          ↓
          send_external_notifications(...) in-process
          → an off-frontend alert via the user's default notification
            profile (both runtimes hold the master secrets key). The
            POST /notifications/external endpoint remains available as the
            generic thin-client delivery surface.
```

**Modelling a deliberately idle TODO:** the two filters above are the supported exemptions, and they are the answer for a TODO that is waiting rather than wedged. A `recurrence`, or a `scheduled_for` in the future, takes the TODO out of the staleness check entirely. (Pair them: set `recurrence` together with a future `scheduled_for`. The ticker only fires from the schedule DB, so a recurrence without a schedule never fires; it only silences the watchdog.) Nothing else does: every `nym_todo` write advances `updated_at`, so "touching" a TODO (a notes rewrite, re-setting the same status) only resets the clock and buys one more alert. A long-lived watcher ("check the laundry every 45 minutes") is therefore best modelled as ONE self-rescheduling TODO that re-arms its own `scheduled_for` at the end of each run, not as an unscheduled parent plus a trail of scheduled children: the parent is stripped of its own exemption the moment it fires (`clear_todo_schedule` nulls `scheduled_for` while leaving it active), and nothing links children back to it.

**A scheduled run is the ticker's, not a forgotten item:** once a scheduled TODO's time passes it is judged on `updated_at` alone, so it would read as stale at the moment the ticker dispatches it (always after downtime, when the run was missed; in steady state for any one-shot set more than a staleness window ahead). The sweep therefore skips a TODO that still has a row in the schedule index: the row lives until the run ends, and it covers a missed run held for the owner's release. A TODO whose run ended without the agent closing it has no row and is nudged as before. Before 2026-12-10 the nudge and the TODO's own prompt both reached the thread and the agent handled one occurrence twice.

**Repeat nudges back off:** the nth nudge for one TODO requires `todo_staleness_minutes * 2**n` of quiet since its last touch, so a TODO that keeps being touched without changing status is alerted at 1x, 2x, 4x and so on (capped at 64x), instead of once per sweep forever. The count resets when the TODO's STATUS changes, when it is completed, or when it disappears; an `updated_at` advance alone does not reset it, because that is what a no-op touch produces. Note that `todo_staleness_minutes`, `watchdog_interval_minutes` and `watchdog_enabled` are all captured at construction: changing them through `PATCH /settings` reports `restart_required` and needs a restart of the process that hosts the sweep (in Docker, the worker).

**State:** The sweep keeps per-(user, todo_id) "last nudge time", "last-seen updated_at", last-seen status and repeat-nudge count in memory. Nudge eligibility resets naturally on the next cycle whenever `updated_at > last_seen`. A nudge turn that fails before producing any response retries next cycle, capped at 3 consecutive failures (then suppressed until the TODO is updated). State is lost on restart, which is fine: stale TODOs will simply re-nudge on the next cycle. Delivery counters surface in the worker heartbeat (`watchdog` key).

**Kill switches:** `NYMERIA_WATCHDOG_DISABLED=1` env var (re-read every cycle), or a `{data_dir}/flags/watchdog-off` file (persistent across restarts). `WATCHDOG_ENABLED=false` prevents the sub-loop from being constructed at all; slim's `--no-watchdog` flag sets the env kill switch.

**Tradeoff (accepted knowingly):** a dead worker also silences the staleness alarm about the work it is failing to do. The heartbeat healthchecks exist precisely to restart a wedged worker, and the watchdog never monitored services, only TODO `updated_at` age.

---

### 4.2 Docker Runtime Images

Docker Compose uses two Nymeria application image families instead of one
workstation image for every process:

- `nymeria-full:local` (`Dockerfile.full`) runs the API and worker. The API owns
  the Docker stack's `NymeriaAgent` runtime; the worker is a scheduler/trigger
  relay that POSTs autonomous turns to the API but currently shares the full
  image. These processes keep the Kali tools, browser runtime, and CLI-oriented
  environment that shell-capable tools may call.
- `nymeria-slim:local` (`Dockerfile.slim`) runs Discord, Telegram,
  Slack, and MCP. Those services are
  HTTP thin clients over the API and do not execute local agent tools, so they
  omit Kali packages, Playwright browsers, Node.js, Claude Code CLI, and
  dev/test dependencies. WhatsApp Cloud API and Microsoft Teams Bot Framework
  webhooks are hosted by the API service rather than separate bot
  containers.

Both images install the same runtime Python requirements so thin-client imports
stay simple; `requirements-dev.txt` is deliberately host/CI-only.

---

### 4.3 Event Bus & Autonomous Streaming (`nymeria/core/event_bus.py`)

The **EventBus** enables real-time streaming of autonomous task execution to connected frontend clients.

**Purpose:**
- Decouples the Ticker from frontend SSE connections
- Enables multiple simultaneous frontend clients
- Provides real-time insight into autonomous operations

**Architecture:**
```
Ticker / watchdog / trigger / self-invoke executes autonomous work
    ↓
publish_autonomous_event(type, thread_id, task_id, data)
    ↓
EventBus.publish()
    ↓
RedisEventBus publishes to Redis when Redis is enabled
    ↓
API container Redis subscriber receives the message and enqueues it locally
    ↓
/autonomous/stream SSE endpoint reads from queue → sends to frontend
    ↓
Desktop fetch stream parses frames and updates the active chat thread
```

**Event Types:**
| Event | When Published | Data |
|-------|---------------|------|
| `task_started` | TODO execution begins | `prompt`, `todo_id` |
| `thinking` | LLM reasoning | `content` |
| `tool_call_delta` | Model is preparing tool-call arguments | none |
| `tool_call` | Tool invocation | `id`, `name`, `args` |
| `tool_result` | Tool returns | `id`, `name`, `result` |
| `workspace_artifact` | Tool generated an attachable workspace file | `path`, `name`, `mime_type`, `size_bytes` |
| `tool_reload` | Tool registry was reloaded mid-turn | `tools`, `ttl`, `ttl_seconds`, `source`, `skill_name`, `reason` |
| `response` | Final response chunks | `content` |
| `context_attached` / `compacting` / `compacted` | Context-management progress | summary/progress fields |
| `iteration_limit` | Turn safety stop | limit and repeated-tool metadata; `resumable` marks a cap halt that `/continue` can re-drive |
| `turn_resumed` | A `/continue` re-drive of a halted turn started | `tool_call_offset` |
| `task_completed` | Execution finishes | `notify`, `content`, `summary` |

**Subscriber Management:**
- Per-subscriber `Queue` (maxsize=100)
- Non-blocking publish (drops if queue full)
- Subscribers identified by UUID
- Docker Compose Redis requires `REDIS_PASSWORD`; application containers connect through an authenticated `REDIS_URL`, and startup logs redact URL credentials
- Events logged when no subscribers are connected, when Redis receives a message, when the API enqueues/receives/yields a message, and when queues drop events
- High-volume events (`response`, `thinking`, `tool_call_delta`) log the first few chunks and then sample, so long runs remain debuggable without flooding logs

**SSE Endpoint (`/autonomous/stream`):**
```python
GET /autonomous/stream?user_id={user_id}&client_id={client_id}
Authorization: Bearer {key}
```
- Desktop and mobile open the stream with `fetch()` + `ReadableStream`, `Accept: text/event-stream`, Bearer auth headers, and a per-session `client_id`. The legacy `api_key` query parameter remains available for older EventSource-style clients.
- Sends heartbeat every 1 second when idle
- Filters events to the authenticated user unless an admin caller uses `X-Nymeria-Act-As`; `client_id` suppresses same-client sync echoes
- Unsubscribes on client disconnect
- Desktop and mobile reconnect accidental drops, stream ends, HTTP errors, and idle timeouts; on reconnect they refresh the current thread history/context and sync the thread list to catch missed events. Mobile also uses the Capacitor Network plugin to pause stream reconnects while offline and resume when connectivity returns.

---

### 5. Context Management (Auto-Compact)

Prevents context overflow by summarizing conversations when approaching token limits.

**Modes** (`CONTEXT_MANAGEMENT` setting):
- **`auto_compact`** (default): Intelligent summarization with memory persistence
- **`sliding_window`**: Legacy mode that removes old messages
- **`none`**: No automatic management

#### Auto-Compact (Default)

When token usage reaches the threshold (default: 80% of model's context limit):

```
1. Agent generates summary (already has full context - no re-sending)
2. Agent calls `memory_add(scope="global", ...)` for important persistent facts
3. All messages cleared from thread (RemoveMessage + a single
   compaction_marker HumanMessage so the router can still read messages[-1])
4. Pre-compact checkpoint rows pruned from the checkpointer via raw SQL
   (checkpoints + checkpoint_writes + orphan checkpoint_blobs) so
   /history calls don't keep paying to hydrate history nobody references
5. Summary injected as context for continuation
6. Agent continues where it left off (auto-compact) OR
   Summary attached to user's next message (manual /compact)
```

**Key Components:**
- `TokenTracker` (`token_tracker.py`): Tracks cumulative tokens per thread
- `CompactionManager` (`agent_compaction.py`): Owns compaction policy, summary generation, message clearing, and pending-summary state. `NymeriaAgent` delegates via `self._compaction`.
- `CheckpointCleaner` (`checkpoint_cleanup.py`): shared raw-SQL checkpoint deletion and pruning for SQLite/Postgres, used by compaction and thread deletion.
- Model limits and attachment modality checks are resolved from live model metadata when available, including bare OpenAI IDs routed through CLIProxy (`gpt-5.5` -> `openai/gpt-5.5`). Static fallbacks cover known long-context and multimodal families, and fallback capability matching is exact/snapshot-aware so distinct hyphenated variants do not inherit each other's capabilities.

See [compaction-and-checkpoints.md](../agent-systems/compaction-and-checkpoints.md) for the end-to-end flow, the display filter's `internal_type` branches (including the `compaction_marker` edge case), and a troubleshooting playbook.

**Configuration:**
```bash
CONTEXT_MANAGEMENT=auto_compact  # auto_compact, sliding_window, or none
COMPACT_THRESHOLD=0.8            # Trigger at 80% of context limit (0.05-0.95)
```

**Manual Compaction:**
- Chat: Send `/compact` command
- API: `POST /threads/{thread_id}/compact`
- CLI: `/compact` command

**Why Auto-Compact is Better:**
- Preserves important context via intelligent summarization
- Saves persistent facts to memory (survives across all threads)
- Agent explicitly lists files to read for continuity
- No abrupt loss of recent context

#### Sliding Window (Legacy)

Simple removal of oldest messages:
```bash
CONTEXT_MANAGEMENT=sliding_window
SLIDING_WINDOW_CYCLES=5  # Keep last 5 conversation cycles
```

---

### 6. BackupManager (`nymeria/core/backup.py`)

Safe file backup system for self-modification.

**Features:**
- Timestamped backups: `{filename}_{YYYYMMDD_HHMMSS}{ext}`
- Mirrors project directory structure
- Keeps max 10 backups per file
- Auto-cleanup of old backups
- Rollback capability

**Storage:** `data/backups/{relative_path_to_file}`

---

### 7. Tool System (`nymeria/tools/`)

Tools use the `@tool` decorator from `langchain_core.tools`. The system has three tiers:

| Tier | Count | Description |
|------|-------|-------------|
| **Seed (`SEED_TOOLS`)** | Current code-defined set | Seeds each user's editable `default_thread_tools`; on by default but user/thread-overridable (see pipeline below) |
| **Callable Thread Tools** | Dynamic | One per callable thread, generated by `tool_factory.py` |
| **Catalog (`CATALOG_TOOLS`)** | Current code-defined set | Bindable catalog: enabled per-thread or promoted into `default_thread_tools` |

**Core tools by category:**

| Category | Tools |
|----------|-------|
| Core System | bash_execute, file_read, file_write, file_edit, file_list, notify, slash_command |
| Profile & RAG | memory_add, memory_edit, memory_read, rag_search |
| TODO | nym_todo, nym_todo_delete, nym_todo_list |

Credential tools (`auth_inspect`, `auth_cleanup`, `auth_bindings`, `request_credential`), `consult`, `personality_set`, and the `web_search_*` providers are no longer seeded; they are opt-in catalog tools (the credential tools are bound on demand by the default-on `credential-management` Skill Kit).

**Callable thread tools** (generated by `agents/tool_factory.py`):
- Any thread marked `callable=True` becomes a tool (e.g., `ResearchAgent(task="...")`)
- Tools are synced via `agent.sync_agent_tools()` and added per-graph in `_build_graph_with_prompt()`

**Per-thread tool filtering pipeline:**
1. Start with the user's `default_thread_tools` if set, otherwise `SEED_TOOLS`.
2. Add callable-thread tools owned by the same user and in the caller's callable-team bubble (teams are isolated both directions; unteamed threads see only unteamed callables).
3. Remove any names in `ThreadConfig.disabled_tools`.
4. Add live `ThreadConfig.enabled_tools` and non-expired `temporary_tools`, including optional tools and MCP registry tools. A callable-thread name in these lists is skipped: callables bind only through step 2's team-scoped list.
5. Strip admin-only and developer-only tools when the calling user role is not allowed.
6. Add the synthetic `Skill(name)` meta-tool when thread or global skills are active.

See [Tools Reference](../agent-systems/tools.md) for detailed documentation.

---

### 8. Streaming Implementation

The agent has one streaming implementation: `NymeriaAgent.astream()`.

**`astream()` (Asynchronous)**
- Uses `graph.astream_events()` with `version="v2"`
- Delegates event conversion to `core/agent_streaming.py::GraphStreamProcessor`,
  which owns tool-start/tool-end events, provider reasoning/text chunk
  classification, inline `<think>` stripping, cancellation chunks, diagnostic
  counters, and model-end fallback emission. `astream()` remains the
  orchestrator for lock handling, input preparation, in-turn tool reloads,
  compaction, token tracking, and RAG indexing.
- The ReAct agent node has an async implementation that consumes the model via
  `llm_with_tools.astream()` and merges the chunks back into the final
  `AIMessage`. This is what makes `on_chat_model_stream` provider-token events
  available to regular chat and autonomous callers instead of batching one full
  response per LLM turn.
- Transient provider or transport failures are retried with exponential backoff
  only before a model chunk has been emitted, so visible streamed output and
  downstream tool side effects are not duplicated.
- Captures complete tool call information via `on_tool_start` events
- Returns tool calls with full arguments
- Used by FastAPI for SSE responses to desktop UI
- Scheduled TODOs, triggers, callable-thread execution, and spawned-thread dispatch use `core/stream_bridge.py`; local `stream_and_collect()` callers run through the same `core/turn_runner.py` as HTTP turns, retaining response collection, error propagation, iteration-limit bookkeeping and caller-specific publishing. Each chunk is buffered before the initiating worker receives it, and the runner waits for that worker callback before advancing the source. The CLI and remote worker executors use the API runner through HTTP. Sync callers share a process-local bridge event loop so concurrent callable threads do not create short-lived event loops. Async graph caches and provider SDK HTTP pools are keyed by their owning loop, so FastAPI-loop chat and bridge-loop callable calls do not share loop-bound transports.

**Why these stream modes?**

LangGraph's `stream_mode="messages"` doesn't include tool arguments in streaming chunks - only the tool name and ID are available until after execution. `astream_events` provides complete tool arguments:

- `astream_events`: `on_tool_start` event with complete input arguments

This enables the desktop UI to display tool call arguments in real time for both interactive and autonomous modes.

**Content Block Classification**

Anthropic models produce typed content blocks: `thinking` (internal reasoning), `text` (preamble/response), `tool_use`, `redacted_thinking`, and `signature`. OpenAI-compatible providers may also expose visible assistant text as bare string content blocks. `astream()` iterates content blocks in order and emits correctly typed SSE events:

- `thinking` blocks → `type: "thinking"` events (rendered as collapsible ThinkingBlock)
- `text` blocks and bare string blocks → `type: "response"` events (rendered as inline markdown)
- `tool_use` blocks → `type: "tool_call"` events (rendered as ToolCallCard)

For OpenRouter/OpenAI models (string content, no typed blocks), all text is emitted as `type: "response"` events. This includes pre-tool commentary/preamble, which should appear before the `tool_call` event rather than inside the thinking dropdown.

The `get_conversation_history()` method (used for page refresh/checkpoint rebuild) applies the same classification: it iterates through stored content blocks in order, preserving interleaved thinking between tool calls.

**Callable Thread Streaming**

Callable thread invocations stream supported agent events (including thinking, tool calls/results, workspace artifacts, tool reloads, and responses) to the event bus in real-time via `thread_agent_executor.py`, so the frontend can display callable thread activity as it happens. A callable call is a request (`core/thread_requests.py`): the callee's turn runs on a worker through the shared sync stream bridge loop rather than creating a fresh event loop per invocation, and its answer comes back through `reply_to_thread`. Async graph cache keys include the owning event loop, and `vendor/react_agent/providers.py` keeps Anthropic plus OpenAI-compatible HTTP pools loop-local. Parent→child invocations are tracked via `_active_callable_invocations` for cascading abort support only while the parent waits inline (`wait_seconds` or `wait_for_reply`); a request nobody waits on is the callee's own work and a parent `/stop` leaves it running. This dict is intentionally process-local  -  a restart kills all in-flight invocations, so an empty dict is the correct post-restart state.

---

### 9. Triggers (`nymeria/triggers/`)

Input interfaces and event-driven adapters that route messages to the agent:

**CLI** (`triggers/cli/`):
- Interactive terminal interface. Retired: it still works, but gets no new
  features or fixes; `nym`, the new terminal client, replaces it (install:
  [Quick start](QUICKSTART.md#terminal-client); source: `nymeria-cli/`)
- Rich formatting for responses
- Slash-command registry merges local interactive commands with backend global
  command proxies. Local commands include `/clear`, `/exit`,
  `/theme`, clipboard helpers, thread navigation, and chat-control flows such
  as `/compact`; global paths such as `/memory save`, `/tools list`, `/context`,
  `/status`, `/model`, `/settings`, `/env`, `/todos`, and `/notepad` execute
  through the backend command service.

**API** (`api.py`):
- FastAPI server with SSE streaming
- Bearer token authentication
- Low-coupling route slices are being extracted under `nymeria/api/routers/`
  while `triggers/api.py` remains the app factory and owns shared dependencies;
  extracted routers now include System, devices, workspace, RAG, user memory,
  user tool preferences, Skills, voice, Agent Threads, activity/notifications,
  TODO dashboard, autonomous stream, custom tools, classic tool
  discovery/default/callable routes, unified tools, MCP server management,
  settings/model catalog, thread config/callable-team routes, command routes,
  and Chat SSE.
- Key endpoints: `/chat` (SSE), `/commands`, `/commands/execute`, `/autonomous/stream`, `/threads`, `/todos`, `/tools`, `/agents/threads`, `/triggers`
- Thread metadata management: `PATCH /threads/{id}/metadata` syncs titles, pins, and platform across surfaces. It never changes a callable thread's `callable_name`; that goes through `PATCH /threads/{id}/config`, which rebuilds the tool registry.
- CRUD for threads, TODOs, custom tools, callable threads, and triggers
- Hot-reload settings via `PATCH /settings` (clears `@lru_cache`, rebuilds agent graphs)

**Shared SSE Consumer** (`sse_consumer.py`):
- `SSEEventHandler` protocol: platform handlers implement rendering callbacks
- `dispatch_event()` routes one event dict and returns the updated tool-call count
- `consume_sse_stream()` drives a full async event stream through the dispatcher
- `parse_attach_paths()` extracts `[attach:/path]` tags from tool output
- Centralises flush-before-status discipline, tool counting, and field extraction

**Shared Bot Helpers** (`bot_helpers.py`):
- Bot-neutral formatting for token counts and context usage bars
- Shared bot formatting and identity helpers; global slash-command metadata and execution live in `core/command_service.py`
- Cached platform-user resolution for thin clients that resolve linked platform identities through the API

**Discord Bot** (`discord_bot.py`):
- Gateway (WebSocket) or webhook mode
- Configurable respond mode: `mention` (only @Nymeria) or `all`

**Slack Bot** (`slack_bot.py`):
- Socket Mode thin client using Slack Bolt
- DMs always respond; channels respond to app mentions by default
- Supports linked-user enforcement, chat-app bind codes, thread-aware replies, and SSE streaming through the API

**WhatsApp Bot** (`api/routers/whatsapp_bot.py`, `whatsapp_bot.py`):
- API-hosted WhatsApp Business Cloud webhook client; no standalone polling process
- Handles Meta webhook challenge/signature verification and sends replies through the Graph messages endpoint
- Supports linked-user enforcement, chat-app bind codes, inbound dedupe, direct-chat thread IDs, and SSE streaming through the in-process agent

**Microsoft Teams Bot** (`api/routers/teams_bot.py`, `teams_bot.py`):
- API-hosted Teams Bot Framework webhook client; no standalone polling process
- Validates Bot Framework bearer tokens when enabled and replies through the Bot Connector REST API
- Supports linked-user enforcement, chat-app bind codes, mention-gated group/channel routing, native Teams thread IDs, inbound dedupe, and SSE streaming through the in-process agent

**Event-Driven Trigger Sources** (`triggers/sources/`):
- `base.py`  -  Abstract `BaseTriggerSource` with rich metadata (category, icon, setup_guide, template_variables, example_config, requires_auth, get_sample_event())
- `webhook_source.py`  -  Push-based incoming webhook with file-backed queue persistence
- `outlook_email_source.py`  -  Polls Outlook inbox via Graph API, supports sender/subject/importance filters
- `rss_source.py`  -  Polls RSS/Atom feeds, deduplicates via rolling seen_ids window
- `http_poll_source.py`  -  Generic URL monitoring with change/status/contains/always fire modes
- `slack_source.py`  -  Polls Slack conversations.history API for new channel messages
- `teams_source.py`  -  Polls Microsoft Graph API for Teams channel messages
- Sources auto-register via `register_source()` and are discovered by `list_sources()`
- Managed by `core/trigger_manager.py` which coordinates source lifecycle, health tracking (healthy/degraded/failing with exponential backoff), condition filtering (AND logic), and execution history logging

---

### 10. Configuration (`nymeria/config/`)

- `settings.py`: Pydantic settings from environment variables
- `soul.md`: System prompt defining Nymeria's personality and capabilities
- `self_agent_prompt.md`: Specialized prompt for self-modification flows

---

## Delegated Execution: `/orchestrate`

`/orchestrate` turns a regular thread into a long-running, structured-work
mode. It is a command-specific chat-stream lifecycle that binds an internal
Skill Kit as part of its setup, then rewrites the user's message into a
kickoff prompt the agent acts on.

| | `/orchestrate` (delegated) |
|---|---|
| User's thread X is the… | **orchestrator** |
| Helper thread is the… | **worker** (forked from X via `branch_thread`) |
| Owns the task list | X |
| Authority to mark "done" | X (self-managed) |
| Helper lifetime | `temporary` (idle-deletes) |
| Persisted state | None  -  agent self-manages via `nym_todo` |

### `/orchestrate`  -  prompt-driven delegation

- Implementation: a single SKILL.md (`nymeria/skills_bundled/orchestrate/`)
  plus the slash-command intercept in `api/routers/chat.py`.
- Required tools bound on activation: `spawn_thread`, `nym_todo`,
  `nym_todo_list`, `nym_todo_delete`, `tool_search`.
- Workers are spawned via `spawn_thread(mode="branched",
  ttl_hours=24)` so they inherit X's context up to the spawn point and
  idle-delete when the objective is finished.
- No framework enforcement  -  the orchestrator persona in the kit body tells
  the agent how to decompose, delegate, and judge. Extensible to a swarm
  (multiple parallel workers) for free, since `spawn_thread` doesn't cap it.

A second, supervised mode (`/goal`) once sat beside this one: a worker
thread that structurally could not mark its own tasks done, with the
authority held by a separately spawned supervisor thread. It was deleted in
2026-08 after three months dead in production, since `/orchestrate` already
covers the capability on generic primitives. The reinvention is tracked as
backlog #269, and the deleted code remains recoverable from repo history.

### Slash-command-activates-skill

User-facing skills and Skill Kits also use this pattern through fixed
`/skill <name>` and `/kit <name>` chat-stream commands. Module-level helpers on
`command_service.py`:

```python
activate_skill_kit(*, agent, thread_id, user_id, skill_name, reason, ttl_override=None)
    # → resolve required_skills one level (strict: a missing one aborts)
    # → bind_tools_for_thread(kit + nested kits' required_tools,
    #     ttl_override or kit.tool_ttl, source="slash_command")
    # → then adds to ThreadConfig.enabled_skills (bound tools rolled back
    #     if that write fails)
    # → legacy rebuild mode only: graph rebuild queued via
    #     agent._pending_tool_reload

deactivate_skill_kit(*, agent, thread_id, user_id, skill_name)
    # → removes from enabled_skills, evicts bound tools from temporary_tools
```

`/skill` activates markdown-only skills and prepends the SKILL.md body to the
current model turn. `/kit` activates Skill Kits, optionally accepts a TTL
override, binds required tools, and prepends the kit body to the same turn. The
command registry exposes `/skills` for listing, showing, and deactivating
visible skills. The chat-stream intercept (`api/routers/chat.py`) still calls
the same helpers for `/orchestrate`, whose bundled kit opts out of
user-facing activation with `metadata.nymeria.internal: true`. See [Agent
Skills](../agent-systems/skills.md#slash-command-activation).

### Key files

| Concern | File |
|---|---|
| Orchestrator kit | `nymeria/skills_bundled/orchestrate/SKILL.md` |
| Slash-command registration | `nymeria/core/command_service.py::_register_defaults` (applies the `nymeria/core/registry_defaults.py` catalog) |
| Slash-command activation helpers | `nymeria/core/command_service.py::activate_skill_kit` / `deactivate_skill_kit` |
| Chat-stream intercept | `nymeria/api/routers/chat.py` |
| `spawn_thread` modes (`branched`, `temporary`) | `nymeria/tools/spawn_thread.py` |
| Idle-sweep for temporary threads | `nymeria/core/ticker.py::_maybe_submit_spawn_sweep` |

---

## Data Flow

### Standard Conversation

1. User sends message via a frontend, bot, CLI, MCP client, or REST API
2. NymeriaAgent receives message
3. Time context injected (example): `[Time: Thursday, February 18, 2026 at 05:42 PM (America/New_York)]`
4. User memories loaded and formatted into system prompt
5. Message wrapped in `HumanMessage` and sent to graph
6. LLM decides: respond directly OR call tools
7. If tools needed: execute tools, truncate oversized tool results, then feed results back to LLM
8. HTTP/API primitive tool calls append redacted audit events when `AUDIT_LOG_ENABLED=true`
9. Loop until LLM generates final response, hits the turn tool-call budget, or repeats the same tool call/result 5 times in a row
10. State saved through the configured LangGraph checkpointer for conversation continuity
11. Response returned to user

### Memory Injection

User memories are NOT recalled via tool calls. They're automatically included in the system prompt:

```
System Prompt = soul.md content

---
## User Memories

### Communication Preferences
- tone: casual and friendly
- verbosity: concise, bullet points

### Known Facts
- name: Alex
- occupation: Software engineer
- current_project: Building Nymeria
```

The LLM naturally uses these memories without explicit retrieval.

### RAG (Semantic Conversation Recall)

`MemoryIndex` (`core/memory_index.py`) provides per-user semantic search over indexed conversation turns, profile memories, completed TODO outcomes, and tool results. Storage is per-user SQLite at `data/users/{user_id}/memory.db` using sqlite-vec plus FTS5. The embedder is configurable: `EMBEDDING_PROVIDER` is `openai` (any OpenAI-compatible endpoint incl. Voyage), native `cohere`/`gemini`, or in-process `local` (sentence-transformers); `EMBEDDING_MODEL` / `EMBEDDING_DIMENSIONS` default to `text-embedding-3-small` at 1536 dims. Every read and write is scoped by `user_id` on top of the separate per-user DB, so one user's agent can never retrieve another user's chunks. Changing the embedder or its dimensions needs a re-embed (`nymeria reembed`).

Conversation indexing is **automatic** as of 2026-04 (`opt_in.rag_enabled` defaults to `True`; existing profiles are migrated once via the `opt_in.rag_migrated` watermark). Four hook points keep the index in sync with thread state:

| Hook | Where | Function |
|------|-------|----------|
| Per turn | After every chat turn | `Agent._index_conversation_turn` |
| Pre-compact | Before manual `/compact`, async + sync auto-compact | `Agent._pre_trim_memory_flush` |
| Pre-clear | Before `POST /threads/{id}/clear` deletes checkpoints | `Agent._pre_trim_memory_flush` |
| Delete cleanup | During the full `DELETE /threads/{id}` cascade | `MemoryIndex.delete_by_thread` plus thread-bound resource cleanup |

Agents query the index via the `rag_search` tool. When retrieved chunks are inserted into hidden prompt context, they are marked as untrusted reference data and rendered as JSONL records so stored conversation text is not interpreted as new instructions. Users can opt out at any time via the RAG settings API or frontend settings UI; the migration watermark prevents re-flipping.

Retrieval runs in one of two modes (`RAG_RETRIEVAL_MODE`, per-user overridable): `hybrid` (BM25 + vector, the robust default, so a weak or misconfigured embedder still returns useful results) or `vector` (vector-only, slightly higher quality with a strong embedder but empty if embeddings fail). An optional reranker (`RAG_RERANK_PROVIDER`: the background model, a managed API such as Voyage/Cohere/ZeroEntropy, or a local cross-encoder) reorders the candidates before truncation; it is off by default since it adds latency. Tool results are embedded by default (`RAG_EMBED_TOOL_RESULTS`) as their own retrievable chunks and hard-deduped at ingest. RAG is per-user: each account controls its own enable flag, content types, retrieval mode, reranker on/off, and result count via Settings > RAG, the per-user RAG settings API, or the `rag_settings` tool, while the embedder and reranker engine are server-wide admin settings.

---

## Persistence

Thread deletion is a hard cascade. `DELETE /threads/{id}` removes conversation
checkpoints, metadata, config, notepad content, RAG chunks, TODOs and schedule
rows, triggers and execution logs, chat-app bindings, bind codes, owner rows,
activity entries, notifications, and FCM thread filters. User/account-level
resources such as platform identities, registered Telegram bots, profile
memories, skills, and custom tools are preserved.

### Conversation Storage

Conversation state is stored per `thread_id` through LangGraph's checkpointer
system. The configured `DATABASE_BACKEND` selects the durable store:
- Local/default mode uses SQLite at `data/nymeria.db`.
- Docker mode sets `DATABASE_BACKEND=postgres` and stores checkpoints in the
  `nymeria-postgres` service via `POSTGRES_URI`.
- `memory` mode is available for non-persistent test or throwaway runs.

In all durable modes:
- Each thread is an isolated conversation
- **Survives application restarts** (true persistence, not in-memory)
- Auto-compact summarizes at the configured threshold, defaulting to 80% context (or legacy sliding window keeps last N cycles)

**Shared SQLite saver architecture:**
- `vendor/react_agent/graph.py` keeps one process-wide `SqliteSaver` and
  SQLite connection per database path.
- `AsyncCheckpointSaverWrapper` wraps that same sync saver and exposes both sync
  methods (`get_tuple`, `put`, `put_writes`) and async methods (`aget_tuple`,
  `aput`, `aput_writes`) by running sync operations in a thread executor.
- `create_checkpointer()` returns the wrapper for both `sqlite` and
  `sqlite_async`, so `chat()` and `astream()` use the same saver instance and
  serialization path. WAL mode still provides concurrent SQLite access.

Nymeria intentionally does not mix LangGraph's upstream `SqliteSaver` and
`AsyncSqliteSaver` for the same SQLite checkpoint database. Earlier mixed-saver
experiments could write checkpoints or pending writes that the other execution
path did not reliably rehydrate, which surfaced as missing history or stale
thread state when a conversation moved between sync chat, API streaming,
scheduled TODOs, triggers, callable threads, and spawned threads.

**PostgreSQL checkpointer architecture:**
- Docker compose provisions `postgres:15-alpine` as `nymeria-postgres`.
- All app services use `DATABASE_BACKEND=postgres` and a shared
  `POSTGRES_URI` pointing at that container.
- `vendor/react_agent/graph.py` maintains one process-wide
  `psycopg_pool.ConnectionPool` per URI (bounded by
  `POSTGRES_POOL_MIN_SIZE`/`POSTGRES_POOL_MAX_SIZE`, checkout-time liveness
  checks so connections that died in a Postgres restart or idle timeout are
  replaced automatically) and runs `PostgresSaver.setup()` once per process.
  Each graph build gets its own lightweight `PostgresSaver` over that shared
  pool, wrapped in `AsyncCheckpointSaverWrapper` so sync and async agent
  paths use the same checkpoint tables through the same adapter logic as
  SQLite. Graphs therefore never own connections: evicting or rebuilding a
  cached graph releases nothing, and total connection use stays bounded
  regardless of graph-cache churn.

The local implementation details live in `nymeria/vendor/react_agent/graph.py`
and `nymeria/core/checkpointer_config.py`.

### Scheduled TODO Storage

SQLite stores scheduled TODOs for autonomous execution:
- Located at `data/todo_schedule.db` (managed by `TodoScheduleDB`)
- Scheduled TODOs survive application restarts
- Missed scheduled TODOs are recovered on startup
- `scheduled_todos` schema: todo_id, user_id, thread_id, scheduled_for, task_preview, created_at
- `active_todo_executions` tracks TODOs currently owned by a ticker worker so API edit/complete/delete requests can return `409 Conflict` while a run is in progress. Markers older than 24 hours are treated as stale crash leftovers and removed automatically.

Completed TODO retention is handled by the ticker against `data/todos/{user_id}.json`. Items whose status is `done` and whose `updated_at` is older than `TODO_AUTO_ARCHIVE_DAYS` (default 7) are removed from the active TODO list during hourly cleanup; there is no separate TODO archive table or file.

Legacy `data/tasks.db` files from older installs are ignored by the current runtime.

### Thread Metadata

Server-authoritative thread metadata replaces frontend-only localStorage titles:
- Location: `data/thread_metadata/{user_id}.json`
- Contains: per-thread title, title_source, pinned state, platform, timestamps
- Title sources: `"auto"` (generated from first message), `"user"` (manual rename), `"callable"` (synced from callable_name)
- Platform detection: stored in metadata (e.g., `"desktop"`, `"callable"`, `"discord"`, `"telegram"`) rather than inferred from thread ID prefixes
- Thread-safe with a per-user `KeyedRLockMap` lock
- A file that does not load is repaired row by row, its original preserved in `quarantine/` before any rewrite; one that cannot be read refuses writes (#401)
- All trigger sources (API, Discord, webhooks) create metadata entries on first message

### User Profiles

JSON files store user memories:
- Location: `data/users/{user_id}/profile.json`
- Thread-safe with atomic file operations guarded by a per-user `KeyedRLockMap` lock
- Contains: memories, personality_overrides, timestamps
- A corrupt file is salvaged into `quarantine/`, never overwritten by a fresh profile (#400)
- Prompt injection guard: profile memories and personality overrides are injected into prompts as explicitly untrusted JSONL records, not Markdown instructions.

### Audit Logs

Tool executions logged to JSONL:
- Location: `data/logs/audit_YYYYMMDD.jsonl`
- Contains: timestamp, tool name, arguments, result

### Backups

Self-modification backups:
- Location: `data/backups/`
- Max 10 backups per file
- Mirrors source directory structure

---

## Graph Caching

NymeriaAgent caches one compiled graph per (user, thread): every thread,
including one with no thread config, builds and caches its own graph, so the
LLM config baked into it (fallback callbacks, prompt-cache key, the active
fallback candidate) is that thread's alone. Async graphs are also keyed by
the owning event loop. Each entry stores a freshness hash next to the graph;
a lookup whose hash differs rebuilds. The hash folds:
- The owner's role (admin-only and developer-only tools are gated at build)
- Default tool preferences and the active skill set
- Thread configuration (custom instructions, system prompt, enabled/disabled
  and temporary tools, skills, LLM overrides)
- Memories, personality overrides and active TODOs, only for a thread that
  injects them into its prompt

When any of these change, the graph is automatically rebuilt with the updated
system prompt and tool set; a thread-config change or a fallback hold evicts
the thread's entry directly. The cache is LRU, 50 entries per cache (sync and
async separately).

```python
# Internal cache structure
self._user_graphs: Dict[tuple, tuple] = {}
# (user_id, thread_id) -> (freshness_hash, graph)
self._async_user_graphs: Dict[tuple, tuple] = {}
# (loop_id, user_id, thread_id) -> (freshness_hash, graph)
```

---

## Owned Runtime Fork

Nymeria's LangGraph ReAct runtime lives at `nymeria/vendor/react_agent/`. The
path is kept for import stability, but this package is an owned fork, not a
drop-in upstream mirror. It provides:
- Zero external source-path dependencies (no need to configure `LANGGRAPH_PATH`)
- Consistent behavior across all installations
- Easier, consistent deployment
- Nymeria-specific provider, checkpoint, timeout, tool-reload, and reasoning
  streaming behavior

The package includes config, state management, tool registry, LLM providers,
nodes, and graph construction. See
`nymeria/vendor/react_agent/README.md` for the fork ownership and sync policy.

---

## Dependencies

| Package | Purpose |
|---------|---------|
| **LangGraph** | ReAct agent framework |
| **LangChain** | Tool abstractions, message types |
| **FastAPI** | REST API server |
| **langgraph-checkpoint-sqlite** | Conversation persistence |
| **Pydantic** | Settings and validation |
| **httpx** | HTTP client for Perplexity API |
