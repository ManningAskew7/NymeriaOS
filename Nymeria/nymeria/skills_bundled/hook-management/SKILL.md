---
name: hook-management
description: Create, inspect, test, and troubleshoot Nymeria lifecycle hooks,
  rules that run when a prompt arrives, a tool is about to run or has run, a
  turn ends, or a slash command is submitted. They can add context, block or
  rewrite a tool call, hold one for the user's approval, notify, or run a
  workflow. Load this when the user wants something to happen automatically
  around turns or tool calls, wants a guardrail on what you may do, or asks
  why a hook fired or stayed silent. Not for time- or event-driven automation
  (use nym_todo or trigger-management).
metadata:
  nymeria:
    required_tools:
      - hook_config
      - hook_info
    tool_ttl: 2h
---

# Hook Management

A hook is a standing rule: WHEN an event fires inside a turn, and an optional
filter passes, run one action. Hooks fire on every matching turn from then
on, including autonomous ones (a TODO or trigger waking the thread), so a
hook is a durable change to how this thread, or all the user's threads,
behave. Treat creating one with that weight.

First check a hook is the right primitive:

| It should run when... | Use | Where |
| --- | --- | --- |
| a time arrives, once or on a cadence | a scheduled or recurring TODO: `nym_todo` | a default tool, no kit needed |
| something outside Nymeria arrives or changes (webhook, feed, URL, mail, chat) | a trigger | `trigger-management` kit |
| something happens inside a turn (the five events below) | a hook | this kit |
| the reaction is fixed steps that should run as code | a workflow, which a hook can run | `workflow-authoring` kit |

## Pick the event, then the action

`hook_config` documents every argument; this is the map for choosing.

| The user wants... | Event | Action |
| --- | --- | --- |
| a standing reminder or context on every turn | `prompt_submit` | `inject_context` |
| a note attached whenever certain tools return | `post_tool_use` | `inject_context` |
| "when you finish, also do X" | `done` | `inject_context` (its text becomes a follow-up prompt) |
| a tool call refused when its arguments look a certain way | `pre_tool_use` | `block_if_matches` |
| a tool call's arguments corrected before it runs | `pre_tool_use` | `rewrite_arg` |
| to be asked before a risky tool call goes ahead | `pre_tool_use` | `require_approval` |
| the same three guardrails on a slash command | `command_submit` | `block_if_matches`, `rewrite_arg`, `require_approval` |
| to be told, or to have a TODO filed, or an external URL called, when something happened | `post_tool_use`, `done` or `command_submit` | `notify`, `create_todo`, `webhook` |
| logic too involved for a canned action | any | `run_workflow` (a published, approved workflow decides) |

`run_command` (a shell command as the hook's logic) exists but needs an
admin and a deployment setting; `hook_config` refuses it otherwise. Reach
for `run_workflow` first.

Two ready-made templates ship: a context-nearly-full advisory and a one-shot
"when this turn ends, do X" prompt. `hook_info(action="templates")` lists
them and `hook_config(action="install", template_id=...)` installs one. Use a
template when it fits instead of hand-building the same thing, and pass
`scope` when you install: a template comes with its own default scope, and
the advisory's is every thread.

## Narrowing when it fires

Three filters, all optional, all ANDed:

- `matcher` picks WHICH tools (or, on `command_submit`, which slash
  commands). For tools it matches names exactly as they appear in your tool
  list. `file_edit|file_write` works; a name from another product, a partial
  name, a wildcard or a space around the `|` is saved without complaint and
  never fires. Check the names against your own tools. (Command matchers are
  the one place a trailing `*` works, to cover a command family.)
- An action's `conditions` (for the three guardrail actions) match the
  call's ARGUMENTS: "block `bash_execute` when `command` contains
  `rm -rf`" is a matcher of `bash_execute` plus a condition on the
  `command` argument.
- `fire_conditions` gate the whole hook on the situation: which event data,
  whether the turn is autonomous, how full the context is. Combine with
  `once` for "tell me once when context passes 85%". `single_use` makes a
  hook that deletes itself after it runs; do not pair it with
  `fire_conditions` on a `notify`, `create_todo` or `webhook` hook, which
  can then delete itself without having acted.

## Workflow

1. `hook_info(action="list")`, and `detail` on anything that looks related.
   Adjust an existing hook instead of stacking a second one that does almost
   the same thing; two hooks on one event both fire. When adjusting, an
   update's `params` REPLACES the action's whole config: copy the current
   one from `detail` and send it back complete. A guardrail updated with
   partial `params` loses its conditions and then catches every call.
2. Settle scope with the user before creating: `thread` (this conversation,
   the default) or `global` (every thread of theirs). Scope cannot be changed
   later; re-scoping means delete and re-create. Prefer `thread` unless they
   ask for everywhere.
3. Create with `hook_config`. Keep injected text short: on `prompt_submit`
   it rides every turn from now on.
4. `hook_info(action="test", hook_id=...)` renders the text against sample
   data without firing. A placeholder still showing as `{typed}` in the
   render is misspelled. The test does not judge the matcher or any
   conditions.
5. Prove it for real where that is cheap, minding when a new hook starts to
   apply: a `done` hook fires when THIS turn ends, but a tool hook
   (`pre_tool_use`, `post_tool_use`) only applies from the NEXT turn, so a
   tool call later in this same turn will not trigger it. Tell the user it
   is armed from their next message, and check
   `hook_info(action="log", hook_id=...)` then.

## Guardrails are for the user, not for you

A `block_if_matches` or `require_approval` hook restricts YOUR future
actions on the user's behalf. Build exactly the rule they asked for, tell
them what it will and will not catch (a matcher on one tool does not cover
another tool that can do the same thing), and never weaken, disable or
delete a guardrail hook unless the user asks. An approval a hook holds is
resolved by the user, never by you.

A `require_approval` hook also holds calls made in autonomous turns (a TODO
or a trigger waking the thread), when nobody may be there to answer; an
unanswered request is denied when its window closes. If the user wants to be
asked only while they are present, add a `fire_conditions` entry on
`is_autonomous`.

## "My hook did not fire" (or fires too much)

`hook_info(action="log", hook_id=...)` separates the cases. An entry is
written whenever the hook is selected for an event (right event, matcher
matched), before its `fire_conditions` are judged:

- An entry with outcome `no_op`: it was selected and did nothing. Usual
  causes, in order: the `fire_conditions` did not hold; a `once` hook had
  already fired; the text came out empty; the action's own `conditions` did
  not match the call's arguments.
- An entry with outcome `ok` on a `notify`, `create_todo` or `webhook` hook:
  it was dispatched. That is not proof of delivery. A refused or failed
  request still reads `ok`, and so does one whose `fire_conditions` did not
  hold. Confirm the side effect where it lands.
- An entry with an error, timeout, illegal or saturated outcome: the action
  failed or never got to run. The entry says why.
- No entry at all: it was never selected. Check, in order: was the event one
  that actually happened (a `pre_tool_use` hook cannot fire on a turn with
  no tool call); does the `matcher` name a real tool, spelled exactly; is
  the hook `enabled` (`detail`); is its scope this thread; was it created
  during the turn you are checking (tool hooks apply from the next turn).
- All of that checks out and there is still no entry: hooks can be switched
  off above the hook itself, and `detail` does not show it. The thread's
  config file holds a thread-wide `hooks_enabled` switch and per-hook
  `hook_overrides` (the `nymeria-resources` skill says where that file is
  and how to read it), and the deployment has a hooks setting of its own.
  Say what you found, or ask the user to check those two places.

The log keeps a limited number of recent entries across all of the user's
hooks, so an old entry may have rolled off; a chatty hook with
`fire_conditions` writes a `no_op` on every matching event.

Fires too often: tighten the matcher, add `fire_conditions`, or set `once`.
A `done` hook that keeps a turn going is capped, but one that re-prompts on
every turn end is rarely what the user meant; `single_use` is usually the
right shape for "after this, do X".

## Not the right kit?

- A time or a cadence: `nym_todo` (default tool).
- Something outside Nymeria changing: `trigger-management`.
- The logic belongs in saved code: `workflow-authoring`, then come back here
  for a `run_workflow` hook.

## Output

Tell the user the hook's name and id, when it fires (event plus any matcher
and conditions) in plain words, what it does, its scope, and whether it is
enabled. Say what you verified: a dry-run render, or a real fire seen in the
log. For a guardrail, state plainly what it does not cover.
