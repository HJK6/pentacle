'use strict';
// spec_pentacle__web_update_available_refresh_icon_2026_09 — host build identity.
// The build id is a deterministic hash of the served next/index.html + JS + CSS: stable
// across byte-identical rebuilds (no nag on an unchanged-byte restart), changes
// when any served page/bundle/style byte changes, and ignores non-manifest
// churn (source maps/icons/fonts).

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { freezeWebDist, isManifestFile, webHealthIdentity } = require('../server/web_build_id');

function makeDist(overrides = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-dist-'));
  const files = {
    'next/index.html': '<!doctype html><head><!--PENTACLE_CONFIG--></head><body></body>',
    'next/bundle.js': 'console.log("v1")',
    'next/style.css': 'body{color:#fff}',
    'next/bundle.js.map': '{"version":3,"sources":["a"]}',
    'assets/favicon.png': 'PNGDATA',
    ...overrides,
  };
  for (const [rel, body] of Object.entries(files)) {
    const full = path.join(dir, rel);
    fs.mkdirSync(path.dirname(full), { recursive: true });
    fs.writeFileSync(full, body);
  }
  return dir;
}

test('manifest membership: page + JS + CSS only', () => {
  assert.equal(isManifestFile('next/index.html'), true);
  assert.equal(isManifestFile('next/bundle.js'), true);
  assert.equal(isManifestFile('next/style.css'), true);
  assert.equal(isManifestFile('next/bundle.js.map'), false);
  assert.equal(isManifestFile('assets/favicon.png'), false);
  assert.equal(isManifestFile('manifest.webmanifest'), false);
});

test('build id is deterministic across byte-identical dists (no nag on unchanged restart)', () => {
  const a = freezeWebDist(makeDist());
  const b = freezeWebDist(makeDist());
  assert.ok(a.buildId, 'a non-null id');
  assert.equal(a.buildId, b.buildId, 'identical bytes => identical id');
  // The frozen snapshot carries the served bytes (what serveStatic will return).
  assert.equal(a.files.get('next/index.html').toString().includes('<!--PENTACLE_CONFIG-->'), true);
});

test('changing a served bundle byte changes the id', () => {
  const base = freezeWebDist(makeDist());
  const changed = freezeWebDist(makeDist({ 'next/bundle.js': 'console.log("v2")' }));
  assert.notEqual(base.buildId, changed.buildId);
});

test('changing a served style byte changes the id', () => {
  const base = freezeWebDist(makeDist());
  const changed = freezeWebDist(makeDist({ 'next/style.css': 'body{color:#000}' }));
  assert.notEqual(base.buildId, changed.buildId);
});

test('non-manifest churn (source map, icon) does not change the id', () => {
  const base = freezeWebDist(makeDist());
  const churn = freezeWebDist(makeDist({
    'next/bundle.js.map': '{"version":3,"sources":["different"]}',
    'assets/favicon.png': 'DIFFERENTPNG',
  }));
  assert.equal(base.buildId, churn.buildId, 'map/icon churn must not nag');
});

test('an unbuilt (empty/missing) dist yields a null id', () => {
  assert.equal(freezeWebDist(path.join(os.tmpdir(), 'pentacle-does-not-exist-xyz')).buildId, null);
});

test('source commit is frozen with the served files, independent of later disk changes', () => {
  const first = 'a'.repeat(40), later = 'b'.repeat(40);
  const dir = makeDist({ 'build-commit.json': JSON.stringify({ schema_version: 1, build_commit: first }) });
  const frozen = freezeWebDist(dir);
  fs.writeFileSync(path.join(dir, 'build-commit.json'), JSON.stringify({ schema_version: 1, build_commit: later }));
  assert.equal(frozen.buildCommit, first);
  assert.equal(freezeWebDist(dir).buildCommit, later);
});

test('daemon schema and protocol identity is frozen with the served build', () => {
  const metadata = {
    schema_version: 1, build_commit: 'a'.repeat(40), daemon_schema_version: 2,
    protocol_version: 2, min_protocol_version: 2, max_protocol_version: 3,
  };
  const dir = makeDist({ 'build-commit.json': JSON.stringify(metadata) });
  const frozen = freezeWebDist(dir);
  assert.equal(frozen.daemonSchemaVersion, 2);
  assert.equal(frozen.protocolVersion, 2);
  assert.equal(frozen.minProtocolVersion, 2);
  assert.equal(frozen.maxProtocolVersion, 3);
  assert.deepEqual(webHealthIdentity(frozen), {
    build_id: frozen.buildId,
    build_commit: 'a'.repeat(40),
    release_sha: 'a'.repeat(40),
    schema_version: 2,
    protocol_version: 2,
    min_protocol_version: 2,
    max_protocol_version: 3,
  });
  fs.writeFileSync(path.join(dir, 'build-commit.json'), JSON.stringify({
    ...metadata, protocol_version: 4,
  }));
  assert.equal(frozen.protocolVersion, 2, 'frozen identity does not follow later disk changes');
  assert.equal(freezeWebDist(dir).protocolVersion, null, 'incompatible protocol range is not reported');
});

test('missing or invalid build metadata does not invent a commit', () => {
  for (const metadata of ['broken', JSON.stringify({ schema_version: 1, build_commit: 'secret-marker' }),
    JSON.stringify({ schema_version: 2, build_commit: 'a'.repeat(40) })]) {
    assert.equal(freezeWebDist(makeDist({ 'build-commit.json': metadata })).buildCommit, null);
  }
  assert.equal(freezeWebDist(makeDist()).buildCommit, null);
});

test('shell and embed page changes change the build id', () => {
  const base = freezeWebDist(makeDist());
  for (const page of ['next/index.html', 'next/design-embed.html']) {
    assert.notEqual(freezeWebDist(makeDist({ [page]: 'updated' })).buildId, base.buildId, page);
  }
});

test('stale classic files never enter the production snapshot or change its id', () => {
  const clean = freezeWebDist(makeDist());
  const stale = freezeWebDist(makeDist({ 'web.html': 'old', 'bundle.js': 'old',
    'asset-popout.html': 'old', 'fixture.html': 'test' }));
  assert.deepEqual([...stale.files.keys()], [...clean.files.keys()]);
  assert.equal(stale.buildId, clean.buildId);
});
