/**
 * Context-window usage for the chat view's status bar: the one snake_case to
 * camelCase mapping for the backend's context stats object (the `done`
 * event's `context_stats`, GET /threads/{id}/context, and the live
 * `context_usage` stream event, which all share its keys), the merge that
 * applies a live mid-turn update, and the derivation of the bar's labels.
 *
 * Two different percentages exist and the bar must never blur them:
 * - share of the model's context WINDOW (`totalTokens / contextLimit`), the
 *   real overflow risk, which drives the warning and error colours;
 * - progress toward the auto-compaction TRIGGER
 *   (`totalTokens / compactTriggerTokens`), routine: reaching 100% just means
 *   the next sub-turn boundary compacts. Shown only when a trigger applies
 *   (a positive number below the window).
 *
 * Pure, so it is unit tested without a DOM. Shared byte-for-byte by desktop
 * and mobile (drift gate EXACT_MATCH).
 */

import type { ContextStats, ContextUsageUpdate } from '$lib/types';

function finiteNumber(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : 0;
}

function text(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

/** A trigger is a positive token count; anything else (null, 0, junk) means none. */
function triggerTokens(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : null;
}

/** Map a backend context stats object (snake_case wire keys) to `ContextStats`. */
export function contextStatsFromWire(raw: Record<string, unknown>): ContextStats {
  return {
    threadId: text(raw.thread_id),
    model: text(raw.model),
    totalTokens: finiteNumber(raw.total_tokens),
    inputTokens: finiteNumber(raw.input_tokens),
    outputTokens: finiteNumber(raw.output_tokens),
    contextLimit: finiteNumber(raw.context_limit),
    usagePercentage: finiteNumber(raw.usage_percentage),
    compactTriggerTokens: triggerTokens(raw.compact_trigger_tokens),
    compactionCount: finiteNumber(raw.compaction_count),
    lastCompaction: typeof raw.last_compaction === 'string' ? raw.last_compaction : null,
    contextManagement: text(raw.context_management),
    processing: typeof raw.processing === 'boolean' ? raw.processing : undefined,
  };
}

/** Map a live `context_usage` stream event's payload to its occupancy fields. */
export function contextUsageFromWire(raw: Record<string, unknown>): ContextUsageUpdate {
  return {
    threadId: text(raw.thread_id),
    model: text(raw.model),
    totalTokens: finiteNumber(raw.total_tokens),
    contextLimit: finiteNumber(raw.context_limit),
    usagePercentage: finiteNumber(raw.usage_percentage),
    compactTriggerTokens: triggerTokens(raw.compact_trigger_tokens),
    contextManagement: text(raw.context_management),
  };
}

/**
 * Apply a live usage update to the current stats. Only occupancy moves: the
 * per-turn token counts, the compaction count and the last compaction stay
 * as the previous `done` or REST snapshot left them (the turn's `done`
 * refreshes those). With no previous stats for this thread (a fresh thread's
 * first turn, or stats still held from another thread) a new object starts
 * with those fields zeroed, so the bar can appear mid-turn.
 */
export function mergeContextUsage(
  previous: ContextStats | null,
  update: ContextUsageUpdate
): ContextStats {
  const sameThread =
    previous !== null &&
    (!previous.threadId || !update.threadId || previous.threadId === update.threadId);
  const base: ContextStats = sameThread
    ? previous
    : {
        threadId: update.threadId,
        model: update.model,
        totalTokens: 0,
        inputTokens: 0,
        outputTokens: 0,
        contextLimit: 0,
        usagePercentage: 0,
        compactTriggerTokens: null,
        compactionCount: 0,
        lastCompaction: null,
        contextManagement: update.contextManagement,
      };
  return {
    ...base,
    threadId: update.threadId || base.threadId,
    model: update.model || base.model,
    totalTokens: update.totalTokens,
    contextLimit: update.contextLimit,
    usagePercentage: update.usagePercentage,
    compactTriggerTokens: update.compactTriggerTokens,
    contextManagement: update.contextManagement || base.contextManagement,
  };
}

/** Compact token count: 950, 1.2k, 181.2k, 400k, 1M, 1.5M (no trailing ".0"). */
export function formatTokenCount(tokens: number): string {
  const value = Math.max(0, finiteNumber(tokens));
  const scaled = (n: number, unit: string) => `${Number(n.toFixed(1))}${unit}`;
  if (value >= 999_950) return scaled(value / 1_000_000, 'M');
  if (value >= 1_000) return scaled(value / 1_000, 'k');
  return `${Math.round(value)}`;
}

function clampPercent(value: number): number {
  return Math.min(100, Math.max(0, value));
}

/**
 * Whole-number percent label. Floors, so "100%" only shows once the
 * threshold is actually reached, and says "<1%" rather than a misleading
 * "0%" for a small but non-empty context.
 */
function formatPercent(percent: number): string {
  if (percent > 0 && percent < 1) return '<1%';
  return `${Math.floor(percent)}%`;
}

export type ContextUsageLevel = 'ok' | 'warning' | 'error';

/** One labelled percentage on the bar. */
export interface ContextUsageFigure {
  /** 0 to 100, clamped. */
  percent: number;
  /** Visible label, e.g. "45% to compaction" or "18% of 1M". */
  text: string;
  /** Plain-language explanation for the tooltip. */
  tooltip: string;
}

export interface ContextUsageView {
  /** "181.2k / 400k" when a trigger applies (used over trigger), else "181.2k tokens". */
  tokensText: string;
  tokensTooltip: string;
  /** What the progress bar measures; 'none' when the window size is unknown (no bar). */
  barBasis: 'compaction' | 'window' | 'none';
  /** Bar fill, 0 to 100, toward the trigger or the window per `barBasis`. */
  barPercent: number;
  /** Accessible name for the bar. */
  barLabel: string;
  /** Progress toward auto-compaction; null when no trigger applies. */
  compaction: ContextUsageFigure | null;
  /** Share of the model window; null when the window size is unknown. */
  window: ContextUsageFigure | null;
  /** Colour basis: the WINDOW share (>= 80 error, >= 50 warning), never compaction progress. */
  level: ContextUsageLevel;
}

export interface ContextUsageViewOptions {
  /** Shorter labels for a phone-width bar. */
  compact?: boolean;
}

/** Derive the status bar's labels and fills from the current stats. */
export function describeContextUsage(
  stats: Pick<ContextStats, 'totalTokens' | 'contextLimit' | 'compactTriggerTokens'>,
  options: ContextUsageViewOptions = {}
): ContextUsageView {
  const used = Math.max(0, finiteNumber(stats.totalTokens));
  const limit = finiteNumber(stats.contextLimit);
  const trigger = triggerTokens(stats.compactTriggerTokens);
  const compact = options.compact === true;
  const usedLabel = formatTokenCount(used);

  if (limit <= 0) {
    return {
      tokensText: `${usedLabel} tokens`,
      tokensTooltip: 'Tokens in the context window (the model window size is unknown)',
      barBasis: 'none',
      barPercent: 0,
      barLabel: '',
      compaction: null,
      window: null,
      level: 'ok',
    };
  }

  const limitLabel = formatTokenCount(limit);
  const windowPercent = clampPercent((used / limit) * 100);
  const window: ContextUsageFigure = {
    percent: windowPercent,
    text: `${formatPercent(windowPercent)} of ${limitLabel}`,
    tooltip: `Share of the model's ${limitLabel}-token context window`,
  };
  const level: ContextUsageLevel =
    windowPercent >= 80 ? 'error' : windowPercent >= 50 ? 'warning' : 'ok';

  if (trigger !== null && trigger < limit) {
    const triggerLabel = formatTokenCount(trigger);
    const compactionPercent = clampPercent((used / trigger) * 100);
    return {
      tokensText: compact ? `${usedLabel}/${triggerLabel}` : `${usedLabel} / ${triggerLabel}`,
      tokensTooltip: `Tokens in context / the ${triggerLabel}-token auto-compaction threshold`,
      barBasis: 'compaction',
      barPercent: compactionPercent,
      barLabel: 'Progress toward auto-compaction',
      compaction: {
        percent: compactionPercent,
        text: `${formatPercent(compactionPercent)} ${compact ? 'to compact' : 'to compaction'}`,
        tooltip: `Auto-compaction runs at ${triggerLabel} tokens`,
      },
      window,
      level,
    };
  }

  return {
    tokensText: `${usedLabel} tokens`,
    tokensTooltip: 'Tokens in the context window',
    barBasis: 'window',
    barPercent: windowPercent,
    barLabel: `Share of the ${limitLabel}-token context window`,
    compaction: null,
    window,
    level,
  };
}
