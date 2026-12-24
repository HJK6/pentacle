'use strict';
// Focused proof, without Chrome, that the real daemon's slices reply fits the Web read: lane_slices_wire_fixture.py seeds a
// gate scratch folder with a lane that has slices, the gate's own daemon (web_gate_daemon.py) serves it on loopback, and
// window.cc is buildCc over the real ws bridge, cc handlers and chat-stream client. The pair comes from the same daemon's
// inventory frame. Run: node --import tsx --test test/e2e/next_lanes_slices_wire.test.js
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const net = require('node:net');
const path = require('node:path');
const { execFileSync, spawn } = require('node:child_process');

const ROOT = path.resolve(__dirname, '..', '..');
const SEEDER = path.join(__dirname, 'lib', 'lane_slices_wire_fixture.py');
const DAEMON = path.join(__dirname, 'lib', 'web_gate_daemon.py');
const PYTHON = process.env.PENTACLE_PYTHON || process.env.PYTHON || 'python3';
const { fixtureDaemonEnv } = require('./web_gate');
const { applyWorkLanesFrame, emptyWorkLanesInventory } = require('../../pentacle-chat-core/src/services/workLanes.ts');
const { parseLaneSlices } = require('../../pentacle-chat-core/src/services/laneSlices.ts');
const { createLaneReads } = require('../../renderer/next/lane_reads');

const freePort = () => new Promise((resolve, reject) => {
  const server = net.createServer();
  server.once('error', reject);
  server.listen(0, '127.0.0.1', () => { const { port } = server.address(); server.close(() => resolve(port)); });
});
const until = async (probe, label, ms = 60000) => {
  const deadline = Date.now() + ms;
  for (;;) {
    const value = await probe();
    if (value) return value;
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${label}`);
    await new Promise(resolve => setTimeout(resolve, 100));
  }
};
const listening = port => new Promise(resolve => {
  const socket = net.connect(port, '127.0.0.1', () => { socket.destroy(); resolve(true); });
  socket.once('error', () => resolve(false));
});

/** The gate's daemon on a fixed port; `start` again after `stop` reuses it, as in next_lanes_updates_wire.test.js. */
function gateDaemon(scratch, port) {
  let proc = null;
  const log = path.join(scratch, 'daemon.log');
  return {
    async start() {
      proc = spawn(PYTHON, [DAEMON, scratch, '--host', '127.0.0.1', '--port', String(port), '--local-host', 'local',
        '--db', path.join(scratch, 'sessions.db'), '--notifications-db', path.join(scratch, 'notifications.db'),
        '--assets-db', path.join(scratch, 'assets.db'), '--blob-root', path.join(scratch, 'blobs'), '--disable-hosts', '--disable-mirror',
        '--disable-nudges', '--disable-outbound-notices', '--disable-remote-presence', '--disable-reconciler'],
      { cwd: ROOT, stdio: ['ignore', fs.openSync(log, 'a'), fs.openSync(log, 'a')], env: fixtureDaemonEnv({}, scratch) });
      await until(() => listening(port), 'the gate daemon to listen', 90000);
    },
    async stop() {
      if (!proc) return;
      const exited = new Promise(resolve => proc.once('exit', resolve));
      proc.kill('SIGKILL');
      await exited;
      proc = null;
    },
  };
}

/** window.cc over the real bridge: buildCc -> ws bridge -> cc handlers -> a fresh chat-stream client -> the daemon. */
function realBridge({ url, tokenPath }) {
  const ChatStreamClient = require('../../main/chat_stream_client').constructor;
  const client = new ChatStreamClient();
  const listeners = new Set();
  client.init({ features: { chatUi: false }, chatStream: { url, tokenPath, autoStart: false, hosts: ['mock-host'], hostMap: { local: 'mock-host' } } },
    frame => { for (const listener of listeners) listener(frame); });
  const { createCcHandlers, createCollector } = require('../../main/cc_handlers');
  const { createWsBridge } = require('../../server/ws_bridge');
  const collector = createCollector();
  let bridge;
  createCcHandlers({ CONFIG: {}, chatStreamClient: client, authorizeLaneShow: sender => bridge.isAuthorizedSender(sender) }).register(collector);
  bridge = createWsBridge({ table: collector.table, logger: { warn() {}, info() {} } });
  const pending = new Map();
  let id = 0;
  const socket = { send(raw) { const reply = JSON.parse(raw); const waiter = pending.get(reply.id); if (waiter) { pending.delete(reply.id); waiter(reply); } } };
  bridge.addSocket(socket);
  const transport = {
    connectionState: { open: true, epoch: 1 },
    call: (method, ...args) => new Promise((resolve, reject) => {
      const n = ++id;
      pending.set(n, reply => reply.ok ? resolve(reply.result) : reject(Object.assign(new Error(reply.error?.message), { code: reply.error?.code })));
      bridge.handleMessage(socket, JSON.stringify({ id: n, method, args }));
    }),
    fire() {}, on() { return () => {}; },
  };
  const { buildCc } = require('../../renderer/web_cc');
  const cc = buildCc(transport, {});
  return { cc, client, onFrame: listener => { listeners.add(listener); return () => listeners.delete(listener); }, close() { client.destroy(); bridge.closeAll?.(); } };
}

test('the real daemon\'s slices reply carries the inventory\'s pair, and the Web read holds it for that pair', { timeout: 300000 }, async () => {
  const scratch = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-web-gate-')));
  fs.mkdirSync(path.join(scratch, 'memory', 'work'), { recursive: true });
  fs.mkdirSync(path.join(scratch, 'memory', 'epics'), { recursive: true });
  const memory = path.join(scratch, 'memory');
  const seed = JSON.parse(execFileSync(PYTHON, [SEEDER, '--scratch', scratch, '--db', path.join(scratch, 'sessions.db'), '--memory-root', memory],
    { cwd: ROOT, encoding: 'utf8', env: { ...process.env, PENTACLE_MEMORY_ROOT: memory } }));
  const [canal, meadow] = seed.lanes.map(lane => lane.lane_id);
  assert.deepEqual(seed.slices.map(slice => slice.name), ['Upper basin', 'Lower basin'], 'made in an order that is not the names\' order');
  execFileSync(PYTHON, [DAEMON, scratch, '--issue'], { cwd: ROOT });
  const port = await freePort(), daemon = gateDaemon(scratch, port);
  const url = `ws://127.0.0.1:${port}`, tokenPath = path.join(scratch, 'operator-auth', 'token');
  await daemon.start();
  const web = realBridge({ url, tokenPath });
  try {
    await until(async () => (await web.cc.getChatStreamState())?.connected === true, 'the Web client to connect');
    // The daemon's first lifecycle sweep pauses lanes without a working seat and moves their version; the pair is taken after it.
    const paused = state => [canal, meadow].every(id => (state?.work_lanes?.lanes || []).some(lane => lane.lane_id === id && lane.state === 'paused'));
    await until(async () => paused(await web.cc.getChatStreamState()), 'the daemon\'s first lifecycle sweep');
    const inventory = applyWorkLanesFrame(emptyWorkLanesInventory(), await web.cc.getChatStreamState());
    const inCanal = inventory.lanes.find(lane => lane.lane_id === canal);
    assert.match(inCanal.detail_revision, /^[0-9a-f]{64}$/);
    assert.equal(typeof inCanal.version, 'number');

    // The read as the page sends it, through the real client, bridge key and handlers.
    const reply = await web.cc.workLanesShow(canal, { membersLimit: 1, withSlices: true });
    assert.equal(reply.type, 'work_lanes.show.ok');
    assert.equal(reply.lane?.lane_id, canal, 'the lane id where lane_reads looks for it');
    assert.equal(reply.detail_revision, inCanal.detail_revision, 'the inventory\'s detail revision');
    assert.equal(reply.lane?.version, inCanal.version, 'the inventory\'s version');
    const parsed = parseLaneSlices(reply);
    assert.ok(parsed, 'the reply has the slices fields');
    const sent = reply.slices.map(({ slice_id, name }) => ({ slice_id, name }));
    assert.deepEqual(parsed.slices, sent, 'every slice, in the order sent');
    assert.deepEqual(Object.fromEntries(parsed.links), seed.links, 'a link for each linked goal');
    assert.equal(parsed.links.has(seed.loose_goal), false, 'the goal in no slice has no link');

    // The Web read: the controller over the same cc, fed the daemon's inventory as entry.js feeds it.
    const reads = createLaneReads({ show: (laneId, options) => web.cc.workLanesShow(laneId, options) });
    // As entry.js applyLaneFrame: a lost connection marks the slices for a new read, an inventory push counts only while
    // connected, and a connected snapshot brings the reconnect inventory.
    let connected = true;
    web.onFrame(frame => {
      if (frame?.connected === false) { connected = false; reads.disconnected(); return; }
      if (frame?.type === 'work_lanes.inventory') { if (connected) reads.updateInventory(applyWorkLanesFrame(inventory, frame)); return; }
      if (frame?.connected === true) { connected = true; if (frame.work_lanes) reads.updateInventory(applyWorkLanesFrame(inventory, frame)); }
    });
    reads.updateInventory(inventory);
    void reads.requestMembers(canal);
    void reads.requestMembers(meadow);
    const held = await until(() => { const got = reads.getSlices(canal); return got.status === 'held' && got; }, 'the canal slices to be held', 30000);
    assert.deepEqual(held.slices.slices, sent, 'held for the inventory\'s pair, in the order sent');
    assert.deepEqual(Object.fromEntries(held.slices.links), seed.links);
    const plain = await until(() => { const got = reads.getSlices(meadow); return got.status !== 'loading' && got; }, 'the meadow read to settle', 30000);
    assert.equal(plain.status, 'held', 'a lane without slices answers with the fields');
    assert.deepEqual(plain.slices.slices, [], 'and no slice, so its page is drawn as today');
    assert.equal(plain.slices.links.size, 0);

    // A reconnect: the next inventory of the same daemon reads again through updateSlices and holds the answer again.
    const asked = [];
    const show = web.cc.workLanesShow;
    web.cc.workLanesShow = (laneId, options) => { if (options?.withSlices) asked.push(laneId); return show.call(web.cc, laneId, options); };
    await daemon.stop();
    await until(async () => (await web.cc.getChatStreamState())?.connected === false, 'the connection to drop');
    await daemon.start();
    await until(async () => paused(await web.cc.getChatStreamState()), 'the reconnect snapshot');
    await until(() => asked.includes(canal), 'the reconnect inventory to read the slices again', 30000);
    const again = await until(() => { const got = reads.getSlices(canal); return got.status === 'held' && !reads.getSlices(canal).waiting && got; }, 'the reconnect answer', 30000);
    assert.deepEqual(again.slices.slices, sent);
    web.cc.workLanesShow = show;

    // A slices read with a cursor or a goal: the client refuses it before sending, and the daemon refuses it by its code.
    await assert.rejects(web.cc.workLanesShow(canal, { withSlices: true, changedAfter: '' }), 'the client refuses it before sending');
    for (const extra of [{ changed_after: '' }, { events_after: 'event-x' }, { members_after: 'spec-x' }, { goal_id: seed.loose_goal }]) {
      let refusal;
      try { refusal = await web.client.sendCommand({ type: 'work_lanes.show', lane_id: canal, with_slices: true, ...extra }, 'work_lanes.show', { rawResponse: true }); }
      catch (error) { refusal = error; }
      assert.equal(refusal?.error_code, 'work_lane_slice_read_invalid', `${Object.keys(extra)[0]}: ${JSON.stringify(refusal)}`);
    }
  } finally {
    web.close();
    await daemon.stop();
    fs.rmSync(scratch, { recursive: true, force: true });
  }
});
