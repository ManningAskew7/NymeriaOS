---
name: trigger-management
description: Create, inspect, test, and troubleshoot Nymeria triggers,
  automations that fire when something outside Nymeria happens, such as a
  webhook delivery, a new RSS/Atom item, a watched URL changing, an email,
  or a chat message. Load this when the user wants Nymeria to watch
  something and act when it changes, or asks why a trigger is silent or
  failing. Not for anything that runs at a set time or on a cadence (a
  recurring nym_todo does that), nor for in-turn hooks (use hook-management).
metadata:
  nymeria:
    required_tools:
      - trigger_config
      - trigger_info
    tool_ttl: 2h
---

# Trigger Management

A trigger watches something OUTSIDE Nymeria and acts when it happens. Before
building one, check that a trigger is the right primitive. Nymeria has four
ways to run something without the user asking, and picking the wrong one is
the most common mistake here:

| It should run when... | Use | Where |
| --- | --- | --- |
| a time arrives, once or on a cadence ("every morning at 8", "in two hours") | a scheduled or recurring TODO: `nym_todo` with `scheduled_for` and `recurrence` | a default tool, no kit needed |
| something outside Nymeria arrives or changes (a webhook, a feed item, a URL, an email, a chat message) | a trigger | this kit |
| something happens inside a turn (a prompt arrives, a tool is about to run or has run, the turn ends, a slash command) | a hook | `hook-management` kit |
| the reaction is fixed steps that should run as code without waking an agent | a workflow, fired by any of the three above | `workflow-authoring` kit |

There is no clock, cron or schedule trigger source. Never fake one by
polling a time API with a cooldown: it drifts, and a recurring TODO does the
same job exactly. If the user wants "tell me when this page changes", that IS
a trigger (the `http_poll` source polls for you, about every 30 seconds, and
in its default mode fires only on change).

## Build one

1. `trigger_info(action="list")` first. If a trigger already covers the
   request, update it instead of creating a near-duplicate.
2. `trigger_info(action="sources")` before every create. It is the only
   place that lists each source's config fields and the `{template
   variables}` an event from that source carries. Do not guess field names
   or variables. The webhook source is the one open case: its event is
   whatever JSON the sender posts, so the body's top-level keys are the
   variables. Ask the user for a sample payload, or look at the sending
   service's documentation.
3. Create it FROM THE THREAD THAT SHOULD RECEIVE IT. A trigger binds to the
   thread it is created in; there is no thread argument. Created from the
   default thread it gets a thread of its own, named in the result. If the
   user wants results in a different conversation, say so and have it created
   there.
4. Choose the cheapest action that does the job. `notify` costs no model
   call. `create_todo` costs none when it fires (a TODO given a time still
   runs as an agent turn when that time comes). `agent_prompt` wakes this
   thread's agent for a full turn on every fire. `run_workflow` runs saved
   code and delivers nothing unless the workflow itself notifies. A busy
   source with an `agent_prompt` action is a busy agent: add `conditions`, a
   `cooldown_seconds`, or both.
5. Mind how often the source fires. `http_poll` in its `status_code`,
   `contains` or `always` modes fires on EVERY poll, about twice a minute,
   for as long as the condition holds; give those a `cooldown_seconds`. Its
   default `change` mode compares the whole response, so a page that embeds
   the time or a token "changes" on every poll: watch an API or feed URL
   instead, or expect noise.
6. `trigger_info(action="test", trigger_id=...)` after creating. It renders
   the action against a SYNTHETIC sample event and says whether the
   conditions would pass that sample. Read it to check your template
   variables resolve. (For a webhook the sample carries made-up keys, so
   placeholders for the real payload's keys show unfilled; that is expected.)
7. Tell the user what the test cannot show (below), and how the trigger will
   first fire.

## What the dry run does not prove

The test never contacts the source. It cannot tell you that a URL is wrong,
that a credential is dead, or that a filter matches real traffic. So:

- For a webhook, the result gives a relative path. The sender needs the full
  address: this server's public URL, that path, and the secret passed as the
  `secret` query parameter. The body must be JSON. You are never shown the
  stored secret again (reads show a fingerprint), so give the user the secret
  at creation or have them choose it.
- Every polled source takes a baseline first. Its first poll only records
  what is already there (existing feed items, the page as it is now, mail
  and messages already received) and it fires on the NEXT new thing. Say
  this, or the user will think it is broken.
- A mail or Teams trigger whose account is missing, expired or misnamed does
  NOT report a failure. Its polls just come back empty, so it looks healthy
  and stays silent. Name the account explicitly when creating one, and when
  such a trigger is quiet, check the sign-in first: the
  `credential-management` kit lists the connected accounts and their state.
- Polled URLs and feeds must be reachable from the server and public:
  addresses on a private network or the local machine are refused by default.

After the first real event, `trigger_info(action="history", trigger_id=...)`
is the proof, with one exception: for a webhook trigger with an
`agent_prompt` action a "success" row only means the turn was started. Look
at the thread to see how it went.

## Change one

`trigger_info(action="detail", trigger_id=...)` first, then
`trigger_config(action="update", ...)` with only the arguments that change.
Three arguments replace what is stored instead of merging into it:

- `source_config`: read the current one from `detail` and send it back
  complete with your change. A secret that `detail` shows as a fingerprint
  can be sent back as shown; the stored value is kept.
- `action_config`: send the complete config. Changing `action_type` (say
  from `agent_prompt` to `notify`) needs the new type's full `action_config`
  in the same call.
- `conditions`: send the full list you want; `[]` clears them.

Two things update cannot do: change the source type, or move the trigger to
another thread. For either, delete it and create it again (from the thread
that should receive it).

## "My trigger is silent" (or noisy)

Work down this list with `trigger_info(action="detail")` and
`trigger_info(action="history")`. Stop at the first one that fits.

1. Disabled. The user (or you) turned it off. `update` with `enabled=true`.
2. Auto-paused. After repeated failed actions a trigger is paused by policy
   while still showing as enabled; the list and detail views say PAUSED and
   give the resume call. Find and fix the failing action FIRST (the last
   error is in `detail`), then `trigger_config(action="resume")`. Resuming an
   unfixed trigger just pauses it again.
3. Source failing. The poll itself errors (bad URL, feed gone, a refused
   address). `detail` shows the source error and a degraded or failing
   health. A failing trigger is polled far less often; after fixing the
   cause, `trigger_config(action="resume")` clears the failing state so it
   polls at full rate again straight away.
4. Signed out. A mail or Teams trigger with a dead or misnamed account shows
   NO error (see above). Check the account with the `credential-management`
   kit.
5. Events parked. Fires that failed are kept and retried a few at a time.
   `detail` lists them. If they are stale and should not run when the
   trigger recovers, `trigger_config(action="discard_failed")` (it drops
   everything parked, including events only waiting for a busy thread).
6. Busy thread. History rows marked `queued` were handed to a turn already
   running on the thread; rows marked `deferred` are waiting for the thread
   to free up. Neither is a failure. A trigger aimed at a thread that is
   always busy should have its own: delete it and create it again from the
   default thread, which gives it a thread of its own.
7. Filtered. An event the conditions reject leaves no trace in `history`,
   so an empty history does not mean nothing arrived. Re-read the conditions
   against a sample of the real data: a condition names an event field, and
   the fields are the source's template variables (for a webhook, the keys
   of the posted JSON; a webhook sender also sees a "filtered" reply).
8. Cooldown. During a cooldown a polled source is not checked at all (its
   events wait and arrive afterwards), and a webhook delivery is refused
   outright, which the sender sees as an error.
9. Never fired at all. For a webhook: is the sender using the full URL, the
   right secret and a JSON body? For a feed or URL: has anything actually
   changed since the baseline poll?

Too noisy is the same list read backwards: add conditions, add a cooldown,
or switch an `agent_prompt` to `notify` or `create_todo` (with the new
action's full `action_config`).

## Not the right kit?

- It should run at a time or on a cadence: `nym_todo` (default tool).
- It should react to prompts, tool calls or the end of a turn:
  `hook-management`.
- The reaction should be saved code: `workflow-authoring`, then come back
  here for a `run_workflow` action.
- The source needs an account connected: `credential-management`.

## Output

Tell the user the trigger's name, what it watches, what it does when it
fires and where the result lands (which thread or notification), any
conditions and cooldown, its state (running, disabled or paused), and what
the first fire will look like. For a webhook, give the address and secret
the sender needs. If you only dry-ran it, say that a real event has not been
seen yet.
