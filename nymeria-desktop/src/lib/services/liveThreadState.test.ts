import { beforeEach, describe, expect, it, vi, type Mock } from 'vitest';

// #440, the binding half of threadStateRefresh.test.ts: the deps the chat
// panel and Thread Settings call, bound to the REAL stores. A typed command
// or a panel write must land where the header chips and the status bar read
// (the chat store's stats and active model, the thread-config cache, the
// server settings), so a mis-bound dep fails here rather than leaving the
// chips stale. The api client is the network boundary.

const reg = vi.hoisted(() => ({
  hooks: [] as Array<() => void>,
  generation: 0,
}));

vi.mock('$lib/stores/config.svelte', () => ({
  registerIdentityReloadHook: (hook: () => void) => {
    reg.hooks.push(hook);
    return () => undefined;
  },
  identityReloadGeneration: () => reg.generation,
  scopedKey: (base: string) => base,
  currentIdentityScope: () => null,
  configStore: { identity: { id: 'default', role: 'admin' } },
}));
vi.mock('$lib/stores/errors.svelte', () => ({ errorsStore: { push: vi.fn() } }));
vi.mock('$lib/services/api.svelte', () => ({
  abortCurrentStream: vi.fn(),
  api: {
    executeCommand: vi.fn(),
    getThreadContextStats: vi.fn(),
    getThreadConfig: vi.fn(),
    getServerSettings: vi.fn(),
    listCommands: vi.fn(),
  },
}));
vi.mock('$lib/services/api/humanizeError', () => ({
  humanizeErrorText: (e: unknown, ctx: { action: string; resource: string }) =>
    `Could not ${ctx.action} ${ctx.resource}: ${(e as Error).message}`,
}));

import { refreshLiveThreadState, runLiveTypedCommand } from './liveThreadState';
import { api } from '$lib/services/api.svelte';
import { errorsStore } from '$lib/stores/errors.svelte';
import { chatStore } from '$lib/stores/chat.svelte';
import { commandsStore } from '$lib/stores/commands.svelte';
import { threadsStore } from '$lib/stores/threads.svelte';
import { threadConfigStore } from '$lib/stores/threadConfig.svelte';
import { serverSettingsStore } from '$lib/stores/serverSettings.svelte';
import type { ContextStats, ThreadConfig } from '$lib/types';

function stats(threadId: string, model: string, usagePercentage: number): ContextStats {
  return {
    threadId,
    model,
    totalTokens: 1000,
    inputTokens: 900,
    outputTokens: 100,
    contextLimit: 200_000,
    usagePercentage,
    compactionCount: 0,
    lastCompaction: null,
    contextManagement: 'auto',
  } as ContextStats;
}

function config(threadId: string, model: string | null): ThreadConfig {
  return {
    threadId,
    llmConfig: model ? { model } : null,
    activeLlmFallback: null,
  } as unknown as ThreadConfig;
}

function settings(model: string) {
  return {
    llm_provider: 'anthropic',
    llm_provider_route: 'default',
    llm_model: model,
    llm_background_model_resolved: null,
    memory_char_limit: null,
  };
}

let threadId = '';

beforeEach(() => {
  vi.clearAllMocks();
  for (const hook of reg.hooks) hook();
  chatStore.setContextStats(null);
  chatStore.setActiveModel('fallback-model');
  threadId = threadsStore.createThread().id;
});

describe('the live thread-state deps reach the stores the chips read', () => {
  it('a typed command lands its card, the resolved model, the thread config and the global model', async () => {
    // The header already shows the old global default: a bare `/model`
    // must re-read it, not find the store loaded and skip.
    (api.getServerSettings as Mock).mockResolvedValueOnce(settings('global-old'));
    await serverSettingsStore.load();
    expect(serverSettingsStore.model).toBe('global-old');

    (api.executeCommand as Mock).mockResolvedValue({
      success: true,
      markdown: 'Model for this thread set to claude-x.',
      command: 'model',
      level: 'success',
    });
    (api.getThreadContextStats as Mock).mockResolvedValue(stats(threadId, 'claude-x', 12.5));
    (api.getThreadConfig as Mock).mockResolvedValue(config(threadId, 'claude-x'));
    (api.getServerSettings as Mock).mockResolvedValue(settings('global-y'));

    await runLiveTypedCommand('/model claude-x thread', threadId, '/model');

    expect(api.executeCommand).toHaveBeenCalledWith('/model claude-x thread', threadId);
    const card = chatStore.messages[chatStore.messages.length - 1];
    expect(card).toMatchObject({
      kind: 'command_result',
      commandInput: '/model claude-x thread',
      content: 'Model for this thread set to claude-x.',
      commandLevel: 'success',
    });
    expect(chatStore.activeModel).toBe('claude-x');
    expect(chatStore.contextStats?.usagePercentage).toBe(12.5);
    expect(threadConfigStore.getConfig(threadId)?.llmConfig?.model).toBe('claude-x');
    expect(serverSettingsStore.model).toBe('global-y');
  });

  it('one typed on the new-chat page, where no thread is open, lands too', async () => {
    threadsStore.startNewThread();
    const reserved = threadsStore.pageThreadId;
    (api.executeCommand as Mock).mockResolvedValue({
      success: true,
      markdown: 'Model for this thread set to claude-x.',
      command: 'model',
      level: 'success',
    });
    (api.getThreadContextStats as Mock).mockResolvedValue(stats(reserved, 'claude-x', 0));
    (api.getThreadConfig as Mock).mockResolvedValue(config(reserved, 'claude-x'));

    await runLiveTypedCommand('/model claude-x', reserved, '/model');

    expect(chatStore.activeModel).toBe('claude-x');
    expect(threadConfigStore.getConfig(threadsStore.pageThreadId)?.llmConfig?.model).toBe('claude-x');
  });

  it('a latched server-settings failure stays latched: commands and panel writes add no request and no toast', async () => {
    // #381: a failed GET /settings toasts ONCE and latches; only a
    // reconnect, a settings save or an explicit refresh re-arms it. The
    // post-command refresh must not be a fourth re-arm, or every typed
    // command and every panel Save would toast again.
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    (api.getServerSettings as Mock).mockRejectedValue(
      Object.assign(new Error('Internal Server Error'), { status: 500 })
    );
    await serverSettingsStore.load();
    expect(serverSettingsStore.error).not.toBeNull();
    expect(api.getServerSettings).toHaveBeenCalledTimes(1);
    expect(errorsStore.push).toHaveBeenCalledTimes(1);

    (api.executeCommand as Mock).mockResolvedValue({
      success: true,
      markdown: 'Done.',
      command: 'todo',
      level: 'success',
    });
    (api.getThreadContextStats as Mock).mockResolvedValue(stats(threadId, 'claude-x', 12.5));
    (api.getThreadConfig as Mock).mockResolvedValue(config(threadId, 'claude-x'));

    await runLiveTypedCommand('/help', threadId, '/help');
    await runLiveTypedCommand('/todo add x', threadId, '/todo');
    await refreshLiveThreadState(threadId);
    consoleError.mockRestore();

    expect(api.getServerSettings).toHaveBeenCalledTimes(1);
    expect(errorsStore.push).toHaveBeenCalledTimes(1);
    expect(serverSettingsStore.error).not.toBeNull();
    // The thread's own chips still refresh around the latched settings.
    expect(api.getThreadContextStats).toHaveBeenCalledTimes(3);
    expect(chatStore.activeModel).toBe('claude-x');
    expect(threadConfigStore.getConfig(threadId)?.llmConfig?.model).toBe('claude-x');
  });

  it('a typed /alias command lands the new alias in the catalog the composer palette reads', async () => {
    (api.executeCommand as Mock).mockResolvedValue({
      success: true,
      markdown: 'Alias `/gm` created.',
      command: 'alias create',
      level: 'success',
    });
    (api.getThreadContextStats as Mock).mockResolvedValue(stats(threadId, 'claude-x', 12.5));
    (api.getThreadConfig as Mock).mockResolvedValue(config(threadId, 'claude-x'));
    (api.listCommands as Mock).mockResolvedValue([
      {
        name: 'model', description: 'Switch the model', usage: '/model [name]', category: 'Model',
        subcommands: [], id: 'model', path: ['model'], aliases: [], user_aliases: ['/gm'],
        scope: 'global', surfaces: [], agent_allowed: true, requires_thread: false,
        requires_admin: false, mutates_state: true, danger_level: 'safe', execution_kind: 'command',
      },
    ]);

    await runLiveTypedCommand('/alias create gm model', threadId, '/alias');

    expect(commandsStore.commands.map((c) => c.user_aliases)).toEqual([['/gm']]);
  });

  it('a request failure is the humanized error card and nothing else', async () => {
    (api.executeCommand as Mock).mockRejectedValue(new TypeError('Failed to fetch'));

    await runLiveTypedCommand('/background', threadId, '/background');

    const card = chatStore.messages[chatStore.messages.length - 1];
    expect(card).toMatchObject({
      kind: 'command_result',
      content: 'Could not run the /background command: Failed to fetch',
      status: 'error',
    });
    expect(api.getThreadContextStats).not.toHaveBeenCalled();
    expect(api.getServerSettings).not.toHaveBeenCalled();
    expect(chatStore.activeModel).toBe('fallback-model');
  });

  it('a connection switch mid-command lands no card and no refresh', async () => {
    let answer: (value: unknown) => void = () => undefined;
    (api.executeCommand as Mock).mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    const before = chatStore.messages.length;

    const done = runLiveTypedCommand('/fallback revert', threadId, '/fallback');
    reg.generation += 1;
    answer({ success: true, markdown: 'Ended the fallback hold.', command: 'fallback revert', level: 'success' });
    await done;

    expect(chatStore.messages.length).toBe(before);
    expect(api.getThreadContextStats).not.toHaveBeenCalled();
  });

  it('a panel write (Revert, Save, Reset) refreshes the status bar for the open thread', async () => {
    (api.getThreadContextStats as Mock).mockResolvedValue(stats(threadId, 'claude-configured', 40));
    (api.getThreadConfig as Mock).mockResolvedValue(config(threadId, 'claude-configured'));
    (api.getServerSettings as Mock).mockResolvedValue(settings('global-y'));

    await refreshLiveThreadState(threadId);

    expect(api.getThreadContextStats).toHaveBeenCalledWith(threadId);
    expect(chatStore.activeModel).toBe('claude-configured');
    expect(threadConfigStore.getConfig(threadId)?.llmConfig?.model).toBe('claude-configured');
  });

  it('a panel write for a thread that is not open leaves the status bar alone', async () => {
    const other = threadsStore.createThread().id;
    threadsStore.selectThread(other);
    (api.getThreadContextStats as Mock).mockResolvedValue(stats(threadId, 'claude-configured', 40));
    (api.getThreadConfig as Mock).mockResolvedValue(config(threadId, 'claude-configured'));
    (api.getServerSettings as Mock).mockResolvedValue(settings('global-y'));

    await refreshLiveThreadState(threadId);

    expect(chatStore.activeModel).toBe('fallback-model');
    expect(threadConfigStore.getConfig(threadId)?.llmConfig?.model).toBe('claude-configured');
  });
});
