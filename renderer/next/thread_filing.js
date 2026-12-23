'use strict';

// Esbuild includes the canonical core resource in the browser bundle.
const { palette } = require('../../pentacle-chat-core/lane_hues.json');
const colors = new Map(palette.map(({ key, hex }) => [key, hex]));
const laneHue = key => colors.has(key) ? key : 'neutral';

function readFiling(row) {
  const filing = row?.filing;
  if (row?.canonical_thread_id !== row?.thread_id || row?.merged_into !== null || !['open', 'parked', 'finished'].includes(row?.state)
    || !filing || !Number.isSafeInteger(filing.sequence) || filing.sequence < 0
    || (filing.home_lane !== null && (typeof filing.home_lane !== 'string' || !filing.home_lane.trim()))
    || typeof filing.color_key !== 'string' || (filing.mark !== undefined && filing.mark !== row.thread_id)
    || (filing.sequence === 0 && (filing.home_lane !== null || filing.color_key !== 'gray'
      || filing.goal || filing.linked_lanes?.length || filing.operator_override))) return null;
  return { sequence: filing.sequence, homeLaneId: filing.home_lane, hue: laneHue(filing.color_key) };
}

function filingHue(filing, { inventory, inventoryCurrent } = {}) {
  if (!filing?.homeLaneId || inventoryCurrent !== true || !Array.isArray(inventory?.lanes)) return 'neutral';
  const lanes = inventory.lanes.filter(lane => lane?.lane_id === filing.homeLaneId);
  return lanes.length === 1 && typeof lanes[0].title === 'string' && lanes[0].title.trim() ? filing.hue : 'neutral';
}

// Shared by the list and detail panels of one authenticated socket scope.
// Each panel keeps its own authorized readings; the shared watermark cannot
// be lowered by a stale, missing or malformed response from either route.
function createFilingFreshness() {
  let issued = 0;
  const threads = new Map(), listeners = new Set();
  const laneReadings = new Map();
  let seenInventory, seenCurrent;
  function observeInventory({ inventory, inventoryCurrent } = {}) {
    if (seenInventory === inventory && seenCurrent === inventoryCurrent) return;
    seenInventory = inventory; seenCurrent = inventoryCurrent;
    if (inventoryCurrent !== true || !Array.isArray(inventory?.lanes)) return;
    const unique = new Map();
    for (const lane of inventory.lanes) {
      if (!lane?.lane_id) continue;
      unique.set(lane.lane_id, unique.has(lane.lane_id) ? null : lane);
    }
    for (const [id, lane] of unique) {
      if (!lane || typeof lane.title !== 'string' || !lane.title.trim()) continue;
      const hue = laneHue(lane.hue), previous = laneReadings.get(id);
      if (previous?.hue !== hue) laneReadings.set(id, { hue, ticket: ++issued,
        hasColor: hue !== 'neutral' || previous?.hasColor === true });
    }
  }
  function entry(id) {
    if (!threads.has(id)) threads.set(id, { sequence: -1, ticket: 0, floor: 0, conflictUntil: 0 });
    return threads.get(id);
  }
  function observe(id, filing, ticket, previous) {
    const state = entry(id);
    if (ticket <= state.floor || (filing && filing.sequence < state.sequence)) return previous;
    if (filing && filing.sequence > state.sequence) {
      const newerInvalid = !state.current && !state.conflictUntil && ticket < state.ticket;
      state.sequence = filing.sequence;
      state.homeLaneId = filing.homeLaneId;
      state.conflictUntil = 0;
      state.current = newerInvalid ? null : filing;
      state.resolutionTicket = ticket;
      if (!newerInvalid) state.ticket = ticket;
    } else if (filing && state.conflictUntil && ticket > state.conflictUntil) {
      // A new request issued after detecting the conflict verifies identity.
      state.floor = state.conflictUntil;
      state.conflictUntil = 0;
      state.homeLaneId = filing.homeLaneId;
      state.current = filing;
      state.resolutionTicket = ticket;
      state.ticket = ticket;
    } else if (filing && filing.homeLaneId !== state.homeLaneId) {
      state.conflictUntil = issued;
      state.current = null;
      state.ticket = Math.max(ticket, state.ticket);
    } else if (!state.conflictUntil && ticket >= state.ticket) {
      state.current = filing;
      state.resolutionTicket = ticket;
      state.ticket = ticket;
    }
    if (previous && ticket < previous.ticket && (!filing || filing.sequence <= (previous.filing?.sequence ?? state.sequence)))
      return previous;
    return { ticket, filing };
  }
  function hue(id, reading, options) {
    const state = threads.get(id), filing = reading?.filing;
    if (!filing || filing.hue === 'neutral' || !state?.current || reading.ticket <= state.floor || filing.sequence !== state.sequence
      || filing.homeLaneId !== state.homeLaneId) return 'neutral';
    const lane = laneReadings.get(filing.homeLaneId);
    // An inventory-only hue change (or withdrawal) can make the last show
    // stale without writing a filing event. Wait for matching resolution or
    // a contextual/overview read initiated after the inventory observation.
    if (lane?.hasColor && lane.ticket > state.resolutionTicket && lane.hue !== state.current.hue) return 'neutral';
    return filingHue(state.current, options);
  }
  function invalidate(id) {
    const state = entry(id);
    state.floor = issued;
    state.current = null;
  }
  // A confirmed detail denial retires earlier browse observations, not merely their hue.
  // Keep the fence in the same scoped ticket sequence used by every mounted panel.
  function denyBrowse(id) {
    entry(id).browseDeniedAt = ++issued;
    invalidate(id);
  }
  function allowsBrowse(id, ticket) {
    return ticket > (threads.get(id)?.browseDeniedAt ?? 0);
  }
  return { begin: () => ++issued, observe, observeInventory, hue, invalidate, denyBrowse, allowsBrowse,
    invalidateAll() { for (const id of threads.keys()) invalidate(id); },
    subscribe(listener) { listeners.add(listener); return () => listeners.delete(listener); },
    publish() { for (const listener of listeners) listener(); } };
}

function setLaneHue(element, key, canvas = false) {
  const hue = laneHue(key), color = colors.get(hue);
  if (canvas) {
    if (color) element.setAttribute('data-thread-lane-hue', hue);
    else element.removeAttribute?.('data-thread-lane-hue');
  } else element.setAttribute('data-hue', hue);
  if (color) element.style?.setProperty('--thread-lane-color', color);
  else element.style?.removeProperty('--thread-lane-color');
}

module.exports = { readFiling, filingHue, createFilingFreshness, setLaneHue };
