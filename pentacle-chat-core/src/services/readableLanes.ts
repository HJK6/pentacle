import type { LaneViewChecks, LaneViewDefaultGoal as WorkLaneDefaultGoal, LaneViewLane as WorkLane, LaneViewMember as WorkLaneMember } from '../types/laneViewTypes';

export type GoalClass = 'working' | 'moving' | 'blocked' | 'queued' | 'done' | 'waiting';
export type LaneClass = 'parked' | 'paused' | 'working' | 'moving' | 'idle';
export type GoalPosition = 'next' | 'later';
export type GoalDot = 'done' | 'working' | 'moving' | 'blocked' | 'waiting' | GoalPosition;
export type ItemKind = 'done' | 'needs' | 'working' | 'in_progress' | 'blocked' | 'next' | 'later' | 'waiting';
export type RoadGoal = WorkLaneDefaultGoal & { goal_id: string | null; title: string; rank: number; pos?: number; parked_at?: string };
/** One stop of a lane's road. `number` counts unfinished goals; `position` is set only for goals nobody has started. */
export type RoadStop = { goal: RoadGoal; goalClass: GoalClass; isDefault: boolean; number: number | null; position: GoalPosition | null };
export type StopWord = { text: string; tone?: 'yellow' | 'green' };
const classes: Record<string, GoalClass> = { w: 'working', m: 'moving', b: 'blocked', q: 'queued', d: 'done', x: 'waiting' };
const DEFAULT_RANK = Number.MAX_SAFE_INTEGER;

/** Older projections included scheduled observations in blocked. */
export function shownBlocked(goal: WorkLaneDefaultGoal): number {
  const included = goal.wait_projection_version === undefined ? goal.waiting ?? 0 : 0;
  return Math.max(0, (goal.blocked ?? 0) - included);
}

export function readableGoalClass(goal: WorkLaneDefaultGoal, letter?: string, legacyInventory = false): GoalClass {
  if (goal.total === 0) return 'queued';
  if (letter && classes[letter]) return classes[letter];
  if (legacyInventory) return goal.state === 'in_progress' ? 'moving' : goal.state === 'done' ? 'done' : 'queued';
  if (goal.total > 0 && goal.done === goal.total) return 'done';
  if (goal.moving !== undefined && goal.blocked !== undefined && goal.working !== undefined) {
    if (goal.working) return 'working';
    if (goal.moving > 0) return 'moving';
    if (shownBlocked(goal)) return 'blocked';
    if (goal.waiting && goal.total - goal.done === goal.waiting) return 'waiting';
    return 'queued';
  }
  return goal.state === 'in_progress' ? 'moving' : goal.state === 'done' && goal.total > 0 ? 'done' : 'queued';
}

/** Older detail replies omit the default-goal aggregate; derive it only from a complete member list. */
export function derivedDefaultGoal(lane: WorkLane, members: WorkLaneMember[], complete: boolean): WorkLaneDefaultGoal | undefined {
  if (lane.default_goal || !complete) return lane.default_goal;
  const loose = members.filter(m => !m.goal_id && !readableDeprecated(m));
  if (!loose.length) return undefined;
  const done = loose.filter(m => m.status === 'completed').length;
  return { total: loose.length, done, state: done === loose.length ? 'done' : loose.some(m => ['analysis', 'in_progress', 'needs_qa'].includes(m.status ?? '')) ? 'in_progress' : 'not_started' };
}

/**
 * The lane's goals in goal order, default goal last while it has an open member. Letters pair by sent index before
 * sorting. A valid `goal_road` orders by `pos` and makes numbers and position words exact for goals the frame did not send.
 */
export function readableRoad(lane: WorkLane, { legacy = false, defaultGoal = lane.default_goal }: { legacy?: boolean; defaultGoal?: WorkLaneDefaultGoal } = {}): RoadStop[] {
  const sent = lane.goals ?? [];
  const goals = sent.map((goal, i) => ({ goal: goal as RoadGoal, goalClass: readableGoalClass(goal, lane.goal_classes?.[i], legacy), isDefault: false }));
  if (sent.every(goal => goal.pos !== undefined)) goals.sort((a, b) => a.goal.pos! - b.goal.pos!);
  if (defaultGoal && defaultGoal.total > 0) {
    const goalClass = readableGoalClass(defaultGoal, lane.goal_classes?.[sent.length], legacy);
    if (goalClass !== 'done') goals.push({ goal: { ...defaultGoal, goal_id: null, title: lane.title, rank: DEFAULT_RANK }, goalClass, isDefault: true });
  }
  const road = lane.goal_road;
  // Unfinished and not-yet-started goals that precede a stop on the road, counted over every goal of the lane.
  const before = (at: number, waiting: boolean) => [...road!.slice(0, at)].filter(l => l !== 'd' && (!waiting || l === 'b' || l === 'q')).length;
  let open = 0, waiting = 0;
  return goals.map(g => {
    const done = g.goalClass === 'done', started = g.goalClass === 'working' || g.goalClass === 'moving' || g.goalClass === 'waiting';
    const at = road !== undefined ? (g.isDefault ? road.length : g.goal.pos) : undefined;
    const number = done ? null : at !== undefined ? before(at, false) + 1 : ++open;
    const ahead = done || started ? null : at !== undefined ? before(at, true) : waiting++;
    return { ...g, number, position: ahead === null ? null : ahead === 0 ? 'next' : 'later' };
  });
}

export function readableDot(stop: Pick<RoadStop, 'goalClass' | 'position'>): GoalDot {
  return stop.goalClass === 'queued' ? stop.position ?? 'later' : stop.goalClass;
}

/** One dot per goal in goal order; `more` counts goals the frame did not send when no valid road is present. */
export function readableDots(lane: WorkLane, road = readableRoad(lane, { legacy: true })): { dots: GoalDot[]; more: number } {
  if (lane.goal_road === undefined) {
    const sent = lane.goals?.length ?? 0;
    return { dots: road.map(readableDot), more: Math.max(0, (lane.goals_total ?? sent) - sent) };
  }
  let waiting = 0;
  const dots: GoalDot[] = [...lane.goal_road].map(l => l === 'd' || l === 'w' || l === 'm' || l === 'x' ? classes[l] as GoalDot
    : l === 'b' ? (waiting++, 'blocked') : waiting++ === 0 ? 'next' : 'later');
  const def = road.find(stop => stop.isDefault);
  return { dots: def ? [...dots, readableDot(def)] : dots, more: 0 };
}

/** Only older inventories without lane activity need live seats or goal letters to infer work. */
export function readableLaneClass(lane: WorkLane, working = false): LaneClass {
  if (lane.parked) return 'parked';
  if (lane.state === 'paused') return 'paused';
  if (lane.activity === 'working') return 'working';
  if (lane.activity == null && (working || /w/.test(`${lane.goal_classes ?? ''}${lane.goal_road ?? ''}`))) return 'working';
  if (lane.goal_counts) return lane.goal_counts[0] > 0 ? 'moving' : 'idle';
  if (lane.goal_classes || lane.goal_road) return /m/.test(`${lane.goal_classes ?? ''}${lane.goal_road ?? ''}`) ? 'moving' : 'idle';
  return readableRoad(lane, { legacy: true }).some(stop => stop.goalClass === 'moving') ? 'moving' : 'idle';
}

/** Additional prose for the existing lane age slots. Parked lanes keep their hold text. */
export function readableLaneWord(lane: WorkLane): string | null {
  if (lane.parked) return null;
  if (lane.activity === 'waiting_on_dot') return `waiting on ${lane.external?.label ?? 'Dot'}`;
  // A valid wait is the only blocker unless the daemon says one remains; mixed work keeps its own activity there.
  if (lane.waiting?.activity === 'waiting') return `waiting until ${readableDay(lane.waiting.next_check)}`;
  if (lane.activity === 'blocked' && lane.waiting?.activity && lane.waiting.activity !== 'blocked') return `waiting until ${readableDay(lane.waiting.next_check)}`;
  return lane.activity === 'blocked' ? 'blocked' : null;
}

/** Header counts; parked lanes are in none of them. */
export function readableHomeCounts(laneClasses: LaneClass[]) {
  const n = (...of: LaneClass[]) => laneClasses.filter(c => of.includes(c)).length;
  return { working: n('working'), moving: n('moving'), quiet: n('idle', 'paused'), parked: n('parked') };
}

/** Last activity, the stamp the home card age shows: `state_at` for a paused lane, otherwise `progress_at`. */
export function readableLastActivity(lane: WorkLane, cls: LaneClass): string | null | undefined {
  return cls === 'paused' ? lane.state_at : lane.progress_at;
}

/** Most recent first; a missing or unreadable stamp sorts last; ties keep list order. */
export function readableByActivity<T>(items: readonly T[], at: (item: T) => string | null | undefined): T[] {
  const time = (item: T) => { const t = Date.parse(at(item) ?? ''); return Number.isFinite(t) ? t : -Infinity; };
  return items.map((item, i) => ({ item, i, t: time(item) })).sort((a, b) => (b.t - a.t) || a.i - b.i).map(row => row.item);
}

export type MapLane = { lane: WorkLane; cls: LaneClass; question: boolean };
/**
 * The home map's lanes. Up to six busy lanes sit inside in list order. With more, six are chosen: open questions first,
 * then working, then moving, each by last activity; the rest go on the outer circle in that order. Quiet (idle and paused)
 * lanes follow on the outer circle by last activity. Parked lanes are never on the map.
 */
export function readableMapLanes<T extends MapLane>(lanes: readonly T[]): { inner: T[]; extra: T[]; quiet: T[] } {
  const recent = (group: T[]) => readableByActivity(group, l => readableLastActivity(l.lane, l.cls));
  const busy = lanes.filter(l => l.cls === 'working' || l.cls === 'moving');
  const quiet = recent(lanes.filter(l => l.cls === 'idle' || l.cls === 'paused'));
  if (busy.length <= 6) return { inner: busy, extra: [], quiet };
  const ranked = [...recent(busy.filter(l => l.question)), ...recent(busy.filter(l => !l.question && l.cls === 'working')),
    ...recent(busy.filter(l => !l.question && l.cls === 'moving'))];
  return { inner: ranked.slice(0, 6), extra: ranked.slice(6), quiet };
}

/** Working goals first, then moving goals, each in goal order; at most two. */
export function readableLeadGoals(lane: WorkLane, road = readableRoad(lane, { legacy: true })): RoadStop[] {
  return [...road.filter(s => s.goalClass === 'working'), ...road.filter(s => s.goalClass === 'moving')].slice(0, 2);
}

/** Home cards: started goals are equal; choose at most two in lane goal order, never done goals. */
export function readableCardGoals(lane: WorkLane, road = readableRoad(lane, { legacy: true })): RoadStop[] {
  const unfinished = road.filter(stop => stop.goalClass !== 'done');
  const started = unfinished.filter(stop => ['working', 'moving', 'blocked'].includes(stop.goalClass));
  if (started.length >= 2) return started.slice(0, 2);
  if (!started.length || started[0] === unfinished[0]) return unfinished.slice(0, 1);
  return [unfinished[0], started[0]];
}

export function readableDeprecated(member: WorkLaneMember) {
  return member.status === 'deprecated' || member.terminal === 'deprecated';
}
const readableCompleted = (member: WorkLaneMember) => member.status === 'completed' || member.terminal === 'completed';
/** Finished or dropped: nothing is left to do on it. */
export function readableEnded(member: WorkLaneMember) {
  return readableCompleted(member) || readableDeprecated(member);
}

const itemStageWords = new Map([
  ['backlog', 'Backlog'],
  ['ready_for_dev', 'Ready for dev'],
  ['analysis', 'Analysis'],
  ['in_progress', 'In progress'],
  ['needs_qa', 'Needs QA'],
  ['blocked', 'Blocked'],
  ['completed', 'Done'],
  ['done', 'Done'],
  ['deprecated', 'Deprecated'],
]);

/** The item's own stage. Neither a lead nor its activity changes the word. */
export function readableItemStage(member: WorkLaneMember): string | null {
  if (member.status === 'waiting') return waitStage(member);
  if (readableWaiting(member)) return 'Waiting';
  return itemStageWords.get(member.terminal || member.status || '') ?? null;
}

/**
 * Item kind, first match wins. It decides the mark, the goal-screen section and the row order. Live work is an overlay
 * on the stored stage: without it a started item is in progress, with or without a lead.
 */
export function readableItemKind(member: WorkLaneMember): ItemKind {
  if ((member.open_questions?.count ?? 0) > 0) return 'needs';
  if (readableWaiting(member)) return 'waiting';
  if (member.status === 'waiting') return 'needs';
  if (readableCompleted(member)) return 'done';
  if (member.external?.some(entry => entry.state === 'working')) return 'working';
  if (member.seats?.some(s => s.activity === 'working')) return 'working';
  if (member.status === 'blocked') return 'blocked';
  if (member.status === 'in_progress' || member.status === 'needs_qa' || member.lead_seat) return 'in_progress';
  if (member.status === 'ready_for_dev' || member.status === 'analysis') return 'next';
  return 'later';
}
function waitStage(member: WorkLaneMember) {
  const state = member.expected_wait?.state;
  return state === 'waiting' ? 'Waiting' : state === 'due' || state === 'ended' ? 'Review due' : 'Unverified';
}
export function readableWaiting(member: WorkLaneMember) {
  return (member.status === 'waiting' || member.status === 'blocked') && member.expected_wait?.state === 'waiting';
}
/** Detail keeps the exact review time and, for observations, the check omitted from a compact line. */
export function readableWaitDetails(member?: WorkLaneMember | null) {
  const wait = member?.expected_wait;
  const fullCheck = wait || member?.status === 'waiting' ? member?.next_action_text : null;
  const next = member?.next_line || fullCheck || null;
  if (!member || !wait) return { waiting: null, waitReturned: null, next };
  const detail = `${wait.until} · ${wait.reason}`;
  if (readableWaiting(member)) return { waiting: `Until ${detail}`, waitReturned: null, next };
  const stage = member.status === 'waiting' ? waitStage(member) : `Wait ${wait.state}`;
  return { waiting: null, waitReturned: `${stage} · was until ${detail}`, next };
}

export const ITEM_KIND_ORDER: readonly ItemKind[] = ['needs', 'working', 'in_progress', 'blocked', 'next', 'later', 'waiting', 'done'];
export function readableItemOrder<M extends WorkLaneMember>(members: M[]) {
  return members.filter(m => !readableDeprecated(m)).map((member, i) => ({ member, kind: readableItemKind(member), i }))
    .sort((a, b) => ITEM_KIND_ORDER.indexOf(a.kind) - ITEM_KIND_ORDER.indexOf(b.kind) || a.i - b.i);
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
export function readableDay(at: string | null | undefined): string | null {
  if (!at || !Number.isFinite(Date.parse(at))) return null;
  const day = new Date(at);
  return `${MONTHS[day.getMonth()]} ${day.getDate()}`;
}

/** The word on the right of a road stop, first match wins. A goal header uses rules 1 to 3 with `expanded`. */
export function readableStopWord(stop: RoadStop, { expanded = false, needsYou = false, now = Date.now() } = {}): StopWord | null {
  const goal = stop.goal, dt = `${goal.done}/${goal.total}`;
  if (stop.goalClass === 'done') { const day = readableDay(goal.progress_at); return { text: day ? `done ${day}` : 'done' }; }
  if (needsYou) return { text: 'needs you', tone: 'yellow' };
  if (expanded) {
    const age = readableAge(goal.progress_at, now);
    return age ? { text: age, ...(stop.goalClass === 'working' ? { tone: 'green' as const } : {}) } : null;
  }
  if (goal.total === 0) return { text: 'no items yet' };
  if (stop.goalClass === 'working' || stop.goalClass === 'moving') return { text: `in progress · ${dt}` };
  if (stop.goalClass === 'waiting') return { text: `waiting until ${readableDay(goal.wait?.next_check) ?? 'review'} · ${dt}` };
  const waits = goal.waiting ? ` · ${goal.waiting} waiting` : '';
  if (stop.goalClass === 'blocked') return { text: goal.blocked !== undefined ? `${shownBlocked(goal)} blocked${waits} · ${dt}` : `blocked · ${dt}`, tone: 'yellow' };
  return { text: `${stop.position ?? 'later'}${waits} · ${dt}` };
}

export function readableAge(at: string | null | undefined, now = Date.now()): string | null {
  if (!at || !Number.isFinite(Date.parse(at))) return null;
  const mins = Math.max(0, Math.floor((now - Date.parse(at)) / 60000));
  return mins < 1 ? 'now' : mins < 60 ? `${mins}m` : mins < 1440 ? `${Math.floor(mins / 60)}h` : `${Math.floor(mins / 1440)}d`;
}
export function readableHours(hours: number | null | undefined): string | null {
  if (hours == null || !Number.isFinite(hours) || hours < 0) return null;
  return hours < 1 ? '<1h left' : `~${Math.round(hours)}h left`;
}
/** An item's hours left. A finished or dropped item has none, whatever estimate it still carries. */
export function readableItemHours(member: WorkLaneMember): string | null {
  return readableEnded(member) ? null : readableHours(member.estimate?.median);
}
/** The entry that names a queued item's waiting sentence: working, then review, then queued, whatever the wire order. */
function readableExternalEntry(member: WorkLaneMember) {
  for (const state of ['working', 'review', 'queued'] as const) {
    const entry = member.external?.find(entry => entry.state === state);
    if (entry) return entry;
  }
  return undefined;
}
/** The only sentence shown on a small (Later or Done) row. */
export function readableQueuedLine(member: WorkLaneMember): string | null {
  if (readableWaiting(member) && !(member.open_questions?.count ?? 0)) return `Waiting until ${readableDay(member.expected_wait!.until)}`;
  if (member.status === 'blocked' || (member.open_questions?.count ?? 0) > 0) return null;
  const entry = readableExternalEntry(member);
  return entry?.state === 'queued' ? `Waiting for ${entry.label}` : null;
}
export function readableSentence(member: WorkLaneMember): string | null {
  if (member.status === 'waiting') {
    const wait = member.expected_wait;
    return [waitStage(member), wait?.until, wait?.reason, member.next_line].filter(Boolean).join(' · ');
  }
  if (readableWaiting(member)) {
    return [`Waiting until ${readableDay(member.expected_wait!.until)}.`, member.expected_wait!.reason,
      member.next_line ? `Next check: ${member.next_line}` : null].filter(Boolean).join(' ');
  }
  if (member.status === 'blocked') return member.blocked_line || null;
  if ((member.open_questions?.count ?? 0) > 0) return 'Waiting on your answer.';
  return readableQueuedLine(member) ?? (member.status_line || null);
}
export function readableSeatCount(member: WorkLaneMember): string | null {
  const seats = member.seats ?? [];
  const working = seats.filter(s => s.activity === 'working').length + (member.external?.filter(entry => entry.state === 'working').length ?? 0);
  return working ? `${working}${(member.seats_total ?? seats.length) > seats.length ? '+' : ''} on it now` : null;
}
/** Said only when the daemon counted the item's open seats and found none; an absent count is unknown. */
export function readableUnassigned(member: WorkLaneMember): string | null {
  return member.status === 'in_progress' && !readableEnded(member) && member.seats_total === 0 && !member.external?.length
    ? 'No agent assigned' : null;
}
export type ReadableChecks = {
  /** Resolved of all; null unless the results behind both numbers are known. */
  bar: { done: number; total: number } | null;
  /** "2 passed · 1 waived · 0 left", or only "3 checks" without a bar; null when the checks cannot be read. */
  summary: string | null;
  /** A finished item with unresolved checks. */
  warning: string | null;
  /** What the list below does not show. */
  notice: string | null;
  groups: Array<{ key: 'open' | 'tracked' | 'parked' | 'waived'; name: string; count: number | null; mark: string; titles: string[] }>;
  passed: string[];
};
const checksOf = (n: number) => `${n} ${n === 1 ? 'check' : 'checks'}`;
/**
 * An item's checks. The total covers the whole list. Results are named only when the counts belong to that total and to
 * the listed rows; otherwise the rows stand without a bar or counts, and nothing says that any check is resolved.
 */
export function readableChecks(member: WorkLaneMember, loading = false): ReadableChecks | null {
  const { ac_total: total, ac_checked: done, criteria: rows } = member;
  if (member.acceptance_error)
    return { bar: null, summary: null, warning: readableCompleted(member) ? 'Checks unverified' : null,
      notice: `Checks cannot be read${member.acceptance_error === 'repeated' ? ': this item has two checklists' : ''}`, groups: [], passed: [] };
  if (!total || done == null) return null;
  const titles = (of: string) => (rows ?? []).filter(row => row.disposition === of).map(row => row.title);
  const listed = { passed: titles('done'), waived: titles('waived'), tracked: titles('tracked'), parked: titles('parked'), open: titles('open') };
  const kinds = ['passed', 'waived', 'tracked', 'parked', 'open'] as const;
  // An older daemon sends no counts; its rows stand for them only when they are the whole list.
  const counts: LaneViewChecks | null = member.checks ?? (rows?.length === total
    ? { passed: listed.passed.length, waived: listed.waived.length, tracked: listed.tracked.length, parked: listed.parked.length, open: listed.open.length } : null);
  const known = rows && counts && counts.passed + counts.waived === done && kinds.reduce((sum, kind) => sum + counts[kind], 0) === total
    && kinds.every(kind => listed[kind].length <= counts[kind]) ? counts : null;
  const unverified = readableCompleted(member) && done < total;
  const groups = ([['open', unverified ? 'Unverified' : 'Checks left', '○'], ['tracked', 'Tracked', '→'], ['parked', 'Parked', '‖'], ['waived', 'Waived', '–']] as const)
    .map(([key, name, mark]) => ({ key, name, mark, count: known ? known[key] : null, titles: listed[key] }))
    .filter(group => group.titles.length || group.count || (known && group.key === 'open' && !unverified));
  return {
    bar: known && { done, total }, groups, passed: listed.passed,
    summary: known ? [`${known.passed} passed`, known.waived ? `${known.waived} waived` : null, known.tracked ? `${known.tracked} tracked` : null,
      known.parked ? `${known.parked} parked` : null, unverified ? null : `${known.open} left`].filter(Boolean).join(' · ') : checksOf(total),
    warning: unverified ? known ? `${checksOf(total - done)} unverified` : 'Checks unverified' : null,
    notice: known ? (rows!.length < total ? `Showing ${rows!.length} of ${checksOf(total)}` : null)
      : !rows ? (loading ? 'Loading checks' : 'Check details unavailable')
      : member.checks ? 'This list may be out of date'
      : !rows.length ? 'Check details unavailable'
      : rows.length < total ? `Showing ${rows.length} of ${checksOf(total)}` : 'Results not confirmed',
  };
}
/** What an entry says about the checks. Without the waived number an older daemon may have counted an open check, so it claims nothing. */
export function readableCheckEvent(entry: { count?: number; waived?: number }): string | null {
  const count = entry.count ?? 0, waived = entry.waived;
  if (waived === undefined) return 'Checklist updated';
  return [count ? `${checksOf(count)} passed` : null, waived ? `${checksOf(waived)} waived` : null].filter(Boolean).join(' · ') || null;
}
export function readableTrouble(member: WorkLaneMember, now = Date.now()): string[] {
  const result: string[] = [];
  const active = member.worked?.active_h;
  if (active != null && member.estimate_first && active > member.estimate_first.p75)
    result.push(`${(active - member.estimate_first.median).toFixed(1)}h over estimate`);
  if ((member.worked?.qa_rounds ?? 0) >= 2) result.push(`${member.worked!.qa_rounds} review rounds`);
  const { status } = member;
  if (status === 'analysis' || status === 'in_progress' || status === 'needs_qa') {
    const times = (member.transitions ?? []).map(t => Date.parse(t.at)).filter(Number.isFinite);
    const newest = times.length ? Math.max(...times) : NaN;
    const days = Math.floor((now - newest) / 86400000);
    if (days >= 2) result.push(`${readableItemStage(member)} ${days}d`);
  }
  return result;
}
