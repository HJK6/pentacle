'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { renderDetails } = require('../renderer/next/forge_details');
const fixture = require('./fixtures/model_library.cjs');

test('U9 sheet details order, fact link, strikeout and part roles, without status', t => {
  const { window } = new JSDOM('<aside></aside>');
  t.after(() => window.close());
  const root = window.document.querySelector('aside');
  const add = (parent, tag, className = '', text) => {
    const element = window.document.createElement(tag);
    element.className = className;
    if (text !== undefined) element.textContent = text;
    parent.append(element);
    return element;
  };
  const dom = { add, button: (parent, text, className) => add(parent, 'button', className, text) };
  const sheet = structuredClone(fixture.sheet);
  sheet.status = 'Fixture status';
  sheet.facts[0].url = 'https://fixture.example.test/source';
  const part = { ...sheet.views[0].parts[0], dimensions: [10, 30, 20], copy_count: 2 };
  const view = { parts: [{ ...part, id: 'ref', name: 'Reference block', role: 'reference' }, part,
    { ...part, id: 'nut', name: 'Nut', role: 'hardware', copy_count: 1 }] };
  renderDetails(dom, root, sheet, view);
  assert.deepEqual([...root.children].map(el => el.tagName), ['DIV', 'DL', 'H2', 'DL', 'H2', 'UL', 'H2', 'UL', 'H3', 'UL', 'H3', 'UL']);
  assert.equal(root.querySelector('.forge-date').textContent, 'Updated 12 Jan');
  assert.match(root.querySelector('.forge-summary').textContent, /spacer keeps/);
  assert.equal(root.querySelector('a').href, sheet.facts[0].url);
  assert.equal(root.querySelector('s').textContent, '8 mm');
  assert.equal(root.querySelector('s').nextElementSibling.textContent, '10 mm');
  assert.deepEqual([...root.querySelectorAll('h3')].map(el => el.textContent), ['Bought', 'For reference']);
  assert.deepEqual([...root.querySelectorAll('[data-part]')].map(el => el.dataset.part), ['spacer', 'nut', 'ref']);
  assert.equal(root.querySelector('.forge-copies').textContent, '×2');
  assert.equal(root.querySelector('.forge-part-size').textContent, '30 × 20 × 10');
  assert.doesNotMatch(root.textContent, /status/i);

  renderDetails(dom, root, { title: 'Spacer', facts: [], changes: [], unverified: [] }, { parts: [] });
  assert.equal(root.textContent, 'Spacer');
});
