// Which client this app is. Slash commands send it as `surface` and prompts as
// `client`, which the agent reads on its trigger line (`| Client: Desktop`).
export type CommandSurface = 'desktop' | 'mobile' | 'cli' | 'discord' | 'telegram' | 'slack' | 'whatsapp' | 'teams' | 'twitch' | 'api' | 'agent';
type CommandWindow = Window & {
  __TAURI__?: unknown;
  __TAURI_INTERNALS__?: unknown;
  Capacitor?: unknown;
};

export function defaultCommandSurface(): CommandSurface {
  if (typeof window === 'undefined') return 'desktop';
  const platformWindow = window as CommandWindow;
  if (platformWindow.Capacitor) return 'mobile';
  return 'desktop';
}
