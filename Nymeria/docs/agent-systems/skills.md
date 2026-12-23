# Agent Skills

Agent Skills are bundles of procedural knowledge that the agent loads on
demand. They follow the [Anthropic SKILL.md open standard][spec] (December
2025), which is also adopted by Claude Code, OpenCode, and ClawHub  -  so
Nymeria-installed skills are portable to those tools and vice versa.

[spec]: https://github.com/anthropics/skills

## What a skill is

A skill is a directory:

```
my-skill/
├── SKILL.md              REQUIRED: YAML frontmatter + markdown body
├── scripts/              optional: invoked via admin-enabled bash_execute
├── references/           optional: markdown files the agent reads on demand
└── assets/               optional: path-only, never auto-read
```

`SKILL.md` starts with YAML frontmatter and ends with a markdown body. The
accepted keys match Anthropic's strict spec:

```yaml
---
name: pdf                              # required, kebab-case
description: Extract text/tables…      # required, the routing signal
license: MIT                           # optional
allowed-tools: "Read,Write,Bash(pdftotext:*)"  # optional, advisory
metadata: {author: you@example.com}    # optional
---

# PDF skill
Step 1: …
```

A skill **does not register new Python tools** or Pydantic schemas. It is
text + an advisory whitelist over Nymeria's *existing* tools. The body typically
tells the agent to `file_read` a reference file or, when an admin has enabled it, `bash_execute` a script.

In the UI, **Skill** means instructions only. **Skill Kit** means a Skill that
also declares a dependency under `metadata.nymeria`: `required_tools`,
`required_skills`, `child_skills`, or `thread_templates`.

## Skill Kits

A **Skill Kit** is a normal Agent Skill that also declares exact Nymeria tools
to bind when the agent activates it. This keeps the default tool list thin:
the agent first sees only the skill name/description, then `Skill(name=..., ttl=...)`
returns the instructions and temporarily binds the required tool schemas.

Use `metadata.nymeria.required_tools`; do not use portable `allowed-tools` for
Nymeria auto-binding:

```yaml
---
name: trigger-management
description: Configure, inspect, test, and troubleshoot Nymeria triggers.
allowed-tools: Read
metadata:
  nymeria:
    required_tools:
      - trigger_config
      - trigger_info
    tool_ttl: 2h
---
```

- `required_tools` must be exact Nymeria tool names. Categories, globs, and
  Anthropic-style `Bash(...)` patterns are not interpreted.
- `tool_ttl` accepts `Nm`, `Nh`, `Nd`, `Nw`, or `permanent`/`never` (when
  absent, `2h`). It is the kit author's SUGGESTED window, shown as
  `suggested_ttl` in the agent's `<available_skills>` listing, and the default
  only for the human `/kit <name> [ttl]` command and programmatic activation
  (`spawn_thread(kit=...)`, workflow verbs, `/orchestrate`).
- The agent's `Skill(name="<kit>", ttl="<value>")` call REQUIRES `ttl` and has
  no default: a blank or invalid value refuses the activation outright
  (nothing loaded, nothing bound; the refusal carries the format hint and the
  kit's suggestion). The window governs only the kit's bound tools, never the
  skill body, which stays in context until compaction/`/clear`/the sliding
  window evicts it regardless of TTL. For a skill that binds no tools the
  value is accepted and reported as ignored, and under `defer=true` it is
  ignored.
- When the TTL lapses the tools leave the thread's bound list (mid-turn too,
  under dynamic binding) and the model is told once: a `[System: Skill Kit
  <kit>'s tools expired at ... Re-activate it with Skill(name="<kit>",
  ttl="<lapsed window>") (or /kit <kit>) ...]` line under the next prompt's metadata block, or at the
  next sub-turn boundary of a running turn, and a call to a lapsed tool is
  refused with the kit named. Use does not extend the window; re-activate
  the kit for a fresh one. Mechanics: `tool-hot-loading.md`, "Expiry Notices".
- `internal: true` under `metadata.nymeria` keeps a skill available to code
  paths that activate it by name (a slash-command intercept, a kit's
  `required_skills`) while hiding it from user-facing `/skill`, `/kit`,
  and `/skills list` surfaces.
- `allowed-tools` remains advisory/portable and never auto-binds tools.
- A required tool that is already default-bound or permanently enabled is a
  no-op, listed in the activation result as "Already bound" or "Already
  permanent". One already held on a TTL is re-stamped to this activation's
  window (which can SHORTEN a longer one), and `ttl="permanent"` promotes it.
- The activation result lists newly added/un-disabled required tools separately
  from tools skipped because they were already enabled.
- Binding is strict. If any required tool is unknown, unloadable, or blocked
  by the admin-only gate, activation fails and no tool config is mutated.
- Activation may remove required tools from `disabled_tools`, matching
  `tool_manage(action="enable")`; admin-only restrictions still apply.

Under dynamic tool binding (the default) a kit's newly bound tools are
callable on the next model step, with no rebuild. Only in legacy rebuild mode
(`DYNAMIC_TOOL_BINDING=false`) does the current graph invocation end with
`Command(goto=END)`: Nymeria rebuilds the graph, emits a `tool_reload` event
with `source="skill_kit"` and `skill_name`, then resumes the same user turn.

### Nested skills and kits (`required_skills`)

A kit can also declare skill dependencies, one level deep:

```yaml
metadata:
  nymeria:
    required_tools: [trigger_config]
    required_skills:
      - web-research        # a kit or a plain skill, by exact name
      - report-format
```

- A skill with `required_skills` counts as a Skill Kit even when it binds no
  tools of its own.
- Activation posture follows the `Skill()` defer semantics:
  - **defer=false (default, and the `/kit` slash path)**: nested skills fully
    activate. Each nested skill's full body is appended to the activation
    result (`Skill()` only; `/kit` injects the outer body and leaves nested
    bodies loadable on demand), and any nested KIT's `required_tools` bind
    too, in ONE strict transaction with the outer kit's tools. One TTL governs
    the whole union: the `ttl` passed to `Skill()`, or for `/kit` the kit's
    `tool_ttl` unless the command gives an override.
  - **defer=true**: nothing binds or activates; nested skills are listed as
    name + description, loadable on demand via `Skill(name=..., ttl=...)`.
- Strict, no-partial-activation semantics extend to nesting: a
  `required_skills` name that is not installed, or a nested kit tool that
  fails validation, aborts the whole activation with nothing bound (the
  defer=true listing instead marks a missing name as not installed).
- Nesting is exactly one level deep for auto-activation: a nested kit's own
  `required_skills` are listed in the result, never expanded, so dependency
  cycles cannot occur.
- Deactivation (`/kit <name> off`) evicts the same expanded tool union's TTL
  entries. Tools bound with `permanent` are not TTL entries and stay bound
  until `tool_manage(action="disable")` or `/tools disable`.
- `skill_write`/`skill_edit` validate `required_skills` strictly: names must
  be kebab-case, installed, and visible to the author, and a kit cannot
  require itself.
- The graph-cache fingerprint folds each active kit's `required_skills` and
  their one-level resolution, so editing a nested dependency on disk
  invalidates affected graphs.

### Kit families (`child_skills`)

`required_skills` binds its nested kits together. `child_skills` is the lazy
counterpart: a parent kit OFFERS other kits and binds none of them.

```yaml
metadata:
  nymeria:
    child_skills:
      - outlook-mail
      - outlook-organize
```

- Activating the parent (`Skill()`, either defer mode) binds only the
  parent's own `required_tools`, often none, and appends a generated menu to
  the result: one line per child with its name, how many tools it binds and
  its description. No child tool is bound, no child body is loaded, and
  nothing about the children is written to the thread.
- The model then activates the one child the task needs with its own
  `Skill(name=..., ttl=...)` call. Any installed skill loads by exact name,
  so a child does not have to be enabled on the thread or default-on.
- The point is the index: one parent line (marked `offers="N kits"`) fronts a
  family of any size, where listing every provider kit would cost a line
  each on every request of every thread.
- The menu is built from the children's frontmatter at call time. A child
  that is not installed is listed as such and never fails the parent; a
  child carrying a tool the caller's role cannot hold says so on its line.
- `/kit <parent>` binds the parent's own tools and appends the same menu
  to the prompt it streams (one renderer, `child_skills_menu`, serves both
  paths). `spawn_thread(kit=<parent>)` names the children in its receipt;
  a helper thread wants the child kit named, since a parent binds nothing.
- A name listed under both keys is bound (it is required) and left off the
  menu; `skill_write` refuses the overlap.
- A child's own `child_skills` are offered when that child is activated, so
  nothing ever expands recursively.
- `skill_write`/`skill_edit` validate `child_skills` like `required_skills`:
  kebab-case, installed, visible to the author, and not the kit itself.
- A kit may declare both keys: required skills bind, child skills are
  offered.

The first bundled family is `email-management`, which offers `outlook-mail`
and `outlook-organize`.

### Thread templates (`thread_templates`)

A kit can declare callable-thread TEMPLATES: full thread configurations that
surface as callable-thread tools while the kit is active, with the thread
itself created lazily on the tool's first call:

```yaml
metadata:
  nymeria:
    thread_templates:
      - name: research-helper        # normalizes to tool name research_helper
        description: Deep research helper thread.   # required, <= 1024 chars
        title: Research Helper       # optional thread title (default: from name)
        instructions: You are a focused research thread.  # optional, <= 5000 chars
        provider: openrouter         # optional model override
        model: openai/gpt-5.5
        tools: [fetch_url_nymeria]   # optional extra tools for the thread
        kit: web-research            # optional kit bound at spawn
        ttl_hours: 24                # optional idle lifetime (default: permanent)
```

- **Surfacing is derived state.** The kit being active on a thread IS the
  registration: template tools appear at graph build for active kits
  (`defer=false` activation and `/kit` enable the kit, which registers them),
  and deactivating the kit removes them. `disabled_tools` stays authoritative
  by name. With `defer=true` the templates are only listed with compact
  schemas, runnable via `tool_invoke` (the dispatch superset carries
  templates from every installed skill, so loadability mirrors the deferred
  "visibility is not reachability" rule).
- **Lazy materialization.** The first call spawns the thread from the
  declared config through the ordinary `spawn_thread` machinery (so spawn
  depth/rate caps, role gates, and ownership apply to the caller), delivers
  that call's `task` as its first turn, and prepends a
  `[Materialized]: thread_id=...` receipt. The spawned thread is renamed so
  its callable name equals the template tool name. The template tool itself
  takes `task` and optional `wait_seconds`; once the thread exists, its
  ordinary callable tool (`task`, `wait_seconds`, `scheduled_for`, `if_busy`;
  see the request model in `tools.md`) shadows the template tool for threads
  in its team bubble. Concurrent first calls are serialized in-process:
  exactly one spawn.
- **Teams.** The materialized thread joins the FIRST caller's callable team
  (spawn inheritance), and there is one thread per template, not one per
  team. A thread in a different bubble with the kit active still sees the
  template tool, and its call is refused by the team gate (backlog #578).
- **Lifecycle.** Materialized threads are ordinary spawned threads: they live
  in the Spawned folder, honor the template's `ttl_hours` idle lifetime, and
  survive kit deactivation (only the template TOOL disappears; an existing
  materialized thread's ordinary callable tool keeps working). A stale
  template tool whose kit was uninstalled fails closed without spawning.
- **Authoring validation.** `skill_write`/`skill_edit` reject malformed
  entries (unknown keys included), duplicate or tool-colliding names, unknown
  or author-role-gated template tools, and an uninstalled `kit`. Hand-edited
  store files load leniently (bad entries are skipped with a warning).

### Slash-command activation

User-facing skill activation uses fixed slash-command roots so skill names
cannot collide with built-in commands:

- `/skill <name>` activates a markdown-only skill on the current thread and
  sends its SKILL.md body into the current model turn.
- `/skill <name> <prompt>` does the same and appends the prompt under the skill
  body before the turn reaches the model. File and image attachments remain
  attached to the same turn.
- `/skill <name> off` deactivates a markdown-only skill on the current thread.
- `/kit <name>` activates a Skill Kit on the current thread using the kit's
  `tool_ttl`: it binds the required tools first and only then enables the kit
  (a binding failure leaves the kit fully inactive), then sends the kit body
  into the current model turn. `/kit` always enables the kit on the thread;
  `Skill()` does so only for a kit that declares thread templates.
- `/kit <name> <ttl>` activates it with a one-time TTL override such as `30m`,
  `1h`, `24h`, or `permanent`.
- `/kit <name> <ttl> <prompt>` uses the TTL override and appends the prompt
  under the kit body before the turn reaches the model.
- `/kit <name> <prompt>` uses the kit's default TTL and treats the tail as the
  prompt when the first tail token is not a valid TTL.
- `/kit <name> off` deactivates it on the current thread, removing the skill
  from `ThreadConfig.enabled_skills` and evicting the kit's temporary (TTL)
  tools; a `permanent` bind is left in place.
- `/skills` or `/skills list` lists visible skills and kits with their
  thread-level status: "active" means the name is in this thread's
  `enabled_skills`, so a globally enabled skill, and a kit whose tools were
  bound only through `Skill()`, both read "inactive".
- `/skills show <name>` returns the installed skill body without activating it.
- `/skills off all` deactivates every visible active skill or kit on the
  current thread.

Skills or kits marked with:

```yaml
metadata:
  nymeria:
    internal: true
```

are not activatable through `/skill` or `/kit` and do not appear in normal
`/skills` listings, but remain inspectable through `/skills show <name>` for
debugging.

### Bundled default kits

The capability-expansion tools live in focused, bundled Skill Kits that each
bind their tools (ttl 2h) only when activated. There is no separate router
skill: each kit's description says when to load it and what it is not for,
and each body ends with a "Not the right kit?" handoff to its neighbours.
(The `self-improve` guidance skill that used to route between them was
retired 2026-11-27; its two pieces of unique advice, the kit versus callable
thread versus workflow choice and "keep a skill current with a recurring
TODO", moved into `skill-management`.)

| Skill Kit | Binds | Use for |
|-----------|-------|---------|
| `tool-management` | `tool_search`, `tool_manage`, `tool_create`, `api_discover`, `http_request` | find/enable/build tools, including HTTP or API-backed custom tools |
| `skill-management` | `skill_manage`, `skill_write`, `skill_edit` | find/install/create/edit Skills and Skill Kits |
| `mcp-management` | `manage_mcp` | find/install/test/manage MCP servers (ships with the single `manage_mcp` tool today) |
| `credential-management` | `auth_inspect`, `auth_cleanup`, `auth_bindings`, `auth_test`, `auth_write`, `request_credential`, `chrome_request_login`, `chrome_await_login`, `chrome_cancel_login` | request/inspect/clean up credentials (binds these auth tools on activation, like the other capability kits) |
| `workflow-authoring` | `tool_create`, `workflow_info` | author/test/publish nym-SDK workflow tools (the cookbook: economics, the approve/continuation idiom, delivery targets, cross-run state). Default-on since 2026-08-30 (authoring is safe to surface; execution stays behind the admin approval gate) |
| `callable-thread-builder` | `spawn_thread`, `team_manage` | design callable helper threads and callable teams |
| `trigger-management` | `trigger_config`, `trigger_info` | automations that fire on an outside event (webhook, feed, watched URL, mail, chat). Clock work is a recurring `nym_todo`, not a trigger |
| `hook-management` | `hook_config`, `hook_info` | rules that run inside a turn (prompt, tool call, turn end, slash command) |
| `browser-control` | the `chrome_*` tools | drive the user's Chrome through the browser extension |
| `email-management` | nothing; offers `outlook-mail` (20 tools) and `outlook-organize` (12) | the front door for the user's email: which provider kit, connecting an account, the rules common to all mail work. Default-on since 2026-11-27; the two Outlook kits are bundled but not default-on, and are reached through it |

Beside the kits, two guidance skills bind nothing: `nymeria-resources`
(default-on) and `slash-command-guide`, which is not in the default list
because the `slash_command` tool description points at it.

The trigger and hook kits open with the same four-row chooser (a time: a
recurring `nym_todo`; an outside event: a trigger; an in-turn event: a hook;
fixed steps as code: a workflow), because picking the wrong automation
primitive was the most common failure.

Nymeria initializes the default set (`DEFAULT_GLOBAL_SKILLS` in
`core/user_profile.py`: the guidance skill `nymeria-resources`, which binds
nothing, followed by the nine kits above; widened 2026-08-27 and again
2026-08-30) in each user profile's `enabled_global_skills` list once, so
they are on by default for new threads and their tools load lazily on
activation. Existing profiles are not rewritten: one that still lists the
retired `self-improve` simply stops showing it. `cli-customization`
stays opt-in (CLI-surface specific). The Settings → Skills "Enable
globally" checkbox is the source of truth: unticking one removes it from the
user's default thread skill set and Nymeria will not silently re-add it.

Note for kit authors: the setup wizard's default-checked kit set DERIVES
from `DEFAULT_GLOBAL_KITS` in `core/user_profile.py` (single source of
truth since 2026-08-30; `default_checked_skill_kits` in
`setup/family_catalog.py` is the derivation, pinned by a parity test). A
newly bundled kit is offered in the wizard but NOT auto-checked; users can
enable it globally in Settings → Skills or per thread. Widen the backend
constant only as a deliberate per-kit decision (a structural test gates
that every default kit ships bundled, is not internal, and binds no
admin-only tools), and mark a kit `internal: true` to hide it from the
wizard entirely.

Activate the matching kit for the work: inspect existing capabilities, enable
tools/skills/MCP servers when they already fit, discover/test APIs when needed,
create reusable HTTP or Python tools through `tool_create`, then write or edit
the workflow as a user-scope Skill Kit with `skill_write` or `skill_edit`.
Generated Skill Kits are enabled on the current thread by default through
`ThreadConfig.enabled_skills`; they are not added to `enabled_global_skills`
unless the user later enables them globally in Settings. Codebase
self-modification tools (`claude_code`, `reload_all`, and rollback) stay
separate and admin-only.

## Progressive disclosure (how the context budget stays small)

Three layers:

1. **Always loaded (per turn):** only the `(name, description)` pair of each
   active skill. These live inside the `Skill` meta-tool's *description*
   field. Budget: ~100 tokens per skill, 15k chars total. No skill content is
   ever injected into `soul.md` or the thread instructions.
2. **On activation:** when the agent calls `Skill(name=..., ttl=...)`, the
   full `SKILL.md` body is returned as a `ToolMessage`. Lives in
   conversation history only. The required `ttl` (`Skill(name=...,
   ttl="30m")`) is the lifetime of the kit's bound tools for this activation
   (ignored, with a note, for a skill that binds none); it does not change
   how long the body stays in context. The listing marks kits with
   `binds="..." suggested_ttl="..."` (the value names what the kit brings:
   "N tools", "nested kits", "thread templates", joined with " + ") so a
   cold model can tell a tool-
   binding kit from an instruction-only skill, and the tool's preamble tells
   it to activate a kit FIRST when a task falls in its area.
3. **On demand:** `references/*.md` load only if the skill's body tells the
   agent to `file_read` them. `scripts/*` run only if the body tells the agent
   to use an enabled tool such as `bash_execute` for them. `assets/` are never auto-read.

This is what lets a user keep dozens of skills installed without context
bloat  -  the agent pays tokens only for the skills it actually activates.

### Loadability: any installed skill, not just the visible ones

The `<available_skills>` index carries only the skills ENABLED on the thread
(`(enabled_global_skills ∪ thread_enabled_skills) − thread_disabled_skills`),
which controls whose name/description the agent sees every turn. It does NOT
gate loading: `Skill(name=...)` loads the body of ANY installed skill by exact
name, including one the agent found via `search_skills` that is not enabled on
this thread. This is deliberate: thread enablement decides visibility (which
frontmatter rides in context), not reachability; a thread's
`disabled_skills` likewise only hides a skill from the index, and `Skill()`
still loads it by exact name. A skill that is not installed
at all (e.g. a marketplace result) must be installed first, with
`skill_manage(action="install")` from the `skill-management` kit (the
standalone `install_skill` tool is not on a default thread and cannot be run
by name); search results carry a `next_step` hint saying which case applies.

### Deferred Skill Kits (`defer=true`)

For a Skill Kit, `Skill(name=..., defer=true)` loads the kit's instructions plus
its tools' argument schemas but binds none of the kit's tools; the agent then
runs those tools by name via `tool_invoke` (cache-safe). Nested
`required_skills` are listed as name + description (loadable on demand via
`Skill()`), and any declared thread templates are listed with their compact
schemas. This is the kit-level expression of defer-vs-bind, decided by usage:
one-off use of the kit's tools defers; a multi-step task or future use binds
with `ttl`, because a bound schema sits in the cached tools prefix the model
reads as its tool grammar while a deferred one is prose in history, so binding
calls more reliably. `ttl` is still required by the schema under
`defer=true` and is ignored (the result says so).

A deferred load only offers what the agent can actually run (backlog #417).
Each kit tool is judged by the same by-name gate a `tool_invoke` call hits
(`core/tool_execution.by_name_gate_refusals`) plus the thread's bind state,
and listed as one of:

- runnable: unbound and the gate allows it. Only these get an argument
  schema and the run-by-name recipe.
- already bound: on the thread already (a seed tool such as `spawn_thread`,
  or a protected tool a live kit TTL bound), so it is called directly.
- bind-only: a protected management tool (`tool_search`, `tool_manage`,
  `hook_config`, ...) or another name the gate never dispatches by name. It
  runs only once the kit is bound.
- unavailable: blocked for the caller's role or by the thread's
  `disabled_tools`, listed with the gate's reason and no recipe.

The kit-level steer, `Skill(name=..., ttl=...)`, appears once per result
block and only where that bind would work: a kit bind is strict, so one
role-blocked tool refuses the whole kit, and then every steer is replaced by
that explanation. When the kit holds a thread-disabled tool, the steer says
the bind would re-enable it (a kit bind un-disables before binding). Both
checks cover every tool that bind resolves, nested kits' `required_tools`
included: a role-blocked tool in a nested kit is named in the header, and
that nested kit's entry in the deferred listing says binding it is refused
for the caller's role.

When none of a kit's tools is runnable or bound and it declares no thread
templates or nested skills (today `tool-management`, `skill-management` and
`mcp-management` on a fresh thread), defer is refused up front: the result
lists each tool's reason and carries no kit body (the bind returns it). It
points at `Skill(name=..., ttl=...)` only when some tool is bind-only and
none is role-blocked; a kit blocked only by disables gets no steer, since the
bind would work only by reversing the user's decision.

One exception to "binds nothing" (backlog #170): when a runnable tool or a
thread template needs `tool_invoke` and the thread cannot call it, the
activation binds just `tool_invoke` on a self-cleaning 7-day TTL and
announces it in the result, so defer never points the model at an executor
it lacks. A kit whose tools are all bound or bind-only binds nothing. A
thread that explicitly disabled `tool_invoke` is never silently un-disabled: the result says so and steers to
`ttl` binding instead (unless a role-blocked kit tool makes that bind refuse). On threads running permissive dynamic binding
(`allow_unbound_tool_calls` together with `dynamic_tool_binding`), the
deferred result instead instructs calling the tools directly by name and
nothing binds. See
[tool-hot-loading.md](./tool-hot-loading.md#deferred-execution-tool_invoke-cache-safe-alternative-to-binding).

## Where skills live on disk

Three install scopes (name collisions: user > global > bundled), plus
per-thread enablement, which is a reference by name and not a storage scope:

| Scope | Location | Installed by |
|-------|----------|--------------|
| Thread-enabled | referenced by name in `ThreadConfig.enabled_skills` | per-thread toggle |
| User | `data/skills/users/<user_id>/<skill-name>/` | marketplace install, user scope |
| Global | `data/skills/global/<skill-name>/` | marketplace install, global scope (admin) |
| Bundled | `Nymeria/nymeria/skills_bundled/<skill-name>/` | ships with the repo |

`enabled_global_skills` on the user profile contains skills active by default
on every thread. Nymeria seeds new and unmigrated profiles with
`DEFAULT_GLOBAL_SKILLS` (`nymeria/core/user_profile.py`; the set is listed
under "Bundled default kits" above),
but after that the list is fully user-controlled. Per-thread
`enabled_skills` extends that set; per-thread `disabled_skills` subtracts from
both global defaults and thread-local enables.

## REST API

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/skills` | list installed skills (all scopes for user) |
| GET | `/skills/{name}` | full body + frontmatter |
| POST | `/skills/install` | install from marketplace (body: `{name, source, scope}`) |
| DELETE | `/skills/{name}?scope=user\|global` | uninstall |
| GET | `/skills/marketplace/search?source=anthropic&q=...` | search external registry |
| GET | `/threads/{id}/skills` | resolved active-skill set for this thread |
| GET/PUT | `/settings/global-skills` | get/set `enabled_global_skills` |

Plus: the existing `PATCH /threads/{id}/config` accepts `enabled_skills` and
`disabled_skills` fields.

Skill metadata responses include `required_tools`, `required_skills`,
`child_skills`, `thread_templates` (name + description), `tool_ttl`, `is_skill_kit`, and
`default_active` in addition to the portable Agent Skills fields.

Implementation: the Skills HTTP routes are mounted from
`nymeria/api/routers/skills.py`; runtime Skill Kit tool binding remains in the
`Skill` meta-tool and agent graph path.

## Agent-facing tools

Capability-expansion tools are optional and normally arrive through the focused
management kits, not through the default tool list.
`Skill(name="skill-management", ttl="2h")` binds `skill_manage`, `skill_write`,
and `skill_edit`:

- `skill_manage(action='list'|'search'|'install'|'enable'|'disable'|'inspect'|'status'|'prune', ...)`.
  `list` defaults to `scope="user"`, which shows only user-installed skills;
  pass `scope="all"` to include bundled and global ones. `inspect` returns a
  skill's metadata (required tools and skills, thread templates, TTL, kit
  flag), not its body. `enable` adds the skill to the thread's index only; a
  kit's tools still bind on `Skill()` activation.

Three low-level catalog tools exist that no bundled kit binds and that are
not seed tools; `skill_manage` fronts all three (`list`, `search`, `install`):

- `list_installed_skills(scope='all'|'user'|'global'|'bundled')`
- `search_skills(query, source='installed'|'anthropic', top_k=8)`
- `install_skill(name, source='anthropic', scope='user'|'global')` (refused
  by name through `tool_invoke`)

`skill_write` and `skill_edit` are the preferred authoring facades exposed by
the `skill-management` kit; `skill_write` accepts full SKILL.md markdown plus
optional scripts, and `skill_edit` rewrites an existing SKILL.md while
preserving auxiliary files. `tool_create` (from the `tool-management` kit)
handles reusable HTTP or Python helper tools.

The progressively-disclosed `Skill(name)` meta-tool is *not* in `SEED_TOOLS`  -
it's synthesized per-graph in
`NymeriaAgent._build_skill_meta_tool()` and only appears on threads with ≥1
active skill.

## Semantic search

`search_skills` uses a three-stage fallback chain so natural-language intent
queries find the right skill even when the query and the skill name share no
keywords:

1. **Semantic**  -  the server's configured embedder (the shared
   `core/embedding_client.py` dispatch: any OpenAI-compatible endpoint,
   native Cohere or Gemini, or a local in-process sentence-transformers
   model such as granite) indexed in `sqlite-vec` at
   `EMBEDDING_DIMENSIONS` width, per the `EMBEDDING_*` settings. The
   `local` provider needs no API key. Returns top-k by cosine similarity
   on `name + description + allowed-tools`. Changing the embedder
   (provider, model, width, or input type) wipes the stored vectors;
   the installed namespace re-embeds on the next skill reload (including
   startup) and marketplace namespaces on their next TTL refresh.
2. **BM25 / FTS5**  -  sqlite `FTS5` full-text search with Porter stemming,
   ranked by `bm25()`. No model, no network. Kicks in when semantic is
   unavailable or returns no results.
3. **Substring**  -  last-resort case-insensitive substring match over names
   and descriptions.

The tool's JSON response always includes a ``mode`` field (`"semantic"`,
`"bm25"`, or `"substring"`) plus a ``warning`` when running degraded:

```json
{
  "count": 3,
  "mode": "bm25",
  "warning": "semantic search unavailable (EMBEDDING_API_KEY not set; semantic search disabled); falling back to keyword search. Configure server embeddings (the EMBEDDING_* settings) for better skill discovery.",
  "results": [{"name": "pdf", "description": "…", "score": 0.71, "scope": "user"}]
}
```

The index is namespaced. Installed skills live in the `installed` namespace
and get rebuilt on every `SkillManager.reload()` (i.e. after an install,
uninstall, or reload-skills tool call). Marketplace entries live in
`marketplace:<source>` namespaces and are refreshed lazily with a 15-minute
TTL when the agent searches `source="anthropic"`.

Index storage: `data/skills/index.db` (sqlite). Zero new Python deps  -
`openai` is installed transitively by the OpenAI/LangChain dependencies, and
`sqlite-vec` is installed through `requirements-sqlite.txt`, which
`requirements.txt` includes for the default local backend.

### Marketplace fetch performance

The Anthropic marketplace fetcher downloads the entire `anthropics/skills`
repo as a single tarball (~few MB) via GitHub's codeload endpoint and
caches the bytes for 15 minutes. Both `list()` (parse all SKILL.md
frontmatter in-memory) and `fetch()` (extract a single skill's subtree)
share that cache  -  a typical "search → install" flow hits the network
exactly once.

## Marketplace

Phase 1 supports Anthropic's `anthropics/skills` repo only, fetched via the
GitHub Contents API. ClawHub (`openclaw.io`) and arbitrary git URLs are
stubbed with fixed interfaces  -  Phase 2 will wire them without any API change.

Marketplace list results are cached for 15 minutes per source. The install
path runs a light suspicious-pattern scan (`curl … | sh`, `rm -rf /`, fork
bombs) and logs warnings; it does not hard-block.

## Graph cache invalidation

`NymeriaAgent._get_memory_hash()` folds in a skills fingerprint (name, scope,
description hash, allowed_tools, Skill Kit required tools/TTL, the
`required_skills` list plus each nested dependency's one-level resolution,
the `child_skills` list, and a digest of declared `thread_templates`, for each active skill). Any of
these invalidate the per-(user, thread) graph cache:

- User toggles a skill in `enabled_global_skills`
- Thread flips `enabled_skills` or `disabled_skills`
- A `SKILL.md` description, allowed-tools, required tools, required skills,
  thread templates, or Skill Kit TTL changes on disk (including edits to a
  NESTED kit an active kit merely requires)
- A skill is installed or uninstalled via the REST endpoints

The body itself is re-read from disk at activation time, so edits to a
skill's body (not frontmatter) propagate immediately without a cache flush.

## Desktop UI

- **Settings → Skills**  -  install, uninstall, and toggle globally-enabled
  skills. "Browse Marketplace" opens a modal for searching
  `anthropics/skills`. Skill Kits show required-tool chips in their rows.
- **Thread Settings → Skills**  -  per-thread enable/disable of any installed
  skill, showing which are already active via the global default and which
  tools a Skill Kit will bind on activation.
- Skills panels force-refresh installed, global, and thread skill state on
  open. Agent-authored changes from `skill_write`, `skill_edit`,
  `skill_manage`, `install_skill`, and Skill Kit reload events also refresh
  the desktop stores, so a newly written Skill Kit appears without a full app
  reload.
- **Chat rendering**  -  when the agent fires `Skill(name=...)` the invocation
  renders as a distinguishable `SkillCard` (colored border, markdown-rendered
  body) rather than a generic `ToolCallCard`.

## Agent-authored skills

`skill_write` is the agent-facing write path for generated Skills and Skill
Kits. It accepts full SKILL.md markdown plus optional bundled scripts.
`skill_edit` renames or rewrites an existing generated Skill package while
preserving auxiliary files (a rename carries `scripts/`, `references/` and
`assets/` to the new name; a rename onto another skill you own, with
`overwrite`, replaces that skill whole). Generated skills are user-scope by default; global
publish/edit requires admin. Both tools strictly validate Skill Kit
`required_tools` and refuse to publish a user skill that would shadow an
existing bundled/global skill.

`skill_write` and `skill_edit` with `activate_current_thread=true`, and
`skill_manage(action="enable")` always, add the skill to
`ThreadConfig.enabled_skills`, reload the skill manager as needed, and
invalidate graph caches. That is index visibility only: a kit's tools still
bind on `Skill()` activation. Under dynamic binding the next model step picks
up the refreshed index; in legacy rebuild mode they also queue a same-turn
reload with `source="skill_write"`, `source="skill_edit"`, or
`source="skill_install"` and a matching reason, whose `tool_reload` may carry
an empty `tools` list because the refreshed capability is the `Skill`
meta-tool index, not a newly bound normal tool.

Marketplace installs or thread enables through `skill_manage` use
`source="skill_install"`.

## Security posture

- Skill bodies execute nothing themselves  -  they are instructions to the
  model. Actual side effects go through Nymeria's existing tools
  (`bash_execute`, `file_write`, etc.) which already honor the thread's
  enabled-tools and disabled-tools lists.
- Skill Kits can only bind tools that the same user could enable through
  `tool_manage(action="enable")`; invalid, unloadable, and admin-blocked
  dependencies fail strictly with no partial writes.
- `allowed-tools` frontmatter is advisory and portable. Nymeria only appends
  a missing-tool notice when an entry is also a known Nymeria tool name that
  is absent from the current thread; portable names like `Read`, `Write`, and
  `Bash(...)` do not warn.
- Marketplace installs land in `users/<user_id>/` by default; promoting to
  `global/` is an explicit UI action. A suspicious-pattern scan flags obvious
  red flags in SKILL.md and scripts.
- Bundled skills cannot be uninstalled at runtime (they're part of the repo).

## Future improvements

- **Local-server embeddings**  -  shipped: `EMBEDDING_PROVIDER=local` runs an
  in-process sentence-transformers model with no key, and an OpenAI-compatible
  `/v1/embeddings` endpoint still works via `EMBEDDING_BASE_URL` +
  `EMBEDDING_API_KEY`. The vector width follows `EMBEDDING_DIMENSIONS`.
- **Agent-authored skill resources**  -  v1 writes only `SKILL.md`; future work
  can add validated reference files, assets, and scripts when a concrete use
  case needs them.
- **ClawHub + arbitrary git URL marketplaces**  -  the `marketplace.py`
  fetcher stubs are ready for Phase 2.
- **Skill version pinning and semver resolution**  -  currently always
  grabs `main`.
- **Graph RAG-Tool Fusion / hybrid retrieval**  -  combining semantic +
  BM25 with reciprocal rank fusion beats either alone past ~100 skills.
  Not worth the code until the installed library outgrows ~50 skills.

## References

- Anthropic spec + reference skills: https://github.com/anthropics/skills
- Skills module: `nymeria/skills/` (loader, meta-tool factory, marketplace, embedding index)
- Agent-facing tools: `nymeria/tools/search_skills.py`
- Desktop UI: `nymeria-desktop/src/lib/components/skills/`, `stores/skills.svelte.ts`
- [Anthropic `tool_search_with_embeddings` cookbook](https://github.com/anthropics/claude-cookbooks/blob/main/tool_use/tool_search_with_embeddings.ipynb)  -  canonical embedding-search pattern that this implementation mirrors (differs only in embedding model: we reuse Nymeria's configured embedder, remote or local, instead of a hardcoded `all-MiniLM-L6-v2`)
