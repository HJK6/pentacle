'use strict';

// The lanes map test rig, shared by next_lanes_map.test.js and next_lanes_map_moves.test.js: a mounted map, its readers and
// the committed ring fleets. Moved out of next_lanes_map.test.js unchanged, so both files walk the same fleets.
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { normalizeWorkLanesInventory } = require('../../pentacle-chat-core/src/services/workLanes.ts');
const { readableLaneEntries } = require('../../pentacle-chat-core/src/services/lanesMap.ts');
const { laneEntries, laneInputs } = require('../../renderer/next/lanes_input');
const { MAP_WIDTH, createLanesMap } = require('../../renderer/next/lanes_map');
const frame = require('../fixtures/lanes_input_frame.json');

const inventory = normalizeWorkLanesInventory(frame);
const entriesOf = () => laneEntries(inventory, laneInputs(inventory.lanes, {}));
const NOW = Date.parse('2026-12-15T06:00:00Z');

function mount({ reduced = true, onLane, onMore, schedule, stamp, timers, entries = entriesOf(), width = MAP_WIDTH } = {}) {
  const dom = new JSDOM('<!doctype html><body></body>');
  const doc = dom.window.document;
  globalThis.window = dom.window;
  const mark = ({ size, project, lane }) => { const span = doc.createElement('span'); span.className = 'mark'; span.dataset.size = String(size); span.dataset.kind = project ? 'project' : 'lane'; span.dataset.title = (project || lane || {}).title || ''; return span; };
  const map = createLanesMap({ doc, mark, reduced: () => reduced, now: () => NOW, onLane, onMore, schedule, stamp, timers });
  doc.body.appendChild(map.el);
  map.update(entries, width);
  return { dom, doc, map, root: map.el };
}

const centre = el => ({ x: parseFloat(el.style.left), y: parseFloat(el.style.top) });

/* Rings hold still: two inner projects, two outer ones and two busy lanes outside. */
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

/**
 * A map with motion on and a hand-driven clock, and readers of what is drawn. `run` brings every frame up to a moment; `jump`
 * brings only the frame at that moment, for a setup move whose frames no check reads: each frame redraws the whole map from
 * its moment alone, so the map stands exactly where `run` leaves it.
 */
function motionRig(entries, width) {
  const queue = [], pressed = [];
  let clock = 0;
  const rig = mount({ reduced: false, schedule: fn => queue.push(fn), stamp: () => clock, entries, width, onLane: id => pressed.push(id) });
  const run = until => { while (queue.length && clock < until) { clock = Math.min(until, clock + 20); queue.shift()(clock); } };
  const jump = until => { if (queue.length && clock < until) { clock = until; queue.shift()(clock); } };
  const idOf = el => el.dataset.lane || el.dataset.proj || (el.dataset.more !== undefined ? `+${el.classList.contains('busy') ? 'busy' : 'quiet'}` : null);
  const drawn = () => new Map([...rig.root.querySelectorAll('.next-lanes-node')].map(el => [idOf(el), el]));
  return { ...rig, pressed, run, jump, drawn, idOf, get clock() { return clock; } };
}
const unreachable = el => el.disabled === true && el.tabIndex === -1 && el.getAttribute('aria-hidden') === 'true' && el.dataset.back !== undefined;
/** After a move every drawn place is whole: full opacity, unit scale, its name shown, and pressable. */
function assertWhole(rig, tag, nodes = rig.drawn()) {
  for (const [id, el] of nodes) {
    assert.equal(el.style.opacity, '1', `${tag}: ${id} ends at full opacity`);
    if (el.dataset.more === undefined) {
      assert.match(el.style.transform, /scale\(1\)$/, `${tag}: ${id} ends at unit scale`);
      assert.equal(el.querySelector('.next-lanes-lbl').style.opacity, '1', `${tag}: ${id} ends with its name`);
    }
    assert.ok(!el.disabled && el.getAttribute('aria-hidden') === null && el.dataset.back === undefined && el.tabIndex !== -1 || el.classList.contains('next-lanes-hub'),
      `${tag}: ${id} ends pressable`);
  }
}

module.exports = { inventory, entriesOf, NOW, mount, centre, ringsEntries, fleetOf, FLEET_WORDS, solo, quietSolos, atlas, beacon, RING_FLEETS, motionRig, unreachable, assertWhole };
