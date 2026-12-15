/**
 * Pure logic behind the Providers page (Global Settings) and the thread
 * "Route via CLIProxy" walkthrough.
 *
 * The page splits provider setup by how you authenticate: a subscription
 * login (guided, through CLIProxy), a pay-per-token API key (one inline
 * form), or a local or custom endpoint. Everything that decides WHAT is shown
 * or saved lives here so it is unit-testable without mounting components.
 */

import type {
  CLIProxyProviderInfo,
  LLMProviderSpec,
  LLMProviderTestRequest,
  OpenAIApiMode,
  ServerSettings,
  ServerSettingsUpdate,
} from '$lib/types';
import type { ProviderSelectGroup } from '$lib/components/common/ProviderSelect.svelte';
import {
  buildProviderSaveUpdate,
  detectCliproxyEntry,
  providerSupportsApiMode,
  registryProviderGroups,
  type SetupAuthPath,
} from './onboardingSetup';
import {
  DEFAULT_CUSTOM_OPENAI_BASE_URL,
  LOCAL_OPENAI_COMPATIBLE_PROVIDER_OPTIONS,
  isLocalBaseUrl,
  normalizeBaseUrl,
  type ProviderOption,
} from './providerMapping';

// ---------------------------------------------------------------------------
// The route in use
// ---------------------------------------------------------------------------

/** Mirrors the backend's CLIPROXY_PORTS (vendor/react_agent/cliproxy.py). */
const CLIPROXY_PORTS = new Set([8317, 8318]);

/**
 * Whether a base URL points at a CLIProxy instance. Same rule as the
 * backend's `looks_like_cliproxy_url`: the host names the proxy, or the port
 * is one CLIProxy binds to.
 */
export function looksLikeCliproxyUrl(baseUrl: string | null | undefined): boolean {
  const raw = (baseUrl || '').trim();
  if (!raw) return false;
  let parsed: URL;
  try {
    parsed = new URL(raw.includes('://') ? raw : `http://${raw}`);
  } catch {
    return false;
  }
  const host = parsed.hostname.toLowerCase();
  if (!host) return false;
  if (host.includes('cli-proxy') || host.includes('cliproxy')) return true;
  return parsed.port !== '' && CLIPROXY_PORTS.has(Number(parsed.port));
}

/**
 * The address the "OpenAI (Custom base URL)" pick starts from.
 *
 * On a deployment whose global route is a CLIProxy it is THAT proxy's `/v1`
 * path, spelled exactly as the server spells it. The spelling is the point:
 * the backend sends a thread on another provider the global route's key only
 * when the thread's address is the same HOST as the global one, and it
 * compares host names without resolving them. A fixed default of
 * `cli-proxy-api-latest` on a server configured as `cli-proxy-api` is a
 * different server to that check, so the thread was sent the account's own
 * stored OpenAI key instead and the proxy answered 401. Anywhere else the
 * historical default stands.
 */
export function defaultCustomOpenAiBaseUrl(globalBaseUrl: string | null | undefined): string {
  const raw = (globalBaseUrl || '').trim().replace(/\/+$/, '');
  if (!raw || !looksLikeCliproxyUrl(raw)) return DEFAULT_CUSTOM_OPENAI_BASE_URL;
  return raw.endsWith('/v1') ? raw : `${raw}/v1`;
}

export type RouteKind = 'subscription' | 'api_key' | 'local' | 'custom';

export interface ActiveRoute {
  kind: RouteKind;
  /** CLIProxy catalog id when `kind` is `subscription`, else null. */
  subscriptionId: string | null;
  /** Backend provider id the settings carry. */
  provider: string;
  /** What to call the thing in use: a subscription, a provider, an endpoint. */
  label: string;
  model: string;
  baseUrl: string;
}

export const ROUTE_KIND_LABELS: Record<RouteKind, string> = {
  subscription: 'Subscription',
  api_key: 'API key',
  local: 'Local',
  custom: 'Custom endpoint',
};

function findSpec(catalog: LLMProviderSpec[], id: string): LLMProviderSpec | null {
  const target = (id || '').trim().toLowerCase();
  return catalog.find((s) => s.id === target || (s.aliases ?? []).includes(target)) ?? null;
}

/**
 * A model server on the operator's own hardware: it takes no key and the
 * registry's address for it is a local one. A keyless HOSTED provider (AWS
 * Bedrock signs with the cloud credential chain) is not a local server.
 */
export function isLocalServerSpec(spec: LLMProviderSpec): boolean {
  return spec.requires_api_key === false && isLocalBaseUrl(spec.default_base_url);
}

function isLocalServerProvider(catalog: LLMProviderSpec[], id: string): boolean {
  const spec = findSpec(catalog, id);
  if (spec) return isLocalServerSpec(spec);
  // Catalog unreachable: the local servers every backend knows.
  return LOCAL_OPENAI_COMPATIBLE_PROVIDER_OPTIONS.some((option) => option.value === id);
}

/**
 * Classify the saved global LLM settings by how they authenticate.
 *
 * Anthropic and Google carry a base URL only when routed through CLIProxy
 * (the display layer's `anthropic_proxy` convention). OpenAI is ambiguous: a
 * base URL can be the proxy, a local server or a hosted endpoint, so the URL
 * itself decides.
 */
export function describeActiveRoute(
  settings: Pick<
    ServerSettings,
    'llm_provider' | 'llm_model' | 'llm_base_url' | 'openai_api_mode'
  > | null,
  cliproxyCatalog: CLIProxyProviderInfo[],
  providerCatalog: LLMProviderSpec[]
): ActiveRoute | null {
  if (!settings || !settings.llm_provider) return null;
  const provider = settings.llm_provider;
  const baseUrl = normalizeBaseUrl(settings.llm_base_url);
  const model = settings.llm_model || '';
  const base = { provider, model, baseUrl };

  const viaProxy =
    !!baseUrl &&
    (provider === 'anthropic' ||
      provider === 'google' ||
      (provider === 'openai' && looksLikeCliproxyUrl(baseUrl)));
  if (viaProxy) {
    const subscriptionId = detectCliproxyEntry(cliproxyCatalog, settings);
    const entry = cliproxyCatalog.find((candidate) => candidate.id === subscriptionId);
    return {
      ...base,
      kind: 'subscription',
      subscriptionId,
      label: entry?.label ?? `${subscriptionId} subscription`,
    };
  }

  if (provider === 'openai' && baseUrl) {
    const local = isLocalBaseUrl(baseUrl);
    return {
      ...base,
      kind: local ? 'local' : 'custom',
      subscriptionId: null,
      label: local ? 'Local OpenAI-compatible server' : 'Custom OpenAI-compatible endpoint',
    };
  }

  const label = findSpec(providerCatalog, provider)?.label ?? provider;
  return {
    ...base,
    kind: isLocalServerProvider(providerCatalog, provider) ? 'local' : 'api_key',
    subscriptionId: null,
    label,
  };
}

// ---------------------------------------------------------------------------
// Subscriptions (CLIProxy logins)
// ---------------------------------------------------------------------------

/**
 * Where a subscription route lands: the global default (Settings, Providers)
 * or one thread (the thread Model tab's walkthrough).
 */
export type SubscriptionScope = { kind: 'global' } | { kind: 'thread'; threadId: string };

export type SubscriptionState = 'unsupported' | 'active' | 'backoff' | 'signed_out';

/**
 * `logged_in` means an active entry serves traffic; `unavailable` means a
 * login exists but the proxy has it in error backoff. A proxy build that does
 * not offer the login at all outranks both.
 */
export function subscriptionState(provider: CLIProxyProviderInfo): SubscriptionState {
  if (provider.supported === false) return 'unsupported';
  if (provider.logged_in) return 'active';
  if (provider.unavailable) return 'backoff';
  return 'signed_out';
}

export type SubscriptionAction = 'login' | 'use' | 'change_model' | 'none';

/** The one button a subscription row leads with. */
export function subscriptionAction(state: SubscriptionState, inUse: boolean): SubscriptionAction {
  // A login the proxy is backing off looks the same as a revoked one, so
  // the row leads with signing in again instead of with nothing.
  if (state === 'signed_out' || state === 'backoff') return 'login';
  if (state === 'active') return inUse ? 'change_model' : 'use';
  return 'none';
}

export function isSubscriptionInUse(
  provider: CLIProxyProviderInfo,
  route: ActiveRoute | null | undefined
): boolean {
  return route?.kind === 'subscription' && route.subscriptionId === provider.id;
}

/**
 * The model a subscription's "use" step starts on. The subscription already
 * in use keeps its current model: offering the catalog default there would
 * quietly swap the model on a re-apply.
 */
export function subscriptionModel(
  provider: CLIProxyProviderInfo,
  route: ActiveRoute | null | undefined
): string {
  if (isSubscriptionInUse(provider, route) && route?.model) return route.model;
  return provider.default_model;
}

/**
 * Thread scope: the route a thread actually runs on, so its walkthrough can
 * start on the model the thread already uses. A thread that inherits its
 * provider inherits the global base URL and, unless it names its own, the
 * global model; a thread that overrides the provider carries only what it
 * set itself.
 */
export function threadModelRoute(
  args: {
    provider: string;
    overridesProvider: boolean;
    threadModel: string;
    globalModel: string;
    threadBaseUrl: string;
    globalBaseUrl: string | null | undefined;
    /** The thread's own API mode, or null when it follows the global one. */
    threadApiMode?: string | null;
    globalApiMode?: string | null;
  },
  cliproxyCatalog: CLIProxyProviderInfo[]
): ActiveRoute | null {
  const inherits = !args.overridesProvider;
  return describeActiveRoute(
    {
      llm_provider: args.provider,
      llm_model: args.threadModel || (inherits ? args.globalModel : ''),
      llm_base_url: args.threadBaseUrl || (inherits ? args.globalBaseUrl || '' : ''),
      // The mode picks between the OpenAI-shaped subscriptions (Codex is
      // Responses, the others Chat Completions), so a wrong one names the
      // wrong subscription and offers its model.
      openai_api_mode:
        args.threadApiMode || (inherits ? args.globalApiMode : null) || 'responses',
    } as Parameters<typeof describeActiveRoute>[0],
    cliproxyCatalog,
    []
  );
}

export type FlowStep = 'terms' | 'signin' | 'use';

/**
 * Where the guided flow opens. Using a login that already works skips
 * straight to picking a model; anything that will sign in starts at the
 * terms, because signing in is what exposes the account.
 */
export function flowStartStep(state: SubscriptionState, intent: 'login' | 'use'): FlowStep {
  return intent === 'use' && state === 'active' ? 'use' : 'terms';
}

// ---------------------------------------------------------------------------
// Direct connections (API key, local or custom endpoint)
// ---------------------------------------------------------------------------

export type DirectMode = 'key' | 'endpoint';

/** Endpoint-list id for "any OpenAI-compatible endpoint" (saves as `openai`). */
export const CUSTOM_ENDPOINT_ID = 'openai_custom';

const OFFLINE_KEY_PROVIDERS: ProviderOption[] = [
  { value: 'anthropic', label: 'Anthropic' },
  { value: 'openai', label: 'OpenAI' },
  { value: 'google', label: 'Google Gemini' },
  { value: 'openrouter', label: 'OpenRouter' },
];

/** The registry split by where the model runs: a hosted provider or a local server. */
export function splitProviderCatalog(catalog: LLMProviderSpec[]): {
  hosted: LLMProviderSpec[];
  local: LLMProviderSpec[];
} {
  return {
    hosted: catalog.filter((spec) => !isLocalServerSpec(spec)),
    local: catalog.filter((spec) => isLocalServerSpec(spec)),
  };
}

/** Picker groups for the API keys form: every hosted provider. */
export function keyProviderGroups(catalog: LLMProviderSpec[]): ProviderSelectGroup[] {
  const { hosted } = splitProviderCatalog(catalog);
  if (hosted.length === 0) return [{ label: 'Providers', options: OFFLINE_KEY_PROVIDERS }];
  return registryProviderGroups(hosted);
}

/** Options for the endpoint form: the registry's local servers, then custom. */
export function endpointOptions(catalog: LLMProviderSpec[]): ProviderOption[] {
  const { local } = splitProviderCatalog(catalog);
  const servers =
    catalog.length === 0
      ? LOCAL_OPENAI_COMPATIBLE_PROVIDER_OPTIONS
      : local
          .map((spec) => ({ value: spec.id, label: spec.label }))
          .sort((a, b) => a.label.localeCompare(b.label));
  return [
    ...servers,
    { value: CUSTOM_ENDPOINT_ID, label: 'Custom OpenAI-compatible endpoint' },
  ];
}

export interface DirectConnectionInput {
  mode: DirectMode;
  /** Registry id, or CUSTOM_ENDPOINT_ID in endpoint mode. */
  providerId: string;
  /** Registry spec for `providerId`; null offline and for the custom entry. */
  spec: LLMProviderSpec | null;
  model: string;
  apiKey: string;
  baseUrl: string;
  apiMode: OpenAIApiMode;
}

export interface DirectConnectionPlan {
  /** Backend provider id the test and save carry. */
  provider: string;
  authPath: SetupAuthPath;
  model: string;
  /** Trimmed key, or '' when none is sent. */
  apiKey: string;
  /** Normalized base URL, or '' for the provider's own. */
  baseUrl: string;
  apiMode: OpenAIApiMode | null;
  showKey: boolean;
  keyRequired: boolean;
  showBaseUrl: boolean;
  baseUrlRequired: boolean;
  showApiMode: boolean;
  canTest: boolean;
  /** Identity of exactly what a test covered; any edit changes it. */
  signature: string;
}

/**
 * Resolve the form's raw fields into what gets tested and saved, and which
 * fields the form shows.
 *
 * Key mode never sends a base URL for anthropic, openai or google: for those
 * a base URL is the "routed through a proxy or custom endpoint" signal
 * (`describeActiveRoute`), which the other sections own. A provider with no
 * fixed address (Azure, Vertex, a Cloudflare gateway) requires one instead.
 */
export function planDirectConnection(input: DirectConnectionInput): DirectConnectionPlan {
  const model = input.model.trim();
  const typedKey = input.apiKey.trim();
  const typedBaseUrl = normalizeBaseUrl(input.baseUrl);

  let provider = input.providerId;
  let authPath: SetupAuthPath = 'api_key';
  let apiKey = typedKey;
  let baseUrl = typedBaseUrl;
  let showKey = true;
  let keyRequired = true;
  let showBaseUrl = true;
  let baseUrlRequired = false;
  let showApiMode = providerSupportsApiMode(input.spec);

  if (input.mode === 'key') {
    const pinned = provider === 'anthropic' || provider === 'openai' || provider === 'google';
    if (pinned) baseUrl = '';
    showBaseUrl = !pinned;
    baseUrlRequired = !pinned && input.spec?.requires_base_url === true;
    if (input.spec?.requires_api_key === false) {
      // Hosted but keyless: nothing to paste, the backend's own cloud
      // credentials sign the requests.
      showKey = false;
      keyRequired = false;
      apiKey = '';
      authPath = 'local';
    }
    // Catalog unreachable: keep the picker for the two providers known to
    // serve both API surfaces.
    if (!input.spec && (provider === 'openai' || provider === 'openrouter')) showApiMode = true;
  } else if (provider === CUSTOM_ENDPOINT_ID) {
    provider = 'openai';
    keyRequired = false;
    baseUrlRequired = true;
    showApiMode = true;
    authPath = apiKey ? 'api_key' : 'local';
  } else {
    showKey = false;
    keyRequired = false;
    apiKey = '';
    authPath = 'local';
  }

  const apiMode = showApiMode ? input.apiMode : null;
  const canTest =
    model.length > 0 &&
    (!keyRequired || apiKey.length > 0) &&
    (!baseUrlRequired || baseUrl.length > 0);

  return {
    provider,
    authPath,
    model,
    apiKey,
    baseUrl,
    apiMode,
    showKey,
    keyRequired,
    showBaseUrl,
    baseUrlRequired,
    showApiMode,
    canTest,
    signature: JSON.stringify({ mode: input.mode, provider, model, apiKey, baseUrl, apiMode }),
  };
}

export function directTestRequest(plan: DirectConnectionPlan): LLMProviderTestRequest {
  return {
    llm_provider: plan.provider as LLMProviderTestRequest['llm_provider'],
    llm_model: plan.model,
    api_key: plan.apiKey || null,
    llm_base_url: plan.baseUrl || null,
    openai_api_mode: plan.apiMode,
  };
}

export function directSaveUpdate(plan: DirectConnectionPlan): ServerSettingsUpdate {
  return buildProviderSaveUpdate({
    authPath: plan.authPath,
    provider: plan.provider,
    model: plan.model,
    apiKey: plan.apiKey,
    baseUrl: plan.baseUrl,
    apiMode: plan.apiMode,
    cliproxySpec: null,
  });
}

/**
 * The API mode a form starts on. A custom endpoint starts on Chat
 * Completions: nearly every OpenAI-compatible server speaks it and few speak
 * the Responses API, so the other default fails the first test of a healthy
 * server.
 */
export function directDefaultApiMode(
  providerId: string,
  spec: LLMProviderSpec | null
): OpenAIApiMode {
  if (providerId === CUSTOM_ENDPOINT_ID) return 'chat_completions';
  return spec?.default_api_mode === 'chat_completions' ? 'chat_completions' : 'responses';
}

/** Whether a form mode is the one the saved route was set up through. */
function directModeMatchesRoute(
  mode: DirectMode,
  route: ActiveRoute | null | undefined
): boolean {
  if (!route) return false;
  return mode === 'key' ? route.kind === 'api_key' : route.kind === 'local' || route.kind === 'custom';
}

/**
 * Prefill for a direct form from the route in use, or null when that route
 * belongs to another section (the form then starts on its own defaults).
 * An OpenAI client pointed at a base URL is the custom-endpoint entry whether
 * that URL is local or hosted.
 */
export function directPrefill(
  mode: DirectMode,
  route: ActiveRoute | null | undefined
): { providerId: string; model: string; baseUrl: string } | null {
  if (!route || !directModeMatchesRoute(mode, route)) return null;
  const providerId =
    mode === 'endpoint' && route.provider === 'openai' ? CUSTOM_ENDPOINT_ID : route.provider;
  return { providerId, model: route.model, baseUrl: route.baseUrl };
}
