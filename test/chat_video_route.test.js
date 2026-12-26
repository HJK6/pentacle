'use strict';
// Films of chat messages through the web host: the route, the shared daemon client and a daemon made up here.
const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const net = require('node:net');
const { once } = require('node:events');
const { setTimeout: pause } = require('node:timers/promises');
const chatStreamClient = require('../main/chat_stream_client');
const { byteRange } = require('../server/byte_range');
const { ROUTE, createChatVideoRoute } = require('../server/chat_videos');
const { operator, general, tailnetArgs, proxy, temp, writeProfile, request, withProfileHost } = require('./fixtures/identity_host.cjs');

const MiB = 1024 * 1024;
const PIECE = MiB / 2;
const FILM = 'vid-' + 'a'.repeat(32);
const url = (id = FILM) => `${ROUTE}/${id}`;
const video = { 'x-pentacle-upload': 'video' };
const refusal = (error_code, error, more = {}) => ({ error_code, error, ...more });
const GONE = refusal('chat_video_gone', 'No longer stored');
function content(offset, length) {
  const bytes = Buffer.allocUnsafe(length);
  for (let i = 0; i < length; i++) bytes[i] = (offset + i) * 31 % 251;
  return bytes;
}

/** Answers the verbs behind the real client. `replies[verb]` may answer first, with a value to refuse with or null. */
function madeUpDaemon({ size = 3 * PIECE + 7, replies = {}, delay = 0 } = {}) {
  const daemon = { calls: [], reads: 0, most: 0, under: 0 };
  const verbs = {
    limits: () => ({ upload: false, max_bytes: 200_000_000 }),
    read: ({ video_id, offset, length }) => {
      if (video_id !== FILM) throw refusal('chat_video_unknown', 'This video does not exist.');
      const film = { size_bytes: size, media_type: 'video/mp4', filename: 'Größe one.mp4', offset };
      if (!length) return film;
      daemon.reads++;
      return { ...film, data_b64: content(offset, Math.min(length, size - offset)).toString('base64') };
    },
  };
  const client = new chatStreamClient.constructor();
  client.connected = true;
  client._ws = { readyState: 1, send: async raw => {
    const { type, request_id, ...fields } = JSON.parse(raw);
    const verb = type.replace('chat_video.', '');
    daemon.calls.push({ verb, ...fields });
    const piece = verb === 'read' && fields.length ? 1 : 0;
    daemon.most = Math.max(daemon.most, daemon.under += piece);
    await pause(delay);
    daemon.under -= piece;
    let answer;
    try {
      const refused = replies[verb]?.(fields, daemon);
      if (refused) throw refused;
      answer = { type: type + '.ok', ...(verbs[verb]?.(fields) ?? {}) };
    } catch (error) {
      if (error instanceof Error) throw error;
      answer = { type: type + '.error', ...error };
    }
    client._handleCommandResponse({ ...answer, request_id });
  } };
  return Object.assign(daemon, { client });
}

async function host(t, daemon, options = {}) {
  const route = createChatVideoRoute({ client: daemon.client, authorize: () => true,
    originAllowed: req => req.headers.origin === 'https://app.example.test', ...options });
  const server = http.createServer((req, res) => {
    if (!route.handle(req, res, new URL(req.url, 'http://localhost').pathname)) res.writeHead(418).end();
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => new Promise(resolve => { server.closeAllConnections(); server.close(resolve); }));
  return server.address().port;
}

async function until(check, ms = 5000) {
  for (const end = Date.now() + ms; !check();) {
    if (Date.now() > end) throw new Error('condition not met within ' + ms + ' ms');
    await pause(5);
  }
}

const said = answer => JSON.parse(answer.body.toString());

test('a byte range is read in one place', () => {
  assert.deepEqual(byteRange(undefined, 10), { start: 0, end: 9 });
  assert.deepEqual(byteRange('bytes=2-4', 10), { start: 2, end: 4 });
  assert.deepEqual(byteRange('bytes=2-', 10), { start: 2, end: 9 });
  assert.deepEqual(byteRange('bytes=8-99', 10), { start: 8, end: 9 });
  assert.deepEqual(byteRange('bytes=-3', 10), { start: 7, end: 9 });
  assert.deepEqual(byteRange('bytes=-99', 10), { start: 0, end: 9 });
  for (const wrong of ['bytes=10-', 'bytes=4-2', 'bytes=-0', 'bytes=-', 'bytes=0-1,3-4', 'items=0-1', 'bytes=a-']) {
    assert.equal(byteRange(wrong, 10), null, wrong);
  }
});

test('a cross-site media request cannot read a range', async t => {
  const daemon = madeUpDaemon(), port = await host(t, daemon);
  const answer = await request(port, url(), { headers: { 'sec-fetch-site': 'cross-site', range: 'bytes=0-1' } });
  assert.equal(answer.status, 404);
  assert.deepEqual(daemon.calls, []);
});

test('a film plays whole, in ranges and as a download', async t => {
  const daemon = madeUpDaemon(), port = await host(t, daemon), size = 3 * PIECE + 7;
  const whole = await request(port, url());
  assert.equal(whole.status, 200);
  assert.ok(whole.body.equals(content(0, size)));
  assert.equal(whole.headers['content-type'], 'video/mp4');
  assert.equal(whole.headers['content-length'], String(size));
  assert.equal(whole.headers['accept-ranges'], 'bytes');
  assert.equal(whole.headers['cache-control'], 'private, no-store');
  assert.equal(whole.headers['x-content-type-options'], 'nosniff');
  assert.equal(whole.headers['cross-origin-resource-policy'], 'same-origin');
  assert.equal(whole.headers['content-disposition'], undefined);

  const probe = await request(port, url(), { headers: { range: 'bytes=0-1' } });
  assert.deepEqual([probe.status, probe.headers['content-range'], probe.body.length], [206, `bytes 0-1/${size}`, 2]);
  const across = await request(port, url(), { headers: { range: `bytes=${PIECE - 3}-${2 * PIECE + 2}` } });
  assert.equal(across.status, 206);
  assert.ok(across.body.equals(content(PIECE - 3, PIECE + 6)));
  const wrong = await request(port, url(), { headers: { range: `bytes=${size}-` } });
  assert.deepEqual([wrong.status, wrong.headers['content-range'], wrong.body.length], [416, `bytes */${size}`, 0]);

  const reads = daemon.reads;
  const head = await request(port, url(), { method: 'HEAD' });
  assert.deepEqual([head.status, head.headers['content-length'], head.body.length, daemon.reads], [200, String(size), 0, reads]);
  const saved = await request(port, url() + '?download=1');
  assert.match(saved.headers['content-disposition'], /^attachment; filename="Gr__e_one\.mp4"; filename\*=UTF-8''Gr%C3%B6%C3%9Fe%20one\.mp4$/);
});

test('someone who is not the operator gets the answer of a film that does not exist', async t => {
  const daemon = madeUpDaemon(), mine = await host(t, daemon), theirs = await host(t, daemon, { authorize: () => false });
  const unknown = await request(mine, url('vid-' + '0'.repeat(32)));
  assert.equal(unknown.status, 404);
  const calls = daemon.calls.length;
  for (const [path, options] of [[url()], [url('vid-short')], [ROUTE], [`${ROUTE}?name=a.mp4`, { method: 'POST', headers: video, body: 'x' }]]) {
    const denied = await request(theirs, path, options);
    assert.equal(denied.status, 404);
    assert.deepEqual(denied.body, unknown.body);
  }
  assert.equal(daemon.calls.length, calls, 'the daemon is not asked');
  assert.equal((await request(mine, url('../' + FILM))).status, 418);
  assert.equal((await request(mine, url('vid-short'))).status, 404);
});

test('what cannot play says so in the words of the service', async t => {
  const away = refusal('chat_video_away', 'Not available right now', { retryable: true });
  for (const [refused, status, sentence] of [[GONE, 410, 'No longer stored'], [away, 503, 'Not available right now'],
    [refusal('internal_error', 'a detail of the service'), 503, 'Not available right now']]) {
    const answer = await request(await host(t, madeUpDaemon({ replies: { read: () => refused } })), url());
    assert.equal(answer.status, status);
    assert.equal(said(answer).error, sentence);
  }
  const port = await host(t, madeUpDaemon());
  assert.deepEqual((({ status, headers }) => [status, headers.allow])(await request(port, url(), { method: 'POST' })), [405, 'GET, HEAD']);
  assert.deepEqual((({ status, headers }) => [status, headers.allow])(await request(port, ROUTE, { method: 'PUT' })), [405, 'GET']);
});

test('a film that goes away while it plays ends the answer short', async t => {
  const port = await host(t, madeUpDaemon({ replies: { read: ({ offset }) => offset ? GONE : null } }));
  await assert.rejects(request(port, url()), /aborted|hang up|ECONNRESET/);
});

test('at most two pieces are under way for all viewers', async t => {
  const daemon = madeUpDaemon({ delay: 5 }), port = await host(t, daemon);
  const answers = await Promise.all(Array.from({ length: 5 }, () => request(port, url())));
  for (const answer of answers) assert.ok(answer.body.equals(content(0, 3 * PIECE + 7)));
  assert.equal(daemon.most, 2);
});

test('a viewer that stopped reading holds neither the film nor the chat', async t => {
  const size = 64 * MiB, daemon = madeUpDaemon({ size }), port = await host(t, daemon);
  const stalled = net.connect(port, '127.0.0.1');
  await once(stalled, 'connect');
  stalled.pause();
  stalled.write(`GET ${url()} HTTP/1.1\r\nHost: localhost\r\n\r\n`);
  let before = -1;
  await until(() => daemon.reads > 0);
  while (before !== daemon.reads) { before = daemon.reads; await pause(200); }
  assert.ok(daemon.reads * PIECE < size / 2, `${daemon.reads} pieces were read for a viewer that takes none`);

  const message = await daemon.client.sendCommand({ type: 'send', text: 'Fixture' }, 'send', { rawResponse: true, timeoutMs: 1000 });
  assert.equal(message.type, 'send.ok');
  const probe = await request(port, url(), { headers: { range: `bytes=${size - PIECE}-` } });
  assert.ok(probe.body.equals(content(size - PIECE, PIECE)));

  const reads = daemon.reads;
  stalled.destroy();
  await pause(100);
  assert.ok(daemon.reads <= reads + 1, 'a viewer that left asks for nothing more');
});

test('playback does not accept operator uploads', async t => {
  const daemon = madeUpDaemon(), port = await host(t, daemon);
  const response = await request(port, ROUTE, { method: 'POST', headers: video, body: 'x' });
  assert.equal(response.status, 405);
  assert.deepEqual(daemon.calls, []);
});

test('a busy service retries the same range', async t => {
  let refused = 0;
  const busy = refusal('server_overloaded', 'busy', { retryable: true });
  const daemon = madeUpDaemon({ replies: { read: ({ length }) => length && refused++ < 1 ? busy : null } });
  const answer = await request(await host(t, daemon), url(), { headers: { range: 'bytes=1-2' } });
  assert.ok(answer.body.equals(content(1, 2)));
  const attempts = daemon.calls.filter(call => call.verb === 'read' && call.length);
  assert.deepEqual(attempts.map(({ offset, length }) => [offset, length]), [[1, 2], [1, 2]]);
  assert.equal(daemon.reads, 1, 'only the accepted attempt reads bytes');
});

test('the client learns the limit from the service', async t => {
  const answer = await request(await host(t, madeUpDaemon()), ROUTE);
  assert.deepEqual([answer.status, said(answer)], [200, { upload: false, max_bytes: 200_000_000 }]);
});

test('the host serves films to the operator alone', async t => {
  const profile = writeProfile(temp(t), {});
  await withProfileHost(profile, tailnetArgs(operator, true), async ({ port, server }) => {
    const away = await request(port, url(), { headers: proxy() });
    assert.deepEqual([away.status, said(away).error], [503, 'Not available right now']);
    assert.equal((await request(port, url())).status, 401);
    assert.equal((await request(port, url(), { headers: { ...proxy(), origin: 'https://elsewhere.example.test' } })).status, 404);
    assert.equal(server.headersTimeout, 60_000);
  });
  await withProfileHost(profile, tailnetArgs(general), async ({ port }) => {
    for (const [path, options] of [[url()], [ROUTE], [`${ROUTE}?name=a.mp4`, { method: 'POST', headers: video, body: 'x' }]]) {
      assert.equal((await request(port, path, { ...options, headers: { ...proxy(general), ...options?.headers } })).status, 404);
    }
  });
});
