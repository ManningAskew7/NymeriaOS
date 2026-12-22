# Discord Bot

Nymeria's Discord integration runs as a stateless gateway that translates Discord slash commands and mentions into Nymeria REST API calls. All state lives in the API container  -  the bot is a thin client with no local persistence (except a per-channel context toggle held in memory).

Orientation shortcut: the Key Files table at the end of this doc maps every implementation file; jump there first when you need code, not concepts.

## Architecture

```
Docker: nymeria-discord-bot (profile: discord)
	 └─ NymeriaDiscordBot(discord.Client)
	      ├─ NymeriaAPIClient (async httpx → Nymeria REST API)
	      ├─ CommandTree (~100 slash commands, most of them generated)
	      └─ SSE listener (autonomous task stream → channel posts)
```

The Discord bot communicates exclusively via the REST API. Chat responses are streamed via SSE (`POST /chat`)  -  users see text appear progressively as the model generates it, with tool call boundaries shown as visual separators. This means:

- The frontend always reflects the same state as Discord
- Context stats, compaction, and tool changes are visible in the UI
- No agent instance runs inside the bot container

### Thread & User ID Scheme

| Context | Thread ID | Account |
|---------|-----------|---------|
| Guild channel | `discord_<guild_id>_<channel_id>` | the sender's linked account (or the default-account fallback, below) |
| DM | `discord_dm_<channel_id>`, as the ORIGIN of `@thread` routes only | the sender's linked account |
| Bound channel or DM (`/bind`, `/switch`) | the bound thread's own id (e.g. a desktop thread) | the binding's account only |

Each guild channel maps to one Nymeria thread. Per-thread config (model, tools, instructions) applies per-channel. A channel bound with `/bind` uses an existing thread instead of its own (see [Channel Binding](#channel-binding)). An unbound DM is a router rather than a thread of its own (see [DMs route to threads](#dms-route-to-threads)).

## Setup

### 1. Create a Discord Application

1. Go to https://discord.com/developers/applications
2. Create a new application
3. Under **Bot**, click "Reset Token" and copy the token
4. Enable **Message Content Intent** under Privileged Gateway Intents
5. Under **OAuth2 → URL Generator**, select scopes `bot` + `applications.commands`
6. Select permissions: Send Messages, Read Message History, Use Slash Commands
7. Use the generated URL to invite the bot to your server

### 2. Configure Environment

Add to `.env.docker`:

```bash
DISCORD_BOT_TOKEN=your-bot-token
DISCORD_RESPOND_MODE=mention    # "mention" (default) or "all"
```

- **mention**: Bot only responds to @mentions in guilds; always responds in DMs
- **all**: Bot responds to every message in every channel (legacy/testing mode)

### 3. Start the Bot

```bash
# Start with other containers
docker compose --profile discord --env-file .env.docker up -d --build

# Restart after code changes (bind-mounted, no rebuild needed)
docker compose --env-file .env.docker restart discord-bot

# Logs
docker logs nymeria-discord-bot --tail 50
```

When not using the Discord bot, set `DISCORD_BOT_TOKEN=disabled` to prevent docker-compose from complaining about the missing env var.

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
docker compose -f docker-compose.single.yml --env-file .env.docker --profile discord up -d
docker logs nymeria-single-discord-bot --tail 50
```

Without Docker (a native install: `nymeria slim`, the background service, or a
source checkout), put the token in the install's config file (`config.env`,
or `.env` in a checkout) and run the bot in its own terminal next to the
backend:

```bash
nymeria discord-bot                 # or: python3 run.py discord-bot
```

It finds the backend itself (`NYMERIA_API_URL`, else
`http://localhost:<API_PORT>` from the same config; `--api-url` overrides) and
uses the service token the backend mints into its data dir. A pip install
without the bot's SDK says which extra to install (`nymeriaos[discord]`).

### 4. Link Accounts

Every Discord sender resolves to a Nymeria account through a platform link:

```bash
python run.py users link-platform <user id or email> discord <discord_user_id>
```

Unlinked senders get a plain reply containing their numeric Discord id to
pass on to you; the bot logs the exact link command at INFO. The bot re-checks
an "unlinked" answer after 30 seconds, so a link takes effect on the sender's
next message after that, with no restart. (Under the default-account fallback
below, messages sent inside those 30 seconds still land on the shared
account.)

**Shared-server deployments** (one account for a whole guild) can skip
per-user linking with an opt-in fallback: an unlinked sender whose message
comes from an allowlisted guild resolves to a configured account instead.

```bash
DISCORD_DEFAULT_ACCOUNT=shared-account-user-id
DISCORD_DEFAULT_ACCOUNT_GUILDS=123456789012345678   # comma-separated guild ids
```

Both must be set. Explicit links always win (a specific member can still be
linked to a different account); DMs never fall back; guilds not in the
allowlist keep the rejection; a backend outage raises the usual
infrastructure copy rather than remapping identities. No platform link is
created: the mapping is stateless per message and reverts by unsetting the
vars.

Two cautions. The resolved account's ROLE applies: point the fallback at a
NON-admin account, or every guild member gets the account's admin-gated
commands and can resolve its approval/consent prompts. And the allowlist is
deliberately explicit with no wildcard: Discord applications are
public-invitable by default, so an unrestricted fallback would grant any
guild that invites the bot access to the account (consider also disabling
"Public Bot" in the Developer Portal for these deployments).

### Slash Command Sync

Discord slash commands are synced **per-guild** in the `on_ready` hook  -  the bot clears any stale global commands, copies the local command tree to each guild, and calls `tree.sync(guild=guild)`. This means:

- **After adding/removing/renaming slash commands**, you must restart the bot container so `on_ready` fires and pushes the updated tree to Discord.
- Sync is near-instant for guild commands (unlike global commands which can take up to an hour).
- The Discord client may take a few seconds to refresh its autocomplete cache  -  if new commands don't appear immediately, close and reopen the slash command menu.
- Guilds joined **after** startup are synced by an `on_guild_join` handler (2026-08-02), so they get slash commands without a restart.
- Guild commands do not exist in a DM with the bot, so the picker is empty there. In a DM a typed line that starts with `/` is relayed to the backend command service instead (commands that run as a turn, such as `/compact`, still do); in a server channel typed text is always an ordinary message.
- App-command failures render an honest ephemeral "Command failed" via a `tree.on_error` handler instead of Discord's generic "did not respond" copy.

```bash
# Restart to sync new/changed commands
docker compose --env-file .env.docker restart discord-bot

# Verify sync succeeded in logs
docker logs nymeria-discord-bot --tail 15
# Look for: "Slash commands synced to guild: <name>"
```

## Commands Reference

### Most of these commands are GENERATED

Discord needs a static command tree, so the declarations must live in the bot.
They are no longer hand-written: `nymeria/triggers/discord_cogs/generated_cogs.py`
is generated from the backend command registry's declared argument schemas
(backlog #129) and checked in. Regenerate it from `Nymeria/` with:

```bash
python3 scripts/generate_discord_cogs.py
```

One `CommandParam` declaration in `core/registry_defaults.py` supplies the
Discord signature, the `describe` copy, the static choices, the admin flag, and
the flatten-back into the canonical `/command args` string, so none of them can
drift from the backend. `tests/test_discord_generated_cogs.py` fails if the
checked-in file is stale, if a selected command is missing from the tree, or if
the tree would break one of Discord's caps (25 choices per argument, 25
subcommands per group, 100 global commands).

Adding a param to a registry command therefore adds the Discord field too: edit
the registry, regenerate, restart the bot. Nothing here needs editing by hand.

Hand-written cogs keep only what a defer-and-relay wrapper cannot express: chat
streaming (`/ask`, `/compact`), the act-now commands (`/clear`, `/stop`), the bot
self-restart (`/restart`), Discord-local rendering (`/export`, `/help`,
`/tools search`, `/channel-context`, `/show-tools`), the two commands that give
back a capability the group rule took (`/set-model`, `/show-settings`, below),
and the families whose
group name they must own for one of those reasons (`/tools`,
`/notepad`, `/thread`, `/hooks`, `/fallback`). The generator's
`HAND_WRITTEN_FAMILIES` and `EXCLUDED_COMMANDS` name each one and why.
(The `/todos` family moved to the generated half in #143, when the
registry adopted its whole grammar.)

Dynamic value sets (`choices_ref`) become autocomplete rather than static
choices. Since 2026-08-03 every ref is answered by the backend's shared
option-resolver registry through `GET /commands/options/{ref}`, acting as
the INVOKING user's linked account (an unlinked user gets no suggestions),
so suggestions match what that user's own pickers and list commands show:
models, providers, tools, skills, threads, triggers, hooks, and MCP server
ids all autocomplete. `discord_cogs/autocomplete.py` holds the one generic
resolver, shared with the hand cogs; adding a resolver to the BACKEND
registry plus a cog regen lights up every argument that declares the ref.

The tables below list every slash command the bot registers, hand-written and
generated together. They are gated: `tests/test_command_doc_coverage.py` fails
if the tree grows a command this file does not name, so a regen that adds a
command also adds a doc row.

One structural caveat runs through the whole tree: Discord makes a
multi-command family a GROUP, and a group is not itself invokable, so a
family's bare root action does not exist on Discord (`/background` offers `set`,
`set-url` and `clear` but not the bare readout; same for the other dropped roots pinned in the generator's
`EXPECTED_DROPPED_ROOTS`). Where that cost a real capability rather than a
shortcut, a hand command gives it back: `/set-model` and `/show-settings`.
`/provider set` is deliberately never generated: its values are
credentials, which must not be typed into a chat platform's transport (backlog
#130 owns the backend-side sweep).

### Renamed on 2026-08-03 (backlog #131)

Slash registration is wipe-and-reupload and a backend alias never reaches
Discord, so the vocabulary migration is a HARD CUTOVER here: the old names are
gone with nothing to fall back on. What to type instead:

| Retired name | Type this now |
|--------------|---------------|
| `/account current` | `/account show` |
| `/artifacts recent` | `/artifacts list` |
| `/branch` | No Discord equivalent; branch a thread from the desktop app or CLI. |
| `/config show` | `/show-settings` |
| `/config get`, `/config set` | `/settings get`, `/settings set` |
| `/mcp remove` | `/mcp delete` |
| `/memory forget` | `/memory delete` |
| `/model <name>` | `/set-model <name>` |
| `/models` | `/model list` |
| `/skills inspect` | `/skills show` |
| `/skills off all` | `/skills disable all` |
| `/tasks` | `/todos list` |

### Renamed in December 2026

The lifecycle-hook group took the plural every other agent CLI uses. The same
hard cutover applies: Discord shows only the new group, so type `/hooks list`,
`/hooks create`, and so on where you typed `/hook ...` before. (On every
other surface `/hook` still works as an alias for the whole family.)

| Retired name | Type this now |
|--------------|---------------|
| `/hook <subcommand>` | `/hooks <subcommand>` |

`/help` lists the
registered app commands only, derived from the live command tree plus the
curated Discord-local rows (2026-08-02). It used to merge in the full backend
catalog, which advertised ~110 commands unreachable on Discord and overflowed
Discord's 6,000-character embed total, so `/help` itself failed; the full
catalog lives on the desktop app, CLI, and the passthrough-capable chat
surfaces.

### Chat

| Command | Description |
|---------|-------------|
| `/ask <message>` | Send a message to Nymeria. Includes recent channel context if enabled. |
| `/stop` | Abort the current running operation. |
| `/clear` | Clear conversation history for this channel (preserves notepad and tool config). |
| `/compact` | Compress conversation context to reclaim token space. |
| `/thread` | Show thread ID, context usage (%), token count, compaction count, and context mode. |
| `/context` | Detailed context breakdown: effective model, token usage with progress bar, tools by category, per-thread overrides (instructions, enabled/disabled tools, callable status). |
| `/prune` | Deterministically compress old tool results in this channel's history. |
| `/export [format]` | Export conversation history as a file attachment. Format: `markdown` (default), `json`, `txt`. |
| `/restart [target]` | Restart the Discord bot (default) or API server (`/restart target:api`). Bot restarts close the Discord gateway and API client, then use Docker's restart policy; API restart uses the existing `POST /restart` endpoint. |
| `/help` | List all available commands. |

`/ask` also fetches the last ~10 channel messages as context (configurable, see `/channel-context`) and labels the question with the asker's display name. See [Channel Context and Who Is Asking](#channel-context-and-who-is-asking).

During streamed replies, Discord now surfaces compaction events instead of hiding them: `compacting` posts a short status line, `compacted` posts a "Context compacted" embed with a summary preview, and any resumed assistant output continues streaming normally after that embed.

### Model, Provider & Thinking

| Command | Description |
|---------|-------------|
| `/set-model <name> [scope] [force]` | Switch the LLM model. `scope` is `thread` (channel override, default) or `global` (server default); `force` accepts a model the provider does not list. A `thread` switch also ends an active fallback hold on this channel. Hand-written: `/model` is a group on Discord, so the bare switch needs its own name. |
| `/model list [provider] [all]` | List the models this channel can run, with context window sizes, or the ones a named `provider` offers. The first 25, or every one with `all`. |
| `/model show` | Show the server default model, this channel's override, and an active fallback hold (the readout alone, no switch). |
| `/think [mode]` | Set extended thinking mode: `off`, `on`, `low`, `medium`, `high`. Without argument, shows current state. |
| `/status` | Comprehensive dashboard: model, provider, context bar, tools count, uptime, watchdog, task counts, Discord respond mode and channel context state. |
| `/usage session` | Token and cost usage for the current session. |
| `/background set <model>` | Set the optional background model (utility features such as `extraction_prompt`, plus cheap background sub-agents). |
| `/background set-url <url>` | Set a base URL override for the background model. |
| `/background clear` | Clear the background model (background features turn off; nothing falls back to the main model). |
| `/provider list [all] [tier]` | List LLM providers grouped by support tier. Defaults to the curated tiers plus the active provider; `all` adds the unverified tier, `tier` shows one tier only. The `cliproxy` tier is absent on Discord: `/provider cliproxy` is blocked here, so the section that advertises it is not rendered. |
| `/provider switch <provider> [model] [force] [scope]` | Switch provider: model, address and key together, for the server default and this channel (`scope` narrows it to one of them; the default is admin-only). Changes nothing unless the new route answers. |
| `/provider test [provider]` | Ask this channel's provider, or another one, for a one-word answer. |
| `/provider reasoning-passback [mode] [value]` | Control whether reasoning blocks are passed back to the model. |
| `/doctor auth` | Diagnose account and token problems. |
| `/doctor model` | Diagnose model and provider resolution. |

Reasoning is not shown in chat. A progress update is: when a thread runs in thinking display mode `updates` (set it from the desktop app, the CLI or the thread's model settings: `/think display` is not on Discord's slash menu), the notes the model writes between tool calls arrive in the reply as text opening with _Update (summary):_, because that text is the API's summary rather than the model's wording. In the default mode a short note arrives as ordinary text.

### TODOs (`/todos`)

| Command | Description |
|---------|-------------|
| `/todos list [filter] [thread]` | List TODOs. Filter: `active` (default), `pending`, `in_progress`, `done`, `all`. Thread: `current` or a thread id. |
| `/todos add <task> [schedule] [notes] [repeat] [thread]` | Create a TODO. Schedule: any relative duration such as `"45s"`, `"17m"`, `"2h"`, `"1w"`, an absolute/ISO datetime such as `"2024-12-25 14:00"`, or `none` for a plain checklist item (default `1d`). Repeat: any recurrence interval (`daily`, `90m`, `weekly`, ...). Associates with the current channel unless `thread` says otherwise. |
| `/todos edit <todo_id> [task] [status] [notes] [schedule] [repeat] [thread] [clear flags]` | Edit any field of a TODO (id autocompletes). |
| `/todos schedule <todo_id> <when>` | Set a TODO's fire time, or `clear` to remove it. |
| `/todos repeat <todo_id> <interval>` | Set a TODO's recurrence, or `clear` to remove it. |
| `/todos complete <todo_id>` | Mark a TODO as done (id autocompletes; a unique id prefix works). Recurring TODOs auto-reschedule. |
| `/todos delete <todo_id>` | Permanently delete a TODO (id autocompletes; a unique id prefix works). |

### Settings & Environment

| Command | Description |
|---------|-------------|
| `/show-settings` | Show all server settings: LLM config, context management, system flags. Hand-written: `/settings` is a group on Discord, so the readout needs its own name. |
| `/settings get <key>` | Get a specific setting value (e.g., `llm_model`, `context_management`). |
| `/settings set <key> <value>` | Update a server setting. Auto-parses booleans, numbers, and `none`. Admin only. |
| `/settings reload` | Re-read the config files and apply what changed, without restarting. Reports which settings moved and whether a restart is still needed. Admin only. |
| `/settings clear <key>` | Docker shapes: remove a setting saved in the app (`/data/settings.env`, which overrides `.env.docker`) so the value set elsewhere applies again. `/status` names the overridden keys. Admin only. |
| `/env show` | List environment variables by category, with secrets masked. Admin only. |
| `/env get <key>` | Show one environment variable. Admin only. |
| `/env set <key> <value>` | Write one environment variable. Admin only. |

### Browser (`/browser`)

| Command | Description |
|---------|-------------|
| `/browser login <url>` | Open a login window in Nymeria Desktop where you sign the agent's browser into a site by hand (up to 10 minutes). What you type there never reaches the agent, and the agent stays out of that tab until you finish. Needs the desktop app open somewhere to drive the login. |
| `/browser list` | List the connected browsers (label, id, state) and which one commands drive. |
| `/browser switch <browser>` | Route this channel's browser commands to one browser (label, id, or unique fragment; `clear` removes the override). |
| `/browser default <browser>` | Show or set the account-wide default browser; `clear` unsets it. User-only: the agent cannot change the account default. |
| `/browser rename <browser> [label]` | Name a browser so it is easy to pick; omit the label to remove the name. |

### Claude Code (`/code`)

| Command | Description |
|---------|-------------|
| `/code [prompt]` | Admin-only break-glass: prompt Claude Code on the host directly, with no model in the loop, so the owner can repair Nymeria even while agent turns are failing. Resumes the channel's last Claude Code session (`new` starts fresh; `mode` defaults to `bypass`; `dir` picks a project within the runner's roots). A quick run answers inline; a longer one acknowledges with a job id and the result lands in the channel when it finishes. `/stop` cancels a running job. Bare `/code` shows the run and session state. See `docs/agent-systems/claude-code-bridge.md`. |

### Tools (`/tools`)

| Command | Description |
|---------|-------------|
| `/tools core` | List core tools (always loaded by default), then any standard tools not in your defaults, with those added since the account was set up listed first as new. |
| `/tools optional` | Index of optional tools: each category with its count, per-channel active count and example names; `integrations` expands into its groups and their service keys. |
| `/tools enabled` | Show all tools active in this channel: core (with any disabled), optional enabled. |
| `/tools category <name>` | List tools in a category with enabled/disabled status for this channel. Also takes an integration group (`crm_sales`) or service (`github`); `integrations` itself lists its groups and services. |
| `/tools search <query>` | Discord-local tool search with ranked suggestions and enable hints. |
| `/tools enable <name>` | Enable a tool or entire category for this channel. Accepts a tool name (e.g., `bash_execute`), a category name (e.g., `email`), an integration group or service key (e.g., `productivity`, `github`), or a published custom tool definition's id. Autocomplete suggests categories, integration groups and services, then tools; a definition id is typed. |
| `/tools disable <name>` | Disable a tool or entire category for this channel. Works for core tools (disabling a default) and optional tools. |
| `/sequential-tools [mode] [scope]` | Run tool calls one at a time instead of in parallel. |

Tool overrides are per-thread (per-channel). Changes made with `/tools enable` and `/tools disable` are visible in `/tools enabled` and the frontend. The account-wide list (`/tools defaults`) and the custom tool trial run (`/tools test`) have no Discord subcommand: use another client.

The four listing subcommands are a Discord-only shape. Backlog #131 folded the
backend's `tools core|optional|enabled|category` into one `tools list [filter]`
command, and these relay the filter VALUE (`tools list core`). Since backlog
#133 the backend's own `tools core|optional` spellings are INJECTED aliases
that carry the filter token the same way, so every surface renders the right
view again. These Discord subcommands are equivalent and unaffected.

### Credential requests (`/auth`)

When the assistant needs a credential it opens a request and names its code.
These commands finish it. A command never reaches the model: the value goes
straight to the credential vault. Slash-command replies are ephemeral.

| Command | Description |
|---------|-------------|
| `/auth list` | List the credential requests waiting on you. |
| `/auth show <code>` | Show one request with a fresh setup link or sign-in step. |
| `/auth set <code> <values>` | Supply the value (several fields: `name=value name2=value2`). |
| `/auth test <code> <values>` | Check a value against the provider without saving it. |
| `/auth deny <code>` | Decline the request. |

In a server channel use the slash-command picker, not a typed message: text
typed into a channel is an ordinary chat message. What you enter in the
picker and the bot's reply are shown only to you, so `set`, `test` and `show`
work from a server channel, and there is no message of yours for the bot to
delete afterwards. If you do type `/auth set ...` as a message to the bot
there, it is refused without reaching the assistant and nothing is saved, and
the bot deletes your message where it holds the Manage Messages permission
(otherwise it asks you to delete it yourself).

In a DM with the bot there is no picker (the bot registers its commands per
server), so there you type the command as a message: any line that starts
with `/` is run as a command, `/auth set <code> <value>` included. Discord
does not let a bot delete your DM messages, so after a command that carried a
value the reply ends with a line asking you to delete yours. A message that
is left standing is still kept from the assistant: the recent-messages block
the bot adds to your next message skips every message with a command-shaped
line, read the way the backend reads one (behind a mention of the bot,
copied markdown or look-alike characters too).

The same line sent through `/ask` is refused the same way; the bot then
removes its own pending reply, which is what showed the room that `/ask` was
used.

The request itself is posted as a message of its own, once: in a DM with its
setup link, command or sign-in step; in a server channel without them,
pointing at the `/auth` slash command. The confirmation when it is connected,
and the notice when a link or code runs out, are posted the same way, except
in the channel where you ran the command yourself: your ephemeral reply
already said it, so nothing more is posted there.

A value sent through Discord passes through Discord: where the instance has a
public URL the setup link is the more private route (see
`docs/agent-systems/credentials.md`).

### Aliases (`/alias`)

| Command | Description |
|---------|-------------|
| `/alias list` | List your personal command aliases. |
| `/alias create <name> <expansion>` | Create an alias that expands to a full command, values included. |
| `/alias delete <name>` | Delete one of your aliases. |

Managing aliases works here, but typed alias SPELLINGS do not: Discord's
slash registry only knows registered command names, so `/gpt5` cannot be
typed on Discord. Aliases created here work on every text surface (CLI,
Telegram, the GUIs, the agent).

### Memory (`/memory`)

| Command | Description |
|---------|-------------|
| `/memory list` | List all saved memories for this user. |
| `/memory save <key> <value>` | Save a persistent memory (survives across conversations). |
| `/memory delete <key>` | Remove a saved memory (was `/memory forget`). |
| `/memory search <query>` | Search memories by keyword (matches key and value). |
| `/memory limit [value] [scope]` | Show the global, thread and team memory character limits, or set the global or this thread's limit. |

### Skills (`/skills`)

| Command | Description |
|---------|-------------|
| `/skills list` | List skills visible on this channel. |
| `/skills show <name>` | Show one skill's metadata and body (was also `/skills inspect`). |
| `/skills search <query>` | Search the skill marketplace. |
| `/skills install <name> [source] [scope]` | Install a skill for this user or globally. |
| `/skills enable <name>` | Activate a skill on this channel. |
| `/skills disable <name>` | Deactivate a skill, or `all` to deactivate every active one (was `/skills off all`). |

### Automation (`/hooks`, `/triggers`, `/fallback`, `/scheduler`)

| Command | Description |
|---------|-------------|
| `/hooks list [scope] [enabled_only]` | List lifecycle hooks. |
| `/hooks create <name> <event> <action> ...` | Create a lifecycle hook (event, action, matcher, condition, scope). |
| `/hooks show <hook_id>` | Show one hook's configuration. |
| `/hooks edit <hook_id> ...` | Edit a hook's fields, condition, or rewrite. |
| `/hooks test <hook_id>` | Dry-run a hook and preview its output. |
| `/hooks enable <hook_id>` | Enable a hook. |
| `/hooks disable <hook_id>` | Disable a hook. |
| `/hooks delete <hook_id>` | Delete a hook permanently. |
| `/triggers list` | List trigger sources and their state. |
| `/triggers create <name> [source] [action] [text] [secret] [source_config] [action_config] [cooldown] [thread] [disabled]` | Create an event trigger, a webhook by default. A webhook needs `secret`, the value a fire must present (webhooks only). JSON options take an object. `thread` takes `current` (this channel) or a thread of your own; only an admin may name another channel. |
| `/triggers edit <trigger_id> <fields>` | Change a trigger's fields as `key=value` pairs (`name`, `enabled`, `cooldown`, `thread`, `action_type`, `source_config`, `action_config`). The option is sent as typed: quote a value with spaces (`name="Deploy alert"`) and a JSON value in single quotes. |
| `/triggers test <trigger_id>` | Dry-run a trigger against its source's sample event: the rendered action and whether its conditions pass. Nothing fires. |
| `/triggers enable <trigger_id>` | Enable a trigger. |
| `/triggers disable <trigger_id>` | Disable a trigger. |
| `/triggers resume <trigger_id>` | Restart a trigger auto-paused after repeated failures, clearing its failure history. Does not change whether it is enabled. |
| `/triggers delete <trigger_id>` | Delete a trigger. |
| `/triggers history [trigger_id]` | Show recent trigger firings. |
| `/fallback status` | Show consent state: switch mode, holds, and this channel's active swap with its reclaim state (when the primary is next checked, or that it recovered). |
| `/fallback revert` | End an active fallback hold on this channel. |
| `/fallback approvals` | List pending model-swap consent prompts. |
| `/fallback approve <record_id> [hold]` | Approve a pending model swap. |
| `/fallback deny <record_id>` | Decline a pending model swap. |
| `/scheduler status` | Admin: which process runs the scheduler (the Docker worker, the slim service, or a fat CLI), the missed-work policy and any held missed work. |
| `/scheduler release` | Admin: run the missed work the `ask` policy is holding. The scheduler process releases at once, or picks the request up on its next poll when another process (the Docker API) took it. |

### MCP (`/mcp`)

| Command | Description |
|---------|-------------|
| `/mcp list` | List configured MCP servers. |
| `/mcp status [server_id]` | Live connection state for an MCP server. |
| `/mcp discover <server_id>` | Re-discover a server's tools. |
| `/mcp test <server_id>` | Probe a server's reachability. |
| `/mcp logs <server_id>` | Raw log output for a server. |
| `/mcp retry <server_id>` | Retry a failed connection. |
| `/mcp delete <server_id>` | Remove an MCP server and its tools (was `/mcp remove`). |

### Account & Activity

| Command | Description |
|---------|-------------|
| `/account show` | Show the linked Nymeria account (was `/account current`). |
| `/account platforms` | List the chat platforms linked to this account. |
| `/account tokens issue [label]` | Issue an account API token. |
| `/account tokens revoke <token_id>` | Revoke an account API token. |
| `/activity list` | Recent activity for this account. |
| `/activity notifications` | Notification routing state. |
| `/artifacts list` | List recent workspace artifacts (was `/artifacts recent`). |
| `/team list` | List callable teams. |
| `/team show <name>` | Show one team's members and scope. |

### Notepad (`/notepad`)

Per-channel persistent notes that survive conversation compaction.

| Command | Description |
|---------|-------------|
| `/notepad read` | Read this channel's notepad contents. |
| `/notepad write <content> [mode]` | Write to notepad. Mode: `append` (default) or `replace`. |
| `/notepad clear` | Clear this channel's notepad. |

### Channel Settings

| Command | Description |
|---------|-------------|
| `/show-tools` | Toggle whether tool calls are shown as embeds in chat. Defaults to hidden  -  only response text is shown, with horizontal rule separators at tool boundaries. When enabled, tool calls appear as blue embeds with arguments and results. |
| `/channel-context` | Toggle whether Nymeria includes recent channel messages as context in `/ask` and @mentions. Defaults to enabled. |
| `/bind <thread>` | Admin only. Connect this channel to one of your existing threads (autocomplete lists them; an exact title also works). |
| `/unbind` | Admin only, and only the account that made the binding (the API refuses anyone else). Give this channel its own `discord_<guild>_<channel>` thread again. The owner can also remove it from the thread's Connections tab in the app. |

### Channel Binding

`/bind` makes a channel BE an existing thread, the Discord half of the
chat-app bindings Telegram has (`/switch`). Typical use: a thread set up and
authorised in the desktop or web app (prompt, tools, credentials, history)
that should also be reachable from a Discord channel, as one conversation.

- Everything the channel does acts on the bound thread: messages, `/ask`,
  generated slash commands, `/export`, reactions, and autocomplete.
- Autonomous output for the bound thread (TODOs, triggers, notifications,
  approval and fallback prompts) is delivered to the channel, exactly as for a
  Telegram-bound thread. Turns started in the app itself are not mirrored
  into Discord.
- Only the binding's account may use a bound channel. A sender linked to any
  other account (admins included) gets a refusal instead of a turn, a slash
  command or approval/consent button gets a refusal (ephemeral, except after
  `/ask` and `/compact`, which answer in the channel), and a reaction is
  ignored. Unlinked senders keep the usual link notice, unless the
  `DISCORD_DEFAULT_ACCOUNT` fallback covers the guild: they then resolve to
  that account first, so they drive the bound thread if it is the binding's
  account and are refused otherwise. Hence admin only: a guild channel is
  shared, so binding it hands it to one account.
- The API enforces the target: a non-platform thread the binder owns (not a
  `discord_*`, `telegram_*`, `twitch_*` and so on), bound to at most one
  Discord channel. A thread can still also be bound to a Telegram chat.
- The binding lives in `thread_platform_bindings` (provider `discord`). The
  bot caches it: `/bind` and `/unbind` apply at once, and the cache is re-read
  from `GET /admin/chatapp/bindings?provider=discord` every 60 seconds (and on
  startup, retrying every 10 seconds until a first read succeeds) to catch
  bindings changed elsewhere. A failed re-read keeps the current cache, and a
  re-read overtaken by a local `/bind` or `/unbind` is discarded rather than
  reverting it.
- A bound thread shows as a Discord thread in the app's sidebar.

## Streaming Responses

Chat responses (`/ask` and @mentions) are streamed via SSE rather than waiting for the full response. Users see text appear progressively as the model generates it, with edits every ~1.5 seconds.

While the model is reasoning or calling tools, the channel shows the bot as typing. The indicator is re-sent at most once every 8 seconds per reply (Discord keeps one for about ten), so it can lapse during a single long tool call.

**Tool call display modes:**

- **Hidden (default):** Response text streams into a single progressively-edited message. Tool call boundaries are shown as horizontal rule separators (─────). Toggle with `/show-tools`.
- **Shown:** Text segments are sent as separate messages with tool call embeds (blue → green on completion) between them. Each embed shows the tool name, arguments, and result.

A mid-turn connection drop no longer re-sends the prompt (which ran the
turn a second time): the shared recovery consumer
(`triggers/sse_consumer.py::consume_chat_stream_with_recovery`) re-attaches
to `GET /threads/{thread_id}/turn/stream` from the last seen `seq` and
delivers the tail exactly once, posting an honest "lost connection" notice
when the turn is genuinely gone. The sync fallback now runs only when the
request was never answered (no stream event arrived): once one has, the
server holds the prompt, as a running turn or queued behind a busy one,
and a drop never sends it again (a drop during the queue wait used to, and
the prompt ran twice, #663). It also skips self-invoke (reaction) turns
entirely: those carry no wire turn identity, so re-sending would run the
reaction twice; the bot logs and stops instead.

Both interactive and autonomous SSE flows use the shared `SSEEventHandler` protocol from `triggers/sse_consumer.py`, so new SSE event types only need to be added in one place.

## Autonomous Task Delivery

The bot maintains one background SSE connection to `GET /autonomous/stream` per process: a Discord gateway reconnect that re-fires `on_ready` keeps the running listener instead of opening another (every connection receives its own copy of each event, so a second one would deliver every result twice), and a listener that has ended is replaced. A stream that goes silent for 60 seconds (the API sends a keepalive every 10) is treated as dead and reopened. When a scheduled TODO, watchdog nudge, or trigger runs on a Discord thread, the bot streams the same event types it uses for regular chat into the originating channel:

- Delivery is attach-preferred: on `task_started` the bot opens the per-thread turn stream (`GET /threads/{thread_id}/turn/stream`) and renders the turn from that canonical buffer, ignoring the firehose transcript copies while attached. Non-attachable turns fall back to rendering the firehose events exactly as before.
- Fanout-mirrored events (`fanout: true`, a queued prompt's re-publication of a busy holder turn) are dropped wholesale so one turn is never delivered twice.
- `response` chunks are edited into live messages and flushed near Discord's 2000-character limit.
- `tool_call` / `tool_result` markers follow the channel's `/show-tools` setting.
- `tool_reload`, compaction, context summary, iteration-limit, and error events are surfaced inline.
- `workspace_artifact` events are uploaded as Discord attachments, with legacy `[attach:/path]` tags still supported as a fallback.
- `task_completed` ends the stream and only falls back to the aggregate `content` field if no live response chunks were received.
- `notification` events (the `notify` tool) are posted as plain messages. One carrying `sender_label` gets that label as a bold first line on every chunk (markdown in the label is escaped), and each posted chunk is remembered against the event's `sender_thread_id` so a reply to it routes back to that thread (see "DMs route to threads"). Without a label the message is exactly what it was before.

This means TODOs created via `/todos add` in a Discord channel will have their results delivered back to that channel automatically. Events for a thread bound to a channel (`/bind`) are routed to that channel through the binding cache; events for any other non-`discord_*` thread are ignored.

Send failures are counted, not just warned about (backlog #247): the
completion log says delivered / partially delivered / FAILED with the first
error (`Forbidden` and `NotFound` carry actionable copy), and TODO-driven
turns report their outcome to `POST /todos/{todo_id}/delivery-report` so
consecutive undelivered runs alert the owner and eventually auto-pause the
schedule (see `api.md`). Backend-errored turns are excluded (they already
feed the execution-failure accounting).

## API Client

`NymeriaAPIClient` (`nymeria/triggers/api_client.py`) is a standalone async HTTP client wrapping the Nymeria REST API. It uses `httpx.AsyncClient` with:

- **Chat timeout**: 300s read (accommodates long LLM calls)
- **Default timeout**: 30s read
- **Bearer token auth** via the admin `NYMERIA_SERVICE_TOKEN`, with `X-Nymeria-Act-As: <resolved_user_id>` set per request so each call runs under the linked Nymeria account (see `../accounts.md`).

The client covers all API endpoints: chat, thread management, settings, tools, memories, TODOs, and models. It could be reused by other async integrations.

## Message Handling

### DMs route to threads

A DM with the bot is one of two things, decided by whether a thread is bound
to it (`/bind` or `/switch` from that DM):

- **Bound**: the DM IS that thread, and every message runs on it.
- **Unbound (a router)**: the DM runs no thread of its own. Every message must
  lead with a thread mention (`@Research ...`, `@"Thread With Spaces" ...`,
  `@abc1234 ...`: title, callable name or id prefix, as the first token) and
  goes to that thread; a message without one is answered with a notice saying
  so, and nothing runs. Attachment-only messages count as unaddressed. A typed
  `/command` line keeps its backend relay, and text with a slash command on a
  later line (`/auth set <key>` under a sentence) still goes to the backend,
  whose secret refusal answers it; guild channels are unaffected. The bot
  judges "unbound" from its binding cache, so until that cache has loaded
  once (on ready; retried every 10 seconds if the API was unreachable) a DM
  runs its own `discord_dm_<channel_id>` thread as it always did.

A routed message is sent bare (no context block in front, which would hide the
mention from the backend) and the DM shows one acknowledgement, `Sent to
<thread>.`, and nothing else of that turn's output: the target thread answers
through its `notify` tool, and the answer arrives as a notification. Nothing
waits on the target turn after the acknowledgement, while the bot keeps
listening to it in the background for the prompts only its sender can answer
(a credential request, a hook's approval of a tool call, a model-fallback
consent) and posts those to the DM; this listening is best effort (a dropped
connection ends it, the prompts stay answerable through `/auth`, `/hooks` and
`/fallback`) and stops with the bot. In a router DM a mention that resolves to
nothing is refused by the backend (`mention_required`) instead of running on
the DM's own thread; an ambiguous one lists the candidates as `Label (id)`.

**Replying to a thread's notification.** A notification a thread sent carries
its label as a bold first line (`Research`, or `Research (id)` when the label
alone would be ambiguous). Reply to that message (Discord's message
reference), or to the `Sent to <thread>.` acknowledgement, and the reply is
addressed to that thread (`@<thread id> <your text>`) before the normal flow,
in any channel; a reply that already starts with `@` is left as typed. The
bot remembers which of its messages were notifications and acknowledgements
only in memory; after a restart, and only in a router DM, it reads the thread
from the replied message's first line instead: `Label (id)` gives `@<id>`
when the parenthesised part is shaped like a thread id (eight or more hex
characters, or containing `-` or `_`), otherwise the whole line is the label
and gives `@"Label"` (`Budget (2026)` is a title, not a label plus id); `Sent
to <thread>.` is read the same way; a `[Label]` line from a direct-HTTP
notification loses its brackets first. In a bound chat a reply to an ordinary
bot message is never rewritten.

### Response Splitting

Discord has a 2000-character message limit. The bot uses the shared trigger message splitter (`nymeria/triggers/message_splitter.py`) to split long responses intelligently:

1. Preserves code block boundaries (never splits inside ` ``` `)
2. Prefers paragraph breaks (`\n\n`)
3. Falls back to line breaks (`\n`), then sentence boundaries (`. `)
4. Hard-splits at 2000 chars only as last resort

### Attachments (images & documents)

The bot accepts message attachments alongside (or instead of) text. Files are downloaded, base64-encoded, and forwarded to the API as the same `attachments` payload the desktop frontend uses.

- **Images:** `image/jpeg`, `image/png`, `image/gif`, `image/webp`  -  10 MB max.
- **Documents:** PDF, Word (`.docx`), Excel (`.xlsx`), `text/plain`, `text/markdown`, `text/csv`  -  20 MB max. The legacy `.doc` and `.xls` formats are refused (nothing can extract them); a Word or Excel file is saved to the thread's attachment sandbox with a text extraction beside it (Excel: each worksheet's cell VALUES, up to 500,000 cells; formulas stay in the workbook itself).
- **Limit:** 4 files per message; extras are dropped with a warning.

If a message has attachments but no text, a short `[attachment]` placeholder is substituted so the API's non-empty-message requirement is satisfied. Unsupported MIME types and oversized files are rejected with a short reply in the channel  -  the rest of the message still goes through.

**Limitation:** `/ask` does NOT yet accept attachments  -  Discord slash commands need a separate `attachment` option type. Use a regular @mention (with the file attached to the same Discord message) or a DM with the file attached.

Because chat clients can't surface the desktop's "model may not support these attachments" override modal, the bot auto-sets `force_unsupported_attachments=true` whenever attachments are present. If the underlying model can't process the file the LLM will say so itself, but the upfront capability check is bypassed.

### File Delivery (outbound attachments)

When Nymeria writes a workspace file with `file_write(..., attach=True)`, the Discord bot uploads that file back into the channel as a normal Discord attachment. This works for both interactive chats and autonomous task runs.

**How it works:**
1. `file_write(..., attach=True)` only marks files inside `NYMERIA_WORKSPACE_DIR` (default `/workspace`) as deliverable.
2. The API emits a `workspace_artifact` SSE event containing the file path, filename, MIME type, and originating tool call ID.
3. The Discord bot downloads the file from `GET /workspace/download?path=...` and re-uploads it with `discord.File`.
4. For mixed-version safety, the bot still understands legacy `[attach:/path]` tags if it sees an older backend result.

**Limits:** Discord's upload size limits still apply. If the generated file is too large or no longer exists, the bot logs the failure and the rest of the response continues normally.

### Channel Context and Who Is Asking

Two separate things tell Nymeria what is going on in a channel, and they are toggled independently.

When channel context is enabled (default), the bot fetches the last ~10 non-bot messages and prepends them. Independently of that toggle, every guild message is labelled with its sender's display name, so Nymeria can tell the history apart from the live question and knows who asked it:

```
[Discord Channel Context: last 2 messages]
[14:30] Alice: has anyone seen the deploy logs?
[14:32] Bob: checking now
[End of channel context]

[Message from Alice]
can you take a look?
```

The name is the sender's server nickname (falling back to their username), the same name the context block prints for them. The bot's own @mention is stripped before the message is composed, so it does not appear in what Nymeria receives. Turning channel context off drops the block but keeps the label.

- The context block helps Nymeria follow the ongoing conversation even when invoked via `/ask` rather than a direct @mention.
- The `[Message from ...]` label matters most on shared-account deployments (`DISCORD_DEFAULT_ACCOUNT`), where every sender in the server resolves to one Nymeria account, so the message text is the only thing that distinguishes one asker from another. An `/ask` is a slash-command interaction rather than a channel message, so it never appears in the context block either: without the label, Nymeria has no way at all to tell who asked.
- **Direct messages are not labelled.** A DM is a 1:1 conversation and the account already identifies the sender. A DM message leading with `@thread` also gets no context block: the backend reads the mention only as the first token, so the block would demote it to prose (see "DMs route to threads").
- **A message beginning with `/` is forwarded verbatim**, with neither the context block nor the label, and the bot's own @mention is stripped first so it cannot get in the way. Nymeria recognizes a chat-executed backend command (`/compact`, `/continue`, `/quick`, `/done`, `/skill`, `/kit`, `/orchestrate`) only when the command is the message's first token, so anything prepended to it would silently demote the command to ordinary prose. The check is a leading slash rather than that exact list, so a message that merely starts with a slash (a file path, a subreddit) is also forwarded bare.

## Model-Swap Consent (LLM Fallback)

Discord is a park-capable platform for the LLM fallback-consent layer:
because the bot streams turns over SSE, a Discord-origin turn in `ask` mode
parks exactly like a GUI turn instead of auto-swapping.

- A `fallback_prompt` event posts a consent prompt with a button view:
  **Swap** labeled with the prompt's default hold (e.g. **Swap (2h)**; a 0
  default renders plain **Swap** and applies to this turn only), **Swap
  until reverted** (when permanent holds are allowed), and **Don't swap**.
  The message body is the
  shared text prompt, so `/fallback approve <id> [minutes|permanent]` and
  `/fallback deny <id>` always work even if the buttons fail. No answer by
  the deadline auto-swaps (a fallback is a resilience action).
- The backend authorizes the clicker (owner-or-admin) on every press: a 404
  means "not yours to resolve", a 409 means "no longer pending". Click
  acknowledgements are ephemeral.
- `fallback_prompt_resolved` is the single edit path for the prompt message
  from every resolve surface (buttons, commands, REST, desktop, timeout,
  abort). When the thread ends up ON the fallback (approved or timeout),
  the edited message keeps a **Revert** button that clears the hold via the
  standard thread-config PATCH as the clicker.
- Applied swaps (`provider_fallback`, any consent mode) post a short notice
  with the same Revert button.
- When the primary model answers again (`fallback_hold_reclaimed`, see
  `LLM_FALLBACK_RECLAIM_INTERVAL_SECONDS`), an ended hold posts a plain
  notice; a hold the user chose (approved or permanent) stays and the
  one-time revert offer, with the same Revert button, arrives on the next
  message the user sends (never on an autonomous turn).
- The `/fallback` slash-command group (status, revert, approvals, approve,
  deny) forwards to the backend command service (`FallbackCog`).

## Emoji Reactions

Two-way emoji reactions, opt-in via `DISCORD_REACTION_TRIGGER_ENABLED=true`
(default off). The bot always enables the `reactions` gateway intent, so
flipping the toggle needs only a bot restart, not a Discord-side change.

### Inbound: reactions fire the agent

When a user adds any emoji reaction to a message **the bot itself authored**
(`on_raw_reaction_add`), the bot fires an agent turn in the channel's mapped
thread with a synthetic prompt:

```
[Reaction] Alice reacted with 👍 to your message: "Sure, I have rescheduled the ..."
```

Custom Discord emojis are rendered as `:name:`. The quoted excerpt is the
reacted message's text, whitespace-collapsed and capped at 200 characters.

Guards, in order: toggle off → drop; reactor is the bot itself or any bot →
drop (loop guard); reacted message not authored by the bot → drop (checked
first against the raw payload's `message_author_id`, so no message fetch is
spent on other people's messages, then re-checked on the fetched message);
repeat of the same (message, reactor, emoji) within 45 seconds → drop
(debounce, so emoji toggling cannot fire repeated turns); reactor has no
linked Nymeria account → silent drop (same access model as messages).
Reaction **removals** never fire. The turn runs with `is_self_invoke=true`,
`trigger_override="reaction"`, `source="trigger"`, and a `source_label` like
`reaction 👍`, and streams into the channel exactly like an @mention response.

### Outbound: the `react` tool

The synthetic prompt tells the agent how to react back. `react` is a catalog
tool (not bound by default); when it is unbound in the thread the prompt
includes its compact args schema plus a `tool_invoke` recipe, so the agent can
call it immediately without a graph rebuild:

- `react(emoji="👍")` posts the emoji onto the message that started the turn
  (the reacted-to message for reaction turns, the user's message for normal
  ones). `message_id` overrides the target within the same channel.
- `react(emoji="👍", suppress_reply=true)` additionally hides the turn's text
  reply in Discord, for emoji-only acknowledgements.

Delivery: the tool publishes a `reaction_request` event on the autonomous bus;
the bot's firehose listener matches `platform == "discord"`, fetches the
channel and message, and calls `message.add_reaction(...)`. Failures (deleted
message, missing permission, unknown emoji) are logged and never break the
turn.

Reply suppression is deterministic, not model-inferred: the react call sets
a per-turn backend flag and its result carries the marker
`[nymeria:reply_suppressed]`; the stream emits a `reply_suppressed` event
right after the `tool_result` only when the backend flag confirms the real
react call (marker text echoed by any other tool's output is inert), and the
bot then drops
buffered text, stops sending chunks, and skips the sync-fallback and
`task_completed` content fallbacks for that turn. Tool-call embeds (when
`/show-tools` is on) still render.

## Future Improvements

- **`/activation` command**  -  Toggle between `mention` and `all` respond modes from Discord instead of requiring an env var change + restart. Deferred because the interaction between per-guild settings, env var defaults, and runtime state is more complex than it appears.

## Key Files

| What | Where |
|------|-------|
| Bot implementation | `nymeria/triggers/discord_bot.py` |
| Slash command Cogs | `nymeria/triggers/discord_cogs/` (`generated_cogs.py` plus the hand cogs: chat, config, tools, memory, info, hooks, fallback, binding) |
| Cog generator | `scripts/generate_discord_cogs.py` (writes `generated_cogs.py`; freshness-gated by `tests/test_discord_generated_cogs.py`) |
| Autocomplete resolvers | `nymeria/triggers/discord_cogs/autocomplete.py` (`choices_ref` -> live values) |
| API client | `nymeria/triggers/api_client.py` |
| Attachment helpers (shared) | `nymeria/triggers/attachment_helpers.py` |
| Entry point | `run.py` → `run_discord_bot()` |
| Docker config | `docker-compose.yml` (profile: `discord`) |
| Env vars | `.env.docker` (`DISCORD_BOT_TOKEN`, `DISCORD_RESPOND_MODE`, `DISCORD_REACTION_TRIGGER_ENABLED`) |
