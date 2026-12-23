'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { withThreadSends } = require('../renderer/next/thread_history');

test('old retained send must be interleaved ahead of newer thread reply', () => {
  const recent = { kind: 'reply', text: 'Recent reply', happenedAt: '2026-12-23T00:41:22Z', identity: ['reply', 'new'] };
  const old = { local: true, text: 'Old photo', happenedAt: '2026-12-22T18:30:00Z', sendState: 'sending' };
  const sends = new Map([['old', old]]);
  const rows = withThreadSends([recent], sends);
  assert.deepEqual(rows.map(x => x.text), ['Old photo', 'Recent reply']);
});

test('retained sends preserve ledger ties, exact echo and untimed recovery', () => {
  const at = '2026-12-22T18:30:00Z';
  const first = { kind: 'reply', text: 'Ledger first', happenedAt: at, identity: ['reply', 'b'] };
  const second = { kind: 'input', requestId: 'echo', text: 'Ledger echo', happenedAt: at, identity: ['input', 'a'] };
  const sends = new Map([
    ['echo', { local: true, text: 'Local echo', happenedAt: '2026-12-22T18:00:00Z', sendState: 'sending' }],
    ['known', { local: true, text: 'Known send', happenedAt: at, sendState: 'sending' }],
    ['legacy', { local: true, text: 'Untimed recovery', sendState: 'sending' }],
    ['offpage', { local: false, text: 'Off-page saved', happenedAt: at, receiptCaption: 'sent' }],
  ]);
  const rows = withThreadSends([first, second], sends);
  assert.deepEqual(rows.map(row => row.text), ['Ledger first', 'Ledger echo', 'Known send', 'Untimed recovery']);
  assert.deepEqual(rows[1].identity, second.identity);
  assert.deepEqual(rows[1].chatIdentity, ['outgoing', 'echo']);
  assert.equal(rows[1].happenedAt, at);
  assert.deepEqual(rows[2].identity, ['outgoing', 'known']);
});


test('confirmed projection is last without a device timestamp until a later latest read', () => {
  const recent = { kind: 'reply', text: 'Recent reply', happenedAt: '2026-12-23T00:41:22Z', identity: ['reply', 'new'] };
  for (const happenedAt of ['2026-12-22T18:30:00Z', '2026-12-23T00:43:00Z']) {
    const sends = new Map([['old', { local: true, happenedAt, confirmedAfter: 3, receiptCaption: 'sent', text: 'Confirmed send' }]]);
    for (const acceptedLatest of [2, 3]) {
      const rows = withThreadSends([recent], sends, acceptedLatest);
      assert.deepEqual(rows.map(row => row.text), ['Recent reply', 'Confirmed send']);
      assert.equal(rows[1].happenedAt, undefined);
    }
    assert.deepEqual(withThreadSends([recent], sends, 4), [recent]);
    const echo = { kind: 'input', identity: ['input', 'saved'], requestId: 'old', text: 'Confirmed send', happenedAt: '2026-12-23T00:38:00Z' };
    const rows = withThreadSends([echo, recent], sends, 4);
    assert.deepEqual(rows.map(row => row.text), ['Confirmed send', 'Recent reply']);
    assert.deepEqual(rows[0].chatIdentity, ['outgoing', 'old']);
    assert.equal(rows[0].happenedAt, echo.happenedAt);
  }
});
