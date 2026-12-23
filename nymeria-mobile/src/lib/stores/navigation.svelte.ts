import { threadsStore } from './threads.svelte';
import { chatStore } from './chat.svelte';
import { api, hasActiveStreamForThread } from '$lib/services/api.svelte';
import { deleteAndSettlePane } from '$lib/utils/threadDelete';
import { uiStore } from './ui.svelte';

export type SwitchResult =
  | { success: true }
  | { success: false; error: string };

function isNotFoundError(error: unknown): boolean {
  return error instanceof Error && /\b404\b/.test(error.message);
}

// Several loads can be under way (one thread after another tapped); the last
// one started is the one the pane waits for.
let newestLoad = 0;

/**
 * Shared thread-switch pipeline for mobile.
 * Navigates to the chat panel after switching, unless `navigate` is false
 * (a connection switch reopening the backend's last thread from Settings).
 */
export async function switchToThread(
  threadId: string,
  options?: { ensureTitle?: string; navigate?: boolean }
): Promise<SwitchResult> {
  const navigate = options?.navigate !== false;
  if (threadId === threadsStore.currentThreadId) {
    if (navigate) uiStore.goToChat();
    return { success: true };
  }

  if (options?.ensureTitle) {
    threadsStore.ensureThread(threadId, options.ensureTitle);
  }
  threadsStore.selectThread(threadId);
  // Only a listed thread can be opened (an old notification may name one that
  // was deleted since). The pane keeps what it shows.
  if (threadsStore.currentThreadId !== threadId) {
    return { success: false, error: 'That thread is no longer in your list.' };
  }

  // Navigate to chat panel immediately
  if (navigate) uiStore.goToChat();
  return loadOpenThread(threadId);
}

/**
 * Stop waiting for whatever thread is loading: the pane has moved on (the
 * new-chat page, another backend), and nothing else would take the spinner
 * down before that answer is in.
 */
export function abandonThreadLoad(): void {
  newestLoad += 1;
  chatStore.setLoadingHistory(false);
}

/**
 * Bring the open thread's history into the pane, and join a turn it has
 * running: the second half of a thread switch, and what a starting app does
 * for the thread it comes back to. The composer sends nothing meanwhile (it
 * would answer over the transcript on its way), so every end of the newest
 * load lets go of `isLoadingHistory`.
 */
export async function loadOpenThread(threadId: string): Promise<SwitchResult> {
  const load = ++newestLoad;
  /** The answer is in: whether the pane still waits for it. */
  const isWanted = () => {
    // Not after a later one, for the same thread too: what has been said in
    // it since that one landed would go.
    if (load !== newestLoad) return false;
    chatStore.setLoadingHistory(false);
    if (threadsStore.currentThreadId === threadId) return true;
    // The thread went away meanwhile (deleted elsewhere), which leaves none
    // open. What the pane still holds is of the one before it.
    chatStore.clearMessages();
    return false;
  };
  chatStore.prepareForThreadSwitch();
  chatStore.setLoadingHistory(true);

  try {
    const [history, stats, status] = await Promise.all([
      api.getThreadHistory(threadId),
      api.getThreadContextStats(threadId),
      // For the live-attach decision below (backlog #87); a status failure
      // must not block opening the thread.
      api.getThreadStatus(threadId).catch(() => null),
    ]);

    if (!isWanted()) return { success: true };

    chatStore.setMessages(history.messages);
    chatStore.setContextStats(stats);
    chatStore.setActiveModel(stats?.model ?? null);

    // Stream recovery for active interactive streams.
    // Only reuse the last assistant message when it is still streaming;
    // a 'complete' assistant message at the tail is the prior turn's reply
    // and must not absorb a new stream's tool calls / response.
    const hasInteractiveStream = hasActiveStreamForThread(threadId);
    if (hasInteractiveStream) {
      const lastMsg = chatStore.messages[chatStore.messages.length - 1];
      if (lastMsg?.role === 'assistant' && lastMsg.status === 'streaming') {
        chatStore.setLastMessageStreaming();
      } else {
        chatStore.addAssistantMessage();
      }
      chatStore.setStreaming(true);
    } else if (status?.turn?.state === 'live' && !status.turn.truncated) {
      // A holder turn is running that this client did not start (another
      // client of the same user, an autonomous turn since #90 slice 2, or
      // this client's own turn surviving a dropped stream): watch it live
      // (backlog #87). ChatPanel consumes the request, trims the hydrated
      // turn-so-far at the anchor (hidden-wakeup stubs included), and
      // replays + tails the turn buffer. A truncated buffer cannot replay,
      // so skip the attach instead of stalling on an unattachable turn; the
      // thread settles from history at task end (backlog #90 slice 3).
      chatStore.requestViewerAttach(threadId, status.turn);
    }

    return { success: true };
  } catch (error) {
    console.error('Failed to load thread history:', error);
    if (!isWanted()) return { success: true };
    chatStore.clearMessages();
    if (isNotFoundError(error)) {
      threadsStore.clearCurrent();
      await threadsStore.syncFromBackend();
    }
    const message = error instanceof Error ? error.message : 'Could not open that thread.';
    return { success: false, error: message };
  }
}

/**
 * A starting app, once its thread list is in: load the thread it had open.
 * Not over a message sent while the app was starting, which only the new-chat
 * page takes: loading would cut off its reply.
 */
export async function restoreOpenThread(): Promise<void> {
  const threadId = threadsStore.currentThreadId;
  if (threadId && (chatStore.isLoadingHistory || chatStore.messages.length === 0)) {
    await loadOpenThread(threadId);
  } else {
    chatStore.setLoadingHistory(false);
  }
}

/**
 * Leave the open thread for the new-chat page. Nothing is created here, nor
 * by looking at the page (`threadsStore.startNewThread`).
 */
export function openNewChat(): void {
  threadsStore.startNewThread();
  chatStore.prepareForThreadSwitch();
  chatStore.clearMessages();
  abandonThreadLoad();
  uiStore.goToChat();
}

/**
 * Remove threads (through `remove`) and keep the chat pane truthful: the
 * store moves on to another thread, which has to be loaded. Every path that
 * deletes a thread goes through here; the rule is in utils/threadDelete.ts.
 * The user stays in the list they deleted from.
 */
export function removeThreadsAndSettlePane(
  ids: readonly string[],
  remove: (threadId: string) => void
): void {
  deleteAndSettlePane(ids, remove, {
    currentThreadId: () => threadsStore.currentThreadId,
    clearMessages: () => {
      chatStore.clearMessages();
      abandonThreadLoad();
    },
    clearCurrent: () => threadsStore.clearCurrent(),
    openThread: (threadId) => void switchToThread(threadId, { navigate: false }),
  });
}
