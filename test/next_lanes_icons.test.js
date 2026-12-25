'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const { laneMarkNode, renderLaneIcon } = require('../renderer/next/lanes');
const table = require('../pentacle-chat-core/lane_icons.json');

const { document } = new JSDOM('<!doctype html><body></body>').window;
// What a mark draws, as the table writes it: `[type, d]` or `[type, attributes]`.
const drawn = svg => [...svg.children].map(node => [node.localName, node.localName === 'path' ? node.getAttribute('d')
  : Object.fromEntries([...node.attributes].map(attribute => [attribute.name, Number(attribute.value)]))]);
const mark = (field, subject) => laneMarkNode(document, { [field]: subject, size: 26 });

test('icons: a lane or project without a symbol the card knows draws the fallback and no letters', () => {
  for (const icon of [undefined, null, '', 'newer-than-this-build', 'constructor']) {
    const subject = { title: 'Silver orchard', icon };
    for (const node of [renderLaneIcon(subject, document), mark('lane', subject), mark('project', subject)]) {
      assert.equal(node.textContent, '', `${icon}: no letters`);
      assert.equal(node.dataset.icon, 'unknown', String(icon));
      assert.equal(node.querySelector('.monogram'), null);
      assert.deepEqual(drawn([...node.querySelectorAll('svg')].at(-1)), table.fallback.glyph);
    }
  }
  assert.equal(mark('lane', undefined).dataset.icon, 'unknown');
});

test('icons: every key of the table draws its own row, in a heading and in a mark', () => {
  assert.equal(table.icons.length, 104);
  for (const { key, glyph } of table.icons) {
    for (const node of [renderLaneIcon({ icon: key }, document), mark('lane', { icon: key }), mark('project', { icon: key })]) {
      assert.equal(node.dataset.icon, key);
      assert.equal(node.textContent, '');
      const svg = [...node.querySelectorAll('svg')].at(-1);
      assert.deepEqual(drawn(svg), glyph, key);
      assert.deepEqual([svg.getAttribute('viewBox'), svg.getAttribute('stroke-width'), svg.getAttribute('fill')], ['0 0 24 24', '1.7', 'none']);
    }
  }
});

test('icons: the web keeps no table, keyword list or letter style of its own', () => {
  const folder = path.join(__dirname, '..', 'renderer', 'next');
  assert.equal(fs.existsSync(path.join(folder, 'lane_icon_words.js')), false);
  for (const name of ['lanes.js', 'lanes_card.js', 'lanes_map.js', 'lane_glyph.js', 'questions.js', 'style.css']) {
    assert.doesNotMatch(fs.readFileSync(path.join(folder, name), 'utf8'), /monogram|◈/, name);
  }
});
