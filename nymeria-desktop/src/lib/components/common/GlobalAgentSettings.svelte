<script lang="ts">
  import type { LogLevel } from '$lib/types';
  import SettingsField from './SettingsField.svelte';
  import SettingsSection from './SettingsSection.svelte';
  import SliderField from './SliderField.svelte';
  import ToggleField from './ToggleField.svelte';

  /**
   * The global (server-wide) Agent page of the Settings panel: how the agent
   * runs, as opposed to which model it talks to (the Model pages). "Tool
   * execution" is the section it shares with the per-thread Agent tab
   * (`threads/AgentConfigTab.svelte`), where a thread overrides it.
   *
   * State lives in the host panel; every field is a two-way binding onto it.
   */
  interface Props {
    dynamicToolBinding: boolean;
    sequentialToolExecution: boolean;
    watchdogEnabled: boolean;
    watchdogIntervalMinutes: number;
    todoStalenessMinutes: number;
    logLevel: LogLevel;
  }

  let {
    dynamicToolBinding = $bindable(),
    sequentialToolExecution = $bindable(),
    watchdogEnabled = $bindable(),
    watchdogIntervalMinutes = $bindable(),
    todoStalenessMinutes = $bindable(),
    logLevel = $bindable(),
  }: Props = $props();
</script>

<SettingsSection title="Tool execution" description="How a turn's tool calls are run.">
  <ToggleField
    id="sequential-tool-execution"
    label="Sequential tool execution"
    bind:checked={sequentialToolExecution}
    hint="Run each turn's tool calls one at a time, in the order the model emitted them, instead of concurrently. Slower for independent calls, but avoids parallel-execution races. A thread can override this on its Agent tab."
  />

  <ToggleField id="dynamic-tool-binding" label="Dynamic tool binding" bind:checked={dynamicToolBinding}>
    {#snippet help()}
      On by default. Resolves tools per step, so tools enabled, created or installed mid-turn are picked up
      without rebuilding the agent graph. Turn off to force the legacy
      <code>tool_reload_resume</code> rebuild path for the whole installation.
    {/snippet}
  </ToggleField>
</SettingsSection>

<SettingsSection title="Watchdog" description="Notices scheduled tasks that have stopped making progress.">
  <ToggleField
    id="watchdog-enabled"
    label="Enable watchdog"
    bind:checked={watchdogEnabled}
    hint="Periodically check running tasks for staleness."
  />

  {#if watchdogEnabled}
    <SliderField
      id="watchdog-interval"
      label="Check interval"
      bind:value={watchdogIntervalMinutes}
      min={5}
      max={60}
      step={5}
      format={(v) => `${v} min`}
      hint="How often the watchdog looks."
    />

    <SliderField
      id="staleness-minutes"
      label="Staleness threshold"
      bind:value={todoStalenessMinutes}
      min={5}
      max={240}
      step={5}
      format={(v) => `${v} min`}
      hint="How long a task may go without progress before it counts as stale."
    />
  {/if}
</SettingsSection>

<SettingsSection title="Logging">
  <SettingsField label="Log level" for="log-level" hint="Verbosity of the server log." narrow>
    <select id="log-level" bind:value={logLevel}>
      <option value="DEBUG">DEBUG</option>
      <option value="INFO">INFO</option>
      <option value="WARNING">WARNING</option>
      <option value="ERROR">ERROR</option>
    </select>
  </SettingsField>
</SettingsSection>
