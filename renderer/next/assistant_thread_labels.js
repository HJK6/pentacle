'use strict';

const { decodeThreadShow, hasThreadAppendTarget } = require('../../pentacle-chat-core/src/services/threadTimeline.ts');
const { canWriteThreadRecord } = require('../../pentacle-chat-core/src/services/threadRecord.ts');
const { threadMarks } = require('../../pentacle-chat-core/src/services/threadMarks.ts');
const { filingHue, laneHue } = require('./thread_filing');
const { readThreadContext } = require('./threads_read_model');

const sameScope = (a, b) => !!a?.namespace && a.namespace === b?.namespace && a.connectionGeneration === b?.connectionGeneration;
const exact = (a, b) => !!a?.stream_id && !!a.generation && a.stream_id === b?.stream_id && a.generation === b?.generation;
function replyRoute(show, id) {
  if (!show || show.canonical_thread_id !== id || show.merged_into !== null) return null;
  if (Object.hasOwn(show, 'chat')) {
    return show.state === 'open' && show.lead_qualifies === true && exact(show.chat, show.lead)
      ? { kind: 'native', binding: { stream_id: show.chat.stream_id, generation: show.chat.generation } } : null;
  }
  if (canWriteThreadRecord(show, id, true)) return { kind: 'record' };
  if (hasThreadAppendTarget(show, id, true)) return { kind: 'append', binding: { stream_id: show.append_target.stream_id, generation: show.append_target.generation } };
  // Passive Web reads deliberately withhold the capability fields. The
  // bridge's read-only route fact is enough for a label; selecting the
  // thread's composer still obtains its own fresh foreground write grant.
  const evidence = show.read_reply_route;
  if (evidence?.kind === 'record' && canWriteThreadRecord({ ...show, append_protocol: 'composite_v2' }, id, true)) return { kind: 'record' };
  if (evidence?.kind === 'append' && hasThreadAppendTarget({ ...show, append_protocol: 'composite_v1', append_target: evidence.binding }, id, true))
    return { kind: 'append', binding: { stream_id: evidence.binding.stream_id, generation: evidence.binding.generation } };
  return null;
}

function targets(items) {
  const linked = new Map();
  for (const { threadOrigin: origin } of items) {
    if (origin?.direction === 'for') {
      for (const id of origin.threadIds) if (!linked.has(id)) linked.set(id, false);
    } else if (origin?.direction === 'from') linked.set(origin.threadId, true);
  }
  return linked;
}

async function readOrNull(read) {
  try { return await read(); } catch (error) {
    return ['thread_read_timeout', 'disconnected'].includes(error?.code) ? undefined : null;
  }
}

function unavailable(row) {
  return !row.filing || row.canonicalThreadId !== row.id || row.mergedInto !== null || row.threadState === 'unregistered';
}

// Browse owns the complete collision population and its denial fence. Only
// linked off-list IDs and reply destinations need an additional exact show.
function createAssistantThreadLabels({ cc, readBrowse, getInventory, primary, items, onChange,
  visibleItems = (_id, rows) => rows, nativeAvailable = () => true, seats = () => '', onDenied = () => {}, onScopeLost = () => {} }) {
  let labels = new Map(), epoch = 0, pending = null, wanted = false, refresh = false;
  let scope = null, browseRevision = 0, labelledSeats = null, checkingScope = false;
  let viewport = null, readAllVisible = false, namespace;
  const titles = new Map();
  function publish(next) { labels = next; onChange(); }
  function readerCurrent(value) {
    if (value === undefined) return true; // Older hosts have no namespace on the frame.
    if (typeof value !== 'string' || !/^[0-9a-f]{64}$/.test(value)) return false;
    namespace ||= value;
    return value === namespace;
  }
  // Pause capabilities immediately. An interrupted check says nothing about
  // a name already authorized for this reader.
  function suspend(threadId) {
    epoch++;
    const next = new Map(labels);
    let changed = false;
    for (const [id, label] of labels) {
      if ((threadId && id !== threadId) || (!label.writable && !label.scope && !label.route)) continue;
      next.set(id, { ...label, writable: false, route: null, scope: null });
      changed = true;
    }
    if (changed) publish(next);
  }
  function clear() {
    epoch++; titles.clear(); wanted = false; refresh = false; scope = null;
    viewport = null; readAllVisible = false;
    if (labels.size) publish(new Map());
  }
  function withdraw(id, explicit = false) {
    const known = titles.delete(id);
    const next = new Map(labels);
    if (next.delete(id)) publish(next);
    else if (!explicit && !known && !targets(items(primary())).has(id)) return;
    onDenied(id);
  }
  function loseAccess() {
    const hadLabels = labels.size || titles.size;
    clear();
    if (hadLabels || items(primary()).some(row => row.threadOrigin)) onScopeLost();
  }
  function acceptHistory(id, evidence = [], order = 0) {
    if (id !== primary()) return;
    // Only the reducer's accepted rows carry this evidence. Show the link
    // immediately, independently of the slower check for a reply route.
    // A scoped withdrawal repaints from the remaining rows without
    // cancelling an independent denial already in flight.
    if (evidence.length) epoch++;
    const rows = items(id), linked = targets(rows);
    const page = new Set(evidence.map(row => row.daemon_seq).filter(Number.isSafeInteger));
    const named = new Set(), colorsRemoved = new Set();
    for (const { threadOrigin: origin, daemonSeq } of rows) {
      if (origin?.direction !== 'from' || !origin.title) continue;
      named.add(origin.threadId);
      // Paging elsewhere must not restore a previously withdrawn name.
      if ((page.size ? page.has(daemonSeq) : evidence.length) && !(titles.get(origin.threadId)?.order > order)) {
        if (!origin.colorKey && titles.get(origin.threadId)?.hue) colorsRemoved.add(origin.threadId);
        titles.set(origin.threadId, { title: origin.title, hue: origin.colorKey && laneHue(origin.colorKey), order });
      }
    }
    const next = new Map([...labels].filter(([key]) => linked.has(key)));
    for (const key of titles.keys()) if (!named.has(key)) {
      titles.delete(key);
      next.delete(key);
    }
    for (const [key, { title, hue }] of titles) {
      const existing = next.get(key);
      const color = colorsRemoved.has(key) ? 'neutral' : hue || existing?.hue || '';
      if (existing?.title !== title || existing?.hue !== color)
        next.set(key, { id: key, title, mark: existing?.mark || threadMarks([key]).get(key), hue: color, writable: false });
    }
    publish(next);
  }
  function inventoryChanged() {
    // Lane inventory supplies decoration only. A new inventory does not
    // require another history, list or show read for each linked message.
    const inventory = getInventory(), next = new Map(labels);
    let changed = false;
    for (const [id, label] of labels) {
      if (!label.filing || titles.get(id)?.hue || !inventory.inventoryCurrent) continue;
      const hue = filingHue(label.filing, inventory);
      if (hue === label.hue) continue;
      next.set(id, { ...label, hue });
      changed = true;
    }
    if (changed) publish(next);
  }
  function viewportChanged() {
    // A repaint or scroll should only cost a read for newly visible destinations.
    if (viewport) void request(false, true);
  }
  function request(force = false, movement = false) {
    wanted = true; refresh ||= force; readAllVisible ||= !movement;
    if (pending) return pending;
    pending = (async () => {
      while (wanted) {
        wanted = false;
        const ticket = epoch, id = primary(), fresh = refresh, seatsNow = seats();
        const all = readAllVisible;
        refresh = false; readAllVisible = false;
        const loaded = items(id).filter(item => item.threadOrigin);
        if (!id || !loaded.length) {
          viewport = null;
          if (labels.size) publish(new Map());
          continue;
        }
        // A scroll cannot reauthorize a withdrawn history title through a
        // cached browse row or a still accessible, but now unrelated, thread.
        const withdrawn = new Set();
        for (const { threadOrigin: origin } of loaded)
          if (origin.direction === 'from' && origin.title && !titles.has(origin.threadId)) withdrawn.add(origin.threadId);
        const visible = () => targets(visibleItems(id, loaded));
        const previous = viewport;
        viewport = visible();
        const requested = [...viewport.keys()].filter(key => !withdrawn.has(key)
          && (all || previous?.get(key) !== viewport.get(key)));
        if (!requested.length && (!all || !titles.size)) continue;
        const start = await readOrNull(() => cc.threadScopeGet?.());
        if (ticket !== epoch || primary() !== id) continue;
        if (!validReader(start)) continue;
        if (scope && !sameScope(scope, start)) { scope = start; suspend(); wanted = readAllVisible = true; continue; }
        scope = start;
        if (!requested.length) { labelledSeats = seatsNow; continue; }
        const rows = await readOrNull(() => readBrowse({ getInventory, refresh: fresh }));
        const browseTicket = browseRevision;
        if (ticket !== epoch || primary() !== id) continue;
        if (!Array.isArray(rows)) { suspend(); await checkScope(); continue; }
        const projected = new Map(rows.map(row => [row.id, row]));
        // A cached redaction matters even for a post now outside the viewport.
        for (const row of rows) if (unavailable(row) && labels.has(row.id)) withdraw(row.id);
        const currentRead = () => ticket === epoch && browseTicket === browseRevision && primary() === id;
        async function read(threadId, needsReply) {
          const row = projected.get(threadId);
          function denied() {
            if (currentRead()) withdraw(threadId);
            return null;
          }
          // A redacted shared row has no authorized contextual filing. An old
          // origin must not give it a label or quote while history refreshes.
          if (row && unavailable(row)) return null;
          const bundled = titles.get(threadId);
          if (row && !needsReply) return { ...row, title: bundled?.title ?? row.title, hue: bundled?.hue || row.hue, writable: false };
          let show;
          try { show = decodeThreadShow(await cc.threadShow(start.namespace, threadId, 'composite_v2', 'refresh'), threadId); }
          catch (error) {
            if (error?.code === 'thread_unavailable' || error?.message === 'Thread unavailable') return denied();
            const old = labels.get(threadId);
            return old && { ...old, writable: false, route: null, scope: null };
          }
          if (!show || show.canonical_thread_id !== threadId || show.merged_into !== null || show.state === 'unregistered') return denied();
          const context = readThreadContext(show, threadId, getInventory());
          if (!context.filing) return denied();
          const candidate = needsReply ? replyRoute(show, threadId) : null;
          const route = candidate?.kind === 'native' && !nativeAvailable(candidate.binding) ? null : candidate;
          return { id: threadId, title: bundled?.title ?? row?.title ?? context.title, filing: row?.filing ?? context.filing,
            hue: bundled?.hue || filingHue(row?.filing ?? context.filing, getInventory()),
            mark: row?.mark || threadMarks([threadId]).get(threadId), writable: !!route, route, scope: start };
        }
        // Both workers share one iterator, even if another refresh is requested.
        // A slow show can outlast a scroll or a denial. Recheck before taking a slot.
        const queue = requested.values(), accepted = new Map();
        async function worker() {
          for (const threadId of queue) {
            if (!currentRead()) return;
            const needsReply = visible().get(threadId);
            if (needsReply === undefined) { viewport.delete(threadId); continue; }
            const label = await read(threadId, needsReply);
            if (label && currentRead() && visible().get(threadId) === needsReply) accepted.set(threadId, label);
          }
        }
        // Even an unexpected failure must drain both slots before a new batch.
        const results = await Promise.allSettled([worker(), worker()]);
        if (ticket !== epoch || primary() !== id) continue;
        if (results.some(result => result.status === 'rejected')) { suspend(); continue; }
        const end = await readOrNull(() => cc.threadScopeGet?.());
        if (ticket !== epoch || primary() !== id) continue;
        if (!validReader(end)) continue;
        if (!sameScope(start, end)) { suspend(); continue; }
        if (browseTicket !== browseRevision) { wanted = readAllVisible = true; continue; }
        const current = targets(items(id));
        // Keep authorized history names outside this viewport. A denial has
        // already removed its label, so merge into the current map, never a snapshot.
        const next = new Map([...labels].filter(([key]) => current.has(key)));
        for (const [key, label] of accepted) if (current.has(key)) next.set(key, label);
        labelledSeats = seatsNow;
        publish(next);
      }
    })().catch(() => suspend()).finally(() => { pending = null; if (wanted) request(false, !readAllVisible); });
    return pending;
  }
  function browseChanged(change) {
    browseRevision++;
    if (change?.kind === 'list') {
      // A filtered list can omit an accessible thread. Only an explicit
      // loss of context retires a label before the new projection is ready.
      for (const row of change.rows || []) if (unavailable(row)) withdraw(row.id);
    } else if (change?.threadId && (change.kind === 'deny' || change.kind === 'source')) {
      withdraw(change.threadId, true);
      epoch++;
      return;
    } else if (change?.kind === 'reset' || change?.kind === 'reconnect') {
      suspend();
      if (change.kind === 'reconnect') void request(true);
      return;
    } else {
      loseAccess();
      return;
    }
    if (!pending) void request();
  }
  // A session list arrives every few seconds. A chat that came, went, restarted
  // or was renamed can change a label, so it reads them again. Every other list
  // only checks that the page may still show them; that asks the web host alone.
  async function sessionsChanged() {
    if (!labels.size) return;
    if (seats() !== labelledSeats) {
      suspend();
      void request(true);
      return;
    }
    await checkScope();
  }
  function validReader(current) {
    if (current === undefined || cc.webConnectionState?.()?.open === false) { suspend(); return false; }
    if (!current?.namespace || !readerCurrent(current.namespace)) { loseAccess(); return false; }
    return true;
  }
  async function checkScope() {
    if (checkingScope) return;
    checkingScope = true;
    const ticket = epoch;
    const current = await readOrNull(() => cc.threadScopeGet?.());
    checkingScope = false;
    if (ticket !== epoch || !validReader(current) || sameScope(scope, current)) return;
    scope = current;
    suspend(); void request(true);
  }
  return { labels: () => labels, request, acceptHistory, viewportChanged, inventoryChanged, clear, browseChanged,
    sessionsChanged, checkScope, readerCurrent, suspend, withdraw, loseAccess, scope: () => scope };
}

module.exports = { createAssistantThreadLabels, replyRoute, sameScope };
