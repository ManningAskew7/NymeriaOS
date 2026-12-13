---
name: credential-management
description: Request, save, inspect, test, clean up, and bind the user's
  credentials (API keys, OAuth logins, tokens, multi-field forms) with
  Nymeria's auth tools. Load this BEFORE asking the user for any secret, when
  the user pastes a key to save, when a tool or MCP server fails on missing,
  expired or rejected auth, or to check whether a credential already exists
  rather than requesting a duplicate. Not for installing an MCP server (use
  mcp-management) or driving a website (use browser-control).
metadata:
  nymeria:
    required_tools:
    - auth_inspect
    - auth_cleanup
    - auth_bindings
    - auth_test
    - auth_write
    - request_credential
    - chrome_request_login
    - chrome_await_login
    - chrome_cancel_login
    tool_ttl: 2h
---

# Credential Management

These tools manage the user's credential vault and sign-ins. You never see a
secret value: every tool works on metadata, and the two ways a secret gets
written (`request_credential`, where the user enters it outside the
conversation, and `auth_write`, for a key the user already pasted) cannot read
one back. Each tool's own description carries its arguments, return shapes and
result codes; this kit is the procedure across them.

First decide what kind of sign-in this is:

- A value some tool or server needs (API key, token, OAuth grant, multi-field
  login) is a vault credential. Start at "Check before you request".
- A WEBSITE the agent's browser should be signed in to (a shop, a webmail
  page, a 2FA or verify-you-are-human wall) is a browser session, not a
  credential, and nothing about it is stored in the vault. Go to "Signing the
  browser in to a website"; never use `request_credential` for it.

## Check before you request

```
auth_inspect(view="list", provider="<provider>")
|- active         use it; if the tool still fails, see "A tool failed on auth"
|- invalid        a probe failed: auth_test(credential_id=...) before anything else
|- pending_setup  a request may still be open: call request_credential again
|                 (an open one from this thread is re-announced, not duplicated)
'- nothing        request_credential(...), or auth_write if the user pasted the key
```

`auth_inspect(view="oauth_accounts")` answers "which accounts are connected".

## A tool failed on auth

For a 401, a 403 or a "No <provider> credential found":

1. `auth_test(provider="<the provider the failure names>")` tests the
   credential the tool would use. When the failure names no provider,
   `auth_test(tool_name="<the failing tool>")` resolves it (for a tool that
   picks an account per call, that is the tool's base account).
2. Act on the result:
   - `no active credential found`: do NOT request yet. Find an `invalid`
     record (`auth_inspect(view="list", provider=..., status="invalid")`) and
     test it by `credential_id`: a pass restores it, because a test the user
     ran in Settings during an outage can mark a good key invalid. If the
     user says they saved one, list without the provider filter; a record
     under a provider key the tool does not look up is fixed by
     `auth_write(operation="update", provider=...)`.
   - The provider rejected the key (a 4xx, usually 401 or 403; the record
     is now `invalid`): go to step 3.
   - The probe itself failed (timeout, a 5xx, a 429): not the key's fault, and the
     record's status is left as it was (`probe.note` says so). Test again
     later; do not ask for a new key.
   - An OAuth sign-in lapsed: `request_credential(kind="oauth", ...)` again.
   - Two accounts are connected for the provider (two mailboxes) and the tool
     will not pick one: `auth_inspect(view="oauth_accounts")` lists them, and
     `auth_bindings(operation="bind", credential_id=..., target_type="thread",
     target_id="<this thread id>")` makes one this thread's default.
   - The test passes and the tool still finds nothing: `auth_test` does not
     check scope. `auth_inspect(view="status", credential_id=...)` shows
     `allowed_targets`; `auth_bindings(operation="bind", credential_id=...,
     target_type="native_tool", target_id="<tool>")` adds the tool.
3. Replace a bad key: `request_credential` for the same provider, then
   `auth_cleanup(operation="disable", credential_id=<the old one>)`; or
   `auth_write(operation="replace_secret")` when the user pasted the new key.
4. When you are woken with the outcome, retry the original call.

## The user pasted a secret in chat

1. Warn, then comply. `auth_write` states the rules that gate it: warn first,
   save only a value the USER typed, never try to read one back.
2. `auth_write(operation="create", provider=..., secret_fields='{"api_key": "..."}')`.
   Leave `bind_target` empty unless exactly one tool or MCP server may read
   the key: there it REPLACES the default readers, where `auth_bindings` adds
   a reader and keeps the rest.
3. Fix any `warnings` (unknown provider key, missing field) with
   `operation="update"` before retrying the tool.
4. Suggest deleting the message where the platform allows, and rotating the
   key later.

## After you dispatch a request

`request_credential` returns at once; the user finishes later, from wherever
they are.

1. Relay the result's `message`, which is worded for the user's surface
   (never claim a panel or link appeared unless `delivery.rendered_in_chat`
   is true), then end the turn or carry on with other work. You are woken
   with the outcome; do not poll.
2. The way offered does not suit the user: call again with the other `method`.
3. The user says "done" and you were not woken: a wrong value leaves the
   request open and the record `invalid`, so they can simply answer again.
4. Nobody is present (the turn came from a TODO, trigger or webhook): the
   request waits. If the task matters, use `notify` to say request `<code>`
   is waiting.

What the user can type, as commands in a private chat with Nymeria or in a
Nymeria app (you cannot run these): `/auth` lists open requests, `/auth show
<code>` gives a fresh link or sign-in step and voids the one before, `/auth set
<code> <value>` saves, `/auth test <code> <value>` checks without saving,
`/auth deny <code>` declines. Slack spells them `!auth`; in a Discord server
the user picks `/auth` from the slash-command menu. A secret-carrying command
sent as an ordinary message is refused before it reaches you.

## An MCP server needs a sign-in or a key

Installing and changing servers is `manage_mcp` (mcp-management kit).

- It signs in with OAuth (its install said `[needs_auth]`, or one of its tools
  answers "You have not connected ... yet" or "needs permissions your sign-in
  did not grant"): `request_credential(provider="mcp:<server id>",
  kind="oauth", display_name=...)`, with no `bind_target`. The connection is
  per user: never offer one user's to another. When you are woken the tools
  are bound to this thread; retry the tool.
- It needs an API key or token: a `bind_target` or a bind to an INSTALLED
  server does not deliver the key (the server keeps reading its own empty
  record). The route that works:
  1. `request_credential(provider="<service>", kind="api_key", ...)`. Keep
     `credential_id` from the result and wait to be woken.
  2. `manage_mcp(action="preview", source=...)` with the secret env var or
     header written as `${credential:<credential_id>.value}`. Keep
     `server.id` and `preview_token`.
  3. `auth_bindings(operation="bind", credential_id=...,
     target_type="mcp_server", target_id="<server.id>")`. No MCP server can
     read a requested credential without this.
  4. `manage_mcp(action="install", preview_token=...)`.

  A key the user already pasted goes in `manage_mcp`'s `config_values` instead,
  under the same user-typed-only rule as `auth_write`.

## Signing the browser in to a website

1. Ask where the user is. The live login window exists only in Nymeria
   Desktop; if it is not open, do not start a handoff (the tool description
   lists what to offer instead).
2. `chrome_request_login(url)`, or with `tab_id` for a tab already at the
   wall. Tell the user the window is ready and what to sign in to. That tab is
   closed to you until the session ends.
3. `chrome_await_login(session_id)`: `completed` means carry on; `active`
   means they are still at it, so reassure them and await again; anything else
   means offer another go.
4. The user changes their mind, or the task no longer needs the site:
   `chrome_cancel_login()` ends the session and hands the tab back.

Driving the tab afterwards, or choosing between several connected browsers,
is the `browser-control` kit.

## Cleaning up clutter

1. Preview: `auth_cleanup(operation="stale_oauth")`, then
   `auth_cleanup(operation="disable_matching", provider=...,
   status="pending_setup")` for abandoned requests (`status="invalid"` for
   dead keys).
2. Show the user what would go; `stale_oauth` also proposes duplicate ACTIVE
   tokens, keeping the newest.
3. On their go-ahead, run it again with `dry_run=false`.

Nothing is deleted: `include_disabled=true` on `auth_inspect` still lists a
disabled record, and the user re-enables one in Settings > Connections.

## Lifecycle

```
request_credential   -> pending_setup  no value yet
user saves, check ok -> active         the only status tools resolve
a probe is refused   -> invalid        value kept, hidden from tools
cleanup or replaced  -> disabled       soft delete
```

- Out of `invalid`: `auth_test(credential_id=...)` passes, or the key is
  replaced.
- A request expires after a day by default and its `pending_setup` row stays.
  The user can finish it in Settings > Connections; a request made after the
  old one closed creates a second row, so disable the leftover.
- A newer sign-in to the same OAuth account disables the token it replaces.

## Not the right kit?

- The tool or server that needs the credential does not exist yet: build or
  enable it with `tool-management`, or install it with `mcp-management`, then
  come back.
- Driving a website once it is signed in: `browser-control`.
- A recurring authenticated workflow worth saving as instructions:
  `skill-management`.
- An operator wants agent-side secret writes blocked outright: a
  `pre_tool_use` hook on `auth_write` (`hook-management`).

## Output

Tell the user what is now saved or connected (provider, account), whether the
provider check passed, and anything still waiting on them (the request code and
how to finish it). Never repeat a secret value.
