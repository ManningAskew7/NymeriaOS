# Notifications

Nymeria has a pluggable notification system: users configure named
**destinations** (concrete delivery targets) and **profiles** (named bundles
of destinations), and the agent's `notify` tool picks profiles by name.
The agent never sees the underlying channel-type list, so new channels
plug in via a backend registry without touching the tool schema.

## Data model

```
Channel type (registry)      Destination (per-user)       Profile (per-user)
+--------------------+       +--------------------+       +--------------------+
| telegram           |  <-+--| my-phone           |  <-+--| default            |
| discord            |    |  | (type=telegram)    |    |  | dests: [my-phone]  |
| slack              |    |  +--------------------+    |  +--------------------+
| teams              |    |                            |
| webhook            |    +--| work-email         |    +--| urgent             |
| fcm                |       | (type=email_outlook)|   |  | dests:             |
| email_outlook      |       +--------------------+    |  |   [my-phone,       |
+--------------------+                                  |  |    work-email]    |
                                                       |  +--------------------+
                                                       |
                                          +-------------+
                                          |
                                  User-level preference:
                                  default_profile = "default"
                                  (per-thread override available)
```

## Resolution order

When the `notify` tool runs (or the trigger system fires a "notify" action),
the active profile is picked in this order:

1. **`profile=...` arg on the call** (per-call override).
2. **`ThreadConfig.notification_profile`** (per-thread override).
3. **`UserProfile.preferences['notifications']['default_profile']`** (per-user default).
4. **Built-in `"default"`** profile, auto-seeded from existing global env
   config (`TELEGRAM_BOT_TOKEN`, `DISCORD_WEBHOOK_URL`, etc.) the first time
   any code path looks it up.

If the resolved profile name doesn't exist, dispatch is treated as a no-op
(no destinations attempted, no errors). The in-app audit-log row is still
written so the user sees the notification.

## Channel types

Channel types are Python classes registered via
`core.notification_channels.register_channel_type(...)`. Each declares:

- `name`: unique identifier (e.g. `"webhook"`).
- `description`: human label shown in the UI.
- `config_fields`: list of `{key, label, secret, required, help}` UI hints.
- `send(...)`: delivery implementation.
- `auto_seed(settings)`: optional helper that bootstraps a default
  destination from existing env config (used during the BC transition).

Built-in types:

| Name | Description | Notable secrets |
|------|-------------|-----------------|
| `telegram` | Telegram bot. A message over Telegram's length limit is split into parts on route 2 (the bot splits on routes 1 and 3). Route order, first that applies wins: (1) the current thread's own Telegram chat (a `telegram_<chat>` thread or a bound thread), queued via the event bus for the bot serving that chat; (2) an explicit default chat (the destination's `chat_id`, else `TELEGRAM_DEFAULT_CHAT_ID`), sent directly; (3) the user's own Telegram chat, only when the account has exactly one linked Telegram identity (an account two people share gets no guess): the thread bound to that DM when the user owns the binding and its bot is enabled, else (shared bot configured) the per-sender `telegram_<linked id>` thread. Route 3 never picks a group or another account's chat. So a trigger or TODO alert from a thread with no Telegram route still reaches its owner with no default chat set. Routes 1 and 3 are best-effort: "queued" means published to the bus, and a bus-queued thread route resolves bindings in every process (the Docker worker included). | `bot_token` |
| `discord` | Discord incoming webhook. | `webhook_url` |
| `slack` | Slack incoming webhook. | `webhook_url` |
| `teams` | Microsoft Teams Graph API. Uses the user's authenticated Outlook OAuth token. | (none: uses OAuth token cache) |
| `webhook` | Generic JSON POST. Payload: `{message, summary, user_id, thread_id, task_id}`. Use for ntfy.sh, Home Assistant, IFTTT, custom backends. | `bearer_token`, `extra_headers_json` |
| `fcm` | Firebase Cloud Messaging push. Either to a specific device or broadcast to all the user's registered devices. | `device_token` |
| `email_outlook` | Email via the user's authenticated Outlook (Microsoft Graph) account. Reuses the same OAuth token cache as the `outlook_*` tools. Config: `to` (one or more addresses, comma-separated, all on one message), optional `cc`, optional `reply_to` (where replies go instead of the sending mailbox), optional `subject_prefix` (for example `[Nymeria]`), optional `account_id`. The body is always the full message, followed by a footer naming the sending thread and saying a reply is not read by it (the mail goes out as the Outlook account, so replies land in that mailbox's inbox). To copy one alert audience and not another, define two destinations and two profiles and pick per call with `profile=`. The subject is described under "Subjects" below. | (none: uses OAuth token cache) |

### Subjects

`notify(message, subject=...)` (and `nym.notify`) may carry an optional
caller subject, flattened to one line and shortened to at most 150
characters (at a sentence end or a word boundary with `...`; one very long
word is cut outright) by `clean_subject` in `core/notification_channels.py`. It travels as
`SendContext.subject`; the channel `send(message, destination, ctx, repo)`
signature is unchanged.

- Email (the only channel with `handles_subject = True`): subject =
  `subject_prefix` + the caller subject, or, without one, a subject derived
  from the message's first non-blank line: unchanged when it fits in 80
  characters, otherwise cut at a sentence end in the back half of that
  budget, else at a word boundary with `...`. A subject that already opens
  with the prefix is not prefixed twice: the prefix itself on a word
  boundary, or, for a bracket-tag prefix such as `[Nymeria Ops]`, a leading
  tag of the same family (`[Nymeria Ops / EmailManager] ...`), compared
  without case.
- Every other channel, including any registered without the attribute, and
  the in-app row: a caller subject becomes the first line, then a blank
  line, then the message. No subject: the message is passed unchanged.
- Owner alerts pass no subject, so their email subject is the derived
  opening of the message, which starts with the alert's `[TAG]`.

### Sender labels

A `notify` message opens with the sending thread's label: its callable
name, else its title, exactly the name `@` resolves (`core/mention.py::thread_label`).
When another of the user's threads answers to the same label, the label
carries the id, `Label (id)`, because `@Label` would be ambiguous. The
account preference `show_sender_label` (default on) turns it off; off,
output is byte-identical to the pre-label shape. Only the `notify` tool
labels: owner alerts and trigger alerts are ABOUT a thread, not from it.

It travels as `SendContext.sender_label`, split like the subject:

- `telegram` (`handles_label = True`): routes 1 and 3 hand it to the bot as
  bus event fields (`sender_label`, `sender_thread_id`; the bot renders it
  bold on every chunk, and a swipe-reply to it routes to
  `sender_thread_id`); route 1 drops it (the chat is the sender's own);
  route 2 puts `[Label]` on the first line of the text it sends.
- `email_outlook` (`handles_label = True`): named in the footer,
  `Sent by Nymeria thread "Label" (id)`.
- Every other channel and the in-app row: a `[Label]` first line.

### Answering an @thread request

A user who writes `@<thread> <prompt>` in a Telegram or Discord chat
(`core/mention.py`, resolved in the chat route) is not watching that
thread: those bots show only a `Sent to X.` ack. For those origins
(`user_requests.REQUEST_REPLY_SURFACES`, judged by the turn's
`platform_origin`) the route records the request (`core/user_requests.py`: id, the thread they wrote from and its
platform, the addressed thread; durable, 30-day expiry), binds `notify` on
the addressed thread permanently if it lacks it (one prompt-cache miss,
once; never a per-request toggle), and prefixes the prompt with a
`[User Request]` block: the user sees only what is sent with `notify`, and
`notify(request_id=...)` answers in the chat they wrote from. There is no
open/close, reminder or exactly-once: the id is a routing key, usable any
number of times by that thread for that user until it expires.

- Every other origin (desktop, CLI, MCP, Slack, Teams, WhatsApp, Twitch)
  renders the dispatched stream as before and gets no request and no block:
  telling the thread "the user sees only notify" would be false there.
- `notify(request_id=...)` skips the profile: a bus `notification` on the
  origin thread (always labelled, whatever the preference) plus an in-app
  row there. Expired keys are swept every 6 hours by the API.
- An unknown, expired, or other thread's id falls back to the profile and
  the result opens with a `[Note]` saying why. A thread that forgets the id
  (or lost it to compaction) still reaches the user through the profile.
- The Telegram and Discord bots show only an ack for an `@` dispatch (a
  native reply to the ack, like one to a labelled notification, routes back
  to that thread); mid-turn prompts from the dispatched turn (approvals,
  credential requests, model-swap consent) still reach the chat. A Telegram private chat
  or Discord DM with no binding is a router chat: a message must start with
  `@`, sent with `require_mention` (`../api.md`). Chat-app details:
  `../chat-apps/telegram-bot.md`, `discord-bot.md`.
- An ambiguous `@ref` is refused with every match as `Label (id)` and the
  advice to address it by id.

### Adding a new channel type

```python
# nymeria/core/notification_channels.py

class MyChannel(_BaseChannel):
    name = "my_channel"
    description = "Send via My Service"
    config_fields = [
        {"key": "endpoint", "label": "Endpoint", "secret": False, "required": True},
        {"key": "api_key", "label": "API key", "secret": True, "required": True},
    ]

    def send(self, message, destination, ctx, repo):
        api_key = repo.get_secret_field(dest_id=destination.id, field_name="api_key")
        # ... POST to destination.config["endpoint"] with `api_key`
        return SendResult.success("Sent to My Service")

register_channel_type(MyChannel())
```

The notify tool's schema doesn't change. The destination editor in the
Settings UI automatically picks up the new type from the `/notifications/channel-types`
endpoint and renders the right form fields.

## Audit log (in-app feed)

The desktop sidebar's notifications panel is the audit log of every
`notify` call. Each row carries:

- `summary`: short message body, the first 200 characters of the message
  (`NOTIFICATION_SUMMARY_MAX_CHARS` in `core/notifications.py`, the cap every
  in-app row writer uses); external destinations get the full text (the
  webhook and push previews keep their own budgets)
- `profile`: profile that routed the notification (e.g. `"default"`)
- `attempted`: destination names tried (excludes disabled destinations)
- `delivered_to`: destinations that succeeded
- `errors`: `{destination_name: error_message}` for failures

The frontend renders chips for each `delivered_to` entry and red chips for
errors. Rows are stored at `data/notifications/{user_id}.json`; capacity is
200 rows per user, unread rows are never evicted, oldest read rows go first.
A file that does not load keeps every row that validates, with the original
preserved under `data/notifications/quarantine/` before the file is rewritten.
One that cannot be read or preserved is not saved over: notifications are
still delivered but not recorded, and mark-read or delete answers 503.
Clearing the whole history (`DELETE /notifications`) still removes the file,
since that is what was asked (#401).

Owner alerts (`send_owner_alert`: the scheduler, trigger, delivery, store
repair and agent-settings alerts, all tagged like `[TRIGGER PAUSED]`) always
write a row and are written to survive that cut (#406): the tag, a subject
clipped to 40 characters, the verdict and the remedy command come first,
and the variable detail (full names, task text, the last error) comes last.
A user with no external destinations therefore still reads what happened
and what to type, such as `/triggers resume <id>`; the full text reaches
every external destination unchanged.

Owner alerts, and the stale-TODO watchdog's external delivery, go to the
profile the user chose as their default (`default_profile` in their
notification preferences), else the built-in `default` (#522; before
2026-12-10 they always used the built-in one, so a user whose destinations
lived in their own default profile got escalations in app only). The
preference has one reader, `notification_dispatch.user_default_profile`,
shared with the `notify` tool and the `nym.notify` workflow verb. It reads
the profile store on disk, because the Docker worker (which raises most
owner alerts and fires poll triggers' `notify` action) has no in-process
agent. A chosen profile that no longer exists falls back to the built-in
`default` with a logged warning: a deleted profile must not swallow a
message. A THREAD's profile is never used for owner alerts: it may point at
a customer-facing channel.

The `notify` tool's thread-level facts resolve the same way in both runtime
shapes (#677): the thread's `notification_profile`, its
`in_app_notification_level`, its label and the user's `show_sender_label`
preference come from the running agent's managers where there is one, and
from the same stores read off the data dir where there is none
(`notification_dispatch.disk_thread_stores`). Before 2026-12-13 a poll
trigger's `notify` action on the Docker worker read all four as their
defaults: a thread set to a quiet profile still delivered through the
user's default, an in-app level of `off` still wrote a row, and the message
carried no thread label.

An embedding provider that stays down is announced the same way
(`core/embedding_health.py`, #668). Memory, tool and skill search fall back
to keyword matching when an embedding call fails and say so only in their
own results, so an outage used to be silent (a prepaid balance at zero went
unnoticed for 55 days). When a remote provider has failed EVERY call for 15
minutes (and at least three calls), each enabled human admin gets one
`[EMBEDDINGS DOWN]` owner alert naming the remedy for the kind of failure
(out of credit, key rejected, other), with a reminder every 7 days while it
lasts. A restart during the outage does not alert again (the record is
`embedding_health.json` in the data dir; a record naming another provider
or model, or carrying an unusable time, reads as none), and the first
successful call ends the outage and re-arms the alert. The admins are read
from the accounts store, so the alert also goes out from the Docker worker.
Not tracked: local embedders, and a remote provider with no usable key (a
configuration state, which the search surfaces already name).

The admin watches (the CLIProxy login watch in `cliproxy/login_health.py`
and the service-token expiry sweep in `core/service_bootstrap.py`) send
owner alerts too, one per enabled human admin, through
`send_owner_alert_with_push`: the in-app row, that admin's default
profile (so an email destination there hears about a lapsed login, #514),
and the device push those watches always sent when `FCM_ENABLED` is
on. That push is kept because `fcm` never auto-seeds a destination. It is
skipped only when the profile already pushed to ALL the admin's devices; a
profile push pinned to one device leaves the others unreached, so the
broadcast still goes. If the profile machinery itself fails, the in-app
row is still written. Their notes are tagged `[LOGIN LAPSED]`,
`[LOGIN FAILING]`, `[LOGIN RECOVERED]`, `[SERVICE TOKEN EXPIRING]` and
`[SERVICE TOKEN EXPIRED]`; dedupe is unchanged (one note per phase rise,
kept across restarts, nothing marked when there is no admin to tell).

The `in_app_notification_level` per-thread setting still gates whether
**autonomous task completions** create rows (`notify_only` = explicit
notify calls only; `all_autonomous` = every autonomous completion;
`off` = nothing). It also suppresses the audit row from a `notify` call
when set to `off`.

## Auto-seed (backward compatibility)

On the first list-destinations / list-profiles / notify call per user,
`ensure_seeded_destinations()` checks each channel type's `auto_seed()`
hook. For every type whose required env vars are populated and whose
default-named destination (`telegram-default`, `discord-default`, etc.)
does NOT already exist, a destination is created and added to the
`"default"` profile.

This means users with existing `.env.docker` webhook config experience
zero behavioural change after the upgrade: their first `notify` call
still reaches every platform that had its env vars set.

Auto-seed is idempotent; subsequent calls do nothing if all expected
destinations already exist.

Deleting a seeded default sticks. The repo records a tombstone per
(user, destination name) when a destination is deleted or renamed away,
and the auto-seed skips tombstoned names entirely: it neither re-creates
them nor lists them in a freshly created `"default"` profile, so a
`DELETE` on `telegram-default` stays deleted while the env token is still
set (before #263 the next listing resurrected it). Creating a destination
with that name again (or renaming another onto it) lifts the tombstone; a
later delete tombstones it again. Tombstones are per user, so another
account listing for the first time still gets its own defaults. The
`"default"` profile itself is still re-created when it is missing and at
least one seedable default is not tombstoned.

## REST API

All routes are user-scoped via `Act-As`; admins can target other users
via the `user_id` query parameter the same way as the activity and
notifications routes.

### Channel types

`GET /notifications/channel-types` -> `{channel_types: [{name, description, config_fields}]}`

### Destinations

```
GET    /notifications/destinations                  list
POST   /notifications/destinations                  create
GET    /notifications/destinations/{id}             get one
PATCH  /notifications/destinations/{id}             update
DELETE /notifications/destinations/{id}             delete (+ cascade-remove from profiles; a seeded default stays deleted, see Auto-seed)
POST   /notifications/destinations/{id}/test        send a test message (no audit-log row)
```

Body for create:
```json
{
  "name": "my-phone",
  "type": "telegram",
  "config": {"chat_id": "12345"},
  "secret_fields": {"bot_token": "123:abc"},
  "enabled": true
}
```

Body for update: same shape; secret-field values: a string sets/replaces,
`null` deletes, omitted keys leave the stored value as-is.

### Profiles

```
GET    /notifications/profiles                      list
POST   /notifications/profiles                      create
GET    /notifications/profiles/{id}                 get one
PATCH  /notifications/profiles/{id}                 update (rename or replace destination list)
DELETE /notifications/profiles/{id}                 delete
```

### Preferences

```
GET   /notifications/preferences                    -> {"default_profile": "default", "show_sender_label": true}
PATCH /notifications/preferences                    body: {"default_profile": "urgent", "show_sender_label": false}
```

### In-app feed (existing, with extended payload)

```
GET    /notifications                               list (up to 200 rows, includes audit-log fields)
POST   /notifications/{id}/read                     mark one read
POST   /notifications/read-all                      mark all read
DELETE /notifications/{id}                          delete one
DELETE /notifications                               clear all
```

`NotificationResponse` payload now includes:
```json
{
  "profile": "default",
  "attempted": ["my-phone", "work-email"],
  "delivered_to": ["my-phone"],
  "errors": {"work-email": "No authenticated Outlook account"}
}
```

## Where setup happens

Destinations, profiles and preferences are set up in two places only: the
desktop app (Settings, Notifications tab) and the REST routes above. No
slash command, agent tool or MCP tool manages them (the MCP server's
notification tools were removed when it was rebuilt to a small user-shaped
surface in 2026-12). When `notify` finds a profile with no destinations it
returns `[Logged]` with a hint naming those two places, so the agent can
tell the user where to go. If the thread's in-app level is also `off`, no
row was written either, and the result is `[Not delivered]` (it used to
read `[Logged]` for a message that existed nowhere).

Typical REST flow for "send my alerts to email":
`GET /notifications/channel-types` to see what's available ->
`POST /notifications/destinations` (`type="email_outlook"`, ...) ->
`POST /notifications/destinations/{id}/test` to confirm ->
`POST /notifications/profiles` (`name="urgent"`, `destination_names=[...]`) ->
`PATCH /notifications/preferences` (`default_profile="urgent"`).

## Implementation files

| Concern | Path |
|---------|------|
| Destinations + profiles repo | `nymeria/core/notification_destinations.py` |
| Channel type registry + dispatch | `nymeria/core/notification_channels.py` |
| Profile-based send entry point | `nymeria/core/notification_dispatch.py::send_via_profile` |
| In-app feed store (audit log) | `nymeria/core/notifications.py` |
| Notify tool | `nymeria/tools/notify.py` |
| @thread request routing keys | `nymeria/core/user_requests.py` |
| Thread labels, @ resolution | `nymeria/core/mention.py` |
| REST routes (destinations/profiles/prefs) | `nymeria/api/routers/notifications_config.py` |
| REST routes (in-app feed) | `nymeria/api/routers/activity.py` |
| Trigger "notify" action | `nymeria/core/trigger_manager.py::_fire_notify` |
| Desktop sidebar panel | `nymeria-desktop/src/lib/components/notifications/NotificationCenter.svelte` |
| Desktop settings panel | `nymeria-desktop/src/lib/components/notifications/NotificationsPanel.svelte` |
| Desktop store | `nymeria-desktop/src/lib/stores/notifications.svelte.ts` |

## Mobile parity (deferred)

The mobile app (`nymeria-mobile/`) still uses the v1 notification feed
component but does not yet have destinations/profiles settings UI. The
mobile follow-up will mirror the desktop changes in
`nymeria-mobile/src/lib/`. Until then, `scripts/check_cross_app_drift.py`
will flag the divergence; this is expected.
