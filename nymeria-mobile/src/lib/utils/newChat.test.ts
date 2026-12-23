import { describe, expect, it } from 'vitest';
import { FALLBACK_STARTERS, accountLine, starterPlaceholder, startersFrom } from './newChat';

// Built from local parts, so the expectations hold in any time zone.
const now = new Date(2026, 11, 23, 9, 0);
const at = (day: number, hour: number, month = 11) =>
  new Date(2026, month, day, hour, 5).toISOString();
const task = (scheduled_for: string) => ({
  todos: { active_count: 4, next_scheduled_item: { task: 'Morning brief', scheduled_for } },
});

describe('the questions a new thread asks', () => {
  it('uses the backend list, dropping entries that could not be shown', () => {
    const usable = { question: 'What should I remember?', prompt: 'Remember this: ' };
    expect(
      startersFrom({ starters: [{ question: '', prompt: 'x' }, usable, { question: 'x', prompt: '' }] })
    ).toEqual([usable]);
  });

  it('still asks one with an older backend, or before it has answered', () => {
    expect(startersFrom(null)).toBe(FALLBACK_STARTERS);
    expect(startersFrom({})).toBe(FALLBACK_STARTERS);
    expect(startersFrom({ starters: [] })).toBe(FALLBACK_STARTERS);
    expect(FALLBACK_STARTERS[0].question).toBe("What's my role?");
  });

  it('shows the opening as an unfinished sentence', () => {
    expect(starterPlaceholder({ question: 'q', prompt: 'Let me know when ' })).toBe('Let me know when …');
  });
});

describe('the line about the account', () => {
  it('names the working threads and the next task', () => {
    expect(accountLine({ threads: { working_count: 2 }, ...task(at(23, 20)) }, now)).toBe(
      '2 threads working · Next task 8:05 PM: Morning brief'
    );
    expect(accountLine({ threads: { working_count: 1 } }, now)).toBe('1 thread working');
  });

  it.each([
    [at(24, 8), 'tomorrow 8:05 AM'],
    [at(26, 8), `${new Date(2026, 11, 26).toLocaleDateString(undefined, { weekday: 'short' })} 8:05 AM`],
    [
      at(30, 8),
      `${new Date(2026, 11, 30).toLocaleDateString(undefined, { day: 'numeric', month: 'short' })} 8:05 AM`,
    ],
  ])('says which day a later task is on (%s)', (scheduled, expected) => {
    expect(accountLine(task(scheduled), now)).toBe(`Next task ${expected}: Morning brief`);
  });

  it('counts the open tasks when none is scheduled', () => {
    expect(accountLine({ todos: { active_count: 1, next_scheduled_item: null } }, now)).toBe('1 open task');
    expect(accountLine({ todos: { active_count: 3 } }, now)).toBe('3 open tasks');
    expect(accountLine(task('not a date'), now)).toBe('4 open tasks');
  });

  it('says nothing when nothing is going on, or nothing is known', () => {
    expect(accountLine(null, now)).toBe('');
    expect(accountLine({ threads: { working_count: 0 }, todos: { active_count: 0 } }, now)).toBe('');
  });
});
