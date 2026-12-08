<script lang="ts">
  import { onMount } from 'svelte';
  import { fly } from 'svelte/transition';
  import { TAB_FADE } from '$lib/utils/transitions';
  import type { Thread, ThreadConfig, ThreadConfigUpdateRequest, ThreadPlatform, ProviderRoute } from '$lib/types';
  import { Button, Icon } from '$lib/components/common';
  import { threadConfigStore } from '$lib/stores/threadConfig.svelte';
  import { registerIdentityReloadHook } from '$lib/stores/config.svelte';
  import { unifiedToolsStore } from '$lib/stores/unifiedTools.svelte';
  import { api } from '$lib/services/api.svelte';
  import { humanizeErrorText } from '$lib/services/api/humanizeError';
  import { trapFocus } from '$lib/actions/focus';
  import { refreshLiveThreadState } from '$lib/services/liveThreadState';
  import { threadsStore } from '$lib/stores/threads.svelte';
  import { modelsStore } from '$lib/stores/models.svelte';
  import { serverSettingsStore } from '$lib/stores/serverSettings.svelte';
  import { defaultToolsStore } from '$lib/stores/defaultTools.svelte';
  import { mcpServersStore } from '$lib/stores/mcpServers.svelte';
  import { ToolCountWarning } from '$lib/components/tools';
  import { skillsStore } from '$lib/stores/skills.svelte';
  import { chatAppBindingsStore } from '$lib/stores/chatAppBindings.svelte';
  import { computeEffectiveToolCounts, isMcpToolName, liveTemporaryToolNames } from '$lib/utils/toolCounts';
  import { toThreadDisplayProvider, type ThreadDisplayProvider } from '$lib/utils/providerMapping';
  import { detectThreadPlatform, isNativeDisplayPlatform } from '$lib/utils/platform';
  import { isTopOverlay, pushOverlay, removeOverlay } from '$lib/utils/overlayStack';
  import { llmRouteConfigFrom, llmRouteFieldsFrom, type ThreadLlmRouteFields } from '$lib/utils/threadLlmSeed';
  import {
    threadReasoningPayload,
    threadThinkingDisplayChoice,
    threadThinkingDisplayPayload,
    type ThinkingDisplayMode,
  } from '$lib/utils/reasoningEffort';
  import BehaviorConfigTab from './BehaviorConfigTab.svelte';
  import ModelConfigTab from './ModelConfigTab.svelte';
  import ToolsConfigTab from './ToolsConfigTab.svelte';
  import SkillsConfigTab from './SkillsConfigTab.svelte';
  import MemoryConfigTab from './MemoryConfigTab.svelte';
  import DreamingConfigTab from './DreamingConfigTab.svelte';
  import HooksConfigTab from './HooksConfigTab.svelte';
  import AgentConfigTab from './AgentConfigTab.svelte';
  import {
    MODEL_NAV_GROUP_LABEL,
    MODEL_PAGES,
    isModelPage,
    modelSectionFor,
    type ModelPageId,
  } from '$lib/utils/settingsLayout';
  import ConnectionsConfigTab from './ConnectionsConfigTab.svelte';

  type ThreadSettingsTab =
    | 'behavior'
    | 'memory'
    | ModelPageId
    | 'tools-native'
    | 'tools-mcp'
    | 'skills'
    | 'dreaming'
    | 'hooks'
    | 'agent'
    | 'connections';
  type TelegramAutonomousDelivery = ThreadConfig['telegramAutonomousDelivery'];
  type InAppNotificationLevel = ThreadConfig['inAppNotificationLevel'];

  // Vertical sidebar nav, grouped in the global Settings panel's idiom. The
  // Model group is the shared page list (utils/settingsLayout.ts): the same
  // pages, in the same order, as the global Settings panel.
  const NAV_GROUPS: { label: string; items: { id: ThreadSettingsTab; label: string; icon: string }[] }[] = [
    {
      label: 'Prompt',
      items: [
        { id: 'behavior', label: 'Behavior', icon: 'fileText' },
        { id: 'memory', label: 'Memory', icon: 'pin' },
      ],
    },
    {
      label: MODEL_NAV_GROUP_LABEL,
      items: MODEL_PAGES.map((page) => ({ id: page.id, label: page.label, icon: page.icon })),
    },
    {
      label: 'Capabilities',
      items: [
        { id: 'tools-native', label: 'Native Tools', icon: 'tool' },
        { id: 'tools-mcp', label: 'MCP Tools', icon: 'server' },
        { id: 'skills', label: 'Skills', icon: 'bolt' },
      ],
    },
    {
      label: 'Autonomous',
      items: [
        { id: 'dreaming', label: 'Dreaming', icon: 'clock' },
        { id: 'hooks', label: 'Hooks', icon: 'bolt' },
        { id: 'agent', label: 'Agent', icon: 'users' },
        { id: 'connections', label: 'Connections', icon: 'bell' },
      ],
    },
  ];

  // Map legacy / external initialTab values (incl. the previous eight-tab ids)
  // onto the new sidebar IA so existing callers (e.g. ThreadList's "configure as
  // agent") keep deep-linking sanely.
  function normalizeTab(tab: string | undefined): ThreadSettingsTab {
    switch (tab) {
      case 'model':
      case 'model-provider': return 'model-provider';
      case 'model-generation': return 'model-generation';
      case 'model-context': return 'model-context';
      case 'fallback':
      case 'model-fallback': return 'model-fallback';
      case 'tools':
      case 'tools-native': return 'tools-native';
      case 'mcp':
      case 'tools-mcp': return 'tools-mcp';
      case 'skills': return 'skills';
      case 'memory':
      case 'notepad': return 'memory';
      case 'dreaming':
      case 'dream': return 'dreaming';
      case 'hooks':
      case 'hook': return 'hooks';
      case 'agent': return 'agent';
      case 'connections':
      case 'chatapp': return 'connections';
      case 'behavior':
      case 'instructions':
      case 'system-prompt':
      default: return 'behavior';
    }
  }

  interface Props {
    thread: Thread;
    threadConfig: ThreadConfig | null;
    initialTab?: string;
    onClose: () => void;
    onSaved: (config: ThreadConfig) => void;
  }

  let { thread, threadConfig, initialTab = 'behavior', onClose, onSaved }: Props = $props();

  function platformAfterCallableChange(target: Thread, callable: boolean): ThreadPlatform {
    const detected = detectThreadPlatform(target.id);
    if (isNativeDisplayPlatform(target.platform)) return target.platform;
    if (isNativeDisplayPlatform(detected)) return detected;
    if (callable) return 'callable';
    return target.platform === 'callable' ? 'desktop' : (target.platform ?? detected);
  }

  // Active tab
  // svelte-ignore state_referenced_locally — intentional: seed from the prop, then the effect keeps it synced
  let activeTab = $state<ThreadSettingsTab>(normalizeTab(initialTab));

  $effect(() => {
    activeTab = normalizeTab(initialTab);
  });

  let chatAppBindings = $derived(chatAppBindingsStore.getBindings(thread.id));

  // Per-thread skill overrides
  function getInitialThreadEnabledSkills(): Set<string> {
    return new Set(threadConfig?.enabledSkills ?? []);
  }

  function getInitialThreadDisabledSkills(): Set<string> {
    return new Set(threadConfig?.disabledSkills ?? []);
  }

  function skillNamesKey(names: Iterable<string> | null | undefined): string {
    return Array.from(names ?? []).sort().join('\x1f');
  }

  function threadSkillStateKey(
    enabled: Iterable<string> | null | undefined,
    disabled: Iterable<string> | null | undefined,
  ): string {
    return `${skillNamesKey(enabled)}\x1e${skillNamesKey(disabled)}`;
  }

  function threadSkillConfigKey(config: ThreadConfig | null): string {
    return threadSkillStateKey(config?.enabledSkills ?? [], config?.disabledSkills ?? []);
  }

  let threadEnabledSkills = $state<Set<string>>(getInitialThreadEnabledSkills());
  let threadDisabledSkills = $state<Set<string>>(getInitialThreadDisabledSkills());
  let appliedThreadSkillThreadId = $state('');
  let appliedThreadSkillConfigKey = $state('');

  $effect(() => {
    const nextKey = threadSkillConfigKey(threadConfig);
    const localKey = threadSkillStateKey(threadEnabledSkills, threadDisabledSkills);

    if (thread.id !== appliedThreadSkillThreadId) {
      threadEnabledSkills = getInitialThreadEnabledSkills();
      threadDisabledSkills = getInitialThreadDisabledSkills();
      appliedThreadSkillThreadId = thread.id;
      appliedThreadSkillConfigKey = nextKey;
      return;
    }

    if (nextKey === appliedThreadSkillConfigKey) return;

    if (localKey === appliedThreadSkillConfigKey || localKey === nextKey) {
      threadEnabledSkills = getInitialThreadEnabledSkills();
      threadDisabledSkills = getInitialThreadDisabledSkills();
      appliedThreadSkillConfigKey = nextKey;
    }
  });

  // Form state — initialized from threadConfig
  function getInitialInstructions(): string {
    return threadConfig?.instructions ?? '';
  }

  let instructions = $state(getInitialInstructions());

  // Per-thread notepad (the agent's persistent thread memory). Loaded lazily on
  // mount via a dedicated endpoint since it is a standalone markdown file, not
  // part of ThreadConfig.
  let notepad = $state('');
  let origNotepad = $state('');
  let notepadLoaded = $state(false);
  let notepadCharLimit = $state(0);

  // Derive initial tool state: if no per-thread config exists and global defaults
  // are customized, compute disabled/enabled from the default tool set so the UI
  // reflects what the agent will actually receive.
  function computeInitialToolState(): { disabled: Set<string>; enabled: Set<string> } {
    if (threadConfig?.hasCustomizations) {
      return {
        disabled: new Set(threadConfig.disabledTools ?? []),
        enabled: new Set(threadConfig.enabledTools ?? []),
      };
    }
    return { disabled: new Set(), enabled: new Set() };
  }

  const initialToolState = computeInitialToolState();
  let disabledTools = $state<Set<string>>(initialToolState.disabled);
  let enabledTools = $state<Set<string>>(initialToolState.enabled);

  // Route fields (provider, model, URL, key, API mode, provider route) share
  // ONE derivation with the post-apply re-seed (handleRouteApplied), so a
  // route landed server-side by the CLIProxy walkthrough reads back into the
  // form exactly the way a mount would.
  function initialLlmRoute(): ThreadLlmRouteFields {
    return llmRouteFieldsFrom(threadConfig);
  }

  function getInitialLlmTemperature(): string {
    return threadConfig?.llmConfig?.temperature != null
      ? String(threadConfig.llmConfig.temperature)
      : '';
  }

  function getInitialLlmMaxTokens(): string {
    return threadConfig?.llmConfig?.max_tokens != null
      ? String(threadConfig.llmConfig.max_tokens)
      : '';
  }

  function getInitialLlmContextLength(): string {
    return threadConfig?.llmConfig?.context_length != null
      ? String(threadConfig.llmConfig.context_length)
      : '';
  }

  function getInitialLlmOllamaNumCtx(): string {
    return threadConfig?.llmConfig?.ollama_num_ctx != null
      ? String(threadConfig.llmConfig.ollama_num_ctx)
      : '';
  }

  function getInitialLlmExtendedThinking(): 'default' | 'true' | 'false' {
    return threadConfig?.llmConfig?.extended_thinking != null
      ? String(threadConfig.llmConfig.extended_thinking) as 'true' | 'false'
      : 'default';
  }

  function getInitialLlmReasoningEffort(): string {
    return threadConfig?.llmConfig?.reasoning_effort ?? '';
  }

  function getInitialLlmThinkingDisplay(): ThinkingDisplayMode | '' {
    return threadThinkingDisplayChoice(threadConfig?.llmConfig?.thinking_display);
  }

  function getInitialLlmUseModelDefaults(): 'default' | 'true' | 'false' {
    return threadConfig?.llmConfig?.use_model_defaults != null
      ? String(threadConfig.llmConfig.use_model_defaults) as 'true' | 'false'
      : 'default';
  }

  function getInitialCompactThresholdMode(): 'default' | 'percentage' | 'tokens' {
    return threadConfig?.llmConfig?.compact_threshold_mode ?? 'default';
  }

  function getInitialCompactThreshold(): string {
    return threadConfig?.llmConfig?.compact_threshold != null
      ? String(threadConfig.llmConfig.compact_threshold)
      : '';
  }

  function getInitialCompactThresholdTokens(): string {
    return threadConfig?.llmConfig?.compact_threshold_tokens != null
      ? String(threadConfig.llmConfig.compact_threshold_tokens)
      : '';
  }

  function getInitialProactiveCompactEnabled(): 'default' | 'true' | 'false' {
    const value = threadConfig?.llmConfig?.compact_proactive_enabled;
    return value == null ? 'default' : value ? 'true' : 'false';
  }

  function getInitialProactiveCompactIdleSeconds(): string {
    return threadConfig?.llmConfig?.compact_proactive_idle_seconds != null
      ? String(threadConfig.llmConfig.compact_proactive_idle_seconds)
      : '';
  }

  function getInitialProactiveCompactMinPct(): string {
    return threadConfig?.llmConfig?.compact_proactive_min_pct != null
      ? String(threadConfig.llmConfig.compact_proactive_min_pct)
      : '';
  }

  function getInitialFallbackSwitchMode(): 'default' | 'auto' | 'ask' {
    return threadConfig?.llmConfig?.fallback_switch_mode ?? 'default';
  }

  function getInitialRefusalSwapMode(): 'default' | 'off' | 'ask' | 'auto' {
    return threadConfig?.llmConfig?.refusal_swap_mode ?? 'default';
  }

  // LLM form state
  let threadDisplayProvider = $state<ThreadDisplayProvider>(initialLlmRoute().threadDisplayProvider);
  let llmProvider = $state(initialLlmRoute().llmProvider);
  let llmModel = $state(initialLlmRoute().llmModel);
  let llmBaseUrl = $state(initialLlmRoute().llmBaseUrl);
  let llmApiKey = $state(initialLlmRoute().llmApiKey);
  let llmTemperature = $state<string>(getInitialLlmTemperature());
  let llmMaxTokens = $state<string>(getInitialLlmMaxTokens());
  let llmContextLength = $state<string>(getInitialLlmContextLength());
  let llmOllamaNumCtx = $state<string>(getInitialLlmOllamaNumCtx());
  let llmExtendedThinking = $state<'default' | 'true' | 'false'>(getInitialLlmExtendedThinking());
  let llmReasoningEffort = $state(getInitialLlmReasoningEffort());
  let llmThinkingDisplay = $state<ThinkingDisplayMode | ''>(getInitialLlmThinkingDisplay());
  let llmUseModelDefaults = $state<'default' | 'true' | 'false'>(getInitialLlmUseModelDefaults());
  let llmProviderRoute = $state<'default' | ProviderRoute>(initialLlmRoute().llmProviderRoute);
  let llmOpenAiApiMode = $state<'default' | 'chat_completions' | 'responses'>(initialLlmRoute().llmOpenAiApiMode);
  let compactThresholdMode = $state<'default' | 'percentage' | 'tokens'>(getInitialCompactThresholdMode());
  let compactThresholdPct = $state<string>(getInitialCompactThreshold());
  let compactThresholdTokens = $state<string>(getInitialCompactThresholdTokens());
  let proactiveCompactEnabled = $state<'default' | 'true' | 'false'>(getInitialProactiveCompactEnabled());
  let proactiveCompactIdleSeconds = $state<string>(getInitialProactiveCompactIdleSeconds());
  let proactiveCompactMinPct = $state<string>(getInitialProactiveCompactMinPct());
  let fallbackSwitchMode = $state<'default' | 'auto' | 'ask'>(getInitialFallbackSwitchMode());
  let refusalSwapMode = $state<'default' | 'off' | 'ask' | 'auto'>(getInitialRefusalSwapMode());

  // System prompt & agent fields
  function getInitialSystemPrompt(): string {
    return threadConfig?.systemPrompt ?? '';
  }

  function getInitialCallable(): boolean {
    return threadConfig?.callable ?? false;
  }

  function getInitialCallableName(): string {
    return threadConfig?.callableName ?? '';
  }

  function getInitialCallableDescription(): string {
    return threadConfig?.callableDescription ?? '';
  }

  let systemPrompt = $state(getInitialSystemPrompt());
  let isCallable = $state(getInitialCallable());
  let callableName = $state(getInitialCallableName());
  let callableDescription = $state(getInitialCallableDescription());

  // Visibility / advanced
  function getInitialInjectTodosInPrompt(): boolean {
    return threadConfig?.injectTodosInPrompt ?? false;
  }

  function getInitialShowAutonomousPrompts(): boolean {
    return threadConfig?.showAutonomousPrompts ?? false;
  }

  function getInitialShowPromptMetadata(): boolean {
    return threadConfig?.showPromptMetadata ?? false;
  }

  function getInitialTelegramAutonomousDelivery(): TelegramAutonomousDelivery {
    return threadConfig?.telegramAutonomousDelivery ?? 'full';
  }

  function getInitialInAppNotificationLevel(): InAppNotificationLevel {
    return threadConfig?.inAppNotificationLevel ?? 'notify_only';
  }

  function getInitialNotificationProfile(): string | null {
    return threadConfig?.notificationProfile ?? null;
  }

  function getInitialMemoryCharLimit(): string {
    return threadConfig?.memoryCharLimit != null ? String(threadConfig.memoryCharLimit) : '';
  }

  function getInitialImageWindowSize(): string {
    return threadConfig?.imageWindowSize != null ? String(threadConfig.imageWindowSize) : '';
  }

  function getInitialSequentialToolExecution(): 'default' | 'true' | 'false' {
    const v = threadConfig?.sequentialToolExecution;
    if (v === null || v === undefined) return 'default';
    return v ? 'true' : 'false';
  }

  function getInitialDreamEnabled(): boolean {
    return threadConfig?.dreaming?.enabled ?? false;
  }

  // Blank when the thread has no per-thread override: the field then inherits
  // the global dreaming default (Settings, Dreaming), resolved at dream time.
  function getInitialDreamMinIntervalHours(): string {
    return threadConfig?.dreaming?.minIntervalHours != null ? String(threadConfig.dreaming.minIntervalHours) : '';
  }

  function getInitialDreamMinIdleMinutes(): string {
    return threadConfig?.dreaming?.minIdleMinutes != null ? String(threadConfig.dreaming.minIdleMinutes) : '';
  }

  function getInitialDreamMinTurnsSinceLast(): string {
    return threadConfig?.dreaming?.minTurnsSinceLast != null ? String(threadConfig.dreaming.minTurnsSinceLast) : '';
  }

  function getInitialDreamModel(): string {
    return threadConfig?.dreaming?.model ?? '';
  }
  function getInitialDreamSystemPrompt(): string {
    return threadConfig?.dreaming?.systemPrompt ?? '';
  }
  function getInitialDreamKickoffPrompt(): string {
    return threadConfig?.dreaming?.kickoffPrompt ?? '';
  }

  let injectTodosInPrompt = $state(getInitialInjectTodosInPrompt());
  let showAutonomousPrompts = $state(getInitialShowAutonomousPrompts());
  let showPromptMetadata = $state(getInitialShowPromptMetadata());
  let telegramAutonomousDelivery = $state<TelegramAutonomousDelivery>(getInitialTelegramAutonomousDelivery());
  let inAppNotificationLevel = $state<InAppNotificationLevel>(getInitialInAppNotificationLevel());
  let notificationProfile = $state<string | null>(getInitialNotificationProfile());
  let memoryCharLimit = $state<string | number>(getInitialMemoryCharLimit());
  let imageWindowSize = $state<string | number>(getInitialImageWindowSize());
  let sequentialToolExecution = $state<'default' | 'true' | 'false'>(getInitialSequentialToolExecution());
  let dreamEnabled = $state(getInitialDreamEnabled());
  let dreamMinIntervalHours = $state<string>(getInitialDreamMinIntervalHours());
  let dreamMinIdleMinutes = $state<string>(getInitialDreamMinIdleMinutes());
  let dreamMinTurnsSinceLast = $state<string>(getInitialDreamMinTurnsSinceLast());
  let dreamModel = $state(getInitialDreamModel());
  let dreamSystemPrompt = $state(getInitialDreamSystemPrompt());
  let dreamKickoffPrompt = $state(getInitialDreamKickoffPrompt());
  let dreamRunning = $state(false);
  let dreamStatus = $state('');

  // Per-thread lifecycle-hook enablement (authoring lives in the dashboard).
  // `hooksEnabled` null = inherit the global setting; `hookOverrides` maps a
  // hook id to a per-thread on/off (absent = the hook's own default).
  function getInitialHooksEnabled(): boolean | null {
    return threadConfig?.hooksEnabled ?? null;
  }
  function getInitialHookOverrides(): Record<string, boolean> {
    return { ...(threadConfig?.hookOverrides ?? {}) };
  }
  let hooksEnabled = $state<boolean | null>(getInitialHooksEnabled());
  let hookOverrides = $state<Record<string, boolean>>(getInitialHookOverrides());

  let saving = $state(false);
  let error = $state('');
  let showToolWarning = $state(false);

  // Tools tab transient UI state lives here (not in ToolsConfigTab) so the
  // search query and group expand/collapse survive switching tabs. Native and
  // MCP keep separate state so a query in one sub-tab does not carry over and
  // filter the other (different vocabulary) down to nothing.
  let toolSearchNative = $state('');
  let toolSearchMcp = $state('');
  let toolsExpandedNative = $state<Set<string>>(new Set());
  let toolsExpandedMcp = $state<Set<string>>(new Set());
  let toolsCollapsedNative = $state<Set<string>>(new Set());
  let toolsCollapsedMcp = $state<Set<string>>(new Set());
  // Enabled/Available pool open state, hoisted so collapsing one pool survives
  // switching between the Native and MCP sub-tabs (Enabled open, Available
  // closed by default, mirroring the global Tools panel).
  let toolsEnabledOpenNative = $state(true);
  let toolsAvailableOpenNative = $state(false);
  let toolsEnabledOpenMcp = $state(true);
  let toolsAvailableOpenMcp = $state(false);

  // Effective active tool count for this thread (default minus disabled, plus
  // optional enabled + live TTL'd) — drives the >25 tool warning shown on save.
  const effectiveToolCount = $derived(
    computeEffectiveToolCounts({
      defaultToolNames: defaultToolsStore.defaultToolNames,
      enabledTools: [...enabledTools],
      disabledTools: [...disabledTools],
      temporaryTools: liveTemporaryToolNames(threadConfig?.temporaryTools),
    }).totalActiveCount
  );

  // Per-nav-item "customized" indicators — a quiet dot on the sidebar item that
  // carries an override (accent stays reserved for the active item). Model and
  // Tools are split by section/source so the dot lands on the exact sub-item.
  const connectionsCount = $derived(chatAppBindings.length);
  const behaviorCustomized = $derived(
    Boolean(instructions.trim() || systemPrompt.trim() || injectTodosInPrompt || showAutonomousPrompts || showPromptMetadata)
  );
  // One flag per shared Model page; the fields follow the page map in
  // utils/settingsLayout.ts.
  const modelProviderCustomized = $derived(
    Boolean(
      threadDisplayProvider || llmModel || llmBaseUrl || llmApiKey ||
      llmProviderRoute !== 'default' || llmOpenAiApiMode !== 'default' ||
      llmExtendedThinking !== 'default' || llmReasoningEffort || llmThinkingDisplay ||
      llmContextLength || llmOllamaNumCtx
    )
  );
  const modelGenerationCustomized = $derived(
    Boolean(llmTemperature || llmUseModelDefaults !== 'default')
  );
  const modelContextCustomized = $derived(
    Boolean(
      llmMaxTokens || compactThresholdMode !== 'default' ||
      compactThresholdPct || compactThresholdTokens ||
      proactiveCompactEnabled !== 'default' || proactiveCompactIdleSeconds ||
      proactiveCompactMinPct || String(imageWindowSize ?? '').trim()
    )
  );
  const modelFallbackCustomized = $derived(
    fallbackSwitchMode !== 'default' || refusalSwapMode !== 'default'
  );
  const memoryCustomized = $derived(Boolean(String(memoryCharLimit ?? '').trim()));
  const skillsCustomized = $derived(threadEnabledSkills.size + threadDisabledSkills.size > 0);
  const toolOverrides = $derived([...disabledTools, ...enabledTools]);
  const nativeToolsCustomized = $derived(toolOverrides.some((n) => !isMcpToolName(n)));
  const mcpToolsCustomized = $derived(toolOverrides.some((n) => isMcpToolName(n)));
  const dreamingActive = $derived(dreamEnabled);
  const agentActive = $derived(isCallable || sequentialToolExecution !== 'default');
  const hooksActive = $derived(
    hooksEnabled !== null || Object.keys(hookOverrides).length > 0
  );

  const navCustomized: Record<ThreadSettingsTab, boolean> = $derived({
    behavior: behaviorCustomized,
    memory: memoryCustomized,
    'model-provider': modelProviderCustomized,
    'model-generation': modelGenerationCustomized,
    'model-context': modelContextCustomized,
    'model-fallback': modelFallbackCustomized,
    'tools-native': nativeToolsCustomized,
    'tools-mcp': mcpToolsCustomized,
    skills: skillsCustomized,
    dreaming: dreamingActive,
    hooks: hooksActive,
    agent: agentActive,
    connections: connectionsCount > 0,
  });

  // Which content group is mounted. Switching sub-items within Model or Tools
  // keeps the same component instance (no remount, no provider/model refetch).
  const contentKey = $derived(
    isModelPage(activeTab) ? 'model' : activeTab.startsWith('tools-') ? 'tools' : activeTab
  );
  const modelSection = $derived(modelSectionFor(activeTab));
  const toolSection = $derived(activeTab === 'tools-mcp' ? 'mcp' : 'native');

  const effectiveModelLabel = $derived(llmModel || serverSettingsStore.model || 'Global default');
  const modelInherited = $derived(!llmModel);

  // Ensure tools and model metadata are loaded for the child tabs.
  $effect(() => {
    if (!unifiedToolsStore.loaded && !unifiedToolsStore.loading) {
      unifiedToolsStore.loadTools();
    }
    if (!modelsStore.loaded && !modelsStore.loading) {
      modelsStore.loadModels();
    }
    if (!defaultToolsStore.loaded && !defaultToolsStore.loading) {
      defaultToolsStore.load();
    }
    if (!skillsStore.installedLoaded && !skillsStore.installedLoading) {
      skillsStore.loadInstalled();
    }
    if (!skillsStore.enabledGlobalLoaded && !skillsStore.enabledGlobalLoading) {
      skillsStore.loadGlobal();
    }
  });

  // Force-refresh MCP servers + default tools on panel mount so changes made
  // in the global Settings → Tools / MCP panel are reflected here without a
  // full app reload.
  onMount(() => {
    mcpServersStore.refresh();
    defaultToolsStore.resetLoaded();
    void defaultToolsStore.load();
    void skillsStore.refreshInstalled();
    void skillsStore.refreshGlobal();
    // Load chat-app bindings up front so the Connections tab badge is accurate
    // before that tab is opened.
    void chatAppBindingsStore.loadBindings(thread.id).catch(() => {});
    void threadConfigStore.loadConfig(thread.id).catch((err) => {
      console.warn('[ThreadSettingsPanel] Failed to refresh thread config:', err);
    });
    void api.getThreadNotepad(thread.id).then((np) => {
      notepad = np.content;
      origNotepad = np.content;
      notepadCharLimit = np.charLimit;
      notepadLoaded = true;
    }).catch((err) => {
      console.warn('[ThreadSettingsPanel] Failed to load notepad:', err);
      notepadLoaded = true;
    });
  });

  // The form was seeded from the backend this panel opened on, and Save
  // sends a full snapshot. A connection switch (or account change, or
  // sign-out) closes it before a Save could write that backend's config, or
  // its Model tab quick-pick, onto the new one (#242).
  onMount(() => registerIdentityReloadHook(() => onClose()));

  function boundedInt(value: string | number, fallback: number, min: number, max: number): number {
    const parsed = parseInt(String(value ?? '').trim(), 10);
    if (!Number.isFinite(parsed)) return fallback;
    return Math.min(max, Math.max(min, parsed));
  }

  // A blank dreaming threshold means "inherit the global default" -> null.
  function optionalBoundedInt(value: string | number, min: number, max: number): number | null {
    const raw = String(value ?? '').trim();
    if (raw === '') return null;
    const parsed = parseInt(raw, 10);
    if (!Number.isFinite(parsed)) return null;
    return Math.min(max, Math.max(min, parsed));
  }

  function dreamConfigNeedsSaving(): boolean {
    return Boolean(
      threadConfig?.dreaming ||
      dreamEnabled ||
      dreamModel.trim() ||
      dreamSystemPrompt.trim() ||
      dreamKickoffPrompt.trim() ||
      dreamMinIntervalHours.trim() ||
      dreamMinIdleMinutes.trim() ||
      dreamMinTurnsSinceLast.trim()
    );
  }

  function hasChanges(): boolean {
    const origInstructions = threadConfig?.instructions ?? '';
    const origDisabled = new Set(threadConfig?.disabledTools ?? []);
    const origProvider = threadConfig?.llmConfig?.provider ?? '';
    const origModel = threadConfig?.llmConfig?.model ?? '';
    const origBaseUrl = threadConfig?.llmConfig?.base_url ?? '';
    const origApiKey = threadConfig?.llmConfig?.api_key ?? '';
    const origTemp = threadConfig?.llmConfig?.temperature != null
      ? String(threadConfig.llmConfig.temperature) : '';
    const origMaxTokens = threadConfig?.llmConfig?.max_tokens != null
      ? String(threadConfig.llmConfig.max_tokens) : '';
    const origContextLength = threadConfig?.llmConfig?.context_length != null
      ? String(threadConfig.llmConfig.context_length) : '';
    const origOllamaNumCtx = threadConfig?.llmConfig?.ollama_num_ctx != null
      ? String(threadConfig.llmConfig.ollama_num_ctx) : '';
    const origExtThinking = threadConfig?.llmConfig?.extended_thinking != null
      ? String(threadConfig.llmConfig.extended_thinking) : 'default';
    const origReasoning = threadConfig?.llmConfig?.reasoning_effort ?? '';
    const origUseModelDefaults = threadConfig?.llmConfig?.use_model_defaults != null
      ? String(threadConfig.llmConfig.use_model_defaults) : 'default';
    const origProviderRoute = threadConfig?.llmConfig?.provider_route ?? 'default';
    const origOpenAiApiMode = threadConfig?.llmConfig?.openai_api_mode ?? 'default';
    const origCompactMode = threadConfig?.llmConfig?.compact_threshold_mode ?? 'default';
    const origCompactPct = threadConfig?.llmConfig?.compact_threshold != null
      ? String(threadConfig.llmConfig.compact_threshold) : '';
    const origCompactTokens = threadConfig?.llmConfig?.compact_threshold_tokens != null
      ? String(threadConfig.llmConfig.compact_threshold_tokens) : '';
    const origProactiveEnabled = getInitialProactiveCompactEnabled();
    const origProactiveIdle = getInitialProactiveCompactIdleSeconds();
    const origProactivePct = getInitialProactiveCompactMinPct();

    const origEnabled = new Set(threadConfig?.enabledTools ?? []);
    const origSystemPrompt = threadConfig?.systemPrompt ?? '';
    const origCallable = threadConfig?.callable ?? false;
    const origCallableName = threadConfig?.callableName ?? '';
    const origCallableDescription = threadConfig?.callableDescription ?? '';

    if (instructions !== origInstructions) return true;
    if (disabledTools.size !== origDisabled.size) return true;
    for (const t of disabledTools) {
      if (!origDisabled.has(t)) return true;
    }
    if (enabledTools.size !== origEnabled.size) return true;
    for (const t of enabledTools) {
      if (!origEnabled.has(t)) return true;
    }
    const origEnabledSkills = new Set(threadConfig?.enabledSkills ?? []);
    const origDisabledSkills = new Set(threadConfig?.disabledSkills ?? []);
    if (threadEnabledSkills.size !== origEnabledSkills.size) return true;
    for (const s of threadEnabledSkills) if (!origEnabledSkills.has(s)) return true;
    if (threadDisabledSkills.size !== origDisabledSkills.size) return true;
    for (const s of threadDisabledSkills) if (!origDisabledSkills.has(s)) return true;
    if (llmProvider !== origProvider) return true;
    if (llmModel !== origModel) return true;
    if (llmBaseUrl !== origBaseUrl) return true;
    if (llmApiKey !== origApiKey) return true;
    if (llmTemperature !== origTemp) return true;
    if (llmMaxTokens !== origMaxTokens) return true;
    if (llmContextLength !== origContextLength) return true;
    if (llmOllamaNumCtx !== origOllamaNumCtx) return true;
    if (llmExtendedThinking !== origExtThinking) return true;
    if (llmReasoningEffort !== origReasoning) return true;
    if (llmThinkingDisplay !== getInitialLlmThinkingDisplay()) return true;
    if (llmUseModelDefaults !== origUseModelDefaults) return true;
    if (llmProviderRoute !== origProviderRoute) return true;
    if (llmOpenAiApiMode !== origOpenAiApiMode) return true;
    if (compactThresholdMode !== origCompactMode) return true;
    if (compactThresholdPct !== origCompactPct) return true;
    if (compactThresholdTokens !== origCompactTokens) return true;
    if (proactiveCompactEnabled !== origProactiveEnabled) return true;
    if (proactiveCompactIdleSeconds !== origProactiveIdle) return true;
    if (proactiveCompactMinPct !== origProactivePct) return true;
    if (fallbackSwitchMode !== getInitialFallbackSwitchMode()) return true;
    if (refusalSwapMode !== getInitialRefusalSwapMode()) return true;
    if (systemPrompt !== origSystemPrompt) return true;
    if (notepad !== origNotepad) return true;
    if (isCallable !== origCallable) return true;
    if (callableName !== origCallableName) return true;
    if (callableDescription !== origCallableDescription) return true;

    const origInjectTodos = threadConfig?.injectTodosInPrompt ?? false;
    if (injectTodosInPrompt !== origInjectTodos) return true;

    const origShowAutonomous = threadConfig?.showAutonomousPrompts ?? false;
    if (showAutonomousPrompts !== origShowAutonomous) return true;

    const origShowPromptMeta = threadConfig?.showPromptMetadata ?? false;
    if (showPromptMetadata !== origShowPromptMeta) return true;

    const origTelegramDelivery = threadConfig?.telegramAutonomousDelivery ?? 'full';
    if (telegramAutonomousDelivery !== origTelegramDelivery) return true;

    const origNotificationLevel = threadConfig?.inAppNotificationLevel ?? 'notify_only';
    if (inAppNotificationLevel !== origNotificationLevel) return true;
    const origNotificationProfile = threadConfig?.notificationProfile ?? null;
    if ((notificationProfile ?? null) !== origNotificationProfile) return true;

    const origMemoryCharLimit = threadConfig?.memoryCharLimit != null ? String(threadConfig.memoryCharLimit) : '';
    if (String(memoryCharLimit ?? '').trim() !== origMemoryCharLimit) return true;

    const origImageWindowSize = threadConfig?.imageWindowSize != null ? String(threadConfig.imageWindowSize) : '';
    if (String(imageWindowSize ?? '').trim() !== origImageWindowSize) return true;

    if (sequentialToolExecution !== getInitialSequentialToolExecution()) return true;

    const origDream = threadConfig?.dreaming ?? null;
    const origDreamEnabled = origDream?.enabled ?? false;
    const origDreamMinIntervalHours = origDream?.minIntervalHours != null ? String(origDream.minIntervalHours) : '';
    const origDreamMinIdleMinutes = origDream?.minIdleMinutes != null ? String(origDream.minIdleMinutes) : '';
    const origDreamMinTurnsSinceLast = origDream?.minTurnsSinceLast != null ? String(origDream.minTurnsSinceLast) : '';
    const origDreamModel = origDream?.model ?? '';
    const origDreamSystemPrompt = origDream?.systemPrompt ?? '';
    const origDreamKickoffPrompt = origDream?.kickoffPrompt ?? '';
    if (dreamEnabled !== origDreamEnabled) return true;
    if (String(dreamMinIntervalHours ?? '').trim() !== origDreamMinIntervalHours) return true;
    if (String(dreamMinIdleMinutes ?? '').trim() !== origDreamMinIdleMinutes) return true;
    if (String(dreamMinTurnsSinceLast ?? '').trim() !== origDreamMinTurnsSinceLast) return true;
    if (dreamModel !== origDreamModel) return true;
    if (dreamSystemPrompt !== origDreamSystemPrompt) return true;
    if (dreamKickoffPrompt !== origDreamKickoffPrompt) return true;

    const origHooksEnabled = threadConfig?.hooksEnabled ?? null;
    if ((hooksEnabled ?? null) !== origHooksEnabled) return true;
    const origHookOverrides = threadConfig?.hookOverrides ?? {};
    const origHookKeys = Object.keys(origHookOverrides);
    const curHookKeys = Object.keys(hookOverrides);
    if (origHookKeys.length !== curHookKeys.length) return true;
    for (const k of curHookKeys) {
      if (hookOverrides[k] !== origHookOverrides[k]) return true;
    }

    return false;
  }

  function checkToolCountAndSave() {
    const toolCount = effectiveToolCount;
    const callableCount = defaultToolsStore.callableThreadCount;
    if (toolCount + callableCount > 25 && !showToolWarning) {
      showToolWarning = true;
      return;
    }
    showToolWarning = false;
    handleSave();
  }

  async function handleSave() {
    saving = true;
    error = '';

    try {
      const updates: ThreadConfigUpdateRequest = {};

      // Instructions
      if (instructions.trim()) {
        updates.instructions = instructions.trim();
      } else {
        updates.clear_instructions = true;
      }

      // Disabled tools are authoritative thread overrides and must be preserved
      // even if the tool is not currently in the global default set.
      const effectiveDisabled = [...disabledTools];
      if (effectiveDisabled.length > 0) {
        updates.disabled_tools = effectiveDisabled;
      } else {
        updates.clear_disabled_tools = true;
      }

      // Enabled optional tools
      if (enabledTools.size > 0) {
        updates.enabled_tools = Array.from(enabledTools);
      } else {
        updates.clear_enabled_tools = true;
      }

      // Per-thread skill overrides
      if (threadEnabledSkills.size > 0) {
        updates.enabled_skills = Array.from(threadEnabledSkills);
      } else {
        updates.clear_enabled_skills = true;
      }
      if (threadDisabledSkills.size > 0) {
        updates.disabled_skills = Array.from(threadDisabledSkills);
      } else {
        updates.clear_disabled_skills = true;
      }

      // LLM config
      const hasLlm = threadDisplayProvider || llmModel || llmTemperature || llmMaxTokens ||
        llmContextLength || llmOllamaNumCtx ||
        llmExtendedThinking !== 'default' || llmReasoningEffort || llmThinkingDisplay ||
        llmUseModelDefaults !== 'default' || llmProviderRoute !== 'default' ||
        llmOpenAiApiMode !== 'default' || llmBaseUrl || llmApiKey ||
        compactThresholdMode !== 'default' || compactThresholdPct || compactThresholdTokens ||
        proactiveCompactEnabled !== 'default' || proactiveCompactIdleSeconds || proactiveCompactMinPct ||
        fallbackSwitchMode !== 'default' || refusalSwapMode !== 'default';

      if (hasLlm) {
        // Route keys (provider, model, URL, key, API mode, provider route)
        // come from the same pure derivation the mount-time seed and the
        // post-apply re-seed use, so a re-seeded form Saves back the route
        // it was seeded from (round trip pinned in threadLlmSeed.test.ts).
        const llm: Record<string, unknown> = {
          ...llmRouteConfigFrom(
            {
              threadDisplayProvider,
              llmProvider,
              llmModel,
              llmBaseUrl,
              llmApiKey,
              llmOpenAiApiMode,
              llmProviderRoute,
            },
            {
              savedBaseUrl: threadConfig?.llmConfig?.base_url,
              globalProvider: serverSettingsStore.provider || '',
            }
          ),
        };
        llm.temperature = llmTemperature ? parseFloat(llmTemperature) : null;
        llm.max_tokens = llmMaxTokens ? parseInt(llmMaxTokens, 10) : null;
        llm.context_length = llmContextLength ? parseInt(llmContextLength, 10) : null;
        llm.ollama_num_ctx = llmOllamaNumCtx ? parseInt(llmOllamaNumCtx, 10) : null;
        Object.assign(llm, threadReasoningPayload(llmExtendedThinking, llmReasoningEffort));
        llm.thinking_display = threadThinkingDisplayPayload(llmThinkingDisplay);
        if (llmUseModelDefaults !== 'default') {
          llm.use_model_defaults = llmUseModelDefaults === 'true';
        } else {
          llm.use_model_defaults = null;
        }
        llm.compact_threshold_mode = compactThresholdMode === 'default' ? null : compactThresholdMode;
        llm.compact_threshold = compactThresholdPct ? parseFloat(compactThresholdPct) : null;
        llm.compact_threshold_tokens = compactThresholdTokens ? parseInt(compactThresholdTokens, 10) : null;
        llm.compact_proactive_enabled = proactiveCompactEnabled === 'default'
          ? null
          : proactiveCompactEnabled === 'true';
        llm.compact_proactive_idle_seconds = proactiveCompactIdleSeconds
          ? parseInt(proactiveCompactIdleSeconds, 10)
          : null;
        llm.compact_proactive_min_pct = proactiveCompactMinPct
          ? parseInt(proactiveCompactMinPct, 10)
          : null;
        llm.fallback_switch_mode = fallbackSwitchMode === 'default' ? null : fallbackSwitchMode;
        llm.refusal_swap_mode = refusalSwapMode === 'default' ? null : refusalSwapMode;
        updates.llm_config = llm;
      } else {
        updates.clear_llm_config = true;
      }

      // System prompt
      if (systemPrompt.trim()) {
        updates.system_prompt = systemPrompt.trim();
      } else {
        updates.clear_system_prompt = true;
      }

      // Callable fields
      updates.callable = isCallable;
      if (isCallable) {
        updates.callable_name = callableName.trim() || null;
        updates.callable_description = callableDescription.trim() || null;
      }

      // Visibility / advanced
      updates.inject_todos_in_prompt = injectTodosInPrompt;
      updates.show_autonomous_prompts = showAutonomousPrompts;
      updates.show_prompt_metadata = showPromptMetadata;
      updates.telegram_autonomous_delivery = telegramAutonomousDelivery;
      updates.in_app_notification_level = inAppNotificationLevel;
      if (notificationProfile === null || notificationProfile === '') {
        updates.clear_notification_profile = true;
      } else {
        updates.notification_profile = notificationProfile;
      }
      const memoryLimitValue = String(memoryCharLimit ?? '').trim();
      if (memoryLimitValue) {
        updates.memory_char_limit = parseInt(memoryLimitValue, 10);
      } else {
        updates.clear_memory_char_limit = true;
      }
      const imageWindowValue = String(imageWindowSize ?? '').trim();
      if (imageWindowValue) {
        updates.image_window_size = parseInt(imageWindowValue, 10);
      } else {
        updates.clear_image_window_size = true;
      }
      if (sequentialToolExecution === 'default') {
        updates.clear_sequential_tool_execution = true;
      } else {
        updates.sequential_tool_execution = sequentialToolExecution === 'true';
      }
      if (dreamConfigNeedsSaving()) {
        updates.dreaming = {
          enabled: dreamEnabled,
          // Blank fields -> null: inherit the global dreaming defaults.
          min_interval_hours: optionalBoundedInt(dreamMinIntervalHours, 1, 168),
          min_idle_minutes: optionalBoundedInt(dreamMinIdleMinutes, 5, 10080),
          min_turns_since_last: optionalBoundedInt(dreamMinTurnsSinceLast, 1, 10000),
          model: dreamModel.trim() || null,
          system_prompt: dreamSystemPrompt.trim() || null,
          kickoff_prompt: dreamKickoffPrompt.trim() || null,
        };
      } else {
        updates.clear_dreaming = true;
      }

      // Lifecycle-hook per-thread enablement.
      if (hooksEnabled === null) {
        updates.clear_hooks_enabled = true;
      } else {
        updates.hooks_enabled = hooksEnabled;
      }
      if (Object.keys(hookOverrides).length > 0) {
        updates.hook_overrides = { ...hookOverrides };
      } else {
        updates.clear_hook_overrides = true;
      }

      const result = await threadConfigStore.updateConfig(thread.id, updates);
      // The write can change the effective model (or end a hold): refresh
      // the status bar and chips now, before the notepad save can fail (#440).
      void refreshLiveThreadState(thread.id);

      // The notepad is a standalone store (not part of ThreadConfig), so save it
      // separately when it changed. A char-limit violation surfaces as an error.
      if (notepad !== origNotepad) {
        const np = await api.updateThreadNotepad(thread.id, notepad);
        notepad = np.content;
        origNotepad = np.content;
        notepadCharLimit = np.charLimit;
      }

      if (isCallable && callableName.trim()) {
        threadsStore.applyBackendTitle(thread.id, callableName.trim());
      }
      threadsStore.updateThread(thread.id, {
        callable: result.callable,
        platform: platformAfterCallableChange(thread, result.callable),
      });

      onSaved(result);

      onClose();
    } catch (e) {
      error = humanizeErrorText(e, { action: 'save', resource: 'thread settings' });
    } finally {
      saving = false;
    }
  }

  // Revert an active fallback hold (mirrors /fallback revert): the PATCH
  // clear_active_fallback flag clears the hold and latches the model-facing
  // end note. The store refresh flows back into the threadConfig prop, so
  // the Model-tab row (and the chat-header chip) drop reactively; the
  // status bar names the model from context stats, which the shared refresh
  // re-reads (#440).
  let fallbackRevertBusy = $state(false);
  let fallbackRevertError = $state('');

  async function revertActiveFallback() {
    if (fallbackRevertBusy) return;
    fallbackRevertBusy = true;
    fallbackRevertError = '';
    try {
      await threadConfigStore.updateConfig(thread.id, { clear_active_fallback: true });
      void refreshLiveThreadState(thread.id);
    } catch (e) {
      fallbackRevertError = humanizeErrorText(e, { action: 'update', resource: 'the fallback hold' });
    } finally {
      fallbackRevertBusy = false;
    }
  }

  // The CLIProxy walkthrough applied a route SERVER-SIDE (apply-route,
  // scope=thread). The form's route fields are now stale, and Save re-sends
  // the whole llm_config, so re-seed them from the fresh config before the
  // user can Save over the route. Only route fields are touched: unsaved
  // edits elsewhere in the panel survive.
  function applyLlmRouteFields(fields: ThreadLlmRouteFields) {
    threadDisplayProvider = fields.threadDisplayProvider;
    llmProvider = fields.llmProvider;
    llmModel = fields.llmModel;
    llmBaseUrl = fields.llmBaseUrl;
    llmApiKey = fields.llmApiKey;
    llmOpenAiApiMode = fields.llmOpenAiApiMode;
    llmProviderRoute = fields.llmProviderRoute;
  }

  // Returns false when the reload failed: the route IS applied server-side
  // either way, but the form could not be re-seeded, so the Model tab must
  // not claim the form reflects it.
  async function handleRouteApplied(): Promise<boolean> {
    try {
      const fresh = await threadConfigStore.loadConfig(thread.id);
      applyLlmRouteFields(llmRouteFieldsFrom(fresh));
      // Hosts get the fresh config the same way they do after Save (the
      // threadConfig prop is store-backed, so hasChanges() reads clean).
      onSaved(fresh);
      void refreshLiveThreadState(thread.id);
      return true;
    } catch (e) {
      error = humanizeErrorText(e, { action: 'load', resource: 'the updated thread settings' });
      return false;
    }
  }

  // Reset every form field to its "no override" baseline. The notepad is the
  // agent's persistent memory (not a config override), so it is intentionally
  // left untouched here.
  function resetFormState() {
    instructions = '';
    systemPrompt = '';
    disabledTools = new Set();
    enabledTools = new Set();
    threadEnabledSkills = new Set();
    threadDisabledSkills = new Set();
    threadDisplayProvider = toThreadDisplayProvider('', undefined);
    llmProvider = '';
    llmModel = '';
    llmBaseUrl = '';
    llmApiKey = '';
    llmTemperature = '';
    llmMaxTokens = '';
    llmContextLength = '';
    llmOllamaNumCtx = '';
    llmExtendedThinking = 'default';
    llmReasoningEffort = '';
    llmThinkingDisplay = '';
    llmUseModelDefaults = 'default';
    llmProviderRoute = 'default';
    llmOpenAiApiMode = 'default';
    compactThresholdMode = 'default';
    compactThresholdPct = '';
    compactThresholdTokens = '';
    proactiveCompactEnabled = 'default';
    proactiveCompactIdleSeconds = '';
    proactiveCompactMinPct = '';
    fallbackSwitchMode = 'default';
    refusalSwapMode = 'default';
    isCallable = false;
    callableName = '';
    callableDescription = '';
    injectTodosInPrompt = false;
    showAutonomousPrompts = false;
    showPromptMetadata = false;
    telegramAutonomousDelivery = 'full';
    inAppNotificationLevel = 'notify_only';
    notificationProfile = null;
    memoryCharLimit = '';
    imageWindowSize = '';
    sequentialToolExecution = 'default';
    dreamEnabled = false;
    dreamMinIntervalHours = '';
    dreamMinIdleMinutes = '';
    dreamMinTurnsSinceLast = '';
    dreamModel = '';
    dreamSystemPrompt = '';
    dreamKickoffPrompt = '';
    dreamStatus = '';
    hooksEnabled = null;
    hookOverrides = {};
  }

  async function handleReset() {
    saving = true;
    error = '';
    try {
      await threadConfigStore.deleteConfig(thread.id);
      resetFormState();
      threadsStore.updateThread(thread.id, {
        callable: false,
        platform: platformAfterCallableChange(thread, false),
      });
      onSaved({
        threadId: thread.id,
        instructions: null,
        disabledTools: [],
        enabledTools: [],
        temporaryTools: {},
        enabledSkills: [],
        disabledSkills: [],
        llmConfig: null,
        systemPrompt: null,
        callable: false,
        callableName: null,
        callableDescription: null,
        injectTodosInPrompt: false,
        showAutonomousPrompts: false,
        showPromptMetadata: false,
        telegramAutonomousDelivery: 'full',
        inAppNotificationLevel: 'notify_only',
        notificationProfile: null,
        memoryCharLimit: null,
        imageWindowSize: null,
        sequentialToolExecution: null,
        createdAt: null,
        updatedAt: null,
        hasCustomizations: false,
      });

      void refreshLiveThreadState(thread.id);

      onClose();
    } catch (e) {
      error = humanizeErrorText(e, { action: 'reset', resource: 'thread settings' });
    } finally {
      saving = false;
    }
  }

  async function handleRunDream() {
    dreamRunning = true;
    dreamStatus = '';
    error = '';
    try {
      const result = await api.triggerThreadDream(thread.id, {
        model: dreamModel.trim() || null,
      });
      dreamStatus = `Started ${result.shadow_thread_id}`;
      await threadsStore.syncFromBackend();
    } catch (e) {
      error = humanizeErrorText(e, { action: 'start', resource: 'dreaming' });
    } finally {
      dreamRunning = false;
    }
  }

  // Mounted-when-open (the host conditionally renders this panel), so the
  // overlay layer registers on mount. Escape acts only when this is the
  // topmost open overlay: the Model tab's CLIProxy route modal stacks on
  // top, and Escape there must close the modal, not this panel with its
  // unsaved edits (see $lib/utils/overlayStack).
  let layer: symbol | null = null;

  $effect(() => {
    const id = pushOverlay('thread-settings');
    layer = id;
    return () => {
      removeOverlay(id);
      layer = null;
    };
  });

  function handleKeydown(e: KeyboardEvent) {
    if (e.key === 'Escape' && layer && isTopOverlay(layer)) onClose();
  }
</script>

<svelte:window onkeydown={handleKeydown} />

<div class="modal-backdrop">
  <button
    class="modal-backdrop-button"
    type="button"
    tabindex="-1"
    aria-label="Close thread settings"
    onclick={onClose}
  ></button>
  <div class="modal-panel" role="dialog" aria-modal="true" aria-labelledby="thread-settings-title" tabindex="-1" use:trapFocus>
    <div class="modal-header">
      <div class="header-row">
        <div class="header-titles">
          <h2 id="thread-settings-title">Thread Settings</h2>
          <span class="modal-subtitle">{thread.title}</span>
        </div>
        <span class="header-model" data-tooltip="Effective model for this thread">
          <span class="header-model-label">Model</span>
          <span class="header-model-value">{effectiveModelLabel}</span>
          {#if modelInherited}<span class="header-model-tag">global default</span>{/if}
        </span>
        <button class="close-btn" onclick={onClose} type="button" aria-label="Close">
          <Icon name="x" size={18} />
        </button>
      </div>
      <p class="scope-line">Overrides apply to this thread only. Unset fields inherit your global defaults.</p>
    </div>

    <div class="modal-body">
      <aside class="settings-sidebar" aria-label="Thread settings sections">
        <!-- Inner div hosts the tablist widget role; <aside> keeps its
             complementary landmark semantic for AT users navigating
             by landmarks. -->
        <div class="settings-sidebar-inner" role="tablist" aria-label="Thread settings sections" aria-orientation="vertical">
          {#each NAV_GROUPS as group, gi (group.label)}
            <div class="nav-group" role="group" aria-labelledby={`thread-nav-group-${gi}`}>
              <span class="nav-group-label section-label" id={`thread-nav-group-${gi}`}>{group.label}</span>
              {#each group.items as item (item.id)}
                <button
                  id={`thread-tab-${item.id}`}
                  class="nav-item"
                  class:active={activeTab === item.id}
                  onclick={() => (activeTab = item.id)}
                  type="button"
                  role="tab"
                  aria-selected={activeTab === item.id}
                  aria-controls="thread-settings-tabpanel"
                >
                  <Icon name={item.icon} size={14} />
                  <span class="nav-item-label">{item.label}</span>
                  {#if navCustomized[item.id]}<span class="nav-dot" aria-hidden="true"></span>{/if}
                </button>
              {/each}
            </div>
          {/each}
        </div>
      </aside>

      <main class="settings-content">
        <!-- Inner div carries the tabpanel widget role so the <main>
             landmark is preserved for AT navigation. -->
        <div
          class="settings-content-inner"
          id="thread-settings-tabpanel"
          role="tabpanel"
          aria-labelledby={`thread-tab-${activeTab}`}
          tabindex="0"
        >
        {#key contentKey}
          <div class="tab-fade" in:fly={TAB_FADE}>
            {#if activeTab === 'behavior'}
              <BehaviorConfigTab
                bind:instructions
                bind:systemPrompt
                bind:injectTodosInPrompt
                bind:showAutonomousPrompts
                bind:showPromptMetadata
              />
            {:else if activeTab === 'memory'}
              <MemoryConfigTab
                bind:notepad
                {notepadLoaded}
                {notepadCharLimit}
                bind:memoryCharLimit
                globalMemoryLimit={serverSettingsStore.memoryCharLimit}
                teamId={threadConfig?.callableTeamId ?? null}
                teamName={threadConfig?.callableTeamName ?? null}
              />
            {:else if isModelPage(activeTab)}
              <ModelConfigTab
                section={modelSection}
                bind:threadDisplayProvider
                bind:llmProvider
                bind:llmModel
                bind:llmBaseUrl
                bind:llmApiKey
                bind:llmTemperature
                bind:llmMaxTokens
                bind:llmContextLength
                bind:llmOllamaNumCtx
                bind:llmExtendedThinking
                bind:llmReasoningEffort
                bind:llmThinkingDisplay
                bind:llmUseModelDefaults
                bind:llmProviderRoute
                bind:llmOpenAiApiMode
                bind:compactThresholdMode
                bind:compactThresholdPct
                bind:compactThresholdTokens
                bind:proactiveCompactEnabled
                bind:proactiveCompactIdleSeconds
                bind:proactiveCompactMinPct
                bind:fallbackSwitchMode
                bind:refusalSwapMode
                bind:imageWindowSize
                activeFallback={threadConfig?.activeLlmFallback ?? null}
                {fallbackRevertBusy}
                {fallbackRevertError}
                onRevertFallback={revertActiveFallback}
                threadId={thread.id}
                threadTitle={thread.title}
                onRouteApplied={handleRouteApplied}
              />
            {:else if activeTab === 'tools-native' || activeTab === 'tools-mcp'}
              {#if toolSection === 'mcp'}
                <ToolsConfigTab
                  section="mcp"
                  threadId={thread.id}
                  bind:disabledTools
                  bind:enabledTools
                  temporaryTools={threadConfig?.temporaryTools}
                  bind:query={toolSearchMcp}
                  bind:expanded={toolsExpandedMcp}
                  bind:collapsed={toolsCollapsedMcp}
                  bind:enabledOpen={toolsEnabledOpenMcp}
                  bind:availableOpen={toolsAvailableOpenMcp}
                />
              {:else}
                <ToolsConfigTab
                  section="native"
                  threadId={thread.id}
                  bind:disabledTools
                  bind:enabledTools
                  temporaryTools={threadConfig?.temporaryTools}
                  bind:query={toolSearchNative}
                  bind:expanded={toolsExpandedNative}
                  bind:collapsed={toolsCollapsedNative}
                  bind:enabledOpen={toolsEnabledOpenNative}
                  bind:availableOpen={toolsAvailableOpenNative}
                />
              {/if}
            {:else if activeTab === 'skills'}
              <SkillsConfigTab
                bind:threadEnabledSkills
                bind:threadDisabledSkills
              />
            {:else if activeTab === 'dreaming'}
              <DreamingConfigTab
                bind:dreamEnabled
                bind:dreamMinIntervalHours
                bind:dreamMinIdleMinutes
                bind:dreamMinTurnsSinceLast
                bind:dreamModel
                bind:dreamSystemPrompt
                bind:dreamKickoffPrompt
                lastDreamAt={threadConfig?.dreaming?.lastDreamAt}
                {dreamRunning}
                {dreamStatus}
                {saving}
                hasUnsavedChanges={hasChanges()}
                onRunDream={handleRunDream}
              />
            {:else if activeTab === 'hooks'}
              <HooksConfigTab
                {thread}
                bind:hooksEnabled
                bind:hookOverrides
              />
            {:else if activeTab === 'agent'}
              <AgentConfigTab
                bind:isCallable
                bind:callableName
                bind:callableDescription
                bind:sequentialToolExecution
              />
            {:else if activeTab === 'connections'}
              <ConnectionsConfigTab
                {thread}
                bind:telegramAutonomousDelivery
                bind:inAppNotificationLevel
                bind:notificationProfile
              />
            {/if}
          </div>
        {/key}
        </div>
      </main>
    </div>

    {#if error}
      <div class="error-bar">{error}</div>
    {/if}

    <div class="modal-footer">
      <button class="btn-reset" onclick={handleReset} disabled={saving} type="button">
        Reset thread to defaults
      </button>
      <div class="footer-right">
        <Button variant="ghost" onclick={onClose} disabled={saving}>
          Cancel
        </Button>
        <Button
          variant="primary"
          onclick={checkToolCountAndSave}
          disabled={saving || !hasChanges()}
        >
          {saving ? 'Saving…' : 'Save Changes'}
        </Button>
      </div>
    </div>
  </div>
</div>

{#if showToolWarning}
  <ToolCountWarning
    toolCount={effectiveToolCount}
    callableCount={defaultToolsStore.callableThreadCount}
    onContinue={() => { showToolWarning = false; handleSave(); }}
    onGoBack={() => { showToolWarning = false; }}
  />
{/if}

<style>
  .modal-backdrop {
    position: fixed;
    inset: 0;
    background: rgba(0, 0, 0, 0.5);
    display: flex;
    align-items: center;
    justify-content: center;
    padding: var(--spacing-xl);
    box-sizing: border-box;
    z-index: 1000;
  }

  .modal-backdrop-button {
    position: absolute;
    inset: 0;
    padding: 0;
    border: 0;
    background: transparent;
  }

  .modal-panel {
    position: relative;
    background: var(--bg-base);
    border-radius: var(--radius-lg);
    /* Viewport-adaptive between a floor and a ceiling, matching Global
       Settings: bigger windows get a bigger panel, ultrawides stop at the
       cap, small laptops clamp down. Size depends only on the window, never
       on content, so tabs never resize the panel. */
    width: clamp(720px, 72vw, 1240px);
    height: clamp(560px, 82vh, 920px);
    max-width: 94vw;
    max-height: 90vh;
    display: flex;
    flex-direction: column;
    /* §7 — floating modal panel: shadow alone defines elevation; border
       would be redundant chrome. Tokenized to --shadow-xl. */
    box-shadow: var(--shadow-xl);
    box-sizing: border-box;
    overflow: hidden;
  }

  /* Header — plain and thread-scoped: title + thread name on the left, the
     effective model as quiet bold text on the right, then a one-line scope
     note. No accent fills. */
  .modal-header {
    flex-shrink: 0;
    padding: 14px var(--spacing-lg) 12px;
    background: var(--bg-elevated);
    border-bottom: 1px solid var(--border-default);
  }

  .header-row {
    display: flex;
    align-items: baseline;
    gap: var(--spacing-md);
  }

  .header-titles {
    display: flex;
    align-items: baseline;
    gap: var(--spacing-sm);
    min-width: 0;
    flex: 1;
  }

  .modal-header h2 {
    margin: 0;
    font-size: var(--font-size-base);
    font-weight: 600;
    color: var(--text-primary);
    letter-spacing: -0.005em;
    flex-shrink: 0;
  }

  .modal-subtitle {
    font-size: var(--font-size-sm);
    color: var(--text-muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .header-model {
    display: inline-flex;
    align-items: baseline;
    gap: 6px;
    flex-shrink: 0;
    max-width: 340px;
    white-space: nowrap;
    overflow: hidden;
  }

  .header-model-label {
    font-size: var(--font-size-xs);
    color: var(--text-muted);
  }

  .header-model-value {
    font-size: var(--font-size-sm);
    font-weight: 600;
    color: var(--text-primary);
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .header-model-tag {
    font-size: var(--font-size-xs);
    color: var(--text-muted);
  }

  .close-btn {
    display: flex;
    align-items: center;
    justify-content: center;
    width: 28px;
    height: 28px;
    border-radius: var(--radius-sm);
    color: var(--text-muted);
    flex-shrink: 0;
    transition: color var(--transition-fast), background var(--transition-fast);
  }

  .close-btn:hover {
    color: var(--text-primary);
    background: var(--bg-hover);
  }

  .scope-line {
    margin: 8px 0 0;
    font-size: var(--font-size-xs);
    color: var(--text-muted);
    line-height: 1.4;
  }

  /* Two-column body: a global-style vertical nav sidebar on the left, the
     active section's content (the single scroll surface) on the right. */
  .modal-body {
    display: flex;
    flex: 1;
    min-height: 0;
  }

  /* Sidebar mirrors the global Settings panel's nav idiom (grouped nav-items)
     so the two menus share one navigation language; only the layout around it
     differs (this panel keeps its thread header + Save/Reset footer).
     The flex layout moved to .settings-sidebar-inner so <aside> can remain a
     complementary landmark while the inner div carries role="tablist". */
  .settings-sidebar {
    flex: 0 0 220px;
    padding: var(--spacing-md) var(--spacing-sm) var(--spacing-lg) var(--spacing-md);
    border-right: 1px solid var(--border-subtle);
    background: var(--bg-base);
    overflow-y: auto;
  }

  .settings-sidebar-inner {
    display: flex;
    flex-direction: column;
    /* Same density as the global Settings sidebar. */
    gap: var(--spacing-md);
  }

  .nav-group {
    display: flex;
    flex-direction: column;
    gap: 2px;
  }

  .nav-group-label {
    /* type role from global .section-label; keep 3xs size for dense nav */
    font-size: var(--font-size-3xs);
    padding: 0 var(--spacing-sm) 4px;
  }

  .nav-item {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 5px 10px;
    background: transparent;
    border: none;
    border-radius: var(--radius-md);
    color: var(--text-secondary);
    font-size: var(--font-size-sm);
    font-weight: 500;
    cursor: pointer;
    text-align: left;
    transition: background var(--transition-fast), color var(--transition-fast);
  }

  .nav-item :global(svg) {
    flex-shrink: 0;
    color: var(--text-muted);
    transition: color var(--transition-fast);
  }

  .nav-item:hover {
    background: var(--bg-hover);
    color: var(--text-primary);
  }
  .nav-item:hover :global(svg) {
    color: var(--text-secondary);
  }

  .nav-item.active {
    background: var(--bg-elevated-2);
    color: var(--text-primary);
  }
  .nav-item.active :global(svg) {
    color: var(--accent-primary);
  }

  .nav-item-label {
    flex: 1;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .nav-dot {
    width: 5px;
    height: 5px;
    border-radius: 50%;
    background: var(--text-muted);
    flex-shrink: 0;
  }

  /* The settings scroll standard (shared with SettingsPanel): this column is
     the ONE scroll surface for every tab, scrollbar flush at the panel edge;
     tab bodies flow and never create their own vertical scroll region.
     No scrollbar-width here: that switches WebView2/Chromium to the standard
     (white) scrollbar and ignores the app's global ::-webkit-scrollbar theme.
     Letting it inherit keeps the themed thin scrollbar. The tab bodies supply
     their own padding, so the content column adds none. */
  .settings-content {
    flex: 1;
    min-width: 0;
    overflow-y: auto;
  }

  /* Footer */
  .modal-footer {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: var(--spacing-md) var(--spacing-lg);
    border-top: 1px solid var(--border-default);
    background: var(--bg-elevated);
    flex-shrink: 0;
  }

  .footer-right {
    display: flex;
    gap: var(--spacing-sm);
  }

  /* The one footer action the shared <Button> can't express: ghost anatomy
     with a danger hover. Values mirror the component's .btn/.btn-md/.btn-ghost. */
  .btn-reset {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    padding: var(--spacing-sm) var(--spacing-md);
    font-size: var(--font-size-base);
    font-weight: 500;
    border: none;
    border-radius: var(--radius-md);
    background: transparent;
    color: var(--text-secondary);
    cursor: pointer;
    transition: all var(--transition-fast);
    white-space: nowrap;
  }

  .btn-reset:hover:not(:disabled) {
    color: var(--error);
    background: color-mix(in srgb, var(--error) 8%, transparent);
  }

  .btn-reset:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }

  .btn-reset:focus-visible {
    outline: 2px solid var(--accent-primary);
    outline-offset: 2px;
  }

  .error-bar {
    padding: var(--spacing-sm) var(--spacing-lg);
    background: color-mix(in srgb, var(--error) 15%, transparent);
    color: var(--error);
    font-size: var(--font-size-sm);
    flex-shrink: 0;
  }
</style>
