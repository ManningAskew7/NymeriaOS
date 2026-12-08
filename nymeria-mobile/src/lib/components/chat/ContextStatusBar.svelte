<script lang="ts">
  import { chatStore } from '$lib/stores/chat.svelte';
  import { describeContextUsage, type ContextUsageLevel } from '$lib/utils/contextUsage';

  // Colour basis is the WINDOW share (the real overflow risk). Progress toward
  // the compaction trigger is routine, so its bar fill stays on the accent
  // and never turns warning or error just because compaction is near.
  const LEVEL_COLOR: Record<ContextUsageLevel, string> = {
    ok: 'var(--success)',
    warning: 'var(--warning)',
    error: 'var(--error)',
  };

  // Phone-length labels ("181.2k/400k", "45% to compact"); the figures and
  // the rules behind them are the desktop bar's (shared util).
  const stats = $derived(chatStore.contextStats);
  const view = $derived(
    stats && stats.totalTokens > 0 ? describeContextUsage(stats, { compact: true }) : null
  );
  const windowColor = $derived(view ? LEVEL_COLOR[view.level] : 'transparent');
  const barColor = $derived(view?.barBasis === 'compaction' ? 'var(--accent-primary)' : windowColor);
</script>

{#snippet progressBar(percent: number, label: string)}
  <div
    class="progress-bar"
    role="progressbar"
    aria-label={label}
    aria-valuemin={0}
    aria-valuemax={100}
    aria-valuenow={Math.round(percent)}
  >
    <div class="progress-fill" style:width="{percent}%" style:background={barColor}></div>
  </div>
{/snippet}

{#if view && stats}
  <div class="context-status-bar">
    {#if chatStore.activeModel}
      <span class="model-name">{chatStore.activeModel}</span>
      <span class="separator">|</span>
    {/if}

    <span class="token-count" title={view.tokensTooltip}>{view.tokensText}</span>

    <!-- With a compaction trigger: "45% to compact [bar] | 18% of 1M", the
         bar and its figure measuring progress to the trigger, the window
         share separate and secondary. Without one: the window share and its
         bar, as before. Each figure names its basis. -->
    {#if view.compaction && view.window}
      <span class="separator">|</span>
      <span class="usage" title={view.compaction.tooltip}>{view.compaction.text}</span>
      {@render progressBar(view.barPercent, view.barLabel)}
      <span class="separator">|</span>
      <span class="usage usage-secondary" style:color={windowColor} title={view.window.tooltip}>
        {view.window.text}
      </span>
    {:else if view.window}
      <span class="separator">|</span>
      <span class="usage" style:color={windowColor} title={view.window.tooltip}>
        {view.window.text}
      </span>
      {@render progressBar(view.barPercent, view.barLabel)}
    {/if}

    {#if stats.compactionCount > 0}
      <span class="separator">|</span>
      <span class="compaction-count" title="Times compacted">{stats.compactionCount}x compacted</span>
    {/if}
  </div>
{/if}

<style>
  .context-status-bar {
    display: flex;
    align-items: center;
    gap: var(--spacing-xs);
    padding: 4px var(--spacing-md);
    font-size: 0.7rem;
    color: var(--text-muted);
    border-top: 1px solid var(--border-subtle);
    background: var(--bg-elevated);
    user-select: none;
    flex-shrink: 0;
    /* One row, never a horizontal scroll: on a narrow phone the model name
       gives way first (it ellipsizes), the compaction count last. */
    white-space: nowrap;
    overflow: hidden;
  }

  .context-status-bar > * {
    flex-shrink: 0;
  }

  .model-name {
    font-family: var(--font-mono);
    font-size: 0.65rem;
    max-width: 200px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .context-status-bar > .model-name {
    flex-shrink: 1000;
    min-width: 0;
  }

  .separator {
    opacity: 0.3;
  }

  .token-count {
    font-family: var(--font-mono);
    font-size: 0.65rem;
  }

  /* The figure the progress bar draws: medium weight. */
  .usage {
    font-family: var(--font-mono);
    font-size: 0.65rem;
    font-weight: 500;
  }

  /* The window share beside a compaction figure: same colour coding, but
     regular weight so the bar's own figure leads. */
  .usage-secondary {
    font-weight: 400;
  }

  .progress-bar {
    width: 40px;
    height: 3px;
    background: var(--border-subtle);
    border-radius: 2px;
    overflow: hidden;
  }

  .progress-fill {
    height: 100%;
    border-radius: 2px;
    transition: width var(--transition-slow), background var(--transition-slow);
  }

  .compaction-count {
    font-size: 0.6rem;
  }

  .context-status-bar > .compaction-count {
    flex-shrink: 1;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
  }
</style>
