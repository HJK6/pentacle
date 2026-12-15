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

function rig() {
  const dom = new JSDOM('<!doctype html><body><div id="root"></div></body>');
  const doc = dom.window.document, root = doc.getElementById('root');
  let frames = [], clock = 0;
  const motion = createStackMotion({ doc, reduced: () => false, schedule: fn => frames.push(fn), stamp: () => clock });
  const advance = ms => { clock += ms; const run = frames; frames = []; for (const fn of run) fn(clock); };
  const screen = name => { const node = doc.createElement('section'); node.dataset.name = name; return node; };
  return { dom, doc, root, motion, advance, screen, pending: () => frames.length };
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
