import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from 'vitest';
import { flushSync } from 'svelte';

// The new-chat page's effects over a real `$effect.root`; the api client is
// the network boundary, and the config store is reduced to what the page
// reads (who is signed in, and the hook a connection switch fires).

const reg = vi.hoisted(() => ({
  hooks: [] as Array<() => void>,
  identity: { id: 'alice' } as { id: string } | null,
  reducedMotion: false,
}));

vi.mock('./config.svelte', () => ({
  registerIdentityReloadHook: (hook: () => void) => {
    reg.hooks.push(hook);
    return () => undefined;
  },
  configStore: {
    isConfigured: true,
    get identity() {
      return reg.identity;
    },
  },
}));
vi.mock('$lib/services/api.svelte', () => ({ api: { getAccountOverview: vi.fn() } }));
vi.mock('$lib/utils/transitions', () => ({ prefersReducedMotion: () => reg.reducedMotion }));

import { api } from '$lib/services/api.svelte';
import { STARTER_ROTATE_MS, keepNewChatPage, type NewChatPage } from './newChat.svelte';

const getOverview = api.getAccountOverview as Mock;
const STARTERS = ['one', 'two', 'three'].map((name) => ({ question: `${name}?`, prompt: `${name} ` }));

let inputs = $state({ shown: true, composing: false });
let page: NewChatPage;
let stop: () => void;

async function settle() {
  flushSync();
  for (let i = 0; i < 5; i += 1) await Promise.resolve();
  flushSync();
}

/** Mount the page's state as the chat panel does, and let its load land. */
async function open() {
  stop = $effect.root(() => {
    page = keepNewChatPage(() => ({ shown: inputs.shown, composing: inputs.composing }));
  });
  await settle();
}

function wait(ms: number) {
  vi.advanceTimersByTime(ms);
  flushSync();
}

/** The question at every step of a wait: a whole lap would end where it began. */
function shownOver(steps: number): string[] {
  return Array.from({ length: steps }, () => {
    wait(STARTER_ROTATE_MS);
    return page.starter!.question;
  });
}

function switchBackend() {
  for (const hook of reg.hooks) hook();
}

beforeEach(() => {
  vi.useFakeTimers();
  switchBackend();
  inputs = { shown: true, composing: false };
  reg.identity = { id: 'alice' };
  reg.reducedMotion = false;
  getOverview.mockReset();
  getOverview.mockResolvedValue({ threads: { working_count: 2 }, starters: STARTERS });
});

afterEach(() => {
  stop();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe('the question on the new-chat page', () => {
  it('moves through the whole list, in order, and round again', async () => {
    await open();
    const order = STARTERS.map((s) => s.question);
    const first = order.indexOf(page.starter!.question);

    expect(shownOver(3)).toEqual([1, 2, 3].map((step) => order[(first + step) % 3]));
  });

  it.each<[string, () => void, () => void]>([
    ['a message is being written', () => (inputs.composing = true), () => (inputs.composing = false)],
    ['the pointer or focus is on it', () => (page.held = true), () => (page.held = false)],
    ['the page is not on screen', () => (inputs.shown = false), () => (inputs.shown = true)],
  ])('stands still while %s, then goes on', async (_name, hold, release) => {
    await open();
    const question = page.starter!.question;

    hold();
    flushSync();
    expect(shownOver(2)).toEqual([question, question]);

    release();
    flushSync();
    wait(STARTER_ROTATE_MS);
    expect(page.starter!.question).not.toBe(question);
  });

  it('stands still in a hidden window', async () => {
    const doc = { visibilityState: 'hidden' };
    vi.stubGlobal('document', doc);
    await open();
    const question = page.starter!.question;

    expect(shownOver(2)).toEqual([question, question]);

    doc.visibilityState = 'visible';
    wait(STARTER_ROTATE_MS);
    expect(page.starter!.question).not.toBe(question);
  });

  it('never moves for someone who asked for reduced motion', async () => {
    reg.reducedMotion = true;
    await open();
    const question = page.starter!.question;
    expect(shownOver(2)).toEqual([question, question]);
  });
});

describe('what the backend said', () => {
  it('names no question until the first answer, so the opening one is not swapped', async () => {
    let answer: (value: unknown) => void = () => undefined;
    getOverview.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    await open();
    expect(page.starter).toBeNull();
    expect(page.accountLine).toBe('');

    answer({ threads: { working_count: 2 }, starters: STARTERS });
    await settle();
    expect(STARTERS).toContainEqual(page.starter);
    expect(page.accountLine).toBe('2 threads working');
  });

  it.each([
    ['has no such endpoint', () => getOverview.mockResolvedValue(null)],
    ['does not answer', () => getOverview.mockRejectedValue(new Error('offline'))],
  ])('still asks a question when the backend %s', async (_name, serve) => {
    serve();
    await open();
    expect(page.starter?.question).toBe("What's my role?");
    expect(page.accountLine).toBe('');
  });

  it('asks again when the page is opened again, and keeps its line if that fails', async () => {
    await open();
    expect(getOverview).toHaveBeenCalledTimes(1);

    inputs.shown = false;
    await settle();
    getOverview.mockResolvedValue({ threads: { working_count: 5 }, starters: STARTERS });
    inputs.shown = true;
    await settle();
    expect(page.accountLine).toBe('5 threads working');

    inputs.shown = false;
    await settle();
    getOverview.mockRejectedValue(new Error('offline'));
    inputs.shown = true;
    await settle();
    expect(getOverview).toHaveBeenCalledTimes(3);
    expect(page.accountLine).toBe('5 threads working');
  });

  it('does not ask again as a message is begun, or taken back', async () => {
    await open();
    for (const composing of [true, false, true]) {
      inputs.composing = composing;
      await settle();
    }
    expect(getOverview).toHaveBeenCalledTimes(1);
  });

  it('asks nothing before anyone is signed in', async () => {
    reg.identity = null;
    await open();
    expect(getOverview).not.toHaveBeenCalled();
  });

  it('drops an answer from the backend the user has switched away from', async () => {
    let answer: (value: unknown) => void = () => undefined;
    getOverview.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    await open();
    switchBackend();
    answer({ threads: { working_count: 9 }, starters: STARTERS });
    await settle();
    expect(page.starter).toBeNull();
    expect(page.accountLine).toBe('');
  });
});
