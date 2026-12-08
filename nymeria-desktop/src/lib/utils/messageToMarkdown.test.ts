import { describe, expect, it } from 'vitest';
import type { Message } from '$lib/types';
import { messageToMarkdown } from './messageToMarkdown';

function assistant(steps: Message['steps']): Message {
  return {
    id: 'm1',
    role: 'assistant',
    content: 'Done.',
    timestamp: new Date('2026-12-08T12:00:00Z'),
    status: 'complete',
    steps,
  };
}

describe('messageToMarkdown: progress updates', () => {
  const message = assistant([
    { type: 'thinking', content: 'Plan the search.' },
    { type: 'thinking', content: 'Checking the ticket.', update: true },
    { type: 'tool_call', id: 'tc-1', name: 'lookup', arguments: {} },
    { type: 'response', content: 'Done.' },
  ]);

  it('copies an update as labelled text, not as quoted thinking', () => {
    const sections = messageToMarkdown(message).split('\n\n---\n\n');
    expect(sections).toEqual([
      '> *Thinking:*\n> Plan the search.',
      '*Update (summary):*\nChecking the ticket.',
      '### Tool: lookup',
      'Done.',
    ]);
  });
});
