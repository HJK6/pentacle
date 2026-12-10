'use strict';

// Hosted dashboards come from this host's private dashboard catalog at run time;
// the public bundle names none of them.
// The `.js` path bundles the loader here: the web build maps the bare
// `catalog_loader` to a classic-page global this page does not load. Loading
// it also sets that global for the hosted panel.
const catalogLoader = require('../dashboards/catalog_loader.js');

function hostedEntries(catalog) {
  return (catalog?.boards || [])
    .filter(board => board.kind === 'hosted-view' && board.visible !== false)
    .map(board => ({ id: board.id, name: board.name, url: board.hosted.url }));
}

// `state` is null when no catalog is configured. Entries mirror the loader's
// answer: it keeps its cached catalog through an outage and drops it when the host
// says the catalog is gone. A read that is not `ready` sets `failed`, so the menu
// can offer Retry; a read that throws keeps the current entries.
function createHostedDashboards({ specId, loader = catalogLoader.createLoader(), onChange = () => {} }) {
  let entries = [], failed = false, reading = null;
  function read() {
    if (!specId) return Promise.resolve();
    if (reading) return reading;
    reading = Promise.resolve()
      .then(() => loader.refresh(specId))
      .then(result => {
        if (result?.status === 'superseded') return;
        entries = hostedEntries(result?.catalog);
        failed = result?.status !== 'ready';
      }, () => { failed = true; })
      .finally(() => { reading = null; onChange(); });
    return reading;
  }
  return {
    read,
    get state() { return specId ? { entries, failed } : null; },
    find: id => entries.find(entry => entry.id === id) || null,
  };
}

module.exports = { createHostedDashboards, hostedEntries };
