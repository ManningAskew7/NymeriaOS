<script lang="ts">
  import { chatStore } from '$lib/stores/chat.svelte';
  import MessageBubble from './MessageBubble.svelte';
  import ToolReloadIndicator from './ToolReloadIndicator.svelte';
  import TurnPausedCard from './TurnPausedCard.svelte';
  import FallbackPromptCard from './FallbackPromptCard.svelte';
  import Spinner from '$lib/components/common/Spinner.svelte';

  let containerRef = $state<HTMLDivElement | null>(null);
  let showCompactedEmpty = $derived((chatStore.contextStats?.compactionCount ?? 0) > 0);
  let isScrolledUp = $state(false);
  const SCROLL_BUTTON_THRESHOLD = 160;

  // §6 a11y / Crit 4 — screen-reader announcement for streaming AI output.
  // Token-by-token aria-live is a known anti-pattern (interrupts the user
  // every chunk). We instead announce STATE TRANSITIONS only — start/end of
  // a stream or compaction — and leave the settled message content as a
  // normal DOM block the SR user can navigate to and read at their own pace.
  // The assistant bubble carries aria-busy while streaming so AT silences
  // any browse-mode reads of mid-stream content.
  let streamStatusMessage = $state('');
  let wasStreaming = false;
  let wasCompacting = false;

  $effect(() => {
    const isStreaming = chatStore.isStreaming;
    const isCompacting = chatStore.isCompacting;

    if (isCompacting && !wasCompacting) {
      streamStatusMessage = 'Compacting thread context';
    } else if (!isCompacting && wasCompacting && !isStreaming) {
      streamStatusMessage = 'Thread context compacted';
    } else if (isStreaming && !wasStreaming) {
      streamStatusMessage = 'Assistant is responding';
    } else if (!isStreaming && wasStreaming) {
      streamStatusMessage = 'Response ready';
    }

    wasStreaming = isStreaming;
    wasCompacting = isCompacting;
  });

  // Auto-scroll when new messages arrive or during streaming
  $effect(() => {
    if (chatStore.messages.length > 0 || chatStore.isStreaming) {
      if (chatStore.instantScroll) {
        chatStore.setInstantScroll(false);
        scrollToBottom('instant');
      } else {
        scrollToBottom('smooth');
      }
    }
  });

  let scrollRafPending = false;

  function scrollToBottom(behavior: ScrollBehavior = 'smooth') {
    if (!containerRef) return;

    // Instant scroll always wins — bypass the rAF dedup guard so a pending
    // smooth scroll from the previous thread can't swallow it.
    if (behavior === 'instant') {
      scrollRafPending = false;
    }

    if (!scrollRafPending) {
      scrollRafPending = true;
      requestAnimationFrame(() => {
        scrollRafPending = false;
        if (containerRef) {
          containerRef.scrollTo({ top: containerRef.scrollHeight, behavior });
        }
      });
    }
  }

  function onScroll() {
    if (!containerRef) return;
    const distance = containerRef.scrollHeight - containerRef.scrollTop - containerRef.clientHeight;
    isScrolledUp = distance > SCROLL_BUTTON_THRESHOLD;
  }
</script>

<div class="chat-wrap">
<!--
  Crit 4 — polite status region for assistant stream lifecycle.
  Visually hidden; AT-only. aria-atomic ensures the whole message is read
  rather than diffed token-by-token.
-->
<div class="sr-only" role="status" aria-live="polite" aria-atomic="true">
  {streamStatusMessage}
</div>

<div class="chat-container" bind:this={containerRef} onscroll={onScroll}>
  {#if chatStore.isLoadingHistory}
    <div class="loading-state">
      <Spinner size="lg" />
      <p>Loading thread…</p>
    </div>
  {:else if chatStore.messages.length === 0}
    <div class="empty-state">
      <div class="empty-icon">
        <svg
          width="64"
          height="64"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="1.5"
        >
          <path
            d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"
          />
        </svg>
      </div>
      <h2>{showCompactedEmpty ? 'Context compacted' : 'Start a thread'}</h2>
      <p>
        {showCompactedEmpty
          ? 'Older messages were summarized. Send a message to continue.'
          : 'Send a message to start a thread with Nymeria'}
      </p>
    </div>
  {:else}
    <div class="messages">
      {#each chatStore.messages as message (message.id)}
        {#if message.hidden}
          <!-- Invisible anchor stub (hidden autonomous wakeup, backlog #90):
               kept in the list so viewer attach can trim at it, never
               rendered. -->
        {:else if message.turnPausedInfo}
          <!-- The pause-card message is a pure carrier (empty content,
               complete); rendering the bubble too would show an empty
               assistant box under every card. -->
          <TurnPausedCard info={message.turnPausedInfo} />
        {:else}
          {#if message.toolReloadInfo}
            <ToolReloadIndicator info={message.toolReloadInfo} />
          {/if}
          {#if message.fallbackPromptInfo}
            <!-- Fallback consent card: renders above its carrier bubble so a
                 post-swap continuation streams right under the card. -->
            <FallbackPromptCard info={message.fallbackPromptInfo} />
          {/if}
          <MessageBubble {message} />
        {/if}
      {/each}
    </div>
  {/if}
</div>

<button
  type="button"
  class="jump-to-bottom"
  class:visible={isScrolledUp}
  onclick={() => scrollToBottom('smooth')}
  aria-label="Jump to latest message"
  tabindex={isScrolledUp ? 0 : -1}
>
  <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="m6 9 6 6 6-6" />
  </svg>
</button>
</div>

<style>
  .chat-wrap {
    position: relative;
    height: 100%;
    min-height: 0;
  }

  /* WCAG-recommended visually-hidden pattern. Kept in the accessibility
     tree (not display:none) so screen readers can pick it up. */
  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    padding: 0;
    margin: -1px;
    overflow: hidden;
    clip: rect(0, 0, 0, 0);
    white-space: nowrap;
    border: 0;
  }

  .chat-container {
    height: 100%;
    overflow-y: auto;
    padding: var(--spacing-lg);
    /* scroll-behavior handled programmatically via scrollToBottom() */
  }

  .jump-to-bottom {
    position: absolute;
    right: 18px;
    bottom: 14px;
    width: 32px;
    height: 32px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    padding: 0;
    background: var(--bg-elevated-2);
    border-radius: 50%;
    color: var(--text-secondary);
    cursor: pointer;
    /* §7 — floating button: shadow alone defines elevation; border
       would be redundant chrome on a small floating action button. */
    box-shadow: var(--shadow-md);
    opacity: 0;
    transform: translateY(8px);
    pointer-events: none;
    transition: opacity var(--transition-normal), transform var(--transition-normal), color var(--transition-fast), background var(--transition-fast), border-color var(--transition-fast);
    z-index: 5;
  }
  .jump-to-bottom.visible {
    opacity: 1;
    transform: translateY(0);
    pointer-events: auto;
  }
  .jump-to-bottom:hover {
    color: var(--accent-primary);
    border-color: color-mix(in srgb, var(--accent-primary) 45%, transparent);
    background: var(--bg-elevated);
  }

  .empty-state,
  .loading-state {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    height: 100%;
    text-align: center;
    color: var(--text-secondary);
    gap: var(--spacing-md);
  }

  .empty-state {
    animation: emptyStateIn 600ms ease-out;
  }

  .loading-state p {
    margin: 0;
    font-size: var(--font-size-sm);
    color: var(--text-muted);
  }

  .empty-icon {
    color: var(--accent-primary);
    opacity: 0.4;
    margin-bottom: var(--spacing-lg);
    filter: drop-shadow(0 0 12px var(--accent-tint-bg));
  }

  .empty-state h2 {
    margin: 0 0 var(--spacing-sm) 0;
    font-size: var(--font-size-xl);
    font-weight: 600;
    color: var(--text-primary);
    letter-spacing: -0.01em;
  }

  .empty-state p {
    margin: 0;
    font-size: var(--font-size-sm);
    color: var(--text-muted);
  }

  /* Intentional variant of the global fadeIn: adds an 8px rise. */
  @keyframes emptyStateIn {
    from { opacity: 0; transform: translateY(8px); }
    to { opacity: 1; transform: translateY(0); }
  }

  .messages {
    display: flex;
    flex-direction: column;
    min-height: 100%;
  }

  /* Centered chat layout (Settings > Appearance): one reading column,
     centered in the pane. --chat-column comes from MainPanel, which sizes
     the composer from the same value. A pane narrower than the column just
     fills, with the container's own gutters. */
  :global(html[data-chat-bubbles="off"]) .messages {
    width: 100%;
    max-width: var(--chat-column, 46rem);
    margin-inline: auto;
  }
  /* The cards that sit between messages (a paused turn, a model-switch
     prompt, a tool reload) size themselves for the bubble layout; in the
     column they line up with everything else. */
  :global(html[data-chat-bubbles="off"]) .messages > :global(.paused-message),
  :global(html[data-chat-bubbles="off"]) .messages > :global(.fallback-card),
  :global(html[data-chat-bubbles="off"]) .messages > :global(.reload-message) {
    width: 100%;
  }
  /* The jump button rides in the margin beside the column, not at the far
     edge of a wide pane; a pane with no margin keeps today's spot. */
  :global(html[data-chat-bubbles="off"]) .jump-to-bottom {
    right: max(18px, calc((100% - var(--chat-column, 46rem)) / 2 - 48px));
  }
  /* Reserve the scrollbar's width on both sides, so the column centers on
     the pane (as the composer does) and not on the pane minus a scrollbar.
     The side padding then makes up the difference to the composer's own
     16px gutter (the app's scrollbar is a constant 8px, app.css), so in a
     pane too narrow for the full column the text and the message box still
     share their edges. */
  :global(html[data-chat-bubbles="off"]) .chat-container {
    scrollbar-gutter: stable both-edges;
    padding-inline: calc(var(--spacing-md) - 8px);
  }
</style>
