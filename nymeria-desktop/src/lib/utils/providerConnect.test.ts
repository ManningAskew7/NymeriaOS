import { describe, expect, it } from 'vitest';
import type { CLIProxyProviderInfo, LLMProviderSpec } from '$lib/types';
import {
  CUSTOM_ENDPOINT_ID,
  defaultCustomOpenAiBaseUrl,
  describeActiveRoute,
  directDefaultApiMode,
  directPrefill,
  directSaveUpdate,
  directTestRequest,
  endpointOptions,
  flowStartStep,
  keyProviderGroups,
  looksLikeCliproxyUrl,
  planDirectConnection,
  splitProviderCatalog,
  subscriptionAction,
  subscriptionModel,
  subscriptionState,
  threadModelRoute,
  type DirectConnectionInput,
} from './providerConnect';

function entry(overrides: Partial<CLIProxyProviderInfo>): CLIProxyProviderInfo {
  return {
    id: 'claude',
    label: 'Claude (Max/Pro subscription)',
    description: '',
    flow: 'browser',
    nymeria_provider: 'anthropic',
    url_shape: 'root',
    api_mode: '',
    key_env_var: 'ANTHROPIC_API_KEY',
    default_model: 'claude-opus-5',
    tos_warning: '',
    auth_file_provider: 'claude',
    supported: true,
    logged_in: false,
    ...overrides,
  };
}

function spec(overrides: Partial<LLMProviderSpec>): LLMProviderSpec {
  return {
    id: 'groq',
    label: 'Groq',
    api_format: 'openai',
    default_base_url: null,
    api_key_env_vars: ['GROQ_API_KEY'],
    base_url_env_vars: [],
    default_model: 'llama-test',
    default_api_mode: 'chat_completions',
    supports_chat_completions: true,
    supports_responses: false,
    requires_api_key: true,
    requires_base_url: false,
    docs_url: null,
    notes: '',
    aliases: [],
    ...overrides,
  };
}

const CLIPROXY = [
  entry({}),
  entry({
    id: 'codex',
    label: 'Codex (ChatGPT Plus/Pro subscription)',
    nymeria_provider: 'openai',
    url_shape: 'v1',
    api_mode: 'responses',
    default_model: 'gpt-5.5',
  }),
  entry({
    id: 'kimi',
    label: 'Kimi (coding plan)',
    nymeria_provider: 'openai',
    url_shape: 'v1',
    api_mode: 'chat_completions',
    default_model: 'kimi-default',
  }),
];

const REGISTRY = [
  spec({ id: 'anthropic', label: 'Anthropic' }),
  spec({ id: 'openai', label: 'OpenAI', supports_responses: true }),
  spec({ id: 'groq', label: 'Groq' }),
  spec({
    id: 'ollama',
    label: 'Ollama local',
    requires_api_key: false,
    default_base_url: 'http://localhost:11434',
  }),
  spec({
    id: 'lmstudio',
    label: 'LM Studio',
    requires_api_key: false,
    default_base_url: 'http://127.0.0.1:1234/v1',
  }),
  // Keyless but hosted: signs with the cloud credential chain.
  spec({ id: 'bedrock', label: 'AWS Bedrock', requires_api_key: false, api_key_env_vars: [] }),
  // No fixed address: the base URL is part of the account.
  spec({ id: 'azure-openai', label: 'Azure OpenAI', requires_base_url: true }),
  spec({ id: 'google', label: 'Google Gemini' }),
];
const BEDROCK = REGISTRY[5];
const AZURE = REGISTRY[6];

function settings(provider: string, baseUrl: string | null, model = 'some-model') {
  return {
    llm_provider: provider,
    llm_model: model,
    llm_base_url: baseUrl,
    openai_api_mode: 'responses',
  } as Parameters<typeof describeActiveRoute>[0];
}

describe('looksLikeCliproxyUrl', () => {
  it('recognises the proxy by host name or by its ports', () => {
    expect(looksLikeCliproxyUrl('http://cli-proxy-api:9000')).toBe(true);
    expect(looksLikeCliproxyUrl('https://cliproxy.example.com/v1')).toBe(true);
    expect(looksLikeCliproxyUrl('http://localhost:8318')).toBe(true);
    expect(looksLikeCliproxyUrl('localhost:8317/v1')).toBe(true);
  });

  it('rejects other local servers, hosted endpoints and blanks', () => {
    expect(looksLikeCliproxyUrl('http://localhost:11434')).toBe(false);
    expect(looksLikeCliproxyUrl('https://api.example.com/v1')).toBe(false);
    expect(looksLikeCliproxyUrl('')).toBe(false);
    expect(looksLikeCliproxyUrl(null)).toBe(false);
  });
});

describe('defaultCustomOpenAiBaseUrl', () => {
  it('follows the server\'s proxy address, adding the /v1 path once', () => {
    expect(defaultCustomOpenAiBaseUrl('http://cli-proxy-api:8317')).toBe('http://cli-proxy-api:8317/v1');
    expect(defaultCustomOpenAiBaseUrl('http://cli-proxy-api:8317/')).toBe('http://cli-proxy-api:8317/v1');
    expect(defaultCustomOpenAiBaseUrl('http://localhost:8318/v1')).toBe('http://localhost:8318/v1');
    expect(defaultCustomOpenAiBaseUrl('  http://127.0.0.1:8318/v1/ ')).toBe('http://127.0.0.1:8318/v1');
  });

  it('keeps the historical default when the server names no proxy', () => {
    const fallback = 'http://cli-proxy-api-latest:8317/v1';
    expect(defaultCustomOpenAiBaseUrl(null)).toBe(fallback);
    expect(defaultCustomOpenAiBaseUrl('')).toBe(fallback);
    // Another gateway's address is not a CLIProxy OpenAI path to offer.
    expect(defaultCustomOpenAiBaseUrl('https://litellm.example.com')).toBe(fallback);
  });
});

describe('describeActiveRoute', () => {
  it('reads anthropic with a base URL as the Claude subscription', () => {
    const route = describeActiveRoute(
      settings('anthropic', 'http://localhost:8318', 'claude-opus-5-5'),
      CLIPROXY,
      REGISTRY
    );
    expect(route).toMatchObject({
      kind: 'subscription',
      subscriptionId: 'claude',
      label: 'Claude (Max/Pro subscription)',
      model: 'claude-opus-5-5',
    });
  });

  it('reads openai on a proxy URL as a subscription', () => {
    const route = describeActiveRoute(
      settings('openai', 'http://cli-proxy-api-latest:8317/v1', 'gpt-5.5'),
      CLIPROXY,
      REGISTRY
    );
    expect(route).toMatchObject({ kind: 'subscription', subscriptionId: 'codex' });
  });

  it('tells a local server and a hosted endpoint apart from the proxy', () => {
    expect(
      describeActiveRoute(settings('openai', 'http://localhost:8080/v1'), CLIPROXY, REGISTRY)
    ).toMatchObject({ kind: 'local', subscriptionId: null });
    expect(
      describeActiveRoute(settings('openai', 'https://api.example.com/v1'), CLIPROXY, REGISTRY)
    ).toMatchObject({ kind: 'custom', subscriptionId: null });
  });

  it('reads a local model server as local, with or without the catalog', () => {
    expect(describeActiveRoute(settings('ollama', null), CLIPROXY, REGISTRY)).toMatchObject({
      kind: 'local',
      label: 'Ollama local',
    });
    expect(describeActiveRoute(settings('ollama', null), CLIPROXY, [])).toMatchObject({
      kind: 'local',
    });
  });

  it('does not call a keyless hosted provider local', () => {
    expect(describeActiveRoute(settings('bedrock', null), CLIPROXY, REGISTRY)).toMatchObject({
      kind: 'api_key',
      label: 'AWS Bedrock',
    });
  });

  it('reads every other provider as an API key route', () => {
    expect(describeActiveRoute(settings('groq', null), CLIPROXY, REGISTRY)).toMatchObject({
      kind: 'api_key',
      label: 'Groq',
      subscriptionId: null,
    });
    expect(describeActiveRoute(settings('anthropic', null), CLIPROXY, REGISTRY)).toMatchObject({
      kind: 'api_key',
    });
    expect(describeActiveRoute(settings('openai', ''), CLIPROXY, REGISTRY)).toMatchObject({
      kind: 'api_key',
    });
  });

  it('returns null before settings load', () => {
    expect(describeActiveRoute(null, CLIPROXY, REGISTRY)).toBeNull();
  });
});

describe('subscription rows', () => {
  it('ranks unsupported over a login, and a serving login over backoff', () => {
    expect(subscriptionState(entry({ supported: false, logged_in: true }))).toBe('unsupported');
    expect(subscriptionState(entry({ logged_in: true, unavailable: true }))).toBe('active');
    expect(subscriptionState(entry({ logged_in: false, unavailable: true }))).toBe('backoff');
    expect(subscriptionState(entry({ logged_in: false }))).toBe('signed_out');
    expect(subscriptionState(entry({ supported: null, logged_in: null }))).toBe('signed_out');
  });

  it('leads each row with the one action that fits its state', () => {
    expect(subscriptionAction('signed_out', false)).toBe('login');
    expect(subscriptionAction('active', false)).toBe('use');
    expect(subscriptionAction('active', true)).toBe('change_model');
    expect(subscriptionAction('unsupported', true)).toBe('none');
  });

  it('leads a backed-off login with signing in again, never with Use', () => {
    // A revoked login reports the same state as a rate-limited one.
    expect(subscriptionAction('backoff', false)).toBe('login');
    expect(subscriptionAction('backoff', true)).toBe('login');
  });

  it('keeps the model in use for the subscription in use, not the catalog default', () => {
    const route = describeActiveRoute(
      settings('anthropic', 'http://localhost:8318', 'claude-opus-5-5'),
      CLIPROXY,
      REGISTRY
    );
    expect(subscriptionModel(CLIPROXY[0], route)).toBe('claude-opus-5-5');
  });

  it('offers the catalog default for any other subscription, and with no route', () => {
    const route = describeActiveRoute(
      settings('anthropic', 'http://localhost:8318', 'claude-opus-5-5'),
      CLIPROXY,
      REGISTRY
    );
    expect(subscriptionModel(CLIPROXY[1], route)).toBe('gpt-5.5');
    expect(subscriptionModel(CLIPROXY[0], null)).toBe('claude-opus-5');
    const keyRoute = describeActiveRoute(settings('anthropic', null, 'claude-x'), CLIPROXY, REGISTRY);
    expect(subscriptionModel(CLIPROXY[0], keyRoute)).toBe('claude-opus-5');
  });

  it('opens the flow on Use only for a working login, otherwise on Terms', () => {
    expect(flowStartStep('active', 'use')).toBe('use');
    expect(flowStartStep('active', 'login')).toBe('terms');
    expect(flowStartStep('signed_out', 'use')).toBe('terms');
    expect(flowStartStep('backoff', 'use')).toBe('terms');
    expect(flowStartStep('signed_out', 'login')).toBe('terms');
  });
});

describe('provider catalog split', () => {
  it('puts local servers only in the endpoint list and hosted providers only in the key list', () => {
    const { hosted, local } = splitProviderCatalog(REGISTRY);
    expect(hosted.map((s) => s.id)).toEqual([
      'anthropic',
      'openai',
      'groq',
      'bedrock',
      'azure-openai',
      'google',
    ]);
    expect(local.map((s) => s.id)).toEqual(['ollama', 'lmstudio']);

    const keyIds = keyProviderGroups(REGISTRY).flatMap((g) => g.options.map((o) => o.value));
    expect(keyIds.sort()).toEqual(['anthropic', 'azure-openai', 'bedrock', 'google', 'groq', 'openai']);

    expect(endpointOptions(REGISTRY).map((o) => o.value)).toEqual([
      'lmstudio',
      'ollama',
      CUSTOM_ENDPOINT_ID,
    ]);
  });

  it('falls back to built-in lists while the catalog is unreachable', () => {
    const keyIds = keyProviderGroups([]).flatMap((g) => g.options.map((o) => o.value));
    expect(keyIds).toContain('anthropic');
    expect(keyIds).not.toContain('ollama');

    const endpointIds = endpointOptions([]).map((o) => o.value);
    expect(endpointIds).toContain('ollama');
    expect(endpointIds[endpointIds.length - 1]).toBe(CUSTOM_ENDPOINT_ID);
  });
});

describe('planDirectConnection', () => {
  const keyInput: DirectConnectionInput = {
    mode: 'key',
    providerId: 'groq',
    spec: REGISTRY[2],
    model: ' llama-test ',
    apiKey: ' gsk-secret ',
    baseUrl: '',
    apiMode: 'responses',
  };

  it('needs both a model and a key before an API key can be tested', () => {
    expect(planDirectConnection(keyInput).canTest).toBe(true);
    expect(planDirectConnection({ ...keyInput, apiKey: '  ' }).canTest).toBe(false);
    expect(planDirectConnection({ ...keyInput, model: '' }).canTest).toBe(false);
  });

  it('never sends a base URL for anthropic, openai or google in key mode', () => {
    // A base URL on any of the three would read back as a subscription route.
    for (const providerId of ['anthropic', 'openai', 'google']) {
      const plan = planDirectConnection({
        ...keyInput,
        providerId,
        spec: REGISTRY.find((s) => s.id === providerId) ?? null,
        baseUrl: 'http://localhost:8318',
      });
      expect(plan.baseUrl).toBe('');
      expect(plan.showBaseUrl).toBe(false);
    }
  });

  it('passes a normalized base URL override for other key providers', () => {
    const plan = planDirectConnection({ ...keyInput, baseUrl: ' https://gw.example.com/v1/ ' });
    expect(plan.baseUrl).toBe('https://gw.example.com/v1');
    expect(plan.showBaseUrl).toBe(true);
    expect(plan.baseUrlRequired).toBe(false);
  });

  it('requires the base URL of a provider that has no fixed address', () => {
    const azure = { ...keyInput, providerId: 'azure-openai', spec: AZURE };
    const blank = planDirectConnection(azure);
    expect(blank).toMatchObject({ showBaseUrl: true, baseUrlRequired: true, canTest: false });
    const filled = planDirectConnection({ ...azure, baseUrl: 'https://res.openai.azure.com/openai/v1/' });
    expect(filled).toMatchObject({
      canTest: true,
      baseUrl: 'https://res.openai.azure.com/openai/v1',
    });
    expect(directSaveUpdate(filled)).toMatchObject({
      llm_provider: 'azure-openai',
      llm_base_url: 'https://res.openai.azure.com/openai/v1',
    });
  });

  it('asks a keyless hosted provider for no key and stores none', () => {
    const plan = planDirectConnection({
      ...keyInput,
      providerId: 'bedrock',
      spec: BEDROCK,
      apiKey: 'left-over',
    });
    expect(plan).toMatchObject({
      provider: 'bedrock',
      showKey: false,
      keyRequired: false,
      apiKey: '',
      authPath: 'local',
      canTest: true,
    });
    expect(directTestRequest(plan).api_key).toBeNull();
    expect(directSaveUpdate(plan)).not.toHaveProperty('llm_api_key');
  });

  it('starts a custom endpoint on Chat Completions and a registry provider on its own mode', () => {
    expect(directDefaultApiMode(CUSTOM_ENDPOINT_ID, null)).toBe('chat_completions');
    expect(directDefaultApiMode('groq', REGISTRY[2])).toBe('chat_completions');
    expect(directDefaultApiMode('openai', spec({ id: 'openai', default_api_mode: 'responses' }))).toBe(
      'responses'
    );
    expect(directDefaultApiMode('openai', null)).toBe('responses');
  });

  it('offers the API mode only where the provider serves both surfaces', () => {
    expect(planDirectConnection(keyInput)).toMatchObject({ showApiMode: false, apiMode: null });
    const openai = planDirectConnection({ ...keyInput, providerId: 'openai', spec: REGISTRY[1] });
    expect(openai).toMatchObject({ showApiMode: true, apiMode: 'responses' });
    // Catalog unreachable: openai keeps the picker, an unknown provider does not.
    expect(planDirectConnection({ ...keyInput, providerId: 'openai', spec: null }).showApiMode).toBe(true);
    expect(planDirectConnection({ ...keyInput, spec: null }).showApiMode).toBe(false);
  });

  const customInput: DirectConnectionInput = {
    mode: 'endpoint',
    providerId: CUSTOM_ENDPOINT_ID,
    spec: null,
    model: 'my-model',
    apiKey: '',
    baseUrl: 'https://llm.example.com/v1/',
    apiMode: 'chat_completions',
  };

  it('saves a custom endpoint as openai, with the base URL required and the key optional', () => {
    const keyless = planDirectConnection(customInput);
    expect(keyless).toMatchObject({
      provider: 'openai',
      authPath: 'local',
      baseUrl: 'https://llm.example.com/v1',
      apiMode: 'chat_completions',
      canTest: true,
      keyRequired: false,
      baseUrlRequired: true,
    });
    expect(planDirectConnection({ ...customInput, baseUrl: ' ' }).canTest).toBe(false);

    const keyed = planDirectConnection({ ...customInput, apiKey: 'sk-custom' });
    expect(keyed.authPath).toBe('api_key');
    expect(directSaveUpdate(keyed)).toMatchObject({
      llm_provider: 'openai',
      llm_base_url: 'https://llm.example.com/v1',
      llm_api_key: 'sk-custom',
      openai_api_mode: 'chat_completions',
    });
    expect(directSaveUpdate(keyless)).not.toHaveProperty('llm_api_key');
  });

  it('sends no key for a keyless local server, even if one was typed earlier', () => {
    const plan = planDirectConnection({
      ...customInput,
      providerId: 'ollama',
      spec: REGISTRY[3],
      apiKey: 'left-over',
      baseUrl: '',
    });
    expect(plan).toMatchObject({
      provider: 'ollama',
      authPath: 'local',
      apiKey: '',
      showKey: false,
      canTest: true,
      baseUrl: '',
    });
    expect(directTestRequest(plan)).toMatchObject({ api_key: null, llm_base_url: null });
    expect(directSaveUpdate(plan)).not.toHaveProperty('llm_api_key');
  });

  it('builds the test request and the save from the same resolved values', () => {
    const plan = planDirectConnection(keyInput);
    expect(directTestRequest(plan)).toEqual({
      llm_provider: 'groq',
      llm_model: 'llama-test',
      api_key: 'gsk-secret',
      llm_base_url: null,
      openai_api_mode: null,
    });
    expect(directSaveUpdate(plan)).toMatchObject({
      llm_provider: 'groq',
      llm_model: 'llama-test',
      llm_base_url: '',
      llm_api_key: 'gsk-secret',
    });
  });

  it('changes the test signature on every edit that changes what would be saved', () => {
    const base = planDirectConnection(keyInput).signature;
    const edits: Partial<DirectConnectionInput>[] = [
      { model: 'other-model' },
      { apiKey: 'gsk-other' },
      { baseUrl: 'https://gw.example.com' },
      { providerId: 'openai', spec: REGISTRY[1] },
    ];
    for (const edit of edits) {
      expect(planDirectConnection({ ...keyInput, ...edit }).signature).not.toBe(base);
    }
    const openai = { ...keyInput, providerId: 'openai', spec: REGISTRY[1] };
    expect(planDirectConnection({ ...openai, apiMode: 'chat_completions' }).signature).not.toBe(
      planDirectConnection(openai).signature
    );
    // Whitespace alone is not an edit.
    expect(planDirectConnection({ ...keyInput, model: 'llama-test' }).signature).toBe(base);
  });
});

describe('directPrefill', () => {
  it('prefills only the form that owns the route in use', () => {
    const keyRoute = describeActiveRoute(settings('groq', null, 'llama-test'), CLIPROXY, REGISTRY);
    expect(directPrefill('key', keyRoute)).toEqual({
      providerId: 'groq',
      model: 'llama-test',
      baseUrl: '',
    });
    expect(directPrefill('endpoint', keyRoute)).toBeNull();

    const subscription = describeActiveRoute(
      settings('anthropic', 'http://localhost:8318'),
      CLIPROXY,
      REGISTRY
    );
    expect(directPrefill('key', subscription)).toBeNull();
    expect(directPrefill('endpoint', subscription)).toBeNull();
    expect(directPrefill('key', null)).toBeNull();
  });

  it('maps an openai client on a base URL to the custom endpoint entry', () => {
    const local = describeActiveRoute(
      settings('openai', 'http://localhost:8080/v1/', 'local-llm'),
      CLIPROXY,
      REGISTRY
    );
    expect(directPrefill('endpoint', local)).toEqual({
      providerId: CUSTOM_ENDPOINT_ID,
      model: 'local-llm',
      baseUrl: 'http://localhost:8080/v1',
    });
    const ollama = describeActiveRoute(settings('ollama', null, 'qwen3'), CLIPROXY, REGISTRY);
    expect(directPrefill('endpoint', ollama)).toMatchObject({ providerId: 'ollama' });
  });
});

describe('threadModelRoute', () => {
  const inherited = {
    provider: 'anthropic',
    overridesProvider: false,
    threadModel: '',
    globalModel: 'claude-opus-5-5',
    threadBaseUrl: '',
    globalBaseUrl: 'http://localhost:8318',
  };

  it('starts a thread that inherits the global subscription on the global model', () => {
    const route = threadModelRoute(inherited, CLIPROXY);
    expect(route).toMatchObject({ kind: 'subscription', subscriptionId: 'claude' });
    expect(subscriptionModel(CLIPROXY[0], route)).toBe('claude-opus-5-5');
    // Another subscription still starts on its own default.
    expect(subscriptionModel(CLIPROXY[1], route)).toBe('gpt-5.5');
  });

  it('prefers the model the thread set for itself', () => {
    const route = threadModelRoute({ ...inherited, threadModel: 'claude-sonnet-5' }, CLIPROXY);
    expect(subscriptionModel(CLIPROXY[0], route)).toBe('claude-sonnet-5');
  });

  // The API mode is what tells the OpenAI-shaped subscriptions apart.
  const openaiProxy = {
    provider: 'openai',
    overridesProvider: false,
    threadModel: 'some-custom-model',
    globalModel: '',
    threadBaseUrl: '',
    globalBaseUrl: 'http://localhost:8318/v1',
  };

  it('names the subscription by the API mode the thread inherits', () => {
    expect(
      threadModelRoute({ ...openaiProxy, globalApiMode: 'chat_completions' }, CLIPROXY)
    ).toMatchObject({ kind: 'subscription', subscriptionId: 'kimi' });
    expect(
      threadModelRoute({ ...openaiProxy, globalApiMode: 'responses' }, CLIPROXY)
    ).toMatchObject({ subscriptionId: 'codex' });
    // Nothing known: the Responses default.
    expect(threadModelRoute(openaiProxy, CLIPROXY)).toMatchObject({ subscriptionId: 'codex' });
  });

  it("prefers the thread's own API mode, and ignores the global one when the provider is overridden", () => {
    expect(
      threadModelRoute(
        { ...openaiProxy, threadApiMode: 'chat_completions', globalApiMode: 'responses' },
        CLIPROXY
      )
    ).toMatchObject({ subscriptionId: 'kimi' });
    expect(
      threadModelRoute(
        {
          ...openaiProxy,
          overridesProvider: true,
          threadBaseUrl: 'http://localhost:8318/v1',
          globalApiMode: 'chat_completions',
        },
        CLIPROXY
      )
    ).toMatchObject({ subscriptionId: 'codex' });
  });

  it('does not borrow the global model or address for a thread that overrides the provider', () => {
    const route = threadModelRoute(
      { ...inherited, provider: 'anthropic', overridesProvider: true },
      CLIPROXY
    );
    // No base URL of its own: a direct key route, so no subscription matches.
    expect(route).toMatchObject({ kind: 'api_key', model: '' });
    expect(subscriptionModel(CLIPROXY[0], route)).toBe('claude-opus-5');
  });
});
