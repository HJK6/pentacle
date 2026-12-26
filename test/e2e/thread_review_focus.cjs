'use strict';

// A list refresh can complete while the selected ordinary question is still
// awaiting a live show and prompt status. Control only the fixture's show reply.
const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require('playwright');
const { headlessChromeArgs } = require('./lib/chrome_launch.cjs');
const { build } = require('esbuild');

async function exercise(page) {
  const back = page.getByRole('button', { name: 'Back to threads', exact: true });
  const editor = page.locator('.threads-pending-answer [data-question-id="ask-first"] textarea.next-question-own');
  const pixel = page.locator('.threads-pending-answer [data-option-value="pixel"]');
  const paint = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  const text = Array.from({ length: 48 }, (_, i) => 'Reply line ' + (i + 1)).join('\n');
  const start = text.indexOf('Reply line 24');
  const range = [start, start + 'Reply line 24'.length, 'backward'];
  const read = async () => {
    await paint();
    const view = await editor.evaluate(el => ({
      text: el.value, top: el.scrollTop, range: [el.selectionStart, el.selectionEnd, el.selectionDirection],
      editor: document.activeElement === el,
      back: document.activeElement === document.querySelector('.threads-pending-head button'),
      body: document.activeElement === document.body,
    }));
    assert.equal(view.text, text);
    assert.equal(await pixel.getAttribute('aria-checked'), 'true');
    assert.deepEqual(await page.evaluate(() => [window.review.answers.length, window.review.calls.length, window.review.appends.length]), [0, 0, 0]);
    delete view.text;
    return view;
  };
  async function position() {
    await editor.focus();
    await editor.evaluate((el, range) => {
      el.setSelectionRange(...range);
      el.scrollTop = Math.floor((el.scrollHeight - el.clientHeight) / 2);
    }, range);
    const before = await read();
    assert.ok(before.editor && before.top > 100);
    assert.deepEqual(before.range, range);
    return before;
  }

  await page.evaluate(async () => {
    const state = window.review;
    const rows = state.threads.filter(row => ['first', 'merge'].includes(row.thread_id));
    state.threads.splice(0, state.threads.length, ...rows);
    await state.panel.refreshReview();
  });
  await page.locator('.threads-list-heading button').click();
  await editor.waitFor();
  assert.equal(await page.locator('.threads-pending-row').count(), 2);
  assert.equal(await page.locator('.threads-pending-row[data-question-id="ask-first"] [aria-expanded="true"]').count(), 1);
  assert.equal(await page.locator('.threads-pending-row[data-question-id="q-merge"]').count(), 1);
  await pixel.click();
  await editor.fill(text);
  const original = await position();
  await page.evaluate(() => window.review.panel.refreshReview());
  assert.deepEqual(await read(), original);
  console.log('CONTROL ask-first q-merge pixel note focus backward scroll unchanged no-writes');

  await page.evaluate(() => {
    const state = window.review;
    state.gates = [];
    state.show = show => show.thread_id !== 'first' ? show : new Promise(resolve => {
      state.gates.push(() => resolve(show));
    });
  });
  async function invalidate(n) {
    const title = 'Trail refresh ' + n;
    await page.evaluate(async title => {
      const state = window.review;
      state.threads.find(row => row.thread_id === 'merge').title = title;
      await state.panel.refreshReview();
    }, title);
    await page.getByRole('button', { name: 'Open ' + title + ' in chat', exact: true }).waitFor();
    await page.waitForFunction(n => window.review.gates.length === n, n);
    assert.equal(await editor.count(), 0);
    assert.equal(await page.locator('.threads-pending-answer').textContent(), 'Checking question…');
  }
  async function release(n) {
    await page.evaluate(n => { window.review.gates[n - 1](); }, n);
    await paint();
  }

  await invalidate(1);
  await invalidate(2);
  await release(2);
  await editor.waitFor();
  const latest = await read();
  await release(1);
  const burst = await read();
  assert.deepEqual(burst, latest, 'stale verification changed the latest mount');

  // Re-establish the same starting position even if the first race lost focus.
  const again = await position();
  await invalidate(3);
  await back.focus();
  assert.ok(await back.evaluate(el => document.activeElement === el));
  await release(3);
  await editor.waitFor();
  const moved = await read();
  await page.evaluate(() => { window.review.show = null; });
  console.log('OBSERVED ' + JSON.stringify({ original, burst, again, moved }));
  const failures = [];
  for (const [name, before, after] of [['burst', original, burst], ['moved', again, moved]]) {
    if (name === 'burst' ? !after.editor : !after.back) failures.push(name + '.focus');
    if (before.range.some((v, i) => v !== after.range[i])) failures.push(name + '.range');
    if (Math.abs(before.top - after.top) > 1) failures.push(name + '.scroll');
  }
  return failures;
}

async function journey() {
  const root = path.resolve(__dirname, '../..');
  const script = await build({
    stdin: { contents: `
      window.PentacleChatView = require('../../renderer/src/shared_transcript_view.ts');
      const { openReview } = require('../../test/fixtures/thread_review.cjs');
      openReview(window, document.querySelector('#threads')).then(state => { window.review = state; });
    `, resolveDir: __dirname },
    bundle: true, platform: 'browser', target: 'chrome134', format: 'iife', write: false,
  });
  const browser = await chromium.launch({ headless: true, args: headlessChromeArgs([], { playwright: true }), executablePath: process.env.REVIEW_BROWSER });
  const errors = [];
  try {
    const context = await browser.newContext({ viewport: { width: 1360, height: 900 }, serviceWorkers: 'block' });
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    page.on('pageerror', error => errors.push(error.message));
    const origin = 'https://review.invalid';
    await context.route('**/*', route => {
      const url = new URL(route.request().url());
      if (url.origin !== origin) { errors.push('Unexpected external request'); return route.abort(); }
      if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body:
        '<!doctype html><meta charset="utf-8"><link rel="stylesheet" href="/style.css">' +
        '<style>body{display:flex;height:100dvh;margin:0}#threads.threads-list{margin:12px}</style>' +
        '<main id="threads"></main><script src="/fixture.js"></script>' });
      if (url.pathname === '/fixture.js') return route.fulfill({ contentType: 'text/javascript', body: script.outputFiles[0].text });
      if (url.pathname === '/style.css' || /^\/fonts\/[A-Za-z0-9_-]+\.woff2$/.test(url.pathname))
        return route.fulfill({ path: path.join(root, 'renderer/next', url.pathname) });
      return route.fulfill({ status: 404, body: '' });
    });
    await page.goto(origin);
    await page.waitForFunction(() => !!window.review);
    const failures = await exercise(page);
    await page.evaluate(() => window.review.close());
    await context.close();
    assert.deepEqual(errors, []);
    console.log('FAILURES ' + JSON.stringify(failures));
    assert.deepEqual(failures, [], 'ordinary reply verification focus');
    console.log('PASS ordinary reply verification focus');
  } finally { await browser.close(); }
}
journey().catch(error => { console.error(error); process.exitCode = 1; });
