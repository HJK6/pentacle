'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { chromium } = require('playwright');
const { headlessChromeArgs } = require('./chrome_launch.cjs');
const { operator, tailnetArgs, proxy, request, withIsolatedHost, writeForgeDashboardFixture } = require('./model_library_fixture.cjs');

const HOME = '/next/forge';
const EMBED = '/next/embed/forge';
const MODEL = '/bench/spacer';
const card = '.forge-card';
const stage = '.forge-model';
const canvas = '.forge-canvas';
const tile = (id = 'spacer') => `.forge-home [data-model="${id}"]`;
const filter = '.forge-filter';
const row = id => `.forge-part[data-part="${id}"]`;
const details = '.forge-details';
const active = (id, state = 'true') => `${row(id)} .forge-part-choice[aria-pressed=${state}]`;
const control = name => `${card} [aria-label="${name}"]`;
const dash = '.rail [aria-label="Dashboards"]';
const choice = name => `.popover [aria-label="${name}"]`;
const negatives = [
  '/', '/bench', '//spacer', '/bench/', '/bench/spacer/', '/bench/spacer/front/',
  '/bench/spacer/front/extra', '/bench/Spacer', '/bench_spacer/one', '/-bench/one',
  '/bench/spacer/%66ront', '/bench%2fspacer', '/bench/spacer/%2e%2e',
  '?', '?view=front', '/bench/spacer/front?view=front', '/bench/../bench/spacer',
];

function mark(report, description, measured) { report.ok(description, true, measured); }

async function pageFor(browser, options = {}) {
  const context = await browser.newContext({
    viewport: { width: 1440, height: 900 },
    serviceWorkers: 'block',
    // Chrome owns the Origin header on browser requests. Only the proxy's
    // forwarded identity fields belong here.
    extraHTTPHeaders: Object.fromEntries(Object.entries(proxy()).filter(([key]) => key !== 'origin')),
    ...options,
  });
  const page = await context.newPage();
  page.setDefaultTimeout(6000);
  await page.addInitScript(() => {
    // Read the actual viewer instance while driving its input through the page.
    const fixture = { draws: 0 };
    let library;
    Object.defineProperty(window, 'PentacleModelViewer', {
      configurable: true,
      get: () => library,
      set(api) {
        library = {
          ...api,
          openModelViewer(canvas, options) {
            const instance = api.openModelViewer(canvas, options);
            fixture.draws++;
            fixture.options = options;
            fixture.viewer = instance;
            fixture.canvas = canvas;
            return instance;
          },
        };
      },
    });
    window.forgeBrowserFixture = fixture;
  });
  return page;
}

function at(origin, relative) { return origin + relative; }
async function goto(page, origin, relative) {
  const response = await page.goto(at(origin, relative));
  assert.equal(response.status(), 200, relative);
}
async function address(page, pathname) {
  await page.waitForURL(url => url.pathname === pathname && !url.hash && !url.search);
}
async function visible(page, selector) { await page.locator(selector).first().waitFor({ state: 'visible' }); }
async function hidden(page, selector) { await page.locator(selector).first().waitFor({ state: 'hidden' }); }
async function ready(page) { await visible(page, stage + '[data-mesh=ready] ' + canvas); }
async function press(page, key) { await page.locator(canvas).focus(); await page.keyboard.press(key); }
async function click(page, selector) { await page.locator(selector).first().click(); }
async function text(page, selector, expected) {
  await page.waitForFunction(({ selector, expected }) => document.querySelector(selector)?.textContent.trim() === expected, { selector, expected });
}
const camera = page => page.evaluate(() => window.forgeBrowserFixture.viewer.snapshot());

async function projected(page, id, copy) {
  return page.evaluate(({ id, copy }) => {
    const { viewer, canvas } = window.forgeBrowserFixture;
    const box = viewer.projectedPartBox(id, copy);
    if (!box) return null;
    const offset = canvas.getBoundingClientRect();
    return { left: box.left + offset.left, top: box.top + offset.top,
      right: box.right + offset.left, bottom: box.bottom + offset.top,
      x: (box.left + box.right)/2 + offset.left, y: (box.top + box.bottom)/2 + offset.top };
  }, { id, copy });
}

async function captureBackground(page) {
  return page.evaluate(() => {
    const { canvas, viewer } = window.forgeBrowserFixture;
    const sample = document.createElement('canvas');
    sample.width = sample.height = 1;
    const ctx = sample.getContext('2d');
    viewer.render();
    ctx.drawImage(canvas, 2, 2, 1, 1, 0, 0, 1, 1);
    const actual = Array.from(ctx.getImageData(0, 0, 1, 1).data);
    ctx.fillStyle = getComputedStyle(canvas).getPropertyValue('--forge-view-background').trim();
    ctx.fillRect(0, 0, 1, 1);
    return { actual, expected: Array.from(ctx.getImageData(0, 0, 1, 1).data) };
  });
}

async function outlines(page) {
  return page.evaluate(() => {
    const { canvas, viewer } = window.forgeBrowserFixture;
    const sample = document.createElement('canvas');
    sample.width = canvas.width;
    sample.height = canvas.height;
    const ctx = sample.getContext('2d');
    ctx.fillStyle = getComputedStyle(canvas).getPropertyValue('--forge-view-outline').trim();
    ctx.fillRect(0, 0, 1, 1);
    const [r, g, b] = ctx.getImageData(0, 0, 1, 1).data;
    viewer.render();
    ctx.drawImage(canvas, 0, 0);
    return [0, 1].map(index => {
      const box = viewer.projectedPartBox('spacer', index);
      if (!box) return 0;
      const left = Math.max(0, Math.floor(box.left) - 1), top = Math.max(0, Math.floor(box.top) - 1);
      const bytes = ctx.getImageData(left, top, Math.ceil(box.right-left)+2, Math.ceil(box.bottom-top)+2).data;
      let count = 0;
      for (let offset = 0; offset < bytes.length; offset += 4) {
        // A subpixel wire can blend with the surface or well. Its green
        // separation still follows the accent, unlike the fixture's mesh.
        if (bytes[offset+1] - bytes[offset] > (g-r)*0.22 &&
            bytes[offset+1] - bytes[offset+2] > (g-b)*0.22) count++;
      }
      return count;
    });
  });
}

async function modelFromHome(page, id) { await click(page, tile(id)); await ready(page); }
async function selectDashboard(page, name) { await click(page, dash); await click(page, choice(name)); }
async function drag(page, from, to, button = 'left') {
  await page.mouse.move(from.x, from.y);
  await page.mouse.down({ button });
  await page.mouse.move(to.x, to.y, { steps: 6 });
  await page.mouse.up({ button });
}

async function homeJourney({ page, origin, report, fixture }) {
  const loads = [];
  page.on('request', req => { if (req.url().includes('/model-viewer.bundle.js')) loads.push(req.url()); });
  await page.setViewportSize({ width: 2000, height: 900 });
  await goto(page, origin, HOME);
  await visible(page, tile());
  assert.deepEqual(await page.locator('.dash-home-recent b').allTextContents(), ['Test spacer', 'Firing jig', 'Bin divider']);
  assert.deepEqual(await page.locator('.forge-home [data-project] b').allTextContents(), ['Bench fixtures', 'Kiln tools', 'Storage bins']);
  assert.equal(loads.length, 0);
  assert.equal(await page.locator('.forge-home .dash-home-changed').count(), 0);
  await fixture.revise('Revised test spacer');
  await goto(page, origin, HOME);
  await visible(page, tile() + ' .dash-home-changed');
  await visible(page, '.forge-home [data-project=bench] .dash-home-changed');
  await click(page, filter);
  assert.deepEqual(await page.locator('.dash-project-choice').allTextContents(), ['All projects3', 'Bench fixtures1', 'Kiln tools1', 'Storage bins1']);
  await page.locator('.dash-project-choice', { hasText: 'Kiln tools' }).click();
  await text(page, filter + ' span', 'Kiln tools');
  assert.deepEqual(await page.locator('.forge-home [data-model] b').allTextContents(), ['Firing jig']);
  const search = page.getByRole('searchbox', { name: 'Search models' });
  await search.fill('spacer');
  await text(page, '.forge-notice', 'Nothing matches.');
  await click(page, filter);
  await page.locator('.dash-project-choice').first().click();
  await search.fill('storage');
  await visible(page, tile('divider'));
  assert.equal(await page.locator('.forge-home [data-model]').count(), 1);
  await search.fill('');
  await click(page, '.forge-home [data-project=bench]');
  await modelFromHome(page);
  assert.equal(loads.length, 1);
  await click(page, control('Back'));
  await text(page, filter + ' span', 'Bench fixtures');
  assert.equal(await page.locator(tile() + ' .dash-home-changed').count(), 0);
  await click(page, filter);
  await page.locator('.dash-project-choice').first().click();
  await page.setViewportSize({ width: 1200, height: 320 });
  // Exercise the width at which the scrollbar takes the second tile's space.
  await page.addStyleTag({ content: `
    .stage .forge-card { width: 470px !important; flex: none !important; }
    .stage .forge-home { overflow-y: scroll; scrollbar-gutter: stable; }
  ` });
  const recent = page.locator('.dash-home-recent');
  await recent.waitFor();
  await page.waitForFunction(() => {
    const home = document.querySelector('.forge-home');
    return home.closest('.forge-card').clientWidth === 470 && home.clientWidth < 470
      && home.querySelectorAll('.dash-home-recent b').length === 1;
  });
  assert.deepEqual(await recent.locator('b').allTextContents(), ['Revised test spacer']);
  mark(report, 'Recent and project order, filters, search, changed dot, Back and deferred viewer');
}

async function modelJourney({ page, origin, report }) {
  let unhold;
  const hold = new Promise(resolve => { unhold = resolve; });
  await page.route('**/model-media/**/mesh/front', async route => { await hold; await route.continue(); });
  await goto(page, origin, HOME);
  await click(page, tile());
  try {
    const picture = page.locator('.forge-picture');
    await picture.waitFor();
    await page.waitForFunction(() => document.querySelector('.forge-picture').naturalWidth === 448);
    assert.ok(await picture.evaluate(img => Number(getComputedStyle(img).opacity) < 1));
    assert.equal(await page.locator(canvas).count(), 0);
  } finally { unhold(); }
  await ready(page);
  assert.match(await page.locator('.forge-scale').textContent(), /^\d+(?:\.\d+)? mm$/);
  const initial = await camera(page);
  const viewBounds = await page.locator(canvas).boundingBox();
  const from = { x: viewBounds.x + 140, y: viewBounds.y + 110 };
  await drag(page, from, { x: from.x + 77, y: from.y + 35 });
  assert.notEqual((await camera(page)).turn, initial.turn);
  await drag(page, from, { x: from.x + 60, y: from.y + 40 }, 'right');
  assert.notDeepEqual((await camera(page)).target, initial.target);
  await page.mouse.move(from.x, from.y);
  await page.mouse.wheel(0, -300);
  await page.waitForFunction(zoom => window.forgeBrowserFixture.viewer.snapshot().zoom > zoom, initial.zoom);
  await click(page, control('Show everything'));
  assert.equal((await camera(page)).zoom, 1);
  await click(page, '.forge-view-name');
  assert.deepEqual(await page.locator('.forge-view-list small').allTextContents(), ['2 parts', '1 part']);
  await click(page, '.forge-view-list button:nth-child(2)');
  await address(page, HOME + MODEL + '/opposite');
  await ready(page);
  await click(page, control('Previous view'));
  await ready(page);
  await address(page, HOME + MODEL + '/front');
  await click(page, row('spacer') + ' .forge-part-choice');
  await click(page, row('bracket') + ' .forge-part-eye');
  await click(page, control('Pull apart'));
  await visible(page, '.forge-explode');
  await press(page, 'ArrowRight');
  await address(page, HOME + MODEL + '/opposite');
  await ready(page);
  await hidden(page, '.forge-explode');
  assert.equal(await page.locator('.forge-part-choice[aria-pressed=true], .forge-show-all').count(), 0);
  await press(page, 'ArrowLeft');
  await ready(page);
  assert.equal(await page.locator(row('bracket') + ' .forge-part-choice').isEnabled(), true);
  await click(page, control('Details'));
  await hidden(page, details);
  await click(page, control('Details'));
  await visible(page, details);
  await click(page, control('Full screen'));
  await hidden(page, '.assistant');
  await click(page, control('Leave full screen'));
  await click(page, '.forge-project-crumb');
  await text(page, filter + ' span', 'Bench fixtures');
  mark(report, 'Stored picture, GLB rendering, camera, view list and reset, details, full screen and project crumb');
}

async function partJourney({ page, origin, report }) {
  await goto(page, origin, HOME + MODEL);
  await ready(page);
  const box = await projected(page, 'spacer', 0);
  assert.deepEqual(await outlines(page), [0, 0]);
  await page.mouse.click(box.x, box.y);
  await visible(page, active('spacer'));
  await visible(page, '.forge-part-label');
  const label = await page.locator('.forge-part-label').boundingBox();
  assert.ok(label.x >= box.right || label.x + label.width <= box.left ||
    label.y >= box.bottom || label.y + label.height <= box.top, { cause: { box, label } });
  assert.match(await page.locator('.forge-part-label').textContent(), /gap between the fixtures.*PLA/);
  const one = await outlines(page);
  assert.ok(one[0] > 0 && one[1] === 0, JSON.stringify(one));
  const canvasRect = await page.locator(canvas).boundingBox();
  await page.mouse.click(canvasRect.x + 10, canvasRect.y + 10);
  await hidden(page, '.forge-part-label');
  await page.mouse.click(box.x, box.y);
  await visible(page, '.forge-part-label');
  const dotBefore = await page.locator('.forge-part-dot').boundingBox();
  const from = { x: canvasRect.x + 35, y: canvasRect.y + 75 };
  await drag(page, from, { x: from.x + 80, y: from.y + 50 });
  const dotAfter = await page.locator('.forge-part-dot').boundingBox();
  assert.ok(Math.hypot(dotAfter.x - dotBefore.x, dotAfter.y - dotBefore.y) > 2);
  await click(page, row('spacer') + ' .forge-part-choice');
  const both = await outlines(page);
  assert.ok(both.every(count => count > 0), JSON.stringify(both));
  const hiddenPosition = await projected(page, 'spacer', 0);
  await click(page, '.forge-part-label [aria-label="Hide"]');
  await hidden(page, '.forge-part-label');
  assert.equal(await page.locator(row('spacer') + ' .forge-part-choice').isDisabled(), true);
  await page.mouse.click(hiddenPosition.x, hiddenPosition.y);
  await hidden(page, active('spacer'));
  assert.equal(await projected(page, 'spacer', 0), null);
  await click(page, '.forge-show-all');
  await click(page, row('bracket') + ' .forge-part-choice');
  await click(page, '.forge-part-label [aria-label="Show only this"]');
  assert.equal(await projected(page, 'spacer', 0), null);
  assert.ok((await camera(page)).zoom > 1);
  await click(page, '.forge-show-all');
  const before = await projected(page, 'spacer', 0);
  await click(page, control('Pull apart'));
  const exploded = await projected(page, 'spacer', 0);
  assert.notEqual(exploded.y, before.y);
  await page.locator('.forge-explode').fill('0.4');
  const half = await projected(page, 'spacer', 0);
  assert.ok(Math.abs(half.y - before.y) < Math.abs(exploded.y - before.y));
  mark(report, 'Projected part hit, label clearance, actual copy outlines, hide, solo, show all and explode', { one, both });
}

async function cardJourney({ page, origin, report }) {
  for (const width of [1440, 1010, 702]) {
    await page.setViewportSize({ width, height: 900 });
    await goto(page, origin, '/');
    assert.equal(await page.evaluate(() => innerWidth), width);
    await click(page, dash);
    assert.deepEqual(await page.locator('.popover .dashboard-choice').allTextContents(), ['Design', 'Forge', 'Composer']);
    await click(page, choice('Design'));
    await visible(page, '.design-card');
    await click(page, dash);
    assert.equal(await page.locator(choice('Design')).getAttribute('aria-pressed'), 'true');
    await click(page, choice('Forge'));
    await visible(page, card);
    await address(page, HOME);
    await hidden(page, '.design-card');
    await visible(page, '.stage>.pane');
    assert.equal(await page.locator(dash).getAttribute('aria-pressed'), 'true');
    await modelFromHome(page);
    for (const theme of ['dark', 'light', 'cosmic']) {
      await page.evaluate(theme => { document.documentElement.dataset.theme = theme; }, theme);
      const colors = await captureBackground(page);
      assert.deepEqual(colors.actual, colors.expected, `${width}px ${theme}`);
      mark(report, `Canvas uses the ${theme} well at ${width} CSS px`, colors);
    }
    await click(page, dash);
    assert.equal(await page.locator(choice('Forge')).getAttribute('aria-pressed'), 'true');
    await click(page, choice('Forge'));
    await hidden(page, card);
    assert.equal(await page.locator(dash).getAttribute('aria-pressed'), 'false');
    await selectDashboard(page, 'Forge');
    await ready(page);
    await selectDashboard(page, 'Composer');
    await visible(page, '.composer-card');
    await hidden(page, card);
    assert.equal(await page.locator(dash).getAttribute('aria-pressed'), 'true');
    await click(page, dash);
    assert.equal(await page.locator(choice('Composer')).getAttribute('aria-pressed'), 'true');
    await click(page, choice('Composer'));
    await hidden(page, '.composer-card');
    await selectDashboard(page, 'Design');
    await selectDashboard(page, 'Design');
    await hidden(page, '.design-card');
  }
  mark(report, 'Shared card and lit rail switch and close each dashboard at all desktop widths');
}

async function refreshJourney({ page, origin, report, fixture }) {
  let fail = true;
  const etags = [];
  await page.route('**/api/models', async route => {
    etags.push(route.request().headers()['if-none-match']);
    if (fail) { fail = false; await route.fulfill({ status: 503, body: 'Fixture first request' }); }
    else await route.continue();
  });
  await goto(page, origin, HOME);
  await text(page, '.forge-notice', 'Forge did not load');
  await click(page, '.forge-home .forge-retry');
  await visible(page, tile());
  await fixture.revise('Updated bench spacer');
  const homeTime = Date.now();
  await page.waitForFunction(() => document.querySelector('.dash-home-recent b')?.textContent === 'Updated bench spacer',
    null, { timeout: 15_000 });
  const elapsedHome = Date.now() - homeTime;
  await modelFromHome(page);
  await click(page, control('Next view'));
  await ready(page);
  await address(page, HOME + MODEL + '/opposite');
  await page.evaluate(() => window.forgeBrowserFixture.viewer.orbit(17, -6));
  const previous = await camera(page);
  await fixture.revise('Latest bench spacer');
  const modelTime = Date.now();
  await page.locator('.forge-version').waitFor({ timeout: 15_000 });
  const elapsedModel = Date.now() - modelTime;
  assert.equal(await page.locator('.forge-details h1').textContent(), 'Updated bench spacer');
  await click(page, '.forge-version-show');
  await ready(page);
  await text(page, '.forge-details h1', 'Latest bench spacer');
  await address(page, HOME + MODEL + '/opposite');
  assert.deepEqual(await camera(page), previous);
  assert.ok(etags.some(Boolean));
  mark(report, 'Automatic refresh in Home and model, retained view and camera, ETag, failure and Retry', { elapsedHome, elapsedModel });
}

async function touchDrag(session, from, to) {
  const points = entries => entries.map(({ x, y }, id) => ({ x, y, id }));
  await session.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: points(from) });
  for (const fraction of [.25, .5, .75, 1]) {
    await session.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: points(from.map(({ x, y }, i) =>
      ({ x: x + (to[i].x - x)*fraction, y: y + (to[i].y - y)*fraction }))) });
  }
  await session.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
}

const phoneOptions = width => ({ viewport: { width, height: 844 }, isMobile: true, hasTouch: true });

async function phoneJourney({ browser, origin, report }) {
  for (const width of [440, 390]) {
    const page = await pageFor(browser, phoneOptions(width));
    const touch = await page.context().newCDPSession(page);
    let requests = 0;
    page.on('request', req => { if (new URL(req.url()).pathname === '/api/models') requests++; });
    try {
      await goto(page, origin, '/');
      assert.equal(await page.evaluate(() => innerWidth), width);
      await click(page, dash);
      assert.deepEqual(await page.locator('.popover .dashboard-choice').allTextContents(), ['Design', 'Forge']);
      await click(page, choice('Forge'));
      await visible(page, tile());
      const beforePull = requests;
      const home = await page.locator('.forge-home').boundingBox();
      const pullAt = { x: home.x + home.width/2, y: home.y + 45 };
      await Promise.all([
        page.waitForRequest(req => new URL(req.url()).pathname === '/api/models', { timeout: 3500 }),
        touchDrag(touch, [pullAt], [{ x: pullAt.x, y: pullAt.y + 150 }]),
      ]);
      assert.equal(requests, beforePull + 1);
      await click(page, control('Search'));
      await page.getByRole('searchbox', { name: 'Search models' }).fill('bench');
      await visible(page, tile());
      assert.equal(await page.locator('.forge-home [data-model]').count(), 1);
      await modelFromHome(page);
      await visible(page, '[data-sheet=peek] .forge-details');
      await hidden(page, control('Details'));
      await hidden(page, control('Full screen'));
      await hidden(page, '.forge-project-crumb');
      assert.equal(await page.locator('.forge-sheet-grip').textContent(), '');
      const grip = await page.locator('.forge-sheet-grip').boundingBox();
      await touchDrag(touch, [{ x: grip.x + grip.width/2, y: grip.y + grip.height/2 }],
        [{ x: grip.x + grip.width/2, y: grip.y - 180 }]);
      await visible(page, '[data-sheet=open] .forge-details .forge-parts');
      await click(page, control('Collapse details'));
      await visible(page, '[data-sheet=peek] .forge-details');
      const hit = await projected(page, 'spacer', 0);
      await page.touchscreen.tap(hit.x, hit.y);
      await text(page, '.forge-part-sheet h1', 'Spacer');
      await visible(page, '.forge-sheet-actions');
      await click(page, control('Close part'));
      const start = await camera(page);
      await touchDrag(touch, [{ x: 70, y: 175 }], [{ x: 130, y: 215 }]);
      assert.notEqual((await camera(page)).turn, start.turn);
      await touchDrag(touch, [{ x: 125, y: 190 }, { x: 210, y: 190 }],
        [{ x: 90, y: 180 }, { x: 250, y: 200 }]);
      const zoomed = await camera(page);
      assert.ok(zoomed.zoom > start.zoom);
      await touchDrag(touch, [{ x: 90, y: 185 }, { x: 180, y: 185 }],
        [{ x: 120, y: 210 }, { x: 210, y: 210 }]);
      assert.notDeepEqual((await camera(page)).target, zoomed.target);
      await page.screenshot({ path: path.join(report.dir, `forge-phone-${width}.png`) });
      mark(report, `Sheet, part tap, turn, pinch, search and pull refresh at ${width} CSS px`);
    } catch (error) {
      throw new Error(`Phone at ${width} CSS px: ${error.message}`, { cause: error });
    } finally { await page.context().close(); }
  }
}

async function assertRaw(port, prefix) {
  for (const suffix of negatives) {
    const target = prefix + suffix;
    assert.equal((await request(port, target, { headers: proxy() })).status, 404, target);
  }
}

async function addressJourney({ page, origin, port, report }) {
  for (const suffix of ['', MODEL, MODEL + '/opposite']) {
    await goto(page, origin, HOME + suffix);
    if (suffix) await ready(page);
    else await visible(page, tile());
    await address(page, HOME + suffix);
  }
  const reloaded = await page.reload();
  assert.equal(reloaded.status(), 200);
  await ready(page);
  await address(page, HOME + MODEL + '/opposite');
  await goto(page, origin, HOME + MODEL + '/missing');
  await ready(page);
  await address(page, HOME + MODEL + '/front');
  await goto(page, origin, HOME + '/bench/missing');
  await text(page, '.forge-notice', 'This model is no longer available.');
  await address(page, HOME);
  const length = await page.evaluate(() => history.length);
  await modelFromHome(page);
  await address(page, HOME + MODEL);
  await click(page, control('Next view'));
  await ready(page);
  await address(page, HOME + MODEL + '/opposite');
  await click(page, control('Back'));
  await address(page, HOME);
  assert.equal(await page.evaluate(() => history.length), length);
  await assertRaw(port, HOME);
  mark(report, 'Canonical forms, deep reload, missing view and model fallback, raw denials and address replacement');
}

async function quietJourney({ page, browser, origin, report }) {
  const quiet = async page => {
    const visible = await page.locator(card).innerText();
    assert.doesNotMatch(visible, /\bVR\b|headset|not supported|Click a part|Drag to|Loading/i);
    assert.doesNotMatch(visible, /\b(?:Right-drag|ArrowRight|Scroll|Drag|Click)\b/);
  };
  await goto(page, origin, HOME);
  await visible(page, tile());
  await quiet(page);
  await modelFromHome(page);
  await quiet(page);
  await click(page, row('spacer') + ' .forge-part-choice');
  await quiet(page);
  await click(page, control('Menu'));
  await quiet(page);
  await click(page, '.forge-popup button:has-text("Controls")');
  await visible(page, '.forge-controls');
  assert.match(await page.locator('.forge-controls').innerText(), /Right-drag/);
  const phone = await pageFor(browser, phoneOptions(390));
  try {
    await goto(phone, origin, HOME + MODEL);
    await ready(phone);
    const hit = await projected(phone, 'spacer', 0);
    await phone.touchscreen.tap(hit.x, hit.y);
    await visible(phone, '.forge-part-sheet');
    await quiet(phone);
    await click(phone, control('Menu'));
    assert.equal(await phone.locator('.forge-popup button:has-text("Controls")').count(), 0);
  } finally { await phone.context().close(); }
  mark(report, 'Quiet Home, model, selection and phone with no headset; pointer and keys only in Controls');
}

async function embedJourney({ browser, origin, port, report }) {
  for (const width of [390, 834]) {
    const page = await pageFor(browser, phoneOptions(width));
    const chatConnections = [], foreign = [];
    page.on('websocket', socket => { if (new URL(socket.url()).pathname === '/cc') chatConnections.push(socket.url()); });
    page.on('request', req => { if (new URL(req.url()).origin !== origin) foreign.push(req.url()); });
    try {
      for (const suffix of ['', MODEL, MODEL + '/opposite']) {
        await goto(page, origin, EMBED + suffix);
        assert.equal(await page.evaluate(() => innerWidth), width);
        assert.equal(await page.locator('html').getAttribute('data-theme'), 'cosmic');
        await visible(page, '.forge-embed.forge-phone');
        assert.equal(await page.locator('.rail, .stage>.pane, .forge-full, .forge-close').count(), 0);
        if (!suffix) {
          await modelFromHome(page);
          await address(page, EMBED + MODEL);
        } else await ready(page);
        await visible(page, '.forge-sheet-grip');
        await hidden(page, control('Details'));
        await click(page, control('Next view'));
        await ready(page);
        await address(page, EMBED + MODEL + (suffix.endsWith('/opposite') ? '/front' : '/opposite'));
      }
      assert.deepEqual(chatConnections, []);
      assert.deepEqual(foreign, []);
    } finally { await page.context().close(); }
    mark(report, `All standalone paths and replacement at ${width} CSS px`);
  }
  await assertRaw(port, EMBED);
  assert.equal((await request(port, EMBED)).status, 401);
}

async function tokenEmbedCheck(fixture, root, report) {
  const token = path.join(root, 'fixture.token');
  fs.writeFileSync(token, 'fixture-token\n');
  await withIsolatedHost(fixture, ['--token-file', token], async ({ port }) => {
    const login = await request(port, '/login', { method: 'POST', body: 'token=fixture-token' });
    assert.equal(login.status, 302);
    const cookie = login.headers['set-cookie'][0].split(';')[0];
    assert.equal((await request(port, '/', { headers: { cookie } })).status, 200);
    assert.equal((await request(port, EMBED, { headers: { cookie } })).status, 404);
  });
  mark(report, 'Identity denial, raw-path 404s and authenticated token-mode refusal');
}

function isolated(journey) {
  return async ({ report, chromeBin }) => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-forge-gate-'));
    const previous = process.env.PENTACLE_CHROME;
    let browser;
    try {
      if (chromeBin) process.env.PENTACLE_CHROME = chromeBin;
      browser = await chromium.launch({
        headless: true, chromiumSandbox: true,
        executablePath: process.env.PENTACLE_CHROME,
        args: headlessChromeArgs([], { playwright: true }),
      });
      mark(report, 'Forge browser and fixture host', { browser: browser.version(), platform: process.platform, release: os.release() });
      const fixture = await writeForgeDashboardFixture(root);
      await withIsolatedHost(fixture, tailnetArgs(operator, true), async ({ port }) => {
        const origin = 'http://127.0.0.1:' + port;
        const page = await pageFor(browser);
        const errors = [];
        page.on('pageerror', error => errors.push(error.message));
        page.on('requestfailed', req => errors.push(req.failure()?.errorText + ' ' + new URL(req.url()).pathname));
        page.on('response', response => {
          if (response.status() >= 400) errors.push(response.status() + ' ' + new URL(response.url()).pathname);
        });
        try { await journey({ page, browser, origin, port, report, fixture }); }
        catch (error) {
          report.note('Forge failure page: ' + JSON.stringify({
            address: new URL(page.url()).pathname,
            text: (await page.locator('body').innerText({ timeout: 1000 })).slice(0, 500),
            errors,
          }));
          throw error;
        } finally { await page.context().close(); }
      });
      if (journey === embedJourney) await tokenEmbedCheck(fixture, root, report);
    } finally {
      try { await browser?.close(); }
      finally {
        if (previous === undefined) delete process.env.PENTACLE_CHROME;
        else process.env.PENTACLE_CHROME = previous;
        fs.rmSync(root, { recursive: true, force: true });
      }
    }
  };
}

module.exports = [
  ['next-forge-home', isolated(homeJourney)],
  ['next-forge-model', isolated(modelJourney)],
  ['next-forge-part', isolated(partJourney)],
  ['next-forge-card', isolated(cardJourney)],
  ['next-forge-refresh', isolated(refreshJourney)],
  ['next-forge-phone', isolated(phoneJourney)],
  ['next-forge-address', isolated(addressJourney)],
  ['next-forge-quiet', isolated(quietJourney)],
  ['next-forge-embed', isolated(embedJourney)],
];
