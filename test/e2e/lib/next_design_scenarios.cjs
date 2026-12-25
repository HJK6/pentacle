'use strict';
const { openLinkedChat } = require('./next_linked_chat');

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { fork } = require('node:child_process');
const { once } = require('node:events');
const { rollback, createLibraryReader } = require('../../../lib/design_library.cjs');
const { stageFixture, project, prototype, phone, legacy, route, label } = require('./next_design_fixture.cjs');
const { PNG } = require('../../fixtures/design_library.cjs');
const { createHash } = require('node:crypto');

const design = '/next/design';
const embed = '/next/embed/design';
const stage = '.design-stage';
const cameraExpression = 'document.querySelector(".design-world").style.transform';
const nextButton = 'button[aria-label="Next screen"]';
const screensButton = 'button[aria-label="Screens"]';
const backButton = '.design-bar [aria-label="Back"]';
const fixtureIdentity = {
  'Tailscale-User-Login': 'tester@example.test',
  'X-Forwarded-Proto': 'https',
  'X-Forwarded-For': 'fd7a:115c:a1e0::1234:5678',
};

function check(ctx, description, expression) {
  return ctx.session.eval(expression).then(result => ctx.report.ok(description, Boolean(result)));
}

function wait(ctx, expression, label, timeoutMs = ctx.timeoutMs) {
  return ctx.session.waitFor(expression, { timeoutMs, label });
}

function atPath(ctx, pathname) {
  const location = pathname.includes('?') ? 'location.pathname + location.search' : 'location.pathname';
  return wait(ctx, location + ' === ' + JSON.stringify(pathname), pathname);
}

async function open(ctx, address, width = 1440, origin = new URL(ctx.url).origin) {
  await ctx.session.send('Emulation.setDeviceMetricsOverride', { width, height: 900, deviceScaleFactor: 1, mobile: false });
  await ctx.session.send('Page.navigate', { url: origin + address });
  await wait(ctx, 'document.readyState === "complete" && !!document.querySelector(".design-viewer")', 'Design entry');
}

async function homeReady(ctx) {
  await wait(ctx, '!!document.querySelector(".design-home:not([hidden]) .design-tile")', 'Design tiles');
}

async function boardReady(ctx) {
  await wait(ctx, '!!document.querySelector(".design-board:not([hidden]) .design-screen")', 'Design board');
}

const click = (ctx, selector) => ctx.session.click(selector);

async function key(ctx, value) {
  await ctx.session.send('Input.dispatchKeyEvent', { type: 'keyDown', key: value });
  await ctx.session.send('Input.dispatchKeyEvent', { type: 'keyUp', key: value });
}

async function point(ctx, selector, x = 0.5, y = 0.5) {
  return ctx.session.eval(`(() => {
    const rect = document.querySelector(${JSON.stringify(selector)}).getBoundingClientRect();
    return { x: rect.left + rect.width * ${x}, y: rect.top + rect.height * ${y} };
  })()`);
}

async function mouse(ctx, position, type, extra) {
  await ctx.session.send('Input.dispatchMouseEvent', { ...position, type, ...extra });
}

async function hit(ctx, position) {
  await mouse(ctx, position, 'mousePressed', { button: 'left', clickCount: 1 });
  await mouse(ctx, position, 'mouseReleased', { button: 'left', clickCount: 1 });
}

async function drag(ctx, position, offsetX, offsetY) {
  await mouse(ctx, position, 'mousePressed', { button: 'left', buttons: 1, clickCount: 1 });
  const end = { x: position.x + offsetX, y: position.y + offsetY };
  await mouse(ctx, end, 'mouseMoved', { button: 'left', buttons: 1 });
  await mouse(ctx, end, 'mouseReleased', { button: 'left', clickCount: 1 });
}

async function movedCamera(ctx, before) {
  await wait(ctx, cameraExpression + ' !== ' + JSON.stringify(before), 'camera moves');
}

const recentRow = '.design-recent .design-tile';
const filterButton = '.design-home-bar .design-filter';
const choice = title => '.design-pick .dash-project-choice[title="' + title + '"]';
const visibleTiles = 'document.querySelectorAll(".design-home .design-tile")';
const tileNames = '[...' + visibleTiles + '].map(tile => tile.title).join("|")';

// The recent row is one row: the tiles it shows share a top, the row ends with them
// above Projects, and the tiles it wraps are clipped below it and out of the tab order.
function recentSingleRow(ctx, width) {
  return check(ctx, 'the recent row is a single row at ' + width, `(() => {
    const grid = document.querySelector('.design-recent').getBoundingClientRect();
    const tiles = [...document.querySelectorAll(${JSON.stringify(recentRow)})];
    const shown = tiles.filter(tile => !tile.hasAttribute('aria-hidden')).map(tile => tile.getBoundingClientRect());
    const wrapped = tiles.filter(tile => tile.hasAttribute('aria-hidden'));
    const projects = [...document.querySelectorAll('.design-project-title')].find(h => h.textContent === 'Projects').getBoundingClientRect();
    return shown.length > 0 && shown.every(rect => rect.height > 0 && Math.abs(rect.top - shown[0].top) < 1) &&
      Math.abs(grid.bottom - Math.max(...shown.map(rect => rect.bottom))) < 1 &&
      wrapped.every(tile => tile.tabIndex === -1 && tile.getBoundingClientRect().top >= grid.bottom - 1) && grid.bottom <= projects.top;
  })()`);
}

async function layoutHome(ctx) {
  await open(ctx, design);
  await homeReady(ctx);
  const { session } = ctx;
  await click(ctx, '.design-card [aria-label="Full screen"]');
  await wait(ctx, '!document.querySelector(".design-search").hidden', 'wide Design search');
  await check(ctx, 'the bar holds the title, one project filter and search, and no row of tabs',
    `!document.querySelector('.design-tabs') && document.querySelector(${JSON.stringify(filterButton)}).textContent === 'All projects' &&
      [...document.querySelectorAll('.design-project-title')].map(h => h.textContent).join() === 'Recent,Projects'`);
  await check(ctx, 'a recent design keeps the tile, prototype mark, unread dot and names its project',
    `!!document.querySelector('${recentRow} .design-tile-prototype') && !!document.querySelector('${recentRow} .design-unread') &&
      [...document.querySelectorAll('${recentRow} .design-tile-meta')].every(meta => /^(Delivery|Archive)( · |$)/.test(meta.textContent))`);
  await check(ctx, 'one card per project, newest first, with its count',
    `(() => {
      const cards = [...document.querySelectorAll('.design-projects .dash-home-tile')];
      return cards.length === 2 && cards.map(card => card.dataset.project).sort().join() === 'delivery,legacy' &&
        /^3 designs/.test(document.querySelector('.dash-home-tile[data-project=delivery] small').textContent) &&
        document.querySelectorAll('.dash-home-tile[data-project=delivery] .dash-home-pictures img').length === 2;
    })()`);
  await recentSingleRow(ctx, 1440);
  await session.screenshot(path.join(ctx.report.dir, 'next-design-home-1440.png'));

  await session.type('.design-search', 'Phone');
  await check(ctx, 'search across everything is one grid of matches naming the project',
    `${tileNames} === 'Phone orders' && !document.querySelector('.design-project-title') && /^Delivery/.test(document.querySelector('.design-tile-meta').textContent)`);
  await session.type('.design-search', '');
  await click(ctx, filterButton);
  await check(ctx, 'the filter lists All projects and every project with counts',
    `[...document.querySelectorAll('.design-pick .dash-project-choice')].map(row => row.textContent).join('|') === 'All projects4|Archive1|Delivery3' && !document.querySelector('.design-project-find')`);
  await session.screenshot(path.join(ctx.report.dir, 'next-design-home-filter.png'));
  await click(ctx, choice('Archive'));
  await check(ctx, 'the list filters by project', `${tileNames} === 'Old orders' && document.querySelector(${JSON.stringify(filterButton)}).textContent === 'Archive' && document.querySelector('.design-pick').hidden`);
  await session.type('.design-search', 'orders');
  await check(ctx, 'search stays inside the filter', `${tileNames} === 'Old orders'`);
  await key(ctx, 'Escape');
  await check(ctx, 'Escape clears the filter and search together', `document.querySelector(${JSON.stringify(filterButton)}).textContent === 'All projects' && document.querySelector('.design-search').value === '' && !!document.querySelector('.design-recent')`);
  await click(ctx, '.design-projects .dash-home-tile[data-project=delivery]');
  await check(ctx, 'a project card filters by project', `document.querySelector(${JSON.stringify(filterButton)}).textContent === 'Delivery' && document.querySelectorAll('.design-home .design-tile').length === 3`);
  await click(ctx, '.design-tile[title="' + label + '"]');
  await boardReady(ctx);
  await click(ctx, backButton);
  await homeReady(ctx);
  await check(ctx, 'Back keeps the filter and opening the board clears its dot',
    `document.querySelector(${JSON.stringify(filterButton)}).textContent === 'Delivery' && !document.querySelector('.design-tile[title="Delivery board"] .design-unread')`);
  await key(ctx, 'Escape');
  await check(ctx, 'Escape on Home clears the filter', `document.querySelector(${JSON.stringify(filterButton)}).textContent === 'All projects'`);

  await open(ctx, design, 702);
  await homeReady(ctx);
  await recentSingleRow(ctx, 702);
  await session.screenshot(path.join(ctx.report.dir, 'next-design-home-702.png'));
  await manyProjects(ctx);
}

// Nine projects, seeded into this page's catalog responses only, so the shared fixture is unchanged.
async function manyProjects(ctx) {
  const { session } = ctx;
  const init = await session.send('Page.addScriptToEvaluateOnNewDocument', { source: `
    const nativeFetch = window.fetch.bind(window);
    window.fetch = async (resource, ...args) => {
      const response = await nativeFetch(resource, ...args);
      if (resource !== '/api/designs' || response.status !== 200) return response;
      const catalog = await response.json();
      const delivery = catalog.projects.find(project => project.id === 'delivery');
      for (let i = 1; i <= 7; i++) catalog.projects.push({ ...delivery, id: 'many-' + i, title: 'Many ' + i });
      return new Response(JSON.stringify(catalog), { status: 200, headers: response.headers });
    };
  ` });
  try {
    await open(ctx, design);
    await homeReady(ctx);
    await click(ctx, filterButton);
    await check(ctx, 'nine projects add a focused find field to the list',
      `document.activeElement === document.querySelector('.design-pick .design-project-find') && document.querySelectorAll('.design-pick .dash-project-choice').length === 10`);
    await session.type('.design-project-find', 'many 7');
    await check(ctx, 'the find field narrows the list', `[...document.querySelectorAll('.design-pick .dash-project-choice')].map(row => row.title).join() === 'Many 7'`);
    await click(ctx, choice('Many 7'));
    await check(ctx, 'a found project sets the filter', `document.querySelector(${JSON.stringify(filterButton)}).textContent === 'Many 7'`);
  } finally {
    await session.send('Page.removeScriptToEvaluateOnNewDocument', { identifier: init.identifier }).catch(() => {});
  }
}

// Phone and app widths: the bar holds a search button that swaps itself for the field.
async function narrowSearch(ctx, width) {
  await recentSingleRow(ctx, width);
  await check(ctx, 'the phone bar shows the filter and a search button at ' + width,
    `document.querySelector('.design-search').hidden && document.querySelector('.design-bar button[aria-label="Search"]').getBoundingClientRect().width > 0 &&
      document.querySelector(${JSON.stringify(filterButton)}).getBoundingClientRect().width > 0`);
  await click(ctx, '.design-bar button[aria-label="Search"]');
  await ctx.session.type('.design-search', 'Phone');
  await check(ctx, 'phone search finds a design at ' + width,
    `${tileNames} === 'Phone orders' && document.querySelector('.design-search').getBoundingClientRect().width > 0 && document.querySelector('.design-title').hidden`);
  await ctx.session.screenshot(path.join(ctx.report.dir, 'next-design-search-' + width + '.png'));
  await click(ctx, '.design-bar button[aria-label="Close search"]');
  await check(ctx, 'closing phone search clears it at ' + width,
    `document.querySelector('.design-search').hidden && document.querySelector('.design-search').value === '' && !!document.querySelector('.design-recent')`);
}

async function boardJourney(ctx) {
  await open(ctx, design + route);
  await boardReady(ctx);
  const { session } = ctx;
  let camera = await session.eval(cameraExpression);
  await mouse(ctx, await point(ctx, stage, 0.1, 0.4), 'mouseWheel', { deltaX: 0, deltaY: -160 });
  await movedCamera(ctx, camera);
  camera = await session.eval(cameraExpression);
  await drag(ctx, await point(ctx, stage, 0.05, 0.65), 35, 35);
  await movedCamera(ctx, camera);
  await key(ctx, '0');
  await click(ctx, '[data-view="home"] .design-screen-hit');
  await atPath(ctx, design + route + '/home');
  await key(ctx, 'ArrowRight');
  await atPath(ctx, design + route + '/' + prototype);
  await click(ctx, '[aria-label="Previous screen"]');
  await atPath(ctx, design + route + '/home');
  await click(ctx, screensButton);
  await check(ctx, 'screen outline groups the screens by section', 'document.querySelector(".design-outline:not([hidden]) h3").textContent === "Order flow"');
  await key(ctx, 'Escape');
  await check(ctx, 'first Escape closes the screen list', 'document.querySelector(".design-outline").hidden');
  await key(ctx, 'Escape');
  await atPath(ctx, design + route);
  await key(ctx, 'Escape');
  await homeReady(ctx);
  await click(ctx, '.design-tile[title="' + label + '"]');
  await boardReady(ctx);
  camera = await session.eval(cameraExpression);
  await click(ctx, '.design-section .design-node-title');
  await movedCamera(ctx, camera);
  camera = await session.eval(cameraExpression);
  await click(ctx, '.design-note .design-node-title');
  await movedCamera(ctx, camera);
  await click(ctx, '.design-fit');
  await ctx.cdp.sleep(350);
  const offset = 'document.querySelector(".design-screen[data-view=home]").style.left';
  const original = await session.eval(offset);
  await drag(ctx, await point(ctx, '[data-move-view="home"]'), 35, 24);
  await check(ctx, 'dragging a screen name moves it and offers Reset layout', offset + ' !== ' + JSON.stringify(original) + ' && !document.querySelector(".design-reset").hidden');
  await click(ctx, '.design-reset');
  await check(ctx, 'Reset layout restores the authored positions', offset + ' === ' + JSON.stringify(original));
  await session.screenshot(path.join(ctx.report.dir, 'next-design-board.png'));
}

function readFrame(ctx) {
  return ctx.session.eval(`new Promise(resolve => {
    const frame = document.querySelector('iframe.design-live');
    if (!frame) { resolve(null); return; }
    const source = frame.contentWindow;
    const expire = setTimeout(() => finish(null), 250);
    function finish(result) {
      clearTimeout(expire);
      window.removeEventListener('message', receive);
      resolve(result);
    }
    function receive(event) {
      if (event.source === source && event.origin === 'null' && event.data?.type === 'design-fixture-state') {
        finish(event.data);
      }
    }
    window.addEventListener('message', receive);
    source.postMessage('read-design-fixture', '*');
  })`);
}

async function activeFrame(ctx) {
  await wait(ctx, 'document.querySelector("iframe.design-live")?.dataset.liveInput === "true"', 'active prepared frame');
  const end = Date.now() + ctx.timeoutMs;
  do {
    const state = await readFrame(ctx);
    if (state) return state;
  } while (Date.now() < end);
  assert.fail('prepared sandboxed fixture responded');
}

async function usePrototype(ctx, exercise) {
  const { button, state } = await activeFrame(ctx);
  assert.equal(state, 'Chats', 'fresh prototype before the click');
  await ctx.cdp.sleep(330);
  // liveInput is a zoom threshold. The camera can still be moving when
  // the iframe accepts input. Require a stationary, unobstructed hit point.
  const { waitForValue } = require('./web_scenarios');
  const position = await waitForValue(ctx.session, ctx.cdp, `(async () => {
    const frame = document.querySelector('.design-screen.is-current iframe.design-live');
    if (frame?.dataset.liveInput !== 'true') return null;
    const [u, v] = ${JSON.stringify(button)};
    const start = frame.getBoundingClientRect();
    for (let i = 0; i < 3; i++) {
      await new Promise(requestAnimationFrame);
      const rect = frame.getBoundingClientRect();
      if (['x', 'y', 'width', 'height'].some(key => start[key] !== rect[key])) return null;
    }
    const x = start.left + u * start.width, y = start.top + v * start.height;
    return document.elementFromPoint(x, y) === frame ? { x, y } : null;
  })()`, Boolean, { timeoutMs: ctx.timeoutMs, intervalMs: 25, label: 'stationary prototype button' });
  await hit(ctx, position);
  const current = await readFrame(ctx);
  ctx.report.ok('prototype runs in the current screen', current?.state === 'Session', current);
  if (exercise) await exercise(button);
}

async function prototypes(ctx) {
  const address = design + route + '/' + prototype;
  await open(ctx, address);
  await usePrototype(ctx, async xy => {
    const before = await ctx.session.eval(cameraExpression);
    await mouse(ctx, await point(ctx, '.design-live', ...xy), 'mouseWheel', { deltaX: 0, deltaY: -160 });
    await check(ctx, 'wheel inside active frame leaves the board camera put', cameraExpression + ' === ' + JSON.stringify(before));
    await ctx.session.eval(`(() => {
      const stray = document.createElement("iframe");
      stray.id = "stray-fixture";
      stray.sandbox = "allow-scripts";
      stray.srcdoc = '<script>parent.postMessage("ArrowLeft","*")<'+ '/script>';
      document.body.append(stray);
    })()`);
    await ctx.cdp.sleep(200);
    await atPath(ctx, address);
    await ctx.session.eval('document.getElementById("stray-fixture").remove()');
    // Keydown replaces the focused iframe. Release the key after the board takes focus.
    await ctx.session.send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'ArrowLeft' });
    await atPath(ctx, design + route + '/home');
    await ctx.session.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'ArrowLeft' });
  });
  await click(ctx, nextButton);
  await atPath(ctx, address);
  await usePrototype(ctx);
  await click(ctx, '[aria-label="Start over"]:not([hidden])');
  const restarted = await activeFrame(ctx);
  ctx.report.ok('Start over restores the first state', restarted.state === 'Chats');

  const old = design + '/' + legacy + '/old-orders';
  await open(ctx, old + '/home');
  await usePrototype(ctx);
  await key(ctx, 'ArrowRight');
  await atPath(ctx, old + '/home');
  await check(ctx, 'old frame leaves all board controls available',
    '[...document.querySelectorAll(".design-step button, .design-fit, .design-board-bar [aria-label=Back]")].every(b => b.getBoundingClientRect().width > 0)');
  await click(ctx, nextButton);
  await atPath(ctx, old + '/detail');
  await click(ctx, '[aria-label="Previous screen"]');
  await atPath(ctx, old + '/home');
  await usePrototype(ctx);
  await hit(ctx, await point(ctx, stage, 0.015, 0.15));
  await key(ctx, 'ArrowRight');
  await atPath(ctx, old + '/detail');
  await key(ctx, 'Escape');
  await atPath(ctx, old);
}

async function cardJourney(ctx) {
  for (const width of [1440, 1010, 702]) {
    await open(ctx, '/', width);
    await click(ctx, '[aria-label="Dashboards"]');
    await click(ctx, '.popover button[aria-label="Design"]');
    await homeReady(ctx);
    await atPath(ctx, design);
    await check(ctx, 'Design occupies the dash card and lights the rail at ' + width,
      '!document.querySelector(".design-card").hidden && document.querySelector("[aria-label=Dashboards]").classList.contains("on") && !document.querySelector(".design-card .card-head") && document.querySelector(".design-menu").hidden');
    await click(ctx, '.design-card [aria-label="Full screen"]');
    await check(ctx, 'Design full screen hides the other panes at ' + width, 'document.querySelector(".pane").hidden && document.querySelector(".lanes-card").hidden');
    for (const theme of ['dark', 'light', 'cosmic']) {
      await ctx.session.eval('document.documentElement.dataset.theme=' + JSON.stringify(theme));
      await check(ctx, 'Design uses the surface token in ' + theme, 'getComputedStyle(document.querySelector(".design-card")).backgroundColor === getComputedStyle(document.documentElement).getPropertyValue("--surface").trim().replace(/#([0-9a-f]{6})/, (_, hex) => "rgb(" + hex.match(/../g).map(a=>parseInt(a,16)).join(", ") + ")")');
    }
    await click(ctx, '.design-card [aria-label="Close"]');
    await atPath(ctx, '/');
    await click(ctx, '[aria-label="Dashboards"]');
    await click(ctx, '.popover button[aria-label="Design"]');
    await homeReady(ctx);
    await click(ctx, '.design-card [aria-label="Close"]');
    await atPath(ctx, '/');
  }
}

async function refreshJourney(ctx) {
  const scratch = ctx.runtime.fixtureScratch;
  const library = path.join(scratch, 'design-library');
  const first = createLibraryReader(library).selected(project).manifest.revision_id;
  const { session } = ctx;
  const init = await session.send('Page.addScriptToEvaluateOnNewDocument', { source: `
    const nativeFetch = window.fetch.bind(window);
    let failed = false;
    window.fetch = (resource, ...args) => {
      if (resource === '/api/designs' && !failed) {
        failed = true;
        return Promise.resolve(new Response(null, {status:503}));
      }
      return nativeFetch(resource, ...args);
    };
  ` });
  try {
    await open(ctx, design);
    await wait(ctx, 'document.querySelector(".design-empty")?.textContent.includes("Design did not load")', 'failed first load');
    await session.send('Page.removeScriptToEvaluateOnNewDocument', { identifier: init.identifier });
    await click(ctx, '[title="Try again"]');
    await homeReady(ctx);
    const newer = await stageFixture(scratch, { generation: 'b', additional: false });
    await wait(ctx, `!!document.querySelector('.design-tile[title="Delivery update"] .design-unread')`, 'new design appears on Home', 15000);
    rollback({ library, project, revision: first });
    // The server notices a selection change on its next scan; open the board once it lists the first version.
    await wait(ctx, `fetch('/api/designs').then(r => r.json()).then(c => c.projects.some(p => p.id === ${JSON.stringify(project)} && p.sync === 'verified' && p.revision_id === ${JSON.stringify(first)}))`, 'first version listed again', 15000);
    await open(ctx, design + route + '/' + prototype);
    await activeFrame(ctx);
    const camera = await session.eval(cameraExpression);
    rollback({ library, project, revision: newer.revision });
    await wait(ctx, '!document.querySelector(".design-update").hidden', 'new board version pill', 15000);
    await check(ctx, 'board keeps its prior content until Show', 'document.querySelector(".design-note").innerText === "Delivery note"');
    await click(ctx, '[aria-label="Show new version"]');
    await check(ctx, 'Show keeps camera and selected screen', cameraExpression + ' === ' + JSON.stringify(camera) + ' && !!document.querySelector(".is-current[data-view=prototype]")');
    await check(ctx, 'Show uses the published board', 'document.querySelector(".design-note").innerText === "New delivery note"');
  } finally {
    await session.send('Page.removeScriptToEvaluateOnNewDocument', { identifier: init.identifier }).catch(() => {});
    rollback({ library, project, revision: first });
  }
}

async function touch(ctx, type, points) {
  await ctx.session.send('Input.dispatchTouchEvent', { type, touchPoints: points.map(([x, y], id) => ({ x, y, id })) });
}

async function gestureState(ctx, points) {
  return ctx.session.eval(`(() => {
    const stage = document.querySelector('.design-stage');
    const world = document.querySelector('.design-world');
    const bounds = stage.getBoundingClientRect().toJSON();
    const matrix = new DOMMatrixReadOnly(getComputedStyle(world).transform);
    return {
      width: innerWidth,
      bounds,
      scale: matrix.a,
      x: matrix.e,
      y: matrix.f,
      points: ${JSON.stringify(points)}.map(([x, y]) => {
        const target = document.elementFromPoint(x, y);
        return { x, y, target: target?.className, onStage: stage.contains(target) };
      }),
      pointers: window.designPointerTrace.slice(),
    };
  })()`);
}

async function traceGestures(ctx) {
  await ctx.session.eval(`(() => {
    window.designPointerTrace = [];
    const stage = document.querySelector('.design-stage');
    for (const type of ['pointerdown','pointermove','pointerup','pointercancel','gotpointercapture','lostpointercapture']) {
      document.addEventListener(type, event => {
        if (window.designPointerTrace.length >= 40) return;
        window.designPointerTrace.push({
          type, id: event.pointerId, button: event.button, buttons: event.buttons,
          pointer: event.pointerType, primary: event.isPrimary, x: event.clientX, y: event.clientY,
          target: event.target.className, onStage: stage.contains(event.target),
        });
      }, { capture: true });
    }
  })()`);
}

async function checkGesture(ctx, width, kind, start, end) {
  await ctx.session.eval('window.designPointerTrace.length=0');
  const before = await gestureState(ctx, start);
  let passed = false;
  try {
    await touch(ctx, 'touchStart', start);
    await touch(ctx, 'touchMove', end);
    // Release a stopped pan so Chrome does not treat the next tap as a fling cancel.
    if (kind === 'pan') await ctx.cdp.sleep(100);
    await touch(ctx, 'touchEnd', []);
    const deltaScale = 'Math.abs(m.a-(' + before.scale + '))';
    const deltaPosition = 'Math.hypot(m.e-(' + before.x + '),m.f-(' + before.y + '))';
    const assertion = kind === 'pinch' ? deltaScale + ' > 0.001' :
      deltaPosition + ' > 0.5 && ' + deltaScale + ' < 0.001';
    await wait(ctx, `(() => {
      const world = document.querySelector('.design-world');
      const m = new DOMMatrixReadOnly(getComputedStyle(world).transform);
      return ${assertion};
    })()`, 'phone ' + kind + ' changes ' + (kind === 'pinch' ? 'scale' : 'translation') + ' at ' + width, 3000);
    passed = true;
  } finally {
    const after = await gestureState(ctx, end);
    ctx.report.note('E6 ' + width + ' ' + kind + ' ' + JSON.stringify({ passed, before, after }));
  }
}

async function phoneWidth(ctx, width) {
  const phoneAddress = design + '/' + project + '/phone-orders';
  await ctx.session.send('Page.addScriptToEvaluateOnNewDocument', { source: `
    (() => {
      window.designPullRequests = 0;
      const original = fetch.bind(window);
      window.fetch = (url, ...args) => {
        if (url === '/api/designs') window.designPullRequests++;
        return original(url, ...args);
      };
    })()
  ` });
  await open(ctx, phoneAddress, width);
  await boardReady(ctx);
  await check(ctx, 'phone fits the board and only shows fit in the zoom pill at ' + width,
    'document.querySelector(".design-card").classList.contains("design-phone") && !document.querySelector(".is-current") && [...document.querySelectorAll(".design-zoom button")].filter(b=>b.getBoundingClientRect().width>0).length===1');
  const a = await point(ctx, stage, 0.11, 0.42);
  const b = await point(ctx, stage, 0.75, 0.42);
  await traceGestures(ctx);
  await checkGesture(ctx, width, 'pinch', [[a.x, a.y], [b.x, b.y]], [[a.x - 20, a.y], [b.x + 25, b.y]]);
  await checkGesture(ctx, width, 'pan', [[a.x, a.y]], [[a.x + 32, a.y + 35]]);
  await click(ctx, '.design-fit');
  await ctx.cdp.sleep(350);
  const framePoint = await point(ctx, '[data-view="' + phone + '"] .design-screen-hit');
  await touch(ctx, 'touchStart', [[framePoint.x, framePoint.y]]);
  await touch(ctx, 'touchEnd', []);
  await atPath(ctx, phoneAddress + '/' + phone);
  await click(ctx, nextButton);
  await atPath(ctx, phoneAddress + '/phone-detail');
  await click(ctx, screensButton);
  await check(ctx, 'phone screen list opens at ' + width, '!document.querySelector(".design-outline").hidden');
  await ctx.session.screenshot(path.join(ctx.report.dir, 'next-design-phone-' + width + '.png'));
  await click(ctx, backButton);
  await homeReady(ctx);
  await ctx.session.eval('window.designPullRequests=0');
  const start = await point(ctx, '.design-home', 0.5, 0.20);
  await touch(ctx, 'touchStart', [[start.x, start.y]]);
  await touch(ctx, 'touchMove', [[start.x, start.y + 140]]);
  await touch(ctx, 'touchEnd', []);
  await wait(ctx, 'window.designPullRequests === 1', 'pull down refreshes Home at ' + width);
  await narrowSearch(ctx, width);
}

async function phoneJourney(ctx) {
  // Give each width its own input state. On a reused target, Chrome accepted
  // touch commands after the resize and navigation but delivered no pointers.
  for (const width of [440, 390]) {
    const address = 'about:blank#design-phone-' + width;
    const { targetId } = await ctx.session.send('Target.createTarget', { url: address });
    let page;
    try {
      page = await ctx.cdp.connect(ctx.cdpPort, {
        match: new RegExp('design-phone-' + width), excludeTargetId: ctx.session.target.id,
      });
      assert.equal(page.target.id, targetId, 'owned phone browser target');
      await page.send('Page.bringToFront');
      await phoneWidth({ ...ctx, session: page }, width);
    } finally {
      page?.close();
      assert.ok((await ctx.session.send('Target.closeTarget', { targetId })).success, 'phone target closed');
    }
  }
}

async function linkAddresses(ctx) {
  for (const [address, expected] of [
    [design, design],
    [design + route, design + route],
    [design + route + '/prototype#old-fragment', design + route + '/prototype'],
    [design + route + '/missing', design + route],
    [design + '/delivery/missing', design],
  ]) {
    await open(ctx, address);
    if (expected === design) await homeReady(ctx);
    else await boardReady(ctx);
    await atPath(ctx, expected);
    await check(ctx, 'canonical workspace address and shipped assets for ' + address,
      `!location.hash && !!window.cc && !!document.querySelector('link[href="/next/style.css"]') && performance.getEntriesByType("resource").some(x=>x.name.endsWith("/next/bundle.js"))`);
  }
  const screenAddress = design + route + '/prototype';
  await open(ctx, screenAddress);
  await boardReady(ctx);
  await ctx.session.send('Page.reload');
  await wait(ctx, 'performance.getEntriesByType("navigation")[0]?.type === "reload"', 'Design screen reload');
  await boardReady(ctx);
  await atPath(ctx, screenAddress);
}

async function designServer(ctx, token = null) {
  const profile = path.join(ctx.runtime.fixtureScratch, 'next-design-identity.cjs');
  const library = path.join(ctx.runtime.fixtureScratch, 'design-library');
  fs.writeFileSync(profile, 'module.exports=' + JSON.stringify({ dashboards: { designLibraryRoot: library } }));
  const args = token ? [profile, token] : [profile];
  const proc = fork(path.join(__dirname, 'next_design_identity_child.cjs'), args, { stdio: ['ignore', 'ignore', 'inherit', 'ipc'] });
  const { stopOwnedProcess } = require('../web_gate');
  try {
    const [ready] = await Promise.race([
      once(proc, 'message'),
      once(proc, 'exit').then(() => { throw new Error('Design fixture exited before bind'); }),
    ]);
    assert.ok(Number.isInteger(ready.port));
    const origin = 'http://127.0.0.1:' + ready.port;
    // A new server lists projects as pending until it has verified them in the background.
    const headers = token ? { cookie: 'pentacle_web=' + createHash('sha256').update(fs.readFileSync(token, 'utf8').trim()).digest('hex') } : fixtureIdentity;
    for (const end = Date.now() + 15000; ;) {
      const listing = await fetch(origin + '/api/designs', { headers }).then(r => r.ok ? r.json() : null, () => null);
      if (listing?.projects.length && listing.projects.every(p => p.sync === 'verified')) break;
      if (Date.now() > end) throw new Error('Design fixture did not verify its library');
      await new Promise(resolve => setTimeout(resolve, 100));
    }
    return { proc, origin };
  } catch (error) {
    await stopOwnedProcess(proc);
    throw error;
  }
}

async function standalone(ctx) {
  const tokenFile = path.join(ctx.runtime.fixtureScratch, 'design-fixture-token');
  fs.writeFileSync(tokenFile, 'synthetic-design-fixture', { mode: 0o600 });
  const { stopOwnedProcess } = require('../web_gate');
  const token = await designServer(ctx, tokenFile);
  try {
    const login = await fetch(token.origin + '/login', {
      method: 'POST', redirect: 'manual', body: new URLSearchParams({ token: 'synthetic-design-fixture' }),
    });
    assert.equal(login.status, 302);
    const cookie = login.headers.get('set-cookie').split(';', 1)[0];
    const options = { redirect: 'manual', headers: { cookie } };
    const [shell, standalone] = await Promise.all([
      fetch(token.origin + '/', options),
      fetch(token.origin + embed + route + '/' + prototype, options),
    ]);
    ctx.report.ok('same valid token cookie opens normal Next and gets standalone 404', shell.status === 200 && standalone.status === 404);
  } finally {
    await stopOwnedProcess(token.proc);
  }
  const { proc, origin } = await designServer(ctx);
  const { session } = ctx;
  const events = [];
  function record(raw) {
    let event;
    try { event = JSON.parse(raw); } catch { return; }
    if (event.method === 'Network.webSocketCreated') {
      const socket = new URL(event.params.url);
      if (socket.host === new URL(origin).host) events.push(socket.pathname);
    }
  }
  session.ws.on('message', record);
  try {
    const rejected = await fetch(origin + embed + route + '/' + prototype);
    ctx.report.ok('fixture identity is required', rejected.status === 401);
    for (const invalid of [embed + '/', embed + '/delivery', embed + route + '?x=1', embed + route + '/%70rototype']) {
      const reply = await fetch(origin + invalid, { headers: fixtureIdentity });
      ctx.report.ok('identity rejects malformed standalone address ' + invalid, reply.status === 404);
    }
    await session.send('Network.enable');
    await session.send('Network.setExtraHTTPHeaders', { headers: fixtureIdentity });
    for (const width of [390, 834]) {
      for (const [address, expected] of [
        [embed, embed],
        [embed + route, embed + route],
        [embed + route + '/' + prototype + '#old', embed + route + '/' + prototype],
        [embed + route + '/missing', embed + route],
        [embed + '/delivery/missing', embed],
      ]) {
        await open(ctx, address, width, origin);
        if (expected === embed) await homeReady(ctx);
        else await boardReady(ctx);
        await atPath(ctx, expected);
        await check(ctx, 'standalone fills the viewport with cosmic phone styling at ' + width + ' ' + address,
          'document.documentElement.dataset.theme==="cosmic" && document.querySelector("#app").classList.contains("design-phone") && document.querySelector("#app").clientWidth===innerWidth && document.querySelector("#app").clientHeight===innerHeight && !location.hash && !window.cc && !document.querySelector(".rail,.design-card-actions,form")');
        if (address === embed && width === 390) {
          await click(ctx, filterButton);
          await click(ctx, choice('Archive'));
          await check(ctx, 'the app page filters by project', `${tileNames} === 'Old orders'`);
          await key(ctx, 'Escape');
          await narrowSearch(ctx, 'embed-' + width);
        }
        if (expected.endsWith('/' + prototype)) {
          await activeFrame(ctx);
          await check(ctx, 'standalone uses the existing prepared document policy and same-origin assets',
            `(() => {
              const frame = document.querySelector('iframe.design-live');
              const resources = performance.getEntriesByType('resource');
              return frame.getAttribute('sandbox') === 'allow-scripts' && frame.srcdoc.includes("connect-src 'none'") &&
                resources.every(item => new URL(item.name).origin === location.origin) &&
                resources.some(item => item.name.endsWith('/next/design-embed.bundle.js')) &&
                resources.some(item => item.name.includes('/design-media/')) &&
                resources.some(item => item.name.includes('/api/designs/'));
            })()`);
          await session.screenshot(path.join(ctx.report.dir, 'next-design-embed-screen-' + width + '.png'));
          const history = await session.eval('window.history.length');
          await click(ctx, '[aria-label="Previous screen"]');
          await atPath(ctx, embed + route + '/home');
          await click(ctx, backButton);
          await atPath(ctx, embed);
          await check(ctx, 'standalone navigation replaces history', 'window.history.length === ' + history);
          await session.screenshot(path.join(ctx.report.dir, 'next-design-embed-' + width + '.png'));
        }
      }
    }
    ctx.report.ok('standalone opens no websocket', events.length === 0);
  } finally {
    session.ws.off('message', record);
    await session.send('Network.setExtraHTTPHeaders', { headers: {} });
    await session.send('Network.disable');
    const cleanup = await stopOwnedProcess(proc);
    ctx.report.ok('identity fixture process exited', cleanup.exited && !cleanup.forced, cleanup);
  }
}

const linkAssistant = 'link-fixture:assistant';
const linkChat = 'link-fixture:review';
const linkSelector = path => `[data-next-design-link="${path}"]`;
const pin = (pathname, revision) => `${pathname}?rev=${revision}`;
const pinnedPhone = pin(design + '/' + project + '/phone-orders/' + phone, 'f'.repeat(64));

async function seedDesignLinks(ctx, { includePicture = false, holdAttachments = false } = {}) {
  if (ctx.fixture) {
    await wait(ctx, `window.PentacleChatStore?.getState().sessions.some(
      row => row.stream_id === ${JSON.stringify(ctx.fixture.streamId)})`, 'workspace snapshot before link seed');
  }
  const { revision } = await ctx.runtime.nextDesignFixture;
  const pngKey = createHash('sha256').update(PNG).digest('hex');
  const target = (design_id, view_id) => ({ project_id: project, design_id, ...(view_id ? { view_id } : {}) });
  const link = (target, title, revision_id = revision) => ({
    dashboard: 'design', ...(target ? { target, revision_id, title, subtitle: label } : {}),
  });
  const session = (stream_id, session_name, session_kind, display_name) => ({
    stream_id, session_name, session_kind, display_name, host: 'link-fixture', visibility: 'default',
    provider: session_kind === 'assistant_composite' ? 'composite' : 'codex',
    online: true, draft: '', last_text: '', last_kind: 'ASSIST',
    last_activity: '2026-01-01T12:00:00Z',
  });
  const sessions = [
    session(linkAssistant, 'assistant', 'assistant_composite', 'Assistant'),
    session(linkChat, 'review', 'session', 'Design review fixture'),
  ];
  const event = (seq, stream, dashboard_link, withoutAttachment = false) => ({
    stream_id: stream, host: 'link-fixture', session_id: stream, session_name: stream.split(':')[1],
    kind: 'ASSIST', provider: 'codex', daemon_seq: seq, timestamp: '2026-01-01T12:00:00Z',
    text: seq === 1 ? 'Review the order prototype.' : '',
    raw: { dashboard_link },
    ...(withoutAttachment ? {} : { attachments: [{ mime: 'image/png', key: pngKey, bytes: PNG.length }] }),
  });
  const events = [
    event(1, linkAssistant, link(target('delivery-board', prototype), 'Order prototype')),
    event(2, linkAssistant, link(null), true),
    event(3, linkAssistant, link(target('delivery-board', 'missing-screen'), 'Removed screen')),
    event(4, linkAssistant, link(target('missing-board'), 'Removed board')),
    event(5, linkChat, link(target('phone-orders', phone), 'Phone order', 'f'.repeat(64))),
  ];
  if (includePicture) {
    const ordinary = event(6, linkAssistant);
    ordinary.attachments[0].filename = 'slot-switch-fixture.png';
    events.push(ordinary);
  }
  const image = PNG.toString('base64');
  await ctx.session.eval(`(() => {
    const previous = window.cc.chatFetchBlob;
    // Attachment fallbacks (missing screen and board) can hydrate after the recorded preview has loaded.
    const held = ${holdAttachments} ? new Promise(resolve => { window.__releaseDesignAttachments = resolve; }) : null;
    window.cc.chatFetchBlob = key => key === ${JSON.stringify(pngKey)}
      ? Promise.resolve(held).then(() => ({ ok: true, content_b64: ${JSON.stringify(image)} })) : previous(key);
    window.PentacleChatStore.applyFrame({type:'snapshot', sessions:${JSON.stringify(sessions)}, events:[], drafts:{}});
    for (const event of ${JSON.stringify(events)}) window.PentacleChatStore.applyFrame({type:'chat.event', event});
    return true;
  })()`);
}

async function pictureDesignSwitch(ctx) {
  const { revision } = await ctx.runtime.nextDesignFixture;
  const pinnedScreen = pin(design + route + '/' + prototype, revision);
  const preview = '.pane ' + linkSelector(pinnedScreen);
  const thumbnail = '.pane .slot-chat-media-button[data-next-picture][aria-label="slot-switch-fixture.png"]';
  const picture = '.picture-card:not([hidden])';
  const visibleDesign = '.design-card:not([hidden])';
  const mark = selector => `document.querySelector('${selector}').getAttribute('aria-pressed') === 'true'`;
  await open(ctx, '/');
  await seedDesignLinks(ctx, { includePicture: true });
  await wait(ctx, `document.querySelector('${thumbnail} img')?.naturalWidth > 0 &&
    document.querySelector('${preview} img')?.naturalWidth > 0`, 'ordinary and Design previews decoded');
  await click(ctx, thumbnail);
  await check(ctx, 'the ordinary picture opens in the shared slot',
    `!!document.querySelector('${picture}') && !document.querySelector('${visibleDesign}') && ${mark(thumbnail)}`);
  await click(ctx, preview);
  await atPath(ctx, pinnedScreen);
  await boardReady(ctx);
  await check(ctx, 'typed Design takes the slot and clears the picture',
    `!!document.querySelector('${visibleDesign} .design-screen.is-current[data-view="${prototype}"]') &&
      ${mark(preview)} && !(${mark(thumbnail)}) && !document.querySelector('${picture}') &&
      !document.querySelector('.picture-image').hasAttribute('src')`);
  await click(ctx, thumbnail);
  await atPath(ctx, '/');
  await wait(ctx, `document.querySelector('${picture} .picture-image')?.naturalWidth > 0`, 'picture decoded after switching');
  await check(ctx, 'the picture takes the slot and clears the Design selection',
    `!document.querySelector('${visibleDesign}') && !(${mark(preview)}) && ${mark(thumbnail)}`);
  await click(ctx, thumbnail);
  await check(ctx, 'closing the picture restores the source chat',
    `!document.querySelector('${picture}') && !document.querySelector('${visibleDesign}') &&
      !document.querySelector('.pane').hidden && !(${mark(thumbnail)})`);
}

async function designLinkJourney(ctx) {
  const { revision } = await ctx.runtime.nextDesignFixture;
  const pinnedScreen = pin(design + route + '/' + prototype, revision);
  const preview = linkSelector(pinnedScreen);
  for (const width of [1440, 1010, 702]) {
    await open(ctx, '/', width);
    await seedDesignLinks(ctx);
    await wait(ctx, `document.querySelector('${preview} img')?.naturalWidth > 0`, 'recorded preview loaded');
    await check(ctx, `preview caption, titles and size at ${width} px`, `(() => {
      const card = document.querySelector('${preview}');
      const size = card.getBoundingClientRect().width;
      return innerWidth === ${width} && size > 0 && size <= 296.5 &&
        card.closest('article.slot-chat-row').textContent.includes('Review the order prototype.') &&
        card.querySelector('strong').textContent === 'Order prototype' &&
        card.textContent.includes('Design · Delivery board') &&
        new URL(card.querySelector('img').src).pathname.includes('/design-preview/');
    })()`);
  }
  await ctx.session.send('Emulation.setDeviceMetricsOverride', { width: 1440, height: 900, deviceScaleFactor: 1, mobile: false });
  await click(ctx, preview);
  await atPath(ctx, pinnedScreen);
  await boardReady(ctx);
  await check(ctx, 'Assistant and the selected screen are visible, with the link outlined',
    `!document.querySelector('.pane').hidden &&
      document.querySelector('${preview}').getAttribute('aria-pressed') === 'true' &&
      !!document.querySelector('.design-screen.is-current[data-view="${prototype}"]')`);
  await click(ctx, '.design-step [aria-label="Previous screen"]');
  await atPath(ctx, pin(design + route + '/home', revision));
  await check(ctx, 'stepping clears the outline', `document.querySelector('${preview}').getAttribute('aria-pressed') === 'false'`);
  await click(ctx, preview);
  await atPath(ctx, pinnedScreen);
  await click(ctx, preview);
  await atPath(ctx, '/');
  await check(ctx, 'second click closes the exact target', 'document.querySelector(".design-card").hidden');

  const missingScreen = pin(design + route + '/missing-screen', revision);
  await click(ctx, linkSelector(missingScreen));
  await atPath(ctx, missingScreen);
  await wait(ctx, 'document.querySelector(".design-home").textContent.includes("requested board or screen is unavailable")', 'missing saved screen');
  // The unavailable text draws before the catalog arrives; the current-board button needs the catalog.
  await wait(ctx, '!!document.querySelector(".design-current-board")', 'current board button');
  await check(ctx, 'current fallback names the board', 'document.querySelector(".design-current-board").textContent === "Open current board: Delivery board"');
  await click(ctx, '.design-current-board');
  await atPath(ctx, design + route);
  await boardReady(ctx);
  await check(ctx, 'the explicitly chosen current board has no screen or revision', '!document.querySelector(".design-screen.is-current") && location.search === ""');
  const missingBoard = pin(design + '/' + project + '/missing-board', revision);
  await click(ctx, linkSelector(missingBoard));
  await atPath(ctx, missingBoard);
  await wait(ctx, 'document.querySelector(".design-home").textContent.includes("requested board or screen is unavailable")', 'missing saved board');
  await check(ctx, 'a missing saved board retains its unavailable address',
    'document.querySelector(".design-home").textContent.includes("requested board or screen is unavailable") && !document.querySelector(".design-grid")');
  await click(ctx, '.design-card [aria-label="Close"]');
  await click(ctx, linkSelector(design));
  await atPath(ctx, design);
  await homeReady(ctx);
  await click(ctx, linkSelector(design));
  await atPath(ctx, '/');

  await openLinkedChat(ctx.session, linkChat);
  const phonePreview = linkSelector(pinnedPhone);
  await wait(ctx, `document.querySelector('${phonePreview} img')?.src.startsWith('data:image/png') &&
    document.querySelector('${phonePreview} img').naturalWidth > 0`, 'attached PNG fallback');
  await click(ctx, phonePreview);
  await atPath(ctx, pinnedPhone);
  await wait(ctx, 'document.querySelector(".design-home").textContent.includes("revision is no longer available")', 'missing saved phone revision');
  await wait(ctx, '!!document.querySelector(".design-current-board")', 'current board button on the phone revision');
  await check(ctx, 'the unavailable phone revision names its current board', 'document.querySelector(".design-current-board").textContent === "Open current board: Phone orders"');
  await click(ctx, '.design-current-board');
  await boardReady(ctx);
  await check(ctx, 'Design follows the other chat while Assistant steps aside',
    `document.querySelector('.pane').hidden && !document.querySelector('.card:not(.design-card):not(.lanes-card)').hidden`);
  await click(ctx, '.design-card [aria-label="Close"]');
  await check(ctx, 'Assistant returns after Design closes', '!document.querySelector(".pane").hidden');

  await ctx.session.send('Page.navigate', { url: ctx.url });
  await wait(ctx, 'document.readyState === "complete" && !!document.getElementById("session-list")', 'old web workspace');
  await seedDesignLinks(ctx);
  await check(ctx, 'the same event in the old web bundle remains caption plus ordinary image', `(() => {
    const element = document.createElement('div');
    window.PentacleChatView.renderStreamTranscript(${JSON.stringify(linkAssistant)}, element);
    return !element.querySelector('[data-next-design-link]') && !!element.querySelector('.slot-chat-media-img') &&
      element.textContent.includes('Review the order prototype.');
  })()`);
}

async function designLinkPhone(ctx) {
  const { revision } = await ctx.runtime.nextDesignFixture;
  const pinnedScreen = pin(design + route + '/' + prototype, revision);
  await open(ctx, '/', 440);
  await seedDesignLinks(ctx, { holdAttachments: true });
  const selector = linkSelector(pinnedScreen);
  await wait(ctx, `document.querySelector('${selector} img')?.naturalWidth > 0`, 'phone Design preview');
  // The attachment-fallback previews land after the recorded one; the transcript keeps a reader at the latest.
  await ctx.session.eval('window.__releaseDesignAttachments(), true');
  // Tap only once every preview has settled and the keep-at-latest scroll has run.
  await wait(ctx, `[...document.querySelectorAll('.pane .next-design-preview-image')].every(well =>
    !well.hidden && well.querySelector('img').complete && well.querySelector('img').naturalWidth > 0)`, 'phone Design previews settled');
  await ctx.session.eval(`document.querySelector('${selector}').scrollIntoView({ block: 'center' })`);
  await ctx.session.eval('new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))))');
  await ctx.session.send('Emulation.setTouchEmulationEnabled', { enabled: true, maxTouchPoints: 1 });
  try {
    const pt = await point(ctx, selector, 0.5, 0.85);
    assert.ok(await ctx.session.eval(`document.elementFromPoint(${pt.x}, ${pt.y})?.closest('${selector}') !== null`),
      'the tap point is on the Design preview');
    await touch(ctx, 'touchStart', [[pt.x, pt.y]]);
    await touch(ctx, 'touchEnd', []);
    await atPath(ctx, pinnedScreen);
    await boardReady(ctx);
    await check(ctx, 'one tap opens the full-width Design screen', `innerWidth === 440 &&
      document.querySelector('.pane').hidden &&
      document.querySelector('.design-card').getBoundingClientRect().width === 440 &&
      !!document.querySelector('.design-screen.is-current[data-view="${prototype}"]')`);
  } finally {
    await ctx.session.send('Emulation.setTouchEmulationEnabled', { enabled: false });
  }
  await click(ctx, '.design-card [aria-label="Close"]');
  await atPath(ctx, '/');
  await check(ctx, 'closing Design restores the phone chat', '!document.querySelector(".pane").hidden');
}

// E1–E3: a board of forty web screens opened at one screen. Requests are read
// from the browser; a response from its cache is not a request to the server.
async function stageLoadBoard(scratch, changed = '') {
  const { revision } = require('../../fixtures/design_library.cjs');
  const { publishRevision } = require('../../../lib/design_library.cjs');
  const ids = Array.from({ length: 40 }, (_, i) => 's' + i), page = id => `<!doctype html><html><body><h1>Screen ${id}${id === 's5' ? changed : ''}</h1></body></html>`;
  const staged = await revision(path.join(scratch, 'next-design-load-' + (changed || 'a')), {
    id: 'load', thumbnails: view => view.id + (view.id === 's5' ? changed : ''), stills: view => view.id + (view.id === 's5' ? changed : ''),
    configure(drop, payload) {
      const first = drop.views[0];
      for (const id of ids) fs.writeFileSync(path.join(payload, id + '.html'), page(id));
      drop.title = 'Load';
      drop.files = require('../../../lib/design_library.cjs').inventory(payload);
      drop.views = ids.map(id => ({ ...first, id, title: 'Screen ' + id, entry: id + '.html', viewport: { width: 1440, height: 900 } }));
      drop.designs = [{ id: 'load-board', title: 'Load board', nodes: ids.map(view => ({ type: 'screen', view })) }];
    },
  });
  publishRevision({ dir: staged.dir, library: path.join(scratch, 'design-library') });
  return staged.manifest;
}

async function loadBoard(ctx) {
  const { session } = ctx, address = design + '/load/load-board/s5';
  const manifest = await stageLoadBoard(ctx.runtime.fixtureScratch);
  await wait(ctx, `fetch('/api/designs').then(r => r.json()).then(c => c.projects.some(p => p.id === 'load' && p.sync === 'verified' && p.revision_id === ${JSON.stringify(manifest.revision_id)}))`, 'load board verified', 15000);
  const digest = file => manifest.files.find(f => f.path === file).sha256;
  const named = new Map(manifest.views.flatMap(view => [
    [`/design-media/load/sha256/${digest(view.screenshots[0].path)}.png`, view.id + ' picture'],
    [`/design-media/load/sha256/${digest(view.thumbnail.path)}.webp`, view.id + ' thumbnail'],
    [`/api/designs/load/sha256/${digest(view.prepared)}`, view.id + ' document'],
  ]));
  // A request answered from the memory or disk cache never reaches the server.
  const fetched = [], requested = [], fromCache = new Set(), pending = new Map();
  // Every Design request with its start and end (ms since the trace's zero, set at each open) and how the answer was served, so a failed check can say what the hosted runner did.
  const trace = new Map();
  let zero = Date.now(), zeroOpen = 1;
  const since = () => Date.now() - zero;
  let changedAt = Date.now();
  const record = raw => {
    let event; try { event = JSON.parse(raw); } catch { return; }
    if (event.method === 'Network.loadingFinished' || event.method === 'Network.loadingFailed') {
      const row = trace.get(event.params.requestId);
      if (row) { row.end = since(); if (event.method === 'Network.loadingFailed') row.failed = event.params.errorText || true; else row.bytes = event.params.encodedDataLength; }
      if (pending.delete(event.params.requestId)) changedAt = Date.now();
      return;
    }
    if (event.method === 'Network.requestWillBeSent') {
      const where = new URL(event.params.request.url).pathname;
      if (named.has(where)) requested.push(named.get(where));
      if (/^\/(design-media|api\/designs)\//.test(where)) trace.set(event.params.requestId, { name: named.get(where) || where, start: since(), open: zeroOpen });
      if (/^\/(design-media|api\/designs)\//.test(where)) { pending.set(event.params.requestId, where); changedAt = Date.now(); }
      return;
    }
    if (event.method === 'Network.requestServedFromCache') { fromCache.add(event.params.requestId); const row = trace.get(event.params.requestId); if (row) row.memory = true; return; }
    if (event.method !== 'Network.responseReceived') return;
    const where = new URL(event.params.response.url);
    if (!/^\/(design-media|api\/designs)\//.test(where.pathname)) return;
    const response = event.params.response;
    const row = trace.get(event.params.requestId);
    if (row) Object.assign(row, { status: response.status, disk: !!response.fromDiskCache, worker: !!response.fromServiceWorker, cacheControl: (response.headers || {})['cache-control'] || (response.headers || {})['Cache-Control'] || null });
    fetched.push({ id: event.params.requestId, name: named.get(where.pathname) || where.pathname, cached: !!(response.fromDiskCache || response.fromServiceWorker) });
  };
  const fromServer = () => fetched.filter(entry => !entry.cached && !fromCache.has(entry.id)).map(entry => entry.name);
  // The board asks for its nearby thumbnails only after the current screen's
  // picture and document end, a separate step that can start late on a slow
  // runner: every screen within one viewport of the stage has its picture, and
  // every picture has loaded (2 px inside the board's own bounds).
  const pictured = `(() => {
    const stage = document.querySelector('.design-stage'), box = stage.getBoundingClientRect();
    const w = stage.clientWidth, h = stage.clientHeight, x0 = box.left + stage.clientLeft, y0 = box.top + stage.clientTop;
    const near = [...document.querySelectorAll('.design-screen')].filter(node => {
      const r = node.getBoundingClientRect();
      return r.right - x0 > 2 - w && r.left - x0 < 2 * w - 2 && r.bottom - y0 > 2 - h && r.top - y0 < 2 * h - 2;
    });
    return near.length > 0 && near.every(node => node.querySelector('img.design-still')) &&
      [...document.querySelectorAll('.design-screen img.design-still')].every(image => image.complete);
  })()`;
  // A picture still loading when the board opens again is not in the cache yet;
  // wait until every Design request has ended and none started for half a second.
  const settled = async () => {
    await wait(ctx, pictured, 'nearby pictures loaded', 15000);
    await new Promise(resolve => setTimeout(resolve, 1500));
    const deadline = Date.now() + 15000;
    while (pending.size || Date.now() - changedAt < 500) {
      assert.ok(Date.now() < deadline, `Design requests still loading after 15 s: ${[...pending.values()].join(', ')}`);
      await new Promise(resolve => setTimeout(resolve, 100));
    }
  };
  const sharp = `(() => { const image = document.querySelector('.is-current[data-view="s5"] .design-still-full'); return !!image && image.complete && image.naturalWidth > 0; })()`;
  session.ws.on('message', record);
  try {
    await session.send('Network.enable');
    await session.send('Network.clearBrowserCache');
    requested.length = 0;
    zero = Date.now(); zeroOpen = 1;
    await open(ctx, address);
    await boardReady(ctx);
    await wait(ctx, sharp, 'current screen sharp');
    // The screens in view when the board first draws.
    const visibleNow = await session.eval(`JSON.stringify((() => {
      const stage = document.querySelector('.design-stage').getBoundingClientRect();
      return [...document.querySelectorAll('.design-screen')].filter(node => {
        const r = node.getBoundingClientRect();
        return r.right > stage.left && r.left < stage.right && r.bottom > stage.top && r.top < stage.bottom;
      }).map(node => node.dataset.view);
    })())`);
    await wait(ctx, `!!document.querySelector('[data-view="s1"] img')`, 'nearby thumbnails');
    await settled();
    // Every picture or document request names a hash address of the board; none goes by revision.
    const unnamed = fromServer().filter(name => name.startsWith('/'));
    ctx.report.ok('E1 every picture and document is asked for by hash', unnamed.length === 0, unnamed.join(', '));
    const first = fromServer().filter(name => name.startsWith('s'));
    // A screen further than one viewport from the visible area of the stage.
    const distant = new Set(JSON.parse(await session.eval(`JSON.stringify((() => {
      const stage = document.querySelector('.design-stage').getBoundingClientRect();
      return [...document.querySelectorAll('.design-screen')].filter(node => {
        const r = node.getBoundingClientRect();
        return r.right <= stage.left - stage.width || r.left >= stage.right + stage.width || r.bottom <= stage.top - stage.height || r.top >= stage.bottom + stage.height;
      }).map(node => node.dataset.view);
    })())`)));
    // The count depends on the stage's width: the 480 wide Lanes card leaves the board 508 wide at 1440, where it was 644 beside the old 344 card, so about 16 of the 40 screens are distant rather than 20. A dozen still show that far screens exist to be left unrequested.
    ctx.report.ok('E1 the board has screens further than one viewport', distant.size >= 12, [...distant].join(', '));
    const far = first.filter(name => distant.has(name.split(' ')[0]));
    const inView = JSON.parse(visibleNow), outside = requested.findIndex(name => !inView.includes(name.split(' ')[0]));
    const before = outside === -1 ? requested : requested.slice(0, outside);
    ctx.report.ok('E1 the screen’s picture and document are requested before any picture out of view', before.includes('s5 picture') && before.includes('s5 document'), requested.join(', '));
    ctx.report.ok('E1 no picture for a screen further than one viewport', far.length === 0, far.join(', '));
    ctx.report.ok('E1 the screen’s picture and document are requested', first.includes('s5 picture') && first.includes('s5 document'), first.join(', '));
    ctx.report.ok('E1 pictures of other screens are thumbnails', first.filter(name => !name.startsWith('s5 ')).every(name => name.endsWith('thumbnail')), first.join(', '));
    await check(ctx, 'E1 the screen is sharp', sharp);
    // A thumbnail the browser cannot decode is not kept in its cache, so the reopen below would ask for it again.
    await check(ctx, 'E1 every thumbnail drawn decodes', `(() => { const drawn = [...document.querySelectorAll('.design-screen img.design-still:not(.design-still-full)')]; return drawn.length >= 20 && drawn.every(image => image.complete && image.naturalWidth > 0); })()`);

    fetched.length = 0; pending.clear();
    zero = Date.now(); zeroOpen = 2;
    await open(ctx, address);
    await boardReady(ctx);
    await wait(ctx, sharp, 'current screen sharp again');
    await settled();
    const again = fromServer();
    // What the hosted runner did, said only when the check fails: each request of both opens with its times, how it was served and its cache header, and the stage and every screen's class at the reopen.
    let detail = '';
    if (again.length) {
      const rows = [...trace.values()].filter(row => again.includes(row.name) || row.open === 2).map(row =>
        `${row.open}:${row.name}@${row.start}-${row.end ?? '?'}ms ${row.memory ? 'memory' : row.disk ? 'disk' : row.status || '?'}${row.failed ? ' failed ' + row.failed : ''} ${row.cacheControl || 'no-cache-control'}`);
      const first = [...trace.values()].filter(row => row.open === 1 && again.includes(row.name)).map(row => `${row.name}@${row.start}-${row.end ?? '?'}ms ${row.status || '?'}`);
      const stageNow = await session.eval(`JSON.stringify((() => { const stage = document.querySelector('.design-stage'), box = stage.getBoundingClientRect(), w = stage.clientWidth, h = stage.clientHeight, x0 = box.left + stage.clientLeft, y0 = box.top + stage.clientTop;
        const sizes = [...document.querySelectorAll('.stage > *')].map(n => n.className.split(' ')[0] + ':' + Math.round(n.getBoundingClientRect().width)).join(' ');
        const screens = [...document.querySelectorAll('.design-screen')].map(n => { const r = n.getBoundingClientRect(), l = r.left - x0, t = r.top - y0, rt = r.right - x0, b = r.bottom - y0;
          const cls = rt > 0 && l < w && b > 0 && t < h ? 'visible' : rt > -w && l < 2 * w && b > -h && t < 2 * h ? 'near' : 'far';
          return n.dataset.view + ' ' + cls + (n.querySelector('img.design-still') ? ' pic' : ' nopic'); });
        return { stage: [w, h], inner: [innerWidth, innerHeight], dpr: devicePixelRatio, cards: sizes, screens }; })())`);
      detail = ' | second open requests: ' + rows.join('; ') + ' | the same names on the first open: ' + (first.join('; ') || 'none') + ' | stage ' + stageNow;
    }
    ctx.report.ok('E2 a second open requests no picture and no document', again.length === 0, again.join(', ') + detail);

    const next = await stageLoadBoard(ctx.runtime.fixtureScratch, '-edited');
    await wait(ctx, `fetch('/api/designs').then(r => r.json()).then(c => c.projects.some(p => p.id === 'load' && p.sync === 'verified' && p.revision_id === ${JSON.stringify(next.revision_id)}))`, 'edited board verified', 15000);
    for (const view of next.views) {
      const d = file => next.files.find(f => f.path === file).sha256;
      named.set(`/design-media/load/sha256/${d(view.screenshots[0].path)}.png`, view.id + ' picture');
      named.set(`/design-media/load/sha256/${d(view.thumbnail.path)}.webp`, view.id + ' thumbnail');
      named.set(`/api/designs/load/sha256/${d(view.prepared)}`, view.id + ' document');
    }
    fetched.length = 0; pending.clear();
    await open(ctx, address);
    await boardReady(ctx);
    await wait(ctx, sharp, 'edited screen sharp');
    await settled();
    const refetched = fromServer().sort();
    ctx.report.ok('E3 after one view changes only that view’s pictures and document are fetched', JSON.stringify(refetched) === JSON.stringify(['s5 document', 's5 picture', 's5 thumbnail']), refetched.join(', '));
  } finally {
    session.ws.off('message', record);
    await session.send('Network.disable').catch(() => {});
    fs.rmSync(path.join(ctx.runtime.fixtureScratch, 'design-library', 'projects', 'load'), { recursive: true, force: true });
  }
}

// Reviews as sets and sections on a phone (spec_pentacle__design_fast_reviews_and_sections_2026_12, E1–E4):
// a board of thirty web screens in three sections, and design reviews asked through the gate's own daemon.
const reviewsProject = 'reviews', reviewsBoard = 'big';
const reviewsRoute = '/' + reviewsProject + '/' + reviewsBoard;
const reviewSections = ['Intake', 'Review', 'Ship'];

async function stageReviewsBoard(ctx) {
  const { revision } = require('../../fixtures/design_library.cjs');
  const { publishRevision, inventory } = require('../../../lib/design_library.cjs');
  const scratch = ctx.runtime.fixtureScratch;
  const ids = Array.from({ length: 30 }, (_, i) => 's' + i);
  const staged = await revision(path.join(scratch, 'next-design-reviews'), {
    id: reviewsProject, stills: view => view.id,
    configure(drop, payload) {
      const first = drop.views[0];
      for (const id of ids) fs.writeFileSync(path.join(payload, id + '.html'), `<!doctype html><html><body><h1>Screen ${id}</h1></body></html>`);
      drop.title = 'Reviews';
      drop.files = inventory(payload);
      drop.views = ids.map(id => ({ ...first, id, title: 'Screen ' + id, entry: id + '.html', viewport: { width: 1440, height: 900 } }));
      const nodes = reviewSections.map((title, s) => ({ type: 'section', title, x: s * 7000 - 120, y: -130, w: 4 * 1600 + 240, h: 3 * 1100 + 260 }));
      ids.forEach((view, i) => { const s = Math.floor(i / 10), j = i % 10; nodes.push({ type: 'screen', view, x: s * 7000 + (j % 4) * 1600, y: Math.floor(j / 4) * 1100 }); });
      drop.designs = [{ id: reviewsBoard, title: 'Review board', nodes }];
    },
  });
  publishRevision({ dir: staged.dir, library: path.join(scratch, 'design-library') });
  await wait(ctx, `fetch('/api/designs').then(r => r.json()).then(c => c.projects.some(p => p.id === ${JSON.stringify(reviewsProject)} && p.sync === 'verified' && p.revision_id === ${JSON.stringify(staged.manifest.revision_id)}))`, 'review board verified', 15000);
  return staged.manifest;
}

// A design review asked through the daemon's own prompt.ask, its pictures put in the daemon's blob store first.
async function askReview(ctx, ownedIds, manifest, key, title, views) {
  const H = require('./next_lanes_harness');
  const blobs = path.join(ctx.runtime.fixtureScratch, 'blobs');
  const screens = views.map(view => {
    const body = Buffer.concat([PNG, Buffer.from(key + view)]);
    const sha = createHash('sha256').update(body).digest('hex');
    fs.mkdirSync(path.join(blobs, sha.slice(0, 2)), { recursive: true });
    fs.writeFileSync(path.join(blobs, sha.slice(0, 2), sha), body);
    return { view_id: view, title: 'Screen ' + view, blob: { sha, mime: 'image/png', bytes: body.length }, w: 1440, h: 900 };
  });
  const options = [{ label: `Approve ${views.length} screens`, value: 'approve' }];
  const card = { v: 1, kind: 'review', design: { project_id: reviewsProject, design_id: reviewsBoard, revision_id: manifest.revision_id, label: 'revision 1', screens } };
  const asked = await H.seedQuestion(ctx, ownedIds, { key, title, body: 'Approve these screens or say what to change.', options, card });
  return { ...asked, views };
}

const reviewRow = id => `.nq-row[data-question-id="${id}"]`;
const setShown = views => `JSON.stringify([...document.querySelectorAll('.design-card .design-screen')].map(node => node.dataset.view)) === ${JSON.stringify(JSON.stringify(views))}`;
const storedAnswer = id => `window.cc.promptList({ open: false }).then(reply => reply.questions.find(question => question.question_id === ${JSON.stringify(id)}))`;

async function withReviews(ctx, run) {
  const H = require('./next_lanes_harness');
  const ownedIds = [];
  try { await run(ownedIds); }
  finally {
    await H.cleanupQuestions(ctx, ownedIds, ctx.report);
    fs.rmSync(path.join(ctx.runtime.fixtureScratch, 'design-library', 'projects', reviewsProject), { recursive: true, force: true });
  }
}

// E1: a review opened from the Questions card is its own screens with its answer; approving one from the bar
// closes Design after both receipts; a step keeps the set; Whole board drops it and survives a reload.
async function reviewSetJourney(ctx) {
  const { session } = ctx;
  await withReviews(ctx, async ownedIds => {
    const manifest = await stageReviewsBoard(ctx);
    const first = await askReview(ctx, ownedIds, manifest, 'e1-first', 'Review the intake screens', ['s12', 's3', 's25']);
    const second = await askReview(ctx, ownedIds, manifest, 'e1-second', 'Review the ship screens', ['s21', 's22']);
    await open(ctx, design);
    await homeReady(ctx);
    await click(ctx, '.rail-button[aria-label^="Questions"]');
    await wait(ctx, `!!document.querySelector(${JSON.stringify(reviewRow(first.question_id))})`, 'the review is listed');
    await click(ctx, reviewRow(first.question_id));
    await wait(ctx, "!!document.querySelector('.nq-shot')", 'the review card');
    await click(ctx, '.nq-shot');
    await wait(ctx, setShown(first.views), 'only the review screens in Design');
    await check(ctx, 'E1 the set shows its answer bar and how much of the board it is',
      `!document.querySelector('.design-answer').hidden && document.querySelector('.design-set-count').textContent === '3 of 30 screens' &&
        document.querySelector('.design-board-title').textContent === 'Review the intake screens' && location.search === '?rev=${manifest.revision_id}&set=s12,s3,s25'`);
    await session.screenshot(path.join(ctx.report.dir, 'next-design-review-set-1440.png'));
    await click(ctx, '.design-card ' + nextButton);
    await wait(ctx, `location.pathname.endsWith('/s3') && location.search === '?rev=${manifest.revision_id}&set=s12,s3,s25'`, 'a step keeps the set and revision');
    ctx.report.ok('E1 after a step the address query still holds the set', true, await session.eval('location.pathname + location.search'));
    await click(ctx, '.design-whole');
    await wait(ctx, `document.querySelectorAll('.design-card .design-screen').length === 30`, 'the whole board');
    await check(ctx, 'E1 Whole board opens the board on the same screen and keeps the saved revision',
      `!!document.querySelector('.design-screen.is-current[data-view="s3"]') && location.search === '?rev=${manifest.revision_id}' && location.pathname === ${JSON.stringify(design + reviewsRoute + '/s3')}`);
    await session.send('Page.reload');
    await wait(ctx, 'performance.getEntriesByType("navigation")[0]?.type === "reload"', 'reload');
    await boardReady(ctx);
    await check(ctx, 'E1 a reload opens the whole board at that screen',
      `document.querySelectorAll('.design-card .design-screen').length === 30 && !!document.querySelector('.design-screen.is-current[data-view="s3"]')`);

    // The second review, approved from the bar beside its card.
    await click(ctx, '.rail-button[aria-label^="Questions"]');
    await wait(ctx, `!!document.querySelector(${JSON.stringify(reviewRow(second.question_id))})`, 'the second review is listed');
    await click(ctx, reviewRow(second.question_id));
    await wait(ctx, "!!document.querySelector('.nq-shot')", 'the second review card');
    await click(ctx, '.nq-shot');
    await wait(ctx, setShown(second.views) + " && !document.querySelector('.design-answer').hidden", 'the second set with its bar');
    await session.eval(`window.__receipts = { bar: '', card: '' }; new MutationObserver(() => {
      const bar = document.querySelector('.design-answer-receipt:not([hidden])'), card = document.querySelector('.next-question-sent-label');
      if (bar && !window.__receipts.bar) window.__receipts.bar = bar.textContent;
      if (card && !window.__receipts.card) window.__receipts.card = card.textContent;
    }).observe(document.body, { subtree: true, childList: true, attributes: true }); true`);
    await click(ctx, '.design-answer-approve');
    await wait(ctx, "window.__receipts.bar !== '' && window.__receipts.card !== ''", 'both receipts');
    ctx.report.ok('E1 both receipts show', true, await session.eval('window.__receipts'));
    await session.screenshot(path.join(ctx.report.dir, 'next-design-review-set-receipt-1440.png'));
    await wait(ctx, "document.querySelector('.design-card').hidden", 'Design closes after the receipt');
    await wait(ctx, `!document.querySelector('.next-question-sent-label') && (document.querySelector('.nq-page')?.dataset.questionId === ${JSON.stringify(first.question_id)} || document.querySelector('.nq-card-title')?.textContent === 'Questions')`, 'the card moves on');
    ctx.report.ok('E1 Design has closed and the card has moved on', true);
    const answered = await session.eval(storedAnswer(second.question_id));
    ctx.report.ok('E1 the bar sent the approval option alone', answered?.state === 'answered' && JSON.stringify(answered.answer?.selections) === '["approve"]', answered?.answer);
  });
}

// E2: Home starts with the open reviews; a tile opens its set with no Questions card, is answered from the bar,
// and leaves; the daemon keeps the approval alone, and at 390 px typed feedback with no selection.
async function homeInReview(ctx) {
  const { session } = ctx;
  await withReviews(ctx, async ownedIds => {
    const manifest = await stageReviewsBoard(ctx);
    const wide = await askReview(ctx, ownedIds, manifest, 'e2-wide', 'Approve the review screens', ['s1', 's2']);
    const narrow = await askReview(ctx, ownedIds, manifest, 'e2-narrow', 'Check the ship screens', ['s27', 's28', 's29']);
    const tile = id => `.design-review-tile[data-question="${id}"]`;
    const rowFirst = `(() => { const heads = [...document.querySelectorAll('.design-project-title')].map(h => h.firstChild.textContent); return heads[0] === 'In review' && heads[1] === 'Recent'; })()`;
    for (const width of [1440, 390]) {
      await open(ctx, design, width);
      await wait(ctx, `!!document.querySelector(${JSON.stringify(tile(wide.question_id))}) && !!document.querySelector(${JSON.stringify(tile(narrow.question_id))})`, 'review tiles at ' + width);
      await check(ctx, 'E2 the In review row is above Recent at ' + width, rowFirst);
      await session.screenshot(path.join(ctx.report.dir, 'next-design-home-in-review-' + width + '.png'));
    }
    await open(ctx, design, 1440);
    await wait(ctx, `!!document.querySelector(${JSON.stringify(tile(wide.question_id))})`, 'the tile at 1440');
    await click(ctx, tile(wide.question_id));
    await wait(ctx, setShown(wide.views) + " && !document.querySelector('.design-answer').hidden", 'the set and its bar');
    await check(ctx, 'E2 a tile opens its set without the Questions card', "document.querySelector('.lanes-card').hidden || document.querySelector('.questions-face').hidden");
    const geometry = await session.eval(`(() => {
      const canvas = document.querySelector('.design-stage').getBoundingClientRect(), bar = document.querySelector('.design-answer').getBoundingClientRect();
      const pager = document.querySelector('.design-step').getBoundingClientRect();
      return { canvasBottom: canvas.bottom, barTop: bar.top, pagerBottom: pager.bottom };
    })()`);
    ctx.report.ok('E2 the canvas ends above the bar with the pager inside it at 1440', geometry.canvasBottom <= geometry.barTop + 0.5 && geometry.pagerBottom <= geometry.canvasBottom, geometry);
    await click(ctx, '.design-answer-approve');
    await wait(ctx, "!document.querySelector('.design-answer-receipt')?.hidden && /^Approved/.test(document.querySelector('.design-answer-receipt').textContent)", 'the bar receipt');
    await session.screenshot(path.join(ctx.report.dir, 'next-design-home-in-review-receipt-1440.png'));
    await wait(ctx, `!document.querySelector('.design-home').hidden && !document.querySelector(${JSON.stringify(tile(wide.question_id))})`, 'Home without the tile');
    ctx.report.ok('E2 after the receipt Design is Home without the tile', true);
    const approved = await session.eval(storedAnswer(wide.question_id));
    ctx.report.ok('E2 prompt.list reads back the approval option alone', approved?.state === 'answered' &&
      JSON.stringify(approved.answer?.selections) === '["approve"]' && !approved.answer?.custom_text, approved?.answer);

    await open(ctx, design, 390);
    await wait(ctx, `!!document.querySelector(${JSON.stringify(tile(narrow.question_id))})`, 'the tile at 390');
    await click(ctx, tile(narrow.question_id));
    await wait(ctx, setShown(narrow.views) + " && !document.querySelector('.design-answer').hidden", 'the set and its bar at 390');
    const phoneGeometry = await session.eval(`(() => {
      const canvas = document.querySelector('.design-stage').getBoundingClientRect(), bar = document.querySelector('.design-answer').getBoundingClientRect();
      const pager = document.querySelector('.design-step').getBoundingClientRect(), buttons = [...document.querySelectorAll('.design-answer-rest > .design-answer-button:not([hidden])')].map(b => b.getBoundingClientRect());
      return { canvasBottom: canvas.bottom, barTop: bar.top, pagerBottom: pager.bottom, buttons: buttons.map(b => [Math.round(b.left), Math.round(b.width)]), line: document.querySelector('.design-answer-who').getBoundingClientRect().bottom, buttonTop: buttons[0].top };
    })()`);
    ctx.report.ok('E2 at 390 the canvas ends above the bar, the line sits above two buttons that share the width', phoneGeometry.canvasBottom <= phoneGeometry.barTop + 0.5 &&
      phoneGeometry.pagerBottom <= phoneGeometry.canvasBottom && phoneGeometry.buttons.length === 2 && phoneGeometry.line <= phoneGeometry.buttonTop, phoneGeometry);
    await session.screenshot(path.join(ctx.report.dir, 'next-design-home-in-review-set-390.png'));
    await click(ctx, '.design-answer-rest .design-answer-button:not(.is-primary)');
    await wait(ctx, "document.querySelector('.design-answer-bar').dataset.view === 'write'", 'the feedback box');
    const words = 'Move the totals above the line items.';
    await session.eval(`(() => { const box = document.querySelector('.design-answer-text'); box.value = ${JSON.stringify(words)}; box.dispatchEvent(new Event('input', { bubbles: true })); return true; })()`);
    await session.screenshot(path.join(ctx.report.dir, 'next-design-home-in-review-feedback-390.png'));
    await click(ctx, '.design-answer-send');
    await wait(ctx, "/^Feedback sent/.test(document.querySelector('.design-answer-receipt:not([hidden])')?.textContent || '')", 'the feedback receipt');
    await wait(ctx, `!document.querySelector('.design-home').hidden && !document.querySelector(${JSON.stringify(tile(narrow.question_id))})`, 'Home without the second tile');
    const feedback = await session.eval(storedAnswer(narrow.question_id));
    ctx.report.ok('E2 prompt.list reads back the typed feedback with no selection', feedback?.state === 'answered' &&
      !feedback.answer?.selections?.length && (feedback.answer?.custom_text === words || feedback.answer?.text === words), feedback?.answer);
  });
}

// E3: at 390 px the board opens as its sections; a section opens alone; a reload returns to the list; Whole board
// opens everything; at 1440 px the same board is a canvas.
async function sectionsPhone(ctx) {
  const { session } = ctx;
  await withReviews(ctx, async () => {
    await stageReviewsBoard(ctx);
    await open(ctx, design + reviewsRoute, 390);
    await wait(ctx, "!!document.querySelector('.design-sections:not([hidden]) .design-section-row')", 'the list of sections');
    await check(ctx, 'E3 one row per section with its count, then Whole board',
      `JSON.stringify([...document.querySelectorAll('.design-section-row')].map(row => row.querySelector('b').textContent + ':' + row.querySelector('small').textContent)) ===
        ${JSON.stringify(JSON.stringify([...reviewSections.map(title => title + ':10 screens'), 'Whole board:30 screens']))}`);
    await session.screenshot(path.join(ctx.report.dir, 'next-design-sections-390.png'));
    await session.eval("[...document.querySelectorAll('.design-section-row')][1].click(); true");
    await wait(ctx, "document.querySelectorAll('.design-card .design-screen').length === 10 && document.querySelector('.design-board-title').textContent === 'Review'", 'one section alone');
    await check(ctx, 'E3 the section holds only its screens', `[...document.querySelectorAll('.design-card .design-screen')].every(node => Number(node.dataset.view.slice(1)) >= 10 && Number(node.dataset.view.slice(1)) < 20)`);
    await session.screenshot(path.join(ctx.report.dir, 'next-design-section-390.png'));
    await click(ctx, '.design-card ' + nextButton);
    await wait(ctx, "!!document.querySelector('.design-screen.is-current')", 'a step in the section');
    await atPath(ctx, design + reviewsRoute);
    await session.send('Page.reload');
    await wait(ctx, 'performance.getEntriesByType("navigation")[0]?.type === "reload"', 'reload');
    await wait(ctx, "!!document.querySelector('.design-sections:not([hidden]) .design-section-row')", 'the list again');
    ctx.report.ok('E3 a reload in a section returns to the list', true);
    await click(ctx, '.design-section-row.is-whole');
    await wait(ctx, "document.querySelectorAll('.design-card .design-screen').length === 30", 'the whole board');
    ctx.report.ok('E3 Whole board opens every screen', true);
    await open(ctx, design + reviewsRoute, 1440);
    await boardReady(ctx);
    await check(ctx, 'E3 at 1440 the same board opens as a canvas', "document.querySelector('.design-sections').hidden && document.querySelectorAll('.design-card .design-screen').length === 30");
  });
}

// E4: the Design-only page, served by the real server, opens a set address and keeps it while stepping, and
// opens the board address as its sections.
async function embedSet(ctx) {
  const { session } = ctx;
  await withReviews(ctx, async () => {
    await stageReviewsBoard(ctx);
    const { stopOwnedProcess } = require('../web_gate');
    const { proc, origin } = await designServer(ctx);
    try {
      const set = embed + reviewsRoute + '?set=s4,s14,s24';
      const served = await fetch(origin + set, { headers: fixtureIdentity });
      ctx.report.ok('E4 the real server serves the set address', served.status === 200);
      await session.send('Network.enable');
      await session.send('Network.setExtraHTTPHeaders', { headers: fixtureIdentity });
      await open(ctx, set, 390, origin);
      await boardReady(ctx);
      await check(ctx, 'E4 the set address opens its screens', `JSON.stringify([...document.querySelectorAll('.design-screen')].map(node => node.dataset.view)) === '["s4","s14","s24"]' && !document.querySelector('.design-answer:not([hidden])')`);
      await click(ctx, nextButton);
      await wait(ctx, `location.pathname === ${JSON.stringify(embed + reviewsRoute + '/s4')} && location.search === '?set=s4,s14,s24'`, 'a step keeps the set');
      ctx.report.ok('E4 stepping keeps the set in the address', true, await session.eval('location.pathname + location.search'));
      await session.screenshot(path.join(ctx.report.dir, 'next-design-embed-set-390.png'));
      await open(ctx, embed + reviewsRoute, 390, origin);
      await wait(ctx, "!!document.querySelector('.design-sections:not([hidden]) .design-section-row')", 'the sections list on the Design-only page');
      ctx.report.ok('E4 the board address opens the sections list', true);
    } finally {
      await session.send('Network.setExtraHTTPHeaders', { headers: {} });
      await session.send('Network.disable');
      await stopOwnedProcess(proc);
    }
  });
}

function isolated(run) {
  return async ctx => {
    assert.ok(ctx.runtime.fixtureScratch, 'Design scenarios require the isolated web fixture');
    // The old gallery runs first with its own exact fixture catalog.
    ctx.runtime.nextDesignFixture ??= stageFixture(ctx.runtime.fixtureScratch);
    const staged = await ctx.runtime.nextDesignFixture;
    // The server verifies a new library in the background; start once it lists it whole.
    await wait(ctx, `fetch('/api/designs').then(r => r.json()).then(c => c.projects.length >= 2 && c.projects.every(p => p.sync === 'verified') && c.projects.some(p => p.revision_id === ${JSON.stringify(staged.revision)}))`, 'fixture library verified', 15000);
    try { await run(ctx); }
    finally {
      await ctx.session.send('Emulation.clearDeviceMetricsOverride');
      await ctx.session.send('Page.navigate', { url: ctx.url });
      await wait(ctx, 'document.readyState === "complete" && !!document.getElementById("session-list")', 'restore original workspace');
    }
  };
}

module.exports = [
  ['next-design-home', isolated(layoutHome)],
  ['next-design-board', isolated(boardJourney)],
  ['next-design-prototype', isolated(prototypes)],
  ['next-design-card', isolated(cardJourney)],
  ['next-design-refresh', isolated(refreshJourney)],
  ['next-design-phone', isolated(phoneJourney)],
  ['next-design-address', isolated(linkAddresses)],
  ['next-design-embed', isolated(standalone)],
  ['next-design-link', isolated(designLinkJourney)],
  ['next-design-link-phone', isolated(designLinkPhone)],
  ['next-picture-design-switch', isolated(pictureDesignSwitch)],
  ['next-design-load', isolated(loadBoard)],
  ['next-design-review-set', isolated(reviewSetJourney)],
  ['next-design-home-in-review', isolated(homeInReview)],
  ['next-design-sections-phone', isolated(sectionsPhone)],
  ['next-design-embed-set', isolated(embedSet)],
];
