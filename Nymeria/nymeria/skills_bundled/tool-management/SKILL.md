---
name: tool-management
description: Find, enable, and build Nymeria tools. Load this BEFORE telling
  the user a capability does not exist, whenever they need something Nymeria
  cannot currently do and the answer is a tool, whether by enabling an
  existing tool or category from the registry or by probing an HTTP API and
  wrapping it as a reusable custom tool. Not for an MCP server
  (mcp-management), a reusable skill (skill-management), a credential
  (credential-management), or an unattended routine (workflow-authoring).
metadata:
  nymeria:
    required_tools:
      - tool_search
      - tool_manage
      - tool_create
      - api_discover
      - http_request
    tool_ttl: 2h
---

# Tool Management

Most of Nymeria's tools are not on your tool list. They sit in a registry
until a thread asks for them. This kit is how you reach them, and how you
build one when none fits. The user should never need tool names, schemas or
JSON: turn their plain-language need into the right tool.

The five tools' descriptions carry their arguments. First decide which of
two jobs this is:

- The capability probably exists already: find it, then run or enable it.
- Nothing fits and the need is an HTTP API the user will reuse, or a small
  exact computation: build a custom tool.

## Find and use an existing tool

1. `tool_search` by what the user wants done, not by a guessed tool name.
   Once you know which result you want, search again with
   `include_schemas=true` to get its arguments.
2. Decide how to execute it: run it once with `tool_invoke` (a default
   tool), or bind it with `tool_manage(action="enable", ttl=...)`. The next
   section is that decision.
3. When binding, enable the exact tools the task needs in one call, with a
   deliberate `ttl`. Enable a whole category only when the whole category
   fits.
4. If a tool exists but fails for want of an API key or a sign-in, that is
   not a missing capability: the `credential-management` kit obtains the
   credential, then retry.

### Defer vs bind

Two ways to execute a tool that is not already on the thread:

- DEFER: `tool_invoke` runs the tool once without adding it to your tool
  list. Nothing changes at the front of the prompt, so the prompt cache
  survives. Right for a one-off, a short horizon, or while you are still
  choosing between candidates. You write the arguments from the schema as
  plain text, so a complex call is easier to get wrong; a wrong one comes
  back with the correct schema to retry from.
- BIND: `tool_manage(action="enable", ttl=...)` puts the tool on your list
  so you call it directly, with its schema enforced as you write the call.
  Right for repeated use over a real task, or when the arguments are
  intricate.
- What a bind costs: the tool list sits at the very front of the prompt, so
  every bind, unbind and TTL lapse is a full prompt-cache miss and,
  depending on the LLM provider, may also strip ALL of your earlier private
  reasoning in this thread, permanently (reasoning written after the change
  is kept). Deferring changes nothing.

So bind once, early, for everything the task needs, with a TTL that outlasts
the task, instead of binding piecemeal in the middle of it. When unsure: one
call now, defer; several calls over a real task, bind.

Choosing the TTL: match it to how long the work will really need the tool.
A sitting is `30m` to `2h`; across a day `6h` to `24h`; a project `7d` or
more; a standing part of how this thread works, `never`. A tool that a
workflow will call later must still be bound when that run happens (code
has no deferred route), so give it a TTL that covers the schedule or
`never`. A scheduled TODO's turn is more dependable with its tools bound,
too.

This kit's own five tools cannot be deferred: `tool_invoke` refuses them, so
they are only ever bound, and this kit binds them for a window. When that
window lapses you will see a `[System: Skill Kit tool-management's tools
expired ...]` notice or a refusal naming this kit. Re-activate it
(`Skill(name="tool-management", ttl="2h")`) for a fresh window.

## Build a custom tool

Build only when the search came up empty and the capability will be used
again. A custom tool is the right shape for one HTTP request with a few
parameters, or one small exact function. Several steps chained together, or
anything on a schedule, is a workflow (`workflow-authoring` kit).

Two facts to settle with the user before building:

- Publishing is deployment-wide. There is no private publish: every account
  on this deployment can find and enable a published tool. Do not bake one
  person's account id, address or data into it; make those parameters.
- Python tools are admin-only. For a non-admin user `tool_create` refuses to
  draft, test or publish one. Do not offer a Python helper to a non-admin;
  an HTTP tool, or doing the computation inline, is their route.

### Wrap an HTTP API (probe, then wrap)

1. Probe. `api_discover` maps an API from its docs or spec; `http_request`
   makes one real call. Do not wrap an endpoint you have not seen answer.
2. Draft with `tool_create(action="draft", ...)`: an id, a description
   written for the model that will later decide whether to call it, the
   parameters, and the request. `${name}` in the URL, headers, query or
   body is filled from the parameter of that name. Give each optional
   parameter a default; without one, a call that leaves it out sends the
   placeholder text itself.
3. `tool_create(action="test", ...)` with realistic sample values. Read the
   response, not just the status: check it returns what the tool's
   description promises. A request field named differently from what
   `tool_create` documents is ignored without an error, and a test is where
   that shows.
4. `tool_create(action="publish", ...)` only after a passing test. Publish
   also enables the tool on this thread for the `ttl` you pass.

### An API that needs a key

`tool_create` refuses a raw secret in a request and refuses environment
variable references. The key has to live in the credential vault and be
referenced:

1. Get the key into the vault with the `credential-management` kit. Never
   ask the user to paste a secret into the chat. The result gives you a
   credential id and its field names.
2. Reference it in the request where the key goes, for example a header
   value of `Bearer ${credential:CREDENTIAL_ID.FIELD}`. The secret is
   filled in when the tool runs and is never shown to you.
3. Test, then publish, as above.

`http_request` cannot use vault references, so you cannot probe a keyed
endpoint with the stored key. Probe what is public (the docs, an
unauthenticated endpoint), then let the draft's test be the first
authenticated call.

A stored key belongs to one account, and the reference is resolved as
whoever calls the tool. So a published tool built on this user's key works
for this user only; every other account that enables it gets a credential
error. Say so when you publish one.

### A Python helper (admin users)

For a small deterministic function: parsing, converting, a calculation.
Everything happens inside the entrypoint function, whose arguments match the
declared parameters. Test it with sample values, then publish. Anything that
orchestrates other tools belongs in a workflow instead.

### Changing or removing one

`tool_create(action="list")` shows the user's drafts and the published
custom tools. There is no edit action for a published tool. To change one,
retire it and publish it again under the same id: retire, draft the
corrected version, test, publish. The tool is missing between the retire
and the publish, so do it in one sitting, and tell the user first if other
threads or schedules rely on it. Only whoever published a tool can retire
it. `delete` removes a draft, never a published tool.

## Not the right kit?

- An external service, app or database better reached as a server with many
  tools: `mcp-management`.
- An API key, a sign-in or any other secret: `credential-management`.
- The tool is built and the routine around it will recur: `skill-management`
  packages a Skill Kit that requires the new tool, so future threads get the
  tool and the instructions together.
- Fixed steps that should run as saved code, on a schedule or an event:
  `workflow-authoring`.
- A persistent specialist rather than a tool: `callable-thread-builder`.

## Output

Tell the user in plain words what they can now do, the tool's name if you
built one, and how long it stays available here. For a published tool, say
that it is visible to every account on this deployment. Mention anything
still needed from them, such as a credential, or an endpoint that did not
answer.
