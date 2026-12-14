# Microsoft Teams Bot

Nymeria's Microsoft Teams integration is an API-hosted Bot Framework webhook. It receives Teams message activities at `/integrations/teams/webhook`, resolves the Teams sender to a Nymeria account, streams the turn through the in-process agent, and replies through the Bot Connector REST API.

Each reply arrives in order as the turn runs: text the agent writes before a tool call is posted as its own message when that tool starts (so a long turn shows its progress), and the last text segment carries the tool-count footer. A failed mid-turn send is retried with the next segment rather than aborting the turn.

There is no standalone `run.py teams-bot` command and no Docker Compose bot service. The API service hosts the webhook.

## Setup

1. Create or register a Microsoft Teams bot in Azure/Bot Framework.
2. Set the bot messaging endpoint to:

   ```text
   https://<your-public-api-host>/integrations/teams/webhook
   ```

3. Enable Teams as a channel for the bot.
4. Configure `.env.docker`.
5. Link Teams users to Nymeria accounts before sending normal chat traffic.

## Environment

```bash
TEAMS_BOT_APP_ID=00000000-0000-0000-0000-000000000000
TEAMS_BOT_APP_PASSWORD=...
TEAMS_BOT_TENANT_ID=00000000-0000-0000-0000-000000000000
TEAMS_BOT_RESPOND_MODE=mention
TEAMS_BOT_VALIDATE_AUTH=true  # deprecated; validation is always enforced
TEAMS_BOT_SHOW_TOOL_EVENTS=false
```

`TEAMS_BOT_RESPOND_MODE=mention` means:

- Personal chats always respond.
- Group chats and channels respond to bot mentions.
- Thread replies continue when the bot is already participating in that Teams thread.

`TEAMS_BOT_RESPOND_MODE=all` makes group/channel conversations respond to every non-bot message the webhook receives. Use this only in controlled chats.

## Linking Users

Teams users must be linked to Nymeria accounts before agent traffic is accepted. Nymeria stores Teams identities as:

```text
<tenant_id>:<aad_object_id>
```

If an Azure AD object ID is unavailable in the activity, Nymeria falls back to the Teams user ID.

Example admin link:

```bash
python3 run.py users link-platform user@example.com teams tenant-id:aad-object-id
```

Self-service link codes also work. Issue a platform link code for provider `teams`, then DM the bot or mention it with:

```text
link <code>
```

The bot also accepts `link_<code>`.

## Thread Binding

Teams conversations can be bound to desktop-created Nymeria threads with chat-app bind codes:

```text
bind <code>
unbind
```

Bindings are scoped to the current conversation/thread. The bot checks thread-specific bindings first, then conversation-level bindings, then falls back to native Teams thread IDs.

## Native Thread IDs

| Teams context | Nymeria thread ID |
|---------------|-------------------|
| Personal chat | `teams_dm_<tenant>_<user>` |
| Group/channel conversation | `teams_<tenant>_<conversation>` |
| Teams thread/root reply | `teams_<tenant>_<conversation>_thread_<root_message_id>` |

Teams group/channel threads are treated as shared channels in Nymeria access control. Personal chats are per-user.

## Commands

Plain text commands handled by the Teams bot:

| Command | Description |
|---------|-------------|
| `link <code>` | Link the Teams user to a Nymeria account. |
| `bind <code>` | Bind the current Teams conversation to a Nymeria thread. |
| `unbind` | Remove the current Teams conversation binding. |
| `stop` | Abort the current Nymeria run for this Teams conversation. |

Any other accepted message starting with `/` is forwarded verbatim to the
backend slash-command registry (the same catalog desktop, mobile, the CLI,
Telegram, and Discord use) and the command's markdown result is sent back in
chat, so `/status`, `/todos list`, `/hooks history`, and every future registered
command work without bot changes. Per-surface menus and admin gating apply
(`surface="teams"`). Commands that execute as chat turns (`/skill`, `/kit`, `/continue`)
fall through to the normal chat path automatically. The local commands above
are matched first (with or without a leading `/`).

Other accepted messages are sent to Nymeria as chat turns.

### Credential requests

When the assistant needs a credential it opens a request, and the bot posts
it as a message of its own. What that message carries depends on where the
conversation is:

- In a personal (1:1) chat with the bot: a request to be finished by link
  shows the one-time setup link and when it expires; a request to be finished
  by command shows the exact line to send (`/auth set <code> <value>`) and
  says the value goes to the credential vault, not to the assistant; an OAuth
  request shows the sign-in link or the device code.
- In a channel or a group chat: none of that is posted. The bot says a
  request is open and asks you to message it privately and send `/auth`. A
  message that does not state its conversation type is shown the same way
  (the bot withholds the link and refuses `set`, `test` and `show`).
- In a personal chat bound to a thread from another app: the request arrives
  without a link, and the bot asks you to send `/auth` there to see it.

The commands are served by the passthrough above and never reach the model:

| Command | Description |
|---------|-------------|
| `/auth` | List the credential requests waiting on you. |
| `/auth show <code>` | Show one request with a fresh setup link or sign-in step. |
| `/auth set <code> <value>` | Supply the value (several fields: `name=value name2=value2`). |
| `/auth test <code> <value>` | Check a value against the provider without saving it. |
| `/auth deny <code>` | Decline the request. |

`set`, `test` and `show` only work in a personal chat with the bot; in a
channel or group chat they are refused and a typed value is reported as
exposed. A command's arguments are forwarded as typed (ordinary chat text is
tidied for reading, a command is not). Teams lets a bot delete only its own
messages: after a command that carried a value, the reply ends with a line
asking you to delete your message yourself. A value sent through Teams passes
through Teams: where the instance has a public URL the setup link is the more
private route (see `docs/agent-systems/credentials.md`).

The Teams bot renders a request only in the turn that opened it. It does not
post the later confirmation (connected, expired), and a request opened by a
scheduled or triggered turn does not appear here: `/auth` lists it.

## Notes

- Incoming Bot Framework bearer tokens are always validated. `TEAMS_BOT_VALIDATE_AUTH` is deprecated and ignored.
- Replies use the incoming activity's `serviceUrl`.
- Duplicate message activities are deduped by activity ID.
- Replies are chunked below 4000 characters.
