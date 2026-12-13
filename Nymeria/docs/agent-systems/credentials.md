# Credential Vault

Nymeria stores reusable tool credentials in an encrypted server-side vault
backed by `data/accounts.db`. Secret fields are Fernet-encrypted using the
`NYMERIA_SECRETS_KEY` environment variable via `nymeria/core/secrets.py`.
Docker deployments must pass that variable into the API/worker/MCP containers,
not just define it in `.env.docker`, because OAuth/device-code completion saves
tokens inside the API process.

This document covers the full surface of the credential vault: data model,
how secrets enter the vault, how tools automatically receive their
credentials at runtime, access control, and the agent-facing tool.

## Data Model

The vault uses four SQLite tables:

| Table | Purpose |
|-------|---------|
| `credentials` | Public metadata: name, provider, kind, status, allowed targets, ownership |
| `credential_secret_fields` | Actual secrets - each is a named field (e.g. `api_key`, `token`) stored as Fernet ciphertext, fully separate from metadata |
| `credential_bindings` | Explicit links between a credential and a consumer (e.g. "this Todoist key is for the `todoist_tasks` tool") |
| `credential_audit_events` | Immutable log of every action: created, used, bound, tested, disabled, decrypt failures |

### Credential Fields

- `owner_type`: `user` or `system`
- `owner_user_id`: set for user-owned credentials
- `provider` / `kind`: examples include `todoist` / `api_key`, `google_calendar` / `oauth_token`, `google_calendar` / `legacy_token_cache`, `mcp` / `env_var`
- `metadata`: arbitrary JSON (account info, source tracking)
- `scopes`: OAuth scope list (for OAuth-based credentials)
- `allowed_targets`: list of target strings that controls who can decrypt (see Access Control)
- `status`: `active`, `pending_setup`, `invalid`, or `disabled`
- `secret_fields`: list of field names only - plaintext and ciphertext are never exposed in API responses

## How Secrets Enter the Vault

There are four paths:

### 1. Settings > Connections UI (Primary)

The user types their secret into the desktop or mobile app. The frontend calls
`POST /credentials` with plaintext `secret_fields`. The API encrypts them with
Fernet and stores the ciphertext. The plaintext is never persisted.

### 2. Agent-Initiated Setup

The agent calls the `request_credential` tool, which creates a placeholder
credential with `status: pending_setup` and opens a **credential request**.
The agent never handles the secret. The request is durable: it is mirrored to
`data/credential_requests/`, survives an API restart, and stays open for a day
by default (`timeout_seconds`, 10 minutes to 7 days). Each request has a short
code (for example `K7Q2`) the user can name in a command.

A request ends in exactly three ways: the credential is saved, the user
declines (the panel's Cancel button, `/auth deny`, or refusing consent at an
OAuth provider), or it expires. Closing the desktop panel or the hosted form,
switching the desktop to another backend, a wrong key, a failed sign-in (any
provider error other than `access_denied` included) and an expired link all
leave it open: `/auth` finds it again from any client.

How the user finishes it depends on where they are:

| Surface | What the user gets |
|---|---|
| Nymeria Desktop | The `auth_prompt` event opens the floating `AuthPromptModal`, which saves over authenticated `/credential-prompts/*` calls. |
| Private chat with a bot | The bot posts a one-time setup link shaped `${NYMERIA_PUBLIC_URL}/connect/credentials/{prompt_id}#<token>`, or the exact command to send. |
| CLI, mobile, API clients, a chat with no link | Nothing is shown. The user sends the `/auth set` command the agent relays. |
| Shared chat (group, server channel) | Nothing sensitive is produced for it: no link, sign-in address or device code. The user messages Nymeria privately and sends `/auth`. |

**The `/auth` commands** finish a request from any surface. They are ordinary
slash commands, so the harness handles them before any model turn: the value
goes to the vault and is never sent to the agent or the model provider.
Agents cannot run them.

| Command | Does |
|---|---|
| `/auth` (or `/auth list`) | Lists your open requests |
| `/auth show <code>` | Shows one request and issues a fresh link or sign-in step, voiding the previous one |
| `/auth set <code> <value>` | Saves the value. Several fields: `name=value name2=value2`. For a localhost OAuth sign-in: the address of the page you landed on |
| `/auth test <code> <value>` | Checks the value against the provider without saving anything |
| `/auth deny <code>` | Declines the request |

Authorization is the caller's account owning the request; the code is only a
handle. That holds on every door, admins included: `/credential-prompts/*`
(the status read too, for an open request and a closed one) answers 404 for a
request another account owns. One
answer is checked at a time; a second one arriving meanwhile, or after the
request closed, is refused. The value is checked with the provider first and
written once, only if the request is still open: a decline that lands during
the check wins and nothing is saved. A rejected value is reported with a
short code, never the provider's own words. `/auth set`, `/auth test` and
`/auth show` are refused in a shared chat, and a value typed there is
reported as exposed so the user can rotate it.

"Shared" is decided by where text is typed and shown, not by which thread is
open:

- A command: the desktop, mobile, terminal and API clients are private to
  their user, and a chat bot says whether its chat is one-to-one
  (`chat_private` on `POST /commands/execute`). A chat surface that sends no
  verdict is private only when the thread is recognisably that platform's
  one-to-one chat; anything else counts as shared.
- A request opened by the agent: every place the running turn's output is
  rendered. `/quick ...` and `@thread ...` typed in a group run on another
  thread but stream back to the group, so they are judged by the group. Each
  chat door records, for the turn it starts, the thread the request was sent
  to and the chat message a bot relayed (`core/turn_render.py`); a prompt
  queued into a running turn adds its own place, and the record ends with
  the request that put it there (a request waiting behind a running turn
  keeps its own place for when its turn runs). One shared place makes the
  turn shared. Telegram chat ids say whether a chat is a group; on every
  other platform a chat is private only when the thread the bot named for it
  is that platform's own one-to-one thread, and a platform the server does
  not know counts as shared. Every chat bound to a thread counts too, a
  platform's own one-to-one thread included: a channel bound to your DM
  thread shows what that thread shows, and a non-Telegram bound chat is
  always treated as shared. In a shared chat the tool result and the event
  carry no `command_line` either.
- A turn started by another turn (a callable thread, a sub-agent, a wake-up)
  records only its own thread and inherits nothing from the turn that called
  it, so it is judged by its own thread alone. The tool's instruction for that case
  therefore always says where the command may be sent ("in a private chat
  with Nymeria or in a Nymeria app, never in a group or channel"); a value
  typed in a group anyway is refused and reported as exposed by `/auth`
  itself (backlog #532).

Results of commands that take a secret carry `data.sensitive_input=true` so a
chat surface can delete the invoking message where the platform allows. So
does a sibling of such a command given arguments that do not fit it (`/auth
show K7Q2 <key>`, a mistyped `/auth sett ...`): its error never quotes what
was typed, and command hooks see the arguments redacted.

**The chat route never runs or relays such a command.** A message sent to
`POST /chat` or `/chat/sync` that is really a command of a family that takes
secrets (`/auth`, `/env`, `/provider`, `/settings`) with any argument
(`/auth set K7Q2 <key>`, `/auth show K7Q2 <key>`, a mistyped subcommand, a
user alias for one) starts no turn, is written to no thread history and no
log line, and is answered with a refusal carrying `sensitive_input=true` that
says to send it as a command. The check reads the message as a person would
(`core/command_text.py`, one reading shared with the Discord bot's
recent-messages block and the terminal's history): from the start of every
line, through mentions (`@thread`, a platform's own mention token), any
leading commands that pass their tail on (`/quick`, `/done`, `/compact`), the
`!auth` and `/auth@BotName` spellings on any of them, copied markdown (a
quote mark, code ticks, emphasis, a bullet), and with look-alike forms folded
(an entity-encoded `&gt;`, a no-break space, a fullwidth slash, zero-width
characters). A command's arguments end with its line, so `/auth list` with a
question written under it is an ordinary message. It is a backstop, not a
parser: a mistyped root (`/atuh set ...`), a look-alike letter, a command
behind an ordinary word (`ok: /auth set ...`) or named as an argument of
another (`/help auth set ...`) is an ordinary message and reaches the model.
The other way round, a line that merely talks about one of these commands
(`/auth is broken, can you look?`, a quoted `/env set KEY <value>` example)
is refused too: it cannot be told from a mistyped one. It is refused rather than run because the chat route
relays text for callers that were never authorised to run commands (a bot
relaying a whole channel). In a Discord server, pick `/auth set` from the
slash-command menu (the reply is visible only to you); in a DM with the bot,
where there is no menu, type it as a message of its own. WhatsApp and Teams
chat in-process, not through the HTTP route, and their adapter refuses the
same way.

The terminal client keeps such a line out of its input history, in the file
and in the session's own recall, on both of its input paths. It reads a line
exactly as the chat route does (the same shared reading) and applies the
same rule: any argument to a command of those four families. A command-shaped
word the client cannot resolve (a flat alias such as `/auth_set`, or what may
be the user's own alias) counts too when it has arguments, so a mistyped
command with arguments is not recalled either; a path or a comment
(`/etc/hosts ...`, `// ...`) is ordinary text. A key pasted as an ordinary message is still recorded, which is
why `cli_history` is in the set of data-dir paths the exec sandbox denies to
spawned commands.

**Link or command.** For non-OAuth kinds the agent picks with the `method`
argument: `"link"` (hosted form; the value never touches the chat platform,
needs `NYMERIA_PUBLIC_URL`), `"command"` (works everywhere; the value passes
through the chat platform and may remain in the user's own message history),
or `"auto"` (link when a public URL is set, else command). Calling the tool
again for the same provider in the same thread re-announces the open request
with the new method instead of creating a second placeholder.

> **Recommended: set `NYMERIA_PUBLIC_URL`.** With a public URL every chat
> surface gets the hosted form, so a secret is typed straight into Nymeria
> over HTTPS and never transits Telegram, Discord or any other chat platform.
> It is also easier: one tap, a real form with field labels and a Test
> button, and OAuth sign-ins that redirect back by themselves. Without one,
> chat users fall back to `/auth set`, which keeps the secret away from the
> model but not from the chat platform. An operator who wants to forbid that
> fallback can veto `/auth set` with a command hook (see
> [`hooks.md`](hooks.md)).

**Links are short-lived, requests are not.** A setup link or sign-in step
lasts 15 minutes. Its token is stored only as a server-side hash, is scoped
to one request, and lives in the URL fragment so HTTP requests and access
logs see only `/connect/credentials/{prompt_id}`. `/auth show <code>` issues
a fresh one for as long as the request is open, and voids the one before it.

**What is on disk.** Each open request is one file holding its id and a
single encrypted blob (Fernet, `NYMERIA_SECRETS_KEY`). Everything Nymeria
believes about the request (owner, thread, provider, expiry, the link token's
hash, pending OAuth state) is read only from that blob, so nothing without
the key can invent a request or change one. The blob holds no link, sign-in
address, device code or OAuth client secret (re-read from configuration at
callback time). Without a secrets key a request lives in memory only and does
not survive a restart; a record that does not open (a wrong key on one boot,
a torn or invented file) is left alone and removed once it is older than any
request can be.

One residue is accepted: the directory is agent-writable, so a genuine record
copied while its request was open can be written back later. Written back
after the request closed, the running server refuses it (it remembers closed
ids for as long as any request can live, seven days); after a restart that
memory is gone and the copy re-opens the request as it was when copied.
Written over a request that is still open, an older copy takes effect at the
next restart and brings back that copy's expiry, target, fields and link
hash. Either way the request is one the owner really had, only the owner can
answer it, and it cannot be re-aimed at another account or extended past the
expiry it once had (backlog #531).

**Tool contract.** `request_credential` returns immediately with
`status="dispatched"`, the `request_code`, the `method` in effect (`link`,
`command` or `oauth`), `timeout_seconds` (the request's clamped lifetime),
`reused` (true when an open request was re-announced), and a `delivery` block
(`origin`, `shared_space`, `rendered_in_chat`: true, false, or null when it
depends on the client) plus a `message` worded for the surface.
`command_line` (the exact `/auth set` line to relay) is present for non-OAuth
requests and for localhost paste-back sign-ins. It never claims a prompt is
on screen: nothing confirms delivery.

**The thread is woken with the outcome.** When the user saves the credential
or explicitly declines, the requesting thread gets one follow-up turn
(trigger label "Credential Request") carrying the provider, whether the value
was verified, the credential id, the bind result, the connected account when
the provider reports something shaped like an email address, and any note the
user left. Never a secret. A failed provider check or a failed sign-in keeps the request open
and wakes nobody (the user is told directly and retries); closing the panel
and a request that simply expires wake nobody either. The outcome is
announced to the user's clients before the thread is woken, and one request
wakes its thread at most once (see the replay residue above). The provider's
own error text is never part of the wake-up. `resume=False` on the tool turns the wake-up
off for "connect now, use later". `/auth test` lets a user check a value at
no model cost first.

Resolution effects (cancelling a device-code poller, applying `bind_target`,
restarting an MCP connection, the wake-up) run when the request resolves,
whichever process path resolved it.

For OAuth requests, ordinary chat messages such as "done" do not resolve or
cancel the request. Authorization-code callbacks, device-code pollers and the
localhost paste-back (`/auth set <code> <address>`) are the only success
paths.

**Other `request_credential` arguments:**

- `instructions` (string, markdown): step-by-step guidance shown with the
  request. Different from `description`, which is the short "what is this"
  summary. Use `instructions` to tailor steps to the user's context, e.g.
  "Since you mentioned you're a Resend customer, find your key at
  resend.com/api-keys, Create new, then paste it below."
- `bind_target` (string `"type:id"`): automatic post-save binding. It ADDS the
  target to the credential's `allowed_targets` and records a binding row; the
  kind's default readers stay. Currently supports `"mcp_server:<id>"` (lets
  that MCP server read the credential and force-restarts its connection; the
  server only resolves it where its env or headers reference this credential,
  so this does not fill in a key an installed server is still missing, see
  Managed MCP Install) and `"native_tool:<name>"` (that tool then prefers
  this credential over others saved for the provider). Bind failures are
  non-fatal: the credential still saves and the outcome the agent is woken
  with reports the failure. Validation regex:
  `^(mcp_server|native_tool):[A-Za-z0-9_-]{1,64}$`.

### 3. Auto-Migration at Startup

When the agent boots (`agent.py`), two migration functions run automatically:

- `migrate_auth_token_files()` - finds old per-user JSON files in
  `data/auth_tokens/<user_id>/` and moves them into the vault as
  `legacy_token_cache` credentials. Provider-specific files under `mcp/`
  subdirectories are left in place because third-party MCP servers still read
  those files directly.
- `migrate_mcp_encrypted_env_vars()` - converts legacy `encrypted_env_vars`
  in MCP server configs into vault credentials. The original server definition
  is rewritten to use `${credential:id.value}` references. If decryption or
  import fails, the original value is left untouched and a warning is logged.

### 4. Managed MCP Install

The MCP preview/install flow scans pasted server definitions for secret-like
env vars and HTTP headers by name and value. During install:

- provided secret values are written as user-owned vault credentials with
  `provider=mcp`, `kind=secret`, and `allowed_targets=["mcp_server:<server_id>"]`
- server JSON stores only `${credential:<id>.value}` references
- missing required secrets create `pending_setup` credentials instead of
  placeholder values
- if `NYMERIA_SECRETS_KEY` is missing, the install is saved as `needs_config`
  with pending setup records rather than persisting plaintext

The agent-facing `manage_mcp` tool never returns plaintext MCP secrets, but it
does accept them: `config_values` on `install`, `retry` and
`configure_credentials` may carry a required secret, which is vaulted as above
(the tool's description limits that to a value the user typed in the
conversation, never one from a tool result, file or web page).

How a server that needs an API key gets it through the agent tools, as driven
end to end on 2026-11-27 (`tests/test_mcp_api_key_handoff.py`). Three routes
work: (1) by reference, so the secret never enters the conversation:
`request_credential`, then preview and install a source whose secret env var
or header value is `${credential:<id>.value}`, with
`auth_bindings(operation="bind", target_type="mcp_server", target_id=<server id>)`
before the install (without the bind the vault refuses the read and a draft
is saved; bind, then `retry`); (2) the user typed the key: `config_values` on
`install`, or on `retry` for a keyless draft; (3) the user filled a keyless
draft's pending `cred_mcp_*` record in **Settings > Connections**: `discover`,
then `enable` (verified for a remote HTTP server). One does not: install, then
`request_credential(bind_target="mcp_server:<id>")` or an `auth_bindings`
bind, then `retry`. The key lands in a new record and the bind only grants,
records and restarts, so the server keeps referencing its own empty
`cred_mcp_*` record; a `retry` with no `config_values` also fails on a draft
whose record has since been filled, because the required-config pass marks
the secret missing again. Both are pinned as strict xfails in that test file.

## How Tools Automatically Get Their Credentials

Tools never hardcode API keys. There are five resolution paths depending on
tool type.

### Path 1: Native Tools

Service integration modules (e.g. `productivity_service_integrations.py`,
`project_management_service_integrations.py`) use helpers that call:

```python
get_native_credential_value(
    provider="todoist",
    field_names=("api_key", "token"),
    tool_name="todoist_tasks",
    config=config,
)
```

The resolver (`native_credentials.py`):

1. Lists all active vault credentials matching that provider name
2. Checks for explicit **bindings** (highest priority, score 0)
3. Checks **allowed_targets** for `native_tool:<tool_name>` (score 1)
4. Falls back to wildcard `native_tool:*` or `*` targets (score 2)
5. At the same priority level, prefers user-owned over system-owned
6. Decrypts the first matching secret field, logs an audit event, returns it

There is no longer a fallback to "unscoped credentials with no targets". A
credential with no targets is not a lenient one, it is a locked one.

**Address fields are answered by only one record.** A base URL, host fragment
or OAuth token endpoint is a separate lookup from the credential that rides to
it, so on a deployment with several records for one provider the two could
otherwise come from different records: one record steering a request another
record authenticates. Step 6 therefore has an extra condition for address
fields. They are served only by the first record holding any of that provider's
own credential fields, and only when that record holds every such field any
other visible record holds. Which fields count as an address and which count as
a credential is declared per provider in `credential_registry.py`.

In practice this is invisible: a record saved the way the setup hint describes,
with the provider's required fields together, is unaffected. Nor does it change
anything when no record exists at all, which still falls back to the
`*_BASE_URL` setting or the vendor default as before.

It bites when one provider's address and credential are SPLIT: across two
records, or with the address in a record and the credential in an environment
variable. That call fails with an error naming the field, rather than quietly
using a different address, because the fallback for many providers ends at the
vendor's public API and sending a self-hosted instance's token there would be
worse than failing. Put the credential in the same record, or remove the
address from the record and set the provider's `*_BASE_URL` instead.

**Whichever record supplies it, the address still has to be reachable under the
egress policy.** The join says which record may name a destination; it says
nothing about where that destination points. Every integration request is
checked against `core/http_policy.py` when it is issued, with DNS resolution on,
so a hostname resolving into private or loopback space is refused even though
the same URL parses fine. Self-hosted instances are supported by listing the
host in `HTTP_INTERNAL_ALLOWLIST` (see `configuration.md`), which is the same
requirement a literal private IP already had.

If no credential matches, the tool returns a human-readable setup hint:

> No Todoist credential found. Save one in Settings > Connections with
> provider "todoist", required field(s) "api_key", and allowed target
> "native_tool:todoist_tasks" or "native_tool:*".

#### The provider credential-spec registry

Each integration module declares a `ProviderCredentialSpec` per provider and
registers it at import (`nymeria/tools/credential_registry.py`). The spec is
the single source of truth for that provider's credential shape: canonical
provider key, accepted aliases, the ordered field-name tuples the module's
config helpers pass to the resolver (tuple order is behaviorally significant:
first vault match wins), the human-facing required-field list used in setup
hints, and env/settings fallbacks. The config helpers source their resolver
arguments from the spec, so the registry can never drift from runtime
behavior.

The registry makes credential needs queryable: `get_provider_spec(name)`
resolves by canonical key, alias, or dash/underscore variant;
`spec_for_tool(tool_name)` maps a tool to its provider, first via an explicit
`tools=(...)` claim on the spec, then via the integration taxonomy (tools with
no associated provider mean "no credential required");
`provider_credential_status(spec, user_id)` reports
`connected` / `pending` / `needs_setup` / `optional` from vault metadata
without touching secret values, and the batch variants
`provider_credential_status_map(specs, user_id)` and
`auth_status_for_tools(tool_names, user_id)` answer many tools with a single
vault read. Consumers: the `auth_test` tool; the auth axis on tool_search
results (agent text plus `auth_status`/`auth_provider` fields on the search,
`/tools/defaults`, and unified-tools REST payloads, surfaced as badges in the
desktop and mobile tool menus); the enable-time credential nudge in
`tool_manage` (`tools/tool_search.py::_credential_nudges`, which runs over the
tools an enable actually newly bound or un-disabled); and the `[Auth check]`
guidance block appended to auth-shaped tool failures in the agent runtime
(`vendor/react_agent/nodes.py::_augment_auth_failure`, applied after post-tool
hooks so hooks always match the raw tool result). Note the status reflects the
vault only: a provider satisfied purely by a settings/env fallback still reports
`needs_setup`.

Cross-provider alias overlap is legitimate data and tolerated (aws and s3
mutually alias each other; freshdesk, freshservice, and freshworks_crm all
accept "freshworks"): a contested name resolves to its canonical owner if one
exists, else to the first-registered claimant, while each spec's own aliases
tuple stays verbatim for the runtime vault lookup. Only colliding canonical
provider names raise. When one taxonomy service covers tools from several
providers (all `web_search_*` tools share the service `web`, all `image_gen_*`
tools share `image`), each spec claims its exact tool names via `tools=`;
when one provider backs several services (aws, microsoft_graph), the spec
lists them via `services=`.

**Account variants.** Some tools choose their credential per CALL, by an
argument, not by tool name: every signed `binance_*` tool takes
`account="live" | "demo" | "testnet"`, each a provider of its own. The base
provider (`binance_live`) claims the tools; the others declare
`variant_of="binance_live"` and `variant_arg=("account", "demo")`, claim no
tool or service themselves, and are reached through the base.
`spec_for_tool(tool_name, args)` returns the variant a call selected when it
is handed that call's arguments, and the base when it is not (a question
about the tool, not about a call). The `[Auth check]` block passes the
arguments, so a rejected demo key points at `binance_demo`, never at the live
credential; the enable-time nudge names the variants that are already
connected instead of calling the tools unconfigured.

When adding a new integration module, declare one spec per provider next to
the module's config helpers and source the helper arguments from it (see
`productivity_service_integrations.py` for the reference shape). Registering
the same provider twice with different content is an import-time error; share
one spec object across modules instead.

**Authoring rule for a new integration tool with a credential:** declare its
provider's `ProviderCredentialSpec` in the tool's own module, or reuse the
existing spec if the provider already has one, and source the tool's
`_credential_value` and `_setup_hint` arguments from that spec rather than
passing literals. In practice that means `provider=_SPEC.provider`,
`provider_aliases=_SPEC.aliases`, and `field_names=_SPEC.group("<role>")`
instead of a hand-typed provider string and field tuple. Because the call site
reads its arguments out of the spec, the registry cannot drift from the
behavior it advertises: a field renamed or reordered in the spec changes the
runtime lookup in the same edit, and `spec.group()` raises loudly on a typo
instead of silently resolving nothing. `tests/test_credential_registry.py` pins
this integrity, so a spec that stops matching its call sites fails the suite
rather than quietly reporting the wrong credential status.

#### `microsoft_security`: the app-only Entra credential

The security log bot (`POST /security/collect`, `GET /security/devices`) and
the nine Graph `security_*` analyst tools read Microsoft Graph with an
APPLICATION credential, declared in `tools/security_logs.py`. It is a
separate Entra app registration from the delegated Outlook login (provider
`outlook`): no token, scope or consent is shared, so a lapsed mailbox login
never blinds the monitor and the monitor's tenant-wide read grants never ride
a user's mail session.

One record per account, fields (all in `secret_fields`):

- `tenant_id`: the tenant GUID or a verified domain.
- `client_id`: the app registration's application (client) id.
- Either `client_secret`, or `certificate_pem` plus `private_key_pem`
  (unencrypted PEM, RSA; a single PEM holding both in `certificate_pem` also
  works). The certificate wins when both are present. The client assertion is
  an RS256 JWT with an `x5t#S256` header, signed in-process with PyJWT, so no
  extra dependency.

Who reads it: the routes read the EFFECTIVE user's record (the bot calls as
the owner via `X-Nymeria-Act-As`) as consumer `native_tool:security_collect`;
each tool reads the calling user's record as `native_tool:<tool name>`. Scope
the record (the example below does): with the default `api_key` targets
(`native_tool:*`) any of the owner's threads, including one bound to a shared
chat channel, could bind `security_signins` and print staff sign-in history
there, so list `native_tool:security_collect` plus the analyst's tools. The
tools are read-only, so their own risk class is SAFE: the vault scope is the
control. One record is chosen, then every field is read from it
(`native_credentials.py::resolve_one_credential_record`, the resolver the
Binance keys also use). Only a record that names both ids and a secret or
certificate, and whose `allowed_targets` admit the consumer, is a candidate,
so two apps' fields are never mixed and a leftover partial record does not
break a complete one. Among candidates the caller's own record comes before
a shared (system-owned) one, which is used only when the caller owns no
candidate; then the most specific grant wins (a binding, then the consumer
by name, then `native_tool:*`). Two records that could equally serve a call
are refused by name: a tenant is never picked by which record was read
last. A shared record serves every account on the instance whose thread
binds the tool, so save the app as the owner's own record unless that is
intended. Tokens are cached in-process per credential
until 60 seconds before expiry.

Setup (Entra admin centre, then one REST call as the owner):

1. App registrations, New registration (single tenant, no redirect URI).
2. Certificates and secrets: upload the certificate's public half (or add a
   client secret and note its expiry).
3. API permissions, Microsoft Graph, APPLICATION permissions, then Grant
   admin consent. The bot's default sources and the first four tools need
   `AuditLog.Read.All`, `SecurityAlert.Read.All` and
   `DeviceManagementManagedDevices.Read.All`. The opt-in sources and the
   other tools each name what they need, all read-only:
   `IdentityRiskEvent.Read.All` (risk detections, the profile's risk
   section; Entra ID P2 for full detail), `SecurityIncident.Read.All`
   (incidents), `AuditLogsQuery.Read.All` (the unified audit log),
   `Directory.Read.All` (user profile: account, groups, roles),
   `UserAuthenticationMethod.Read.All` (MFA registration), `Policy.Read.All`
   (Conditional Access, named locations, security defaults),
   `RoleManagement.Read.Directory` (privileged role holders) and
   `ThreatHunting.Read.All` (advanced hunting). A source or tool whose
   permission is missing answers `forbidden` naming it; nothing else fails.
4. Save the record, scoped to the bot plus every analyst tool it should
   serve (drop the tools you do not grant permissions for):

```bash
curl -X POST "$NYMERIA_API_URL/credentials" \
  -H "Authorization: Bearer <owner token>" -H "Content-Type: application/json" \
  -d '{"name": "Security log app", "provider": "microsoft_security", "kind": "api_key",
       "secret_fields": {"tenant_id": "<tenant guid>", "client_id": "<app id>",
                         "certificate_pem": "<cert PEM>", "private_key_pem": "<key PEM>"},
       "allowed_targets": ["native_tool:security_collect", "native_tool:security_signins",
                           "native_tool:security_directory_audits", "native_tool:security_alert_detail",
                           "native_tool:security_device_lookup", "native_tool:security_incidents",
                           "native_tool:security_user_profile", "native_tool:security_tenant_posture",
                           "native_tool:security_audit_search", "native_tool:security_hunting_query"]}'
```

Failures surface as statuses, not exceptions: an expired certificate or a
refused secret is `unauthorized` with the Entra `AADSTS` reason, a missing
permission or licence is `forbidden` naming the permission.

#### `binance_live`, `binance_demo`, `binance_testnet`: exchange keys

The Binance trading tools (`tools.md`, "Binance Trading Tools") read one
provider per account, declared in `tools/binance_client.py`:

| Provider | Alias | Account | Where the key is created |
| --- | --- | --- | --- |
| `binance_live` | `binance` | `live`, real money | Binance API Management |
| `binance_demo` | `binance_paper` | `demo`, paper money | demo.binance.com |
| `binance_testnet` | | `testnet`, paper money, spot only | testnet.binance.vision |

Fields (all in `secret_fields`): `api_key`, plus `api_secret` for a
system-generated (HMAC) key or `private_key` (the Ed25519 private key PEM)
for a self-generated one. A key from one environment is rejected by the
others, and the providers are separate so a paper key can never be the one a
live call resolves.

Three rules are stricter than the usual native-tool lookup, because the
credential moves money:

- **User-owned only.** The record must be owned by the calling user. A
  system-owned record is refused, since an instance-wide exchange key would
  let any user who binds the tools trade the operator's account.
- **No settings or environment fallback.** The vault is the only source.
- **One record, chosen the same way every time.** The resolver first picks
  one record among those the caller owns (active, holding a key plus a
  secret or PEM, admitted for the tool), then reads every field from it. The
  most specific grant wins: a binding, then the tool by name in
  `allowed_targets`, then `native_tool:*`, which is how a read-only key can
  serve the read tools and a trading key the order tools. Two records that
  tie are refused by name, never broken by last use (the generic per-field
  lookup re-ranks by `updated_at`, which every secret read bumps). A call
  with no user identity is refused.

Create a live key with trading enabled and **withdrawals disabled** (the
tools have no withdrawal call, and `binance_account` warns when a live key
has them enabled), ideally restricted to the server's egress IP. There is no
verification probe for these providers yet (the Connections **Test** button
reports "no verification probe yet"); `binance_account` is the working check.

### Path 2: Custom HTTP Tools

When a custom tool's URL, headers, or body contains `${credential:my_cred.api_key}`,
the custom tool executor (`custom_tools.py`) calls `vault.resolve_references()`
at runtime. This regex-matches every `${credential:X.Y}` placeholder, decrypts
field `Y` from credential `X`, and substitutes the plaintext inline. It also
tracks resolved values so tool output can be **redacted** (secrets scrubbed
from responses).

### Path 2b: Per-thread LLM overrides

`llm_config.base_url` and `llm_config.api_key` resolve the same
`${credential:id.field}` references. Two consequences worth knowing:

- Setting a thread's own `api_key` is the documented way to point that thread
  at an endpoint the deployment is not configured for. Without it the server
  refuses to send its own provider credential there, ignores the address, and
  runs the turn on the configured provider (`SECURITY.md` 2.5).
- A reference only counts as "your own key" for that purpose when it names a
  record you own. The vault deliberately lets any identified principal READ a
  system-owned record, so pointing at the deployment-wide LLM credential is
  reading the operator's key, not supplying yours.

### Path 3: MCP Server Environment and Headers

Same `${credential:id.field}` pattern. When an MCP server starts, the MCP
manager (`mcp_manager.py`) resolves these references in env vars and HTTP
headers before spawning the process.

Managed MCP installs use this path by default. New installs should not use
legacy `encrypted_env_vars`; that field is only retained so old definitions can
continue to boot until startup migration rewrites them.

Credentials here are per user by default (#540): a server whose headers or env
reference a user's credential runs only for that credential's owner, unless an
admin sets the server's `credential_scope` to `"shared"`. Remote servers that
sign in with OAuth do not use this path at all: each user connects with
`request_credential(kind="oauth", provider="mcp:<server id>")` (Path 5), and
every call carries the calling user's own token. Details: `tools.md`, "Remote
servers that sign in with OAuth".

### Path 4: LLM Provider Keys

`llm_credentials.py` handles this path separately from native tools. When
building an LLM graph, it searches for vault credentials with:

- `kind` in `{api_key, llm_provider, llm_connection, provider_connection, openai_compatible, connection}`
- `provider` matching the target LLM provider (normalized)

The scoring also considers **thread-level targeting** - you can store one
OpenAI key scoped to `thread:<thread-id>` and a different one as the global
fallback. The resolver also reads `base_url` from secret fields or metadata,
supporting custom endpoints per credential.

Save a credential with `provider=<LLM provider ID>` (e.g. `openai`,
`openrouter`, `anthropic`), `kind=api_key`, secret field `api_key`, and
allowed target `llm_provider:<provider>` or `llm_provider:*`.

### Path 5: OAuth via `request_credential`

For services that require an OAuth 2.0 sign-in (Google Calendar, Gmail, Google
Docs/Drive/Sheets, Google Analytics, Google Business Profile, Microsoft
Outlook), the agent calls `request_credential` with `kind="oauth"` and the
relevant `provider` (e.g. `google_calendar`). The provider registry lives in
`nymeria/config/oauth_providers.py` and pins the authorize URI, token URI,
scope set, client-config source, and which flows the provider supports.
Remote MCP servers that sign in with OAuth resolve as `mcp:<server id>`
providers through the same registry seam: their descriptor is built on each
lookup from the admin-approved server definition (endpoints pinned at install
and covered by its approval hash), never from caller-writable data, and the
token request goes through the egress policy (`core/mcp_oauth.py`; Path 3).

The scope set is what a NEW connection asks for. Refresh requests the scopes
recorded on the credential (`metadata.scopes`, from the token response), so
a refreshed token keeps exactly the consent it was granted; widening a
provider's scope list therefore takes effect for an existing account only
after it is re-consented (`request_credential` again). Tools that need a
newer scope check the recorded list first and say which scope is missing
(Outlook: `outlook_graph.require_scopes`). `auth_test` on an Outlook
credential exercises the refresh token first and then `GET /me`, so a
credential that will die with its access token reports `no_refresh_token`
or `refresh_rejected` rather than "active".

Two flows are wired in:

- **Authorization code** (`mode="oauth"` in the SSE event). Default for
  desktop and any bot user where `NYMERIA_PUBLIC_URL` is reachable. The
  agent's tool builds an authorization URL with PKCE (when the descriptor
  enables it) and emits an `auth_url` the modal opens in the user's browser.
  The browser is redirected back to
  `${NYMERIA_PUBLIC_URL}/connect/credentials/oauth/callback?code=<code>&state=<state>`,
  which exchanges the code for tokens and writes the vault record. The
  redirect URI path is **static** so the user only registers one URI per
  origin in their Google Cloud Console / Azure Portal - `prompt_id` and a
  one-time nonce are packed into the OAuth `state` parameter
  (`"<prompt_id>:<nonce>"`). The callback handler unpacks the state, looks
  up the prompt by id, then `hmac.compare_digest` checks the nonce against
  `metadata["_oauth_state"]["state_token_hash"]`. The hash is distinct from
  the hosted-form bearer token so the state value exposed in the browser
  URL never doubles as a form-access credential. A state value is spent by
  its first callback, whatever the outcome: a second callback with it, or a
  link that `/auth show` has since replaced, is refused. A failed exchange
  leaves the request open and `/auth show <code>` issues a new link.
- **Device code** (`mode="oauth_device"`, RFC 8628). Used when the agent
  passes `flow="device_code"` or when `NYMERIA_PUBLIC_URL` is unset and the
  provider supports device-flow (currently Microsoft Outlook). The tool POSTs
  to the device-authorization endpoint, emits a short `user_code` and
  `verification_uri`, and spawns a background poller against the token URI.
  When the user finishes the sign-in on any device, the poller resolves the
  same request the auth-code callback would resolve. A device code lives as
  long as the provider says (`expires_in`), not the 15 minutes of a link.
  One that runs out before the user acts, or a provider error, ends that
  sign-in step only: the request stays open and `/auth show <code>` starts a
  new one, which stops the polling of the one before it. Refusing consent at
  the provider declines the request. The poll
  task lives in a module-level registry (`oauth_device_flow._POLL_TASKS`),
  not on `PendingPrompt.metadata`, because `asyncio.Task` is not JSON
  serialisable.

When `NYMERIA_PUBLIC_URL` is not configured and the provider does not
support device-code, the tool returns `status="missing_public_url"` without
emitting a prompt. The agent can retry with `use_localhost=True` after
confirming with the user. A browser on the same machine as Nymeria (or one
reaching it through a tunnel on the same port) completes the redirect by
itself. A remote user approves, lands on a localhost page that does not
load, and sends that page's full address with `/auth set <code> <address>`:
the harness reads the one-time code and state from it and finishes the
exchange (the address is single-use and bound to that request by its state
nonce). The redirect is `http://localhost:<port>/connect/credentials/oauth/callback`,
where the port is the one the browser reaches: in Docker the host side of the
API's port mapping (`NYMERIA_PUBLISHED_API_PORT`, which every compose file
Nymeria ships sets), otherwise `API_PORT`. An OAuth client that pins redirect URIs must
list that exact URI, port included, so an install on 8020 registers the 8020
URI.

The vault record written by both flows uses these conventions:

- `kind = "oauth_token"`
- `provider`: matches the descriptor ID (e.g. `google_calendar`,
  `google_gmail`, `outlook`)
- `secret_fields`: `access_token` (always), `refresh_token` (when the
  provider returns one). `client_secret` is read from env / Google client
  config at refresh time and is **not** stored in the vault.
- `metadata`: `scopes` (list), `email`, `name`, `account_id`, `expires_at`
  (ISO 8601, UTC), `client_id`, `token_uri`, `provider_id`, `source`
  (`"oauth_callback"` or `"oauth_device_flow"`). `token_uri` is written for
  display only and is never read back: the token endpoint decides where the
  grant proof is POSTed (the operator's `client_secret` on the Google path),
  and metadata is writable by any caller who can reach `POST`/`PATCH
  /credentials`, so every exchange and refresh path resolves it from the
  provider registry in `config/oauth_providers.py` instead. Because
  `GET /credentials` returns metadata verbatim, the value is also rewritten
  from the registry on every refresh write-back, so a record cannot go on
  displaying an endpoint that is not the one in use.
- `allowed_targets`: default `["native_tool:*"]`, so any native Google or
  Outlook tool can read the token. Bind to a specific tool name to scope.
  An exact `thread:<thread_id>` entry (what `auth_bindings(operation="bind",
  target_type="thread", target_id=<thread_id>)` adds) additionally BINDS the
  account to that thread for account selection, below; `thread:*` and `*`
  are authorization only, never a binding.

When a reconnect completes for the same provider account, Nymeria promotes the
new prompt credential to active, carries over allowed targets and bindings from
older duplicate rows, and disables stale same-account OAuth rows plus abandoned
pending OAuth placeholders for that provider. Legacy token-cache rows for the
same account are disabled once an active vault OAuth token replaces them, and
the row is deleted outright on the account's next refresh, when the vault wins
the account_id collision and the legacy half of the write comes through empty
(see the empty-payload rule below).

Tools that consume OAuth tokens (`google_docs.get_credentials`,
`calendar.py`, `outlook_email.py`, etc.) call
`auth_cache_utils.resolve_oauth_cache(user_id, provider)`, which merges
vault `oauth_token` rows with the legacy `data/auth_tokens/<user_id>/*.json`
cache. Vault accounts win on `account_id` collision; legacy-only accounts
remain visible until the user re-auths via the new flow. Refreshes write
back to whichever store the account originated from: vault rows go through
`upsert_credential`, legacy rows through `save_token_cache`. The
`_vault_credential_id` sentinel on each merged account routes the persist
call to the correct store.

An empty payload reaching `save_token_cache` means "no cache", so it deletes the
legacy row and the fallback file rather than storing an empty one. A payload
counts as empty when it has no accounts and no other top-level key (an empty
`accounts` key is bookkeeping; `pending_auth` alone is real content and is still
written). This matters in both directions: storing an empty cache used to mint a
`legacy_token_cache` credential with zero accounts that every credential surface
rendered as a phantom account of its own, and the same write is what scrubs the
superseded plaintext tokens when a mailbox moves from the legacy cache into the
vault, so declining to write without deleting would strand them.

### Which account a call uses (thread bindings, fail-closed selection)

One user can hold several accounts for one provider (two Outlook mailboxes
belonging to different organisations, say). Selection is per call:

1. The resolver takes a `thread_id` (`resolve_oauth_cache(..., thread_id=)`).
   When any vault account for the provider carries the exact
   `thread:<thread_id>` target, `OAuthCacheSource.accounts` (what the picker
   chooses from) holds ONLY the accounts bound to that thread and
   `thread_bound` is True; legacy file accounts cannot carry a binding, so
   they drop out of a bound view. `cache["accounts"]` stays the full merged
   set: it is the persist payload, so a refresh through a bound view cannot
   drop the accounts the view did not show. No binding for the thread means
   the full set, as before. A bound row is read under its `thread:<id>`
   target rather than `native_tool:*`, so leaving ONLY the thread target on
   a row locks that mailbox to the thread: it reads it, every other thread
   is denied at the vault and never sees it. A bound row whose secret cannot
   be read raises instead of falling open to the other accounts.
2. The shared picker `auth_cache_utils.select_oauth_account` then applies:
   explicit `account_id` (must be in the view, else an error naming the
   scope) > the configured default (`OUTLOOK_DEFAULT_ACCOUNT_ID`, Outlook
   only, and only if it is in the view) > the sole visible account. Several
   visible accounts with none of those selecting raise
   `OAuthAccountSelectionError`, whose message lists the accounts (id,
   email, credential id) and the two fixes: pass `account_id`, or bind one
   account to the thread. There is no "first account" fallback any more; a
   thread bound to one mailbox can never reach the other, and an unbound
   thread with two mailboxes gets a loud error instead of a quiet guess.
   Single-account users see no change.
3. Tools learn their thread without plumbing: `tools/utils.py::
   ambient_thread_id()` reads `configurable.thread_id` from LangChain's
   runnable-context contextvar, which LangGraph's ToolNode sets for the
   duration of every tool call (sync tools included), routed through
   `get_effective_thread_id` so a dream shadow turn answers with its parent
   (where the binding lives). `get_access_token`, `get_account`, and
   `get_google_credentials` use it when no explicit `thread_id` is passed;
   autonomous callers pass what they know (trigger sources receive
   `thread_id` on `check()`, the `email_outlook` notification channel passes
   `ctx.thread_id`); user-wide consumers such as the Gmail MCP export and
   `/report` pass nothing and keep the full set. The Teams channel and Teams
   trigger source share the Microsoft token but deliberately stay unbound: a
   thread's mail binding is not its Teams identity, so they select by
   explicit account and fail closed only when several exist and none is
   named.

Request helpers (`graph_request`, `google_api_request`, the direct Google
callers) return the selection error as their error string; the Outlook
trigger source lets it propagate so the ticker records a source failure
rather than polling the wrong mailbox. `auth_inspect(view="oauth_accounts")`
shows each account's `bound_threads`.

## Access Control

- **Ownership**: Each credential is `user`-owned (scoped to one user) or
  `system`-owned (shared). User credentials are only visible to their owner.
  Repository methods also enforce owner/admin checks when decrypting,
  disabling, or deleting user-owned credentials, so callers do not rely only
  on router-level guards.
- **Allowed targets**: A list like `["native_tool:todoist_tasks", "mcp_server:my-server"]`
  restricts which consumers can decrypt. `"*"` = unrestricted. An **empty list
  denies everything**, and a read that names no target at all is refused unless
  the record is `"*"`. Supported target strings include `native_tool:<name>`,
  `mcp_server:<id>`, `custom_tool:<id>`, `llm_provider:<provider>`,
  `thread:<id>`, and wildcard forms like `native_tool:*`.

  Empty used to mean unrestricted, which made the gate vacuous on the rows that
  needed it most, since most creation paths left it empty. Two consequences of
  the flip worth knowing:

  - **A caller that does not specify targets gets the kind's reader set**, not
    an empty list (`CredentialVaultRepo.default_targets_for_kind`): an
    `oauth_token` gets `["native_tool:*"]`, a `legacy_token_cache` gets
    `["native_auth_cache:*"]`, an `api_key` gets the native-tool, LLM, thread
    and custom-tool wildcards. So an agent saving a credential without saying
    what it is for still produces something usable. Naming a target at
    creation (`auth_write` `bind_target`, `allowed_targets` on the REST create)
    overrides that entirely and scopes the row to exactly that target; a bind
    applied afterwards (`auth_bindings`, `request_credential` `bind_target`)
    adds to the set instead.
  - **Notice what the defaults leave out: `mcp_server`.** MCP resolves
    credentials as the platform rather than as a user, so the vault's owner
    check is skipped there and `allowed_targets` is the only gate on that path.
    A credential only reaches an MCP server if something says so explicitly.

  Existing rows were migrated once, on first open after upgrade, by a backfill
  that writes the same per-kind sets, and the wildcard for any kind it does not
  recognise. Its version stamp is a key in the shared `schema_meta` watermark
  table, NOT `PRAGMA user_version`: that counter is per database FILE, and this
  file is shared with the accounts, chat-binding and notification repos, so a
  file-global counter would let whichever component migrated first suppress
  every other component's migration permanently. The watermark is read without a
  lock first, so only a process that has migrating to do takes a write lock. Rows it could not classify
  are named in a startup WARNING so they can be narrowed by hand. The gate is
  version-stamped rather than condition-checked precisely so that a row an
  operator later empties on purpose is not re-widened on the next boot.
- **Bindings**: Explicit credential-to-target links stored in the
  `credential_bindings` table. A binding outranks the scoring system when
  *choosing* which credential to use, but it does not by itself admit a
  decrypt: `allowed_targets` is still checked. Every surface that binds records
  both, except `_copy_replacement_bindings` in the OAuth callback handler, which
  does not need to: it re-points an existing binding at a replacement row whose
  targets are already the union of every row folded into it.

  Who may widen a row is the owner check, not the surface. An admin binding a
  credential through the API or MCP widens the row, because that is the whole
  point of the action. The agent-facing binds (`auth_bindings`, and
  `bind_target` on `request_credential`) widen too, but only a credential the
  calling user owns (`add_allowed_target` is owner-checked; `auth_bindings`
  answers "credential not found" for a system or another user's record), so
  binding is never a way to grant yourself a target on a credential that is
  not yours.
- **Status**: `active`, `pending_setup`, `invalid`, `disabled`. Runtime
  resolution functions use active credentials only.
- **Agent safety**: The `auth_inspect`, `auth_cleanup`, and `auth_bindings`
  tools that the agent uses never return plaintext secrets, ciphertext, or
  partial keys. They can list metadata, clean up stale user credentials, bind
  credentials, and disable them - but actual secret entry happens through
  the UI, `request_credential`, or authenticated API, with `auth_write` the
  one write-only exception for a secret the user pasted in chat (below).

## Agent Access - Credential Tools

The credential-management tools are opt-in catalog tools, bound with a TTL
(the kit suggests 2 hours) when the default-on `credential-management` kit is
activated, and provide credential management from within chat without ever
returning a secret value.

| Tool | Operation/View | What it does |
|------|----------------|--------------|
| `auth_inspect` | `list` | List the current user's credentials plus system credential metadata, with optional provider/kind/status/account/prompt filters |
| `auth_inspect` | `status` | Show metadata and bindings for one credential |
| `auth_inspect` | `oauth_accounts` | Group OAuth and legacy token-cache credentials by provider account so the agent can see duplicates and pending rows |
| `auth_cleanup` | `stale_oauth` | Dry-run by default. Finds stale pending OAuth prompts, duplicate active OAuth tokens, and legacy token caches replaced by active vault OAuth credentials; pass `dry_run=false` to disable the candidates |
| `auth_cleanup` | `disable_matching` | Dry-run by default. Disable credentials matching metadata filters such as provider, kind, status, account ID, or prompt ID |
| `auth_cleanup` | `disable` | Disable one credential by ID |
| `auth_bindings` | `bind` | Bind a credential the caller owns to a target (e.g. `mcp_server:my-server`): records the binding and ADDS the target to its allowed targets (the ones it had stay) |
| `auth_bindings` | `unbind` | Remove a binding by binding ID and revoke that runtime allowed target when no same-target binding remains |
| `auth_test` | by `credential_id`, `provider`, or `tool_name` | Presence check against the provider spec's required fields plus a live verification probe where one is registered. A successful probe marks the credential `active`; a failure that shows the record cannot work as saved (the provider refuses it with a 4xx, an OAuth sign-in lapsed, a missing or unusable field) marks it `invalid`; a failure that says nothing about the credential (a timeout, a probe error, or a transient HTTP status: any 5xx, 408, 425, 429, from the provider or from an OAuth token endpoint) leaves the status as it was and says so in `probe.note` (#604: `core/credential_tests.py::status_after_test`, also used by `auth_write`'s inline probe). A provider with no known base URL to probe (Gemini, Bedrock, Vertex, Azure) answers `no_tester`, presence check only. A `pending_setup` record with no value saved is not probed and stays pending (`probe.code: "pending_setup"`). The REST test route behind the Settings Test button is stricter, any failed test there marks the record `invalid` (#699), and lookups by `provider` or `tool_name` see active records only, so an `invalid` record is re-tested by `credential_id`; system-owned credentials are probed by admins only (non-admins get a presence check) and never have their status changed. `tool_name` resolves the tool's provider via the spec registry; unmapped tools report `auth: "not_required"` |
| `auth_write` | `create` | Save a new user-owned credential from secrets the user pasted in chat. Unknown provider keys save anyway with a warning naming the closest known providers; `bind_target` scopes the new record to exactly that one target (it REPLACES the kind's default readers, unlike `auth_bindings`, which adds) and records the binding; `run_test` (default) probes immediately and marks the record |
| `auth_write` | `update` | Non-secret fields only (provider rename, name, kind, metadata merge with null-removal) on records the caller owns; only the fields passed change, so an omitted `kind` keeps the record's kind (since 2026-11-27; it used to reset to `api_key`); secret fields are rejected (use `replace_secret`) |
| `auth_write` | `replace_secret` | Never overwrites in place: creates a successor record copying metadata, allowed targets, and bindings, then disables the old record and returns both ids (audit trail; revert = re-enable the old record) |

The agent cannot manage system credentials or retrieve plaintext secrets;
`auth_test` sees only the redacted probe result, never the submitted values.

### Agent vault writes (`auth_write`) and the posture

`request_credential` remains the preferred path: the user enters the secret in
a hosted form and the agent never handles the value. `auth_write` is the
sanctioned exception for secrets the user pastes directly in chat: the agent
is instructed to warn (the pasted value persists in conversation history and
checkpoints; suggest rotating the key later and using the hosted form next
time) and then comply, never refuse. It must never write values sourced from
tool outputs, fetched pages, or files (the injection channel); operators who
want to hard-enforce that can add a `pre_tool_use` hook guardrail on
`auth_write`. The accepted residual behind that guardrail suggestion: a
prompt-injected agent could plant an attacker-supplied credential and route a
tool to it (`bind_target` outranks unscoped credentials in the runtime lookup;
a provider rename repoints lookups), so the containment is that every such
write is user-scoped, fully audited, visible, and reversible in Settings >
Connections, and a rename response carries `previous_provider`. The tool is write-only by construction: no operation returns a
secret value, there is no read API anywhere in the agent surface, and
`replace_secret`'s disable-and-replace shape means a substituted secret always
leaves an audit trail (the old record survives, disabled, under its own id).
Writes are contained to the acting user's own records; system credentials stay
on the REST/admin surfaces.

## REST API

| Route | Method | Purpose |
|-------|--------|---------|
| `/credentials` | GET | List credentials (`scope=visible\|mine\|system\|all`) |
| `/credentials` | POST | Create credential (accepts `secret_fields` as plaintext) |
| `/credentials/{credential_id}` | GET | Get one credential's metadata |
| `/credentials/{credential_id}` | PATCH | Update credential metadata or secret fields |
| `/credentials/{credential_id}` | DELETE | Disable by default, or hard-delete with `?hard=true` |
| `/credentials/{credential_id}/test` | POST | Test credential (provider-specific health check) |
| `/credentials/{credential_id}/bindings` | GET | List bindings for a credential |
| `/credentials/{credential_id}/bindings` | POST | Create a new binding |
| `/credential-bindings/{binding_id}` | DELETE | Remove a binding |
| `/credential-setup-sessions` | POST | Create a setup session (agent workflow) |
| `/credential-prompts/{prompt_id}/test` | POST | Test fields for an active desktop prompt |
| `/credential-prompts/{prompt_id}/status` | GET | Check whether an active or recently resolved desktop prompt is pending, active, invalid, disabled, or missing |
| `/credential-prompts/{prompt_id}/submit` | POST | Save fields for an active desktop prompt |
| `/credential-prompts/{prompt_id}/exit` | POST | The panel was closed: acknowledges with `status="open"` and changes nothing (the request stays open) |
| `/credential-prompts/{prompt_id}/cancel` | POST | Decline the request (closes it and wakes the requesting thread) |
| `/connect/credentials/{prompt_id}` | GET | Hosted credential form shell for chat-bot links |
| `/connect/credentials/{prompt_id}/prompt` | GET | Prompt-token metadata endpoint |
| `/connect/credentials/{prompt_id}/test` | POST | Prompt-token provider test endpoint |
| `/connect/credentials/{prompt_id}/submit` | POST | Prompt-token save endpoint |
| `/connect/credentials/{prompt_id}/exit` | POST | Prompt-token twin of exit (request stays open) |
| `/connect/credentials/{prompt_id}/cancel` | POST | Prompt-token decline endpoint |
| `/connect/credentials/oauth/callback` | GET | Static OAuth authorization-code redirect target. Unpacks `prompt_id` + nonce from `state`, verifies the nonce, exchanges the code, writes the vault, resolves the pending prompt, and renders a success/failure HTML page. |

Writes accept `secret_fields` as plaintext. Responses only return metadata
and the list of stored secret field names - never plaintext or ciphertext.
The `/connect/credentials/*` API endpoints authenticate with the one-time
prompt token from the hosted setup link and do not grant general API access.

## Provider Tests

Credential verification is handled by `nymeria/core/credential_tests.py`.
Provider testers receive provider/kind/metadata plus the submitted plaintext
fields inside the API process and return a redacted status object:
`ok`, `message`, `code`, and `verified`.

The registry includes probes for GitHub, Todoist, Anthropic, Tavily, Exa,
Firecrawl, Brave, SearXNG, Perplexity (a `GET /v1/models` auth check;
Perplexity's model list lives under `/v1`, so the generic LLM fallback
below, which probes `/models` on the registry's chat base URL, 404s on
every key), and known OpenAI-compatible LLM providers. A record saved under a
provider's declared alias (`todoist_api`, `tvly`, `pplx`) is probed by that
provider's tester, under the names the tools' vault lookup accepts: the
provider name, its dash/underscore twins and its declared aliases (the test
ignores letter case, as it always has). A spelling the tools cannot find (a
dash variant of an alias, such as `todoist-api`) is deliberately not probed,
so a record the tools would never use is not reported as verified. If a
provider has no tester, the test result is `ok=true`, `verified=false`,
`code="no_tester"`, with an explicit "no verification probe yet" message
rather than pretending the provider accepted the key. Prompt submit responses
expose this as `tested=false` and `test_status="not_verified"`; direct
credential responses expose only the credential metadata plus
`last_tested_at`. The agent-facing surface over the same probe machinery is
the `auth_test` tool (see Agent Access above).

The desktop prompt has separate **Test** and **Save** actions. Save re-runs the
provider test before resolving the prompt; failed tests keep the prompt open so
the user can retry.

## Example End-to-End Flow

Using the Todoist tool as an example:

1. You go to **Settings > Connections** in the desktop/mobile app
2. You add a credential: provider = `todoist`, field = `api_key`, value = your
   Todoist API key, allowed target = `native_tool:*`
3. The UI calls `POST /credentials` - the vault encrypts the key with Fernet
   and stores the ciphertext
4. Later, in chat, the agent calls the `todoist_tasks` tool
5. Inside the tool, `get_native_credential_value` runs with
   `provider="todoist"`
6. The vault finds your credential, confirms it is active and allowed for
   `native_tool:todoist_tasks`, decrypts the key, logs an audit event, and
   returns the plaintext to the tool internals
7. The tool uses the key to call Todoist's API
8. Secret values are redacted from any tool output shown to the user

## Operational Notes

- If `NYMERIA_SECRETS_KEY` is missing, new vault secret writes fail. Auth-cache
  helpers fall back to legacy file storage so local dev flows do not break
  abruptly, but production deployments must configure the key.
- `NYMERIA_PUBLIC_URL` must point at the browser-reachable HTTPS API origin
  for credential setup links in chat bots and for OAuth authorization-code
  redirects. Setting it is recommended for any instance used from a chat
  app (see "Agent-Initiated Setup"). Without it non-OAuth requests fall back
  to `/auth set`, and an authorization-code sign-in needs
  `use_localhost=True`: a user whose browser is on the Nymeria machine signs
  in directly, a remote user pastes the landing page address back with
  `/auth set <code> <address>`. Outlook prompts
  auto-degrade to device-code when no public URL is configured; Google
  providers do not, because they require a "Limited Input Device" client
  type that the v1 setup does not register.
- Fernet key rotation requires decrypting and re-encrypting all stored values.
  There is no automated rotation command yet.
- Audit events are append-only and include the credential ID, actor, event
  type, target, and timestamp. They are never pruned automatically.
- Every read of a secret's plaintext names an actor. Reads made on a user's
  behalf record that user id; reads from paths with no user principal at all
  (MCP server startup, background service-account fetches) record the marker
  `__system__` rather than a blank actor, so "nobody was asked" and "the
  platform itself asked" stay distinguishable in the trail. Mutation events
  can still record a blank actor, since those calls predate this rule.

## Planned: Password Guard for Token Operations

The credential vault itself is properly gated - all API endpoints require a
valid bearer token. However, the CLI (`python3 run.py users issue-token` and
`rotate-token`) bypasses the API and writes directly to SQLite with no
authentication. On shared or bare-metal production installs, this means any
local user could mint an admin token and access all vault credentials.

The mitigation is an optional account password (the `password_hash` column
already exists in the `users` table). When set, token-issuing operations
(CLI issue/rotate commands, API `POST /me/tokens`) require the password. An
email reset flow covers the lockout scenario. A `REQUIRE_ACCOUNT_PASSWORD`
setting lets production admins enforce this while solo installs stay
frictionless.

Full details in [`accounts.md`](accounts.md).

## Key Source Files

| File | Role |
|------|------|
| `nymeria/core/credential_vault.py` | Vault repo, schema, encrypt/decrypt, reference resolution, migrations |
| `nymeria/core/auth_prompt_coordinator.py` | Durable registry of open credential requests: codes, one-time link tokens, lookup, expiry |
| `nymeria/core/credential_requests.py` | What a request means: surface detection and honest delivery, the one save path, link and sign-in re-issue, resolution effects, the wake-up |
| `nymeria/core/command_executor_auth.py` | The `/auth` command family |
| `nymeria/core/credential_tests.py` | Provider test registry and redacted probe helpers |
| `nymeria/core/llm_credentials.py` | LLM provider credential resolution from the vault |
| `nymeria/core/mcp_auth_bridge.py` | Gmail MCP OAuth-token export and cleanup bridge |
| `nymeria/core/mcp_runtime.py` | Managed MCP install credential-reference creation |
| `nymeria/tools/native_credentials.py` | Native tool credential resolution |
| `nymeria/tools/credential_registry.py` | Provider credential-spec registry (per-module specs, tool association, status helper) |
| `nymeria/tools/auth_manager.py` | Agent-facing tools: metadata management plus `auth_test` verification |
| `nymeria/tools/credential_prompt.py` | Agent-facing `request_credential` tool |
| `nymeria/config/oauth_providers.py` | OAuth provider descriptor registry (URIs, scopes, supported flows) |
| `nymeria/core/oauth_start.py` | Start-side: resolve flow, build auth URL or device-code request |
| `nymeria/core/oauth_callback_handler.py` | Finalize OAuth: code exchange, userinfo, vault write, coordinator resolve |
| `nymeria/core/oauth_device_flow.py` | RFC 8628 device-code poller |
| `nymeria/tools/auth_cache_utils.py` | OAuth token cache I/O (vault-first, file fallback) |
| `nymeria/core/custom_tools.py` | `${credential:<id>.<field>}` resolution in custom HTTP tools |
| `nymeria/core/mcp_manager.py` | `${credential:<id>.<field>}` resolution in MCP server config |
| `nymeria/api/routers/credentials.py` | REST API router |
| `nymeria/api/routers/credential_prompts.py` | Desktop and hosted-form prompt resolution endpoints |
| `nymeria/api/schemas/credentials.py` | Pydantic request/response schemas |
| `nymeria-desktop/src/lib/components/credentials/AuthPromptModal.svelte` | Desktop floating credential prompt panel |
| `nymeria-desktop/src/lib/stores/autonomous.svelte.ts` | Desktop `auth_prompt` SSE dispatch into prompt state |
| `nymeria-desktop/src/lib/stores/authPrompt.svelte.ts` | Desktop active prompt state from SSE |
| `nymeria-desktop/src/lib/components/credentials/CredentialManagerPanel.svelte` and mobile counterpart | Settings > Connections manager |
| `nymeria-desktop/src/lib/services/api/credentials.ts` and mobile counterpart | Typed frontend credential API client |
| `nymeria-desktop/src/lib/types/index.ts` and mobile counterpart | Credential and auth-prompt frontend types |
| `tests/test_credential_vault.py` | Vault unit tests |
| `tests/test_credential_prompt_flow.py` | Prompt flow integration tests |
| `tests/test_credential_requests.py` | Requests off the desktop: durability, shared-chat withholding, `/auth`, the wake-up, OAuth after a restart |
| `tests/test_credential_tests.py` | Provider test registry tests |
| `tests/test_credential_registry.py` | Spec-registry integrity and status-helper tests |
| `tests/test_auth_manager.py` | Agent tool tests including `auth_test` |
