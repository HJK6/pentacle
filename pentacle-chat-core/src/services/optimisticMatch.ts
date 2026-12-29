import { hasChatVideo, sameChatVideo } from './chatVideo';
import type { OptimisticSendState, PentacleEvent } from '../types/pentacle';
import { normalizeSubmissionText, providerDisplayText } from './providerWrapper';

// Live reconcile window: a server USER echo arriving within this many ms of an
// optimistic send's created_at reconciles it. Mirrors the mobile store's and
// desktop controller's historical OPTIMISTIC_RECONCILE_WINDOW_MS.
export const OPTIMISTIC_RECONCILE_WINDOW_MS = 60_000;

/**
 * Parse a server event's wall-clock time (ms since epoch). Falls back to
 * Date.now() when the timestamp is missing/unparseable — byte-identical to the
 * `serverEventTime`/`eventTime` helpers previously triplicated across the
 * mobile store, desktop controller, and reducer.
 */
export function serverEventTime(event: PentacleEvent): number {
  const parsed = Date.parse(String(event.timestamp || ''));
  return Number.isFinite(parsed) ? parsed : Date.now();
}

export function parseServerEventTimeStrict(event: PentacleEvent): number | null {
  const parsed = Date.parse(String(event.timestamp || ''));
  return Number.isFinite(parsed) ? parsed : null;
}

type VideoSend = Pick<OptimisticSendState, 'stream_id' | 'optimistic_id' | 'attachments' | 'video_home' | 'session_generation'>;

/** A caption, request attempt or physical receipt never identifies a video send. */
export function matchesVideoEcho(send: VideoSend, event: PentacleEvent): boolean {
  return event.kind === 'USER' && !event.client_origin && send.stream_id === event.stream_id
    && !!send.optimistic_id && event.optimistic_id === send.optimistic_id
    && sameChatVideo(send.attachments, event.attachments)
    && (send.video_home ? event.message_id === send.optimistic_id
      : !!send.session_generation && event.session_generation === send.session_generation);
}

/**
 * Pure optimistic-send ↔ server-USER-echo matcher. Returns true when the given
 * server event is the daemon's echo of this optimistic send:
 *   - event.kind === 'USER' (case-insensitive)
 *   - NOT client_origin (i.e. a true server-origin echo, not our own visual row)
 *   - same stream_id
 *   - same display text under the daemon's submission normalization
 *   - |parseServerEventTimeStrict(event) - send.created_at| <= windowMs
 *
 * Status gating (queued/dispatched/acked/indeterminate/echoed) is the caller's
 * responsibility — call sites scan their optimisticSends map and apply it
 * before invoking this predicate. `windowMs` is passed explicitly so the live
 * reconcile path and the snapshot reconcile path can each supply their own
 * window constant while sharing one matcher.
 */
export function optimisticMatchesServerUser(
  send: Pick<OptimisticSendState, 'stream_id' | 'text' | 'created_at' | 'optimistic_id' | 'message_id' | 'session_generation' | 'video_home' | 'attachments'>,
  serverEvent: PentacleEvent,
  windowMs: number,
): boolean {
  if (String(serverEvent.kind || '').toUpperCase() !== 'USER') return false;
  if (serverEvent.client_origin === true) return false;
  if (serverEvent.stream_id !== send.stream_id) return false;
  if (hasChatVideo(send.attachments) || hasChatVideo(serverEvent.attachments)) return matchesVideoEcho(send, serverEvent);
  if (serverEvent.optimistic_id) return serverEvent.optimistic_id === send.optimistic_id;
  if (serverEvent.message_id && send.message_id) return serverEvent.message_id === send.message_id;
  if (normalizeSubmissionText(providerDisplayText(serverEvent)) !== normalizeSubmissionText(send.text)) return false;
  const parsedTime = parseServerEventTimeStrict(serverEvent);
  return parsedTime !== null && Math.abs(parsedTime - send.created_at) <= windowMs;
}

/**
 * Match one daemon USER echo that represents a FIFO batch of queued sends.
 * Codex's composite payload uses one LF between paragraphs.  The explicit
 * queue/status/order guards keep a retry, reordered batch, partial batch, or
 * already-addressed echo from settling an optimistic row accidentally.
 */
export function findMatchingCompositeQueuedOptimisticIds(
  event: Pick<PentacleEvent, 'kind' | 'text' | 'stream_id' | 'optimistic_id' | 'attachments'>,
  sends: Iterable<Pick<OptimisticSendState, 'optimistic_id' | 'stream_id' | 'text' | 'created_at' | 'queued_at' | 'status' | 'attachments'>>,
): string[] {
  if (String(event.kind || '').toUpperCase() !== 'USER' || event.optimistic_id || hasChatVideo(event.attachments)) return [];
  const queuedStatuses = new Set<OptimisticSendState['status']>([
    'queued', 'dispatched', 'acked', 'indeterminate', 'echoed', 'failed',
  ]);
  const queued = Array.from(sends)
    .filter((send) => send.stream_id === event.stream_id && send.queued_at !== undefined && queuedStatuses.has(send.status))
    .sort((left, right) => left.created_at - right.created_at);
  if (queued.length < 2 || queued.some(send => hasChatVideo(send.attachments))) return [];
  return queued.map((send) => send.text).join('\n') === String(event.text || '')
    ? queued.map((send) => send.optimistic_id)
    : [];
}
