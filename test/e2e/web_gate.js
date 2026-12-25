#!/usr/bin/env node
'use strict';
const { headlessChromeArgs, localChromeEnv } = require('./lib/local_chrome.cjs');

// ── Pentacle web-mode E2E gate (lane 3 of spec_pentacle__web_mode_2026_09) ───
//
//   node test/e2e/web_gate.js [--keep] [--cdp-port N] [--timeout MS]
//   node test/e2e/web_gate.js --profile <config.js>   # by-hand, external daemon
//
// The deterministic predeploy gate for web mode. With no --profile it is fully
// hermetic: it seeds a scratch chat-stream-v2 sessions DB (three visible sessions
// + transcripts), boots a loopback daemon against that DB, serves the web
// bundle from server/, drives it in real headless Chrome over CDP, and runs the
// named scenario functions from lib/web_scenarios.js. Every terminal action
// touches only a local `ptest-web-*` tmux session; nothing is spawned, closed,
// or sent on any shared/production daemon.
//
// --keep retains debug files only; every run still stops its owned browser.
// Exit 0 = every scenario passed and required cleanup completed.

const fs = require('fs');
const net = require('net');
const { createHash, randomBytes } = require('crypto');
const os = require('os');
const path = require('path');
const { spawn, execFileSync } = require('child_process');

const cdp = require('./lib/cdp');
const { daemonLogTail } = require('./lib/daemon_log_tail');
const scenarios = require('./lib/web_scenarios');
const { dispatchScenario } = require('./lib/scenario_dispatch');
const { REBIND_HOST } = require('./lib/cross_origin_scenario');
const { installLinkedChatFixture } = require('./lib/next_linked_chat');

const catalogFixtures = require('./lib/dashboard_catalog_fixture');
const { startHostedModelerFixture } = require('./lib/hosted_modeler_fixture');
const { startFakeCosmo } = require('./lib/fake_cosmo_server');
const { withRuntimeDirectory, execWithRuntimeDirectory } = require('./lib/runtime_directory');
const CONSUMER_ROOT = process.env.PENTACLE_WEB_GATE_CONSUMER_ROOT
  ? fs.realpathSync(process.env.PENTACLE_WEB_GATE_CONSUMER_ROOT) : path.join(__dirname, '..', '..');
// An installed consumer supplies its own immutable server and deployed dist.
const installed = !!process.env.PENTACLE_WEB_GATE_CONSUMER_ROOT;
const hostEntry = path.join(CONSUMER_ROOT, installed ? 'server' : 'test/e2e/lib/fixture_web.js');
const { main: startHost } = require(hostEntry);

const ROOT = path.join(__dirname, '..', '..');
const CHROME_CANDIDATES = [
  process.env.PENTACLE_CHROME,
  process.env.CHROME_BIN,
  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  '/Applications/Chromium.app/Contents/MacOS/Chromium',
  'google-chrome',
  'google-chrome-stable',
  'chromium',
  'chromium-browser',
].filter(Boolean);
const SEEDER = path.join(__dirname, 'lib', 'seed_web_gate.py');
const DAEMON = path.join(__dirname, 'lib', 'web_gate_daemon.py');

// The seeded fixture — MUST match test/e2e/lib/seed_web_gate.py TRANSCRIPT.
const FIXTURE = {
  host: 'local',
  sessionName: 'web-gate-1',
  streamId: 'local:web-gate-1',
  transcript: [
    { kind: 'USER', text: 'hello from the web gate fixture' },
    { kind: 'ASSIST_TEXT', text: 'fixture assistant reply for the web gate' },
  ],
};

function parseArgs(argv) {
  const args = { profile: null, cdpPort: 0, keep: false, timeoutMs: 30000, python: process.env.PENTACLE_PYTHON || 'python3', scenarios: [] };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--profile') args.profile = argv[++i];
    else if (a === '--cdp-port') args.cdpPort = Number(argv[++i]);
    else if (a === '--timeout') args.timeoutMs = Number(argv[++i]);
    else if (a === '--python') args.python = argv[++i];
    else if (a === '--keep') args.keep = true;
    else if (a === '--scenario') {
      const name = argv[++i];
      if (!scenarios.SCENARIOS.some(([known]) => known === name)) throw new Error(`unknown scenario: ${name}`);
      if (!args.scenarios.includes(name)) args.scenarios.push(name);
    }
    else throw new Error(`unknown argument: ${a}`);
  }
  return args;
}

function resolveChrome({ required = true, absolute = false } = {}) {
  for (const bin of CHROME_CANDIDATES) {
    if (path.isAbsolute(bin)) {
      try { fs.accessSync(bin, fs.constants.X_OK); return bin; } catch { /* next */ }
    } else {
      try {
        const executable = execFileSync('which', [bin], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }).trim();
        return absolute ? path.resolve(executable) : bin;
      } catch { /* next */ }
    }
  }
  if (required) throw new Error(`no Chrome/Chromium on PATH (tried ${CHROME_CANDIDATES.join(', ')})`);
}

function tmux(args, opts = {}) {
  return execFileSync('tmux', args, { encoding: 'utf8', ...opts }).trim();
}

function freePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.on('error', reject);
    srv.listen(0, '127.0.0.1', () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });
}

const daemonStartupTimeoutMs = scenarioTimeoutMs => Math.max(30000, scenarioTimeoutMs);

function waitForListen(port, timeoutMs, isDead = () => false) {
  const deadline = Date.now() + timeoutMs;
  return new Promise((resolve, reject) => {
    const tryOnce = () => {
      if (isDead()) { reject(new Error(`daemon exited before listening on ${port}`)); return; }
      const sock = net.connect(port, '127.0.0.1');
      sock.once('connect', () => { sock.destroy(); resolve(); });
      sock.once('error', () => {
        sock.destroy();
        if (isDead()) reject(new Error(`daemon exited before listening on ${port}`));
        else if (Date.now() > deadline) reject(new Error(`daemon did not listen on ${port} within ${timeoutMs}ms`));
        else setTimeout(tryOnce, 150);
      });
    };
    tryOnce();
  });
}

function onceExit(proc, timeoutMs = 3000) {
  return new Promise((resolve) => {
    if (!proc || proc.exitCode !== null || proc.signalCode !== null) { resolve(true); return; }
    if (timeoutMs <= 0) { resolve(false); return; }
    let timer;
    const finish = (exited) => { clearTimeout(timer); proc.removeListener('exit', onExit); resolve(exited); };
    const onExit = () => finish(true);
    proc.once('exit', onExit);
    timer = setTimeout(() => finish(false), timeoutMs);
  });
}

async function stopOwnedProcess(proc, graceMs = 3000) {
  if (!proc) return { pid: null, exited: true, forced: false };
  let forced = false;
  if (proc.exitCode === null && proc.signalCode === null) {
    try { proc.kill('SIGTERM'); } catch { /* verify exit below */ }
    if (!await onceExit(proc, graceMs)) {
      forced = true;
      try { proc.kill('SIGKILL'); } catch { /* verify exit below */ }
      if (!await onceExit(proc, graceMs)) {
        throw new Error(`CLEANUP_FAIL: owned process ${proc.pid} survived SIGKILL`);
      }
    }
  }
  return { pid: proc.pid, exited: true, forced, exit_code: proc.exitCode, signal: proc.signalCode };
}

function cleanupFailure(message, inspection) {
  const error = new Error(`CLEANUP_FAIL: ${message}`);
  error.inspection = inspection;
  return error;
}

function groupAlive(pgid, deadline, inspection) {
  try { process.kill(-pgid, 0); return true; } catch (error) {
    const observed = { pgid, probe_error: { code: error.code, message: error.message }, probe_observed_at: new Date().toISOString() };
    if (error.code === 'ESRCH') {
      if (inspection.length) inspection.push(observed);
      return false;
    }
    inspection.push(observed);
    if (error.code === 'EPERM' && process.platform === 'darwin') {
      observed.scan_started_at = new Date().toISOString();
      try {
        const remaining = deadline - Date.now();
        if (remaining <= 0) throw new Error('cleanup deadline reached');
        observed.members = require('../../scripts/lib/test-runner').groupMembers(pgid, remaining);
        if (!Array.isArray(observed.members)) throw new Error('missing complete process group scan');
        if (Date.now() > deadline) throw new Error('scan completed after cleanup deadline');
        return observed.members.length > 0;
      } catch (scanError) {
        observed.scan_error = scanError.message;
      } finally {
        observed.scan_finished_at = new Date().toISOString();
      }
    }
    throw cleanupFailure(`cannot inspect owned process group ${pgid}: ${error.message}` +
      (observed.scan_error ? ` (${observed.scan_error})` : ''), inspection);
  }
}

async function groupEmpty(pgid, deadline, inspection) {
  while (groupAlive(pgid, deadline, inspection)) {
    const remaining = deadline - Date.now();
    if (remaining <= 0) return false;
    await new Promise((resolve) => setTimeout(resolve, Math.min(50, remaining)));
    if (inspection.length && Date.now() > deadline) {
      throw cleanupFailure(`cannot verify owned process group ${pgid} before cleanup deadline`, inspection);
    }
  }
  return true;
}

// With a session, Chrome is first asked to close itself (Browser.close) and its exit awaited,
// within CHROME_CLOSE_MS in all; stopOwnedGroup then ends whatever is left. Without a session
// (attach failed) nothing is asked. The result goes into chrome_cleanup.normal_close.
const CHROME_CLOSE_MS = 3000;
async function closeChromeNormally(session, proc) {
  if (!session || !proc || !proc.pid) return { attempted: false, closed: false };
  // Sent without awaiting a reply: Chrome may drop the socket before it answers, and a pending
  // session.send would keep its own 30 s timer alive. Only the exit is awaited, within the bound.
  let error = null;
  try { session.ws.send(JSON.stringify({ id: 2147483647, method: 'Browser.close' })); } catch (e) { error = e.message; }
  const started = Date.now();
  const closed = error ? false : await onceExit(proc, CHROME_CLOSE_MS);
  return { attempted: true, closed, ms: Date.now() - started, ...(closed ? {} : { error: error || `Chrome did not exit within ${CHROME_CLOSE_MS} ms of Browser.close` }) };
}

// A failed CDP attach and final teardown can both stop the same child. Share
// its deadline and result so a second caller cannot reauthorize signalling.
const ownedGroupStops = new WeakMap();
function stopOwnedGroup(proc, graceMs = 3000) {
  if (!proc || !proc.pid) return Promise.resolve({ pid: null, exited: true, forced: false });
  if (!ownedGroupStops.has(proc)) ownedGroupStops.set(proc, stopGroup(proc, graceMs));
  return ownedGroupStops.get(proc);
}

// A helper can outlive its leader in the owned group. A denied probe or signal
// makes all later checks read-only, even if the group becomes accessible again.
async function stopGroup(proc, graceMs) {
  const pgid = proc.pid;
  const inspection = [];
  let deadline = Date.now() + graceMs;
  let forced = false;
  let alive = groupAlive(pgid, deadline, inspection);
  for (const signal of ['SIGTERM', 'SIGKILL']) {
    if (!alive) break;
    if (!inspection.length) {
      if (signal === 'SIGKILL') {
        forced = true;
        deadline = Date.now() + graceMs;
      }
      try { process.kill(-pgid, signal); } catch (error) {
        if (error.code === 'ESRCH') { alive = false; break; }
        inspection.push({ pgid, signal, signal_error: { code: error.code, message: error.message } });
        if (error.code !== 'EPERM') throw cleanupFailure(`cannot signal owned process group ${pgid}: ${error.message}`, inspection);
      }
      if (!inspection.length) await onceExit(proc, Math.max(0, deadline - Date.now()));
    }
    alive = !await groupEmpty(pgid, deadline, inspection);
    if (alive && inspection.length) {
      throw cleanupFailure(`owned process group ${pgid} still present at cleanup deadline`, inspection);
    }
  }
  if (alive) throw cleanupFailure(`owned process group ${pgid} survived SIGKILL`, inspection);
  if (!await onceExit(proc, Math.max(0, deadline - Date.now()))) {
    throw cleanupFailure(`owned child ${pgid} exit was not observed`, inspection);
  }
  return { pid: pgid, exited: true, forced, ...(inspection.length ? { inspection } : {}) };
}

// server/index.js main() installs SIGINT/SIGTERM listeners that process.exit(0) and are never
// removed. Drop exactly the ones this call added so the gate's own handlers decide the exit.
async function startHostKeepingSignals(argv) {
  const before = { SIGINT: process.listeners('SIGINT'), SIGTERM: process.listeners('SIGTERM') };
  try {
    return await startHost(argv);
  } finally {
    for (const signal of Object.keys(before)) {
      for (const listener of process.listeners(signal)) {
        if (!before[signal].includes(listener)) process.removeListener(signal, listener);
      }
    }
  }
}

function assertNotStopping(runtime) {
  if (runtime.stopping) throw new Error(`gate interrupted by ${runtime.stopping}`);
}

class Report {
  constructor(dir) { this.dir = dir; this.steps = []; this.diagnostics = []; fs.mkdirSync(dir, { recursive: true }); }
  ok(name, passed, detail = null) {
    this.steps.push({ name, ok: !!passed, detail });
    console.log(`   ${passed ? '✓' : '✗'} ${name}${passed ? '' : `  ${JSON.stringify(detail)}`}`);
    if (!passed) throw new Error(`assertion failed: ${name}`);
  }
  note(text) { console.log(`   · ${text}`); }
  diagnostic(name, detail) {
    this.diagnostics.push({ name, detail });
    console.log(`   · ${name}: ${JSON.stringify(detail)}`);
  }
  write(extra = {}) {
    const failedScenarios = extra.failedScenarios || 0;
    // A setup/teardown error (the catch path) is a FAIL even though no scenario
    // step recorded a failure — the verdict artifact must match the non-zero exit.
    const status = (this.steps.every((s) => s.ok) && failedScenarios === 0 && !extra.error) ? 'PASS' : 'FAIL';
    const verdict = {
      scenario: 'web_gate', at: new Date().toISOString(),
      status,
      steps: this.steps, diagnostics: this.diagnostics, ...extra,
    };
    fs.writeFileSync(path.join(this.dir, 'verdict.json'), JSON.stringify(verdict, null, 2));
    return verdict;
  }
}

// `mic` (one scenario only): { micServerUrl, hostNames } enables the MIC panel
// against an unused loopback port, with no start command, so no mic service
// can run; hostNames names the web host for the room Source label.
// A catalog web-adapter board and its private server module for the dashboard scenarios.
const FIXTURE_BOARD = `(window.DASHBOARDS = window.DASHBOARDS || []).push({ id: 'fixture-board', name: 'Fixture Board',
  mount(container, ctx) {
    const node = container.ownerDocument.createElement('p');
    node.dataset.fixtureBoard = ''; node.dataset.apiBase = ctx.apiBase; node.textContent = 'loading';
    node.dataset.mode = ctx.mode; node.dataset.target = JSON.stringify(ctx.target || []);
    container.append(node);
    fetch(ctx.apiBase + 'ping').then(r => r.text()).then(text => { node.textContent = text; }, () => { node.textContent = 'failed'; });
    return { node };
  },
  unmount(refs) { refs.node.remove(); } });
`;
const FIXTURE_BOARD_SHA256 = createHash('sha256').update(FIXTURE_BOARD).digest('hex');
const FIXTURE_BOARD_MODULE = `module.exports.create = ({ options }) => (req, res, subpath) => {
  if (subpath !== 'ping') return res.writeHead(404).end();
  res.writeHead(200, { 'content-type': 'text/plain' }).end(options.reply);
};
`;

function writeProfile(scratch, daemonPort, modelerFixtureUrl = null, catalog = null, mic = null, singleHost = false) {
  const dashboards = {
    // Library changes reach the listing within a second, not the production 5 s.
    ...(fs.existsSync(path.join(scratch, 'design-library')) ? { designLibraryRoot: path.join(scratch, 'design-library'), designLibraryPollMs: 1000 } : {}),
    // Dashboard scenarios opt in to a seeded catalog; the default gate
    // profile has no catalog (the public empty default).
    ...(catalog ? { catalogSpecId: catalog.specId, catalogRoot: catalog.root } : {}),
    ...(catalog?.serverModules ? { serverModules: catalog.serverModules } : {}),
  };
  const config = {
    appName: 'Pentacle',
    features: { mic: !!mic, chatUi: true, inputBar: true, dashboards: true, assistantRole: 'web-gate-chat-tools-protected' },
    ...(mic ? { micServerUrl: mic.micServerUrl, hostNames: mic.hostNames } : {}),
    ...(modelerFixtureUrl ? { dashboardHub: { url: modelerFixtureUrl } } : {}),
    ...(Object.keys(dashboards).length ? { dashboards } : {}),
    tmux: 'tmux',
    // Contrast scenarios exercise real machine glyphs, which require multiple hosts.
    hosts: singleHost ? { local: { kind: 'local' } } : { local: { kind: 'local' }, local2: { kind: 'local' } },
    agents: {},
    chatStream: {
      url: `ws://127.0.0.1:${daemonPort}`,
      localHost: 'local',
      hosts: singleHost ? ['local'] : ['local', 'local2'],
      // An isolated credential exercises the real operator authentication contract.
      tokenPath: path.join(scratch, 'operator-auth', 'token'),
    },
  };
  const file = path.join(scratch, 'web_gate_profile.js');
  fs.writeFileSync(file, `'use strict';\nmodule.exports = ${JSON.stringify(config, null, 2)};\n`);
  return file;
}

// With the scratch folder, also that folder's memory root and a 1 s work index sweep: every start of the fixture daemon,
// the first and a same-port restart, is then the same daemon.
function fixtureDaemonEnv(extra, scratch = null) {
  const env = { ...process.env, ...extra,
    ...(scratch ? { PENTACLE_MEMORY_ROOT: path.join(scratch, 'memory'), WORK_INDEX_SWEEP_S: '1' } : {}) };
  for (const key of [
    'PENTACLE_DAEMON_PROGRESS_PATH', 'PENTACLE_DAEMON_INSTANCE_ID',
    'PENTACLE_DAEMON_STDOUT_PATH', 'PENTACLE_DAEMON_STDERR_PATH',
    'PENTACLE_DOT_TLS_PORT', 'PENTACLE_DOT_TLS_BINDS',
    'PENTACLE_DOT_TLS_CERT', 'PENTACLE_DOT_TLS_KEY',
  ]) delete env[key];
  return env;
}

async function startDaemon(args, scratch, runtime, fixtures = [
  FIXTURE,
  { host: 'local', sessionName: 'web-gate-survivor', streamId: 'local:web-gate-survivor' },
  { host: 'local2', sessionName: 'web-gate-second-host', streamId: 'local2:web-gate-second-host' },
  { host: 'local', sessionName: 'web-gate-seam', streamId: 'local:web-gate-seam' },
  { host: 'local', sessionName: 'web-gate-wrap-paste', streamId: 'local:web-gate-wrap-paste' },
  { host: 'local', sessionName: 'web-gate-empty', streamId: 'local:web-gate-empty' },
]) {
  const db = path.join(scratch, 'sessions.db');
  const fixtureMemory = path.join(scratch, 'memory');
  fs.mkdirSync(path.join(fixtureMemory, 'work'), { recursive: true });
  fs.mkdirSync(path.join(fixtureMemory, 'epics'), { recursive: true });
  execFileSync(args.python, [DAEMON, scratch, '--issue'], { cwd: ROOT });
  runtime.fixtureOperatorTokenPath = path.join(scratch, 'operator-auth', 'token');
  runtime.fixtureScratch = scratch;
  // Hermetic ASR: the daemon never reaches a real mic backend (web_gate_daemon.py).
  fs.writeFileSync(path.join(scratch, 'asr-stub.json'), JSON.stringify({ text: 'Hermetic server transcript' }));
  // Seed BEFORE boot: the daemon rebuilds its inventory purely from this DB.
  runtime.fixtureTokens = {};
  const seed = fixtures.map(fixture => {
    const token = randomBytes(32).toString('hex');
    const tokenFile = path.join(scratch, `${fixture.sessionName}.token`);
    fs.writeFileSync(tokenFile, token, { mode: 0o600 });
    runtime.fixtureTokens[fixture.streamId] = token;
    return execFileSync(args.python, [SEEDER, '--db', db, '--host', fixture.host,
      '--session', fixture.sessionName, '--token-file', tokenFile, '--blob-root', path.join(scratch, 'blobs')], { encoding: 'utf8', cwd: ROOT });
  }).join('');
  const daemonLog = fs.openSync(path.join(scratch, 'daemon.log'), 'a');

  // Retry on a lost port race (another process grabs the freePort() port before
  // the daemon binds it): a fresh port each attempt. The child is registered in
  // `runtime` BEFORE the readiness await so teardown can always kill it even if
  // startup fails mid-flight (no leaked daemon).
  let lastErr;
  for (let attempt = 0; attempt < 4; attempt++) {
    assertNotStopping(runtime);
    const port = await freePort();
    assertNotStopping(runtime);
    const startupLogOffset = fs.fstatSync(daemonLog).size;
    const startedAt = process.hrtime.bigint();
    const proc = spawn(args.python, [DAEMON, scratch,
      '--host', '127.0.0.1', '--port', String(port), '--local-host', 'local',
      '--db', db,
      '--notifications-db', path.join(scratch, 'notifications.db'),
      '--assets-db', path.join(scratch, 'assets.db'),
      '--blob-root', path.join(scratch, 'blobs'),
      '--disable-hosts', '--disable-mirror', '--disable-nudges',
      '--disable-outbound-notices', '--disable-remote-presence',
      // Fixture sessions have no pane; the 60 s reconciler would close them mid-gate.
      '--disable-reconciler',
    ], { cwd: ROOT, stdio: ['ignore', daemonLog, daemonLog],
      env: fixtureDaemonEnv({ ...runtime.modelerFixture?.policyEnv, PENTACLE_WEB_GATE_COSMO_URL: runtime.fakeCosmo?.url || '' },
        scratch) });
    runtime.daemonProc = proc;
    let dead = false;
    proc.once('exit', () => { dead = true; });
    try {
      const startupBound = daemonStartupTimeoutMs(args.timeoutMs);
      await waitForListen(port, startupBound, () => dead);
      const listenMs = Number(process.hrtime.bigint() - startedAt) / 1e6;
      // Bind-first bootstrap can serve a snapshot before error-alerts/finisher
      // setup. This fixture needs the committed path, not the legacy fallback.
      // The existing startup line follows configure_error_alerts; the byte
      // offset prevents a previous owned process's log from satisfying readiness.
      const readyDeadline = Date.now() + startupBound;
      while (!fs.readFileSync(path.join(scratch, 'daemon.log')).subarray(startupLogOffset)
        .includes(Buffer.from('awaiter-resolution: every'))) {
        if (dead) throw new Error('owned daemon exited before outbound setup');
        if (Date.now() >= readyDeadline) throw new Error('owned daemon outbound setup timed out');
        await cdp.sleep(50);
      }
      const readyMs = Number(process.hrtime.bigint() - startedAt) / 1e6;
      return { proc, port, seed: seed.trim(), listenMs: Math.round(listenMs), readyMs: Math.round(readyMs), startupBound };
    } catch (e) {
      lastErr = e;
      try { proc.kill('SIGKILL'); } catch {}
      await onceExit(proc);
      runtime.daemonProc = null;
    }
  }
  const secrets = Object.values(runtime.fixtureTokens || {});
  try { secrets.push(fs.readFileSync(runtime.fixtureOperatorTokenPath, 'utf8').trim()); } catch { /* unreadable fixture token */ }
  lastErr = lastErr || new Error('daemon failed to start');
  lastErr.daemonLogTail = daemonLogTail(path.join(scratch, 'daemon.log'), secrets);
  try { fs.closeSync(daemonLog); } catch {}
  throw lastErr || new Error('daemon failed to start');
}

async function run(args) {
  return withRuntimeDirectory((runtimeDir, cleanupRuntime) => runIsolated(args, runtimeDir, cleanupRuntime));
}

const SIGNAL_NAMES = ['SIGINT', 'SIGTERM', 'SIGHUP'];

async function runIsolated(args, runtimeDir, cleanupRuntime) {
  const report = new Report(allocateReportDir());
  const scratch = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-web-gate-')));
  const userDataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-web-gate-chrome-'));
  const runtime = {};
  const chromeLog = [];
  let daemon = null; let host = null; let chrome = null; let session = null;
  const fixture = args.profile || args.servedUrl ? null : FIXTURE;
  let hostPort = null;
  let hostAuthArgs = [];

  const cleanup = async () => {
    const registryPath = path.join(scratch, 'operator-auth', 'registry.json');
    const tokenPath = path.join(scratch, 'operator-auth', 'token');
    const generatedCount = fs.existsSync(registryPath) ? Object.keys(JSON.parse(fs.readFileSync(registryPath, 'utf8')).credentials || {}).length : 0;
    const normalClose = await closeChromeNormally(session, chrome);
    try { if (session) session.close(); } catch {}
    let chromeCleanupError = null;
    try { runtime.chromeCleanup = { ...await stopOwnedGroup(chrome), normal_close: normalClose }; } catch (e) {
      chromeCleanupError = e;
      runtime.chromeCleanup = { pid: chrome && chrome.pid, exited: false, error: e.message, normal_close: normalClose,
        ...(e.inspection?.length ? { inspection: e.inspection } : {}) };
    }
    try { if (runtime.tmuxSession) tmux(['kill-session', '-t', `=${runtime.tmuxSession}`], { stdio: 'ignore' }); } catch {}
    try { if (runtime.freezeTmux) tmux(['kill-session', '-t', `=${runtime.freezeTmux}`], { stdio: 'ignore' }); } catch {}
    try { if (host) await host.close(); } catch {}
    let cosmoCleanupError = null;
    try { if (runtime.fakeCosmo) await runtime.fakeCosmo.close(); } catch (error) { cosmoCleanupError = error; }
    let modelerCleanupError = null;
    try { if (runtime.modelerFixture) await runtime.modelerFixture.close(); } catch (error) { modelerCleanupError = error; }
    // A restarted host runs as a subprocess (see restartHost); kill it too.
    let hostCleanupError = null;
    try { await stopOwnedProcess(runtime.hostProc); } catch (error) { hostCleanupError = error; }
    // Kill the daemon via the runtime handle FIRST: it always tracks the live
    // daemon (startDaemon sets it, and startDaemonSamePort replaces it on a
    // restart, whereas daemon.proc still points at the original), so preferring
    // it avoids orphaning a restarted daemon. `daemon.proc` is the fallback for
    // a readiness-failure mid-startup where runtime.daemonProc was cleared.
    const dproc = runtime.daemonProc || (daemon && daemon.proc);
    let daemonCleanupError = null;
    try { runtime.daemonCleanup = await stopOwnedProcess(dproc); }
    catch (e) {
      daemonCleanupError = e;
      runtime.daemonCleanup = { pid: dproc && dproc.pid, exited: false, error: String(e && e.message ? e.message : e) };
    }
    // Keep scratch evidence if its daemon or browser survived; deleting a live process's
    // files would hide the failed teardown. The verdict and exit code fail.
    if (!daemonCleanupError && !chromeCleanupError) {
      try { if (!args.keep) fs.rmSync(scratch, { recursive: true, force: true }); } catch {}
      try { if (!args.keep) fs.rmSync(userDataDir, { recursive: true, force: true }); } catch {}
    }
    runtime.fixtureAuthCleanup = { generated_credential_count: generatedCount, retained_for_debug: args.keep, registry_removed: !fs.existsSync(registryPath), token_removed: !fs.existsSync(tokenPath), remaining_credential_count: fs.existsSync(registryPath) ? Object.keys(JSON.parse(fs.readFileSync(registryPath, 'utf8')).credentials || {}).length : 0 };
    if (daemonCleanupError) throw daemonCleanupError;
    if (chromeCleanupError) throw chromeCleanupError;
    if (hostCleanupError) throw hostCleanupError;
    if (modelerCleanupError) throw modelerCleanupError;
    if (cosmoCleanupError) throw cosmoCleanupError;
    if (!args.keep && (!runtime.fixtureAuthCleanup.registry_removed || !runtime.fixtureAuthCleanup.token_removed)) throw new Error('CLEANUP_FAIL: isolated credential artifacts remain');
  };

  // One shared teardown: the signal handler and the run's finally both go through it.
  let teardownPromise = null;
  const teardown = () => {
    if (!teardownPromise) {
      teardownPromise = (async () => {
        let error = null;
        try { await cleanup(); } catch (e) { error = e; }
        try { cleanupRuntime(); } catch (e) { error = error || e; }
        if (error) throw error;
      })();
    }
    return teardownPromise;
  };
  const finalizeVerdict = (cleanupError) => {
    const verdictPath = path.join(report.dir, 'verdict.json');
    if (!fs.existsSync(verdictPath)) return;
    const verdict = JSON.parse(fs.readFileSync(verdictPath, 'utf8'));
    verdict.fixture_auth_cleanup = runtime.fixtureAuthCleanup;
    verdict.daemon_cleanup = runtime.daemonCleanup;
    verdict.chrome_cleanup = runtime.chromeCleanup;
    verdict.debug_files_retained = args.keep;
    if (cleanupError) { verdict.status = 'FAIL'; verdict.cleanup_error = String(cleanupError && cleanupError.message ? cleanupError.message : cleanupError); }
    if (!args.keep && (!runtime.fixtureAuthCleanup?.registry_removed || !runtime.fixtureAuthCleanup?.token_removed)) { verdict.status = 'FAIL'; verdict.cleanup_error = 'CLEANUP_FAIL'; }
    fs.writeFileSync(verdictPath, JSON.stringify(verdict, null, 2));
  };
  // An interrupt tears down what this run started, records a FAIL verdict and exits
  // 128+signal even if teardown throws. The first signal wins; later ones are ignored.
  const onSignal = (signal) => {
    if (runtime.stopping) return;
    runtime.stopping = signal;
    const exitCode = 128 + os.constants.signals[signal];
    console.error(`\n◀ web_gate: interrupted by ${signal}; tearing down`);
    (async () => {
      let cleanupError = null;
      try { await teardown(); } catch (e) { cleanupError = e; }
      try {
        fs.writeFileSync(path.join(report.dir, 'chrome.log'), chromeLog.join(''));
        report.write({ interrupted: signal, error: `interrupted by ${signal}` });
        finalizeVerdict(cleanupError);
      } catch {}
      if (cleanupError) console.error(`CLEANUP_FAIL: ${cleanupError.message || cleanupError}`);
    })().finally(() => process.exit(exitCode));
  };
  const handlers = SIGNAL_NAMES.map((signal) => { const handler = () => onSignal(signal); process.on(signal, handler); return [signal, handler]; });
  const removeHandlers = () => { for (const [signal, handler] of handlers) process.removeListener(signal, handler); };

  try {
    let profile = args.profile;
    if (!profile && !args.servedUrl) {
      runtime.fakeCosmo = await startFakeCosmo();
      runtime.modelerFixture = await startHostedModelerFixture(scratch, () => hostPort);
      daemon = await startDaemon(args, scratch, runtime);
      if (!args.scenarios.length || args.scenarios.some(scenario => scenario.startsWith('next-design-'))) {
        fs.mkdirSync(path.join(scratch, 'design-library'), { recursive: true });
      }
      runtime.fixtureDaemonPort = daemon.port;
      profile = writeProfile(scratch, daemon.port, runtime.modelerFixture.url);
      report.note(`scratch daemon startup: listening ${daemon.listenMs}ms, ready ${daemon.readyMs}ms, bound ${daemon.startupBound}ms`);
      report.note(`seeded loopback daemon on 127.0.0.1:${daemon.port} (${daemon.seed})`);
    } else {
      report.note(args.servedUrl ? 'explicit served proof (no shared service is started or stopped)'
        : `external daemon via profile ${profile} (observational: sidebar/transcript non-fatal)`);
    }

    // Bind the initial host atomically; retain its assigned port for restart.
    if (!args.servedUrl) {
      host = await startHostKeepingSignals(['--profile', profile, '--port', '0']);
      hostPort = host.port;
    }
    const url = args.servedUrl || `http://127.0.0.1:${host.port}${installed ? '/' : '/fixture.html'}`;
    report.note(`web host ${url}`);

    // Simulate `pentacle-web-start stop && pentacle-web-start`: tear the host
    // down and bring a FRESH host PROCESS up on the SAME port. The browser keeps
    // running; only its websocket to /cc drops and reconnects to the new
    // process. It MUST be a real subprocess, not another in-process startHost():
    // main/chat_stream_client is a module singleton, so a second in-process host
    // reuses the daemon connection the first host's close() already destroyed
    // (never reconnecting), which is a test artifact, not the shipped runtime.
    // A subprocess gets its own singleton, exactly like the operator's restart.
    // The daemon is a separate process and stays up, so inventory is preserved.
    const startHostProcess = async (entry = hostEntry) => {
      let lastErr;
      for (let i = 0; i < 40; i++) {
        assertNotStopping(runtime);
        const hostLog = fs.openSync(path.join(scratch, 'host.log'), 'a');
        const proc = spawn(process.execPath, [entry, '--profile', profile, '--port', String(hostPort), ...hostAuthArgs],
          { cwd: ROOT, stdio: ['ignore', hostLog, hostLog], env: { ...process.env, PENTACLE_RUNTIME_DIR: runtimeDir,
            ...(installed && fixture && hostAuthArgs.length ? { PENTACLE_CONFIG: profile } : {}) } });
        runtime.hostProc = proc;
        let dead = false;
        proc.once('exit', () => { dead = true; });
        try { await waitForListen(hostPort, 8000, () => dead); return proc; }
        catch (e) { lastErr = e; try { proc.kill('SIGKILL'); } catch {} await onceExit(proc); runtime.hostProc = null; await cdp.sleep(150); }
      }
      throw lastErr || new Error(`host process did not listen on ${hostPort}`);
    };
    const stopHost = async () => {
      try { if (host) await host.close(); } catch {}
      host = null;
      await stopOwnedProcess(runtime.hostProc);
      runtime.hostProc = null;
    };
    const startHostSamePort = async () => { await startHostProcess(); return hostPort; };
    const restartHost = async (entry = hostEntry) => { await stopHost(); await startHostProcess(entry); return hostPort; };
    const startPublicHost = () => restartHost(path.join(CONSUMER_ROOT, 'server'));
    // Dashboard catalog hooks (hermetic runs only): a scratch catalog root
    // (or PENTACLE_TEST_CATALOG_ROOT), and assets seeded into the fixture
    // daemon's own asset DB through the production AssetStore.
    const catalogEnv = { python: args.python, assetsDb: path.join(scratch, 'assets.db'), scratch };
    const catalogFixture = fixture ? catalogFixtures.buildCatalogFixture(scratch, { hostedUrl: runtime.modelerFixture.url }) : null;
    const configureModeler = fixture ? async (configured, page = '/fixture.html') => {
      // Membership comes from the real seeded catalog; mode comes from the
      // real host's auth factory behind a scratch trusted identity proxy.
      if (configured !== null) {
        const modelerCatalog = { schema_version: 1, catalog_version: 'modeler-gate',
          package: { repo: 'example/dashboards', commit: 'a'.repeat(40) }, requires: { host_api: 2 },
          boards: [{ id: 'retired-board-a', name: 'Retired Board A', kind: 'built-in', visible: false },
            { id: 'retired-board-b', name: 'Retired Board B', kind: 'built-in', visible: false },
            { id: 'fixture-board', name: 'Fixture Board', kind: 'web-adapter', web: { script: 'web/fixture-board.js', sha256: FIXTURE_BOARD_SHA256 } },
            { id: 'modeler-3d', name: '3D Modeler', kind: 'hosted-view', hosted: { url: runtime.modelerFixture.url } }] };
        const dir = path.join(catalogFixture.root, modelerCatalog.catalog_version);
        fs.mkdirSync(path.join(dir, 'web'), { recursive: true });
        fs.writeFileSync(path.join(dir, 'web', 'fixture-board.js'), FIXTURE_BOARD);
        fs.writeFileSync(path.join(dir, 'catalog.json'), JSON.stringify(modelerCatalog));
        // The board's private server module, declared in the profile (operator identity only).
        const fixtureModule = path.join(scratch, 'fixture-board-module.cjs');
        fs.writeFileSync(fixtureModule, FIXTURE_BOARD_MODULE);
        catalogFixture.serverModules = [{ id: 'fixture-board', path: fixtureModule, options: { reply: 'pong' } }];
        catalogFixtures.publishBody(catalogFixture, catalogEnv, JSON.stringify(modelerCatalog));
      }
      writeProfile(scratch, daemon.port, runtime.modelerFixture.url, configured === null ? null : catalogFixture);
      hostAuthArgs = configured === true ? ['--auth', 'tailscale', '--allow-login', 'tester@example.test', '--operator-login', 'tester@example.test', '--origin', runtime.modelerFixture.origin] : [];
      await restartHost();
      await session.send('Page.navigate', { url: configured === true ? runtime.modelerFixture.origin + page : url });
    } : null;
    const catalog = catalogFixture ? {
      fixture: catalogFixture,
      configure: async (enabled) => {
        writeProfile(scratch, daemon.port, runtime.modelerFixture.url, enabled ? catalogFixture : null);
        await restartHost();
      },
      install: (index) => catalogFixtures.installVersion(catalogFixture, index),
      publish: (index) => catalogFixtures.publishCatalog(catalogFixture, catalogEnv, index),
      publishBody: (body) => catalogFixtures.publishBody(catalogFixture, catalogEnv, body),
      corrupt: (body) => catalogFixtures.corruptCatalog(catalogFixture, catalogEnv, body),
      seedReports: () => catalogFixtures.seedReports(catalogFixture, catalogEnv),
      remove: () => catalogFixtures.deleteCatalog(catalogFixture, catalogEnv),
    } : null;

    // Scenario-scoped mic profile (hermetic runs only); false restores the default.
    const configureMic = fixture ? async enabled => {
      const mic = enabled ? { micServerUrl: `http://127.0.0.1:${await freePort()}`, hostNames: { local: 'Gate Room' } } : null;
      writeProfile(scratch, daemon.port, runtime.modelerFixture.url, null, mic);
      await restartHost();
      await session.send('Page.navigate', { url });
      await session.waitFor("document.readyState === 'complete' && typeof window.focusStreamId === 'function'", { timeoutMs: args.timeoutMs });
    } : null;

    // Run the single-machine head control last on its own scratch profile.
    const configureSingleHost = fixture ? async () => {
      await stopHost();
      await killDaemon();
      // The synthetic remote host cannot self-close through a local-only daemon.
      // Retire only that scratch row while the fixture daemon is stopped.
      execFileSync(args.python, ['-c', "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute(\"UPDATE sessions SET status='closed' WHERE host='local2' AND session_name='web-gate-second-host'\"); c.commit()", path.join(scratch, 'sessions.db')]);
      await startDaemonSamePort();
      writeProfile(scratch, daemon.port, runtime.modelerFixture.url, null, null, true);
      await startHostSamePort();
      await session.send('Page.navigate', {url});
    } : null;

    // Daemon lifecycle primitives (hermetic runs only), so a scenario can model
    // a chat-stream daemon blip around a host restart — the real trigger for the
    // input-freeze bug: the browser latches connected:false at a high state
    // version, then a fresh host's connected:true (a reset, lower version) is
    // rejected as stale. The daemon rebuilds its inventory from the same on-disk
    // DB, so a same-port restart preserves the seeded session.
    const killDaemon = daemon ? async () => {
      const proc = runtime.daemonProc;
      try { if (proc) proc.kill('SIGKILL'); } catch {}
      await onceExit(proc);
      runtime.daemonProc = null;
    } : null;
    const startDaemonSamePort = daemon ? async () => {
      const db = path.join(scratch, 'sessions.db');
      let lastErr;
      for (let i = 0; i < 40; i++) {
        assertNotStopping(runtime);
        const dlog = fs.openSync(path.join(scratch, 'daemon.log'), 'a');
        const proc = spawn(args.python, [DAEMON, scratch,
          '--host', '127.0.0.1', '--port', String(daemon.port), '--local-host', 'local',
          '--db', db,
          '--notifications-db', path.join(scratch, 'notifications.db'),
          '--assets-db', path.join(scratch, 'assets.db'),
          '--blob-root', path.join(scratch, 'blobs'),
          '--disable-hosts', '--disable-mirror', '--disable-nudges',
          '--disable-outbound-notices', '--disable-remote-presence',
          // Fixture sessions have no pane; the 60 s reconciler would close them mid-gate.
          '--disable-reconciler',
        ], { cwd: ROOT, stdio: ['ignore', dlog, dlog],
          env: fixtureDaemonEnv({ ...runtime.modelerFixture?.policyEnv, PENTACLE_WEB_GATE_COSMO_URL: runtime.fakeCosmo?.url || '' },
            scratch) });
        runtime.daemonProc = proc;
        let dead = false;
        proc.once('exit', () => { dead = true; });
        try { await waitForListen(daemon.port, 8000, () => dead); return daemon.port; }
        catch (e) { lastErr = e; try { proc.kill('SIGKILL'); } catch {} await onceExit(proc); runtime.daemonProc = null; await cdp.sleep(150); }
      }
      throw lastErr || new Error(`daemon did not re-listen on ${daemon.port}`);
    } : null;

    const chromeBin = resolveChrome();
    const cdpMatch = args.servedUrl ? new RegExp(new URL(url).host.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"))
      : new RegExp(`127\\.0\\.0\\.1:${host.port}|Terminal Dashboard`);
    // Retry on a lost CDP port race (fresh port each attempt) unless a fixed
    // --cdp-port was requested.
    let cdpErr;
    let cdpPort = null;
    for (let attempt = 0; attempt < 3; attempt++) {
      assertNotStopping(runtime);
      cdpPort = args.cdpPort || await freePort();
      assertNotStopping(runtime);
      // local_chrome.cjs folds the fixture's resolver rules and the DNS-rebinding probe's mapping
      // (cross-origin-boundary) into its one flag; a served proof's own host stays reachable.
      chrome = spawn(chromeBin, [
        ...headlessChromeArgs([...(runtime.modelerFixture?.chromeArgs || []), `--host-resolver-rules=MAP ${REBIND_HOST} 127.0.0.1`],
          { servedHost: args.servedUrl ? new URL(url).hostname : undefined }),
        `--remote-debugging-port=${cdpPort}`, `--user-data-dir=${userDataDir}`,
        '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream',
        '--disable-gpu', '--window-size=1600,1000',
        // A HOME without a login keychain (isolated gate runs) otherwise leaves the page target at about:blank on macOS.
        url,
      ], { stdio: ['ignore', 'pipe', 'pipe'], detached: true, env: localChromeEnv(scratch) });
      chrome.stdout.on('data', (d) => chromeLog.push(String(d)));
      chrome.stderr.on('data', (d) => chromeLog.push(String(d)));
      try {
        session = await cdp.connect(cdpPort, { match: cdpMatch });
        cdpErr = null;
        break;
      } catch (e) {
        cdpErr = e;
        await stopOwnedGroup(chrome);
        chrome = null;
        if (args.cdpPort) break; // a fixed port was requested; don't rebind
      }
    }
    if (!session) throw cdpErr || new Error('could not attach Chrome over CDP');
    if (fixture) await session.send('Page.addScriptToEvaluateOnNewDocument', {
      source: '(' + installLinkedChatFixture.toString() + ')()',
    });

    // Test-only: web_gate_interrupt.test.js parks the gate here so it can signal a
    // fully started run. Inert unless the env var is set; the wait is bounded.
    if (process.env.PENTACLE_WEB_GATE_TEST_HOLD_AFTER_ATTACH === '1') {
      console.log(`WEB_GATE_TEST_HOLD ${JSON.stringify({
        chromePid: chrome.pid, daemonPid: runtime.daemonProc && runtime.daemonProc.pid,
        userDataDir, scratch, runtimeDir,
      })}`);
      await new Promise((resolve) => setTimeout(resolve, args.timeoutMs));
    }

    const ctx = { session, report, cdp, cdpPort, chromeBin: resolveChrome({ absolute: true }), url, python: args.python, wrapProof: args.wrapProof, timeoutMs: args.timeoutMs, tmux, fixture, runtime, startPublicHost, restartHost, stopHost, startHostSamePort, killDaemon, startDaemonSamePort,
      configureModeler, configureMic, configureSingleHost, modelerFixtureUrl: runtime.modelerFixture?.url, catalog };
    const failed = []; let passed = 0;
    for (const [name, fn] of scenarios.SCENARIOS.filter(([name]) => !args.scenarios?.length || args.scenarios.includes(name))) {
      if (runtime.stopping) break;
      console.log(`\n▸ ${name}`);
      if (await dispatchScenario(name, fn, ctx)) failed.push(name); else passed++;
    }

    assertNotStopping(runtime);
    fs.writeFileSync(path.join(report.dir, 'chrome.log'), chromeLog.join(''));
    await session.drainConsole();
    fs.writeFileSync(path.join(report.dir, 'console.log'), (session.consoleLines || []).map((entry) => JSON.stringify(entry)).join('\n'));
    const verdict = report.write({ url, fixture, daemonPort: daemon && daemon.port, failedScenarios: failed.length, scenarios_passed: passed, scenarios_failed: failed.length, failed_scenarios: failed });
    console.log(`\n◀ web_gate: ${verdict.status}\n  artifacts: ${report.dir}`);
    return verdict.status === 'PASS' && failed.length === 0 ? 0 : 1;
  } catch (e) {
    fs.writeFileSync(path.join(report.dir, 'chrome.log'), chromeLog.join(''));
    console.error(`\n◀ web_gate: FAIL — ${e && e.message}`);
    try { report.write({ error: String(e && e.stack ? e.stack : e), ...(e && e.daemonLogTail !== undefined ? { daemon_log_tail: e.daemonLogTail } : {}) }); } catch {}
    console.error(`  artifacts: ${report.dir}`);
    return 1;
  } finally {
    let cleanupError = null;
    try { await teardown(); } catch (e) { cleanupError = e; }
    // The signal handler owns the verdict and the exit code once an interrupt has begun.
    if (runtime.stopping) await new Promise(() => {});
    removeHandlers();
    finalizeVerdict(cleanupError);
    if (cleanupError) { console.error(`CLEANUP_FAIL: ${cleanupError.message || cleanupError}`); return 1; }
  }
}

function allocateReportDir(now = () => new Date(), root = process.env.PENTACLE_WEB_GATE_REPORT_ROOT || path.join(__dirname, 'runs')) {
  const stamp = now().toISOString().replace(/[:.]/g, '-');
  fs.mkdirSync(root, { recursive: true });
  return path.join(fs.mkdtempSync(path.join(root, `${stamp}-`)), 'web_gate');
}

if (require.main === module) {
  const args = parseArgs(process.argv.slice(2));
  run(args).then(async code => {
    if (code === 0 && !args.profile && !args.scenarios.length) {
      try {
        // The retention gate starts its own host: it runs in its own owned runtime directory.
        await execWithRuntimeDirectory(execFileSync, process.execPath, [path.join(__dirname, 'web_chat_history_retention_gate.cjs'),
          path.join(allocateReportDir(), 'history-retention')], {
          stdio: 'inherit', env: { ...process.env, PENTACLE_TEST_BROWSER: resolveChrome() },
        });
      } catch (error) { console.error('History retention gate failed:', error.message); code = 1; }
      try {
        await execWithRuntimeDirectory(execFileSync, process.execPath, [path.join(__dirname, 'web_chat_history_paging_gate.cjs'),
          path.join(allocateReportDir(), 'history-paging')], {
          stdio: 'inherit', env: { ...process.env, PENTACLE_TEST_BROWSER: resolveChrome() },
        });
      } catch (error) { console.error('History paging gate failed:', error.message); code = 1; }
      try {
        // First-visit workspace default with and without an assistant composite.
        await execWithRuntimeDirectory(execFileSync, process.execPath, [path.join(__dirname, 'web_default_pane_gate.cjs'),
          path.join(allocateReportDir(), 'default-pane')], {
          stdio: 'inherit', env: { ...process.env, PENTACLE_TEST_BROWSER: resolveChrome() },
        });
      } catch (error) { console.error('Default pane gate failed:', error.message); code = 1; }
    }
    process.exit(code);
  });
}

module.exports = { run, parseArgs, FIXTURE, startDaemon, writeProfile, freePort, waitForListen, daemonStartupTimeoutMs, onceExit, stopOwnedProcess, stopOwnedGroup, allocateReportDir, resolveChrome, fixtureDaemonEnv };
