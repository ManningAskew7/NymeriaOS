import { describe, expect, it } from 'vitest';
import { canSendFrom, type ComposerState } from './composerSend';
import type { FileAttachment } from '$lib/types';

// Shared byte-for-byte by desktop and mobile (drift gate EXACT_MATCH).

const image = { type: 'image' } as FileAttachment;
const doc = { type: 'document' } as FileAttachment;

const send = (state: Partial<ComposerState>) =>
  canSendFrom({ text: 'hello', files: [], disabled: false, streaming: false, loading: false, ...state });

describe('what the composer may send', () => {
  it.each<[string, Partial<ComposerState>, boolean]>([
    ['a message', {}, true],
    ['nothing', { text: '  ' }, false],
    ['a file on its own', { text: '', files: [image] }, true],
    ['a message to a thread that is still loading', { loading: true }, false],
    ['a file to a thread that is still loading', { files: [doc], loading: true }, false],
    ['a message into a running turn', { streaming: true }, true],
    ['a document with it', { streaming: true, files: [doc] }, true],
    ['a document alone into a running turn', { streaming: true, text: '', files: [doc] }, false],
    ['an image into a running turn', { streaming: true, files: [image] }, false],
    ['anything while it is turned off', { disabled: true }, false],
    ['anything into a running turn while it is turned off', { disabled: true, streaming: true }, false],
  ])('%s', (_name, state, allowed) => {
    expect(send(state)).toBe(allowed);
  });
});
