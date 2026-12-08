import { describe, expect, it } from 'vitest';
import type { ContextStats, ContextUsageUpdate } from '$lib/types';
import {
  contextStatsFromWire,
  contextUsageFromWire,
  describeContextUsage,
  formatTokenCount,
  mergeContextUsage
} from './contextUsage';

// The chat view's context bar: the wire mapping shared by `done`, the REST
// context endpoint and the live `context_usage` event, the live merge, and
// the two labelled percentages (window share vs progress to compaction).
// Skipped edges, by design: a negative token count or limit (the backend
// never sends one; both clamp to the zero-limit path) and non-object wire
// payloads (the callers check the shape before mapping).

const stats = (totalTokens: number, contextLimit: number, compactTriggerTokens: number | null) =>
  ({ totalTokens, contextLimit, compactTriggerTokens });

describe('describeContextUsage', () => {
  it('shows used over trigger, progress to compaction, and the window share when a trigger applies', () => {
    const view = describeContextUsage(stats(181_234, 1_000_000, 400_000));
    expect(view.tokensText).toBe('181.2k / 400k');
    expect(view.barBasis).toBe('compaction');
    expect(view.barPercent).toBeCloseTo(45.31, 2);
    expect(view.barLabel).toBe('Progress toward auto-compaction');
    expect(view.compaction).toEqual({
      percent: expect.closeTo(45.31, 2),
      text: '45% to compaction',
      tooltip: 'Auto-compaction runs at 400k tokens'
    });
    expect(view.window).toEqual({
      percent: expect.closeTo(18.12, 2),
      text: '18% of 1M',
      tooltip: "Share of the model's 1M-token context window"
    });
    expect(view.level).toBe('ok');
  });

  it('uses phone-length labels in compact mode without changing the figures', () => {
    const view = describeContextUsage(stats(181_234, 1_000_000, 400_000), { compact: true });
    expect(view.tokensText).toBe('181.2k/400k');
    expect(view.compaction?.text).toBe('45% to compact');
    expect(view.window?.text).toBe('18% of 1M');
    expect(view.barPercent).toBeCloseTo(45.31, 2);
  });

  it('falls back to one window percentage, bar on the window, when auto-compaction is off', () => {
    const view = describeContextUsage(stats(181_234, 1_000_000, null));
    expect(view.compaction).toBeNull();
    expect(view.tokensText).toBe('181.2k tokens');
    expect(view.barBasis).toBe('window');
    expect(view.barPercent).toBeCloseTo(18.12, 2);
    expect(view.barLabel).toBe('Share of the 1M-token context window');
    expect(view.window?.text).toBe('18% of 1M');
  });

  it.each([
    ['at', 200_000],
    ['above', 250_000]
  ])('treats a trigger %s the window limit as no trigger', (_where, trigger) => {
    const view = describeContextUsage(stats(50_000, 200_000, trigger));
    expect(view.compaction).toBeNull();
    expect(view.barBasis).toBe('window');
    expect(view.barPercent).toBe(25);
    expect(view.tokensText).toBe('50k tokens');
    expect(view.window?.text).toBe('25% of 200k');
  });

  it('treats a zero trigger as no trigger', () => {
    const view = describeContextUsage(stats(50_000, 200_000, 0));
    expect(view.compaction).toBeNull();
    expect(view.barBasis).toBe('window');
  });

  it('shows only the token count, with no bar or percentage, when the window size is unknown', () => {
    const view = describeContextUsage(stats(181_234, 0, 400_000));
    expect(view.tokensText).toBe('181.2k tokens');
    expect(view.barBasis).toBe('none');
    expect(view.compaction).toBeNull();
    expect(view.window).toBeNull();
    expect(view.level).toBe('ok');
  });

  it('clamps both figures and the bar at 100% when usage runs past the trigger and the window', () => {
    const view = describeContextUsage(stats(250_000, 200_000, 160_000));
    expect(view.barPercent).toBe(100);
    expect(view.compaction).toMatchObject({ percent: 100, text: '100% to compaction' });
    expect(view.window).toMatchObject({ percent: 100, text: '100% of 200k' });
    expect(view.level).toBe('error');
  });

  it('colours by the window share, never by progress to compaction', () => {
    // 94% of the way to compaction but only 15% of a 1M window: routine.
    expect(describeContextUsage(stats(150_000, 1_000_000, 160_000)).level).toBe('ok');
    // A trigger near the window: the window share itself is the risk.
    expect(describeContextUsage(stats(170_000, 200_000, 180_000)).level).toBe('error');
    expect(describeContextUsage(stats(100_000, 200_000, 180_000)).level).toBe('warning');
    expect(describeContextUsage(stats(99_999, 200_000, 180_000)).level).toBe('ok');
  });

  it('floors percentages so 100% means reached, and marks a small non-empty context as <1%', () => {
    expect(describeContextUsage(stats(399_999, 1_000_000, 400_000)).compaction?.text).toBe('99% to compaction');
    expect(describeContextUsage(stats(400_000, 1_000_000, 400_000)).compaction?.text).toBe('100% to compaction');
    expect(describeContextUsage(stats(3_000, 1_000_000, null)).window?.text).toBe('<1% of 1M');
  });
});

describe('formatTokenCount', () => {
  it.each([
    [950, '950'],
    [1_234, '1.2k'],
    [50_000, '50k'],
    [181_234, '181.2k'],
    [400_000, '400k'],
    [999_949, '999.9k'],
    [999_950, '1M'],
    [1_000_000, '1M'],
    [1_500_000, '1.5M']
  ])('%d reads %s', (tokens, label) => {
    expect(formatTokenCount(tokens)).toBe(label);
  });
});

const WIRE = {
  thread_id: 'thread-1',
  model: 'claude-opus-5-5',
  total_tokens: 181_234,
  input_tokens: 9_000,
  output_tokens: 1_200,
  context_limit: 1_000_000,
  usage_percentage: 18.1,
  compact_trigger_tokens: 400_000,
  compaction_count: 2,
  last_compaction: '2026-12-01T10:00:00',
  context_management: 'auto_compact',
  processing: false
};

describe('contextStatsFromWire', () => {
  it('maps every field, the compaction trigger included', () => {
    expect(contextStatsFromWire(WIRE)).toEqual({
      threadId: 'thread-1',
      model: 'claude-opus-5-5',
      totalTokens: 181_234,
      inputTokens: 9_000,
      outputTokens: 1_200,
      contextLimit: 1_000_000,
      usagePercentage: 18.1,
      compactTriggerTokens: 400_000,
      compactionCount: 2,
      lastCompaction: '2026-12-01T10:00:00',
      contextManagement: 'auto_compact',
      processing: false
    });
  });

  it.each([
    ['null (auto-compaction off)', null],
    ['zero', 0],
    ['a non-number', '400000']
  ])('maps a %s trigger to null', (_label, trigger) => {
    expect(contextStatsFromWire({ ...WIRE, compact_trigger_tokens: trigger }).compactTriggerTokens).toBeNull();
  });

  it('maps a payload without the trigger key (an older backend) to null', () => {
    const { compact_trigger_tokens: _omitted, ...older } = WIRE;
    expect(contextStatsFromWire(older).compactTriggerTokens).toBeNull();
  });
});

describe('contextUsageFromWire', () => {
  it('maps the live event to its occupancy fields only', () => {
    expect(contextUsageFromWire({ type: 'context_usage', seq: 41, ...WIRE })).toEqual({
      threadId: 'thread-1',
      model: 'claude-opus-5-5',
      totalTokens: 181_234,
      contextLimit: 1_000_000,
      usagePercentage: 18.1,
      compactTriggerTokens: 400_000,
      contextManagement: 'auto_compact'
    });
  });
});

describe('mergeContextUsage', () => {
  const previous: ContextStats = {
    threadId: 'thread-1',
    model: 'claude-opus-5-5',
    totalTokens: 120_000,
    inputTokens: 9_000,
    outputTokens: 1_200,
    contextLimit: 1_000_000,
    usagePercentage: 12,
    compactTriggerTokens: 400_000,
    compactionCount: 3,
    lastCompaction: '2026-12-01T10:00:00',
    contextManagement: 'auto_compact',
    processing: true
  };
  const update: ContextUsageUpdate = {
    threadId: 'thread-1',
    model: 'claude-opus-5-5',
    totalTokens: 181_234,
    contextLimit: 1_000_000,
    usagePercentage: 18.1,
    compactTriggerTokens: 380_000,
    contextManagement: 'auto_compact'
  };

  it('moves occupancy and keeps the per-turn fields, compaction count and last compaction', () => {
    expect(mergeContextUsage(previous, update)).toEqual({
      ...previous,
      totalTokens: 181_234,
      usagePercentage: 18.1,
      compactTriggerTokens: 380_000
    });
  });

  it('applies a trigger turning off mid-thread', () => {
    expect(mergeContextUsage(previous, { ...update, compactTriggerTokens: null }).compactTriggerTokens).toBeNull();
  });

  it('starts a new object, per-turn fields zeroed, when there are no stats yet', () => {
    expect(mergeContextUsage(null, update)).toEqual({
      threadId: 'thread-1',
      model: 'claude-opus-5-5',
      totalTokens: 181_234,
      inputTokens: 0,
      outputTokens: 0,
      contextLimit: 1_000_000,
      usagePercentage: 18.1,
      compactTriggerTokens: 380_000,
      compactionCount: 0,
      lastCompaction: null,
      contextManagement: 'auto_compact'
    });
  });

  it("never carries another thread's compaction count into this thread's stats", () => {
    const merged = mergeContextUsage({ ...previous, threadId: 'other-thread' }, update);
    expect(merged.threadId).toBe('thread-1');
    expect(merged.compactionCount).toBe(0);
    expect(merged.lastCompaction).toBeNull();
    expect(merged.totalTokens).toBe(181_234);
  });
});
