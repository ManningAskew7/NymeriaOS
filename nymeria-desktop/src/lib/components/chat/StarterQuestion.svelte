<script lang="ts">
  import { fade } from 'svelte/transition';
  import type { ThreadStarter } from '$lib/utils/newChat';

  interface Props {
    /** Null until the page knows what to ask; its line is kept free. */
    starter: ThreadStarter | null;
    /** A message is being written: the question is a heading, not an offer. */
    disabled?: boolean;
    onPick: (starter: ThreadStarter) => void;
    /** The pointer or keyboard is on the question. */
    onHold: (held: boolean) => void;
  }

  let { starter, disabled = false, onPick, onHold }: Props = $props();

  function pick(picked: ThreadStarter) {
    // The button is about to be disabled under the pointer and focus, and a
    // disabled button reports neither leaving.
    onHold(false);
    onPick(picked);
  }

  $effect(() => () => onHold(false));
</script>

<!-- Shared byte-for-byte by desktop and mobile (drift gate EXACT_MATCH). -->
<h2 class="starter">
  {#if starter}
    {#key starter.question}
      <button
        type="button"
        {disabled}
        in:fade={{ duration: 220 }}
        onclick={() => pick(starter)}
        onpointerenter={() => onHold(true)}
        onpointerleave={() => onHold(false)}
        onfocus={() => onHold(true)}
        onblur={() => onHold(false)}
      >
        {starter.question}
      </button>
    {/key}
  {/if}
</h2>

<style>
  .starter {
    display: flex;
    align-items: flex-end;
    justify-content: center;
    /* One line of the question, held while there is none to show yet. */
    min-height: 1.3em;
    margin: 0;
    font-size: 1.5rem;
    font-weight: 600;
    line-height: 1.3;
    letter-spacing: -0.015em;
    text-align: center;
  }

  button {
    padding: 0;
    background: none;
    border: none;
    border-radius: var(--radius-sm);
    color: var(--text-primary);
    font: inherit;
    letter-spacing: inherit;
    text-align: inherit;
    text-wrap: balance;
    cursor: pointer;
    transition: color var(--transition-fast);
  }

  button:hover:not(:disabled) {
    color: var(--accent-primary);
  }

  button:active:not(:disabled) {
    color: var(--accent-hover);
  }

  button:focus-visible {
    outline: 2px solid var(--accent-primary);
    outline-offset: 4px;
  }

  button:disabled {
    cursor: default;
  }
</style>
