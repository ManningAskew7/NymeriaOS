/**
 * Label text for a value bound to an `<input type="number">`.
 *
 * Svelte sets the bound state to `null` while the field is empty, which is
 * every time someone clears it to type a different number. A label that
 * formats the value as if it were always a number throws inside the render,
 * and the error boundary replaces the whole view.
 */
export function formatNumberField(
  value: number | null | undefined,
  unit = '',
  empty = 'not set'
): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return empty;
  const formatted = value.toLocaleString();
  return unit ? `${formatted} ${unit}` : formatted;
}
