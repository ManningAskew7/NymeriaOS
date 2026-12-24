# Reasoning / Thinking Token Streaming

How live-streaming reasoning tokens flow from the LLM provider to the frontend thinking dropdown, across three provider families (Anthropic native, OpenAI-compatible chat-completions, and the Responses API).

**Status:** working for Anthropic, Anthropic via CLIProxy, OpenAI-compatible chat-completions providers, OpenAI Responses, and OpenRouter Responses beta as of 2026-05-11. Responses mode is the recommended path for CLIProxy Codex OAuth and OpenRouter threads that need native reasoning/tool-context continuation.

## TL;DR

- The **frontend** has one code path for the thinking dropdown: it listens for SSE events of `type: "thinking"` and streams the bytes into a live-collapsing block.
- The **backend agent** (`core/agent.py`) emits that event from three sources  -  Anthropic's typed `{"type": "thinking"}` content blocks, OpenAI-compatible `additional_kwargs["reasoning_content"]`, and Responses API `{"type": "reasoning"}` blocks. Responses reasoning text may arrive as `summary` entries or as OpenRouter/Anthropic-style `content: [{"type": "reasoning_text", ...}]`.
- The **ChatOpenAI subclass** (`vendor/react_agent/providers.py`) intercepts the raw streaming chunk and rescues OpenAI-compatible reasoning fields that langchain-openai deliberately drops (`delta.reasoning_content`, `delta.reasoning`, and `delta.reasoning_details`).
- The **history endpoint** rehydrates all supported storage shapes into the same frontend `steps` format: Anthropic thinking from `AIMessage.content` typed blocks, OpenAI-compatible reasoning from `AIMessage.additional_kwargs["reasoning_content"]` / `["reasoning_details"]`, and Responses reasoning summaries from `AIMessage.content` blocks.
- A single Responses `reasoning` block may contain several `summary_text` sections. History keeps those sections inside one frontend `thinking` step so a single model reasoning item does not render as several separate Thought blocks before the same tool call.
- During live streaming, the backend tracks whether reasoning already streamed for the current LLM call. If it did, the final `on_chat_model_end` Responses reasoning block is not replayed as another `thinking` event; that final block remains available for checkpoint/history rehydration.
- The **agent node** strips malformed Anthropic replay blocks shaped like `{"type": "thinking", "signature": "..."}` before the next provider call. Anthropic requires either a `thinking` or `redacted_thinking` field on replay, and summarized thinking can leave a signature-only block in checkpoint history.
- For **Anthropic via CLIProxy**, Nymeria sends an explicit Claude OAuth `Anthropic-Beta` header that excludes `redact-thinking-2026-02-12`. If that redaction beta reaches Anthropic, the stream may contain only `signature_delta` for the thinking block, which means no live `thinking` SSE event can be emitted.
- For **CLIProxy's GPT-5.5 sidecar**, the proxy itself already does the hard translation: it turns upstream Codex Responses-API `response.reasoning_summary_text.delta` events into `choices[0].delta.reasoning_content` strings on the chat-completions wire. We just have to not drop them client-side.
- For **native OpenAI/OpenRouter Responses mode**, Nymeria replays the checkpointed Responses content blocks on each request instead of using `previous_response_id`. That keeps LangGraph's checkpoint authoritative for compaction, system prompt changes, injected context, and per-thread tool changes while still preserving prior reasoning/tool blocks in provider-native shape.
- If an OpenRouter model leaks Qwen/DeepSeek-style `<think>...</think>` markup through a normal text block instead of a provider-native reasoning block, Nymeria strips that text from live display, history, and later stateless replay. Leaked inline thinking is not converted into durable `thinking` history. When a provider emits an empty reasoning block, the live sanitizer may briefly hold following text while it checks for leaked inline thinking; `[ASTREAM DIAG] inline_thinking_*` logs show whether visible pre-tool preamble was held and released before or at model end.

If the proxy gets wiped, the only thing that needs rebuilding is the sidecar container and its auth tokens. The Python/Svelte code in this repository requires no change  -  the fix is committed and automatic for any OpenAI-compatible endpoint that emits reasoning in either convention.

For Anthropic-over-CLIProxy thinking, the persistence rule is different but
simple: the safe beta header comes from Nymeria, not from the proxy container.
Restarting or rebuilding CLIProxy does not reset it. Rebuilding Nymeria from an
old checkout would reset it, so keep the 2026-05-11 provider-header change in
the Nymeria image/checkout and verify with `tools/check_cliproxy_cloak.py
--check-thinking` after proxy upgrades.

## Toggling reasoning with slash commands

Use the `/think` command (aliases `/reasoning`, `/thinking` and `/effort`; one backend
handler serves every surface: CLI, desktop, mobile, bots) instead of manually
patching two settings. Scope follows the /model convention: with an active
thread the command writes that thread's llm_config; a trailing `global` or
`thread` token overrides.

```
/think on              # enable extended thinking (this thread when one is active)
/think off             # disable (persists effort "off", which wins over a level)
/think high            # enable + set effort to high
/think low             # enable + set effort to low
/think xhigh           # enable + set effort to xhigh (frontier models)
/think max             # enable + set effort to max (clamped to the model's ceiling)
/think medium global   # explicit global scope
/think                 # show current state (global, thread override, effective)
```

A thread-scoped `on` cannot neutralize a globally persisted `"off"` (the
per-thread `""` marker means "inherit global" at the LLMConfig choke point),
so the command explains and points at `/think on global` or an explicit
thread level instead of writing a no-op.

Valid efforts are `off|low|medium|high|xhigh|max`. Levels a model does not
support are clamped onto its supported ladder before the request is sent
(`config/model_capabilities.py::clamp_reasoning_effort`): over-asks drop to the
model's highest tier, and below-floor requests clamp up to the next supported
tier (`off` on a model that cannot disable thinking runs at its lowest level).
Ladders are wire-honest per provider: partners whose request only carries an
on/off toggle (Alibaba/Qwen, Moonshot, Novita, Together non-effort models)
advertise just `off` and `medium`, and Anthropic ladders come live from the
`/v1/models` capabilities tree when available. The thread overview exposes the
post-clamp value as `reasoning_effort_effective`, `/reasoning` and `/think`
report "runs at X" when a request was clamped, the status bar shows the
effective `thinking: <effort>`, and the `nymeria init` model-tuning step
shows the configured model's supported ladder and annotates clamped levels
with their effective target.

## Claude 5.6: reasoning arrives at the end of the block

On Opus 5.6 and Sonnet 5.6 a thinking block opens with no text: the provider's
stream carries empty deltas (the first 0.3 to 1.4 s in), and the summary comes
at the end of the block. Measured on 30 blocks (2026-12-24): the first delta
was empty in all 30, the text began 1.6 to 8.4 s after the block opened, and
it came in one piece (14 blocks) or as a burst of small pieces lasting at most
1.8 s (16 blocks). Do not rely on either form. Earlier models stream the
summary as it is written, with text in the first delta.

So that the wait does not look like a slow provider, the first empty delta of
a thinking block becomes one `thinking` event with empty `content`
(`agent_streaming.py::_silent_thinking_events`). Every client reads "Thinking"
on it, adds nothing to the transcript, and holds the label until something
arrives: the summary, reply text, `tool_call_delta`, a tool call, or the next
`llm_call_started`. A block whose first delta has text, an empty delta sent
after the summary, and the closing signature add no event. It is
not an event type of its own because released clients already label the turn
"Thinking" on it, while an older terminal client prints a diagnostic line for
a type it does not know.

The desktop and mobile thinking row opens on its first text and folds when the
next step starts, so a summary that lands just before the next step can open
and fold at once: the text is in the folded row. These models also answer easy
prompts without thinking, and then there is no row at all.

## Thinking display: summarized reasoning or progress updates

Recent Claude models (Fable 5 and up, Mythos 5.1 and up, Opus and Sonnet 5.5
and up) return a note the model writes for the user between tool calls as a
`thinking` block holding a server-written summary whenever the note is 200
bytes or longer. In the default display mode that block cannot be told from
reasoning, so it is collapsed with it (and dropped on chat apps). Two things
address it:

- A system-prompt section, added only for those models, tells the model to
  keep such notes under 200 characters so they arrive as ordinary text
  (`core/agent_prompt.py::build_interim_notes_section`).
- The thinking display mode, a global setting with a per-thread override:

| Mode | Reasoning | A long note between tool calls |
| --- | --- | --- |
| `summarized` (default) | Shown, summarized | Folded into the reasoning, indistinguishable from it |
| `updates` | Hidden (the blocks arrive empty) | Shown as text, marked as a summary |

```
/think display                    # show the mode (thread, global, effective)
/think display updates            # this thread (global when no thread is active)
/think display summarized global  # the default for every thread
```

The setting is `LLM_THINKING_DISPLAY` (`llm_thinking_display` on
`PATCH /settings`), the thread override is `llm_config.thinking_display`
(`null` inherits). The desktop and mobile settings pages show a "Thinking
display" select next to reasoning effort.

`updates` exists only where it can be served: one of the models above AND a
route the beta is known to cross, which is Anthropic's own API or CLIProxy
(`providers.thinking_display_updates_supported`). Anywhere else the request
goes out as `summarized` and nothing breaks: the clients hide the select, the
thread overview reports `thinking_display_supported: false` and
`thinking_display_effective: "summarized"`, `/think display` says so for any
model, and the per-provider model listing (`GET /models/available`) carries
`supports_thinking_updates` for the route it was fetched from. A turn emits
one `thinking_display_unsupported` notice per thread and model ("Updates are
not supported for X, continuing in summarized reasoning mode.") only where
something is being withheld: a model that writes progress updates, reached
over a route that cannot serve the mode (a gateway, OpenRouter, Bedrock).
Other providers and older Claude models deliver text before a tool call at
any length, so there is nothing to switch on and no notice.
`/think display inherit` drops a thread's override.

Known limits. The mark trusts the request: a response is treated as
"updates" because that is what was asked for, so a proxy that accepted the
value but ignored it would have its reasoning shown as updates (the two
measured routes honour it). Two notes inside ONE model response stream as
one update and reload as two. Telegram voice replies read the label and the
notes aloud with the reply.

On the wire an update is still a `thinking` event, with `"update": true`
(history steps carry the same flag). The text is the API's summary of the
note, never the model's wording, and every client labels it: the desktop and
mobile apps as "Update (summary)", the terminal client and the chat apps as
text opening with "Update (summary):". The stored message is not altered:
the blocks go back to the API as they came, which is what lets the model see
the full note it wrote. The mode is recorded per message
(`response_metadata["thinking_display"]`), so a thread that changes mode, or
a turn that falls back to another model, still renders each message the way
it was produced.

## Wire formats by provider

### Anthropic (`/v1/messages`)

Native extended-thinking path. `langchain-anthropic` parses Anthropic's typed content blocks and exposes them as a list on `AIMessageChunk.content`:

```python
chunk.content = [
    {"type": "thinking", "thinking": "The user is asking..."},
    {"type": "text", "text": "The answer is 42."},
]
```

Matched by `core/agent.py` at the `on_chat_model_stream` branch: `block_type == "thinking"` → yield `{"type": "thinking", ...}`.

Before replaying checkpointed history to Anthropic, `vendor/react_agent/nodes.py` removes only invalid signature-only thinking blocks: `{"type": "thinking", "signature": "..."}`. Those blocks can appear after summarized thinking, but Anthropic rejects them on the next request with `messages.N.content.0.thinking.thinking: Field required`. Blocks that include `thinking` (including an empty string) or `redacted_thinking` are preserved.

When this path is routed through CLIProxy, `_create_anthropic_llm()` adds the appropriate provider headers, including a non-redacting `Anthropic-Beta` list to preserve visible `thinking_delta`. The excluded beta is `redact-thinking-2026-02-12`; it produces signature-only thinking blocks that are valid for replay but not displayable in the frontend. CLIProxy v7.2 and up ignores that list and adds the beta itself to any thinking request that names no `thinking.display`, so on this route the factory names one for every Claude model.

### OpenAI-compatible chat-completions (`/v1/chat/completions`)

This is what CLIProxy's GPT-5.5 sidecar, OpenRouter, DeepSeek, and Qwen-via-OpenRouter expose. Two different key conventions coexist on the wire:

| Key | Emitted by | Shape |
| --- | --- | --- |
| `delta.reasoning_content` | CLIProxy Codex sidecar, DeepSeek, Qwen | plaintext string deltas, one per token |
| `delta.reasoning` | OpenRouter's unified wrapper | plaintext string deltas, one per token |
| `delta.reasoning_details` | OpenRouter's structured reasoning wrapper | typed reasoning detail objects such as `reasoning.text`, `reasoning.summary`, or encrypted blocks |

`langchain-openai` documents that it **intentionally does not** extract these provider-specific fields (see the docstring at `langchain_openai/chat_models/base.py:8` and the explicit comment at `:576`). It tells you to subclass for provider-specific behaviour  -  which we do.

### Responses API (`/v1/responses`)

The newer OpenAI endpoint used automatically by langchain-openai for models whose name starts with `gpt-5-pro`, `gpt-5.2-pro`, `gpt-5.4-pro`, or contains `codex` (see `_model_prefers_responses_api` in `langchain_openai/chat_models/base.py:559`). Nymeria now defaults OpenAI-compatible providers (`provider=openai` and `provider=openrouter`) to this path with `openai_api_mode="responses"`. For OpenRouter this targets the beta `/api/v1/responses` endpoint.

Reasoning arrives as typed blocks with `type: "reasoning"`. Nymeria streams and rehydrates plaintext `summary` text as frontend thinking. OpenRouter's Responses beta may also stream `response.reasoning_text.delta` and finalize Anthropic reasoning under `reasoning.content[].text` while leaving `summary` empty; Nymeria treats those plaintext fields as thinking too. Raw encrypted reasoning (`encrypted_content`) is preserved in the LangGraph `AIMessage` if the provider returns it, but is never displayed or logged. On later turns, Nymeria sends the checkpointed Responses items back through `input` rather than `previous_response_id`, so compaction and prompt/context rewrites are respected by the next model call. This also matches OpenRouter's stateless Responses beta, where the full conversation history must be included on every request.

## End-to-end pipeline (OpenAI-compatible path)

```
┌─────────────────────┐
│ Upstream (Codex /    │  response.reasoning_summary_text.delta
│ DeepSeek / Qwen /    │  + response.output_text.delta
│ OpenAI reasoning)    │
└──────────┬──────────┘
           │
           ▼
┌─────────────────────────┐
│ CLIProxy translator     │  Codex-sidecar only. For direct OpenRouter/
│ codex_openai_response.go│  OpenAI calls this stage is bypassed.
│                         │  Maps:
│                         │    reasoning_summary_text.delta
│                         │    → choices[0].delta.reasoning_content
│                         │    reasoning_summary_text.done
│                         │    → choices[0].delta.reasoning_content = "\n\n"
└──────────┬──────────────┘
           │  OpenAI-compatible SSE
           ▼
┌─────────────────────┐
│ OpenAI Python SDK   │  Parses SSE into ChatCompletionChunk objects.
│ (openai)            │  Preserves reasoning_content in delta dict.
└──────────┬──────────┘
           │
           ▼
┌─────────────────────────────────┐
│ langchain-openai ChatOpenAI     │  Calls chunk.model_dump() → dict with
│ _convert_chunk_to_generation_   │  choices[0].delta.reasoning_content
│ chunk()                         │  still present. Standard _convert_delta_
│                                 │  to_message_chunk() then DROPS it.
└──────────┬──────────────────────┘
           │
           ▼
┌───────────────────────────────────────┐
│ ChatOpenAIWithReasoning (our subclass) │  Override point. Reads the raw
│ vendor/react_agent/providers.py        │  chunk BEFORE returning it and
│                                        │  stashes plaintext reasoning into
│                                        │  ["reasoning_content"] and structured
│                                        │  OpenRouter details into
│                                        │  ["reasoning_details"]
└──────────┬─────────────────────────────┘
           │
           ▼
┌─────────────────────────────┐
│ core/agent.py               │  on_chat_model_stream handler checks
│ on_chat_model_stream        │  chunk.additional_kwargs["reasoning_content"]
│                             │  first → yields {"type": "thinking",
│                             │  "content": reasoning}
└──────────┬──────────────────┘
           │  SSE event bus
           ▼
┌─────────────────────────────┐
│ api/routers/chat.py /chat   │  Serialises {type, content} to an SSE line
│                             │  like `data: {"type":"thinking",...}`
└──────────┬──────────────────┘
           │
           ▼
┌─────────────────────────────┐
│ Desktop: api.svelte.ts      │  Parses SSE, dispatches to chat store.
│ + chat store + ThinkingBlock│  ThinkingBlock renders live, collapses
│ component                   │  when the final answer starts.
└─────────────────────────────┘
```

For **Anthropic** the two middle rows collapse into a single typed-block branch inside the same `on_chat_model_stream` handler  -  both paths converge on the same `yield {"type": "thinking", ...}` line, so downstream rendering is identical.

## Why a subclass, not a monkey-patch

`langchain_openai/chat_models/base.py` explicitly recommends subclassing as the provider-specific extension mechanism (`"Use a provider-specific subclass for full provider support."`). The streaming capture point is `_convert_chunk_to_generation_chunk`, which receives the full raw chunk dict (not just the delta); the non-streaming capture point is `_create_chat_result`, which receives the final message on the `.invoke()` / `.ainvoke()` path. Both call `super()` first (to get the standard `AIMessageChunk` / `ChatResult`), then inject reasoning into `additional_kwargs` through one shared `_capture_reasoning_into` helper before returning. Sharing the helper means the streaming (`graph.astream_events()`) and non-streaming (`graph.invoke()`) paths persist identical reasoning and cannot drift apart. That keeps every other langchain behaviour (tool-call deltas, usage metadata, finish reason propagation, response_metadata output versioning) intact.

We avoid monkey-patching because:
- `_convert_delta_to_message_chunk` is a module-level free function, not a method  -  any patch would collide with other `ChatOpenAI` consumers sharing the process (plus it's called from both sync and async paths).
- The existing `_patch_langchain_anthropic_proxy_compat` monkey-patch in the same file demonstrates how awkward upstream patching is. A subclass is contained to the creator function.

## Code map

All under `Nymeria/`:

| Where | What |
| --- | --- |
| `nymeria/vendor/react_agent/providers.py`, `ChatOpenAIWithReasoning` | Top-level `ChatOpenAI` subclass overriding `_convert_chunk_to_generation_chunk`, `_create_chat_result`, `_get_request_payload`, `_stream`, `_astream`, `_stream_responses`, and `_astream_responses`. It normalises `delta.reasoning_content` (CLIProxy / DeepSeek / Qwen), `delta.reasoning` (OpenRouter), and displayable `delta.reasoning_details` text into `message.additional_kwargs["reasoning_content"]` via the shared `_capture_reasoning_into` helper. The same helper runs on the non-streaming `.invoke()` / `.ainvoke()` path through the `_create_chat_result` override, so `graph.invoke()` callers (`/chat/sync`, the in-process bot non-streaming fallback, compaction summaries) persist reasoning to the checkpoint too; Responses-mode non-streaming is unaffected because it builds results through `_construct_lc_result_from_responses_api`, which already preserves reasoning items. It also preserves raw OpenRouter `reasoning_details` in `message.additional_kwargs["reasoning_details"]`, replays them on later OpenRouter chat-completions requests as assistant-message `reasoning_details`, fills OpenRouter-required Responses history ids/statuses, strips leaked inline `<think>` text before OpenRouter replay, and rescues OpenRouter-specific Responses stream events such as `response.reasoning.delta` and `response.reasoning_text.delta` into typed `reasoning` content blocks. Responses streaming goes through a compatibility wrapper around LangChain's private converter; if that private symbol is renamed or removed, Nymeria falls back to a limited local converter for standard text deltas and plaintext reasoning summary deltas instead of breaking the stream outright. |
| `nymeria/vendor/react_agent/providers.py`, `_create_openai_llm` | Uses `ChatOpenAIWithReasoning` instead of vanilla `ChatOpenAI`. Covers direct OpenAI, the CLIProxy GPT-5.5 sidecar, and any OpenAI-compatible endpoint that sets `provider=openai`. CLIProxy-looking OpenAI base URLs are normalized to include `/v1` before `ChatOpenAI` is constructed; without that, Responses mode hits `POST /responses` and returns `404 page not found`. When `llm_config.openai_api_mode="responses"`, it sets `use_responses_api=True`, `output_version="responses/v1"`, and `store=False`; it intentionally does not set `use_previous_response_id`, so the next request replays checkpointed Responses items without relying on provider-side response retention. When built inside a running event loop, it also passes a Nymeria-managed loop-local `http_async_client` to avoid LangChain's process-global async `httpx` client cache. |
| `nymeria/vendor/react_agent/providers.py`, `_create_openrouter_llm` | Same subclass, used for all OpenRouter traffic. Defaults to OpenRouter Responses beta with `use_responses_api=True`, `output_version="responses/v1"`, `store=False`, and full-history replay. `openai_api_mode="chat_completions"` keeps the older Chat Completions behavior, including `extra_body.reasoning` and assistant-message `reasoning_details` replay. Like direct OpenAI, OpenRouter receives a loop-local async HTTP pool when constructed on an event loop. |
| `nymeria/vendor/react_agent/providers.py`, `_create_anthropic_llm` | Uses `ChatAnthropic` with an Anthropic-specific wrapper. Direct Anthropic and Anthropic CLIProxy both receive loop-local async SDK clients; CLIProxy-looking Anthropic base URLs additionally get the `context_management` adapter, the appropriate provider headers, and an explicit non-redacting `Anthropic-Beta` header. Also reached via the `anthropic_messages` provider route, which points this same path at a gateway's `/v1/messages` endpoint (`litellm`, `opencode`, `zenmux`, `requesty`, `fastrouter`, `poe`) so Claude thinking signatures round-trip natively instead of being dropped by the gateway's OpenAI-compatible path. |
| `nymeria/core/agent.py`, `_get_async_graph_for_user()` | Async graph cache keys include the owning event-loop id. This prevents FastAPI-loop chat and sync bridge-loop callable/autonomous invocations from sharing a cached graph whose provider client was built on another loop. |
| `nymeria/vendor/react_agent/nodes.py`, `create_agent_node()` | Builds the ReAct agent node with separate sync and async implementations. The async implementation consumes `llm_with_tools.astream()` and merges `AIMessageChunk`s back into the final `AIMessage`, so `graph.astream_events()` can surface provider-token `on_chat_model_stream` events for regular chat, scheduled TODOs, triggers, callable threads, spawned threads, and the CLI. The sync implementation calls `llm_with_tools.invoke()` for `graph.invoke()` callers; its non-streaming result still captures reasoning through the `_create_chat_result` override, so checkpoint reasoning is uniform across the sync and async paths even though only the async path emits live `thinking` SSE events. (The two node implementations are tracked for eventual collapse onto the single async path: optimization report 25 F14, and 02 F1 for the compaction leg.) |
| `nymeria/vendor/react_agent/nodes.py`, `_sanitize_messages_for_anthropic()` | Replay-time guard for Anthropic history. Drops malformed signature-only `thinking` blocks before calling the provider while leaving stored checkpoints unchanged. |
| `nymeria/core/agent_streaming.py`, `GraphStreamProcessor` | First checks `chunk.additional_kwargs.get("reasoning_content")` and yields a `thinking` SSE event. Then handles typed `thinking` and `reasoning` content blocks with a per-LLM-call dedupe guard. If reasoning was already streamed for the current LLM call, the final model-end Responses reasoning block is not replayed live, avoiding a rough token stream followed by a duplicate full-summary thought. Plain answer blocks of type `text` or `output_text`, plus provider-emitted bare string blocks, stream as `response` so pre-tool commentary stays visible. Text chunks are passed through a small inline `<think>` sanitizer so provider leaks are not rendered as answer text; `inline_thinking_*` diagnostics log when that sanitizer temporarily holds or releases text. |
| `nymeria/core/agent.py`, `get_conversation_history()` | Rehydrates saved reasoning into history `steps`. Anthropic thinking is read from typed content blocks; OpenAI-compatible reasoning is read from `AIMessage.additional_kwargs["reasoning_content"]`, `["reasoning_details"]`, or legacy `"reasoning"`; Responses reasoning is read from `AIMessage.content` reasoning `summary` and `content` blocks. Multiple `summary_text` sections in one Responses reasoning block are joined into one `thinking` step. Text content is sanitized before display. |
| `nymeria/api/routers/chat.py`, `/chat` SSE handler | Serialises `{"type": "thinking", "content": ...}` into the on-the-wire SSE line the frontend consumes. No special-casing per provider. |
| `nymeria-desktop/src/lib/services/api.svelte.ts` | Parses SSE, dispatches `thinking` events to the chat store. |
| `nymeria-desktop/src/lib/components/chat/ThinkingBlock.svelte` (or equivalent) | Renders the live-collapsing dropdown. Provider-agnostic. |
| `CLIProxyAPI-main/internal/translator/codex/openai/chat-completions/codex_openai_response.go` (upstream, not our code) | The CLIProxy-side translation (line numbers as vendored at v8.0.29). Line 146 maps `response.reasoning_summary_text.delta` (and `response.reasoning_text.delta`) → `choices[0].delta.reasoning_content`. Line 151 emits `\n\n` as a section separator on the matching `.done` events. |

## Provider compatibility matrix

| Provider / model | Endpoint langchain uses | Wire format | Works with our code? |
| --- | --- | --- | --- |
| Anthropic direct | `/v1/messages` | typed blocks in `content` | ✅ yes (existing Anthropic path) |
| Anthropic via pinned CLIProxy | `/v1/messages` | typed blocks in `content`; visible thinking requires `Anthropic-Beta` without `redact-thinking-2026-02-12` | ✅ yes |
| Google Gemini (`provider="google"`) | `langchain-google-genai` native | typed `thinking`/`text` content blocks plus thought signatures | ✅ yes; Gemini 3+ thought signatures round-trip natively on tool follow-ups (the primary correctness driver for the partner-package adoption) |
| AWS Bedrock (`provider="bedrock"`) | `langchain-aws` Converse API | `{"type": "reasoning", ...}` content blocks via the Bedrock Converse `thinking` parameter | ✅ yes; uses boto3 default credential chain |
| Ollama native (`provider="ollama"`, `provider_route="native"`) | `langchain-ollama` `/api/chat` | `reasoning_content` in `additional_kwargs`, native `<think>` rescue | ✅ yes; `reasoning` toggle (bool or low/medium/high for gpt-oss) wired automatically when extended thinking is enabled |
| Ollama OpenAI-compatible (`provider="ollama"`, `provider_route="openai_compat"`) | `/v1/chat/completions` | OpenAI-compatible chat deltas; reasoning support depends on the local Ollama shim | ⚠ compatibility route; prefer native when thinking is enabled |
| CLIProxy GPT-5.5 sidecar with `openai_api_mode="chat_completions"` | `/v1/chat/completions` | `delta.reasoning_content` (plaintext summary, translated from upstream) | ✅ yes, via subclass; not recommended if thinking is enabled |
| CLIProxy GPT-5.5 sidecar with default `openai_api_mode="responses"` | `/v1/responses` | typed `reasoning` summary blocks + `resp_*` id | ✅ yes, with checkpoint replay |
| Antigravity via CLIProxy (`provider="google"`, native route since 2026-08-07) | `{base}/v1beta/models/{id}:streamGenerateContent` | native `{"thought":true}` parts (langchain thinking blocks) | ✅ live streaming yes; multi-turn passback is FULL: real functionCall `thoughtSignature`s round-trip verbatim through the proxy's near-passthrough gemini translator (dropped signatures are the documented cause of Gemini 3's prose-instead-of-tool-calls decay on long loops). "off" pairs the floor level with `include_thoughts=false` (the typed field has no `none`). Study: `private/cliproxy-gemini-native-inbound-2026-08.md` |
| Gemini via CLIProxy openai-compat targets (gemini-cli, and antigravity threads configured before 2026-08-07; `provider="openai"`, `openai_api_mode="chat_completions"`) | `/v1/chat/completions` | `delta.reasoning_content`, emitted only when an effort level is on the wire (since 2026-08-05 `/think on` sends one; before that the branch ignored `extended_thinking` and thinking never streamed) | ✅ live streaming yes; multi-turn passback is `none` (thought signatures cannot ride this wire; the proxy stamps the bypass sentinel on every replayed call). Effort ladders are wire-honest: gemini-3 pro ids offer off/low/high (medium hard-400s at the proxy), and "off" sends the explicit `none`, which hides thoughts and floors the level, because omission leaves the model thinking invisibly |
| Kimi via CLIProxy (`provider="openai"`, `openai_api_mode="chat_completions"`, kimi model id) | `/v1/chat/completions` | `delta.reasoning_content` verbatim (the proxy's kimi chat pair is a byte-level passthrough to Moonshot; no signatures exist on this channel) | ✅ live streaming yes; multi-turn passback is flat `reasoning_content` echoed on EVERY assistant turn (mode `all`, keyed on the CLIProxy base URL plus the kimi model id since 2026-08-07). The echo is load-bearing: without it the proxy fabricates `reasoning_content` on tool-call turns (an earlier turn's trace, the visible text, or `"[reasoning unavailable]"`). Effort: level wire low/high (k3 adds max), "off" sends the explicit `none` (maps to `thinking:{type:"disabled"}`). Audit: `private/cliproxy-kimi-channel-audit-2026-08.md` |
| Grok via CLIProxy (`provider="openai"`, `openai_api_mode="responses"` since 2026-08-07, grok model id) | `/v1/responses` | typed `reasoning` summary blocks, passed through byte-for-byte (the xai channel's upstream format is codex); `encrypted_content` is always absent, the executor strips its include | ✅ live streaming yes; multi-turn passback is Responses-items replay, UNSIGNED (plaintext fidelity: no signature ever exists on this channel). Effort: none/low/medium/high only (minimal/xhigh/max hard-400 at the proxy); only grok-4.3 advertises off. grok-4.5 thinks invisibly on the pinned v7.1.61 proxy (reasoning config deleted; the v7.2.x upgrade in backlog #151 unlocks it). Audit: `private/cliproxy-xai-channel-audit-2026-08.md` |
| OpenRouter with default `openai_api_mode="responses"` | `/api/v1/responses` | typed `reasoning` summaries; OpenRouter may also stream `response.reasoning.delta` / `response.reasoning_text.delta` or finalize Claude reasoning in `reasoning.content[].text` | ✅ yes, with stateless full-history replay, OpenRouter history normalization, and inline `<think>` leak stripping |
| OpenRouter DeepSeek-R1 / Qwen thinking / Claude-via-OR with `openai_api_mode="chat_completions"` and `reasoning.enabled=true` | `/chat/completions` | `delta.reasoning` and/or `delta.reasoning_details` | ✅ yes, via subclass; prior OpenRouter assistant reasoning is replayed with `message.reasoning_details` when available |
| Pure OpenAI reasoning models via `openai.com` with default `openai_api_mode="responses"` | `/v1/responses` | Typed reasoning blocks; summary optional and often empty | ✅ surfaces plaintext summaries when present |
| gpt-5-pro family, gpt-5.2-pro, gpt-5.4-pro, any `*codex*` name  -  direct (not via CLIProxy) | `/v1/responses` (auto-switched by langchain-openai `_model_prefers_responses_api`) | Typed reasoning blocks; summary optional and often empty; raw reasoning is encrypted | ✅ surfaces plaintext summaries when present |
| DeepSeek direct (`provider="deepseek"`) | `/v1/chat/completions` via `ChatOpenAIWithReasoning` subclass | `delta.reasoning_content` | ⚠ unverified tier; `langchain-deepseek` 1.0.1 fails on tool follow-ups (#34166, #34436), so Nymeria keeps DeepSeek on the OpenAI-compat subclass which correctly echoes `reasoning_content` back |
| xAI Grok 4/4.1 (`provider="xai"`) | `/v1/responses` | typed `reasoning` summaries; Grok 4.1 surfaces only the initial Thinking token | ⚠ unverified tier; `langchain-xai` 1.2.2 does not yet expose Grok 4.1 full reasoning (#35224) |
| Mistral Magistral (`provider="mistral"`) | `/v1/chat/completions` | chain-of-thought interleaved in main content; no native reasoning block | ⚠ unverified tier; multi-turn reasoning round-trip is not guaranteed |

The CLIProxy sidecar does not trigger langchain-openai's built-in Responses auto-switch for `gpt-5.5` because the model name does not match any prefix in `_RESPONSES_API_ONLY_PREFIXES` (`gpt-5-pro`, `gpt-5.2-pro`, `gpt-5.4-pro`) and does not contain `codex`. Nymeria's default `openai_api_mode="responses"` forces the correct endpoint anyway; `chat_completions` remains available as a compatibility override.

## Sidecar requirements for reasoning to keep working

If the GPT-5.5 proxy sidecar gets wiped and you're rebuilding from scratch, the **reasoning-translation** behaviour requires the following to line up. All of them are already satisfied by the standard sidecar setup procedure, but it's worth stating them explicitly because they're the failure points:

1. **Image version ≥ v6.9.36.** The Codex→chat-completions reasoning translator at `internal/translator/codex/openai/chat-completions/codex_openai_response.go` (line 146 as vendored at v8.0.29) was added in that release. Older images (including the pinned `v6.9.0` Claude proxy) do not have it and will strip reasoning before it reaches Nymeria. Use `eceasy/cli-proxy-api:latest` for the sidecar  -  it bumps as new Codex models land.
2. **`config.yaml` has a non-empty `api-keys:` list.** CLIProxy's local gatekeeper. The value isn't upstream auth  -  it's what you paste into the thread's "API Key" field. See `CLIProxyAPI-main/config.nymeria.example.yaml` for the expected shape.
3. **A valid Codex OAuth token in `auths/`.** Generated via the `-codex-device-login -no-browser` flow. This is the subscription-side auth. Upstream reasoning visibility depends on this account's model access  -  Plus-tier gives `gpt-5.5` with reasoning summaries; free tier currently does not.
4. **The sidecar container is attached to the `nymeria_nymeria-network` Docker network.** `docker network connect nymeria_nymeria-network cli-proxy-api-latest`. Without this, the Nymeria API container resolves `http://cli-proxy-api-latest:8317` → no route. Per-thread `base_url` would have to switch to a host-routable address (`http://host.docker.internal:8318/v1`) as a fallback.

Given those four, reasoning streaming works immediately  -  no Python or Svelte change is ever needed after a sidecar rebuild.

## Debugging

### Is Anthropic CLIProxy redacting thinking?

Run the CLIProxy smoke test with the optional thinking probe:

```bash
python3 Nymeria/tools/check_cliproxy_cloak.py \
  --base-url http://localhost:8318 \
  --api-key cpx-<your-claude-gatekeeper-key> \
  --auth-dir CLIProxyAPI-main/temp/latest/auths \
  --check-thinking
```

Expected: the thinking probe reports at least one `thinking_delta`. If it reports only `signature_delta`, check that `_create_anthropic_llm()` is sending the explicit `Anthropic-Beta` header that overrides the thinking-redaction beta, and verify the proxy request log does not include `redact-thinking-2026-02-12`.

### Is CLIProxy emitting reasoning at all?

```bash
curl -s -N -X POST http://localhost:8318/v1/chat/completions \
  -H "Authorization: Bearer <your-cliproxy-gatekeeper-key>" \
  -H "Content-Type: application/json" \
  -d '{"model":"gpt-5.5","stream":true,"reasoning_effort":"high",
       "messages":[{"role":"user","content":"Think step by step: what is 17*23?"}]}' \
  2>/dev/null | grep -o '"reasoning_content":"[^"]*"' | head -10
```

Expected: ten `"reasoning_content":"..."` lines. If you get none:
- Try `reasoning_effort: "medium"` or `"high"`  -  low-effort often skips reasoning entirely on trivial prompts.
- Check `docker logs cli-proxy-api-latest --tail 60` for `Suspended client ... quota` or `model_cooldown` lines. If present, `docker restart cli-proxy-api-latest` clears in-memory suspension, then retry.
- Check the auth token is for a Plus-tier Codex account. Free-tier Codex OAuth tokens do not receive reasoning summaries.

### Is the subclass capturing reasoning?

```bash
docker exec -i nymeria-api python - <<'PY'
from nymeria.vendor.react_agent.providers import ChatOpenAIWithReasoning
llm = ChatOpenAIWithReasoning(
    model='gpt-5.5',
    api_key='<your-cliproxy-gatekeeper-key>',
    base_url='http://cli-proxy-api-latest:8317/v1',
    model_kwargs={'reasoning_effort': 'high'},
)
rc = []
for chunk in llm.stream('Think hard: what is 17*23?'):
    r = (chunk.additional_kwargs or {}).get('reasoning_content')
    if r:
        rc.append(r)
print('reasoning chunks:', len(rc))
print('preview:', ''.join(rc)[:200])
PY
```

Expected: 20+ chunks and a plaintext preview. If `reasoning chunks: 0` but the curl above shows the wire has them, the subclass isn't being used  -  check `_create_openai_llm` and `_create_openrouter_llm` in providers.py both instantiate `ChatOpenAIWithReasoning`.

### Is the agent emitting thinking SSE events?

Send a chat with `curl -N http://localhost:8000/chat ... --data-raw '{...}'` to a thread configured for the sidecar, then `grep -E '"type":"thinking"|"type":"response"'` the stream. You should see `data:` frames containing `"type":"thinking"` interleaved with `"type":"response"`.

### Is the frontend rendering them?

Open devtools → Network → the `/chat` streaming request. Confirm SSE `data:` frames with `"type":"thinking"` are arriving. If they are but the dropdown isn't appearing, the regression is in the frontend (chat store or ThinkingBlock), not the backend.

### Is history rehydrating saved reasoning?

Load the thread history and inspect assistant `steps`:

```bash
# $NYMERIA_TOKEN is your per-user account token (`nym_…`); see docs/agent-systems/accounts.md.
curl -s http://localhost:8000/threads/<thread_id>/history \
  -H "Authorization: Bearer $NYMERIA_TOKEN" \
  | jq '.messages[] | select(.role=="assistant") | {content_len:(.content|length), steps}'
```

Expected for a GPT-5.5 sidecar turn: a `steps` array with a `thinking` entry before the final `response` entry. If live streaming showed thinking but history has no `thinking` step, check whether the saved `AIMessage` has `additional_kwargs.reasoning_content`.

## Known limitations

- **Responses summary availability.** Some providers return only encrypted reasoning or empty summaries. Nymeria displays plaintext Responses reasoning only when the provider exposes it as `summary`, `reasoning_text`, or another plaintext reasoning field.
- **Inline thinking leaks are discarded.** If a provider sends `<think>` markup as normal answer text, Nymeria strips it from display and replay instead of treating it as authoritative reasoning history.
- **No implicit endpoint fallback.** If OpenRouter's beta Responses endpoint rejects a model/request, Nymeria surfaces that provider error. Switch the global or per-thread API Mode to `chat_completions` when you intentionally want the older endpoint.
- **Provider-specific reasoning continuation outside OpenAI Responses.** OpenRouter chat-completions reasoning replay is implemented for `message.reasoning_details` / `message.reasoning`. Other OpenAI-compatible servers may stream/display reasoning through `reasoning_content`, but Nymeria does not add those nonstandard fields back into later requests unless the base URL is OpenRouter.

## Reasoning-passback observability

Streaming reasoning to the frontend (above) is separate from *reasoning
passback*: replaying a prior assistant turn's reasoning back to the model on
later requests, in the field that provider expects, so the model sees its own
earlier chain of thought. Passback is wired but takes five shapes, and on plain
`/v1/chat/completions` against an unmapped provider it is silently dropped.
Nymeria exposes whether it is active for the current provider/model without
sending a probe request.

### Mechanisms

| Mechanism | When | Fidelity | Replayed on |
| --- | --- | --- | --- |
| `anthropic_thinking` | `provider=anthropic`, or any gateway via the `anthropic_messages` route | signed | every turn |
| `responses_items` | `openai_api_mode=responses` and the provider advertises Responses | signed / encrypted; one exception: PLAINTEXT for grok via CLIProxy, whose channel never returns encrypted content | every turn |
| `openrouter_reasoning_details` | OpenRouter, Vercel AI Gateway, AIHubMix on chat-completions | signed | every turn |
| `flat_reasoning_content` | DeepSeek, Alibaba/Qwen, Baseten, LiteLLM, Together, Novita, Fireworks, Moonshot, native Ollama, and kimi models via CLIProxy (keyed on the proxy base URL plus the model id since 2026-08-07) | plaintext | every turn, or tool-call turns only |
| `gemini_thought_signatures` / `bedrock_reasoning` | native Google / Bedrock partner packages | signed | every turn |
| `none` | any other OpenAI-compatible provider on `chat_completions`, including CLIProxy's legacy gemini-cli target (and antigravity threads configured before the 2026-08-07 native-route switch) | none | reasoning is dropped |

### How it is determined (drift-proof)

`vendor/react_agent/reasoning_passback.py::classify_reasoning_passback(config)`
resolves the mechanism by **re-using the same predicate functions the wire path
uses** (`_supports_openrouter_style_reasoning_replay`,
`_flat_reasoning_content_replay_mode`, `provider_supports_responses`,
`provider_supports_route`, `resolve_provider_route`) plus
`model_capabilities.supported_reasoning_efforts`. A displayed status therefore
cannot disagree with what actually goes on the wire. It returns a `mechanism`,
`fidelity` (signed / plaintext / none), replay `scope` (all turns vs tool-call
turns only), `reasoning_enabled`, a `status`, the provider-spec `verified`
marker, and human `caveats`. No network call.

Status vocabulary:

- `not_applicable` — reasoning is off, or the model cannot reason (nothing to replay).
- `dropped` — reasoning is on but this provider/API mode has no passback wiring (the failure case).
- `wired` — a mechanism exists but has not yet been observed on a real turn.
- `active` — the passive recorder confirmed a real turn replayed prior reasoning.

### Passive live confirmation

The model node (`nodes.py::_prepare_messages`, gated on the per-turn
`configurable["reasoning_passback"]` marker set by `NymeriaAgent.astream`/`chat`,
so side-channel graph runs are excluded) observes whether prior-turn reasoning
was present to replay and records it in a small in-process store keyed by
`thread_id`. Read surfaces upgrade `wired → active` only when the recorded
mechanism matches the currently-classified one (config-change safe). The store
is in-memory (lost on restart, re-confirmed on the next turn). This is correct
because the API process is the only agent runtime.

### Surfaces

- **`/provider reasoning-passback`** (alias `/provider passback`): prints the
  active thread's mechanism, fidelity, replay scope, reasoning-enabled, status
  (with last-confirmed time when `active`), the `verified` marker, and caveats.
  Thread-scoped when a thread is active, else global.
- **Thread overview**: the per-thread `llm.reasoning_passback` object
  (`api/thread_overview.py`) carries the same fields for any client to read.
- **Provider catalog**: `GET /settings/llm/providers` exposes the durable
  `reasoning_passback_verified` marker per provider (a live-smoke-test flag,
  seeded for `anthropic` and `openai`; the active mechanism is always computed
  at runtime, never a static per-spec value).

### What a replayed Claude block carries

The text of a `thinking` block is a server-written summary and is not what the
model reads back. The `signature` is: it holds the full reasoning, encrypted,
and the API decrypts it on replay. So passback works although no client, and
no log, ever sees the reasoning itself. Measured 2026-12-24 through CLIProxy
v8.0.29:

- Opus 4.6, asked to pick a number privately and call a tool, then asked for
  the number with its block replayed as an EMPTY `thinking` string plus the
  signature: right 9 of 9 times. With the block left out it said it no longer
  had the number, 6 of 6. The same test over two turns of a Nymeria thread
  was right 3 of 3.
- Opus 5.6 and 5.5 refuse that question (`reasoning_extraction`), so for them
  the evidence is the token count: replaying a block added 310 to 515 input
  tokens over a summary of about 110 to 160, and exactly as many with the
  summary blanked.
- Haiku 4.5 did not recall across a new user message, block or no block.

### Preserved-thinking binding (Claude)

Some Claude models bind each replayed `thinking` block to the exact request
prefix it was written after: the top-level `system`, the `tools` array, and
every earlier message (measured 2026-10-15: Opus 5.5, Fable 5.1 and Haiku 5.5
bind; Opus 4.8, Opus 5, Fable 5, Sonnet 5 and Haiku 4.5 do not; Sonnet 5.5
binds too, seen in the 2026-11 proxy logs). If that
prefix changes under a live thread (a deploy that re-renders a tool
description or `soul.md`, a mid-turn tool rebind, `/prune`), the API either
silently drops the stale blocks, reporting each in the response's
`input_transformations` (on a stream: `message_start.message`), or rejects
the request with a 400 "... bound to a different conversation ...". The model
then continues without that earlier reasoning, so a stable prefix is what
keeps passback effective.

Only blocks written AFTER the change point go stale (measured 2026-10-16,
Opus 5.5 through CLIProxy v8.0.29, three thinking turns replayed with one
edit each): editing the newest message, or an assistant's text after its own
thinking, drops nothing; editing a middle user message drops only the blocks
after it; editing the first message or one word of `system` drops all of them.
`tools` and `system` precede every message, so a tool bind, unbind or TTL
expiry stales every block in the thread, while an image-window slide or
`/prune` stales only the blocks after the rewritten message. Passback resumes
with the next block written after the change. A dropped block is not gone for
good: the verdict follows the request, so when the `system` and `tools` a
block was written under come back (a hot-loaded tool unloads, a TTL lapses),
the API accepts it again (measured 2026-11-24: 86 of 606 blocks reported
stale in eight days of proxy logs were later accepted, and a live thread
toggling one tool showed the same).

Nymeria's handling (`vendor/react_agent/thinking_binding.py`, wired in
`nodes.py`):

- A binding 400 is retried in place with
  `thinking.block_binding.prefix_mismatch_behavior: "drop_block"`, which the
  thread keeps sending for the life of the process (an endpoint that rejects
  the field makes it forget again). A 400 for a damaged signature is retried
  with the earlier thinking withheld. Neither switches providers.
- The user is told, once, on the final answer of the turn: a short italic
  note says earlier reasoning could not be reused. It comes from newly
  dropped blocks in `input_transformations` (or, when a recovery retry's
  response reports nothing, from the retry itself), is attached to the
  persisted message, and is re-emitted live as a trailing `response` chunk
  alongside the `thinking_reasoning_dropped` SSE event. Dream turns and
  compaction calls never carry it.
- That note is for the person reading the thread and is never sent back to a
  model: it stays in the stored message (history, every frontend), and the
  agent node removes it from the copy of history it replays. Replayed, it
  reads as the assistant talking about its own lost private reasoning, and
  Opus 5.5 refused the next turn with `stop_details.category:
  reasoning_extraction`. Measured 2026-11-24 over eight days of proxy logs:
  all 37 refusals had the note in the replayed history (36 of 100
  turn-opening requests), and none of the 1,346 requests without it was
  refused, stale blocks or not. The stale blocks themselves are harmless
  beyond the lost reasoning: the API drops them before the model reads them.
  A stored note is matched by its text, so threads written before the fix
  are covered without a migration; rewording a note means ADDING the new
  wording to the pattern in `thinking_binding.py`, never replacing the old.
- "Newly dropped" is judged by block path against the report stored on the
  newest assistant message by the same model, so a restart or a fallback
  round trip does not repeat the note, and a rewind before it is shown does
  not double it (regenerating the answer that carried it shows it again).
  History with no stored report (written before the proxy forwarded
  thinking) is accepted silently, so upgrading the proxy announces nothing;
  after a binding 400 the retried response's drops are announced even then.
- The compaction token estimate sizes a replayed block from its signature
  length (billed input tracks the original reasoning, not the stored
  summary).

Through CLIProxy, Claude 5-family thinking replay needs v7.2.158 or later
(v7.1.61 strips those blocks before forwarding).

## Related docs

- [architecture.md](../getting-started/architecture.md)  -  overall SSE event protocol and streaming model.
- [configuration.md](../configuration.md)  -  per-thread LLM config fields (`provider`, `base_url`, `api_key`, `reasoning_effort`, `extended_thinking`).
