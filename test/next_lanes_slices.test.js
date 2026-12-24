'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { mountLanesCard } = require('../renderer/next/lanes');
const { createLaneReads } = require('../renderer/next/lane_reads');

// The lane page with slices, drawn by the card from the real read controller over a fake daemon. Every name is invented.
const LANE_ID = 'lane_orchard';
const REV_A = 'a'.repeat(64);
const REV_B = 'b'.repeat(64);

const CLASS_FIELDS = {
  w: { state: 'in_progress', total: 2, done: 0, moving: 0, blocked: 0, working: true },
  m: { state: 'in_progress', total: 2, done: 0, moving: 1, blocked: 0, working: false },
  b: { state: 'in_progress', total: 4, done: 0, moving: 0, blocked: 2, working: false },
  q: { state: 'not_started', total: 0, done: 0, moving: 0, blocked: 0, working: false },
  x: { state: 'in_progress', total: 2, done: 0, moving: 0, blocked: 0, working: false, waiting: 2, wait_projection_version: 1, wait: { items: 2, next_check: '2026-12-30T12:00:00Z' } },
  d: { state: 'done', total: 2, done: 2, moving: 0, blocked: 0, working: false, progress_at: '2026-12-20T12:00:00Z' },
};

/** The default orchard: nine goals on the road, three slices sent out of name order, one empty, one link to a slice not sent. */
function orchard() {
  return {
    goals: [
      ['g-pear-1', 'w', 'sl-pears'], ['g-apple-1', 'm', 'sl-apples'], ['g-loose-1', 'q', null], ['g-pear-2', 'b', 'sl-pears'],
      ['g-pear-3', 'd', 'sl-pears'], ['g-pear-4', 'm', 'sl-pears', '2026-12-01'], ['g-apple-2', 'x', 'sl-apples'],
      ['g-ghost', 'm', 'sl-gone'], ['g-pear-5', 'm', 'sl-pears'],
    ].map(([id, letter, slice, parked]) => ({ id, letter, slice, parked })),
    slices: [['sl-quince', 'Quince'], ['sl-pears', 'Pears'], ['sl-apples', 'Apples']],
    looseDone: 7,
  };
}

// As the service (services/_shared/work_goals.py): positions and a road only up to 64 goals.
function goalFields(goal, pos, all) {
  return { goal_id: goal.id, title: `Goal ${goal.id}`, rank: pos + 1, ...(all.length <= 64 ? { pos } : {}), ...CLASS_FIELDS[goal.letter], ...(goal.parked ? { parked_at: goal.parked } : {}) };
}

function createWorld(spec = orchard(), { revision = REV_A, version = 1 } = {}) {
  const world = { spec, revision, version, current: true, slicesMode: 'answer', held: [], detailHeld: [], holdDetail: false, calls: [], deltas: 0 };
  world.goals = () => world.spec.goals.map(goalFields);
  world.road = () => world.spec.goals.map(goal => goal.letter).join('');
  world.members = () => {
    const rows = world.spec.goals.flatMap(goal => [{ spec_id: `spec-${goal.id}`, goal_id: goal.id, title: `Item of ${goal.id}`, status: goal.letter === 'd' ? 'completed' : 'in_progress' }]);
    for (let i = 0; i < world.spec.looseDone; i += 1) rows.push({ spec_id: `spec-loose-${String(i).padStart(2, '0')}`, goal_id: null, title: `Loose item ${i}`, status: 'completed' });
    for (let i = 0; i < (world.spec.extraItems || 0); i += 1) {
      const goal = world.spec.goals[i % world.spec.goals.length];
      rows.push({ spec_id: `spec-x-${String(i).padStart(4, '0')}`, goal_id: goal.id, title: `Extra item ${i}`, status: 'in_progress' });
    }
    return rows.sort((a, b) => (a.spec_id < b.spec_id ? -1 : 1));
  };
  // The inventory previews eight goals, with the road only up to 64; the detail sends them all.
  world.lane = () => ({
    lane_id: LANE_ID, title: 'Orchard rows', icon: 'flask', detail_revision: world.revision, version: world.version,
    goals: world.goals().slice(0, 8), goals_total: world.spec.goals.length,
    ...(world.spec.goals.length <= 64 ? { goal_road: world.road() } : {}), goal_classes: `${world.road().slice(0, 8)}-`,
    progress: { members: [], members_total: world.members().length },
  });
  world.cursor = () => `cursor-${world.revision.slice(0, 4)}-${world.version}`;
  world.inventory = () => ({ lanes: [world.lane()], truncated: false, counts: { open: 1 } });
  world.detail = (options) => {
    const all = world.members();
    const start = options.membersAfter ? all.findIndex(m => m.spec_id === options.membersAfter) + 1 : 0;
    const page = all.slice(start, start + (options.membersLimit || 32));
    const next = start + page.length < all.length ? page[page.length - 1].spec_id : null;
    const projection = { lane_id: LANE_ID, goals: world.goals(), goals_total: world.spec.goals.length, goal_classes: `${world.road()}-` };
    // A change-only read from a cursor this world gave out answers as the daemon does, with a delta of every member.
    if (typeof options.changedAfter === 'string' && options.changedAfter.startsWith('cursor-') && !options.membersAfter) {
      world.deltas += 1;
      return {
        type: 'work_lanes.show.delta', lane_id: LANE_ID, base_cursor: options.changedAfter, cursor: world.cursor(), detail_revision: world.revision,
        lane: { lane_id: LANE_ID, version: world.version }, projection, member_ids: all.map(m => m.spec_id), members: all,
        live: Object.fromEntries(all.map(m => [m.spec_id, { worked: null, status_behind: false, lead_seat: null, open_questions: { count: 0 } }])),
        events: [], events_total: 0, updates: [], work_index: { available: true }, explicit_member_positions: {},
      };
    }
    return {
      type: 'work_lanes.show.ok', lane: { lane_id: LANE_ID, version: world.version, members: page.map(m => m.spec_id) },
      projection: { ...projection, members: page.map(m => ({ spec_id: m.spec_id })), members_total: all.length, members_next: next },
      members: page, members_total: all.length, members_next: next, detail_revision: world.revision,
      cursor: world.cursor(), events: [], events_total: 0, updates: [], work_index: { available: true }, explicit_member_positions: {},
    };
  };
  world.slicesReply = () => {
    const reply = world.detail({ membersLimit: 1 });
    if (world.slicesMode === 'older service') return reply;
    return { ...reply, slices: world.spec.slices.map(([slice_id, name]) => ({ lane_id: LANE_ID, slice_id, name })),
      slice_links: Object.fromEntries(world.spec.goals.filter(goal => goal.slice).map(goal => [goal.id, goal.slice])) };
  };
  world.show = (laneId, options) => {
    world.calls.push({ laneId, options });
    if (options.withSlices) {
      if (world.slicesMode === 'hold') return new Promise((resolve, reject) => world.held.push({ resolve, reject, reply: world.slicesReply() }));
      if (world.slicesMode === 'refuse') return Promise.resolve({ type: 'work_lanes.show.error', error_code: 'work_lane_slice_read_invalid' });
      if (world.slicesMode === 'fail') return Promise.reject(new Error('timed out'));
      return Promise.resolve(world.slicesReply());
    }
    const reply = world.detail(options);
    if (world.holdDetail) return new Promise(resolve => world.detailHeld.push(() => resolve(reply)));
    return Promise.resolve(reply);
  };
  world.count = kind => world.calls.filter(call => (kind === 'slices') === !!call.options.withSlices && (kind !== 'first' || !call.options.membersAfter)).length;
  return world;
}

const settle = async () => { for (let i = 0; i < 40; i += 1) await new Promise(resolve => setImmediate(resolve)); };

function mount(t, world, { slices = true, timers = true } = {}) {
  if (timers) t.mock.timers.enable({ apis: ['setTimeout'] });
  let clock = 100000;
  const dom = new JSDOM('<!doctype html><html><body><div id="root"></div></body></html>');
  const root = dom.window.document.getElementById('root');
  const controller = createLaneReads({ show: world.show, now: () => clock });
  // A controller without the slices methods is the page as it was before slices.
  const reads = slices ? controller : { ...controller, requestSlices: undefined, getSlices: undefined };
  controller.updateInventory(world.inventory());
  const card = mountLanesCard(root, { getState: () => ({ inventory: world.inventory(), current: world.current }), reads, now: () => clock });
  const draws = [];
  controller.subscribe(() => draws.push(drawn(root)));
  t.after(() => card.destroy());
  return {
    root, card, reads: controller, draws,
    tick(ms) { clock += ms; if (timers) t.mock.timers.tick(ms); },
    timersOnly(ms) { t.mock.timers.tick(ms); },
    clockOnly(ms) { clock += ms; },
    press(testid) {
      const node = root.querySelector(`[data-testid="${testid}"]`);
      assert.ok(node, `${testid} is drawn`);
      node.focus();
      node.click();
      draws.push(drawn(root));
    },
    active: () => dom.window.document.activeElement?.dataset?.testid || null,
    push() { controller.updateInventory(world.inventory()); card.render(); draws.push(drawn(root)); },
    click(testid) {
      const node = root.querySelector(`[data-testid="${testid}"]`);
      assert.ok(node, `${testid} is drawn`);
      node.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
      draws.push(drawn(root));
    },
  };
}

/** What the page shows: still loading, its goals by state only, or its slice headings. */
function drawn(root) {
  if (!root.querySelector('[data-testid="next-lanes-lane"]')) return 'loading';
  return root.querySelector('[data-testid^="next-lanes-slice-head-"]') ? 'headings' : 'sections';
}

const q = (root, testid) => root.querySelector(`[data-testid="${testid}"]`);
/** The drawn node, asserted first, so a missing part fails as such. */
function must(root, testid) {
  const node = q(root, testid);
  assert.ok(node, `${testid} is drawn`);
  return node;
}
const heads = root => [...root.querySelectorAll('[data-testid^="next-lanes-slice-head-"]')].map(node => node.dataset.testid.replace('next-lanes-slice-head-', ''));
const goalIds = node => [...node.querySelectorAll('[data-goal-id]')].map(row => row.dataset.goalId);
const text = (root, testid) => q(root, testid)?.textContent ?? null;

async function openOrchard(t, world = createWorld(), options) {
  const page = mount(t, world, options);
  page.card.openLane(LANE_ID);
  await settle();
  return page;
}

test('every heading is closed when the lane page opens, in the order sent, with its count and state line', async t => {
  const { root } = await openOrchard(t);
  assert.deepEqual(heads(root), ['sl-pears', 'sl-apples'], 'the order sent, never sorted, and the empty slice is not drawn');
  assert.equal(text(root, 'next-lanes-slice-count-sl-pears'), '5 goals', 'open, parked and finished goals all count');
  assert.equal(text(root, 'next-lanes-slice-states-sl-pears'), '1 working · 1 in progress · 1 blocked');
  assert.equal(text(root, 'next-lanes-slice-count-sl-apples'), '2 goals');
  assert.equal(text(root, 'next-lanes-slice-states-sl-apples'), '1 in progress · 1 waiting');
  for (const id of ['sl-pears', 'sl-apples']) {
    assert.equal(must(root, `next-lanes-slice-head-${id}`).getAttribute('aria-expanded'), 'false');
    assert.equal(q(root, `next-lanes-slice-rows-${id}`), null, 'closed: no rows');
  }
  assert.equal(must(root, 'next-lanes-slice-head-sl-pears').tagName, 'BUTTON', 'a heading is one button');
});

test('a slice with no state among working, in progress, blocked and waiting has no state line, and one goal is "1 goal"', async t => {
  const spec = orchard();
  spec.goals = [{ id: 'g-plum-1', letter: 'q', slice: 'sl-plums' }, { id: 'g-plum-2', letter: 'd', slice: 'sl-cherries' }, { id: 'g-plum-3', letter: 'm', slice: 'sl-cherries', parked: '2026-12-02' }];
  spec.slices = [['sl-plums', 'Plums'], ['sl-cherries', 'Cherries']];
  const { root } = await openOrchard(t, createWorld(spec));
  assert.equal(text(root, 'next-lanes-slice-count-sl-plums'), '1 goal');
  assert.equal(q(root, 'next-lanes-slice-states-sl-plums'), null, 'up next is not in the line');
  assert.equal(q(root, 'next-lanes-slice-states-sl-cherries'), null, 'finished and parked are not in the line');
  assert.equal(text(root, 'next-lanes-slice-count-sl-cherries'), '2 goals');
});

test('a heading is spoken as its name, count and state line, and carries its expanded state', async t => {
  const page = await openOrchard(t);
  const head = must(page.root, 'next-lanes-slice-head-sl-pears');
  assert.equal(head.getAttribute('aria-label'), 'Pears, 5 goals, 1 working · 1 in progress · 1 blocked');
  assert.equal(must(page.root, 'next-lanes-slice-head-sl-apples').getAttribute('aria-label'), 'Apples, 2 goals, 1 in progress · 1 waiting');
  page.click('next-lanes-slice-head-sl-pears');
  assert.equal(must(page.root, 'next-lanes-slice-head-sl-pears').getAttribute('aria-expanded'), 'true');
});

test('goals in no slice, and in a slice the reply does not have, keep their state sections and the lane folds below the headings', async t => {
  const { root } = await openOrchard(t);
  const page = q(root, 'next-lanes-lane');
  const order = [...page.children].map(node => node.dataset.testid).filter(Boolean);
  assert.ok(order.indexOf('next-lanes-slice-sl-apples') < order.indexOf('next-lanes-lane-group-moving'), order.join(' '));
  assert.deepEqual(goalIds(q(root, 'next-lanes-lane-group-moving')), ['g-ghost'], 'a link to an unknown slice is in no slice');
  assert.deepEqual(goalIds(q(root, 'next-lanes-lane-group-queued')), ['g-loose-1']);
  assert.equal(q(root, 'next-lanes-lane-group-working'), null, 'the working goal is under its slice, not in a section');
  assert.equal(q(root, 'next-lanes-fold-finished-goals'), null, 'the sliced finished goal is not in the lane fold');
});

test('opening a slice shows its open goals in state order then road order, then its own Parked and Finished folds, closed', async t => {
  const page = await openOrchard(t);
  page.click('next-lanes-slice-head-sl-pears');
  const rows = q(page.root, 'next-lanes-slice-rows-sl-pears');
  assert.deepEqual([...rows.querySelectorAll('[data-testid^="next-lanes-goal-head-"]')].map(node => node.dataset.goalId), ['g-pear-1', 'g-pear-5', 'g-pear-2'],
    'working, in progress, blocked; in progress keeps road order');
  assert.equal(rows.querySelector('.next-lanes-label'), null, 'no state headings inside a slice');
  assert.equal(text(page.root, 'next-lanes-slice-sl-pears-parked'), 'Parked1');
  assert.equal(text(page.root, 'next-lanes-slice-sl-pears-finished'), 'Finished1');
  assert.equal(must(page.root, 'next-lanes-slice-sl-pears-finished').getAttribute('aria-expanded'), 'false');
  assert.equal(must(page.root, 'next-lanes-slice-states-sl-pears').textContent, '1 working · 1 in progress · 1 blocked', 'the heading keeps its line');
  // The slice ends before the next heading: its rows are inside its own section, and the next heading follows it.
  const section = q(page.root, 'next-lanes-slice-sl-pears');
  assert.ok(section.classList.contains('open'), 'the open slice carries the accent line');
  assert.equal(section.nextElementSibling.dataset.testid, 'next-lanes-slice-sl-apples');
  assert.ok(section.contains(q(page.root, 'next-lanes-slice-sl-pears-finished')));
  page.click('next-lanes-slice-sl-pears-finished');
  assert.deepEqual(goalIds(q(page.root, 'next-lanes-slice-sl-pears-finished-rows')), ['g-pear-3']);
  page.click('next-lanes-goal-head-g-pear-5');
  assert.equal(page.card.getRoute().level, 'goal', 'a row opens the goal page as today');
  assert.equal(page.card.getRoute().goalId, 'g-pear-5');
});

test('two slices open at once with independent folds; closing a slice closes its folds', async t => {
  const spec = orchard();
  spec.goals.push({ id: 'g-apple-3', letter: 'd', slice: 'sl-apples' });
  const page = await openOrchard(t, createWorld(spec));
  page.click('next-lanes-slice-head-sl-pears');
  page.click('next-lanes-slice-head-sl-apples');
  page.click('next-lanes-slice-sl-pears-parked');
  assert.ok(q(page.root, 'next-lanes-slice-rows-sl-pears') && q(page.root, 'next-lanes-slice-rows-sl-apples'), 'both open');
  assert.equal(must(page.root, 'next-lanes-slice-sl-pears-parked').getAttribute('aria-expanded'), 'true');
  assert.equal(must(page.root, 'next-lanes-slice-sl-apples-finished').getAttribute('aria-expanded'), 'false', 'the other slice\'s fold is its own');
  page.click('next-lanes-slice-head-sl-pears');
  assert.equal(q(page.root, 'next-lanes-slice-rows-sl-pears'), null, 'closed');
  assert.ok(q(page.root, 'next-lanes-slice-rows-sl-apples'), 'the other stays open');
  page.click('next-lanes-slice-head-sl-pears');
  assert.equal(must(page.root, 'next-lanes-slice-sl-pears-parked').getAttribute('aria-expanded'), 'false', 'opened again, its fold is closed');
});

test('every goal is drawn exactly once with every slice and fold open', async t => {
  const page = await openOrchard(t);
  for (const id of ['sl-pears', 'sl-apples']) page.click(`next-lanes-slice-head-${id}`);
  for (const fold of ['next-lanes-slice-sl-pears-parked', 'next-lanes-slice-sl-pears-finished']) page.click(fold);
  const ids = goalIds(q(page.root, 'next-lanes-lane'));
  assert.deepEqual([...ids].sort(), orchard().goals.map(goal => goal.id).sort());
});

test('"Finished earlier" stays at lane level, last, counted in no heading, and its items open as today', async t => {
  const page = await openOrchard(t);
  const lanePage = q(page.root, 'next-lanes-lane');
  const earlier = q(page.root, 'next-lanes-finished-earlier');
  assert.ok(earlier && earlier.parentElement.parentElement === lanePage, 'at lane level');
  assert.equal(earlier.textContent, 'Finished earlier7');
  assert.equal(earlier.parentElement, lanePage.lastElementChild, 'last on the page');
  assert.equal(text(page.root, 'next-lanes-slice-count-sl-pears'), '5 goals', 'loose items are in no heading');
  page.click('next-lanes-finished-earlier');
  page.click('next-lanes-finished-earlier-more');
  assert.equal(page.root.querySelectorAll('[data-testid^="next-lanes-spec-row-spec-loose-"]').length, 7);
  page.click('next-lanes-spec-row-spec-loose-03');
  assert.equal(page.card.getRoute().level, 'spec');
  assert.equal(page.card.getRoute().specId, 'spec-loose-03');
});

test('open slices stay open over a visit to a goal and back and over a refresh, and are forgotten when the page is left', async t => {
  const world = createWorld();
  const page = await openOrchard(t, world);
  page.click('next-lanes-slice-head-sl-pears');
  page.click('next-lanes-slice-sl-pears-parked');
  page.click('next-lanes-goal-head-g-pear-1');
  await settle();
  page.card.back();
  await settle();
  assert.equal(must(page.root, 'next-lanes-slice-head-sl-pears').getAttribute('aria-expanded'), 'true', 'goal and back keeps it open');
  assert.equal(must(page.root, 'next-lanes-slice-sl-pears-parked').getAttribute('aria-expanded'), 'true', 'and its fold');
  world.version = 2; page.push(); await settle();
  assert.equal(must(page.root, 'next-lanes-slice-head-sl-pears').getAttribute('aria-expanded'), 'true', 'a refresh keeps it open');
  page.card.back();
  page.card.openLane(LANE_ID);
  await settle();
  assert.equal(must(page.root, 'next-lanes-slice-head-sl-pears').getAttribute('aria-expanded'), 'false', 'the page left, all closed');
});

test('a lane without slices, a reply without the fields, a refusal and a failure look exactly as today', async t => {
  const today = await openOrchard(t, createWorld(), { slices: false });
  const before = q(today.root, 'next-lanes-lane').outerHTML;
  assert.equal(drawn(today.root), 'sections');
  for (const mode of ['older service', 'refuse', 'fail']) {
    await t.test(mode, async t2 => {
      const world = createWorld();
      world.slicesMode = mode;
      const page = await openOrchard(t2, world);
      assert.equal(must(page.root, 'next-lanes-lane').outerHTML, before);
      assert.equal(world.count('slices'), 1);
      page.push(); await settle();
      assert.equal(world.count('slices'), 1, 'not asked again for the same pair');
    });
  }
  await t.test('no slices at all', async t2 => {
    const spec = orchard();
    spec.slices = [];
    for (const goal of spec.goals) goal.slice = null;
    const page = await openOrchard(t2, createWorld(spec));
    assert.equal(must(page.root, 'next-lanes-lane').outerHTML, before);
  });
});

test('detail first then slices, and slices first then detail, each draw the page once, with headings', async t => {
  for (const order of ['detail first', 'slices first']) {
    await t.test(order, async t2 => {
      const world = createWorld();
      world.slicesMode = 'hold'; world.holdDetail = true;
      const page = mount(t2, world);
      page.card.openLane(LANE_ID);
      await settle();
      assert.equal(world.count('slices'), 1, 'the slices read starts with the lane page');
      assert.equal(world.count('first'), 1, 'and so does its detail read');
      const detailDone = async () => { while (world.detailHeld.length) { world.detailHeld.shift()(); await settle(); } };
      if (order === 'detail first') { await detailDone(); world.held[0].resolve(world.held[0].reply); await settle(); }
      else { world.held[0].resolve(world.held[0].reply); await settle(); await detailDone(); }
      const ready = page.draws.filter(state => state !== 'loading');
      assert.ok(ready.length > 0, 'the page was drawn');
      assert.equal(ready.filter(state => state === 'headings').length, ready.length, `every drawn page has headings: ${page.draws.join(' ')}`);
    });
  }
});

test('the first draw waits at most two seconds after the detail; then the page draws as today and a late answer is applied once', async t => {
  const world = createWorld();
  world.slicesMode = 'hold';
  const page = mount(t, world);
  page.card.openLane(LANE_ID);
  await settle();
  assert.equal(drawn(page.root), 'loading', 'the detail is ready and the slices are out: the page waits');
  page.tick(1999); await settle();
  assert.equal(drawn(page.root), 'loading');
  page.tick(1); await settle();
  assert.equal(drawn(page.root), 'sections', 'after two seconds the page draws as today');
  const lateDraws = page.draws.length;
  world.held[0].resolve(world.held[0].reply); await settle();
  assert.equal(drawn(page.root), 'headings', 'the late answer for the current pair is applied');
  assert.deepEqual(page.draws.slice(lateDraws), ['headings'], 'once');
  assert.equal(world.count('slices'), 1);
});

test('a warm detail with no held answer waits; a held answer for the same pair does not', async t => {
  const world = createWorld();
  world.slicesMode = 'hold';
  const page = mount(t, world);
  void page.reads.requestMembers(LANE_ID); await settle();
  assert.equal(world.count('slices'), 1, 'the slices read starts with the detail read');
  page.tick(1000);
  page.card.openLane(LANE_ID); await settle();
  assert.equal(drawn(page.root), 'loading', 'the detail is held, the slices are not yet, within two seconds: wait');
  world.held[0].resolve(world.held[0].reply); await settle();
  assert.equal(drawn(page.root), 'headings');
  page.card.back(); page.card.openLane(LANE_ID);
  assert.equal(drawn(page.root), 'headings', 'a held answer of the same pair draws at once');
  assert.equal(world.count('slices'), 1);
});

test('every path into a lane page starts its slices read with its detail read', async t => {
  const paths = {
    'from the first page': page => page.click(`next-lanes-badge-${LANE_ID}`),
    'a lane link from a transcript': page => page.card.openLane(LANE_ID),
    'back to the lane from a goal opened by a link': async page => { page.card.openGoal(LANE_ID, 'g-apple-1'); await settle(); page.card.back(); },
  };
  for (const [name, path] of Object.entries(paths)) {
    await t.test(name, async t2 => {
      const world = createWorld();
      const page = mount(t2, world);
      const goalReads = world.calls.length;
      await path(page); await settle();
      assert.equal(world.count('slices'), 1, 'the slices read');
      assert.ok(world.calls.slice(goalReads).some(call => !call.options.withSlices && !call.options.goalId && !call.options.membersAfter), 'with the lane detail read');
      assert.equal(drawn(page.root), 'headings');
    });
  }
  await t.test('a restart of the open page on a new revision', async t2 => {
    const world = createWorld();
    const page = await openOrchard(t2, world);
    const details = world.count('first'), slices = world.count('slices');
    world.revision = REV_B; page.push(); await settle();
    assert.equal(world.count('first'), details + 1, 'the detail read again');
    assert.equal(world.count('slices'), slices + 1, 'and the slices with it');
  });
});

test('R8: a lane-level detail read made for the questions reads the slices with it, so the back from a goal opened by a link draws the headings at once', async t => {
  const world = createWorld();
  const page = mount(t, world);
  // Question placement asks for the lane's detail from anywhere, as questions.js does; no lane page is open.
  page.reads.requestMembers(LANE_ID);
  await settle();
  const slicesBefore = world.count('slices');
  page.card.openGoal(LANE_ID, 'g-apple-1');
  await settle();
  const goalReads = world.calls.filter(call => call.options.goalId).length;
  page.card.back();
  const first = drawn(page.root);
  await settle();
  assert.equal(first, 'headings', 'the first draw of the lane page after the back has its headings, with no Loading before it');
  assert.equal(drawn(page.root), 'headings');
  assert.equal(slicesBefore, 1, 'the slices read started with the lane-level detail read');
  assert.equal(world.count('slices'), 1, 'and nothing is asked again');
  assert.ok(goalReads > 0, 'the goal page made its own goal read');
  assert.equal(world.calls.filter(call => call.options.withSlices && call.options.goalId).length, 0, 'no slices read beside a goal read');
});

test('R8: the slices are read beside the lane-level members read only, once per pair, and not beside the one-member goals read', async t => {
  const world = createWorld();
  const page = mount(t, world);
  page.reads.requestGoals(LANE_ID);
  await settle();
  assert.equal(world.count('slices'), 0, 'the goals read alone asks for no slices');
  page.reads.requestMembers(LANE_ID);
  page.reads.requestMembers(LANE_ID);
  await settle();
  assert.equal(world.count('slices'), 1, 'one slices read for the pair');
  page.reads.retry(LANE_ID, 'members');
  await settle();
  assert.equal(world.count('slices'), 1, 'a restart of the members read on the same pair asks nothing again');
  world.revision = REV_B; page.push(); await settle();
  assert.equal(world.count('slices'), 2, 'a new pair reads them again');
});

test('after a disconnect and the reconnect snapshot the slices are read again and the page keeps its layout meanwhile', async t => {
  const world = createWorld();
  const page = await openOrchard(t, world);
  page.click('next-lanes-slice-head-sl-pears');
  world.slicesMode = 'hold';
  page.reads.disconnected?.();
  world.current = false; page.card.render();
  world.current = true; page.push(); await settle();
  assert.equal(world.count('slices'), 2, 'the reconnect snapshot reads the slices again');
  assert.equal(drawn(page.root), 'headings', 'the page keeps its layout while the read is out');
  assert.equal(must(page.root, 'next-lanes-slice-head-sl-pears').getAttribute('aria-expanded'), 'true');
  world.spec.goals.find(goal => goal.id === 'g-loose-1').slice = 'sl-pears';
  world.held[0].resolve(world.slicesReply()); await settle();
  assert.equal(text(page.root, 'next-lanes-slice-count-sl-pears'), '6 goals', 'the new answer replaces the layout');
});

test('a change-only refresh keeps the headings, and the new answer replaces them when it comes', async t => {
  const world = createWorld();
  const page = await openOrchard(t, world);
  world.slicesMode = 'hold';
  const from = page.draws.length;
  world.version = 2; page.push(); await settle();
  assert.equal(world.deltas, 1, 'the detail refresh was a change-only read answered with a delta');
  assert.equal(page.reads.getRead(LANE_ID, 'members').reply.lane.version, 2, 'and the merged detail is held');
  // The detail read shows its own loading line until the new pair's detail is held, as today; the slices add no wait, and
  // every page drawn meanwhile has its headings.
  const ready = page.draws.slice(from).filter(state => state !== 'loading');
  assert.ok(ready.length > 0);
  assert.equal(ready.filter(state => state === 'headings').length, ready.length, page.draws.slice(from).join(' '));
  assert.equal(drawn(page.root), 'headings', 'the new detail is drawn with the headings while the slices read is out');
  world.spec.goals.find(goal => goal.id === 'g-apple-2').slice = null;
  world.held[0].resolve(world.slicesReply()); await settle();
  assert.equal(text(page.root, 'next-lanes-slice-count-sl-apples'), '1 goal');
});

test('a goal that leaves the lane and comes back at a constant version is drawn among the goals in no slice', async t => {
  const world = createWorld();
  const page = await openOrchard(t, world);
  const pear = world.spec.goals.find(goal => goal.id === 'g-pear-1');
  world.spec.goals = world.spec.goals.filter(goal => goal !== pear);
  world.revision = REV_B; page.push(); await settle();
  // The service removed the link when the goal left; it comes back with no link and the pair returns to the first one.
  world.spec.goals.unshift({ ...pear, slice: null });
  world.revision = REV_A; page.push(); await settle();
  assert.equal(world.count('slices'), 3, 'each pair read again, also the earlier one');
  assert.deepEqual(goalIds(q(page.root, 'next-lanes-lane-group-working')), ['g-pear-1']);
  assert.equal(text(page.root, 'next-lanes-slice-count-sl-pears'), '4 goals');
});

test('a large lane: 13, 22 and 59 goals in three slices and one in none, 840 items, headings drawn within the deadline', async t => {
  const spec = { goals: [], slices: [['sl-c', 'Cedar'], ['sl-a', 'Alder'], ['sl-b', 'Birch']], looseDone: 0 };
  const letters = 'wmbqxdm';
  for (const [slice, n] of [['sl-c', 13], ['sl-a', 22], ['sl-b', 59]]) {
    for (let i = 0; i < n; i += 1) spec.goals.push({ id: `${slice}-g${String(i).padStart(2, '0')}`, letter: letters[i % letters.length], slice });
  }
  spec.goals.splice(30, 0, { id: 'g-lone', letter: 'm', slice: null });
  spec.extraItems = 840 - spec.goals.length;
  const world = createWorld(spec);
  assert.equal(world.members().length, 840);
  const started = process.hrtime.bigint();
  const page = await openOrchard(t, world, { timers: false });
  const elapsedMs = Number(process.hrtime.bigint() - started) / 1e6;
  t.diagnostic(`time from opening the lane to drawn headings: ${elapsedMs.toFixed(1)} ms against 2000 ms`);
  assert.ok(elapsedMs < 2000, `${elapsedMs} ms`);
  assert.equal(world.calls.filter(call => !call.options.withSlices).length, 27, '27 pages of 32 members');
  assert.deepEqual(heads(page.root), ['sl-c', 'sl-a', 'sl-b']);
  assert.deepEqual(['sl-c', 'sl-a', 'sl-b'].map(id => text(page.root, `next-lanes-slice-count-${id}`)), ['13 goals', '22 goals', '59 goals']);
  for (const id of ['sl-c', 'sl-a', 'sl-b']) page.click(`next-lanes-slice-head-${id}`);
  for (const id of ['sl-c', 'sl-a', 'sl-b']) for (const part of ['parked', 'finished']) if (q(page.root, `next-lanes-slice-${id}-${part}`)) page.click(`next-lanes-slice-${id}-${part}`);
  const ids = goalIds(q(page.root, 'next-lanes-lane'));
  assert.equal(ids.length, 95);
  assert.equal(new Set(ids).size, 95, 'no goal drawn twice');
  assert.equal(world.lane().goals.length, 8, 'the inventory previews eight goals');
  assert.equal(world.lane().goal_road, undefined, 'and has no road beyond 64 goals');
  assert.ok(world.goals().every(goal => goal.pos === undefined), 'nor positions');
  world.revision = REV_B; page.push(); await settle();
  assert.deepEqual(['sl-c', 'sl-a', 'sl-b'].map(id => text(page.root, `next-lanes-slice-count-${id}`)), ['13 goals', '22 goals', '59 goals'], 'the same after a restart');
  const after = goalIds(must(page.root, 'next-lanes-lane'));
  assert.equal(after.length, 95, 'every goal visible again after the restart, slices and folds still open');
  assert.equal(new Set(after).size, 95, 'none twice');
});

test('the page draws when the wait\'s timer fires, even when the clock still reads a millisecond before the deadline', async t => {
  const world = createWorld();
  world.slicesMode = 'hold';
  const page = mount(t, world);
  page.card.openLane(LANE_ID);
  await settle();
  assert.equal(drawn(page.root), 'loading');
  page.clockOnly(1999);
  page.timersOnly(2000); await settle();
  assert.equal(drawn(page.root), 'sections', 'the page draws as today and is not left on Loading lane');
});

test('focus stays on a slice heading after it opens or closes, and on a slice fold after it opens or closes', async t => {
  const page = await openOrchard(t);
  const head = 'next-lanes-slice-head-sl-pears';
  page.press(head);
  assert.equal(must(page.root, head).getAttribute('aria-expanded'), 'true');
  assert.equal(page.active(), head, 'opened: focus on the heading');
  for (const fold of ['next-lanes-slice-sl-pears-parked', 'next-lanes-slice-sl-pears-finished']) {
    page.press(fold);
    assert.equal(must(page.root, fold).getAttribute('aria-expanded'), 'true');
    assert.equal(page.active(), fold, `${fold} opened: focus on the fold`);
    page.press(fold);
    assert.equal(page.active(), fold, `${fold} closed: focus on the fold`);
  }
  page.press(head);
  assert.equal(must(page.root, head).getAttribute('aria-expanded'), 'false');
  assert.equal(page.active(), head, 'closed: focus on the heading');
});

test('a lane page opened while disconnected with its detail and slices held draws the held headings until the reconnect answer replaces them', async t => {
  const world = createWorld();
  const page = await openOrchard(t, world);
  page.card.back(); await settle();
  page.reads.disconnected?.();
  world.current = false; page.card.render();
  page.card.openLane(LANE_ID); await settle();
  assert.equal(drawn(page.root), 'headings', 'the held answer goes with the held detail');
  assert.equal(text(page.root, 'next-lanes-slice-count-sl-pears'), '5 goals');
  world.slicesMode = 'hold';
  const from = page.draws.length;
  world.current = true; page.push(); await settle();
  assert.equal(world.count('slices'), 2, 'the reconnect reads the slices again');
  world.spec.goals.find(goal => goal.id === 'g-loose-1').slice = 'sl-pears';
  world.held[0].resolve(world.slicesReply()); await settle();
  assert.equal(text(page.root, 'next-lanes-slice-count-sl-pears'), '6 goals', 'the reconnect answer replaces them');
  assert.ok(!page.draws.slice(from).includes('sections'), `no draw without headings in between: ${page.draws.slice(from).join(' ')}`);
});

test('a lane page opened while disconnected with its detail held and no slices answer draws as today and gains its headings on reconnect', async t => {
  const world = createWorld();
  world.slicesMode = 'hold';
  const page = mount(t, world);
  void page.reads.requestMembers(LANE_ID); await settle();
  assert.equal(world.count('slices'), 1, 'the slices read went out with the detail and is still out at the disconnect');
  page.reads.disconnected?.();
  world.current = false; page.card.render();
  page.card.openLane(LANE_ID); await settle();
  assert.equal(drawn(page.root), 'sections', 'nothing to wait for while disconnected');
  assert.equal(world.count('slices'), 1, 'nothing is asked on the lost connection');
  world.held[0].resolve(world.held[0].reply); await settle();
  assert.equal(drawn(page.root), 'sections', 'the answer of the lost connection is not taken');
  world.current = true; page.push(); await settle();
  assert.equal(world.count('slices'), 2, 'the reconnect reads the slices');
  assert.equal(drawn(page.root), 'sections');
  world.held[1].resolve(world.held[1].reply); await settle();
  assert.equal(drawn(page.root), 'headings', 'the reconnect answer brings the headings');
});

test('R1: a drawn page that gets a slices reply of a newer pair keeps its headings, and the next frame\'s read replaces them', async t => {
  const world = createWorld();
  const page = await openOrchard(t, world);
  world.slicesMode = 'hold';
  world.version = 2; page.push(); await settle();
  const from = page.draws.length;
  world.version = 3;
  world.spec.goals.find(goal => goal.id === 'g-apple-2').slice = null;
  world.held[0].resolve(world.slicesReply()); await settle(); // ahead of the page's inventory, which still says version 2
  assert.equal(text(page.root, 'next-lanes-slice-count-sl-apples'), '2 goals', 'the reply of another pair is not applied');
  assert.equal(drawn(page.root), 'headings', 'and the headings stay');
  page.push(); await settle();
  assert.equal(world.count('slices'), 3, 'the frame of version 3 reads again');
  world.held[1].resolve(world.slicesReply()); await settle();
  assert.equal(text(page.root, 'next-lanes-slice-count-sl-apples'), '1 goal', 'its answer replaces them');
  assert.ok(!page.draws.slice(from).includes('sections'), page.draws.slice(from).join(' '));
});

test('R1: a first draw that gets a slices reply of another pair waits its two seconds at most and draws as today', async t => {
  for (const [label, change] of [['newer', world => { world.version = 2; }], ['older', world => { world.version = 0; }]]) {
    await t.test(label, async t2 => {
      const world = createWorld();
      world.slicesMode = 'hold';
      const page = mount(t2, world);
      page.card.openLane(LANE_ID); await settle();
      const asked = world.version;
      change(world);
      const reply = world.slicesReply();
      world.version = asked;
      world.held[0].resolve(reply); await settle();
      assert.equal(drawn(page.root), 'loading', 'no answer yet: the first draw still waits');
      page.tick(2000); await settle();
      assert.equal(drawn(page.root), 'sections', 'then draws as today');
      page.push(); await settle();
      assert.equal(world.count('slices'), 1, 'nothing is asked twice for one pair');
    });
  }
});

test('R2: a goal that left and came back while one slices read was out is drawn in no slice until the answer decides', async t => {
  const world = createWorld();
  const page = await openOrchard(t, world);
  assert.equal(text(page.root, 'next-lanes-slice-count-sl-pears'), '5 goals');
  world.slicesMode = 'hold';
  const pear = world.spec.goals.find(goal => goal.id === 'g-pear-1');
  world.spec.goals = world.spec.goals.filter(goal => goal !== pear);
  world.revision = REV_B; page.push(); await settle();
  assert.equal(drawn(page.root), 'headings', 'B: the detail is complete, the slices read is held back');
  world.spec.goals.unshift(pear);
  world.revision = REV_A; page.push(); await settle();
  assert.equal(drawn(page.root), 'headings');
  assert.deepEqual(goalIds(must(page.root, 'next-lanes-lane-group-working')), ['g-pear-1'], 'A again before the answer: the returned goal is in no slice');
  assert.equal(text(page.root, 'next-lanes-slice-count-sl-pears'), '4 goals');
  world.held.at(-1).resolve(world.slicesReply()); await settle();
  assert.equal(text(page.root, 'next-lanes-slice-count-sl-pears'), '5 goals', 'then the answer decides');
  assert.equal(q(page.root, 'next-lanes-lane-group-working'), null);
});
