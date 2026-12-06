'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const layout = require('../renderer/next/layout');
const { dashboardChoices } = require('../renderer/next/dashboard_choices');
const { buildForgePath, replaceForgeAddress } = require('../renderer/next/forge_location');

test('U7 shared dash placement, switching, full screen and close', () => {
  const width = 1440;
  const chat = layout.show(layout.createLayoutState(width), 'chat', 'chat-fixture', width);
  const design = layout.show(chat, 'dash', 'design:/next/design', width);
  const forge = layout.show(design, 'dash', 'forge:/next/forge', width);
  assert.deepEqual(layout.fits(forge, width).cards.filter(key => key !== 'lanes'), ['chat', 'dash']);
  assert.equal(forge.dash, 'forge:/next/forge');
  const full = layout.toggleFullScreen(forge, 'dash', width);
  assert.deepEqual(layout.fits(full, width).cards, ['dash']);
  const closed = layout.shut(full, 'dash', width);
  assert.equal(closed.dash, null);
  assert.equal(closed.chat, 'chat-fixture');
  assert.deepEqual(layout.fits(layout.show(layout.createLayoutState(390), 'dash', forge.dash, 390), 390).cards, ['dash']);
});

test('U7 rail choices in order and active dashboard at desktop and phone width', () => {
  for (const [width, names] of [[600, ['Design', 'Forge', 'Composer']], [599, ['Design', 'Forge']]]) {
    for (const slot of [null, 'design:/next/design', 'forge:/next/forge', 'composer']) {
      const rows = dashboardChoices(width, slot);
      assert.deepEqual(rows.map(row => row.name), names);
      assert.deepEqual(rows.filter(row => row.active).map(row => row.name), names.filter(name => slot?.startsWith(name.toLowerCase())));
    }
  }
});

test('U5 address building and replacement for workspace and embed paths', () => {
  const target = { project_id: 'box', model_id: 'spacer', view_id: 'front' };
  for (const [mode, prefix] of [['workspace', '/next/forge'], ['embed', '/next/embed/forge']]) {
    const changes = [];
    const location = { pathname: prefix, search: '', hash: '' };
    const window = { location, history: { state: { a: 1 }, replaceState(state, _, path) {
      changes.push([state, path]);
      location.pathname = path;
    } } };
    assert.equal(buildForgePath(null, mode), prefix);
    assert.equal(buildForgePath({ ...target, view_id: undefined }, mode), prefix + '/box/spacer');
    assert.equal(buildForgePath({ ...target, model_id: 'one/two', view_id: undefined }, mode), null);
    replaceForgeAddress(window, target, mode);
    replaceForgeAddress(window, target, mode);
    replaceForgeAddress(window, null, mode);
    assert.deepEqual(changes, [[{ a: 1 }, prefix + '/box/spacer/front'], [{ a: 1 }, prefix]]);
  }
});
