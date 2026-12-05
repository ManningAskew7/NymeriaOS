<script lang="ts">
  import { onDestroy, tick } from 'svelte';
  import { cliproxyStore } from '$lib/stores/cliproxy.svelte';
  import type { CLIProxyApplyRouteResponse, CLIProxyProviderInfo } from '$lib/types';
  import {
    subscriptionState,
    type FlowStep,
    type SubscriptionScope,
  } from '$lib/utils/providerConnect';
  import Button from './Button.svelte';
  import Icon from './Icon.svelte';
  import SegmentedTabs from './SegmentedTabs.svelte';

  /**
   * The guided path for one subscription: agree to the terms, sign in, then
   * pick a model and route chats through it. Signing in needs guiding (a
   * browser round trip, sometimes a pasted redirect URL); everything the
   * route itself needs (base URL, API mode, proxy key) is filled in by the
   * backend's apply-route, so the last step asks only for a model.
   *
   * Presentation-free: the host decides whether this sits in a modal (Global
   * Settings) or replaces the subscription list in place (the thread
   * walkthrough, which is already inside a modal).
   */
  interface Props {
    /** Live catalog entry (pass the store's object so login state stays current). */
    provider: CLIProxyProviderInfo;
    startStep: FlowStep;
    scope: SubscriptionScope;
    /** Model the Use step starts on. */
    defaultModel: string;
    onApplied?: (applied: CLIProxyApplyRouteResponse) => void;
    onClose: () => void;
  }

  let { provider, startStep, scope, defaultModel, onApplied, onClose }: Props = $props();

  const TOS_DISCLAIMER =
    'Signing in routes a personal AI subscription through CLIProxy instead of a pay-per-token API key. '
    + 'Providers generally treat third-party use of their subscription clients as a terms-of-service violation and '
    + 'may rate-limit or suspend the account. Use a dedicated account if that risk matters to you.';

  // svelte-ignore state_referenced_locally (one-time seed; the flow owns these afterwards)
  let step = $state<FlowStep>(startStep);
  let termsAccepted = $state(false);
  let callbackUrl = $state('');
  // svelte-ignore state_referenced_locally
  let model = $state(defaultModel);
  let applying = $state(false);
  let applied = $state<CLIProxyApplyRouteResponse | null>(null);
  let importInput = $state<HTMLInputElement | null>(null);
  let importing = $state(false);

  const loggedIn = $derived(subscriptionState(provider) === 'active');
  // Only this provider's login: a flow left running for another subscription
  // must not render here.
  const oauth = $derived(
    cliproxyStore.oauth?.provider === provider.id ? cliproxyStore.oauth : null
  );
  const isThread = $derived(scope.kind === 'thread');

  const tabs = $derived([
    { id: 'terms', label: 'Terms', badge: '1', complete: termsAccepted && step !== 'terms' },
    { id: 'signin', label: 'Sign in', badge: '2', complete: loggedIn, disabled: !termsAccepted },
    { id: 'use', label: 'Use', badge: '3', complete: applied !== null, disabled: !loggedIn },
  ]);

  // A finished login moves on by itself: the next thing to do is pick a model.
  $effect(() => {
    if (step === 'signin' && oauth?.status === 'ok' && loggedIn) step = 'use';
  });

  // Each step renders its own footer buttons, so the button that advanced
  // the step is destroyed and focus would drop to the page behind the flow.
  // Park it on the step's panel instead, unless it is still inside the flow
  // (a step tab that was clicked or arrowed to keeps it).
  let flowEl = $state<HTMLDivElement | null>(null);
  let panelEl = $state<HTMLDivElement | null>(null);
  let shownStep: FlowStep | null = null;
  $effect(() => {
    const current = step;
    const changed = shownStep !== null && shownStep !== current;
    shownStep = current;
    if (!changed) return;
    void tick().then(() => {
      if (flowEl && !flowEl.contains(document.activeElement)) panelEl?.focus();
    });
  });

  onDestroy(() => {
    cliproxyStore.dismissOAuth();
  });

  async function startSignIn() {
    if (!termsAccepted) return;
    callbackUrl = '';
    step = 'signin';
    await cliproxyStore.startOAuth(provider);
  }

  async function deliver() {
    const pasted = callbackUrl.trim();
    if (!pasted) return;
    await cliproxyStore.deliverCallback(pasted);
    callbackUrl = '';
  }

  async function importPickedFile(event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    input.value = '';
    if (!file) return;
    importing = true;
    try {
      const content = await file.text();
      const ok = await cliproxyStore.importAuthFile(provider.id, file.name, content);
      if (ok) step = 'use';
    } finally {
      importing = false;
    }
  }

  async function applyRoute() {
    const chosen = model.trim();
    applying = true;
    try {
      const result = await cliproxyStore.applyRoute(
        provider.id,
        scope.kind === 'thread'
          ? { model: chosen, scope: 'thread', threadId: scope.threadId }
          : { model: chosen }
      );
      if (result) {
        applied = result;
        onApplied?.(result);
      }
    } finally {
      applying = false;
    }
  }
</script>

<div class="flow" bind:this={flowEl}>
  <SegmentedTabs
    ariaLabel="Subscription setup steps"
    {tabs}
    active={step}
    onSelect={(id) => (step = id as FlowStep)}
    fill
  />

  <div
    class="flow-body"
    role="tabpanel"
    tabindex="-1"
    aria-label={tabs.find((tab) => tab.id === step)?.label}
    bind:this={panelEl}
  >
    {#if step === 'terms'}
      <p class="lead">{TOS_DISCLAIMER}</p>
      {#if provider.tos_warning}
        <p class="warning">{provider.tos_warning}</p>
      {/if}
      <label class="agree">
        <input type="checkbox" bind:checked={termsAccepted} />
        <span>I understand the risk to this account.</span>
      </label>
    {:else if step === 'signin'}
      {#if !oauth}
        <p class="lead">
          Sign in to {provider.label} in your browser. This window updates when the login lands.
        </p>
        <div class="inline-actions">
          <Button variant="primary" onclick={startSignIn} disabled={!termsAccepted}>
            <Icon name="key" size={14} />
            Open the sign-in page
          </Button>
        </div>
      {:else}
        <div
          class="status"
          class:ok={oauth.status === 'ok'}
          class:err={oauth.status === 'error'}
          role="status"
          aria-live="polite"
        >
          <Icon
            name={oauth.status === 'ok' ? 'success' : oauth.status === 'error' ? 'error' : 'clock'}
            size={16}
          />
          <span>{oauth.detail}</span>
        </div>

        {#if oauth.status === 'error'}
          <div class="inline-actions">
            <Button variant="primary" onclick={startSignIn}>Start again</Button>
          </div>
        {:else if oauth.status !== 'ok'}
          <a class="link" href={oauth.url} target="_blank" rel="noopener">
            Open the sign-in page again
            <Icon name="externalLink" size={11} />
          </a>
          {#if oauth.flow === 'browser'}
            <div class="paste">
              <label class="field-label" for="subscription-callback-url">
                Ended on a page that will not load?
              </label>
              <div class="paste-row">
                <input
                  id="subscription-callback-url"
                  class="text-input"
                  type="text"
                  placeholder="Paste that page's full address (http://localhost:.../callback?code=...)"
                  bind:value={callbackUrl}
                />
                <Button variant="secondary" onclick={deliver} disabled={!callbackUrl.trim()}>
                  Finish sign-in
                </Button>
              </div>
            </div>
          {/if}
        {/if}
      {/if}

      <div class="alt">
        <span>Already logged in on another machine?</span>
        <button
          type="button"
          class="text-btn"
          onclick={() => importInput?.click()}
          disabled={importing || !termsAccepted}
        >
          {importing ? 'Importing…' : 'Import its auth file'}
        </button>
        <input
          class="hidden-input"
          type="file"
          accept=".json,application/json"
          bind:this={importInput}
          onchange={importPickedFile}
        />
      </div>
    {:else}
      <p class="lead">
        {#if isThread}
          Routes only this thread through {provider.label}.
        {:else}
          Routes every chat that does not set its own model through {provider.label}.
        {/if}
        The address, API mode and proxy key are filled in for you.
      </p>
      <label class="field-label" for="subscription-model">Model</label>
      <!-- Type-or-pick: the list offers the proxy's live model ids (all
           logged-in subscriptions, unfiltered by design); free text stays
           the escape hatch. -->
      <input
        id="subscription-model"
        class="text-input"
        type="text"
        list="subscription-model-ids"
        placeholder={provider.default_model}
        bind:value={model}
        disabled={applying}
      />
      <datalist id="subscription-model-ids">
        {#each cliproxyStore.models as option (option.id)}
          <option value={option.id}>{option.owned_by}</option>
        {/each}
      </datalist>
      <p class="hint">Leave blank for {provider.default_model}.</p>
    {/if}

    {#if cliproxyStore.message}
      <div class="status ok" role="status" aria-live="polite">
        <Icon name="success" size={16} />
        <span>{cliproxyStore.message}</span>
      </div>
    {/if}
    {#if cliproxyStore.error}
      <div class="status err" role="alert">
        <Icon name="error" size={16} />
        <span>{cliproxyStore.error}</span>
      </div>
    {/if}
  </div>

  <div class="flow-footer">
    <Button variant="ghost" onclick={onClose}>
      {applied ? 'Done' : step === 'use' && loggedIn ? 'Not now' : 'Cancel'}
    </Button>
    <div class="footer-right">
      {#if step === 'terms'}
        {#if loggedIn}
          <Button variant="secondary" onclick={() => (step = 'use')}>Skip to model</Button>
        {/if}
        <Button variant="primary" onclick={startSignIn} disabled={!termsAccepted}>
          Agree and sign in
        </Button>
      {:else if step === 'signin'}
        <Button variant="primary" onclick={() => (step = 'use')} disabled={!loggedIn}>
          Next
        </Button>
      {:else if !applied}
        <Button variant="primary" onclick={applyRoute} disabled={applying} loading={applying}>
          <Icon name="check" size={14} />
          {isThread ? 'Use for this thread' : 'Use for all chats'}
        </Button>
      {/if}
    </div>
  </div>
</div>

<style>
  .flow {
    display: flex;
    flex-direction: column;
    gap: var(--spacing-md);
    width: min(560px, calc(100vw - 4rem));
    max-width: 100%;
  }

  .flow-body {
    display: flex;
    flex-direction: column;
    gap: var(--spacing-sm-plus);
    min-height: 168px;
  }
  /* Focused by script when a step changes, never by Tab: no ring. */
  .flow-body:focus {
    outline: none;
  }

  .lead {
    margin: 0;
    font-size: var(--font-size-sm);
    color: var(--text-secondary);
    line-height: 1.5;
  }

  .warning {
    margin: 0;
    font-size: var(--font-size-xs);
    color: var(--warning);
    line-height: 1.45;
  }

  .hint {
    margin: 0;
    font-size: var(--font-size-xs);
    color: var(--text-muted);
    line-height: 1.45;
  }

  .agree {
    display: flex;
    align-items: center;
    gap: var(--spacing-sm);
    font-size: var(--font-size-sm);
    color: var(--text-primary);
    cursor: pointer;
  }

  .inline-actions {
    display: flex;
    gap: var(--spacing-sm);
    flex-wrap: wrap;
  }

  .field-label {
    font-size: var(--font-size-sm);
    font-weight: 500;
    color: var(--text-secondary);
  }

  .text-input {
    width: 100%;
    min-width: 0;
    padding: var(--spacing-sm) var(--spacing-md);
    background: var(--bg-elevated-2);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-md);
    color: var(--text-primary);
    font-family: inherit;
    font-size: var(--font-size-sm);
    line-height: 1.4;
  }
  .text-input:focus {
    outline: none;
    border-color: var(--accent-primary);
    box-shadow: 0 0 0 3px var(--accent-tint-bg);
  }
  .text-input::placeholder {
    color: var(--text-muted);
  }

  .paste {
    display: flex;
    flex-direction: column;
    gap: var(--spacing-xs);
  }
  .paste-row {
    display: flex;
    gap: var(--spacing-sm);
  }
  .paste-row .text-input {
    flex: 1;
  }

  .link {
    display: inline-flex;
    align-items: center;
    gap: var(--spacing-xs);
    align-self: flex-start;
    font-size: var(--font-size-xs);
    color: var(--accent-primary);
    text-decoration: none;
  }
  .link:hover {
    text-decoration: underline;
  }

  .alt {
    display: flex;
    align-items: center;
    gap: var(--spacing-xs);
    flex-wrap: wrap;
    margin-top: auto;
    padding-top: var(--spacing-sm);
    border-top: 1px solid var(--border-subtle);
    font-size: var(--font-size-xs);
    color: var(--text-muted);
  }

  .text-btn {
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
    cursor: not-allowed;
  }

  .hidden-input {
    display: none;
  }

  .status {
    display: flex;
    align-items: flex-start;
    gap: var(--spacing-sm);
    padding: var(--spacing-sm) var(--spacing-md);
    border-radius: var(--radius-md);
    background: var(--bg-elevated-2);
    font-size: var(--font-size-sm);
    color: var(--text-secondary);
    line-height: 1.4;
  }
  .status.ok {
    background: rgba(var(--success-rgb), 0.12);
    color: var(--success);
  }
  .status.err {
    background: rgba(var(--error-rgb), 0.1);
    color: var(--error);
  }

  .flow-footer {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--spacing-sm);
    padding-top: var(--spacing-md);
    border-top: 1px solid var(--border-subtle);
  }

  .footer-right {
    display: flex;
    gap: var(--spacing-sm);
  }
</style>
