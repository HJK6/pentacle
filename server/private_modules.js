'use strict';

// Profile-declared private server modules (docs/dashboards_view.md § Packaging
// and access). The profile's `dashboards.serverModules` lists host-local modules;
// public code names none of them. Each answers under
// `/dashboards/private-api/<id>/` for the operator viewer only.
//
// A module exports `create({ options, log })`, which returns
// `handle(req, res, subpath)` (sync or async). `subpath` is the raw, undecoded
// path below the module root without the query string; the module decodes it
// once and keeps file access inside its own root by realpath.

const fs = require('node:fs');
const path = require('node:path');

const ROUTE_PREFIX = '/dashboards/private-api/';
const ID = /^[a-z0-9][a-z0-9-]{0,40}$/;
const METHOD = /^[A-Z]+$/;
const DEFAULT_METHODS = ['GET', 'HEAD'];
const IDLE_MS = 30_000;
const CACHE_POLICY = 'private, no-store';
const PINNED = Symbol('pentacle.privateApiCachePinned');
// Encoded dot, slash, backslash or NUL at any encoding depth (`%2e`, `%252e`, …).
const ENCODED_TRAVERSAL = /%(?:25)*(?:2e|2f|5c|00)/i;

function unsafeSubpath(subpath) {
  return ENCODED_TRAVERSAL.test(subpath) || subpath.includes('..') || subpath.includes('\\')
    || subpath.includes('\0') || ('/' + subpath).includes('//');
}

function validEntries(entries, log) {
  const seen = new Map(), duplicates = new Set();
  for (const entry of Array.isArray(entries) ? entries : []) {
    const id = entry?.id;
    if (typeof id !== 'string' || !ID.test(id)) { log('[private-api] ignored a server module with an invalid id'); continue; }
    if (seen.has(id)) { duplicates.add(id); continue; }
    const methods = entry.methods ?? DEFAULT_METHODS;
    const options = entry.options ?? {};
    if (typeof entry.path !== 'string' || !path.isAbsolute(entry.path)
        || !Array.isArray(methods) || !methods.length || !methods.every(method => typeof method === 'string' && METHOD.test(method))
        || !options || typeof options !== 'object' || Array.isArray(options)) {
      log(`[private-api] disabled ${id}: invalid entry`);
      seen.set(id, null);
      continue;
    }
    seen.set(id, { id, path: entry.path, options, methods: new Set(methods) });
  }
  for (const id of duplicates) {
    log(`[private-api] disabled ${id}: duplicate id`);
    seen.delete(id);
  }
  return [...seen.values()].filter(Boolean);
}

function load(entry, log) {
  const real = fs.realpathSync(entry.path);
  const stat = fs.statSync(real);
  if (!stat.isFile()) throw new Error('not a regular file');
  if (stat.mode & 0o022) throw new Error('group- or world-writable');
  const created = require(real).create({ options: entry.options, log: line => log(`[private-api] ${entry.id}: ${line}`) });
  if (typeof created !== 'function' && typeof created?.handle !== 'function') throw new Error('create() returned no handler');
  return typeof created === 'function' ? created : created.handle.bind(created);
}

// `enabled` is true only on an identity-auth host with an operator login; when
// false no module loads and every private-api path answers 404.
function createPrivateModules({ entries = [], enabled = false, isOperator, originAllowed, log = () => {}, idleMs = IDLE_MS }) {
  const modules = new Map();
  if (enabled) {
    for (const entry of validEntries(entries, log)) {
      let handle = null;
      try { handle = load(entry, log); } catch (error) { log(`[private-api] ${entry.id} failed to load: ${error.code || error.message}`); }
      modules.set(entry.id, { ...entry, handle });
    }
  }

  const reply = (res, status, text, headers = {}) => {
    res.writeHead(status, { 'content-type': 'text/plain; charset=utf-8', ...headers }).end(text);
  };

  // A module cannot loosen the cache policy. Every response, implicit headers
  // included, passes through writeHead, so the policy is applied there after any
  // setHeader, removeHeader or header argument the module used.
  function pinCachePolicy(res) {
    if (res[PINNED]) return;
    res[PINNED] = true;
    const isCache = name => String(name).toLowerCase() === 'cache-control';
    const { setHeader, writeHead } = res;
    res.writeHead = function (status, ...rest) {
      const at = rest.findIndex(item => item && typeof item === 'object');
      if (at >= 0) {
        const headers = rest[at];
        rest[at] = Array.isArray(headers)
          ? headers.reduce((out, value, index) => (index % 2 || isCache(value) ? out : out.concat([value, headers[index + 1]])), [])
          : Object.fromEntries(Object.entries(headers).filter(([name]) => !isCache(name)));
      }
      if (!this.headersSent) setHeader.call(this, 'cache-control', CACHE_POLICY);
      return writeHead.call(this, status, ...rest);
    };
  }

  // Bounds a module's response: destroyed after `idleMs` with no body bytes
  // written. Headers, empty chunks and writes to a bodyless response (HEAD,
  // 204, 304), which Node discards, do not count as progress.
  function watchIdle(req, res) {
    let timer = null;
    const arm = () => {
      clearTimeout(timer);
      timer = setTimeout(() => res.destroy(), idleMs);
      timer.unref?.();
    };
    const bodyless = () => req.method === 'HEAD' || res.statusCode === 204 || res.statusCode === 304;
    const bytes = chunk => chunk != null && typeof chunk !== 'function' && (typeof chunk === 'string' ? chunk.length : chunk.byteLength) > 0;
    for (const name of ['write', 'end']) {
      const original = res[name];
      if (typeof original === 'function') res[name] = function (chunk, ...args) { if (bytes(chunk) && !bodyless()) arm(); return original.call(this, chunk, ...args); };
    }
    const stop = () => clearTimeout(timer);
    res.on?.('finish', stop);
    res.on?.('close', stop);
    arm();
    return () => { if (res.writableEnded || res.finished || res.destroyed) stop(); };
  }

  async function handle(req, res, rawPath, viewer) {
    pinCachePolicy(res);
    const rest = rawPath.slice(ROUTE_PREFIX.length);
    const slash = rest.indexOf('/');
    const module = slash > 0 ? modules.get(rest.slice(0, slash)) : null;
    const subpath = slash > 0 ? rest.slice(slash + 1) : '';
    if (!module || unsafeSubpath(subpath)) return reply(res, 404, 'not found');
    if (!isOperator(viewer)) return reply(res, 403, 'forbidden');
    if (!module.methods.has(req.method)) return reply(res, 405, 'method not allowed', { allow: [...module.methods].join(', ') });
    if (req.method !== 'GET' && req.method !== 'HEAD' && !originAllowed(req)) return reply(res, 403, 'origin_refused');
    if (!module.handle) return reply(res, 503, 'unavailable');
    const settle = watchIdle(req, res);
    try {
      await module.handle(req, res, subpath);
    } catch (error) {
      log(`[private-api] ${module.id} failed: ${error?.code || error?.message || 'error'}`);
      if (!res.headersSent) reply(res, 503, 'unavailable');
      else res.destroy();
    } finally {
      settle();
    }
  }

  // `pin` applies the namespace cache policy before the identity gate answers.
  return { matches: rawPath => rawPath.startsWith(ROUTE_PREFIX), pin: pinCachePolicy, handle };
}

module.exports = { createPrivateModules, ROUTE_PREFIX };
