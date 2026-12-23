'use strict';

// F9: keyboard focus through the lanes card's screens. After a push the new screen's back control has focus; after back
// the control that opened the screen has it again, or else that screen's first control; a fold or Show more redraw keeps
// focus on the pressed control (or, when it is gone, on what took its place); while two screens move, the outgoing one is
// inert and hidden from assistive technology. Checked with motion and with reduced motion.
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { mountLanesCard } = require('../renderer/next/lanes');

const goal = (goalId, title, rank) => ({ goal_id: goalId, title, rank, state: 'in_progress', done: 0, total: 8, moving: 8, blocked: 0, working: false });
const member = (specId, goalId = 'goal-a') => ({ spec_id: specId, goal_id: goalId, title: `Synthetic spec ${specId}`, status: 'ready_for_dev' });
const MEMBERS = Array.from({ length: 9 }, (_, i) => member(`spec-${i + 1}`));

function lane(laneId, title) {
  const goals = [goal('goal-a', 'Synthetic goal', 1)];
  return { lane_id: laneId, title, icon: 'flask', detail_revision: 'rev-a', state: 'active', activity: 'working', progress_at: '2026-12-15T05:50:00Z',
    goals, goals_total: 1, goal_road: 'm', goal_classes: 'm', goal_counts: [1, 0, 0, 0], members: [], members_total: MEMBERS.length,
    progress: { members: [], members_total: MEMBERS.length } };
}

function heldReply(laneId, goals) {
  return { type: 'work_lanes.show.ok', lane: { lane_id: laneId }, projection: { lane_id: laneId, goals, members: MEMBERS, members_total: MEMBERS.length },
    members: MEMBERS, members_total: MEMBERS.length, detail_revision: 'rev-a' };
}

/** A card in its own window. With `motion`, frames and the clock are the test's: `advance(ms)` runs the frames due. */
function rig({ motion = false } = {}) {
  const dom = new JSDOM('<!doctype html><body><button id="outside">Outside</button><div id="root"></div></body>');
  const { window } = dom;
  let clock = 0, frames = [];
  if (motion) {
    window.requestAnimationFrame = fn => { frames.push(fn); return frames.length; };
    window.performance.now = () => clock;
    window.matchMedia = query => ({ matches: false, media: query, addEventListener() {}, removeEventListener() {} });
  } else {
    window.requestAnimationFrame = fn => { frames.push(fn); return frames.length; };
    window.matchMedia = query => ({ matches: /reduce/.test(query), media: query, addEventListener() {}, removeEventListener() {} });
  }
  const advance = ms => { clock += ms; const due = frames; frames = []; for (const fn of due) fn(clock); };
  const root = window.document.getElementById('root');
  // A paused lane folds into Quiet lanes on home, which gives home a fold.
  const lanes = [lane('lane-a', 'Synthetic lane'), lane('lane-b', 'Other synthetic lane'), { ...lane('lane-c', 'Quiet synthetic lane'), state: 'paused', activity: 'idle' }];
  const reads = { getRead: (laneId, kind) => kind === 'members' ? { status: 'held', reply: heldReply(laneId, lanes[0].goals) } : { status: 'idle', reply: null }, subscribe: () => () => {} };
  const control = mountLanesCard(root, { getState: () => ({ inventory: { lanes, truncated: false, counts: { open: lanes.length } } }), reads });
  const doc = window.document;
  const $ = selector => root.querySelector(selector);
  /** A keyboard press: the control has focus, then Enter activates it as a click. */
  const press = node => { assert.ok(node, 'the control to press exists'); node.focus(); node.click(); };
  const active = () => doc.activeElement;
  const settleMotion = () => advance(1000);
  return { dom, doc, root, control, $, press, active, advance, settleMotion, done() { control.destroy(); window.close(); } };
}

const laneCard = id => `[data-lanes-action="open-lane"][data-lane-id="${id}"]`;
const backButton = '[data-lanes-action="back"]';

for (const motion of [false, true]) {
  const label = motion ? 'with motion' : 'with reduced motion';

  test(`F9 ${label}: a push puts focus on the new screen's back control, and back returns it to the control that opened the screen`, () => {
    const item = rig({ motion });
    item.press(item.$(laneCard('lane-b')));
    assert.equal(item.control.getRoute().level, 'lane');
    assert.equal(item.active(), item.$(backButton), 'the lane page\'s back control has focus');
    if (motion) {
      const under = item.root.querySelector('[data-screen="under"]');
      assert.ok(under, 'the two screens are in motion');
      assert.equal(under.hasAttribute('inert'), true, 'the outgoing screen is inert');
      assert.equal(under.getAttribute('aria-hidden'), 'true', 'the outgoing screen is hidden from assistive technology');
      assert.equal(under.contains(item.active()), false);
      item.settleMotion();
    }
    item.press(item.$('[data-lanes-action="open-goal"]'));
    assert.equal(item.control.getRoute().level, 'goal');
    assert.equal(item.active(), item.$(backButton), 'the goal page\'s back control has focus');
    if (motion) item.settleMotion();
    item.press(item.$(backButton));
    if (motion) {
      const over = item.root.querySelector('[data-screen="over"]');
      assert.ok(over, 'the goal page is leaving');
      assert.equal(over.hasAttribute('inert'), true, 'the outgoing goal page is inert');
      assert.equal(over.getAttribute('aria-hidden'), 'true');
      item.settleMotion();
    }
    assert.equal(item.control.getRoute().level, 'lane');
    assert.equal(item.active(), item.$('[data-lanes-action="open-goal"]'), 'the goal row that opened the goal page has focus again');
    item.press(item.$(backButton));
    if (motion) item.settleMotion();
    assert.equal(item.active(), item.$(laneCard('lane-b')), 'the lane card that opened the lane has focus again');
    assert.equal(item.root.querySelector('[inert], [aria-hidden="true"][data-screen]'), null, 'nothing is left inert once the screens settle');
    item.done();
  });

  test(`F9 ${label}: back to a screen opened from outside the card focuses that screen's first control; opening from outside moves no focus`, () => {
    const item = rig({ motion });
    const outside = item.doc.getElementById('outside');
    outside.focus();
    item.control.openGoal('lane-a', 'goal-a', 'Synthetic goal');
    if (motion) item.settleMotion();
    assert.equal(item.active(), outside, 'a lane link outside the card keeps its focus');
    item.press(item.$(backButton));
    if (motion) item.settleMotion();
    assert.equal(item.control.getRoute().level, 'lane');
    assert.equal(item.active(), item.root.querySelector('button'), 'with no opener on screen, the lane page\'s first control has focus');
    item.done();
  });

  test(`F9 ${label}: a fold keeps focus on its toggle, and Show more puts it on the first row it revealed`, () => {
    const item = rig({ motion });
    item.control.openGoal('lane-a', 'goal-a', 'Synthetic goal');
    if (motion) item.settleMotion();
    const more = item.$('[data-lanes-action="toggle-fold"][data-fold-key$="-more"]');
    assert.ok(more, 'the goal page offers Show more');
    const shown = [...item.root.querySelectorAll('[data-lanes-action="open-spec"]')].map(node => node.dataset.specId);
    item.press(more);
    const rows = [...item.root.querySelectorAll('[data-lanes-action="open-spec"]')];
    assert.ok(rows.length > shown.length, 'more rows are shown');
    const revealed = rows.find(node => !shown.includes(node.dataset.specId));
    assert.equal(item.active(), revealed, 'the first revealed row has focus');
    item.control.back();
    item.control.back();
    if (motion) item.settleMotion();
    assert.equal(item.control.getRoute().level, 'all');
    const fold = item.$('[data-lanes-action="toggle-fold"]');
    assert.ok(fold, 'home folds its quiet lane');
    const key = fold.dataset.foldKey;
    for (const turn of ['open', 'shut']) {
      item.press(item.$(`[data-lanes-action="toggle-fold"][data-fold-key="${key}"]`));
      assert.equal(item.active(), item.$(`[data-lanes-action="toggle-fold"][data-fold-key="${key}"]`), `the fold toggle drawn again has focus (${turn})`);
    }
    item.done();
  });
}

test('F9: a lane opened from the map focuses its back control, and back returns focus to that map place', () => {
  const item = rig();
  const place = item.$('[data-testid="next-lanes-map-lane-lane-b"]');
  assert.ok(place, 'the map draws the lane');
  item.press(place);
  assert.equal(item.control.getRoute().level, 'lane');
  assert.equal(item.active(), item.$(backButton));
  item.press(item.$(backButton));
  assert.equal(item.active(), item.$('[data-testid="next-lanes-map-lane-lane-b"]'), 'the map place has focus again');
  item.done();
});
