import { describe, expect, it } from 'vitest';

import { formatNumberField } from './numberField';

describe('formatNumberField', () => {
  it('formats a number with its unit', () => {
    expect(formatNumberField(200000, 'tokens')).toBe(`${(200000).toLocaleString()} tokens`);
    expect(formatNumberField(0)).toBe('0');
  });

  it('renders an emptied number field instead of throwing', () => {
    // bind:value on a cleared <input type="number"> yields null.
    expect(formatNumberField(null, 'tokens')).toBe('not set');
    expect(formatNumberField(undefined, 'tokens')).toBe('not set');
    expect(formatNumberField(Number.NaN, 'tokens', 'enter a value')).toBe('enter a value');
  });
});
