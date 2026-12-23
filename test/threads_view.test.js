'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { mountThreads } = require('../renderer/next/threads');

class Element {
  constructor(doc, tag) { this.ownerDocument = doc; this.tagName = tag; this.children = []; this.listeners = {}; this.attributes = {}; this.dataset = {}; this.textContent = ''; this.value = ''; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute(name, value) { this.attributes[name] = value; }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  fire(name) { this.listeners[name]?.({ target: this }); }
}
function setup() {
  const doc = { createElement(tag) { return new Element(doc, tag); } };
  const root = doc.createElement('div');
  return { root, view: mountThreads(root) };
}
function find(root, predicate) {
  if (predicate(root)) return root;
  for (const child of root.children) { const found = find(child, predicate); if (found) return found; }
}
const text = (root, value) => find(root, n => n.textContent === value);
function all(root, predicate) { return [...(predicate(root) ? [root] : []), ...root.children.flatMap(child => all(child, predicate))]; }
const fixtures = [
  { id: 'one', title: 'First thread', lane: 'Family', preview: 'Earlier update', history: [{ kind: 'input', text: 'First input' }, { kind: 'reply', text: 'First reply' }] },
  { id: 'two', title: 'Second thread', lane: 'Work', history: [{ kind: 'reply', text: 'Second reply' }] },
];

test('opens only the selected thread and keeps unsent drafts with that thread', () => {
  const { root, view } = setup(); view.update(fixtures);
  find(root, n => n.attributes['aria-label'] === 'Open First thread').fire('click');
  assert.ok(text(root, 'First input')); assert.ok(text(root, 'First reply')); assert.equal(text(root, 'Second reply'), undefined);
  let draft = find(root, n => n.tagName === 'textarea'); draft.value = 'private draft'; draft.fire('input');
  find(root, n => n.attributes['aria-label'] === 'Switch thread').fire('click');
  find(root, n => n.attributes['aria-label'] === 'Open Second thread').fire('click');
  assert.equal(find(root, n => n.tagName === 'textarea').value, ''); assert.equal(text(root, 'First reply'), undefined);
  find(root, n => n.attributes['aria-label'] === 'Switch thread').fire('click');
  find(root, n => n.attributes['aria-label'] === 'Open First thread').fire('click');
  draft = find(root, n => n.tagName === 'textarea'); assert.equal(draft.value, 'private draft');
  assert.ok(text(root, 'Sending is unavailable.'));
  assert.equal(find(root, n => n.tagName === 'button' && /send/i.test(n.textContent)), undefined);
});

test('removing the selected thread removes its visible history', () => {
  const { root, view } = setup(); view.update(fixtures);
  find(root, n => n.attributes['aria-label'] === 'Open First thread').fire('click');
  view.update([fixtures[1]]);
  assert.equal(text(root, 'First reply'), undefined); assert.ok(text(root, 'Second thread'));
});

test('updates retain an open thread draft, and recent order follows supplied timestamps', () => {
  const { root, view } = setup();
  view.update([{ ...fixtures[0], updatedAt: 1 }, { ...fixtures[1], updatedAt: 2 }]);
  text(root, 'Recent').fire('click');
  const rows = all(root, n => n.className === 'threads-row');
  assert.deepEqual(rows.map(row => row.attributes['aria-label']), ['Open Second thread', 'Open First thread']);
  rows[1].fire('click');
  const draft = find(root, n => n.tagName === 'textarea'); draft.value = 'Keep this'; draft.fire('input');
  view.update([{ ...fixtures[0], preview: 'Changed' }, fixtures[1]]);
  assert.equal(find(root, n => n.tagName === 'textarea').value, 'Keep this');
});

test('shows supplied lane and state markers, timeline markers, and a reversible maximize action', () => {
  const { root, view } = setup();
  view.update([{ id: 'one', title: 'Thread', hue: 'violet', state: 'working', history: [{ kind: 'day', text: 'Today' }, { kind: 'event', text: 'Opened' }] }]);
  const row = find(root, n => n.attributes['aria-label'] === 'Open Thread, working');
  assert.equal(row.attributes['data-hue'], 'violet');
  assert.ok(find(row, n => n.className === 'threads-working'));
  row.fire('click');
  assert.equal(root.attributes['data-hue'], undefined);
  assert.equal(find(root, n => n.className === 'threads-mark-wrap').attributes['data-hue'], 'violet');
  assert.ok(find(root, n => n.className === 'threads-entry day'));
  assert.ok(find(root, n => n.className === 'threads-entry event'));
  find(root, n => n.attributes['aria-label'] === 'Maximize thread').fire('click');
  assert.match(root.className, /threads-maximized/);
  find(root, n => n.attributes['aria-label'] === 'Restore thread').fire('click');
  assert.doesNotMatch(root.className, /threads-maximized/);
});

test('By lane keeps equal labels separate by identity and keeps Recent independent', () => {
  const { root, view } = setup();
  view.update([
    { ...fixtures[0], lane: 'No lane', laneGroupKey: 'lane:actual', waiting: false, updatedAt: 1 },
    { ...fixtures[1], lane: 'No lane', laneGroupKey: 'none', waiting: true, updatedAt: 0 },
    { id: 'three', title: 'Unknown A', lane: 'Lane unavailable', laneGroupKey: 'lane:a' },
    { id: 'four', title: 'Unknown B', lane: 'Lane unavailable', laneGroupKey: 'lane:b' },
  ]);
  text(root, 'Lanes').fire('click');
  assert.deepEqual(all(root, n => n.className === 'threads-group-name').map(n => n.textContent),
    ['No lane', 'No lane', 'Lane unavailable', 'Lane unavailable']);
  text(root, 'Recent').fire('click');
  assert.equal(all(root, n => n.className === 'threads-group').length, 0);
  assert.deepEqual(all(root, n => n.className === 'threads-row').map(n => n.attributes['aria-label']),
    ['Open Second thread, needs you', 'Open First thread', 'Open Unknown B', 'Open Unknown A']);
});

test('ordinary detail exposes the three tabs without remounting the conversation', () => {
  const { root, view } = setup(); view.update(fixtures);
  view.open('one');
  const draft = find(root, n => n.tagName === 'textarea');
  draft.value = 'Keep this draft';
  assert.ok(text(root, 'First reply'));
  text(root, 'Status').fire('click');
  assert.ok(text(root, 'Event log'));
  text(root, 'Thread').fire('click');
  assert.equal(find(root, n => n.tagName === 'textarea'), draft);
  assert.equal(draft.value, 'Keep this draft');
});

test('Recent first, true waiting sections, separate stable lane expansions and ordinary row selection', t => {
  const { JSDOM } = require('jsdom');
  const { readThreadList } = require('../renderer/next/threads_read_model');
  const fixture = require('../pentacle-chat-core/tests/fixtures/thread-list-preview-v1.json');
  const dom = new JSDOM('<div id="threads"></div>');
  t.after(() => dom.window.close());
  const root = dom.window.document.querySelector('#threads');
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
