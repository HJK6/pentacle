'use strict';
const fs = require('node:fs');
const path = require('node:path');
const { ID, HASH, designLinkPreview, resolveDesigns } = require('../lib/design_library.cjs');
const { createLiveLibrary, compressAs, publicItem, publicManifest, MEDIA_TYPES } = require('../lib/design_live_library.cjs');

// Bytes at a revision or hash address never change; server-built JSON can.
const IMMUTABLE = 'private, max-age=31536000, immutable';

function encoding(header = '') {
  const accepted = new Map(String(header).split(',').map(part => {
    const [name, ...params] = part.trim().toLowerCase().split(';');
    const q = params.map(p => /^\s*q=([\d.]+)\s*$/.exec(p)).find(Boolean);
    return [name, q ? Number(q[1]) : 1];
  }));
  // The most preferred of brotli and gzip, brotli on a tie; `*` stands for either.
  const weight = name => accepted.get(name) ?? accepted.get('*') ?? 0;
  const best = ['br', 'gzip'].filter(name => weight(name) > 0).sort((a, b) => weight(b) - weight(a))[0];
  return best || null;
}

function createDesignRoutes({ libraryRoot, pollMs, sweepMs, watchFiles, workerFile } = {}) {
  const live = createLiveLibrary(libraryRoot, { pollMs, sweepMs, watchFiles, workerFile });
  // Compressed documents by hash, least recently used first, at most 32 MB in all.
  const packed = new Map();
  let packedBytes = 0;

  async function documentBody(digest, text, coding) {
    const key = digest + ':' + coding;
    if (packed.has(key)) { const body = packed.get(key); packed.delete(key); packed.set(key, body); return body; }
    const body = await compressAs(coding, Buffer.from(JSON.stringify({ document: text })));
    if (!packed.has(key)) { packed.set(key, body); packedBytes += body.length; }
    for (const [old, value] of packed) {
      if (packedBytes <= 32 * 1024 * 1024 || old === key) break;
      packed.delete(old); packedBytes -= value.length;
    }
    return body;
  }

  function handle(req, res, urlPath) {
    if (urlPath !== '/api/designs' && !urlPath.startsWith('/api/designs/') && !urlPath.startsWith('/design-media/')) return false;
    const started = process.hrtime.bigint(), head = req.method === 'HEAD';
    const send = (status, headers, body, file) => {
      if (res.headersSent) { file?.destroy(); res.destroy(); return; }
      headers['server-timing'] = 'designs;dur=' + (Number(process.hrtime.bigint() - started) / 1e6).toFixed(2);
      res.writeHead(status, headers);
      if (!file) { res.end(head ? undefined : body); return; }
      file.on('error', () => res.destroy()); res.on('close', () => file.destroy()); file.pipe(res);
    };
    const json = (status, value) => {
      const body = Buffer.from(JSON.stringify(value));
      send(status, { 'content-type': 'application/json; charset=utf-8', 'content-length': body.length, 'cache-control': 'no-store', 'x-content-type-options': 'nosniff' }, body);
    };
    const notFound = () => json(404, { error: 'design unavailable or still syncing' });
    if (!['GET', 'HEAD'].includes(req.method)) { json(405, { error: 'method not allowed' }); return true; }
    serve(req, urlPath, { send, json, head }).catch(() => notFound());
    return true;
  }

  function stream(req, record, rel, type, { send, head }) {
    const fd = live.open(record, rel), size = fs.fstatSync(fd).size;
    const headers = { 'content-type': type, 'cache-control': IMMUTABLE, 'x-content-type-options': 'nosniff', 'accept-ranges': 'bytes' };
    const range = req.headers.range;
    let start = 0, end = size - 1;
    if (range) {
      const match = /^bytes=(\d*)-(\d*)$/.exec(range);
      const refuse = () => { fs.closeSync(fd); send(416, { ...headers, 'content-range': `bytes */${size}` }); };
      if (!match || (!match[1] && !match[2])) { refuse(); return; }
      if (match[1]) { start = Number(match[1]); end = match[2] ? Math.min(Number(match[2]), end) : end; }
      else start = Math.max(0, size - Number(match[2]));
      if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start > end || start >= size || Number(match[2]) === 0 && !match[1]) { refuse(); return; }
      headers['content-range'] = `bytes ${start}-${end}/${size}`;
    }
    headers['content-length'] = end - start + 1;
    if (head || size === 0) { fs.closeSync(fd); send(range ? 206 : 200, headers); return; }
    send(range ? 206 : 200, headers, undefined, fs.createReadStream(null, { fd, autoClose: true, start, end, highWaterMark: 64 * 1024 }));
  }

  async function serve(req, urlPath, reply) {
    const { send, json } = reply;
    const coding = encoding(req.headers['accept-encoding']);
    if (urlPath === '/api/designs') {
      const listing = await live.listing(), tag = req.headers['if-none-match'];
      const headers = { etag: listing.etag, 'cache-control': 'private, no-store', vary: 'accept-encoding' };
      if (tag !== undefined && tag.split(',').some(value => ['*', listing.etag, 'W/' + listing.etag].includes(value.trim()))) { send(304, headers); return; }
      const body = coding ? listing[coding] : listing.body;
      send(200, { ...headers, 'content-type': 'application/json; charset=utf-8', 'content-length': body.length, 'x-content-type-options': 'nosniff', ...(coding ? { 'content-encoding': coding } : {}) }, body);
      return;
    }
    const isMedia = urlPath.startsWith('/design-media/');
    const [project, revision, ...parts] = urlPath.slice(isMedia ? '/design-media/'.length : '/api/designs/'.length).split('/');
    if (!ID.test(project)) throw new Error('invalid route');
    if (revision === 'sha256') {
      if (parts.length !== 1) throw new Error('invalid hash address');
      if (isMedia) {
        const match = /^([a-f0-9]{64})\.(png|webp|jpe?g)$/.exec(parts[0]);
        if (!match) throw new Error('invalid hash address');
        for (const found of live.media(project, match[1]).filter(found => found.ext === '.' + match[2])) {
          try { stream(req, found.record, found.path, found.type, reply); return; } catch { /* another revision may still hold intact bytes */ }
        }
        throw new Error('unknown media');
      }
      if (!HASH.test(parts[0])) throw new Error('invalid hash address');
      for (const found of live.documents(project, parts[0])) {
        let text;
        try { text = readChecked(found.record, found.path); } catch { continue; }
        const body = coding ? await documentBody(parts[0], text, coding) : Buffer.from(JSON.stringify({ document: text }));
        send(200, { 'content-type': 'application/json; charset=utf-8', 'content-length': body.length, 'cache-control': IMMUTABLE, 'x-content-type-options': 'nosniff', vary: 'accept-encoding', ...(coding ? { 'content-encoding': coding } : {}) }, body);
        return;
      }
      throw new Error('unknown document');
    }
    if (!HASH.test(revision)) throw new Error('invalid route');
    const loaded = live.record(project, revision);
    if (!loaded) throw new Error('revision not verified');
    const manifest = loaded.manifest;
    if (!isMedia) {
      if (!parts.length) {
        const designs = resolveDesigns({ ...manifest, designs: manifest.provenance.designs }).map(({ id, title, nodes }) => ({
          id, title, nodes: nodes.filter(node => node.type === 'screen').map(({ type, view }) => ({ type, view })),
        }));
        json(200, { ...publicManifest(manifest), designs }); return;
      }
      const id = parts[0]; if (parts.length !== 1 || !ID.test(id)) throw new Error('invalid item');
      const item = [...manifest.views, ...manifest.flows].find(v => v.id === id);
      if (!item) throw new Error('unknown item');
      const digests = new Map(manifest.files.map(f => [f.path, f.sha256]));
      const value = { item: publicItem(item, manifest.views.includes(item) ? 'view' : 'flow', digests) };
      const prepared = item.prepared || manifest.views.find(v => v.entry === item.entry)?.prepared;
      if (prepared) value.document = readChecked(loaded, prepared);
      json(200, value); return;
    }
    // URL strings are never filesystem parameters until the exact manifest
    // allowlist has admitted them. Percent encodings are deliberately refused.
    let asset = parts.join('/');
    if (parts[0] === 'design-preview') {
      const [, design, view] = parts;
      if (![2, 3].includes(parts.length) || !ID.test(design) || (view !== undefined && !ID.test(view))) {
        throw new Error('invalid design preview');
      }
      asset = designLinkPreview(loaded, design, view).file.path;
    }
    const allow = new Set([...manifest.views, ...manifest.flows].flatMap(i => [...(i.screenshots || []).map(s => s.path), ...(i.video ? [i.video] : [])]));
    if (!allow.has(asset)) throw new Error('unknown media');
    const type = { ...MEDIA_TYPES, '.mp4': 'video/mp4' }[path.extname(asset).toLowerCase()];
    if (!type) throw new Error('unsupported media');
    stream(req, loaded, asset, type, reply);
  }

  function readChecked(record, rel) {
    const fd = live.open(record, rel);
    try { return fs.readFileSync(fd, 'utf8'); } finally { fs.closeSync(fd); }
  }

  return { handle, live, close: () => live.close() };
}
module.exports = { createDesignRoutes, publicItem, publicManifest, encoding };
