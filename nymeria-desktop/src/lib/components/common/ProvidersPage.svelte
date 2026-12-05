<script lang="ts">
  import { onMount } from 'svelte';
  import { api } from '$lib/services/api.svelte';
  import { cliproxyStore } from '$lib/stores/cliproxy.svelte';
  import type { CLIProxyProviderInfo, LLMProviderSpec, ServerSettings } from '$lib/types';
  import { ROUTE_KIND_LABELS, describeActiveRoute } from '$lib/utils/providerConnect';
  import Button from './Button.svelte';
  import DirectProviderForm from './DirectProviderForm.svelte';
  import ProxySettings from './ProxySettings.svelte';
  import SettingsCallout from './SettingsCallout.svelte';
  import SettingsSection from './SettingsSection.svelte';
  import SubscriptionsPanel from './SubscriptionsPanel.svelte';

  /**
   * Global Settings, Providers: every way to connect a model provider, split
   * by how you authenticate. A subscription login is guided (it needs a
   * browser round trip); an API key or an endpoint is one inline form. The
   * Model page then only chooses among what is connected here.
   *
   * Every action on this page applies at once (there is no page-level save),
   * so `onChanged` lets the panel reload its settings snapshot: without it
   * the Model page would keep stale fields and overwrite the new route on
   * its next save.
   */
  interface Props {
    settings: ServerSettings | null;
    providerCatalog: LLMProviderSpec[];
    onChanged: () => void | Promise<void>;
    onOpenModelPage: () => void;
  }

  let { settings, providerCatalog, onChanged, onOpenModelPage }: Props = $props();

  // The static catalog names a subscription even while the proxy is down or
  // its status has not loaded; the live status replaces it once it answers.
  let staticCatalog = $state<CLIProxyProviderInfo[]>([]);
  onMount(() => {
    void api.getCLIProxyCatalog().then((catalog) => (staticCatalog = catalog));
  });
  const cliproxyCatalog = $derived(
    cliproxyStore.providers.length > 0 ? cliproxyStore.providers : staticCatalog
  );

  const route = $derived(describeActiveRoute(settings, cliproxyCatalog, providerCatalog));

  // Seeded once: the section that owns the route in use starts open, and a
  // section the user opened stays open when settings reload after a save.
  // svelte-ignore state_referenced_locally
  let keysOpen = $state(!route || route.kind === 'api_key');
  // svelte-ignore state_referenced_locally
  let endpointOpen = $state(route?.kind === 'local' || route?.kind === 'custom');
</script>

{#if route}
  <SettingsCallout
    title="In use: {route.label}"
    description="{ROUTE_KIND_LABELS[route.kind]} route{route.model
      ? `, model ${route.model}`
      : ''}. Every chat that does not set its own model uses this."
  >
    <Button variant="secondary" onclick={onOpenModelPage}>Change model</Button>
  </SettingsCallout>
{/if}

<SettingsSection
  title="Subscriptions"
  description="Sign in with a plan you already pay for. Requests go through CLIProxy, the sidecar that holds these logins."
>
  <SubscriptionsPanel activeRoute={route} onRouteApplied={() => onChanged()} />
</SettingsSection>

<SettingsSection
  title="API keys"
  description="Pay per token with a key from the provider."
  collapsible
  bind:open={keysOpen}
>
  <DirectProviderForm
    mode="key"
    {providerCatalog}
    activeRoute={route}
    savedApiMode={settings?.openai_api_mode ?? null}
    onSaved={onChanged}
  />
</SettingsSection>

<SettingsSection
  title="Local and custom endpoints"
  description="A model server on your own hardware, or any OpenAI-compatible endpoint."
  collapsible
  bind:open={endpointOpen}
>
  <DirectProviderForm
    mode="endpoint"
    {providerCatalog}
    activeRoute={route}
    savedApiMode={settings?.openai_api_mode ?? null}
    onSaved={onChanged}
  />
</SettingsSection>

<SettingsSection
  title="Proxy settings"
  description="CLIProxy retries and routing, and the desktop-managed local container."
  collapsible
  defaultOpen={false}
>
  <ProxySettings />
</SettingsSection>
