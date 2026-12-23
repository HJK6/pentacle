'use strict';

const { decodeThreadShow, hasThreadAppendTarget } = require('../../pentacle-chat-core/src/services/threadTimeline.ts');
const { canWriteThreadRecord } = require('../../pentacle-chat-core/src/services/threadRecord.ts');
const { threadMarks } = require('../../pentacle-chat-core/src/services/threadMarks.ts');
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

// Browse owns the complete collision population and its denial fence. Only
// linked off-list IDs and reply destinations need an additional exact show.
function createAssistantThreadLabels({ cc, readBrowse, getInventory, primary, items, onChange, nativeAvailable = () => true, seats = () => '', onScopeLost = () => {} }) {
  let labels = new Map(), epoch = 0, pending = null, wanted = false, refresh = false;
  let scope = null, browseRevision = 0, labelledSeats = null, checkingScope = false;
  function publish(next) { labels = next; onChange(); }
  function clear() {
    epoch++; wanted = false; refresh = false; scope = null;
    if (labels.size) publish(new Map());
  }
  function request(force = false) {
    wanted = true; refresh ||= force;
    if (pending) return pending;
    pending = (async () => {
      while (wanted) {
        wanted = false;
        const ticket = epoch, id = primary(), fresh = refresh, seatsNow = seats();
        refresh = false;
        const linked = targets(items(id));
        if (!id || !linked.size) { if (labels.size) publish(new Map()); continue; }
        const start = await cc.threadScopeGet?.();
        if (ticket !== epoch || primary() !== id) continue;
        if (!start) { clear(); continue; }
        if (scope && !sameScope(scope, start)) { clear(); continue; }
        scope = start;
        const rows = await readBrowse({ getInventory, refresh: fresh });
        const browseTicket = browseRevision;
        if (ticket !== epoch || primary() !== id) continue;
        if (!Array.isArray(rows)) { clear(); continue; }
        const projected = new Map(rows.map(row => [row.id, row]));
        const accepted = await Promise.all([...linked].map(async ([threadId, needsReply]) => {
          const row = projected.get(threadId);
          // A redacted shared row has no authorized contextual filing. An old
          // origin must not give it a label or quote while history refreshes.
          if (row && (!row.filing || row.canonicalThreadId !== threadId || row.mergedInto !== null)) return null;
          if (row && !needsReply) return [threadId, { ...row, writable: false }];
          let show;
          try { show = decodeThreadShow(await cc.threadShow(start.namespace, threadId, 'composite_v2', 'refresh'), threadId); }
          catch (_) { return null; }
          if (!show || show.canonical_thread_id !== threadId || show.merged_into !== null || show.state === 'unregistered') return null;
          const context = readThreadContext(show, threadId, getInventory());
          if (!context.filing) return null;
          const candidate = needsReply ? replyRoute(show, threadId) : null;
          const route = candidate?.kind === 'native' && !nativeAvailable(candidate.binding) ? null : candidate;
          return [threadId, { id: threadId, title: row?.title ?? context.title, hue: row?.hue ?? context.hue,
            mark: row?.mark || threadMarks([threadId]).get(threadId), writable: !!route, route, scope: start }];
        }));
        const end = await cc.threadScopeGet?.();
        if (ticket !== epoch || primary() !== id) continue;
        if (!sameScope(start, end)) { clear(); continue; }
        if (browseTicket !== browseRevision) { wanted = true; continue; }
        const current = targets(items(id));
        labelledSeats = seatsNow;
        publish(new Map(accepted.filter(pair => pair && current.has(pair[0]))));
      }
    })().catch(clear).finally(() => { pending = null; if (wanted) request(); });
    return pending;
  }
  function browseChanged() {
    browseRevision++;
    if (labels.size) publish(new Map());
    if (!pending) void request();
  }
  // A session list arrives every few seconds. A chat that came, went, restarted
  // or was renamed can change a label, so it reads them again. Every other list
  // only checks that the page may still show them; that asks the web host alone.
  async function sessionsChanged() {
    if (!labels.size) return;
    if (seats() !== labelledSeats) { clear(); void request(true); return; }
    if (checkingScope) return;
    checkingScope = true;
    const ticket = epoch;
    let current = null;
    try { current = await cc.threadScopeGet?.(); } catch (_) { /* unknown counts as lost */ }
    checkingScope = false;
    if (ticket !== epoch || sameScope(scope, current)) return;
    clear(); onScopeLost(); void request(true);
  }
  return { labels: () => labels, request, clear, browseChanged, sessionsChanged, scope: () => scope };
}

module.exports = { createAssistantThreadLabels, replyRoute, sameScope };
