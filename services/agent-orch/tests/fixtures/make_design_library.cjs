'use strict';
// Builds (or adds a revision to) a throwaway Design library from the repository's own
// design-library test helpers, and prints {revision_id, png_sha256}.
// usage: node make_design_library.cjs LIBRARY SCRATCH REVISION_LABEL SCREEN_COUNT [PROTOTYPE_COUNT]
const fs = require('node:fs');
const path = require('node:path');
const repo = path.resolve(__dirname, '../../../..');
const L = require(path.join(repo, 'lib/design_library.cjs'));
const fixture = require(path.join(repo, 'test/fixtures/design_library.cjs'));

(async () => {
  const [library, scratch, label, count, prototypes = '0'] = process.argv.slice(2);
  fs.mkdirSync(scratch, { recursive: true });
  const record = await fixture.revision(fs.mkdtempSync(path.join(scratch, 'rev-')), { configure(descriptor) {
    descriptor.source_revision = label;
    const nodes = [];
    for (let i = 0; i < Number(count); i += 1) {
      const id = `screen-${String(i + 1).padStart(2, '0')}`;
      descriptor.views.push({ ...descriptor.views[0], id, title: `Screen ${i + 1}`, ...(i < Number(prototypes) ? { variant: 'prototype' } : {}) });
      nodes.push({ type: 'screen', view: id });
    }
    descriptor.designs = [{ id: 'orders', title: 'Orders', nodes }];
  } });
  L.publishRevision({ dir: record.dir, library });
  process.stdout.write(JSON.stringify({ revision_id: record.manifest.revision_id, png_sha256: L.sha256(fixture.PNG) }));
})().catch(error => { process.stderr.write(String(error.stack || error)); process.exit(1); });
