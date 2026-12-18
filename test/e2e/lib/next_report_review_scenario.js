'use strict';

const path = require('node:path');
const { publication, transport } = require('../../report_review_fixture');
const { visit } = require('./next_scenarios');

// Exercise the shipped root bundle with synthetic notifications, asset responses and speech.
// The separate release journey covers publication and delivery on a live daemon.
async function reportReview(ctx) {
  const { session, report } = ctx;
  const run = js => session.eval(js);
  const wait = (expr, label) => session.waitFor(expr, { timeoutMs: ctx.timeoutMs, label });
  const click = async selector => {
    if (!await session.click(selector)) throw Error('Missing ' + selector);
  };
  const shot = async name => {
    await run('new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))))');
    await session.screenshot(path.join(report.dir, name + '.png'));
  };
  const check = async (label, expr) => report.ok(label, !!await run(expr));
  const pool = '[data-section-id="pool"] ';
  const capture = await session.send('Page.addScriptToEvaluateOnNewDocument', { source: `
    window.WebSocket = class extends WebSocket {
      constructor(...args) {
        super(...args);
        window.reviewSocket = this;
        this.addEventListener('message', event => {
          const message = JSON.parse(event.data);
          if (window.reviewLane && !message.fixture && message.args?.[0]?.type === 'work_lanes.inventory') event.stopImmediatePropagation();
        });
      }
    };
  ` });
  const requests = [];
  const record = raw => {
    const event = JSON.parse(raw);
    if (event.method === 'Network.requestWillBeSent') requests.push(new URL(event.params.request.url).pathname);
  };
  try {
    await visit(ctx, 1440);
    await run(`(() => {
      const { cc, state } = (${transport})(${JSON.stringify(publication())});
      Object.assign(window.cc, cc);
      state.failRead = true;
      window.plan = state;
      window.q = selector => document.querySelector(selector);
      window.frame = payload => reviewSocket.dispatchEvent(new MessageEvent('message', { data: JSON.stringify({
        event: 'chat-stream:frame', args: [payload], fixture: true }) }));
      window.ask = () => frame({ type: 'notification', notification: plan.notice });
      window.cc.promptList = async () => ({ ok: true, questions: [plan.notice.question] });
      window.cc.notificationList = async () => ({ ok: true, notifications: [plan.notice] });
      ask();
      return true;
    })()`);
    await wait('q(\'.rail-button[aria-label^="Questions"]\')?.dataset.count === "1"', 'report question in queue');
    await click('.rail-button[aria-label^="Questions"]');
    await wait('q(".nq-report-error")?.hidden === false', 'failed first read');
    await check('33: one disabled button, Retry and no Reject', `q('.nq-report-submit')?.disabled && !q('.nq-report-reject') && q('.nq-report-retry')`);
    await run('plan.failRead = false');
    await click('.nq-report-retry');
    await wait('!!q(".nq-report-counts")?.innerText.includes("7 left")', 'counts after Retry');
    await check('8, 9, 31: read names this build and card has Submit and Later', `
      plan.log[0][1].report_schema === 2 && plan.log[0][1].client_name === 'web' &&
      plan.log[0][1].client_build === window.__PENTACLE_CONFIG__.buildId && !!plan.log[0][1].client_build &&
      q('.nq-report-submit').disabled && q('.nq-footer-later') && !q('.nq-report-accept')`);
    await click('.nq-report-tile');
    await wait('!!q(".rv-row")', 'outline');
    await run('document.fonts.ready.then(() => true)');
    await check('22, 29: progress follows intro at rest, with seven empty segments and dots', `
      q('.rv-progress').getBoundingClientRect().top >= q('.rv-stat').getBoundingClientRect().bottom &&
      q('.rv-progress').getBoundingClientRect().bottom < q('.report-body').getBoundingClientRect().bottom &&
      document.querySelectorAll('.rv-segments .open').length === 7 && document.querySelectorAll('.rv-dot').length === 7`);
    await shot('rv2-prototype-a');
    await click(pool + '.rv-toggle');
    await shot('rv2-a-open');
    await run(`(() => {
      // Use the browser's recorder and meter with an isolated synthetic audio track.
      navigator.mediaDevices.getUserMedia = async () => {
        const audio = window.fixtureAudio = new AudioContext();
        await audio.resume();
        const destination = audio.createMediaStreamDestination();
        const tone = audio.createOscillator();
        tone.connect(destination);
        tone.start();
        return destination.stream;
      };
      window.cc.chatUploadBlob = async () => ({ ok: true, blob_sha: 'fixture' });
      window.cc.chatTranscribeBlob = async () => plan.transcript ? { ok: true, text: plan.transcript } : { ok: false };
      return true;
    })()`);
    await click('.rv-title');
    const speak = async () => {
      await session.send('Runtime.evaluate', { expression: "q('.rv-box .nq-report-mic').click()", userGesture: true });
      await wait('!!q(".rv-box .next-voice-bar")', 'voice meter');
      await click('.rv-send');
    };
    await speak();
    await wait('q(".rv-compose .nq-report-comment-error")?.textContent.includes("transcribed")', 'inline transcription error');
    await check('28: failed voice returns the field and adds nothing', `!q('.rv-box textarea').hidden && !plan.review.comments.length`);
    await run('fixtureAudio.close()');
    await run(`plan.transcript = 'Check all sites'`);
    await speak();
    await wait('q(".rv-title + .rv-notes .rv-note")?.innerText.includes(plan.transcript)', 'voice adds a report comment');
    await check('28: voice sends directly to the title, without a transcript preview', `!q('.rv-box') && plan.review.comments[0].section_id === 'intro'`);
    await click('.rv-note [aria-label="Delete"]');
    await run('fixtureAudio.close()');
    await click(pool + '.rv-check');
    await check('24, 29: accepting clears the dot and counts the decision',
      `!q('${pool}.rv-dot') && q('.rv-progress b').textContent === '1 of 7'`);
    await click(pool + '.rv-check');
    await check('24: a second check clears the unsent accept', 'plan.review.accepts.length === 0');
    await click('[data-section-id="region0"] .rv-check');
    await run('q(".report-body").scrollTop = q(".rv-progress").offsetTop + 50');
    await shot('rv2-pinned');
    await check('29: pinned progress stays inside the scroller with visible controls', `(() => {
      const bar = q('.rv-progress').getBoundingClientRect(), pane = q('.report-body').getBoundingClientRect();
      return q('.report-body').scrollTop > 50 && Math.abs(bar.top - pane.top) < 2 && bar.height > 24 &&
        bar.right <= pane.right && document.elementFromPoint(bar.x + 12, bar.y + 10)?.closest('.rv-progress');
    })()`);
    await run('getSelection().selectAllChildren(q(".rv-body .rv-change")); q(".rv-change").click(); true');
    await check('26: selecting text leaves no box', '!q(".rv-box")');
    await run('getSelection().removeAllRanges()');
    await click('[data-block-id="steps"] [data-part="1"]');
    await session.type('.rv-box textarea', 'Check the queue after the release.');
    await shot('rv2-a-comment');
    await session.type('.rv-box textarea', 'Check the queue after the release.', { enter: true });
    await click(pool + '.rv-comment');
    await session.type('.rv-box textarea', 'Who owns rollout?', { enter: true });
    await check('25–27, 31: comments clear the dot and update the row and all three counts', `
      !q('${pool}.rv-dot') && q('.rv-comment').textContent === '2' && document.querySelectorAll('.rv-note').length === 2 &&
      [...q('.nq-report-counts').children].map(el => el.textContent).join('/') === '1 accepted/2 comments/5 left'`);
    await shot('rv2-a-mid');
    await click('.rv-note [aria-label="Delete"]');
    await click('.nq-report-submit');
    await wait('q(".nq-report-sent")?.innerText.includes("5 left")', 'partial receipt');
    await check('31: partial stays with counts and fixed marks', `q('.nq-report-sent').innerText.includes('1 accepted') && q('.rv-check[aria-pressed=true]').disabled && q('.rv-comment.sent')?.textContent === '1'`);
    await run(`(() => {
      const note = plan.review.comments[0];
      Object.assign(plan, ${JSON.stringify(publication(2))});
      note.replies = [{ author: 'fixture:author', text: 'We will check after deployment.', sent_revision: 2 }];
      note.waits_on = 'operator';
      plan.review.comments = [note];
      return true;
    })()`);
    await click('[data-section-id="region1"] .rv-check');
    await wait('q(".rv-title").innerText.includes("Revision 2") && q(".rv-check").disabled', '33: stale review is read-only');
    await run(`frame({ type: 'notification', notification: { ...${JSON.stringify(publication().notice)}, state: 'resolved' } }); true`);
    await wait('q(".report-card").hidden', 'old report closes');
    await run('ask()');
    await wait('!!q(\'.nq-row[data-question-id="review-2"]\')', 'new question');
    await click('.nq-row[data-question-id="review-2"]');
    await click('.nq-report-tile');
    await click('.rv-rest');
    await check('29, 30: Next opens the waiting answer, with no old check', `q('.rv-comment.wait') && q('.rv-answer').innerText.includes('fixture:author') && !q('.rv-check[aria-pressed=true]')`);
    await shot('rv2-a-rev2');
    await click('.rv-reply');
    await session.type('.rv-box textarea', 'Thank you', { enter: true });
    await check('30: a reply adds to the same thread', `plan.review.comments[0].replies[1].text === 'Thank you'`);
    await click('.rv-note [aria-label="Delete"]');
    await run(`plan.review.comments[0].waits_on = 'operator'; frame({type:'asset.update', session_key:{stream_id:plan.asset.stream_id},asset_id:plan.asset.asset_id,revision:2}); true`);
    await wait('!!q(".rv-resolve")', 'answer waiting again');
    await click('.rv-resolve');
    await check('30: Resolve removes the thread', '!q(".rv-note")');
    // Load the shell's alternate theme fonts before measuring chart requests.
    await run('Promise.all([...document.fonts].map(font => font.load())).then(() => true)');
    await session.send('Network.enable');
    session.ws.on('message', record);
    await click('[data-section-id="metrics"] .rv-toggle');
    await click('th:nth-child(2) button');
    await check('23, 35: only the metrics row opens and sorting keeps published indexes', `document.querySelectorAll('.rv-body').length === 1 && q('tbody tr').dataset.part === '2'`);
    for (const theme of ['dark', 'light', 'cosmic']) {
      await run(`document.documentElement.dataset.theme = '${theme}'; q('.rv-line').scrollIntoView({block:'start'}); true`);
      await shot(theme === 'dark' ? 'rv2-blocks' : 'rv2-blocks-' + theme);
      await check('34–35: line, mark, bars, split and typed table in ' + theme, `
        ['.rv-line circle', '.rv-line [stroke-dasharray]', '.rv-bar .rv-fill', '.rv-split i', 'td .rv-fill', 'td .attention']
          .every(s => q(s)?.getBoundingClientRect().height > 0) && q('.rv-bar').textContent.includes('100%')`);
      await click(pool + '.rv-toggle');
      await check('34: stats, change and facts in ' + theme, `
        ['.rv-stat', '.rv-change', '.rv-fact'].every(s => q(s)?.getBoundingClientRect().height > 0) &&
        q('.rv-stat').textContent === '42+2Jobs' && q('.rv-change s').textContent === '4' &&
        q('.rv-change b').textContent === '6' && q('.rv-fact').textContent === 'OwnerBuild team'`);
      await click('[data-section-id="metrics"] .rv-toggle');
    }
    report.ok('34: chart and table renders made no network requests', requests.length === 0, { requests });
    session.ws.off('message', record);
    await session.send('Network.disable');
    await click('tbody tr:first-child td');
    await session.type('.rv-box textarea', 'Clarify', { enter: true });
    await check('35: sorted comment names published part', 'plan.review.comments[0].part === 2');
    await click('.rv-note [aria-label="Delete"]');
    await click('.rv-rest');
    await wait('plan.review.left === 0', 'Accept the rest');
    await check('14: all review writes name their publication', 'plan.log.every(([name, args]) => name === "assetGet" || args.expected_revision > 0)');
    await click('.nq-report-submit');
    await wait('q(".report-card").hidden', 'final Submit closes the report');
    await laneDone({ run, click, wait, check, shot });
  } finally {
    session.ws.off('message', record);
    await session.send('Page.removeScriptToEvaluateOnNewDocument', { identifier: capture.identifier });
  }
}

async function laneDone({ run, click, wait, check, shot }) {
  const fixture = require('../../../pentacle-chat-core/tests/fixtures/work-lanes-inventory.json').goals_v1;
  const data = publication(3);
  data.notice.question.spec_id = fixture.show_projection.members[0].spec_id;
  const intro = require('../../../services/chat-stream-v2/tests/fixtures/reports/intro-only.v2.json');
  data.asset.body = JSON.stringify({ ...intro, title: data.asset.title });
  data.review.asked = [];
  data.review.left = 0;
  await run(`(() => {
    const inventory = ${JSON.stringify(fixture.inventory_frame)};
    const lane = inventory.lanes[0], projection = ${JSON.stringify(fixture.show_projection)};
    const member = projection.members[0];
    window.reviewLane = true;
    window.cc.workLanesShow = async (_, options = {}) => ({
      type: 'work_lanes.show.ok', lane: { lane_id: lane.lane_id, members: [member.spec_id] },
      projection: { ...projection, lane_id: lane.lane_id, members: [member], members_total: 1, members_next: null,
        selected_goal: lane.goals.find(g => g.goal_id === options.goalId) },
      members: [member], members_total: 1, members_next: null, detail_revision: lane.detail_revision,
    });
    Object.assign(plan, ${JSON.stringify(data)});
    frame(inventory);
    ask();
    return true;
  })()`);
  if (await run('!!q(".nq-back")')) await click('.nq-back');
  const row = '.nq-row[data-question-id="review-3"]';
  await wait(`!!q('${row}')`, 'third publication in its lane');
  await click(row);
  await wait('!!q(".nq-source .next-question-heading-link")', 'lane source');
  await click('.nq-source .next-question-heading-link');
  const card = '.next-question-card ';
  await wait(`!!q('${card}.nq-report-tile')`, 'embedded card');
  await click(card + '.nq-report-tile');
  await check('36: same viewer from the spec, intro only, Done is ready', `
    q('.rv-title') && !q('.rv-row') && !q('.rv-progress') && q('${card}.nq-report-submit').innerText === 'Done' && !q('${card}.nq-report-submit').disabled`);
  await shot('rv2-lane');
  await click(card + '.nq-report-submit');
  await wait(`plan.log.some(([k,a]) => k === 'assetReviewSubmit' && a.question_id === 'review-3') && q('.report-card').hidden`, 'Done answers');
}

module.exports = { reportReview };
