import type {
  AttachmentLimitsResponse,
  ContextStats,
  Message,
  MessageStep,
  StopThreadResult,
  ThreadHistory,
  ThreadStatus,
  ToolCall
} from '$lib/types';
import { configStore } from '$lib/stores/config.svelte';
import { threadConfigStore } from '$lib/stores/threadConfig.svelte';
import { contextStatsFromWire } from '$lib/utils/contextUsage';
import type { AccountOverview } from '$lib/utils/newChat';
import { ChatApi } from './chat';

export class ThreadsApi extends ChatApi {
  async listThreads(): Promise<{ thread_id: string; platform: string }[]> {
    const response = await fetch(`${this.getBaseUrl()}/threads?owned_only=true&include_platform=true`, {
      headers: this.getHeaders()
    });

    if (!response.ok) {
      throw new Error(`API error: ${response.status}`);
    }

    const data = await response.json();
    return data.threads || [];
  }

  /**
   * List all threads with full metadata (titles, pins, platform info).
   * This is the primary method for syncing thread state from the backend.
   */
  async listThreadsWithMetadata(): Promise<{
    threads: Array<{
      thread_id: string;
      title: string;
      pinned: boolean;
      platform: string;
      callable?: boolean;
      platform_meta: Record<string, string> | null;
      created_at: string | null;
      updated_at: string | null;
      title_source: string;
      recovered?: boolean;
      recovery_sources?: string[];
      shared?: boolean;
    }>;
    total: number;
  }> {
    const response = await fetch(`${this.getBaseUrl()}/threads?owned_only=true&include_platform=true`, {
      headers: this.getHeaders()
    });

    if (!response.ok) {
      throw new Error(await this._toastAndExtractError(response, 'Failed to update settings'));
    }

    return response.json();
  }

  /**
   * Update thread metadata (title, pin status).
   */
  async updateThreadMetadata(
    threadId: string,
    updates: { title?: string; pinned?: boolean }
  ): Promise<void> {
    const response = await fetch(
      `${this.getBaseUrl()}/threads/${encodeURIComponent(threadId)}/metadata`,
      {
        method: 'PATCH',
        headers: this.getHeaders(),
        body: JSON.stringify(updates),
      }
    );

    if (!response.ok) {
      throw new Error(`API error: ${response.status}`);
    }
  }

  async deleteThread(threadId: string): Promise<void> {
    const response = await fetch(
      `${this.getBaseUrl()}/threads/${encodeURIComponent(threadId)}`,
      {
        method: 'DELETE',
        headers: this.getHeaders(),
      }
    );

    if (!response.ok) {
      throw new Error(`API error: ${response.status}`);
    }
  }

  /**
   * Eagerly claim ownership of a locally-generated thread id. Called from
   * `threadsStore.createThread()` so the backend has a `thread_owners` row
   * before any chat-app binding (Telegram/Discord) routes a message into
   * the thread. Without this, the first non-admin caller to hit /chat for
   * the UUID would TOFU-claim and silently transfer ownership.
   *
   * Idempotent on the backend; safe to call multiple times.
   */
  async claimThread(threadId: string): Promise<{ thread_id: string; owner: string }> {
    const response = await fetch(
      `${this.getBaseUrl()}/threads/${encodeURIComponent(threadId)}/claim`,
      {
        method: 'POST',
        headers: this.getHeaders(),
      }
    );
    if (!response.ok) {
      throw new Error(await this._toastAndExtractError(response, 'Failed to claim thread'));
    }
    return response.json();
  }

  /**
   * Rewind thread state. Two addressing modes mirroring the backend:
   * `toMessageId` removes that user message and everything after it (exact
   * targeting, used by the edit/rewind bubble affordances); `steps` removes
   * the last N exchanges (CLI parity). The backend answers 409 while a turn
   * is running and 404 when the target id is no longer in thread state.
   */
  async rewindThread(
    threadId: string,
    target: { toMessageId?: string; steps?: number }
  ): Promise<{ status: string; thread_id: string; steps: number; removed: number }> {
    const body: Record<string, unknown> = {};
    if (target.toMessageId) body.to_message_id = target.toMessageId;
    if (target.steps) body.steps = target.steps;
    const response = await fetch(
      `${this.getBaseUrl()}/threads/${encodeURIComponent(threadId)}/rewind`,
      {
        method: 'POST',
        headers: this.getHeaders(),
        body: JSON.stringify(body),
      }
    );
    if (!response.ok) {
      throw new Error(await this._extractError(response, 'Failed to rewind the conversation'));
    }
    return response.json();
  }

  async getThreadHistory(
    threadId: string,
    opts?: { showAutonomousPrompts?: boolean }
  ): Promise<ThreadHistory> {
    // History filtering for autonomous wake-ups is driven by the global
    // localStorage toggle (default ON). A per-thread `show_autonomous_prompts`
    // value of true acts as a force-on override (e.g. when the global is off
    // but a specific thread should still show them). The backend honors the
    // query param when present; otherwise it falls back to the per-thread
    // field (preserves behavior for MCP/CLI and older clients). Callers that
    // need the authoritative unfiltered view (rewind targeting) pass an
    // explicit opts.showAutonomousPrompts override.
    const perThreadCfg = threadConfigStore.getConfig(threadId);
    const effectiveShowAutonomousPrompts =
      opts?.showAutonomousPrompts ??
      (configStore.showAutonomousPrompts || Boolean(perThreadCfg?.showAutonomousPrompts));
    const params = new URLSearchParams({
      show_autonomous_prompts: String(effectiveShowAutonomousPrompts),
      // Hidden autonomous wakeups come back as invisible stub entries
      // (hidden: true, message_id only) so live-attach viewers can trim at
      // the turn anchor even when the toggle hides the prompt (backlog #90).
      include_hidden_anchors: 'true',
    });
    const response = await fetch(
      `${this.getBaseUrl()}/threads/${threadId}/history?${params.toString()}`,
      {
        headers: this.getHeaders()
      }
    );

    if (!response.ok) {
      throw new Error(`API error: ${response.status}`);
    }

    const data = await response.json();

    // Convert API messages to our format
    const messages: Message[] = (data.messages || []).map(
      (m: Record<string, unknown>) => ({
        id: (m.id as string) || crypto.randomUUID(),
        role: m.role as 'user' | 'assistant' | 'system',
        kind: m.kind as Message['kind'],
        noteKind: m.note_kind as Message['noteKind'],
        content: m.content as string,
        steps: Array.isArray(m.steps)
          ? m.steps
              .map((step) => this.normalizeMessageStep(step))
              .filter((step): step is MessageStep => step !== null)
          : undefined,
        intermediateContent: m.intermediate_content as string | undefined,
        timestamp: new Date((m.timestamp as string) || Date.now()),
        // The backend flags the tail assistant turn as `processing` when it is
        // still being generated. Hydrating it as 'streaming' (not 'complete')
        // lets switchToThread's recovery continue that bubble instead of
        // splitting the turn into a fresh one. See navigation.svelte.ts.
        status: (m.processing === true ? 'streaming' : 'complete') as 'streaming' | 'complete',
        ...(m.processing === true
          ? { activityPhase: 'processing' as const, activityUpdatedAt: new Date() }
          : {}),
        toolCalls: Array.isArray(m.tool_calls)
          ? m.tool_calls
              .map((toolCall) => this.normalizeToolCall(toolCall))
              .filter((toolCall): toolCall is ToolCall => toolCall !== null)
          : undefined,
        attachments: m.attachments as Message['attachments'],
        graphMessageId: m.message_id as string | undefined,
        queuedBatch: this.parseQueuedBatch(m.queued_batch),
        hidden: m.hidden === true ? true : undefined,
        contextSummary: (m.context_summary as string | undefined) || (m.contextSummary as string | undefined),
        messagesRemoved: (m.messages_removed as number | undefined) ?? (m.messagesRemoved as number | undefined),
        autoResumed: (m.auto_resumed as boolean | undefined) ?? (m.autoResumed as boolean | undefined),
        autonomousSource: m.autonomous_source as string | undefined,
        toolReloadInfo: m.tool_reload_info ? {
          tools: ((m.tool_reload_info as Record<string, unknown>).tools as string[]) || [],
          ttl: ((m.tool_reload_info as Record<string, unknown>).ttl as string) || '',
          ttlSeconds: ((m.tool_reload_info as Record<string, unknown>).ttl_seconds as number | null) ?? null,
          source: ((m.tool_reload_info as Record<string, unknown>).source as string) || undefined,
          skillName: ((m.tool_reload_info as Record<string, unknown>).skill_name as string | null) || undefined,
          reason: ((m.tool_reload_info as Record<string, unknown>).reason as string | null) || undefined,
          resumePrompt: ((m.tool_reload_info as Record<string, unknown>).resume_prompt as string) || undefined,
        } : undefined
      })
    );

    return {
      threadId,
      messages
    };
  }

  /**
   * What a client shows while no thread is open: what a new thread starts
   * with, the account's figures, and the questions a new thread asks. Null
   * from a backend older than the endpoint. Reading it creates nothing.
   */
  async getAccountOverview(): Promise<AccountOverview | null> {
    const response = await fetch(`${this.getBaseUrl()}/overview`, { headers: this.getHeaders() });
    if (response.status === 404) return null;
    if (!response.ok) throw new Error(`API error: ${response.status}`);
    return response.json();
  }

  async getThreadStatus(threadId: string): Promise<ThreadStatus> {
    const response = await fetch(
      `${this.getBaseUrl()}/threads/${encodeURIComponent(threadId)}/status`,
      {
        headers: this.getHeaders()
      }
    );

    if (!response.ok) {
      throw new Error(`API error: ${response.status}`);
    }

    const data = await response.json();
    const rawTurn = data.turn as Record<string, unknown> | null | undefined;
    return {
      threadId: data.thread_id as string,
      revision: (data.revision as string | null | undefined) ?? null,
      processing: Boolean(data.processing),
      turn: rawTurn
        ? {
            turnId: rawTurn.turn_id as string,
            state: rawTurn.state as 'live' | 'done' | 'error' | 'aborted',
            lastSeq: (rawTurn.last_seq as number) ?? 0,
            truncated: Boolean(rawTurn.truncated),
            userMessageId: (rawTurn.user_message_id as string | null | undefined) ?? null,
            holderKind:
              rawTurn.holder_kind === 'autonomous' ? 'autonomous' : 'user',
            sourceLabel: (rawTurn.source_label as string | null | undefined) ?? null,
            userMessageInternal: rawTurn.user_message_internal === true,
          }
        : null,
    };
  }

  /**
   * Look up per-model attachment caps for this thread. Used to drive the
   * InputBar's "X / Y images" counter and to short-circuit oversize uploads
   * before the user hits Send. Source of truth is the backend's
   * `get_attachment_limits(effective_model)`.
   */
  async getAttachmentLimits(threadId: string): Promise<AttachmentLimitsResponse> {
    const response = await fetch(
      `${this.getBaseUrl()}/threads/${encodeURIComponent(threadId)}/attachment_limits`,
      { headers: this.getHeaders() }
    );
    if (!response.ok) {
      throw new Error(`API error: ${response.status}`);
    }
    return response.json();
  }

  /**
   * Download a sandboxed thread attachment by its record id. Returns a Blob
   * the caller can hand to a `<a download>` link or pass to a Save dialog.
   * The server-side route is owner-scoped (404 on probes) and streams the
   * original file with its real Content-Type + Content-Disposition.
   */
  async downloadAttachment(threadId: string, attachmentId: string): Promise<{
    blob: Blob;
    filename: string;
    contentType: string;
  }> {
    const response = await fetch(
      `${this.getBaseUrl()}/threads/${encodeURIComponent(threadId)}/attachments/${encodeURIComponent(attachmentId)}/download`,
      { headers: this.getHeaders() }
    );

    if (!response.ok) {
      const text = await response.text();
      throw new Error(`Failed to download attachment: ${response.status} ${text}`);
    }

    const blob = await response.blob();
    const contentType = response.headers.get('content-type') || blob.type || 'application/octet-stream';
    const disposition = response.headers.get('content-disposition') || '';
    const filenameMatch = disposition.match(/filename=\"?([^\";]+)\"?/i);
    const filename = filenameMatch?.[1] || `attachment-${attachmentId}`;

    return { blob, filename, contentType };
  }

  /**
   * Ask the backend to stop the running turn (backlog #11 + #16).
   *
   * Returns the structured stop response: whether a turn was actually
   * stopping vs already idle, and any queued user prompts the backend
   * handed back instead of discarding (raw text, FIFO). Throws on
   * network/HTTP failure so the caller can fall back to its local
   * force-stop path.
   */
  async stopThread(threadId: string): Promise<StopThreadResult> {
    const response = await fetch(
      `${this.getBaseUrl()}/threads/${encodeURIComponent(threadId)}/stop`,
      {
        method: 'POST',
        headers: this.getHeaders()
      }
    );
    if (!response.ok) {
      throw new Error(`Failed to stop thread: ${response.status}`);
    }
    const body = (await response.json()) as {
      status?: string;
      holder?: string | null;
      held_seconds?: number;
      restored_prompts?: Array<{
        text?: string;
        source_label?: string;
        user_id?: string;
        enqueued_at?: number;
      }>;
    };
    return {
      status: body.status === 'stopping' ? 'stopping' : 'idle',
      holder: body.holder ?? null,
      heldSeconds: body.held_seconds ?? 0,
      restoredPrompts: (body.restored_prompts ?? [])
        .map((p) => ({
          text: p.text ?? '',
          sourceLabel: p.source_label ?? '',
          userId: p.user_id ?? '',
          enqueuedAt: p.enqueued_at ?? 0
        }))
        .filter((p) => p.text.trim().length > 0)
    };
  }

  async getThreadContextStats(threadId: string): Promise<ContextStats | null> {
    try {
      const response = await fetch(
        `${this.getBaseUrl()}/threads/${threadId}/context`,
        { headers: this.getHeaders() }
      );

      if (!response.ok) return null;

      const data = await response.json();
      if (!data || typeof data !== 'object') return null;
      return contextStatsFromWire(data as Record<string, unknown>);
    } catch {
      return null;
    }
  }
}
