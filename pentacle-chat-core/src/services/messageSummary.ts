/** The agent's short summary of one operator message. Plain text, one point per line. */
import type { PentacleMessageSummary, PentacleStreamState } from '../types/pentacle';

export function decodeMessageSummary(value: unknown): PentacleMessageSummary | undefined {
  if (typeof value !== 'object' || value === null) return undefined;
  const { text, revision } = value as Record<string, unknown>;
  return typeof text === 'string' && text.trim() && Number.isSafeInteger(revision) && (revision as number) >= 1
    ? { text, revision: revision as number } : undefined;
}

/**
 * The summary to show for a message: the higher revision of what a history read
 * carried and what was pushed under any of the message's identifiers.
 */
export function resolveMessageSummary(
  summaries: PentacleStreamState['messageSummaries'],
  streamId: string | undefined,
  ids: readonly (string | null | undefined)[],
  carried: unknown,
): PentacleMessageSummary | undefined {
  let best = decodeMessageSummary(carried);
  const pushed = streamId ? summaries?.[streamId] : undefined;
  for (const id of ids) {
    const next = id ? pushed?.[id] : undefined;
    if (next && (!best || next.revision > best.revision)) best = next;
  }
  return best;
}

/** Apply a `message.summary` frame. It is not a chat event and never enters the transcript. */
export function applyPentacleMessageSummary(
  state: PentacleStreamState,
  frame: { readonly [key: string]: unknown },
): PentacleStreamState {
  const { stream_id: streamId, message_id: messageId } = frame;
  const summary = decodeMessageSummary(frame.summary);
  if (typeof streamId !== 'string' || !streamId || typeof messageId !== 'string' || !messageId || !summary) return state;
  const held = state.messageSummaries?.[streamId];
  if ((held?.[messageId]?.revision ?? 0) >= summary.revision) return state;
  return {
    ...state,
    messageSummaries: { ...state.messageSummaries, [streamId]: { ...held, [messageId]: summary } },
  };
}
