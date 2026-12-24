'use strict';
// A synthetic web-adapter board for the real catalog loader: its script tags load at once,
// it draws each reading into its own node, and `answers` are its reads in order (an Error throws).
// With `append` it adds its node to what the container holds instead of replacing it.
const cases = require('./dashboard_catalog/catalog_cases.json');

const catalogEntry = cases.valid[0].catalog.boards.find(board => board.id === 'example-board');
const adapterCatalog = { ...cases.valid[0].catalog, boards: [catalogEntry] };

function fixtureAdapter(window, answers, { append = false } = {}) {
  const adapter = { id: 'example-board', mounts: [], unmounts: [], updates: [], reads: 0,
    mount(container) {
      const refs = { value: window.document.createElement('output') };
      if (append) container.append(refs.value); else container.replaceChildren(refs.value);
      adapter.mounts.push(refs); return refs;
    },
    unmount(refs) { adapter.unmounts.push(refs); },
    async pollFn() { adapter.reads++; const next = answers.shift(); if (next instanceof Error) throw next; return next; },
    update(refs, data) { adapter.updates.push(data); refs.value.textContent = data.reading; } };
  window.DASHBOARDS = [];
  const head = window.document.head, appendTag = head.appendChild.bind(head);
  head.appendChild = tag => {
    appendTag(tag);
    queueMicrotask(() => { if (tag.src?.endsWith('/' + catalogEntry.web.script)) window.DASHBOARDS.push(adapter); tag.onload?.(); });
    return tag;
  };
  return adapter;
}

// Interval timers the test fires by hand; `active` holds the ones still running.
function handTimers() {
  const active = new Map();
  let next = 0;
  return { active, setInterval: (fn, ms) => { active.set(++next, { fn, ms }); return next; }, clearInterval: id => { active.delete(id); },
    tick: () => [...active.values()].forEach(timer => timer.fn()) };
}

module.exports = { adapterCatalog, catalogEntry, fixtureAdapter, handTimers };
