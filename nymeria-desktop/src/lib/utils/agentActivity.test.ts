import { describe, expect, it } from 'vitest';
import type { Message } from '$lib/types';
import { visibleActivityPhase } from './agentActivity';

function streaming(extra: Partial<Message> = {}): Message {
  return {
    id: 'a1',
    role: 'assistant',
    content: '',
    timestamp: new Date('2026-12-24T00:00:00Z'),
    status: 'streaming',
    ...extra,
  };
}

const quiet = { quiet: true, compacting: false };
const busy = { quiet: false, compacting: false };

describe('visibleActivityPhase', () => {
  it('holds Thinking through a silence', () => {
    expect(visibleActivityPhase(streaming({ activityPhase: 'thinking' }), quiet)).toBe('thinking');
  });

  it('keeps a quiet reasoning call on Processing until it says it is thinking', () => {
    const message = streaming({ activityPhase: 'processing', reasoningCall: true });
    expect(visibleActivityPhase(message, quiet)).toBe('processing');
  });

  it('guesses Formulating only for a quiet call that does not reason', () => {
    const message = streaming({ activityPhase: 'processing', reasoningCall: false });
    expect(visibleActivityPhase(message, busy)).toBe('processing');
    expect(visibleActivityPhase(message, quiet)).toBe('formulating');
    // A backend that does not say (no llm_call_started) keeps the guess.
    expect(visibleActivityPhase(streaming({ activityPhase: 'processing' }), quiet)).toBe(
      'formulating'
    );
  });

  it('names a compaction over everything else', () => {
    const message = streaming({ activityPhase: 'thinking' });
    expect(visibleActivityPhase(message, { quiet: true, compacting: true })).toBe('compacting');
  });
});
