/** Thread-owned messages. An agent or a delivery attempt never identifies a submission. */
import type { ThreadShow } from './threadTimeline';

type Identity = { readonly thread_id: string; readonly request_id: string };
type Submission = Identity & { readonly input: string };
type Receipt = { readonly state: 'saved' | 'answered' | 'dropped'; readonly dispatch_id: string };
export type ThreadRecordResult = Receipt | { readonly state: 'unknown' };

const append = 'thread_ledger.thread.append.v2';
const lookup = 'thread_ledger.thread.append.status.v2';
const valid = (value: unknown): value is string => typeof value === 'string' && value.trim().length > 0;

export function canWriteThreadRecord(show: ThreadShow | null, selected: string, fresh: boolean): boolean {
  return fresh === true && valid(selected) && show?.thread_id === selected
    && show.canonical_thread_id === selected && show.merged_into === null
    && (show.state === 'open' || show.state === 'parked') && show.append_protocol === 'composite_v2';
}

export function threadRecordAppend({thread_id, request_id, input}: Submission) {
  if (!valid(thread_id) || !valid(request_id) || !valid(input)) throw new TypeError('Invalid thread submission');
  return {type: append, thread_id, request_id, input} as const;
}

export function threadRecordLookup({thread_id, request_id}: Identity, readId: string) {
  if (!valid(thread_id) || !valid(request_id) || !valid(readId) || readId === request_id)
    throw new TypeError('A status lookup requires a separate request ID');
  return {type: lookup, thread_id, request_id: readId, original_request_id: request_id} as const;
}

type Request = ReturnType<typeof threadRecordAppend> | ReturnType<typeof threadRecordLookup>;

/** Match the outstanding RPC in its original account. A miss never clears a confirmed save. */
export function decodeThreadRecord(value: unknown, request: Request, expectedDispatchId?: string): ThreadRecordResult | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const row = value as Record<string, unknown>;
  if (row.type !== request.type + '.ok' || row.thread_id !== request.thread_id
      || row.request_id !== request.request_id) return null;
  if (request.type === lookup) {
    if (row.original_request_id !== request.original_request_id) return null;
    if (row.state === 'unknown' && expectedDispatchId === undefined && !('dispatch_id' in row))
      return {state: 'unknown'};
  } else if ('original_request_id' in row) return null;
  if (!valid(row.dispatch_id) || (expectedDispatchId !== undefined && row.dispatch_id !== expectedDispatchId)
      || (row.state !== 'saved' && row.state !== 'answered' && row.state !== 'dropped')) return null;
  return {state: row.state, dispatch_id: row.dispatch_id};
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
