# Triggers

Event-driven automations that react to external events  -  webhooks, emails, RSS feeds, Slack messages, URL changes, and more. Triggers complement recurring TODOs (time-based) with event-based autonomous work.

## Concepts

**Source**  -  watches for external events (webhook, email, RSS, etc.). Lightweight, no LLM calls. Poll sources are checked every 30s by the ticker; webhook sources fire on-demand.

**Action**  -  what to do when events arrive. Four types:
- `agent_prompt`  -  send a prompt to Nymeria in the trigger's bound thread
- `notify`  -  publish a notification via SSE
- `create_todo`  -  add a TODO item
- `run_workflow`  -  run a published nym-SDK workflow tool headlessly (no LLM call)

**Condition**  -  optional AND-logic filters applied to events before firing. Evaluated against event fields using operators like `contains`, `equals`, `matches_regex`.

**Thread binding**  -  every trigger is bound to exactly one thread. When the agent creates a trigger, it auto-binds to the current conversation thread. API-created triggers can specify `thread_id` explicitly, or leave it empty to get a dedicated `trigger-<uuid>` thread the trigger OWNS.

**Deleting a trigger**  -  every door (`DELETE /triggers/{id}`, `trigger_config(action="delete")`, `/triggers delete`) runs one shared path: the trigger row and its execution history go, and a trigger that owns its minted `trigger-<uuid4>` thread takes that thread with it through the full thread-deletion cascade (the TODOs its `create_todo` fires filed there, their schedule rows, checkpoints, metadata, config; a turn running there is stopped), publishing `thread_deleted` like `DELETE /threads/{id}` (#504; before 2026-10-25 only the thread's metadata row went, so those TODOs stayed active and invisible). Ownership is the exact minted shape, so a thread a user named `trigger-testing` and bound a trigger to is bound, not owned, and a thread the trigger was merely bound to is never touched. The thread is kept, and the response says so, when another trigger still runs on it (a re-point can share a minted thread; the last one out takes it), when the delete runs inside that thread's own turn (an agent on a trigger-owned thread deleting its trigger: delete the thread afterwards, it shows as a recovered thread in the default thread list), or when the thread cannot be locked in time (run the delete again). The shared-thread check is unlocked, so a re-point or create landing in the milliseconds before the cascade goes with the thread; the Docker worker's stale-store race on every trigger write (#249, below) applies to delete as well.

**Health**  -  automatic tracking of source AND action errors (one shared counter). 2 consecutive failures → `degraded`, 5 → `failing` with exponential backoff (only retries every 10th cycle). Resets to `healthy` on success. Repeated ACTION failures additionally alert the owner and then AUTO-PAUSE the trigger, which stops it polling and firing while leaving `enabled` alone; `/triggers resume <id>` clears it.

**Failed events are kept**: every poll source consumes an event before its action runs, so an event whose action FAILS is parked on the trigger (`failed_events`) and fired again on a later poll, ahead of new events, instead of being lost. See "Failed events: kept and retried" under Health Monitoring.

**Busy-thread deferral**: for `agent_prompt` actions, poll-sourced triggers check if the target thread is busy (non-blocking lock check; slim only, since the Docker worker passes no agent and the API's own queue handles contention). If busy, new events go into the thread's pending-prompt queue, so the running turn absorbs them at its next sub-turn boundary; only when that queue is unavailable are they stored in `pending_events` for the next cycle. Retried failed events never take either route: they wait on the trigger for an idle thread. No thread-pool slots are blocked. Webhook `agent_prompt` triggers bypass this: they POST to `/chat`, which queues on the lock naturally. A fire whose turn then still cannot take the thread's lock within `LOCK_TIMEOUT` (the thread stayed busy past the queue, as during a long post-turn compaction) is DEFERRED, not failed: its events are kept unattempted and nothing counts against the trigger (see "A busy thread is a deferral, not a failure").

## Available Sources

| Source | Type Key | Category | Description |
|--------|----------|----------|-------------|
| Webhook | `webhook` | custom | Receives HTTP POST payloads from external services |
| Outlook Email | `outlook_email` | communication | Monitors Microsoft 365 inbox for new emails |
| RSS/Atom Feed | `rss` | monitoring | Polls RSS/Atom feeds for new entries |
| HTTP Poll | `http_poll` | monitoring | Monitors URLs for changes, status codes, or content matches |
| Slack | `slack` | communication | Watches Slack channels for new messages |
| Microsoft Teams | `teams` | communication | Monitors Teams channels for new messages |
| Binance price alert | `binance_price` | finance | Fires when a symbol crosses a price or moves by a percentage (no API key) |
| Binance order events | `binance_orders` | finance | Fires when an order on the owner's Binance account fills, partly fills, or (optionally) ends or is placed |

Sources auto-register on startup. Use `POST /triggers/sources/reload` to reload without restart.

## Source Configuration

### Webhook

A non-empty shared `secret` is required for public webhook fire requests. Fire via `POST /triggers/fire/{trigger_id}?secret=<value>` with a JSON body. Authenticated API callers may instead include `Authorization: Bearer <token>` to fire their own webhook trigger without placing the shared secret in the URL.

Template variables: any keys in the POST body, plus `{fired_at}`, `{source_ip}`, `{trigger_id}`, `{trigger_name}`.

### Secrets in source config

A source declares which of its config fields hold credentials with
`secret: true` in its config schema (today `webhook.secret`,
`slack.bot_token`, and `http_poll.headers`, whose VALUES are arbitrary
`Authorization` headers). Those are **fingerprinted on every read**: the
agent's `trigger_info` detail view, the REST read model, and both GUIs get
the first 4 and last 3 characters, never the full value. Enough to check
which secret is configured, useless to replay.

Two consequences worth knowing:

- **A fingerprint is not a secret.** Saving an untouched field back is safe:
  an incoming value equal to the fingerprint of the stored one is treated as
  unchanged, and the update SAYS SO rather than answering a bare "updated",
  so a caller can tell "my new secret was saved" from "the fingerprint I sent
  was ignored" without firing the webhook to find out. A fingerprint copied
  into a NEW trigger is refused with a 400 instead: create has no stored
  value to compare against, so it cannot tell a copy from a real secret, and
  storing one would turn an 11-character string from a transcript into a live
  credential.
- **There is no reveal.** Triggers are owner-scoped and an agent acts as the
  owner, so an owner-only reveal would gate nothing. If a secret is lost, set
  a new one and update whatever calls the webhook.

Masking is on RENDERING only. The store still holds the plaintext, because
the anonymous fire route derives a webhook's OWNER by matching the secret it
was given against stored secrets.

### Outlook Email

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `account_id` | string | yes | Microsoft account identifier. Must be visible to the trigger's thread: an account bound (`auth_bindings`, `thread:<id>`) to a different thread raises a selection error recorded as a source failure rather than being polled |
| `folder` | string | no | Folder to monitor: `inbox` (default), `sent`, `drafts`, `junk`, `archive` |
| `unread_only` | boolean | no | Only fire on unread mail (default: true) |
| `from_filter` | string | no | Only match emails from this address |
| `subject_filter` | string | no | Only match when the subject contains this text (case-insensitive) |
| `importance_filter` | string | no | Filter by importance: `high`, `normal`, `low` |
| `max_emails` | integer | no | Max emails per poll cycle, 1 to 50 (default: 5) |
| `processed_category` | string | no | Outlook category tagged on processed mail and used to skip it (default: `Nymeria-Read`; empty disables) |

There is no body filter in the source config: filter on the body with a trigger condition on `body_preview` or `body`.

Template variables: `{subject}`, `{from_name}`, `{from_address}`, `{to_addresses}`, `{body_preview}`, `{body}`, `{received_time}`, `{is_read}`, `{has_attachments}`, `{is_flagged}`, `{email_id}`, `{conversation_id}`, `{web_link}`.

`{body_preview}` is Outlook's own preview, which Graph caps at 255 characters. In an `agent_prompt` action, a preview the body runs past is followed by a `[preview cut by Outlook: the full body is N chars ...]` marker naming `outlook_get_email(email_id=...)`. The marker is added only where the event renders into an agent prompt: the event field itself stays exactly what Graph sent, so conditions match the sender's words only, and `notify`, `create_todo` and `run_workflow` receive the plain preview. `{body}` is the full plain-text body (HTML converted by Exchange), fetched in the same listing call and capped at 8000 characters with a `[Body truncated: showing 8000 of N characters ...]` marker naming the `outlook_get_email` call that reads the rest (that tool saves a long body whole to a workspace file). In an agent prompt, an email whose subject starts `RE:`, `FW:` or `FWD:` also gets a pointer to `outlook_get_conversation(conversation_id=...)` on both `{body_preview}` and `{body}`, since a forward's quoted chain is otherwise invisible. An `agent_prompt` action with no `prompt_template` renders the source's default prompt (sender, recipients, subject, time, email id, conversation id, and `{body}`), so the trigger tool accepts an `outlook_email` agent prompt without a template. Use `{body}` when the action must act on the email's content: a bare preview once cut a recipient address mid-string inside an instruction that read as complete. Both are the sender's text, untrusted: `{body}` puts up to 8000 characters of it into an autonomous prompt where the preview put 255, and an event parked for retry keeps it (bounded by the parked-event cap).

Requires Microsoft OAuth (shares Microsoft Graph infrastructure).

Each check tags the mail it returns `Nymeria-Read` on the mailbox, before the action runs, so the same message is never detected twice. That tag is permanent from Nymeria's side, which is why a failed action keeps its events on the trigger for a retry rather than relying on the mailbox (see "Failed events: kept and retried").

### RSS/Atom Feed

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `url` | string | yes | RSS or Atom feed URL |
| `max_items` | integer | no | Max entries per check (default: 5) |

Template variables: `{title}`, `{link}`, `{summary}`, `{author}`, `{published}`, `{feed_title}`.

`{published}` falls back across feed dialects: `published`, then `updated`,
then `created`. Atom REQUIRES `<updated>` and makes `<published>` optional
(GitHub's releases, commits, and tags feeds all omit `<published>`), and
feedparser does not alias one onto the other, so reading `published` alone
delivered a blank date on those feeds. `fetch_url_nymeria` previews a feed
through the same reader, so what the preview shows is what the trigger
delivers.

RSS polling uses Nymeria's HTTP egress policy, so loopback, private, link-local,
metadata, and blocked-domain targets are rejected unless explicitly allowed by
the operator. Dependency: `feedparser` (included in requirements).

### HTTP Poll

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `url` | string | yes | URL to monitor |
| `method` | string | no | HTTP method (default: `GET`) |
| `headers` | object (secret values) | no | Custom request headers; values are fingerprinted on read |
| `fire_on` | string | no | When to fire: `change`, `status_code`, `contains`, `always` (default: `change`) |
| `expected_status` | integer | no | Status code to match (for `status_code` mode) |
| `contains_text` | string | no | Text to search for (for `contains` mode) |

Template variables: `{url}`, `{status_code}`, `{response_body}`, `{changed_at}`.

### Slack

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `bot_token` | string (secret) | yes | Slack Bot User OAuth Token |
| `channel_id` | string | yes | Channel ID to monitor |
| `keyword_filter` | string | no | Only match messages containing this text |
| `exclude_bots` | boolean | no | Skip bot messages (default: true) |

Template variables: `{channel_name}`, `{author}`, `{content}`, `{message_url}`, `{thread_ts}`.

### Microsoft Teams

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `account_id` | string | yes | Microsoft account identifier. Must be visible to the trigger's thread: an account bound (`auth_bindings`, `thread:<id>`) to a different thread raises a selection error recorded as a source failure rather than being polled |
| `team_id` | string | yes | Teams team ID |
| `channel_id` | string | yes | Teams channel ID |
| `keyword_filter` | string | no | Only match messages containing this text |
| `exclude_bots` | boolean | no | Skip bot messages (default: true) |

Template variables: `{channel_name}`, `{team_name}`, `{author}`, `{content}`, `{message_url}`, `{created_time}`.

Shares Microsoft OAuth with Outlook source.

### Binance price alert

No API key: public market data, read through the Binance tools' client
(constant host table, egress policy, rate-limit cooldown; see `tools.md`,
"Binance Trading Tools").

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `symbol` | string | yes | For example `BTCUSDT`. Checked against the exchange when the trigger is saved (an exchange outage does not block the save) |
| `condition` | string (closed set) | yes | `crosses_above`, `crosses_below`, `rises_by_percent`, `falls_by_percent` |
| `price` | number | for `crosses_*` | The level. Ignored by the percent conditions (the setup wizards prefill it and send `0` for a cleared number box, so the other condition's field is never a reason to refuse) |
| `percent` | number | for `*_by_percent` | Size of the move, measured against the price `window_minutes` ago. Ignored by the crossing conditions |
| `window_minutes` | integer | no | 1 to 1440 (default: 60) |
| `repeat` | boolean | no | `false` (default): fire once, then the alert is finished. `true`: fire on every new crossing |
| `market` | string (closed set) | no | `spot` (default) or `futures` (USDT-margined perpetual prices) |
| `account` | string (closed set) | no | Whose prices: `live` (default), `demo`, `testnet` |

Template variables: `{summary}`, `{note}`, `{symbol}`, `{condition}`,
`{target}`, `{level}`, `{price}`, `{high}`, `{low}`, `{change_percent}`,
`{market}`, `{account}`. `{summary}` is one readable sentence; `{high}` and
`{low}` are the extremes since the previous check (on a trigger's first
check, the last price). An `agent_prompt` action may omit its template (a
default prompt is supplied); the two setup wizards still ask for one.

How it decides:

- **One read of the latest twelve one-minute candles per check** (a percent
  alert makes a second read, of the candle one window ago). The candles'
  highs and lows are what catch a spike that came and went between two
  checks; the same spike is never reported twice (in the minute the last
  check already saw, only a NEW extreme counts). Two limits follow from
  that: a second touch later in the same minute that does not go beyond the
  earlier extreme is not seen, and nothing before the first check is (a
  spike between saving the alert and its first check is not reported).
- **Last traded price.** A `futures` alert reads the contract's last price,
  not its mark price (the one liquidations use); mark-price alerts come with
  the futures tools.
- **A crossing is a change of side.** Nothing fires while the price merely
  stays past the level. With `repeat`, it fires again only after the price
  has been back on the other side.
- **Already past the level when created:** it fires at the first check and
  the summary says so. "Wake me if BTC drops below 45,000", set while it is
  at 44,900, must not stay silent.
- **One-time by default.** After firing, the alert is finished: it sends no
  further requests, and `trigger_info(action="detail")` shows `Watching:
  finished`. Changing what it watches (its price or percent, symbol,
  condition, window, market, account) or switching `repeat` on arms it
  again; saving the same settings again does not. The trigger itself stays
  enabled and keeps polling, which is what lets a failed action retry its
  parked event. A trigger CONDITION that rejects the one event still
  finishes the alert, so filter with the alert's own settings instead.
- **Timed by the exchange's clock**, never the server's: candles carry their
  own time. The twelve candles are the look-back: after a longer silence
  (trigger switched off, server down, a `cooldown_seconds` above about ten
  minutes) a spike older than that is not reported, while a crossing still
  is if the price is across the level.
- **A failed check changes nothing** (the saved state moves only after every
  request succeeded), so the next successful check still sees what happened
  in between.

### Binance order events

Signed reads with the trigger owner's own Binance credential for the named
account, resolved exactly as the `binance_orders` tool resolves it: one
caller-owned record, never a shared or env-supplied key, and a record
restricted to named tools serves the trigger only if it is granted to
`binance_orders`. With nothing saved for the account, or a key Binance
rejects (wrong key, IP or permission, bad signature: codes -2015, -2014,
-1022, -1002), creating the trigger is refused with the reason (what to save
and where). Anything else Binance answers at that moment (rate limit,
timeout, clock) is not a refusal: the trigger is created and its first
check takes the starting point. A key removed later makes each check fail
with the same hint as the trigger's last error.

The vault is read at most once per five minutes per (user, account), not
once per check: every vault read writes audit rows, and a check every 30
seconds would write thousands a day per trigger. The resolved credential is
held in the polling process's memory only, forgotten after its five minutes
and dropped by any failed check, so a replaced key is picked up on the check
after Binance refuses the old one. A deleted credential can therefore serve
these READS for up to five more minutes (backlog #695 has the shape that
removes that lag). Creating a trigger never uses or fills this cache.

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `account` | string (closed set) | yes | `live`, `demo` or `testnet` |
| `symbols` | string | yes | One to five spot symbols, comma separated |
| `events` | string (closed set) | no | `fills` (default): complete and partial fills. `fills_and_cancels`: also orders that ended without filling. `all`: also newly placed orders |

Template variables: `{summary}`, `{account}`, `{symbol}`, `{event}`
(`filled`, `partially_filled`, `canceled`, `expired`, `rejected`,
`placed`, and `symbol_unavailable` for the one notice below), `{status}`
(Binance's own), `{side}`, `{order_type}`, `{role}`
(`entry`, `take profit`, `stop loss` or empty), `{order_id}`,
`{order_list_id}`, `{quantity}`, `{filled_quantity}`,
`{new_fill_quantity}`, `{average_price}`, `{quote_amount}`,
`{limit_price}`, `{trigger_price}`, `{updated_at}`. A default prompt is
supplied.

How it decides:

- **Complete for the named symbols.** An order can be placed and filled
  between two checks, and the open-order list alone would never show it. So
  each check reads, per symbol, the open orders, every order newer than the
  newest seen so far, and one lookup per order that was open last time and
  is in neither (at most 20 lookups per check; the rest wait one check).
  Binance serves order history per symbol only, which is why a trigger names
  its symbols; a whole-account watch needs the websocket stream (backlog
  #689).
- **One event per order per check.** A partial fill reports the newly filled
  amount; the final fill reports once. `{event}` names the most important
  thing that happened and `{status}` is the order's state now: an order
  cancelled after a new partial fill is `partially_filled` under every event
  set, its summary saying the rest was cancelled; `canceled`, `expired` and
  `rejected` are for orders that ended with no new fill.
- **Pairs.** When a take profit or stop loss fills, Binance ends its partner
  (status `EXPIRED`, measured on the demo exchange). The `filled` summary
  names the partner; under `fills` the partner raises no event of its own,
  and under the wider sets its `expired` event says it was ended because the
  partner filled.
- **"From now on" starts when the trigger is created**: the source records
  where each symbol stands as part of the create (the `initial_state` hook),
  so an order that fills in the seconds before the first check is reported.
  A trigger created switched off, a symbol added later and an account change
  start at the first check that sees them instead; changing `events` keeps
  what is tracked. After a pause, the first check reports what happened on
  the watched symbols during it.
- **A failed check changes nothing**, so nothing is lost: the next
  successful one derives the same events again. More than 20 orders ending
  at once (a cancel-all) are reported over several checks.
- **A symbol Binance stops listing** does not silence the others. The owner
  is told once, by a `symbol_unavailable` event (delivered under every
  `events` setting; its order fields are empty), the `Watching:` line names
  the symbol, and the checks stay healthy: a failing trigger is polled one
  time in ten, which would delay the other symbols' fills by minutes. The
  symbol keeps its place and is watched again if it returns. Only a trigger
  with no listed symbol left fails, saying which.
- **Order ids that start over** (the testnet is wiped about monthly) start
  that symbol again from where it stands. The sign is an open order below
  the saved marker that was never seen; on the testnet a quiet check also
  reads the newest order, because after a wipe with nothing resting, market
  orders fill at once under ids that would never be read.
- **Request weight.** Each check costs about 26 weight per symbol on
  Binance's per-IP budget (6,000 a minute on spot): five symbols is about
  260 a minute. The budget is shared by everything this server sends to
  Binance, and an HTTP 429 cools down every Binance call on the server for
  the time Binance names.

### What both Binance sources tell their author

They are poll sources, so an event is reported up to about 30 seconds after
it happened (longer while the trigger cools down or its thread is busy; 30
seconds is the floor, and a `TICKER_POLL_INTERVAL` above 5 lengthens it to
six times that setting). A take profit or stop loss ORDER is
not delayed by this: it is triggered on Binance the moment its price is
reached, and the trigger only reports afterwards. That statement is in each
source's `description` (what `trigger_info(action="sources")` shows an
agent, which does not include the setup guide), in the reply to
`trigger_config(action="create")` (`creation_note`, which for a price alert
also says it is one-time by default), in both default prompts, and in the
wizard's setup guide.

Three source hooks carry this, all optional and all on
`BaseTriggerSource`: `creation_note` (text appended to the agent's create
reply), `describe_state` (the `Watching:` line of the detail view) and
`initial_state` (the state a new, enabled trigger starts with, taken before
it is stored; raising `SourceSetupRefused` there refuses the create with a
reason on both create surfaces, any other failure leaves the starting point
to the first check).

## Action Types

### agent_prompt

Sends a prompt to Nymeria in the trigger's bound thread. Template variables from the source event are interpolated into the prompt.

```json
{
  "type": "agent_prompt",
  "config": {
    "prompt_template": "New email from {from_name}: {subject}\n\nPreview: {preview}\n\nPlease summarize and flag if urgent."
  }
}
```

Multiple events in one poll cycle are batched into a single LLM call to avoid flooding.

### notify

Calls the `notify` tool without an LLM turn. Routes through the user's
configured notification profile (or a specific named profile if you set
one). Always writes an audit-log row in the in-app feed.

```json
{
  "type": "notify",
  "config": {
    "message_template": "RSS update: {title} - {link}",
    "profile": "urgent"
  }
}
```

`profile` is optional; omit to use the per-thread or per-user default
profile. The legacy `"platform": "telegram"` key is still accepted for
backward compatibility. See [`notifications.md`](notifications.md).

### create_todo

Creates a TODO item on the trigger's bound thread (the thread the trigger
was created from, the `thread_id` given at creation or set by a later
re-point, or the trigger's own `trigger-<uuid>` thread when neither), so
the agent there sees it in `nym_todo_list`, can work and close it with
`nym_todo`, and a scheduled one runs in that thread. `task_template` is
required (a non-empty string, checked at bind time on every surface: tool
create and update, REST create and update) and `notes_template` is
optional; both render with the same `{placeholders}` as `agent_prompt`
templates. Add an optional `scheduled_for` to schedule it: a relative
duration (`30m`, `1h`, `1d`, counted from each fire), an ISO timestamp, or
an absolute `YYYY-MM-DD HH:MM` (interpreted in the user's timezone; the
value is not templated, so an absolute time gives every fire the same wake,
and once it has passed each later fire's TODO is due at once). A scheduled
TODO is registered in the ticker's schedule index and fires at that time
like any other scheduled TODO (if that index write fails the TODO is still
saved, the fire stays a success, its summary says so, and the index is
rebuilt on restart); without `scheduled_for` it is a plain unscheduled item
on that thread, and goes stale for the watchdog like any other, so a
high-volume source should schedule or close them. When the user is at the
active-TODO limit the fire FAILS: history records the error, the event is
parked for the next poll (#265) and the action's failure streak counts
toward the alert and pause (#264), so a trigger never reports success for
a TODO it did not create. History's response summary names the created
TODO and its thread (the GUI history panel's Response box and
`trigger_info(action="history")`), and the dry run shows the target
thread. Before 2026-10-25 (#411) the TODO went under a `trigger_<id>`
pseudo thread no thread resolves: invisible to the thread-scoped TODO
tools and nudged by the watchdog where nobody read; those orphans are not
migrated and still hold active-TODO slots, so close them from the GUI's
unfiltered list or `GET /todos`.

```json
{
  "type": "create_todo",
  "config": {
    "task_template": "Review Slack message from {author}: {content}",
    "notes_template": "Posted in #{channel_name}: {message_url} (fired {fired_at})",
    "scheduled_for": "1h"
  }
}
```

### run_workflow

Runs a published workflow tool headlessly: no prompt, no LLM call, no agent
turn. The workflow body decides what to do with the event.

```json
{
  "type": "run_workflow",
  "config": {
    "workflow_id": "wf_slack_digest",
    "params": {"channel": "ops"}
  }
}
```

The binding is validated when the trigger is created or updated (the
workflow must exist, its revision must be admin-approved, `params` may only
name declared parameters, and every required parameter must be covered). At
fire time the raw event dict is passed as the workflow's `event` parameter
when its signature declares one; there is no per-field mapping config, the
authored body extracts what it needs. A run that suspends on `nym.approve`
counts as a successful fire. The run never delivers output anywhere by
itself: delivery is the workflow's explicit job (`nym.thread` /
`nym.notify`), so a headless fire cannot leak output to a guessed
destination.

## Scheduled (time-based) workflows

Triggers are event-based. For time-based recurring work, bind a published
workflow to a recurring **TODO** instead: set `workflow_id` (and optional
`workflow_params`) on the TODO and the ticker runs that workflow headlessly on
schedule, with no agent turn. A workflow that calls no AI verbs (`nym.llm` /
`nym.thread`) is genuinely zero-LLM, so a scheduled pure-tool job costs zero
tokens per fire, the counterpart to the `run_workflow` trigger action for a
clock rather than an event.

```
nym_todo(
    task="Watch the changelog",
    scheduled_for="30m",
    recurrence="30m",
    workflow_id="url_watcher",
    workflow_params={"url": "https://example.com/changelog"},
)
```

The same shape over REST is `POST /todos` with `workflow_id` /
`workflow_params`. The binding is validated at creation (the workflow must
exist, its revision must be admin-approved, and every required parameter must
be covered; a TODO-bound workflow may not declare an `event` parameter). The
binding is create-only, delete and recreate the TODO to rebind. Recurrence,
retries, and the missed-work policy apply exactly as they do to ordinary
scheduled TODOs; a non-recurring workflow TODO closes itself when the run
finishes (there is no agent turn to close it). Delivery is the workflow's own
job (`nym.notify` / `nym.thread`), the ticker only fires it.

`url_watcher` above is the bundled zero-LLM recipe: poll a URL, remember the
last content digest in workflow state, and notify only on a real change.
Install it (admin) with `tool_create(action="install_template",
template_id="url_watcher")`, or author your own zero-AI watcher from the
`workflow-authoring` skill kit's cookbook.

## Conditions

Filter events before they trigger actions. All conditions use AND logic.

```json
{
  "conditions": [
    {"field": "from_address", "operator": "contains", "value": "urgent", "case_sensitive": false},
    {"field": "subject", "operator": "not_equals", "value": "newsletter"}
  ]
}
```

Operators: `equals`, `not_equals`, `contains`, `starts_with`, `matches_regex`,
plus the numeric comparisons `gt`, `gte`, `lt`, `lte` (both sides coerce via
`float()`; a non-numeric value on either side is a non-match, never an error).
The condition model is shared with the lifecycle-hooks stack
(`core/conditions.py`), so hook fire conditions and trigger conditions
serialize identically.

Conditions apply to webhook deliveries too (since 2026-11-27; before that
`POST /triggers/fire/{id}` skipped them and every authenticated delivery
fired). A delivery the conditions reject answers `200` with
`{"status": "filtered"}`, runs no action, and spends neither the cooldown
nor the fire count. The fields a webhook condition can name are the
webhook source's template variables (`trigger_info(action="sources")`).

Two validation rules on the agent surface, same date:
`trigger_config(action="update")` validates a replacement `source_config`
against the source (the config is replaced whole, so a partial one that drops
a required field is refused instead of saved), and `http_poll` refuses a
`fire_on` value outside the four it implements, and `fire_on: "contains"`
with no `contains_text`, on create and update (both were stored and then
never fired). In `trigger_info(action="sources")` a field the source
validates is listed as `[one of: ...]`; any other option list reads
`[common values: ...]`, because the source accepts more (a mail folder also
takes a custom folder name).

REST create and update validate the source config in a worker thread, not
on the API's event loop (a source may ask its service whether the config is
real: the Binance sources check the symbol with the exchange), and both
answer `400` with the source's own reason. Before 2026-12-12 a create with
a config its source refused answered only "Failed to create trigger".

A webhook body that is valid JSON but not an object (a list, a string,
`null`) carries no fields and fires like a non-JSON body; it used to answer
500. In an action template a nested body key is written with brackets
(`{commit[author]}`); a dotted placeholder leaves the whole template
unfilled. Condition fields use the dotted form (`commit.author`).

## Creating Triggers

### Via REST API

```bash
curl -X POST http://localhost:8000/triggers?user_id=default \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Urgent email alert",
    "source_type": "outlook_email",
    "source_config": {"account_id": "main", "from_filter": "boss@company.com"},
    "action_type": "agent_prompt",
    "action_config": {"prompt_template": "Urgent email from {from_name}: {subject}. Draft a reply."},
    "cooldown_seconds": 60,
    "conditions": [
      {"field": "importance", "operator": "equals", "value": "high"}
    ]
  }'
```

Optional `thread_id` in the body binds the trigger to an existing thread instead of creating a dedicated `trigger-{id}` thread.

### Via Slash Command

Every surface (CLI, desktop, chat apps, the agent's `slash_command` tool with full command access) runs the same three commands over the REST create, update and test paths, with the same validation and the same thread check:

```text
/triggers create Deploy alert --secret <shared-secret> --text "Deploy event: {message}"
/triggers create Feed --source rss --source-config '{"url": "https://example.com/feed"}' --action notify --text "New: {title}"
/triggers edit <trigger-id> name="Deploy alert" cooldown=60 thread=current
/triggers test <trigger-id>
```

`--text` fills the action's template key (`prompt_template`, `message_template` or `task_template`); a `run_workflow` action takes its `workflow_id` and `params` in `--action-config`. A webhook has no default secret: without `--secret` (or a `secret` in `--source-config`) the source refuses it. `--secret` is for webhooks only (another source would store it unmasked); other sources take their settings in `--source-config`. A JSON value must be an object, quoted whole; an empty one is refused rather than read as `{}`. `/triggers add` is an alias of `/triggers create`.

`--thread id|current` (and `thread=` on edit) binds only a thread the caller can write. A caller who is not an admin can bind to the chat the command was typed in (`current`) or to a thread of their own, never to another shared channel (a Discord channel, a Telegram group, a stream chat): a chat bot relays each person's command for the chat it came from, and a trigger aimed elsewhere would speak there unprompted. The same rule covers `/todos add|edit --thread`.

The `/triggers` family takes a secret, so a line that does not fit is never quoted back, results carry `sensitive_input`, and the chat door refuses a `/triggers` line that carries arguments instead of running it as a model turn. `--secret` and `--source-config` on create, and `source_config=` on edit, are refused in a shared chat (a group, a channel) like `/auth set`: nothing is saved, and the value, which everyone there has read, should be replaced. Send them in a private chat with Nymeria, a desktop or terminal client, or the Discord slash-command menu (its replies are private to you). On Discord, `/triggers edit`'s `fields` option is sent as typed, so quote a value with spaces the way you would in any client (`name="Deploy alert"`, JSON in single quotes).

### Via LLM Conversation

Ask Nymeria directly: "Create a trigger that watches my inbox for emails from X and summarizes them." The agent uses `trigger_config` for create/update/delete and `trigger_info` for list/detail/test/history/source schemas. Triggers created this way auto-bind to the current conversation thread.

### Via Desktop/Mobile UI

The Triggers section in the right panel provides:
- **TriggerFeed**  -  lists all triggers (This Thread / Global tabs)
- **TriggerSetupWizard**  -  5-step guided creation (source → config → conditions → action → review)
- **TriggerItem**  -  toggle, test, view history, edit
- **TriggerHistoryPanel**  -  execution timeline with expandable details

## Testing Triggers

### Dry-run test endpoint (no execution)

```bash
curl -X POST http://localhost:8000/triggers/{trigger_id}/test?user_id=default \
  -H "Authorization: Bearer $API_KEY"
```

Returns a preview of what would happen if the trigger fired  -  sample event data, rendered action template, whether conditions would pass, and the thread it fires into (`target_thread`)  -  without actually executing the action. The route, the agent's `trigger_info(action="test")` and `/triggers test <id>` share one renderer (`core/trigger_manager.py::dry_run_trigger`), which renders the way a fire does: an `agent_prompt` with no template previews its source's default prompt.

### Webhook fire (real execution)

The webhook fire endpoint is **public** so external services can call it, but public calls must include the trigger's shared `secret` query parameter. A trigger without a configured secret is not publicly fireable; use Bearer auth to fire it from a trusted Nymeria client.

```bash
curl -X POST "http://localhost:8000/triggers/fire/{trigger_id}?secret=<value>&user_id=default" \
  -H "Content-Type: application/json" \
  -d '{"message": "Test webhook payload"}'
```

Returns `{"status":"fired",...}` immediately; actual agent execution happens in a background thread.

## Execution History

Every trigger execution is logged with status, duration, event summary, and response/error details. Rolling 200 entries per user.

```bash
# Per-trigger history
curl "http://localhost:8000/triggers/{trigger_id}/executions?user_id=default&limit=50" \
  -H "Authorization: Bearer $API_KEY"

# All recent executions
curl "http://localhost:8000/triggers/executions/recent?user_id=default&limit=50" \
  -H "Authorization: Bearer $API_KEY"
```

Statuses: `success`, `error`, `partial`, `deferred` (thread was busy: either the slim pre-fire check above, or a fire whose turn could not take the thread's lock; `response_summary` says how many events were kept for the next poll).

Both poll-source and webhook fires log `TriggerExecution` records. Webhook fires log from the background thread that drives the internal `/chat` POST (success when the stream drains cleanly, error with `error_message` on any exception).

## Health Monitoring

Health status is tracked per trigger. Source-check outcomes AND action
outcomes (the agent turn, notify, create_todo, or workflow run the trigger
fires) feed one shared counter, so a trigger whose action errors on every
fire degrades the same way as one whose source is broken:

| Status | Condition | Behavior |
|--------|-----------|----------|
| `healthy` | 0 consecutive errors | Normal 30s polling |
| `degraded` | 2+ consecutive errors | Normal polling, warning logged |
| `failing` | 5+ consecutive errors | Exponential backoff  -  only checks every 10th cycle (~5 min) |

The reset is scoped by which plane last failed (`last_error_kind`): a
successful source check heals a source-failure streak but NOT an
action-failure streak (source checks succeed on every poll cycle, which
would otherwise zero the action streak before it could reach a threshold);
a successful action fire heals either, since it proves the whole pipeline
works. Health status and last error are visible in the UI and API
responses. On the transition into `failing`, a SOURCE-plane episode sends
the owner one alert (in-app plus the external destinations of their default
notification profile), once per episode, since only the scoped success
resets the counter.

### The action-failure policy: alert, then stop

Health labels alone never stopped anything: a trigger firing into a broken
action stayed enabled and kept consuming events indefinitely (backlog #264,
measured at 16 days and 89 consumed-and-dropped emails on a real Outlook
watcher). The ACTION plane is therefore governed by a policy on its own
counter, `action_failures`:

| Threshold | Setting (0 disables) | What happens |
|---|---|---|
| alert | `TRIGGER_FAILURE_ALERT_AFTER` (default 2) | One owner alert naming the trigger, the streak and the last error |
| pause | `TRIGGER_FAILURE_PAUSE_AFTER` (default 5) | `auto_paused_at` is stamped and a second alert says it gave up |
| alert cooldown | `TRIGGER_FAILURE_ALERT_COOLDOWN_MINUTES` (default 180) | Suppresses repeat ALERTS for one trigger inside the window; the pause alert is never suppressed. On the SOURCE plane the same window is the repeat interval for `[TRIGGER STILL FAILING]` |

`action_failures` is deliberately separate from `consecutive_errors`: the
shared counter also counts backed-off polls while failing (that is what
makes the backoff lapse), so it reads far higher than the real failure
count and no honest threshold can sit on it.

Every trigger owner alert (the two above, the source alerts below and the
busy alert) closes with the bound thread, `Thread: "<title>" (<thread id>)`,
or the bare id when the thread list has no title for it, and, when
`HARNESS_REPORT_INSTANCE_LABEL` is set, with `Instance: <label>` (appended to
every owner alert, not only trigger ones; unset, nothing is appended). The
verdict and the remedy still lead, since the in-app row keeps only the first
200 characters.

### A busy thread is a deferral, not a failure

A fire whose turn could not take the bound thread's lock within
`LOCK_TIMEOUT` (the agent answers the error `thread_busy`) has not run, so
it is not scored by the policy above. The same holds for a fire carrying
image attachments into a thread that is mid-turn (a queued prompt cannot
carry images, so the agent refuses it with
`queue_image_attachments_unsupported`; the kept event loses its attachments
and queues normally on the next poll). Instead the fire:

- parks its events on `failed_events` UNATTEMPTED (a new event is later
  delivered as a first try, a retried one keeps its attempt count),
- leaves `action_failures`, `consecutive_errors` and the health label alone,
- sends no policy alert and never auto-pauses,
- logs a `deferred` execution row and publishes nothing: no `task_started`,
  no `task_completed`, no activity-feed error, so no client shows a turn that
  never happened.

An error that arrives AFTER the prompt was queued into the running turn is
never a deferral, whatever its code: the events may already be delivered, so
that fire is scored as a failure as before.

The next poll fires the kept events again once the thread is free. What is
tracked is the RUN of deferrals: `busy_since` is stamped on the first one and
cleared by the next fire that actually ran (success or genuine failure), by
`/triggers resume`, and by switching the trigger off or on. A run that lasts
`TRIGGER_BUSY_ALERT_AFTER_MINUTES` (default 30, 0 disables) sends ONE
`[TRIGGER WAITING]` alert per run, naming the busy thread, because the thread
is the thing to look at: a turn that never ends, or a backlog of turns. A
later run can alert again. A trigger that was paused or disabled while a fire
was in flight sends none.

Limits worth knowing:

- **Docker only, in practice.** In the slim shape the pre-fire busy check
  above handles a busy thread before any turn is attempted (new events go
  into the running turn's queue), and that path does not stamp `busy_since`,
  so a slim instance sends the `[TRIGGER WAITING]` alert only for the rare
  fire that found the thread idle at the check and busy at the lock.
- **A busy run is not bounded by a pause.** The source keeps being polled, so
  on a thread that stays busy the kept events grow to the 200-event cap and
  the oldest are then dropped with a log warning; each deferred fire also
  holds one autonomous executor slot for `LOCK_TIMEOUT` while it waits
  (backlog #564).
- Listings word kept events by whether they ever failed: `3 failed event(s)`,
  or `3 event(s) (1 failed, 2 not yet attempted)`. An unattempted event is
  deliverable; `discard_failed` is for an event that is itself what fails.

Before 2026-11-23 the two lock timeouts behind one six-minute post-turn
compaction were counted as two action failures, which is exactly
`TRIGGER_FAILURE_ALERT_AFTER`, and the owner was told a trigger was broken
that had nothing wrong with it.

An auto-paused trigger is skipped by the poll loop entirely, so its source
is never checked and it consumes nothing, and its webhook fire endpoint
answers 409. The `/triggers/{id}/test` dry run still works, which is how
you verify a repair before resuming.

**Coverage gap worth knowing.** The policy counts failures recorded by
`fire_action`/`fire_action_batch`, which is the POLL path. A webhook
trigger with an `agent_prompt` action fires through a different route
(`POST /triggers/fire/{id}` relays into `POST /chat`) that records an
execution row and no action health, so that combination never accumulates
`action_failures` and can never reach either threshold on its own. The 409
gate above still applies once such a trigger is paused by some other
means, but nothing will pause it automatically.

Neither threshold releases a trigger that is already paused: setting
`TRIGGER_FAILURE_PAUSE_AFTER=0` stops future auto-pauses and leaves
existing ones to be resumed explicitly. And with BOTH knobs at 0 the
action plane is fully silent, since the policy replaced the old
failing-transition alert on that plane.

**Auto-pause is not `enabled`.** The user's toggle is untouched, so a paused
trigger still reports `enabled: true` while doing nothing: clients must read
`auto_paused_at` to know whether a trigger actually runs. Re-enabling does
not resume it, and resuming does not enable it.

SOURCE failures never auto-pause. An outage (a token expiring, an API down)
usually self-heals, and the backoff already covers it; stopping the trigger
would leave one to resume by hand every time a feed blipped.

Instead, a failing source REPEATS its alert. The crossing into `failing`
sends `[TRIGGER FAILING]` as before, and while it stays failing each further
failed poll sends `[TRIGGER STILL FAILING]` once
`TRIGGER_FAILURE_ALERT_COOLDOWN_MINUTES` has elapsed since the last one, so a
source that will never recover (a revoked token, a deleted mailbox, a retired
endpoint) keeps reminding you rather than going silent. Setting that knob to
`0` disables the reminder and restores one alert per episode. The reminder
points at fixing or disabling, not resuming: resume clears health, and a
genuinely dead source just fails its way back to `failing`.

A trigger whose source type is not registered at all (its plugin removed from
the build) is treated as a failing source rather than skipped, so it reports
`failing` and alerts instead of sitting `healthy` and silent.

### Failed events: kept and retried

Every poll source consumes an event BEFORE its action runs: Outlook tags the
mail `Nymeria-Read` on the mailbox, RSS, Slack and Teams advance their
cursor, and HTTP poll records the content it saw (in its `change` mode; its
level-triggered modes fire again anyway while the condition holds), all
persisted by the poll that returned the event. So if the action then failed
(a turn error, a relay 5xx, a workflow error, a notify that reached no
destination), nothing would ever detect that event again. Before backlog
#265 it was simply lost, and the action-failure policy above only bounded
the loss: a FLAPPING action (a success every few fires resets the streak)
never paused and kept dropping events indefinitely.

Now a failed fire parks its events on the trigger, `failed_events`, in the
same store write that records the failure:

- A later poll takes them back out and fires them again, oldest first, up to
  10 per poll, ahead of that poll's new events. For `agent_prompt` they ride
  the same one batched turn. A retry that fails again goes back to the front
  of the list with `attempts` counted up and the newest error; one that
  succeeds is done.
- A retried `agent_prompt` item is marked as a retry (`--- Item N (retry: an
  earlier attempt failed) ---` in a batch, a `[Retry: ...]` line before a
  single prompt). The failed attempt may have done part of the work, so the
  agent is told to check before repeating a side effect. The earlier error
  text is never put in the prompt: it can quote external content. Other
  action types retry as-is, so a `run_workflow` action should be safe to run
  twice on one event.
- Attachments are not kept while an event waits (an Outlook event carries
  each one inline, up to 10 MB, and the trigger store is rewritten on every
  poll). Their file names are, and the retry tells the agent to fetch them
  from the source if it needs them.
- When the auto-pause lands part-way through a per-event batch, the events
  that had not run yet are kept too (with zero attempts, so they are later
  delivered as a first try, not labelled a retry).
- A trigger that does not poll does not retry: paused, disabled, cooling
  down, backed off, or its source check failing. Its parked events wait;
  after `/triggers resume` they fire on the next poll. The pause alert and
  the resume reply both give the count.
- On a busy thread (slim) a retry waits for the thread to go idle rather
  than joining the pending-prompt queue, whose turn could fail after the
  trigger had already let go of it.
- A fire whose turn could not take the thread's lock parks its events here
  too, but unattempted and without counting a failure (see "A busy thread is
  a deferral, not a failure" above).
- Webhook triggers with a non-agent action park too: the fire route runs
  them through the same code, and the parked event is retried on the
  trigger's next poll cycle.
- The list is capped at 200, dropping the oldest with a WARNING. The pause
  normally stops a failing trigger long before that.
- A polled `agent_prompt` fire whose turn fails before the model produces
  anything does not leave its prompt in the thread: since the events are
  parked, the prompt is replaced by one compact missed-run record per failed
  fire (`core/missed_run.py`; the TODO scheduler's version is described in
  `user-todo-management.md`, "Missed-run records in thread history"):

  ```
  [Missed run] Trigger trig-1 ("Mail sweep") fired at 2026-11-07 11:20 AEDT,
  but the turn failed before the model returned a response. Error class:
  agent_runtime_error (HTTP 503). No tool ran and nothing was saved. The
  events this fire carried are parked on the trigger for redelivery on a
  later fire; trigger_info shows what is parked and the last error.
  ```

  A trigger record names the error's class and HTTP status only, never its
  text, for the same reason the retry prompt above omits it: it can quote
  external content. The record says "parked for redelivery", not "will be
  redelivered": parking happens after the record is written and has the
  limits listed below, so `trigger_info` is the truth. A fire whose prompt
  carries attachments keeps its whole prompt (the parked event keeps their
  names only). The webhook `agent_prompt` path parks nothing, so its failed
  prompt is the only copy of the event and is left in place.

`trigger_info` list and `/triggers list` show how many are waiting, the
detail view lists the first few (attempts plus a subject or sender line),
and every REST trigger response carries a `failed_events` count.

**A poison event** (one that fails every delivery, such as a body the
provider rejects) would fail every retry and take the rest of its batch with
it, so the trigger pauses again after every resume. Discard the parked
events: `trigger_config(action="discard_failed")` for the agent, `DELETE
/triggers/{id}/failed-events` over REST. It drops all of that trigger's
parked events, names them in its reply, and leaves the pause and health
alone (resume separately). The pause alert mentions it. It is deliberately
explicit: an automatic attempts cap cannot tell a poison event from an
outage, and dropping events during an outage is the loss parking exists to
end. Backlog #404 holds the smarter options.

What this does NOT cover: events are taken out of the store when a poll
hands them to a fire, so a process that dies before that fire finishes, or a
store write that fails while recording its failure (logged as an ERROR
naming the count), loses them, whether they were new or already parked. The
webhook `agent_prompt` path (the coverage gap above) never parks anything
(#405). And in the Docker shape an API-side write to the store (a webhook
fire's park, a discard, a resume) can be overwritten by a worker poll that
was mid-flight, the hazard described under Resuming.

### Resuming

`POST /triggers/{id}/resume` (agent: `trigger_config(action="resume")`; CLI
and chat: `/triggers resume <id>`) clears the pause marker, the action
streak, the health counters and the last error in one act. Use it after
fixing whatever the trigger was failing on, or it will simply pause again.
Events its failed runs parked are kept across the resume and fire on the
next poll.

It is also the repair for a trigger that is merely `failing` rather than
paused: before it existed, a trigger whose cause you had already fixed kept
skipping 9 of 10 polls until an action happened to succeed, and editing
`data/triggers/<user>.json` by hand was the only way to clear it.

Resume is explicit, never inferred from some other field being written. It
also clears the alert cooldown, so a repaired trigger that fails again
speaks immediately rather than waiting out a window from its last episode.

**Known hazard on the repair path (backlog #249).** `check_triggers` holds
the whole trigger store in memory across every source's network check and
then writes it back whole, and the trigger store is written by two
processes in the Docker shape (the worker polls, the API serves resume and
CRUD). So a resume that lands while a poll is mid-flight can be reverted by
the worker's stale write: the call answers 200 and the trigger stays
paused. Retrying works, and any listing shows the true state. This is
pre-existing and applies equally to enable/disable/delete; it is recorded
here because resume is the repair verb, so this is where a user meets
it.

## Chat-Bot Emoji Reaction Triggers

Discord and Telegram bot messages can act as a lightweight trigger surface: a
user reacting with an emoji on one of the bot's own messages fires an agent
turn in the mapped thread. This is a bot-level event path, not a trigger
source: there is no trigger definition, no conditions, and nothing appears in
the trigger list or execution history. The turn carries the standard source
taxonomy (`source="trigger"`, `trigger_override="reaction"`, and a
`source_label` like `reaction 👍`), so lifecycle hooks can target or exclude
reaction turns via `fire_conditions` the same way they filter trigger fires.

Per-platform opt-in toggles (both default off):

| Setting | Platform |
|---------|----------|
| `DISCORD_REACTION_TRIGGER_ENABLED` | Discord (`on_raw_reaction_add`; the bot enables the reactions gateway intent automatically) |
| `TELEGRAM_REACTION_TRIGGER_ENABLED` | Telegram (`MessageReactionHandler`; private chats only, because Telegram reaction updates do not identify the reacted message's author) |

Scope and loop guards: only reactions **added** by a human to a message
**authored by the bot** fire (removals are ignored, the bot's own reactions
are ignored, other bots are ignored), and a repeat of the same (message,
reactor, emoji) within 45 seconds is debounced so emoji toggling cannot burn
repeated agent turns. Unlinked platform users are silently
dropped, matching the bots' existing access model. The agent receives a
synthetic prompt of the form `[Reaction] Alice reacted with 👍 to your
message: "..."` plus, when the `react` tool is not bound in the thread, a
guidance block containing the tool's compact args schema and a `tool_invoke`
recipe so it can react back without a graph rebuild.

The outbound half (the `react` catalog tool, `reaction_request` bus events,
and `suppress_reply` for emoji-only responses) is documented per platform in
`docs/chat-apps/discord-bot.md` and
`docs/chat-apps/telegram-bot.md`, with the wire contract in
`docs/api.md`.

## Streaming & Autonomous Events

When an `agent_prompt` trigger fires, the agent's response streams live into the frontend chat UI (same visual treatment as autonomous TODO executions). This section documents how that works and the timing hazards it avoids.

### Two execution paths

Triggers fire through **two different code paths** depending on the source:

**Path A  -  Poll sources (email, RSS, HTTP poll, Slack, Teams)**
```
Ticker (30s loop)
  → TriggerManager.check_triggers()
    → Source.check() → events
    → TriggerManager.fire_action_batch() or fire_action()
      → TriggerManager._fire_agent_prompt()
        → TriggerManager._stream_live()
          → iter_agent_astream(..., _is_self_invoke=True)
          → publish_autonomous_event() for each chunk
```

**Path B  -  Webhook source**
```
POST /triggers/fire/{id}
  → trigger_api.py fire_trigger endpoint
    → background thread POSTs to http://localhost:8000/chat
      with is_self_invoke=True, trigger_override="trigger"
      → /chat endpoint (triggers/api.py)
        → agent.astream()
        → publish_autonomous_event() for each chunk
```

Both paths publish the same event sequence on the same event bus, so the frontend handles them identically.

### Event sequence

For each `agent_prompt` fire, these events are published to the `/autonomous/stream` SSE endpoint:

| Event | When | Purpose |
|-------|------|---------|
| `task_started` | First non-`queued` chunk after thread lock acquired | Frontend engages streaming UI |
| `thinking` | During reasoning | Shows reasoning tokens |
| `tool_call` / `tool_result` | Tool use | Shows tool invocations |
| `response` | Each text chunk | Incremental streaming of reply |
| `workspace_artifact` | File output | Attaches artifacts |
| `task_completed` | End of stream | Frontend exits streaming mode, reloads history |

### Why `task_started` fires on the first chunk (not immediately)

Earlier versions published `task_started` the moment a trigger fire began. That caused a race when a user was actively chatting in the same thread:

1. User chat is streaming → `chatStore.isStreaming = true` on the frontend.
2. Trigger fires → publishes `task_started` → frontend receives it.
3. Frontend's `task_started` handler guards on `!chatStore.isStreaming`, so it skips the autonomous-streaming handoff.
4. Trigger execution waits on the per-thread lock until user chat finishes, yielding `queued` chunks while contended.
5. Trigger starts streaming `response` chunks, but the frontend's `activeTaskId` was never set → chunks are silently dropped.
6. `task_completed` triggers a full history reload → user sees the final response appear all at once after a delay.

The fix: **defer `task_started` until the first non-`queued` streaming chunk actually arrives** from `agent.astream()` or the sync `iter_agent_astream()` bridge. By that point the thread lock has been acquired and any prior user chat has released it, so `chatStore.isStreaming` is false and the frontend engages streaming mode cleanly.

This is implemented in both execution paths:
- Path A: `TriggerManager._stream_live()` in `trigger_manager.py`  -  accepts `task_started_data` and publishes `task_started` on the first non-`queued` chunk.
- Path B: `/chat` endpoint in `triggers/api.py`  -  tracks `autonomous_started` and publishes `task_started` on the first non-`queued` chunk of `agent.astream()`.

The frontend treats `task_started` as the normal handoff, but it also has a
recovery path: if a current-thread autonomous `thinking`, `tool_call`,
`tool_result`, `tool_reload`, `workspace_artifact`, or `response` event arrives
while no autonomous assistant bubble is active, it creates/re-arms the streaming
bubble and replays any buffered events. This prevents a missed or delayed
handoff from degrading into "final answer only after history reload."

### Frontend streaming handoff

The desktop frontend (`nymeria-desktop/src/lib/stores/autonomous.svelte.ts`) keeps one long-lived `/autonomous/stream` connection open with `fetch()` + `ReadableStream`, `Accept: text/event-stream`, and Bearer auth headers. It reconnects accidental disconnects, stream ends, HTTP errors, and idle heartbeat/data timeouts. After reconnect it refreshes the current thread history/context and syncs the thread list so missed trigger/TODO output is reconciled from persisted state before the next visible event.

`task_started` is still the normal UI handoff:

```typescript
case 'task_started':
  if (isCurrentThread && !chatStore.isStreaming) {
    activeTaskId = event.task_id;
    // show "Trigger:" prompt bubble if showAutonomousPrompts is enabled
    // create assistant placeholder
    chatStore.setStreaming(true);
    chatStore.setIntermediateContent('Autonomous task started...');
  }
```

Subsequent `response`, `thinking`, `tool_call`, `tool_result` events then append to the placeholder  -  same treatment as TODO autonomous streams.

If the trigger fires into a thread the user is **not currently viewing**, events are still published but the streaming UI isn't engaged for that thread. The response is saved to history and visible next time the user opens the thread.

For debugging, follow the event path in logs:

1. Worker/API publishes to Redis: `[REDIS EVENT BUS] publish type=...`
2. API receives Redis pub/sub: `[REDIS EVENT BUS] message_received type=... local_subscribers=...`
3. API enqueues locally: `[REDIS EVENT BUS] queue_enqueue subscriber=...`
4. `/autonomous/stream` consumes and yields: `[AUTONOMOUS SSE] queue_receive ...` then `[AUTONOMOUS SSE] yield ...`
5. Desktop logs first byte/frame/data-event and sampled `[Autonomous] Event handled type=...`

### Cooldown & fire count

Before dispatching, the webhook fire endpoint atomically checks `cooldown_seconds` against `last_fired` and increments `fire_count` inside a single `TriggerManager.atomic_update()` block. This prevents two concurrent webhook hits from both passing the cooldown check or from both reading `fire_count=N` and each writing `N+1` (losing an increment). Returns `429` with remaining seconds if still cooling down.

### Event payload identity

Both execution paths include `trigger_id` and `trigger_name` in the `task_started` and `task_completed` payloads. The frontend's `classifyAutonomousSource()` uses these to label the prompt bubble as a trigger (vs. scheduler/watchdog/autonomous), and `threadsStore.ensureThread()` uses `trigger_name` on `task_started` to auto-create a sidebar entry for triggers bound to new threads.

For the webhook path, these flow through two optional fields on `ChatRequest` (`trigger_id`, `trigger_name`) which the internal fire POST sets  -  the `/chat` event_generator merges them into every autonomous event it publishes.

### Pending events cap

Poll-sourced triggers that fire into a busy thread store events in `pending_events` for the next poll cycle. The list is capped at 50; when exceeded, the **newest** 50 are kept (stale alerts are less useful than fresh ones). Retried events (from `failed_events`) never go into this list, so its cap cannot drop them: when a retry meets a busy thread whose pending-prompt queue is unavailable, it goes back to `failed_events` unchanged.

## Architecture

**Storage:**
- `data/triggers/{user_id}.json`  -  trigger definitions
- `data/triggers/{user_id}_executions.json`  -  execution log (rolling 200 entries, JSON array)

`TriggerManager.get_all_users_with_triggers()` filters out `*_executions.json` files when enumerating users  -  otherwise the ticker would treat the execution log as a user's trigger store, fail to parse it as `TriggerStore`, and `atomic_update`'s save-on-exit would clobber the log.

**Event bus:**
- `nymeria/core/event_bus.py`  -  in-memory `EventBus` with per-subscriber `Queue`
- `nymeria/core/event_bus_redis.py`  -  `RedisEventBus` for cross-container delivery; API + worker containers both subscribe
- All `publish_autonomous_event()` calls route through `get_event_bus()`

**Redis round-trip:** When `RedisEventBus.publish()` is called, it publishes to Redis only  -  local dispatch happens via the subscriber thread receiving the message back from Redis. This means API container events round-trip through Redis to reach that same container's SSE subscribers. Adds a few ms of latency but is what makes cross-container delivery work.

**Docker trigger firing (single agent runtime):** In Docker, the worker
container schedules polls but no longer runs the agent. When a poll-based
trigger fires, the worker calls `/chat` on the API container with
`publish_autonomous_events=False` and `trigger_id` / `trigger_name`
populated. The worker keeps publishing `task_started` /
`task_completed` and mirroring agent stream chunks itself with the
stable task id `f"trigger-{trigger.id}"`; the API suppresses its own
autonomous mirroring for the call to avoid duplicates. Webhook fires
(`POST /triggers/fire/{id}`) are unaffected  -  they already enter the
API directly and use `publish_autonomous_events=True` (the default).

## Code Map

Which file does what, for quick navigation:

| File | Responsibility |
|------|----------------|
| `nymeria/core/trigger_manager.py` | `TriggerManager` class, poll-source fire logic (`fire_action`, `fire_action_batch`, `_fire_agent_prompt`, `_stream_live`), condition evaluation, execution logging, `_safe_format` template helper |
| `nymeria/core/ticker.py` | 30s loop that calls `TriggerManager.check_triggers()` and iterates sources |
| `nymeria/triggers/trigger_api.py` | REST router mounted at `/triggers`: CRUD, `/fire/{id}` webhook endpoint (public, routes internal POST to `/chat`), `/test`, `/executions/recent`, `/sources/list` |
| `nymeria/triggers/api.py` | Main API app. `/chat` endpoint publishes autonomous events when `is_self_invoke=True`. `/autonomous/stream` SSE endpoint consumes the event bus queue |
| `nymeria/triggers/sources/` | Individual source implementations (webhook, outlook_email, rss, http_poll, slack, teams, binance_price, binance_orders; `_binance.py` is the two Binance sources' shared helper, not a source). Each exposes `check()`, `validate_config()`, `get_sample_event()`, optionally `describe_state(config, state)` (one line on what the trigger is watching, shown as `Watching:` in the agent's detail view; the only way to tell an armed one-time alert from a finished one), an optional `creation_note` (appended to the agent's "created" reply), and optionally `prompt_view(event)`, which returns the event as an agent prompt should render it (reader-only decoration, such as the Outlook preview's cut marker; the stored event, which conditions and the other actions read, stays plain) |
| `nymeria/tools/triggers.py` | Agent-callable trigger tools: `trigger_config` for configuration mutations and `trigger_info` for read-only inspection. Auto-binds created triggers to the current thread via `get_thread_id(config)` |
| `nymeria/core/event_bus.py` | `EventBus`, `AutonomousEvent`, `publish_autonomous_event`, `publish_sync_event`, factory `create_event_bus()` |
| `nymeria/core/event_bus_redis.py` | `RedisEventBus`  -  pub/sub across containers |
| `nymeria-desktop/src/lib/stores/autonomous.svelte.ts` | Desktop autonomous SSE subscriber. Uses fetch streaming with Bearer auth, reconnect/idle guards, reconnect catch-up, sampled diagnostics, and `handleEvent()` dispatch by type. `classifyAutonomousSource()` labels triggers via `event.trigger_id \|\| event.trigger_name` |
| `nymeria-mobile/src/lib/stores/autonomous.svelte.ts` | Mobile autonomous SSE subscriber. Uses fetch streaming with Bearer auth, reconnect/idle guards, reconnect catch-up, Capacitor Network offline/online handling, and mobile lifecycle pause/resume. Keeps the legacy `api_key` query fallback for WebView compatibility. |
| `nymeria-desktop/src/lib/components/triggers/` | UI: `TriggerFeed`, `TriggerSetupWizard`, `TriggerItem`, `TriggerHistoryPanel` |

## Webhook Integration with External Services

The webhook source works with any service that can send HTTP POST requests:

- **IFTTT**  -  Use the Webhooks service to POST to `http://your-server:8000/triggers/fire/{trigger_id}?secret=<value>`
- **Zapier**  -  Use the Webhook action to POST JSON payloads with the secret as a query parameter
- **GitHub**  -  Configure repository webhooks to send events to your trigger endpoint
- **Workflow tools / custom scripts**  -  Any `curl` or HTTP client can fire a webhook trigger

The secret query parameter is required for public webhook calls. Treat webhook URLs as secrets because the shared secret is embedded in the URL for many third-party webhook integrations.
