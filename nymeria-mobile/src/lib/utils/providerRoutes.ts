import type { LLMProviderSpec, ProviderRoute } from '$lib/types';

const FALLBACK_DUAL_ROUTE_PROVIDERS: Record<string, { routes: ProviderRoute[]; defaultRoute: ProviderRoute }> = {
  google: { routes: ['native', 'openai_compat'], defaultRoute: 'native' },
  ollama: { routes: ['native', 'openai_compat'], defaultRoute: 'native' },
};

export function providerSpecFor(
  catalog: LLMProviderSpec[],
  provider: string
): LLMProviderSpec | undefined {
  const target = provider.trim().toLowerCase();
  return catalog.find((spec) => spec.id === target || spec.aliases?.includes(target));
}

export function supportedRoutesForProvider(
  provider: string,
  catalog: LLMProviderSpec[]
): ProviderRoute[] {
  const spec = providerSpecFor(catalog, provider);
  if (spec?.supported_routes?.length) return spec.supported_routes;
  return FALLBACK_DUAL_ROUTE_PROVIDERS[provider]?.routes ?? [];
}

export function defaultRouteForProvider(
  provider: string,
  catalog: LLMProviderSpec[]
): ProviderRoute {
  const spec = providerSpecFor(catalog, provider);
  if (spec?.default_route) return spec.default_route;
  return FALLBACK_DUAL_ROUTE_PROVIDERS[provider]?.defaultRoute ?? 'native';
}

export function hasRouteChoice(provider: string, catalog: LLMProviderSpec[]): boolean {
  return supportedRoutesForProvider(provider, catalog).length > 1;
}

export function coerceProviderRoute(
  provider: string,
  catalog: LLMProviderSpec[],
  route: ProviderRoute | 'default' | '' | null | undefined
): ProviderRoute {
  const routes = supportedRoutesForProvider(provider, catalog);
  const fallback = defaultRouteForProvider(provider, catalog);
  if (!routes.length) return fallback;
  return route && route !== 'default' && routes.includes(route) ? route : fallback;
}

export function providerRouteLabel(route: ProviderRoute): string {
  if (route === 'openai_compat') return 'OpenAI-compatible API';
  if (route === 'anthropic_messages') return 'Anthropic Messages (native thinking)';
  return 'Native package';
}

// Provider ids recognised as a `provider:` prefix even before the live catalog
// loads; the catalog's own ids are recognised too.
const KNOWN_REF_PROVIDERS = [
  'anthropic', 'openai', 'openrouter', 'google', 'gemini', 'mistral',
  'groq', 'deepseek', 'xai', 'ollama', 'together', 'fireworks', 'custom',
];

/**
 * Split a model ref the backend resolved for a model role (for example
 * `llm_background_model_resolved`) into provider and model, the way the
 * thread quick-pick fills its fields. Like the backend's
 * `split_provider_model`, only a recognised provider prefix counts, so a model
 * id that contains a colon (an Ollama tag such as `qwen3:8b`) survives whole.
 * `provider` is null for a bare ref: the backend only prefixes a ref that
 * targets a provider other than the main one.
 */
export function splitModelRef(
  ref: string,
  catalog: LLMProviderSpec[]
): { provider: string | null; model: string } {
  const idx = ref.indexOf(':');
  if (idx > 0) {
    const prefix = ref.slice(0, idx);
    if (KNOWN_REF_PROVIDERS.includes(prefix) || catalog.some((spec) => spec.id === prefix)) {
      return { provider: prefix, model: ref.slice(idx + 1) };
    }
  }
  return { provider: null, model: ref };
}

/** The thread LLM form fields a model-route quick-pick writes. */
export interface ThreadRouteFields {
  /** '' inherits the server's main provider. */
  llmProvider: string;
  llmModel: string;
  /** '' inherits the provider's base URL. */
  llmBaseUrl: string;
  /** Always '' (inherit): a thread key belonged to the endpoint being replaced. */
  llmApiKey: string;
  llmProviderRoute: 'default';
  llmOpenAiApiMode: 'default';
}

/**
 * What the thread Background quick-pick writes: the whole background route,
 * not just its model id, so the thread reaches the same endpoint background
 * work does.
 *
 * - provider: the prefix of a `provider:model` ref; a bare ref always means
 *   the server's main provider, so the thread's provider override is reset
 *   to inherit.
 * - base URL: the server's background base URL when one is set, else the
 *   thread's override is cleared to inherit.
 * - API key, provider route and OpenAI API mode: cleared to inherit, since
 *   they belonged to the thread's previous endpoint (the backend clears the
 *   same keys when a thread is configured with a model role).
 *
 * Null when no background model is set (`ref` empty).
 */
export function backgroundRouteFields(
  ref: string,
  backgroundBaseUrl: string | null | undefined,
  catalog: LLMProviderSpec[]
): ThreadRouteFields | null {
  if (!ref) return null;
  const { provider, model } = splitModelRef(ref, catalog);
  return {
    llmProvider: provider ?? '',
    llmModel: model,
    llmBaseUrl: (backgroundBaseUrl ?? '').trim(),
    llmApiKey: '',
    llmProviderRoute: 'default',
    llmOpenAiApiMode: 'default',
  };
}
