'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { keywordIcon, monogram, resolveLaneIcon } = require('../renderer/next/lane_icon_words');

// Expected values recorded from the phone at 74380661 (`resolveLaneIcon`, `src/services/workLanes.ts` and the core's
// `laneIcons.ts`) with the same known set. They are literal on purpose: a change to the rows is a change to the phone's rule.
const KNOWN = new Set(['phone', 'flask', 'bug', 'cube', 'bot', 'truck', 'columns', 'rocket', 'hammer', 'eye', 'camera', 'cursor', 'home', 'book', 'chart', 'shield', 'key', 'leaf', 'wrench', 'pentacle']);

test('icons: a lane with no stored icon draws the icon of its first matching keyword row, otherwise its two initials', () => {
  const cases = [
    [{ title: 'Server' }, null, 'SE'],
    [{ title: 'Mobile polish' }, 'phone', 'MP'],
    [{ title: 'Alpha Beta Gamma' }, null, 'AB'],
    [{ title: 'x' }, null, 'X'],
    [{ title: '   ' }, null, '?'],
  ];
  for (const [lane, key, initials] of cases) assert.deepEqual(resolveLaneIcon(lane, KNOWN), { key, monogram: initials }, lane.title);
});

test('icons: a stored icon the card can draw wins over the title, an unknown one falls back to the title', () => {
  assert.equal(resolveLaneIcon({ title: 'Zzz', icon: 'flask' }, KNOWN).key, 'flask');
  assert.equal(resolveLaneIcon({ title: 'Security audit', icon: 'key' }, KNOWN).key, 'key');
  assert.deepEqual(resolveLaneIcon({ title: 'Release notes', icon: 'bogus' }, KNOWN), { key: 'rocket', monogram: 'RN' });
});

test('icons: the first row in order wins, matching is case-blind, and a key the card cannot draw is not returned', () => {
  assert.equal(keywordIcon('Mobile test harness'), 'phone');
  assert.equal(keywordIcon('SECURITY AUDIT'), 'shield');
  assert.equal(keywordIcon('nothing here'), null);
  assert.equal(resolveLaneIcon({ title: 'Mobile' }, new Set(['flask'])).key, null);
  assert.equal(monogram('élan vital'), 'ÉV');
});
