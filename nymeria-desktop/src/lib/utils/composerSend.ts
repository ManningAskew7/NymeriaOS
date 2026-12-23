/**
 * Whether the composer may send what it holds.
 *
 * Shared byte-for-byte by desktop and mobile (drift gate EXACT_MATCH).
 */
import type { FileAttachment } from '$lib/types';

export interface ComposerState {
  text: string;
  files: readonly FileAttachment[];
  /** Turned off from outside. */
  disabled: boolean;
  /** A turn is running in the thread. */
  streaming: boolean;
  /** The thread's history is on its way. */
  loading: boolean;
}

export function canSendFrom({ text, files, disabled, streaming, loading }: ComposerState): boolean {
  if (disabled) return false;
  const hasText = text.trim().length > 0;
  // Into a running turn the message queues. Documents are sandboxed at
  // ingress and ride inside its text; an image cannot be queued
  // (PendingPrompt carries no image_url blocks).
  if (streaming) return hasText && !files.some((file) => file.type === 'image');
  // The transcript on its way would land over the message and its reply.
  return !loading && (hasText || files.length > 0);
}
