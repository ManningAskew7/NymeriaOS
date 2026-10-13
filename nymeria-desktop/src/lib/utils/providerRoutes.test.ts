import { describe, expect, it } from 'vitest';

import type { LLMProviderSpec } from '$lib/types';
import { backgroundRouteFields, splitModelRef } from './providerRoutes';

// The thread Background quick-pick (desktop Model tab, mobile Thread Settings)
// writes the fields backgroundRouteFields returns, from GET /settings
// `llm_background_model_resolved` and `llm_background_base_url`. Module and
// test are shared byte-identically by both apps (drift gate EXACT_MATCH).
const CATALOG = [{ id: 'zai' }, { id: 'anthropic' }] as unknown as LLMProviderSpec[];

describe('splitModelRef', () => {
  it('a bare ref rides the main provider: no provider, the whole ref is the model', () => {
    expect(splitModelRef('claude-haiku-4-5', CATALOG)).toEqual({
      provider: null,
      model: 'claude-haiku-4-5',
    });
  });

  it('a recognised provider prefix splits off, even before the catalog loads', () => {
    expect(splitModelRef('openai:gpt-5-mini', [])).toEqual({
      provider: 'openai',
      model: 'gpt-5-mini',
    });
  });

  it('a provider known only from the live catalog splits too, and stays whole without it', () => {
    expect(splitModelRef('zai:glm-4.7', CATALOG)).toEqual({ provider: 'zai', model: 'glm-4.7' });
    expect(splitModelRef('zai:glm-4.7', [])).toEqual({ provider: null, model: 'zai:glm-4.7' });
  });

  it('a colon that is not a provider prefix belongs to the model id', () => {
    expect(splitModelRef('qwen3:8b', CATALOG)).toEqual({ provider: null, model: 'qwen3:8b' });
  });

  it('only the first colon separates the provider, so the model keeps its own tag', () => {
    expect(splitModelRef('ollama:qwen3:8b', CATALOG)).toEqual({
      provider: 'ollama',
      model: 'qwen3:8b',
    });
  });

  it('a leading colon is not an empty provider', () => {
    expect(splitModelRef(':gpt-5', CATALOG)).toEqual({ provider: null, model: ':gpt-5' });
  });
});

describe('backgroundRouteFields', () => {
  // Every pick clears the overrides that belonged to the thread's previous endpoint.
  const CLEARED = { llmApiKey: '', llmProviderRoute: 'default', llmOpenAiApiMode: 'default' };

  it('a provider:model ref without a background base URL: that provider, its normal endpoint', () => {
    expect(backgroundRouteFields('openai:gpt-5-mini', null, CATALOG)).toEqual({
      llmProvider: 'openai',
      llmModel: 'gpt-5-mini',
      llmBaseUrl: '',
      ...CLEARED,
    });
  });

  it('a provider:model ref with a background base URL carries that URL', () => {
    expect(backgroundRouteFields('ollama:qwen3:8b', 'http://host.docker.internal:11434', CATALOG)).toEqual({
      llmProvider: 'ollama',
      llmModel: 'qwen3:8b',
      llmBaseUrl: 'http://host.docker.internal:11434',
      ...CLEARED,
    });
  });

  it('a bare ref resets the provider to inherit the main provider', () => {
    expect(backgroundRouteFields('claude-haiku-4-5', null, CATALOG)).toEqual({
      llmProvider: '',
      llmModel: 'claude-haiku-4-5',
      llmBaseUrl: '',
      ...CLEARED,
    });
  });

  it('a bare ref with a background base URL inherits the provider but takes the URL', () => {
    expect(backgroundRouteFields('qwen3:8b', ' http://localhost:1234/v1 ', CATALOG)).toEqual({
      llmProvider: '',
      llmModel: 'qwen3:8b',
      llmBaseUrl: 'http://localhost:1234/v1',
      ...CLEARED,
    });
  });

  it('no background model set: nothing to apply', () => {
    expect(backgroundRouteFields('', 'http://localhost:1234/v1', CATALOG)).toBeNull();
  });
});
