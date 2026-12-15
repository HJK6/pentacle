'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const { Readable } = require('node:stream');
const { createLocalFileRoute, ROUTE, parseCsv, readDisplayedEvent, renderCsvPreview } = require('../server/local_file_routes');
const { FileReadError, openHostFileReader } = require('../server/local_file_reader');

const STREAM = 'fixture:v2-chat0001';
const GENERATION = 'fixture-generation-1';
const SEQUENCE = 45;

function historyReply(text, overrides = {}) {
  return {
    type: 'request_stream_events.ok', stream_id: STREAM, session_generation: GENERATION,
    events: [{ daemon_seq: SEQUENCE, kind: 'ASSIST_TEXT', text }], ...overrides,
  };
}

async function withRoute(t, { text, replies, authorize = () => true, openReader, onResponseClose } = {}, run) {
  const calls = [];
  const chatStreamClient = { requestStreamEventsRaw: async request => {
    calls.push(request);
    const next = replies?.[calls.length - 1];
    if (typeof next === 'function') return next();
    if (next instanceof Error) throw next;
    if (next) return next;
    return historyReply(text || 'Open [file](/missing.csv)');
  } };
  const route = createLocalFileRoute({ CONFIG: { chatStream: { localHost: 'fixture' } }, chatStreamClient, authorize, openReader });
  const server = http.createServer((req, res) => {
    if (onResponseClose) res.once('close', onResponseClose);
    const urlPath = new URL(req.url, 'http://localhost').pathname;
    if (!route.handle(req, res, urlPath)) res.writeHead(404).end();
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => {
    server.closeAllConnections();
    server.close(resolve);
  }));
  const base = `http://127.0.0.1:${server.address().port}`;
  await run({ base, calls, route });
}

function urlFor({ stream = STREAM, generation = GENERATION, seq = SEQUENCE, target = '/missing.csv', mode } = {}) {
  const query = new URLSearchParams({ stream_id: stream, generation, seq: String(seq), target });
  if (mode) query.set('mode', mode);
  return `${ROUTE}?${query}`;
}

test('route reads the exact displayed event and opens its matched anchor with no browser host', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-local-route-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const first = path.join(root, 'first.csv');
  const second = path.join(root, 'second.csv');
  fs.writeFileSync(first, 'wrong,value\nno,1\n');
  fs.writeFileSync(second, 'case,source_locator\n"A, 1",https://example.test/source\n');
  const text = `Open [first](${first}) and [second](<${second}>).`;

  await withRoute(t, { text }, async ({ base, calls }) => {
    const preview = await fetch(base + urlFor({ target: second }));
    assert.equal(preview.status, 200);
    const html = await preview.text();
    assert.match(html, /source_locator/);
    assert.match(html, /A, 1/);
    assert.match(html, /Download original/);
    assert.equal(calls.length, 1);
    assert.deepEqual(calls[0], { streamId: STREAM, generation: GENERATION, limit: 1,
      beforeDaemonSeq: SEQUENCE + 1, chunkLimit: 1 });

    const download = await fetch(base + urlFor({ target: second, mode: 'download' }));
    assert.equal(download.status, 200);
    assert.match(download.headers.get('content-disposition'), /attachment/);
    assert.match(download.headers.get('content-type'), /application\/octet-stream/);
    assert.deepEqual(Buffer.from(await download.arrayBuffer()), fs.readFileSync(second));
    assert.equal(calls.length, 2);
  });
});

test('unauthorized, arbitrary path and host parameters stop before history reads', async t => {
  await withRoute(t, { text: 'Open [file](/tmp/private.csv)', authorize: () => false }, async ({ base, calls }) => {
    const response = await fetch(base + urlFor());
    assert.equal(response.status, 401);
    assert.doesNotMatch(await response.text(), /href="\/api\/chat\/local-file\?/);
    assert.equal(calls.length, 0);
  });
  await withRoute(t, { text: 'Open [file](/tmp/private.csv)' }, async ({ base, calls }) => {
    const response = await fetch(base + urlFor() + '&path=%2Ftmp%2Fprivate.csv&host=fixture');
    assert.equal(response.status, 400);
    assert.equal(calls.length, 0);
  });
  await withRoute(t, { text: 'Open [file](/tmp/private.csv)' }, async ({ base, calls }) => {
    const response = await fetch(base + urlFor({ target: '/tmp/private.csv' }) + '&target=%2Ftmp%2Fsecond.csv');
    assert.equal(response.status, 400);
    assert.equal(calls.length, 0);
  });
});

test('stale sequence and generation mismatches never open a file', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-stale-route-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const filename = path.join(root, 'file.csv');
  fs.writeFileSync(filename, 'h\nv\n');
  let readerCalls = 0;
  const openReader = async () => { readerCalls++; throw new Error('identity mismatch must not reach the reader'); };
  await withRoute(t, { text: `Open [file](${filename})`, openReader }, async ({ base, calls }) => {
    const response = await fetch(base + urlFor({ seq: SEQUENCE + 1, target: filename }));
    assert.equal(response.status, 404);
    assert.equal(calls.length, 1);
  });
  await withRoute(t, { text: `Open [file](${filename})`, openReader,
    replies: [historyReply(`Open [file](${filename})`, { session_generation: 'different-generation' })] }, async ({ base, calls }) => {
    const response = await fetch(base + urlFor({ target: filename }));
    assert.equal(response.status, 404);
    assert.equal(calls.length, 1);
  });
  assert.equal(readerCalls, 0, 'matching target does not bypass stale sequence or generation identity checks');
});

test('existing history fallback is attempted only after an unknown generation and must return the displayed lifecycle', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-history-fallback-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const filename = path.join(root, 'file.csv');
  fs.writeFileSync(filename, 'header\nvalue\n');
  const unknown = Object.assign(new Error('Unknown transcript generation'), { error_code: 'unknown_session' });
  await withRoute(t, { text: `Open [file](${filename})`, replies: [unknown, historyReply(`Open [file](${filename})`)] }, async ({ base, calls }) => {
    const response = await fetch(base + urlFor({ target: filename }));
    assert.equal(response.status, 200);
    assert.equal(calls.length, 2);
    assert.equal(calls[0].generation, GENERATION);
    assert.equal(calls[1].generation, undefined);
  });
});

test('retry preserves the displayed event and exact target tuple', async t => {
  const target = '/tmp/retry.csv';
  const readerCalls = [];
  let attempt = 0;
  const openReader = async (_config, hostId, filePath) => {
    readerCalls.push({ hostId, filePath });
    attempt++;
    if (attempt === 1) throw new FileReadError('not_found');
    const bytes = Buffer.from('host,value\nfixture,retried\n');
    return { basename: 'retry.csv', size: bytes.length, stream: Readable.from([bytes]), close: async () => {} };
  };
  await withRoute(t, { text: `Open [file](${target})`, openReader }, async ({ base, calls }) => {
    const first = await fetch(base + urlFor({ target }));
    assert.equal(first.status, 404);
    const html = await first.text();
    const retryHref = /<a class="download" href="([^"]+)">Retry<\/a>/.exec(html)?.[1];
    assert.ok(retryHref, 'transient file failure offers Retry');
    const retryUrl = new URL(String(retryHref).replace(/&amp;/g, '&'), base);
    assert.equal(retryUrl.searchParams.get('stream_id'), STREAM);
    assert.equal(retryUrl.searchParams.get('generation'), GENERATION);
    assert.equal(retryUrl.searchParams.get('seq'), String(SEQUENCE));
    assert.equal(retryUrl.searchParams.get('target'), target);

    const retry = await fetch(base + retryUrl.pathname + retryUrl.search);
    assert.equal(retry.status, 200);
    assert.match(await retry.text(), /retried/);
    assert.equal(calls.length, 2, 'retry repeats the authoritative history read');
    assert.deepEqual(readerCalls, [
      { hostId: 'fixture', filePath: target },
      { hostId: 'fixture', filePath: target },
    ]);
  });
});

for (const pending of ['history', 'reader acquisition']) {
  test(`disconnect during ${pending} releases the slot and closes only an acquired reader`, { timeout: 5000 }, async t => {
    const entered = Promise.withResolvers();
    const resume = Promise.withResolvers();
    const closed = Promise.withResolvers();
    const text = 'Open [report](/fixture/report.csv)';
    let opened = 0, consumed = 0, released = 0;
    const history = async () => {
      if (pending !== 'history') return historyReply(text);
      entered.resolve();
      return resume.promise;
    };
    const openReader = async () => {
      opened++;
      if (pending === 'reader acquisition') {
        entered.resolve();
        await resume.promise;
      }
      const bytes = Buffer.from('a,b\n1,2');
      const stream = Readable.from((function* () { consumed++; yield bytes; })());
      return { size: bytes.length, basename: 'report.csv', stream, close: async () => { released++; stream.destroy(); } };
    };
    await withRoute(t, { replies: [history], openReader, onResponseClose: closed.resolve }, async ({ base, route }) => {
      const controller = new AbortController();
      const request = fetch(base + urlFor({ target: '/fixture/report.csv' }), { signal: controller.signal });
      try {
        await entered.promise;
        controller.abort();
        await assert.rejects(request, { name: 'AbortError' });
        await closed.promise;
        assert.equal(route.activeReaders, 1);
      } finally {
        controller.abort();
        resume.resolve(historyReply(text));
      }
      await new Promise(resolve => setImmediate(resolve));
      assert.deepEqual({ opened, consumed, released, slots: route.activeReaders }, pending === 'history'
        ? { opened: 0, consumed: 0, released: 0, slots: 0 }
        : { opened: 1, consumed: 0, released: 1, slots: 0 });
    });
  });
}

test('two large downloads stay independent and cancel closes only the canceled file reader', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-cancel-route-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const filename = path.join(root, 'large.bin');
  const size = 32 * 1024 * 1024;
  const fd = fs.openSync(filename, 'w');
  fs.ftruncateSync(fd, size);
  fs.closeSync(fd);
  let closeCount = 0;
  const openReader = async (...args) => {
    const reader = await openHostFileReader(...args);
    const close = reader.close;
    reader.close = async () => { closeCount++; await close(); };
    return reader;
  };
  await withRoute(t, { text: `[large](${filename})`, openReader }, async ({ base, route }) => {
    const url = base + urlFor({ target: filename, mode: 'download' });
    const [canceledResponse, completeResponse] = await Promise.all([fetch(url), fetch(url)]);
    assert.equal(canceledResponse.status, 200);
    assert.equal(completeResponse.status, 200);
    assert.equal(route.activeReaders, 2);

    const canceledReader = canceledResponse.body.getReader();
    const first = await canceledReader.read();
    assert.ok(first.value?.byteLength > 0);
    await canceledReader.cancel();

    const completeReader = completeResponse.body.getReader();
    let received = 0;
    while (true) {
      const item = await completeReader.read();
      if (item.done) break;
      received += item.value.byteLength;
    }
    assert.equal(received, size);
    const deadline = Date.now() + 2000;
    while (route.activeReaders > 0 && Date.now() < deadline) await new Promise(resolve => setTimeout(resolve, 10));
    assert.equal(route.activeReaders, 0);
    assert.equal(closeCount, 2);
  });
});

test('event read selects exact stream, sequence, author kind and matched local-file anchor', async () => {
  const calls = [];
  const chatStreamClient = { requestStreamEventsRaw: async request => {
    calls.push(request);
    return historyReply('Try [first](/tmp/a.csv) and [second](/tmp/b.csv).');
  } };
  const result = await readDisplayedEvent(chatStreamClient, {
    streamId: STREAM, generation: GENERATION, seq: SEQUENCE, target: '/tmp/b.csv',
  });
  assert.equal(result.filePath, '/tmp/b.csv');
  assert.equal(calls[0].beforeDaemonSeq, SEQUENCE + 1);
});

test('a heading link before a pipe row remains a matched anchor', async () => {
  const text = '# [heading](/tmp/a|b.csv) | text\n|---|---|---|\n[after](/tmp/after.csv)';
  const chatStreamClient = { requestStreamEventsRaw: async () => historyReply(text) };
  const base = { streamId: STREAM, generation: GENERATION, seq: SEQUENCE };
  const first = await readDisplayedEvent(chatStreamClient, { ...base, target: '/tmp/a|b.csv' });
  const second = await readDisplayedEvent(chatStreamClient, { ...base, target: '/tmp/after.csv' });
  assert.equal(first.filePath, '/tmp/a|b.csv');
  assert.equal(second.filePath, '/tmp/after.csv');
});

test('a list link before a pipe row remains a matched anchor', async () => {
  const text = '- [item](/tmp/a|b.csv) | text\n|---|---|---|\n[after](/tmp/after.csv)';
  const chatStreamClient = { requestStreamEventsRaw: async () => historyReply(text) };
  const base = { streamId: STREAM, generation: GENERATION, seq: SEQUENCE };
  const first = await readDisplayedEvent(chatStreamClient, { ...base, target: '/tmp/a|b.csv' });
  const second = await readDisplayedEvent(chatStreamClient, { ...base, target: '/tmp/after.csv' });
  assert.equal(first.filePath, '/tmp/a|b.csv');
  assert.equal(second.filePath, '/tmp/after.csv');
});

test('TELL peer links match heading, list, and table anchors', async () => {
  const peerBody = '# [heading](/tmp/a|b.csv) | text\n|---|---|---|\n- [item](/tmp/c|d.csv) | text\n|---|---|---|\n[after](/tmp/after.csv)';
  const chatStreamClient = { requestStreamEventsRaw: async () => ({
    type: 'request_stream_events.ok', stream_id: STREAM, session_generation: GENERATION,
    events: [{ daemon_seq: SEQUENCE, kind: 'TELL', text: 'not the visible peer payload', raw: {
      peer_payload: peerBody, sender: 'fixture:v2-peer0001', input_provenance: {
        kind: 'peer', verified: true, sender: 'fixture:v2-peer0001', generation: 'peer-generation-1',
      },
    } }],
  }) };
  const base = { streamId: STREAM, generation: GENERATION, seq: SEQUENCE };
  const first = await readDisplayedEvent(chatStreamClient, { ...base, target: '/tmp/a|b.csv' });
  const second = await readDisplayedEvent(chatStreamClient, { ...base, target: '/tmp/c|d.csv' });
  const third = await readDisplayedEvent(chatStreamClient, { ...base, target: '/tmp/after.csv' });
  assert.equal(first.filePath, '/tmp/a|b.csv');
  assert.equal(second.filePath, '/tmp/c|d.csv');
  assert.equal(third.filePath, '/tmp/after.csv');
});

test('TELL host comes from verified sender provenance and body uses the rendered peer payload', async () => {
  const chatStreamClient = { requestStreamEventsRaw: async () => ({
    type: 'request_stream_events.ok', stream_id: STREAM, session_generation: GENERATION,
    events: [{ daemon_seq: SEQUENCE, kind: 'TELL', text: 'Hidden [outer](/tmp/outer.csv)', raw: {
      sender: 'source-host:v2-peer0001', peer_payload: 'Visible [peer](/tmp/peer.csv)',
      input_provenance: { kind: 'peer', verified: true, sender: 'source-host:v2-peer0001', generation: 'peer-generation-1' },
    } }],
  }) };
  const result = await readDisplayedEvent(chatStreamClient, {
    streamId: STREAM, generation: GENERATION, seq: SEQUENCE, target: '/tmp/peer.csv',
  });
  assert.equal(result.filePath, '/tmp/peer.csv');
  assert.equal(result.hostId, 'source-host');
});

test('TELL rows without matching verified peer provenance cannot select a file host', async () => {
  const sender = 'source-host:v2-peer0001';
  const makeClient = raw => ({ requestStreamEventsRaw: async () => ({
    type: 'request_stream_events.ok', stream_id: STREAM, session_generation: GENERATION,
    events: [{ daemon_seq: SEQUENCE, kind: 'TELL', text: 'Visible [file](/tmp/peer.csv)', raw }],
  }) });
  const invalid = [
    { name: 'missing provenance', raw: { sender, peer_payload: 'Visible [file](/tmp/peer.csv)' } },
    { name: 'unverified provenance', raw: { sender, peer_payload: 'Visible [file](/tmp/peer.csv)',
      input_provenance: { kind: 'peer', verified: false, sender, generation: 'peer-generation-1' } } },
    { name: 'sender mismatch', raw: { sender, peer_payload: 'Visible [file](/tmp/peer.csv)',
      input_provenance: { kind: 'peer', verified: true, sender: 'other-host:v2-peer0001', generation: 'peer-generation-1' } } },
    { name: 'missing source generation', raw: { sender, peer_payload: 'Visible [file](/tmp/peer.csv)',
      input_provenance: { kind: 'peer', verified: true, sender, generation: '' } } },
  ];
  for (const item of invalid) {
    await assert.rejects(readDisplayedEvent(makeClient(item.raw), {
      streamId: STREAM, generation: GENERATION, seq: SEQUENCE, target: '/tmp/peer.csv',
    }), error => error.status === 404, item.name);
  }
});

test('a hidden assistant event with a matching raw link is not a displayed file action', async t => {
  const target = '/tmp/hidden.csv';
  const event = { stream_id: STREAM, daemon_seq: SEQUENCE, kind: 'ASSIST',
    text: `Working (2m) /ps to view /stop to close [file](${target})` };
  let readerCalls = 0;
  const reply = { type: 'request_stream_events.ok', stream_id: STREAM, session_generation: GENERATION, events: [event] };
  await withRoute(t, { text: event.text, replies: [reply], openReader: async () => {
    readerCalls++;
    throw new Error('hidden rows must not reach the reader');
  } }, async ({ base }) => {
    const response = await fetch(base + urlFor({ target }));
    assert.equal(response.status, 404);
    assert.equal(readerCalls, 0);
  });
});

test('a USER prose row cannot use the assistant Markdown link route', async t => {
  const target = '/tmp/user.csv';
  const event = { stream_id: STREAM, daemon_seq: SEQUENCE, kind: 'USER', text: `Open [file](${target})` };
  let readerCalls = 0;
  const reply = { type: 'request_stream_events.ok', stream_id: STREAM, session_generation: GENERATION, events: [event] };
  await withRoute(t, { text: event.text, replies: [reply], openReader: async () => {
    readerCalls++;
    throw new Error('USER prose must not reach the reader');
  } }, async ({ base }) => {
    const response = await fetch(base + urlFor({ target }));
    assert.equal(response.status, 404);
    assert.equal(readerCalls, 0);
  });
});

test('a path present only as non-link text invokes no reader', async t => {
  let readerCalls = 0;
  await withRoute(t, { text: 'Open /tmp/private.csv when ready.', openReader: async () => {
    readerCalls++;
    throw new Error('reader should not be called');
  } }, async ({ base }) => {
    const response = await fetch(base + urlFor({ target: '/tmp/private.csv' }));
    assert.equal(response.status, 404);
    assert.equal(readerCalls, 0);
  });
});

test('asterisk filenames match the visible parser anchor, not a prior parsed label', async () => {
  const text = '*[earlier](/tmp/a*b.csv)* [intended](/tmp/intended.csv)';
  const chatStreamClient = { requestStreamEventsRaw: async () => historyReply(text) };
  const result = await readDisplayedEvent(chatStreamClient, {
    streamId: STREAM, generation: GENERATION, seq: SEQUENCE, target: '/tmp/intended.csv',
  });
  assert.equal(result.filePath, '/tmp/intended.csv');
  await assert.rejects(readDisplayedEvent(chatStreamClient, {
    streamId: STREAM, generation: GENERATION, seq: SEQUENCE, target: '/tmp/a*b.csv',
  }), error => error.status === 404);
});

test('CSV parser preserves RFC quoting and rejects malformed quote placement', () => {
  const parsed = parseCsv(Buffer.from('name,note\r\n"A, 1","line one\nline two"\r\n'));
  assert.deepEqual(parsed, { ok: true, headers: ['name', 'note'], rows: [['A, 1', 'line one\nline two']], truncated: false });
  assert.deepEqual(parseCsv(Buffer.from('a"b,c\n')), { ok: false, reason: 'malformed' });
  assert.deepEqual(parseCsv(Buffer.from('"a"x,b\n')), { ok: false, reason: 'malformed' });
});

test('an identity host opens the file route to the operator viewer only', async t => {
  const { operator, general, tailnetArgs, proxy, temp, writeProfile, request, withProfileHost } = require('./fixtures/identity_host.cjs');
  const profile = writeProfile(temp(t), {});
  await withProfileHost(profile, tailnetArgs(general), async ({ port }) => {
    const refused = await request(port, ROUTE, { headers: proxy(general) });
    assert.equal(refused.status, 401, 'a verified non-operator viewer is refused');
  });
  await withProfileHost(profile, tailnetArgs(operator, true), async ({ port }) => {
    const admitted = await request(port, ROUTE, { headers: proxy(operator) });
    assert.equal(admitted.status, 400, 'the operator passes the gate and reaches link validation');
  });
});

test('a drive-letter link reaches the reader with its drive mount and a POSIX link without one', async t => {
  const seen = [];
  const openReader = async (_config, hostId, filePath, options) => {
    seen.push({ hostId, filePath, mount: options.mount });
    throw new FileReadError('drive_unavailable');
  };
  await withRoute(t, { text: 'Open [d](D:/reports/a.csv) or [m](/mnt/d/reports/a.csv)', openReader }, async ({ base }) => {
    const drive = await fetch(base + urlFor({ target: 'D:/reports/a.csv' }));
    assert.equal(drive.status, 503);
    assert.match(await drive.text(), /drive is not available/);
    await fetch(base + urlFor({ target: '/mnt/d/reports/a.csv' }));
  });
  assert.deepEqual(seen, [
    { hostId: 'fixture', filePath: '/mnt/d/reports/a.csv', mount: '/mnt/d' },
    { hostId: 'fixture', filePath: '/mnt/d/reports/a.csv', mount: undefined },
  ]);
});

test('CSV preview keeps comma-only records and cells beyond the header width', () => {
  const parsed = parseCsv(Buffer.from('a,b\n,\n1,2,3\n\n'));
  assert.deepEqual(parsed.rows, [['', ''], ['1', '2', '3']]);
  const { content } = renderCsvPreview(parsed);
  assert.equal((content.match(/<tr>/g) || []).length, 3);
  assert.match(content, /<td>3<\/td>/);
});
