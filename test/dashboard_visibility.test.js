'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { dashboardChoices } = require('../renderer/next/dashboard_choices');

const hosted = { entries: [
  { id: 'weather', name: 'Weather', kind: 'hosted-view' },
  { id: 'music', name: 'Music', kind: 'web-adapter' },
], failed: false };
const labels = hiddenBoards => dashboardChoices(1440, null, { hosted, hiddenBoards }).map(row => row.name);

test('a desk update changes the existing Web list including bundled Design without changing link targets', () => {
  assert.deepEqual(labels(['design', 'weather']), ['Music']);
  assert.deepEqual(labels(['weather', 'music', 'design']), []);
  assert.deepEqual(labels([]), ['Design', 'Weather', 'Music']);
  assert.deepEqual(hosted.entries.map(b => b.id), ['weather', 'music']);
});

test('no dashboard selection keeps all available Web choices in order', () => {
  assert.deepEqual(labels(undefined), ['Design', 'Weather', 'Music']);
});

test('only the verified Web operator receives this host’s snapshot and live list', async () => {
  const { createWsBridge } = require('../server/ws_bridge');
  const { createOperatorViewer } = require('../server/operator_viewer');
  const viewers = createOperatorViewer('mock-user');
  const verified = viewers.viewerFor({}, { verifiedLogin: () => 'mock-user' });
  const identities = new WeakMap();
  const selection = { hidden_boards: ['design'], boards_revision: 1 };
  const snapshot = { type: 'snapshot', sessions: [], dashboard_visibility: selection };
  const bridge = createWsBridge({
    table: { 'chat-stream:get-state': { mode: 'invoke', handler: async () => snapshot } },
    dashboardViewer: sender => viewers.isOperator(identities.get(sender)),
  });
  const connect = viewer => {
    const socket = { frames: [], send(line) { this.frames.push(JSON.parse(line)); } };
    identities.set(bridge.addSocket(socket), viewer);
    return socket;
  };
  const one = connect(verified), two = connect({ login: 'mock-user' });
  try {
    for (const socket of [one, two]) {
      await bridge.handleMessage(socket, JSON.stringify({ id: 7, method: 'chat-stream:get-state', args: [] }));
    }
    bridge.broadcast('chat-stream:frame', snapshot);
    bridge.broadcast('chat-stream:frame', { type: 'dashboard.visibility.changed', hidden_boards: [], boards_revision: 2 });
    assert.deepEqual(one.frames[0].result.dashboard_visibility, selection);
    assert.deepEqual(one.frames[1].args[0].dashboard_visibility, selection);
    assert.deepEqual(one.frames[2].args[0].hidden_boards, []);
    assert.equal(two.frames[0].result.dashboard_visibility, undefined);
    assert.equal(two.frames[1].args[0].dashboard_visibility, undefined);
    assert.equal(two.frames.length, 2);
  } finally { bridge.closeAll(); }
});
