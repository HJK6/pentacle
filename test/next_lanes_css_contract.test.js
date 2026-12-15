'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const read = name => fs.readFileSync(path.join(__dirname, '..', 'renderer', 'next', name), 'utf8');
const css = read('style.css');

// The screen stack and the lane icon ring are drawn by script; a class with no rule draws nothing, which unit tests on a bare document cannot see.
test('every class the lanes script draws for the screen stack and the icon ring has a style rule', () => {
  const motion = read('lanes_motion.js'), lanes = read('lanes.js');
  const classes = new Set();
  // next-lanes-flying is a marker only; the flying mark is styled inline.
  for (const match of motion.matchAll(/(?:className = |classList\.add\()'(next-lanes-(?:stack|screen))'/g)) classes.add(match[1]);
  for (const match of lanes.matchAll(/'(next-lane-icon-ring|next-lanes-parked-reason)'/g)) classes.add(match[1]);
  assert.ok(classes.has('next-lanes-stack') && classes.has('next-lanes-screen') && classes.has('next-lane-icon-ring'), [...classes].join(' '));
  for (const name of classes) assert.ok(new RegExp(`\\.${name}[{,. :]`).test(css), `${name} has no rule in style.css`);
});

test('the screen stack keeps both screens inside the card, one over the other', () => {
  const stack = css.match(/\.next-lanes-stack\{([^}]*)\}/);
  const screen = css.match(/\.next-lanes-screen\{([^}]*)\}/);
  assert.ok(stack && /overflow:hidden/.test(stack[1]) && /position:relative/.test(stack[1]));
  assert.ok(screen && /position:absolute/.test(screen[1]) && /inset:0/.test(screen[1]));
});
