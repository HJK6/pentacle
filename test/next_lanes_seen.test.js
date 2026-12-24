'use strict';

// The phone's "lines that were shown" rules (LaneUpdates.test.tsx, ReadableLanes.tsx leaveTop) on the Web card: when the
// top screen stops being on top, its unseen shown lines are sent as seen, unless it is opening its own tile's list.
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { mountLanesCard } = require('../renderer/next/lanes');
const { normalizeWorkLanesInventory } = require('../pentacle-chat-core/src/services/workLanes.ts');

const NOW = Date.parse('2026-12-15T06:00:00Z');
const GOAL = `g_${'a'.repeat(24)}`;
const update = (id, extra = {}) => ({ seq: Number(id.replace(/\D/g, '')) || 1, update_id: id, lane_id: 'wl-seen', lane_title: 'Seen lane', goal_id: null, goal_title: null, spec_id: null,
  until: null, kind: 'item_done', text: `Line ${id}`, ts: '2026-12-15T05:50:00Z', seen_mark: null, ...extra });

function inventory({ laneLine = update('u-2'), homeLine = update('u-1') } = {}) {
  return normalizeWorkLanesInventory({
    type: 'work_lanes.inventory', counts: { open: 1 }, latest_update: homeLine, updates_new: 2,
    lanes: [{ lane_id: 'wl-seen', title: 'Seen lane', state: 'active', activity: 'working', progress_at: '2026-12-15T05:50:00Z', detail_revision: 'rev',
      goal_road: 'm', goal_classes: 'm-', goal_counts: [1, 0, 0, 0], goals_total: 1, members: [], members_total: 0, latest_update: laneLine, updates_new: 1,
      goals: [{ goal_id: GOAL, title: 'Seen goal', rank: 1, pos: 0, state: 'in_progress', done: 0, total: 2, moving: 1, blocked: 0, working: false }] }],
  });
}

/** A feed that answers every read with `rows` and records what it was asked to mark. */
function feed(rows = [update('u-9')]) {
  const marks = [], reads = [];
  return {
    marks, reads,
    read: async request => { reads.push(request); return { type: 'work_lanes.updates.ok', rows, next: null, new_total: rows.length, head: 9 }; },
    mark: async request => { marks.push(request); return { type: 'work_lanes.updates.seen.ok', mark: 3 }; },
  };
}

function rig({ held = true, inv = inventory(), live = feed(), visible = true } = {}) {
  const dom = new JSDOM('<!doctype html><body><div id="root"></div></body>');
  const root = dom.window.document.getElementById('root');
  const reply = { type: 'work_lanes.show.ok', lane: { lane_id: 'wl-seen' }, projection: { lane_id: 'wl-seen', goals: inv.lanes[0].goals, members: [], members_total: 0 }, members: [], members_total: 0, detail_revision: 'rev' };
  const reads = { subscribe: () => () => {}, getRead: () => (held ? { status: 'held', reply } : { status: 'loading', reply: null }), requestMembers() {}, requestGoal() {} };
  let current = live;
  const listeners = new Set();
  const updates = { getFeed: () => current, subscribe: fn => { listeners.add(fn); return () => listeners.delete(fn); } };
  // The seat and face as the shell has them: the card is seen only while its seat is open and Lanes is the face shown.
  const seat = { visible };
  let draws = 0;
  const control = mountLanesCard(root, { getState: () => { draws += 1; return { inventory: inv }; }, reads, updates, now: () => NOW, visible: () => seat.visible });
  const swap = next => { current = next; for (const fn of listeners) fn(); };
  const show = on => { seat.visible = on; if (typeof control.visibilityChanged === 'function') control.visibilityChanged(); };
  return { dom, root, control, live, swap, show, draws: () => draws, done() { control.destroy(); dom.window.close(); } };
}

/** A feed whose list reads wait until `answer` is called, so a test can act while page one is still out. */
function slowFeed(rows = [update('u-9')]) {
  const live = feed(rows), waiting = [];
  const read = live.read;
  live.read = request => request.goal_id ? read(request) : new Promise(resolve => { waiting.push(() => resolve(read(request))); });
  live.answer = () => { for (const go of waiting.splice(0)) go(); };
  return live;
}
const settle = async () => { for (let turn = 0; turn < 6; turn += 1) await new Promise(resolve => setImmediate(resolve)); };
const lineMarks = live => live.marks.filter(mark => mark.update_ids).map(mark => mark.update_ids);
const click = (root, selector) => root.querySelector(selector).click();

test('leaving home sends its tile line only, once', async () => {
  const item = rig();
  assert.ok(item.root.querySelector('[data-testid="updates-tile-all"]'), 'home draws the tile while the feed is on');
  click(item.root, '[data-lanes-action="open-lane"][data-lane-id="wl-seen"]');
  await settle();
  assert.deepEqual(lineMarks(item.live), [['u-1']]);
  item.done();
});

test('opening home\'s own list sends no line mark and one scope mark through the page head', async () => {
  const item = rig();
  click(item.root, '[data-testid="updates-tile-all"]');
  await settle();
  assert.deepEqual(lineMarks(item.live), []);
  assert.deepEqual(item.live.marks, [{ type: 'work_lanes.updates.seen', scope: 'all', through: 9 }]);
  assert.equal(item.root.querySelector('[data-testid="next-lanes-header-title"]').textContent, 'Updates');
  assert.match(item.root.querySelector('[data-testid="next-lanes-crumb"]').textContent, /^All lanes · 1 new$/);
  assert.ok(item.root.querySelector('[data-testid="updates-list-all"]'));
  item.done();
});

test('a lane sends its tile line when it is left by back, by close and by opening a goal', async () => {
  for (const leave of [
    root => click(root, '[data-lanes-action="back"]'),
    root => click(root, '[data-lanes-action="close"]'),
    root => click(root, `[data-lanes-action="open-goal"][data-goal-id="${GOAL}"]`),
  ]) {
    const item = rig();
    item.control.openLane('wl-seen');
    await settle();
    item.live.marks.length = 0;
    assert.ok(item.root.querySelector('[data-testid="updates-tile-wl-seen"]'));
    leave(item.root);
    await settle();
    assert.deepEqual(lineMarks(item.live), [['u-2']]);
    item.done();
  }
});

test('opening a lane\'s own list from the lane sends no line mark', async () => {
  const item = rig();
  item.control.openLane('wl-seen');
  item.live.marks.length = 0;
  click(item.root, '[data-testid="updates-tile-wl-seen"]');
  await settle();
  assert.deepEqual(lineMarks(item.live), []);
  assert.deepEqual(item.live.marks, [{ type: 'work_lanes.updates.seen', scope: 'wl-seen', through: 9 }]);
  item.done();
});

test('a lane still loading draws no tile and sends nothing when it is left', async () => {
  const item = rig({ held: false });
  item.control.openLane('wl-seen');
  click(item.root, '[data-lanes-action="back"]');
  await settle();
  assert.deepEqual(lineMarks(item.live).filter(ids => ids.includes('u-2')), []);
  item.done();
});

test('a goal sends its holds when it is left', async () => {
  const holds = [update('u-5', { kind: 'item_blocked', goal_id: GOAL, goal_title: 'Seen goal' })];
  const item = rig({ live: feed(holds) });
  item.control.openGoal('wl-seen', GOAL, 'Seen goal');
  await settle();
  assert.ok(item.root.querySelector('[data-testid="goal-updates"]'), 'the goal lists its holds');
  assert.deepEqual(item.live.reads.at(-1), { type: 'work_lanes.updates', lane_id: 'wl-seen', goal_id: GOAL, kinds: ['item_blocked', 'item_waiting', 'lane_blocked', 'major_decision'], limit: 5 });
  assert.deepEqual(lineMarks(item.live), [['u-1']], 'opening the goal left home, which sent its tile line');
  item.live.marks.length = 0;
  click(item.root, '[data-lanes-action="back"]');
  await settle();
  assert.deepEqual(lineMarks(item.live), [['u-5']]);
  item.done();
});

test('a goal opened from the updates list goes back to the list, and the list marks its scope once', async () => {
  const rows = [update('u-6', { goal_id: GOAL, goal_title: 'Seen goal' })];
  const item = rig({ live: feed(rows) });
  click(item.root, '[data-testid="updates-tile-all"]');
  await settle();
  click(item.root, `[data-testid="updates-list-all"] [data-lanes-action="open-goal"][data-goal-id="${GOAL}"]`);
  await settle();
  assert.equal(item.control.getRoute().level, 'goal');
  assert.equal(item.root.querySelector('[data-lanes-action="back"]').textContent, '‹  Updates');
  click(item.root, '[data-lanes-action="back"]');
  await settle();
  assert.equal(item.control.getRoute().level, 'updates');
  assert.equal(item.live.marks.filter(mark => mark.scope === 'all').length, 1, 'the list kept under the goal keeps its visit');
  assert.ok(item.root.querySelector('[data-testid="updates-list-all"] [data-lanes-action="open-goal"]'), 'its rows are drawn again at once');
  item.done();
});

test('a redraw marks nothing, destroying the card sends the top screen\'s lines once, and a new feed marks nothing', async () => {
  const item = rig();
  item.control.render();
  item.control.render();
  await settle();
  assert.deepEqual(item.live.marks, []);
  const next = feed();
  item.swap(next);
  await settle();
  assert.deepEqual(item.live.marks, []);
  assert.deepEqual(next.marks, []);
  item.control.destroy();
  item.control.destroy();
  await settle();
  assert.deepEqual(lineMarks(next), [['u-1']], 'the line goes to the feed of the connection now open');
  item.dom.window.close();
});

test('without the feed there is no tile, no list read and no mark', async () => {
  const item = rig({ live: null });
  assert.equal(item.root.querySelector('[data-testid="updates-tile-all"]'), null);
  item.control.openLane('wl-seen');
  assert.equal(item.root.querySelector('[data-testid="updates-tile-wl-seen"]'), null);
  item.control.back();
  item.done();
});

// F3: a line counts as shown only while the card is on screen with Lanes as its face.
// The shell's own seat and face wiring (rail hide, Questions swap, a transcript lane link) is checked in next_fluid_shell.
test('when the card is hidden the top screen\'s lines are sent once, and nothing is marked while it is hidden', async () => {
  const item = rig();
  item.show(false);
  await settle();
  assert.deepEqual(lineMarks(item.live), [['u-1']], 'hiding leaves home, which sent its tile line');
  item.show(false);
  item.control.render();
  item.control.openLane('wl-seen');
  await settle();
  assert.deepEqual(lineMarks(item.live), [['u-1']], 'a second hide, a redraw and an opening while hidden send nothing');
  item.show(true);
  await settle();
  assert.equal(item.control.getRoute().level, 'lane', 'the card shows the screen it was left on');
  assert.deepEqual(lineMarks(item.live), [['u-1']], 'showing the card marks nothing');
  click(item.root, '[data-lanes-action="back"]');
  await settle();
  assert.deepEqual(lineMarks(item.live), [['u-1'], ['u-2']], 'the lane shown after the return sends its line when left');
  item.done();
});

test('the age tick and a resize draw nothing while the card is hidden, and the tick runs again when it returns', t => {
  t.mock.timers.enable({ apis: ['setInterval'] });
  const item = rig();
  item.show(false);
  const hidden = item.draws();
  t.mock.timers.tick(15000 * 3);
  item.dom.window.dispatchEvent(new item.dom.window.Event('resize'));
  assert.equal(item.draws(), hidden, 'no draw while hidden');
  item.show(true);
  const back = item.draws();
  assert.ok(back > hidden, 'the card draws once it is on screen again');
  t.mock.timers.tick(15000);
  assert.ok(item.draws() > back, 'the ages move on again');
  item.done();
});

test('a transcript lane link that opens the hidden card marks no home line it never showed', async () => {
  const item = rig({ visible: false });
  item.control.openLane('wl-seen');
  item.show(true);
  await settle();
  assert.equal(item.control.getRoute().level, 'lane');
  assert.deepEqual(lineMarks(item.live), [], 'home was never on screen');
  item.show(false);
  await settle();
  assert.deepEqual(lineMarks(item.live), [['u-2']], 'the lane that was shown sends its line when the card hides');
  item.done();
});

test('a list whose first page is still out when the card closes marks nothing afterwards, even when drawn again', async () => {
  const live = slowFeed();
  const item = rig({ live });
  click(item.root, '[data-testid="updates-tile-all"]');
  await settle();
  click(item.root, '[data-lanes-action="close"]');
  live.answer();
  await settle();
  assert.deepEqual(live.marks, [], 'no scope mark and no line mark after the close');
  item.control.render();
  await settle();
  assert.deepEqual(live.marks, [], 'drawing the card again after the close marks nothing either');
  item.done();
});

test('a list whose first page is still out when the rail hides the card marks its scope once, when it is on screen again', async () => {
  const live = slowFeed();
  const item = rig({ live });
  click(item.root, '[data-testid="updates-tile-all"]');
  await settle();
  item.show(false);
  live.answer();
  await settle();
  assert.deepEqual(live.marks, [], 'nothing is marked while the card is hidden');
  item.control.render();
  await settle();
  assert.deepEqual(live.marks, [], 'a redraw while hidden marks nothing');
  item.show(true);
  await settle();
  assert.ok(item.root.querySelector('[data-testid="update-new-u-9"]'), 'the list is on screen with its rows');
  assert.deepEqual(live.marks, [{ type: 'work_lanes.updates.seen', scope: 'all', through: 9 }], 'the list on screen again marks its scope once');
  item.show(false);
  item.show(true);
  await settle();
  assert.equal(live.marks.length, 1, 'a second hide and return marks nothing more');
  item.done();
});

test('a list opened while the card is hidden owes its scope mark, and sends it once when the card is on screen again', async () => {
  const live = slowFeed();
  const item = rig({ live, visible: false });
  click(item.root, '[data-testid="updates-tile-all"]');
  live.answer();
  await settle();
  assert.equal(item.control.getRoute().level, 'updates');
  assert.deepEqual(live.marks, [], 'nothing is marked while the card is hidden: no scope mark and no line of a home never shown');
  item.show(true);
  await settle();
  assert.deepEqual(live.marks, [{ type: 'work_lanes.updates.seen', scope: 'all', through: 9 }], 'the list on screen marks its scope once');
  item.show(false);
  item.show(true);
  await settle();
  assert.equal(live.marks.length, 1, 'a second hide and return marks nothing more');
  item.done();
});

// F2: a scope is marked once, on the person's own opening of the list; a reconnect keeps that visit's intent.
test('the all-lanes list kept open across a reconnect marks nothing more, and a row that arrived while away stays unseen', async () => {
  const before = feed([update('u-9')]);
  const item = rig({ live: before });
  click(item.root, '[data-testid="updates-tile-all"]');
  await settle();
  assert.deepEqual(before.marks, [{ type: 'work_lanes.updates.seen', scope: 'all', through: 9 }], 'opening the list marked its scope once');
  item.swap(null);
  await settle();
  assert.ok(item.root.querySelector('[data-testid="updates-unavailable"]'), 'while away the list says updates are unavailable');
  const after = feed([update('u-10'), update('u-9', { seen_mark: 3 })]);
  item.swap(after);
  await settle();
  assert.deepEqual(after.reads.map(request => request.type), ['work_lanes.updates'], 'the new connection reads the list again');
  assert.deepEqual(after.marks, [], 'no mark request goes out on the new connection');
  assert.ok(item.root.querySelector('[data-testid="update-new-u-10"]'), 'the row that arrived while away is new');
  assert.ok(item.root.querySelector('[data-testid="update-new-u-9"]'), 'the row this visit marked keeps its dot');
  click(item.root, '[data-lanes-action="back"]');
  await settle();
  assert.deepEqual(after.marks, [], 'leaving the list marks nothing either');
  item.done();
});

test('a one-lane list kept open across two reconnects marks its scope once, on its opening', async () => {
  const item = rig();
  item.control.openLane('wl-seen');
  await settle();
  click(item.root, '[data-testid="updates-tile-wl-seen"]');
  await settle();
  const opened = item.live.marks.filter(mark => mark.scope);
  assert.deepEqual(opened, [{ type: 'work_lanes.updates.seen', scope: 'wl-seen', through: 9 }]);
  const second = feed([update('u-11'), update('u-9', { seen_mark: 3 })]), third = feed([update('u-12'), update('u-11'), update('u-9', { seen_mark: 3 })]);
  item.swap(second);
  await settle();
  item.swap(third);
  await settle();
  assert.deepEqual([...second.marks, ...third.marks], [], 'neither new connection sends a mark');
  assert.ok(item.root.querySelector('[data-testid="update-new-u-12"]') && item.root.querySelector('[data-testid="update-new-u-11"]'), 'rows that arrived while away stay new');
  item.done();
});

test('a list whose page one is still out when the feed is replaced marks its scope once, through the new page\'s head', async () => {
  const before = slowFeed();
  const item = rig({ live: before });
  click(item.root, '[data-testid="updates-tile-all"]');
  await settle();
  const after = feed([update('u-12'), update('u-9')]);
  const read = after.read;
  after.read = async request => ({ ...(await read(request)), head: 12 });
  item.swap(after);
  await settle();
  before.answer();
  await settle();
  assert.ok(item.root.querySelector('[data-testid="update-new-u-12"]'), 'the list shows the new connection\'s page one');
  assert.deepEqual([...before.marks, ...after.marks], [{ type: 'work_lanes.updates.seen', scope: 'all', through: 12 }],
    'the opening the old connection never answered is marked once, on the new one');
  const third = feed([update('u-13'), update('u-12', { seen_mark: 3 })]);
  item.swap(third);
  await settle();
  assert.deepEqual(third.marks, [], 'once its mark came back, a further reconnect marks nothing');
  click(item.root, '[data-lanes-action="back"]');
  await settle();
  assert.deepEqual(third.marks, [], 'leaving the list marks nothing more');
  item.done();
});
