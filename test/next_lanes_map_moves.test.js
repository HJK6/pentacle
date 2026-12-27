'use strict';

// The two walks over every directed pair of the committed ring fleets at 440 and 375, moved whole, titles unchanged, out of
// next_lanes_map.test.js so neither file nears the per-file limit. The rig and the fleets are the shared ones.
const test = require('node:test');
const assert = require('node:assert/strict');
const { centre, RING_FLEETS, motionRig, unreachable, assertWhole } = require('./helpers/lanes_map_rig');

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
      rig.map.move(from); rig.jump(rig.clock + 1000);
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
      assertWhole(rig, tag, end);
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
      rig.map.move(first); rig.jump(rig.clock + 230);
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

test('an outer lane keeps the pressed mark through a project switch and the final frame', () => {
  const rig = motionRig(RING_FLEETS['the rings fleet'](), 440);
  try {
    rig.map.move('pa');
    rig.jump(600);
    rig.map.move('pb');
    const lane = [...rig.drawn().values()].find(el => el.dataset.lane && el.classList.contains('rim') && !el.disabled);
    const mark = lane.querySelector('.mark');
    lane.focus();
    mark.dispatchEvent(new rig.dom.window.MouseEvent('mousedown', { bubbles: true }));
    for (const at of [660, 830, 1200]) {
      rig.jump(at);
      assert.equal(rig.drawn().get(lane.dataset.lane), lane);
      assert.equal(lane.querySelector('.mark'), mark);
      assert.equal(rig.doc.activeElement, lane);
    }
    mark.dispatchEvent(new rig.dom.window.MouseEvent('mouseup', { bubbles: true }));
    mark.click();
    assert.deepEqual(rig.pressed, [lane.dataset.lane]);
  } finally {
    rig.map.destroy();
    rig.dom.window.close();
  }
});

test('a stationary inner lane keeps the pressed mark when its age changes during an outer move', () => {
  const { JSDOM } = require('jsdom');
  const { createLanesMap } = require('../renderer/next/lanes_map');
  const dom = new JSDOM('<body></body>');
  const doc = dom.window.document;
  const entries = RING_FLEETS['two outer projects']();
  const start = Date.parse(entries.find(entry => entry.id === 'w0').stamp);
  let elapsed = 0, frame;
  const pressed = [];
  const map = createLanesMap({
    doc, mark: () => doc.createElement('i'), onLane: id => pressed.push(id),
    now: () => start + 119900 + elapsed, stamp: () => elapsed, schedule: fn => { frame = fn; },
  });
  try {
    doc.body.appendChild(map.el);
    map.update(entries, 440);
    map.move('pq');
    const current = () => map.el.querySelector('button[data-lane="w0"]');
    const lane = current(), mark = lane.querySelector('.next-lanes-ring i');
    assert.equal(lane.querySelector('.age').textContent, '1m ago');
    lane.focus();
    mark.dispatchEvent(new dom.window.MouseEvent('mousedown', { bubbles: true }));
    elapsed = 200;
    frame(elapsed);
    assert.equal(current().querySelector('.age').textContent, '2m ago');
    assert.match(current().getAttribute('aria-label'), /2m ago/);
    assert.equal(mark.isConnected, true, 'the age update must keep the pressed mark attached');
    assert.equal(doc.activeElement, lane);
    mark.dispatchEvent(new dom.window.MouseEvent('mouseup', { bubbles: true }));
    mark.click();
    assert.deepEqual(pressed, ['w0']);
  } finally {
    map.destroy();
    dom.window.close();
  }
});
