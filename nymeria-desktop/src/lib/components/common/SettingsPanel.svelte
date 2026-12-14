<script lang="ts">
  import { onMount, tick, untrack } from 'svelte';
  import { fly } from 'svelte/transition';
  import { TAB_FADE } from '$lib/utils/transitions';
  import { countChangedFields } from '$lib/utils/settingsDirty';
  import {
    MODEL_NAV_GROUP_LABEL,
    MODEL_PAGES,
    PROVIDERS_PAGE,
    countModelChangesByPage,
    isModelPage,
    modelSectionFor,
    normalizeGlobalSettingsTab,
    type GlobalAgentField,
    type GlobalAgentWireKey,
    type GlobalModelField,
    type GlobalModelWireKey,
    type ModelPageId,
  } from '$lib/utils/settingsLayout';
  import {
    globalReasoningChoice,
    globalThinkingDisplayChoice,
    globalThinkingDisplayPayload,
    type ThinkingDisplayMode,
  } from '$lib/utils/reasoningEffort';
  import { applyChatBubblePreference, readChatBubblePreference } from '$lib/utils/chatBubbles';
  import { configStore } from '$lib/stores/config.svelte';
  import { defaultToolsStore } from '$lib/stores/defaultTools.svelte';
  import { connectionsStore } from '$lib/stores/connections.svelte';
  import { uiStore } from '$lib/stores/ui.svelte';
  import { api, probeConnection } from '$lib/services/api.svelte';
  import { versionSkewNote } from '$lib/utils/versionSkew';
  import { humanizeErrorText } from '$lib/services/api/humanizeError';
  import { threadsStore } from '$lib/stores/threads.svelte';
  import type {
    ServerSettings,
    ServerSettingsUpdate,
    LLMProvider,
    OpenAIApiMode,
    LogLevel,
    ThemeName,
    SavedConnection,
    LLMProviderSpec,
    ProviderRoute,
  } from '$lib/types';
  import { getThemeList, getThemePreviewColors } from '$lib/themes';
  import { modelsStore } from '$lib/stores/models.svelte';
  import { serverSettingsStore } from '$lib/stores/serverSettings.svelte';
  import { createBackendScopedValue } from '$lib/stores/backendScopedValue.svelte';
  import Button from './Button.svelte';
  import Icon from './Icon.svelte';
  import InlineLoader from './InlineLoader.svelte';
  import { CredentialManagerPanel } from '../credentials';
  import { MCPManagementPanel, ToolManagementPanel } from '../tools';
  import SkillsPanel from '../skills/SkillsPanel.svelte';
  import NotificationsPanel from '../notifications/NotificationsPanel.svelte';
  import SystemPromptEditor from './SystemPromptEditor.svelte';
  import DreamPromptEditor from './DreamPromptEditor.svelte';
  import GlobalMemoryEditor from './GlobalMemoryEditor.svelte';
  import ProvidersPage from './ProvidersPage.svelte';
  import GlobalAgentSettings from './GlobalAgentSettings.svelte';
  import GlobalModelSettings from './GlobalModelSettings.svelte';
  import SettingsField from './SettingsField.svelte';
  import SettingsSection from './SettingsSection.svelte';
  import SliderField from './SliderField.svelte';
  import { AccountTab, UsersTab } from '../account';
  import { backendProcessStore } from '$lib/stores/backendProcess.svelte';
  import { keepAvailableModelsLoaded, refreshAvailableModels } from '$lib/stores/availableModels.svelte';
  import {
    DEFAULT_CLIPROXY_BASE_URL,
    DEFAULT_LOCAL_BASE_URL,
    DEFAULT_OPENAI_CLIPROXY_BASE_URL,
    buildProviderGroups,
    fromSettingsDisplayProvider as fromDisplayProvider,
    isLocalBaseUrl,
    isManagedBaseUrl,
    toSettingsDisplayProvider as toDisplayProvider,
  } from '$lib/utils/providerMapping';
  import type { SettingsDisplayProvider as DisplayProvider } from '$lib/utils/providerMapping';
  import {
    coerceProviderRoute,
    hasRouteChoice,
  } from '$lib/utils/providerRoutes';

  interface Props {
    initialTab?: string;
  }

  let { initialTab }: Props = $props();

  // Connection settings
  let apiUrl = $state(configStore.apiUrl);
  let apiKey = $state(configStore.apiKey);

  // Saved connections UI state
  let showSaveInput = $state(false);
  let saveConnectionName = $state('');
  let editingConnectionId = $state<string | null>(null);
  let editingName = $state('');

  function shouldReplaceBaseUrlForProvider(): boolean {
    return !llmBaseUrl || isManagedBaseUrl(llmBaseUrl);
  }

  // Server settings
  // The GET /settings snapshot the server tabs' forms are seeded from, and
  // that a tab's Save sends back whole. It belongs to the backend it came
  // from: every identity reload hook (any connection switch, including an
  // edit of the active saved entry) drops it, and the load effect below
  // reseeds from the new backend (#242).
  const serverSettingsSource = createBackendScopedValue<{
    settings: ServerSettings;
    catalog: LLMProviderSpec[];
  }>('server settings');
  onMount(() => serverSettingsSource.attach());
  let serverSettings = $derived(serverSettingsSource.value?.settings ?? null);
  let displayProvider = $state<DisplayProvider>('anthropic_proxy');
  let llmProvider = $state<LLMProvider>('anthropic');
  let llmProviderRoute = $state<ProviderRoute | null>(null);
  let llmModel = $state('claude-sonnet-4-20250514');
  // Optional background model: utility work and background sub-agents; blank
  // turns those features off. A model id or provider:model; the optional
  // base-URL override points it at a local server or CLIProxy independently
  // of the main provider.
  let llmBackgroundModel = $state('');
  let llmBackgroundBaseUrl = $state('');
  let llmFallbackModels = $state(''); // comma/newline-separated provider:model entries
  let llmFallbackHoldSeconds = $state(7200);
  // Fallback consent (llm-fallback-consent Phase 2): whether a model switch
  // asks first, and how long the in-chat prompt waits before auto-swapping.
  let llmFallbackSwitchMode = $state<'auto' | 'ask'>('auto');
  let llmFallbackPromptTimeoutSeconds = $state(180);
  let llmRefusalSwapMode = $state<'off' | 'ask' | 'auto'>('ask');
  let llmTemperature = $state(1);
  // Advanced LLM settings
  let llmMaxTokens = $state<number | null>(null);
  let llmTopP = $state<number | null>(null);
  let llmTopK = $state<number | null>(null);
  let llmFrequencyPenalty = $state<number | null>(null);
  let llmPresencePenalty = $state<number | null>(null);
  let llmReasoningEffort = $state<string | null>(null);
  let llmExtendedThinking = $state(false);
  let llmThinkingDisplay = $state<ThinkingDisplayMode>('summarized');
  let dynamicToolBinding = $state(false);
  let sequentialToolExecution = $state(false);
  let llmUseModelDefaults = $state(false);
  let llmBaseUrl = $state('');
  let llmContextLength = $state<number | null | undefined>(null);
  let llmOllamaNumCtx = $state<number | null | undefined>(null);
  let openaiApiMode = $state<OpenAIApiMode>('responses');
  // Agent settings
  let contextManagement = $state<string>('auto_compact');
  let compactThreshold = $state(0.8);
  let compactThresholdMode = $state<'percentage' | 'tokens'>('percentage');
  // number | null: an emptied number input binds null (saved as "no change").
  let compactThresholdTokens = $state<number | null>(100000);
  let idleCompactEnabled = $state(false);
  let idleCompactAfterSeconds = $state<number | null>(210);
  let idleCompactMinMode = $state<'tokens' | 'percentage'>('tokens');
  let idleCompactMinTokens = $state<number | null>(100000);
  let idleCompactMinPct = $state(85);
  let idleCompactCacheAware = $state(false);
  let slidingWindowCycles = $state(5);
  let globalMemoryCharLimit = $state(22000);
  let threadMemoryCharLimit = $state(42000);
  let teamMemoryCharLimit = $state(32000);
  let logLevel = $state<LogLevel>('INFO');
  let watchdogEnabled = $state(true);
  let watchdogIntervalMinutes = $state(5);
  let todoStalenessMinutes = $state(20);

  // RAG engine (server-wide, admin)
  let embeddingProvider = $state<string>('openai');
  let embeddingModel = $state<string>('text-embedding-3-small');
  let embeddingDimensions = $state<number | null | undefined>(null);
  let ragEmbedToolResults = $state(true);
  let ragRerankProvider = $state<string>('llm');
  let ragRerankModel = $state<string>('');
  // RAG (per-user) — loaded/saved via the per-user /users/{id}/rag/settings API
  let ragEnabled = $state(true);
  let ragMaxChunks = $state(5);
  let ragIncludeConversations = $state(true);
  let ragIncludeMemories = $state(false);
  let ragIncludeTodos = $state(true);
  let ragIncludeTools = $state(true);
  let ragAutoFlush = $state(true);
  let ragRetrievalMode = $state<string>('hybrid');
  let ragRerankEnabled = $state(false);
  let ragUserLoading = $state(false);
  let ragUserSaving = $state(false);
  let ragUserMessage = $state('');
  let ragUserStatus = $state<'idle' | 'success' | 'error'>('idle');
  let ragUserLoaded = $state(false);

  // Dreaming defaults (global fallbacks a per-thread Dreaming tab overrides)
  let dreamDefaultMinIntervalHours = $state(6);
  let dreamDefaultMinIdleMinutes = $state(30);
  let dreamDefaultMinTurnsSinceLast = $state(10);
  let dreamDefaultModel = $state('');

  // Voice settings
  let ttsProvider = $state<string>('none');
  let ttsBaseUrl = $state('');
  let ttsModel = $state('tts-1-hd');
  let ttsVoice = $state('nova');
  let ttsOutputFormat = $state('mp3');
  let ttsSpeed = $state(1.0);
  let sttProvider = $state<string>('none');
  let sttBaseUrl = $state('');
  let sttModel = $state('gpt-4o-mini-transcribe');
  let sttLanguage = $state('');
  let voiceDefaultThreadId = $state('');

  let providerCatalog = $state<LLMProviderSpec[]>([]);
  // Tier-grouped picker options. Built reactively from the catalog so backend
  // tier changes (or notes_for_user updates) flow through without a redeploy.
  // Falls back to an unverified-only grouping until the catalog loads.
  let settingsProviderGroups = $derived(buildProviderGroups(providerCatalog));

  // Theme settings
  let selectedTheme = $state<ThemeName>(configStore.theme);
  const themeList = getThemeList();

  // Font picker (testing-only, persisted in localStorage)
  const FONT_STORAGE_KEY = 'nymeria_font_family';
  const SYSTEM_STACK = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif";
  const fontOptions = [
    { id: 'geist', name: 'Geist', description: 'Current — clean, modern (Vercel)', stack: `'Geist', ${SYSTEM_STACK}` },
    { id: 'system', name: 'System default', description: 'Original — Segoe UI on Windows', stack: SYSTEM_STACK },
    { id: 'inter', name: 'Inter', description: 'Crisp, neutral (Linear, Notion)', stack: `'Inter', ${SYSTEM_STACK}` },
    { id: 'outfit', name: 'Outfit', description: 'Friendly geometric sans', stack: `'Outfit', ${SYSTEM_STACK}` },
    { id: 'dm-sans', name: 'DM Sans', description: 'Soft modern grotesque', stack: `'DM Sans', ${SYSTEM_STACK}` },
    { id: 'jakarta', name: 'Plus Jakarta Sans', description: 'Slightly condensed, modern', stack: `'Plus Jakarta Sans', ${SYSTEM_STACK}` },
    { id: 'manrope', name: 'Manrope', description: 'Rounded, approachable', stack: `'Manrope', ${SYSTEM_STACK}` },
  ];

  function detectInitialFontId(): string {
    if (typeof localStorage === 'undefined') return 'geist';
    const stored = localStorage.getItem(FONT_STORAGE_KEY);
    if (!stored) return 'geist';
    const match = fontOptions.find((opt) => opt.stack === stored);
    return match?.id ?? 'geist';
  }

  let selectedFontId = $state(detectInitialFontId());

  function handleFontChange(id: string) {
    const opt = fontOptions.find((o) => o.id === id);
    if (!opt) return;
    selectedFontId = id;
    if (typeof document !== 'undefined') {
      if (id === 'geist') {
        // Default — clear the override so the stylesheet's --font-sans applies
        document.documentElement.style.removeProperty('--font-sans');
      } else {
        document.documentElement.style.setProperty('--font-sans', opt.stack);
      }
    }
    if (typeof localStorage !== 'undefined') {
      if (id === 'geist') localStorage.removeItem(FONT_STORAGE_KEY);
      else localStorage.setItem(FONT_STORAGE_KEY, opt.stack);
    }
  }

  // Heading font picker (testing-only, persisted in localStorage). Same
  // pattern as the body font picker above but applies to h1–h4 elements via
  // the --font-heading CSS variable. The default ("default") clears the
  // override so headings inherit --font-sans — i.e. the single-font system
  // with the widened weight ramp. The non-default options pair a distinct
  // heading font with the body font per DESIGN.md §1.
  const HEADING_FONT_STORAGE_KEY = 'nymeria_heading_font';
  const headingFontOptions = [
    { id: 'default', name: 'Default (matches body)', description: 'Single-font system — Geist for everything, widened weight ramp', stack: '' },
    { id: 'sora', name: 'Sora', description: 'Clean geometric, contemporary feel', stack: `'Sora', ${SYSTEM_STACK}` },
    { id: 'albert-sans', name: 'Albert Sans', description: 'Modern professional, subtle distinction from body', stack: `'Albert Sans', ${SYSTEM_STACK}` },
    { id: 'space-grotesk', name: 'Space Grotesk', description: 'Slightly geometric, characterful', stack: `'Space Grotesk', ${SYSTEM_STACK}` },
    { id: 'instrument-serif', name: 'Instrument Serif', description: 'Editorial serif — distinctive, italics available', stack: `'Instrument Serif', Georgia, serif` },
  ];

  function detectInitialHeadingFontId(): string {
    if (typeof localStorage === 'undefined') return 'default';
    const stored = localStorage.getItem(HEADING_FONT_STORAGE_KEY);
    if (!stored) return 'default';
    const match = headingFontOptions.find((opt) => opt.stack === stored);
    return match?.id ?? 'default';
  }

  let selectedHeadingFontId = $state(detectInitialHeadingFontId());

  function handleHeadingFontChange(id: string) {
    const opt = headingFontOptions.find((o) => o.id === id);
    if (!opt) return;
    selectedHeadingFontId = id;
    if (typeof document !== 'undefined') {
      if (id === 'default') {
        // Default — clear the override so headings inherit --font-sans
        document.documentElement.style.removeProperty('--font-heading');
      } else {
        document.documentElement.style.setProperty('--font-heading', opt.stack);
      }
    }
    if (typeof localStorage !== 'undefined') {
      if (id === 'default') localStorage.removeItem(HEADING_FONT_STORAGE_KEY);
      else localStorage.setItem(HEADING_FONT_STORAGE_KEY, opt.stack);
    }
  }

  // Logo font picker (testing-only, persisted in localStorage). Same pattern
  // as the body font picker above but applies to the .logo element via the
  // --font-logo CSS variable. The default ("system") matches the original
  // --font-logo declaration in app.css.
  const LOGO_FONT_STORAGE_KEY = 'nymeria_logo_font';
  const logoFontOptions = [
    { id: 'system', name: 'System default', description: 'Original — Segoe UI on Windows', stack: SYSTEM_STACK },
    { id: 'ibm-plex-sans', name: 'IBM Plex Sans', description: 'Corporate, technical, polished', stack: `'IBM Plex Sans', ${SYSTEM_STACK}` },
    { id: 'archivo', name: 'Archivo', description: 'Strong professional grotesque', stack: `'Archivo', ${SYSTEM_STACK}` },
    { id: 'albert-sans', name: 'Albert Sans', description: 'Clean modern professional', stack: `'Albert Sans', ${SYSTEM_STACK}` },
    { id: 'space-grotesk', name: 'Space Grotesk', description: 'Modern, slightly geometric', stack: `'Space Grotesk', ${SYSTEM_STACK}` },
    { id: 'sora', name: 'Sora', description: 'Clean geometric, contemporary', stack: `'Sora', ${SYSTEM_STACK}` },
    { id: 'orbitron', name: 'Orbitron', description: 'Futuristic sci-fi OS feel', stack: `'Orbitron', ${SYSTEM_STACK}` },
    { id: 'rajdhani', name: 'Rajdhani', description: 'Narrow, technical', stack: `'Rajdhani', ${SYSTEM_STACK}` },
    { id: 'exo-2', name: 'Exo 2', description: 'Semi-rounded sci-fi', stack: `'Exo 2', ${SYSTEM_STACK}` },
    { id: 'unbounded', name: 'Unbounded', description: 'Distinctive geometric display', stack: `'Unbounded', ${SYSTEM_STACK}` },
  ];

  function detectInitialLogoFontId(): string {
    if (typeof localStorage === 'undefined') return 'system';
    const stored = localStorage.getItem(LOGO_FONT_STORAGE_KEY);
    if (!stored) return 'system';
    const match = logoFontOptions.find((opt) => opt.stack === stored);
    return match?.id ?? 'system';
  }

  let selectedLogoFontId = $state(detectInitialLogoFontId());

  function handleLogoFontChange(id: string) {
    const opt = logoFontOptions.find((o) => o.id === id);
    if (!opt) return;
    selectedLogoFontId = id;
    if (typeof document !== 'undefined') {
      if (id === 'system') {
        // Default — clear the override so the stylesheet's --font-logo applies
        document.documentElement.style.removeProperty('--font-logo');
      } else {
        document.documentElement.style.setProperty('--font-logo', opt.stack);
      }
    }
    if (typeof localStorage !== 'undefined') {
      if (id === 'system') localStorage.removeItem(LOGO_FONT_STORAGE_KEY);
      else localStorage.setItem(LOGO_FONT_STORAGE_KEY, opt.stack);
    }
  }

  // Logo size / weight / opacity steppers (testing-only). Each control writes
  // a CSS custom property on :root and persists to localStorage. The same
  // values are applied by a preload script in app.html so there's no flash.
  const LOGO_SIZE_KEY = 'nymeria_logo_size';
  const LOGO_WEIGHT_NAME_KEY = 'nymeria_logo_weight_name';
  const LOGO_WEIGHT_OS_KEY = 'nymeria_logo_weight_os';
  const LOGO_OPACITY_NAME_KEY = 'nymeria_logo_opacity_name';
  const LOGO_OPACITY_OS_KEY = 'nymeria_logo_opacity_os';

  const LOGO_SIZE_DEFAULT = 20; // matches --font-size-xl (1.25rem)
  const LOGO_SIZE_MIN = 12;
  const LOGO_SIZE_MAX = 36;

  const LOGO_WEIGHT_NAME_DEFAULT = 700;
  const LOGO_WEIGHT_OS_DEFAULT = 300;
  const LOGO_WEIGHT_STEPS = [300, 400, 500, 600, 700];

  const LOGO_OPACITY_DEFAULT = 100; // percent
  const LOGO_OPACITY_MIN = 10;
  const LOGO_OPACITY_MAX = 100;

  function readNum(key: string, fallback: number): number {
    if (typeof localStorage === 'undefined') return fallback;
    const raw = localStorage.getItem(key);
    if (raw === null) return fallback;
    const n = Number(raw);
    return Number.isFinite(n) ? n : fallback;
  }

  let logoSize = $state(readNum(LOGO_SIZE_KEY, LOGO_SIZE_DEFAULT));
  let logoWeightName = $state(readNum(LOGO_WEIGHT_NAME_KEY, LOGO_WEIGHT_NAME_DEFAULT));
  let logoWeightOs = $state(readNum(LOGO_WEIGHT_OS_KEY, LOGO_WEIGHT_OS_DEFAULT));
  let logoOpacityName = $state(readNum(LOGO_OPACITY_NAME_KEY, LOGO_OPACITY_DEFAULT));
  let logoOpacityOs = $state(readNum(LOGO_OPACITY_OS_KEY, LOGO_OPACITY_DEFAULT));

  // Logo color — three-way pick between the theme accent (default), white, or
  // black. Writes --logo-color on :root; the live logo and the preview cards
  // both inherit from this variable.
  const LOGO_COLOR_KEY = 'nymeria_logo_color';
  type LogoColor = 'accent' | 'white' | 'black';
  const LOGO_COLOR_DEFAULT: LogoColor = 'accent';

  function detectInitialLogoColor(): LogoColor {
    if (typeof localStorage === 'undefined') return LOGO_COLOR_DEFAULT;
    const stored = localStorage.getItem(LOGO_COLOR_KEY);
    if (stored === 'white' || stored === 'black') return stored;
    return LOGO_COLOR_DEFAULT;
  }

  let logoColor = $state<LogoColor>(detectInitialLogoColor());

  function setLogoColor(color: LogoColor) {
    logoColor = color;
    if (color === 'accent') {
      applyOrClear('--logo-color', null);
      persistOrClear(LOGO_COLOR_KEY, null);
    } else {
      applyOrClear('--logo-color', color === 'white' ? '#ffffff' : '#000000');
      persistOrClear(LOGO_COLOR_KEY, color);
    }
  }

  function resetLogoColor() { setLogoColor(LOGO_COLOR_DEFAULT); }

  function applyOrClear(cssVar: string, value: string | null) {
    if (typeof document === 'undefined') return;
    if (value === null) document.documentElement.style.removeProperty(cssVar);
    else document.documentElement.style.setProperty(cssVar, value);
  }

  function persistOrClear(key: string, value: string | null) {
    if (typeof localStorage === 'undefined') return;
    if (value === null) localStorage.removeItem(key);
    else localStorage.setItem(key, value);
  }

  // Interface spacing — one standardised gap applied to the space between chat
  // messages, between sidebar date-groups, and between the dashboard cards.
  // Writes --ui-density-gap on :root (same value consumed by all three sites);
  // "default" clears the override so each area keeps its own built-in spacing.
  // The boot script in app.html re-applies a stored value before paint.
  const UI_SPACING_KEY = 'nymeria_ui_spacing';
  type SpacingId = 'default' | '4' | '8' | '16' | '24';
  const spacingOptions: { id: SpacingId; label: string }[] = [
    { id: 'default', label: 'Default' },
    { id: '4', label: '4px' },
    { id: '8', label: '8px' },
    { id: '16', label: '16px' },
    { id: '24', label: '24px' },
  ];

  function detectInitialSpacing(): SpacingId {
    if (typeof localStorage === 'undefined') return 'default';
    const stored = localStorage.getItem(UI_SPACING_KEY);
    if (stored === '4' || stored === '8' || stored === '16' || stored === '24') return stored;
    return 'default';
  }

  let selectedSpacing = $state<SpacingId>(detectInitialSpacing());

  function handleSpacingChange(id: SpacingId) {
    selectedSpacing = id;
    if (id === 'default') {
      applyOrClear('--ui-density-gap', null);
      persistOrClear(UI_SPACING_KEY, null);
    } else {
      applyOrClear('--ui-density-gap', `${id}px`);
      persistOrClear(UI_SPACING_KEY, id);
    }
  }

  function setLogoSize(next: number) {
    const clamped = Math.max(LOGO_SIZE_MIN, Math.min(LOGO_SIZE_MAX, Math.round(next)));
    logoSize = clamped;
    if (clamped === LOGO_SIZE_DEFAULT) {
      applyOrClear('--logo-font-size', null);
      persistOrClear(LOGO_SIZE_KEY, null);
    } else {
      applyOrClear('--logo-font-size', `${clamped}px`);
      persistOrClear(LOGO_SIZE_KEY, String(clamped));
    }
  }

  function stepLogoWeight(target: 'name' | 'os', delta: 1 | -1) {
    const current = target === 'name' ? logoWeightName : logoWeightOs;
    const idx = LOGO_WEIGHT_STEPS.indexOf(current);
    // If the current value isn't on the step ladder, snap to nearest then step.
    const baseIdx = idx >= 0
      ? idx
      : LOGO_WEIGHT_STEPS.findIndex((w) => w >= current);
    const safeIdx = baseIdx < 0 ? LOGO_WEIGHT_STEPS.length - 1 : baseIdx;
    const nextIdx = Math.max(0, Math.min(LOGO_WEIGHT_STEPS.length - 1, safeIdx + delta));
    const next = LOGO_WEIGHT_STEPS[nextIdx];
    setLogoWeight(target, next);
  }

  function setLogoWeight(target: 'name' | 'os', next: number) {
    if (target === 'name') {
      logoWeightName = next;
      const isDefault = next === LOGO_WEIGHT_NAME_DEFAULT;
      applyOrClear('--logo-weight-name', isDefault ? null : String(next));
      persistOrClear(LOGO_WEIGHT_NAME_KEY, isDefault ? null : String(next));
    } else {
      logoWeightOs = next;
      const isDefault = next === LOGO_WEIGHT_OS_DEFAULT;
      applyOrClear('--logo-weight-os', isDefault ? null : String(next));
      persistOrClear(LOGO_WEIGHT_OS_KEY, isDefault ? null : String(next));
    }
  }

  function setLogoOpacity(target: 'name' | 'os', nextPercent: number) {
    const clamped = Math.max(LOGO_OPACITY_MIN, Math.min(LOGO_OPACITY_MAX, Math.round(nextPercent)));
    const isDefault = clamped === LOGO_OPACITY_DEFAULT;
    const cssVar = target === 'name' ? '--logo-opacity-name' : '--logo-opacity-os';
    const key = target === 'name' ? LOGO_OPACITY_NAME_KEY : LOGO_OPACITY_OS_KEY;
    if (target === 'name') logoOpacityName = clamped;
    else logoOpacityOs = clamped;
    applyOrClear(cssVar, isDefault ? null : (clamped / 100).toString());
    persistOrClear(key, isDefault ? null : String(clamped));
  }

  function resetLogoSize() { setLogoSize(LOGO_SIZE_DEFAULT); }
  function resetLogoWeightName() { setLogoWeight('name', LOGO_WEIGHT_NAME_DEFAULT); }
  function resetLogoWeightOs() { setLogoWeight('os', LOGO_WEIGHT_OS_DEFAULT); }
  function resetLogoOpacityName() { setLogoOpacity('name', LOGO_OPACITY_DEFAULT); }
  function resetLogoOpacityOs() { setLogoOpacity('os', LOGO_OPACITY_DEFAULT); }

  function resetAllLogoTuning() {
    resetLogoColor();
    resetLogoSize();
    resetLogoWeightName();
    resetLogoWeightOs();
    resetLogoOpacityName();
    resetLogoOpacityOs();
  }

  // Chat bubble preference: on by default, only an explicit 'off' is stored
  // (rule and rationale in utils/chatBubbles.ts; app.html's pre-boot script
  // applies the same rule before first paint).
  let showChatBubbles = $state(
    readChatBubblePreference(typeof localStorage === 'undefined' ? undefined : localStorage)
  );

  function handleChatBubblesChange(on: boolean) {
    showChatBubbles = on;
    applyChatBubblePreference(
      on,
      typeof document === 'undefined' ? undefined : document.documentElement,
      typeof localStorage === 'undefined' ? undefined : localStorage
    );
  }

  // Sync llmProvider from displayProvider.
  $effect(() => {
    const { provider } = fromDisplayProvider(displayProvider);
    llmProvider = provider;
  });

  // The provider's live model list (GET /models/available); the static
  // model options are only a fallback. This panel is mounted only while
  // Global Settings is open, so a closed panel never asks (#453), and it
  // asks nothing until GET /settings has seeded the form, so an open never
  // probes the form's hard-coded default provider first.
  const availableModelsState = keepAvailableModelsLoaded(() =>
    serverSettings
      ? { provider: fromDisplayProvider(displayProvider).provider, baseUrl: llmBaseUrl }
      : null
  );

  $effect(() => {
    if (hasRouteChoice(llmProvider, providerCatalog)) {
      llmProviderRoute = coerceProviderRoute(llmProvider, providerCatalog, llmProviderRoute);
    } else {
      llmProviderRoute = null;
    }
  });

  // Auto-populate the base URL field when the user picks Local LLM,
  // unless they already have a local URL in there.
  $effect(() => {
    if (displayProvider === 'local_openai' && (!isLocalBaseUrl(llmBaseUrl) || isManagedBaseUrl(llmBaseUrl))) {
      llmBaseUrl = DEFAULT_LOCAL_BASE_URL;
    }
  });

  // Auto-populate the base URL field when the user picks OpenAI custom.
  // This is the Codex OAuth path through CLIProxy, which requires /v1.
  $effect(() => {
    if (displayProvider === 'openai_custom' && shouldReplaceBaseUrlForProvider()) {
      llmBaseUrl = DEFAULT_OPENAI_CLIPROXY_BASE_URL;
    }
  });

  // Auto-populate the base URL field when the user picks Anthropic (Subscription)
  // and the field is empty or contains another managed default. Without this,
  // switching between Direct/API/OpenAI-custom can save the wrong URL shape.
  $effect(() => {
    if (displayProvider === 'anthropic_proxy' && shouldReplaceBaseUrlForProvider()) {
      llmBaseUrl = DEFAULT_CLIPROXY_BASE_URL;
    }
  });

  // Hosted/direct providers should not retain one of our managed proxy URLs.
  // Custom user-entered URLs are preserved until save, where the provider
  // mapping decides whether to clear them.
  $effect(() => {
    if (displayProvider !== 'anthropic_proxy' && displayProvider !== 'openai_custom' && displayProvider !== 'local_openai' && isManagedBaseUrl(llmBaseUrl)) {
      llmBaseUrl = '';
    }
  });

  // UI state
  type SettingsTab = 'connection' | 'appearance' | 'memory' | ModelPageId | 'agent' | 'rag' | 'ragengine' | 'persona' | 'dream' | 'tools' | 'mcp' | 'credentials' | 'skills' | 'notifications' | 'voice' | 'providers' | 'account' | 'users';
  const adminServerTabs: SettingsTab[] = [
    PROVIDERS_PAGE.id,
    ...MODEL_PAGES.map((page) => page.id),
    'agent', 'ragengine', 'persona', 'dream', 'voice', 'users',
  ];

  function getInitialTab(): SettingsTab {
    return (normalizeGlobalSettingsTab(initialTab) as SettingsTab | undefined) ?? 'connection';
  }

  function isAdminServerTab(tab: SettingsTab): boolean {
    return adminServerTabs.includes(tab);
  }

  let activeTab = $state<SettingsTab>(getInitialTab());
  let isAdmin = $derived(configStore.identity?.role === 'admin');
  let connectionAdvancedTouched = $state(false);
  let showConnectionAdvanced = $state(true);
  let testStatus = $state<'idle' | 'testing' | 'success' | 'error'>('idle');
  let testMessage = $state('');
  // In-flight guard for the Save/Update connection commit (both route through
  // async store calls). Mirrors the Test Connection button's disabled+label
  // idiom in the same actions row.
  let connectionSaving = $state(false);
  let loadingSettings = $derived(serverSettingsSource.loading);
  // Latched by a failed load so the mount effect below stops re-driving it
  // (#381: with `serverSettings` null and `loadingSettings` flipping back
  // to false, a failing fetch re-ran as fast as the backend answered).
  // Cleared by the next explicit load (save, provider switch) or a switch.
  let settingsLoadFailed = $derived(serverSettingsSource.failed);
  let savingSettings = $state(false);
  // Tabs whose commit actions ride the sticky footer (#25). Mirrors each tab
  // block's own admin/server gate so the footer never offers an action the
  // body hides.
  let footerVisible = $derived(
    (activeTab === 'connection' && showConnectionAdvanced) ||
    (isModelPage(activeTab) && isAdmin) ||
    (activeTab === 'agent' && isAdmin) ||
    (activeTab === 'memory' && isAdmin) ||
    activeTab === 'rag' ||
    (activeTab === 'ragengine' && isAdmin) ||
    (activeTab === 'persona' && isAdmin) ||
    (activeTab === 'dream' && isAdmin) ||
    (activeTab === 'voice' && isAdmin) ||
    (activeTab === 'tools' && defaultToolsStore.loaded) ||
    (activeTab === 'mcp' && defaultToolsStore.loaded)
  );

  $effect(() => {
    if (!connectionAdvancedTouched) {
      showConnectionAdvanced = !backendProcessStore.isManagedBackend;
    }
    if (!isAdmin && isAdminServerTab(activeTab)) {
      activeTab = 'connection';
    }
  });

  // --- Unsaved-change tracking (nav badges + footer save gating) ---

  // Commit surfaces owned by child tab components: instance refs drive their
  // exported save/reset actions from the shared footer; bindable dirty/busy/
  // status flow back up. Refs are typed structurally by the contract used.
  let systemPromptEditor = $state<{ save: () => Promise<void>; resetToDefault: () => Promise<void> } | undefined>();
  let personaDirtyCount = $state(0);
  let personaResettable = $state(false);
  let personaBusy = $state(false);
  let dreamPromptEditor = $state<{ saveAll: () => Promise<void> } | undefined>();
  let dreamPromptDirtyCount = $state(0);
  let toolsPanel = $state<{ save: () => void; resetDefaults: () => Promise<void> } | undefined>();
  let toolsDirtyCount = $state(0);
  let toolsBusy = $state(false);
  let toolsStatusText = $state('');
  let toolsStatusKind = $state<'idle' | 'success' | 'error'>('idle');
  let mcpPanel = $state<{ save: () => Promise<void>; discardChanges: () => void } | undefined>();
  let mcpDirtyCount = $state(0);
  let mcpBusy = $state(false);
  let mcpStatusText = $state('');
  let mcpStatusKind = $state<'idle' | 'success' | 'error'>('idle');

  // Per-tab form snapshots. Baselines capture the same records right after
  // load and after each successful save, so a field is dirty iff it differs
  // from the last loaded/saved state.
  // The four Model pages share one save group. Which page owns which field
  // lives in utils/settingsLayout.ts; these Record types fail the type check
  // if a field is added here without a page there (or the reverse).
  function modelGroupValues(): Record<GlobalModelField, unknown> {
    return {
      // Model page
      displayProvider,
      // Snapshot the same coercion the route $effect applies, so the
      // post-load coercion never reads as a phantom unsaved change.
      llmProviderRoute: hasRouteChoice(llmProvider, providerCatalog)
        ? coerceProviderRoute(llmProvider, providerCatalog, llmProviderRoute)
        : null,
      llmModel,
      // One select drives both the effort and the thinking flag.
      llmReasoningEffort: globalReasoningChoice(llmExtendedThinking, llmReasoningEffort),
      llmThinkingDisplay,
      llmContextLength,
      llmOllamaNumCtx,
      llmBaseUrl,
      openaiApiMode,
      // Generation page
      llmUseModelDefaults,
      llmTemperature,
      llmTopP,
      llmTopK,
      llmFrequencyPenalty,
      llmPresencePenalty,
      // Context page
      llmMaxTokens,
      contextManagement,
      compactThresholdMode,
      compactThreshold,
      compactThresholdTokens,
      slidingWindowCycles,
      idleCompactEnabled,
      idleCompactAfterSeconds,
      idleCompactMinMode,
      idleCompactMinTokens,
      idleCompactMinPct,
      idleCompactCacheAware,
      // Other models page
      llmFallbackModels,
      llmFallbackHoldSeconds,
      llmFallbackSwitchMode,
      llmRefusalSwapMode,
      llmFallbackPromptTimeoutSeconds,
      llmBackgroundModel,
      llmBackgroundBaseUrl,
    };
  }

  function agentGroupValues(): Record<GlobalAgentField, unknown> {
    return {
      dynamicToolBinding,
      sequentialToolExecution,
      watchdogEnabled,
      watchdogIntervalMinutes,
      todoStalenessMinutes,
      logLevel,
    };
  }

  // Server-wide limits shown on the Global Memory page (admins only).
  function memoryTabValues(): Record<string, unknown> {
    return { globalMemoryCharLimit, threadMemoryCharLimit, teamMemoryCharLimit };
  }

  function dreamTabValues(): Record<string, unknown> {
    return {
      dreamDefaultMinIntervalHours,
      dreamDefaultMinIdleMinutes,
      dreamDefaultMinTurnsSinceLast,
      dreamDefaultModel,
    };
  }

  function voiceTabValues(): Record<string, unknown> {
    return {
      ttsProvider,
      ttsBaseUrl,
      ttsModel,
      ttsVoice,
      ttsOutputFormat,
      ttsSpeed,
      sttProvider,
      sttBaseUrl,
      sttModel,
      sttLanguage,
      voiceDefaultThreadId,
    };
  }

  function ragEngineTabValues(): Record<string, unknown> {
    return {
      embeddingProvider,
      embeddingModel,
      embeddingDimensions,
      ragEmbedToolResults,
      ragRerankProvider,
      ragRerankModel,
    };
  }

  function ragUserTabValues(): Record<string, unknown> {
    return {
      ragEnabled,
      ragRetrievalMode,
      ragRerankEnabled,
      ragIncludeConversations,
      ragIncludeMemories,
      ragIncludeTodos,
      ragIncludeTools,
      ragMaxChunks,
      ragAutoFlush,
    };
  }

  // A save group is the set of fields one footer Save commits. The four
  // Model pages are one group; every other tab with a form is its own.
  type SaveGroup = 'model' | 'agent' | 'memory' | 'dream' | 'voice' | 'ragengine' | 'rag';

  function valuesForGroup(group: SaveGroup): Record<string, unknown> {
    switch (group) {
      case 'model': return modelGroupValues();
      case 'agent': return agentGroupValues();
      case 'memory': return memoryTabValues();
      case 'dream': return dreamTabValues();
      case 'voice': return voiceTabValues();
      case 'ragengine': return ragEngineTabValues();
      case 'rag': return ragUserTabValues();
    }
  }

  let baselines = $state<Partial<Record<SaveGroup, Record<string, unknown>>>>({});

  function snapshotServerBaselines() {
    baselines = {
      ...baselines,
      model: modelGroupValues(),
      agent: agentGroupValues(),
      memory: memoryTabValues(),
      dream: dreamTabValues(),
      voice: voiceTabValues(),
      ragengine: ragEngineTabValues(),
    };
  }

  const dirtyByTab = $derived.by(() => {
    const counts: Partial<Record<SettingsTab, number>> = {
      connection: countChangedFields(
        { apiUrl, apiKey },
        { apiUrl: configStore.apiUrl, apiKey: configStore.apiKey }
      ),
      // Per page, so the nav badge lands on the page that holds the edit.
      ...countModelChangesByPage(modelGroupValues(), baselines.model),
      agent: countChangedFields(agentGroupValues(), baselines.agent),
      memory: countChangedFields(memoryTabValues(), baselines.memory),
      rag: countChangedFields(ragUserTabValues(), baselines.rag),
      ragengine: countChangedFields(ragEngineTabValues(), baselines.ragengine),
      dream: countChangedFields(dreamTabValues(), baselines.dream) + dreamPromptDirtyCount,
      voice: countChangedFields(voiceTabValues(), baselines.voice),
      persona: personaDirtyCount,
      tools: toolsDirtyCount,
      mcp: mcpDirtyCount,
    };
    return counts;
  });

  // The Model pages save together, so the footer counts the whole group
  // while each nav badge counts its own page.
  const modelDirtyCount = $derived(
    MODEL_PAGES.reduce((sum, page) => sum + (dirtyByTab[page.id] ?? 0), 0)
  );
  const activeDirtyCount = $derived(
    isModelPage(activeTab) ? modelDirtyCount : (dirtyByTab[activeTab] ?? 0)
  );

  // Close guard for the host (Sidebar): any unsaved edits anywhere?
  export function hasUnsavedChanges(): boolean {
    return Object.values(dirtyByTab).some((count) => (count ?? 0) > 0);
  }

  function selectTab(tab: SettingsTab) {
    if (tab === activeTab) return;
    activeTab = tab;
    // Save/test status is contextual to the tab it happened on.
    testStatus = 'idle';
    testMessage = '';
    ragUserStatus = 'idle';
    ragUserMessage = '';
  }

  // Data-driven sidebar nav: one place for label/icon/gating, so the dirty
  // badges and admin/server gates cannot drift between buttons.
  interface NavEntry {
    tab: SettingsTab;
    label: string;
    icon: string;
    needsServer?: boolean;
  }
  const navGroups: { label: string; adminOnly?: boolean; entries: NavEntry[] }[] = [
    {
      label: 'Account',
      entries: [
        { tab: 'account', label: 'Account', icon: 'user' },
        { tab: 'connection', label: 'Backend', icon: 'server' },
      ],
    },
    {
      label: 'Preferences',
      entries: [
        { tab: 'appearance', label: 'Appearance', icon: 'settings' },
        { tab: 'notifications', label: 'Notifications', icon: 'bell', needsServer: true },
        { tab: 'memory', label: 'Global Memory', icon: 'pin' },
      ],
    },
    {
      label: 'Capabilities',
      entries: [
        { tab: 'tools', label: 'Tools', icon: 'tool', needsServer: true },
        { tab: 'rag', label: 'My RAG', icon: 'bolt' },
        { tab: 'mcp', label: 'MCP Servers', icon: 'folder', needsServer: true },
        { tab: 'skills', label: 'Skills', icon: 'bolt', needsServer: true },
        { tab: 'credentials', label: 'Integrations', icon: 'cog', needsServer: true },
      ],
    },
    {
      // Providers (global only: logins, keys, endpoints), then the same
      // pages, in the same order, as the per-thread Model group.
      label: MODEL_NAV_GROUP_LABEL,
      adminOnly: true,
      entries: [
        { tab: PROVIDERS_PAGE.id, label: PROVIDERS_PAGE.label, icon: PROVIDERS_PAGE.icon, needsServer: true },
        ...MODEL_PAGES.map((page) => ({
          tab: page.id,
          label: page.label,
          icon: page.icon,
          needsServer: true,
        })),
      ],
    },
    {
      label: 'Server',
      adminOnly: true,
      entries: [
        { tab: 'agent', label: 'Agent', icon: 'cog', needsServer: true },
        { tab: 'persona', label: 'System Prompt', icon: 'fileText', needsServer: true },
        { tab: 'dream', label: 'Dreaming', icon: 'clock', needsServer: true },
        { tab: 'voice', label: 'Voice', icon: 'chat', needsServer: true },
        { tab: 'ragengine', label: 'RAG Engine', icon: 'bolt', needsServer: true },
        { tab: 'users', label: 'Users', icon: 'users' },
      ],
    },
  ];

  // One status line in the footer's left slot, scoped to the active tab.
  const footerStatus = $derived.by((): { text: string; kind: 'idle' | 'success' | 'error' } => {
    if (activeTab === 'rag') return { text: ragUserMessage, kind: ragUserStatus };
    if (activeTab === 'tools') return { text: toolsStatusText, kind: toolsStatusKind };
    if (activeTab === 'mcp') return { text: mcpStatusText, kind: mcpStatusKind };
    return {
      text: testMessage,
      kind: testStatus === 'success' ? 'success' : testStatus === 'error' ? 'error' : 'idle',
    };
  });

  // Seed every server tab's form from a GET /settings snapshot.
  function seedServerForms(settings: ServerSettings, catalog: LLMProviderSpec[]) {
    providerCatalog = catalog;
    llmProvider = settings.llm_provider;
    displayProvider = toDisplayProvider(settings.llm_provider, settings.llm_base_url || '');
    llmProviderRoute = settings.llm_provider_route;
    llmModel = settings.llm_model;
    llmBackgroundModel = settings.llm_background_model ?? '';
    llmBackgroundBaseUrl = settings.llm_background_base_url ?? '';
    llmFallbackModels = (settings.llm_fallback_models ?? []).join(', ');
    llmFallbackHoldSeconds = settings.llm_fallback_hold_seconds ?? 7200;
    llmFallbackSwitchMode = settings.llm_fallback_switch_mode ?? 'auto';
    llmFallbackPromptTimeoutSeconds = settings.llm_fallback_prompt_timeout_seconds ?? 180;
    llmRefusalSwapMode = settings.llm_refusal_swap_mode ?? 'ask';
    llmTemperature = settings.llm_temperature;
    llmMaxTokens = settings.llm_max_tokens;
    llmTopP = settings.llm_top_p;
    llmTopK = settings.llm_top_k;
    llmFrequencyPenalty = settings.llm_frequency_penalty;
    llmPresencePenalty = settings.llm_presence_penalty;
    llmReasoningEffort = settings.llm_reasoning_effort;
    llmExtendedThinking = settings.llm_extended_thinking;
    llmThinkingDisplay = globalThinkingDisplayChoice(settings.llm_thinking_display);
    dynamicToolBinding = settings.dynamic_tool_binding;
    sequentialToolExecution = settings.sequential_tool_execution;
    llmUseModelDefaults = settings.llm_use_model_defaults;
    llmBaseUrl = settings.llm_base_url || '';
    llmContextLength = settings.llm_context_length;
    llmOllamaNumCtx = settings.llm_ollama_num_ctx;
    openaiApiMode = settings.openai_api_mode ?? 'responses';
    contextManagement = settings.context_management;
    compactThreshold = settings.compact_threshold ?? 0.8;
    compactThresholdMode = settings.compact_threshold_mode ?? 'percentage';
    compactThresholdTokens = settings.compact_threshold_tokens ?? 100000;
    idleCompactEnabled = settings.idle_compact_enabled ?? false;
    idleCompactAfterSeconds = settings.idle_compact_after_seconds ?? 210;
    idleCompactMinMode = settings.idle_compact_min_mode ?? 'tokens';
    idleCompactMinTokens = settings.idle_compact_min_tokens ?? 100000;
    idleCompactMinPct = settings.idle_compact_min_pct ?? 85;
    idleCompactCacheAware = settings.idle_compact_cache_aware ?? false;
    // Load model metadata for OpenRouter enrichment
    if (settings.llm_provider === 'openrouter') {
      modelsStore.loadModels();
    }
    slidingWindowCycles = settings.sliding_window_cycles;
    globalMemoryCharLimit = settings.global_memory_char_limit ?? 22000;
    threadMemoryCharLimit = settings.thread_memory_char_limit ?? 42000;
    teamMemoryCharLimit = settings.team_memory_char_limit ?? 32000;
    logLevel = settings.log_level;
    watchdogEnabled = settings.watchdog_enabled;
    watchdogIntervalMinutes = settings.watchdog_interval_minutes;
    todoStalenessMinutes = settings.todo_staleness_minutes;
    // Dreaming defaults
    dreamDefaultMinIntervalHours = settings.dream_default_min_interval_hours ?? 6;
    dreamDefaultMinIdleMinutes = settings.dream_default_min_idle_minutes ?? 30;
    dreamDefaultMinTurnsSinceLast = settings.dream_default_min_turns_since_last ?? 10;
    dreamDefaultModel = settings.dream_default_model ?? '';
    // Voice
    ttsProvider = settings.tts_provider ?? 'none';
    ttsBaseUrl = settings.tts_base_url ?? '';
    ttsModel = settings.tts_model ?? '';
    ttsVoice = settings.tts_voice ?? '';
    ttsOutputFormat = settings.tts_output_format ?? 'mp3';
    ttsSpeed = settings.tts_speed ?? 1.0;
    sttProvider = settings.stt_provider ?? 'none';
    sttBaseUrl = settings.stt_base_url ?? '';
    sttModel = settings.stt_model ?? '';
    sttLanguage = settings.stt_language ?? '';
    voiceDefaultThreadId = settings.voice_default_thread_id ?? '';
    // RAG / semantic memory
    embeddingProvider = settings.embedding_provider ?? 'openai';
    embeddingModel = settings.embedding_model ?? 'text-embedding-3-small';
    embeddingDimensions = settings.embedding_dimensions;
    ragEmbedToolResults = settings.rag_embed_tool_results ?? true;
    ragRerankProvider = settings.rag_rerank_provider ?? 'llm';
    ragRerankModel = settings.rag_rerank_model ?? '';
  }

  // Load server settings when connected. A load that a connection switch
  // overtook seeds nothing (`serverSettingsSource`).
  async function loadServerSettings() {
    if (!configStore.isConfigured) return;
    const landed = await serverSettingsSource.load(
      async () => {
        const [settings, catalog] = await Promise.all([
          api.getServerSettings(),
          api.getLLMProviderCatalog(),
        ]);
        return { settings, catalog };
      },
      ({ settings, catalog }) => seedServerForms(settings, catalog)
    );
    if (!landed) return;
    // Snapshot dirty-tracking baselines after the reactive effects (route
    // coercion, managed base-URL fill) have settled, so a load never leaves
    // phantom unsaved-change badges.
    await tick();
    snapshotServerBaselines();
  }

  // Load settings on mount if configured: once per open, never a retry loop.
  // Waits for /me to name the account: a connection switch drops the
  // snapshot before the repoint and again once /me answers, so a load in
  // between would only run twice (#242 delta review).
  $effect(() => {
    if (configStore.isConfigured && configStore.identity && !serverSettings && !loadingSettings && !settingsLoadFailed) {
      untrack(() => loadServerSettings());
    }
  });

  // Per-user RAG settings, loaded lazily when the RAG tab is first opened.
  async function loadRagUserSettings() {
    const uid = configStore.identity?.id;
    if (!uid || !configStore.isConfigured) return;
    ragUserLoading = true;
    try {
      const s = await api.getRagSettings(uid);
      ragEnabled = s.enabled;
      ragMaxChunks = s.max_chunks;
      ragIncludeConversations = s.include_conversations;
      ragIncludeMemories = s.include_memories;
      ragIncludeTodos = s.include_todos;
      ragIncludeTools = s.include_tools;
      ragAutoFlush = s.auto_flush;
      ragRetrievalMode = s.retrieval_mode;
      ragRerankEnabled = s.rerank_enabled;
      ragUserLoaded = true;
      baselines = { ...baselines, rag: ragUserTabValues() };
    } catch (e) {
      console.error('Failed to load RAG settings:', e);
    } finally {
      ragUserLoading = false;
    }
  }

  $effect(() => {
    if (activeTab === 'rag' && !ragUserLoaded && !ragUserLoading) {
      loadRagUserSettings();
    }
  });

  // Load model metadata when provider switches to openrouter
  $effect(() => {
    if (displayProvider === 'openrouter') {
      modelsStore.loadModels();
    }
  });

  function showProviderRouteSelect(provider: string = llmProvider): boolean {
    return hasRouteChoice(provider, providerCatalog);
  }

  async function handleSaveConnection() {
    connectionSaving = true;
    try {
      // Saving the form is a backend commit: route through applyConnection so the
      // sidebar is cleared and re-synced against the new backend (a bare config
      // write left the previous backend's cached threads in place).
      // Its reload hooks drop the server-settings snapshot; the load effect
      // reseeds the server tabs from the new backend.
      await connectionsStore.applyConnection(apiUrl, apiKey);
      // Reflect the applied connection back into the form.
      apiUrl = configStore.apiUrl;
      apiKey = configStore.apiKey;
      testStatus = 'idle';
      testMessage = 'Connection settings saved!';
      setTimeout(() => {
        testMessage = '';
      }, 2000);
    } finally {
      connectionSaving = false;
    }
  }

  // Saved connections handlers
  function handleSaveCurrentConnection() {
    if (!saveConnectionName.trim()) return;
    connectionsStore.saveCurrentAs(saveConnectionName.trim());
    saveConnectionName = '';
    showSaveInput = false;
  }

  function handleEditConnection(conn: SavedConnection) {
    editingConnectionId = conn.id;
    editingName = conn.name;
    apiUrl = conn.apiUrl;
    apiKey = conn.apiKey;
  }

  async function handleUpdateConnection() {
    if (!editingConnectionId) return;
    connectionSaving = true;
    try {
      const wasActive = connectionsStore.activeConnectionId === editingConnectionId;
      connectionsStore.update(editingConnectionId, {
        name: editingName.trim() || undefined,
        apiUrl,
        apiKey,
      });
      // If editing the active connection and its backend creds actually changed,
      // re-apply so threads clear + resync against the (possibly different)
      // backend instead of leaving the old backend's cached list in the sidebar.
      const norm = (u: string) => u.trim().replace(/\/+$/, '');
      const credsChanged =
        norm(configStore.apiUrl) !== norm(apiUrl) || configStore.apiKey.trim() !== apiKey.trim();
      if (wasActive && credsChanged) {
        await connectionsStore.applyConnection(apiUrl, apiKey);
      }
      editingConnectionId = null;
      editingName = '';
      testMessage = 'Connection updated!';
      setTimeout(() => { testMessage = ''; }, 2000);
    } finally {
      connectionSaving = false;
    }
  }

  function handleCancelEdit() {
    editingConnectionId = null;
    editingName = '';
    apiUrl = configStore.apiUrl;
    apiKey = configStore.apiKey;
  }

  function handleDeleteConnection(id: string) {
    connectionsStore.delete(id);
  }

  async function handleConnectTo(id: string) {
    // The switch's reload hooks drop the server-settings snapshot; the load
    // effect reseeds the server tabs from the new backend.
    await connectionsStore.switchTo(id);
    // Sync local fields to new connection values
    apiUrl = configStore.apiUrl;
    apiKey = configStore.apiKey;
  }

  async function handleTestConnection() {
    testStatus = 'testing';
    testMessage = '';

    // Stateless probe of the entered URL + token. Does NOT touch configStore,
    // so testing never repoints the live app (committing happens on Save).
    const result = await probeConnection(apiUrl, apiKey);
    if (result.ok) {
      testStatus = 'success';
      testMessage = 'Connection successful!';
      // Desktop-only nudge (null in a browser): app and backend versions are
      // tag-identical by construction, so any skew means a stale installer
      // (or backend) and, with no auto-update in the beta, a manual refresh.
      const note = await versionSkewNote(result.backendVersion);
      if (note) testMessage = `Connection successful! ${note}`;
    } else {
      testStatus = 'error';
      testMessage = result.message;
    }
  }

  const optionalNumberUpdate = (
    value: number | null | undefined,
    original: number | null | undefined
  ): number | null | undefined => value == null ? (original != null ? null : undefined) : value;

  // Scoped per-group server-settings payloads: each footer Save PATCHes only
  // its own group's fields, so groups cannot clobber each other's unsaved
  // edits. The Model and Agent payloads are type-checked against their
  // snapshot's fields (GLOBAL_SETTINGS_WIRE_KEYS); keep the others in step
  // with their *TabValues() snapshot by hand.
  function serverUpdateFor(group: SaveGroup): ServerSettingsUpdate | null {
    switch (group) {
      case 'model': {
        const { provider: actualProvider, clearBaseUrl } = fromDisplayProvider(displayProvider);
        const effectiveBaseUrl = clearBaseUrl
          ? ''
          : displayProvider === 'openai_custom'
            ? (llmBaseUrl || DEFAULT_OPENAI_CLIPROXY_BASE_URL)
            : llmBaseUrl;
        return {
          llm_provider: actualProvider,
          llm_model: llmModel,
          llm_background_model: llmBackgroundModel.trim(),
          llm_background_base_url: llmBackgroundBaseUrl.trim(),
          llm_fallback_models: llmFallbackModels.trim(),
          llm_fallback_hold_seconds: llmFallbackHoldSeconds,
          llm_fallback_switch_mode: llmFallbackSwitchMode,
          llm_fallback_prompt_timeout_seconds: llmFallbackPromptTimeoutSeconds,
          llm_refusal_swap_mode: llmRefusalSwapMode,
          llm_temperature: llmTemperature,
          llm_max_tokens: llmMaxTokens,
          llm_top_p: llmTopP,
          llm_top_k: llmTopK,
          llm_frequency_penalty: llmFrequencyPenalty,
          llm_presence_penalty: llmPresencePenalty,
          llm_reasoning_effort: llmReasoningEffort,
          llm_extended_thinking: llmExtendedThinking,
          // Only to a backend that reports the setting (the helper says why).
          llm_thinking_display: globalThinkingDisplayPayload(serverSettings, llmThinkingDisplay),
          llm_use_model_defaults: llmUseModelDefaults,
          llm_base_url: effectiveBaseUrl,
          llm_context_length: optionalNumberUpdate(llmContextLength, serverSettings?.llm_context_length),
          llm_ollama_num_ctx: optionalNumberUpdate(llmOllamaNumCtx, serverSettings?.llm_ollama_num_ctx),
          llm_provider_route: showProviderRouteSelect(actualProvider) ? llmProviderRoute : null,
          openai_api_mode: openaiApiMode,
          context_management: contextManagement,
          compact_threshold: compactThreshold,
          compact_threshold_mode: compactThresholdMode,
          compact_threshold_tokens: compactThresholdTokens ?? undefined,
          idle_compact_enabled: idleCompactEnabled,
          idle_compact_after_seconds: idleCompactAfterSeconds ?? undefined,
          idle_compact_min_mode: idleCompactMinMode,
          idle_compact_min_tokens: idleCompactMinTokens ?? undefined,
          idle_compact_min_pct: idleCompactMinPct,
          idle_compact_cache_aware: idleCompactCacheAware,
          sliding_window_cycles: slidingWindowCycles,
        } satisfies Record<GlobalModelWireKey | 'llm_extended_thinking', unknown>;
      }
      case 'agent':
        return {
          dynamic_tool_binding: dynamicToolBinding,
          sequential_tool_execution: sequentialToolExecution,
          log_level: logLevel,
          watchdog_enabled: watchdogEnabled,
          watchdog_interval_minutes: watchdogIntervalMinutes,
          todo_staleness_minutes: todoStalenessMinutes,
        } satisfies Record<GlobalAgentWireKey, unknown>;
      case 'memory':
        return {
          global_memory_char_limit: globalMemoryCharLimit,
          thread_memory_char_limit: threadMemoryCharLimit,
          team_memory_char_limit: teamMemoryCharLimit,
        };
      case 'dream':
        // Empty model string clears the override
        return {
          dream_default_min_interval_hours: dreamDefaultMinIntervalHours,
          dream_default_min_idle_minutes: dreamDefaultMinIdleMinutes,
          dream_default_min_turns_since_last: dreamDefaultMinTurnsSinceLast,
          dream_default_model: dreamDefaultModel.trim(),
        };
      case 'voice':
        return {
          tts_provider: ttsProvider,
          tts_base_url: ttsBaseUrl || null,
          // Blank model/voice = per-provider default on the backend
          tts_model: ttsModel.trim() || null,
          tts_voice: ttsVoice.trim() || null,
          tts_output_format: ttsOutputFormat,
          tts_speed: ttsSpeed,
          stt_provider: sttProvider,
          stt_base_url: sttBaseUrl || null,
          stt_model: sttModel.trim() || null,
          stt_language: sttLanguage || null,
          voice_default_thread_id: voiceDefaultThreadId || null,
        };
      case 'ragengine':
        // Server-wide RAG engine; per-user toggles live in the per-user API
        return {
          embedding_provider: embeddingProvider,
          embedding_model: embeddingModel,
          embedding_dimensions: optionalNumberUpdate(embeddingDimensions, serverSettings?.embedding_dimensions),
          rag_embed_tool_results: ragEmbedToolResults,
          rag_rerank_provider: ragRerankProvider,
          rag_rerank_model: ragRerankModel.trim() || null,
        };
      default:
        return null;
    }
  }

  async function saveServerGroup(group: SaveGroup): Promise<boolean> {
    // The group is sent whole, so it must have been seeded from THIS backend:
    // after a switch whose reload failed, the form still holds the previous
    // backend's values (#242).
    if (!serverSettings) {
      testStatus = 'error';
      testMessage = 'Settings have not loaded from this backend yet. Reopen Settings to retry.';
      return false;
    }
    const update = serverUpdateFor(group);
    if (!update) return false;
    savingSettings = true;
    testMessage = '';
    try {
      const result = await api.updateServerSettings(update);
      testStatus = 'success';
      testMessage = result.restart_required
        ? 'Settings saved! Restart the server for changes to take effect.'
        : 'Settings saved and applied!';
      baselines = { ...baselines, [group]: valuesForGroup(group) };
      serverSettingsStore.refresh();
      // The backend lists models by its saved provider config.
      if (group === 'model') refreshAvailableModels();
      return true;
    } catch (e) {
      testStatus = 'error';
      testMessage = humanizeErrorText(e, { action: 'save', resource: 'settings' });
      return false;
    } finally {
      savingSettings = false;
    }
  }

  // The Dreaming tab's one Save commits both the numeric defaults (a settings
  // PATCH) and any edited dream prompts (the editor's own API) in one action.
  async function handleSaveDreamTab() {
    if (countChangedFields(dreamTabValues(), baselines.dream) > 0) {
      const ok = await saveServerGroup('dream');
      if (!ok) return;
    }
    if (dreamPromptDirtyCount > 0) {
      try {
        await dreamPromptEditor?.saveAll();
      } catch {
        // The editor renders the failure inline next to the affected prompt.
      }
    }
  }

  async function handleSaveRagUserSettings() {
    const uid = configStore.identity?.id;
    if (!uid) return;
    ragUserSaving = true;
    ragUserMessage = '';
    try {
      await api.updateRagSettings(uid, {
        enabled: ragEnabled,
        max_chunks: ragMaxChunks,
        include_conversations: ragIncludeConversations,
        include_memories: ragIncludeMemories,
        include_todos: ragIncludeTodos,
        include_tools: ragIncludeTools,
        auto_flush: ragAutoFlush,
        retrieval_mode: ragRetrievalMode,
        rerank_enabled: ragRerankEnabled,
      });
      ragUserStatus = 'success';
      ragUserMessage = 'RAG settings saved!';
      baselines = { ...baselines, rag: ragUserTabValues() };
    } catch (e) {
      ragUserStatus = 'error';
      ragUserMessage = humanizeErrorText(e, { action: 'save', resource: 'the RAG settings' });
    } finally {
      ragUserSaving = false;
    }
  }

  // The Providers page applies its changes at once (a route, a key). Reload
  // the snapshot so the Model page shows the new route instead of stale
  // fields that its next save would write back over it.
  async function handleProvidersChanged() {
    // A key may have been saved: the model picker asks again.
    refreshAvailableModels();
    await loadServerSettings();
    serverSettingsStore.refresh();
  }

  function handleThemeChange(theme: ThemeName) {
    selectedTheme = theme;
    configStore.setTheme(theme);
  }
</script>

<div class="settings-panel">
  <div class="settings-layout">
    <!-- Left-side navigation, Claude/Perplexity style: grouped sections with a
         label per group and a single column of nav items underneath. -->
    <aside class="settings-sidebar">
      {#each navGroups as group (group.label)}
        {#if !group.adminOnly || isAdmin}
          <div class="nav-group">
            <span class="nav-group-label section-label">{group.label}</span>
            {#each group.entries as entry (entry.tab)}
              {@const dirty = dirtyByTab[entry.tab] ?? 0}
              <button
                class="nav-item"
                class:active={activeTab === entry.tab}
                onclick={() => selectTab(entry.tab)}
                aria-current={activeTab === entry.tab ? 'page' : undefined}
                disabled={entry.needsServer && !serverSettings}
                type="button"
              >
                <Icon name={entry.icon} size={14} />
                <span class="nav-label">{entry.label}</span>
                {#if dirty > 0}
                  <span
                    class="nav-badge"
                    title="{dirty} unsaved {dirty === 1 ? 'change' : 'changes'}"
                    aria-label="{dirty} unsaved {dirty === 1 ? 'change' : 'changes'}"
                  >{dirty}</span>
                {/if}
              </button>
            {/each}
          </div>
        {/if}
      {/each}
    </aside>

    <main class="settings-content">
      {#key activeTab}
      <div class="tab-fade" in:fly={TAB_FADE}>

  <!-- Connection Tab -->
  {#if activeTab === 'connection'}
    <div class="tab-content">
      <!-- Saved Connections -->
      <div class="saved-connections">
        <div class="section-header">
          <span class="group-label section-label">Saved Connections</span>
        </div>

        {#if connectionsStore.connections.length === 0}
          <p class="hint" style="margin-bottom: var(--spacing-md);">
            No saved connections. Save your current connection to quickly switch between backends.
          </p>
        {:else}
          <div class="connections-list">
            {#each connectionsStore.connections as conn}
              <div class="connection-row" class:active={connectionsStore.activeConnectionId === conn.id} aria-current={connectionsStore.activeConnectionId === conn.id ? 'true' : undefined}>
                <span class="conn-status-dot" class:connected={connectionsStore.activeConnectionId === conn.id}></span>
                {#if editingConnectionId === conn.id}
                  <input
                    class="conn-name-input"
                    type="text"
                    bind:value={editingName}
                    placeholder="Connection name"
                    aria-label="Connection name"
                  />
                {:else}
                  <div class="conn-info">
                    <span class="conn-name">{conn.name}</span>
                    <span class="conn-url">{conn.apiUrl}</span>
                  </div>
                {/if}
                <div class="conn-actions">
                  {#if editingConnectionId === conn.id}
                    <button type="button" class="conn-action-btn" onclick={handleUpdateConnection} data-tooltip="Save connection" aria-label="Save connection">
                      <Icon name="check" size={14} />
                    </button>
                    <button type="button" class="conn-action-btn" onclick={handleCancelEdit} data-tooltip="Cancel" aria-label="Cancel edit">
                      <Icon name="x" size={14} />
                    </button>
                  {:else}
                    {#if connectionsStore.activeConnectionId !== conn.id}
                      <Button
                        variant="secondary"
                        size="sm"
                        onclick={() => handleConnectTo(conn.id)}
                        disabled={connectionsStore.switching}
                      >
                        {connectionsStore.switching ? 'Connecting…' : 'Connect'}
                      </Button>
                    {:else}
                      <span class="conn-active-label">Connected</span>
                    {/if}
                    <button type="button" class="conn-action-btn" onclick={() => handleEditConnection(conn)} data-tooltip="Edit connection" aria-label="Edit connection">
                      <Icon name="edit" size={14} />
                    </button>
                    <button type="button" class="conn-action-btn danger" onclick={() => handleDeleteConnection(conn.id)} data-tooltip="Delete connection" aria-label="Delete connection">
                      <Icon name="trash" size={14} />
                    </button>
                  {/if}
                </div>
              </div>
            {/each}
          </div>
        {/if}

        {#if showSaveInput}
          <div class="save-input-row">
            <input
              class="save-name-input"
              type="text"
              bind:value={saveConnectionName}
              placeholder="Connection name (e.g. Work, Personal)"
              aria-label="New connection name"
              onkeydown={(e) => e.key === 'Enter' && handleSaveCurrentConnection()}
            />
            <Button variant="primary" size="sm" onclick={handleSaveCurrentConnection} disabled={!saveConnectionName.trim()}>
              Save connection
            </Button>
            <Button variant="secondary" size="sm" onclick={() => { showSaveInput = false; saveConnectionName = ''; }}>
              Cancel
            </Button>
          </div>
        {:else}
          <Button variant="secondary" size="sm" onclick={() => (showSaveInput = true)}>
            <Icon name="plus" size={14} />
            Save Current Connection
          </Button>
        {/if}
      </div>

      <div class="section-divider"></div>

      {#if backendProcessStore.isManagedBackend}
        <div class="auto-config-notice">
          <span class="status-dot connected"></span>
          <span>Local source-checkout backend is managed by the desktop shell.</span>
        </div>
        <button
          class="advanced-toggle"
          onclick={() => {
            connectionAdvancedTouched = true;
            showConnectionAdvanced = !showConnectionAdvanced;
          }}
        >
          {showConnectionAdvanced ? 'Hide' : 'Show'} Advanced Connection Settings
        </button>
      {/if}

      {#if showConnectionAdvanced}
        <div class="field">
          <label for="api-url">API URL</label>
          <input
            id="api-url"
            type="text"
            bind:value={apiUrl}
            placeholder="http://localhost:8000"
          />
          <p class="hint">The URL of your NymeriaOS API server</p>
        </div>

        <div class="field">
          <label for="api-key">Account Token</label>
          <input
            id="api-key"
            type="password"
            bind:value={apiKey}
            placeholder="nym_..."
          />
          <p class="hint">Per-user account token (<code>nym_...</code>) minted via <code>python run.py users add</code>, or the bootstrap admin token from <code>BOOTSTRAP_TOKEN.txt</code></p>
        </div>

        <!-- Test / Save / Update actions live in the shared footer. -->
      {/if}
    </div>
  {/if}

  <!-- Providers: subscription logins, API keys, local and custom endpoints.
       Backend-first (PATCH /settings and the admin /cliproxy routes), so it
       works from any client incl. the served web UI; only the local
       container controls stay behind the desktop shell (they self-gate on
       Tauri-derived state). No footer: every action applies at once. -->
  {#if activeTab === 'providers' && isAdmin}
    <div class="tab-content tab-content-sectioned">
      <!-- Gated on the FIRST load only. Every save here reloads the
           settings; swapping the page for a loader then would unmount it and
           take the "Saved" banner, the typed fields and the open login flow
           with it. The forms seed themselves once, so the page must also
           not mount before the settings exist (a load that failed still
           shows it: the subscription list does not need them). -->
      {#if !serverSettings && !settingsLoadFailed}
        <p class="loading"><InlineLoader text="Loading provider settings…" /></p>
      {:else}
        <ProvidersPage
          settings={serverSettings}
          {providerCatalog}
          onChanged={handleProvidersChanged}
          onOpenModelPage={() => selectTab('model-provider')}
        />
      {/if}
    </div>
  {/if}

  <!-- Account Tab (current user identity + sign out) -->
  {#if activeTab === 'account'}
    <div class="tab-content">
      <AccountTab />
    </div>
  {/if}

  <!-- Users Tab (admin only) -->
  {#if activeTab === 'users' && isAdmin}
    <div class="tab-content">
      <UsersTab />
    </div>
  {/if}

  <!-- Appearance Tab -->
  {#if activeTab === 'appearance'}
    <div class="tab-content">
      <div class="field">
        <span class="field-label">Theme</span>
        <p class="hint">Choose a color scheme for the interface</p>
        <div class="theme-grid">
          {#each themeList as theme}
            {@const colors = getThemePreviewColors(theme.id)}
            <button
              class="theme-card"
              class:selected={selectedTheme === theme.id}
              onclick={() => handleThemeChange(theme.id)}
            >
              <div class="theme-preview" style="background: {colors.bg};">
                <div class="preview-accent" style="background: {colors.accent};"></div>
                <div class="preview-text" style="color: {colors.text};">Aa</div>
              </div>
              <div class="theme-info">
                <span class="theme-name">{theme.name}</span>
                <span class="theme-desc">{theme.description}</span>
              </div>
            </button>
          {/each}
        </div>
      </div>

      <div class="field">
        <span class="field-label">Chat layout</span>
        <p class="hint">Bubbles sets each reply in a chat-app card. Centered sets the whole conversation in one reading column, with replies as plain text and the message box at the same width.</p>
        <div class="spacing-control" role="radiogroup" aria-label="Chat layout">
          {#each [{ on: true, label: 'Bubbles' }, { on: false, label: 'Centered' }] as opt (opt.label)}
            <button
              class="spacing-seg"
              class:active={showChatBubbles === opt.on}
              type="button"
              role="radio"
              aria-checked={showChatBubbles === opt.on}
              onclick={() => handleChatBubblesChange(opt.on)}
            >{opt.label}</button>
          {/each}
        </div>
      </div>

      <div class="field">
        <span class="field-label">Spacing</span>
        <p class="hint">Standardise the gap between chat messages, sidebar sections, and the dashboard cards. Default keeps each area's current spacing.</p>
        <div class="spacing-control" role="radiogroup" aria-label="Interface spacing">
          {#each spacingOptions as opt}
            <button
              class="spacing-seg"
              class:active={selectedSpacing === opt.id}
              type="button"
              role="radio"
              aria-checked={selectedSpacing === opt.id}
              onclick={() => handleSpacingChange(opt.id)}
            >{opt.label}</button>
          {/each}
        </div>
      </div>

      <div class="field">
        <span class="field-label">Thread details</span>
        <p class="hint">Collapse the row of metadata counts in the thread header into a single summary chip on the right that opens the full breakdown in a popover.</p>
        <label class="bubble-toggle">
          <input
            type="checkbox"
            checked={uiStore.threadHeaderSummary}
            onchange={(e) => uiStore.setThreadHeaderSummary((e.currentTarget as HTMLInputElement).checked)}
          />
          <span>Collapse thread details into a summary chip</span>
        </label>
      </div>

      <div class="field">
        <span class="field-label">Font (testing)</span>
        <p class="hint">Try different body fonts. The Nymeria logo is unaffected.</p>
        <div class="font-grid">
          {#each fontOptions as opt}
            <button
              class="font-card"
              class:selected={selectedFontId === opt.id}
              onclick={() => handleFontChange(opt.id)}
            >
              <span class="font-sample" style="font-family: {opt.stack};">Aa Bb Cc</span>
              <span class="font-name" style="font-family: {opt.stack};">{opt.name}</span>
              <span class="font-desc">{opt.description}</span>
            </button>
          {/each}
        </div>
      </div>

      <div class="field">
        <span class="field-label">Heading font (testing)</span>
        <p class="hint">Pair a distinct font with the body font for h1–h4 elements. The default — single-font system with widened weight ramp — is the more restrained choice; pairing adds visible personality per DESIGN.md §1.</p>
        <div class="font-grid">
          {#each headingFontOptions as opt}
            <button
              class="font-card"
              class:selected={selectedHeadingFontId === opt.id}
              onclick={() => handleHeadingFontChange(opt.id)}
            >
              <span class="font-sample" style="font-family: {opt.stack || 'var(--font-sans)'}; font-weight: 700;">Aa Bb Cc</span>
              <span class="font-name" style="font-family: {opt.stack || 'var(--font-sans)'};">{opt.name}</span>
              <span class="font-desc">{opt.description}</span>
            </button>
          {/each}
        </div>
      </div>

      <div class="field">
        <span class="field-label">Logo font (testing)</span>
        <p class="hint">Try alternative fonts for the Nymeria&#8202;OS wordmark in the sidebar. Temporary picker — pick a favourite and we'll bake it in.</p>
        <div class="font-grid">
          {#each logoFontOptions as opt}
            <button
              class="font-card logo-font-card"
              class:selected={selectedLogoFontId === opt.id}
              onclick={() => handleLogoFontChange(opt.id)}
            >
              <span class="logo-sample" style="font-family: {opt.stack}; font-size: {logoSize}px;">
                <span class="logo-sample-bold" style="font-weight: {logoWeightName}; opacity: {logoOpacityName / 100};">Nymeria</span><span class="logo-sample-light" style="font-weight: {logoWeightOs}; opacity: {logoOpacityOs / 100};">OS</span>
              </span>
              <span class="font-name" style="font-family: {opt.stack};">{opt.name}</span>
              <span class="font-desc">{opt.description}</span>
            </button>
          {/each}
        </div>
      </div>

      <div class="field">
        <div class="logo-tune-header">
          <span class="field-label">Logo tuning (testing)</span>
          <button class="logo-reset-all" onclick={resetAllLogoTuning} type="button">Reset all</button>
        </div>
        <p class="hint">Fine-tune the wordmark's size and the weight / opacity of &ldquo;Nymeria&rdquo; and &ldquo;OS&rdquo; independently. Changes apply live to the sidebar and to the previews above.</p>

        <div class="logo-stepper-list">
          <!-- Color -->
          <div class="logo-stepper-row">
            <span class="logo-stepper-label">Color</span>
            <div class="logo-color-controls" role="radiogroup" aria-label="Logo color">
              <button class="color-seg" class:active={logoColor === 'accent'} type="button" role="radio" aria-checked={logoColor === 'accent'} onclick={() => setLogoColor('accent')}>Accent</button>
              <button class="color-seg" class:active={logoColor === 'white'} type="button" role="radio" aria-checked={logoColor === 'white'} onclick={() => setLogoColor('white')}>White</button>
              <button class="color-seg" class:active={logoColor === 'black'} type="button" role="radio" aria-checked={logoColor === 'black'} onclick={() => setLogoColor('black')}>Black</button>
            </div>
            <button class="logo-reset-btn" type="button" disabled={logoColor === LOGO_COLOR_DEFAULT} onclick={resetLogoColor}>Reset color</button>
          </div>

          <!-- Size -->
          <div class="logo-stepper-row">
            <span class="logo-stepper-label">Size</span>
            <div class="logo-stepper-controls">
              <button class="stepper-btn" type="button" aria-label="Decrease size" disabled={logoSize <= LOGO_SIZE_MIN} onclick={() => setLogoSize(logoSize - 1)}>−</button>
              <span class="stepper-value">{logoSize}px</span>
              <button class="stepper-btn" type="button" aria-label="Increase size" disabled={logoSize >= LOGO_SIZE_MAX} onclick={() => setLogoSize(logoSize + 1)}>+</button>
            </div>
            <button class="logo-reset-btn" type="button" disabled={logoSize === LOGO_SIZE_DEFAULT} onclick={resetLogoSize}>Reset size</button>
          </div>

          <!-- Nymeria weight -->
          <div class="logo-stepper-row">
            <span class="logo-stepper-label">&ldquo;Nymeria&rdquo; weight</span>
            <div class="logo-stepper-controls">
              <button class="stepper-btn" type="button" aria-label="Decrease Nymeria weight" disabled={logoWeightName <= LOGO_WEIGHT_STEPS[0]} onclick={() => stepLogoWeight('name', -1)}>−</button>
              <span class="stepper-value">{logoWeightName}</span>
              <button class="stepper-btn" type="button" aria-label="Increase Nymeria weight" disabled={logoWeightName >= LOGO_WEIGHT_STEPS[LOGO_WEIGHT_STEPS.length - 1]} onclick={() => stepLogoWeight('name', 1)}>+</button>
            </div>
            <button class="logo-reset-btn" type="button" disabled={logoWeightName === LOGO_WEIGHT_NAME_DEFAULT} onclick={resetLogoWeightName} aria-label='Reset "Nymeria" weight'>Reset weight</button>
          </div>

          <!-- Nymeria opacity -->
          <div class="logo-stepper-row">
            <span class="logo-stepper-label">&ldquo;Nymeria&rdquo; opacity</span>
            <div class="logo-stepper-controls">
              <button class="stepper-btn" type="button" aria-label="Decrease Nymeria opacity" disabled={logoOpacityName <= LOGO_OPACITY_MIN} onclick={() => setLogoOpacity('name', logoOpacityName - 10)}>−</button>
              <span class="stepper-value">{logoOpacityName}%</span>
              <button class="stepper-btn" type="button" aria-label="Increase Nymeria opacity" disabled={logoOpacityName >= LOGO_OPACITY_MAX} onclick={() => setLogoOpacity('name', logoOpacityName + 10)}>+</button>
            </div>
            <button class="logo-reset-btn" type="button" disabled={logoOpacityName === LOGO_OPACITY_DEFAULT} onclick={resetLogoOpacityName} aria-label='Reset "Nymeria" opacity'>Reset opacity</button>
          </div>

          <!-- OS weight -->
          <div class="logo-stepper-row">
            <span class="logo-stepper-label">&ldquo;OS&rdquo; weight</span>
            <div class="logo-stepper-controls">
              <button class="stepper-btn" type="button" aria-label="Decrease OS weight" disabled={logoWeightOs <= LOGO_WEIGHT_STEPS[0]} onclick={() => stepLogoWeight('os', -1)}>−</button>
              <span class="stepper-value">{logoWeightOs}</span>
              <button class="stepper-btn" type="button" aria-label="Increase OS weight" disabled={logoWeightOs >= LOGO_WEIGHT_STEPS[LOGO_WEIGHT_STEPS.length - 1]} onclick={() => stepLogoWeight('os', 1)}>+</button>
            </div>
            <button class="logo-reset-btn" type="button" disabled={logoWeightOs === LOGO_WEIGHT_OS_DEFAULT} onclick={resetLogoWeightOs} aria-label='Reset "OS" weight'>Reset weight</button>
          </div>

          <!-- OS opacity -->
          <div class="logo-stepper-row">
            <span class="logo-stepper-label">&ldquo;OS&rdquo; opacity</span>
            <div class="logo-stepper-controls">
              <button class="stepper-btn" type="button" aria-label="Decrease OS opacity" disabled={logoOpacityOs <= LOGO_OPACITY_MIN} onclick={() => setLogoOpacity('os', logoOpacityOs - 10)}>−</button>
              <span class="stepper-value">{logoOpacityOs}%</span>
              <button class="stepper-btn" type="button" aria-label="Increase OS opacity" disabled={logoOpacityOs >= LOGO_OPACITY_MAX} onclick={() => setLogoOpacity('os', logoOpacityOs + 10)}>+</button>
            </div>
            <button class="logo-reset-btn" type="button" disabled={logoOpacityOs === LOGO_OPACITY_DEFAULT} onclick={resetLogoOpacityOs} aria-label='Reset "OS" opacity'>Reset opacity</button>
          </div>
        </div>
      </div>

      <div class="field checkbox-field">
        <input
          id="global-show-autonomous-prompts"
          type="checkbox"
          checked={configStore.showAutonomousPrompts}
          onchange={(e) => (configStore.showAutonomousPrompts = e.currentTarget.checked)}
        />
        <label for="global-show-autonomous-prompts">Show autonomous prompts</label>
        <p class="hint">
          Show the prompts sent by the scheduler, watchdog, and triggers as
          messages in chat (both live and in history). You can still force
          this on for a specific thread from its Thread Settings.
        </p>
      </div>

      <div class="field checkbox-field">
        <input
          id="global-describe-tool-calls"
          type="checkbox"
          checked={configStore.describeToolCalls}
          onchange={(e) => (configStore.describeToolCalls = e.currentTarget.checked)}
        />
        <label for="global-describe-tool-calls">Describe tool calls</label>
        <p class="hint">
          Show a short plain-English summary next to each tool name on the
          collapsed tool cards, so you can follow what the agent is doing
          without expanding them.
        </p>
      </div>

      <div class="field checkbox-field">
        <input
          id="global-developer-mode"
          type="checkbox"
          checked={configStore.developerMode}
          onchange={(e) => (configStore.developerMode = e.currentTarget.checked)}
        />
        <label for="global-developer-mode">Developer mode</label>
        <p class="hint">
          Unlock developer and debugging tools. Adds a raw checkpoint button to
          the thread header that previews or downloads the exact agent state
          stored for that thread, useful for verifying how tool calls and
          earlier turns are persisted.
        </p>
      </div>
    </div>
  {/if}

  <!-- Model pages (Model, Context, Other models, Generation): the same four
       pages, in the same order, as the per-thread Model group
       (utils/settingsLayout.ts). One Save commits all four. -->
  {#if isModelPage(activeTab) && isAdmin}
    <div class="tab-content tab-content-sectioned">
      {#if loadingSettings}
        <p class="loading"><InlineLoader text="Loading model settings…" /></p>
      {:else}
        <GlobalModelSettings
          section={modelSectionFor(activeTab)}
          bind:displayProvider
          bind:llmProviderRoute
          bind:llmModel
          bind:llmExtendedThinking
          bind:llmReasoningEffort
          bind:llmThinkingDisplay
          bind:llmContextLength
          bind:llmOllamaNumCtx
          bind:llmBaseUrl
          bind:openaiApiMode
          bind:llmBackgroundModel
          bind:llmBackgroundBaseUrl
          bind:llmMaxTokens
          bind:llmUseModelDefaults
          bind:llmTemperature
          bind:llmTopP
          bind:llmTopK
          bind:llmFrequencyPenalty
          bind:llmPresencePenalty
          bind:contextManagement
          bind:compactThresholdMode
          bind:compactThreshold
          bind:compactThresholdTokens
          bind:slidingWindowCycles
          bind:idleCompactEnabled
          bind:idleCompactAfterSeconds
          bind:idleCompactMinMode
          bind:idleCompactMinTokens
          bind:idleCompactMinPct
          bind:idleCompactCacheAware
          bind:llmFallbackModels
          bind:llmFallbackHoldSeconds
          bind:llmFallbackSwitchMode
          bind:llmRefusalSwapMode
          bind:llmFallbackPromptTimeoutSeconds
          {llmProvider}
          {providerCatalog}
          providerGroups={settingsProviderGroups}
          availableModels={availableModelsState}
          onOpenProviders={() => selectTab('providers')}
        />
      {/if}
    </div>
  {/if}

  <!-- Agent Tab -->
  {#if activeTab === 'agent' && isAdmin}
    <div class="tab-content tab-content-sectioned">
      {#if loadingSettings}
        <p class="loading"><InlineLoader text="Loading agent settings…" /></p>
      {:else}
        <GlobalAgentSettings
          bind:dynamicToolBinding
          bind:sequentialToolExecution
          bind:watchdogEnabled
          bind:watchdogIntervalMinutes
          bind:todoStalenessMinutes
          bind:logLevel
        />
      {/if}
    </div>
  {/if}

  <!-- My RAG Tab (per-user; the server-wide engine has its own admin tab) -->
  {#if activeTab === 'rag'}
    <div class="tab-content">
      <div class="section-heading">My RAG (this account)</div>
      {#if ragUserLoading}
        <p class="loading"><InlineLoader text="Loading RAG settings…" /></p>
      {:else}
        <div class="field checkbox-field">
          <input id="rag-enabled" type="checkbox" bind:checked={ragEnabled} />
          <label for="rag-enabled">Enable semantic memory (RAG)</label>
          <p class="hint">Let the agent search your own past threads, tool results, and notes</p>
        </div>

        <div class="field">
          <label for="rag-retrieval-mode">Retrieval mode</label>
          <select id="rag-retrieval-mode" bind:value={ragRetrievalMode}>
            <option value="hybrid">Hybrid (BM25 + vector)</option>
            <option value="vector">Vector-only</option>
          </select>
          <p class="hint">
            {#if ragRetrievalMode === 'hybrid'}
              Robust default. If the embedder underperforms, BM25 still salvages the ranking so RAG stays useful.
            {:else}
              Vector-only. Typically scores a little higher with a strong embedder, but returns nothing if embeddings fail.
            {/if}
          </p>
        </div>

        <div class="field checkbox-field">
          <input id="rag-rerank-enabled" type="checkbox" bind:checked={ragRerankEnabled} />
          <label for="rag-rerank-enabled">Use reranker</label>
          <p class="hint">Reorder results for accuracy (adds latency; uses the server's configured reranker)</p>
        </div>

        <div class="section-heading">Content searched</div>
        <div class="field checkbox-field">
          <input id="rag-inc-conv" type="checkbox" bind:checked={ragIncludeConversations} />
          <label for="rag-inc-conv">Threads</label>
        </div>
        <div class="field checkbox-field">
          <input id="rag-inc-mem" type="checkbox" bind:checked={ragIncludeMemories} />
          <label for="rag-inc-mem">Saved memories</label>
        </div>
        <div class="field checkbox-field">
          <input id="rag-inc-todo" type="checkbox" bind:checked={ragIncludeTodos} />
          <label for="rag-inc-todo">Completed tasks</label>
        </div>
        <div class="field checkbox-field">
          <input id="rag-inc-tool" type="checkbox" bind:checked={ragIncludeTools} />
          <label for="rag-inc-tool">Tool results</label>
        </div>
        <SliderField
          id="rag-max-chunks"
          label="Max results per search"
          bind:value={ragMaxChunks}
          min={1}
          max={10}
          step={1}
        />
        <div class="field checkbox-field">
          <input id="rag-auto-flush" type="checkbox" bind:checked={ragAutoFlush} />
          <label for="rag-auto-flush">Auto-flush before context trims</label>
          <p class="hint">Preserve important context to memory before the window is trimmed</p>
        </div>

      {/if}
    </div>
  {/if}

  <!-- RAG Engine Tab (server-wide, admin) -->
  {#if activeTab === 'ragengine' && isAdmin}
    <div class="tab-content">
      {#if loadingSettings}
        <p class="loading"><InlineLoader text="Loading RAG engine settings…" /></p>
      {:else}
        <p class="hint" style="margin-bottom: var(--spacing-md);">
          Server-wide retrieval engine shared by every account. Each user's own
          toggles (including "Use reranker") live in My RAG.
        </p>
        <div class="field checkbox-field">
          <input id="rag-embed-tools" type="checkbox" bind:checked={ragEmbedToolResults} />
          <label for="rag-embed-tools">Embed tool results</label>
          <p class="hint">Index tool output as retrievable chunks (deduped at ingest)</p>
        </div>
        <div class="field">
          <label for="rag-embed-provider">Embedding provider</label>
          <select id="rag-embed-provider" bind:value={embeddingProvider}>
            <option value="openai">OpenAI-compatible (incl. Voyage)</option>
            <option value="cohere">Cohere (native)</option>
            <option value="gemini">Gemini (native)</option>
            <option value="local">Local (on-device)</option>
          </select>
        </div>
        <div class="field">
          <label for="rag-embed-model">Embedding model</label>
          <input id="rag-embed-model" type="text" bind:value={embeddingModel} />
        </div>
        <div class="field">
          <label for="rag-embed-dims">Embedding dimensions</label>
          <input id="rag-embed-dims" type="number" step="1" bind:value={embeddingDimensions} />
          <p class="hint">Vector width. Blank keeps the legacy 1536 slot. Changing the embedder needs a server restart, and a dimension change needs `nymeria reembed`.</p>
        </div>
        <div class="field">
          <label for="rag-rerank-provider">Reranker provider</label>
          <select id="rag-rerank-provider" bind:value={ragRerankProvider}>
            <option value="llm">LLM (thread model)</option>
            <option value="voyage">Voyage</option>
            <option value="cohere">Cohere</option>
            <option value="zeroentropy">ZeroEntropy</option>
            <option value="local">Local cross-encoder</option>
          </select>
          <p class="hint">The engine each user's "Use reranker" toggle drives. Managed providers need a reranker API key; 'local' needs the local-rag extra.</p>
        </div>
        {#if ragRerankProvider !== 'llm'}
          <div class="field">
            <label for="rag-rerank-model">Reranker model</label>
            <input id="rag-rerank-model" type="text" bind:value={ragRerankModel} placeholder="e.g. rerank-2.5-lite" />
          </div>
        {/if}
      {/if}
    </div>
  {/if}

  <!-- System Prompt Tab -->
  {#if activeTab === 'persona' && isAdmin}
    <div class="tab-content">
      <SystemPromptEditor
        bind:this={systemPromptEditor}
        bind:dirtyCount={personaDirtyCount}
        bind:resettable={personaResettable}
        bind:busy={personaBusy}
      />
    </div>
  {/if}

  <!-- Dreaming Tab -->
  {#if activeTab === 'dream' && isAdmin}
    <div class="tab-content">
      {#if loadingSettings}
        <p class="loading"><InlineLoader text="Loading dreaming settings…" /></p>
      {:else}
        <p class="hint" style="margin-bottom: var(--spacing-md);">
          Global defaults for the background dreaming cycle. A thread's own Dreaming
          tab overrides any of these for that thread; leave a thread's field blank to
          inherit the value here. Dreaming itself is off by default and is turned on
          per thread, not here.
        </p>
        <p class="hint" style="margin-bottom: var(--spacing-md);">
          Dreaming is experimental and untested in real use. For dependable
          self-improvement, prefer a recurring TODO on the thread (ask Nymeria to set
          one up): it runs as a normal, visible turn.
        </p>

        <div class="field">
          <label for="dream-default-interval">Min interval (hours)</label>
          <input
            id="dream-default-interval"
            type="number"
            min="1"
            max="168"
            step="1"
            bind:value={dreamDefaultMinIntervalHours}
          />
          <p class="hint">Shortest gap between dreams for a thread that does not override it.</p>
        </div>

        <div class="field">
          <label for="dream-default-idle">Min idle (minutes)</label>
          <input
            id="dream-default-idle"
            type="number"
            min="5"
            max="10080"
            step="5"
            bind:value={dreamDefaultMinIdleMinutes}
          />
          <p class="hint">How long a thread must be quiet before a dream may start.</p>
        </div>

        <div class="field">
          <label for="dream-default-turns">Min turns since last</label>
          <input
            id="dream-default-turns"
            type="number"
            min="1"
            max="10000"
            step="1"
            bind:value={dreamDefaultMinTurnsSinceLast}
          />
          <p class="hint">New user turns required since the last dream before another may fire.</p>
        </div>

        <div class="field">
          <label for="dream-default-model">Dream model</label>
          <input
            id="dream-default-model"
            type="text"
            bind:value={dreamDefaultModel}
            placeholder="Global default model"
            maxlength={120}
          />
          <p class="hint">Model dream turns run on. Leave blank to use the global default model.</p>
        </div>

        <DreamPromptEditor bind:this={dreamPromptEditor} bind:dirtyCount={dreamPromptDirtyCount} />
      {/if}
    </div>
  {/if}

  <!-- Global Memory Tab -->
  {#if activeTab === 'memory'}
    <div class="tab-content">
      <GlobalMemoryEditor />
      {#if isAdmin}
        <!-- Server-wide, so admins only; it has its own Save in the footer. -->
        <div class="memory-limit">
        <SettingsSection
          title="Limits"
          description="Server-wide: these apply to every account on this backend. Each is the most characters that memory may hold before the agent must consolidate."
        >
          <SettingsField
            label="Global memory limit"
            for="global-memory-char-limit"
            hint="All of one account's global memories together. Global memory is loaded into every thread, so keep it the tightest."
            narrow
          >
            <input id="global-memory-char-limit" type="number" min="1" max="2000000" step="500" bind:value={globalMemoryCharLimit} disabled={loadingSettings} />
          </SettingsField>
          <SettingsField
            label="Thread notepad limit"
            for="thread-memory-char-limit"
            hint="Default for each thread's notepad. A thread can set its own on its Memory tab."
            narrow
          >
            <input id="thread-memory-char-limit" type="number" min="1" max="2000000" step="500" bind:value={threadMemoryCharLimit} disabled={loadingSettings} />
          </SettingsField>
          <SettingsField
            label="Team memory limit"
            for="team-memory-char-limit"
            hint="All of one team's shared memories together, counted per team."
            narrow
          >
            <input id="team-memory-char-limit" type="number" min="1" max="2000000" step="500" bind:value={teamMemoryCharLimit} disabled={loadingSettings} />
          </SettingsField>
        </SettingsSection>
        </div>
      {/if}
    </div>
  {/if}

  <!-- Tools Tab -->
  {#if activeTab === 'tools'}
    <div class="tab-content">
      <ToolManagementPanel
        bind:this={toolsPanel}
        bind:dirtyCount={toolsDirtyCount}
        bind:busy={toolsBusy}
        bind:statusText={toolsStatusText}
        bind:statusKind={toolsStatusKind}
      />
    </div>
  {/if}

  <!-- MCP Tab -->
  {#if activeTab === 'mcp'}
    <div class="tab-content">
      <MCPManagementPanel
        bind:this={mcpPanel}
        bind:dirtyCount={mcpDirtyCount}
        bind:busy={mcpBusy}
        bind:statusText={mcpStatusText}
        bind:statusKind={mcpStatusKind}
      />
    </div>
  {/if}

  <!-- Connections Tab -->
  {#if activeTab === 'credentials'}
    <div class="tab-content">
      <CredentialManagerPanel />
    </div>
  {/if}

  <!-- Skills Tab -->
  {#if activeTab === 'skills'}
    <div class="tab-content tab-content-full">
      <SkillsPanel />
    </div>
  {/if}

  {#if activeTab === 'notifications'}
    <div class="tab-content tab-content-full">
      <NotificationsPanel />
    </div>
  {/if}

  <!-- Voice Tab -->
  {#if activeTab === 'voice' && isAdmin}
    <div class="tab-content">
      {#if loadingSettings}
        <p class="loading"><InlineLoader text="Loading voice settings…" /></p>
      {:else}
        <h3 class="section-heading">Text-to-Speech (TTS)</h3>

        <div class="field">
          <label for="tts-provider">TTS Provider</label>
          <select id="tts-provider" bind:value={ttsProvider}>
            <option value="none">None (disabled)</option>
            <option value="cartesia">Cartesia Sonic</option>
            <option value="gemini">Gemini TTS</option>
            <option value="openai">OpenAI</option>
            <option value="qwen3">Qwen3-TTS (Local)</option>
          </select>
          <p class="hint">
            {#if ttsProvider === 'cartesia'}
              Cartesia Sonic-3 with ultra-low latency (~90ms) and speed/emotion controls
            {:else if ttsProvider === 'gemini'}
              Google Gemini 3.1 Flash TTS with 30 voices, 70+ languages, and audio tag support
            {:else if ttsProvider === 'openai'}
              Uses OpenAI TTS API (tts-1, tts-1-hd)
            {:else if ttsProvider === 'qwen3'}
              Local Qwen3-TTS via OpenAI-compatible server
            {:else}
              TTS disabled. Voice endpoints will not return audio
            {/if}
          </p>
        </div>

        {#if ttsProvider !== 'none'}
          {#if ttsProvider !== 'gemini' && ttsProvider !== 'cartesia'}
            <div class="field">
              <label for="tts-base-url">Base URL</label>
              <input
                id="tts-base-url"
                type="text"
                bind:value={ttsBaseUrl}
                placeholder={ttsProvider === 'openai' ? 'https://api.openai.com/v1' : 'http://localhost:8880/v1'}
              />
              <p class="hint">Leave empty for default ({ttsProvider === 'openai' ? 'api.openai.com' : 'localhost:8880'})</p>
            </div>
          {/if}

          <div class="field">
            <label for="tts-model">Model</label>
            <input
              id="tts-model"
              type="text"
              bind:value={ttsModel}
              placeholder={ttsProvider === 'cartesia' ? 'sonic-3' : ttsProvider === 'gemini' ? 'gemini-3.1-flash-tts-preview' : ttsProvider === 'openai' ? 'tts-1-hd' : 'Qwen3-TTS-0.6B'}
            />
          </div>

          <div class="field">
            <label for="tts-voice">Voice</label>
            <input
              id="tts-voice"
              type="text"
              bind:value={ttsVoice}
              placeholder={ttsProvider === 'cartesia' ? 'Voice ID from play.cartesia.ai' : ttsProvider === 'gemini' ? 'Kore' : ttsProvider === 'openai' ? 'nova' : 'default'}
            />
            <p class="hint">
              {#if ttsProvider === 'cartesia'}
                Voice UUID from <a href="https://play.cartesia.ai/voices" target="_blank">play.cartesia.ai/voices</a>
              {:else if ttsProvider === 'gemini'}
                Options: Kore, Puck, Charon, Algenib, Leda, Orus, Zephyr, and more
              {:else if ttsProvider === 'openai'}
                Options: alloy, echo, fable, onyx, nova, shimmer
              {:else}
                Voice ID or reference audio path for Qwen3-TTS
              {/if}
            </p>
          </div>

          {#if ttsProvider !== 'gemini'}
            {#if ttsProvider !== 'cartesia'}
              <div class="field">
                <label for="tts-format">Output Format</label>
                <select id="tts-format" bind:value={ttsOutputFormat}>
                  <option value="mp3">MP3</option>
                  <option value="wav">WAV</option>
                  <option value="opus">Opus</option>
                  <option value="aac">AAC</option>
                </select>
              </div>
            {/if}

            <SliderField
              id="tts-speed"
              label="Speed"
              bind:value={ttsSpeed}
              min={0.25}
              max={4}
              step={0.25}
              format={(v) => `${v.toFixed(2)}x`}
            />
          {/if}
        {/if}

        <h3 class="section-heading">Speech-to-Text (STT)</h3>

        <div class="field">
          <label for="stt-provider">STT Provider</label>
          <select id="stt-provider" bind:value={sttProvider}>
            <option value="none">None (disabled)</option>
            <option value="openai">OpenAI</option>
            <option value="faster-whisper">Faster-Whisper (Local)</option>
          </select>
          <p class="hint">
            {#if sttProvider === 'openai'}
              Uses OpenAI transcription API (gpt-4o-mini-transcribe)
            {:else if sttProvider === 'faster-whisper'}
              Local faster-whisper via OpenAI-compatible server
            {:else}
              STT disabled. Voice endpoints will not accept audio
            {/if}
          </p>
        </div>

        {#if sttProvider !== 'none'}
          <div class="field">
            <label for="stt-base-url">Base URL</label>
            <input
              id="stt-base-url"
              type="text"
              bind:value={sttBaseUrl}
              placeholder={sttProvider === 'openai' ? 'https://api.openai.com/v1' : 'http://localhost:8003/v1'}
            />
            <p class="hint">Leave empty for default ({sttProvider === 'openai' ? 'api.openai.com' : 'localhost:8003'})</p>
          </div>

          <div class="field">
            <label for="stt-model">Model</label>
            <input
              id="stt-model"
              type="text"
              bind:value={sttModel}
              placeholder={sttProvider === 'openai' ? 'gpt-4o-mini-transcribe' : 'large-v3-turbo'}
            />
          </div>

          <div class="field">
            <label for="stt-language">Language Hint</label>
            <input
              id="stt-language"
              type="text"
              bind:value={sttLanguage}
              placeholder="en"
              style="max-width: 120px;"
            />
            <p class="hint">Optional ISO 639-1 code (e.g., en, es, de). Improves accuracy.</p>
          </div>
        {/if}

        <h3 class="section-heading">Watch / Default Thread</h3>

        <div class="field">
          <label for="voice-thread">Voice Thread</label>
          <select id="voice-thread" bind:value={voiceDefaultThreadId}>
            <option value="">watch-default (auto-created)</option>
            {#each threadsStore.threads as thread}
              <option value={thread.id}>{thread.title || thread.id}</option>
            {/each}
          </select>
          <p class="hint">Thread used by the watch app and /voice/chat endpoint when no thread is specified</p>
        </div>
      {/if}
    </div>
  {/if}

      </div>
      {/key}
    </main>
  </div>

  <!-- Tab-aware sticky commit footer (#25): one status slot on the left, the
       active tab's secondary + primary actions on the right, always visible
       instead of buried at the end of the scrolling tab body. Hidden on tabs
       with no panel-level commit. -->
  {#if footerVisible}
    <footer class="settings-footer">
      <div class="footer-status">
        {#if footerStatus.text}
          <span
            class="footer-status-text"
            class:success={footerStatus.kind === 'success'}
            class:error={footerStatus.kind === 'error'}
            role="status"
          >
            {#if footerStatus.kind === 'success'}
              <Icon name="success" size={14} />
            {:else if footerStatus.kind === 'error'}
              <Icon name="error" size={14} />
            {/if}
            {footerStatus.text}
          </span>
        {:else if activeDirtyCount > 0}
          <span class="footer-status-text">
            {activeDirtyCount} unsaved {activeDirtyCount === 1 ? 'change' : 'changes'}
          </span>
        {/if}
      </div>
      <div class="footer-actions">
        {#if activeTab === 'connection'}
          <Button variant="secondary" onclick={handleTestConnection} disabled={testStatus === 'testing'}>
            {testStatus === 'testing' ? 'Testing…' : 'Test Connection'}
          </Button>
          {#if editingConnectionId}
            <Button variant="secondary" onclick={handleCancelEdit} disabled={connectionSaving}>
              Cancel Edit
            </Button>
            <Button variant="primary" onclick={handleUpdateConnection} disabled={connectionSaving}>
              {connectionSaving ? 'Updating…' : 'Update Connection'}
            </Button>
          {:else}
            <Button variant="primary" onclick={handleSaveConnection} disabled={connectionSaving}>
              {connectionSaving ? 'Saving…' : 'Save Connection'}
            </Button>
          {/if}
        {:else if isModelPage(activeTab) && isAdmin}
          <Button variant="primary" onclick={() => saveServerGroup('model')} disabled={savingSettings || loadingSettings || !modelDirtyCount}>
            {savingSettings ? 'Saving…' : 'Save Model Settings'}
          </Button>
        {:else if activeTab === 'memory' && isAdmin}
          <Button variant="primary" onclick={() => saveServerGroup('memory')} disabled={savingSettings || loadingSettings || !(dirtyByTab.memory ?? 0)}>
            {savingSettings ? 'Saving…' : 'Save Memory Limits'}
          </Button>
        {:else if activeTab === 'agent' && isAdmin}
          <Button variant="primary" onclick={() => saveServerGroup('agent')} disabled={savingSettings || loadingSettings || !(dirtyByTab.agent ?? 0)}>
            {savingSettings ? 'Saving…' : 'Save Agent Settings'}
          </Button>
        {:else if activeTab === 'rag'}
          <Button variant="primary" onclick={handleSaveRagUserSettings} disabled={ragUserSaving || ragUserLoading || !(dirtyByTab.rag ?? 0)}>
            {ragUserSaving ? 'Saving…' : 'Save RAG Settings'}
          </Button>
        {:else if activeTab === 'ragengine' && isAdmin}
          <Button variant="primary" onclick={() => saveServerGroup('ragengine')} disabled={savingSettings || loadingSettings || !(dirtyByTab.ragengine ?? 0)}>
            {savingSettings ? 'Saving…' : 'Save RAG Engine'}
          </Button>
        {:else if activeTab === 'persona' && isAdmin}
          <Button variant="secondary" onclick={() => systemPromptEditor?.resetToDefault()} disabled={personaBusy || !personaResettable}>
            Reset to Default
          </Button>
          <Button variant="primary" onclick={() => systemPromptEditor?.save()} disabled={personaBusy || !personaDirtyCount}>
            Save System Prompt
          </Button>
        {:else if activeTab === 'dream' && isAdmin}
          <Button variant="primary" onclick={handleSaveDreamTab} disabled={savingSettings || loadingSettings || !(dirtyByTab.dream ?? 0)}>
            {savingSettings ? 'Saving…' : 'Save Dreaming Settings'}
          </Button>
        {:else if activeTab === 'voice' && isAdmin}
          <Button variant="primary" onclick={() => saveServerGroup('voice')} disabled={savingSettings || loadingSettings || !(dirtyByTab.voice ?? 0)}>
            {savingSettings ? 'Saving…' : 'Save Voice Settings'}
          </Button>
        {:else if activeTab === 'tools'}
          <Button variant="secondary" onclick={() => toolsPanel?.resetDefaults()} disabled={toolsBusy}>
            Reset to NymeriaOS Defaults
          </Button>
          <Button variant="primary" onclick={() => toolsPanel?.save()} disabled={toolsBusy || !toolsDirtyCount}>
            {toolsBusy ? 'Saving…' : 'Save Changes'}
          </Button>
        {:else if activeTab === 'mcp'}
          <Button variant="ghost" onclick={() => mcpPanel?.discardChanges()} disabled={mcpBusy || !mcpDirtyCount}>
            Discard Changes
          </Button>
          <Button variant="primary" onclick={() => mcpPanel?.save()} disabled={mcpBusy || !mcpDirtyCount}>
            {mcpBusy ? 'Saving…' : 'Save Changes'}
          </Button>
        {/if}
      </div>
    </footer>
  {/if}

</div>

<style>
  .settings-panel {
    display: flex;
    flex-direction: column;
    /* Viewport-adaptive between a floor and a ceiling: bigger windows get a
       bigger panel (less scrolling in the long tabs), ultrawides stop at the
       cap, small laptops clamp down. Size depends only on the window, never
       on content, so tabs still never resize the modal. The height term also
       stays under Modal's 90vh ceiling (minus its header strip) so the
       panel's own pinned footer is never pushed into Modal's scroll area. */
    width: clamp(720px, 72vw, 1240px);
    height: min(clamp(560px, 82vh, 920px), calc(90vh - 64px));
    max-width: 90vw;
    /* Pull flush against the parent Modal's content padding so the sidebar
       can run edge-to-edge with the modal frame. */
    margin: calc(-1 * var(--spacing-lg));
  }

  .settings-layout {
    display: flex;
    flex: 1;
    min-height: 0;
    gap: 0;
  }

  /* Sticky, tab-aware save footer (#25). Sibling of .settings-layout so it
     pins to the panel bottom while the tab body scrolls above it. Mirrors the
     ThreadSettingsPanel .modal-footer idiom. */
  .settings-footer {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--spacing-sm);
    padding: var(--spacing-md) var(--spacing-lg);
    border-top: 1px solid var(--border-default);
    background: var(--bg-elevated);
    flex-shrink: 0;
  }

  .footer-status {
    min-width: 0;
    color: var(--text-muted);
    font-size: var(--font-size-sm);
  }

  .footer-status-text {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    min-width: 0;
  }

  .footer-status-text.success {
    color: var(--success);
  }

  .footer-status-text.error {
    color: var(--error);
  }

  .footer-actions {
    display: flex;
    gap: var(--spacing-sm);
    margin-left: auto;
    flex-shrink: 0;
  }

  /* --- Left sidebar --- */
  .settings-sidebar {
    flex: 0 0 220px;
    display: flex;
    flex-direction: column;
    /* Dense enough that every group fits the panel without scrolling. */
    gap: var(--spacing-md);
    padding: var(--spacing-md) var(--spacing-sm) var(--spacing-lg) var(--spacing-md);
    border-right: 1px solid var(--border-subtle);
    background: var(--bg-base);
    overflow-y: auto;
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

  .nav-item:hover:not(:disabled) {
    background: var(--bg-hover);
    color: var(--text-primary);
  }
  .nav-item:hover:not(:disabled) :global(svg) {
    color: var(--text-secondary);
  }

  .nav-item.active {
    background: var(--bg-elevated-2);
    color: var(--text-primary);
  }
  .nav-item.active :global(svg) {
    color: var(--accent-primary);
  }

  .nav-item:disabled {
    opacity: 0.4;
    cursor: not-allowed;
  }

  .nav-label {
    flex: 1;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  /* Grey unsaved-changes count on a tab's nav entry. Deliberately muted:
     informational, not an alarm. */
  .nav-badge {
    flex-shrink: 0;
    min-width: 18px;
    height: 18px;
    padding: 0 5px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    border-radius: 9px;
    font-size: 11px;
    font-weight: 600;
    line-height: 1;
    color: var(--text-muted);
    background: var(--bg-elevated-2);
    border: 1px solid var(--border-default);
  }

  .nav-item.active .nav-badge {
    background: var(--bg-elevated);
  }

  /* --- Right content area --- */
  /* The settings scroll standard (shared with ThreadSettingsPanel): this
     column is the ONE scroll surface for every tab, so the scrollbar always
     sits flush at the panel edge. Tab bodies flow and never create their own
     vertical scroll region (native textarea scroll and bounded nested card
     bodies are fine); pinned chrome (nav rail, footer) lives outside. */
  .settings-content {
    flex: 1;
    min-width: 0;
    overflow-y: auto;
    padding: var(--spacing-lg) var(--spacing-lg) var(--spacing-lg) var(--spacing-lg);
  }

  /* Wrapper around all tab content. `{#key activeTab}` re-mounts this on
     every tab change, firing the shared TAB_FADE entrance (in:fly above) —
     a subtle fade + slight upward slide so the swap feels smooth rather
     than snapping. Same recipe as the right-panel tab swap. */
  .tab-fade {
    height: 100%;
    display: flex;
    flex-direction: column;
    min-height: 0;
  }

  .tab-content {
    display: flex;
    flex-direction: column;
    /* Airy row rhythm (matches the Perplexity settings reference): rows breathe
       at 24px rather than 16px. Section headings add their own top margin on top
       of this gap for a larger between-section break. */
    gap: var(--spacing-lg);
    /* Fill the content area so each tab uses identical space and the panel
       can't resize when switching between tabs. */
    height: 100%;
    min-height: 0;
  }

  /* Previously this modifier imposed its own heights / min-widths which made
     the modal grow on certain tabs. Now it just fills the fixed content
     frame so layout stays identical across every tab. (Its sibling
     .tab-tools-flex fill died with the Tools/MCP inner scroll: those tabs
     flow in the outer .settings-content scroll like every other tab.) */
  .tab-content-full {
    min-height: 0;
  }

  /* Lines the limit section up with the memory editor above it, which pads
     itself. */
  .memory-limit {
    padding: 0 var(--spacing-lg);
  }

  /* Tab bodies built from SettingsSection blocks: the sections carry their
     own spacing, the same as in the per-thread settings tabs. */
  .tab-content-sectioned {
    display: block;
  }

  /* A shared row component used in a gap-spaced tab body: the tab's own row
     gap does the spacing. */
  .tab-content:not(.tab-content-sectioned) :global(.settings-row) {
    margin-bottom: 0;
  }

  .field {
    display: flex;
    flex-direction: column;
    gap: var(--spacing-xs);
  }

  /* §5 readable measure: under the adaptive clamp the content column can
     reach ~1000px, far past a comfortable form width. Cap the bare form
     controls and reading text; grids and rich pickers (theme cards,
     provider select) keep the full column. */
  .field > input,
  .field > select {
    max-width: 720px;
  }

  .field .hint {
    max-width: 70ch;
  }

  .section-heading {
    font-size: var(--font-size-md);
    font-weight: 600;
    color: var(--text-primary);
    /* Larger top margin opens a clear break before each section (adds on top of
       the .tab-content row gap for ~48px between sections, matching Perplexity);
       the divider sits a touch lower for breathing room above the first row. */
    margin: var(--spacing-lg) 0 0 0;
    padding-bottom: var(--spacing-sm);
    border-bottom: 1px solid var(--border-subtle);
  }

  .checkbox-field {
    flex-direction: row;
    align-items: center;
    gap: var(--spacing-sm);
  }

  .checkbox-field label {
    margin: 0;
  }

  .checkbox-field .hint {
    margin-left: auto;
  }

  label,
  .field-label {
    font-weight: 500;
    /* §4 — labels recede behind the input value (which is --text-primary),
       so the eye finds the answer before the question. */
    color: var(--text-secondary);
    font-size: var(--font-size-sm);
  }

  input[type='text'],
  input[type='password'],
  select {
    width: 100%;
    padding: var(--spacing-sm) var(--spacing-md);
    background: var(--bg-elevated-2);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-md);
    color: var(--text-primary);
    font-size: var(--font-size-base);
  }

  input[type='text']:focus,
  input[type='password']:focus,
  select:focus {
    outline: none;
    border-color: var(--accent-primary);
    box-shadow: 0 0 0 3px var(--accent-tint-bg);
  }

  input[type='checkbox'] {
    width: 18px;
    height: 18px;
    accent-color: var(--accent-primary);
  }

  select {
    cursor: pointer;
  }

  .hint a {
    color: var(--accent-secondary);
    text-decoration: none;
  }

  .hint a:hover {
    text-decoration: underline;
  }

  .hint {
    margin: 0;
    font-size: var(--font-size-xs);
    color: var(--text-muted);
  }

  .loading {
    color: var(--text-secondary);
    font-style: italic;
  }

  /* Chat bubble toggle */
  .bubble-toggle {
    display: inline-flex;
    align-items: center;
    gap: var(--spacing-sm);
    margin-top: var(--spacing-sm);
    padding: var(--spacing-sm) var(--spacing-md);
    background: var(--bg-elevated-2);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-md);
    cursor: pointer;
    font-size: var(--font-size-sm);
    color: var(--text-primary);
    user-select: none;
  }

  .bubble-toggle input {
    margin: 0;
    cursor: pointer;
    accent-color: var(--accent-primary);
  }

  /* Font picker styles (testing-only) */
  .font-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(180px, 1fr));
    gap: var(--spacing-sm);
    margin-top: var(--spacing-sm);
  }

  .font-card {
    display: flex;
    flex-direction: column;
    gap: 4px;
    padding: var(--spacing-sm) var(--spacing-md);
    background: var(--bg-elevated-2);
    border: 2px solid var(--border-subtle);
    border-radius: var(--radius-md);
    cursor: pointer;
    transition: all var(--transition-fast);
    text-align: left;
  }

  .font-card:hover {
    border-color: var(--border-default);
    background: var(--bg-hover);
  }

  .font-card.selected {
    border-color: var(--accent-primary);
    box-shadow: 0 0 0 3px var(--accent-tint-bg);
  }

  .font-sample {
    font-size: 22px;
    font-weight: 400;
    color: var(--text-primary);
    line-height: 1.1;
    letter-spacing: -0.01em;
  }

  .font-name {
    font-size: var(--font-size-sm);
    font-weight: 500;
    color: var(--text-primary);
  }

  .font-desc {
    font-size: var(--font-size-2xs);
    color: var(--text-muted);
  }

  .logo-sample {
    font-size: var(--font-size-xl);
    color: var(--logo-color, var(--accent-primary));
    line-height: 1.1;
    letter-spacing: -0.02em;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .logo-sample-bold {
    font-weight: 700;
  }

  .logo-sample-light {
    font-weight: 300;
  }

  /* Logo tuning steppers */
  .logo-tune-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--spacing-sm);
  }

  .logo-reset-all {
    padding: 4px 10px;
    background: transparent;
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-sm);
    color: var(--text-secondary);
    font-size: var(--font-size-xs);
    cursor: pointer;
    transition: all var(--transition-fast);
  }

  .logo-reset-all:hover {
    border-color: var(--border-default);
    color: var(--text-primary);
    background: var(--bg-hover);
  }

  .logo-stepper-list {
    display: flex;
    flex-direction: column;
    gap: 6px;
    margin-top: var(--spacing-sm);
  }

  .logo-stepper-row {
    display: grid;
    grid-template-columns: minmax(140px, 1fr) auto auto;
    align-items: center;
    gap: var(--spacing-md);
    padding: 8px 12px;
    background: var(--bg-elevated-2);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-md);
  }

  .logo-stepper-label {
    font-size: var(--font-size-sm);
    color: var(--text-primary);
  }

  .logo-stepper-controls {
    display: inline-flex;
    align-items: center;
    gap: 4px;
  }

  .stepper-btn {
    width: 26px;
    height: 26px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    padding: 0;
    background: var(--bg-elevated);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-sm);
    color: var(--text-primary);
    font-size: var(--font-size-base);
    line-height: 1;
    cursor: pointer;
    transition: all var(--transition-fast);
  }

  .stepper-btn:hover:not(:disabled) {
    border-color: var(--accent-primary);
    color: var(--accent-primary);
  }

  .stepper-btn:disabled {
    opacity: 0.4;
    cursor: not-allowed;
  }

  .stepper-value {
    min-width: 48px;
    text-align: center;
    font-size: var(--font-size-sm);
    font-variant-numeric: tabular-nums;
    color: var(--text-primary);
  }

  .logo-reset-btn {
    padding: 4px 10px;
    background: transparent;
    border: 1px solid transparent;
    border-radius: var(--radius-sm);
    color: var(--text-muted);
    font-size: var(--font-size-xs);
    cursor: pointer;
    transition: all var(--transition-fast);
  }

  .logo-reset-btn:hover:not(:disabled) {
    border-color: var(--border-subtle);
    color: var(--text-secondary);
    background: var(--bg-hover);
  }

  .logo-reset-btn:disabled {
    opacity: 0.35;
    cursor: not-allowed;
  }

  /* Three-way segmented control for logo color */
  .logo-color-controls,
  .spacing-control {
    display: inline-flex;
    background: var(--bg-elevated);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-sm);
    overflow: hidden;
  }

  .color-seg,
  .spacing-seg {
    padding: 4px 12px;
    background: transparent;
    border: none;
    border-right: 1px solid var(--border-subtle);
    color: var(--text-secondary);
    font-size: var(--font-size-xs);
    line-height: 1.4;
    cursor: pointer;
    transition: background var(--transition-fast), color var(--transition-fast);
  }

  .color-seg:last-child,
  .spacing-seg:last-child {
    border-right: none;
  }

  .color-seg:hover:not(.active),
  .spacing-seg:hover:not(.active) {
    background: var(--bg-hover);
    color: var(--text-primary);
  }

  .color-seg.active,
  .spacing-seg.active {
    background: var(--accent-primary);
    color: var(--bg-base);
    font-weight: 500;
  }

  /* Theme selector styles */
  .theme-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(140px, 1fr));
    gap: var(--spacing-sm);
    margin-top: var(--spacing-sm);
  }

  .theme-card {
    display: flex;
    flex-direction: column;
    gap: var(--spacing-xs);
    padding: var(--spacing-sm);
    background: var(--bg-elevated-2);
    border: 2px solid var(--border-subtle);
    border-radius: var(--radius-md);
    cursor: pointer;
    transition: all var(--transition-fast);
    text-align: left;
  }

  .theme-card:hover {
    border-color: var(--border-default);
    background: var(--bg-hover);
  }

  .theme-card.selected {
    border-color: var(--accent-primary);
    box-shadow: 0 0 0 3px var(--accent-tint-bg);
  }

  .theme-preview {
    position: relative;
    width: 100%;
    height: 48px;
    border-radius: var(--radius-sm);
    display: flex;
    align-items: center;
    justify-content: center;
    overflow: hidden;
  }

  .preview-accent {
    position: absolute;
    bottom: 0;
    left: 0;
    width: 100%;
    height: 4px;
  }

  .preview-text {
    font-size: var(--font-size-lg);
    font-weight: 600;
  }

  .theme-info {
    display: flex;
    flex-direction: column;
    gap: 2px;
  }

  .theme-name {
    font-size: var(--font-size-sm);
    font-weight: 500;
    color: var(--text-primary);
  }

  .theme-desc {
    font-size: var(--font-size-xs);
    color: var(--text-muted);
    line-height: 1.3;
  }

  input[type='number'] {
    width: 100%;
    padding: var(--spacing-sm) var(--spacing-md);
    background: var(--bg-elevated-2);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-md);
    color: var(--text-primary);
    font-size: var(--font-size-base);
  }

  input[type='number']:focus {
    outline: none;
    border-color: var(--accent-primary);
    box-shadow: 0 0 0 3px var(--accent-tint-bg);
  }

  input[type='number']::placeholder {
    color: var(--text-muted);
  }

  .auto-config-notice {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    padding: 0.75rem 1rem;
    background: var(--bg-elevated-2);
    border-radius: 6px;
    border: 1px solid var(--border-default);
    font-size: var(--font-size-sm);
    color: var(--text-secondary);
    margin-bottom: 1rem;
  }

  .status-dot.connected {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: var(--success);
    box-shadow: 0 0 6px var(--success);
    flex-shrink: 0;
  }

  .advanced-toggle {
    background: none;
    border: none;
    color: var(--accent-primary);
    font-size: var(--font-size-sm);
    cursor: pointer;
    padding: 0;
    margin-bottom: 1rem;
  }

  .advanced-toggle:hover {
    text-decoration: underline;
  }

  /* Saved Connections */
  .saved-connections {
    margin-bottom: var(--spacing-sm);
  }

  .section-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: var(--spacing-sm);
  }

  .section-divider {
    height: 1px;
    background: var(--glass-border);
    margin: var(--spacing-lg) 0;
  }

  .connections-list {
    display: flex;
    flex-direction: column;
    gap: var(--spacing-xs);
    margin-bottom: var(--spacing-sm);
  }

  .connection-row {
    display: flex;
    align-items: center;
    gap: var(--spacing-sm);
    padding: var(--spacing-sm) var(--spacing-md);
    border-radius: var(--radius-md);
    background: var(--bg-elevated-2);
    border: 1px solid transparent;
    transition: all var(--transition-fast);
  }

  .connection-row.active {
    border-color: var(--accent-primary);
    background: rgba(var(--accent-primary-rgb), 0.05);
  }

  .connection-row:hover {
    background: var(--bg-hover);
  }

  .conn-status-dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: var(--text-muted);
    flex-shrink: 0;
  }

  .conn-status-dot.connected {
    background: var(--success);
    box-shadow: 0 0 6px rgba(var(--success-rgb), 0.4);
  }

  .conn-info {
    flex: 1;
    min-width: 0;
    display: flex;
    flex-direction: column;
    gap: 2px;
  }

  .conn-name {
    font-size: var(--font-size-sm);
    font-weight: 500;
    color: var(--text-primary);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .conn-url {
    font-size: var(--font-size-xs);
    color: var(--text-muted);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .conn-name-input {
    flex: 1;
    min-width: 0;
    padding: var(--spacing-xs) var(--spacing-sm);
    border-radius: var(--radius-sm);
    border: 1px solid var(--glass-border);
    background: var(--bg-base);
    color: var(--text-primary);
    font-size: var(--font-size-sm);
  }

  .conn-actions {
    display: flex;
    align-items: center;
    gap: var(--spacing-xs);
    flex-shrink: 0;
  }

  .conn-action-btn {
    display: flex;
    align-items: center;
    justify-content: center;
    width: 28px;
    height: 28px;
    border-radius: var(--radius-sm);
    color: var(--text-muted);
    transition: all var(--transition-fast);
  }

  .conn-action-btn:hover {
    background: var(--bg-hover);
    color: var(--text-primary);
  }

  .conn-action-btn.danger:hover {
    color: var(--error);
  }

  .save-input-row {
    display: flex;
    align-items: center;
    gap: var(--spacing-sm);
    margin-top: var(--spacing-xs);
  }

  .save-name-input {
    flex: 1;
    padding: var(--spacing-xs) var(--spacing-sm);
    border-radius: var(--radius-sm);
    border: 1px solid var(--glass-border);
    background: var(--bg-base);
    color: var(--text-primary);
    font-size: var(--font-size-sm);
  }

  .conn-active-label {
    font-size: var(--font-size-xs);
    font-weight: 700;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: var(--text-primary);
    white-space: nowrap;
  }
</style>
