'use strict';
// Lane updates on Web (D28 to D32): the phone's LaneUpdates and useLaneUpdates cases (tests/components/lanes/LaneUpdates.test.tsx
// at phone 485ba439) with invented lane, goal and project names, plus the Web feed's life across connections.
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const updates = require('../renderer/next/lanes_updates');

const { GOAL_HOLD_KINDS, updateDay, updateClock, updateWhen, groupByDay, unseenIds, markShown, createLaneFeed, createUpdatesVisit,
  createGoalHolds, drawUpdatesTile, drawUpdatesList, drawGoalHolds, drawUpdateMark } = updates;

// Fixed clock: Thursday Dec 17, 1:09 pm in the test's zone. Instants are built from local clock values, so the cases hold in any zone.
const local = (month, day, hour, minute = 0) => new Date(2026, month - 1, day, hour, minute).toISOString();
const NOW = Date.parse(local(12, 17, 13, 9));
const gid = n => `g_${n.toString(16).padStart(24, '0')}`;
const TITLES = new Map([[1, 'Keep work owned through handoffs'], [2, 'Separate waiting from blocked work'], [11, 'Shortlist the beds worth a planting'],
  [14, 'Register on the bed roster']]);
const LANES = { 'wl-lanterns': 'Lanterns', 'wl-beds': 'Garden beds' };
/** The phone fixture's feed, oldest first: lane, goal number (0 = none, -1 = a goal that no longer exists), kind, text, hours ago, seen. */
const FEED = [
  ['wl-lanterns', 6, 'milestone', 'The cheaper review plan passed its review', 75, true],
  ['wl-lanterns', 4, 'item_done', 'Design boards and reviews load fast', 74, true],
  ['wl-lanterns', 4, 'item_blocked', 'Review designs from your phone is blocked on the web release', 52, true],
  ['wl-lanterns', 2, 'item_done', 'Scheduled waits went live on the web', 25, true],
  ['wl-lanterns', 0, 'major_decision', 'You set aside the web lanes follow-ups', 24.2, true],
  ['wl-lanterns', 5, 'item_done', 'The pilot is live on all three hosts', 23.6, true],
  ['wl-lanterns', 3, 'item_done', 'Restart recovery works in the shared release path', 23.4, true],
  ['wl-beds', 14, 'item_done', 'The roster registration is complete', 22, true],
  ['wl-lanterns', 6, 'item_done', 'Reviews favor simple designs', 6, true],
  ['wl-lanterns', 1, 'item_done', 'The queue is built from specs and promises', 5.6, true],
  ['wl-lanterns', 2, 'item_done', 'Waits show when they end, on web and phone', 3.1, false],
  ['wl-lanterns', -1, 'major_decision', 'The assistant parked Seasonal planting schedules. It had no items.', 2.5, false],
  ['wl-lanterns', 8, 'major_decision', 'The assistant closed New bed replaces the old bed. Three leftovers moved to Stabilize Lanterns.', 2.5, false],
  ['wl-beds', 11, 'item_done', 'This week’s beds are collected', 2.4, false],
  ['wl-lanterns', 5, 'item_waiting', 'The pilot is waiting on data until Jan 8', 0.83, false],
  ['wl-lanterns', 1, 'item_done', 'Release items keep an owner through a handoff', 0, false],
];
const fixtureRows = () => FEED.map(([laneId, goal, kind, text, hours, seen], i) => ({
  seq: i + 1, update_id: `fixture-update-${i + 1}`, lane_id: laneId, lane_title: LANES[laneId],
  goal_id: goal > 0 ? gid(goal) : goal < 0 ? gid(7) : null, goal_title: goal > 0 ? TITLES.get(goal) || `Goal ${goal}` : null,
  spec_id: null, kind, text, ts: new Date(NOW - hours * 3600000).toISOString(), until: kind === 'item_waiting' ? '2026-12-21' : null, seen_mark: seen ? 1 : null,
})).reverse();
const many = rows => Array.from({ length: 40 }, (_, i) => ({ ...rows[i % rows.length], seq: 40 - i,
  update_id: `bulk-${40 - i}`, ts: new Date(NOW - i * 3600000).toISOString(), seen_mark: i % 3 === 0 ? 1 : null }));

/** The daemon's feed over fixed rows: newest first, paged with `before`, one mark counter for both seen forms (the phone's laneFeedDaemon). */
function feedDaemon(initial = fixtureRows()) {
  let rows = initial.map(row => ({ ...row })), counter = Math.max(1, ...rows.map(row => row.seen_mark ?? 0));
  const reads = [], marks = [];
  const inScope = laneId => rows.filter(row => !laneId || row.lane_id === laneId);
  return {
    reads, marks, rows: () => rows,
    push(row) { rows = [{ ...row, seq: (rows[0]?.seq ?? 0) + 1, seen_mark: null }, ...rows]; },
    async read(request) {
      reads.push(request);
      const scoped = inScope(request.lane_id);
      const matching = scoped.filter(row => (!request.goal_id || row.goal_id === request.goal_id) && (!request.kinds || request.kinds.includes(row.kind)) && (!request.before || row.seq < request.before));
      const page = matching.slice(0, request.limit ?? 30);
      return { type: 'work_lanes.updates.ok', rows: page.map(row => ({ ...row })), head: scoped[0]?.seq ?? 0,
        new_total: scoped.filter(row => row.seen_mark === null).length, next: matching.length > page.length ? page[page.length - 1].seq : null };
    },
    async mark(request) {
      marks.push(request);
      const mark = ++counter;
      const chosen = row => request.update_ids ? request.update_ids.includes(row.update_id) : (request.scope === 'all' || request.scope === row.lane_id) && row.seq <= request.through;
      let marked = 0;
      rows = rows.map(row => row.seen_mark === null && chosen(row) ? (marked++, { ...row, seen_mark: mark }) : row);
      return { type: 'work_lanes.updates.seen.ok', mark, marked };
    },
  };
}
/** A feed through createLaneFeed, as entry.js makes it, over a daemon stub. */
function liveFeed(daemon, version = 1) {
  const source = createLaneFeed({ read: request => daemon.read(request), mark: request => daemon.mark(request) });
  source.frame({ type: 'snapshot', connected: true, state_version: version, capabilities: { work_lanes_v1: true, work_lane_updates_v1: true } });
  return { source, feed: source.getFeed() };
}
const settle = async () => { for (let i = 0; i < 8; i++) await new Promise(resolve => setImmediate(resolve)); };
function dom() {
  const window = new JSDOM('<!doctype html><body><div id="body"></div></body>').window;
  return { window, doc: window.document, body: window.document.getElementById('body') };
}
const byId = (root, id) => root.querySelector(`[data-testid="${id}"]`);
const all = (root, prefix) => [...root.querySelectorAll(`[data-testid^="${prefix}"]`)];
const dots = root => all(root, 'update-new-').map(node => node.dataset.testid.replace('update-new-', '')).sort();

/* ---------- days and times ---------- */
test('rows group by day in the viewer zone across midnight, newest first', () => {
  const at = iso => ({ ts: iso });
  const now = Date.parse(local(12, 18, 9));
  assert.equal(updateDay(local(12, 18, 0, 10), now), 'Today');      // just after midnight
  assert.equal(updateDay(local(12, 17, 23, 50), now), 'Yesterday'); // just before it
  assert.equal(updateDay(local(12, 15, 6), now), 'Dec 15');
  assert.deepEqual(groupByDay([local(12, 18, 0, 10), local(12, 17, 23, 50), local(12, 17, 0, 10), local(12, 15, 6)].map(at), now).map(g => [g.day, g.rows.length]),
    [['Today', 1], ['Yesterday', 2], ['Dec 15', 1]]);
});

test('outside a day list a line shows its time today and its day before that', () => {
  assert.equal(updateWhen(local(12, 17, 9, 5), NOW), updateClock(local(12, 17, 9, 5)));
  assert.equal(updateWhen(local(12, 16, 9, 5), NOW), 'Yesterday');
  assert.equal(updateWhen(local(12, 14, 9, 5), NOW), 'Dec 14');
  assert.equal(updateClock(local(12, 17, 13, 9)), new Date(NOW).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }));
});

/* ---------- tile ---------- */
test('the tile is one button showing the count and the newest line; its line opens nothing of its own', () => {
  const { doc, body } = dom(), rows = fixtureRows(), newest = rows[0];
  const tile = drawUpdatesTile(doc, body, { id: 'updates-tile-all', count: 6, row: newest, sub: newest.lane_title, now: NOW });
  assert.equal(byId(tile, 'updates-heading').textContent, 'Updates · 6 new');
  assert.equal(byId(tile, `update-text-${newest.update_id}`).textContent, newest.text);
  assert.equal(byId(tile, `update-sub-${newest.update_id}`).textContent, 'Lanterns');
  assert.equal(tile.tagName, 'BUTTON');
  assert.equal(tile.querySelectorAll('button,[role]').length, 0, 'one press target, and the line has no role of its own');
  assert.equal(tile.getAttribute('aria-label'), 'Updates, 6 new');
  assert.deepEqual({ action: tile.dataset.lanesAction, lane: tile.dataset.updatesLane }, { action: 'open-updates', lane: '' });
  assert.ok(byId(tile, `update-new-${newest.update_id}`), 'an unseen newest line carries its dot');
  const lane = drawUpdatesTile(doc, body, { id: 'updates-tile-wl-lanterns', laneId: 'wl-lanterns', count: 0, row: { ...newest, seen_mark: 3 }, now: NOW });
  assert.equal(lane.dataset.updatesLane, 'wl-lanterns');
  assert.equal(lane.getAttribute('aria-label'), 'Updates');
  assert.equal(byId(lane, 'updates-heading').textContent, 'Updates');
  assert.equal(byId(lane, `update-sub-${newest.update_id}`), null);
  assert.equal(byId(lane, `update-new-${newest.update_id}`), null);
});

test('an empty list and an empty tile say "No updates yet."', async () => {
  const { doc, body } = dom();
  const tile = drawUpdatesTile(doc, body, { id: 'updates-tile-all', count: 0, row: null });
  assert.equal(byId(tile, 'updates-tile-all-empty').textContent, 'No updates yet.');
  assert.match(byId(tile, 'updates-heading').textContent, /^Updates$/);
  const { feed } = liveFeed(feedDaemon([]));
  const visit = createUpdatesVisit(feed, null); await settle();
  drawUpdatesList(doc, body, visit);
  assert.equal(byId(body, 'updates-empty').textContent, 'No updates yet.');
});

/* ---------- lists ---------- */
test('all-lanes list: day groups, the lane as the second line, and a row opens its goal, or its lane when it has no goal or the goal is gone', async () => {
  const { doc, body } = dom(), daemon = feedDaemon(), { feed } = liveFeed(daemon);
  const visit = createUpdatesVisit(feed, null); await settle();
  drawUpdatesList(doc, body, visit, { now: NOW });
  assert.deepEqual(all(body, 'updates-day-').map(n => n.dataset.testid), ['updates-day-Today', 'updates-day-Yesterday', 'updates-day-Dec 15', 'updates-day-Dec 14']);
  assert.ok(byId(body, 'updates-list-all'));
  const rows = daemon.rows(), withGoal = rows.find(row => row.goal_title && row.lane_id === 'wl-lanterns'), none = rows.find(row => !row.goal_id), gone = rows.find(row => row.goal_id && !row.goal_title);
  assert.equal(byId(body, `update-sub-${withGoal.update_id}`).textContent, 'Lanterns');
  const goalRow = byId(body, `update-row-${withGoal.update_id}`);
  assert.deepEqual({ tag: goalRow.tagName, ...goalRow.dataset }, { tag: 'BUTTON', testid: `update-row-${withGoal.update_id}`, lanesAction: 'open-goal',
    laneId: 'wl-lanterns', goalId: withGoal.goal_id, goalTitle: withGoal.goal_title });
  for (const row of [none, gone]) {
    const node = byId(body, `update-row-${row.update_id}`);
    assert.deepEqual([node.tagName, node.dataset.lanesAction, node.dataset.laneId, node.dataset.goalId], ['BUTTON', 'open-lane', 'wl-lanterns', undefined]);
  }
});

test('all-lanes list: a row whose lane left the inventory opens nothing and keeps its lane as the second line', async () => {
  const base = fixtureRows();
  const rows = [
    { ...base[0], seq: 999, update_id: 'gone-lane', lane_id: 'wl-finished', lane_title: 'Finished lane', goal_id: null, goal_title: null, kind: 'lane_completed', text: 'Finished lane is complete' },
    { ...base[0], seq: 998, update_id: 'gone-lane-goal', lane_id: 'wl-finished', lane_title: 'Finished lane', goal_id: gid(99), goal_title: 'Old goal', kind: 'item_done', text: 'The last item shipped' },
    ...base];
  const { doc, body } = dom(), { feed } = liveFeed(feedDaemon(rows));
  const visit = createUpdatesVisit(feed, null); await settle();
  drawUpdatesList(doc, body, visit, { now: NOW, laneOpen: id => id in LANES });
  for (const id of ['gone-lane', 'gone-lane-goal']) {
    const node = byId(body, `update-row-${id}`);
    assert.equal(node.tagName, 'DIV');
    assert.equal(node.dataset.lanesAction, undefined);
    assert.equal(byId(body, `update-sub-${id}`).textContent, 'Finished lane');
  }
});

test('lane list: a row opens its goal; a row without a goal or with a gone goal opens nothing and has no second line', async () => {
  const { doc, body } = dom(), daemon = feedDaemon(), { feed } = liveFeed(daemon);
  const visit = createUpdatesVisit(feed, 'wl-lanterns'); await settle();
  drawUpdatesList(doc, body, visit, { laneId: 'wl-lanterns', now: NOW });
  assert.ok(byId(body, 'updates-list-wl-lanterns'));
  const rows = daemon.rows(), withGoal = rows.find(row => row.goal_title && row.lane_id === 'wl-lanterns');
  assert.equal(byId(body, `update-sub-${withGoal.update_id}`).textContent, withGoal.goal_title);
  assert.equal(byId(body, `update-row-${withGoal.update_id}`).dataset.lanesAction, 'open-goal');
  for (const row of rows.filter(row => row.lane_id === 'wl-lanterns' && !row.goal_title)) {
    assert.equal(byId(body, `update-sub-${row.update_id}`), null);
    const node = byId(body, `update-row-${row.update_id}`);
    assert.deepEqual([node.tagName, node.dataset.lanesAction], ['DIV', undefined]);
  }
  assert.equal(rows.some(row => row.lane_id !== 'wl-lanterns' && byId(body, `update-row-${row.update_id}`)), false);
});

test('a list shows its loading, failed and unavailable states in the phone words', async () => {
  const { doc, body } = dom();
  let answer;
  const pending = { read: () => new Promise(resolve => { answer = resolve; }), mark: async () => ({ type: 'work_lanes.updates.seen.ok', mark: 2, marked: 0 }) };
  const visit = createUpdatesVisit(pending, null);
  drawUpdatesList(doc, body, visit);
  const loading = byId(body, 'updates-loading');
  assert.deepEqual([loading.getAttribute('role'), loading.getAttribute('aria-label'), loading.getAttribute('aria-busy')], ['progressbar', 'Loading updates', 'true']);
  answer({ type: 'work_lanes.updates.error', error_code: 'work_lanes_updates_invalid' }); await settle();
  assert.equal(visit.state, 'error');
  drawUpdatesList(doc, body, visit);
  assert.equal(byId(body, 'updates-error').textContent, 'Updates are unavailable right now.');
  drawUpdatesList(doc, body, null);
  assert.equal(byId(body, 'updates-unavailable').textContent, 'Updates are unavailable right now.');
  assert.equal(body.querySelectorAll('.next-lanes-updates-list').length, 1, 'a redraw replaces the list in place');
});

/* ---------- visit dots ---------- */
function scrollTo(window, scroller, { top, height, view }) {
  Object.defineProperty(scroller, 'scrollTop', { configurable: true, value: top });
  Object.defineProperty(scroller, 'scrollHeight', { configurable: true, value: height });
  Object.defineProperty(scroller, 'clientHeight', { configurable: true, value: view });
  scroller.dispatchEvent(new window.Event('scroll'));
}

test('opening a list marks its scope through page one; unseen rows on every page keep their dot for the visit', async () => {
  const { window, doc, body } = dom(), daemon = feedDaemon(many(fixtureRows())), { feed } = liveFeed(daemon);
  const unseen = daemon.rows().filter(row => row.seen_mark === null).map(row => row.update_id).sort();
  const visit = createUpdatesVisit(feed, null, () => drawUpdatesList(doc, body, visit, { now: NOW }));
  drawUpdatesList(doc, body, visit, { now: NOW }); await settle();
  assert.deepEqual(daemon.marks, [{ type: 'work_lanes.updates.seen', scope: 'all', through: 40 }]);
  assert.deepEqual(daemon.reads[0], { type: 'work_lanes.updates', limit: 30 });
  const more = byId(body, 'updates-more');
  assert.deepEqual([more.getAttribute('role'), more.getAttribute('aria-label')], ['progressbar', 'Loading earlier updates']);
  scrollTo(window, body, { top: 1000, height: 2400, view: 800 });
  await settle();
  assert.equal(daemon.reads.length, 1, 'far from the end nothing more is read');
  scrollTo(window, body, { top: 2000, height: 2400, view: 800 });
  scrollTo(window, body, { top: 2010, height: 2400, view: 800 });
  await settle();
  assert.deepEqual(daemon.reads.slice(1), [{ type: 'work_lanes.updates', limit: 30, before: 11 }], 'one page read near the end, not one per scroll event');
  assert.equal(all(body, 'update-row-').length, 40);
  assert.equal(byId(body, 'updates-more'), null, 'the last page has no loader');
  assert.deepEqual(dots(body), unseen);
  // Newness is spoken too: exactly the dotted rows end their label with "new".
  assert.deepEqual(all(body, 'update-row-').filter(n => /, new$/.test(n.getAttribute('aria-label'))).map(n => n.dataset.testid.slice(11)).sort(), unseen);
  assert.equal(daemon.rows().every(row => row.seen_mark !== null), true);
});

// F15: a list that does not fill its box asks for the next page once it is laid out, as a scroll near its end would.
function laidOut(window, scroller, { height, view }) {
  const frames = [];
  window.requestAnimationFrame = fn => { frames.push(fn); return frames.length; };
  Object.defineProperty(scroller, 'scrollTop', { configurable: true, value: 0 });
  Object.defineProperty(scroller, 'scrollHeight', { configurable: true, value: height });
  Object.defineProperty(scroller, 'clientHeight', { configurable: true, value: view });
  return () => { for (const fn of frames.splice(0)) fn(0); };
}

test('a list too short to scroll reads its next page after layout, until it fills its box or has no more', async () => {
  const { window, doc, body } = dom(), daemon = feedDaemon(many(fixtureRows())), { feed } = liveFeed(daemon);
  const layout = laidOut(window, body, { height: 500, view: 800 });
  const visit = createUpdatesVisit(feed, null, () => drawUpdatesList(doc, body, visit, { now: NOW }));
  drawUpdatesList(doc, body, visit, { now: NOW }); await settle();
  assert.equal(daemon.reads.length, 1, 'page one only, before layout');
  layout(); await settle();
  assert.deepEqual(daemon.reads.slice(1), [{ type: 'work_lanes.updates', limit: 30, before: 11 }], 'page two after layout, with no scroll');
  layout(); await settle();
  assert.equal(daemon.reads.length, 2, 'the last page asks for nothing more');
  assert.equal(all(body, 'update-row-').length, 40);
  assert.deepEqual(daemon.marks.map(mark => mark.scope), ['all'], 'paging marks nothing');
});

test('a list that fills its box, or one whose card is hidden, reads nothing more until it is scrolled', async () => {
  for (const box of [{ height: 2400, view: 800 }, { height: 0, view: 0 }]) {
    const { window, doc, body } = dom(), daemon = feedDaemon(many(fixtureRows())), { feed } = liveFeed(daemon);
    const layout = laidOut(window, body, box);
    const visit = createUpdatesVisit(feed, null, () => drawUpdatesList(doc, body, visit, { now: NOW }));
    drawUpdatesList(doc, body, visit, { now: NOW }); await settle();
    layout(); await settle();
    assert.equal(daemon.reads.length, 1, `nothing more is read (${box.view ? 'full' : 'hidden'})`);
  }
});

test('dots persist through redraws, are gone on the next visit, and a later arrival stays new', async () => {
  const { doc, body } = dom(), daemon = feedDaemon(), { feed } = liveFeed(daemon);
  const unseen = daemon.rows().filter(row => row.seen_mark === null).map(row => row.update_id).sort();
  const first = createUpdatesVisit(feed, null); await settle();
  drawUpdatesList(doc, body, first, { now: NOW });
  drawUpdatesList(doc, body, first, { now: NOW });
  assert.deepEqual(dots(body), unseen);
  assert.equal(daemon.marks.length, 1, 'a redraw marks nothing');
  first.destroy();
  daemon.push({ ...daemon.rows()[0], update_id: 'late-arrival', text: 'A later line', ts: new Date(NOW).toISOString() });
  const again = createUpdatesVisit(feed, null); await settle();
  drawUpdatesList(doc, body, again, { now: NOW });
  assert.deepEqual(dots(body), ['late-arrival']);
});

test('a lane list marks only its own lane', async () => {
  const daemon = feedDaemon(), { feed } = liveFeed(daemon);
  createUpdatesVisit(feed, 'wl-lanterns'); await settle();
  assert.deepEqual(daemon.reads, [{ type: 'work_lanes.updates', lane_id: 'wl-lanterns', limit: 30 }]);
  assert.deepEqual(daemon.marks, [{ type: 'work_lanes.updates.seen', scope: 'wl-lanterns', through: 16 }]);
  assert.deepEqual(daemon.rows().filter(row => row.lane_id === 'wl-lanterns' && row.seen_mark === null), []);
  assert.ok(daemon.rows().filter(row => row.lane_id === 'wl-beds' && row.seen_mark === null).length > 0);
});

test('a visit left before its page arrives marks nothing and changes nothing', async () => {
  const daemon = feedDaemon(), { feed } = liveFeed(daemon);
  let changes = 0;
  const visit = createUpdatesVisit(feed, null, () => changes++);
  visit.destroy(); await settle();
  assert.deepEqual([daemon.marks, changes, visit.state, visit.rows], [[], 0, 'loading', []]);
  // Left as page one is drawn: the scope mark is not sent.
  const later = createUpdatesVisit(feed, null, () => later.destroy());
  await settle();
  assert.equal(daemon.marks.length, 0, 'destroyed on its first change, before the scope mark was sent');
  later.more();
  await settle();
  assert.equal(daemon.reads.length, 2, 'a destroyed visit reads no further page');
});

/* ---------- lines that were shown ---------- */
test('at most 100 ids go in one request, each once, and nothing for a line already seen or absent', async () => {
  const rows = Array.from({ length: 150 }, (_, i) => ({ update_id: `u${i}`, seen_mark: null }));
  assert.equal(unseenIds([...rows, rows[0], null, undefined]).length, 100);
  const sent = [];
  const feed = { read() {}, mark: async request => { sent.push(request); return { type: 'work_lanes.updates.seen.ok', mark: 2, marked: 100 }; } };
  markShown(feed, rows);
  assert.equal(sent[0].update_ids.length, 100);
  markShown(feed, [{ update_id: 'seen', seen_mark: 4 }, null]);
  markShown(null, rows);
  assert.equal(sent.length, 1);
  assert.deepEqual(unseenIds([{ update_id: 'twin-new', seen_mark: null }, { update_id: 'twin-old', seen_mark: 2 }]), ['twin-new'], 'two lines with the same text are told apart by id');
});

test('a failed seen request changes nothing locally and is not retried', async () => {
  let calls = 0;
  const failing = createLaneFeed({ read: async () => ({}), mark: async () => { calls++; throw new Error('offline'); } });
  failing.frame({ type: 'snapshot', connected: true, state_version: 1, capabilities: { work_lane_updates_v1: true } });
  const row = { update_id: 'fixture-update-16', seen_mark: null };
  markShown(failing.getFeed(), [row]); await settle();
  assert.equal(calls, 1);
  assert.equal(row.seen_mark, null);
});

/* ---------- goal holds ---------- */
test('a goal lists its newest holds and decisions, at most five, and they open nothing', async () => {
  const { doc, body } = dom(), daemon = feedDaemon(), { feed } = liveFeed(daemon);
  daemon.rows().forEach(row => { if (row.lane_id === 'wl-lanterns' && row.kind === 'item_waiting') row.seen_mark = null; });
  let changed = 0;
  const holds = createGoalHolds(feed, 'wl-lanterns', gid(5), () => changed++); await settle();
  assert.deepEqual(daemon.reads.at(-1), { type: 'work_lanes.updates', lane_id: 'wl-lanterns', goal_id: gid(5), kinds: ['item_blocked', 'item_waiting', 'lane_blocked', 'major_decision'], limit: 5 });
  assert.deepEqual(GOAL_HOLD_KINDS, ['item_blocked', 'item_waiting', 'lane_blocked', 'major_decision']);
  assert.equal(changed, 1);
  const node = drawGoalHolds(doc, body, holds.rows, { now: NOW });
  assert.equal(node.dataset.testid, 'goal-updates');
  assert.equal(node.querySelector('h3').textContent, 'Updates');
  const hold = daemon.rows().find(row => row.goal_id === gid(5) && row.kind === 'item_waiting');
  const row = byId(node, `update-row-${hold.update_id}`);
  assert.deepEqual([row.tagName, row.dataset.lanesAction, node.querySelectorAll('button').length], ['DIV', undefined, 0]);
  assert.ok(byId(node, `update-new-${hold.update_id}`));
  assert.equal(byId(node, `update-row-${daemon.rows().find(r => r.goal_id === gid(5) && r.kind === 'item_done').update_id}`), null);
  const five = feedDaemon(Array.from({ length: 9 }, (_, i) => ({ ...hold, seq: 9 - i, update_id: `hold-${i}` })));
  const capped = createGoalHolds(liveFeed(five).feed, 'wl-lanterns', gid(5)); await settle();
  assert.equal(capped.rows.length, 5);
  assert.equal(drawGoalHolds(doc, body, [], { now: NOW }), null);
});

test('without a feed or a goal, holds read nothing; a goal left before its reply changes nothing', async () => {
  const daemon = feedDaemon(), { feed } = liveFeed(daemon);
  createGoalHolds(null, 'wl-lanterns', gid(5));
  createGoalHolds(feed, 'wl-lanterns', null);
  let changed = 0;
  const holds = createGoalHolds(feed, 'wl-lanterns', gid(5), () => changed++);
  holds.destroy(); await settle();
  assert.deepEqual([daemon.reads.length, changed, holds.rows], [1, 0, []]);
});

/* ---------- the feed's life ---------- */
test('the feed exists only while this connection confirmed the capability, and is new on every connection', async () => {
  const daemon = feedDaemon(), source = createLaneFeed({ read: r => daemon.read(r), mark: r => daemon.mark(r) }), seen = [];
  source.subscribe(feed => seen.push(feed));
  const snapshot = (state_version, caps = { work_lanes_v1: true, work_lane_updates_v1: true }, connected = true) => ({ type: 'snapshot', connected, state_version, capabilities: caps });
  source.frame(snapshot(3, { work_lanes_v1: true }));
  assert.equal(source.getFeed(), null, 'a daemon that does not confirm the feed gives none');
  source.frame(snapshot(4));
  const first = source.getFeed();
  assert.ok(first);
  source.frame(snapshot(4));
  source.frame({ type: 'work_lanes.inventory', lanes: [], state_version: 4 });
  source.frame({ connected: true, hostedDashboardPolicy: null, state_version: 4 });
  assert.equal(source.getFeed(), first, 'the same connection redrawn keeps its feed');
  source.frame(snapshot(2));
  assert.equal(source.getFeed(), first, 'an older snapshot is ignored');
  source.frame(snapshot(6));
  const second = source.getFeed();
  assert.notEqual(second, first, 'a new connection is a new feed');
  source.frame({ connected: false, error: 'closed', state_version: 7 });
  assert.equal(source.getFeed(), null);
  source.frame(snapshot(8));
  source.disconnect();
  assert.equal(source.getFeed(), null, 'the Web host socket dropping ends the feed');
  source.frame(snapshot(8));
  const fourth = source.getFeed();
  source.frame(snapshot(9, { work_lanes_v1: true }));
  assert.equal(source.getFeed(), null, 'a reconnect that no longer confirms it ends it');
  assert.deepEqual(seen.map(feed => feed && [first, second, fourth].indexOf(feed)), [0, 1, null, -1, null, 2, null]);
  const sent = daemon.reads.length + daemon.marks.length;
  assert.deepEqual(await first.read({ type: 'work_lanes.updates', limit: 30 }), { type: 'work_lanes.updates.error', error_code: 'feed_closed' });
  assert.deepEqual(await first.mark({ type: 'work_lanes.updates.seen', scope: 'all', through: 4 }), { type: 'work_lanes.updates.seen.error', error_code: 'feed_closed' });
  assert.equal(daemon.reads.length + daemon.marks.length, sent, 'an ended feed sends nothing');
});

// F4: the feed moves only on what the shell's version check admits (entry.js laneConnection), and on the host's disconnect.
for (const [name, late] of [
  ['an older disconnected frame', { connected: false, error: 'closed', state_version: 7 }],
  ['an older snapshot', { type: 'snapshot', connected: true, state_version: 7, capabilities: { work_lane_updates_v1: true } }],
  ['an unversioned snapshot', { type: 'snapshot', connected: true, capabilities: { work_lane_updates_v1: true } }],
  ['an unversioned disconnected frame', { connected: false, error: 'closed' }],
  ['a stale snapshot without the capability', { type: 'snapshot', connected: true, state_version: 7, capabilities: { work_lanes_v1: true } }],
]) {
  test(`after an accepted newer snapshot, ${name} leaves the feed and an open list as they are`, async () => {
    const daemon = feedDaemon(), source = createLaneFeed({ read: r => daemon.read(r), mark: r => daemon.mark(r) }), seen = [];
    source.frame({ type: 'snapshot', connected: true, state_version: 8, capabilities: { work_lanes_v1: true, work_lane_updates_v1: true } });
    const feed = source.getFeed();
    assert.ok(feed);
    const visit = createUpdatesVisit(feed, null);
    await settle();
    assert.equal(visit.state, 'ready');
    source.subscribe(next => seen.push(next));
    source.frame(late);
    assert.equal(source.getFeed(), feed, 'the feed stays');
    assert.deepEqual(seen, [], 'no screen is told to drop its list');
    assert.equal(visit.state, 'ready', 'the open list keeps its rows');
    assert.equal((await feed.read({ type: 'work_lanes.updates', limit: 30 })).type, 'work_lanes.updates.ok', 'the open list\'s feed still reads');
    source.frame({ type: 'snapshot', connected: true, state_version: 9, capabilities: { work_lanes_v1: true, work_lane_updates_v1: true } });
    assert.notEqual(source.getFeed(), feed, 'a newer connection is still a new feed');
  });
}

test('a reply that arrives after its connection ended is dropped, so a visit opened before a reconnect marks nothing', async () => {
  const daemon = feedDaemon();
  let answer;
  const source = createLaneFeed({ read: () => new Promise(resolve => { answer = resolve; }), mark: r => daemon.mark(r) });
  source.frame({ type: 'snapshot', connected: true, state_version: 1, capabilities: { work_lane_updates_v1: true } });
  let changes = 0;
  const visit = createUpdatesVisit(source.getFeed(), null, () => changes++);
  source.frame({ connected: false, state_version: 2 });
  source.frame({ type: 'snapshot', connected: true, state_version: 3, capabilities: { work_lane_updates_v1: true } });
  answer(await daemon.read({ type: 'work_lanes.updates', limit: 30 })); await settle();
  assert.equal(visit.state, 'error', 'the old connection\'s page is not shown');
  assert.equal(changes, 1);
  assert.deepEqual(daemon.marks, [], 'and nothing is marked from it');
});

test('replies are checked: a malformed page or a transport failure is an error reply, never a throw', async () => {
  const source = createLaneFeed({ read: async () => ({ type: 'work_lanes.updates.ok', rows: [{ bad: true }], next: null, head: 1, new_total: 0 }), mark: async () => { throw new Error('Not connected'); } });
  source.frame({ type: 'snapshot', connected: true, state_version: 1, capabilities: { work_lane_updates_v1: true } });
  assert.deepEqual(await source.getFeed().read({ type: 'work_lanes.updates', limit: 30 }), { type: 'work_lanes.updates.error', error_code: 'invalid_reply' });
  assert.deepEqual(await source.getFeed().mark({ type: 'work_lanes.updates.seen', update_ids: ['a'] }), { type: 'work_lanes.updates.seen.error', error_code: 'transport' });
});

/* ---------- marks ---------- */
const KINDS = ['item_done', 'item_unblocked', 'milestone', 'lane_started', 'lane_completed', 'lane_unblocked', 'item_blocked', 'lane_blocked', 'item_waiting', 'major_decision'];
test('marks for all ten kinds differ by shape', () => {
  const { doc, body } = dom();
  // The drawing alone is compared: the mark's kind token is metadata and is checked apart (F17).
  const marks = new Map(KINDS.map(kind => [kind, drawUpdateMark(doc, body, { update_id: kind, kind }, false)]));
  const drawing = kind => marks.get(kind).innerHTML;
  const group = kinds => new Set(kinds.map(drawing));
  assert.equal(group(['item_done', 'item_unblocked', 'milestone', 'lane_started', 'lane_completed', 'lane_unblocked']).size, 1, 'the done kinds share one drawing');
  assert.equal(drawing('item_blocked'), drawing('lane_blocked'), 'the blocked kinds share one drawing');
  assert.equal(group(['item_done', 'item_blocked', 'item_waiting', 'major_decision']).size, 4, 'done, blocked, waiting and decision are four drawings');
  for (const kind of KINDS) assert.ok(marks.get(kind).querySelector('svg path, svg circle, svg line'), `${kind} draws a shape`);
  const token = { item_done: 'done', item_unblocked: 'done', milestone: 'done', lane_started: 'done', lane_completed: 'done', lane_unblocked: 'done',
    item_blocked: 'blocked', lane_blocked: 'blocked', item_waiting: 'waiting', major_decision: 'decision' };
  assert.deepEqual(KINDS.map(kind => marks.get(kind).dataset.testid), KINDS.map(kind => `update-mark-${kind}-${token[kind]}`));
});
