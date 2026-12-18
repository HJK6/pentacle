'use strict';

// Deterministic web build identity for the update-available refresh icon
// (spec_pentacle__web_update_available_refresh_icon_2026_09).
//
// At startup the host FREEZES the served dist into memory and derives ONE
// SHA256 build id from a sorted manifest of the exact served HTML and its
// served bundle/style assets. Serving from the frozen snapshot guarantees the
// running host always returns exactly the bytes its build id was computed over,
// so concurrent requests can never mix an old page with a new id (or vice
// versa) even if the on-disk dist is replaced before the host is restarted.
// Because build:web emits stable (non-fingerprinted) filenames, a rebuild from
// identical source yields byte-identical files and therefore an identical id —
// a restart with unchanged assets never nags.

const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');

// The bytes that define the build identity: the served page plus its bundle and
// style assets. Source maps, fonts and icons are deliberately excluded so their
// incidental churn cannot force a spurious "update available".
function isManifestFile(rel) {
  const lower = rel.toLowerCase();
  return lower.endsWith('.html') || lower.endsWith('.js') || lower.endsWith('.css');
}

function walk(dir, base = dir, out = []) {
  let entries;
  try {
    entries = fs.readdirSync(dir, { withFileTypes: true });
  } catch {
    return out;
  }
  for (const entry of entries.sort((a, b) => (a.name < b.name ? -1 : 1))) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) walk(full, base, out);
    else if (entry.isFile()) out.push(path.relative(base, full).split(path.sep).join('/'));
  }
  return out;
}

// Hash the sorted manifest of {path, sha256(bytes)} for the manifest files. The
// id is stable under path/byte identity and changes when any served page/bundle/
// style byte changes. A 16-hex-char (64-bit) prefix is plenty for identity.
function computeBuildId(manifest) {
  if (!manifest.length) return null;
  const material = manifest.map((m) => `${m.path}\u0000${m.sha256}`).join('\n');
  return crypto.createHash('sha256').update(material).digest('hex').slice(0, 16);
}

// An older build may still be on disk when a new host starts.
function isPublicAsset(rel) {
  return rel.startsWith('next/') || rel.startsWith('assets/')
    || rel === 'manifest.webmanifest' || rel === 'build-commit.json';
}

function freezeWebDist(distDir, include = isPublicAsset) {
  const files = new Map();
  for (const rel of walk(distDir)) {
    if (!include(rel)) continue;
    try {
      files.set(rel, fs.readFileSync(path.join(distDir, rel)));
    } catch {
      /* skip an unreadable entry; a missing manifest file simply lowers coverage */
    }
  }
  const manifest = [...files.keys()]
    .filter(isManifestFile)
    .sort()
    .map((rel) => ({ path: rel, sha256: crypto.createHash('sha256').update(files.get(rel)).digest('hex') }));
  let buildCommit = null;
  let daemonSchemaVersion = null;
  let protocolVersion = null;
  let minProtocolVersion = null;
  let maxProtocolVersion = null;
  try {
    const metadata = JSON.parse(files.get('build-commit.json').toString());
    if (metadata.schema_version === 1 && /^[0-9a-f]{40}$/.test(metadata.build_commit)) buildCommit = metadata.build_commit;
    if (metadata.schema_version === 1
        && Number.isInteger(metadata.daemon_schema_version) && metadata.daemon_schema_version > 0
        && Number.isInteger(metadata.protocol_version) && metadata.protocol_version > 0
        && Number.isInteger(metadata.min_protocol_version) && metadata.min_protocol_version > 0
        && Number.isInteger(metadata.max_protocol_version)
        && metadata.min_protocol_version <= metadata.protocol_version
        && metadata.protocol_version <= metadata.max_protocol_version) {
      daemonSchemaVersion = metadata.daemon_schema_version;
      protocolVersion = metadata.protocol_version;
      minProtocolVersion = metadata.min_protocol_version;
      maxProtocolVersion = metadata.max_protocol_version;
    }
  } catch (_) { /* Old or unbuilt dist has no source commit. */ }
  return {
    files, manifest, buildId: computeBuildId(manifest), buildCommit,
    daemonSchemaVersion, protocolVersion, minProtocolVersion, maxProtocolVersion,
  };
}

function webHealthIdentity(frozen) {
  return {
    build_id: frozen.buildId,
    build_commit: frozen.buildCommit,
    release_sha: frozen.buildCommit,
    schema_version: frozen.daemonSchemaVersion,
    protocol_version: frozen.protocolVersion,
    min_protocol_version: frozen.minProtocolVersion,
    max_protocol_version: frozen.maxProtocolVersion,
  };
}

module.exports = { freezeWebDist, computeBuildId, isManifestFile, webHealthIdentity };
