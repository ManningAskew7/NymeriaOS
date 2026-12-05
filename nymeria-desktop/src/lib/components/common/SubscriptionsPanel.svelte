<script lang="ts">
  import { onMount } from 'svelte';
  import { cliproxyStore } from '$lib/stores/cliproxy.svelte';
  import type { CLIProxyApplyRouteResponse, CLIProxyProviderInfo } from '$lib/types';
  import {
    flowStartStep,
    isSubscriptionInUse,
    subscriptionAction,
    subscriptionModel,
    subscriptionState,
    type ActiveRoute,
    type FlowStep,
    type SubscriptionScope,
    type SubscriptionState,
  } from '$lib/utils/providerConnect';
  import Button from './Button.svelte';
  import Icon from './Icon.svelte';
  import Modal from './Modal.svelte';
  import SubscriptionLoginFlow from './SubscriptionLoginFlow.svelte';

  /**
   * Subscription logins held by CLIProxy: one row per subscription with its
   * state and the one action that fits it. Signing in and picking a model
   * happen in SubscriptionLoginFlow.
   *
   * Global scope (Settings, Providers) opens the flow in a modal. Thread
   * scope (the thread Model tab's walkthrough, itself a modal) swaps the list
   * for the flow in place, so nothing stacks three layers deep. Everything is
   * backend-first (the admin /cliproxy routes), so it works from any client
   * including the served web UI.
   */
  interface Props {
    scope?: SubscriptionScope;
    /** The global route in use; marks its row. Omit in thread scope. */
    activeRoute?: ActiveRoute | null;
    /**
     * The route whose model the Use step starts on, when that is not
     * `activeRoute`: thread scope passes the route the thread runs on.
     */
    modelRoute?: ActiveRoute | null;
    /** Fires after a successful apply (either scope) with the backend's response. */
    onRouteApplied?: (applied: CLIProxyApplyRouteResponse) => void;
  }

  let {
    scope = { kind: 'global' },
    activeRoute = null,
    modelRoute = null,
    onRouteApplied,
  }: Props = $props();
  const inline = $derived(scope.kind === 'thread');

  // The first status request decides between "checking" and "could not
  // load": before it settles a missing status means nothing yet.
  let checked = $state(false);
  let refreshing = $state(false);
  let flow = $state<{ provider: CLIProxyProviderInfo; startStep: FlowStep } | null>(null);
  let expanded = $state<Record<string, boolean>>({});
  let confirmRemove = $state<string | null>(null);

  // The live entry while the proxy answers, else the one the flow opened
  // on: a status refresh that fails mid-login (the poller refreshes the
  // moment a login lands) empties the live list, and the flow must not
  // vanish with it.
  const flowProvider = $derived(
    flow
      ? (cliproxyStore.providers.find((entry) => entry.id === flow?.provider.id) ?? flow.provider)
      : null
  );
  const flowTitle = $derived(flowProvider?.label ?? '');

  const STATE_LABELS: Record<SubscriptionState, string> = {
    active: 'Logged in',
    backoff: 'Backing off',
    signed_out: 'Not logged in',
    unsupported: 'Not supported by this proxy',
  };

  // Refresh deliberately does NOT force a capability re-probe: each forced
  // probe registers a dead pending OAuth session per catalog provider on the
  // proxy. After a proxy binary swap the capability flags can lag by up to
  // the backend probe-cache TTL (15 min).
  async function load() {
    refreshing = true;
    try {
      await cliproxyStore.refresh();
      if (cliproxyStore.reachable) await cliproxyStore.loadModels();
    } finally {
      refreshing = false;
      checked = true;
    }
  }

  onMount(() => {
    // A panel mounting in a new scope must not inherit the previous scope's
    // banner ("Backend route set to ..." inside a thread modal).
    cliproxyStore.clearNotices();
    void load();
  });

  function openFlow(provider: CLIProxyProviderInfo, intent: 'login' | 'use') {
    cliproxyStore.clearNotices();
    confirmRemove = null;
    flow = { provider, startStep: flowStartStep(subscriptionState(provider), intent) };
  }

  function closeFlow() {
    cliproxyStore.dismissOAuth();
    cliproxyStore.clearNotices();
    flow = null;
  }

  function accountsLine(provider: CLIProxyProviderInfo): string {
    return cliproxyStore
      .authFilesFor(provider.id)
      .map((file) => file.account || file.email || file.name)
      .join(', ');
  }

  async function removeLogin(name: string) {
    confirmRemove = null;
    await cliproxyStore.deleteAuthFile(name);
  }
</script>

{#snippet flowView(provider: CLIProxyProviderInfo, startStep: FlowStep)}
  {#key provider.id}
    <SubscriptionLoginFlow
      {provider}
      {startStep}
      {scope}
      defaultModel={subscriptionModel(provider, modelRoute ?? activeRoute)}
      onApplied={(applied) => onRouteApplied?.(applied)}
      onClose={closeFlow}
    />
  {/key}
{/snippet}

<div class="subs">
  {#if inline && flow && flowProvider}
    <div class="inline-head">
      <button type="button" class="back" onclick={closeFlow}>
        <Icon name="chevronLeft" size={14} />
        All subscriptions
      </button>
      <span class="inline-title">{flowTitle}</span>
    </div>
    {@render flowView(flowProvider, flow.startStep)}
  {:else}
    {#if !checked}
      <p class="state" role="status">Checking the proxy…</p>
    {:else if !cliproxyStore.status}
      <div class="state-block">
        <p class="state">The proxy status did not load. Check the backend connection and retry.</p>
        <Button variant="secondary" size="sm" onclick={load} loading={refreshing}>Retry</Button>
      </div>
    {:else if !cliproxyStore.configured}
      <p class="state">
        Subscription logins need CLIProxy, the sidecar that holds them, and this backend has none
        set up. Run <code>nymeria init</code> on the server and pick a subscription, or set
        <code>CLIPROXY_MANAGEMENT_URL</code> and <code>CLIPROXY_MANAGEMENT_KEY</code>.
      </p>
    {:else if !cliproxyStore.reachable}
      <div class="state-block">
        <p class="state">
          CLIProxy is set up but not answering{cliproxyStore.status.detail
            ? `: ${cliproxyStore.status.detail}`
            : '.'}
        </p>
        <Button variant="secondary" size="sm" onclick={load} loading={refreshing}>Retry</Button>
      </div>
    {:else}
      <ul class="rows">
        {#each cliproxyStore.providers as provider (provider.id)}
          {@const state = subscriptionState(provider)}
          {@const inUse = isSubscriptionInUse(provider, activeRoute)}
          {@const action = subscriptionAction(state, inUse)}
          {@const accounts = accountsLine(provider)}
          {@const open = expanded[provider.id] ?? false}
          <li class="row" class:muted={state === 'unsupported'}>
            <div class="row-main">
              <div class="row-text">
                <span class="row-title">
                  {provider.label}
                  {#if inUse}<span class="badge in-use">In use</span>{/if}
                </span>
                <span class="row-sub">
                  <span class="dot {state}" aria-hidden="true"></span>
                  {STATE_LABELS[state]}{accounts ? `, ${accounts}` : ''}
                </span>
              </div>
              <div class="row-actions">
                {#if action === 'login'}
                  <Button variant="secondary" size="sm" onclick={() => openFlow(provider, 'login')}>
                    {state === 'backoff' ? 'Sign in again' : 'Log in'}
                  </Button>
                {:else if action === 'use'}
                  <Button variant="secondary" size="sm" onclick={() => openFlow(provider, 'use')}>
                    {inline ? 'Use for this thread' : 'Use'}
                  </Button>
                {:else if action === 'change_model'}
                  <Button variant="ghost" size="sm" onclick={() => openFlow(provider, 'use')}>
                    Change model
                  </Button>
                {/if}
                <button
                  type="button"
                  class="details-btn"
                  aria-expanded={open}
                  aria-controls="subscription-detail-{provider.id}"
                  aria-label="{open ? 'Hide' : 'Show'} details for {provider.label}"
                  onclick={() => (expanded = { ...expanded, [provider.id]: !open })}
                >
                  <span class="chev" class:open><Icon name="chevronRight" size={14} /></span>
                </button>
              </div>
            </div>

            {#if open}
              <div class="row-detail" id="subscription-detail-{provider.id}">
                {#if provider.description}
                  <p class="hint">{provider.description}</p>
                {/if}
                {#if provider.tos_warning}
                  <p class="hint warning">{provider.tos_warning}</p>
                {/if}
                {#if state === 'backoff'}
                  <p class="hint warning">
                    The proxy is backing off this login. That usually clears on its own, but a
                    revoked login looks the same: if it persists, sign in again.
                  </p>
                {/if}

                {#each cliproxyStore.authFilesFor(provider.id) as file (file.name)}
                  <div class="login">
                    <span class="login-name">{file.account || file.email || file.name}</span>
                    <span class="login-state">{file.disabled ? 'disabled' : file.status || 'active'}</span>
                    {#if confirmRemove === file.name}
                      <span class="confirm">Remove this login?</span>
                      <Button variant="danger" size="sm" onclick={() => removeLogin(file.name)}>
                        Remove
                      </Button>
                      <Button variant="ghost" size="sm" onclick={() => (confirmRemove = null)}>
                        Keep
                      </Button>
                    {:else}
                      <Button
                        variant="ghost"
                        size="sm"
                        onclick={() => cliproxyStore.setAuthFileDisabled(file.name, !file.disabled)}
                      >
                        {file.disabled ? 'Enable' : 'Disable'}
                      </Button>
                      <Button variant="ghost" size="sm" onclick={() => (confirmRemove = file.name)}>
                        Remove
                      </Button>
                    {/if}
                  </div>
                {/each}

                {#if state !== 'unsupported' && state !== 'signed_out'}
                  <div class="detail-actions">
                    <Button variant="secondary" size="sm" onclick={() => openFlow(provider, 'login')}>
                      <Icon name="key" size={13} />
                      Sign in again or add a login
                    </Button>
                  </div>
                {/if}
              </div>
            {/if}
          </li>
        {/each}
      </ul>

      <div class="list-foot">
        <span class="dot active" aria-hidden="true"></span>
        <span>CLIProxy reachable</span>
        <button type="button" class="text-btn" onclick={load} disabled={refreshing}>
          {refreshing ? 'Refreshing…' : 'Refresh'}
        </button>
      </div>
    {/if}

    {#if !flow && cliproxyStore.message}
      <div class="notice ok" role="status" aria-live="polite">
        <Icon name="success" size={16} />
        <span>{cliproxyStore.message}</span>
      </div>
    {/if}
    {#if !flow && cliproxyStore.error}
      <div class="notice err" role="alert">
        <Icon name="error" size={16} />
        <span>{cliproxyStore.error}</span>
      </div>
    {/if}
  {/if}
</div>

{#if !inline}
  <!-- Modal unmounts its children on close, so the flow mounts fresh each
       time and its onDestroy dismisses an in-flight login poller. -->
  <Modal title={flowTitle} isOpen={flow !== null && flowProvider !== null} onClose={closeFlow}>
    {#if flow && flowProvider}
      {@render flowView(flowProvider, flow.startStep)}
    {/if}
  </Modal>
{/if}

<style>
  .subs {
    display: flex;
    flex-direction: column;
    gap: var(--spacing-sm);
  }

  .state {
    margin: 0;
    max-width: 70ch;
    font-size: var(--font-size-sm);
    color: var(--text-secondary);
    line-height: 1.5;
  }
  .state code {
    font-size: var(--font-size-xs);
  }
  .state-block {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: var(--spacing-sm);
  }

  /* A flat list with dividers, not a grid of cards: six subscriptions read
     as one status table. */
  .rows {
    margin: 0;
    padding: 0;
    list-style: none;
    max-width: 720px;
  }

  .row {
    padding: var(--spacing-sm-plus) 0;
    border-bottom: 1px solid var(--border-subtle);
  }
  .row:first-child {
    padding-top: 0;
  }
  .row.muted .row-title,
  .row.muted .row-sub {
    color: var(--text-muted);
  }

  .row-main {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--spacing-md);
  }

  .row-text {
    display: flex;
    flex-direction: column;
    gap: var(--spacing-2xs);
    min-width: 0;
  }

  .row-title {
    display: flex;
    align-items: center;
    gap: var(--spacing-sm);
    font-size: var(--font-size-sm);
    font-weight: 500;
    color: var(--text-primary);
  }

  .row-sub {
    display: flex;
    align-items: center;
    gap: var(--spacing-xs);
    font-size: var(--font-size-xs);
    color: var(--text-muted);
    overflow-wrap: anywhere;
  }

  .dot {
    width: 7px;
    height: 7px;
    border-radius: var(--radius-full);
    flex-shrink: 0;
    background: var(--text-muted);
  }
  .dot.active {
    background: var(--success);
  }
  .dot.backoff {
    background: var(--warning);
  }
  .dot.signed_out,
  .dot.unsupported {
    background: transparent;
    box-shadow: inset 0 0 0 1.5px var(--text-muted);
  }

  .badge {
    padding: 1px var(--spacing-sm);
    border-radius: var(--radius-sm);
    font-size: var(--font-size-2xs);
    font-weight: 600;
    white-space: nowrap;
  }
  .badge.in-use {
    background: var(--accent-tint-bg);
    color: var(--accent-primary);
  }

  .row-actions {
    display: flex;
    align-items: center;
    gap: var(--spacing-xs);
    flex-shrink: 0;
  }

  .details-btn {
    display: flex;
    align-items: center;
    justify-content: center;
    width: 28px;
    height: 28px;
    border: none;
    border-radius: var(--radius-md);
    background: transparent;
    color: var(--text-muted);
    cursor: pointer;
    transition: background var(--transition-fast), color var(--transition-fast);
  }
  .details-btn:hover {
    background: var(--bg-hover);
    color: var(--text-primary);
  }
  .chev {
    display: inline-flex;
    transition: transform 120ms var(--ease-out);
  }
  .chev.open {
    transform: rotate(90deg);
  }

  .row-detail {
    display: flex;
    flex-direction: column;
    gap: var(--spacing-sm);
    margin-top: var(--spacing-sm);
    padding-left: var(--spacing-sm-plus);
    border-left: 2px solid var(--border-subtle);
  }

  .hint {
    margin: 0;
    max-width: 70ch;
    font-size: var(--font-size-xs);
    color: var(--text-muted);
    line-height: 1.45;
  }
  .hint.warning {
    color: var(--warning);
  }

  .login {
    display: flex;
    align-items: center;
    gap: var(--spacing-sm);
    flex-wrap: wrap;
  }
  .login-name {
    font-size: var(--font-size-sm);
    color: var(--text-primary);
    overflow-wrap: anywhere;
  }
  .login-state {
    margin-right: auto;
    font-size: var(--font-size-2xs);
    color: var(--text-muted);
  }
  .confirm {
    font-size: var(--font-size-xs);
    color: var(--text-secondary);
  }

  .detail-actions {
    display: flex;
    gap: var(--spacing-sm);
    flex-wrap: wrap;
  }

  .list-foot {
    display: flex;
    align-items: center;
    gap: var(--spacing-xs);
    font-size: var(--font-size-xs);
    color: var(--text-muted);
  }

  .text-btn {
    margin-left: var(--spacing-xs);
    padding: 0;
    border: none;
    background: none;
    font: inherit;
    color: var(--accent-primary);
    cursor: pointer;
  }
  .text-btn:hover:not(:disabled) {
    text-decoration: underline;
  }
  .text-btn:disabled {
    color: var(--text-muted);
    cursor: default;
  }

  .notice {
    display: flex;
    align-items: flex-start;
    gap: var(--spacing-sm);
    max-width: 720px;
    padding: var(--spacing-sm) var(--spacing-md);
    border-radius: var(--radius-md);
    font-size: var(--font-size-sm);
    line-height: 1.4;
  }
  .notice.ok {
    background: rgba(var(--success-rgb), 0.12);
    color: var(--success);
  }
  .notice.err {
    background: rgba(var(--error-rgb), 0.1);
    color: var(--error);
  }

  .inline-head {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: var(--spacing-xs);
    margin-bottom: var(--spacing-xs);
  }
  .back {
    display: inline-flex;
    align-items: center;
    gap: var(--spacing-xs);
    padding: 0;
    border: none;
    background: none;
    font: inherit;
    font-size: var(--font-size-xs);
    color: var(--text-muted);
    cursor: pointer;
  }
  .back:hover {
    color: var(--text-primary);
  }
  .inline-title {
    font-size: var(--font-size-md);
    font-weight: 600;
    color: var(--text-primary);
  }
</style>
