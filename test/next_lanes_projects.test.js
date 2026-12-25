'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { mountLanesCard, buildLanesViewModel } = require('../renderer/next/lanes');
const { normalizeWorkLanesInventory } = require('../pentacle-chat-core/src/services/workLanes.ts');
const { readableItemStage } = require('../pentacle-chat-core/src/services/webLaneStatus.ts');
const { readableAge, readableSentence, readableCardGoals, readableDots, readableHomeCounts, readableLaneWord, readableLeadGoals, readableStopWord } = require('../pentacle-chat-core/src/services/readableLanes.ts');
const { laneInputs } = require('../renderer/next/lanes_input');
const frame = require('./fixtures/lanes_input_frame.json');
const expected = require('./fixtures/lanes_input_expected.json');

const NOW = Date.parse('2026-12-15T06:00:00Z');
const GID = Object.fromEntries([['a', 'a'], ['b', 'b'], ['c', 'c'], ['d', 'd'], ['e', 'e'], ['f', 'f'], ['m', '1']].map(([name, hex]) => [name, `g_${hex.repeat(24)}`]));
const quiet = { subscribe: () => () => {}, getRead: () => ({ status: 'idle', reply: null }) };

function rig({ inventory = normalizeWorkLanesInventory(frame), reads = quiet, width, frames = false, questions, updates } = {}) {
  const dom = new JSDOM('<!doctype html><body><div id="root"></div></body>');
  const doc = dom.window.document, root = doc.getElementById('root');
  globalThis.window = dom.window;
  if (width) Object.defineProperty(root, 'clientWidth', { value: width });
  const queue = [];
  let clock = 0;
  if (frames) {
    dom.window.requestAnimationFrame = fn => queue.push(fn);
    Object.defineProperty(dom.window, 'performance', { value: { now: () => clock } });
  }
  const navigations = [];
  const control = mountLanesCard(root, { getState: () => ({ inventory }), reads, questions, updates, now: () => NOW, navigation: { onNavigate: route => navigations.push(route) } });
  const advance = ms => { clock += ms; const run = queue.splice(0); for (const fn of run) fn(clock); };
  return { dom, doc, root, control, navigations, advance, pending: () => queue.length };
}
const byId = (root, id) => root.querySelector(`[data-testid="${id}"]`);
const texts = (root, selector) => [...root.querySelectorAll(selector)].map(node => node.textContent);
const done = (...rigs) => { for (const item of rigs) { item.control.destroy(); item.dom.window.close(); } };

const feedOn = { getFeed: () => ({ read: async () => ({ type: 'work_lanes.updates.ok', rows: [], next: null, new_total: 0, head: 0 }), mark: async () => ({ type: 'work_lanes.updates.seen.ok', mark: 1 }) }), subscribe: () => () => {} };

test('root: the head counts as the phone does, then the map, then Working now and In progress; a project heads its lanes in stored order in the section of its busiest lane', () => {
  const { root, control, dom } = rig();
  const home = byId(root, 'next-lanes-home');
  assert.equal(byId(root, 'next-lanes-counts').textContent, '1 working · 2 in progress · 1 needs you · 3 quiet');
  assert.equal(root.querySelector('header').nextElementSibling.contains(home), true);
  assert.ok(home.firstElementChild.matches('[data-testid="next-lanes-map"]'), 'the map comes first');
  const sections = [...home.querySelectorAll(':scope > section')].map(section => section.dataset.testid.replace('next-lanes-group-', ''));
  assert.deepEqual(sections, ['working', 'moving'], 'only the busy classes are sections; quiet lanes fold');
  assert.deepEqual(texts(root, '.next-lanes-home-section > .next-lanes-label'), ['Working now · 1', 'In progress · 2']);
  assert.ok(byId(root, 'next-lanes-section-working-now').classList.contains('t-green'), 'Working now is green');
  const working = byId(root, 'next-lanes-group-working');
  const group = working.querySelector('[data-testid="next-lanes-project-p1"]');
  assert.ok(group, 'the project is in the section of its busiest lane');
  assert.deepEqual([...group.querySelectorAll('[data-testid^="next-lanes-card-"]')].map(card => card.dataset.laneId), ['wl-seat', 'wl-idle'], 'stored order');
  assert.equal(group.querySelector('.next-lanes-ptitle').textContent, 'Project One');
  assert.ok(byId(root, 'next-lanes-project-line-p1'), 'one line joins the project\'s lanes');
  assert.equal(byId(root, 'next-lanes-fold-quiet-rows'), null);
  assert.equal(byId(root, 'next-lanes-fold-row-wl-idle'), null, 'the project\'s quiet lane stays with its project');
  dom.window.close(); control.destroy();
});

test('root: the head counts leave out a zero in progress and zero needs you, and always say working and quiet', () => {
  const inventory = normalizeWorkLanesInventory(frame);
  const counts = readableHomeCounts(laneInputs(inventory.lanes, {}).map(input => input.cls));
  assert.deepEqual(counts, expected.counts);
  assert.equal(buildLanesViewModel({ inventory, now: NOW }).countsLine, `${counts.working} working · ${counts.moving} in progress · 1 needs you · ${counts.quiet} quiet`);
  const calm = normalizeWorkLanesInventory({ ...frame, lanes: frame.lanes.filter(lane => lane.lane_id === 'wl-parked' || lane.lane_id === 'wl-paused') });
  assert.equal(buildLanesViewModel({ inventory: calm, now: NOW }).countsLine, '0 working · 1 quiet');
});

test('root: with no projects there is no project group, every busy lane has a card and quiet and parked lanes are fold rows', () => {
  const plain = normalizeWorkLanesInventory({ ...frame, projects: [], lanes: frame.lanes.map(lane => ({ ...lane, project_id: null })) });
  const item = rig({ inventory: plain });
  assert.equal(item.root.querySelectorAll('[data-testid^="next-lanes-project-"]').length, 0);
  const cards = [...item.root.querySelectorAll('[data-testid^="next-lanes-card-"]')].map(card => card.dataset.laneId).sort();
  assert.deepEqual(cards, ['wl-noroad', 'wl-question', 'wl-seat']);
  assert.deepEqual(texts(item.root, '.next-lanes-fold .next-lanes-fold-text'), ['Quiet lanes', 'Parked lanes']);
  assert.deepEqual(texts(item.root, '.next-lanes-fold .next-lanes-fold-count'), ['3', '1']);
  byId(item.root, 'next-lanes-fold-quiet').click();
  assert.deepEqual([...item.root.querySelectorAll('[data-testid="next-lanes-fold-quiet-rows"] .next-lanes-fold-row')].map(row => row.dataset.laneId).sort(), ['wl-badroad', 'wl-idle', 'wl-paused']);
  done(item);
});

test('root: an empty connected inventory says No open lanes; a stale work index shows its banner', () => {
  const empty = rig({ inventory: normalizeWorkLanesInventory({ type: 'work_lanes.inventory', lanes: [], counts: { open: 0 } }) });
  assert.equal(byId(empty.root, 'next-lanes-empty').textContent, 'No open lanes');
  assert.equal(byId(empty.root, 'next-lanes-index-banner'), null);
  done(empty);
  const stale = rig({ inventory: normalizeWorkLanesInventory({ ...frame, work_index: { available: false, root_configured: true, snapshot_at: '2026-12-15T05:00:00Z' } }) });
  assert.equal(byId(stale.root, 'next-lanes-index-banner').textContent, 'DATA AS OF 2026-12-15T05:00:00Z');
  assert.equal(byId(stale.root, 'next-lanes-empty'), null);
  done(stale);
});

test('root: a lane card inside a project whose class differs from the project\'s writes its class word before its age', () => {
  const { root, control, dom } = rig();
  const idle = byId(root, 'next-lanes-card-wl-idle').querySelector('.next-lanes-age').textContent;
  const seat = byId(root, 'next-lanes-card-wl-seat').querySelector('.next-lanes-age').textContent;
  assert.match(idle, /^idle · /, 'the idle lane in a working project says idle');
  assert.doesNotMatch(seat, /^(working|in progress|idle)/, 'a lane in its project\'s class does not repeat it');
  dom.window.close(); control.destroy();
});

test('root: sections follow readableLaneSections: newest activity first, needs you on top, a project at its most recently active lane', () => {
  const { root, control, dom } = rig();
  assert.deepEqual(texts(root, '[data-testid="next-lanes-group-moving"] .next-lanes-card .next-lanes-row-title'), ['Needs you', 'No road']);
  assert.deepEqual(expected.sections.find(section => section.cls === 'moving').ids, ['wl-question', 'wl-noroad']);
  dom.window.close(); control.destroy();
});

test('root: a live update while the root is shown does not move a card that stays in its section; returning from a lane sorts afresh', () => {
  const first = normalizeWorkLanesInventory(frame);
  let inventory = first;
  const dom = new JSDOM('<!doctype html><body><div id="root"></div></body>');
  globalThis.window = dom.window;
  const root = dom.window.document.getElementById('root');
  const listeners = new Set();
  const reads = { subscribe: listener => { listeners.add(listener); return () => listeners.delete(listener); }, getRead: () => ({ status: 'idle', reply: null }) };
  const control = mountLanesCard(root, { getState: () => ({ inventory }), reads, now: () => NOW });
  const order = () => texts(root, '[data-testid="next-lanes-group-moving"] .next-lanes-card .next-lanes-row-title');
  assert.deepEqual(order(), ['Needs you', 'No road']);
  const newer = normalizeWorkLanesInventory({ ...frame, lanes: frame.lanes.map(lane => lane.lane_id === 'wl-noroad' ? { ...lane, progress_at: '2026-12-15T05:59:00Z' } : lane.lane_id === 'wl-question' ? { ...lane, questions: undefined, progress_at: '2026-12-15T05:10:00Z' } : lane) });
  inventory = newer;
  for (const listener of listeners) listener();
  assert.deepEqual(order(), ['Needs you', 'No road'], 'a live update keeps the order the card was drawn in');
  control.openLane('wl-seat');
  control.back();
  assert.equal(root.querySelector('[data-testid="next-lanes-home"]') !== null, true);
  control.destroy(); dom.window.close();
});

test('lane card: the badge arc is the lane\'s goals done, the line is the newest update or the lifecycle word, and the meter says goals done and hours left', () => {
  const lanes = [
    { lane_id: 'wl-meter', title: 'Meter lane', state: 'active', progress_at: '2026-12-15T05:57:00Z', goal_road: 'dwmbq', goals_total: 5, goal_classes: 'dwmbq-', goal_counts: [2, 1, 1, 1],
      goals: [
        { goal_id: GID.a, title: 'Shipped', rank: 1, pos: 0, state: 'done', done: 2, total: 2 },
        { goal_id: GID.b, title: 'Keep work owned', rank: 2, pos: 1, state: 'in_progress', done: 1, total: 4, moving: 0, blocked: 0, working: true, left_h: 6.2, eta_at: '2026-12-15T20:00:00Z' },
        { goal_id: GID.c, title: 'Separate waiting', rank: 3, pos: 2, state: 'in_progress', done: 0, total: 3, moving: 1, blocked: 0, working: false, left_h: null },
        { goal_id: GID.d, title: 'Stuck', rank: 4, pos: 3, state: 'in_progress', done: 0, total: 2, moving: 0, blocked: 1, working: false },
        { goal_id: GID.e, title: 'Later', rank: 5, pos: 4, state: 'not_started', done: 0, total: 0 }],
      latest_update: { seq: 7, update_id: 'u-7', lane_id: 'wl-meter', lane_title: 'Meter lane', goal_id: GID.b, goal_title: 'Keep work owned', spec_id: null, until: null, kind: 'item_done', text: 'Release items keep an owner', ts: '2026-12-15T05:50:00Z', seen_mark: null },
      members: [], members_total: 0, open_estimate_h: { p25: 40, median: 51.2, p75: 70 }, estimate_complete: false },
    { lane_id: 'wl-plain', title: 'Plain lane', state: 'paused', progress_at: '2026-12-14T05:00:00Z', goals: [], goals_total: 0, goal_road: '', goal_classes: '-', goal_counts: [0, 0, 0, 0] },
  ];
  const inventory = normalizeWorkLanesInventory({ type: 'work_lanes.inventory', counts: { open: 2 }, lanes });
  const item = rig({ inventory });
  const card = byId(item.root, 'next-lanes-card-wl-meter');
  assert.equal(byId(item.root, 'next-lanes-line-wl-meter').textContent, 'Release items keep an owner');
  assert.equal(byId(item.root, 'next-lanes-meter-wl-meter-label').textContent, '1/5 goals · ~51h+ left');
  assert.ok(byId(item.root, 'next-lanes-meter-wl-meter-bar-done'));
  assert.ok(byId(item.root, 'next-lanes-meter-wl-meter-bar-moving'));
  assert.ok(byId(item.root, 'next-lanes-meter-wl-meter-bar-blocked'), 'a blocked goal is a hatched stretch');
  assert.equal(byId(item.root, 'next-lanes-meter-wl-meter-bar-moving').style.width, '40%');
  const arc = byId(item.root, 'next-lanes-badge-wl-meter-arc');
  assert.equal(arc.getAttribute('stroke-dasharray').split(' ')[0], String(0.2 * 2 * Math.PI * 46));
  assert.equal(card.querySelectorAll('[data-testid^="next-lanes-goal-line-"]').length, 0, 'no lead goals without the updates feed');
  assert.equal(card.querySelector('.next-lanes-qm'), null);
  done(item);
  const fed = (() => {
    const dom = new JSDOM('<!doctype html><body><div id="root"></div></body>');
    globalThis.window = dom.window;
    const root = dom.window.document.getElementById('root');
    const control = mountLanesCard(root, { getState: () => ({ inventory }), reads: quiet, now: () => Date.parse('2026-12-15T12:00:00Z'), updates: feedOn });
    return { dom, root, control };
  })();
  const line = id => byId(fed.root, `next-lanes-goal-line-wl-meter-${id}`);
  assert.deepEqual([line(GID.b).querySelector('.gl').textContent, line(GID.b).querySelector('.gm').textContent], ['Keep work owned', '~6h · Today']);
  assert.deepEqual([line(GID.c).querySelector('.gl').textContent, line(GID.c).querySelector('.gm').textContent], ['Separate waiting', 'no estimate']);
  assert.equal(line(GID.d), null, 'two lead goals at most');
  assert.ok(line(GID.b).querySelector('.next-lanes-im.k-working.halo'), 'a working goal\'s mark has a halo');
  assert.equal(buildLanesViewModel({ inventory, now: NOW }).cards.get('wl-plain').line, 'Paused', 'without an update the line is the lifecycle word');
  assert.equal(byId(fed.root, 'next-lanes-card-wl-plain'), null, 'a paused lane is a fold row');
  done(fed);
});

test('lane card: a blocked lead goal says blocked, and a lane that needs you shows only the question mark by its name', () => {
  const blocked = normalizeWorkLanesInventory({ type: 'work_lanes.inventory', counts: { open: 1 }, lanes: [{ lane_id: 'wl-b', title: 'Blocked lane', state: 'active', goal_road: 'bm', goal_classes: 'bm-', goal_counts: [1, 1, 0, 0], goals: [
    { goal_id: GID.b, title: 'Stuck', rank: 1, state: 'in_progress', done: 1, total: 4, moving: 0, blocked: 2, working: false, pos: 0, left_h: 3 },
    { goal_id: GID.m, title: 'Going', rank: 2, state: 'in_progress', done: 0, total: 2, moving: 1, blocked: 0, working: false, pos: 1 }], goals_total: 2 }] });
  const model = buildLanesViewModel({ inventory: blocked, now: NOW, feed: true });
  assert.deepEqual(model.cards.get('wl-b').lead.map(line => [line.title, line.blocked, line.mark]), [['Stuck', true, 'blocked'], ['Going', false, 'in_progress']]);
  const asking = rig();
  const card = byId(asking.root, 'next-lanes-card-wl-question');
  assert.ok(card.querySelector('.next-lanes-qm'), 'a question mark');
  assert.equal(card.querySelector('.next-lanes-waiting'), null, 'no words beside it');
  assert.ok(card.querySelector('.next-lanes-row-title').compareDocumentPosition(card.querySelector('.next-lanes-qm')) & 4, 'the mark follows the name');
  done(asking);
});

test('home makes no detail request: lane cards read the inventory alone', () => {
  const requests = [];
  const reads = { subscribe: () => () => {}, getRead: () => ({ status: 'idle', reply: null }),
    requestGoals: id => requests.push(['goals', id]), requestMembers: id => requests.push(['members', id]), requestGoal: id => requests.push(['goal', id]) };
  const item = rig({ reads });
  item.control.render();
  assert.deepEqual(requests, []);
  assert.equal(item.root.querySelector('[data-goals-read-needed]'), null);
  done(item);
});

test('+N: a quiet lane it counts opens Quiet lanes, and the list scrolls to the top-most of the fold and the counted cards', () => {
  const item = rig();
  const scrolls = [];
  item.dom.window.HTMLElement.prototype.scrollTo = function (options) { scrolls.push({ ...options, testid: this.className }); };
  item.control.showLanes(['wl-paused', 'wl-noroad']);
  assert.equal(byId(item.root, 'next-lanes-fold-quiet').getAttribute('aria-expanded'), 'true');
  assert.ok(byId(item.root, 'next-lanes-fold-row-wl-paused'));
  assert.equal(scrolls.length, 1);
  assert.equal(scrolls[0].behavior, 'auto', 'no animation frames here, so motion is reduced');
  done(item);
});

const roadLane = (extra = {}) => ({ lane_id: 'wl-road', title: 'Road lane', state: 'active', activity: 'working', progress_at: '2026-12-15T05:50:00Z', project_id: 'p9',
  goal_road: 'wmbqqd', goal_classes: 'wmbqqd-', goal_counts: [2, 1, 2, 1], goals: [
    { goal_id: GID.a, title: 'Working goal', rank: 1, pos: 0, state: 'in_progress', done: 1, total: 4, moving: 0, blocked: 0, working: true },
    { goal_id: GID.b, title: 'Moving goal', rank: 2, pos: 1, state: 'in_progress', done: 0, total: 3, moving: 1, blocked: 0, working: false },
    { goal_id: GID.c, title: 'Blocked goal', rank: 3, pos: 2, state: 'in_progress', done: 0, total: 4, moving: 0, blocked: 2, working: false },
    { goal_id: GID.d, title: 'Next goal', rank: 4, pos: 3, state: 'not_started', done: 0, total: 0, moving: 0, blocked: 0, working: false },
    { goal_id: GID.e, title: 'Later goal', rank: 5, pos: 4, state: 'not_started', done: 0, total: 2, moving: 0, blocked: 0, working: false },
    { goal_id: GID.f, title: 'Done goal', rank: 6, pos: 5, state: 'done', done: 2, total: 2, moving: 0, blocked: 0, working: false }], goals_total: 6, ...extra });
const roadInventory = extra => normalizeWorkLanesInventory({ type: 'work_lanes.inventory', counts: { open: 1 }, projects: [{ project_id: 'p9', title: 'Nine', icon: 'pentacle', version: 1, lanes: ['wl-road'] }], lanes: [roadLane(extra)] });

test('project mark: a project whose symbol this build does not know keeps its group and draws the fallback, never letters', () => {
  const inventory = normalizeWorkLanesInventory({ type: 'work_lanes.inventory', counts: { open: 1 }, lanes: [roadLane()],
    projects: [{ project_id: 'p9', title: 'Nine', icon: 'newer-than-this-build', version: 1, lanes: ['wl-road'] }] });
  const item = rig({ inventory });
  assert.equal(item.root.querySelector('.next-lanes-ptitle').textContent, 'Nine');
  const heading = byId(item.root, 'next-lanes-project-mark-p9');
  assert.equal(heading.querySelector('.gly').dataset.icon, 'unknown');
  const marks = [...item.root.querySelectorAll('.next-lanes-mk, .next-lanes-pmark, .next-lanes-badge .gly, .next-lanes-qring')];
  assert.ok(marks.length >= 3, 'the map, the heading and the card draw marks');
  for (const node of marks) {
    assert.equal(node.textContent, '');
    assert.ok(node.querySelector('svg'));
  }
  assert.equal(item.root.querySelector('.monogram'), null);
  done(item);
});

const heldRoad = (goals = roadLane().goals, members = []) => {
  const reply = { type: 'work_lanes.show.ok', lane: { lane_id: 'wl-road' }, projection: { lane_id: 'wl-road', goals, members, members_total: members.length, goal_classes: 'wmbqqd-', goal_road: 'wmbqqd', goal_counts: [2, 1, 2, 1] }, members, members_total: members.length, detail_revision: 'rev' };
  return { subscribe: () => () => {}, getRead: () => ({ status: 'held', reply }), requestMembers() {} };
};

test('lane page: it waits for the lane read, then every open goal is the phone\'s goal row: its mark, title, age, newest line and a bar of done over total; the head badge is 34', () => {
  const waiting = rig({ inventory: roadInventory() });
  waiting.control.openLane('wl-road');
  assert.equal(byId(waiting.root, 'next-lanes-lane-loading').getAttribute('aria-label'), 'Loading lane');
  assert.equal(waiting.root.querySelector('.next-lanes-goalrow'), null, 'no goal row before the lane read');
  done(waiting);
  const goals = roadLane().goals.map(goal => goal.goal_id === GID.a ? { ...goal, progress_at: '2026-12-15T05:00:00Z', summary_line: 'Writing the parser' } : goal);
  const item = rig({ inventory: roadInventory(), reads: heldRoad(goals) });
  item.control.openLane('wl-road');
  const row = byId(item.root, `next-lanes-goal-head-${GID.a}`);
  assert.equal(row.dataset.lanesAction, 'open-goal');
  assert.ok(row.querySelector(`[data-testid="next-lanes-goal-mark-${GID.a}-working"]`));
  assert.equal(row.querySelector('.next-lanes-goalrow-title').textContent, 'Working goal');
  assert.equal(row.querySelector('.next-lanes-goalrow-age').textContent, readableAge('2026-12-15T05:00:00Z', NOW));
  assert.equal(byId(item.root, `next-lanes-goal-line-${GID.a}`).textContent, 'Writing the parser');
  assert.equal(byId(item.root, `next-lanes-goal-meter-${GID.a}-label`).querySelector('b').textContent, '1/4');
  assert.equal(byId(item.root, `next-lanes-goal-meter-${GID.d}-empty`).textContent, 'no items yet');
  assert.equal(byId(item.root, 'next-lanes-hero-badge').style.width, '34px');
  done(item);
});

test('goal page: an item is the phone\'s ItemRow: title, age on the right, and one sentence that is yellow when it is blocked', () => {
  const members = [
    { spec_id: 'spec_w', title: 'Working item', goal_id: GID.a, status: 'in_progress', lead_seat: 'seat-1', progress_at: '2026-12-15T04:00:00Z', status_line: 'Writing the tests' },
    { spec_id: 'spec_b', title: 'Blocked item', goal_id: GID.a, status: 'blocked', blocked_line: 'the review', progress_at: '2026-12-15T05:30:00Z' },
  ];
  const item = rig({ inventory: roadInventory(), reads: heldRoad(roadLane().goals, members) });
  item.control.openGoal('wl-road', GID.a, 'Working goal');
  for (const member of members) {
    const row = byId(item.root, `next-lanes-spec-row-${member.spec_id}`);
    assert.ok(row, `${member.spec_id} is a row`);
    assert.equal(row.querySelector('.next-lanes-itemrow-title').textContent, member.title);
    assert.equal(byId(item.root, `next-lanes-spec-right-${member.spec_id}`).textContent, readableAge(member.progress_at, NOW), `${member.spec_id} age`);
    const blocked = member.status === 'blocked';
    const line = row.querySelector('.next-lanes-itemrow-line');
    assert.equal(line.textContent, blocked ? member.status_line || readableSentence(member) : readableSentence(member), `${member.spec_id} sentence`);
    assert.equal(line.classList.contains('attention'), blocked, `${member.spec_id} yellow`);
  }
  done(item);
});

test('lane page: open goals group as Working now, In progress, Blocked and Up next with counts; finished goals fold into Finished', () => {
  const item = rig({ inventory: roadInventory(), reads: heldRoad() });
  item.control.openLane('wl-road');
  const groups = [...item.root.querySelectorAll('[data-testid^="next-lanes-lane-group-"]')].map(node => [
    node.querySelector('.next-lanes-label').textContent, [...node.querySelectorAll('.next-lanes-goalrow')].map(row => row.dataset.goalId)]);
  assert.deepEqual(groups, [['Working now · 1', [GID.a]], ['In progress · 1', [GID.b]], ['Blocked · 1', [GID.c]], ['Up next · 2', [GID.d, GID.e]]]);
  assert.ok(byId(item.root, 'next-lanes-section-working-now').classList.contains('t-green'));
  assert.ok(byId(item.root, 'next-lanes-section-blocked').classList.contains('t-yellow'));
  const fold = byId(item.root, 'next-lanes-fold-finished-goals');
  assert.equal(fold.querySelector('.next-lanes-fold-count').textContent, '1');
  assert.equal(byId(item.root, `next-lanes-fold-finished-goals-row-${GID.f}`), null);
  fold.click();
  assert.equal(byId(item.root, `next-lanes-fold-finished-goals-row-${GID.f}`).querySelector('.next-lanes-fold-title').textContent, 'Done goal');
  done(item);
});

test('lane page: a parked goal leaves its group for the Parked fold, which says parked and its date', () => {
  const goals = roadLane().goals.map(goal => goal.goal_id === GID.e ? { ...goal, parked_at: '2026-12-01' } : goal);
  const item = rig({ inventory: roadInventory(), reads: heldRoad(goals) });
  item.control.openLane('wl-road');
  assert.deepEqual([...byId(item.root, 'next-lanes-lane-group-queued').querySelectorAll('.next-lanes-goalrow')].map(row => row.dataset.goalId), [GID.d]);
  const fold = byId(item.root, 'next-lanes-fold-parked-goals');
  assert.equal(fold.querySelector('.next-lanes-fold-text').textContent, 'Parked');
  assert.equal(fold.querySelector('.next-lanes-fold-count').textContent, '1');
  fold.click();
  const row = byId(item.root, `next-lanes-fold-parked-goals-row-${GID.e}`);
  assert.equal(row.querySelector('.next-lanes-fold-when').textContent, 'parked 2026-12-01');
  row.click();
  assert.equal(item.control.getRoute().level, 'goal');
  assert.equal(item.control.getRoute().goalId, GID.e);
  done(item);
});

test('lane page: the lead line is a parked lane\'s reason, else its newest update, else its lifecycle word', () => {
  const parkedItem = rig({ inventory: roadInventory({ parked: { at: '2026-12-01', reason: 'Waiting for the vendor to answer' } }), reads: heldRoad() });
  parkedItem.control.openLane('wl-road');
  assert.equal(byId(parkedItem.root, 'next-lanes-lane-lead').textContent, 'Waiting for the vendor to answer');
  done(parkedItem);
  const plain = rig({ inventory: roadInventory(), reads: heldRoad() });
  plain.control.openLane('wl-road');
  assert.equal(byId(plain.root, 'next-lanes-lane-lead').textContent, 'In progress');
  done(plain);
});

test('lane page: the head\'s second line is the project\'s title, the lane\'s state word, the lane\'s word and its age', () => {
  const item = rig({ inventory: roadInventory() });
  item.control.openLane('wl-road');
  const input = laneInputs(roadInventory().lanes, {})[0];
  const word = readableLaneWord(input.lane);
  assert.equal(byId(item.root, 'next-lanes-crumb').textContent, ['Nine', 'In progress', word, '10m ago'].filter(Boolean).join(' · '));
  assert.equal(item.root.querySelector('.next-lanes-hero-title').textContent, 'Road lane');
  done(item);
  const plain = rig();
  plain.control.openLane('wl-noroad');
  assert.equal(byId(plain.root, 'next-lanes-crumb').textContent.startsWith('Project'), false, 'a lane with no project has no project in its line');
  done(plain);
});

test('layout: the map is as wide as the window under 440 and 440 above, inside a card of 480', () => {
  for (const [width, map] of [[375, 375], [440, 440], [480, 440]]) {
    const item = rig({ width });
    assert.equal(byId(item.root, 'next-lanes-map').style.width, `${map}px`, `${width}`);
    done(item);
  }
});

test('layout: the map is as wide as the room the list has, so a classic scrollbar never narrows the list below the map', () => {
  const dom = new JSDOM('<!doctype html><body><div id="root"></div></body>');
  globalThis.window = dom.window;
  Object.defineProperty(dom.window.HTMLElement.prototype, 'clientWidth', { configurable: true,
    get() { return this.classList.contains('next-lanes-scroll') ? 425 : 480; } });
  const root = dom.window.document.getElementById('root');
  const control = mountLanesCard(root, { getState: () => ({ inventory: normalizeWorkLanesInventory(frame) }), reads: quiet, now: () => NOW });
  assert.equal(byId(root, 'next-lanes-map').style.width, '425px');
  control.openLane('wl-seat');
  control.back();
  assert.equal(byId(root, 'next-lanes-map').style.width, '425px', 'a later page keeps it');
  control.destroy(); dom.window.close();
});

test('motion: opening a level runs the push for 430 ms from the pressed point, a second press settles the first, and exactly one screen is left', () => {
  const item = rig({ frames: true });
  item.control.openLane('wl-seat');
  const stack = item.root.querySelector('[data-testid="next-lanes-stack"]');
  assert.ok(stack); assert.equal(stack.dataset.motion, 'push'); assert.equal(stack.dataset.ms, '430');
  item.control.openGoal('wl-seat', 'g_000000000000000000000000', 'Goal 0');
  assert.equal(item.root.querySelectorAll('[data-testid="next-lanes-stack"]').length, 1, 'the first transition was settled');
  item.advance(500);
  assert.equal(item.root.querySelector('[data-testid="next-lanes-stack"]'), null);
  assert.equal(item.root.querySelectorAll('.next-lanes-scroll').length, 1, 'one screen at the end');
  item.control.back();
  assert.equal(item.root.querySelector('[data-testid="next-lanes-stack"]').dataset.motion, 'pop');
  assert.equal(item.root.querySelector('[data-testid="next-lanes-stack"]').dataset.ms, '340');
  done(item);
});

test('motion: a live update during a transition waits and is drawn once it ends, so the screens being moved are not replaced', () => {
  const listeners = new Set();
  const reads = { subscribe: listener => { listeners.add(listener); return () => listeners.delete(listener); }, getRead: () => ({ status: 'idle', reply: null }) };
  const item = rig({ frames: true, reads });
  item.control.openLane('wl-seat');
  const stack = item.root.querySelector('[data-testid="next-lanes-stack"]');
  assert.ok(stack);
  for (const listener of listeners) listener();
  assert.equal(item.root.querySelector('[data-testid="next-lanes-stack"]'), stack, 'the transition keeps its screens');
  item.advance(500);
  assert.equal(item.root.querySelector('[data-testid="next-lanes-stack"]'), null);
  assert.equal(item.root.querySelectorAll('.next-lanes-scroll').length, 1);
  assert.equal(item.root.querySelector('.next-lanes-scroll').dataset.level, 'lane');
  done(item);
});

test('motion: with reduced motion or no frames the screen is replaced at once and nothing is animated', () => {
  const item = rig();
  item.control.openLane('wl-seat');
  assert.equal(item.root.querySelector('[data-testid="next-lanes-stack"]'), null);
  assert.equal(item.root.querySelectorAll('.next-lanes-scroll').length, 1);
  done(item);
  const reduce = rig({ frames: true });
  reduce.dom.window.matchMedia = () => ({ matches: true });
  reduce.control.openLane('wl-seat');
  assert.equal(reduce.root.querySelector('[data-testid="next-lanes-stack"]'), null);
  assert.equal(reduce.pending(), 0, 'no frame is asked for');
  done(reduce);
});

test('motion: returning to a screen restores its scroll position', () => {
  const item = rig();
  item.control.openLane('wl-seat');
  const body = item.root.querySelector('.next-lanes-scroll');
  body.scrollTop = 120;
  item.control.back();
  item.control.openLane('wl-seat');
  assert.equal(item.root.querySelector('.next-lanes-scroll').scrollTop, 120);
  done(item);
});

test('motion: only a link, dot, road, goal or item being worked on right now moves outside a transition', () => {
  const css = require('node:fs').readFileSync(require('node:path').join(__dirname, '..', 'renderer', 'next', 'style.css'), 'utf8');
  const block = css.slice(css.indexOf('.next-lanes-map'));
  const moving = [...block.matchAll(/([^{}]+)\{[^}]*animation:(?!none)[^}]*\}/g)].map(match => match[1].trim());
  assert.ok(moving.length > 0);
  for (const selector of moving) assert.match(selector, /live|working|\.cur|\.on|lamp|sat\.busy|\.s-now|\.link|dash|pip|trail|nr|cluster|mk/, `${selector} moves only while work is live`);
});

test('motion: a pressed lane card\'s mark and a pressed goal row\'s mark fly to the head of the page they open; an item has no flight (D52)', () => {
  const members = [{ spec_id: 'spec_w', title: 'Working item', goal_id: GID.a, status: 'in_progress', lead_seat: 'seat-1', progress_at: '2026-12-15T04:00:00Z' }];
  const item = rig({ frames: true, inventory: roadInventory(), reads: heldRoad(roadLane().goals, members) });
  const press = node => node.dispatchEvent(new item.dom.window.MouseEvent('click', { bubbles: true }));
  const flyer = () => item.doc.querySelector('[data-testid="next-lanes-flying-mark"]');
  press(item.root.querySelector('.next-lanes-card'));
  assert.equal(item.control.getRoute().level, 'lane');
  assert.ok(flyer(), 'the lane card\'s mark flies');
  item.advance(600);
  assert.equal(flyer(), null);
  press(byId(item.root, `next-lanes-goal-head-${GID.a}`));
  assert.equal(item.control.getRoute().level, 'goal');
  assert.ok(flyer(), 'the goal row\'s mark flies');
  item.advance(600);
  press(byId(item.root, 'next-lanes-spec-row-spec_w'));
  assert.equal(item.control.getRoute().level, 'spec');
  assert.equal(flyer(), null, 'an item has no flight');
  done(item);
});

test('lane page: the body runs lead, ownership, bar, counts, questions, tile, goals by state, then the folds, as on the phone (D39)', () => {
  // Every optional part is present, so the order of all of them is checked (F17).
  const line = { seq: 3, update_id: 'u-road', lane_id: 'wl-road', lane_title: 'Road lane', goal_id: null, goal_title: null, spec_id: null, until: null, kind: 'item_done', text: 'Road line', ts: '2026-12-15T05:50:00Z', seen_mark: null };
  const inventory = roadInventory({ accountable_thread_id: `thr-${'0'.repeat(32)}`, executor: null, latest_update: line, updates_new: 1 });
  const questions = {
    getSnapshot: () => ({ byLane: { 'wl-road': [{ question_id: 'q-road', title: 'Synthetic road question' }] } }),
    mountCards: host => { host.dataset.testid = 'fixture-question-cards'; return () => {}; },
  };
  const item = rig({ inventory, reads: heldRoad(), questions, updates: feedOn });
  item.control.openLane('wl-road');
  const page = byId(item.root, 'next-lanes-lane');
  assert.ok(page, 'the lane page is drawn');
  const order = [...page.children].map(node => node.dataset.testid || node.className)
    .map(name => name.replace(/^next-lanes-lane-group-.*/, 'group')).filter((name, index, all) => name !== 'group' || all[index - 1] !== 'group');
  assert.deepEqual(order, ['next-lanes-lane-lead', 'next-lanes-lane-ownership', 'next-lanes-lane-meter', 'next-lanes-lane-counts', 'fixture-question-cards', 'updates-tile-wl-road', 'group', 'next-lanes-folds']);
  done(item);
});

test('F6: pressing a +N that counts only projects opens Quiet lanes and scrolls to their lanes (D17)', () => {
  const at = '2026-12-15T05:00:00Z';
  const busy = [0, 1, 2].map(i => ({ lane_id: `wl-busy-${i}`, title: `Busy lane ${i}`, state: 'active', activity: 'working', progress_at: at, goals: [], goals_total: 0 }));
  const projects = Array.from({ length: 8 }, (_, i) => ({ project_id: `p${i}`, title: `Starling garden ${i}`, icon: 'pentacle', version: 1, lanes: [`wl-p${i}-a`, `wl-p${i}-b`] }));
  const quiet = projects.flatMap(project => project.lanes.map(laneId => ({ lane_id: laneId, title: `Lane ${laneId}`, state: 'active', activity: 'idle', progress_at: at, project_id: project.project_id, goals: [], goals_total: 0 })));
  const inventory = normalizeWorkLanesInventory({ type: 'work_lanes.inventory', counts: { open: busy.length + quiet.length }, projects, lanes: [...busy, ...quiet] });
  const item = rig({ inventory, width: 375 });
  const scrolls = [];
  item.dom.window.HTMLElement.prototype.scrollTo = function (options) { scrolls.push(options); };
  const chip = item.root.querySelector('[data-more]');
  assert.ok(chip, 'the map has a +N');
  const counted = chip.dataset.more.split(' ');
  assert.ok(counted.length && counted.every(id => projects.some(project => project.project_id === id)), `this +N counts only projects: ${counted.join(' ')}`);
  chip.dispatchEvent(new item.dom.window.MouseEvent('click', { bubbles: true }));
  assert.equal(byId(item.root, 'next-lanes-fold-quiet')?.getAttribute('aria-expanded'), 'true', 'Quiet lanes opens');
  for (const id of counted) for (const laneId of projects.find(project => project.project_id === id).lanes) assert.ok(byId(item.root, `next-lanes-fold-row-${laneId}`), `${laneId} is shown`);
  assert.equal(scrolls.length, 1, 'and the list scrolls to them');
  done(item);
});

// The name a screen reader gives a control, by the accessible-name steps these controls use: hidden parts say nothing,
// an aria-label replaces its element's content, an img is its label, anything else is its children's names in order.
function spokenName(node, top = true) {
  if (node.nodeType === 3) return node.textContent;
  if (node.nodeType !== 1 || node.getAttribute('aria-hidden') === 'true') return '';
  const label = node.getAttribute('aria-label');
  if (label && (top || node.getAttribute('role') === 'img')) return label;
  if (!top && node.getAttribute('role') === 'img') return '';
  return [...node.childNodes].map(child => spokenName(child, false)).filter(Boolean).join(' ').replace(/\s+/g, ' ').trim();
}

test('F8: where the needs-you mark is drawn, the map place says Needs you and the lane card and folded row say Needs your answer', () => {
  const at = '2026-12-15T05:30:00Z';
  const asking = { spec_id: 'spec-ask', goal_id: null, title: 'Synthetic asking item', status: 'in_progress', open_questions: { count: 1 } };
  const lanes = [
    { lane_id: 'wl-ask', title: 'Asking lane', state: 'active', activity: 'working', progress_at: at, goals: [], goals_total: 0, members: [asking], members_total: 1 },
    { lane_id: 'wl-calm', title: 'Calm lane', state: 'active', activity: 'working', progress_at: at, goals: [], goals_total: 0 },
    { lane_id: 'wl-asleep', title: 'Asleep lane', state: 'active', activity: 'idle', progress_at: at, goals: [], goals_total: 0, members: [asking], members_total: 1 },
    { lane_id: 'wl-pa', title: 'Project lane a', state: 'active', activity: 'working', progress_at: at, project_id: 'p-ask', goals: [], goals_total: 0, members: [asking], members_total: 1 },
    { lane_id: 'wl-pb', title: 'Project lane b', state: 'active', activity: 'working', progress_at: at, project_id: 'p-ask', goals: [], goals_total: 0 },
  ];
  const projects = [{ project_id: 'p-ask', title: 'Asking project', icon: 'pentacle', version: 1, lanes: ['wl-pa', 'wl-pb'] }];
  const inventory = normalizeWorkLanesInventory({ type: 'work_lanes.inventory', counts: { open: lanes.length }, projects, lanes });
  const item = rig({ inventory, width: 440 });
  const place = byId(item.root, 'next-lanes-map-lane-wl-ask');
  assert.ok(place.querySelector('.next-lanes-q'), 'the map draws the mark on the asking lane');
  assert.equal(spokenName(place), 'Asking lane, 30m ago, Needs you');
  assert.equal(spokenName(byId(item.root, 'next-lanes-map-lane-wl-calm')), 'Calm lane, 30m ago', 'a lane without the mark says nothing of it');
  const project = byId(item.root, 'next-lanes-map-project-p-ask');
  assert.ok(project.querySelector('.next-lanes-q'), 'the map draws the mark on the asking project');
  assert.equal(spokenName(project), 'Asking project, project, 2 lanes, Needs you');
  const card = byId(item.root, 'next-lanes-card-wl-ask').querySelector('button');
  assert.ok(card.querySelector('.next-lanes-qm'), 'the card draws the mark');
  assert.match(spokenName(card), /\bAsking lane Needs your answer\b/);
  assert.doesNotMatch(spokenName(byId(item.root, 'next-lanes-card-wl-calm').querySelector('button')), /Needs/);
  byId(item.root, 'next-lanes-fold-quiet').dispatchEvent(new item.dom.window.MouseEvent('click', { bubbles: true }));
  const row = byId(item.root, 'next-lanes-fold-row-wl-asleep');
  assert.ok(row.querySelector('.next-lanes-qm'), 'the folded row draws the mark');
  assert.match(spokenName(row), /\bAsleep lane Needs your answer\b/);
  done(item);
});
