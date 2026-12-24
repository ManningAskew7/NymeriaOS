# Desktop vs Mobile  -  Cross-Platform Reference

This document maps the major desktop app areas (`/nymeria-desktop`) to their mobile counterparts (`/nymeria-mobile`) and documents the important differences. It is a maintenance guide, not a byte-for-byte file inventory, because the two codebases have already diverged in a number of platform-specific and feature-specific areas.

There is a third client surface with no codebase of its own: the backend serves the desktop app's static build as a full web client (see [web-client.md](web-client.md)). Anything added to the desktop app ships in the web client automatically, so desktop-only OS affordances must hide or fail soft without Tauri.

**Drift checker**: `python scripts/check_cross_app_drift.py` enforces that shared files stay in sync and new overlap files are classified. It runs in CI and flags exact-match files that have drifted and unclassified new overlaps. Add new shared files to `EXACT_MATCH` or `KNOWN_DRIFT` in the script.

## Shared-Code Strategy

Nymeria intentionally uses **drift-checked parallel implementations** for
desktop/mobile UI instead of a local `@nymeria/ui` or `packages/ui` source
package. The apps share business concepts, Svelte 5 patterns, type shapes, and
some byte-identical helpers, but their shells, lifecycle behavior, interaction
models, native integrations, and touch/keyboard constraints differ enough that
forcing a shared component package would add coupling before it removes much
maintenance work.

Use this policy when adding or changing cross-platform frontend code:

1. Put genuinely platform-neutral files in `EXACT_MATCH` in
   `scripts/check_cross_app_drift.py`. The current low-risk set already
   includes `themes.ts`, file/TODO utilities, simple common components such as
   `Spinner` and `Collapsible`, the `actions/focus.ts` focus helpers, and
   small shared stores such as `chatAppBindings`, `models`, `serverSettings`,
   and `threadConfig`.
2. Put files with real platform differences in `KNOWN_DRIFT` and document the
   reason in this guide.
3. If a known-drift file becomes byte-identical, promote it to `EXACT_MATCH`
   after confirming the shared behavior is intentional.
4. If a new file exists in both apps and is not classified, CI fails until the
   ownership decision is explicit.

## Quick Reference

| Category | Desktop | Mobile |
|----------|---------|--------|
| **Framework** | Tauri 2.x + SvelteKit | Capacitor 6.x + SvelteKit |
| **Native shell** | Rust Tauri shell | Android/iOS (Capacitor) |
| **Adapter** | `adapter-static` (SPA) | `adapter-static` (SPA) |
| **Svelte version** | 5.0.0 (runes) | 5.0.0 (runes) |
| **Dev port** | 1420 | 5173 |
| **Window sizing** | 1400x900, min 1000x600 | Full-screen mobile viewport |
| **Layout model** | 3-panel flexbox, collapsible sidebars | 3-panel horizontal scroll-snap |
| **Navigation** | Keyboard shortcuts (Ctrl+B, Ctrl+Shift+B) | Swipe gestures + panel dots |
| **Default API URL** | `http://localhost:8000` | Empty (user configures network address) |

---

## File-by-File Comparison

### Shared core areas

A lot of business logic is still conceptually shared across desktop and mobile, especially around chat, threads, tools, triggers, MCP, and API interaction. But these files are **no longer safe to assume byte-identical**.

In practice:
- treat shared stores and services as **parallel implementations with substantial overlap**
- compare before copying changes
- replicate logic intentionally instead of assuming a blind file copy is correct

This matters because the apps now differ in several real ways, including:
- mobile lifecycle handling (`@capacitor/app`, Preferences backup/restore, back button handling)
- mobile haptics and keyboard state
- desktop-only Tauri startup readiness state; release builds enter
  client-only mode immediately, while source-checkout dev can still manage a
  local backend process
- desktop-only CLIProxy integration
- different component organization in a few areas
- some store and type files already diverging in content, not just comments

> **Important**: The underlying concepts are often shared, but this document should be used as a synchronization guide, not proof that files are identical.

---

### Files with Minor Differences

#### `stores/config.svelte.ts`

The default `apiUrl` still differs by platform, but this is no longer the only difference worth assuming. Treat it as mostly-shared logic that still needs comparison before copying.

| | Desktop | Mobile |
|-|---------|--------|
| Default `apiUrl` | `'http://localhost:8000'` | `''` (empty) |
| Reset `apiUrl` | `'http://localhost:8000'` | `''` |
| Backend-served browser setup | Probes same-origin `/health` and fills the URL with the current origin when valid | Not enabled; mobile still requires a network address |
| Setup gate | `needsSetup` is true when setup is incomplete or URL/token is blank | Same |
| `/me` 401 handling | Clears token, setup flag, identity, and identity scope | Same |

**When changing**: replicate configuration logic carefully, while preserving platform-specific defaults and any mobile setup behavior tied to first-run connection flow.

User-scoped API helpers and stores must stay in sync across both apps. The API service resolves optional `userId` arguments from `configStore.identity?.id`. The identity scope is the normalized backend URL plus the account id (`utils/identityScope.ts`, EXACT_MATCH), and the reload hooks fire on every scope change and twice on every connection switch: synchronously BEFORE the repoint (`configStore.beginConnectionSwitch(url)`, so nothing the old backend served is readable while the new one's `/me` is in flight) and again once it resolves (`refreshIdentity({ forceReload: true })`), because every backend names its owner `default` (#242). Every store holding something a backend served registers `registerIdentityReloadHook`, clears its values there, and guards its async loads and mutations with an identity generation so stale responses from the previous backend or account cannot repopulate state after a switch; a component's own copy (the settings panels' GET /settings snapshot) uses `stores/backendScopedValue.svelte.ts` for the same contract. The hook tests are split the same way as the stores: `stores/backendScopedStores.test.ts` (EXACT_MATCH stores) and `stores/backendScopedStores.platform.test.ts` (per-app stores).

#### `services/api.svelte.ts` and `services/api/`

Both apps now use the same modular API service layout:

| File | Drift policy | Notes |
|------|--------------|-------|
| `services/api.svelte.ts` | EXACT_MATCH | Compatibility entrypoint; re-exports from `services/api/index.ts`. |
| `services/api/index.ts` | EXACT_MATCH | Constructs the concrete `NymeriaAPI` facade from the domain class chain. |
| `services/api/credentials.ts` | EXACT_MATCH | Shared credential-vault API client. |
| `services/api/commands.ts` | EXACT_MATCH | Shared slash-command execute/list API client used by chat input autocomplete. It derives `surface` at runtime so the file remains identical. On a failed execute only a 401 raises a toast; the command-result card is the one error surface otherwise (backlog #135). |
| `services/api/*.ts` domain modules | KNOWN_DRIFT | Same module names and inheritance order, but the desktop API surface is still a superset in a few administrative areas. |
| `stores/credentials.svelte.ts` | EXACT_MATCH | Shared credential-vault state and actions. |
| `stores/commands.svelte.ts` | EXACT_MATCH | The one client-side slash-command catalog cache (backlog #135): one memoized `GET /commands` fetch serves the composer palette and the chat-stream routing fork, with a static fallback root set (`/continue` is the halted-turn re-drive; `/resume` opens a thread now) and a 15s retry window on failure. `refresh()` re-reads the catalog without blanking the list (newest request wins). The chat-stream routing list includes one-token aliases of chat-stream commands (`/btw`, `/compress`, listed and user aliases); the chat route respells them. |
| `utils/commandSearch.ts` | EXACT_MATCH | The palette model shared by both composers: when the composer text counts as a command being typed (kept across spaces), which rows show and in what order (exact name, the subcommands of a family named exactly, name prefix, listed alias, plain alias, name substring, description; essentials first inside each rank), what a row inserts (a trailing space only where arguments or subcommands can follow), and each row's marker from the catalog's `on_enter` ("shows", "input", "runs", "asks"; no marker from an older backend). An alias row names its target and replaces the canonical row only when it outranks it. Deliberately not the fuzzy `toolSearch` scorer. |
| `utils/inputTips.ts` | EXACT_MATCH | The rotating composer tip copy; `desktopOnly` flags mark desktop-chrome tips mobile filters out. |
| `stores/newChat.svelte.ts`, `utils/newChat.ts`, `components/chat/StarterQuestion.svelte` | EXACT_MATCH | The new-chat page: loads `GET /overview` when the page opens, cycles the starter questions (held while typing, hovered or focused, in a hidden window, and under reduced motion), and words the account line. The page around it differs: desktop moves its one composer to the middle of the pane, focuses it and puts the question's prompt in the placeholder; mobile shows the question in place of the transcript, with the composer at the bottom and no focus taken. |
| `stores/threads.svelte.ts`: the reserved thread | same code, KNOWN_DRIFT file | `pageThreadId`/`pageThread` name the open thread or the id the new-chat page works on; use them for settings, chips, commands and attachment checks, and `currentThreadId` for anything about messages. `createThread()` (first message) and a list sync that shows the id (a setting or command wrote to it) are the only two ways it becomes a row. Pinned by the shared `threads.draft.test.ts` and `openNewChat.test.ts`. |
| `components/chat/InputHintTips.svelte` | KNOWN_DRIFT | Tip presentation: desktop has hover-pause, clip tooltip, and the elbow connector; mobile is a plain line above the composer. |
| `utils/toolSearch.ts` | EXACT_MATCH | Local fuzzy scorer used by tool panels for fast typeahead before backend search is needed. |
| `utils/transitions.ts` | EXACT_MATCH | Shared dropdown and collapsible slide timing constants. |
| `utils/identityScope.ts` | EXACT_MATCH | The client storage scope (#242): backend URL normalization, the `{base}-{accountId}@{backend}` key format (provisional `{base}-@{backend}` while a switch waits for `/me`, and at boot for a signed-in config with no account: `resumedScope`), scope compare, and the once-only carry-forward that drops stale older-format keys. The config stores own the live scope. |
| `stores/backendScopedValue.svelte.ts` | EXACT_MATCH | A component-held copy of backend-served data (both settings panels' GET /settings snapshot, which their Save sends back whole): dropped on every identity reload hook, generation-guarded loads. |
| `services/threadStateRefresh.ts`, `services/liveThreadState.ts` | EXACT_MATCH | The refresh after a typed slash command or a Thread Settings write (Save, Reset, hold Revert; desktop's route apply) (#440): context stats first (the resolver evicts an expired hold), then the thread config, plus the server settings; stats land only on the open thread, nothing after a connection switch. The first is pure (deps injected), the second binds it to the stores. A typed command that resolves to the `/alias` family also re-reads the command catalog, so a new user alias appears in the palette without a restart. |
| `utils/fallbackHold.ts` | EXACT_MATCH | What a hold Revert restores and its button label (#236), and the header hold chip (#441): hidden once `expiresAt` passes, description names the revert target, never the hold's source. |
| `stores/models.svelte.ts` | EXACT_MATCH | OpenRouter model metadata: a non-empty catalog latches for the connection; an empty or failed load is retried at most once per 60 s (the backend's failure-cache TTL), so panel effects cannot loop on it (#445). |
| `stores/mcpServers.svelte.ts` | KNOWN_DRIFT | Same load path in both (desktop adds upload preview): a failed load latches `loaded` + `error`, a 403 latches a silent `forbidden`, a known non-admin never asks; `refresh()` asks again (#445). |
| `components/credentials/CredentialManagerPanel.svelte` | EXACT_MATCH | Platform-neutral saved-connections manager used in both settings panels. |
| `components/notifications/index.ts` | KNOWN_DRIFT | Desktop exports notification profile/destination editors and the full panel; mobile only exports its notification center/item subset. |

Both `chat.ts` clients route direct-stream replay gaps through `consumeTurnStream`
before rendering. A regular turn enters history recovery, including when its
start frame was evicted. A dispatched turn preserves its inline partial and
target link and shows a loss message, since caller history cannot reconcile the
target's turn.

The shared module chain is:
`base -> system -> accounts -> credentials -> chat -> threads -> todos -> tools -> mcp -> thread-config -> skills -> triggers -> commands -> reporting`.

When adding or changing an endpoint wrapper, edit the relevant domain module in
both apps instead of adding code to `api.svelte.ts`. Compare the two module
implementations before copying: mobile intentionally keeps some platform-specific
behavior, such as its history mapper only materializing legacy
`intermediateContent`/`toolCalls` fields when a message has no `steps`.

#### `routes/+layout.ts`

Functionally identical  -  both export `ssr = false`. Only the comment differs (Tauri vs Capacitor).

---

### Files with Significant Differences

These files share core logic but have platform-specific adaptations. When making changes, you need to understand what's shared vs. what's platform-specific.

#### `stores/ui.svelte.ts`  -  Completely Different

| Aspect | Desktop | Mobile |
|--------|---------|--------|
| **Paradigm** | Binary collapse: `sidebarCollapsed`, `rightPanelCollapsed` | 3-panel swipe: `activePanel` (`'left' \| 'chat' \| 'right'`) |
| **Navigation** | `toggleSidebar()`, `toggleRightPanel()` | `goToPanel()`, `goToChat()`, `syncFromScroll()` |
| **Storage key** | `nymeria-ui` | `nymeria-ui-mobile` |
| **Extra state** | None | `keyboardVisible`, `keyboardHeight`, `scrollContainer` ref |
| **CSS integration** | None | Sets `--keyboard-height` CSS variable |

**When changing**: These are independent implementations. Changes to one rarely need replication.

#### `components/chat/InputBar.svelte`

**Same core**: `inputValue`, `pendingFiles`, file validation, `addFiles()`, `removeFile()`, paste handler, `FilePreview`/`ImageModal` sub-components, error banner.

| Aspect | Desktop | Mobile |
|--------|---------|--------|
| **Send shortcut** | `Ctrl/Cmd + Enter` | `Enter` (Shift+Enter for newline) |
| **File input** | Drag-and-drop + file picker + paste | Camera + file picker + paste (no drag-and-drop) |
| **Camera** | Not available | `@capacitor/camera` integration |
| **Haptics** | None | `hapticImpact('light')` on send |
| **Textarea max height** | 200px | 120px |
| **Font size** | `var(--font-size-base)` | `16px` (prevents iOS auto-zoom) |
| **Send button** | Rectangle `<Button>` component | Circle (44x44px) with scale animation |
| **Layout order** | Textarea → Attach → Send | Attach + Camera → Textarea → Send |
| **Container style** | Glassmorphism + focus glow | Flat `border-top`, solid background |
| **Keyboard padding** | None | `padding-bottom: var(--keyboard-height)` |
| **Hint text** | "Press Ctrl+Enter to send" row | None |
| **Drop overlay** | Present | Not present |
| **Touch targets** | Standard | 44px minimum |

**When changing**: Changes to file processing logic, the `addFiles`/`removeFile` functions, or the file validation flow should be replicated. UI layout and interaction changes are platform-specific.

#### Edit and rewind on user bubbles (`MessageBubble.svelte` + `utils/rewind.ts`)

Both apps expose the same two actions on user messages, backed by `POST
/threads/{id}/rewind` with `to_message_id` targeting (`utils/rewind.ts` in
each app owns the targeting and orchestration; `chat.svelte.ts` carries the
shared edit state: `beginEdit`/`cancelEdit`/`truncateFromMessage`). The
affordance and confirm surfaces diverge by platform:

| Aspect | Desktop | Mobile |
|--------|---------|--------|
| **Reveal** | Hover/focus toolbar in the bubble footer | Long-press (~500ms) with medium haptic |
| **Action surface** | Inline `.action-btn` icons (edit, rewind) | `MessageActionSheet.svelte` bottom sheet, 44px rows |
| **Rewind confirm** | `Modal` + `Button variant="danger"` | `hapticNotification('warning')` + `window.confirm` |
| **Edit cancel** | Banner X button or Esc | Banner X button or Android back |
| **Post-rewind reconciliation** | `refreshThreadSyncBaseline` after local truncate | Local truncate + history refetch (no syncPoll on mobile) |

Editing defers the rewind until Send: entering edit only seeds the composer
(text plus image attachments, which fall out of model context on rewind,
unlike sandbox-persisted document files). Both apps consume the
`thread_rewound` sync event and dedupe their own echo by client id. Shared
guardrails: auto-compact bubbles (placeholder display text) offer Rewind
only, never Edit; edit mode refuses slash-command sends with a toast; and
the live-bubble ordinal fallback in `utils/rewind.ts` verifies the matched
authoritative message contains the bubble's text before rewinding, falling
back to a history reload on mismatch.

#### `components/chat/QueuedPromptsBar.svelte`

Both apps show the same queued sub-turn prompts, but the component is classified
as known drift because the mobile variant uses shorter copy, touch-sized dismiss
buttons, and mobile panel spacing while the desktop variant keeps denser desktop
copy and hover affordances.

#### `components/common/SettingsPanel.svelte`

Desktop: ~2100 lines plus a desktop-only Provider Setup wizard. Mobile: 1272 lines. Same core settings categories (Connection, Appearance/Theme, LLM, Agent, Tools, MCP). Desktop also owns global Skills management and marketplace install; mobile keeps Skills control inside per-thread settings.

Desktop's first-run surface is the onboarding setup hub
(`components/onboarding/`, desktop-only): a full-page welcome plus a
skip-anywhere section rail (Backend, LLM Provider, Background & fallback, Agent, RAG,
Integrations, Appearance) that reads and writes the same `GET`/`PATCH
/settings` config the `nymeria init` CLI wizard manages, so a CLI-configured
backend shows its real values and the user can just leave. Only the backend
connection is required; the surface stays mounted through connection adoption
via `onboardingStore.active`. Mobile keeps its simpler connection-only
first-run wizard. After onboarding, global backend setup still belongs here in
Settings: the Provider, Agent, Voice, source-checkout Proxy, and Users settings
are admin-only UI surfaces. Non-admin users still manage their client
connection and account state, and any server-side writes remain protected by
the backend admin dependencies.

Desktop Global Settings opens its Model group with a Providers page
(`ProvidersPage.svelte`) for admin users, split by how you authenticate.
Subscription logins run a guided flow against the backend's `/cliproxy` routes
and finish with `POST /cliproxy/apply-route`. API keys and local or custom
endpoints are inline forms that test through `POST /settings/llm/test`, then
save deployment-wide settings with `PATCH /settings`. None of this is CLIProxy
process management; installed desktop builds remain client-only and can only
use a proxy that is already reachable from the backend.

#### Mobile Provider Setup Scope

Mobile keeps the first-run Setup Wizard as a client-connection flow only:
backend URL, `nym_...` account token, and identity verification. Unlike the
desktop onboarding hub, it does not collect provider API keys, bootstrap a
backend, start CLIProxy, or expose provider configuration in this onboarding
phase.

Admin users on mobile may still adjust existing deployment-wide provider
settings from Settings, such as provider, model, API mode, and base URL. Mobile
does not collect write-only provider credentials or run the `/settings/llm/test`
wizard because those flows handle high-value secrets, affect every user on the
connected backend, and need more confirmation/context than the current mobile
settings surface provides. Use desktop or backend CLI setup for initial provider
credential entry and CLIProxy OAuth configuration.

If provider credential setup is added to mobile later, it should reuse the same
authenticated backend APIs as desktop (`POST /settings/llm/test` followed by
`PATCH /settings`), keep all writes admin-only, mask secrets in responses, and
be implemented as a mobile-specific full-screen flow with touch-sized controls.
CLIProxy process management should remain out of mobile scope.

| Aspect | Desktop | Mobile |
|--------|---------|--------|
| **Rendering** | Inline panel (no props) | Full-screen modal (`open` + `onClose` props) |
| **Header** | Tab bar only | Back button + title + tab bar |
| **Tab labels** | "Appearance" | "Theme" |
| **Theme grid** | `auto-fill, minmax(140px, 1fr)` | Fixed `repeat(2, 1fr)` |
| **Model help** | Info button with step-by-step guide | Not present |
| **Touch targets** | Standard sizes | Min-height 44-48px |
| **Range sliders** | Default | Custom 24px thumbs |
| **Safe areas** | None | `env(safe-area-inset-*)` padding |
| **On save connection** | Switching is the AccountSwitcher's job (`connections.svelte.ts::applyConnection`) | A changed URL or token runs the full switch (`stores/backendSwitch.svelte.ts`: tear down, reset before the repoint, repoint, forced identity, thread resync and reopen, reconnect, Preferences backup) and the message says how it landed (connected, token refused, or no answer); unchanged values only set `setupCompleted`; a blank field is refused untouched. Test probes the form values and never writes the live config |
| **Active class** | `.selected` | `.active` |
| **Lines** | ~2065 | ~1272 |

**When changing**: Settings fields, validation logic, and API call structure should be replicated. Layout, sizing, and mobile UX are platform-specific.

#### `components/common/SetupWizard.svelte`

Both have 4-step onboarding (Welcome → URL → Account Token → Complete). This
wizard is a client sign-in flow only: it asks for the backend URL, accepts a
`nym_...` account token, verifies `/me`, and shows the resolved identity before
the app starts. Do not add provider API keys, CLIProxy setup, or backend
bootstrap controls here.

The desktop default URL is `http://localhost:8000`; the backend-served browser
UI can auto-fill the current origin after `/health` succeeds. Mobile keeps the
URL empty because it usually connects to a LAN or remote backend. The mobile
version also adds larger touch targets, safe-area padding, and tests the
connection on save.

#### `components/threads/ThreadList.svelte`

Desktop: 1258 lines. Mobile: 145 lines. **Most divergent file.**

| Feature | Desktop | Mobile |
|---------|---------|--------|
| **Folders / teams** | One thread list with team and folder sections (pinned folders, teams, other folders, then loose threads; a thread shows under its team if it has one, never twice); folders are client-side, teams are backed by the callable-team API; both created from multi-select, and the Folder action refuses teamed threads. Rules: `utils/threadSections.ts` | Not implemented |
| **Multi-select** | Ctrl+Click, Shift+Click range | Not implemented |
| **Bulk actions** | Bulk delete, bulk group | Not implemented |
| **Sort modes** | 5 modes (recent, oldest, A-Z, tasks, active) | None (always recent) |
| **Inline rename** | Double-click to rename | Not implemented |
| **Pin threads** | Pin/unpin with pinned group | Not implemented |
| **Badges** | Callable, custom-config indicators | Not implemented |
| **Task counts** | Shows active task count | Not implemented |
| **Search** | Not present | Text search filter at top |
| **Thread config** | Configure button/right-click → ThreadSettingsPanel modal; row Agent shortcut opens the Agent tab directly | Not present in list (settings open from chat header) |
| **Lines** | ~1258 | ~145 |

**When changing**: Adding new thread list features requires independent implementation on each platform. The underlying `threadsStore` is shared, so data-layer changes sync automatically.

**Platform threads**: the desktop lists `GET /threads?owned_only=true&include_platform=true`, so an admin also sees the ownerless chat-bot threads (Twitch chats, Discord channels, Telegram groups; `shared: true`, platform icon, id as the title until someone titles them). Mobile lists `GET /threads` unfiltered, where the same rows arrive as recovered checkpoint threads for admins.

#### `components/threads/ThreadItem.svelte`

Desktop version has inline rename, modifier-key click handling (Ctrl/Shift for multi-select), callable/config badges, and an accent-glowing Agent settings shortcut that remains visible for callable threads while staying hover/focus-only for other threads. Mobile version is simplified with just select + delete callbacks.

#### `components/tools/MCPManagementPanel.svelte`, `MCPServerPanel.svelte`, and `MCPInstallModal.svelte`

Both platforms support the managed MCP lifecycle: paste source, preview one or
more detected candidates, approve risk, provide non-secret config or
credential-vault-backed secret values, install, retry, enable/disable,
rediscover, and delete. The API/store/type shapes should stay aligned across
desktop and mobile.

The implementations are KNOWN_DRIFT because desktop uses a wider modal with
recipe shortcuts, upload preview, and denser server cards, while mobile uses a
full-screen touch flow and currently exposes paste/preview/install/retry rather
than bundle upload. Shared behavior changes must be replicated intentionally:
candidate selection, `preview_token` + `candidate_id` install requests,
`credential_values` for sensitive fields, `confirmed_risk_ids`, status/log
rendering, and stale-tool refresh after install/retry/delete.

A failed server-list load shows the error with a secondary Retry (above the
list when one is already loaded, which may then be out of date), and a 403 or
a known non-admin shows "managed by an admin"; neither shows the empty state.
Reopening the panel retries a latched failure (#445).

#### `components/threads/ThreadSettingsPanel.svelte`

Both exist and provide per-thread LLM config UI (desktop's Model tab adds an admin-only CLIProxy route walkthrough, backlog #377 for mobile) plus dedicated Agent, MCP, Skills, and Triggers tabs for callable-thread settings, MCP tool overrides, skill overrides, and trigger setup. The desktop modal shrink-wraps wider tab sets up to a viewport-capped width, with horizontal tab scrolling as the fallback for narrow windows or future tabs. The mobile version has larger touch targets and full-screen modal presentation.

Skills parity is intentionally partial on mobile: mobile can list installed skills and set per-thread enable/disable overrides, while marketplace install, uninstall, and global skill defaults remain desktop-only because those are administrative/library-management workflows.

Per-thread attention settings are shared conceptually across both apps:
`telegram_autonomous_delivery` controls whether Telegram gets full autonomous
output, explicit notifications only, or no autonomous delivery; and
`in_app_notification_level` controls whether the notification center shows only
explicit `notify` calls, all autonomous completions, or nothing for that thread.
Both desktop and mobile place these controls in the Chat App tab of Thread
Settings.

Both apps have the full Chat App binding management UI: the
`chatAppBindingsStore` (byte-identical, EXACT_MATCH in the drift checker),
`ConnectTelegramWizard` (shared-bot 3-step flow), and
`ConnectMyTelegramBotWizard` (BYO-bot 4-step flow). Both wizards use a
shared `WizardShell` component (`components/common/WizardShell.svelte`) that
owns the header, close/back button, escape key handling, and scrollable body.
The WizardShell and wizard components are in KNOWN_DRIFT because mobile uses
full-screen overlays with a back chevron and touch-sized targets while desktop
uses centered modal cards with an X close button. The underlying logic and API
calls are identical.

The Tools tab in both thread settings panels uses the shared
`utils/toolSearch.ts` scorer for local filtering across default/core and
optional sections. Keep the search behavior aligned even though the surrounding
desktop modal and mobile full-screen layouts are different.

#### `routes/+page.svelte`  -  Main Entry Point

**Same core**: Setup wizard check, thread sync from backend, chat history loading, autonomous stream connection.

| Aspect | Desktop | Mobile |
|--------|---------|--------|
| **Shell** | `<AppShell>` with 3 snippet props | `<MobileShell />` (no props) |
| **Lifecycle** | None | `initLifecycle()` / `destroyLifecycle()` |
| **Back button** | N/A | Android back button handler |
| **App state** | N/A | Foreground/background handling (pause/resume health, autonomous, preferences backup) |
| **Preferences** | localStorage only | localStorage + Capacitor Preferences backup |
| **Health polling** | Not started here | `healthStore.startPolling()` on mount |
| **Notification polling** | Not started here | `notificationStore.startPolling()` on mount |
| **What a launch opens** | The new-chat page. The open thread is kept in sessionStorage, so only a reload of the same window (or the Outlook pane, which uses localStorage) brings it back, whichever thread it is. A copy in localStorage is what a switch back to that connection reopens; a chat app's own thread (`telegram_…`) is not kept there | The last thread, from localStorage: Android closing the app in the background and the user opening it look the same |
| **SSE delay** | 500ms delay before connecting | Immediate |
| **Autonomous SSE transport** | `fetch()` + `ReadableStream`, Bearer auth header, `client_id`, idle timeout reconnect, reconnect catch-up | `fetch()` + `ReadableStream`, Bearer auth header, `client_id`, idle timeout reconnect, reconnect catch-up, legacy query-token compatibility, Capacitor Network offline/online reconnect, mobile lifecycle reconnect |
| **Debug logging** | Extensive `console.log` | Minimal |

**When changing**: Changes to startup logic (thread sync, history loading, setup wizard flow) should be replicated, respecting each platform's lifecycle.

#### `app.css`  -  Global Styles

**Same**: All CSS variable values (colors, typography, glassmorphism, hljs theme).

| Aspect | Desktop | Mobile |
|--------|---------|--------|
| **Header height** | `48px` | `56px` |
| **Panel vars** | `--sidebar-width: 280px`, `--right-panel-width: 320px` | None (panels are `100vw`) |
| **Mobile vars** | None | `--input-bar-height: 56px`, `--touch-target-min: 48px`, `--safe-area-*`, `--keyboard-height` |
| **Body** | `height: 100vh` | `height: 100dvh`, `position: fixed` (prevents iOS bounce) |
| **Overscroll** | Default | `overscroll-behavior: none` |
| **Tap highlight** | Default | `transparent` |
| **Button sizes** | Default | Min 48px touch targets |
| **Input font-size** | `inherit` | `16px` (prevents iOS zoom) |
| **Scrollbars** | 6px, expand to 8px on hover | 4px fixed, no hover |
| **Animations** | `staggerFadeIn`, `glowPulse`, `checkBounce` | None |

**When changing**: If adding CSS variables (new colors, spacing), add to both. Theme color variables must be added through the typed `themeColorCssVariables` map in both `themes.ts` files so `npm run check` fails if `ThemeColors` and the applied CSS variables drift. Mobile-specific sizing and touch adaptations are independent.

Mobile component CSS should consume `--touch-target-min` for interactive touch
targets and `--safe-area-*` for notch/gesture-bar padding instead of hardcoded
pixel values or direct `env(safe-area-inset-*)` reads. Momentum scrolling is
centralized in mobile `app.css`, so component scroll containers only need their
`overflow` behavior.

---

### Desktop-Only Files / Features (no mobile equivalent)

| File | Purpose | Migration Notes |
|------|---------|-----------------|
| `components/layout/AppShell.svelte` | 3-panel flexbox with collapsible sidebars | Replaced by `MobileShell.svelte` |
| `components/layout/Sidebar.svelte` | Left sidebar container | Replaced by `LeftPanel.svelte` |
| `components/layout/MainPanel.svelte` | Center panel container | Replaced by `ChatPanel.svelte` |
| `components/threads/ThreadHeader.svelte` | Current thread title + platform indicator; callable count badge uses the per-thread `/threads/{id}/callable-tools` endpoint; an active fallback hold shows a `fallback: <model>` chip that opens the Model group's Other models page | Integrated into `ChatPanel` header with the same per-thread callable count lookup; the hold shows as an inert `fallback: <model>` badge (no 44px target fits the badge strip; the gear is the way in). Both come from `fallbackHoldChip` and drop when the hold expires |
| `components/threads/FolderItem.svelte` | Folder display in thread list | Not needed (folders not in mobile UI) |
| Thread config sharing UI | Import `.nymeria-thread.json` files from the desktop thread list and export portable config-only shares from thread context menus | Backend API exists for mobile, but mobile has no UI in v1 |
| `components/common/ProvidersPage.svelte` | Global Settings Providers page: subscription logins, API keys, local and custom endpoints, proxy settings (logic in `utils/providerConnect.ts`) | Desktop-only for now; configures the connected backend through the settings and `/cliproxy` APIs |
| `components/common/SubscriptionsPanel.svelte` + `SubscriptionLoginFlow.svelte` | CLIProxy subscription list and the guided login flow; also hosted in thread scope by the thread Model tab (admin-only "Route via CLIProxy" walkthrough, apply-route scope thread) | Desktop-only; mobile's `CLIProxySection` applies globally only (backlog #377) |
| `components/common/DirectProviderForm.svelte` | Inline API key and endpoint form with test-before-save | Desktop-only for now |
| `components/common/StartupOverlay.svelte` | Tauri startup/readiness overlay | Source-checkout dev mode can display local backend startup; release client-only builds normally transition to ready immediately |
| `components/common/ToggleSwitch.svelte` | Shared desktop switch primitive used by tool, trigger, and MCP management surfaces | Mobile still uses platform-specific switch markup pending a touch-target-focused mobile primitive |
| `components/chat/AgentActivityIndicator.svelte` | Inline animated phase text for silent assistant phases (`Processing...`, `Thinking...`, `Formulating...`, `Compacting...`, `Processing results...`, `Waiting...`); `Compacting...` shows while the backend is compacting context (`chatStore.isCompacting`); visible response chunks render directly without a separate typing label or cursor | Desktop-only v1; mobile shows dots, or its `ThinkingIndicator` while the model thinks with no text to show (`isThinking` on the message) |
| `components/tools/ToolForm.svelte` | Create/edit custom tool form | Desktop-only today |
| `components/tools/ToolTestPanel.svelte` | Test tool with parameters | Desktop-only today |
| `stores/backendProcess.svelte.ts` | Tracks Tauri readiness and optional source-checkout managed backend state | Desktop-only; release client-only builds have no local backend process |
| `stores/cliproxy.svelte.ts` | CLIProxy status and controls | Desktop-only |
| `stores/connections.svelte.ts` | Connection-switching helpers | Desktop-only |
| `stores/syncPoll.svelte.ts` | Lightweight checkpoint revision polling via `/threads/{thread_id}/status`; full history/context is fetched only when the revision changes, processing finishes, or no baseline is known | Desktop-only |
| `lib/index.ts` | Barrel exports | Not needed |

### Mobile-Only Files / Features (no desktop equivalent)

| File | Purpose | Notes |
|------|---------|-------|
| `components/layout/MobileShell.svelte` | 3-panel scroll-snap container | Replaces `AppShell.svelte` |
| `components/layout/LeftPanel.svelte` | Threads + settings + notifications | Replaces `Sidebar.svelte` |
| `components/layout/ChatPanel.svelte` | Chat header + container + input | Replaces `MainPanel.svelte` |
| `utils/lifecycle.ts` | Capacitor app lifecycle (back button, foreground/background, Preferences backup/restore) | Capacitor-specific |
| `utils/haptics.ts` | Haptic feedback wrapper (`hapticImpact`, `hapticNotification`) | Capacitor-specific |
| `stores/backendSwitch.svelte.ts` | Settings > Connection Save and Test (#242) | Desktop's counterpart is `connections.svelte.ts::applyConnection` |
| `stores/headerStoreLoads.svelte.ts` | Keeps the chat header's stores loaded, again after a switch resets them | Desktop carries the same effect inline in `MainPanel.svelte`; tested in the vitest `runes` project (`*.svelte.test.ts`, both apps since #445), whose client transform lets `$effect` run |
| `utils/threadLlmSave.ts` | Thread Settings Save round-trips the stored `base_url`/`api_key` when untouched | Desktop's Thread Settings passes the saved `base_url` to `llmRouteConfigFrom` |

### Component Directory Reorganization

Some components moved directories between desktop and mobile:

| Desktop Location | Mobile Location |
|-----------------|-----------------|
| `components/todos/TodoFeed.svelte` | `components/dashboard/TodoFeed.svelte` |
| `components/todos/TodoForm.svelte` | `components/dashboard/TodoForm.svelte` |
| `components/todos/TodoItem.svelte` | `components/dashboard/TodoItem.svelte` |
| `components/dashboard/ConnectionStatus.svelte` | `components/common/ConnectionStatus.svelte` |

### Account UI (`components/account/`)

All account/identity surfaces live under `components/account/` in both apps. Most files mirror 1:1 with cosmetic mobile-touch tweaks (40px revoke buttons, larger inputs, bottom-sheet menu instead of popover). Two files are **desktop-only** because mobile is single-connection.

| Component | Desktop | Mobile | Notes |
|---|---|---|---|
| `Avatar.svelte`, `RoleChip.svelte`, `avatar.ts` | ✓ | ✓ | Identical helpers; pure functions in `avatar.ts`. |
| `AccountBadge.svelte` | Sidebar bottom-bar (full + collapsed icon) | LeftPanel footer-actions (40×40) | Replaces the old `ConnectionSwitcher` slot on desktop. |
| `AccountMenu.svelte` | Anchored popover (NotificationCenter pattern) | Bottom sheet (Modal-style) | Same items: Manage account / Manage users (admin) / Switch / Add / Sign out. |
| `AccountSwitcher.svelte` | ✓ |  -  | Mobile is single-connection; switching is via Settings → Connection, whose Save runs the same reset sequence as desktop's `applyConnection` (`stores/backendSwitch.svelte.ts`). |
| `AddAccountSheet.svelte` | ✓ |  -  | Same reason. |
| `AccountTab.svelte` | ✓ | ✓ | Same sections (Identity / Tokens / Platforms (admin) / Sign out); mobile uses larger inputs. |
| `UsersTab.svelte` | ✓ (admin only tab) | ✓ (admin only tab) | Same master/detail; mobile detail view stacks form fields vertically. |
| `TokenManagementSection.svelte` | ✓ | ✓ | `mode: 'self' \| 'admin'` prop; admin mode adds Rotate-all. |
| `PlatformLinkingSection.svelte` | ✓ | ✓ | Always uses admin endpoints  -  only rendered for admins. |
| `CopyOnceTokenDialog.svelte` | ✓ | ✓ | Shared copy-once token modal; desktop adds optional account-switcher save actions for admin-issued tokens. |

**Supporting files (also mirror in both apps):**
- `services/api/accounts.ts` and `services/api/base.ts`  -  account/admin methods plus the shared `_toastAndExtractError` helper.
- `stores/config.svelte.ts`  -  `signOut()`, `updateIdentityDisplayName()`.
- `stores/connections.svelte.ts`  -  **desktop only**; extends `SavedConnection` with cached identity + `verifyEntry()`.
- `stores/errors.svelte.ts`  -  toast queue + `pushAuthInvalid()`.
- `components/common/ErrorToast.svelte`  -  mounted at `routes/+page.svelte` root in both apps.

See [`frontend-accounts.md`](frontend-accounts.md) for the full reference.

---

## Change Replication Guide

### Adding a new API endpoint

1. Add the method to the relevant `services/api/` domain module in both apps
2. Add any new types to `types/index.ts` in both apps
3. If it needs a new store, add it to both platforms unless the feature is explicitly platform-specific
4. Compare existing desktop/mobile implementations before copying because these files have already diverged

For tool discovery endpoints, keep `services/api/tools.ts`,
`types/index.ts`, and `utils/toolSearch.ts` in sync so global Tools panels,
per-thread Tools tabs, and command surfaces continue to share the same result
shape and local fuzzy-search behavior.

### Adding a new store

1. Create the store on both platforms if the feature is shared
2. Import and initialize it in each `+page.svelte` or shell entry point as needed
3. Respect lifecycle differences, especially mobile foreground/background handling and desktop startup readiness
4. Do not assume new stores will remain identical over time

### Adding a new SSE event type

1. Add the type to `types/index.ts` in both apps
2. Handle it in `stores/chat.svelte.ts` or `stores/autonomous.svelte.ts` on both platforms
3. Update rendering in `MessageBubble.svelte` or any platform-specific component affected
4. Verify both implementations, because these files are no longer guaranteed identical

Autonomous stream transport is intentionally not byte-identical today. Desktop's `stores/autonomous.svelte.ts` is the proven runtime path for live autonomous TODO/trigger streaming: Bearer-auth fetch stream, per-session `client_id`, heartbeat/idle guard, reconnect catch-up, and sampled console diagnostics. Mobile also uses fetch streaming with Bearer auth and a per-session `client_id` because WebView EventSource behavior is unreliable, but it still includes the legacy `api_key` query parameter for compatibility.

`workspace_artifact` is normalized in both apps' `types/index.ts` and API service modules. Both apps render artifact chips from `ToolCallCard.svelte` and open them in a platform-specific `WorkspaceArtifactModal.svelte`: desktop uses a windowed modal, while mobile uses the full-screen mobile modal with touch-sized open/download actions.

Provider retry status is also mirrored across both apps. The API service
normalizes live `provider_retry` and `provider_fallback` SSE events, the chat
stores append a `provider_status` message step, and `MessageBubble.svelte`
renders a compact inline row so users can see retry backoff and temporary
fallback activation without mixing that status text into the assistant response.
Autonomous streams handle the same event names in `stores/autonomous.svelte.ts`
on both platforms.

Compaction UX is shared across both apps: `/history` maps `kind: "compaction_notice"` plus `context_summary`, `messages_removed`, and `auto_resumed`; live `compacted` clears old visible messages, inserts the notice, and creates a fresh assistant stream slot when `auto_resumed` is true. Keep `ChatContainer.svelte`, `MessageBubble.svelte`, `stores/chat.svelte.ts`, and the API service history mapper aligned for this flow. The same card family carries `fallback_notice` and `tool_expiry_notice` (the latter also pushed live from `prompt_injected` when `sources[i] === 'system'`, via `chatStore.addToolExpiryNotice`); keep the `MessageBubble.svelte` branches and the `prompt_injected` handlers (`MainPanel.svelte` / `ChatPanel.svelte`) aligned.

TODO dashboard invalidation is also shared: live chat handlers and
`stores/autonomous.svelte.ts` use `utils/todoTools.ts` to recognize TODO tool
names (`nym_todo`, `nym_todo_delete`, legacy `todo_*`, and the `nymeria_todo_*`
names of the Nymeria MCP server's TODO tools, which its 2026-12 rebuild
removed, so that match is now dead) and call `todosStore.onTodoToolCompleted()`. Keep that helper and the
TODO store's current-filter-preserving refresh behavior aligned across desktop
and mobile.

### Modifying chat streaming logic

1. Update `stores/chat.svelte.ts` on both platforms
2. If rendering changes, update `MessageBubble.svelte` on both platforms
3. Compare diffs before copying because both files have already diverged

Mobile chat now treats `Message.steps` as the only canonical live-streaming
shape. Its chat store no longer materializes the older
`intermediateContent`/`toolCalls` fields for new assistant messages; the
history API mapper keeps those legacy fields only for records that do not have
steps, and `MessageBubble.svelte` derives fallback display values at render
time for those older records. Desktop still carries the legacy parallel fields
in its store and should be changed separately if that behavior is deprecated
there too.

Desktop currently has an extra presentation-only streaming component,
`AgentActivityIndicator.svelte`, mounted from `MessageBubble.svelte` when an
assistant stream is active but no response text is streaming. Its phase is
`message.activityPhase`, set as stream events arrive, or read from
`message.steps` when there is none; `utils/agentActivity.ts` decides what is
shown. `Thinking...` holds until something else arrives, and a quiet call
reads `Formulating...` only when `llm_call_started` did not say it reasons. On
desktop, `tool_call_delta` also flushes any pending response
or thinking buffer before switching the activity phase to `Formulating...`, so
pre-tool preamble text is visible before the phase label is shown. Mobile has
no phase line: `tool_call_delta` and `llm_call_started` only end its
`Thinking…` label there.

### Themes

The app ships three themes: **Midnight** (default dark), **Light** (warm
paper), and **Platinum** (monochrome dark). `themes.ts` is byte-identical
across desktop and mobile (enforced as `EXACT_MATCH` by
`scripts/check_cross_app_drift.py`).

`ThemeColors` is the semantic color layer. Each token maps to a fixed role on
the Radix Colors 12-step scale (documented in `themes.ts`): backgrounds 1-5,
borders 6-7, focus ring 8, accent solid 9-10, text 11-12. `textOnAccent` is the
paired role for legible text on a solid accent fill.

### Adding a new theme

1. Add it to `themes.ts` (author once, copy byte-identical to both apps)
2. The Appearance picker auto-enumerates via `getThemeList()`; no UI edit needed

### Adding a new theme color token

1. Add the token to `ThemeColors`
2. Add the matching CSS custom property to `themeColorCssVariables`
3. Add a value for every theme (the `satisfies` constraint forces this)
4. Run `npm run check` in both apps

### Adding a new settings field

1. Add the type to `types/index.ts` in both apps
2. Add the API call to `services/api/system.ts` in both apps
3. Add UI to `SettingsPanel.svelte` with platform-appropriate presentation

### Adding a new account-related endpoint or component

1. Backend first  -  extend `Nymeria/nymeria/triggers/api.py` with the right `Depends(require_admin_user)` or `Depends(verify_api_key)`. Use the same `HTTPException(detail=...)` shape as the existing endpoints so the frontend's `_toastAndExtractError` parser picks up the message.
2. Add the response type to `types/index.ts` in both apps (mirror Pydantic field names exactly).
3. Add the API method to `services/api/accounts.ts` in both apps using the existing `_toastAndExtractError` pattern  -  every account/admin endpoint must route 401/403/409 through it so the global toast layer stays consistent.
4. Build / extend the component under `components/account/` in both apps. Re-use `Avatar`, `RoleChip`, `Modal`, `Button` for visual consistency.
5. Update both apps' `components/account/index.ts` barrel.
6. Mobile-only divergences: skip `connectionsStore` (single-connection), prefer 40px touch targets, use bottom-sheet patterns over popovers.
7. Document  -  append the new component to the Account UI table above and to the component reference in [`frontend-accounts.md`](frontend-accounts.md).
4. Check for desktop-only tabs such as proxy/integration controls before mirroring UI structure

### Adding a new chat feature (e.g., reactions, editing)

1. Types: `types/index.ts` on both platforms
2. API: the relevant `services/api/` module on both platforms
3. Store logic: `stores/chat.svelte.ts` on both platforms
4. Message rendering: `MessageBubble.svelte` on both platforms, checking existing divergence first
5. Input UI: `InputBar.svelte` independently, because interaction models differ substantially

### Adding thread list features (folders, sorting, pins)

The `threadsStore` already supports all features in both. Only the `ThreadList.svelte` UI differs:
- Desktop: Full-featured (1258 lines)
- Mobile: Simplified (145 lines)  -  needs independent implementation with touch-friendly UX

---

## Mobile-Specific Patterns

When implementing anything on mobile, apply these patterns:

### Touch Targets
All interactive elements must be at least 44-48px (`--touch-target-min`).

### Safe Areas
Use `env(safe-area-inset-*)` for content near screen edges (notch, home indicator).

### Keyboard Handling
The mobile app uses `resize: 'none'` for the keyboard  -  it sets `--keyboard-height` CSS variable instead of letting the browser resize. Input areas should use `padding-bottom: var(--keyboard-height)`.

### Font Size
Text inputs must use `font-size: 16px` to prevent iOS Safari from auto-zooming on focus.

### Haptics
Use `hapticImpact('light')` for navigation and sends, `hapticNotification('success'|'error')` for outcomes.

### Lifecycle
Mobile apps pause/resume. The `lifecycle.ts` utility handles:
- **Background**: Stop health and notification polling, disconnect SSE, backup localStorage to Capacitor Preferences. The backup includes legacy keys and identity-scoped variants such as `nymeria-threads-{user_id}@{backend}` (it matches the `{base_key}-` prefix).
- **Foreground/startup**: Restore missing localStorage keys from Preferences, reload live config if Preferences restored data, then resume health and notification polling and reconnect SSE
- **Back button**: Navigate to chat panel first, then allow app exit

### Dynamic Viewport
Use `100dvh` not `100vh` to account for mobile browser chrome appearing/disappearing.

---

## Native Dependencies

### Desktop (Tauri)
- `@tauri-apps/api`  -  Window management
- `@tauri-apps/plugin-opener`  -  Open URLs externally
- Rust shell: tray/window handling, client-only readiness signalling, and
  source-checkout development commands for local backend/CLIProxy processes

### Mobile (Capacitor)
- `@capacitor/app`  -  Lifecycle, back button
- `@capacitor/camera`  -  Photo capture for attachments
- `@capacitor/keyboard`  -  Keyboard visibility
- `@capacitor/network`  -  Connectivity status
- `@capacitor/preferences`  -  Persistent key-value storage
- `@capacitor/splash-screen`  -  Startup screen
- `@capacitor/status-bar`  -  Status bar styling
- `@capacitor/haptics`  -  Haptic feedback

---

## Shared Dependencies

Both apps use these identical npm packages:
- `svelte` 5.0.0, `@sveltejs/kit` 2.9.0, `@sveltejs/adapter-static`
- `marked` 12.0.0 (markdown), `highlight.js` 11.0.0 (syntax highlighting), `remend` 1.2.1
- `typescript` 5.6.2, `vite` 6.x
