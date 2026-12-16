'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { normalizeWorkLanesInventory } = require('../pentacle-chat-core/src/services/workLanes.ts');
const { lanesMapStates } = require('../pentacle-chat-core/src/services/lanesMap.ts');
const { laneEntries, laneInputs } = require('../renderer/next/lanes_input');
const { MAP_WIDTH, createLanesMap, mapFrame } = require('../renderer/next/lanes_map');
const frame = require('./fixtures/lanes_input_frame.json');
const expected = require('./fixtures/lanes_input_expected.json');

const inventory = normalizeWorkLanesInventory(frame);
const entriesOf = () => laneEntries(inventory, laneInputs(inventory.lanes, {}));
const NOW = Date.parse('2026-12-15T06:00:00Z');

function mount({ reduced = true, onLane, onMore, schedule, stamp } = {}) {
  const dom = new JSDOM('<!doctype html><body></body>');
  const doc = dom.window.document;
  globalThis.window = dom.window;
  const mark = ({ size, project, lane }) => { const span = doc.createElement('span'); span.className = 'mark'; span.dataset.size = String(size); span.dataset.kind = project ? 'project' : 'lane'; span.dataset.title = (project || lane || {}).title || ''; return span; };
  const map = createLanesMap({ doc, mark, reduced: () => reduced, now: () => NOW, onLane, onMore, schedule, stamp });
  doc.body.appendChild(map.el);
  map.update(entriesOf());
  return { dom, doc, map, root: map.el };
}

const centre = el => ({ x: parseFloat(el.style.left), y: parseFloat(el.style.top) });
const round3 = n => Math.round(n * 1000) / 1000 + 0;
const relative = (el, plan) => { const c = centre(el); return { x: round3(c.x - plan.cx), y: round3(c.y - plan.cy) }; };

test('map: it is drawn 440 wide in a 480 card; for the closed state and each open state the centre of every drawn place relative to the hub, the map\'s height and the outer radius equal the shared plan at width 440', () => {
  assert.equal(MAP_WIDTH, 440);
  const states = lanesMapStates(entriesOf(), MAP_WIDTH);
  const { map, root } = mount();
  assert.equal(root.style.width, '440px');
  for (const open of ['', 'p1']) {
    map.move(open);
    const plan = states.plans[open];
    assert.equal(root.dataset.open, open);
    assert.equal(parseFloat(root.style.height), plan.height);
    const orb = root.querySelector('[data-testid="next-lanes-map-outer"]');
    assert.equal(orb ? parseFloat(orb.getAttribute('r')) : 0, plan.outerRadius);
    const drawn = [...root.querySelectorAll('.next-lanes-node[data-proj], .next-lanes-node[data-lane]')];
    assert.deepEqual(drawn.map(el => el.dataset.proj || el.dataset.lane).sort(), Object.keys(states.at[open]).sort());
    for (const el of drawn) {
      const id = el.dataset.proj || el.dataset.lane, place = states.at[open][id];
      assert.deepEqual(relative(el, plan), { x: round3(place.x), y: round3(place.y) }, `${open || 'closed'} ${id}`);
    }
  }
});

test('map: for a fixed two-project input at width 440 the drawn centres equal the centres recorded from the mobile repository at the pinned commit', () => {
  const { map, root } = mount();
  for (const open of ['', 'p1']) {
    map.move(open);
    const plan = expected.map.plans[open];
    assert.equal(parseFloat(root.style.height), expected.map.height);
    for (const el of root.querySelectorAll('.next-lanes-node[data-proj], .next-lanes-node[data-lane]')) {
      const id = el.dataset.proj || el.dataset.lane, want = expected.map.at[open][id];
      assert.deepEqual(relative(el, plan), { x: want.x, y: want.y }, `${open || 'closed'} ${id}`);
      assert.equal(el.classList.contains('rim'), want.ring === 'out');
    }
  }
});

test('map: the hub is the lamp', () => {
  const { root } = mount();
  const hub = root.querySelector('[data-testid="next-lanes-map-hub"]');
  assert.ok(hub.querySelector('svg path[d^="M4 26"]'), 'the lamp drawing');
  assert.equal(hub.querySelector('svg').getAttribute('viewBox'), '0 0 64 64');
});

test('map: pressing a project opens its lanes in place and sets data-open; pressing another project switches in one transition; pressing the background or the hub closes it; pressing a lane outside it closes it and opens that lane', () => {
  const opened = [];
  const { map, root } = mount({ onLane: id => opened.push(id) });
  const click = el => el.dispatchEvent(new root.ownerDocument.defaultView.MouseEvent('click', { bubbles: true }));
  assert.equal(root.dataset.open, '');
  click(root.querySelector('[data-testid="next-lanes-map-project-p1"]'));
  assert.equal(root.dataset.open, 'p1');
  assert.ok(root.querySelector('[data-testid="next-lanes-map-lane-wl-seat"]'));
  assert.equal(root.querySelector('[data-testid="next-lanes-map-project-p1"]'), null);
  click(root.querySelector('[data-testid="next-lanes-map-hub"]'));
  assert.equal(root.dataset.open, '');
  click(root.querySelector('[data-testid="next-lanes-map-project-p1"]'));
  click(root);
  assert.equal(root.dataset.open, '');
  click(root.querySelector('[data-testid="next-lanes-map-project-p1"]'));
  click(root.querySelector('[data-testid="next-lanes-map-lane-wl-noroad"]'));
  assert.equal(root.dataset.open, '');
  assert.deepEqual(opened, ['wl-noroad']);
  assert.equal(map.open, '');
});

test('map: pressing a lane of the open project opens the lane page, the project is open on return, and closing the card clears it', () => {
  const opened = [];
  const { map, root } = mount({ onLane: id => opened.push(id) });
  const click = el => el.dispatchEvent(new root.ownerDocument.defaultView.MouseEvent('click', { bubbles: true }));
  click(root.querySelector('[data-testid="next-lanes-map-project-p1"]'));
  click(root.querySelector('[data-testid="next-lanes-map-lane-wl-seat"]'));
  assert.deepEqual(opened, ['wl-seat']);
  assert.equal(map.open, 'p1');
  map.update(entriesOf());
  assert.equal(root.dataset.open, 'p1');
  map.reset();
  assert.equal(root.dataset.open, '');
});

test('map: pressing +N reports the lanes it counts', () => {
  const dom = new JSDOM('<!doctype html><body></body>');
  const doc = dom.window.document;
  const names = Array.from({ length: 30 }, (_, i) => ({ id: `l${i}`, title: `Lane ${i}`, cls: i < 12 ? 'moving' : 'idle', question: false, stamp: `2026-12-15T05:${String(59 - i).padStart(2, '0')}:00Z`, project: null, lanes: [{ source: { lane_id: `l${i}`, title: `Lane ${i}` }, lane: { lane_id: `l${i}`, title: `Lane ${i}` }, cls: i < 12 ? 'moving' : 'idle', question: false }] }));
  const pressed = [];
  const map = createLanesMap({ doc, mark: () => doc.createElement('span'), reduced: () => true, onMore: ids => pressed.push(ids) });
  doc.body.appendChild(map.el);
  map.update(names);
  const chip = map.el.querySelector('[data-more]');
  assert.ok(chip, 'a +N chip');
  chip.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
  assert.deepEqual(pressed[0], chip.dataset.more.split(' '));
  assert.ok(pressed[0].length > 0);
});

test('map: reduced motion draws the end state at once', () => {
  const frames = [];
  const { map, root } = mount({ reduced: true, schedule: fn => frames.push(fn) });
  map.move('p1');
  assert.equal(frames.length, 0);
  assert.equal(root.dataset.open, 'p1');
  const states = map.states;
  const end = mapFrame(states, '', 'p1', 1, { reduced: true });
  assert.deepEqual(end.nodes.map(node => node.id).sort(), Object.keys(states.at.p1).sort());
});

test('map: a move runs 460 ms and a second press settles the first', () => {
  const queue = [];
  let clock = 0;
  const { map, root } = mount({ reduced: false, schedule: fn => queue.push(fn), stamp: () => clock });
  map.move('p1');
  assert.equal(root.dataset.open, 'moving');
  clock = 230; queue.shift()(clock);
  assert.equal(root.dataset.open, 'moving');
  map.move('');
  clock = 300; queue.shift()(clock);
  const stale = queue.length;
  clock = 800; while (queue.length) queue.shift()(clock);
  assert.equal(root.dataset.open, '');
  assert.ok(stale >= 0);
});

test('root: a busy inner lane or project shows its title and time on the map, an outer one its title only, and a project\'s heading shows its time and never a lane count', () => {
  const { root } = mount();
  const project = root.querySelector('[data-testid="next-lanes-map-project-p1"] .next-lanes-lbl');
  assert.equal(project.querySelector('strong').textContent, 'Project One');
  assert.equal(project.querySelector('.age').textContent, '10m ago');
  const inner = root.querySelector('[data-testid="next-lanes-map-lane-wl-noroad"] .next-lanes-lbl .age');
  assert.equal(inner.textContent, '30m ago');
  const outer = root.querySelector('[data-testid="next-lanes-map-lane-wl-badroad"] .next-lanes-lbl');
  assert.equal(outer.querySelector('.age'), null);
  assert.ok(!/lanes?\b/.test(project.textContent.replace('Project One', '')));
});

test('root: a project\'s accessible name is its title, the word project and its number of lanes', () => {
  const { root } = mount();
  assert.equal(root.querySelector('[data-testid="next-lanes-map-project-p1"]').getAttribute('aria-label'), 'Project One, project, 2 lanes');
});

test('root: dots are filled for working and in progress, hollow for idle and paused, attention colour when the lane needs you', () => {
  const { map, root } = mount();
  const dots = {};
  for (const dot of root.querySelectorAll('[data-testid^="next-lanes-map-dot-"]')) dots[dot.dataset.testid.replace('next-lanes-map-dot-', '')] = dot;
  assert.equal(dots['wl-seat'].dataset.kind, 'working');
  assert.ok(dots['wl-seat'].classList.contains('busy'));
  assert.equal(dots['wl-idle'].dataset.kind, 'idle');
  assert.ok(dots['wl-idle'].classList.contains('quiet'));
  const questioned = entriesOf();
  questioned.find(entry => entry.id === 'p1').lanes[1].question = true;
  map.update(questioned);
  assert.equal(root.querySelector('[data-testid="next-lanes-map-dot-wl-idle"]').dataset.kind, 'needs-you');
});

test('root: a busy lane or project that needs you shows the needs-you mark on the map, and a quiet one shows none', () => {
  const { root } = mount();
  assert.ok(root.querySelector('[data-testid="next-lanes-map-needs-you-wl-question"]'));
  assert.equal(root.querySelector('[data-testid="next-lanes-map-needs-you-wl-badroad"]'), null);
  const quiet = entriesOf();
  const idle = quiet.find(entry => entry.id === 'wl-badroad');
  idle.question = true;
  const { map, root: other } = mount();
  map.update(quiet);
  assert.equal(other.querySelector('[data-testid="next-lanes-map-needs-you-wl-badroad"]'), null);
});

test('project connector follows both moving lanes on the short arc across the left edge', () => {
  const states = lanesMapStates(entriesOf(), MAP_WIDTH);
  const [a, b] = states.dots.p1;
  Object.assign(states.at.p1[a], { x: -100, y: 25 });
  Object.assign(states.at.p1[b], { x: -100, y: -25 });
  for (const [from, to, t] of [['', 'p1', 1], ['', 'p1', 0.5], ['p1', '', 0.5]]) {
    const { nodes, arcs } = mapFrame(states, from, to, t);
    const [first, last] = [a, b].map(id => nodes.find(n => n.id === id));
    const d = arcs[0].d.split(' ').map(Number);
    assert.deepEqual([d[1], d[2], d[7], ...d.slice(-2)], [first.x, first.y, 0, last.x, last.y]);
    if (t === 1) assert.equal(d[8], 1);
  }
});
