import { describe, expect, it } from 'vitest';
import { PROMPT_FOLD_CHARS, PROMPT_FOLD_LINES, shouldFoldPrompt } from './chatLayout';

describe('shouldFoldPrompt', () => {
  it('leaves a short prompt open', () => {
    expect(shouldFoldPrompt('book a table for two on friday at 7pm')).toBe(false);
    expect(shouldFoldPrompt('')).toBe(false);
    expect(shouldFoldPrompt(null)).toBe(false);
    expect(shouldFoldPrompt(undefined)).toBe(false);
  });

  it('folds on length alone, starting one character past the limit', () => {
    expect(shouldFoldPrompt('x'.repeat(PROMPT_FOLD_CHARS))).toBe(false);
    expect(shouldFoldPrompt('x'.repeat(PROMPT_FOLD_CHARS + 1))).toBe(true);
  });

  it('folds on line count alone, starting one line past the limit', () => {
    const lines = (count: number) => Array.from({ length: count }, (_, i) => `line ${i}`).join('\n');
    expect(shouldFoldPrompt(lines(PROMPT_FOLD_LINES))).toBe(false);
    expect(shouldFoldPrompt(lines(PROMPT_FOLD_LINES + 1))).toBe(true);
  });

  it('counts blank lines: a pasted block of mostly empty lines still folds', () => {
    expect(shouldFoldPrompt('a' + '\n'.repeat(PROMPT_FOLD_LINES))).toBe(true);
    expect(shouldFoldPrompt('a' + '\n'.repeat(PROMPT_FOLD_LINES - 1))).toBe(false);
  });
});
