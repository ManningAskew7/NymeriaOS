---
name: slash-command-guide
description: What `/help` leaves out about the slash_command tool, meaning who a
  change affects, when it takes effect, which command answers which question,
  and when a native tool does the job better. Load this before changing a
  model, provider, thinking level, tool set or server setting through a
  command, or when a command succeeded but nothing seems different. Guidance
  only; binds no tools.
---

# Slash Command Guide

`/help <command>` gives exact syntax. This covers what it does not: who a
change affects, when it applies, and which command to pick.

## Who does a change affect?

The default differs per command:

| Sent without a scope word | Changes |
| --- | --- |
| `/think`, `/tools enable`, `/tools disable`, `/skills enable`, `/skills disable`, `/memory limit`, `/sequential-tools`, `/hooks create` | This thread |
| `/model <id>` | **The server default**, for every user and every thread without its own model. This conversation only: `/model <id> thread` |
| `/provider switch <name>` | The server default AND this thread. This conversation only: add `thread` |
| `/fallback`, `/background`, `/settings`, `/env` | The server; there is no thread form |
| `/hooks install` | The template's own scope, possibly every thread. Pass `--scope thread` |
| `/triggers create` | Fires into a thread of its own. To wake this one: `--thread current` |

"Switch to X" said in a chat means this conversation: use the thread form
unless the user clearly asked for more. `global` on `/tools`, `/hooks` and
`/skills enable` means all of this user's threads. Anywhere else, `/skills
install` included, it means every user on the server.

On a non-admin account the server rows are out of reach: a bare `/model <id>`
is refused, a bare `/provider switch` moves only this thread, and an admin has
to run the rest. No command configures another thread's model or tools.

## When does it apply?

- **Tools:** on your next step, in this same turn. With `global`, from the
  next turn.
- **Model, provider, thinking level** (the `llm_*` settings too): from the
  next turn. This turn finishes on what it started with, although
  `/model show`, `/context` and `/thread show` report the new value at once.
  A message sent while you work joins this turn, so tell the user it applies
  once this turn has ended.
- **Other settings:** at once, unless the reply says a restart is needed.

If the work in front of you needs another model now, give that part to a
helper (`spawn_thread` takes an `llm_model`). With full command access you can
also set the model and then send `/compact --resume <next step>`: the turn
continues on the new model, but from a summary of everything so far.

No command clears a thread's own model once set: it stops following the server
default until the user resets it in the app. Note the old value first and give
the user the line that puts it back. (Thinking can be cleared: `/think off`,
then `/think on`, returns to the server's level.)

## Which command answers the question?

| Question | Command |
| --- | --- |
| What model is set here, and on the server? | `/model show`. `/doctor model` shows only the server's |
| What thinking level, and which are supported? | `/think`. `/status` shows only the server's |
| How close is auto-compaction? | `/usage`, as of the end of your last turn |
| What is customized on this thread? | `/context`, under Thread Overrides; `/thread config` for skills and prompts |
| Why did scheduled work fail, or not run? | `/activity list 20 --type task_failed`, or `--type task_skipped` |
| Why was a trigger or hook silent? | `/triggers list` or `/hooks list` first: a disabled or paused one leaves no history. Then `/triggers history <id>` or `/hooks history <id>`, then `/triggers test <id>` or `/hooks test <id>` (nothing fires) |

`/thread history` (200 characters per message) and `/artifacts list` reach
back only to the last compaction; use `rag_search` for older conversation. In
`/skills list`, "inactive" means only "not enabled on this thread
specifically": the skill still loads. Results are cut at 12,000 characters, so
narrow with a category, limit or filter.

## When is a native tool better?

| Instead of | Use | Because |
| --- | --- | --- |
| `/memory`, `/notepad` | `memory_add`, `memory_edit`, `memory_read` | `/memory list` cuts long values and stops at 25 |
| `/todos add` | `nym_todo` | Without `--schedule` the command fires in one day. Exception: only the command can make an item that never fires, with `--schedule none` |
| `/tools enable` | `tool_invoke` for one use, `tool_manage` (`tool-management` kit) for one task | The command never expires, and changing your tool list costs a prompt-cache miss |
| `/skills enable` | `Skill` | Enabling only lists a skill; `Skill` loads any installed one by name |
| `/thread create` to get work done | `spawn_thread` | The command makes an empty thread that nobody works in |
| `/triggers create`, `/hooks create` | `trigger-management`, `hook-management` kits | They carry the source fields, conditions and testing steps |

## Recipes

**Change this conversation's model.** `/model list`, then
`/model <id> thread`. An unlisted id is refused with near matches: pick one.
Only if the user insists on that exact id: `/model <id> --force thread`, in
that order.

**Change a server setting.** `/settings get <key>` for the old value (or
`/env`, when it does not know the key), then `/settings set <key> <value>`.

**A restart is needed.** `/restart api` ends every running turn on the server,
yours included, and your reply is lost. Say what needs it and let the user
pick the moment. It does not restart separate worker or bot containers.

**Secrets.** `/env get` prints the raw value into this conversation. `/env`
masks values but lists only core keys, and neither sees the credential vault.
To check for a credential or ask for one, use `auth_inspect` and
`request_credential` (`credential-management` kit), never a value pasted in
chat.

**Give the user a shortcut.** `/alias create deep think high` gives them
`/deep`. Single words only, no quotes.

**Only the user may run it.** Give them the exact line to type, such as
`/clear` or `/hooks approve <id>`, and say what it will do.
