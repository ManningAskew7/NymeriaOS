/**
 * The new-chat page's own state: what `GET /overview` said, and which
 * question is on show. The chat panel calls `keepNewChatPage` once during
 * component initialization; it owns the load and the cycling.
 *
 * Shared byte-for-byte by desktop and mobile (drift gate EXACT_MATCH).
 */
import { untrack } from 'svelte';
import { api } from '$lib/services/api.svelte';
import { accountLine, startersFrom, type AccountOverview, type ThreadStarter } from '$lib/utils/newChat';
import { prefersReducedMotion } from '$lib/utils/transitions';
import { configStore, registerIdentityReloadHook } from './config.svelte';

/** Long enough to read the question and the opening it puts in the composer. */
export const STARTER_ROTATE_MS = 7000;

let overview = $state<AccountOverview | null>(null);
// The first answer (or failure) is in. Until then the page names no question,
// so the one it opens with is not swapped for another as the list arrives.
let settled = $state(false);
// A different question from one app start to the next, then in order.
let index = $state(Math.floor(Math.random() * 1000));
// A request sent to the previous backend must not land after a switch.
let generation = 0;

registerIdentityReloadHook(() => {
  generation += 1;
  overview = null;
  settled = false;
});

async function load(): Promise<void> {
  const asked = generation;
  let answer: AccountOverview | null = null;
  try {
    answer = await api.getAccountOverview();
  } catch {
    // The page works without it: a built-in question, and no account line.
  }
  if (asked !== generation) return;
  // A failed refresh keeps what the page already shows.
  if (answer) overview = answer;
  settled = true;
}

export interface NewChatInputs {
  /** The page is on screen. */
  shown: boolean;
  /** The user has started a message: the question it may answer stays put. */
  composing: boolean;
}

export interface NewChatPage {
  readonly starter: ThreadStarter | null;
  readonly accountLine: string;
  /** Hold the question still while the pointer or keyboard is on it. */
  held: boolean;
}

export function keepNewChatPage(inputs: () => NewChatInputs): NewChatPage {
  let held = $state(false);
  // On its own: the page asks when it opens, not when the user starts typing.
  const shown = $derived(inputs().shown);

  // Asked again each time the page opens, since its line is about right now.
  $effect(() => {
    if (!shown || !configStore.isConfigured || !configStore.identity) return;
    untrack(() => void load());
  });

  $effect(() => {
    if (!shown || inputs().composing || held || !settled) return;
    if (startersFrom(overview).length < 2 || prefersReducedMotion()) return;
    const timer = setInterval(() => {
      // A window in the background would run through the list unseen.
      if (typeof document !== 'undefined' && document.visibilityState !== 'visible') return;
      index = untrack(() => index) + 1;
    }, STARTER_ROTATE_MS);
    return () => clearInterval(timer);
  });

  return {
    get starter() {
      const starters = startersFrom(overview);
      return settled ? starters[index % starters.length] : null;
    },
    get accountLine() {
      return accountLine(overview);
    },
    get held() {
      return held;
    },
    set held(value: boolean) {
      held = value;
    },
  };
}
