import { beforeEach, describe, expect, it, vi, type Mock } from 'vitest';

// The thread the new-chat page works on before it exists: reserved here, in
// no list, and real only once a message or a setting has reached the backend.
// The api client is the network boundary; what the backend holds is `listed`.
//
// Shared byte-for-byte by desktop and mobile (drift gate EXACT_MATCH).

const reg = vi.hoisted(() => ({ hooks: [] as Array<() => void> }));

vi.mock('./config.svelte', () => ({
  scopedKey: (base: string) => base,
  registerIdentityReloadHook: (hook: () => void) => {
    reg.hooks.push(hook);
    return () => undefined;
  },
}));
vi.mock('$lib/services/api.svelte', () => ({
  api: {
    listThreadsWithMetadata: vi.fn(),
    listThreadTeams: vi.fn().mockResolvedValue([]),
    deleteThread: vi.fn().mockResolvedValue(undefined),
  },
}));

import { threadsStore } from './threads.svelte';
import { api } from '$lib/services/api.svelte';

const list = api.listThreadsWithMetadata as Mock;
let listed: string[] = [];

function row(id: string) {
  return {
    thread_id: id,
    title: `${id} title`,
    pinned: false,
    platform: 'desktop',
    platform_meta: null,
    created_at: null,
    updated_at: null,
    title_source: 'user',
  };
}

/** A thread-list request that answers when told to, with the list as it was. */
function heldList() {
  const answer = { threads: listed.map(row) };
  let release: () => void = () => undefined;
  list.mockImplementationOnce(
    () => new Promise((resolve) => (release = () => resolve(answer))),
  );
  return () => release();
}

const ids = () => threadsStore.threads.map((t) => t.id);

beforeEach(() => {
  const stored = new Map<string, string>();
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => stored.get(key) ?? null,
    setItem: (key: string, value: string) => void stored.set(key, value),
    removeItem: (key: string) => void stored.delete(key),
  });
  listed = ['older'];
  list.mockReset().mockImplementation(async () => ({ threads: listed.map(row) }));
  threadsStore.reset();
});

describe('the new-chat page has a thread to work on that does not exist', () => {
  it('names one for settings and commands, in no list and not open', async () => {
    await threadsStore.syncFromBackend();

    expect(threadsStore.currentThreadId).toBeNull();
    expect(threadsStore.currentThread).toBeUndefined();
    expect(threadsStore.pageThreadId).toMatch(/^[0-9a-f-]{36}$/);
    expect(threadsStore.pageThread).toMatchObject({
      id: threadsStore.pageThreadId,
      title: 'New Thread',
    });
    expect(ids()).toEqual(['older']);
  });

  it('is the open thread as soon as there is one', async () => {
    await threadsStore.syncFromBackend();
    threadsStore.selectThread('older');

    expect(threadsStore.pageThreadId).toBe('older');
    expect(threadsStore.pageThread.title).toBe('older title');
  });

  it('is a fresh one each time the page is opened, and again leaves no row', async () => {
    await threadsStore.syncFromBackend();
    const first = threadsStore.pageThreadId;
    threadsStore.selectThread('older');

    threadsStore.startNewThread();

    expect(threadsStore.currentThreadId).toBeNull();
    expect(threadsStore.pageThreadId).not.toBe(first);
    expect(ids()).toEqual(['older']);
  });
});

describe('the first message starts it', () => {
  it('under the id the page was set up on, once', async () => {
    await threadsStore.syncFromBackend();
    const draft = threadsStore.pageThreadId;

    const thread = threadsStore.createThread();

    expect(thread.id).toBe(draft);
    expect(threadsStore.currentThreadId).toBe(draft);
    expect(ids()).toEqual([draft, 'older']);

    threadsStore.startNewThread();
    expect(threadsStore.pageThreadId).not.toBe(draft);
    expect(threadsStore.createThread().id).not.toBe(draft);
  });

  it('and a list asked for before it reached the backend does not drop it', async () => {
    const answer = heldList();
    const sync = threadsStore.syncFromBackend();
    const { id } = threadsStore.createThread();
    answer();
    await sync;

    expect(threadsStore.currentThreadId).toBe(id);
    expect(ids()).toEqual([id, 'older']);

    // The backend lists it: one row, and the backend's title.
    listed = [id, 'older'];
    await threadsStore.syncFromBackend();
    expect(threadsStore.threads.map((t) => t.title)).toEqual([`${id} title`, 'older title']);

    // From then on the backend's word is final: gone there is gone here.
    listed = ['older'];
    await threadsStore.syncFromBackend();
    expect(ids()).toEqual(['older']);
    expect(threadsStore.currentThreadId).toBeNull();
  });

  it('and one deleted elsewhere before any list showed it goes, once the backend had it', async () => {
    const early = heldList();
    const sync = threadsStore.syncFromBackend();
    const { id } = threadsStore.createThread();
    // Its reply has begun, and the list on its way is still from before.
    threadsStore.threadAnswered(id);
    early();
    await sync;
    expect(ids()).toEqual([id, 'older']);

    // The next one was asked for after that, so it is right about the thread.
    await threadsStore.syncFromBackend();
    expect(ids()).toEqual(['older']);
    expect(threadsStore.currentThreadId).toBeNull();
  });

  it('one deleted before the backend ever listed it stays deleted', async () => {
    const { id } = threadsStore.createThread();
    threadsStore.deleteThread(id);
    // Nothing else is open, so this is the new-chat page: its next thread is
    // not the one just deleted.
    expect(threadsStore.currentThreadId).toBeNull();
    expect(threadsStore.pageThreadId).not.toBe(id);

    await threadsStore.syncFromBackend();
    expect(ids()).toEqual(['older']);
  });
});

describe('a setting or a command starts it', () => {
  it('the thread the backend now lists under its id is the open one', async () => {
    const draft = threadsStore.pageThreadId;
    listed = [draft, 'older'];

    await threadsStore.syncFromBackend();

    expect(threadsStore.currentThreadId).toBe(draft);
    expect(ids()).toEqual([draft, 'older']);
    // Remembered like any open thread: an app that starts again is back in it.
    expect(threadsStore.savedCurrentThreadId()).toBe(draft);
    threadsStore.startNewThread();
    expect(threadsStore.pageThreadId).not.toBe(draft);
  });

  it('but a user who opened another thread meanwhile stays there', async () => {
    await threadsStore.syncFromBackend();
    const draft = threadsStore.pageThreadId;
    listed = [draft, 'older'];
    threadsStore.selectThread('older');

    await threadsStore.syncFromBackend();

    expect(threadsStore.currentThreadId).toBe('older');
    expect(ids()).toEqual([draft, 'older']);
    // Its id is taken: the next new thread must not write into it.
    threadsStore.clearCurrent();
    expect(threadsStore.pageThreadId).not.toBe(draft);
  });

  it('and one who asked for another new thread gets a new one', async () => {
    const draft = threadsStore.pageThreadId;
    listed = [draft, 'older'];
    threadsStore.startNewThread();

    await threadsStore.syncFromBackend();

    expect(threadsStore.currentThreadId).toBeNull();
    expect(threadsStore.pageThreadId).not.toBe(draft);
  });

  it('is seen even when a list was already on its way when it was saved', async () => {
    const answer = heldList();
    const sync = threadsStore.syncFromBackend();
    const draft = threadsStore.pageThreadId;
    listed = [draft, 'older'];

    await threadsStore.syncFromBackend();
    expect(list).toHaveBeenCalledTimes(1);
    answer();
    await sync;

    await vi.waitFor(() => expect(threadsStore.currentThreadId).toBe(draft));
    expect(list).toHaveBeenCalledTimes(2);
  });
});

describe('another backend or account', () => {
  it.each([
    ['a switch', () => threadsStore.reset()],
    ['a change of account', () => reg.hooks.forEach((hook) => hook())],
  ])('%s takes neither the reserved id nor an unlisted thread along', async (_name, change) => {
    const { id } = threadsStore.createThread();
    threadsStore.startNewThread();
    const draft = threadsStore.pageThreadId;

    change();
    await threadsStore.syncFromBackend();

    expect(ids()).toEqual(['older']);
    expect(threadsStore.pageThreadId).not.toBe(draft);
    expect(threadsStore.pageThreadId).not.toBe(id);
  });

  it.each([
    ['a switch', () => threadsStore.reset()],
    ['a change of account', () => reg.hooks.forEach((hook) => hook())],
  ])('%s does not repeat a list the last one still wanted', async (_name, change) => {
    const answer = heldList();
    const sync = threadsStore.syncFromBackend();
    void threadsStore.syncFromBackend();

    change();
    await threadsStore.syncFromBackend();
    answer();
    await sync;

    // The one overtaken, and the new backend's own.
    expect(list).toHaveBeenCalledTimes(2);
    expect(ids()).toEqual(['older']);
  });
});
