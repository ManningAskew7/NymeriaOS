/**
 * Reasoning helpers shared by the global and per-thread LLM settings and the
 * chat view: the effort ladder, the one Reasoning select, and the thinking
 * display (summarized reasoning or progress updates, at the end of the file).
 *
 * Effort: mirrors the backend ladder in nymeria/config/model_capabilities.py
 * (EFFORT_LEVELS). Unsupported levels are adjusted server-side onto the
 * model's supported ladder (over-asks drop to its ceiling), never rejected;
 * the UI warns so the clamp is not a surprise.
 *
 * Shared byte-identical by both apps (drift gate EXACT_MATCH); tested on
 * desktop (reasoningEffort.test.ts).
 */

import type { AvailableModel, MessageStep } from '$lib/types';

export const REASONING_EFFORT_LEVELS: readonly string[] = [
  'off',
  'low',
  'medium',
  'high',
  'xhigh',
  'max',
];

const REASONING_EFFORT_LABELS: Record<string, string> = {
  off: 'Off',
  low: 'Low',
  medium: 'Medium',
  high: 'High',
  xhigh: 'Extra high',
  max: 'Max',
};

/** Human label for an effort level ("xhigh" renders as "Extra high"). */
export function reasoningEffortLabel(effort: string): string {
  return REASONING_EFFORT_LABELS[effort] ?? effort;
}

/**
 * True when the selected effort exceeds the model's highest supported level,
 * meaning the backend will reduce it. False when the selection is unset or
 * "off", when the model ceiling is missing, or when either value is unknown.
 */
export function effortExceedsModelMax(
  selected: string | null | undefined,
  maxEffort: string | null | undefined
): boolean {
  if (!selected || selected === 'off' || !maxEffort) return false;
  const selectedIdx = REASONING_EFFORT_LEVELS.indexOf(selected);
  const maxIdx = REASONING_EFFORT_LEVELS.indexOf(maxEffort);
  if (selectedIdx < 0 || maxIdx < 0) return false;
  return selectedIdx > maxIdx;
}

/**
 * Per-model supported set for filtering effort selects. Returns null when the
 * model's capability data is missing or malformed (fail open: every level
 * stays selectable and the over-ask warning covers the gap).
 */
export function supportedEffortSet(
  supported: readonly string[] | null | undefined
): Set<string> | null {
  if (!supported || supported.length === 0) return null;
  const known = supported.filter((level) =>
    REASONING_EFFORT_LEVELS.includes(level)
  );
  if (known.length === 0) return null;
  return new Set(known);
}

/**
 * True when a level should be disabled in the select: the model publishes a
 * supported ladder and this level is not on it. The currently saved value
 * stays enabled even when unsupported so users can see and change it.
 */
export function effortOptionDisabled(
  level: string,
  supported: Set<string> | null,
  currentValue: string | null | undefined
): boolean {
  if (!supported) return false;
  if (level === currentValue) return false;
  return !supported.has(level);
}

/**
 * One Reasoning select instead of a thinking toggle plus an effort select.
 *
 * The backend keeps two fields (a thinking flag and an effort), but the flag
 * only matters while no effort is set: "off" wins over it, and any level turns
 * thinking on whatever the flag says. The select therefore shows one choice
 * and writes both fields the way the `/think` command does. The states only
 * the flag can express stay selectable while they are the saved value, so
 * opening and saving a settings page never rewrites them.
 */
export const REASONING_DEFAULT = 'default';
export const REASONING_ON = 'on';
export const REASONING_INHERIT = 'inherit';
export const REASONING_FLAG_OFF = 'flag-off';

/** Global Settings: the select value for a saved thinking flag and effort. */
export function globalReasoningChoice(
  thinking: boolean,
  effort: string | null | undefined
): string {
  if (effort) return effort;
  return thinking ? REASONING_ON : REASONING_DEFAULT;
}

/** Global Settings: the two fields a select value saves. */
export function globalReasoningFields(choice: string): {
  thinking: boolean;
  effort: string | null;
} {
  if (choice === REASONING_DEFAULT) return { thinking: false, effort: null };
  if (choice === REASONING_ON) return { thinking: true, effort: null };
  return { thinking: choice !== 'off', effort: choice };
}

export type ThreadThinking = 'default' | 'true' | 'false';

/** Thread Settings: the select value for a thread's flag and effort override. */
export function threadReasoningChoice(thinking: ThreadThinking, effort: string): string {
  if (effort) return effort;
  if (thinking === 'true') return REASONING_ON;
  if (thinking === 'false') return REASONING_FLAG_OFF;
  return REASONING_INHERIT;
}

/** Thread Settings: the two override fields a select value saves. */
export function threadReasoningFields(choice: string): {
  thinking: ThreadThinking;
  effort: string;
} {
  if (choice === REASONING_INHERIT) return { thinking: 'default', effort: '' };
  if (choice === REASONING_ON) return { thinking: 'true', effort: '' };
  if (choice === REASONING_FLAG_OFF) return { thinking: 'false', effort: '' };
  return { thinking: choice === 'off' ? 'false' : 'true', effort: choice };
}

/**
 * Thread Settings: the `llm_config` keys the two override fields save as.
 * Inherit sends an explicit null for BOTH, because the backend keeps every key
 * a request omits: leaving the flag out would strand a stored `true` and keep
 * thinking on after the user chose to inherit.
 */
export function threadReasoningPayload(
  thinking: ThreadThinking,
  effort: string
): { extended_thinking: boolean | null; reasoning_effort: string | null } {
  return {
    extended_thinking: thinking === 'default' ? null : thinking === 'true',
    reasoning_effort: effort || null,
  };
}

/*
 * Thinking display: how Claude's thinking is requested and shown.
 *
 * Under "summarized" (the default) a status note the model writes between
 * tool calls can come back from the API as a summarized thinking block,
 * folded in with the reasoning. Under "updates" reasoning arrives empty and
 * every thinking block with text IS such a note. The backend marks those
 * (`update: true` on the stream's `thinking` event and on the history step),
 * and the clients show them inline as visible text, labelled as a summary:
 * the API wrote the summary, not the model.
 *
 * Settings: global `llm_thinking_display`, per thread
 * `llm_config.thinking_display` (null inherits the global value). The select
 * sits beside the Reasoning select and is offered only where the model and
 * route support "updates".
 */

export type ThinkingDisplayMode = 'summarized' | 'updates';

export const THINKING_DISPLAY_SUMMARIZED: ThinkingDisplayMode = 'summarized';
export const THINKING_DISPLAY_UPDATES: ThinkingDisplayMode = 'updates';
/** Thread select value for "inherit the global setting" (saved as null). */
export const THINKING_DISPLAY_INHERIT = '';

export const THINKING_DISPLAY_OPTIONS: readonly { value: ThinkingDisplayMode; label: string }[] = [
  { value: THINKING_DISPLAY_SUMMARIZED, label: 'Summarized reasoning' },
  { value: THINKING_DISPLAY_UPDATES, label: 'Progress updates' },
];

/** The one line of help under the select: what each mode trades. */
export const THINKING_DISPLAY_HELP =
  "Summarized reasoning shows the model's reasoning but may fold its status notes into it. " +
  'Progress updates hides the reasoning and shows those notes instead, marked as summaries.';

/** The label on an update in the transcript and in a markdown copy. */
export const THINKING_UPDATE_LABEL = 'Update (summary)';

function isThinkingDisplayMode(value: unknown): value is ThinkingDisplayMode {
  return value === THINKING_DISPLAY_SUMMARIZED || value === THINKING_DISPLAY_UPDATES;
}

/** Global Settings: the select value for a saved `llm_thinking_display` (unknown reads as the default). */
export function globalThinkingDisplayChoice(value: unknown): ThinkingDisplayMode {
  return isThinkingDisplayMode(value) ? value : THINKING_DISPLAY_SUMMARIZED;
}

/** Thread Settings: the select value for a thread's saved override ('' inherits). */
export function threadThinkingDisplayChoice(value: unknown): ThinkingDisplayMode | '' {
  return isThinkingDisplayMode(value) ? value : THINKING_DISPLAY_INHERIT;
}

/**
 * Global Settings: the `llm_thinking_display` value a save sends. Undefined
 * (which JSON drops) when the loaded GET /settings did not carry the field:
 * a backend from before thinking display rejects a PATCH key it does not
 * know with a 400, failing the whole save.
 */
export function globalThinkingDisplayPayload(
  loaded: { llm_thinking_display?: unknown } | null | undefined,
  choice: ThinkingDisplayMode
): ThinkingDisplayMode | undefined {
  return loaded?.llm_thinking_display === undefined ? undefined : choice;
}

/**
 * Thread Settings: the `llm_config.thinking_display` value a select value
 * saves. Inherit is an explicit null, for the same reason as the Reasoning
 * payload above: the backend keeps every key a request omits.
 */
export function threadThinkingDisplayPayload(choice: string): ThinkingDisplayMode | null {
  return isThinkingDisplayMode(choice) ? choice : null;
}

/**
 * Whether to offer the select for `modelId`: only when the provider's own
 * model listing (GET /models/available, which the picker loads for exactly
 * that provider) says the model supports updates. Read from that list, not
 * from the merged models store: the store folds listings from several
 * providers together by model id, so an answer computed for one route could
 * stand in for another. A model the list does not carry (a custom id, or the
 * list still loading) hides the select.
 */
export function modelSupportsThinkingUpdates(
  models: readonly AvailableModel[] | null | undefined,
  modelId: string | null | undefined
): boolean {
  if (!models || !modelId) return false;
  const key = modelId.toLowerCase();
  return models.some(
    (model) => model.id.toLowerCase() === key && model.supports_thinking_updates === true
  );
}

/** True for a thinking step the backend marked as a progress update. */
export function isThinkingUpdate(step: MessageStep | null | undefined): boolean {
  return step?.type === 'thinking' && step.update === true;
}

/**
 * How the transcript draws a step (MessageBubble branches on this):
 * - 'update': a progress update, visible text labelled as a summary, never
 *   inside the collapsed reasoning block.
 * - 'reasoning': the collapsed reasoning block.
 * - 'notice' and 'response': their text.
 * - 'none': a text step with no text, drawn as nothing.
 * Any other step (a tool call, a provider status line) answers its own type.
 */
export type TranscriptStepView =
  | 'update'
  | 'reasoning'
  | 'notice'
  | 'response'
  | 'none'
  | Exclude<MessageStep['type'], 'thinking' | 'notice' | 'response'>;

export function transcriptStepView(step: MessageStep): TranscriptStepView {
  if (step.type === 'thinking') {
    if (!step.content) return 'none';
    return isThinkingUpdate(step) ? 'update' : 'reasoning';
  }
  if (step.type === 'notice' || step.type === 'response') {
    return step.content ? step.type : 'none';
  }
  return step.type;
}

/**
 * Append one streamed `thinking` delta to a message's ordered steps.
 *
 * Consecutive deltas of the same kind accumulate into one step. A change of
 * kind (an update after reasoning, or reasoning after an update) starts a new
 * step, so an update never merges into the collapsed reasoning block, and any
 * other step in between (a tool call, response text, a notice) ends the
 * previous one. History carries one step per thinking block with the same
 * `update` flag, so a reload renders the structure the stream built.
 */
export function appendThinkingDelta(
  steps: readonly MessageStep[],
  content: string,
  update: boolean
): MessageStep[] {
  const last = steps[steps.length - 1];
  if (last && last.type === 'thinking' && isThinkingUpdate(last) === update) {
    return [...steps.slice(0, -1), { ...last, content: (last.content || '') + content }];
  }
  const step: MessageStep = update
    ? { type: 'thinking', content, update: true }
    : { type: 'thinking', content };
  return [...steps, step];
}

/** The reasoning text of a message's steps, updates left out (the legacy `intermediateContent`). */
export function reasoningText(steps: readonly MessageStep[]): string {
  return steps
    .filter((step) => step.type === 'thinking' && !isThinkingUpdate(step))
    .map((step) => step.content || '')
    .join('');
}
