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

// Mobile reads both as "not thinking"; desktop also reads the call's flag.
describe('status events of a model call', () => {
  it('reach the panel, which ends the Thinking label on them', async () => {
    const wire = [
      { type: 'llm_call_started', model: 'claude-opus-5-6', reasoning: true, thread_id: 'thread' },
      { type: 'tool_call_delta', thread_id: 'thread' },
    ];
    const body = wire.map((event) => `data: ${JSON.stringify(event)}\n\n`).join('');
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(body)));

    const events: SSEEvent[] = [];
    for await (const event of new ChatApi().chatStream('hello', 'thread')) events.push(event);

    expect(events.map((event) => event.type)).toEqual(['llm_call_started', 'tool_call_delta']);
  });
});
