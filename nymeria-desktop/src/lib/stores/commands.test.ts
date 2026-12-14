import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';

// Capture the identity-reload hook and stub the api singleton so the heavy
// api/index.ts chain (and the real config store) stay out of the test.
const { listCommandsMock, identityHooks } = vi.hoisted(() => ({
  listCommandsMock: vi.fn(),
  identityHooks: [] as Array<() => void>,
}));

vi.mock('$lib/services/api.svelte', () => ({
  api: { listCommands: listCommandsMock },
}));

vi.mock('./config.svelte', () => ({
  registerIdentityReloadHook: (fn: () => void) => {
    identityHooks.push(fn);
  },
}));

import { createCommandsStore } from './commands.svelte';
import type { SlashCommandInfo } from '$lib/types';

function cmd(
  name: string,
  execution_kind: SlashCommandInfo['execution_kind'] = 'command',
  extra: Partial<SlashCommandInfo> = {}
): SlashCommandInfo {
  return {
    name,
    description: `${name} description`,
    usage: `/${name}`,
    category: 'Test',
    subcommands: [],
    id: name.replace(/\s+/g, '.'),
    path: name.split(' '),
    aliases: [],
    scope: 'global',
    surfaces: [],
    agent_allowed: true,
    requires_thread: false,
    requires_admin: false,
    mutates_state: false,
    danger_level: 'safe',
    execution_kind,
    ...extra,
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe('commandsStore: one shared catalog cache (backlog #135)', () => {
  let store: ReturnType<typeof createCommandsStore>;

  beforeEach(() => {
    listCommandsMock.mockReset();
    identityHooks.length = 0;
    store = createCommandsStore();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('serves concurrent palette and routing consumers from ONE fetch', async () => {
    listCommandsMock.mockResolvedValue([cmd('compact', 'chat_stream'), cmd('model')]);

    const [, roots] = await Promise.all([store.ensureLoaded(), store.chatStreamRoots()]);

    expect(listCommandsMock).toHaveBeenCalledTimes(1);
    expect(store.commands.map((c) => c.name)).toEqual(['compact', 'model']);
    expect(store.loaded).toBe(true);
    expect(roots.has('/compact')).toBe(true);
  });

  it('routes the one-token aliases of a chat-stream command with it, and nothing else', async () => {
    listCommandsMock.mockResolvedValue([
      cmd('compact', 'chat_stream', {
        aliases: ['/compress', '/Summarize', '/thread compact'],
        user_aliases: ['/c'],
      }),
      cmd('quick', 'chat_stream', {
        listed_aliases: [{ name: 'btw', usage: '/btw <prompt>', description: 'Ask on the side' }],
      }),
      // A command-endpoint command's aliases stay on the command endpoint.
      cmd('thread switch', 'command', {
        aliases: ['/switch', '/resume'],
        listed_aliases: [{ name: 'resume', usage: '/resume <id>', description: 'Open a thread' }],
      }),
    ]);

    const roots = await store.chatStreamRoots();

    // `/thread compact` is an alias too, but `/thread` heads every thread
    // command: routing it to the chat stream would break the rest.
    expect([...roots].sort()).toEqual(['/btw', '/c', '/compact', '/compress', '/quick', '/summarize']);
  });

  it('derives chat-stream roots from execution_kind and the ROOT path segment', async () => {
    listCommandsMock.mockResolvedValue([
      cmd('compact', 'chat_stream'),
      cmd('orchestrate clear', 'chat_stream'), // multi-segment path: root only
      cmd('model'), // plain command: excluded
    ]);

    const roots = await store.chatStreamRoots();

    expect([...roots].sort()).toEqual(['/compact', '/orchestrate']);
  });

  it('degrades to the static fallback roots on a failed fetch, without a refetch per call', async () => {
    listCommandsMock.mockRejectedValue(new TypeError('Failed to fetch'));

    const roots = await store.chatStreamRoots();

    // The static set covers the live chat_stream catalog: `/continue`
    // re-drives a halted turn; `/resume` opens another thread now, so it
    // must reach the command endpoint like any other command.
    expect(roots.has('/compact')).toBe(true);
    expect(roots.has('/continue')).toBe(true);
    expect(roots.has('/resume')).toBe(false);
    expect(store.commands).toEqual([]);

    // Within the retry window every consumer call is a no-op, not a request
    // per keystroke against a down backend.
    await store.chatStreamRoots();
    await store.ensureLoaded();
    expect(listCommandsMock).toHaveBeenCalledTimes(1);
  });

  it('retries after the backoff window and recovers the catalog', async () => {
    const t0 = 1_000_000;
    const now = vi.spyOn(Date, 'now').mockReturnValue(t0);
    listCommandsMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    await store.ensureLoaded();
    expect(listCommandsMock).toHaveBeenCalledTimes(1);

    // Backend comes back; past the window the next consumer retries.
    now.mockReturnValue(t0 + 16_000);
    listCommandsMock.mockResolvedValue([cmd('compact', 'chat_stream')]);
    const roots = await store.chatStreamRoots();

    expect(listCommandsMock).toHaveBeenCalledTimes(2);
    expect(store.loaded).toBe(true);
    expect(roots.has('/compact')).toBe(true);
  });

  it('resets on identity reload and refetches for the new account', async () => {
    listCommandsMock.mockResolvedValue([cmd('model')]);
    await store.ensureLoaded();
    expect(store.commands).toHaveLength(1);

    identityHooks.forEach((fn) => fn());
    expect(store.commands).toEqual([]);
    expect(store.loaded).toBe(false);

    listCommandsMock.mockResolvedValue([cmd('think')]);
    await store.ensureLoaded();
    expect(listCommandsMock).toHaveBeenCalledTimes(2);
    expect(store.commands.map((c) => c.name)).toEqual(['think']);
  });

  it('the routing await never hangs a send on a stuck catalog fetch', async () => {
    vi.useFakeTimers();
    try {
      // A HUNG backend: the fetch neither resolves nor rejects.
      listCommandsMock.mockReturnValue(new Promise<SlashCommandInfo[]>(() => {}));

      const rootsPromise = store.chatStreamRoots();
      await vi.advanceTimersByTimeAsync(3_100);
      const roots = await rootsPromise;

      // Past the deadline the send routes with the fallback set.
      expect(roots.has('/compact')).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it('discards an in-flight fetch that resolves after an identity reload', async () => {
    let resolveFetch!: (v: SlashCommandInfo[]) => void;
    listCommandsMock.mockReturnValue(
      new Promise<SlashCommandInfo[]>((resolve) => {
        resolveFetch = resolve;
      })
    );

    const pending = store.ensureLoaded();
    identityHooks.forEach((fn) => fn());
    resolveFetch([cmd('model')]);
    await pending;

    // The stale response must not leak into the new account's cache.
    expect(store.commands).toEqual([]);
    expect(store.loaded).toBe(false);
  });

  it('refresh re-reads a loaded catalog so a new user alias reaches the palette', async () => {
    listCommandsMock.mockResolvedValue([cmd('model')]);
    await store.ensureLoaded();
    await store.ensureLoaded();
    expect(listCommandsMock).toHaveBeenCalledTimes(1);

    listCommandsMock.mockResolvedValue([cmd('model', 'command', { user_aliases: ['/gm'] })]);
    await store.refresh();

    expect(listCommandsMock).toHaveBeenCalledTimes(2);
    expect(store.commands[0].user_aliases).toEqual(['/gm']);
  });

  it('a failed refresh keeps the catalog the palette already has', async () => {
    listCommandsMock.mockResolvedValue([cmd('model'), cmd('think')]);
    await store.ensureLoaded();
    vi.spyOn(console, 'warn').mockImplementation(() => undefined);

    listCommandsMock.mockRejectedValue(new TypeError('Failed to fetch'));
    await store.refresh();

    expect(store.commands.map((c) => c.name)).toEqual(['model', 'think']);
    expect(store.loaded).toBe(true);
  });

  it('a slower earlier fetch never overwrites a newer refresh', async () => {
    const first = deferred<SlashCommandInfo[]>();
    const second = deferred<SlashCommandInfo[]>();
    listCommandsMock.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);

    const initial = store.ensureLoaded();
    const refreshed = store.refresh();
    second.resolve([cmd('model', 'command', { user_aliases: ['/gm'] })]);
    await refreshed;
    first.resolve([cmd('model')]);
    await initial;

    expect(store.commands[0].user_aliases).toEqual(['/gm']);
  });
});
