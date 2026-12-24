'use strict';

const { parseLaneSlices } = require('../../pentacle-chat-core/src/services/laneSlices.ts');

const PAGE_SIZE = 32;
const REVISION_RE = /^[a-f0-9]{64}$/;
const CANCELLED = Symbol('cancelled lane read');
// Presence and worked time are outside detail_revision, so without a new
// revision a held or failed read is read again only once it is this old.
const SETTLED_REFRESH_MS = 10 * 60 * 1000;
const INVENTORY_WAIT_MS = 5000;
// The first draw of a lane page waits this long after its detail is ready for the slices read to settle.
const SLICES_WAIT_MS = 2000;
// Mirrors the daemon's detail_member_keys; its delta fixture pins this set.
const DETAIL_ONLY = new Set(['blockers_text', 'blocked_line', 'checkpoint_state', 'checkpoint_deficiencies', 'checkpoint_revision',
  'checkpoint_policy_revision', 'checkpoint_changed_at', 'checkpoint_first_observed_at', 'goal_text', 'goal_text_truncated',
  'goal_source', 'progress_at', 'summary_line', 'estimate_first', 'unblocks', 'recent', 'latest_event', 'status_behind']);

function laneRevision(lane) {
  return typeof lane?.detail_revision === 'string' ? lane.detail_revision : null;
}

function matchesInventory(lane, revision, version) {
  // Legacy detail pages identify their snapshot by revision alone.
  return laneRevision(lane) === revision && (version == null || lane?.version === version);
}

function laneFingerprint(lane) {
  try { return JSON.stringify(lane); } catch { return null; }
}

function seatFingerprint(lane) {
  const members = lane?.progress?.members ?? lane?.members ?? [];
  return JSON.stringify(members.map(member => [member.spec_id, member.lead_seat ?? null,
    (member.seats ?? []).map(seat => [seat.stream_id, seat.role, seat.activity])]));
}

function readKey(laneId, kind, goalId) {
  return `${laneId}\u0000${kind}\u0000${goalId || ''}`;
}

function protocolError(message = 'Incomplete lane detail reply') {
  const error = new Error(message);
  error.code = 'work_lane_detail_invalid';
  return error;
}

function errorMessage(error) {
  for (const value of [error?.message, error?.error, error?.error_code, error?.code, error]) {
    if (typeof value === 'string' && value.trim()) return value.trim();
  }
  return 'Lane details unavailable';
}

function createLaneReads({ show, now = () => Date.now(), document: pageDocument = globalThis.document } = {}) {
  if (typeof show !== 'function') throw new TypeError('show must be a function');

  let inventory = null;
  let lanes = new Map();
  const reads = new Map();
  // One slices read per lane, apart from the detail reads and never merged into them: its own reply, held under the pair
  // of the lane's version and detail revision in the inventory when it was asked.
  const slices = new Map();
  const listeners = new Set();
  const visibilityWaiters = new Set();
  const hidden = () => pageDocument?.visibilityState === 'hidden';

  function emit() {
    for (const listener of [...listeners]) {
      try { listener(); } catch { /* A subscriber cannot break the read controller. */ }
    }
  }

  function laneFor(laneId) {
    return lanes.get(laneId) || null;
  }

  function entryFor(laneId, kind, goalId = null, create = false) {
    const key = readKey(laneId, kind, goalId);
    let entry = reads.get(key);
    if (!entry && create) {
      entry = {
        key, laneId, kind, goalId,
        active: false,
        goalsDemanded: false,
        status: 'idle',
        reply: null,
        detailRevision: null,
        error: null,
        lane: laneFor(laneId),
        revision: laneRevision(laneFor(laneId)),
        version: laneFor(laneId)?.version ?? null,
        fingerprint: laneFingerprint(laneFor(laneId)),
        seatFingerprint: seatFingerprint(laneFor(laneId)),
        pendingSeatRefresh: false,
        waitingReply: null,
        waitingTimer: null,
        startedRevision: null,
        revisionRestarts: 0,
        token: 0,
        waiter: null,
        settledAt: 0,
        deferred: false,
        hiddenRevisionChanged: false,
        baseReply: null,
        deltaUnsupported: false,
      };
      reads.set(key, entry);
    }
    return entry || null;
  }

  function currentReply(entry) {
    const current = laneFor(entry.laneId);
    return entry.reply && matchesInventory(current, entry.detailRevision, entry.reply.lane.version) ? entry.reply : null;
  }

  function stateFor(entry) {
    if (!entry) return { status: 'idle', reply: null, detailRevision: null, error: null };
    const reply = currentReply(entry);
    return {
      status: entry.status,
      reply,
      detailRevision: reply ? entry.detailRevision : null,
      error: entry.error,
    };
  }

  function getRead(laneId, kind, goalId = null) {
    if (!['goals', 'members', 'goal'].includes(kind)) throw new TypeError(`unknown lane read kind: ${kind}`);
    const memberEntry = kind === 'goals' ? entryFor(laneId, 'members') : null;
    const goalEntry = kind === 'goals' ? entryFor(laneId, 'goals') : null;
    if (memberEntry) {
      const memberState = stateFor(memberEntry);
      if (memberState.reply) return memberState;
      const goalState = stateFor(goalEntry);
      if (goalState.reply) return goalState;
      if (memberEntry.goalsDemanded && memberEntry.status !== 'idle') return memberState;
    }
    return stateFor(kind === 'goals' ? goalEntry : entryFor(laneId, kind, goalId));
  }

  function makeWaiter(entry) {
    if (entry.waiter) return entry.waiter.promise;
    let resolve;
    const promise = new Promise(done => { resolve = done; });
    entry.waiter = { promise, resolve };
    return promise;
  }

  function settleWaiter(entry) {
    if (!entry.waiter) return;
    const waiter = entry.waiter;
    entry.waiter = null;
    waiter.resolve(stateFor(entry));
  }

  function clearWaiting(entry) {
    if (entry.waitingTimer !== null) clearTimeout(entry.waitingTimer);
    entry.waitingTimer = null;
    entry.waitingReply = null;
  }

  function fail(entry, error) {
    entry.token += 1;
    clearWaiting(entry);
    if (!currentReply(entry)) {
      entry.reply = null;
      entry.detailRevision = null;
    }
    entry.deferred = false;
    entry.status = 'failed';
    entry.error = errorMessage(error);
    entry.settledAt = now();
    settleWaiter(entry);
    emit();
  }

  function hold(entry, reply, revision) {
    if (entry.kind === 'members') startSlicesWait(slices.get(entry.laneId));
    entry.reply = reply;
    entry.detailRevision = revision;
    entry.baseReply = reply;
    entry.settledAt = now();
    clearWaiting(entry);
    entry.status = 'held';
    entry.error = null;
    entry.revisionRestarts = 0;
    settleWaiter(entry);
    emit();
    if (entry.pendingSeatRefresh && entry.active) {
      entry.pendingSeatRefresh = false;
      if (hidden()) entry.hiddenRevisionChanged = true;
      else void start(entry, { preserveReply: true });
    }
  }

  function waitForInventory(entry, revision, version, reply = null) {
    clearWaiting(entry);
    const waiting = { revision, version, reply };
    entry.waitingReply = waiting;
    entry.waitingTimer = setTimeout(() => {
      if (entry.waitingReply === waiting) fail(entry, protocolError('Lane detail did not match inventory'));
    }, INVENTORY_WAIT_MS);
    entry.waitingTimer.unref?.();
  }

  function restart(entry, target = null) {
    if (entry.revisionRestarts >= 1) {
      fail(entry, protocolError('Lane detail changed more than once while reading'));
      return;
    }
    entry.revisionRestarts += 1;
    if (target && !matchesInventory(entry.lane, target.detail_revision, target.lane.version)) {
      // The bridge can still serve page one from its old inventory cache.
      waitForInventory(entry, target.detail_revision, target.lane.version ?? null);
      return;
    }
    start(entry, { preserveReply: !!currentReply(entry), resetRestarts: false });
  }

  function validateReply(reply, laneId) {
    if (!reply || typeof reply !== 'object') throw protocolError();
    if (typeof reply.type === 'string' && /\.(?:error|failed)$/.test(reply.type)) {
      throw new Error(reply.error || reply.error_code || 'Lane detail request failed');
    }
    if (reply.lane?.lane_id !== laneId || reply.projection?.lane_id !== laneId) throw protocolError();
    if (typeof reply.detail_revision !== 'string' || !REVISION_RE.test(reply.detail_revision)) throw protocolError();
    return reply.detail_revision;
  }

  function validateGoals(reply) {
    const projection = reply.projection;
    if (!Array.isArray(projection.goals) || !Number.isSafeInteger(projection.goals_total)
      || projection.goals_total < 0 || projection.goals.length !== projection.goals_total) {
      throw protocolError('Incomplete lane goals reply');
    }
  }

  function validatePage(reply, laneId, goalId) {
    const projection = reply.projection;
    validateGoals(reply);
    if (goalId && (!projection.selected_goal || projection.selected_goal.goal_id !== goalId)) throw protocolError();

    const members = reply.members;
    const summaryMembers = projection.members;
    const total = reply.members_total;
    const next = reply.members_next;
    if (!Array.isArray(members) || !Array.isArray(summaryMembers)
      || !Number.isSafeInteger(total) || total < 0 || projection.members_total !== total
      || !Object.prototype.hasOwnProperty.call(reply, 'members_next')
      || !Object.prototype.hasOwnProperty.call(projection, 'members_next')
      || projection.members_next !== next
      || !(next === null || typeof next === 'string')) throw protocolError();
    if (members.length !== summaryMembers.length) throw protocolError();
    for (let i = 0; i < members.length; i += 1) {
      const id = members[i]?.spec_id;
      if (typeof id !== 'string' || !id || summaryMembers[i]?.spec_id !== id) throw protocolError();
    }
    return { members, summaryMembers, total, next, revision: reply.detail_revision };
  }

  function mergeDelta(base, delta, laneId, preview = false) {
    if (!base || typeof base.cursor !== 'string' || delta.base_cursor !== base.cursor
      || delta.lane_id !== laneId || delta.lane?.lane_id !== laneId || delta.projection?.lane_id !== laneId
      || typeof delta.cursor !== 'string' || !REVISION_RE.test(delta.detail_revision || '')
      || !Array.isArray(delta.member_ids) || !Array.isArray(delta.members) || !Array.isArray(delta.events)
      || !Array.isArray(base.events) || !Number.isSafeInteger(base.events_total)
      || !Array.isArray(delta.updates) || !Number.isSafeInteger(delta.events_total)
      || delta.events_total < 0 || !delta.work_index || typeof delta.work_index !== 'object'
      || !delta.explicit_member_positions || typeof delta.explicit_member_positions !== 'object'
      || !delta.live || typeof delta.live !== 'object') return null;
    if (delta.events_total - base.events_total !== delta.events.length) return null;
    const rows = new Map((base.members || []).map(member => [member.spec_id, member]));
    const ids = new Set(delta.member_ids);
    if (ids.size !== delta.member_ids.length || delta.member_ids.some((id, i) => typeof id !== 'string' || !id
      || (i > 0 && id <= delta.member_ids[i - 1]))) return null;
    if (delta.member_ids.some(id => !delta.live[id] || typeof delta.live[id] !== 'object'
      || ['worked', 'status_behind', 'lead_seat', 'open_questions'].some(key => !Object.hasOwn(delta.live[id], key)))) return null;
    const changed = new Set();
    for (const member of delta.members) {
      if (!member || !ids.has(member.spec_id) || changed.has(member.spec_id)) return null;
      changed.add(member.spec_id); rows.set(member.spec_id, member);
    }
    const pageIds = preview ? delta.member_ids.slice(0, 1) : delta.member_ids;
    const members = [];
    for (const id of pageIds) {
      const row = rows.get(id), live = delta.live[id];
      if (!row || !live || typeof live !== 'object' || Array.isArray(live)) return null;
      members.push({ ...row, ...live });
    }
    const events = [], eventIds = new Set();
    for (const event of [...base.events, ...delta.events]) {
      if (!event || typeof event.event_id !== 'string' || eventIds.has(event.event_id)) return null;
      eventIds.add(event.event_id); events.push(event);
    }
    const eventWindow = events.slice(-100);
    if (eventWindow.length !== Math.min(delta.events_total, 100)) return null;
    const { base_cursor, member_ids, live, lane_id, ...rest } = delta;
    const next = preview && delta.member_ids.length > 1 ? pageIds[0] : null;
    const positions = preview ? Object.fromEntries(pageIds.filter(id => Object.hasOwn(delta.explicit_member_positions || {}, id))
      .map(id => [id, delta.explicit_member_positions[id]])) : delta.explicit_member_positions;
    return { ...base, ...rest, type: 'work_lanes.show.ok', lane: { ...delta.lane, members: pageIds },
      members, members_total: delta.member_ids.length, members_next: next, explicit_member_positions: positions,
      projection: { ...delta.projection, members: members.map(member => Object.fromEntries(
        Object.entries(member).filter(([key]) => !DETAIL_ONLY.has(key)))), members_total: delta.member_ids.length, members_next: next },
      events: eventWindow };
  }

  async function readGoals(entry, token) {
    const options = { membersLimit: 1 };
    if (!entry.deltaUnsupported) {
      options.changedAfter = typeof entry.baseReply?.cursor === 'string' ? entry.baseReply.cursor : '';
      const eventId = entry.baseReply?.events?.at(-1)?.event_id;
      if (typeof eventId === 'string') options.eventsAfter = eventId;
    }
    let reply = await show(entry.laneId, options);
    if (token !== entry.token) return CANCELLED;
    let usedFallback = false;
    if (reply?.type === 'work_lanes.show.delta') {
      if (options.changedAfter === undefined) throw protocolError();
      let merged = mergeDelta(entry.baseReply, reply, entry.laneId, true);
      if (merged) {
        try { validateReply(merged, entry.laneId); validatePage(merged, entry.laneId, null); }
        catch { merged = null; }
      }
      if (merged) reply = merged;
      else {
        usedFallback = true; reply = await show(entry.laneId, { membersLimit: 1 });
        if (reply?.type !== 'work_lanes.show.ok') throw protocolError();
      }
      if (token !== entry.token) return CANCELLED;
    }
    if (!usedFallback && options.changedAfter !== undefined && typeof reply?.cursor !== 'string') entry.deltaUnsupported = true;
    validateReply(reply, entry.laneId);
    validateGoals(reply);
    return reply;
  }

  async function readPages(entry, token) {
    const pages = [];
    const memberIds = new Set();
    const cursors = new Set();
    let after;
    let expectedTotal = null;
    let conditional = !entry.deltaUnsupported;
    let recovering = false;

    for (;;) {
      while (hidden()) {
        await new Promise(resolve => visibilityWaiters.add(resolve));
        if (token !== entry.token) return CANCELLED;
      }
      const options = { membersLimit: PAGE_SIZE };
      if (entry.kind === 'goal') options.goalId = entry.goalId;
      if (after) options.membersAfter = after;
      if (!after && conditional) {
        options.changedAfter = typeof entry.baseReply?.cursor === 'string' ? entry.baseReply.cursor : '';
        const eventId = entry.baseReply?.events?.at(-1)?.event_id;
        if (typeof eventId === 'string') options.eventsAfter = eventId;
      }
      const reply = await show(entry.laneId, options);
      if (token !== entry.token) return CANCELLED;
      if (reply?.type === 'work_lanes.show.delta') {
        if (!conditional || after) throw protocolError();
        const merged = mergeDelta(entry.baseReply, reply, entry.laneId);
        if (merged) {
          try { validatePage(merged, entry.laneId, entry.kind === 'goal' ? entry.goalId : null); return merged; }
          catch { /* A malformed delta gets one unconditional full read. */ }
        }
        conditional = false;
        recovering = true;
        continue;
      }
      if (!after && conditional && typeof reply?.cursor !== 'string') entry.deltaUnsupported = true;
      const revision = validateReply(reply, entry.laneId);
      if (recovering && reply.type !== 'work_lanes.show.ok') throw protocolError();
      const page = validatePage(reply, entry.laneId, entry.kind === 'goal' ? entry.goalId : null);
      const first = pages[0] || reply;
      if (first.detail_revision !== revision || (first.lane.version ?? null) !== (reply.lane.version ?? null)) {
        restart(entry, reply);
        return CANCELLED;
      }
      if (expectedTotal !== null && page.total !== expectedTotal) throw protocolError();
      if (expectedTotal === null) expectedTotal = page.total;

      for (let i = 0; i < page.members.length; i += 1) {
        const id = page.members[i].spec_id;
        if (memberIds.has(id) || (i > 0 && id <= page.members[i - 1].spec_id)
          || (i === 0 && after && id <= after)) throw protocolError();
        memberIds.add(id);
      }
      if (memberIds.size > expectedTotal) throw protocolError();
      pages.push(reply);

      if (page.next === null) {
        const members = pages.flatMap(item => item.members);
        const summaryMembers = pages.flatMap(item => item.projection.members);
        if (members.length !== expectedTotal || memberIds.size !== expectedTotal) throw protocolError();
        const allIds = members.map(member => member.spec_id);
        const explicitPositions = Object.assign({}, ...pages.map(item => item.explicit_member_positions || {}));
        return {
          ...first,
          lane: { ...first.lane, ...(Array.isArray(first.lane.members) ? { members: allIds } : {}) },
          members,
          members_total: expectedTotal,
          members_next: null,
          explicit_member_positions: explicitPositions,
          projection: {
            ...first.projection,
            members: summaryMembers,
            members_total: expectedTotal,
            members_next: null,
          },
        };
      }

      const lastId = page.members[page.members.length - 1]?.spec_id;
      if (!lastId || page.next !== lastId || (after && page.next <= after) || cursors.has(page.next)) throw protocolError();
      cursors.add(page.next);
      after = page.next;
    }
  }

  async function run(entry, token) {
    try {
      const reply = entry.kind === 'goals' ? await readGoals(entry, token) : await readPages(entry, token);
      if (reply === CANCELLED || token !== entry.token) return;
      const revision = reply.detail_revision;
      const currentRevision = laneRevision(entry.lane);
      if (matchesInventory(entry.lane, revision, reply.lane.version)) {
        hold(entry, reply, revision);
      } else if (entry.revisionRestarts || currentRevision !== entry.startedRevision) {
        restart(entry);
      } else {
        // A hash has no ordering. Keep the checked reply hidden until a frame
        // for its exact revision arrives or another frame supersedes it.
        waitForInventory(entry, revision, reply.lane.version ?? null, reply);
      }
    } catch (error) {
      if (token !== entry.token) return;
      fail(entry, error);
    }
  }

  function start(entry, { preserveReply = false, resetRestarts = true } = {}) {
    const lane = laneFor(entry.laneId);
    if (!lane) {
      entry.status = 'idle';
      entry.reply = null;
      entry.detailRevision = null;
      entry.error = null;
      clearWaiting(entry);
      settleWaiter(entry);
      emit();
      return Promise.resolve(stateFor(entry));
    }
    entry.active = true;
    entry.lane = lane;
    entry.revision = laneRevision(lane);
    entry.version = lane.version ?? null;
    entry.fingerprint = laneFingerprint(lane);
    clearWaiting(entry);
    if (resetRestarts) entry.revisionRestarts = 0;
    if (!preserveReply || entry.detailRevision !== entry.revision) {
      entry.reply = null;
      entry.detailRevision = null;
    }
    entry.status = 'loading';
    entry.error = null;
    entry.startedRevision = entry.revision;
    const waiter = makeWaiter(entry);
    entry.token += 1;
    const token = entry.token;
    entry.deferred = hidden();
    entry.hiddenRevisionChanged = false;
    emit();
    if (!entry.deferred) {
      void run(entry, token);
      // The lane's slices are read together with its lane-level detail, wherever that read starts (the lane page, a spec
      // without a goal, the questions); requestSlices asks once per pair.
      if (entry.kind === 'members' && entry.goalId == null) requestSlices(entry.laneId);
    }
    return waiter;
  }

  function requestEntry(entry) {
    entry.active = true;
    if (entry.status === 'loading' && entry.waiter) return entry.waiter.promise;
    if (entry.status === 'held' && currentReply(entry)) return Promise.resolve(stateFor(entry));
    if (entry.status === 'failed') return Promise.resolve(stateFor(entry));
    return start(entry, { preserveReply: currentReply(entry) !== null });
  }

  function lanePair(lane) {
    return lane ? `${lane.version ?? ''}\u0000${laneRevision(lane) ?? ''}` : null;
  }

  function startSlicesWait(item) {
    if (!item || item.status !== 'loading' || item.deadline !== null) return;
    item.deadline = now() + SLICES_WAIT_MS;
    // The timer itself ends the wait, whatever the clock says when it fires.
    item.timer = setTimeout(() => {
      item.timer = null;
      item.waitOver = true;
      if (item.status === 'loading') emit();
    }, SLICES_WAIT_MS);
    item.timer.unref?.();
  }

  function clearSlicesWait(item) {
    if (item.timer !== null) clearTimeout(item.timer);
    item.timer = null;
    item.deadline = null;
    item.waitOver = false;
  }

  function settleSlices(item, token, status, answer) {
    if (token !== item.token || slices.get(item.laneId) !== item) return;
    clearSlicesWait(item);
    item.status = status;
    item.answer = answer;
    emit();
  }

  /** One read with slices: a full first page of one member, with no cursor or filter key, which the daemon would refuse. */
  function readSlices(item) {
    const lane = laneFor(item.laneId);
    item.token += 1;
    const token = item.token;
    clearSlicesWait(item);
    item.pair = lanePair(lane);
    item.asked = { revision: laneRevision(lane), version: lane?.version ?? null };
    item.stale = false;
    item.status = 'loading';
    item.answer = null;
    if (currentReply(entryFor(item.laneId, 'members') || {})) startSlicesWait(item);
    let request;
    try { request = Promise.resolve(show(item.laneId, { membersLimit: 1, withSlices: true })); }
    catch (error) { request = Promise.reject(error); }
    request.then(reply => {
      if (!reply || typeof reply !== 'object' || reply.type !== 'work_lanes.show.ok'
        || (reply.lane?.lane_id ?? reply.projection?.lane_id) !== item.laneId) {
        settleSlices(item, token, 'failed', null);
        return;
      }
      // A reply of another pair is no answer for the asked one: the read stays open and asks nothing again; the inventory
      // frame that explains it reads again. A reply without a version is matched by its revision alone, as detail is.
      if (token !== item.token || !matchesInventory({ detail_revision: item.asked.revision, version: item.asked.version },
        reply.detail_revision, reply.lane?.version ?? null)) return;
      const answer = parseLaneSlices(reply);
      // A reply without the fields comes from an older service: the page is drawn as today and nothing is asked again.
      settleSlices(item, token, answer ? 'held' : 'none', answer);
    }, () => settleSlices(item, token, 'failed', null));
  }

  /**
   * The slices are asked with the lane-level detail read (and by the lane page). A held, refused or failed answer for the lane's current
   * pair stands until the pair changes or the connection is lost; a read in flight is not asked twice.
   */
  function requestSlices(laneId) {
    if (typeof laneId !== 'string' || !laneId) throw new TypeError('laneId is required');
    let item = slices.get(laneId);
    if (!item) {
      item = { laneId, status: 'idle', answer: null, pair: null, stale: false, token: 0, deadline: null, timer: null, waitOver: false };
      slices.set(laneId, item);
    }
    const lane = laneFor(laneId);
    // After a disconnect the next inventory reads again; until then nothing is asked on the lost connection.
    if (!lane || item.stale || (item.status !== 'idle' && item.pair === lanePair(lane))) return;
    readSlices(item);
  }

  /**
   * The lane's slices for drawing: `slices` only while an answer for the current pair is held, and `waiting` while a first
   * draw should still wait for the read (its detail is not ready, or became ready less than two seconds ago). After a
   * disconnect a held answer stays with the lane's held detail until the reconnect read replaces it; nothing else is
   * offered and nothing waits until then.
   */
  function getSlices(laneId) {
    const item = slices.get(laneId);
    if (!item) return { status: 'idle', slices: null, waiting: false };
    if (item.stale) return item.status === 'held' ? { status: 'held', slices: item.answer, waiting: false } : { status: 'stale', slices: null, waiting: false };
    const waiting = item.status === 'loading' && !item.waitOver && (item.deadline === null || now() < item.deadline);
    return { status: item.status, slices: item.status === 'held' ? item.answer : null, waiting };
  }

  /** The connection was lost: every lane's slices are read again once the next inventory arrives. */
  function disconnected() {
    for (const item of slices.values()) {
      item.stale = true;
      item.token += 1;
      clearSlicesWait(item);
    }
    emit();
  }

  function updateSlices() {
    for (const item of [...slices.values()]) {
      const lane = laneFor(item.laneId);
      if (!lane) {
        item.token += 1;
        clearSlicesWait(item);
        slices.delete(item.laneId);
        if (item.status !== 'idle') emit();
        continue;
      }
      if (item.stale || item.pair !== lanePair(lane)) readSlices(item);
    }
  }

  function updateInventory(nextInventory) {
    inventory = nextInventory || null;
    const nextLanes = new Map((Array.isArray(inventory?.lanes) ? inventory.lanes : [])
      .filter(lane => lane && typeof lane.lane_id === 'string')
      .map(lane => [lane.lane_id, lane]));
    lanes = nextLanes;

    for (const entry of reads.values()) {
      const nextLane = laneFor(entry.laneId);
      const nextFingerprint = laneFingerprint(nextLane);
      const nextSeatFingerprint = seatFingerprint(nextLane);
      const nextRevision = laneRevision(nextLane);
      if (!nextLane) {
        if (entry.lane || entry.status !== 'idle' || entry.waitingReply) {
          entry.token += 1;
          entry.lane = null;
          entry.revision = null;
          entry.version = null;
          entry.fingerprint = null;
          entry.seatFingerprint = seatFingerprint(null);
          entry.pendingSeatRefresh = false;
          entry.reply = null;
          entry.detailRevision = null;
          clearWaiting(entry);
          entry.status = 'idle';
          entry.error = null;
          entry.revisionRestarts = 0;
          entry.deferred = false;
          entry.hiddenRevisionChanged = false;
          entry.baseReply = null;
          entry.deltaUnsupported = false;
          settleWaiter(entry);
          emit();
        }
        continue;
      }

      const seatChanged = entry.seatFingerprint !== nextSeatFingerprint;
      entry.seatFingerprint = nextSeatFingerprint;
      const oldRevision = entry.revision;
      const oldVersion = entry.version;
      const nextVersion = nextLane.version ?? null;
      const changed = entry.fingerprint !== nextFingerprint;
      entry.lane = nextLane;
      entry.revision = nextRevision;
      entry.version = nextVersion;
      entry.fingerprint = nextFingerprint;
      if (!changed) continue;

      const waiting = entry.waitingReply;
      const identityChanged = oldRevision !== nextRevision || oldVersion !== nextVersion;
      if (hidden() && (entry.status !== 'loading' || waiting?.reply)) {
        if (identityChanged || seatChanged) {
          entry.hiddenRevisionChanged = true;
          if (entry.status === 'loading' && !entry.deferred) {
            entry.token += 1;
            entry.deferred = true;
          }
        }
        continue;
      }

      if (entry.status === 'loading') {
        if (seatChanged && !identityChanged) entry.pendingSeatRefresh = true;
        if (!identityChanged || (entry.deferred && !entry.revisionRestarts)) continue;
        if (waiting && matchesInventory(nextLane, waiting.revision, waiting.version)) {
          if (waiting.reply) hold(entry, waiting.reply, nextRevision);
          else start(entry, { resetRestarts: false });
        } else {
          restart(entry);
        }
      } else {
        const revisionChanged = oldRevision !== nextRevision;
        if (revisionChanged) {
          entry.reply = null;
          entry.detailRevision = null;
        }
        // Most pushes change only presence; a read is due on a new revision or an old result.
        const due = seatChanged || revisionChanged || oldVersion !== nextVersion || now() - entry.settledAt > SETTLED_REFRESH_MS;
        if (entry.active && due) start(entry, { preserveReply: !revisionChanged && entry.detailRevision === nextRevision });
      }
    }
    updateSlices();
  }

  function requestGoals(laneId) {
    const memberEntry = entryFor(laneId, 'members');
    if (memberEntry) {
      const memberState = stateFor(memberEntry);
      if (memberState.reply) return Promise.resolve(memberState);
      const goalEntry = entryFor(laneId, 'goals');
      const goalState = stateFor(goalEntry);
      if (goalState.reply) return Promise.resolve(goalState);
      if (memberEntry.status === 'loading' && memberEntry.active) {
        memberEntry.goalsDemanded = true;
        return memberEntry.waiter?.promise || Promise.resolve(memberState);
      }
      if (memberEntry.goalsDemanded && memberEntry.status === 'failed') return Promise.resolve(memberState);
    }
    return requestEntry(entryFor(laneId, 'goals', null, true));
  }

  function requestMembers(laneId) {
    return requestEntry(entryFor(laneId, 'members', null, true));
  }

  function requestGoal(laneId, goalId) {
    if (typeof goalId !== 'string' || !goalId) throw new TypeError('goalId is required');
    return requestEntry(entryFor(laneId, 'goal', goalId, true));
  }

  function retry(laneId, kind, goalId = null) {
    if (!['goals', 'members', 'goal'].includes(kind)) throw new TypeError(`unknown lane read kind: ${kind}`);
    if (kind === 'goals') {
      const memberEntry = entryFor(laneId, 'members');
      if (memberEntry?.goalsDemanded && memberEntry.status === 'failed') {
        return start(memberEntry, { preserveReply: currentReply(memberEntry) !== null });
      }
    }
    const entry = entryFor(laneId, kind, goalId, true);
    return start(entry, { preserveReply: currentReply(entry) !== null });
  }

  function subscribe(listener) {
    if (typeof listener !== 'function') throw new TypeError('listener must be a function');
    listeners.add(listener);
    return () => listeners.delete(listener);
  }

  pageDocument?.addEventListener?.('visibilitychange', () => {
    if (hidden()) return;
    for (const entry of reads.values()) {
      if (!entry.active || !laneFor(entry.laneId)) continue;
      if (entry.deferred || (entry.status !== 'loading'
        && (entry.hiddenRevisionChanged || now() - entry.settledAt > SETTLED_REFRESH_MS))) {
        start(entry, { preserveReply: currentReply(entry) !== null, resetRestarts: !entry.deferred });
      }
      entry.hiddenRevisionChanged = false;
    }
    for (const resolve of visibilityWaiters) resolve();
    visibilityWaiters.clear();
  });

  return {
    updateInventory,
    requestGoals,
    requestMembers,
    requestGoal,
    requestSlices,
    getRead,
    getSlices,
    disconnected,
    retry,
    subscribe,
    get inventory() { return inventory; },
  };
}

module.exports = { PAGE_SIZE, SLICES_WAIT_MS, createLaneReads };
