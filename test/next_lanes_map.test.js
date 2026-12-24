'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { normalizeWorkLanesInventory } = require('../pentacle-chat-core/src/services/workLanes.ts');
const { lanesMapStates, readableMapEntries } = require('../pentacle-chat-core/src/services/lanesMap.ts');
const { laneEntries, laneInputs } = require('../renderer/next/lanes_input');
const { MAP_WIDTH, MOVE_MS, createLanesMap, mapFrame } = require('../renderer/next/lanes_map');
const frame = require('./fixtures/lanes_input_frame.json');
const expected = require('./fixtures/lanes_input_expected.json');

const inventory = normalizeWorkLanesInventory(frame);
const entriesOf = () => laneEntries(inventory, laneInputs(inventory.lanes, {}));
const NOW = Date.parse('2026-12-15T06:00:00Z');

function mount({ reduced = true, onLane, onMore, schedule, stamp, timers, entries = entriesOf() } = {}) {
  const dom = new JSDOM('<!doctype html><body></body>');
  const doc = dom.window.document;
  globalThis.window = dom.window;
  const mark = ({ size, project, lane }) => { const span = doc.createElement('span'); span.className = 'mark'; span.dataset.size = String(size); span.dataset.kind = project ? 'project' : 'lane'; span.dataset.title = (project || lane || {}).title || ''; return span; };
  const map = createLanesMap({ doc, mark, reduced: () => reduced, now: () => NOW, onLane, onMore, schedule, stamp, timers });
  doc.body.appendChild(map.el);
  map.update(entries);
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

test('map: with no projects every lane is drawn at its place on the shared plan, around the hub and inside the map', () => {
  const plain = laneEntries({ projects: [] }, laneInputs(inventory.lanes, {}));
  assert.ok(plain.length > 2 && !plain.some(entry => entry.project));
  const busy = plain.filter(entry => entry.cls === 'working' || entry.cls === 'moving');
  // Two circles, then the single circle of a fleet with nothing quiet.
  for (const entries of [plain, busy]) {
    const { map, root } = mount({ entries });
    const plan = map.states.plans[''], ranked = readableMapEntries(entries);
    assert.deepEqual(centre(root.querySelector('[data-testid="next-lanes-map-hub"]')), { x: plan.cx, y: plan.cy });
    const want = new Map(ranked.inner.map((entry, i) => [entry.id, plan.inner[i]]));
    for (const place of plan.outer || []) if (place.kind === 'lane') want.set(place.id, { x: place.x, y: place.y });
    const drawn = [...root.querySelectorAll('.next-lanes-node[data-lane]')];
    assert.deepEqual(drawn.map(el => el.dataset.lane).sort(), [...want.keys()].sort());
    for (const el of drawn) {
      const at = centre(el), place = want.get(el.dataset.lane);
      assert.ok(Math.abs(at.x - place.x) < 1e-6 && Math.abs(at.y - place.y) < 1e-6, `${el.dataset.lane} is drawn at ${at.x},${at.y}, its place is ${place.x},${place.y}`);
      assert.ok(at.x > 0 && at.x < map.width && at.y > 0 && at.y < plan.height, `${el.dataset.lane} is inside the map`);
    }
    for (const line of root.querySelectorAll('.next-lanes-links .link')) for (const name of ['x1', 'x2', 'y1', 'y2']) {
      const value = parseFloat(line.getAttribute(name));
      assert.ok(value > 0 && value < (name[0] === 'x' ? map.width : plan.height), `a link ends inside the map (${name} ${value})`);
    }
  }
});

test('map: the hub is the lamp, a button spoken as Close project (kept difference)', () => {
  const { root } = mount();
  const hub = root.querySelector('[data-testid="next-lanes-map-hub"]');
  assert.ok(hub.querySelector('svg path[d^="M4 26"]'), 'the lamp drawing');
  assert.equal(hub.querySelector('svg').getAttribute('viewBox'), '0 0 64 64');
  // F17: the kept difference's spoken name, where the phone's hub is an image spoken as the assistant's name.
  assert.equal(hub.tagName, 'BUTTON');
  assert.equal(hub.getAttribute('aria-label'), 'Close project');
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
  // F17: the kept difference, a project of one lane says "1 lane" where the phone says "lanes".
  const one = mount({ entries: fleetOf([solo('s0', 'working', 0)], [{ id: 'p-one', title: 'Lone project', lanes: [solo('l0', 'working', 1, 'Lone lane')] }]) });
  assert.equal(one.root.querySelector('[data-testid="next-lanes-map-project-p-one"]').getAttribute('aria-label'), 'Lone project, project, 1 lane');
  one.dom.window.close();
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

/* Rings hold still (spec_pentacle__web_lanes_graph_cleanup_2026_12): two inner projects, two outer ones and two busy lanes outside.
   At 440 wide opening Atlas steps back six outer places, among them the working lane Late build and both outer projects. */
const { readableLaneEntries } = require('../pentacle-chat-core/src/services/lanesMap.ts');
function ringsEntries() {
  const words = ['Garden', 'Trading desk', 'Phone build', 'Web release', 'Meadow', 'Design library', 'Riverbend', 'Customer records', 'Music', 'Print farm'];
  const row = (id, title, cls, project, stamp) => ({ id, title, cls, project, stamp });
  const rows = [
    row('a0', 'Atlas web', 'working', 'pa'), row('a1', 'Atlas phone', 'idle', 'pa'), row('a2', 'Atlas desk', 'idle', 'pa'),
    row('b0', 'Beacon relay', 'working', 'pb'), row('b1', 'Beacon docs', 'paused', 'pb'), row('b2', 'Beacon tests', 'idle', 'pb'),
    ...[0, 1, 2, 3].map(i => row(`w${i}`, words[i], 'working')),
    row('wx', 'Old working', 'working', undefined, '2026-12-01T00:00:00Z'), row('wy', 'Older working', 'working', undefined, '2026-11-30T00:00:00Z'),
    row('k0', 'Quarry east', 'idle', 'pq'), row('k1', 'Quarry west', 'idle', 'pq'), row('r0', 'Relay one', 'paused', 'pr'), row('r1', 'Relay two', 'idle', 'pr'),
    ...Array.from({ length: 8 }, (_, i) => row(`q${i}`, words[(i + 4) % words.length], i % 2 ? 'paused' : 'idle')),
  ];
  const lanes = rows.map((r, i) => ({ lane: { lane_id: r.id, title: r.title, project_id: r.project }, source: { lane_id: r.id, title: r.title }, cls: r.cls, question: false,
    stamp: r.stamp || new Date(Date.UTC(2026, 11, 15, 5) - i * 60e3).toISOString() }));
  const projects = [['pa', 'Atlas'], ['pb', 'Beacon'], ['pq', 'Quarry'], ['pr', 'Relay']].map(([id, title]) => ({ project_id: id, title, icon: 'eye', version: 1, lanes: rows.filter(r => r.project === id).map(r => r.id) }));
  return readableLaneEntries({ projects }, lanes);
}
const KEYS = ['', 'pa', 'pb', 'pq', 'pr'];
const POINTS = [0, 0.2, 0.45, 0.5, 0.7, 0.88, 1];
const close = (a, b, why) => assert.ok(Math.abs(a - b) < 1e-9, `${why}: ${a} against ${b}`);
const ringOf = (states, key) => key ? states.at[''][key].ring : '';
/** The ring that holds still between two states: 'out' between the closed map and inner projects, 'in' between it and outer ones. */
const stillRing = (states, from, to) => { const rings = new Set([ringOf(states, from), ringOf(states, to)].filter(Boolean)); return rings.size === 2 ? null : rings.has('out') ? 'in' : 'out'; };

test('rings fixture: Atlas and Beacon open on the inner ring, Quarry and Relay on the outer circle, and opening Atlas steps back the working lane Older working', () => {
  const states = lanesMapStates(ringsEntries(), MAP_WIDTH);
  assert.deepEqual(KEYS.slice(1).map(key => ringOf(states, key)), ['in', 'in', 'out', 'out']);
  assert.ok(states.back.pa.includes('wy') && states.back.pa.includes('pq'), states.back.pa.join(' '));
  assert.equal(states.at[''].wy.ring, 'out');
});

test('moves: for every pair of states, at every point of the move, the ring that does not open stands still with its +N, and a stepped-back place changes only its opacity, at unit scale and a fixed centre', () => {
  const states = lanesMapStates(ringsEntries(), MAP_WIDTH);
  const closed = states.plans[''];
  for (const from of KEYS) for (const to of KEYS) {
    if (from === to) continue;
    const still = stillRing(states, from, to), A = states.at[from], B = states.at[to];
    const backA = new Set(states.back[from]), backB = new Set(states.back[to]);
    for (const t of POINTS) {
      const frame = mapFrame(states, from, to, t), tag = `${from || 'closed'} to ${to || 'closed'} at ${t}`;
      for (const node of frame.nodes) {
        const place = states.at[''][node.id];
        if (still && place && place.ring === still && node.ring === still && A[node.id] && B[node.id]) {
          close(node.x, closed.cx + place.x, `${tag}: ${node.id} x`); close(node.y, closed.cy + place.y, `${tag}: ${node.id} y`);
        }
        if (backA.has(node.id) || backB.has(node.id)) {
          assert.ok(!(backA.has(node.id) && backB.has(node.id)), `${tag}: ${node.id} hidden at both ends is not drawn`);
          const at = backB.has(node.id) ? A[node.id] : B[node.id];
          assert.equal(node.scale, 1, `${tag}: ${node.id} keeps its size`);
          close(node.x, closed.cx + at.x, `${tag}: ${node.id} keeps its centre x`); close(node.y, closed.cy + at.y, `${tag}: ${node.id} keeps its centre y`);
          close(node.opacity, backB.has(node.id) ? 1 - t : t, `${tag}: ${node.id} opacity`);
          assert.equal(node.label, 1, `${tag}: ${node.id} keeps its name`);
          assert.equal(node.back, backB.has(node.id), `${tag}: ${node.id} cannot be pressed while it steps back`);
        }
      }
      for (const id of backA) if (backB.has(id)) assert.ok(!frame.nodes.some(n => n.id === id), `${tag}: ${id} stays hidden`);
      // +N: the still ring's chips stand where the closed map has them and never fade unless they step back.
      for (const chip of frame.chips) {
        const id = `+${chip.tone}`, want = closed.outer.find(o => o.kind === 'more' && o.tone === chip.tone);
        if (still === 'out') { close(chip.x, want.x, `${tag}: ${id} x`); close(chip.y, want.y, `${tag}: ${id} y`); }
        close(chip.opacity, backB.has(id) && !backA.has(id) ? 1 - t : backA.has(id) && !backB.has(id) ? t : 1, `${tag}: ${id} opacity`);
        assert.equal(chip.back, backB.has(id), `${tag}: ${id} cannot be pressed while it steps back`);
      }
    }
  }
});

test('moves: a working lane that steps back fades with its stub, from shown to hidden to hidden to shown', () => {
  const states = lanesMapStates(ringsEntries(), MAP_WIDTH);
  // The same lane also steps back for Beacon here, as it would beside a wider Beacon.
  states.back.pb = [...states.back.pb, 'wy'];
  const stub = (frame) => frame.links.find(link => link.id === 'wy'), node = (frame) => frame.nodes.find(n => n.id === 'wy');
  for (const t of POINTS) {
    const opening = mapFrame(states, '', 'pa', t), switching = mapFrame(states, 'pa', 'pb', t), closing = mapFrame(states, 'pb', '', t);
    if (t < 1) { close(node(opening).opacity, 1 - t, `open ${t}`); close(stub(opening).opacity, 1 - t, `open stub ${t}`); }
    else assert.equal(node(opening), undefined);
    assert.equal(node(switching), undefined, `switch ${t}: hidden`); assert.equal(stub(switching), undefined, `switch ${t}: no stub`);
    if (t > 0) { close(node(closing).opacity, t, `close ${t}`); close(stub(closing).opacity, t, `close stub ${t}`); }
    else assert.equal(node(closing), undefined);
  }
});

test('moves: on the page, open, switch, close and a move cut off halfway leave the outer places where they stand, and a stepped-back place is faded in place and cannot be pressed', () => {
  const queue = [];
  let clock = 0;
  const pressed = [];
  const { map, root } = mount({ reduced: false, schedule: fn => queue.push(fn), stamp: () => clock, entries: ringsEntries(), onLane: id => pressed.push(id) });
  const states = map.states, closed = states.plans[''];
  const run = until => { while (queue.length && clock < until) { clock = Math.min(until, clock + 40); queue.shift()(clock); } };
  const outer = () => Object.fromEntries([...root.querySelectorAll('.next-lanes-node.rim')].map(el => [el.dataset.lane || el.dataset.proj, el]));
  const checkStill = tag => {
    for (const [id, el] of Object.entries(outer())) {
      const place = states.at[''][id];
      if (!place) continue;
      assert.deepEqual(centre(el), { x: closed.cx + place.x, y: closed.cy + place.y }, `${tag}: ${id}`);
      assert.match(el.style.transform, /scale\(1\)/, `${tag}: ${id} at unit scale`);
    }
    for (const chip of root.querySelectorAll('[data-more]')) {
      const want = closed.outer.find(o => o.kind === 'more' && chip.classList.contains(o.tone));
      assert.deepEqual(centre(chip), { x: want.x, y: want.y }, `${tag}: +N`);
    }
  };
  for (const [next, cut] of [['pa', 0], ['pb', 0], ['', 0], ['pa', 230], ['pb', 0], ['', 0]]) {
    const t0 = clock;
    map.move(next);
    checkStill(`${next || 'closed'} start`);
    run(t0 + (cut || 230)); checkStill(`${next || 'closed'} halfway`);
    const wy = root.querySelector('[data-testid="next-lanes-map-lane-wy"]');
    if (next === 'pa' && wy) {
      assert.ok(parseFloat(wy.style.opacity) < 1, 'Older working fades');
      assert.ok(wy.disabled && wy.tabIndex === -1 && wy.getAttribute('aria-hidden') === 'true', 'and cannot be pressed or focused');
      wy.dispatchEvent(new root.ownerDocument.defaultView.MouseEvent('click', { bubbles: true }));
      assert.deepEqual(pressed, [], 'a press on it does nothing');
      assert.equal(map.open, 'pa');
    }
    if (cut) continue;
    run(t0 + 1000); checkStill(`${next || 'closed'} end`);
    assert.equal(root.dataset.open, next);
    if (next === 'pa') assert.equal(root.querySelector('[data-testid="next-lanes-map-lane-wy"]'), null, 'Older working is not drawn while Atlas is open');
  }
});

test('moves: with reduced motion each state is drawn at once, without its stepped-back places', () => {
  const { map, root } = mount({ reduced: true, entries: ringsEntries() });
  for (const key of ['pa', 'pb', '', 'pq', 'pa', 'pr', '']) {
    map.move(key);
    const drawn = new Set([...root.querySelectorAll('.next-lanes-node')].map(el => el.dataset.lane || el.dataset.proj));
    for (const id of map.states.back[key]) assert.ok(!drawn.has(id), `${key}: ${id} not drawn`);
    for (const chip of root.querySelectorAll('[data-more]')) assert.equal(chip.style.opacity, '1');
  }
});

/* The phone review's motion findings on Web (report fb2f0e9f: F0, F3, F4, F5), walked on the core's committed ring fleets.
   These fleets copy RING_FLEETS of pentacle-chat-core/tests/lanesMap.test.ts, whose bytes are shared and cannot export them.
   Every check reads the drawn page, so a red is about what is drawn, not about a missing field. */
function fleetOf(solos, projects = []) {
  const all = [...projects.flatMap(p => p.lanes.map(l => ({ ...l, project: p.id }))), ...solos.map(l => ({ ...l, project: undefined }))];
  const lanes = all.map((l, i) => ({ lane: { lane_id: l.id, title: l.title, project_id: l.project }, source: { lane_id: l.id, title: l.title }, cls: l.cls, question: false,
    stamp: new Date(Date.UTC(2026, 11, 20, 12) - i * 3600e3).toISOString() }));
  return readableLaneEntries({ projects: projects.map(p => ({ project_id: p.id, title: p.title, icon: 'eye', version: 1, lanes: p.lanes.map(l => l.id) })) }, lanes);
}
const FLEET_WORDS = ['Garden', 'Trading desk', 'Phone build', 'Web release', 'Meadow', 'Design library', 'Riverbend', 'Customer records', 'Music', 'Print farm', 'Voice', 'Docs', 'Kites', 'Lamplight', 'Snowfall', 'Billing'];
const solo = (id, cls, i, title = FLEET_WORDS[i % FLEET_WORDS.length]) => ({ id, title, cls });
const quietSolos = (n, from = 0) => Array.from({ length: n }, (_, i) => solo(`q${from + i}`, i % 2 ? 'paused' : 'idle', from + i));
const atlas = [solo('a0', 'working', 1, 'Atlas web'), solo('a1', 'idle', 2, 'Atlas phone')], beacon = [solo('b0', 'moving', 3, 'Beacon relay'), solo('b1', 'paused', 4, 'Beacon docs')];
const RING_FLEETS = {
  'two inner projects': () => fleetOf([solo('w0', 'working', 0), ...quietSolos(9)], [{ id: 'pa', title: 'Atlas', lanes: atlas }, { id: 'pb', title: 'Beacon', lanes: beacon }]),
  'two outer projects': () => fleetOf([solo('w0', 'working', 0), solo('w1', 'moving', 1), ...quietSolos(5)], [
    { id: 'pq', title: 'Quarry', lanes: [solo('k0', 'idle', 2, 'Quarry east'), solo('k1', 'idle', 3, 'Quarry west')] },
    { id: 'pr', title: 'Relay', lanes: [solo('r0', 'paused', 4, 'Relay one'), solo('r1', 'idle', 5, 'Relay two'), solo('r2', 'idle', 6, 'Relay three')] }]),
  'two inner and two outer projects': () => fleetOf([...quietSolos(6)], [{ id: 'pa', title: 'Atlas', lanes: atlas }, { id: 'pb', title: 'Beacon', lanes: beacon },
    { id: 'pq', title: 'Quarry', lanes: [solo('k0', 'idle', 5, 'Quarry east'), solo('k1', 'idle', 6, 'Quarry west')] },
    { id: 'pr', title: 'Relay', lanes: [solo('r0', 'paused', 7, 'Relay one'), solo('r1', 'idle', 8, 'Relay two')] }]),
  'six busy entries with a four-lane project': () => fleetOf([0, 1, 2, 3, 4].map(i => solo(`w${i}`, 'working', i)), [
    { id: 'pa', title: 'Atlas', lanes: [...atlas, solo('a2', 'moving', 3, 'Atlas desk'), solo('a3', 'paused', 4, 'Atlas docs')] }]),
  'the rings fleet': ringsEntries,
};

/** A map with motion on and a hand-driven clock, and readers of what is drawn. */
function motionRig(entries, width) {
  const queue = [], pressed = [];
  let clock = 0;
  const rig = mount({ reduced: false, schedule: fn => queue.push(fn), stamp: () => clock, entries, onLane: id => pressed.push(id) });
  rig.map.update(entries, width);
  const run = until => { while (queue.length && clock < until) { clock = Math.min(until, clock + 20); queue.shift()(clock); } };
  const idOf = el => el.dataset.lane || el.dataset.proj || (el.dataset.more !== undefined ? `+${el.classList.contains('busy') ? 'busy' : 'quiet'}` : null);
  const drawn = () => new Map([...rig.root.querySelectorAll('.next-lanes-node')].map(el => [idOf(el), el]));
  return { ...rig, pressed, run, drawn, idOf, get clock() { return clock; } };
}
const unreachable = el => el.disabled === true && el.tabIndex === -1 && el.getAttribute('aria-hidden') === 'true' && el.dataset.back !== undefined;
/** After a move every drawn place is whole: full opacity, unit scale, its name shown, and pressable. */
function assertWhole(rig, tag) {
  for (const [id, el] of rig.drawn()) {
    assert.equal(el.style.opacity, '1', `${tag}: ${id} ends at full opacity`);
    if (el.dataset.more === undefined) {
      assert.match(el.style.transform, /scale\(1\)$/, `${tag}: ${id} ends at unit scale`);
      assert.equal(el.querySelector('.next-lanes-lbl').style.opacity, '1', `${tag}: ${id} ends with its name`);
    }
    assert.ok(!el.disabled && el.getAttribute('aria-hidden') === null && el.dataset.back === undefined && el.tabIndex !== -1 || el.classList.contains('next-lanes-hub'),
      `${tag}: ${id} ends pressable`);
  }
}

test('moves (committed fleets): every directed pair at 440 and 375 keeps the ring that holds no project still at start, middle and end; whatever goes cannot be pressed, focused or read out; each move ends whole, and a shown lane still opens', () => {
  for (const [name, fleet] of Object.entries(RING_FLEETS)) for (const width of [440, 375]) {
    const rig = motionRig(fleet(), width);
    const closed = rig.drawn();
    const ringOfId = id => (closed.get(id).classList.contains('rim') ? 'out' : 'in');
    const centreClosed = new Map([...closed].map(([id, el]) => [id, centre(el)]));
    const keys = ['', ...[...closed.keys()].filter(id => closed.get(id).dataset.proj)];
    for (const from of keys) for (const to of keys) {
      if (from === to) continue;
      const tag = `${name} at ${width}, ${from || 'closed'} to ${to || 'closed'}`;
      rig.map.move(from); rig.run(rig.clock + 1000);
      const rings = new Set([from, to].filter(Boolean).map(ringOfId));
      const still = rings.size === 2 ? null : rings.has('out') ? 'in' : 'out';
      const t0 = rig.clock;
      rig.map.move(to);
      const frames = [['start', rig.drawn()]];
      rig.run(t0 + 230); frames.push(['middle', rig.drawn()]);
      rig.run(t0 + 1000); const end = rig.drawn();
      frames.push(['end', end]);
      for (const [when, nodes] of frames) for (const [id, el] of nodes) {
        if (still && centreClosed.has(id) && ringOfId(id) === still && !el.classList.contains('next-lanes-more')) {
          assert.deepEqual(centre(el), centreClosed.get(id), `${tag} ${when}: ${id} on the still ring stays where it stands`);
        }
        if (when !== 'end' && !end.has(id)) assert.ok(unreachable(el), `${tag} ${when}: ${id} is going and cannot be pressed, focused or read out`);
      }
      assertWhole(rig, tag);
      const lane = [...end.values()].find(el => el.dataset.lane && el.dataset.mapout === undefined);
      if (lane) {
        rig.pressed.length = 0;
        lane.dispatchEvent(new rig.dom.window.MouseEvent('click', { bubbles: true }));
        assert.deepEqual(rig.pressed, [lane.dataset.lane], `${tag}: a shown lane opens`);
      }
    }
  }
});

test('moves (committed fleets): a move cut off halfway by another ends whole, and no frame draws a place that cannot be seen but can be pressed', () => {
  for (const [name, fleet] of Object.entries(RING_FLEETS)) for (const width of [440, 375]) {
    const rig = motionRig(fleet(), width);
    const keys = ['', ...[...rig.drawn().keys()].filter(id => rig.drawn().get(id).dataset.proj)];
    for (const first of keys) for (const second of keys) {
      if (first === second) continue;
      const tag = `${name} at ${width}, ${first || 'closed'} cut by ${second || 'closed'}`;
      rig.map.reset();
      rig.map.move(first); rig.run(rig.clock + 230);
      rig.map.move(second);
      for (let step = 0; step < 30; step += 1) {
        rig.run(rig.clock + 40);
        for (const [id, el] of rig.drawn()) assert.ok(parseFloat(el.style.opacity) > 0.01 || unreachable(el), `${tag}: ${id} is not hidden but pressable`);
      }
      assert.equal(rig.root.dataset.open, second, tag);
      assertWhole(rig, tag);
    }
  }
});

test('moves (two inner and two outer projects at 390): a +N that only one state has fades in and out in place and cannot be pressed while it goes, and the lanes it takes in go unreachable (F0, F4)', () => {
  const rig = motionRig(RING_FLEETS['two inner and two outer projects'](), 390);
  assert.equal(rig.drawn().get('+quiet'), undefined, 'the closed map has no +N');
  rig.map.move('pq');
  rig.run(230);
  const chip = rig.drawn().get('+quiet');
  assert.ok(chip && parseFloat(chip.style.opacity) > 0 && parseFloat(chip.style.opacity) < 1, 'opening Quarry fades the +N in');
  for (const id of ['q4', 'q5']) assert.ok(unreachable(rig.drawn().get(id)), `${id}, folded into +N, cannot be pressed while it goes`);
  rig.run(1000);
  assert.equal(rig.drawn().get('+quiet').style.opacity, '1');
  for (const id of ['q4', 'q5']) assert.equal(rig.drawn().get(id), undefined, `${id} is gone`);
  const t0 = rig.clock;
  rig.map.move('');
  rig.run(t0 + 230);
  const going = rig.drawn().get('+quiet');
  assert.ok(going && parseFloat(going.style.opacity) > 0 && parseFloat(going.style.opacity) < 1 && unreachable(going), 'closing fades the +N out, unreachable');
  rig.run(t0 + 1000);
  assert.equal(rig.drawn().get('+quiet'), undefined, 'and it is gone');
});

test('moves (two inner and two outer projects at 390): Quarry steps back for Atlas from Relay with its dots where they are; only its opacity changes (F3)', () => {
  const rig = motionRig(RING_FLEETS['two inner and two outer projects'](), 390);
  rig.map.move('pr'); rig.run(1000);
  const dotsOf = () => [...rig.drawn().get('pq').querySelectorAll('.next-lanes-sat')].map(dot => [dot.dataset.testid, dot.style.left, dot.style.top]);
  const before = { at: centre(rig.drawn().get('pq')), dots: dotsOf() };
  assert.equal(before.dots.length, 2);
  const t0 = rig.clock;
  rig.map.move('pa');
  for (const until of [t0 + 100, t0 + 230, t0 + 400]) {
    rig.run(until);
    const node = rig.drawn().get('pq');
    assert.ok(node && unreachable(node), `Quarry is stepping back at ${until - t0} ms`);
    assert.deepEqual({ at: centre(node), dots: dotsOf() }, before, `Quarry and its dots stand still at ${until - t0} ms`);
    assert.match(node.style.transform, /scale\(1\)$/);
  }
  rig.run(t0 + 1000);
  assert.equal(rig.drawn().get('pq'), undefined, 'Quarry is back once Atlas is open');
});

/* The map's look as the phone draws it (D2 to D16, LanesConstellation.tsx and GoalProgress.tsx at 485ba439). */
const fs = require('node:fs');
const path = require('node:path');
const { laneMarkNode } = require('../renderer/next/lanes');
const CSS = fs.readFileSync(path.join(__dirname, '../renderer/next/style.css'), 'utf8');
const cssRule = selector => {
  const found = new RegExp(`(?:^|[}\\n])${selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\{([^}]*)\\}`).exec(CSS);
  assert.ok(found, `rule ${selector}`);
  return found[1];
};

test('map look: the map asks for its ring\'s mark, a quiet place a quiet one; a busy inner lane has two goal rings, an outer one one, a quiet one a hairline (D3, D4)', () => {
  const specs = [];
  const dom = new JSDOM('<!doctype html><body></body>');
  const doc = dom.window.document;
  const map = createLanesMap({ doc, mark: spec => { specs.push(spec); return doc.createElement('span'); }, reduced: () => true, now: () => NOW });
  map.update(RING_FLEETS['two inner and two outer projects'](), 440);
  const of = id => specs.find(spec => (spec.project ? spec.project.project_id : spec.entry.lanes[0].lane.lane_id) === id);
  assert.deepEqual([of('pa').ring, of('pa').quiet], ['inner', false]);
  assert.deepEqual([of('pq').ring, of('pq').quiet], ['outer', true]);
  assert.deepEqual([of('q0').ring, of('q0').quiet], ['outer', true]);
  const circles = mark => [...mark.querySelectorAll('circle')].map(c => [c.getAttribute('class'), c.getAttribute('r'), c.getAttribute('stroke'), c.getAttribute('opacity')]);
  const inner = laneMarkNode(doc, { lane: { title: 'Atlas web' }, size: 46, on: true, fracs: [0.5, 0.25], map: 'inner' });
  assert.deepEqual(circles(inner), [['trk', '44', 'currentColor', '0.14'], ['trk', '35', 'currentColor', '0.14'], ['base', '44', 'currentColor', '0.22'],
    ['arc', '44', 'currentColor', '1'], ['base', '35', 'currentColor', '0.14'], ['arc', '35', 'currentColor', '0.6']]);
  assert.equal(laneMarkNode(doc, { lane: { title: 'Kites' }, size: 40, on: true, fracs: [0.5, 0.25], map: 'outer' }).querySelectorAll('circle.arc').length, 1);
  const quiet = laneMarkNode(doc, { lane: { title: 'Meadow' }, size: 40, on: false, map: 'outer', quiet: true });
  assert.ok(quiet.classList.contains('quiet') && !quiet.querySelector('circle'));
  const project = laneMarkNode(doc, { project: { title: 'Quarry', icon: 'cube' }, size: 40, map: 'outer', quiet: true });
  assert.ok(project.classList.contains('proj') && !project.querySelector('circle'));
  assert.match(cssRule('.next-lanes-mk.map .gly'), /width:42%/); assert.match(cssRule('.next-lanes-mk.map.quiet .gly'), /width:50%/);
  assert.match(cssRule('.next-lanes-mk.map.quiet'), /inset 0 0 0 1px/); assert.match(cssRule('.next-lanes-mk.map.proj'), /inset 0 0 0 1px/);
});

test('map look: a project\'s dotted round is r size/2+7 in a size+18 box and stays while it opens, when only its dots are hidden (D4, D5)', () => {
  const rig = motionRig(RING_FLEETS['two inner and two outer projects'](), 440);
  const halo = () => rig.drawn().get('pa').querySelector('svg.halo');
  const size = parseFloat(rig.drawn().get('pa').querySelector('.next-lanes-ring').style.width);
  assert.equal(halo().getAttribute('width'), String(size + 18));
  assert.equal(halo().querySelector('circle').getAttribute('r'), String(size / 2 + 7));
  rig.map.move('pa'); rig.run(20);
  assert.ok(rig.drawn().get('pa') && halo(), 'the round is drawn while Atlas opens');
  assert.equal(rig.drawn().get('pa').querySelectorAll('.next-lanes-sat').length, 0, 'its dots are hidden');
  assert.match(cssRule('.next-lanes-ring .halo'), /left:-9px;top:-9px/);
});

test('map look: dots, ages, names, +N, the connector name, the needs-you mark, the hub and the circles take the phone\'s metrics (D6, D7, D9 to D16)', () => {
  assert.match(cssRule('.next-lanes-sat'), /background:var\(--clear\);border:1px solid/);
  assert.match(cssRule('.next-lanes-sat.busy'), /border:0/);
  assert.match(cssRule('.next-lanes-sat.live'), /1\.1s linear/);
  assert.match(cssRule('.next-lanes-lbl .age'), /font-size:9px;line-height:12px;letter-spacing:1px;text-transform:uppercase/);
  assert.match(cssRule('.next-lanes-lbl .age.working'), /color:var\(--accent\)/);
  assert.match(cssRule('.next-lanes-lbl strong'), /font-size:13px/);
  assert.match(cssRule('.next-lanes-node.rim .next-lanes-lbl'), /width:78px/);
  assert.match(cssRule('.next-lanes-node.rim .next-lanes-lbl strong'), /font-size:12px/);
  assert.match(cssRule('.next-lanes-node.proj .next-lanes-lbl'), /width:100px;margin-top:13px/);
  assert.match(cssRule('.next-lanes-node.big .next-lanes-lbl'), /width:124px/);
  assert.match(CSS, /\.next-lanes-more\{border:1px dashed var\(--dim\);background:var\(--surface\);color:var\(--text\)/, 'the map\'s +N');
  assert.match(cssRule('.next-lanes-arc'), /font-size:10\.5px;font-weight:700;.*letter-spacing:1\.4px;.*width:80px/);
  assert.match(cssRule('.next-lanes-q'), /width:15px;height:15px/);
  assert.match(cssRule('.next-lanes-hub'), /1\.5px color-mix\(in srgb,var\(--accent\) 75%,var\(--clear\)\),0 0 7px/);
  assert.match(cssRule('.next-lanes-links .orb'), /opacity:\.16/);
  assert.match(CSS, /\.next-lanes-links \.orb\.outer\{opacity:\.13\}/);
  assert.match(cssRule('.next-lanes-links .link.working'), /stroke-dasharray:5 6/);
  assert.match(CSS, /@keyframes next-lanes-march\{to\{stroke-dashoffset:-11\}\}/);
});

test('map look: a lane of an open project shows its own age, a working one in the working colour, and an inner lane is spoken with that word (D7, D8)', () => {
  const { readableAge } = require('../pentacle-chat-core/src/services/readableLanes.ts');
  const at = minutes => new Date(NOW - minutes * 60e3).toISOString();
  const lane = (id, title, cls, minutes, project) => ({ lane: { lane_id: id, title, project_id: project }, source: { lane_id: id, title }, cls, question: false, stamp: at(minutes) });
  const entries = readableLaneEntries({ projects: [{ project_id: 'pz', title: 'Lamplight', icon: 'eye', version: 1, lanes: ['z0', 'z1'] }] },
    [lane('z0', 'Lamp wicks', 'working', 10, 'pz'), lane('z1', 'Lamp oil', 'moving', 180, 'pz'), lane('w0', 'Garden', 'working', 5), lane('q0', 'Meadow', 'idle', 600)]);
  const rig = motionRig(entries, 440);
  assert.equal(rig.drawn().get('pz').querySelector('.age').textContent, `${readableAge(at(10), NOW)} ago`);
  rig.map.move('pz'); rig.run(1000);
  const z0 = rig.drawn().get('z0'), z1 = rig.drawn().get('z1');
  assert.equal(z1.querySelector('.age').textContent, `${readableAge(at(180), NOW)} ago`, 'the moving lane shows its own age, not its project\'s');
  assert.notEqual(z1.querySelector('.age').textContent, z0.querySelector('.age').textContent);
  assert.ok(z0.querySelector('.age').classList.contains('working') && !z1.querySelector('.age').classList.contains('working'));
  assert.equal(z1.getAttribute('aria-label'), `Lamp oil, ${z1.querySelector('.age').textContent}`);
  assert.equal(rig.drawn().get('q0').getAttribute('aria-label'), 'Meadow', 'an outer lane is spoken by its name');
});

test('map look: a fleet with no projects on one ring draws its 52 places and the faint ellipse; with projects there is none; the working link keeps its dashes under reduced motion; +N is N more lanes (D2, D13)', () => {
  const lanes = [0, 1, 2].map(i => ({ lane: { lane_id: `w${i}`, title: FLEET_WORDS[i] }, source: { lane_id: `w${i}`, title: FLEET_WORDS[i] }, cls: 'working', question: false, stamp: '2026-12-15T05:00:00Z' }));
  const single = mount({ reduced: true, entries: readableLaneEntries({ projects: [] }, lanes) });
  assert.ok(single.root.querySelector('[data-testid="next-lanes-map-ellipse"]'));
  assert.ok([...single.root.querySelectorAll('.next-lanes-node')].every(node => node.classList.contains('big')));
  const links = [...single.root.querySelectorAll('.next-lanes-links .link')];
  assert.ok(links.length && links.every(link => link.classList.contains('working') && !link.classList.contains('march')));
  const projects = mount({ reduced: true, entries: RING_FLEETS['two inner and two outer projects']() });
  assert.equal(projects.root.querySelector('[data-testid="next-lanes-map-ellipse"]'), null);
  const crowded = motionRig(RING_FLEETS['two inner and two outer projects'](), 390);
  crowded.map.move('pq'); crowded.run(1000);
  const chip = crowded.drawn().get('+quiet');
  assert.equal(chip.getAttribute('aria-label'), `${chip.dataset.more.split(' ').length} more lanes`);
});

test('F5: a move whose last frames never come still ends on its own, a move length plus a margin after it starts, exactly as when every frame comes; a replaced or destroyed move\'s finish does nothing', () => {
  // Frames run only up to halfway; later ones are withheld. Timers are by hand.
  const fakeTimers = () => {
    const pending = new Map();
    let next = 1;
    return {
      all: [],
      setTimeout(fn, ms) { const id = next++; pending.set(id, { fn, ms }); this.all.push(fn); return id; },
      clearTimeout(id) { pending.delete(id); },
      fire(limit) { for (const [id, job] of [...pending]) if (job.ms <= limit) { pending.delete(id); job.fn(); } },
      get size() { return pending.size; },
    };
  };
  for (const [name, fleet] of Object.entries(RING_FLEETS)) for (const width of [440, 375]) {
    const entries = fleet();
    // The reference ends the same move the usual way: every frame arrives.
    const frames = [];
    let refClock = 0;
    const reference = mount({ reduced: false, schedule: fn => frames.push(fn), stamp: () => refClock, timers: fakeTimers(), entries });
    reference.map.update(entries, width);
    const endAt = key => { reference.map.reset(); refClock = 0; if (key) { reference.map.move(key); for (; frames.length; refClock += 20) frames.shift()(refClock); } };
    const keys = Object.keys(reference.map.states.plans).sort();
    for (const first of keys) for (const second of keys) {
      if (first === second) continue;
      const tag = `${name} at ${width}, ${first || 'closed'} to ${second || 'closed'}`;
      const queue = [];
      let clock = 0;
      const timers = fakeTimers();
      const pressed = [];
      const rig = mount({ reduced: false, schedule: fn => queue.push(fn), stamp: () => clock, timers, entries, onLane: id => pressed.push(id) });
      rig.map.update(entries, width);
      if (first) { rig.map.move(first); for (clock = 0; queue.length; clock += 20) queue.shift()(clock); }
      clock = 0;
      endAt(second);
      rig.map.move(second);
      for (clock = 0; clock <= 230; clock += 20) if (queue.length) queue.shift()(clock);
      queue.length = 0;
      assert.equal(rig.root.dataset.open, 'moving', `${tag}: halfway it is still moving`);
      timers.fire(MOVE_MS + 200);
      assert.equal(rig.root.dataset.open, second, `${tag}: it ends open on its target with no further frame`);
      assert.equal(rig.root.innerHTML, reference.root.innerHTML, `${tag}: it ends exactly as the end state is drawn`);
      assert.equal(timers.size, 0, `${tag}: no finish is left armed`);
      for (const el of rig.root.querySelectorAll('.next-lanes-node')) {
        assert.ok(!el.disabled && el.getAttribute('aria-hidden') === null && el.dataset.back === undefined, `${tag}: ${el.dataset.lane || el.dataset.proj || 'chip'} can be pressed and is read out`);
      }
      const lane = rig.root.querySelector('.next-lanes-node[data-lane]');
      if (lane) {
        lane.dispatchEvent(new rig.dom.window.MouseEvent('click', { bubbles: true }));
        assert.equal(pressed.at(-1), lane.dataset.lane, `${tag}: a settled lane opens when pressed`);
      }
      rig.dom.window.close();
    }
    reference.dom.window.close();
  }

  const timers = fakeTimers();
  const queue = [];
  const rig = mount({ reduced: false, schedule: fn => queue.push(fn), stamp: () => 0, timers, entries: ringsEntries() });
  rig.map.move('pa');
  const stale = timers.all.at(-1);
  rig.map.move('pb');
  assert.equal(timers.size, 1, 'a replaced move\'s finish is cleared');
  const before = rig.root.innerHTML;
  stale();
  assert.equal(rig.root.innerHTML, before, 'the replaced move\'s finish, run late anyway, changes nothing');
  assert.equal(rig.root.dataset.open, 'moving', 'and the newer move is still under way');
  rig.map.destroy();
  assert.equal(timers.size, 0, 'destroying the map clears the finish');
  rig.dom.window.close();
});

test('F0: a +N shown at one end only stands at that end\'s place with that end\'s count for the whole move, in both directions, at 390 and 402', () => {
  const chipsOf = (states, key) => new Map(((states.plans[key] || states.plans['']).outer || []).filter(place => place.kind === 'more').map(place => [`+${place.tone}`, place]));
  const shown = (states, key, id) => chipsOf(states, key).has(id) && !new Set(states.back[key] || []).has(id);
  let crossings = 0;
  for (const [name, fleet] of Object.entries(RING_FLEETS)) for (const width of [390, 402]) {
    const states = lanesMapStates(fleet(), width);
    const keys = Object.keys(states.plans);
    for (const from of keys) for (const to of keys) {
      if (from === to) continue;
      for (const id of new Set([...chipsOf(states, from).keys(), ...chipsOf(states, to).keys()])) {
        const atA = shown(states, from, id), atB = shown(states, to, id);
        if (!atA && !atB) continue;
        const want = atB ? chipsOf(states, to).get(id) : chipsOf(states, from).get(id);
        if (atA !== atB && chipsOf(states, from).has(id) && chipsOf(states, to).has(id)) crossings += 1;
        for (const t of [0, 0.25, 0.5, 0.75, 0.99]) {
          const chip = mapFrame(states, from, to, t).chips.find(item => `+${item.tone}` === id);
          if (!chip) continue;
          const tag = `${name} at ${width}, ${from || 'closed'} to ${to || 'closed'}, ${id} at t=${t}`;
          assert.deepEqual({ x: chip.x, y: chip.y, ids: chip.ids }, { x: want.x, y: want.y, ids: want.ids }, tag);
        }
      }
    }
  }
  assert.ok(crossings > 0, 'some +N is shown at one end and stepped back at the other');
});

test('F1: an outer project whose one shown lane draws no line still shows its name where the plan puts it, at 402, 430 and 440', () => {
  const entries = fleetOf([solo('w0', 'working', 0), ...quietSolos(5)], [{ id: 'po', title: 'Orchard', lanes: [solo('o0', 'idle', 5, 'Orchard north')] }]);
  for (const width of [402, 430, 440]) {
    const states = lanesMapStates(entries, width);
    const name = states.names.po;
    assert.ok(name, `the plan names Orchard at ${width}`);
    const plan = states.plans.po;
    const rig = mount({ reduced: true, entries });
    rig.map.update(entries, width);
    rig.map.move('po');
    const drawn = [...rig.root.querySelectorAll('.next-lanes-arc')];
    assert.deepEqual(drawn.map(node => node.textContent), ['Orchard'], `the page shows the name at ${width}`);
    assert.deepEqual({ left: drawn[0].style.left, top: drawn[0].style.top }, { left: `${plan.cx + name.x}px`, top: `${plan.cy + name.y}px` });
    rig.dom.window.close();
    const frame = mapFrame(states, 'po', 'po', 1);
    assert.deepEqual(frame.arcs, [], `Orchard draws no line at ${width}`);
    assert.deepEqual((frame.names || []).map(item => ({ title: item.title, x: item.x, y: item.y, opacity: item.opacity })),
      [{ title: 'Orchard', x: plan.cx + name.x, y: plan.cy + name.y, opacity: 1 }], `the frame draws the name at ${width}`);
  }
});

test('F17: a quiet lane of an opened inner project on a ring of 52 is drawn muted on the card, not with the phone\'s green rings (D19, not copied)', () => {
  const { laneMarkNode } = require('../renderer/next/lanes');
  const entries = fleetOf([], [{ id: 'pz', title: 'Zinnia', lanes: [solo('z0', 'working', 0, 'Zinnia busy'), solo('z1', 'idle', 5, 'Zinnia quiet')] }]);
  const dom = new JSDOM('<!doctype html><body></body>');
  const doc = dom.window.document;
  const map = createLanesMap({ doc, mark: spec => laneMarkNode(doc, { ...spec, lane: spec.lane || (spec.entry.lanes[0] && spec.entry.lanes[0].lane), map: spec.ring, fracs: spec.on ? [0.5, 0.25] : [] }), reduced: () => true, now: () => NOW });
  doc.body.appendChild(map.el);
  map.update(entries, 440);
  map.move('pz');
  assert.equal(map.states.plans.pz.size, 52, 'the opened inner ring is of 52');
  const mark = id => map.el.querySelector(`.next-lanes-node[data-lane="${id}"] .next-lanes-mk`);
  assert.ok(mark('z1').classList.contains('quiet') && !mark('z1').classList.contains('on'), 'the quiet member is a quiet mark');
  assert.equal(mark('z1').querySelectorAll('circle').length, 0, 'it has no goal rings');
  assert.ok(mark('z0').classList.contains('on') && mark('z0').querySelectorAll('circle.arc').length > 0, 'the busy member keeps its rings');
  dom.window.close();
});
