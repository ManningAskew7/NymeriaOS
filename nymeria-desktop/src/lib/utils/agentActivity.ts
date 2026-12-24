import type { AssistantActivityPhase, Message, MessageStep } from '$lib/types';

/** How long a call may be silent before "Processing" reads "Formulating". */
export const QUIET_TO_FORMULATING_MS = 1000;

type ToolStep = MessageStep & { type: 'tool_call' };

function inferPhaseFromSteps(message: Message): AssistantActivityPhase {
  const steps = message.steps || [];
  const toolSteps = steps.filter((step): step is ToolStep => step.type === 'tool_call');
  const latestStep = steps[steps.length - 1];

  if (toolSteps.some((step) => step.status === 'running')) return 'waiting';
  if (latestStep?.type === 'thinking') return 'thinking';
  if (latestStep?.type === 'response' || (!latestStep && message.content)) return 'typing';
  if (toolSteps.length > 0) return 'processing_results';
  return 'processing';
}

/**
 * The phase the activity line names, by the terminal clients' quiet rule.
 *
 * `quiet` means nothing has arrived for QUIET_TO_FORMULATING_MS. Only
 * "processing" gives way to it, and only on a call that does not reason: that
 * one may be writing a tool call a provider sends whole. A reasoning call
 * says when its thinking starts, so until then it is still processing.
 * "Thinking" holds however long it is quiet (Claude 5.6 sends its whole
 * summary at the end) and ends on evidence: `tool_call_delta`, a tool call,
 * reply text or the next model call.
 */
export function visibleActivityPhase(
  message: Message,
  { quiet, compacting }: { quiet: boolean; compacting: boolean }
): AssistantActivityPhase {
  // While the backend is compacting context, surface that explicitly instead
  // of the generic processing/formulating labels.
  if (compacting) return 'compacting';
  const phase = message.activityPhase || inferPhaseFromSteps(message);
  if (phase === 'processing' && quiet && !message.reasoningCall) return 'formulating';
  return phase;
}
