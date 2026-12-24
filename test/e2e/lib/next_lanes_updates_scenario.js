'use strict';
// Lane updates through the real bridge against the gate's own disposable daemon (spec_pentacle__web_lanes_graph_cleanup_2026_12,
// Validation: hello with the capability, inventory, both lists, page two, goal and back, marks, readback, and a reconnect
// with a list open and a row that arrived while away).
//
// The gate daemon owns no lanes, and web-work-lanes relies on that. So this scenario stops the daemon, keeps a copy of its
// database and memory root, seeds two synthetic lanes whose feed rows the daemon's own code writes
// (lane_updates_gate_fixture.py), starts the daemon on the same port, runs, and puts the copy back before the next scenario.
// The restart is also the reconnect the seen rules are checked across.
const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');

const SEEDER = path.join(__dirname, 'lane_updates_gate_fixture.py');
const DB_FILES = ['sessions.db', 'sessions.db-wal', 'sessions.db-shm'];

/**
 * Read-only checks of the feed through a window.cc. It reads nothing outside its arguments, so the served page runs it from
 * its source and the focused test runs it in Node over the same bridge. Nothing here marks anything seen.
 */
async function laneUpdatesWire(cc, seed) {
  const HOLD_KINDS = ['item_blocked', 'item_waiting', 'lane_blocked', 'major_decision'];
  const checks = [];
  const check = (label, ok, detail) => { checks.push({ label, ok: ok === true, detail }); };
  const ok = reply => reply && reply.type === 'work_lanes.updates.ok';
  const state = await cc.getChatStreamState();
  check('the snapshot confirms work_lane_updates_v1 to this Web connection', state?.capabilities?.work_lane_updates_v1 === true, state?.capabilities);
  const inventory = state?.work_lanes || {};
  const lanes = (inventory.lanes || []).filter(lane => seed.lanes.some(item => item.lane_id === lane.lane_id));
  check('the inventory carries the feed fields', inventory.updates_new === seed.new_total && inventory.latest_update?.update_id === seed.rows[0].update_id,
    { updates_new: inventory.updates_new, latest: inventory.latest_update?.update_id });
  check('each seeded lane carries its own count and newest line', lanes.length === seed.lanes.length && lanes.every(lane => {
    const own = seed.rows.filter(row => row.lane_id === lane.lane_id);
    return lane.updates_new === own.length && lane.latest_update?.update_id === own[0]?.update_id;
  }), lanes.map(lane => [lane.lane_id, lane.updates_new, lane.latest_update?.update_id]));
  const one = await cc.workLanesUpdates({ limit: 30 });
  check('the all-lanes list answers its first page of 30, newest first, with the head and the unseen count', ok(one) && one.rows.length === 30
    && one.next !== null && one.head === seed.head && one.new_total === seed.new_total
    && one.rows.every((row, i) => row.update_id === seed.rows[i].update_id), { type: one?.type, rows: one?.rows?.length, next: one?.next, head: one?.head });
  const two = ok(one) ? await cc.workLanesUpdates({ limit: 30, before: one.next }) : null;
  check('page two holds the rest, older and never repeated', ok(two) && two.next === null && two.rows.length === seed.rows.length - 30
    && two.rows.every((row, i) => row.update_id === seed.rows[30 + i].update_id), { type: two?.type, rows: two?.rows?.length, next: two?.next });
  const lane = seed.lanes[0], own = seed.rows.filter(row => row.lane_id === lane.lane_id);
  const listed = await cc.workLanesUpdates({ lane_id: lane.lane_id, limit: 30 });
  check('a one-lane list holds that lane only', ok(listed) && listed.rows.length === own.length && listed.rows.every(row => row.lane_id === lane.lane_id),
    { type: listed?.type, rows: listed?.rows?.length, expected: own.length });
  const goal = own.find(row => row.goal_id)?.goal_id;
  const holds = await cc.workLanesUpdates({ lane_id: lane.lane_id, goal_id: goal, kinds: HOLD_KINDS, limit: 5 });
  check('a goal\'s holds are its wait and its block, newest first', ok(holds) && JSON.stringify(holds.rows.map(row => row.kind)) === '["item_waiting","item_blocked"]',
    { type: holds?.type, kinds: holds?.rows?.map(row => row.kind) });
  return checks;
}

/** Every row's seen mark, newest first, through the real bridge. */
async function marks(cc) {
  const all = [];
  let before;
  for (;;) {
    const page = await cc.workLanesUpdates({ limit: 50, ...(before ? { before } : {}) });
    if (!page || page.type !== 'work_lanes.updates.ok') return null;
    all.push(...page.rows.map(row => [row.update_id, row.seen_mark]));
    if (page.next === null) return all;
    before = page.next;
  }
}

function copyFiles(from, to, names) {
  fs.mkdirSync(to, { recursive: true });
  for (const name of names) if (fs.existsSync(path.join(from, name))) fs.copyFileSync(path.join(from, name), path.join(to, name));
}

/** Stop the daemon, keep its state, seed, start it again. Returns the seed and the function that puts everything back. */
async function seedDaemon(ctx) {
  const { runtime, killDaemon, startDaemonSamePort, python } = ctx;
  const scratch = runtime.fixtureScratch, keep = path.join(scratch, 'lane-updates-keep');
  await killDaemon();
  // The way back exists before the seeder touches anything, and any failure of the setup takes it: a seeder that fails
  // after writing, or prints what is not JSON, or a daemon that does not start, leaves the gate as it was. Only a
  // complete copy is put back; until it exists the seeder has not run and the gate's own state is untouched.
  let running = false, kept = false;
  const restore = async () => {
    if (running) await killDaemon();
    running = false;
    if (kept) {
      for (const name of DB_FILES) fs.rmSync(path.join(scratch, name), { force: true });
      copyFiles(keep, scratch, DB_FILES);
      fs.rmSync(path.join(scratch, 'memory'), { recursive: true, force: true });
      fs.cpSync(path.join(keep, 'memory'), path.join(scratch, 'memory'), { recursive: true });
    }
    fs.rmSync(keep, { recursive: true, force: true });
    kept = false;
    await startDaemonSamePort();
    running = true;
  };
  let seed;
  try {
    copyFiles(scratch, keep, DB_FILES);
    fs.cpSync(path.join(scratch, 'memory'), path.join(keep, 'memory'), { recursive: true });
    kept = true;
    seed = JSON.parse(execFileSync(python, [SEEDER, '--scratch', scratch, '--db', path.join(scratch, 'sessions.db'),
      '--memory-root', path.join(scratch, 'memory')], { encoding: 'utf8', env: { ...process.env, PENTACLE_MEMORY_ROOT: path.join(scratch, 'memory') } }));
    await startDaemonSamePort();
    running = true;
  } catch (error) {
    await restore();
    throw error;
  }
  return { seed, restore };
}

/** With the daemon stopped, one more decision on the first seeded lane: a row that arrives while the page is away. */
function appendDecision(ctx, text) {
  const scratch = ctx.runtime.fixtureScratch;
  return JSON.parse(execFileSync(ctx.python, [SEEDER, '--scratch', scratch, '--db', path.join(scratch, 'sessions.db'),
    '--memory-root', path.join(scratch, 'memory'), '--append-decision', text],
  { encoding: 'utf8', env: { ...process.env, PENTACLE_MEMORY_ROOT: path.join(scratch, 'memory') } }));
}

const q = selector => JSON.stringify(selector);

async function nextLanesUpdates(ctx) {
  const { session, report, cdp, timeoutMs, fixture, killDaemon, startDaemonSamePort } = ctx;
  if (!fixture) { report.note('no fixture: skipping the lane updates scenario (observational run)'); return; }
  if (![killDaemon, startDaemonSamePort].every(f => typeof f === 'function') || !ctx.runtime?.fixtureScratch) {
    report.note('daemon lifecycle primitives unavailable: skipping the lane updates scenario'); return;
  }
  const { waitForValue } = require('./web_scenarios');
  const wait = (expression, predicate, label) => waitForValue(session, cdp, expression, predicate, { timeoutMs, label });
  const { seed, restore } = await seedDaemon(ctx);
  try {
    await session.send('Page.navigate', { url: new URL('/', ctx.url).href });
    // After the daemon's first lane lifecycle sweep, which pauses the seeded lanes (no working seat), so the checks below
    // never race it.
    await wait(`!!window.cc && window.cc.getChatStreamState().then(s => s.connected === true && (s.work_lanes?.lanes || []).length >= 2
      && s.work_lanes.lanes.some(lane => lane.lane_id === ${q(seed.lanes[0].lane_id)} && lane.state === 'paused'))`, v => v === true,
    'the page connected with the seeded lanes, after the daemon\'s first lifecycle sweep');
    const checks = await session.eval(`(${laneUpdatesWire.toString()})(window.cc, ${JSON.stringify(seed)})`);
    for (const item of checks) report.ok(item.label, item.ok, item.detail);
    const read = () => session.eval(`(${marks.toString()})(window.cc)`);
    const fresh = await read();
    report.ok('nothing is marked before a screen is left', fresh && fresh.every(([, mark]) => mark === null), { marked: fresh?.filter(([, mark]) => mark !== null) });

    // Home shows the tile; leaving home for a lane marks the tile's line, and only it. Lines count as seen only while the
    // Lanes face is on screen (F3), and the rail's Atlas button toggles the card, so it is pressed only when the face is not
    // already shown.
    const faceShown = `(() => { const face = document.querySelector('.lanes-face'); return !!face && !face.closest('[hidden]'); })()`;
    if (!await session.eval(faceShown)) await session.click('.rail [aria-label="Atlas"]');
    await wait(faceShown, v => v === true, 'the Lanes face on screen');
    await wait(`document.querySelector('[data-testid="updates-tile-all"] [data-testid="updates-heading"]')?.textContent`, v => v === `Updates · ${seed.new_total} new`,
      'home tile with the unseen count');
    const first = seed.lanes[0], laneButton = `[data-lanes-action="open-lane"][data-lane-id=${q(first.lane_id)}]`;
    // The seeded lanes have no working seat, so home may hold them in a folded list; opening a fold leaves no screen.
    for (const fold of ['quiet', 'parked']) {
      if (await session.eval(`!document.querySelector(${q(laneButton)})`)) {
        await session.eval(`document.querySelector('[data-testid="next-lanes-fold-${fold}"]')?.click(); true`);
        await cdp.sleep(300);
      }
    }
    await session.click(laneButton);
    await wait(`!!document.querySelector('[data-testid="updates-tile-${first.lane_id}"]')`, v => v === true, 'the lane page with its tile');
    let now = await read();
    report.ok('leaving home marks the tile line it showed, and only that line', now && now.filter(([, mark]) => mark !== null).map(([id]) => id).join() === seed.rows[0].update_id,
      { marked: now?.filter(([, mark]) => mark !== null) });

    // The lane's tile opens its own list: no line mark for the tile, one scope mark for the list.
    await session.click(`[data-testid="updates-tile-${first.lane_id}"]`);
    await wait(`!!document.querySelector('[data-testid="updates-list-${first.lane_id}"] [data-testid^="update-row-"]')`, v => v === true, 'the lane list');
    await cdp.sleep(500);
    now = await read();
    const own = new Set(seed.rows.filter(row => row.lane_id === first.lane_id).map(row => row.update_id));
    const laneMarks = new Set(now.filter(([id]) => own.has(id) && id !== seed.rows[0].update_id).map(([, mark]) => mark));
    report.ok('opening a lane list marks that lane through its head with one mark', laneMarks.size === 1 && !laneMarks.has(null)
      && now.filter(([id]) => !own.has(id)).every(([, mark]) => mark === null), { laneMarks: [...laneMarks] });

    // A goal opened from the list returns to the list.
    const goalRow = `[data-testid="updates-list-${first.lane_id}"] [data-lanes-action="open-goal"]`;
    await session.click(goalRow);
    await wait(`!!document.querySelector('[data-testid="goal-updates"]')`, v => v === true, 'the goal page with its holds');
    report.ok('the goal page lists its holds and decisions', await session.eval(`document.querySelectorAll('[data-testid="goal-updates"] [data-testid^="update-row-"]').length`) === 2);
    await session.click('[data-lanes-action="back"]');
    await wait(`!!document.querySelector('[data-testid="updates-list-${first.lane_id}"]')`, v => v === true, 'back from the goal lands on the list');
    report.ok('back from a goal opened from the list returns to that list', true);
    report.ok('the list keeps its dots for the visit', await session.eval(`document.querySelectorAll('[data-testid="updates-list-${first.lane_id}"] [data-testid^="update-new-"]').length`) > 0);

    // The all-lanes list: one scope mark, page two near the end.
    await session.click('[data-lanes-action="back"]');
    await session.click('[data-lanes-action="back"]');
    await wait(`!!document.querySelector('[data-testid="updates-tile-all"]')`, v => v === true, 'home again');
    const beforeAll = await read();
    await session.click('[data-testid="updates-tile-all"]');
    await wait(`document.querySelectorAll('[data-testid="updates-list-all"] [data-testid^="update-row-"]').length`, v => v === 30, 'page one of the all-lanes list');
    await session.eval(`(() => { const row = document.querySelector('[data-testid="updates-list-all"]'); let node = row; while (node && node.scrollHeight <= node.clientHeight) node = node.parentElement; node.scrollTop = node.scrollHeight; node.dispatchEvent(new Event('scroll')); return true; })()`);
    await wait(`document.querySelectorAll('[data-testid="updates-list-all"] [data-testid^="update-row-"]').length`, v => v === seed.rows.length, 'page two after scrolling near the end');
    report.ok('scrolling near the end reads page two', true);
    const afterAll = await read();
    const newMarks = new Set(afterAll.filter(([id, mark], i) => mark !== beforeAll[i][1]).map(([, mark]) => mark));
    report.ok('opening the all-lanes list marks the rest with exactly one mark', newMarks.size === 1 && afterAll.every(([, mark]) => mark !== null), { newMarks: [...newMarks] });

    // A reconnect with the all-lanes list still open: a row arrives while the page is away, the list reads page one again
    // on the new connection, and no seen request goes out: the list's scope was marked once, when it was opened.
    await session.eval(`(() => { const cc = window.cc, send = cc.workLanesUpdatesSeen; window.__laneSeenRequests = [];
      cc.workLanesUpdatesSeen = request => { window.__laneSeenRequests.push(request); return send.call(cc, request); }; return true; })()`);
    await killDaemon();
    const away = appendDecision(ctx, 'Paint the deck grey.');
    await startDaemonSamePort();
    await wait('window.cc.getChatStreamState().then(s => s.connected === true && s.capabilities?.work_lane_updates_v1 === true)', v => v === true, 'reconnected with the feed');
    const afterReconnect = await read();
    const known = new Set(afterAll.map(([id]) => id));
    const arrived = (afterReconnect || []).filter(([id]) => !known.has(id));
    report.ok('one row arrived while the page was away, and it is unseen', arrived.length === 1 && arrived[0][1] === null, { arrived, lane: away.lane_id });
    if (arrived.length === 1) {
      await wait(`!!document.querySelector('[data-testid="updates-list-all"] [data-testid="update-new-${arrived[0][0]}"]')`, v => v === true,
        'the open list shows the row that arrived while away as new');
    }
    await cdp.sleep(1500);
    const requests = await session.eval('window.__laneSeenRequests');
    report.ok('a reconnect with the list open sends no seen request', Array.isArray(requests) && requests.length === 0, { requests });
    const settled = await read();
    report.ok('the readback keeps the row that arrived while away unseen and every other row as it was',
      JSON.stringify(settled) === JSON.stringify(afterReconnect) && JSON.stringify(settled.filter(([id]) => known.has(id))) === JSON.stringify(afterAll),
      { unseen: settled?.filter(([, mark]) => mark === null) });
  } finally {
    await restore();
    await session.send('Page.navigate', { url: ctx.url });
    await session.waitFor(`location.href === ${q(ctx.url)} && document.readyState === 'complete'
      && !!document.getElementById('session-list')`, { timeoutMs, label: 'classic fixture restored' });
  }
}

module.exports = { appendDecision, laneUpdatesWire, marks, nextLanesUpdates, seedDaemon };
