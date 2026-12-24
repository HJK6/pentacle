'use strict';

const {
  derivedDefaultGoal,
  readableAge,
  readableDay,
  readableDeprecated,
  readableGoalClass,
  readableHomeCounts,
  readableHours,
  readableItemKind,
  readableItemOrder,
  readableLaneClass,
  readableLastActivity,
  readableLaneWord,
  readableLeadGoals,
  readableQueuedLine,
  readableRoad,
  readableSeatCount,
  readableSentence,
  readableTrouble,
  readableWaitDetails,
  readableWaiting,
  shownBlocked,
} = require('../../pentacle-chat-core/src/services/readableLanes.ts');
const { readableLaneSections } = require('../../pentacle-chat-core/src/services/lanesMap.ts');
const { countsTuple, laneEntries, laneInputs } = require('./lanes_input');
const { MAP_WIDTH, createLanesMap } = require('./lanes_map');
const { resolveLaneIcon } = require('./lane_icon_words');
const { drawGoalPage, drawHome, drawItemPage, drawLanePage, goalBadge, itemBadge, laneBadge, progressBadge } = require('./lanes_card');
const { createStackMotion } = require('./lanes_motion');
const { createGoalHolds, createUpdatesVisit, drawGoalHolds, drawUpdatesList, drawUpdatesTile, markShown } = require('./lanes_updates');
const { cardLeadGoals, finishedFacts, goalDay, goalFacts, goalHours, goalMeta, goalSegments, laneCounts, laneHours, laneSegments } = require('./lanes_values');
const { readableItemStage, readableLaneRowStatus } = require('../../pentacle-chat-core/src/services/webLaneStatus.ts');
const { laneSliceCount, laneSliceGroups, laneSliceStateLine } = require('../../pentacle-chat-core/src/services/laneSlices.ts');

const SECTION_ORDER = [
  { kind: 'working', label: 'Working now', limit: 6 },
  { kind: 'needs', label: 'Needs you', limit: 6 },
  { kind: 'in_progress', label: 'In progress', limit: 6 },
  { kind: 'blocked', label: 'Blocked', limit: 6 },
  { kind: 'next', label: 'Next up', limit: 6 },
  { kind: 'later', label: 'Later', limit: 6 },
  { kind: 'waiting', label: 'Waiting', limit: 6 },
  { kind: 'done', label: 'Done', limit: 8 },
];

const MEMBER_KIND_LABELS = {
  needs: 'Needs your answer',
  working: 'Working',
  next: 'Queued next',
  later: 'Queued later',
  waiting: 'Waiting',
};

const ICONS = {
  pentacle: [['path', 'M12 2.5l2.6 7.3h7.6l-6.1 4.5 2.3 7.4L12 17.2l-6.4 4.5 2.3-7.4-6.1-4.5h7.6z']],
  flask: [['path', 'M9 3h6M10 3v6l-5.5 9.5A2 2 0 0 0 6.2 21h11.6a2 2 0 0 0 1.7-2.5L14 9V3M7.5 15h9']],
  cube: [['path', 'M12 2.5l8.5 4.75v9.5L12 21.5l-8.5-4.75v-9.5zM12 12l8.5-4.75M12 12v9.5M12 12L3.5 7.25']],
  phone: [['rect', { x: 7, y: 2.5, width: 10, height: 19, rx: 2.2 }], ['path', 'M10.5 18.5h3']],
  bot: [['rect', { x: 4, y: 8, width: 16, height: 12, rx: 3 }], ['path', 'M12 8V4M9 4h6M8.5 14h.01M15.5 14h.01M9.5 17.5h5M1.5 13v3M22.5 13v3']],
  bug: [['path', 'M8.5 10.5a3.5 3.5 0 0 1 7 0v5a3.5 3.5 0 0 1-7 0zM3 13.5h5.5M15.5 13.5H21M5 8.5l3.5 2M19 8.5l-3.5 2M5 19.5l3.5-2.5M19 19.5l-3.5-2.5M10 7l-1.5-2.5M14 7l1.5-2.5']],
  truck: [['path', 'M1.5 6.5h12v10h-12zM13.5 10h4.5l3.5 3.5v3h-8z'], ['circle', { cx: 5.5, cy: 18, r: 1.8 }], ['circle', { cx: 17.5, cy: 18, r: 1.8 }]],
  wrench: [['path', 'M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z']],
  columns: [['path', 'M3 21.5h18M4 10h16M12 3l9 7H3zM6.5 10v11.5M12 10v11.5M17.5 10v11.5']],
  rocket: [['path', 'M12 2.5c3 2.5 4.5 6 4.5 10.5l-2 2.5h-5l-2-2.5C7.5 8.5 9 5 12 2.5zM9.5 13l-3 1.5-1 4 3.5-1.5M14.5 13l3 1.5 1 4-3.5-1.5M10.5 17.5l1.5 4 1.5-4'], ['circle', { cx: 12, cy: 9.5, r: 1.6 }]],
  hammer: [['path', 'M14 4l6 6-2.5 2.5-6-6zM11.5 6.5L3.5 14.5a1.6 1.6 0 0 0 0 2.2l1.8 1.8a1.6 1.6 0 0 0 2.2 0l8-8']],
  eye: [['path', 'M2 12s3.5-6.5 10-6.5S22 12 22 12s-3.5 6.5-10 6.5S2 12 2 12z'], ['circle', { cx: 12, cy: 12, r: 3 }]],
  camera: [['path', 'M3.5 8.5h3l1.5-2.5h8l1.5 2.5h3v11h-17z'], ['circle', { cx: 12, cy: 14, r: 3.2 }]],
  cursor: [['path', 'M5 3.5l14 8-6 1.5-3.5 5.5z']],
  home: [['path', 'M3.5 11.5L12 4l8.5 7.5M6 10v10.5h12V10M10 20.5v-5h4v5']],
  book: [['path', 'M3 4h6a4 4 0 0 1 3 1.5A4 4 0 0 1 15 4h6v16h-6a4 4 0 0 0-3 1.5A4 4 0 0 0 9 20H3zM12 5.5v16']],
  chart: [['path', 'M3 3v18h18M6 16l5-5 4 2 6-8']],
  shield: [['path', 'M12 2.5l9 4v6c0 5-9 9-9 9s-9-4-9-9v-6zM8 12l3 3 5-6']],
  key: [['circle', { cx: 8, cy: 8, r: 5 }], ['path', 'M11.5 11.5L21 21M16 16l3-3M18 18l3-3']],
  leaf: [['path', 'M21 3S4 1 3 12c-1 10 12 12 16 3 2-5 2-12 2-12zM5 19L17 7']],
  briefcase: [['path', 'M3 8h18v11H3zM9 8V5.5A1.5 1.5 0 0 1 10.5 4h3A1.5 1.5 0 0 1 15 5.5V8M3 13h18']],
  headset: [['path', 'M4 14v-2a8 8 0 0 1 16 0v2M4 14h3v5H5a1 1 0 0 1-1-1zM20 14h-3v5h2a1 1 0 0 1 1 1zM17 19c0 1.5-2 2.5-5 2.5']],
  film: [['path', 'M4 4h16v16H4zM8 4v16M16 4v16M4 9h4M4 15h4M16 9h4M16 15h4']],
  server: [['path', 'M4 4h16v6H4zM4 14h16v6H4zM7.5 7h.01M7.5 17h.01']],
};

function mapValue(map, key) {
  if (map instanceof Map) return map.get(key);
  return map && typeof map === 'object' ? map[key] : undefined;
}

function asArray(value) {
  return Array.isArray(value) ? value : [];
}

function inventoryLanes(inventory) {
  if (Array.isArray(inventory)) return inventory;
  return asArray(inventory && inventory.lanes);
}

function laneRead(reads, laneId, kind, goalId) {
  if (!reads || typeof reads.getRead !== 'function' || !laneId) return null;
  try { return reads.getRead(laneId, kind, goalId) || null; }
  catch (_) { return null; }
}

function readReply(read) {
  return read && read.reply && typeof read.reply === 'object' ? read.reply : null;
}

function detailGoals(reply) {
  const goals = asArray(reply && (reply.projection && reply.projection.goals || reply.goals || reply.lane && reply.lane.goals));
  // With a valid wait the reply carries view positions; show them as the inventory parser does.
  return detailViewClasses(reply) ? goals.map(goal => Number.isSafeInteger(goal.view_pos) ? { ...goal, pos: goal.view_pos } : goal) : goals;
}

function detailViewClasses(reply) {
  const value = reply && reply.projection && reply.projection.goal_view_classes;
  return typeof value === 'string' && /^[dwmbqx]*[dwmbqx-]$/.test(value) ? value : null;
}

function detailMembers(reply) {
  return asArray(reply && (reply.members || reply.projection && reply.projection.members));
}

function detailDefaultGoal(reply) {
  return reply && (reply.projection && reply.projection.default_goal || reply.lane && reply.lane.default_goal) || null;
}

function detailGoalClasses(reply) {
  const value = detailViewClasses(reply) || reply && (reply.projection && reply.projection.goal_classes || reply.goal_classes);
  return typeof value === 'string' ? value : null;
}

function capped(lane) {
  const sent = asArray(lane && lane.goals);
  return Number(lane && lane.goals_total || sent.length) > sent.length;
}

function goalLetter(lane, index) {
  return typeof lane.goal_classes === 'string' ? lane.goal_classes[index] : undefined;
}

// A goal's fresh letter: by its id in the preview, else by its place on the road as the lane page reads it, never by an
// index into a shorter preview (the phone's useLiveGoalRoad, F7).
function liveGoalLetter(lane, goal) {
  const index = asArray(lane.goals).findIndex(item => item.goal_id === goal.goal_id);
  if (index >= 0) return goalLetter(lane, index);
  if (typeof lane.goal_road === 'string' && Number.isSafeInteger(goal.pos)
    && goal.pos >= 0 && goal.pos < lane.goal_road.length) return lane.goal_road[goal.pos];
  return undefined;
}

function classLetter(goalClass) {
  return ({ done: 'd', working: 'w', moving: 'm', blocked: 'b', queued: 'q', waiting: 'x' })[goalClass] || 'q';
}

function completeGoalClasses(lane, goals, defaultGoal, reply) {
  const detailClasses = detailGoalClasses(reply);
  const sentGoals = asArray(lane && lane.goals);
  const letters = goals.map((goal, index) => {
    if (typeof lane.goal_road === 'string' && Number.isSafeInteger(goal.pos)
      && goal.pos >= 0 && goal.pos < lane.goal_road.length) return lane.goal_road[goal.pos];
    if (detailClasses && detailClasses.length >= goals.length) return detailClasses[index];
    const sentIndex = sentGoals.findIndex(sent => sent.goal_id === goal.goal_id);
    if (sentIndex >= 0) return goalLetter(lane, sentIndex) || classLetter(readableGoalClass(goal));
    return classLetter(readableGoalClass(goal));
  });
  const frameDefaultLetter = goalLetter(lane, sentGoals.length);
  const detailDefaultLetter = detailClasses && detailClasses.length > goals.length ? detailClasses[goals.length] : null;
  const defaultLetter = defaultGoal
    ? (detailDefaultLetter && detailDefaultLetter !== '-' ? detailDefaultLetter : null)
      || (frameDefaultLetter && frameDefaultLetter !== '-' ? frameDefaultLetter : null)
      || classLetter(readableGoalClass(defaultGoal))
    : '-';
  return `${letters.join('')}${defaultLetter}`;
}

function laneClass(lane) {
  // A normalized road can be null after validation. Do not let the helper's legacy
  // fallback pass that null to readableRoad; derive only the lane class from goals.
  if (lane && lane.goal_road === null && !lane.goal_classes && !lane.goal_counts && !lane.parked && lane.state !== 'paused' && lane.activity !== 'working') {
    return asArray(lane.goals).some(goal => readableGoalClass(goal) === 'moving') ? 'moving' : 'idle';
  }
  const counts = lane && lane.goal_counts;
  const helperLane = counts && !Array.isArray(counts) && typeof counts === 'object'
    ? { ...lane, goal_counts: [counts.moving, counts.blocked, counts.queued, counts.done] }
    : lane || {};
  return readableLaneClass(helperLane);
}

function questionsForLane(questions, laneId) {
  return asArray(mapValue(questions && questions.byLane, laneId));
}

function questionsForGoal(questions, laneId, goalId) {
  const byLane = mapValue(questions && questions.byGoal, laneId);
  return asArray(mapValue(byLane, goalId));
}

function questionsForSpec(questions, specId) {
  return asArray(mapValue(questions && questions.bySpec, specId));
}

function previewMembers(lane) {
  return asArray(lane && lane.progress && lane.progress.members);
}

function previewMembersComplete(lane) {
  const members = previewMembers(lane);
  const total = lane && lane.progress && lane.progress.members_total;
  return Number.isFinite(total) && total >= 0 && total <= members.length;
}

function readForLane(reads, lane, kind, goalId) {
  return laneRead(reads, lane && lane.lane_id, kind, goalId);
}

function fullGoalsFor(lane, reads, goalId) {
  const candidates = [
    readReply(readForLane(reads, lane, 'members')),
    readReply(readForLane(reads, lane, 'goal', goalId)),
    readReply(readForLane(reads, lane, 'goals')),
  ];
  for (const reply of candidates) {
    const goals = detailGoals(reply);
    if (goals.length) return { goals, reply };
  }
  return { goals: asArray(lane && lane.goals), reply: null };
}

function fullMembersFor(lane, reads, goalId) {
  const candidates = [
    readReply(readForLane(reads, lane, 'goal', goalId)),
    readReply(readForLane(reads, lane, 'members')),
  ];
  for (const reply of candidates) {
    const members = detailMembers(reply);
    if (reply && (members.length || Number(reply.members_total) === 0)) return { members, reply };
  }
  return { members: previewMembers(lane), reply: null };
}

function defaultGoalFor(lane, detailReply, members, completeMembers) {
  return detailDefaultGoal(detailReply) || lane.default_goal || derivedDefaultGoal(lane, members, completeMembers) || null;
}

function orderStops(lane, goals, defaultGoal, reply) {
  const classes = completeGoalClasses(lane, goals, defaultGoal, reply);
  if (typeof lane.goal_road === 'string') {
    const roadLane = { ...lane, goals, goal_classes: classes, default_goal: defaultGoal || null };
    return readableRoad(roadLane, { defaultGoal: defaultGoal || undefined });
  }
  const stops = goals.map((goal, index) => ({
    goal,
    goalClass: readableGoalClass(goal, classes[index]),
    isDefault: false,
    number: null,
    position: null,
  }));
  if (defaultGoal && Number(defaultGoal.total) > 0) {
    const defaultClass = readableGoalClass(defaultGoal, classes[goals.length]);
    if (defaultClass !== 'done') {
      stops.push({
        goal: { ...defaultGoal, goal_id: null, title: lane.title, rank: Number.MAX_SAFE_INTEGER },
        goalClass: defaultClass,
        isDefault: true,
        number: null,
        position: null,
      });
    }
  }
  return stops;
}

function progressFor(goal, detailHeld) {
  if (!detailHeld || !goal || !Number.isFinite(Number(goal.done)) || !Number.isFinite(Number(goal.total))) return null;
  const total = Math.max(0, Number(goal.total));
  const done = Math.min(total, Math.max(0, Number(goal.done)));
  const blocked = Math.min(shownBlocked(goal), total - done);
  return {
    done,
    total,
    blocked,
    donePercent: total ? done / total * 100 : 0,
    blockedPercent: total ? blocked / total * 100 : 0,
    text: `${done}/${total}`,
  };
}

function readFailure(read) {
  return !!read && read.status === 'failed';
}

function memberSections(members, expanded, keyPrefix, questions = {}, now = Date.now()) {
  const visible = asArray(members).filter(member => !readableDeprecated(member));
  const classified = visible.map((member, index) => ({ member, kind: readableItemKind(member), index }));
  return SECTION_ORDER.flatMap(section => {
    const rows = classified.filter(row => row.kind === section.kind).map(({ member }) => ({
      member,
      title: member.title || null,
      stage: readableItemStage(member),
      right: section.kind === 'done' ? readableDay(member.progress_at) : readableAge(member.progress_at, now),
      kind: section.kind,
      question: Number(member.open_questions && member.open_questions.count || 0) > 0 || questionsForSpec(questions, member.spec_id).length > 0,
      sentence: section.kind === 'later' || section.kind === 'done' ? readableQueuedLine(member) : readableSentence(member),
      compact: section.kind === 'later' || section.kind === 'done',
    }));
    if (!rows.length) return [];
    const key = `${keyPrefix}:${section.kind}`;
    const isOpen = expanded && expanded.has(key);
    const showAll = expanded && expanded.has(`${key}:all`);
    const shownRows = section.kind === 'done'
      ? (showAll ? rows : isOpen ? rows.slice(0, section.limit) : [])
      : (isOpen ? rows : rows.slice(0, section.limit));
    return [{
      kind: section.kind,
      label: section.label,
      rows: shownRows,
      count: rows.length,
      more: Math.max(0, rows.length - shownRows.length),
      expanded: !!isOpen,
      showAll: !!showAll,
      key,
      limit: section.limit,
    }];
  });
}

function answeredValue(questions, specId) {
  return mapValue(questions && questions.youSaidBySpec, specId) || null;
}

function memberForSpec(lane, reads, route) {
  const details = fullMembersFor(lane, reads, route.goalId);
  const member = details.members.find(row => row.spec_id === route.specId)
    || previewMembers(lane).find(row => row.spec_id === route.specId)
    || null;
  return { member, reply: details.reply, detailHeld: !!details.reply };
}

/** Goal classes in the order the lane screen groups them. */
const GOAL_GROUPS = [['working', 'Working now'], ['moving', 'In progress'], ['blocked', 'Blocked'], ['queued', 'Up next'], ['waiting', 'Waiting']];

/** A failed read in the phone's words. */
function readErrorText(read) {
  const message = String(read && (read.error && (read.error.message || read.error)) || '');
  if (message === 'Incomplete member list. Please retry.') return message;
  return /timed?\s*out|timeout/i.test(message) ? 'Request timed out' : 'Lane details unavailable';
}

/** The updates list of all lanes or of one lane; the list itself is drawn by the updates module. */
function updatesView(lanes, route) {
  const lane = route.laneId ? lanes.find(item => item.lane_id === route.laneId) || null : null;
  const view = lane ? laneInputs([lane], {})[0].lane : null;
  return {
    level: 'updates', laneId: route.laneId || null, lane,
    head: { kind: 'updates', title: 'Updates', crumb: lane ? lane.title : 'All lanes', sub: null, tone: 'green', subject: view, segments: lane ? laneSegments(lane) : null },
  };
}

/** A goal row of the lane screen: its mark, title and age, its newest line, and a bar with hours and day. */
function goalRowModel(stop, now) {
  const goal = stop.goal;
  return {
    key: stop.isDefault ? 'default' : goalKey(goal.goal_id),
    goalId: stop.isDefault ? null : goal.goal_id,
    isDefault: !!stop.isDefault,
    title: goal.title,
    goalClass: stop.goalClass,
    mark: GOAL_MARK[stop.goalClass],
    age: readableAge(goal.progress_at, now),
    line: goal.latest_update && goal.latest_update.text || goal.summary_line || null,
    segments: goalSegments(goal),
    hours: goalHours(goal),
    day: goalDay(stop, now),
    stop,
  };
}

/** The lane's slices read, or none when the reads cannot read slices. */
function slicesRead(reads, laneId) {
  if (!reads || typeof reads.getSlices !== 'function') return { status: 'idle', slices: null, waiting: false };
  try { return reads.getSlices(laneId) || { status: 'idle', slices: null, waiting: false }; } catch (_) { return { status: 'idle', slices: null, waiting: false }; }
}

/** Open goals in state order without state headings, then the Parked and Finished folds, each in the road's order. */
function goalSections(stops, now) {
  const openStops = stops.filter(stop => stop.goalClass !== 'done' && !stop.goal.parked_at);
  return {
    groups: GOAL_GROUPS.map(([goalClass, name]) => ({ goalClass, name, rows: openStops.filter(stop => stop.goalClass === goalClass).map(stop => goalRowModel(stop, now)) }))
      .filter(group => group.rows.length),
    parkedGoals: stops.filter(stop => stop.goalClass !== 'done' && stop.goal.parked_at).map(stop => ({ ...goalRowModel(stop, now), word: `parked ${stop.goal.parked_at}` })),
    finishedGoals: stops.filter(stop => stop.goalClass === 'done').map(stop => { const day = readableDay(stop.goal.progress_at); return { ...goalRowModel(stop, now), word: day ? `done ${day}` : 'done' }; }),
  };
}

/** Remembered slices without the links of goals that are not among the lane's goals now. */
function forgetDeparted(slices, stops) {
  const present = new Set(stops.filter(stop => !stop.isDefault).map(stop => stop.goal.goal_id));
  return { slices: slices.slices, links: new Map([...slices.links].filter(([goalId]) => present.has(goalId))) };
}

/** A slice heading and, when opened, its goals: the count is every goal in it, the state line its open goals' states. */
function sliceModel({ slice, goals }, now) {
  const sections = goalSections(goals, now);
  return {
    sliceId: slice.slice_id,
    name: slice.name,
    count: laneSliceCount(goals.length),
    stateLine: laneSliceStateLine(goals.map(stop => stop.goalClass !== 'done' && stop.goal.parked_at ? 'parked' : stop.goalClass)),
    rows: sections.groups.flatMap(group => group.rows),
    parkedGoals: sections.parkedGoals,
    finishedGoals: sections.finishedGoals,
  };
}

function laneDetailView(lane, reads, questions, now, expanded, inventory, current = true, feed = false, screen = null) {
  const membersRead = readForLane(reads, lane, 'members');
  const detail = fullMembersFor(lane, reads);
  const detailHeld = !!detail.reply;
  // Slices answered for the lane's current pair; while a new read is out, or the connection is lost until the next one, a
  // page already drawn keeps the slices it showed.
  // Its first draw waits for the read, at most two seconds after the detail is ready, and a drawn page never waits again.
  const sliceRead = slicesRead(reads, lane.lane_id);
  const drawn = !!(screen && screen.drawn);
  const remembered = (sliceRead.status === 'loading' || sliceRead.status === 'stale') && drawn;
  const laneSlices = sliceRead.status === 'held' ? sliceRead.slices : remembered ? screen.slices : null;
  const slicesWait = detailHeld && !drawn && !!sliceRead.waiting;
  const membersComplete = detailHeld || previewMembersComplete(lane);
  // A goals-only reply can drive the root attention row, but the open lane view
  // waits for its members read before replacing the inventory preview.
  const goals = detail.reply ? detailGoals(detail.reply) : asArray(lane.goals);
  const defaultGoal = defaultGoalFor(lane, detail.reply, detail.members, membersComplete);
  const stops = orderStops(lane, goals, defaultGoal, detail.reply).map(stop => {
    const isDefault = !!stop.isDefault;
    const goalId = isDefault ? null : stop.goal.goal_id;
    const group = isDefault ? questionsForLane(questions, lane.lane_id).filter(item => item.placement && item.placement.kind === 'lane')
      : questionsForGoal(questions, lane.lane_id, goalId);
    const goalMembers = isDefault ? detail.members.filter(member => !member.goal_id)
      : detail.members.filter(member => member.goal_id === goalId);
    return {
      goal: stop.goal,
      goalId,
      isDefault,
      goalClass: stop.goalClass,
      position: typeof lane.goal_road === 'string' ? stop.position : null,
      number: typeof lane.goal_road === 'string' ? stop.number : null,
      question: group.length > 0 || (isDefault
        ? previewMembers(lane).some(member => !member.goal_id && Number(member.open_questions && member.open_questions.count || 0) > 0)
        : previewMembers(lane).some(member => member.goal_id === goalId && Number(member.open_questions && member.open_questions.count || 0) > 0)),
      parkedAt: detailHeld ? stop.goal.parked_at : null,
      progress: progressFor(stop.goal, detailHeld),
      blockedCount: detailHeld && shownBlocked(stop.goal) > 0 ? Math.min(shownBlocked(stop.goal), Math.max(0, Number(stop.goal.total || 0) - Number(stop.goal.done || 0))) : 0,
      members: goalMembers,
      sections: isDefault && membersComplete
        ? memberSections(goalMembers, expanded, `goal:${lane.lane_id}:default`, questions, now)
        : [],
    };
  });
  const sentCount = asArray(lane.goals).length;
  const isCapped = capped(lane);
  const unknownMore = isCapped && !detail.reply ? Math.max(0, Number(lane.goals_total || sentCount) - sentCount) : 0;
  const defaultStop = stops.find(stop => stop.isDefault);
  const looseDone = membersComplete && !defaultStop ? detail.members.filter(member => !member.goal_id && (member.status === 'completed' || member.terminal === 'completed') && !readableDeprecated(member)) : [];
  const input = laneInputs([lane], questions)[0];
  const cls = input.cls;
  const project = lane.project_id ? asArray(inventory && inventory.projects).find(item => item.project_id === lane.project_id && asArray(item.lanes).includes(lane.lane_id)) : null;
  const ago = at => { const age = readableAge(at, now); return age ? (age === 'now' ? 'now' : `${age} ago`) : null; };
  const lifecycle = readableLaneRowStatus(lane).lifecycle || '';
  const parkedDay = readableDay(lane.parked && lane.parked.at);
  const age = parkedDay ? `${lifecycle.toLowerCase()} ${parkedDay}` : lane.state === 'paused'
    ? [lifecycle.toLowerCase(), readableAge(lane.state_at, now)].filter(Boolean).join(' · ') : ago(lane.progress_at);
  const sub = [lifecycle, readableLaneWord(input.lane), age].filter(Boolean).join(' · ');
  const laneAge = age;
  const leadIds = new Set(readableLeadGoals(input.lane, stops).map(stop => stop.goal.goal_id));
  const items = new Map(stops.map(stop => [stop, readableItemOrder(stop.members)]));
  const failed = readFailure(membersRead);
  // What the page remembers forgets the links of goals no longer on the road, so a goal that leaves and comes back while
  // a read is out is drawn in no slice until the answer decides.
  const shownSlices = remembered && laneSlices ? forgetDeparted(laneSlices, stops) : laneSlices;
  const sliced = laneSliceGroups(stops, shownSlices, stop => stop.isDefault ? null : stop.goal.goal_id);
  const loose = goalSections(sliced.loose, now);
  return {
    // As the phone's lane screen: the page waits for its members read, then shows the lead, the bar and the goals by state.
    state: detailHeld ? (slicesWait ? 'loading' : 'ready') : !current ? 'waiting' : failed ? 'error' : 'loading',
    error: failed ? readErrorText(membersRead) : null,
    leadText: lane.parked && lane.parked.reason || lane.latest_update && lane.latest_update.text || lifecycle,
    segments: laneSegments(lane),
    hours: laneHours(lane),
    countsLine: membersComplete ? laneCounts(stops) : '',
    // Slice headings in the order the service sent them, then the goals in no slice as today.
    slices: sliced.groups.map(group => sliceModel(group, now)),
    shownSlices,
    groups: loose.groups,
    parkedGoals: loose.parkedGoals,
    finishedGoals: loose.finishedGoals,
    tile: feed ? { id: `updates-tile-${lane.lane_id}`, laneId: lane.lane_id, count: Number(lane.updates_new) || 0, row: lane.latest_update || null } : null,
    head: {
      kind: 'lane', title: lane.title, crumb: project ? project.title : null,
      sub: [lifecycle, readableLaneWord(input.lane), laneAge].filter(Boolean).join(' · '), tone: input.cls === 'working' ? 'green' : null,
      segments: laneSegments(lane), quiet: QUIET(input.cls), subject: input.lane,
    },
    level: 'lane',
    lane,
    laneClass: laneClass(lane),
    cls,
    view: input.lane,
    projectTitle: project ? project.title : null,
    crumb: [project ? project.title : null, sub].filter(Boolean).join(' · '),
    working: input.working,
    leadIds,
    parkedReason: lane.parked && lane.parked.reason ? lane.parked.reason : null,
    items,
    complete: membersComplete,
    stateLine: [readableLaneRowStatus(lane).lifecycle,
      lane.state === 'paused' && lane.parked?.reason ? lane.parked.reason : null,
      readableAge(lane.state === 'paused' ? lane.state_at : lane.progress_at, now)].filter(Boolean).join(' · '),
    questions: questionsForLane(questions, lane.lane_id),
    stops,
    more: unknownMore,
    retry: readFailure(membersRead),
    detailHeld,
    finishedEarlierCount: looseDone.length,
    finishedEarlierMembers: looseDone,
    finishedEarlierRows: looseDone.map(member => itemRowModel(member, now)),
    finishedEarlierOpen: false,
    readStatus: membersRead && membersRead.status || 'idle',
  };
}

/** A fresh goal that is not worked on rules out stale working seats from an older detail page (C4). */
function memberForGoal(member, working) {
  if (working) return member;
  return { ...member,
    seats: Array.isArray(member.seats) ? member.seats.map(seat => seat && seat.activity === 'working' ? { ...seat, activity: 'idle' } : seat) : member.seats,
    lead_seat: member.lead_seat && member.lead_seat.activity === 'working' ? { ...member.lead_seat, activity: 'idle' } : member.lead_seat };
}

const memberTitle = member => member.title || member.spec_id;
const yellowKind = kind => kind === 'blocked' || kind === 'needs';

/** An item row: its kind, title, the right-hand fact, one sentence and its checks while open. */
function itemRowModel(member, now) {
  const kind = readableItemKind(member);
  const done = kind === 'done', notStarted = kind === 'next' || kind === 'later';
  // A blocked row says where the item stands; its reason is the goal's Blocked on fact.
  const sentence = done ? null : kind === 'later' || kind === 'waiting' ? readableQueuedLine(member) ?? member.status_line ?? null
    : kind === 'blocked' ? member.status_line || readableSentence(member) : readableSentence(member);
  const estimate = readableHours(member.estimate && member.estimate.median);
  const right = done ? finishedFacts(member) : notStarted ? (estimate ? estimate.replace(' left', '') : null) : readableAge(member.progress_at, now);
  const checks = !done && !notStarted && member.ac_total ? { done: member.ac_checked ?? 0, total: member.ac_total, label: ` checks${estimate ? ` · ${estimate}` : ''}`, hatch: kind === 'blocked' } : null;
  return { specId: member.spec_id, title: memberTitle(member), kind, sentence: sentence || null, right, checks, yellow: yellowKind(kind) };
}

/** Item groups of the goal screen, in the phone's order, each with its tone and how many show before Show more. */
const ITEM_GROUPS = [
  { id: 'needs', name: 'Needs you', kinds: ['needs'], tone: 'yellow', cap: 6 },
  { id: 'working', name: 'Working now', kinds: ['working'], tone: 'green', cap: 6 },
  { id: 'blocked', name: 'Blocked', kinds: ['blocked'], tone: 'yellow', cap: 6 },
  { id: 'waiting', name: 'Waiting', kinds: ['waiting'], tone: 'muted', cap: 6 },
  { id: 'in_progress', name: 'In progress', kinds: ['in_progress'], tone: 'muted', cap: 6 },
  { id: 'next', name: 'Not started', kinds: ['next', 'later'], tone: 'muted', cap: 6 },
  { id: 'done', name: 'Done', kinds: ['done'], tone: 'muted', cap: 3 },
];
const GOAL_WORD = { working: 'Working now', moving: 'In progress', blocked: 'Blocked', waiting: 'Waiting', queued: 'Up next', done: 'Done' };

function goalDetailView(lane, route, reads, questions, expanded, now, current = true, feed = false) {
  const goalId = route.goalId == null ? null : route.goalId;
  const goalRead = goalId ? readForLane(reads, lane, 'goal', goalId) : readForLane(reads, lane, 'members');
  const goalReply = readReply(goalRead);
  const full = fullGoalsFor(lane, reads, goalId);
  const members = fullMembersFor(lane, reads, goalId);
  const defaultGoal = defaultGoalFor(lane, members.reply || goalReply || full.reply, members.members, !!members.reply);
  const selected = goalReply && goalReply.projection && goalReply.projection.selected_goal;
  const listed = goalId ? full.goals.find(item => item.goal_id === goalId) || null : null;
  const goal = goalId ? (selected ? { ...(listed || {}), ...selected } : listed) : defaultGoal;
  const goalTitle = goal && goal.title || route.goalTitle || (goalId ? null : lane.title);
  const goalClass = goal ? readableGoalClass(goal, goalId ? liveGoalLetter(lane, { ...goal, goal_id: goalId }) : goalLetter(lane, asArray(lane.goals).length)) : null;
  const complete = !!members.reply;
  const selectedMembers = complete ? members.members.filter(member => !readableDeprecated(member) && (goalId ? member.goal_id === goalId : !member.goal_id)) : [];
  // With the goal's class known and not working, members that still say working are stale.
  const goalMembers = selectedMembers.map(member => memberForGoal(member, !goalClass || goalClass === 'working'));
  const ordered = readableItemOrder(goalMembers);
  const of = kinds => ordered.filter(row => kinds.includes(row.kind)).map(row => itemRowModel(row.member, now));
  const parked = selected && selected.parked;
  const age = goal ? readableAge(goal.progress_at, now) : null;
  const word = parked ? `Parked ${parked.at}` : goalClass ? GOAL_WORD[goalClass] : null;
  const stopLike = goal ? { goal, goalClass } : null;
  return {
    level: 'goal',
    lane,
    goal,
    goalId,
    isDefault: goalId == null,
    title: goalTitle,
    goalClass,
    parkedLine: parked ? `Parked ${parked.at} · ${parked.reason}` : null,
    summary: goal && goal.summary_line || null,
    complete,
    segments: goal ? goalSegments(goal) : null,
    hours: goal ? goalHours(goal) : null,
    day: stopLike ? goalDay(stopLike, now) : null,
    meta: complete && goal ? goalMeta(goalMembers, goal.left_h) : '',
    facts: complete && goal ? goalFacts(goalMembers, goal.done_when) : [],
    itemGroups: ITEM_GROUPS.map(group => ({ ...group, rows: of(group.kinds) })).filter(group => group.rows.length),
    live: current && (goalClass === 'working' || ordered.some(row => row.kind === 'working')),
    holds: feed && goalId ? { laneId: lane.lane_id, goalId } : null,
    questions: goalId ? questionsForGoal(questions, lane.lane_id, goalId)
      : questionsForLane(questions, lane.lane_id).filter(item => item.placement && item.placement.kind === 'lane'),
    error: readFailure(goalRead) ? readErrorText(goalRead) : null,
    readStatus: goalRead && goalRead.status || 'idle',
    head: {
      kind: 'goal', title: goalTitle || '', crumb: lane.title, sub: [word, age].filter(Boolean).join(' · '),
      tone: goalClass === 'blocked' ? 'yellow' : goalClass === 'working' ? 'green' : null, goal, goalClass,
    },
    now,
  };
}

const LATEST_EVENT = { review_passed: 'Review passed', review_failed: 'Review failed', reported_done: 'Lead reported done' };

function specDetailView(lane, route, reads, questions, now) {
  const { member, reply, detailHeld } = memberForSpec(lane, reads, route);
  const detailRead = route.goalId ? readForLane(reads, lane, 'goal', route.goalId) : readForLane(reads, lane, 'members');
  const routeGoalTitle = route.goalTitle || (route.goalId && asArray(lane.goals).find(goal => goal.goal_id === route.goalId)?.title) || null;
  const base = {
    level: 'spec', lane, specId: route.specId, member, routeGoalId: route.goalId || null, routeGoalTitle,
    title: member ? memberTitle(member) : route.specTitle || null,
    questions: questionsForSpec(questions, route.specId),
    youSaid: answeredValue(questions, route.specId),
    error: readFailure(detailRead) ? readErrorText(detailRead) : null,
    readStatus: detailRead && detailRead.status || 'idle',
  };
  if (!member) return { ...base, head: { kind: 'item', title: base.title || '', crumb: routeGoalTitle || lane.title, sub: null, tone: 'green' } };
  const kind = readableItemKind(member);
  const stage = readableItemStage(member);
  const waiting = readableWaiting(member);
  const blocked = member.status === 'blocked' && !waiting;
  const wait = readableWaitDetails(member);
  const seats = readableSeatCount(member);
  const worked = member.worked && Number.isFinite(member.worked.active_h) ? `${member.worked.active_h.toFixed(1)}h worked` : null;
  const event = member.latest_event;
  const latest = event && LATEST_EVENT[event.kind] && (!member.progress_at || Date.parse(event.at) > Date.parse(member.progress_at))
    ? `${LATEST_EVENT[event.kind]} · ${readableAge(event.at, now)} ago` : null;
  const estimate = readableHours(member.estimate && member.estimate.median);
  const criteria = asArray(member.criteria);
  const laneMembers = fullMembersFor(lane, reads, route.goalId).members;
  const recent = asArray(member.recent).map(entry => {
    const owner = laneMembers.find(row => row.spec_id === entry.spec_id) || (entry.spec_id === member.spec_id ? member : null);
    const text = entry.kind === 'note' ? entry.text : entry.kind === 'checks' ? `${entry.count ?? 0} checks passed`
      : entry.kind === 'done' ? owner ? `✓ ${memberTitle(owner)}` : null : entry.text ? `Blocked · ${entry.text}` : 'Blocked';
    if (!text) return null;
    const age = readableAge(entry.at, now);
    return `${text}${age ? ` · ${age}` : ''}`;
  }).filter(Boolean);
  const facts = [
    ['now', 'Now', member.status_line],
    ['latest', 'Latest', latest],
    ['waiting', 'Waiting', wait.waiting],
    ['review', 'Review', wait.waitReturned],
    ['blocked', 'Reason', member.status === 'blocked' && !base.youSaid ? member.blocked_line : null],
    ['unblocks', 'Unblocks', asArray(member.unblocks).map(item => item.title).filter(Boolean).join(', ')],
    ['next', 'Next', wait.next],
    ['shipped', 'Shipped', member.shipped ? String(member.shipped.report_id ?? 'Verified') : null],
  ].filter(([, , text]) => text).map(([key, name, text]) => ({ key, name, text, yellow: (key === 'blocked' && !waiting) || key === 'review' }));
  return {
    ...base,
    kind,
    stage,
    stageTone: blocked || (member.status === 'waiting' && !waiting) ? 'yellow' : 'green',
    meta: [worked, seats].filter(Boolean).join(' · '),
    summary: member.summary_line || null,
    checks: member.ac_total != null && member.ac_checked != null
      ? { done: member.ac_checked, total: member.ac_total, label: ` checks${estimate ? ` · ${estimate}` : ''}`, hatch: blocked } : null,
    trouble: readableTrouble(member, now).join(' · ') || null,
    facts,
    checksLeft: !!member.ac_total,
    criteriaLeft: criteria.filter(item => item.disposition === 'open'),
    // Only done criteria have passed (C3).
    criteriaPassed: criteria.filter(item => item.disposition === 'done'),
    recent,
    detailHeld,
    head: {
      kind: 'item', title: memberTitle(member), crumb: routeGoalTitle || lane.title,
      sub: kind === 'done' ? [stage && stage.toLowerCase(), readableDay(member.progress_at)].filter(Boolean).join(' ') : (readableAge(member.progress_at, now) ? `${readableAge(member.progress_at, now)} ago` : null),
      tone: kind === 'working' ? 'green' : null, badgeTone: yellowKind(kind) ? 'yellow' : kind === 'done' || kind === 'later' ? 'muted' : 'green',
    },
  };
}

const CLASS_WORDS = { working: 'working', moving: 'in progress', idle: 'idle', paused: 'paused' };
const QUIET = cls => cls === 'idle' || cls === 'paused' || cls === 'parked';
/** The item mark a goal's class shows, as on the phone. */
const GOAL_MARK = { working: 'working', moving: 'in_progress', blocked: 'blocked', waiting: 'waiting', queued: 'next', done: 'done' };
const goalKey = goalId => goalId ?? 'default';

/** The fields of a goals/members reply that replace a lane's sent goals, as the phone's `projection` does. */
function replyLaneFields(reply, goals) {
  const source = reply && (reply.projection || reply.lane || reply) || {};
  const fields = { goals, goals_total: goals.length };
  if (typeof source.goal_classes === 'string') fields.goal_classes = source.goal_classes;
  if (typeof source.goal_road === 'string') fields.goal_road = source.goal_road;
  const counts = countsTuple(source.goal_counts);
  if (counts) fields.goal_counts = counts;
  const defaultGoal = detailDefaultGoal(reply);
  if (defaultGoal) fields.default_goal = defaultGoal;
  return fields;
}

/** A lead goal line on a home card: its mark, title and "~6h · Today", or "blocked". */
function leadLine(stop, now) {
  const left = goalHours(stop.goal);
  return {
    key: goalKey(stop.goal.goal_id),
    goalId: stop.goal.goal_id,
    title: stop.goal.title,
    goalClass: stop.goalClass,
    mark: GOAL_MARK[stop.goalClass],
    blocked: stop.goalClass === 'blocked',
    // The card's short form drops "left".
    hours: left && left.endsWith(' left') ? left.slice(0, -5) : left,
    day: goalDay(stop, now),
  };
}

/** One lane card of the first page, from the inventory alone: home makes no detail request. */
function homeCard(input, now, classWord, feed) {
  const lane = input.source, view = input.lane;
  const age = [classWord, readableLaneWord(view), readableAge(input.cls === 'paused' ? view.state_at : view.progress_at, now)].filter(Boolean).join(' · ');
  return {
    laneId: lane.lane_id,
    lane,
    view,
    cls: input.cls,
    quiet: QUIET(input.cls),
    question: input.question,
    age,
    line: lane.latest_update && lane.latest_update.text || readableLaneRowStatus(lane).lifecycle || '',
    segments: laneSegments(lane),
    hours: laneHours(lane),
    // Lead goals show only while the daemon advertises the feed, as on the phone.
    lead: feed ? cardLeadGoals(view).map(stop => leadLine(stop, now)) : [],
    working: input.working,
  };
}

function entryCard(entry, cards, now) {
  return {
    id: entry.id,
    title: entry.title,
    cls: entry.cls,
    question: entry.question,
    stamp: entry.stamp,
    age: readableAge(entry.stamp, now),
    project: entry.project,
    glyphSubject: entry.project ? { ...entry.lanes[0].lane, icon: entry.project.icon } : null,
    lanes: entry.lanes.map(member => cards.get(member.lane.lane_id)),
    members: entry.lanes,
  };
}

/** A folded lane's row: a quiet lane says its last activity's age, a parked lane its parked day. */
function foldRowModel(input, now) {
  const view = input.lane;
  return {
    laneId: input.source.lane_id,
    title: input.source.title,
    view,
    cls: input.cls,
    question: input.question,
    when: input.cls === 'parked' ? readableDay(input.source.parked && input.source.parked.at) : readableAge(readableLastActivity(view, input.cls), now),
  };
}

const SECTION_NAMES = { working: 'Working now', moving: 'In progress', idle: 'Idle', paused: 'Paused' };

/** The head's counts: working, in progress when any, needs you when any, quiet. */
function homeCountsLine(inputs) {
  const counts = readableHomeCounts(inputs.map(input => input.cls));
  const needs = inputs.filter(input => input.cls !== 'parked' && input.question).length;
  return [`${counts.working} working`, counts.moving ? `${counts.moving} in progress` : null, needs ? `${needs} needs you` : null, `${counts.quiet} quiet`].filter(Boolean).join(' · ');
}

function buildHome({ inventory, lanes, questions, now, current, held, feed }) {
  const inputs = laneInputs(lanes, questions);
  const entries = laneEntries(inventory, inputs);
  const sections = readableLaneSections(entries, held);
  const entryOf = new Map();
  for (const entry of entries) for (const member of entry.lanes) entryOf.set(member.lane.lane_id, entry);
  const cards = new Map(inputs.map(input => {
    const entry = entryOf.get(input.source.lane_id);
    // Inside a project's group a lane whose class differs from the group's says its class first.
    const classWord = entry && entry.project && entry.cls !== input.cls ? CLASS_WORDS[input.cls] : undefined;
    return [input.source.lane_id, homeCard(input, now, classWord, feed)];
  }));
  const latest = inventory && !Array.isArray(inventory) ? inventory.latest_update || null : null;
  const workIndex = inventory && !Array.isArray(inventory) ? inventory.work_index : null;
  return {
    level: 'all',
    inputs,
    entries,
    // The busy sections show cards; quiet and parked lanes fold into small rows.
    sections: sections.slice(0, 2).map(section => ({ cls: section.cls, name: SECTION_NAMES[section.cls], count: section.entries.length, entries: section.entries.map(entry => entryCard(entry, cards, now)), raw: section })),
    quiet: sections.slice(2).flatMap(section => section.entries.flatMap(entry => entry.lanes)).map(input => foldRowModel(input, now)),
    parked: inputs.filter(input => input.cls === 'parked').map(input => foldRowModel(input, now)),
    held: sections,
    countsLine: homeCountsLine(inputs),
    banner: workIndex && workIndex.available === false ? `DATA AS OF ${workIndex.snapshot_at || 'unknown'}` : null,
    empty: current && lanes.length === 0,
    tile: feed ? { id: 'updates-tile-all', laneId: null, count: Number(inventory && inventory.updates_new) || 0, row: latest, sub: latest && latest.lane_title } : null,
    latest,
    cards,
  };
}

const drawnKey = (kind, goalId) => `${kind}\u0000${goalId || ''}`;

/**
 * The lane's reads as a drawn page sees them: while connected, a read that holds no answer of the lane's current pair,
 * whatever its status (out again, failed, or not yet restarted inside an inventory update or in a hidden tab), gives the
 * answer the page last drew, so the page keeps what it showed until the new answer replaces it in one draw. The
 * controller still holds only answers of the lane's current pair; only the page draws the older one.
 */
function drawnReads(reads, screen, laneId, current) {
  if (!current || !reads || !screen || screen.laneId !== laneId || !screen.replies || !screen.replies.size) return reads;
  return { ...reads, getRead(id, kind, goalId) {
    const read = laneRead(reads, id, kind, goalId);
    if (id !== laneId || !read || readReply(read)) return read;
    const reply = screen.replies.get(drawnKey(kind, goalId));
    return reply ? { ...read, reply } : read;
  } };
}

/** Whether a lane, goal or spec page was drawn with its lane's answer, so its screen remembers what it drew. */
function pageDrawn(model) {
  if (model.level === 'lane') return model.state === 'ready' && !model.error;
  if (model.level === 'goal') return !!model.complete;
  return model.level === 'spec' && !!model.detailHeld;
}

/** What a screen remembers of its drawn page: the lane's answers it was drawn from and, on the lane page, the slices it showed. */
function drawnRecord(previous, model, reads, route) {
  const laneId = model.lane.lane_id;
  const replies = new Map(previous && previous.laneId === laneId ? previous.replies : []);
  const goalId = route && route.goalId || null;
  for (const [kind, id] of [['members', null], ['goals', null], ...(goalId ? [['goal', goalId]] : [])]) {
    const reply = readReply(laneRead(reads, laneId, kind, id));
    if (reply) replies.set(drawnKey(kind, id), reply);
  }
  return { laneId, drawn: true, replies, slices: model.level === 'lane' ? model.shownSlices : null };
}

function buildLanesViewModel({ inventory, reads: liveReads, questions = {}, route = { level: 'all' }, now = Date.now(), expanded = new Set(), current = true, held, feed = false, screen = null } = {}) {
  const lanes = inventoryLanes(inventory);
  const currentRoute = route && route.level ? route : { level: 'all' };
  if (currentRoute.level === 'updates') return updatesView(lanes, currentRoute);
  if (currentRoute.level === 'all' || !currentRoute.laneId) {
    return buildHome({ inventory, lanes, questions, now, current, held, feed });
  }
  const lane = lanes.find(item => item.lane_id === currentRoute.laneId);
  if (!lane) return buildHome({ inventory, lanes, questions, now, current, held, feed });
  const reads = drawnReads(liveReads, screen, lane.lane_id, current);
  if (currentRoute.level === 'lane') return { ...laneDetailView(lane, reads, questions, now, expanded, inventory, current, feed, screen), current };
  if (currentRoute.level === 'goal') return goalDetailView(lane, currentRoute, reads, questions, expanded, now, current, feed);
  if (currentRoute.level === 'spec') return specDetailView(lane, currentRoute, reads, questions, now);
  return buildHome({ inventory, lanes, questions, now, current, held, feed });
}

function el(doc, tag, className, parent) {
  const element = doc.createElement(tag);
  if (className) element.className = className;
  if (parent) parent.appendChild(element);
  return element;
}

function button(doc, label, text, className, parent, action) {
  const element = el(doc, 'button', className, parent);
  element.type = 'button';
  element.setAttribute('aria-label', label);
  element.title = label;
  if (action) element.dataset.lanesAction = action;
  if (text != null) element.textContent = text;
  return element;
}

function iconNode(doc, icon) {
  const rows = ICONS[icon] || [];
  if (!rows.length) return null;
  const svg = doc.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.7');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  for (const [type, attrs] of rows) {
    const child = doc.createElementNS('http://www.w3.org/2000/svg', type);
    if (typeof attrs === 'string') child.setAttribute('d', attrs);
    else for (const [key, value] of Object.entries(attrs)) child.setAttribute(key, String(value));
    svg.appendChild(child);
  }
  return svg;
}

const ICON_KEYS = new Set(Object.keys(ICONS));

function renderLaneIcon(lane, doc = globalThis.document) {
  if (!doc) throw new TypeError('renderLaneIcon needs a document');
  const { key, monogram } = resolveLaneIcon(lane || {}, ICON_KEYS);
  const ring = el(doc, 'span', 'next-lane-icon-ring');
  ring.dataset.icon = key || 'monogram';
  ring.setAttribute('aria-hidden', 'true');
  const icon = key ? iconNode(doc, key) : null;
  if (icon) ring.appendChild(icon);
  else ring.textContent = monogram;
  return ring;
}

/** A lane's or project's icon alone, for a badge: its glyph, or two initials. */
function glyphNode(doc, subject) {
  const icon = renderLaneIcon(subject, doc);
  const glyph = el(doc, 'span', 'next-lanes-glyph');
  glyph.dataset.icon = icon.dataset.icon;
  while (icon.firstChild) glyph.appendChild(icon.firstChild);
  if (!glyph.firstChild) { glyph.textContent = icon.textContent; glyph.classList.add('monogram'); }
  return glyph;
}

/**
 * A map lane's rings, as the phone's `GoalRings`: tracks at 44 and, on the inner ring, 35; then each lead goal's base and
 * arc. A quiet lane and a project draw none. Colours and opacities are the map's styles.
 */
function mapRings(doc, svg, { map, quiet, project, fracs }) {
  if (quiet || project) return;
  const svgNs = 'http://www.w3.org/2000/svg';
  const rings = map === 'outer' ? [[44, 5]] : [[44, 5], [35, 3.5]];
  const circle = (r, width, cls, fraction, opacity) => {
    const node = doc.createElementNS(svgNs, 'circle');
    node.setAttribute('cx', '50'); node.setAttribute('cy', '50'); node.setAttribute('r', String(r));
    node.setAttribute('fill', 'none'); node.setAttribute('stroke-width', String(width)); node.setAttribute('class', cls);
    node.setAttribute('stroke', 'currentColor');
    if (opacity != null) node.setAttribute('opacity', String(opacity));
    if (fraction != null) {
      const c = 2 * Math.PI * r;
      node.setAttribute('stroke-linecap', 'round');
      node.setAttribute('stroke-dasharray', `${Math.max(0, Math.min(1, fraction)) * c} ${c}`);
    }
    svg.appendChild(node);
  };
  // The phone's GoalRings: faint tracks, then each lead goal's ground and arc, the second ring lighter.
  for (const [r, width] of rings) circle(r, width, 'trk', null, 0.14);
  fracs.slice(0, rings.length).forEach((fraction, index) => { const [r, width] = rings[index]; circle(r, width, 'base', null, index ? 0.14 : 0.22); circle(r, width, 'arc', fraction, index ? 0.6 : 1); });
}

const MARK_ARC = 2 * Math.PI * 46;
const MARK_ARC_INNER = 2 * Math.PI * 36;

/**
 * A lane's or project's round mark: its icon (or two initials) in one ring whose arc is the progress of the goal it
 * leads with and, on a large mark, a second arc for the next goal. A project shows its stored icon.
 */
function laneMarkNode(doc, { lane, project, size, on = false, fracs = [], map = null, quiet = false }) {
  const mark = el(doc, 'span', `next-lanes-mk${map ? ' map' : ''}${map && quiet ? ' quiet' : ''}${map && project ? ' proj' : ''}${on ? ' on' : ''}`);
  mark.style.width = `${size}px`;
  mark.style.height = `${size}px`;
  const svgNs = 'http://www.w3.org/2000/svg';
  const svg = doc.createElementNS(svgNs, 'svg');
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('viewBox', '0 0 100 100');
  const ring = (r, width, cls, fraction, circumference, opacity) => {
    const circle = doc.createElementNS(svgNs, 'circle');
    circle.setAttribute('cx', '50'); circle.setAttribute('cy', '50'); circle.setAttribute('r', String(r));
    circle.setAttribute('fill', 'none');
    circle.setAttribute('stroke-width', String(width));
    if (cls) circle.setAttribute('class', cls);
    else {
      circle.setAttribute('stroke', 'currentColor');
      circle.setAttribute('stroke-linecap', 'round');
      circle.setAttribute('stroke-dasharray', `${Math.max(0, Math.min(1, fraction)) * circumference} ${circumference}`);
      if (opacity) circle.setAttribute('opacity', String(opacity));
    }
    svg.appendChild(circle);
  };
  if (map) mapRings(doc, svg, { map, quiet, project, fracs });
  else {
    ring(46, 4, 'trk');
    if (on && fracs[0] != null) ring(46, 6, null, fracs[0], MARK_ARC);
    if (on && fracs[1] != null && size >= 46) { ring(36, 2.5, 'trk'); ring(36, 3.5, null, fracs[1], MARK_ARC_INNER, 0.6); }
  }
  mark.appendChild(svg);
  const glyph = el(doc, 'span', 'gly', mark);
  const subject = project ? { title: project.title, icon: project.icon } : lane || {};
  const icon = renderLaneIcon(subject, doc);
  mark.dataset.icon = icon.dataset.icon;
  while (icon.firstChild) glyph.appendChild(icon.firstChild);
  if (!glyph.firstChild) { glyph.textContent = icon.textContent; glyph.classList.add('monogram'); }
  return mark;
}

function registerUnmount(registerUnmount, result) {
  if (typeof result === 'function') registerUnmount(result);
  else if (result && typeof result.destroy === 'function') registerUnmount(() => result.destroy());
}

function appendQuestionCards(doc, parent, questions, args, addUnmount) {
  if (!questions || typeof questions.mountCards !== 'function') return;
  const host = el(doc, 'div', 'next-lanes-question-cards', parent);
  registerUnmount(addUnmount, questions.mountCards(host, args));
}

/** The head's hero: a lane's badge, a goal's target badge or an item's page badge, as on the phone. */
function heroNode(doc, head, glyph) {
  if (head.kind === 'lane') return laneBadge(doc, { glyph }, { lane: head.subject, segments: head.segments, quiet: head.quiet, size: 34, testid: 'next-lanes-hero-badge' });
  if (head.kind === 'goal') return goalBadge(doc, { goal: head.goal || { done: 0, total: 0 }, goalClass: head.goalClass || 'queued', size: 34, testid: 'next-lanes-hero-badge' });
  if (head.kind === 'updates') return head.subject ? laneBadge(doc, { glyph }, { lane: head.subject, segments: head.segments, quiet: false, size: 34, testid: 'next-lanes-hero-badge' })
    : progressBadge(doc, { size: 34, fraction: 0, tone: 'green', muted: false, glyph: glyph({ icon: 'pentacle', title: 'All lanes' }), testid: 'next-lanes-hero-badge' });
  return itemBadge(doc, { tone: head.badgeTone || 'green', testid: 'next-lanes-hero-badge' });
}

const BACK_TARGET = { lane: 'All lanes' };

function drawModel(root, model, { doc, questions, ui, scrollTop, addUnmount, deps }) {
  root.replaceChildren();
  const head = el(doc, 'header', `next-lanes-head${model.level === 'all' ? ' next-lanes-head-home' : ' next-lanes-head-lane'}`, root);
  if (model.level === 'all') {
    const counts = el(doc, 'span', 'next-lanes-counts', head);
    counts.dataset.testid = 'next-lanes-counts';
    counts.textContent = model.countsLine;
  } else {
    // Text back, kept from the Web card; it names the screen it returns to.
    const backLabel = ui.backLabel || BACK_TARGET[model.level] || model.lane && model.lane.title || 'Back';
    button(doc, `Back to ${backLabel}`, `‹  ${backLabel}`, 'next-lanes-back', head, 'back');
  }
  button(doc, 'Close lanes', '×', 'next-lanes-close', head, 'close');
  if (model.head) {
    const row = el(doc, 'div', 'next-lanes-herorow', head);
    const hero = el(doc, 'span', 'next-lanes-hero', row);
    hero.dataset.testid = 'next-lanes-hero';
    hero.appendChild(heroNode(doc, model.head, deps.glyph));
    const copy = el(doc, 'span', 'next-lanes-hero-copy', row);
    const title = el(doc, 'strong', 'next-lanes-hero-title', copy);
    title.dataset.testid = 'next-lanes-header-title';
    title.textContent = model.head.title;
    if (model.head.crumb || model.head.sub) {
      const sub = el(doc, 'span', 'next-lanes-crumb', copy);
      sub.dataset.testid = 'next-lanes-crumb';
      if (model.head.crumb) el(doc, 'span', '', sub).textContent = model.head.crumb;
      if (model.head.crumb && model.head.sub) sub.append(' · ');
      if (model.head.sub) el(doc, 'span', `next-lanes-crumb-sub${model.head.tone ? ` t-${model.head.tone}` : ''}`, sub).textContent = model.head.sub;
    }
  }
  if (model.level === 'all' && model.banner) { const banner = el(doc, 'p', 'next-lanes-index-banner', root); banner.dataset.testid = 'next-lanes-index-banner'; banner.textContent = model.banner; }
  const body = el(doc, 'div', 'next-lanes-scroll', root);
  body.dataset.level = model.level;
  const pageDeps = {
    ...deps,
    questions: model.questions && model.questions.length ? parent => appendQuestionCards(doc, parent, questions, questionPlace(model), addUnmount) : null,
  };
  if (model.level === 'all') drawHome(doc, body, model, ui, deps);
  else if (model.level === 'lane') {
    pageDeps.ownership = parent => {
      if (!model.lane.accountable_thread_id) return;
      const owner = el(doc, 'p', 'next-lanes-ownership lane-ownership', parent);
      owner.dataset.testid = 'next-lanes-lane-ownership';
      const agent = model.lane.executor === null ? 'Unassigned' : model.lane.executor?.stream_id || 'Assignment unavailable';
      owner.textContent = `Thread ${model.lane.accountable_thread_id} · ${model.current ? '' : 'Last known · '}${agent}`;
    };
    drawLanePage(doc, body, model, ui, pageDeps);
  } else if (model.level === 'goal') drawGoalPage(doc, body, model, ui, pageDeps);
  else if (model.level === 'spec') {
    if (questions && typeof questions.mountYouSaid === 'function') {
      pageDeps.youSaid = parent => { const host = el(doc, 'div', 'next-lanes-you-said', parent); registerUnmount(addUnmount, questions.mountYouSaid(host, model.specId)); };
    } else if (model.youSaid) {
      pageDeps.youSaid = parent => { const row = el(doc, 'div', 'next-lanes-factrow', parent); el(doc, 'span', 'next-lanes-factrow-label t-green', row).textContent = 'You said'; el(doc, 'span', 'next-lanes-factrow-text t-text', row).textContent = typeof model.youSaid === 'string' ? model.youSaid : model.youSaid.text || ''; };
    }
    drawItemPage(doc, body, model, ui, pageDeps);
  } else if (model.level === 'updates' && deps.drawUpdates) deps.drawUpdates(body, model);
  if (Number.isFinite(scrollTop)) body.scrollTop = scrollTop;
  return body;
}

/** Where a page's question cards belong, for the question module. */
function questionPlace(model) {
  if (model.level === 'lane') return { level: 'lane', laneId: model.lane.lane_id };
  if (model.level === 'goal') return model.isDefault ? { level: 'lane', laneId: model.lane.lane_id, noGoal: true } : { level: 'goal', laneId: model.lane.lane_id, goalId: model.goalId };
  return { level: 'spec', specId: model.specId };
}

const AGE_TICK_MS = 15000;

function routeKey(route) {
  return `${route.level || 'all'}:${route.laneId || ''}:${route.goalId || ''}:${route.specId || ''}`;
}

function mountLanesCard(root, { getState = () => ({}), reads = {}, questions = {}, navigation = {}, now = () => Date.now(), updates = null, visible = () => true } = {}) {
  if (!root || typeof root.replaceChildren !== 'function') throw new TypeError('mountLanesCard needs a root element');
  const doc = root.ownerDocument || globalThis.document;
  if (!doc) throw new TypeError('mountLanesCard needs a document');
  const ui = { route: { level: 'all' }, folds: new Set(), backLabel: null, expandedSections: new Set(), held: null };
  // The screens visited, bottom first: back returns to the screen under the top one, whichever way it was reached.
  // Each screen also holds what it read from the updates feed (a list's visit, a goal's holds) and the lines it showed.
  let stack = [{ route: { level: 'all' }, folds: ui.folds, title: 'All lanes', feed: null, visit: null, carry: null, holds: null, shown: null }];
  const view = doc.defaultView || globalThis;
  const frames = view && typeof view.requestAnimationFrame === 'function' ? fn => view.requestAnimationFrame(fn) : null;
  const stamp = () => (view && view.performance ? view.performance.now() : Date.now());
  // Without animation frames (a bare test document) screens simply replace each other, as with reduced motion.
  const reduced = () => !frames || !!(typeof view.matchMedia === 'function' && view.matchMedia('(prefers-reduced-motion: reduce)').matches);
  const nowMs = () => typeof now === 'function' ? now() : now;
  const scrollPositions = new Map();
  let bodyKey = null; // the route the drawn page belongs to; navigate() has already moved ui.route when render() runs
  const requested = new Map();
  let activeUnmounts = [];
  let currentBody = null;
  let lastHome = null;
  let unsubscribeFeed = null;
  let destroyed = false;
  let unsubscribe = null;
  const map = createLanesMap({
    doc,
    mark: ({ lane, project, entry, size, on, ring, quiet }) => {
      const view = lane && entry && entry.lanes[0] ? entry.lanes[0].lane : null;
      // On the map a busy lane shows its lead goals' arcs, two on the inner ring and one on the outer circle.
      const lit = ring ? !quiet : on;
      const fracs = lit && view ? readableLeadGoals(view).slice(0, ring === 'outer' ? 1 : 2).map(stop => stop.goal.total ? stop.goal.done / stop.goal.total : 0) : [];
      return laneMarkNode(doc, { lane, project, size, on, fracs, map: ring, quiet });
    },
    reduced,
    schedule: fn => frames(fn),
    stamp,
    now: nowMs,
    onLane: (laneId, event, ring) => { pressed = { point: { x: event && event.clientX || 0, y: event && event.clientY || 0 }, mark: ring && ring.querySelector ? ring.querySelector('.next-lanes-mk') : null }; openLane(laneId); },
    // A +N counts entries; an entry stands for its lanes, as the phone expands it (F6).
    onMore: ids => scrollToCards(ids.flatMap(id => {
      const entry = map.entries().find(item => item.id === id);
      return entry ? entry.lanes.map(member => member.lane.lane_id) : [id];
    })),
  });
  // A live update during a transition would replace the screens it is moving: it waits, and draws once the transition ends.
  let redrawAfter = false;
  const motion = createStackMotion({ doc, reduced, schedule: fn => frames(fn), stamp, onDone: () => { if (redrawAfter && !destroyed) { redrawAfter = false; render(); } } });
  let pressed = null;
  // Keyboard focus between screens (F9). A control is found again after a redraw by its data, since every redraw makes new
  // nodes; a screen remembers the control that opened the screen above it.
  let pressedControl = null, navigating = false;
  const FOCUSABLE = 'button:not([disabled]), a[href], input, select, textarea, [tabindex]:not([tabindex="-1"])';
  const CONTROL_DATA = ['lanesAction', 'laneId', 'goalId', 'specId', 'updatesLane', 'foldKey', 'sectionKey', 'testid'];
  function controlKey(node) {
    if (!node || !node.dataset) return null;
    const parts = CONTROL_DATA.map(name => node.dataset[name] || '');
    return parts.some(Boolean) ? `${node.tagName}|${parts.join('|')}` : null;
  }
  /** The focusable controls of the screen on top, in order; a screen moving out (inert) has none. */
  function focusables() {
    return [...root.querySelectorAll(FOCUSABLE)].filter(node => !node.closest('[inert]'));
  }
  function findControl(key) {
    return key ? focusables().find(node => controlKey(node) === key) || null : null;
  }
  function focusOn(node) {
    if (node && typeof node.focus === 'function') node.focus({ preventScroll: true });
  }
  /** Where focus is inside the card before a redraw: its control, and the control before it for when it is gone. */
  function focusMark() {
    const active = doc.activeElement;
    if (!active || active === root || !root.contains(active)) return null;
    const list = focusables(), at = list.indexOf(active);
    return { key: controlKey(active), before: at > 0 ? controlKey(list[at - 1]) : null };
  }
  /** After a redraw: the same control, or else the one that now follows the control before it (Show more's first new row). */
  function refocus(mark) {
    if (!mark || (doc.activeElement && doc.activeElement !== root && root.contains(doc.activeElement))) return;
    let target = findControl(mark.key);
    if (!target && mark.before) {
      const list = focusables(), at = list.indexOf(findControl(mark.before));
      target = at >= 0 ? list[at + 1] || null : null;
    }
    focusOn(target);
  }
  const points = [];
  const deps = {
    map,
    mark: spec => laneMarkNode(doc, spec),
    glyph: subject => glyphNode(doc, subject || {}),
    updatesTile: (parent, tile) => drawUpdatesTile(doc, parent, { ...tile, now: nowMs() }),
  };

  /** +N scrolls the list so the top-most card it counts sits at the top; a quiet lane opens its fold and scrolls to it. */
  function scrollToCards(ids) {
    if (!currentBody || !ids || !ids.length || ui.route.level !== 'all') return;
    const wanted = new Set(ids);
    const quietHit = !!lastHome && lastHome.quiet.some(row => wanted.has(row.laneId));
    if (quietHit && !ui.folds.has('quiet')) { ui.folds.add('quiet'); render(); }
    const body = currentBody;
    const cards = [...body.querySelectorAll('[data-testid^="next-lanes-card-"][data-lane-id]')].filter(card => wanted.has(card.dataset.laneId)
      || wanted.has((card.closest('.next-lanes-pgroup') || { dataset: {} }).dataset.projectId));
    const folds = quietHit ? body.querySelector('[data-testid="next-lanes-folds"]') : null;
    const top = [...(folds ? [folds] : []), ...cards].map(node => offsetIn(node, body)).filter(Number.isFinite);
    if (!top.length) return;
    const y = Math.max(0, Math.min(...top) - 8);
    if (typeof body.scrollTo === 'function') body.scrollTo({ top: y, behavior: reduced() ? 'auto' : 'smooth' });
    else body.scrollTop = y;
  }

  /** A node's top within the scrolling body, whatever positioned parents lie between. */
  function offsetIn(node, body) {
    if (typeof node.getBoundingClientRect === 'function' && typeof body.getBoundingClientRect === 'function') {
      const rect = node.getBoundingClientRect(), outer = body.getBoundingClientRect();
      if (rect.height || outer.height) return rect.top - outer.top + body.scrollTop;
    }
    return node.offsetTop || 0;
  }

  /** The daemon's updates feed while the connection advertises it, else null: no tile, list, lead goals or marks. */
  function currentFeed() {
    if (!updates || typeof updates.getFeed !== 'function') return null;
    try { return updates.getFeed() || null; } catch (_) { return null; }
  }

  /**
   * A list's visit and a goal's holds belong to their screen and to the feed they were read from. The visit's opening stays
   * with the screen: a list read again on a new feed continues it and never marks its scope again.
   */
  function dropViews(entry) {
    if (entry.visit) { entry.carry = entry.visit.carry(); entry.visit.destroy(); }
    if (entry.holds) entry.holds.destroy();
    entry.visit = null;
    entry.holds = null;
  }

  function feedViews(entry, model) {
    const feed = currentFeed();
    if (entry.feed !== feed) { dropViews(entry); entry.feed = feed; }
    if (!feed) return;
    if (model.level === 'updates' && !entry.visit) {
      entry.visit = createUpdatesVisit(feed, model.laneId, () => render(), entry.carry);
      if (!onScreen()) entry.visit.hold();
    }
    if (model.level === 'goal' && model.holds && !entry.holds) entry.holds = createGoalHolds(feed, model.holds.laneId, model.holds.goalId, () => render());
  }

  /** Whether the card is on screen: its seat open with Lanes as the face shown. Only then do drawn lines count as shown. */
  function onScreen() {
    try { return visible() !== false; } catch (_) { return false; }
  }
  let seen = onScreen();

  /** The update lines a drawn screen shows, and the list its tile opens. A lane shows its tile only once its page is drawn. */
  function shownFor(model, entry) {
    if (model.level === 'all') return { rows: [model.tile ? model.tile.row : null], list: 'all' };
    if (model.level === 'lane') return { rows: model.tile && model.state === 'ready' && !model.error ? [model.tile.row] : [], list: model.lane.lane_id };
    if (model.level === 'goal') return { rows: entry.holds ? entry.holds.rows : [] };
    return null;
  }

  /** The top screen stops being on top: its unseen shown lines become seen, unless it is opening its own tile's list. */
  function leaveTop(next) {
    const shown = stack[stack.length - 1].shown;
    if (!shown) return;
    if (next && next.level === 'updates' && shown.list !== undefined && (next.laneId || 'all') === shown.list) return;
    markShown(currentFeed(), shown.rows);
  }

  /**
   * The card leaves the screen: the top screen's lines are sent once. A list whose first page is still out marks nothing while
   * hidden; it marks its scope when it is on screen again, unless the card was closed.
   */
  function leave({ closing = false } = {}) {
    leaveTop();
    for (const screen of stack) {
      screen.shown = null;
      if (screen.visit) { screen.visit.hold(); if (closing) screen.visit.forgo(); }
    }
  }

  function snapshot() {
    const state = typeof getState === 'function' ? getState() : getState;
    const inventory = state && (state.inventory || state.workLanes || state.work_lanes) || state || {};
    const questionSnapshot = questions && typeof questions.getSnapshot === 'function' ? questions.getSnapshot() || {} : questions && questions.snapshot || {};
    return { inventory, questionSnapshot, current: state?.current !== false };
  }

  function currentRead(laneId, kind, goalId) {
    if (!reads || typeof reads.getRead !== 'function') return null;
    try { return reads.getRead(laneId, kind, goalId) || null; } catch (_) { return null; }
  }

  function addUnmount(cleanup) {
    if (typeof cleanup === 'function') activeUnmounts.push(cleanup);
  }

  function unmountQuestionHosts() {
    const cleanups = activeUnmounts;
    activeUnmounts = [];
    for (const cleanup of cleanups.reverse()) {
      try { cleanup(); } catch (_) { /* Detached question hosts must not prevent the lanes view from rendering. */ }
    }
  }

  function ensureRead(lane, kind, goalId) {
    if (!lane || !lane.lane_id) return;
    const key = `${lane.lane_id}\u0000${kind}\u0000${goalId || ''}`;
    const read = currentRead(lane.lane_id, kind, goalId);
    if (read && read.status !== 'idle') return;
    const revision = lane.detail_revision || '';
    if (requested.get(key) === revision) return;
    requested.set(key, revision);
    try {
      if (kind === 'goals' && typeof reads.requestGoals === 'function') reads.requestGoals(lane.lane_id);
      else if (kind === 'members' && typeof reads.requestMembers === 'function') reads.requestMembers(lane.lane_id);
      else if (kind === 'goal' && typeof reads.requestGoal === 'function') reads.requestGoal(lane.lane_id, goalId);
    } catch (_) { /* The controller reports failures through getRead. */ }
  }

  /** A lane page's slices are asked with its detail; the reads ask nothing twice for one pair. */
  function ensureSlices(laneId) {
    if (!laneId || !reads || typeof reads.requestSlices !== 'function') return;
    try { reads.requestSlices(laneId); } catch (_) { /* Without slices the page is drawn as today. */ }
  }

  function requiredRead(view) {
    if (view.level === 'lane') ensureRead(view.lane, 'members');
    if (view.level === 'goal') ensureRead(view.lane, view.goalId ? 'goal' : 'members', view.goalId);
    if (view.level === 'spec') ensureRead(view.lane, view.routeGoalId ? 'goal' : 'members', view.routeGoalId);
  }

  function handleClick(event) {
    const target = event.target && event.target.closest ? event.target.closest('[data-lanes-action]') : null;
    if (!target || !root.contains(target)) return;
    const action = target.dataset.lanesAction;
    pressedControl = target;
    if (String(action).startsWith('open-')) pressed = { point: { x: event.clientX || 0, y: event.clientY || 0 }, mark: target.querySelector('.next-lanes-badge, .next-lanes-mk, .next-lanes-qring, .next-lanes-im') };
    if (action === 'open-lane') push({ level: 'lane', laneId: target.dataset.laneId });
    else if (action === 'open-goal') push({ level: 'goal', laneId: target.dataset.laneId, goalId: target.dataset.goalId || null, goalTitle: target.dataset.goalTitle || null });
    else if (action === 'open-spec') push({ level: 'spec', laneId: target.dataset.laneId, goalId: target.dataset.goalId || null,
      goalTitle: target.dataset.goalTitle || findGoalTitle(target.dataset.laneId, target.dataset.goalId || null, target.dataset.specId),
      specId: target.dataset.specId, specTitle: target.dataset.specTitle || null });
    else if (action === 'open-updates') push({ level: 'updates', laneId: target.dataset.updatesLane || null });
    else if (action === 'back') back();
    else if (action === 'close') close();
    else if (action === 'toggle-fold') {
      const key = target.dataset.foldKey;
      if (ui.folds.has(key)) ui.folds.delete(key); else ui.folds.add(key);
      render();
    } else if (action === 'toggle-slice') {
      // Closing a slice closes its own folds too: opened again, both are closed.
      const key = target.dataset.foldKey;
      if (ui.folds.has(key)) for (const fold of [key, `${key}:parked`, `${key}:finished`]) ui.folds.delete(fold);
      else ui.folds.add(key);
      render();
    } else if (action === 'toggle-section') {
      const key = target.dataset.sectionKey;
      if (ui.expandedSections.has(key)) { ui.expandedSections.delete(key); ui.expandedSections.delete(`${key}:all`); }
      else ui.expandedSections.add(key);
      render();
    } else if (action === 'show-more') {
      const key = target.dataset.sectionKey;
      if (target.dataset.sectionKind === 'done') ui.expandedSections.add(`${key}:all`);
      else ui.expandedSections.add(key);
      render();
    } else if (action === 'retry') {
      try { reads.retry && reads.retry(target.dataset.laneId, target.dataset.readKind, target.dataset.goalId || undefined); } catch (_) { /* The failed state remains visible. */ }
    }
  }

  function readRoute(view) {
    return { level: view.level, laneId: view.lane && view.lane.lane_id, goalId: view.goalId, specId: view.specId };
  }

  function findGoalTitle(laneId, goalId, specId) {
    if (!goalId) return null;
    const { inventory, questionSnapshot } = snapshot();
    const placedQuestion = asArray(mapValue(questionSnapshot && questionSnapshot.bySpec, specId))
      .find(item => item.placement && item.placement.laneId === laneId && item.placement.goalId === goalId);
    if (placedQuestion && placedQuestion.placement.goalTitle) return placedQuestion.placement.goalTitle;
    const lane = inventoryLanes(inventory).find(item => item.lane_id === laneId);
    if (!lane) return null;
    const full = fullGoalsFor(lane, reads, goalId).goals;
    const found = [...asArray(lane.goals), ...full].find(item => item.goal_id === goalId);
    return found && found.title || null;
  }

  /** The map is as wide as the room the list has, so a classic scrollbar never makes the page scroll sideways. */
  function fitMap(model) {
    if (!currentBody || !view || typeof view.getComputedStyle !== 'function') return;
    const style = view.getComputedStyle(currentBody);
    const room = currentBody.clientWidth - (parseFloat(style.paddingLeft) || 0) - (parseFloat(style.paddingRight) || 0);
    const width = Math.min(MAP_WIDTH, Math.floor(room));
    if (!(width > 0)) return;
    ui.room = width;
    if (width !== map.width) map.update(model.entries, width);
  }

  /**
   * As the phone (ReadableLanes.tsx 496 to 499): a current inventory without the stack's lane resets the card to home, and
   * complete detail without the open item (or with it deprecated) goes back one screen. Incomplete data changes no screen.
   * Returns the stack to move to, or null.
   */
  function settledStack(inventory, current) {
    const laneId = stack.reduce((id, screen) => screen.route.laneId || id, null);
    const lanes = inventoryLanes(inventory);
    if (laneId && current && !lanes.some(lane => lane.lane_id === laneId)) return [stack[0]];
    const route = ui.route;
    if (route.level !== 'spec' || !route.specId || stack.length < 2) return null;
    const lane = lanes.find(item => item.lane_id === route.laneId);
    const details = lane ? fullMembersFor(lane, reads, route.goalId) : null;
    if (!details || !details.reply) return null;
    const member = details.members.find(row => row.spec_id === route.specId);
    return member && !readableDeprecated(member) ? null : stack.slice(0, -1);
  }

  function render() {
    if (destroyed) return null;
    if (motion.running) { redrawAfter = true; return null; }
    if (currentBody && bodyKey) scrollPositions.set(bodyKey, currentBody.scrollTop || 0);
    const { inventory, questionSnapshot, current } = snapshot();
    const settled = settledStack(inventory, current);
    if (settled) { navigate(settled); return null; }
    const expanded = ui.expandedSections;
    const top = stack[stack.length - 1];
    // The slices read starts with the lane page's detail read, before the page decides whether its first draw waits.
    if (ui.route.level === 'lane' && current) ensureSlices(ui.route.laneId);
    const model = buildLanesViewModel({ inventory, reads, questions: questionSnapshot, route: ui.route, now: nowMs(), expanded, current, held: ui.held || undefined, feed: !!currentFeed(), screen: top.drawn || null });
    lastHome = model.level === 'all' ? model : null;
    if (model.level === 'all') { ui.held = model.held; map.update(model.entries, ui.room || Math.min(MAP_WIDTH, root.clientWidth || (view && view.innerWidth) || MAP_WIDTH)); }
    const route = readRoute(model);
    model.routeGoalTitle = ui.route.goalTitle;
    model.routeGoalId = ui.route.goalId;
    model.goalTitle = model.title;
    const scrollTop = scrollPositions.get(routeKey(ui.route)) || 0;
    const questionFocus = questions?.captureFocus?.();
    const kept = navigating || questionFocus ? null : focusMark();
    unmountQuestionHosts();
    feedViews(top, model);
    if (model.level === 'updates' && top.visit && top.visit.opened) model.head.sub = `${top.visit.opened} new`;
    top.title = model.head ? model.head.title : 'All lanes';
    ui.backLabel = stack.length > 1 ? stack[stack.length - 2].title : null;
    const pageDeps = {
      ...deps,
      drawUpdates: (body, page) => {
        const list = drawUpdatesList(doc, body, top.visit || null, { laneId: page.laneId, laneOpen: id => inventoryLanes(inventory).some(lane => lane.lane_id === id), now: nowMs(), scroller: body });
        addUnmount(() => list && typeof list.destroy === 'function' && list.destroy());
      },
      goalHolds: top.holds ? parent => drawGoalHolds(doc, parent, top.holds.rows, { now: nowMs() }) : null,
    };
    currentBody = drawModel(root, model, { doc, questions, ui, scrollTop, addUnmount, deps: pageDeps });
    // A lane, goal or spec screen remembers what its page drew, for as long as it is on the stack: while its lane is read
    // again, whatever starts the read, the page is drawn from that and not replaced by a loading line.
    if (pageDrawn(model)) top.drawn = drawnRecord(top.drawn, model, reads, ui.route);
    top.shown = onScreen() ? shownFor(model, top) : null;
    if (top.visit && onScreen()) top.visit.show();
    bodyKey = routeKey(ui.route);
    // The map is sized after the page is drawn, so the saved offset is put back once the page has its full height.
    if (model.level === 'all') { fitMap(model); if (scrollTop && currentBody) currentBody.scrollTop = scrollTop; }
    requiredRead(model);
    questions?.restoreFocus?.(questionFocus);
    refocus(kept);
    return model;
  }

  /** Move to a new stack of screens; the motion follows whether the stack grew or shrank. */
  function navigate(nextStack) {
    const oldKey = routeKey(ui.route);
    if (currentBody) scrollPositions.set(oldKey, currentBody.scrollTop || 0);
    const outgoing = currentBody;
    const outgoingTop = scrollPositions.get(oldKey) || 0;
    const from = stack.length, to = nextStack.length;
    const same = from === to && routeKey(stack[from - 1].route) === routeKey(nextStack[to - 1].route);
    const kind = same ? null : to > from ? 'push' : to < from ? 'pop' : 'push';
    const press = pressed;
    pressed = null;
    // A move made from inside the card (a press there, or keys while focus is in it) moves focus with it; one from outside
    // the card, such as a lane link in the transcript, leaves focus where it is.
    const active = doc.activeElement && doc.activeElement !== root && root.contains(doc.activeElement) ? doc.activeElement : null;
    const opener = pressedControl || active;
    pressedControl = null;
    if (kind === 'push' && opener && to >= 2) nextStack[to - 2].trigger = controlKey(opener);
    motion.settle();
    redrawAfter = false;
    // A screen that leaves the stack forgets its scroll offset and folds.
    for (const gone of stack.slice(commonDepth(stack, nextStack))) if (!nextStack.includes(gone)) { scrollPositions.delete(routeKey(gone.route)); dropViews(gone); }
    stack = nextStack;
    ui.route = { ...stack[stack.length - 1].route };
    ui.folds = stack[stack.length - 1].folds;
    ui.held = null;
    navigating = true;
    try { render(); } finally { navigating = false; }
    if (kind && outgoing && currentBody && currentBody !== outgoing) {
      const rect = root.getBoundingClientRect();
      let point = null;
      if (kind === 'push') {
        point = press && press.point ? { x: press.point.x - rect.left, y: press.point.y - rect.top } : null;
        points.length = Math.max(0, to - 2);
        points.push(point);
      } else { point = points[to - 1] || null; points.length = Math.max(0, to - 1); }
      // A lane's or a goal's mark flies to the head of its page; the updates list and an item have no flight.
      const flies = kind === 'push' && (ui.route.level === 'lane' || ui.route.level === 'goal');
      const hero = flies ? root.querySelector('.next-lanes-hero .next-lanes-badge') : null;
      motion.run({ root, kind, incoming: currentBody, outgoing, outgoingTop, point, mark: hero && press && press.mark ? { source: press.mark, target: hero, clone: ui.route.level === 'goal' ? 'target' : 'source' } : null });
    }
    // After a push the new screen's back control; after back the control that opened the screen, else its first control.
    if (opener && kind === 'push') focusOn(root.querySelector('[data-lanes-action="back"]') || focusables()[0]);
    else if (opener && kind === 'pop') focusOn(findControl(stack[stack.length - 1].trigger) || focusables()[0]);
    if (typeof navigation.onNavigate === 'function') navigation.onNavigate({ ...ui.route });
  }

  function commonDepth(a, b) {
    let depth = 0;
    while (depth < a.length && depth < b.length && a[depth] === b[depth]) depth += 1;
    return depth;
  }

  function entry(route) {
    return { route: { ...route }, folds: new Set(), title: null, feed: null, visit: null, carry: null, holds: null, shown: null };
  }

  /** A screen opened from inside the card goes on top of the one it was opened from. */
  function push(route) {
    if (routeKey(stack[stack.length - 1].route) === routeKey(route)) return;
    leaveTop(route);
    navigate([...stack, entry(route)]);
  }

  /** A screen opened from outside the card stands on its parents: the first page, its lane and its goal. */
  function openFromOutside(route) {
    const lane = route.laneId ? inventoryLanes(snapshot().inventory).find(item => item.lane_id === route.laneId) : null;
    if (routeKey(stack[stack.length - 1].route) !== routeKey(route)) leaveTop(route);
    const chain = [stack[0]];
    if (route.level !== 'all' && route.laneId) chain.push(stack[1] && routeKey(stack[1].route) === routeKey({ level: 'lane', laneId: route.laneId }) ? stack[1]
      : { ...entry({ level: 'lane', laneId: route.laneId }), title: lane ? lane.title : null });
    if (route.level === 'spec' && route.goalId) chain.push({ ...entry({ level: 'goal', laneId: route.laneId, goalId: route.goalId, goalTitle: route.goalTitle || null }), title: route.goalTitle || null });
    if (route.level !== 'all' && route.level !== 'lane') chain.push(entry(route));
    navigate(chain);
  }

  function openLane(laneOrId) {
    const target = laneOrId && typeof laneOrId === 'object' ? laneOrId : { laneId: laneOrId };
    openFromOutside({ level: 'lane', laneId: target.laneId || target.lane_id });
  }

  function openGoal(laneOrId, goalId, goalTitle) {
    if (laneOrId && typeof laneOrId === 'object') {
      const target = laneOrId;
      openFromOutside({ level: 'goal', laneId: target.laneId || target.lane_id, goalId: target.goalId ?? target.goal_id ?? null, goalTitle: target.goalTitle || target.title || null });
      return;
    }
    openFromOutside({ level: 'goal', laneId: laneOrId, goalId: goalId == null ? null : goalId, goalTitle: goalTitle || null });
  }

  function openSpec(laneOrTarget, goalId, specId, specTitle, goalTitle) {
    if (laneOrTarget && typeof laneOrTarget === 'object') {
      const target = laneOrTarget;
      const laneId = target.laneId || target.lane_id;
      const targetGoalId = target.goalId ?? target.goal_id ?? null;
      const targetSpecId = target.specId || target.spec_id;
      openFromOutside({ level: 'spec', laneId, goalId: targetGoalId,
        goalTitle: target.goalTitle || target.goal_title || findGoalTitle(laneId, targetGoalId, targetSpecId),
        specId: targetSpecId, specTitle: target.specTitle || target.spec_title || target.title || null });
      return;
    }
    const targetGoalId = goalId == null ? null : goalId;
    openFromOutside({ level: 'spec', laneId: laneOrTarget, goalId: targetGoalId,
      goalTitle: goalTitle || findGoalTitle(laneOrTarget, targetGoalId, specId), specId, specTitle: specTitle || null });
  }

  function back() {
    if (stack.length > 1) { leaveTop(); navigate(stack.slice(0, -1)); } else close();
  }

  function close() {
    // Sent once: each screen records its lines again when it is next drawn.
    leave({ closing: true });
    map.reset();
    ui.held = null;
    if (typeof navigation.onClose === 'function') navigation.onClose();
  }

  root.addEventListener('click', handleClick);
  const onResize = () => { if (seen && ui.route.level === 'all') render(); };
  if (view && typeof view.addEventListener === 'function') view.addEventListener('resize', onResize);
  if (reads && typeof reads.subscribe === 'function') unsubscribe = reads.subscribe(render);
  // A new connection's feed replaces every screen's visit and holds; nothing is marked for the change, and an open list
  // continues its visit without marking its scope again.
  if (updates && typeof updates.subscribe === 'function') unsubscribeFeed = updates.subscribe(() => {
    const feed = currentFeed();
    for (const screen of stack) if (screen.feed !== feed) { dropViews(screen); screen.feed = feed; }
    render();
  });
  // Ages on the first page move on every 15 seconds, as on the phone; not while a keyboard user is inside the card, and
  // not at all while the card is off screen.
  const timers = globalThis;
  let tick = null;
  function startTick() {
    if (tick !== null) return;
    tick = timers.setInterval(() => {
      if (destroyed || ui.route.level !== 'all' || (doc.activeElement && doc.activeElement !== doc.body && root.contains(doc.activeElement))) return;
      try { render(); } catch (_) { /* A card whose document has gone draws nothing more. */ }
    }, AGE_TICK_MS);
    // A card left mounted never holds a test process open.
    if (tick && typeof tick.unref === 'function') tick.unref();
  }
  function stopTick() {
    if (tick !== null) timers.clearInterval(tick);
    tick = null;
  }
  if (seen) startTick();
  /** The shell calls this whenever the seat or its face may have changed. The stack stays, so the card returns where it was. */
  function visibilityChanged() {
    if (destroyed || onScreen() === seen) return;
    seen = !seen;
    if (seen) { startTick(); render(); } else { leave(); stopTick(); }
  }
  render();
  return {
    render,
    openLane,
    openGoal,
    openSpec,
    openTarget(target) {
      if (target && (target.specId || target.spec_id)) return openSpec(target);
      if (target && (target.goalId || target.goal_id)) return openGoal(target);
      if (target) return openLane(target);
    },
    back,
    close,
    visibilityChanged,
    /** What the map's +N does: open the quiet fold when needed and bring the first of these lanes to the top. */
    showLanes: ids => scrollToCards(ids),
    getRoute: () => ({ ...ui.route }),
    motion,
    destroy() {
      if (destroyed) return;
      leaveTop();
      destroyed = true;
      for (const screen of stack) dropViews(screen);
      root.removeEventListener('click', handleClick);
      if (view && typeof view.removeEventListener === 'function') view.removeEventListener('resize', onResize);
      if (typeof unsubscribe === 'function') unsubscribe();
      if (typeof unsubscribeFeed === 'function') unsubscribeFeed();
      stopTick();
      motion.settle();
      unmountQuestionHosts();
      map.destroy();
      root.replaceChildren();
    },
  };
}

module.exports = { buildLanesViewModel, laneMarkNode, mountLanesCard, renderLaneIcon };
