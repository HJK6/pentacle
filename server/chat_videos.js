'use strict';
const { byteRange } = require('./byte_range');
const { fileNameHeader } = require('./local_file_routes');

// Films of chat messages, for the operator. The daemon keeps them and decides about them. Here they pass
// through in pieces over the shared daemon connection, so neither a film nor a slow viewer fills memory.
const ROUTE = '/api/chat/video';
const FILM = /^\/api\/chat\/video\/(vid-[0-9a-f]{32})$/;
const PIECE_BYTES = 512 * 1024;
const RPC_MS = 30_000;
// Refused requests get this long to finish sending, so that the browser reads the answer.
const LEAVE_MS = 5_000;
const HEADERS = { 'cache-control': 'private, no-store', 'x-content-type-options': 'nosniff',
  'cross-origin-resource-policy': 'same-origin' };
const STATUS = { chat_video_unknown: 404, chat_video_off: 404, chat_video_gone: 410, chat_video_range_invalid: 416 };
const AWAY = { error: 'Not available right now', code: 'chat_video_away' };
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));

/** At most `limit` tasks at a time, first come first served. */
function createTurns(limit) {
  const waiting = [];
  let free = limit;
  return async task => {
    if (free > 0) free--;
    else await new Promise(resolve => waiting.push(resolve));
    try { return await task(); } finally {
      const next = waiting.shift();
      if (next) next(); else free++;
    }
  };
}

function drained(res) {
  return new Promise(resolve => {
    const done = () => { res.off('drain', done); res.off('close', done); resolve(); };
    res.on('drain', done);
    res.on('close', done);
  });
}

function createChatVideoRoute({ client, authorize = () => false, originAllowed = () => false,
  readers = 2 }) {
  const turn = createTurns(readers);

  async function ask(verb, fields = {}) {
    const type = 'chat_video.' + verb;
    for (const until = Date.now() + RPC_MS; ;) {
      try { return await client.sendCommand({ type, ...fields }, type, { rawResponse: true, timeoutMs: RPC_MS }); } catch (error) {
        // Refused before the daemon took it, so the same piece can go again.
        if (error?.error_code !== 'server_overloaded' || Date.now() > until) throw error;
        await pause(250);
      }
    }
  }

  function json(req, res, status, value, headers = {}) {
    if (res.headersSent || res.destroyed) { res.destroy(); return; }
    const body = Buffer.from(JSON.stringify(value));
    res.writeHead(status, { ...HEADERS, ...headers, 'content-type': 'application/json; charset=utf-8', 'content-length': body.length });
    res.end(req.method === 'HEAD' ? undefined : body);
    if (req.complete) return;
    const { socket } = req;
    req.resume();
    setTimeout(() => { if (!req.complete) socket.destroy(); }, LEAVE_MS).unref();
  }

  const notFound = (req, res) => json(req, res, 404, { error: 'This video does not exist.', code: 'chat_video_unknown' });

  function refuse(req, res, error, otherwise) {
    const status = STATUS[error?.error_code];
    if (status === 404) { notFound(req, res); return; }
    const said = typeof error?.error_code === 'string' && error.error_code.startsWith('chat_video_');
    json(req, res, status || 503, said ? { error: error.error, code: error.error_code } : otherwise);
  }

  async function play(req, res, videoId, download) {
    let film;
    try { film = await ask('read', { video_id: videoId, length: 0 }); } catch (error) { refuse(req, res, error, AWAY); return; }
    const size = film.size_bytes, range = byteRange(req.headers.range, size);
    const headers = { ...HEADERS, 'content-type': film.media_type, 'accept-ranges': 'bytes' };
    if (download) headers['content-disposition'] = fileNameHeader(film.filename);
    if (!range) { res.writeHead(416, { ...headers, 'content-range': `bytes */${size}` }).end(); return; }
    if (req.headers.range) headers['content-range'] = `bytes ${range.start}-${range.end}/${size}`;
    headers['content-length'] = range.end - range.start + 1;
    const begin = () => { if (!res.headersSent) res.writeHead(req.headers.range ? 206 : 200, headers); };
    if (req.method === 'HEAD') { begin(); res.end(); return; }
    for (let offset = range.start; offset <= range.end && !res.destroyed;) {
      const length = Math.min(PIECE_BYTES, range.end - offset + 1);
      let piece;
      try {
        // A viewer that left while it waited asks for nothing.
        const answer = await turn(() => res.destroyed ? null : ask('read', { video_id: videoId, offset, length }));
        if (!answer) return;
        piece = Buffer.from(answer.data_b64, 'base64');
        if (piece.length !== length) throw new Error('short piece');
      } catch (error) { refuse(req, res, error, AWAY); return; }
      if (res.destroyed) return;
      begin();
      offset += length;
      if (!res.write(piece)) await drained(res);
    }
    if (!res.destroyed) res.end();
  }

  async function serve(req, res, urlPath) {
    const site = req.headers['sec-fetch-site'];
    if (!authorize(req) || (site && site !== 'same-origin' && site !== 'none')
        || (req.headers.origin && !originAllowed(req))) {
      notFound(req, res);
      return;
    }
    const film = FILM.exec(urlPath);
    if (!film && urlPath !== ROUTE) { notFound(req, res); return; }
    const methods = film ? ['GET', 'HEAD'] : ['GET'];
    if (!methods.includes(req.method)) {
      json(req, res, 405, { error: 'method not allowed' }, { allow: methods.join(', ') });
      return;
    }
    if (film) {
      const download = new URL(req.url, 'http://localhost').searchParams.get('download') === '1';
      await play(req, res, film[1], download);
      return;
    }
    try {
      const { max_bytes } = await ask('limits');
      json(req, res, 200, { upload: false, max_bytes });
    } catch (error) { refuse(req, res, error, AWAY); }
  }

  function handle(req, res, urlPath) {
    if (urlPath !== ROUTE && !urlPath.startsWith(ROUTE + '/')) return false;
    serve(req, res, urlPath).catch(() => res.destroy());
    return true;
  }
  return { handle };
}

module.exports = { ROUTE, createChatVideoRoute };
