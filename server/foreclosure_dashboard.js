'use strict';

const { constants } = require('node:fs');
const fs = require('node:fs/promises');
const path = require('node:path');

const MAX_BYTES = 256 * 1024;

function createForeclosureDashboardReader(config) {
  const file = config.dashboards?.foreclosure?.snapshotPath;
  if (typeof file !== 'string' || !path.isAbsolute(file)) return null;

  let pending;
  async function read() {
    try {
      const handle = await fs.open(file, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
      let envelope;
      try {
        const stat = await handle.stat();
        if (!stat.isFile() || stat.uid !== process.getuid() || (stat.mode & 0o777) !== 0o600 || stat.size > MAX_BYTES) {
          return { ok: false };
        }
        const bytes = Buffer.alloc(stat.size);
        const { bytesRead } = await handle.read(bytes, 0, bytes.length, 0);
        if (bytesRead !== bytes.length) return { ok: false };
        envelope = JSON.parse(bytes.toString('utf8'));
      } finally {
        await handle.close();
      }

      const data = envelope?.data;
      const publishedAt = Date.parse(envelope?.updated_at);
      if (!data || !Object.hasOwn(data, 'foreclosure_csv') || data.foreclosure_csv_unavailable
        || !Number.isFinite(publishedAt) || publishedAt > Date.now() + 60_000
        || !Number.isFinite(envelope.freshness_ttl_sec) || envelope.freshness_ttl_sec <= 0) return { ok: false };

      const state = data.foreclosure_csv;
      if (state !== null && (state?.schema_version !== 1 || typeof state.batch_id !== 'string'
        || !Number.isFinite(Date.parse(state.updated_at)))) return { ok: false };

      return {
        ok: true,
        state,
        publishedAt: envelope.updated_at,
        stale: Date.now() - publishedAt > envelope.freshness_ttl_sec * 1000,
      };
    } catch {
      return { ok: false };
    }
  }

  return () => {
    pending ??= read().finally(() => { pending = undefined; });
    return pending;
  };
}

module.exports = { createForeclosureDashboardReader };
