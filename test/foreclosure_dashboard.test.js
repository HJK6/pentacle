'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { createForeclosureDashboardReader } = require('../server/foreclosure_dashboard');

test('private dashboard reader handles absence, invalid files, and owner-only snapshots', async t => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'foreclosure-reader-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const file = path.join(dir, 'snapshot.json');
  const read = createForeclosureDashboardReader({ dashboards: { foreclosure: { snapshotPath: file } } });
  const unavailable = { ok: false };
  assert.equal(createForeclosureDashboardReader({}), null);
  assert.deepEqual(await read(), unavailable);

  await fs.writeFile(file, '{', { mode: 0o600 });
  assert.deepEqual(await read(), unavailable);
  const timestamp = new Date().toISOString();
  const envelope = { updated_at: timestamp, freshness_ttl_sec: 120, data: { foreclosure_csv: null } };
  await fs.writeFile(file, JSON.stringify(envelope));
  assert.deepEqual(await read(), { ok: true, state: null, publishedAt: timestamp, stale: false });
  await fs.chmod(file, 0o644);
  assert.deepEqual(await read(), unavailable);
  await fs.chmod(file, 0o600);

  const state = { schema_version: 1, batch_id: '2026-09-C', updated_at: timestamp };
  const staleAt = new Date(Date.now() - 180_000).toISOString();
  await fs.writeFile(file, JSON.stringify({
    ...envelope, updated_at: staleAt, data: { foreclosure_csv: state },
  }));
  assert.deepEqual(await read(), { ok: true, state, publishedAt: staleAt, stale: true });

  const target = path.join(dir, 'original.json');
  await fs.rename(file, target);
  await fs.symlink(target, file);
  assert.deepEqual(await read(), unavailable);
});
