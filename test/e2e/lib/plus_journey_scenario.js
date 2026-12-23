'use strict';
const fs = require('node:fs');
const path = require('node:path');
const { createHash } = require('node:crypto');

// Open the Threads view without toggling it closed: some releases toggle a popover from the rail
// and keep hidden content in the DOM. Click at most once per phase; succeed only when visible.
function openThreads(phase) {
  return `(() => {
    const visible = node => !!node && node.getClientRects().length > 0;
    const rail = document.querySelector('.rail [aria-label="Threads"]');
    if (!rail) return false;
    if (!visible(document.querySelector('.threads-tabs')) && window.__plusRail !== ${JSON.stringify(phase)}) {
      window.__plusRail = ${JSON.stringify(phase)};
      rail.click();
    }
    return visible(document.querySelector('.threads-tabs'));
  })()`;
}

// Group by lane in either release: "By lane" (the default in older releases) or "Lanes".
const LANE_ORDER = `(() => {
  const tab = [...document.querySelectorAll('.threads-tabs button')].find(t => /^(By lane|Lanes)$/.test(t.textContent.trim()));
  if (tab && tab.getAttribute('aria-pressed') !== 'true') tab.click();
  return !!tab && tab.getAttribute('aria-pressed') === 'true';
})()`;

// Read one row and the lane group it is listed under. Older releases put a plain group label before
// its rows; newer ones nest rows under a collapsible heading, so expand collapsed groups (never collapse).
function threadRow(id) {
  return `(() => {
    const row = document.querySelector('.threads-row[data-thread-id=' + JSON.stringify(${JSON.stringify(id)}) + ']');
    if (!row || !row.getClientRects().length) {
      document.querySelector('button.threads-group[aria-expanded="false"]')?.click();
      return null;
    }
    let group = null;
    const nested = row.closest('.threads-group-rows');
    if (nested) group = nested.previousElementSibling;
    else for (let node = row.previousElementSibling; node && !group; node = node.previousElementSibling)
      if (node.classList.contains('threads-group')) group = node;
    const label = group && (group.querySelector('.threads-group-name')?.textContent ?? group.textContent);
    return { title: row.querySelector('strong')?.textContent || '', lane: (label || '').trim() };
  })()`;
}

// Render the Chat transcript with the real view and read what a person sees.
function transcript(stream) {
  return `(async () => {
    await window.cc.requestStreamEvents({ streamId: ${JSON.stringify(stream)}, limit: 20 });
    const container = document.createElement('div');
    window.PentacleChatView.renderStreamTranscript(${JSON.stringify(stream)}, container, { visibleCount: 'all' });
    const rows = [...container.querySelectorAll('.slot-chat-row')].map(row => row.textContent.trim());
    const items = window.PentacleChatStore.selectSessionDetail(${JSON.stringify(stream)}, { visibleCount: 'all' })
      .transcriptItems.map(item => item.text);
    return { rows, items };
  })()`;
}

const exact = (seen, state) => JSON.stringify(seen.items) === JSON.stringify([...state.user, ...state.assistant])
  && [...state.user, ...state.assistant].every(text => seen.rows.filter(row => row.includes(text)).length === 1);

async function checkPlusJourney(ctx, action, wait, identity) {
  const { runtime, session, report } = ctx;
  if (!runtime.fixtureScratch) throw new Error('Requires the isolated candidate daemon');
  const root = path.resolve(__dirname, '../../..');
  for (const file of ['test/e2e/lib/plus_journey_scenario.js', 'test/e2e/lib/plus_journey_fixture.py']) {
    identity.producer_sources[file] = createHash('sha256').update(fs.readFileSync(path.join(root, file))).digest('hex');
  }
  await action('plus-journey');
  const state = JSON.parse(fs.readFileSync(path.join(runtime.fixtureScratch, 'plus-journey-state.json'), 'utf8'));
  identity.plus = { state, phases: [] };
  await session.send('Page.navigate', { url: new URL('/', ctx.url).href });
  for (const phase of ['first', 'socket', 'document']) {
    if (phase === 'socket') {
      const count = await session.eval('window.__seamSockets.length');
      await session.eval('window.__seamSockets.at(-1).close()');
      await wait(`window.__seamSockets.length > ${count} && window.__seamSockets.at(-1).readyState === 1`, Boolean,
        'plus socket reconnect');
    }
    if (phase === 'document') await session.send('Page.navigate', { url: new URL('/?plus=document', ctx.url).href });
    await wait('!!window.cc?.webConnectionState?.()?.open && !!document.querySelector(".next-app")', Boolean, 'plus connected ' + phase);
    await wait(openThreads(phase), Boolean, 'plus threads rail ' + phase);
    await wait(LANE_ORDER, Boolean, 'plus lane order ' + phase);
    const row = await wait(threadRow(state.thread), value => !!value?.title, 'plus row ' + phase);
    const control = await wait(threadRow(state.control.thread), value => !!value?.title, 'plus control row ' + phase);
    const chat = await session.eval(transcript(state.stream), { awaitPromise: true });
    const empty = await session.eval(transcript(state.control.stream), { awaitPromise: true });
    report.ok('plus rendered agent title ' + phase, row.title === state.title, row);
    report.ok('plus filing rendered ' + phase, row.lane === state.lane_title, { row, expected: state.lane_title });
    report.ok('plus exact first exchange rendered once ' + phase, exact(chat, state), chat);
    // Negative control: the same checks must reject an untitled, unfiled Chat with no exchange.
    report.ok('plus control rejected ' + phase, control?.title === state.control.title
      && control.title !== state.title && control.lane !== state.lane_title && !exact(empty, state), { control, empty });
    identity.plus.phases.push({ phase, row, control, chat, epoch: await session.eval('performance.timeOrigin') });
    await session.screenshot(path.join(report.dir, 'plus-journey-' + phase + '.png'));
  }
}

module.exports = { checkPlusJourney, exact, threadRow, LANE_ORDER, openThreads };
