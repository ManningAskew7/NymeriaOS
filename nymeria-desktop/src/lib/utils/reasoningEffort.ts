/**
 * Reasoning-effort ladder shared by the global and per-thread LLM settings.
 *
 * Mirrors the backend ladder in nymeria/config/model_capabilities.py
 * (EFFORT_LEVELS). Unsupported levels are adjusted server-side onto the
 * model's supported ladder (over-asks drop to its ceiling), never rejected;
 * the UI warns so the clamp is not a surprise.
 */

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
