/**
 * Keeping the chat pane truthful when threads are deleted.
 *
 * `threadsStore.deleteThread` (and `deleteThreadLocal`) move `currentThreadId`
 * on to another thread as part of the delete, and nothing loads that thread.
 * So "was the open thread deleted?" can only be answered from the id read
 * BEFORE deleting: asking afterwards never matches, which is how the pane
 * came to keep a deleted thread's messages under the next thread's title.
 */
export type PaneAfterDelete =
  | { kind: 'keep' }
  | { kind: 'empty' }
  | { kind: 'open'; threadId: string };

export function paneAfterDelete(
  /** The open thread, read before the delete. */
  currentBefore: string | null,
  deleted: Iterable<string>,
  /** The thread the store selected once the delete finished. */
  currentAfter: string | null
): PaneAfterDelete {
  const deletedIds = new Set(deleted);
  if (currentBefore === null || !deletedIds.has(currentBefore)) return { kind: 'keep' };
  // The store never selects a thread it just removed; a stale id here would
  // reopen a thread that no longer exists.
  if (currentAfter === null || deletedIds.has(currentAfter)) return { kind: 'empty' };
  return { kind: 'open', threadId: currentAfter };
}

/** What `deleteAndSettlePane` needs from the stores (injected for tests). */
export interface DeletePanePorts {
  currentThreadId(): string | null;
  clearMessages(): void;
  /** Drop the selection without choosing another thread. */
  clearCurrent(): void;
  /** Select a thread and load its history. */
  openThread(threadId: string): unknown;
}

/**
 * Delete threads through `remove`, then make the pane match: untouched when
 * the open thread survived, emptied when nothing is left, otherwise showing
 * the thread the store moved to, loaded properly.
 */
export function deleteAndSettlePane(
  ids: readonly string[],
  remove: (threadId: string) => void,
  ports: DeletePanePorts
): PaneAfterDelete {
  const openBefore = ports.currentThreadId();
  for (const id of ids) remove(id);
  const next = paneAfterDelete(openBefore, ids, ports.currentThreadId());
  if (next.kind === 'keep') return next;
  ports.clearMessages();
  if (next.kind === 'open') {
    // The thread switch is a no-op for the thread the store already calls
    // current, so the selection is dropped first: the switch then loads it.
    ports.clearCurrent();
    ports.openThread(next.threadId);
  }
  return next;
}
