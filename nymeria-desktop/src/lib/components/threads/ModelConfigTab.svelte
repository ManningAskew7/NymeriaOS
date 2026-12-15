<script lang="ts">
  import { modelsStore } from '$lib/stores/models.svelte';
  import { keepAvailableModelsLoaded } from '$lib/stores/availableModels.svelte';
  import { serverSettingsStore } from '$lib/stores/serverSettings.svelte';
  import { configStore } from '$lib/stores/config.svelte';
  import { threadConfigStore } from '$lib/stores/threadConfig.svelte';
  import { api } from '$lib/services/api.svelte';
  import type {
    ActiveLLMFallback,
    CLIProxyApplyRouteResponse,
    LLMProviderSpec,
    ProviderRoute,
  } from '$lib/types';
  import Button from '$lib/components/common/Button.svelte';
  import SubscriptionsPanel from '$lib/components/common/SubscriptionsPanel.svelte';
  import { cliproxyStore } from '$lib/stores/cliproxy.svelte';
  import { threadModelRoute } from '$lib/utils/providerConnect';
  import Icon from '$lib/components/common/Icon.svelte';
  import Modal from '$lib/components/common/Modal.svelte';
  import ModelMetaHint from '$lib/components/common/ModelMetaHint.svelte';
  import ProviderSelect from '$lib/components/common/ProviderSelect.svelte';
  import SettingsCallout from '$lib/components/common/SettingsCallout.svelte';
  import SettingsField from '$lib/components/common/SettingsField.svelte';
  import SettingsSection from '$lib/components/common/SettingsSection.svelte';
  import SliderField from '$lib/components/common/SliderField.svelte';
  import { threadShowsOllamaNumCtx, type ModelSection } from '$lib/utils/settingsLayout';
  import { fallbackHoldChip, fallbackHoldExpiresIn, fallbackRevertLabel } from '$lib/utils/fallbackHold';
  import { IDLE_COMPACT_CACHE_AWARE_HELP } from '$lib/utils/idleCompaction';
  import { defaultCustomOpenAiBaseUrl } from '$lib/utils/providerConnect';
  import {
    buildProviderGroups,
    fromThreadDisplayProvider,
    toThreadDisplayProvider,
    supportsOpenAiApiMode,
    type ThreadDisplayProvider,
  } from '$lib/utils/providerMapping';
  import {
    coerceProviderRoute,
    hasRouteChoice,
    providerRouteLabel,
    backgroundRouteFields,
    providerSpecFor,
    supportedRoutesForProvider,
  } from '$lib/utils/providerRoutes';
  import {
    REASONING_EFFORT_LEVELS,
    REASONING_FLAG_OFF,
    REASONING_INHERIT,
    REASONING_ON,
    THINKING_DISPLAY_HELP,
    THINKING_DISPLAY_INHERIT,
    THINKING_DISPLAY_OPTIONS,
    effortExceedsModelMax,
    effortOptionDisabled,
    modelSupportsThinkingUpdates,
    reasoningEffortLabel,
    supportedEffortSet,
    threadReasoningChoice,
    threadReasoningFields,
    type ThinkingDisplayMode,
  } from '$lib/utils/reasoningEffort';

  interface Props {
    /** Which of the shared Model pages this pane renders. */
    section?: ModelSection;
    threadDisplayProvider: ThreadDisplayProvider;
    llmProvider: string;
    llmModel: string;
    llmBaseUrl: string;
    llmApiKey: string;
    llmTemperature: string;
    llmMaxTokens: string;
    llmContextLength: string;
    llmOllamaNumCtx: string;
    llmExtendedThinking: 'default' | 'true' | 'false';
    llmReasoningEffort: string;
    /** '' inherits the global thinking display. */
    llmThinkingDisplay: ThinkingDisplayMode | '';
    llmUseModelDefaults: 'default' | 'true' | 'false';
    llmProviderRoute: 'default' | ProviderRoute;
    llmOpenAiApiMode: 'default' | 'chat_completions' | 'responses';
    compactThresholdMode: 'default' | 'percentage' | 'tokens';
    compactThresholdPct: string;
    compactThresholdTokens: string;
    idleCompactEnabled: 'default' | 'true' | 'false';
    idleCompactAfterSeconds: string;
    idleCompactMinMode: 'default' | 'tokens' | 'percentage';
    idleCompactMinTokens: string;
    idleCompactMinPct: string;
    idleCompactCacheAware: 'default' | 'true' | 'false';
    fallbackSwitchMode: 'default' | 'auto' | 'ask';
    refusalSwapMode: 'default' | 'off' | 'ask' | 'auto';
    /** Images kept in context ('' keeps up to the model's maximum). */
    imageWindowSize: string | number;
    /** Active fallback hold on this thread (read-only status row + Revert). */
    activeFallback?: ActiveLLMFallback | null;
    fallbackRevertBusy?: boolean;
    fallbackRevertError?: string;
    onRevertFallback?: () => void;
    /** The thread the CLIProxy route walkthrough applies to; absent hides it. */
    threadId?: string;
    threadTitle?: string;
    /** Fires after the walkthrough applied a route server-side; the host
     *  re-seeds its form and answers false when it could not. */
    onRouteApplied?: (applied: CLIProxyApplyRouteResponse) => boolean | Promise<boolean>;
  }

  let {
    section = 'provider',
    threadDisplayProvider = $bindable(),
    llmProvider = $bindable(),
    llmModel = $bindable(),
    llmBaseUrl = $bindable(),
    llmApiKey = $bindable(),
    llmTemperature = $bindable(),
    llmMaxTokens = $bindable(),
    llmContextLength = $bindable(),
    llmOllamaNumCtx = $bindable(),
    llmExtendedThinking = $bindable(),
    llmReasoningEffort = $bindable(),
    llmThinkingDisplay = $bindable(),
    llmUseModelDefaults = $bindable(),
    llmProviderRoute = $bindable(),
    llmOpenAiApiMode = $bindable(),
    compactThresholdMode = $bindable(),
    compactThresholdPct = $bindable(),
    compactThresholdTokens = $bindable(),
    idleCompactEnabled = $bindable(),
    idleCompactAfterSeconds = $bindable(),
    idleCompactMinMode = $bindable(),
    idleCompactMinTokens = $bindable(),
    idleCompactMinPct = $bindable(),
    idleCompactCacheAware = $bindable(),
    fallbackSwitchMode = $bindable(),
    refusalSwapMode = $bindable(),
    imageWindowSize = $bindable(),
    activeFallback = null,
    fallbackRevertBusy = false,
    fallbackRevertError = '',
    onRevertFallback = undefined,
    threadId = '',
    threadTitle = '',
    onRouteApplied = undefined,
  }: Props = $props();

  // The per-thread CLIProxy walkthrough: the Settings > Proxy panel hosted in
  // a modal with scope=thread. Admin-only because POST /cliproxy/apply-route
  // is admin-gated server-side; a non-admin still has the raw fields below.
  const isAdmin = $derived(configStore.identity?.role === 'admin');
  const showRouteWalkthrough = $derived(Boolean(threadId) && isAdmin);
  let routeModalOpen = $state(false);
  let routeNotice = $state('');

  async function handleRouteApplied(applied: CLIProxyApplyRouteResponse) {
    routeModalOpen = false;
    routeNotice = '';
    // The route is applied server-side regardless; the notice claims the
    // form reflects it, so it waits for the host's re-seed to succeed (a
    // failed reload surfaces as the panel's own error instead).
    const reseeded = (await onRouteApplied?.(applied)) ?? true;
    if (!reseeded) return;
    routeNotice = `Routed through CLIProxy: ${applied.provider} / ${applied.model}`
      + (applied.api_mode ? ` (${applied.api_mode === 'responses' ? 'Responses API' : 'Chat Completions'})` : '')
      + '. Saved for this thread.';
  }

  // Thread overrides are held as text ('' inherits the global value); the
  // sliders speak number | null, so they bind through these two.
  const toNumber = (text: string | number): number | null => {
    const trimmed = String(text ?? '').trim();
    return trimmed === '' || Number.isNaN(Number(trimmed)) ? null : Number(trimmed);
  };
  const toText = (value: number | null): string => (value == null ? '' : String(value));

  const threadModelMeta = $derived(modelsStore.getById(llmModel));
  let providerCatalog = $state<LLMProviderSpec[]>([]);
  let threadProviderGroups = $derived(
    buildProviderGroups(providerCatalog, { includeLocalOpenAISentinel: false })
  );

  const inheritsGlobalModel = $derived(!llmModel);
  const globalModel = $derived(serverSettingsStore.model || '');
  // The route this thread runs on, so the subscription walkthrough starts on
  // the model already in use instead of the catalog default.
  const threadRoute = $derived(
    threadModelRoute(
      {
        provider: getEffectiveProvider(),
        overridesProvider: Boolean(threadDisplayProvider),
        threadModel: llmModel,
        globalModel,
        threadBaseUrl: llmBaseUrl,
        globalBaseUrl: serverSettingsStore.baseUrl,
        threadApiMode: llmOpenAiApiMode === 'default' ? null : llmOpenAiApiMode,
        globalApiMode: serverSettingsStore.openaiApiMode,
      },
      cliproxyStore.providers
    )
  );
  // The Revert button names what the revert restores: the SAVED config (the
  // store the host's activeFallback comes from), not the form's unsaved
  // edits, and never the hold's sourceModel (#236).
  const revertFallbackLabel = $derived(
    fallbackRevertLabel(threadId ? threadConfigStore.getConfig(threadId) : null, globalModel)
  );
  // The hold row shows exactly when the header chip does: an expired hold
  // the backend has not evicted yet (it evicts lazily) gets no row, past
  // time or Revert. `holdClock` re-derives it when a dated hold lapses
  // while the tab is open.
  let holdClock = $state(0);
  $effect(() => {
    const wait = fallbackHoldExpiresIn({ activeLlmFallback: activeFallback });
    if (wait === null) return;
    const timer = setTimeout(() => { holdClock += 1; }, wait + 250);
    return () => clearTimeout(timer);
  });
  const liveFallback = $derived.by(() => {
    void holdClock;
    return fallbackHoldChip({ activeLlmFallback: activeFallback }, globalModel) !== null ? activeFallback : null;
  });
  // Empty when no background model is set, which hides the quick-pick.
  const backgroundRef = $derived(serverSettingsStore.backgroundModelResolved || '');

  // Quick-pick: apply the whole background route (provider, model, base URL)
  // and clear the overrides that belonged to the thread's previous endpoint.
  // The field values come from backgroundRouteFields (utils/providerRoutes).
  function applyBackgroundModel() {
    const fields = backgroundRouteFields(
      backgroundRef,
      serverSettingsStore.backgroundBaseUrl,
      providerCatalog
    );
    if (!fields) return;
    // A blank base URL means inherit here; toThreadDisplayProvider reads ''
    // on Anthropic as the direct API, so it gets null instead.
    threadDisplayProvider = toThreadDisplayProvider(fields.llmProvider, fields.llmBaseUrl || null);
    llmProvider = fields.llmProvider;
    llmModel = fields.llmModel;
    llmBaseUrl = fields.llmBaseUrl;
    llmApiKey = fields.llmApiKey;
    llmProviderRoute = fields.llmProviderRoute;
    llmOpenAiApiMode = fields.llmOpenAiApiMode;
  }

  // Effort-clamp warning targets the model this thread will actually use
  // (the override, else the inherited global default). Unsupported levels
  // are clamped server-side, so this is a hint, not an error.
  const effortModelMeta = $derived(modelsStore.getById(llmModel || globalModel));
  const effortClampMax = $derived(effortModelMeta?.max_reasoning_effort ?? '');
  const effortSet = $derived(
    supportedEffortSet(effortModelMeta?.supported_reasoning_efforts)
  );
  const showEffortClampHint = $derived(
    effortExceedsModelMax(llmReasoningEffort, effortClampMax)
  );
  const reasoningChoice = $derived(threadReasoningChoice(llmExtendedThinking, llmReasoningEffort));

  function setReasoningChoice(choice: string) {
    const fields = threadReasoningFields(choice);
    llmExtendedThinking = fields.thinking;
    llmReasoningEffort = fields.effort;
  }

  function getEffectiveProvider(): string {
    return llmProvider || serverSettingsStore.provider || '';
  }

  function selectedRoute(): ProviderRoute {
    const provider = getEffectiveProvider();
    const inherited = serverSettingsStore.providerRoute as ProviderRoute | null;
    const route = llmProviderRoute === 'default' ? inherited : llmProviderRoute;
    return coerceProviderRoute(provider, providerCatalog, route);
  }

  function showProviderRouteSelect(): boolean {
    return hasRouteChoice(getEffectiveProvider(), providerCatalog);
  }

  function supportsApiMode(provider: string = getEffectiveProvider()): boolean {
    if (!provider || provider === 'anthropic' || provider === 'bedrock') return false;
    if (hasRouteChoice(provider, providerCatalog)) return selectedRoute() === 'openai_compat';
    return supportsOpenAiApiMode(provider) && provider !== 'google' && provider !== 'ollama';
  }

  function isClaudeModel(model: string): boolean {
    const id = (model || '').toLowerCase();
    return id.includes('claude') || id.startsWith('anthropic/');
  }

  // Gateways flagged anthropic_native_for_claude drop Claude's signed thinking on
  // their OpenAI-compatible path; nudge toward the Anthropic Messages route when a
  // Claude model is selected and that route is not already active.
  function showAnthropicRouteNudge(): boolean {
    const spec = providerSpecFor(providerCatalog, getEffectiveProvider());
    return (
      Boolean(spec?.anthropic_native_for_claude) &&
      isClaudeModel(llmModel) &&
      selectedRoute() !== 'anthropic_messages'
    );
  }

  // Base URL + API key apply on the OpenAI-compatible path and on a gateway's
  // Anthropic Messages route (both still target the gateway endpoint).
  function supportsConnectionOverride(): boolean {
    const provider = getEffectiveProvider();
    if (!provider) return false;
    return supportsApiMode(provider) || selectedRoute() === 'anthropic_messages';
  }

  $effect(() => {
    const { provider } = fromThreadDisplayProvider(threadDisplayProvider);
    llmProvider = provider;
  });

  // The effective provider's live model list. Declared after the sync
  // above so its first run reads the synced provider. This tab is mounted
  // only while Thread Settings shows a Model section, so a closed panel
  // never asks (#453).
  const availableModelsState = keepAvailableModelsLoaded(() => {
    const provider = getEffectiveProvider();
    return { provider, baseUrl: supportsApiMode(provider) ? llmBaseUrl : '' };
  });

  // Thinking display: offered only where the model this thread will run (the
  // override, else the inherited global model) supports "updates", per the
  // effective provider's model listing. Hidden, not disabled, elsewhere; a
  // hidden override is still saved back unchanged.
  const showThinkingDisplay = $derived(
    modelSupportsThinkingUpdates(availableModelsState.models, llmModel || globalModel)
  );

  $effect(() => {
    void api.getLLMProviderCatalog().then((catalog) => {
      providerCatalog = catalog;
    });
  });

  $effect(() => {
    if (threadDisplayProvider === 'openai_custom' && !llmBaseUrl) {
      // The server's own proxy address when it has one: the backend keys the
      // global route's credential on the host, spelled as configured.
      llmBaseUrl = defaultCustomOpenAiBaseUrl(serverSettingsStore.baseUrl);
    }
  });
</script>

{#snippet fallbackBanner()}
  {#if liveFallback}
    <!-- Active fallback hold (llm-fallback-consent): this thread is pinned to
         its fallback model. Revert mirrors /fallback revert (the PATCH
         clear_active_fallback flag) and leaves the model-facing end note. -->
    <div class="active-fallback-row">
      <span class="active-fallback-text">
        Fallback active: <strong>{liveFallback.model}</strong>
        {liveFallback.reason === 'refusal' ? 'after a refusal' : 'after provider errors'}
        {#if liveFallback.expiresAt}
          (until {new Date(liveFallback.expiresAt).toLocaleString()})
        {:else}
          (until reverted)
        {/if}
      </span>
      <button
        type="button"
        class="revert-fallback-btn"
        onclick={() => onRevertFallback?.()}
        disabled={fallbackRevertBusy || !onRevertFallback}
      >
        {revertFallbackLabel}
      </button>
    </div>
    {#if fallbackRevertError}
      <p class="revert-error">{fallbackRevertError}</p>
    {/if}
  {/if}
{/snippet}

<!-- Page and section order follow utils/settingsLayout.ts, in step with the
     global counterpart (common/GlobalModelSettings.svelte). A global-only
     row is simply absent here. -->
<div class="tab-body">
  {#if section === 'provider'}
    <!-- Shown here as well as on Fallback: it explains why the model in use
         differs from the one configured below. -->
    {@render fallbackBanner()}

    {#if showRouteWalkthrough}
      <SettingsCallout
        title="Subscription route"
        description="Log in to a CLIProxy subscription target and route only this thread through it; the base URL, API mode and gatekeeper key are filled for you."
      >
        <Button variant="secondary" onclick={() => { routeNotice = ''; routeModalOpen = true; }}>
          <Icon name="key" size={14} />
          Route via CLIProxy
        </Button>
      </SettingsCallout>
      <!-- Persistent live region (ChatContainer idiom): a node inserted
           together with its text is not reliably announced. -->
      <div class="route-notice" class:shown={Boolean(routeNotice)} role="status" aria-live="polite">
        {#if routeNotice}
          <Icon name="success" size={14} />
          <span>{routeNotice}</span>
        {/if}
      </div>
    {/if}

    <SettingsSection title="Model" description="The provider and model this thread uses.">
      <SettingsField label="Provider" for="llm-provider">
        <ProviderSelect
          id="llm-provider"
          bind:value={threadDisplayProvider}
          groups={threadProviderGroups}
          includeDefault={true}
          defaultLabel="Default (inherit global)"
          defaultDescription="Use the provider configured in global Settings."
        />
      </SettingsField>

      {#if showProviderRouteSelect()}
        <SettingsField
          label="Provider route"
          for="llm-provider-route"
          hint={`Current route: ${providerRouteLabel(selectedRoute())}`}
        >
          <select id="llm-provider-route" bind:value={llmProviderRoute}>
            <option value="default">Default (inherit global)</option>
            {#each supportedRoutesForProvider(getEffectiveProvider(), providerCatalog) as route (route)}
              <option value={route}>{providerRouteLabel(route)}</option>
            {/each}
          </select>
        </SettingsField>
      {/if}

      {#if showAnthropicRouteNudge()}
        <div class="route-nudge">
          <p class="route-nudge-text">
            This gateway's OpenAI-compatible path drops Claude's reasoning (thinking) signatures, so multi-turn reasoning passback breaks. Switch this thread to the Anthropic Messages route for native thinking via the gateway's /v1/messages endpoint.
          </p>
          <button
            type="button"
            class="chip-btn"
            onclick={() => (llmProviderRoute = 'anthropic_messages')}
          >
            Use Anthropic Messages route
          </button>
        </div>
      {/if}

      <SettingsField label="Model" for="llm-model">
        {#if availableModelsState.models.length > 0}
          <select id="llm-model" bind:value={llmModel}>
            <option value="">Default (inherit global{globalModel ? `: ${globalModel}` : ''})</option>
            {#each availableModelsState.models as model (model.id)}
              <option value={model.id}>{model.name || model.id}</option>
            {/each}
            {#if llmModel && !availableModelsState.models.some((m) => m.id === llmModel)}
              <option value={llmModel}>{llmModel} (custom)</option>
            {/if}
          </select>
          <input
            type="text"
            bind:value={llmModel}
            aria-label="Exact model ID"
            placeholder="…or type an exact model ID"
          />
        {:else}
          <input
            id="llm-model"
            type="text"
            bind:value={llmModel}
            placeholder={availableModelsState.loading
              ? 'Loading models… or type one (e.g. claude-opus-5)'
              : (globalModel ? `Default: ${globalModel}` : 'Leave empty for global default')}
          />
        {/if}
        {#if threadModelMeta && llmModel}
          <ModelMetaHint meta={threadModelMeta} />
        {/if}
        {#if backgroundRef}
          <div class="model-quickpick">
            <span class="quickpick-label">Quick pick:</span>
            <button type="button" class="chip-btn" onclick={applyBackgroundModel} data-tooltip={`Background model: ${backgroundRef}`}>Background</button>
          </div>
        {/if}
        {#snippet help()}
          {#if availableModelsState.loading}
            Fetching available models from {getEffectiveProvider()}…
          {:else if inheritsGlobalModel && globalModel}
            Inheriting the global default <strong>{globalModel}</strong>. Pick or type a model to override it for this thread only.
          {:else}
            Pick from the provider's list, or enter an exact model ID.
          {/if}
        {/snippet}
      </SettingsField>
    </SettingsSection>

    <SettingsSection title="Reasoning" description="Thinking before the answer, on models that support it.">
      <SettingsField
        label="Reasoning effort"
        for="llm-reasoning"
        hint="How hard the model thinks before answering. Off turns thinking off where the model allows it."
      >
        <select id="llm-reasoning" bind:value={() => reasoningChoice, setReasoningChoice}>
          <option value={REASONING_INHERIT}>Default (inherit global)</option>
          {#if reasoningChoice === REASONING_ON}
            <option value={REASONING_ON}>On (effort inherited)</option>
          {/if}
          {#if reasoningChoice === REASONING_FLAG_OFF}
            <option value={REASONING_FLAG_OFF}>Off unless a global effort is set</option>
          {/if}
          {#each REASONING_EFFORT_LEVELS as level (level)}
            {@const unsupported = effortOptionDisabled(level, effortSet, llmReasoningEffort)}
            <option value={level} disabled={unsupported}>
              {reasoningEffortLabel(level)}{unsupported ? ' (not supported)' : ''}
            </option>
          {/each}
        </select>
        {#if showEffortClampHint}
          <div class="effort-clamp-note">
            This model supports up to {reasoningEffortLabel(effortClampMax)}. Higher settings are reduced automatically.
          </div>
        {/if}
      </SettingsField>

      {#if showThinkingDisplay}
        <SettingsField label="Thinking display" for="llm-thinking-display" hint={THINKING_DISPLAY_HELP}>
          <select id="llm-thinking-display" bind:value={llmThinkingDisplay}>
            <option value={THINKING_DISPLAY_INHERIT}>Default (inherit global)</option>
            {#each THINKING_DISPLAY_OPTIONS as option (option.value)}
              <option value={option.value}>{option.label}</option>
            {/each}
          </select>
        </SettingsField>
      {/if}
    </SettingsSection>

    <SettingsSection
      title="Context window"
      description="Detected from the model. Override it only for a local server or proxy that does not report its window."
    >
      <SettingsField
        label="Context window tokens (NOT context compaction threshold)"
        for="llm-context-length"
        hint="Manual context window size for this thread. Leave blank to inherit."
      >
        <input id="llm-context-length" type="number" min="1000" max="2000000" step="1" bind:value={llmContextLength} placeholder="Inherit" />
      </SettingsField>

      {#if threadShowsOllamaNumCtx({
        provider: getEffectiveProvider(),
        overridesProvider: Boolean(threadDisplayProvider),
        threadBaseUrl: llmBaseUrl,
        globalBaseUrl: serverSettingsStore.baseUrl,
        value: llmOllamaNumCtx,
      })}
      <SettingsField
        label="Ollama num_ctx"
        for="llm-ollama-num-ctx"
        hint="Passed to Ollama as options.num_ctx for this thread. Leave blank to inherit."
      >
        <input id="llm-ollama-num-ctx" type="number" min="1000" max="2000000" step="1" bind:value={llmOllamaNumCtx} placeholder="Inherit" />
      </SettingsField>
      {/if}
    </SettingsSection>

    {#if supportsConnectionOverride() || supportsApiMode(getEffectiveProvider())}
      <SettingsSection title="Connection" description="Where this thread's requests are sent.">
        {#if supportsConnectionOverride()}
          <SettingsField
            label="API base URL"
            for="llm-base-url"
            hint="OpenAI-compatible endpoint override. Leave blank to inherit."
          >
            <input
              id="llm-base-url"
              type="text"
              bind:value={llmBaseUrl}
              placeholder={threadDisplayProvider === 'openai_custom' ? defaultCustomOpenAiBaseUrl(serverSettingsStore.baseUrl) : 'Provider default'}
            />
          </SettingsField>

          <SettingsField
            label="API key"
            for="llm-api-key"
            hint="Optional per-thread key, stored in the NymeriaOS data directory. Leave blank to inherit the global provider key."
          >
            <input
              id="llm-api-key"
              type="password"
              bind:value={llmApiKey}
              placeholder="Inherit"
              autocomplete="off"
            />
          </SettingsField>
        {/if}

        {#if supportsApiMode(getEffectiveProvider())}
          <SettingsField
            label="API mode"
            for="llm-openai-api-mode"
            hint="Responses API is the default for OpenAI-compatible reasoning models. Chat Completions remains a compatibility override."
          >
            <select id="llm-openai-api-mode" bind:value={llmOpenAiApiMode}>
              <option value="default">Default (inherit global)</option>
              <option value="responses">Responses API</option>
              <option value="chat_completions">Chat Completions</option>
            </select>
          </SettingsField>
        {/if}
      </SettingsSection>
    {/if}
  {:else if section === 'generation'}
    <SettingsSection title="Sampling" description="How varied the model's wording is.">
      <SettingsField
        label="Use model defaults"
        for="llm-use-defaults"
        hint="Let the provider apply the model's own defaults for temperature, top P and frequency penalty."
      >
        <select id="llm-use-defaults" bind:value={llmUseModelDefaults}>
          <option value="default">Default (inherit global)</option>
          <option value="true">On</option>
          <option value="false">Off</option>
        </select>
      </SettingsField>

      <SliderField
        id="llm-temp"
        label="Temperature"
        bind:value={() => toNumber(llmTemperature), (v) => (llmTemperature = toText(v))}
        min={0}
        max={2}
        step={0.1}
        format={(v) => v.toFixed(1)}
        nullable
        nullPosition={1}
        nullLabel="Inherit"
        disabled={llmUseModelDefaults === 'true'}
        hint="0 is deterministic, 2 is most varied."
      />
    </SettingsSection>
  {:else if section === 'context'}
    <SettingsSection title="Output limit" description="The most the model may write in one response.">
      <SettingsField
        label="Max output tokens"
        for="llm-max-tokens"
        hint="Leave blank to inherit."
      >
        <input id="llm-max-tokens" type="number" min="1" max="1000000" step="1" bind:value={llmMaxTokens} placeholder="Inherit" />
      </SettingsField>
    </SettingsSection>

    <SettingsSection title="Compaction" description="When this thread's history is summarized to stay inside the context window.">
      <SettingsField
        label="Compaction trigger"
        for="thread-compact-mode"
        hint={compactThresholdMode === 'percentage'
          ? "Triggers at a fraction of the model's context window."
          : compactThresholdMode === 'tokens'
            ? "Triggers at a fixed input-token count, clamped to the model's context window."
            : 'Uses the trigger set in global Settings.'}
      >
        <select id="thread-compact-mode" bind:value={compactThresholdMode}>
          <option value="default">Default (inherit global)</option>
          <option value="percentage">Percentage of context window</option>
          <option value="tokens">Absolute input-token count</option>
        </select>
      </SettingsField>

      {#if compactThresholdMode === 'percentage'}
        <SliderField
          id="thread-compact-pct"
          label="Compaction threshold"
          bind:value={() => toNumber(compactThresholdPct), (v) => (compactThresholdPct = toText(v))}
          min={0.05}
          max={0.95}
          step={0.01}
          format={(v) => `${Math.round(v * 100)}%`}
          nullable
          nullPosition={0.8}
          nullLabel="Inherit"
          hint="Context usage that triggers summarization."
        />
      {:else if compactThresholdMode === 'tokens'}
        <SettingsField
          label="Token threshold"
          for="thread-compact-tokens"
          hint="Input tokens in the latest provider response that trigger summarization. Leave blank to inherit."
        >
          <input id="thread-compact-tokens" type="number" min="1000" max="2000000" step="1000" bind:value={compactThresholdTokens} placeholder="Inherit" />
        </SettingsField>
      {/if}
    </SettingsSection>

    <SettingsSection
      title="Idle compaction"
      description="Summarize this thread in the background once it sits idle, while the provider's prompt cache is still warm, so the next message does not pay full uncached price for the whole context."
    >
      <SettingsField
        label="Compact when idle"
        for="thread-idle-compact"
        hint="Compact this thread once it sits idle at or above the size floor."
      >
        <select id="thread-idle-compact" bind:value={idleCompactEnabled}>
          <option value="default">Default (inherit global)</option>
          <option value="true">Enabled</option>
          <option value="false">Disabled</option>
        </select>
      </SettingsField>

      {#if idleCompactEnabled === 'true'}
        <SettingsField
          label="Idle delay (seconds)"
          for="thread-idle-compact-after"
          hint="Seconds since the last turn ended before the thread is compacted (30 to 3600). Leave blank to inherit."
        >
          <input id="thread-idle-compact-after" type="number" min="30" max="3600" step="10" bind:value={idleCompactAfterSeconds} placeholder="Inherit" />
        </SettingsField>

        <SettingsField
          label="Size floor"
          for="thread-idle-compact-min-mode"
          hint={idleCompactMinMode === 'percentage'
            ? 'Compacts only when the context has reached a share of the compaction trigger.'
            : idleCompactMinMode === 'tokens'
              ? 'Compacts only when the context holds at least a fixed number of tokens.'
              : 'Uses the floor set in global Settings.'}
        >
          <select id="thread-idle-compact-min-mode" bind:value={idleCompactMinMode}>
            <option value="default">Default (inherit global)</option>
            <option value="percentage">Percentage of compaction trigger</option>
            <option value="tokens">Absolute token count</option>
          </select>
        </SettingsField>

        {#if idleCompactMinMode === 'percentage'}
          <SliderField
            id="thread-idle-compact-min-pct"
            label="Percentage floor"
            bind:value={() => toNumber(idleCompactMinPct), (v) => (idleCompactMinPct = toText(v))}
            min={10}
            max={100}
            step={5}
            format={(v) => `${v}%`}
            nullable
            nullPosition={85}
            nullLabel="Inherit"
            hint="Share of the compaction trigger the context must reach."
          />
        {:else if idleCompactMinMode === 'tokens'}
          <SettingsField
            label="Token floor"
            for="thread-idle-compact-min-tokens"
            hint="Context size in tokens, capped at the compaction trigger. Leave blank to inherit."
          >
            <input id="thread-idle-compact-min-tokens" type="number" min="1000" max="2000000" step="1000" bind:value={idleCompactMinTokens} placeholder="Inherit" />
          </SettingsField>
        {/if}

        <SettingsField
          label="Cache-aware timing (experimental)"
          for="thread-idle-compact-cache-aware"
          hint={IDLE_COMPACT_CACHE_AWARE_HELP}
        >
          <select id="thread-idle-compact-cache-aware" bind:value={idleCompactCacheAware}>
            <option value="default">Default (inherit global)</option>
            <option value="true">Enabled</option>
            <option value="false">Disabled</option>
          </select>
        </SettingsField>
      {/if}
    </SettingsSection>

    <SettingsSection
      title="Images"
      description="How many images stay visible to the model at once. The newest are kept; older ones drop out of context but stay on disk, so the agent can view them again with file_read."
    >
      <SettingsField
        label="Max images in context"
        for="image-window-input"
        hint="Leave blank to keep up to the model's maximum. Lower it to cap image token cost."
        narrow
      >
        <input id="image-window-input" type="number" min="1" max="3000" step="1" bind:value={imageWindowSize} placeholder="Model maximum" />
      </SettingsField>
    </SettingsSection>
  {:else if section === 'fallback'}
    {@render fallbackBanner()}

    <SettingsSection
      title="Model-switch consent"
      description="Whether a model switch asks first on this thread. The fallback chain itself is set in global Settings."
    >
      <SettingsField
        label="Error fallback"
        for="llm-fallback-switch-mode"
        hint="When the main model exhausts its retries and the fallback chain takes over."
      >
        <select id="llm-fallback-switch-mode" bind:value={fallbackSwitchMode}>
          <option value="default">Default (inherit global)</option>
          <option value="auto">Swap silently</option>
          <option value="ask">Ask first</option>
        </select>
      </SettingsField>

      <SettingsField
        label="Refusal swap"
        for="llm-refusal-swap-mode"
        hint="When the model's safety classifier refuses a turn: a clean empty response, not an error, and often a false positive."
      >
        <select id="llm-refusal-swap-mode" bind:value={refusalSwapMode}>
          <option value="default">Default (inherit global)</option>
          <option value="ask">Ask first</option>
          <option value="auto">Swap silently</option>
          <option value="off">Off (rewind and explain)</option>
        </select>
      </SettingsField>
    </SettingsSection>
  {/if}
</div>

{#if showRouteWalkthrough}
  <Modal
    title={threadTitle ? `Route "${threadTitle}" via CLIProxy` : 'Route this thread via CLIProxy'}
    isOpen={routeModalOpen}
    onClose={() => (routeModalOpen = false)}
  >
    <!-- Modal unmounts its children on close, so the panel mounts fresh
         each time and the login flow's onDestroy dismisses an in-flight
         OAuth poller. -->
    <SubscriptionsPanel
      scope={{ kind: 'thread', threadId }}
      modelRoute={threadRoute}
      onRouteApplied={handleRouteApplied}
    />
  </Modal>
{/if}

<style>
  .tab-body {
    padding: var(--spacing-lg);
  }

  .route-notice {
    display: flex;
    align-items: center;
    gap: var(--spacing-xs);
    font-size: var(--font-size-xs);
    color: var(--success);
  }
  .route-notice.shown {
    margin-bottom: var(--spacing-md);
  }

  .active-fallback-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--spacing-sm);
    flex-wrap: wrap;
    margin-bottom: var(--spacing-md);
    padding: 8px 12px;
    border-radius: var(--radius-md);
    background: color-mix(in srgb, var(--bg-elevated) 88%, var(--warning, var(--accent-primary)));
    border: 1px solid var(--border-subtle);
  }

  .active-fallback-text {
    font-size: var(--font-size-sm);
    color: var(--text-secondary);
  }

  .revert-fallback-btn {
    padding: 5px 12px;
    border-radius: var(--radius-md);
    border: 1px solid var(--border-subtle);
    background: var(--bg-elevated);
    color: var(--text-primary);
    font-size: var(--font-size-xs);
    font-weight: 600;
    cursor: pointer;
    transition: background var(--transition-fast), border-color var(--transition-fast);
  }

  .revert-fallback-btn:hover:not(:disabled) {
    background: color-mix(in srgb, var(--bg-elevated) 80%, var(--accent-primary));
    border-color: var(--accent-primary);
  }

  .revert-fallback-btn:disabled {
    opacity: 0.55;
    cursor: default;
  }

  .revert-error {
    margin: 0 0 var(--spacing-md);
    font-size: var(--font-size-xs);
    color: var(--error, #e5484d);
  }

  .model-quickpick {
    display: flex;
    align-items: center;
    gap: var(--spacing-xs);
  }
  .quickpick-label {
    font-size: var(--font-size-xs);
    color: var(--text-muted);
  }

  /* Small inline action (quick pick, route nudge). */
  .chip-btn {
    padding: var(--spacing-xs) var(--spacing-sm);
    font-size: var(--font-size-xs);
    color: var(--text-primary);
    background: var(--bg-elevated-2);
    border: 1px solid var(--border-default);
    border-radius: var(--radius-sm);
    cursor: pointer;
    transition: border-color var(--transition-fast);
  }
  .chip-btn:hover {
    border-color: var(--accent-primary);
  }

  .route-nudge {
    max-width: 720px;
    margin-bottom: var(--spacing-md);
    padding: var(--spacing-sm) var(--spacing-md);
    border: 1px solid var(--error);
    border-radius: var(--radius-sm);
    background: rgba(var(--error-rgb), 0.08);
  }
  .route-nudge-text {
    margin: 0 0 var(--spacing-sm) 0;
    font-size: var(--font-size-xs);
    color: var(--text-primary);
    line-height: 1.45;
  }

  .effort-clamp-note {
    padding: var(--spacing-sm) var(--spacing-md);
    border: 1px solid var(--warning);
    border-radius: var(--radius-sm);
    background: rgba(var(--warning-rgb), 0.08);
    font-size: var(--font-size-xs);
    color: var(--text-primary);
    line-height: 1.45;
  }
</style>
