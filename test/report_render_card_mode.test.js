'use strict';

// The report viewer opened from a report review card: a press picks a part, its plus opens a
// bare comment box docked under the report, and the viewer has no Send to chat.

const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { renderReport } = require('../renderer/report_render');

let nextId = 0;

const REPORT = {
  schema_version: 1,
  title: 'Website launch readiness',
  sections: [{
    id: 'checks',
    title: 'Pre-launch checks',
    status: 'in_progress',
    blocks: [
      { id: 'b1', type: 'para', runs: [{ type: 'text', text: 'The pricing headline still says Plans for every team.' }] },
      { id: 'b2', type: 'para', runs: [{ type: 'text', text: 'Nothing blocks the launch.' }] },
    ],
  }],
};

function mount({ mode = 'card', comments = [], composer, saved } = {}) {
  const doc = new JSDOM('<!doctype html><html><body></body></html>').window.document;
  const calls = [];
  const actions = {
    addComment: async (comment) => { calls.push(['add', comment]); await saved; },
    editComment: async (id, body) => { calls.push(['edit', id, body]); await saved; },
    deleteComment: async (id) => { calls.push(['delete', id]); },
    sendToChat: async () => { calls.push(['send']); },
  };
  const id = `card-mode-${++nextId}`;
  const root = renderReport(doc, REPORT, { classPrefix: 'slot-asset', asset: { asset_id: id, asset_key: id }, comments, actions, mode, composer });
  doc.body.appendChild(root);
  return { doc, root, calls };
}

const block = (root, id) => root.querySelector(`.slot-asset-report-block[data-block-id="${id}"]`);
const panel = root => root.querySelector('.slot-asset-report-panel');
const open = root => panel(root).classList.contains('is-open');
const settle = () => new Promise(resolve => setTimeout(resolve, 0));
const comment = (id, blockId, body) => ({ comment_id: id, section_id: 'checks', block_id: blockId, body, created_at: '2026-12-15T13:21:00Z', resolved: false });

test('a report opened any other way keeps Send to chat and opens the thread on a press', () => {
  const { root } = mount({ mode: null });
  assert.ok(root.querySelector('.slot-asset-report-send-btn'));
  block(root, 'b1').querySelector('.slot-asset-report-block-body').click();
  assert.equal(open(root), true);
  assert.ok(root.querySelector('.slot-asset-report-comment-heading'));
});

test('from a card there is no Send to chat', () => {
  const { root } = mount();
  assert.equal(root.querySelector('.slot-asset-report-send-btn'), null);
  assert.equal(root.classList.contains('is-card'), true);
});

test('a press picks a part and shows its plus without opening anything', () => {
  const { root } = mount();
  block(root, 'b1').querySelector('.slot-asset-report-block-body').click();
  assert.equal(open(root), false);
  assert.equal(block(root, 'b1').classList.contains('is-picked'), true);
  block(root, 'b2').querySelector('.slot-asset-report-block-body').click();
  assert.equal(block(root, 'b1').classList.contains('is-picked'), false);
  assert.equal(block(root, 'b2').classList.contains('is-picked'), true);
  block(root, 'b2').querySelector('.slot-asset-report-block-body').click();
  assert.equal(block(root, 'b2').classList.contains('is-picked'), false);
});

test('the plus opens a bare comment box: no heading, no copy of the part, no close button', () => {
  const { root } = mount();
  block(root, 'b1').querySelector('.slot-asset-report-block-body').click();
  block(root, 'b1').querySelector('.slot-asset-report-comment-pin').click();
  assert.equal(open(root), true);
  assert.equal(panel(root).classList.contains('is-docked'), true);
  assert.equal(root.querySelector('.slot-asset-report-comment-heading'), null);
  assert.equal(root.querySelector('.slot-asset-report-selected'), null);
  assert.equal(root.querySelector('.slot-asset-report-panel-close'), null);
  assert.ok(root.querySelector('.slot-asset-report-comment-input'));
  assert.ok(root.querySelector('.slot-asset-report-comment-submit'));
});

test('adding a comment closes the box', async () => {
  const { root, calls } = mount();
  block(root, 'b1').querySelector('.slot-asset-report-comment-pin').click();
  const field = root.querySelector('.slot-asset-report-comment-input');
  field.value = 'Use Simple pricing.';
  field.dispatchEvent(new field.ownerDocument.defaultView.Event('input'));
  root.querySelector('.slot-asset-report-comment-submit').click();
  await settle();
  assert.deepEqual(calls[0][0], 'add');
  assert.equal(calls[0][1].block_id, 'b1');
  assert.equal(calls[0][1].body, 'Use Simple pricing.');
  assert.equal(open(root), false);
});

test('a commented part opens on a press with its comments above the field', () => {
  const { root } = mount({ comments: [comment('c1', 'b1', 'Use Simple pricing.')] });
  block(root, 'b1').querySelector('.slot-asset-report-block-body').click();
  assert.equal(open(root), true);
  const list = root.querySelector('.slot-asset-report-comment-list');
  const compose = root.querySelector('.slot-asset-report-compose');
  assert.match(list.textContent, /Use Simple pricing\./);
  assert.ok(list.compareDocumentPosition(compose) & list.ownerDocument.defaultView.Node.DOCUMENT_POSITION_FOLLOWING);
  assert.ok(list.querySelector('[aria-label="Delete"]'));
  assert.ok(list.querySelector('[aria-label="Edit"]'));
});

test('Escape or a press elsewhere in the report closes the box without picking', () => {
  const { doc, root } = mount();
  block(root, 'b1').querySelector('.slot-asset-report-comment-pin').click();
  root.dispatchEvent(new doc.defaultView.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  assert.equal(open(root), false);
  block(root, 'b1').querySelector('.slot-asset-report-comment-pin').click();
  assert.equal(open(root), true);
  block(root, 'b2').querySelector('.slot-asset-report-block-body').click();
  assert.equal(open(root), false);
  assert.equal(block(root, 'b2').classList.contains('is-picked'), false);
});

test('the composer hook dresses the box and can send a comment for the open part', async () => {
  let given = null;
  const { root, calls } = mount({ composer: (compose, box) => { compose.dataset.dressed = 'yes'; given = box; } });
  block(root, 'b2').querySelector('.slot-asset-report-comment-pin').click();
  const compose = root.querySelector('.slot-asset-report-compose');
  assert.equal(compose.dataset.dressed, 'yes');
  assert.equal(given.field, root.querySelector('.slot-asset-report-comment-input'));
  assert.equal(given.submit, root.querySelector('.slot-asset-report-comment-submit'));
  await given.send('What was said.');
  await settle();
  assert.deepEqual(calls.at(-1), ['add', { section_id: 'checks', block_id: 'b2', run_index: null, excerpt: 'Nothing blocks the launch.', body: 'What was said.' }]);
  assert.equal(open(root), false);
});

for (const mode of ['card', null]) for (const late of ['Add', 'Edit']) test(`a late ${late} leaves a newer edit's text and comment alone (${mode || 'outside a card'})`, async () => {
  let release;
  const saved = new Promise(resolve => { release = resolve; });
  const { doc, root, calls } = mount({ mode, saved, comments: [comment('first', 'b1', 'First'), comment('second', 'b1', 'Second')] });
  const field = () => root.querySelector('.slot-asset-report-comment-input');
  const type = value => { field().value = value; field().dispatchEvent(new doc.defaultView.Event('input', { bubbles: true })); };
  const save = () => root.querySelector('.slot-asset-report-comment-submit').click();
  const edit = at => root.querySelectorAll('.slot-asset-report-comment-card [aria-label="Edit"]')[at].click();
  block(root, 'b1').querySelector('.slot-asset-report-comment-pin').click();
  if (late === 'Edit') edit(0);
  type('Older');
  save(); await settle();
  edit(1); type('Newer');
  release(); await settle();
  assert.equal(field()?.value, 'Newer');
  save(); await settle();
  assert.deepEqual(calls.at(-1), ['edit', 'second', 'Newer']);
  assert.equal(calls.length, 2);
});

test('outside a card the box of a saved edit stays open for a new comment', async () => {
  const { doc, root, calls } = mount({ mode: null, comments: [comment('first', 'b1', 'First')] });
  const field = () => root.querySelector('.slot-asset-report-comment-input');
  const save = () => root.querySelector('.slot-asset-report-comment-submit').click();
  block(root, 'b1').querySelector('.slot-asset-report-comment-pin').click();
  root.querySelector('.slot-asset-report-comment-card [aria-label="Edit"]').click();
  save(); await settle();
  assert.deepEqual([field().value, field().placeholder], ['', 'Add a comment…']);
  field().value = 'Next'; field().dispatchEvent(new doc.defaultView.Event('input', { bubbles: true }));
  save(); await settle();
  assert.deepEqual(calls.map(([name, what]) => [name, what.body ?? what]), [['edit', 'first'], ['add', 'Next']]);
});
