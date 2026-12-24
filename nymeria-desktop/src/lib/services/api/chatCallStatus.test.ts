import { afterEach, describe, expect, it, vi } from 'vitest';
import type { SSEEvent } from '$lib/types';

vi.mock('$lib/stores/config.svelte', () => ({ configStore: {} }));
vi.mock('./credentials', () => ({
  CredentialsApi: class {
    getBaseUrl() { return 'http://test'; }
    getHeaders() { return {}; }
  }
}));

import { ChatApi } from './chat';

afterEach(() => vi.unstubAllGlobals());

// Mobile reads only that a call started: it has no "Processing" line.
describe('llm_call_started', () => {
  it('says whether the model call now in flight reasons', async () => {
    const wire = [
      { type: 'llm_call_started', model: 'claude-opus-5-6', reasoning: true, thread_id: 'thread' },
      { type: 'llm_call_started', model: 'gpt-test', thread_id: 'thread' },
    ];
    const body = wire.map((event) => `data: ${JSON.stringify(event)}\n\n`).join('');
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(body)));

    const events: SSEEvent[] = [];
    for await (const event of new ChatApi().chatStream('hello', 'thread')) events.push(event);

    expect(events.map((event) => [event.type, event.data])).toEqual([
      ['llm_call_started', { reasoning: true }],
      ['llm_call_started', { reasoning: false }],
    ]);
  });
});
