<script lang="ts">
  import type { Snippet } from 'svelte';
  import Icon from './Icon.svelte';

  /**
   * Labelled range slider for the settings menus. The track sits inside the
   * same filled control box as the text inputs and selects around it, with the
   * current value read out on the right, so a slider row lines up with its
   * neighbours instead of floating as a bare track.
   *
   * `nullable` adds an unset state (the backend default): the thumb parks at
   * `nullPosition`, the readout shows `nullLabel`, and a reset button clears a
   * chosen value back to unset.
   */
  interface Props {
    id: string;
    label: string;
    value: number | null;
    min: number;
    max: number;
    step?: number;
    /** Readout text for a set value. Defaults to the raw number. */
    format?: (value: number) => string;
    nullable?: boolean;
    nullPosition?: number;
    nullLabel?: string;
    disabled?: boolean;
    hint?: string;
    help?: Snippet;
  }

  let {
    id,
    label,
    value = $bindable(),
    min,
    max,
    step = 1,
    format,
    nullable = false,
    nullPosition,
    nullLabel = 'Default',
    disabled = false,
    hint,
    help,
  }: Props = $props();

  const unset = $derived(value == null);
  const position = $derived(value ?? nullPosition ?? min);
  // Filled share of the track, for the WebKit gradient (Firefox fills natively).
  const fill = $derived(
    unset || max <= min ? 0 : Math.min(100, Math.max(0, ((position - min) / (max - min)) * 100))
  );
  const readout = $derived(value == null ? nullLabel : format ? format(value) : String(value));
</script>

<div class="settings-row slider-field" class:disabled>
  <label class="slider-label" for={id}>{label}</label>
  <div class="slider-box">
    <input
      {id}
      type="range"
      {min}
      {max}
      {step}
      value={position}
      {disabled}
      class:unset
      style:--fill={`${fill}%`}
      oninput={(e) => (value = parseFloat(e.currentTarget.value))}
    />
    <output class="slider-value" class:unset for={id}>{readout}</output>
    {#if nullable}
      <button
        type="button"
        class="slider-reset"
        onclick={() => (value = null)}
        disabled={disabled || unset}
        data-tooltip="Reset to default"
        aria-label={`Reset ${label} to default`}
      >
        <Icon name="rewind" size={13} />
      </button>
    {/if}
  </div>
  {#if help}
    <p class="slider-hint">{@render help()}</p>
  {:else if hint}
    <p class="slider-hint">{hint}</p>
  {/if}
</div>

<style>
  .slider-field {
    display: flex;
    flex-direction: column;
    gap: var(--spacing-xs);
    margin-bottom: var(--spacing-md);
  }
  .slider-field:last-child {
    margin-bottom: 0;
  }

  .slider-field.disabled {
    opacity: 0.5;
    pointer-events: none;
  }

  .slider-label {
    font-size: var(--font-size-sm);
    font-weight: 500;
    color: var(--text-secondary);
  }

  /* Same footprint as a text input: fill, border, radius, padding, measure. */
  .slider-box {
    display: flex;
    align-items: center;
    gap: var(--spacing-md);
    max-width: 720px;
    padding: var(--spacing-sm) var(--spacing-md);
    background: var(--bg-elevated-2);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-md);
    transition: border-color var(--transition-fast), box-shadow var(--transition-fast);
  }
  .slider-box:focus-within {
    border-color: var(--accent-primary);
    box-shadow: 0 0 0 3px var(--accent-tint-bg);
  }

  /* The app-wide `input` base style (border, padding, fill) is for text
     fields; a range input must shed all of it or it draws an empty pill. */
  input[type='range'] {
    -webkit-appearance: none;
    appearance: none;
    flex: 1;
    min-width: 0;
    height: 20px;
    margin: 0;
    padding: 0;
    border: none;
    border-radius: 0;
    background: transparent;
    box-shadow: none;
    cursor: pointer;
    accent-color: var(--accent-primary);
  }
  input[type='range']:focus {
    outline: none;
    box-shadow: none;
  }

  input[type='range']::-webkit-slider-runnable-track {
    height: 4px;
    border: none;
    border-radius: 2px;
    background: linear-gradient(
      to right,
      var(--accent-primary) var(--fill),
      var(--border-default) var(--fill)
    );
  }
  input[type='range']::-moz-range-track {
    height: 4px;
    border: none;
    border-radius: 2px;
    background: var(--border-default);
  }
  input[type='range']::-moz-range-progress {
    height: 4px;
    border-radius: 2px;
    background: var(--accent-primary);
  }
  input[type='range'].unset::-moz-range-progress {
    background: transparent;
  }

  input[type='range']::-webkit-slider-thumb {
    -webkit-appearance: none;
    appearance: none;
    width: 14px;
    height: 14px;
    /* Centre the 14px thumb on the 4px track: (14 - 4) / 2. */
    margin-top: -5px;
    border: 2px solid var(--bg-elevated-2);
    border-radius: 50%;
    background: var(--accent-primary);
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.25);
    cursor: pointer;
    transition: transform var(--transition-fast), box-shadow var(--transition-fast);
  }
  input[type='range']::-moz-range-thumb {
    width: 14px;
    height: 14px;
    border: 2px solid var(--bg-elevated-2);
    border-radius: 50%;
    background: var(--accent-primary);
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.25);
    cursor: pointer;
    transition: transform var(--transition-fast), box-shadow var(--transition-fast);
  }

  /* Unset: a muted thumb reads as "no value chosen", not as a setting. */
  input[type='range'].unset::-webkit-slider-thumb {
    background: var(--text-muted);
  }
  input[type='range'].unset::-moz-range-thumb {
    background: var(--text-muted);
  }

  input[type='range']:hover::-webkit-slider-thumb,
  input[type='range']:focus-visible::-webkit-slider-thumb {
    transform: scale(1.15);
    box-shadow: 0 0 0 4px color-mix(in srgb, var(--accent-primary) 18%, transparent);
  }
  input[type='range']:hover::-moz-range-thumb,
  input[type='range']:focus-visible::-moz-range-thumb {
    transform: scale(1.15);
    box-shadow: 0 0 0 4px color-mix(in srgb, var(--accent-primary) 18%, transparent);
  }

  .slider-value {
    flex-shrink: 0;
    min-width: 4.5ch;
    text-align: right;
    font-size: var(--font-size-sm);
    font-variant-numeric: tabular-nums;
    color: var(--text-primary);
  }
  .slider-value.unset {
    color: var(--text-muted);
  }

  .slider-reset {
    flex-shrink: 0;
    display: flex;
    align-items: center;
    justify-content: center;
    width: 24px;
    height: 24px;
    border-radius: var(--radius-sm);
    color: var(--text-muted);
    transition: background var(--transition-fast), color var(--transition-fast);
  }
  .slider-reset:hover:not(:disabled) {
    background: var(--bg-hover);
    color: var(--text-primary);
  }
  .slider-reset:disabled {
    opacity: 0.35;
  }

  .slider-hint {
    margin: 0;
    max-width: 70ch;
    font-size: var(--font-size-xs);
    color: var(--text-muted);
    line-height: 1.45;
  }
</style>
