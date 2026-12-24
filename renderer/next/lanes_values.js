'use strict';

const {
  readableDay, readableDeprecated, readableHours, readableItemKind, readableRoad, readableWaiting, shownBlocked,
} = require('../../pentacle-chat-core/src/services/readableLanes.ts');

// The values the lanes screens show, one rule each: the phone's `laneValues.ts`, kept to its strings and its test cases.
// Web lanes reach these in the Web normalizer's shape, so each rule also reads the fields where Web keeps them: four
// goal counts as an object (with `waiting` when the view counts are sent), a null road, and the open estimate under
// `progress`.

/** One bar: finished, being worked on, blocked (never waiting), each over the same total. */
function goalSegments(goal) {
  return { done: goal.done, moving: goal.moving ?? 0, blocked: shownBlocked(goal), total: goal.total };
}

function countsOf(lane) {
  const counts = lane.goal_counts;
  if (Array.isArray(counts) && counts.length === 4) return { tuple: counts, waiting: lane.goal_waiting ?? 0 };
  if (counts && typeof counts === 'object') return { tuple: [counts.moving, counts.blocked, counts.queued, counts.done], waiting: counts.waiting ?? lane.goal_waiting ?? 0 };
  return null;
}

/** Lane bar over the lane's named goals by class; the unplaced default goal is left out. Null when the frame has neither shape. */
function laneSegments(lane) {
  const road = lane.goal_road;
  if (typeof road === 'string' && road.length === lane.goals_total) {
    const n = letters => [...road].filter(l => letters.includes(l)).length;
    return { done: n('d'), moving: n('wm'), blocked: n('b'), total: road.length };
  }
  const counts = countsOf(lane);
  if (!counts) return null;
  const [moving, blocked, queued, done] = counts.tuple, unplaced = typeof lane.goal_classes === 'string' ? lane.goal_classes.slice(-1) : undefined;
  const less = letters => unplaced && unplaced !== '-' && letters.includes(unplaced) ? 1 : 0;
  const n = count => Math.max(0, count), parts = { done: n(done - less('d')), moving: n(moving - less('wm')), blocked: n(blocked - less('b')) };
  return { ...parts, total: parts.done + parts.moving + parts.blocked + n(queued - less('q')) + n(counts.waiting - less('x')) };
}

const left = (hours, plus) => `${hours < 1 ? '<1' : `~${Math.round(hours)}`}h${plus ? '+' : ''} left`;
/** Lane hours: the open median, "+" while some open work has no estimate. */
function laneHours(lane) {
  const source = lane.open_estimate_h !== undefined || lane.estimate_complete !== undefined ? lane : lane.progress || {};
  const median = source.open_estimate_h?.median;
  return median == null || !Number.isFinite(median) ? 'no estimate' : left(median, source.estimate_complete === false);
}
/** Goal hours: `left_h`; a goal with open items and no figure says so; a finished or empty goal shows nothing. */
function goalHours(goal) {
  return readableHours(goal.left_h) ?? (goal.total > goal.done ? 'no estimate' : null);
}

const startOfDay = at => new Date(at.getFullYear(), at.getMonth(), at.getDate()).getTime();
const WEEKDAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
/** A day in the viewer's time zone: Today, a weekday within the coming week, otherwise the date. */
function dayWord(at, now = Date.now()) {
  if (!at || !Number.isFinite(Date.parse(at))) return null;
  const day = new Date(at), ahead = Math.round((startOfDay(day) - startOfDay(new Date(now))) / 86_400_000);
  return ahead === 0 ? 'Today' : ahead > 0 && ahead < 7 ? WEEKDAYS[day.getDay()] : readableDay(at);
}
/** Goal day: a waiting goal shows when its wait ends, any other goal its ETA. */
function goalDay(stop, now = Date.now()) {
  return dayWord(stop.goalClass === 'waiting' ? stop.goal.wait?.next_check : stop.goal.eta_at, now);
}

/** Home card lead goals: the first two previews, in preview order, neither finished nor parked. */
function cardLeadGoals(lane) {
  return readableRoad(lane).filter(stop => !stop.isDefault && stop.goalClass !== 'done' && !stop.goal.parked_at).slice(0, 2);
}

/** Lane counts line from the lane's full goal list. */
function laneCounts(road) {
  const open = road.filter(stop => stop.goalClass !== 'done' && !stop.goal.parked_at);
  const n = cls => open.filter(stop => stop.goalClass === cls).length;
  return [[n('working'), 'working'], [n('blocked'), 'blocked'], [n('waiting'), 'waiting'], [open.filter(stop => stop.goal.left_h == null).length, 'not estimated']]
    .filter(([count]) => count > 0).map(([count, word]) => `${count} ${word}`).join(' · ');
}

/** A transition's day. The daemon sends calendar dates ("2026-12-17"), which are read as written, never shifted by zone. */
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
function calendarDay(at) {
  const date = typeof at === 'string' ? at.match(/^(\d{4})-(\d{2})-(\d{2})$/) : null;
  return date ? `${MONTHS[Number(date[2]) - 1]} ${Number(date[3])}` : readableDay(at);
}

const live = members => members.filter(m => !readableDeprecated(m));
const open = m => m.status !== 'completed' && m.terminal !== 'completed';
const known = m => m.worked && !m.worked.censored && m.worked.active_h != null ? m.worked.active_h : null;
const hours = h => `${h.toFixed(1)}h`;

/** The goal's meta line: start date, hours worked and the range left, each hidden when it has no value. */
function goalMeta(members, leftH) {
  const all = live(members);
  const starts = all.flatMap(m => (m.transitions ?? []).filter(t => t.status === 'in_progress').map(t => t.at)).filter(at => Number.isFinite(Date.parse(at)));
  const start = starts.length ? starts.reduce((a, b) => (Date.parse(a) <= Date.parse(b) ? a : b)) : null;
  const values = all.map(known), worked = values.filter(h => h != null);
  const workedText = worked.length ? `${hours(worked.reduce((a, b) => a + b, 0))}${values.length > worked.length ? '+' : ''} worked` : null;
  const estimated = all.filter(m => open(m) && m.estimate);
  const range = leftH != null && estimated.length
    ? `left ${Math.round(estimated.reduce((a, m) => a + m.estimate.p25, 0))}–${Math.round(estimated.reduce((a, m) => a + m.estimate.p75, 0))}h` : null;
  return [start ? `Started ${calendarDay(start)}` : null, workedText, range].filter(Boolean).join(' · ');
}

/** The goal's facts, in the originals' order; a fact with no value is left out. */
function goalFacts(members, doneWhen) {
  const all = live(members).filter(open), kind = m => readableItemKind(m);
  const blocked = all.find(m => kind(m) === 'blocked' && m.blocked_line)?.blocked_line;
  const waiting = all.find(m => readableWaiting(m) && m.expected_wait);
  // The working member's line, else the first in progress, else the first open member that has one.
  const next = all.find(m => m.seats?.some(s => s.activity === 'working'))?.next_line
    ?? all.find(m => kind(m) === 'in_progress' || m.status === 'in_progress')?.next_line ?? all.find(m => m.next_line)?.next_line;
  return [
    ['blocked', 'Blocked on', blocked],
    ['waiting', 'Waiting', waiting ? `Until ${readableDay(waiting.expected_wait.until)}. ${waiting.expected_wait.reason}` : null],
    ['when', 'Done when', doneWhen],
    ['next', 'Next', next],
  ].flatMap(([key, name, text]) => text ? [{ key, name, text }] : []);
}

/** A finished item's date and hours taken: its completion transition and its known worked hours. */
function finishedFacts(member) {
  const done = (member.transitions ?? []).filter(t => t.status === 'completed').at(-1)?.at;
  return [calendarDay(done), known(member) != null ? hours(known(member)) : null].filter(Boolean).join(' · ') || null;
}

module.exports = {
  cardLeadGoals, dayWord, finishedFacts, goalDay, goalFacts, goalHours, goalMeta, goalSegments, laneCounts, laneHours, laneSegments,
};
