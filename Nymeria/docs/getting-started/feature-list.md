# NymeriaOS  -  Complete Feature List

Comprehensive feature inventory for comparison with other AI agent platforms.

---

## 1. Callable Threads (Agent-to-Agent Orchestration)

The core differentiating feature. Any conversation thread can be made "callable", turning it into a tool that other threads can invoke. This enables stateful, multi-agent orchestration where each agent maintains its own persistent conversation history, knowledge, tools, and personality.

### How It Works
- **Any thread becomes a tool**  -  Set `callable=True` on any thread, and it appears as `thread_name(task, wait_seconds=0, scheduled_for=None, if_busy="queue")` in the tool lists of your other threads in the same callable-team bubble. Each call is a request: a receipt now, the thread's `reply_to_thread` answer later
- **Fully stateful**  -  Each callable thread has its own persistent conversation history (SQLite/PostgreSQL checkpoints). When invoked again, it remembers everything from previous calls
- **Independent configuration**  -  Each thread has its own system prompt, tools, LLM model, skills, and iteration limits
- **Hierarchical invocation**  -  Threads can call other threads, forming multi-level agent hierarchies (`spawn_thread` chains are capped at depth 3)
- **Deadlock-free calls**  -  A callable call is a non-blocking request; a self-call is refused, and an inline wait on a thread that is itself waiting on you returns a status instead of blocking. The `nym.thread` ask verb, which does block, keeps a BFS ancestry check

### Per-Thread Configuration
- **System prompt**: Append instructions to base prompt (5000 chars) OR replace entirely (50,000 chars)
- **Tool set**: Enable/disable any tools per thread; each agent has only what it needs
- **LLM model**: Different threads can use different models and providers (e.g., Opus for reasoning, Haiku for fast tasks)
- **Extended thinking**: Per-thread reasoning effort (off, on, low, medium, high)
- **Skills**: Per-thread skill enablement/disablement
- **Dreaming** (EXPERIMENTAL, untested; for dependable self-improvement use a recurring TODO instead): Per-thread opt-in self-reflection that runs in a temporary shadow thread with a strict memory/TODO/instructions/skills tool policy. Fires automatically when a thread goes idle (gated on interval, idle time, and turns since the last dream) or on demand via the dream endpoint
- **Turn safety**: 500 main-agent tool calls, 300 default callable tool calls, configurable callables up to 1000, plus repeated tool/result loop detection
- **Profile injection**: Toggle whether user memories and TODOs appear in this thread's prompt

### Thread Spawning
- Threads can dynamically create new callable threads via `spawn_thread` tool
- Created with full config: title, instructions, tools, LLM model, skills, initial message
- Rate-limited: 10 spawns/hour per parent, max depth 3
- Initial message support: the first prompt is a request; the spawner gets a receipt at once, or waits inline with `wait_seconds`
- Only the spawning parent can delete spawned threads

### Learning & Improvement
Each thread improves as it's used through two knowledge systems:
- **Notepad** (thread-local)  -  Persistent markdown scratchpad (`THREAD_MEMORY_CHAR_LIMIT`, default 42000 chars, per-thread overridable) that survives context compaction. The agent writes findings, decisions, project state, and strategy. Re-injected into the conversation context after every compaction. Acts as the thread's isolated, evolving knowledge base.
- **Profile** (shared)  -  Key-value store shared across ALL threads (`GLOBAL_MEMORY_CHAR_LIMIT`, default 22000 chars in total, is the size control; `MEMORY_VALUE_MAX_CHARS`, default 1000 chars per value; `MEMORY_MAX_ENTRIES`, default 1000 entries). Contains universal facts about the user: name, preferences, API keys, communication style. Every thread sees this context.

### Concurrency & Safety
- **Per-thread locking**  -  `ThreadLockManager` prevents concurrent access to the same thread
- **Cascading abort**  -  Aborting a parent also aborts the child threads it is waiting on inline; a request nobody waits on keeps running as the child's own work
- **Callback isolation**  -  Child thread LLM tokens don't leak into parent's event stream
- **Parent-child tracking**  -  Active invocations registered for abort cascade and hierarchy queries

---

## 2. Persistent Memory & Learning

NymeriaOS threads don't just respond  -  they learn. Three interconnected systems ensure nothing is forgotten and every thread improves with use.

### Profile (Shared Knowledge Base)
- **Scope**: Global  -  shared across ALL threads for a user
- **Purpose**: Universal facts (name, role, preferences, API keys, communication style)
- **Auto-injected**: Into every thread's conversation context as a `memory_read` exchange (configurable per-thread)
- **Tools**: `memory_add(scope="global", ...)`, `memory_edit(scope="global", ...)`, `memory_read(scope="global", ...)`, `personality_set`
- **Limits**: configurable; defaults 22000-char aggregate budget (`GLOBAL_MEMORY_CHAR_LIMIT`), 1000 chars per value (`MEMORY_VALUE_MAX_CHARS`), 1000 memories (`MEMORY_MAX_ENTRIES`)

### Notepad (Per-Thread Knowledge Base)
- **Scope**: Thread-local  -  isolated to one conversation
- **Purpose**: Thread-specific state: project context, decisions, findings, strategy, file paths
- **Survives compaction**: Automatically re-injected after context summarization
- **Tools**: `memory_add(scope="thread", ...)`, `memory_edit(scope="thread", ...)`, `memory_read(scope="thread", ...)` (same unified verbs as profile, just `scope="thread"`)
- **Limit**: `THREAD_MEMORY_CHAR_LIMIT` (default 42000 chars), per-thread overridable
- **Used by autonomous tasks**: Ticker reads notepad for context continuity

### Team Memory (Shared Across a Callable Team)
- **Scope**: Team  -  key-value facts shared by every thread in a callable team
- **Purpose**: Shared operating facts (endpoints, conventions, division of labor) plus the team's identity: the full read renders the team name, description, and teammate roster
- **Loaded at session start**: Teamed threads get a third `memory_read(scope="team")` in their memory seed and after every compaction
- **Tools**: the same unified verbs with `scope="team"`; editable by the operator from the desktop team settings modal or the `/thread-teams/{id}/memories` REST routes
- **Limits**: its own aggregate budget, `TEAM_MEMORY_CHAR_LIMIT` (default 32000 chars), plus the global entry-count and per-value caps, all applied per team

### RAG (Nothing Gets Forgotten)
- **Every conversation turn is indexed**  -  User message + AI response pairs embedded into per-user vector store after each turn
- **Pre-compaction flush**  -  Before context is trimmed, all messages are defensively written to RAG
- **Hybrid or vector-only retrieval**  -  Reciprocal Rank Fusion of sqlite-vec vector similarity + FTS5 BM25 (hybrid, the robust default) or vector-only, chosen per user; optional date-anchor bias (the `rag_search` `around` argument)
- **Optional reranker**  -  LLM listwise, a managed API (Voyage / Cohere / ZeroEntropy), or a local cross-encoder; off by default, toggled per user
- **Four chunk types**: `conversation`, `memory`, `todo`, `tool`  -  each toggleable per user; tool results are embedded by default
- **Embedding (configurable)**: `EMBEDDING_PROVIDER` openai-compatible (incl. Voyage), native Cohere/Gemini, or in-process local; `EMBEDDING_MODEL` / `EMBEDDING_DIMENSIONS` (default `text-embedding-3-small`, 1536 dims), BM25-only fallback if unavailable
- **Sentence-aware chunking**: 400-token chunks with 80-token overlap
- **Per-user isolation**: Separate vector stores per user
- **Search tool**: `rag_search` lets the agent query past context on demand

### The Learning Loop
```
User input → Agent responds (with profile + notepad context)
    → Conversation turn indexed in RAG
    → Agent saves universal facts to profile (shared)
    → Agent saves thread-specific context to notepad (local)
    → [Context limit reached] → Summary generated → RAG flush → Notepad re-injected
    → Agent continues with full knowledge
```

---

## 3. Dynamic Self-Customization

NymeriaOS adapts its capabilities at runtime without code changes. The agent discovers, installs, and enables tools and skills on the fly.

### User-Defined Default Tools
- Users configure their personal default tool set via the desktop UI, the `/tools defaults` commands, or API (`GET/PUT/DELETE /tools/defaults`)
- New threads inherit this personalized baseline automatically
- Core tools always available; optional tools curated per user preference

### Runtime Capability Expansion (focused kits)
- **Routing**: there is no router skill; each default-on kit's description says when to load it and its body hands off to its neighbours (the default-on set is the guidance skill `nymeria-resources` plus the management kits below, `trigger-management`, `hook-management`, `callable-thread-builder`, `workflow-authoring`, `browser-control`, and the `email-management` family parent; full list: `DEFAULT_GLOBAL_SKILLS`)
- **Search/Build** (`tool-management` kit)  -  `tool_search` finds tools by keyword/category, `tool_manage` activates, disables, prunes, and inspects optional tools per-thread with flexible TTL (`Nm`, `Nh`, `Nd`, `Nw`, or `never`), `tool_create` publishes reusable HTTP or Python helper tools, and `api_discover`/`http_request` probe and call documented API endpoints
- **MCP** (`mcp-management` kit)  -  `manage_mcp` searches, previews, installs, inspects, and same-turn enables discovered MCP tools
- **Skills/Skill Kits** (`skill-management` kit)  -  `skill_manage` lists, searches, installs, enables, disables, prunes, and inspects Agent Skills; `skill_write` writes full SKILL.md packages; `skill_edit` edits existing SKILL.md metadata/body/tool bindings
- **Credentials** (`credential-management` kit)  -  binds `auth_inspect`, `auth_cleanup`, `auth_bindings`, `auth_test`, `auth_write`, `request_credential`, and the three `chrome_*_login` handoff tools on activation (these moved out of the always-on seed set into this default-on kit)

### In-Turn Hot-Loading
- **Dynamic binding (default)**  -  A tool enabled mid-turn, or bound by a Skill Kit, is callable on the next model step with no rebuild
- **Mid-stream graph rebuild (legacy mode, `DYNAMIC_TOOL_BINDING=false`)**  -  Enable a tool and use it in the same turn (up to 3 reloads per turn)
- Agent calls `tool_manage(action="enable")` → graph ends → fresh graph compiled with new tool → agent continues in same SSE stream
- Skill Kit activation uses the same path when `metadata.nymeria.required_tools` declares required tool schemas
- `skill_write`, `skill_edit`, `skill_manage`, and `manage_mcp(action="install")` use reload metadata to refresh the right schemas/indexes in the same turn
- **Sliding renewal**  -  Re-enabling refreshes expiry; promoting to permanent upgrades classification
- **Lazy eviction**  -  Expired TTL tools filtered at graph-build time, no background scheduler

### MCP Server Discovery & Installation
- **`manage_mcp`**  -  Search official MCP registry + Smithery, preview install plans, install from Claude Desktop JSON/bare command/HTTP URL/registry ID, and inspect installed servers
- Auto-discovers tools, namespaces as `mcp__<server>__<tool>`, and enables them in the same turn when requested

### Skill Discovery & Installation
- **`skill_manage`**  -  List/search installed + Anthropic marketplace skills, install bundles, and enable/disable them per-thread
- **Security scanning**  -  Detects curl|bash pipes, rm -rf, eval base64, fork bombs before install
- **Progressive disclosure**  -  Only name + description loaded; full body on activation
- **Skill Kits**  -  Skills may declare exact NymeriaOS `required_tools`; activation strictly binds them with TTL
- **Self-improve guidance skill**  -  Bundled, binds no tools, seeded into user global skills by default; users can untick "Enable globally" while generated Skill Kits activate only on the current thread unless explicitly made global
- **`skill_write` / `skill_edit`**  -  Validated agent-facing writer/editor for generated Skill packages; strict dependency checks, user scope by default, global scope admin-only
- **Per-thread control**  -  Enable/disable skills per thread; three install scopes (user > global > bundled) plus per-thread enablement

---

## 4. Core Agent Architecture

### LangGraph ReAct Agent
- **Reasoning + Acting loop**  -  LangGraph-based ReAct pattern with higher tool-call budgets (default 500 main, 300 callable, configurable callables up to 1000) and exact repeated tool/result loop detection
- **Per-thread graph compilation**  -  One graph compiled per user and thread (every thread, configured or not), rebuilt when its memories, tool set, role or thread config change; LRU-cached (max 50 entries)
- **Dynamic tool binding**  -  Tools resolved at graph-build time from core + optional + callable + MCP + skill sources
- **Multi-provider LLM support**  -  Anthropic (native) plus OpenAI, OpenRouter, xAI, Gemini, Groq, DeepSeek, Mistral, local/self-hosted runtimes, and other OpenAI-compatible providers via a registry-backed adapter and live model-list endpoints
- **Extended thinking**  -  Configurable reasoning effort (off, on, low, medium, high) with thinking block visualization
- **Model hot-switching**  -  Change model per-thread or globally at runtime without restart. `/model <name>` checks the name against the live model list of the provider it will run on (capitals and another provider's spelling of the same model are fixed for you) and refuses an off-list id with near-matches; `--force` writes it anyway, and a provider that exposes no list writes without the check
- **Cross-thread @mentions**  -  Prefix a chat message with `@ThreadName`,
  `@CallableName`, or `@"Thread With Spaces"` to route that turn to another
  owned thread while streaming the response in the current client view with a
  visible reference line like `Response from <thread>`. Routed turns preserve
  the normal thinking, preamble, tool-call, tool-result, artifact, and final
  response rendering pipeline. The target thread owns the persisted checkpoint
  history.

### Streaming (SSE)
- **Real-time SSE** for chat, autonomous tasks, and trigger executions
- **Chat events**: `thinking`, `tool_call`, `tool_result`, `workspace_artifact`, `dispatched`, `response`, `context_attached`, `compacted`, `tool_reload`, `queued`, `iteration_limit`, `error`, `done`
- **Ordered assistant steps**: visible pre-tool commentary streams and rehydrates as `response` steps before the matching `tool_call`, separate from hidden/expanded thinking blocks
- **Autonomous events**: `task_started`, `thinking`, `tool_call`, `tool_result`, `workspace_artifact`, `response`, `task_completed`, `webhook_message`

### Context Management
- **Auto-compaction** (default)  -  Automatic summarization at a configurable model-window threshold (default 80%)
- **Manual compaction with optional steering**  -  `/compact` (alias `/compress`) on demand; an optional focus instruction (`/compact keep the auth decisions and failing test names`) biases what the summary emphasizes without dropping any required section or memory write. Also exposed on the compact REST endpoint, the MCP `chat` tool (send the `/compact` line as a message), and the Telegram/Discord bots
- **In-context summarization**  -  Agent generates its own summary, no separate LLM call
- **Pre-compaction RAG flush**  -  All messages indexed before trimming (nothing lost)
- **Checkpoint pruning**  -  Old checkpoint rows cleaned up after compaction
- **Notepad re-injection**  -  Thread knowledge base re-attached after compaction
- **Token tracking**  -  Context stats exposed via API: token count, percentage, compaction count

### Concurrency
- **Per-thread locking**  -  Non-blocking acquisition with timeout and lock holder metadata
- **Queued execution**  -  Busy threads return "queued" events with wait duration
- **Explicit cancellation**  -  `/stop` and `POST /threads/{id}/stop` cancel active work on a thread
- **Continue after an iteration limit**  -  a turn that stops at its tool-call budget halts cleanly after the batch it was running, and `/continue` re-drives it from the executed tool results with a fresh safety window, adding no message to the conversation (it was `/resume` until December 2026; `/resume` now opens another thread)

---

## 5. Tool System (1,200+ Tools)

### Core Tools (Always Loaded)

| Category | Tools |
|----------|-------|
| **Files** | `file_read`, `file_write` (broad write access by default; optional `NYMERIA_CONFINE_FILE_TO_WORKSPACE=true`) |
| **Shell** | `bash_execute` (backend shell execution, bounded by deployment and tool policy) |
| **Web** | `web_search_perplexity` (Perplexity, 3 depth levels; opt-in) |
| **Multi-Model** | `consult` (Gemini second opinion) |
| **Memory** | `memory_add`, `memory_edit`, `memory_read` (each takes `scope="global"` for profile, `scope="thread"` for notepad, or `scope="team"` for the shared callable-team registry), `personality_set`, `rag_search` |
| **TODOs** | `nym_todo` (create/update with scheduling + recurrence), `nym_todo_delete`, `nym_todo_list` |
| **Notifications** | `notify` (Telegram/Discord/Slack/Teams, auto mode) |
| **Credentials** | `auth_inspect`, `auth_cleanup`, `auth_bindings`, `request_credential` |
| **Capability Expansion** | Focused capability kits, default-on alongside `trigger-management`, `hook-management`, `callable-thread-builder`, `workflow-authoring`, `browser-control`, and `email-management` (a family parent that offers the Outlook mail kits), each binding its tools only when activated: `tool-management` (`tool_search`, `tool_manage`, `tool_create`, `api_discover`, `http_request`), `skill-management` (`skill_manage`, `skill_write`, `skill_edit`), `mcp-management` (`manage_mcp`), and `credential-management` (`auth_inspect`, `auth_cleanup`, `auth_bindings`, `auth_test`, `auth_write`, `request_credential`, and the three `chrome_*_login` handoff tools) |

The code-owned source of truth is `nymeria/tools/__init__.py`: ~16 seed tools in
`SEED_TOOLS` (the default for new threads) and roughly 1,260 catalog tools in
`CATALOG_TOOLS` (both counts drift as the seed set is tuned and integrations
land; read `SEED_TOOLS` and regenerate `tools-index.md` for the live totals).

### Optional Tool Categories

| Category | Tools | Description |
|----------|-------|-------------|
| **Browser** | 9 | Playwright with BeautifulSoup fallback; navigate, click, type, screenshot, scroll |
| **Outlook Email** | 13 | OAuth, auth reset, search (KQL), send, reply, forward, drafts, categories, attachments (PDF/DOCX/Excel) |
| **Google Calendar** | 11 | OAuth, auth reset, events CRUD, RSVP, free/busy, colors |
| **Triggers** | 6 | Create, list, update, delete, inspect, source catalog |
| **Image Generation** | 5 | Per-provider prompt-to-image tools (OpenAI GPT Image, Gemini Nano Banana, Black Forest Labs FLUX, plus Replicate and fal.ai budget hosts) with workspace artifacts |
| **Watchdog** | 4 | Activity feed, cross-thread dispatch, cross-thread notepad, TODO overview |
| **Thread Spawning** | 1 | Dynamic callable thread creation with full config (`spawn_thread`; a seed tool since 2026-08-30, optional only on profiles saved before then) |
| **Self-Modification** | 8 | (Legacy) Direct code editing with backups and validation |

### Dynamic Tools
- **Callable thread tools**  -  Any thread with `callable=True` becomes a tool
- **Custom HTTP tools**  -  REST API calls with templates and JSONPath extraction
- **MCP server tools**  -  Auto-discovered from installed MCP servers
- **Skill meta-tool**  -  Synthesized `Skill(name)` tool per thread; Skill Kits hot-bind required tools on activation

---

## 6. Autonomous Operation

### TODO-Based Scheduling
- **Relative scheduling**: arbitrary positive durations like "45s", "17m", "2h", "1w" from now
- **Absolute scheduling**: ISO 8601 datetime
- **Recurrence patterns**: canonical durations like `5m`, `2h`, `1d`, `1w`, `1mo` (60s minimum). Legacy presets (`5min`, `10min`, `15min`, `30min`, `hourly`, `daily`, `weekly`, `monthly`) are still accepted on input and normalised on storage.
- **Status tracking**: pending → in_progress → done
- **Auto-purge**: Completed TODOs are removed from the active TODO list after `TODO_AUTO_ARCHIVE_DAYS` (default 7)

### Ticker (Background Scheduler)
- **Daemon thread polling**  -  5-second intervals (configurable 1–60s)
- **Parallel execution**  -  ThreadPoolExecutor (default 5 concurrent tasks)
- **Retry logic**  -  3 retries before permanent failure, 10-minute backoff on iteration limits
- **Missed schedule recovery**  -  Detects and re-executes overdue TODOs on startup
- **Event publishing**  -  Real-time SSE for watching autonomous work

### Watchdog Monitoring (ticker sub-loop)
- **Staleness detection**  -  Finds TODOs unchanged beyond configurable threshold
- **Nudge mechanism**  -  Groups stale TODOs by thread, fires self-invoke agent turns
- **External notifications**  -  Alerts via Telegram/Discord/Slack with elapsed time
- **Kill switches**  -  Environment variable or file flag to disable

---

## 7. Event-Driven Triggers (Automation-Style)

### Trigger Sources (6 types, plugin auto-registration)
| Source | Type | Description |
|--------|------|-------------|
| **Webhook** | Push | HTTP POST from external services, workflow tools, or local scripts with optional secret |
| **Outlook Email** | Poll | Microsoft 365 inbox monitoring with triple deduplication, folder/sender/subject/importance filters, attachment pass-through |
| **RSS/Atom** | Poll | Feed monitoring (blogs, YouTube, GitHub, Reddit) with HTTP egress policy enforcement |
| **HTTP Poll** | Poll | URL monitoring with fire modes: change, status_code, contains, always |
| **Slack** | Poll | Channel/DM monitoring with keyword filtering and bot exclusion |
| **Microsoft Teams** | Poll | Channel monitoring via Graph API |

### Trigger Actions
- **agent_prompt**  -  Send prompt to bound thread via `/chat` with full SSE streaming
- **notify**  -  Publish notification via configured platforms
- **create_todo**  -  Create TODO item with template variable support

### Trigger Features
- **Condition filtering**  -  equals, not_equals, contains, starts_with, matches_regex (AND logic, case toggle)
- **Template variables**  -  Source-specific `{variable}` interpolation into actions
- **Thread binding**  -  Each trigger bound to one thread; auto-binds to creation thread
- **Busy-thread deferral**  -  Detects busy threads, defers to pending queue, retries next cycle
- **Batch processing**  -  Multiple events per poll batched into single LLM call
- **Cooldown**  -  Per-trigger minimum fire interval
- **Health tracking**  -  healthy → degraded (2+ errors) → failing (5+) with exponential backoff
- **Execution history**  -  Full audit trail (200 per user) with status and duration
- **Dry-run testing**  -  Test with sample data without firing
- **Plugin reload**  -  Reload source plugins from disk without restart

---

## 8. MCP (Model Context Protocol)

### NymeriaOS as MCP Server
- **Dual transport**: STDIO and HTTP (port 8001)
- **Thin-client architecture**  -  MCP calls the NymeriaOS REST/SSE API with the MCP caller's own token over HTTP (`NYMERIA_SERVICE_TOKEN` in STDIO mode); it does not create a second in-process agent
- **Ten user-shaped tools**  -  `chat` and `chat_collect` drive a thread the way a chat app does (a turn that outlives the wait returns a partial transcript and a `resume` token; `mode="handoff"` dispatches without waiting), `slash_command` runs any `/command` with the connected user's authority, `list_threads`, `thread_history`, `turn_status` and `health` (backend liveness plus the connection's identity) read state, and three callable-thread tools hand work to specialist threads
- **Callable-thread requests**  -  `list_callable_threads` lists the account's callable threads (name, thread id, description); `prompt_callable_thread` sends one a task as a request and returns a `[Requested]` receipt with a `request_id` (or, with `wait_seconds`, the reply itself if it lands in time); `wait_for_reply` collects the reply. MCP cannot push, so the instance holds each reply for 24 hours and the client polls for it. The thread answers with one deliberate reply, not the transcript of its work
- **No tool per setting**  -  models, tools, skills, TODOs, triggers, memory and thread configuration are slash commands (`/help all` lists them); anything no command covers is done by asking a thread through `chat`
- **Configurable transcript verbosity**  -  `chat`, `chat_collect`, and `thread_history` accept `verbosity`: `verbose` preserves full-fidelity thinking, preamble text, raw SSE events when requested, persisted tool calls/args/results, workspace artifacts, final response, context stats, model metadata, and copy-ready markdown; `concise` keeps thinking/response text plus tool names/status without tool payloads; `chat` returns the smallest conversational text shape
- **Per-user isolation** via `X-Nymeria-Act-As`

### NymeriaOS as MCP Client
- **4 install formats**: Claude Desktop JSON, bare stdio command, HTTP/SSE URL, registry ID
- **Auto-discovery**  -  Connect, discover tools, store schemas
- **Tool namespacing**  -  `mcp__<server_id>__<tool_name>`
- **Registry search**  -  Official MCP registry + Smithery
- **Hot-install**  -  New tools available after reload

---

## 9. Multi-Model & External Reasoning

### Provider Support
130+ providers registered in `nymeria/config/llm_providers.py`. Categories:
- **Anthropic** (native `anthropic_messages` API)  -  Claude Opus, Sonnet, Haiku
- **OpenAI-chat-compatible registry**  -  OpenAI, OpenRouter (200+ models), xAI, Google (Gemini + Vertex), Groq, DeepSeek, Mistral, Azure OpenAI, Azure Foundry, Together, Fireworks, Perplexity, Cohere, and ~120 more
- **Local LLMs**  -  llama.cpp, KoboldCpp, LM Studio, Ollama via the OpenAI-chat path
- **CLIProxyAPI**  -  Proxy for Claude Max subscription access (auto-detected from `LLM_BASE_URL`)
- **Per-thread overrides**  -  `core/thread_config.py` `ThreadLLMConfig` (provider/model/base_url/api_key)

### Consult Tool
- **Cross-model second opinion**  -  Ask Gemini 3 Pro / 2.5 Pro / 2.5 Flash via OpenRouter
- **Reasoning token extraction**  -  Shows external model's reasoning process

### Claude Code Integration
- **Headless CLI invocation**  -  sonnet/opus/haiku model selection
- **Controlled permissions**  -  Toggle file edit and bash access per invocation

---

## 10. Voice

### Text-to-Speech
- **Local Kokoro**  -  free, CPU-friendly; in-process (`voice-local` extra) or the speaches Docker sidecar
- **Microsoft Edge**  -  free hosted neural voices, no API key (unofficial endpoint)
- **OpenAI-compatible**  -  gpt-4o-mini-tts (default), tts-1/tts-1-hd, speed 0.25–4.0x
- **ElevenLabs**  -  eleven_flash_v2_5 default, highest quality tier
- **Google Gemini TTS**  -  200+ inline audio tags ([whispers], [excitedly], [sighs])
- **Cartesia Sonic**  -  sonic-3.5, very low latency
- **Qwen3-TTS**  -  self-hosted GPU sidecar with voice cloning
- **Formats**: MP3, WAV, Opus, AAC, FLAC, PCM; voice-note (Ogg/Opus or MP3) negotiation for chat platforms

### Speech-to-Text
- **Local faster-whisper**  -  in-process (`voice-local` extra) or the speaches Docker sidecar
- **OpenAI**  -  gpt-4o-mini-transcribe (default) with language hints
- **Groq**  -  hosted whisper-large-v3-turbo at roughly $0.04 per audio hour
- **Formats**: WAV, MP3, M4A, FLAC, OGG, Opus

### Voice Chat
- `/voice/chat`  -  Audio in → STT → agent processing → TTS → audio out
- **Telegram voice notes**  -  inbound voice messages are transcribed into the chat; replies come back as voice notes (voice-in, voice-out)

---

## 11. Platform Integrations

### Discord Bot (30 slash commands)
- /ask, /stop, /clear, /compact, /thread, /context, /export, /restart, /help
- /model list, /think, /status
- /todos (list/add/edit/schedule/repeat/complete/delete), /settings (get/set/reload/clear), /tools (core/optional/enabled/category/enable/disable)
- /memory (list/save/delete/search), /notepad (read/write/clear)
- /show-tools, /channel-context
- SSE streaming (~1.5s edit intervals), channel context toggle, workspace artifact upload
- Intelligent message splitting (2000 chars, code block-aware)

### Telegram Bot (35 commands)
- Full command parity with Discord (underscore-separated names)
- HTML formatting, inline stop button, privacy mode
- File delivery: images inline, documents downloadable (50MB max)

### Slack, WhatsApp & Teams Bots
- Two-way Slack Socket Mode client with linked-user enforcement, bind codes, and thread-aware replies
- WhatsApp Business Cloud API webhook client hosted by the API service, with linked-user enforcement and direct-chat thread binding
- Microsoft Teams Bot Framework webhook client hosted by the API service, with linked-user enforcement, mention-gated group/channel routing, and bind codes

### Slack & Teams Trigger Sources
- Channel monitoring via trigger sources
- Outbound webhook notifications

---

## 12. Desktop Application (Tauri 2.x + Svelte 5)

### Chat
- Streaming token-by-token rendering, thinking block visualization, tool call cards
- Tool reload indicators, context status bar, file attachments, workspace artifacts

### Thread Management
- Unlimited threads with folders, pinning, search/filter
- Per-thread configuration panel: instructions, system prompt, Agent/callable settings, dreams, tools, MCP, LLM, and skills
- New-chat page: the app opens on a centered message box under a cycling question from the thread itself ("What's my role?", "How should I be configured?"); no thread exists until the first message or the first setting saved for it
- Desktop thread sharing via `.nymeria-thread.json`: exports portable config only and imports into a new empty thread

### Tool Management
- Built-in tool browser by category, custom HTTP/MCP tool creation
- Dedicated MCP server panel with install wizard and auto-discovery
- Tool testing, import/export, default tool configuration

### Dashboard
- Activity feed, TODO management with scheduling and recurrence
- Notification center, autonomous task streaming, connection health

### Triggers
- Setup wizard, trigger feed with enable/disable/test, execution history

### Skills
- Installed skills panel, Skill Kit required-tool chips, marketplace search and install, global defaults

### Settings
- LLM config (provider, model, temperature, thinking), context management, voice, logging
- Connection profiles for multi-server switching, CLIProxy control

### Themes (3)
- Midnight (default), Light, Platinum

---

## 13. Mobile Application (Capacitor 6 + Svelte 5)

- Full-featured mobile client mirroring desktop capabilities
- 44 components across chat, threads, tools, triggers, dashboard, notifications
- Native capabilities via Capacitor: camera, haptics, network, preferences, keyboard, splash screen
- Android build-ready, markdown rendering + syntax highlighting

---

## 14. REST API (60+ Endpoints)

| Category | Endpoints |
|----------|-----------|
| **Chat & Streaming** | `/chat` (SSE), `/chat/sync`, `/autonomous/stream` |
| **Threads** | CRUD, history, context stats, compact, stop, config |
| **Tools** | List, optional, defaults (GET/PUT/DELETE), categories, custom CRUD, import/export, test |
| **Unified Tools** | Combined built-in + custom view with enable/disable/config |
| **Settings** | Get, patch, LLM runtime diagnostics |
| **TODOs** | CRUD, complete, list by user |
| **Activity & Notifications** | Feed, mark read |
| **Callable Threads** | List, create |
| **RAG** | Settings, stats, search, reindex, delete index |
| **MCP Servers** | CRUD, discover tools, test |
| **Skills** | List, install, uninstall, marketplace search, global defaults |
| **Triggers** | CRUD, test, execution history, fire webhook, source list, source reload |
| **Voice** | Chat (audio→agent→audio), TTS, STT |
| **Devices** | FCM token registration |
| **Models** | List available models |

---

## 15. Deployment

### Docker Compose Stack
| Container | Port | Purpose |
|-----------|------|---------|
| nymeria-api | 8000 | FastAPI REST API + SSE streaming (also hosts WhatsApp/Teams webhook runtimes) |
| nymeria-worker |  -  | Ticker daemon for autonomous tasks |
| nymeria-mcp | 8001 | MCP server (HTTP mode) |
| nymeria-postgres | 5432 | PostgreSQL 15 |
| nymeria-redis | 6379 | Redis event bus |
| nymeria-caddy | 80/443 | Reverse proxy / TLS terminator |
| nymeria-discord-bot |  -  | Discord gateway bot |
| nymeria-telegram-bot |  -  | Telegram bot |
| nymeria-slack-bot |  -  | Slack bot |
| nymeria-speaches | 8970 (loopback) | Local voice sidecar: faster-whisper STT + Kokoro TTS (profile `voice`) |
| nymeria-qwen3-tts |  -  | GPU TTS service (profile `voice-gpu`) |

CLIProxyAPI runs as a separate stack (not part of `Nymeria/docker-compose.yml`).

### Other Modes
- **Local dev**  -  `python3 run.py api|cli|worker|mcp`
- **Foreground gateway**  -  `python3 run.py service run` (GatewayServer with graceful shutdown)
- **Background service**  -  `nymeria service install|uninstall|status|restart` (systemd user unit on Linux with lingering, launchd agent on macOS: starts at boot/login, restarts on crash, verified against `/health` after install; the `nymeria init` hosting choice offers the same install at the start-now step)
- **Interactive CLI (retired)**  -  `python3 run.py cli`. The Python terminal client still works but gets no new features or fixes, and says so when it starts; `nym`, the new terminal client, replaces it (install: [Quick start](QUICKSTART.md#terminal-client)). Opening it starts no thread: the panel shows the account (default model, tools, threads at work, next task) and one way to begin, and the thread comes with your first message
- **Non-interactive CLI**  -  `python3 run.py cli -m "prompt"` (oneshot mode with plain or JSON output)
- **Connection profile**  -  `/login [api-url] [--user-id <id>]` validates and saves the backend URL + token + user id to `~/.nymeria/cli.json` (`0600`); the CLI auto-connects from it on next launch, `/logout` clears it. On the backend's own machine no `/login` is needed: a launch with no token whose API URL is loopback issues itself a token from the install's account store once the backend answers, saves the profile, and says so in one line (details and limits in `docs/agent-systems/accounts.md`). If the backend is unreachable at startup (e.g. CLI started before the API), the saved profile is kept and the Rich REPL auto-reconnects once it comes up; `/reconnect` retries on demand without re-entering the URL or token. An invalid/revoked token is not retried and prompts for a fresh `/login`. Switching `/login` to another **local** (loopback) URL reuses the saved token without re-prompting (a remote host always prompts, so a saved token is never silently resent to a new host); when that backend refuses the saved token, the token prompt itself says why (expired or revoked on a 401 with the `nymeria users issue-token` remedy, the account refusal on a 403, otherwise the HTTP status), and cancelling it repeats the remedy. When the target is an unreachable loopback port, the CLI probes a small curated set (the project's configured `API_PORT`, `NYMERIA_API_URL`, `:8000`, other saved profiles) and, if a Nymeria backend answers on a different port, suggests it ("a Nymeria backend is running at http://127.0.0.1:8000. Run /login ...").
- **Steer a running turn from the CLI**  -  a plain message typed in the Rich REPL while a turn is running is sent straight away and the turn picks it up after its current tool calls return, the same as the desktop app. It sits in the queued panel under the composer until then and appears in the transcript where the turn absorbed it. Stop returns queued messages to the composer instead of sending them, and so does a turn that ends before it picked one up. A message with attachments, or one that starts with an `@thread` mention, still waits for the turn to end, and so does anything typed after it (order is kept). A message typed while `/compact` is summarizing waits for it to finish.
- **CLI JSON output**  -  add `--json` to slash-command list/stat commands for machine-readable stdout: `/thread list --json`, `/tools list --json`, `/settings --json`, `/context --json`, and `/usage --json`.
- **Session resume**  -  `python3 run.py cli -c` (continue most recent thread), `python3 run.py cli -r <ref>` (resume by ID/title)
- **Session export/import**  -  `python3 run.py cli --export <thread-id> --format json|md|jsonl` (non-interactive export); `/export` and `/import` slash commands in the REPL
- **Shell completions**  -  `python3 run.py completion bash|zsh|fish` generates tab-completion scripts (covers all subcommands, flags, and known choices)
- **Clipboard copy**  -  `/copy` copies the last assistant response to clipboard; `/copy N` copies the Nth most recent; `/copy code` extracts only fenced code blocks
- **Undo / retry / edit previous prompt**  -  `/undo` removes the last user+assistant exchange from thread state; `/retry` re-sends the last user message for a new response (or `/retry <new prompt>` to replace it). The desktop and mobile chat UIs expose the same capability on any user bubble: "Edit and resend" (rewind to that prompt, prefill the composer, resend with image attachments preserved) and "Rewind to here" (confirm-gated destructive truncation). Backed by `POST /threads/{id}/rewind` with exact `to_message_id` targeting; refuses mid-turn with 409.
- **New thread vs clear**  -  `/thread create [title]` (aliases `/new`, which has a menu row of its own, and `/thread new`) starts a fresh thread and switches to it, the agentic-CLI "new session". `/clear` instead resets the CURRENT thread's context window: its history goes, while its title, config, notepad and settings stay, and its next turn starts from the same memory reads a new thread gets.
- **Switch, list and rename threads**  -  `/thread switch <id-or-title>` (aliases `/resume`, the agentic-CLI "open a previous session", and `/switch`; bare `/resume` opens a picker where the surface has one), `/thread list` (alias `/sessions`), and `/thread rename <title>` (aliases `/rename`, `/title`). `/new`, `/resume`, `/fork` and `/rename` are listed aliases: each shows as its own row in command menus and `/help`, and resolves to the command it stands for, gates included.
- **Session branching**  -  `/thread branch [title]` (aliases `/branch`, `/fork`) creates a new thread from the current thread's checkpoint history and per-thread config, then switches to it. `/thread branch --from N [title]` branches from the checkpoint at or before message index `N`.
- **Reasoning toggle**  -  `/think on|off|low|medium|high|xhigh|max [global|thread]` (aliases `/reasoning`, `/thinking`, `/effort`) toggles extended thinking in one command, per-thread when a thread is active and global otherwise, on every surface via the central command registry. Status bar shows `thinking: <effort>` when active, synced by the `reasoning` state hint.
- **Provider management**  -  `/provider` (browse picker into the per-provider action step `/provider <name>`), `/provider list`, `/provider set <provider> <key>`, `/provider test [provider]`, and `/provider switch <provider> [model] [global|thread]` manage LLM provider auth and selection on every surface via the central command registry. A switch moves model, address and key together, for the server default and the current conversation, and writes nothing unless the new route answers a test first. Secrets are written straight to the backend settings API (set/test are admin-gated; switch is admin-gated for the global scope, while the thread scope is any user's own per-thread override); credential status comes from the server environment listing.
- **Model fallback chain**  -  `/fallback`, `/fallback add <model-id> [--position N]`, `/fallback remove <model-id>`, `/fallback set <model-id ...>`, and `/fallback clear` manage `LLM_FALLBACK_MODELS`. The backend tries the ordered chain for retryable provider/transport failures before any output chunk, and jumps straight to a different-provider entry on auth (401/403) or invalid-request (400) failures, so every frontend surface benefits from the same resilience behavior.
- **Model roles (main and background)**  -  `main` (the global `LLM_MODEL`) and the optional `background` model work as model names in `spawn_thread`, `nym.llm`, `nym.thread` and kit thread templates (legacy spellings `default`/`smart` and `fast` still resolve). `/background` shows the background model, or with none set lists the features that are off and how to set one; `/background set <model-id>` and `/background set-url <base-url>` configure `LLM_BACKGROUND_MODEL` / `LLM_BACKGROUND_BASE_URL`; `/background clear` turns background features off. Global-only (no thread toggle): it powers `extraction_prompt` (`fetch_url_nymeria`, `file_read`, `chrome_read_text`), `chrome_find` by meaning (it matches words without one), accurate Outlook PDF and image reading, LLM thread titles, RAG contextual blurbs and the `llm` reranker, `nym.llm`'s default model, `nym.thread(schema=...)` and cheap background sub-agents. A cheap cloud model or a small local one works well. Unset never falls back to the main model: tool features return an error saying how to set one, and the rest keep their non-LLM behaviour (text-layer PDFs, first-message titles, no blurbs, fused RAG order).
- **Token usage / cost**  -  `/usage` shows current thread token consumption (input, output, context window fill with graphical bar, estimated cost). `/usage session` shows aggregate across all turns in the current CLI session with per-model breakdown. Aliases: `/tokens`, `/cost`, `/stats`. The status bar shows context usage as two short segments, how close compaction is (`ctx 23%`) and the tokens behind it (`45k/200k`); a narrow terminal drops the least important segments first, keeping the percentage. The window share (`5% of 1M`) and the fill graphic (`[██░░░░░░░░]`) can be pinned back with `/statusbar`.

### Configuration
- 100+ environment variables across LLM, API, database, messaging, autonomous, context, voice, logging
- Hot-reload settings via `PATCH /settings` (clears LRU cache, rebuilds graphs); `/settings reload` (`POST /settings/reload`) applies an out-of-band config-file edit without a restart
- **App-saved settings on Docker**  -  a value changed in the app is saved to `/data/settings.env`, which loads last and overrides `.env.docker`. What it overrides is named (keys and classes, never values) in an admin `/status` Settings file block, in a `nymeria doctor` Settings file row (warns for a credential or route key when run inside the API container; on the host it points at those two places), and in the api's startup log; `/settings clear <KEY>` (admin, `DELETE /settings/env/{key}`) drops the app's copy so the `.env.docker` value applies again. A Docker `nymeria init` reconfigure asks before the recreate whether to drop the app's copy of each route or credential key it changes (a real OpenAI or Gemini key moves to its direct slot instead; headless: `--clear-app-overrides`, else a warning)
- Per-thread LLM overrides: provider, model, temperature, thinking mode

---

## 16. Persistence & Data

### Storage Backends
- **SQLite** (default), **PostgreSQL** (Docker), **Redis** (event bus), **Memory** (testing)

### Data Layout
| Path | Purpose |
|------|---------|
| `data/nymeria.db` | LangGraph checkpoint store (conversation history) |
| `data/todo_schedule.db` | TODO scheduling index |
| `data/todos/{user_id}.json` | TODO items |
| `data/users/{user_id}/profile.json` | User profile and memories (shared knowledge base) |
| `data/users/{user_id}/memory.db` | RAG vector store (sqlite-vec + FTS5) |
| `data/thread_notes/{thread_id}.md` | Thread notepads (per-thread knowledge base) |
| `data/thread_configs/{thread_id}.json` | Per-thread configuration |
| `data/custom_tools/` | Custom HTTP, MCP, and subprocess-backed Python tool definitions |
| `data/skill_drafts/` | Agent-authored Skill/Skill Kit drafts |
| `data/mcp_servers/` | MCP server configurations |
| `data/skills/` | Installed skills (user/global scope) |
| `data/triggers/` | Trigger definitions and execution logs |
| `data/notifications/` | Notification storage |
| `data/logs/` | Audit trail (JSONL) + one rotating log per process role (`service.log` for api/slim, `worker.log`, the bots' files) |

---

## 17. Logging & Observability

### Named Profiles (11)
llm, tools, agent, threads, ticker, triggers, checkpoints, api, sse, compactor, all

### Log Tags
`[LLM]`, `[ASTREAM]`, `[CALLABLE]`, `[TICKER]`, `[WATCHDOG]`, `[TRIGGER]`

Framing: `=== START ===` / `=== END ===` / `=== ERROR ===` with thread ID, elapsed time, metrics. Per-module overrides via `LOG_MODULES`.

---

## 18. Key Limits & Constraints

| Feature | Limit | Configurable |
|---------|-------|:---:|
| User memories (profile) | 22000-char aggregate budget; 1000 chars each, 1000 per user | Yes (`GLOBAL_MEMORY_CHAR_LIMIT`, `MEMORY_VALUE_MAX_CHARS`, `MEMORY_MAX_ENTRIES`) |
| Thread notepad | 42000 chars | Yes (`THREAD_MEMORY_CHAR_LIMIT`, per-thread override) |
| Team memory | 32000-char aggregate budget per team | Yes (`TEAM_MEMORY_CHAR_LIMIT`) |
| Thread instructions | 5000 chars | No |
| System prompt override | 50,000 chars | No |
| Agent tool calls per turn | 500 (main), 300 (callable) | Yes (`AGENT_MAX_ITERATIONS`; callable override 1–1000) |
| Spawn depth | 3 levels | Yes |
| Spawns per hour | 10 per parent | Yes |
| Tool reloads per turn | 3 | No |
| Concurrent autonomous tasks | 5 | Yes |
| Self-invocations per hour | 50 | Yes |
| Ticker poll interval | 5 seconds | Yes (1–60s) |
| Lock timeout | 120 seconds | Yes |
| Tool timeout | 300 seconds | Yes |
| Compact threshold | 200,000 tokens (tokens mode, default) | Yes (tokens 1k–2M, or percentage 5–95%) |
| Graph cache | 50 entries | No |
| Active TODOs | 50 per user | No |
| TODO auto-archive | 7 days | Yes (1–30) |
| Triggers per user | 50 | No |
| Trigger execution history | 200 per user | No |
| Attachments per message | 4 files | No |
| Discord messages | 2000 chars | No |
| Telegram messages | 4096 chars | No |
| Teams messages | 4000 chars | No |
