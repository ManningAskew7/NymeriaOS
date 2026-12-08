import { describe, expect, it } from 'vitest';
import type { AvailableModel, MessageStep } from '$lib/types';
import {
  REASONING_DEFAULT,
  REASONING_FLAG_OFF,
  REASONING_INHERIT,
  REASONING_ON,
  appendThinkingDelta,
  globalReasoningChoice,
  globalReasoningFields,
  globalThinkingDisplayChoice,
  globalThinkingDisplayPayload,
  isThinkingUpdate,
  modelSupportsThinkingUpdates,
  reasoningText,
  threadReasoningChoice,
  threadReasoningFields,
  threadReasoningPayload,
  threadThinkingDisplayChoice,
  threadThinkingDisplayPayload,
  transcriptStepView,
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

function fold(deltas: Array<[string, boolean] | MessageStep>): MessageStep[] {
  let steps: MessageStep[] = [];
  for (const delta of deltas) {
    steps = Array.isArray(delta)
      ? appendThinkingDelta(steps, delta[0], delta[1])
      : [...steps, delta];
  }
  return steps;
}

describe('appendThinkingDelta: progress updates beside reasoning', () => {
  it('accumulates consecutive update deltas into one visible update step', () => {
    const steps = fold([['Found the ', true], ['ticket; ', true], ['checking its owner.', true]]);
    expect(steps).toEqual([
      { type: 'thinking', content: 'Found the ticket; checking its owner.', update: true },
    ]);
  });

  it('keeps reasoning and updates in separate steps, in arrival order', () => {
    const steps = fold([
      ['Plan the ', false],
      ['search.', false],
      ['Searching now.', true],
      ['Result looks right.', false],
    ]);
    expect(steps).toEqual([
      { type: 'thinking', content: 'Plan the search.' },
      { type: 'thinking', content: 'Searching now.', update: true },
      { type: 'thinking', content: 'Result looks right.' },
    ]);
    // The collapsed reasoning never carries the update's words.
    expect(reasoningText(steps)).toBe('Plan the search.Result looks right.');
  });

  it('ends an update at any other step, so the next note is its own update', () => {
    const toolCall: MessageStep = { type: 'tool_call', id: 'tc-1', name: 'lookup', arguments: {} };
    const steps = fold([['Looking it up.', true], toolCall, ['Found it.', true]]);
    expect(steps.map((step) => [step.type, step.content, isThinkingUpdate(step)])).toEqual([
      ['thinking', 'Looking it up.', true],
      ['tool_call', undefined, false],
      ['thinking', 'Found it.', true],
    ]);
  });

  it('leaves unmarked thinking exactly as before: one merged step with no flag', () => {
    const steps = fold([['think ', false], ['more', false]]);
    expect(steps).toEqual([{ type: 'thinking', content: 'think more' }]);
    expect('update' in steps[0]).toBe(false);
  });

  it('does not touch the steps it was given', () => {
    const before: MessageStep[] = [{ type: 'thinking', content: 'a' }];
    const after = appendThinkingDelta(before, 'b', false);
    expect(before).toEqual([{ type: 'thinking', content: 'a' }]);
    expect(after).toEqual([{ type: 'thinking', content: 'ab' }]);
  });
});

describe('isThinkingUpdate', () => {
  it('is true only for a thinking step flagged as an update', () => {
    expect(isThinkingUpdate({ type: 'thinking', content: 'x', update: true })).toBe(true);
    expect(isThinkingUpdate({ type: 'thinking', content: 'x' })).toBe(false);
    expect(isThinkingUpdate({ type: 'response', content: 'x', update: true })).toBe(false);
    expect(isThinkingUpdate(undefined)).toBe(false);
  });
});

describe('transcriptStepView: the branch the transcript draws for a step', () => {
  it.each<[string, string, MessageStep]>([
    ['an update', 'update', { type: 'thinking', content: 'Checking the ticket.', update: true }],
    ['reasoning', 'reasoning', { type: 'thinking', content: 'Plan the search.' }],
    ['a notice', 'notice', { type: 'notice', content: 'Updates are not supported here.' }],
    ['reply text', 'response', { type: 'response', content: 'Done.' }],
    ['a tool call', 'tool_call', { type: 'tool_call', id: 'tc-1', name: 'lookup' }],
    ['a provider status line', 'provider_status', { type: 'provider_status' }],
  ])('draws %s as %s', (_label, view, step) => {
    expect(transcriptStepView(step)).toBe(view);
  });

  it('draws nothing for a text step with no text, an empty update included', () => {
    const empty: MessageStep[] = [
      { type: 'thinking', content: '', update: true },
      { type: 'thinking' },
      { type: 'notice', content: '' },
      { type: 'response' },
    ];
    expect(empty.map(transcriptStepView)).toEqual(['none', 'none', 'none', 'none']);
  });
});

describe('modelSupportsThinkingUpdates: when the Thinking display select is offered', () => {
  const listing = (rows: Array<Partial<AvailableModel> & { id: string }>): AvailableModel[] =>
    rows.map((row) => ({ name: row.id, owned_by: '', created: null, ...row }));

  it('follows the listed flag for the selected model', () => {
    const models = listing([
      { id: 'claude-fable-5-2', supports_thinking_updates: true },
      { id: 'claude-haiku-4-5', supports_thinking_updates: false },
    ]);
    expect(modelSupportsThinkingUpdates(models, 'claude-fable-5-2')).toBe(true);
    expect(modelSupportsThinkingUpdates(models, 'Claude-Fable-5-2')).toBe(true);
    expect(modelSupportsThinkingUpdates(models, 'claude-haiku-4-5')).toBe(false);
  });

  it('hides it for a model the listing does not carry, an older backend, or no model', () => {
    const models = listing([
      { id: 'claude-fable-5-2', supports_thinking_updates: true },
      { id: 'claude-opus-5-5' },
    ]);
    expect(modelSupportsThinkingUpdates(models, 'my-custom-model')).toBe(false);
    expect(modelSupportsThinkingUpdates(models, 'claude-opus-5-5')).toBe(false);
    expect(modelSupportsThinkingUpdates(models, '')).toBe(false);
    expect(modelSupportsThinkingUpdates([], 'claude-fable-5-2')).toBe(false);
    expect(modelSupportsThinkingUpdates(undefined, 'claude-fable-5-2')).toBe(false);
  });
});

describe('Thinking display selects', () => {
  it('global select reads the saved mode and defaults to summarized', () => {
    expect(globalThinkingDisplayChoice('updates')).toBe('updates');
    expect(globalThinkingDisplayChoice('summarized')).toBe('summarized');
    expect(globalThinkingDisplayChoice(undefined)).toBe('summarized');
    expect(globalThinkingDisplayChoice('bogus')).toBe('summarized');
  });

  it.each([
    [null, '', null],
    [undefined, '', null],
    ['', '', null],
    ['bogus', '', null],
    ['summarized', 'summarized', 'summarized'],
    ['updates', 'updates', 'updates'],
  ])('thread override %s seeds the select as %j and saves back %j', (saved, choice, payload) => {
    const seeded = threadThinkingDisplayChoice(saved);
    expect(seeded).toBe(choice);
    expect(threadThinkingDisplayPayload(seeded)).toBe(payload);
  });

  it('saves inherit as an explicit null, so a stored mode is cleared', () => {
    expect(threadThinkingDisplayPayload('')).toBeNull();
  });

  it('a global save leaves the mode out when the loaded settings never reported it', () => {
    // An older backend 400s a PATCH key it does not know, failing the save.
    expect(globalThinkingDisplayPayload({}, 'updates')).toBeUndefined();
    expect(globalThinkingDisplayPayload(null, 'updates')).toBeUndefined();
    const body = { llm_model: 'm', llm_thinking_display: globalThinkingDisplayPayload({}, 'updates') };
    expect(JSON.stringify(body)).toBe('{"llm_model":"m"}');
  });

  it('a global save sends the chosen mode once the loaded settings report it', () => {
    expect(globalThinkingDisplayPayload({ llm_thinking_display: 'summarized' }, 'updates')).toBe('updates');
    expect(globalThinkingDisplayPayload({ llm_thinking_display: 'updates' }, 'summarized')).toBe('summarized');
  });
});
