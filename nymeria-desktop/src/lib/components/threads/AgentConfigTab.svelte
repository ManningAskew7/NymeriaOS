<script lang="ts">
  import SettingsField from '$lib/components/common/SettingsField.svelte';
  import SettingsSection from '$lib/components/common/SettingsSection.svelte';
  import ToggleField from '$lib/components/common/ToggleField.svelte';

  /**
   * Agent tab: how this thread runs as an agent. Publishing it as a callable
   * sub-agent, and its override of the global tool-execution setting ("Tool
   * execution" is the section this tab shares with the global Agent page,
   * common/GlobalAgentSettings.svelte).
   */
  interface Props {
    isCallable: boolean;
    callableName: string;
    callableDescription: string;
    /** Tri-state: 'default' inherits the global setting, 'true'/'false' override it. */
    sequentialToolExecution: 'default' | 'true' | 'false';
  }

  let {
    isCallable = $bindable(),
    callableName = $bindable(),
    callableDescription = $bindable(),
    sequentialToolExecution = $bindable(),
  }: Props = $props();
</script>

<div class="tab-body">
  <SettingsSection
    title="Publish as tool"
    description="Mark this thread as a callable sub-agent so Nymeria can delegate tasks to it."
  >
    <ToggleField id="thread-callable" label="Make this thread callable" bind:checked={isCallable} />

    {#if isCallable}
      <SettingsField
        label="Tool name"
        for="callable-name-input"
        hint="The name Nymeria uses to call this thread."
      >
        <input
          id="callable-name-input"
          type="text"
          bind:value={callableName}
          placeholder="e.g. ResearchAgent"
          maxlength={64}
        />
      </SettingsField>

      <SettingsField
        label="Tool description"
        for="callable-desc-input"
        hint="What the model sees as the tool description. Describe when to use this thread."
      >
        <textarea
          id="callable-desc-input"
          bind:value={callableDescription}
          placeholder="e.g. Autonomous web research that finds information, summarizes articles, and compiles reports"
          maxlength={500}
          rows={3}
        ></textarea>
        <span class="char-count">{callableDescription.length} / 500</span>
      </SettingsField>
    {/if}
  </SettingsSection>

  <SettingsSection title="Tool execution" description="How this thread's tool calls are run.">
    <SettingsField
      label="Sequential tool execution"
      for="thread-sequential-tools"
      hint="When on, this thread runs each turn's tool calls one at a time, in the order the model emitted them, instead of concurrently. Slower for independent calls, but avoids parallel-execution races. The run_tools_in_order tool can still order a single batch when this is off."
    >
      <select id="thread-sequential-tools" bind:value={sequentialToolExecution}>
        <option value="default">Default (inherit global)</option>
        <option value="true">On (run one at a time)</option>
        <option value="false">Off (run concurrently)</option>
      </select>
    </SettingsField>
  </SettingsSection>
</div>

<style>
  .tab-body {
    padding: var(--spacing-lg);
  }

  .char-count {
    align-self: flex-end;
    font-size: var(--font-size-2xs);
    color: var(--text-muted);
  }
</style>
