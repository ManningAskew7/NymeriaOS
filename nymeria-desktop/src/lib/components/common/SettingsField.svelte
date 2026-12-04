<script lang="ts">
  import type { Snippet } from 'svelte';

  /**
   * One labelled settings row: label, control, hint. Shared by the global
   * Settings panel and the per-thread settings tabs so a field looks the same
   * in both. The control is passed as children (a native input, select or
   * textarea, or a richer picker) and takes this row's filled control style.
   */
  interface Props {
    label: string;
    /** `for` target of the label; omit for a control that labels itself. */
    for?: string;
    /** Plain-text hint under the control. Use the `help` snippet for markup. */
    hint?: string;
    /** Cap the control at a short width (numeric fields with small values). */
    narrow?: boolean;
    children: Snippet;
    help?: Snippet;
  }

  let { label, for: htmlFor, hint, narrow = false, children, help }: Props = $props();
</script>

<div class="settings-row sf" class:narrow>
  {#if htmlFor}
    <label class="sf-label" for={htmlFor}>{label}</label>
  {:else}
    <span class="sf-label">{label}</span>
  {/if}
  <div class="sf-control">
    {@render children()}
  </div>
  {#if help}
    <p class="sf-hint">{@render help()}</p>
  {:else if hint}
    <p class="sf-hint">{hint}</p>
  {/if}
</div>

<style>
  .sf {
    display: flex;
    flex-direction: column;
    gap: var(--spacing-xs);
    margin-bottom: var(--spacing-md);
  }
  .sf:last-child {
    margin-bottom: 0;
  }

  .sf-label {
    font-size: var(--font-size-sm);
    font-weight: 500;
    /* Labels recede behind the value (which is --text-primary). */
    color: var(--text-secondary);
  }

  /* Readable measure: the content column can reach ~1000px, far past a
     comfortable form width. */
  .sf-control {
    display: flex;
    flex-direction: column;
    gap: var(--spacing-xs);
    max-width: 720px;
  }
  .sf.narrow .sf-control {
    max-width: 280px;
  }

  /* Direct children only, so a rich picker's own inner inputs keep their
     style; a nested control opts in with the `sf-input` class. */
  .sf-control > :global(input:not([type='checkbox']):not([type='range'])),
  .sf-control > :global(select),
  .sf-control > :global(textarea),
  .sf-control :global(.sf-input) {
    width: 100%;
    padding: var(--spacing-sm) var(--spacing-md);
    background: var(--bg-elevated-2);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-md);
    color: var(--text-primary);
    font-family: inherit;
    font-size: var(--font-size-sm);
    line-height: 1.4;
    transition: border-color var(--transition-fast), box-shadow var(--transition-fast);
  }

  .sf-control > :global(select) {
    cursor: pointer;
  }

  .sf-control > :global(textarea) {
    resize: vertical;
  }

  .sf-control > :global(input:not([type='checkbox']):not([type='range']):focus),
  .sf-control > :global(select:focus),
  .sf-control > :global(textarea:focus),
  .sf-control :global(.sf-input:focus) {
    outline: none;
    border-color: var(--accent-primary);
    box-shadow: 0 0 0 3px var(--accent-tint-bg);
  }

  .sf-control > :global(input::placeholder),
  .sf-control > :global(textarea::placeholder),
  .sf-control :global(.sf-input::placeholder) {
    color: var(--text-muted);
  }

  .sf-control > :global(input:disabled),
  .sf-control > :global(select:disabled) {
    opacity: 0.6;
    cursor: not-allowed;
  }

  .sf-hint {
    margin: 0;
    max-width: 70ch;
    font-size: var(--font-size-xs);
    color: var(--text-muted);
    line-height: 1.45;
  }

  .sf-hint :global(a) {
    color: var(--accent-primary);
    text-decoration: none;
  }
  .sf-hint :global(a:hover) {
    text-decoration: underline;
  }
</style>
