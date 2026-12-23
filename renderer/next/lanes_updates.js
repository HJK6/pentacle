'use strict';

const { readableDay } = require('../../pentacle-chat-core/src/services/readableLanes.ts');
const { parseWorkLaneUpdatesReply, workLaneUpdateMark } = require('../../pentacle-chat-core/src/services/workLanes.ts');
const { applyVersionedConnectionState } = require('../chat_stream_connection_state');

/*
 * Lane updates: the phone's feed (LaneUpdates.tsx, useLaneUpdates.ts, the marks of RoadMarks.tsx) in the card's own DOM.
 * One line per change, the same row on home, lane, goal and the lists. Questions are never updates.
 *
 * Agreed 2026-12-23 between the builder of the updates (this file, the transport and entry.js) and the builder of the
 * lanes screens (lanes.js):
 * - This file owns the feed's life. entry.js makes one `createLaneFeed` and passes `{ getFeed, subscribe }` to
 *   mountLanesCard as `updates`. getFeed() is one feed object per connection that confirmed `work_lane_updates_v1`, a new
 *   object after every reconnect, and null without it; subscribe(fn) fires when that changes. A reply that arrives after
 *   its feed died, or after its visit or holds were destroyed, changes nothing and marks nothing. A reconnect marks nothing.
 * - lanes.js owns the screens: the `updates` route, the stack of visited routes (back from a goal opened from a list
 *   returns to it), the tile's place on home and lane, holds on the goal page, and the shown-lines rule: when the top
 *   screen stops being on top, `markShown(getFeed(), its shown rows)`, unless it is opening its own tile's list; never on
 *   a redraw and never without a feed. It creates a visit or holds when a screen is pushed and destroys it when the
 *   screen is popped or the feed changes, and draws the list's head ("Updates", the lane title or "All lanes", "N new").
 * - Drawn rows carry the card's actions: `open-goal` (data-lane-id, data-goal-id, data-goal-title) and `open-lane`; the
 *   tile is one `open-updates` button with data-updates-lane (the lane id, or empty for all lanes).
 */

const PAGE = 30;
/** The holds and decisions a goal screen lists. */
const GOAL_HOLD_KINDS = ['item_blocked', 'item_waiting', 'lane_blocked', 'major_decision'];
/** Pixels from the end of a list at which the next page is read. */
const NEAR_END = 240;
const SVG_NS = 'http://www.w3.org/2000/svg';

const at = now => typeof now === 'function' ? now() : now ?? Date.now();
const startOfDay = day => new Date(day.getFullYear(), day.getMonth(), day.getDate()).getTime();
/** The day group of an update in the viewer's time zone: Today, Yesterday, then the date. */
function updateDay(ts, now = Date.now()) {
  const back = Math.round((startOfDay(new Date(at(now))) - startOfDay(new Date(ts))) / 86_400_000);
  return back === 0 ? 'Today' : back === 1 ? 'Yesterday' : readableDay(ts) ?? '';
}
const updateClock = ts => new Date(ts).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
/** Outside a day-grouped list a line shows its time today and its day before that. */
const updateWhen = (ts, now = Date.now()) => updateDay(ts, now) === 'Today' ? updateClock(ts) : updateDay(ts, now);

/** Rows newest first, grouped by day; the daemon already sends them in order. */
function groupByDay(rows, now = Date.now()) {
  const groups = [];
  for (const row of rows) {
    const day = updateDay(row.ts, now), last = groups[groups.length - 1];
    if (last && last.day === day) last.rows.push(row); else groups.push({ day, rows: [row] });
  }
  return groups;
}

/** Ids of the shown lines that are still unseen, once each, at most the daemon's 100. */
function unseenIds(rows) {
  return [...new Set(rows.flatMap(row => row && row.seen_mark === null ? [row.update_id] : []))].slice(0, 100);
}

/** Send a seen request for shown lines. A failure is not retried and changes nothing here; the next inventory corrects the screen. */
function markShown(feed, rows) {
  const ids = unseenIds(rows);
  if (feed && ids.length) Promise.resolve(feed.mark({ type: 'work_lanes.updates.seen', update_ids: ids })).catch(() => {});
}

/**
 * The feed as the card sees it. `frame` takes every chat-stream frame and snapshot and moves the feed only on what the
 * shell's own connection version check admits (the same check, on the same frames, as entry.js's lane connection): an
 * admitted connected snapshot that confirms `work_lane_updates_v1` makes a new feed unless it is the same connection
 * state as the current one; an admitted snapshot without it, or an admitted disconnected frame, ends the feed. An older
 * or unversioned frame after a versioned one changes nothing. `disconnect` ends it when the Web host's own socket drops,
 * and the next connection's versions start afresh. A feed's requests always resolve to a daemon reply or a local error
 * reply; once the feed has ended, nothing more is sent and late replies come back as `feed_closed`.
 */
function createLaneFeed({ read, mark }) {
  let feed = null, version = null;
  const connection = { stateVersion: null, connected: false, error: null };
  const admit = frame => applyVersionedConnectionState(connection, frame, () => {});
  const listeners = new Set();
  const closed = type => ({ type: `${type}.error`, error_code: 'feed_closed' });
  function open(stateVersion) {
    const self = { live: true };
    const send = (call, request) => {
      if (!self.live) return Promise.resolve(closed(request.type));
      let sent;
      try { sent = Promise.resolve(call(request)); } catch (error) { sent = Promise.reject(error); }
      return sent.then(reply => {
        if (!self.live) return closed(request.type);
        return parseWorkLaneUpdatesReply(reply) || { type: `${request.type}.error`, error_code: 'invalid_reply' };
      }, () => self.live ? { type: `${request.type}.error`, error_code: 'transport' } : closed(request.type));
    };
    self.read = request => send(read, request);
    self.mark = request => send(mark, request);
    return set(self, stateVersion);
  }
  function set(next, stateVersion) {
    if (feed === next) return;
    if (feed) feed.live = false;
    feed = next; version = next ? stateVersion : null;
    for (const listener of [...listeners]) listener(feed);
  }
  return {
    frame(frame) {
      if (!frame || typeof frame !== 'object') return;
      if (frame.connected === false) { if (admit(frame)) set(null); return; }
      if (frame.type === 'work_lanes.inventory' || frame.connected !== true || !admit(frame) || frame.type !== 'snapshot') return;
      if (frame.capabilities?.work_lane_updates_v1 !== true) { set(null); return; }
      const stateVersion = Number.isSafeInteger(frame.state_version) ? frame.state_version : null;
      if (!feed || stateVersion === null || stateVersion !== version) open(stateVersion);
    },
    disconnect() { connection.stateVersion = null; connection.connected = false; set(null); },
    getFeed: () => feed,
    subscribe(listener) { listeners.add(listener); return () => listeners.delete(listener); },
  };
}

/**
 * One visit to an updates list for all lanes (`laneId` null) or one lane. Page one is read, then one seen request for the
 * list's scope through that page's head; the returned mark is kept for the visit, and a row is new when it is unseen or
 * carries this visit's mark, on every page. After `destroy` no reply changes the visit or sends a mark.
 * The seen request goes out only while the list is on screen: after `hold` (the card left the screen) it waits, and `show`
 * sends it once the list is on screen again with its page one. After `forgo` (the card closed) it is never sent.
 * The scope is marked once, on the person's own opening of the list: a visit that continues an earlier one (`carried`, from
 * `carry()` when a new connection replaced the feed) reads page one again and keeps the earlier mark. It sends the seen
 * request only when the earlier visit still owed it (its mark never came back and it was not forgone), then once, through
 * its own page one's head, under the same on-screen rule.
 */
function createUpdatesVisit(feed, laneId, onChange, carried = null) {
  let alive = true, marking = !carried || carried.owed === true, onScreen = true, owed = null, paging = false, next = null, mark = carried ? carried.mark : null;
  const scope = laneId ? { lane_id: laneId } : {};
  const visit = {
    laneId: laneId || null, rows: [], state: 'loading', opened: 0, hasMore: false,
    isNew: row => row.seen_mark === null || (mark !== null && row.seen_mark === mark),
    more() {
      if (!alive || next === null || paging) return;
      paging = true;
      feed.read({ type: 'work_lanes.updates', ...scope, limit: PAGE, before: next }).then(page => {
        if (!alive || page.type !== 'work_lanes.updates.ok') return;
        const ids = new Set(visit.rows.map(row => row.update_id));
        visit.rows = [...visit.rows, ...page.rows.filter(row => !ids.has(row.update_id))];
        next = page.next; visit.hasMore = next !== null;
        changed();
      }, () => {}).finally(() => { paging = false; });
    },
    hold() { onScreen = false; },
    show() { onScreen = true; sendSeen(); },
    forgo() { marking = false; owed = null; },
    carry: () => ({ mark, owed: marking && mark === null }),
    destroy() { alive = false; },
  };
  const changed = () => { if (alive && onChange) onChange(visit); };
  function sendSeen() {
    if (!alive || !marking || !onScreen || owed === null) return undefined;
    const through = owed;
    owed = null;
    return feed.mark({ type: 'work_lanes.updates.seen', scope: laneId || 'all', through }).then(seen => {
      if (alive && seen.type === 'work_lanes.updates.seen.ok') { mark = seen.mark; changed(); }
    }, () => {});
  }
  feed.read({ type: 'work_lanes.updates', ...scope, limit: PAGE }).then(page => {
    if (!alive) return undefined;
    if (page.type !== 'work_lanes.updates.ok') { visit.state = 'error'; changed(); return undefined; }
    visit.rows = page.rows; next = page.next; visit.hasMore = next !== null; visit.opened = page.new_total; visit.state = 'ready';
    changed();
    if (marking) owed = page.head;
    return sendSeen();
  }, () => { if (alive) { visit.state = 'error'; changed(); } });
  return visit;
}

/** A goal's newest holds and decisions, at most five. Without a feed or a goal there are none and nothing is read. */
function createGoalHolds(feed, laneId, goalId, onChange) {
  let alive = true;
  const holds = { rows: [], destroy() { alive = false; } };
  if (feed && goalId) {
    feed.read({ type: 'work_lanes.updates', lane_id: laneId, goal_id: goalId, kinds: GOAL_HOLD_KINDS, limit: 5 }).then(page => {
      if (!alive || page.type !== 'work_lanes.updates.ok') return;
      holds.rows = page.rows.slice(0, 5);
      if (onChange) onChange(holds);
    }, () => {});
  }
  return holds;
}

/* ---------- drawing ---------- */

function el(doc, tag, className, parent, testid) {
  const node = doc.createElement(tag);
  if (className) node.className = className;
  if (testid) node.dataset.testid = testid;
  if (parent) parent.appendChild(node);
  return node;
}

function svg(doc, parent, size, viewBox, parts) {
  const root = doc.createElementNS(SVG_NS, 'svg');
  root.setAttribute('width', String(size)); root.setAttribute('height', String(size)); root.setAttribute('viewBox', viewBox);
  root.setAttribute('aria-hidden', 'true');
  for (const [tag, attrs] of parts) {
    const part = doc.createElementNS(SVG_NS, tag);
    for (const [key, value] of Object.entries(attrs)) part.setAttribute(key, String(value));
    root.appendChild(part);
  }
  parent.appendChild(root);
  return root;
}

/** Marks differ by shape: finished is a check, blocked a struck ring, waiting a clock, a decision a diamond. */
function drawUpdateMark(doc, parent, row, fresh) {
  const mark = workLaneUpdateMark(row.kind);
  const box = el(doc, 'span', `next-lanes-update-mark m-${mark}${fresh ? ' fresh' : ''}`, parent, `update-mark-${row.update_id}-${mark}`);
  const r = 41, d = r * Math.SQRT1_2;
  if (mark === 'done') svg(doc, box, 12, '0 0 24 24', [['path', { d: 'M5 12.5l4.5 4.5L19 7.5', fill: 'none', stroke: 'currentColor', 'stroke-width': 2.6, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' }]]);
  else if (mark === 'blocked') svg(doc, box, 12, '0 0 100 100', [['circle', { cx: 50, cy: 50, r, fill: 'none', stroke: 'currentColor', 'stroke-width': 13 }],
    ['line', { x1: 50 - d, y1: 50 + d, x2: 50 + d, y2: 50 - d, stroke: 'currentColor', 'stroke-width': 17 }]]);
  else if (mark === 'waiting') svg(doc, box, 12, '0 0 24 24', [['circle', { cx: 12, cy: 12, r: 9.5, fill: 'none', stroke: 'currentColor', 'stroke-width': 2.4 }],
    ['path', { d: 'M12 6.5V12h4.5', fill: 'none', stroke: 'currentColor', 'stroke-width': 2.4, 'stroke-linecap': 'round' }]]);
  else svg(doc, box, 12, '0 0 24 24', [['path', { d: 'M12 3.5L20.5 12 12 20.5 3.5 12z', fill: 'none', stroke: 'currentColor', 'stroke-width': 2.4, 'stroke-linejoin': 'round' }]]);
  return box;
}

/**
 * One update line. A new line carries a dot beside its time, so newness is never brightness alone, and is spoken too.
 * With `open` the row is a button carrying that card action; without it the row opens nothing.
 */
function drawUpdateRow(doc, parent, row, { fresh, sub, when, open, inert = false }) {
  const node = el(doc, open ? 'button' : 'div', `next-lanes-update${fresh ? ' fresh' : ''}`, parent, `update-row-${row.update_id}`);
  const label = [row.text, sub, when, fresh ? 'new' : null].filter(Boolean).join(', ');
  if (open) {
    node.type = 'button';
    node.dataset.lanesAction = open.action;
    node.dataset.laneId = row.lane_id;
    if (open.action === 'open-goal') { node.dataset.goalId = row.goal_id; node.dataset.goalTitle = row.goal_title; }
    node.setAttribute('aria-label', label);
  } else if (!inert) {
    node.setAttribute('role', 'group');
    node.setAttribute('aria-label', label);
  }
  drawUpdateMark(doc, node, row, fresh);
  const main = el(doc, 'span', 'next-lanes-update-main', node);
  const line = el(doc, 'span', 'next-lanes-update-line', main);
  el(doc, 'span', 'next-lanes-update-text', line, `update-text-${row.update_id}`).textContent = row.text;
  const time = el(doc, 'span', 'next-lanes-update-when', line);
  if (fresh) el(doc, 'i', 'next-lanes-update-new', time, `update-new-${row.update_id}`).setAttribute('aria-hidden', 'true');
  el(doc, 'span', '', time).textContent = when;
  if (sub) el(doc, 'span', 'next-lanes-update-sub', main, `update-sub-${row.update_id}`).textContent = sub;
  return node;
}

/** The heading over a tile, a list or a goal's lines: "Updates", with the new count when there is one. */
function drawHeading(doc, parent, count) {
  const heading = el(doc, 'span', `next-lanes-updates-heading${count ? ' fresh' : ''}`, parent, 'updates-heading');
  heading.textContent = `Updates${count ? ` · ${count} new` : ''}`;
  return heading;
}

/**
 * The newest update and the way into the rest: one button with a faint fill and the arrow on its right edge. The line
 * inside opens nothing of its own. `id` is `updates-tile-all` on home and `updates-tile-<lane id>` on a lane.
 */
function drawUpdatesTile(doc, parent, { id, laneId = null, count = 0, row = null, sub = null, now }) {
  const tile = el(doc, 'button', 'next-lanes-updates-tile', parent, id);
  tile.type = 'button';
  tile.dataset.lanesAction = 'open-updates';
  tile.dataset.updatesLane = laneId || '';
  tile.setAttribute('aria-label', `Updates${count ? `, ${count} new` : ''}`);
  el(doc, 'span', 'next-lanes-updates-fill', tile, `${id}-fill`).setAttribute('aria-hidden', 'true');
  const main = el(doc, 'span', 'next-lanes-updates-tile-main', tile);
  drawHeading(doc, main, count);
  if (row) drawUpdateRow(doc, main, row, { fresh: row.seen_mark === null, sub, when: updateWhen(row.ts, now), inert: true });
  else el(doc, 'span', 'next-lanes-updates-empty', main, `${id}-empty`).textContent = 'No updates yet.';
  svg(doc, tile, 15, '0 0 24 24', [['path', { d: 'M9 6l6 6-6 6', fill: 'none', stroke: 'currentColor', 'stroke-width': 2.2, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' }]])
    .setAttribute('class', 'next-lanes-updates-chevron');
  return tile;
}

function drawLoading(doc, parent, id, text) {
  const node = el(doc, 'div', 'next-lanes-updates-loading', parent, id);
  node.setAttribute('role', 'progressbar');
  node.setAttribute('aria-busy', 'true');
  node.setAttribute('aria-label', text);
  el(doc, 'i', 'next-lanes-updates-spinner', node).setAttribute('aria-hidden', 'true');
  return node;
}

/**
 * The updates list for all lanes or one lane, inside `body`, which lanes.js scrolls (or `scroller` when another element
 * does). A visit of null means the connection stopped advertising the feed while the list was open. A row opens its goal;
 * in the all-lanes list a row without a live goal opens its lane, and in a lane list it opens nothing. A row whose lane
 * has left the inventory (a finished lane) opens nothing. Call again when the visit changes: the scroll place is kept.
 */
function drawUpdatesList(doc, body, visit, { laneId = null, laneOpen = () => true, now, scroller = body } = {}) {
  const testid = laneId ? `updates-list-${laneId}` : 'updates-list-all';
  let list = body.querySelector(':scope > .next-lanes-updates-list');
  if (!list) list = el(doc, 'div', 'next-lanes-updates-list', body);
  list.dataset.testid = testid;
  list.replaceChildren();
  if (!visit) {
    el(doc, 'p', 'next-lanes-updates-note', list, 'updates-unavailable').textContent = 'Updates are unavailable right now.';
  } else if (visit.state === 'loading') drawLoading(doc, list, 'updates-loading', 'Loading updates');
  else if (visit.state === 'error') el(doc, 'p', 'next-lanes-updates-note', list, 'updates-error').textContent = 'Updates are unavailable right now.';
  else if (!visit.rows.length) el(doc, 'p', 'next-lanes-updates-note', list, 'updates-empty').textContent = 'No updates yet.';
  else {
    const target = row => !laneOpen(row.lane_id) ? null
      : row.goal_id && row.goal_title !== null ? { action: 'open-goal' }
      : laneId === null ? { action: 'open-lane' } : null;
    for (const group of groupByDay(visit.rows, now)) {
      const day = el(doc, 'section', 'next-lanes-updates-day', list, `updates-day-${group.day}`);
      el(doc, 'h3', 'next-lanes-updates-dayname', day).textContent = group.day;
      for (const row of group.rows) {
        drawUpdateRow(doc, day, row, { fresh: visit.isNew(row), when: updateClock(row.ts), sub: laneId ? row.goal_title : row.lane_title, open: target(row) });
      }
    }
  }
  if (visit && visit.hasMore && visit.state === 'ready') drawLoading(doc, el(doc, 'div', 'next-lanes-updates-more-wrap', list), 'updates-more', 'Loading earlier updates');
  if (list._updatesScroll && list._updatesScroll.scroller !== scroller) {
    list._updatesScroll.scroller.removeEventListener('scroll', list._updatesScroll.listener);
    list._updatesScroll = null;
  }
  if (!list._updatesScroll) {
    const listener = () => {
      const current = list._updatesVisit;
      if (current && current.hasMore && scroller.clientHeight + scroller.scrollTop >= scroller.scrollHeight - NEAR_END) current.more();
    };
    scroller.addEventListener('scroll', listener, { passive: true });
    list._updatesScroll = { scroller, listener };
  }
  list._updatesVisit = visit;
  // A list too short to scroll gets no scroll near its end: once it is laid out, the same check asks for the next page,
  // and each page drawn checks again until the box is full or nothing is left. A hidden card has no box and reads nothing.
  if (visit && visit.hasMore && visit.state === 'ready') {
    const view = doc.defaultView;
    const afterLayout = view && typeof view.requestAnimationFrame === 'function' ? fn => view.requestAnimationFrame(fn) : fn => setTimeout(fn, 0);
    afterLayout(() => {
      if (list._updatesVisit !== visit || !scroller.clientHeight) return;
      if (scroller.clientHeight + scroller.scrollTop >= scroller.scrollHeight - NEAR_END) visit.more();
    });
  }
  return {
    element: list,
    destroy() {
      if (list._updatesScroll) list._updatesScroll.scroller.removeEventListener('scroll', list._updatesScroll.listener);
      list._updatesScroll = null; list._updatesVisit = null;
    },
  };
}

/** A goal's holds and decisions, newest first; they open nothing. Nothing is drawn when there are none. */
function drawGoalHolds(doc, parent, rows, { now } = {}) {
  if (!rows || !rows.length) return null;
  const node = el(doc, 'section', 'next-lanes-goal-updates', parent, 'goal-updates');
  el(doc, 'h3', 'next-lanes-updates-dayname', node).textContent = 'Updates';
  for (const row of rows) drawUpdateRow(doc, node, row, { fresh: row.seen_mark === null, when: updateWhen(row.ts, now) });
  return node;
}

module.exports = {
  GOAL_HOLD_KINDS, NEAR_END, PAGE,
  updateDay, updateClock, updateWhen, groupByDay, unseenIds, markShown,
  createLaneFeed, createUpdatesVisit, createGoalHolds,
  drawUpdatesTile, drawUpdatesList, drawGoalHolds, drawUpdateRow, drawUpdateMark,
};
