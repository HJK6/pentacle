'use strict';

const crypto = require('node:crypto');

const sha256 = value => crypto.createHash('sha256').update(value).digest('hex');
const shared = digest => 'prepared/shared/' + digest + '.b64';
const digestPattern = /^[a-f0-9]{64}$/;
const minBytes = 4096;
const pagePaths = m => new Set(m.views.map(view => view.prepared).filter(Boolean));

// Preflight the whole logical inventory before expanding the first page. The
// caller also checks the stored inventory against the files on disk.
function validate(m, limits) {
  if (m.schema === 'design-library.v1' && m.documents === undefined) return;
  if (m.schema !== 'design-library.v2' || !m.documents || typeof m.documents !== 'object' ||
      Array.isArray(m.documents) || !Object.keys(m.documents).length) throw new Error('invalid prepared documents');
  if (m.profile?.storage !== 'shared-data.v1') throw new Error('invalid compact storage profile');
  // Each compact page is one view's, so expanding every view stays within the budget below.
  const owners = m.views.map(view => view.prepared).filter(Boolean);
  if (owners.length !== new Set(owners).size) throw new Error('prepared page shared by several views');
  const files = new Map(m.files.map(f => [f.path, f])), pages = pagePaths(m), referenced = new Set();
  if (Object.keys(m.documents).some(rel => !pages.has(rel)) || m.flows.some(flow => flow.prepared)) throw new Error('unknown prepared document');
  // Capture failure can leave a plain file without a routable view.
  // Count it toward the budget without admitting it as a shared document.
  for (const rel of files.keys()) if (/^prepared\/[^/]+\.html$/.test(rel)) pages.add(rel);
  let total = 0;
  for (const rel of pages) {
    const page = files.get(rel);
    if (!page || !/^prepared\/[^/]+\.html$/.test(rel)) throw new Error('invalid prepared path');
    let size = page.size, last = 0;
    const doc = m.documents[rel];
    if (doc !== undefined) {
      if (!doc || typeof doc.sha256 !== 'string' || !digestPattern.test(doc.sha256) ||
          !Array.isArray(doc.parts) || !doc.parts.length) throw new Error('invalid prepared document');
      for (const part of doc.parts) {
        if (!Array.isArray(part) || part.length !== 2) throw new Error('invalid prepared insertion');
        const [offset, digest] = part;
        if (!Number.isSafeInteger(offset) || offset < last || offset > page.size ||
            typeof digest !== 'string' || !digestPattern.test(digest)) throw new Error('invalid prepared insertion');
        const blob = files.get(shared(digest));
        if (!blob || blob.sha256 !== digest || blob.size < minBytes) throw new Error('invalid prepared component');
        referenced.add(blob.path);
        size += blob.size;
        last = offset;
      }
    }
    if (size > limits.prepared || (total += size) > limits.total) throw new Error('prepared size limit exceeded');
  }
  for (const file of m.files) {
    if (file.path.startsWith('prepared/') && !pages.has(file.path) && !referenced.has(file.path)) throw new Error('unreferenced prepared file');
  }
}

function digests(m) {
  const hashes = new Map((m.files || []).map(f => [f.path, f.sha256]));
  for (const [rel, doc] of Object.entries(m.documents || {})) hashes.set(rel, doc.sha256);
  return hashes;
}

// Only for a validated manifest. On the server read() opens every component
// through the live reader's file-state check, including on cache hits.
function readDocument(m, rel, read) {
  const page = read(rel), doc = m.documents?.[rel];
  if (!doc) return page;
  const chunks = [];
  let from = 0;
  for (const [offset, digest] of doc.parts) {
    chunks.push(page.subarray(from, offset), read(shared(digest)));
    from = offset;
  }
  chunks.push(page.subarray(from));
  const data = Buffer.concat(chunks);
  if (sha256(data) !== doc.sha256) throw new Error('prepared document hash mismatch');
  return data;
}

module.exports = { sha256, validate, digests, readDocument };
