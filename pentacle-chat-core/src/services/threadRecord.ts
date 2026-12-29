/** Thread-owned messages. An agent or a delivery attempt never identifies a submission. */
import { chatVideoAttachment, hasChatVideo } from './chatVideo.ts';
import type { ChatAttachment } from '../types/pentacle';
import type { ThreadShow } from './threadTimeline';

type Identity = { readonly thread_id: string; readonly request_id: string };
export type ClosedDecision = { readonly expected_revision: string } &
  ({readonly route: 'reopen' | 'new'; readonly destination_id?: never} |
   {readonly route: 'existing'; readonly destination_id: string});
type ThreadImage = {readonly key: string; readonly mime: string; readonly bytes?: number; readonly width?: number; readonly height?: number};
export type ThreadMedia = {readonly attachments?: readonly ChatAttachment[]; readonly operator_video_target?: string; readonly voice?: {readonly duration_s: number}};

export function threadMedia({attachments, voice, operator_video_target}: ThreadMedia = {}): ThreadMedia {
  if (hasChatVideo(attachments) || operator_video_target !== undefined) {
    const video = attachments?.length === 1 && chatVideoAttachment(attachments[0]);
    if (!video || voice !== undefined || !valid(operator_video_target)) throw new TypeError('Invalid thread video');
    Object.freeze(video.still);
    return { attachments: Object.freeze([Object.freeze(video)]), operator_video_target };
  }
  if (voice !== undefined) {
    const duration_s = voice?.duration_s;
    if (attachments !== undefined || !Number.isFinite(duration_s) || duration_s < 0.001 || duration_s > 600)
      throw new TypeError('Invalid voice message');
    return {voice: Object.freeze({duration_s})};
  }
  if (attachments === undefined) return {};
  if (!Array.isArray(attachments) || !attachments.length || attachments.length > 5) throw new TypeError('Invalid images');
  return {attachments: Object.freeze(attachments.map(({key, mime, width, height, bytes}: ThreadImage) => {
    if (typeof key !== 'string' || !/^[a-f0-9]{64}$/.test(key) || !['image/jpeg', 'image/png'].includes(mime)
      || [width, height, bytes].some(n => n !== undefined && (!Number.isSafeInteger(n) || n <= 0))
      || (bytes !== undefined && bytes > 25 * 1024 * 1024)) throw new TypeError('Invalid image');
    return Object.freeze({key, mime, ...(width && {width}), ...(height && {height}), ...(bytes && {bytes})});
  }))};
}

// Callers supply only a fresh, scoped show. The opaque value pins the
// assignment across upload and retry. The service still checks access.
export function threadVideoTarget(show: Partial<ThreadShow> | null | undefined, threadId: string): string | undefined {
  return show?.type === 'thread_ledger.thread.show.ok' && valid(threadId) && show.thread_id === threadId
    && show.canonical_thread_id === threadId && show.merged_into === null && show.state === 'open'
    && show.append_protocol === 'composite_v2' && show.media_protocol === 'thread_media_v1'
    && valid(show.operator_video_target) ? show.operator_video_target : undefined;
}

export function acceptsThreadMedia(request: ThreadMedia & { thread_id?: string }, source?: Partial<ThreadShow> | null) {
  if (hasChatVideo(request.attachments) || request.operator_video_target !== undefined) {
    return valid(request.thread_id) && valid(request.operator_video_target)
      && threadVideoTarget(source, request.thread_id) === request.operator_video_target;
  }
  return (!request.attachments && !request.voice) || source?.media_protocol === 'thread_media_v1';
}

type Submission = Identity & ThreadMedia & { readonly input: string; readonly closed_decision?: ClosedDecision };
type Receipt = { readonly state: 'saved' | 'answered' | 'dropped'; readonly dispatch_id: string; readonly destination_thread_id?: string };
export type ThreadRecordResult = Receipt | { readonly state: 'unknown' };

const append = 'thread_ledger.thread.append.v2';
const lookup = 'thread_ledger.thread.append.status.v2';
const valid = (value: unknown): value is string => typeof value === 'string' && value.trim().length > 0;

export function canWriteThreadRecord(show: ThreadShow | null, selected: string, fresh: boolean): boolean {
  return fresh === true && valid(selected) && show?.thread_id === selected
    && show.canonical_thread_id === selected && show.merged_into === null
    && (show.state === 'open' || show.state === 'parked') && show.append_protocol === 'composite_v2';
}

export function closedRevision(show: ThreadShow | null, id: string): string | undefined {
  const row = show as (ThreadShow & {closed_protocol?: string; revision?: string}) | null;
  return row?.closed_protocol === 'composite_v2' && row.state === 'finished' && row.thread_id === id
    && row.canonical_thread_id === id && row.merged_into === null && valid(row.revision) ? row.revision : undefined;
}

const chosen = (decision?: ClosedDecision) => decision?.route === 'new' || decision?.route === 'existing';

/** A message sent in a finished thread continues it. An older saved choice keeps its own destination. */
export function closedDecision(show: ThreadShow | null, id: string, saved?: ClosedDecision): ClosedDecision | undefined {
  const revision = closedRevision(show, id);
  if (saved && chosen(saved)) return revision === undefined ? saved : {...saved, expected_revision: revision};
  return revision === undefined ? undefined : {route: 'reopen', expected_revision: revision};
}

export function validDecision(value: unknown, source: string): value is ClosedDecision {
  if (!value || typeof value !== 'object') return false;
  const d = value as ClosedDecision;
  return valid(d.expected_revision) && (d.route === 'existing'
    ? valid(d.destination_id) && d.destination_id !== source && Object.keys(d).length === 3
    : (d.route === 'new' || d.route === 'reopen') && Object.keys(d).length === 2);
}

export function matchesRecordTarget(show: ThreadShow | null, id: string, fresh: boolean, decision?: ClosedDecision) {
  return decision === undefined ? canWriteThreadRecord(show, id, fresh)
    : fresh && validDecision(decision, id) && closedRevision(show, id) === decision.expected_revision;
}

export function threadRecordAppend(request: Submission) {
  const {thread_id, request_id, input, closed_decision} = request;
  const media = threadMedia(request);
  const caption = typeof input === 'string' && media.attachments && (input === '' || media.operator_video_target);
  if (!valid(thread_id) || !valid(request_id) || !(valid(input) || caption)) throw new TypeError('Invalid thread submission');
  if (closed_decision !== undefined && (media.operator_video_target || !validDecision(closed_decision, thread_id))) throw new TypeError('Invalid destination');
  return {type: append, thread_id, request_id, input, ...media,
    ...(closed_decision ? {closed_decision: Object.freeze({...closed_decision})} : {})} as const;
}

export function threadRecordLookup({thread_id, request_id}: Identity, readId: string) {
  if (!valid(thread_id) || !valid(request_id) || !valid(readId) || readId === request_id)
    throw new TypeError('A status lookup requires a separate request ID');
  return {type: lookup, thread_id, request_id: readId, original_request_id: request_id} as const;
}

type Request = ReturnType<typeof threadRecordAppend> | ReturnType<typeof threadRecordLookup>;

/** Match the outstanding RPC in its original account. A miss never clears a confirmed save. */
export function decodeThreadRecord(value: unknown, request: Request, expectedDispatchId?: string,
  choice = request.type === append ? request.closed_decision : undefined): ThreadRecordResult | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const row = value as Record<string, unknown>;
  if (row.type !== request.type + '.ok' || row.thread_id !== request.thread_id
      || row.request_id !== request.request_id) return null;
  if (request.type === lookup) {
    if (row.original_request_id !== request.original_request_id) return null;
    if (row.state === 'unknown' && expectedDispatchId === undefined && !('dispatch_id' in row) && !('destination_thread_id' in row))
      return {state: 'unknown'};
  } else if ('original_request_id' in row) return null;
  if (!valid(row.dispatch_id) || (expectedDispatchId !== undefined && row.dispatch_id !== expectedDispatchId)
      || (row.state !== 'saved' && row.state !== 'answered' && row.state !== 'dropped')) return null;
  if (choice) {
    const target = row.destination_thread_id;
    if (!valid(target) || (choice.route === 'existing' && target !== choice.destination_id)
        || (choice.route === 'reopen') !== (target === request.thread_id)) return null;
    return {state: row.state, dispatch_id: row.dispatch_id, destination_thread_id: target};
  }
  return 'destination_thread_id' in row ? null : {state: row.state, dispatch_id: row.dispatch_id};
}

/** Only local evidence that no write was submitted can enable Retry. */
export function threadRecordPresentation(state: 'draft' | 'not_submitted' | ThreadRecordResult['state']) {
  switch (state) {
    case 'draft': return {state: 'draft', working: false, retry: false} as const;
    case 'not_submitted': return {state: 'failed', working: false, retry: true} as const;
    case 'unknown': return {state: 'sending', working: false, retry: false} as const;
    default: return {state: 'sent', working: state === 'saved', retry: false} as const;
  }
}

const cursor = (key: unknown): key is number => typeof key === 'number' && Number.isSafeInteger(key) && key > 0;

export function threadPendingLookup(threadId: string, readId: string, afterKey?: number) {
  if (!valid(threadId) || !valid(readId) || (afterKey !== undefined && !cursor(afterKey)))
    throw new TypeError('Invalid pending thread lookup');
  return {type: 'thread_ledger.thread.pending.v2', thread_id: threadId, request_id: readId,
    ...(afterKey === undefined ? {} : {after_key: afterKey})} as const;
}

type Pending = Identity & { readonly state: 'saved'; readonly dispatch_id: string };

/** Pending requests may predate the visible history page on a fresh client. */
export function decodeThreadPending(value: unknown, read: ReturnType<typeof threadPendingLookup>) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const page = value as Record<string, unknown>;
  if (page.type !== read.type + '.ok' || page.thread_id !== read.thread_id || page.request_id !== read.request_id
      || !Array.isArray(page.pending) || page.pending.length > 100) return null;
  const next = page.next_key;
  if (next !== null && (!cursor(next) || next <= (read.after_key ?? 0))) return null;
  const ids = new Set<string>();
  const pending: Pending[] = [];
  for (const item of page.pending) {
    if (item?.state !== 'saved' || item.thread_id !== read.thread_id || !valid(item.request_id)
        || !valid(item.dispatch_id) || ids.has(item.request_id)) return null;
    ids.add(item.request_id);
    pending.push({thread_id:read.thread_id, request_id:item.request_id, state:'saved', dispatch_id:item.dispatch_id});
  }
  return {pending, next_key: next};
}

// Account-local and short-lived. Only a correlated V2 miss can advance this
// clock. A transport failure or missing capability never grants a write.
export function createThreadReplayBackoff() {
  const misses = new Map<string, { due: number; delay: number }>();
  let nextWrite = 0; // Pace a cold backlog even when several IDs become due together.
  return (id: string, missing: boolean) => {
    if (!missing) { misses.delete(id); return false; }
    const now = Date.now(), previous = misses.get(id);
    if (previous && (now < previous.due || now < nextWrite)) return false;
    const delay = previous ? Math.min(60_000, previous.delay * 2) : 5000;
    misses.set(id, {due: now + delay, delay});
    if (previous) nextWrite = now + 5000;
    return !!previous;
  };
}

/** One public opening per blank composer. Until the receipt arrives there is no thread ID. */
type OpeningSource = {linked_from?: string};
const validSource = (id: unknown) => id === undefined || (typeof id === 'string' && /^thr-[0-9a-f]{32}$/.test(id));
function sourceRef(id?: string): OpeningSource {
  if (!validSource(id)) throw new TypeError('Invalid source thread');
  return id ? {linked_from: id} : {};
}
export type ThreadOpening = OpeningSource & {
  draft: string;
  resumedMedia?: ThreadMedia;
  refused?: (OpeningSource & ThreadMedia & { request_id: string; input: string })[];
  pending?: OpeningSource & ThreadMedia & { request_id: string; input: string; state: 'sending' | 'failed' };
};
export type OpeningChange = (previous: ThreadOpening) => ThreadOpening;
export function validThreadOpening(value: unknown): value is ThreadOpening {
  const row = value as ThreadOpening;
  return typeof row?.draft === 'string' && validSource(row.linked_from) &&
    (row.refused === undefined || (Array.isArray(row.refused) && row.refused.every(r => valid(r?.request_id) && (valid(r.input) || (r.input === '' && !!r.attachments?.length)) && validSource(r.linked_from)))) &&
    (row.pending === undefined ||
    (valid(row.pending?.request_id) && (valid(row.pending.input) || (row.pending.input === '' && !!row.pending.attachments?.length)) && validSource(row.pending.linked_from) &&
      (row.pending.state === 'sending' || row.pending.state === 'failed')));
}

function openingInput(request_id: string, input: string, source?: string, request?: ThreadMedia) {
  const media = threadMedia(request);
  if (media.operator_video_target || !valid(request_id) || !(valid(input) || (input === '' && media.attachments))) throw new TypeError('Invalid first message');
  return {request_id, input, ...sourceRef(source), ...media};
}
export function startMessage(request_id: string, input: string, source?: string, media?: ThreadMedia) {
  return {type: 'thread_ledger.thread.start.v2', ...openingInput(request_id, input, source, media)} as const;
}
export function startLookup(original_request_id: string, request_id: string) {
  if (!valid(original_request_id) || !valid(request_id) || request_id === original_request_id)
    throw new TypeError('Invalid opening lookup');
  return {type: 'thread_ledger.thread.start.status.v2', request_id, original_request_id} as const;
}
type OpeningFrame = ReturnType<typeof startMessage> | ReturnType<typeof startLookup>;

/** Only a correlated rejection of the initial write is proof of non-admission. */
export function openingRefusal(value: unknown, id: string) {
  const r = value as Record<string, unknown>;
  if (r?.type !== 'thread_ledger.thread.start.v2.error' || r.request_id !== id || !valid(id)
    || 'thread_id' in r || 'dispatch_id' in r || 'original_request_id' in r
    || typeof r.error_code !== 'string' || !['thread_append_v2_disabled', 'thread_disabled',
      'thread_message_too_large', 'thread_message_invalid', 'thread_title_invalid',
      'thread_public_append_unauthorized', 'thread_ledger_unauthorized',
      'thread_media_invalid', 'attachment_invalid', 'attachment_missing', 'attachment_fetch_failed'].includes(r.error_code)) return null;
  return {type: r.type, request_id: id, error_code: r.error_code};
}

export function createThreadOpening(options: {
  update: (change: OpeningChange) => Promise<ThreadOpening>;
  nextId: () => string;
  online: () => boolean;
  transport: (frame: OpeningFrame) => Promise<unknown>;
}) {
  const {update, nextId, online, transport} = options;
  const replayDue = createThreadReplayBackoff();
  const load = () => update(previous => previous);
  const edit = (draft: string, images?: ThreadMedia['attachments']) => update(({resumedMedia, ...previous}) => {
    const attachments = images ?? resumedMedia?.attachments;
    return {...previous, draft, ...(attachments?.length && {resumedMedia: threadMedia({attachments})})};
  });
  const setSource = (id?: string) => update(({linked_from, ...previous}) => {
    if (previous.pending || (id && previous.draft && linked_from !== id)) throw new Error('First message changed');
    return {...previous, ...sourceRef(id)};
  });
  const resume = (id: string) => update(previous => {
    const item = previous.refused?.find(r => r.request_id === id);
    if (!item || previous.draft || previous.pending || previous.linked_from) throw new Error('First message changed');
    return {draft: item.input, ...((item.attachments || item.voice) && {resumedMedia: threadMedia(item)}), ...sourceRef(item.linked_from), refused: previous.refused?.filter(r => r.request_id !== id)};
  });
  async function submit(input: string, retryId?: string, onConsumed?: (saved: ThreadOpening) => void, source?: string, media?: ThreadMedia): Promise<{saved: ThreadOpening; threadId?: string}> {
    const request_id = retryId ?? nextId();
    const saved = await update(previous => {
      const {draft, pending, linked_from, resumedMedia, ...other} = previous;
      if (retryId ? pending?.request_id !== retryId || pending.state !== 'failed' || pending.input !== input
        : !!pending || (draft !== input && !media?.voice) || linked_from !== source) throw new Error('First message changed');
      const link = retryId ? pending?.linked_from : linked_from;
      return {...other, draft: retryId || media?.voice ? draft : '', pending: {...openingInput(request_id, input, link, retryId ? pending : media ?? (resumedMedia?.voice ? resumedMedia : undefined)),
        state: online() ? 'sending' : 'failed'}};
    });
    if (!retryId) onConsumed?.(saved);
    if (saved.pending?.state !== 'sending') return {saved};
    return exchange(startMessage(request_id, input, saved.pending.linked_from, saved.pending), request_id);
  }
  async function check(original: string) {
    return exchange(startLookup(original, nextId()), original);
  }
  async function exchange(frame: OpeningFrame, original: string, replay = false): Promise<{saved: ThreadOpening; threadId?: string}> {
    const row = await transport(frame).catch(() => null) as Record<string, unknown> | null;
    if ('original_request_id' in frame && row?.type === frame.type + '.ok' &&
        row.request_id === frame.request_id && row.original_request_id === original &&
        row.state === 'unknown' && row.thread_id === undefined && row.dispatch_id === undefined &&
        online() && replayDue(original, true)) {
      const saved = await load();
      if (saved.pending?.state !== 'sending' || saved.pending.request_id !== original || !online()) return {saved};
      return exchange(startMessage(original, saved.pending.input, saved.pending.linked_from, saved.pending), original, true);
    }
    // A rejected replay leaves the earlier attempt pending for receipt lookup.
    if (!replay && 'input' in frame && openingRefusal(row, original)) {
      replayDue(original, false);
      const saved = await update(previous => {
        if (previous.pending?.request_id !== original) return previous;
        const refused = [...(previous.refused ?? []), openingInput(original, frame.input, frame.linked_from, frame)];
        return {draft: previous.draft, refused};
      });
      return {saved};
    }
    if (!row || row.type !== frame.type + '.ok' || row.request_id !== frame.request_id ||
      ('original_request_id' in frame ? row.original_request_id !== original : 'original_request_id' in row) ||
      !valid(row.thread_id) || !valid(row.dispatch_id) ||
      (row.state !== 'saved' && row.state !== 'answered' && row.state !== 'dropped')) return {saved: await load()};
    replayDue(original, false);
    const saved = await update(({pending, ...other}) => pending?.request_id === original
      ? other : {...other, pending});
    return {saved, threadId: row.thread_id};
  }
  return {load, edit, setSource, submit, check, resume};
}
