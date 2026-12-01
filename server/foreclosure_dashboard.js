'use strict';

const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');

function createForeclosureDashboardReader(config) {
  const settings = config.dashboards?.foreclosure;
  const hub = config.dashboardHub;
  const tokenPath = settings?.readTokenPath ?? hub?.readTokenPath;
  const dashboardId = settings?.dashboardId;
  if (typeof tokenPath !== 'string' || !tokenPath
    || typeof dashboardId !== 'string' || !/^[a-z0-9][a-z0-9._-]{0,63}$/.test(dashboardId)) return null;

  let endpoint;
  try {
    const base = new URL(settings.hubUrl ?? hub?.url);
    if (!['http:', 'https:'].includes(base.protocol) || base.username || base.password
      || base.search || base.hash) return null;
    base.pathname = base.pathname.replace(/\/$/, '') + '/dashboard/' + dashboardId;
    endpoint = base.href;
  } catch {
    return null;
  }

  let pending;
  async function read() {
    try {
      const file = tokenPath.startsWith('~/') ? path.join(os.homedir(), tokenPath.slice(2)) : tokenPath;
      const token = (await fs.readFile(file, 'utf8')).trim();
      if (!token) return { ok: false };
      const response = await fetch(endpoint, {
        headers: { Authorization: 'Bearer ' + token },
        redirect: 'error',
        signal: AbortSignal.timeout(4500),
      });
      if (!response.ok) return { ok: false };
      const envelope = await response.json();
      const data = envelope?.data;
      if (!data || !Object.hasOwn(data, 'foreclosure_csv') || data.foreclosure_csv_unavailable
        || !Number.isFinite(Date.parse(envelope.updated_at))
        || !Number.isFinite(envelope.freshness_ttl_sec) || envelope.freshness_ttl_sec <= 0) return { ok: false };

      const state = data.foreclosure_csv;
      if (state !== null && (state?.schema_version !== 1 || typeof state.batch_id !== 'string'
        || !Number.isFinite(Date.parse(state.updated_at)))) return { ok: false };

      return {
        ok: true,
        state,
        publishedAt: envelope.updated_at,
        stale: Date.now() - Date.parse(envelope.updated_at) > envelope.freshness_ttl_sec * 1000,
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
