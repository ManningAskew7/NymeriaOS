import { readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';

// The API layer turns each SSE frame into a typed stream event and the chat
// panel's switch decides what the user sees. An event the layer emits but the
// switch has no case for is dropped without a trace: that is how files an
// agent shared mid-turn (`workspace_artifact`) stayed invisible on mobile
// until a history reload (#675). This reads both sources and holds them
// together.

const root = path.resolve(__dirname, '../../');
const apiSource = readFileSync(path.join(root, 'services/api/chat.ts'), 'utf-8');
const panelSource = readFileSync(path.join(root, 'components/layout/ChatPanel.svelte'), 'utf-8');

// Consumed inside the API layer itself (turn identity, replay and queue
// bookkeeping); the panel never needs to render them.
const TRANSPORT_ONLY = ['prompt_queued', 'turn_attach', 'turn_replay_gap', 'turn_started'];

function emittedEventTypes(): string[] {
  return [...new Set([...apiSource.matchAll(/type: '([a-z_]+)',\s*\n\s*data/g)].map((m) => m[1]))];
}

function handledEventTypes(): Set<string> {
  return new Set([...panelSource.matchAll(/case '([a-z_]+)'/g)].map((m) => m[1]));
}

describe('chat panel stream events', () => {
  it('finds the event types on both sides (the parse itself still works)', () => {
    expect(emittedEventTypes().length).toBeGreaterThan(20);
    expect(emittedEventTypes()).toContain('workspace_artifact');
    expect(handledEventTypes().size).toBeGreaterThan(20);
  });

  it('handles every event the API layer emits', () => {
    const handled = handledEventTypes();
    const dropped = emittedEventTypes().filter(
      (type) => !handled.has(type) && !TRANSPORT_ONLY.includes(type)
    );
    expect(dropped).toEqual([]);
  });

  it('attaches a shared file to its tool call as it arrives', () => {
    const start = panelSource.indexOf("case 'workspace_artifact'");
    expect(start).toBeGreaterThan(-1);
    const body = panelSource.slice(start, panelSource.indexOf('break;', start));
    expect(body).toContain('chatStore.addToolCallArtifacts(data.toolCallId, [data.artifact])');
  });
});
