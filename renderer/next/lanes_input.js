'use strict';

const { readableLaneClass } = require('../../pentacle-chat-core/src/services/readableLanes.ts');
const { readableLaneEntries } = require('../../pentacle-chat-core/src/services/lanesMap.ts');

// The web adapter of the shared lanes rules. The rules read one presentation input (`LaneViewLane`); this turns a web
// inventory lane and the question state into it, as the phone's own code does for its inventory. Which question a
// lane's button answers is routed in `lanes.js`, not here.

function asArray(value) {
  return Array.isArray(value) ? value : [];
}

function mapValue(map, key) {
  if (map instanceof Map) return map.get(key);
  return map && typeof map === 'object' ? map[key] : undefined;
}

function previewMembers(lane) {
  return asArray(lane && lane.progress && lane.progress.members);
}

/** The wire's four counts (moving, blocked, queued, done); the web normalizer holds them as an object. */
function countsTuple(counts) {
  if (Array.isArray(counts) && counts.length === 4) return [counts[0], counts[1], counts[2], counts[3]];
  if (counts && typeof counts === 'object' && !Array.isArray(counts)) return [counts.moving, counts.blocked, counts.queued, counts.done];
  return undefined;
}

/** The phone's `laneWorking`: an active lane whose lead or a member's seat is working. */
function laneIsWorking(lane) {
  return lane.state === 'active' && (
    (lane.lead && lane.lead.presence && lane.lead.presence.working === true)
    || previewMembers(lane).some(member => asArray(member && member.seats).some(seat => seat && seat.activity === 'working')));
}

/** A visible-chat question for the lane, or the phone's `laneNeedsYou`: a member with an open question. */
function laneNeedsYou(lane, questions) {
  if (asArray(mapValue(questions && questions.byLane, lane.lane_id)).length > 0) return true;
  return lane.state !== 'done' && previewMembers(lane).some(member => Number(member && member.open_questions && member.open_questions.count || 0) > 0);
}

/** One web lane as the shared rules read it. A null or missing road and a null default goal are absent. */
function laneView(lane) {
  const { goal_road: road, goal_classes: classes, goal_counts: counts, default_goal: defaultGoal, ...rest } = lane;
  const view = { ...rest };
  if (typeof road === 'string') view.goal_road = road;
  if (typeof classes === 'string') view.goal_classes = classes;
  const tuple = countsTuple(counts);
  if (tuple) view.goal_counts = tuple;
  if (defaultGoal) view.default_goal = defaultGoal;
  return view;
}

/** Every lane with its class, working flag and needs-you mark, in the inventory's order. */
function laneInputs(lanes, questions) {
  return asArray(lanes).map(source => {
    const lane = laneView(source);
    const working = laneIsWorking(source) === true;
    return { source, lane, working, cls: readableLaneClass(lane, working), question: laneNeedsYou(source, questions) };
  });
}

/** Entries of the card's first page: a project is one entry, a lane with no project is its own. Parked lanes are left out. */
function laneEntries(inventory, inputs) {
  return readableLaneEntries({ projects: asArray(inventory && inventory.projects) }, inputs);
}

module.exports = { countsTuple, laneEntries, laneInputs, laneIsWorking, laneNeedsYou, laneView };
