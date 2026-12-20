'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { buildCc } = require('../renderer/web_cc');

test('scope response is accepted only on the same open socket generation', async () => {
  let state = { epoch: 1, open: true }, result = { namespace: 'a'.repeat(64) }, calls = 0;
  const transport = { get connectionState() { return { ...state }; },
    async call(method) { assert.equal(method, 'thread-scope:get'); calls++; return result; }, fire() {}, on() {} };
  const cc = buildCc(transport, { clipboard: {}, chatPopoutContext: null, reload() {} });
  assert.deepEqual(await cc.threadScopeGet(), { namespace: 'a'.repeat(64), connectionGeneration: '1' });
  state.open = false; assert.equal(await cc.threadScopeGet(), null); assert.equal(calls, 1);
  state.open = true; result = { namespace: 'a'.repeat(64), login: 'must not escape' };
  assert.equal(await cc.threadScopeGet(), null);
  result = { namespace: 'A'.repeat(64) }; assert.equal(await cc.threadScopeGet(), null);
  transport.call = async () => { state.epoch++; return { namespace: 'a'.repeat(64) }; };
  const reconnected = buildCc(transport, { clipboard: {}, chatPopoutContext: null, reload() {} });
  assert.equal(await reconnected.threadScopeGet(), null);
});
