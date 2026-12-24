'use strict';

// One synthetic fleet that the Web gate and the phone's screenshot harness both load, so the two can be pictured side by
// side on the same data (spec_pentacle__web_lanes_graph_cleanup_2026_12, plan step 5). It is daemon wire: an inventory
// frame, each lane's complete detail and the update feed. Two projects stand on the inner ring and two on the outer one,
// so a project can be switched on each ring. Names and sentences are invented. Every stamp is relative to CLOCK, and
// `shiftStamps` moves the whole fixture to the clock a picture is taken at.
const F = require('./next_lanes_fixtures');

const CLOCK = '2026-12-23T12:00:00Z';
const ZONE = 'UTC';
const REVISION = F.REVISION_A;
const ISO = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{3})?Z$/;
const DAY = /^\d{4}-\d{2}-\d{2}$/;
const ago = hours => new Date(Date.parse(CLOCK) - hours * 3600000).toISOString().replace('.000Z', 'Z');
const ahead = days => new Date(Date.parse(CLOCK) + days * 86400000).toISOString().replace('.000Z', 'Z');
const slug = text => text.toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_|_$/g, '');

const seat = (id, activity) => [{ stream_id: `fixture:${id}`, role: activity === 'working' ? 'worker' : 'planner', host: 'fixture',
  visibility: 'default', parent_stream_id: null, activity, last_activity: CLOCK }];

/** An item: `st` is working, moving, blocked, waiting, queued, backlog or done; `h` is how many hours ago it last moved. */
function item(laneKey, goal, index, { t, st, h = 1, line = null, next = null, blocked = null, checks = [1, 3] }) {
  const specId = `spec_fixture__${laneKey}_${String(index).padStart(2, '0')}`;
  const status = { working: 'in_progress', moving: 'analysis', blocked: 'blocked', waiting: 'ready_for_dev', queued: 'ready_for_dev',
    backlog: 'backlog', done: 'completed' }[st];
  const stamp = ago(h);
  return F.makeMember(specId, goal ? goal.goal_id : null, {
    title: t, status,
    seats: st === 'working' ? seat(`${laneKey}-${index}`, 'working') : st === 'moving' ? seat(`${laneKey}-${index}`, 'idle') : [],
    status_text: line, status_line: line, summary_line: line, next_action_text: next, next_line: next,
    blockers_text: blocked, blocked_line: blocked,
    ac_checked: checks[0], ac_total: checks[1],
    criteria: [{ title: 'The change is tested', disposition: checks[0] ? 'done' : 'open' }, { title: 'The change is shown working', disposition: 'open' }],
    progress_at: stamp, _progress_at: stamp, source_changed_at: stamp,
    recent: [{ at: stamp, spec_id: specId, kind: 'note', text: line || 'Moved on.' }],
    ...(st === 'waiting' ? { expected_wait: { state: 'waiting', until: ahead(9), reason: 'A two-week comparison.', by: 'the operator', registered_at: ago(120) } } : {}),
  });
}

/** A lane from goals of items; a lane without goals is a quiet lane with nothing open. */
function lane(key, title, { state = 'active', activity = 'idle', icon = 'cube', hue = 'mint', h = 2, goals = [], parked = null } = {}) {
  const laneKey = slug(key);
  const goalRows = goals.map((goal, rank) => ({ goal_id: F.goalId(`epic_fixture_${laneKey}_${rank}`), title: goal.t, rank, pos: rank }));
  let index = 0;
  const members = goals.flatMap((goal, rank) => goal.items.map(spec => item(laneKey, goalRows[rank], index++, spec)));
  const made = F.makeLane({ laneId: F.fixtureLaneId(`sbs-${key}`), title, revision: REVISION, detailRevision: REVISION, state, members,
    goals: goalRows, activity, icon, hue, parked, progressAt: ago(h), summary: `${title}, as a synthetic lane.` });
  made.sbsGoals = goalRows;
  made.sbsKey = key;
  return made;
}

const quiet = (key, title, h, extra = {}) => lane(key, title, { h, goals: [{ t: `${title} basics`, items: [{ t: `Tidy the ${title.toLowerCase()} notes`, st: 'queued', h }] }], ...extra });

function lanes() {
  const atlasWeb = lane('atlas-web', 'Atlas web', { activity: 'working', icon: 'flask', hue: 'violet', h: 0.1, goals: [
    { t: 'Pages read like the phone', items: [
      { t: 'Lane pages group their goals', st: 'working', h: 0.1, line: 'Grouping passes its tests; the folds are being checked.', next: 'Check the folds.', checks: [3, 5] },
      { t: 'Goal pages list items by kind', st: 'working', h: 0.3, line: 'Items sort into seven groups.', checks: [2, 4] },
      { t: 'Item pages show their facts', st: 'queued', line: 'Starts when goal pages ship.' },
      { t: 'Home folds its quiet lanes', st: 'done', h: 20 }, { t: 'The map holds still', st: 'done', h: 26 },
      { t: 'Back returns to the list', st: 'done', h: 30 }, { t: 'Lead goals follow the feed', st: 'done', h: 50 },
    ] },
    { t: 'Updates come to the web', items: [
      { t: 'The feed reaches the card', st: 'moving', h: 2, line: 'Planning the reads.' },
      { t: 'Seen marks reach the daemon', st: 'blocked', h: 5, blocked: 'Waiting on the seen-mark review.' },
    ] },
    { t: 'A release from one package', items: [
      { t: 'Seal the package once', st: 'blocked', h: 8, blocked: 'Needs the signing key rotated.' },
      { t: 'Run the package on every host', st: 'queued' },
    ] },
    { t: 'Waits end on their own', items: [{ t: 'Compare the two loaders', st: 'waiting', h: 30, line: 'Comparing for two weeks.' }] },
    { t: 'Older pictures retired', items: [{ t: 'Retire the old pictures', st: 'done', h: 200 }, { t: 'Retire the old fixtures', st: 'done', h: 210 }] },
  ] });
  const atlasPhone = lane('atlas-phone', 'Atlas phone', { activity: 'working', icon: 'pentacle', hue: 'sky', h: 0.5, goals: [
    { t: 'Rings hold still', items: [{ t: 'Fade the stepped-back places', st: 'working', h: 0.5, line: 'The fade runs on the simulator.' }, { t: 'Measure the outer ring', st: 'done', h: 12 }] },
  ] });
  const beaconRelay = lane('beacon-relay', 'Beacon relay', { activity: 'working', icon: 'key', hue: 'amber', h: 1, goals: [
    { t: 'Relay keeps its queue', items: [{ t: 'Replay a dropped batch', st: 'working', h: 1, line: 'Replay passes on one host.' }, { t: 'Count the retries', st: 'queued' }] },
  ] });
  const beaconDocs = lane('beacon-docs', 'Beacon docs', { activity: 'idle', icon: 'book', hue: 'sand', h: 6, goals: [
    { t: 'Docs match the relay', items: [{ t: 'Explain the replay', st: 'moving', h: 6, line: 'Outlining.' }] },
  ] });
  return [
    { lane: atlasWeb, project: 'atlas' }, { lane: atlasPhone, project: 'atlas' },
    { lane: beaconRelay, project: 'beacon' }, { lane: beaconDocs, project: 'beacon' },
    { lane: quiet('quarry-east', 'Quarry east', 30), project: 'quarry' }, { lane: quiet('quarry-west', 'Quarry west', 50), project: 'quarry' },
    { lane: quiet('relay-one', 'Relay one', 70), project: 'relay' },
    { lane: quiet('relay-two', 'Relay two', 400, { state: 'paused', parked: { at: ago(400), reason: 'Paused until the relay ships.' } }), project: 'relay' },
    { lane: lane('garden', 'Garden', { activity: 'working', icon: 'leaf', hue: 'mint', h: 0.2, goals: [{ t: 'Garden beds planned', items: [{ t: 'Draw the beds', st: 'working', h: 0.2, line: 'Two beds drawn.' }] }] }) },
    { lane: lane('kites', 'Kites', { activity: 'working', icon: 'rocket', hue: 'rose', h: 0.4, goals: [{ t: 'Kites fly in wind', items: [{ t: 'Test the tail', st: 'working', h: 0.4, line: 'The tail holds at ten knots.' }] }] }) },
    { lane: quiet('meadow', 'Meadow', 26) }, { lane: quiet('riverbend', 'Riverbend', 74) }, { lane: quiet('lamplight', 'Lamplight', 120) },
    { lane: quiet('snowfall', 'Snowfall', 600, { state: 'paused', parked: { at: ago(600), reason: 'Parked for the winter.' } }) },
  ];
}

const PROJECTS = [['atlas', 'Atlas', 'pentacle'], ['beacon', 'Beacon', 'key'], ['quarry', 'Quarry', 'cube'], ['relay', 'Relay', 'server']];

/** The feed: one row per change, newest first, the newest three unseen; enough rows for an all-lanes second page. */
function feedRows(laneRows) {
  const byKey = Object.fromEntries(laneRows.map(row => [row.lane.sbsKey, row.lane]));
  const kinds = [
    ['atlas-web', 'item_done', 'Home folds its quiet lanes.', 0, 0.2], ['garden', 'item_done', 'Two garden beds are drawn.', 0, 0.3],
    ['atlas-web', 'item_blocked', 'Seen marks wait on their review.', 1, 0.5], ['beacon-relay', 'milestone', 'Replay passes on one host.', 0, 1],
    ['kites', 'item_unblocked', 'The tail is back in testing.', 0, 2], ['atlas-phone', 'item_done', 'The outer ring is measured.', 0, 12],
    ['atlas-web', 'item_waiting', 'Comparing the two loaders for two weeks.', 3, 30], ['beacon-docs', 'major_decision', 'The docs follow the relay, not the other way.', 0, 40],
    ['atlas-web', 'lane_blocked', 'The signing key needs rotating.', 2, 8],
  ];
  const rows = [];
  for (let n = 0; n < 34; n += 1) {
    const [key, kind, text, goalIndex, h] = kinds[n % kinds.length];
    const owner = byKey[key];
    const goal = owner.sbsGoals[goalIndex] || null;
    rows.push({ seq: 100 - n, update_id: `upd-fixture-${String(n).padStart(2, '0')}`, lane_id: owner.inventory.lane_id, lane_title: owner.inventory.title,
      goal_id: kind === 'lane_blocked' ? null : goal?.goal_id ?? null, goal_title: kind === 'lane_blocked' ? null : goal?.title ?? null,
      spec_id: null, until: kind === 'item_waiting' ? ahead(9).slice(0, 10) : null, kind, text, ts: ago(h + Math.floor(n / kinds.length) * 24), seen_mark: n < 3 ? null : 1 });
  }
  return rows;
}

/** The fleet as the daemon would send it: `frame` (inventory), `versions` (the Web bridge's lanes), `shows` (complete detail), `feed`. */
function sideBySideFixture() {
  const rows = lanes();
  for (const row of rows) if (row.project) row.lane.inventory.project_id = `wp-fixture-sbs-${row.project}`;
  const projects = PROJECTS.map(([key, title, icon]) => ({ project_id: `wp-fixture-sbs-${key}`, title, icon, version: 1,
    lanes: rows.filter(row => row.project === key).map(row => row.lane.inventory.lane_id) }));
  const laneObjects = rows.map(row => row.lane);
  const feed = feedRows(rows);
  const daemon = feedDaemon(feed, F.inventoryFrame(laneObjects, { projects }));
  const shows = Object.fromEntries(laneObjects.map(item => [item.inventory.lane_id, F.pageLaneDetail(item, { membersLimit: 32, nowIso: CLOCK })]));
  return { clock: CLOCK, zone: ZONE, revision: REVISION, frame: daemon.inventory(), lanes: laneObjects, versions: versionsOf(laneObjects), shows, feed };
}

function versionsOf(laneObjects) {
  return Object.fromEntries(laneObjects.map(item => [item.inventory.lane_id, { [REVISION]: item }]));
}

/**
 * The daemon's update feed over fixed rows, as the phone harness's `laneFeedDaemon` answers it: newest first, `before` a seq
 * cursor, a mark for each seen request, and an inventory whose feed fields follow the rows. Plain so it can run in a page.
 */
function feedDaemon(initial, inventory) {
  let rows = initial.map(row => ({ ...row }));
  let counter = Math.max(1, ...rows.map(row => row.seen_mark ?? 0));
  const inScope = laneId => rows.filter(row => !laneId || row.lane_id === laneId);
  return {
    rows: () => rows,
    async read(request) {
      const scoped = inScope(request.lane_id);
      const matching = scoped.filter(row => (!request.goal_id || row.goal_id === request.goal_id)
        && (!request.kinds || request.kinds.includes(row.kind)) && (!request.before || row.seq < request.before));
      const page = matching.slice(0, request.limit ?? 30);
      return { type: 'work_lanes.updates.ok', rows: page.map(row => ({ ...row })), head: scoped[0]?.seq ?? 0,
        new_total: scoped.filter(row => row.seen_mark === null).length, next: matching.length > page.length ? page[page.length - 1].seq : null };
    },
    async mark(request) {
      const mark = ++counter;
      const chosen = row => request.update_ids ? request.update_ids.includes(row.update_id)
        : (request.scope === 'all' || request.scope === row.lane_id) && row.seq <= request.through;
      let marked = 0;
      rows = rows.map(row => row.seen_mark === null && chosen(row) ? (marked++, { ...row, seen_mark: mark }) : row);
      return { type: 'work_lanes.updates.seen.ok', mark, marked };
    },
    inventory() {
      const frame = JSON.parse(JSON.stringify(inventory));
      frame.latest_update = rows[0] ?? null;
      frame.updates_new = rows.filter(row => row.seen_mark === null).length;
      for (const row of frame.lanes) {
        row.latest_update = rows.find(update => update.lane_id === row.lane_id) ?? null;
        row.updates_new = rows.filter(update => update.lane_id === row.lane_id && update.seen_mark === null).length;
      }
      return frame;
    },
  };
}

/** The same fixture with every instant moved by `toMs - CLOCK` in whole seconds and every date by whole days, so ages read the same at any clock. */
function shiftStamps(value, toMs) {
  // Whole seconds, so every stamp keeps the daemon's form without a fraction.
  const by = Math.round((toMs - Date.parse(CLOCK)) / 1000) * 1000;
  const walk = node => {
    if (typeof node === 'string' && ISO.test(node)) return new Date(Date.parse(node) + by).toISOString().replace('.000Z', 'Z');
    if (typeof node === 'string' && DAY.test(node)) return new Date(Date.parse(`${node}T00:00:00Z`) + Math.round(by / 86400000) * 86400000).toISOString().slice(0, 10);
    if (Array.isArray(node)) return node.map(walk);
    if (node && typeof node === 'object') return Object.fromEntries(Object.entries(node).map(([key, child]) => [key, walk(child)]));
    return node;
  };
  return walk(value);
}

/** What the phone harness loads: wire only, without the Web bridge's lane builders. */
function wireFixture() {
  const { clock, zone, revision, frame, shows, feed } = sideBySideFixture();
  return { clock, zone, revision, frame, shows, feed };
}

/**
 * The map as drawn, read in the page (it is sent there as source): the shown places and +N, and the box of every visible
 * label: each place's name and word, each +N, each open project's name. A place that steps back or has faded out is not shown.
 */
function mapProbe() {
  const map = document.querySelector('[data-testid="next-lanes-map"]');
  const visible = node => Number(getComputedStyle(node).opacity) > 0.01 && Number(node.style.opacity || 1) > 0.01;
  const shown = [...map.querySelectorAll('.next-lanes-node')].filter(node => !node.hasAttribute('data-back') && visible(node));
  const box = node => { const r = node.getBoundingClientRect(); return { left: r.left, top: r.top, right: r.right, bottom: r.bottom }; };
  const labels = [];
  for (const node of shown) {
    const ring = node.classList.contains('rim') ? 'out' : 'in';
    if (node.dataset.more !== undefined) { labels.push({ id: node.dataset.testid, ring, text: node.textContent, r: box(node) }); continue; }
    const label = node.querySelector('.next-lanes-lbl');
    if (!label || !visible(label)) continue;
    for (const part of label.querySelectorAll('strong, .age')) labels.push({ id: node.dataset.proj || node.dataset.lane, ring, text: part.textContent, r: box(part) });
  }
  for (const name of map.querySelectorAll('.next-lanes-arc')) if (visible(name)) labels.push({ id: 'name', ring: 'name', text: name.textContent, r: box(name) });
  return {
    open: map.dataset.open,
    width: parseFloat(map.style.width),
    places: shown.filter(node => node.dataset.proj || node.dataset.lane).map(node => node.dataset.proj || node.dataset.lane).sort(),
    chips: shown.filter(node => node.dataset.more !== undefined).map(node => node.dataset.testid.replace('next-lanes-map-more-', '+')).sort(),
    labels,
  };
}

/** What the shared plan shows in each state of the fixture's map at `width`: places, +N and the open project's name. */
function expectedMap(frame, width) {
  require('../../../scripts/lib/shared-lanes-resolve.js');
  const { normalizeWorkLanesInventory } = require('../../../pentacle-chat-core/src/services/workLanes.ts');
  const { lanesMapStates } = require('../../../pentacle-chat-core/src/services/lanesMap.ts');
  const { laneEntries, laneInputs } = require('../../../renderer/next/lanes_input');
  const inventory = normalizeWorkLanesInventory(frame);
  const states = lanesMapStates(laneEntries(inventory, laneInputs(inventory.lanes, {})), width);
  return Object.fromEntries(Object.keys(states.plans).map(key => {
    const back = new Set(states.back[key] || []);
    return [key, {
      places: Object.keys(states.at[key]).filter(id => !back.has(id)).sort(),
      chips: (states.plans[key].outer || []).filter(place => place.kind === 'more').map(place => `+${place.tone}`).filter(id => !back.has(id)).sort(),
      name: key && states.names[key] ? states.names[key].title : null,
    }];
  }));
}

/** Labels that overlap: an outer one over an inner one, or a project name over any other. */
function mapLabelOverlaps(labels) {
  const hit = (a, b) => a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;
  const pairs = [];
  labels.forEach((a, i) => labels.slice(i + 1).forEach(b => {
    const rings = [a.ring, b.ring].sort().join('|');
    if ((rings === 'in|out' || rings.includes('name')) && hit(a.r, b.r)) pairs.push([`${a.ring}:${a.text}`, `${b.ring}:${b.text}`]);
  }));
  return pairs;
}

module.exports = { CLOCK, ZONE, PROJECTS, sideBySideFixture, wireFixture, feedDaemon, shiftStamps, versionsOf, mapProbe, expectedMap, mapLabelOverlaps };
