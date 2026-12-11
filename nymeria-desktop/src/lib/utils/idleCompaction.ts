/**
 * Idle compaction: the per-thread form <-> saved-config derivations, plus the
 * help text both settings menus share.
 *
 * Every `idle_compact_*` key in a thread's llm_config is nullable, and null
 * inherits the global setting, so each form field has an explicit inherit
 * state: 'default' for the selects, '' for the number fields. Seeding and
 * the Save payload live together here so the two directions cannot drift,
 * and the round trip is testable without mounting the panel.
 */

import type { ThreadLLMConfig } from '$lib/types';

export const IDLE_COMPACT_CACHE_AWARE_HELP =
  "Auto-detect the provider's cache lifetime and compact just before it expires. " +
  'Where the provider reports it (Anthropic-style routes), the thread is compacted shortly ' +
  'before its cache would expire, for example about 54 minutes after the last request on a ' +
  'one-hour cache. Where it cannot be determined, the idle delay above is used.';

type Override = 'default' | 'true' | 'false';

export interface ThreadIdleCompactFields {
  idleCompactEnabled: Override;
  idleCompactAfterSeconds: string;
  idleCompactMinMode: 'default' | 'tokens' | 'percentage';
  idleCompactMinTokens: string;
  idleCompactMinPct: string;
  idleCompactCacheAware: Override;
}

/** The idle-compaction slice of a thread llm_config PATCH payload. */
export type ThreadIdleCompactConfig = Required<
  Pick<
    ThreadLLMConfig,
    | 'idle_compact_enabled'
    | 'idle_compact_after_seconds'
    | 'idle_compact_min_mode'
    | 'idle_compact_min_tokens'
    | 'idle_compact_min_pct'
    | 'idle_compact_cache_aware'
  >
>;

const overrideFrom = (value: boolean | null | undefined): Override =>
  value == null ? 'default' : value ? 'true' : 'false';

const textFrom = (value: number | null | undefined): string => (value == null ? '' : String(value));

const booleanFrom = (choice: Override): boolean | null =>
  choice === 'default' ? null : choice === 'true';

// A number input binds a number (or null once cleared) rather than the
// string the field was seeded with, so the text fields arrive as either.
const integerFrom = (value: string | number | null): number | null => {
  const text = String(value ?? '').trim();
  return text === '' ? null : parseInt(text, 10);
};

export function idleCompactFieldsFrom(
  llm: ThreadLLMConfig | null | undefined
): ThreadIdleCompactFields {
  return {
    idleCompactEnabled: overrideFrom(llm?.idle_compact_enabled),
    idleCompactAfterSeconds: textFrom(llm?.idle_compact_after_seconds),
    idleCompactMinMode: llm?.idle_compact_min_mode ?? 'default',
    idleCompactMinTokens: textFrom(llm?.idle_compact_min_tokens),
    idleCompactMinPct: textFrom(llm?.idle_compact_min_pct),
    idleCompactCacheAware: overrideFrom(llm?.idle_compact_cache_aware),
  };
}

export function idleCompactConfigFrom(fields: ThreadIdleCompactFields): ThreadIdleCompactConfig {
  return {
    idle_compact_enabled: booleanFrom(fields.idleCompactEnabled),
    idle_compact_after_seconds: integerFrom(fields.idleCompactAfterSeconds),
    idle_compact_min_mode: fields.idleCompactMinMode === 'default' ? null : fields.idleCompactMinMode,
    idle_compact_min_tokens: integerFrom(fields.idleCompactMinTokens),
    idle_compact_min_pct: integerFrom(fields.idleCompactMinPct),
    idle_compact_cache_aware: booleanFrom(fields.idleCompactCacheAware),
  };
}

/** Whether the form overrides any idle-compaction setting for the thread. */
export function hasIdleCompactOverride(fields: ThreadIdleCompactFields): boolean {
  return Object.values(idleCompactConfigFrom(fields)).some((value) => value != null);
}

/**
 * Whether Save would write different idle-compaction values than `saved`
 * holds. Compared on the payload, so a number input that now holds 300
 * where the seed was '300', or a field cleared back to blank, is no change.
 */
export function idleCompactChanged(
  current: ThreadIdleCompactFields,
  saved: ThreadIdleCompactFields
): boolean {
  const now = idleCompactConfigFrom(current);
  const before = idleCompactConfigFrom(saved);
  return (Object.keys(now) as (keyof ThreadIdleCompactConfig)[]).some((key) => now[key] !== before[key]);
}
