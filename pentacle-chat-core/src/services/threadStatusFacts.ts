import type { ThreadOverview, ThreadShow } from './threadTimeline';

export interface ThreadListStatusFacts {
  readonly threadId: string;
  readonly state: string;
  readonly lastVisibleAt: string | null;
  readonly waiting: boolean | null;
}

export interface ThreadDetailStatusFacts {
  readonly threadId: string;
  readonly canonicalThreadId: string;
  readonly revision: string;
  readonly linkedOpenQuestionIds: readonly string[];
}

/** Overview facts come from the decoded list, including an unknown attention bit. */
export function threadListStatusFacts(row: ThreadOverview | null | undefined): ThreadListStatusFacts | null {
  if (!row) return null;
  return {
    threadId: row.thread_id,
    state: row.state,
    lastVisibleAt: typeof row.last_visible_at === 'string' && Number.isFinite(Date.parse(row.last_visible_at))
      ? row.last_visible_at : null,
    waiting: typeof row.waiting === 'boolean' ? row.waiting : null,
  };
}

/**
 * The caller supplies the current authorized list row and contextual show.
 * Freshness attests to the same account, scope, connection and selection epoch.
 */
export function threadDetailStatusFacts(row: ThreadOverview | null | undefined,
  show: ThreadShow | null | undefined, fresh = false): ThreadDetailStatusFacts | null {
  if (fresh !== true || !row?.filing || !show?.filing
    || row.thread_id !== show.thread_id
    || row.canonical_thread_id !== row.thread_id || show.canonical_thread_id !== row.thread_id
    || row.merged_into !== null || show.merged_into !== null) return null;
  const { revision, waiting_for_operator } = show;
  if (typeof revision !== 'string' || !revision.trim() || !Array.isArray(waiting_for_operator)) return null;
  const questionIds = new Set<string>();
  for (const id of waiting_for_operator) {
    if (typeof id !== 'string' || !id.trim()) return null;
    questionIds.add(id);
  }
  return {
    threadId: show.thread_id,
    canonicalThreadId: show.canonical_thread_id,
    revision,
    linkedOpenQuestionIds: [...questionIds],
  };
}
