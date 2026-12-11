import { describe, expect, it } from 'vitest';

import type { ThreadLLMConfig } from '$lib/types';
import {
  hasIdleCompactOverride,
  idleCompactChanged,
  idleCompactConfigFrom,
  idleCompactFieldsFrom,
  type ThreadIdleCompactFields,
} from './idleCompaction';

const INHERIT_ALL = {
  idle_compact_enabled: null,
  idle_compact_after_seconds: null,
  idle_compact_min_mode: null,
  idle_compact_min_tokens: null,
  idle_compact_min_pct: null,
  idle_compact_cache_aware: null,
};

const FULL_OVERRIDE: ThreadLLMConfig = {
  idle_compact_enabled: true,
  idle_compact_after_seconds: 300,
  idle_compact_min_mode: 'percentage',
  idle_compact_min_tokens: 150000,
  idle_compact_min_pct: 70,
  idle_compact_cache_aware: true,
};

describe('idleCompactFieldsFrom', () => {
  it('seeds every field to inherit for a thread without idle-compaction overrides', () => {
    const inherit: ThreadIdleCompactFields = {
      idleCompactEnabled: 'default',
      idleCompactAfterSeconds: '',
      idleCompactMinMode: 'default',
      idleCompactMinTokens: '',
      idleCompactMinPct: '',
      idleCompactCacheAware: 'default',
    };
    expect(idleCompactFieldsFrom(null)).toEqual(inherit);
    expect(idleCompactFieldsFrom({ model: 'claude-opus-5', idle_compact_enabled: null })).toEqual(inherit);
  });

  it('seeds a saved override into the form', () => {
    expect(idleCompactFieldsFrom(FULL_OVERRIDE)).toEqual({
      idleCompactEnabled: 'true',
      idleCompactAfterSeconds: '300',
      idleCompactMinMode: 'percentage',
      idleCompactMinTokens: '150000',
      idleCompactMinPct: '70',
      idleCompactCacheAware: 'true',
    });
  });
});

describe('idleCompactConfigFrom', () => {
  it('round-trips a saved override unchanged', () => {
    expect(idleCompactConfigFrom(idleCompactFieldsFrom(FULL_OVERRIDE))).toEqual(FULL_OVERRIDE);
  });

  it('sends null for every inherit choice, so the thread follows the global settings', () => {
    expect(idleCompactConfigFrom(idleCompactFieldsFrom(null))).toEqual(INHERIT_ALL);
  });

  it('keeps an explicit off distinct from inherit', () => {
    const saved = { idle_compact_enabled: false, idle_compact_cache_aware: false };
    const payload = idleCompactConfigFrom(idleCompactFieldsFrom(saved));
    expect(payload.idle_compact_enabled).toBe(false);
    expect(payload.idle_compact_cache_aware).toBe(false);
  });

  it('reads number inputs whether they hold the seeded text, a typed number, or nothing', () => {
    const fields = idleCompactFieldsFrom(null);
    // Svelte binds a number input as a number, and as null once cleared.
    const bound = {
      ...fields,
      idleCompactAfterSeconds: 600 as unknown as string,
      idleCompactMinTokens: null as unknown as string,
      idleCompactMinPct: ' 90 ',
    };
    const payload = idleCompactConfigFrom(bound);
    expect(payload.idle_compact_after_seconds).toBe(600);
    expect(payload.idle_compact_min_tokens).toBeNull();
    expect(payload.idle_compact_min_pct).toBe(90);
  });
});

describe('hasIdleCompactOverride', () => {
  it('is false only while every field inherits', () => {
    const inherit = idleCompactFieldsFrom(null);
    expect(hasIdleCompactOverride(inherit)).toBe(false);
    expect(hasIdleCompactOverride({ ...inherit, idleCompactCacheAware: 'false' })).toBe(true);
    expect(hasIdleCompactOverride({ ...inherit, idleCompactMinTokens: '50000' })).toBe(true);
    expect(hasIdleCompactOverride({ ...inherit, idleCompactMinMode: 'tokens' })).toBe(true);
  });
});

describe('idleCompactChanged', () => {
  const saved = idleCompactFieldsFrom(FULL_OVERRIDE);

  it('ignores a number input that holds the saved value as a number', () => {
    expect(idleCompactChanged({ ...saved, idleCompactAfterSeconds: 300 as unknown as string }, saved)).toBe(false);
  });

  it('ignores a blank field cleared back to empty', () => {
    const inherit = idleCompactFieldsFrom(null);
    expect(idleCompactChanged({ ...inherit, idleCompactMinTokens: null as unknown as string }, inherit)).toBe(false);
  });

  it('sees a changed value, mode, or switch to inherit', () => {
    expect(idleCompactChanged({ ...saved, idleCompactAfterSeconds: '240' }, saved)).toBe(true);
    expect(idleCompactChanged({ ...saved, idleCompactMinMode: 'tokens' }, saved)).toBe(true);
    expect(idleCompactChanged({ ...saved, idleCompactEnabled: 'default' }, saved)).toBe(true);
  });
});
