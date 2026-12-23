import { beforeEach, describe, expect, it, vi, type Mock } from 'vitest';

// Opening a thread, on a click and when a starting app comes back to one,
// over the real chat, threads and navigation stores. The api client is the
// network boundary. While a thread loads the composer sends nothing, so
// `isLoadingHistory` staying up is a composer that is dead.
//
// Shared byte-for-byte by desktop and mobile (drift gate EXACT_MATCH).

vi.mock('./config.svelte', () => ({
  scopedKey: (base: string) => base,
  registerIdentityReloadHook: () => () => undefined,
}));
vi.mock('./syncPoll.svelte', () => ({ startSyncPoll: vi.fn() }));
vi.mock('$lib/services/api.svelte', () => ({
  abortCurrentStream: vi.fn(),
  hasActiveStreamForThread: () => false,
  api: {
    getThreadHistory: vi.fn(),
    getThreadContextStats: vi.fn(),
    getThreadStatus: vi.fn(),
    listThreadsWithMetadata: vi.fn(),
    listThreadTeams: vi.fn().mockResolvedValue([]),
  },
}));

import { chatStore } from './chat.svelte';
import { loadOpenThread, switchToThread } from './navigation.svelte';
import { threadsStore } from './threads.svelte';
import { api } from '$lib/services/api.svelte';

const mocked = api as unknown as Record<string, Mock>;

/** Each thread's history request, answered when the test says so. */
let answers: Record<string, { land: () => void; fail: (error: Error) => void }> = {};
const texts = () => chatStore.messages.map((m) => m.content);

beforeEach(() => {
  answers = {};
  vi.spyOn(console, 'error').mockImplementation(() => undefined);
  mocked.getThreadHistory.mockReset().mockImplementation(
    (id: string) =>
      new Promise((resolve, reject) => {
        answers[id] = {
          land: () =>
            resolve({
              messages: [{ id: `m-${id}`, role: 'user', content: `said in ${id}`, timestamp: new Date() }],
            }),
          fail: reject,
        };
      }),
  );
  mocked.getThreadContextStats.mockReset().mockResolvedValue(null);
  mocked.getThreadStatus.mockReset().mockResolvedValue({ turn: null });
  mocked.listThreadsWithMetadata.mockReset().mockResolvedValue({ threads: [] });
  threadsStore.reset();
  threadsStore.ensureThread('one', 'One');
  threadsStore.ensureThread('two', 'Two');
  chatStore.clearMessages();
  chatStore.setLoadingHistory(false);
});

describe('opening a thread', () => {
  it('shows its history, and then takes messages', async () => {
    const opened = switchToThread('one');
    expect(threadsStore.currentThreadId).toBe('one');
    expect(chatStore.isLoadingHistory).toBe(true);

    answers.one.land();

    expect(await opened).toEqual({ success: true });
    expect(texts()).toEqual(['said in one']);
    expect(chatStore.isLoadingHistory).toBe(false);
  });

  it('waits for the last one clicked, whichever lands first', async () => {
    const first = switchToThread('one');
    const second = switchToThread('two');

    answers.one.land();
    await first;
    expect(texts()).toEqual([]);
    expect(chatStore.isLoadingHistory).toBe(true);

    answers.two.land();
    await second;
    expect(texts()).toEqual(['said in two']);
    expect(chatStore.isLoadingHistory).toBe(false);
  });

  it.each([
    ['lands', () => answers.one.land()],
    ['fails', () => answers.one.fail(new Error('API error: 404'))],
  ])('takes messages again when the thread went away before its history %s', async (_name, answer) => {
    const opened = switchToThread('one');
    threadsStore.clearCurrent();

    answer();

    expect(await opened).toEqual({ success: true });
    expect(texts()).toEqual([]);
    expect(chatStore.isLoadingHistory).toBe(false);
  });

  it('that the list does not have leaves the page alone', async () => {
    const opened = switchToThread('one');
    answers.one.land();
    await opened;

    const result = await switchToThread('deleted-since');

    expect(result).toEqual({ success: false, error: expect.stringContaining('no longer') });
    expect(threadsStore.currentThreadId).toBe('one');
    expect(texts()).toEqual(['said in one']);
    expect(chatStore.isLoadingHistory).toBe(false);
  });
});

describe('coming back to the thread that was open', () => {
  beforeEach(() => threadsStore.selectThread('one'));

  it('loads it, although it is the open one already', async () => {
    const loaded = loadOpenThread('one');
    expect(chatStore.isLoadingHistory).toBe(true);
    answers.one.land();
    await loaded;
    expect(texts()).toEqual(['said in one']);
    expect(chatStore.isLoadingHistory).toBe(false);
  });

  it('joins the turn it has running', async () => {
    mocked.getThreadStatus.mockResolvedValue({
      turn: { turnId: 'turn-1', state: 'live', truncated: false, userMessageId: 'g-1' },
    });
    const loaded = loadOpenThread('one');
    answers.one.land();
    await loaded;
    expect(chatStore.viewerAttachRequest).toMatchObject({ threadId: 'one', turnId: 'turn-1' });
  });

  it('is the new-chat page when the backend no longer has it', async () => {
    const loaded = loadOpenThread('one');
    answers.one.fail(new Error('API error: 404'));
    await loaded;
    expect(threadsStore.currentThreadId).toBeNull();
    expect(chatStore.isBlank).toBe(true);
  });

  it('stays on it when the backend cannot be reached', async () => {
    const loaded = loadOpenThread('one');
    answers.one.fail(new TypeError('Failed to fetch'));
    expect(await loaded).toEqual({ success: false, error: 'Failed to fetch' });
    expect(threadsStore.currentThreadId).toBe('one');
    expect(chatStore.isLoadingHistory).toBe(false);
  });
});
