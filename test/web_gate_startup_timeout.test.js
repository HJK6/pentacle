'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const net = require('node:net');
const {freePort, waitForListen, daemonStartupTimeoutMs} = require('./e2e/web_gate');

test('scratch daemon startup permits a healthy listener delayed beyond a short scenario timeout', async () => {
  const port=await freePort(); const server=net.createServer();
  const timer=setTimeout(()=>server.listen(port,'127.0.0.1'),1800);
  try {
    assert.equal(daemonStartupTimeoutMs(1500),30000);
    assert.equal(daemonStartupTimeoutMs(45000),45000);
    await waitForListen(port,daemonStartupTimeoutMs(1500));
    assert.equal(server.listening,true);
  } finally { clearTimeout(timer); if(server.listening) await new Promise(resolve=>server.close(resolve)); }
});
