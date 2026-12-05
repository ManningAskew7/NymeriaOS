/**
 * Centered chat layout (Settings > Appearance, "Centered"): the transcript is
 * one reading column and a user turn is a compact block on its right edge.
 *
 * The layout itself is CSS keyed on `html[data-chat-bubbles="off"]` (the
 * preference lives in `chatBubbles.ts`). This module holds the one decision
 * CSS cannot make: whether a prompt is long enough to fold.
 */

/** A prompt with more lines than this folds behind "Show more". */
export const PROMPT_FOLD_LINES = 8;
/** A prompt with more characters than this folds, however few its lines. */
export const PROMPT_FOLD_CHARS = 700;

/**
 * Whether a user prompt renders folded in the centered layout.
 *
 * Decided from the text, not from a DOM measurement, so the fold is known
 * before first paint and does not flicker as the pane resizes. The limits sit
 * above the folded height (six lines; a full-width line of a prompt is about
 * 80 characters), so "Show more" reveals a couple of lines at least, not a
 * single orphan.
 */
export function shouldFoldPrompt(text: string | null | undefined): boolean {
  if (!text) return false;
  if (text.length > PROMPT_FOLD_CHARS) return true;
  let lines = 1;
  for (let i = text.indexOf('\n'); i !== -1; i = text.indexOf('\n', i + 1)) {
    lines += 1;
    if (lines > PROMPT_FOLD_LINES) return true;
  }
  return false;
}
