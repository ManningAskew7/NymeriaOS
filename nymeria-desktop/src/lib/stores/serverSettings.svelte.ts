import { api } from '$lib/services/api.svelte';
import { humanizeErrorText } from '$lib/services/api/humanizeError';
import { errorsStore } from './errors.svelte';
import { configStore, registerIdentityReloadHook } from './config.svelte';

// Exported for the store's tests only: each instance registers an identity
// reload hook for life, so the app uses the single `serverSettingsStore`.
export function createServerSettingsStore() {
  let provider = $state<string | null>(null);
  let providerRoute = $state<string | null>(null);
  // The main model's base URL, or null on the provider's own endpoint. Lets a
  // thread that inherits the provider tell a local server from the hosted one.
  let baseUrl = $state<string | null>(null);
  // The main model's OpenAI API surface, for a thread that inherits it.
  let openaiApiMode = $state<string | null>(null);
  let model = $state<string | null>(null);
  // The background model's effective ref (bare model on the main provider,
  // else provider:model), or null when no background model is set.
  let backgroundModelResolved = $state<string | null>(null);
  // The background model's base URL override, or null when it uses its
  // provider's normal endpoint. The quick-pick applies it with the model.
  let backgroundBaseUrl = $state<string | null>(null);
  // Default notepad budget a thread without its own override follows; the
  // thread Memory tab shows it as the inherited value.
  let threadMemoryCharLimit = $state<number | null>(null);
  let loading = $state(false);
  let loaded = $state(false);
  // Terminal states a failed load latches into, so the effects that keep
  // this store loaded stop re-running it (#381: a `user`-role account got
  // 87 x GET /settings -> 403 in six minutes, a toast each). A refusal is
  // silent: the endpoint is admin-gated by design, and a non-admin simply
  // has no server settings to show. `error` toasts once; a reconnect
  // (MainPanel), a settings save, or refresh() re-arms it.
  let latched403 = $state(false);
  let error = $state<string | null>(null);

  // A KNOWN non-admin identity never asks: GET /settings is admin-gated
  // (require_admin_user), so the request could only 403. Derived, not
  // latched, so a role promotion on the same account (the identity reload
  // hook fires on a scope change or a connection switch, not a role change)
  // un-settles the store and the load effects ask again.
  function knownNonAdmin(): boolean {
    const role = configStore.identity?.role;
    return !!role && role !== 'admin';
  }

  // Bumped by the reload hook; a load that started before it lands nowhere.
  let identityGeneration = 0;

  // Reset on every connection switch and account change. These are the
  // CONNECTED backend's global settings: a switch to another backend whose
  // owner shares this account id used to keep showing, and seeding the Model
  // tab's Background quick-pick from, the previous server's values (#242).
  // The values are dropped, not just flagged stale, so nothing can read the
  // old backend's model between the switch and the new load.
  registerIdentityReloadHook(() => {
    identityGeneration += 1;
    provider = null;
    providerRoute = null;
    baseUrl = null;
    openaiApiMode = null;
    model = null;
    backgroundModelResolved = null;
    backgroundBaseUrl = null;
    threadMemoryCharLimit = null;
    loaded = false;
    loading = false;
    latched403 = false;
    error = null;
  });

  return {
    get provider() { return provider; },
    get providerRoute() { return providerRoute; },
    get baseUrl() { return baseUrl; },
    get openaiApiMode() { return openaiApiMode; },
    get model() { return model; },
    get backgroundModelResolved() { return backgroundModelResolved; },
    get backgroundBaseUrl() { return backgroundBaseUrl; },
    get threadMemoryCharLimit() { return threadMemoryCharLimit; },
    get loading() { return loading; },
    get loaded() { return loaded; },
    get forbidden() { return latched403 || knownNonAdmin(); },
    get error() { return error; },
    /** Nothing left for the load effects to do: values, a latched refusal, or a latched failure. */
    get settled() { return loaded || this.forbidden || error !== null; },

    async load(): Promise<void> {
      if (loading || loaded || latched403 || error !== null || knownNonAdmin()) return;
      const requestGeneration = identityGeneration;
      loading = true;
      try {
        const settings = await api.getServerSettings();
        if (requestGeneration !== identityGeneration) return;
        provider = settings.llm_provider;
        providerRoute = settings.llm_provider_route;
        baseUrl = settings.llm_base_url || null;
        openaiApiMode = settings.openai_api_mode ?? null;
        model = settings.llm_model;
        backgroundModelResolved = settings.llm_background_model_resolved ?? null;
        backgroundBaseUrl = settings.llm_background_base_url || null;
        threadMemoryCharLimit = settings.thread_memory_char_limit ?? null;
        loaded = true;
        latched403 = false;
        error = null;
      } catch (e) {
        if (requestGeneration !== identityGeneration) return;
        if ((e as { status?: number } | null)?.status === 403) {
          // Not an admin (the identity was unknown or stale): expected, silent.
          latched403 = true;
          return;
        }
        console.error('Failed to load server settings:', e);
        const message = humanizeErrorText(e, { action: 'load', resource: 'server settings' });
        error = message;
        // No panel owns this load (it backs the model chip and inherited
        // provider defaults), so surface the failure through the toast layer,
        // once: the latch above stops the effects from re-running it.
        errorsStore.push({ kind: 'generic', message });
      } finally {
        if (requestGeneration === identityGeneration) loading = false;
      }
    },

    async refresh(): Promise<void> {
      loaded = false;
      latched403 = false;
      error = null;
      // `loading` is left alone: an in-flight load lands on its own and
      // load() refuses to race it.
      await this.load();
    }
  };
}

export const serverSettingsStore = createServerSettingsStore();
