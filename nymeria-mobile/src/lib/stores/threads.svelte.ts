import type { Thread, ThreadPlatform, ThreadFolder, SortMode } from '$lib/types';
import { api } from '$lib/services/api.svelte';
import { scopedKey, registerIdentityReloadHook } from './config.svelte';
import { generateId } from '$lib/utils/ids';
import { platformFromThreadId, isPlatformNativeThreadId } from '$lib/utils/threadPlatform';

// localStorage keys are namespaced by the connected backend + account (the
// identity scope, #242). See config.svelte.ts::scopedKey for details.
const STORAGE_KEY_BASE = 'nymeria-threads';
const CURRENT_THREAD_KEY_BASE = 'nymeria-current-thread';
const FOLDERS_KEY_BASE = 'nymeria-thread-folders';
const SORT_MODE_KEY_BASE = 'nymeria-thread-sort-mode';
const STORAGE_KEY = () => scopedKey(STORAGE_KEY_BASE);
const CURRENT_THREAD_KEY = () => scopedKey(CURRENT_THREAD_KEY_BASE);
const FOLDERS_KEY = () => scopedKey(FOLDERS_KEY_BASE);
const SORT_MODE_KEY = () => scopedKey(SORT_MODE_KEY_BASE);

// Guard against concurrent sync calls (e.g. Vite dev mode double-mount). One
// asked for meanwhile runs after: what it wants to see may be newer than what
// the one in flight was sent for.
let syncInProgress = false;
let syncAgain = false;

function loadCurrentThreadId(threads: Thread[]): string | null {
  if (typeof localStorage === 'undefined') return null;
  try {
    const id = localStorage.getItem(CURRENT_THREAD_KEY());
    if (id && threads.some((t) => t.id === id)) return id;
  } catch (e) {
    console.error('Failed to load current thread ID:', e);
  }
  return null;
}

// Moved into createThreadsStore() closure — see saveCurrentThreadId() inside the store

function loadThreads(): Thread[] {
  if (typeof localStorage === 'undefined') return [];

  try {
    const stored = localStorage.getItem(STORAGE_KEY());
    if (stored) {
      const threads = JSON.parse(stored);
      return threads.map((t: Thread) => ({
        ...t,
        createdAt: new Date(t.createdAt),
        updatedAt: new Date(t.updatedAt),
        platform: t.platform || platformFromThreadId(t.id),
        callable: t.callable ?? t.platform === 'callable',
      }));
    }
  } catch (e) {
    console.error('Failed to load threads:', e);
  }

  return [];
}

function saveThreads(threads: Thread[]): void {
  if (typeof localStorage === 'undefined') return;

  try {
    localStorage.setItem(STORAGE_KEY(), JSON.stringify(threads));
  } catch (e) {
    console.error('Failed to save threads:', e);
  }
}

function loadFolders(): ThreadFolder[] {
  if (typeof localStorage === 'undefined') return [];
  try {
    const stored = localStorage.getItem(FOLDERS_KEY());
    if (stored) {
      const folders = JSON.parse(stored);
      return folders.map((f: ThreadFolder) => ({
        ...f,
        createdAt: new Date(f.createdAt),
      }));
    }
  } catch (e) {
    console.error('Failed to load folders:', e);
  }
  return [];
}

function saveFolders(folders: ThreadFolder[]): void {
  if (typeof localStorage === 'undefined') return;
  try {
    localStorage.setItem(FOLDERS_KEY(), JSON.stringify(folders));
  } catch (e) {
    console.error('Failed to save folders:', e);
  }
}

function loadSortMode(): SortMode {
  if (typeof localStorage === 'undefined') return 'recent';
  try {
    const stored = localStorage.getItem(SORT_MODE_KEY());
    if (stored && ['recent', 'oldest', 'alphabetical', 'tasks', 'active'].includes(stored)) {
      return stored as SortMode;
    }
  } catch (e) {
    console.error('Failed to load sort mode:', e);
  }
  return 'recent';
}

function saveSortMode(mode: SortMode): void {
  if (typeof localStorage === 'undefined') return;
  try {
    localStorage.setItem(SORT_MODE_KEY(), mode);
  } catch (e) {
    console.error('Failed to save sort mode:', e);
  }
}

function generateTitleFromMessage(message: string, maxLength: number = 40): string {
  // Clean up the message - remove extra whitespace
  const cleaned = message.trim().replace(/\s+/g, ' ');

  if (cleaned.length <= maxLength) {
    return cleaned;
  }

  // Try to truncate at a word boundary
  const truncated = cleaned.slice(0, maxLength);
  const lastSpace = truncated.lastIndexOf(' ');

  if (lastSpace > maxLength * 0.6) {
    return truncated.slice(0, lastSpace) + '…';
  }

  return truncated + '…';
}

function createThreadsStore() {
  const initialThreads = loadThreads();
  let threads = $state<Thread[]>(initialThreads);
  let currentThreadId = $state<string | null>(loadCurrentThreadId(initialThreads));
  let threadTaskCounts = $state<Record<string, number>>({});
  let activeThreadTasks = $state<Set<string>>(new Set());
  let folders = $state<ThreadFolder[]>(loadFolders());
  let sortMode = $state<SortMode>(loadSortMode());

  // The id the next new thread takes. With no thread open the new-chat page
  // works on it (its model and tool badges, its settings, slash commands), so
  // what is set up there is what the first message runs with. It is in no
  // list, and nothing exists under it until that message or a setting is
  // sent: the backend creates a thread at its first write.
  let draftId = $state(generateId());
  function draftThread(): Thread {
    return {
      id: draftId,
      title: 'New Thread',
      createdAt: new Date(),
      updatedAt: new Date(),
      messageCount: 0,
    };
  }
  // Threads begun here that no backend list has shown yet, each with the last
  // list request that may not know it: any, until the backend has answered
  // for the thread. Such a list must not drop it, and the reply streaming into
  // it, when it lands. A later one is right: the thread was deleted elsewhere.
  const unlisted = new Map<string, number>();
  let listsAsked = 0;

  // Gates the UI on the first sync attempt so cached localStorage threads
  // don't render as authoritative before /me + syncFromBackend complete.
  let initialSyncDone = $state(false);
  let lastSyncError = $state<string | null>(null);
  // Bumped on every scope reload and reset: a sync that started against the
  // previous backend must not land its thread list on the new one.
  let syncGeneration = 0;

  // Reload from localStorage when the scope changes (another backend or
  // another account) or a connection switch forces a reload: new scope,
  // potentially different data.
  registerIdentityReloadHook(() => {
    syncGeneration += 1;
    syncInProgress = false;
    syncAgain = false;
    threads = loadThreads();
    currentThreadId = loadCurrentThreadId(threads);
    draftId = generateId();
    unlisted.clear();
    folders = loadFolders();
    sortMode = loadSortMode();
    // Task spinners and badge counts are the previous backend's: a same-id
    // thread on the new one (Telegram DMs, spawned threads) must not inherit
    // them, and nothing from the new backend would ever clear them.
    threadTaskCounts = {};
    activeThreadTasks = new Set();
    // Re-arm the gate so the new user's first sync controls the sidebar.
    initialSyncDone = false;
    lastSyncError = null;
  });

  function saveCurrentThreadId(id: string | null): void {
    if (typeof localStorage === 'undefined') return;
    try {
      if (id) {
        // Use metadata platform if available, fall back to ID-prefix detection
        const thread = threads.find(t => t.id === id);
        const platform = thread?.platform || platformFromThreadId(id);
        const platformNativeId = isPlatformNativeThreadId(id);
        // Only skip native platform threads. A desktop-created UUID can still
        // render as Telegram after a chat-app binding and should restore.
        if (platform !== 'desktop' && platform !== 'callable' && platformNativeId) {
          localStorage.removeItem(CURRENT_THREAD_KEY());
          return;
        }
        localStorage.setItem(CURRENT_THREAD_KEY(), id);
      } else {
        localStorage.removeItem(CURRENT_THREAD_KEY());
      }
    } catch (e) {
      console.error('Failed to save current thread ID:', e);
    }
  }

  return {
    get threads() {
      return threads;
    },
    get currentThreadId() {
      return currentThreadId;
    },
    get currentThread(): Thread | undefined {
      return threads.find((t) => t.id === currentThreadId);
    },
    /**
     * The thread the page on screen belongs to: the open one, or the one the
     * new-chat page will start. For what works on either (settings, badges,
     * commands, attachment limits); anything about messages needs a real
     * thread and reads `currentThreadId`.
     */
    get pageThreadId(): string {
      return currentThreadId ?? draftId;
    },
    get pageThread(): Thread {
      return threads.find((t) => t.id === currentThreadId) ?? draftThread();
    },
    get initialSyncDone() {
      return initialSyncDone;
    },
    get lastSyncError() {
      return lastSyncError;
    },

    // Group threads by date
    get groupedThreads(): { label: string; threads: Thread[] }[] {
      const now = new Date();
      const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
      const yesterday = new Date(today);
      yesterday.setDate(yesterday.getDate() - 1);
      const weekAgo = new Date(today);
      weekAgo.setDate(weekAgo.getDate() - 7);

      const groups: { label: string; threads: Thread[] }[] = [
        { label: 'Today', threads: [] },
        { label: 'Yesterday', threads: [] },
        { label: 'Previous 7 Days', threads: [] },
        { label: 'Older', threads: [] }
      ];

      const sorted = [...threads].sort(
        (a, b) => b.updatedAt.getTime() - a.updatedAt.getTime()
      );

      for (const thread of sorted) {
        const threadDate = new Date(
          thread.updatedAt.getFullYear(),
          thread.updatedAt.getMonth(),
          thread.updatedAt.getDate()
        );

        if (threadDate >= today) {
          groups[0].threads.push(thread);
        } else if (threadDate >= yesterday) {
          groups[1].threads.push(thread);
        } else if (threadDate >= weekAgo) {
          groups[2].threads.push(thread);
        } else {
          groups[3].threads.push(thread);
        }
      }

      return groups.filter((g) => g.threads.length > 0);
    },

    // Folder & sort getters
    get folders() {
      return folders;
    },
    get sortMode() {
      return sortMode;
    },
    get unfiledThreads(): Thread[] {
      const filedIds = new Set(folders.flatMap(f => f.threadIds));
      return threads.filter(t => !filedIds.has(t.id));
    },
    get sortedUnfiledThreads(): Thread[] {
      const unfiled = this.unfiledThreads;
      // Pin-aware comparator: pinned items always float to top
      const pinFirst = (a: Thread, b: Thread) => (b.pinned ? 1 : 0) - (a.pinned ? 1 : 0);
      switch (sortMode) {
        case 'recent':
          return [...unfiled].sort((a, b) => pinFirst(a, b) || b.updatedAt.getTime() - a.updatedAt.getTime());
        case 'oldest':
          return [...unfiled].sort((a, b) => pinFirst(a, b) || a.createdAt.getTime() - b.createdAt.getTime());
        case 'alphabetical':
          return [...unfiled].sort((a, b) => pinFirst(a, b) || a.title.toLowerCase().localeCompare(b.title.toLowerCase()));
        case 'tasks': {
          return [...unfiled].sort((a, b) => {
            const p = pinFirst(a, b);
            if (p !== 0) return p;
            const countDiff = (threadTaskCounts[b.id] ?? 0) - (threadTaskCounts[a.id] ?? 0);
            if (countDiff !== 0) return countDiff;
            return b.updatedAt.getTime() - a.updatedAt.getTime();
          });
        }
        case 'active': {
          return [...unfiled].sort((a, b) => {
            const p = pinFirst(a, b);
            if (p !== 0) return p;
            const aActive = activeThreadTasks.has(a.id) ? 1 : 0;
            const bActive = activeThreadTasks.has(b.id) ? 1 : 0;
            if (bActive !== aActive) return bActive - aActive;
            return b.updatedAt.getTime() - a.updatedAt.getTime();
          });
        }
        default:
          return unfiled;
      }
    },
    get groupedUnfiledThreads(): { label: string; threads: Thread[] }[] {
      const unfiled = this.unfiledThreads;
      const now = new Date();
      const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
      const yesterday = new Date(today);
      yesterday.setDate(yesterday.getDate() - 1);
      const weekAgo = new Date(today);
      weekAgo.setDate(weekAgo.getDate() - 7);

      const pinnedGroup: { label: string; threads: Thread[] } = { label: 'Pinned', threads: [] };
      const groups: { label: string; threads: Thread[] }[] = [
        { label: 'Today', threads: [] },
        { label: 'Yesterday', threads: [] },
        { label: 'Previous 7 Days', threads: [] },
        { label: 'Older', threads: [] }
      ];

      const sorted = [...unfiled].sort(
        (a, b) => b.updatedAt.getTime() - a.updatedAt.getTime()
      );

      for (const thread of sorted) {
        if (thread.pinned) {
          pinnedGroup.threads.push(thread);
          continue;
        }

        const threadDate = new Date(
          thread.updatedAt.getFullYear(),
          thread.updatedAt.getMonth(),
          thread.updatedAt.getDate()
        );

        if (threadDate >= today) {
          groups[0].threads.push(thread);
        } else if (threadDate >= yesterday) {
          groups[1].threads.push(thread);
        } else if (threadDate >= weekAgo) {
          groups[2].threads.push(thread);
        } else {
          groups[3].threads.push(thread);
        }
      }

      const result: { label: string; threads: Thread[] }[] = [];
      if (pinnedGroup.threads.length > 0) result.push(pinnedGroup);
      for (const g of groups) {
        if (g.threads.length > 0) result.push(g);
      }
      return result;
    },

    /**
     * Go to the new-chat page. Nothing is created: the thread starts with its
     * first message (`createThread`) or its first setting (which the next
     * sync brings in). The id is a fresh one, since what was set up on the
     * last one may not have come back from the backend yet.
     */
    startNewThread() {
      draftId = generateId();
      currentThreadId = null;
      saveCurrentThreadId(null);
    },

    /**
     * Start the new-chat page's thread, right before its first message. Only
     * this app's list changes: the backend creates and claims the thread when
     * the message arrives.
     */
    createThread(): Thread {
      const thread = draftThread();
      draftId = generateId();
      unlisted.set(thread.id, Infinity);

      threads = [thread, ...threads];
      currentThreadId = thread.id;
      saveCurrentThreadId(currentThreadId);
      saveThreads(threads);
      return thread;
    },

    /**
     * The backend has answered for a thread, so it holds it: every list asked
     * for from here on shows it, or it is gone.
     */
    threadAnswered(id: string) {
      if (unlisted.has(id)) unlisted.set(id, listsAsked);
    },

    selectThread(id: string) {
      if (threads.some((t) => t.id === id)) {
        currentThreadId = id;
        saveCurrentThreadId(currentThreadId);
      }
    },

    updateThread(id: string, updates: Partial<Omit<Thread, 'id' | 'createdAt'>>) {
      threads = threads.map((t) =>
        t.id === id
          ? { ...t, ...updates, updatedAt: new Date() }
          : t
      );
      saveThreads(threads);
    },

    deleteThread(id: string) {
      threads = threads.filter((t) => t.id !== id);
      if (currentThreadId === id) {
        currentThreadId = threads.length > 0 ? threads[0].id : null;
        saveCurrentThreadId(currentThreadId);
      }
      // Remove from any folder
      const folderWithThread = folders.find(f => f.threadIds.includes(id));
      if (folderWithThread) {
        folders = folders.map(f =>
          f.id === folderWithThread.id
            ? { ...f, threadIds: f.threadIds.filter(tid => tid !== id) }
            : f
        );
        saveFolders(folders);
      }
      saveThreads(threads);

      // Write-through: delete metadata, checkpoints, and config on backend
      api.deleteThread(id).catch((err) => {
        console.warn('[Threads] Failed to delete thread on backend:', err);
      });
    },

    setThreadFromApi(id: string, title: string) {
      const existing = threads.find((t) => t.id === id);
      if (!existing) {
        const thread: Thread = {
          id,
          title,
          createdAt: new Date(),
          updatedAt: new Date(),
          messageCount: 0,
          platform: platformFromThreadId(id),
        };
        threads = [thread, ...threads];
        saveThreads(threads);
      }
      currentThreadId = id;
      saveCurrentThreadId(currentThreadId);
    },

    /**
     * Ensure a thread exists in the sidebar without switching to it.
     * Creates the thread if missing; updates its title if different.
     */
    ensureThread(id: string, title: string) {
      const existing = threads.find((t) => t.id === id);
      if (!existing) {
        const thread: Thread = {
          id,
          title,
          createdAt: new Date(),
          updatedAt: new Date(),
          messageCount: 0,
          platform: platformFromThreadId(id),
        };
        threads = [thread, ...threads];
        saveThreads(threads);
      } else if (existing.title !== title) {
        threads = threads.map((t) =>
          t.id === id ? { ...t, title, updatedAt: new Date() } : t
        );
        saveThreads(threads);
      }
    },

    /**
     * Auto-generate a title from the first user message if the thread
     * still has a default title ("New Thread" for new threads, or
     * "New Chat" for threads created before the §9 terminology canon
     * sweep).
     */
    autoTitleFromMessage(id: string, message: string) {
      const thread = threads.find((t) => t.id === id);
      if (thread && (thread.title === 'New Thread' || thread.title === 'New Chat')) {
        const newTitle = generateTitleFromMessage(message);
        threads = threads.map((t) =>
          t.id === id ? { ...t, title: newTitle, updatedAt: new Date() } : t
        );
        saveThreads(threads);
      }
    },

    /**
     * Update a thread's title from backend data (e.g. auto-title in SSE done event).
     * Local-only — no write-through since the title originates from the server.
     */
    applyBackendTitle(id: string, title: string) {
      if (!title) return;
      threads = threads.map((t) =>
        t.id === id ? { ...t, title, updatedAt: new Date() } : t
      );
      saveThreads(threads);
    },

    /**
     * Manually rename a thread (user-initiated).
     * Optimistically updates localStorage, then writes through to backend.
     */
    renameThread(id: string, newTitle: string) {
      const trimmed = newTitle.trim();
      if (!trimmed) return;

      threads = threads.map((t) =>
        t.id === id ? { ...t, title: trimmed, updatedAt: new Date() } : t
      );
      saveThreads(threads);

      // Write-through to backend
      api.updateThreadMetadata(id, { title: trimmed }).catch((err) => {
        console.warn('[Threads] Failed to sync rename to backend:', err);
      });
    },

    clearCurrent() {
      currentThreadId = null;
      saveCurrentThreadId(null);
    },

    /**
     * The thread this scope last had open, as persisted (null when none, or
     * when it was a platform-native thread, which is never persisted). A
     * connection switch reopens it after the resync when the backend still
     * has it.
     */
    savedCurrentThreadId(): string | null {
      if (typeof localStorage === 'undefined') return null;
      try {
        return localStorage.getItem(CURRENT_THREAD_KEY());
      } catch {
        return null;
      }
    },

    /**
     * In-memory reset for a connection switch (`backendSwitch.svelte.ts`,
     * mirroring desktop): the switched-to backend's thread list comes from
     * the resync that follows, and no thread is open until the switch
     * reopens `savedCurrentThreadId()`. Nothing is persisted; the folders,
     * sort mode and open thread saved for the new scope stay, and the
     * previous scope's are left intact.
     */
    reset() {
      syncGeneration += 1;
      threads = [];
      currentThreadId = null;
      draftId = generateId();
      unlisted.clear();
      threadTaskCounts = {};
      activeThreadTasks = new Set();
      folders = loadFolders();
      sortMode = loadSortMode();
      syncInProgress = false;
      syncAgain = false;
      initialSyncDone = false;
      lastSyncError = null;
    },

    /**
     * Sync the local thread list with the backend (server-side metadata).
     *
     * Backend is authoritative for titles and pins. On first sync (migration),
     * local data is pushed to the backend so existing titles/pins are preserved.
     * Subsequent syncs merge backend data into localStorage. A sync that a
     * scope reload or reset() overtook lands nothing.
     */
    async syncFromBackend() {
      if (syncInProgress) {
        syncAgain = true;
        return;
      }
      const generation = syncGeneration;
      syncInProgress = true;
      lastSyncError = null;
      try {
        const list = ++listsAsked;
        const response = await api.listThreadsWithMetadata();
        if (generation !== syncGeneration) return;
        // Backend is authoritative for the thread list, titles, and pins.
        this._applyBackendThreads(response.threads, list);
      } catch (e) {
        if (generation !== syncGeneration) return;
        lastSyncError = e instanceof Error ? e.message : String(e);
        console.warn('[Threads] Backend sync failed:', e);
      } finally {
        if (generation === syncGeneration) {
          syncInProgress = false;
          initialSyncDone = true;
          if (syncAgain) {
            syncAgain = false;
            void this.syncFromBackend();
          }
        }
      }
    },

    /**
     * Apply backend thread data to the local store.
     * Backend is authoritative — local data is replaced. `list` is which
     * request it answers (see `unlisted`).
     */
    _applyBackendThreads(backendThreads: Array<{
      thread_id: string;
      title: string;
      pinned: boolean;
      platform: string;
      callable?: boolean;
      platform_meta: Record<string, string> | null;
      created_at: string | null;
      updated_at: string | null;
      title_source: string;
      recovered?: boolean;
      recovery_sources?: string[];
      shared?: boolean;
    }>, list: number) {
      // Build a map of local threads for preserving UI-only state
      const localMap = new Map(threads.map((t) => [t.id, t]));

      const merged: Thread[] = backendThreads.map((bt) => {
        const local = localMap.get(bt.thread_id);
        return {
          id: bt.thread_id,
          title: bt.title || local?.title || 'New Thread',
          pinned: bt.pinned ?? local?.pinned ?? false,
          platform: (bt.platform as ThreadPlatform) || platformFromThreadId(bt.thread_id),
          callable: bt.callable ?? local?.callable ?? bt.platform === 'callable',
          platformMeta: bt.platform_meta ? {
            guildName: bt.platform_meta.guild_name,
            channelName: bt.platform_meta.channel_name,
            guildId: bt.platform_meta.guild_id,
            channelId: bt.platform_meta.channel_id,
          } : local?.platformMeta,
          createdAt: bt.created_at ? new Date(bt.created_at) : local?.createdAt ?? new Date(),
          updatedAt: bt.updated_at ? new Date(bt.updated_at) : local?.updatedAt ?? new Date(),
          messageCount: local?.messageCount ?? 0,
          hasCustomConfig: local?.hasCustomConfig,
          recovered: bt.recovered ?? local?.recovered ?? false,
          recoverySources: bt.recovery_sources ?? local?.recoverySources ?? [],
          shared: bt.shared ?? local?.shared ?? false,
        };
      });

      const listed = new Set(merged.map((t) => t.id));
      for (const id of listed) unlisted.delete(id);
      const tooEarly = (id: string) => list <= (unlisted.get(id) ?? 0);
      threads = [...threads.filter((t) => tooEarly(t.id)), ...merged];
      if (currentThreadId && !threads.some((t) => t.id === currentThreadId)) {
        currentThreadId = null;
        saveCurrentThreadId(null);
      }
      if (listed.has(draftId)) {
        // A setting saved, or a command run, on the new-chat page made its
        // thread real. It is what the page has open, unless the user left.
        if (currentThreadId === null) {
          currentThreadId = draftId;
          saveCurrentThreadId(currentThreadId);
        }
        draftId = generateId();
      }
      saveThreads(threads);
      console.log('[Threads] Synced from backend:', backendThreads.length, 'threads');
    },

    // Thread task badge support
    setThreadTaskCounts(counts: Record<string, number>) {
      threadTaskCounts = counts;
    },

    getThreadTaskCount(threadId: string): number {
      return threadTaskCounts[threadId] ?? 0;
    },

    setThreadActive(threadId: string, active: boolean) {
      const next = new Set(activeThreadTasks);
      if (active) {
        next.add(threadId);
      } else {
        next.delete(threadId);
      }
      activeThreadTasks = next;
    },

    isThreadActive(threadId: string): boolean {
      return activeThreadTasks.has(threadId);
    },

    // Sort methods
    setSortMode(mode: SortMode) {
      sortMode = mode;
      saveSortMode(mode);
    },

    // Folder methods
    createFolder(name: string): ThreadFolder {
      const folder: ThreadFolder = {
        id: generateId(),
        name,
        createdAt: new Date(),
        order: folders.length,
        threadIds: [],
        collapsed: false,
      };
      folders = [...folders, folder];
      saveFolders(folders);
      return folder;
    },

    renameFolder(id: string, name: string) {
      folders = folders.map(f =>
        f.id === id ? { ...f, name } : f
      );
      saveFolders(folders);
    },

    deleteFolder(id: string) {
      folders = folders.filter(f => f.id !== id);
      saveFolders(folders);
    },

    toggleFolderCollapse(id: string) {
      folders = folders.map(f =>
        f.id === id ? { ...f, collapsed: !f.collapsed } : f
      );
      saveFolders(folders);
    },

    addThreadsToFolder(folderId: string, threadIds: string[]) {
      const idsSet = new Set(threadIds);
      // Remove from any existing folders first (single-folder constraint)
      folders = folders.map(f => ({
        ...f,
        threadIds: f.id === folderId
          ? [...f.threadIds.filter(tid => !idsSet.has(tid)), ...threadIds]
          : f.threadIds.filter(tid => !idsSet.has(tid)),
      }));
      saveFolders(folders);
    },

    removeThreadsFromFolder(threadIds: string[]) {
      const idsSet = new Set(threadIds);
      folders = folders.map(f => ({
        ...f,
        threadIds: f.threadIds.filter(tid => !idsSet.has(tid)),
      }));
      saveFolders(folders);
    },

    // Pin methods
    togglePinThread(id: string) {
      const thread = threads.find(t => t.id === id);
      const newPinned = !(thread?.pinned);
      threads = threads.map(t =>
        t.id === id ? { ...t, pinned: newPinned } : t
      );
      saveThreads(threads);

      // Write-through to backend
      api.updateThreadMetadata(id, { pinned: newPinned }).catch((err) => {
        console.warn('[Threads] Failed to sync pin to backend:', err);
      });
    },

    togglePinFolder(id: string) {
      folders = folders.map(f =>
        f.id === id ? { ...f, pinned: !f.pinned } : f
      );
      saveFolders(folders);
    },

    isThreadPinned(id: string): boolean {
      return threads.find(t => t.id === id)?.pinned ?? false;
    },

    isFolderPinned(id: string): boolean {
      return folders.find(f => f.id === id)?.pinned ?? false;
    },
  };
}

export const threadsStore = createThreadsStore();
