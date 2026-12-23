'use strict';

const path = require('path');

// Typed links to catalog boards on the gate's synthetic catalog (a web adapter and
// a hosted view, identity mode with an operator login): the chip, opening beside
// the chat, the outline, closing, an adapter target, phone width and the app's
// embed page.
const assistant = 'link-fixture:assistant';
const slot = value => `[data-next-dashboard-link="${value}"]`;

async function nextDashboardLinks(ctx) {
  const { session, report, fixture, configureModeler, timeoutMs, runtime } = ctx;
  if (!fixture) { report.note('no hermetic profile: skipping dashboard links journey'); return; }
  if (!configureModeler) throw new Error('Hermetic dashboard fixture hooks are missing');
  const card = '.card.hosted-dashboard';
  const board = `${card} [data-fixture-board]`;
  const wait = (expression, what) => session.waitFor(expression, { timeoutMs }).catch(error => { throw new Error(`${what}: ${error.message}`); });
  const click = selector => session.eval(`document.querySelector(${JSON.stringify(selector)}).click(), true`);
  const pressed = selector => `document.querySelector(${JSON.stringify(selector)})?.getAttribute('aria-pressed') === 'true'`;
  async function seed() {
    const session_ = (stream_id, session_name, session_kind) => ({ stream_id, session_name, session_kind, display_name: 'Assistant',
      host: 'link-fixture', visibility: 'default', provider: 'composite', online: true, draft: '', last_text: '', last_kind: 'ASSIST',
      last_activity: '2026-01-01T12:00:00Z' });
    const event = (seq, text, dashboard_link) => ({ stream_id: assistant, host: 'link-fixture', session_id: assistant,
      session_name: 'assistant', kind: 'ASSIST', provider: 'composite', daemon_seq: seq, timestamp: '2026-01-01T12:00:00Z',
      text, raw: { dashboard_link } });
    const events = [
      event(1, 'Dashboard: fixture-board', { dashboard: 'fixture-board' }),
      event(2, 'Fixture shelf', { dashboard: 'fixture-board', target: { path: ['fixture-shelf'] }, title: 'Fixture shelf' }),
      event(3, 'Dashboard: modeler-3d', { dashboard: 'modeler-3d' }),
      event(4, 'Not in this catalog', { dashboard: 'fixture-absent' }),
    ];
    await session.eval(`(() => {
      window.PentacleChatStore.applyFrame({type:'snapshot', sessions:${JSON.stringify([session_(assistant, 'assistant', 'assistant_composite')])}, events:[], drafts:{}});
      for (const event of ${JSON.stringify(events)}) window.PentacleChatStore.applyFrame({type:'chat.event', event});
      return true;
    })()`);
  }
  let configured = false;
  try {
    configured = true;
    await configureModeler(true, '/');
    await wait("!!window.cc && document.querySelectorAll('.rail-button').length >= 6", 'workspace');
    await wait('window.cc.getChatStreamState().then(s => s.connected === true)', 'connected');
    await seed();
    await wait(`!!document.querySelector('${slot('adapter:fixture-board')}')`, 'catalog link drawn once the catalog is read at load');
    const drawn = await session.eval(`(() => {
      const chip = document.querySelector('${slot('adapter:fixture-board')}');
      return { chip: chip.classList.contains('next-design-chip') && chip.textContent === 'Fixture Board',
        hosted: !!document.querySelector('${slot('hosted:modeler-3d')}'),
        target: document.querySelector('${slot('adapter:fixture-board/fixture-shelf')}')?.querySelector('strong')?.textContent,
        ordinary: !document.querySelector('[data-dashboard="fixture-absent"]') && document.body.textContent.includes('Not in this catalog') };
    })()`);
    report.ok('a seeded catalog link draws the chip with the board name, a titled link the preview, and an absent board the ordinary message',
      drawn.chip && drawn.hosted && drawn.target === 'Fixture shelf' && drawn.ordinary, drawn);

    await click(slot('adapter:fixture-board'));
    await wait(`document.querySelector('${board}')?.textContent === 'pong'`, 'adapter mounted');
    const opened = await session.eval(`({ beside: !document.querySelector('.pane').hidden && !document.querySelector('${card}').hidden,
      outlined: ${pressed(slot('adapter:fixture-board'))}, target: document.querySelector('${board}').dataset.target })`);
    report.ok('a click opens the board beside the chat and outlines the card', opened.beside && opened.outlined && opened.target === '[]', opened);
    if (report.dir) await session.screenshot(path.join(report.dir, 'next-dashboard-links-open.png'));

    await click(slot('adapter:fixture-board/fixture-shelf'));
    await wait(`document.querySelector('${board}')?.dataset.target === '["fixture-shelf"]'`, 'adapter remounted with the target');
    report.ok('a link with a target remounts the adapter with that target and moves the outline',
      await session.eval(`${pressed(slot('adapter:fixture-board/fixture-shelf'))} && !(${pressed(slot('adapter:fixture-board'))})`));
    await click(slot('adapter:fixture-board/fixture-shelf'));
    await wait(`document.querySelector('${card}').hidden === true`, 'second click closes');
    report.ok('a second click closes it', await session.eval(`document.querySelector('${board}') === null && !(${pressed(slot('adapter:fixture-board/fixture-shelf'))})`));

    // Device metrics as the Design phone scenarios set them. With `mobile: true` Chrome reports the visual
    // viewport as innerWidth, and widens it to fit a wider layout, so the page need not read 390.
    await session.send('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 1, mobile: false });
    // Report only: the layout at 390, with the five widest elements whose right edge is past it.
    const viewport = `(() => {
      const wide = [...document.querySelectorAll('body *')].map(el => [el, el.getBoundingClientRect()])
        .filter(([, rect]) => rect.width > 0 && rect.height > 0 && rect.right + scrollX > 390.5)
        .sort(([, a], [, b]) => b.width - a.width).slice(0, 5)
        .map(([el, rect]) => ({ tag: el.tagName.toLowerCase(), id: el.id, class: String(el.className?.baseVal ?? el.className),
          left: Math.round(rect.left + scrollX), right: Math.round(rect.right + scrollX), width: Math.round(rect.width) }));
      return { innerWidth, scrollWidth: document.documentElement.scrollWidth, scale: visualViewport?.scale, wide };
    })()`;
    await wait('innerWidth === 390', 'phone width').catch(async error => {
      throw new Error(`${error.message} ${JSON.stringify(await session.eval(viewport))}`);
    });
    report.note(`next-dashboard-links layout at 390, board closed: ${JSON.stringify(await session.eval(viewport))}`);
    await click(slot('adapter:fixture-board'));
    await wait(`document.querySelector('${board}')?.textContent === 'pong'`, 'adapter mounted at phone width');
    const phone = await session.eval(`(() => { const rect = document.querySelector('${card}').getBoundingClientRect();
      return { full: rect.width >= innerWidth - 1, chatHidden: document.querySelector('.pane').hidden, viewport: ${viewport} }; })()`);
    report.note(`next-dashboard-links layout at 390, board full screen: ${JSON.stringify(phone.viewport)}`);
    await session.eval(`document.querySelector('${card} .hosted-head [aria-label="Close dashboard"]').click()`);
    await wait(`document.querySelector('${card}').hidden === true && !document.querySelector('.pane').hidden`, 'chat back after close');
    report.ok('at 390 CSS px the tap opens the board full screen and closing returns to the chat', phone.full && phone.chatHidden, phone);
    await session.send('Emulation.clearDeviceMetricsOverride', {});

    await session.send('Page.navigate', { url: runtime.modelerFixture.origin + '/next/embed/dashboard/fixture-board/fixture-shelf' });
    await wait(`document.querySelector('#app [data-fixture-board]')?.textContent === 'pong'`, 'embed page mounted');
    const embed = await session.eval(`(() => { const node = document.querySelector('#app [data-fixture-board]');
      return { mode: node.dataset.mode, target: node.dataset.target, theme: document.documentElement.dataset.theme,
        bridge: typeof window.cc, apiBase: node.dataset.apiBase }; })()`);
    report.ok('the embed page mounts the synthetic adapter alone with mode embed and the target, with no daemon bridge',
      embed.mode === 'embed' && embed.target === '["fixture-shelf"]' && embed.theme === 'cosmic' && embed.bridge === 'undefined'
        && embed.apiBase === '/dashboards/private-api/fixture-board/', embed);
    if (report.dir) await session.screenshot(path.join(report.dir, 'next-dashboard-links-embed.png'));
    const status = route => session.eval(`fetch(${JSON.stringify(route)}, { cache: 'no-store' }).then(r => r.status)`);
    const routes = {};
    for (const route of ['/next/embed/dashboard/modeler-3d', '/next/embed/dashboard/fixture-absent',
      '/next/embed/dashboard/fixture-board/a/b/c/d', '/api/dashboard-embed/modeler-3d']) routes[route] = await status(route);
    report.ok('the embed page answers 404 for a hosted view, an absent board and a fourth segment', Object.values(routes).every(code => code === 404), routes);
  } finally {
    if (configured) await configureModeler(null);
  }
}

module.exports = { nextDashboardLinks };
