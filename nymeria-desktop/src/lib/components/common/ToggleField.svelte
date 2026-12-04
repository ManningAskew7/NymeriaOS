<script lang="ts">
  import type { Snippet } from 'svelte';

  /**
   * On/off settings row: a checkbox and its label in the same filled control
   * box as the inputs around it, with the hint underneath on the shared left
   * edge. Shared by the global and per-thread settings menus.
   */
  interface Props {
    id: string;
    label: string;
    checked: boolean;
    disabled?: boolean;
    hint?: string;
    help?: Snippet;
  }

  let { id, label, checked = $bindable(), disabled = false, hint, help }: Props = $props();
</script>

<div class="settings-row toggle-field" class:disabled>
  <label class="toggle-box" for={id}>
    <input {id} type="checkbox" bind:checked {disabled} />
    <span class="toggle-text">{label}</span>
  </label>
  {#if help}
    <p class="toggle-hint">{@render help()}</p>
  {:else if hint}
    <p class="toggle-hint">{hint}</p>
  {/if}
</div>

<style>
  .toggle-field {
    display: flex;
    flex-direction: column;
    gap: var(--spacing-xs);
    margin-bottom: var(--spacing-md);
  }
  .toggle-field:last-child {
    margin-bottom: 0;
  }

  .toggle-field.disabled {
    opacity: 0.5;
    pointer-events: none;
  }

  .toggle-box {
    display: flex;
    align-items: center;
    gap: var(--spacing-sm);
    max-width: 720px;
    padding: var(--spacing-sm) var(--spacing-md);
    background: var(--bg-elevated-2);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-md);
    cursor: pointer;
    user-select: none;
    transition: border-color var(--transition-fast);
  }
  .toggle-box:hover {
    border-color: var(--border-default);
  }
  .toggle-box:focus-within {
    border-color: var(--accent-primary);
    box-shadow: 0 0 0 3px var(--accent-tint-bg);
  }

  /* Shed the app-wide text-input base style (padding, border, fill). */
  input[type='checkbox'] {
    flex-shrink: 0;
    width: 16px;
    height: 16px;
    margin: 0;
    padding: 0;
    border: none;
    cursor: pointer;
    accent-color: var(--accent-primary);
  }
  input[type='checkbox']:focus {
    box-shadow: none;
  }

  .toggle-text {
    font-size: var(--font-size-sm);
    font-weight: 500;
    color: var(--text-primary);
    line-height: 1.4;
  }

  .toggle-hint {
    margin: 0;
    max-width: 70ch;
    font-size: var(--font-size-xs);
    color: var(--text-muted);
    line-height: 1.45;
  }
</style>
