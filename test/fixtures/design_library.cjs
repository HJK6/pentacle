'use strict';
const fs = require('node:fs');
const path = require('node:path');
const L = require('../../lib/design_library.cjs');
const PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aD1sAAAAASUVORK5CYII=', 'base64');
// A 1x1 lossless WebP. Thumbnails must decode: a browser that cannot decode an image may drop its body early and not keep it in its cache, which hosted runners showed as repeat requests on a second open. The view's tag follows the image, as it does for the PNG.
const WEBP = Buffer.from('UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAdQsYZ1rP+BiOh/AAA=', 'base64');
const HTML = `<!doctype html><html><head><meta charset="utf-8"><style>body{margin:0;background:#102019;color:#fff;font:20px sans-serif}button{font:inherit;padding:16px}#state{padding:20px}</style></head><body><h1>Fixture design</h1><button id="session">Session</button><button id="back">Back</button><div id="state">Chats</div><script>document.querySelector('#session').addEventListener('click',()=>{document.querySelector('#state').textContent='Session';localStorage.setItem('draft','temporary')});document.querySelector('#back').addEventListener('click',()=>{document.querySelector('#state').textContent='Chats'});</script></body></html>`;
function drop(root, { id = 'example', html = HTML, complete = true, approvalRef = null } = {}) {
  fs.mkdirSync(path.join(root, 'payload'), { recursive: true }); fs.writeFileSync(path.join(root, 'payload', 'index.html'), html);
  const descriptor = { schema: 'design-drop.v1', project_id: id, title: id === 'example' ? 'Example' : id, source_kind: 'local', source_id: 'fixture', source_revision: 'fixture-v1', exported_at: '2026-01-01T00:00:00Z', exporter: 'test fixture', complete, missing_paths: complete ? [] : ['missing.html'], files: L.inventory(path.join(root, 'payload')), views: [{ id: 'home', title: 'Home', entry: 'index.html', surface: 'web', viewport: { width: 800, height: 600 }, approval_ref: null }], flows: [] };
  descriptor.views[0].approval_ref = approvalRef;
  L.atomicJson(path.join(root, 'drop.json'), descriptor); return descriptor;
}
async function revision(root, options = {}) {
  const source = path.join(root, 'drop-' + (options.id || 'example')), descriptor = drop(source, options);
  if (options.mediaBytes) {
    descriptor.flows = [{ id: 'media', title: 'Synthetic transport fixture', entry: 'index.html', view_ids: ['home'], viewport: { width: 800, height: 600 }, steps: [{ action: 'assert', name: 'Fixture state', selector: '#state' }] }];
  }
  options.configure?.(descriptor, path.join(source, 'payload'));
  L.atomicJson(path.join(source, 'drop.json'), descriptor);
  const imported = L.importDrop({ drop: source, staging: path.join(root, 'staging') });
  const m = await require('../../lib/design_prepare.cjs').prepareRevision(imported.dir);
  if (options.importedAt) m.imported_at = options.importedAt;
  fs.mkdirSync(path.join(imported.dir, 'screenshots'));
  for (const view of m.views) {
    if (options.legacyPreparation && view.prepared) {
      const file = path.join(imported.dir, view.prepared);
      const oldHtml = fs.readFileSync(file, 'utf8').replace(/<script data-design-navigation="">[\s\S]*?<\/script>/, '');
      fs.writeFileSync(file, oldHtml);
      delete view.prepared_content_sha256;
    }
    const shot = `screenshots/${view.id}.png`;
    // `stills` tells pictures apart; trailing bytes leave the PNG drawable.
    fs.writeFileSync(path.join(imported.dir, shot), options.stills ? Buffer.concat([PNG, Buffer.from(options.stills(view))]) : PNG);
    view.screenshots = [{ name: view.title, path: shot }];
  }
  if (options.thumbnails) {
    // Thumbnails as a publish records them, encoder bytes stood in by a tag.
    m.profile.thumbnail = { encoder: 'fixture', quality: 0.8, max_width: 640, thumbnailer_sha256: 'd'.repeat(64) };
    m.input_id = L.inputIdentity(m.provenance, m.profile);
    fs.mkdirSync(path.join(imported.dir, 'thumbnails'));
    for (const view of m.views) {
      view.thumbnail = { path: `thumbnails/${view.id}.webp`, ...L.thumbnailSize(view.viewport) };
      const tag = typeof options.thumbnails === 'function' ? options.thumbnails(view) : options.thumbnails === true ? view.id : options.thumbnails + view.id;
      fs.writeFileSync(path.join(imported.dir, view.thumbnail.path), Buffer.concat([WEBP, Buffer.from(tag)]));
    }
  }
  m.state = 'recorded';
  if (options.mediaBytes) {
    fs.mkdirSync(path.join(imported.dir, 'videos'));
    // Transport fixtures deliberately do not claim encoded recording proof.
    fs.writeFileSync(path.join(imported.dir, 'videos/large.mp4'), Buffer.alloc(options.mediaBytes, 42));
    fs.writeFileSync(path.join(imported.dir, 'videos/raw.webm'), 'synthetic transport fixture');
    const flow = m.flows[0]; Object.assign(flow, { video: 'videos/large.mp4', recording: 'videos/raw.webm', screenshots: m.views[0].screenshots, generated: { input_id: m.input_id, preparation_hash: L.sha256(L.canonical(L.profileIdentity(m.profile))), viewport_hash: L.sha256(L.canonical(flow.viewport)), flow_hash: L.sha256(L.canonical(flow.steps)) } });
  }
  L.atomicJson(path.join(imported.dir, 'manifest.json'), m); L.finalize(imported.dir);
  return { ...imported, manifest: L.readJson(path.join(imported.dir, 'manifest.json')) };
}
// A drop of several views, each its own page; `files` adds shared payload files.
// Returns the drop directory's helpers for edits that follow a publish.
function pages(root, { id = 'example', views, files = {}, designs } = {}) {
  fs.mkdirSync(path.join(root, 'payload'), { recursive: true });
  for (const [name, text] of Object.entries({ ...Object.fromEntries(Object.entries(views).map(([view, html]) => [view + '.html', html])), ...files })) fs.writeFileSync(path.join(root, 'payload', name), text);
  const descriptor = { schema: 'design-drop.v1', project_id: id, title: id, source_kind: 'local', source_id: 'fixture', source_revision: 'fixture-v1', exported_at: '2026-01-01T00:00:00Z', exporter: 'test fixture', complete: true, missing_paths: [], files: L.inventory(path.join(root, 'payload')), views: Object.keys(views).map(view => ({ id: view, title: view, entry: view + '.html', surface: 'web', viewport: { width: 800, height: 600 }, approval_ref: null })), flows: [] };
  if (designs) descriptor.designs = designs;
  L.atomicJson(path.join(root, 'drop.json'), descriptor); return descriptor;
}
const page = text => `<!doctype html><html><body><h1>${text}</h1></body></html>`;
// Browser work for `publish` and `recordRevision`: no browser is launched, and
// each capture writes a distinct picture so a reused one is recognizable.
const PROFILE = { browser: 'fake-1', browser_sha256: 'a'.repeat(64), ffmpeg: 'fake', ffmpeg_sha256: 'b'.repeat(64), launch_sha256: 'c'.repeat(64) };
// A thumbnail is a pure function of its picture, its size and the encoder settings.
function browser(profile = PROFILE) {
  const captured = [], thumbnails = [];
  return { captured, thumbnails, profile, hooks: {
    captureProfile: async () => structuredClone(profile),
    checkParity: async () => {},
    capture: async ({ file }) => { captured.push(path.basename(file, '.png')); fs.writeFileSync(file, Buffer.concat([PNG, Buffer.from('capture ' + captured.length)])); },
    thumbnail: async ({ png, width, height, settings, file }) => { thumbnails.push(path.basename(file, '.webp')); fs.writeFileSync(file, Buffer.concat([WEBP, Buffer.from(L.sha256(L.canonical({ png: L.sha256(png), width, height, settings })))])); },
  } };
}
// Construct a compact successor independently of the writer. Keep one flow
// bound to the view, and place multibyte text before both byte offsets.
async function compactRevision(root, { flow = true } = {}) {
  const blob = Buffer.from('a'.repeat(8192));
  const image = '<img src="data:image/png;base64,' + blob + '">';
  const html = HTML.replace('Fixture design', 'Café 東京 ' + image + image);
  const { dir, manifest: m } = await revision(root, { html, mediaBytes: flow ? 64 : 0 });
  const rel = m.views[0].prepared, file = path.join(dir, rel), raw = fs.readFileSync(file);
  const digest = L.sha256(blob), component = 'prepared/shared/' + digest + '.b64';
  const i = raw.indexOf(blob), j = raw.indexOf(blob, i + blob.length);
  if (!(i > 0 && j > i + blob.length)) throw new Error('missing fixture data');
  fs.mkdirSync(path.join(dir, 'prepared/shared'));
  fs.writeFileSync(path.join(dir, component), blob);
  fs.writeFileSync(file, Buffer.concat([raw.subarray(0, i), raw.subarray(i + blob.length, j), raw.subarray(j + blob.length)]));
  m.profile.storage = 'shared-data.v1';
  m.input_id = L.inputIdentity(m.provenance, m.profile);
  for (const item of m.flows) {
    item.generated.input_id = m.input_id;
    item.generated.preparation_hash = L.sha256(L.canonical(L.profileIdentity(m.profile)));
  }
  m.schema = 'design-library.v2';
  m.documents = { [rel]: { sha256: L.sha256(raw), parts: [[i, digest], [j - blob.length, digest]] } };
  m.files = L.inventory(dir).filter(f => f.path !== 'manifest.json');
  m.revision_id = L.revisionIdentity(m);
  for (const item of m.flows) item.generated.revision_id = m.revision_id;
  L.atomicJson(path.join(dir, 'manifest.json'), m);
  return { dir, manifest: m, component, raw };
}

module.exports = { PNG, HTML, drop, revision, compactRevision, pages, page, browser, PROFILE };
