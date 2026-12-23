# Nymeria Tools Reference

Nymeria has a three-tier tool system: **seed tools** (the code-level default for new threads), **dynamic callable thread tools** (one per callable thread), and a large **catalog** of optional tools available for per-thread enabling. The code-owned registry has 19 seed tools in `SEED_TOOLS` (`spawn_thread` joined 2026-08-30; the thread request/reply pair `reply_to_thread` + `wait_for_reply` joined 2026-09-08) and roughly 1,260 catalog tools in `CATALOG_TOOLS` (the count drifts as integrations land; regenerate `tools-index.md` for the live total). What a thread actually loads is its user's editable `default_thread_tools` (seeded on first run from `fresh_default_thread_tool_names()`: `SEED_TOOLS` minus the capability-expansion overlay, plus the keyless web defaults `web_search_ddgs` + `fetch_url_nymeria`, so a no-wizard install matches a wizard install that accepted the defaults) plus per-thread `enabled_tools`/`temporary_tools`, minus `disabled_tools`. So a seed tool is on by default but can be demoted out of the defaults or disabled per thread, and a catalog tool can be promoted into the defaults; `SEED_TOOLS` is the seed, not a runtime guarantee. `default_thread_tools` is written by `PUT /tools/defaults`, the unified per-tool endpoint the GUIs use, and `/tools enable|disable <name> global` wherever a slash command is typed as text (the CLI, MCP `slash_command`, Telegram; Discord's typed `/tools enable` menu passes only the name, so its scope stays this-channel). A per-thread `disable` still overrides an account default, since `disabled_tools` filters the default-bound set too. Every one of those writers replaces the WHOLE list, so validation (unknown names, the admin-only and developer-only gates) applies to what a write ADDS, not to entries the profile already carried: otherwise one tool uninstalled between releases would refuse every later write with an error naming a tool the user never touched, and refuse the removal that would clear it. A retained entry is a record of intent, not a grant, because `select_tools_for_graph` re-applies the role gates on every build. `/tools disable <name> global` accepts a name that no longer resolves when it is already in the defaults, byte-exact, which is the way to clear one.

**New core tools on existing accounts (backlog #164).** Seeding is first-time-only, so an account whose `default_thread_tools` predates a seed promotion never gets the new tool, and nothing is ever enabled behind its back (no backfill). Instead the account is TOLD, from two records. `SEED_TOOL_PROMOTED` (beside `SEED_TOOLS`) dates every seed tool's promotion, and a test fails the build while a seed tool has no date. The profile's `tool_preferences.declined_core_tools` is the explicit record of a seed tool the account removed from its defaults or dismissed (empty on older profile files). Every defaults writer keeps it current: a seed tool that leaves the list, or is disabled globally while already off, is recorded; one that comes back on is cleared; `DELETE /tools/defaults` clears it, and a local `nymeria init` reconfigure mirrors the core-tools screen's unticked tools into it. `core_tool_statuses` gives each seed tool one standing per account: `default` (in the list), `declined`, `new` (promoted on a later UTC day than the profile's `created_at`, not declined, allowed by role), or `absent` (offered at setup, so its absence is a removal: neutral, never "new"). A profile file without `created_at` reads as created now, so nothing is new for it. (The one writer that adds a promoted tool to existing lists is a live `reload_all` after an in-process `SEED_TOOLS` edit, a developer path; it skips every account whose decline record names the tool.) Where it shows: `/tools list core` adds "New since this account was set up" (with the enable and dismiss commands) and a neutral "Other standard tools not in your defaults"; bare `/tools` adds one line only while something is new; `GET /tools/defaults` stamps `core_status` on seed items and lists `new_core_tools`, and `GET /users/{user_id}/tools/unified` carries `core_status` (both through the serializers the in-process command client shares); the desktop Tools panel shows a "New" badge, a callout with Add / Dismiss, and a neutral "NymeriaOS default" badge on the rest, and mobile shows the same badges. The agent gets one short system-prompt section (after TODOs, before thread instructions) naming only new tools this thread neither binds nor disables, telling it to say the tool exists and how the user turns it on, never to enable it itself; callable threads with their own `system_prompt` and dream threads get none. The hint's input is folded into the graph-cache hash, so a Dismiss rebuilds the prompt once and a steady state costs nothing.

## Summary Table

### Core Tools

| # | Tool | Category | Security | Default | Description |
|---|------|----------|----------|---------|-------------|
| 1 | `bash_execute` | Core | MODERATE | On | Execute shell commands in the backend environment |
| 2 | `file_read` | Core | SAFE | On | Read file or image contents |
| 3 | `file_write` | Core | MODERATE | On | Write content to files; optional workspace confinement is available |
| 3b | `file_edit` | Core | MODERATE | On | Exact, all-or-nothing edits to existing text files |
| 3c | `file_list` | Core | SAFE | On | Read-only directory listing; no path means the agent workspace |
| 4 | `web_search_perplexity` | Web Search | SAFE | Opt-in | Search the web via Perplexity's Agent API (synthesized, cited answer); opt-in `WEB_SEARCH_SERVICE_TOOLS` group |
| 4b | `web_search_tavily` | Web Search | SAFE | Opt-in | Ranked-source web retrieval via Tavily; opt-in `WEB_SEARCH_INTEGRATION_TOOLS` group |
| 4c | `web_search_exa_ai` | Web Search | SAFE | Opt-in | Neural/semantic web retrieval via Exa (highlights); opt-in `WEB_SEARCH_INTEGRATION_TOOLS` group |
| 4d | `web_search_firecrawl` | Web Search | SAFE | Opt-in | Ranked-source web search via Firecrawl (snippet-only); opt-in `WEB_SEARCH_INTEGRATION_TOOLS` group |
| 4e | `web_search_brave` | Web Search | SAFE | Opt-in | Ranked-source web search via Brave's independent index; opt-in `WEB_SEARCH_INTEGRATION_TOOLS` group |
| 4f | `web_search_searxng` | Web Search | SAFE | Opt-in | Keyless metasearch via a self-hosted SearXNG instance; opt-in `WEB_SEARCH_INTEGRATION_TOOLS` group (a wizard pick deploys the sidecar) |
| 4g | `web_search_ddgs` | Web Search | SAFE | Default | Keyless in-process metasearch via the ddgs library (no key, no instance); catalog member seeded into fresh profiles' defaults on every shape (2026-08-30) |
| 4h | `fetch_url_nymeria` | Web Search | SAFE | Default | Free, SSRF-gated page fetch + readable extraction (markdown/PDF/RSS-Atom/text), optional `extraction_prompt` LLM step; catalog member seeded into fresh profiles' defaults |
| 5 | `consult` | Core | SAFE | Opt-in | Ask Gemini for a second opinion (OpenRouter); enable per-thread (was a seed default, now optional) |
| 6 | `memory_add` | Profile | SAFE | On | Add a memory (additive only). `scope="global"` sets one keyed user-profile fact; `scope="thread"` appends to the per-thread notepad. Empty content is a no-op; clear or remove via `memory_edit`. |
| 7 | `memory_edit` | Profile | SAFE | On | Find/replace within an existing memory; owns clearing/removing. Empty `replace` deletes the matched text; empty `find` rewrites/clears the whole notepad or deletes the named global key. |
| 8 | `memory_read` | Profile | SAFE | On | Get one keyed memory, list all, or substring-filter via `query`. |
| 9 | `personality_set` | Profile | SAFE | Opt-in | Set communication preferences; enable per-thread (was a seed default, now optional) |
| 10 | `rag_search` | Profile | SAFE | On | Hybrid memory search (RRF over vector + BM25, optional date-anchor bias) with time + thread provenance |
| 11 | `nym_todo` | TODO | SAFE | On | Create or update a TODO  -  scheduled TODOs auto-wake the agent |
| 12 | `nym_todo_delete` | TODO | SAFE | On | Delete a TODO permanently |
| 13 | `nym_todo_list` | TODO | SAFE | On | List TODO items |
| 14 | `notify` | Core | MODERATE | On | Send in-app and external notifications |
| 15 | `slash_command` | Self | MODERATE | On | Run registered Nymeria slash commands on the current thread. What an agent may run depends on its command access (open, full, never). |
| 16 | `auth_inspect` | Credentials | SAFE | Opt-in | Inspect credential metadata and OAuth account state without exposing secrets (now bound by the default-on `credential-management` kit, not seeded) |
| 17 | `auth_cleanup` | Credentials | MODERATE | Opt-in | Disable stale or unwanted user-owned credentials, dry-run by default for bulk cleanup (now bound by the default-on `credential-management` kit, not seeded) |
| 18 | `auth_bindings` | Credentials | MODERATE | Opt-in | Bind or unbind credentials to runtime targets (now bound by the default-on `credential-management` kit, not seeded) |
| 19 | `request_credential` | Credentials | SAFE | Opt-in | Ask the user to provide a missing credential through a frontend prompt (now bound by the default-on `credential-management` kit, not seeded) |
| 20 | `reply_to_thread` | General | SAFE | On | Answer a request another thread made to this one (`request_id` from the `[Request Metadata]` block, `final=false` for a progress note). The only thing delivered back to the requester. See "Thread Requests and Replies" |
| 21 | `wait_for_reply` | General | SAFE | On | Wait inline for, or check on, the reply to a request this thread made (`timeout_seconds=0` is a pure status check). See "Thread Requests and Replies" |

> **Skill meta-tool:** A single `Skill(name)` tool is synthesized per-thread at graph-build time when any skills are active  -  it's not in `SEED_TOOLS`. Its description carries an `<available_skills>` index of `(name, description)` pairs; calling it returns that skill's full SKILL.md body. Skill Kits can additionally declare `metadata.nymeria.required_tools`; activation strictly binds those tools for the call's `ttl` (callable on the next model step under dynamic binding, the default). Users can activate non-internal markdown skills with `/skill <name> [prompt]` and Skill Kits with `/kit <name> [ttl] [prompt]`. See `docs/skills.md`.

> **Capability expansion:** Tool discovery/enabling, MCP management, skill management, API probing, and Skill/Skill Kit authoring are no longer default tools. They are delivered by focused Skill Kits (default-on alongside `trigger-management`, `hook-management`, `callable-thread-builder`, `workflow-authoring`, `browser-control`, the `email-management` family parent, and the guidance skill `nymeria-resources`; the full default set is `DEFAULT_GLOBAL_SKILLS` in `core/user_profile.py`) that each bind their tools only when activated: `tool-management` (`tool_search`, `tool_manage`, `tool_create`, `api_discover`, `http_request`), `skill-management` (`skill_manage`, `skill_write`, `skill_edit`), `mcp-management` (`manage_mcp`), and `credential-management` (`auth_inspect`, `auth_cleanup`, `auth_bindings`, `auth_test`, `auth_write`, `request_credential`, and the three `chrome_*_login` handoff tools). The credential tools used to be seeded always-on; they are now delivered by this kit like the other three, so the agent activates the kit when it needs to request or manage a credential.

> **Note:** `bash_execute` is a core tool for personal-assistant effectiveness and relies on the backend deployment boundary for sandboxing. `claude_code`, `reload_all`, and `self_modify_rollback` live in `CATALOG_TOOLS` and are admin-only optional tools. See `nymeria/tools/__init__.py` for the canonical lists.

> **Tool output guard:** After any tool executes, Nymeria truncates oversized `ToolMessage` content before it is stored in thread history. `TOOL_OUTPUT_MAX_CHARS` defaults to `100000`; larger outputs keep the first ~75k and last ~25k characters with a marker showing the original and omitted sizes.

> **Same-turn execution order:** Multiple tool calls emitted in one assistant turn run concurrently (langgraph's `ToolNode` fans them out) and may complete in any order. The system prompt (`soul.md`, the "Parallel tool calls" bullet under Runtime Mechanics) instructs the agent to parallelize only independent calls and to sequence dependent ones, either by chaining shell steps in a single `bash` command with `&&`/`;` (each `bash_execute` is a fresh shell with no shared cwd/env) or by issuing the dependent call in a later turn (turns are already strictly ordered). For a cross-tool dependency that must stay in one response, the agent can include the seed tool **`run_tools_in_order`** in that batch: `SafeToolNode` then runs the whole batch one call at a time in emitted order instead of concurrently. It is an inert marker (its presence is the signal; it is never dispatched, and its position in the batch does not matter), takes a single `stop_on_error: bool = False` arg (skip the remaining calls when an earlier one fails, where failure means a raised error or a result beginning with `[Error]:`), and orders external side effects and result-message order only, not in-graph state visibility between same-batch calls. Ordered batches are slower (no overlap), so the prompt steers toward it only for genuine dependencies. For a deterministic, no-model-reliance alternative, the **`SEQUENTIAL_TOOL_EXECUTION`** setting (global default, off) and its per-thread override force *every* same-turn batch in a thread to run in emitted order, regardless of what the model emits. Set it from the desktop UI (global in Settings, Agent, Tool execution; per-thread in the thread's Agent tab) or the `/sequential-tools [on|off|inherit|global] [on|off]` command. The effective rule is `run_sequential = run_tools_in_order marker present OR (thread override if set else global default)`. Separately, a tool can name the one resource a call drives, and `SafeToolNode` then runs same-batch calls that name the SAME resource one after another in emitted order while the rest of the batch still overlaps (#704): the tool sets `metadata["serial_key"]` to a callable `(args) -> str | None`, and the string it returns is the key (one global namespace, so two tools that drive one resource share a key by returning the same string). The `chrome_*` tools use it with `chrome-tab:<tab_id>`, so two clicks sent for one tab in one step land in the order listed and two tabs still run side by side. It is ordering only, never stop-on-error (a later call runs after an earlier one failed), each call is timed from the moment it starts rather than from the batch start, and a call killed at its timeout releases the next (the killed call may still be finishing, so those two can overlap). A chain honours the cooperative stop the way an ordered batch does: a call still waiting its turn when the turn is stopped gets the "cancelled before this call ran" result instead of starting, and a call waiting behind one that interrupts the graph never starts. It reads the call as the model emitted it: the two by-name transports (`tool_invoke`, `self_invoke_tool`) delegate their key to the catalog tool they name (so a by-name pair is ordered like a direct pair), while calls a workflow makes (`nym.*`) never pass through the node and are not covered. A `chrome_batch` is keyed by its own `tab_id`.

> **CLIProxy OAuth note:** Installed server tools keep the safe dynamic namespace `mcp__<server>__<tool>`. Nymeria-owned helper tools must avoid the `mcp_<name>`, `mcp.<name>`, and `mcp/<name>` namespaces because Claude OAuth classifies those as third-party MCP apps. The consolidated facade is named `manage_mcp`; legacy helpers remain `search_mcp` and `install_mcp_server` for compatibility.

> **Untrusted-input hardening:** A third-party server's tool names, descriptions, and argument schemas are treated as untrusted. The tool-name component is sanitized to the provider charset `[A-Za-z0-9_-]` and the whole `mcp__<server>__<tool>` name is length-capped, so a dotted/spaced/over-long name cannot reach the provider as a turn-killing 400 (the raw name is still dispatched to the server); two names that sanitize alike keep the first and skip the rest. Descriptions are capped and framed as external text ("MCP server '<name>' describes this tool as: ...") to blunt prompt injection. Arg schemas resolve intra-document `$ref`/`$defs` (cycle-guarded) so nested shapes keep structure, ignore Draft-4 boolean `exclusiveMinimum`/`Maximum`, apply numeric/string constraints only to matching types, and fall back to a constraint-free schema rather than dropping the tool when a schema is malformed.

### Optional: Trigger Tools (2)

Not loaded by default. Enable per-thread via thread config, or use through SelfModifyAgent.

| # | Tool | Category | Security | Description |
|---|------|----------|----------|-------------|
| 1 | `trigger_config` | Trigger | MODERATE | Create, update, enable/disable, or delete event triggers |
| 2 | `trigger_info` | Trigger | SAFE | List triggers, inspect/test/history for one trigger, or show source schemas |

### Optional: Capability Expansion and Authoring

Not loaded by default. The normal path is to activate the matching focused Skill
Kit, which binds its facades below with a TTL: `tool-management` for
`tool_search`/`tool_manage`/`tool_create`/`api_discover`/`http_request`,
`skill-management` for `skill_manage`/`skill_write`/`skill_edit`, and
`mcp-management` for `manage_mcp`. Each kit's description says when to load it,
and its body hands off to the neighbouring kits.

| # | Tool | Category | Security | Description |
|---|------|----------|----------|-------------|
| 1 | `tool_search` | Core | SAFE | Search available tools |
| 2 | `tool_manage` | Core | MODERATE | Enable, disable, prune, and inspect current-thread tool bindings |
| 3 | `manage_mcp` | MCP | MODERATE | Search, preview, install, and inspect MCP servers |
| 4 | `skill_manage` | Skills | MODERATE | List, search, install, enable, disable, prune, and inspect skills |
| 5 | `http_request` | Core | MODERATE | Make a one-off HTTP request to a documented API endpoint |
| 6 | `api_discover` | Core | MODERATE | Discover OpenAPI/Swagger metadata for an API base URL |
| 7 | `tool_create` | Custom | MODERATE | Draft, test, publish, hot-load, and enable reusable HTTP, Python, or nym-SDK workflow tools (workflow revisions execute only after admin approval; admin saves self-approve) |
| 7b | `workflow_info` | Custom | SAFE | Inspect workflow tools: definitions, approval states, run logs, suspended runs awaiting a `nym.approve` decision, and (admin) the pending-revision queue; resolving either approval kind happens over REST, never through an agent tool |
| 8 | `skill_write` | Custom | MODERATE | Write a full SKILL.md package with optional scripts and required tools |
| 9 | `skill_edit` | Custom | MODERATE | Edit an existing SKILL.md body/frontmatter/tool bindings |
| 10 | `search_mcp` / `install_mcp_server` | MCP | SAFE/MODERATE | Compatibility low-level MCP helpers |
| 11 | `list_installed_skills` / `search_skills` / `install_skill` | Skills | SAFE/MODERATE | Compatibility low-level skill helpers |

### Optional: Integration And Service Tools

Not loaded by default. Nymeria registers more than a thousand optional integration and service tools across utility, public-info, media, community, HR, device, marketing, developer, build/CI, file storage, AWS, business, productivity, work-tracking, project-management, data, CRM, messaging, commerce, monitoring, enrichment, chat-platform, Google, and Microsoft Graph modules. The exhaustive generated inventory lives in `tools-index.md`; this page keeps only the architectural notes and hand-maintained special cases so the reference does not drift.

### Optional: Image Generation (5)

One opt-in tool per provider (the `image_gen_*` suite), so users can search for and swap between providers individually. Not loaded by default. Enable per-thread, or promote to Core in the Desktop global Tools settings. Each tool writes generated images under `NYMERIA_WORKSPACE_DIR/images/generated/<user>/` (sibling of `images/prompt-attached/<user>/`, where user-attached images are persisted so they survive compaction and new threads; both are browsable/re-viewable with `file_read`/`bash`), returns a workspace artifact via `[attach:/path]`, and stores only small artifact metadata in chat history. On the next reasoning step, Nymeria hydrates recent generated images into native vision input for supported chat providers: Anthropic vision models and OpenAI/OpenRouter models using `OPENAI_API_MODE=responses`. Other provider modes still see the file path and artifact. Native-vision replay is skipped for images outside png/jpeg/webp/gif or over the active model's `max_image_bytes` cap (large 4K outputs still attach to the chat). An image over the model's pixel ceiling (`max_image_dimension`, 2000px by default) is downscaled to fit rather than skipped, because the provider rejects the whole request over dimensions; the tool result then says what it was and what was sent.

API keys resolve credential vault first, then settings, then env (the same pattern as the `web_search_*` suite): `OPENAI_DIRECT_API_KEY` (else `OPENAI_API_KEY` unless it holds a gateway's key), `GEMINI_DIRECT_API_KEY` (else `GEMINI_API_KEY`, likewise), `BFL_API_KEY`, `REPLICATE_API_KEY` (or `REPLICATE_API_TOKEN`), and `FAL_API_KEY` (or `FAL_KEY`), or a vault credential bound to `native_tool:image_gen_<provider>`. A gateway's key (a CLIProxy `cpx-*` gatekeeper, or any key behind a route through a non-vendor base URL) is never sent to the vendor: set the direct slot or a vault credential instead.

| # | Tool | Category | Security | Description |
|---|------|----------|----------|-------------|
| 1 | `image_gen_openai` | Image | MODERATE | Flagship OpenAI GPT Image (`gpt-image-2`); best all-round prompt adherence and photorealism. Synchronous |
| 2 | `image_gen_gemini` | Image | MODERATE | Google Gemini Nano Banana Pro (`gemini-3-pro-image`); best in-image text, infographics, and 4K. Synchronous |
| 3 | `image_gen_flux` | Image | MODERATE | Black Forest Labs FLUX.2 flagship photorealism and multi-reference editing. Async submit + poll |
| 4 | `image_gen_replicate` | Image | MODERATE | Budget host (FLUX.1 schnell or Z-Image Turbo) via Replicate, ~10-20x cheaper. Uses `Prefer: wait` + poll fallback |
| 5 | `image_gen_fal` | Image | MODERATE | Budget host (Z-Image Turbo or FLUX.1 schnell) via fal.ai, fast and cheap. Synchronous endpoint |

Generation options are per-call tool arguments, not stored config: every tool takes `prompt` and `output_name`; `image_gen_openai` adds `size`/`quality`/`output_format`/`model`; `image_gen_gemini` adds `aspect_ratio`/`image_size`/`model`; `image_gen_flux`/`image_gen_replicate` add `aspect_ratio`/`model`/`seed`; `image_gen_fal` adds `image_size`/`model`/`seed`. The aggregator tools' `model` argument selects the hosted model (`flux-schnell` or `z-image-turbo`).

### Optional: Watchdog Tools (4)

Not loaded by default. Enable per-thread for the Smart Watchdog scheduler.

| # | Tool | Category | Security | Description |
|---|------|----------|----------|-------------|
| 1 | `activity_feed` | Watchdog | SAFE | Structured activity summary across all threads (user messages, tasks, TODOs, notifications) |
| 2 | `watchdog_dispatch` | Watchdog | MODERATE | Create a TODO on a different thread (cannot self-target) |
| 3 | `watchdog_read_notepad` | Watchdog | SAFE | Read another thread's notepad for state awareness |
| 4 | `watchdog_todo_overview` | Watchdog | SAFE | List all active TODOs across all threads, grouped by thread |

### Optional: Harness Reporting (1)

Not loaded by default. A deployment-gated feedback channel: the agent files
platform issues AND minor friction/painpoints (the tool description sets a
deliberately low threshold) as one new markdown file per report into the
directory named by `HARNESS_REPORT_DIR`, for operator triage. New-file-only
(exclusive create, sanitized slug filenames), attribution (thread/user/
instance) stamped from runtime config rather than model arguments, honest
refusals when the directory is unconfigured or missing (never auto-created).
Unset on a deployment, the tool refuses and suggests telling the user instead.
With `HARNESS_REPORT_EMAIL` also set, each filed report is additionally
emailed to that operator-configured address (file attached) in a background
thread over the owner account's Outlook credential, mirroring `POST /report`;
the tool result tells the agent the email is automatic and by design so it
never withholds a report to avoid "spamming" the developer.

| # | Tool | Category | Security | Description |
|---|------|----------|----------|-------------|
| 1 | `harness_report` | General | MODERATE | Report a platform issue or pain point to the operator's backlog-intake directory |

### Core: Thread Spawning (1)

A seed tool since 2026-08-30: on by default for fresh profiles. A profile saved before then keeps its own list until the tool is enabled (see the backlog #164 note at the top). It lets the agent create new conversation threads with scoped config.

| # | Tool | Category | Security | Description |
|---|------|----------|----------|-------------|
| 1 | `spawn_thread` | Subagent | MODERATE | Create or delete a sidebar thread with custom instructions, tool selection, optional TTL, and LLM overrides. New threads are callable by default (by the owner's threads in the child's callable-team bubble). Create mode optionally sends an initial `prompt` as a request (receipt at once, the child's `reply_to_thread` answer later, or inline with `wait_seconds`); delete mode cleans up a previously-spawned thread. |

#### `spawn_thread` ergonomic params

Four knobs sit on top of the raw thread config to make spawning fast and intentful:

- `tool_queries: List[str]`: free-text intents (e.g. `["research", "browser automation"]`) resolved via the semantic tool search index. The top matches for each query are merged into the child's enabled tools. Faster than enumerating exact tool names; mix freely with `optional_tools` and `tool_categories`.
- `tool_query_top_k: int = 8`: max matches kept per query before deduping across queries.
- `include_core_tools: bool = True`: when `False`, the child skips `SEED_TOOLS` and gets only the explicitly resolved/selected set. Useful for focused sub-agents that should not have memory writes, sub-spawning, file IO, or other broad capabilities.
- `ttl_hours: Optional[int] = None`: single TTL knob. `None` is a permanent thread; any positive integer marks the thread temporary; a 30-minute idle sweep (the in-process ticker in slim, an API-side task in Docker) deletes it once it has been inactive that many hours. Activity is refreshed on each turn and each callable invocation.

`instructions` (system-prompt text appended to soul.md) and `prompt` (initial message sent to the child as a request; `wait_seconds` optionally waits for its reply) are unchanged. The return preamble includes a `[Resolved tools]: name (score <- "query"), ...` line when `tool_queries` was used so the parent can verify what was actually attached.

Example: spin a short-lived focused researcher and wait inline for its single answer (drop `wait_seconds` to take the reply later as a prompt on this thread).

```python
spawn_thread(
    title="Web researcher",
    tool_queries=["web search", "browser navigation"],
    ttl_hours=4,
    include_core_tools=False,
    prompt="Find the latest pricing for Anthropic API tiers.",
    wait_seconds=180,
)
```

Note: `include_core_tools=False` keeps `reply_to_thread` (since 2026-11-27): it is how the child answers a request, so the spawn names it on the child even when the owner's default tools do not list it. Naming it in `disabled_tools` still removes it, and the spawn result then says the child cannot answer a request.

### Callable Thread Tools (overview)

Any thread with `callable=True` in its thread config becomes a tool that the same owner's other threads in its callable-team bubble can invoke. There are no hardcoded agents: model, tools, system prompt and name are all per-thread config (configuration, creation and the full call contract: "Callable Thread Tools (reference)" below).

Callables are scoped to their owner: the `thread_owners` table plus the callable-team bubble determine visibility. Two users can independently create callables with the same `callable_name`; each user's graph binds their own version, and the runtime ownership gate in `agents/tool_factory.py` blocks cross-user invocation, including admin-as-admin. Admins must use `X-Nymeria-Act-As` for the callable owner when testing or triggering another user's callable.

Every call to a callable thread is a REQUEST (backlog #357, 2026-09-08; the old blocking `mode="ask"` and its `[StillWorking]` detach are gone). The tool returns a `[Requested]` receipt naming a `request_id` at once, without waiting; the target gets the task under a `[Request Metadata]` block and answers ONLY by calling `reply_to_thread(request_id, content)`, which routes the reply back through the ledger exactly once. Nothing the target says outside that tool is delivered to the caller. Pass `wait_seconds` on the call to also wait inline for the reply (capped per call by `CALLABLE_WAIT_MAX_SECONDS`, default 600), or wait later with `wait_for_reply(request_id, timeout_seconds)`. The full contract, the delivery rules, and the no-reply safety net are in "Callable Thread Tools (reference)" and "Thread Requests and Replies" below.

Callable teams scope which callable threads a thread sees, in both directions: graph building includes only the owner's callable threads in the SAME team bubble, where "no team" is itself a bubble (a teamed thread sees only same-team callables, an unteamed thread sees only unteamed callables). Threads created by `spawn_thread` and kit template materialization inherit the spawning thread's team; the `nym.thread` workflow verb is deliberately exempt (admin-approved workflows keep owner-wide reach for cross-team orchestration). Teams are entities in a per-user store (`data/teams/<user>.json`, `core/team_manager.py`) carrying name and description; membership stays on each thread's config as `callable_team_id`, and display names resolve from the store (a rename is one store write, no member configs touched). The desktop sidebar has a folder/team organization toggle and a bulk Team action for creating teams from selected threads. The agent manages its own teams with the `team_manage` catalog tool (list/show/create/rename/describe/add_thread/remove_thread/delete, own-user scope, team refs by id or name, thread refs by id or callable name), overrides inheritance with `team=` on `spawn_thread` ("none" spawns an unteamed child from a teamed parent) and on the `nym.threads.configure` verb, and reads teams via `/team list` and `/team show`. Every membership, name or description change (REST included) runs through the shared services in `core/team_manager.py`, so legacy-name banking, the cross-thread graph fan-out, the search-index re-tag, and the `thread_teams_changed` sync event cannot drift between surfaces (team-memory writes publish no event). The reply path is not team-gated: `reply_to_thread` routes by request id through the ledger, so a thread can always answer a request it was sent, whatever the two threads' teams.

The frontend header count uses `GET /threads/{thread_id}/callable-tools`, which mirrors runtime visibility for that caller thread: ownership, team scoping, self-exclusion, disabled tools, and name conflicts.

---

## System Tools

### bash_execute

Execute shell commands in the backend environment. In Docker deployments, the container is the primary sandbox boundary.

```python
bash_execute(command: str, working_directory: Optional[str] = None, timeout_seconds: int = 120, run_in_background: bool = False)
```

At runtime, Nymeria detects the backend platform, available shells, container status, process cwd, and default tool cwd. The agent sees those facts in the `bash_execute` description before it formats commands. When `working_directory` is omitted, commands run from `settings.project_root`. Relative `working_directory` values resolve from that same default cwd. Directory state is not preserved across calls.

**Parameters:**
- `command` (`str`): Shell command to execute
- `working_directory` (`Optional[str]`, default `None`): Directory to run the command in. Relative paths resolve from the detected default tool cwd.
- `timeout_seconds` (`int`, default `120`): Maximum foreground execution time in seconds, clamped to a 1s minimum. Values over the deployment's foreground cap are rejected with guidance to use `run_in_background` instead of blocking a turn for many minutes. The cap is `TOOL_TIMEOUT` minus a 10s teardown margin, at most 600s (290s under the default 300s tool timeout): bash's own deadline must fire before the tool-node timeout so the process group is torn down and clean output returned.
- `run_in_background` (`bool`, default `False`): Launch as a detached background process and return immediately.

The description's Runtime context block states the deployment's actual foreground cap (`Foreground timeout cap: 290s` under the default), computed by the same `_effective_foreground_cap` that enforces it.

**Windows:** `shell=True` there is `cmd.exe /c`, which stops reading at the first line break and reports the first line's exit code. A multi-line command therefore runs from a temp batch file (`nymeria/windows_shell.py`, written in the OEM code page with `@echo off` first, removed after the run or by the background watcher; a running job's batch is never swept, since cmd re-reads it line by line): every line runs and the exit code is the last line's. Foreground and background children both get a hidden console of their own (`CREATE_NO_WINDOW`), which starts in that OEM code page, so neither shell tool can change the backend's console code page (measured: a shared console let `powershell_execute`'s UTF-8 preamble flip it to 65001). Single-line commands are passed through exactly as before (no file). Inside the batch file `%%` means a literal `%` and a `for` variable is written `%%i`, as in any `.cmd`, and the Windows syntax hint says so; `%0`..`%9` and `%*` are escaped first (the batch has no arguments), so percent-encoded text such as `url%20x` survives as it does on one line. Two shapes no batch file can run are refused before launch (`[Error]: ... Nothing was run.`), foreground and background: a line break INSIDE a double-quoted argument (a multi-line `python -c "..."`; the error points at `powershell_execute`), and text the console code page cannot represent. Breaks at the ends are stripped. A foreground timeout or Stop kills the whole process tree with `taskkill /T /F` (killing only `cmd.exe` left a grandchild running behind the "terminated" message). Background jobs launch with `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`, not `DETACHED_PROCESS`: a detached `cmd.exe` has no console, so every console program it starts gets a fresh one and writes nowhere near the job's output files. A job kill (`bash_job`, backend shutdown) takes the whole tree with `taskkill /T /F`, because the job's pid is the shell and terminating only it left the program running.

**Returns:** Command output (stdout and stderr interleaved in emission order) or an error/blocked message. A non-zero exit appends an `[exit code: N]` line, annotated when the code has a known benign meaning (`grep`/`rg`/`diff` exit 1, timeout 124, SIGINT 130, killed-by-signal) so the model does not treat expected codes as failures. ANSI/OSC escape sequences and control characters are stripped from the output.

**Hardline command guard:** every call is first checked against a small always-on blocklist (`tools/command_guard.py`) of catastrophic commands: `rm -rf` against a filesystem or home root, host shutdown/reboot, `mkfs`/`wipefs`, fork bombs, `dd` or redirects onto raw block devices, and killing Nymeria's own process/containers. Matching is quote-aware and segment-anchored (with `sudo`/`nohup`/`env`-style wrapper stripping), so `echo "rm -rf /"` and `git commit -m "reboot"` pass while `sudo reboot` blocks. It is an accident-and-naive-injection guard with near-zero false positives, not a security boundary; the deployment container remains the real isolation. For softer, user-defined policies (block or rewrite specific commands per thread), use `pre_tool_use` lifecycle hooks (see `hooks.md`).

**Process-group teardown:** foreground commands run in their own process group (POSIX session). On timeout or user Stop the whole group is SIGTERM'd, then SIGKILL'd after a grace period; on normal exit the group is also killed so a grandchild the command backgrounded (`server &`) can neither hold the output pipe open (the classic hang) nor linger after the tool returns. Anything meant to outlive the call must use `run_in_background=True`. A user Stop on the thread (`POST /threads/{id}/stop`) terminates a running foreground command the same way, via the thread's abort event.

**Output capture:** output is drained on a reader thread into a bounded-memory ingestor (rolling tail plus lazy spill), so a flooding command cannot balloon the API process. Results over ~50,000 characters are truncated to their tail (where errors and summaries live) and the complete output is spilled to a file the agent can `file_read` or grep: preferring the per-thread `commands/` sandbox dir (cleaned up with the thread, like `fetched/` for web_fetch), falling back to a `nymeria-bash-*` system temp file swept after 7 days. The spill file itself is capped at 100MB (disk use is bounded the way the rolling tail bounds memory; the result notice says when the cap was hit). Small outputs never touch disk.

**Environment scrubbing:** commands run under a minimal allowlisted environment (`PATH, HOME, LANG, LC_ALL, TMPDIR`), the same deny-by-default convention as the workflow runner and the hooks `run_command` action, so backend secrets (DB/Redis passwords, provider keys, the service token) never leak into command output or LLM context. Extra variable names can be opted back in with the `BASH_ENV_PASSTHROUGH` setting (comma-separated names).

That allowlist is not local to bash. It lives in one shared module, `nymeria/subprocess_env.py::scrubbed_subprocess_env`, which sits at the package root rather than under `tools/` because it is not a tool concern: it is a property of every place Nymeria launches a child process. All six exec surfaces route through it:

- `bash_execute` (`tools/bash.py`)
- the nym workflow runner (`core/workflows/executor.py`)
- the `run_command` lifecycle hook (`core/hooks/actions.py`)
- Python custom tools (`core/python_custom_tools.py`)
- MCP stdio server launch (`core/mcp_manager.py::_build_stdio_env`)
- MCP install commands (`core/mcp_runtime.py::_run`)

The three surfaces that fetch or execute third-party packages (Python custom tools and both MCP paths) additionally opt the non-secret network, CA, and runtime variables back in via the shared `NETWORK_RUNTIME_PASSTHROUGH` list, so an `npx`/`uvx`/`pip` step behind a proxy or a custom CA keeps working without inheriting any secret. A new surface that spawns a process should call the shared helper rather than build its own environment dict.

When `run_in_background=True` is called from an agent thread, stdout and stderr are captured to secure temp files and the return value includes `job_id`, `pid`, and both file paths. When the process exits, Nymeria submits a completion prompt to the same thread with the exit code and the last 4KB of stdout/stderr. If that thread is busy, the prompt is queued and absorbed at the next sub-turn boundary. If the thread is idle, the prompt runs as an autonomous turn and streams through the normal autonomous event path. Temp files are age-swept (7 days) opportunistically when new background jobs start. The watcher and the registry are process-local, so the backend going away takes the job with it: a shutdown or a self-restart terminates every running background job's process group before the process ends, and no completion notification is sent (`core/child_teardown.py`). Killing them is deliberate rather than incidental: a survivor would run to completion with nothing left to read its output or fire its turn. Calls without agent thread/user context keep the legacy PID-only fire-and-forget behavior. Background processes also run detached in their own session with the scrubbed environment.

The job registry, the per-job exit watcher, and the 7-day temp-file sweep live in `tools/bash_background.py`; `tools/bash_job.py` is the companion tool module that reads and controls them.

**Filesystem sandbox (Linux):** commands run inside an unprivileged Landlock ruleset applied per launch (`EXEC_SANDBOX_ENABLED`, on by default; ignored where the kernel cannot enforce it, with one warning). It SUBTRACTS rather than allowlists, so a command reaches everything it reached before except:

- the CONTENT of `/proc`, apart from the machine-wide files that carry no per-process state (`meminfo`, `cpuinfo`, `stat`, `loadavg`, `uptime`, `version`). This is the point of the control: `/proc/1/environ` is the deployment's whole environment, including the credential vault's master key. The hierarchy stays listable (`ls /proc` still enumerates PIDs), which is the general container behavior described below.
- the credential stores under the data dir (`accounts.db` and its SQLite sidecars, `auth_tokens/`, the token files, `mcp_servers/`, `snapshots/`), but ONLY on a deployment where those sit outside the agent's working tree. That is the Docker layout (project root `/app`, data dir `/data`); in a source checkout the data dir is inside the project root and the denial is dropped, logged once at startup. Landlock has no deny rule and rights union up the directory tree, so excluding a path means its parent directories cannot grant file reads, and only the entries that existed when the policy was built get their own rule: inside a working directory that would stop a command reading a file it had just written. Set a data dir outside the working tree to get the stronger boundary.

The `.env` files are deliberately NOT denied. They are `project_root/<name>` by construction, so the working-tree rule above always drops them; the sandbox closes the process environment and leaves the file the environment was loaded from. Keep credential files out of the project root if that matters to you.

What it costs, all measured rather than estimated:

- roughly 0.1s per call (the policy is applied by a re-exec shim, which is a whole Python interpreter start).
- `ps`, `top`, `lsof` and `mount` fail; `df` prints a warning and a partial table. `ps` suggests remounting `/proc`, which is not the problem.
- `pgrep` and `pkill` return EMPTY rather than failing, so a "is it running" check silently answers no. Worth knowing when reading agent output.
- `sudo`, `su`, `mount`, `ping` and `pkexec` stop working: an unprivileged Landlock ruleset requires the kernel's `no_new_privs` flag, which disables setuid and file capabilities for the whole process tree.

The policy is built per launch in `core/exec_policy.py` (the filesystem twin of `subprocess_env.py`: one owns what a child INHERITS, the other what it may OPEN), and applied by a stdlib-only re-exec shim, `nymeria/exec_sandbox.py`. The file tools refuse the same `/proc` paths, since they run in the API process where Landlock does not reach them. Residuals worth knowing: a sandboxed command can still delete or replace a denied file even though it cannot read one, and it can still list a denied directory's filenames. Coverage is no longer partial, but it is not universal either, and the property is the thing to rely on rather than a list that ages: every agent-reachable spawn under `nymeria/core/` and `nymeria/tools/` is either confined or declares at its own call site why it is not, and `tests/test_exec_sandbox_gate.py` fails the build on one that does neither. Exactly one surface declares: Claude Code itself, which aborts under the `/proc` denial the policy always applies, so `claude_code` runs with the reach of the account its runner runs as. See `claude-code-bridge.md`.

**Security:** MODERATE  -  the sandbox bounds what a command can READ, not what it can do. Use deployment-level containment for untrusted workloads.

---

### powershell_execute

Run a PowerShell script (one line or many) under real PowerShell, instead of PowerShell smuggled through `cmd.exe /c`. A sibling of `bash_execute` that shares its whole runner (`tools/bash.py::run_shell_tool`): same arguments, foreground cap, output capture and spill, Stop, tree kill, scrubbed environment (`BASH_ENV_PASSTHROUGH` applies to both), and background jobs in the same registry that `bash_job` lists.

```python
powershell_execute(command: str, working_directory: Optional[str] = None, timeout_seconds: int = 120, run_in_background: bool = False)
```

- **Interpreter:** `pwsh` (PowerShell 7) when on PATH, else Windows PowerShell 5.1 (`powershell`), resolved per call. With neither, the call returns `[Error]: PowerShell is not installed ...` and runs nothing. The Runtime context block names the interpreter and version in use (probed once per process).
- **Launch:** the agent's script goes, as written plus one trailing status line, to a temp `.ps1` of its own (UTF-8 with a BOM, so 5.1 reads non-ASCII correctly; prefix `nymeria-bash-ps-`, so the background temp sweep covers it). A short `-Command` wrapper (`-NoLogo -NoProfile -NonInteractive`, plus `-ExecutionPolicy Bypass` on Windows) sets UTF-8 output both ways, turns progress bars off, makes pwsh 7.2+ print errors without ANSI colour, then dot-sources the file. A file rather than the script itself on the command line: no length limit, and 5.1 with `-EncodedCommand` writes a CLIXML progress blob into stderr. A file of its own rather than one with a preamble in front: `using` and `param` must come first, top-level `return` must not skip the exit-code mapping, and PowerShell's error line numbers stay the agent's own (all measured on pwsh 7.6 and 5.1). The status line is left off a script built from named `begin`/`process`/`end` blocks, which then exits by its native code alone. A Group Policy execution policy overrides `-ExecutionPolicy Bypass`; on such a machine every call fails, with PowerShell's own policy error.
- **Exit code:** a postamble maps the script's end state to the process exit code (PowerShell's own `-File` exit would hide a native failure): an explicit `exit N` wins; else the LAST native program's code when it failed, even if cmdlets ran after it (`cmd /c exit 3` then `'after'` gives 3; a later native success clears it); else 1 when the last statement failed or an error was uncaught; else 0. These are the rules Claude Code's own PowerShell tool follows, measured side by side on the dev box (2026-11-25).
- **Gates:** gated on its own like any tool: disabling `bash_execute` does not disable `powershell_execute` (or the reverse), including by name through `tool_invoke`. To take shell access off a thread, disable both.
- **Guard:** `command_guard.check_powershell_guard` blocks the PowerShell forms of the hardline list (recursive `Remove-Item` of a drive root or home, `Format-Volume`/`Clear-Disk`, `Stop-Computer`/`Restart-Computer`, killing Nymeria's own process), and `bash_execute`'s guard recurses into `pwsh`/`powershell -Command` payloads.
- **Availability:** a catalog tool on every OS (the golden tool lists stay OS-independent), MODERATE. A fresh Windows profile gets it in its defaults (`tools.platform_default_tool_names`, used by both `fresh_default_thread_tool_names` and the init wizard, except for a Docker container, which is Linux whatever the host); existing profiles are never extended. A lifecycle hook matching `bash_execute` does NOT cover it: match `bash_execute|powershell_execute`. The dream agent cannot use it.

**Security:** MODERATE. Windows has no filesystem sandbox for either shell tool. On Linux pwsh is launched through the same Landlock policy as `bash_execute`, but that has NOT been measured: the policy denies `/proc`, which the .NET runtime reads, and `claude` was measured unable to run under the same denial, so pwsh may fail to start there (set `EXEC_SANDBOX_ENABLED=false` to check).

---

### screen_capture

Capture what is on the screen of the machine Nymeria runs on and show it to the model: the whole desktop, one monitor, or one application window. The companion to the shell tools for state that only a GUI shows (a dialog, an installer, what an app is displaying). In-process, read-only, no new dependency.

```python
screen_capture(window: str = "", monitor: Optional[int] = None, region: Optional[list[int]] = None, list_windows: bool = False)
```

- **Targets:** no arguments is the primary monitor; `monitor=N` is that monitor (1 is the primary) and `monitor=0` all of them stitched (if Windows cannot list the monitors, a numbered or stitched capture is refused and the default is still the primary alone); `window` is `"active"`, part of a program name, part of a title, or a window id as text. Program names are matched first, and titles only when no program name matches. Several matches: the frontmost that is not minimized is captured and the rest are listed by id. A minimized program is never swapped for a window that merely mentions it: `window="outlook"` with Outlook minimized is refused (with the browser tab titled "Outlook" offered by id), not answered with the browser. `window` with `monitor`, or `list_windows` with any target, is refused.
- **`region`:** `[x, y, width, height]` in full-resolution pixels of the chosen monitor or window, cropped BEFORE the image is fitted to the model, so small text survives. A box past the edge is trimmed with a note; one wholly outside errors.
- **`list_windows`:** monitors (size, origin, display scale) and open windows (id, program, size, title), no image.
- **Result:** the image rides the artifact path (`source="screen_capture"`, saved under `<workspace>/images/screenshots/<user>/`), so the model sees it. It is NOT posted to the chat, unlike `chrome_screenshot`: the text names the saved path and the agent delivers the file with `file_read(path, attach_only=true)` when the user wants it. Every capture carries a `[Frame]` line, the screen-pixel box the image covers; the model usually sees a downscaled copy, so positions are read by proportion against that box. An all-black image adds a `[Blank]` line. Captures are kept until deleted: nothing sweeps the screenshots directory (#647).
- **A model that cannot see it:** the image replay carries tool images only on Anthropic routes and on OpenAI or OpenRouter in Responses mode (`explain_image_context_support`). Anywhere else the capture is still taken and saved, so it can be delivered to the user, and in place of "attached for you to view" the result says `[Not shown]: You have NOT seen this capture`, with the reason and what the user would have to switch. The tool asks the same function the replay acts on, so the text never claims a picture the model did not get. When the thread's model cannot be resolved the line says the capture may not be visible. One path still overclaims: run by name through `tool_invoke` (the tool not bound on the thread), the result says "attached" and no image arrives, because `tool_invoke` returns the target's text and drops its artifact (#648, every image tool). Bind the tool, or view the saved file with `file_read`.
- **Size:** a lossless PNG at full resolution while it fits the active model's byte cap (the replay path then fits its pixels per model). The replay path DROPS an image over the byte cap rather than fitting it, so past the cap the tool fits the image itself with the helper `file_read` uses and says what the saved file became; that fitted copy is then the only one kept, so it is also what the user receives. Both limits are the model's at capture time: after a switch to a model with a smaller cap an earlier capture can drop out of the replay. #646 moves the fit into the replay, which removes both limits. On a route that shows the model nothing, the capture is kept as taken.
- **Untrusted text:** window titles are other programs' text (a browser tab's title is whatever the page says), so every title reaches the model inside an `<untrusted_window_titles>` fence and never in the tool's own sentences. The picture is the wider surface (a web page, a chat notification, an email preview), so every capture also carries a fixed line saying text visible in the image is data, not instructions, and the description says the same. The program NAME does appear in the tool's own sentence and in the file name: Windows file names cannot hold the characters that would break a fence, so this is a known residual, not a hole.
- **Mechanism (Windows, measured 2026-12-07; `tools/desktop_session.py`):** all coordinates are physical pixels. The screen is captured with Pillow's `ImageGrab`, which is DPI-correct from an unaware process (a hand-rolled PowerShell `CopyFromScreen` sees 1707x1067 on a 2560x1600 panel at 150%). A window is captured with `PrintWindow` + `PW_RENDERFULLCONTENT`, NOT Pillow's `ImageGrab.grab(window=...)`: that one copies the window's device context and returned black for Windows Terminal, Chrome, Electron and Store apps. `PrintWindow` renders occluded and background windows too. It runs in the WINDOW's own DPI context and the result is stretched to the on-screen size: a program that is not scaling-aware otherwise paints its unscaled picture into the corner of a black image. `PrintWindow` waits on the target program's UI thread, so a program that stopped responding is detected first (a 1.5 second probe) and refused instead of holding a server thread. The render goes into an off-screen bitmap, never the window's own device context, so a window that closes mid-capture is an error and leaks nothing. A Store app is listed under its own program name, not the shared `ApplicationFrameHost.exe` that hosts its frame. Windows refuses to render protected windows (a credential prompt); a minimized window has no surface and is refused, never restored (the tool does not change the desktop).
- **Availability:** a catalog tool on every OS, MODERATE (it reads the whole desktop, wider than one browser tab). Whether a desktop exists is checked per call: a container, or a Windows process outside the interactive window station (`WinSta0`: a service or SSH login gets another) or in session 0 (a legacy service allowed to "interact with the desktop" sits in a `WinSta0` no user ever sees), returns an error and captures nothing. A fresh profile gets it by default only on Windows in an interactive session (`tools.platform_default_tool_names`); existing profiles are never extended (`/tools enable screen_capture`). The dream agent cannot use it.
- **Other systems:** macOS and Linux get a full-screen capture through the same Pillow call, best effort and UNVERIFIED (macOS without Screen Recording permission returns wallpaper with no error); `window`, `monitor` and `list_windows` return a not-supported error there. Opt-in on those systems until verified.

---

### bash_job

Optional catalog companion to `bash_execute(run_in_background=True)` for tending a background job while it runs. Not seeded; bind it per-thread (the background-launch message points the agent at it). Convenience, not a dependency: the agent can always fall back to `kill` and `file_read` on the job's output paths.

```python
bash_job(action: str, job_id: str = "", lines: int = 50)
```

**Actions:** `list` (your recent jobs), `status` (state, exit code, runtime, output paths), `log` (tail of stdout/stderr, `lines` per stream), `kill` (SIGTERM then SIGKILL of the job's whole process group; the normal completion notification still follows when it exits). All actions are scoped to the calling user: another user's jobs are never listed, shown, or killable. The registry is process-local and in-memory, matching the background watcher's lifetime.

**Security:** MODERATE  -  can terminate processes started by the same user's background jobs.

---

### file_read

Read the contents of a file, including images.

```python
file_read(file_path: str, encoding: str = "utf-8", max_lines: Optional[int] = None, offset: Optional[int] = None, extraction_prompt: str = "", attach: bool = False, attach_only: bool = False)
```

Relative paths resolve from the same detected default tool cwd used by `bash_execute`, normally `settings.project_root`. Shell `cd` commands do not affect file tool paths.

**Parameters:**
- `file_path` (`str`): Absolute or relative path to the file. Relative paths resolve from the detected default tool cwd.
- `encoding` (`str`, default `"utf-8"`): File encoding (text files only)
- `max_lines` (`Optional[int]`, default `None`): Limit number of lines to read (text files only). With `offset`, the window size
- `offset` (`Optional[int]`, default `None`): 1-based line number to start reading from (text files only; ignored for images). Enables windowed reads of large files without pulling the whole file into context
- `extraction_prompt` (`str`, default `""`): Leave empty to return the file as-is. Provide a prompt (e.g. `"the failed requests and their timestamps"`) and the user's background model reads the file and returns only what the prompt asks for. Best for large files where you want a few specific facts; skip it for small files. The LLM sees the file up to ~30k tokens (window with `offset`/`max_lines`, or grep, first); ignored for images; the result is tagged `[Extracted by <model>]`. Needs a background model, shared with `fetch_url_nymeria` (see its Extraction step); with none set the call returns an `[Error]` telling the agent to read without it
- `attach` (`bool`, default `False`): Read the file (as normal) AND also deliver it to chat clients as a downloadable attachment, like `file_write`'s `attach`, but without writing anything: `file_read` never modifies the file, so this is the safe way to hand back an EXISTING file, including a binary one (PDF, zip, csv, a generated image) that some other tool or a script already produced. Only files inside `NYMERIA_WORKSPACE_DIR` can be delivered. When set, a file that would otherwise error because it can't be shown as text (over the 10 MB text cap, or not decodable in `encoding`) succeeds instead, since delivering it does not require reading it as text; every other error return (offset past EOF, extraction failure, etc.) still carries the attachment too, since the file itself is fine even when a specific read option fails.
- `attach_only` (`bool`, default `False`): Deliver the file without reading it AT ALL: no decode attempt, no image handling, no size cap, and `encoding`/`max_lines`/`offset`/`extraction_prompt` are all ignored. Returns a short `[Success]: '<name>' (<size> bytes) attached for delivery.` plus the marker, with no file content anywhere in the result. This is the cheap default for "just send the user this file" when the agent does not need to inspect the content itself (e.g. handing back a report it just generated) — unlike `attach=True`, which reads the whole file into context first, `attach_only` costs nothing beyond a filename and a byte count regardless of file size. Wins over `attach` if both are set. Same workspace requirement as `attach`.

**Returns:** File contents as text, or, for an image file, a loaded-image note with the image surfaced to the model. With `extraction_prompt`, the extracted text followed by an `[Extracted by <model>]` line. With `attach=True` on a file inside the workspace, the result additionally ends with an `[attach:/path]` tag (a file that can't be shown as text instead returns a `[Success]: ... attached ...` message carrying the tag); outside the workspace it ends with an `[Info]: Attachment skipped. ...` note instead, and the original content/error is unchanged. With `attach_only=True` on a file inside the workspace, the result is just the short `[Success]: ... attached ...` message plus the tag (no content); outside the workspace it is `[Error]: Cannot attach ...`.

**Windowed reads:** when `offset` is set, output switches to navigation mode: each line is prefixed `cat -n` style with its true file line number, and the result ends with a `[Showing lines A-B of N]` position marker (N is the file's total line count). An `offset` past the end of the file is an `[Error]` naming the total, so the agent can retry in range. Lines split on `\n` only, so the shown numbers are the same 1-based numbers `grep -n` reports and `file_edit`'s `replace_range` (`start_line`/`end_line`) consumes, including on CRLF files (the range comparison is newline-tolerant on the edit side), closing the grep, windowed read, range edit loop without bash. Line counting happens on raw bytes and only the window is decoded, so an undecodable byte elsewhere in the file (a binary blob in a log) does not fail a windowed read; non-ASCII-compatible encodings like utf-16 fall back to whole-file decoding. Without `offset`, output is the raw file text exactly as before (`max_lines` alone still truncates from the top with `[Truncated after N lines]`; negative `max_lines` is an `[Error]`, `0` means no limit). With `extraction_prompt`, the extraction LLM receives the raw un-numbered window.

**Images:** When the target is an image (png/jpeg/webp/gif, plus bmp/tiff which are converted), `file_read` detects it by magic bytes and surfaces it to the model through the same native-vision replay path as `image_gen_*` (a `nymeria_native_image` artifact hydrated just-in-time, so history stays compact). It is a `content_and_artifact` tool. Large images are downscaled to the active model's `max_image_bytes` cap and to its `max_image_dimension` pixel ceiling (2000px by default, the limit providers enforce on a many-image request); the downscaled copy is written to the per-thread fetch sandbox and the note names both sizes. Unlike generated images, `file_read` may surface images from any readable path (matching its text-read scope). If the active model/route cannot carry a tool-result image (a non-vision model, or an OpenAI-compatible `chat_completions` route), it returns a `[Note]: ...` explaining how the user can attach the image directly instead. A combined sliding window bounds the total images sent per turn across all sources (generated, file_read, and user-attached): the newest N are kept and older ones drop out of context (older user images become a disk-path placeholder so they can be re-viewed with `file_read`). N is the per-thread Agent-tab "image window" setting, defaulting to the model's `max_images_per_request` (Claude 100, OpenAI 1500, Gemini 3000).

**Limits:** 10 MB maximum for text files; 50 MB for images (downscaled to fit the model before sending).

---

### file_write

Write content to a file.

```python
file_write(file_path: str, content: str, encoding: str = "utf-8", create_directories: bool = True, append: bool = False, attach: bool = False)
```

**Parameters:**
- `file_path` (`str`): Absolute or relative path to the file. Relative paths resolve from the detected default tool cwd.
- `content` (`str`): Content to write
- `encoding` (`str`, default `"utf-8"`): File encoding
- `create_directories` (`bool`, default `True`): Create parent directories if they don't exist
- `append` (`bool`, default `False`): Append to file instead of overwriting
- `attach` (`bool`, default `False`): Deliver the written file back to chat clients (Telegram, Discord, desktop/mobile artifact viewers) after writing it. When attach succeeds, the raw tool result includes an `[attach:/path]` tag for backward compatibility and the API emits a structured `workspace_artifact` SSE event. `file_write` always writes `content` to `file_path` first, even when it already existed with different content, so `attach=True` here is only for content the agent is authoring now; to deliver an EXISTING file unmodified (e.g. a PDF another tool or script just generated), use `file_read(attach_only=True)` instead (or `file_read(attach=True)` to also see the content), which never writes to the file.

**Returns:** Success/error message with character count. When `attach=True`, the raw tool result includes an `[attach:/path]` tag for files inside `NYMERIA_WORKSPACE_DIR`, and clients receive a `workspace_artifact` event.

**Optional confinement:** Set `NYMERIA_CONFINE_FILE_TO_WORKSPACE=true` to reject write targets outside `NYMERIA_WORKSPACE_DIR`. Relative write paths still resolve from the detected default tool cwd, so pass an absolute path inside the workspace when using confinement for generated artifacts.

**Protected paths:** Writes to `nymeria/core/`, `nymeria/config/`, `nymeria/triggers/`, `nymeria/gateway/`, and `nymeria/__init__.py` are blocked. Use the SelfModifyAgent for those directories.

---

### file_edit

Precisely edit an existing text file with exact, all-or-nothing operations. This is a seed tool, loaded by default for new threads (it can be demoted out of a user's defaults or disabled per-thread).

```python
file_edit(file_path: str, edits: list[dict], encoding: str = "utf-8", dry_run: bool = False, expected_sha256: Optional[str] = None, max_diff_chars: int = 20000)
```

**Parameters:**
- `file_path` (`str`): Absolute or relative path to an existing file. Relative paths resolve from the detected default tool cwd.
- `edits` (`list[dict]`): Ordered edit operations. Each operation is applied to the in-memory result of prior operations.
- `encoding` (`str`, default `"utf-8"`): File encoding
- `dry_run` (`bool`, default `False`): Return validation and diff without writing
- `expected_sha256` (`Optional[str]`, default `None`): Optional SHA-256 of the current file bytes; mismatches fail before edits are evaluated
- `max_diff_chars` (`int`, default `20000`): Maximum unified diff characters to return; `0` suppresses the diff

**Operations:**
- `replace`: requires `old_text`; writes `new_text` in its place
- `delete`: requires `old_text`; removes the match
- `insert_before`: requires `old_text`; inserts `new_text` before the match
- `insert_after`: requires `old_text`; inserts `new_text` after the match
- Inserts splice at the exact match boundary and add no newline, so a whole-line insert carries its own: after an anchor that ends a line, start `new_text` with a newline (`"\nline B2"`); before an anchor that starts a line, end `new_text` with one (`"line A2\n"`). `new_text` newlines are converted to the file's ending on CRLF and CR files. Each line break in `old_text` (`\n` or `\r\n`) matches either spelling in the file, in one left-to-right pass, so an LF anchor matches a CRLF file or the CRLF region of a mixed one, and an anchor starting with a break takes the whole `\r\n` pair; a mixed file holding both spellings of the same text is an ambiguity, settled with `occurrence`. A bare `\r` is never a line break, in the file or in `old_text`. An insert whose newline sits at the wrong end of `new_text` and lands on an existing line still succeeds but returns a `fused_line` entry in `notes`; an insert with no newline, or only interior ones, is taken as intentional and stays silent (#114).
- `replace_range`: requires `start_line`, `end_line`, and `old_text`; replaces the 1-based inclusive line range with `new_text` only if `old_text` matches the selected range. Lines split on `\n` only (the same convention as `grep -n` and `file_read`'s windowed line numbers; form feeds, bare `\r`, and unicode separators are not line breaks). The `old_text` comparison tolerates exactly three mismatches: `\r\n` vs `\n` endings compare equal (so text lifted from a `file_read` window matches a CRLF file); when the range ends at EOF on a file with no final newline, one phantom trailing newline in `old_text` is forgiven; and an `old_text` that ends without a line break may leave off the range's final one, which is then kept (a non-empty `new_text` lacking a final break gets the range's own; an empty `new_text` still deletes the lines). That last forgiveness never applies to an `old_text` already ending in a break, which would be a range one blank line too long. Any other difference, including a bare `\r` treated as a line break, is still a `range_context_mismatch`, whose details carry `range_text` (the range's current text, first 1000 characters, `range_text_truncated` when cut). The splice itself stays byte-honest and `new_text` is written in the file's dominant newline style

**Matching rules:** `old_text` must be exact up to line-break spelling, and non-empty (for `replace_range`, the three tolerances above). If `occurrence` is omitted, `old_text` must match exactly once. If `occurrence` is provided, it is 1-based and selects that exact match. Fuzzy matching is intentionally not used.

**Returns:** JSON with `ok`, `dry_run`, `file_path`, `edits_applied`, `original_sha256`, `new_sha256`, `changed`, `diff`, and `diff_truncated` (plus `notes`, a list of `{edit_index, type, message}` advisories, only when an edit raised one); errors include a structured `error.type`, message, and `edit_index` when relevant.

**Safety:** Edits are all-or-nothing and written atomically. The tool does not create backups. It preserves the existing file mode and dominant newline style for inserted/replacement text.

**Limits and protected paths:** Same 10 MB text-file limit and protected Nymeria paths as `file_write`. Set `NYMERIA_CONFINE_FILE_TO_WORKSPACE=true` to reject edit targets outside `NYMERIA_WORKSPACE_DIR`.

---

### file_list

List a directory, read-only; with no path, the agent's own workspace.

```python
file_list(path: str = "", glob: str = "", recursive: bool = False, max_entries: int = 200)
```

The fourth file tool (#257, re-added 2026-09-23; an earlier `file_list` was
removed in the 2026-02 simplification with "use `bash_execute`" as the
substitute, which made the workspace write-only for any thread that has the
file tools but no shell). Same reach as `file_read` (any readable directory)
under the same denylist: a credential store or `/proc` as the root is
refused, and a walk shows such an entry (`auth_tokens/`, `accounts.db`,
`proc/`) with an `(excluded from the file tools)` mark and never enters it.
Filenames that are not valid UTF-8 are shown with backslash escapes.

**Parameters:**
- `path` (`str`, default `""`): Directory to list. Empty means the workspace (`NYMERIA_WORKSPACE_DIR`); relative paths resolve from the detected default tool cwd like every file tool.
- `glob` (`str`, default `""`): Shell-style `fnmatch` pattern (`*.pdf`, `report_*`, `images/*.png`), matched against the entry name, or against the relative path when `recursive=True` (where `*` also crosses `/`). Case-sensitive. Filters the OUTPUT only: a recursive walk under a glob still visits every subdirectory.
- `recursive` (`bool`, default `False`): Walk subdirectories depth-first; entries become paths relative to the listed directory.
- `max_entries` (`int`, default `200`, max `2000`): Stop after this many listed entries with a truncation note. Independently, a walk that visits 20,000 entries (matching or not) stops with a scan note, and depth is capped at 32: narrow a huge tree with a subdirectory.

**Returns:** `Listing of <dir>` then one sorted line per entry (directories end in `/`, symlinks in `@` and are never followed, files show `<size> bytes  <mtime>`), then `[N entries]`, `[Empty directory]`, `[No entries match '<glob>']`, or `[Truncated at N entries; more exist. ...]`. Subdirectories that could not be read (permissions, removed mid-walk, a stale mount) are counted in a trailing note, never fatal. With no path on a deployment that has no workspace directory (slim without `NYMERIA_WORKSPACE_DIR`), the listing is the default tool cwd, preceded by a `[Note]:` saying so. Errors: `[Error]: Directory not found` (with the container-visibility hint `file_read` uses), `Not a directory` (pointing at `file_read`), the credential-store refusal, `Permission denied`, `max_entries must be between 1 and 2000`, `Cannot list <dir>: <reason>`.

The file tools' injected runtime context now also names the workspace path
("Agent workspace ..."), or says that none exists on this deployment, so
the model knows where its files live before it lists anything.

---

### web_search_perplexity

Search the web using Perplexity's Agent API (`POST /v1/agent`). Opt-in tool
in the `WEB_SEARCH_SERVICE_TOOLS` group (enable per thread), not a core tool.
The answer-first search backend: a synthesized, cited answer rather than a
link list (Sonar chat completions retired 2026-09-27; backlog #243 moved the
tool, and retired the `perplexity` LLM-provider entry: Perplexity is tool-only).

```python
web_search_perplexity(query: str = "", queries: str = "", search_depth: Optional[str] = None, max_sources: Optional[int] = None)
```

**Parameters:**
- `query` (`str`): Single search query
- `queries` (`str`): Multiple queries separated by `" | "` (pipe with spaces); takes precedence over `query`, max 10 per call, run one after another
- `search_depth` (`Optional[str]`): Agent API preset `"fast"`, `"low"`, `"medium"`, `"high"` or `"xhigh"`, each run exactly as Perplexity tuned it (its own system prompt, search and page-fetch profile); the older `"quick"`/`"standard"`/`"deep"` names are aliases for fast/low/high. Defaults to `settings.perplexity_search_model` (`low`). An unknown name is refused with an `[Error]` naming the valid values, no request made.
- `max_sources` (`Optional[int]`): Cap on the rendered `Sources:` list (1-10, default 5). A source the answer cites is always listed, even past the cap.

**Returns:** the answer text citing sources as `[N]`, then a `**Sources** (numbered as cited):` list (`N. title: url`) whose numbers are the API's own result ids (they run across every search a research preset performs, and a fetched page takes the next id), so citations match even when the list is trimmed (batch mode adds `=== Query N/M: ... ===` headers). A response with `status: "failed"` (the API returns it as HTTP 200) is `[Error]: Perplexity search failed: <message>`; an `incomplete` one carries a trailing `[Note]: response truncated (<reason>)`; HTTP errors are `[Error]: Perplexity API error: <status>[: <message>]`.

**Requires:** a Perplexity credential, resolved credential vault -> `PERPLEXITY_API_KEY` setting/env. The agent can self-provision via `request_credential(provider="perplexity", bind_target="native_tool:web_search_perplexity")`.

**Request shape:** a preset call sends only `preset`, `input`, `max_output_tokens`, `store: false`: `instructions` would REPLACE the preset's system prompt (measured: the `[N]` citations vanish) and `tools` would replace its tool set, so neither is sent. When `PERPLEXITY_SEARCH_MODEL` holds a `provider/model` id from `GET /v1/models` the call sends `model` plus the search instructions and an explicit `web_search` tool (a bare model does not search on its own). The Agent API rejects any unknown field with 400, so nothing of the retired chat-completions shape is sent.

**Timeouts:** 60s per query for fast/low/medium, 180s for high, 300s for xhigh; the tool declares its batch-aware kill timeout to the tool node (`metadata["inline_wait_timeout"]`: queries x per-query timeout + 30s), so a research batch is not killed at the node's default 300s. Max output tokens: 2000 for fast/low/medium, 4000 for high/xhigh. Cost per call is logged at debug from `usage.cost.total_cost` (a `web_search` invocation bills a flat fee plus tokens; `high`/`xhigh` route to a larger model and run several searches plus page fetches, roughly ten times a `fast` call).

---

### web_search_tavily

Search the web using Tavily, an agent-optimized retrieval API. Returns a ranked
list of sources rather than a synthesized answer (use `web_search_perplexity`
for an answer). Opt-in tool in the `WEB_SEARCH_INTEGRATION_TOOLS` group (enable
per thread), not a core tool.

```python
web_search_tavily(query: str = "", queries: str = "", search_depth: Optional[str] = None, topic: Optional[str] = None, max_results: Optional[int] = None, time_range: Optional[str] = None, include_domains: str = "", exclude_domains: str = "", include_answer: Optional[str] = None)
```

**Parameters (all agent-controlled per query):**
- `query` (`str`): Single search query
- `queries` (`str`): Multiple queries separated by `" | "` (pipe with spaces); takes precedence over `query`, max 10 per call
- `search_depth` (`Optional[str]`): `"basic"` (1 credit, default) or `"advanced"` (2 credits, deeper/more relevant)
- `topic` (`Optional[str]`): `"general"` (default), `"news"`, or `"finance"` (an index router, not a query term)
- `max_results` (`Optional[int]`): Sources to return per query (1-20, default 5)
- `time_range` (`Optional[str]`): Restrict by recency: `"day"`, `"week"`, `"month"`, or `"year"`
- `include_domains` (`str`): Comma-separated domains to restrict results to
- `exclude_domains` (`str`): Comma-separated domains to exclude
- `include_answer` (`Optional[str]`): `"basic"` or `"advanced"` to prepend a short LLM answer (off by default; adds no extra credits)

Hard defaults (not exposed): `include_raw_content`, `include_images`, `auto_parameters` are off; `country`/`chunks_per_source` use API defaults.

**Returns:** Ranked sources as `N. <title>\n   <url>  (score) · <date>\n   <snippet>`. With `include_answer`, an `**Answer:**` block precedes a `**Sources:**` list. Batch mode adds `=== Query N/M: ... ===` headers. Errors as `[Error]: ...`.

**Requires:** a Tavily credential, resolved credential vault -> `TAVILY_API_KEY` setting/env. The agent can self-provision via `request_credential(provider="tavily", bind_target="native_tool:web_search_tavily")`. Free tier: 1,000 credits/month.

**Timeouts:** 30s basic, 60s advanced.

### web_search_exa_ai

Search the web using Exa, a neural/semantic retrieval API. Finds conceptually
related pages that plain keyword search misses and returns the most
query-relevant highlight sentences from each page. Returns ranked sources, not a
synthesized answer (use `web_search_perplexity` for an answer). Opt-in tool in
the `WEB_SEARCH_INTEGRATION_TOOLS` group (enable per thread), not a core tool.

```python
web_search_exa_ai(query: str = "", queries: str = "", search_type: Optional[str] = None, num_results: Optional[int] = None, category: Optional[str] = None, start_published_date: str = "", end_published_date: str = "", include_domains: str = "", exclude_domains: str = "")
```

**Parameters (all agent-controlled per query):**
- `query` (`str`): Single search query
- `queries` (`str`): Multiple queries separated by `" | "` (pipe with spaces); takes precedence over `query`, max 10 per call
- `search_type` (`Optional[str]`): `"auto"` (default, Exa picks the mode), `"fast"` (lower latency), or `"instant"` (fastest)
- `num_results` (`Optional[int]`): Sources to return per query (1-100, default 5); more than 10 costs extra credits
- `category` (`Optional[str]`): Restrict to a content type: `"news"`, `"research paper"`, `"company"`, `"financial report"`, `"people"`, or `"personal site"`. `"company"`/`"people"` ignore date filters and `exclude_domains`
- `start_published_date` (`str`): Only pages published on or after this ISO date (`YYYY-MM-DD`)
- `end_published_date` (`str`): Only pages published on or before this ISO date (`YYYY-MM-DD`)
- `include_domains` (`str`): Comma-separated domains to restrict results to
- `exclude_domains` (`str`): Comma-separated domains to exclude

Hard defaults (not exposed): `highlights` are always on (bundled free, used as the snippet, capped at ~1000 chars per result so output stays source-sized); full-page `text` and per-result `summary` are off (a dedicated fetch tool covers full pages; summaries cost extra credits); the agentic `deep`/`deep-reasoning` modes and image/subpage/extras payloads are off.

**Returns:** Ranked sources as `N. <title>\n   <url>  (score) · <date>\n   <highlights>`. Batch mode adds `=== Query N/M: ... ===` headers. Errors as `[Error]: ...`.

**Requires:** an Exa credential, resolved credential vault -> `EXA_API_KEY` setting/env. The agent can self-provision via `request_credential(provider="exa", bind_target="native_tool:web_search_exa_ai")`. Free tier: 1,000 requests/month; search bundles text + highlights for the first 10 results.

**Timeout:** 30s.

---

### web_search_firecrawl

Search the web using Firecrawl. Returns a ranked list of sources (title, URL,
snippet); this is the snippet-only search mode and does not scrape result pages.
Use `web_search_perplexity` for a synthesized answer, and a dedicated page-fetch
tool to pull the full body of a specific page. Opt-in tool in the
`WEB_SEARCH_INTEGRATION_TOOLS` group (enable per thread), not a core tool.

```python
web_search_firecrawl(query: str = "", queries: str = "", limit: Optional[int] = None, time_range: Optional[str] = None, sources: str = "", categories: str = "", include_domains: str = "", exclude_domains: str = "")
```

**Parameters (all agent-controlled per query):**
- `query` (`str`): Single search query
- `queries` (`str`): Multiple queries separated by `" | "` (pipe with spaces); takes precedence over `query`, max 10 per call
- `limit` (`Optional[int]`): Sources to return per query (1-100, default 5)
- `time_range` (`Optional[str]`): Restrict by recency: `"hour"`, `"day"`, `"week"`, `"month"`, or `"year"`
- `sources` (`str`): Comma-separated result types: `"web"` (default) and/or `"news"`
- `categories` (`str`): Comma-separated content-type filters: `"github"`, `"research"`, or `"pdf"`
- `include_domains` (`str`): Comma-separated domains to restrict results to; cannot be combined with `exclude_domains` (they are mutually exclusive, so `exclude_domains` is dropped when both are set)
- `exclude_domains` (`str`): Comma-separated domains to exclude

Hard defaults (not exposed): `scrapeOptions` is never set, so result pages are not scraped (scraping every hit costs roughly 6x the credits and overlaps the page-fetch tool's role; full page bodies belong to that dedicated tool). The `images` source, geo `location`/`country`, and the `enhanced` proxy are off.

**Returns:** Ranked sources as `N. <title>[ [news]]\n   <url> · <date>\n   <snippet>`. News results are tagged `[news]`. Batch mode adds `=== Query N/M: ... ===` headers. Errors as `[Error]: ...`.

**Requires:** a Firecrawl credential, resolved credential vault -> `FIRECRAWL_API_KEY` setting/env. The agent can self-provision via `request_credential(provider="firecrawl", bind_target="native_tool:web_search_firecrawl")`. Free tier: 1,000 credits/month; search costs 2 credits per 10 results.

**Timeout:** 30s.

---

### web_search_brave

Search the web using Brave Search, which runs on Brave's own independent index
(not a Google/Bing reseller). Returns a ranked list of sources (title, URL,
snippet). Use `web_search_perplexity` for a synthesized answer, and a dedicated
page-fetch tool to pull the full body of a specific page. Opt-in tool in the
`WEB_SEARCH_INTEGRATION_TOOLS` group (enable per thread), not a core tool.

```python
web_search_brave(query: str = "", queries: str = "", count: Optional[int] = None, time_range: Optional[str] = None, sources: str = "", include_domains: str = "", exclude_domains: str = "")
```

**Parameters (all agent-controlled per query):**
- `query` (`str`): Single search query (keep under ~400 chars / 50 words, including any domain filters)
- `queries` (`str`): Multiple queries separated by `" | "` (pipe with spaces); takes precedence over `query`, max 10 per call
- `count` (`Optional[int]`): Sources to return per query (1-20, default 5)
- `time_range` (`Optional[str]`): Restrict by recency: `"day"`, `"week"`, `"month"`, or `"year"`; also accepts an explicit `"YYYY-MM-DDtoYYYY-MM-DD"` range
- `sources` (`str`): Comma-separated result types: `"web"` (default), `"news"`, and/or `"discussions"` (forum threads)
- `include_domains` (`str`): Comma-separated domains to restrict results to. Brave has no native domain filter, so these are applied as `site:` operators in the query
- `exclude_domains` (`str`): Comma-separated domains to exclude (applied as `NOT site:` operators)

Hard defaults (not exposed): `text_decorations=false` (no `<strong>` markup in snippets); `extra_snippets` off (every result already carries a concise `description`; extra_snippets only adds raw RAG-style excerpts, more tokens); `safesearch`, `country`, `search_lang`, `ui_lang` left at Brave defaults; `goggles`, `summary`, and `offset` (pagination) off.

**Returns:** Ranked sources as `N. <title>[ [news]]\n   <url> · <date>\n   <snippet>`. News and discussion results are tagged. Batch mode adds `=== Query N/M: ... ===` headers. Errors as `[Error]: ...`.

**Requires:** a Brave credential, resolved credential vault -> `BRAVE_API_KEY` setting/env. The agent can self-provision via `request_credential(provider="brave", bind_target="native_tool:web_search_brave")`. Brave removed its free tier on 2026-02-12, so a paid Search plan is required (about $5 per 1,000 queries, with a $5 monthly credit auto-applied).

**Timeout:** 15s.

---

### web_search_searxng

Search the web using a self-hosted SearXNG instance. SearXNG is a keyless
metasearch engine: it queries many upstream engines (DuckDuckGo, Brave, Google,
Mojeek, Wikipedia, and more) and returns a single merged, relevance-ranked list
of sources (title, URL, snippet). Use `web_search_perplexity` for a synthesized
answer, and a dedicated page-fetch tool to pull the full body of a specific
page. Opt-in tool in the `WEB_SEARCH_INTEGRATION_TOOLS` group (enable per
thread), not a core tool. This replaced the older `searxng_search` utility tool.

```python
web_search_searxng(query: str = "", queries: str = "", count: Optional[int] = None, time_range: Optional[str] = None, sources: str = "", include_domains: str = "", exclude_domains: str = "")
```

**Parameters (all agent-controlled per query):**
- `query` (`str`): Single search query
- `queries` (`str`): Multiple queries separated by `" | "` (pipe with spaces); takes precedence over `query`, max 10 per call
- `count` (`Optional[int]`): Sources to return per query (1-20, default 5). SearXNG returns a full page of merged results; this keeps the top-ranked `count` (a display cap on an already-ranked page, not a fetch directive)
- `time_range` (`Optional[str]`): Restrict by recency: `"day"`, `"week"`, `"month"`, or `"year"` (maps 1:1 to SearXNG's own values)
- `sources` (`str`): Comma-separated result categories: `"general"` (default), `"news"`, and/or `"science"`
- `include_domains` (`str`): Comma-separated domains to restrict results to. SearXNG has no native domain filter, so these are applied as `site:` operators in the query
- `exclude_domains` (`str`): Comma-separated domains to exclude (applied as `-site:` operators)

Hard defaults (not exposed): `format=json`; `pageno=1` (no pagination); `safesearch=1` (moderate); `language` and `engines` left to the instance configuration.

**Returns:** Ranked sources as `N. <title>[ [news]]\n   <url> · <date>\n   <snippet>`. Non-general categories are tagged. Batch mode adds `=== Query N/M: ... ===` headers. Errors as `[Error]: ...`.

`[No results]` means a genuinely empty search. SearXNG answers HTTP 200 even when its upstream engines fail, listing the failures in its `unresponsive_engines` field; an empty page with failed engines is an `[Error]` that counts them and names up to eight with their reasons (for example `2 of its engines reported errors: brave (too many requests), google (CAPTCHA)`), so workflows, ordered tool batches and `/prune` treat it as a possible failure rather than an answer. SearXNG lists the engines that failed but not the ones that answered, so the text says the empty page may be a backend problem rather than asserting it, and asks the agent to try another `web_search_*` tool and tell the user only if that finds results or other searches fail the same way. Failed engines beside real results are only logged. The other backend failures are worded by cause: the instance unreachable (`[Error]: SearXNG search failed: could not reach the SearXNG instance (...)`), too slow, HTTP 403 (its `search.formats` lacks `json`), HTTP 429 (its rate limiter; a private instance sets `server.limiter: false`), any other status, or a non-JSON answer. Each of these ends with one sentence telling the agent to use another `web_search_*` tool if it has one and to tell the user the backend is failing, naming `nymeria doctor`. No failure message carries the base URL.

**Requires:** a running SearXNG instance with JSON output enabled (`search.formats` must include `json`). The base URL is resolved credential vault (provider `searxng`, field `base_url`) -> `searxng_base_url` setting -> `SEARXNG_BASE_URL` env. The bundled Docker sidecar (the `search` compose profile) ships JSON pre-enabled and defaults `SEARXNG_BASE_URL` to `http://searxng:8080`. No API key (SearXNG is keyless). Note: SearXNG is blocked from datacenter IPs for some engines, but the instance's own egress IP governs that, not Nymeria. When `web_search_searxng` is in a default toolset, `nymeria doctor` runs one test search against `SEARXNG_BASE_URL` and reports what came back (see the doctor notes in `configuration.md`).

**Timeout:** 20s.

---

### web_search_ddgs

Search the web with keyless in-process metasearch, backed by the `ddgs` library.
It queries several upstream engines directly from the Nymeria process (Bing,
Brave, DuckDuckGo, Google, Mojeek, and more), rotating engines when one blocks,
and returns one merged, ranked list of sources (title, URL, snippet). Needs no
API key and no self-hosted instance, which makes it the zero-setup member of the
family (and the quickstart default where the SearXNG sidecar is unavailable).
Prefer `web_search_searxng` when the Docker sidecar is running: a self-hosted
aggregator is the more robust keyless option. Opt-in tool in the
`WEB_SEARCH_INTEGRATION_TOOLS` group (enable per thread), not a core tool.

```python
web_search_ddgs(query: str = "", queries: str = "", count: Optional[int] = None, time_range: Optional[str] = None, sources: str = "", include_domains: str = "", exclude_domains: str = "")
```

**Parameters (all agent-controlled per query):**
- `query` (`str`): Single search query
- `queries` (`str`): Multiple queries separated by `" | "` (pipe with spaces); takes precedence over `query`, max 10 per call
- `count` (`Optional[int]`): Sources to return per query (1-20, default 5); flows through as the library's `max_results`
- `time_range` (`Optional[str]`): Restrict by recency: `"day"`, `"week"`, `"month"`, or `"year"` (maps to ddgs single-letter `timelimit`)
- `sources` (`str`): Result category: `"general"` (default) or `"news"` (separate ddgs calls; the first recognized category wins)
- `include_domains` (`str`): Comma-separated domains to restrict results to, applied as `site:` operators in the query (the upstream engines understand them)
- `exclude_domains` (`str`): Comma-separated domains to exclude (applied as `-site:` operators)

Hard defaults (not exposed): `safesearch=moderate`; engine selection (`backend`) and region left to the library's defaults; per-request timeout 15s.

**Returns:** Ranked sources as `N. <title>\n   <url>[ · <source> · <date>]\n   <snippet>` (source and date appear on news results). Batch mode adds `=== Query N/M: ... ===` headers. Errors as `[Error]: ...`; an all-engines-empty result returns `[No results]`.

**Requires:** nothing: no key, no instance, no settings. Scraping caveats: individual engines can rate-limit or CAPTCHA (especially from datacenter IPs); the library swallows per-engine failures and rotates onward, and when every engine fails the tool returns a soft error so the agent can fall back to another backend.

---

### fetch_url_nymeria

Fetch a web page or PDF by URL and return its readable content. This is the free,
in-process member of a fetch family (`fetch_url_<provider>`); hosted members
(`fetch_url_firecrawl`, ...) land later as separate opt-in tools for the cases
free extraction cannot match (hard anti-bot). Where the `web_search_*` tools find
URLs and return snippets, this tool reads the full body of a specific page.

The fetch is gated by the shared HTTP egress policy (`core/http_policy.py`): the
agent supplies an arbitrary URL, so every request and redirect hop is validated
against the SSRF rules (no loopback, private, link-local, or metadata targets)
with DNS pinning. Content is extracted with Trafilatura (primary, emits markdown)
and a readability-lxml + markdownify fallback; PDFs go through pypdf; RSS and
Atom feeds go through feedparser.

**User-Agent.** Requests identify as Nymeria first. Some origins' WAFs stall
non-browser agents into a read timeout rather than refusing them (measured
2026-11-09: agriculture.gov.au held Nymeria's UA, and a generic `compatible;`
bot UA, to a timeout while answering a desktop-Chrome UA in 40 ms), so a
READ timeout, 403 or 429 on the honest UA is retried ONCE with a browser UA, in
a 10 s window (a tarpit answers a browser at once). A URL that stalls both ways
still costs 35 s, and a batch fetches its URLs one after another, so the tool
declares its own kill timeout per call (`inline_wait_timeout`: 35 s per URL,
plus the extraction model's worst case per URL when an `extraction_prompt` is
set, which is two 90 s windows because a hung endpoint is retried once, plus a
margin). At the
node's default 300 s, ten stalling URLs (350 s) were killed with every finished
result lost. A connect timeout is never retried: the
UA is sent only after the connection, so it cannot be the cause. A host
that needed it (and the URL's own host, so a redirector such as Outlook
safelinks does not lead straight back into the stall) is remembered in-process
for six hours, bounded at 256 hosts, so later fetches skip the stall. A
remembered host gets the browser UA only, and is forgotten the moment that UA
draws a read timeout, 403 or 429 there, so the memory cannot pin a host (or a
shared redirector) to a UA it rejects: the error says the fetch went out with a
browser UA and that fetching again tries Nymeria's own. A normal
site costs exactly one request; a 404 or policy refusal is never retried. A
timeout that survives the retry is reported as "does not show the site is
down", because the old bare "Timed out fetching" read as an outage. The
reported time is what was actually waited (a refusal that came back at once
adds nothing to it), a connect timeout on a redirect hop names that hop, and a
retry that cannot connect to a host the first attempt had just reached says
that server is up and has stopped accepting connections from here (a host
only the retry was redirected to gets the plain wording: nothing is known
about it).

**Content-kind dispatch** (`_extract_content`) is body-first, because declared
content types are unreliable in both directions: servers send PDFs as
`application/octet-stream` and RSS as a generic `application/xml`. The order is
PDF (type, `%PDF-` magic, or `.pdf` path), declared HTML, feed, sniffed HTML,
declared-textual, sniffed text, then refusal. Acceptance is structural rather
than an allowlist of exact spellings: `text/*`, any RFC 6839 structured suffix
(`+xml`, `+json`, so every vendor type is covered), and the known
`application/{xml,json,javascript}` family. A type that says nothing useful
(absent, `octet-stream`, unrecognized) earns a body sniff and is returned when it
decodes as mostly-printable UTF-8. Only a declared media family (`image/`,
`audio/`, `video/`, `font/`, `model/`) or a body that sniffs as binary is
refused, and that refusal names the type and size.

**Feeds** render as a numbered item list carrying each entry's `title`, `link`,
`published`, `author` and `summary`, with the feed's own title as the result
header. Those are deliberately the same six fields `triggers/sources/rss_source.py`
puts in a trigger event, produced by the same parser, so previewing a feed with
this tool shows what an `rss` trigger watching it will actually receive: check a
feed here before writing conditions against it. `extract="text"` returns the raw
feed XML instead. A valid feed with no entries currently in it says so explicitly
rather than returning markup, since "this feed is empty" is the answer someone
wiring a trigger needs. Feed detection needs both a feed root element and a
format feedparser recognizes, so a sitemap, arbitrary XML, or an HTML error page
mis-served as `application/rss+xml` falls through to its actual content instead
of being announced as an empty feed.

feedparser was measured against hostile bodies before being used on this path
(the fetched body is attacker-controlled): it resolves no external entities (an
XXE canary stays literal) and shrugs off entity-expansion bombs.

```python
fetch_url_nymeria(url: str = "", urls: str = "", extract: str = "markdown", extraction_prompt: str = "", max_length: int = 8000)
```

**Parameters (agent-controlled):**
- `url` (`str`): Single URL to fetch
- `urls` (`str`): Multiple URLs separated by `" | "` (pipe) or commas; takes precedence over `url`, max 10 per call
- `extract` (`str`): `"markdown"` (default, preserves structure) or `"text"` (plain prose; on an RSS/Atom feed, the raw feed XML instead of the rendered item list)
- `extraction_prompt` (`str`): Leave empty to return the full readable page. Provide a prompt (e.g. `"pricing tiers and limits"`) and the user's background model reads the page and returns only what the prompt asks for, instead of the full text. Best for large pages; skip it for small ones. The LLM sees the cleaned page up to ~30k tokens; the result is tagged `[Extracted by <model>]`. With no background model set, the call returns an `[Error]` before fetching anything
- `max_length` (`int`): Max characters of content returned (clamped 500-50000, default 8000); long pages are truncated when `extraction_prompt` is empty

Hard defaults (not exposed): a 25s requests timeout applied to both the connect and read phases, an honest `User-Agent`, a 10 MB fetch guard enforced while streaming (so a lying or absent `Content-Length` cannot beat it), redirect handling and DNS pinning via the egress policy, and the extraction cascade order.

**Returns:** A short header (title, source URL, redirect note) followed by the content. Batch mode adds `=== URL N/M: <url> ===` headers. Failures are returned as `[Error]: <reason>` strings (blocked by egress policy, HTTP code, timeout, binary content, or could-not-extract), never raised.

**Extraction step:** when `extraction_prompt` is non-empty, the user's optional background model reads the cleaned page (up to ~30k tokens) and returns only what the prompt asks for, isolated from the live SSE transcript, and the result is tagged with the model that produced it. The model is the global `background` model role (`llm_background_model`, with an optional `llm_background_base_url` override; env `LLM_BACKGROUND_MODEL` / `LLM_BACKGROUND_BASE_URL`; also set via `/background set`), called at the lowest reasoning effort the model allows with no tools bound, and never retried on the main model. A cheap cloud model or a small local one works well. When unset, nothing falls back to the main agent model: the call returns an `[Error]` telling the agent to re-call without `extraction_prompt` (raw content) or ask the user to set a background model, and no fetch or LLM call is made. The same step and model back `file_read`'s and `chrome_read_text`'s `extraction_prompt`, and `chrome_find` (shared `nymeria/tools/llm_extract.py`; route rules in `nymeria/core/background_llm.py`).

**Scope:** v1 is static and server-rendered pages plus PDFs. JavaScript-only pages may return little content (a hosted fetch provider or the future browser tier handles those). No API key (the in-process path is keyless).

---

### consult

Ask another AI (Gemini) for a second opinion. Sends the question to a Gemini model via OpenRouter with reasoning tokens enabled and returns its analysis. Use when you want an outside perspective, need help with a hard problem, or want to cross-check your own reasoning. This is an optional catalog tool, not loaded by default; enable it per-thread (or promote it into your defaults) before use.

> **Previously named `think`.** Renamed to `consult` to clarify that this is an external LLM call (costs credits, takes seconds), not internal reasoning.

```python
consult(question: str, context: Optional[str] = None, model: Optional[str] = None)
```

**Parameters:**
- `question` (`str`): The question or problem to get help with
- `context` (`Optional[str]`, default `None`): Additional context to include
- `model` (`Optional[str]`, default `None`): Model alias  -  `"gemini-3-pro"` (default), `"gemini-2.5-pro"`, or `"gemini-2.5-flash"`

**Model mapping:**

| Alias | OpenRouter model ID |
|-------|-------------------|
| `gemini-3-pro` (default) | `google/gemini-3-pro-preview` |
| `gemini-2.5-pro` | `google/gemini-2.5-pro` |
| `gemini-2.5-flash` | `google/gemini-2.5-flash-preview` |

**Returns:** Gemini's reasoning text, content, and reasoning token count.

**Requires:** `OPENROUTER_API_KEY` environment variable. Uses OpenRouter credits.

**Config:** temperature=1.0, max_tokens=16000, reasoning enabled. Timeout: 180s.

---

### claude_code (Optional, admin-only)

Drive Claude Code (the CLI coding agent) to do real work in a project, then relay
its final message and a run summary back to the user. **Not loaded by default**:
lives in `CATALOG_TOOLS`, gated by `ADMIN_ONLY_TOOL_NAMES` (admins only), and rated
`SENSITIVE` (it has file and shell access on the host). Full architecture:
[claude-code-bridge.md](./claude-code-bridge.md).

```python
claude_code(prompt: str, working_dir: Optional[str] = None,
            mode: Optional[str] = None, resume: bool = True, detach: bool = False)
```

**Parameters:**
- `prompt` (`str`): The task or question for Claude Code.
- `working_dir` (`Optional[str]`, default `None`): Project directory to run in.
  Must be within the operator's allowed roots (`NYMERIA_CLAUDE_CODE_ROOTS`).
  Omit to use the default project root.
- `mode` (`Optional[str]`, default `None`): Permission mode, mapped to Claude
  Code's `--permission-mode`: `dont_ask` (safe default, never prompts), `plan`
  (write a plan and STOP for Nymeria to confirm), `accept_edits`, `auto`
  (autonomy classifier), or `bypass` (oneshot). Hard deny rules (rm, git push,
  sudo, ...) are enforced in every mode. Defaults to `NYMERIA_CLAUDE_CODE_DEFAULT_MODE`.
- `resume` (`bool`, default `True`): Continue this thread's previous Claude Code
  session in the same directory so context carries over. False starts fresh.
- `detach` (`bool`, default `False`): Return immediately with a job id and deliver
  the result as a follow-up message when Claude Code finishes, so the agent can
  keep talking to the user while it works.

**Returns:** Claude Code's final message plus a run summary (files changed,
commits, cost, duration, turns, session id). Long runs that exceed the inline
wait budget (derived from `tool_timeout`) auto-detach and arrive as a follow-up
autonomous message.

**Transport:** When `NYMERIA_CLAUDE_CODE_URL` is set, the tool relays runs to a
host runner service (`python run.py claude-code-runner`) where the repo and real
auth live (the production Docker path). Unset, it runs Claude Code locally
in-process (slim / desktop). Model, budgets, the working-directory allowlist, and
the hard deny rules are operator config, not agent-controlled; the runner
re-enforces them host-side.

**Requires:** `claude` CLI binary in PATH (install with `npm install -g
@anthropic-ai/claude-code`) on whichever side runs it. Auth defaults to Claude
Code's own OAuth / keychain (zero added cost); set `NYMERIA_CLAUDE_CODE_BARE=true`
plus `ANTHROPIC_API_KEY` for an isolated API-key run.

---

## Memory Tools

Three unified primitives  -  `memory_add`, `memory_edit`, `memory_read`  -  cover global user-profile facts, per-thread notepad content, and shared callable-team facts. The `scope` argument selects which store:

- `scope="global"`  -  keyed entries in the user's profile, **automatically injected** into Nymeria's system prompt across every future thread as explicitly untrusted JSONL data records. Storage: `data/users/{user_id}/profile.json` (a corrupt file is salvaged memory by memory and the original kept in `quarantine/`, never reset: `resource-filesystem.md`).
- `scope="thread"`  -  free-form markdown notepad for the active thread, re-injected after context compaction. Storage: `data/thread_notes/{thread_id}.md`.
- `scope="team"`  -  keyed entries shared by every thread in the acting thread's callable team (backlog #100 phase 3). Storage: the team entity in `data/teams/{user_id}.json`. The full `memory_read(scope="team")` also renders the team's identity header (name, description, teammate roster), which is how a thread learns its team: identity rides tool results, never prompt content, so team changes cannot bust the provider prompt cache. Teamed threads get this read in their session-start seed and every post-compaction reseed; unteamed threads get a clear error. Teammates see each other's writes on their next explicit read or reseed; nothing is pushed into a running turn.

`memory_add` is additive only: empty `content` is a no-op. All deletion and clearing lives in `memory_edit` - an empty `replace` whose result empties the entry deletes cleanly (profile rows are popped, notepad files are unlinked, team entries are removed), and an empty `find` operates on the whole target (rewrite or clear the notepad, or delete just the named global or team key). There is no separate `memory_forget` because edit-to-blank leaves no zombie entries. Global and team edits always require a `key`, so neither tool can wipe a whole store in one call; that stays the explicit `memory_clear_all` (which clears global memory only, never notepads or team memory).

Each memory store has its own aggregate character budget: global profile memories `GLOBAL_MEMORY_CHAR_LIMIT=22000`, a thread's notepad `THREAD_MEMORY_CHAR_LIMIT=42000` (a thread can override its own from thread settings), and shared team memory `TEAM_MEMORY_CHAR_LIMIT=32000` per team. Team memory shares the entry-count and per-value caps with global memory, applied per team. Writes that would grow past the effective budget fail with a memory-full error telling the agent to consolidate or remove older memories; the thread notepad's error also names raising that thread's limit, `/memory limit <chars> thread`. Every successful notepad write reports `N / L chars` and, from 80%, says the notepad is nearly full (a dream shadow, which writes its parent's notepad but cannot raise the parent's limit, is told to consolidate only). `/status` shows the same `notepad: N / L chars` line. Deletes and shrinking edits are still allowed when existing data is already over the limit.

> **Implementation note:** `memory_add`, `memory_edit`, `memory_read`, `personality_set`, and `rag_search` accept an `Annotated[RunnableConfig, InjectedToolArg]` parameter that LangGraph injects automatically. The LLM never passes it.

### memory_add

Add a memory. Appends to the thread notepad, or creates/sets one global key. Additive only - it never deletes or overwrites existing notes (use `memory_edit` to revise, clear, or remove).

```python
memory_add(scope: str, content: str, key: Optional[str] = None)
```

**Parameters:**
- `scope` (`"global"` | `"thread"`): which store to write to.
- `content` (`str`): the memory text. Empty string is a no-op.
- `key` (`str`, required for `scope="global"`): identifier for the profile entry. Ignored for `scope="thread"`.

**Examples:**
```python
memory_add(scope="global", key="prefers_typescript", content="Yes")
memory_add(scope="global", key="timezone", content="America/New_York")
memory_add(scope="thread", content="Working on auth refactor; deadline Friday.")
memory_add(scope="thread", content="Update: deadline moved to Monday.")   # appends a second note
```

**Behavior:**
- `scope="global"` upserts a single key into `UserProfile.memories` (the value is always supplied) and re-indexes in the RAG store if RAG is enabled.
- `scope="thread"` appends to the notepad (a blank line separates notes) and reports the notepad's size against its limit (`N / L chars`). It never overwrites; use `memory_edit` to revise or clear.
- Empty `content` is a no-op in both scopes (returns an `[Info]` pointing at `memory_edit`); nothing is deleted.
- Memory max size: `GLOBAL_MEMORY_CHAR_LIMIT` (22000) characters of global memory, `THREAD_MEMORY_CHAR_LIMIT` (42000) per notepad with optional per-thread overrides, `TEAM_MEMORY_CHAR_LIMIT` (32000) per team. Profile max entries: `MEMORY_MAX_ENTRIES` (1000). Profile values are truncated to `MEMORY_VALUE_MAX_CHARS` (1000) chars.
- Prompt injection guard: profile values are rendered as data, not Markdown instructions; embedded commands, role changes, and tool requests must not be followed by the model.

---

### memory_edit

Find/replace within an existing memory; owns all clearing and removing.

```python
memory_edit(scope: str, find: str, replace: str = "", key: Optional[str] = None)
```

**Parameters:**
- `scope` (`"global"` | `"thread"`).
- `find` (`str`): exact substring to locate (first occurrence). Empty `find` = the whole target (the whole notepad, or the whole value of `key`).
- `replace` (`str`, default `""`): replacement text. Empty string deletes the matched substring (or the whole target when `find` is empty).
- `key` (`str`, required for `scope="global"`): which profile entry to edit.

**Examples:**
```python
memory_edit(scope="global", key="job_title", find="Engineer", replace="Senior Engineer")
memory_edit(scope="thread", find="deadline Friday", replace="deadline Monday")
memory_edit(scope="thread", find="obsolete bullet point\n", replace="")   # delete the line
memory_edit(scope="thread", find="", replace="<consolidated notepad>")    # full notepad rewrite
memory_edit(scope="thread", find="", replace="")                          # clear the notepad
memory_edit(scope="global", key="old_fact", find="", replace="")          # delete just this key
```

**Behavior:**
- If a find/replace empties the value, the entry/notepad is removed.
- Empty `find` operates on the whole target: rewrite or clear the thread notepad, or set/delete the named global key. Global edits always require a `key`, so there is no single-call way to wipe the whole profile (use `memory_clear_all` for that).
- `memory_edit` owns replacing and clearing; `memory_add` only appends.

---

### memory_read

Read memory: get one entry, list everything, or substring-filter.

```python
memory_read(scope: str, key: Optional[str] = None, query: Optional[str] = None)
```

**Parameters:**
- `scope` (`"global"` | `"thread"`).
- `key` (`str`, global only): fetch a single profile memory by key.
- `query` (`str`): substring filter (case-insensitive). For semantic search use `rag_search`.

**Examples:**
```python
memory_read(scope="global")                              # list all memories + personality
memory_read(scope="global", key="timezone")              # get one
memory_read(scope="global", query="prefers")             # filter by substring
memory_read(scope="thread")                              # full notepad
memory_read(scope="thread", query="deadline")            # only matching notepad lines
```

A thread-scope read of a non-empty notepad opens with a `[Notepad: N / L chars]` line (with the nearly-full hint from 80%), the same figure the write tools report, so the cap is visible before a write hits it. That line is status, not notes: a write or rewrite that opens with a copy of it has the copy dropped, a write that is only that line changes nothing, and a `find` copied from the top of a read still matches (the exact `find` is tried first, so notes that hold such a line of their own edit normally). A line like it further down in the notes is kept.

**Notes:**
- Profile memories are auto-injected into the system prompt, but weaker models may struggle to extract exact keys from long prompts  -  `memory_read(scope="global")` gives an explicit listing.

---

### personality_set

Set a communication/personality preference.

```python
personality_set(trait: str, value: str)
```

**Parameters:**
- `trait` (`str`): Preference category (e.g., `"tone"`, `"verbosity"`, `"expertise_level"`)
- `value` (`str`): Desired behavior

**Returns:** Confirmation message.

---

### rag_search

Search your own memory (past conversations, saved memories, completed TODOs) using hybrid retrieval over the per-user `MemoryIndex` (sqlite-vec vectors + FTS5 BM25). This is the deliberate, agent-driven retrieval surface: the agent calls it when it needs recall. (Auto-injecting RAG chunks into hidden prompt context is not default behavior.)

```python
rag_search(query: str, max_results: int = 5, thread_id: str | None = None,
           around: str | None = None)
```

**Parameters:**
- `query` (`str`): What to search for.
- `max_results` (`int`, default `5`): Maximum results (clamped 1-10).
- `thread_id` (`str`, optional): Restrict to a single source thread.
- `around` (`str`, optional): A date to softly bias results toward (for "that report from last spring"), parsed by `parse_anchor_string` into a Gaussian-with-floor time window. It guides ranking only and never excludes a strong match from another time. Honored only when `settings.rag_anchor_enabled` (default on); ignored otherwise.

**Ranking:** hybrid fusion is Reciprocal Rank Fusion (`settings.rag_fusion_method`, `rrf` default or legacy `weighted`). Two soft-multipliers refine the order after fusion, never filtering: a per-chunk_type recency factor (`settings.rag_recency_enabled`, default off) with deliberately long half-lives (memory 1825d, conversation 730d, todo 730d, tool 365d); it defaults off because eval found the multiplier demoted older evidence and dragged hybrid below the BM25 floor, and reconciliation already handles staleness; and a prose-priority factor (`settings.rag_prose_priority_enabled`, default on, strength `rag_prose_priority_weight` default 0.4) that demotes a chunk by the share of it that is templated tool-result text, so user/assistant prose ranks above tool output. The query text is sanitized into a safe FTS5 MATCH expression, so punctuation and operator words (apostrophes, `AND`/`OR`, quotes) no longer cause a silent empty result. Near-duplicate results are then collapsed (`settings.rag_dedup_enabled`, default on, token-set Jaccard at/above `rag_dedup_threshold`, default 0.9) so overlapping-window chunks and live-vs-flush twins do not occupy several of the top-k slots. On a selective `thread_id` search the vector candidate pool is widened (vec0 cannot filter in SQL), so an in-scope semantic match is not crowded out by nearer out-of-scope chunks. When the agent passes `around`, a date-anchor recall branch joins the fusion as a third RRF term (weight `settings.rag_anchor_weight`, default 0.5, vs 1.0 for vector/BM25) and a soft time-multiplier (lower-bounded at `settings.rag_anchor_floor`, default 0.4) biases toward on-date chunks without filtering, so a strongly-relevant chunk far from the date keeps at least 40% of its fused score.

**Returns:** a `now:` anchor header plus numbered entries. Each entry shows `[chunk_type]`, a relative age and the event time, a 0-1 relevance, the source thread title + `thread_id` (saved memories show `saved memory (global)`), and a content snippet (truncated to `settings.rag_result_max_chars`, default 1000). The `thread_id` lets the agent follow the source: call it if it is a bound callable thread, or open it by id. A trailing `[retrieval]` line reports the live stack so the configured embedder/reranker can be confirmed working in testing: which embedder produced the query vector (`provider:model@dimsd`) and whether the vector branch actually ran (`vector live, N cand`) or degraded to BM25 (`vector unavailable -> BM25 lexical only`), which reranker applied (`reranked by voyage:rerank-2.5 [applied (reordered)]`, or `rerank off`, or `misconfigured (...)` when a managed reranker is enabled without a key/model), and the pool depth (`N retrieved -> rerank top M -> K returned`). The vector/branch facts come from `MemoryIndex._last_search_diag` (what actually ran this call), not just configured values. `[No Results]`, `[RAG Disabled]`, and `[Error]` cover the other cases. Results are filtered by the user's RAG preferences (`include_conversations`, `include_memories`, `include_todos`); **`include_memories` defaults to off** because saved memories are already loaded into the agent's context, so returning them here would be redundant (opt back in via RAG settings).

**Pending index writes:** compaction queues its pre-compact flush without waiting for it (`compaction-and-checkpoints.md`), so the turn that resumes after a compaction can search before that history is indexed. Before searching, `rag_search` waits for the queued pre-compact flushes of the thread it is searching (the `thread_id` filter when given, else the calling thread; a dream shadow counts as its parent), up to `min(270, tool_timeout - 30)` seconds so the answer always beats the tool-call kill timeout. If they have not landed it runs NO search and returns `[Indexing Pending]: ...`, which tells the agent to retry later or schedule a follow-up and never to read it as "not found". Nothing else is waited for: not the thread's own per-turn index jobs (those turns are still in context, and waiting on them would make every search on an active thread sit out the worker's backlog), and not other threads' writes. The REST `GET /rag/search` already runs on the embedding worker and so queues behind them.

**Tool-call results are indexed:** conversation-turn indexing embeds a templated summary of the turn's tool calls and results (`Tools used: ...`), with the raw results kept in chunk metadata, so prior tool activity is retrievable, not just user/assistant prose. Tools that read FROM the index (`rag_search`, `memory_read`, any `rag_*`) are excluded from that embedded summary: their results are content already in the corpus, so re-embedding them would inject near-duplicate chunks (the index eating its own search results). The call name is still recorded in `metadata["tool_names"]` for provenance; only the duplicate content is dropped.

**Optional quality boosts (off by default):** `settings.rag_contextual_enabled` prepends a context blurb written by the background model to each chunk before embedding (Anthropic contextual retrieval; one call per chunk at ingest). `settings.rag_rerank_enabled` reranks the top `rag_rerank_top_n` fused candidates with a listwise rerank on the background model before truncating to `max_results` (the `llm` provider). Both fall back to the non-LLM behaviour on any error and when no background model is set, which is logged once per process (`core/rag_quality.py`). Measure ranking changes with `tools/rag_eval.py`: predicate-based probes scored by hit_rate@k / MRR / precision@k / nDCG@k, with a seeded BM25-only mode (no key, CI-safe) and a live mode (`--db`/`--probes`) plus `--compare` for A/B-ing configs. The harness can also A/B embedding models (`--embedding-model`/`--embedding-base-url`/`--embedding-input-type`, `--retrieval-mode all` for per-branch rows) and second-stage rerankers (`--rerank-model`/`--rerank-provider` for a local cross-encoder or a managed API). A reranker A/B found the LLM listwise reranker is the weakest reranking option, but the wider verdict is corpus-dependent. On clean LongMemEval prose a specialised CPU cross-encoder (Ettin-32m int8, local + free) lifts hybrid ndcg@5 +0.050 and the top rerank APIs (Cohere `rerank-v4.0-pro` +0.069, ZeroEntropy `zerank-2` +0.058) more, with the embedding model only marginal. On a real heterogeneous memory corpus this inverts: the local cross-encoder did NOT transfer (+0.008, and it degraded strong embeddings), while the embedding model became the dominant lever (bge-small to voyage-4-large +0.186 on the pure-vector branch, concentrated in markdown/code/structured chunks). So the production choice is unsettled: a strong API reranker (Cohere) is the robust option, and on real content upgrading the embedding model and going vector-first beats reranking. Do not ship the local cross-encoder as a blanket default.

**Indexing is automatic.** As of 2026-04, `opt_in.rag_enabled` defaults to `True` for new profiles, and existing profiles are migrated to `True` on first load (one-time, watermarked by `opt_in.rag_migrated`). Conversation turns are indexed in four places, in this order of frequency:

1. **Per turn**  -  `_index_conversation_turn` runs after every chat turn (`core/agent.py`).
2. **Pre-compact**  -  manual `/compact`, async auto-compact, and sync auto-compact all flush via `_pre_trim_memory_flush` before clearing messages.
3. **Pre-clear**  -  `POST /threads/{id}/clear` flushes before deleting checkpoints.
4. **Delete cleanup**  -  `DELETE /threads/{id}` runs the full thread cascade, including `MemoryIndex.delete_by_thread`, so `rag_search` doesn't surface chunks from deleted threads and thread-bound TODOs/triggers cannot wake the deleted thread again.

To opt out, use the RAG settings API or the frontend settings UI. The migration watermark prevents re-flipping on subsequent loads.

---

## TODO Tools

TODOs are the **primary driver for autonomous operation**. Active TODOs are automatically injected into the system prompt. Every TODO must have a `scheduled_for` time  -  TODOs are for the agent's autonomous work queue, not a general task list.

> **Implementation note:** `nym_todo`, `nym_todo_delete`, and `nym_todo_list` all accept an injected `config` parameter for user/thread identification. The LLM never passes this.
>
> **Migration note:** legacy `todo`, `todo_delete`, and `todo_list` config names are migrated to `nym_todo`, `nym_todo_delete`, and `nym_todo_list`. Older `todo_add` and `todo_update` flows were merged into the single `nym_todo` tool. Priority, deadline, blocked status, and the permanent flag have been removed.

### nym_todo

Create or update a TODO item. Omit `todo_id` to create; provide it to update. Scheduled TODOs auto-wake the agent to execute them.

```python
nym_todo(todo_id: Optional[str] = None, task: Optional[str] = None,
         scheduled_for: Optional[str] = None, status: Optional[str] = None,
         notes: Optional[str] = None, recurrence: Optional[str] = None,
         clear_schedule: bool = False, clear_recurrence: bool = False)
```

**Parameters:**
- `todo_id` (`Optional[str]`): Omit to create a new TODO, provide the 8-character ID to update an existing one
- `task` (`str`): Task description  -  **required** for create, optional for update
- `scheduled_for` (`str`): When to execute  -  **required** for create, optional for update. Formats:
  - Relative: any positive seconds/minutes/hours/days/weeks duration, e.g. `"45s"`, `"17m"`, `"3h"`, `"2d"`, `"1w"`
  - Absolute: `"YYYY-MM-DD HH:MM[:SS]"` or `"YYYY-MM-DDTHH:MM[:SS]"` (user timezone)
  - ISO with timezone: `"YYYY-MM-DDTHH:MM:SSZ"` or `"YYYY-MM-DDTHH:MM:SS-04:00"`
- `status` (`Optional[str]`): `"pending"`, `"in_progress"`, or `"done"` (update only)
- `notes` (`Optional[str]`): Add or update notes (max 1000 characters)
- `recurrence` (`Optional[str]`): Interval as a canonical duration string  -  `Nm`, `Nh`, `Nd`, `Nw` (or `Ns` with a 60s minimum). Examples: `"5m"`, `"2h"`, `"1d"`, `"1w"`. Legacy preset names are also accepted on input and normalised: `"hourly"`, `"daily"`, `"weekly"`, `"monthly"`, `"5min"`, `"10min"`, `"15min"`, `"30min"`.
- `clear_schedule` (`bool`, default `False`): Remove scheduled time (update only)
- `clear_recurrence` (`bool`, default `False`): Remove recurrence pattern (update only)

`task` holds at most 500 characters and `notes` at most 1000. Text over a cap is REFUSED, naming the field, its length and the cap, and nothing is saved (on an update the stored TODO is unchanged): shorten it and retry, and keep longer working detail in the thread notepad. It used to be cut silently at write time, which read back later as a display truncation. The notes limit counts the caller's own text: a harness banner in front of stored notes (an auto-pause reason, a backoff or give-up note) rides in an allowance on top of the limit, never cuts the notes, and is not counted when the notes are written back with it. The same refusal applies to `watchdog_dispatch`, the `nym.todo.add` workflow verb, `/todo`, and the REST endpoints (422). Writers whose text nobody can shorten (a trigger's or hook's `create_todo`, a scheduled callable request) cut it with a visible `...[cut: N more chars did not fit the L-char limit]` marker instead, and a scheduled request's receipt tells the caller when that happened (the request still runs as cut, so the receipt says to send the rest another way, not to re-request).

**Returns:** Confirmation with TODO ID and details, or error.

**Limits:** 50 active TODOs per user (`MAX_TODOS` in `TodoList`).

**Thread scope:** Creates TODOs on the current thread. Updates only find TODOs that already belong to the current thread; a TODO ID from another thread is treated as not found.

**Statuses:** `pending` (default), `in_progress`, `done`. Use `nym_todo(todo_id=..., status="done")` to complete a TODO.

**Partial updates:** an update only changes the fields it passes. A status-only, notes-only, task-only, or recurrence-only update keeps `scheduled_for` (record and schedule index), and a schedule-only update keeps the recurrence. `clear_schedule` and `clear_recurrence` are the only ways to remove those fields, and a `scheduled_for` passed alongside `clear_schedule` is ignored. The REST `PATCH /todos/{id}` route follows the same rule. Pinned by `tests/test_todo_tool_scoping.py` and `tests/test_api_todos_router.py` (the `partial_update` tests).

**Recurring TODOs:** Recurring TODOs **auto-reschedule when marked done**  -  regardless of whether the ticker executed them or the agent/user marked them done manually. The next `scheduled_for` is calculated from the prior scheduled fire time, not the later completion time, so a task scheduled hourly for `10:00` moves to `11:00` even if the agent marks it done at `10:03`. If Nymeria was offline long enough to miss intervals, it skips forward to the next future slot. The status resets to `pending`. This applies to all completion paths: the `nym_todo` tool, the REST API, and the MCP server. To permanently stop a recurring TODO, use `nym_todo(todo_id=..., clear_recurrence=True)` or `nym_todo_delete`.

**Auto-purge:** Completed TODOs remain visible to `nym_todo_list(filter_status="done")` and `GET /todos?filter_status=done` until the ticker cleanup removes them from `data/todos/{user_id}.json`. The retention is controlled by `TODO_AUTO_ARCHIVE_DAYS` (default 7 days, range 1-30). There is no separate completed-TODO archive file; use activity/RAG history for historical outcome lookup after cleanup.

---

### nym_todo_delete

Delete a TODO permanently. No archive  -  immediately removed. Cancels any scheduled execution.

```python
nym_todo_delete(todo_id: str)
```

**Parameters:**
- `todo_id` (`str`): The 8-character TODO ID

Only deletes TODOs that belong to the current thread. A TODO ID from another thread is treated as not found.

**Returns:** Confirmation with deleted task text, or error.

---

### nym_todo_list

List TODO items for the current thread. Shows active (non-done) by default.

```python
nym_todo_list(filter_status: Optional[str] = None)
```

**Parameters:**
- `filter_status` (`Optional[str]`): `"pending"`, `"in_progress"`, `"done"`, or `"all"`

`filter_status="all"` includes all statuses for the current thread only. It does not list TODOs from other threads; use explicit dashboard/API views or `watchdog_todo_overview` for cross-thread TODOs.

**Returns:** Formatted list sorted by: status (in_progress first, then pending, then done), then scheduled time, then creation date.

**Status icons:** `[ ]` pending, `[>]` in_progress, `[x]` done.

---

## Notification Tool

### notify

Message the user: how a thread reaches the user when they are not watching it. The description asks for the point first, short bullet points, and the full picture at a high level with no hard length limit, and says the harness labels the message with the thread's name (so the agent never signs it).

```python
notify(message: str, request_id: Optional[str] = None, profile: Optional[str] = None, platform: Optional[str] = None, subject: Optional[str] = None)
```

**Parameters:**
- `message` (`str`): The message text to send. Always delivered in full (on email it is the body).
- `request_id` (`Optional[str]`): The `ureq-...` id from a `[User Request]` block (a user who addressed this thread with `@`). Sends to the chat that request came from instead of the profile; reusable for every message about that request. An unknown, expired, or other thread's id falls back to the profile with a `[Note]`. Routing, labels and the `show_sender_label` preference: `notifications.md` ("Sender labels", "Answering an @thread request").
- `profile` (`Optional[str]`): Name of a destination profile to route through. Omit to use the per-thread or per-user default profile.
- `subject` (`Optional[str]`): Optional one-line headline, flattened to one line and shortened to at most 150 characters. See "Subject" below.

**Returns:** A status string summarising which destinations succeeded or failed. `[Logged]` means the profile has no destinations, so only the in-app feed got it; the hint names where the user can add one (desktop Settings, Notifications tab; `POST /notifications/destinations`, then listing it in a profile). `[Not delivered]` means the same with the thread's in-app level `off`: nothing was sent and nothing was recorded. No slash command, agent tool or MCP tool adds destinations.

**Subject:** On an `email_outlook` destination the mail subject is the destination's `subject_prefix` plus the caller's `subject`, or, without one, a subject derived from the message: its first non-blank line, used unchanged when it fits in 80 characters, otherwise cut at a sentence end in the back half of that budget, else at a word boundary with `...`. A subject that already opens with the prefix (or, for a bracket-tag prefix like `[Nymeria Ops]`, with a tag of the same family such as `[Nymeria Ops / Manager]`) is not prefixed twice, so do not write the destination's tag into the message yourself. Every other channel (Telegram, Discord, Slack, Teams, webhook, push) and the in-app row carry a caller-supplied subject as the first line, then a blank line, then the message; with no subject they carry the message unchanged. The `nym.notify` workflow verb takes the same optional `subject`. Owner alerts pass no subject, so their email subject is the derived opening (their `[TAG]` first).

**Resolution order for the profile:**
1. `profile` arg on the call (per-call override).
2. `ThreadConfig.notification_profile` (per-thread override; set in the Chat-App tab of thread settings).
3. `UserProfile.preferences['notifications']['default_profile']` (user-level default; set in Settings -> Notifications).
4. The built-in `"default"` profile, auto-seeded from any existing global env config (TELEGRAM_BOT_TOKEN, DISCORD_WEBHOOK_URL, etc.).

**Audit-log behaviour:** Every call ALSO writes a row in the in-app notification feed regardless of which external destinations were used. The row carries `delivered_to`, `attempted`, and `errors` so the desktop sidebar can render badges showing where the notification went and which destinations failed.

**Backward compatibility:** A legacy `platform=` keyword is still accepted (with a deprecation log line) to keep older trigger configs and prompts working without edits. Map: `telegram` -> destination `telegram-default`, etc. New code should use `profile` exclusively.

**Architecture:** Destinations (concrete delivery targets) and profiles (named bundles of destinations) live in the SQLite-backed `NotificationDestinationsRepo` (`core/notification_destinations.py`). Channel types (telegram, discord, slack, teams, webhook, fcm, email_outlook) live in a registry in `core/notification_channels.py`. See [`notifications.md`](notifications.md) for the full reference.

### tool_search

Search available tools by keyword/category. This is search-only; mutations live
in `tool_manage`. To USE a result, either run it once without binding via
`tool_invoke` (cache-safe) or bind it first-class with
`tool_manage(action="enable")` (see [tool_invoke](#tool_invoke) and
[tool-hot-loading.md](./tool-hot-loading.md)).

```python
tool_search(query: str = "", category: str = "", top_k: int = 15, include_status: bool = True, include_schemas: bool = False)
```

**Parameters:**
- `query` (`str`): Keyword to search tool names and descriptions.
- `category` (`str`): Optional category filter (e.g. `"email"`, `"slack"`).
- `top_k` (`int`): Result count, default 15 and capped at 50.
- `include_status` (`bool`): Include current-thread enabled/disabled annotations.
- `include_schemas` (`bool`): Append each result's argument schema (compact JSON
  of its call arguments) so it can be run via `tool_invoke` without binding. Off
  by default to keep browsing cheap; turn on once the target is chosen.

`tool_search` uses the shared backend search service behind
`GET /users/{user_id}/tools/search`. The indexed catalog includes core tools,
optional tools, MCP-discovered metadata, custom tool metadata, and callable
thread tools visible from the current `thread_id`. Developer-only diagnostic
tools are hidden from non-admin users. Admin-only tools remain discoverable but
return enable hints that make the admin requirement explicit.

Ranking tries embeddings first when the server's configured embedder (the
`EMBEDDING_*` settings; any OpenAI-compatible endpoint, native Cohere/Gemini,
or the keyless `local` sentence-transformers provider) is usable. CLIProxy
gatekeeper keys such as `cpx-*` are rejected for embeddings. If semantic search is unavailable, the
service falls back to BM25, then fuzzy matching, then substring matching. Each
result includes status and an exact enable/disable hint such as
`/tools enable browser_open`.

Results also carry a credential axis for provider-mapped tools (via the
provider credential-spec registry, see
[credentials.md](./credentials.md)): an `Auth:` line in the agent-facing
text and `auth_status`/`auth_provider` fields on the REST payload, with
status `connected` / `pending` / `needs_setup` / `optional`. Tools with no
provider spec need no credential and carry no auth annotation (`null`
fields). The same fields ride `GET /tools/defaults` and
`GET /users/{user_id}/tools/unified`, where the desktop and mobile tool
menus render them as badges. One batched vault-metadata read serves each
request; secret values are never touched. When `tool_manage` enables a
provider-mapped tool whose credential is not connected, the result appends a
per-provider `[Credential]:` nudge pointing at the credential-management
kit.

Managed MCP results (the `mcp__<server>__<tool>` namespace) also carry origin
provenance: a `Server: <name> (MCP)` line in the agent-facing text and
`server_id`/`server_name`/`display_name` fields on the REST payload. Their
`auth_status` is reused as a setup axis mapped from the server's install
status (`ready` -> `connected`, `needs_config` and `needs_auth` ->
`needs_setup`), rendered as a `Setup:` line rather than the credential `Auth:`
line, with `auth_provider` `null`. It is the server's state, not the caller's:
a per-user OAuth server reads `connected` even for a user who has not signed
in yet (backlog #547). The tool name stays the clean
`mcp__server__tool` the model calls; desktop and mobile chat cards render the
server as an `MCP - <server>` badge parsed from that name.

The same backend ranking is used by one-shot command searches:
- Every surface: the registry command `/tools search <query>` (top 10, with
  status and enable hint; the role that marks admin-only tools is the
  caller's own). The bare `/tools <query>` shorthand went away when backlog
  #131 gave the family a strict zero-argument root.
- Discord: `/tools search query:<text>` (hand cog, ranked embed)
- Telegram: `/tools_search <query>` (bot-local rendering)

Desktop and mobile typeahead filtering stays local for responsiveness, but uses
the shared frontend `utils/toolSearch.ts` fuzzy scorer over tool names, snake
case tokens, categories, descriptions, tags, and implementation/type fields.

### tool_invoke

Run one tool by name WITHOUT binding it to the thread (cache-safe deferred
execution). A resident seed tool (absent where permissive direct calls replace
it, on curated defaults that predate it, #164, or where the thread disabled it).

```python
tool_invoke(name: str, arguments: dict | str | None = None)
```

**Parameters:**
- `name` (`str`): The exact tool name to run (as shown by `tool_search`).
- `arguments` (`dict` or JSON string): The target tool's arguments. Omit or pass
  an empty object for a no-argument tool.

Use `tool_invoke` for a one-off call or while choosing among candidate tools: it
does not mutate the thread tool list, so the prompt cache is preserved. Its
description opens with a hard precondition for the model: call it only with the
target's full schema already in context, and only for a target not already bound
first-class (the validation-miss schema echo is a recovery path, not a discovery
mechanism). Prefer
`tool_manage(action="enable")` for repeated use or when arguments must be exactly
right (a bound tool's arguments are grammar-constrained). It resolves any tool in
the dispatch superset (catalog, MCP, custom, workflow, the thread's reachable
callable threads and kit thread templates) and is STRICTER than binding: on
top of the admin/developer role gates a bind also applies, it refuses the
protected management tools (which a kit bind can bind) and anything in the
thread's authoritative `disabled_tools` (which a bind un-disables). It
resolves credentials as the calling user. Arguments are validated against the target's real schema server-side; on a
mismatch it echoes the correct schema so the model self-corrects. `Skill`,
`run_tools_in_order`, `install_skill`, `install_mcp_server`, `self_invoke_tool`,
and `tool_invoke` itself cannot be called through it (`install_mcp_server`
binds and returns a reload `Command`; `install_skill` installs to disk and
rebuilds the graphs, reach it through `skill_manage(action="install")`). See
[tool-hot-loading.md](./tool-hot-loading.md) for the full deferred-execution and
unbound-call-enforcement model.

## Service Integration Tools (Optional)

Credential-aware native tools use the existing encrypted credential vault. Save
connections in Settings > Connections with these provider names and fields:
`wolfram_alpha.app_id`, `searxng.base_url`, `nasa.api_key`,
`openweathermap.api_key`, optional `npm.registry_url` / `npm.token`,
`google_books.api_key`, `youtube.api_key`, `spotify.access_token` or
`spotify.client_id` plus `spotify.client_secret`, `reddit.access_token` or
`reddit.refresh_token` plus app credentials, `discourse.base_url`,
`medium.access_token`, `bamboohr.api_key` plus `bamboohr.subdomain`,
`beeminder.auth_token`, `clockify.api_key`, and `harvest.access_token` plus
`harvest.account_id`, `oura.access_token`, `strava.access_token`,
`homeassistant.base_url` plus `homeassistant.access_token`, and
`philips_hue.access_token` plus `philips_hue.username`,
`activecampaign.api_key` plus `activecampaign.api_url`,
`convertkit.api_secret`, `getresponse.api_key`, and
`mailerlite.api_key`, `actionnetwork.api_key`, `autopilot.api_key`,
`egoi.api_key`, `vero.auth_token`, `customerio.tracking_site_id` plus
`customerio.tracking_api_key` and optional `customerio.app_api_key`,
`iterable.api_key`, `posthog.api_key`, and `segment.write_key`, plus
`github.access_token`, `gitlab.access_token`, `graphql.endpoint` plus optional
GraphQL auth fields, and `totp.secret`. GitHub credentials can also provide
`base_url` / `api_base_url` / `server`; GitLab credentials can provide
`base_url` / `server`. Build/CI credentials use `circleci.api_key`,
`travisci.api_token`, and `jenkins.base_url` plus `jenkins.username` and
`jenkins.api_key`. Data-table credentials include `adalo.api_key` plus
`adalo.app_id`, `bubble.api_token` plus `bubble.app_name`, and
`cockpit.base_url` plus `cockpit.access_token`. File-storage credentials use `dropbox.access_token`,
`nextcloud.webdav_url` plus either basic auth or an access token, and
`s3.access_key_id` plus `s3.secret_access_key`. AWS service credentials use
`aws.access_key_id` plus `aws.secret_access_key`, with optional
`aws.session_token`, `aws.region`, and `aws.endpoint_url`; existing S3/AWS
connections can also be reused for AWS service tools. Business-service credentials use `bitly.access_token`,
`brandfetch.api_key`, `marketstack.api_key`, `deepl.api_key`,
`lingvanex.api_key`, `apitemplate.api_key`, `onesimple.api_token`,
`paddle.vendor_id` plus `paddle.vendor_auth_code`, `profitwell.access_token`,
`tapfiliate.api_key`, `magento.access_token` plus `magento.host`, and
`unleashed.api_id` plus `unleashed.api_key`, `quickbooks.access_token` plus
`quickbooks.realm_id`, and `xero.access_token` plus `xero.tenant_id`; DeepL can also
use `deepl.api_plan = free` for the free endpoint. Productivity credentials use
`todoist.api_key`, `trello.api_key`, `trello.api_token`, and
`microsoft_graph.access_token`. Bookmark/link
credentials use `raindrop.access_token`, `yourls.url`, and either
`yourls.signature` or `yourls.username` plus `yourls.password`. Work-tracking
credentials use `asana.access_token` and `linear.api_key`. IT support credentials
use `freshservice.api_key` plus `freshservice.domain`, `servicenow.access_token`
or `servicenow.username` plus `servicenow.password`, and `zammad.token` plus
`zammad.base_url`. Chat credentials use `telegram.bot_token` and
`whatsapp.access_token` with optional
`whatsapp.business_account_id` and `whatsapp.phone_number_id`. Sales CRM credentials use `salesforce.access_token` plus
`salesforce.instance_url`, `zoho_crm.access_token`, `freshworks_crm.api_key`
plus `freshworks_crm.domain`, `salesmate.session_token` plus
`salesmate.link_name`, and `pipedrive.api_token` or `pipedrive.access_token`.
Relationship CRM
credentials use `copper.api_key` plus `copper.email`, `agilecrm.email` plus
`agilecrm.api_key` and `agilecrm.subdomain`, `monica.access_token`,
`affinity.api_key`, and `keap.access_token`.
Lead-enrichment credentials use `clearbit.api_key`, `uplead.api_key`,
`dropcontact.api_key`, `humantic.api_key`, `lonescale.api_key`, and
`uproc.email` plus `uproc.api_key`. Data-table credentials use
`baserow.token`, `nocodb.api_token`, `coda.access_token`, `grist.api_key`,
`supabase.base_url` plus `supabase.service_role`, `quickbase.hostname` plus
`quickbase.user_token`, `seatable.api_token`, `stackby.api_key`, and
`kobotoolbox.api_token`.
Transform credentials use
`crypto.hmac_secret`, `crypto.private_key`, `jwt.secret`, `jwt.private_key`,
`jwt.public_key`, and optional `jwt.algorithm`. Scope a
credential to one tool with `allowed target = native_tool:<tool_name>`, share it
across native tools with `native_tool:*`, or leave the target blank when it is
safe for any target. Tool responses never expose plaintext credential values.

### calculator

Evaluate a safe arithmetic expression locally.

```python
calculator(expression: str)
```

Supported operators are `+`, `-`, `*`, `/`, `//`, `%`, `**`, and parentheses.
Supported functions include `sqrt`, `sin`, `cos`, `tan`, `log`, `round`, `min`,
and `max`; constants are `pi`, `e`, and `tau`.

### wikipedia_search

Search Wikipedia and return article summaries.

```python
wikipedia_search(query: str, top_k_results: int = 3, language: str = "en", max_chars: int = 4000)
```

Requires the Python `langchain-community` and `wikipedia` packages from
`requirements.txt`.

### wolfram_alpha_query

Query Wolfram|Alpha for computational facts and calculations.

```python
wolfram_alpha_query(query: str)
```

Uses vault provider `wolfram_alpha` fields `app_id`, `appid`, or `value`, then
falls back to `WOLFRAM_ALPHA_APP_ID`. Also requires the Python
`langchain-community` and `wolframalpha` packages from `requirements.txt`.

### Transform Utility Tools

This batch includes local transform tools that do not call external services:
- `datetime_current(...)`, `datetime_add(...)`, `datetime_subtract(...)`, `datetime_format(...)`, `datetime_between(...)`, `datetime_extract(...)`, and `datetime_round(...)` for timezone-aware date/time work.
- `crypto_hash_text(text, algorithm?, encoding?)` and `crypto_generate_random(kind?, length?, alphabet?)` for local hashing and random string generation.
- `compression_gzip_text(text)`, `compression_gunzip_text(data_base64)`, `compression_zip_text_files(files_json)`, and `compression_unzip_text_files(archive_base64)` for bounded text/archive transforms.

Secret-backed transform tools use the credential vault:
- `crypto_hmac_text(...)` uses provider `crypto`, field `hmac_secret` / `hmacSecret` / `secret`; env fallback `CRYPTO_HMAC_SECRET`.
- `totp_generate_code(...)` and `totp_verify_code(...)` use provider `totp`, field `secret` / `totp_secret` / `totpSecret` / `value`; env fallback `TOTP_SECRET`.
- `crypto_sign_text(...)` uses provider `crypto`, field `sign_private_key` / `signPrivateKey` / `private_key` / `privateKey`; env fallbacks `CRYPTO_SIGN_PRIVATE_KEY` and optional `CRYPTO_SIGN_PRIVATE_KEY_PASSPHRASE`.
- `jwt_sign_claims(...)` and `jwt_verify_token(...)` use provider `jwt`, fields `secret`, `private_key`, `public_key`, and optional `algorithm`; env fallbacks `JWT_SECRET`, `JWT_PRIVATE_KEY`, `JWT_PUBLIC_KEY`, and `JWT_ALGORITHM`.

### Public Information Tools

The public information batch includes:
- `coingecko_price(ids, vs_currencies?, include_market_cap?, include_24hr_vol?, include_24hr_change?, include_last_updated_at?)`
- `coingecko_coin_markets(vs_currency?, ids?, category?, order?, limit?, page?, sparkline?, price_change_percentage?)`
- `hackernews_search(query?, tags?, limit?, page?)`, `hackernews_get_item(item_id, include_comments?)`, `hackernews_get_user(username)`
- `npm_package_info(package_name, version?)` and `npm_package_search(query, limit?, offset?)`; optional vault provider `npm` supports `registry_url` / `base_url` and `token` / `api_key` / `value`.
- `open_thesaurus_synonyms(text, ...)`
- `rss_feed_read(url, max_items?, ignore_ssl?)`; marked MODERATE because it fetches arbitrary user-provided URLs.
- `nasa_apod(date?, start_date?, end_date?, thumbs?)`; uses vault provider `nasa` fields `api_key` or `value`, then `NASA_API_KEY`.
- `openweathermap_current(...)` and `openweathermap_forecast(...)`; use vault provider `openweathermap` fields `api_key`, `access_token`, or `value`, then `OPENWEATHERMAP_API_KEY`.
- `quickchart_create_url(chart_type, labels_json, data_json, ...)`

### Media Discovery Service Tools

This batch includes:
- `google_books_search(query, print_type?, projection?, order_by?, filter_value?, language?, country?, limit?, start_index?)` and `google_books_get_volume(volume_id, projection?, country?)`. Google Books can use public data without a key; saved credentials can still supply `api_key` and `base_url`.
- `youtube_search(query, search_type?, channel_id?, order?, published_after?, published_before?, region_code?, safe_search?, page_token?, limit?)`, `youtube_get_videos(video_ids, parts?, max_width?, max_height?)`, `youtube_get_channels(channel_ids?, for_username?, parts?, limit?, page_token?)`, and `youtube_list_playlist_items(playlist_id, parts?, page_token?, limit?)`.
- `spotify_search(query, types?, market?, limit?, offset?, include_external?)`, `spotify_get_track(track_id, market?)`, `spotify_get_artist(artist_id)`, `spotify_get_album(album_id, market?)`, and `spotify_get_playlist(playlist_id, market?, fields?, additional_types?)`.

Credential providers and fallback env vars:
- Google Books: provider `google_books`, fields `api_key`, `key`, `token`, or `value`; optional env fallback `GOOGLE_BOOKS_API_KEY`.
- YouTube Data API: provider `youtube`, fields `api_key`, `key`, `token`, or `value`; env fallback `YOUTUBE_API_KEY`.
- Spotify: provider `spotify`, fields `access_token`, `bearer_token`, `token`, or `value`; env fallback `SPOTIFY_ACCESS_TOKEN`. If no access token is saved, catalog tools use `client_id` plus `client_secret` from the vault or `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` to request a client-credentials token.

### Community Publishing Service Tools

This batch includes:
- `reddit_search_posts(query, subreddit?, sort?, time_filter?, limit?, after?, include_over_18?)`, `reddit_list_subreddit_posts(subreddit, listing?, time_filter?, limit?, after?)`, `reddit_get_post(post_id, subreddit?, comment_limit?, comment_sort?)`, `reddit_get_subreddit(subreddit)`, and `reddit_get_user(username)`. Read tools use Reddit OAuth when available and otherwise fall back to public `.json` endpoints.
- `reddit_create_post(subreddit, title, kind?, text?, url?, resubmit?, send_replies?)`, `reddit_create_comment(parent_fullname, text)`, and `reddit_delete_thing(fullname)`. These require a user OAuth token or refresh token with the needed Reddit scopes.
- `discourse_search(query, page?)`, `discourse_list_latest_topics(page?)`, `discourse_get_topic(topic_id, include_raw?)`, and `discourse_get_post(post_id)`. Public forums can be read with only `base_url`; private forums can add an API key and username.
- `discourse_create_topic(title, raw, category_id?, tags?)`, `discourse_create_post(topic_id, raw)`, and `discourse_update_post(post_id, raw, edit_reason?)`; these require a Discourse API key plus API username.
- `medium_get_me()`, `medium_list_publications(user_id?)`, `medium_create_post(...)`, and `medium_create_publication_post(...)`. Medium's official API is archived upstream, but the token-based endpoints remain implemented for compatibility with existing accounts that still use them.
- X/Twitter: `twitter_get_me`, `twitter_get_user`, `twitter_search_recent`, `twitter_create_post`, `twitter_delete_post`, `twitter_like_post`, `twitter_repost`, and `twitter_send_direct_message`. Reads/search are SAFE; posting, deleting, liking, reposting, and DMs are MODERATE.
- LinkedIn: `linkedin_get_me` and `linkedin_create_post`. Profile lookup is SAFE; posting is MODERATE.
- Facebook Graph/Page tools: `facebook_graph_get_me`, `facebook_graph_get_node`, `facebook_page_list_accounts`, and `facebook_page_create_post`. Graph reads are SAFE; Page posting is MODERATE.

Credential providers and fallback env vars:
- Reddit: provider `reddit`, fields `access_token`, `refresh_token`, `client_id`, `client_secret`, and optional `base_url` / `public_base_url` / `token_url`; env fallbacks `REDDIT_ACCESS_TOKEN`, `REDDIT_REFRESH_TOKEN`, `REDDIT_CLIENT_ID`, and `REDDIT_CLIENT_SECRET`.
- Discourse: provider `discourse`, fields `base_url`, `api_key`, and `api_username`; env fallbacks `DISCOURSE_BASE_URL`, `DISCOURSE_API_KEY`, and `DISCOURSE_API_USERNAME`.
- Medium: provider `medium`, fields `access_token`, `token`, or `value`; env fallback `MEDIUM_ACCESS_TOKEN`.
- X/Twitter: provider `twitter` (aliases `x`, `x_twitter`, `twitter_oauth2`), fields `bearer_token`, `access_token`, `api_key`, `token`, or `value`; env fallbacks `TWITTER_BEARER_TOKEN` or `TWITTER_ACCESS_TOKEN`.
- LinkedIn: provider `linkedin`, fields `access_token`, `bearer_token`, `token`, or `value`; env fallback `LINKEDIN_ACCESS_TOKEN`.
- Facebook: provider `facebook` (aliases `facebook_graph`, `facebook_graph_api`, `meta_graph`), fields `access_token`, optional `page_access_token`, and optional `app_secret`; env fallbacks `FACEBOOK_ACCESS_TOKEN` and `FACEBOOK_APP_SECRET`.

### Time And HR Service Tools

This batch includes:
- `bamboohr_list_employees()`, `bamboohr_get_employee(employee_id, fields?)`, `bamboohr_create_employee(first_name, last_name, fields_json?)`, `bamboohr_update_employee(employee_id, fields_json)`, and `bamboohr_get_company_report(report_id, only_current?, format?)`.
- `beeminder_get_user()`, `beeminder_list_goals()`, `beeminder_get_goal(goal_slug)`, `beeminder_list_datapoints(goal_slug, page?, per_page?)`, `beeminder_create_datapoint(goal_slug, value, comment?, timestamp?, request_id?)`, `beeminder_update_datapoint(goal_slug, datapoint_id, fields_json)`, and `beeminder_delete_datapoint(goal_slug, datapoint_id)`.
- `clockify_list_workspaces()`, `clockify_list_users(workspace_id, status?, limit?)`, `clockify_list_projects(workspace_id, name?, archived?, limit?)`, `clockify_create_project(...)`, `clockify_list_time_entries(...)`, `clockify_create_time_entry(...)`, `clockify_update_time_entry(...)`, and `clockify_delete_time_entry(...)`.
- `harvest_get_me()`, `harvest_get_company()`, `harvest_list_clients(...)`, `harvest_list_projects(...)`, `harvest_list_tasks(...)`, `harvest_list_time_entries(...)`, `harvest_create_time_entry(...)`, `harvest_update_time_entry(...)`, `harvest_stop_time_entry(time_entry_id)`, and `harvest_delete_time_entry(time_entry_id)`.

Credential providers and fallback env vars:
- BambooHR: provider `bamboohr`, fields `api_key` and `subdomain`, optional `base_url`; env fallbacks `BAMBOOHR_API_KEY`, `BAMBOOHR_SUBDOMAIN`, and `BAMBOOHR_BASE_URL`.
- Beeminder: provider `beeminder`, fields `auth_token`, `access_token`, `api_key`, or `value`; env fallback `BEEMINDER_ACCESS_TOKEN`.
- Clockify: provider `clockify`, fields `api_key` or `value`; env fallback `CLOCKIFY_API_KEY`.
- Harvest: provider `harvest`, fields `access_token` and `account_id`, optional `base_url`; env fallbacks `HARVEST_ACCESS_TOKEN`, `HARVEST_ACCOUNT_ID`, and `HARVEST_BASE_URL`.

### Personal Device Service Tools

This batch includes:
- `oura_get_profile()`, `oura_get_daily_activity(start_date?, end_date?, limit?)`, `oura_get_daily_readiness(start_date?, end_date?, limit?)`, and `oura_get_daily_sleep(start_date?, end_date?, limit?)`.
- `strava_list_activities(before?, after?, limit?)`, `strava_get_activity(activity_id, include_all_efforts?)`, `strava_create_activity(...)`, `strava_update_activity(activity_id, fields_json)`, `strava_list_activity_comments(activity_id, limit?)`, and `strava_get_activity_streams(activity_id, keys?, key_by_type?)`.
- `homeassistant_get_config()`, `homeassistant_check_config()`, `homeassistant_list_states(limit?)`, `homeassistant_get_state(entity_id)`, `homeassistant_set_state(entity_id, state, attributes_json?)`, `homeassistant_list_services(limit?)`, `homeassistant_call_service(domain, service, data_json?)`, `homeassistant_list_events(limit?)`, `homeassistant_fire_event(event_type, data_json?)`, `homeassistant_render_template(template)`, and `homeassistant_get_logbook(...)`.
- `philips_hue_list_lights(limit?)`, `philips_hue_get_light(light_id)`, `philips_hue_update_light_state(...)`, and `philips_hue_delete_light(light_id)`. Hue tools require an existing bridge username; they do not press the bridge link button or create a Hue user implicitly.

Credential providers and fallback env vars:
- Oura: provider `oura`, fields `access_token`, `api_key`, `token`, or `value`; env fallback `OURA_ACCESS_TOKEN`.
- Strava: provider `strava`, fields `access_token`, `token`, or `value`; env fallback `STRAVA_ACCESS_TOKEN`.
- Home Assistant: provider `homeassistant`, fields `base_url` and `access_token`; env fallbacks `HOMEASSISTANT_BASE_URL` and `HOMEASSISTANT_ACCESS_TOKEN`.
- Philips Hue: provider `philips_hue`, fields `access_token` and `username`, optional `base_url`; env fallbacks `PHILIPS_HUE_ACCESS_TOKEN`, `PHILIPS_HUE_USERNAME`, and `PHILIPS_HUE_BASE_URL`.

### Marketing Contact Service Tools

This batch includes:
- `activecampaign_list_contacts(...)`, `activecampaign_get_contact(contact_id)`, `activecampaign_sync_contact(...)`, `activecampaign_update_contact(contact_id, fields_json)`, `activecampaign_list_lists(limit?)`, `activecampaign_list_tags(...)`, `activecampaign_add_contact_to_list(...)`, and `activecampaign_add_contact_tag(contact_id, tag_id)`. Reads are SAFE; sync/update/list/tag membership changes are MODERATE.
- `convertkit_get_account()`, `convertkit_list_forms()`, `convertkit_list_tags()`, `convertkit_list_subscribers(...)`, `convertkit_add_subscriber_to_form(...)`, and `convertkit_add_subscriber_to_tag(...)`. Reads are SAFE; subscription writes are MODERATE.
- `getresponse_list_campaigns()`, `getresponse_list_contacts(...)`, `getresponse_get_contact(contact_id)`, `getresponse_create_contact(...)`, `getresponse_update_contact(...)`, and `getresponse_delete_contact(contact_id)`. Reads are SAFE; contact writes/deletes are MODERATE.
- `mailerlite_list_subscribers(...)`, `mailerlite_get_subscriber(subscriber_id)`, `mailerlite_create_subscriber(...)`, `mailerlite_update_subscriber(...)`, and `mailerlite_list_groups(...)`. Reads are SAFE; subscriber writes are MODERATE.
- `actionnetwork_list_records(...)`, `actionnetwork_get_record(...)`, `actionnetwork_create_person(...)`, `actionnetwork_update_person(...)`, `actionnetwork_create_event(...)`, `actionnetwork_create_petition(...)`, `actionnetwork_create_attendance(...)`, `actionnetwork_create_signature(...)`, `actionnetwork_add_person_tag(...)`, and `actionnetwork_remove_person_tag(...)`. Reads are SAFE; person/event/petition/signature/tag changes are MODERATE.
- `autopilot_list_contacts(...)`, `autopilot_get_contact(contact_id)`, `autopilot_upsert_contact(...)`, `autopilot_delete_contact(contact_id)`, `autopilot_list_lists(...)`, `autopilot_create_list(name)`, `autopilot_update_contact_list_membership(...)`, and `autopilot_add_contact_to_journey(...)`. Reads are SAFE; contact/list/journey writes are MODERATE.
- `egoi_list_lists(...)`, `egoi_list_contacts(list_id, ...)`, `egoi_get_contact(...)`, `egoi_create_contact(...)`, and `egoi_update_contact(...)`. Reads are SAFE; contact writes are MODERATE.
- `vero_identify_user(...)`, `vero_alias_user(...)`, `vero_update_user_subscription(...)`, `vero_update_user_tags(...)`, and `vero_track_event(...)`. These are MODERATE because they write Vero user or event data.
- `customerio_list_campaigns()`, `customerio_get_campaign(campaign_id)`, `customerio_upsert_customer(...)`, `customerio_track_event(...)`, `customerio_track_anonymous_event(...)`, and `customerio_update_segment(...)`. Campaign reads are SAFE; customer, event, and segment writes are MODERATE.
- `iterable_list_lists()`, `iterable_get_user(identifier, value)`, `iterable_upsert_user(...)`, `iterable_track_event(...)`, and `iterable_update_list_subscribers(...)`. List/user reads are SAFE; user, event, and list membership writes are MODERATE.
- `posthog_capture_event(...)`, `posthog_identify(...)`, `posthog_create_alias(...)`, and `posthog_track_page_or_screen(...)`. All PostHog event writes are MODERATE.
- `segment_identify(...)`, `segment_track(...)`, and `segment_group(...)`. All Segment calls are MODERATE because they emit analytics/customer data.
- `lemlist_list_campaigns(...)`, `lemlist_get_campaign_stats(...)`, `lemlist_list_activities(...)`, `lemlist_get_lead(email)`, `lemlist_create_lead(...)`, `lemlist_remove_lead(...)`, `lemlist_get_team()`, `lemlist_get_team_credits()`, `lemlist_list_unsubscribes(...)`, and `lemlist_update_unsubscribe(...)`. Reads are SAFE; lead and unsubscribe changes are MODERATE.
- `sendy_create_campaign(...)`, `sendy_add_subscriber(...)`, `sendy_get_subscriber_status(...)`, `sendy_count_active_subscribers(list_id)`, and `sendy_update_subscriber_subscription(...)`. Status/count reads are SAFE; campaign/subscriber writes are MODERATE.
- `emelia_list_campaigns(...)`, `emelia_get_campaign(campaign_id)`, `emelia_create_campaign(name)`, `emelia_update_campaign_status(...)`, `emelia_duplicate_campaign(...)`, `emelia_add_contact_to_campaign(...)`, `emelia_list_contact_lists(...)`, and `emelia_add_contact_to_list(...)`. Reads are SAFE; campaign/contact writes are MODERATE.
- `mautic_list_contacts(...)`, `mautic_get_contact(contact_id)`, `mautic_create_contact(...)`, `mautic_update_contact(...)`, `mautic_delete_contact(contact_id)`, `mautic_list_companies(...)`, `mautic_get_company(company_id)`, `mautic_create_company(...)`, `mautic_update_company(...)`, `mautic_delete_company(company_id)`, contact segment/campaign/company membership helpers, and email send helpers. Contact/company reads are SAFE; writes, membership changes, deletes, and sends are MODERATE.

Credential providers and fallback env vars:
- ActiveCampaign: provider `activecampaign`, fields `api_key` and `api_url` / `base_url`; env fallbacks `ACTIVECAMPAIGN_API_KEY` and `ACTIVECAMPAIGN_BASE_URL`.
- ConvertKit: provider `convertkit`, fields `api_secret`, `api_key`, or `value`; env fallback `CONVERTKIT_API_SECRET`.
- GetResponse: provider `getresponse`, fields `api_key`, `access_token`, or `value`; env fallback `GETRESPONSE_API_KEY`.
- MailerLite: provider `mailerlite`, fields `api_key`, `access_token`, or `value`; env fallback `MAILERLITE_API_KEY`. Set `MAILERLITE_CLASSIC_API=true` or credential field `classic_api=true` for Classic API header style.
- Action Network: provider `actionnetwork`, fields `api_key`, `token`, or `value`, optional `base_url`; aliases `action_network`, `actionnetwork_api`, and `action_network_api`; env fallbacks `ACTIONNETWORK_API_KEY` and `ACTIONNETWORK_BASE_URL`.
- Autopilot: provider `autopilot`, field `api_key`, `token`, or `value`, optional `base_url`; env fallbacks `AUTOPILOT_API_KEY` and `AUTOPILOT_BASE_URL`.
- E-goi: provider `egoi`, field `api_key`, `token`, or `value`, optional `base_url`; aliases `e_goi`, `egoi_api`, and `e_goi_api`; env fallbacks `EGOI_API_KEY` and `EGOI_BASE_URL`.
- Vero: provider `vero`, field `auth_token`, `api_key`, `token`, or `value`, optional `base_url`; env fallbacks `VERO_AUTH_TOKEN` and `VERO_BASE_URL`.
- Customer.io: provider `customerio`, fields `tracking_site_id`, `tracking_api_key`, optional `app_api_key`, and optional `region` / base URLs; env fallbacks `CUSTOMERIO_TRACKING_SITE_ID`, `CUSTOMERIO_TRACKING_API_KEY`, `CUSTOMERIO_APP_API_KEY`, `CUSTOMERIO_REGION`, `CUSTOMERIO_TRACKING_BASE_URL`, and `CUSTOMERIO_APP_BASE_URL`.
- Iterable: provider `iterable`, fields `api_key` and optional `base_url`; env fallbacks `ITERABLE_API_KEY` and `ITERABLE_BASE_URL`.
- PostHog: provider `posthog`, fields `api_key` / `project_api_key` and optional `base_url`; env fallbacks `POSTHOG_API_KEY` and `POSTHOG_BASE_URL`.
- Segment: provider `segment`, field `write_key`; env fallbacks `SEGMENT_WRITE_KEY` and `SEGMENT_BASE_URL`.
- Lemlist: provider `lemlist`, fields `api_key` / `apiKey` / `token` / `value`, optional `base_url`; env fallbacks `LEMLIST_API_KEY` and `LEMLIST_BASE_URL`.
- Sendy: provider `sendy`, fields `url` / `base_url` and `api_key` / `apiKey` / `value`; env fallbacks `SENDY_URL`, `SENDY_BASE_URL`, and `SENDY_API_KEY`.
- Emelia: provider `emelia`, fields `api_key` / `apiKey` / `token` / `value`, optional `graphql_url`; env fallbacks `EMELIA_API_KEY` and `EMELIA_GRAPHQL_URL`.
- Mautic: provider `mautic`, fields `base_url` / `url`, plus `access_token` / `token` for bearer auth or `username` plus `password` for basic auth; env fallback supports `MAUTIC_BASE_URL`, `MAUTIC_ACCESS_TOKEN`, `MAUTIC_USERNAME`, and `MAUTIC_PASSWORD`.

### Developer Platform Tools

The developer-platform batch includes:
- `github_get_repository(owner, repo)`, `github_search_repositories(query, sort?, order?, limit?)`, `github_list_issues(owner, repo, state?, labels?, sort?, direction?, since?, limit?, include_pull_requests?)`, `github_get_issue(owner, repo, issue_number)`, `github_list_pull_requests(owner, repo, state?, sort?, direction?, limit?)`, `github_list_releases(owner, repo, limit?)`, and `github_get_release(owner, repo, tag_name)`.
- `gitlab_get_project(project)`, `gitlab_search_projects(query, limit?, simple?)`, `gitlab_list_project_issues(project, state?, labels?, order_by?, sort?, search?, limit?)`, `gitlab_get_project_issue(project, issue_iid)`, `gitlab_list_project_releases(project, order_by?, sort?, limit?)`, `gitlab_get_project_release(project, tag_name)`, and `gitlab_list_user_projects(user_id, limit?)`.
- `graphql_execute_query(query, variables_json?, operation_name?, endpoint?, headers_json?)` for generic GraphQL POST requests. It is MODERATE because it can hit arbitrary endpoints and can run mutations.

GitHub tools use vault provider `github` fields `access_token`, `token`,
`api_key`, or `value`, then `GITHUB_TOKEN`. GitHub Enterprise can be configured
with vault field `base_url`, `api_base_url`, `server`, or env
`GITHUB_API_BASE_URL`.

GitLab tools use vault provider `gitlab` fields `access_token`,
`private_token`, `token`, `api_key`, or `value`, then `GITLAB_TOKEN`. GitLab
self-managed instances can be configured with vault field `base_url`, `server`,
or env `GITLAB_BASE_URL`; plain instance URLs automatically get `/api/v4`
appended.

GraphQL uses vault provider `graphql` fields `endpoint` / `graphql_url` /
`api_url` / `base_url` / `url`, optional `bearer_token` / `access_token` /
`token`, optional `api_key` plus `api_key_header`, and optional `headers_json`.
Env fallback supports `GRAPHQL_ENDPOINT`, `GRAPHQL_BEARER_TOKEN`,
`GRAPHQL_API_KEY`, `GRAPHQL_API_KEY_HEADER`, and `GRAPHQL_HEADERS_JSON`.

### Build And CI Service Tools

This batch includes:
- `circleci_list_pipelines(vcs, project_slug, branch?, limit?, page_token?)`, `circleci_get_pipeline(vcs, project_slug, pipeline_number)`, and `circleci_trigger_pipeline(vcs, project_slug, branch?, tag?, parameters_json?)`.
- `travisci_list_builds(include?, sort_by?, order?, limit?)`, `travisci_get_build(build_id, include?)`, `travisci_trigger_build(slug, branch, message?, merge_mode?, config_json?)`, `travisci_restart_build(build_id)`, and `travisci_cancel_build(build_id)`.
- `jenkins_get_instance(tree?)`, `jenkins_list_jobs(limit?)`, `jenkins_list_job_builds(job_name, limit?)`, `jenkins_trigger_job(job_name)`, `jenkins_trigger_job_with_parameters(job_name, parameters_json)`, `jenkins_copy_job(source_job_name, new_job_name)`, `jenkins_create_job(new_job_name, config_xml)`, `jenkins_quiet_down(reason?)`, `jenkins_cancel_quiet_down()`, `jenkins_restart_instance(mode?)`, and `jenkins_shutdown_instance(mode?)`.

Credential providers and fallback env vars:
- CircleCI: provider `circleci`, fields `api_key`, `api_token`, `token`, or `value`; env fallback `CIRCLECI_API_TOKEN`.
- Travis CI: provider `travisci`, fields `api_token`, `access_token`, `token`, or `value`; env fallback `TRAVISCI_API_TOKEN`.
- Jenkins: provider `jenkins`, fields `base_url`, `username`, and `api_key` / `api_token` / `token`; env fallbacks `JENKINS_BASE_URL`, `JENKINS_USERNAME`, and `JENKINS_API_TOKEN`.

### File Storage Service Tools

This batch includes:
- `dropbox_get_current_account()`, `dropbox_get_metadata(path)`, `dropbox_list_folder(path?, recursive?, include_deleted?, limit?)`, `dropbox_search(query, path?, filename_only?, limit?)`, `dropbox_download_file(path, max_bytes?)`, `dropbox_upload_text_file(path, content, mode?)`, `dropbox_create_folder(path)`, `dropbox_copy_path(from_path, to_path)`, `dropbox_move_path(from_path, to_path)`, and `dropbox_delete_path(path)`.
- `nextcloud_list_folder(path?, depth?)`, `nextcloud_download_file(path, max_bytes?)`, `nextcloud_upload_text_file(path, content)`, `nextcloud_create_folder(path)`, `nextcloud_copy_path(from_path, to_path)`, `nextcloud_move_path(from_path, to_path)`, `nextcloud_delete_path(path)`, `nextcloud_list_users(search?, limit?)`, and `nextcloud_get_user(user_id)`.
- `s3_list_buckets()`, `s3_list_objects(bucket, prefix?, delimiter?, limit?)`, `s3_get_object_text(bucket, key, max_bytes?)`, `s3_upload_text_object(bucket, key, content, content_type?)`, `s3_copy_object(source_bucket, source_key, destination_bucket, destination_key)`, `s3_delete_object(bucket, key)`, `s3_create_folder(bucket, folder_key)`, `s3_create_bucket(bucket, region?)`, and `s3_delete_bucket(bucket)`.

Credential providers and fallback env vars:
- Dropbox: provider `dropbox`, fields `access_token`, `token`, or `value`; env fallback `DROPBOX_ACCESS_TOKEN`.
- Nextcloud: provider `nextcloud`, field `webdav_url` plus either `username` and `password` or `access_token`; env fallbacks `NEXTCLOUD_WEBDAV_URL`, `NEXTCLOUD_USERNAME`, `NEXTCLOUD_PASSWORD`, and `NEXTCLOUD_ACCESS_TOKEN`.
- S3: provider `s3`, fields `access_key_id`, `secret_access_key`, optional `session_token`, `region`, `endpoint_url`, and `force_path_style`; env fallbacks `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`, `AWS_REGION`, `AWS_ENDPOINT_URL_S3`, and `S3_FORCE_PATH_STYLE`.

### AWS Service Tools

This batch includes:
- `aws_lambda_list_functions(region_name?, marker?, limit?)` and `aws_lambda_invoke(function_name, payload_json?, qualifier?, invocation_type?, log_type?, region_name?)`.
- `aws_sns_list_topics(region_name?, next_token?)`, `aws_sns_create_topic(name, attributes_json?, region_name?)`, `aws_sns_publish(topic_arn, message, subject?, message_attributes_json?, message_group_id?, message_deduplication_id?, region_name?)`, and `aws_sns_delete_topic(topic_arn, region_name?)`.
- `aws_ses_send_email(source, to_addresses, subject, text_body?, html_body?, cc_addresses?, bcc_addresses?, reply_to_addresses?, region_name?)`, `aws_ses_list_identities(identity_type?, next_token?, limit?, region_name?)`, `aws_ses_verify_email_identity(email_address, region_name?)`, `aws_ses_list_templates(next_token?, limit?, region_name?)`, `aws_ses_get_template(template_name, region_name?)`, `aws_ses_create_template(template_name, subject_part, text_part?, html_part?, region_name?)`, `aws_ses_update_template(template_name, subject_part, text_part?, html_part?, region_name?)`, and `aws_ses_delete_template(template_name, region_name?)`.
- `aws_textract_analyze_expense(document_base64, simplify?, region_name?)` for receipt/invoice image or PDF bytes.
- `aws_transcribe_start_job(job_name, media_file_uri, language_code?, detect_language?, output_bucket?, output_key?, settings_json?, region_name?)`, `aws_transcribe_get_job(job_name, region_name?)`, `aws_transcribe_list_jobs(status?, job_name_contains?, next_token?, limit?, region_name?)`, and `aws_transcribe_delete_job(job_name, region_name?)`.

Credential providers and fallback env vars:
- AWS services: provider `aws`, fields `access_key_id`, `secret_access_key`, optional `session_token`, `region`, and `endpoint_url`; aliases `amazon_web_services`, `s3`, and `aws_s3` are accepted so saved S3 connections can be reused. Env fallback supports `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`, and `AWS_REGION`.

### Business And Language Service Tools

This batch includes:
- `bitly_get_bitlink(bitlink_id)`, `bitly_create_bitlink(long_url, title?, domain?, group_guid?, tags?)`, and `bitly_update_bitlink(bitlink_id, long_url?, title?, archived?, group_guid?, tags?)`. Create/update are MODERATE because they change Bitly state.
- `brandfetch_get_brand(domain)`, `brandfetch_get_brand_logos(domain)`, and `brandfetch_get_brand_colors(domain)`.
- `marketstack_get_eod(symbols, latest?, date?, date_from?, date_to?, limit?)`, `marketstack_get_ticker(symbol)`, and `marketstack_get_exchange(exchange)`.
- `deepl_translate_text(text, target_lang, source_lang?, formality?, preserve_formatting?)` and `deepl_list_languages(language_type?)`. Translation is MODERATE because it sends user text to DeepL and consumes quota.
- `lingvanex_translate_text(text, target_lang, source_lang?, platform?, translate_mode?)` and `lingvanex_list_languages()`. Translation is MODERATE because it sends user text to LingvaNex and consumes quota.
- `apitemplate_list_templates(template_type?)`, `apitemplate_get_account()`, `apitemplate_create_image(template_id, overrides_json?)`, and `apitemplate_create_pdf(template_id, properties_json)`. Create operations are MODERATE because they generate billable remote artifacts.
- `onesimple_create_pdf(url, ...)`, `onesimple_create_screenshot(url, ...)`, `onesimple_get_page_info(url, include_headers?)`, `onesimple_get_exchange_rate(value, from_currency, to_currency)`, `onesimple_get_image_metadata(image_url)`, `onesimple_validate_email(email)`, `onesimple_expand_url(url)`, and `onesimple_create_qr_code(content, ...)`. These are MODERATE because they send user-provided URLs, content, or addresses to an external API.
- `dhl_track_shipment(tracking_number, recipient_postal_code?)` for shipment tracking.
- `onfleet_test_auth()`, `onfleet_list_tasks(...)`, `onfleet_get_task(task_id)`, `onfleet_list_workers(...)`, `onfleet_get_worker(worker_id)`, `onfleet_list_teams(limit?)`, `onfleet_get_team(team_id)`, and `onfleet_complete_task(task_id, ...)`. Reads are SAFE; force-complete is MODERATE because it changes dispatch task state.
- `phantombuster_list_agents(limit?)`, `phantombuster_get_agent(agent_id)`, `phantombuster_get_agent_output(agent_id, ...)`, `phantombuster_launch_agent(agent_id, ...)`, and `phantombuster_delete_agent(agent_id)`. Launch/delete are MODERATE because they run or remove remote automation agents.

Credential providers and fallback env vars:
- Bitly: provider `bitly`, fields `access_token`, `token`, `api_key`, or `value`; env fallback `BITLY_TOKEN`.
- Brandfetch: provider `brandfetch`, fields `api_key`, `token`, or `value`; env fallback `BRANDFETCH_API_KEY`.
- Marketstack: provider `marketstack`, fields `api_key`, `access_key`, `token`, or `value`; env fallback `MARKETSTACK_API_KEY`.
- DeepL: provider `deepl`, fields `api_key`, `auth_key`, `token`, or `value`; env fallback `DEEPL_API_KEY`. Use `api_plan` / `plan` or `DEEPL_API_PLAN=free` for the free endpoint.
- LingvaNex: provider `lingvanex`, fields `api_key`, `access_token`, `token`, or `value`; env fallback `LINGVANEX_API_KEY`. Use `base_url` / `url` or `LINGVANEX_BASE_URL` for non-default API roots.
- APITemplate: provider `apitemplate`, fields `api_key`, `token`, or `value`; env fallback `APITEMPLATE_API_KEY`. Use `base_url` / `url` or `APITEMPLATE_BASE_URL` for non-default API roots.
- One Simple API: provider `onesimple`, fields `api_token`, `api_key`, `token`, or `value`; env fallback `ONESIMPLE_API_TOKEN`. Use `base_url` / `url` or `ONESIMPLE_BASE_URL` for non-default API roots.
- DHL: provider `dhl`, fields `api_key` / `apiKey` / `value`; env fallback `DHL_API_KEY`. Use `base_url` / `url` or `DHL_BASE_URL` for non-default API roots.
- Onfleet: provider `onfleet`, fields `api_key` / `apiKey` / `token` / `value`; env fallback `ONFLEET_API_KEY`. Use `base_url` / `url` or `ONFLEET_BASE_URL` for non-default API roots.
- Phantombuster: provider `phantombuster`, fields `api_key` / `apiKey` / `token` / `value`; env fallback `PHANTOMBUSTER_API_KEY`. Use `base_url` / `url` or `PHANTOMBUSTER_BASE_URL` for non-default API roots.

### Productivity Service Tools

This batch includes:
- `todoist_list_tasks(project_id?, section_id?, label?, filter_query?, limit?)`, `todoist_get_task(task_id)`, `todoist_create_task(...)`, `todoist_update_task(...)`, `todoist_close_task(task_id)`, `todoist_list_projects(limit?)`, `todoist_get_project(project_id)`, and `todoist_create_project(...)`. Create/update/close are MODERATE because they change Todoist state.
- `trello_search(query, model_types?, limit?, partial?)`, `trello_get_board(board_id, fields?)`, `trello_list_board_lists(board_id, filter_value?, limit?)`, `trello_list_cards(list_id, filter_value?, limit?)`, `trello_get_card(card_id, fields?)`, `trello_create_card(...)`, `trello_update_card(...)`, and `trello_add_card_comment(card_id, text)`. Create/update/comment are MODERATE because they change Trello state.

Credential providers and fallback env vars:
- Todoist: provider `todoist`, fields `api_key`, `access_token`, `token`, or `value`; env fallback `TODOIST_API_KEY`. Use `base_url` / `url` or `TODOIST_BASE_URL` for non-default API roots.
- Trello: provider `trello`, fields `api_key` / `key` and `api_token` / `token` / `value`; env fallback `TRELLO_API_KEY` plus `TRELLO_API_TOKEN`. Use `base_url` / `url` or `TRELLO_BASE_URL` for non-default API roots.

### Bookmark Link Service Tools

This batch includes:
- `raindrop_list_bookmarks(...)`, `raindrop_get_bookmark(bookmark_id)`, `raindrop_list_collections(...)`, `raindrop_get_collection(collection_id)`, `raindrop_list_tags(collection_id?)`, and `raindrop_get_user(user_id?)` for SAFE Raindrop bookmark, collection, tag, and user reads.
- `raindrop_create_bookmark(...)`, `raindrop_update_bookmark(bookmark_id, fields_json)`, `raindrop_delete_bookmark(bookmark_id)`, and `raindrop_delete_tags(tags, collection_id?)`. These are MODERATE because they change saved bookmarks or tag state.
- `yourls_shorten_url(...)`, `yourls_expand_url(short_url)`, `yourls_get_url_stats(short_url)`, and `yourls_get_db_stats()`. Shortening is MODERATE because it creates a server-side short link; expand/stats are SAFE.

Credential providers and fallback env vars:
- Raindrop: provider `raindrop`, fields `access_token`, `token`, or `value`; env fallback `RAINDROP_ACCESS_TOKEN`. Use `base_url` / `url` or `RAINDROP_BASE_URL` for non-default API roots.
- YOURLS: provider `yourls`, field `url` for the site root or `yourls-api.php` URL, plus `signature`; alternatively use `username` plus `password`. Env fallback supports `YOURLS_URL`, `YOURLS_SIGNATURE`, `YOURLS_USERNAME`, and `YOURLS_PASSWORD`.

### Work Tracking Service Tools

This batch includes:
- `asana_get_user(user_gid?)`, `asana_list_users(workspace_gid, limit?)`, `asana_list_projects(workspace_gid?, team_gid?, archived?, limit?)`, `asana_get_project(project_gid, opt_fields?)`, `asana_create_project(...)`, `asana_update_project(...)`, `asana_list_tasks(...)`, `asana_search_tasks(...)`, `asana_get_task(task_gid, opt_fields?)`, `asana_create_task(...)`, `asana_create_subtask(...)`, `asana_update_task(...)`, and `asana_add_task_comment(task_gid, text, is_html?)`. Create/update/comment operations are MODERATE because they change Asana state.
- `linear_list_teams(limit?)`, `linear_list_users(limit?)`, `linear_list_workflow_states(team_id?, limit?)`, `linear_list_issues(team_id?, assignee_id?, state_id?, limit?)`, `linear_get_issue(issue_id)`, `linear_create_issue(...)`, `linear_update_issue(...)`, `linear_add_issue_comment(issue_id, body, parent_id?)`, and `linear_add_issue_link(issue_id, url)`. Create/update/comment/link operations are MODERATE because they change Linear state.

Credential providers and fallback env vars:
- Asana: provider `asana`, fields `access_token`, `api_key`, `token`, or `value`; env fallback `ASANA_ACCESS_TOKEN`. Use `base_url` / `url` or `ASANA_BASE_URL` for non-default API roots.
- Linear: provider `linear`, fields `api_key`, `access_token`, `token`, or `value`; env fallback `LINEAR_API_KEY`. Use `api_url` / `graphql_url` / `base_url` / `url` or `LINEAR_API_URL` for non-default GraphQL endpoints.

### Project Management Service Tools

This batch includes:
- `jira_get_myself()`, `jira_list_projects(query?, limit?)`, `jira_search_issues(jql, fields?, limit?)`, `jira_get_issue(issue_key, fields?, expand?)`, `jira_create_issue(...)`, `jira_update_issue(...)`, `jira_list_issue_transitions(issue_key)`, `jira_list_users(query, limit?)`, `jira_list_issue_comments(issue_key, limit?)`, and `jira_add_issue_comment(issue_key, body)`. Create/update/comment operations are MODERATE because they change Jira state.
- `clickup_list_teams()`, `clickup_list_spaces(team_id, archived?)`, `clickup_list_folders(space_id, archived?)`, `clickup_list_lists(folder_id?, space_id?, archived?)`, `clickup_get_task(task_id, include_subtasks?, include_markdown_description?)`, `clickup_list_tasks(...)`, `clickup_create_task(...)`, `clickup_update_task(...)`, `clickup_list_task_comments(task_id)`, and `clickup_add_task_comment(task_id, comment_text, notify_all?)`. Create/update/comment operations are MODERATE because they change ClickUp state.
- `monday_get_me()`, `monday_list_boards(limit?, page?)`, `monday_get_board(board_id)`, `monday_create_board(...)`, `monday_archive_board(board_id)`, `monday_list_board_columns(board_id)`, `monday_create_board_column(...)`, `monday_list_board_groups(board_id)`, `monday_create_board_group(...)`, `monday_list_items(...)`, `monday_get_item(item_ids)`, `monday_create_item(...)`, `monday_update_item_columns(...)`, `monday_add_item_update(item_id, body)`, `monday_move_item(item_id, group_id)`, and `monday_delete_item(item_id)`. Create/archive/update/move/delete operations are MODERATE because they change Monday state.
- `taiga_list_projects(query?, member_id?, limit?)`, `taiga_list_records(resource, ...)`, `taiga_get_record(resource, record_id)`, `taiga_create_record(...)`, `taiga_update_record(...)`, and `taiga_delete_record(resource, record_id)`. Create/update/delete operations are MODERATE because they change Taiga state.
- `wekan_get_current_user()`, `wekan_list_users()`, `wekan_list_user_boards(user_id?, limit?)`, `wekan_get_board(board_id)`, `wekan_create_board(...)`, `wekan_delete_board(board_id)`, `wekan_list_lists(board_id, limit?)`, `wekan_create_list(board_id, title)`, `wekan_delete_list(board_id, list_id)`, `wekan_list_cards(...)`, `wekan_get_card(...)`, `wekan_create_card(...)`, `wekan_update_card(...)`, `wekan_delete_card(...)`, `wekan_list_card_comments(board_id, card_id, limit?)`, and `wekan_add_card_comment(...)`. Create/update/delete/comment operations are MODERATE because they change Wekan state.

Credential providers and fallback env vars:
- Jira: provider `jira`, fields `access_token`, `bearer_token`, `token`, or `value` for bearer auth; or `email` / `username` plus `api_token` / `apiToken` / `password` for basic auth. Use `base_url` / `domain` / `url` / `site_url` or `JIRA_BASE_URL` for the Jira Cloud site, such as `https://example.atlassian.net`. Env fallback supports `JIRA_ACCESS_TOKEN` or `JIRA_EMAIL` plus `JIRA_API_TOKEN`.
- ClickUp: provider `clickup`, fields `access_token`, `api_key`, `token`, or `value`; env fallback `CLICKUP_ACCESS_TOKEN`. Use `base_url` / `url` or `CLICKUP_BASE_URL` for non-default API roots.
- Monday: provider `monday`, fields `api_token`, `apiToken`, `access_token`, `token`, or `value`; env fallback `MONDAY_API_TOKEN`. Use `api_url` / `graphql_url` / `base_url` / `url` or `MONDAY_API_URL` for non-default GraphQL endpoints.
- Taiga: provider `taiga`, fields `auth_token`, `access_token`, `bearer_token`, `token`, or `value`; env fallback `TAIGA_AUTH_TOKEN`. Username/password login is also supported with `username` plus `password`, or `TAIGA_USERNAME` plus `TAIGA_PASSWORD`. Use `api_url` / `base_url` / `url` or `TAIGA_BASE_URL` for self-hosted instances.
- Wekan: provider `wekan`, fields `session_token`, `token`, `access_token`, `bearer_token`, or `value`; env fallback `WEKAN_TOKEN`. Username/password login is also supported with `username` plus `password`, or `WEKAN_USERNAME` plus `WEKAN_PASSWORD`. Use `base_url` / `url` or `WEKAN_BASE_URL` for the Wekan instance root.

### Enterprise Business Service Tools

This batch includes:
- `erpnext_get_logged_user()`, `erpnext_list_documents(doc_type, fields?, filters_json?, limit?)`, `erpnext_get_document(doc_type, document_name)`, `erpnext_create_document(doc_type, fields_json)`, `erpnext_update_document(doc_type, document_name, fields_json)`, and `erpnext_delete_document(doc_type, document_name)`. Create/update/delete operations are MODERATE because they change ERPNext records.
- `odoo_get_server_version()`, `odoo_list_records(model, fields?, filters_json?, limit?)`, `odoo_get_record(model, record_id, fields?)`, `odoo_create_record(model, fields_json)`, `odoo_update_record(model, record_id, fields_json)`, and `odoo_delete_record(model, record_id)`. Create/update/delete operations are MODERATE because they change Odoo records.
- `invoiceninja_list_records(resource, include?, status?, filters_json?, limit?)`, `invoiceninja_get_record(resource, record_id, include?)`, `invoiceninja_create_record(resource, fields_json, query_json?)`, `invoiceninja_delete_record(resource, record_id)`, and `invoiceninja_email_invoice_or_quote(resource, record_id)`. Create/delete/email operations are MODERATE because they change or send Invoice Ninja records.

Credential providers and fallback env vars:
- ERPNext: provider `erpnext`, fields `api_key` / `apiKey` plus `api_secret` / `apiSecret`; env fallbacks `ERPNEXT_API_KEY` and `ERPNEXT_API_SECRET`. Use `base_url` / `url` / `domain` or `ERPNEXT_BASE_URL`; cloud-hosted subdomain/domain fallback is also supported with `ERPNEXT_SUBDOMAIN` and `ERPNEXT_CLOUD_DOMAIN`.
- Odoo: provider `odoo`, fields `url`, `username`, `password` / `api_key`, and `database` / `db`; env fallbacks `ODOO_URL`, `ODOO_USERNAME`, `ODOO_PASSWORD`, and `ODOO_DATABASE`.
- Invoice Ninja: provider `invoiceninja`, fields `api_token` / `apiToken` / `token`, optional `secret`, and optional `base_url` / `url`; env fallbacks `INVOICENINJA_API_TOKEN`, `INVOICENINJA_SECRET`, `INVOICENINJA_BASE_URL`, and `INVOICENINJA_API_VERSION`.

### Event And Meeting Service Tools

This batch includes:
- `demio_list_events(event_type?, limit?)`, `demio_get_event(event_id, active?, date_id?)`, `demio_register_event(event_id, name, email, fields_json?)`, and `demio_get_session_participants(date_id, status?, limit?)`. Registration is MODERATE because it creates an attendee registration.
- `zoom_list_meetings(meeting_type?, limit?)`, `zoom_get_meeting(meeting_id, occurrence_id?, show_previous_occurrences?)`, `zoom_create_meeting(topic, fields_json?)`, `zoom_update_meeting(meeting_id, fields_json)`, and `zoom_delete_meeting(meeting_id, occurrence_id?, schedule_for_reminder?)`. Create/update/delete operations are MODERATE because they change Zoom meetings.
- `gotowebinar_list_webinars(from_time?, to_time?, limit?)`, `gotowebinar_get_webinar(webinar_key)`, `gotowebinar_create_webinar(subject, times_json, fields_json?)`, `gotowebinar_update_webinar(webinar_key, fields_json, notify_participants?)`, `gotowebinar_list_sessions(webinar_key?, from_time?, to_time?, limit?)`, `gotowebinar_get_session(webinar_key, session_key)`, `gotowebinar_list_registrants(webinar_key, limit?)`, `gotowebinar_get_registrant(webinar_key, registrant_key)`, `gotowebinar_create_registrant(...)`, and `gotowebinar_delete_registrant(webinar_key, registrant_key)`. Create/update/delete operations are MODERATE because they change webinars or registrations.

Credential providers and fallback env vars:
- Demio: provider `demio`, fields `api_key` / `apiKey` plus `api_secret` / `apiSecret`; env fallbacks `DEMIO_API_KEY` and `DEMIO_API_SECRET`. Use `base_url` / `api_url` / `url` or `DEMIO_BASE_URL` for non-default API roots.
- Zoom: provider `zoom`, fields `access_token`, `bearer_token`, `token`, or `value`; env fallback `ZOOM_ACCESS_TOKEN`. Use `base_url` / `api_url` / `url` or `ZOOM_BASE_URL` for non-default API roots.
- GoToWebinar: provider `gotowebinar`, fields `access_token`, `account_key`, and `organizer_key`; env fallbacks `GOTOWEBINAR_ACCESS_TOKEN`, `GOTOWEBINAR_ACCOUNT_KEY`, and `GOTOWEBINAR_ORGANIZER_KEY`. Use `base_url` / `api_url` / `url` or `GOTOWEBINAR_BASE_URL` for non-default API roots.

### Collaboration And Data Service Tools

This batch includes:
- `slack_list_channels(types?, exclude_archived?, limit?)`, `slack_get_channel_history(channel_id, ...)`, `slack_search_messages(query, ...)`, `slack_list_users(...)`, `slack_get_user(user_id)`, `slack_post_message(...)`, `slack_update_message(...)`, and `slack_add_reaction(...)`. Post/update/reaction operations are MODERATE because they change Slack state.
- `notion_search(query?, object_type?, limit?)`, `notion_get_page(page_id)`, `notion_get_block_children(block_id, ...)`, `notion_query_data_source(...)`, `notion_create_page(...)`, `notion_update_page(...)`, and `notion_append_block_children(...)`. Create/update/append operations are MODERATE because they change Notion content.
- `airtable_list_bases()`, `airtable_get_base_schema(base_id)`, `airtable_list_records(...)`, `airtable_get_record(...)`, `airtable_create_records(...)`, `airtable_update_records(...)`, and `airtable_delete_record(...)`. Create/update/delete operations are MODERATE because they change Airtable data.

Credential providers and fallback env vars:
- Slack: provider `slack`, fields `bot_token`, `access_token`, `token`, or `value`; env fallback `SLACK_BOT_TOKEN` or `SLACK_ACCESS_TOKEN`. Use `base_url` / `url` or `SLACK_BASE_URL` for non-default API roots.
- Notion: provider `notion`, fields `api_key`, `access_token`, `token`, or `value`; env fallback `NOTION_API_KEY`. Use `notion_version` / `version` or `NOTION_VERSION` for the Notion API version; default is `2026-03-11`.
- Airtable: provider `airtable`, fields `access_token`, `api_key`, `token`, or `value`; env fallback `AIRTABLE_ACCESS_TOKEN` or `AIRTABLE_API_KEY`. Use `base_url` / `url` or `AIRTABLE_BASE_URL` for non-default API roots.

### Customer Engagement Service Tools

This batch includes:
- `hubspot_list_crm_objects(...)`, `hubspot_search_crm_objects(...)`, `hubspot_get_crm_object(...)`, `hubspot_create_crm_object(...)`, `hubspot_update_crm_object(...)`, and `hubspot_archive_crm_object(...)`. Create/update/archive operations are MODERATE because they change HubSpot CRM data.
- `zendesk_search(...)`, `zendesk_get_ticket(ticket_id)`, `zendesk_list_tickets(...)`, `zendesk_create_ticket(...)`, `zendesk_update_ticket(...)`, `zendesk_get_user(user_id)`, and `zendesk_search_users(query, ...)`. Create/update operations are MODERATE because they change Zendesk support data.
- `mailchimp_list_audiences(...)`, `mailchimp_list_members(...)`, `mailchimp_get_member(...)`, `mailchimp_add_or_update_member(...)`, `mailchimp_update_member_tags(...)`, and `mailchimp_list_campaigns(...)`. Member add/update and tag changes are MODERATE because they change Mailchimp audience data.

Credential providers and fallback env vars:
- HubSpot: provider `hubspot`, fields `private_app_token`, `app_token`, `access_token`, `token`, or `value`; env fallback `HUBSPOT_ACCESS_TOKEN`. Use `base_url` / `url` or `HUBSPOT_BASE_URL` for non-default API roots.
- Zendesk: provider `zendesk`, fields `access_token`, `token`, or `value` for bearer auth; or `email` plus `api_token` / `apiToken` / `password` and `subdomain` / `base_url` for API-token auth. Env fallback supports `ZENDESK_ACCESS_TOKEN` or `ZENDESK_EMAIL` plus `ZENDESK_API_TOKEN` and `ZENDESK_SUBDOMAIN`.
- Mailchimp: provider `mailchimp`, fields `api_key`, `access_token`, `token`, or `value`; env fallback `MAILCHIMP_API_KEY` or `MAILCHIMP_ACCESS_TOKEN`. Use `server_prefix` / `dc` / `data_center` or `MAILCHIMP_SERVER_PREFIX`; API keys ending in `-usX` derive the server prefix automatically.

### Support Service Tools

This batch includes:
- `freshdesk_list_tickets(...)`, `freshdesk_search_tickets(...)`, `freshdesk_get_ticket(ticket_id)`, `freshdesk_create_ticket(...)`, `freshdesk_update_ticket(...)`, `freshdesk_delete_ticket(ticket_id)`, `freshdesk_list_contacts(...)`, `freshdesk_get_contact(contact_id)`, `freshdesk_create_contact(...)`, and `freshdesk_update_contact(...)`. Create/update/delete operations are MODERATE because they change Freshdesk support data.
- `freshservice_list_tickets(...)`, `freshservice_get_ticket(ticket_id)`, `freshservice_create_ticket(...)`, `freshservice_update_ticket(...)`, `freshservice_list_requesters(...)`, and `freshservice_get_requester(requester_id)`. Create/update operations are MODERATE because they change Freshservice support data.
- `helpscout_list_mailboxes(...)`, `helpscout_get_mailbox(mailbox_id)`, `helpscout_list_conversations(...)`, `helpscout_get_conversation(conversation_id)`, `helpscout_create_conversation(...)`, `helpscout_create_thread(...)`, `helpscout_list_customers(...)`, `helpscout_get_customer(customer_id)`, `helpscout_create_customer(...)`, and `helpscout_update_customer(...)`. Create/update/thread operations are MODERATE because they change Help Scout inbox data.
- `intercom_list_contacts(...)`, `intercom_search_contacts(...)`, `intercom_get_contact(contact_id)`, `intercom_create_contact(...)`, `intercom_update_contact(...)`, `intercom_archive_contact(contact_id)`, `intercom_list_conversations(...)`, `intercom_get_conversation(conversation_id)`, and `intercom_reply_conversation(...)`. Create/update/archive/reply operations are MODERATE because they change Intercom workspace data or send customer-facing/admin messages.
- `drift_get_contact(contact_id)`, `drift_create_contact(...)`, `drift_update_contact(...)`, `drift_delete_contact(contact_id)`, and `drift_list_contact_attributes()`. Contact reads and attribute listing are SAFE; create/update/delete operations are MODERATE because they change Drift contacts.
- `servicenow_list_records(table, ...)`, `servicenow_get_record(table, sys_id, ...)`, `servicenow_create_record(table, fields_json)`, `servicenow_update_record(table, sys_id, fields_json)`, and `servicenow_delete_record(table, sys_id)` for ServiceNow table records such as incidents and users. Create/update/delete operations are MODERATE.
- `zammad_list_records(resource, ...)`, `zammad_get_record(resource, record_id)`, `zammad_create_record(resource, fields_json)`, and `zammad_update_record(resource, record_id, fields_json)` for Zammad tickets, users, organizations, and groups. Create/update operations are MODERATE.

Credential providers and fallback env vars:
- Freshdesk: provider `freshdesk`, fields `api_key`, `apiKey`, `token`, or `value`; env fallback `FRESHDESK_API_KEY`. Use `domain` / `subdomain` or `FRESHDESK_DOMAIN`, or `base_url` / `url` / `FRESHDESK_BASE_URL` for the full API root.
- Freshservice: provider `freshservice`, fields `api_key`, `apiKey`, `token`, or `value`; env fallback `FRESHSERVICE_API_KEY`. Use `domain` / `subdomain` or `FRESHSERVICE_DOMAIN`, or `base_url` / `url` / `FRESHSERVICE_BASE_URL` for the full API root.
- Help Scout: provider `helpscout`, fields `access_token`, `token`, or `value`; env fallback `HELPSCOUT_ACCESS_TOKEN`. Use `base_url` / `url` or `HELPSCOUT_BASE_URL` for non-default API roots.
- Intercom: provider `intercom`, fields `access_token`, `api_key`, `token`, or `value`; env fallback `INTERCOM_ACCESS_TOKEN`. Use `base_url` / `url` or `INTERCOM_BASE_URL` for regional API roots; `intercom_version` / `version` or `INTERCOM_VERSION` overrides the API version header.
- Drift: provider `drift`, fields `access_token`, `accessToken`, `api_key`, `token`, or `value`; env fallback `DRIFT_ACCESS_TOKEN`. Use `base_url` / `url` or `DRIFT_BASE_URL` for non-default API roots.
- ServiceNow: provider `servicenow`, fields `access_token`, `token`, or `value` for bearer auth; or `username` plus `password` for basic auth. Use `base_url` / `url` or `instance` / `subdomain`; env fallback supports `SERVICENOW_BASE_URL`, `SERVICENOW_INSTANCE`, `SERVICENOW_ACCESS_TOKEN`, `SERVICENOW_USERNAME`, and `SERVICENOW_PASSWORD`.
- Zammad: provider `zammad`, fields `token`, `api_token`, or `value` for token auth; or `username` plus `password` for basic auth. Use `base_url` / `url`; env fallback supports `ZAMMAD_BASE_URL`, `ZAMMAD_TOKEN`, `ZAMMAD_USERNAME`, and `ZAMMAD_PASSWORD`.

### Sales CRM Service Tools

This batch includes:
- `salesforce_query_records(soql, ...)` and `salesforce_get_record(object_name, record_id, ...)` for SAFE Salesforce reads across standard and custom objects. `salesforce_create_record(...)`, `salesforce_update_record(...)`, and `salesforce_delete_record(...)` are MODERATE because they change Salesforce data.
- `zoho_crm_list_records(resource, ...)`, `zoho_crm_search_records(resource, ...)`, and `zoho_crm_get_record(resource, record_id, ...)` for SAFE Zoho CRM reads across accounts, contacts, deals, leads, products, invoices, quotes, orders, and vendors. `zoho_crm_create_records(...)`, `zoho_crm_update_record(...)`, and `zoho_crm_delete_record(...)` are MODERATE.
- `freshworks_crm_list_records(resource, ...)`, `freshworks_crm_search_records(term, ...)`, and `freshworks_crm_get_record(resource, record_id)` for SAFE Freshworks CRM reads across accounts, contacts, deals, tasks, appointments, notes, and sales activities. `freshworks_crm_create_record(...)`, `freshworks_crm_update_record(...)`, and `freshworks_crm_delete_record(...)` are MODERATE.
- `salesmate_list_users()`, `salesmate_search_records(resource, ...)`, and `salesmate_get_record(resource, record_id)` for SAFE Salesmate reads across companies, contacts, deals, and activities. `salesmate_create_record(...)`, `salesmate_update_record(...)`, and `salesmate_delete_record(...)` are MODERATE.
- `pipedrive_list_records(resource, ...)`, `pipedrive_search_records(resource, term, ...)`, and `pipedrive_get_record(resource, record_id)` for SAFE read access across deals, persons/people, organizations, activities, leads, notes, and products where supported by Pipedrive.
- `pipedrive_create_record(resource, fields_json)`, `pipedrive_update_record(resource, record_id, fields_json)`, and `pipedrive_delete_record(resource, record_id)`. These are MODERATE because they change Pipedrive CRM data.
- `pipedrive_list_users(...)` for resolving owner/user IDs.

Credential providers and fallback env vars:
- Salesforce: provider `salesforce`, fields `access_token` plus `instance_url`; env fallbacks `SALESFORCE_ACCESS_TOKEN`, `SALESFORCE_INSTANCE_URL`, optional `SALESFORCE_BASE_URL`, and `SALESFORCE_API_VERSION`.
- Zoho CRM: provider `zoho_crm`, fields `access_token` and optional `api_domain` / `base_url`; env fallbacks `ZOHO_CRM_ACCESS_TOKEN`, `ZOHO_CRM_API_DOMAIN`, and `ZOHO_CRM_BASE_URL`.
- Freshworks CRM: provider `freshworks_crm`, fields `api_key` plus `domain`, or `base_url`; env fallbacks `FRESHWORKS_CRM_API_KEY`, `FRESHWORKS_CRM_DOMAIN`, and `FRESHWORKS_CRM_BASE_URL`.
- Salesmate: provider `salesmate`, fields `session_token` plus `link_name`; env fallbacks `SALESMATE_SESSION_TOKEN`, `SALESMATE_LINK_NAME`, and `SALESMATE_BASE_URL`.
- Pipedrive: provider `pipedrive`, fields `api_token`, `apiToken`, `token`, or `value` for API-token auth; or `access_token` / `bearer_token` for OAuth bearer auth. Env fallback supports `PIPEDRIVE_API_TOKEN` or `PIPEDRIVE_ACCESS_TOKEN`. Use `base_url` / `url` or `PIPEDRIVE_BASE_URL` for non-default API roots.

### Relationship CRM Service Tools

This batch includes:
- `copper_list_records(resource, ...)`, `copper_get_record(resource, record_id)`, `copper_create_record(resource, fields_json)`, `copper_update_record(resource, record_id, fields_json)`, and `copper_delete_record(resource, record_id)` for Copper companies, people, leads, opportunities, projects, tasks, users, and customer sources. Reads are SAFE; create/update/delete operations are MODERATE.
- `agilecrm_list_records(resource, ...)`, `agilecrm_get_record(resource, record_id)`, `agilecrm_create_record(resource, fields_json)`, `agilecrm_update_record(resource, record_id, fields_json)`, and `agilecrm_delete_record(resource, record_id)` for Agile CRM contacts, companies, and deals. Reads are SAFE; create/update/delete operations are MODERATE.
- `monica_list_records(resource, ...)`, `monica_get_record(resource, record_id)`, `monica_create_record(resource, fields_json)`, `monica_update_record(resource, record_id, fields_json)`, and `monica_delete_record(resource, record_id)` for Monica CRM contacts, activities, calls, notes, reminders, tags, tasks, and related records. Reads are SAFE; create/update/delete operations are MODERATE.
- `affinity_list_records(resource, ...)`, `affinity_get_record(resource, record_id)`, `affinity_create_person(...)`, `affinity_create_organization(...)`, `affinity_update_record(resource, record_id, fields_json)`, `affinity_delete_record(resource, record_id)`, `affinity_list_entries(list_id, ...)`, `affinity_create_list_entry(...)`, and `affinity_delete_list_entry(list_id, list_entry_id)` for Affinity people, organizations, lists, and list entries. Reads are SAFE; create/update/delete operations are MODERATE.
- `keap_list_records(resource, ...)`, `keap_get_record(resource, record_id)`, `keap_create_record(resource, fields_json)`, `keap_update_note(note_id, fields_json)`, `keap_delete_record(resource, record_id)`, `keap_list_contact_tags(contact_id)`, `keap_apply_tags(contact_id, tag_ids_csv)`, `keap_remove_tags(contact_id, tag_ids_csv)`, and `keap_send_email(...)` for Keap CRM, note, tag, ecommerce, email, and file records. Reads are SAFE; create/update/delete/tag/send operations are MODERATE.

Credential providers and fallback env vars:
- Copper: provider `copper`, fields `api_key` and `email`, optional `base_url`; env fallbacks `COPPER_API_KEY`, `COPPER_EMAIL`, and `COPPER_BASE_URL`.
- Agile CRM: provider `agilecrm`, fields `email`, `api_key`, and `subdomain`, optional `base_url`; env fallbacks `AGILECRM_EMAIL`, `AGILECRM_API_KEY`, `AGILECRM_SUBDOMAIN`, and `AGILECRM_BASE_URL`.
- Monica CRM: provider `monica`, fields `api_token`, `access_token`, or `value`, optional `base_url`; env fallbacks `MONICA_ACCESS_TOKEN` and `MONICA_BASE_URL`.
- Affinity: provider `affinity`, fields `api_key`, `token`, or `value`, optional `base_url`; env fallbacks `AFFINITY_API_KEY` and `AFFINITY_BASE_URL`.
- Keap: provider `keap`, fields `access_token`, `bearer_token`, `token`, or `value`, optional `base_url`; env fallbacks `KEAP_ACCESS_TOKEN` and `KEAP_BASE_URL`.

### Messaging Delivery Service Tools

This batch includes:
- `twilio_send_message(...)`, `twilio_list_messages(...)`, `twilio_get_message(message_sid)`, and `twilio_make_call(...)`. Send/call operations are MODERATE because they contact external recipients and can consume telecom spend.
- `sendgrid_send_email(...)`, `sendgrid_list_contacts(...)`, `sendgrid_get_contact(contact_id)`, `sendgrid_upsert_contacts(...)`, and `sendgrid_list_lists(...)`. Send/upsert operations are MODERATE because they send email or change marketing-contact data.
- `mailgun_send_email(...)`, `mailgun_list_events(...)`, and `mailgun_get_domain()`. Email sending is MODERATE because it contacts external recipients and consumes sending quota.
- `plivo_send_message(...)`, `plivo_get_account()`, `vonage_send_sms(...)`, `vonage_get_balance()`, `seven_send_sms(...)`, and `seven_get_balance()`. Sends are MODERATE because they contact external recipients and can consume telecom spend; account/balance reads are SAFE.

Credential providers and fallback env vars:
- Twilio: provider `twilio`, fields `account_sid` / `accountSid` / `sid`, `auth_token` / `authToken` / `api_key_secret` / `apiKeySecret` / `token` / `value`, and optional `api_key_sid` / `apiKeySid`. Env fallback supports `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, and optional `TWILIO_API_KEY_SID`. Use `base_url` / `url` or `TWILIO_BASE_URL` for non-default API roots.
- SendGrid: provider `sendgrid`, fields `api_key`, `apiKey`, `token`, or `value`; env fallback `SENDGRID_API_KEY`. Use `base_url` / `url` or `SENDGRID_BASE_URL` for non-default API roots.
- Mailgun: provider `mailgun`, fields `api_key`, `apiKey`, `token`, or `value`, plus `domain` / `email_domain` / `emailDomain`; env fallback `MAILGUN_API_KEY` and `MAILGUN_DOMAIN`. Use `base_url` / `api_domain` / `url` or `MAILGUN_BASE_URL` for non-default API roots.
- Brevo: provider `brevo`, fields `api_key`, `apiKey`, `token`, or `value`; env fallback `BREVO_API_KEY`. Use `base_url` / `url` or `BREVO_BASE_URL` for non-default API roots.
- Mailjet: provider `mailjet`, fields `api_key` plus `secret_key` for email API auth, and `sms_token` / `token` for SMS auth. Env fallback supports `MAILJET_API_KEY`, `MAILJET_SECRET_KEY`, and `MAILJET_SMS_TOKEN`. Use `base_url` / `url` or `MAILJET_BASE_URL` for regional API roots.
- Mandrill: provider `mandrill`, fields `api_key`, `key`, `token`, or `value`; env fallback `MANDRILL_API_KEY`. Use `base_url` / `url` or `MANDRILL_BASE_URL` for non-default API roots.
- MessageBird: provider `messagebird`, fields `access_key`, `accessKey`, `api_key`, `token`, or `value`; env fallback `MESSAGEBIRD_ACCESS_KEY`. Use `base_url` / `url` or `MESSAGEBIRD_BASE_URL` for non-default API roots.
- Mocean: provider `mocean`, fields `api_key` / `mocean-api-key` plus `api_secret` / `mocean-api-secret`; env fallback `MOCEAN_API_KEY` and `MOCEAN_API_SECRET`. Use `base_url` / `url` or `MOCEAN_BASE_URL` for non-default API roots.
- MSG91: provider `msg91`, fields `auth_key`, `authkey`, `api_key`, `token`, or `value`; env fallback `MSG91_AUTH_KEY`. Use `base_url` / `url` or `MSG91_BASE_URL` for non-default API roots.
- Plivo: provider `plivo`, fields `auth_id` plus `auth_token`; env fallback `PLIVO_AUTH_ID` and `PLIVO_AUTH_TOKEN`. Use `base_url` / `url` or `PLIVO_BASE_URL` for non-default API roots.
- Vonage: provider `vonage`, fields `api_key` plus `api_secret`; env fallback `VONAGE_API_KEY` and `VONAGE_API_SECRET`. Use `base_url` / `url` or `VONAGE_BASE_URL` for non-default API roots.
- seven.io: provider `seven`, fields `api_key`, `token`, or `value`; env fallback `SEVEN_API_KEY`. Use `base_url` / `url` or `SEVEN_BASE_URL` for non-default API roots.

### Commerce Billing Service Tools

This batch includes:
- `stripe_list_records(resource, ...)`, `stripe_search_records(resource, query, ...)`, `stripe_get_record(resource, record_id)`, and `stripe_get_balance()` for SAFE read/search access across common Stripe billing records. `stripe_create_customer(...)` and `stripe_update_customer(...)` are MODERATE because they change customer data.
- `shopify_list_records(resource, ...)` and `shopify_get_record(resource, record_id)` for SAFE Shopify Admin REST reads across products, orders, and customers. `shopify_create_product(...)` and `shopify_update_product(...)` are MODERATE because they change storefront catalog data.
- `woocommerce_list_records(resource, ...)` and `woocommerce_get_record(resource, record_id)` for SAFE WooCommerce reads across products, orders, and customers. `woocommerce_create_record(...)` and `woocommerce_update_record(...)` are MODERATE because they change store data.
- `chargebee_list_records(resource, ...)` and `chargebee_get_record(resource, record_id)` for SAFE Chargebee reads across customers, subscriptions, invoices, transactions, items, item prices, and plans. `chargebee_create_customer(...)` and `chargebee_update_customer(...)` are MODERATE because they change billing customer data.
- `paddle_list_products(...)`, `paddle_list_plans(...)`, `paddle_list_subscription_users(...)`, `paddle_list_payments(...)`, `paddle_get_order(...)`, and `paddle_list_coupons(...)` for SAFE Paddle vendor reads. `paddle_create_coupon(...)`, `paddle_update_coupon(...)`, and `paddle_reschedule_payment(...)` are MODERATE because they change coupons or payment schedules.
- `profitwell_get_settings()` and `profitwell_get_metrics(...)` for SAFE ProfitWell account and metrics reads.
- `tapfiliate_list_affiliates(...)`, `tapfiliate_get_affiliate(...)`, `tapfiliate_list_program_affiliates(...)`, and `tapfiliate_get_program_affiliate(...)` for SAFE Tapfiliate affiliate reads. Create/delete/metadata/program-approval tools are MODERATE because they change affiliate or program state.
- `magento_list_records(resource, ...)` and `magento_get_record(resource, record_id)` for SAFE Magento customer, order, and product reads. Customer/product create/update/delete, invoice creation, order cancellation, and shipment creation are MODERATE because they change store or order state.
- `unleashed_list_sales_orders(...)`, `unleashed_list_stock_on_hand(...)`, and `unleashed_get_stock_on_hand(product_id)` for SAFE Unleashed order and inventory reads.
- `quickbooks_query(...)`, `quickbooks_list_records(...)`, and `quickbooks_get_record(...)` for SAFE QuickBooks Online accounting reads. Customer and invoice create/update tools are MODERATE because they change accounting records.
- `xero_list_tenants()`, `xero_list_records(...)`, and `xero_get_record(...)` for SAFE Xero accounting reads. Contact and invoice create/update tools are MODERATE because they change accounting records.

Credential providers and fallback env vars:
- Stripe: provider `stripe`, fields `secret_key`, `secretKey`, `api_key`, `apiKey`, `token`, or `value`; env fallback `STRIPE_SECRET_KEY`. Use `base_url` / `url` or `STRIPE_BASE_URL` for non-default API roots.
- Shopify: provider `shopify`, fields `shop_subdomain` / `shopSubdomain` / `shop` / `domain` plus `access_token` / `accessToken` / `token` / `value` for modern Admin API token auth. Legacy basic auth can use `api_key` / `apiKey` plus `password`. Env fallback supports `SHOPIFY_SHOP`, `SHOPIFY_ACCESS_TOKEN`, optional `SHOPIFY_API_VERSION`, legacy `SHOPIFY_API_KEY` and `SHOPIFY_PASSWORD`, and `SHOPIFY_BASE_URL` for a full Admin REST root.
- WooCommerce: provider `woocommerce`, fields `url` / `site_url` / `base_url`, `consumer_key` / `consumerKey`, and `consumer_secret` / `consumerSecret`. Env fallback supports `WOOCOMMERCE_URL`, `WOOCOMMERCE_BASE_URL`, `WOOCOMMERCE_CONSUMER_KEY`, and `WOOCOMMERCE_CONSUMER_SECRET`.
- Chargebee: provider `chargebee`, fields `site` / `account_name` / `accountName` / `subdomain` plus `api_key` / `apiKey` / `token` / `value`; env fallback `CHARGEBEE_SITE` and `CHARGEBEE_API_KEY`. Use `base_url` / `url` or `CHARGEBEE_BASE_URL` for non-default API roots.
- Paddle: provider `paddle`, fields `vendor_id` / `vendorId` plus `vendor_auth_code` / `vendorAuthCode`; env fallback `PADDLE_VENDOR_ID` and `PADDLE_VENDOR_AUTH_CODE`. Use `sandbox` / `use_sandbox`, `PADDLE_SANDBOX`, `base_url`, or `PADDLE_BASE_URL` for sandbox or non-default vendor API roots.
- ProfitWell: provider `profitwell`, fields `access_token`, `api_token`, `token`, or `value`; env fallback `PROFITWELL_API_TOKEN`. Use `base_url` / `url` or `PROFITWELL_BASE_URL` for non-default API roots.
- Tapfiliate: provider `tapfiliate`, fields `api_key`, `token`, or `value`; env fallback `TAPFILIATE_API_KEY`. Use `base_url` / `url` or `TAPFILIATE_BASE_URL` for non-default API roots.
- Magento: provider `magento`, fields `host` / `base_url` plus `access_token`; env fallback `MAGENTO_HOST` or `MAGENTO_BASE_URL` plus `MAGENTO_ACCESS_TOKEN`.
- Unleashed: provider `unleashed`, fields `api_id` plus `api_key`; env fallback `UNLEASHED_API_ID` and `UNLEASHED_API_KEY`. Use `base_url` / `url` or `UNLEASHED_BASE_URL` for non-default API roots.
- QuickBooks Online: provider `quickbooks`, fields `access_token`, `realm_id` / `company_id`, optional `environment`, and optional `base_url`; env fallback supports `QUICKBOOKS_ACCESS_TOKEN`, `QUICKBOOKS_REALM_ID`, `QUICKBOOKS_ENVIRONMENT`, and `QUICKBOOKS_BASE_URL`.
- Xero: provider `xero`, fields `access_token`, `tenant_id` / `organization_id`, optional `base_url`, and optional `connections_url`; env fallback supports `XERO_ACCESS_TOKEN`, `XERO_TENANT_ID`, `XERO_BASE_URL`, and `XERO_CONNECTIONS_URL`.

### Notification Service Tools

This batch includes:
- `pushbullet_send_push(...)`, `pushbullet_list_pushes(...)`, `pushbullet_update_push(...)`, and `pushbullet_delete_push(push_id)` for Pushbullet note/link pushes and push history. Listing is SAFE; send/update/delete are MODERATE because they notify users or change push history.
- `pushcut_send_notification(notification_name, ...)` for Pushcut smart notifications. Sending is MODERATE because it notifies devices and can trigger linked actions.
- `gotify_send_message(...)`, `gotify_list_messages(...)`, and `gotify_delete_message(message_id)`. Listing is SAFE; send/delete are MODERATE because they notify clients or change message history.
- `pushover_send_message(...)` for Pushover notifications, including emergency-priority retry/expire fields. Sending is MODERATE because it contacts devices and can consume app quota.
- `signl4_send_alert(...)` and `signl4_resolve_alert(external_id, ...)` for SIGNL4 alert events. Both are MODERATE because they notify on-call teams or change alert state.

Credential providers and fallback env vars:
- Pushbullet: provider `pushbullet`, fields `access_token`, `accessToken`, `api_key`, `apiKey`, `token`, or `value`; env fallback `PUSHBULLET_ACCESS_TOKEN`. Use `base_url` / `url` or `PUSHBULLET_BASE_URL` for non-default API roots.
- Pushcut: provider `pushcut`, fields `api_key`, `apiKey`, `token`, or `value`; env fallback `PUSHCUT_API_KEY`. Use `base_url` / `url` or `PUSHCUT_BASE_URL` for non-default API roots.
- Gotify: provider `gotify`, fields `base_url` / `url`, `app_token` / `appApiToken` for sending, and `client_token` / `clientApiToken` for list/delete operations. Env fallback supports `GOTIFY_BASE_URL`, `GOTIFY_APP_TOKEN`, and `GOTIFY_CLIENT_TOKEN`.
- Pushover: provider `pushover`, fields `api_token` / `api_key` / `apiKey` / `token` plus `user_key` / `userKey` / `user`; env fallback `PUSHOVER_API_TOKEN` and `PUSHOVER_USER_KEY`. Use `base_url` / `url` or `PUSHOVER_BASE_URL` for non-default API roots.
- SIGNL4: provider `signl4`, fields `team_secret` / `teamSecret` / `secret` or `webhook_url`; env fallback `SIGNL4_TEAM_SECRET` or `SIGNL4_WEBHOOK_URL`. Use `base_url` / `url` or `SIGNL4_BASE_URL` for non-default webhook roots.

### Content Management Service Tools

This batch includes:
- `wordpress_list_records(resource, ...)`, `wordpress_get_record(resource, record_id)`, `wordpress_create_record(resource, ...)`, `wordpress_update_record(resource, record_id, ...)`, and `wordpress_delete_record(resource, record_id)`. Reads are SAFE; create/update/delete are MODERATE because they change site content or users.
- `strapi_list_entries(collection, ...)`, `strapi_get_entry(collection, entry_id)`, `strapi_create_entry(collection, data)`, `strapi_update_entry(collection, entry_id, data)`, and `strapi_delete_entry(collection, entry_id)`. Reads are SAFE; mutations are MODERATE because they change CMS records.
- `contentful_list_records(resource, ...)` and `contentful_get_record(resource, record_id, ...)` for Contentful Delivery/Preview API reads. Both are SAFE.
- `ghost_list_posts(...)`, `ghost_get_post(...)`, `ghost_create_post(...)`, `ghost_update_post(post_id, ...)`, and `ghost_delete_post(post_id)`. Reads use the Content API and are SAFE; Admin API mutations are MODERATE.
- `storyblok_list_stories(...)`, `storyblok_get_story(...)`, `storyblok_publish_story(story_id)`, `storyblok_unpublish_story(story_id)`, and `storyblok_delete_story(story_id)`. Reads are SAFE; publish/unpublish/delete are MODERATE because they change public content state or remove content.
- `webflow_list_sites()`, `webflow_list_site_collections(site_id)`, `webflow_get_collection(collection_id)`, `webflow_list_collection_items(collection_id, ...)`, `webflow_get_collection_item(collection_id, item_id)`, `webflow_create_collection_item(collection_id, field_data_json, live?)`, `webflow_update_collection_item(collection_id, item_id, field_data_json, live?)`, and `webflow_delete_collection_item(collection_id, item_id)`. Reads are SAFE; create/update/delete are MODERATE because they change CMS content.

Credential providers and fallback env vars:
- WordPress: provider `wordpress`, fields `url` / `site_url` / `base_url`, `username`, and `password` / `application_password`; env fallback `WORDPRESS_URL`, `WORDPRESS_USERNAME`, and `WORDPRESS_PASSWORD`.
- Strapi: provider `strapi`, fields `url` / `base_url`, `api_token` / `jwt` / `token`, or `email` plus `password` for local auth. Env fallback supports `STRAPI_URL`, `STRAPI_API_TOKEN`, `STRAPI_EMAIL`, `STRAPI_PASSWORD`, and `STRAPI_API_VERSION`.
- Contentful: provider `contentful`, fields `space_id` / `spaceId`, delivery token (`access_token`, `delivery_token`, or Contentful-style names), and optional preview token. Env fallback supports `CONTENTFUL_SPACE_ID`, `CONTENTFUL_DELIVERY_TOKEN`, `CONTENTFUL_PREVIEW_TOKEN`, `CONTENTFUL_BASE_URL`, and `CONTENTFUL_PREVIEW_BASE_URL`.
- Ghost: provider `ghost`, fields `url`, `content_api_key`, and `admin_api_key` (`key_id:hex_secret`). Env fallback supports `GHOST_URL`, `GHOST_CONTENT_API_KEY`, `GHOST_ADMIN_API_KEY`, and `GHOST_API_VERSION`.
- Storyblok: provider `storyblok`, fields `content_token`, `management_token`, and `space_id` / `spaceId`; env fallback supports `STORYBLOK_CONTENT_TOKEN`, `STORYBLOK_MANAGEMENT_TOKEN`, `STORYBLOK_SPACE_ID`, `STORYBLOK_CONTENT_BASE_URL`, and `STORYBLOK_MANAGEMENT_BASE_URL`.
- Webflow: provider `webflow`, fields `access_token` / `accessToken` / `token` / `value`; env fallback `WEBFLOW_ACCESS_TOKEN`. Use `base_url` / `url` or `WEBFLOW_BASE_URL` for non-default API roots.

### Operations Monitoring Service Tools

This batch includes:
- `netlify_list_sites(...)`, `netlify_get_site(site_id)`, `netlify_list_deploys(site_id, ...)`, `netlify_get_deploy(site_id, deploy_id)`, `netlify_cancel_deploy(deploy_id)`, and `netlify_delete_site(site_id)`. Reads are SAFE; cancel/delete operations are MODERATE because they alter deploy or site state.
- `uptimerobot_get_account()`, `uptimerobot_list_monitors(...)`, `uptimerobot_get_monitor(monitor_id, ...)`, `uptimerobot_create_monitor(...)`, `uptimerobot_update_monitor(monitor_id, ...)`, `uptimerobot_delete_monitor(monitor_id)`, and `uptimerobot_reset_monitor(monitor_id)`. Reads are SAFE; create/update/delete/reset are MODERATE because they alter monitoring state.
- `pagerduty_list_incidents(...)`, `pagerduty_get_incident(incident_id)`, `pagerduty_create_incident(...)`, `pagerduty_update_incident(incident_id, ...)`, `pagerduty_add_incident_note(incident_id, content, ...)`, `pagerduty_list_services(...)`, and `pagerduty_get_user(user_id)`. Reads are SAFE; incident writes and notes are MODERATE because they change incident workflows.
- `sentry_list_organizations(...)`, `sentry_list_projects(...)`, `sentry_list_project_issues(...)`, `sentry_get_issue(issue_id)`, `sentry_update_issue(organization_slug, issue_id, ...)`, `sentry_list_project_events(...)`, and `sentry_get_event(...)`. Reads are SAFE; issue updates are MODERATE.
- `cloudflare_list_zones(...)`, `cloudflare_list_dns_records(zone_id, ...)`, `cloudflare_create_dns_record(...)`, `cloudflare_update_dns_record(...)`, `cloudflare_delete_dns_record(...)`, `cloudflare_list_origin_certificates(zone_id, ...)`, `cloudflare_get_origin_certificate(...)`, `cloudflare_upload_origin_certificate(...)`, and `cloudflare_delete_origin_certificate(...)`. Reads are SAFE; DNS/certificate writes are MODERATE.
- `grafana_search_dashboards(...)`, `grafana_get_dashboard(dashboard_uid)`, `grafana_create_dashboard(...)`, `grafana_delete_dashboard(dashboard_uid)`, and `grafana_list_teams(...)`. Reads are SAFE; create/delete operations are MODERATE because they change dashboards.
- `metabase_list_questions(...)`, `metabase_get_question(question_id)`, `metabase_query_question(question_id, ...)`, `metabase_list_dashboards(...)`, and `metabase_get_dashboard(dashboard_id)`. These are SAFE analytics reads; question execution may consume database resources.
- `elasticsearch_list_indices(...)`, `elasticsearch_search(index, ...)`, `elasticsearch_get_document(index, document_id)`, `elasticsearch_index_document(...)`, and `elasticsearch_delete_document(...)`. Reads/searches are SAFE; index/delete operations are MODERATE because they change documents.
- `splunk_list_saved_searches(...)`, `splunk_create_search_job(...)`, `splunk_get_search_job(search_id)`, and `splunk_get_search_results(search_id, ...)`. Listing/job reads are SAFE; search-job creation is MODERATE because it runs backend work and can consume Splunk capacity.
- `rundeck_get_job_metadata(job_id, ...)` and `rundeck_execute_job(job_id, ...)`. Job metadata reads are SAFE; job execution is MODERATE because it starts Rundeck automation.

Credential providers and fallback env vars:
- Netlify: provider `netlify`, fields `access_token` / `api_key` / `token` / `value`; env fallback `NETLIFY_ACCESS_TOKEN`. Use `base_url` / `url` or `NETLIFY_BASE_URL` for non-default API roots.
- UptimeRobot: provider `uptimerobot`, fields `api_key`, `apiKey`, `token`, or `value`; env fallback `UPTIMEROBOT_API_KEY`. Use `base_url` / `url` or `UPTIMEROBOT_BASE_URL` for non-default API roots.
- PagerDuty: provider `pagerduty`, fields `api_token` / `api_key` / `token` / `value` for REST API-token auth, or `access_token` for OAuth bearer auth. Env fallback supports `PAGERDUTY_API_TOKEN`, optional `PAGERDUTY_FROM_EMAIL`, and `PAGERDUTY_BASE_URL`.
- Sentry: provider `sentry`, fields `auth_token` / `access_token` / `api_key` / `token` / `value`; env fallback `SENTRY_AUTH_TOKEN`. Use `base_url` / `url` or `SENTRY_BASE_URL` for self-hosted Sentry.
- Cloudflare: provider `cloudflare`, fields `api_token` / `access_token` / `token` / `value`; env fallback `CLOUDFLARE_API_TOKEN`. Use `base_url` / `url` or `CLOUDFLARE_BASE_URL` for non-default API roots.
- Grafana: provider `grafana`, fields `api_key`, `apiKey`, `access_token`, `token`, or `value`, plus `base_url` / `url`; env fallback `GRAFANA_API_TOKEN` and `GRAFANA_BASE_URL`.
- Metabase: provider `metabase`, fields `base_url` / `url`, plus `session_token`, `api_key`, or `username` plus `password`; env fallback supports `METABASE_BASE_URL`, `METABASE_SESSION_TOKEN`, `METABASE_API_KEY`, `METABASE_USERNAME`, and `METABASE_PASSWORD`.
- Elasticsearch: provider `elasticsearch`, `elastic`, or `elastic_cloud`, fields `base_url` / `url`, `api_key`, `bearer_token`, or `username` plus `password`; env fallback supports `ELASTICSEARCH_BASE_URL`, `ELASTICSEARCH_API_KEY`, `ELASTICSEARCH_BEARER_TOKEN`, `ELASTICSEARCH_USERNAME`, `ELASTICSEARCH_PASSWORD`, and `ELASTICSEARCH_IGNORE_SSL_ISSUES`.
- Splunk: provider `splunk`, fields `auth_token`, `access_token`, `token`, or `value`, plus `base_url` / `url` and optional `allow_unauthorized_certs`; env fallback supports `SPLUNK_BASE_URL`, `SPLUNK_AUTH_TOKEN`, and `SPLUNK_ALLOW_UNAUTHORIZED_CERTS`.
- Rundeck: provider `rundeck`, fields `token`, `api_token`, `access_token`, or `value`, plus `base_url` / `url`; env fallback supports `RUNDECK_BASE_URL` and `RUNDECK_TOKEN`.

### Enrichment Security Service Tools

This batch includes:
- `urlscan_search_scans(query, ...)`, `urlscan_get_result(scan_id)`, and `urlscan_submit_scan(url, ...)`. Searches and result reads are SAFE; scan submission is MODERATE because it sends a URL to an external scanner and may make scan artifacts discoverable depending on visibility.
- `hunter_domain_search(domain, ...)`, `hunter_email_finder(domain, first_name, last_name)`, and `hunter_email_verifier(email)` for Hunter email discovery and deliverability data. These are SAFE read/enrichment calls.
- `mailcheck_check_email(email)` for Mailcheck email validation. This is SAFE.
- `peekalink_preview_url(url)` and `peekalink_check_availability(url)` for Peekalink link metadata. These are SAFE.
- `jina_reader_fetch_url(url, ...)`, `jina_search_web(query, ...)`, and `jina_deep_research(query, ...)` for Jina Reader/Search/DeepSearch. Reader and Search are SAFE extraction/search calls; DeepSearch is MODERATE because it can perform broader external research and consume hosted AI quota.
- `misp_search_attributes(...)`, `misp_search_events(...)`, `misp_get_event(event_id)`, `misp_create_event(...)`, `misp_list_tags(...)`, `misp_add_event_tag(...)`, and `misp_remove_event_tag(...)` for MISP threat-intelligence event and tag workflows. Search/list/get operations are SAFE; create/tag mutations are MODERATE.
- `thehive_list_cases(...)`, `thehive_get_case(case_id)`, `thehive_create_case(...)`, `thehive_list_alerts(...)`, `thehive_get_alert(alert_id)`, and `thehive_create_alert(...)` for TheHive case and alert workflows. Reads are SAFE; create operations are MODERATE.
- `securityscorecard_get_company_scorecard(...)`, `securityscorecard_list_company_factors(...)`, `securityscorecard_get_company_history(...)`, `securityscorecard_list_portfolios(...)`, `securityscorecard_add_portfolio_company(...)`, and `securityscorecard_remove_portfolio_company(...)`. Scorecard reads are SAFE; portfolio membership changes are MODERATE.
- `okta_list_users(...)`, `okta_get_user(user_id)`, `okta_create_user(...)`, `okta_update_user(...)`, and `okta_delete_user(...)` for Okta user administration. List/get operations are SAFE; create/update/delete operations are MODERATE because they change identity records.
- `elastic_security_list_cases(...)`, `elastic_security_get_case(case_id)`, `elastic_security_list_case_tags()`, `elastic_security_create_case(...)`, and `elastic_security_add_case_comment(...)` for Elastic Security/Kibana cases. Reads are SAFE; create/comment actions are MODERATE.

Credential providers and fallback env vars:
- urlscan.io: provider `urlscan`, fields `api_key`, `apiKey`, `access_token`, `token`, or `value`; env fallback `URLSCAN_API_KEY`. Use `base_url` / `url` or `URLSCAN_BASE_URL` for non-default API roots.
- Hunter: provider `hunter`, fields `api_key`, `apiKey`, `token`, or `value`; env fallback `HUNTER_API_KEY`. Use `base_url` / `url` or `HUNTER_BASE_URL` for non-default API roots.
- Mailcheck: provider `mailcheck`, fields `api_key`, `apiKey`, `token`, or `value`; env fallback `MAILCHECK_API_KEY`. Use `base_url` / `url` or `MAILCHECK_BASE_URL` for non-default API roots.
- Peekalink: provider `peekalink`, fields `api_key`, `apiKey`, `token`, or `value`; env fallback `PEEKALINK_API_KEY`. Use `base_url` / `url` or `PEEKALINK_BASE_URL` for non-default API roots.
- Jina AI: provider `jina`, fields `api_key`, `apiKey`, `access_token`, `token`, or `value`; env fallback `JINA_API_KEY`. Reader/Search can run without a key where Jina allows anonymous usage; DeepSearch requires a saved credential or env key. Base URL overrides are `JINA_READER_BASE_URL`, `JINA_SEARCH_BASE_URL`, and `JINA_DEEPSEARCH_BASE_URL`.
- MISP: provider `misp`, fields `api_key`, `apiKey`, `auth_key`, `authKey`, `token`, or `value`, plus `base_url` / `url`; env fallback supports `MISP_BASE_URL`, `MISP_API_KEY`, and `MISP_ALLOW_UNAUTHORIZED_CERTS`.
- TheHive: provider `thehive`, fields `api_key`, `ApiKey`, `apiKey`, `access_token`, `token`, or `value`, plus `base_url` / `url` and optional `api_version`; env fallback supports `THEHIVE_BASE_URL`, `THEHIVE_API_KEY`, `THEHIVE_API_VERSION`, and `THEHIVE_ALLOW_UNAUTHORIZED_CERTS`.
- SecurityScorecard: provider `securityscorecard`, fields `api_key`, `apiKey`, `access_token`, `token`, or `value`; env fallback supports `SECURITYSCORECARD_API_KEY` and `SECURITYSCORECARD_BASE_URL`.
- Okta: provider `okta`, fields `access_token`, `accessToken`, `api_token`, `ssws_token`, `token`, or `value`, plus `base_url` / `org_url` / `url` or `domain`; env fallback supports `OKTA_ACCESS_TOKEN`, `OKTA_BASE_URL`, and `OKTA_DOMAIN`.
- Elastic Security: provider `elastic_security`, fields `base_url` / `url`, `api_key`, or `username` plus `password`; env fallback supports `ELASTIC_SECURITY_BASE_URL`, `ELASTIC_SECURITY_API_KEY`, `ELASTIC_SECURITY_USERNAME`, and `ELASTIC_SECURITY_PASSWORD`.

### Lead Enrichment Service Tools

This batch includes:
- `clearbit_enrich_company(domain, ...)`, `clearbit_autocomplete_company(name)`, and `clearbit_enrich_person(email, ...)` for company and person enrichment. These are MODERATE because they send identity/company data to an external enrichment provider and consume quota.
- `uplead_enrich_company(domain?, company?)` and `uplead_enrich_person(email?, first_name?, last_name?, domain?)` for company and contact enrichment. These are MODERATE for the same reason.
- `dropcontact_submit_enrichment(...)` and `dropcontact_fetch_request(request_id)` for asynchronous contact enrichment.
- `humantic_create_profile(user_id)`, `humantic_get_profile(user_id, persona?)`, and `humantic_update_profile_text(user_id, text)` for contact-intelligence profile workflows.
- `lonescale_create_list(name, entity_type?)`, `lonescale_add_people_item(...)`, and `lonescale_add_company_item(...)` for prospecting list management.
- `uproc_get_profile()` and `uproc_process(processor, params_json, callback_url?)` for saved enrichment account inspection and explicit processor calls.

Credential providers and fallback env vars:
- Clearbit: provider `clearbit`, fields `api_key`, `apiKey`, `token`, or `value`; env fallback `CLEARBIT_API_KEY`. Base URL overrides are `CLEARBIT_COMPANY_BASE_URL`, `CLEARBIT_PERSON_BASE_URL`, and `CLEARBIT_AUTOCOMPLETE_BASE_URL`.
- Uplead: provider `uplead`, fields `api_key`, `apiKey`, `token`, or `value`; env fallback `UPLEAD_API_KEY`. Use `base_url` / `url` or `UPLEAD_BASE_URL` for non-default API roots.
- Dropcontact: provider `dropcontact`, fields `api_key`, `apiKey`, `token`, or `value`; env fallback `DROPCONTACT_API_KEY`. Use `base_url` / `url` or `DROPCONTACT_BASE_URL` for non-default API roots.
- Humantic AI: provider `humantic`, fields `api_key`, `apiKey`, `token`, or `value`; env fallback `HUMANTIC_API_KEY`. Use `base_url` / `url` or `HUMANTIC_BASE_URL` for non-default API roots.
- LoneScale: provider `lonescale`, fields `api_key`, `apiKey`, `token`, or `value`; env fallback `LONESCALE_API_KEY`. Use `base_url` / `url` or `LONESCALE_BASE_URL` for non-default API roots.
- uProc: provider `uproc`, fields `email` and `api_key` / `apiKey` / `token` / `value`; env fallbacks `UPROC_EMAIL` and `UPROC_API_KEY`. Use `base_url` / `url` or `UPROC_BASE_URL` for non-default API roots.

### Data Table Service Tools

This batch includes:
- `baserow_list_tables(...)`, `baserow_list_fields(table_id)`, `baserow_list_rows(table_id, ...)`, `baserow_get_row(table_id, row_id)`, `baserow_create_row(table_id, fields_json, ...)`, `baserow_update_row(table_id, row_id, fields_json, ...)`, and `baserow_delete_row(table_id, row_id)`. Reads are SAFE; create/update/delete are MODERATE because they change table data.
- `nocodb_list_bases(...)`, `nocodb_get_base(base_id, ...)`, `nocodb_list_records(base_id, table_id, ...)`, `nocodb_get_record(base_id, table_id, record_id)`, `nocodb_count_records(base_id, table_id, ...)`, `nocodb_create_record(base_id, table_id, fields_json)`, `nocodb_update_record(base_id, table_id, record_id, fields_json)`, and `nocodb_delete_record(base_id, table_id, record_id)`. Reads are SAFE; create/update/delete are MODERATE.
- `coda_list_docs(...)`, `coda_list_tables(doc_id, ...)`, `coda_list_table_rows(doc_id, table_id, ...)`, `coda_get_table_row(doc_id, table_id, row_id, ...)`, `coda_create_table_row(doc_id, table_id, cells_json, ...)`, `coda_update_table_row(doc_id, table_id, row_id, cells_json, ...)`, `coda_delete_table_row(doc_id, table_id, row_id)`, `coda_list_formulas(doc_id, ...)`, and `coda_list_controls(doc_id, ...)`. Reads are SAFE; row writes/deletes are MODERATE.
- `grist_list_orgs()`, `grist_list_workspaces(org_id)`, `grist_list_docs(workspace_id)`, `grist_list_tables(doc_id)`, `grist_list_columns(doc_id, table_id)`, `grist_list_records(doc_id, table_id, ...)`, `grist_create_record(doc_id, table_id, fields_json)`, `grist_update_record(doc_id, table_id, record_id, fields_json)`, and `grist_delete_records(doc_id, table_id, row_ids)`. Reads are SAFE; record writes/deletes are MODERATE.
- `adalo_list_records(collection_id, ...)`, `adalo_get_record(collection_id, row_id)`, `adalo_create_record(collection_id, fields_json)`, `adalo_update_record(collection_id, row_id, fields_json)`, and `adalo_delete_record(collection_id, row_id)`. Reads are SAFE; create/update/delete are MODERATE.
- `bubble_list_objects(type_name, ...)`, `bubble_get_object(type_name, object_id)`, `bubble_create_object(type_name, fields_json)`, `bubble_update_object(type_name, object_id, fields_json)`, and `bubble_delete_object(type_name, object_id)`. Reads are SAFE; create/update/delete are MODERATE.
- `cockpit_list_collections()`, `cockpit_list_collection_entries(collection, ...)`, `cockpit_save_collection_entry(collection, data_json, entry_id?)`, `cockpit_list_singletons()`, `cockpit_get_singleton(singleton)`, and `cockpit_submit_form(form, data_json)`. Reads are SAFE; collection saves and form submissions are MODERATE.
- `supabase_list_rows(table, ...)`, `supabase_insert_rows(table, rows_json, ...)`, `supabase_update_rows(table, fields_json, filters_query, ...)`, and `supabase_delete_rows(table, filters_query, ...)`. Reads are SAFE; insert/update/delete are MODERATE.
- `quickbase_list_fields(table_id)`, `quickbase_query_records(table_id, ...)`, `quickbase_upsert_records(table_id, records_json, ...)`, and `quickbase_delete_records(table_id, where)`. Reads are SAFE; upsert/delete are MODERATE.
- `seatable_get_metadata()`, `seatable_list_rows(table_name, ...)`, `seatable_get_row(table_name, row_id)`, `seatable_create_row(table_name, fields_json)`, `seatable_update_row(table_name, row_id, fields_json)`, and `seatable_delete_row(table_name, row_id)`. Reads are SAFE; create/update/delete are MODERATE.
- `stackby_list_rows(stack_id, table, ...)`, `stackby_get_row(stack_id, table, row_id)`, `stackby_create_rows(stack_id, table, records_json)`, and `stackby_delete_rows(stack_id, table, row_ids)`. Reads are SAFE; create/delete are MODERATE.
- `kobotoolbox_list_forms(...)`, `kobotoolbox_get_form(form_id)`, `kobotoolbox_redeploy_form(form_id)`, submission list/get/delete/validation helpers, REST hook list/get/log/retry helpers, and form media file list/get/delete/create helpers. Form/submission/hook/file reads are SAFE; redeploy, delete, validation update, retry, and file creation operations are MODERATE because they change form state or data.

Credential providers and fallback env vars:
- Baserow: provider `baserow`, fields `token`, `api_token`, `apiKey`, `api_key`, `database_token`, or `value`; env fallback `BASEROW_API_TOKEN`. Use `base_url` / `host` / `url` or `BASEROW_BASE_URL` for self-hosted Baserow.
- NocoDB: provider `nocodb`, fields `api_token`, `apiToken`, `token`, `access_token`, `api_key`, or `value`; env fallback `NOCODB_API_TOKEN`. Use `base_url` / `host` / `url` or `NOCODB_BASE_URL` for self-hosted NocoDB. `NOCODB_AUTH_HEADER` defaults to `xc-token`; set `xc-auth` when using a user token.
- Coda: provider `coda`, fields `access_token`, `api_token`, `api_key`, `token`, or `value`; env fallback `CODA_API_TOKEN`. Use `base_url` / `url` or `CODA_BASE_URL` for non-default API roots.
- Grist: provider `grist`, fields `api_key`, `apiKey`, `token`, or `value`; env fallback `GRIST_API_KEY`. Use `base_url` / `url` or `GRIST_BASE_URL` for paid-team or self-hosted API roots.
- Adalo: provider `adalo`, fields `api_key` / `apiKey` plus `app_id` / `appId`, optional `base_url`; env fallbacks `ADALO_API_KEY`, `ADALO_APP_ID`, and `ADALO_BASE_URL`.
- Bubble: provider `bubble`, fields `api_token` / `apiToken`, plus `app_name` / `appName` or `domain`, optional `environment` and `base_url`; env fallbacks `BUBBLE_API_TOKEN`, `BUBBLE_APP_NAME`, `BUBBLE_ENVIRONMENT`, `BUBBLE_DOMAIN`, and `BUBBLE_BASE_URL`.
- Cockpit: provider `cockpit`, fields `url` / `base_url` plus `access_token` / `accessToken`; env fallbacks `COCKPIT_BASE_URL` and `COCKPIT_ACCESS_TOKEN`.
- Supabase: provider `supabase`, fields `service_role`, `service_role_key`, `api_key`, `anon_key`, `token`, or `value`; env fallbacks `SUPABASE_SERVICE_ROLE_KEY` or `SUPABASE_API_KEY`. Save `base_url` / `host` / `url` / `project_url` or set `SUPABASE_URL`; `SUPABASE_BASE_URL` can point directly at a REST API root.
- Quickbase: provider `quickbase`, fields `user_token`, `api_key`, `token`, or `value`, plus `hostname`; env fallbacks `QUICKBASE_USER_TOKEN` and `QUICKBASE_HOSTNAME`. Use `base_url` / `url` or `QUICKBASE_BASE_URL` for non-default API roots.
- SeaTable: provider `seatable`, fields `api_token`, `token`, or `value`; env fallback `SEATABLE_API_TOKEN`. Use `base_url` / `domain` / `url` or `SEATABLE_BASE_URL` for self-hosted SeaTable.
- Stackby: provider `stackby`, fields `api_key`, `apiKey`, `api_token`, `token`, or `value`; env fallback `STACKBY_API_KEY`. Use `base_url` / `host` / `url` or `STACKBY_BASE_URL` for non-default API roots.
- KoBoToolbox: provider `kobotoolbox`, fields `api_token`, `apiToken`, `token`, or `value`; env fallback `KOBOTOOLBOX_API_TOKEN`. Use `base_url` / `host` / `url` or `KOBOTOOLBOX_BASE_URL` for self-hosted or regional KoBoToolbox hosts.

### Chat Platform Service Tools

This batch includes:
- `telegram_get_me()`, `telegram_get_chat(chat_id)`, `telegram_send_message(chat_id, text, ...)`, and `telegram_delete_message(chat_id, message_id)`. Reads are SAFE; send/delete are MODERATE.
- `whatsapp_list_phone_numbers(...)`, `whatsapp_send_text_message(...)`, `whatsapp_send_template_message(...)`, `whatsapp_get_media_url(media_id)`, and `whatsapp_delete_media(media_id)`. Phone/media reads are SAFE; sends and deletes are MODERATE.
- `discord_list_guild_channels(guild_id)`, `discord_get_channel(channel_id)`, `discord_get_channel_messages(channel_id, ...)`, `discord_send_channel_message(channel_id, content, ...)`, and `discord_delete_message(channel_id, message_id)`. Reads are SAFE; send/delete are MODERATE.

Credential providers and fallback env vars:
- Telegram: provider `telegram`, fields `bot_token`, `api_key`, `token`, or `value`; env fallback reuses `TELEGRAM_BOT_TOKEN`. Optional base override `TELEGRAM_API_BASE_URL`.
- WhatsApp Business Cloud: provider `whatsapp`, fields `access_token`, `business_account_id`, and `phone_number_id`; env fallbacks `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_BUSINESS_ACCOUNT_ID`, `WHATSAPP_PHONE_NUMBER_ID`, and `WHATSAPP_BASE_URL`.
- Discord: provider `discord`, fields `bot_token`, `botToken`, `token`, or `value`; env fallback reuses `DISCORD_BOT_TOKEN`. Optional base override `DISCORD_BASE_URL`.

### Microsoft Graph Service Tools

This batch includes:
- `microsoft_todo_list_task_lists()`, `microsoft_todo_list_tasks(list_id, ...)`, `microsoft_todo_create_task(list_id, title, ...)`, and `microsoft_todo_update_task(list_id, task_id, fields_json)` for Microsoft To Do. Listing is SAFE; create/update operations are MODERATE because they change task state.
- `microsoft_onedrive_list_children(...)`, `microsoft_onedrive_get_item(...)`, `microsoft_onedrive_search(query, ...)`, and `microsoft_onedrive_upload_text_file(path, content, ...)` for OneDrive files. Metadata/search reads are SAFE; upload is MODERATE because it writes files.
- `microsoft_teams_list_joined_teams(...)`, `microsoft_teams_list_channels(team_id, ...)`, `microsoft_teams_list_channel_messages(team_id, channel_id, ...)`, and `microsoft_teams_send_channel_message(team_id, channel_id, content, ...)` for Teams channel workflows. Listing reads are SAFE; sending is MODERATE because it posts a message.
- `microsoft_sharepoint_search_sites(...)`, `microsoft_sharepoint_get_site(...)`, `microsoft_sharepoint_list_lists(site_id, ...)`, `microsoft_sharepoint_list_items(...)`, `microsoft_sharepoint_get_item(...)`, `microsoft_sharepoint_create_item(...)`, `microsoft_sharepoint_update_item_fields(...)`, and `microsoft_sharepoint_delete_item(...)` for SharePoint sites and lists. Reads are SAFE; create/update/delete are MODERATE.
- `microsoft_excel_list_worksheets(...)`, `microsoft_excel_get_used_range(...)`, `microsoft_excel_read_range(...)`, `microsoft_excel_update_range(...)`, `microsoft_excel_list_tables(...)`, and `microsoft_excel_add_table_row(...)` for Excel workbooks stored in OneDrive or SharePoint. Worksheet/table/range reads are SAFE; range and table-row writes are MODERATE.

Credential providers and fallback env vars:
- Microsoft Graph: provider `microsoft_graph`, fields `access_token`, `accessToken`, `token`, `bearer_token`, or `value`; env fallback `MICROSOFT_GRAPH_ACCESS_TOKEN`. Use `base_url` / `baseUrl` / `url` or `MICROSOFT_GRAPH_BASE_URL` for non-default Graph API roots.

### Security Log Tools (10)

Read-only investigation tools for the security log bot's analyst thread
(`tools/security_logs.py`), all SAFE, catalog-only (never seeded). Nine read
Microsoft Graph APP-ONLY through `core/security_graph.py` with the
`microsoft_security` vault credential (tenant, client id, and a client secret
or certificate; see `credentials.md`), unrelated to the delegated Outlook
login; the tenth reads the bot's local spool. Each Graph tool reads the
credential as `native_tool:<its own name>`, so a scoped record lists the
tools it serves.

- `security_signins(user, ip, app, hours, since, until, failures_only, signin_types, include_non_interactive, auth_method, limit)`:
  Entra sign-ins from the beta endpoint (user or service principal, device,
  IP, app, country, result and `error_code`, `signin_type`, one `device=`
  key with the managed/compliant words, risk on P2, `auth=` with the
  requirement and the methods that succeeded). Interactive only unless
  `signin_types` names more (`interactive`, `non_interactive`,
  `service_principal`, `managed_identity`; `include_non_interactive` is the
  older alias), and the header says which kinds were read and warns when
  the window ends inside the 15-minute publish lag. `app` is a display name
  or app id GUID; an IPv6 `ip` is compressed before the filter; `auth_method`
  matches after fetching. Needs `AuditLog.Read.All` and Entra ID P1.
- `security_directory_audits(actor, target, activity, hours, since, until, detail, limit)`:
  Entra directory changes; `actor` is resolved to the account's object id
  (`/users/{upn}`, any casing: the UPN `eq` filter is case-sensitive and
  audits keep the directory's casing) and the filter runs on that, falling
  back to the UPN as typed or lower-cased with a header note; `target`
  (any of a record's targets) and `activity` filter after fetching. Lines
  carry `targets=` for multi-target records and, for consent, permission
  grant, app role, service principal and application, credential and
  Conditional Access changes, `changes=` with old and new values (80 chars
  each); `detail="full"` adds every modified property at 400 chars.
  Escalation classes are marked `priority=high`.
- `security_alert_detail(alert_id)`: one Defender `alerts_v2` alert in full,
  with up to 25 evidence items (devices, users, IPs, files and hashes,
  processes and command lines). `alert_id` is the plain id (`alert_id=` on
  an event line; the line's `id=` also carries severity and status). Needs
  `SecurityAlert.Read.All`.
- `security_incidents(incident_id, days, min_severity, status, limit)`: Defender
  incidents updated in the window (title, severity, status, alert count and
  severities, assignee, classification), or one incident with its alerts and
  up to five evidence items each. Needs `SecurityIncident.Read.All`.
- `security_user_profile(user)`: one user by UPN or object id: account fields,
  last sign-in times, transitive groups, directory roles (privileged ones
  marked), MFA registration, ten most recent risk detections; a section the
  app cannot read becomes a note. Needs `Directory.Read.All`,
  `AuditLog.Read.All`, `UserAuthenticationMethod.Read.All`,
  `IdentityRiskEvent.Read.All`.
- `security_tenant_posture()`: Conditional Access policies (scope, conditions,
  grant and session controls, state), named locations, security defaults,
  holders of the thirteen privileged directory roles, and MFA registration
  coverage (members and admins without MFA). Needs `Policy.Read.All`,
  `RoleManagement.Read.Directory`, `UserAuthenticationMethod.Read.All`.
- `security_audit_search(operations, user, days, since, until, query_id, limit)`:
  the Microsoft 365 unified audit log through the Graph audit log query API,
  a JOB: the tool creates the query and waits about a minute; if it is still
  running it returns a `query_id` to call again with (usually minutes, up to
  an hour). The header carries the query's window, Graph's approximate
  record count, a warning when the record limit was hit, and a warning
  naming when to re-run when the window ended within 90 minutes of the
  query's creation (a query is a snapshot: re-fetching it never adds
  records). The creation time and a per-call nonce ride in the query's
  display name (Graph keeps no creation time), so a creation POST that
  times out is recovered from the queries list rather than orphaned. Inbox
  rules are classified by exact action parameter on the RAW values
  (forward, redirect, delete; a move into Deleted Items is "deletes mail", a
  move into RSS Feeds, Archive, Junk or similar is "hides mail", folder
  names matched whole), the label says which, and `actions=` carries the rule's
  action parameters so the 160-char `params` cut cannot hide them; Entra
  (`AzureActiveDirectory`) records render `ModifiedProperties`. Needs
  `AuditLogsQuery.Read.All`; about 200 queries a day.
- `security_hunting_query(query, timespan_days, limit)`: Defender XDR advanced
  hunting (KQL, `runHuntingQuery`), rows capped; a table the tenant's
  licences do not include is a `[Error]` naming it, not an exception. Needs
  `ThreatHunting.Read.All`.
- `security_device_lookup(name, user, limit)`: the Intune inventory (cached
  five minutes) by device name (domain suffix ignored) or user; a host absent
  from it is unmanaged. Needs `DeviceManagementManagedDevices.Read.All`.
- `security_log_search(query, actor, host, source, kind, hours, since, until, limit, group_by, min_count, skip_noise)`:
  the CALLER's own spool (`<data>/security/<user>/`, written by the bot), the
  only tool that sees NAS syslog events. No credential, no network. Rows mode
  (empty `group_by`) returns up to 200 events, newest first. Count mode
  (`group_by` = one or two of `actor`, `host`, `ip`, `target`, `source`,
  `kind`, `detail.<name>`, plus at most one fixed UTC bucket `10min`, `hour`
  or `day`) counts EVERY match with no row cap and prints one line per group
  (count, first and last event time); `min_count` hides groups under a
  threshold, so `group_by="actor,hour", kind="file_read", min_count=500` is
  one threshold check. Text keys group case-insensitively; a trailing
  window's start is floored to its bucket so the oldest bucket is whole;
  past 50,000 distinct groups the rest fold into `(other groups)`. The
  header says how many matches are NAS bookkeeping reads (`is_noise`;
  `skip_noise=true` drops them in both modes) and flags a recording cap whose
  coverage overlaps the window whatever the other filters (a
  `spool_day_cap` covers its trip to the next UTC midnight; a
  `syslog_rate_cap` notice trails its drops by up to the bot's 60 s health
  check), calling the counts a lower bound; a `source` the caps never touch
  (Graph sources) skips the check. Most non-interactive sign-ins never reach the spool.

Output contract: a one-line trusted header, then the records inside
`<untrusted_security_events>` with every field flattened to one line and
braces turned into parentheses (log text is attacker-writable: a forged close
marker or `{tag}` stays inert). Results cap at 200 records and 40,000
characters. Failures are one line, `[Error] <status>: <detail>`, with the same
statuses as `POST /security/collect` (`not_configured` carries the setup
steps; `throttled` carries the wait).

### Binance Trading Tools (10)

Market data, account reads and spot trading on Binance, catalog-only (never
seeded), in the `finance_trading` integration group. Three tool modules over
one shared client (`tools/binance_client.py`): `binance_market.py` (4, SAFE,
no API key), `binance_account.py` (3, SAFE), `binance_spot.py` (3: the two
that can commit money, `binance_spot_order` and `binance_modify_order`, are
SENSITIVE, which adds a warning line when they are enabled and gates nothing;
`binance_cancel_orders` is MODERATE). Futures and margin are not built yet.
Two trigger sources ride the same client: `binance_price` (price alerts) and
`binance_orders` (fills and other order events on the owner's account); they
are documented in `triggers.md` ("Binance price alert", "Binance order
events") and are poll sources, so they report up to about 30 seconds after
the event.

**Accounts.** Every tool takes `account`: `live` (real money), `demo`
(Binance Demo Trading: paper money, realistic prices, the same rules as live)
or `testnet` (Spot Testnet: paper money, its own order books, wiped about
monthly, spot only). The value selects a row of a module-constant host table,
so no argument, credential field or setting can name a host. On the signed
tools `account` is REQUIRED with no default: the model states which money a
call touches every time, and every result starts with `[LIVE]`, `[DEMO]` or
`[TESTNET]` (an error starts `[Error]: [LIVE] ...`). The market tools default
to `live` and accept the others because the paper exchanges keep their own
order books: price against the exchange you will trade on.

**Credentials.** One vault provider per account: `binance_live` (alias
`binance`), `binance_demo`, `binance_testnet`, each holding `api_key` plus
`api_secret` (HMAC) or `private_key` (Ed25519 PEM). All fields must come from
ONE record that the calling user OWNS, chosen the same way on every call:
the most specific grant wins (a binding, then the tool by name, then
`native_tool:*`), and two records that tie are refused instead of one being
picked by last use. There is no settings or environment fallback, a
system-owned record is never used, and a call with no user identity is
refused: an instance-wide exchange key would let any user who binds the tools
trade the operator's account. The
live provider claims the six signed tools (`SIGNED_TOOL_NAMES`) and the other
two are its account variants, so credential hints follow the `account` a
call used; the four market tools map to no provider and are never flagged as
needing a key. See `credentials.md`.

**No built-in spending limit.** By the owner's decision (2026-12-11) the
tools enforce the exchange's own rules and nothing more; what a thread may
trade is governed by its instructions and by which tools it binds. A
per-order limit and an approval hook template are filed follow-ups. There is
deliberately NO withdrawal tool and no raw mutating request tool: create API
keys with withdrawals disabled (`binance_account` warns when a live key has
them enabled).

- `binance_ticker(symbols, market, account)`: last price, 24h change, high
  and low, best bid and ask, volume for up to 20 symbols; `market="futures"`
  adds mark price and funding. One unknown symbol in a list is reported on
  its own line, not as a failure.
- `binance_klines(symbol, interval, limit, market, account, end_time)`: CSV
  candles oldest first (up to 500), flagging a last row that is still
  forming.
- `binance_order_book(symbol, depth, market, account)`: best bid and ask,
  spread, and each side with cumulative quantity (up to 50 levels).
- `binance_symbol_info(symbol | search, market, account)`: the rules an order
  must meet (tick size, quantity step and limits, minimum order value, order
  types, the price band around the recent average, the trailing
  distance range, and the caps on open orders, trigger orders and order
  lists), or the tradable symbols involving an asset (futures: perpetual
  contracts only).
- `binance_account(account)`: non-zero spot balances by approximate USDT
  value, the total, fees, and for a live key its permission flags.
- `binance_orders(account, symbol, scope, order_id, limit)`: open orders
  (every symbol when `symbol` is empty), a symbol's history, or one order.
  An order placed by these tools carries its role (entry, take profit, stop
  loss) in its client order id, `nym-<role>-<hex>`, which is how a read names
  the leg; a sell placed elsewhere falls back to its type (a buy that waits
  for a price is an entry on spot, so its type labels nothing). An exit leg
  still waiting on a buy entry reads "quantity set when the entry fills".
- `binance_trades(account, symbol, limit, order_id)`: fills with fees, and
  totals per side.
- `binance_spot_order(account, symbol, side, order_type, quantity |
  quote_amount, price, trigger_price, trailing_percent, take_profit,
  stop_loss, time_in_force, post_only, validate_only)`: `order_type` is
  `market`, `limit`, `stop`, `take_profit`, `trailing_stop` or `oco`. Size is
  a base `quantity` (or `"50%"` of the free balance when selling) or a
  `quote_amount` (or a percentage of the free quote balance when buying).
  `take_profit` / `stop_loss` attach exits to a market or limit entry.
- `binance_cancel_orders(account, symbol, order_id)`: one order, or
  `order_id="all"` for every open order on the symbol. Cancelling one leg of
  an order list cancels the whole list. An empty `order_id` is refused, never
  read as "all".
- `binance_modify_order(account, symbol, order_id, price, trigger_price,
  quantity)`: a quantity-only reduction keeps queue priority (amend, sent
  with the order's own client id so its role label survives); any other
  change is a cancel-and-replace with a new order id. Refused: a leg of an
  order list (replacing it would cancel the list; the refusal says what to
  place instead, and warns against repeating an entry that already filled),
  a trailing stop (a replacement would restart its trail), a pegged order,
  and a change that changes nothing.

Order invariants (each pinned by `tests/test_binance_spot_tools.py`):

- **Local checks first.** Price, quantity and minimum order value are checked
  against the symbol's cached rules before anything is sent. A refusal names
  the rule and the nearest valid value. A quantity is rounded DOWN to the
  step (never up) and the result says so. An exit or trigger on the wrong
  side of the market, which would fire at once, is refused, naming the order
  type that does what was probably meant. Numbers are parsed strictly: a
  comma is refused ("0,5" and "1,000" mean different things to different
  people, and guessing sizes an order ten or a thousand times over). Not
  checked locally: the total open-order cap, which Binance rejects cleanly
  with nothing lost.
- **The price band is checked before anything is sent.** Binance refuses a
  price too far from the symbol's average price over the last few minutes
  (`PERCENT_PRICE_BY_SIDE`; on BTCUSDT a sell from 0.8x to 2x, a buy from
  0.5x to 1.2x). Measured on the demo exchange: it judges trigger prices
  too (a market stop's included) and the pending exit legs of a list, each
  by its own side. So a stop loss more than 20% below the average cannot
  exist on such a symbol. Every price an order carries is checked against
  one `avgPrice` read, and the refusal names the price, the side and the
  range that is valid right now. This matters most for a market entry with
  exits, where the entry would fill and the out-of-band stop be rejected
  after it. A modify checks the replacement's prices the same way,
  unchanged ones included.
- **An entry whose exits would fail is refused before the entry.** The exits
  cover what the entry delivers (for a buy: quantity less the fee, floored to
  the step), so an entry near the minimum order value leaves exits under it.
  Binance would reject those after the fill (hours later for a resting
  entry) and leave a position too small to protect. The check assumes the
  highest standard fee (0.2%) and names the smallest entry that works. A
  market entry with exits also reads the open orders once and refuses when
  the exits would exceed the symbol's trigger-order or order-list cap. An
  IOC entry cannot carry exits (they activate only on a complete fill).
- **Exits are the exchange's own linked orders.** A limit entry with exits is
  one order list (OPOCO/OPO for a buy where the symbol allows it, so the
  exits are sized from what the entry delivered after fees; else OTOCO/OTO).
  `oco` is an OCO pair. They execute on Binance whether or not Nymeria is
  running.
- **A market entry with exits is two steps**, because a list's entry leg must
  be a limit order: the entry, then the exits for exactly what arrived (the
  buy fee is usually taken from the coins bought). If the second step fails
  the result's first line is `UNPROTECTED`, with the entry still reported in
  full and the command that would protect it. If the exits' placement got no
  answer the first line is `EXITS UNKNOWN` instead (they may exist; a second
  set could be accepted), with the instruction to read the open orders
  first. An entry resolved by lookup carries no fee, so its trades are read
  for it (or the highest standard fee is assumed).
- **An unanswered placement is looked up, never repeated.** A timeout, a
  dropped connection, a 5xx, a non-JSON answer, `-1006` or `-1007` means the
  order may exist. The tool
  asks Binance for the client order id it minted; found is reported as
  placed, anything else as UNKNOWN with the id to check. `-1021` (clock) is a
  definitive rejection, so the client resynchronises its offset and sends
  once more.
- **A replace is refused when Binance would reject it after the cancel.**
  Binance cancels the old order first and judges the new one second, so a
  rejected replacement leaves nothing working. The two foreseeable
  rejections are refused before the cancel: a trigger price on the wrong
  side of the last price, and a post-only price at or through the opposite
  best price. A replacement keeps the order's iceberg size, self-trade rule
  and strategy tags.
- **A failed replace says what is left.** Cancel succeeded but the new order
  was rejected: "CANCELLED ... No order is working now". Cancel failed: the
  order is unchanged. No answer: the new order is looked up, then the
  original, and the result says which of them is working.
- **`validate_only`** runs the local checks and, for a single order, Binance's
  test endpoint; an order list has no test endpoint, so the result says it
  was validated locally only (and for a market entry with exits, that only
  the entry was tested). Nothing that can fill is placed either way.
- **Rate limits are obeyed per host.** A 429 or 418 starts a cooldown from
  `Retry-After` (10 s and 120 s without the header) during which calls to
  that host are refused locally: Binance bans an address that keeps calling,
  and every user of the instance shares the address.

### tool_manage

Enable, disable, prune, or inspect current-thread tool bindings. This is
normally available after the agent activates `Skill(name="tool-management", ttl="2h")`.

```python
tool_manage(
    action: str,
    tools: list[str] = None,
    category: str = "",
    ttl: str | None = None,
    force: bool = False,
    stale_after_days: int = 30,
    min_enabled_age_days: int = 7,
    dry_run: bool = False,
)
```

**Actions:**
- `enable`  -  Enable tools by name (`tools`) or by category (`category`). In `astream()` (REST/SSE and sync-worker bridge callers) and `chat()` (legacy synchronous callers), this triggers an in-turn graph rebuild so the tools are callable in the very next step of the same user message.
- `disable`  -  Disable tools for the thread (`tools`). Takes effect on the next agent step. Refuses the thread's default tools (`file_read`, `file_write`, etc.) unless `force=True`. Mixed batches partially succeed: unguarded names are disabled, protected names are listed under `[Refused]` with a hint to retry that subset with `force=True`. Disable is non-destructive  -  it only appends to `disabled_tools`; entries in `enabled_tools` / `temporary_tools` are preserved, so a subsequent `enable` restores the tool's original permanent/TTL state. The protected set is the thread's actual default-bound set (the user profile's `default_thread_tools`, or `SEED_TOOLS` when uninitialized)  -  the same source graph-build and the `already_default` enable bucket use, so enable and disable agree on what "default" means for the thread.
- `prune`  -  Conservatively clean current-thread binding clutter. Removes expired temporary tools, missing/unavailable tool names, default-bound tools redundantly listed in `enabled_tools`, and recorded-stale permanent enablements whose last use is older than `stale_after_days`. Bindings with no recorded usage are left intact.
- `list_categories`  -  List all tool categories with tool counts.
- `status` / `inspect`  -  Show currently enabled/disabled tools for this thread, with TTL remaining per entry.

**Parameters:**
- `action` (`str`): One of: `enable`, `disable`, `prune`, `list_categories`, `status`.
- `tools` (`list[str]`): Specific tool names to enable or disable.
- `category` (`str`): Category name to enable all tools in.
- `ttl` (`str`): Required for `enable` only; ignored by other actions. Duration format: `Nm` (minutes), `Nh` (hours), `Nd` (days), `Nw` (weeks), or `"never"`/`"permanent"` for no expiry. Examples: `"30m"`, `"2h"`, `"7d"`, `"4w"`, `"never"`.
- `force` (`bool`): For `disable` only  -  set `True` to allow disabling core tools. Default `False`.
- `stale_after_days` (`int`): For `prune`, stale-use cutoff. Default `30`.
- `min_enabled_age_days` (`int`): For `prune`, minimum thread config age before stale-use pruning. Default `7`.
- `dry_run` (`bool`): For `prune`, report proposed changes without saving.

**Enable response buckets:** every input tool is classified in exactly one bucket, checked in this priority order  -  (1) `Un-disabled` (was in `disabled_tools`, now removed; if the tool has a preserved `enabled_tools` or `temporary_tools` entry, it is restored AS-IS  -  the requested `ttl` does NOT apply, so a batch-level TTL can't silently promote/demote an unrelated tool; a fresh entry is only written when there is no preserved state and no default binding), (2) `Already permanent` (in `tc.enabled_tools`; TTL requests are rejected, no demotion), (3) `Already bound (default set)` (in the thread's default-bound set  -  `SEED_TOOLS` or the user-profile-level `default_thread_tools` override; already callable, no write), (4) `TTL refreshed` (in `tc.temporary_tools`; `expires_at` pushed out), (5) `Promoted to permanent` (in `tc.temporary_tools`, `ttl="never"` or `ttl="permanent"` → moved to `tc.enabled_tools`), (6) `Newly loaded` (none of the above; written fresh to `enabled_tools` or `temporary_tools` depending on `ttl`).

The classifier sources its default-bound set from the same place as graph-build (`agent._build_graph_with_prompt`: `profile.tool_preferences.default_thread_tools` if set, else `{t.name for t in SEED_TOOLS}`, via the `resolve_default_tool_names` helper). Tools that live in `SEED_TOOLS` but are excluded from the user's `default_thread_tools` list are correctly treated as optional (priority-6 newly-loaded) rather than already-bound. The `disable` guard protects this same default-bound set, so enable and disable agree on what is "default" for the thread.

**`disabled_tools` is authoritative in graph-build.** The graph-build pipeline is: start with the default-bound set, filter out `disabled_tools`, then add extras from `enabled_tools ∪ live_temporary_tools`  -  BUT extras are also filtered by `disabled_tools` before merging. So a tool listed in both `enabled_tools` and `disabled_tools` is unbound (disable wins). This lets `disable` be non-destructive: it only appends to `disabled_tools` and leaves `enabled_tools` / `temporary_tools` alone. An `enable` on that same tool just removes it from `disabled_tools`; the preserved permanent/TTL entry comes back automatically. Without this rule, `disable` would have to destructively mutate `enabled_tools` to actually disable an overlapping tool, and a disable→enable round-trip would silently strip the permanent badge.

**Status display filters disabled tools from the enabled sections.** Because `disabled_tools` is authoritative, a tool that has a preserved `enabled_tools` or `temporary_tools` entry while ALSO being in `disabled_tools` is currently unbound. The `status` and `search` renderers suppress such tools from the `Enabled (permanent)` / `Enabled (TTL)` sections and annotate them in the `Disabled` section with `(preserved: permanent)` or `(preserved: Xm left)`, so the user can still see what will round-trip back on un-disable without seeing the same tool in two places.

### manage_mcp

Search, preview, install, inspect, repair, and remove managed MCP servers
through the capability expansion path.

```python
manage_mcp(action: str, query: str = "", source: str = "", name: str = "", server_id: str = "", preview_token: str = "", candidate_id: str = "", confirmed: bool = False, confirmed_risk_ids: list[str] = [], approval_token: str = "", config_values: dict = {}, ttl: str = "2h", auto_enable_thread: bool = True)
```

Actions are `search`, `preview`, `install`, `inspect`/`status`/`list`,
`logs`, `test`, `discover`, `retry`, `disable`, `enable`, `delete`, and
`configure_credentials`.

`preview` is non-executing. It can return multiple candidates for multi-server
JSON or prose with several install snippets; `install` selects one with
`preview_token` plus `candidate_id`. Agent direct installs still run the same
preview planner internally before any local process, package manager, Git
clone, or bundle setup is allowed.

Successful installs reload MCP server tools, enable discovered
`mcp__<server>__<tool>` tools on the current thread when
`auto_enable_thread=true`, and queue a same-turn reload with
`source="mcp_install"`. Every action except `search`, `preview`, `inspect` and
`logs` is admin-only at execution time (`install`, `test`, `discover`, `retry`,
`enable`, `disable`, `delete`, `configure_credentials`): servers are
instance-wide and stdio servers can launch local commands.

An install or retry whose plan needs confirmation (an `npx` or `uvx` launcher
or an npm or PyPI package page, Git, bundle, local path, unknown command, or
shell metacharacters) is approved by the user in chat, in two turns (2026-11-19, decided by the
developer; `core/mcp_install_approval.py`). `confirmed` is a model-supplied
argument, so it never approves on its own. The first call installs nothing and
returns the risk explanation plus a single-use `approval_token` bound to the
thread, the user and a fingerprint of the exact plan (including the launch
surface the execution gate hashes). The agent relays the risk and ends its turn.
The token is redeemed only by the same call with `confirmed=true` in a LATER
turn that a human started on an interactive surface (`hook_is_autonomous` false
and holder kind `user`; a TODO, trigger, dream, self-invoke relay,
callable-thread or nested call cannot), on an admin's thread, within 30 minutes.
Text inside a tool result cannot satisfy that; injected content inside the
user's own reply still could, which is what backlog #545 (an approval button or
command judged outside the model) closes. Turns from the sync chat door
(WhatsApp, Teams) carry no turn identity and are refused. The desktop app
(Settings > MCP) and the authenticated `POST /mcp-servers/install` and
`POST /mcp-servers/{id}/retry` keep their human-confirmed path. Low-risk installs
still run directly from the agent. The direct `POST /mcp-servers` create route is the
deliberate trusted-admin path: the admin authors the launch command themselves,
so it skips the risk/preview pipeline and is not reachable through agent act-as
delegation.

The agent never gets a plaintext MCP secret back, but `config_values` (on
`install`, `retry` and `configure_credentials`) can carry one in: it is stored
in the credential vault and the server keeps only a reference. The tool's
description limits that to a value the user typed in the conversation. An
install missing a required secret is saved as a `needs_config` draft with a
pending vault record; the routes that complete it, and the one that does not,
are in `credentials.md` ("Managed MCP Install").

`ttl` controls how long discovered tools stay bound on this thread. It accepts
`Nm`, `Nh`, `Nd`, `Nw`, or `"never"`/`"permanent"`; default is `"2h"`.

### skill_manage

List, search, install, enable, disable, prune, or inspect Agent Skills.

```python
skill_manage(
    action: str,
    query: str = "",
    name: str = "",
    source: str = "installed",
    scope: str = "user",
    activate_current_thread: bool = False,
    stale_after_days: int = 30,
    min_enabled_age_days: int = 7,
    dry_run: bool = False,
)
```

Actions are `list`, `search`, `install`, `enable`, `disable`, `inspect`,
`status`, and `prune`. `prune` removes missing thread skill references,
thread-enabled skills that redundantly duplicate the user's global enabled
skill list, no-op disabled entries, and recorded-stale thread-enabled skills.
It does not remove Skill Kit tool TTL bindings; use `tool_manage(action="prune")`
for tool bindings.
Marketplace installs default to user scope; global scope requires admin.
When a skill is installed or enabled on the current thread and a graph rebuild
is needed, reload metadata uses `source="skill_install"`.

#### In-turn auto-continue

This flow is LEGACY REBUILD MODE (`DYNAMIC_TOOL_BINDING=false`). Under dynamic binding, the default, a newly bound tool is callable on the next model step with no stop, rebuild or resume (see [tool-hot-loading.md](./tool-hot-loading.md)).

When the agent calls `tool_manage(action="enable", tools=[...])` during a turn, the enable result explicitly tells the agent to stop after that tool result. It should not write a final answer, explain the enablement, or attempt to call the newly enabled tool in the same graph invocation. The harness then:

1. Persists the enablement to the thread config (with TTL) and invalidates the cached graph.
2. Finishes the current graph invocation normally.
3. Emits a `tool_reload` SSE event (`{type: "tool_reload", tools, ttl, ttl_seconds, source, skill_name, reason}`).
4. Builds a fresh graph with the new tools bound to the LLM.
5. Injects an internal resume message (`internal_type="tool_reload_resume"`) and drives the new graph against it, streaming into the same SSE connection.

To the client this looks like one continuous turn: no extra `done` event, no separate user message. The thread lock stays held the whole time. The loop is capped at `AgentCore.MAX_TOOL_RELOADS_PER_TURN` rebuilds per user turn to bound token usage. Once the cap is hit, `tool_manage(action="enable")` and Skill Kit activation stop returning `Command(goto=END)` and instead return a plain string whose body includes a `[Reload cap hit]` notice  -  the agent can still respond in-turn, and the new binding takes effect on the next user message. This prevents an orphaned `tool_result` with no LLM follow-up (symptom: the stream looks like it froze because the last enable's `Command` ended the graph but the reload loop was already exhausted).

`astream()` (REST/SSE and sync-worker bridge callers) and `chat()` (legacy synchronous callers) honor the auto-continue. The streaming path emits `tool_reload` and then drives the fresh post-reload graph through the same live event conversion, so resumed `thinking`, `tool_call`, `tool_result`, `workspace_artifact`, and `response` chunks remain visible in the same turn. Scheduled TODOs, triggers, callable threads and spawned threads consume `astream()` through `core/stream_bridge.py`, which keeps async-only tools such as `tool_create` available outside regular chat. The bridge uses one process-local asyncio loop for synchronous callers, and async graph caches plus provider SDK HTTP pools are loop-local so FastAPI-loop chat and bridge-loop callable calls do not share loop-bound transports. Local autonomous callers use `stream_and_collect()` as a synchronous adapter over the shared turn runner. The runner owns the buffer and lifetime; response/thinking collection, error propagation, iteration-limit tracking and publishing callbacks remain on the initiating worker thread. It buffers each chunk before delivery and waits for the callback to finish before advancing the source. Shutdown drains these turns before closing provider pools. Remote worker executors and the CLI consume the API runner over HTTP. `chat()` remains non-streaming and returns only the final string.

#### TTL and eviction

Each enablement (other than `ttl="never"` or `ttl="permanent"`) gets an `expires_at` timestamp stored in `ThreadConfig.temporary_tools`. At the start of every new turn, `_build_graph_with_prompt` calls `_resolve_temporary_tools(tc)` which:

1. Drops entries whose `expires_at` has passed.
2. Persists the cleaned config back to disk.
3. Returns the still-live set for inclusion in the tool list.

Eviction never happens mid-invocation, so a tool that was bound at the start of a graph run is callable for the whole run  -  there are no surprise eviction errors. Calling `enable` on a tool already in `temporary_tools` refreshes `expires_at`; calling `enable` with `ttl="never"` or `ttl="permanent"` promotes the entry into `enabled_tools` (which has no expiry and is also what the UI/API writes to). Calling `disable` adds the name to `disabled_tools` without deleting preserved permanent/TTL state, so a later enable restores that state.

Pick the shortest TTL that covers your task. Use `30m` or `2h` for short work, `7d` or `14d` for multi-day projects, and `never` only if the tool should remain as a standing capability on the thread.

---

## Agent Management / Self-Modify Tools

### reload_all

Reload all tools, agents, and trigger sources. Call after SelfModifyAgent creates or modifies code, or after manual file edits.

```python
reload_all()
```

**Returns:** Count of reloaded tools and trigger sources.

**Availability:** Present in `RUNTIME_ADMIN_TOOLS` / catalog tooling, not in the `SEED_TOOLS` default seed.

**Important:** Due to how LangGraph works, newly created tools are not available in the same conversation turn. They work on the next user message.

---

### self_modify_rollback

Rollback a file to its previous version from a SelfModifyAgent backup.

```python
self_modify_rollback(file_path: str)
```

**Parameters:**
- `file_path` (`str`): Path to file to rollback (e.g., `"nymeria/tools/my_tool.py"`)

**Returns:** Success or error message.

**Security:** **SENSITIVE**  -  disabled by default. Requires explicit opt-in via user tool preferences or per-thread config.

**Availability:** This is not a default seed tool. It is surfaced through self-modify or optional tool paths.

---

## Trigger Tools (Optional)

Event-driven automation  -  triggers fire agent prompts or actions in response to external events. These complement recurring TODOs, which handle time-based work.

> **Note:** Trigger tools are **not loaded by default** for the main agent. They are available in `CATALOG_TOOLS` for per-thread enabling, and are always available to SelfModifyAgent.

### trigger_config

Create, update, enable/disable, or delete event triggers.

```python
trigger_config(
    action: str,
    trigger_id: Optional[str] = None,
    name: Optional[str] = None,
    source_type: Optional[str] = None,
    action_type: Optional[str] = None,
    action_config: Optional[dict] = None,
    source_config: Optional[dict] = None,
    cooldown_seconds: Optional[int] = None,
    conditions: Optional[list] = None,
    enabled: Optional[bool] = None,
)
```

**Actions:**
- `create`  -  Create a new trigger, bound to the current thread.
- `update`  -  Patch an existing trigger's display name, enabled state, source/action config, cooldown, or conditions.
- `delete`  -  Delete a trigger permanently. A trigger that owns the `trigger-<uuid4>` thread minted for it takes that thread with it (TODOs included, the full thread cascade); a bound thread is left alone, as is the thread the calling turn runs in; the result line says which (#504).

**Parameters:**
- `action` (`str`): `"create"`, `"update"`, or `"delete"`
- `trigger_id` (`Optional[str]`): Required for `update` and `delete`
- `name` (`str`): Human-friendly trigger name (e.g., `"Wake-up morning briefing"`)
- `source_type` (`str`): Event source type. Use `"webhook"` for HTTP push triggers. Call `trigger_info(action="sources")` to see available sources.
- `action_type` (`str`): What to do when triggered:
  - `"agent_prompt"`  -  send a prompt to the agent (most powerful, triggers an LLM call)
  - `"notify"`  -  send a notification to the user (no LLM call)
  - `"create_todo"`  -  create a TODO item (no LLM call)
- `action_config` (`dict`): Action-specific configuration:
  - `agent_prompt`: `{"prompt_template": "...", "thread_id": "optional"}`
  - `notify`: `{"message_template": "...", "platform": "auto"}`
  - `create_todo`: `{"task_template": "...", "scheduled_for": "optional", "notes_template": "optional"}` -  filed on the trigger's bound thread; `scheduled_for` accepts a relative duration or absolute time; omit it to create a plain unscheduled reference TODO there. See [`triggers.md`](triggers.md#create_todo).
  - Templates support `{variable}` interpolation from event data.
- `source_config` (`Optional[dict]`, default `None`): Source-specific config (e.g., `{"secret": "mykey"}` for webhooks)
- `cooldown_seconds` (`int`, default `0`): Minimum seconds between trigger firings
- `conditions` (`Optional[list]`): Filter conditions; pass `[]` on update to clear conditions
- `enabled` (`Optional[bool]`): Enable or disable a trigger on update

**Returns:** Success or error message. Create returns the trigger ID and webhook URL for webhook sources.

**Examples:**
```python
trigger_config(
    action="create",
    name="Wake-up briefing",
    source_type="webhook",
    action_type="agent_prompt",
    action_config={"prompt_template": "User woke up at {fired_at}. Create morning briefing."},
)

trigger_config(action="update", trigger_id="a1b2c3d4", enabled=False)
trigger_config(action="delete", trigger_id="a1b2c3d4")
```

---

### trigger_info

List triggers, inspect one trigger, dry-run test one trigger, fetch execution history, or list trigger source schemas.

```python
trigger_info(
    action: str = "list",
    trigger_id: Optional[str] = None,
    enabled_only: bool = False,
    current_thread_only: bool = False,
    limit: int = 10,
)
```

**Actions:**
- `list`  -  List trigger summaries.
- `detail`  -  Show one trigger's configuration, health, conditions, pending events, and thread binding.
- `test`  -  Dry-run one trigger with sample event data. Does not fire the trigger.
- `history`  -  Show recent execution history for one trigger.
- `sources`  -  Show available trigger source types, config fields, template variables, and examples.

**Parameters:**
- `action` (`str`, default `"list"`): `"list"`, `"detail"`, `"test"`, `"history"`, or `"sources"`
- `trigger_id` (`Optional[str]`): Required for `detail`, `test`, and `history`
- `enabled_only` (`bool`, default `False`): If `True`, only show enabled triggers
- `current_thread_only` (`bool`, default `False`): If `True`, only show triggers bound to the current thread
- `limit` (`int`, default `10`, max `50`): Number of executions for `action="history"`

**Returns:** Formatted trigger summaries, trigger details, test output, execution history, or source catalog.

**Examples:**
```python
trigger_info(action="list", current_thread_only=True)
trigger_info(action="detail", trigger_id="a1b2c3d4")
trigger_info(action="test", trigger_id="a1b2c3d4")
trigger_info(action="history", trigger_id="a1b2c3d4", limit=5)
trigger_info(action="sources")
```

---

## Slash Command Tool (Optional)

Gives the agent a single dispatch tool that invokes the same user-facing slash commands exposed by the Discord and Telegram bots  -  so the agent can inspect and change its own backend (LLM model, tool set, memories, TODOs, env vars, notepad) without dedicated per-setting tools bloating the tool list.

> **Note:** A core seed tool (`SEED_TOOLS`), so it is in every new thread's default set unless the operator unticks it on the `nymeria init` core-toolset screen or removes it later (desktop Settings, Tools, or `/tools disable slash_command global`). What an agent may run through it depends on its command access, described under "Agent command access" below.

### slash_command

Run a Nymeria slash command on the agent's own thread.

Fallback, not the default: the agent is told to prefer the dedicated tool
for the domain when one exists, because this routes the user-facing command
surface through the agent seam, which is less exercised than the native
tools, and a few commands can error or disrupt the current thread. It stays
the right way to run anything only the command catalog exposes.

```python
slash_command(command: str)
```

**Parameters:**
- `command` (`str`): The slash command string (with or without a leading `/`). Values with spaces may be quoted.

**How to use:** Tell the agent to call `/help all` first. The help output is the source of truth for syntax; the tool's own description lists a handful of examples plus the commands gated at each access level (generated from the registry, so it cannot drift from the gates).

**The guide skill:** `slash-command-guide` (bundled, binds nothing) covers what `/help` does not: who each command affects when no scope is given, when a change applies, which command answers which question, and when a native tool is the better choice. The tool description points at it, so any thread with the tool can load it by name; it is not in the default skill list and costs nothing until loaded.

**Scope and timing**, the two facts most often got wrong:

- A bare `/model <id>` writes the server default for every user, and a bare `/provider switch <name>` writes the server default and the current thread. `/think`, `/tools enable|disable` and `/skills enable|disable` write the current thread. Add `thread` or `global` to say which.
- A tool change for the current thread binds on the agent's next step (with `dynamic_tool_binding` on, the default); one sent with `global` binds from the next turn. A model, provider or thinking change applies from the next turn, the `llm_*` settings included: the running turn finishes on the route it started with, although `/model show`, `/context` and `/thread show` report the new value at once. A compaction inside the turn rebuilds the graph, so the rest of that turn runs on the new route.

**Example commands:**
- `/help`  -  list every supported command
- `/status`  -  model, context, tools, tasks summary, and the running code (version, commit, uptime, and a restart hint when newer code is on disk)
- `/settings set llm_model claude-opus-4-7`  -  change global model
- `/env get PERPLEXITY_API_KEY`  -  fetch unmasked secret
- `/memory save color "deep blue"`  -  save a user memory
- `/tools enable browser`  -  turn on a category on this thread
- `/tools enable github` / `/tools enable productivity`  -  turn on one integration service or group (keys from `/tools list integrations`; `/tools list <key>` previews it)
- `/tools enable harness_report global`  -  add it to `default_thread_tools`, so every thread of the account inherits it
- `/tools defaults`  -  that account-wide list; `/tools defaults add|remove <tools>` changes several entries in one write, `/tools defaults set <tools>` replaces the list, `/tools defaults reset` brings back the one a new account starts with (`set` and `reset` need full access)
- `/tools enable <custom tool id>`  -  bind a published custom tool definition on this thread (definitions never take `global`)
- `/context`, then `/compact --resume next: write the tests`: check context size, compact, and carry on (full access)
- `/thread create Release notes`: create a thread for the user (full access)
- `/skills list`  -  show skill and Skill Kit activation status on the current thread
- `/todos add Check logs | 2h | daily`  -  scheduled repeating TODO
- `/notepad write replace:new notepad contents`  -  overwrite the thread notepad

**Agent command access.** Every command declares one of three agent levels
(`agent_access` in the catalog, `GET /commands`):

| Level | Who runs it | Examples |
| --- | --- | --- |
| `open` | Every agent | Reads and status, `/model`, `/think`, `/tools`, `/memory`, `/todos`, `/triggers`, `/notepad`, `/alias` |
| `full` | Only an agent with full command access | `/thread create`, `delete`, `rename`, `pin`, `branch`; `/hooks create`, `edit`, `enable`, `disable`, `delete`, `install`; `/compact`; `/sequential-tools`; `/tools defaults set`, `reset`; `/browser default`; `/code`; `/restart api`; `/account tokens revoke`. Every admin-only command (`requires_admin`: instance settings and env, `/mcp`, provider and skill installs) is treated the same way |
| `never` | No agent, at any access level | The consent commands (`/hooks approve`, `deny`, `approvals`; `/fallback approve`, `deny`, `approvals`, `revert`; the whole `/auth` family; `/scheduler release`; `/provider setup` and `/provider cliproxy`; `/account tokens issue`, whose reply is the raw token), `/tools test` (an admin's own check of a custom tool; an agent calls the tool itself) and commands that act on the agent's own running turn or view (`/stop`, `/continue`, `/quick`, `/thread switch`, `/clear`, `/prune`, `/done`, `/thread compact`, `/skill`, `/kit`, `/orchestrate`) |

An agent has **full command access** when all three hold:

1. The account is an admin. The tool reads the stored role itself; an account
   whose role cannot be read counts as not an admin.
2. The instance setting `AGENT_COMMAND_ACCESS` is `full` (the default; it is
   the runtime form of the Unleashed security profile). `standard` keeps every
   agent to the `open` commands that are not admin-only.
3. The thread is one its owner started and only its owner writes in. A guild
   channel, a group chat, a stream chat, a thread bound to one, or a turn
   currently shown in one gets standard access, because text other people
   wrote there would otherwise act with the owner's whole command surface.
   So does a thread the owner did not start (one another thread spawned or
   calls, a trigger's thread, a dream copy: the `spawned-`, `agent-`,
   `trigger-` and `dream-` ids) and any thread while it owes a reply to a
   thread that has standard access: without that, an agent held to standard
   access would reach full access in one hop, through a thread of its own
   making. A thread that cannot be classified (the chat binding store is
   unreadable) counts as standard. An admin opts a thread in, or pins a
   private thread down, with `AGENT_COMMAND_ACCESS_THREADS` (`thread_id=full`
   or `thread_id=standard`, comma-separated). The instance setting is a
   ceiling: no entry raises a thread above `standard`.

Standard access is a regular user's command surface, so an admin's agent
without full access is refused the admin-only commands as well (before this,
an admin's agent in a guild channel kept `/env get`, `/settings set` and
`/mcp delete`). This is defense in depth, not a sandbox: an agent that holds
a shell tool on an admin account is not contained by a command level, and a
private thread keeps whatever text a shared chat once put into its history.

Agents cannot write either setting (`/settings set`, `/env set`, a clear, or a
settings reload after editing an env file are all refused for them). The
`never` level is not a matter of trust in the agent: those commands exist so a
human can answer something the agent, or content it read, asked for, and an
agent that could run them would approve its own requests. Admin-only commands
(`requires_admin`) are refused for a non-admin account's agent whatever their
agent level.

Each `never` command records its reason, which the refusal and the command's
help card show. The agent's `/help` lists only what that agent can run.
Destructive commands run at once for an agent: the confirmation step is for
form-capable human clients.

**Compacting from inside a turn.** A full-access agent can compact its own
thread, for example after reading `/context` at the end of a task:

- `/compact --resume [focus]` compacts when the current tool batch finishes and
  the turn then continues from the summary, exactly as a size-triggered
  compaction does. The focus text steers the summary, so it is where the agent
  writes what it is about to do next. At most three mid-turn compactions per
  turn (shared with the size trigger); a fourth `--resume` request is refused.
- `/compact [focus]` compacts once the turn's reply is written, so the next
  turn starts from the summary. It is not counted against the mid-turn cap.

The command only schedules: nothing can be summarized from inside the turn
that is still extending the conversation. A thread with too few messages is
refused up front, and so is a call with no turn to carry it out. If a
`--resume` compaction then declines or fails, the turn continues with a note
saying it did not run; a failure after the reply is logged. A second request
before the first has run is merged with it (resume if either asked, the
newer focus unless it has none). The agent's call fires `command_submit`
hooks like any dispatched command.

**Returns:** A first line giving the outcome, then the command's markdown:
`[ok]`, `[error]` (the command failed or was misused; correct the call) or
`[refused]` (this agent may not run it here; tell the user instead of
retrying). The REST command endpoint also includes a structured `level`
(`info`, `success`, `warning`, or `error`) and optional `data` for richer
clients.

**Runtime behavior:** Works in both normal conversation turns and autonomous scheduled TODO runs. Some tool callers still need a synchronous return value, so `slash_command` provides both sync and async invocation modes while the centralized backend registry handles parsing, metadata, aliases, and execution.

**Requirements:** Runs in-process through the command service's direct backend
adapter when a `NymeriaAgent` is active. The legacy REST compatibility path is
only a fallback for out-of-process callers and still uses
`NYMERIA_SERVICE_TOKEN` plus `X-Nymeria-Act-As`.

**Security note:** The tool runs in-process as the calling user, with that
account's stored role: admin-only commands are refused for a non-admin
account's agent at the dispatcher (before 2026-12-14 the tool sent no role,
the admin gate was skipped for "role unknown", and a regular user's agent
could run admin-only commands with no check of their own, such as `/mcp
delete`). `/env get` returns unmasked secrets and is admin-only on
local/authenticated command surfaces. Telegram no longer exposes `/env_get`.
Known residual, the same one `HOOKS_ENABLED` carries: env files are outside
the file-tool secrets denylist, so an agent with file tools can write
`AGENT_COMMAND_ACCESS_THREADS` into one, and it takes effect at the next
restart (a reload issued by an agent is refused; `/restart api` is a `full`
command, so only an agent that already has full access can restart).

**Implementation:** See `nymeria/tools/slash_command.py` (tool entry point) and
`nymeria/core/command_service.py` (global command registry, path metadata,
alias resolution, direct backend adapter, actor/surface filtering, and markdown
command execution).
`nymeria/triggers/slash_dispatcher.py` remains only as a compatibility shim for
legacy parsed-command callers.

---

## HTTP/API and Skill Authoring Tools (Optional)

General-purpose API primitives and authoring tools for one-off integration work, reusable HTTP/Python tools, and generated Skills or Skill Kits. These are not loaded by default; normally load `Skill(name="tool-management", ttl="2h")` for the HTTP/API and tool-building primitives or `Skill(name="skill-management", ttl="2h")` for the Skill authoring tools, then manage per-thread bindings with `tool_manage` when needed.

### http_request

Make a single HTTP request and return structured JSON.

```python
http_request(
    method: str,
    url: str,
    headers: Optional[dict] = None,
    query: Optional[dict] = None,
    body: Optional[Any] = None,
    timeout_seconds: int = 30,
    follow_redirects: bool = True,
    response_format: str = "auto",
    max_response_chars: int = 20000,
)
```

**Parameters:**
- `method` (`str`): `GET`, `POST`, `PUT`, `PATCH`, `DELETE`, `HEAD`, or `OPTIONS`
- `url` (`str`): Absolute `http://` or `https://` URL
- `headers` (`dict`, optional): Request headers
- `query` (`dict`, optional): Query parameters
- `body` (`Any`, optional): JSON-serializable body; strings are sent as raw content
- `timeout_seconds` (`int`, default `30`): Clamped to 1-300 seconds
- `follow_redirects` (`bool`, default `True`): Follow redirects
- `response_format` (`str`, default `"auto"`): `"auto"`, `"json"`, or `"text"`
- `max_response_chars` (`int`, default `20000`): Body truncation limit, clamped to 1-200000

**Returns:** JSON with `tool_version`, `ok`, `http_ok`, `format_ok`, request method/url, response status/final URL/selected headers/elapsed time, policy metadata, body metadata, and error details. `ok` means the HTTP status was successful and the requested response format was satisfied. `http_ok` only reflects the HTTP status. `format_ok` is false when, for example, `response_format="json"` was requested but the response body was not JSON. Validation/network/policy errors set `http_ok` and `format_ok` to `null` because no HTTP response body was parsed.

**Body shape:** Complete JSON responses return `body_type="json"` and `body` as an object/list. Complete text returns `body_type="text"` and `body` as a string. Truncated responses keep `body` as `null` and put the returned excerpt in `body_preview`, so agents do not confuse truncated JSON text for a complete parsed object. JSON parse attempts include `json_parse_ok`; failed forced-JSON parsing includes `parse_error`. Binary responses set `body_type="binary"`, `body_omitted=true`, and describe the omitted payload in `body_preview`.

**Network policy:** HTTP tools are public-internet-only by default. The runtime blocks loopback, private, link-local, reserved, unspecified, multicast, and metadata targets, including hostnames that resolve to those addresses. Policy-managed requests pin the socket resolver to the approved IPs during connect, so a hostname cannot pass DNS policy and then rebind to a private address for the actual request. Internal/local access requires server-side `HTTP_INTERNAL_ALLOWLIST` entries; the model cannot opt into it per request. Blocked requests return `error.type="blocked_network_target"` and a `policy` object with the reason. That type means a POLICY REFUSAL (the blocked-address family, a domain allowlist miss or blocklist hit, an HTTPS-to-HTTP redirect). A request that could not be sent at all is not a refusal and carries its reason as the type instead: `error.type="dns_resolution_failed"` for a hostname that does not resolve (check the spelling; a self-hosted host the backend cannot resolve needs an `HTTP_INTERNAL_ALLOWLIST` entry instead, see `configuration.md`) and `error.type="invalid_http_url"` for a malformed URL; `error.reason` and the `policy` object are present on all three (#256). A redirect to a non-http(s) URL is a refusal to follow (`reason="redirect_scheme_unsupported"`), never `invalid_http_url` against the caller's own URL. The string-returning tools (`fetch_url_nymeria`, `browser_navigate`, the service integrations) share the same split: "blocked by HTTP egress policy" for a refusal, "not sent" plus the reason sentence otherwise.

Redirects are followed manually by default so every hop is policy-checked. Redirects to blocked targets are refused before the target is requested. HTTPS-to-HTTP redirects are blocked unless `HTTP_ALLOW_HTTPS_TO_HTTP_REDIRECT=true`. Successful redirect-following responses include `redirect_chain`. When `follow_redirects=false`, 3xx responses return `error.type="http_redirect"` instead of the generic `http_status`; if a `Location` header is present, the error includes both `location` and an absolute `redirect_url`.

Response headers are limited to operational headers such as content type, content length, date, server, etag, location, retry-after, and rate-limit headers.

**Example:**

```json
{
  "method": "POST",
  "url": "https://api.example.com/v1/items",
  "headers": {"Authorization": "Bearer ..."},
  "query": {"source": "nymeria"},
  "body": {"name": "Test item"}
}
```

### api_discover

Probe an API base URL for OpenAPI/Swagger metadata and summarize the spec.

```python
api_discover(
    base_url: str,
    docs_url: Optional[str] = None,
    timeout_seconds: int = 20,
    max_response_chars: int = 50000,
)
```

**Discovery order:** optional `docs_url`, then common paths including `/openapi.json`, `/openapi.yaml`, `/swagger.json`, `/swagger.yaml`, `/api-docs`, `/v3/api-docs`, `/docs/openapi.json`, and `/.well-known/openapi.json`. HTML docs are scanned for direct OpenAPI/Swagger/API-doc links and Swagger UI config scripts such as `swagger-initializer.js`; those scripts are inspected for spec URLs before falling back to generic hints.

**Returns:** JSON with `tool_version`, `found`, `spec_url`, `spec_format`, a summary containing title/version/servers/path count/sample methods/security scheme names, every tried URL, and hints when no spec is found. Discovery requests use the same HTTP egress policy as `http_request`.

**Relationship to custom HTTP tools:** `http_request` is the ad hoc primitive for one-off API calls. Custom HTTP tools remain the reusable connector mechanism: they store parameterized URL/header/body templates in `data/custom_tools/` and expose a named tool after setup. Custom HTTP tools use the same egress policy and audit redaction as `http_request`.

### tool_create

Draft, test, and publish reusable HTTP or Python custom tools from inside an
agent conversation.

```python
tool_create(
    action: str,
    tool_id: str = "",
    name: str = "",
    description: str = "",
    parameters: Optional[dict] = None,
    http_config: Optional[dict] = None,
    implementation_type: str = "http",
    python_code: str = "",
    entrypoint: str = "run",
    draft_id: str = "",
    sample_params: Optional[dict] = None,
    ttl: str = "2h",
    validation_timeout_seconds: int = 60,
)
```

**Actions:**
- `draft`  -  Save or update a per-user draft in `data/tool_drafts/{user_id}/`. HTTP drafts require `tool_id`, `description`, `parameters`, and `http_config`. Python drafts require `implementation_type="python"`, `python_code`, and an entrypoint function, default `run`.
- `test`  -  Execute a saved draft with `sample_params` and record whether the request succeeded. Python tests run in a subprocess.
- `publish`  -  Save a successfully tested draft into the global `data/custom_tools/` registry, reload custom tools, and enable the new tool on the current thread. Python drafts may provide `sample_params` on publish to validate and publish in one call.
- `list`  -  Show this user's drafts plus globally published custom tools without exposing request headers or bodies.
- `delete`  -  Delete this user's draft only. It does not delete a globally published tool.
- `retire`  -  Remove a PUBLISHED custom tool from the global registry (`tool_id`). Creator-scoped: only the user who published or created it may retire it, whatever their role; unknown provenance and every built-in tool are refused (`forbidden`), and the admin dashboard delete is the human override. Reloads custom tools (the receipt says if that failed); other threads that bound it skip the unknown name at their next graph build, and the id stays reserved for the retiring user (#391); drafts are untouched and workflow revision snapshots are kept. `list` shows each published tool's `created_by`.

**Retire semantics (#270):** every published definition now records `created_by` (the publishing user via `tool_create`, the actor via the REST create routes); older agent publishes are recognised by their `user:<id>` tag and workflows by their config author, and a hand-written or pre-stamp record has unknown provenance, which `retire` refuses. Built-in tools are never deletable from any agent surface (pinned by test). `DELETE /tools/custom/{id}` and `DELETE /tools/unified/{id}` keep their admin-only, creator-blind semantics as the human override. `delete_definition` deliberately leaves `custom_tools/revisions/<tool_id>/` in place: those source snapshots (workflow tools only; http, mcp and python definitions have none, so their retire is final) are the record workflow run envelopes reference by hash. Residual, shared with the execution gates on this store: `created_by` lives in the agent-writable JSON it protects, so the creator check governs ordinary agent surfaces, not a file-write primitive (SECURITY.md 2.2). Retiring reserves the id (#391): every thread that listed the name keeps it in `enabled_tools` and would bind whatever published under it next, so a retire (agent or REST) records who retired the id in `accounts.db` (`core/custom_tool_retirements.py`; the file tools refuse that database, so the record cannot be planted or removed with `file_write`), and a draft or publish of that id by anyone else is refused with the retirer, the date, and the two ways forward. The retiring user may re-publish (clears the record); an admin's dashboard create or import and `install_template` clear it, and `DELETE /tools/custom/{id}/retirement` (admin) releases the id to everyone; until one of those happens a reservation is permanent. The record binds the managed paths only: a `file_write` plant into `data/custom_tools/<id>.json` re-creates an id without consulting it (the execution gate still refuses to run it until approved), a corrupted definition is quarantined by the loader and frees its id with no record, and the retirer can still rebind every thread that lists the name by publishing something different under it (their own tool, their call). Stale `enabled_tools` entries are never pruned (backlog #392).

**Publish semantics:** Published tools are global registry entries, so any user can discover and enable them later. They are not added to `default_thread_tools` and are not enabled by default for other users or threads. The publishing thread gets the new tool enabled with a TTL (`Nm`, `Nh`, `Nd`, `Nw`, or `never`/`permanent`; default `2h`) using the same binding path as `tool_manage(action="enable")`. With dynamic binding enabled, the tool is callable on the next model step without a graph rebuild. In legacy rebuild mode, reload metadata uses `source="tool_create"` and `reason="tool_published"` or `reason="python_tool_published"`.

**HTTP safety:** Agent-created HTTP tools reject inline secrets and `${env:...}` references. Sensitive headers are allowed only when their value uses a credential-vault reference like `${credential:cred_id.value}`.

**Python safety:** Python custom tools are stored as data-backed definitions,
not package modules, so Nymeria updates do not overwrite them and publishing
does not edit `nymeria/tools/__init__.py`. The API registers a stable wrapper
tool and runs the user code in a child Python process for validation and each
runtime invocation. Syntax errors, exceptions, `sys.exit`, process crashes, and
timeouts return tool errors instead of crashing the API process. That much is
crash containment. On Linux the child is additionally confined by the Landlock
filesystem sandbox (`EXEC_SANDBOX_ENABLED`, see `bash_execute` above): it
cannot read `/proc` file content, so it cannot reach the process environment,
and where the data directory sits outside the working tree it cannot read the
credential stores either. That is a filesystem boundary, not isolation: the
child still runs with the backend container or process user's OS permissions,
reaches the network, and on a source checkout (data dir inside the working
tree) keeps its read of the stores. Publish-time
validation defaults to `60` seconds and can be overridden with
`validation_timeout_seconds`; published tool calls use the native
`tool_timeout` setting.

**Credential vault auth:** Authenticated custom HTTP tools should use `${credential:<credential_id>.<field>}` references in headers, query params, URLs, or bodies instead of raw values. Runtime execution resolves the reference server-side, checks the credential's allowed target, and audits the use without returning secret material to the agent.

**Audit and deferred production safety:** HTTP tool calls append redacted HTTP events to the audit log when `AUDIT_LOG_ENABLED=true`. Raw bearer/API-key-like values are best-effort redacted and custom HTTP `${env:VAR}` usage records the variable names, not the values. Credential-vault usage records credential IDs, not plaintext values. Future hardening still needs stronger per-user rate-limit budgets per task, pagination helpers, and policy hooks for actions that send messages, delete data, spend money, modify production systems, post publicly, or change infrastructure.

### auth_inspect / auth_cleanup / auth_bindings

Agent-safe credential management tools. They are not on a fresh thread: the
default-on `credential-management` kit binds them (with `auth_test`,
`auth_write` and `request_credential`) for a time window when the agent
activates it. Contracts for the whole family: [`credentials.md`](credentials.md).

```python
auth_inspect(
    view: Literal["list", "status", "oauth_accounts"] = "list",
    credential_id: str = "",
    provider: str = "",
    kind: str = "",
    status: str = "",
    account_id: str = "",
    prompt_id: str = "",
    include_disabled: bool = False,
    limit: int = 100,
)

auth_cleanup(
    operation: Literal["stale_oauth", "disable_matching", "disable"] = "stale_oauth",
    credential_id: str = "",
    provider: str = "",
    kind: str = "",
    status: str = "",
    account_id: str = "",
    prompt_id: str = "",
    dry_run: bool = True,
    limit: int = 100,
)

auth_bindings(
    operation: Literal["bind", "unbind"] = "bind",
    credential_id: str = "",
    target_type: str = "",
    target_id: str = "",
    binding_name: str = "",
    binding_id: str = "",
)
```

`auth_inspect` returns metadata only. `auth_cleanup` can disable user-owned
credentials and keeps bulk operations dry-run by default. `auth_bindings`
binds a credential to a runtime target such as `mcp_server:<id>`,
`custom_tool:<id>`, or `native_tool:<name>`, and updates allowed targets for
runtime secret resolution. Unbinding removes the binding row and revokes the
matching allowed target when no same-target binding remains. These tools cannot
alter system credentials and never return plaintext secrets, ciphertext, or
partial key material. User prompting for new secrets belongs to
`request_credential`.

### skill_write

Write a new Skill or Skill Kit from full SKILL.md markdown, with optional
script files. This is the preferred agent-facing authoring tool from the
`skill-management` kit.

```python
skill_write(
    markdown: str,
    tools: Optional[list[str] | str] = None,
    scripts: Optional[list[dict]] = None,
    tool_ttl: Optional[str] = None,
    scope: str = "user",
    overwrite: bool = False,
    activate_current_thread: bool = True,
    dry_run: bool = False,
)
```

`markdown` must be a complete SKILL.md with YAML frontmatter and body. If
`tools` is provided, it replaces `metadata.nymeria.required_tools`; an empty
tool list creates a plain instruction-only Skill. `scripts` writes files under
`scripts/` only, rejects unsafe paths and raw secret-looking values, and
syntax-checks `.py` files before any package is written. The tool validates the
candidate directory in a temporary location first, then writes it, reloads the
skill manager, optionally enables the skill on the current thread, and queues a
same-turn skill reload when needed.

### skill_edit

Edit an existing user/global Skill's SKILL.md. V1 preserves existing scripts,
references, and assets and only rewrites the frontmatter/body.

```python
skill_edit(
    name: str,
    markdown: str = "",
    new_name: str = "",
    description: str = "",
    body: str = "",
    set_tools: Optional[list[str] | str] = None,
    add_tools: Optional[list[str] | str] = None,
    remove_tools: Optional[list[str] | str] = None,
    tool_ttl: Optional[str] = None,
    scope: str = "user",
    overwrite: bool = False,
    activate_current_thread: bool = True,
    dry_run: bool = False,
)
```

Pass `markdown` to replace the full SKILL.md, or use structured patch fields
to rename, update description/body, and set/add/remove Skill Kit required
tools. Bundled skills are read-only. Renames update the current thread's skill
references when the edited skill is active there.

## Watchdog Tools (Optional)

Tools for the Smart Watchdog  -  an intelligent scheduler thread that observes system activity and dispatches work to other threads. Not loaded by default; enable per-thread via thread config.

### activity_feed

Get a structured activity summary across all threads since a given time window.

```python
activity_feed(minutes_ago: int = 10)
```

**Parameters:**
- `minutes_ago` (`int`): Look-back window in minutes (default 10)

**Returns:** Structured text report grouped by thread showing user messages, autonomous tasks (invoked, completed, failed, and skipped: a scheduled occurrence that never ran, #262), TODO changes, and notifications. Returns "No activity" if the window is empty.

**Data source:** Reads from the persisted activity log (`data/activity/{user_id}.jsonl`, append-only JSON Lines). Only as complete as what gets logged: user messages, TODO state changes, autonomous task execution, and notifications are all captured.

### watchdog_dispatch

Create a TODO on a different thread. Cannot target the calling thread.

```python
watchdog_dispatch(target_thread_id: str, task: str, scheduled_for: str = "now", notes: str = "")
```

**Parameters:**
- `target_thread_id` (`str`): Thread ID to dispatch the TODO to (must differ from caller)
- `task` (`str`): Clear, specific description of what the target thread should do
- `scheduled_for` (`str`): When to fire  -  `"now"`, any relative duration such as `"30s"`, `"17m"`, `"1h"`, `"1d"`, `"1w"`, or an absolute/ISO datetime
- `notes` (`str`): Supporting context for the target thread

**Returns:** Confirmation with the created TODO ID, or error if self-targeting or limit reached.

**Implementation:** `nymeria/tools/watchdog_dispatch.py`. Wraps `TodoManager.add()` with a cross-thread guard. Logs activity as `WATCHDOG_NUDGE`.

### watchdog_read_notepad

Read another thread's notepad to understand what it's currently focused on.

```python
watchdog_read_notepad(target_thread_id: str)
```

**Parameters:**
- `target_thread_id` (`str`): Thread ID whose notepad to read

**Returns:** Notepad content, or message indicating the notepad is empty.

### watchdog_todo_overview

List all active TODOs across all threads, grouped by thread. Shows thread assignment, schedule, and recurrence for each TODO.

```python
watchdog_todo_overview()
```

**Returns:** All active TODOs grouped by thread with status icons, schedule times, and recurrence info. Use this before dispatching to avoid creating duplicate TODOs.

**Implementation:** All watchdog tools live in `nymeria/tools/watchdog_dispatch.py`.

---

## Thread Spawning

### spawn_thread

Create or delete a conversation thread with scoped configuration. Two modes via the `action` parameter: `"create"` (default) and `"delete"`. Spawned threads appear in the desktop sidebar inside a **"Spawned by Nymeria"** folder so they stay separate from user-created threads.

```python
spawn_thread(
    title: Optional[str] = None,
    instructions: Optional[str] = None,
    tool_queries: Optional[List[str]] = None,
    tool_query_top_k: int = 8,
    optional_tools: Optional[List[str]] = None,
    tool_categories: Optional[List[str]] = None,
    disabled_tools: Optional[List[str]] = None,
    include_core_tools: bool = True,
    make_callable: bool = True,
    llm_provider: Optional[str] = None,
    llm_model: Optional[str] = None,
    llm_temperature: Optional[float] = None,
    llm_max_tokens: Optional[int] = None,
    llm_extended_thinking: Optional[bool] = None,
    llm_reasoning_effort: Optional[str] = None,
    kit: Optional[str] = None,
    team: Optional[str] = None,
    prompt: Optional[str] = None,
    wait_seconds: int = 0,
    action: str = "create",
    delete_thread_id: Optional[str] = None,
    mode: str = "fresh",
    ttl_hours: Optional[int] = None,
    lifetime: Optional[str] = None,
    idle_timeout_hours: Optional[int] = None,
)
```

**Create mode (`action="create"`, default):**

- `title` (required for create): User-visible thread title. Truncated to 80 chars.
- `instructions`: Extra system-prompt instructions **APPENDED** to `soul.md` (max 5000 chars). Cannot replace the base personality. Also used as the callable tool's description if provided.
- `tool_queries`: Free-text intents (e.g. `["research", "browser automation"]`) resolved through semantic tool search. Merged with `optional_tools` and `tool_categories`.
- `tool_query_top_k`: Max matches kept per query before deduping. Default `8`.
- `optional_tools`: Exact optional tool names to enable (e.g. `["memory_clear_all", "browser_navigate"]`). Use this when semantic search misses or surgical control is needed.
- `tool_categories`: List of categories (e.g. `["email", "browser"]`) to bulk-enable every optional tool in that category. Merged with `optional_tools` and `tool_queries`.
- `disabled_tools`: List of core tool names to EXCLUDE from the new thread.
- `include_core_tools` (default `True`): If `False`, disables every core tool except `reply_to_thread` (the child needs it to answer a request), so the child gets that plus the explicitly resolved or selected tools.
- `make_callable` (default `True`): If `True`, the new thread is registered as a callable tool with an auto-derived name (`spawned_{slug}_{rand8}`) and ownership is **claimed for the spawning user** in `thread_owners`. That user's threads in the child's callable-team bubble (the parent's, by inheritance, unless `team=` overrides it) can invoke it; threads owned by any other user cannot  -  the runtime gate in `agents/tool_factory.py` rejects cross-user invocations. Set `False` for a single-use thread.
- `llm_*`: Optional LLM overrides. Omit to inherit global settings. `llm_model` also accepts the model roles `"main"` (the global primary model) and `"background"` (the user's optional cheap or local model, which may route to a different provider, and carries the background base URL override when one is set), so the agent can pick a model without naming an exact id. A background thread suits a narrow, fully specified task with everything it needs in the prompt. With no background model set, `llm_model="background"` is refused before anything is created. Legacy spellings still resolve: `"default"` and `"smart"` mean `main`, `"fast"` means `background`. Roles always resolve against the global provider, whatever the calling thread's provider.
- `kit`: Optional skill or Skill Kit activated on the child (a kit's required tools bind with its `tool_ttl`). An unknown kit or a failed bind aborts the spawn.
- `team`: Callable-team override. Omit to inherit the spawning thread's team; `"none"` (or `""`) spawns an unteamed child; a team id or name spawns into that team. An unknown ref errors before anything is created, and in branched mode the value overrides the cloned team.
- `prompt`: If provided, sends this message to the child as a REQUEST, the same contract a callable-thread call uses (see "Callable Thread Tools"): the child receives it under a `[Request Metadata]` block naming the spawning thread as the source and answers with `reply_to_thread`, and the tool returns the `[Spawned]` preamble plus a `[Requested]` receipt carrying the `request_id`. The reply reaches the parent exactly once, as a new prompt on the parent thread. Nothing else the child says comes back. Without a parent thread (no turn context) there is nobody to reply to, so the child's first turn runs synchronously and its text is returned as before.
- `wait_seconds` (default `0`): With `prompt`, also wait up to this many seconds for the child's reply and return it inline when it lands in time, else a `[Waiting]` status (the request stays open, and the reply arrives as a prompt later). Clamped to `CALLABLE_WAIT_MAX_SECONDS` (default 600). Ignored without `prompt`.
- `mode` (default `"fresh"`): `"fresh"` builds an empty thread. `"branched"` forks the calling thread's full checkpoint history and configuration via `branch_thread()`; the new thread starts with the parent's conversation context, then the spawn-thread overrides are layered on top. Requires a parent thread.
- `ttl_hours`: Optional lifetime. `None` is permanent. Any positive integer marks the thread temporary and auto-deletes it after that many idle hours.
- `lifetime` / `idle_timeout_hours`: Deprecated aliases kept for old prompts. `lifetime="temporary"` maps to `ttl_hours=idle_timeout_hours or 24`.

**Create returns:**
- Preamble with the new `thread_id` (`spawned-{slug}-{rand8}`).
- If `make_callable=True`: the generated callable tool name (e.g. `spawned_research_a3f21c9d`) the parent can invoke later.
- If `tool_queries` resolved anything: a `[Resolved tools]: ...` line with the selected tool names and scores.
- If `prompt` provided: the `[Requested]` receipt (`request_id`, the target, how to wait or check progress); with `wait_seconds` set, the receipt plus a `[Waiting]` status while the request is still open, or the child's `[Reply from ...]` block ALONE when the reply landed inside the wait (the receipt's instructions are stale once the request is closed, so they are not returned). A `[Warning]` line when the child cannot reply because `reply_to_thread` is not among its tools (which is what `include_core_tools=False` does).
- A reminder of the `action="delete"` call needed to remove the thread.

**Delete mode (`action="delete"`):**

- `delete_thread_id` (required for delete): The spawned thread's ID (must start with `"spawned-"`).
- Only the **calling thread** (the original spawn parent, tracked via `platform_meta.spawn_parent`) can delete a given spawned thread. If the stored spawn_parent is empty (e.g. an older spawn without lineage), any thread may delete it.
- Cleans up: metadata, config, checkpoints (SQLite or Postgres), notepad, and  -  if the thread was callable  -  unregisters the tool globally via `sync_agent_tools()`.
- Publishes a `thread_deleted` sync event so all connected clients remove it from their sidebars.

**Delete returns:** `[Deleted]: thread_id=spawned-...` on success.

**Safety limits (create only):**
- **Spawn depth**: capped at 3 by default (`NYMERIA_MAX_SPAWN_DEPTH` env). Depth stored in `platform_meta.spawn_depth`.
- **Rate limit**: 10 spawns per parent per hour (`NYMERIA_MAX_SPAWNS_PER_HOUR` env). Process-local (resets on API restart); this is intentional for single-process deployments since restart breaks any active spawn loop and the depth limit is the hard guard against recursion.
- **Abort cascade**: the parent→child invocation edge is registered only while the parent is waiting inline on the child's reply (`wait_seconds`), so a `/stop` on the parent aborts the child it is actively waiting on. A request nobody is waiting on is the child's own work and survives the parent's stop.

**Frontend behavior:** When the `thread_created` sync event arrives with a `spawned-` thread_id, the desktop client lazily creates a "Spawned by Nymeria" folder and files the thread there. `thread_deleted` events trigger removal from the sidebar (and the folder).

**System prompt rule:** The tool only exposes the *append* path (`instructions`). It cannot set `system_prompt` (which would replace `soul.md` entirely).

**Implementation:** `nymeria/tools/spawn_thread.py`. `_invoke_spawned` opens the ledger record and runs the child's first turn on a worker thread under a parent (synchronously when parentless), publishing autonomous events either way so child activity appears in the autonomous pane. Delete path mirrors `DELETE /threads/{id}` from `triggers/api.py`.

---

## Callable Thread Tools (reference)

Any thread with `callable=True` in its thread config becomes a callable tool  -  there are no hardcoded agent names or fixed configurations. Each callable thread is fully configurable via the UI:

- **Name**: The tool name is the thread's `callable_name`. A callable thread's listed title is DERIVED from it; renaming the thread in the sidebar changes only the stored title, not the tool name (rename the tool in thread settings, or with `PATCH /threads/{id}/config`)
- **Model**: Set per-thread via `llm_config.model` (inherits global default if not set)
- **Tools**: Enable/disable any optional tools per-thread
- **System prompt**: Custom `system_prompt` or `instructions` per-thread

Create a callable thread: open thread settings → Agent → check "Make Callable" → set a name and description. On desktop, the thread row's Agent shortcut opens this tab directly. The callable becomes available as a tool to **threads owned by the same user in the same callable-team bubble** (no team is itself a bubble; see the overview's team paragraph) after `sync_agent_tools()` runs. Other users do not see the callable in their tool list, and the runtime ownership gate rejects invocation by any non-owner, including admin-as-admin. Admins can act-as the owning user via `X-Nymeria-Act-As` to test or trigger another user's callable.

The tool signature for any callable thread is:

```python
ThreadName(
    task: str,
    wait_seconds: int = 0,
    scheduled_for: Optional[str] = None,
    if_busy: Literal["queue", "error"] = "queue",
) -> str
```

The `task` parameter is the instruction, and every call is a REQUEST (backlog #357, 2026-09-08). The tool returns as soon as the target is dispatched, with a `[Requested]` receipt naming the `request_id`, the target's name and thread id, whether the target is working on it or queued behind its current turn, and how to wait or check progress. The target's turn opens with a `[Request Metadata]` block carrying the same `request_id`, the source thread's id and display name, and the contract: answer with `reply_to_thread(request_id=..., content=...)`, which is the only thing delivered to the source (an ordinary final message is not), or send `reply_to_thread(..., final=false)` with a short status and end the turn when the answer is not ready. Nothing the target says outside that tool reaches the caller; its ordinary turn output still goes to its own channels, as any turn's does (through Telegram, for instance, when the target thread is bound to it with `telegram_autonomous_delivery="full"`). The reverse holds too: the wake-up turn a reply starts on an idle caller streams only on the caller's thread, never into the callee's turn, even though it is started from inside the callee's `reply_to_thread` call (`core/stream_bridge.py` detaches LangChain's run context at the turn seam; fixed 2026-09-09, `shipped/02`). If the target does not have `reply_to_thread` among its tools, the receipt carries a `[Warning]` naming the tool and the request prompt tells the target the same; the request is still recorded, so enabling the tool and replying later works.

`wait_seconds` is sugar for "request, then wait once": N > 0 also blocks up to N seconds for the final reply and returns the `[Reply from ...]` block in place of the receipt when it lands in time (a closed request has nothing left to wait for, so the receipt's wait instructions are dropped; `core/thread_requests.waited_result`), else the receipt plus a `[Waiting]` status while the request stays open. The waiter is registered BEFORE the target is dispatched, so a reply that lands immediately is still returned inline instead of arriving separately as a prompt. Waits are clamped per call to `CALLABLE_WAIT_MAX_SECONDS` (default 600) and are chainable: `wait_for_reply(request_id, timeout_seconds=N)` waits again, and the caller's own queued messages are absorbed between waits, so several short waits keep the caller steerable where one long block would not. A call that waits is killed by the tool node at its own clamped wait plus 60 seconds (`metadata["inline_wait_timeout"]`), never at the plain `TOOL_TIMEOUT`; a call that does not wait keeps the node default. The exception is a wait reached BY NAME (`tool_invoke`, `self_invoke_tool`): that call is capped at `TOOL_TIMEOUT`, so the wait is shortened to end 60 seconds before that kill and its `[Waiting]` status says why and that `wait_for_reply` called directly allows longer (`tool-hot-loading.md`, "Deferred Execution"). Clients are shown the wait itself as the call's budget (`metadata["inline_wait_budget"]`, so a 540 second wait renders as elapsed/540s, not the default 300s or the kill time). A wait also watches its own thread's abort flag, because nothing else interrupts a parked tool call: a `/stop` on the caller ends the wait within about half a second with an `[Aborted]` note saying the request stays open, and a reply that landed in the same moment is ALSO sent as a wake-up prompt, so it does not die with the tool results the stopped turn discards. A wait is deliberately NOT ended early when the target goes idle: idle is normal mid-task (the target handed off to a third thread and ended its turn to wait for that reply, or parked on a background job), so only the caller can judge that it has waited too long. A wait that runs out therefore closes its `[Waiting]` status with the suggestion to call the target again with a short prompt asking for a status update; a zero-second check does not carry it.

A final reply reaches the caller exactly once: inline when a waiter is registered on that request, otherwise as a wake-up prompt through `core/completion_delivery.py` (`source="thread_reply"`, label "Thread Reply"), which enqueues a pending prompt when the caller is mid-turn (absorbed at its next tool-round boundary) and fires an autonomous turn when the caller is idle. Delivery is must-deliver, as the old callable result was: a set abort flag is not a drop, and a queued reply that a stop cleared before the turn absorbed it is re-delivered as a wake-up turn once the thread is free. The prompt names the request id, when the request was made, how long the target ran, its tool-call count and a preview of the original task, and frames the reply as data from the target rather than as instructions. Progress replies (`final=false`) never wake the caller: they are recorded on the ledger and shown by its next status check. Two callers of one target each receive only their own reply, whether or not the target answered both in the same turn, because routing is by request id and never by thread id.

`scheduled_for` delays the request with a relative duration such as `"30s"`, `"17m"`, `"1h"`, `"1d"`, `"1w"`, or an absolute/ISO datetime; the request becomes a scheduled TODO on the target thread. Its ledger record is written at scheduling time but CLOCKED FROM THE DUE TIME: nothing is owed, reminded, nudged or expired before the TODO fires. A status check before then reads as an ordinary open request (asked 0s ago, target idle); only the post-compaction `[Open requests]` block says "scheduled, due in ...". The TODO's own task text carries the task and its note carries the `[Request Metadata]` block, so neither truncates the other inside the note's cap. `scheduled_for` cannot be combined with `wait_seconds` (a scheduled request replies when its schedule fires). For an immediate request, `if_busy="queue"` (the default) queues the task behind the target's current turn, while `if_busy="error"` returns `[Busy]` instead.

Called with NO thread context (no `thread_id` in the call's config) there is nowhere for a reply to land, so the call keeps the older synchronous form and returns the target's text directly. A `tool_invoke` call from a thread carries that thread's context and is an ordinary request. On that path `scheduled_for` is an error, and `if_busy="error"` is still honoured.

The no-reply safety net is split by what the harness knows. A target that reaches the end of a turn still owing a reply is re-driven ONCE with an `[Unreplied request]` prompt (pending-prompt source `request_reminder`) at the same turn-end seam where DONE-hook continuations run, so no timer is involved and a target that replied during the turn is never reminded. A reminder fires only for a request the target has actually SEEN: an immediate one once its prompt reached the target's turn (streamed, or queued behind the turn already running, which absorbs it before that turn ends), a scheduled one 300 seconds after its due time (grace for ticker lag). Before that, a turn ending on the target has nothing to do with the request and a reminder would spend itself on a task preview.

A target turn that DIES before replying (an execution error) does not wait for the nudge window: the request closes as FAILED and the caller is told at once, inline when it was waiting, else a `[NoReply]` prompt naming the reason ("failed before it could reply: ..."). A spawned child's first turn behaves the same way. A dispatch that never got off the ground (the worker thread failed to start) leaves NO record at all, because the caller's own tool call already reports that failure.

A caller that simply never hears back is covered by a periodic sweep: a request open past 30 minutes with no reply and an idle target gets one must-deliver `[No reply yet]` nudge, never repeated, and a request open past 24 hours is closed with one `[NoReply]` notice (a late `reply_to_thread` then reports it expired). The same pass re-delivers a closed request whose notice never went out, and clears a waiter left behind by a thread that died mid-wait (nothing legitimately waits longer than the cap plus the tool node's kill margin). Both windows are module constants in `core/thread_requests.py`, not settings, and the sweep is registered on the API app (`triggers/api.py::_register_stale_request_sweep_lifecycle`) rather than on the ticker, because in Docker the ticker runs in the worker container, which has no agent.

Requests are durable (`ApprovalRecordStore("thread_requests")`, one JSON per record under `data_dir/thread_requests/`), so a reply still routes after an API restart and a target turn that died with the process still produces a nudge to its caller. A CLOSED record stays on disk until its wake-up prompt has actually been delivered, not merely composed: after a restart the sweep re-delivers any reply, failure or expiry notice still in flight, so none is lost to a badly timed restart. Once delivered, the record leaves the store and lingers in memory for an hour, so a late `reply_to_thread` or status check gets a precise answer instead of "unknown id". A delivery refused because the caller thread's owner no longer matches the request is recorded as dropped rather than retried, and the caller's status text says so, naming that copy of the reply as the only one. They survive compaction too: the resume opener carries an `[Open requests]` block listing replies owed (id, source, task preview) and replies awaited (id, target), so neither side depends on the model's summary.

An injected `config` parameter provides user/thread context. Callable threads are created dynamically by `agents/tool_factory.py` via `create_callable_thread_tool()`, which wraps `core/thread_agent_executor.request()` in a LangChain `BaseTool`; plain `invoke()` is used only when there is no caller thread to reply to. The `nym.thread` workflow verb keeps the pre-request shapes wherever the script is its own waiter: `mode="ask"` is the synchronous `invoke()`, and a FRESH spawn is a blocking child turn whose text the script reads directly (`tools/spawn_thread.synchronous_spawn()`, no ledger record). Its `mode="handoff"` splits on whether a calling thread exists: from a thread it is an ordinary request, and the callee's reply wakes that thread; from a HEADLESS workflow run (trigger, webhook, TODO or hook, where there is nobody to wake) the bare task is dispatched fire and forget with a `[Dispatched]` receipt and no ledger record, and the callee reports through its own channels as it did before requests existed. The caller-to-callee invocation edge is registered only for the duration of an inline wait, so a `/stop` on the caller aborts a target it is actively waiting on and leaves an unwaited request running as the target's own work. The factory also performs a runtime team-visibility check so stale cached graphs cannot invoke callables outside the caller's team. The ledger, the prompt text, the delivery and the sweep all live in `core/thread_requests.py`; the two tools that drive them are below.

### Requests from outside the instance

The same contract is open to a caller that is not a thread here (another Nymeria instance, or any agent harness), through `POST /thread-requests` and `POST /thread-requests/{id}/wait`, plus `GET /thread-requests` to list the caller's own (`api.md`, "Thread Requests"), which the MCP server's `prompt_callable_thread` and `wait_for_reply` tools front. Such a request is the `external` caller kind on the same ledger record (`core/thread_requests.py`, `CALLER_EXTERNAL`). The target's side is identical: a `[Request Metadata]` block (it names the source as an agent outside the instance instead of a source thread), `reply_to_thread`, the turn-end reminder, the post-compaction `[Open requests]` block. The caller's side inverts, because there is no thread to wake: a final reply, a failure and an expiry are HELD on the record until the caller collects them; no wake-up prompt, nudge or autonomous turn is ever produced for an external request (the delivery seam refuses one as a backstop); the collect is repeatable for 24 hours after the request closed, on disk across restarts; and the caller is authorised by user id alone (the request's user must be the authenticated one). An external request carries no caller thread id: the kind, never a synthetic id that could collide with a real thread's, is what every delivery path checks. `scheduled_for` and callable-team bubbles do not apply: the target is resolved among the authenticated user's own callable threads. Because no turn of the caller's paces these requests, they are bounded instead: one account may hold at most 25 open at a time (`EXTERNAL_OPEN_REQUESTS_MAX`; a further one is answered `[Refused]` and recorded nowhere), and the routes share the per-user rate limit on expensive endpoints.

### Thread Requests and Replies (2)

Two seed tools carry the request contract (`nymeria/tools/thread_requests.py`, backlog #357). They are ordinary seed tools by design, never force-bound: a user or thread can disable either one, and the disable surfaces say what stops working instead of refusing the write.

| Tool | Signature | What it does |
|------|-----------|--------------|
| `reply_to_thread` | `(request_id, content, final=True)` | Answers a request another thread made to this one. The target is resolved from the ledger, so there is no thread-id argument and a thread can only reach threads that actually asked it. `final=True` closes the request and delivers `content` to the caller exactly once; `final=False` records a progress status, keeps the request open and does not wake the caller. An unknown id, an id whose target is not the calling thread, a second final reply, or a reply to a request already closed (replied, failed or expired) all return an error and deliver nothing. |
| `wait_for_reply` | `(request_id, timeout_seconds=0, steps=5)` | Waits for, or checks on, the reply to a request this thread made. `timeout_seconds > 0` blocks up to that long (clamped to `CALLABLE_WAIT_MAX_SECONDS`) and returns the reply inline if it lands, else a `[Waiting]` status. `timeout_seconds=0` is a pure status check. On a request that has already closed, either form returns the closed text instead: the reply and how it was delivered, the failure reason, or the expiry notice. A wait on a request this thread did not make is an error, and a wait on a target that is itself blocked waiting on this thread returns a status at once rather than deadlocking. |

An open request's status line reports whether the target is idle, running or queued, the elapsed time, any progress replies, and the target's `steps` most recent steps as tool NAMES plus its own preamble text. Tool ARGUMENTS and tool RESULTS are never included: a status check is a progress view, not a window into another thread's data.

Disabling either tool is allowed and warned about, never blocked (`tools/metadata.py::CAPABILITY_LOSS_NOTES`). Every disable surface (`/tools disable` at both scopes, `/tools defaults remove|set|reset`, `PUT /users/{user_id}/tools/unified/{tool_id}/enable`, `PUT /tools/defaults`, `PATCH /threads/{thread_id}/config`, and the `tool_manage` tool) appends a "Capability lost: ..." line naming what the thread can no longer do: without `reply_to_thread` a thread cannot answer requests at all (its callers' receipts say so up front), and without `wait_for_reply` a thread cannot wait inline for or check on a reply, though `wait_seconds` on the calling tool still works and replies still arrive as prompts. Adding a tool to `SEED_TOOLS` does NOT retrofit it onto existing users: the seed list only ever seeds an UNSET `default_thread_tools`, so a profile created before 2026-09-08 keeps its saved list and carries neither tool until someone enables it, per thread with `/tools enable reply_to_thread` (or the thread's tool settings) and account-wide with `PUT /tools/defaults` or the unified enable endpoint. The `[Warning]` on a request receipt is what makes that gap visible instead of silent.

### Browser Tools (9)

Used internally by BrowserAgent. Defined in `tools/browser.py`.

| Tool | Signature | Description |
|------|-----------|-------------|
| `browser_navigate` | `(url: str)` | Navigate to an absolute `http://` or `https://` URL. Falls back to requests+BeautifulSoup if Playwright unavailable. |
| `browser_click` | `(selector: str)` | Click element by CSS selector or `text=` selector. |
| `browser_type` | `(selector: str, text: str)` | Type text into an input field. |
| `browser_get_content` | `(include_links: bool = True)` | Get page text content and optionally links. |
| `browser_screenshot` | `()` | Take a screenshot. Writes the PNG to the workspace and returns a `content_and_artifact` native-vision artifact, so the model can see the image. |
| `browser_scroll` | `(direction: str = "down", amount: int = 500)` | Scroll page up or down by pixel amount. |
| `browser_press_key` | `(key: str)` | Press a keyboard key (e.g., `"Enter"`, `"Tab"`). |
| `browser_close` | `()` | Close the browser and reset the thread. |
| `browser_status` | `()` | Check Playwright availability and browser state. |

**Architecture:** All browser operations run on a single dedicated `BrowserThread` to satisfy Playwright's single-thread requirement. Commands are queued and each call carries its own reply queue, so concurrent callers can never receive each other's results. This is a single shared browser session: there is one page for all callers (no per-user/per-thread isolation yet), and the browser persists between calls until explicitly closed.

**Network policy:** Browser navigation, Playwright HTTP(S) subrequests, and fallback requests all use Nymeria's HTTP egress policy. Loopback, private, link-local, metadata, and blocked-domain targets are rejected unless explicitly allowed by the operator.

**Fallback mode:** Set `BROWSER_FORCE_FALLBACK=true` in `.env` to skip Playwright entirely and use requests+BeautifulSoup for navigation and content extraction. Fallback HTTP requests always verify TLS certificates; `BROWSER_VERIFY_SSL` is deprecated and ignored.

---

### Chrome Extension Tools (19)

Drive a REAL Chrome through the Nymeria browser extension: the user's own
logged-in Chrome (kind `desktop`), or the server browser (kind `server`), the
headless Chrome for Testing that `nymeria browser` installs and runs beside
the backend with the same extension baked in. Defined in
`tools/chrome_browser.py`. Distinct from the `browser_*` tools above, and a
thread may enable either or both:

| | `browser_*` | `chrome_*` |
|---|---|---|
| Where | Headless Chromium on the Nymeria server | The user's own Chrome, or the server browser beside the backend |
| Session | Fresh profile, signed in to nothing | The user's live sessions; the server browser starts signed in to nothing until a human signs it in (login handoff), then keeps that session |
| Needs | Playwright | A browser running the extension connected (the server browser out of the box; the user's own Chrome via the extension popup) |
| Good for | Autonomous/ticker work, hostile pages | Tasks that must BE the user |

**Kit tools** (what the `browser-control` kit binds: the whole working
surface, diagnostics and the escape hatch included):

| Tool | Signature | Description |
|------|-----------|-------------|
| `chrome_tabs` | `(action="list", tab_id?, url?, zoom?)` | List/create/switch/close/reload tabs, and read or set page zoom. Start here for a `tab_id`. Create and reload wait for the load and carry `http_status` under chrome_navigate's rules. Created tabs open in a non-focused, non-minimized window when one exists: the user keeps their view and the driven tab keeps compositing. `action="zoom"` reads the tab's zoom (omit the factor) or sets it (#233): worth reading before trusting a coordinate, since zoom is sticky per site and at anything but 100% a region capture is aimed at the wrong box and publishes no `[Frame]` (#231). A set is per-TAB and temporary rather than a rewrite of the user's per-site preference, so it does not survive a navigation; `zoom=0` hands the tab back to their setting. |
| `chrome_navigate` | `(tab_id, url)` | Go to a URL, or `"back"`/`"forward"`. Waits for load; returns the FINAL url and title, plus `http_status` (the page's HTTP code, #175) when the extension's page-status grant lets it be seen: absent means unknown, never OK; 401/407 add `http_status_hint` saying input is suppressed. A same-document move (a `#hash` or history route) loads no page: the result carries `same_document` and `settled` (a bounded wait for the DOM to go quiet), no `complete`, and a `[Same-document move: ...]` note saying the previous screen can still be showing, so arrival is confirmed with a destination-only wait (#619, extension 0.33+ for the pause and the after-redraw title; an older build still sends `complete: true` there, which means nothing). A route that turns into a real load inside the pause is reported as an ordinary load. A URL that is a file, not a page, is downloaded: with the browser session attached the call succeeds with `navigated: false`, `downloads` and a `[Download: ...]` note, the tab unmoved and its refs cleared (#627, extension 0.38+); unattached it still fails, and a failure that carries `http_status` 200 warns against navigating again, which would download the file twice. |
| `chrome_read_page` | `(tab_id, detail="interactive", ref?, selector?, max_chars?, grep?, context=0, frame?)` | Accessibility tree with `[ref=@eN]` tags. `frame` (#623, extension 0.39) reads ONE frame's own document, named by text its URL contains, with no earlier read and no ref (see "Frame scope" below). `grep` (#622) filters the tree the backend already holds, before the cap: plain text, any case, `|` for alternatives (at most 20, 400 characters in all, refused before dispatch; deliberately not a regular expression, since the lines are page content), matched against the whole line. Each hit keeps its ancestor lines (so a hit inside a frame keeps the `- iframe` header and that frame's root) plus `context` neighbours (0 to 10), every dropped run becomes one `... (N lines not shown)` line, and a `[Filtered by grep: M of T lines matched; K lines kept ...]` note outside the fence gives the counts, speaks of the region on a scoped read, and says so when the kept lines still overflowed the cap. A default read already carries displayed text (headings, paragraphs, static text); `detail="full"` adds the containers (table, row, cell, dialog), so it is passed with `grep` only to learn WHICH row or dialog a hit sits in. A miss shows no page text and names the usual causes: a tree caught mid-load (first, when it was), the page wording it differently or splitting the phrase across elements, content the read did not cover. The filter works on NODES, not raw lines: a name that an extension older than 0.36 let run over several lines is matched, kept and counted as one node and never becomes an ancestor, so a textarea value cannot pose as a frame header or a button (0.36 escapes line breaks in names at the source). Written for the 15k to 320k character portal trees where the working loop had become read-to-file plus a script. One frame is read by the ref on its own `RootWebArea` line, not the iframe element (frames nested inside it are left out). `ref` re-roots at one element, `selector` at a CSS region (#212: refs are minted for CONTROLS, so a list or an article body had no ref to aim at and the only route was `detail="full"` on the whole page, measured at 38k characters to read one move list). `ref="css=..."` routes to the same scope, since a `css=` act taught that grammar; `xpath=` and ref+selector together are refused rather than resolved silently. A selector is a RULE, not an element: a scope matching several roots at the FIRST and a note says how many, the same admission `chrome_act` makes. The scope resolves in the TOP document and walks no shadow roots (a `css=` ACT does both), so the extension's own no-match names those two limits; the backend appends nothing, since it cannot tell that miss from a typo or a mid-navigation failure. A scoped read reports the controls in its OWN subtree, so scoping to a static region says the REGION has none rather than making the page claim (#212 review round). Keeps what a text read loses: generated content, image alt text, aria-labels. Carries `http_status` (#187) from the document's own navigation timing entry, so a 4xx/5xx note needs no permission grant and rides a scoped read too. Each line carries the control's state after its name and value (#617, extension 0.31+): `[checked]`, `[checked=mixed]`, `[pressed]`/`[pressed=false]`, `[selected]`, `[expanded]`/`[collapsed]`, `[disabled]`, `[focused]`, `[required]`, `[readonly]`, `[invalid]`; only an ON state is marked apart from the two written both ways, so a checkbox, radio or switch with no marker is off, while a custom control that reports no state to the browser is unmarked either way. Against an older extension the read (single or as a batch step) adds a note that it marks no state and an unmarked control proves nothing. |
| `chrome_read_text` | `(tab_id, selector?, max_chars?, extraction_prompt?)` | Visible text. With `extraction_prompt`, the user's background model returns only what was asked and the raw page never enters context (with none set, an `[Error]` says to read without it); the `[Extracted by ...]` attribution grows an output-limit clause when that model was cut mid-answer (#198, the shared `extraction_attribution` spelling that `fetch_url_nymeria` and `file_read` also render), and a `[Read cap]` note surfaces the extension's own wire-cap cut, which the backend previously never read. Root document only, and its own DOM: iframes are `chrome_read_page`'s job, and open shadow roots are reachable by a `css=` act but not yet by this read, an asymmetry the selector-miss error names until the alignment pass closes it. Read in the isolated world, and a read that FAILED says so instead of reporting a page with no text. It reads TEXT NODES, so content DRAWN rather than written (icon glyphs, rating stars, status pills, a chess figurine) is absent with no gap left behind: a note counts the generated-content nodes it could not carry and routes to `chrome_read_page` (#190; generated content only, because counting images measured 267 on one Wikipedia article while this count measured 0 on ordinary prose pages). A comma-separated selector list says which candidate answered (#193: the defensive multi-selector read is the ordinary shape against an SPA whose class names move, and it decides which container the loss count describes; silent when one selector was passed or when the element satisfied all of them, since neither narrows anything), and a selector matching several gets the tree read's own count sentence from the shared composer. `chrome_read_page` reports the same identity for a scope selector, from `selectorIdentity.ts` shared by both readers. A 4xx/5xx document gets the same `http_status` note as the tree read, on the extraction branch too (where the raw text never reaches the caller) and on the EMPTY branch, since a document with a status and no body is exactly where an unannotated "no visible text" misleads most. |
| `chrome_find` | `(tab_id, query)` | Semantic element search over the accessibility tree, returning refs. Reaches offscreen elements; does NOT see `display:none` ones (use a `css=` ref for those). Also blind to click-handler divs with no role/tabindex/ARIA (no role means the interactive tree view drops them and NO detail level mints them a ref, so no phrasing finds them and a page read refs them no better); the miss note names that class and the route that works, a `css=` or coordinate act confirmed by the click's `hit` field (#189, characterised on the roleless-div fixture). Returns "no matches", not an error. The matcher is the user's background model. With none set, or when its call fails (the model's error then follows the result), the search still runs, by words instead of meaning (#622): controls are ranked by how many of the query's words their line carries (role, name, state; filler words dropped; the first 16 distinct words read; lines with half or fewer of the best line's words dropped), at most 20 listed with "the first 20 of N" when more qualified, fenced as page text under a `[Lexical match: ...]` label that says an absence is weak evidence. A candidate is a node whose line ENDS in a ref, where the extension writes one, so a ref-shaped run inside a heading's name is never listed, and document roots are left out (they scroll, they are not controls); the model-backed branch checks returned refs against the same set. When the matcher was cut at its output limit, both branches say the list may be incomplete and a miss is not evidence of absence (#198). |
| `chrome_act` | `(tab_id, action, ref?, value?, wait_for_text?, wait_for_url?, wait_for_ref?, frame?, ...)` | One action: click/double_click/right_click/hover/fill/select/check/uncheck/type/key/scroll/scroll_to/drag/upload/wait. `frame` (#623, extension 0.39) resolves the call's `css=`/`xpath=` targets inside the one frame whose URL contains that text (see "Frame scope" below). `wait_for_*`/`timeout_ms` are honoured on EVERY action (#168): the call returns when the condition holds, or reports `found: false` without failing the delivered action. The text condition is an exact case-sensitive substring, and a missed one reports what IS there (#196): `page_text_excerpt` (bounded, root document) plus `found_case_insensitive: true` when only the casing missed. The extension also honours the wire time budget (#162): a slow page can no longer ride a multi-dispatch gesture into a payload-less transport timeout. A `type` or multi-click stops at a character/click boundary and returns early with `budget_exhausted` and exact progress; a drag never aborts mid-gesture, it drops the glide and marks `drag_degraded`; waits and settles clamp to the remaining clock and mark `budget_clamped` when the clamp mattered; overruns after delivery just cheapen verification, never fail the action. A coordinate act is gated against the viewport the tab's last capture answered in (#191): a mismatch refuses with `viewport_changed` naming both sizes (re-capture and re-aim) rather than clicking a point that moved; refusals that TEACH a coordinate clear the stamp, since their point comes from live geometry. `action="wait"` with `hold_ms` is a FIXED pause (#620, extension 0.35+): exactly that long, at most 10000 ms, no condition and no `timeout_ms` (each refused before dispatch, as is `hold_ms` on any other action), for a page that is quiet while it works, where a bare wait returns at the first quiet moment (about 250 ms). The result carries `held_ms`; a pause the budget cuts short fails instead of letting the next step run early, and a result that shows an older extension ignored the argument (a success without `held_ms`, or an ordinary `condition: "settle"` wait, passed or failed) gets a note that the call did not pause. An undelivered act whose result also carries `target_invisible: true` points at the target before the tab (#629, extension 0.34+): the error names the hidden twin and says to try the visible control first, and the tab is not marked as swallowing input on that evidence alone. A `check`/`uncheck` on a NATIVE checkbox or radio whose click point is covered is toggled by KEYBOARD rather than refused (#621, extension 0.36+): the control is focused and sent a trusted Space, the state read-back decides, and the result carries `keyboard_fallback: true` with `intercepted_by` (the usual cover is the control's own styled label, but a real overlay is named the same way and is still up afterwards). No key goes in unless the control itself holds focus, nothing is forced, and a failed attempt says how it ended in `keyboard_tried`: `unfocusable` and `budget` sent no key (`input: "none"`), while `unchanged`, `strayed` (focus moved during the key) and `unknown` (the state could not be read back) did send one (`input: "trusted"`), so the page is re-read before any retry. From extension 0.37 the keyboard route also covers custom ARIA controls and a control hidden with `pointer-events: none` under its label (#707), and a refusal teaches a coordinate only where the root session can reach it, never for a frame nested inside a cross-origin one (#708). A verified keyboard toggle suppresses the invisible-target note, since the read-back already proved the change. `check`/`uncheck` also say whether their input ARRIVED (#710, extension 0.38+): they arm the delivery probe at the moment a click or the keyboard route's Space goes in, so `input_delivered` rides their results. A custom control whose click never reached the page fails as undelivered input (recover the tab) instead of `state_unchanged` (try another gesture), a dropped Space likewise, and a real input set directly after a dropped click stays a success but carries `input_delivered: "no"`, `synthetic_reason: "the real click never reached the page"` and an `[Input dropped: ...]` note, because the next click on that tab is likely to fail too. A Space sent while focus had left the control is never judged undelivered, and a control read in the asked state is never failed by the probe. `check`/`uncheck` judge a control by the state it REPORTS (#706, extension 0.37+): the `checked` property of a real checkbox or radio, otherwise the browser's own accessibility reading (`checked` or `pressed`, the same one behind the `[checked]`/`[pressed]` markers), so ARIA checkboxes, switches, checkable menu items and toggle buttons are set idempotently and a control already in the asked state gets no input. Before it every target was read as a native input, and a check on a ticked ARIA box clicked it OFF and reported success. Refused before any input, each named outside the fence: an element that reports no state (`no_checked_state`), a state read that failed (`state_unread`), `uncheck` on a selected radio (`radio_uncheck`), a custom control with no position to click (`no_position`). A custom control whose click did not move its state fails with `state_unchanged: true` and nothing forced (only a real input is ever set directly); when the page navigated with the click or the control stopped reporting a state (a checkable menu item whose menu closed) the call SUCCEEDS with `state_unverified` and no `checked`, and a `[State not verified: ...]` note says the outcome is unknown. A `mixed` control gets one extra press when the first lands on the other state (`presses: 2`). The keyboard route goes only where a keyboard user could (`keyboard_tried: "not_focusable"` for a control outside the tab order, distinct from `unfocusable`, where something else holds focus), a coordinate taught after a key went in is measured after it (an unanswered Space scrolls the page), and a pointer-events refusal that sent a key carries `pointer_events_none: true` in place of `refused`. Every check result from 0.37 on carries `check_reads_state: true`; a successful check without it gets a note (single call or batch step) that the ok is not evidence on a custom control. Several calls for one tab in one step run in listed order (#704, see "Same-turn execution order"). |
| `chrome_screenshot` | `(tab_id, full_page=False)` | `content_and_artifact` image the model can see, plus the viewport size, device scale and scroll offset needed to turn a pixel into a `coordinate`. A region capture also carries a `[Frame]` line (#194) naming the viewport CSS box that image covers, already composed (the clip origin is DOCUMENT space and `chrome_act` is not), read by relative position across the image so that no downscale in transit can invalidate it; withheld when the geometry cannot be trusted, most often a capture that reached off screen and reflowed the page it would be measured against (that withhold names which way and roughly how far the box overhangs, #237). Since #231 the wire clip folds page zoom in, so a zoomed capture is aimed right and earns its frame, which names the zoom it folded (#237); only a capture whose zoom was unreadable or whose fold claim disagrees with the page zoom stays frameless, with the cause stated. |
| `chrome_batch` | `(tab_id, actions, continue_on_url_change=False)` | Several wire commands in one round trip. Steps are limited to ordinary page work by an allowlist; the diagnostic and escape-hatch tools are single calls only. A batched act's unmet wait condition gates the remainder; the budget is sized from the actions, and a batch declaring unfittable waits is refused up front (as is one over 20 actions). Mid-run, the steps share one clock: the batch stops between steps, naming the budget, rather than start a step it cannot run honestly. A batched `action="upload"` resolves its `path` like the single call; an unloadable or missing path refuses the whole batch, and uploads are capped at 10MB in aggregate. A `screenshot` step is saved to the workspace like a `chrome_screenshot` capture and reported on a `[Step N screenshot]` line with the same geometry lines; the tool returns an artifact, so the LAST screenshot step is shown to the model and earlier ones are named by their saved path (#626: before 2026-12-13 the step returned its PNG as base64 text). A step that navigates stops the batch before a later screenshot runs unless `continue_on_url_change` is set. A step `{"type": "act", "args": {"action": "wait", "hold_ms": N}}` pauses between steps (#620); the pause counts toward the batch's declared waiting, a pause step that breaks the single call's rules refuses the whole batch before any step runs, and on an extension that ignored it the result names the steps that did not pause. |
| `chrome_console` | `(tab_id, only_errors=True, limit=50, clear=False)` | Console messages and uncaught exceptions. Carries the same capture-gap flags as `chrome_network` since the #183 rider (its silence had the identical ambiguity, unflagged). Messages are whole here; the `console_errors` digest in an act result is cut (#618). A logged object arrives as the browser's short description (`Object`, `Array(3)`), never its contents. |
| `chrome_network` | `(tab_id, url_pattern?, only_failures=False, limit=50)` | The request log with status codes, captured whenever the tab is being driven. Capture is not continuous, and both gaps are flagged rather than left as silence: a read that itself attached the tab says capture just started, and one after an idle release says capture had lapsed, with `capture_gap_ms` saying how long went unwatched (#183; absent when unknown, e.g. after a worker recycle), so neither empty answer reads as "this page made no requests". `limit` is the newest N (0 returns none, in `chrome_console` too; 200 are buffered per tab). Request URLs here and in `failed_requests` show the VALUES of credential-bearing parameters (`SynoToken`, `access_token`, `code`, `sig`, `X-Amz-Signature`, `key` and the like, in the query or a fragment written the same way, plus a userinfo password) as `***`, in the result and in its spill file; names and the rest of the URL are untouched, and page or navigation `url` fields are never masked (#628, `tools/chrome_browser.py::mask_url_secrets`). |
| `chrome_dialog` | `(tab_id, action, prompt_text?)` | Answer the JS dialog standing on a tab being driven (#169). The extension owns `Page` for the life of each attach, so dialogs raised while driving are held for the agent: alerts auto-acknowledged and reported, confirm/prompt/beforeunload standing with a named message and a grace deadline, dismissed automatically if nobody answers. Cannot answer a dialog raised while no command was driving the tab (ownership is not retroactive; measured). |
| `chrome_health` | `(tab_id?)` | One side-effect-free read answering "is this tab healthy". Called with NO tab_id it is a CONNECTION PROBE (#223) answered from backend records with nothing dispatched: whether an extension stream is subscribed, the announced build and its age, the disconnect age with a recycle-window hint, and a `browsers` roster with each browser's `kind` (`server`/`desktop`); the not-connected notes are kind- and install-aware (a down server browser is pointed at `nymeria browser status`, the user's own Chrome at its popup, an install with nothing known at both ways to get a browser); the result states it proves subscription, never execution (an API restart wipes the in-process record, so a probe right after a deploy honestly reads unknown until the extension resubscribes). With a tab_id (#188, the QA operator's top ask): which extension build EXECUTED the command (#216; when the build is too old to report it, a note falls back to the version announced at the last SSE subscribe and says that is the weaker claim), the tab itself, attach/capture state and buffer counts with the lapse duration, standing/recently-resolved dialogs and intercepted file choosers, in-flight or failed navigation, last main-frame HTTP status (grant-gated; absent means unknown), held/minted refs, when the tab was last driven, and the delivery-evidence pair: `input_swallowed`, the last action whose trusted input was provably discarded (suppression has no readable flag, so this is observed evidence, cleared when input provably flows again), and its positive twin `input_ok` (#202), the last PROVEN delivery with age, action, the URL it was proven under, and `on_current_url` judging DOCUMENT identity (true = same URL and no page load committed since the proof; false is common and usually good news, a navigating click proven on the page it was sent from; omitted across a worker recycle, where identity is unknowable). Normally at most one of the pair appears. Local reads only: it never attaches, and it answers under a standing dialog or a hung renderer. `worker_recycled_since_drive` discloses when an MV3 recycle reset the worker-scoped facts (refs survive, #179). |
| `chrome_cdp` | `(tab_id, method, params?)` | Raw DevTools Protocol, classified SENSITIVE (a kit activation warns) and taught as LAST RESORT. A method denylist, enforced backend-side and mirrored in the extension, refuses the one-call credential reads (cookies, site storage), the page-context script-execution routes (including `Page.reload`, whose script parameter injects into every frame: reload with `chrome_tabs`), and the wedge enables (`Fetch`/`Debugger`, which nothing consumes, and `Page.enable`, whose ownership the extension already holds with an answering policy); everything else (Emulation, DOM, CSS, Tracing...) goes through, fenced like every other JSON result. |
| `chrome_reload_extension` | `()` | Dev-loop helper: the extension reloads its own code from disk (`chrome.runtime.reload()`), replacing the manual refresh click at chrome://extensions after a pull+rebuild. Acks first (reporting `version_before`), reloads ~2.5s later, then the tool waits (bounded) for the reloaded worker's resubscribe and appends `version_after` (the extension announces its manifest version when subscribing), closing the deploy-verification loop; a missing reconnect is reported honestly instead. The wait keys on the reloaded browser's OWN stream, so another connected browser's routine resubscribe never passes as this one's return. Driven tabs are released and in-flight commands lost, so it runs alone, never in a batch. A build that fails to load strands the extension until a manual reload. |
| `chrome_target` | `(browser?)` | Which browser this thread drives, and the per-thread switch. No arguments: the current resolution and the full roster (label, id, kind, connected state, version); kind is `server` (the headless server browser beside the backend) or `desktop` (the user's own Chrome) and never decides routing. With `browser` (a label, id, or unique fragment): sets THIS THREAD's target; `"clear"` removes the override. Switches are narrated to the user by instruction, tab ids do not survive one (the first tab-addressed call after a switch is refused once, naming the switch), and a switch is refused while a login handoff is live on the thread. The account-wide default is user-only (`/browser default`; the agent surface is refused there). |
| `chrome_browsers` | `(action?, browser?, label?)` | Fleet management, distinct from `chrome_target`'s per-thread routing by design (one mental model each). `action="list"` (default): every browser known this process, connected or not, with label, id, kind (`server`/`desktop`), state, version, ages, plus the account default. `action="rename"`: name (or, with `label` omitted, unname) one browser so rosters and refusals read as "desktop"/"rig" instead of raw ids; labels are display names over the stored ids, so renaming never moves any thread's target. This is the agent's first-class labels surface: `/browser rename` is the human twin over the same writer, and no browser capability depends on the slash_command fallback tool. |

**Dialogs and the file chooser (#169):** `Page` is enabled on every debugger
attach, deliberately. Dialogs raised while the agent drives are answered by
policy (see `chrome_dialog` above); a blocked navigation fails fast naming its
"Leave site?" instead of reporting success; an agent-commanded tab close
accepts its own beforeunload so close always clears the tab; and
`Page.setInterceptFileChooserDialog` is armed per attach, so no OS file
chooser can open in a driven tab: the act that would have opened one fails,
pointing to `action="upload"`. Interception is page-wide while armed, so the
user's own "Choose File" click in that tab is swallowed while the debugger
session is held (see the session lifetime below); accepted, and taught in
the kit's SKILL.md.

**Architecture:** each tool registers a future with `BrowserCommandCoordinator`
(`bcmd_<token>`), publishes a `browser_command` autonomous event on
`/autonomous/stream`, and awaits it; the extension executes it and POSTs to
`/browser-commands/{id}/result`. Single-process: the future lives in the API
process, so multi-worker would need Redis fan-out. `POST /threads/{id}/stop`
cascades, snapping awaiting tools back with `status="aborted"` rather than
waiting out the timeout; orphans are swept at `ORPHAN_TTL_SECONDS` (90s), and
every tool's own wait is derived from that constant so no command can be
reported orphaned while the extension is still working on it.

**Single-browser routing (the #282 fix):** several browsers can run the
extension on one account (the server browser, a desktop Chrome, another
machine), each with a persistent per-profile client id, and every command
routes to exactly ONE of them. Each roster row carries a `kind` announced on
the stream connect (`client_kind`: `server` or `desktop`, default `desktop`;
`core/chrome_subscribers.py`), and a `client_label` seeds the browser's
label once (a user rename always wins). Kind is information for rosters,
refusals and the kit's guidance, never a routing input. The no-browser
refusals are kind- and install-aware: a known server browser (a roster row
of kind `server`, or `SERVER_BROWSER_HOME` set AND the asking account is the
rig's own, since no other account can route to it) is pointed at `nymeria
browser status` / `nymeria browser service restart`, never at a popup it
does not have; a desktop browser keeps the popup advice; with nothing known
both ways to get a browser are named (`nymeria browser install`, or the
extension in the user's own Chrome). Resolution (`core/browser_targets.py`):
`ThreadConfig.browser_target` > the account default
(`UserProfile.preferences['browser']['default_target']`, user-set via
`/browser default`) > auto when exactly one browser is connected; with
several connected and nothing chosen, dispatch refuses with the roster
instead of guessing. Delivery is enforced per-subscriber in the SSE
generator (an internal `_target_client_id` stamp, stripped from the wire,
matched against each stream's client id, correct across the Redis relay),
and the result endpoint ignores a POST whose `X-Nymeria-Client-Id` is not
the command's target, so a stale second instance can neither execute nor
resolve a command (double execution and non-deterministic tab namespaces
were measured live before this). A configured-but-offline target fails
naming itself and listing the connected alternatives, never falling back
silently; the tab-free `chrome_health` probe lists the whole roster; labels
and the fleet view are `chrome_browsers` for the agent, `/browser
rename` and `/browser list` for the human, over the same state.
Login handoffs pin to the browser they started on: the operator's
keystrokes and the session's ended-announce stop command are stamped for
that browser alone, and retargeting the session's thread (or the account
default) mid-login is refused.

**Per-tab drive leases:** one thread drives one tab at a time
(`core/browser_drive_leases.py`). Every tab-addressed dispatch claims (or
refreshes) the tab for its thread, and the tab a command hands back (create,
switch) is leased to that thread on arrival; a dispatch against a tab
another thread holds refuses fast, naming the holder, with nothing sent.
Leases end at the holder's turn end or after the 120s idle TTL, matched to
the extension's own detach linger.

**Session lifetime (#191):** the extension holds the tab's debugger attach
(Chrome's "being debugged" banner) across the agent's think-pauses instead
of detaching after a 10s idle, because each detach/re-attach reflowed the
page ~56px and silently invalidated coordinates aimed from earlier
captures. Two layers: a renewable hold in the extension (the safety net,
~2 min after the last command), plus a `browser_session_release` autonomous
event the backend publishes at the turn-end DONE seam
(`core/browser_command_coordinator.release_browser_session`, called from
`core/agent.py`'s observe fire points) for any turn that dispatched a
browser command, which drops idle holds the moment the agent answers. The
release is stamped for each browser the turn actually drove, and it is
SUPPRESSED for a browser where another thread still holds live drive
leases (the extension drops idle holds per-browser, so publishing would
release that thread's tabs mid-task); the suppressed browser falls back to
the hold's own timeout. A
lost release degrades to the hold's timeout, never a stuck banner. The
VIEWPORT staleness class is closed on the extension side (DOM staleness at
an unchanged viewport remains the agent's own re-read discipline): each capture
stamps the viewport it answered in, and a coordinate act whose live
viewport no longer matches refuses with `viewport_changed` naming both
sizes, instead of clicking the neighbour and reporting success.

**Interaction fidelity:** input is dispatched as trusted browser-level CDP
events, not page-synthesized ones, because sites that matter (payment, anti-bot)
ignore `isTrusted: false`. Before clicking or toggling, the extension hit-tests
the point and REFUSES if an overlay covers the target, naming the blocker;
those probes run in an isolated world the page cannot patch (next section).
Input targeting a cross-origin iframe dispatches on that FRAME's own CDP
session with frame-local coordinates, and the delivery probe arms there too,
so an in-frame silent no-op fails honestly instead of reporting a trusted
success into the void (ref-less type/key follow focus into the frame the same
way). Coordinate acts whose point lands on a cross-origin iframe's owner
element refuse up front, as do drags between two frames: page coordinates
cannot be composed into another process's frame, and the refusal points at
the frame's own refs. Where a
trusted path is impossible (native `<select>` popups, file uploads, elements
with no layout box) the result reports `input: "synthetic"` and why; a ref
whose mint role is a document-level container says the real thing outright
("nothing specific was clicked", #202) instead of the generic
hidden-or-zero-size text. Synthetic fallbacks never write delivery proof.

**Actionability (act-time):** the connectedness probe every `@ref` act
already spent now answers five more questions from the SAME call, so a
control the browser will not act on is named instead of misdiagnosed. A
`:disabled` target refuses the verbs that enter input or activate it
(`refused: "disabled"`); a read-only text field refuses fill/type
(`refused: "readonly"`, decided after the focus, because the commonest
read-only field unlocks in its own focus handler); a target whose computed
`pointer-events` is `none` refuses naming that (`refused:
"pointer_events_none"`) rather than blaming the element behind it, and hands
back the coordinate, since that element is often the target's own label
where a deliberate click still works. All three refuse BEFORE dispatch with
`input: "none"`, and each renders one sentence outside the untrusted fence
from a whitelist. An invisible target is ANNOTATED, never refused
(`target_invisible: true` plus a caution note): a transparent element that
still wins the hit test is usually the deliberate target, which is how
custom pickers and checkboxes are built. Every gate refuses on an explicit
answer only, so an unanswerable probe proceeds. Because the facts ride the
ref-resolution call, they cover `@eN` refs; a `css=`/`xpath=` target is not
probed and behaves as before.

**Verification:** every `chrome_act` returns a verification payload, not an
acknowledgement: the URL and whether it changed, whether the target survived,
what has focus, the field's previous value, console errors and failed requests
caused by the action, and whether the page settled. `console_errors` is a
digest (#618, extension 0.32+): at most five distinct messages, each cut at
400 characters with `text_chars` giving the full length, repeats collapsed
into one entry with `count`, `console_errors_total` when more were raised,
and the verdict fields are emitted ahead of the diagnostics so a noisy page
cannot push them past the result cap. Delivery itself is a
diagnosis, not a bit (#176): `input_events` counts trusted events by type (a
press that never composed into a `click` is visible as such), and the click
family adds `default_prevented`, `click_target` (tag plus enclosing link URL)
and the `user_activation` state the input itself produced. Since #180 the
diagnosis is present as the norm, not by luck: the read outwaits the
deferred `defaultPrevented` sample in-page (deterministic on a surviving
document), and the probe streams its facts out at EVENT time over a
`Runtime.addBinding` channel scoped to its isolated world, so a NAVIGATING
click keeps the whole set through document teardown (best-effort: the
fastest teardowns can still lose `default_prevented`). The same probe's
MutationObserver, armed before dispatch and read after settle, yields
`dom_mutations`: how much the ACTED document (an in-frame ref's own frame
included) changed across the act, where ZERO is the strong
the-page-ignored-it signal (synchronous handler reactions are inside the
window; shadow-root reactions are not) and the key is absent wherever
nothing was measured (a navigating act, hover/scroll, an unarmable
document, a spent budget). A zero-mutation FILL is additionally marked
with a backend [Fill note] (#217): `fill` commits via `Input.insertText`,
one trusted input event and NO key events, so a keystroke-driven widget
(autocomplete, a dependent dropdown) can take the value and never react,
and `type` on the same ref is the route out. Console and network capture run over CDP (no
host permission needed), start at debugger attach, and cover cross-origin
frames too (#177): frame entries carry `frame: "<origin>"`, root entries
none, and the browser's own policy refusals (X-Frame-Options, CSP, mixed
content, CORS) land in the console buffer marked `browser: true`, so a
silently blocked in-frame action names its blocker in the act payload
itself. Replayed enable backlogs are deduplicated, and a console read that
cold-attaches the tab waits a beat for the backlog, so the first question
about capture has a real answer. `Network.enable` replays nothing, so the
network read has no backlog to wait for and owns its own two gaps instead:
capture is not continuous (the debugger is released after an idle linger),
so a read flags either `capture_started_now` (nothing was ever captured for
this tab) or `capture_resumed` (it lapsed since the last command and the gap
was not seen), each rendered as a note; a warm read (session already
attached when the read arrived) claims the good state positively instead of
by omission, `capture_active: true`, which is live-at-that-read, not a
continuity claim (#202, console and network both). The remaining honest gap: a frame's
load-time requests often precede capture reaching it and are absent from
`chrome_network` (its failures still surface as `browser: true` console
advisories). `failed_requests` entries carry
`same_origin` and the capped list ranks data-class failures ahead of
telemetry-shaped ones (Ping/Image/Media/Font), so a broken first-party POST
is never crowded out by analytics beacons; cross-origin cancels and
content-blocker kills with a healthy status are classified as routine noise
(#202) and, since #220, OMITTED from the list and summarised as
`failed_requests_benign_omitted` (`count`, the `hosts` involved, the `errors`
they failed with, and `hosts_omitted` when the host list is cut). That retires
the measured case of a single retail click carrying ~6,000 characters of
blocked ad pixels. The hosts and errors are load-bearing, not decoration: the
class keys on an EXACT origin compare, so a site's own `api.*` subdomain is
cross-origin to its `www`, and a first-party request canceled by the
navigation that triggered it can land in the summary; QA's words on the
count-only version were that it "says benign but never says why, so I have to
take the extension's word for it". A summary with no `failed_requests` beside
it means every failure in the window was that class; `chrome_network` reads
the same buffer unfiltered. The list itself is capped, and
`failed_requests_total` appears when the cap cut it. A DOWNLOAD is reported
as one (#627, extension 0.38): `downloads` lists what began downloading
while the call ran (`url` with token parameters masked, `suggested_filename`,
`state` of `in_progress` / `completed` / `canceled` / `unknown`, bytes,
`frame` for one an embedded frame started; `downloads_total` past five),
ahead of the diagnostics, with a `[Download: ...]` note outside the fence.
The page request Chrome cancels when it turns a link into a download used
to be the ONLY trace, listed as a same-origin failure, so an agent retried
(a second download) or reported the export failed; it is now marked
`download: true` in the buffer and left out of every failure list.
`chrome_navigate` to a file URL succeeds with `navigated: false` and
`downloads` when the browser session is attached, and `chrome_health` lists
a tab's last five downloads (its `navigation_error` says
`became_download: true` for the abort a download causes). The file stays in
the browser machine's Downloads folder with no path reported, a download a
link starts in a NEW tab is not seen, and waiting for one or handing the
file over is backlog #713. The payload also
carries frame ATTRIBUTION (#201): `resolved_frame` is the URL of the
subframe the target resolved into, read at dispatch time and distinct from
`focused` (a state read that hover and scroll_to never move, so it can name
the previous act's frame; resolved_frame is the field to believe). Absent
on a ref/selector act it means the root document; null (#203) means a
frame WAS located but its recorded URL is empty; coordinate acts stay
unknown; ref-less type/key claim the confirmed frame the keystrokes
entered, from CDP frame records only.

Scroll resolves its target too (#203): `action="scroll"` with a ref wheels
AT the element's visible point on the element's own session, scrolling the
pane UNDER it (inner panes, chat lists; unknown/stale refs refuse instead
of silently wheeling the root, and an entirely off-viewport ref refuses
because wheel input is positional), and the payload verifies the verb with
`scroll_moved` {dx, dy, scroller}: before/after offsets of the SAME
registered container and document scrollers, read in the probe world so a
page cannot script the numbers. The container's delta when it moved, else
the document's (a wheel at the end of a pane CHAINS to the page and is
named "document"); {0,0} is a MEASURED nothing-moved. Since #210 that
zero is WATCHED rather than sampled, on two live findings: a window that
is minimised, covered or backgrounded stops painting and answers with its
PRE-wheel offsets (QA measured three confident {0,0} payloads on a page
that had moved 500px), and a backgrounded tab HOLDS its wheels and flushes
them when it is shown again (QA measured 1500px landing at once, after the
three acts that sent it had answered; that is also why the copy tells the
agent never to resend a scroll reported `not_rendering`, since repeats
accumulate rather than replace). So the after-read waits for two
animation frames, and a page that has rendered but shows nothing gets a
second look 150ms later; only a zero pays that cost. A zero therefore
means at-rest, an unrendered page's zero is withheld with
`scroll_unmeasured` naming the reason (`over_frame` for any wheel that
lands where this read cannot watch, `not_rendering`, `no_frame`,
`read_failed`, `budget_spent`), and an unrendered page's DELTA still
reports, tagged `scroll_stale`, since offsets can only differ if something
scrolled. The wheel is dispatched in every one of those states, so the
copy tells the agent to re-READ rather than re-scroll.
Since #208 the pane under the point is
watched on EVERY route, coordinate wheels included, and a DOCUMENT ref (a
frame's `RootWebArea` line) scrolls: it wheels at the middle of that
frame's own viewport and measures what moved there, which is the only
verified way into a static in-frame pane, since such a pane mints no ref
and selectors never leave the root document. A rare `wheel_ack: "not_received"` beside a
successful scroll means Chrome mislaid the wheel's ack, not the wheel
(#207: a coalesced-away wheel never acks while its delta still lands, and
the desync is per-widget and permanent, so the ack is not load-bearing for
scroll; the extension latches the widget so later wheels cost milliseconds,
and the latch dies with the widget on navigation or close). It is not a
measurement signal either: gating the zero on it was tried for one
unreleased version and re-broke #207, since a latched widget loses acks
routinely while its offsets read perfectly well. Absence of the key means
the ack arrived. One measured asymmetry worth knowing:
root-session coordinate wheels DO route into cross-origin frames by
position (the browser composes wheels), the opposite of clicks, which only
the frame's own session can deliver.

**Probe isolation (#160):** every trust probe (geometry, hit test, frame
offsets, the file-input and covered-click guards, focus checks, value
read-backs, css=/xpath= resolution, the batch-gating wait condition, the
`chrome_read_text` page-text read) and the
one element handle every act runs through execute in an ISOLATED WORLD
(`Page.createIsolatedWorld`, one per CDP session: the page and each
out-of-process iframe), so a hostile page overriding
`getBoundingClientRect`/`elementFromPoint`/`querySelector` in its own world
can no longer steer a trusted click or rubber-stamp a guard. A probe that
cannot get a world NEVER re-runs in the main world: the load-bearing reads
(target resolution, frame offsets for cross-frame clicks) refuse with a
named infrastructure error, and the enrichment reads report their honest
degraded shape (an absent field, a kept fallback). The settle probe and the
focused-element label stay main-world by decision (a page faking those only
fails itself).

**Refs and frames:** `@eN` refs number MONOTONICALLY per tab (re-reads mint
new numbers and MERGE into the map, so held refs stay valid until a real
navigation; since v0.10.0 the MAP rides `chrome.storage.session` beside the
counter and hydrates on worker wake, so refs genuinely survive MV3 worker
recycles, the pause-to-talk-to-the-user gap included). Refs die on
navigation, and "navigation" includes pushState
path/query moves and hash-ROUTE changes (`#/cart`, `#!/inbox`); plain
`#anchor` moves do not bounce them. A stale ref returns a typed "re-read the
page" error rather than resolving into a different document, with the honest
split between "from before the last navigation" and "never minted". Refs
also carry their mint-time AX role+name, re-checked before every verb that
clicks, types into, toggles or activates an element: a live element whose
meaning changed since the read ("Confirm" relabeled "Delete", a re-render
reusing the node) refuses with was/now copy instead of firing. Names compare
digit-insensitively, so a counter or price ticking ("Cart (3)" to "Cart
(4)") does not refuse; `upload` is exempt (AX-hidden inputs are its everyday
target), and a label that genuinely rewords itself continuously is reachable
via `css=`. Iframes of BOTH classes are read: cross-origin iframes through
flattened auto-attach sessions, same-origin/same-process iframes through a
per-session `Page.getFrameTree` walk read per `frameId` (document order,
capped at 8 per document with an honest tail note), each as a labelled
section; their refs are frame-scoped because `backendNodeId` is a
process-global counter that collides across frames. Frame refs key on the
frame's STABLE frame token (target id == `Page.FrameId`, one token space),
not the ephemeral session: the debugger's idle detach (`DETACH_LINGER_MS`,
or the #191 turn-end release) kills every frame session between drives, so
session-keyed refs died mid-task
(measured live 2026-08-16), while token refs survive and are resolved at act
time (`locateFrame`) to a live session, or for a same-process frame to the
shared session plus a per-frame isolated world; input then dispatches at
browser-read page-space quads with a dispatch-space occlusion gate (a parent
overlay over the frame refuses by name instead of clicking it). A frame that
truly left the page refuses as `frame-gone` with re-read copy, and a scoped
re-read of a frame ref reads that frame's own tree.

**Frame scope (#623, extension 0.39):** a frame can also be named by its URL,
with no ref and so no earlier read. `frame="<text>"` on `chrome_read_page`
reads the one frame whose URL contains the text (its own document only;
frames nested inside it are named by their own URLs; `selector` then resolves
inside that frame, and an `@` ref cannot be combined with it). On `chrome_act`
it moves the call's `css=`/`xpath=` targets (`ref`, `to_ref`, `wait_for_ref`)
into that frame: the selector resolves in the frame's own isolated world on
the frame's own session, so dispatch, delivery verification and
`resolved_frame` behave as they do for a frame ref, and a same-origin frame
target also fetches its node id so the click stays trusted. `@` refs are
untouched, and a call with `frame` but no selector is refused before
dispatch. The text is matched, case-sensitively, against the URL a read
prints on the frame's `- iframe "<url>"` line and must pick out exactly ONE
frame: none or several is refused with the frame URLs listed (eight at most,
each cut at 160 characters), a whole URL beats a partial match, and frames
that share one URL are reachable only by ref. A `wait_for_ref` selector
re-resolves the frame on every poll, so a frame the action opens is covered;
a frame text that never settled on one frame (none matched, or several did)
ends as an unmet condition with `frame_miss` in the payload and a
`[Frame not found]` line outside the fence, after the action has already been
sent (only `ref` and `to_ref` are refused before dispatch). Both commands
stamp `frame_scope` (the matched URL, or null) on every result of a call that
carried `frame`, a thrown command and the dispatcher's own pre-read refusals
included. That key is how the backend detects an older extension, which
ignores the argument silently: a read without the key is refused rather than
returned as the whole page, and an act gets a `[Frame scope NOT applied]`
note outside the fence (batch steps included). Frame URLs are page-chosen, so
they are quoted as string literals in refusals and a failed frame-scoped read
is rendered inside the fence like a failed act. `chrome_batch` steps pass
`frame` through unchanged; a batch refuses up front a `frame` that is not
text, one on a step type that cannot be scoped, and one with nothing to
scope. Not covered yet:
`chrome_read_text`, `chrome_screenshot` region selectors and `chrome_find`
still resolve in the top document. Reads also carry honesty
notes rendered outside the fence from booleans and whitelisted counts only:
a `[View constraint]` line when a visible modal dialog, aria-modal dialog,
or fullscreen element prunes the AX tree (a sparse read means blocked, not
empty), a `[Frames: ...]` coverage line that hedges when the character cap
cut the tail, and a hidden-nodes count (aria-hidden, inert, modal pruning).

**Untrusted content:** every result derived from a page is returned inside an
`<untrusted_page_content>` fence, with the closing marker neutralized in the
body so page content cannot end the fence and continue as trusted narration.
The neutralizer matches the separator variants too (`< /untrusted...`, embedded
zero-width characters), not just the literal marker. The fence is uniform
because the provenance rule is uniform: a tab title, a console message, a
request URL and an `aria-label` echoed back in an act verification are all
strings the page chose. Oversized text is capped for the model at a line
boundary and spilled to the thread's command dir, with the `file_read` pointer
emitted OUTSIDE the fence so a page cannot forge one.

**Validated live** (2026-08-11, headless): the full rendezvous, trusted input
on real forms, cross-origin iframe reads, the fence holding against forged
closing markers, and the kit's contract stopping an agent at a payment button
even when the user's own wording pushed it forward.

**Security posture:** this surface composes the agent's untrusted-content
exposure with authenticated access to every site the user is signed in to,
which is a materially larger blast radius than the session-free `browser_*`
tools (audit G7). Prompt injection remains out of scope per `SECURITY.md` §3.2, and
nothing here is a control in that document's sense: §2.8 states that the system
prompt "does not rely on in-prompt provenance framing as a control", and these
measures are guidance that shapes the default path, not enforcement. What v1
ships is three layers of it, deliberately carried on different rails so no
single binding mistake removes them all:

1. **The fence**, on every page-derived tool RESULT, so it arrives however the
   tool was reached.
2. **The action contract** (confirm before anything irreversible; never enter
   payment card, bank, ID or password data; no account creation, unprompted
   SSO consent, or CAPTCHA solving), on the `chrome_act` and `chrome_batch`
   SCHEMAS. It lived only in the kit until a live test showed the ordinary
   discovery path (`tool_search` then `tool_manage`) binds the tools
   individually and leaves the kit behind, so an agent got the user's real
   browser with the fence and none of the contract.
3. **An injection detector** that names injection-shaped passages in a heads-up
   outside the fence. It is deliberately monotone: it can add suspicion and
   never remove it, and it never reports a page as clean. A likelihood score
   would invert the failure mode, since the dangerous page is exactly the one
   crafted to score low, and grading pages would hand an attacker a checkable
   oracle plus teach the model to relax on everything that scores well.

Gated controls (domain pre-authorization, a `ui_prompt` confirmation gate, an
origin allowlist) are designed but deliberately not built yet.


---

### Outlook Tools (28)

The usual way to reach these is the default-on `email-management` Skill Kit,
which offers `outlook-mail` (read, search, draft, send, triage: 20 tools) and
`outlook-organize` (folders, rules, categories, automatic replies: 12 tools);
see `skills.md`, "Kit families". The tools stay ordinary catalog tools, and
every description stands alone for the paths that never load a kit.

Available as **optional tools** for per-thread enabling; the tool group `outlook_organize` carries the organising half. Defined in `tools/outlook_email.py` (16 mail tools), `tools/outlook_attachments.py` (1 inbound tool plus the outbound attachment helpers) and `tools/outlook_organize.py` (11 organising tools), all over the shared Graph layer `tools/outlook_graph.py` (token acquisition and refresh, mailbox rewriting, `$batch`, folder resolution, multi-target resolution).
Microsoft tokens land in the credential vault as `kind=oauth_token` via the unified `request_credential(provider="outlook", kind="oauth")` flow; legacy file caches at `data/auth_tokens/<user_id>/microsoft.json` are still consulted as a read-only fallback for backwards compatibility.

**Authentication:**

The agent connects Outlook by calling `request_credential(provider="outlook", kind="oauth")`. Outlook supports both `auth_code` (browser redirect, default when `NYMERIA_PUBLIC_URL` is set) and `device_code` (RFC 8628 short code, used automatically when `NYMERIA_PUBLIC_URL` is unset). The app is `MICROSOFT_MCP_CLIENT_ID` (a public Microsoft sample client when unset) on the `/common` authority, or on the tenant in `MICROSOFT_TENANT_ID` (needed for a single-tenant registration). To disconnect an Outlook account the user removes the credential from Settings → Connections or the agent calls `auth_cleanup(operation="disable", credential_id=...)`.

Token refresh requests the scopes stored on the credential (`metadata.scopes`), so a refreshed token keeps the consent it was granted rather than narrowing to a fixed list. The scope set (`OUTLOOK_SCOPES` in `config/oauth_providers.py`) now includes `MailboxSettings.ReadWrite` (categories, rules, auto-reply, Focused overrides), `Mail.ReadWrite.Shared` and `Mail.Send.Shared` (shared mailboxes). An account connected before those scopes were added has to be re-consented (run `request_credential` again for it) before the tools that need them work; each such tool checks the credential's scopes first and returns a `[Error]` naming the missing scope and the re-consent step instead of a raw Graph 403. A credential with no recorded scope list is treated as unrestricted (legacy rows).

**Account selection:** every tool takes an optional `account_id`. Omitted, the account bound to the calling thread is used (`auth_bindings(operation="bind", target_type="thread", target_id=<thread id>)` on the vault row), else the only connected account; with several connected and none bound, the call fails and lists them rather than guessing. `OUTLOOK_DEFAULT_ACCOUNT_ID` still selects among unbound accounts. Mechanics: [`credentials.md`](credentials.md), "Which account a call uses".

**Shared mailboxes:** every tool also takes `mailbox`, a UPN or address such as `sales@example.com`. Omitted, calls run against the signed-in account's own mailbox (`/me`); given, they run against `/users/{mailbox}` with the account's delegated access (the account must have been granted access to that mailbox in Exchange, and the credential needs the `.Shared` scopes above). `account_id` picks WHOSE token is used; `mailbox` picks WHICH mailbox it is used on. `mailbox` must be a plain address (it becomes a URL path segment); anything else is refused before a token is touched. Sending from a shared mailbox is additionally gated on `Mail.Send.Shared` plus `Mail.ReadWrite.Shared` (every send composes a draft in that mailbox first).

**Multi-target writes:** `outlook_delete_email`, `outlook_mark_email`, `outlook_move_email`, `outlook_set_category` and `outlook_flag_email` accept one `email_id`, a comma-separated `email_ids` list, or a `conversation_id` (every message of that conversation in the mailbox, up to 50). Batched through Graph `$batch`; the result line is `[Success]: N messages <verb>.`, `[Partial]: ...` with the failed ids and reasons, or `[Error]` when nothing succeeded.

**Folders:** every `folder`/`parent` argument goes through `resolve_folder` in `outlook_graph.py`: an everyday alias (`inbox`, `sent`, `trash`, `spam`...), a folder id, a display name or slash path walked from the mailbox root, or a hidden system folder's Graph well-known name (`SYSTEM_FOLDER_ALIASES`: `recoverableitemsroot`/`deletions`/`purges`/`versions`, `syncissues`, `conflicts`, `searchfolders`, `msgfolderroot`, the `archive*` online-archive roots; spaces, underscores and hyphens ignored, so `Recoverable Items/Purges` also works). A system name is tried only when the root has no folder of that display name, so a user's own `Conflicts` folder is never shadowed; then it goes to Graph by name and Graph decides access (a delegated shared mailbox may still refuse). They are READ-ONLY on the tool side: list, search, sync and `outlook_list_folders(parent=...)` accept them, while every write target (`outlook_move_email` destination, `outlook_manage_folder` create/rename/delete, an inbox rule's `moveToFolder`) refuses them by name (a raw folder id still passes through, as every id does), because filing mail into the dumpster hides it from every client (shipped/02, 2026-12-07).

**Send receipts:** `outlook_send_email`, `outlook_reply_email`, `outlook_forward_email` and `outlook_send_draft` all go draft, attach, send (never Graph's one-shot `sendMail` / `reply` / `forward` actions, which return no body), so every receipt carries the message's RFC 2822 `Message-ID` (minted when the draft is created, kept by the Sent Items copy). After the send the tool looks for that copy with a `$filter` on `internetMessageId` in Sent Items (a folder query, no search-index lag; 3 attempts about a second apart) and the receipt reads `Confirmed in Sent Items (ID: ..., Message-ID: ...)` or, honestly, that the copy has not landed yet with the re-check to run: `outlook_search_emails(internet_message_id="<...>")`, which names the folder each copy is in. A failed send names the draft left in Drafts. Graph refuses `$filter` and `$orderby` alongside `$search`, so a search's `days_back` and `category` ride inside the KQL instead (shipped/02, 2026-10-31).

**Throttling:** Graph allows four concurrent requests per app and mailbox, and an unordered `$batch` already uses all four, so parallel tool calls on one mailbox draw `429 ApplicationThrottled` (`MailboxConcurrency`). `outlook_graph.graph_request` and `graph_batch` wait out a 429 (and a 503/504 that names a `Retry-After`) and retry, at most twice within 10 seconds of total waiting; a batch re-sends only its throttled items. A call still throttled after that returns an error saying it did NOT run and is not an empty result. A 503/504 is replayed only for a read (a write such as `/send` may already have run). The `outlook_email` trigger source's message listing and attachment download and the `email_outlook` notify channel make their own HTTP calls and do not retry (#616); the source's tagging goes through `graph_request` and does.

**Replies and forwards:** plain text written above an HTML original becomes `<p>`/`<br>` markup (classic Outlook and Exchange's text conversion both ignore `white-space` CSS, which once flattened a list into one paragraph). The create call sends `Prefer: outlook.timezone` with the signed-in account's mailbox zone, so Graph writes the quoted "Sent:" line in that zone rather than UTC (shared mailboxes use the signed-in account's zone too).

**Mail tools:**

| Tool | Signature | Description |
|------|-----------|-------------|
| `outlook_list_emails` | `(account_id?, limit=10, folder="inbox", unread_only=False, sender?, days_back=0, categories?, flagged?, importance?, focused="any", has_attachments=False, page=1, mailbox?)` | List emails newest first with state tags (`[unread]`, `[flagged]`, `[high]`, `[other]`, `[draft]`), categories and conversation id. Server-side filters: sender (address or partial name), age, categories (any of), flagged, importance, Focused/Other, attachments. `page` walks older mail; "More may follow" marks a full page. Limit max 50. |
| `outlook_get_email` | `(email_id?, email_ids?, account_id?, include_headers=False, mailbox?)` | Full email: recipients, state, categories, flag, Message-ID, body, attachment metadata. Batch via comma-separated IDs. A body over 8000 characters shows its first 8000 and a `[Body truncated: showing N of M characters ...]` marker naming a workspace file (`threads/<id>/fetched/mail-*.txt`) that holds the whole body; without a writable thread workspace the marker says the rest is not shown. `include_headers` adds the triage-relevant internet headers (List-Unsubscribe, Precedence, Auto-Submitted, In-Reply-To, References, Return-Path, Authentication-Results). |
| `outlook_get_conversation` | `(conversation_id, include_bodies=False, limit=25, account_id?, mailbox?)` | Every message in a conversation across all folders, oldest first (bodies capped at 4000 characters each, saved whole to a workspace file when cut), with a `(you)` marker on the owner's messages and a verdict line: "you replied last, awaiting their reply" or "they spoke last, awaiting your reply". |
| `outlook_sync_changes` | `(folder="inbox", cursor?, max_changes=100, since_days=7, account_id?, mailbox?)` | Delta sync for a folder: the first call returns the last `since_days` of mail and a cursor; later calls with that cursor return only what arrived, changed (read state, flag, categories, folder) or was removed since, split into new / changed / removed lists, plus the next cursor. Cursors are per folder and per mailbox, and `since_days` scopes a cursor for its whole life (mail older than the first call's cutoff is never reported as changed; use `since_days=0` to track edits to older mail). A cursor is replayed with the user's token, so only a Graph folder-delta link with Graph's own continuation tokens is accepted. A bare delta link without the returned `<timestamp>|` prefix is honoured as a delta but labelled one (never "initial sync"), with new and changed mail listed together. |
| `outlook_search_emails` | `(query?, queries?, sender?, to?, subject?, folder?, category?, days_back=0, has_attachments=False, thread_id?, kql?, internet_message_id?, account_id?, limit=10, mailbox?)` | Search emails with filters, newest first; one Graph call per query. `days_back` and `category` ride inside the KQL (`received>=`, `category:`); a multi-word `subject`/`sender`/`to` value matches as an exact phrase, a single word as a token. `kql` takes raw KQL including quoted phrases and `AND`/`OR`/parentheses (inner quotes are escaped for the `$search` literal). `internet_message_id` is an exact Message-ID lookup, index-free, naming the folder each copy is in; dropped angle brackets, HTML-escaped ones (`&lt;...&gt;`) and wrapping quotes are repaired, a value that is not one ID is an `[Error]` that searches nothing, and a miss reports "no copy found", never "not sent". `folder` accepts well-known names, a custom folder name or path, or an id. Results include body preview (120 chars) and conversation id. A result that fills `limit` (or carries a Graph next link) says the limit was reached and the count is not a total. |
| `outlook_send_email` | `(to, subject, body, account_id?, cc?, bcc?, is_html=False, attachments?, reply_to?, importance?, mailbox?)` | Send a new email; the receipt carries the Message-ID and the Sent Items confirmation (see Send receipts). `attachments`: comma-separated file paths (workspace-confined, secrets denylist, 25 MB per file; files over 3 MB go through a Graph upload session). `reply_to` sets the Reply-To header, `importance` low/normal/high. |
| `outlook_reply_email` | `(email_id, body, account_id?, reply_all=False, is_html=False, attachments?, quote_original=True, mailbox?)` | Reply and send immediately, with the send receipt. Keeps the quoted original under the reply unless `quote_original=False`. |
| `outlook_draft_reply` | `(email_id, body, reply_all=False, is_html=False, account_id?, attachments?, quote_original=True, mailbox?)` | Unsent reply draft that preserves the conversation and quoted original; reports its Draft ID and Message-ID; send later with `outlook_send_draft`. |
| `outlook_create_draft` | `(to, subject, body, account_id?, cc?, bcc?, is_html=False, attachments?, mailbox?)` | Standalone draft without sending; reports its ID and Message-ID. |
| `outlook_edit_draft` | `(draft_id, body?, subject?, to?, cc?, bcc?, is_html=False, account_id?, attachments?, mailbox?)` | Edit an existing draft; only provided fields change. `attachments` adds files; a `-name` entry removes an attachment by filename. |
| `outlook_send_draft` | `(draft_id, account_id?, mailbox?)` | Send an existing draft as-is, with the send receipt. Refuses non-drafts and drafts with no recipients. |
| `outlook_delete_email` | `(email_id?, account_id?, permanent=False, email_ids?, conversation_id?, mailbox?)` | Move to Deleted Items or permanently delete. Multi-target. |
| `outlook_mark_email` | `(email_id?, is_read=True, account_id?, email_ids?, conversation_id?, mailbox?)` | Mark read or unread. Multi-target. |
| `outlook_move_email` | `(email_id?, folder, account_id?, email_ids?, conversation_id?, as_copy=False, mailbox?, mark_read?)` | Move (or copy with `as_copy`) to a folder: well-known name, custom folder name, `Parent/Child` path, or id. An unknown name is refused with a pointer to `outlook_manage_folder`; an ambiguous name lists the candidate ids. Multi-target. `mark_read` marks each message before moving it in the same call (a separate same-turn `outlook_mark_email` runs in parallel and can miss); the result lists each moved message's new id. |
| `outlook_forward_email` | `(email_id, to, comment?, account_id?, is_html=False, attachments?, mailbox?, draft_only=False, cc?, bcc?)` | Forward an email, optionally with a comment above it, extra attachments and cc/bcc, with the send receipt; `draft_only` leaves it in Drafts. |
| `outlook_set_category` | `(email_id?, category?, action="add", account_id?, categories?, email_ids?, conversation_id?, mailbox?)` | Add, remove or `replace` category tags on messages (`categories` takes a comma-separated list). Warns when a name is not in the mailbox's master list (it would render without colour); create it first with `outlook_manage_categories`. Multi-target. |
| `outlook_get_attachments` | `(email_id, skip?, account_id?, save_to?, mailbox?)` | Download and extract text from all attachments: CSV/TXT decoded directly, Excel via openpyxl, DOCX via the platform's document extractor. PDFs go to the user's background model when it reads PDFs (tables intact, tagged `[Transcribed by <model>]`), else, or when that call fails, the PDF's text layer via pypdf with a note that tables may be garbled (a scanned PDF then cannot be read, and neither can one whose fonts garble the text layer: the result says the layer is unreadable and names the remedies, pages of glyph soup are left out, never returned as text). Images are transcribed by a vision-capable background model, else skipped with a note. No Google key is needed. Legacy `.doc` is reported as skipped. `save_to` also writes the raw files into a workspace directory. |

**Organising tools** (`tools/outlook_organize.py`):

| Tool | Signature | Description |
|------|-----------|-------------|
| `outlook_list_folders` | `(parent?, depth=2, account_id?, mailbox?)` | Folder tree with ids, unread and total counts; `parent` scopes to a subtree. |
| `outlook_manage_folder` | `(action, name?, parent?, folder?, account_id?, mailbox?)` | `create` (optionally under `parent`), `rename`, `delete` a folder. Delete removes the folder and its contents; the folder does not reappear under Deleted Items (verified live), so move mail out first. |
| `outlook_list_categories` | `(account_id?, mailbox?)` | The mailbox's master category list with colours. |
| `outlook_manage_categories` | `(action, name, color?, account_id?, mailbox?)` | `create` (colour by name, e.g. `red`, or preset id), `recolor`, `delete` a master category. Display names are immutable in Graph: rename is delete plus create. Needs `MailboxSettings.ReadWrite`. |
| `outlook_flag_email` | `(email_id?, email_ids?, conversation_id?, status="flagged", due?, start?, account_id?, mailbox?)` | Set the follow-up flag to `flagged`, `complete` or `clear` (Graph's `notFlagged` is accepted as an alias), optionally with `due`/`start` dates (Graph requires `start` when `due` is set; the tool fills it). Multi-target. |
| `outlook_list_rules` | `(account_id?, mailbox?)` | Inbox message rules in evaluation order with conditions, actions, exceptions and enabled state. |
| `outlook_manage_rule` | `(action, name?, rule_id?, conditions_json?, actions_json?, exceptions_json?, sequence=0, enabled=True, new_name?, allow_forwarding=False, account_id?, mailbox?)` | `create`, `update`, `enable`, `disable`, `delete` server-side Inbox rules. Conditions, actions and exceptions are Graph `messageRulePredicates` / `messageRuleActions` JSON; folder names in `moveToFolder`/`copyToFolder` are resolved to ids. `forwardTo`/`redirectTo`/`forwardAsAttachmentTo` are refused unless `allow_forwarding=True` (a forwarding rule is the classic mailbox-compromise foothold). Needs `MailboxSettings.ReadWrite`. |
| `outlook_get_mailbox_settings` | `(account_id?, mailbox?)` | Time zone, language, working hours, auto-reply state, delegate-forwarding and archive folder settings. |
| `outlook_set_auto_reply` | `(status, internal_message?, external_message?, start?, end?, external_audience?, account_id?, mailbox?)` | Automatic replies: `disabled`, `alwaysEnabled`, or `scheduled` with `start`/`end`; `external_audience` none/contactsOnly/all. Needs `MailboxSettings.ReadWrite`. |
| `outlook_focused_overrides` | `(action="list", sender?, classify?, account_id?, mailbox?)` | `list`, `set` (`classify` focused/other) or `remove` per-sender Focused Inbox overrides. |
| `outlook_unsubscribe` | `(email_id, method="auto", account_id?, mailbox?)` | Unsubscribe via the message's List-Unsubscribe header: RFC 8058 one-click POST when advertised (through the egress policy; only a 2xx counts, a redirect is reported as not honoured), else a mailto unsubscribe email, else reports the manual link. `method` forces `one_click` or `mailto`. |

**Folder names** (case-insensitive) accepted by every `folder` argument: `inbox`, `sent`/`sentitems`/`sent items`, `drafts`, `deleted`/`deleteditems`/`trash`/`bin`, `junk`/`junkemail`/`spam`, `archive`, `outbox`, plus any custom folder by display name, `Parent/Child` path, or Graph id.

---

### Gmail Authentication

Gmail uses the unified `request_credential(provider="google_gmail", kind="oauth")` flow. Tokens land in the vault as `kind=oauth_token` with the Gmail scope set. The provider descriptor has a `post_save_hook` that exports a google-auth-library compatible token file to `data/auth_tokens/<user_id>/mcp/gmail/credentials.json` whenever Gmail is connected; the matching `post_clear_hook` removes that file on disconnect.

Managed MCP install/retry/create automatically applies the exported file as `GMAIL_CREDENTIALS_PATH` for `@gongrzhe/server-gmail-autoauth-mcp` and applies `GOOGLE_OAUTH_CREDENTIALS` as `GMAIL_OAUTH_PATH`. Google scopes are fixed at consent time, so a Calendar or Docs token that does not already include Gmail scopes will not satisfy the MCP server; the agent has to ask the user to connect Gmail explicitly.

---

### Calendar Tools (11)

Native Python Google Calendar API client. Defined in `tools/calendar.py`. Uses `google-api-python-client` for direct API calls and the unified credential flow for OAuth.

**Authentication:**

The agent connects Google Calendar by calling `request_credential(provider="google_calendar", kind="oauth")`. Tokens land in the vault as `kind=oauth_token`. Calendar API calls go through `tools/auth_cache_utils.get_google_credentials`, which performs a vault-first lookup with legacy file-cache fallback at `data/auth_tokens/<user_id>/google_calendar.json`. Token refresh writes the new access token back to the vault.

**Account selection:** as for Outlook (thread binding, else the only connected account, else a fail-closed error listing the accounts; no configured-default setting on the Google side). Applies to every Google OAuth tool family (Calendar, Docs/Drive/Sheets, Workspace, Analytics, Business Profile).

**Event tools:**

| Tool | Signature | Description |
|------|-----------|-------------|
| `calendar_list_calendars` | `(account_id?)` | List all available Google calendars. |
| `calendar_list_events` | `(calendar_id="primary", max_results=10, time_min?, time_max?, account_id?)` | List events from a calendar. Output includes full event IDs for chaining into `calendar_get_event`. |
| `calendar_get_event` | `(event_id, calendar_id="primary", account_id?)` | Get full event details. |
| `calendar_search_events` | `(query, calendar_id="primary", max_results=10, account_id?)` | Search events by text. Output includes full event IDs for chaining into `calendar_get_event`. |
| `calendar_create_event` | `(summary, start_time, end_time, calendar_id="primary", description?, location?, attendees?, timezone?, account_id?)` | Create a new event. Supports all-day (date-only) and timed events. |
| `calendar_update_event` | `(event_id, calendar_id="primary", summary?, start_time?, end_time?, description?, location?, account_id?)` | Update an existing event (patch  -  only sends changed fields). |
| `calendar_delete_event` | `(event_id, calendar_id="primary", account_id?)` | Delete a calendar event. |
| `calendar_respond_to_event` | `(event_id, response, calendar_id="primary", account_id?)` | Respond to invitation: `"accepted"`, `"declined"`, `"tentative"`. |
| `calendar_get_freebusy` | `(time_min, time_max, calendars?, account_id?)` | Get free/busy info. `calendars` is comma-separated IDs. |
| `calendar_get_current_time` | `()` | Get current time in ISO 8601 (no API call  -  local system time). |
| `calendar_list_colors` | `(account_id?)` | List available event colors. |

**Requires:** `GOOGLE_OAUTH_CREDENTIALS` env var pointing to the OAuth Desktop App credentials JSON from Google Cloud Console. Tokens are stored per Nymeria user at `data/auth_tokens/<user_id>/google_calendar.json` with auto-refresh. Node.js/npx are **not** required.

---

### Google Workspace Authentication

The Google Docs, Drive, Sheets, Tasks, Contacts, Slides, and Chat tools share one OAuth connection. The agent connects it via `request_credential(provider="google_docs", kind="oauth")`. Tokens land in the vault as `kind=oauth_token` with the union of Workspace scopes. Workspace API calls read the vault first and fall back to the legacy file cache at `data/auth_tokens/<user_id>/google_docs.json` while older accounts are still being migrated.

**Code layout:** the Google Docs tools are split across two modules. `tools/google_docs.py` holds the tool surface (auth, API calls, IO), while the pure markdown-to-Docs translation engine and the read-side Docs-JSON walkers live in the leaf module `tools/google_docs_markdown.py`, which touches no Google API, credential, or LangChain code and is unit-testable on plain dicts and strings. `google_docs.py` imports those names back and re-exports them, so its attribute surface is unchanged: when changing conversion or extraction behavior, edit the leaf module rather than the facade.

### Google Workspace Service Tools (35)

These optional tools reuse the same Workspace OAuth connection. Existing Google accounts authenticated before Tasks/Contacts/Slides/Chat support may need to reconnect via `request_credential` so the stored token includes the broader Workspace scopes.

- Tasks: `google_tasks_list_tasklists`, `google_tasks_list_tasks`, `google_tasks_get_task`, `google_tasks_create_task`, `google_tasks_update_task`, `google_tasks_complete_task`, and `google_tasks_delete_task`. Listing/get are SAFE; create/update/complete/delete are MODERATE.
- Contacts: `google_contacts_list_contacts`, `google_contacts_get_contact`, `google_contacts_create_contact`, `google_contacts_update_contact`, and `google_contacts_delete_contact`. Listing/get are SAFE; create/update/delete are MODERATE.
- Drive: `google_drive_search_files`, `google_drive_get_file`, `google_drive_download_text`, `google_drive_create_folder`, `google_drive_upload_text_file`, `google_drive_trash_file`, and `google_drive_move_file` (into another folder, leaving every old one; My Drive and shared drives, including between the two). Search/get/download are SAFE; folder creation, upload, trash updates, and moves are MODERATE. Every Drive call that takes `supportsAllDrives` sends it, the Docs tools' own Drive calls included (`google_docs_create`/`_delete`/`_list`): without it Drive answers `404 File not found` for any shared-drive item, the folder it would write into included. Two limits come from Google, not the code: the connection's Drive scopes are `drive.file` plus `drive.readonly`, so it can change only files it created or that were opened with it (moving a file made in Drive itself is refused; creating or moving INTO any folder the user can write to works, measured 2026-11-19), and the API never moves a folder into a shared drive. `google_drive_upload_text_file` converts text into a Google Doc (`mime_type` `application/vnd.google-apps.document`, imported as plain text so markdown stays literal: a formatted doc is `google_docs_create` then `google_docs_write`) or CSV into a Google Sheet (`application/vnd.google-apps.spreadsheet`); no other Google type can be made from text. UTF-8 (accents, CJK, emoji) round-trips exactly through both, measured live. `google_docs_list` covers My Drive, files shared with the account, and shared-drive docs it has opened; list a whole folder with `google_drive_search_files(folder_id=...)`.
- Slides: `google_slides_get_presentation`, `google_slides_list_slides`, `google_slides_get_page_thumbnail`, `google_slides_create_presentation`, `google_slides_create_slide`, `google_slides_replace_text`, and `google_slides_batch_update`. Get/list/thumbnail are SAFE; create and batch update operations are MODERATE.
- Chat: `google_chat_list_spaces`, `google_chat_get_space`, `google_chat_list_members`, `google_chat_get_member`, `google_chat_list_messages`, `google_chat_get_message`, `google_chat_send_message`, `google_chat_update_message`, and `google_chat_delete_message`. List/get tools are SAFE; send/update/delete are MODERATE.

---

### Google Analytics Authentication

Google Analytics uses its own OAuth connection so Analytics scopes do not force re-authentication for existing Google Docs/Drive accounts. The agent connects it via `request_credential(provider="google_analytics", kind="oauth")`. Tokens land in the vault; the legacy file cache at `data/auth_tokens/<user_id>/google_analytics.json` is consulted as a read-only fallback.

### Google Analytics Service Tools (4)

These optional tools reuse the Google Analytics OAuth connection and are read-only:
- `google_analytics_list_account_summaries(page_size?, page_token?, account_id?)` lists visible Analytics accounts and GA4 properties.
- `google_analytics_get_metadata(property_id, account_id?)` lists available GA4 dimensions and metrics.
- `google_analytics_run_report(property_id, metrics?, dimensions?, start_date?, end_date?, limit?, offset?, order_bys_json?, filters_json?, keep_empty_rows?, account_id?)` runs a GA4 Data API report.
- `google_analytics_run_realtime_report(property_id, metrics?, dimensions?, limit?, order_bys_json?, filters_json?, account_id?)` runs a GA4 realtime report.

---

### Google Business Profile Authentication

Google Business Profile uses its own OAuth connection and requires the Google Business Profile APIs to be enabled for the OAuth client. The agent connects it via `request_credential(provider="google_business_profile", kind="oauth")`. Tokens land in the vault; the legacy file cache at `data/auth_tokens/<user_id>/google_business_profile.json` is consulted as a read-only fallback.

### Google Business Profile Service Tools (11)

These optional tools reuse the Google Business Profile OAuth connection:
- `google_business_profile_list_profile_accounts(page_size?, page_token?, account_id?)` lists managed Business Profile accounts.
- `google_business_profile_list_locations(account_name, read_mask?, page_size?, page_token?, account_id?)` lists locations for an account.
- `google_business_profile_list_reviews(account_name, location_name, page_size?, page_token?, order_by?, account_id?)` and `google_business_profile_get_review(review_name, account_name?, location_name?, account_id?)` read reviews.
- `google_business_profile_reply_to_review(review_name, comment, account_name?, location_name?, account_id?)` and `google_business_profile_delete_review_reply(review_name, account_name?, location_name?, account_id?)` manage business replies.
- `google_business_profile_list_posts(account_name, location_name, page_size?, page_token?, account_id?)`, `google_business_profile_get_post(post_name, account_name?, location_name?, account_id?)`, `google_business_profile_create_post(...)`, `google_business_profile_update_post(...)`, and `google_business_profile_delete_post(...)` manage local posts.

### YouTube SEO and Studio Tools (9)

Two families for writing and checking a creator's YouTube titles,
descriptions, tags, hashtags, and chapters. Category `youtube_creator` (all nine; the
taxonomy service keys `youtube_seo` and `youtube_studio` name each family). Code:
`tools/youtube_seo.py` + `core/youtube_seo.py` (public data),
`tools/youtube_studio.py` + `core/youtube_studio.py` (the creator's own
channel), and the shared pure checker `core/youtube_metadata_rules.py`.

Public data, any channel (`youtube_seo_*`):
- `youtube_seo_check(title, description?, tags?, duration?, focus_keywords?, is_short?)`: deterministic checker, no network, no credential. Hard limits (title 100 characters, description 5000 UTF-8 bytes, no `<` or `>`), YouTube's own tag count (a multi-word tag costs 2 extra for its quotes, plus 1 per comma, against 500), hashtag rules (more than 60 and YouTube ignores all; `#1` is not a hashtag), chapter rules (0:00 first, at least 3, ascending, 10 s each), focus-keyword placement, and truncation previews (estimates: YouTube truncates by pixel width).
- `youtube_seo_suggest(seeds, expand_alphabet?, language?, region?)`: YouTube search autocomplete, keyless, cached 24 h, request budget per call. Unofficial endpoint; it gives rank and presence only, never search volumes, and the output says so.
- `youtube_seo_search_results(query, limit?, order?, region?, language?, published_within_days?)`: top results for a phrase with channel size, age, raw stats, and tags. `search.list` has its own 100 calls/day allowance (since 2026-06-01).
- `youtube_seo_videos(channel?, video_ids?, limit?, sort?, include_descriptions?)`: a channel's uploads (handle, `UC...` id, or URL) or named videos, with stats and tags.

Both key-based tools read the YouTube Data API key (provider `youtube`, env
fallback `YOUTUBE_API_KEY`; claimed by name in that spec's `tools`). The
keyless pair has its own taxonomy service key so tool search never reports
it as needing that key.

The creator's own channel (`youtube_studio_*`), on ONE OAuth grant the creator
signs: `request_credential(provider="google_youtube_creator", kind="oauth")`
(scopes `youtube.force-ssl` + `yt-analytics.readonly`; each call checks only
the scope it needs, so a grant with one scope unticked still serves the other
half). Needs `GOOGLE_OAUTH_CREDENTIALS`, the YouTube Data API v3 and YouTube
Analytics API enabled in that Google Cloud project, a consent screen In
production (Testing grants die after 7 days), and `NYMERIA_PUBLIC_URL` when
the creator signs in from another machine. The Twitch bot's YouTube chat
reader borrows this grant for one lookup, finding the creator's live
broadcast (`../chat-apps/twitch-bot.md`, YouTube chat).
- `youtube_studio_videos(video_ids?, limit?, include_descriptions?)`: uploads including private, unlisted, and scheduled, with the editable metadata and saved snapshot counts.
- `youtube_studio_analytics(report?, video_id?, days?, limit?)`: reports `search_terms` (the YouTube searches that brought viewers, top 25), `traffic_sources`, `suggested_from`, `top_videos`, `video_summary`. No impressions or CTR: the Analytics API does not expose them.
- `youtube_studio_transcript(video_id, start?, end?, max_chars?, refresh?)`: timestamped transcript from the video's caption track (uploaded first, else automatic); 250 units per fetch, then cached 30 days.
- `youtube_studio_update(video_id, title?, description?, tags?, clear_tags?, confirm_token?)`: the only write. Without a token it writes nothing and returns a diff, the check, and a token; with the token it re-reads, refuses on any change since the preview, refuses metadata YouTube would reject, snapshots the old values, then sends `videos.update` `part=snippet` carrying all five updatable snippet fields from the fresh read (the API deletes an omitted one). Blank arguments keep their value.
- `youtube_studio_revert(video_id, snapshot_id?, confirm_token?)`: lists, previews, and restores snapshots through the same guarded write (which snapshots first, so a revert is revertible).

Invariants (pinned in `tests/test_youtube_studio.py`, including a structural
test over every request site): nothing can delete a video or change privacy,
schedule, thumbnail, category, language, localisations, playlists, or
comments; the confirm token (`yt-<issued unix>-<hash>`) hashes the video id,
the current editable fields, the new ones, and its issue time, and expires 2
hours after the preview. Stores: `data/users/<user>/youtube_studio/snapshots/<video>.json`
(last 20; unreadable files are quarantined, never reset) and
`.../transcripts/<video>.json` (a caption body that parses to nothing is an
error and never cached). Text written by others (public titles, tags,
descriptions, autocomplete phrases, viewers' search terms, caption text) is
returned inside an untrusted-data fence (`<youtube_public_data>` or
`<youtube_creator_data>`). Computed figures (views per day over whole days,
median multiples, traffic shares) are labelled "computed by Nymeria", per the
YouTube API developer policy's disclosure rule.

---

### SelfModify Tools (8)

Used internally by SelfModifyAgent. Defined in `core/self_agent.py`. **Read** and **list** operations work on any path within the project root. **Write**, **delete**, and **reload** are enabled by default for admin-only maintenance tools; set `NYMERIA_ALLOW_SELF_EDIT=false` to disable them. Writes/deletes are still restricted to `nymeria/tools/`, `nymeria/agents/`, and `nymeria/triggers/sources/`.

| Tool | Signature | Description |
|------|-----------|-------------|
| `self_modify_instructions` | `()` | Return the agent's system prompt (instructions for self-modification) |
| `self_file_read` | `(file_path: str)` | Read a file from the Nymeria codebase. |
| `self_file_write` | `(file_path: str, content: str)` | Write content to tools/, agents/, or triggers/sources/. Auto-backups. |
| `self_file_list` | `(directory: str = "nymeria/tools")` | List files in a directory. |
| `self_file_delete` | `(file_path: str)` | Delete a file from tools/, agents/, or triggers/sources/. |
| `self_test_import` | `()` | Test that all tools can be imported successfully. |
| `self_reload` | `()` | Reload all tools and agents after making changes. |
| `self_invoke_tool` | `(tool_name: str, arguments_json: str)` | Test a tool by invoking it with JSON arguments. |

**Workflow:** Write code → `self_test_import()` → `self_reload()` → `self_invoke_tool()` → report results.

---

## Optional Tools System

Optional tools are NOT loaded by default. They're available for per-thread enabling via the thread config UI.

**Currently available (representative categories):**
- Outlook tools: 16 mail + 1 attachment + 11 organising = 28 total (auth via the shared `request_credential` / `auth_*` flow)
- Trigger tools: 2
- Browser tools: 9
- Calendar tools: 4 auth + 11 event = 15 total
- Self-modify tools: 8
- Subagent tools (reload/rollback): 2
- Google Docs tools: 4 auth + 17 document + 34 Workspace = 55 total
- Google Analytics tools: 4 auth + 4 report = 8 total
- Google Business Profile tools: 4 auth + 11 profile = 15 total
- Watchdog tools: `activity_feed`, `watchdog_dispatch`, `watchdog_read_notepad`, `watchdog_todo_overview` = 4
- Utility tools: `claude_code`, `tool_search`, `tool_manage`, `manage_mcp`, `skill_manage`, `http_request`, `api_discover`, `tool_create`, `skill_write`, `skill_edit` plus the admin-only diagnostic `hello_test` used for dynamic-load validation

**How it works:**
1. `CATALOG_TOOLS` in `tools/__init__.py` maps tool names to tool objects. It is assembled by auto-discovery: each tool family self-registers a `ToolGroup` on import via `register_tool_group` (`tools/registry.py`, mirroring how `triggers/sources` derives `AVAILABLE_SOURCES` from `register_source`). `CATALOG_TOOLS`, `__all__`, the tool count, and the `ADMIN_ONLY_TOOL_NAMES` / `DEVELOPER_ONLY_TOOL_NAMES` role-gate sets all derive from `all_tool_groups()` (the group `admin_only` / `developer_only` flags for the gates), not a hand-maintained list. Category and security metadata still live in `tools/metadata.py`. Two canonical helpers in the same module save callers from re-deriving any of this inline: `resolve_default_tool_names(default_thread_tools)` returns the profile's saved defaults, falling back to the seed names for an uninitialized profile, and `static_tool_catalog()` returns the name-to-tool merge of `SEED_TOOLS` and `CATALOG_TOOLS` used to bind a tool object by name at graph-build time (statically defined tools only; callable-thread, custom, and MCP tools resolve separately). Prefer both over open-coding the merge or the `if default_thread_tools is not None` fallback.
2. Per-thread config has an `enabled_tools` list (tool names)
3. The profile-level `default_thread_tools` list is the default-bound core set for each thread; an empty list means no core tools
4. During `_build_graph_with_prompt()`, enabled optional tools are added to the thread's tool set
5. Users enable or disable optional tools via thread settings or `PATCH /threads/{id}/config`

Effective tools are resolved as `(default_thread_tools ∪ enabled_tools) - disabled_tools`.
This means promoting an optional tool to the profile defaults makes it available
to existing threads on the next graph build, unless that thread already lists the
tool in `disabled_tools`. The desktop UI preserves those disabled overrides even
when a tool is not currently in the default set, so a thread-specific opt-out
continues to apply if the tool is promoted later.

The desktop/mobile Thread Settings UI mirrors this split: the Tools tab shows non-MCP tools from `default_thread_tools` plus non-MCP optional tools, while the MCP tab shows MCP-discovered tools. Default MCP tools can be disabled per thread; non-default MCP tools can be enabled per thread. Tool discovery is role-filtered; `hello_test` remains in `CATALOG_TOOLS` for admin/test validation but is hidden from non-admin search/listing surfaces and rejected by non-admin enable paths.

**Important:** `CATALOG_TOOLS` currently includes more than just integrations. It also contains admin-only tools like `claude_code`, `reload_all`, and `self_modify_rollback`.

---

## Custom Tools

Custom tools extend Nymeria's capabilities through saved HTTP definitions,
managed MCP definitions, or subprocess-backed Python functions. They can be
created via the **Desktop UI** (Settings → Tools), the **REST API**, or the
agent-facing `tool_create` workflow.

### Tool Types

| Type | Description | Use Case |
|------|-------------|----------|
| **HTTP** | Makes REST API calls to external services | Integrate with APIs, webhooks, web services |
| **MCP** | Connects to Model Context Protocol servers | Use existing MCP tools, complex integrations |
| **Python** | Runs a tested entrypoint function in a subprocess | Small deterministic helpers that do not need a network API |

### HTTP Tools

HTTP tools make REST API calls with configurable:
- **Method**: GET, POST, PUT, DELETE, PATCH, HEAD, OPTIONS
- **URL**: Supports `${param}` interpolation for dynamic URLs
- **Headers**: Public headers can be plain strings. Sensitive headers must use
  credential-vault references such as `${credential:cred_id.value}`.
- **Body Template**: JSON template with parameter placeholders
- **Response Path**: JSONPath to extract specific data from response

Agent-created HTTP tools reject raw secrets and `${env:...}` secret references
in URLs, headers, query params, and bodies. Store credentials in the vault,
bind them to `custom_tool:<tool_id>`, and reference them with
`${credential:<credential_id>.<field>}`.

**Example: Weather API Tool**
```json
{
  "id": "get_weather",
  "name": "Get Weather",
  "description": "Get current weather for a city",
  "implementation_type": "http",
  "parameters": {
    "city": {
      "type": "string",
      "description": "City name",
      "required": true
    }
  },
  "http_config": {
    "method": "GET",
    "url": "https://api.weather.com/v1/current?city=${city}",
    "headers": {
      "Authorization": "Bearer ${credential:cred_weather.value}"
    },
    "response_path": "$.data.temperature"
  }
}
```

### MCP Tools

MCP tools connect to external MCP servers via JSON-RPC over stdio or HTTP.

The MCP paste installer accepts Claude Desktop/Cursor/Windsurf-style JSON,
raw server objects, multi-server JSON, fenced commands, README prose,
env-prefixed commands, HTTP URLs (Streamable HTTP; there is no legacy
HTTP+SSE client, so an SSE-only server fails at `initialize`), npm package pages, PyPI package pages,
Git repository URLs, registry ids, bundle URLs, and uploaded
`.mcpb`/`.dxt`/`.zip` bundles. Preview is the UI entrypoint and does not run
anything. It returns candidate server definitions, risk signals, install
steps, credential requirements, and warnings. Install requires a selected
preview candidate and explicit risk approval for downloaded code runners such
as `npx`, `uvx`, Git, local paths, and bundles.

Pasted MCP secrets are stored through the credential vault, not in MCP server
JSON. Secret-like env vars and HTTP headers are converted to
`${credential:<id>.value}` references; missing secrets create
`pending_setup` credentials scoped to `mcp_server:<server_id>`. New managed
installs do not write plaintext tokens/API keys/passwords or legacy
`encrypted_env_vars`.

Managed MCP servers and their discovered tools are configured from the dedicated **Settings → MCP** tab on desktop and mobile. Legacy user-created MCP custom tools remain under **Settings → Tools** with the other custom tools.

Managed server definitions track install phases: `previewed`, `approved`,
`preparing`, `discovering`, `ready`, `failed`, `needs_config`, `needs_auth`,
and `disabled`.

#### Remote servers that sign in with OAuth (per user)

A remote server that answers 401 during install is an OAuth server
(`core/mcp_oauth.py`, backlog #539). The install follows the
`WWW-Authenticate` challenge to the server's protected-resource metadata
(RFC 9728) and its authorization server's RFC 8414 / OpenID metadata, checks
the issuer, requires PKCE `S256`, and fetches everything through the egress
policy. It then registers a client: an admin-supplied pre-registered client
(`oauth_client_id` / `oauth_client_secret` on the install; GitHub and Asana
need one), else dynamic client registration (RFC 7591) as a public PKCE
client with this instance's two OAuth callbacks (the `NYMERIA_PUBLIC_URL` one
and the localhost one). A service whose registration refuses the public
callback with HTTP 400 (Fyxer accepts only pre-approved, localhost or Raycast
redirect URIs; found live 2026-11-20) is registered again with the localhost
callback alone; its sign-ins then always use that callback, and a remote user
finishes them with the paste-back step (`/auth set <code> <address>`). The
endpoints and client are PINNED into the
definition's `auth` block and covered by the execution approval hash, so a
raw edit of any of them leaves the server inert. The server is saved
`needs_auth` with no tool list.

Each user then signs in with their own account:
`request_credential(kind="oauth", provider="mcp:<server id>")`, the same
flow and surfaces as every other OAuth provider (`credentials.md`). The
provider id resolves only for an approved, OAuth, Streamable HTTP server, so
start, `/auth show`, callback and refresh all fail closed for a missing or
edited one. The tokens are stored in a vault row owned by the user who signed
in (account from the token's claims, else one `default` account per user per
server). The first sign-in lists the tools with that user's token, marks the
server `ready`, and binds the tools to the requesting thread.

Every call to such a server carries the CALLING user's own token: the
wrapper reads the user and thread from the tool call's runnable config before
the call leaves the event loop, account selection is the thread-bound,
fail-closed one the Outlook tools use, and each signed-in account has its own
pooled connection and session. Tokens are refreshed before expiry (with the
RFC 8707 `resource` parameter) under a per-credential lock; a 401 gets one
refresh and one retry; an `insufficient_scope` 403 and an unconnected user
both get an `[Error]` naming the `request_credential` call (the scopes the
403 named are added to the next sign-in's request). Nobody else's token is
ever tried. While listing tools, a refused sign-in is the caller's problem,
never the server's: discover and retry answer `needs_auth` and leave the
server running for everyone else. A 401 from a server whose headers carry an
API key means the key was rejected; it is never taken for an OAuth server.

Retry, update and rediscover re-run the OAuth discovery against the live
server BEFORE they save anything (a save re-approves the definition). An
approved definition keeps its sign-in setup through an outage, and gets a new
client registered when this instance's public URL (so its redirect URIs)
changed; a definition edited on disk since an admin last saved it reuses
nothing, and is rebuilt with a fresh client or, when that is impossible,
cleared and disabled so no later save can approve the edit. A sign-in that
completes after such an edit stores the user's token but changes nothing
else, and the thread is told an admin must retry the install.

#### Who may call a server that holds a stored credential

A server whose headers or env reference vault credentials (an API key) is
`credential_scope: "per_user"` by default (#540): only the owner of every
referenced credential may call it, because the call runs with that key. An
admin who means one key to serve every user sets `credential_scope: "shared"`
at install or with `PUT /mcp-servers/{id}`; a non-default scope is part of
the approval hash. System-owned credentials (such as a pre-registered OAuth
client secret) never block a call.

#### Output

Every MCP result is fenced as untrusted third-party content
(`<untrusted_mcp_output>`, naming the server and tool; #541). A tool-level
failure (`result.isError`) comes back as `[Error]`. HTTP requests after
`initialize` carry the negotiated `MCP-Protocol-Version`, and a paged
`tools/list` is read to the end (#542).
Logs and last errors are saved with secret redaction so failed installs can be
inspected and retried.

Discovered MCP tools are dynamic registry tools internally named
`mcp__<server_id>__<tool_name>`. They are not entries in `CATALOG_TOOLS`.
Management surfaces should show readable labels like `<server name> / <tool>`
or the raw MCP tool name, and reserve the internal `mcp__...` identifier for
saved tool bindings, registry metadata, and troubleshooting.
Metadata remains available for installed servers with live/enabled flags so
the UI can distinguish known-but-unavailable tools from callable tools.
Reload, disable, delete, and failed rediscovery unregister stale live tools and
prune stale `mcp__...` names from user defaults and thread tool bindings.

Known MCP auth presets are applied during install, retry, create, and update.
For `@gongrzhe/server-gmail-autoauth-mcp`, Nymeria wires
`GMAIL_OAUTH_PATH` from `GOOGLE_OAUTH_CREDENTIALS` and
`GMAIL_CREDENTIALS_PATH` from the current user's Gmail MCP credential export.

For stdio servers, Nymeria launches the command from the backend process. In Docker, that means paths and Python/Node dependencies must exist inside the `nymeria-api` container, and host services should normally be referenced as `host.docker.internal:<port>` rather than `localhost:<port>`. Startup and discovery failures include the server process's recent stderr when available.

**Configuration:**
- **Server Command**: Command to start the MCP server (e.g., `npx`, `python`)
- **Server Args**: Command-line arguments
- **Tool Name**: The specific tool exposed by the MCP server
- **Environment Variables**: Variables to pass to the server
- **Idle Timeout**: Server shutdown after inactivity (default: 5 minutes)

**Example: Filesystem MCP Tool**
```json
{
  "id": "read_file_mcp",
  "name": "Read File (MCP)",
  "description": "Read a file using the MCP filesystem server",
  "implementation_type": "mcp",
  "parameters": {
    "path": {
      "type": "string",
      "description": "File path to read",
      "required": true
    }
  },
  "mcp_config": {
    "server_command": "npx",
    "server_args": ["-y", "@anthropic/mcp-server-filesystem", "/allowed/path"],
    "tool_name": "read_file",
    "idle_timeout_seconds": 300
  }
}
```

**Example: HTTP-transport MCP Tool** (`transport: "http"` swaps the
command for a `url` plus optional `headers`; the REST create/update model
carries it since #124, as the export/import route always did; `tool_create`
does not author MCP tools at all):
```json
{
  "id": "gateway_read",
  "name": "Gateway Read",
  "description": "Read a file through the MCP gateway",
  "implementation_type": "mcp",
  "parameters": {"path": {"type": "string", "description": "File path", "required": true}},
  "mcp_config": {
    "transport": "http",
    "url": "http://localhost:8811/mcp",
    "headers": {"Authorization": "${env:GATEWAY_TOKEN}"},
    "tool_name": "read_file",
    "server_id": "gateway",
    "call_timeout_seconds": 120
  }
}
```

A REST `PUT` merges `mcp_config` field by field over an APPROVED record,
so an older client that sends only the stdio fields leaves the transport,
url and headers as they were; over an unapproved record (one planted or
hand-edited on disk) the request stands alone, since the save re-stamps
the approval and must not bless fields the client never showed. The
desktop form still offers the stdio fields only (backlog #393).

**MCP Server Lifecycle:**
- Servers start on-demand when the tool is first called
- Servers stay alive for the configured idle timeout
- Multiple tools can share the same MCP server through the process-wide `MCPServerManager`
- Managed MCP server tools and legacy custom MCP tools use the same shared manager and connection pool
- Servers are gracefully shutdown when Nymeria stops

### Managing Custom Tools

**Via Desktop UI:**
1. Open Settings → Tools tab
2. Click "+ New Tool" to create
3. Fill in the form (HTTP or MCP configuration)
4. Test the tool with sample parameters
5. Enable/disable tools as needed

**Via REST API:**
```bash
GET /tools/custom              # List all custom tools
POST /tools/custom             # Create a new tool
GET /tools/custom/export       # Export custom tools
POST /tools/custom/import      # Import custom tools
PUT /tools/custom/{tool_id}    # Update a tool
DELETE /tools/custom/{tool_id} # Delete a tool
POST /tools/custom/{tool_id}/test  # Test a tool
```

**Via slash commands:** `/tools enable <tool id>` binds a published definition on the current thread and `/tools disable <tool id>` removes it (the id is the definition's stored `id`, typed case-insensitively with `-` or `_`; the stored form is what gets written). The `global` scope is refused for a definition: custom tools bind through a thread's `enabled_tools` at graph build, and an id in `default_thread_tools` binds nothing. `/tools enable custom` is a different thing: the metadata category named `custom` is the tool-authoring trio (`tool_create`, `skill_write`, `skill_edit`), and the receipt says so; `/tools list custom` shows that trio and then the published definitions under "enable by id". `/tools test <tool id> [key=value ...|JSON]` runs one once, for real, and shows what it returns: admins only, never an agent (which calls the tool itself), through the same body and approval gate as `POST /tools/custom/{tool_id}/test`. The type the tool declares for a parameter decides how its word is read: a string is the text as typed (`version=1.10`), any other type is JSON of that type (`days=3`, `tags='["a","b"]'`), and a word that is not runs nothing. A parameter the tool does not declare takes JSON where the word is JSON, and text otherwise. The JSON form is sent as it is, in single quotes (`'{"city": "Oslo", "days": 3}'`). The reply repeats what was sent, and says whether the test passed, failed, or (a workflow at `nym.approve`) is waiting for approval. `GET /tools` marks a definition's registry entry with `custom_definition: true`, which is how the command surface tells one apart over HTTP (the in-process client derives the same list from the metadata registry); the per-user REST enable (`PUT /users/{id}/tools/unified/{tool_id}/enable`) refuses a definition for the same reason and only lets one be removed. Generated `/tools` forms and Discord autocomplete offer the definitions after the tools, marked "custom definition".

**Storage:** Custom tools are stored as JSON files in `data/custom_tools/`, one `.json` per tool ID. HTTP and MCP tools are declarative definitions. Python tools store source code in the same JSON manifest and execute through the subprocess wrapper.

**Agent-created tools:** `tool_create(action="publish")` writes the same JSON definition format into `data/custom_tools/`, then reloads the custom-tool loader and registers metadata so `tool_search(query=...)` can find the new tool. Agent-created tools are global but remain opt-in per thread. The publishing thread is auto-enabled with the requested TTL through the same hot-load path as `tool_manage`.

---

## Scheduled TODO Execution

Nymeria operates autonomously 24/7 through **scheduled TODOs**  -  TODOs with a `scheduled_for` datetime that are automatically executed when due.

### How It Works

1. `nym_todo(task=..., scheduled_for=...)` creates a TODO and registers it in `TodoScheduleDB` (SQLite at `data/todo_schedule.db`).
2. The **Ticker** daemon polls every 5 seconds for due TODOs.
3. When a TODO is due, the ticker sends its `task` text as a prompt to the agent on the TODO's `thread_id`.
4. For recurring TODOs, **any completion** (ticker execution, agent marking done, API, or MCP) auto-reschedules to the next `scheduled_for` based on the recurrence pattern. Use `clear_recurrence` or `nym_todo_delete` to stop.
5. Completed TODOs are removed from the active TODO JSON list after `TODO_AUTO_ARCHIVE_DAYS` (default 7) by hourly cleanup in the ticker. They are not moved to a separate archive file.

**Durable scheduling:** Scheduled TODOs survive application restarts. Missed TODOs are recovered and executed on startup.

**Concurrency:** Scheduled TODOs and trigger actions run through the ticker's autonomous worker pool (`MAX_CONCURRENT_AUTONOMOUS`, default 5). Poll-based trigger source checks and hourly TODO archival run in a separate housekeeping pool so slow source I/O does not consume autonomous workers.

---

## Security Levels & Metadata

Tool metadata is generated in `tools/metadata.py` from the registered LangChain
tool objects. Descriptions come from the tool docstrings; `metadata.py` owns the
policy fields that cannot be inferred from a docstring: category, security
level, default-enabled state, and config schemas.

### Integration sub-grouping

The `integrations` category holds roughly 1,000 tools, so it carries a second
level of structure for the tool menus: a functional **group** (level 1, e.g.
`crm_sales`, `messaging_chat`) and a **service**/provider (level 2, e.g.
`salesforce`, `aws_ses`). These come from `tools/integration_taxonomy.py`
(`get_integration_grouping(tool_name)`, re-exported through `metadata.py`); the
UI-facing builders spread `metadata.integration_grouping_fields(name, category)`
into their payloads (`group`, `group_label`, `service`, `service_label`), null
for every non-integration tool. `category` itself stays `integrations`, so
security inference and plugin category overrides are unaffected.

`service` is the longest underscore-delimited tool-name prefix in
`SERVICE_REGISTRY` (so `aws_ses` wins over `aws`); a tool added before the
registry is regenerated falls back to its first segment under the `other` group,
so nothing is hidden. The file is a generated artifact (an agent swarm derives
the service labels and group rollup, then a deterministic pass validates 100%
coverage and prefix determinism). The frontend owns each group's icon and order
in `nymeria-desktop/src/lib/utils/toolCategories.ts` (`GROUP_INFO`); keep it in
sync with `GROUP_META` when regenerating.

### Security Levels

| Level | Description |
|-------|-------------|
| **SAFE** | Read-only or low-risk behavior |
| **MODERATE** | Mutates external/local state or performs broader actions |
| **SENSITIVE** | Code/runtime mutation or similarly high-risk behavior |

Default availability is separate from security level: tools in `SEED_TOOLS` are
enabled for new threads by default, and tools in `CATALOG_TOOLS` are opt-in by
default even when they are classified `SAFE`.

### Tools by Security Level

Representative examples:

**SAFE:** `file_read`, `web_search_perplexity`, `web_search_tavily`, `web_search_exa_ai`, `web_search_firecrawl`, `web_search_brave`, `web_search_searxng`, `fetch_url_nymeria`, `consult`, `memory_add`, `memory_edit`, `memory_read`, `personality_set`, `rag_search`, `nym_todo`, `nym_todo_delete`, `nym_todo_list`

**MODERATE:** `bash_execute`, `file_write`, `file_edit`, `claude_code`, `notify`, `http_request`, `api_discover`, `tool_create`, many trigger/email/calendar/browser actions

**SENSITIVE:** self-modify file mutation and rollback tools

For the precise current registry, call `get_all_tool_metadata()` or check
`nymeria/tools/metadata.py` for the generated metadata policy.

---

## Adding New Tools

### 1. Create a Tool File

```python
# nymeria/tools/my_tool.py
from langchain_core.tools import tool

@tool
def my_tool(param: str) -> str:
    """
    Description shown to the LLM. Be specific about when to use this tool.

    Args:
        param: What this parameter does

    Returns:
        What the tool returns
    """
    # Implementation
    return f"[Success]: Result is {result}"
```

### 2. Register the Tool

For an always-on **seed** tool, import it and add it to `SEED_TOOLS`:

```python
# nymeria/tools/__init__.py
from .my_tool import my_tool

SEED_TOOLS = [
    # ... existing tools
    my_tool,
]

SEED_TOOL_PROMOTED = {
    # ... existing dates
    "my_tool": date(2026, 10, 2),  # the UTC day this commit lands
}
```

The date is required (a test fails the build without it): it is how an
existing account learns the tool is new to it, since an existing profile's
saved defaults are never extended (see "New core tools on existing accounts"
at the top of this page).

For an opt-in **catalog** tool (the usual case), self-register a `ToolGroup` at
the bottom of the family module. `CATALOG_TOOLS`, `__all__`, the tool count, and
the role-gate sets are derived from `all_tool_groups()`, so nothing in
`__init__.py` needs editing for a catalog family:

```python
# nymeria/tools/my_family.py
from .registry import ToolGroup, register_tool_group

MY_FAMILY_TOOLS = [my_tool, my_other_tool]

register_tool_group(ToolGroup(name="my_family", tools=tuple(MY_FAMILY_TOOLS)))
```

Set `admin_only=True` (mutates the running codebase or runs a nested agent) or
`developer_only=True` (diagnostic-only) on the group to flow into
`ADMIN_ONLY_TOOL_NAMES` / `DEVELOPER_ONLY_TOOL_NAMES`. `__init__.py` still
imports the family so its `register_tool_group` fires (mirroring how
`triggers/sources` imports each source module).

### 3. Tool is Automatically Available

The tool is available on next startup, or call `reload_all()` for hot-reload
(adding and editing modules are hot; REMOVING a family module takes effect on
the next restart, since registrations deliberately survive reloads).
Metadata is generated automatically from the registered tool object, so adding a
tool to `SEED_TOOLS` or a catalog `ToolGroup` is enough to get a metadata entry;
`__all__` is regenerated from the module namespace (a golden test fails if the
literal drifts). Use clear docstrings: the first paragraph becomes the
discovery description.

---

## Tool Design Guidelines

| Guideline | Example |
|-----------|---------|
| **Clear docstrings** | The LLM uses these to decide when to call the tool |
| **Return strings** | All outputs should be serializable strings |
| **Handle errors gracefully** | Return `"[Error]: ..."`, don't raise exceptions |
| **Prefix results** | Use `[Success]`, `[Error]`, `[Info]` prefixes |
| **Be specific** | One tool = one job |
| **Log operations** | Use `logger.info()` for audit trail |
| **Use InjectedToolArg** | For user/thread context: `config: Annotated[RunnableConfig, InjectedToolArg]` |
