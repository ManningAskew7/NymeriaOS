<script lang="ts">
  import type { Snippet } from 'svelte';

  /**
   * A callout that leads a page: the route in use on the Providers page, or
   * a guided path above the raw fields it would otherwise take hand-typing to
   * fill (the thread CLIProxy route walkthrough). Title and description on the
   * left, one action on the right.
   */
  interface Props {
    title: string;
    description: string;
    /** The action, usually one secondary Button. */
    children: Snippet;
  }

  let { title, description, children }: Props = $props();
</script>

<div class="settings-callout">
  <div class="callout-text">
    <span class="callout-title">{title}</span>
    <span class="callout-desc">{description}</span>
  </div>
  {@render children()}
</div>

<style>
  .settings-callout {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--spacing-md);
    margin-bottom: var(--spacing-lg);
    padding: var(--spacing-md);
    background: var(--bg-elevated-2);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-md);
  }

  .callout-text {
    display: flex;
    flex-direction: column;
    gap: var(--spacing-xs);
    min-width: 0;
  }

  .callout-title {
    font-size: var(--font-size-sm);
    font-weight: 500;
    color: var(--text-primary);
  }

  .callout-desc {
    max-width: 60ch;
    font-size: var(--font-size-xs);
    color: var(--text-muted);
    line-height: 1.45;
  }
</style>
