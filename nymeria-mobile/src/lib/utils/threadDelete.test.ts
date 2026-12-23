import { describe, expect, it } from 'vitest';
import { deleteAndSettlePane, paneAfterDelete } from './threadDelete';

describe('paneAfterDelete', () => {
  it('opens the thread the store moved to when the open thread was deleted', () => {
    // The store has already moved on by the time anyone can ask, so the
    // answer must come from the id read before the delete.
    expect(paneAfterDelete('open', ['open'], 'survivor')).toEqual({
      kind: 'open',
      threadId: 'survivor',
    });
  });

  it('empties the pane when the open thread was the last one', () => {
    expect(paneAfterDelete('open', ['open'], null)).toEqual({ kind: 'empty' });
  });

  it('leaves the pane alone when another thread was deleted', () => {
    expect(paneAfterDelete('open', ['other'], 'open')).toEqual({ kind: 'keep' });
    expect(paneAfterDelete(null, ['other'], null)).toEqual({ kind: 'keep' });
  });

  it('handles a bulk delete that includes the open thread', () => {
    expect(paneAfterDelete('b', ['a', 'b', 'c'], 'd')).toEqual({ kind: 'open', threadId: 'd' });
    expect(paneAfterDelete('b', ['a', 'c'], 'b')).toEqual({ kind: 'keep' });
  });

  it('never reopens a thread that was itself deleted', () => {
    expect(paneAfterDelete('a', ['a', 'b'], 'b')).toEqual({ kind: 'empty' });
  });
});

/**
 * A stand-in for the thread and chat stores that behaves the way the real
 * ones do where it matters: removing the open thread moves the selection to
 * the first thread left, and opening the thread that is already selected
 * does nothing (the real switch short-circuits on it).
 */
function fakeStores(threadIds: string[], open: string | null) {
  let threads = [...threadIds];
  let current = open;
  const log: string[] = [];
  let paneShows: string | null = open;
  return {
    log,
    get current() {
      return current;
    },
    get paneShows() {
      return paneShows;
    },
    remove(id: string) {
      threads = threads.filter((t) => t !== id);
      if (current === id) current = threads[0] ?? null;
    },
    ports: {
      currentThreadId: () => current,
      clearMessages: () => {
        log.push('clearMessages');
        paneShows = null;
      },
      clearCurrent: () => {
        log.push('clearCurrent');
        current = null;
      },
      openThread: (id: string) => {
        log.push(`open:${id}`);
        if (id === current) return;
        current = id;
        paneShows = id;
      },
    },
  };
}

describe('deleteAndSettlePane', () => {
  it('shows the surviving thread after the open one is deleted', () => {
    const stores = fakeStores(['a', 'b', 'c'], 'a');
    const result = deleteAndSettlePane(['a'], stores.remove, stores.ports);
    expect(result).toEqual({ kind: 'open', threadId: 'b' });
    expect(stores.current).toBe('b');
    // The pane holds the survivor's history, not the deleted thread's.
    expect(stores.paneShows).toBe('b');
  });

  it('drops the selection before opening, or the open would be skipped', () => {
    const stores = fakeStores(['a', 'b'], 'a');
    deleteAndSettlePane(['a'], stores.remove, stores.ports);
    expect(stores.log).toEqual(['clearMessages', 'clearCurrent', 'open:b']);
  });

  it('empties the pane when the last thread is deleted', () => {
    const stores = fakeStores(['a'], 'a');
    expect(deleteAndSettlePane(['a'], stores.remove, stores.ports)).toEqual({ kind: 'empty' });
    expect(stores.paneShows).toBeNull();
    expect(stores.log).toEqual(['clearMessages']);
  });

  it('does not touch the pane when a different thread is deleted', () => {
    const stores = fakeStores(['a', 'b'], 'a');
    expect(deleteAndSettlePane(['b'], stores.remove, stores.ports)).toEqual({ kind: 'keep' });
    expect(stores.paneShows).toBe('a');
    expect(stores.log).toEqual([]);
  });

  it('settles once after a bulk delete that includes the open thread', () => {
    const stores = fakeStores(['a', 'b', 'c', 'd'], 'b');
    const removed: string[] = [];
    deleteAndSettlePane(
      ['a', 'b', 'c'],
      (id) => {
        removed.push(id);
        stores.remove(id);
      },
      stores.ports
    );
    expect(removed).toEqual(['a', 'b', 'c']);
    expect(stores.paneShows).toBe('d');
    expect(stores.log).toEqual(['clearMessages', 'clearCurrent', 'open:d']);
  });
});
