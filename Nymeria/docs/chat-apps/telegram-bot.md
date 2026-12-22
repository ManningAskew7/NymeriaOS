# Telegram Bot

Nymeria's Telegram integration runs as a stateless gateway that translates Telegram bot commands and direct messages into Nymeria REST API calls. All state lives in the API container  -  the bot is a thin client with no local persistence (except a per-chat tool display toggle held in memory).

## Architecture

```
Docker: nymeria-telegram-bot (profile: telegram)
	  └─ NymeriaTelegramBot
	       ├─ NymeriaAPIClient (async httpx → Nymeria REST API)
	       ├─ python-telegram-bot v22+ (async polling)
	       ├─ 47 native bot commands + catch-all + plain message handler
	       └─ SSE listener (autonomous task stream → chat posts)
```

Like the Discord bot, the Telegram bot communicates exclusively via the REST API. Chat responses are streamed via SSE (`POST /chat`)  -  users see text appear progressively as the model generates it, with tool call boundaries shown as separate message bubbles.

### Thread & User ID Scheme

| Context | Thread ID | User ID |
|---------|-----------|---------|
| Any chat | `telegram_{chat_id}` | `telegram_{user_id}` |

By default, each Telegram group maps to one `telegram_{chat_id}` Nymeria
thread. A private chat runs a thread only once it is bound to one (see
[In Private Chats](#in-private-chats-dms)). Any chat can be bound to a thread
through the desktop wizard, `/bind`, `/switch`, or `/new`.

### Telegram vs Discord Differences

| Aspect | Discord | Telegram |
|--------|---------|----------|
| Message limit | 2000 chars | 4096 chars |
| Structured output | Rich embeds | HTML formatting |
| Commands | Slash with subgroups | Flat `/command_name` |
| Typing indicator | `trigger_typing()` (10s) | `send_chat_action` (5s, repeat) |
| First response | `defer()` → `followup.send()` | Send immediately → edit |
| File sending | `discord.File` | `send_document(BytesIO)` |
| Tool boundaries | Separators in single message | Separate chat bubbles |
| Interactive buttons | No | Inline keyboards (stop button) |
| Group handling | @mention or "all" mode | Commands + replies only |

## Setup

### 1. Create a Telegram Bot

1. Open Telegram and message [@BotFather](https://t.me/BotFather)
2. Send `/newbot` and follow the prompts to create a bot
3. Copy the bot token (looks like `123456789:ABCdefGHI...`)
4. Optionally set a description and profile picture via BotFather

### 2. Configure Environment

Add to `.env.docker`:

```bash
TELEGRAM_BOT_TOKEN=your-bot-token
TELEGRAM_DEFAULT_CHAT_ID=       # Optional: default chat for notifications
```

### 3. Start the Bot

```bash
# Start with other containers
docker compose --profile telegram --env-file .env.docker up -d --build

# Restart after code changes (bind-mounted, no rebuild needed)
docker compose --env-file .env.docker restart telegram-bot

# Logs
docker logs nymeria-telegram-bot --tail 50
```

On the single-container stack (`docker-compose.single.yml`, or
`docker-compose.single.published.yml` on a clone-free install), the same
profile runs the bot from the app's own image. `--env-file` is required: the
bot receives only its own variables, interpolated from `.env.docker`, never the
whole file. After changing the token, run the same `up -d` again (a restart
does not re-read it). A clone-free install uses
`docker-compose.single.published.yml` in the same command, run from the
directory `nymeria init` named. A source-checkout image built before the
single image carried bot libraries needs `--build` once (the bot otherwise
exits "support is not installed"); `nymeria init` prints the flag when it
detects that.

```bash
docker compose -f docker-compose.single.yml --env-file .env.docker --profile telegram up -d
docker logs nymeria-single-telegram-bot --tail 50
```

Without Docker (a native install: `nymeria slim`, the background service, or a
source checkout), put the token in the install's config file (`config.env`,
or `.env` in a checkout) and run the bot in its own terminal next to the
backend:

```bash
nymeria telegram-bot                 # or: python3 run.py telegram-bot
```

It finds the backend itself (`NYMERIA_API_URL`, else
`http://localhost:<API_PORT>` from the same config; `--api-url` overrides) and
uses the service token the backend mints into its data dir. A pip install
without the bot's SDK says which extra to install (`nymeriaos[telegram]`).

### 4. Find Your Chat ID

Send a message to the bot, then check the logs:

```bash
docker logs nymeria-telegram-bot --tail 10
# Look for: "telegram_{chat_id}" in the thread ID
```

Or use the `/thread` command  -  it shows the full thread ID including the chat ID.

## Commands Reference

### Chat

| Command | Description |
|---------|-------------|
| `/ask <message>` | Send a message to Nymeria |
| `/stop` | Abort the current running operation |
| `/clear` | Clear conversation history (preserves notepad and tool config) |
| `/compact` | Compress conversation context to reclaim token space |
| `/continue` | Pick up a turn that stopped at its iteration limit, from where it stopped (served by the passthrough as a chat turn; was `/resume` until December 2026) |
| `/thread` | Show thread ID, context usage, token count, compaction count |
| `/history [limit]` | This chat's most recent messages, one line each (relays `/thread history`; menu name `/thread_history`) |
| `/context` | Detailed context breakdown: model, tokens, tools, thread overrides |
| `/tasks [status]` | Retired spelling of `/todo_list`, still registered and still working |
| `/export [format]` | Export conversation history as a file. Format: markdown (default), json, txt |
| `/restart [bot\|api]` | Restart the Telegram bot (default) or API server. Bot restarts stop polling and close Nymeria-side resources before the container exits. |
| `/showtools` | Toggle whether tool calls are shown as separate messages |
| `/help` | List all available commands |
| `/start` | Telegram's default entry point  -  shows welcome message |
| `/threads [query]` | List desktop/user-owned threads this Telegram chat can switch to |
| `/switch <title\|number\|id>` | Move this Telegram chat to another existing thread. Title matching is case-insensitive; use `/threads` first to get numbered choices for duplicate titles. |
| `/new [title]` | Create a fresh desktop-style thread and switch this Telegram chat to it. If no title is given, the first chat message can still auto-title the thread. |

You can also send plain text in DMs without any command prefix.

Most global command families are thin adapters over the backend command
registry. Telegram's flat commands (`/tools_core`, `/memory_save`,
`/todo_add`, `/notepad_write`, `/settings`, etc.) are translated to
canonical backend paths such as `/tools list core`, `/memory save`,
`/todos add`, `/notepad write`, `/settings`, and executed through
`POST /commands/execute`. Telegram-only
commands such as `/bind`, `/switch`, `/new`, `/showtools`, and chat-control
commands remain local to the bot.

### Renamed on 2026-08-03 (backlog #131), and still typeable

The command vocabulary migration renamed a number of backend commands. Unlike
Discord, **nothing you already type stops working on Telegram**: every retired
spelling stays registered as a whole-path alias, so `/config_show`,
`/memory_forget`, `/thread_info`, `/artifacts_recent`, `/hook_log`,
`/mcp_remove`, `/skills_inspect`, `/tasks`, `/branch` and friends all still
resolve. What changed here is which name the bot itself SPEAKS and which name
the "/" menu advertises:

| Retired backend path | Canonical now | Telegram menu name |
|----------------------|---------------|--------------------|
| `config show` | `settings` | `/settings` |
| `config get` / `config set` | `settings get` / `settings set` | `/settings_get`, `/settings_set` |
| `models` | `model list` | `/models` (unchanged) |
| `tasks` | `todos list` | `/todo_list` |
| `tools core\|optional\|enabled\|category` | `tools list [filter]` | `/tools_list` |
| `memory forget` | `memory delete` | `/memory_forget` (unchanged) |
| `account current` | `account show` | `/account_current` (unchanged) |
| `artifacts recent` | `artifacts list` | `/artifacts_recent` (unchanged) |
| `hook log` | `hooks history` | `/hook_log` (unchanged) |
| `mcp remove` | `mcp delete` | `/mcp_remove` (unchanged) |
| `thread info` / `thread new` | `thread show` / `thread create` | `/thread_info`, `/thread_new` (unchanged) |
| `skills inspect` | `skills show` | `/skills_show` |
| `skills off all` | `skills disable all` | `/skills_disable all` |

The "unchanged" rows are deliberate: the menu name is a command's first
single-token alias, and the migration kept the old alias first everywhere so no
menu entry was silently renamed. The three `/config_*` entries are the
exception, because their whole family folded into `settings`.

Disabling every active skill at once used to be its own command
(`/skills_off_all`). That flat name is gone; the replacement is
`/skills_disable all` (or `/skills off all`), which deactivates every skill
active on this chat's thread.

### Renamed in December 2026

| Before | Now | What still works |
|--------|-----|------------------|
| `/hook ...` | `/hooks ...` | Both names are registered here and run the same handler; the "/" menu shows `/hooks`. The flat spellings (`/hook_create`, `/hook_log`, ...) are unchanged. |
| `/resume` (pick up a turn that stopped at its iteration limit) | `/continue` | `/resume` now means "open another thread" on every surface (an alias of `thread switch`), and sent bare it adds a line pointing at `/continue`. To move this Telegram chat to another thread, use `/threads` and `/switch` (below). |

Every command WITHOUT a native handler is caught by a generic passthrough
(registered last, 2026-08-02) and forwarded verbatim to the backend command
service, so the full catalog works from Telegram: `/provider list`,
`/skills`, `/doctor`, `/thread list`, and every future registered command.
A typo answers with the backend's "Unknown command ... Did you mean ...?"
copy instead of Telegram's old silent drop, and commands that execute as
chat turns (`/skill`, `/quick`, ...) fall through into the normal chat
stream. In group chats the passthrough only claims commands explicitly
addressed to the bot (`/cmd@botname`) or sent as a reply to it, so other
bots' commands in a shared chat stay unanswered; DMs need no addressing.
Per-surface and admin gating apply (`surface="telegram"`); the two
secret-typing flows (`/provider setup`, `/provider cliproxy`) are refused
here with an explanation, since anything typed in chat persists in platform
history.

The Telegram command menu and `/help` output are generated from the merged
catalog of backend global commands plus Telegram-local commands. Backend grouped
paths are displayed as Telegram-safe flat command names, for example
`/tools_core` and `/todo_add`, without duplicating their canonical backend rows.
Telegram caps the menu at 100 entries, so the menu can omit some commands;
they still execute via the passthrough.

During streamed replies, Telegram surfaces compaction events instead of hiding them: `compacting` sends a short italic status, `compacted` sends a compact "Context compacted" HTML notice with a summary preview, and resumed assistant output continues in normal response bubbles after the notice.

### Model & Thinking

| Command | Description |
|---------|-------------|
| `/model [name] [scope]` | Show or change the LLM model. Scope: global (default) or thread. The bare form names an active fallback hold; a thread switch ends it |
| `/models [provider] [--all]` | List the models this chat can run, or the ones a named provider offers; the first 25, or all of them (relays `/model list`; `/model available <provider>` is the same) |
| `/model_show` | The model readout alone: server default, this chat's override, an active fallback hold |
| `/provider switch <provider> [model] [scope]` | Switch provider: model, address and key together, for the server default and this chat. Add `thread` for this chat only. Changes nothing unless the new route answers a test first. `/provider switch cliproxy` goes back to the subscription proxy |
| `/provider set <provider> <key>` | Store a provider's API key. Admin only; the bot deletes your message |
| `/provider test [provider]` | Ask this chat's provider, or another one, for a one-word answer |
| `/think [mode]` | Set thinking mode: off, on, low, medium, high. Admin only on Telegram |
| `/status` | System dashboard: model, context, tools, tasks, and the backend's running code and uptime |

Reasoning is not shown in chat. A progress update is: when a thread runs in thinking display mode `updates` (`/think display updates`, typed as a message), the notes the model writes between tool calls arrive in the reply as text opening with _Update (summary):_, because that text is the API's summary rather than the model's wording. In the default mode a short note arrives as ordinary text.

### TODOs

| Command | Description |
|---------|-------------|
| `/todo_list [status] [--thread current\|<id>]` | List TODOs. Filter: active (default), pending, in_progress, done, all |
| `/todo_add <task> \| <schedule> \| <repeat> \| <notes>` | Create a TODO. Schedule: any relative duration such as "45s", "17m", "2h", "1w", an absolute/ISO datetime, or `none` for a plain checklist item. Repeat: any recurrence interval (daily, 90m, weekly, ...). The pipe form and the flag form (`--schedule 2h --repeat daily --notes ...`) both work (#143). |
| `/todo_edit <id> [new task] [--status ...] [--notes ...] [--schedule ...\|--clear-schedule] [--repeat ...\|--clear-repeat] [--thread ...]` | Edit any field of a TODO (unique id prefix works) |
| `/todo_schedule <id> <when\|clear>` | Set or clear a TODO's fire time |
| `/todo_repeat <id> <interval\|clear>` | Set or clear a TODO's recurrence |
| `/todo_complete <id>` | Mark a TODO as done (unique id prefix works) |
| `/todo_delete <id>` | Delete a TODO permanently (unique id prefix works) |

### Settings and environment

All five are admin-only on Telegram. The bot is deliberately stricter than the
backend for global controls (the backend lets any linked user READ a setting):
the pre-gate in `TELEGRAM_COMMAND_ACCESS` runs before the handler and covers
exactly the names below, plus `/think` and `/restart`. Typing an old alias such
as `/config_show` instead reaches the backend through the catch-all, where the
backend's own gate applies.

| Command | Description |
|---------|-------------|
| `/settings` | Show all server settings (was `/config_show`) |
| `/settings_get <key>` | Get a specific setting value (was `/config_get`) |
| `/settings_set <key> <value>` | Update a setting. Auto-parses booleans, numbers, none (was `/config_set`) |
| `/settings_reload` | Re-read the config files and apply what changed, without restarting |
| `/settings_clear <key>` | Docker shapes: remove a setting saved in the app so the value set elsewhere (`.env.docker`) applies again. Admin only |
| `/env_show` | List environment variables by category, secrets masked |
| `/env_set <key> <value>` | Write one environment variable |

Unmasked environment reads are not offered here: there is no `/env_get`
handler, because an unmasked secret typed back into a chat persists in
platform history.

### Scheduler

Served by the passthrough (no native handler), admin-only.

| Command | Description |
|---------|-------------|
| `/scheduler_status` | Which process runs the scheduler (the Docker worker, the slim service, or a fat CLI), the missed-work policy, and any missed work it is holding |
| `/scheduler_release` | Run the missed work the `ask` policy is holding. The process that runs the scheduler releases at once, or picks the request up on its next poll when another process (the Docker API) took it |

### Claude Code (break-glass)

Served by the passthrough (no native handler), admin-only.

| Command | Description |
|---------|-------------|
| `/code [--new] [--mode <mode>] [--dir <path>] [prompt]` | Prompt Claude Code on the host directly, with no model in the loop, so you can repair Nymeria from this chat even while agent turns are failing. Resumes this chat's last Claude Code session by default (`--new` starts fresh), so `/code <reply>` answers a question or a plan Claude Code stopped on. Mode defaults to `bypass`. A quick run answers inline; a longer one acknowledges with a job id and the result arrives here when it finishes (gated by this chat's autonomous delivery mode like any autonomous completion). `/stop` cancels a running job. Bare `/code` shows the run and session state. See `docs/agent-systems/claude-code-bridge.md`. |

### Aliases

| Command | Description |
|---------|-------------|
| `/aliases` | List your personal command aliases with author and health flags |
| `/alias_create <name> <command...>` | Create an alias that expands to a full command, values included (e.g. `/alias_create gpt5 model openai/gpt-5.5`) |
| `/alias_delete <name>` | Delete one of your aliases |
| `/browser_login <url>` | Open a login window in Nymeria Desktop where you sign the agent's browser into a site by hand (up to 10 minutes; served by the passthrough). What you type there never reaches the agent. Needs the desktop app open somewhere to drive the login. |

Aliases are per-user and expand server-side at dispatch, so a spelling
created anywhere works here through the passthrough: type `/gpt5` and the
backend runs `/model openai/gpt-5.5`. An alias always loses to a real
command spelling, and the agent may author aliases for you (the listing
names the author of each).

### Credential requests

When the assistant needs a credential it opens a request and names its code.
These commands finish it. They are served by the passthrough and never reach
the model: the value goes straight to the credential vault.

| Command | Description |
|---------|-------------|
| `/auth` | List the credential requests waiting on you |
| `/auth show <code>` | Show one request with a fresh setup link or sign-in step |
| `/auth set <code> <value>` | Supply the value (several fields: `name=value name2=value2`) |
| `/auth test <code> <value>` | Check a value against the provider without saving it |
| `/auth deny <code>` | Decline the request |

`set`, `test` and `show` only work in a private chat with the bot; in a group
they are refused and a typed value is reported as exposed. That holds for a
bare `/auth ...` in a group as well (the menu spellings `/auth_set`,
`/auth_test` and so on included): it is the one command the bot answers
there without being addressed (`/auth@BotName`) or replied to, because the
room has already seen what followed it. (A group message Telegram never
delivers to the bot, as with privacy mode on and another bot's command,
cannot be answered or deleted.) A value sent
through Telegram passes through Telegram: where the instance has a public URL
the setup link is the more private route (see
`docs/agent-systems/credentials.md`).

The request itself arrives as a message of its own, once: in a private chat
with its setup link, command or sign-in step; in a group without them, asking
you to message the bot privately and send `/auth`. It is delivered whatever
the thread's autonomous delivery mode, and so are the confirmation when it is
connected and the notice when a link or code runs out. After a command that
carried a value the bot deletes your message from a private chat; in a group
it can do that only as an admin, and otherwise asks you to delete it. The
same goes for such a command sent as free text (after `/ask` or `/quick`, or
as a media caption): it is refused without reaching the assistant, and your
message is deleted where the bot may.

### Tools

| Command | Description |
|---------|-------------|
| `/tools_list [filter]` | List tools: `enabled` (default), `optional`, `core`, a category, or an integration group/service key (`crm_sales`, `github`); `--all` prints every name for `optional` or `integrations` |
| `/tools_core` | List core tools (enabled by default) |
| `/tools_optional` | Index of optional tools: categories with counts, per-chat active counts and example names; `integrations` expands into groups and their service keys |
| `/tools_enabled` | Show all tools active in this chat |
| `/tools_category <name>` | List tools in a category, integration group, or service with enabled/disabled status |
| `/tools_search <query>` | Ranked tool search with enable hints (bot-local rendering) |
| `/tools_enable <name>` | Enable a tool, an entire category, or an integration group/service for this chat |
| `/tools_disable <name>` | Disable a tool, an entire category, or an integration group/service for this chat |
| `/tools_defaults` | The tools every thread of your account has by default |
| `/tools_defaults_add <names>`, `/tools_defaults_remove <names>` | Change that list by one or more tools, categories, or integration groups/services |
| `/tools_defaults_set <names>`, `/tools_defaults_reset` | Replace the list, or bring back the one a new account starts with. Both act at once here |
| `/tools_test <tool-id> [key=value ...]` | Run a custom tool once, for real, and show what it returns. Admin only |

The four filter spellings folded into `tools list [filter]` in the backend, but
they stay registered here and each relays its filter VALUE (`/tools list core`).
Since backlog #133 the backend can do the same on its own: `tools core` and
`tools optional` are INJECTED aliases whose expansion carries the filter
token, so a spaced `/tools core` reaching the backend directly renders the
core view again on every surface. These flat relays are equivalent and
unaffected.

### Memory

| Command | Description |
|---------|-------------|
| `/memory_list` | List all saved memories |
| `/memory_save <key> <value>` | Save a persistent memory |
| `/memory_forget <key>` | Remove a saved memory (relays the canonical `/memory delete`) |
| `/memory_search <query>` | Search memories by keyword |

### Automation

Both are single-token passthroughs: the subcommand and its flags ride as
arguments and the backend's longest-prefix path match routes them, so the whole
flag grammar is authorable from a Telegram DM.

| Command | Description |
|---------|-------------|
| `/hooks [list\|create\|show\|edit\|enable\|disable\|delete\|test\|history ...]` | Author and manage lifecycle hooks. `/hooks history` was `/hook log`. The family was `/hook` until December 2026; `/hook` is still registered and runs the same thing, so `/hook create ...` keeps working |
| `/fallback [status\|revert\|approvals\|approve\|deny ...]` | LLM fallback chain, consent prompts, and active swaps |

### Notepad

| Command | Description |
|---------|-------------|
| `/notepad_read` | Read this chat's notepad |
| `/notepad_write <content>` | Append to notepad. Use `replace:<content>` to overwrite |
| `/notepad_clear` | Clear this chat's notepad |

### Per-thread chat binding

| Command | Description |
|---------|-------------|
| `/bind <code>` | Attach this Telegram chat to the desktop thread that issued the code. Codes are minted by the desktop "Connect Telegram" wizard (Thread Settings → Chat App → Connect Telegram). Single-use, 10-min TTL. |
| `/threads [query]` | List existing switchable threads. Results are numbered for `/switch 1`, `/switch 2`, etc. Other platform threads (another chat's `telegram_<chat_id>`, a Discord channel's) are excluded. In a private chat with the shared bot, the chat's own `telegram_<chat_id>` thread is listed first when it exists, marked as the chat's own. |
| `/switch <title\|number\|id>` | Move this chat's binding to another owned thread by exact title, unique title substring, numbered `/threads` result, or thread ID. Ambiguous title matches return a numbered picker. |
| `/new [title]` | Create a fresh UUID thread owned by the Telegram user's Nymeria account, bind this chat to it, and optionally set the title. |
| `/unbind` | Remove this chat's thread binding. A group goes back to its own `telegram_<chat_id>` thread; a private chat becomes a router chat, whose plain messages run no thread (see [In Private Chats](#in-private-chats-dms)). |
| `/start link_<code>` | Auto-handled when you tap a `t.me/<bot>?start=link_<code>` deep link from the desktop wizard's first step. Self-service alternative to `python3 run.py users link-platform`. |
| `/start bind_<code>` | Auto-handled when you tap a `t.me/<bot>?start=bind_<code>` deep link. Equivalent to `/bind <code>` in the chat the deep link opens. |

The desktop and mobile **Chat App** tabs (Thread Settings → Chat App) are the
canonical entry point for non-admin users. The flow is fully self-service: the
wizard issues a self-link code if the user hasn't linked their Telegram
identity yet, then issues a per-thread bind code, then polls until the bot has
consumed both; if the user is already linked, it skips directly to the
bind-code polling path. The
bot caches the chat↔thread map in process and refreshes it from the API every
60 seconds, so bindings created from the wizard take effect within that window.
The bot-facing admin binding endpoints are rate-limited per admin/service user
and endpoint; a bad loop gets `429` plus `Retry-After`, while the normal
60-second binding refresh and ~15-second BYO supervisor poll cadence remain
well below the default guard.
The API also reports bound desktop-created threads as `platform: "telegram"` in
`GET /threads` and emits `thread_updated` on bind/unbind, so frontend sidebars
show or clear the Telegram icon without requiring a `telegram_<chat_id>` thread
ID.

The bot-side switch commands use the same binding table as the desktop wizard:
`/switch` moves the current Telegram chat's row to another existing owned
thread, and `/new` first claims a fresh UUID thread for the resolved Nymeria
user before moving the row. The current user is resolved from the Telegram
sender's linked platform identity, matching normal Telegram chat authorization.

Setting `TELEGRAM_BOT_USERNAME=<bot>` (no `@`) in `.env.docker` lets the wizard
produce one-tap `t.me/<bot>?start=...` deep links. With it unset, the wizard
shows the raw `/bind` and `/start` commands the user types manually.

## BYO bots  -  "Use my own bot" wizard

In addition to the shared bot, users can register their own Telegram bot from
a BotFather token. The Chat App tab has a second button, **Use my own bot**,
that walks through:

1. **Token paste**  -  the user pastes a token from `@BotFather`. The API
   validates it via Telegram's `getMe`, encrypts it with `NYMERIA_SECRETS_KEY`
   (Fernet symmetric encryption  -  see `nymeria/core/secrets.py`), and stores
   the ciphertext on `user_telegram_bots`.
2. **Starting**  -  the supervisor inside the `nymeria-telegram-bot` container
   refreshes its registered-bot list every ~15s. On the next tick it builds
   a fresh `python-telegram-bot` `Application` for the new bot, wires it
   into the same handlers as the shared bot, and starts polling. The wizard
   polls `GET /me/telegram-bots/{id}` until `last_seen_at` becomes non-null,
   then advances.
3. **Bind code**  -  same as the shared-bot flow except the bot is the
   user's own. The bot's `/bind <code>` handler calls
   `POST /admin/chatapp/bindings/claim-via-bot`, which authorizes by
   matching the bind code's issuing Nymeria user against the bot's
   `owner_user_id`. No `platform_identities` lookup needed  -  the bot
   itself is the credential.
4. **Done.**

Removing a registered bot (`DELETE /me/telegram-bots/{id}`) cascade-deletes
its bindings; the supervisor stops the polling loop on its next refresh.

### Requirements
- `NYMERIA_SECRETS_KEY` must be set in `.env.docker`. Without it the
  `POST /me/telegram-bots` endpoint returns 503 with instructions on how
  to mint one.
- The supervisor uses one asyncio task and ~25-50 MB RAM per registered
  bot. On a small VPS this is fine for ~10 bots; if you ever scale higher,
  watch RAM via `docker stats nymeria-telegram-bot`.

### Bot routing
- **Inbound**: each bot's polling sees only chats it's a member of. The
  per-bot binding cache (filtered by `user_telegram_bot_id`) resolves
  `chat_id → thread_id`. An unbound private chat runs no thread on either
  kind of bot (see [In Private Chats](#in-private-chats-dms)). A private
  chat's id is the person's Telegram id, so it is the same on every bot, and
  one chat id holds one binding: a person bound through their own bot cannot
  also bind their chat with the shared one.
- **Outbound**: the shared bot's SSE listener is the single subscriber.
  Each event's `thread_id` is matched against every bot's
  `_reverse_bindings`; the matching bot's `_handle_sse_event` handles
  delivery, so messages flow through the bot whose token owns the chat.

## Streaming Responses

Chat responses (`/ask` and plain text DMs) are streamed via SSE. Users see text appear progressively as the model generates it, with edits every ~1.5 seconds.

Regular chat delivery splits every finalized response segment before sending it
to Telegram. This covers both normal token-by-token streaming and providers
that emit a whole final answer in one large SSE `response` event; no single
Telegram message should exceed the platform's 4096-character text limit.

**Tool call display modes:**

- **Hidden (default):** Pre-tool text and post-tool text are sent as separate message bubbles. Telegram's chat bubble layout provides natural visual separation  -  no separators needed. Toggle with `/showtools`.
- **Shown:** Tool calls and results appear as separate messages between text segments, formatted with tool name, arguments, and result in HTML.

A **Stop** button (inline keyboard) appears on the first message during streaming. Press it to abort the current operation.
Stop buttons are backed by short-lived opaque tokens and can only be used from
the same Telegram chat by the linked Nymeria user who started that stream.

Buttons and commands work while a turn is streaming: the bot handles every
Telegram update as its own task (since 2026-10-26), so the Stop button,
`/stop`, `/fallback`, `/hooks` and any backend-answered command are processed
mid-turn, and a model-swap consent prompt parked on your own turn can be
answered before its window expires. Messages in one chat still run one turn
at a time, in the order sent: a message sent during a turn gets a 👀
reaction and waits for the turn to finish; other chats on the same bot are
not held up.

If streaming fails, the bot falls back to the sync `POST /chat/sync` endpoint automatically.

## Message Handling

### In Private Chats (DMs)

A private chat is one of two things, decided by whether a thread is bound to
it (`/bind`, `/new`, `/switch`, or the desktop wizard):

- **Bound**: the chat IS that thread. The bot responds to every message, no
  command prefix needed; just type naturally.
- **Unbound (a router)**: the chat runs no thread of its own. Every message
  must lead with a thread mention and goes to that thread; a message without
  one is answered with a notice saying so, and nothing runs. Slash commands,
  button presses and reactions are unaffected. Attachment-only messages, photo
  captions and voice transcripts all count as the message text, so an
  unaddressed photo gets the same notice. Text with a slash command on any
  line (a photo captioned `/auth set <key>`) skips the notice and goes to the
  backend, so a command that carries a secret is refused there and the
  message deleted rather than left standing in the chat. The bot judges
  "unbound" from its binding cache, so until that cache has loaded once (at
  startup; retried every minute if the API was unreachable) a private chat
  runs its own `telegram_<chat_id>` thread as it always did.

  Before 2026-12-01 an unbound private chat ran its own `telegram_<chat_id>`
  thread. A chat that relied on that answers "This chat isn't bound to a
  thread" after the upgrade, with its conversation intact: send `/threads`,
  then `/switch 1` (the chat's own thread is first), and it continues where it
  left off.

A thread mention is `@` plus the thread's title, callable name or id prefix,
as the first token of the message:

```text
@Research summarize the latest notes
@"Thread With Spaces" draft the reply
@abc1234 continue this task
```

The backend resolves the prefix against the linked user's visible threads and
runs the turn on the target thread, which owns the saved history for it. The
chat shows one acknowledgement, `Sent to <thread>.`, and nothing else of
that turn's output: the target thread answers through its `notify` tool, and
the answer arrives as a notification (see below). The chat is free as soon as
the acknowledgement is posted (the next message does not wait for the target
turn), while the bot keeps listening to that turn in the background for the
prompts only its sender can answer (a credential request, a hook's approval
of a tool call, a model-fallback consent) and posts those to the chat; this
listening is best effort (a dropped connection ends it, the prompts stay
answerable through `/auth`, `/hooks` and `/fallback`) and stops with the bot.
In a router chat a mention that resolves to nothing is refused by the backend
(`mention_required`) instead of running on the chat's own thread; an
ambiguous one lists the candidates as `Label (id)`. Bound chats also accept
the prefix as a one-off route to another thread.

**Replying to a thread's notification.** A notification a thread sent carries
its label as a bold first line (`Research`, or `Research (id)` when the label
alone would be ambiguous). Swipe-reply to it, or to the `Sent to <thread>.`
acknowledgement, and the reply is addressed to that thread (`@<thread id>
<your text>`) before the normal flow, in any chat; a reply that already
starts with `@` is left as typed. The bot remembers which of its messages
were notifications and acknowledgements only in memory; after a restart, and
only in a router chat, it reads the thread from the replied message's first
line instead: `Label (id)` gives `@<id>` when the parenthesised part is
shaped like a thread id (eight or more hex characters, or containing `-` or
`_`), otherwise the whole line is the label and gives `@"Label"` (`Budget
(2026)` is a title, not a label plus id); `Sent to <thread>.` is read the
same way; a `[Label]` line from a direct-HTTP notification loses its
brackets first. In a bound chat a reply to an ordinary bot message is never
rewritten.

### In Groups

Telegram's **privacy mode** (enabled by default for bots) means the bot only receives:
- Messages that are bot commands (`/command`)
- Replies to the bot's own messages

This is handled automatically by Telegram  -  no configuration needed. To respond to replies, simply reply to any of Nymeria's messages.

### Message Splitting

Telegram has a 4096-character message limit. The bot uses the shared trigger message splitter (`nymeria/triggers/message_splitter.py`) to split long responses intelligently:

1. Preserves code block boundaries (never splits inside ``` ``` ```)
2. Prefers paragraph breaks (`\n\n`)
3. Falls back to line breaks (`\n`), then sentence boundaries (`. `)
4. Hard-splits at 4096 chars only as last resort

### Attachments (images & documents)

The bot accepts photos and document uploads alongside (or instead of) text. Files are downloaded, base64-encoded, and forwarded to the API as the same `attachments` payload the desktop frontend uses, so the same multimodal models work.

- **Images:** `image/jpeg`, `image/png`, `image/gif`, `image/webp`  -  10 MB max.
- **Documents:** PDF, Word (`.docx`), Excel (`.xlsx`), `text/plain`, `text/markdown`, `text/csv`  -  20 MB max. The legacy `.doc` and `.xls` formats are refused (nothing can extract them); a Word or Excel file is saved to the thread's attachment sandbox with a text extraction beside it (Excel: each worksheet's cell VALUES, up to 500,000 cells; formulas stay in the workbook itself).
- **Limit:** 4 files per message; extras are dropped with a warning. An album (below) may carry Telegram's full 10 items, up to about 21 MB in total.

**Albums are one message.** Several photos or files sent together reach a bot as one update per item, tied together only by a shared `media_group_id`, with the caption on one of them. The bot collects the parts and runs them as a single turn: the caption (or captions, joined) is the prompt and every item rides along as an attachment, in the order they were arranged. To collect them it waits until no new part has arrived for 1 second, and at most 5 seconds from the first part, so an album starts about a second later than a single photo would. A part that turns up after that wait is answered as its own message. All of an album's files travel in one API request, so together they must fit under the API's 32 MB `/chat` body cap: files are kept in order while they fit (about 21 MB of files, which base64 turns into 28 MB), the rest are skipped without being downloaded, and the chat gets one notice saying how many. In a group, an album is handled when it replies to the bot, the same as any message.

Telegram converts photos to JPEG and serves them in multiple resolutions; the bot uses the highest. To preserve original encoding (PNG, etc.), send the image as a *file* / *document* instead of a photo.

The message text comes from `text` if present, otherwise the photo/document `caption`. If neither is set, a short `[attachment]` placeholder is substituted so the API's non-empty-message requirement is satisfied.

Unsupported MIME types and oversized files are rejected with a short reply in the chat  -  the rest of the message still goes through.

Because Telegram is text-only and can't surface the desktop's "model may not support these attachments" override modal, the bot auto-sets `force_unsupported_attachments=true` whenever attachments are present. If the underlying model can't actually process the file the LLM will say so itself, but the upfront capability check is bypassed (useful with CLIProxy, where multimodal capabilities aren't advertised the way OpenRouter advertises them).

### File Delivery (outbound attachments)

When Nymeria writes a file with `file_write(..., attach=True)`, the bot automatically downloads and sends it in the Telegram chat. This lets the agent deliver reports, CSVs, images, and other artifacts directly to the user's phone.

**How it works:**
1. `file_write(..., attach=True)` only marks files inside `NYMERIA_WORKSPACE_DIR` (default `/workspace`) as deliverable.
2. The API emits a `workspace_artifact` SSE event with the file path, filename, and MIME type. For mixed-version compatibility, the raw tool result still carries an `[attach:/workspace/file.csv]` tag.
3. The bot downloads the file from `GET /workspace/download?path=...` on the API.
4. Images (`image/*` under 10 MB) are sent as inline photos; everything else as downloadable documents.

**Limits:** Files over 50 MB (Telegram bot limit) and paths outside `/workspace/` are refused by the API's download endpoint; the bot announces the refusal in the chat (below) rather than skipping silently.

**Failures are announced.** If a delivery fails, the bot logs it and posts a one-line plain-text notice in the chat naming the file: `(Attachment failed to send: <name>. Ask me to resend it.)` for a Telegram-side failure (timeout, rate limit), or `(Attachment could not be sent: <name>.)` when the API refused the download (oversized, outside the workspace), where a resend would fail identically. The agent's reply typically says "attached above" regardless of the outcome, so without the notice the user would be the only one who never learns the file did not arrive. There is no automatic retry; for the Telegram-side case, asking the agent to resend (`file_read(path, attach_only=True)`) is the recovery.

### Voice messages (voice-in, voice-out)

Voice notes and audio files are transcribed through the backend's STT
(`POST /voice/stt`) and fed into the normal chat pipeline as the message text
(prepended with the caption when both exist), so thread history reads
naturally. The agent is told via a trigger note that the message was spoken
and that its reply will be spoken too.

After the streamed text reply finishes, the bot synthesizes the response
(`POST /voice/tts` with `voice_note: true`, markdown flattened, capped at
4000 chars) and sends it with `send_voice`; Ogg/Opus and MP3 render as round
voice bubbles. If the recipient blocks voice messages or the container is not
voice-compatible, it falls back to `send_audio`. Voice replies are
best-effort: a missing TTS provider (HTTP 503) or any send failure never
degrades the already-delivered text reply.

Requirements and limits: `STT_PROVIDER` must be configured on the backend (the
bot replies with a setup hint when it is not); `TTS_PROVIDER` is optional and
only gates the spoken reply. Audio over 20 MB (the Bot API download cap) is
rejected before download. Other platform bots do not handle voice yet.

### HTML Formatting

All bot output uses Telegram's HTML parse mode. The bot converts markdown from the AI model to Telegram HTML:

- `**bold**` → `<b>bold</b>`
- `` `code` `` → `<code>code</code>`
- ` ```code blocks``` ` → `<pre>code</pre>`
- `> blockquote` → `<blockquote>text</blockquote>`

If HTML parsing fails (malformed tags in AI output), the bot falls back to plain text automatically.

## Autonomous Task Delivery

The bot maintains a background SSE connection to `GET /autonomous/stream`; a stream that goes silent for 60 seconds (the API sends a keepalive every 10) is treated as dead and reopened. When a watchdog or scheduled TODO fires on a Telegram thread, the bot streams the events into the chat the same way it streams a regular conversation:

- Delivery is attach-preferred: on `task_started` the bot opens the per-thread turn stream (`GET /threads/{thread_id}/turn/stream`) and renders the turn from that canonical buffer, ignoring the firehose transcript copies while attached. Turns that are not attachable (for example non-buffered headless workflow runs) fall back to rendering the firehose events exactly as before.
- Fanout-mirrored events (`fanout: true`, a queued prompt's re-publication of a busy holder turn) are dropped wholesale so one turn is never delivered twice.
- Per-thread state is kept in memory keyed by the Nymeria thread ID, so concurrent autonomous runs in different chats don't interleave.
- `response` chunks accumulate in a buffer and flush as a new message bubble at every `tool_call` boundary.
- `tool_call` / `tool_result` markers are shown only when the chat has `/showtools` enabled.
- `tool_reload` events are produced by the backend same-turn tool reload loop; Telegram just flushes buffered text and posts a compact Tool Binding line before resumed tool calls/results.
- Compaction, attached-context, and iteration-limit events are surfaced as compact status messages.
- A small `Tool calls: N` italic footer is appended to the final bubble when tools were used.
- No wrapper header  -  bubbles look identical to a regular reply, with the chat itself providing the autonomous-vs-user provenance.
- `task_completed.content` is used only as a fallback when no live `response` chunks were received, so long streamed responses are not duplicated at completion.
- On `task_completed` with `error: true`, a single short `Autonomous task error: ...` line is posted instead.
- Explicit `notify` tool calls arrive as `notification` SSE events and are posted to the bound Telegram chat unless Telegram autonomous delivery is `off`. An event carrying `sender_label` is posted with that label as a bold first line on every chunk (the chunking keeps the whole bubble under Telegram's limit), and each posted chunk is remembered against the event's `sender_thread_id` so a swipe-reply to it routes back to that thread (see "In Private Chats"). Without a label the bubble is exactly what it was before.

TODOs created via `/todo_add` in a Telegram chat have their results delivered back to that chat automatically.

### Delivery honesty and failure accounting

Send failures are counted, not just warned about (backlog #247). The
completion log line says what actually happened: delivered, partially
delivered (some bubbles failed), or FAILED (nothing reached the chat), with
the first error. "Chat not found" and blocked-bot errors carry actionable
copy: the recipient has never started the bot (or blocked it), and Telegram
refuses bot-initiated first contact, so retrying cannot help until they act.

For TODO-driven turns the bot also reports the outcome to
`POST /todos/{todo_id}/delivery-report` (see `api.md`): consecutive
undelivered runs alert the owner and eventually auto-pause the schedule,
exactly like the execution-failure policy, so a scheduled message can no
longer fail silently forever. Turns that errored backend-side are excluded
(they already feed the execution-failure accounting).

### Dropped-stream recovery (interactive)

A mid-turn connection drop on the interactive chat stream no longer
re-sends the prompt (which ran the turn a second time). The shared recovery
consumer (`triggers/sse_consumer.py::consume_chat_stream_with_recovery`)
re-attaches to `GET /threads/{thread_id}/turn/stream` from the last seen
`seq` and delivers the tail exactly once; if the turn is genuinely gone it
posts an honest "lost connection" notice instead. The legacy sync fallback
now runs only when the request was never answered (no stream event
arrived): once one has, the server holds the prompt, as a running turn or
queued behind a busy one, and a drop never sends it again (a drop during
the queue wait used to, and the prompt ran twice, #663). The fallback also
skips self-invoke (reaction) turns entirely: those carry no wire turn
identity, so re-sending would run the reaction twice; the bot logs and
stops instead.

Per-thread delivery is controlled from Thread Settings:

| Mode | Behavior |
|------|----------|
| `full` | Stream autonomous output into Telegram. Default. |
| `notify_only` | Suppress normal autonomous output; send only explicit `notify` events and task errors. |
| `off` | Suppress autonomous Telegram delivery for the thread. |

## Model-Swap Consent (LLM Fallback)

Telegram is a park-capable platform for the LLM fallback-consent layer:
because the bot streams turns over SSE (with keepalives), a Telegram-origin
turn in `ask` mode parks exactly like a GUI turn instead of auto-swapping.

- A `fallback_prompt` event posts a consent prompt with inline buttons:
  **Swap** labeled with the prompt's default hold (e.g. **Swap (2h)**; a 0
  default renders plain **Swap** and applies to this turn only), **Swap
  until reverted** (when permanent holds are allowed), and **Don't swap**.
  The message body is the
  shared text prompt, so `/fallback approve <id> [minutes|permanent]` and
  `/fallback deny <id>` always work even if the buttons fail. No answer by
  the deadline auto-swaps (a fallback is a resilience action).
- Buttons carry opaque tokens (Telegram callback data is client-visible and
  capped at 64 bytes); the backend authorizes the clicker (owner-or-admin),
  so a 404 answer means "not yours to resolve" and a 409 means "no longer
  pending".
- `fallback_prompt_resolved` is the single edit path for the prompt message
  from every resolve surface (buttons, commands, REST, desktop, timeout,
  abort). When the thread ends up ON the fallback (approved or timeout),
  the edited message keeps an inline **Revert** button that clears the hold
  via the standard thread-config PATCH as the clicker.
- Applied swaps (`provider_fallback`, any consent mode) post a short notice
  with the same Revert button; unlike the consent prompt, the notice
  respects the autonomous delivery-mode gate. The consent prompt pair
  bypasses `full`/`notify_only`/`off` (muting a thread must not silently
  cost the user their say).
- When the primary model answers again (`fallback_hold_reclaimed`, see
  `LLM_FALLBACK_RECLAIM_INTERVAL_SECONDS`), an ended hold posts a plain
  notice (on an autonomous turn it respects the delivery-mode gate like the
  swap notice); a hold the user chose (approved or permanent) stays and the
  one-time revert offer, with the same Revert button, arrives on the next
  message the user sends (never on an autonomous turn).
- `/fallback` (status, revert, approvals, approve, deny) is forwarded to the
  backend command service like `/hooks`.

## Emoji Reactions

Two-way emoji reactions, opt-in via `TELEGRAM_REACTION_TRIGGER_ENABLED=true`
(default off). Reaction updates already arrive on the bot's `Update.ALL_TYPES`
subscription; the toggle only gates handling, so flipping it needs just a bot
restart.

### Inbound: reactions fire the agent

In **private chats only**, when a user adds an emoji reaction to a message in
the chat (`MessageReactionHandler`), the bot fires an agent turn in the chat's
mapped thread with a synthetic prompt:

```
[Reaction] Alice reacted with 👍 to one of your recent messages in this chat.
```

The private-chat scope is a platform constraint turned into a guard: Telegram
reaction updates carry the chat, message id, reactor, and old/new reaction
lists, but NOT the reacted message's author, and bots cannot fetch messages by
id. In a DM with the bot, a human's reaction is overwhelmingly about a bot
message, so the own-message gate Discord enforces is approximated by scope.
Custom (paid) emoji reactions are described as "a custom emoji".

Guards, in order: toggle off → drop; non-private chat → drop; reactor missing,
a bot, or the bot itself → drop (loop guard); no newly **added** emoji in the
old-to-new reaction delta (i.e. a removal) → drop; repeat of the same
(message, reactor, emoji) within 45 seconds → drop (debounce, so toggling an
emoji off and on cannot fire repeated turns); reactor has no linked
Nymeria account → silent drop. The turn runs with `is_self_invoke=true`,
`trigger_override="reaction"`, `source="trigger"`, and a `source_label` like
`reaction 👍`, and streams into the chat like a normal reply.

### Outbound: the `react` tool

The synthetic prompt tells the agent how to react back. `react` is a catalog
tool (not bound by default); when it is unbound in the thread the prompt
includes its compact args schema plus a `tool_invoke` recipe, so the agent can
call it immediately without a graph rebuild:

- `react(emoji="👍")` posts the reaction onto the message that started the
  turn (the reacted-to message for reaction turns, the user's message for
  normal ones). `message_id` overrides the target within the same chat.
- `react(emoji="👍", suppress_reply=true)` additionally hides the turn's text
  reply, for emoji-only acknowledgements.

Delivery: the tool publishes a `reaction_request` event on the autonomous bus;
the bot's firehose listener matches `platform == "telegram"`, validates the
emoji against Telegram's standard reaction set
(`telegram.constants.ReactionEmoji`; bots cannot use arbitrary emojis), and
calls `set_message_reaction(...)`. A non-standard emoji or API failure is
logged and never breaks the turn.

Reply suppression is deterministic, not model-inferred: the react call sets
a per-turn backend flag and its result carries the marker
`[nymeria:reply_suppressed]`; the stream emits a `reply_suppressed` event
right after the `tool_result` only when the backend flag confirms the real
react call (marker text echoed by any other tool's output is inert), and the
bot then drops
buffered text, stops sending chunks, removes the Stop button, and skips the
sync-fallback, voice-reply, and `task_completed` content fallbacks for that
turn. Tool-call messages (when `/showtools` is on) still render.

## Key Files

| What | Where |
|------|-------|
| Bot implementation | `nymeria/triggers/telegram_bot.py` |
| API client (shared) | `nymeria/triggers/api_client.py` |
| Attachment helpers (shared) | `nymeria/triggers/attachment_helpers.py` |
| Entry point | `run.py` → `run_telegram_bot()` |
| Docker config | `docker-compose.yml` (profile: `telegram`) |
| Env vars | `.env.docker` (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_DEFAULT_CHAT_ID`, `TELEGRAM_REACTION_TRIGGER_ENABLED`) |
| Settings model | `nymeria/config/settings.py` |
