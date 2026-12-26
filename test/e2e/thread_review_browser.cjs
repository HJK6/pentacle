'use strict';

// Standalone focused browser journey. Build the production panel and shared
// cards in memory. All reads, writes and assets stay inside the fixture.
const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require('playwright');
const { headlessChromeArgs } = require('./lib/chrome_launch.cjs');
const { build } = require('esbuild');

// All pending mounts the same decision editor inside a more compact row.
// Verify its own styles and host replacement preserve the shared behavior.
async function longProposalNote(page, note) {
  const text = Array.from({ length: 48 }, (_, i) => 'Review line ' + (i + 1)).join('\n');
  await note.fill(text);
  const paint = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  const measure = () => note.evaluate(el => ({
    text: el.value, resize: getComputedStyle(el).resize, minimum: getComputedStyle(el).minHeight,
    height: el.offsetHeight, top: el.scrollTop, focused: el === document.activeElement,
    start: el.selectionStart, end: el.selectionEnd, direction: el.selectionDirection,
  }));
  const original = await measure();
  assert.equal(original.resize, 'vertical');
  assert.equal(original.minimum, '56px');
  await note.evaluate(el => el.scrollIntoView({ block: 'center' }));
  const box = await note.boundingBox();
  const x = box.x + box.width - 5, y = box.y + box.height - 5;
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x, y + 80, { steps: 8 });
  await page.mouse.up();
  await note.focus();
  await note.evaluate(el => {
    const start = el.value.indexOf('Review line 24');
    el.setSelectionRange(start, start + 14, 'backward');
    el.scrollTop = Math.floor((el.scrollHeight - el.clientHeight) / 2);
  });
  await paint();
  const before = await measure();
  assert.ok(before.height > original.height + 40 && before.top > 100 && before.focused);
  await page.evaluate(() => { window.review.controller.update({ sessions: [] }); });
  await paint();
  assert.deepEqual(await measure(), before);
  await page.evaluate(async () => {
    window.review.threads.find(row => row.thread_id === 'merge').title = 'Updated trails';
    await window.review.panel.refreshReview();
  });
  await page.getByRole('button', { name: 'Open Updated trails in chat' }).waitFor();
  await paint();
  assert.deepEqual(await measure(), before);
  assert.equal(await page.locator('[data-option-value="approve"]').getAttribute('aria-checked'), 'true');
  console.log('PASS queue proposal note layout, refresh, focus, selection and scroll');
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
    const pending = page.locator('.threads-list-heading button');
    const select = id => page.locator('.threads-pending-row[data-question-id="' + id + '"] .threads-pending-select').click();
    const option = value => page.locator('[data-option-value="' + value + '"]');
    const send = page.locator('.next-question-send');
    const note = page.locator('.next-question-own');
    const detail = name => page.getByRole('button', { name: 'Open ' + name + ' in chat', exact: true }).click();
    const back = () => page.getByRole('button', { name: '‹ All pending', exact: true }).click();
    const calls = () => page.evaluate(() => window.review.calls);
    const shot = async name => {
      if (process.env.REVIEW_CAPTURE_DIR) await page.screenshot({ path: path.join(process.env.REVIEW_CAPTURE_DIR, name + '.png') });
    };
    assert.equal(await pending.textContent(), 'All pending · 5 ›');
    assert.equal(await page.locator('.threads-row').count(), 7);
    assert.match(await page.locator('.threads-list-body').textContent(), /Review · 3 · Showing 2/);
    await shot('list');
    await pending.click();
    assert.equal(await page.locator('.threads-pending-row').count(), 5);
    await page.locator('.next-question-card').waitFor();
    assert.equal(await page.locator('.next-question-card').count(), 1);
    assert.equal(await page.locator('.next-question-card').evaluate(card => getComputedStyle(card).boxShadow), 'none');
    await shot('queue');
    await select('q-close');
    assert.ok(await send.isDisabled());
    assert.equal(await page.locator('.next-question-skip,.next-question-later').count(), 0);
    await option('approve').click();
    await longProposalNote(page, note);
    await note.fill('Only if the pause fix has shipped');
    await detail('Voice notes');
    await page.locator('.chat-inline-questions .nq-form').waitFor();
    assert.equal(await note.inputValue(), 'Only if the pause fix has shipped');
    assert.equal(await option('approve').getAttribute('aria-checked'), 'true');
    assert.equal((await calls()).length, 0);
    await note.scrollIntoViewIfNeeded();
    await shot('chat');
    await back();
    await note.fill('');
    await option('not_now').click();
    await send.click();
    await page.locator('[data-question-id="q-close"]').waitFor({ state: 'detached' });
    assert.deepEqual((await calls())[0].selections, ['not_now']);
    await page.getByRole('button', { name: 'Back to threads' }).click();
    const closeRow = page.locator('[data-thread-id="close"]');
    assert.match(await closeRow.textContent(), /Work continues/);
    await closeRow.click();
    await page.getByRole('button', { name: 'View suggestion' }).click();
    assert.ok(await send.isDisabled());
    await option('keep_open').click();
    await send.click();
    await page.getByRole('button', { name: 'Release hold' }).click();
    await page.getByText('Hold released.', { exact: false }).waitFor();
    assert.equal((await calls())[2].release_hold, true);
    await page.locator('.threads-back').click();
    await pending.click();
    await select('q-merge');
    const preview = page.locator('.threads-merge-preview');
    assert.match(await preview.textContent(), /Merge into Trail maps.*3 links/);
    assert.ok(await send.isDisabled());
    await option('approve').click();
    assert.equal((await calls()).length, 3);
    await send.click();
    await preview.waitFor({ state: 'detached' });
    await select('q-return');
    assert.match(await page.locator('.threads-review-date').textContent(), /Return/);
    await option('approve').click();
    await send.click();
    await page.locator('[data-question-id="q-return"]').waitFor({ state: 'detached' });
    assert.deepEqual((await calls()).map(call => call.thread_id), ['close', 'close', 'close', 'merge', 'return']);
    assert.equal((await calls()).every(call => call.request_id && call.revision), true);
    await select('ask-finished');
    await option('iphone').click();
    await note.fill('On the small one');
    await send.click();
    await page.waitForFunction(() => window.review.answers.length === 1);
    const [answer] = await page.evaluate(() => window.review.answers);
    assert.deepEqual(answer.payload, { selections: ['iphone'], custom_text: 'On the small one', submit: true });
    assert.equal(await page.evaluate(() => window.review.appends.length), 0);
    await page.evaluate(() => window.review.close());
    await context.close();
    assert.deepEqual(errors, []);
    console.log('PASS thread review browser: list, queue, chat, dismissal, hold, merge preview, defer, finished question');
  } finally { await browser.close(); }
}
journey().catch(error => { console.error(error); process.exitCode = 1; });
