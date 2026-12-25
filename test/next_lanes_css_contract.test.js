'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const read = name => fs.readFileSync(path.join(__dirname, '..', 'renderer', 'next', name), 'utf8');
const css = read('style.css');

// The screen stack and the lane icon ring are drawn by script; a class with no rule draws nothing, which unit tests on a bare document cannot see.
test('every class the lanes script draws for the screen stack and the icon ring has a style rule', () => {
  const motion = read('lanes_motion.js'), lanes = read('lanes.js') + read('lane_glyph.js');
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

// A name sits on a patch of the card's ground so a line passing under it stays readable. The patch is drawn line by line:
// one block as wide as the label cut a project's line wherever a wrapped name stood beside it.
test('a map name covers a line only behind its words', () => {
  const rule = selector => { const match = css.match(new RegExp(`(?:^|\\n|\\})${selector.replace(/[.]/g, '\\.')}\\{([^}]*)\\}`)); assert.ok(match, `${selector} has a rule`); return match[1]; };
  for (const name of [rule('.next-lanes-lbl strong'), rule('.next-lanes-node.rim .next-lanes-lbl strong')]) assert.ok(!/background|padding/.test(name), 'the name block itself has no ground or padding');
  const words = rule('.next-lanes-lbl strong span');
  assert.ok(!/display:/.test(words), 'the words stay inline');
  assert.ok(/background:var\(--surface\)/.test(words) && /(?:^|;)box-decoration-break:clone/.test(words) && /-webkit-box-decoration-break:clone/.test(words) && /padding:0 5px/.test(words));
  assert.ok(/padding:0 4px/.test(rule('.next-lanes-node.rim .next-lanes-lbl strong span')));
  assert.ok(/-webkit-line-clamp:2/.test(rule('.next-lanes-node.rim .next-lanes-lbl strong')), 'an outer name still stops at two lines');
  assert.match(read('lanes_map.js'), /el\(doc, 'span', '', el\(doc, 'strong', '', label\)\)\.textContent = entry\.title/, 'the map draws each name inside a span');
});

// A map mark's tracks carry the phone's opacity as an attribute (0.14); a stylesheet rule that sets opacity on them would
// draw them darker than the phone's (code review F12: `.next-lanes-mk.on .trk` drew a busy map track at .26).
test('F12: no style rule sets the opacity of a map mark\'s tracks; the legacy track rules hold only for marks off the map', () => {
  const { JSDOM } = require('jsdom');
  const { laneMarkNode } = require('../renderer/next/lanes');
  const dom = new JSDOM('<!doctype html><head></head><body></body>');
  const doc = dom.window.document;
  const style = doc.createElement('style');
  style.textContent = css;
  doc.head.appendChild(style);
  // A selector the test DOM cannot match (a browser-prefixed pseudo-element) matches no track.
  const matches = (node, selector) => { try { return node.matches(selector); } catch { return false; } };
  const rulesOn = node => [...doc.styleSheets[0].cssRules].filter(rule => rule.selectorText && matches(node, rule.selectorText) && rule.style.getPropertyValue('opacity') !== '');
  for (const [name, mark] of [
    ['a busy inner map lane', laneMarkNode(doc, { lane: { title: 'Synthetic busy' }, size: 46, on: true, fracs: [0.5, 0.25], map: 'inner' })],
    ['a busy outer map lane', laneMarkNode(doc, { lane: { title: 'Synthetic busy' }, size: 40, on: true, fracs: [0.5], map: 'outer' })],
  ]) {
    doc.body.appendChild(mark);
    const tracks = [...mark.querySelectorAll('circle.trk')];
    assert.ok(tracks.length > 0, `${name} draws its tracks`);
    for (const track of tracks) {
      assert.equal(track.getAttribute('opacity'), '0.14', `${name}: a track is drawn at the phone's 0.14`);
      assert.deepEqual(rulesOn(track).map(rule => rule.selectorText), [], `${name}: no rule overrides it`);
    }
  }
  const card = laneMarkNode(doc, { lane: { title: 'Synthetic card' }, size: 46, on: true, fracs: [0.5, 0.25] });
  doc.body.appendChild(card);
  const legacy = rulesOn(card.querySelector('circle.trk')).map(rule => [rule.selectorText, rule.style.getPropertyValue('opacity')]);
  assert.deepEqual(legacy, [['.next-lanes-mk:not(.map) .trk', '.34'], ['.next-lanes-mk.on:not(.map) .trk', '.26']], 'a mark off the map keeps the legacy tracks');
  dom.window.close();
});
