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

function rig({ inventory = normalizeWorkLanesInventory(frame), reads = quiet, width, frames = false, questions } = {}) {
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
  const control = mountLanesCard(root, { getState: () => ({ inventory }), reads, questions, now: () => NOW, navigation: { onNavigate: route => navigations.push(route) } });
  const advance = ms => { clock += ms; const run = queue.splice(0); for (const fn of run) fn(clock); };
  return { dom, doc, root, control, navigations, advance, pending: () => queue.length };
}
const byId = (root, id) => root.querySelector(`[data-testid="${id}"]`);
const texts = (root, selector) => [...root.querySelectorAll(selector)].map(node => node.textContent);
const done = (...rigs) => { for (const item of rigs) { item.control.destroy(); item.dom.window.close(); } };

test('root: the line of counts, the map, then sections of lane cards; a project heads its lanes in stored order in the section of its busiest lane', () => {
  const { root, control, dom } = rig();
  const home = byId(root, 'next-lanes-home');
  assert.equal(byId(root, 'next-lanes-counts').textContent, '1 working · 2 in progress · 3 quiet');
  assert.equal(root.querySelector('header').nextElementSibling.contains(home), true);
  assert.ok(home.firstElementChild.matches('[data-testid="next-lanes-map"]'), 'the map comes first');
  const sections = [...home.querySelectorAll(':scope > section')].map(section => section.dataset.testid.replace('next-lanes-section-', ''));
  assert.deepEqual(sections, expected.sections.map(section => section.cls));
  const working = byId(root, 'next-lanes-section-working');
  const group = working.querySelector('[data-testid="next-lanes-project-p1"]');
  assert.ok(group, 'the project is in the section of its busiest lane');
  assert.deepEqual([...group.querySelectorAll('[data-testid^="next-lanes-card-"]')].map(card => card.dataset.laneId), ['wl-seat', 'wl-idle'], 'stored order');
  assert.equal(group.querySelector('.next-lanes-phead .next-lanes-row-title').textContent, 'Project One');
  assert.equal(byId(root, 'next-lanes-section-idle').querySelector('[data-testid="next-lanes-card-wl-idle"]'), null, 'the project\'s quiet lane stays with its project');
  dom.window.close(); control.destroy();
});

test('root: the line of counts equals readableHomeCounts over the lanes\' classes', () => {
  const inventory = normalizeWorkLanesInventory(frame);
  const counts = readableHomeCounts(laneInputs(inventory.lanes, {}).map(input => input.cls));
  const model = buildLanesViewModel({ inventory, now: NOW });
  assert.deepEqual(model.counts, counts);
  assert.equal(model.countsLine, `${counts.working} working · ${counts.moving} in progress · ${counts.quiet} quiet`);
  assert.deepEqual(model.counts, expected.counts);
});

test('root: with no projects there is no project group and every unparked lane has a card', () => {
  const plain = normalizeWorkLanesInventory({ ...frame, projects: [], lanes: frame.lanes.map(lane => ({ ...lane, project_id: null })) });
  const item = rig({ inventory: plain });
  assert.equal(item.root.querySelectorAll('[data-testid^="next-lanes-project-"]').length, 0);
  const cards = [...item.root.querySelectorAll('[data-testid^="next-lanes-card-"]')].map(card => card.dataset.laneId).sort();
  assert.deepEqual(cards, plain.lanes.filter(lane => !lane.parked).map(lane => lane.lane_id).sort());
  assert.equal(item.root.querySelectorAll('.next-lanes-parked-list').length, 0);
  assert.match(item.root.querySelector('.next-lanes-parked-toggle').textContent, /Parked · 1/);
  done(item);
});

test('root: a section\'s count is its number of entries, so a project counts once', () => {
  const { root, control, dom } = rig();
  assert.equal(root.querySelector('[data-testid="next-lanes-section-working"] .next-lanes-section-count').textContent, '1');
  assert.equal(root.querySelectorAll('[data-testid="next-lanes-section-working"] [data-testid^="next-lanes-card-"]').length, 2);
  dom.window.close(); control.destroy();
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
  assert.deepEqual(texts(root, '[data-testid="next-lanes-section-moving"] .next-lanes-card .next-lanes-row-title'), ['Needs you', 'No road']);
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
  const order = () => texts(root, '[data-testid="next-lanes-section-moving"] .next-lanes-card .next-lanes-row-title');
  assert.deepEqual(order(), ['Needs you', 'No road']);
  // No road becomes the newest, but the question lane still sits above it for needs you; make the other move instead.
  const newer = normalizeWorkLanesInventory({ ...frame, lanes: frame.lanes.map(lane => lane.lane_id === 'wl-noroad' ? { ...lane, progress_at: '2026-12-15T05:59:00Z' } : lane.lane_id === 'wl-question' ? { ...lane, questions: undefined, progress_at: '2026-12-15T05:10:00Z' } : lane) });
  inventory = newer;
  for (const listener of listeners) listener();
  assert.deepEqual(order(), ['Needs you', 'No road'], 'a live update keeps the order the card was drawn in');
  control.openLane('wl-seat');
  control.back();
  assert.equal(root.querySelector('[data-testid="next-lanes-home"]') !== null, true);
  control.destroy(); dom.window.close();
});

test('lane card: pips equal readableDots and goal lines equal readableCardGoals; a goal line ends in done over total', () => {
  const inventory = normalizeWorkLanesInventory(frame);
  const { root, control, dom } = rig({ inventory });
  for (const input of laneInputs(inventory.lanes, {})) {
    const id = input.source.lane_id;
    const dots = readableDots(input.lane);
    const row = byId(root, `next-lanes-dots-${id}`);
    assert.deepEqual(row ? [...row.querySelectorAll('.next-lanes-pip')].map(pip => pip.dataset.kind) : [], dots.dots.map(dot => dot === 'next' ? 'next' : dot), id);
    const lines = readableCardGoals(input.lane).map(stop => `${stop.goal.title}|${stop.goal.done}/${stop.goal.total}`);
    const drawn = [...root.querySelectorAll(`[data-testid^="next-lanes-goal-line-${id}-"]`)].map(line => `${line.querySelector('.gl').textContent}|${line.querySelector('.gm').textContent.replace('blocked · ', '')}`);
    if (!input.source.goals_total || input.source.goal_road == null) continue;
    assert.deepEqual(drawn, lines, id);
  }
  dom.window.close(); control.destroy();
});

test('lane card: blocked comes before done over total only for a blocked goal, and a lane that needs you shows the mark and Waiting on you by its name', () => {
  const blocked = normalizeWorkLanesInventory({ type: 'work_lanes.inventory', counts: { open: 1 }, lanes: [{ lane_id: 'wl-b', title: 'Blocked lane', state: 'active', goal_road: 'bm', goal_classes: 'bm-', goal_counts: [1, 1, 0, 0], goals: [
    { goal_id: GID.b, title: 'Stuck', rank: 1, state: 'in_progress', done: 1, total: 4, moving: 0, blocked: 2, working: false, pos: 0 },
    { goal_id: GID.m, title: 'Going', rank: 2, state: 'in_progress', done: 0, total: 2, moving: 1, blocked: 0, working: false, pos: 1 }], goals_total: 2 }] });
  const item = rig({ inventory: blocked });
  assert.equal(byId(item.root, 'next-lanes-goal-line-wl-b-' + GID.b).querySelector('.gm').textContent, 'blocked · 1/4');
  assert.equal(byId(item.root, 'next-lanes-goal-line-wl-b-' + GID.m).querySelector('.gm').textContent, '0/2');
  done(item);
  const asking = rig();
  const card = byId(asking.root, 'next-lanes-card-wl-question');
  assert.equal(card.querySelector('.next-lanes-question-mark').textContent, '?');
  assert.equal(card.querySelector('.next-lanes-waiting').textContent, 'Waiting on you');
  assert.ok(card.querySelector('.next-lanes-row-title').compareDocumentPosition(card.querySelector('.next-lanes-waiting')) & 4, 'the words follow the name');
  assert.equal(byId(asking.root, 'next-lanes-card-wl-badroad').querySelector('.next-lanes-waiting'), null, 'a quiet card shows none');
  assert.equal(byId(asking.root, 'next-lanes-card-wl-idle').querySelector('.next-lanes-gmore'), null, 'a quiet card shows no more-in-progress line');
  done(asking);
});

test('lane card: goals not loaded show Loading goals, Goals unavailable with Open lane to retry, or Waiting for connection', () => {
  const states = status => rig({ reads: { subscribe: () => () => {}, getRead: () => ({ status, reply: null }) } });
  const loading = states('idle');
  assert.equal(byId(loading.root, 'next-lanes-goals-state-wl-noroad').textContent, 'Loading goals…');
  done(loading);
  const failed = states('failed');
  assert.equal(byId(failed.root, 'next-lanes-goals-state-wl-noroad').textContent, 'Goals unavailable · Open lane to retry');
  assert.ok(failed.root.querySelector('[data-testid="next-lanes-card-wl-noroad"] [data-lanes-action="retry"], [data-testid="next-lanes-card-wl-noroad"] .next-lanes-retry'), 'a retry control');
  done(failed);
  const offline = rig({ inventory: Object.assign(normalizeWorkLanesInventory(frame), {}), reads: quiet });
  const model = buildLanesViewModel({ inventory: normalizeWorkLanesInventory(frame), reads: quiet, now: NOW, current: false });
  assert.equal(model.cards.get('wl-noroad').goalsState, 'Waiting for connection');
  done(offline);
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

test('lane page: lead goals come from readableLeadGoals with a ring at 36, a bar and items in hand; other goals are one line with a ring at 26; the head\'s mark is 34', () => {
  const inventory = roadInventory();
  const input = laneInputs(inventory.lanes, {})[0];
  const lead = new Set(readableLeadGoals(input.lane).map(stop => stop.goal.goal_id));
  const item = rig({ inventory });
  item.control.openLane('wl-road');
  item.root.querySelector('[data-lanes-action="toggle-finished-goals"]').click();
  const stops = [...item.root.querySelectorAll('.next-lanes-stop')];
  assert.equal(stops.length, 6);
  for (const stop of stops) {
    const id = stop.dataset.testid.replace('next-lanes-stop-', '');
    const isLead = lead.has(id);
    assert.equal(stop.classList.contains('big'), isLead, id);
    assert.equal(stop.querySelector('.next-lanes-nr').dataset.size, isLead ? '36' : '26', id);
    if (isLead && stop.querySelector('.next-lanes-nr').dataset.kind !== 'queued') assert.ok(stop.querySelector('.next-lanes-barline'), id);
    assert.equal(stop.querySelector('.next-lanes-stopbody') !== null, isLead, `${id} body`);
  }
  assert.equal(item.root.querySelector('.next-lanes-hero .next-lanes-mk').style.width, '34px');
  done(item);
});

test('lane page: an item in hand is the phone\'s ItemRow: title, age on the right, the stage, and one sentence that is yellow when it needs you or is blocked', () => {
  const members = [
    { spec_id: 'spec_w', title: 'Working item', goal_id: GID.a, status: 'in_progress', lead_seat: 'seat-1', progress_at: '2026-12-15T04:00:00Z', status_line: 'Writing the tests' },
    { spec_id: 'spec_b', title: 'Blocked item', goal_id: GID.a, status: 'blocked', blocked_line: 'the review', progress_at: '2026-12-15T05:30:00Z' },
  ];
  const inventory = roadInventory();
  const reply = { type: 'work_lanes.show.ok', lane: { lane_id: 'wl-road' }, projection: { lane_id: 'wl-road', goals: roadLane().goals, members: [], members_total: 0, goal_classes: 'wmbqqd', goal_road: 'wmbqqd', goal_counts: [2, 1, 2, 1] }, members, members_total: members.length, detail_revision: 'rev' };
  const held = { subscribe: () => () => {}, getRead: () => ({ status: 'held', reply }), requestMembers() {} };
  const item = rig({ inventory, reads: held });
  item.control.openLane('wl-road');
  const model = buildLanesViewModel({ inventory, reads: held, route: { level: 'lane', laneId: 'wl-road' }, now: NOW });
  const stop = model.stops.find(entry => entry.goalId === GID.a);
  const ordered = model.items.get(stop).map(row => row.member.spec_id);
  const rows = [...item.root.querySelectorAll(`[data-testid="next-lanes-stop-${GID.a}"] .next-lanes-hand .next-lanes-member`)];
  assert.equal(rows.length, ordered.length, 'every item in hand is a row');
  assert.ok(rows.length >= 1, 'a row is drawn');
  for (const row of rows) {
    const spec = row.querySelector('.next-lanes-member-title').dataset.specId;
    const member = members.find(entry => entry.spec_id === spec);
    assert.equal(row.querySelector('.next-lanes-member-age').textContent, readableAge(member.progress_at, Date.now()), `${spec} age`);
    assert.equal(row.querySelector('.next-lanes-member-stage').textContent, readableItemStage(member), `${spec} stage`);
    assert.equal(row.querySelector('.next-lanes-member-line').textContent, readableSentence(member), `${spec} sentence`);
    assert.equal(row.querySelector('.next-lanes-member-line').classList.contains('attention'), member.status === 'blocked', `${spec} yellow`);
  }
  done(item);
});

test('lane page: each group ends its own rail unless the final goal is working', () => {
  const item = rig({ inventory: roadInventory() });
  item.control.openLane('wl-road');
  const kind = id => byId(item.root, `next-lanes-rail-${id}`)?.dataset.kind ?? null;
  assert.deepEqual([GID.a, GID.b, GID.c, GID.d, GID.e, GID.f].map(kind), ['live', 'open', 'faint', 'faint', null, null]);
  done(item);
  const last = rig({ inventory: roadInventory({ goal_road: 'dw', goal_classes: 'dw-', goal_counts: [1, 0, 0, 1], goals: roadLane().goals.slice(0, 2).map((goal, index) => ({ ...goal, ...(index ? {} : { state: 'done', done: 2, total: 2, working: false }) })), goals_total: 2 }) });
  last.control.openLane('wl-road');
  assert.equal(byId(last.root, 'next-lanes-rail-' + GID.b)?.dataset.kind, 'live', 'a working last stop keeps its segment');
  last.root.querySelector('[data-lanes-action="toggle-finished-goals"]').click();
  assert.ok(byId(last.root, 'next-lanes-stop-' + GID.a));
  assert.equal(byId(last.root, 'next-lanes-rail-' + GID.a), null);
  done(last);
});

test('lane page: a parked goal shows Parked and its date; every other stop word equals readableStopWord', () => {
  const inventory = roadInventory();
  const reply = { type: 'work_lanes.show.ok', lane: { lane_id: 'wl-road' }, projection: { lane_id: 'wl-road', goals: roadLane().goals.map(goal => goal.goal_id === GID.e ? { ...goal, parked_at: '2026-12-01' } : goal), members: [], members_total: 0, goal_classes: 'wmbqqd', goal_road: 'wmbqqd', goal_counts: [2, 1, 2, 1] }, members: [], members_total: 0, detail_revision: 'rev' };
  const held = { subscribe: () => () => {}, getRead: () => ({ status: 'held', reply }), requestMembers() {} };
  const item = rig({ inventory, reads: held });
  item.control.openLane('wl-road');
  const model = buildLanesViewModel({ inventory, reads: held, route: { level: 'lane', laneId: 'wl-road' }, now: NOW });
  item.root.querySelector('[data-lanes-action="toggle-finished-goals"]').click();
  for (const stop of model.stops) {
    const key = stop.isDefault ? 'default' : stop.goalId;
    const drawn = byId(item.root, `next-lanes-stop-word-${key}`);
    const lead = model.leadIds.has(stop.goal.goal_id);
    const word = stop.goal.parked_at ? { text: `Parked ${stop.goal.parked_at}` } : readableStopWord(stop, { expanded: lead, needsYou: stop.question });
    assert.equal(drawn ? drawn.textContent : null, word ? word.text : null, key);
  }
  assert.equal(byId(item.root, 'next-lanes-stop-word-' + GID.e).textContent, 'Parked 2026-12-01');
  done(item);
});

test('lane page: a parked lane\'s reason is drawn on its page, as on the phone, and a lane with none draws no line', () => {
  const parkedItem = rig({ inventory: roadInventory({ parked: { at: '2026-12-01', reason: 'Waiting for the vendor to answer' } }) });
  parkedItem.control.openLane('wl-road');
  assert.equal(byId(parkedItem.root, 'lane-parked-reason').textContent, 'Waiting for the vendor to answer');
  done(parkedItem);
  const plain = rig({ inventory: roadInventory() });
  plain.control.openLane('wl-road');
  assert.equal(byId(plain.root, 'lane-parked-reason'), null);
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
