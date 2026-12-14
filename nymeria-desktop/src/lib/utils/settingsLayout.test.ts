import { describe, expect, it } from 'vitest';
import {
  GLOBAL_AGENT_FIELDS,
  GLOBAL_MODEL_FIELDS,
  GLOBAL_SETTINGS_WIRE_KEYS,
  MODEL_PAGES,
  countModelChangesByPage,
  isModelPage,
  modelSectionFor,
  normalizeGlobalSettingsTab,
  showsOllamaNumCtx,
  threadShowsOllamaNumCtx,
} from './settingsLayout';

const allModelFields = Object.values(GLOBAL_MODEL_FIELDS).flat() as string[];

function baselineOf(fields: string[]): Record<string, unknown> {
  return Object.fromEntries(fields.map((field) => [field, 'base']));
}

describe('shared Model pages', () => {
  it('lists Model, Context, Other models, Generation in that order', () => {
    expect(MODEL_PAGES.map((page) => page.label)).toEqual([
      'Model',
      'Context',
      'Other models',
      'Generation',
    ]);
    expect(MODEL_PAGES.map((page) => page.id)).toEqual([
      'model-provider',
      'model-context',
      'model-fallback',
      'model-generation',
    ]);
  });

  it('maps each page id to its own section and anything else to the first page', () => {
    expect(modelSectionFor('model-generation')).toBe('generation');
    expect(modelSectionFor('model-context')).toBe('context');
    expect(modelSectionFor('model-fallback')).toBe('fallback');
    expect(modelSectionFor('agent')).toBe('provider');
    expect(modelSectionFor(undefined)).toBe('provider');
  });

  it('recognises only the four page ids as model pages', () => {
    expect(isModelPage('model-fallback')).toBe(true);
    expect(isModelPage('model')).toBe(false);
    expect(isModelPage('agent')).toBe(false);
    expect(isModelPage(null)).toBe(false);
  });
});

describe('global field ownership', () => {
  it('gives every model field exactly one page', () => {
    expect(new Set(allModelFields).size).toBe(allModelFields.length);
  });

  it('keeps agent fields out of every model page', () => {
    for (const field of GLOBAL_AGENT_FIELDS) {
      expect(allModelFields).not.toContain(field);
    }
  });

  it('keeps reasoning and the context window on the page that picks the model', () => {
    const modelPage = GLOBAL_MODEL_FIELDS.provider as readonly string[];
    expect(modelPage).toContain('llmModel');
    expect(modelPage).toContain('llmReasoningEffort');
    expect(modelPage).toContain('llmContextLength');
    expect(modelPage).toContain('llmBaseUrl');
  });

  it('keeps the thinking display beside reasoning, saved to its own settings key', () => {
    const modelPage = GLOBAL_MODEL_FIELDS.provider as readonly string[];
    expect(modelPage.indexOf('llmThinkingDisplay')).toBe(modelPage.indexOf('llmReasoningEffort') + 1);
    expect(GLOBAL_SETTINGS_WIRE_KEYS.llmThinkingDisplay).toBe('llm_thinking_display');
  });

  it('keeps the output limit with the other token budgets on Context', () => {
    expect(GLOBAL_MODEL_FIELDS.context).toContain('llmMaxTokens');
    expect(GLOBAL_MODEL_FIELDS.generation).toEqual([
      'llmUseModelDefaults',
      'llmTemperature',
      'llmTopP',
      'llmTopK',
      'llmFrequencyPenalty',
      'llmPresencePenalty',
    ]);
  });

  it('keeps the background model with the fallback chain, off the main Model page', () => {
    const otherModels = GLOBAL_MODEL_FIELDS.fallback as readonly string[];
    expect(otherModels).toContain('llmFallbackModels');
    expect(otherModels).toContain('llmBackgroundModel');
    expect(otherModels).toContain('llmBackgroundBaseUrl');
    expect(GLOBAL_MODEL_FIELDS.provider as readonly string[]).not.toContain('llmBackgroundModel');
  });

  it('leaves the memory limits to the Global Memory page, not Agent', () => {
    for (const field of ['globalMemoryCharLimit', 'threadMemoryCharLimit', 'teamMemoryCharLimit']) {
      expect(GLOBAL_AGENT_FIELDS as readonly string[]).not.toContain(field);
      expect(allModelFields).not.toContain(field);
    }
  });

  it('moves compaction to Context and tool execution to Agent', () => {
    expect(GLOBAL_MODEL_FIELDS.context).toContain('contextManagement');
    expect(GLOBAL_MODEL_FIELDS.context).toContain('idleCompactEnabled');
    expect(GLOBAL_AGENT_FIELDS).toContain('sequentialToolExecution');
    expect(GLOBAL_AGENT_FIELDS).toContain('dynamicToolBinding');
  });

  it('keeps the whole idle-compaction family on Context, saved to the idle_compact_* keys', () => {
    const idleFields = {
      idleCompactEnabled: 'idle_compact_enabled',
      idleCompactAfterSeconds: 'idle_compact_after_seconds',
      idleCompactMinMode: 'idle_compact_min_mode',
      idleCompactMinTokens: 'idle_compact_min_tokens',
      idleCompactMinPct: 'idle_compact_min_pct',
      idleCompactCacheAware: 'idle_compact_cache_aware',
    } as const;
    for (const [field, wireKey] of Object.entries(idleFields)) {
      expect(GLOBAL_MODEL_FIELDS.context as readonly string[]).toContain(field);
      expect(GLOBAL_SETTINGS_WIRE_KEYS[field as keyof typeof idleFields]).toBe(wireKey);
    }
    // An edit to any of them badges the Context page.
    const baseline = baselineOf(allModelFields);
    const current = { ...baseline, idleCompactMinMode: 'percentage', idleCompactCacheAware: true };
    expect(countModelChangesByPage(current, baseline)['model-context']).toBe(2);
  });
});

describe('save payload keys', () => {
  it('saves every model and agent field to its own backend key', () => {
    const wireKeys = Object.values(GLOBAL_SETTINGS_WIRE_KEYS);
    expect(Object.keys(GLOBAL_SETTINGS_WIRE_KEYS).sort()).toEqual(
      [...allModelFields, ...GLOBAL_AGENT_FIELDS].sort()
    );
    expect(new Set(wireKeys).size).toBe(wireKeys.length);
  });
});

describe('countModelChangesByPage', () => {
  it('badges only the page that owns the edited field', () => {
    const baseline = baselineOf(allModelFields);
    const current = { ...baseline, llmTemperature: 0.2 };
    expect(countModelChangesByPage(current, baseline)).toEqual({
      'model-provider': 0,
      'model-generation': 1,
      'model-context': 0,
      'model-fallback': 0,
    });
  });

  it('counts edits on several pages independently', () => {
    const baseline = baselineOf(allModelFields);
    const current = {
      ...baseline,
      llmModel: 'other',
      llmReasoningEffort: 'high',
      compactThreshold: 0.5,
      llmRefusalSwapMode: 'off',
    };
    expect(countModelChangesByPage(current, baseline)).toEqual({
      'model-provider': 2,
      'model-generation': 0,
      'model-context': 1,
      'model-fallback': 1,
    });
  });

  it('sums to the whole-group count, so no edit is dropped or doubled', () => {
    const baseline = baselineOf(allModelFields);
    const current = Object.fromEntries(allModelFields.map((field) => [field, 'changed']));
    const counts = countModelChangesByPage(current, baseline);
    const total = Object.values(counts).reduce((sum, n) => sum + n, 0);
    expect(total).toBe(allModelFields.length);
  });

  it('reads as clean before settings have loaded', () => {
    const current = baselineOf(allModelFields);
    expect(countModelChangesByPage(current, undefined)).toEqual({
      'model-provider': 0,
      'model-generation': 0,
      'model-context': 0,
      'model-fallback': 0,
    });
  });
});

describe('normalizeGlobalSettingsTab', () => {
  it('lands the old single Model tab on the first Model page', () => {
    expect(normalizeGlobalSettingsTab('llm')).toBe('model-provider');
    expect(normalizeGlobalSettingsTab('model')).toBe('model-provider');
  });

  it('lands the old CLI Proxy tab on the Providers page', () => {
    expect(normalizeGlobalSettingsTab('proxy')).toBe('providers');
    expect(normalizeGlobalSettingsTab('cliproxy')).toBe('providers');
    expect(normalizeGlobalSettingsTab('providers')).toBe('providers');
  });

  it('passes current tab ids through and leaves an unset tab unset', () => {
    expect(normalizeGlobalSettingsTab('agent')).toBe('agent');
    expect(normalizeGlobalSettingsTab('model-context')).toBe('model-context');
    expect(normalizeGlobalSettingsTab(undefined)).toBeUndefined();
  });
});

describe('showsOllamaNumCtx', () => {
  it('shows the row for Ollama and for a local OpenAI-compatible server', () => {
    expect(showsOllamaNumCtx('ollama', 'ollama', null)).toBe(true);
    expect(showsOllamaNumCtx('openai', 'local_openai', null)).toBe(true);
    expect(showsOllamaNumCtx('openai', 'local_openai', '')).toBe(true);
  });

  it('hides it for hosted providers, including one reached through a local proxy', () => {
    expect(showsOllamaNumCtx('anthropic', 'anthropic_proxy', null)).toBe(false);
    expect(showsOllamaNumCtx('openai', 'openai_custom', null)).toBe(false);
    expect(showsOllamaNumCtx('openrouter', 'openrouter', '')).toBe(false);
    expect(showsOllamaNumCtx(null, undefined, undefined)).toBe(false);
  });

  it('keeps a saved value visible on any provider so it can be cleared', () => {
    expect(showsOllamaNumCtx('anthropic', 'anthropic_proxy', 8192)).toBe(true);
    expect(showsOllamaNumCtx('anthropic', 'anthropic_proxy', '8192')).toBe(true);
  });
});

describe('threadShowsOllamaNumCtx', () => {
  const base = {
    provider: 'openai',
    overridesProvider: true,
    threadBaseUrl: '',
    globalBaseUrl: null as string | null,
    value: '',
  };

  it('shows the row when the thread points an OpenAI-compatible provider at a local server', () => {
    expect(
      threadShowsOllamaNumCtx({ ...base, threadBaseUrl: 'http://host.docker.internal:11434/v1' })
    ).toBe(true);
  });

  it('hides it when the thread points that provider at a hosted endpoint', () => {
    expect(threadShowsOllamaNumCtx({ ...base, threadBaseUrl: 'https://api.example.com/v1' })).toBe(false);
    expect(threadShowsOllamaNumCtx(base)).toBe(false);
  });

  it('follows the global base URL only while the thread inherits its provider', () => {
    const inherited = { ...base, overridesProvider: false, globalBaseUrl: 'http://localhost:11434/v1' };
    expect(threadShowsOllamaNumCtx(inherited)).toBe(true);
    // An overriding thread with no URL of its own runs on the provider's
    // endpoint, not on the global local server.
    expect(threadShowsOllamaNumCtx({ ...inherited, overridesProvider: true })).toBe(false);
  });

  it('never shows it for a hosted provider behind a local proxy', () => {
    expect(
      threadShowsOllamaNumCtx({
        ...base,
        provider: 'anthropic',
        overridesProvider: false,
        globalBaseUrl: 'http://localhost:8318',
      })
    ).toBe(false);
  });

  it('shows it for Ollama, and for any provider once a value is saved', () => {
    expect(threadShowsOllamaNumCtx({ ...base, provider: 'ollama' })).toBe(true);
    expect(threadShowsOllamaNumCtx({ ...base, provider: 'anthropic', value: '8192' })).toBe(true);
  });
});
