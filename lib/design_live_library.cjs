'use strict';

// The web server's view of the design library. Verified revisions, the listing
// and its compressed forms are kept in memory; changes are looked for on a
// timer, and hashing and file sweeps run in a worker thread, so no request
// waits for library work. The command line keeps the direct reader.
const fs = require('node:fs');
const path = require('node:path');
const zlib = require('node:zlib');
const { promisify } = require('node:util');
const { Worker } = require('node:worker_threads');
const { ID, HASH, sha256, contained, fileState, catalogDesigns, selectionHistory } = require('./design_library.cjs');

const MEDIA_TYPES = Object.freeze({ '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp' });
const gzip = promisify(zlib.gzip), brotli = promisify(zlib.brotliCompress);
// Brotli's default quality 11 takes seconds on a large document; 6 takes tens of milliseconds.
function compressAs(coding, body) {
  return coding === 'br'
    ? brotli(body, { params: { [zlib.constants.BROTLI_PARAM_QUALITY]: 6, [zlib.constants.BROTLI_PARAM_SIZE_HINT]: body.length } })
    : gzip(body, { level: 6 });
}
function compress(body) {
  return Promise.all([compressAs('gzip', body), compressAs('br', body)]).then(([gz, br]) => ({ gzip: gz, br }));
}

function publicItem(item, kind, digests = new Map()) {
  const screenshots = (item.screenshots || []).map(shot => ({ ...shot, sha256: digests.get(shot.path) ?? null }));
  const out = { id: item.id, title: item.title, kind, entry: item.entry, surface: item.surface || item.screen || '', variant: item.variant || '', group: item.group || '', viewport: item.viewport, approval_ref: item.approval_ref || null, compatibility: item.compatibility, generated: item.generated || null, screenshots, video: item.video || null, prototype: !!item.prepared };
  if (kind === 'view') {
    out.thumbnail = item.thumbnail ? { ...item.thumbnail, sha256: digests.get(item.thumbnail.path) ?? null } : null;
    if (item.prepared && digests.has(item.prepared)) out.document_sha256 = digests.get(item.prepared);
  }
  if (kind === 'flow') out.steps = item.steps.map(s => ({ name: s.name, action: s.action }));
  return out;
}
function publicManifest(m) {
  const digests = new Map((m.files || []).map(f => [f.path, f.sha256]));
  return { project_id: m.project_id, title: m.title, revision_id: m.revision_id, source_revision: m.source_revision, source_kind: m.provenance.source_kind, source_url: m.provenance.source_url || null, imported_at: m.imported_at, complete: m.complete, missing_paths: m.missing_paths, authority: 'Claude Design', status: 'Mirror / local candidates', views: m.views.map(v => publicItem(v, 'view', digests)), flows: m.flows.map(f => publicItem(f, 'flow', digests)) };
}

// One worker, one job at a time; a crashed worker is replaced on the next job.
function createWorker(file) {
  let worker = null, next = 0;
  function start() {
    const waiting = new Map(), self = new Worker(file);
    self.unref();
    const fail = error => {
      if (worker?.self === self) worker = null;
      for (const job of waiting.values()) job.reject(error);
      waiting.clear();
    };
    self.on('message', ({ id, result, error, signature }) => {
      const job = waiting.get(id);
      if (!job) return;
      waiting.delete(id);
      if (error === undefined) job.resolve(result);
      else job.reject(Object.assign(new Error(error), { signature }));
    });
    self.on('error', fail);
    self.on('exit', code => fail(new Error('verification worker exited with ' + code)));
    return { self, waiting };
  }
  return {
    run(job) {
      worker ??= start();
      const id = ++next, { self, waiting } = worker;
      return new Promise((resolve, reject) => { waiting.set(id, { resolve, reject }); self.postMessage({ id, job }); });
    },
    async close() { const current = worker; worker = null; if (current) await current.self.terminate(); },
  };
}

function indexRecord(dir, project, result) {
  const { manifest } = result, digests = new Map(manifest.files.map(f => [f.path, f.sha256]));
  const media = new Map(), documents = new Map();
  const addMedia = rel => {
    const ext = path.extname(rel).toLowerCase();
    if (MEDIA_TYPES[ext] && digests.has(rel) && !media.has(digests.get(rel))) media.set(digests.get(rel), { path: rel, ext, type: MEDIA_TYPES[ext] });
  };
  for (const item of [...manifest.views, ...manifest.flows]) for (const shot of item.screenshots || []) addMedia(shot.path);
  for (const view of manifest.views) {
    if (view.thumbnail) addMedia(view.thumbnail.path);
    if (view.prepared && digests.has(view.prepared)) documents.set(digests.get(view.prepared), view.prepared);
  }
  return { dir, project, manifest, fileStates: result.fileStates, signature: result.signature, media, documents };
}

async function readPointer(file, project) {
  try {
    const stat = await fs.promises.lstat(file);
    if (!stat.isFile() || stat.size > 4096) return null;
    const pointer = JSON.parse(await fs.promises.readFile(file, 'utf8'));
    return pointer.schema === 'design-current.v1' && pointer.project_id === project && HASH.test(pointer.revision_id) ? pointer.revision_id : null;
  } catch { return null; }
}
async function names(dir) {
  try { return (await fs.promises.readdir(dir)).sort(); } catch { return []; }
}

function createLiveLibrary(library, { pollMs = 5000, sweepMs = 60000, watchFiles = true, workerFile = path.join(__dirname, 'design_verify_worker.cjs') } = {}) {
  const root = library ? path.resolve(library) : null;
  const worker = createWorker(workerFile);
  const verified = new Map(), failed = new Map(), projects = new Map();
  const queue = [], queued = new Set();
  let listing = null, building = null, dirty = false, draining = null, polling = null, closed = false;

  function present(project, state) {
    const retained = new Map(state.ids.map(id => [id, verified.get(project + '/' + id)]).filter(([, r]) => r));
    const chosen = state.current && retained.get(state.current);
    let current = null, sync = 'pending';
    if (chosen?.manifest.complete) {
      current = chosen; sync = 'verified';
      if (state.shown.at(-1) !== state.current) state.shown = [...state.shown.filter(id => id !== state.current), state.current].slice(-16);
    } else {
      // Until a new or changed selection verifies, the previous verified one is
      // shown: the last this server showed, else the last in the selection history.
      const usable = id => id && id !== state.current && retained.get(id)?.manifest.complete;
      const previous = state.shown.findLast(usable) ?? selectionHistory(root, project).findLast(usable);
      if (previous) current = retained.get(previous);
    }
    const revisions = [...retained.values()].map(({ manifest: m }) => ({ revision_id: m.revision_id, source_revision: m.source_revision, complete: m.complete, imported_at: m.imported_at }));
    const manifest = current?.manifest ?? null;
    return { id: project, title: manifest?.title || project, sync: state.conflictNames || state.conflictWalk ? 'conflict' : sync, revisions, revision_id: manifest?.revision_id || null, manifest: manifest ? publicManifest(manifest) : null, designs: catalogDesigns(root, project, current ?? { manifest: null }, retained) };
  }
  function catalog() {
    return { schema: 'design-catalog.v1', authority: 'Claude Design', projects: [...projects.keys()].sort().map(project => present(project, projects.get(project))) };
  }
  // The listing is rebuilt once per change; requests always get the last one built.
  // Each loop yields once before its work, so its marker is set before it clears it.
  function rebuild() {
    dirty = true;
    building ??= (async () => {
      await null;
      try {
        while (dirty && !closed) {
          dirty = false;
          try {
            const body = Buffer.from(JSON.stringify(catalog())), etag = '"' + sha256(body) + '"';
            if (listing?.etag !== etag) listing = { body, etag, ...await compress(body) };
          } catch { /* the previous listing stays until a build succeeds */ }
        }
      } finally { building = null; }
    })();
    return building;
  }

  function enqueue(key, job, first = false) {
    if (queued.has(key) || closed) return;
    queued.add(key);
    if (first) queue.unshift({ key, job }); else queue.push({ key, job });
    draining ??= drain();
  }
  // `draining` is cleared in the same step the loop ends, so a job queued at
  // that moment starts a new loop instead of waiting for none.
  async function drain() {
    await null;
    try {
      while (queue.length && !closed) {
        const { key, job } = queue.shift();
        try { await verify(key, job); } finally { queued.delete(key); }
      }
    } finally { draining = null; }
  }
  async function verify(key, { project, revision }) {
    let dir;
    try { dir = contained(root, `projects/${project}/revisions/${revision}`); } catch { return; }
    try {
      const result = await worker.run({ type: 'verify', dir, project, revision, failedSignature: failed.get(key) });
      if (result.skipped || !projects.get(project)?.ids.includes(revision)) return;
      failed.delete(key);
      verified.set(key, indexRecord(dir, project, result));
      rebuild();
    } catch (error) { if (error.signature) failed.set(key, error.signature); }
  }
  // Each project's selection is verified before its other retained revisions.
  // A revision that failed, often one still arriving, is retried only by the
  // timer, so a burst of file events does not hash it again and again.
  function schedule(retryFailed = true) {
    for (const [project, state] of projects) {
      const ids = state.ids.includes(state.current) ? [state.current, ...state.ids.filter(id => id !== state.current)] : state.ids;
      for (const id of ids) {
        const key = project + '/' + id;
        if (!verified.has(key) && (retryFailed || !failed.has(key))) enqueue(key, { project, revision: id }, id === state.current);
      }
    }
  }

  async function scan(retryFailed) {
    if (!root || closed) return;
    let changed = false;
    const found = (await names(path.join(root, 'projects'))).filter(name => ID.test(name));
    for (const project of [...projects.keys()]) if (!found.includes(project)) { projects.delete(project); changed = true; }
    for (const project of found) {
      const dir = path.join(root, 'projects', project), revisions = await names(path.join(dir, 'revisions'));
      const seen = { current: await readPointer(path.join(dir, 'current.json'), project), ids: revisions.filter(name => HASH.test(name)), conflictNames: revisions.some(name => name.includes('sync-conflict')), history: await names(path.join(dir, 'history')) };
      const key = JSON.stringify(seen), old = projects.get(project);
      if (old?.key === key) continue;
      projects.set(project, { ...seen, key, conflictWalk: old?.conflictWalk ?? false, shown: old?.shown ?? [] });
      changed = true;
    }
    for (const store of [verified, failed]) {
      for (const key of [...store.keys()]) {
        const [project, id] = key.split('/');
        if (!projects.get(project)?.ids.includes(id)) { store.delete(key); changed = true; }
      }
    }
    schedule(retryFailed);
    if (changed || !listing) await rebuild();
  }
  function poll(retryFailed = true) { return polling ??= scan(retryFailed).finally(() => { polling = null; }); }

  // File events start a scan at once; the timer still catches anything they miss.
  const watchers = new Map();
  let nudge = null;
  function watch() {
    if (!root || closed || !watchFiles) return;
    const wanted = new Set([path.join(root, 'projects')]);
    for (const project of projects.keys()) for (const sub of ['', 'revisions', 'history']) wanted.add(path.join(root, 'projects', project, sub));
    for (const [dir, watcher] of watchers) if (!wanted.has(dir)) { watcher.close(); watchers.delete(dir); }
    for (const dir of wanted) {
      if (watchers.has(dir)) continue;
      try {
        const watcher = fs.watch(dir, { persistent: false }, () => {
          nudge ??= setTimeout(() => { nudge = null; void poll(false).then(watch); }, 25);
        });
        watcher.on('error', () => { watcher.close(); watchers.delete(dir); });
        watchers.set(dir, watcher);
      } catch { /* a folder still arriving is watched after the next scan */ }
    }
  }

  // Every 60 s each verified revision is snapshotted again and each project is
  // walked for conflict copies; a changed revision is dropped and verified again.
  async function sweep() {
    if (!root || closed) return;
    const revisions = [...verified].map(([key, record]) => ({ key, dir: record.dir }));
    const walk = [...projects.keys()].flatMap(project => { try { return [{ project, dir: contained(root, 'projects/' + project) }]; } catch { return []; } });
    let result;
    try { result = await worker.run({ type: 'sweep', revisions, projects: walk }); } catch { return; }
    let changed = false;
    for (const [key, signature] of Object.entries(result.signatures)) {
      if (verified.get(key) && verified.get(key).signature !== signature) { verified.delete(key); changed = true; }
    }
    for (const [project, conflict] of Object.entries(result.conflicts)) {
      const state = projects.get(project);
      if (state && state.conflictWalk !== conflict) { state.conflictWalk = conflict; changed = true; }
    }
    if (changed) { schedule(); await rebuild(); }
  }

  // Opens a file of a verified revision only while it still matches the state
  // it was verified in.
  function open(record, rel) {
    const fd = fs.openSync(contained(record.dir, rel), fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
    if (fileState(fs.fstatSync(fd, { bigint: true })) !== record.fileStates.get(rel)) { fs.closeSync(fd); throw new Error('file changed since verification'); }
    return fd;
  }
  function revisionsOf(project) {
    return (projects.get(project)?.ids ?? []).map(id => verified.get(project + '/' + id)).filter(Boolean);
  }

  const scanned = poll();
  const ready = scanned.then(() => { watch(); return sweep(); });
  const timers = root ? [setInterval(() => void poll().then(watch), pollMs), setInterval(() => void sweep(), sweepMs)] : [];
  for (const timer of timers) timer.unref();
  return {
    ready,
    listing: async () => { if (!listing) await scanned; return listing ?? (await rebuild(), listing); },
    record: (project, id) => verified.get(project + '/' + id) ?? null,
    media: (project, digest) => revisionsOf(project).flatMap(record => record.media.has(digest) ? [{ record, ...record.media.get(digest) }] : []),
    documents: (project, digest) => revisionsOf(project).flatMap(record => record.documents.has(digest) ? [{ record, path: record.documents.get(digest) }] : []),
    open, poll, sweep,
    async idle() { while (polling || draining || building) await (polling || draining || building); },
    async close() {
      closed = true;
      for (const timer of timers) clearInterval(timer);
      clearTimeout(nudge);
      for (const watcher of watchers.values()) watcher.close();
      await worker.close();
    },
  };
}

module.exports = { createLiveLibrary, compressAs, publicItem, publicManifest, MEDIA_TYPES };
