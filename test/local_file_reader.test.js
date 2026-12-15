'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { EventEmitter } = require('node:events');
const { PassThrough, Writable } = require('node:stream');
const { execFileSync } = require('node:child_process');
const { FileReadError, openLocalReader, openRemoteReader } = require('../server/local_file_reader');

async function bytesOf(stream) {
  const chunks = [];
  for await (const chunk of stream) chunks.push(Buffer.from(chunk));
  return Buffer.concat(chunks);
}

function fakeChild(data, received) {
  const child = new EventEmitter();
  child.stdout = new PassThrough();
  child.stderr = new PassThrough();
  child.killedSignals = [];
  child.kill = signal => {
    child.killedSignals.push(signal);
    setImmediate(() => child.emit('close', null, signal));
    child.stdout.destroy();
    return true;
  };
  let input = '';
  child.stdin = new Writable({
    write(chunk, _encoding, callback) { input += chunk.toString('utf8'); callback(); },
    final(callback) {
      received.push(input);
      child.stdout.write(JSON.stringify({ ok: true, size: data.length }) + '\n');
      setImmediate(() => {
        child.stdout.end(data);
        child.emit('close', 0, null);
      });
      callback();
    },
  });
  return child;
}

test('local reader keeps binary bytes on one descriptor and follows readable symlinks', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-file-reader-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const target = path.join(root, 'report.bin');
  const payload = Buffer.from([0, 1, 13, 10, 255, 42]);
  fs.writeFileSync(target, payload);
  fs.symlinkSync(target, path.join(root, 'linked.bin'));

  const reader = await openLocalReader(path.join(root, 'linked.bin'));
  assert.equal(reader.size, payload.length);
  assert.equal(reader.basename, 'linked.bin');
  assert.deepEqual(await bytesOf(reader.stream), payload);
  await reader.close();
});

test('local reader prefers a literal colon suffix, then supports a missing literal line suffix', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-line-reader-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const base = path.join(root, 'review.csv');
  fs.writeFileSync(base, 'underlying');
  fs.writeFileSync(`${base}:3`, 'literal');
  let reader = await openLocalReader(`${base}:3`);
  assert.equal((await bytesOf(reader.stream)).toString(), 'literal');
  await reader.close();
  fs.unlinkSync(`${base}:3`);
  reader = await openLocalReader(`${base}:3`);
  assert.equal((await bytesOf(reader.stream)).toString(), 'underlying');
  await reader.close();
});

test('local reader rejects directories and nonblocking FIFOs as nonregular files', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-special-reader-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  await assert.rejects(openLocalReader(root), error => error instanceof FileReadError && error.code === 'not_regular');
  const fifo = path.join(root, 'pipe');
  execFileSync('mkfifo', [fifo]);
  await assert.rejects(openLocalReader(fifo), error => error instanceof FileReadError && error.code === 'not_regular');
});

test('local reader reports file permission denial', { skip: process.getuid?.() === 0 }, async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-denied-reader-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const filename = path.join(root, 'denied.txt');
  fs.writeFileSync(filename, 'denied');
  fs.chmodSync(filename, 0);
  await assert.rejects(openLocalReader(filename), error => error instanceof FileReadError && error.code === 'permission_denied');
});

test('remote reader keeps the path in its JSON data channel, streams bytes and closes on cancel', async () => {
  const payload = Buffer.from([0, 7, 8, 255, 10]);
  const received = [];
  const calls = [];
  let child;
  const spawnProcess = (file, args, options) => {
    calls.push({ file, args, options });
    child = fakeChild(payload, received);
    return child;
  };
  const remotePath = "/tmp/a ' b.bin";
  const reader = await openRemoteReader({ kind: 'ssh', remote: { host: 'fixture.invalid', user: 'reader', port: 22 } }, remotePath, spawnProcess);
  assert.equal(reader.size, payload.length);
  assert.equal(calls[0].file, 'ssh');
  assert.ok(calls[0].args.includes('-T'));
  assert.ok(!calls[0].args.includes(remotePath));
  assert.deepEqual(JSON.parse(received[0]), { path: remotePath });
  assert.deepEqual(await bytesOf(reader.stream), payload);
  await reader.close();

  const canceled = await openRemoteReader({ kind: 'ssh', remote: { host: 'fixture.invalid', user: 'reader' } }, remotePath,
    (file, args, options) => {
      calls.push({ file, args, options });
      child = fakeChild(payload, received);
      return child;
    });
  await canceled.close();
  assert.ok(child.killedSignals.includes('SIGTERM'));
});
