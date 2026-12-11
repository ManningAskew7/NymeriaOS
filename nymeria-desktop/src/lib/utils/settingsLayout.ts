// Shared information architecture for the two settings menus (global Settings
// and per-thread Thread Settings).
//
// Both menus carry a "Model" nav group with the SAME pages in the SAME order,
// and each page lays its sections out in the same order, so a setting sits in
// one predictable place whichever menu is open. A global-only row is simply
// absent from the thread page (and the reverse); nothing moves to make room.
// Change the page list or a field's page HERE, never in one menu alone.
//
// Page contents, top to bottom:
//   Model        : Model (provider, route, model), Reasoning (effort, then
//                  Thinking display where the model supports it), Context
//                  window, Connection
//   Context      : Output limit, Compaction, Idle compaction,
//                  Images (thread only)
//   Other models : Fallback chain (global only), Model-switch consent,
//                  Background model (global only)
//   Generation   : Sampling (least used, so last)
//
// Global Settings alone opens the group with a Providers page (logins, keys
// and endpoints are set up once, for the whole backend). Its actions apply at
// once, so it is not part of the shared pages or their save.

import type { LLMProvider, ServerSettingsUpdate } from '$lib/types';
import { toSettingsDisplayProvider } from './providerMapping';
import { countChangedFields } from './settingsDirty';

export type ModelSection = 'provider' | 'generation' | 'context' | 'fallback';

export interface ModelPage {
  /** Nav/tab id, identical in both menus. */
  id: `model-${ModelSection}`;
  section: ModelSection;
  label: string;
  icon: string;
}

export const MODEL_NAV_GROUP_LABEL = 'Model';

export const MODEL_PAGES = [
  { id: 'model-provider', section: 'provider', label: 'Model', icon: 'server' },
  { id: 'model-context', section: 'context', label: 'Context', icon: 'sort' },
  { id: 'model-fallback', section: 'fallback', label: 'Other models', icon: 'refresh' },
  { id: 'model-generation', section: 'generation', label: 'Generation', icon: 'settings' },
] as const satisfies readonly ModelPage[];

export type ModelPageId = (typeof MODEL_PAGES)[number]['id'];

/** Global Settings only: the page that leads the Model nav group. */
export const PROVIDERS_PAGE = { id: 'providers', label: 'Providers', icon: 'key' } as const;

export function isModelPage(tab: string | undefined | null): tab is ModelPageId {
  return MODEL_PAGES.some((page) => page.id === tab);
}

/** The section a Model page id renders; non-model tabs fall back to the first page. */
export function modelSectionFor(tab: string | undefined | null): ModelSection {
  return MODEL_PAGES.find((page) => page.id === tab)?.section ?? 'provider';
}

/**
 * Global Settings: the form fields each Model page owns. All four pages share
 * one save ("Save Model Settings"), but unsaved-change badges are counted per
 * page so the badge lands on the page that holds the edit.
 *
 * The keys are the panel's edit-model names. The panel types its snapshot as
 * `Record<GlobalModelField, unknown>`, so a field added there without a page
 * here (or the reverse) fails the type check.
 */
export const GLOBAL_MODEL_FIELDS = {
  provider: [
    'displayProvider',
    'llmProviderRoute',
    'llmModel',
    'llmReasoningEffort',
    'llmThinkingDisplay',
    'llmContextLength',
    'llmOllamaNumCtx',
    'llmBaseUrl',
    'openaiApiMode',
  ],
  generation: [
    'llmUseModelDefaults',
    'llmTemperature',
    'llmTopP',
    'llmTopK',
    'llmFrequencyPenalty',
    'llmPresencePenalty',
  ],
  context: [
    'llmMaxTokens',
    'contextManagement',
    'compactThresholdMode',
    'compactThreshold',
    'compactThresholdTokens',
    'slidingWindowCycles',
    'idleCompactEnabled',
    'idleCompactAfterSeconds',
    'idleCompactMinMode',
    'idleCompactMinTokens',
    'idleCompactMinPct',
    'idleCompactCacheAware',
  ],
  fallback: [
    'llmFallbackModels',
    'llmFallbackHoldSeconds',
    'llmFallbackSwitchMode',
    'llmRefusalSwapMode',
    'llmFallbackPromptTimeoutSeconds',
    'llmBackgroundModel',
    'llmBackgroundBaseUrl',
  ],
} as const satisfies Record<ModelSection, readonly string[]>;

export type GlobalModelField = (typeof GLOBAL_MODEL_FIELDS)[ModelSection][number];

/** Global Settings: the Agent page's fields (its own save). */
export const GLOBAL_AGENT_FIELDS = [
  'dynamicToolBinding',
  'sequentialToolExecution',
  'watchdogEnabled',
  'watchdogIntervalMinutes',
  'todoStalenessMinutes',
  'logLevel',
] as const;

export type GlobalAgentField = (typeof GLOBAL_AGENT_FIELDS)[number];

/**
 * The `PATCH /settings` key each form field saves to. The panel checks its
 * Model and Agent save payloads against these key sets, so a field that is
 * tracked as unsaved but left out of the payload (it would look saved and
 * never reach the backend) fails the type check, as does a stray key.
 *
 * `llmReasoningEffort` is the one Reasoning select; it also writes the
 * thinking flag (`llm_extended_thinking`), which the panel adds by name.
 */
export const GLOBAL_SETTINGS_WIRE_KEYS = {
  displayProvider: 'llm_provider',
  llmProviderRoute: 'llm_provider_route',
  llmModel: 'llm_model',
  llmReasoningEffort: 'llm_reasoning_effort',
  llmThinkingDisplay: 'llm_thinking_display',
  llmContextLength: 'llm_context_length',
  llmOllamaNumCtx: 'llm_ollama_num_ctx',
  llmBaseUrl: 'llm_base_url',
  openaiApiMode: 'openai_api_mode',
  llmBackgroundModel: 'llm_background_model',
  llmBackgroundBaseUrl: 'llm_background_base_url',
  llmMaxTokens: 'llm_max_tokens',
  llmUseModelDefaults: 'llm_use_model_defaults',
  llmTemperature: 'llm_temperature',
  llmTopP: 'llm_top_p',
  llmTopK: 'llm_top_k',
  llmFrequencyPenalty: 'llm_frequency_penalty',
  llmPresencePenalty: 'llm_presence_penalty',
  contextManagement: 'context_management',
  compactThresholdMode: 'compact_threshold_mode',
  compactThreshold: 'compact_threshold',
  compactThresholdTokens: 'compact_threshold_tokens',
  slidingWindowCycles: 'sliding_window_cycles',
  idleCompactEnabled: 'idle_compact_enabled',
  idleCompactAfterSeconds: 'idle_compact_after_seconds',
  idleCompactMinMode: 'idle_compact_min_mode',
  idleCompactMinTokens: 'idle_compact_min_tokens',
  idleCompactMinPct: 'idle_compact_min_pct',
  idleCompactCacheAware: 'idle_compact_cache_aware',
  llmFallbackModels: 'llm_fallback_models',
  llmFallbackHoldSeconds: 'llm_fallback_hold_seconds',
  llmFallbackSwitchMode: 'llm_fallback_switch_mode',
  llmRefusalSwapMode: 'llm_refusal_swap_mode',
  llmFallbackPromptTimeoutSeconds: 'llm_fallback_prompt_timeout_seconds',
  dynamicToolBinding: 'dynamic_tool_binding',
  sequentialToolExecution: 'sequential_tool_execution',
  watchdogEnabled: 'watchdog_enabled',
  watchdogIntervalMinutes: 'watchdog_interval_minutes',
  todoStalenessMinutes: 'todo_staleness_minutes',
  logLevel: 'log_level',
} as const satisfies Record<GlobalModelField | GlobalAgentField, keyof ServerSettingsUpdate>;

export type GlobalModelWireKey = (typeof GLOBAL_SETTINGS_WIRE_KEYS)[GlobalModelField];
export type GlobalAgentWireKey = (typeof GLOBAL_SETTINGS_WIRE_KEYS)[GlobalAgentField];

/**
 * Per-page unsaved-change counts for the global Model save group. A missing
 * baseline (settings not loaded yet) reads as clean, matching
 * `countChangedFields`.
 */
export function countModelChangesByPage(
  current: Record<string, unknown>,
  baseline: Record<string, unknown> | undefined
): Record<ModelPageId, number> {
  const counts = {} as Record<ModelPageId, number>;
  for (const page of MODEL_PAGES) {
    const fields: readonly string[] = GLOBAL_MODEL_FIELDS[page.section];
    const slice: Record<string, unknown> = {};
    for (const field of fields) slice[field] = current[field];
    counts[page.id] = countChangedFields(slice, baseline);
  }
  return counts;
}

/**
 * Deep-link aliases for the global Settings panel. `llm` was the single Model
 * tab before it split into the four shared pages; `proxy` was the CLI Proxy
 * tab before subscription logins moved onto the Providers page.
 */
export function normalizeGlobalSettingsTab(tab: string | undefined | null): string | undefined {
  if (!tab) return undefined;
  if (tab === 'llm' || tab === 'model') return 'model-provider';
  if (tab === 'proxy' || tab === 'cliproxy') return PROVIDERS_PAGE.id;
  return tab;
}

/**
 * Whether a menu shows the Ollama `num_ctx` row. The value only reaches an
 * Ollama or local OpenAI-compatible server, so the row is hidden for every
 * other provider. A saved value keeps it visible so it can be seen and cleared.
 */
export function showsOllamaNumCtx(
  provider: string | null | undefined,
  displayProvider: string | null | undefined,
  value: number | string | null | undefined
): boolean {
  if (value != null && value !== '') return true;
  return provider === 'ollama' || displayProvider === 'local_openai';
}

/**
 * Thread Settings: the same rule for the provider and base URL a thread will
 * actually run on. The thread picker has no "local server" entry, so a thread
 * that points an OpenAI-compatible provider at a local URL is recognised by
 * the URL. `threadBaseUrl` wins; without one, a thread that inherits its
 * provider also inherits the global base URL.
 */
export function threadShowsOllamaNumCtx(args: {
  provider: string | null | undefined;
  overridesProvider: boolean;
  threadBaseUrl: string | null | undefined;
  globalBaseUrl: string | null | undefined;
  value: number | string | null | undefined;
}): boolean {
  const baseUrl = args.threadBaseUrl || (args.overridesProvider ? null : args.globalBaseUrl);
  const displayProvider = args.provider
    ? toSettingsDisplayProvider(args.provider as LLMProvider, baseUrl || null)
    : null;
  return showsOllamaNumCtx(args.provider, displayProvider, args.value);
}
