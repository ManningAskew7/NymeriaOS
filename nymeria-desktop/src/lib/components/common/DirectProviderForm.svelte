<script lang="ts">
  import { onMount } from 'svelte';
  import { api } from '$lib/services/api.svelte';
  import { humanizeErrorText } from '$lib/services/api/humanizeError';
  import type { AvailableModel, LLMProviderSpec, OpenAIApiMode } from '$lib/types';
  import { modelOptions } from '$lib/utils/modelOptions';
  import {
    CUSTOM_ENDPOINT_ID,
    directDefaultApiMode,
    directPrefill,
    directSaveUpdate,
    directTestRequest,
    endpointOptions,
    keyProviderGroups,
    planDirectConnection,
    type ActiveRoute,
    type DirectMode,
  } from '$lib/utils/providerConnect';
  import Button from './Button.svelte';
  import Icon from './Icon.svelte';
  import ProviderSelect from './ProviderSelect.svelte';
  import SettingsField from './SettingsField.svelte';

  /**
   * One inline form for a connection that needs no guiding: an API key
   * (`mode="key"`) or a local or custom endpoint (`mode="endpoint"`). Test
   * sends one tiny request with exactly the values on screen; Save and use is
   * only offered for values that just passed it, because a wrong key or
   * address here stops every chat.
   */
  interface Props {
    mode: DirectMode;
    providerCatalog: LLMProviderSpec[];
    /** The global route in use; prefills the form that owns it. */
    activeRoute: ActiveRoute | null;
    /** The saved API mode, used when the form is prefilled from the route in use. */
    savedApiMode?: OpenAIApiMode | null;
    onSaved: () => void | Promise<void>;
  }

  let { mode, providerCatalog, activeRoute, savedApiMode = null, onSaved }: Props = $props();

  // One-time seed: the form keeps what the user typed when settings reload
  // after a save.
  // svelte-ignore state_referenced_locally
  const prefill = directPrefill(mode, activeRoute);
  // svelte-ignore state_referenced_locally
  const startProvider = prefill?.providerId ?? (mode === 'key' ? 'anthropic' : 'ollama');

  let providerId = $state(startProvider);
  let model = $state(prefill?.model ?? '');
  let modelTouched = $state(Boolean(prefill?.model));
  let apiKey = $state('');
  let baseUrl = $state(prefill?.baseUrl ?? '');
  // svelte-ignore state_referenced_locally
  let apiMode = $state<OpenAIApiMode>(
    (prefill && savedApiMode) ||
      directDefaultApiMode(
        startProvider,
        startProvider === CUSTOM_ENDPOINT_ID ? null : specFor(startProvider)
      )
  );
  let showOverride = $state(Boolean(prefill?.baseUrl));

  type TestStatus = 'idle' | 'testing' | 'success' | 'error';
  let testStatus = $state<TestStatus>('idle');
  let testMessage = $state('');
  let lastGoodSignature = $state('');
  let saveStatus = $state<'idle' | 'saving' | 'success' | 'error'>('idle');
  let saveMessage = $state('');
  let liveModels = $state<AvailableModel[]>([]);

  const uid = $derived(`direct-${mode}`);
  const isCustom = $derived(providerId === CUSTOM_ENDPOINT_ID);

  function specFor(id: string): LLMProviderSpec | null {
    const target = (id || '').trim().toLowerCase();
    return (
      providerCatalog.find((s) => s.id === target || (s.aliases ?? []).includes(target)) ?? null
    );
  }
  const spec = $derived(isCustom ? null : specFor(providerId));

  const plan = $derived(
    planDirectConnection({ mode, providerId, spec, model, apiKey, baseUrl, apiMode })
  );
  const testIsCurrent = $derived(
    testStatus === 'success' && lastGoodSignature.length > 0 && lastGoodSignature === plan.signature
  );

  const keyGroups = $derived(keyProviderGroups(providerCatalog));
  const endpoints = $derived(endpointOptions(providerCatalog));

  // Suggestions under the model box: the live list where the backend can
  // already reach the provider, else the static presets.
  const modelSuggestions = $derived.by(() => {
    if (liveModels.length > 0) return liveModels.map((m) => ({ value: m.id, label: m.name || m.id }));
    // A custom endpoint saves as `openai`, but OpenAI's own model ids are
    // not its models.
    if (isCustom) return [];
    return modelOptions[plan.provider] ?? [];
  });

  function defaultModelFor(id: string): string {
    if (id === CUSTOM_ENDPOINT_ID) return '';
    return specFor(id)?.default_model ?? modelOptions[id]?.[0]?.value ?? '';
  }

  // The registry can arrive after this form mounts; seed the starting model
  // from it once, unless the user or the prefill already chose one.
  $effect(() => {
    if (providerCatalog.length > 0 && !modelTouched && !model) {
      model = defaultModelFor(providerId);
    }
  });

  onMount(() => {
    void loadModels();
  });

  function resetVerification() {
    testStatus = 'idle';
    testMessage = '';
    saveStatus = 'idle';
    saveMessage = '';
    lastGoodSignature = '';
  }

  function pickProvider(next: string) {
    if (next === providerId) return;
    providerId = next;
    // A key or address typed for one provider must not ride into another.
    apiKey = '';
    baseUrl = '';
    showOverride = false;
    modelTouched = false;
    model = defaultModelFor(next);
    apiMode = directDefaultApiMode(next, next === CUSTOM_ENDPOINT_ID ? null : specFor(next));
    resetVerification();
    void loadModels();
  }

  // Uses the backend's stored credentials, so before a first save it only
  // resolves for keyless servers; [] keeps the box free-text.
  async function loadModels() {
    const current = plan;
    liveModels = [];
    if (current.baseUrlRequired && !current.baseUrl) return;
    const models = await api.getAvailableModels(current.provider, current.baseUrl || undefined);
    if (plan.provider === current.provider && plan.baseUrl === current.baseUrl) liveModels = models;
  }

  async function handleTest() {
    if (!plan.canTest) return;
    const tested = plan;
    testStatus = 'testing';
    testMessage = '';
    saveStatus = 'idle';
    saveMessage = '';
    lastGoodSignature = '';
    try {
      const result = await api.testLLMProviderConfig(directTestRequest(tested));
      if (result.ok) {
        testStatus = 'success';
        testMessage = result.message || 'The provider answered.';
        lastGoodSignature = tested.signature;
      } else {
        testStatus = 'error';
        testMessage = result.message || 'The provider test failed.';
      }
    } catch (e) {
      testStatus = 'error';
      testMessage = humanizeErrorText(e, { action: 'test', resource: 'the provider' });
    }
  }

  async function handleSave() {
    if (!testIsCurrent) return;
    saveStatus = 'saving';
    saveMessage = '';
    try {
      const result = await api.updateServerSettings(directSaveUpdate(plan));
      saveStatus = 'success';
      saveMessage = result.restart_required
        ? 'Saved. Restart the backend for every change to take effect.'
        : 'Saved. Chats without their own model now use this.';
      apiKey = '';
      await onSaved();
    } catch (e) {
      saveStatus = 'error';
      saveMessage = humanizeErrorText(e, { action: 'save', resource: 'the provider settings' });
    }
  }
</script>

<div class="direct-form">
  {#if mode === 'key'}
    <SettingsField label="Provider" for="{uid}-provider">
      <ProviderSelect
        id="{uid}-provider"
        bind:value={() => providerId, pickProvider}
        groups={keyGroups}
        ariaLabel="Provider"
      />
      {#snippet help()}
        {#if spec?.signup_url}
          <a href={spec.signup_url} target="_blank" rel="noreferrer">Get a key from {spec.label}</a>
          {#if spec.signup_guidance}<span class="guidance">{spec.signup_guidance}</span>{/if}
        {:else if spec?.docs_url}
          <a href={spec.docs_url} target="_blank" rel="noreferrer">{spec.label} API docs</a>
        {:else}
          Any provider that bills per token with an API key.
        {/if}
      {/snippet}
    </SettingsField>
  {:else}
    <SettingsField
      label="Server"
      for="{uid}-provider"
      hint={isCustom
        ? 'Any endpoint that speaks the OpenAI API, hosted or on your own hardware.'
        : 'A model server running on your own hardware. No key needed.'}
    >
      <select
        id="{uid}-provider"
        value={providerId}
        onchange={(event) => pickProvider((event.currentTarget as HTMLSelectElement).value)}
      >
        {#each endpoints as option (option.value)}
          <option value={option.value}>{option.label}</option>
        {/each}
      </select>
    </SettingsField>
  {/if}

  {#if mode === 'endpoint'}
    <SettingsField
      label={plan.baseUrlRequired ? 'Base URL' : 'Base URL (optional)'}
      for="{uid}-base-url"
      hint={plan.baseUrlRequired
        ? 'The address requests are sent to, usually ending in /v1.'
        : "Leave blank for the server's usual local address."}
    >
      <input
        id="{uid}-base-url"
        type="text"
        bind:value={baseUrl}
        oninput={resetVerification}
        onblur={loadModels}
        placeholder={spec?.default_base_url ?? 'https://host.example.com/v1'}
        autocomplete="off"
      />
    </SettingsField>
  {/if}

  {#if mode === 'key' && !plan.showKey}
    <p class="keyless-note">
      Nothing to paste: {spec?.label ?? 'this provider'} signs requests with the cloud credentials
      already set up on the backend.{spec?.notes ? ` ${spec.notes}` : ''}
    </p>
  {/if}

  {#if plan.showKey}
    <SettingsField
      label={plan.keyRequired ? 'API key' : 'API key (optional)'}
      for="{uid}-key"
      hint="Sent once to the backend and stored there. It is never shown again."
    >
      <input
        id="{uid}-key"
        type="password"
        bind:value={apiKey}
        oninput={resetVerification}
        placeholder={plan.keyRequired ? 'Paste the key' : 'Only if the endpoint asks for one'}
        autocomplete="off"
      />
    </SettingsField>
  {/if}

  <SettingsField
    label="Model"
    for="{uid}-model"
    hint={modelSuggestions.length > 0
      ? 'Pick a suggestion or type an exact model ID.'
      : 'Type the exact model ID.'}
  >
    <input
      id="{uid}-model"
      type="text"
      list="{uid}-model-ids"
      bind:value={model}
      oninput={() => {
        modelTouched = true;
        resetVerification();
      }}
      placeholder={spec?.default_model ?? 'Model ID'}
      autocomplete="off"
    />
    <datalist id="{uid}-model-ids">
      {#each modelSuggestions as option (option.value)}
        <option value={option.value}>{option.label}</option>
      {/each}
    </datalist>
  </SettingsField>

  {#if plan.showApiMode}
    <SettingsField label="API mode" for="{uid}-api-mode">
      <select id="{uid}-api-mode" bind:value={apiMode} onchange={resetVerification}>
        <option value="responses">Responses API</option>
        <option value="chat_completions">Chat Completions</option>
      </select>
    </SettingsField>
  {/if}

  {#if mode === 'key' && plan.showBaseUrl}
    {#if showOverride || plan.baseUrlRequired}
      <SettingsField
        label={plan.baseUrlRequired ? 'Base URL' : 'Base URL (optional)'}
        for="{uid}-base-url"
        hint={plan.baseUrlRequired
          ? spec?.notes || 'This provider has no fixed address. Enter the one for your account.'
          : "Only to send this provider's requests somewhere other than its own address."}
      >
        <input
          id="{uid}-base-url"
          type="text"
          bind:value={baseUrl}
          oninput={resetVerification}
          onblur={loadModels}
          placeholder={spec?.default_base_url ??
            (plan.baseUrlRequired ? 'https://your-resource.example.com/v1' : 'Provider default')}
          autocomplete="off"
        />
      </SettingsField>
    {:else}
      <button type="button" class="text-btn" onclick={() => (showOverride = true)}>
        Use a different address for this provider
      </button>
    {/if}
  {/if}

  <div class="actions">
    <Button
      variant="secondary"
      onclick={handleTest}
      disabled={!plan.canTest || testStatus === 'testing'}
      loading={testStatus === 'testing'}
    >
      {testStatus === 'testing' ? 'Testing' : 'Test'}
    </Button>
    <Button
      variant="primary"
      onclick={handleSave}
      disabled={!testIsCurrent || saveStatus === 'saving'}
      loading={saveStatus === 'saving'}
    >
      {saveStatus === 'saving' ? 'Saving' : 'Save and use'}
    </Button>
    <span class="actions-hint">
      {testIsCurrent ? 'Tested. Ready to save.' : 'Test first: it sends one tiny request with these exact values.'}
    </span>
  </div>

  {#if testMessage}
    <div
      class="result"
      class:ok={testStatus === 'success'}
      class:err={testStatus === 'error'}
      role={testStatus === 'error' ? 'alert' : 'status'}
    >
      <Icon name={testStatus === 'success' ? 'success' : 'error'} size={16} />
      <span>{testMessage}</span>
    </div>
  {/if}
  {#if saveMessage}
    <div
      class="result"
      class:ok={saveStatus === 'success'}
      class:err={saveStatus === 'error'}
      role={saveStatus === 'error' ? 'alert' : 'status'}
    >
      <Icon name={saveStatus === 'success' ? 'success' : 'error'} size={16} />
      <span>{saveMessage}</span>
    </div>
  {/if}
</div>

<style>
  .direct-form {
    display: flex;
    flex-direction: column;
  }

  .keyless-note {
    margin: 0 0 var(--spacing-md);
    max-width: 70ch;
    font-size: var(--font-size-xs);
    line-height: 1.5;
    color: var(--text-secondary);
  }

  .text-btn {
    align-self: flex-start;
    margin-bottom: var(--spacing-md);
    padding: 0;
    border: none;
    background: none;
    font: inherit;
    font-size: var(--font-size-xs);
    color: var(--accent-primary);
    cursor: pointer;
  }
  .text-btn:hover {
    text-decoration: underline;
  }

  .guidance {
    margin-left: var(--spacing-xs);
  }

  .actions {
    display: flex;
    align-items: center;
    gap: var(--spacing-sm);
    flex-wrap: wrap;
    margin-top: var(--spacing-xs);
  }

  .actions-hint {
    font-size: var(--font-size-xs);
    color: var(--text-muted);
  }

  .result {
    display: flex;
    align-items: flex-start;
    gap: var(--spacing-sm);
    max-width: 720px;
    margin-top: var(--spacing-sm);
    padding: var(--spacing-sm) var(--spacing-md);
    border-radius: var(--radius-md);
    font-size: var(--font-size-sm);
    line-height: 1.4;
  }
  .result.ok {
    background: rgba(var(--success-rgb), 0.12);
    color: var(--success);
  }
  .result.err {
    background: rgba(var(--error-rgb), 0.1);
    color: var(--error);
  }
</style>
