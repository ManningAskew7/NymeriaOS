# User TODO Management with Recurring Schedules

## Overview

This feature allows users to create, edit, complete, and delete TODOs for Nymeria through the desktop UI, with support for recurring schedules. The LLM agent can also manage TODOs via tools.

**Key Features:**
- Full CRUD operations for TODOs via REST API
- Arbitrary recurrence intervals as duration strings (`5m`, `2h`, `1d`, `1w`, `1mo`, etc.); minimum 60s. Calendar months (`Nmo`) use calendar arithmetic so monthly TODOs don't drift; everything else is a fixed duration. Legacy preset names (`hourly`, `daily`, `weekly`, `monthly`, `5min`/`10min`/`15min`/`30min`) are still accepted on input and normalised to canonical form on storage (note: `monthly` now resolves to `1mo`, not `30d`).
- Visual distinction between user-created vs agent-created TODOs
- Visual distinction between recurring vs one-time TODOs
- Thread selection and per-thread task counts for scheduled TODO output

---

## Architecture

### Data Flow

```
┌─────────────────────┐
│   Desktop UI        │
│   (Svelte/Tauri)    │
└──────────┬──────────┘
           │ REST API
           ▼
┌─────────────────────┐      ┌─────────────────────┐
│   API Endpoints     │─────▶│   TodoManager       │
│   (FastAPI)         │      │   (JSON files)      │
└──────────┬──────────┘      └──────────┬──────────┘
           │                            │
           ▼                            ▼
┌─────────────────────┐      ┌─────────────────────┐
│   TodoScheduleDB    │◀────▶│   TODO JSON files   │
│   (SQLite index)    │      │   data/todos/*.json │
└──────────┬──────────┘      └─────────────────────┘
           │
           ▼
┌─────────────────────┐
│   Ticker            │
│   (5s polling)      │
│   Executes due      │
│   TODOs via agent   │
└─────────────────────┘
```

### Key Components

| Component | File | Purpose |
|-----------|------|---------|
| `TodoItem` model | `nymeria/core/todo_manager.py` | Pydantic model with `created_by`, `recurrence` fields |
| CRUD endpoints | `nymeria/api/routers/todos.py` | REST API for create/update/delete/complete |
| Schedule DB | `nymeria/core/todo_schedule_db.py` | SQLite index for efficient polling |
| Ticker | `nymeria/core/ticker.py` | Polls and executes due TODOs |
| Scheduler lock | `nymeria/core/scheduler_lock.py` | One ticker per data directory across processes (#397) |
| Frontend form | `nymeria-desktop/src/lib/components/todos/TodoForm.svelte` | Create/edit modal |
| Frontend item | `nymeria-desktop/src/lib/components/todos/TodoItem.svelte` | Display with badges |

---

## Backend Implementation

### TodoItem Model Extensions

**File:** `nymeria/core/todo_manager.py`

```python
class TodoItem(BaseModel):
    # ... existing fields ...

    # User management & recurrence fields
    created_by: str = Field(default="agent", description="Who created: 'agent' or 'user'")
    recurrence: Optional[str] = Field(default=None, description="Canonical duration string (e.g. '5m', '2h', '1d', '1w', '1mo'). Calendar months (Nmo) use calendar arithmetic; everything else is a fixed duration. Validated by core.todo_constants.validate_recurrence; legacy preset names are accepted on input.")

    # Scheduled workflow TODOs (create-only; delete and recreate to rebind)
    workflow_id: Optional[str] = None      # published workflow tool to run headlessly
    workflow_params: Optional[dict] = None # parameters bound to the run
```

A TODO with `workflow_id` set runs that published nym-SDK workflow tool at
the scheduled time instead of waking the agent: no prompt, no LLM turn. The
binding is validated at create time on every surface (`nym_todo` tool and
`POST /todos`): the workflow must exist, its revision must be
admin-approved, and every required parameter must be covered by
`workflow_params` or defaults. Both fields are create-only; updates that try
to change them are refused. The run never delivers output by itself
(delivery is the workflow's job via `nym.thread`/`nym.notify`); the owner
gets the usual scheduled-task status notification. Recurrence and retry
behave exactly like agent TODOs, and since no agent turn exists to close
the item, the ticker marks a successful non-recurring workflow TODO done
itself. A run that suspends on `nym.approve` counts as a successful
execution.

### REST API Endpoints

**File:** `nymeria/api/routers/todos.py`

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/todos` | GET | List TODOs for user |
| `/todos` | POST | Create new TODO |
| `/todos/{todo_id}` | PATCH | Update TODO |
| `/todos/{todo_id}` | DELETE | Delete TODO |
| `/todos/{todo_id}/complete` | POST | Mark as done |

### Request Models

```python
class TodoCreateRequest(BaseModel):
    task: str
    notes: Optional[str]
    scheduled_for: Optional[str] # "45s", "17m", "2h", "1w", absolute, or ISO datetime
    recurrence: Optional[str]    # Duration string: "5m", "2h", "1d", "1w", "1mo" (min 60s). Calendar months use calendar arithmetic. Legacy names "hourly", "daily", "weekly", "monthly", "5min" ... "30min" still accepted.
    thread_id: Optional[str]     # Thread for scheduled execution output

class TodoUpdateRequest(BaseModel):
    task: Optional[str]
    status: Optional[str]        # pending, in_progress, done
    notes: Optional[str]
    scheduled_for: Optional[str]
    recurrence: Optional[str]
    thread_id: Optional[str]
    clear_schedule: bool = False
    clear_recurrence: bool = False
```

### Timezone Handling

**Critical Implementation Detail:**

The `_parse_scheduled_for` helper handles timezone conversion:

```python
def _parse_scheduled_for(scheduled_for: Optional[str]) -> Optional[datetime]:
    # Relative times: any positive duration like "45s", "17m", "2h", "1d", "1w"
    # Uses timezone-aware UTC: datetime.now(timezone.utc) + timedelta(...)

    # Absolute times: "2026-01-15T14:37" or ISO with timezone
    # Naive absolute times are interpreted in the configured user timezone
```

The `_datetime_to_timestamp` function in `todo_schedule_db.py` handles naive datetimes:

```python
def _datetime_to_timestamp(dt: datetime) -> float:
    if dt.tzinfo is None:
        # Naive datetime - assume it's UTC
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()
```

### Recurring TODO Execution

**File:** `nymeria/core/ticker.py`

In Docker, the `worker` container drives `Ticker` but no longer constructs
a `NymeriaAgent`  -  it relays each due TODO to the `api` container via
`POST /chat` with `publish_autonomous_events=False`. The worker stays the
sole publisher of `task_started` / `task_completed` and per-chunk events
for that TODO, using `todo.id` as the stable task id. Slim runs the ticker
in-process against the local agent (no change in behaviour). The injection
point is the `TurnExecutor` passed to `Ticker.__init__`  -  `LocalAgentExecutor`
in slim, `APIClientExecutor` in the Docker worker. See
`nymeria/core/turn_executor.py`. Workflow TODOs ride the same seam through
its `run_workflow` method: slim runs the workflow engine in-process, the
Docker worker relays to `POST /workflows/{id}/execute` on the API container.

### Startup missed-work handling

The ticker rebuilds `todo_schedule.db` from TODO JSON files before its poll
thread starts. This makes scheduled TODO recovery independent of whether the
SQLite schedule index was current at shutdown.

By default, missed scheduled TODOs run automatically on startup. With
`SCHEDULER_MISSED_WORK_POLICY=ask` (slim flag `--missed-work-policy ask`),
TODOs that were already overdue at startup are held in
`data/scheduler_state.json` until an admin releases them with
`/scheduler release` (or `POST /scheduler/missed-work/run`). While ask-mode
missed work is pending, the first poll-based trigger catch-up pass is also
paused. Future TODOs that become due after startup continue to run normally.

The release works from any process on the data directory (#398). The process
that runs the scheduler releases at once; any other (the Docker API, whose
worker holds the work) records the request in
`data/scheduler_release_request.json`, which the owner honors on its next
poll, and waits a few seconds to report the outcome: `released` (with the
TODO ids), `nothing_held`, or `requested` (HTTP 202: the owner has not picked
it up yet). A request counts only against a hold detected BEFORE it, and a
request dated in the future (beyond a minute of clock slack) is ignored, so a
request left on disk never releases the hold a later restart takes. The same
rule means a `requested` release is lost if the scheduler restarts before its
next poll: its new hold needs a new release. With no scheduler running at
all, the release answers 409; if the request cannot be written, 503. Writing
the request file with the file tools is admin-only, like the route
(`resource-filesystem.md`).

`/scheduler` (admin; also `GET /scheduler/status`) reports which process runs
the schedule from ANY process (#410: `schedule_owner` is `this_process`,
`another_process`, `none` or `unknown`, `schedule_runner` names it), the
missed-work policy, pending missed TODOs and a pending release request, the
trigger catch-up pause, last startup and clean-shutdown timestamps, and the
active scheduled-TODO execution marker count. A process that does not run the
schedule answers by probing the scheduler lock (below), never from the
lock file's note alone: the note outlives its writer.

**One scheduler per data directory** (#397). Each shape runs one ticker by
construction (slim: the API-agent; Docker: the worker, with the API-agent's
ticker disabled), and the ticker also claims an OS lock on
`data/scheduler.lock` before it touches the schedule, so a second process on
the same data directory cannot start another. That second process is usually
the fat CLI (`nymeria cli --fat`, the local transport) opened beside a running
slim instance; before the lock, its startup deleted the live ticker's
execution markers and then both processes polled the same schedule and fired
the same triggers. A ticker that finds the lock held stands by: it runs no
scheduled TODOs, trigger polls, archive, spawn, dream or watchdog sweeps, and
prints one "Scheduler On Standby" notice naming the holder (pid, host,
program and subcommand). The owner keeps the lock until its PROCESS exits
(a crash or `kill -9` included: the OS drops the lock with the process);
stopping its ticker does not hand the schedule over, because runs in flight
outlive the stop. A service's standby (slim, `run.py api`, the worker)
retries the lock every poll and takes over on the poll after the owner
exits: it clears the dead owner's execution markers and rebuilds the index
like a start, but decides no missed work (a scheduler ran until moments
ago), and under `ask` it adopts the owner's persisted hold. The fat CLI
never takes over: a service restart leaves a gap its 5 s poll would win,
stranding the service's schedule in a terminal, so it stays on standby for
the session (restart it after the service stops to run the schedule
there). `GET /scheduler/status` on a standby reads the hold from
`scheduler_state.json`, and its release is relayed to the owner like any
other non-owner's (the hold lives in the owner's process).
A filesystem that cannot lock at all fails OPEN with a WARNING: the ticker
runs unguarded, as before, rather than leave the service with no scheduler,
and retries the lock every poll (an ERROR says so if another process has
since taken it). The guard does not reach a data directory on NFS (Linux
emulates the lock per process there) or a Docker Desktop bind mount shared
between a host process and a container; named Docker volumes on one host
are fine. Never delete `scheduler.lock` while Nymeria runs: the owner keeps
its lock on the deleted file, and the next process would lock a new one
(the owner notices on its next poll and locks the new file when it can).

If the process stops while a scheduled TODO is executing, its
`active_todo_executions` marker is left behind. Because exactly one ticker
owns `todo_schedule.db`, any marker present at startup is by definition
orphaned: an in-flight execution runs on a daemon thread that cannot survive
the process boundary. `prepare_startup_recovery` therefore clears **all**
execution markers before the poll thread starts, so a TODO interrupted moments
before a restart re-fires immediately instead of being held for up to a day.
The 24-hour stale window (`--active-execution-stale-minutes`, default 1440)
still guards the *live* in-flight path (`mark_execution_started` /
`is_execution_active`) against a marker that outlives its run inside a
still-running process: a release DELETE that keeps failing, or a marker from
a second scheduler process where the lock failed open. (A wedged run is a
different mechanism: its future stays registered in the pool, so the poll
never resubmits it; it is reported instead, see "A run that never ends"
below.) A failed release is retried at the start of every poll,
and a due TODO blocked by a leftover marker is reported rather than silently
held (see "Occurrences that never run" below).

When a scheduled TODO succeeds:

1. If `recurrence` is set, calculate next execution time
2. Update `scheduled_for` to next time
3. Reset status to `pending`
4. Re-sync to TodoScheduleDB

A guard gates all four steps: **a schedule write made during the TODO's own
fire turn wins over the post-run automation**. The ticker never touches
`scheduled_for` while a run is in flight, so at finalize time any difference
from the slot that fired, including None from a mid-run `clear_schedule`,
proves a deliberate write (the run's own `nym_todo` re-arm, a GUI/REST edit,
or the done-path advance). The ticker then skips the re-arm/clear, re-stamps
`last_execution` with the slot that actually ran (already stamped at fire
start, see below), returns its own fire-start
IN_PROGRESS to PENDING (a lifecycle write, not agent intent; any other
status the run set is preserved), and re-syncs the schedule row from the
item, so a mid-run re-arm to a time already past fires on the next poll
instead of being lost. The same guard covers the recurring retry-give-up
re-arm, the workflow TODO auto-close, and the double-iteration-limit
backoff. Two schedule writers deliberately stay outside it: the
non-recurring retry-give-up dead-stop still clears the schedule (honoring a
re-arm there would let a permanently failing self-rescheduling one-shot
retry forever with no pause backstop; the clear is loud, with per-retry
failure notifications and a note banner), and the #154/#247 failure-policy
pauses are deliberate schedule writes of their own, not post-run automation.
A pause that lands mid-run is itself honored at finalize: the cleared
schedule, pause marker, delivery streak, and pause banner all survive the
success path's streak reset. Before 2026-08-29 the re-arm was
unconditional: it silently destroyed mid-run re-arms on recurring TODOs
("remind me again in 35 minutes", two lost medication-reminder wakes in
production), and the non-recurring post-run clear killed the
self-rescheduling-watcher pattern the `nym_todo` docstring recommends.

A recurring schedule has TWO writers for one occurrence: that ticker re-arm,
and the completion itself (the `nym_todo` tool, the REST complete /
PATCH-to-done endpoints, `/todos complete`, the in-process command backend).
Since 2026-10-25 (backlog #295) both derive the next wake from the series'
SET TIME: `TodoItem.recurrence_anchor` stores the origin for every interval,
every slot is origin plus a whole number of intervals, and a done or a re-arm
lands on the first such slot strictly after now
(`core/todo_constants.compute_recurrence_reschedule`, shared by all of them
through the one `advance_recurring_done`). Both writers therefore land the
same slot by construction, in any order: a done during the fire turn, a done
minutes after finalize already re-armed (a no-op), and a done on a slot the
scheduler has not fired yet all agree. `last_execution` is the ticker's
fire-start stamp of the slot it last started; the done paths no longer write
it, and only a legacy row (recurrence set, no stored origin) still consults
`resolve_done_recurrence_anchor` (`last_execution`, else `scheduled_for`,
else now) to adopt its origin once, the same lazy adoption the ticker's
re-arm makes from its fired slot. A `scheduled_for` passed in the same done
call is ignored on a series (the reply says so): an agent's habitual "1d"
would otherwise drift the series by the turn's latency. That holds on a
#154-paused series too (a done is never a resume, paused or not; the reply
names the real lever, a `scheduled_for` alone), and stops holding only when
the same call clears the recurrence, since the item is then a one-shot.

How the set time is written, one rule in `TodoList.update_item` for every
surface: `scheduled_for` and `recurrence` written TOGETHER define the series
(create, or an edit where either differs from the stored value), so the
written wake becomes the set time; `scheduled_for` ALONE is a snooze that
moves only the next wake (the follow-up chain "13:00 fires, re-arm 13:38"
no longer re-anchors a daily series, the ticker's own +10 minute
double-iteration-limit backoff is a snooze too, and a #154 resume at an
arbitrary time keeps the cadence); `recurrence` changed alone counts the new
interval from the currently armed wake; `clear_recurrence` drops the set time
with the interval. Resending both fields unchanged (the desktop and mobile
edit forms do, at minute resolution, on every save) leaves the set time
alone: a wake within 60 seconds of the stored one counts as unchanged. The
`nym_todo` reply names the series each time ("series every 1d at 09:00
AEDT") and, on a snooze, how to move the series instead; `/todos schedule`
says the same, and the REST `TodoItemResponse` carries `recurrence_anchor`.
The #262 skip count steps from the same origin, so a snooze wake neither
fakes nor hides a skip and a slot deliberately deferred past is intent.
Consequences worth knowing: an interval change counts from whatever wake is
armed, a snooze wake included (so `/todos repeat` or a GUI interval edit
after a snooze makes the snooze time the set time); "make the armed snooze
wake the set time" needs a time at least a minute away, because the resend
tolerance cannot tell it from a GUI save; resuming a paused series from the
GUI re-anchors (the form sends both fields) while `/todos schedule` resumes
as a snooze and the following re-arm returns to the old set time; and a done
after a snooze that deferred PAST the next slot reinstates that slot ("I did
today's" discards "skip tomorrow's").

Two consequences of the set-time rule are deliberate. Marking a recurring
TODO done EARLY (before the armed slot fires, a series that has never fired
included, #396) does not consume that occurrence: the item returns to pending
at the already-armed slot, so the worst case is a redundant reminder, never a
silently skipped one. Completing a #154-paused TODO never re-arms it on any
path: resume stays an explicit reschedule. History: anchoring on the current
row instead of the occurrence advanced twice and silently dropped the
following occurrence (five daily reminders skipped before 2026-08-26); a
mid-run done anchored on the PREVIOUS slot re-armed later the same day when
that slot sat later in the day than the firing one (a DST re-anchor, a moved
time, a now-relative seed) and the TODO fired twice every day before
2026-10-07; and until #295 any chain of follow-up wakes re-anchored a
fixed-interval series on wherever it ended.

A non-recurring agent TODO only has its schedule cleared: its status is the
agent's to set. The autonomous run rules on every wake-up tell the agent to
close it with `nym_todo` (or reschedule or delete it), and name those calls
run bookkeeping that a task saying "do not call any tools" does not forbid
(#419). The ticker never closes an agent TODO itself, so a run that ends
without closing it leaves the TODO `in_progress`, and the watchdog nudges it
once it has been untouched for `TODO_STALENESS_MINUTES`. Only workflow TODOs,
which have no agent turn, are closed by the ticker.

If a scheduled run fails, it is retried on subsequent polls up to
`MAX_RETRIES` (3). On give-up, a **recurring** TODO skips only the failed
occurrence and re-arms at its next slot (so a transient outage cannot silently
kill the schedule by leaving `recurrence` set with a null `scheduled_for`); a
**one-time** TODO has its schedule cleared and is left `pending` with a
failure note. The failure note, like the double-iteration-limit backoff note,
is a banner PREPENDED to the TODO's existing notes (notes are prompt input
and may carry the user's instructions), replacing a previous banner of the
same kind rather than stacking.

A banner never costs the notes anything. The 1000-character notes limit is on
the caller's own text; banners (these two and the auto-pause reason below)
are stored in an allowance on top of it, so notes exactly at the limit keep
their tail through a banner and get it back byte for byte when the banner is
stripped. For the same reason a writer that sends a TODO's stored notes back
with the banner still in front (a client editing a paused TODO) is measured
without the banner. Until 2026-12-10 banner plus notes was cut back to 1000
characters and the cut tail was lost for good.

Recurring failures also feed an escalation policy so a permanently broken
schedule cannot loop silently forever. Each exhausted occurrence increments
`consecutive_failures` on the TODO (with `last_failure`/`last_failure_at`);
any success resets it. At `SCHEDULER_FAILURE_ALERT_AFTER` consecutive
failures (default 2) the owner gets one alert, in-app plus their external
notification destinations. At `SCHEDULER_FAILURE_PAUSE_AFTER` (default 5)
the schedule auto-pauses instead of re-arming: `scheduled_for` clears,
`recurrence` is KEPT, `schedule_paused_at` marks the pause, the pause
reason is prepended to the notes (the original notes survive; the prefix
is stripped again on resume), and a second alert explains how to resume.
Explicitly rescheduling a paused TODO (command, API, or tool) clears the
pause and the streak and re-arms it; marking a paused TODO done completes
it WITHOUT silently resuming the schedule. The failure state is visible on
the wire (`GET /todos`) and in the todo tool and `/todos list` renderings.
Either threshold set to 0 disables that stage.

DELIVERY failures have a parallel streak with the same policy
(`delivery_failures` / `last_delivery_failure` / `last_delivery_failure_at`,
`core/delivery_accounting.py`): a turn can succeed backend-side while the
chat bot bound to its thread cannot send the output (wrong binding, peer
never started the bot). Bots report each TODO turn's outcome to
`POST /todos/{todo_id}/delivery-report`; consecutive `failed` reports
alert at the same alert threshold and auto-pause at the same pause
threshold (one-shot TODOs alert immediately), and a delivered report or
an explicit reschedule clears the episode. The two streaks are separate
fields because a successful execution resets `consecutive_failures`
before the bot has finished delivering.

### Missed-run records in thread history

A scheduled run that fails before the model returns a response (a lapsed
provider login, an outage) does not leave its prompt in the thread. The
prompt is replaced, in place, by ONE compact record per missed occurrence
(`core/missed_run.py`):

```
[Missed run] Scheduled TODO 98ceb835 ("Sales inbox hourly observation") due
2026-11-07 11:20 AEDT did not run: 3 attempts failed before the model
returned a response, the last at 2026-11-07 11:20 AEDT. Error as reported:
"503 auth_unavailable". No tool ran and nothing was saved for this run. Look
the TODO up by id for its full text.
```

Consecutive retry attempts of one occurrence update the same record
(attempt count, last attempt time, last error) instead of adding a message
each, so
when the thread next runs the agent reads what was missed, when and why,
without three full copies of every prompt. Before this (2026-11-10) a
three-day login lapse left one recovering thread with 27 dead prompts.

Rules:

- Only runs that left NOTHING in the thread are compacted. If a reply or a
  tool call was saved before the failure, the prompt and everything after
  it stay exactly as they were. ("Nothing saved" is what the checkpoint
  proves: no tool can have run, though a viewer may have seen partial
  tokens that were rolled back.)
- Folding is consecutive. If anything but other records sits between two
  failed attempts (the user chatted mid-outage), the later attempt starts a
  fresh record, so history a model has already answered is never rewritten
  behind it.
- A prompt carrying attachments or images is never compacted: it is the one
  thing in the thread still pointing at the files in the sandbox.
- The error text is a provider's words inside a harness message, so it is
  flattened to one line, capped at 300 characters, quoted and labelled as
  reported. Trigger records carry the error's class and HTTP status only.
- The record keeps the turn's `[Time:]/[Trigger:]` header and any system
  note that rode on the failed prompt (a fallback-switch note, a tool-expiry
  notice): each of those is delivered to the model exactly once, so it must
  not vanish with the prompt.
- A record is a hidden autonomous wake-up, like the prompt it replaces:
  absent from default history, one entry per record when the thread shows
  autonomous prompts. The structured facts sit on the message as
  `additional_kwargs["missed_run"]` (`source`, `source_id`, `label`,
  `occurrence`, `attempts`, `first_attempt_at`, `last_attempt_at`, `error`,
  `code`, `http_status`, and `extra_notes` when later attempts carried
  further system notes, newest three kept).
- The record is written by the API when the turn fails, so a run whose
  request never reached the API (the API itself down) leaves no record. The
  failure streak and its alerts above cover that case.
- The iteration-limit continuation pass is never compacted, and neither is
  any other autonomous source (watchdog, callable, dream) or any interactive
  turn. Polled trigger fires get the same treatment (see `triggers.md`).
- The retry budget, the failure streak, the alert and the auto-pause are
  unchanged: the record changes what history keeps, not what the scheduler
  does.

### Occurrences that never run

An occurrence that will not run is reported, not swallowed (#262; before
it, five missed medication reminders produced zero signals). Three paths
leave a scheduled occurrence unrun:

- **A late fire.** When a recurring occurrence runs after later slots of
  its cadence have already passed (downtime catch-up, a run longer than its
  interval, a pool backlog, a late `ask` release), whatever writes the next
  slot skips past them: the ticker's own re-arm, a "done" the fire turn
  marks (the done paths share the same skip-forward), the turn's own
  re-arm, or the double-iteration-limit backoff. That cadence behavior is
  intended; the ticker now counts the slots the fire let pass FROM THE
  CADENCE THE OCCURRENCE FIRED ON (the pre-run snapshot, via
  `todo_constants.count_skipped_occurrences`), so the count does not depend
  on which of those writers ran, an on-time fire with a deliberate re-arm
  counts 0, and a recurrence edited mid-run cannot fake a skip. The count
  stops at the slot the run end actually armed: on a short interval that
  slot can come due while the run is still wrapping up, and it is due, not
  skipped. The one exception is the double-iteration-limit backoff, whose
  now+10m wake the ticker chose itself: the cadence slots it passes over are
  counted too (an agent's own later re-arm stays intent). Every such
  fire writes a `task_skipped` activity row (`metadata.reason:
  occurrences_collapsed`, `skipped_occurrences`, ISO `fired_slot` and
  `next_slot`) after the run's own `task_completed`, so the reminder is
  never held up behind the report. The owner gets a
  `[SCHEDULED TASK SKIPPED]` alert when one fire let at least
  `SCHEDULER_SKIP_ALERT_AFTER` occurrences pass (default 1; 0 turns the
  alert off), at most once per TODO per
  `SCHEDULER_SKIP_ALERT_COOLDOWN_MINUTES` (default 1440). The cooldown
  stamp `skip_alerted_at` is persisted and saved BEFORE the alert goes out,
  so a restart (deploy-sync restarts on every push) does not re-alert, and
  a resume of a paused series clears it. Explicit edits and done-paths
  outside a late fire never report.
- **A leftover execution marker.** A due TODO whose marker was claimed
  BEFORE its due slot (left behind by an earlier run) cannot start until
  it is released. The ticker writes one `task_skipped` row
  (`reason: execution_marker_held`, ISO `reclaim_at`,
  `release_retry_pending`) and sends one `[SCHEDULED TASK BLOCKED]` alert
  per marker. When the marker is this scheduler's own failed release, the
  alert says the release is retried every poll; otherwise it names the
  stale-sweep reclaim time and that a restart clears it at once. A marker
  claimed at or after the slot belongs to this occurrence (a second
  scheduler process running it, or a retry attempt's own leftover), and a
  claim that failed on a database error leaves no marker: both stay log
  lines, the refusal repeating every poll. Under the one-ticker invariant
  the split is exact; only where the scheduler lock failed open could a
  second scheduler process make a live run that re-armed its own TODO into
  a slot that comes due mid-run also read as blocked.
- **A run that never ends** (#395). Nothing times a scheduled run out: the
  only cancellation is cooperative (`/stop` flags the turn between stream
  events, so a single stalled network read never sees it), and the Docker
  worker's relay to the API has no read timeout and receives a keepalive
  every 25 s anyway. While a run's future is registered in the pool the
  poll never starts that TODO again, one-shot or recurring; its row stays
  due, so the skip repeats every poll, and it now logs one INFO line per
  run (and drops out of the per-poll "Found N due" lines). A run that has
  been RUNNING for `SCHEDULER_RUN_STUCK_ALERT_MINUTES` (default 60; 0 turns
  it off) is reported once per run: a WARNING, a `task_skipped` row
  (`reason: run_still_running`, ISO `run_started_at`, `running_minutes`,
  `scheduled_runs_running`, `pool_size`) and a
  `[SCHEDULED TASK STILL RUNNING]` alert that leads with the verdict and
  the remedy (`/stop` in its thread may free it, else a restart, which
  re-runs a due one-shot). The start is stamped when the pool actually
  begins the run, on a monotonic clock, so a run still queued for a free
  slot is never reported as running and host sleep does not inflate it;
  the report is sent from the housekeeping pool, never the poll thread.
  The pool (`MAX_CONCURRENT_AUTONOMOUS`, default 5) is shared with trigger
  fires and watchdog nudges, so long runs slow those too. A reported run
  that ends logs how long it took, and the next long run of the same TODO
  is reported again. Nothing aborts a run automatically yet (backlog #407).
  In the Docker shape the worker reads it (like every `SCHEDULER_*`
  setting) from `.env.docker`, which compose loads whole into the api and
  worker since #408.

Activity rows expire with `ACTIVITY_RETENTION_HOURS` (default 12); the
alert is the durable signal.

The interval calculation lives in `core/todo_constants.py`:

```python
def parse_recurrence_interval(value: Optional[str]) -> Optional[timedelta | relativedelta]:
    """Accept canonical durations ("5m", "2h", "1d", "1w", "30s"), calendar
    months ("1mo", "3mo"), and legacy preset names ("hourly", "daily",
    "weekly", "monthly", "5min" ... "30min"). Returns a relativedelta for
    month intervals and a timedelta for everything else; None for
    unparseable input."""

def validate_recurrence(value: str) -> str:
    """Return the canonical duration string, raising ValueError if the
    interval is below MIN_RECURRENCE_SECONDS (60s) or malformed.
    Month intervals are exempt from the 60s floor."""

def calculate_next_recurrence_time(recurrence: str, anchor: datetime, *,
                                   now=None, origin=None):
    """Advance the anchor by parse_recurrence_interval(recurrence), skipping
    any intervals that have already passed. For calendar-month intervals with
    `origin` given, each slot is derived from the stable origin
    (origin + N months) rather than the previous (clamped) anchor, so a
    month-end day (29-31) clamps to short months WITHOUT drifting downward
    over successive fires. `origin` is ignored for fixed-duration intervals
    and when None (which keeps the anchor-relative behaviour)."""
```

Legacy preset names map to canonical durations via `LEGACY_RECURRENCE_ALIASES`:
`hourly → 1h`, `daily → 1d`, `weekly → 1w`, `monthly → 1mo`,
`5min → 5m` ... `30min → 30m`. The API, agent tool and command service all
call `validate_recurrence(...)` and persist the returned canonical string
(the CLI rides the command service since #143 retired its local family).
Existing TODO data stored as `30d` (the previous canonical for `monthly`)
keeps working as a 30-day fixed interval; only new TODOs and re-saved ones
pick up the calendar-month behaviour.

### Completed TODO Retention

Completed TODOs stay in the user's JSON list until ticker cleanup removes old
completed items. The cleanup runs about once per hour and uses
`TODO_AUTO_ARCHIVE_DAYS` from settings (default 7, valid range 1-30). The age is
measured from the TODO's `updated_at`, so marking an item done resets the
retention window.

"Archive" here means removal from `data/todos/{user_id}.json`; Nymeria does not
write completed TODOs to a separate archive file. Before cleanup, completed
items can be inspected with `GET /todos?filter_status=done`, `filter_status=all`,
or `nym_todo_list(filter_status="done")`. After cleanup, only secondary history
surfaces such as activity entries and indexed completed-TODO outcomes may retain
context, depending on their own retention/indexing settings.

### A list file that does not load

Every write to a list loads it first and saves the whole file, so a load
failure that answered "empty" used to erase the list on the next write,
including unattended ones (this cleanup, slim's startup migration). Now
(#394):

- A list that parses but fails validation (a hand or agent edit left a
  `"completed"` status, a bad date, an oversized note) keeps every item that
  validates on its own. The original bytes are copied to
  `data/todos/quarantine/<user>.corrupt-<utc>-<nonce>.json` and the salvaged
  list atomically replaces the file.
- A file that is not JSON text at all (truncated, or re-saved as cp1252 by a
  Windows tool) or is not a JSON object is preserved the same way and the
  list starts empty. UTF-8 with or without a byte-order mark, UTF-16 (what a
  PowerShell 5.1 redirect writes) and UTF-32 all load normally.
- A file that cannot be read (permissions, I/O), or whose preservation or
  write-back fails (disk full), is left untouched: readers see an empty or
  salvaged read-only list, and every write refuses with an error instead of
  saving over it (the API answers such a write 503). Such a list still
  appears to the sweeps, and the schedule rebuild keeps its existing rows.
- A list whose embedded `user_id` names another user saves back to the file it
  was loaded from, never to that user's file.

Each repair records an `external_edit` activity row and sends the owner an
alert (`[TODO LIST REPAIRED]` with kept and dropped counts, or
`[TODO LIST CORRUPT]`) naming the quarantined file, so a dropped scheduled
reminder can be restored by hand.

When a scheduled TODO comes due while its list cannot be read or repaired,
the ticker neither runs it (the in-progress write would be refused) nor
unschedules it (its absence from the stand-in list proves nothing). It
defers the TODO in memory and retries every 5 minutes, keeping the schedule
row at the item's own slot, and alerts the owner once per episode
(`[TODO LIST UNREADABLE]`). Once the file reads again the TODO fires once,
late, and the skipped-occurrence report above covers any slots it missed.

Concurrency: a healthy load takes no lock. Only the repair takes the per-user
lock (with a bounded wait), re-reads under it, and checks the file is
unchanged just before replacing it, so neither a same-process save nor a
write from the other Docker process that landed meanwhile is overwritten.

---

## Frontend Implementation

### TypeScript Types

**File:** `nymeria-desktop/src/lib/types/index.ts`

```typescript
// Canonical duration string ("5m", "2h", "1d", "1w"). Legacy preset names
// arrive from older data and are accepted by the backend.
export type TodoRecurrence = string;
export type TodoCreatedBy = 'agent' | 'user';

export interface TodoItem {
    // ... existing fields ...
    createdBy: TodoCreatedBy;
    recurrence?: TodoRecurrence;
    threadId?: string;
}
```

### API Service

**File:** `nymeria-desktop/src/lib/services/api.svelte.ts`

```typescript
async createTodo(request: TodoCreateRequest): Promise<TodoItem>
async updateTodo(todoId: string, request: TodoUpdateRequest): Promise<TodoItem>
async deleteTodo(todoId: string): Promise<void>
async completeTodo(todoId: string): Promise<TodoItem>
```

### TodoForm Component

**File:** `nymeria-desktop/src/lib/components/todos/TodoForm.svelte`

Modal form with:
- Task input (required)
- Notes textarea
- Schedule datetime-local input
- Recurrence select (appears when schedule is set)
- Thread selector dropdown (appears when schedule is set)
- Delete button with confirmation (edit mode)

### Thread Selection

When a user creates a scheduled TODO, they can select which thread the execution output appears in:

1. **"+ New conversation"** - Creates a new thread via `threadsStore.createThread()`
2. **Existing thread** - Uses the selected thread ID

This ensures users can see and interact with scheduled TODO responses.

---

## Potential Failure Points

### 1. Database Lock Contention

**Risk:** Multiple simultaneous API requests could cause SQLite lock timeouts.

**Mitigation:**
- TodoScheduleDB uses `threading.Lock` for all operations
- SQLite timeout set to 30 seconds
- Consider connection pooling for high-traffic scenarios

### 2. Ticker-API Race Condition

**Risk:** Ticker executes TODO while user is editing it.

**Mitigation:**
- Ticker claims an `active_todo_executions` marker in `TodoScheduleDB` before reading the TODO body and clears it when the scheduled run exits.
- REST update, complete, and delete endpoints check that marker and return `409 Conflict` while the TODO is actively executing.
- All markers are cleared at startup (any marker outliving the single ticker's process is orphaned), a release that fails at run end is retried on every poll, and within a running process markers older than 24 hours are removed automatically, so neither a crash nor a mid-run restart can lock a TODO. A due TODO still held by a leftover marker raises a `task_skipped` row and an owner alert ("Occurrences that never run").

### 3. Thread Deletion

**Status:** Handled. Deleting a thread cascades through `core/thread_deletion.py`,
which reaps every TODO carrying that `thread_id` (items via
`TodoManager.delete_todos_for_thread`, schedule-index rows via
`TodoScheduleDB.remove_for_thread`) alongside triggers, hooks, RAG chunks,
checkpoints, and the owner row. All delete entry points go through the cascade
(`DELETE /threads/{id}`, the `/thread delete` command, and `spawn_thread`
cleanup), so a deleted thread has no TODOs left. If a delete races an
already-due entry, the ticker's item-not-found guard in `_execute_scheduled_todo`
skips the run and removes the stale schedule row instead of firing.

**Residual (thin-client "ghost" thread):** A client can drop a thread from its
local list without calling `DELETE`. The backend thread and its TODOs then
persist, so the scheduled run still executes against the (still-valid) backend
thread and emits the usual autonomous notification; the output is retained and
reappears when the client re-syncs, rather than firing into limbo. A
thread-existence precondition before firing is deliberately NOT used: it cannot
distinguish a genuinely deleted thread from a `legacy` / `todo-*` /
not-yet-materialized one, so it would drop legitimate autonomous work. Making
ghost-thread output more discoverable is a client/delivery concern, not a
scheduler fire-gate.

### 4. Recurrence Drift

**Status:** Fixed for monthly recurrence, including multi-cycle month-end
anchoring. The legacy `monthly` alias resolves to `1mo` and
`calculate_next_recurrence_time` advances via `dateutil.relativedelta`, so a
TODO anchored at 11:00 on the 15th fires at 11:00 on the 15th of every
subsequent month. For month-end anchors each slot is derived from a stable
origin (`TodoItem.recurrence_anchor`, the set time written with the
recurrence; since #295 every interval stores one, and a row from before adopts
its first fired or completed slot) rather than the previous clamped slot, so
a TODO on the 31st runs Jan 31 ->
Feb 28 -> Mar 31 -> Apr 30 -> May 31 and recovers the 31st in longer months,
instead of drifting down to the 28th permanently. Anchors clamp to the last
day of shorter months (Feb 28/29), matching Google Calendar's "monthly on the
31st" convention. Existing data stored as `30d` keeps its prior 30-day-fixed
behaviour until edited or recreated.

### 5. Timezone Edge Cases

**Risk:** Daylight saving time transitions could cause missed or double executions.

**Current Behavior:** All times stored as UTC timestamps. Fixed-duration
recurrence is exact UTC arithmetic (`1d` is 24 hours), so a daily TODO keeps
its UTC time and its LOCAL time shifts by an hour across a DST change
(backlog #487). Moving a series back to its local time is a `scheduled_for`
edit passed WITH its `recurrence` (alone it moves one wake, #295); the
same-day double fire that edit used to cause was fixed 2026-10-07.

**Mitigation:** Using UTC internally avoids most DST issues, but display in `USER_TIMEZONE` may show unexpected values during transitions.

---

## Verification Tests

### Test 1: Create Scheduled TODO via UI
1. Click "+ Add Task" button
2. Fill in task, set schedule for 1 minute from now
3. Select thread (new or existing)
4. Save
5. **Verify:** TODO appears in list with schedule badge
6. **Verify:** Logs show `[SCHEDULE DB] Adding TODO...`
7. **Wait:** TODO triggers at scheduled time
8. **Verify:** Response appears in selected thread

### Test 2: Edit Scheduled TODO
1. Click edit on existing scheduled TODO
2. Change schedule time
3. Save
4. **Verify:** Schedule badge updates
5. **Verify:** Logs show schedule DB sync

### Test 3: Recurring TODO
1. Create TODO with recurrence (for example `"5m"` or the legacy alias `"5min"`), scheduled for 1 minute
2. Wait for execution
3. **Verify:** TODO status resets to pending
4. **Verify:** Schedule updated to the next cadence slot based on the prior scheduled fire time, not completion time (for example a `5m` TODO due at 10:00 moves to 10:05 even if marked done at 10:01)
5. **Verify:** The same holds when the "done" lands AFTER the run finished and the ticker already re-armed: that 10:00 TODO still shows 10:05, not 10:10, and the 10:05 occurrence still fires

### Test 4: Visual Distinction
1. Create TODO via UI (should show user icon badge)
2. Have Nymeria create TODO via tool (should show no user badge)
3. **Verify:** Recurring TODOs show repeat icon

---

## Configuration

No new TODO-specific configuration options were introduced.
Scheduling behavior uses existing runtime settings such as:
- `TICKER_POLL_INTERVAL`
- `MAX_CONCURRENT_AUTONOMOUS`
