'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { createQuestions } = require('../renderer/next/questions');
const { publication, transport } = require('./report_review_fixture');
const flush = () => new Promise(resolve => setImmediate(resolve));

async function setup(t, data = publication(), dictation) {
  const { window } = new JSDOM('<main></main><aside></aside><article></article>', { url: 'https://example.test/' });
  const document = window.document;
  const $ = selector => document.querySelector(selector);
  const all = selector => [...document.querySelectorAll(selector)];
  const { state, cc } = transport(data);
  const host = $('aside');
  let shown;
  data.notice.question.spec_id = 'spec-a';
  const control = createQuestions({ document, notifications: [data.notice], storage: null, cc, dictation: dictation && { ...dictation, take: () => dictation }, buildId: 'build-17',
    inventory: { lanes: [{ lane_id: 'lane-a', title: 'Fleet', members_total: 1, progress: { members: [{ spec_id: 'spec-a', title: 'Rollout' }] } }] },
    report: { open(key) { shown = key; return host; }, showing: () => shown, close() { shown = null; host.replaceChildren(); } } });
  t.after(() => { control.dispose(); window.close(); });
  control.mountCard($('main'), {});
  $('.nq-row').click();
  await flush();
  const click = async selector => { assert.ok($(selector), selector); $(selector).click(); await flush(); };
  const key = async key => { $('.rv-box textarea').dispatchEvent(new window.KeyboardEvent('keydown', { key, bubbles: true })); await flush(); };
  const add = async (selector, text) => { await click(selector); $('.rv-box textarea').value = text; await key('Enter'); };
  const frame = async () => { control.assetFrame({ type: 'asset.update', session_key: { stream_id: data.asset.stream_id },
    asset_id: data.asset.asset_id, revision: state.asset.revision }); await flush(); };
  return { $, all, click, add, key, state, control, window, frame, open: () => click('.nq-report-tile') };
}
const pool = '[data-section-id="pool"] ';
const metrics = '[data-section-id="metrics"] ';
const answer = { comment_id: 'c', author: 'operator', section_id: 'pool', block_id: 'steps', part: 1, text: 'When?', sent_revision: 1,
  waits_on: 'operator', replies: [{ comment_id: 'r', author: 'fixture:author', text: 'Today', sent_revision: 2 }] };

test('8, 9, 14: the host forwards only opted-in reads and publication-bound review verbs', async () => {
  const client = Object.create(require('../main/chat_stream_client'));
  client.sendCommand = payload => payload;
  const handlers = new Map();
  require('../main/asset_ipc_bridge').registerAssetIpcHandlers({ handle: (name, fn) => handlers.set(name, fn) }, client);
  const cc = require('../renderer/web_cc').buildCc({
    fire() {}, on() {},
    call: (channel, args) => handlers.get(channel)(null, args),
  }, {});
  for (const [verb, fields] of Object.entries({
    get: { report_schema: 2, client_name: 'web', client_build: 'build-17' },
    'section.accept': { section_id: 'pool', accepted: false }, 'review.submit': { submit_id: 's', question_id: 'q' },
    'comment.add': { section_id: 'pool', part: 0, body: 'Why?', block_id: 'steps' },
    'comment.edit': { comment_id: 'c', body: 'When?' }, 'comment.delete': { comment_id: 'c' },
    'comment.resolve': { comment_id: 'c', resolved: true },
  })) {
    const args = { stream_id: 'a:b', asset_id: 'a', ...fields, ...(verb === 'get' ? {} : { expected_revision: 1 }) };
    const method = 'asset' + verb.split('.').map(s => s[0].toUpperCase() + s.slice(1)).join('');
    const reply = await cc[method](args);
    assert.deepEqual(reply, { ok: true, type: 'asset.' + verb, ...args });
  }
  assert.deepEqual(client.assetGet({ asset_id: 'old' }), { type: 'asset.get', asset_id: 'old' });
});

test('22–25, 29, 31, 36: outline, checks, partial Submit and the same card inside a lane', async t => {
  const { $, all, state, click, control, open } = await setup(t);
  assert.equal(state.log[0][1].report_schema, 2);
  assert.equal(state.log[0][1].client_build, 'build-17');
  assert.equal(state.log[0][1].client_name, 'web');
  assert.equal($('.nq-report-reject'), null);
  assert.equal($('.nq-report-submit').disabled, true);
  control.mountCards($('article'), { level: 'spec', specId: 'spec-a' });
  await click('article .nq-report-tile');
  assert.equal(all('.rv-row').length, 18);
  assert.equal(all('.rv-group').length, 3);
  assert.equal(all('.rv-dot').length, 7);
  assert.equal($('.rv-progress b').textContent, '0 of 7');
  assert.match($('.rv-row').textContent, /Plan.*This week.*Raise the limit/);
  assert.match($('.rv-title').textContent, /Build fleet.*fixture.*Revision 1.*4m ago/);
  assert.equal($('.rv-body'), null);
  await click(pool + '.rv-toggle');
  assert.equal($('.rv-change span').textContent, 'Workers');
  assert.equal($('.rv-change s').textContent, '4');
  assert.equal($('.rv-change s').nextSibling.textContent, ' → ');
  assert.equal($('.rv-change b').textContent, '6');
  assert.equal($('.rv-fact').textContent, 'OwnerBuild team');
  await click(metrics + '.rv-toggle');
  assert.equal(all('.rv-body').length, 1);
  await click(metrics + '.rv-toggle');
  assert.equal($('.rv-body'), null);
  await click(pool + '.rv-check');
  assert.equal($(pool + '.rv-check').getAttribute('aria-pressed'), 'true');
  assert.equal($(pool + '.rv-dot'), null);
  assert.equal($('.rv-progress b').textContent, '1 of 7');
  await click(pool + '.rv-check');
  assert.equal(state.review.accepts.length, 0);
  assert.ok($(pool + '.rv-dot'));
  await click(pool + '.rv-check');
  await click('article .nq-report-submit');
  assert.match($('.nq-report-sent').textContent, /Sent to .*1 accepted.*6 left/);
  assert.equal($(pool + '.rv-check').disabled, true);
  assert.equal($('.nq-report-submit').disabled, true);
  await click('.rv-rest');
  assert.equal(state.review.unsent.accepts, 6);
  assert.equal(all('.rv-segments .accepted').length, 7);
  await open();
  await click('.nq-report-submit');
  assert.equal($('.rv-row'), null);
  assert.equal(state.log.find(([k]) => k === 'assetReviewSubmit')[1].question_id, 'review-1');
  assert.ok(state.log.every(([k,a]) => k === 'assetGet' || a.expected_revision === 1));
});

test('25–28: selection, dismissal, report, section and part notes, counts and delete', async t => {
  const { $, all, click, state, open, add, key, window, frame } = await setup(t);
  await open();
  window.getSelection().selectAllChildren($('.rv-title'));
  await click('.rv-title');
  assert.equal($('.rv-box'), null);
  window.getSelection().removeAllRanges();
  await click('.rv-title');
  assert.ok($('.rv-title.is-picked'));
  await key('Escape');
  assert.equal($('.rv-box'), null);
  await click('.rv-title');
  await click('.rv-progress');
  assert.equal($('.rv-box'), null);
  await add('.rv-title', 'Overall');
  assert.equal($('.rv-title + .rv-notes .rv-note').textContent.includes('Overall'), true);
  await add(pool + '.rv-comment', 'Section');
  assert.equal($(pool + '.rv-dot'), null);
  await add('[data-block-id="notes"] [data-part="0"]', 'Owner?');
  await add('[data-block-id="steps"] [data-part="1"]', 'Queue?');
  await add('[data-block-id="steps"] [data-part="1"]', 'Again');
  await add('[data-block-id="limit"]', 'Limit?');
  assert.deepEqual(state.review.comments.map(c => [c.section_id, c.block_id, c.part]), [
    ['intro', null, null], ['pool', null, null], ['pool', 'notes', 0], ['pool', 'steps', 1], ['pool', 'steps', 1], ['pool', 'limit', null],
  ]);
  assert.equal(all('.rv-note').length, 6);
  assert.equal($(pool + '.rv-comment').textContent, '5');
  await click('.rv-body [aria-label="Delete"]');
  assert.equal($(pool + '.rv-comment').textContent, '4');
  await click(metrics + '.rv-check');
  const counts = () => all('.nq-report-counts span').map(el => el.textContent);
  assert.deepEqual(counts(), ['1 accepted', '5 comments', '5 left']);
  await click('.nq-report-submit');
  assert.deepEqual(counts(), ['0 accepted', '0 comments', '5 left']);
  assert.equal($(pool + '.rv-comment.sent').textContent, '4');
  assert.equal($('[aria-label="Delete"]'), null);
  await click(pool + '.rv-comment');
  $('.rv-box textarea').value = 'Keep';
  await frame();
  assert.equal($('.rv-box textarea').value, 'Keep');
  await key('Enter');
  assert.equal($(pool + '.rv-comment').textContent, '1');
});

test('28: spoken notes, cancellation and failure use the recording panel', async t => {
  let fail = true, cancels = 0;
  const { $, click, state, open } = await setup(t, publication(), { supported: () => true,
    start: async () => {}, stop: async () => { if (fail) throw Error('No voice'); return 'Hello'; }, cancel: async () => { cancels++; } });
  await open();
  await click('.rv-title');
  await click('.nq-report-mic');
  assert.equal($('.next-voice-panel').hidden, false);
  await click('.next-voice-cancel');
  assert.equal(cancels, 1);
  await click('.nq-report-mic');
  await click('.rv-send');
  assert.equal($('.rv-box textarea').hidden, false);
  assert.match($('.nq-report-comment-error').textContent, /No voice/);
  assert.equal(state.review.comments.length, 0);
  fail = false;
  await click('.nq-report-mic');
  await click('.rv-send');
  assert.equal(state.review.comments[0].text, 'Hello');
  assert.equal($('.rv-box'), null);
});

test('29–31: Next wraps, resolves and replies on a second publication, Done sends without drafts', async t => {
  const data = publication(2);
  data.review.comments = [structuredClone(answer)];
  const { $, click, state, open, add, frame } = await setup(t, data);
  await open();
  assert.ok($(pool + '.rv-comment.wait'));
  await click('.rv-rest');
  assert.match($('.rv-answer').textContent, /fixture:author.*Today/);
  await click('.rv-rest');
  assert.ok($(metrics + '.rv-body'));
  await click('[data-section-id="region4"] .rv-toggle');
  await click('.rv-rest');
  assert.ok($(pool + '.rv-body'));
  await add('.rv-reply', 'Good');
  assert.equal(state.review.comments[0].replies[1].text, 'Good');
  await click('.rv-note [aria-label="Delete"]');
  state.review.comments = [structuredClone(answer)];
  await frame();
  await click('.rv-resolve');
  assert.equal($('.rv-note'), null);
  Object.assign(state.review, { asked: [{ section_id: 'pool', state: 'done' }], left: 0 });
  await frame();
  assert.ok($('.rv-segments .done'));
  assert.equal($('.nq-report-submit').textContent, 'Done');
  await click('.nq-report-submit');
  assert.equal($('.rv-row'), null);
});

test('33: missing review, Retry, stale write, read-only replacement until cleared', async t => {
  const data = publication();
  const { $, click, state, open, control } = await setup(t, { ...data, review: null });
  assert.equal($('.nq-report-submit').disabled, true);
  assert.match($('.nq-report-error-text').textContent, /review/);
  state.review = data.review;
  await click('.nq-report-retry');
  await open();
  Object.assign(state, publication(2));
  await click(pool + '.rv-check');
  assert.match($('.rv-title').textContent, /Revision 2/);
  assert.equal($(pool + '.rv-check').disabled, true);
  await click('.rv-title');
  assert.equal($('.rv-box'), null);
  assert.equal($('.nq-report-submit').disabled, true);
  control.update({ notifications: [] });
  assert.equal($('.rv-row'), null);
});

test('34, 35: all charts and table types, stable numeric order, nulls last, published anchors and Show all', async t => {
  const data = publication();
  const body = JSON.parse(data.asset.body);
  const [line, bar, split, table] = body.sections[1].blocks;
  line.series.push({ name: 'Delta', values: [-1234.567, 0] });
  bar.rows.push({ label: 'Other', value: 24 });
  table.rows.push([['alpha'], 5, 0, { text: 'busy' }], ...Array.from({ length: 19 }, () => [['z'], null, null, null]));
  table.rows[4][0] = [];
  data.asset.body = JSON.stringify(body);
  const { $, all, click, state, open, add } = await setup(t, data);
  await open();
  await click(metrics + '.rv-toggle');
  assert.deepEqual(all('.rv-stat').map(tile => [...tile.children].map(el => el.textContent)),
    [['42', '+2', 'Jobs'], ['4', 'workers'], ['8', 'waiting'], ['3', 'regions']]);
  assert.ok($('.rv-stat .up'));
  assert.match($('.rv-line').textContent, /-1,234.57 s/);
  assert.equal(all('.rv-line circle').length, 4);
  assert.equal(all('.rv-line [stroke-dasharray]').length, 1);
  assert.match($('.rv-bar').textContent, /33%.*67%/);
  assert.equal(all('.rv-split i').length, split.parts.length);
  const order = () => all('tbody tr[data-part]').map(r => Number(r.dataset.part));
  assert.equal(order().length, 20);
  await click('.rv-more');
  assert.equal(order().length, 23);
  for (const [i, expected] of [[1,[2,3,0,1]], [1,[0,2,3,1]], [0,[3,2,0,1]], [0,[5,6,7,8]], [3,[0,3,2,1]], [3,[2,0,3,1]], [2,[3,0,2,1]]]) {
    await click('th:nth-child(' + (i + 1) + ') button');
    assert.deepEqual(order().slice(0, 4), expected);
    if (i === 0) assert.equal(order().at(-1), 4);
  }
  assert.equal($('tr[data-part="0"] .rv-fill').style.width, '50%');
  await add('tbody tr:first-child td', 'Check this');
  assert.equal(state.review.comments[0].part, 3);
  assert.ok($('tbody tr:first-child + tr .rv-note'));
});

test('14, 24, 31: adjacent clicks survive a pending write and a Submit retry uses the same identity across reconnect', async t => {
  const { $, open, state, click, control } = await setup(t);
  await open();
  $(pool + '.rv-check').click();
  $(metrics + '.rv-check').click();
  await flush();
  assert.equal(state.review.unsent.accepts, 2);
  state.failWrite = 'disconnected';
  await click('.nq-report-submit');
  state.failWrite = '';
  control.assetFrame({ type: '__reconnect' });
  await flush();
  assert.equal(state.log.at(-1)[0], 'assetGet');
  await click('.nq-report-submit');
  const ids = () => state.log.filter(([k]) => k === 'assetReviewSubmit').map(([, a]) => a.submit_id);
  assert.ok(ids()[0]);
  assert.deepEqual(ids(), [ids()[0], ids()[0]]);
  await click('[data-section-id="region0"] .rv-check');
  await click('.nq-report-submit');
  assert.notEqual(ids()[2], ids()[0]);
});

test('a saved final Submit shows its delivery state and retries the existing receipt', async t => {
  const { $, open, state, click } = await setup(t);
  await open();
  await click('.rv-rest');
  state.submitDelivery = 'pending';
  await click('.nq-report-submit');
  let receipt = $('.nq-report-sent');
  assert.ok(receipt && !receipt.hidden);
  assert.equal(receipt.textContent, 'Delivery pending');
  assert.ok($('.nq-report-submit'));

  state.submitDelivery = 'superseded';
  await click('.nq-report-submit');
  receipt = $('.nq-report-sent');
  assert.ok(receipt && !receipt.hidden);
  assert.equal(receipt.textContent, 'Submission superseded');
  const ids = state.log.filter(([verb]) => verb === 'assetReviewSubmit').map(([, call]) => call.submit_id);
  assert.equal(ids.length, 2);
  assert.equal(ids[1], ids[0]);
});

test('14, 28, 33: replacing the publication while transcribing cannot send old words to the new report', async t => {
  let finish;
  const { $, open, state, click, frame } = await setup(t, publication(), {
    supported: () => true, start: async () => {}, cancel: async () => {},
    stop: () => new Promise(resolve => { finish = resolve; }),
  });
  await open();
  await click('.rv-title');
  await click('.nq-report-mic');
  await click('.rv-send');
  Object.assign(state, publication(2));
  await frame();
  finish('Only for revision one');
  await flush();
  assert.equal(state.log.some(([name]) => name === 'assetCommentAdd'), false);
  assert.equal($('.rv-box'), null);
  assert.equal($('.rv-check').disabled, true);
});

test('29: Next from an unasked row follows outline order, wraps to intro and never accepts it', async t => {
  const data = publication();
  data.review.comments = [{ ...answer, section_id: 'intro', block_id: null, part: null }];
  data.review.asked = ['intro', 'pool', 'region0'].map(section_id => ({ section_id, state: 'open' }));
  data.review.left = 3;
  const { $, open, click, state } = await setup(t, data);
  await open();
  await click(metrics + '.rv-toggle');
  await click('.rv-rest');
  assert.ok($('[data-section-id="region0"] .rv-body'));
  await click('.rv-rest');
  assert.equal($('.rv-body'), null);
  assert.ok($('.rv-title + .rv-notes .rv-resolve'));
  assert.equal(state.log.some(([name]) => name === 'assetSectionAccept'), false);
});

test('26: typed words and their target survive another part, a row change, Next and Escape', async t => {
  const data = publication(2);
  data.review.comments = [structuredClone(answer)];
  const { $, open, click, key, state } = await setup(t, data);
  await open();
  await click(pool + '.rv-toggle');
  await click('.rv-fact');
  const field = $('.rv-box textarea');
  field.value = 'Keep this on the owner';
  for (const selector of ['.rv-change', metrics + '.rv-toggle', '.rv-rest', pool + '.rv-toggle']) {
    await click(selector);
    assert.equal($('.rv-box textarea'), field);
    assert.equal(field.value, 'Keep this on the owner');
    if (selector === '.rv-rest') assert.ok($('[data-section-id="region0"] .rv-body'));
  }
  assert.ok($('.rv-fact.is-picked'));
  await key('Escape');
  assert.equal($('.rv-box textarea'), field);
  await key('Enter');
  const saved = state.review.comments.at(-1);
  assert.deepEqual([saved.block_id, saved.part, saved.text], ['notes', 0, 'Keep this on the owner']);
});

for (const arrival of ['Next', 'update', 'sort']) {
  test('25, 29, 35: reveal a hidden table thread on ' + arrival, async t => {
    const data = publication(2);
    const body = JSON.parse(data.asset.body);
    const table = body.sections[1].blocks.at(-1);
    for (let i = 0; i < 20; i++) table.rows.push([['Extra'], 100 + i, null, null]);
    data.asset.body = JSON.stringify(body);
    const part = arrival === 'sort' ? 2 : 22;
    const note = { ...answer, section_id: 'metrics', block_id: table.id, part };
    if (arrival !== 'update') data.review.comments = [note];
    const { $, all, open, click, frame, state } = await setup(t, data);
    await open();
    await click(pool + '.rv-toggle');
    if (arrival === 'Next') await click('.rv-rest');
    else {
      await click(metrics + '.rv-toggle');
      assert.equal(all('tbody tr[data-part]').length, 20);
      if (arrival === 'sort') {
        await click('th:nth-child(2) button');
        await click('th:nth-child(2) button');
      } else {
        state.review.comments = [note];
        await frame();
      }
    }
    assert.equal($(metrics + '.rv-comment.wait').textContent, '1');
    assert.equal(all('tbody tr[data-part]').length, 23);
    assert.equal($('.rv-more'), null);
    assert.ok($('tr[data-part="' + part + '"] + tr .rv-answer'));
  });
}

test('22, 30, 31: use known seat names and fall back to stream IDs without another read', async t => {
  const data = publication(2);
  data.review.comments = [structuredClone(answer)];
  const { $, open, click, state, control } = await setup(t, data);
  await open();
  await click('.rv-rest');
  await click(metrics + '.rv-check');
  await click('.nq-report-submit');
  const reads = state.log.length;
  assert.ok($('.rv-meta').textContent.startsWith(data.asset.stream_id));
  assert.ok($('.nq-report-sent').textContent.startsWith('Sent to ' + data.asset.stream_id));
  assert.equal($('.rv-answer b').textContent, 'fixture:author');
  control.update({ sessions: [
    { stream_id: data.asset.stream_id, display_name: 'Fleet lead' },
    { stream_id: 'fixture:author', display_name: 'Build lead' },
  ] });
  assert.ok($('.rv-meta').textContent.startsWith('Fleet lead'));
  assert.ok($('.nq-report-sent').textContent.startsWith('Sent to Fleet lead'));
  assert.equal($('.rv-answer b').textContent, 'Build lead');
  assert.equal(state.log.length, reads);
});

test('29: progress uses the returned left count and disappears when nothing is asked', async t => {
  const { $, open, frame, state } = await setup(t);
  await open();
  state.review.left = 3;
  await frame();
  assert.equal($('.rv-progress b').textContent, '4 of 7');
  Object.assign(state.review, { asked: [], left: 0 });
  await frame();
  assert.equal($('.rv-progress'), null);
  assert.equal($('.nq-report-submit').textContent, 'Done');
});

test('33: refused writes show plain sentences and log the code', async t => {
  const { $, open, click, state, window } = await setup(t);
  await open();
  const warn = t.mock.method(console, 'warn', () => {});
  for (const [code, message] of [
    ['report_card_missing', 'This card is no longer open.'],
    ['report_stale', 'This report has a newer version.'],
    ['comment_sent', 'This comment has already been sent.'],
    ['unexpected_code', 'The review could not be saved. Try again.'],
  ]) {
    state.failWrite = code;
    await click(pool + '.rv-check');
    assert.equal($('main .nq-feedback-error:not([hidden])').textContent, message);
    assert.equal(window.document.body.textContent.includes(code), false);
    assert.equal(warn.mock.calls.at(-1).arguments.at(-1), code);
  }
});
