import { beforeEach, describe, expect, it, vi } from 'vitest';

// When the pane is the new-chat page, over the real chat, threads and
// navigation stores. The api client is the network boundary.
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
    getThreadHistory: vi.fn(() => new Promise(() => undefined)),
    getThreadContextStats: vi.fn(() => new Promise(() => undefined)),
    getThreadStatus: vi.fn(() => new Promise(() => undefined)),
  },
}));

import { chatStore } from './chat.svelte';
import { openNewChat, switchToThread } from './navigation.svelte';
import { threadsStore } from './threads.svelte';
import type { ContextStats } from '$lib/types';

beforeEach(() => {
  threadsStore.reset();
  chatStore.clearMessages();
  chatStore.setLoadingHistory(false);
});

describe('the new-chat page', () => {
  it('is what an app with nothing open shows', () => {
    expect(chatStore.isBlank).toBe(true);
  });

  it('gives way to the first message, or a command card', () => {
    chatStore.addUserMessage('hello');

    expect(chatStore.isBlank).toBe(false);
  });

  it('does not show for a thread that is loading, or whose messages were compacted away', () => {
    chatStore.setLoadingHistory(true);
    expect(chatStore.isBlank).toBe(false);

    chatStore.setLoadingHistory(false);
    chatStore.setContextStats({ compactionCount: 1 } as ContextStats);
    expect(chatStore.isBlank).toBe(false);
  });

  it('opens over a thread whose history is still on its way', () => {
    const { id } = threadsStore.createThread();
    threadsStore.startNewThread();
    void switchToThread(id);
    chatStore.addUserMessage('from that thread');
    expect(threadsStore.currentThreadId).toBe(id);
    expect(chatStore.isLoadingHistory).toBe(true);

    openNewChat();

    expect(threadsStore.currentThreadId).toBeNull();
    expect(chatStore.isBlank).toBe(true);
  });

  it('opens over a reply still streaming, which goes on without the page', () => {
    const { id } = threadsStore.createThread();
    chatStore.addUserMessage('hello');
    chatStore.addAssistantMessage();
    const generation = chatStore.beginStream(id);
    chatStore.setCompacting(true, 'Compacting');

    openNewChat();

    expect(chatStore.ownsStream(generation)).toBe(false);
    expect(chatStore.isStreaming).toBe(false);
    expect(chatStore.isCompacting).toBe(false);
    expect(chatStore.isBlank).toBe(true);
  });
});
