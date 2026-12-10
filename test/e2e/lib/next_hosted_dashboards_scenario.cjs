'use strict';

const fs = require('fs');
const path = require('path');

// New web Dashboards lists the host catalog's hosted views after its built-ins and
// opens them in the dash card through the classic hosted panel (identity mode).
async function nextHostedDashboards(ctx) {
  const { session, report, fixture, configureModeler, modelerFixtureUrl, catalog, timeoutMs } = ctx;
  if (!fixture) { report.note('no hermetic profile: skipping hosted dashboards journey'); return; }
  if (!configureModeler || !modelerFixtureUrl || !catalog) throw new Error('Hermetic dashboard fixture hooks are missing');
  const rows = "[...document.querySelectorAll('.popover:not([hidden]) .dashboard-choice')].map(row => row.textContent)";
  const card = '.card.hosted-dashboard';
  const retryName = 'Hosted dashboards unavailable. Retry';
  const observe = () => session.eval(`(() => {
    const card = document.querySelector(${JSON.stringify(card)});
    const frame = card?.querySelector('iframe');
    return { visible: !!card && !card.hidden, title: card?.querySelector('.hosted-head h1')?.textContent || '',
      state: card?.querySelector('[data-modeler-state]')?.dataset.modelerState || null,
      frames: card ? card.querySelectorAll('iframe').length : 0, src: frame?.src || null,
      sandbox: frame?.getAttribute('sandbox') || null, referrer: frame?.getAttribute('referrerpolicy') || null,
      path: location.pathname };
  })()`);
  async function openMenu() {
    if (await session.eval("document.querySelector('.popover:not([hidden]) .dashboard-choice') !== null")) return;
    await session.eval("document.querySelector('.rail-button[aria-label=\"Dashboards\"]').click()");
    await session.waitFor("document.querySelector('.popover:not([hidden]) .dashboard-choice') !== null", { timeoutMs });
  }
  const choose = name => session.eval(`[...document.querySelectorAll('.popover:not([hidden]) .dashboard-choice')].find(row => row.textContent === ${JSON.stringify(name)}).click()`);
  let configured = false;
  try {
    configured = true;
    await configureModeler(true, '/');
    try { await session.waitFor("!!window.cc && document.querySelectorAll('.rail-button').length >= 6", { timeoutMs }); }
    catch (error) { report.note('page: ' + JSON.stringify(await session.eval("({ href: location.href, title: document.title, rail: document.querySelectorAll('.rail-button').length, cc: !!window.cc, text: document.body?.innerText.slice(0, 200) })"))); throw error; }
    await session.waitFor('window.cc.getChatStreamState().then(s => s.connected === true)', { timeoutMs });

    await openMenu();
    await session.waitFor(`${rows}.includes('3D Modeler')`, { timeoutMs });
    const listed = await session.eval(rows);
    report.ok('menu keeps the built-ins first and appends the hosted catalog view',
      listed[0] === 'Design' && listed[1] === 'Forge' && listed.at(-1) === '3D Modeler' && !listed.includes(retryName), { listed });

    await choose('3D Modeler');
    await session.waitFor(`document.querySelector('${card} [data-modeler-state]')?.dataset.modelerState === 'loaded'`, { timeoutMs });
    const opened = await observe();
    report.ok('hosted view opens in the dash card with the classic panel checks', opened.visible && opened.title === '3D Modeler'
      && opened.frames === 1 && opened.src === modelerFixtureUrl && opened.sandbox === 'allow-scripts allow-same-origin allow-popups'
      && opened.referrer === 'no-referrer' && opened.path === '/', opened);
    await openMenu();
    report.ok('the open hosted view is the pressed choice',
      await session.eval("[...document.querySelectorAll('.popover:not([hidden]) .dashboard-choice[aria-pressed=true]')].map(row => row.textContent).join('|')") === '3D Modeler');
    await session.eval("document.querySelector('.rail-button[aria-label=\"Dashboards\"]').click()");

    await session.eval(`document.querySelector('${card} [data-modeler-reload]').click()`);
    await session.waitFor(`document.querySelector('${card} [data-modeler-state]')?.dataset.modelerState === 'loaded'`, { timeoutMs });
    const reloaded = await observe();
    report.ok('Reload keeps one frame on the same URL', reloaded.visible && reloaded.frames === 1 && reloaded.src === modelerFixtureUrl, reloaded);
    if (report.dir) await session.screenshot(path.join(report.dir, 'next-hosted-dashboard.png'));

    await session.eval(`document.querySelector('${card} .hosted-head [aria-label="Close dashboard"]').click()`);
    await session.waitFor(`document.querySelector('${card}').hidden === true`, { timeoutMs });
    const closed = await observe();
    report.ok('Close hides the card and removes its frame', !closed.visible && closed.frames === 0, closed);

    await openMenu();
    await choose('3D Modeler');
    await session.waitFor(`document.querySelector('${card} [data-modeler-state]')?.dataset.modelerState === 'loaded'`, { timeoutMs });
    const body = fs.readFileSync(path.join(catalog.fixture.root, 'modeler-gate', 'catalog.json'), 'utf8');
    catalog.remove();
    await openMenu();
    await session.waitFor(`${rows}.includes(${JSON.stringify(retryName)})`, { timeoutMs });
    const failed = await session.eval(rows);
    report.ok('a removed catalog drops its views and shows one explicit Retry row after the built-ins',
      failed[0] === 'Design' && !failed.includes('3D Modeler') && failed.filter(name => name === retryName).length === 1
      && failed.at(-1) === retryName, { failed });
    await session.waitFor(`document.querySelector('${card}').hidden === true`, { timeoutMs });
    report.ok('the open hosted view closes when its catalog entry is gone', (await observe()).frames === 0);
    catalog.publishBody(body);
    await choose(retryName);
    await session.waitFor(`!${rows}.includes(${JSON.stringify(retryName)}) && ${rows}.includes('3D Modeler')`, { timeoutMs });
    report.ok('Retry reads at once and keeps the menu open', await session.eval("document.querySelector('.popover:not([hidden]) .dashboard-choice') !== null"));
  } finally {
    if (configured) await configureModeler(null);
  }
}

module.exports = { nextHostedDashboards };
