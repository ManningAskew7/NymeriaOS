<script lang="ts">
  import { cliproxyStore } from '$lib/stores/cliproxy.svelte';
  import Button from './Button.svelte';
  import Icon from './Icon.svelte';
  import SettingsField from './SettingsField.svelte';

  /**
   * CLIProxy's own knobs (retries, routing strategy) and the desktop-managed
   * local container. The rarely-touched half of subscription setup: it sits
   * in a collapsed section under the logins it serves.
   */
  let requestRetry = $state('');
  let routingStrategy = $state('');
  let knobsLoaded = $state(false);
  let knobsDirty = $state(false);
  let saving = $state(false);

  function syncKnobInputs() {
    const knobs = cliproxyStore.knobs;
    requestRetry = knobs['request-retry'] != null ? String(knobs['request-retry']) : '';
    routingStrategy = knobs['routing/strategy'] != null ? String(knobs['routing/strategy']) : '';
  }

  // Loads once the proxy answers, including when it comes up after this
  // block mounted. Typed-but-unsaved edits are never overwritten.
  $effect(() => {
    if (!cliproxyStore.reachable || knobsLoaded) return;
    void cliproxyStore.loadKnobs().then(() => {
      if (!knobsDirty) syncKnobInputs();
      knobsLoaded = true;
    });
  });

  async function saveKnobs() {
    const update: Record<string, unknown> = {};
    const retry = Number.parseInt(requestRetry, 10);
    if (!Number.isNaN(retry)) update['request-retry'] = retry;
    if (routingStrategy.trim()) update['routing/strategy'] = routingStrategy.trim();
    if (Object.keys(update).length === 0) return;
    saving = true;
    try {
      await cliproxyStore.saveKnobs(update);
      knobsDirty = false;
      syncKnobInputs();
    } finally {
      saving = false;
    }
  }

  const showLocal = $derived(cliproxyStore.localRunning || cliproxyStore.localSessions.length > 0);
</script>

{#if !cliproxyStore.reachable}
  <p class="note">Proxy settings appear once the proxy is reachable.</p>
{:else}
  <SettingsField
    label="Request retries"
    for="proxy-request-retry"
    hint="How many times the proxy retries a failed upstream request."
    narrow
  >
    <input
      id="proxy-request-retry"
      type="number"
      min="0"
      bind:value={requestRetry}
      oninput={() => (knobsDirty = true)}
      disabled={!knobsLoaded}
    />
  </SettingsField>

  <SettingsField
    label="Routing strategy"
    for="proxy-routing-strategy"
    hint="How the proxy picks between several logins for the same subscription."
    narrow
  >
    <input
      id="proxy-routing-strategy"
      type="text"
      placeholder="round-robin"
      bind:value={routingStrategy}
      oninput={() => (knobsDirty = true)}
      disabled={!knobsLoaded}
    />
  </SettingsField>

  <div class="row-actions">
    <Button variant="secondary" onclick={saveKnobs} disabled={!knobsDirty || saving} loading={saving}>
      Save proxy settings
    </Button>
    {#if cliproxyStore.managementHtmlUrl}
      <a class="link" href={cliproxyStore.managementHtmlUrl} target="_blank" rel="noopener">
        Open the proxy's own panel
        <Icon name="externalLink" size={11} />
      </a>
    {/if}
  </div>
  <p class="note">
    Model aliases, excluded models, quota behavior and gatekeeper keys live in the proxy's own panel.
  </p>
{/if}

{#if showLocal}
  <div class="local">
    <span class="local-title">Local container (this machine)</span>
    <p class="note">
      A desktop-managed CLIProxy container is {cliproxyStore.localRunning ? 'running' : 'stopped'}.
    </p>
    <div class="row-actions">
      {#if cliproxyStore.localRunning}
        <Button variant="secondary" onclick={cliproxyStore.stopLocal} disabled={cliproxyStore.loading}>
          <Icon name="stop" size={14} />
          Stop local container
        </Button>
      {:else}
        <Button variant="secondary" onclick={cliproxyStore.startLocal} disabled={cliproxyStore.loading}>
          <Icon name="server" size={14} />
          Start local container
        </Button>
      {/if}
    </div>
  </div>
{/if}

<style>
  .note {
    margin: var(--spacing-sm) 0 0;
    max-width: 70ch;
    font-size: var(--font-size-xs);
    color: var(--text-muted);
    line-height: 1.45;
  }

  .row-actions {
    display: flex;
    align-items: center;
    gap: var(--spacing-md);
    flex-wrap: wrap;
  }

  .link {
    display: inline-flex;
    align-items: center;
    gap: var(--spacing-xs);
    font-size: var(--font-size-xs);
    color: var(--accent-primary);
    text-decoration: none;
  }
  .link:hover {
    text-decoration: underline;
  }

  .local {
    margin-top: var(--spacing-lg);
  }
  .local-title {
    font-size: var(--font-size-sm);
    font-weight: 500;
    color: var(--text-secondary);
  }
  .local .row-actions {
    margin-top: var(--spacing-sm);
  }
</style>
