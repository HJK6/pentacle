import type { PentacleEvent, PentacleMessageDutyState } from '../types/pentacle';
import { decodeMessageDuty } from './messageDuty';

type Source = { streamId: string; messageId: string; daemonSeq: number };

export type ThreadOrigin =
  | { direction: 'for'; threadIds: readonly string[]; sentThreadIds?: readonly string[];
      duty?: { state: PentacleMessageDutyState | null; revision: number } }
  | ({ direction: 'from'; threadId: string; title?: string; colorKey?: string } & (
      | { handover: true; parent?: Source & { preview?: string } }
      | { handover?: never; parent?: Source & { preview: string } }
    ));

// Only the authorized origin reducer sets this key. A raw wire event, restored
// JSON or optimistic row alone cannot grant a label or quote.
export const acceptedOrigin = Symbol('acceptedThreadOrigin');
export type OriginEvent = PentacleEvent & { [acceptedOrigin]?: ThreadOrigin };

const validId = (id: unknown): id is string => typeof id === 'string' && /^thr-[0-9a-f]{32}$/.test(id);
const object = (value: unknown): value is Record<string, unknown> =>
  !!value && typeof value === 'object' && !Array.isArray(value);

export function decodeThreadOrigin(event: PentacleEvent): ThreadOrigin | undefined {
  const origin = event.raw?.thread_origin;
  if (event.client_origin || event.raw?.assistant_composite !== true || !object(origin) ||
      !event.stream_id || !event.message_id || !Number.isSafeInteger(event.daemon_seq) || event.daemon_seq < 0) return;
  if (event.kind === 'USER' && origin.direction === 'for') {
    const ids = origin.thread_ids === undefined ? [origin.thread_id] : origin.thread_ids;
    if (!Array.isArray(ids) || !ids.length || !ids.every(validId) || new Set(ids).size !== ids.length ||
        (origin.thread_id !== undefined && (ids.length !== 1 || origin.thread_id !== ids[0]))) return;
    const duty = ids.length === 1 ? decodeMessageDuty(origin.duty) : undefined;
    const sent = origin.sent_thread_ids;
    const confirmed = Array.isArray(sent) && sent.length <= 2 && new Set(sent).size === sent.length &&
      sent.every(id => ids.includes(id));
    return { direction: 'for', threadIds: [...ids], ...(confirmed && { sentThreadIds: [...sent] }),
      ...(duty && { duty }) };
  }
  if (event.kind !== 'ASSIST_TEXT' || origin.direction !== 'from' ||
      !validId(origin.thread_id) || origin.thread_ids !== undefined) return;
  // A title is display evidence on a proven publication, never a reply grant.
  const title = origin.title;
  const colorKey = origin.color_key;
  const label = { direction: 'from' as const, threadId: origin.thread_id,
    ...(origin.handover === true && { handover: true as const }),
    ...(typeof colorKey === 'string' && /^[a-zA-Z0-9_-]{1,64}$/.test(colorKey) && { colorKey }),
    ...(typeof title === 'string' && title.trim() && !/[\u0000-\u001f\u007f-\u009f\u2028\u2029]/.test(title) && { title }) };
  const p = origin.parent;
  const replies = event.reply_to_message_ids ?? event.raw.reply_to_message_ids;
  if (!object(p) || p.stream_id !== event.stream_id || !event.reply_to_message_id ||
      p.message_id !== event.reply_to_message_id ||
      (replies !== undefined && (!Array.isArray(replies) || replies.length !== 1 || replies[0] !== p.message_id)) ||
      typeof p.daemon_seq !== 'number' || !Number.isSafeInteger(p.daemon_seq) || p.daemon_seq < 0 ||
      p.daemon_seq >= event.daemon_seq) return label;
  const source = { streamId: p.stream_id, messageId: p.message_id, daemonSeq: p.daemon_seq };
  if (label.handover && !('preview' in p)) return { ...label, handover: true, parent: source };
  if (typeof p.preview !== 'string' || !p.preview.trim() ||
      /[\r\n\u2028\u2029]/.test(p.preview) || Array.from(p.preview).length > 160) return label;
  return { ...label, parent: { ...source, preview: p.preview } };
}
