#!/usr/bin/env node
'use strict';

// Measures the Design load-time limits against a released web host with the
// real library (docs/design-library.md § HTTP and checks). It changes nothing.
//
//   node test/e2e/design_load_probe.cjs --url https://host --out DIR [--chrome PATH]
//     --screen /next/design/<project>/<board>/<screen> --board /next/design/<project>/<board>
//   node test/e2e/design_load_probe.cjs --url https://host --out DIR --watch SECONDS
//
// The first form takes the browser rows (each cold row in a new profile) and the
// server-time rows (median Server-Timing of 20 requests on one connection). The
// second asks for the listing every 100 ms on one connection for SECONDS, during a
// publish, and records the slowest answer as the client saw it.
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const https = require('node:https');
const { chromium } = require('playwright');

function parse(argv) {
  const o = {};
  for (let i = 0; i < argv.length; i += 2) o[argv[i].replace(/^--/, '')] = argv[i + 1];
  if (!o.url || !o.out || (!o.watch && (!o.screen || !o.board))) throw new Error('--url and --out are required, and --screen and --board without --watch');
  return o;
}
const median = values => [...values].sort((a, b) => a - b)[Math.floor(values.length / 2)];

// One reused connection; resolves with status, headers, body and client time.
function client(base) {
  const url = new URL(base), transport = url.protocol === 'https:' ? https : http;
  const agent = new transport.Agent({ keepAlive: true, maxSockets: 1 });
  return {
    get(route, headers = {}) {
      return new Promise((resolve, reject) => {
        const began = performance.now();
        transport.get(new URL(route, url), { agent, headers }, res => {
          const parts = []; res.on('data', part => parts.push(part));
          res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, body: Buffer.concat(parts), ms: performance.now() - began }));
        }).on('error', reject);
      });
    },
    close: () => agent.destroy(),
  };
}
const serverTime = res => Number(/designs;dur=([\d.]+)/.exec(res.headers['server-timing'] || '')?.[1]);

async function browserRows(o) {
  const executablePath = o.chrome || (process.platform === 'darwin' ? '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome' : '/usr/bin/google-chrome');
  const rows = {};
  async function visit(context, address, { frame }) {
    const page = await context.newPage(), cdp = await context.newCDPSession(page);
    await cdp.send('Network.enable');
    const kinds = new Map(), bytes = { pictures: 0, documents: 0 }, counts = { pictures: 0, documents: 0 };
    cdp.on('Network.requestWillBeSent', event => {
      const where = new URL(event.request.url).pathname;
      if (where.startsWith('/design-media/')) kinds.set(event.requestId, 'pictures');
      else if (/^\/api\/designs\/[^/]+\/(sha256\/[a-f0-9]{64}|[a-f0-9]{64}\/[^/]+)$/.test(where)) kinds.set(event.requestId, 'documents');
    });
    cdp.on('Network.loadingFinished', event => {
      const kind = kinds.get(event.requestId);
      if (kind && event.encodedDataLength > 0) { bytes[kind] += event.encodedDataLength; counts[kind]++; }
    });
    const began = Date.now();
    await page.goto(o.url + address, { waitUntil: 'domcontentloaded' });
    const live = frame ? await page.waitForSelector('iframe.design-live', { timeout: 60000 }).then(() => Date.now() - began, () => null) : null;
    await page.waitForLoadState('networkidle', { timeout: 120000 }).catch(() => {});
    const idle = Date.now() - began;
    await page.screenshot({ path: path.join(o.out, address.replace(/\W+/g, '-') + '-' + Date.now() + '.png') });
    await page.close();
    return { address, live_frame_ms: live, network_idle_ms: idle, picture_bytes: bytes.pictures, document_bytes: bytes.documents, pictures_fetched: counts.pictures, documents_fetched: counts.documents };
  }
  async function profile(run) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'design-load-probe-'));
    const context = await chromium.launchPersistentContext(dir, { executablePath, headless: true, viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
    try { return await run(context); } finally { await context.close(); fs.rmSync(dir, { recursive: true, force: true }); }
  }
  await profile(async context => {
    rows.screen_cold = await visit(context, o.screen, { frame: true });
    rows.screen_again = await visit(context, o.screen, { frame: true });
  });
  rows.board_cold = await profile(context => visit(context, o.board, { frame: false }));
  return rows;
}

async function serverRows(o) {
  const c = client(o.url);
  try {
    const first = await c.get('/api/designs', { 'accept-encoding': 'br, gzip' });
    const tag = first.headers.etag, full = [], unchanged = [];
    for (let i = 0; i < 20; i++) full.push(serverTime(await c.get('/api/designs', { 'accept-encoding': 'br, gzip' })));
    for (let i = 0; i < 20; i++) unchanged.push(serverTime(await c.get('/api/designs', { 'if-none-match': tag, 'accept-encoding': 'br, gzip' })));
    const listing = JSON.parse((await c.get('/api/designs')).body);
    const project = listing.projects.find(p => p.manifest?.views.some(v => v.thumbnail?.sha256)) || listing.projects.find(p => p.manifest);
    const view = project.manifest.views.find(v => v.thumbnail?.sha256) || project.manifest.views.find(v => v.screenshots?.[0]?.sha256);
    const picture = view.thumbnail?.sha256 ? `/design-media/${project.id}/sha256/${view.thumbnail.sha256}.webp` : `/design-media/${project.id}/sha256/${view.screenshots[0].sha256}.png`;
    const pictures = [];
    for (let i = 0; i < 20; i++) pictures.push(serverTime(await c.get(picture)));
    const thumbnails = listing.projects.map(p => ({ project: p.id, revision_id: p.revision_id, sync: p.sync, views: p.manifest?.views.length ?? 0, with_thumbnail: p.manifest?.views.filter(v => v.thumbnail).length ?? 0 }));
    return {
      listing_200_server_ms: median(full), listing_304_server_ms: median(unchanged), listing_status: first.status,
      listing_bytes: { encoded: first.body.length, encoding: first.headers['content-encoding'] || 'identity' },
      picture_by_hash_server_ms: median(pictures), picture: picture, projects: thumbnails,
    };
  } finally { c.close(); }
}

async function watch(o) {
  const c = client(o.url), end = Date.now() + Number(o.watch) * 1000, answers = [];
  let tag;
  try {
    while (Date.now() < end) {
      const began = Date.now();
      const res = await c.get('/api/designs', tag ? { 'if-none-match': tag } : {});
      if (res.status === 200) {
        tag = res.headers.etag;
        const listing = JSON.parse(res.body);
        answers.push({ at: new Date().toISOString(), status: 200, ms: res.ms, selections: Object.fromEntries(listing.projects.map(p => [p.id, p.revision_id + ':' + p.sync])) });
      } else answers.push({ at: new Date().toISOString(), status: res.status, ms: res.ms });
      await new Promise(resolve => setTimeout(resolve, Math.max(0, 100 - (Date.now() - began))));
    }
  } finally { c.close(); }
  const changes = answers.filter(a => a.selections);
  return { answers: answers.length, slowest_ms: Math.max(...answers.map(a => a.ms)), over_250_ms: answers.filter(a => a.ms > 250).length, selections_seen: changes.map(a => ({ at: a.at, selections: a.selections })) };
}

(async () => {
  const o = parse(process.argv.slice(2));
  fs.mkdirSync(o.out, { recursive: true });
  const health = await client(o.url).get('/api/health').then(res => JSON.parse(res.body)).catch(() => null);
  const result = { taken_at: new Date().toISOString(), url: o.url, served_build: health?.build ?? health?.served ?? health, ...(o.watch ? { watch: await watch(o) } : { server: await serverRows(o), browser: await browserRows(o) }) };
  const file = path.join(o.out, (o.watch ? 'watch-' : 'probe-') + result.taken_at.replace(/\W/g, '') + '.json');
  fs.writeFileSync(file, JSON.stringify(result, null, 2) + '\n');
  console.log(JSON.stringify({ file, ...result }, null, 2));
})().catch(error => { console.error(error.stack || error.message); process.exitCode = 1; });
