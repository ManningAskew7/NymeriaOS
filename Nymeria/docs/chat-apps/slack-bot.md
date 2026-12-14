# Slack Bot

Nymeria's Slack integration runs as a stateless Socket Mode client. It receives Slack Events API payloads, resolves Slack users to Nymeria accounts, and streams chat turns through the Nymeria REST API. No agent instance runs inside the Slack bot container.

Each reply arrives in order as the turn runs: text the agent writes before a tool call is posted as its own message when that tool starts (so a long turn shows its progress), and the last text segment carries the tool-count footer. A failed mid-turn send is retried with the next segment rather than aborting the turn.

## Architecture

```
Docker: nymeria-slack-bot (profile: slack)
     └─ NymeriaSlackBot (Slack Bolt AsyncApp + Socket Mode)
          ├─ NymeriaAPIClient (async httpx -> Nymeria REST API)
          ├─ Events: message + app_mention
          └─ SSE chat stream -> Slack thread replies
```

Slack uses two credentials:

- `SLACK_BOT_TOKEN` (`xoxb-...`) for Web API calls such as `auth.test` and `chat.postMessage`.
- `SLACK_APP_TOKEN` (`xapp-...`) for Socket Mode. It must have `connections:write`.

## Setup

1. Create a Slack app at https://api.slack.com/apps.
2. Enable **Socket Mode**.
3. Generate an app-level token with `connections:write`.
4. Add a bot user and install the app to the workspace.
5. Subscribe to bot events:
   - `app_mention`
   - `message.im`
   - `message.channels`
   - Optional: `message.groups`, `message.mpim`
6. Add bot scopes:
   - Required: `app_mentions:read`, `chat:write`, `im:history`, `im:read`, `im:write`
   - Public channels: `channels:history`, `channels:read`
   - Private channels: `groups:history`, `groups:read`
   - Group DMs: `mpim:history`, `mpim:read`, `mpim:write`
   - Attachments: `files:read`
7. Reinstall the app after changing scopes/events.

## Environment

Add to `.env.docker`:

```bash
SLACK_BOT_TOKEN=xoxb-...
SLACK_APP_TOKEN=xapp-...
SLACK_RESPOND_MODE=mention       # mention (default) or all
SLACK_SHOW_TOOL_EVENTS=false     # true posts compact tool call/result messages
```

`SLACK_RESPOND_MODE=mention` means:

- DMs always respond.
- Channels respond to `@Nymeria` app mentions.
- Thread replies continue when the bot is already participating in that Slack thread.

`SLACK_RESPOND_MODE=all` makes channels respond to every non-bot message the app receives. Use this only for controlled channels.

## Start

```bash
docker compose --profile slack --env-file .env.docker up -d --build
docker logs nymeria-slack-bot --tail 50
```

Restart after code or environment changes:

```bash
docker compose --env-file .env.docker restart slack-bot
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
docker compose -f docker-compose.single.yml --env-file .env.docker --profile slack up -d
docker logs nymeria-single-slack-bot --tail 50
```

Local thin-client run (a native install; it finds the backend from
`NYMERIA_API_URL`, else `http://localhost:<API_PORT>` from the install's
config, so `--api-url` is only needed for another backend):

```bash
nymeria slack-bot             # or: python3 run.py slack-bot
```

## Linking Users

Slack users must be linked to Nymeria accounts before agent traffic is accepted. Nymeria stores Slack identities as:

```text
<team_id>:<slack_user_id>
```

Example admin link:

```bash
python3 run.py users link-platform user@example.com slack T123456:U123456
```

Self-service link codes also work. Issue a platform link code for provider `slack`, then DM the bot or mention it with:

```text
link <code>
```

The bot also accepts `link_<code>`.

## Thread Binding

Slack conversations can be bound to desktop-created Nymeria threads with chat-app bind codes:

```text
bind <code>
unbind
```

Bindings are scoped to the current Slack channel/thread. The bot checks thread-specific bindings first, then channel-level bindings, then falls back to native Slack thread IDs.

## Native Thread IDs

| Slack context | Nymeria thread ID |
|---------------|-------------------|
| DM | `slack_dm_<team_id>_<slack_user_id>` |
| Channel | `slack_<team_id>_<channel_id>` |
| Slack thread | `slack_<team_id>_<channel_id>_thread_<thread_ts>` |

Slack channel threads are treated as shared channels in Nymeria access control. DMs are per-user.

## Commands

Plain text commands handled by the Slack bot:

| Command | Description |
|---------|-------------|
| `link <code>` | Link the Slack user to a Nymeria account. |
| `bind <code>` | Bind the current Slack conversation to a Nymeria thread. |
| `unbind` | Remove the current Slack conversation binding. |
| `stop` | Abort the current Nymeria run for this Slack conversation. |

Any other message starting with `/` is forwarded verbatim to the backend
slash-command registry (the same catalog desktop, mobile, the CLI, Telegram,
and Discord use) and the command's markdown result is posted back in chat, so
`/status`, `/todos list`, `/hooks history`, and every future registered command
work without bot changes. Per-surface menus and admin gating apply
(`surface="slack"`). Commands that execute as chat turns (`/skill`, `/kit`, `/continue`)
fall through to the normal chat path automatically. The local commands above
are matched first (with or without a leading `/`).

Slack itself intercepts messages that start with `/` as Slack-native slash
commands, and unregistered ones never reach the bot. Use `!command` instead
(`!status`, `!todos list`), which the bot normalizes to `/command` before
forwarding; in channels, the mention form (`@Nymeria /status`) also arrives
intact because the `/` is not at the start of the raw message. Any message
starting with `!` immediately followed by a letter is treated as a command
attempt, so chat that begins that way (`!important ...`) returns an unknown
command error; reword it or drop the leading `!`. Because a leading `/` is
untypeable on Slack, command results rewrite every backtick-quoted command
reference (`/help`, a suggested `/provider`, usage strings) to the `!`
prefix before posting; backticked file paths keep their slash.
Chat-stream commands that fall through (`!skill`,
`!quick`, ...) reach the chat route as their normalized `/` form with no
channel-context prefix, so they are detected correctly in channels too
(fixed 2026-08-02).

Other messages are sent to Nymeria as chat turns.

### Credential requests

When the assistant needs a credential it opens a request, and the bot posts
it as a message of its own. What that message carries depends on where the
conversation is:

- In a DM with the bot: a request to be finished by link shows the one-time
  setup link and when it expires; a request to be finished by command shows
  the exact line to send (`!auth set <code> <value>`) and says the value goes
  to the credential vault, not to the assistant; an OAuth request shows the
  sign-in link or the device code.
- In a channel, a private channel or a group DM: none of that is posted. The
  bot says a request is open and asks you to message it privately and send
  `!auth`.
- In a DM bound to a thread from another app: the request arrives without a
  link, and the bot asks you to send `!auth` there to see it.

The commands, spelled for Slack. They are served by the passthrough above and
never reach the model:

| Command | Description |
|---------|-------------|
| `!auth` | List the credential requests waiting on you. |
| `!auth show <code>` | Show one request with a fresh setup link or sign-in step. |
| `!auth set <code> <value>` | Supply the value (several fields: `name=value name2=value2`). |
| `!auth test <code> <value>` | Check a value against the provider without saving it. |
| `!auth deny <code>` | Decline the request. |

`set`, `test` and `show` only work in a DM with the bot; anywhere else they
are refused and a typed value is reported as exposed. Before forwarding, the
bot undoes Slack's own encoding of your text (the `&amp;`, `&lt;`, `&gt;`
entities, and the `<...>` wrapper Slack puts around anything it auto-links),
so a value is saved as you typed it (text Slack turned into a mention, such
as `@name` or `#channel`, arrives encoded; use the setup link for a value
like that). Setup links are posted exactly as issued. Slack does not let a bot delete
another user's message: after a command that carried a value, the reply ends
with a line asking you to delete your message yourself. A value sent through
Slack passes through Slack: where the instance has a public URL the setup
link is the more private route (see
`docs/agent-systems/credentials.md`).

The Slack bot renders a request only in the turn that opened it. It does not
post the later confirmation (connected, expired), and a request opened by a
scheduled or triggered turn does not appear here: `!auth` lists it.

## Notes

- Socket Mode avoids exposing a public Slack webhook URL, which matches self-hosted deployments.
- The bot handles both `message` and `app_mention` events because Slack workspaces can deliver mentions through either path.
- Duplicate Slack events are deduped by channel and timestamp.
- Slack posting is chunked below message limits and sent into Slack threads when available.
