'use strict';
// Focused proof, without Chrome, of the next-lanes-updates gate scenario's seed and wire steps, and of the updates module's
// seen rules over the same real bridge: lane_updates_gate_fixture.py seeds a gate-style scratch folder, the gate's own
// daemon (web_gate_daemon.py, its own operator credential) serves it on loopback, and window.cc is buildCc over the real
// ws bridge, cc handlers and chat-stream client. Run: node --import tsx --test test/e2e/next_lanes_updates_wire.test.js
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const net = require('node:net');
const path = require('node:path');
const { execFileSync, spawn, spawnSync } = require('node:child_process');

const ROOT = path.resolve(__dirname, '..', '..');
const SEEDER = path.join(__dirname, 'lib', 'lane_updates_gate_fixture.py');
const DAEMON = path.join(__dirname, 'lib', 'web_gate_daemon.py');
const PYTHON = process.env.PENTACLE_PYTHON || process.env.PYTHON || 'python3';
const { fixtureDaemonEnv } = require('./web_gate');
const scenario = require('./lib/next_lanes_updates_scenario');
// The served page runs these from their source text, where nothing of the scenario module is in scope; so does this proof.
const fromSource = fn => new Function(`return (${fn.toString()});`)();
const laneUpdatesWire = fromSource(scenario.laneUpdatesWire), marks = fromSource(scenario.marks);
const { createLaneFeed, createUpdatesVisit, markShown } = require('../../renderer/next/lanes_updates');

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
function gateScratch() {
  const scratch = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-web-gate-')));
  fs.mkdirSync(path.join(scratch, 'memory', 'work'), { recursive: true });
  fs.mkdirSync(path.join(scratch, 'memory', 'epics'), { recursive: true });
  return scratch;
}
const seedArgs = scratch => [SEEDER, '--scratch', scratch, '--db', path.join(scratch, 'sessions.db'), '--memory-root', path.join(scratch, 'memory')];

/**
 * The gate's daemon on a fixed port; `start` again after `stop` reuses the port, as the gate's startDaemonSamePort does. The
 * scenario's seeded daemon is always that restart, so every start here takes the environment it is given (web_gate.js).
 */
function gateDaemon(scratch, port) {
  let proc = null;
  const log = path.join(scratch, 'daemon.log');
  return {
    async start() {
      proc = spawn(PYTHON, [DAEMON, scratch, '--host', '127.0.0.1', '--port', String(port), '--local-host', 'local',
        '--db', path.join(scratch, 'sessions.db'), '--notifications-db', path.join(scratch, 'notifications.db'),
        '--assets-db', path.join(scratch, 'assets.db'), '--blob-root', path.join(scratch, 'blobs'), '--disable-hosts', '--disable-mirror',
        '--disable-nudges', '--disable-outbound-notices', '--disable-remote-presence', '--disable-reconciler'],
      { cwd: ROOT, stdio: ['ignore', fs.openSync(log, 'a'), fs.openSync(log, 'a')],
        env: fixtureDaemonEnv({}, scratch) });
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
function realBridge({ url, tokenPath, withoutFeed = false }) {
  const { ChatStreamClient } = { ChatStreamClient: require('../../main/chat_stream_client').constructor };
  const client = new ChatStreamClient();
  if (withoutFeed) {
    const hello = client._helloPayload.bind(client);
    client._helloPayload = (...args) => { const payload = hello(...args); delete payload.capabilities.work_lane_updates_v1; return payload; };
  }
  const frames = [];
  const listeners = new Set();
  client.init({ features: { chatUi: false }, chatStream: { url, tokenPath, autoStart: false, hosts: ['mock-host'], hostMap: { local: 'mock-host' } } },
    frame => { frames.push(frame); for (const listener of listeners) listener(frame); });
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
  return { cc, client, frames, onFrame: listener => { listeners.add(listener); return () => listeners.delete(listener); }, close() { client.destroy(); bridge.closeAll?.(); } };
}

test('the seed refuses any folder that is not a gate scratch folder', () => {
  const other = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'not-a-gate-')));
  const scratch = gateScratch();
  try {
    const refused = [
      [SEEDER, '--scratch', other, '--db', path.join(other, 'sessions.db'), '--memory-root', path.join(other, 'memory')],
      [SEEDER, '--scratch', scratch, '--db', path.join(scratch, 'sessions.db'), '--memory-root', other],
      [SEEDER, '--scratch', scratch, '--db', path.join(other, 'sessions.db'), '--memory-root', path.join(scratch, 'memory')],
    ];
    for (const args of refused) {
      const result = spawnSync(PYTHON, args, { cwd: ROOT, encoding: 'utf8' });
      assert.equal(result.status, 2, result.stderr);
    }
    const env = { ...process.env, PENTACLE_MEMORY_ROOT: other };
    assert.equal(spawnSync(PYTHON, seedArgs(scratch), { cwd: ROOT, encoding: 'utf8', env }).status, 2, 'another memory root in the environment is refused');
    assert.deepEqual(fs.readdirSync(other), [], 'nothing was written outside the gate folder');
    assert.equal(fs.existsSync(path.join(scratch, 'sessions.db')), false);
  } finally {
    fs.rmSync(other, { recursive: true, force: true });
    fs.rmSync(scratch, { recursive: true, force: true });
  }
});

test('the gate daemon serves the seeded feed through the real bridge, and the module marks as the phone does', { timeout: 300000 }, async () => {
  const scratch = gateScratch();
  const seed = JSON.parse(execFileSync(PYTHON, seedArgs(scratch), { cwd: ROOT, encoding: 'utf8', env: { ...process.env, PENTACLE_MEMORY_ROOT: path.join(scratch, 'memory') } }));
  assert.equal(seed.lanes.length, 2);
  assert.equal(seed.rows.length, 37);
  assert.deepEqual(seed.rows.slice(0, 2).map(row => row.kind), ['major_decision', 'item_waiting']);
  assert.deepEqual([...new Set(seed.rows.map(row => row.kind))].sort(), ['item_blocked', 'item_done', 'item_waiting', 'major_decision']);
  execFileSync(PYTHON, [DAEMON, scratch, '--issue'], { cwd: ROOT });
  const port = await freePort(), daemon = gateDaemon(scratch, port);
  const url = `ws://127.0.0.1:${port}`, tokenPath = path.join(scratch, 'operator-auth', 'token');
  await daemon.start();
  const web = realBridge({ url, tokenPath });
  try {
    await until(async () => (await web.cc.getChatStreamState())?.connected === true, 'the Web client to connect');
    // The daemon's first lane lifecycle sweep after its start pauses the seeded lanes, which have no working seat; the checks
    // run after it, so a seeded lane the sweep would close shows here every time rather than by timing.
    await until(async () => ((await web.cc.getChatStreamState())?.work_lanes?.lanes || []).some(lane => lane.lane_id === seed.lanes[0].lane_id && lane.state === 'paused'),
      'the daemon\'s first lifecycle sweep');
    const checks = await laneUpdatesWire(web.cc, seed);
    for (const item of checks) assert.equal(item.ok, true, `${item.label}: ${JSON.stringify(item.detail)}`);
    assert.equal(checks.length, 7);
    assert.ok((await marks(web.cc)).every(([, mark]) => mark === null), 'the wire steps mark nothing');

    // The module's feed over the same bridge, fed the client's frames as entry.js feeds it.
    const source = createLaneFeed({ read: request => web.cc.workLanesUpdates(request), mark: request => web.cc.workLanesUpdatesSeen(request) });
    web.onFrame(frame => source.frame(frame));
    source.frame({ type: 'snapshot', ...(await web.cc.getChatStreamState()) });
    const feed = source.getFeed();
    assert.ok(feed, 'the confirmed connection gives a feed');

    // Shown lines by id: the home tile's newest line only.
    const inventory = (await web.cc.getChatStreamState()).work_lanes;
    markShown(feed, [inventory.latest_update]);
    let now = await until(async () => { const all = await marks(web.cc); return all[0][1] !== null && all; }, 'the shown line to be marked');
    assert.deepEqual(now.filter(([, mark]) => mark !== null).map(([id]) => id), [seed.rows[0].update_id]);

    // A lane list: one scope mark through its head, that lane only, dots kept for the visit.
    const lane = seed.lanes[0], own = new Set(seed.rows.filter(row => row.lane_id === lane.lane_id).map(row => row.update_id));
    const laneVisit = createUpdatesVisit(feed, lane.lane_id);
    await until(() => laneVisit.state === 'ready', 'the lane list');
    now = await until(async () => { const all = await marks(web.cc); return all.filter(([id]) => own.has(id)).every(([, mark]) => mark !== null) && all; }, 'the lane scope mark');
    const laneMarks = new Set(now.filter(([id]) => own.has(id) && id !== seed.rows[0].update_id).map(([, mark]) => mark));
    assert.equal(laneMarks.size, 1);
    assert.ok(now.filter(([id]) => !own.has(id)).every(([, mark]) => mark === null), 'other lanes stay unseen');
    assert.ok(laneVisit.rows.filter(row => row.update_id !== seed.rows[0].update_id).every(row => laneVisit.isNew(row)), 'the visit keeps its dots');
    laneVisit.destroy();

    // The all-lanes list: page one of 30, one scope mark, page two on request.
    const allVisit = createUpdatesVisit(feed, null);
    await until(() => allVisit.state === 'ready', 'the all-lanes list');
    assert.equal(allVisit.rows.length, 30);
    assert.equal(allVisit.hasMore, true);
    allVisit.more();
    await until(() => allVisit.rows.length === 37, 'page two');
    assert.equal(allVisit.hasMore, false);
    now = await until(async () => { const all = await marks(web.cc); return all.every(([, mark]) => mark !== null) && all; }, 'everything seen');
    const before = JSON.stringify(now);

    // A reconnect gives a new feed and marks nothing; a visit of the old feed sends nothing more.
    const stale = createUpdatesVisit(feed, null);
    await daemon.stop();
    await until(() => source.getFeed() === null, 'the feed to end with the connection');
    await daemon.start();
    await until(() => source.getFeed() !== null, 'a new feed on the new connection');
    assert.notEqual(source.getFeed(), feed);
    stale.more();
    await new Promise(resolve => setTimeout(resolve, 1500));
    assert.equal(JSON.stringify(await marks(web.cc)), before, 'nothing was marked across the reconnect');
    stale.destroy();

    // A list kept open across a reconnect: its scope is marked once, on its opening. A row arrives while the page is away;
    // the list reads page one again on the new connection as the same visit, sends no seen request, and the row stays new.
    const seen = [];
    const send = web.cc.workLanesUpdatesSeen;
    web.cc.workLanesUpdatesSeen = request => { seen.push(request); return send.call(web.cc, request); };
    const opened = createUpdatesVisit(source.getFeed(), null);
    await until(() => opened.state === 'ready' && seen.length === 1, 'the opening\'s one scope mark');
    const carried = typeof opened.carry === 'function' ? opened.carry() : null;
    opened.destroy();
    await daemon.stop();
    await until(() => source.getFeed() === null, 'the feed to end again');
    const away = JSON.parse(execFileSync(PYTHON, [...seedArgs(scratch), '--append-decision', 'Paint the deck grey.'],
      { cwd: ROOT, encoding: 'utf8', env: { ...process.env, PENTACLE_MEMORY_ROOT: path.join(scratch, 'memory') } }));
    await daemon.start();
    await until(() => source.getFeed() !== null, 'a third feed');
    const continued = createUpdatesVisit(source.getFeed(), null, null, carried);
    await until(() => continued.state === 'ready', 'the list read again');
    await new Promise(resolve => setTimeout(resolve, 1500));
    assert.deepEqual(seen.slice(1), [], 'no seen request on the new connection');
    const arrived = continued.rows[0];
    assert.equal(arrived.lane_id, away.lane_id);
    assert.equal(arrived.seen_mark, null);
    assert.equal(continued.isNew(arrived), true, 'the row that arrived while away is new');
    assert.deepEqual((await marks(web.cc)).filter(([, mark]) => mark === null).map(([id]) => id), [arrived.update_id], 'only that row is unseen');
    continued.destroy();
  } finally {
    web.close();
    await daemon.stop();
  }

  // A Web client that does not ask for the feed gets none and can mark nothing.
  await daemon.start();
  const plain = realBridge({ url, tokenPath, withoutFeed: true });
  try {
    await until(async () => (await plain.cc.getChatStreamState())?.connected === true, 'the plain client to connect');
    const state = await plain.cc.getChatStreamState();
    assert.notEqual(state.capabilities?.work_lane_updates_v1, true);
    assert.equal('updates_new' in (state.work_lanes || {}), false);
    const source = createLaneFeed({ read: request => plain.cc.workLanesUpdates(request), mark: request => plain.cc.workLanesUpdatesSeen(request) });
    source.frame({ type: 'snapshot', ...state });
    assert.equal(source.getFeed(), null);
    await assert.rejects(plain.cc.workLanesUpdatesSeen({ scope: 'all', through: 1 }));
  } finally {
    plain.close();
    await daemon.stop();
    fs.rmSync(scratch, { recursive: true, force: true });
  }
});
