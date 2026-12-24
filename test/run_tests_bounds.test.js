'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const net = require('node:net');
const os = require('node:os');
const path = require('node:path');
const { spawnSync, spawn } = require('node:child_process');
const { EventEmitter } = require('node:events');
const runner = require('../scripts/lib/test-runner');
const root = path.resolve(__dirname, '..');
const fixture = name => `test/fixtures/root_runner/${name}`;
const quiet = { write() {} };
const spawnClean = (command, args, config) => {
  const env = {...config.env};
  delete env.NODE_TEST_CONTEXT;
  return spawn(command, args, {...config, env});
};

test('native skips leave other tests in the same file blocking', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-native-skip-'));
  try {
    const file = 'case.test.js';
    const subject = path.join(dir, file);
    const skipped = "require('node:test')('omitted', {skip: 'reviewed source skip'}, () => { throw Error('SKIPPED BODY RAN'); });\n";
    const options = runner.parseArgs(['--summary-path', path.join(dir, 'summary.json'), file, file]);
    let output = '';
    const run = () => runner.run(dir, options, {stdout: {write(chunk) { output += chunk; }}, stderr: quiet});
    fs.writeFileSync(subject, skipped + "require('node:test')('sibling', () => { throw Error('blocking sentinel'); });\n");
    let result = await run();
    assert.equal(result.exit_code, 1);
    assert.deepEqual(result.files.map(row => row.execution.exitCode), [1, 1]);
    assert.match(output, /SKIP reviewed source skip/);
    assert.doesNotMatch(output, /SKIPPED BODY RAN/);
    for (const row of result.files) {
      assert.match(fs.readFileSync(row.junit, 'utf8'), /blocking sentinel/);
    }
    assert.notEqual(result.files[0].junit, result.files[1].junit);
    fs.writeFileSync(subject, skipped + "require('node:test')('sibling', () => {});\n");
    result = await run();
    assert.equal(result.exit_code, 0);
    assert.deepEqual(result.files.map(row => row.status), ['pass', 'pass']);
    for (const row of result.files) {
      const junit = fs.readFileSync(row.junit, 'utf8');
      assert.match(junit, /name="sibling"/);
      assert.match(junit, /<skipped /);
    }
    for (const code of [0, 1, 23]) {
      output = '';
      fs.writeFileSync(subject, skipped +
        `require('node:test')('worker exits', () => process.exit(${code}));\n` +
        "require('node:test')('sibling', () => { throw Error('lost failing sibling'); });\n");
      result = await run();
      assert.equal(result.exit_code, 1);
      for (const row of result.files) {
        assert.equal(row.execution.exitCode, code === 0 ? 0 : 1);
        assert.equal(row.cleanup.status, 'clean');
        assert.equal(row.status, 'fail');
        assert.equal(row.reason, 'node_completion_incomplete');
        const junit = fs.readFileSync(row.junit, 'utf8');
        assert.match(junit, /<\/testsuites>/);
        assert.doesNotMatch(junit, /name="sibling"/);
      }
      assert.doesNotMatch(output, /lost failing sibling/);
    }
    fs.writeFileSync(subject,
      "const test = require('node:test');\n" +
      "test('early assertion', () => { throw Error('assertion before exit'); });\n" +
      "test('worker exits', () => new Promise(() => setTimeout(() => process.exit(23), 50)));\n");
    result = await run();
    for (const row of result.files) {
      assert.equal(row.status, 'fail');
      assert.equal(row.reason, 'node_completion_incomplete');
      assert.deepEqual(row.failures.map(f => f.test), [file + '::early assertion']);
    }
    const names = ['split\nline', 'splitline', ' padded '];
    fs.writeFileSync(subject, names.map(name =>
      `require('node:test')(${JSON.stringify(name)}, () => { throw Error('sentinel'); });`
    ).join('\n'));
    result = await run();
    const ids = [file + '::["split\\nline"]', file + '::splitline', file + '::[" padded "]'];
    for (const row of result.files) {
      assert.deepEqual(row.failures.map(f => f.test), ids);
      assert.ok(row.failures.every(f => /^[a-f0-9]{64}$/.test(f.assertion_digest)));
    }
  } finally { fs.rmSync(dir, {recursive: true, force: true}); }
});

test('native coverage keeps structured names, skips and multiplicity and rejects worker death', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-node-collection-'));
  const file = 'cases.test.js';
  const git = (...args) => require('node:child_process').execFileSync('git', ['-C', dir, ...args], {stdio: 'ignore'});
  const pin = source => {
    fs.writeFileSync(path.join(dir, file), source);
    git('add', file);
    git('-c', 'user.name=fixture', '-c', 'user.email=fixture@example.test', 'commit', '-qm', 'collection fixture');
  };
  try {
    git('init', '-q');
    fs.writeFileSync(path.join(dir, '.gitignore'), 'node_modules/\n');
    git('add', '.gitignore');
    pin(`
      const test = require('node:test');
      test('a b', async t => {
        await t.test('c', () => {});
        await t.test('c', () => {});
        await t.test('c', {skip: 'not blocking'}, () => { throw Error('skipped body'); });
      });
      test('a', async t => { await t.test('b c', () => {}); });
      test('[ambiguous]', () => {});
      test('split\\nline', () => {});
      test('completed failure', () => { throw Error('blocking assertion'); });
    `);
    const rows = await runner.collectNodeTests(dir, [file, file]);
    assert.deepEqual(rows[0], rows[1]);
    assert.deepEqual(rows.map(row => row.file), [file, file]);
    assert.deepEqual(rows[0].cases.map(row => [row.id, row.skipped]), [
      [file + '::["a b","c"]', false],
      [file + '::["a b","c"]', false],
      [file + '::["a b","c"]', true],
      [file + '::a b', false],
      [file + '::["a","b c"]', false],
      [file + '::a', false],
      [file + '::["[ambiguous]"]', false],
      [file + '::["split\\nline"]', false],
      [file + '::completed failure', false],
    ]);
    for (const code of [0, 23]) {
      pin(`require('node:test')('worker exit', () => process.exit(${code}));`);
      await assert.rejects(runner.collectNodeTests(dir, [file]), /incomplete Node collection/);
    }
  } finally { fs.rmSync(dir, {recursive: true, force: true}); }
});

for (const live of [false, true]) test(`private tmux cleanup ${live ? 'preserves a live socket on failure' : 'removes a proved dead socket'}`, {
  skip: typeof process.getuid !== 'function' && 'requires Unix sockets',
}, async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-tmux-cleanup-'));
  const home = fs.mkdtempSync('/tmp/pentacle-tmux-cleanup-home-');
  const originalPath = process.env.PATH;
  const file = 'test/probe.js';
  let listener;
  try {
    const socketDir = path.join(home, `tmux-${process.getuid()}`);
    const socket = path.join(socketDir, 'default');
    fs.mkdirSync(socketDir);
    fs.mkdirSync(path.join(dir, 'test'));
    fs.mkdirSync(path.join(dir, 'bin'));
    fs.writeFileSync(path.join(dir, file), "require('node:test')('blocking', () => {});\n");
    fs.writeFileSync(path.join(dir, 'bin/tmux'), '#!/bin/sh\nexit 1\n', {mode: 0o755});
    if (live) {
      listener = net.createServer(connection => connection.destroy());
      await new Promise((resolve, reject) => {
        listener.once('error', reject);
        listener.listen(socket, resolve);
      });
    } else {
      const python = process.env.PENTACLE_PYTHON || 'python3';
      const bind = spawnSync(python, ['-c',
        'import socket,sys; s=socket.socket(socket.AF_UNIX); s.bind(sys.argv[1]); s.close()', socket]);
      assert.equal(bind.status, 0, String(bind.stderr));
    }
    process.env.PATH = path.join(dir, 'bin') + path.delimiter + originalPath;
    const result = await runner.run(dir, runner.parseArgs([file]), {
      spawn: spawnClean, stdout: quiet, stderr: quiet,
      makeTemporaryDirectory(prefix) {
        return prefix.startsWith('/tmp/pentacle-test-home-') ? home : fs.mkdtempSync(prefix);
      },
    });
    assert.equal(result.files[0].status, 'pass');
    assert.equal(result.exit_code, Number(live));
    assert.equal(fs.existsSync(home), live);
  } finally {
    process.env.PATH = originalPath;
    if (listener?.listening) await new Promise(resolve => listener.close(resolve));
    fs.rmSync(home, {recursive: true, force: true});
    fs.rmSync(dir, {recursive: true, force: true});
  }
});

test('Darwin group inspector rejects an incomplete row before claiming an empty group', () => {
  const vm = require('node:vm');
  const source = fs.readFileSync(path.join(root, 'scripts/lib/test-runner.js'), 'utf8');
  for (const output of ['', '1 1 Ss\ninvalid row\n', '1 not-a-pgid Ss\n', '1 1\n', '1 1 unknown\n', '9007199254740992 1 S\n']) {
    const loaded = { exports: {} };
    vm.runInNewContext(source, { module: loaded, process: { platform: 'darwin' },
      require: name => name === 'node:child_process' ? { execFileSync: () => output } : require(name) });
    assert.throws(() => loaded.exports.groupMembers(424242), /malformed|incomplete/);
  }
  const loaded = { exports: {} };
  vm.runInNewContext(source, { module: loaded, process: { platform: 'darwin' },
    require: name => name === 'node:child_process' ? { execFileSync: () => '1 1 Ss\n22 99 Z\n23 99 ?\n24 99 ?E\n' } : require(name) });
  assert.equal(loaded.exports.groupMembers(424242).length, 0, 'a foreign group is observation only');
  assert.equal(loaded.exports.groupMembers(99)[0].state, 'Z', 'zombies remain visible to the caller');
  assert.deepEqual(Array.from(loaded.exports.groupMembers(99), row => row.pid), [22, 23, 24], 'transitional states remain group members');
  const unavailable = { exports: {} };
  vm.runInNewContext(source, { module: unavailable, process: { platform: 'darwin' },
    require: name => name === 'node:child_process' ? { execFileSync: () => { throw Object.assign(new Error('scan timeout'), { code: 'ETIMEDOUT' }); } } : require(name) });
  assert.throws(() => unavailable.exports.groupMembers(424242), /inspection unavailable.*ETIMEDOUT/);
});

// Pass-expected fixtures get a generous per-file budget so a loaded host cannot turn them into false
// timeouts; cases that must time out pass a short budget explicitly (later flags win).
const SHORT = ['--file-timeout-ms', '1500'];
function invoke(files, flags = [], extraEnv = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-runner-proof-'));
  const summaryPath = path.join(dir, 'summary.json');
  const env = { ...process.env, ...extraEnv }; delete env.NODE_TEST_CONTEXT;
  try {
    const result = spawnSync(process.execPath, [path.join(root, 'scripts/run-tests.js'), '--file-timeout-ms', '5000', '--run-timeout-ms', '20000', '--summary-path', summaryPath, ...flags, ...files], { cwd: root, env, encoding: 'utf8', timeout: 30000, maxBuffer: 4 * 1024 * 1024 });
    return { ...result, summary: fs.existsSync(summaryPath) ? JSON.parse(fs.readFileSync(summaryPath, 'utf8')) : null, output: (result.stdout || '') + (result.stderr || '') };
  } finally { fs.rmSync(dir, { recursive: true, force: true }); }
}

test('pinned141-file discovery and the legacy algorithm remain equivalent', () => {
  const expected = JSON.parse(fs.readFileSync(path.join(root, fixture('base-discovered.json')), 'utf8'));
  const patterns = ['test/*.test.js', 'test/*.test.ts'];
  const synthetic = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-discovery-proof-'));
  try {
    for (const name of expected) { const target = path.join(synthetic, name); fs.mkdirSync(path.dirname(target), { recursive: true }); fs.writeFileSync(target, '// synthetic discovery entry'); }
    fs.mkdirSync(path.join(synthetic, 'test/directory.test.js'));
    assert.equal(expected.length, 141);
    assert.deepEqual(runner.discover(synthetic, patterns), expected);
  } finally { fs.rmSync(synthetic, { recursive: true, force: true }); }
  // Compare on today's tree too, without freezing future additions out of it.
  const legacy = patterns.flatMap(pattern => {
    const directory = path.dirname(pattern), [prefix, suffix] = path.basename(pattern).split('*');
    return fs.readdirSync(path.join(root, directory), { withFileTypes: true })
      .filter(entry => entry.isFile() && entry.name.startsWith(prefix) && entry.name.endsWith(suffix))
      .map(entry => path.join(directory, entry.name));
  }).sort();
  assert.deepEqual(runner.discover(root, patterns), legacy);
  assert.deepEqual(runner.discover(root, [fixture('pass.js'), fixture('pass.js')]), [fixture('pass.js'), fixture('pass.js')]);
});

test('hang is named, bounded, retains tail and does not block a subsequent pass', () => {
  const result = invoke([fixture('hang.js'), fixture('pass.js')], ['--file-timeout-ms', '3000']);
  assert.equal(result.status, 1, result.output);
  assert.deepEqual(result.summary.files.map(row => row.status), ['timeout', 'pass']);
  assert.equal(result.summary.files[0].file, fixture('hang.js'));
  assert.match(result.summary.files[0].execution.tail, /SYNTHETIC_HANG_STARTED/);
  assert.match(result.stderr, /TIMEOUT test\/fixtures\/root_runner\/hang.js/);
});

test('ordinary pass and assertion failure retain exit-code semantics', () => {
  const healthy = invoke([fixture('pass.js')]);
  assert.equal(healthy.status, 0, JSON.stringify(healthy.summary));
  const result = invoke([fixture('fail.js'), fixture('pass.js')]);
  assert.equal(result.status, 1);
  assert.deepEqual(result.summary.files.map(row => row.status), ['fail', 'pass'], JSON.stringify(result.summary));
});

test('TypeScript syntax failure remains build_failed, never skipped or hidden', () => {
  const result = invoke([fixture('build_failed.ts'), fixture('pass.js')]);
  assert.equal(result.status, 1);
  assert.deepEqual(result.summary.files.map(row => row.status), ['build_failed', 'pass']);
  assert.equal(result.summary.files[0].reason, 'typescript_build');
});

test('absolute ceiling lists every remaining source as not_run and fails', () => {
  const result = invoke([fixture('hang.js'), fixture('pass.js'), fixture('term_zero.js')], ['--run-timeout-ms', '250', '--file-timeout-ms', '5000']);
  assert.equal(result.status, 1);
  assert.deepEqual(result.summary.files.map(row => row.status), ['timeout', 'not_run', 'not_run']);
  assert.equal(result.summary.files[1].reason, 'whole_run_ceiling');
});

test('a timeout cannot turn green when its child handles TERM with exit zero', () => {
  const result = invoke([fixture('term_zero.js')], SHORT);
  assert.equal(result.status, 1);
  assert.equal(result.summary.files[0].status, 'timeout');
});

test('owned descendant cleanup never kills an unrelated sibling', async t => {
  const sibling = spawn(process.execPath, ['-e', 'setInterval(()=>{},1000)'], { stdio: 'ignore' });
  t.after(() => sibling.kill('SIGTERM'));
  const result = invoke([fixture('child_left.js')], SHORT);
  assert.equal(result.status, 1, result.output);
  assert.equal(result.summary.files[0].status, 'timeout');
  const child = Number(result.output.match(/SYNTHETIC_CHILD_PID=(\d+)/)?.[1]);
  assert.ok(child > 1);
  assert.doesNotThrow(() => process.kill(sibling.pid, 0));
  const cleanup = result.summary.files[0].cleanup;
  assert.ok(!cleanup.survivor_pids.includes(sibling.pid));
  const remaining = runner.groupMembers(cleanup.pgid).filter(row => row.state !== 'Z');
  const evidence = JSON.stringify({ cleanup, remaining });
  if (remaining.length) {
    assert.equal(cleanup.status, 'incomplete', evidence);
    assert.deepEqual(cleanup.survivor_pids, remaining.map(row => row.pid), evidence);
  } else assert.equal(cleanup.status, 'clean', evidence);
});

test('a cleanup phase boundary still requires a timely final group inspection', async t => {
  const phaseDeadline = 'owned process inspection exceeded its deadline';
  const scanTimeout = 'owned process inspection unavailable (ETIMEDOUT)';
  const denied = 'owned process inspection unavailable (EACCES)';
  const deadline = 200;
  const cases = [
    { name: 'valid phase scan arrives late', delay: budget => budget + 1, phaseError: phaseDeadline, errors: [] },
    { name: 'ps times out at its rounded phase budget', delay: Math.floor, code: 'ETIMEDOUT', phaseError: scanTimeout, errors: [] },
    { name: 'ps times out before its phase budget', delay: () => 1, code: 'ETIMEDOUT', phaseError: scanTimeout, errors: [scanTimeout] },
    { name: 'inspection denied at the phase boundary', delay: budget => budget + 1, code: 'EACCES', phaseError: denied, errors: [denied] },
    { name: 'final scan arrives late', delay: budget => budget + 1, phaseError: phaseDeadline, finalLate: true, errors: [phaseDeadline] },
  ];
  for (const scenario of cases) {
    await t.test(scenario.name, async () => {
      const signals = [];
      const live = [{ pid: 90002, state: 'S' }];
      let now = 0, scansAfterKill = 0;
      const result = await runner.cleanupGroup(90001, {
        now: () => now,
        sleep: async ms => { now += ms; },
        signalGroup: (pgid, signal) => signals.push([pgid, signal]),
        groupMembers(_pgid, budget) {
          if (!signals.length) return live;
          if (signals.at(-1)[1] === 'SIGTERM') {
            now += scenario.delay(budget);
            if (scenario.code) {
              throw new Error(scenario.phaseError, { cause: { code: scenario.code } });
            }
            return live;
          }
          scansAfterKill++;
          if (scansAfterKill === 2 && scenario.finalLate) now += budget + 1;
          return [];
        },
      }, { termGraceMs: 30.75, killGraceMs: 30 }, deadline);
      assert.deepEqual(signals, [[90001, 'SIGTERM'], [90001, 'SIGKILL']]);
      assert.equal(scansAfterKill, 2);
      assert.equal(result.scans[1].error, scenario.phaseError);
      const final = result.scans.at(-1);
      assert.equal(final.members, scenario.finalLate ? null : 0);
      assert.equal(final.error, scenario.finalLate ? phaseDeadline : null);
      assert.deepEqual(result.survivor_pids, []);
      assert.deepEqual(result.errors, scenario.errors.map(error => `inspection: ${error}`));
      assert.equal(result.status, scenario.errors.length ? 'incomplete' : 'clean');
    });
  }
});

test('incomplete cleanup reports real member PIDs and only targets its owned group', async () => {
  let now = 0; const signals = [];
  const result = await runner.cleanupGroup(90001, { now: () => now, sleep: async ms => { now += ms; }, groupMembers: () => [{ pid: 90002, state: 'S' }], signalGroup: (pgid, signal) => signals.push([pgid, signal]) }, { termGraceMs: 10, killGraceMs: 10 });
  assert.equal(result.status, 'incomplete');
  assert.deepEqual(result.survivor_pids, [90002]);
  assert.deepEqual(signals, [[90001, 'SIGTERM'], [90001, 'SIGKILL']]);
});

test('denied inspection is an incomplete result, not clean success', async () => {
  let now = 0;
  const result = await runner.cleanupGroup(90001, { now: () => now, sleep: async ms => { now += ms; }, groupMembers: () => { throw Object.assign(new Error('denied'), { code: 'EACCES' }); }, signalGroup() {} }, { termGraceMs: 10, killGraceMs: 10 });
  assert.equal(result.status, 'incomplete');
  assert.ok(result.errors.some(error => error.includes('EACCES')));
});

test('a timed-out scan leaves its elapsed time and error in the cleanup receipt and stays incomplete', async () => {
  let now = 0, calls = 0;
  const groupMembers = () => {
    calls += 1;
    if (calls === 1) { now += 300; throw new Error('owned process inspection unavailable (ETIMEDOUT)'); }
    now += 10; return [];
  };
  const result = await runner.cleanupGroup(90001, { now: () => now, sleep: async ms => { now += ms; }, groupMembers, signalGroup() {} }, { termGraceMs: 10, killGraceMs: 10 });
  assert.equal(result.status, 'incomplete');
  assert.deepEqual(result.scans[0], { elapsed_ms: 300, members: null, error: 'owned process inspection unavailable (ETIMEDOUT)' });
  assert.deepEqual(result.scans.at(-1), { elapsed_ms: 10, members: 0, error: null });
  assert.equal(result.scans_dropped, 0);
});

test('scan receipts are bounded and keep the first and latest scans', async () => {
  let now = 0, calls = 0;
  const groupMembers = () => { calls += 1; now += calls; return [{ pid: 90002, state: 'S' }]; };
  const stderr = { text: '', write(chunk) { this.text += chunk; } };
  const result = await runner.cleanupGroup(90001, { now: () => now, sleep: async ms => { now += ms; }, groupMembers, signalGroup() {} }, { termGraceMs: 500, killGraceMs: 500 });
  assert.equal(result.status, 'incomplete');
  assert.equal(result.scans.length, 16);
  assert.equal(result.scans_dropped, calls - 16);
  assert.equal(result.scans[0].elapsed_ms, 1);
  assert.equal(result.scans.at(-1).elapsed_ms, calls);
  const fakeSpawn = () => {
    const child = new EventEmitter(); child.pid = 90001;
    child.stdout = new EventEmitter(); child.stderr = new EventEmitter();
    child.stdout.destroy = child.stderr.destroy = child.unref = () => {};
    process.nextTick(() => child.emit('exit', 0, null));
    return child;
  };
  await runner.run(root, { patterns: [fixture('pass.js')], fileTimeoutMs: 5000, runTimeoutMs: 10000, termGraceMs: 10, killGraceMs: 10 }, {
    spawn: fakeSpawn, groupMembers: () => { throw new Error('owned process inspection unavailable (ETIMEDOUT)'); }, signalGroup() {},
    now: () => now, sleep: async ms => { now += ms; }, stdout: quiet, stderr,
  });
  assert.match(stderr.text, /CLEANUP INCOMPLETE .* scans=\[\{"elapsed_ms":0,"members":null,"error":"owned process inspection unavailable \(ETIMEDOUT\)"\}/);
});

test('whole-run deadline also bounds bundling and preserves later not_run files', async () => {
  const child = new EventEmitter(); child.pid = 90001; child.stdout = new EventEmitter(); child.stderr = new EventEmitter(); child.stdout.destroy = child.stderr.destroy = child.unref = () => {};
  const result = await runner.run(root, { patterns: [fixture('build_failed.ts'), fixture('pass.js')], fileTimeoutMs: 5000, runTimeoutMs: 40 }, { spawn: () => child, groupMembers: () => [], sourceIdentity: () => null, signalGroup() {}, stdout: quiet, stderr: quiet });
  assert.equal(result.exit_code, 1);
  assert.deepEqual(result.files.map(row => row.status), ['timeout', 'not_run']);
  assert.equal(result.files[0].reason, 'typescript_build');
});

test('CLI flags override environment; invalid bounds never disable a gate', () => {
  assert.equal(runner.parseArgs(['--file-timeout-ms', '75'], { PENTACLE_TEST_FILE_TIMEOUT_MS: '50' }).fileTimeoutMs, 75);
  for (const value of ['0', '-1', 'NaN', 'Infinity', '1.5', '2147483648']) assert.throws(() => runner.parseArgs(['--run-timeout-ms', value]), /positive integer/);
  assert.throws(() => runner.parseArgs(['--summary-path']), /requires a value/);
});

test('summary-write failure is nonzero despite a passing test', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-missing-parent-'));
  try {
    const result = invoke([fixture('pass.js')], ['--summary-path', path.join(dir, 'absent', 'summary.json')]);
    assert.equal(result.status, 1);
    assert.match(result.output, /summary write failed/);
  } finally { fs.rmSync(dir, {recursive: true, force: true}); }
});

test('microphone fixture owns its WebSocket implementation even without a global', () => {
  const preload = path.join(root, fixture('remove_global_websocket.cjs'));
  const result = invoke(['test/web_mic_adapter.test.js'], ['--file-timeout-ms', '5000'], { NODE_OPTIONS: `--require=${JSON.stringify(preload)}` });
  assert.equal(result.status, 0, result.output);
  assert.equal(result.summary.files[0].status, 'pass');
});

test('a reported cleanup survivor makes the whole run fail despite exit zero', async () => {
  let now = 0;
  const fakeSpawn = () => {
    const child = new EventEmitter(); child.pid = 90001;
    child.stdout = new EventEmitter(); child.stderr = new EventEmitter();
    child.stdout.destroy = child.stderr.destroy = child.unref = () => {};
    process.nextTick(() => child.emit('exit', 0, null));
    return child;
  };
  const result = await runner.run(root, { patterns: [fixture('pass.js')], fileTimeoutMs: 5000, runTimeoutMs: 10000, termGraceMs: 10, killGraceMs: 10 }, {
    spawn: fakeSpawn, groupMembers: () => [{ pid: 90002, state: 'S' }], signalGroup() {},
    now: () => now, sleep: async ms => { now += ms; }, stdout: quiet, stderr: quiet,
  });
  assert.equal(result.exit_code, 1);
  assert.equal(result.files[0].status, 'fail');
  assert.deepEqual(result.files[0].cleanup.survivor_pids, [90002]);
});

test('interruption stops scheduling and cleans the active owned group', async () => {
  const controller = new AbortController();
  const fakeSpawn = () => {
    const child = new EventEmitter(); child.pid = 90001;
    child.stdout = new EventEmitter(); child.stderr = new EventEmitter();
    child.stdout.destroy = child.stderr.destroy = child.unref = () => {};
    process.nextTick(() => controller.abort());
    return child;
  };
  const result = await runner.run(root, { patterns: [fixture('hang.js'), fixture('pass.js')], fileTimeoutMs: 5000, runTimeoutMs: 10000 }, {
    spawn: fakeSpawn, groupMembers: () => [], signalGroup() {}, abortSignal: controller.signal, stdout: quiet, stderr: quiet,
  });
  assert.equal(result.exit_code, 1);
  assert.deepEqual(result.files.map(row => row.status), ['fail', 'not_run']);
  assert.equal(result.files[1].reason, 'runner_interrupted');
});

test('late exit delivered before the timer callback still counts as timeout', async () => {
  let now = 0;
  const spawnLate = () => {
    const child = new EventEmitter(); child.pid = 90001; child.stdout = new EventEmitter(); child.stderr = new EventEmitter();
    child.stdout.destroy = child.stderr.destroy = child.unref = () => {};
    process.nextTick(() => { now = 20; child.emit('exit', 0, null); });
    return child;
  };
  const result = await runner.operation('synthetic', [], { repoRoot: root, env: {}, deadline: 10, fileDeadline: 10, label: 'late.js' }, {
    spawn: spawnLate, now: () => now, groupMembers: () => [], signalGroup() {}, sleep: async () => {}, stdout: quiet, stderr: quiet,
  }, runner.DEFAULTS);
  assert.equal(result.timedOut, true);
  assert.equal(result.exitCode, 0);
});

test('abort during bundle cleanup prevents the execution spawn', async () => {
  const controller = new AbortController(); let spawns = 0;
  const fakeSpawn = () => {
    spawns++;
    const child = new EventEmitter(); child.pid = 90001; child.stdout = new EventEmitter(); child.stderr = new EventEmitter();
    child.stdout.destroy = child.stderr.destroy = child.unref = () => {};
    process.nextTick(() => child.emit('exit', 0, null)); return child;
  };
  const result = await runner.run(root, { patterns: [fixture('build_failed.ts'), fixture('pass.js')], fileTimeoutMs: 5000, runTimeoutMs: 10000 }, {
    spawn: fakeSpawn, groupMembers: () => { controller.abort(); return []; }, signalGroup() {}, abortSignal: controller.signal, stdout: quiet, stderr: quiet,
  });
  assert.equal(spawns, 1);
  assert.equal(result.exit_code, 1);
  assert.equal(result.files[1].status, 'not_run');
});

test('owned-directory cleanup failure preserves JSON attribution and fails', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-cleanup-proof-'));
  const summaryPath = path.join(dir, 'summary.json');
  try {
    const result = await runner.run(root, { patterns: [fixture('pass.js')], fileTimeoutMs: 5000, runTimeoutMs: 10000, summaryPath }, {
      stdout: quiet, stderr: quiet,
      removeOwnedDirectory(directory) { fs.rmSync(directory, { recursive: true, force: true }); throw Object.assign(new Error('synthetic cleanup failure'), { code: 'EACCES' }); },
    });
    assert.equal(result.exit_code, 1);
    const recorded = JSON.parse(fs.readFileSync(summaryPath, 'utf8'));
    assert.equal(recorded.files[0].status, 'pass');
    assert.equal(recorded.directory_cleanup_errors.length, 2);
  } finally { fs.rmSync(dir, { recursive: true, force: true }); }
});

test('partial temporary-directory setup is cleaned and every file is attributed', async () => {
  let first, calls = 0;
  const result = await runner.run(root, { patterns: [fixture('pass.js')], fileTimeoutMs: 5000, runTimeoutMs: 10000 }, {
    stdout: quiet, stderr: quiet,
    makeTemporaryDirectory(prefix) { if (++calls === 2) throw Object.assign(new Error('synthetic setup failure'), { code: 'EACCES' }); first = fs.mkdtempSync(prefix); return first; },
  });
  assert.equal(result.exit_code, 1);
  assert.equal(result.files[0].status, 'not_run');
  assert.equal(fs.existsSync(first), false);
  assert.deepEqual(result.runner_errors, ['EACCES']);
});

test('large output keeps a bounded final tail and bounded forwarded bytes', () => {
  const result = invoke([fixture('large_output.js')], SHORT);
  assert.equal(result.status, 1);
  const execution = result.summary.files[0].execution;
  assert.equal(execution.output_truncated, true);
  assert.ok(Buffer.byteLength(execution.tail) <= 65536);
  assert.match(execution.tail, /SYNTHETIC_FINAL_TAIL_MARKER/);
  assert.ok(Buffer.byteLength(result.stdout) <= 1048576);
});

test('runner fixture manifest pins every synthetic fixture byte', () => {
  const crypto = require('node:crypto');
  const folder = path.join(root, 'test/fixtures/root_runner');
  const manifest = JSON.parse(fs.readFileSync(path.join(folder, 'MANIFEST.json'), 'utf8'));
  assert.deepEqual(manifest.files.map(row => path.basename(row.path)).sort(), fs.readdirSync(folder).filter(name => name !== 'MANIFEST.json').sort());
  for (const row of manifest.files) {
    const bytes = fs.readFileSync(path.join(root, row.path));
    assert.equal(row.synthetic, true);
    assert.equal(row.contains_real_traffic, false);
    assert.equal(bytes.length, row.bytes);
    assert.equal(crypto.createHash('sha256').update(bytes).digest('hex'), row.sha256);
  }
});
