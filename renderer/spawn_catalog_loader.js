'use strict';

function isUsableSpawnCatalogResponse(response) {
  return !!response?.ok && !!response.catalog?.profiles?.desktop_manual;
}

function accountPoolLabel(code) {
  switch (code) {
    case 'account_pool_blocked': return 'Restricted';
    case 'account_pool_cap_reached': return 'Usage limit reached';
    case 'account_pool_meter_unavailable': return 'Usage reading unavailable';
    default: return 'Unavailable';
  }
}

function createSpawnCatalogLoader(fetchCatalog) {
  let cachedCatalog = null;
  let inFlight = null;

  async function load({ refresh = false } = {}) {
    if (cachedCatalog && !refresh) return { ok: true, catalog: cachedCatalog };
    if (!inFlight) {
      inFlight = Promise.resolve()
        .then(() => fetchCatalog())
        .then((response) => {
          if (isUsableSpawnCatalogResponse(response)) cachedCatalog = response.catalog;
          return response;
        })
        .finally(() => {
          inFlight = null;
        });
    }
    return inFlight;
  }

  return {
    load,
    peek: () => cachedCatalog,
  };
}

module.exports = {
  accountPoolLabel,
  createSpawnCatalogLoader,
  isUsableSpawnCatalogResponse,
};
