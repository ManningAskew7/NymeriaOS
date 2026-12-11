<script lang="ts">
  import { modelsStore } from '$lib/stores/models.svelte';
  import type { AvailableModelsState } from '$lib/stores/availableModels.svelte';
  import type { LLMProvider, LLMProviderSpec, OpenAIApiMode, ProviderRoute } from '$lib/types';
  import { modelOptions } from '$lib/utils/modelOptions';
  import {
    DEFAULT_OPENAI_CLIPROXY_BASE_URL,
    type SettingsDisplayProvider,
  } from '$lib/utils/providerMapping';
  import {
    coerceProviderRoute,
    hasRouteChoice,
    providerRouteLabel,
    supportedRoutesForProvider,
  } from '$lib/utils/providerRoutes';
  import {
    REASONING_DEFAULT,
    REASONING_EFFORT_LEVELS,
    REASONING_ON,
    THINKING_DISPLAY_HELP,
    THINKING_DISPLAY_OPTIONS,
    effortExceedsModelMax,
    effortOptionDisabled,
    globalReasoningChoice,
    globalReasoningFields,
    modelSupportsThinkingUpdates,
    reasoningEffortLabel,
    supportedEffortSet,
    type ThinkingDisplayMode,
  } from '$lib/utils/reasoningEffort';
  import { IDLE_COMPACT_CACHE_AWARE_HELP } from '$lib/utils/idleCompaction';
  import { showsOllamaNumCtx, type ModelSection } from '$lib/utils/settingsLayout';
  import Icon from './Icon.svelte';
  import ModelMetaHint from './ModelMetaHint.svelte';
  import ProviderSelect, { type ProviderSelectGroup } from './ProviderSelect.svelte';
  import SettingsField from './SettingsField.svelte';
  import SettingsSection from './SettingsSection.svelte';
  import SliderField from './SliderField.svelte';
  import ToggleField from './ToggleField.svelte';

  /**
   * The global (server-wide) Model pages of the Settings panel. One component
   * renders whichever of the four shared pages is active; the per-thread
   * counterpart is `threads/ModelConfigTab.svelte`. Both follow the page and
   * section order in `utils/settingsLayout.ts`: keep them in step.
   *
   * State lives in the host panel (it owns load, save and dirty tracking);
   * every field here is a two-way binding onto it.
   */
  interface Props {
    section: ModelSection;
    // Model page
    displayProvider: SettingsDisplayProvider;
    llmProviderRoute: ProviderRoute | null;
    llmModel: string;
    llmExtendedThinking: boolean;
    llmReasoningEffort: string | null;
    llmThinkingDisplay: ThinkingDisplayMode;
    llmContextLength: number | null | undefined;
    llmOllamaNumCtx: number | null | undefined;
    llmBaseUrl: string;
    openaiApiMode: OpenAIApiMode;
    llmBackgroundModel: string;
    llmBackgroundBaseUrl: string;
    // Generation page
    llmMaxTokens: number | null;
    llmUseModelDefaults: boolean;
    llmTemperature: number;
    llmTopP: number | null;
    llmTopK: number | null;
    llmFrequencyPenalty: number | null;
    llmPresencePenalty: number | null;
    // Context page
    contextManagement: string;
    compactThresholdMode: 'percentage' | 'tokens';
    compactThreshold: number;
    compactThresholdTokens: number | null;
    slidingWindowCycles: number;
    idleCompactEnabled: boolean;
    idleCompactAfterSeconds: number | null;
    idleCompactMinMode: 'tokens' | 'percentage';
    idleCompactMinTokens: number | null;
    idleCompactMinPct: number;
    idleCompactCacheAware: boolean;
    // Other models page
    llmFallbackModels: string;
    llmFallbackHoldSeconds: number;
    llmFallbackSwitchMode: 'auto' | 'ask';
    llmRefusalSwapMode: 'off' | 'ask' | 'auto';
    llmFallbackPromptTimeoutSeconds: number;
    // Read-only context from the host
    /** The backend provider `displayProvider` resolves to. */
    llmProvider: LLMProvider;
    providerCatalog: LLMProviderSpec[];
    providerGroups: ProviderSelectGroup[];
    availableModels: AvailableModelsState;
    onOpenProviders: () => void;
  }

  let {
    section,
    displayProvider = $bindable(),
    llmProviderRoute = $bindable(),
    llmModel = $bindable(),
    llmExtendedThinking = $bindable(),
    llmReasoningEffort = $bindable(),
    llmThinkingDisplay = $bindable(),
    llmContextLength = $bindable(),
    llmOllamaNumCtx = $bindable(),
    llmBaseUrl = $bindable(),
    openaiApiMode = $bindable(),
    llmBackgroundModel = $bindable(),
    llmBackgroundBaseUrl = $bindable(),
    llmMaxTokens = $bindable(),
    llmUseModelDefaults = $bindable(),
    llmTemperature = $bindable(),
    llmTopP = $bindable(),
    llmTopK = $bindable(),
    llmFrequencyPenalty = $bindable(),
    llmPresencePenalty = $bindable(),
    contextManagement = $bindable(),
    compactThresholdMode = $bindable(),
    compactThreshold = $bindable(),
    compactThresholdTokens = $bindable(),
    slidingWindowCycles = $bindable(),
    idleCompactEnabled = $bindable(),
    idleCompactAfterSeconds = $bindable(),
    idleCompactMinMode = $bindable(),
    idleCompactMinTokens = $bindable(),
    idleCompactMinPct = $bindable(),
    idleCompactCacheAware = $bindable(),
    llmFallbackModels = $bindable(),
    llmFallbackHoldSeconds = $bindable(),
    llmFallbackSwitchMode = $bindable(),
    llmRefusalSwapMode = $bindable(),
    llmFallbackPromptTimeoutSeconds = $bindable(),
    llmProvider,
    providerCatalog,
    providerGroups,
    availableModels,
    onOpenProviders,
  }: Props = $props();

  let showModelHelp = $state(false);

  // Model metadata for the current model id. Every provider's /models listing
  // is merged into the store by the picker, so this works beyond OpenRouter.
  const modelMeta = $derived(modelsStore.getById(llmModel));
  const effortSet = $derived(supportedEffortSet(modelMeta?.supported_reasoning_efforts));
  const reasoningChoice = $derived(globalReasoningChoice(llmExtendedThinking, llmReasoningEffort));

  function setReasoningChoice(choice: string) {
    const fields = globalReasoningFields(choice);
    llmExtendedThinking = fields.thinking;
    llmReasoningEffort = fields.effort;
  }

  // Offered only where the selected model can serve "updates" on this
  // provider's route, per the provider's own model listing. Hidden, not
  // disabled, elsewhere; a hidden value is still saved back unchanged.
  const showThinkingDisplay = $derived(
    modelSupportsThinkingUpdates(availableModels.models, llmModel)
  );
  const staticModelOptions = $derived(modelOptions[llmProvider] ?? []);

  const showProviderRoute = $derived(hasRouteChoice(llmProvider, providerCatalog));

  // The Responses / Chat Completions choice only exists on OpenAI-compatible
  // surfaces.
  const showApiMode = $derived.by(() => {
    if (!llmProvider || llmProvider === 'anthropic' || llmProvider === 'bedrock') return false;
    if (hasRouteChoice(llmProvider, providerCatalog)) {
      return coerceProviderRoute(llmProvider, providerCatalog, llmProviderRoute) === 'openai_compat';
    }
    return llmProvider !== 'google' && llmProvider !== 'ollama';
  });

  const percent = (value: number) => `${Math.round(value * 100)}%`;
</script>

{#if section === 'provider'}
  <SettingsSection title="Model" description="The provider and model every thread uses unless it overrides them.">
    <SettingsField label="Provider" for="llm-provider">
      <ProviderSelect id="llm-provider" bind:value={displayProvider} groups={providerGroups} />
      {#snippet help()}
        {#if displayProvider === 'anthropic_proxy'}
          Routes through CLIProxy using your Claude subscription.
        {:else if displayProvider === 'anthropic_direct'}
          Direct Anthropic API, pay per token.
        {:else if displayProvider === 'local_openai'}
          Local OpenAI-compatible server (llama.cpp llama-server, LM Studio). Its address is under Connection below.
        {:else if displayProvider === 'openai_custom'}
          OpenAI-compatible endpoint. Its address is under Connection below.
        {:else}
          Pay per token with this provider's API key.
        {/if}
        <button type="button" class="link-btn" onclick={onOpenProviders}>
          Logins and keys are set up under Providers.
        </button>
      {/snippet}
    </SettingsField>

    {#if showProviderRoute}
      <SettingsField
        label="Provider route"
        for="llm-provider-route"
        hint={llmProviderRoute === 'openai_compat'
          ? "Uses the provider's OpenAI-compatible API surface."
          : 'Uses the dedicated LangChain provider package when available.'}
      >
        <select id="llm-provider-route" bind:value={llmProviderRoute}>
          {#each supportedRoutesForProvider(llmProvider, providerCatalog) as route (route)}
            <option value={route}>{providerRouteLabel(route)}</option>
          {/each}
        </select>
      </SettingsField>
    {/if}

    <SettingsField label="Model" for="llm-model">
      {#if availableModels.models.length > 0}
        <select id="llm-model" bind:value={llmModel}>
          {#each availableModels.models as model (model.id)}
            <option value={model.id}>{model.name || model.id}</option>
          {/each}
          {#if llmModel && !availableModels.models.some((m) => m.id === llmModel)}
            <option value={llmModel}>{llmModel} (custom)</option>
          {/if}
        </select>
      {:else if availableModels.loading}
        <select id="llm-model" disabled>
          <option>Loading models…</option>
        </select>
      {:else}
        <select id="llm-model" bind:value={llmModel}>
          {#if staticModelOptions.length > 0}
            {#each staticModelOptions as model (model.value)}
              <option value={model.value}>{model.label}</option>
            {/each}
          {:else}
            <option value={llmModel}>{llmModel || 'Type a model ID below'}</option>
          {/if}
        </select>
      {/if}
      <div class="model-custom-row">
        <input
          class="sf-input"
          type="text"
          bind:value={llmModel}
          aria-label="Exact model ID"
          placeholder={displayProvider === 'local_openai'
            ? 'Local model alias (e.g. local-llm)'
            : llmProvider === 'openrouter'
              ? 'e.g. meta-llama/llama-4-scout'
              : '…or type an exact model ID'}
        />
        <button
          type="button"
          class="info-btn"
          data-tooltip="How to use a custom model"
          aria-label="How to use a custom model"
          aria-expanded={showModelHelp}
          onclick={() => (showModelHelp = !showModelHelp)}
        >
          <Icon name="info" size={14} />
        </button>
      </div>
      {#if showModelHelp}
        <div class="model-help-box">
          <strong>Using a custom model</strong>
          {#if llmProvider === 'openrouter'}
            <ol>
              <li>Go to <a href="https://openrouter.ai/models" target="_blank" rel="noopener">openrouter.ai/models</a></li>
              <li>Find the model you want and open its page</li>
              <li>Copy the model ID (e.g. <code>meta-llama/llama-4-scout</code>)</li>
              <li>Paste it into the text field above</li>
            </ol>
          {:else}
            <ol>
              <li>Find the model name in your provider's documentation</li>
              <li>Enter the exact model identifier in the text field above</li>
            </ol>
          {/if}
        </div>
      {/if}
      {#if modelMeta}
        <ModelMetaHint meta={modelMeta} />
      {/if}
      {#snippet help()}
        {#if availableModels.loading}
          Fetching available models…
        {:else if displayProvider === 'local_openai'}
          Enter the model alias your local server reports (the <code>--alias</code> flag value, or the model file basename).
        {:else if availableModels.models.length > 0}
          {availableModels.models.length} models available from the provider. You can also enter an exact model ID.
        {:else}
          Pick from the list, or enter an exact model ID.
        {/if}
      {/snippet}
    </SettingsField>
  </SettingsSection>

  <SettingsSection title="Reasoning" description="Thinking before the answer, on models that support it.">
    <SettingsField
      label="Reasoning effort"
      for="llm-reasoning"
      hint="How hard the model thinks before answering. Off turns thinking off where the model allows it; Model default sends no preference."
    >
      <select id="llm-reasoning" bind:value={() => reasoningChoice, setReasoningChoice}>
        <option value={REASONING_DEFAULT}>Model default</option>
        {#if reasoningChoice === REASONING_ON}
          <option value={REASONING_ON}>On (model picks the effort)</option>
        {/if}
        {#each REASONING_EFFORT_LEVELS as level (level)}
          {@const unsupported = effortOptionDisabled(level, effortSet, llmReasoningEffort)}
          <option value={level} disabled={unsupported}>
            {reasoningEffortLabel(level)}{unsupported ? ' (not supported)' : ''}
          </option>
        {/each}
      </select>
      {#if effortExceedsModelMax(llmReasoningEffort, modelMeta?.max_reasoning_effort)}
        <div class="effort-clamp-note">
          This model supports up to {reasoningEffortLabel(modelMeta?.max_reasoning_effort ?? '')}. Higher settings are reduced automatically.
        </div>
      {/if}
    </SettingsField>

    {#if showThinkingDisplay}
      <SettingsField label="Thinking display" for="llm-thinking-display" hint={THINKING_DISPLAY_HELP}>
        <select id="llm-thinking-display" bind:value={llmThinkingDisplay}>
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
      hint="Manual context window size. Leave blank to auto-detect."
    >
      <input
        id="llm-context-length"
        type="number"
        min="1000"
        max="2000000"
        step="1"
        bind:value={llmContextLength}
        placeholder="Auto-detect"
      />
    </SettingsField>

    {#if showsOllamaNumCtx(llmProvider, displayProvider, llmOllamaNumCtx)}
    <SettingsField
      label="Ollama num_ctx"
      for="llm-ollama-num-ctx"
      hint="Passed to Ollama as options.num_ctx. Leave blank unless you need a VRAM cap."
    >
      <input
        id="llm-ollama-num-ctx"
        type="number"
        min="1000"
        max="2000000"
        step="1"
        bind:value={llmOllamaNumCtx}
        placeholder="Auto-detect"
      />
    </SettingsField>
    {/if}
  </SettingsSection>

  <SettingsSection title="Connection" description="Where requests for the main model are sent.">
    <SettingsField label="API base URL" for="llm-base-url">
      <input
        id="llm-base-url"
        type="text"
        bind:value={llmBaseUrl}
        placeholder={displayProvider === 'openai_custom' ? DEFAULT_OPENAI_CLIPROXY_BASE_URL : "Provider default"}
      />
      {#snippet help()}
        Filled in for you when a route is set up under Providers. Leave blank for the provider's own address.
      {/snippet}
    </SettingsField>

    {#if showApiMode}
      <SettingsField
        label="API mode"
        for="openai-api-mode"
        hint="Responses API is the default for OpenAI reasoning models, CLIProxy Codex OAuth and OpenRouter beta."
      >
        <select id="openai-api-mode" bind:value={openaiApiMode}>
          <option value="responses">Responses API</option>
          <option value="chat_completions">Chat Completions (not recommended with reasoning)</option>
        </select>
      </SettingsField>
    {/if}
  </SettingsSection>
{:else if section === 'generation'}
  <SettingsSection title="Sampling" description="How varied the model's wording is.">
    <ToggleField id="llm-use-model-defaults" label="Use model defaults" bind:checked={llmUseModelDefaults}>
      {#snippet help()}
        Let the provider apply the model's own defaults for temperature, top P and frequency penalty.
        {#if llmUseModelDefaults && modelMeta?.default_temperature != null}
          This model: temperature {modelMeta.default_temperature}{#if modelMeta.default_top_p != null}, top P {modelMeta.default_top_p}{/if}{#if modelMeta.default_frequency_penalty != null}, frequency penalty {modelMeta.default_frequency_penalty}{/if}.
        {/if}
      {/snippet}
    </ToggleField>

    <SliderField
      id="llm-temperature"
      label="Temperature"
      bind:value={llmTemperature}
      min={0}
      max={2}
      step={0.1}
      format={(v) => v.toFixed(1)}
      disabled={llmUseModelDefaults}
      hint="0 is deterministic, 2 is most varied."
    />

    <SliderField
      id="llm-top-p"
      label="Top P"
      bind:value={llmTopP}
      min={0}
      max={1}
      step={0.05}
      format={(v) => v.toFixed(2)}
      nullable
      nullPosition={1}
      disabled={llmUseModelDefaults}
      hint="Nucleus sampling threshold."
    />

    <SettingsField label="Top K" for="llm-top-k" hint="Sample from the K most likely tokens (1 to 100).">
      <input id="llm-top-k" type="number" min="1" max="100" placeholder="Default" bind:value={llmTopK} />
    </SettingsField>

    <SliderField
      id="llm-freq-penalty"
      label="Frequency penalty"
      bind:value={llmFrequencyPenalty}
      min={-2}
      max={2}
      step={0.1}
      format={(v) => v.toFixed(1)}
      nullable
      nullPosition={0}
      disabled={llmUseModelDefaults}
      hint="Reduce repetition of token sequences."
    />

    <SliderField
      id="llm-pres-penalty"
      label="Presence penalty"
      bind:value={llmPresencePenalty}
      min={-2}
      max={2}
      step={0.1}
      format={(v) => v.toFixed(1)}
      nullable
      nullPosition={0}
      disabled={llmUseModelDefaults}
      hint="Encourage new topics."
    />
  </SettingsSection>
{:else if section === 'context'}
  <SettingsSection title="Output limit" description="The most the model may write in one response.">
    <SettingsField
      label="Max output tokens"
      for="llm-max-tokens"
      hint="Leave blank for the model's own limit."
    >
      <input
        id="llm-max-tokens"
        type="number"
        min="1"
        max="1000000"
        step="1"
        placeholder="Model limit"
        bind:value={llmMaxTokens}
      />
    </SettingsField>
  </SettingsSection>

  <SettingsSection title="Compaction" description="How a long conversation is kept inside the model's context window.">
    <SettingsField
      label="Compaction strategy"
      for="context-management"
      hint={contextManagement === 'auto_compact'
        ? 'Summarizes older messages when the context gets large.'
        : contextManagement === 'sliding_window'
          ? 'Keeps only the most recent conversation cycles.'
          : 'No context management: history grows unbounded.'}
    >
      <select id="context-management" bind:value={contextManagement}>
        <option value="auto_compact">Auto-compact (default)</option>
        <option value="sliding_window">Sliding window</option>
        <option value="none">None</option>
      </select>
    </SettingsField>

    {#if contextManagement === 'auto_compact'}
      <SettingsField
        label="Compaction trigger"
        for="compact-threshold-mode"
        hint={compactThresholdMode === 'percentage'
          ? "Triggers at a fraction of the model's context window."
          : "Triggers at a fixed input-token count whatever the model, clamped to its context window."}
      >
        <select id="compact-threshold-mode" bind:value={compactThresholdMode}>
          <option value="percentage">Percentage of context window</option>
          <option value="tokens">Absolute input-token count</option>
        </select>
      </SettingsField>

      {#if compactThresholdMode === 'percentage'}
        <SliderField
          id="compact-threshold"
          label="Compaction threshold"
          bind:value={compactThreshold}
          min={0.05}
          max={0.95}
          step={0.01}
          format={percent}
          hint="Context usage that triggers summarization."
        />
      {:else}
        <SettingsField
          label="Token threshold"
          for="compact-threshold-tokens"
          hint="Input tokens in the latest provider response that trigger summarization (1,000 to 2,000,000)."
        >
          <input
            id="compact-threshold-tokens"
            type="number"
            min="1000"
            max="2000000"
            step="1000"
            bind:value={compactThresholdTokens}
          />
        </SettingsField>
      {/if}
    {:else if contextManagement === 'sliding_window'}
      <SliderField
        id="context-cycles"
        label="Cycles kept"
        bind:value={slidingWindowCycles}
        min={1}
        max={20}
        step={1}
        hint="Number of conversation cycles to keep in context."
      />
    {/if}
  </SettingsSection>

  {#if contextManagement === 'auto_compact'}
    <SettingsSection
      title="Idle compaction"
      description="Summarize a thread in the background once it sits idle, while the provider's prompt cache is still warm, so the next message does not pay full uncached price for the whole context. Threads can override this."
    >
      <ToggleField
        id="idle-compact-enabled"
        label="Compact when idle"
        bind:checked={idleCompactEnabled}
        hint="Compact a thread once it sits idle at or above the size floor."
      />

      {#if idleCompactEnabled}
        <SettingsField
          label="Idle delay (seconds)"
          for="idle-compact-after"
          hint="Seconds since the last turn ended before the thread is compacted (30 to 3600)."
        >
          <input
            id="idle-compact-after"
            type="number"
            min="30"
            max="3600"
            step="10"
            bind:value={idleCompactAfterSeconds}
          />
        </SettingsField>

        <SettingsField
          label="Size floor"
          for="idle-compact-min-mode"
          hint={idleCompactMinMode === 'percentage'
            ? 'Compacts only when the context has reached a share of the compaction trigger.'
            : 'Compacts only when the context holds at least a fixed number of tokens.'}
        >
          <select id="idle-compact-min-mode" bind:value={idleCompactMinMode}>
            <option value="percentage">Percentage of compaction trigger</option>
            <option value="tokens">Absolute token count</option>
          </select>
        </SettingsField>

        {#if idleCompactMinMode === 'percentage'}
          <SliderField
            id="idle-compact-min-pct"
            label="Percentage floor"
            bind:value={idleCompactMinPct}
            min={10}
            max={100}
            step={5}
            format={(v) => `${v}%`}
            hint="Share of the compaction trigger the context must reach."
          />
        {:else}
          <SettingsField
            label="Token floor"
            for="idle-compact-min-tokens"
            hint="Context size in tokens (1,000 to 2,000,000), capped at the compaction trigger."
          >
            <input
              id="idle-compact-min-tokens"
              type="number"
              min="1000"
              max="2000000"
              step="1000"
              bind:value={idleCompactMinTokens}
            />
          </SettingsField>
        {/if}

        <ToggleField
          id="idle-compact-cache-aware"
          label="Cache-aware timing (experimental)"
          bind:checked={idleCompactCacheAware}
          hint={IDLE_COMPACT_CACHE_AWARE_HELP}
        />
      {/if}
    </SettingsSection>
  {/if}
{:else if section === 'fallback'}
  <SettingsSection
    title="Fallback chain"
    description="Models tried in order when the main model exhausts its retries."
  >
    <SettingsField label="Fallback chain" for="llm-fallback-models">
      <textarea
        id="llm-fallback-models"
        rows="3"
        bind:value={llmFallbackModels}
        placeholder="None (e.g. openai:gpt-4o-mini, anthropic:claude-haiku-4-5-20251001)"
      ></textarea>
      {#snippet help()}
        One entry per line or comma-separated. An entry is a model id, or
        <code>provider:model</code> to use a different provider with its own credentials.
      {/snippet}
    </SettingsField>

    <SettingsField
      label="Fallback hold (seconds)"
      for="llm-fallback-hold"
      hint="How long an activated fallback stays pinned to a thread after the main model recovers. 0 disables the timed hold."
    >
      <input id="llm-fallback-hold" type="number" min="0" max="604800" bind:value={llmFallbackHoldSeconds} />
    </SettingsField>
  </SettingsSection>

  <SettingsSection
    title="Model-switch consent"
    description="Whether a model switch asks first. On a watched interactive turn an in-chat card offers the swap; autonomous and bot turns always swap silently."
  >
    <SettingsField
      label="Error fallback"
      for="llm-fallback-switch-mode"
      hint="When the main model exhausts its retries and the fallback chain takes over."
    >
      <select id="llm-fallback-switch-mode" bind:value={llmFallbackSwitchMode}>
        <option value="auto">Swap silently (default)</option>
        <option value="ask">Ask first</option>
      </select>
    </SettingsField>

    <SettingsField
      label="Refusal swap"
      for="llm-refusal-swap-mode"
      hint="When the model's safety classifier refuses a turn: a clean empty response, not an error, and often a false positive. Swapping retries the turn on the fallback model."
    >
      <select id="llm-refusal-swap-mode" bind:value={llmRefusalSwapMode}>
        <option value="ask">Ask first (default)</option>
        <option value="auto">Swap silently</option>
        <option value="off">Off (rewind and explain)</option>
      </select>
    </SettingsField>

    <SettingsField
      label="Consent prompt timeout (seconds)"
      for="llm-fallback-prompt-timeout"
      hint="How long the in-chat card waits for an answer before swapping on its own."
    >
      <input
        id="llm-fallback-prompt-timeout"
        type="number"
        min="10"
        max="600"
        bind:value={llmFallbackPromptTimeoutSeconds}
      />
    </SettingsField>
  </SettingsSection>

  <SettingsSection
    title="Background model"
    description="Optional cheap or local model for utility work (extraction, attachment reading, thread titles, workflow LLM steps) and background sub-agents."
  >
    <SettingsField label="Background model" for="llm-background-model">
      <input
        id="llm-background-model"
        type="text"
        bind:value={llmBackgroundModel}
        placeholder="Off (e.g. claude-haiku-4-5 or ollama:qwen3:8b)"
      />
      {#snippet help()}
        A model id, or <code>provider:model</code> to use a different provider with its own credentials.
        Leave blank to turn those features off. Also settable from chat with
        <code>/background set &lt;model&gt;</code>, and offered as a quick pick on each thread's Model page.
      {/snippet}
    </SettingsField>

    <SettingsField
      label="Background base URL"
      for="llm-background-base-url"
      hint="Point the background model at a local server or CLIProxy independently of the main provider. Leave blank to inherit the provider's base URL."
    >
      <input
        id="llm-background-base-url"
        type="text"
        bind:value={llmBackgroundBaseUrl}
        placeholder="Inherit (e.g. http://host.docker.internal:1234/v1)"
      />
    </SettingsField>
  </SettingsSection>
{/if}

<style>
  .link-btn {
    padding: 0;
    border: none;
    background: none;
    font: inherit;
    color: var(--accent-primary);
    cursor: pointer;
  }
  .link-btn:hover {
    text-decoration: underline;
  }

  .model-custom-row {
    display: flex;
    align-items: center;
    gap: var(--spacing-sm);
  }

  .info-btn {
    flex-shrink: 0;
    display: flex;
    align-items: center;
    justify-content: center;
    width: 32px;
    height: 32px;
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-md);
    background: var(--bg-elevated-2);
    color: var(--text-muted);
    transition: background var(--transition-fast), color var(--transition-fast);
  }
  .info-btn:hover {
    background: var(--bg-hover);
    color: var(--text-primary);
  }

  .model-help-box {
    padding: var(--spacing-sm) var(--spacing-md);
    background: var(--bg-elevated-2);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-md);
    font-size: var(--font-size-xs);
    color: var(--text-secondary);
    line-height: 1.5;
  }
  .model-help-box strong {
    color: var(--text-primary);
  }
  .model-help-box ol {
    margin: var(--spacing-xs) 0 0;
    padding-left: var(--spacing-lg);
  }
  .model-help-box a {
    color: var(--accent-primary);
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
