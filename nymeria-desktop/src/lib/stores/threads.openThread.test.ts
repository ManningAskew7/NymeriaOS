import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// Which thread a starting app opens. A window that reloads keeps its thread;
// a launch starts on the new-chat page; the Outlook pane, rebuilt by Outlook
// with every email, keeps its thread as if it had never closed. Each case
// imports the store afresh, which is what a starting app does.

vi.mock('./config.svelte', () => ({
  scopedKey: (base: string) => base,
  registerIdentityReloadHook: () => () => undefined,
}));
vi.mock('$lib/services/api.svelte', () => ({
  api: { listThreadsWithMetadata: vi.fn(), listThreadTeams: vi.fn() },
}));

const outlook = vi.hoisted(() => ({ on: false }));
vi.mock('./outlook.svelte', () => ({
  outlookStore: {
    get isOutlookMode() {
      return outlook.on;
    },
  },
}));

function memoryStorage() {
  const data = new Map<string, string>();
  return {
    getItem: (key: string) => data.get(key) ?? null,
    setItem: (key: string, value: string) => void data.set(key, value),
    removeItem: (key: string) => void data.delete(key),
  };
}

const THREADS = ['one', 'two', 'telegram_42'].map((id) => ({
  id,
  title: id,
  createdAt: '2026-12-01T00:00:00Z',
  updatedAt: '2026-12-01T00:00:00Z',
  messageCount: 0,
}));

/** The app starts: in the same window (a reload), or in a new one. */
async function start({ newWindow = false } = {}) {
  if (newWindow) vi.stubGlobal('sessionStorage', memoryStorage());
  vi.resetModules();
  return (await import('./threads.svelte')).threadsStore;
}

beforeEach(() => {
  outlook.on = false;
  vi.stubGlobal('localStorage', memoryStorage());
  vi.stubGlobal('sessionStorage', memoryStorage());
  localStorage.setItem('nymeria-threads', JSON.stringify(THREADS));
});
afterEach(() => vi.unstubAllGlobals());

describe('the thread a starting app opens', () => {
  it('is none in a new window, whatever was open in the last one', async () => {
    (await start()).selectThread('two');

    const next = await start({ newWindow: true });

    expect(next.currentThreadId).toBeNull();
    expect(next.threads.map((t) => t.id)).toEqual(['one', 'two', 'telegram_42']);
    // A connection switch still knows it: it reopens each backend's last one.
    expect(next.savedCurrentThreadId()).toBe('two');
  });

  it('is the one this window had, after a reload', async () => {
    (await start()).selectThread('two');

    expect((await start()).currentThreadId).toBe('two');
  });

  it('is a chat app`s own thread too, after a reload, but not on coming back to its backend', async () => {
    (await start()).selectThread('telegram_42');

    const after = await start();

    expect(after.currentThreadId).toBe('telegram_42');
    expect(after.savedCurrentThreadId()).toBeNull();
  });

  it('is none after a switch that left none open, though the backend`s last one is kept', async () => {
    const before = await start();
    before.selectThread('two');

    before.reset();

    const after = await start();
    expect(after.currentThreadId).toBeNull();
    expect(after.savedCurrentThreadId()).toBe('two');
  });

  it('is the one on show, in a window popped out of the Outlook pane', async () => {
    outlook.on = true;
    (await start()).selectThread('two');

    // The browser hands the new window a copy of this one's session, and
    // Outlook is not in it.
    outlook.on = false;

    expect((await start()).currentThreadId).toBe('two');
  });

  it('is none after a reload of the new-chat page', async () => {
    const before = await start();
    before.selectThread('two');
    before.startNewThread();

    const after = await start();

    expect(after.currentThreadId).toBeNull();
    expect(after.savedCurrentThreadId()).toBeNull();
  });

  it('is the last one in the Outlook pane, which is a new window every time', async () => {
    outlook.on = true;
    (await start()).selectThread('two');

    expect((await start({ newWindow: true })).currentThreadId).toBe('two');
  });
});
