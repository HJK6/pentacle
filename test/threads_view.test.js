'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { mountThreads } = require('../renderer/next/threads');

const { JSDOM } = require('jsdom');
const { installSharedChatView } = require('./fixtures/shared_chat_view.cjs');
function setup(t) {
  const dom = new JSDOM('<div id="root"></div>');
  installSharedChatView(dom.window);
  const root = dom.window.document.querySelector('#root');
  const view = mountThreads(root);
  t.after(() => { view.destroy(); dom.window.close(); });
  return { root, view };
}
function find(root, predicate) {
  return [root, ...root.querySelectorAll('*')].find(predicate);
}
const text = (root, value) => [...root.querySelectorAll('*')].reverse().find(n => n.textContent === value);
function all(root, predicate) { return [root, ...root.querySelectorAll('*')].filter(predicate); }
const fixtures = [
  { id: 'one', title: 'First thread', lane: 'Family', preview: 'Earlier update', history: [{ identity: ['input','one'], kind: 'input', text: 'First input' }, { identity: ['reply','one'], kind: 'reply', text: 'First reply' }] },
  { id: 'two', title: 'Second thread', lane: 'Work', history: [{ identity: ['reply','two'], kind: 'reply', text: 'Second reply' }] },
];

test('opens only the selected thread and keeps unsent drafts with that thread', t => {
  const { root, view } = setup(t); view.update(fixtures);
  find(root, n => n.getAttribute('aria-label') === 'Open First thread').click();
  assert.ok(text(root, 'First input')); assert.ok(text(root, 'First reply')); assert.equal(text(root, 'Second reply'), undefined);
  let draft = find(root, n => n.tagName === 'TEXTAREA'); draft.value = 'private draft'; draft.dispatchEvent(new root.ownerDocument.defaultView.Event('input', {bubbles:true}));
  find(root, n => n.getAttribute('aria-label') === 'Switch thread').click();
  find(root, n => n.getAttribute('aria-label') === 'Open Second thread').click();
  assert.equal(find(root, n => n.tagName === 'TEXTAREA').value, ''); assert.equal(text(root, 'First reply'), undefined);
  find(root, n => n.getAttribute('aria-label') === 'Switch thread').click();
  find(root, n => n.getAttribute('aria-label') === 'Open First thread').click();
  draft = find(root, n => n.tagName === 'TEXTAREA'); assert.equal(draft.value, 'private draft');
  assert.ok(text(root, 'Sending is unavailable.'));
  assert.equal(root.querySelector('[data-next-send]').hidden, true);
  assert.equal(root.querySelector('[data-next-send]').disabled, true);
});

test('removing the selected thread removes its visible history', t => {
  const { root, view } = setup(t); view.update(fixtures);
  find(root, n => n.getAttribute('aria-label') === 'Open First thread').click();
  view.update([fixtures[1]]);
  assert.equal(text(root, 'First reply'), undefined); assert.ok(text(root, 'Second thread'));
});

test('updates retain an open thread draft, and recent order follows supplied timestamps', t => {
  const { root, view } = setup(t);
  view.update([{ ...fixtures[0], updatedAt: 1 }, { ...fixtures[1], updatedAt: 2 }]);
  text(root, 'Recent').click();
  const rows = all(root, n => n.className === 'threads-row');
  assert.deepEqual(rows.map(row => row.getAttribute('aria-label')), ['Open Second thread', 'Open First thread']);
  rows[1].click();
  const draft = find(root, n => n.tagName === 'TEXTAREA'); draft.value = 'Keep this'; draft.dispatchEvent(new root.ownerDocument.defaultView.Event('input', {bubbles:true}));
  view.update([{ ...fixtures[0], preview: 'Changed' }, fixtures[1]]);
  assert.equal(find(root, n => n.tagName === 'TEXTAREA').value, 'Keep this');
});

test('shows supplied lane and state markers, timeline markers, and a reversible maximize action', t => {
  const { root, view } = setup(t);
  view.update([{ id: 'one', title: 'Thread', hue: 'violet', state: 'working', history: [{ identity: ['reply','one'], kind: 'reply', text: 'Earlier', happenedAt: '2026-12-23T00:00:00Z' }, { identity: ['event','one'], kind: 'event', text: 'Opened', happenedAt: '2026-12-23T00:06:00Z' }] }]);
  const row = find(root, n => n.getAttribute('aria-label') === 'Open Thread, working');
  assert.equal(row.getAttribute('data-hue'), 'violet');
  assert.ok(find(row, n => n.className === 'threads-working'));
  row.click();
  assert.equal(root.getAttribute('data-hue'), null);
  assert.equal(find(root, n => n.className === 'threads-mark-wrap').getAttribute('data-hue'), 'violet');
  assert.equal(root.querySelector('.slot-chat-timestamp').title, '2026-12-23T00:06:00Z');
  assert.ok(find(root, n => n.textContent === 'Opened'));
  find(root, n => n.getAttribute('aria-label') === 'Maximize thread').click();
  assert.match(root.className, /threads-maximized/);
  find(root, n => n.getAttribute('aria-label') === 'Restore thread').click();
  assert.doesNotMatch(root.className, /threads-maximized/);
});

test('By lane keeps equal labels separate by identity and keeps Recent independent', t => {
  const { root, view } = setup(t);
  view.update([
    { ...fixtures[0], lane: 'No lane', laneGroupKey: 'lane:actual', waiting: false, updatedAt: 1 },
    { ...fixtures[1], lane: 'No lane', laneGroupKey: 'none', waiting: true, updatedAt: 0 },
    { id: 'three', title: 'Unknown A', lane: 'Lane unavailable', laneGroupKey: 'lane:a' },
    { id: 'four', title: 'Unknown B', lane: 'Lane unavailable', laneGroupKey: 'lane:b' },
  ]);
  text(root, 'Lanes').click();
  assert.deepEqual(all(root, n => n.className === 'threads-group-name').map(n => n.textContent),
    ['No lane', 'No lane', 'Lane unavailable', 'Lane unavailable']);
  text(root, 'Recent').click();
  assert.equal(all(root, n => n.className === 'threads-group').length, 0);
  assert.deepEqual(all(root, n => n.className === 'threads-row').map(n => n.getAttribute('aria-label')),
    ['Open Second thread, needs you', 'Open First thread', 'Open Unknown B', 'Open Unknown A']);
});

test('ordinary detail opens and closes Status without remounting the conversation', t => {
  const { root, view } = setup(t); view.update([{ ...fixtures[0], waiting: true }, fixtures[1]]);
  view.open('one');
  const draft = find(root, n => n.tagName === 'TEXTAREA');
  draft.value = 'Keep this draft';
  assert.ok(text(root, 'First reply'));
  const chip = root.querySelector('.thread-status-chip');
  assert.equal(chip.querySelector('.thread-status-chip-attention').hidden, false);
  assert.equal(root.querySelector('nav[aria-label="Thread views"]'), null);
  assert.equal(root.querySelector('.threads-ask'), null);
  chip.click();
  assert.ok(text(root, 'Event log'));
  assert.equal(chip.getAttribute('aria-pressed'), 'true');
  assert.equal(root.querySelector('.thread-status-ask'), null);
  assert.equal(root.querySelectorAll('.thread-status-panel').length, 1);
  assert.equal(draft.closest('.composer-host').hidden, false);
  chip.dispatchEvent(new root.ownerDocument.defaultView.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  assert.equal(chip.getAttribute('aria-pressed'), 'false');
  assert.equal(root.ownerDocument.activeElement, chip);
  assert.equal(find(root, n => n.tagName === 'TEXTAREA'), draft);
  assert.equal(draft.value, 'Keep this draft');
});

test('Recent first, true waiting sections, separate stable lane expansions and ordinary row selection', t => {
  const { JSDOM } = require('jsdom');
  const { readThreadList } = require('../renderer/next/threads_read_model');
  const fixture = require('../pentacle-chat-core/tests/fixtures/thread-list-preview-v1.json');
  const dom = new JSDOM('<div id="threads"></div>');
  t.after(() => dom.window.close());
  const root = dom.window.document.querySelector('#threads');
  installSharedChatView(dom.window);
  const picked = [];
  const view = mountThreads(root, { onSelect: id => picked.push(id) });
  view.update(readThreadList(fixture.list, { inventory: fixture.inventory, inventoryCurrent: true }));
  const tab = name => [...root.querySelectorAll('.threads-tabs button')].find(el => el.textContent === name);
  const rows = () => [...root.querySelectorAll('.threads-row')];
  assert.equal(tab('Recent').getAttribute('aria-pressed'), 'true');
  assert.deepEqual([...root.querySelectorAll('.threads-section-title')].map(el => el.textContent), ['Needs you · 2', 'Latest activity']);
  assert.deepEqual(rows().map(row => row.dataset.threadId), ['waiting-a', 'waiting-b', 'activity-a', 'activity-b', 'unknown-filing', 'unknown-none']);
  assert.equal(rows()[0].querySelector('.threads-preview').textContent, 'Review the Beat and Melody editor.');
  assert.equal(new Set(rows().map(row => row.querySelector('.threads-mark path').getAttribute('d'))).size, rows().length);
  assert.equal(rows()[0].querySelector('.threads-lane-label').textContent, 'Twin lane');
  assert.equal(rows().at(-1).querySelector('.threads-preview'), null);
  assert.equal(rows().at(-1).querySelector('.threads-time'), null);
  tab('Lanes').click();
  const groups = [...root.querySelectorAll('.threads-group')];
  assert.equal(groups.length, 4);
  assert.deepEqual(groups.map(el => el.querySelector('.threads-group-name').textContent), ['Twin lane', 'Twin lane', 'No lane', 'Lane unavailable']);
  assert.match(groups[0].textContent, /1 needs you.*2/);
  assert.doesNotMatch(groups[2].textContent, /0 needs you/);
  const second = groups[1];
  if (second.getAttribute('aria-expanded') !== 'true') second.click();
  const target = rows().find(row => row.dataset.threadId === 'waiting-b');
  assert.ok(target);
  assert.equal(target.querySelector('.threads-waiting-label').textContent, 'Needs you');
  target.click();
  assert.deepEqual(picked, ['waiting-b']);
  view.destroy();
});
