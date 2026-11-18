/**
 * Holds the in-flight credential prompt (if any). The autonomous SSE handler
 * sets the active prompt on the `auth_prompt` event and clears it on
 * `auth_prompt_resolved` / `auth_prompt_cancelled`. The AuthPromptModal
 * component subscribes here.
 *
 * Only one prompt can be active at a time — if a second `auth_prompt`
 * arrives while one is open, it replaces the first (the agent should not
 * be calling request_credential twice concurrently, so this is mostly a
 * defensive guard).
 */

import type { AuthPromptEvent } from '$lib/types';
import { registerIdentityReloadHook } from './config.svelte';

interface AuthPromptState {
  active: AuthPromptEvent | null;
}

const state = $state<AuthPromptState>({ active: null });

// A credential prompt belongs to the backend whose agent opened it: close
// it on any identity change rather than submit a secret for the previous
// backend's prompt to the new one (#242). Closing is never a decline: the
// request stays open on its own backend (`closeActive` on a connection
// switch does the same, before the repoint).
registerIdentityReloadHook(() => {
  state.active = null;
});

export const authPromptStore = {
  get active(): AuthPromptEvent | null {
    return state.active;
  },

  open(event: AuthPromptEvent): void {
    state.active = event;
  },

  /** Clear the active prompt iff it matches `promptId` (no-op otherwise).
   * Use this for resolved/cancelled SSE events so we don't accidentally
   * close a newer prompt that replaced an older one. */
  clearById(promptId: string): void {
    if (state.active?.prompt_id === promptId) {
      state.active = null;
    }
  },

  resolveById(promptId: string, result: {
    ok: boolean;
    status: string;
    message?: string | null;
    credentialId?: string | null;
  }): void {
    if (state.active?.prompt_id === promptId) {
      if (state.active.mode !== 'oauth' && state.active.mode !== 'oauth_device') {
        state.active = null;
        return;
      }
      state.active = {
        ...state.active,
        resolution_ok: result.ok,
        resolution_status: result.status,
        resolution_message: result.message ?? null,
        resolved_credential_id: result.credentialId ?? null,
      };
    }
  },

  /**
   * A connection switch is about to repoint the api client: close the modal
   * and leave the request alone. Switching backends is not a refusal, so the
   * request stays open on the backend whose agent asked (the user returns to
   * it there with `/auth`) and that agent is not woken with a decline. Called
   * by `applyConnection` before the repoint.
   */
  closeActive(): void {
    state.active = null;
  },

  /** Unconditional clear — used by the modal when the user dismisses. */
  clear(): void {
    state.active = null;
  },
};
