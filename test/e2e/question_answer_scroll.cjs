'use strict';

// Real form redraws, native textarea scrolling and a native corner drag need layout.
const assert = require('node:assert/strict');
const path = require('node:path');
const { build } = require('esbuild');
const { chromium } = require('playwright');
const { headlessChromeArgs } = require('./lib/chrome_launch.cjs');

const root = path.resolve(__dirname, '../..');
const text = Array.from({ length: 48 }, (_, i) => 'Line ' + (i + 1) + ' of a long answer').join('\n');
const failures = [];
function check(label, condition) {
  if (!condition) failures.push(label);
}

function mount({ surface, typed }) {
  window.unmount?.();
  const host = document.getElementById('fixture');
  host.replaceChildren();
  host.className = surface === 'thread' ? 'chat-inline-questions' : '';
  const question = { question_id: 'q-long', producer_stream_id: 'fixture:v2-lead', state: 'open',
    response_mode: 'single_choice', allow_custom: true, answer: null, snoozed_until: null,
    options: [{ label: 'Short', value: 'short' }, { label: 'Long', value: 'long' }] };
  if (typed) question.card = { v: 1, kind: 'decision' };
  const original = { notification_id: 'n-long', producer: 'agent_question.v1', state: 'open',
    severity: 'info', created_at: new Date().toISOString(), title: 'Which draft?', body: 'First draft',
    actions: [{ kind: 'yes_no' }], question };
  const control = window.createQuestions({ document, notifications: [original], storage: null });
  const thread = { level: 'thread', threadId: 'th-draft',
    questions: [{ id: 'q-long', notificationId: 'n-long', revisionId: null }] };
  thread.threadScope = { active: true, context: thread };
  const remove = surface === 'thread' ? control.mountCards(host, thread)
    : surface === 'home' ? control.mountList(host) : control.mountCard(host);
  if (surface === 'popover') control.openCard();
  window.unmount = () => { remove(); control.dispose(); };
  let revision = 0;
  window.refreshQuestion = kind => {
    if (kind === 'thread') return remove.update(thread);
    if (kind === 'session') return control.update({ sessions: [] });
    const next = { ...original, body: 'Updated draft ' + ++revision };
    const sibling = { ...original, notification_id: 'n-other', title: 'Another draft',
      question: { ...question, question_id: 'q-other' } };
    control.update({ notifications: [next, sibling] });
  };
}

async function exercise(page, surface, typed) {
  const name = surface + (typed ? '/typed' : '/plain');
  await page.evaluate(mount, { surface, typed });
  const field = page.locator('.next-question-form[data-question-id="q-long"] > textarea.next-question-own');
  await field.waitFor({ state: 'visible' });
  assert.equal(await field.evaluate(el => !!el.closest('.nq-form')), typed, name + ' rendered the expected form');
  const paint = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  const measure = () => field.evaluate(el => ({
    value: el.value, start: el.selectionStart, end: el.selectionEnd, direction: el.selectionDirection,
    active: el === document.activeElement, top: el.scrollTop, height: el.offsetHeight,
    limit: el.scrollHeight - el.clientHeight, resize: getComputedStyle(el).resize,
  }));
  const refresh = async kind => { await page.evaluate(k => window.refreshQuestion(k), kind); await paint(); };
  const compare = (why, a, b) => {
    check(name + ' ' + why + ' text', b.value === a.value);
    check(name + ' ' + why + ' caret', b.active && b.start === a.start && b.end === a.end && b.direction === a.direction);
    check(name + ' ' + why + ' scroll', Math.abs(b.top - a.top) <= 1);
    check(name + ' ' + why + ' height', b.height === a.height);
    console.log(name, why, 'scroll', a.top, b.top, 'height', a.height, b.height, 'focus', b.active);
  };
  await field.fill(text);
  await field.evaluate(el => el.setSelectionRange(el.value.length, el.value.length));
  await page.keyboard.type(' END');
  await paint();
  const before = await measure();
  assert.equal(before.value, text + ' END');
  assert.ok(before.limit > 100 && before.top > 100, 'Typing must start with a scrolled long answer');
  await refresh('notifications');
  compare('list', before, await measure());
  await field.focus();
  await field.evaluate(el => {
    const i = el.value.indexOf('Line 24');
    el.setSelectionRange(i, i + 7, 'backward');
    el.scrollTop = Math.floor((el.scrollHeight - el.clientHeight) / 2);
  });
  const middle = await measure();
  await refresh('session');
  compare('middle', middle, await measure());
  await page.keyboard.type('Middle');
  check(name + ' insertion', (await measure()).value === before.value.replace('Line 24', 'Middle'));
  if (surface === 'thread') {
    const prior = await measure();
    await refresh('thread');
    compare('inline', prior, await measure());
  }

  const drag = async delta => {
    await field.evaluate(el => el.scrollIntoView({ block: 'center' }));
    const box = await field.boundingBox();
    const x = box.x + box.width - 5, y = box.y + box.height - 5;
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x, y + delta, { steps: 8 });
    await page.mouse.up();
    await paint();
  };
  check(name + ' resize enabled', before.resize === 'vertical');
  await drag(105);
  const grown = await measure();
  check(name + ' grow', grown.height > before.height + 55);
  await field.focus();
  await field.evaluate(el => { el.scrollTop = 130; });
  const dragged = await measure();
  await refresh('notifications');
  compare('dragged', dragged, await measure());
  await drag(-70);
  const shrunk = await measure();
  check(name + ' shrink', shrunk.height < grown.height - 25 && shrunk.height >= 50);
  await field.evaluate(el => { el.scrollTop = 100; el.blur(); });
  const scrolled = await measure();
  await refresh('session');
  const idle = await measure();
  check(name + ' idle refresh', !idle.active && idle.height === scrolled.height && Math.abs(idle.top - scrolled.top) <= 1);
  if (surface === 'home') {
    const other = page.locator('.next-question-form[data-question-id="q-other"] > textarea.next-question-own');
    assert.equal(await other.inputValue(), '');
    check(name + ' independent sizes', await other.evaluate(el => el.offsetHeight) === before.height);
  }
  const css = await field.evaluate(el => [getComputedStyle(el).minHeight, getComputedStyle(el).maxHeight]);
  check(name + ' bounds', parseFloat(css[0]) > 0 && parseFloat(css[1]) > parseFloat(css[0]) && parseFloat(css[1]) < 900);
  console.log('completed', name, 'resize', before.resize, before.height, grown.height, shrunk.height, css);
}

async function run() {
  const script = await build({ stdin: { contents: 'window.createQuestions = require("../../renderer/next/questions").createQuestions;', resolveDir: __dirname },
    bundle: true, platform: 'browser', target: 'chrome134', format: 'iife', write: false });
  const browser = await chromium.launch({ headless: true, args: headlessChromeArgs([], { playwright: true }), executablePath: process.env.QUESTION_BROWSER });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 }, serviceWorkers: 'block' });
    page.setDefaultTimeout(4000);
    const errors = [];
    page.on('pageerror', err => errors.push(err.message));
    const origin = 'https://questions.invalid';
    await page.route('**/*', route => {
      const url = new URL(route.request().url());
      if (url.origin !== origin) return route.abort();
      if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body:
        '<!doctype html><meta charset="utf-8"><link rel="stylesheet" href="/style.css">' +
        '<style>body{display:block;margin:20px}#fixture{width:540px;height:800px;overflow:auto}</style>' +
        '<main id="fixture"></main><script src="/fixture.js"></script>' });
      if (url.pathname === '/fixture.js') return route.fulfill({ contentType: 'text/javascript', body: script.outputFiles[0].text });
      if (url.pathname === '/style.css' || /^\/fonts\/[A-Za-z0-9_-]+\.woff2$/.test(url.pathname))
        return route.fulfill({ path: path.join(root, 'renderer/next', url.pathname) });
      return route.fulfill({ status: 404, body: '' });
    });
    await page.goto(origin);
    for (const surface of ['home', 'thread', 'popover']) for (const typed of [true, false]) {
      await exercise(page, surface, typed);
    }
    assert.deepEqual(errors, []);
    console.log('failures', JSON.stringify(failures));
    assert.deepEqual(failures, []);
    console.log('PASS question answer scroll');
  } finally {
    await browser.close();
  }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
