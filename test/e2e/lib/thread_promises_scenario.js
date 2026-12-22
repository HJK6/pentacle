'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { randomBytes, createHash } = require('node:crypto');

// Independent display oracle for the synthetic ISO check-in and the viewing device's zone.
function expectedTime({ when, created_at }, timeZone) {
  if (!when) return null;
  const date = new Date(when);
  const fmt = options => new Intl.DateTimeFormat('en-US', { timeZone, ...options });
  const clock = fmt({ hour:'numeric', minute:'2-digit', hour12:true, timeZoneName:'short' });
  const day = fmt({ year:'numeric', month:'short', day:'numeric' });
  const prefix = day.format(date) === day.format(new Date(created_at)) ? ''
    : fmt({ month:'short', day:'numeric' }).format(date) + ', ';
  return prefix + clock.format(date).replace(/\s+/g, ' ');
}

function verifyInventory(expected, list, rendered, protectedId) {
  const display = JSON.stringify([list, rendered]);
  const matches = rendered.filter(row => row.title === expected.title);
  return expected.count === 1 && expected.ids.length === 1
    && [list.count, list.total].every(n => n === undefined || n === expected.count)
    && list.threads.length === 1 && list.threads[0].thread_id === expected.ids[0]
    && list.threads[0].title === expected.title && (list.threads[0].preview || '') === expected.preview
    && matches[0]?.preview === expected.preview
    && rendered.length === expected.count && matches.length === 1 && matches[0].id === expected.ids[0]
    && ![protectedId, 'Fixture home ', 'proof-home-'].some(term => display.includes(term));
}

function samplePublication(env, selector, kind, thread, receipt, expected) {
  const root = env.document.querySelector(selector);
  if (!root) return null;
  const rows = [...root.querySelectorAll('[data-transcript-key]')];
  const found = rows.filter(row => row.textContent.includes(receipt.message));
  const key = found.length === 1 && JSON.parse(found[0].dataset.transcriptKey)[1];
  const bound = key && (kind === 'home'
    ? env.PentacleChatStore.selectSessionDetail('local:web-gate-assistant', { visibleCount:'all' })
      .transcriptItems.some(item => item.id === key && item.messageId === 'publication:' + receipt.publication_key)
    : key === JSON.stringify(['publication', 'thread:' + thread, receipt.publication_key]));
  const body = found[0]?.textContent.replace(/\s+/g, ' ') || '';
  const matches = !!bound && (expected ? body.includes('Next update by ' + expected) : !body.includes('Next update by'));
  return { matches, count: found.length, key, expected, marked: !!found[0]?.querySelector('[data-check-in="overdue"]'),
    flags: root.querySelectorAll('[data-check-in="overdue"]').length, privateLeak: root.textContent.includes('Fixture home') };
}

// Use the installed server's real identity boundary and the existing scratch identity host.
// The installed consumer must have its normal releases/<revision>-web/app layout.
async function checkPromiseHistory(ctx, action, wait, identity) {
  const { runtime, session, report, configureModeler } = ctx;
  if (!configureModeler || !runtime.fixtureScratch) throw new Error('Requires isolated identity fixture');
  const scratch = runtime.fixtureScratch;
  const scope = path.join(scratch, 'thread-storage-scope.v1.json');
  fs.writeFileSync(scope, JSON.stringify({ version: 1, operator_login: 'tester@example.test',
    namespace: randomBytes(32).toString('hex') }), { flag: 'wx', mode: 0o600 });
  identity.promises = [];
  const root = path.resolve(__dirname, '../../..');
  for (const file of ['test/e2e/lib/thread_promises_scenario.js', 'test/e2e/lib/thread_promises_fixture.py',
    'services/chat-stream-v2/requirements.txt', 'package-lock.json']) {
    identity.producer_sources[file] = createHash('sha256').update(fs.readFileSync(path.join(root, file))).digest('hex');
  }
  const epochs = new Set();
  const origin = runtime.modelerFixture.origin;
  try {
    await action('promise-open');
    await configureModeler(true, '/');
    for (const phase of ['open', 'due', 'delay', 'final']) {
      if (phase !== 'open') {
        await action('promise-' + phase);
        await session.send('Page.navigate', { url: origin + '/?promise=' + phase });
      }
      const { title, thread, receipts, denied, handoff, pending, inventory, protected: protectedId, history } = JSON.parse(fs.readFileSync(path.join(scratch, 'promise-state.json'), 'utf8'));
      await wait(`location.href === ${JSON.stringify(origin + '/' + (phase === 'open' ? '' : '?promise=' + phase))}
        && !!window.cc?.webConnectionState?.()?.open && !!document.querySelector('.next-app')`, Boolean, 'reconnect ' + phase);
      await wait('window.__seamSockets?.at(-1)?.readyState === 1', Boolean, 'fresh browser socket');
      const epoch = await session.eval('performance.timeOrigin');
      report.ok('fresh connected document ' + phase, !!epoch && !epochs.has(epoch), epoch);
      epochs.add(epoch);
      const restricted = denied?.pentacle;
      report.ok('restricted Web client ' + phase, restricted?.ping === 'connected' &&
        ['events','timeline','show','list','overview','home_history','home_checkins','thread_checkins']
          .every(key => restricted[key] === 'scope_denied'), restricted);
      report.ok('unrelated request still pending ' + phase, pending === true);
      if (phase !== 'open') report.ok('reminders before handoff', handoff?.delivered === 2 && handoff.repeated === 0
        && handoff.previous !== handoff.current && handoff.desk_replaced && handoff.brief_verified, handoff);
      const zone = await session.eval('Intl.DateTimeFormat().resolvedOptions().timeZone');
      for (const kind of ['home', 'thread']) {
        const { publication_key, when, event_id, owed_id } = receipts[kind];
        const records = history[kind];
        const count = { open:1, due:1, delay:2, final:3 }[phase];
        report.ok('distinct ordered receipts ' + phase + ' ' + kind, records.length === count &&
          records.at(-1).event_id === event_id && records.at(-1).publication_key === publication_key
          && !!when === (phase !== 'final') && records.every(r => r.owed_id === owed_id)
          && new Set(records.map(r => r.event_id)).size === count
          && new Set(records.map(r => r.publication_key)).size === count);
        if (kind === 'thread') {
          await session.eval("document.querySelector('.rail [aria-label=\"Threads\"]').click()");
          await wait("!!document.querySelector('.threads-row')", Boolean, 'ordinary control');
          const items = await session.eval(`[...document.querySelectorAll('.threads-row')].map(n =>
            ({id:n.dataset.threadId, title:n.querySelector('strong')?.textContent,
              preview:n.querySelector('.threads-row-body > span')?.textContent, text:n.textContent}))`);
          const list = await session.eval(`(async () => window.cc.threadList((await window.cc.threadScopeGet()).namespace))()`);
          report.ok('only the ordinary conversation can be found by title, ID or preview',
            verifyInventory(inventory, list, items, protectedId), items);
          await session.eval(`[...document.querySelectorAll('.threads-row')].find(n =>
            n.querySelector('strong')?.textContent === ${JSON.stringify(title)}).click()`);
        }
        const root = kind === 'home' ? '[data-pane="assistant"] .thread-inner' : '.threads-detail';
        const args = [root, kind, thread, receipts[kind], expectedTime(receipts[kind], zone)];
        const sample = '(' + samplePublication.toString() + ')(window, ...' + JSON.stringify(args) + ')';
        const due = phase === 'due';
        await wait(sample, v => v?.matches && v.count === 1 && v.marked === due && v.flags === +due,
          kind + ' ' + phase + ' current message and flag');
        const dom = await session.eval(sample);
        for (const old of history[kind].slice(0, -1)) {
          const oldArgs = [root, kind, thread, old, expectedTime(old, zone)];
          const previous = await session.eval('(' + samplePublication.toString() + ')(window, ...' + JSON.stringify(oldArgs) + ')');
          report.ok('earlier receipt has its own time and no stale marker', previous?.matches && !previous.marked, previous);
        }
        const projection = await session.eval(`(async () => {
          const { namespace } = await window.cc.threadScopeGet();
          return window.cc.promiseCheckins(namespace, '${kind}', ${JSON.stringify(kind === 'home' ? 'local:web-gate-assistant' : thread)});
        })()`);
        const rows = projection.checkins;
        report.ok(kind + ' ' + phase + ' receipt and authorized history agree',
          (kind === 'home' || !dom.privateLeak) && Array.isArray(rows) &&
          (when ? rows.length === 1 && rows[0].publication_key === publication_key && rows[0].due_at === when && rows[0].overdue === due : rows.length === 0), dom);
        identity.promises.push({ phase, kind, event_id, publication_key, when, dom, zone, epoch, denied, handoff, pending, inventory });
        await session.screenshot(path.join(report.dir, 'promise-' + phase + '-' + kind + '.png'));
      }
    }
  } finally {
    fs.unlinkSync(scope);
    await configureModeler(null);
  }
}

module.exports = { checkPromiseHistory, expectedTime, samplePublication, verifyInventory };
