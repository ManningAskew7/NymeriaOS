/**
 * What the new-chat page says before a thread exists (`GET /overview`): the
 * question a new thread asks, and one line about the account behind it.
 *
 * Shared byte-for-byte by desktop and mobile (drift gate EXACT_MATCH).
 */
import { formatMessageTime } from './time';

/** A question in a new thread's own voice, and the words that begin an answer. */
export interface ThreadStarter {
  question: string;
  prompt: string;
}

/** The parts of `GET /overview` the page reads. A failed section arrives empty. */
export interface AccountOverview {
  threads?: { working_count?: number };
  todos?: {
    active_count?: number;
    next_scheduled_item?: { task?: string | null; scheduled_for?: string | null } | null;
  };
  starters?: ThreadStarter[];
}

/** Asked when the backend has no list of its own (one older than this page). */
export const FALLBACK_STARTERS: readonly ThreadStarter[] = [
  { question: "What's my role?", prompt: 'Your role in this thread: ' },
];

export function startersFrom(overview: AccountOverview | null): readonly ThreadStarter[] {
  const usable = (overview?.starters ?? []).filter((s) => s?.question && s?.prompt);
  return usable.length > 0 ? usable : FALLBACK_STARTERS;
}

/** The composer's placeholder while its question is on show. */
export function starterPlaceholder(starter: ThreadStarter): string {
  return `${starter.prompt.trimEnd()} …`;
}

/** "8:00 AM" today, "tomorrow 8:00 AM", "Thu 8:00 AM" this week, else the date. */
function whenText(at: Date, now: Date): string {
  const time = formatMessageTime(at);
  const midnight = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  // Rounded: a day around a clock change is 23 or 25 hours long.
  const days = Math.round((midnight(at) - midnight(now)) / 86_400_000);
  if (days <= 0) return time;
  if (days === 1) return `tomorrow ${time}`;
  const day =
    days < 7
      ? at.toLocaleDateString(undefined, { weekday: 'short' })
      : at.toLocaleDateString(undefined, { day: 'numeric', month: 'short' });
  return `${day} ${time}`;
}

/**
 * What is going on across the account, in one line: threads at work, then the
 * next scheduled task (or, with none ahead, how many are open). Empty when
 * nothing is.
 */
export function accountLine(overview: AccountOverview | null, now: Date = new Date()): string {
  const parts: string[] = [];
  const working = overview?.threads?.working_count ?? 0;
  if (working > 0) parts.push(`${working} ${working === 1 ? 'thread' : 'threads'} working`);

  const next = overview?.todos?.next_scheduled_item;
  const at = next?.scheduled_for ? new Date(next.scheduled_for) : null;
  const open = overview?.todos?.active_count ?? 0;
  if (next?.task && at && !Number.isNaN(at.getTime())) {
    parts.push(`Next task ${whenText(at, now)}: ${next.task}`);
  } else if (open > 0) {
    parts.push(`${open} open ${open === 1 ? 'task' : 'tasks'}`);
  }
  return parts.join(' · ');
}
