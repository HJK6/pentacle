'use strict';

const { decodeThreadShow, decodeThreadTimeline, decodeAssistantHomeHistory,
  decodeThreadTimelineKey, hasThreadAppendTarget } = require('../pentacle-chat-core/src/services/threadTimeline.ts');
const { acceptsThreadMedia, canWriteThreadRecord, threadRecordLookup, threadPendingLookup, startLookup, openingRefusal,
  closedRevision, matchesRecordTarget } = require('../pentacle-chat-core/src/services/threadRecord.ts');
const { runScopedThreadOperation } = require('./thread_scope');
const { dispatchAuthorizedAppend } = require('./thread_append_guard');
const { isCurrentCommandTimeout } = require('../main/command_timeout');
const { validTime, advances } = require('../renderer/next/thread_timeline_key');
const present = value => typeof value === 'string' && value.length > 0;

// Web-only scoped routes. The picker can only start an empty, daemon-bound Chat.
function createThreadRpc({ client, authority } = {}) {
  if (!client || !authority?.isCurrent) throw new TypeError('Thread RPC dependencies required');
  const shows = new WeakMap(), showEpoch = new WeakMap(), passiveShows = new WeakMap();
  const current = (sender, scope) => authority.isCurrent(sender, scope);
  const scoped = (sender, scope, operation) => runScopedThreadOperation({ authority, sender, namespace: scope, operation });
  const read = (sender, scope, payload, prefix, requestId) => scoped(sender, scope, () => client.sendCommand(payload, prefix, {
    rawResponse: true, timeoutMs: 10000, ...(requestId ? { requestId } : {}),
    beforeSend() { if (!current(sender, scope)) throw new Error('Thread scope unavailable'); },
  }));
  const openings = new WeakMap();
  // A passive refresh can retire a withdrawn grant, never create or extend
  // one. In particular, merely starting a refresh must not interrupt Send.
  async function refreshList(sender, scope) {
    const prior = openings.get(sender);
    const sameConnection = () => prior && prior.scope === scope && prior.socket === client._ws
      && prior.generation === client._socketGeneration && current(sender, scope);
    if (prior && !sameConnection()) openings.delete(sender);
    let result;
    try {
      result = await read(sender, scope, { type: 'thread_ledger.thread.list', include_context: true,
        overview: true, view: 'open_attention' }, 'thread_ledger.thread.list');
    } catch (error) {
      const refused = ['thread_ledger_unauthorized', 'thread_disabled', 'thread_not_found',
        'thread_public_read_unauthorized', 'thread_direct_unauthorized'].includes(error?.error_code);
      if (openings.get(sender) === prior && (refused || !sameConnection())) openings.delete(sender);
      throw error;
    }
    if (!prior || openings.get(sender) !== prior || !sameConnection()) {
      if (openings.get(sender) === prior) openings.delete(sender);
      return { ...result, chat_spawn: undefined, start_protocol: undefined, media_protocol: undefined };
    }
    const ok = result?.type === 'thread_ledger.thread.list.ok';
    if (!ok || result.chat_spawn !== true) prior.chatSpawn = false;
    if (!ok || result.start_protocol !== 'composite_v2') prior.enabled = false;
    if (!ok || result.media_protocol !== prior.media_protocol) prior.media_protocol = undefined;
    return { ...result, chat_spawn: prior.chatSpawn && result.chat_spawn,
      start_protocol: prior.enabled ? result.start_protocol : undefined, media_protocol: prior.media_protocol };
  }
  async function list(event, scope, view, mode) {
    if (view === 'open_attention' && mode === 'refresh') return refreshList(event.sender, scope);
    const candidate = { scope, socket: client._ws, generation: client._socketGeneration, enabled: false };
    openings.set(event.sender, candidate);
    const result = await read(event.sender, scope, { type: 'thread_ledger.thread.list', include_context: true, overview: true,
      ...(view === 'open_attention' ? { view } : {}) }, 'thread_ledger.thread.list');
    candidate.chatSpawn = result?.type === 'thread_ledger.thread.list.ok' && result.chat_spawn === true;
    candidate.media_protocol = result?.media_protocol;
    candidate.enabled = result?.type === 'thread_ledger.thread.list.ok' && result.start_protocol === 'composite_v2';
    return result;
  }
  async function spawn({ sender }, scope, payload) {
    const type = 'thread_ledger.thread.spawn';
    const fields = ['request_id', 'host', 'provider', 'model', 'effort', 'catalog_version', 'resolution_source'];
    if (payload?.type !== type || Array.isArray(payload)
      || Object.keys(payload).some(key => !fields.includes(key) && key !== 'account' && key !== 'type')
      || fields.some(key => !Object.hasOwn(payload, key) || !present(payload[key]) || !payload[key].trim())
      || ('account' in payload && (!present(payload.account) || !payload.account.trim()))) {
      throw new TypeError('Invalid thread selection');
    }
    const accepted = openings.get(sender), frame = { ...payload };
    const verify = () => {
      if (!accepted?.chatSpawn || accepted.scope !== scope || openings.get(sender) !== accepted
          || !current(sender, scope) || accepted.socket !== client._ws || accepted.generation !== client._socketGeneration)
        throw new Error('Thread start unavailable');
    };
    return scoped(sender, scope, async () => {
      verify();
      // The daemon may wait up to 25 seconds for its provider to become ready.
      return client.sendCommand(frame, type, { rawResponse: true, requestId: frame.request_id,
        timeoutMs: 30000, beforeSend: verify });
    });
  }
  function startStatus(event, scope, original, id) {
    const request = startLookup(original, id);
    return read(event.sender, scope, request, request.type, id);
  }
  function start(event, scope, payload) {
    if (payload?.type !== 'thread_ledger.thread.start.v2') throw new TypeError('Invalid first message');
    const sender = event.sender, accepted = openings.get(sender);
    const original = payload.request_id;
    return scoped(sender, scope, async () => {
      try {
        return await dispatchAuthorizedAppend({ client, sender, payload,
          authorized: candidate => current(candidate, scope),
          destinationCurrent: (_, frame) => accepted?.enabled && acceptsThreadMedia(frame, accepted) && openings.get(sender) === accepted &&
            accepted.scope === scope && accepted.socket === client._ws && accepted.generation === client._socketGeneration });
      } catch (error) {
        const refused = openingRefusal(error, original);
        if (refused) return refused;
        throw error;
      }
    });
  }
  // Filing refreshes read the same daemon projection without replacing a Send
  // preflight. Only the exact captured grant can be retired by this check.
  async function refreshShow(sender, scope, threadId, protocol) {
    if (!current(sender, scope)) throw new Error('Thread scope unavailable');
    const daemonSocket = client._ws, daemonGeneration = client._socketGeneration;
    const connected = () => current(sender, scope) && daemonSocket === client._ws && daemonGeneration === client._socketGeneration;
    let prior = shows.get(sender);
    if (prior && (prior.scope !== scope || prior.daemonSocket !== daemonSocket || prior.daemonGeneration !== daemonGeneration)) {
      shows.delete(sender); prior = null;
    }
    if (prior?.threadId !== threadId) prior = null;
    const ticket = {};
    if (prior) passiveShows.set(prior, ticket);
    const captured = () => prior && shows.get(sender) === prior && passiveShows.get(prior) === ticket;
    const optedIn = protocol === 'composite_v2';
    let reply;
    try {
      reply = await read(sender, scope, { type: 'thread_ledger.thread.show', thread_id: threadId, include_context: true,
        ...(optedIn ? { append_protocol: protocol } : {}) }, 'thread_ledger.thread.show');
      if (!connected()) throw new Error('Thread scope unavailable');
    } catch (error) {
      if (captured() && (!connected() || !isCurrentCommandTimeout(error))) shows.delete(sender);
      throw error;
    }
    const decoded = decodeThreadShow(reply, threadId);
    if (captured()) {
      const closed = closedRevision(prior.show, threadId);
      const record = optedIn && (closed ? closedRevision(decoded, threadId) === closed
        : canWriteThreadRecord(decoded, threadId, true) && decoded.state === prior.show.state);
      const legacy = hasThreadAppendTarget(decoded, threadId, true) && decoded.append_target.stream_id === prior.lead?.stream_id
        && decoded.append_target.generation === prior.lead?.generation;
      if ((prior.record ? record : legacy) && decoded.media_protocol === prior.show.media_protocol) return reply;
      shows.delete(sender);
    }
    // A label can describe an independently writable destination without
    // acquiring or replacing the selected conversation's actual Send grant.
    const read_reply_route = optedIn && canWriteThreadRecord(decoded, threadId, true) ? { kind: 'record' }
      : hasThreadAppendTarget(decoded, threadId, true) ? { kind: 'append', binding: {
        stream_id: decoded.append_target.stream_id, generation: decoded.append_target.generation,
      } } : null;
    // The caller may display an authorized read even without a Send grant.
    return { ...reply, append_protocol: undefined, append_target: null, closed_protocol: undefined, media_protocol: undefined, read_reply_route };
  }
  async function show(event, scope, threadId, protocol, mode) {
    if (!present(threadId)) throw new TypeError('Thread unavailable');
    if (mode === 'refresh') return refreshShow(event.sender, scope, threadId, protocol);
    const sender = event.sender, epoch = (showEpoch.get(sender) || 0) + 1;
    showEpoch.set(sender, epoch); shows.delete(sender);
    const optedIn = protocol === 'composite_v2';
    const daemonSocket = client._ws, daemonGeneration = client._socketGeneration;
    const reply = await read(sender, scope, { type: 'thread_ledger.thread.show', thread_id: threadId, include_context: true,
      ...(optedIn ? { append_protocol: protocol } : {}) }, 'thread_ledger.thread.show');
    if (showEpoch.get(sender) !== epoch || !current(sender, scope)
      || daemonSocket !== client._ws || daemonGeneration !== client._socketGeneration) throw new Error('Thread scope unavailable');
    const decoded = decodeThreadShow(reply, threadId);
    const record = optedIn && (canWriteThreadRecord(decoded, threadId, true) || !!closedRevision(decoded, threadId));
    if (record || hasThreadAppendTarget(decoded, threadId, true)) {
      shows.set(sender, { scope, threadId, record, show: { ...decoded }, lead: record ? null : { ...decoded.append_target },
        daemonSocket, daemonGeneration });
    }
    return reply;
  }
  function checkins(event, scope, kind, id) {
    if (!present(id) || !['home', 'thread'].includes(kind)) throw new TypeError('Conversation unavailable');
    const target = kind === 'home' ? { home_stream_id: id } : { thread_id: id };
    return read(event.sender, scope, { type: 'assistant.owed.checkins', ...target }, 'assistant.owed.checkins');
  }
  // A legacy cursor identifies the last row even at the end. Probe once, in
  // the original scope and stream, and never merge the probe into the page.
  async function historyPage(sender, scope, frame) {
    const socket = client._ws, generation = client._socketGeneration;
    const check = () => {
      if (!current(sender, scope) || socket !== client._ws || generation !== client._socketGeneration)
        throw new Error('Thread scope unavailable');
    };
    const reply = await read(sender, scope, frame, frame.type);
    check();
    if (!reply || reply.error_code) return reply;
    const unknown = () => ({ ...reply, has_more: false, complete: false });
    if (reply.history_limited === true || reply.complete === false) return unknown();
    if (Object.hasOwn(reply, 'has_more')) return reply;
    const home = frame.type === 'thread_ledger.assistant.home.history';
    const decode = (value, anchor) => home
      ? present(reply.stream_id) && decodeAssistantHomeHistory(value, frame.thread_id, reply.stream_id, anchor)
      : decodeThreadTimeline(value);
    const key = decode(reply, frame.anchor_key)?.next_key;
    if (!key) return reply;
    if (!validTime(key[0])) return unknown();
    const continuation = { ...frame, after_key: key.slice(), limit: 1 };
    delete continuation.anchor_key;
    let more;
    try {
      const probe = await read(sender, scope, continuation, frame.type);
      if (probe?.error_code) throw probe;
      const page = decode(probe);
      if (page && probe.history_limited !== true && probe.complete !== false) {
        if (!page.entries.length) more = false;
        else if (page.entries.length === 1 && advances(key, page.next_key)) more = true;
      }
    } catch (error) {
      // Never let a denial turn into an apparently successful cached read.
      if (['thread_unavailable', 'thread_ledger_unauthorized', 'thread_not_found', 'thread_disabled',
        'thread_public_read_unauthorized', 'thread_direct_unauthorized'].includes(error?.error_code ?? error?.code))
        throw error;
    }
    check();
    return more === undefined ? unknown() : { ...reply, has_more: more };
  }
  function timeline(event, scope, threadId, afterKey, includeMilestones) {
    if (!present(threadId) || (afterKey != null && (!Array.isArray(afterKey) || afterKey.length !== 4
      || afterKey.some(value => typeof value !== 'string')))) throw new TypeError('Thread unavailable');
    return historyPage(event.sender, scope, { type: 'thread_ledger.timeline', thread: threadId, full: true,
      ...(afterKey ? { after_key: afterKey.slice() } : {}), ...(includeMilestones === true ? { include_milestones: true } : {}) });
  }
  function threadSummary(event, scope, threadId, requestId, before, decisions) {
    if (![threadId, requestId].every(present) || (before != null && (!Number.isSafeInteger(before) || before <= 0))
      || (decisions != null && typeof decisions !== 'boolean')) throw new TypeError('Thread unavailable');
    const type = 'thread_ledger.thread.status';
    return read(event.sender, scope, { type, thread_id: threadId, request_id: requestId,
      ...(before != null ? { before } : {}), ...(decisions === true ? { decisions: true } : {}) }, type, requestId);
  }
  function threadSource(event, scope, threadId, requestId, key) {
    if (![threadId, requestId].every(present) || !decodeThreadTimelineKey(key)) throw new TypeError('Thread unavailable');
    const type = 'thread_ledger.timeline';
    return read(event.sender, scope, { type, thread: threadId, full: true, limit: 1, anchor_key: key.slice(), request_id: requestId }, type, requestId);
  }
  function threadQuestion(event, scope, questionId, requestId) {
    if (![questionId, requestId].every(present)) throw new TypeError('Thread unavailable');
    const type = 'prompt.status';
    return read(event.sender, scope, { type, question_id: questionId, request_id: requestId }, type, requestId);
  }
  // The daemon compares the ruling with current obligations in the write
  // transaction. A browse or review read never grants an append capability.
  async function reviewAnswer(event, scope, payload) {
    const type = 'thread_ledger.thread.review.answer';
    const { thread_id, request_id, revision, question_id, notification_id, selections, text, release_hold } = payload || {};
    const keys = ['type', 'thread_id', 'request_id', 'revision'];
    if (release_hold === true) keys.push('release_hold');
    else {
      keys.push('question_id', 'notification_id', 'selections', 'text');
      if (![question_id, notification_id].every(present) || (text !== undefined && !present(text))
        || (selections !== undefined && (!Array.isArray(selections) || selections.length !== 1
          || !['approve', 'not_now', 'keep_open'].includes(selections[0])))
        || (!selections && !text?.trim())) throw new TypeError('Invalid review answer');
    }
    if (payload?.type !== type || ![thread_id, request_id, revision].every(present)
      || Object.keys(payload).some(key => !keys.includes(key))) throw new TypeError('Invalid review answer');
    try {
      return await read(event.sender, scope, payload, type, request_id);
    } catch (error) {
      if (error?.type === type + '.error' && error.thread_id === thread_id && error.request_id === request_id
        && error.error_code === 'thread_revision_conflict') {
        return { type: error.type, request_id, thread_id, error_code: error.error_code };
      }
      throw error;
    }
  }
  function validTimelineKey(key) {
    return key == null || decodeThreadTimelineKey(key) !== null;
  }
  function homeResolve(event, scope, threadId, messageId, ledgerAnchor) {
    if (!present(threadId) || (messageId != null && !present(messageId)) || !validTimelineKey(ledgerAnchor)
      || (messageId && ledgerAnchor)) throw new TypeError('Thread unavailable');
    const type = 'thread_ledger.assistant.home.resolve';
    return read(event.sender, scope,
      { type, thread_id: threadId, ...(messageId ? { message_id: messageId } : ledgerAnchor ? { ledger_anchor: ledgerAnchor.slice() } : {}) }, type);
  }
  function homeHistory(event, scope, threadId, afterKey, anchorKey) {
    if (!present(threadId) || !validTimelineKey(afterKey) || !validTimelineKey(anchorKey) || (afterKey && anchorKey)) {
      throw new TypeError('Thread unavailable');
    }
    const type = 'thread_ledger.assistant.home.history';
    return historyPage(event.sender, scope, { type, thread_id: threadId,
      ...(afterKey ? { after_key: afterKey.slice() } : anchorKey ? { anchor_key: anchorKey.slice() } : {}) });
  }
  function status(event, scope, threadId, originalRequestId, requestId) {
    if (![threadId, originalRequestId, requestId].every(present) || originalRequestId === requestId) throw new TypeError('Thread unavailable');
    return read(event.sender, scope, { type: 'thread_ledger.thread.append.status', thread_id: threadId,
      original_request_id: originalRequestId, request_id: requestId }, 'thread_ledger.thread.append.status', requestId);
  }
  function statusV2(event, scope, threadId, originalRequestId, requestId) {
    const request = threadRecordLookup({ thread_id: threadId, request_id: originalRequestId }, requestId);
    return read(event.sender, scope, request, request.type, requestId);
  }
  function pending(event, scope, threadId, requestId, afterKey) {
    const request = threadPendingLookup(threadId, requestId, afterKey);
    return read(event.sender, scope, request, request.type, requestId);
  }
  function append(event, scope, payload) {
    const sender = event.sender;
    return scoped(sender, scope, async () => {
      try { return await dispatchAuthorizedAppend({ client, payload, sender,
      authorized: candidate => current(candidate, scope), destinationCurrent: (candidate, snapshot) => {
        const accepted = shows.get(candidate);
        return !!accepted && accepted.scope === scope && accepted.threadId === snapshot.thread_id
          && accepted.daemonSocket === client._ws && accepted.daemonGeneration === client._socketGeneration
          && (accepted.record ? snapshot.type === 'thread_ledger.thread.append.v2'
            && acceptsThreadMedia(snapshot, accepted.show) && matchesRecordTarget(accepted.show, accepted.threadId, true, snapshot.closed_decision)
            : snapshot.type === 'thread_ledger.thread.append.v1'
              && accepted.lead.stream_id === snapshot.expected_lead.stream_id
              && accepted.lead.generation === snapshot.expected_lead.generation);
      } }); }
      catch (error) {
        if (payload?.type === 'thread_ledger.thread.append.v2' && error?.type === payload.type + '.error'
          && error.request_id === payload.request_id && (error.thread_id === undefined || error.thread_id === payload.thread_id)
          && ['thread_transition_invalid', 'thread_append_v2_disabled', 'thread_revision_conflict', 'thread_evolution_disabled',
            'thread_public_append_unauthorized', 'thread_direct_unauthorized', 'thread_public_append_audience_unavailable',
            'thread_not_found', 'thread_media_invalid', 'attachment_invalid', 'attachment_missing', 'attachment_fetch_failed']
            .includes(error.error_code)) {
          return { type: error.type, thread_id: payload.thread_id, request_id: error.request_id, refused: true,
            ...(error.error_code === 'thread_revision_conflict' && { conflict: true }) };
        }
        // Only the exact request-bound daemon refusal is known to precede a
        // new admission. Never forward its raw message or infer from .code.
        if (error?.type === 'thread_ledger.thread.append.v1.error'
          && error.request_id === payload?.request_id && error.error_code === 'thread_public_append_stale_lead') {
          return { type: error.type, request_id: error.request_id, error_code: error.error_code };
        }
        throw error;
      }
    });
  }
  function invalidate(sender) { openings.delete(sender); shows.delete(sender); showEpoch.set(sender, (showEpoch.get(sender) || 0) + 1); }
  return { list, show, timeline, threadSummary, threadSource, threadQuestion, reviewAnswer, checkins, homeResolve, homeHistory, status, statusV2, pending, append, spawn, start, startStatus, invalidate };
}
module.exports = { createThreadRpc };
