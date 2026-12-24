'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { FLY_MS, POP_MS, PUSH_MS, bezier, createStackMotion, ease, stackPoses } = require('../renderer/next/lanes_motion');

const close = (actual, expected, message) => assert.ok(Math.abs(actual - expected) < 1e-6, `${message || ''} ${actual} vs ${expected}`);

test('motion: lengths and the curve are the phone\'s, push 430, pop 340, mark 460, cubic-bezier(0.2, 0.8, 0.2, 1)', () => {
  assert.deepEqual([PUSH_MS, POP_MS, FLY_MS], [430, 340, 460]);
  close(ease(0), 0); close(ease(1), 1);
  assert.ok(ease(0.2) > 0.2, 'the curve starts fast');
  assert.ok(ease(0.5) > 0.5 && ease(0.5) < 1);
  const linear = bezier(0, 0, 1, 1);
  close(linear(0.37), 0.37, 'a straight curve is the identity');
});

test('motion: going in, the screen beneath grows 1 to 1.55 and is gone at 65%; the new one grows 0.8 to 1 and is whole at 60%', () => {
  const start = stackPoses('push', 0), mid = stackPoses('push', 0.65), end = stackPoses('push', 1);
  assert.deepEqual(start, { under: { scale: 1, opacity: 1 }, over: { scale: 0.8, opacity: 0 } });
  close(end.under.scale, 1.55); close(end.under.opacity, 0);
  close(end.over.scale, 1); close(end.over.opacity, 1);
  close(mid.under.opacity, 0, 'beneath is gone by 65%');
  close(stackPoses('push', 0.6).over.opacity, 1, 'new is whole by 60%');
  assert.ok(stackPoses('push', 0.3).under.opacity > 0 && stackPoses('push', 0.3).under.opacity < 1);
});

test('motion: going back is the same two poses run the other way', () => {
  for (const p of [0, 0.25, 0.5, 0.9, 1]) {
    const back = stackPoses('pop', p), forward = stackPoses('push', 1 - p);
    close(back.under.scale, forward.under.scale); close(back.under.opacity, forward.under.opacity);
    close(back.over.scale, forward.over.scale); close(back.over.opacity, forward.over.opacity);
  }
});

// Timers by hand, so no test waits on real time: `tick` moves their clock and runs what is due, in order.
function handTimers() {
  const pending = new Map();
  let next = 1, now = 0;
  return {
    setTimeout(fn, ms) { const id = next++; pending.set(id, { fn, at: now + ms }); return id; },
    clearTimeout(id) { pending.delete(id); },
    tick(ms) {
      now += ms;
      for (;;) {
        const due = [...pending].filter(([, job]) => job.at <= now).sort((a, b) => a[1].at - b[1].at)[0];
        if (!due) return;
        pending.delete(due[0]);
        due[1].fn();
      }
    },
  };
}

function rig() {
  const dom = new JSDOM('<!doctype html><body><div id="root"></div></body>');
  const doc = dom.window.document, root = doc.getElementById('root');
  let frames = [], clock = 0;
  const timers = handTimers();
  const motion = createStackMotion({ doc, reduced: () => false, schedule: fn => frames.push(fn), stamp: () => clock, timers });
  const advance = ms => { clock += ms; const run = frames; frames = []; for (const fn of run) fn(clock); };
  const screen = name => { const node = doc.createElement('section'); node.dataset.name = name; return node; };
  return { dom, doc, root, motion, advance, screen, timers, pending: () => frames.length };
}

test('motion: a push stacks both screens, ends with only the new one in place and no leftovers, in the stated time', () => {
  const { root, motion, advance, screen } = rig();
  const outgoing = screen('home'), incoming = screen('lane');
  root.appendChild(incoming);
  const state = motion.run({ root, kind: 'push', incoming, outgoing, point: { x: 40, y: 60 } });
  assert.ok(state);
  const stack = root.querySelector('[data-testid="next-lanes-stack"]');
  assert.equal(stack.dataset.motion, 'push'); assert.equal(stack.dataset.ms, '430');
  assert.equal(stack.children.length, 2);
  assert.equal(outgoing.style.pointerEvents, 'none');
  assert.equal(outgoing.style.transformOrigin, '40px 60px');
  advance(215);
  assert.ok(motion.running, 'still running at half time');
  assert.ok(parseFloat(outgoing.style.transform.slice(6)) > 1);
  advance(216);
  assert.equal(motion.running, null);
  assert.equal(root.querySelector('[data-testid="next-lanes-stack"]'), null);
  assert.deepEqual([...root.children].map(node => node.dataset.name), ['lane']);
  assert.equal(incoming.style.cssText, '');
});

test('motion: a second press settles the first at once, and reduced motion replaces the screen with no movement', () => {
  const { root, motion, screen, doc } = rig();
  const a = screen('a'), b = screen('b'), c = screen('c');
  root.appendChild(b);
  motion.run({ root, kind: 'push', incoming: b, outgoing: a });
  root.appendChild(c);
  motion.run({ root, kind: 'push', incoming: c, outgoing: b });
  assert.equal(root.querySelectorAll('[data-testid="next-lanes-stack"]').length, 1, 'one stack at a time');
  motion.settle();
  assert.deepEqual([...root.children].map(node => node.dataset.name), ['c']);
  const still = createStackMotion({ doc, reduced: () => true });
  const d = screen('d'); root.appendChild(d);
  assert.equal(still.run({ root, kind: 'push', incoming: d, outgoing: c }), null);
  assert.equal(root.querySelector('[data-testid="next-lanes-stack"]'), null);
});

// F14: the mark flies on its own 460 ms clock; the push ending at 430 does not cut it short, and an interruption still does.
function flyRig() {
  const parts = rig();
  const { doc, root, motion, screen } = parts;
  const box = (left, top, size) => ({ left, top, width: size, height: size });
  const source = doc.createElement('span'), target = doc.createElement('span');
  source.getBoundingClientRect = () => box(10, 20, 36);
  target.getBoundingClientRect = () => box(110, 70, 34);
  doc.body.append(source, target);
  const outgoing = screen('home'), incoming = screen('lane');
  root.appendChild(incoming);
  motion.run({ root, kind: 'push', incoming, outgoing, mark: { source, target } });
  return { ...parts, target, incoming, flyer: () => doc.querySelector('[data-testid="next-lanes-flying-mark"]') };
}

test('motion: after a push ends at 430 the mark is still flying at 440 and lands after 460', () => {
  const { motion, advance, target, flyer } = flyRig();
  advance(431);
  assert.equal(motion.running, null, 'the push has ended');
  advance(9);
  assert.ok(flyer(), 'the mark is still flying at 440');
  assert.equal(target.style.visibility, 'hidden', 'the head mark waits for it');
  const at440 = flyer().style.transform;
  advance(10);
  assert.notEqual(flyer().style.transform, at440, 'it keeps moving');
  advance(11);
  assert.equal(flyer(), null, 'it has landed after 460');
  assert.equal(target.style.visibility, '');
});

test('motion: a new press or a settle during the last 30 ms of the flight still cancels it at once', () => {
  for (const interrupt of ['settle', 'run']) {
    const { motion, advance, target, flyer, root, screen, incoming } = flyRig();
    advance(440);
    assert.ok(flyer());
    if (interrupt === 'settle') motion.settle();
    else { const next = screen('goal'); root.appendChild(next); motion.run({ root, kind: 'push', incoming: next, outgoing: incoming }); }
    assert.equal(flyer(), null, `${interrupt} cancels the flight`);
    assert.equal(target.style.visibility, '');
  }
});

test('motion: a landing whose frames stop after 440 still ends on its own clock: the head mark is shown and no flying mark is left', () => {
  const { motion, advance, target, flyer, timers } = flyRig();
  advance(431);
  advance(9);
  assert.equal(motion.running, null);
  assert.ok(flyer(), 'still landing at 440');
  // No frame comes after 440 (the window was hidden): only the landing's own timer is left.
  timers.tick(FLY_MS + 100);
  assert.ok(flyer(), 'its clock is the flight\'s length plus a margin');
  timers.tick(30);
  assert.equal(flyer(), null, 'no flying mark is left');
  assert.equal(target.style.visibility, '', 'the head mark is shown');
});

test('motion: a cancelled landing\'s timer does nothing to the next flight', () => {
  const first = flyRig();
  first.advance(440);
  first.motion.settle();
  assert.equal(first.flyer(), null);
  first.timers.tick(FLY_MS + 50);
  const second = flyRig();
  second.timers.tick(FLY_MS + 50);
  assert.ok(second.flyer(), 'the second flight is still in the air after the first one\'s time');
  second.motion.settle();
});

test('motion: a pressed lane\'s mark flies to the head mark in 460 ms, the head mark stays hidden until it lands, and the flyer is removed', () => {
  const { doc, root, motion, advance, screen } = rig();
  const box = (left, top, size) => ({ left, top, width: size, height: size });
  const source = doc.createElement('span'), target = doc.createElement('span');
  source.getBoundingClientRect = () => box(10, 20, 36);
  target.getBoundingClientRect = () => box(110, 70, 34);
  doc.body.append(source, target);
  const outgoing = screen('home'), incoming = screen('lane');
  root.appendChild(incoming);
  motion.run({ root, kind: 'push', incoming, outgoing, mark: { source, target } });
  const flyer = doc.querySelector('[data-testid="next-lanes-flying-mark"]');
  assert.ok(flyer); assert.equal(flyer.dataset.ms, '460');
  assert.equal(target.style.visibility, 'hidden');
  advance(230);
  assert.match(flyer.style.transform, /translate\(.*\) scale\(/);
  advance(231);
  assert.equal(doc.querySelector('[data-testid="next-lanes-flying-mark"]'), null);
  assert.equal(target.style.visibility, '');
  assert.equal(root.querySelector('[data-testid="next-lanes-stack"]'), null);
});

test('F5b: a push or back whose last frames never come still ends on its own, its length plus a margin after it starts; a replaced run\'s finish does nothing', () => {
  for (const kind of ['push', 'pop']) {
    const dom = new JSDOM('<!doctype html><body><div id="root"></div></body>');
    const doc = dom.window.document, root = doc.getElementById('root');
    const pending = new Map();
    const armed = [];
    let next = 1, clock = 0, frames = [], done = 0;
    const timers = { setTimeout(fn, ms) { const id = next++; pending.set(id, { fn, ms }); armed.push(ms); return id; }, clearTimeout(id) { pending.delete(id); } };
    const fire = () => { for (const [id, job] of [...pending]) { pending.delete(id); job.fn(); } };
    const motion = createStackMotion({ doc, reduced: () => false, schedule: fn => frames.push(fn), stamp: () => clock, timers, onDone: () => { done += 1; } });
    const screen = name => { const node = doc.createElement('section'); node.dataset.name = name; node.appendChild(doc.createElement('button')); return node; };
    const outgoing = screen('home'), incoming = screen('lane');
    root.appendChild(incoming);
    motion.run({ root, kind, incoming, outgoing, point: { x: 40, y: 60 } });
    // Frames come up to 230 ms, then never again.
    for (clock = 0; clock <= 230; clock += 20) { const run = frames; frames = []; for (const fn of run) fn(clock); }
    frames = [];
    assert.ok(motion.running, `${kind}: still running at 230 ms`);
    fire();
    assert.equal(motion.running, null, `${kind}: it has ended`);
    assert.equal(root.querySelector('[data-testid="next-lanes-stack"]'), null, `${kind}: no stack is left`);
    assert.deepEqual([...root.children], [incoming], `${kind}: one screen is left, in place`);
    assert.equal(root.dataset.motion, '', `${kind}: data-motion is empty`);
    assert.equal(incoming.style.cssText, '', `${kind}: the screen keeps no pose and can be pressed`);
    assert.equal(incoming.classList.contains('next-lanes-screen'), false);
    assert.equal(done, 1, `${kind}: onDone runs once`);
    assert.equal(pending.size, 0, `${kind}: no finish is left armed`);
    assert.deepEqual(armed, [(kind === 'push' ? PUSH_MS : POP_MS) + 120], `${kind}: it was one finish, its length plus 120 ms`);

    // A run replaced by another: the first one's finish is cleared, and run late anyway it changes nothing.
    const third = screen('goal');
    root.replaceChildren(third);
    motion.run({ root, kind, incoming: third, outgoing: incoming });
    const [[, first]] = [...pending];
    const fourth = screen('item');
    root.replaceChildren(fourth);
    motion.run({ root, kind, incoming: fourth, outgoing: third });
    assert.equal(pending.size, 1, `${kind}: the replaced run's finish is cleared`);
    const before = root.innerHTML, ran = done;
    first.fn();
    assert.equal(root.innerHTML, before, `${kind}: the replaced run's finish, run late, changes nothing`);
    assert.equal(done, ran, `${kind}: and does not end the newer run`);
    assert.ok(motion.running, `${kind}: the newer run is still under way`);
    motion.settle();
    assert.equal(pending.size, 0, `${kind}: settling clears the finish`);
    dom.window.close();
  }
});
