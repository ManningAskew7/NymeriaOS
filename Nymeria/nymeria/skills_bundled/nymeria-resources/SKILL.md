---
name: nymeria-resources
description: Map of where Nymeria keeps hooks, triggers, skills, custom tools,
  workflows, teams, thread configs and prompts on disk, and the rules for
  reading or editing them as files. Load this when you want to inspect or
  change one through the file tools instead of its own tool, when a file tool
  refuses a path, or when a hand-edited setting does not apply. Guidance
  only; binds no tools.
---

# Nymeria Resource Filesystem

Almost every agent-owned Nymeria resource is a plain file under one
directory, the **resource root**. The generic file tools (`file_read`,
`file_list`, `file_edit`, `file_write`, `bash_execute`) are a supported way
to inspect and adjust those files. The purpose-built tools remain the
validated route, and each lives in a kit: `tool_create` (`tool-management`,
`workflow-authoring`), `hook_config` (`hook-management`), `trigger_config`
(`trigger-management`), `skill_write` (`skill-management`), `team_manage`
(`callable-thread-builder`), `manage_mcp` (`mcp-management`).

This skill is the durable map. The live per-deployment index is `README.md`
at the resource root.

## Finding the root

- The `bash_execute` and `file_*` tool descriptions carry a
  "Nymeria resource root" line with the resolved absolute path. Trust that
  line over any remembered path.
- Bare metal and slim: `<project_root>/data`, so relative `data/...` paths
  work from the default working directory.
- Docker: `/data` (a volume), with an `/app/data` symlink so the same
  relative `data/...` paths work. The code tree (`/app/nymeria`) is
  read-only there; resources are not.
- Read `README.md` at the root first: it is generated from the running code
  at every startup and lists each store's path, scope, hot-load behavior and
  edit posture. `schema/*.schema.json` beside it describe the JSON formats.
  `file_list` on the root shows what exists and marks what is refused.

## The stores

| Store | Path under the root | File-editable? |
| --- | --- | --- |
| Custom tools and workflow definitions | `custom_tools/<id>.json` (the code of a Python or workflow tool is the `source_code` field inside it) | yes, but an edit to what the tool runs makes it inert until it is approved again |
| Lifecycle hooks | `hooks/<user>.json` | yes |
| Triggers | `triggers/<user>.json` | yes |
| Skills and kits | `skills/global/<name>/SKILL.md`, `skills/users/<id>/<name>/SKILL.md` | yes |
| Callable teams (name, description, team memory) | `teams/<user>.json` | yes |
| Thread configs | `thread_configs/<thread_id>.json` | yes |
| Prompt overrides | `system_prompt.md`, `dream_prompt.md`, `dream_kickoff.md` (absent means the built-in default) | read by anyone, written only on an admin's turn |
| MCP servers | `mcp_servers/<id>.json` | NO. The file tools refuse this directory, reads included. Use `manage_mcp` (`mcp-management` kit) |

`<user>` and `<id>` are account ids. `custom_tools/revisions/` holds old
copies of tool source kept as a record; nothing reads them back, so editing
one changes nothing.

A kit is an ordinary skill whose frontmatter declares tools, other skills or
helper threads under `metadata.nymeria`. Bundled skills ship inside the
package; do not edit those files (an upgrade replaces them, and on Docker
they are read-only). To change one for this deployment, write a skill under
a different name with the `skill-management` kit. A skill file placed
by hand under `skills/users/` or `skills/global/` with a bundled skill's
name takes precedence over it, which also hides every later update to the
built-in one, so do that only when the user asks for exactly that.

## Editing rules

1. **Check hot-load before relying on a raw edit.** The README's hot-load
   column is authoritative for the deployment you are on. Where it says
   "yes", an edit is picked up on next use. Anything else means the store is
   read at startup or generated: apply the change the way the column says
   (a settings update, a restart), or it silently does nothing.
2. **Approval gates stay in force.** Every custom tool definition, of all
   four types (HTTP, MCP, Python, workflow), is checked against an approved
   content hash on every call. A raw edit to what the tool runs (its
   request, code or launch command) is allowed, but the tool then refuses to
   run ("approval_required") until it is approved again, and a file edit
   cannot do that: an admin re-saves it in the tools admin UI, or approves
   the workflow's new revision. `tool_create` cannot re-approve a hand
   edit, only replace the tool (retire, then publish again), so for an HTTP
   tool make the change through `tool_create` in the first place. This is
   by design; do not try to work around it.
3. **Credentials are off limits.** The file tools refuse, for everyone and
   for reads too: the account vault and OAuth token caches (`auth_tokens/`,
   the account database), `mcp_servers/` (its files can hold secrets and a
   launch command), the deployment's saved settings file, and `/proc` (it
   exposes the running deployment's whole environment). Use the credential
   tools (`credential-management` kit), `manage_mcp`, and the settings
   commands below instead. When a resource file legitimately NEEDS a secret
   (a custom tool's auth header), reference it instead of inlining it:
   `${credential:ID.FIELD}` resolves from the vault at use time, so the file
   on disk never holds the secret.
4. **The global prompt overrides are admin-only to write.** Each of
   `system_prompt.md`, `dream_prompt.md` and `dream_kickoff.md` replaces a
   prompt for every user of the deployment: reads always work, writes and
   edits succeed on an admin's turn and are refused otherwise. If you are
   refused, do not route around it with `bash_execute`; say what you wanted
   to change and ask. To steer one thread instead, use its per-thread
   instructions, which need no admin.
5. **Do not fight the tools.** Never raw-edit a store that the current turn
   is also mutating through its tools; store writes are whole-file
   last-writer-wins.
6. **Clients will not see raw edits immediately.** Raw edits emit no UI
   events; desktop and mobile panels refresh on next fetch.
7. **Mind the blast radius on per-user files.** `hooks/<user>.json`,
   `triggers/<user>.json` and `teams/<user>.json` each hold that user's
   entire store in one file. A malformed write gets the file moved into a
   `quarantine/` folder beside it and the store loads empty; the fix is to
   repair the quarantined copy and move it back. Validate JSON against
   `schema/` before writing, and prefer `file_edit` (a targeted replace)
   over whole-file rewrites.
8. **Operational state is not yours to edit.** Execution logs, approvals,
   run traces, workflow state, backups, logs, databases, and the
   `<store>.json.sig` sidecars beside the hook and trigger stores: readable
   for debugging, but edits can corrupt runtime state. The README lists them.
9. **Verify by the mechanism, not by a read-back.** Reading a value back
   proves the file holds it, never that the running system uses it. Confirm
   the way that store actually applies changes (invoke the thing, check the
   hot-load column, look for the event), and when you cannot confirm, say
   the change is written but unapplied instead of reporting success.

## Deployment settings are a different thing

Settings (model, providers, feature switches) are not a resource store and
follow none of the rules above.

**Change a setting with `/settings set` or `/env set`**, through
`slash_command`. Both are admin-only. That path writes the setting, applies
it to the running process, rebuilds the agent's graph when an LLM, tool or
credential field changed, and tells you whether a restart is still required.
On Docker, `/settings clear` removes a setting saved that way so the
installed value applies again. Some settings are refused on an agent's turn
by design: ask instead of routing around them.

Where the settings live depends on how Nymeria was installed:

- Slim and bare metal: env files (`.env`, `config.env`) at the PROJECT
  root, not the resource root. They are the user's operational state.
- Docker: there is no env file to hand-edit inside the container. Saved
  settings live in a settings file inside the resource root that the file
  tools refuse. The commands above are the only route.

**A raw edit to an env file changes nothing until you ask for it.** The
files are read once, at startup, and nothing re-reads them behind the
running process's back. Two ways to apply one:

- `/settings reload` re-reads the files and applies what moved, without
  ending in-flight turns. It answers with the fields that changed and
  whether any still need a restart. Admin-only.
- A restart applies everything.

**Edit a key's existing line instead of appending a second one.** Every
reader takes the LAST occurrence, so while both lines exist a read-back can
show you the wrong one.

**A key you just added to an env file is not in the environment yet**, so a
`${env:NEW_VAR}` reference will not resolve until a reload or restart. Put
the value in the vault and use `${credential:...}` if you need it now.

**A restart is not yours to take.** It ends in-flight turns, open streams
and background jobs. Prefer `/settings reload` when it suffices, and when a
restart is needed, say what you changed, say why a reload will not cover
it, and let the user pick the moment.

## Weight of a raw edit

A written hook is a standing instruction injected into future turns; a
written trigger is autonomous action; team memory is read into every member
thread; a prompt-override edit changes the persona of every thread in the
deployment. Treat raw writes to those stores with the same care as granting
yourself new powers: do it because the user asked, say so in your reply,
and keep the change minimal.

## When to use which surface

- **Purpose-built tool** (activate its kit): creating something new,
  anything the tool validates (schemas, names, approval flows), anything the
  user will watch from a client UI.
- **Raw files**: bulk inspection (`bash_execute` with grep over the root;
  on Docker the credential-holding stores are hidden from shell commands
  too), surgical edits to existing definitions, diffing, backup and restore
  of your own resources, and anything the tools do not expose yet.
