'use strict';

// Private design data never belongs in the repository. All paths below are
// relative to an explicitly configured library or an owned staging directory.
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const os = require('node:os');
const { execFileSync } = require('node:child_process');
const { reviewSnapshot, retentionPlan } = require('./design_retention.cjs');

const ID = /^[a-z0-9][a-z0-9-]{0,79}$/;
const HASH = /^[a-f0-9]{64}$/;
const LIMITS = Object.freeze({ files: 10000, total: 512 * 1024 * 1024, file: 64 * 1024 * 1024, prepared: 32 * 1024 * 1024 });
const EXTENSIONS = new Set(['.html', '.htm', '.js', '.jsx', '.ts', '.tsx', '.css', '.json', '.md', '.txt', '.svg', '.png', '.jpg', '.jpeg', '.gif', '.webp', '.avif', '.ico', '.woff', '.woff2', '.ttf', '.otf', '.mp4', '.webm', '.pdf', '.zip']);
const documents = require('./design_documents.cjs');
const { sha256 } = documents;
function canonical(value) {
  if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']';
  if (value && typeof value === 'object') return '{' + Object.keys(value).sort().filter(k => value[k] !== undefined).map(k => JSON.stringify(k) + ':' + canonical(value[k])).join(',') + '}';
  return JSON.stringify(value);
}
function fail(message, file = '') { throw new Error(file ? `${file}: ${message}` : message); }
function safePath(value) {
  if (typeof value !== 'string' || !value || value.length > 1024 || /[\\\x00-\x1f\x7f:]/.test(value) || value.startsWith('/') || value.split('/').some(p => !p || p === '.' || p === '..' || /[. ]$/.test(p))) fail('invalid relative path', String(value));
  return value;
}
function assertId(value) { if (!ID.test(value)) fail('invalid id', String(value)); return value; }
function contained(root, relative) {
  safePath(relative);
  const realRoot = fs.realpathSync(root);
  let current = realRoot;
  for (const part of relative.split('/')) {
    current = path.join(current, part);
    if (fs.lstatSync(current).isSymbolicLink()) fail('symlink refused', relative);
  }
  const real = fs.realpathSync(current);
  if (!real.startsWith(realRoot + path.sep)) fail('path escaped root', relative);
  return real;
}
function readJson(file, limit = 16 * 1024 * 1024) {
  const s = fs.lstatSync(file);
  if (!s.isFile() || s.isSymbolicLink() || s.size > limit) fail('invalid JSON file', path.basename(file));
  return JSON.parse(fs.readFileSync(file, 'utf8'));
}
function atomicJson(file, value) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const temp = file + '.tmp-' + crypto.randomUUID();
  const fd = fs.openSync(temp, 'wx', 0o600);
  try { fs.writeFileSync(fd, canonical(value) + '\n'); fs.fsyncSync(fd); } finally { fs.closeSync(fd); }
  fs.renameSync(temp, file);
}
function transferArtifact(file) {
  const name = path.basename(file);
  if (/\.sync-conflict-\d{8}-\d{6}-[A-Za-z0-9-]+(?:\.[^/]*)?$/.test(name)) return 'conflict';
  if (/^\.syncthing\..+\.tmp$/.test(name)) return 'temporary';
  return null;
}
function hashFile(file) {
  const hash = crypto.createHash('sha256'), buffer = Buffer.alloc(64 * 1024);
  const fd = fs.openSync(file, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
  try { let size; while ((size = fs.readSync(fd, buffer, 0, buffer.length, null))) hash.update(buffer.subarray(0, size)); }
  finally { fs.closeSync(fd); }
  return hash.digest('hex');
}
function fileState(stat) { return [stat.dev, stat.ino, stat.size, stat.mtimeNs, stat.ctimeNs].join(':'); }
function inventory(root, { hashes = true, ignoreTransfers = false } = {}) {
  const files = []; let total = 0;
  const seen = new Set();
  function walk(dir, prefix = '') {
    for (const name of fs.readdirSync(dir).sort()) {
      if (ignoreTransfers && transferArtifact(name)) continue;
      const rel = safePath(prefix + name), file = path.join(dir, name), s = fs.lstatSync(file);
      const key = rel.normalize('NFC').toLowerCase();
      if (seen.has(key)) fail('case-colliding path', rel); seen.add(key);
      if (s.isSymbolicLink()) fail('symlink refused', rel);
      if (s.isDirectory()) { walk(file, rel + '/'); continue; }
      if (!s.isFile()) fail('non-regular file', rel);
      if (s.size > LIMITS.file) fail('file exceeds 64 MiB', rel);
      total += s.size;
      if (total > LIMITS.total || files.length >= LIMITS.files) fail('expanded drop limit exceeded', rel);
      files.push({ path: rel, size: s.size, ...(hashes ? { sha256: hashFile(file) } : {}) });
    }
  }
  walk(root); return files.sort((a, b) => a.path.localeCompare(b.path, 'en'));
}
function revisionSnapshot(dir) {
  const fileStates = new Map(inventory(dir, { hashes: false, ignoreTransfers: true }).map(f => [f.path, fileState(fs.statSync(contained(dir, f.path), { bigint: true }))]));
  return { signature: canonical([...fileStates]), fileStates };
}
function nestedConflict(root) {
  let count = 0;
  function walk(dir) {
    for (const name of fs.readdirSync(dir)) {
      if (++count > LIMITS.files * 10) fail('conflict scan limit exceeded');
      if (transferArtifact(name) === 'conflict') return true;
      const file = path.join(dir, name), stat = fs.lstatSync(file);
      if (stat.isDirectory() && !stat.isSymbolicLink() && walk(file)) return true;
    }
    return false;
  }
  return walk(root);
}
function sourceExtension(file) {
  if (!EXTENSIONS.has(path.extname(file).toLowerCase()) && !['.thumbnail', '.gitignore'].includes(path.basename(file))) fail('unsupported source file', file);
  if (file.split('/').some(p => ['.git', 'node_modules'].includes(p))) fail('unsupported source directory', file);
}
function viewport(value = { width: 1440, height: 900 }) {
  if (!Number.isInteger(value.width) || !Number.isInteger(value.height) || value.width < 200 || value.width > 4096 || value.height < 200 || value.height > 4096) fail('invalid viewport');
  return { width: value.width, height: value.height };
}
// A thumbnail keeps the view's proportions at 640 px wide, or the view's width when smaller.
function thumbnailSize(value) {
  const size = viewport(value), width = Math.min(640, size.width);
  return { width, height: Math.max(1, Math.round(width * size.height / size.width)) };
}
function groupDesigns(projectId, title, views) {
  const groups = new Map();
  for (const view of views) {
    const group = typeof view.group === 'string' && view.group ? view.group : '';
    if (!groups.has(group)) groups.set(group, []);
    groups.get(group).push(view);
  }
  const used = new Set();
  return [...groups.keys()].sort().map(group => {
    const base = group ? 'group-' + sha256(group) : 'ungrouped-' + sha256(projectId);
    let id = base;
    for (let suffix = 2; used.has(id); suffix++) id = base + '-' + suffix;
    used.add(id);
    return { id, title: group || title, views: groups.get(group) };
  });
}

function validateDesigns(drop) {
  if (drop.designs === undefined) return;
  if (!Array.isArray(drop.designs)) fail('designs must be an array');
  const viewIds = new Set(drop.views.map(view => view.id));
  const reserved = new Map(groupDesigns(drop.project_id, drop.title, drop.views).map(design => [design.id, design.title]));
  const designIds = new Set(), assigned = new Set();
  const text = value => typeof value === 'string' && !!value.trim();
  const position = value => Number.isInteger(value) && Math.abs(value) <= 100000;
  const dimension = value => position(value) && value > 0;

  for (const [index, design] of drop.designs.entries()) {
    const label = `design ${design?.id ?? index + 1}`;
    if (typeof design?.id !== 'string' || !ID.test(design.id)) fail('invalid design id', label);
    if (designIds.has(design.id)) fail('duplicate design id', label);
    if (reserved.has(design.id)) fail(`id conflicts with derived design "${reserved.get(design.id)}"`, label);
    designIds.add(design.id);
    if (!text(design.title) || !Array.isArray(design.nodes)) fail('design title and nodes are required', label);

    const screens = new Set(), arrows = [];
    for (const [nodeIndex, node] of design.nodes.entries()) {
      const context = `${label} node ${nodeIndex + 1}`;
      switch (node?.type) {
        case 'screen':
          if (!viewIds.has(node.view)) fail('unknown view', context);
          if (assigned.has(node.view)) fail('repeated view', context);
          if ((node.x === undefined) !== (node.y === undefined)) fail('provide both x and y or neither', context);
          if (node.x !== undefined && (!position(node.x) || !position(node.y))) fail('invalid position', context);
          if (node.title !== undefined && !text(node.title)) fail('invalid screen title', context);
          screens.add(node.view);
          assigned.add(node.view);
          break;
        case 'section':
          if (!position(node.x) || !position(node.y)) fail('invalid position', context);
          if (!text(node.title) || !dimension(node.w) || !dimension(node.h)) fail('invalid section title or dimensions', context);
          break;
        case 'note':
          if (!position(node.x) || !position(node.y) || !dimension(node.w)) fail('invalid note position or width', context);
          if (typeof node.text !== 'string' || [...node.text].length > 400) fail('note text must be at most 400 characters', context);
          break;
        case 'arrow':
          if (node.label !== undefined && typeof node.label !== 'string') fail('invalid arrow label', context);
          arrows.push({ node, context });
          break;
        default:
          fail('unknown node type', context);
      }
    }
    for (const { node, context } of arrows) {
      if (!screens.has(node.from) || !screens.has(node.to) || node.from === node.to) fail('arrow ends must name two screens of this design', context);
    }
  }
}

const NOTE_HEIGHT = 420;

function variantOrder(view) {
  if (view.variant === 'prototype') return -1;
  const match = typeof view.variant === 'string' && /^flow-(\d+)$/.exec(view.variant);
  return match ? Number(match[1]) : Infinity;
}

function layoutDesign(design, views) {
  const loose = [];
  let bottom = -Infinity;
  const nodes = design.nodes.map(node => {
    if (node.type === 'arrow') {
      return { type: 'arrow', from: node.from, to: node.to, ...(node.label === undefined ? {} : { label: node.label }) };
    }
    let resolved;
    if (node.type === 'screen') {
      const view = views.get(node.view), size = viewport(view.viewport);
      resolved = { type: 'screen', view: node.view, x: node.x, y: node.y, title: node.title ?? view.title, w: size.width, h: size.height };
      if (node.x === undefined) {
        loose.push({
          node: resolved,
          phone: size.width < 600 && size.height > size.width,
          prototype: view.variant === 'prototype',
        });
        return resolved;
      }
    } else if (node.type === 'note') {
      resolved = { type: 'note', text: node.text, x: node.x, y: node.y, w: node.w, h: NOTE_HEIGHT };
    } else {
      resolved = { type: 'section', title: node.title, x: node.x, y: node.y, w: node.w, h: node.h };
    }
    bottom = Math.max(bottom, resolved.y + resolved.h);
    return resolved;
  });

  let y = bottom === -Infinity ? 0 : bottom + 320;
  function placeRows(items, columns, rowGap) {
    for (let start = 0; start < items.length; start += columns) {
      let x = 0, height = 0;
      for (const { node, phone } of items.slice(start, start + columns)) {
        node.x = x;
        node.y = y;
        x += node.w + (phone ? 260 : 160);
        height = Math.max(height, node.h);
      }
      y += height + rowGap;
    }
  }
  const prototypes = loose.filter(item => item.prototype);
  const frames = loose.filter(item => !item.prototype);
  placeRows(prototypes, Math.max(1, prototypes.length), 380);
  placeRows(frames, frames.every(item => item.phone) ? 5 : 4, 320);
  return { id: design.id, title: design.title, nodes };
}

function resolveDesigns(descriptor) {
  const explicit = descriptor.designs ?? [];
  const assigned = new Set(explicit.flatMap(design => design.nodes.filter(node => node.type === 'screen').map(node => node.view)));
  const derived = groupDesigns(descriptor.project_id, descriptor.title, descriptor.views)
    .map(design => ({
      id: design.id,
      title: design.title,
      nodes: design.views.filter(view => !assigned.has(view.id))
        .sort((a, b) => variantOrder(a) - variantOrder(b))
        .map(view => ({ type: 'screen', view: view.id })),
    }))
    .filter(design => design.nodes.length > 0);
  const byId = new Map(descriptor.views.map(view => [view.id, view]));
  return explicit.concat(derived).map(design => layoutDesign(design, byId));
}

function boardWarnings(descriptor, designs) {
  const warnings = [];
  for (const design of descriptor.designs ?? []) {
    const screens = design.nodes.filter(node => node.type === 'screen');
    if (screens.some(node => node.x !== undefined)) {
      for (const node of screens.filter(node => node.x === undefined)) {
        warnings.push(`${design.id}: screen ${node.view} was left unplaced beside placed screens`);
      }
    }
  }
  for (const design of designs) {
    const screens = design.nodes.filter(node => node.type === 'screen');
    for (let i = 0; i < screens.length; i++) {
      const a = screens[i];
      for (let j = i + 1; j < screens.length; j++) {
        const b = screens[j];
        if (a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h) {
          warnings.push(`${design.id}: screens ${a.view} and ${b.view} overlap`);
        }
      }
    }
  }
  return warnings;
}

function validateDrop(drop, actual) {
  if (!drop || drop.schema !== 'design-drop.v1') fail('unknown drop schema');
  assertId(drop.project_id);
  for (const k of ['title', 'source_revision', 'exported_at', 'exporter']) if (typeof drop[k] !== 'string' || !drop[k].trim()) fail(`missing ${k}`);
  if (!['claude-design', 'claude-artifact', 'local'].includes(drop.source_kind)) fail('unknown source_kind');
  if (typeof drop.complete !== 'boolean' || !Array.isArray(drop.missing_paths) || !Array.isArray(drop.files) || !Array.isArray(drop.views) || !Array.isArray(drop.flows)) fail('incomplete descriptor');
  if (!drop.source_id && !drop.source_url) fail('source identity required');
  const listed = new Map(), folded = new Set(); let total = 0;
  for (const f of drop.files) {
    safePath(f.path); sourceExtension(f.path);
    if (f.path.split('/').some(transferArtifact)) fail('transfer/conflict files cannot be canonical source', f.path);
    const key = f.path.normalize('NFC').toLowerCase();
    if (folded.has(key)) fail('duplicate/case-colliding path', f.path); folded.add(key);
    if (!HASH.test(f.sha256) || !Number.isInteger(f.size) || f.size < 0 || f.size > LIMITS.file) fail('invalid inventory', f.path);
    listed.set(f.path, f); total += f.size;
  }
  if (total > LIMITS.total || listed.size > LIMITS.files) fail('expanded drop limit exceeded');
  for (const f of actual) {
    const expected = listed.get(f.path);
    if (!expected || expected.sha256 !== f.sha256 || expected.size !== f.size) fail('digest/size mismatch or unlisted file', f.path);
  }
  for (const f of listed.values()) if (!actual.some(a => a.path === f.path)) fail('listed source missing', f.path);
  const missing = new Set(drop.missing_paths.map(safePath));
  if (drop.complete && missing.size) fail('complete drop declares missing paths');
  const ids = new Set();
  for (const view of drop.views) {
    assertId(view.id); if (ids.has(view.id)) fail('duplicate item id', view.id); ids.add(view.id);
    safePath(view.entry); viewport(view.viewport);
    if (typeof view.title !== 'string' || !view.title) fail('view title required', view.id);
    if (!listed.has(view.entry) && (drop.complete || !missing.has(view.entry))) fail('view entry missing', view.entry);
    if (view.approval_ref !== null && (typeof view.approval_ref !== 'string' || !view.approval_ref.trim())) fail('approval must be an evidence pointer or null', view.id);
  }
  for (const flow of drop.flows) {
    assertId(flow.id); if (ids.has(flow.id)) fail('duplicate item id', flow.id); ids.add(flow.id);
    if (!drop.views.some(v => v.entry === flow.entry) || !Array.isArray(flow.view_ids) || flow.view_ids.some(id => !drop.views.some(v => v.id === id))) fail('flow references unknown view', flow.id);
    if (!Array.isArray(flow.steps) || !flow.steps.length || typeof flow.title !== 'string') fail('explicit flow steps/title required', flow.id);
    viewport(flow.viewport);
    for (const step of flow.steps) {
      if (!['click', 'fill', 'assert', 'wait'].includes(step.action) || typeof step.name !== 'string' || !step.name) fail('invalid deterministic step', flow.id);
      if (step.action === 'wait') { if (!Number.isInteger(step.ms) || step.ms < 0 || step.ms > 5000) fail('invalid flow delay', flow.id); }
      else if (typeof step.selector !== 'string' || !step.selector) fail('selector required', flow.id);
      if (step.action === 'fill' && typeof step.value !== 'string') fail('fill value required', flow.id);
    }
  }
  validateDesigns(drop);
  return drop;
}

// Python's ZIP reader checks the complete central directory before extracting a
// byte; shell tools that write first and inspect later are deliberately avoided.
function extractZip(zip, destination, python = process.env.PENTACLE_PYTHON || 'python3') {
  execFileSync(python, ['-c', `import zipfile,stat,pathlib,sys
z=zipfile.ZipFile(sys.argv[1]); dest=pathlib.Path(sys.argv[2]); seen=set(); total=0
entries=z.infolist()
if len(entries)>20000: raise ValueError('too many ZIP entries')
for i in entries:
 p=i.filename.rstrip('/'); parts=p.split('/'); key=p.casefold()
 if not p or p.startswith('/') or any(c in p for c in ('\\\\',':','\\x00')) or any(x in ('','..','.') or x.endswith(('.',' ')) for x in parts): raise ValueError('invalid ZIP path: '+p)
 if key in seen: raise ValueError('duplicate ZIP path: '+p)
 seen.add(key); mode=i.external_attr>>16
 if stat.S_ISLNK(mode) or (stat.S_IFMT(mode) not in (0,stat.S_IFREG,stat.S_IFDIR)): raise ValueError('non-regular ZIP entry: '+p)
 if i.file_size>67108864: raise ValueError('oversized ZIP member: '+p)
 total+=i.file_size
 if total>536870912: raise ValueError('expanded ZIP limit exceeded: '+p)
if sum(not i.is_dir() for i in entries)>10000: raise ValueError('too many ZIP files')
dest.mkdir(parents=True,exist_ok=False)
for i in entries:
 p=dest/i.filename
 if i.is_dir(): p.mkdir(parents=True,exist_ok=True)
 else:
  p.parent.mkdir(parents=True,exist_ok=True)
  with z.open(i) as src,p.open('xb') as dst:
   count=0
   while True:
    b=src.read(1048576)
    if not b: break
    count+=len(b)
    if count>i.file_size: raise ValueError('ZIP size mismatch: '+i.filename)
    dst.write(b)
`, zip, destination], { stdio: 'pipe', timeout: 120000 });
  return destination;
}
function toolProfile(dependencies = {}) {
  return { preparation: 'offline-html.v1', preparer_sha256: sha256(fs.readFileSync(path.join(__dirname, 'design_prepare.cjs'))), frame_protocol_sha256: sha256(fs.readFileSync(path.join(__dirname, 'design_frame.cjs'))), recorder_sha256: sha256(fs.readFileSync(path.join(__dirname, 'design_record.cjs'))), esbuild: require('esbuild/package.json').version, playwright: require('playwright/package.json').version, dependencies };
}
function profileIdentity(profile) {
  const result = structuredClone(profile);
  // Cache locations are host-local; identical dependency bytes retain identity
  // when an editing copy moves between execution hosts.
  for (const asset of Object.values(result.dependencies?.assets || {})) delete asset.path;
  return result;
}
function inputIdentity(drop, profile) {
  return sha256(canonical({ files: [...drop.files].sort((a, b) => a.path.localeCompare(b.path, 'en')), views: drop.views, flows: drop.flows, designs: drop.designs, profile: profileIdentity(profile), provenance: { title: drop.title, source_kind: drop.source_kind, source_id: drop.source_id, source_url: drop.source_url, source_revision: drop.source_revision, complete: drop.complete, missing_paths: drop.missing_paths } }));
}
function approvalState(drop, view) {
  return sha256(canonical({ files: drop.files, entry: view.entry, viewport: viewport(view.viewport), variant: view.variant || null, screen: view.screen || null }));
}
// The prepared page is the complete input of a capture, so its bytes plus the
// browser, recorder, launch arguments and Playwright identify the picture.
function captureKey(profile, view, preparedSha256) {
  return sha256(canonical({ prepared: preparedSha256, viewport: viewport(view.viewport), ready_selector: view.ready_selector || 'body', browser_sha256: profile.capture?.browser_sha256, recorder_sha256: profile.recorder_sha256, launch_sha256: profile.capture?.launch_sha256, playwright: profile.playwright }));
}
function importDrop({ drop: dropPath, staging, dependencies = {}, library }) {
  const stageRoot = path.resolve(staging || path.join(os.tmpdir(), 'design-library-staging'));
  fs.mkdirSync(stageRoot, { recursive: true });
  const sourceRoot = dropPath.endsWith('.zip') ? extractZip(dropPath, path.join(stageRoot, 'unzip-' + crypto.randomUUID())) : path.resolve(dropPath);
  const descriptor = readJson(contained(sourceRoot, 'drop.json'));
  const payload = contained(sourceRoot, 'payload');
  const actual = inventory(payload); validateDrop(descriptor, actual);
  const profile = toolProfile(dependencies), input_id = inputIdentity(descriptor, profile);
  const dir = fs.mkdtempSync(path.join(stageRoot, `${descriptor.project_id}-`));
  fs.mkdirSync(path.join(dir, 'source'));
  for (const f of actual) {
    const dest = path.join(dir, 'source', f.path); fs.mkdirSync(path.dirname(dest), { recursive: true });
    fs.copyFileSync(contained(payload, f.path), dest, fs.constants.COPYFILE_EXCL);
    fs.chmodSync(dest, 0o444);
  }
  const manifest = { schema: 'design-library.v1', project_id: descriptor.project_id, title: descriptor.title, input_id, source_revision: descriptor.source_revision, provenance: descriptor, profile, imported_at: new Date().toISOString(), complete: descriptor.complete, missing_paths: descriptor.missing_paths, views: structuredClone(descriptor.views), flows: structuredClone(descriptor.flows), state: 'imported' };
  const previous = library ? createLibraryReader(library).selected(descriptor.project_id).manifest : null;
  manifest.approval_refs = [];
  for (const view of manifest.views) {
    const old = previous?.views.find(v => v.id === view.id || v.entry === view.entry);
    if (old?.approval_ref && old.approval_ref === view.approval_ref && approvalState(previous.provenance, old) !== approvalState(descriptor, view)) {
      view.approval_stale_ref = view.approval_ref; view.approval_ref = null;
    }
    if (view.approval_ref) manifest.approval_refs.push({ view_id: view.id, reference: view.approval_ref, source_state_sha256: approvalState(descriptor, view) });
  }
  atomicJson(path.join(dir, 'manifest.json'), manifest);
  return { dir, input_id, manifest };
}
function revisionIdentity(manifest) {
  const { revision_id, imported_at, generated_at, ...content } = manifest;
  // Bindings name the identity containing them, so their self-reference alone
  // is excluded. The tool/browser/flow/viewport hashes remain part of identity.
  const clone = structuredClone(content);
  clone.profile = profileIdentity(clone.profile);
  for (const item of [...clone.views, ...clone.flows]) if (item.generated) delete item.generated.revision_id;
  return sha256(canonical(clone));
}
// Board change dates travel with the revision, so pruning ancestors cannot move
// them. A selected revision recorded before this field existed supplies its
// dates the legacy way, from whichever ancestors are still retained.
function designChanges(m, selected, library) {
  const previous = selected?.manifest;
  const before = previous ? designStates(selected) : new Map();
  let legacy;
  return Object.fromEntries([...designStates({ manifest: m })].map(([id, { fingerprint }]) => {
    const old = previous?.design_changes?.[id];
    let changed_at = m.imported_at;
    if (previous && (old?.fingerprint ?? before.get(id)?.fingerprint) === fingerprint) {
      legacy ??= old ? null : new Map(catalogDesigns(library, m.project_id, selected, createLibraryReader(library).history(m.project_id).retained).map(design => [design.id, design.changed_at]));
      changed_at = old?.changed_at ?? legacy?.get(id) ?? changed_at;
    }
    return [id, { fingerprint, changed_at }];
  }));
}
function finalize(dir, { selected, library } = {}) {
  const file = path.join(dir, 'manifest.json'), m = readJson(file);
  if (m.state === 'recording') fail('recording did not finish; record it again');
  m.files = inventory(dir).filter(f => f.path !== 'manifest.json');
  m.state = m.complete ? 'verified' : 'incomplete';
  // Only a publish records dates; a re-record into a derivative must not inherit them.
  if (library) m.design_changes = designChanges(m, selected, path.resolve(library)); else delete m.design_changes;
  m.revision_id = revisionIdentity(m);
  for (const item of [...m.views, ...m.flows]) if (item.generated) item.generated.revision_id = m.revision_id;
  atomicJson(file, m); verifyRevision(dir, m.revision_id); return m;
}
function verifyRevision(dir, expectedId) {
  const m = readJson(contained(dir, 'manifest.json'));
  if (!['design-library.v1', 'design-library.v2'].includes(m.schema) || !HASH.test(m.revision_id) || (expectedId && expectedId !== m.revision_id) || revisionIdentity(m) !== m.revision_id) fail('invalid revision identity');
  assertId(m.project_id);
  if (!Array.isArray(m.files) || m.files.length > LIMITS.files) fail('invalid manifest inventory');
  const listed = new Set();
  for (const f of m.files) {
    safePath(f.path);
    if (listed.has(f.path.toLowerCase())) fail('duplicate manifest path', f.path); listed.add(f.path.toLowerCase());
    if (!Number.isSafeInteger(f.size) || f.size < 0 || f.size > LIMITS.file) fail('invalid file size', f.path);
  }
  documents.validate(m, LIMITS);
  for (const f of m.files) {
    const file = contained(dir, f.path), stat = fs.statSync(file);
    if (!stat.isFile() || stat.size !== f.size || hashFile(file) !== f.sha256) fail('revision hash/size mismatch', f.path);
  }
  const actual = inventory(dir, { hashes: false, ignoreTransfers: true }).filter(f => f.path !== 'manifest.json');
  if (actual.length !== m.files.length) fail('revision contains unlisted files');
  for (const rel of Object.keys(m.documents || {})) {
    documents.readDocument(m, rel, file => fs.readFileSync(contained(dir, file)));
  }
  validateDrop(m.provenance, m.files.filter(f => f.path.startsWith('source/')).map(f => ({ ...f, path: f.path.slice(7) })));
  if (m.input_id !== inputIdentity(m.provenance, m.profile)) fail('stale input identity');
  const has = rel => m.files.some(f => f.path === rel);
  function generated(item, size) {
    const g = item.generated;
    if (!g) return;
    if (g.revision_id !== m.revision_id || g.input_id !== m.input_id || g.preparation_hash !== sha256(canonical(profileIdentity(m.profile))) || g.viewport_hash !== sha256(canonical(viewport(size))) || g.flow_hash !== sha256(canonical(item.steps || [])) || m.profile.capture && g.browser_hash !== m.profile.capture.browser_sha256) fail('stale generated binding', item.id);
  }
  const digests = documents.digests(m);
  for (const view of m.views) {
    if (view.generated?.capture_key !== undefined && view.generated.capture_key !== (view.prepared && captureKey(m.profile, view, digests.get(view.prepared)))) fail('stale capture key', view.id);
    if (view.approval_ref && !m.approval_refs?.some(a => a.view_id === view.id && a.reference === view.approval_ref && a.source_state_sha256 === approvalState(m.provenance, view))) fail('stale approval evidence binding', view.id);
    if (!view.compatibility || !['offline-interactive', 'offline-with-mocks/limitations', 'screenshot/video-only', 'incomplete'].includes(view.compatibility.status)) fail('missing compatibility', view.id);
    if (!view.compatibility.reason) fail('compatibility reason required', view.id);
    if (view.prepared && (!has(view.prepared) || !view.prepared.startsWith('prepared/'))) fail('prepared file missing', view.id);
    if (view.prepared_content_sha256 !== undefined && (!view.prepared || !HASH.test(view.prepared_content_sha256))) fail('invalid prepared content digest', view.id);
    if (!view.screenshots?.length && view.compatibility.status !== 'incomplete') fail('screenshot required', view.id);
    for (const shot of view.screenshots || []) if (!has(shot.path)) fail('screenshot missing', view.id);
    if (view.thumbnail !== undefined) {
      const thumb = view.thumbnail, size = thumbnailSize(view.viewport);
      if (!thumb || typeof thumb.path !== 'string' || !/^thumbnails\/[^/]+\.webp$/.test(thumb.path) || !has(thumb.path)) fail('thumbnail missing', view.id);
      if (Object.keys(thumb).length !== 3 || thumb.width !== size.width || thumb.height !== size.height) fail('thumbnail outside the size rule', view.id);
      if ((view.screenshots || []).some(shot => shot.path === thumb.path)) fail('thumbnail listed as a screenshot', view.id);
    } else if (m.profile.thumbnail && path.extname(view.screenshots?.[0]?.path || '').toLowerCase() === '.png') fail('thumbnail required', view.id);
    generated(view, view.viewport);
  }
  for (const flow of m.flows) {
    // A failed recording keeps no media; like a screen, it has to say why.
    if (flow.compatibility?.status === 'incomplete') {
      if (!flow.compatibility.reason) fail('compatibility reason required', flow.id);
      if (!flow.video && !flow.recording && !flow.screenshots && !flow.generated) continue;
    }
    if (!flow.video || !has(flow.video) || !flow.recording || !has(flow.recording) || !flow.screenshots?.length || !flow.generated || flow.generated.revision_id !== m.revision_id) fail('flow capture missing/stale', flow.id);
    for (const shot of flow.screenshots) if (!has(shot.path)) fail('flow screenshot missing', flow.id);
    generated(flow, flow.viewport || m.views.find(v => v.entry === flow.entry)?.viewport);
  }
  return m;
}
// A complete revision with a blank screen or a failed flow must not be selected.
// Verification does not apply this, so revisions that hold one stay readable.
function refuseIncompleteViews(m) {
  const view = m.complete && m.views.find(v => v.compatibility?.status === 'incomplete');
  if (view) fail(`view ${view.id} is incomplete: ${view.compatibility.reason}`);
}
function refuseIncomplete(m) {
  refuseIncompleteViews(m);
  const flow = m.complete && m.flows.find(f => f.compatibility?.status === 'incomplete');
  if (flow) fail(`flow ${flow.id} is incomplete: ${flow.compatibility.reason}`);
}
function publishRevision({ dir, library }) {
  const m = verifyRevision(dir);
  if (require('./design_styles.cjs').projectStyles(m.project_id)) fail('Use await publishCheckedRevision for project styles', m.project_id);
  return installRevision(dir, library, m);
}

// Both direct writers and the CLI check the finalized bytes against the current
// selection. Keep the install private so a checked flag cannot be reused.
async function publishCheckedRevision({ dir, library }, check, onChecked) {
  const m = verifyRevision(dir);
  const pointer = path.join(library, 'projects', m.project_id, 'current.json');
  const currentId = () => fs.existsSync(pointer) ? readJson(pointer).revision_id : undefined;
  // A stable pointer may name a revision still arriving on this machine.
  const before = currentId();
  const selected = createLibraryReader(library).selected(m.project_id);
  const parity = await require('./design_parity.cjs').checkRevision({ dir, manifest: m }, selected, check);
  onChecked?.();
  if (currentId() !== before) fail('selection changed during publish', m.project_id);
  return { ...installRevision(dir, library, m, selected), parity };
}

// APFS clones have independent inodes. Hard links would let an edit damage
// retained history. Node's copyFile clone flag is unsupported on this host.
function cloneUnchanged(dir, temp, m, selected, options) {
  const previous = new Map(selected.manifest.files.map(f => [f.path, f.sha256]));
  const unchanged = new Set(m.files.filter(f => previous.get(f.path) === f.sha256).map(f => f.path));
  const groups = new Map();
  fs.cpSync(dir, temp, { ...options, filter(src, dest) {
    const rel = path.relative(dir, src);
    if (!unchanged.has(rel)) return true;
    const folder = path.dirname(dest);
    if (!groups.has(folder)) groups.set(folder, []);
    groups.get(folder).push(rel);
    return false;
  } });
  // Group copies by destination and bound the argument list.
  for (const [folder, files] of groups) {
    for (let i = 0; i < files.length; i += 32) {
      const sources = files.slice(i, i + 32).map(rel => contained(selected.dir, rel));
      execFileSync('/bin/cp', ['-c', ...sources, folder], { stdio: 'pipe' });
    }
  }
  for (const rel of unchanged) {
    fs.chmodSync(path.join(temp, rel), fs.statSync(path.join(dir, rel)).mode & 0o777);
  }
}

function installRevision(dir, library, m, selected) {
  const root = path.resolve(library);
  refuseIncomplete(m);
  if (dir === root || dir.startsWith(root + path.sep)) fail('build staging must be outside sync library');
  fs.mkdirSync(root, { recursive: true });
  let project = fs.realpathSync(root);
  for (const part of ['projects', m.project_id, 'revisions']) {
    project = path.join(project, part);
    if (fs.existsSync(project)) { if (fs.lstatSync(project).isSymbolicLink() || !fs.statSync(project).isDirectory()) fail('unsafe publication directory'); }
    else fs.mkdirSync(project);
  }
  project = path.dirname(project);
  const destination = path.join(project, 'revisions', m.revision_id);
  if (fs.existsSync(destination)) verifyRevision(destination, m.revision_id);
  else {
    const temp = path.join(project, 'revisions', '.tmp-' + crypto.randomUUID());
    const source = process.platform === 'darwin' ? selected ?? createLibraryReader(root).selected(m.project_id) : null;
    const options = { recursive: true, dereference: false, errorOnExist: true, force: false };
    let cloned = false;
    if (source?.sync === 'verified') {
      try {
        cloneUnchanged(dir, temp, m, source, options);
        verifyRevision(temp, m.revision_id);
        cloned = true;
      } catch {
        // The old revision may disappear or change during sync. Retry from staging.
        fs.rmSync(temp, { recursive: true, force: true });
      }
    }
    if (!cloned) {
      fs.cpSync(dir, temp, options);
      verifyRevision(temp, m.revision_id);
    }
    fs.renameSync(temp, destination);
  }
  // Incomplete revisions are retained/indexed drafts and never select current.
  if (!m.complete) return { revision_id: m.revision_id, current: false, incomplete: true };
  const pointer = path.join(project, 'current.json');
  if (fs.existsSync(pointer)) {
    const old = readJson(pointer);
    if (old.revision_id === m.revision_id) return { revision_id: m.revision_id, current: true, reused: true };
    atomicJson(path.join(project, 'history', `${Date.now()}-${crypto.randomUUID()}.json`), old);
  }
  atomicJson(pointer, { schema: 'design-current.v1', project_id: m.project_id, revision_id: m.revision_id });
  return { revision_id: m.revision_id, current: true };
}
function rollback({ library, project, revision }) {
  assertId(project); if (!HASH.test(revision)) fail('invalid revision');
  if (!fs.existsSync(path.join(library, 'projects', project, 'revisions', revision))) fail(`revision ${revision} is not retained for project ${project}; it may have been pruned`);
  const dir = contained(library, `projects/${project}/revisions/${revision}`), m = verifyRevision(dir, revision);
  if (!m.complete) fail('cannot select incomplete revision');
  refuseIncomplete(m);
  const pointer = path.join(library, 'projects', project, 'current.json');
  if (fs.existsSync(pointer)) atomicJson(path.join(library, 'projects', project, 'history', `${Date.now()}-${crypto.randomUUID()}.json`), readJson(pointer));
  atomicJson(pointer, { schema: 'design-current.v1', project_id: project, revision_id: revision });
  return { revision_id: revision, current: true };
}

function designStates(record) {
  if (record.designStates) return record.designStates;
  const { manifest } = record;
  const files = documents.digests(manifest);
  const viewStates = new Map(manifest.views.map(view => [view.id, {
    title: view.title,
    viewport: viewport(view.viewport),
    variant: view.variant ?? '',
    source: files.get('source/' + view.entry),
    prepared: view.prepared_content_sha256 ?? files.get(view.prepared),
    stills: view.prepared ? undefined : (view.screenshots ?? []).map(shot => files.get(shot.path)),
  }]));
  const designs = resolveDesigns({ ...manifest, designs: manifest.provenance.designs });
  record.designStates = new Map(designs.map(design => [
    design.id, {
      design,
      fingerprint: sha256(canonical({
        design,
        screens: design.nodes.filter(node => node.type === 'screen').map(node => viewStates.get(node.view)),
      })),
    },
  ]));
  return record.designStates;
}

// A board and an explicit screen target use the same recorded view selection.
function designLinkPreview(record, designId, viewId) {
  const design = designStates(record).get(designId)?.design;
  if (!design) fail('Design board was not found');
  const screen = design.nodes.find(node => node.type === 'screen' && (viewId === undefined || node.view === viewId));
  if (!screen) fail(viewId === undefined ? 'Design board has no screen' : 'Design screen was not found on this board');
  const view = record.manifest.views.find(item => item.id === screen.view);
  const shot = view?.screenshots?.find(item => path.extname(item.path) === '.png');
  const file = record.manifest.files.find(item => item.path === shot?.path);
  if (!file) fail('Design screen has no recorded PNG');
  return { design, view, file };
}

// Every screen of a board, or the named ones in the given order, from the one record:
// `{ design, screens: [{ node, view, file }] }`. Without names, prototypes are left out.
function designBoardScreens(record, designId, viewIds) {
  const design = designStates(record).get(designId)?.design;
  if (!design) fail('Design board was not found');
  const nodes = design.nodes.filter(node => node.type === 'screen');
  const views = new Map(record.manifest.views.map(view => [view.id, view]));
  const chosen = viewIds
    ? viewIds.map(id => nodes.find(node => node.view === id) ?? fail('Design screen was not found on this board'))
    : nodes.filter(node => views.get(node.view)?.variant !== 'prototype');
  if (!chosen.length) fail('Design board has no screen');
  return {
    design,
    total: chosen.length,
    screens: chosen.map(node => {
      const view = views.get(node.view);
      const shot = view?.screenshots?.find(item => path.extname(item.path) === '.png');
      const file = record.manifest.files.find(item => item.path === shot?.path);
      if (!file) fail('Design screen has no recorded PNG');
      return { node, view, file };
    }),
  };
}

function historyEntries(library, project) {
  const relative = `projects/${project}/history`;
  let entries;
  try { entries = fs.readdirSync(contained(library, relative)); } catch { return []; }
  return entries.map(name => ({ name, match: /^(\d+)-[a-f0-9-]{36}\.json$/.exec(name) }))
    .filter(entry => entry.match)
    .sort((a, b) => Number(a.match[1]) - Number(b.match[1]) || a.name.localeCompare(b.name, 'en'))
    .map(({ name, match }) => {
      const end = Number(match[1]);
      try {
        const pointer = readJson(contained(library, `${relative}/${name}`), 4096);
        if (pointer.schema === 'design-current.v1' && pointer.project_id === project && HASH.test(pointer.revision_id)) return { id: pointer.revision_id, end };
      } catch { /* A partial or unreadable preimage breaks the known lineage. */ }
      return { id: null, end };
    });
}

function selectionHistory(library, project) {
  return historyEntries(library, project).map(entry => entry.id);
}

function catalogDesigns(library, project, current, retained) {
  if (!current.manifest) return [];
  const currentId = current.manifest.revision_id;
  let ancestors;
  const loaded = retained.get(currentId) ?? current;
  return [...designStates(loaded).values()].map(({ design, fingerprint }) => {
    const recorded = current.manifest.design_changes?.[design.id]?.changed_at;
    if (recorded) return { ...design, changed_at: recorded };
    // Legacy revisions derive each date from the retained ancestors.
    // A rollback reselects an old revision and restores its original change date.
    if (!ancestors) {
      const lineage = selectionHistory(library, project);
      lineage.push(currentId);
      ancestors = lineage.slice(0, lineage.indexOf(currentId)).reverse();
    }
    let changed_at = current.manifest.imported_at;
    for (const revisionId of ancestors) {
      const revision = retained.get(revisionId);
      if (!revision || designStates(revision).get(design.id)?.fingerprint !== fingerprint) break;
      changed_at = revision.manifest.imported_at;
    }
    return { ...design, changed_at };
  });
}

// A per-process last VERIFIED selection survives a partial Syncthing update.
// No optimistic pointer is exposed while the selected revision is incomplete.
function createLibraryReader(library) {
  const previous = new Map();
  const verified = new Map();
  function revision(project, id) {
    assertId(project); if (!HASH.test(id)) fail('invalid revision');
    const dir = contained(library, `projects/${project}/revisions/${id}`);
    const snapshot = revisionSnapshot(dir), key = project + '/' + id;
    const cached = verified.get(key);
    if (cached?.signature === snapshot.signature) return cached;
    const manifest = verifyRevision(dir, id);
    if (manifest.project_id !== project) fail('project mismatch');
    if (revisionSnapshot(dir).signature !== snapshot.signature) fail('revision changed during verification');
    const value = { dir, manifest, ...snapshot }; verified.set(key, value); return value;
  }
  function selected(project) {
    let error;
    try {
      const p = readJson(contained(library, `projects/${assertId(project)}/current.json`));
      if (p.schema !== 'design-current.v1' || p.project_id !== project) fail('invalid current pointer');
      const value = revision(project, p.revision_id);
      if (!value.manifest.complete) fail('incomplete selection');
      previous.set(project, p.revision_id); return { ...value, sync: 'verified' };
    } catch (e) { error = e.message; }
    const old = previous.get(project);
    if (old) { try { return { ...revision(project, old), sync: 'pending', error }; } catch {} }
    return { manifest: null, sync: 'pending', error };
  }
  function history(project) {
    const revisions = [], retained = new Map(); let conflicts = false;
    try {
      for (const id of fs.readdirSync(contained(library, `projects/${project}/revisions`)).sort()) {
        if (id.includes('sync-conflict')) conflicts = true;
        if (!HASH.test(id)) continue;
        try {
          const r = revision(project, id);
          retained.set(id, r);
          revisions.push({ revision_id: id, source_revision: r.manifest.source_revision, complete: r.manifest.complete, imported_at: r.manifest.imported_at });
        } catch { /* transfer still in progress */ }
      }
      conflicts ||= nestedConflict(contained(library, `projects/${project}`));
    } catch {}
    return { revisions, retained, conflicts };
  }
  function catalog() {
    if (!library || !fs.existsSync(path.join(library, 'projects'))) return { schema: 'design-catalog.v1', authority: 'Claude Design', projects: [] };
    const projects = [];
    for (const project of fs.readdirSync(path.join(library, 'projects')).sort().filter(p => ID.test(p))) {
      const current = selected(project), { revisions, retained, conflicts } = history(project);
      projects.push({ id: project, title: current.manifest?.title || project, sync: conflicts ? 'conflict' : current.sync, revisions, revision_id: current.manifest?.revision_id || null, manifest: current.manifest, designs: catalogDesigns(library, project, current, retained) });
    }
    return { schema: 'design-catalog.v1', authority: 'Claude Design', projects };
  }
  return { selected, revision, history, catalog };
}

// An editable drop from the selected revision. Pinned dependency bytes are not
// stored in a revision, so each cached asset must still be on this host.
function exportDrop({ library, project, out }) {
  const root = path.resolve(library), target = path.resolve(out);
  const record = createLibraryReader(root).selected(assertId(project));
  if (!record.manifest || record.sync !== 'verified') fail(`no verified selected revision for ${project}`);
  if (fs.existsSync(target)) fail('output already exists', target);
  if (target.startsWith(root + path.sep)) fail('an editing copy must be outside the library', target);
  const m = record.manifest, dependencies = structuredClone(m.profile.dependencies || {});
  for (const [url, asset] of Object.entries(dependencies.assets || {})) {
    let bytes;
    try { bytes = fs.readFileSync(asset.path); } catch { fail('pinned dependency cache is missing on this host', url); }
    if (sha256(bytes) !== asset.sha256) fail('pinned dependency cache no longer matches the recorded SHA-256', url);
  }
  fs.mkdirSync(path.dirname(target), { recursive: true });
  const stage = target + '.tmp-' + crypto.randomUUID();
  try {
    fs.mkdirSync(stage);
    atomicJson(path.join(stage, 'drop.json'), m.provenance);
    atomicJson(path.join(stage, 'dependencies.json'), dependencies);
    for (const f of m.files.filter(f => f.path.startsWith('source/'))) {
      const dest = path.join(stage, 'payload', f.path.slice(7));
      fs.mkdirSync(path.dirname(dest), { recursive: true });
      fs.copyFileSync(contained(record.dir, f.path), dest, fs.constants.COPYFILE_EXCL);
      fs.chmodSync(dest, 0o644);
    }
    fs.mkdirSync(path.join(stage, 'payload'), { recursive: true });
    fs.renameSync(stage, target);
  } catch (error) { fs.rmSync(stage, { recursive: true, force: true }); throw error; }
  return { out: target, project_id: project, revision_id: m.revision_id, files: m.provenance.files.length, assets: Object.keys(dependencies.assets || {}).length, adapters: (dependencies.adapters || []).length };
}
function reindexDrop(drop) {
  const root = path.resolve(drop), file = contained(root, 'drop.json'), descriptor = readJson(file);
  descriptor.files = inventory(contained(root, 'payload'));
  atomicJson(file, descriptor);
  return descriptor.files.length;
}

function pruneProject({ library, project, keep = 3, apply = false, readQuestions, snapshot }) {
  assertId(project);
  if (keep !== 'all' && (!Number.isInteger(keep) || keep < 2)) fail('keep must be a whole number of at least 2 or all');
  const lowered = keep === 'all' || keep > 3;
  const root = path.resolve(library), reader = createLibraryReader(root);
  if (!fs.existsSync(path.join(root, 'projects', project))) fail(`unknown project ${project}`);
  snapshot ??= reviewSnapshot(readQuestions);
  const result = { project_id: project, applied: false };
  if (lowered) result.keep_lowered = true;
  if (snapshot.refused) return { ...result, refused: snapshot.refused, remove: [], bytes: 0 };
  const current = reader.selected(project);
  if (!current.manifest || current.sync !== 'verified') fail('the selected revision is not verified; refusing to prune');
  if (!current.manifest.design_changes) fail('the selected revision has no recorded board change dates; publish with this tool before pruning');
  const { retained, conflicts } = reader.history(project);
  if (conflicts) fail('the project has a sync conflict; resolve it before pruning');
  const entries = historyEntries(root, project);
  entries.push({ id: current.manifest.revision_id });
  const order = entries.map(({ id }, i) => ({ id, start: i ? entries[i - 1].end : -Infinity }));
  const available = new Set([...retained].filter(([, r]) => r.manifest.complete).map(([id]) => id));
  if (!available.has(current.manifest.revision_id)) fail('selected revision missing from inventory');
  const plan = retentionPlan({ project, order, available, snapshot, keep: lowered ? 3 : keep });
  const remove = plan.remove.map(revision_id => {
    const dir = retained.get(revision_id).dir;
    return { revision_id, dir, bytes: inventory(dir, { hashes: false }).reduce((sum, f) => sum + f.size, 0) };
  });
  Object.assign(result, plan, {
    remove: remove.map(({ revision_id, bytes }) => ({ revision_id, bytes, reason: 'outside history and active reviews' })),
    bytes: remove.reduce((sum, r) => sum + r.bytes, 0),
  });
  if (!apply || !remove.length) return result;
  const selected = reader.selected(project);
  if (selected.sync !== 'verified' || selected.manifest.revision_id !== current.manifest.revision_id) fail('selection changed during prune');
  // A rename keeps a half-deleted revision from ever looking like a library member.
  const holding = path.join(path.dirname(root), '.design-library-pruned');
  fs.mkdirSync(holding, { recursive: true });
  for (const { revision_id, dir } of remove) {
    const held = path.join(holding, `${project}-${revision_id}-${Date.now()}`);
    fs.renameSync(dir, held);
    fs.rmSync(held, { recursive: true, force: true });
  }
  return { ...result, applied: true };
}
module.exports = { captureKey, exportDrop, reindexDrop, pruneProject, ID, HASH, LIMITS, sha256, canonical, safePath, assertId, contained, readJson, atomicJson, transferArtifact, hashFile, fileState, inventory, validateDrop, resolveDesigns, boardWarnings, extractZip, toolProfile, profileIdentity, inputIdentity, approvalState, importDrop, revisionIdentity, finalize, verifyRevision, refuseIncompleteViews, refuseIncomplete, publishRevision, publishCheckedRevision, rollback, createLibraryReader, designLinkPreview, designBoardScreens, viewport, thumbnailSize, revisionSnapshot, nestedConflict, catalogDesigns, selectionHistory };
