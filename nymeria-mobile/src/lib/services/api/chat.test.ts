import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('$lib/stores/config.svelte', () => ({ configStore: {} }));
vi.mock('./credentials', () => ({
  CredentialsApi: class {
    getBaseUrl() { return 'http://test'; }
    getHeaders() { return {}; }
  }
}));

import { ChatApi, consumeTurnReplay, consumeTurnStream } from './chat';

afterEach(() => vi.unstubAllGlobals());

describe('direct turn stream recovery', () => {
  it.each([false, true])('recovers a replay gap, including before its start frame (%s)', async (hasStart) => {
    const wire = [
      ...(hasStart ? [{ type: 'turn_started', turn_id: 'turn-1', thread_id: 'thread-1' }] : []),
      { type: 'response', content: 'partial reply', thread_id: 'thread-1' },
      { type: 'turn_replay_gap', turn_id: 'turn-1', thread_id: 'thread-1' },
      { type: 'response', content: 'must not mark this complete', thread_id: 'thread-1' }
    ].map(event => `data: ${JSON.stringify(event)}\n\n`).join('');
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(wire)));
    const displayed: unknown[] = [];
    const started: string[] = [];
    const recovered: string[] = [];
    const recovering = await consumeTurnStream(
      new ChatApi().chatStream('hello', 'thread-1'),
      event => displayed.push(event),
      turnId => started.push(turnId),
      turnId => recovered.push(turnId)
    );
    expect(recovering).toBe(true);
    expect(recovered).toEqual(['turn-1']);
    expect(started).toEqual(hasStart ? ['turn-1'] : []);
    expect(displayed).toEqual([expect.objectContaining({ type: 'response', data: { content: 'partial reply', isComplete: false } })]);
  });

  it('finishes a complete turn without starting recovery', async () => {
    const wire = [
      { type: 'turn_started', turn_id: 'turn-2', thread_id: 'thread-2' },
      { type: 'response', content: 'complete reply', thread_id: 'thread-2' },
      { type: 'done', thread_id: 'thread-2' }
    ].map(event => `data: ${JSON.stringify(event)}\n\n`).join('');
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(wire)));
    const displayed: string[] = [];
    const recovered: string[] = [];
    const recovering = await consumeTurnStream(
      new ChatApi().chatStream('hello', 'thread-2'),
      event => displayed.push(event.type), () => {}, turnId => recovered.push(turnId)
    );
    expect(recovering).toBe(false);
    expect(displayed).toEqual(['response', 'done']);
    expect(recovered).toEqual([]);
  });
});


it('keeps a dispatched partial and target link when replay is unavailable', async () => {
  const wire = [
    { type: 'dispatched', target_thread_id: 'target-thread', title: 'Target', thread_id: 'caller' },
    { type: 'response', content: 'partial target reply', thread_id: 'caller' },
    { type: 'turn_replay_gap', turn_id: 'target-turn', thread_id: 'caller' }
  ].map(event => `data: ${JSON.stringify(event)}\n\n`).join('');
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(wire)));
  const displayed: Array<{ type: string; data: unknown }> = [];
  const recovered: string[] = [];
  const recovering = await consumeTurnStream(
    new ChatApi().chatStream('@target hello', 'caller'),
    event => displayed.push(event), () => {}, turnId => recovered.push(turnId)
  );
  expect(recovering).toBe(false);
  expect(recovered).toEqual([]);
  expect(displayed.map(event => event.type)).toEqual(['dispatched', 'response', 'error']);
  expect(displayed[0].data).toMatchObject({ threadId: 'target-thread', title: 'Target' });
  expect(displayed[1].data).toMatchObject({ content: 'partial target reply' });
  expect(displayed[2].data).toMatchObject({ code: 'turn_replay_gap', message: expect.stringContaining('linked thread') });
});


describe('queue stream promotion', () => {
  it('exposes a promoted holder and its whole response, including a final line without newline', async () => {
    const wire = [
      { type: 'queued', content: 'Waiting' },
      { type: 'dispatched', target_thread_id: 'child', title: 'Child', thread_id: 'thread' },
      { type: 'turn_started', turn_id: 'promoted', thread_id: 'thread' },
      { type: 'tool_call', id: 'tc', name: 'lookup', args: {} },
      { type: 'response', content: 'promoted answer', thread_id: 'thread' },
      { type: 'done', thread_id: 'thread' }
    ].map(event => `data: ${JSON.stringify(event)}`).join('\n\n');
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(wire)));
    const events = [];
    for await (const event of new ChatApi().queuePromptStream('next', 'thread', new AbortController())) {
      events.push(event);
    }
    expect(events.map(event => event.type)).toEqual(['queued', 'turn_started', 'dispatched', 'tool_call', 'response', 'done']);
    expect(events.find(event => event.type === 'response')?.data).toMatchObject({ content: 'promoted answer' });
    expect(events.find(event => event.type === 'dispatched')?.data).toMatchObject({ threadId: 'child' });
  });

  it('retains a queue receipt ID and suppresses holder fanout before promotion', async () => {
    const wire = [
      { type: 'prompt_queued', prompt_id: 'server-prompt', position: 2, source: 'user' },
      { type: 'response', content: 'holder response must render only once' },
      { type: 'prompt_absorbed' }
    ].map(event => `data: ${JSON.stringify(event)}\n\n`).join('');
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(wire)));
    const events = [];
    for await (const event of new ChatApi().queuePromptStream('next', 'thread', new AbortController())) events.push(event);
    expect(events.map(event => event.type)).toEqual(['prompt_queued', 'prompt_absorbed']);
    expect(events[0].data).toMatchObject({ promptId: 'server-prompt', position: 2 });
  });
});

vi.mock('$lib/stores/threadConfig.svelte', () => ({ threadConfigStore: { getConfig: () => null } }));
import { ThreadsApi } from './threads';
import { adoptCurrentStream, abortCurrentStream, hasActiveStreamForThread } from './chat';
import { isThinkingUpdate } from '$lib/utils/reasoningEffort';
import { createChatStore } from '$lib/stores/chat.svelte';
// Lets the history test load the real ApiBase (base.ts imports the errors
// store, whose import chain pulls in every app store).
vi.mock('$lib/stores/errors.svelte', () => ({ errorsStore: { push: vi.fn() } }));
// The chat store reaches the api singleton only to stop a turn; mocked so the
// whole api module chain is not pulled in.
vi.mock('$lib/services/api.svelte', () => ({ abortCurrentStream: vi.fn(), api: {} }));

it.each([
  [200, { withdrawn: true }, true],
  [404, { detail: { code: 'prompt_not_queued' } }, true],
  [404, { detail: 'Thread not found' }, false],
  [503, { detail: 'Service unavailable' }, false]
])('withdrawal handles status %s without hiding other failures', async (status, body, success) => {
  const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify(body), { status: Number(status) }));
  vi.stubGlobal('fetch', fetchMock);
  const result = new ChatApi().withdrawQueuedPrompt('thread/one', 'prompt/id');
  if (success) await expect(result).resolves.toBeUndefined();
  else await expect(result).rejects.toThrow();
  expect(fetchMock).toHaveBeenCalledWith('http://test/threads/thread%2Fone/queue/prompt%2Fid',
    expect.objectContaining({ method: 'DELETE' }));
});

it('Stop keeps the adopted controller after a predecessor closes', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('data: {"type":"turn_started","turn_id":"old"}\n\n')));
  const old = new ChatApi().chatStream('original', 'thread');
  await old.next();
  const promoted = new AbortController();
  adoptCurrentStream(promoted, 'thread');
  await old.return(undefined);
  expect(hasActiveStreamForThread('thread')).toBe(true);
  expect(promoted.signal.aborted).toBe(false);
  abortCurrentStream();
  expect(promoted.signal.aborted).toBe(true);
  expect(hasActiveStreamForThread('thread')).toBe(false);
});

it('maps live and saved batch inputs to identical source-marked content', async () => {
  const inputs = [
    { prompt_id: 'p1', message_id: 'graph-1', position: 1, total: 2, source: 'user', source_label: 'Manning', user_id: 'owner', enqueued_at: 1, text: 'first', model_content: '[Time: first]\n[Trigger: User | queued request 1/2 | source: Manning]\n\nfirst' },
    { prompt_id: 'p2', message_id: 'graph-2', position: 2, total: 2, source: 'callable', source_label: 'Research Agent', user_id: 'owner', enqueued_at: 2, text: 'second', model_content: '[Time: second]\n[Trigger: Callable | queued request 2/2 | source: Research Agent]\n\nsecond' }
  ];
  vi.stubGlobal('fetch', vi.fn()
    .mockResolvedValueOnce(new Response(`data: ${JSON.stringify({ type: 'prompt_injected', batch_id: 'b1', count: 2, prompt_ids: ['p1', 'p2'], prompts: inputs })}\n\n`))
    .mockResolvedValueOnce(new Response(JSON.stringify({ messages: [
      { role: 'system', kind: 'queued_batch', content: 'Batched inputs', queued_batch: { id: 'b1', total: 2, inputs } },
      { role: 'assistant', content: 'Shared reply' }
    ] }))));
  const stream = new ChatApi().chatStream('start', 'thread');
  const live = (await stream.next()).value as import('$lib/types').SSEEvent;
  await stream.return(undefined);
  const history = await new ThreadsApi().getThreadHistory('thread');
  const saved = history.messages[0];
  expect(saved.kind).toBe('queued_batch');
  expect(saved.queuedBatch).toEqual((live.data as { queuedBatch: unknown }).queuedBatch);
  expect(saved.queuedBatch?.inputs.map(input => [input.source, input.sourceLabel, input.modelContent]))
    .toEqual(inputs.map(input => [input.source, input.source_label, input.model_content]));
  expect(saved.queuedBatch?.inputs.map(input => input.messageId)).toEqual(['graph-1', 'graph-2']);
  expect(saved.graphMessageId).toBeUndefined();
  expect(history.messages[1].content).toBe('Shared reply');
});


it.each([false, true])('promotes an initial replay gap and preserves dispatch routing (%s)', async dispatched => {
  const wire = [
    ...(dispatched ? [{ type: 'dispatched', target_thread_id: 'target', title: 'Target', thread_id: 'caller' }] : []),
    { type: 'turn_replay_gap', turn_id: 'holder', thread_id: 'caller' }
  ].map(e => `data: ${JSON.stringify(e)}\n\n`).join('');
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(wire)));
  const events = [];
  for await (const event of new ChatApi().queuePromptStream('next', 'caller', new AbortController())) events.push(event);
  expect(events.map(e => e.type)).toEqual(dispatched ? ['dispatched', 'turn_replay_gap'] : ['turn_replay_gap']);
  expect(events.at(-1)?.data).toMatchObject({ turnId: 'holder' });
});


it.each(['provider_error', 'cancelled'])('keeps a replayed %s and partial output instead of reconciling it away', async code => {
  const rendered: unknown[] = [];
  let attached = false;
  async function* replay(): AsyncGenerator<import('$lib/types').SSEEvent> {
    yield { type: 'turn_attach', data: {}, timestamp: new Date() };
    yield { type: 'response', data: { content: 'partial reply' }, timestamp: new Date() };
    yield { type: 'error', data: { code, message: 'visible terminal reason' }, timestamp: new Date() };
    yield { type: 'done', data: {}, timestamp: new Date() };
  }
  const outcome = await consumeTurnReplay(replay(), event => rendered.push(event.data),
    () => { attached = true; }, () => true);
  expect(attached).toBe(true);
  expect(outcome).toBe('failed');
  expect(rendered).toEqual([{ content: 'partial reply' }, { code, message: 'visible terminal reason' }, {}]);
});

it.each([
  ['turn_not_found', 'reconcile'], ['reattach_failed', 'retry']
])('preserves recovery control %s without rendering it as a model error', async (code, expected) => {
  async function* replay(): AsyncGenerator<import('$lib/types').SSEEvent> {
    yield { type: 'error', data: { code }, timestamp: new Date() };
  }
  const rendered: unknown[] = [];
  const outcome = await consumeTurnReplay(replay(), event => rendered.push(event), () => {}, () => true);
  expect(outcome).toBe(expected);
  expect(rendered).toEqual([]);
});


describe('context usage on the stream and the REST endpoint', () => {
  const statsWire = {
    thread_id: 'thread', model: 'claude-opus-5-5', total_tokens: 181_234, input_tokens: 9_000,
    output_tokens: 1_200, context_limit: 1_000_000, usage_percentage: 18.1, compact_trigger_tokens: 400_000,
    compaction_count: 2, last_compaction: null, context_management: 'auto_compact'
  };
  const wire = (events: object[]) => events.map(e => `data: ${JSON.stringify(e)}\n\n`).join('');

  async function streamed(events: object[]) {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(wire(events))));
    const out: import('$lib/types').SSEEvent[] = [];
    for await (const event of new ChatApi().chatStream('hello', 'thread')) out.push(event);
    return out;
  }

  it('maps each live context_usage event mid-turn, in order, before done', async () => {
    const events = await streamed([
      { type: 'context_usage', thread_id: 'thread', seq: 3, model: 'claude-opus-5-5', total_tokens: 120_000,
        context_limit: 1_000_000, usage_percentage: 12, compact_trigger_tokens: 400_000, context_management: 'auto_compact' },
      { type: 'tool_call', id: 'tc', name: 'lookup', args: {}, thread_id: 'thread' },
      { type: 'context_usage', thread_id: 'thread', seq: 7, model: 'claude-opus-5-5', total_tokens: 181_234,
        context_limit: 1_000_000, usage_percentage: 18.1, compact_trigger_tokens: null, context_management: 'auto_compact' },
      { type: 'done', thread_id: 'thread' }
    ]);
    expect(events.map(e => e.type)).toEqual(['context_usage', 'tool_call', 'context_usage', 'done']);
    expect(events[0]).toMatchObject({ threadId: 'thread', data: {
      threadId: 'thread', model: 'claude-opus-5-5', totalTokens: 120_000, contextLimit: 1_000_000,
      usagePercentage: 12, compactTriggerTokens: 400_000, contextManagement: 'auto_compact'
    } });
    expect(events[2].data).toMatchObject({ totalTokens: 181_234, compactTriggerTokens: null });
    expect((events[2].data as { dispatchedTo?: unknown }).dispatchedTo).toBeUndefined();
  });

  it("keeps a dispatched turn's context_usage marked as dispatched", async () => {
    const [event] = await streamed([{
      type: 'context_usage', thread_id: 'thread', total_tokens: 5_000, context_limit: 200_000,
      usage_percentage: 2.5, compact_trigger_tokens: 160_000, context_management: 'auto_compact',
      dispatched_to: { thread_id: 'target', title: 'Target', original_thread_id: 'thread' }
    }]);
    expect(event.type).toBe('context_usage');
    expect(event.data).toMatchObject({ totalTokens: 5_000, dispatchedTo: { threadId: 'target', title: 'Target' } });
  });

  it('carries the compaction trigger through the done event stats', async () => {
    const events = await streamed([{ type: 'done', thread_id: 'thread', model: 'claude-opus-5-5', context_stats: statsWire }]);
    expect((events[0].data as { contextStats?: unknown }).contextStats).toMatchObject({
      totalTokens: 181_234, contextLimit: 1_000_000, compactTriggerTokens: 400_000, compactionCount: 2
    });
    const off = await streamed([{ type: 'done', thread_id: 'thread', context_stats: { ...statsWire, compact_trigger_tokens: null } }]);
    expect((off[0].data as { contextStats?: { compactTriggerTokens: unknown } }).contextStats?.compactTriggerTokens).toBeNull();
  });

  it('carries the compaction trigger through GET /threads/{id}/context', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ ...statsWire, processing: true }))));
    expect(await new ThreadsApi().getThreadContextStats('thread')).toMatchObject({
      threadId: 'thread', totalTokens: 181_234, compactTriggerTokens: 400_000, compactionCount: 2, processing: true
    });
  });
});


it('preserves a received replay error when the transport subsequently fails', async () => {
  async function* replay(): AsyncGenerator<import('$lib/types').SSEEvent> {
    yield { type: 'error', data: { code: 'provider_error', message: 'Provider rejected request' }, timestamp: new Date() };
    throw new TypeError('network lost after terminal error');
  }
  const rendered: unknown[] = [];
  const outcome = await consumeTurnReplay(replay(), event => rendered.push(event.data), () => {}, () => true);
  expect(outcome).toBe('failed');
  expect(rendered).toEqual([{ code: 'provider_error', message: 'Provider rejected request' }]);
});


describe('thinking display: progress updates and the unsupported notice', () => {
  const wire = (events: object[]) => events.map(e => `data: ${JSON.stringify(e)}\n\n`).join('');

  async function streamed(events: object[]) {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(wire(events))));
    const out: import('$lib/types').SSEEvent[] = [];
    for await (const event of new ChatApi().chatStream('hello', 'thread')) out.push(event);
    return out;
  }

  it('keeps the update flag on a marked thinking delta and adds none to reasoning', async () => {
    const [update, reasoning] = await streamed([
      { type: 'thinking', content: 'Found the ticket; ', update: true, thread_id: 'thread' },
      { type: 'thinking', content: 'weighing the options', thread_id: 'thread' }
    ]);
    expect(update).toMatchObject({ type: 'thinking', data: { message: 'Found the ticket; ', update: true } });
    expect(reasoning.type).toBe('thinking');
    expect(reasoning.data).toEqual({ message: 'weighing the options' });
  });

  it('passes on thinking that has no text yet', async () => {
    const events = await streamed([
      { type: 'thinking', content: '', thread_id: 'thread' },
      { type: 'done', thread_id: 'thread' }
    ]);
    expect(events[0]).toMatchObject({ type: 'thinking', data: { message: '' } });
  });

  it('maps thinking_display_unsupported to a notice event carrying the server copy', async () => {
    const content = 'Updates are not supported for claude-opus-4-8, continuing in summarized reasoning mode.';
    const events = await streamed([
      { type: 'thinking_display_unsupported', model: 'claude-opus-4-8', content, thread_id: 'thread' },
      { type: 'done', thread_id: 'thread' }
    ]);
    expect(events.map(e => e.type)).toEqual(['thinking_display_unsupported', 'done']);
    expect(events[0]).toMatchObject({ threadId: 'thread', data: { model: 'claude-opus-4-8', content } });
  });

  it('a history reload yields the steps the chat store built live, even from one burst', async () => {
    const live = await streamed([
      { type: 'thinking', content: 'Plan the search.' },
      { type: 'thinking', content: 'Checking ', update: true },
      { type: 'thinking', content: 'the ticket.', update: true },
      { type: 'response', content: 'Owner ' },
      { type: 'response', content: 'found.' },
      { type: 'thinking', content: 'Opening it.', update: true },
      { type: 'tool_call', id: 'tc-1', name: 'lookup', args: {} },
      { type: 'response', content: 'Starting the ' },
      { type: 'response', content: 'lookup.' },
      { type: 'thinking', content: 'Ticket in hand.', update: true }
    ]);

    // Through the chat store, as the chat view feeds it, so its throttle is
    // part of the comparison. A replayed turn (a reconnect, or opening a
    // thread mid-turn) arrives in bursts: the throttle's clock is frozen, so
    // each burst lands inside one window.
    let liveSteps: import('$lib/types').MessageStep[] = [];
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'performance'] });
    try {
      vi.advanceTimersByTime(1_000);
      const store = createChatStore();
      store.addAssistantMessage();
      // The chat view's dispatch for these events (MainPanel, ChatPanel).
      for (const event of live) {
        const data = event.data as {
          message?: string; update?: boolean; content?: string;
          id?: string; name?: string; arguments?: Record<string, unknown>;
        };
        if (event.type === 'thinking') store.addThinkingStep(data.message ?? '', data.update === true);
        else if (event.type === 'response') store.addResponseStep(data.content ?? '');
        else if (event.type === 'tool_call') {
          store.addToolCallStep(data.id ?? '', data.name ?? '', data.arguments ?? {});
          vi.advanceTimersByTime(1_000); // the tool runs; the next burst opens a fresh window
        }
      }
      vi.advanceTimersByTime(100); // nothing closes the last burst: the window's timer must show it
      liveSteps = store.messages[store.messages.length - 1].steps ?? [];
    } finally {
      vi.useRealTimers();
    }

    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ messages: [
      { role: 'assistant', content: 'Owner found.Starting the lookup.', steps: [
        { type: 'thinking', content: 'Plan the search.' },
        { type: 'thinking', content: 'Checking the ticket.', update: true },
        { type: 'response', content: 'Owner found.' },
        { type: 'thinking', content: 'Opening it.', update: true },
        { type: 'tool_call', id: 'tc-1', name: 'lookup', arguments: {} },
        { type: 'response', content: 'Starting the lookup.' },
        { type: 'thinking', content: 'Ticket in hand.', update: true }
      ] }
    ] }))));
    // This file's credentials mock cuts the class chain above ApiBase, where
    // the history step normalizer lives: graft the real one back on.
    const { ApiBase } = await import('./base');
    const threads = Object.assign(new ThreadsApi(), {
      normalizeMessageStep: (ApiBase.prototype as unknown as { normalizeMessageStep: unknown }).normalizeMessageStep
    });
    const saved = (await threads.getThreadHistory('thread')).messages[0].steps ?? [];

    const shape = (steps: import('$lib/types').MessageStep[]) =>
      steps.map(step => [step.type, isThinkingUpdate(step), step.type === 'tool_call' ? step.id : step.content]);
    expect(shape(liveSteps)).toEqual(shape(saved));
    expect(shape(saved)).toEqual([
      ['thinking', false, 'Plan the search.'],
      ['thinking', true, 'Checking the ticket.'],
      ['response', false, 'Owner found.'],
      ['thinking', true, 'Opening it.'],
      ['tool_call', false, 'tc-1'],
      ['response', false, 'Starting the lookup.'],
      ['thinking', true, 'Ticket in hand.']
    ]);
    // A reasoning step carries no flag at all, from history or from the stream.
    expect('update' in saved[0]).toBe(false);
    expect('update' in liveSteps[0]).toBe(false);
  });
});

describe('the client named on a prompt', () => {
  // The agent reads it on its trigger line (`| Client: Desktop`).
  it.each([
    [false, 'desktop'],
    [true, 'mobile']
  ])('is this app, on every way a prompt is sent (native shell: %s)', async (native, client) => {
    vi.stubGlobal('window', native ? { Capacitor: {} } : {});
    const fetchMock = vi.fn().mockImplementation(async () => new Response('data: {"type":"done"}\n\n'));
    vi.stubGlobal('fetch', fetchMock);
    const api = new ChatApi();
    for await (const _ of api.chatStream('hello', 'thread-1')) { /* drain */ }
    for await (const _ of api.queuePromptStream('also', 'thread-1', new AbortController())) { /* drain */ }
    fetchMock.mockImplementationOnce(async () => new Response('{}'));
    await api.chatSync('plain', 'thread-1');
    const sent = fetchMock.mock.calls.map(([, init]) => JSON.parse(init.body).client);
    expect(sent).toEqual([client, client, client]);
  });
});
