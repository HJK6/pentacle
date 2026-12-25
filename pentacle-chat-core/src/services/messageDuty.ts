/** Who has an operator message that a thread lead answers, and how far it is. */
import type { PentacleMessageDutyState, PentacleStreamState } from '../types/pentacle';
import type { ThreadOrigin } from './threadOrigins';

export const MESSAGE_DUTY_LABELS: Readonly<Record<PentacleMessageDutyState, string>> = {
  waiting: 'Waiting', working: 'Working', acknowledged: 'Acknowledged', answered: 'Answered',
};

/** A null state means the message returned to the desk. */
export function decodeMessageDuty(value: unknown): { state: PentacleMessageDutyState | null; revision: number } | undefined {
  if (typeof value !== 'object' || value === null) return undefined;
  const { state, revision } = value as Record<string, unknown>;
  if (!Number.isSafeInteger(revision) || (revision as number) < 1) return undefined;
  return state === null || (typeof state === 'string' && Object.hasOwn(MESSAGE_DUTY_LABELS, state))
    ? { state: state as PentacleMessageDutyState | null, revision: revision as number } : undefined;
}

/**
 * The state to show on a message: the higher revision of what an accepted
 * history read carried and what was pushed. Without the accepted origin, or for
 * another thread than the one the message is labelled with, nothing shows.
 */
export function resolveMessageDuty(
  duties: PentacleStreamState['messageDuties'],
  streamId: string,
  messageId: string | null | undefined,
  origin: ThreadOrigin | undefined,
): { threadId: string; state: PentacleMessageDutyState } | undefined {
  if (origin?.direction !== 'for' || origin.threadIds.length !== 1) return undefined;
  const threadId = origin.threadIds[0]!;
  const pushed = messageId ? duties?.[streamId]?.[messageId] : undefined;
  const best = pushed && pushed.revision >= (origin.duty?.revision ?? 0) ? pushed
    : origin.duty && { threadId, ...origin.duty };
  return best?.state && best.threadId === threadId ? { threadId, state: best.state } : undefined;
}

/** Apply a `message.duty` frame. It is not a chat event and asks for no history read. */
export function applyPentacleMessageDuty(
  state: PentacleStreamState,
  frame: { readonly [key: string]: unknown },
): PentacleStreamState {
  const { stream_id: streamId, message_id: messageId } = frame;
  const duty = decodeMessageDuty(frame.duty);
  const threadId = (frame.duty as { thread_id?: unknown } | null | undefined)?.thread_id;
  if (typeof streamId !== 'string' || !streamId || typeof messageId !== 'string' || !messageId ||
      !duty || typeof threadId !== 'string' || !threadId) return state;
  const held = state.messageDuties?.[streamId];
  if ((held?.[messageId]?.revision ?? 0) >= duty.revision) return state;
  return {
    ...state,
    messageDuties: { ...state.messageDuties, [streamId]: { ...held, [messageId]: { threadId, ...duty } } },
  };
}
