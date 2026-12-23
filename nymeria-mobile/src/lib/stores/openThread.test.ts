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
    deleteThread: vi.fn().mockResolvedValue(undefined),
  },
}));

import { chatStore } from './chat.svelte';
import {
  removeThreadsAndSettlePane,
  restoreOpenThread,
  switchToThread,
} from './navigation.svelte';
import { threadsStore } from './threads.svelte';
import { api } from '$lib/services/api.svelte';

const mocked = api as unknown as Record<string, Mock>;

/** Each thread's newest history request, answered when the test says so. */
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

  it.each<[string, (request: (typeof answers)[string]) => void]>([
    ['lands', (request) => request.land()],
    ['fails', (request) => request.fail(new Error('API error: 404'))],
  ])('keeps what was said since, when an old request for the same thread %s', async (_name, answer) => {
    // The first one hangs; away and back again is how a user retries it.
    const hung = switchToThread('one');
    const old = answers.one;
    void switchToThread('two');
    const retried = switchToThread('one');
    answers.one.land();
    await retried;
    chatStore.addUserMessage('and since');

    answer(old);
    await hung;

    expect(threadsStore.currentThreadId).toBe('one');
    expect(texts()).toEqual(['said in one', 'and since']);
  });

  it.each([
    ['lands', () => answers.one.land()],
    ['fails', () => answers.one.fail(new Error('API error: 404'))],
  ])('is the new-chat page when the thread went away before its history %s', async (_name, answer) => {
    const before = switchToThread('two');
    answers.two.land();
    await before;
    const opened = switchToThread('one');
    threadsStore.clearCurrent();

    answer();

    expect(await opened).toEqual({ success: true });
    // Not the transcript of the thread before it, with none open.
    expect(chatStore.isBlank).toBe(true);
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
  beforeEach(() => {
    // As a starting app has it: selected, and said to be loading from the
    // first frame.
    threadsStore.selectThread('one');
    chatStore.setLoadingHistory(true);
  });

  it('loads it, although it is the open one already', async () => {
    const loaded = restoreOpenThread();
    expect(chatStore.isLoadingHistory).toBe(true);
    answers.one.land();
    await loaded;
    expect(texts()).toEqual(['said in one']);
    expect(chatStore.isLoadingHistory).toBe(false);
  });

  it('joins the turn it has running, even when its messages are in already', async () => {
    // The event stream catches up on the open thread as soon as it connects.
    chatStore.addUserMessage('from the event stream');
    mocked.getThreadStatus.mockResolvedValue({
      turn: { turnId: 'turn-1', state: 'live', truncated: false, userMessageId: 'g-1' },
    });
    const loaded = restoreOpenThread();
    answers.one.land();
    await loaded;
    expect(chatStore.viewerAttachRequest).toMatchObject({ threadId: 'one', turnId: 'turn-1' });
  });

  it('is the new-chat page when the backend no longer has it', async () => {
    // Still in the list, as a list read a moment earlier would have it.
    mocked.listThreadsWithMetadata.mockResolvedValue({
      threads: [{ thread_id: 'one', title: 'One', pinned: false, platform: 'desktop', platform_meta: null }],
    });
    const loaded = restoreOpenThread();
    answers.one.fail(new Error('API error: 404'));
    await loaded;
    expect(threadsStore.currentThreadId).toBeNull();
    expect(chatStore.isBlank).toBe(true);
  });

  it('stays on it when the backend cannot be reached', async () => {
    const loaded = restoreOpenThread();
    answers.one.fail(new TypeError('Failed to fetch'));
    await loaded;
    expect(threadsStore.currentThreadId).toBe('one');
    expect(chatStore.isLoadingHistory).toBe(false);
  });
});

describe('a starting app with no thread to come back to', () => {
  it('is on the new-chat page, also when the backend has forgotten the one it had', async () => {
    chatStore.setLoadingHistory(true);
    await restoreOpenThread();
    expect(chatStore.isBlank).toBe(true);
    expect(mocked.getThreadHistory).not.toHaveBeenCalled();
  });

  it('leaves alone what was sent from there meanwhile', async () => {
    threadsStore.createThread();
    chatStore.addUserMessage('sent while starting');
    await restoreOpenThread();
    expect(mocked.getThreadHistory).not.toHaveBeenCalled();
    expect(texts()).toEqual(['sent while starting']);
  });
});

describe('deleting a thread', () => {
  const remove = (id: string) =>
    removeThreadsAndSettlePane([id], (threadId) => threadsStore.deleteThread(threadId));

  beforeEach(async () => {
    const opened = switchToThread('two');
    answers.two.land();
    await opened;
  });

  it('that is open brings up the next one, with its own messages', async () => {
    remove('two');
    expect(threadsStore.currentThreadId).toBe('one');
    answers.one.land();
    await vi.waitFor(() => expect(texts()).toEqual(['said in one']));
    expect(chatStore.isLoadingHistory).toBe(false);
  });

  it('that is still loading, the last one there is, leaves the new-chat page at once', () => {
    remove('one');
    threadsStore.clearCurrent();
    void switchToThread('two');
    expect(chatStore.isLoadingHistory).toBe(true);

    remove('two');

    expect(threadsStore.currentThreadId).toBeNull();
    expect(chatStore.isBlank).toBe(true);
  });

  it('that is not open leaves the page alone', () => {
    remove('one');
    expect(threadsStore.currentThreadId).toBe('two');
    expect(texts()).toEqual(['said in two']);
  });
});
