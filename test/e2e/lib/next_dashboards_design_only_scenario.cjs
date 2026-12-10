'use strict';

const path = require('path');

// Design is the only bundled dashboard: the new web menu lists Design, then the
// host catalog's boards, and mounts a catalog web-adapter board that reaches its
// private server module (identity mode with an operator login).
async function nextDashboardsDesignOnly(ctx) {
  const { session, report, fixture, configureModeler, catalog, timeoutMs } = ctx;
  if (!fixture) { report.note('no hermetic profile: skipping Design-only dashboards journey'); return; }
  if (!configureModeler || !catalog) throw new Error('Hermetic dashboard fixture hooks are missing');
  const rows = "[...document.querySelectorAll('.popover:not([hidden]) .dashboard-choice')].map(row => row.textContent)";
  const card = '.card.hosted-dashboard';
  const board = `${card} [data-fixture-board]`;
  async function openMenu() {
    if (await session.eval("document.querySelector('.popover:not([hidden]) .dashboard-choice') !== null")) return;
    await session.eval("document.querySelector('.rail-button[aria-label=\"Dashboards\"]').click()");
    await session.waitFor("document.querySelector('.popover:not([hidden]) .dashboard-choice') !== null", { timeoutMs });
  }
  const choose = name => session.eval(`[...document.querySelectorAll('.popover:not([hidden]) .dashboard-choice')].find(row => row.textContent === ${JSON.stringify(name)}).click()`);
  const status = route => session.eval(`fetch(${JSON.stringify(route)}, { cache: 'no-store' }).then(r => r.status)`);
  let configured = false;
  try {
    configured = true;
    await configureModeler(true, '/');
    await session.waitFor("!!window.cc && document.querySelectorAll('.rail-button').length >= 6", { timeoutMs });
    await session.waitFor('window.cc.getChatStreamState().then(s => s.connected === true)', { timeoutMs });

    await openMenu();
    await session.waitFor(`${rows}.includes('Fixture Board')`, { timeoutMs });
    const listed = await session.eval(rows);
    report.ok('menu lists Design, then the catalog boards in catalog order, and no personal dashboard',
      JSON.stringify(listed) === JSON.stringify(['Design', 'Fixture Board', '3D Modeler']), { listed });

    await choose('Fixture Board');
    await session.waitFor(`document.querySelector('${board}')?.textContent === 'pong'`, { timeoutMs });
    const opened = await session.eval(`(() => {
      const card = document.querySelector(${JSON.stringify(card)});
      const node = card.querySelector('[data-fixture-board]');
      return { visible: !card.hidden, title: card.querySelector('.hosted-head h1')?.textContent || '', apiBase: node.dataset.apiBase,
        script: performance.getEntriesByType('resource').some(entry => /\\/dashboards\\/private\\/modeler-gate\\/web\\/fixture-board\\.js$/.test(entry.name)) };
    })()`);
    report.ok('the web-adapter board mounts in the dash card from the private catalog files and reaches its server module',
      opened.visible && opened.title === 'Fixture Board' && opened.apiBase === '/dashboards/private-api/fixture-board/' && opened.script, opened);
    if (report.dir) await session.screenshot(path.join(report.dir, 'next-dashboards-design-only.png'));

    await session.eval(`document.querySelector('${card} .hosted-head [aria-label="Close dashboard"]').click()`);
    await session.waitFor(`document.querySelector('${card}').hidden === true`, { timeoutMs });
    report.ok('Close unmounts the board', await session.eval(`document.querySelector('${board}') === null`));

    const routes = {};
    for (const route of ['/next/forge', '/next/embed/forge', '/api/models', '/api/melody/featured', '/designs/',
      '/dashboards/private-api/fixture-board/%2e%2e/x', '/dashboards/private-api/absent/x']) routes[route] = await status(route);
    report.ok('former personal routes and unsafe or unknown private-api paths answer 404',
      Object.values(routes).every(code => code === 404), routes);
  } finally {
    if (configured) await configureModeler(null);
  }
}

module.exports = { nextDashboardsDesignOnly };
