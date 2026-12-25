import { decodeThreadTimeline, type ThreadTimelineEntry, type ThreadTimelineKey } from './threadTimeline.ts';

interface Source {
  happened_at: string;
  subject_id: string;
  subject_kind: string;
  subject_stream: string;
}
interface Saved { sequence: number; saved_at: string; source: Source | null }
export type Objective = Saved & { kind: 'objective'; text: string };
export type Scope = Saved & { kind: 'scope'; text: string };
export type Check = Saved & { kind: 'check'; check_id: string; text: string; state: 'open' | 'met' };
export type Decision = Saved & { kind: 'decision'; choice: string; reason?: string; active: boolean; supersedes?: number };
export type Progress = Saved & { kind: 'progress' } & ({ result: string; next: string; owner: string } | { outcome: string });
export type StatusRecord = Objective | Scope | Check | Decision | Progress;
export interface ThreadSummary {
  type: 'thread_ledger.thread.status.ok';
  request_id: string;
  thread_id: string;
  // `scope` is sent only once a scope is saved.
  current: { objective: Objective | null; scope?: Scope | null; checks: Check[]; decisions: Decision[]; progress: Progress | null };
  freshness: { objective_present: boolean | null; last_visible_save_at: string | null; progress_at: string | null; operator_messages_since_save: number | null };
  events: StatusRecord[];
  next_before: number | null;
}
const object = (v: unknown): v is Record<string, unknown> => !!v && typeof v === 'object' && !Array.isArray(v);
const string = (v: unknown): v is string => typeof v === 'string';
const present = (v: unknown): v is string => string(v) && v.length > 0;
const sequence = (v: unknown): v is number => typeof v === 'number' && Number.isSafeInteger(v) && v > 0;
const date = (v: unknown): v is string => string(v) && Number.isFinite(Date.parse(v));
const nullableDate = (v: unknown) => v === null || date(v);
function source(v: unknown): v is Source {
  return object(v) && date(v.happened_at) && present(v.subject_id) && present(v.subject_kind) && string(v.subject_stream);
}
export function sourceKey(v: Source): ThreadTimelineKey {
  return [v.happened_at, v.subject_id, v.subject_kind, v.subject_stream];
}
function event(v: unknown): v is StatusRecord {
  if (!object(v) || !sequence(v.sequence) || !date(v.saved_at) || !(v.source === null || source(v.source))) return false;
  if (v.kind !== 'progress' && v.source === null) return false;
  switch (v.kind) {
    case 'objective': case 'scope': return string(v.text);
    case 'check': return present(v.check_id) && string(v.text) && ['open', 'met'].includes(v.state as string);
    case 'decision': return string(v.choice) && typeof v.active === 'boolean' && (v.reason === undefined || string(v.reason))
      && (v.supersedes === undefined || (sequence(v.supersedes) && v.supersedes < v.sequence));
    case 'progress': return string(v.outcome) || (string(v.result) && string(v.next) && string(v.owner));
    default: return false;
  }
}
function kind(v: unknown, expected: StatusRecord['kind']) { return event(v) && v.kind === expected; }
export function decodeThreadSummary(value: unknown, threadId: string, requestId: string,
  before: number | null = null, decisions = false): ThreadSummary | null {
  if (!object(value) || value.type !== 'thread_ledger.thread.status.ok' || !present(threadId) || !present(requestId)
    || value.thread_id !== threadId || value.request_id !== requestId || !object(value.current) || !object(value.freshness)) return null;
  const { current, freshness, events, next_before: cursor } = value;
  const recent = current.decisions;
  if (!(current.objective === null || kind(current.objective, 'objective')) || !(current.scope == null || kind(current.scope, 'scope')) || !(current.progress === null || kind(current.progress, 'progress'))
    || !Array.isArray(current.checks) || !current.checks.every(v => kind(v, 'check'))
    || new Set(current.checks.map(v => v.check_id)).size !== current.checks.length
    || !Array.isArray(recent) || recent.length > 2 || !recent.every(v => kind(v, 'decision') && v.active)
    || new Set(recent.map(v => v.sequence)).size !== recent.length
    || recent.some((v, i) => i > 0 && v.sequence >= recent[i - 1].sequence)) return null;
  const count = freshness.operator_messages_since_save;
  if (!(freshness.objective_present === null || typeof freshness.objective_present === 'boolean')
    || !nullableDate(freshness.last_visible_save_at) || !nullableDate(freshness.progress_at)
    || !(count === null || (typeof count === 'number' && Number.isSafeInteger(count) && count >= 0))) return null;
  if (!Array.isArray(events) || events.length > 25 || !events.every(event) || (decisions && events.some(v => v.kind !== 'decision'))
    || events.some((v, i) => i ? v.sequence >= events[i - 1].sequence : before !== null && v.sequence >= before)
    || !(cursor === null || (sequence(cursor) && cursor === events.at(-1)?.sequence))) return null;
  return value as unknown as ThreadSummary;
}

export function decodeThreadSource(value: unknown, key: ThreadTimelineKey, requestId: string): ThreadTimelineEntry | null {
  if (!object(value) || value.request_id !== requestId) return null;
  const page = decodeThreadTimeline(value);
  const row = page?.entries[0];
  return page?.entries.length === 1 && row && row.full_text === true && !row.source_missing && present(row.text) && row.text.trim().length > 0
    && key.every((part, i) => part === sourceKey(row)[i]) ? row : null;
}
