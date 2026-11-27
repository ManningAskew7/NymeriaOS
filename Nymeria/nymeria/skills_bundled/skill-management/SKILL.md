---
name: skill-management
description: Find, install, create, and edit Skills and Skill Kits. Load this
  when a capability or workflow will come up again and should be saved as
  durable instructions, optionally bundled with the Nymeria tools, helper
  threads or other kits it needs, so future threads do not rediscover the
  setup, whether to search and install existing skills, author a new Skill
  or Kit, or revise one. Not for a one-off task, and not for unattended code
  routines (use workflow-authoring).
metadata:
  nymeria:
    required_tools:
      - skill_manage
      - skill_write
      - skill_edit
    tool_ttl: 2h
---

# Skill Management

A Skill is saved know-how: instructions a future thread loads when it needs
them. A Skill Kit is a Skill that also brings what the instructions need:
tools that bind when it is activated, other kits, or helper threads. Saving
one means the next thread does not rediscover the tools, the order of steps,
or the traps you just worked through.

The three tools' descriptions carry their arguments. This kit is about what
to save, in which shape, and how to write it so it works for a reader who
was not in this conversation.

## Should this be a skill at all?

After working out something that will recur, do not let it evaporate when
the thread ends. Pick the shape by how it will be used:

- Used once: save nothing.
- Instructions (and maybe tools) that any thread should be able to pick up
  and follow inline: a Skill or Skill Kit. This kit.
- A persistent specialist with its own conversation and memory that gets
  asked for things by name: a callable thread (`callable-thread-builder`
  kit). A kit can also carry such a helper with it; see thread templates
  below.
- Fixed steps that should run as code, unattended, with no agent reasoning
  each time: a workflow (`workflow-authoring` kit).

## Find before you write

1. `skill_manage(action="search", query=...)` searches every installed
   skill by meaning, built-in ones included. Anything it returns loads right
   now with `Skill(name=..., ttl=...)`; an installed skill needs no install
   and no enable.
2. To browse instead of search, `skill_manage(action="list", scope="all")`.
   The `scope="all"` matters: the default lists only skills the user
   installed or wrote, so the built-in kits would be missing.
3. Nothing installed fits: `skill_manage(action="search", query=...,
   source="anthropic")` searches the public marketplace, and
   `skill_manage(action="install", name=...)` fetches a result. Tell the
   user before installing third-party instructions, and read what you
   installed (`Skill` loads it) before relying on it.

Write a new one only when nothing suitable exists.

## Choose the kit's contents

Everything beyond instructions is declared in the frontmatter under
`metadata.nymeria`. Add only what the instructions actually use:

- `required_tools`: the exact tools the steps call. Activation binds them
  for a window, and it is strict: one unknown or forbidden tool fails the
  whole kit. Use real names (find them with the `tool-management` kit); if
  the workflow needs a tool that does not exist yet, build and publish it
  there first, then require it here.
- `tool_ttl`: your suggestion for how long those tools stay bound. Match it
  to how long one sitting with this kit usually lasts.
- `required_skills`: other skills or kits this one builds on. Activating
  your kit loads their instructions and binds their tools together with
  yours, in one step. Use it instead of copying another kit's instructions
  into your own. It goes one level deep: a kit you require does not pull in
  what IT requires, and it brings a required kit's tools, not that kit's
  helper threads.
- `thread_templates`: helper threads the kit carries. Each appears as a tool
  while the kit is active and the thread is created the first time it is
  called. Use one when part of the job is better done by a separate
  specialist (its own context, model or tools) than inline.
- Scripts: small helper files under `scripts/` that the body tells the
  reader to run. Worth it when a step is mechanical and exact (parsing,
  converting, checking), so it is not re-derived each time.
- Reference files: an installed skill may ship `references/` documents its
  body points at, but `skill_write` and `skill_edit` cannot create or change
  them. For a skill you author, long material goes in the body, or behind a
  script that prints it.

A plain Skill with none of these is often the right answer. Instructions
alone are cheaper to load and cannot fail to bind.

## Write it for a cold reader

The reader is a future thread with none of this conversation. It sees only
the `description` until it decides to load the skill, then only the body.

- Name the durable capability, not today's task: `weather-alerts`, not
  `check-sydney-weather-today`.
- The description decides whether the skill is ever loaded. Say what it
  does, then when to load it ("Load this when ..."), then what it is not for
  if a neighbouring skill could be confused with it. Use the words a user
  would use for the task.
- The body is operating instructions: the goal, the steps in order, which
  tool for which step, what a good result looks like, and the traps you hit.
  Include the non-obvious things you learned the hard way; leave out what
  any capable reader would do anyway.
- Do not restate a tool's arguments; the reader will have the tool's own
  description. Say when and why to call it.
- Never put a secret, a token or a personal detail in a skill. Refer to
  credentials by what they are for; the `credential-management` kit is how a
  future thread obtains them.
- Prefer user scope. Global puts it in front of every account on the
  deployment; use it only when the user asks and is an admin.

Then `skill_write`. By default the new skill is listed on this thread. Listed
is not bound: to use a kit you just wrote, activate it with
`Skill(name=..., ttl=...)` like any other. Do that once as a check: if the
kit fails to bind, a future thread would have hit the same wall.

## Revise one

`skill_edit` changes a skill the user owns: patch the description, body or
tool list, or replace the whole file. Fix a skill when a thread followed it
and it turned out wrong or thin, rather than writing a near-duplicate.

Built-in skills cannot be edited, and a new skill cannot take a built-in
name. To change how a built-in kit behaves for this user, write a new skill
under a different name (it can `required_skills` the built-in one and add
to it) and tell the user they now have both.

To keep a skill improving without being asked, give the thread a recurring
TODO (`nym_todo` with a `scheduled_for` and a `recurrence`) whose task says
exactly what to review and what to change, for example "weekly: reread the
last runs of inbox-triage and fix the skill where it went wrong". It runs as
an ordinary visible turn. Dreaming, the background self-reflection feature,
is experimental; do not rely on it for this.

## Housekeeping

`skill_manage(action="enable")` and `"disable"` only add or remove a skill
from this thread's index of visible skills. Neither binds or unbinds a
kit's tools, and a disabled skill still loads by exact name. (One
exception: a kit that carries helper threads shows those helper tools on any
thread that lists it, for as long as it stays listed.) `status` shows what
the thread lists. `prune` tidies that list: it drops entries for skills that
no longer exist and ones whose last recorded use is long past. A skill that
was listed and never used is left alone.

## Not the right kit?

- Finding, enabling or building the tools a kit should require:
  `tool-management`.
- A persistent specialist rather than instructions: `callable-thread-builder`.
- A routine that should run as code on a schedule or event:
  `workflow-authoring`.
- An external service as an MCP server: `mcp-management`.
- A credential the skill's tools need: `credential-management`.

## Output

Tell the user what was saved and under what name, whether it is a plain
Skill or a Kit and what the kit brings (tools, helpers, other kits), how to
call on it in future, and whether you activated it here to check it binds.
Mention anything it still depends on that only they can provide, such as a
credential.
