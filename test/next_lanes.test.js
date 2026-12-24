'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { buildLanesViewModel, mountLanesCard } = require('../renderer/next/lanes');
const { createQuestions } = require('../renderer/next/questions');
const { applyWorkLanesFrame, emptyWorkLanesInventory } = require('../pentacle-chat-core/src/services/workLanes.ts');
const liveLaneFixture = require('./fixtures/next_lanes_live_redacted.json');

function goal(goalId, title, rank, extra = {}) {
  return { goal_id: goalId, title, rank, state: 'in_progress', done: 0, total: 2, moving: 1, blocked: 0, working: false, ...extra };
}

function member(specId, goalId = 'goal-a', extra = {}) {
  return { spec_id: specId, goal_id: goalId, title: `Synthetic spec ${specId}`, status: 'ready_for_dev', ...extra };
}

function lane(extra = {}) {
  const goals = [goal('goal-a', 'Synthetic goal', 1)];
  const suppliedProgress = extra.progress || {};
  const previewMembers = Array.isArray(suppliedProgress.members) ? suppliedProgress.members
    : Array.isArray(extra.members) ? extra.members : [];
  const previewTotal = Object.prototype.hasOwnProperty.call(suppliedProgress, 'members_total') ? suppliedProgress.members_total
    : Object.prototype.hasOwnProperty.call(extra, 'members_total') ? extra.members_total : previewMembers.length;
  return {
    lane_id: 'lane-a', title: 'Synthetic lane', icon: 'flask', detail_revision: 'rev-a',
    goals, goals_total: goals.length, goal_road: 'm', goal_classes: 'm', goal_counts: [1, 0, 0, 0],
    members: [], members_total: 0,
    ...extra,
    progress: { ...suppliedProgress, members: previewMembers, members_total: previewTotal },
  };
}

function inventory(lanes) {
  return { lanes, truncated: false, counts: { open: lanes.length } };
}

function heldReply(laneId, goals, members, extra = {}) {
  return {
    type: 'work_lanes.show.ok',
    lane: { lane_id: laneId },
    projection: { lane_id: laneId, goals, members, members_total: members.length, ...extra.projection },
    members,
    members_total: members.length,
    detail_revision: 'rev-a',
  };
}

function readController(reads = {}) {
  const listeners = new Set();
  return {
    ...reads,
    listeners,
    subscribe(listener) { listeners.add(listener); return () => listeners.delete(listener); },
    publish() { for (const listener of [...listeners]) listener(); },
  };
}

function notification() {
  return {
    notification_id: 'notice-a', producer: 'agent_question.v1', state: 'open', title: 'Synthetic question',
    question: {
      question_id: 'question-a', state: 'open', producer_stream_id: 'stream-chat', spec_id: 'spec-a',
      response_mode: 'single_choice', options: [{ label: 'Continue', value: 'yes' }],
    },
  };
}

function makeDom() {
  const dom = new JSDOM('<!doctype html><html><body><div id="root"></div></body></html>');
  return { dom, root: dom.window.document.getElementById('root'), document: dom.window.document };
}

function roadGoal(laneId, index, letter, overrides = {}) {
  const common = { goal_id: `${laneId}-goal-${index}`, title: `Synthetic goal ${index}`, rank: index + 1, pos: index,
    state: 'in_progress', done: 0, total: 2, moving: 1, blocked: 0, working: false };
  const byClass = letter === 'b' ? { state: 'in_progress', total: 4, blocked: 2, moving: 0, working: false }
    : letter === 'w' ? { state: 'in_progress', moving: 0, blocked: 0, working: true }
      : letter === 'm' ? { state: 'in_progress', moving: 1, blocked: 0, working: false }
        : letter === 'q' ? { state: 'not_started', total: 0, done: 0, moving: 0, blocked: 0, working: false }
          : { state: 'done', total: 2, done: 2, moving: 0, blocked: 0, working: false };
  return { ...common, ...byClass, ...overrides };
}

function goalCountSummary(classes) {
  const counts = { moving: 0, blocked: 0, queued: 0, done: 0 };
  for (const letter of classes) {
    if (letter === 'w' || letter === 'm') counts.moving += 1;
    else if (letter === 'b') counts.blocked += 1;
    else if (letter === 'q') counts.queued += 1;
    else if (letter === 'd') counts.done += 1;
  }
  return counts;
}

function questionSnapshot(laneId, placed) {
  const byLane = new Map([[laneId, placed]]);
  const byGoal = new Map([[laneId, new Map()]]);
  const bySpec = new Map();
  for (const item of placed) {
    const placement = item.placement;
    const list = byGoal.get(laneId).get(placement.goalId) || [];
    list.push(item);
    byGoal.get(laneId).set(placement.goalId, list);
    const specList = bySpec.get(placement.specId) || [];
    specList.push(item);
    bySpec.set(placement.specId, specList);
  }
  return { byLane, byGoal, bySpec, youSaidBySpec: new Map() };
}

function placedQuestion(laneId, goalId, specId, questionId) {
  return { id: questionId, placement: { kind: 'lane_goal', laneId, goalId, specId } };
}

function normalizedPreviewFrame({ membersTotal = 1, members } = {}) {
  const goalId = 'g_0123456789abcdef01234567';
  const preview = members || [{ spec_id: 'synthetic-preview-spec', goal_id: goalId, title: 'Synthetic preview spec',
    status: 'ready_for_dev', open_questions: { count: 1, first_question_id: 'synthetic-preview-question' } }];
  const rawLane = {
    lane_id: 'wl-synthetic-preview', title: 'Synthetic preview lane', state: 'active',
    detail_revision: 'a'.repeat(64), goals: [{ goal_id: goalId, title: 'Synthetic preview goal', rank: 1,
      state: 'in_progress', done: 0, total: 1, moving: 1, blocked: 0, working: false, pos: 0 }],
    goals_total: 1, goal_road: 'm', goal_classes: 'm-', goal_counts: [1, 0, 0, 0], members_total: membersTotal,
    members: preview,
  };
  return applyWorkLanesFrame(emptyWorkLanesInventory(), {
    type: 'work_lanes.inventory', lanes: [rawLane], counts: { open: 1, active: 1, paused: 0, blocked: 0 },
  });
}

test('normalized preview membership drives question marks and spec fallback while lane open still reads detail', () => {
  const normalized = normalizedPreviewFrame();
  const normalizedLane = normalized.lanes[0];
  assert.equal(normalizedLane.members, undefined, 'the core normalizer nests preview membership under progress');
  assert.equal(normalizedLane.progress.members_total, 1);
  assert.equal(normalizedLane.progress.members.length, 1);

  const root = buildLanesViewModel({ inventory: normalized });
  assert.equal(root.cards.get(normalizedLane.lane_id).question, true, 'the lane card on the first page carries the question mark');

  const laneModel = buildLanesViewModel({ inventory: normalized, route: { level: 'lane', laneId: normalizedLane.lane_id } });
  assert.equal(laneModel.stops[0].question, true);
  assert.equal(laneModel.detailHeld, false);

  const specModel = buildLanesViewModel({ inventory: normalized,
    route: { level: 'spec', laneId: normalizedLane.lane_id, goalId: normalizedLane.goals[0].goal_id, specId: 'synthetic-preview-spec' } });
  assert.equal(specModel.member.title, 'Synthetic preview spec');

  let memberRequests = 0;
  const reads = readController({ requestMembers() { memberRequests += 1; } });
  const { dom, root: mountRoot } = makeDom();
  const control = mountLanesCard(mountRoot, { getState: () => ({ inventory: normalized }), reads });
  assert.equal(memberRequests, 0, 'root question evidence needs no full membership read');
  control.openLane(normalizedLane.lane_id);
  assert.equal(memberRequests, 1, 'opening a lane always reads members for complete goals and detail-only facts');
  control.destroy();
  dom.window.close();

  const partial = normalizedPreviewFrame({ membersTotal: 2 });
  let partialRequests = 0;
  const partialReads = readController({ requestMembers() { partialRequests += 1; } });
  const partialDom = makeDom();
  const partialControl = mountLanesCard(partialDom.root, { getState: () => ({ inventory: partial }), reads: partialReads });
  partialControl.openLane(partial.lanes[0].lane_id);
  assert.equal(partialRequests, 1, 'a capped preview still requests the full member detail');
  partialControl.destroy();
  partialDom.dom.window.close();

  const countBelowPreview = normalizedPreviewFrame({ membersTotal: 0, members: [{ spec_id: 'synthetic-finished-preview',
    goal_id: null, title: 'Synthetic finished preview', status: 'completed', terminal: 'completed' }] });
  const finishedPreview = buildLanesViewModel({ inventory: countBelowPreview,
    route: { level: 'lane', laneId: countBelowPreview.lanes[0].lane_id } });
  assert.equal(finishedPreview.finishedEarlierCount, 1, 'a total below preview length is treated as a complete member set');
});

test('current-revision cached member detail remains visible during loading and failed refresh states', () => {
  const normalized = normalizedPreviewFrame({ membersTotal: 2 });
  const item = normalized.lanes[0];
  const completeMembers = [...item.progress.members,
    member('synthetic-preview-spec-2', item.goals[0].goal_id, { status: 'in_progress' })];
  const reply = { ...heldReply(item.lane_id, item.goals, completeMembers), detail_revision: item.detail_revision };

  for (const status of ['loading', 'failed']) {
    const reads = readController({ getRead: (_laneId, kind) => kind === 'members'
      ? { status, reply, detailRevision: item.detail_revision, error: status === 'failed' ? 'Synthetic refresh failure' : null }
      : { status: 'idle', reply: null } });
    const model = buildLanesViewModel({ inventory: normalized, reads, route: { level: 'lane', laneId: item.lane_id } });
    assert.equal(model.detailHeld, true, `${status} keeps current-revision detail available`);
    assert.equal(model.stops[0].members.length, 2);
    assert.equal(model.readStatus, status);
    assert.equal(model.retry, status === 'failed');
  }
});

test('held road goals outside the preview use complete classes and hidden no-road goals use their reply classes', () => {
  const roadGoals = [
    goal('road-a', 'Road A', 1, { pos: 0, moving: 0, blocked: 2, working: false }),
    goal('road-b', 'Road B', 2, { pos: 1, moving: 1, blocked: 0, working: false }),
    goal('road-hidden', 'Road hidden', 3, { pos: 2, moving: 0, blocked: 2, working: false }),
  ];
  const roadLane = lane({ goals: roadGoals.slice(0, 2), goals_total: 3, goal_road: 'bmw', goal_classes: 'bm-' });
  const roadReads = readController({ getRead: () => ({ status: 'held', reply: heldReply(roadLane.lane_id, roadGoals, [], { projection: { goal_classes: 'bmw-' } }) }) });
  const roadModel = buildLanesViewModel({ inventory: inventory([roadLane]), reads: roadReads, route: { level: 'lane', laneId: roadLane.lane_id } });
  assert.deepEqual(roadModel.stops.map(stop => stop.goalClass), ['blocked', 'moving', 'working']);
  assert.deepEqual(roadModel.stops.map(stop => stop.number), [1, 2, 3]);

  const noRoadGoals = [
    goal('wide-a', 'Wide A', 1, { moving: 1, blocked: 0, working: false }),
    goal('wide-b', 'Wide B', 2, { moving: 1, blocked: 0, working: false }),
    goal('wide-hidden', 'Wide hidden', 3, { moving: 1, blocked: 0, working: false }),
    goal('wide-last', 'Wide last', 4, { moving: 1, blocked: 0, working: false }),
  ];
  const noRoadLane = lane({ goals: noRoadGoals.slice(0, 2), goals_total: 65, goal_road: null, goal_classes: 'bm-' });
  const noRoadReads = readController({ getRead: () => ({ status: 'held', reply: heldReply(noRoadLane.lane_id, noRoadGoals, [], { projection: { goal_classes: 'wqbd-' } }) }) });
  const noRoadModel = buildLanesViewModel({ inventory: inventory([noRoadLane]), reads: noRoadReads, route: { level: 'lane', laneId: noRoadLane.lane_id } });
  assert.deepEqual(noRoadModel.stops.map(stop => stop.goal.title), noRoadGoals.map(row => row.title));
  assert.deepEqual(noRoadModel.stops.map(stop => stop.goalClass), ['working', 'queued', 'blocked', 'done']);
  assert.ok(noRoadModel.stops.every(stop => stop.number === null));
});

test('redacted live inventory and capped detail retain production-shaped synthetic goal IDs', () => {
  assert.equal(liveLaneFixture.capture.redacted, true);
  assert.match(liveLaneFixture.capture.raw_sha256.inventory, /^[a-f0-9]{64}$/);
  assert.match(liveLaneFixture.capture.raw_sha256.detail, /^[a-f0-9]{64}$/);
  assert.equal(liveLaneFixture.inventory.lanes.length, liveLaneFixture.capture.open_lane_count);
  const normalizedInventory = applyWorkLanesFrame(emptyWorkLanesInventory(), {
    type: 'work_lanes.inventory', ...liveLaneFixture.inventory,
  });
  assert.equal(normalizedInventory.lanes.length, liveLaneFixture.inventory.lanes.length);
  for (const rawLane of liveLaneFixture.inventory.lanes) {
    const normalizedLane = normalizedInventory.lanes.find(item => item.lane_id === rawLane.lane_id);
    assert.ok(normalizedLane, `normalizer retains ${rawLane.lane_id}`);
    assert.deepEqual(normalizedLane.goals.map(item => item.goal_id), rawLane.goals.map(item => item.goal_id));
    assert.deepEqual(normalizedLane.progress.members.map(item => item.goal_id), rawLane.members.map(item => item.goal_id ?? null));
  }
  const capped = liveLaneFixture.inventory.lanes.filter(item => item.goals_total > item.goals.length);
  assert.equal(capped.length, 1);
  const lane = capped[0];
  const detail = liveLaneFixture.capped_detail;
  assert.equal(lane.lane_id, detail.lane.lane_id);
  assert.equal(lane.goals_total, detail.projection.goals_total);
  assert.equal(lane.goals.length, 8);
  assert.equal(detail.projection.goals.length, 11);
  assert.equal(lane.members_total, detail.members_total);
  assert.equal(detail.members.length, detail.members_total);

  const identifiers = [];
  const goalIds = [];
  const collectIds = value => {
    if (!value || typeof value !== 'object') return;
    if (Array.isArray(value)) return value.forEach(collectIds);
    for (const [key, child] of Object.entries(value)) {
      if (key === 'goal_id' && typeof child === 'string') goalIds.push(child);
      else if (key.endsWith('_id') && typeof child === 'string') identifiers.push(child);
      else collectIds(child);
    }
  };
  collectIds(liveLaneFixture.inventory);
  collectIds(detail);
  assert.ok(identifiers.length > 0);
  assert.ok(identifiers.every(id => id.startsWith('synthetic-')));
  assert.ok(goalIds.length > 0);
  assert.ok(goalIds.every(id => /^g_[0-9a-f]{24}$/.test(id)));

  const normalizedDetail = applyWorkLanesFrame(emptyWorkLanesInventory(), {
    type: 'work_lanes.inventory',
    lanes: [{ ...lane, ...detail.projection }],
  }).lanes[0];
  assert.ok(normalizedDetail);
  assert.deepEqual(normalizedDetail.goals.map(item => item.goal_id), detail.projection.goals.map(item => item.goal_id));
  assert.deepEqual(normalizedDetail.progress.members.map(item => item.goal_id), detail.projection.members.map(item => item.goal_id ?? null));

  let held = false;
  const reads = readController({ getRead: (laneId, kind) => held && laneId === lane.lane_id
    && (kind === 'goals' || kind === 'members')
    ? { status: 'held', reply: detail }
    : { status: 'idle', reply: null } });
  const before = buildLanesViewModel({ inventory: liveLaneFixture.inventory, reads });
  const beforeCard = before.cards.get(lane.lane_id);
  assert.deepEqual(beforeCard.lead, [], 'without the updates feed a card shows no lead goals');
  const withFeed = buildLanesViewModel({ inventory: liveLaneFixture.inventory, reads, feed: true }).cards.get(lane.lane_id);
  assert.ok(withFeed.lead.length <= 2, 'a card leads with at most two goals, from its previews alone');
  assert.ok(withFeed.lead.every(line => lane.goals.some(item => item.goal_id === line.goalId)), 'lead goals are sent previews');
  const preview = buildLanesViewModel({ inventory: liveLaneFixture.inventory, reads,
    route: { level: 'lane', laneId: lane.lane_id } });
  assert.equal(preview.stops.length, 8);
  assert.ok(preview.more > 0);

  held = true;
  const complete = buildLanesViewModel({ inventory: liveLaneFixture.inventory, reads,
    route: { level: 'lane', laneId: lane.lane_id } });
  assert.equal(complete.detailHeld, true);
  assert.equal(complete.stops.slice(0, 11).length, detail.projection.goals.length);
  assert.equal(complete.more, 0);
});

// D24 drawn on the L11 card: its two blocked lead goals show only while the updates feed is on, as on the phone.
test('the L11 card from home draws no lead goal rows without the updates feed, and its two blocked lead goals with it', () => {
  const goals = [...'bbwmqwwbwbw'].map((letter, index) => roadGoal('lane-l11', index, letter));
  const item = lane({ lane_id: 'lane-l11', title: 'Synthetic L11', goals: [0, 1, 2, 3, 5, 6, 8, 10].map(position => goals[position]),
    goals_total: 11, goal_road: 'bbwmqwwbwbw', goal_classes: 'bbwmwwwwd', goal_counts: [6, 4, 1, 0], members: [], members_total: 40 });
  const reads = readController({ getRead: () => ({ status: 'idle', reply: null }) });
  const feedOn = { getFeed: () => ({ read: async () => ({ type: 'work_lanes.updates.ok', rows: [], next: null, new_total: 0, head: 0 }),
    mark: async () => ({ type: 'work_lanes.updates.seen.ok', mark: 1 }) }), subscribe: () => () => {} };
  const rows = updates => {
    const { dom, root } = makeDom();
    const control = mountLanesCard(root, { getState: () => ({ inventory: inventory([item]) }), reads, ...(updates ? { updates } : {}) });
    const lines = [...root.querySelectorAll('[data-testid^="next-lanes-goal-line-lane-l11-"]')].map(node => node.textContent);
    const card = !!root.querySelector('[data-testid="next-lanes-card-lane-l11"]');
    control.destroy();
    dom.window.close();
    return { card, lines };
  };
  assert.deepEqual(rows(null), { card: true, lines: [] }, 'without the feed the card is drawn with no lead goal rows');
  assert.deepEqual(rows(feedOn), { card: true, lines: [`${goals[0].title}blocked`, `${goals[1].title}blocked`] },
    'with the feed the first two previews lead the card, both blocked');
});

test('U3 L11: the full road, eight-record preview, forty members and question placement stay observable', () => {
  const road = 'bbwmqwwbwbw';
  const sentPositions = [0, 1, 2, 3, 5, 6, 8, 10];
  const goals = [...road].map((letter, index) => roadGoal('lane-l11', index, letter));
  const allMembers = Array.from({ length: 40 }, (_, index) => {
    const position = index === 7 ? 7 : index === 20 ? 2 : index % goals.length;
    const questions = index === 7 || index === 20
      ? { open_questions: { count: 1, first_question_id: `question-${index}` } }
      : {};
    return member(`l11-spec-${String(index).padStart(2, '0')}`, goals[position].goal_id, questions);
  });
  const item = lane({
    lane_id: 'lane-l11', title: 'Synthetic L11', goals: sentPositions.map(position => goals[position]),
    goals_total: 11, goal_road: road, goal_classes: 'bbwmwwwwd', goal_counts: [6, 4, 1, 0],
    default_goal: { state: 'done', done: 1, total: 1 },
    members: allMembers.slice(0, 8), members_total: 40,
  });
  const memberPages = [allMembers.slice(0, 32), allMembers.slice(32)];
  const joinedMembers = memberPages.flat();
  const projection = { goal_classes: `${road}d`, default_goal: item.default_goal, goals_total: 11 };
  let goalsRead = { status: 'idle', reply: null };
  let membersRead = { status: 'idle', reply: null };
  const reads = readController({
    getRead: (_laneId, kind) => kind === 'goals' ? goalsRead : kind === 'members' ? membersRead : null,
  });
  const noQuestions = buildLanesViewModel({ inventory: inventory([item]), reads }).cards.get(item.lane_id);
  assert.deepEqual(noQuestions.lead, [], 'without the updates feed a card shows no lead goals');
  assert.equal(noQuestions.question, true, 'the sent preview already knows a goal has an open question');
  const previewLead = buildLanesViewModel({ inventory: inventory([item]), reads, feed: true }).cards.get(item.lane_id);
  assert.deepEqual(previewLead.lead.map(line => [line.title, line.goalClass, line.blocked]), [
    [goals[0].title, 'blocked', true], [goals[1].title, 'blocked', true],
  ], 'the first two previews lead the card, before any goals read');

  const laneBeforeRead = buildLanesViewModel({ inventory: inventory([item]), reads, route: { level: 'lane', laneId: item.lane_id } });
  assert.deepEqual(laneBeforeRead.stops.map(stop => stop.goal.title), item.goals.map(goal => goal.title));
  assert.equal(laneBeforeRead.stops.length, 8);
  assert.equal(laneBeforeRead.more, 3);

  goalsRead = { status: 'held', reply: heldReply(item.lane_id, goals, [], { projection }) };

  // A goals-only read drives the card's goal lines but the open lane stays on its sent preview.
  const laneAfterGoalsRead = buildLanesViewModel({ inventory: inventory([item]), reads, route: { level: 'lane', laneId: item.lane_id } });
  assert.deepEqual(laneAfterGoalsRead.stops.map(stop => stop.goal.title), item.goals.map(goal => goal.title));
  assert.equal(laneAfterGoalsRead.stops.length, 8);
  assert.equal(laneAfterGoalsRead.more, 3);

  const questions = questionSnapshot(item.lane_id, [
    placedQuestion(item.lane_id, goals[2].goal_id, allMembers[20].spec_id, 'question-off-preview'),
    placedQuestion(item.lane_id, goals[7].goal_id, allMembers[7].spec_id, 'question-preview'),
  ]);
  const placedRoot = buildLanesViewModel({ inventory: inventory([item]), reads, questions, feed: true }).cards.get(item.lane_id);
  assert.equal(placedRoot.question, true, 'placed questions mark the card, on and off the preview');
  assert.deepEqual(placedRoot.lead.map(line => line.title), [goals[0].title, goals[1].title]);
  assert.deepEqual(placedRoot.segments, { done: 0, moving: 6, blocked: 4, total: 11 }, 'the card bar counts the full road');

  const updated = { ...item, goal_road: `ww${road.slice(2)}`, goal_classes: 'wwwmwwwwd', goal_counts: [8, 2, 1, 0] };
  const changedInventory = buildLanesViewModel({ inventory: inventory([updated]), reads, feed: true }).cards.get(item.lane_id);
  assert.deepEqual(changedInventory.segments, { done: 0, moving: 8, blocked: 2, total: 11 }, 'a newer inventory changes the bar the card shows');
  assert.deepEqual(changedInventory.lead.map(line => line.goalClass), ['working', 'working']);

  assert.deepEqual(memberPages.map(page => page.length), [32, 8]);
  membersRead = { status: 'held', reply: heldReply(item.lane_id, goals, joinedMembers, { projection }) };
  const laneHeld = buildLanesViewModel({ inventory: inventory([item]), reads, questions, route: { level: 'lane', laneId: item.lane_id } });
  assert.equal(laneHeld.detailHeld, true);
  assert.deepEqual(laneHeld.stops.map(stop => stop.goal.title), goals.map(goal => goal.title));
  assert.deepEqual(laneHeld.stops.map(stop => stop.number), Array.from({ length: 11 }, (_, index) => index + 1));
  assert.equal(laneHeld.more, 0);
  assert.equal(laneHeld.stops.reduce((count, stop) => count + stop.members.length, 0), 40);
  assert.equal(laneHeld.stops.find(stop => stop.goalId === goals[2].goal_id).question, true);
  assert.equal(laneHeld.stops.find(stop => stop.goalId === goals[7].goal_id).question, true);
});

test('U3 L65: no-road detail preserves daemon order, record classes and the default stop', () => {
  const sentClasses = 'bbwmwwww';
  const completeClasses = `${sentClasses}${'w'.repeat(57)}b`;
  const titles = [];
  const goals = Array.from(completeClasses.slice(0, 65), (letter, index) => {
    const identity = index === 6 ? { goal_id: 'a-goal-zulu', title: 'Zulu', rank: 50 }
      : index === 7 ? { goal_id: 'z-goal-alpha', title: 'Alpha', rank: 50 }
        : { goal_id: `lane-l65-goal-${index}`, title: `Synthetic no-road goal ${index}`, rank: 100 - index };
    const row = roadGoal('lane-l65', index, letter, identity);
    delete row.pos;
    titles.push(row.title);
    return row;
  });
  const defaultGoal = { state: 'in_progress', done: 0, total: 1, moving: 1, blocked: 0, working: false };
  const questionMember = member('l65-question-spec', goals[2].goal_id, {
    open_questions: { count: 1, first_question_id: 'l65-question' },
  });
  const looseMember = member('l65-no-goal-spec', null, { status: 'in_progress', lead_seat: { stream_id: 'fixture:lead' } });
  const item = lane({
    lane_id: 'lane-l65', title: 'Synthetic L65', goals: goals.slice(0, 8), goals_total: 65,
    goal_road: null, goal_classes: `${sentClasses}w`, goal_counts: [63, 2, 0, 0], default_goal: defaultGoal,
    members: [questionMember, looseMember], members_total: 2,
  });
  const projection = { goal_classes: completeClasses, goals_total: 65, default_goal: { ...defaultGoal, blocked: 1 } };
  let goalsRead = { status: 'idle', reply: null };
  let membersRead = { status: 'idle', reply: null };
  const reads = readController({
    getRead: (_laneId, kind) => kind === 'goals' ? goalsRead : kind === 'members' ? membersRead : null,
  });
  const question = placedQuestion(item.lane_id, goals[2].goal_id, questionMember.spec_id, 'l65-question');
  const questions = questionSnapshot(item.lane_id, [question]);

  const beforeRoot = buildLanesViewModel({ inventory: inventory([item]), reads, questions, feed: true }).cards.get(item.lane_id);
  assert.deepEqual(beforeRoot.lead.map(line => [line.title, line.goalClass]), [
    [goals[0].title, 'blocked'], [goals[1].title, 'blocked'],
  ], 'a capped no-road lane leads with its first two sent previews');
  assert.equal(beforeRoot.question, true);
  const beforeLane = buildLanesViewModel({ inventory: inventory([item]), reads, questions, route: { level: 'lane', laneId: item.lane_id } });
  assert.deepEqual(beforeLane.stops.slice(0, 8).map(stop => stop.goal.title), titles.slice(0, 8));
  assert.equal(beforeLane.stops.every(stop => stop.number === null && stop.position === null), true);
  assert.equal(beforeLane.more, 57);

  const detail = heldReply(item.lane_id, goals, [questionMember, looseMember], { projection });
  goalsRead = { status: 'held', reply: heldReply(item.lane_id, goals, [], { projection }) };
  const afterGoalsOnly = buildLanesViewModel({ inventory: inventory([item]), reads, questions, route: { level: 'lane', laneId: item.lane_id } });
  assert.deepEqual(afterGoalsOnly.stops.slice(0, 8).map(stop => stop.goal.title), titles.slice(0, 8));
  assert.equal(afterGoalsOnly.more, 57);
  const afterGoalsRoot = buildLanesViewModel({ inventory: inventory([item]), reads, questions, feed: true }).cards.get(item.lane_id);
  assert.deepEqual(afterGoalsRoot.lead, beforeRoot.lead, 'a held goals read does not change the card: home reads previews alone');

  membersRead = { status: 'held', reply: detail };
  const afterMembers = buildLanesViewModel({ inventory: inventory([item]), reads, questions, route: { level: 'lane', laneId: item.lane_id } });
  assert.deepEqual(afterMembers.stops.slice(0, 65).map(stop => stop.goal.title), titles);
  assert.equal(afterMembers.stops.length, 66);
  assert.deepEqual(afterMembers.stops.map(stop => stop.number), Array(66).fill(null));
  assert.deepEqual(afterMembers.stops.map(stop => stop.position), Array(66).fill(null));
  assert.equal(afterMembers.stops[6].goal.title, 'Zulu');
  assert.equal(afterMembers.stops[7].goal.title, 'Alpha');
  assert.deepEqual(afterMembers.stops.slice(0, 65).map(stop => stop.goalClass), [...completeClasses.slice(0, 65)].map(letter => ({ b: 'blocked', w: 'working', m: 'moving', q: 'queued', d: 'done' })[letter]));
  const noGoalStop = afterMembers.stops[65];
  assert.equal(noGoalStop.isDefault, true);
  assert.equal(noGoalStop.goalClass, 'blocked', 'the held complete classes override the capped inventory default class');
  assert.equal(noGoalStop.members.length, 1);
  assert.equal(noGoalStop.members[0].spec_id, looseMember.spec_id);
  assert.equal(noGoalStop.sections.find(section => section.kind === 'in_progress')?.rows[0]?.member.spec_id, looseMember.spec_id);
});

test('U3 L65: a moved working seat keeps the last root read until the no-road lane is opened', () => {
  const oldClasses = `${'d'.repeat(8)}wm${'d'.repeat(55)}`;
  const movedClasses = `${'d'.repeat(8)}mw${'d'.repeat(55)}`;
  const goals = [...oldClasses].map((letter, index) => {
    const identity = index === 8 ? { goal_id: 'synthetic-unsent-a', title: 'Synthetic unsent A' }
      : index === 9 ? { goal_id: 'synthetic-unsent-b', title: 'Synthetic unsent B' }
        : { goal_id: `synthetic-seat-goal-${index}`, title: `Synthetic seat goal ${index}` };
    const row = roadGoal('lane-seat-move', index, letter, identity);
    delete row.pos;
    return row;
  });
  const movedGoals = [...movedClasses].map((letter, index) => roadGoal('lane-seat-move', index, letter, goals[index]));
  for (const row of movedGoals) delete row.pos;
  const item = lane({ lane_id: 'lane-seat-move', title: 'Synthetic seat lane', goals: goals.slice(0, 8), goals_total: 65,
    goal_road: null, goal_classes: 'd'.repeat(8), goal_counts: [2, 0, 0, 63], members: [], members_total: 2 });
  const frame = inventory([item]);
  const workingSeat = (id, activity) => ({ stream_id: id, role: null, host: null, visibility: null, parent_stream_id: null,
    activity, last_activity: null });
  const movedMembers = [
    member('synthetic-seat-member-a', goals[8].goal_id, { status: 'in_progress', seats: [workingSeat('synthetic-seat-a', 'idle')] }),
    member('synthetic-seat-member-b', goals[9].goal_id, { status: 'in_progress', seats: [workingSeat('synthetic-seat-b', 'working')] }),
  ];
  const goalsRead = { status: 'held', reply: heldReply(item.lane_id, goals, [], { projection: { goal_classes: oldClasses } }) };
  const refreshedReply = heldReply(item.lane_id, movedGoals, movedMembers, { projection: { goal_classes: movedClasses } });
  let membersRead = { status: 'idle', reply: null };
  let memberRequests = 0;
  const reads = readController({
    getRead: (_laneId, kind) => kind === 'goals' ? goalsRead : kind === 'members' ? membersRead : null,
    requestMembers() {
      memberRequests += 1;
      membersRead = { status: 'held', reply: refreshedReply };
      reads.publish();
      return Promise.resolve(membersRead);
    },
  });

  const oldRoot = buildLanesViewModel({ inventory: frame, reads, feed: true }).cards.get(item.lane_id);
  assert.deepEqual(oldRoot.lead, [], 'the sent previews are all finished, so the card leads with no goal; goals reads do not change it');
  assert.equal(frame.lanes[0], item, 'the inventory frame remains unchanged between detail reads');

  const { dom, root } = makeDom();
  const control = mountLanesCard(root, { getState: () => ({ inventory: frame }), reads });
  control.openLane(item.lane_id);
  assert.equal(memberRequests, 1);
  const group = cls => [...root.querySelectorAll(`[data-testid="next-lanes-lane-group-${cls}"] [data-lanes-action="open-goal"]`)].map(row => row.dataset.goalId);
  assert.deepEqual(group('moving'), ['synthetic-unsent-a'], 'the lane read moved the working seat');
  assert.deepEqual(group('working'), ['synthetic-unsent-b']);
  const fold = () => root.querySelector('[data-testid="next-lanes-fold-finished-goals"]');
  assert.equal(fold().querySelector('.next-lanes-fold-text').textContent, 'Finished');
  assert.equal(fold().querySelector('.next-lanes-fold-count').textContent, '63');
  assert.equal(fold().getAttribute('aria-expanded'), 'false');
  fold().click();
  assert.equal(root.querySelectorAll('[data-testid="next-lanes-fold-finished-goals-rows"] .next-lanes-fold-row').length, 63);
  fold().click();
  assert.equal(root.querySelector('[data-testid="next-lanes-fold-finished-goals-rows"]'), null);
  assert.equal(frame.lanes[0], item, 'the new marks came from the lane read, without an inventory update');
  control.destroy();
  dom.window.close();
});

test('capped no-road lanes keep daemon order, omit positions, and reveal goal rows only with held detail', () => {
  const sentGoals = [goal('goal-first', 'First from daemon', 90), goal('goal-second', 'Second from daemon', 1)];
  const item = lane({ goals: sentGoals, goals_total: 65, goal_road: null, goal_classes: undefined, goal_counts: undefined });
  const reads = readController({ getRead: () => ({ status: 'idle', reply: null }) });
  const before = buildLanesViewModel({ inventory: inventory([item]), reads, feed: true }).cards.get(item.lane_id);
  assert.deepEqual(before.lead.map(line => line.title), ['First from daemon', 'Second from daemon'], 'the sent previews in daemon order');

  const normalizedCounts = lane({ goal_counts: { moving: 1, blocked: 0, queued: 0, done: 0 }, goal_classes: 'q-' });
  assert.equal(buildLanesViewModel({ inventory: inventory([normalizedCounts]) }).cards.get(normalizedCounts.lane_id).cls, 'moving');

  const fullGoals = [...sentGoals, ...Array.from({ length: 63 }, (_, index) => goal(`goal-extra-${index}`, `Extra ${index}`, 100 - index))];
  reads.getRead = (_laneId, kind) => kind === 'members'
    ? { status: 'held', reply: heldReply(item.lane_id, fullGoals, []) }
    : { status: 'idle', reply: null };
  const detail = buildLanesViewModel({ inventory: inventory([item]), reads, route: { level: 'lane', laneId: item.lane_id } });
  assert.deepEqual(detail.stops.map(stop => stop.goal.title), fullGoals.map(row => row.title));
  assert.ok(detail.stops.every(stop => stop.number === null));
});

test('goal page: items group as the phone does, Not started holds next and later, Done shows three, and a deprecated item has no row', () => {
  const nextRows = Array.from({ length: 7 }, (_, index) => member(`next-${index}`, 'goal-a', { status: 'ready_for_dev' }));
  const doneRows = Array.from({ length: 10 }, (_, index) => member(`done-${index}`, 'goal-a', { status: 'completed' }));
  const members = [...nextRows, member('later-0', 'goal-a', { status: 'backlog' }), ...doneRows, member('deprecated', 'goal-a', { status: 'deprecated' })];
  const item = lane({ members: members.slice(0, 8), members_total: members.length });
  const reads = readController({ getRead: () => ({ status: 'held', reply: heldReply(item.lane_id, item.goals, members) }) });
  const route = { level: 'goal', laneId: item.lane_id, goalId: 'goal-a' };
  const model = buildLanesViewModel({ inventory: inventory([item]), reads, route });
  assert.deepEqual(model.itemGroups.map(group => [group.id, group.name, group.rows.length, group.cap]), [['next', 'Not started', 8, 6], ['done', 'Done', 10, 3]]);
  assert.deepEqual(model.itemGroups[0].rows.map(row => row.kind), [...Array(7).fill('next'), 'later']);
  assert.equal(model.itemGroups.some(group => group.rows.some(row => row.specId === 'deprecated')), false);
});

test('show more reveals all items in place without adding a collapse control', () => {
  const later = Array.from({ length: 8 }, (_, index) => member(`later-expand-${index}`, 'goal-a', { status: 'backlog' }));
  const done = Array.from({ length: 10 }, (_, index) => member(`done-expand-${index}`, 'goal-a', { status: 'completed' }));
  const item = lane({ members: later.slice(0, 8), members_total: later.length + done.length });
  const reads = readController({ getRead: () => ({ status: 'held', reply: heldReply(item.lane_id, item.goals, [...later, ...done]) }) });
  const { dom, root } = makeDom();
  const control = mountLanesCard(root, { getState: () => ({ inventory: inventory([item]) }), reads });
  control.openGoal(item.lane_id, 'goal-a', 'Synthetic goal');

  const group = id => root.querySelector(`[data-testid="next-lanes-goal-group-${id}"]`);
  const rows = id => group(id).querySelectorAll('.next-lanes-itemrow').length;
  const more = id => root.querySelector(`[data-testid="next-lanes-goal-${id}-more"]`);
  assert.equal(group('next').querySelector('.next-lanes-label').textContent, 'Not started · 8');
  assert.equal(rows('next'), 6);
  assert.equal(more('next').textContent, 'Show 2 more');
  more('next').click();
  assert.equal(rows('next'), 8);
  assert.equal(more('next'), null);

  assert.equal(group('done').querySelector('.next-lanes-label').textContent, 'Done · 10');
  assert.equal(rows('done'), 3, 'Done is an open list of three, as on the phone');
  more('done').click();
  assert.equal(rows('done'), 10);
  assert.equal(more('done'), null);
  assert.equal(rows('next'), 8, 'the other list stays open');
  control.destroy();
  dom.window.close();
});

test('item marks follow readableItemKind, sit in the phone\'s groups, are unlabelled as on the phone, and only Needs you carries the question shape', () => {
  const workingQuestion = member('mark-working-question', 'goal-a', {
    status: 'blocked', seats: [{ stream_id: 'synthetic-seat', parent_stream_id: null, activity: 'working' }],
  });
  const needs = member('mark-needs', 'goal-a', { status: 'blocked', open_questions: { count: 1, first_question_id: 'mark-question' } });
  const rows = [
    workingQuestion,
    needs,
    member('mark-in-progress', 'goal-a', { status: 'in_progress', lead_seat: { stream_id: 'fixture:lead' } }),
    member('mark-blocked', 'goal-a', { status: 'blocked' }),
    member('mark-next', 'goal-a', { status: 'analysis' }),
    member('mark-later', 'goal-a', { status: 'backlog' }),
    member('mark-done', 'goal-a', { status: 'completed' }),
  ];
  // A working seat only counts while its goal is worked on (C4), so this goal is the working one.
  const item = lane({ goals: [goal('goal-a', 'Synthetic goal', 1, { working: true, moving: 0 })], goal_road: 'w', goal_classes: 'w', members: rows, members_total: rows.length });
  const reply = heldReply(item.lane_id, item.goals, rows, { projection: { goal_classes: 'w', goal_road: 'w' } });
  const reads = readController({ getRead: () => ({ status: 'held', reply }) });
  const questions = { getSnapshot: () => questionSnapshot(item.lane_id, [
    placedQuestion(item.lane_id, 'goal-a', workingQuestion.spec_id, 'working-row-question'),
  ]) };
  const { dom, root } = makeDom();
  const control = mountLanesCard(root, { getState: () => ({ inventory: inventory([item]) }), reads, questions });
  control.openGoal(item.lane_id, 'goal-a', 'Synthetic goal');

  const expected = [
    ['mark-working-question', 'working', 'working'],
    ['mark-needs', 'needs', 'needs'],
    ['mark-in-progress', 'in_progress', 'in_progress'],
    ['mark-blocked', 'blocked', 'blocked'],
    ['mark-next', 'next', 'next'],
    ['mark-later', 'later', 'next'],
    ['mark-done', 'done', 'done'],
  ];
  for (const [specId, kind, groupId] of expected) {
    const row = root.querySelector(`[data-testid="next-lanes-spec-row-${specId}"]`);
    assert.ok(row, `${specId} has a visible row`);
    assert.ok(row.closest(`[data-testid="next-lanes-goal-group-${groupId}"]`), `${specId} sits in ${groupId}`);
    const mark = row.querySelector(`[data-testid="next-lanes-item-mark-${specId}-${kind}"]`);
    assert.ok(mark, `${specId} mark is ${kind}`);
    assert.equal(mark.getAttribute('aria-hidden'), 'true');
    assert.equal(row.querySelector('.next-lanes-qm'), null, `${specId} adds no question mark`);
  }
  assert.deepEqual([...root.querySelectorAll('[data-testid^="next-lanes-goal-group-"]')].map(node => node.dataset.testid.replace('next-lanes-goal-group-', '')),
    ['needs', 'working', 'blocked', 'in_progress', 'next', 'done']);
  assert.equal(root.querySelector('[data-testid="next-lanes-item-mark-mark-needs-needs"]').textContent, '?');
  assert.ok(root.querySelector('[data-testid="next-lanes-item-mark-mark-done-done"] svg'), 'done is a check');
  control.destroy();
  dom.window.close();
});

test('lane page: each open goal row carries its class mark; groups run Working now, In progress, Blocked, Up next; a finished goal folds into Finished', () => {
  const road = 'qwmqbd';
  const goals = [...road].map((letter, index) => roadGoal('lane-stop-marks', index, letter));
  const item = lane({ lane_id: 'lane-stop-marks', goals, goals_total: goals.length, goal_road: road,
    goal_classes: road, goal_counts: goalCountSummary(road) });
  const reads = readController({ getRead: () => ({ status: 'held', reply: heldReply(item.lane_id, goals, [], { projection: { goal_classes: road, goal_road: road } }) }) });
  const { dom, root } = makeDom();
  const control = mountLanesCard(root, { getState: () => ({ inventory: inventory([item]) }), reads });
  control.openLane(item.lane_id);

  const groups = [...root.querySelectorAll('[data-testid^="next-lanes-lane-group-"]')];
  assert.deepEqual(groups.map(node => node.querySelector('.next-lanes-label').textContent), ['Working now · 1', 'In progress · 1', 'Blocked · 1', 'Up next · 2']);
  const marks = [...root.querySelectorAll('.next-lanes-goalrow')].map(row => [row.dataset.goalId, row.querySelector('.next-lanes-im').dataset.kind]);
  assert.deepEqual(marks, [
    ['lane-stop-marks-goal-1', 'working'], ['lane-stop-marks-goal-2', 'in_progress'], ['lane-stop-marks-goal-4', 'blocked'],
    ['lane-stop-marks-goal-0', 'next'], ['lane-stop-marks-goal-3', 'next'],
  ]);
  const fold = root.querySelector('[data-testid="next-lanes-fold-finished-goals"]');
  assert.equal(fold.querySelector('.next-lanes-fold-count').textContent, '1');
  assert.equal(fold.getAttribute('aria-expanded'), 'false');
  fold.click();
  const done = root.querySelector('[data-testid="next-lanes-fold-finished-goals-row-lane-stop-marks-goal-5"]');
  assert.equal(done.querySelector('.next-lanes-im').dataset.kind, 'done');
  assert.equal(done.querySelector('.next-lanes-fold-when').textContent, 'done');
  control.destroy();
  dom.window.close();
});

test('U3 root: a busy lane is a card, quiet and paused lanes fold into Quiet lanes, parked lanes into Parked lanes, and nothing notes truncation', () => {
  const now = Date.parse('2026-11-21T12:00:00Z');
  const blocked = lane({ lane_id: 'lane-blocked-unread', title: 'Synthetic blocked lane', state: 'active',
    goals: [goal('blocked-unread-goal', 'Synthetic blocked goal', 1, { pos: 0, moving: 0, blocked: 1, total: 2, working: false }),
      goal('moving-unread-goal', 'Synthetic moving goal', 2, { pos: 1 })],
    goals_total: 2, goal_road: 'bm', goal_classes: 'bm-', goal_counts: [1, 1, 0, 0] });
  const quiet = lane({ lane_id: 'lane-quiet', title: 'Synthetic quiet lane', goals: [], goals_total: 0,
    goal_road: '', goal_classes: '', goal_counts: [0, 0, 0, 0], progress_at: '2026-11-21T09:00:00Z' });
  const parked = lane({ lane_id: 'lane-parked', title: 'Synthetic parked lane', state: 'paused', parked: { at: '2026-11-18T10:00:00Z', reason: null },
    goals: [], goals_total: 0, goal_road: '', goal_classes: '', goal_counts: [0, 0, 0, 0] });
  const paused = lane({ lane_id: 'lane-paused', title: 'Synthetic paused lane', state: 'paused',
    state_at: '2026-11-20T12:00:00Z', progress_at: '2026-11-21T11:00:00Z',
    goals: [], goals_total: 0, goal_road: '', goal_classes: '', goal_counts: [0, 0, 0, 0] });
  const frame = { lanes: [blocked, quiet, parked, paused], truncated: true, counts: { open: 6 } };
  const reads = readController({ getRead: () => ({ status: 'idle', reply: null }) });
  const model = buildLanesViewModel({ inventory: frame, reads, now, feed: true });
  const blockedCard = model.cards.get(blocked.lane_id);
  assert.deepEqual(blockedCard.lead.map(line => [line.title, line.goalClass, line.blocked]), [['Synthetic blocked goal', 'blocked', true], ['Synthetic moving goal', 'moving', false]]);
  assert.equal(model.cards.get(paused.lane_id).age, '1d', 'a paused lane\'s age uses state_at');
  assert.deepEqual(model.quiet.map(row => row.laneId).sort(), [paused.lane_id, quiet.lane_id].sort());
  assert.deepEqual(model.parked.map(row => [row.laneId, row.when]), [[parked.lane_id, 'Nov 18']], 'a parked row shows its parked day');
  assert.equal('truncatedMore' in model, false, 'the phone notes no truncation');

  const { dom, root } = makeDom();
  const control = mountLanesCard(root, { getState: () => ({ inventory: frame }), reads, now: () => now });
  assert.ok(root.querySelector(`[data-testid="next-lanes-card-${blocked.lane_id}"]`));
  for (const id of [quiet.lane_id, paused.lane_id, parked.lane_id]) assert.equal(root.querySelector(`[data-testid="next-lanes-card-${id}"]`), null, `${id} has no card`);
  const quietFold = root.querySelector('[data-testid="next-lanes-fold-quiet"]');
  const parkedFold = root.querySelector('[data-testid="next-lanes-fold-parked"]');
  assert.deepEqual([quietFold.querySelector('.next-lanes-fold-text').textContent, quietFold.querySelector('.next-lanes-fold-count').textContent], ['Quiet lanes', '2']);
  assert.deepEqual([parkedFold.querySelector('.next-lanes-fold-text').textContent, parkedFold.querySelector('.next-lanes-fold-count').textContent], ['Parked lanes', '1']);
  assert.equal(quietFold.getAttribute('aria-expanded'), 'false');
  assert.equal(root.querySelector('[data-testid="next-lanes-fold-quiet-rows"]'), null, 'folds start closed');
  assert.equal(root.querySelector('.next-lanes-truncated'), null);
  quietFold.click();
  assert.equal(root.querySelector('[data-testid="next-lanes-fold-quiet"]').getAttribute('aria-expanded'), 'true');
  const quietRow = root.querySelector(`[data-testid="next-lanes-fold-row-${quiet.lane_id}"]`);
  assert.equal(quietRow.querySelector('.next-lanes-fold-title').textContent, 'Synthetic quiet lane');
  assert.equal(quietRow.querySelector('.next-lanes-fold-when').textContent, '3h');
  root.querySelector('[data-testid="next-lanes-fold-parked"]').click();
  assert.equal(root.querySelector(`[data-testid="next-lanes-fold-row-${parked.lane_id}"] .next-lanes-fold-when`).textContent, 'Nov 18');
  root.querySelector(`[data-testid="next-lanes-fold-row-${quiet.lane_id}"]`).click();
  assert.equal(control.getRoute().laneId, quiet.lane_id, 'a fold row opens its lane');
  control.destroy();
  dom.window.close();
});

test('U3 loose completed work stays in Finished earlier and specs omit absent criteria and recent entries', () => {
  const completed = member('synthetic-finished-earlier', null, { status: 'completed', criteria: [], recent: [] });
  const item = lane({ members: [completed], members_total: 1 });
  const reply = heldReply(item.lane_id, item.goals, [completed]);
  const reads = readController({ getRead: (_laneId, kind) => kind === 'members'
    ? { status: 'held', reply }
    : { status: 'idle', reply: null } });
  const laneModel = buildLanesViewModel({ inventory: inventory([item]), reads, route: { level: 'lane', laneId: item.lane_id } });
  assert.equal(laneModel.finishedEarlierRows.length, 1);
  assert.equal(laneModel.stops.some(stop => stop.isDefault), false);
  const specModel = buildLanesViewModel({ inventory: inventory([item]), reads,
    route: { level: 'spec', laneId: item.lane_id, goalId: null, specId: completed.spec_id } });
  assert.deepEqual(specModel.criteriaLeft, []);
  assert.deepEqual(specModel.criteriaPassed, []);
  assert.deepEqual(specModel.recent, []);

  const { dom, root } = makeDom();
  const control = mountLanesCard(root, { getState: () => ({ inventory: inventory([item]) }), reads });
  control.openLane(item.lane_id);
  const fold = root.querySelector('[data-testid="next-lanes-finished-earlier"]');
  assert.equal(fold.querySelector('.next-lanes-fold-text').textContent, 'Finished earlier');
  assert.equal(fold.querySelector('.next-lanes-fold-count').textContent, '1');
  fold.click();
  root.querySelector('[data-testid="next-lanes-spec-row-synthetic-finished-earlier"]').click();
  assert.equal(control.getRoute().level, 'spec');
  assert.equal(root.querySelector('[data-testid="next-lanes-section-checks-left"]'), null);
  assert.equal(root.querySelector('[data-testid="next-lanes-section-recent"]'), null);
  control.destroy();
  dom.window.close();
});

test('back follows lane to all, goal to lane, and spec to goal with the goal title', () => {
  const { dom, root } = makeDom();
  const item = lane({ members: [member('spec-a', 'goal-a')], members_total: 1 });
  const reads = readController({ getRead: (_laneId, kind) => kind === 'members'
    ? { status: 'held', reply: heldReply(item.lane_id, item.goals, item.members) }
    : { status: 'idle', reply: null } });
  const control = mountLanesCard(root, { getState: () => ({ inventory: inventory([item]) }), reads });
  const backButton = () => root.querySelector('[data-lanes-action="back"]');

  control.openLane(item.lane_id);
  assert.equal(control.getRoute().level, 'lane');
  assert.equal(backButton().textContent, '‹  All lanes');
  assert.equal(backButton().getAttribute('aria-label'), 'Back to All lanes');
  assert.equal(root.querySelector('[data-lanes-action="close"]').getAttribute('aria-label'), 'Close lanes', 'the close button is spoken as on the phone');
  control.back();
  assert.equal(control.getRoute().level, 'all');

  control.openGoal(item.lane_id, 'goal-a', 'Synthetic goal');
  root.querySelector('[data-testid="next-lanes-spec-row-spec-a"]').click();
  assert.equal(control.getRoute().level, 'spec');
  assert.equal(backButton().textContent, '‹  Synthetic goal');
  control.back();
  assert.equal(control.getRoute().level, 'goal');

  control.openSpec(item.lane_id, 'goal-a', 'spec-a', 'Synthetic spec');
  assert.equal(backButton().textContent, '‹  Synthetic goal');
  control.back();
  assert.equal(control.getRoute().level, 'goal');
  control.back();
  assert.equal(control.getRoute().level, 'lane');
  control.back();
  assert.equal(control.getRoute().level, 'all');
  control.destroy();
  dom.window.close();
});

// F16: the phone's ReadableLanes.tsx 496 to 499. A complete inventory without the stack's lane resets to home; complete
// detail without the open item goes back one screen. Nothing changes while the data is incomplete.
test('a lane that leaves a current inventory takes the card home; while the inventory is not current the screens stay', () => {
  const { dom, root } = makeDom();
  const item = lane({ members: [member('spec-a', 'goal-a')], members_total: 1 });
  const other = lane({ lane_id: 'lane-b', title: 'Other synthetic lane' });
  let state = { inventory: inventory([item, other]), current: true };
  const reads = readController({ getRead: (_laneId, kind) => kind === 'members'
    ? { status: 'held', reply: heldReply(item.lane_id, item.goals, item.members) }
    : { status: 'idle', reply: null } });
  const control = mountLanesCard(root, { getState: () => state, reads });
  control.openGoal(item.lane_id, 'goal-a', 'Synthetic goal');
  root.querySelector('[data-testid="next-lanes-spec-row-spec-a"]').click();
  assert.equal(control.getRoute().level, 'spec');
  state = { inventory: inventory([other]), current: false };
  control.render();
  assert.equal(control.getRoute().level, 'spec', 'an inventory that is not current changes no screen');
  state = { inventory: inventory([other]), current: true };
  control.render();
  assert.deepEqual(control.getRoute(), { level: 'all' }, 'a current inventory without the lane resets to home');
  assert.equal(root.querySelector('[data-lanes-action="back"]'), null, 'home is the only screen left');
  state = { inventory: inventory([item, other]), current: true };
  control.render();
  assert.deepEqual(control.getRoute(), { level: 'all' }, 'the lane coming back opens nothing');
  control.destroy();
  dom.window.close();
});

test('an item that leaves complete lane detail goes back one screen; while detail is incomplete the item stays', () => {
  const { dom, root } = makeDom();
  const item = lane({ members: [], members_total: 2 });
  let read = { status: 'held', reply: heldReply(item.lane_id, item.goals, [member('spec-a', 'goal-a'), member('spec-b', 'goal-a')]) };
  const reads = readController({ getRead: (_laneId, kind) => kind === 'members' ? read : { status: 'idle', reply: null } });
  const control = mountLanesCard(root, { getState: () => ({ inventory: inventory([item]) }), reads });
  control.openGoal(item.lane_id, 'goal-a', 'Synthetic goal');
  root.querySelector('[data-testid="next-lanes-spec-row-spec-a"]').click();
  assert.equal(control.getRoute().level, 'spec');
  read = { status: 'loading', reply: null };
  reads.publish();
  assert.equal(control.getRoute().level, 'spec', 'detail still loading changes no screen');
  read = { status: 'held', reply: heldReply(item.lane_id, item.goals, [member('spec-b', 'goal-a')]) };
  reads.publish();
  assert.equal(control.getRoute().level, 'goal', 'complete detail without the item goes back to its goal');
  assert.equal(root.querySelector('[data-testid="next-lanes-item-loading"]'), null, 'no item is left saying Loading lane');
  control.destroy();
  dom.window.close();
});

test('every redraw and destroy unmounts lane question and You said hosts before replacing DOM', () => {
  const { dom, root } = makeDom();
  const item = lane({ members: [member('spec-a', 'goal-a', { status: 'blocked', blocked_line: 'a stored choice' })], members_total: 1 });
  const reads = readController({ getRead: (_laneId, kind) => kind === 'members'
    ? { status: 'held', reply: heldReply(item.lane_id, item.goals, item.members) }
    : { status: 'idle', reply: null } });
  const hosts = [];
  const cleaned = [];
  const question = { id: 'question-a', placement: { kind: 'lane_goal', specId: 'spec-a' } };
  const questions = {
    getSnapshot: () => ({
      byLane: new Map([[item.lane_id, [question]]]),
      byGoal: new Map([[item.lane_id, new Map([['goal-a', [question]]])]]),
      bySpec: new Map([['spec-a', [question]]]),
      youSaidBySpec: new Map(),
    }),
    mountCards(host, args) {
      hosts.push({ host, args, kind: 'cards' });
      return () => { cleaned.push({ host, attached: root.contains(host) }); };
    },
    mountYouSaid(host, specId) {
      hosts.push({ host, specId, kind: 'said' });
      return () => { cleaned.push({ host, attached: root.contains(host) }); };
    },
  };
  const control = mountLanesCard(root, { getState: () => ({ inventory: inventory([item]) }), reads, questions });
  control.openSpec({ laneId: item.lane_id, goalId: 'goal-a', specId: 'spec-a', specTitle: 'Synthetic spec spec-a' });
  assert.deepEqual(hosts.slice(0, 2).map(row => row.kind), ['cards', 'said']);
  assert.equal(root.querySelector('[data-testid="next-lanes-spec-fact-blocked"] .next-lanes-factrow-label')?.textContent, 'Reason');

  const before = hosts.length;
  control.render();
  assert.equal(cleaned.length, before);
  assert.ok(cleaned.every(row => row.attached), 'redraw cleanup runs while the old hosts remain mounted');
  assert.equal(hosts.length, before * 2);

  control.destroy();
  assert.equal(cleaned.length, before * 2);
  assert.ok(cleaned.every(row => row.attached), 'destroy cleanup runs before clearing the lanes root');
  assert.equal(root.childElementCount, 0);
  dom.window.close();
});

test('fresh spec mount hydrates stored answers and keeps the blocked reason until reload data arrives', async () => {
  const { dom, root } = makeDom();
  const item = lane({ members: [member('spec-a', 'goal-a', { status: 'blocked', blocked_line: 'a stored choice', ac_checked: 2, ac_total: 4 })], members_total: 1 });
  const held = heldReply(item.lane_id, item.goals, item.members);
  const reads = readController({ getRead: (_laneId, kind) => kind === 'members'
    ? { status: 'held', reply: held }
    : { status: 'idle', reply: null } });
  const promptCalls = [];
  const questions = createQuestions({
    document: root.ownerDocument,
    inventory: inventory([item]),
    notifications: [notification()],
    laneReads: reads,
    cc: { promptList: async args => {
      promptCalls.push(args);
      return { ok: true, questions: [{ question_id: 'question-a', state: 'answered', answered_at: '2026-11-21T12:00:00Z',
        answer: { selections: ['yes'] }, envelope: { spec_id: 'spec-a', options: [{ label: 'Continue', value: 'yes' }] } }] };
    } },
  });
  let control;
  questions.subscribe(() => control?.render());
  control = mountLanesCard(root, { getState: () => ({ inventory: inventory([item]) }), reads, questions });
  control.openSpec({ laneId: item.lane_id, goalId: 'goal-a', specId: 'spec-a' });
  assert.deepEqual(promptCalls, []);
  const reason = () => root.querySelector('[data-testid="next-lanes-spec-fact-blocked"]');
  assert.equal(reason()?.querySelector('.next-lanes-factrow-label').textContent, 'Reason');
  assert.ok(reason().querySelector('.next-lanes-factrow-label').classList.contains('t-yellow'));

  for (let turn = 0; turn < 8; turn += 1) await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(promptCalls, [{ spec_id: 'spec-a', open: false }]);
  assert.equal(reason(), null, 'a stored answer replaces the reason');
  assert.equal(root.querySelector('.next-question-you-said-label')?.textContent, 'You said');
  assert.equal(root.querySelector('.next-question-you-said-answer')?.textContent, 'Continue');
  assert.equal(root.querySelector('[data-testid="next-lanes-spec-bar-label"]')?.textContent, '2/4 checks');
  assert.equal(root.querySelector('[data-testid="next-lanes-spec-bar"] .next-lanes-roadbar-bar i')?.style.width, '50%');
  assert.ok(root.querySelector('[data-testid="next-lanes-spec-bar-hatch"]'), 'a blocked item\'s checks bar is hatched');
  control.destroy();
  questions.dispose();
  dom.window.close();
});

// A lane update redraws the spec's question cards while the operator is typing: the same box keeps focus, caret and text.
function commentFocusFixture(notifications) {
  const { dom, root } = makeDom();
  const document = root.ownerDocument;
  const outside = document.createElement('input');
  document.body.appendChild(outside);
  const item = lane({ members: [member('spec-a'), member('spec-b')], members_total: 2 });
  const reads = readController({ getRead: (_laneId, kind) => kind === 'members'
    ? { status: 'held', reply: heldReply(item.lane_id, item.goals, item.members) }
    : { status: 'idle', reply: null } });
  const asked = id => {
    const base = notification();
    return { ...base, notification_id: `notice-${id}`, question: { ...base.question, question_id: id, spec_id: 'spec-a', allow_custom: true } };
  };
  const questions = createQuestions({ document, inventory: inventory([item]), notifications: notifications.map(asked), laneReads: reads });
  let control;
  questions.subscribe(() => control?.render());
  control = mountLanesCard(root, { getState: () => ({ inventory: inventory([item]) }), reads, questions });
  control.openSpec({ laneId: item.lane_id, goalId: 'goal-a', specId: 'spec-a', specTitle: 'Synthetic spec spec-a' });
  const own = () => root.querySelector('.next-question-own');
  const typeAndFocus = (value, caret) => {
    const field = own();
    field.value = value;
    field.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
    field.focus();
    field.setSelectionRange(caret, caret);
    return field;
  };
  const refresh = (change = {}) => {
    questions.update({ inventory: inventory([{ ...item, title: 'Renamed lane' }]), ...change });
    control.render();
  };
  return { dom, root, document, outside, questions, control, own, typeAndFocus, refresh, asked, finish() { control.destroy(); questions.dispose(); dom.window.close(); } };
}

test('a lane redraw keeps the comment box focused with its caret and typed text', () => {
  const f = commentFocusFixture(['question-a']);
  const original = f.typeAndFocus('Keep the first part', 5);
  assert.equal(f.document.activeElement, original);

  f.control.render();
  const afterRender = f.own();
  assert.notEqual(afterRender, original);
  assert.equal(f.document.activeElement, afterRender);
  assert.equal(afterRender.value, 'Keep the first part');
  assert.equal(afterRender.selectionStart, 5);
  assert.equal(afterRender.selectionEnd, 5);

  f.refresh();
  const afterUpdate = f.own();
  assert.notEqual(afterUpdate, afterRender);
  assert.equal(f.document.activeElement, afterUpdate);
  assert.equal(afterUpdate.value, 'Keep the first part');
  assert.equal(afterUpdate.selectionStart, 5);
  assert.equal(afterUpdate.selectionEnd, 5);
  f.finish();
});

test('a lane redraw gives focus to no card when the focused question is answered or removed', () => {
  const f = commentFocusFixture(['question-a', 'question-b']);
  f.typeAndFocus('half a comment', 4);
  f.refresh({ notifications: [f.asked('question-b')] });
  assert.equal(f.root.querySelector('.next-question-form').dataset.questionId, 'question-b');
  assert.notEqual(f.document.activeElement, f.own());
  assert.equal(f.root.contains(f.document.activeElement), false);
  f.refresh({ notifications: [] });
  assert.equal(f.own(), null);
  assert.equal(f.root.contains(f.document.activeElement), false);
  f.finish();
});

test('a lane redraw leaves focus outside the question cards where it is', () => {
  const f = commentFocusFixture(['question-a']);
  f.typeAndFocus('typed earlier', 3);
  f.outside.focus();
  f.refresh();
  assert.equal(f.document.activeElement, f.outside);
  assert.equal(f.own().value, 'typed earlier');
  f.finish();
});

test('the item page stage follows the stored stage and lead presence across age and lane lifecycle, and a deprecated item has no row', () => {
  const now = Date.parse('2026-11-10T12:00:00Z');
  const stages = [
    ['backlog', 'Backlog'], ['ready_for_dev', 'Ready for dev'], ['analysis', 'Analysis'],
    ['in_progress', 'Ready'], ['needs_qa', 'Needs QA'], ['blocked', 'Blocked'],
    ['completed', 'Done'], ['deprecated', 'Deprecated'],
  ];
  const lanes = [
    ['active', null], ['paused', null], ['blocked', null], ['paused', { reason: 'Later' }], ['done', null],
  ];
  for (const [state, parked] of lanes) {
    for (const days of [0, 2]) {
      for (const lead of [null, { stream_id: 'sample:lead' }]) {
        const members = stages.map(([status]) => member(`spec-${status}`, 'goal-a', {
          status, lead_seat: lead, transitions: [{ status, at: new Date(now - days * 86_400_000).toISOString() }],
        }));
        const item = lane({ state, parked, members });
        const reads = readController({ getRead: () => ({ status: 'held', reply: heldReply(item.lane_id, item.goals, members) }) });
        const input = { inventory: inventory([item]), reads, now };
        const goalRoute = { level: 'goal', laneId: item.lane_id, goalId: 'goal-a' };
        const rows = buildLanesViewModel({ ...input, route: goalRoute }).itemGroups.flatMap(group => group.rows);
        for (const [status, word] of stages) {
          const specId = `spec-${status}`;
          const context = `${state}${parked ? ' parked' : ''}, ${status}, lead=${!!lead}, age=${days}`;
          const detail = buildLanesViewModel({ ...input, route: { ...goalRoute, level: 'spec', specId } });
          assert.equal(detail.stage, lead ? 'In progress' : word, context);
          const row = rows.find(entry => entry.specId === specId);
          if (status === 'deprecated') assert.equal(row, undefined, context);
          else assert.ok(row, context);
        }
      }
    }
  }
});

test('lane detail names stored lifecycle including Done', () => {
  for (const [state, parked, label] of [['active', null, 'In progress'], ['paused', null, 'Paused'], ['blocked', null, 'Blocked'], ['paused', { reason: 'Later' }, 'Parked'], ['done', null, 'Done']]) {
    const item = lane({ state, parked, lead: null });
    const model = buildLanesViewModel({ inventory: inventory([item]), route: { level: 'lane', laneId: item.lane_id } });
    assert.match(model.stateLine, new RegExp(`^${label}`));
  }
});

test('goal page: In progress requires a lead; an unled item stays Not started and its page shows its stored stage', () => {
  const rows = [member('ready-item', 'goal-a', { status: 'in_progress', lead_seat: null }), member('led-item', 'goal-a', { status: 'analysis', lead_seat: { stream_id: 'host:lead' } }), member('review-item', 'goal-a', { status: 'needs_qa', lead_seat: null })];
  const item = lane({ members: rows, members_total: rows.length });
  const reads = readController({ getRead: () => ({ status: 'held', reply: heldReply(item.lane_id, item.goals, rows) }) });
  const { dom, root } = makeDom(); const control = mountLanesCard(root, { getState: () => ({ inventory: inventory([item]) }), reads });
  control.openGoal(item.lane_id, 'goal-a', 'Synthetic goal');
  const row = id => root.querySelector(`[data-testid="next-lanes-spec-row-${id}"]`);
  const inGroup = (id, group) => !!row(id).closest(`[data-testid="next-lanes-goal-group-${group}"]`);
  assert.ok(inGroup('led-item', 'in_progress'));
  assert.ok(inGroup('ready-item', 'next'));
  assert.ok(inGroup('review-item', 'next'));
  for (const [id, stage] of [['ready-item', 'Ready'], ['review-item', 'Needs QA'], ['led-item', 'In progress']]) {
    row(id).click();
    assert.equal(root.querySelector('[data-testid="next-lanes-item-stage"]').textContent, stage, id);
    control.back();
  }
  control.destroy(); dom.window.close();
});

// Synthetic project keys exercise the existing card in jsdom; a visible extra
// element is the failing control. The live web readback is a separate release proof.
test('an inventory carrying a project draws that lane inside its project group and every other lane as before', () => {
  const plain = structuredClone(liveLaneFixture.inventory);
  const withProjects = structuredClone(plain);
  const first = withProjects.lanes[0];
  first.project_id = 'wp-project';
  withProjects.projects = [{project_id: 'wp-project', title: 'Project', icon: 'pentacle', version: 1, lanes: [first.lane_id]}];
  const firstDom = makeDom(), secondDom = makeDom();
  const firstControl = mountLanesCard(firstDom.root, { getState: () => ({ inventory: plain }), reads: readController() });
  const secondControl = mountLanesCard(secondDom.root, { getState: () => ({ inventory: withProjects }), reads: readController() });
  const byTestId = (dom, prefix) => [...dom.root.querySelectorAll(`[data-testid^="${prefix}"]`)].map(node => node.dataset.testid).sort();
  assert.deepEqual(byTestId(firstDom, 'next-lanes-project-'), [], 'without projects there is no project group');
  assert.deepEqual(byTestId(firstDom, 'next-lanes-map-project-'), []);
  const group = secondDom.root.querySelector('[data-testid="next-lanes-project-wp-project"]');
  assert.ok(group, 'the project draws a group');
  assert.ok(group.querySelector(`[data-testid="next-lanes-card-${first.lane_id}"]`), 'the lane card sits inside its project group');
  assert.ok(secondDom.root.querySelector('[data-testid="next-lanes-map-project-wp-project"]'), 'the map draws the project');
  assert.deepEqual(byTestId(secondDom, 'next-lanes-card-'), byTestId(firstDom, 'next-lanes-card-'), 'the same lanes are drawn either way');
  firstControl.destroy(); secondControl.destroy();
});

test('expected waits: an all-waiting goal follows actionable goals and its item sits in Waiting beside raw Blocked', () => {
  const until = '2027-01-08T19:00:00Z';
  const waitGoal = 'g_' + 'b'.repeat(24), nextGoal = 'g_' + 'c'.repeat(24);
  const wait = { state: 'waiting', until, reason: 'Thirty-day comparison.', by: 'the operator', registered_at: '2026-12-16T19:00:00Z' };
  const waiting = { spec_id: 'spec_demo__observe', goal_id: waitGoal, title: 'Observe', status: 'blocked',
    blocked_line: 'Comparison runs to January.', next_line: 'Compare wake counts.', expected_wait: wait,
    shipped: { report_id: 'release-fixture' } };
  const queued = { spec_id: 'spec_demo__next', goal_id: nextGoal, title: 'Next', status: 'ready_for_dev' };
  const rawLane = {
    lane_id: 'wl-waits', title: 'Waits lane', state: 'active', activity: 'blocked', detail_revision: 'a'.repeat(64),
    goals: [
      { goal_id: waitGoal, title: 'Observe the pilot', rank: 1, state: 'in_progress', done: 0, total: 1, pos: 0, view_pos: 1,
        wait: { items: 1, next_check: until } },
      { goal_id: nextGoal, title: 'Next goal', rank: 2, state: 'not_started', done: 0, total: 1, pos: 1, view_pos: 0 },
    ],
    goals_total: 2, goal_road: 'bq', goal_classes: 'bq-', goal_counts: [0, 1, 1, 0],
    goal_view_road: 'qx', goal_view_classes: 'xq-', goal_view_counts: [0, 0, 1, 0, 1],
    waiting: { items: 1, next_check: until, activity: 'waiting' },
    members: [waiting, queued], members_total: 2,
  };
  const state = applyWorkLanesFrame(emptyWorkLanesInventory(), {
    type: 'work_lanes.inventory', lanes: [rawLane], counts: { open: 1, active: 1, paused: 0, blocked: 0 } });
  const reads = readController({ getRead: () => ({ status: 'held', reply: heldReply('wl-waits', rawLane.goals, [waiting, queued],
    { projection: { goal_classes: 'bq-', goal_view_classes: 'xq-', goal_road: 'bq', goal_view_road: 'qx' } }) }) });
  const { dom, root } = makeDom();
  const control = mountLanesCard(root, { getState: () => ({ inventory: state }), reads });
  control.openLane('wl-waits');
  const groups = [...root.querySelectorAll('[data-testid^="next-lanes-lane-group-"]')];
  assert.deepEqual(groups.map(node => [node.dataset.testid.replace('next-lanes-lane-group-', ''), [...node.querySelectorAll('.next-lanes-goalrow')].map(row => row.dataset.goalId)]),
    [['queued', [nextGoal]], ['waiting', [waitGoal]]]);
  const waitRow = root.querySelector(`[data-goal-id="${waitGoal}"]`);
  assert.equal(waitRow.querySelector('.next-lanes-im').dataset.kind, 'waiting');
  assert.match(waitRow.querySelector('.next-lanes-day').textContent, /^Jan \d+$/, 'a waiting goal names its next check');
  control.destroy();
  dom.window.close();

  const goalView = buildLanesViewModel({ inventory: state, reads, route: { level: 'goal', laneId: 'wl-waits', goalId: waitGoal } });
  const group = goalView.itemGroups.find(item => item.id === 'waiting');
  assert.equal(group.rows.length, 1);
  assert.equal(group.rows[0].kind, 'waiting');
  assert.equal(goalView.itemGroups.some(item => item.id === 'blocked'), false);
  const spec = buildLanesViewModel({ inventory: state, reads,
    route: { level: 'spec', laneId: 'wl-waits', goalId: waitGoal, specId: 'spec_demo__observe' } });
  const fact = key => spec.facts.find(item => item.key === key);
  assert.equal(fact('waiting').text, `Until ${until} · Thirty-day comparison.`, 'the phone\'s words, the wait as sent');
  assert.equal(fact('shipped').text, 'release-fixture');
  assert.equal(fact('blocked').text, 'Comparison runs to January.');
  assert.equal(fact('blocked').yellow, false, 'a valid wait is not a blocker');
  assert.equal(spec.stage, 'Waiting');
  const due = { ...waiting, expected_wait: { ...wait, state: 'due' } };
  const dueState = applyWorkLanesFrame(emptyWorkLanesInventory(), {
    type: 'work_lanes.inventory', lanes: [{ ...rawLane, members: [due, queued] }], counts: { open: 1, active: 1, paused: 0, blocked: 0 } });
  const dueReads = readController({ getRead: () => ({ status: 'held', reply: heldReply('wl-waits', rawLane.goals, [due, queued]) }) });
  const dueSpec = buildLanesViewModel({ inventory: dueState, reads: dueReads,
    route: { level: 'spec', laneId: 'wl-waits', goalId: waitGoal, specId: 'spec_demo__observe' } });
  assert.equal(dueSpec.stage, 'Blocked');
});

test('expected waits: goal bars and counts subtract valid waits once and keep real blockers', () => {
  const until = '2027-01-08T19:00:00Z';
  const goalId = 'g_' + 'd'.repeat(24);
  const wait = { state: 'waiting', until, reason: 'Thirty-day comparison.', by: 'the operator', registered_at: '2026-12-16T19:00:00Z' };
  // The goal as project_lane(all_members=True) sends it: raw blocked keeps the wait; waiting counts it once.
  const view = (members, goal, extra) => {
    const rawLane = {
      lane_id: 'wl-bars', title: 'Bars lane', state: 'active', activity: 'blocked', detail_revision: 'b'.repeat(64),
      goals: [{ goal_id: goalId, title: 'Observe', rank: 1, state: 'in_progress', done: 0, pos: 0, ...goal }],
      goals_total: 1, goal_road: 'b', goal_classes: 'b-', goal_counts: [0, 1, 0, 0], members, members_total: members.length, ...extra,
    };
    const inventory = applyWorkLanesFrame(emptyWorkLanesInventory(), {
      type: 'work_lanes.inventory', lanes: [rawLane], counts: { open: 1, active: 1, paused: 0, blocked: 0 } });
    const reads = readController({ getRead: () => ({ status: 'held', reply: heldReply('wl-bars', rawLane.goals, members) }) });
    const goalView = buildLanesViewModel({ inventory, reads, route: { level: 'goal', laneId: 'wl-bars', goalId } });
    const laneView = buildLanesViewModel({ inventory, reads, route: { level: 'lane', laneId: 'wl-bars' } });
    const stop = laneView.stops.find(item => item.goalId === goalId);
    const row = laneView.groups.flatMap(group => group.rows).find(item => item.goalId === goalId);
    return { bar: goalView.segments, blockedCount: stop.blockedCount, rowBar: row.segments };
  };
  const observe = { spec_id: 'spec_demo__observe', goal_id: goalId, status: 'blocked', next_line: 'Compare wake counts.', expected_wait: wait };
  const outage = { spec_id: 'spec_demo__outage', goal_id: goalId, status: 'blocked', blocked_line: 'Supplier outage.' };
  const viewFields = (classes, counts) => ({ goal_view_classes: classes, goal_view_road: classes[0], goal_view_counts: counts,
    waiting: { items: 1, next_check: until, activity: 'waiting' } });

  const one = view([observe], { total: 1, blocked: 1, waiting: 1, wait: { items: 1, next_check: until }, view_pos: 0 },
    viewFields('x-', [0, 0, 0, 0, 1]));
  assert.deepEqual([one.bar.blocked, one.bar.total, one.blockedCount], [0, 1, 0]);
  assert.deepEqual([one.rowBar.blocked, one.rowBar.total], [0, 1]);

  const mixed = view([observe, outage], { total: 2, blocked: 2, waiting: 1, wait: { items: 1, next_check: until }, view_pos: 0 },
    viewFields('b-', [0, 1, 0, 0, 0]));
  assert.deepEqual([mixed.bar.blocked, mixed.bar.total, mixed.blockedCount], [1, 2, 1]);
  assert.deepEqual([mixed.rowBar.blocked, mixed.rowBar.total], [1, 2]);

  for (const version of [2, 99]) {
    const stored = view([{ ...observe, status: 'waiting' }, outage],
      { total: 2, blocked: 1, waiting: 1, wait_projection_version: version, view_pos: 0 },
      viewFields('b-', [0, 1, 0, 0, 0]));
    assert.deepEqual([stored.bar.blocked, stored.bar.total, stored.blockedCount], [1, 2, 1]);
  }

  const due = view([{ ...observe, expected_wait: { ...wait, state: 'due' } }], { total: 1, blocked: 1 }, {});
  assert.deepEqual([due.bar.blocked, due.bar.total, due.blockedCount], [1, 1, 1]);
});

test('item page: the head is the item badge with its goal and age; the meta is hours worked and who is on it now; Latest, Unblocks and the trouble line show; only done criteria have passed; Recent reads as the phone (C1, C3, D47, D50, D51)', () => {
  const NOW = Date.parse('2026-12-15T06:00:00Z');
  const ago = minutes => new Date(NOW - minutes * 60000).toISOString();
  const spec = member('spec-a', 'goal-a', {
    status: 'in_progress', status_line: 'Writing the parser', progress_at: ago(30),
    latest_event: { kind: 'review_passed', at: ago(5) },
    unblocks: [{ title: 'Synthetic spec spec-b' }],
    worked: { active_h: 3.24, qa_rounds: 2 },
    seats: [{ stream_id: 'synthetic-seat', parent_stream_id: null, activity: 'working' }],
    ac_checked: 1, ac_total: 4,
    criteria: [
      { title: 'Parses', disposition: 'done' }, { title: 'Waived check', disposition: 'waived' },
      { title: 'Tracked check', disposition: 'tracked' }, { title: 'Open check', disposition: 'open' },
    ],
    recent: [
      { kind: 'checks', count: 2, at: ago(20) },
      { kind: 'done', spec_id: 'spec-b', at: ago(40) },
      { kind: 'blocked', text: 'a missing key', at: ago(90) },
    ],
  });
  const rows = [spec, member('spec-b', 'goal-a', { status: 'completed' })];
  const item = lane({ goals: [goal('goal-a', 'Synthetic goal', 1, { working: true, moving: 0 })], goal_road: 'w', goal_classes: 'w', members: rows, members_total: rows.length });
  const reply = heldReply(item.lane_id, item.goals, rows, { projection: { goal_classes: 'w', goal_road: 'w' } });
  const reads = readController({ getRead: () => ({ status: 'held', reply }) });
  const { dom, root } = makeDom();
  const control = mountLanesCard(root, { getState: () => ({ inventory: inventory([item]) }), reads, now: () => NOW });
  control.openSpec({ laneId: item.lane_id, goalId: 'goal-a', specId: 'spec-a' });
  const byId = id => root.querySelector(`[data-testid="${id}"]`);

  assert.ok(byId('next-lanes-hero-badge'), 'the item has a badge in its head');
  assert.equal(byId('next-lanes-header-title').textContent, 'Synthetic spec spec-a');
  assert.equal(byId('next-lanes-crumb').textContent, 'Synthetic goal · 30m ago');
  assert.equal(byId('next-lanes-item-meta').textContent, '3.2h worked · 1 on it now');
  assert.equal(byId('next-lanes-item-trouble').textContent, '2 review rounds');
  const fact = key => byId(`next-lanes-spec-fact-${key}`);
  assert.deepEqual([...root.querySelectorAll('[data-testid^="next-lanes-spec-fact-"]')].map(node => node.dataset.testid.replace('next-lanes-spec-fact-', '')),
    ['now', 'latest', 'unblocks']);
  assert.equal(fact('latest').querySelector('.next-lanes-factrow-label').textContent, 'Latest');
  assert.match(fact('latest').textContent, /Review passed · 5m ago$/);
  assert.match(fact('unblocks').textContent, /Synthetic spec spec-b$/);

  assert.deepEqual([...root.querySelectorAll('.next-lanes-check-left')].map(node => node.textContent), ['○  Open check']);
  assert.equal(byId('next-lanes-spec-passed-open').textContent, 'Show 1 passed', 'waived and tracked criteria have not passed');
  byId('next-lanes-spec-passed-open').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
  assert.deepEqual([...root.querySelectorAll('.next-lanes-check-passed')].map(node => node.textContent), ['✓  Parses']);
  assert.deepEqual([...root.querySelectorAll('.next-lanes-recent-line')].map(node => node.textContent),
    ['2 checks passed · 20m', '✓ Synthetic spec spec-b · 40m', 'Blocked · a missing key · 1h']);
  control.destroy();
  dom.window.close();
});

test('goal page: a working seat on an item counts only while its goal is worked on (C4)', () => {
  const seated = member('spec-seated', 'goal-a', { status: 'in_progress', lead_seat: { stream_id: 'fixture:lead', activity: 'working' },
    seats: [{ stream_id: 'synthetic-seat', parent_stream_id: null, activity: 'working' }] });
  const groupOf = goalExtra => {
    const item = lane({ goals: [goal('goal-a', 'Synthetic goal', 1, goalExtra)], members: [seated], members_total: 1 });
    const cls = goalExtra.working ? 'w' : 'm';
    const reply = heldReply(item.lane_id, item.goals, [seated], { projection: { goal_classes: cls, goal_road: cls } });
    const { dom, root } = makeDom();
    const control = mountLanesCard(root, { getState: () => ({ inventory: inventory([{ ...item, goal_road: cls, goal_classes: cls }]) }), reads: readController({ getRead: () => ({ status: 'held', reply }) }) });
    control.openGoal(item.lane_id, 'goal-a', 'Synthetic goal');
    const group = root.querySelector('[data-testid="next-lanes-spec-row-spec-seated"]')?.closest('[data-testid^="next-lanes-goal-group-"]')?.dataset.testid;
    control.destroy();
    dom.window.close();
    return group;
  };
  assert.equal(groupOf({ working: true, moving: 0 }), 'next-lanes-goal-group-working');
  assert.equal(groupOf({ working: false, moving: 1 }), 'next-lanes-goal-group-in_progress', 'a goal not worked on shows its led item in progress, not working');
});

test('lane page: it says Waiting for connection while the inventory is not current, and a failed read is its error and Retry, which reads again (D41)', () => {
  const item = lane();
  const page = (state, read) => {
    const retries = [];
    const reads = readController({ getRead: () => read, retry: (...args) => retries.push(args) });
    const { dom, root } = makeDom();
    const control = mountLanesCard(root, { getState: () => ({ inventory: inventory([item]), ...state }), reads });
    control.openLane(item.lane_id);
    return { root, retries, finish() { control.destroy(); dom.window.close(); }, byId: id => root.querySelector(`[data-testid="${id}"]`), dom };
  };
  const offline = page({ current: false }, { status: 'idle', reply: null });
  assert.equal(offline.byId('next-lanes-connection-wait')?.textContent, 'Waiting for connection');
  assert.equal(offline.root.querySelector('.next-lanes-goalrow'), null);
  offline.finish();

  const failed = page({}, { status: 'failed', error: { message: 'Request timed out' } });
  const retry = failed.byId('next-lanes-detail-retry');
  assert.equal(retry?.textContent, 'Request timed out · Retry');
  retry.dispatchEvent(new failed.dom.window.MouseEvent('click', { bubbles: true }));
  assert.deepEqual(failed.retries, [[item.lane_id, 'members', undefined]]);
  failed.finish();
});

test('goal page: the head is the goal badge with its lane, state word and age; the body leads with its summary, its meta and facts; a working item row has its checks bar; an empty goal says it has no items, and a parked one keeps its reason (D43, D44, D46)', () => {
  const NOW = Date.parse('2026-12-15T06:00:00Z');
  const ago = minutes => new Date(NOW - minutes * 60000).toISOString();
  const working = member('spec-w', 'goal-a', {
    status: 'in_progress', progress_at: ago(12), ac_checked: 1, ac_total: 3, estimate: { median: 4 },
    lead_seat: { stream_id: 'fixture:lead', activity: 'working' }, seats: [{ stream_id: 'synthetic-seat', parent_stream_id: null, activity: 'working' }],
    started_at: ago(600), worked: { active_h: 2.5 },
  });
  const goals = [
    goal('goal-a', 'Synthetic goal', 1, { working: true, moving: 0, done: 1, total: 3, progress_at: ago(10), summary_line: 'Making the parser', done_when: 'All parsers pass', left_h: 6 }),
    goal('goal-b', 'Empty goal', 2, { done: 0, total: 0, moving: 0, state: 'parked' }),
  ];
  const item = lane({ goals, goal_road: 'wq', goal_classes: 'wq', members: [working], members_total: 1 });
  const reply = heldReply(item.lane_id, goals, [working], { projection: { goal_classes: 'wq', goal_road: 'wq' } });
  const parkedReply = heldReply(item.lane_id, goals, [], { projection: { goal_classes: 'wq', goal_road: 'wq', selected_goal: { goal_id: 'goal-b', parked: { at: 'Dec 14', reason: 'waiting for keys' } } } });
  const reads = readController({ getRead: (_laneId, kind, goalId) => ({ status: 'held', reply: kind === 'goal' && goalId === 'goal-b' ? parkedReply : reply }) });
  const { dom, root } = makeDom();
  const control = mountLanesCard(root, { getState: () => ({ inventory: inventory([item]) }), reads, now: () => NOW });
  const byId = id => root.querySelector(`[data-testid="${id}"]`);
  control.openGoal(item.lane_id, 'goal-a', 'Synthetic goal');

  assert.ok(byId('next-lanes-hero-badge'), 'the goal has its badge in the head');
  assert.equal(byId('next-lanes-header-title').textContent, 'Synthetic goal');
  assert.equal(byId('next-lanes-crumb').textContent, 'Synthetic lane · Working now · 10m');
  assert.ok(byId('next-lanes-crumb').querySelector('.next-lanes-crumb-sub.t-green'), 'a working goal says so in green');
  assert.equal(byId('next-lanes-goal-lead').textContent, 'Making the parser');
  const { goalMeta, goalFacts } = require('../renderer/next/lanes_values');
  assert.equal(byId('next-lanes-goal-meta').textContent, goalMeta([working], 6));
  assert.ok(goalMeta([working], 6), 'the meta has words');
  assert.equal(byId('next-lanes-goal-facts').querySelectorAll('[data-testid^="next-lanes-goal-fact-"]').length, goalFacts([working], 'All parsers pass').length);
  assert.equal(byId('next-lanes-goal-no-items'), null);
  assert.equal(byId('next-lanes-spec-checks-spec-w-label').textContent, '1/3 checks · ~4h left');
  assert.ok(byId('next-lanes-spec-right-spec-w').classList.contains('working'), 'a working row\'s age is in the working colour');

  control.openGoal(item.lane_id, 'goal-b', 'Empty goal');
  assert.equal(byId('next-lanes-goal-no-items').textContent, 'No items yet. The first one is not written.');
  assert.equal(byId('next-lanes-goal-parked-reason').textContent, 'Parked Dec 14 · waiting for keys');
  control.destroy();
  dom.window.close();
});

test('home: ages move on every 15 seconds while home is on top and no key focus is inside the card (D18)', () => {
  const intervals = [];
  const realSetInterval = globalThis.setInterval, realClearInterval = globalThis.clearInterval;
  globalThis.setInterval = (fn, ms) => { intervals.push({ fn, ms }); return { unref() {} }; };
  globalThis.clearInterval = () => {};
  try {
    let clock = Date.parse('2026-12-15T06:00:00Z');
    const item = lane({ progress_at: '2026-12-15T05:58:00Z' });
    const { dom, root } = makeDom();
    const control = mountLanesCard(root, { getState: () => ({ inventory: inventory([item]) }), reads: readController({ getRead: () => ({ status: 'idle', reply: null }) }), now: () => clock });
    const age = () => root.querySelector('.next-lanes-age')?.textContent;
    assert.deepEqual(intervals.map(entry => entry.ms), [15000]);
    assert.match(age(), /^2m/);
    clock += 60000;
    intervals[0].fn();
    assert.match(age(), /^3m/, 'the age moved on without a new inventory');
    control.openLane(item.lane_id);
    const page = root.innerHTML;
    clock += 60000;
    intervals[0].fn();
    assert.equal(root.innerHTML, page, 'a lane page is not redrawn by the tick');
    control.destroy();
    dom.window.close();
  } finally {
    globalThis.setInterval = realSetInterval;
    globalThis.clearInterval = realClearInterval;
  }
});

test('F7: a goal outside the preview takes its fresh class from its place on the road, not from the cached detail (C4)', () => {
  // Eight goals in the preview; the ninth is only in the cached detail, which still says it is worked on.
  const preview = Array.from({ length: 8 }, (_, i) => goal(`goal-${i}`, `Synthetic goal ${i}`, i + 1, { pos: i, moving: 0 }));
  const ninth = goal('goal-8', 'Synthetic goal 8', 9, { pos: 8, working: true, moving: 1 });
  const seated = member('spec-seated', 'goal-8', { status: 'in_progress', lead_seat: { stream_id: 'fixture:lead', activity: 'working' },
    seats: [{ stream_id: 'synthetic-seat', parent_stream_id: null, activity: 'working' }] });
  const reply = heldReply('lane-a', [...preview, ninth], [seated], { projection: { goal_classes: 'qqqqqqqqw', goal_road: 'qqqqqqqqw' } });
  const page = road => {
    const item = lane({ goals: preview, goals_total: 9, goal_road: road, goal_classes: 'qqqqqqqq', members: [seated], members_total: 1 });
    const { dom, root } = makeDom();
    const control = mountLanesCard(root, { getState: () => ({ inventory: inventory([item]) }), reads: readController({ getRead: () => ({ status: 'held', reply }) }) });
    control.openGoal(item.lane_id, 'goal-8', 'Synthetic goal 8');
    const seen = {
      group: root.querySelector('[data-testid="next-lanes-spec-row-spec-seated"]')?.closest('[data-testid^="next-lanes-goal-group-"]')?.dataset.testid,
      head: root.querySelector('[data-testid="next-lanes-crumb"]')?.textContent || '',
    };
    control.destroy();
    dom.window.close();
    return seen;
  };
  const working = page('qqqqqqqqw');
  assert.equal(working.group, 'next-lanes-goal-group-working', 'while the road says working, its led item is worked on');
  assert.match(working.head, /Working now/);
  const moving = page('qqqqqqqqm');
  assert.equal(moving.group, 'next-lanes-goal-group-in_progress', 'the road now says in progress: its led item is in progress, whatever the cached detail says');
  assert.doesNotMatch(moving.head, /Working now/);
  assert.match(moving.head, /In progress/);
});

test('F13: a lane page whose refresh fails while its detail is held shows the retry line in place of the page, as the phone does', () => {
  const item = lane({ latest_update: { seq: 1, update_id: 'u-held', lane_id: 'lane-a', lane_title: 'Synthetic lane', goal_id: null, goal_title: null, spec_id: null, until: null, kind: 'item_done', text: 'Held line', ts: '2026-12-15T05:50:00Z', seen_mark: null } });
  const reply = heldReply(item.lane_id, item.goals, [], {});
  const page = status => {
    const retries = [];
    const reads = readController({ getRead: (_laneId, kind) => kind === 'members' ? { status, reply, detailRevision: 'rev-a', error: status === 'failed' ? 'Synthetic refresh failure' : null } : { status: 'idle', reply: null },
      retry: (...args) => retries.push(args) });
    const { dom, root } = makeDom();
    const control = mountLanesCard(root, { getState: () => ({ inventory: inventory([item]) }), reads });
    control.openLane(item.lane_id);
    const seen = { page: !!root.querySelector('[data-testid="next-lanes-lane"]'), retry: root.querySelector('[data-testid="next-lanes-detail-retry"]')?.textContent || null };
    control.destroy();
    dom.window.close();
    return seen;
  };
  assert.deepEqual(page('held'), { page: true, retry: null }, 'held detail draws the page');
  const failed = page('failed');
  assert.equal(failed.page, false, 'a failed refresh does not keep the held page');
  assert.match(failed.retry || '', / · Retry$/, 'it shows its retry line');
});

test('F13: a screen head\'s crumb is in capitals and its title runs to two lines, as the phone\'s header', () => {
  const css = require('node:fs').readFileSync(require('node:path').join(__dirname, '..', 'renderer', 'next', 'style.css'), 'utf8');
  const rows = [member('spec-a', 'goal-a', { status: 'in_progress' })];
  const item = lane({ title: 'A synthetic lane with a title long enough to need a second line in the head', members: rows, members_total: 1 });
  const reads = readController({ getRead: () => ({ status: 'held', reply: heldReply(item.lane_id, item.goals, rows, {}) }) });
  const { dom, root, document } = makeDom();
  const style = document.createElement('style');
  style.textContent = css;
  document.head.appendChild(style);
  const control = mountLanesCard(root, { getState: () => ({ inventory: inventory([item]) }), reads });
  for (const open of [() => control.openGoal(item.lane_id, 'goal-a', 'Synthetic goal'), () => control.openSpec({ laneId: item.lane_id, goalId: 'goal-a', specId: 'spec-a' })]) {
    open();
    const look = node => dom.window.getComputedStyle(node);
    const crumb = root.querySelector('[data-testid="next-lanes-crumb"]'), title = root.querySelector('[data-testid="next-lanes-header-title"]');
    assert.equal(look(crumb).textTransform, 'uppercase', `${control.getRoute().level}: the crumb is in capitals`);
    assert.equal(look(title).getPropertyValue('-webkit-line-clamp'), '2', `${control.getRoute().level}: the title stops at two lines`);
    assert.notEqual(look(title).whiteSpace, 'nowrap', `${control.getRoute().level}: the title wraps`);
  }
  control.destroy();
  dom.window.close();
});
