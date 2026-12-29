/** Shared, audience-preserving decoders for the frozen Threads v1 wire. */
export type ThreadTimelineKey = readonly [string, string, string, string];
export interface ThreadLead {
  readonly stream_id: string;
  readonly generation: string;
}
export interface ThreadFiling {
  readonly home_lane: string | null;
  readonly color_key: string;
  readonly [key: string]: unknown;
}
export interface ThreadOverview {
  readonly thread_id: string;
  readonly title: string;
  readonly state: string;
  readonly canonical_thread_id: string;
  readonly merged_into: string | null;
  readonly filing?: ThreadFiling;
  readonly last_visible_at?: string | null;
  readonly waiting?: boolean;
  readonly status_preview?: string;
  readonly [key: string]: unknown;
}
export interface ThreadShow extends ThreadOverview {
  readonly type: 'thread_ledger.thread.show.ok';
  readonly append_protocol?: string;
  readonly append_target?: ThreadLead | null;
  readonly lead_qualifies?: boolean;
}
export interface ThreadList {
  readonly type: 'thread_ledger.thread.list.ok';
  readonly threads: readonly ThreadOverview[];
}
export type ThreadMilestone = { kind: 'goal_linked'; goal_id: string }
  | { kind: 'design_review'; question_id: string; revision_id: string }
  | { kind: 'design_result'; question_id: string; revision_id: string; outcome: 'approved' | 'feedback' | 'answered' };
export interface ThreadTimelineEntry {
  readonly subject_kind: string;
  readonly subject_stream: string;
  readonly subject_id: string;
  readonly entry_kind: string;
  readonly happened_at: string;
  readonly author: string;
  readonly opening_words: string;
  readonly detail: string;
  readonly source_missing: boolean;
  readonly pointer: Readonly<Record<string, unknown>>;
  readonly full_text?: boolean;
  readonly text?: string;
  readonly request_id?: string;
  readonly [key: string]: unknown;
}
export interface ThreadTimelinePage {
  readonly type: 'thread_ledger.timeline.ok';
  readonly entries: readonly ThreadTimelineEntry[];
  readonly next_key: ThreadTimelineKey | null;
  readonly paused?: boolean;
  readonly reached?: Readonly<Record<string, unknown>>;
  readonly text?: string;
}
export type ThreadTurnState = 'unknown' | 'admitted' | 'delivered' | 'answered' | 'failed_after_delivery' | 'not_delivered';
export type ThreadTurnResponse = {
  readonly type: 'thread_ledger.thread.append.v1.ok' | 'thread_ledger.thread.append.status.ok';
  readonly thread_id: string;
  readonly request_id: string;
  readonly original_request_id?: string;
  readonly [key: string]: unknown;
} & (
  | { readonly state: 'unknown'; readonly dispatch_id?: never }
  | { readonly state: Exclude<ThreadTurnState, 'unknown'>; readonly dispatch_id: string }
);
const record = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);
const nonempty = (value: unknown): value is string => typeof value === 'string' && value.length > 0;
const nullableString = (value: unknown): value is string | null => value === null || nonempty(value);
const lead = (value: unknown): value is ThreadLead =>
  record(value) && nonempty(value.stream_id) && nonempty(value.generation);
const validFiling = (value: unknown): boolean => record(value)
  && nullableString(value.home_lane) && nonempty(value.color_key);
const validOverview = (value: unknown): value is ThreadOverview => record(value)
  && nonempty(value.thread_id) && typeof value.title === 'string' && nonempty(value.state)
  && nonempty(value.canonical_thread_id) && nullableString(value.merged_into)
  && (value.filing === undefined || validFiling(value.filing))
  && (value.last_visible_at === undefined || nullableString(value.last_visible_at))
  && (value.waiting === undefined || typeof value.waiting === 'boolean');

/** The service emits only a normalized, single-line, bounded progress fact. */
function validStatusPreview(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0 && value.length <= 320
    && [...value].length <= 160 && !/[\p{Cc}\p{Cs}]/u.test(value)
    && value === value.replace(/[\p{White_Space}\u001c-\u001f]+/gu, ' ').trim();
}

function validListTime(value: unknown): value is string | null {
  return value === null || (typeof value === 'string' && Number.isFinite(Date.parse(value)));
}

/** Keep projected order and identifiers; malformed optional facts are unknown. */
export function decodeThreadList(value: unknown): ThreadList | null {
  if (!record(value) || value.type !== 'thread_ledger.thread.list.ok' || !Array.isArray(value.threads)) return null;
  const threads: ThreadOverview[] = [];
  for (const raw of value.threads) {
    if (!record(raw)) return null;
    const { waiting, status_preview, last_visible_at, ...fields } = raw;
    const row = (waiting === undefined || typeof waiting === 'boolean')
      && (status_preview === undefined || validStatusPreview(status_preview))
      && (last_visible_at === undefined || validListTime(last_visible_at)) ? raw : {
        ...fields,
        ...(typeof waiting === 'boolean' ? { waiting } : {}),
        ...(validStatusPreview(status_preview) ? { status_preview } : {}),
        ...(validListTime(last_visible_at) ? { last_visible_at } : {}),
      };
    if (!validOverview(row)) return null;
    threads.push(row);
  }
  return { ...value, type: 'thread_ledger.thread.list.ok', threads };
}

/** Waiting first, then visible activity; unknown activity stays unknown. */
export function orderThreadsByRecent<T extends Pick<ThreadOverview, 'thread_id' | 'last_visible_at' | 'waiting'>>(threads: readonly T[]): T[] {
  const stamp = (thread: T) => {
    const parsed = typeof thread.last_visible_at === 'string' ? Date.parse(thread.last_visible_at) : NaN;
    return Number.isFinite(parsed) ? parsed : Number.NEGATIVE_INFINITY;
  };
  return threads.map((thread, index) => ({ thread, index })).sort((a, b) => {
    const waiting = Number(b.thread.waiting === true) - Number(a.thread.waiting === true);
    if (waiting) return waiting;
    const left = stamp(a.thread), right = stamp(b.thread);
    if (left !== right) return right > left ? 1 : -1;
    if (a.thread.thread_id !== b.thread.thread_id) return a.thread.thread_id < b.thread.thread_id ? -1 : 1;
    return a.index - b.index;
  }).map(item => item.thread);
}

/** Bind a contextual show to its requested ID; never follow a merge implicitly. */
export function decodeThreadShow(value: unknown, requestedThreadId: string): ThreadShow | null {
  if (!nonempty(requestedThreadId) || !validOverview(value) || value.type !== 'thread_ledger.thread.show.ok'
    || value.thread_id !== requestedThreadId
    || (value.append_protocol !== undefined && typeof value.append_protocol !== 'string')
    || (value.append_target !== undefined && value.append_target !== null && !lead(value.append_target))
    || (value.lead_qualifies !== undefined && typeof value.lead_qualifies !== 'boolean')) return null;
  return value as ThreadShow;
}

/** The caller clears freshness on reconnect, selection or authorization change. */
export function hasThreadAppendTarget(show: ThreadShow | null, selectedThreadId: string, fresh: boolean): boolean {
  return fresh === true && !!show && nonempty(selectedThreadId) && show.thread_id === selectedThreadId
    && show.canonical_thread_id === selectedThreadId && show.merged_into === null
    && show.state === 'open' && show.append_protocol === 'composite_v1'
    && show.lead_qualifies === true && lead(show.append_target);
}

/** Decode without inventing authors, replacing full bodies with previews, or reordering rows. */
export function decodeThreadTimeline(value: unknown): ThreadTimelinePage | null {
  if (!record(value) || value.type !== 'thread_ledger.timeline.ok' || !Array.isArray(value.entries)
    || (value.paused !== undefined && typeof value.paused !== 'boolean')
    || (value.reached !== undefined && !record(value.reached))
    || (value.text !== undefined && typeof value.text !== 'string')) return null;
  let entries: Record<string, unknown>[] | undefined;
  for (let index = 0; index < value.entries.length; index++) {
    const row = value.entries[index];
    if (!record(row) || !nonempty(row.subject_kind) || typeof row.subject_stream !== 'string'
      || !nonempty(row.subject_id) || !nonempty(row.entry_kind) || !nonempty(row.happened_at)
      || typeof row.author !== 'string' || typeof row.opening_words !== 'string' || typeof row.detail !== 'string'
      || typeof row.source_missing !== 'boolean' || !record(row.pointer)
      || (row.full_text !== undefined && typeof row.full_text !== 'boolean')
      || (row.text !== undefined && typeof row.text !== 'string')
      || (row.full_text === true && typeof row.text !== 'string')) return null;
    // Publications may have no originating send. A malformed optional ID
    // cannot correlate a receipt, but it does not invalidate the history.
    if ('request_id' in row && (!nonempty(row.request_id) || !row.request_id.trim())) {
      entries ??= [...value.entries];
      const { request_id, ...entry } = row;
      entries[index] = entry;
    }
  }
  if (!value.entries.length) return value.next_key === null ? value as unknown as ThreadTimelinePage : null;
  const last = value.entries[value.entries.length - 1] as Record<string, unknown>;
  const expected = [last.happened_at, last.subject_id, last.subject_kind, last.subject_stream];
  const next = value.next_key;
  if (!Array.isArray(next) || next.length !== 4
    || !expected.every((part, index) => next[index] === part)) return null;
  return (entries ? { ...value, entries } : value) as unknown as ThreadTimelinePage;
}

/** Older daemons omit these optional proofs; malformed metadata grants no milestone. */
export function decodeThreadMilestone(value: unknown): ThreadMilestone | null {
  if (!record(value)) return null;
  if (value.kind === 'goal_linked' && nonempty(value.goal_id)) return { kind: value.kind, goal_id: value.goal_id };
  if (!nonempty(value.question_id) || !nonempty(value.revision_id) || !/^[a-f0-9]{64}$/.test(value.revision_id)) return null;
  if (value.kind === 'design_review') return { kind: value.kind, question_id: value.question_id, revision_id: value.revision_id };
  if (value.kind === 'design_result' && (value.outcome === 'approved' || value.outcome === 'feedback' || value.outcome === 'answered'))
    return { kind: value.kind, question_id: value.question_id, revision_id: value.revision_id, outcome: value.outcome };
  return null;
}

export function decodeThreadTimelineKey(value: unknown): ThreadTimelineKey | null {
  if (!Array.isArray(value) || value.length !== 4 || !value.every(part => typeof part === 'string')) return null;
  return [value[0], value[1], value[2], value[3]];
}

export function decodeAssistantHomeHistory(value: unknown, source: string, stream: string,
  anchor?: ThreadTimelineKey): ThreadTimelinePage | null {
  if (!record(value) || value.type !== 'thread_ledger.assistant.home.history.ok'
    || value.source_thread_id !== source || value.stream_id !== stream) return null;
  const page = decodeThreadTimeline({ ...value, type: 'thread_ledger.timeline.ok' });
  if (!anchor) return page;
  const first = page?.entries[0];
  return first && anchor[0] === first.happened_at && anchor[1] === first.subject_id
    && anchor[2] === first.subject_kind && anchor[3] === first.subject_stream ? page : null;
}

/** Preview text is explicitly distinguished from a full source body. */
export function threadEntryBody(entry: ThreadTimelineEntry): { text: string; full: boolean; sourceMissing: boolean } {
  const full = entry.full_text === true && typeof entry.text === 'string';
  return { text: full ? entry.text! : entry.opening_words, full, sourceMissing: entry.source_missing };
}
// A preview, missing source or mismatched pointer never authorizes enrichment.
export function threadAnswerId(entry: ThreadTimelineEntry): string | undefined {
  if (entry.subject_kind !== 'answer' || entry.entry_kind !== 'answer' || entry.subject_stream !== ''
    || entry.source_missing || entry.full_text !== true || typeof entry.text !== 'string'
    || entry.pointer?.question_id !== entry.subject_id) return;
  const id = entry.pointer.notification_id;
  return typeof id === 'string' && id.trim() ? id : undefined;
}

export type ThreadEntryPresentation = 'input' | 'reply' | 'activity';
export function threadEntryPresentation(entry: ThreadTimelineEntry): ThreadEntryPresentation {
  if (entry.subject_kind === 'operator_message' || entry.subject_kind === 'direct_message') return 'input';
  if (entry.subject_kind === 'direct_reply' || (entry.subject_kind === 'publication' && entry.entry_kind === 'publication')) return 'reply';
  return 'activity';
}

const states = new Set<ThreadTurnState>(['unknown', 'admitted', 'delivered', 'answered', 'failed_after_delivery', 'not_delivered']);
/** Supply the first confirmed dispatch ID for this logical request on every later read. */
function turn(value: unknown, type: ThreadTurnResponse['type'], threadId: string, requestId: string,
  expectedDispatchId?: string): value is ThreadTurnResponse {
  if (!record(value) || !nonempty(threadId) || !nonempty(requestId) || value.type !== type
    || value.thread_id !== threadId || value.request_id !== requestId
    || typeof value.state !== 'string' || !states.has(value.state as ThreadTurnState)) return false;
  if (value.state === 'unknown') return !('dispatch_id' in value);
  return nonempty(value.dispatch_id) && value.dispatch_id.trim().length > 0
    && (expectedDispatchId === undefined || value.dispatch_id === expectedDispatchId);
}
export function decodeThreadAppend(value: unknown, threadId: string, requestId: string,
  expectedDispatchId?: string): ThreadTurnResponse | null {
  return turn(value, 'thread_ledger.thread.append.v1.ok', threadId, requestId, expectedDispatchId) ? value : null;
}
/** A status read must use a distinct correlation ID and echo both IDs and the thread. */
export function decodeThreadAppendStatus(value: unknown, threadId: string, requestId: string, originalRequestId: string,
  expectedDispatchId?: string): ThreadTurnResponse | null {
  if (!nonempty(originalRequestId) || requestId === originalRequestId
    || !turn(value, 'thread_ledger.thread.append.status.ok', threadId, requestId, expectedDispatchId)
    || value.original_request_id !== originalRequestId) return null;
  return value;
}

/** An unknown lookup is unresolved, not evidence that delivery did not occur. */
export function threadTurnDisplayState(response: ThreadTurnResponse): Exclude<ThreadTurnState, 'unknown'> | 'pending' {
  return response.state === 'unknown' ? 'pending' : response.state;
}
