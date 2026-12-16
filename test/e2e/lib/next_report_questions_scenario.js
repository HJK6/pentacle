'use strict';

// The web gate scenario for the report review card (spec_pentacle__report_question_cards_2026_12): the fixture card
// delivered as a notification frame, the report read through the asset calls, opened beside the card, commented on,
// and answered with Submit feedback and with Accept; at phone width the report takes the card's place. Each step is
// screenshotted beside its still. Recording is covered in jsdom (test/next_report_questions.test.js).

const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

const FIXTURE = path.join(__dirname, '..', '..', '..', 'services', 'chat-stream-v2', 'tests', 'fixtures', 'typed_cards_report_v1.json');

const REPORT = {
  schema_version: 1,
  title: 'Host migration report',
  sections: [
    { id: 'moves', title: 'What moved', status: 'done', blocks: [
      { id: 'b1', type: 'para', runs: [{ type: 'text', text: 'The chat daemon moved to the new host on Tuesday and kept its sessions.' }] },
      { id: 'b2', type: 'para', runs: [{ type: 'text', text: 'Syncthing carries the memory tree; the publisher runs on the new host alone.' }] },
    ] },
    { id: 'next', title: 'What is left', status: 'in_progress', blocks: [
      { id: 'b3', type: 'para', runs: [{ type: 'text', text: 'The T7 volume is still attached to the old host.' }] },
    ] },
  ],
};

function notification(card, suffix) {
  return {
    notification_id: `report-notice-${suffix}`, producer: 'agent_question.v1', state: 'open', severity: 'info', title: card.title, body: card.body,
    created_at: new Date(Date.now() - 5 * 60000).toISOString(), actions: [{ kind: 'yes_no' }],
    question: {
      question_id: `report-${suffix}`, producer_stream_id: 'local:web-gate-1', response_mode: card.response_mode, options: card.options,
      state: 'open', answer: null, snoozed_until: null, spec_id: null, allow_custom: true, card: card.card,
    },
  };
}

async function reportQuestions(ctx) {
  const { session, report } = ctx;
  const card = JSON.parse(fs.readFileSync(FIXTURE, 'utf8')).cards[0];
  const notices = ['one', 'two', 'three'].map(suffix => notification(card, suffix));
  const wait = (expression, label) => session.waitFor(expression, { timeoutMs: ctx.timeoutMs, label });
  const resize = async (width, height, label) => {
    // innerWidth can change before the app's resize handler has laid out the panes.
    await session.eval(`window.__fixtureReportWidth = null;
      window.addEventListener('resize', () => {
        requestAnimationFrame(() => requestAnimationFrame(() => { window.__fixtureReportWidth = innerWidth; }));
      }, { once: true });`);
    await session.send('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile: false });
    await wait(`innerWidth === ${width} && window.__fixtureReportWidth === ${width}`, label);
  };
  const shot = name => session.screenshot(path.join(report.dir, name));
  const row = suffix => `.nq-row[data-question-id="report-${suffix}"]`;
  const emit = notice => session.eval(`(() => { window.__fixtureSocket.dispatchEvent(new MessageEvent('message', { data: JSON.stringify({ event: 'chat-stream:frame', args: [{ type: 'notification', notification: ${JSON.stringify(notice)} }], fixture: true }) })); return true; })()`);
  const capture = await session.send('Page.addScriptToEvaluateOnNewDocument', { source: `(() => { const Native=window.WebSocket; window.WebSocket=class extends Native { constructor(...args) { super(...args); window.__fixtureSocket=this; } }; })()` });
  const { visit } = require('./next_scenarios');
  try {
    await visit(ctx, 1440);
    await session.eval(`(() => {
      window.__fixtureAnswers = [];
      window.__fixtureAssetCalls = [];
      const comments = window.__fixtureComments = [];
      const report = ${JSON.stringify(card.card.report)};
      const row = args => args.stream_id === report.stream_id && args.asset_id === report.asset_id;
      const log = (name, args) => { window.__fixtureAssetCalls.push([name, args]); return row(args); };
      window.cc.notificationResolve = async (...args) => { window.__fixtureAnswers.push(args); return { ok: true }; };
      window.cc.promptList = async () => ({ ok: true, questions: [] });
      window.cc.notificationList = async args => ({ ok: true, notifications: ${JSON.stringify(notices)}.filter(item => (args?.notification_ids || []).includes(item.notification_id)) });
      window.cc.assetGet = async args => log('assetGet', args) ? { ok: true, asset: { asset_id: report.asset_id, title: ${JSON.stringify(REPORT.title)}, body: ${JSON.stringify(REPORT)}, revision: 1, updated_at: new Date(Date.now() - 4 * 60000).toISOString() } } : { ok: false, error: 'asset_not_found' };
      window.cc.assetCommentsList = async args => log('assetCommentsList', args) ? { ok: true, comments: comments.slice() } : { ok: false, error: 'asset_not_found' };
      window.cc.assetCommentAdd = async args => { if (!log('assetCommentAdd', args)) return { ok: false, error: 'asset_not_found' }; comments.push({ comment_id: 'c' + (comments.length + 1), section_id: args.section_id, block_id: args.block_id, body: args.body, created_at: new Date().toISOString(), resolved: false }); return { ok: true }; };
      window.cc.assetCommentDelete = async args => { log('assetCommentDelete', args); return { ok: true }; };
      return true;
    })()`);
    await emit(notices[0]);
    await wait("document.querySelector('.rail-button[aria-label^=\"Questions\"]')?.dataset.count === '1'", 'the rail counts the report question');
    await session.click('.rail-button[aria-label^="Questions"]');
    // One question waiting opens on its card; the list is one step back.
    await wait("document.querySelector('.nq-page')?.dataset.questionId === 'report-one'", 'the question mark opens the one report question');
    await session.click('.nq-back');
    await wait(`!!document.querySelector(${JSON.stringify(row('one'))})`, 'the report question is listed');
    report.ok('web-report-card: the list row reads REVIEW · REPORT', await session.eval(`document.querySelector(${JSON.stringify(row('one'))} + ' .nq-row-kind')?.textContent === 'REVIEW · REPORT'`));
    await session.click(row('one'));

    // ---- the card face (web-report-card)
    await wait("/^Report · \\d+m ago$/.test(document.querySelector('.nq-report-meta')?.textContent || '')", 'the report tile with its age');
    const face = await session.eval(`(() => ({ kind: document.querySelector('.nq-kind').textContent, tile: document.querySelector('.nq-report-title').textContent,
      chip: document.querySelector('.nq-report-chip').textContent, footer: [...document.querySelectorAll('.nq-footer-main button')].map(button => button.textContent),
      fits: document.documentElement.scrollWidth <= document.documentElement.clientWidth }))()`);
    report.ok('web-report-card: kind line, the tile, Reject and Accept', face.kind === 'REVIEW · REPORT' && face.tile === card.card.report.title && face.chip === 'Open report'
      && JSON.stringify(face.footer) === '["Reject","Accept"]' && face.fits, face);
    await session.eval('new Promise(resolve => setTimeout(resolve, 250))');
    await shot('next-report-card.png');

    // ---- the reason box (web-report-reject)
    await session.click('.nq-report-reject');
    await wait("!document.querySelector('.nq-reject').hidden", 'the reason box opens');
    report.ok('web-report-reject: the label, the box, Cancel and a disabled red Reject', await session.eval(`document.querySelector('.nq-reject .nq-label').textContent === 'Why you are rejecting it'
      && document.querySelector('.nq-reject-send').disabled && !!document.querySelector('.nq-reject-cancel') && document.querySelector('.nq-footer-main').closest('[hidden]') !== null`));
    await session.eval("(() => { const field = document.querySelector('.nq-reject-text'); field.value = 'The T7 volume has to move before this is done.'; field.dispatchEvent(new Event('input', { bubbles: true })); return true; })()");
    report.ok('web-report-reject: text enables the red Reject', await session.eval(`!document.querySelector('.nq-reject-send').disabled && getComputedStyle(document.querySelector('.nq-reject-send')).backgroundColor !== getComputedStyle(document.querySelector('.nq-reject-cancel')).backgroundColor`));
    await shot('next-report-reject.png');
    await session.click('.nq-reject-cancel');
    await wait("document.querySelector('.nq-reject').hidden && !!document.querySelector('.nq-report-accept')", 'Cancel brings the footer back');

    // ---- the report beside the card (web-report-open), with the viewer's own fonts
    await session.click('.nq-report-tile');
    await wait("!document.querySelector('.report-card')?.hidden && !!document.querySelector('.report-body .slot-asset-report-block') && !document.querySelector('.lanes-card').hidden", 'the report opens beside the card');
    const open = await session.eval(`(async () => {
      await document.fonts.ready;
      const mono = getComputedStyle(document.querySelector('.report-body .slot-asset-report-section-num')).fontFamily;
      const loaded = (await document.fonts.load('12px "IBM Plex Mono"')).length > 0 && (await document.fonts.load('12px "Space Grotesk"')).length > 0;
      return { chip: document.querySelector('.nq-report-chip').textContent, head: document.querySelector('.report-head h1').textContent, mono, loaded,
        card: document.querySelector('.report-body .slot-asset-report').classList.contains('is-card'), send: !!document.querySelector('.report-body .slot-asset-report-send-btn') };
    })()`);
    report.ok('web-report-open: in the dashboard seat in its from-a-card mode, with no Send to chat, and the chip reads Open beside',
      open.card && !open.send && open.chip === 'Open beside' && /\d+m ago$/.test(open.head), open);
    report.ok("the report's fonts are the viewer's own and load", /IBM Plex Mono/.test(open.mono) && /JetBrains/.test(open.mono) && open.loaded, open);
    await session.eval('new Promise(resolve => setTimeout(resolve, 400))');
    await shot('next-report-open.png');

    // ---- a press picks a part (web-report-pick); the plus opens the bare box (web-report-thread)
    await session.click('.report-body .slot-asset-report-block[data-block-id="b1"] .slot-asset-report-block-body');
    report.ok('web-report-pick: a press picks the part and opens nothing', await session.eval(`document.querySelector('.report-body .slot-asset-report-block[data-block-id="b1"]').classList.contains('is-picked') && !document.querySelector('.report-body .slot-asset-report-panel.is-open')`));
    // The pin fades in over 0.14 s: shoot it at rest.
    await session.eval('new Promise(resolve => setTimeout(resolve, 300))');
    await shot('next-report-pick.png');
    await session.click('.report-body .slot-asset-report-block[data-block-id="b1"] .slot-asset-report-comment-pin');
    await wait("!!document.querySelector('.report-body .slot-asset-report-panel.is-open .slot-asset-report-comment-input')", 'the comment box opens');
    report.ok('web-report-thread: the box docks with no heading, no copy of the part and no close', await session.eval(`(() => { const panel = document.querySelector('.report-body .slot-asset-report-panel');
      return panel.classList.contains('is-docked') && !panel.querySelector('.slot-asset-report-comment-heading') && !panel.querySelector('.slot-asset-report-selected') && !panel.querySelector('.slot-asset-report-panel-close'); })()`));
    await shot('next-report-thread.png');
    await session.eval("(() => { const field = document.querySelector('.report-body .slot-asset-report-comment-input'); field.value = 'Say which sessions it kept.'; field.dispatchEvent(new Event('input', { bubbles: true })); return true; })()");
    await session.click('.report-body .slot-asset-report-comment-submit');
    await wait("!!document.querySelector('.nq-report-feedback') && !document.querySelector('.report-body .slot-asset-report-panel.is-open')", 'the comment is added and the box closes');

    // ---- Submit feedback replaces Reject and Accept (web-report-feedback); the part reopens with its comment (web-report-followup)
    report.ok('web-report-feedback: one Submit feedback with the count', await session.eval(`(() => { const buttons = [...document.querySelectorAll('.nq-footer-main button')];
      return buttons.length === 1 && buttons[0].querySelector('.nq-count').textContent === '1' && buttons[0].textContent.startsWith('Submit feedback'); })()`));
    await shot('next-report-feedback.png');
    await session.click('.report-body .slot-asset-report-block[data-block-id="b1"] .slot-asset-report-block-body');
    await wait("/Say which sessions it kept/.test(document.querySelector('.report-body .slot-asset-report-panel.is-open .slot-asset-report-comment-list')?.textContent || '')", 'the commented part opens with its comment');
    await shot('next-report-followup.png');
    await session.eval("document.querySelector('.report-body .slot-asset-report').dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); true");
    await wait("!document.querySelector('.report-body .slot-asset-report-panel.is-open')", 'Escape closes the box');

    // ---- the answer (web-report-sent): the count as text, the report closes with the question
    await session.click('.nq-report-feedback');
    await wait('window.__fixtureAnswers.length === 1', 'Submit feedback answers');
    const sent = await session.eval('window.__fixtureAnswers[0]');
    assert.equal(sent[0], 'report-notice-one');
    assert.deepEqual(sent[2], { selections: ['feedback'], custom_text: '1 comment', submit: true });
    report.ok('web-report-sent: Submit feedback sends feedback and "1 comment"', true, sent[2]);
    await wait("document.querySelector('.next-question-sent-label')?.textContent === 'Feedback sent'", 'the receipt reads Feedback sent');
    report.ok('web-report-sent: the receipt and the report closed with the question', await session.eval("document.querySelector('.next-question-sent-answer').textContent === '1 comment on the report' && document.querySelector('.report-card').hidden"));
    await shot('next-report-sent.png');
    const others = await session.eval("window.__fixtureAssetCalls.map(call => call[0]).filter(name => !['assetGet', 'assetCommentsList', 'assetCommentAdd'].includes(name))");
    report.ok('no asset call other than reading the report and adding the comment', others.length === 0, others);

    // ---- Accept on a second card
    await emit(notices[1]);
    if (await session.eval("!!document.querySelector('.nq-back')")) await session.click('.nq-back');
    await wait(`!!document.querySelector(${JSON.stringify(row('two'))})`, 'the second report question is listed');
    await session.click(row('two'));
    await wait("!!document.querySelector('.nq-report-feedback')", 'the second card counts the comment still on that publication');
    // The comment is resolved elsewhere: the daemon's asset frame brings the count to none and Accept back.
    await session.eval(`(() => { window.__fixtureComments.length = 0;
      window.__fixtureSocket.dispatchEvent(new MessageEvent('message', { data: JSON.stringify({ event: 'chat-stream:frame', fixture: true,
        args: [{ type: 'asset.update', session_key: { host: 'fixture', session_name: 'v2-fixture01', stream_id: ${JSON.stringify(card.card.report.stream_id)} }, asset_id: ${JSON.stringify(card.card.report.asset_id)}, revision: 1 }] }) }));
      return true; })()`);
    await wait("!!document.querySelector('.nq-report-accept')", 'Reject and Accept come back at no comments');
    await session.click('.nq-report-accept');
    await wait('window.__fixtureAnswers.length === 2', 'Accept answers');
    report.ok('Accept sends accept and no text, and the receipt reads Accepted', JSON.stringify((await session.eval('window.__fixtureAnswers[1]'))[2]) === '{"selections":["accept"],"submit":true}'
      && await session.waitFor("document.querySelector('.next-question-sent-label')?.textContent === 'Accepted'", { timeoutMs: ctx.timeoutMs, label: 'Accepted' }).then(() => true));

    // ---- under 600 px the report takes the card's place and closing it returns to the same card
    await emit(notices[2]);
    await resize(440, 956, 'phone width');
    if (await session.eval("!!document.querySelector('.nq-back')")) await session.click('.nq-back');
    await wait(`!!document.querySelector(${JSON.stringify(row('three'))})`, 'the third report question at phone width');
    await session.click(row('three'));
    await wait("!!document.querySelector('.nq-report-tile')", 'the report card at phone width');
    const narrow = await session.eval('({ scroll: document.documentElement.scrollWidth, width: document.documentElement.clientWidth })');
    report.ok('the report card fits at 440 wide', narrow.scroll <= narrow.width, narrow);
    await shot('next-report-card-440.png');
    await session.click('.nq-report-tile');
    await wait("!document.querySelector('.report-card').hidden && document.querySelector('.lanes-card').hidden && !!document.querySelector('.report-body .slot-asset-report-block')", 'the report replaces the card under 600 px');
    await shot('next-report-open-440.png');
    // A layout change while the report is shown (a rotation, a resize) keeps the way back to the card.
    await resize(430, 932, 'a resize while the report is shown');
    await resize(440, 956, 'back to phone width');
    await session.click('.report-card [aria-label="Close report"]');
    await wait("document.querySelector('.report-card').hidden", 'the report closes');
    await session.eval('new Promise(resolve => setTimeout(resolve, 400))');
    report.ok('closing the report returns to the same question', await session.eval("!document.querySelector('.lanes-card').hidden && document.querySelector('.nq-page')?.dataset.questionId === 'report-three' && !!document.querySelector('.nq-report-tile')"));
  } finally { await session.send('Page.removeScriptToEvaluateOnNewDocument', { identifier: capture.identifier }); }
}

module.exports = { reportQuestions };
