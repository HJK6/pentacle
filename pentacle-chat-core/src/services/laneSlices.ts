import type { GoalClass } from './readableLanes';

/**
 * A lane's slices as the service sends them with `with_slices`: `slices` in the service's order and `slice_links`, one object
 * mapping a goal id to its slice id for the whole lane. The apps draw what is sent: they never order or name a slice.
 */
export type LaneSlice = { slice_id: string; name: string };
export type LaneSlices = { slices: LaneSlice[]; links: ReadonlyMap<string, string> };
export type LaneSliceGroup<G> = { slice: LaneSlice; goals: G[] };

const text = (value: unknown): value is string => typeof value === 'string' && value.length > 0;
const record = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value);

/** The reply's lane: its own `lane_id` (a parsed reply), else its lane's, else its projection's (the wire reply). */
function replyLaneId(reply: Record<string, unknown>): string | null {
  for (const value of [reply.lane_id, record(reply.lane) ? reply.lane.lane_id : null, record(reply.projection) ? reply.projection.lane_id : null]) {
    if (text(value)) return value;
  }
  return null;
}

/**
 * The slices of a lane reply, or null when it has no `slices` array (an older service, or a read without the option). Never
 * throws. A slice is kept when its `lane_id` is the reply's and its `slice_id` and trimmed `name` are non-empty strings; the
 * first of two slices with one id wins. A link is kept when its goal id and slice id are non-empty strings. A bad record is
 * dropped alone.
 */
export function parseLaneSlices(reply: unknown): LaneSlices | null {
  if (!record(reply) || !Array.isArray(reply.slices)) return null;
  const laneId = replyLaneId(reply);
  const slices: LaneSlice[] = [];
  const seen = new Set<string>();
  for (const raw of reply.slices) {
    if (!record(raw) || !laneId || raw.lane_id !== laneId || !text(raw.slice_id) || typeof raw.name !== 'string') continue;
    const name = raw.name.trim();
    if (!name || seen.has(raw.slice_id)) continue;
    seen.add(raw.slice_id);
    slices.push({ slice_id: raw.slice_id, name });
  }
  const links = new Map<string, string>();
  if (record(reply.slice_links)) {
    for (const [goalId, sliceId] of Object.entries(reply.slice_links)) if (text(goalId) && text(sliceId)) links.set(goalId, sliceId);
  }
  return { slices, links };
}

/**
 * The goals under their slices: groups in the order sent, each with its goals in the given order, groups without goals left
 * out; then the goals in no slice, or in a slice the reply does not have, in the given order. Every goal comes out once.
 */
export function laneSliceGroups<G>(goals: readonly G[], slices: LaneSlices | null,
  goalId: (goal: G) => string | null | undefined): { groups: LaneSliceGroup<G>[]; loose: G[] } {
  if (!slices || !slices.slices.length) return { groups: [], loose: [...goals] };
  const byId = new Map(slices.slices.map(slice => [slice.slice_id, [] as G[]]));
  const loose: G[] = [];
  for (const goal of goals) {
    const id = goalId(goal);
    const sliceId = text(id) ? slices.links.get(id) : undefined;
    const into = sliceId === undefined ? undefined : byId.get(sliceId);
    (into ?? loose).push(goal);
  }
  return { groups: slices.slices.map(slice => ({ slice, goals: byId.get(slice.slice_id)! })).filter(group => group.goals.length), loose };
}

const STATE_WORDS: ReadonlyArray<readonly [GoalClass, string]> = [['working', 'working'], ['moving', 'in progress'], ['blocked', 'blocked'], ['waiting', 'waiting']];

/**
 * A slice heading's state line: how many of its goals are working, in progress, blocked and waiting, non-zero parts only, in
 * that order ("2 working · 2 in progress · 1 blocked · 1 waiting"), or null when there are none. Pass `parked` for a parked
 * goal: up next, parked and finished goals count on the heading and are not in the line.
 */
export function laneSliceStateLine(classes: readonly (GoalClass | 'parked')[]): string | null {
  const parts = STATE_WORDS.map(([goalClass, word]) => [classes.filter(c => c === goalClass).length, word] as const)
    .filter(([count]) => count > 0).map(([count, word]) => `${count} ${word}`);
  return parts.length ? parts.join(' · ') : null;
}

/** A slice heading's count of every goal in it: open, parked and finished. */
export function laneSliceCount(count: number): string {
  return count === 1 ? '1 goal' : `${count} goals`;
}
