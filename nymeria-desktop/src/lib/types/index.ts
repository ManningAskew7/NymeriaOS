// Message types
export type MessageRole = 'user' | 'assistant' | 'system';
export type MessageStatus = 'pending' | 'streaming' | 'complete' | 'error';
export type AssistantActivityPhase =
  | 'processing'
  | 'thinking'
  | 'typing'
  | 'formulating'
  | 'compacting'
  | 'processing_results'
  | 'waiting'
  | 'reconnecting';

// File type discriminator for attachments
export type FileType = 'image' | 'document';

// Generic file attachment for multimodal messages (images and documents)
export interface FileAttachment {
  id: string;              // Unique ID for the attachment
  type: FileType;          // 'image' or 'document'
  dataUrl: string;         // Base64 data URL (data:mime/type;base64,...)
  mimeType: string;        // MIME type (image/jpeg, application/pdf, etc.)
  name: string;            // Original filename
  size: number;            // File size in bytes
}

export interface WorkspaceArtifact {
  path: string;
  name: string;
  mimeType: string;
  sizeBytes: number;
}

// Per-model attachment caps surfaced by GET /threads/{id}/attachment_limits.
// Backend returns null for limits the underlying provider doesn't publish
// (e.g. OpenAI doesn't document a per-PDF page cap). Frontend treats null as
// "no cap" and only the local MAX_SIZE ceiling still applies.
export interface AttachmentLimits {
  max_images_per_request: number | null;
  max_image_bytes: number | null;
  max_pdf_pages: number | null;
  max_total_bytes: number | null;
}

export interface AttachmentLimitsResponse {
  effective_provider: string;
  effective_model: string;
  limits: AttachmentLimits;
}


// Tool call types (defined early so MessageStep can reference ToolCallStatus)
export type ToolCallStatus = 'pending' | 'running' | 'success' | 'error' | 'cancelled';

// A require_approval hook hold on a tool call (backlog #77). Present on the
// tool-call step while the backend waits for the user's decision; cleared by
// the hook_approval_resolved event. Transient (not persisted with history).
export interface ToolApprovalRequest {
  recordId: string;
  prompt: string;
  expiresAt: string;
}

// Step in a message - either thinking content or a tool call
// Steps are ordered by arrival time to preserve interleaving
export interface MessageStep {
  type: 'thinking' | 'tool_call' | 'response' | 'provider_status' | 'hook_activity' | 'notice';
  // For thinking, response and notice:
  content?: string;
  // For thinking: a progress update (a note the model wrote for the user,
  // summarized by the API) rather than reasoning. Rendered inline as visible
  // text marked as a summary, never inside the collapsed thinking block.
  // Absent on reasoning. Utils: utils/reasoningEffort.ts (thinking display).
  update?: boolean;
  // For hook_activity (ephemeral lifecycle-hook line, Claude Code style):
  hookName?: string;
  hookEvent?: string;       // prompt_submit | pre_tool_use | post_tool_use | done
  hookStatus?: string;      // ok | error | timeout | saturated | illegal
  hookDetail?: string;      // e.g. "deny: no bash", "inject 42 chars"
  hookToolName?: string;    // tool the pre/post hook fired around, if any
  // For provider_status:
  providerStatus?: 'retry' | 'fallback';
  provider?: string;
  model?: string;
  fromProvider?: string;
  fromModel?: string;
  toProvider?: string;
  toModel?: string;
  attempt?: number;
  maxRetries?: number;
  delaySeconds?: number;
  holdSeconds?: number;
  permanent?: boolean;   // Fallback hold pinned until manually reverted
  expiresAt?: string | null;
  reason?: string;
  httpStatus?: number | null;
  rewound?: boolean;
  streamChunks?: number;
  // For tool_call:
  id?: string;
  name?: string;
  arguments?: Record<string, unknown>;
  result?: string;
  artifacts?: WorkspaceArtifact[];
  status?: ToolCallStatus;
  startTime?: Date;
  endTime?: Date;
  // Server-authoritative execution time (tool_result.duration_ms); preferred
  // over endTime-startTime, which includes network/queue latency.
  durationMs?: number;
  // Backend budget for THIS call (tool_call.timeout_seconds: its own wait,
  // else the seconds before the backend kills it); lets the
  // card render elapsed/max while running.
  timeoutSeconds?: number;
  pendingApproval?: ToolApprovalRequest | null;
}

export interface ToolReloadInfo {
  tools: string[];
  ttl: string;
  ttlSeconds?: number | null;
  source?: string;
  skillName?: string | null;
  reason?: string | null;
  resumePrompt?: string;
}

// Turn-safety halt card (backlog #27). Present on the inline message that
// renders when a turn stops at its iteration limit or a repeated tool loop.
// `resumable` mirrors the backend's iteration_limit event field: true only
// for graceful main-agent cap halts, where /continue can re-drive the turn.
export interface TurnPausedInfo {
  reason: 'max_iterations' | 'repeated_tool_result' | string;
  scope: 'main_agent' | 'sub_agent' | string;
  content: string;
  maxIterations: number;
  toolCallCount?: number;
  repeatedToolName?: string;
  repeatedCount?: number;
  agentName?: string;
  resumable: boolean;
  resumed?: boolean; // Set client-side when the turn_resumed event arrives
}

// LLM fallback consent prompt (llm-fallback-consent Phase 2). Present on the
// inline card message pushed when a turn parks on a `fallback_prompt` bus
// event: the primary model failed (transport) or refused (refusal) and the
// backend is asking whether to swap to the fallback model. An unanswered
// prompt auto-swaps at `expiresAt`. `resolved` is stamped client-side from
// the fallback_prompt_resolved event (or optimistically on a 200 resolve).
export interface FallbackPromptInfo {
  recordId: string;
  kind: 'transport' | 'refusal' | string;
  fromProvider: string;
  fromModel: string;
  toProvider: string;
  toModel: string;
  reason: string;
  httpStatus?: number | null;
  timeoutSeconds?: number | null;
  holdOptions: number[];
  allowPermanent: boolean;
  defaultHoldSeconds?: number | null;
  createdAt: string;
  expiresAt: string;
  resolved?: {
    outcome: 'approved' | 'declined' | 'timeout' | 'aborted' | 'stale' | string;
    holdSeconds?: number | null;
    holdPermanent?: boolean;
  } | null;
}

export interface DispatchInfo {
  threadId: string;
  title: string;
  originalThreadId?: string;
  matchedRef?: string;
}

// One declared argument of a schema'd command (backlog #129); mirrors the
// backend CommandParamModel. choices is the enforced set; choices_ref names
// a dynamic set for autocomplete/forms; label is the advertised display form.
export interface SlashCommandParam {
  name: string;
  kind: 'positional' | 'option' | 'flag' | 'rest' | 'scope';
  type: 'str' | 'int' | 'bool';
  required: boolean;
  choices: string[];
  choices_ref?: string | null;
  default?: string | number | boolean | null;
  repeatable: boolean;
  aliases: string[];
  description: string;
  no_echo: boolean;
  label?: string | null;
  // rest only: the tail is taken byte for byte (a credential), so a client
  // building the command line must not quote or re-tokenize the value.
  verbatim?: boolean;
}

// What sending the BARE command does for this caller. 'picker', 'menu' and
// 'confirm' reach only a caller that passed supports_forms, which the GUIs
// never do, so they see view, args or acts; the union is the full contract.
export type SlashCommandOnEnter = 'view' | 'picker' | 'menu' | 'args' | 'acts' | 'confirm';

// An alias promoted to its own menu row (`new` on `thread create`): it
// shares the entry's gates, on_enter and params, not its spelling or text.
export interface SlashCommandListedAlias {
  name: string; // without the slash
  usage: string;
  description: string;
}

export interface SlashCommandInfo {
  name: string;
  description: string;
  usage: string;
  category: string;
  subcommands: string[];
  id: string;
  path: string[];
  // Every accepted alias spelling, displayed form with the slash ("/new").
  aliases: string[];
  // The rest are absent on a backend older than each field.
  user_aliases?: string[];
  listed_aliases?: SlashCommandListedAlias[];
  tier?: 'essential' | 'standard' | 'power';
  on_enter?: SlashCommandOnEnter;
  agent_access?: 'open' | 'full' | 'never';
  agent_reason?: string | null;
  scope: 'global' | 'surface_local';
  surfaces: string[];
  // Legacy twin of agent_access === 'open'.
  agent_allowed: boolean;
  requires_thread: boolean;
  requires_admin: boolean;
  mutates_state: boolean;
  danger_level: 'safe' | 'normal' | 'dangerous';
  execution_kind: 'command' | 'chat_stream' | 'surface_local';
  note?: string | null;
  blocked_surfaces?: string[];
  blocked_reason?: string | null;
  examples?: string[];
  // null/absent = no declared schema; [] = schema'd with zero arguments.
  params?: SlashCommandParam[] | null;
}

// Typed outcome level of a command result (#132 server-side, #135 client-side).
export type CommandResultLevel = 'info' | 'success' | 'warning' | 'error';

export interface CommandExecuteResponse {
  success: boolean;
  markdown: string;
  command: string;
  level: CommandResultLevel;
  data?: Record<string, unknown> | null;
}

export interface Message {
  id: string;
  role: MessageRole;
  kind?: 'compaction_notice' | 'command_result' | 'turn_rewound' | 'fallback_notice' | 'tool_expiry_notice' | 'queued_batch';
  // Sub-taxonomy of a `fallback_notice`: 'transport'/'refusal' are model
  // swaps, 'destination' is a per-thread endpoint the server refused to
  // send its credential to. Same channel, different event, so the
  // renderer must not label them all as a model switch.
  noteKind?: 'transport' | 'refusal' | 'destination';
  content: string;
  steps?: MessageStep[];          // Ordered list of thinking/tool_call steps
  intermediateContent?: string;   // Legacy: concatenated thinking (computed from steps)
  timestamp: Date;
  status: MessageStatus;
  activityPhase?: AssistantActivityPhase; // Streaming UI hint for silent model/tool transitions
  activityUpdatedAt?: Date;
  reasoningCall?: boolean; // The model call in flight reasons (`llm_call_started`)
  toolCalls?: ToolCall[];         // Legacy: all tool calls (computed from steps)
  attachments?: FileAttachment[]; // File attachments for multimodal messages
  queuedBatch?: QueuedBatch;
  graphMessageId?: string;        // Backend LangGraph message id (user messages from history); rewind target for POST /threads/{id}/rewind
  hidden?: boolean;               // Invisible anchor stub (hidden autonomous wakeup, backlog #90): kept for anchor trimming, never rendered
  contextSummary?: string;        // Context summary from /compact (collapsible in UI)
  messagesRemoved?: number;       // Number of messages summarized by compaction
  autoResumed?: boolean;          // True when assistant output resumed after compaction
  autonomousSource?: string;      // Source of autonomous prompt: 'scheduler' | 'watchdog' | 'trigger'
  toolReloadInfo?: ToolReloadInfo; // Present on messages that follow a tool hot-reload
  turnPausedInfo?: TurnPausedInfo; // Present on the turn-safety halt card (iteration limit)
  fallbackPromptInfo?: FallbackPromptInfo; // Present on the LLM fallback consent card (parked model switch)
  dispatchInfo?: DispatchInfo;    // Present on responses routed to another thread
  commandInput?: string;          // Raw slash command typed by the user
  commandLevel?: CommandResultLevel; // Outcome level of a command_result; drives the card accent (backlog #135)
  errorText?: string;             // Turn-error text rendered as the in-bubble alert block (backlog #98)
}

export interface ToolCall {
  id: string;
  name: string;
  arguments: Record<string, unknown>;
  result?: string;
  artifacts?: WorkspaceArtifact[];
  status: ToolCallStatus;
  startTime?: Date;
  endTime?: Date;
  durationMs?: number;
  timeoutSeconds?: number;
  pendingApproval?: ToolApprovalRequest | null;
}

// Thread types
export type ThreadPlatform = 'desktop' | 'cli' | 'callable' | 'discord' | 'telegram' | 'slack' | 'whatsapp' | 'teams' | 'twitch' | 'trigger';
export type ChatAppProvider = 'discord' | 'telegram' | 'twitch' | 'slack' | 'whatsapp' | 'teams';

export interface Thread {
  id: string;
  title: string;
  createdAt: Date;
  updatedAt: Date;
  messageCount: number;
  preview?: string;
  platform?: ThreadPlatform;
  platformMeta?: {
    guildName?: string;
    channelName?: string;
    guildId?: string;
    channelId?: string;
  };
  hasCustomConfig?: boolean;
  callable?: boolean;
  pinned?: boolean;
  recovered?: boolean;
  recoverySources?: string[];
  // Ownerless platform thread (a Twitch chat, Discord channel, Telegram
  // group) that a chat bot drives; listed for admins only.
  shared?: boolean;
  unread?: boolean;
}

// Thread organization types
export type SortMode = 'recent' | 'oldest' | 'alphabetical' | 'tasks' | 'active';

export interface ThreadFolder {
  id: string;
  name: string;
  createdAt: Date;
  order: number;          // Manual ordering of folders in sidebar
  threadIds: string[];    // Threads in this folder (ordered)
  collapsed: boolean;     // UI collapse state
  pinned?: boolean;
}

export interface ThreadTeam {
  id: string;
  name: string;
  description: string | null;
  threadIds: string[];
  collapsed: boolean;
}

export interface ThreadTeamApi {
  id: string;
  name: string;
  description?: string | null;
  thread_ids: string[];
}

// One shared team memory entry (backlog #100 phase 3)
export interface TeamMemoryEntryApi {
  key: string;
  value: string;
  created_at: string;
  updated_at: string;
}

// Per-thread configuration types
export interface ThreadLLMConfig {
  provider?: LLMProvider | null;
  model?: string | null;
  temperature?: number | null;
  max_tokens?: number | null;
  extended_thinking?: boolean | null;
  reasoning_effort?: string | null;
  // How Claude thinking is requested and shown; null or '' inherits the
  // global llm_thinking_display.
  thinking_display?: 'summarized' | 'updates' | '' | null;
  use_model_defaults?: boolean | null;
  provider_route?: ProviderRoute | null;
  openai_api_mode?: 'chat_completions' | 'responses' | null;
  base_url?: string | null;
  context_length?: number | null;
  ollama_num_ctx?: number | null;
  api_key?: string | null;
  compact_threshold_mode?: 'percentage' | 'tokens' | null;
  compact_threshold?: number | null;
  compact_threshold_tokens?: number | null;
  // Idle compaction (null inherits the global idle_compact_* value).
  idle_compact_enabled?: boolean | null;
  idle_compact_after_seconds?: number | null;
  idle_compact_min_mode?: 'tokens' | 'percentage' | null;
  idle_compact_min_tokens?: number | null;
  idle_compact_min_pct?: number | null;
  idle_compact_cache_aware?: boolean | null;
  // Consent-policy overrides for model switches (null inherits the global
  // llm_fallback_switch_mode / llm_refusal_swap_mode).
  fallback_switch_mode?: 'auto' | 'ask' | null;
  refusal_swap_mode?: 'off' | 'ask' | 'auto' | null;
}

export interface DreamingConfig {
  enabled: boolean;
  minIntervalHours: number;
  minIdleMinutes: number;
  minTurnsSinceLast: number;
  model?: string | null;
  /** Per-thread override of the dream system prompt. Blank uses the global default. */
  systemPrompt?: string | null;
  /** Per-thread override of the dream kickoff message. Blank uses the global default. */
  kickoffPrompt?: string | null;
  lastDreamAt?: string | null;
  lastDreamThreadId?: string | null;
}

export interface DreamingConfigUpdateRequest {
  enabled?: boolean | null;
  min_interval_hours?: number | null;
  min_idle_minutes?: number | null;
  min_turns_since_last?: number | null;
  model?: string | null;
  system_prompt?: string | null;
  kickoff_prompt?: string | null;
}

/**
 * A TTL'd tool binding (e.g. a Skill Kit's required_tools). These are active
 * on the thread exactly like `enabledTools` until they expire, but live in a
 * separate map so they can be evicted automatically. They must be counted as
 * active tools wherever the effective tool set is shown.
 */
export interface TemporaryToolEntry {
  enabledAt: string | null;
  expiresAt: string | null;
}

export interface ThreadConfig {
  threadId: string;
  instructions?: string | null;
  disabledTools: string[];
  enabledTools: string[];
  /** name -> {enabledAt, expiresAt}. TTL'd bindings (Skill Kit tools, etc.). */
  temporaryTools: Record<string, TemporaryToolEntry>;
  llmConfig?: ThreadLLMConfig | null;
  activeLlmFallback?: ActiveLLMFallback | null;
  memoryCharLimit?: number | null;
  imageWindowSize?: number | null;
  /** Per-thread override for sequential (ordered) tool execution. `null` inherits the global setting. */
  sequentialToolExecution?: boolean | null;
  systemPrompt?: string | null;
  callable: boolean;
  callableName?: string | null;
  callableDescription?: string | null;
  callableMaxIterations?: number | null;
  callableTeamId?: string | null;
  callableTeamName?: string | null;
  enabledSkills: string[];
  disabledSkills: string[];
  injectTodosInPrompt: boolean;
  showAutonomousPrompts: boolean;
  showPromptMetadata?: boolean;
  telegramAutonomousDelivery: 'full' | 'notify_only' | 'off';
  inAppNotificationLevel: 'notify_only' | 'all_autonomous' | 'off';
  /**
   * Per-thread override for which notification profile the `notify` tool
   * routes through on this thread. `null` falls back to the user-level
   * default profile preference.
  */
  notificationProfile?: string | null;
  dreaming?: DreamingConfig | null;
  shadowParentId?: string | null;
  /**
   * Per-thread master switch for lifecycle hooks. `null` inherits the global
   * `Settings.hooks_enabled`; `true`/`false` override it for this thread only.
   */
  hooksEnabled?: boolean | null;
  /**
   * Per-thread per-hook overrides: hook id -> enabled. A hook absent from the
   * map falls back to its own `enabled` default.
   */
  hookOverrides?: Record<string, boolean>;
  createdAt?: string | null;
  updatedAt?: string | null;
  hasCustomizations: boolean;
}

export interface ActiveLLMFallback {
  provider: string;
  model: string;
  sourceProvider: string;
  sourceModel: string;
  holdSeconds: number;
  activatedAt: string;
  /** Null for a PERMANENT hold (kept until reverted), as the backend sends it. */
  expiresAt: string | null;
  providerRoute?: ProviderRoute | null;
  openaiApiMode?: 'chat_completions' | 'responses' | null;
  reason?: string | null;
  httpStatus?: number | null;
}

export interface ThreadConfigUpdateRequest {
  instructions?: string | null;
  disabled_tools?: string[] | null;
  enabled_tools?: string[] | null;
  enabled_skills?: string[] | null;
  disabled_skills?: string[] | null;
  llm_config?: Partial<ThreadLLMConfig> | null;
  system_prompt?: string | null;
  callable?: boolean;
  callable_name?: string | null;
  callable_description?: string | null;
  callable_max_iterations?: number | null;
  callable_team_id?: string | null;
  callable_team_name?: string | null;
  memory_char_limit?: number | null;
  image_window_size?: number | null;
  sequential_tool_execution?: boolean | null;
  hooks_enabled?: boolean | null;
  hook_overrides?: Record<string, boolean> | null;
  inject_todos_in_prompt?: boolean;
  show_autonomous_prompts?: boolean;
  show_prompt_metadata?: boolean;
  telegram_autonomous_delivery?: 'full' | 'notify_only' | 'off';
  in_app_notification_level?: 'notify_only' | 'all_autonomous' | 'off';
  notification_profile?: string | null;
  dreaming?: DreamingConfigUpdateRequest | null;
  clear_instructions?: boolean;
  clear_disabled_tools?: boolean;
  clear_enabled_tools?: boolean;
  clear_enabled_skills?: boolean;
  clear_disabled_skills?: boolean;
  clear_llm_config?: boolean;
  // Revert an active fallback hold (mirrors /fallback revert): clears
  // active_llm_fallback and latches the model-facing end note.
  clear_active_fallback?: boolean;
  clear_system_prompt?: boolean;
  clear_notification_profile?: boolean;
  clear_memory_char_limit?: boolean;
  clear_image_window_size?: boolean;
  clear_sequential_tool_execution?: boolean;
  clear_hooks_enabled?: boolean;
  clear_hook_overrides?: boolean;
  clear_dreaming?: boolean;
}

/** A thread's persistent notepad (the agent's thread memory) for direct editing. */
export interface ThreadNotepad {
  threadId: string;
  content: string;
  charCount: number;
  charLimit: number;
}

/** Base system prompt editor payload (global, admin-only). */
export interface SystemPromptInfo {
  /** Effective base system prompt currently in use (override or default). */
  content: string;
  /** Shipped soul.md default, used for the reset action and comparison. */
  defaultContent: string;
  /** True when a user override is active instead of the shipped default. */
  isOverride: boolean;
}

/** One global dream prompt (system or kickoff) for the editor. */
export interface DreamPromptInfo {
  /** Effective global default currently in use (override or shipped). */
  content: string;
  /** Shipped default, used for the reset action and comparison. */
  defaultContent: string;
  /** True when a data-dir override is active instead of the shipped default. */
  isOverride: boolean;
}

/** Both global dream prompts (admin-only): the system prompt and the kickoff message. */
export interface DreamPromptsInfo {
  system: DreamPromptInfo;
  kickoff: DreamPromptInfo;
}

/** A single structured global-memory record (profile.json entry). */
export interface UserMemory {
  key: string;
  value: string;
  createdAt?: string | null;
  accessedAt?: string | null;
  accessCount?: number;
}

export interface ThreadDreamRequest {
  model?: string | null;
  force?: boolean;
}

export interface ThreadDreamResponse {
  shadow_thread_id: string;
  parent_thread_id: string;
  started_at: string;
  model: string;
  enabled_optional_tools: string[];
  disabled_core_tools: string[];
}

export interface ThreadShareDocument {
  kind: 'nymeria.thread.share';
  version: number;
  exported_at?: string;
  source?: {
    thread_id?: string;
    title?: string;
  };
  title: string;
  config: Record<string, unknown>;
  omitted?: string[];
}

export interface ThreadShareImportResult {
  status: string;
  threadId: string;
  title: string;
  config: ThreadConfig;
  warnings: string[];
}

// =========================================================================
// Agent Skills (SKILL.md progressive-disclosure bundles)
// =========================================================================

export type SkillScope = 'bundled' | 'global' | 'user';
export type SkillMarketplaceSource = 'anthropic' | 'clawhub' | 'git';

export interface SkillMetadata {
  name: string;
  description: string;
  scope: SkillScope;
  allowed_tools: string[];
  required_tools: string[];
  tool_ttl: string;
  is_skill_kit: boolean;
  default_active: boolean;
  has_scripts: boolean;
  has_references: boolean;
  has_assets: boolean;
}

export interface SkillDetail extends SkillMetadata {
  body: string;
  path: string;
  license?: string | null;
  scripts: string[];
  references: string[];
}

export interface MarketplaceSkillEntry {
  name: string;
  description: string;
  source: SkillMarketplaceSource;
  repo_url?: string | null;
}

export interface SkillInstallRequest {
  name: string;
  source: SkillMarketplaceSource;
  scope: 'user' | 'global';
}

export interface ThreadActiveSkillsResponse {
  thread_id: string;
  default_enabled: string[];
  enabled_global: string[];
  thread_enabled: string[];
  thread_disabled: string[];
  skills: SkillMetadata[];
}

export interface ThreadCallableToolInfo {
  thread_id: string;
  name: string;
  description?: string | null;
  team_id?: string | null;
  team_name?: string | null;
}

export interface ThreadCallableToolsResponse {
  thread_id: string;
  callable_thread_count: number;
  callable_threads: ThreadCallableToolInfo[];
}

export interface AgentTemplate {
  name: string;
  description: string;
  systemPrompt: string;
  tools: string[];
  allowedTools: string[];
  requiredEnvVars: string[];
  llmProvider?: string | null;
  llmModel?: string | null;
  llmTemperature?: number | null;
  llmMaxTokens?: number | null;
}

export interface AgentThreadCreateRequest {
  callable_name: string;
  callable_description?: string;
  system_prompt?: string;
  llm_provider?: string;
  llm_model?: string;
  llm_temperature?: number;
  llm_max_tokens?: number;
}

export interface OptionalTool {
  name: string;
  description: string;
}

// A standard (core seed) tool's standing on this account (backlog #164):
// in the defaults, new since the account was set up, declined (removed or
// dismissed), or absent (offered at setup, not in the defaults). The backend
// stamps it on standard tools only; every other tool carries none.
export type CoreToolStatus = 'default' | 'new' | 'declined' | 'absent';

export interface DefaultToolInfo {
  name: string;
  description: string;
  category: string;
  security_level: string;
  is_optional: boolean;
  is_default: boolean;
  // Optional two-level integration grouping (integration tools only; null/absent
  // for every other category). Emitted by the backend taxonomy and consumed by
  // the shared grouped tool list. Snake_case to mirror this raw-passthrough type.
  group?: string | null;
  group_label?: string | null;
  service?: string | null;
  service_label?: string | null;
  // Credential axis. auth_status is one of "connected" / "pending" /
  // "needs_setup" / "optional", or null when the tool needs no credential.
  // auth_provider is the provider slug (e.g. "todoist"). Snake_case to mirror
  // this raw-passthrough type.
  auth_status?: string | null;
  auth_provider?: string | null;
  // #164: standard tools only (absent on every other tool).
  core_status?: CoreToolStatus | null;
}

export interface DefaultToolsResponse {
  mode: 'legacy' | 'custom';
  default_tools: string[];
  available_tools: DefaultToolInfo[];
  callable_thread_count: number;
  // #164: standard tools new to this account (not in its defaults, never
  // declined), in seed order. Optional so an older backend reads as none.
  new_core_tools?: string[];
}

// Normalized row passed to the shared ToolGroupedList. Each panel maps its own
// tool shape into this; `data` carries the original item back to the panel's
// row snippet so panel-specific controls (toggles, badges, edit buttons) stay
// in the panel while the component owns grouping/collapse/ordering.
export interface GroupedToolItem<T = unknown> {
  key: string;
  label: string;
  category: string;
  group?: string | null;
  groupLabel?: string | null;
  service?: string | null;
  serviceLabel?: string | null;
  // MCP server dimension (used only in ToolGroupedList's 'server' mode).
  serverId?: string;
  serverName?: string;
  serverEnabled?: boolean;
  data: T;
}

export interface ThreadHistory {
  threadId: string;
  messages: Message[];
}

export interface ThreadTurnStatus {
  turnId: string;
  state: 'live' | 'done' | 'error' | 'aborted';
  lastSeq: number;
  truncated: boolean;
  // Graph message id of the turn's initiating user message (null for
  // message-less turns, e.g. /continue). Matches Message.graphMessageId in
  // hydrated history; live-attach viewers trim everything after it before
  // replaying the turn (backlog #87).
  userMessageId?: string | null;
  // Who is running the turn: 'user' (interactive) or 'autonomous'
  // (TODOs, triggers, dreams, callables, spawns, watchdog). Backlog #90.
  holderKind?: 'user' | 'autonomous';
  // Short human label for the initiator (trigger name, TODO task, ...).
  sourceLabel?: string | null;
  // True when the anchor is an internal autonomous wakeup: hydration with
  // include_hidden_anchors renders it as an invisible stub when the
  // show-autonomous-prompts toggle is off, so trimming still works.
  userMessageInternal?: boolean;
}

export interface ThreadStatus {
  threadId: string;
  revision: string | null;
  processing: boolean;
  // Attachable interactive-turn buffer (GET /threads/{id}/turn/stream), if any.
  turn?: ThreadTurnStatus | null;
}

// Live-attach request (backlog #87): navigation/syncPoll ask the chat panel
// to watch a holder turn this client did not start. `seq` makes each request
// consumable exactly once (the panel keeps a high-water mark).
export interface ViewerAttachRequest {
  seq: number;
  threadId: string;
  turnId: string;
  userMessageId: string | null;
  // Holder metadata (backlog #90): lets the panel distinguish watching an
  // autonomous turn from another client's interactive turn.
  holderKind?: 'user' | 'autonomous';
  sourceLabel?: string | null;
}

// TODO types (from backend)
export type TodoStatus = 'pending' | 'in_progress' | 'done';
// Recurrence is a canonical duration string ("5m", "2h", "1d", "1w") on the
// wire. Legacy preset names ("hourly", "daily", "weekly", "monthly", "5min"
// ... "30min") may still arrive from older data and are accepted by the
// backend.
export type TodoRecurrence = string;
export type TodoCreatedBy = 'agent' | 'user';

export interface TodoItem {
  id: string;
  task: string;
  status: TodoStatus;
  createdAt: Date;
  updatedAt: Date;
  notes?: string;
  // Scheduling fields
  scheduledFor?: Date;
  threadId?: string;
  lastExecution?: Date;
  // User management & recurrence fields
  createdBy: TodoCreatedBy;
  recurrence?: TodoRecurrence;
}

export interface TodoCreateRequest {
  task: string;
  notes?: string;
  scheduledFor?: string; // Relative ("2h") or absolute
  recurrence?: TodoRecurrence;
  threadId?: string; // Thread ID for scheduled execution output
}

export interface TodoUpdateRequest {
  task?: string;
  status?: TodoStatus;
  notes?: string;
  scheduledFor?: string; // Relative ("2h") or absolute
  recurrence?: TodoRecurrence;
  threadId?: string; // Thread ID for scheduled execution output
  clearSchedule?: boolean;
  clearRecurrence?: boolean;
}

export interface TodoListResponse {
  userId: string;
  items: TodoItem[];
  total: number;
}


// Activity Log types
export type ActivityType =
  | 'self_invoke'
  | 'watchdog_nudge'
  | 'task_completed'
  | 'task_failed'
  | 'task_skipped'
  | 'todo_added'
  | 'todo_updated'
  | 'todo_completed'
  | 'todo_deleted'
  | 'trigger_completed';

export interface ActivityEntry {
  id: string;
  timestamp: Date;
  type: ActivityType;
  message: string;
  threadId?: string;
  metadata?: Record<string, unknown>;
}

export interface ActivityLogResponse {
  entries: ActivityEntry[];
  total: number;
}

// Notification types
export interface Notification {
  id: string;
  summary: string;
  threadId?: string;
  taskId?: string;
  createdAt: Date;
  read: boolean;
  profile?: string | null;
  attempted: string[];
  deliveredTo: string[];
  errors: Record<string, string>;
}

export interface NotificationsResponse {
  notifications: Notification[];
  unreadCount: number;
}

// Notification destination/profile/preference types
export interface NotificationChannelTypeField {
  key: string;
  label: string;
  secret: boolean;
  required: boolean;
  help: string | null;
}

export interface NotificationChannelType {
  name: string;
  description: string;
  configFields: NotificationChannelTypeField[];
}

export interface NotificationDestination {
  id: string;
  name: string;
  type: string;
  config: Record<string, unknown>;
  secretFieldNames: string[];
  enabled: boolean;
  createdAt: string;
  updatedAt: string;
}

export interface NotificationDestinationCreate {
  name: string;
  type: string;
  config?: Record<string, unknown>;
  secretFields?: Record<string, string>;
  enabled?: boolean;
}

export interface NotificationDestinationUpdate {
  name?: string;
  config?: Record<string, unknown>;
  secretFields?: Record<string, string | null>;
  enabled?: boolean;
}

export interface NotificationDestinationTestResult {
  ok: boolean;
  detail: string;
}

export interface NotificationProfile {
  id: string;
  name: string;
  destinationNames: string[];
  createdAt: string;
  updatedAt: string;
}

export interface NotificationProfileCreate {
  name: string;
  destinationNames?: string[];
}

export interface NotificationProfileUpdate {
  name?: string;
  destinationNames?: string[];
}

export interface NotificationPreferences {
  defaultProfile: string;
}

// API types
export interface Tool {
  name: string;
  description: string;
  parameters?: Record<string, unknown>;
}

export interface ChatRequest {
  message: string;
  threadId?: string;
  attachments?: FileAttachment[]; // Optional file attachments for multimodal models
  forceUnsupportedAttachments?: boolean;
}

export interface ChatResponse {
  threadId: string;
  response: string;
  toolCalls?: ToolCall[];
}

export interface AttachmentValidationResult {
  compatible: boolean;
  effective_provider: string;
  effective_model: string;
  model_input_modalities: string[];
  required_modalities: string[];
  unsupported_modalities: string[];
  warnings: string[];
  can_force_send: boolean;
}

// SSE Event types
export type SSEEventType =
  | 'llm_call_started'
  | 'thinking'
  | 'tool_call_delta'
  | 'tool_call'
  | 'tool_result'
  | 'workspace_artifact'
  | 'provider_retry'
  | 'provider_fallback'
  | 'dispatched'
  | 'response'
  | 'error'
  | 'done'
  | 'queued'
  | 'prompt_queued'
  | 'prompt_injected'
  | 'prompt_absorbed'
  | 'turn_halted'
  | 'fanout_dropped'
  | 'compacting'
  | 'compact_result'
  | 'compacted'
  | 'context_attached'
  | 'iteration_limit'
  | 'turn_resumed'
  | 'turn_rewound'
  | 'tool_reload'
  | 'hook_activity'
  | 'turn_started'
  | 'turn_attach'
  | 'turn_replay_gap'
  | 'context_usage'
  | 'thinking_display_unsupported';

export interface QueuedInput {
  messageId?: string;
  promptId: string;
  position: number;
  source: string;
  sourceLabel: string;
  userId: string;
  enqueuedAt: number;
  text: string;
  modelContent: string;
}

export interface QueuedBatch {
  id: string;
  total: number;
  inputs: QueuedInput[];
}

export type PendingPromptStatus = 'sending' | 'queued' | 'withdrawing' | 'withdraw_error' | 'error';

export interface PendingPrompt {
  id: string;
  promptId?: string;
  content: string;
  attachments?: FileAttachment[];
  status: PendingPromptStatus;
  errorMessage?: string;
  position?: number;
  timestamp: Date;
}

/** A queued prompt handed back by a user-initiated stop (backlog #16). */
export interface RestoredPrompt {
  promptId?: string;
  text: string;
  sourceLabel: string;
  userId: string;
  enqueuedAt: number;
}

/** Structured response of POST /threads/{id}/stop (backlog #11). */
export interface StopThreadResult {
  status: 'stopping' | 'idle';
  holder: string | null;
  heldSeconds: number;
  restoredPrompts: RestoredPrompt[];
}

export interface SSEEvent {
  type: SSEEventType;
  data: unknown;
  timestamp: Date;
  threadId?: string;  // Backend sends thread_id with every event
}

export interface ThinkingEvent {
  type: 'thinking';
  // `update`: the delta belongs to a progress update, not reasoning (the
  // wire's `"update": true`); absent on reasoning. An empty `message` says
  // the model is thinking and has no text to show yet.
  data: { message: string; update?: boolean };
}

/**
 * "updates" was asked for but this model or route cannot serve it; the turn
 * continues in summarized mode. Interactive turns only, at most once per
 * thread and model. Rendered as a one-line notice, never as an error.
 */
export interface ThinkingDisplayUnsupportedEvent {
  type: 'thinking_display_unsupported';
  data: { model: string; content: string };
}

export interface ToolCallEvent {
  type: 'tool_call';
  data: {
    id: string;
    name: string;
    arguments: Record<string, unknown>;
    timeoutSeconds?: number;
  };
}

export interface ToolResultEvent {
  type: 'tool_result';
  data: {
    id?: string;
    name: string;
    result: string;
    status: 'success' | 'error';
    durationMs?: number;
  };
}

export interface WorkspaceArtifactEvent {
  type: 'workspace_artifact';
  data: {
    toolCallId?: string;
    toolName: string;
    artifact: WorkspaceArtifact;
  };
}

export interface DispatchedEvent {
  type: 'dispatched';
  data: DispatchInfo;
}

export interface ResponseEvent {
  type: 'response';
  data: {
    content: string;
    isComplete: boolean;
  };
}

export interface ErrorEvent {
  type: 'error';
  data: {
    message: string;
    code?: string;
    details?: Record<string, unknown>;
  };
}

export interface ContextStats {
  threadId: string;
  model: string;
  totalTokens: number;
  inputTokens: number;
  outputTokens: number;
  contextLimit: number;
  usagePercentage: number;
  /** Resolved auto-compaction threshold in tokens; null when auto-compaction is off. */
  compactTriggerTokens: number | null;
  compactionCount: number;
  lastCompaction: string | null;
  contextManagement: string;
  processing?: boolean;
}

export interface DoneEvent {
  type: 'done';
  data: {
    threadId: string;
    contextStats?: ContextStats;
    model?: string;
    title?: string;
    title_source?: string;
    dispatchedTo?: DispatchInfo;
  };
}

/**
 * The occupancy fields of a live `context_usage` stream event, emitted once
 * per model call inside a turn (same meaning as the `ContextStats` fields of
 * the same name). Merged into the chat store by `mergeContextUsage`.
 */
export interface ContextUsageUpdate {
  threadId: string;
  model: string;
  totalTokens: number;
  contextLimit: number;
  usagePercentage: number;
  compactTriggerTokens: number | null;
  contextManagement: string;
}

/** A dispatched turn's events carry `dispatchedTo`: they must not move the originating thread's bar. */
export interface ContextUsageEvent {
  type: 'context_usage';
  data: ContextUsageUpdate & { dispatchedTo?: DispatchInfo };
}

// Theme type
export type ThemeName = 'midnight' | 'light' | 'platinum';

// Identity of the currently connected Nymeria account, returned by GET /me.
// Drives per-user namespacing of localStorage keys.
export interface AccountIdentity {
  id: string;
  email: string;
  display_name: string;
  role: 'user' | 'admin';
}

// Account types — mirror of Pydantic models in Nymeria/nymeria/triggers/api.py.
// Returned by /admin/users and /me/tokens endpoints.
export type UserRole = 'user' | 'admin';

export interface AdminUser {
  id: string;
  email: string;
  display_name: string;
  role: UserRole;
  disabled: boolean;
  created_at: string;
  updated_at: string;
  token_count: number;
  last_token_use: string | null;
  thread_count?: number;
  todo_count?: number;
  platform_count?: number;
}

export interface TokenInfo {
  // First 8 hex chars of the token's sha256 — stable revoke handle.
  token_hash_prefix: string;
  label: string | null;
  created_at: string;
  last_used_at: string | null;
  revoked_at: string | null;
}

export interface IssuedTokenResponse {
  // Raw token shown ONCE — UI must surface in a copy-once dialog and drop.
  raw_token: string;
  metadata: TokenInfo;
}

export interface RotatedTokensResponse {
  raw_token: string;
  metadata: TokenInfo;
  revoked_count: number;
}

export interface PlatformIdentity {
  provider: ChatAppProvider;
  provider_user_id: string;
  created_at: string;
}

// Per-thread chat-app binding (e.g. desktop thread <-> Telegram chat).
// Returned by GET /threads/{id}/chatapp/bindings. ``user_telegram_bot_id``
// is null for bindings served by the shared Nymeria bot, and an integer
// row id for bindings served by the user's own (BYO) Telegram bot.
export interface ChatAppBinding {
  id: number;
  thread_id: string;
  provider: ChatAppProvider;
  platform_chat_id: string;
  created_at: string;
  user_telegram_bot_id?: number | null;
}

// User-owned Telegram bot registered via BotFather token paste. The token
// itself is never exposed by the API after registration — only the
// public-facing metadata. ``last_seen_at`` is set the first time the
// supervisor process successfully starts a polling loop for this bot;
// the BYO wizard polls until it's non-null before showing the bind step
// (otherwise users would type /bind into a bot that isn't online yet).
export interface MyTelegramBot {
  id: number;
  bot_username: string;
  enabled: boolean;
  created_at: string;
  last_seen_at: string | null;
}

// Response for the bind-code and platform-link-code endpoints. The wizard
// shows `code` to the user; if `bot_username` is configured server-side,
// `deep_link` is a one-tap Telegram URL that pre-fills the right command.
export interface ChatAppBindCodeResponse {
  code: string;
  expires_at: string;
  bot_username?: string | null;
  deep_link?: string | null;
}

// Config types
export interface AppConfig {
  apiUrl: string;
  apiKey: string;
  setupCompleted?: boolean;
  theme?: ThemeName;
  suppressAttachmentWarnings?: boolean;
  showAutonomousPrompts?: boolean;
  describeToolCalls?: boolean;
  developerMode?: boolean;
  identity?: AccountIdentity | null;
}

// Saved connection for quick-switching between backends. Each entry caches the
// identity resolved from /me so the AccountSwitcher can show real account info
// without forcing a roundtrip on every render.
export interface SavedConnection {
  id: string;
  name: string;
  apiUrl: string;
  apiKey: string;
  identity?: AccountIdentity | null;
  identityCheckedAt?: string;
  identityError?: string | null;
}

// Server settings types
export type LLMProvider = string;
export type OpenAIApiMode = 'chat_completions' | 'responses';
export type ProviderRoute = 'native' | 'openai_compat' | 'anthropic_messages';
export type LogLevel = 'DEBUG' | 'INFO' | 'WARNING' | 'ERROR';

export type ProviderTier = 'native' | 'gateway' | 'unverified';

export interface LLMProviderSpec {
  id: string;
  label: string;
  api_format: string;
  default_base_url: string | null;
  api_key_env_vars: string[];
  base_url_env_vars: string[];
  default_model: string | null;
  default_api_mode: OpenAIApiMode | string;
  supports_chat_completions: boolean;
  supports_responses: boolean;
  requires_api_key: boolean;
  requires_base_url: boolean;
  docs_url: string | null;
  notes: string;
  aliases: string[];
  // New fields (backend ships these as of the tier-labels refactor). Old
  // backends do not, so callers must default to 'unverified' and ''.
  tier?: ProviderTier;
  notes_for_user?: string;
  supported_routes?: ProviderRoute[];
  default_route?: ProviderRoute;
  openai_compat_base_url?: string | null;
  // True for gateways whose OpenAI-compatible path drops Claude's signed
  // thinking; the picker offers a one-click switch to the anthropic_messages
  // route when a Claude model is selected.
  anthropic_native_for_claude?: boolean;
  // Curated "get a key" affordance; empty for most providers. Old backends
  // omit both, so callers must default to ''.
  signup_url?: string;
  signup_guidance?: string;
}

// Available model from provider (from GET /models/available)
export interface AvailableModel {
  id: string;
  name: string;
  owned_by: string;
  created: number | null;
  context_length?: number | null;
  max_completion_tokens?: number | null;
  supported_parameters?: string[];
  input_modalities?: string[];
  tokenizer?: string | null;
  default_temperature?: number | null;
  default_top_p?: number | null;
  default_frequency_penalty?: number | null;
  pricing_prompt?: number | null;
  pricing_completion?: number | null;
  supported_reasoning_efforts?: string[];
  max_reasoning_effort?: string;
  // Whether the "updates" thinking display can be served for this model on
  // the listed provider's own route. Read per listing (utils/reasoningEffort.ts),
  // not merged into the models store; older backends omit it (hidden).
  supports_thinking_updates?: boolean;
}

// OpenRouter model metadata (from GET /models)
export interface ModelMetadata {
  id: string;
  name: string;
  context_length: number;
  max_completion_tokens: number | null;
  pricing_prompt: number | null;
  pricing_completion: number | null;
  supported_parameters: string[];
  input_modalities: string[];
  tokenizer: string | null;
  default_temperature: number | null;
  default_top_p: number | null;
  default_frequency_penalty: number | null;
  // Rank-ordered reasoning-effort ladder for this model and its highest
  // supported level; unsupported asks are clamped server-side.
  supported_reasoning_efforts?: string[];
  max_reasoning_effort?: string;
}

// Per-user RAG settings (GET/PUT /users/{id}/rag/settings). Distinct from the
// server-wide RAG engine config in ServerSettings: these are each account's own.
export interface RagUserSettings {
  enabled: boolean;
  max_chunks: number;
  include_conversations: boolean;
  include_memories: boolean;
  include_todos: boolean;
  include_tools: boolean;
  auto_flush: boolean;
  retrieval_mode: string;
  rerank_enabled: boolean;
}

export interface RagUserSettingsUpdate {
  enabled?: boolean;
  max_chunks?: number;
  include_conversations?: boolean;
  include_memories?: boolean;
  include_todos?: boolean;
  include_tools?: boolean;
  auto_flush?: boolean;
  retrieval_mode?: string;
  rerank_enabled?: boolean;
}

export interface ServerSettings {
  llm_provider: LLMProvider;
  llm_model: string;
  llm_background_model: string | null;
  llm_background_base_url: string | null;
  // Read-only effective ref the background model resolves to (bare model on
  // the main provider, else provider:model), used by the per-thread Background
  // quick-pick. Null when no background model is set.
  llm_background_model_resolved: string | null;
  llm_fallback_models: string[];
  llm_temperature: number;
  llm_max_tokens: number | null;
  llm_top_p: number | null;
  llm_top_k: number | null;
  llm_frequency_penalty: number | null;
  llm_presence_penalty: number | null;
  llm_reasoning_effort: string | null;
  llm_extended_thinking: boolean;
  // Older backends omit it (reads as "summarized").
  llm_thinking_display?: 'summarized' | 'updates';
  dynamic_tool_binding: boolean;
  sequential_tool_execution: boolean;
  llm_use_model_defaults: boolean;
  llm_base_url: string | null;
  llm_context_length: number | null;
  llm_ollama_num_ctx: number | null;
  llm_provider_route: ProviderRoute | null;
  openai_api_mode: OpenAIApiMode | null;
  llm_stream_max_retries: number;
  llm_stream_retry_initial_delay: number;
  llm_stream_retry_max_delay: number;
  llm_fallback_hold_seconds: number;
  // LLM fallback consent (llm-fallback-consent Phase 2)
  llm_fallback_switch_mode: 'auto' | 'ask';
  llm_fallback_prompt_timeout_seconds: number;
  llm_refusal_swap_mode: 'off' | 'ask' | 'auto';
  context_management: string;
  compact_threshold: number;
  compact_threshold_mode: 'percentage' | 'tokens';
  compact_threshold_tokens: number;
  compact_keep_messages: number;
  idle_compact_enabled: boolean;
  idle_compact_after_seconds: number;
  idle_compact_min_mode: 'tokens' | 'percentage';
  idle_compact_min_tokens: number;
  idle_compact_min_pct: number;
  idle_compact_cache_aware: boolean;
  sliding_window_cycles: number;
  tool_output_max_chars: number;
  tool_timeout: number;
  global_memory_char_limit: number;
  thread_memory_char_limit: number;
  team_memory_char_limit: number;
  memory_max_entries: number;
  memory_value_max_chars: number;
  user_timezone: string;
  log_level: LogLevel;
  watchdog_enabled: boolean;
  watchdog_interval_minutes: number;
  todo_staleness_minutes: number;
  activity_retention_hours: number;
  // Dreaming defaults (per-thread Dreaming settings inherit these when blank)
  dream_default_min_interval_hours: number;
  dream_default_min_idle_minutes: number;
  dream_default_min_turns_since_last: number;
  dream_default_model: string | null;
  // Voice settings
  tts_provider: string;
  tts_base_url: string | null;
  tts_model: string | null;
  tts_voice: string | null;
  tts_output_format: string;
  tts_speed: number;
  stt_provider: string;
  stt_base_url: string | null;
  stt_model: string | null;
  stt_language: string | null;
  voice_default_thread_id: string | null;
  // RAG / semantic memory
  embedding_provider: string;
  embedding_model: string;
  embedding_dimensions: number | null;
  embedding_base_url: string | null;
  embedding_input_type: string | null;
  rag_retrieval_mode: string;
  rag_embed_tool_results: boolean;
  rag_rerank_enabled: boolean;
  rag_rerank_provider: string;
  rag_rerank_model: string | null;
}

// --- RAG catalog (GET /settings/rag/catalog; mirrors setup/rag_catalog.py) ---

export interface RagEmbedderOption {
  id: string;
  tier: string;
  label: string;
  description: string;
  provider: string;
  model: string;
  dimensions: number;
  requires_key: boolean;
  key_vendor: string | null;
  base_url: string | null;
  input_type: string | null;
  pricing: string;
  key_label: string;
  eval_tag: string;
}

export interface RagRerankerOption {
  id: string;
  tier: string;
  label: string;
  description: string;
  provider: string;
  model: string | null;
  requires_key: boolean;
  key_vendor: string | null;
  pricing: string;
  key_label: string;
  eval_tag: string;
}

export interface RagCombo {
  label: string;
  embedder_id: string;
  reranker_id: string;
  description: string;
}

export interface RagCatalog {
  embedders: RagEmbedderOption[];
  rerankers: RagRerankerOption[];
  combos: RagCombo[];
  quickstart_embedder: string;
  quickstart_reranker: string;
}

// --- CLIProxy management (admin /cliproxy routes) ---------------------------

export interface CLIProxyProviderInfo {
  id: string;
  label: string;
  description: string;
  flow: 'browser' | 'device';
  nymeria_provider: string;
  url_shape: 'root' | 'v1';
  api_mode: string;
  key_env_var: string;
  default_model: string;
  tos_warning: string;
  auth_file_provider: string;
  /** Accepted listed-provider spellings (version-dependent); filter with
   * this, not by re-deriving from auth_file_provider. Absent on older
   * backends. */
  auth_file_providers?: string[];
  /** null when the proxy has not been probed (unconfigured/unreachable). */
  supported: boolean | null;
  logged_in: boolean | null;
  /** True when an enabled login EXISTS but the proxy reports it in error
   * backoff (`logged_in` keeps meaning "an active entry serves", so it is
   * false here). The backoff clears on its own; re-login does not help.
   * Absent on older backends. */
  unavailable?: boolean | null;
}

export interface CLIProxyStatus {
  configured: boolean;
  reachable: boolean;
  management_html_url: string | null;
  detail: string;
  providers: CLIProxyProviderInfo[];
}

export interface CLIProxyOAuthStart {
  provider: string;
  flow: 'browser' | 'device';
  url: string;
  state: string;
}

export interface CLIProxyAuthFile {
  name: string;
  provider?: string;
  status?: string;
  disabled?: boolean;
  unavailable?: boolean;
  account?: string;
  email?: string;
  [key: string]: unknown;
}

export interface CLIProxyApplyRouteRequest {
  provider: string;
  model?: string;
  scope?: 'global' | 'thread';
  thread_id?: string;
  gatekeeper_key?: string;
}

export interface CLIProxyApplyRouteResponse {
  scope: 'global' | 'thread';
  provider: string;
  model: string;
  base_url: string;
  api_mode: string;
  thread_id?: string | null;
  restart_required: boolean;
}

export interface ServerSettingsUpdate {
  llm_provider?: LLMProvider;
  llm_model?: string;
  llm_background_model?: string;
  llm_background_base_url?: string;
  llm_fallback_models?: string;
  llm_temperature?: number;
  llm_max_tokens?: number | null;
  llm_top_p?: number | null;
  llm_top_k?: number | null;
  llm_frequency_penalty?: number | null;
  llm_presence_penalty?: number | null;
  llm_reasoning_effort?: string | null;
  llm_extended_thinking?: boolean;
  llm_thinking_display?: 'summarized' | 'updates';
  dynamic_tool_binding?: boolean;
  sequential_tool_execution?: boolean;
  llm_use_model_defaults?: boolean;
  llm_base_url?: string | null;
  llm_context_length?: number | null;
  llm_ollama_num_ctx?: number | null;
  llm_provider_route?: ProviderRoute | null;
  openai_api_mode?: OpenAIApiMode | null;
  llm_fallback_hold_seconds?: number;
  llm_fallback_switch_mode?: 'auto' | 'ask';
  llm_fallback_prompt_timeout_seconds?: number;
  llm_refusal_swap_mode?: 'off' | 'ask' | 'auto';
  global_memory_char_limit?: number;
  thread_memory_char_limit?: number;
  team_memory_char_limit?: number;
  // Provider/capability credentials are write-only through PATCH /settings.
  anthropic_api_key?: string | null;
  anthropic_direct_api_key?: string | null;
  openai_api_key?: string | null;
  // Direct OpenAI key for image generation and speech; wins over openai_api_key.
  openai_direct_api_key?: string | null;
  openrouter_api_key?: string | null;
  // Generic key slot: the backend routes it to the selected provider's
  // declared env var (spec.api_key_env_vars[0]), enabling the long-tail
  // registry providers whose keys have no dedicated field here.
  llm_api_key?: string | null;
  embedding_api_key?: string | null;
  embedding_provider?: string;
  embedding_model?: string;
  embedding_dimensions?: number | null;
  embedding_base_url?: string | null;
  embedding_input_type?: string | null;
  rag_retrieval_mode?: string;
  rag_embed_tool_results?: boolean;
  rag_rerank_enabled?: boolean;
  rag_rerank_provider?: string;
  rag_rerank_model?: string | null;
  rag_rerank_api_key?: string | null;
  gemini_api_key?: string | null;
  // Direct Google key for Gemini media tools; wins over gemini_api_key.
  gemini_direct_api_key?: string | null;
  perplexity_api_key?: string | null;
  // Capability-backend keys (web search / fetch / image generation), the same
  // set the CLI wizard's backend_keys step collects.
  tavily_api_key?: string | null;
  exa_api_key?: string | null;
  firecrawl_api_key?: string | null;
  brave_api_key?: string | null;
  replicate_api_key?: string | null;
  fal_api_key?: string | null;
  bfl_api_key?: string | null;
  wolfram_alpha_app_id?: string | null;
  searxng_base_url?: string | null;
  nasa_api_key?: string | null;
  openweathermap_api_key?: string | null;
  npm_registry_url?: string | null;
  crypto_hmac_secret?: string | null;
  crypto_sign_private_key?: string | null;
  crypto_sign_private_key_passphrase?: string | null;
  jwt_secret?: string | null;
  jwt_private_key?: string | null;
  jwt_public_key?: string | null;
  jwt_algorithm?: string | null;
  github_token?: string | null;
  github_api_base_url?: string | null;
  gitlab_token?: string | null;
  gitlab_base_url?: string | null;
  circleci_api_token?: string | null;
  circleci_base_url?: string | null;
  travisci_api_token?: string | null;
  travisci_base_url?: string | null;
  jenkins_base_url?: string | null;
  jenkins_username?: string | null;
  jenkins_api_token?: string | null;
  dropbox_access_token?: string | null;
  dropbox_api_base_url?: string | null;
  dropbox_content_base_url?: string | null;
  nextcloud_webdav_url?: string | null;
  nextcloud_username?: string | null;
  nextcloud_password?: string | null;
  nextcloud_access_token?: string | null;
  s3_access_key_id?: string | null;
  s3_secret_access_key?: string | null;
  s3_session_token?: string | null;
  s3_region?: string | null;
  s3_endpoint_url?: string | null;
  s3_force_path_style?: boolean | null;
  clearbit_api_key?: string | null;
  clearbit_company_base_url?: string | null;
  clearbit_person_base_url?: string | null;
  clearbit_autocomplete_base_url?: string | null;
  uplead_api_key?: string | null;
  uplead_base_url?: string | null;
  dropcontact_api_key?: string | null;
  dropcontact_base_url?: string | null;
  humantic_api_key?: string | null;
  humantic_base_url?: string | null;
  lonescale_api_key?: string | null;
  lonescale_base_url?: string | null;
  uproc_email?: string | null;
  uproc_api_key?: string | null;
  uproc_base_url?: string | null;
  bitly_token?: string | null;
  bitly_base_url?: string | null;
  brandfetch_api_key?: string | null;
  brandfetch_base_url?: string | null;
  marketstack_api_key?: string | null;
  marketstack_base_url?: string | null;
  deepl_api_key?: string | null;
  deepl_api_plan?: string | null;
  deepl_base_url?: string | null;
  todoist_api_key?: string | null;
  todoist_base_url?: string | null;
  trello_api_key?: string | null;
  trello_api_token?: string | null;
  trello_base_url?: string | null;
  raindrop_access_token?: string | null;
  raindrop_base_url?: string | null;
  yourls_url?: string | null;
  yourls_signature?: string | null;
  yourls_username?: string | null;
  yourls_password?: string | null;
  asana_access_token?: string | null;
  asana_base_url?: string | null;
  linear_api_key?: string | null;
  linear_api_url?: string | null;
  jira_email?: string | null;
  jira_api_token?: string | null;
  jira_access_token?: string | null;
  jira_base_url?: string | null;
  clickup_access_token?: string | null;
  clickup_base_url?: string | null;
  slack_bot_token?: string | null;
  slack_access_token?: string | null;
  slack_base_url?: string | null;
  notion_api_key?: string | null;
  notion_version?: string | null;
  notion_base_url?: string | null;
  airtable_access_token?: string | null;
  airtable_api_key?: string | null;
  airtable_base_url?: string | null;
  hubspot_access_token?: string | null;
  hubspot_base_url?: string | null;
  zendesk_email?: string | null;
  zendesk_api_token?: string | null;
  zendesk_access_token?: string | null;
  zendesk_subdomain?: string | null;
  zendesk_base_url?: string | null;
  mailchimp_api_key?: string | null;
  mailchimp_access_token?: string | null;
  mailchimp_server_prefix?: string | null;
  mailchimp_base_url?: string | null;
  freshdesk_api_key?: string | null;
  freshdesk_domain?: string | null;
  freshdesk_base_url?: string | null;
  helpscout_access_token?: string | null;
  helpscout_base_url?: string | null;
  intercom_access_token?: string | null;
  intercom_base_url?: string | null;
  intercom_version?: string | null;
  pipedrive_api_token?: string | null;
  pipedrive_access_token?: string | null;
  pipedrive_base_url?: string | null;
  copper_api_key?: string | null;
  copper_email?: string | null;
  copper_base_url?: string | null;
  agilecrm_email?: string | null;
  agilecrm_api_key?: string | null;
  agilecrm_subdomain?: string | null;
  agilecrm_base_url?: string | null;
  monica_access_token?: string | null;
  monica_base_url?: string | null;
  twilio_account_sid?: string | null;
  twilio_auth_token?: string | null;
  twilio_api_key_sid?: string | null;
  twilio_base_url?: string | null;
  sendgrid_api_key?: string | null;
  sendgrid_base_url?: string | null;
  mailgun_api_key?: string | null;
  mailgun_domain?: string | null;
  mailgun_base_url?: string | null;
  brevo_api_key?: string | null;
  brevo_base_url?: string | null;
  mailjet_api_key?: string | null;
  mailjet_secret_key?: string | null;
  mailjet_sms_token?: string | null;
  mailjet_base_url?: string | null;
  mandrill_api_key?: string | null;
  mandrill_base_url?: string | null;
  messagebird_access_key?: string | null;
  messagebird_base_url?: string | null;
  mocean_api_key?: string | null;
  mocean_api_secret?: string | null;
  mocean_base_url?: string | null;
  msg91_auth_key?: string | null;
  msg91_base_url?: string | null;
  plivo_auth_id?: string | null;
  plivo_auth_token?: string | null;
  plivo_base_url?: string | null;
  vonage_api_key?: string | null;
  vonage_api_secret?: string | null;
  vonage_base_url?: string | null;
  seven_api_key?: string | null;
  seven_base_url?: string | null;
  stripe_secret_key?: string | null;
  stripe_base_url?: string | null;
  shopify_shop?: string | null;
  shopify_access_token?: string | null;
  shopify_api_key?: string | null;
  shopify_password?: string | null;
  shopify_api_version?: string | null;
  shopify_base_url?: string | null;
  woocommerce_url?: string | null;
  woocommerce_base_url?: string | null;
  woocommerce_consumer_key?: string | null;
  woocommerce_consumer_secret?: string | null;
  chargebee_api_key?: string | null;
  chargebee_site?: string | null;
  chargebee_base_url?: string | null;
  pushbullet_access_token?: string | null;
  pushbullet_base_url?: string | null;
  pushcut_api_key?: string | null;
  pushcut_base_url?: string | null;
  gotify_base_url?: string | null;
  gotify_app_token?: string | null;
  gotify_client_token?: string | null;
  pushover_api_token?: string | null;
  pushover_user_key?: string | null;
  pushover_base_url?: string | null;
  signl4_team_secret?: string | null;
  signl4_webhook_url?: string | null;
  signl4_base_url?: string | null;
  wordpress_url?: string | null;
  wordpress_username?: string | null;
  wordpress_password?: string | null;
  strapi_url?: string | null;
  strapi_api_token?: string | null;
  strapi_email?: string | null;
  strapi_password?: string | null;
  strapi_api_version?: string | null;
  contentful_space_id?: string | null;
  contentful_delivery_token?: string | null;
  contentful_preview_token?: string | null;
  contentful_base_url?: string | null;
  contentful_preview_base_url?: string | null;
  ghost_url?: string | null;
  ghost_content_api_key?: string | null;
  ghost_admin_api_key?: string | null;
  ghost_api_version?: string | null;
  storyblok_content_token?: string | null;
  storyblok_management_token?: string | null;
  storyblok_space_id?: string | null;
  storyblok_content_base_url?: string | null;
  storyblok_management_base_url?: string | null;
  netlify_access_token?: string | null;
  netlify_base_url?: string | null;
  uptimerobot_api_key?: string | null;
  uptimerobot_base_url?: string | null;
  pagerduty_api_token?: string | null;
  pagerduty_from_email?: string | null;
  pagerduty_base_url?: string | null;
  sentry_auth_token?: string | null;
  sentry_base_url?: string | null;
  cloudflare_api_token?: string | null;
  cloudflare_base_url?: string | null;
  urlscan_api_key?: string | null;
  urlscan_base_url?: string | null;
  hunter_api_key?: string | null;
  hunter_base_url?: string | null;
  mailcheck_api_key?: string | null;
  mailcheck_base_url?: string | null;
  peekalink_api_key?: string | null;
  peekalink_base_url?: string | null;
  jina_api_key?: string | null;
  jina_reader_base_url?: string | null;
  jina_search_base_url?: string | null;
  jina_deepsearch_base_url?: string | null;
  baserow_api_token?: string | null;
  baserow_base_url?: string | null;
  nocodb_api_token?: string | null;
  nocodb_base_url?: string | null;
  nocodb_auth_header?: string | null;
  coda_api_token?: string | null;
  coda_base_url?: string | null;
  grist_api_key?: string | null;
  grist_base_url?: string | null;
  discord_base_url?: string | null;
  whatsapp_access_token?: string | null;
  whatsapp_business_account_id?: string | null;
  whatsapp_phone_number_id?: string | null;
  whatsapp_base_url?: string | null;
  whatsapp_webhook_verify_token?: string | null;
  whatsapp_app_secret?: string | null;
  whatsapp_show_tool_events?: boolean | null;
  teams_bot_app_id?: string | null;
  teams_bot_app_password?: string | null;
  teams_bot_tenant_id?: string | null;
  teams_bot_respond_mode?: string | null;
  teams_bot_validate_auth?: boolean | null;
  teams_bot_show_tool_events?: boolean | null;
  teams_bot_token_url?: string | null;
  teams_bot_openid_config_url?: string | null;
  google_books_api_key?: string | null;
  google_books_base_url?: string | null;
  youtube_api_key?: string | null;
  youtube_base_url?: string | null;
  spotify_access_token?: string | null;
  spotify_client_id?: string | null;
  spotify_client_secret?: string | null;
  spotify_base_url?: string | null;
  spotify_accounts_base_url?: string | null;
  reddit_access_token?: string | null;
  reddit_refresh_token?: string | null;
  reddit_client_id?: string | null;
  reddit_client_secret?: string | null;
  reddit_base_url?: string | null;
  reddit_public_base_url?: string | null;
  reddit_token_url?: string | null;
  discourse_api_key?: string | null;
  discourse_api_username?: string | null;
  discourse_base_url?: string | null;
  medium_access_token?: string | null;
  medium_base_url?: string | null;
  bamboohr_api_key?: string | null;
  bamboohr_subdomain?: string | null;
  bamboohr_base_url?: string | null;
  beeminder_access_token?: string | null;
  beeminder_base_url?: string | null;
  clockify_api_key?: string | null;
  clockify_base_url?: string | null;
  harvest_access_token?: string | null;
  harvest_account_id?: string | null;
  harvest_base_url?: string | null;
  oura_access_token?: string | null;
  oura_base_url?: string | null;
  strava_access_token?: string | null;
  strava_base_url?: string | null;
  homeassistant_access_token?: string | null;
  homeassistant_base_url?: string | null;
  philips_hue_access_token?: string | null;
  philips_hue_username?: string | null;
  philips_hue_base_url?: string | null;
  activecampaign_api_key?: string | null;
  activecampaign_base_url?: string | null;
  convertkit_api_secret?: string | null;
  convertkit_base_url?: string | null;
  getresponse_api_key?: string | null;
  getresponse_base_url?: string | null;
  mailerlite_api_key?: string | null;
  mailerlite_base_url?: string | null;
  mailerlite_classic_api?: boolean | null;
  llm_stream_max_retries?: number;
  llm_stream_retry_initial_delay?: number;
  llm_stream_retry_max_delay?: number;
  context_management?: string;
  compact_threshold?: number;
  compact_threshold_mode?: 'percentage' | 'tokens';
  compact_threshold_tokens?: number;
  compact_keep_messages?: number;
  idle_compact_enabled?: boolean;
  idle_compact_after_seconds?: number;
  idle_compact_min_mode?: 'tokens' | 'percentage';
  idle_compact_min_tokens?: number;
  idle_compact_min_pct?: number;
  idle_compact_cache_aware?: boolean;
  sliding_window_cycles?: number;
  tool_output_max_chars?: number;
  tool_timeout?: number;
  memory_max_entries?: number;
  memory_value_max_chars?: number;
  user_timezone?: string;
  log_level?: LogLevel;
  watchdog_enabled?: boolean;
  watchdog_interval_minutes?: number;
  todo_staleness_minutes?: number;
  activity_retention_hours?: number;
  // Dreaming defaults
  dream_default_min_interval_hours?: number;
  dream_default_min_idle_minutes?: number;
  dream_default_min_turns_since_last?: number;
  dream_default_model?: string | null;
  // Voice settings
  tts_provider?: string;
  tts_base_url?: string | null;
  tts_model?: string | null;
  tts_voice?: string | null;
  tts_output_format?: string;
  tts_speed?: number;
  stt_provider?: string;
  stt_base_url?: string | null;
  stt_model?: string | null;
  stt_language?: string | null;
  voice_default_thread_id?: string | null;
}

export interface LLMProviderTestRequest {
  llm_provider: LLMProvider;
  llm_model: string;
  api_key?: string | null;
  llm_base_url?: string | null;
  provider_route?: ProviderRoute | null;
  openai_api_mode?: OpenAIApiMode | null;
}

export interface LLMProviderTestResponse {
  ok: boolean;
  provider: LLMProvider;
  model: string;
  message: string;
  openai_api_mode: OpenAIApiMode | null;
  provider_route: ProviderRoute | null;
  status_code: number | null;
  error_type: string | null;
}

export interface LLMProviderTestSuiteRequest {
  llm_provider: LLMProvider;
  llm_model?: string | null;
  api_key?: string | null;
  llm_base_url?: string | null;
  openai_api_mode?: OpenAIApiMode | null;
  run_model_list?: boolean;
  run_chat_completion?: boolean;
  run_tool_call?: boolean;
  allow_billable?: boolean;
  prefer_free_model?: boolean;
  timeout_seconds?: number;
}

export interface LLMProviderTestSuiteStep {
  name: string;
  status: 'passed' | 'failed' | 'warning' | 'skipped';
  ok: boolean;
  message: string;
  url: string | null;
  status_code: number | null;
  latency_ms: number | null;
  error_type: string | null;
  metadata: Record<string, unknown>;
}

export interface LLMProviderTestSuiteResponse {
  ok: boolean;
  provider: LLMProvider;
  requested_provider: LLMProvider;
  model: string | null;
  effective_base_url: string | null;
  effective_api_mode: OpenAIApiMode | null;
  credential_source: string;
  models_count: number | null;
  message: string;
  steps: LLMProviderTestSuiteStep[];
}

// Custom Tool Types

export type ToolParameterType = 'string' | 'integer' | 'number' | 'boolean' | 'array' | 'object';
export type ToolImplementationType = 'http' | 'mcp';
export type HTTPMethod = 'GET' | 'POST' | 'PUT' | 'DELETE' | 'PATCH';
export type ResponseFormat = 'json' | 'text' | 'auto';

export interface ToolParameter {
  type: ToolParameterType;
  description: string;
  required: boolean;
  default?: string;
  enum?: string[];
}

export interface HTTPToolConfig {
  method: HTTPMethod;
  url: string;
  headers: Record<string, string>;
  bodyTemplate?: string;
  queryParams: Record<string, string>;
  timeoutSeconds: number;
  responsePath?: string;
  responseFormat: ResponseFormat;
}

export interface MCPToolConfig {
  serverCommand: string;
  serverArgs: string[];
  toolName: string;
  envVars: Record<string, string>;
  workingDirectory?: string;
  idleTimeoutSeconds: number;
  startupTimeoutSeconds: number;
}

export interface CustomTool {
  id: string;
  name: string;
  description: string;
  parameters: Record<string, ToolParameter>;
  implementationType: ToolImplementationType;
  httpConfig?: HTTPToolConfig;
  mcpConfig?: MCPToolConfig;
  enabled: boolean;
  tags: string[];
  createdAt: Date;
  updatedAt: Date;
}

export interface CustomToolCreateRequest {
  id: string;
  name: string;
  description: string;
  parameters?: Record<string, ToolParameter>;
  implementationType: ToolImplementationType;
  httpConfig?: {
    method: HTTPMethod;
    url: string;
    headers?: Record<string, string>;
    body_template?: string;
    query_params?: Record<string, string>;
    timeout_seconds?: number;
    response_path?: string;
    response_format?: ResponseFormat;
  };
  mcpConfig?: {
    server_command: string;
    server_args?: string[];
    tool_name: string;
    env_vars?: Record<string, string>;
    working_directory?: string;
    idle_timeout_seconds?: number;
    startup_timeout_seconds?: number;
  };
  enabled?: boolean;
  tags?: string[];
}

export interface CustomToolUpdateRequest {
  name?: string;
  description?: string;
  parameters?: Record<string, ToolParameter>;
  httpConfig?: CustomToolCreateRequest['httpConfig'];
  mcpConfig?: CustomToolCreateRequest['mcpConfig'];
  enabled?: boolean;
  tags?: string[];
}

export interface CustomToolListResponse {
  tools: CustomTool[];
  total: number;
}

export interface CustomToolTestRequest {
  params: Record<string, unknown>;
}

export interface CustomToolTestResponse {
  status: 'ok' | 'error';
  toolId: string;
  result?: string;
  error?: string;
  success: boolean;
  executionTimeMs: number;
}

// Built-in Tool Types

export type ToolSecurityLevel = 'safe' | 'moderate' | 'sensitive';
export type ToolCategory = 'general' | 'memory' | 'profile' | 'notepad' | 'self_modify' | 'todo' | 'trigger' | 'email' | 'browser' | 'image' | 'calendar' | 'google_docs' | 'integrations' | 'custom' | 'mcp_server';
export type ToolType = 'builtin' | 'custom' | 'mcp_server' | 'callable_thread';

export interface ToolSearchResult {
  name: string;
  description: string;
  category: string;
  securityLevel: ToolSecurityLevel | string;
  toolType: ToolType | string;
  isDefault: boolean;
  status: string | null;
  score: number;
  enableHint: string;
  // Optional two-level integration grouping (integration tools only).
  group?: string | null;
  groupLabel?: string | null;
  service?: string | null;
  serviceLabel?: string | null;
  // Credential axis: "connected" / "pending" / "needs_setup" / "optional" or
  // null; authProvider is the provider slug (e.g. "todoist").
  authStatus?: string | null;
  authProvider?: string | null;
}

export interface ToolSearchResponse {
  query: string;
  mode: 'semantic' | 'bm25' | 'fuzzy' | 'substring';
  warning?: string | null;
  results: ToolSearchResult[];
}

// Unified Tool Types

export interface UnifiedTool {
  id: string;
  name: string;
  description: string;  // Effective description (custom if set, else default)
  defaultDescription: string;  // Original tool description
  customDescription?: string | null;  // User's custom description override
  category: ToolCategory | string;
  securityLevel: ToolSecurityLevel;
  enabled: boolean;
  // True when the tool is in the user's default_thread_tools set. The backend
  // currently always emits the literal "default_thread_tools" here; this string
  // is informational and not branched on by the UI.
  enabledReason: string;
  toolType: ToolType;
  implementationType: ToolImplementationType | null;
  configSchema?: Record<string, unknown>;
  userConfig: Record<string, unknown>;
  configurable: boolean;  // True if tool has config_schema
  parameters?: Record<string, unknown>;
  httpConfig?: {
    url: string;
    method: string;
    headers?: Record<string, string>;
    bodyTemplate?: string;
    timeout?: number;
    retries?: number;
  };
  mcpConfig?: {
    server: string;
    tool: string;
  };
  tags: string[];
  editable: boolean;
  // Optional two-level integration grouping (integration tools only).
  group?: string | null;
  groupLabel?: string | null;
  service?: string | null;
  serviceLabel?: string | null;
  // Credential axis: "connected" / "pending" / "needs_setup" / "optional" or
  // null; authProvider is the provider slug (e.g. "todoist").
  authStatus?: string | null;
  authProvider?: string | null;
  // #164: standard (core seed) tools only; null for every other tool.
  coreStatus?: CoreToolStatus | null;
  createdAt?: string;
  updatedAt?: string;
}

export interface UnifiedToolListResponse {
  tools: UnifiedTool[];
  total: number;
  builtinCount: number;
  customCount: number;
}

// Credential Vault Types

export type CredentialOwnerType = 'user' | 'system';
export type CredentialStatus = 'active' | 'pending_setup' | 'invalid' | 'disabled' | string;

export interface Credential {
  id: string;
  ownerType: CredentialOwnerType;
  ownerUserId: string | null;
  name: string;
  provider: string;
  kind: string;
  accountLabel: string | null;
  status: CredentialStatus;
  metadata: Record<string, unknown>;
  scopes: string[];
  allowedTargets: string[];
  expiresAt: string | null;
  lastUsedAt: string | null;
  lastTestedAt: string | null;
  disabledAt: string | null;
  createdByUserId: string | null;
  createdAt: string;
  updatedAt: string;
  secretFields: string[];
  hasSecret: boolean;
}

export interface CredentialListResponse {
  credentials: Credential[];
  total: number;
}

export interface CredentialCreateRequest {
  owner_type?: CredentialOwnerType;
  owner_user_id?: string | null;
  name: string;
  provider: string;
  kind?: string;
  account_label?: string | null;
  metadata?: Record<string, unknown>;
  scopes?: string[];
  allowed_targets?: string[];
  expires_at?: string | null;
  status?: CredentialStatus;
  secret_fields?: Record<string, string>;
}

export interface CredentialUpdateRequest {
  name?: string;
  account_label?: string | null;
  metadata?: Record<string, unknown>;
  scopes?: string[];
  allowed_targets?: string[];
  expires_at?: string | null;
  status?: CredentialStatus;
  secret_fields?: Record<string, string>;
}

export interface CredentialSetupSessionRequest {
  provider: string;
  kind?: string;
  name: string;
  target_type?: string | null;
  target_id?: string | null;
  required_fields?: string[];
  metadata?: Record<string, unknown>;
}

// Auth-prompt SSE event — emitted by the agent's request_credential tool.
// The desktop renders an AuthPromptModal in response.

export type AuthPromptMode = 'api_key' | 'pat' | 'oauth' | 'oauth_device' | 'form';

export type AuthPromptFlow = 'auth_code' | 'device_code';

export interface AuthPromptField {
  name: string;
  label: string;
  secret: boolean;
  kind?: 'password' | 'text' | 'textarea';
  placeholder?: string;
  help?: string;
}

export interface AuthPromptExistingAccount {
  credential_id: string;
  name: string;
  account_label: string | null;
  status: CredentialStatus;
  last_used_at: string | null;
  last_tested_at: string | null;
}

export interface AuthPromptEvent {
  prompt_id: string;
  credential_id: string;
  provider: string;
  display_name: string;
  mode: AuthPromptMode;
  /** Short markdown summary ("what is this connection for"). Rendered above the
   *  form. Empty string when the agent didn't supply any. */
  description: string;
  /** Markdown step-by-step instructions tailored to context ("how does the user
   *  get this credential"). Rendered as a highlighted callout above the form,
   *  separate from `description`. Empty string when the agent didn't supply any. */
  instructions?: string;
  fields: AuthPromptField[];
  account_label: string;
  existing_accounts: AuthPromptExistingAccount[];
  timeout_seconds: number;
  expires_at?: string | null;
  // Hosted-form path (mode in {api_key, pat, form}).
  connect_url?: string | null;
  connect_url_required?: boolean;
  connect_url_error?: string | null;
  // OAuth path (mode in {oauth, oauth_device}).
  flow?: AuthPromptFlow;
  provider_id?: string;
  scopes?: string[];
  notes?: string | null;
  // Authorization-code flow (mode = "oauth").
  auth_url?: string;
  uses_pkce?: boolean;
  // Device-code flow (mode = "oauth_device", RFC 8628).
  user_code?: string;
  verification_uri?: string;
  verification_uri_complete?: string | null;
  expires_in?: number;
  interval?: number;
  resolution_ok?: boolean | null;
  resolution_status?: string | null;
  resolution_message?: string | null;
  resolved_credential_id?: string | null;
}

export interface AuthPromptSubmitRequest {
  secret_fields: Record<string, string>;
  account_label?: string | null;
  user_message?: string | null;
}

export interface AuthPromptSubmitResponse {
  ok: boolean;
  status: 'active' | 'test_failed' | string;
  attempts: number;
  error?: string | null;
  message?: string | null;
  code?: string | null;
  tested?: boolean;
  testStatus?: string | null;
  testError?: string | null;
  credential?: Credential | null;
}

export interface AuthPromptStatusResponse {
  ok: boolean;
  status: string;
  prompt_id: string;
  credential_id?: string | null;
  message: string;
  credential?: Credential | null;
}

export interface AuthPromptResolvedEvent {
  prompt_id: string;
  credential_id: string;
  status: 'active' | string;
}

export interface AuthPromptCancelledEvent {
  prompt_id: string;
  reason: 'user_exited' | 'cancelled' | 'tool_timeout' | string;
}

// ui_prompt SSE event, emitted by the agent's ui_prompt tool. The desktop
// renders the agent-authored HTML in a sandboxed iframe modal
// (UiPromptModal) and posts the user's answer back; every other client
// ignores the event and the tool times out.

export interface UiPromptEvent {
  prompt_id: string;
  thread_id: string;
  /** Modal heading; empty when the agent didn't supply one. */
  title: string;
  /** Agent-authored HTML fragment, rendered ONLY inside the sandboxed iframe. */
  html: string;
  timeout_seconds: number;
  /** ISO-8601 UTC deadline (server clock); drives the countdown. */
  expires_at: string | null;
}

export interface UiPromptResultRequest {
  status: 'submitted' | 'cancelled';
  values?: Record<string, unknown> | null;
}

export interface UiPromptAck {
  received: boolean;
  /** False when the prompt already resolved server-side (timeout, abort,
   *  or another client answered first); the agent has moved on. */
  delivered: boolean;
}

export interface CredentialBinding {
  id: string;
  credentialId: string;
  targetType: string;
  targetId: string;
  bindingName: string | null;
  createdByUserId: string | null;
  createdAt: string;
}

export interface CredentialBindingRequest {
  target_type: string;
  target_id: string;
  binding_name?: string | null;
}

// MCP Server Types

export interface MCPDiscoveredTool {
  name: string;
  description: string;
  inputSchema: Record<string, unknown>;
}

export interface MCPServer {
  id: string;
  name: string;
  description: string;
  transport: 'stdio' | 'http';
  serverCommand: string;
  serverArgs: string[];
  url: string;
  headers: Record<string, string>;
  envVars: Record<string, string>;
  workingDirectory?: string;
  idleTimeoutSeconds: number;
  startupTimeoutSeconds: number;
  enabled: boolean;
  discoveredTools: MCPDiscoveredTool[];
  installStatus: 'previewed' | 'approved' | 'preparing' | 'discovering' | 'ready' | 'failed' | 'needs_config' | 'disabled' | 'draft';
  sourceType: string;
  runtimeType: string;
  originalSource: string;
  parsedSummary: string;
  installPlan: Record<string, unknown>;
  installLogs: string[];
  lastError?: string;
  missingConfig: MCPInstallConfigField[];
  credentialRequirements: MCPCredentialRequirement[];
  riskSignals: MCPRiskSignal[];
  registeredToolNames: string[];
  riskLevel: 'low' | 'medium' | 'high' | string;
  confirmationRequired: boolean;
  createdAt: string;
  updatedAt: string;
}

export interface MCPServerCreateRequest {
  id: string;
  name: string;
  description?: string;
  server_command: string;
  server_args?: string[];
  env_vars?: Record<string, string>;
  working_directory?: string;
  idle_timeout_seconds?: number;
  startup_timeout_seconds?: number;
  enabled?: boolean;
}

export interface MCPServerUpdateRequest {
  name?: string;
  description?: string;
  server_command?: string;
  server_args?: string[];
  env_vars?: Record<string, string>;
  working_directory?: string;
  idle_timeout_seconds?: number;
  startup_timeout_seconds?: number;
  enabled?: boolean;
}

export interface MCPServerListResponse {
  servers: MCPServer[];
  total: number;
}

export interface MCPInstallConfigField {
  name: string;
  env_name?: string;
  header_name?: string;
  label?: string;
  description?: string;
  required?: boolean;
  sensitive?: boolean;
  type?: string;
  default?: unknown;
  source?: string;
  error?: string;
  credential_id?: string;
}

export interface MCPInstallPlan {
  source_type: string;
  runtime_type: string;
  risk_level: 'low' | 'medium' | 'high' | string;
  confirmation_required: boolean;
  parsed_summary: string;
  command_preview: string;
  warnings: string[];
  required_config: MCPInstallConfigField[];
  missing_config: MCPInstallConfigField[];
  setup_hint: string;
  source_url: string;
  bundle_path: string;
  preview_token: string;
  can_install: boolean;
  candidate_id: string;
  credential_requirements: MCPCredentialRequirement[];
  risk_signals: MCPRiskSignal[];
  install_steps: MCPInstallStep[];
}

export interface MCPCredentialRequirement {
  id: string;
  name: string;
  field?: string;
  source: 'env' | 'header' | 'user_config' | string;
  label?: string;
  description?: string;
  required?: boolean;
  sensitive?: boolean;
  provided?: boolean;
  uses_credential_ref?: boolean;
}

export interface MCPRiskSignal {
  id: string;
  label: string;
  severity: 'low' | 'medium' | 'high' | string;
  description: string;
  requires_confirmation?: boolean;
}

export interface MCPInstallStep {
  id: string;
  label: string;
  runs_code?: boolean;
}

export interface MCPInstallCandidate {
  id: string;
  title: string;
  source: string;
  server: MCPServer;
  plan: MCPInstallPlan;
  credential_requirements: MCPCredentialRequirement[];
  risk_signals: MCPRiskSignal[];
  install_steps: MCPInstallStep[];
  can_install: boolean;
}

export interface MCPInstallPreviewRequest {
  source: string;
  name?: string;
}

export interface MCPInstallPreviewResponse {
  previewToken: string;
  selectedCandidateId?: string | null;
  candidateId?: string | null;
  server: MCPServer;
  plan: MCPInstallPlan;
  candidates: MCPInstallCandidate[];
  credentialRequirements: MCPCredentialRequirement[];
  riskSignals: MCPRiskSignal[];
  installSteps: MCPInstallStep[];
  canInstall: boolean;
}

export interface MCPInstallRequest {
  source?: string;
  name?: string;
  preview_token?: string;
  candidate_id?: string;
  confirmed?: boolean;
  confirmed_risk_ids?: string[];
  config_values?: Record<string, string>;
  credential_values?: Record<string, string>;
  credential_bindings?: Record<string, unknown>;
  auto_enable?: boolean;
  thread_id?: string;
}

export interface MCPInstallResponse {
  status: 'ok' | 'draft';
  server: MCPServer;
  parsedSummary: string;
  discoveredTools: number;
  toolNames: string[];
  toolDisplayNames: string[];
  threadId?: string;
  discoveryError?: string;
  installLogs: string[];
  missingConfig: MCPInstallConfigField[];
  credentialRequirements: MCPCredentialRequirement[];
  registeredToolNames: string[];
  requiresConfirmation: boolean;
}

// Trigger Types

export type TriggerActionType = 'agent_prompt' | 'notify' | 'create_todo';
export type TriggerCreatedBy = 'user' | 'agent';

export interface TriggerSourceSchemaField {
  type: 'string' | 'boolean' | 'integer' | 'number' | 'object' | 'array';
  description: string;
  required: boolean;
  default?: unknown;
  placeholder?: string;
  enum?: string[];
  group?: string;
  order?: number;
  secret?: boolean;
}

export interface TriggerSourceInfo {
  name: string;
  description: string;
  config_schema: Record<string, TriggerSourceSchemaField>;
  category: string;
  icon: string;
  setup_guide: string;
  template_variables: string[];
  example_config: Record<string, unknown>;
  requires_auth: string | null;
}

export interface TriggerCondition {
  field: string;
  // The backend condition operator set (core/conditions.py ConditionOperator).
  // The numeric operators (gt/gte/lt/lte, float-coerced) are used by the hook
  // fire gate's context-usage fields; triggers/guardrails offer the string ops.
  operator:
    | 'equals'
    | 'contains'
    | 'starts_with'
    | 'matches_regex'
    | 'not_equals'
    | 'gt'
    | 'gte'
    | 'lt'
    | 'lte';
  value: string;
  case_sensitive?: boolean;
}

export interface TriggerAction {
  type: TriggerActionType;
  config: Record<string, unknown>;
}

export type TriggerHealthStatus = 'healthy' | 'degraded' | 'failing';

export interface Trigger {
  id: string;
  name: string;
  source_type: string;
  // Secret values arrive FINGERPRINTED, never in full (#307). Save an
  // untouched field back as-is and the backend restores the stored secret.
  source_config: Record<string, unknown>;
  // Which keys above the backend masked. Authoritative: never guess by name.
  source_config_secret_fields?: string[];
  action: TriggerAction;
  conditions: TriggerCondition[];
  enabled: boolean;
  cooldown_seconds: number;
  last_fired: string | null;
  fire_count: number;
  thread_id: string;
  created_at: string;
  created_by: TriggerCreatedBy;
  consecutive_errors: number;
  last_error: string | null;
  health_status: TriggerHealthStatus;
  // Consecutive failed ACTION fires (the source polled fine, the action blew
  // up). The backend auto-pause policy counts these, not `consecutive_errors`.
  action_failures: number;
  // Set when that policy stopped the trigger. Non-null means it no longer
  // polls or fires even though `enabled` is still true, so any UI that reads
  // only `enabled` will misreport it. Cleared by POST /triggers/{id}/resume.
  auto_paused_at: string | null;
}

export interface TriggerCreateRequest {
  name: string;
  source_type: string;
  source_config: Record<string, unknown>;
  action_type: TriggerActionType;
  action_config: Record<string, unknown>;
  conditions?: TriggerCondition[];
  cooldown_seconds?: number;
  enabled?: boolean;
  thread_id?: string;
}

export interface TriggerUpdateRequest {
  name?: string;
  enabled?: boolean;
  source_config?: Record<string, unknown>;
  action_type?: TriggerActionType;
  action_config?: Record<string, unknown>;
  conditions?: TriggerCondition[];
  cooldown_seconds?: number;
  // Re-point the trigger at a different thread. The PATCH schema rejects keys
  // it does not know, so this interface has to mirror it field for field.
  thread_id?: string;
}

export interface TriggerExecution {
  id: string;
  trigger_id: string;
  trigger_name: string;
  timestamp: string;
  status: 'success' | 'error' | 'partial' | 'deferred';
  event_count: number;
  events_summary: string;
  response_summary: string;
  error_message: string | null;
  duration_seconds: number;
  action_type: string;
}

export interface TriggerTestResult {
  sample_event: Record<string, unknown>;
  rendered_output: string;
  action_type: string;
  template_variables_used: string[];
  conditions_pass: boolean;
}

// ---------------------------------------------------------------------------
// Lifecycle Hook Types
//
// Hooks are the deterministic when/logic/return records the engine fires
// around a turn. The four events and six actions mirror the backend
// (`core/hook_manager.py`); `logic` is the action-specific config the backend
// returns, discriminated on `action`.

export type HookEvent =
  | 'prompt_submit'
  | 'pre_tool_use'
  | 'post_tool_use'
  | 'done'
  | 'command_submit';
export type HookAction =
  | 'inject_context'
  | 'block_if_matches'
  | 'rewrite_arg'
  | 'require_approval'
  | 'notify'
  | 'create_todo'
  | 'webhook'
  | 'run_command'
  | 'run_workflow';
export type HookScope = 'global' | 'thread';
export type HookCreatedBy = 'user' | 'agent';

/**
 * PRE-tool guardrail condition (matches tool args). Same shape as
 * `TriggerCondition`: field / operator / value / optional case-sensitivity.
 */
export type HookCondition = TriggerCondition;

export interface Hook {
  id: string;
  name: string;
  event: HookEvent;
  action: HookAction;
  /** Full action-specific config (discriminated on `action`). */
  logic: Record<string, unknown>;
  /** Convenience mirror of the text body for the text actions; "" otherwise. */
  text: string;
  matcher: string | null;
  /**
   * Definition-level fire gate (any event/action): the hook only fires when
   * every condition matches. Matches meta fields, tool args (`args.<name>`),
   * and context-usage numbers. Empty = always fire.
   */
  fire_conditions?: HookCondition[];
  /** Fire once per gate crossing; re-arms when `fire_conditions` stop matching. */
  once?: boolean;
  /** Delete the hook after its first successful run (log kept). */
  single_use?: boolean;
  enabled: boolean;
  scope: HookScope;
  thread_id: string;
  created_by: HookCreatedBy;
  created_at: string;
  updated_at: string;
  /**
   * True for a built-in system definition (the reserved turn-metadata hook):
   * identity fields are locked (event/action/scope/single_use), only
   * name/enabled/template/fire gate/once are editable, and delete = reset to
   * the built-in defaults rather than removal.
   */
  system: boolean;
}

export interface HookCreateRequest {
  name: string;
  event: HookEvent;
  action: HookAction;
  text?: string;
  conditions?: HookCondition[];
  reason?: string;
  updates?: Record<string, string>;
  url?: string;
  command?: string;
  workflow_id?: string;
  workflow_params?: Record<string, unknown>;
  on_fault?: 'allow' | 'deny';
  timeout_seconds?: number;
  matcher?: string | null;
  fire_conditions?: HookCondition[];
  once?: boolean;
  single_use?: boolean;
  scope: HookScope;
  thread_id?: string;
  enabled?: boolean;
}

export interface HookUpdateRequest {
  name?: string;
  event?: HookEvent;
  action?: HookAction;
  text?: string;
  conditions?: HookCondition[];
  reason?: string;
  updates?: Record<string, string>;
  url?: string;
  command?: string;
  workflow_id?: string;
  workflow_params?: Record<string, unknown>;
  on_fault?: 'allow' | 'deny';
  timeout_seconds?: number;
  matcher?: string | null;
  fire_conditions?: HookCondition[];
  once?: boolean;
  single_use?: boolean;
  enabled?: boolean;
}

export interface HookTestResult {
  hook_id: string;
  event: string;
  action: string;
  /** Rendered dry-run preview (template render or guardrail description). */
  rendered?: string;
}

/**
 * One pending require_approval hold (`GET /hooks/approvals`): a tool call the
 * hook engine paused until the user approves or denies it. No answer by
 * `expires_at` denies the call.
 */
export interface HookApproval {
  record_id: string;
  user_id: string;
  thread_id: string;
  hook_id: string;
  hook_name: string;
  tool_name: string;
  tool_call_id: string;
  tool_args_preview: string;
  prompt: string;
  is_autonomous: boolean;
  created_at: string;
  expires_at: string;
}

/**
 * Per-run execution statuses (`GET /hooks/executions`): `ok` ran and produced
 * an effect, `no_op` ran and produced nothing, `saturated` = dispatch pool
 * starved (fails closed on pre_tool_use), `illegal` = rejected before running.
 */
export type HookExecutionStatus =
  | 'ok'
  | 'no_op'
  | 'error'
  | 'timeout'
  | 'saturated'
  | 'illegal';

/** One recorded hook run from the per-user diagnostic log (cap 200). */
export interface HookExecution {
  id: string;
  hook_id: string;
  hook_name: string;
  event: string;
  plane: 'mutate' | 'observe' | '';
  status: HookExecutionStatus;
  /** Outcome/error summary, capped server-side. */
  detail: string;
  duration_seconds: number;
  thread_id: string;
  tool_name: string;
  timestamp: string;
}

/** One bundled hook template (`GET /hooks/templates`). */
export interface HookTemplate {
  id: string;
  title: string;
  description: string;
  notes: string;
  /** The full hook definition the install would create. */
  hook: Record<string, unknown>;
}

/** `POST /hooks/templates/{id}/install` result (idempotent per binding). */
export interface HookTemplateInstallResult {
  /** False when the template was already installed with this binding. */
  created: boolean;
  hook: Hook;
}

// ---------------------------------------------------------------------------
// Workflow Types
//
// Workflows are published `nym` automation tools. The dashboard reads two
// backend surfaces (pending `nym.approve` suspensions and recent run
// records) and assembles in-flight runs from the `workflow_step` /
// `workflow_run_finished` SSE events.

/** One pending nym.approve suspension awaiting the owner's decision. */
export interface WorkflowApproval {
  record_id: string;
  workflow_id: string;
  /** Where the suspended run started (e.g. 'tool', 'trigger', 'todo'). */
  origin: string;
  user_id: string;
  thread_id: string;
  /** The approval prompt the workflow raised (truncated server-side). */
  prompt: string;
  resume_entrypoint: string;
  created_at: string;
  expires_at: string;
}

/** Envelope statuses (`core/workflows/envelope.py`). */
export type WorkflowRunStatus = 'ok' | 'error' | 'timeout' | 'cancelled' | 'needs_approval';

/** One nym.* call from a persisted run trace (args/result are summaries). */
export interface WorkflowRunStep {
  step: number;
  verb: string;
  status: 'ok' | 'error';
  duration_ms: number;
  args: string;
  result: string;
  error_kind?: string;
}

/** One persisted run record (`GET /workflows/runs`). */
export interface WorkflowRun {
  run_id: string;
  workflow_id: string;
  user_id: string;
  thread_id: string;
  status: WorkflowRunStatus | string;
  timestamp: string;
  /** Normalized result envelope (status, output or error, budget). */
  envelope: Record<string, unknown>;
  steps: WorkflowRunStep[];
}

export interface WorkflowApprovalResolveResult {
  ok: boolean;
  record_id: string;
  decision: string;
  /** Run id of the continuation run the resolution started. */
  run_id: string;
  workflow_id: string;
}

/** `workflow_step` SSE payload (lean; args/results never ride the bus). */
export interface WorkflowStepEvent {
  workflow_id: string;
  run_id: string;
  step: number;
  verb: string;
  status: 'ok' | 'error';
  duration_ms: number;
  error_kind?: string;
}

/** `workflow_run_finished` SSE payload. */
export interface WorkflowRunFinishedEvent {
  workflow_id: string;
  run_id: string;
  status: WorkflowRunStatus | string;
}

/** One in-flight run assembled from workflow_step events. */
export interface LiveWorkflowRun {
  run_id: string;
  workflow_id: string;
  /** Sorted by step (events can arrive out of order). */
  steps: WorkflowStepEvent[];
}
