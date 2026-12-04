import { describe, expect, it } from 'vitest';
import {
  REASONING_DEFAULT,
  REASONING_FLAG_OFF,
  REASONING_INHERIT,
  REASONING_ON,
  globalReasoningChoice,
  globalReasoningFields,
  threadReasoningChoice,
  threadReasoningFields,
  threadReasoningPayload,
} from './reasoningEffort';

// The backend rule both selects encode: "off" wins over the thinking flag, any
// level turns thinking on whatever the flag says, and the flag alone decides
// only while no effort is set.

describe('global Reasoning select', () => {
  it('shows a saved effort whatever the thinking flag says', () => {
    expect(globalReasoningChoice(true, 'low')).toBe('low');
    expect(globalReasoningChoice(false, 'high')).toBe('high');
    expect(globalReasoningChoice(true, 'off')).toBe('off');
    expect(globalReasoningChoice(false, 'off')).toBe('off');
  });

  it('tells the two effort-less states apart by the flag', () => {
    expect(globalReasoningChoice(false, null)).toBe(REASONING_DEFAULT);
    expect(globalReasoningChoice(false, undefined)).toBe(REASONING_DEFAULT);
    expect(globalReasoningChoice(true, null)).toBe(REASONING_ON);
  });

  it('saves Off as an explicit off with the flag down', () => {
    expect(globalReasoningFields('off')).toEqual({ thinking: false, effort: 'off' });
  });

  it('saves a level with the flag up, as /think does', () => {
    expect(globalReasoningFields('low')).toEqual({ thinking: true, effort: 'low' });
    expect(globalReasoningFields('max')).toEqual({ thinking: true, effort: 'max' });
  });

  it('saves Model default as no preference at all', () => {
    expect(globalReasoningFields(REASONING_DEFAULT)).toEqual({ thinking: false, effort: null });
  });

  it('round-trips every state the select can show without changing it', () => {
    const states: Array<[boolean, string | null]> = [
      [false, null],
      [true, null],
      [false, 'off'],
      [true, 'medium'],
    ];
    for (const [thinking, effort] of states) {
      expect(globalReasoningFields(globalReasoningChoice(thinking, effort))).toEqual({
        thinking,
        effort,
      });
    }
  });
});

describe('thread Reasoning select', () => {
  it('shows a thread effort override whatever the flag override says', () => {
    expect(threadReasoningChoice('default', 'high')).toBe('high');
    expect(threadReasoningChoice('false', 'high')).toBe('high');
    expect(threadReasoningChoice('true', 'off')).toBe('off');
  });

  it('reads no override at all as inherit', () => {
    expect(threadReasoningChoice('default', '')).toBe(REASONING_INHERIT);
  });

  it('keeps the flag-only overrides distinct from inherit and from Off', () => {
    expect(threadReasoningChoice('true', '')).toBe(REASONING_ON);
    expect(threadReasoningChoice('false', '')).toBe(REASONING_FLAG_OFF);
  });

  it('saves Off as an explicit off, so it beats a global effort level', () => {
    expect(threadReasoningFields('off')).toEqual({ thinking: 'false', effort: 'off' });
  });

  it('saves a level with the flag override on', () => {
    expect(threadReasoningFields('xhigh')).toEqual({ thinking: 'true', effort: 'xhigh' });
  });

  it('saves inherit as no override on either field', () => {
    expect(threadReasoningFields(REASONING_INHERIT)).toEqual({ thinking: 'default', effort: '' });
  });

  it('round-trips the flag-only overrides without changing them', () => {
    expect(threadReasoningFields(threadReasoningChoice('true', ''))).toEqual({
      thinking: 'true',
      effort: '',
    });
    expect(threadReasoningFields(threadReasoningChoice('false', ''))).toEqual({
      thinking: 'false',
      effort: '',
    });
  });
});

// The backend keeps any llm_config key a save omits, so "inherit" has to send
// an explicit null for each field it wants cleared.
describe('thread reasoning save payload', () => {
  it('clears both stored fields when the thread goes back to inherit', () => {
    const fields = threadReasoningFields(REASONING_INHERIT);
    expect(threadReasoningPayload(fields.thinking, fields.effort)).toEqual({
      extended_thinking: null,
      reasoning_effort: null,
    });
  });

  it('sends a level with the flag on, and Off as an explicit off', () => {
    const high = threadReasoningFields('high');
    expect(threadReasoningPayload(high.thinking, high.effort)).toEqual({
      extended_thinking: true,
      reasoning_effort: 'high',
    });
    const off = threadReasoningFields('off');
    expect(threadReasoningPayload(off.thinking, off.effort)).toEqual({
      extended_thinking: false,
      reasoning_effort: 'off',
    });
  });

  it('keeps a flag-only override as the flag alone', () => {
    expect(threadReasoningPayload('true', '')).toEqual({
      extended_thinking: true,
      reasoning_effort: null,
    });
    expect(threadReasoningPayload('false', '')).toEqual({
      extended_thinking: false,
      reasoning_effort: null,
    });
  });
});
