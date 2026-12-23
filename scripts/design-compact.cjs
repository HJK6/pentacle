'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { LIMITS, atomicJson, contained, inventory, readJson, sha256 } = require('../lib/design_library.cjs');

const storage = 'shared-data.v1';

// Scan only full pages, never source files or captures. Keep byte ranges, not
// payloads, between passes. Latin-1 gives one string index per original byte.
function sharedPages(dir, manifest) {
  const pages = new Map(), seen = new Set(), repeated = new Set();
  // A revision with no prepared page may have no prepared folder; any listed page must be there.
  const listed = manifest.views.some(v => v.prepared) || (manifest.files || []).some(f => f.path.startsWith('prepared/'));
  if (!listed && !fs.existsSync(path.join(dir, 'prepared'))) return pages;
  const prepared = contained(dir, 'prepared');
  // Bound the logical HTML independently of source and final physical bytes.
  // This also counts plain files left without a view after a failed capture.
  for (const file of inventory(prepared, { hashes: false })) {
    if (file.size > LIMITS.prepared) throw new Error('prepared size limit exceeded');
  }
  for (const rel of new Set(manifest.views.map(v => v.prepared).filter(Boolean))) {
    const html = fs.readFileSync(contained(dir, rel), 'latin1');
    const ranges = [];
    const data = /data:(?:[a-z0-9!#$&^_.+-]+\/[a-z0-9!#$&^_.+-]+)?;base64,([a-z0-9+/]+={0,2})/gi;
    for (const match of html.matchAll(data)) {
      const payload = match[1];
      if (payload.length < 4096) continue;
      const digest = sha256(payload), end = match.index + match[0].length;
      if (seen.has(digest)) repeated.add(digest);
      seen.add(digest);
      ranges.push({ start: end - payload.length, end, digest });
    }
    if (ranges.length) pages.set(rel, ranges);
  }
  for (const [rel, ranges] of pages) {
    const shared = ranges.filter(range => repeated.has(range.digest));
    if (shared.length) pages.set(rel, shared);
    else pages.delete(rel);
  }
  return pages;
}

// Only the publish staging directory is writable. The recorder and thumbnailer
// have finished, and finalize will inventory and verify the transformed bytes.
function compact(dir) {
  const file = path.join(dir, 'manifest.json'), m = readJson(file);
  if (m.revision_id || m.state !== 'recorded' || m.profile.storage !== storage) throw new Error('expected a recorded compact input');
  const pages = sharedPages(dir, m);
  if (!pages.size) return;
  fs.mkdirSync(path.join(dir, 'prepared/shared'));
  const written = new Set();
  m.schema = 'design-library.v2';
  m.documents = {};
  for (const [rel, ranges] of pages) {
    const filename = contained(dir, rel), html = fs.readFileSync(filename);
    const parts = [], chunks = [];
    let from = 0, offset = 0;
    for (const { start, end, digest } of ranges) {
      if (!written.has(digest)) {
        fs.writeFileSync(path.join(dir, 'prepared/shared', digest + '.b64'), html.subarray(start, end), { flag: 'wx' });
        written.add(digest);
      }
      chunks.push(html.subarray(from, start));
      offset += start - from;
      parts.push([offset, digest]);
      from = end;
    }
    chunks.push(html.subarray(from));
    fs.writeFileSync(filename, Buffer.concat(chunks));
    m.documents[rel] = { sha256: sha256(html), parts };
  }
  atomicJson(file, m);
}

function canReuse({ dir, manifest }, requested) {
  if (manifest.profile.storage !== requested) return false;
  if (!requested) return manifest.schema === 'design-library.v1';
  // A marked v1 is a no-op compact run only if nothing can be shared.
  return manifest.schema === 'design-library.v2' || !sharedPages(dir, manifest).size;
}

module.exports = { storage, canReuse, compact };
