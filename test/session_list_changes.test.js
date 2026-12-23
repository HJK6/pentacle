'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { createSessionListEncoder, createSessionListDecoder } = require('../main/session_list_changes');
const { createWsBridge } = require('../server/ws_bridge');

const row = (id, extra = {}) => ({ stream_id: id, title: `Chat ${id}`, status_card: { goal: 'g'.repeat(2000) }, working: false, ...extra });
const list = (...sessions) => ({ type: 'session.inventory', sessions });
const wire = value => JSON.parse(JSON.stringify(value));

test('changed fields rebuild exactly the complete list, whatever changed', () => {
  const encode = createSessionListEncoder(), decode = createSessionListDecoder();
  const lists = [
    list(row('a'), row('b')),
    list(row('a', { working: true, working_label: '1s' }), row('b')),
    list(row('a', { working: true, working_label: '2s' }), row('b')),
    list(row('a'), row('b')), // a field goes away
    list(row('b'), row('a')), // only the order
    list(row('c'), row('b'), row('a', { usage: null })), // a new chat
    list(row('b')), // chats close
    list(row('b'), row('c', { title: 'Again' })), // one comes back different
    { ...list(row('b')), extra: 1 },
    list(),
    list(row('a')),
  ];
  lists.forEach((frame, index) => {
    const { full, changes } = encode(frame);
    assert.equal(changes === null, index === 0);
    assert.deepEqual(decode(wire(changes || full)), wire(frame), `list ${index}`);
  });
});

test('one changed chat among many sends only its changed fields', () => {
  const encode = createSessionListEncoder(), rows = Array.from({ length: 100 }, (_, i) => row(`s${i}`));
  encode(list(...rows));
  const { full, changes } = encode(list(...rows.map((r, i) => i === 40 ? { ...r, last_activity: 'now' } : r)));
  assert.deepEqual(changes.changed, [['s40', { last_activity: 'now' }]]);
  assert.equal(changes.order, undefined);
  assert.ok(JSON.stringify(changes).length < 200 && JSON.stringify(full).length > 200000);
});

test('a list whose rows cannot be told apart is sent complete and starts over', () => {
  const encode = createSessionListEncoder(), decode = createSessionListDecoder();
  decode(wire(encode(list(row('a'))).full));
  const odd = list(row('a'), row('a')), sent = encode(odd);
  assert.equal(sent.changes, null);
  assert.deepEqual(decode(wire(sent.full)), wire(odd));
  const next = encode(list(row('a')));
  assert.equal(next.changes, null);
  assert.deepEqual(decode(wire(next.full)), wire(list(row('a'))));
});

test('a change without its base is refused, never applied to another list', () => {
  const encode = createSessionListEncoder(), decode = createSessionListDecoder();
  decode(wire(encode(list(row('a'))).full));
  encode(list(row('a', { working: true })));
  const later = encode(list(row('a', { working: true, title: 'New' })));
  assert.equal(decode(wire(later.changes)), null);
  assert.equal(createSessionListDecoder()(wire(later.changes)), null);
});

test('each tab gets one complete list first, and a tab that did not ask keeps complete lists', () => {
  const bridge = createWsBridge({ table: {} });
  const open = options => { const frames = [], decode = createSessionListDecoder();
    bridge.addSocket({ send: text => frames.push(JSON.parse(text).args[0]) }, options); return { frames, decode }; };
  const old = open(), first = open({ sessionListChanges: true });
  const lists = [list(row('a')), list(row('a', { working: true })), list(row('a', { working: true }), row('b'))];
  bridge.broadcast('chat-stream:frame', lists[0]);
  bridge.broadcast('chat-stream:frame', lists[1]);
  const second = open({ sessionListChanges: true });
  bridge.broadcast('chat-stream:frame', lists[2]);
  assert.deepEqual(old.frames, wire(lists));
  assert.deepEqual(first.frames.map(frame => 'sessions' in frame), [true, false, false]);
  assert.deepEqual(first.frames.map(first.decode), wire(lists));
  assert.deepEqual(second.frames.map(frame => 'sessions' in frame), [true]);
  assert.deepEqual(second.frames.map(second.decode), wire([lists[2]]));
});
