'use strict';
const { threadRecordAppend } = require('../../pentacle-chat-core/src/services/threadRecord.ts');
const { decodeThreadShow } = require('../../pentacle-chat-core/src/services/threadTimeline.ts');
const { createImageAttachments } = require('./image_attachments');
const { acceptedDesigns, reviewDesign, retainedScreens } = require('./thread_design');
const { ledgerSourceId } = require('./thread_sources');
const { validTime } = require('./thread_timeline_key');
const { createThreadSummarySession } = require('./thread_summary_session');
const { decodeThreadSource, sourceKey } = require('../../pentacle-chat-core/src/services/threadSummary.ts');
const { readRolling, createReviewActions } = require('./thread_review');
const { mountThreads } = require('./threads');
const { createFixtureReadAdapter, homeEntry } = require('./thread_read_session');
const { threadMarks } = require('../../pentacle-chat-core/src/services/threadMarks.ts');
const { openThreadIndexedStore } = require('./thread_indexed_store');
const { createThreadOutbox } = require('./thread_outbox');
const { createThreadActions } = require('./thread_actions');
const { hydrateDesignPreviews } = require('./design_links');
const { promiseMarkers } = require('./promise_markers');
const { createThreadDraftQueue } = require('./thread_draft_queue');
const { pagePictures } = require('./draft_records');
const { createThreadChat } = require('./thread_chat');
const { threadOpeningView } = require('./thread_opening');
const { replyRoute } = require('./assistant_thread_labels');
const { renderLedgerDelivery } = require('./chat');

// The web bridge deliberately collapses rejected scoped RPCs to
// thread_unavailable. This includes denials whose daemon detail is private.
const readDenied = value => ['thread_unavailable', 'thread_ledger_unauthorized', 'thread_not_found', 'thread_disabled',
  'thread_public_read_unauthorized', 'thread_direct_unauthorized']
  .includes(value?.code ?? value?.error_code);
const bindingPair = value => [value?.stream_id, value?.generation];
const filingBindingKey = show => show && JSON.stringify([show.state, bindingPair(show.lead), bindingPair(show.chat),
  bindingPair(show.append_target ?? show.lead), show.lead_qualifies]);

// Only the contextual show can supply text. No timeline or read-state inference.
function quietRecap(show) {
  const recap = show.rolling.recap;
  const text = value => typeof value === 'string' && !!value.trim();
  if (show.state !== 'open' || show.waiting || show.waiting_for_operator?.length || show.held?.length
    || show.rolling.hold || show.rolling.proposal || show.rolling.question_ids.length
    || !text(recap?.revision) || !text(recap.summary) || typeof recap.owner !== 'string' || typeof recap.next !== 'string'
    || !Array.isArray(recap.sources) || !recap.sources.length || !recap.sources.every(source =>
      text(source?.subject_kind) && text(source.subject_stream) && text(source.subject_id) && validTime(source.happened_at))) return;
  return { revision: recap.revision, summary: recap.summary, owner: recap.owner, next: recap.next };
}

// All IO is scoped to the authenticated host. Losing scope tears down the panel.
function questionIds(show) {
  if (show?.state === 'finished') return readRolling(show)?.questionIds || [];
  return Array.isArray(show?.waiting_for_operator) ? show.waiting_for_operator : [];
}
function questionRevision(question) { return question?.envelope?.card?.design?.revision_id ?? null; }
function exactThreadQuestion(reply, requestId, threadId, candidate) {
  const question = reply?.question;
  return reply?.type === 'prompt.status.ok' && reply.request_id === requestId
    && question?.question_id === candidate.question_id && question.current_thread_id === threadId
    && question.state === 'open' && typeof candidate.notification_id === 'string' && !!candidate.notification_id
    && question.notification_id === candidate.notification_id && questionRevision(question) === questionRevision(candidate)
    ? question : null;
}

async function mountThreadPanel(host, { cc, boundary, questionController, reviewAttempts = new Map(), env = host.ownerDocument.defaultView,
  leadChange = () => ({ name: 'A new agent' }),
  icons, initialThreadId, switchFrom, onFullScreen, onNavigate, onBinding, onFiling, onRevoke, onSummary, onQuestion, jumpNativeSource, onSwitch, attachTranscriptScroll, onClose = () => {}, onScopeLost = () => {}, openStore = openThreadIndexedStore, filingsFor, browseStateFor,
  getInventory = () => ({}), subscribeInventory = () => () => {}, recorderOptions, addressedRoute, addressedVoice, addressedScope, addressedConversation, onDelivery, onDeliveryStates = () => {}, cacheFor, ownsCache, readList, markLinks = () => {} } = {}) {
  if (!cc || !boundary || !(await boundary.open())) throw new Error('Threads unavailable');
  const initial = boundary.current(), namespace = initial.scope;
  if (!namespace || (addressedScope && (namespace !== addressedScope.namespace
    || initial.connectionGeneration !== addressedScope.connectionGeneration))) throw new Error('Threads unavailable');
  const store = await openStore({ indexedDB: env.indexedDB, name: 'pentacle-thread-drafts-v1' });
  if (boundary.current().scope !== namespace || boundary.current().connectionGeneration !== initial.connectionGeneration) {
    store.close(); throw new Error('Threads unavailable');
  }
  let disposed = false, view, session, lastShow = null, selectedReady = Promise.resolve(), activeComposer = null, addressedDelivery = null;
  let factsShowEpoch = 0, factsAcceptedShow = null, scopeLost = false;
  let filingShowEpoch = 0, filingBindingTicket = 0, filingBinding = null;
  let sends = new Map();
  let questionRows = [], questionShow = null, questionEpoch = 0, questionReadKey = null, catalog = null, catalogEpoch = 0, hiddenDesigns = new Set();
  let actionEpoch = 0, summaryGeneration = 0, questionPending = null;
  let summaryBinding = null, reviewNotice = null;
  let recapBinding = null, recapShow = null;
  const selectedAuthorized = id => {
    const selected = boundary.current();
    const connection = cc.webConnectionState?.();
    const show = lastShow;
    return !disposed && selected.threadId === id && selected.scope === namespace
      && selected.connectionGeneration === initial.connectionGeneration
      && (!connection || (connection.open && String(connection.epoch) === initial.connectionGeneration))
      && show?.type === 'thread_ledger.thread.show.ok' && show.thread_id === id && show.canonical_thread_id === id && show.merged_into === null && show.state !== 'unregistered';
  };
  const summarySession = createThreadSummarySession({
    request: async payload => {
      try {
        const reply = await cc.threadSummary(namespace, payload.thread_id, payload.request_id, payload.before ?? null, payload.decisions === true);
        assertConnection(); return reply;
      } catch (error) { await checkScope(); throw error; }
    }, nextId: () => env.crypto.randomUUID(), isCurrent: selectedAuthorized,
    onChange: () => publishSummary(),
  });
  function clearSummary(id = null) {
    recapBinding = recapShow = null;
    questionRows = []; questionShow = null; questionReadKey = null; questionEpoch++; questionPending = null; summaryBinding = null;
    catalog = null; catalogEpoch++; hiddenDesigns.clear(); actionEpoch++; summaryGeneration++;
    summarySession.clear(id);
  }
  function summaryModel(state) {
    const overview = state.list.find(row => row.id === state.selected);
    const ids = (!overview || (overview.canonicalThreadId === state.selected && overview.mergedInto === null))
      && questionShow?.thread_id === state.selected && questionShow.canonical_thread_id === state.selected && questionShow.merged_into === null
      ? questionIds(questionShow) : [];
    const facts = !state.denied && selectedAuthorized(state.selected) && readRolling(questionShow);
    const origin = view?.pendingOrigin?.();
    const notice = reviewNotice?.id === state.selected ? reviewNotice?.message : null;
    const recap = facts && !state.historyHidden && !state.error && !overview?.waiting
      && recapShow?.thread_id === state.selected && recapShow === questionShow && quietRecap(recapShow);
    const review = facts?.hold || facts?.proposal || notice || origin
      ? { hold: facts?.hold, proposal: facts?.proposal, ...origin, notice, sendReview: summaryActions.sendReview }
      : recap ? { recap } : undefined;
    const designs = acceptedDesigns(state.history, catalog).filter(candidate => !hiddenDesigns.has(JSON.stringify([candidate.questionId, candidate.revisionId])));
    const mark = overview?.mark ?? (state.selected && selectedAuthorized(state.selected) ? threadMarks([state.selected]).get(state.selected) : undefined);
    const exchanges = native && lastShow?.chat && state.latestAccepted && !state.denied && !state.error
      ? state.history.filter(row => homeEntry(row, lastShow.stream_id) && row.fullText && !row.sourceMissing
        && (row.kind === 'input' || row.kind === 'reply')) : [];
    // Rebuild from this selection on every refresh. Status needs only the exact keys of previews.
    const compactSources = new Set(state.history.filter(row => row.preview)
      .map(row => JSON.stringify([row.happenedAt, row.subjectId, row.subjectKind, row.subjectStream])));
    // The bound Chat opens its own messages from the native transcript, whatever the ledger holds.
    const chatStream = native && lastShow?.chat ? lastShow.chat.stream_id : null;
    return { generation: summaryGeneration, review, designs, mark, hue: state.context?.hue ?? overview?.hue, summary: summarySession.snapshot(), eventHistory: state.history.filter(row => row.kind === 'event'),
      hasOlder: state.hasOlder, retryHistory: state.retryHistory,
      isCompactSource: source => compactSources.has(JSON.stringify(sourceKey(source))),
      isChatSource: source => chatStream !== null && source.subject_stream === chatStream,
      ...(native && { exchanges, homeStream: lastShow?.stream_id }),
      timelineStarted: state.started, timelineComplete: state.timelineComplete, timelineLoading: state.loading, timelineError: !!state.error,
      waiting: overview?.waiting === true || ids.length > 0,
      questions: questionRows.filter(row => (!state.historyHidden || row.origin_thread_id === state.selected)
        && ids.includes(row.question_id) && questionRows.filter(q => q.question_id === row.question_id).length === 1)
        .map(row => ({ id: row.question_id, title: row.envelope?.title || row.title, notificationId: row.notification_id, revisionId: questionRevision(row), threadState: questionShow.state })),
      title: state.context?.title, lane: state.context?.lane, threadState: state.context?.threadState };
  }
  function publishSummary() {
    if (!session || !view || disposed) return;
    const state = session.snapshot(), model = summaryModel(state);
    view.updateSummary?.(model);
    if (state.selected && selectedAuthorized(state.selected)) onSummary?.(state.selected, model, summaryActions);
    else if (state.selected) onSummary?.(state.selected, {}, summaryActions);
  }
  async function refreshCatalog() {
    const id = boundary.current().threadId, ticket = ++catalogEpoch;
    if (!selectedAuthorized(id) || typeof env.fetch !== 'function') return;
    try {
      const response = await env.fetch('/api/designs', { credentials: 'same-origin', cache: 'no-store', redirect: 'error' });
      const value = response.ok ? await response.json() : null; await checkScope();
      if (ticket === catalogEpoch && selectedAuthorized(id)) { catalog = value; publishSummary(); }
    } catch (_) { if (ticket === catalogEpoch) { catalog = null; publishSummary(); } }
  }
  function questionMembership(show) {
    return JSON.stringify([show?.state, [...questionIds(show)].sort()]);
  }
  function refreshQuestions(refreshShow = false) {
    if (typeof cc.promptList !== 'function') return Promise.resolve();
    if (questionPending) return questionPending;
    questionReadKey = questionMembership(questionShow);
    const pending = readQuestions(refreshShow).finally(() => {
      if (questionPending !== pending) return;
      questionPending = null;
      if (selectedAuthorized(boundary.current().threadId) && questionReadKey !== questionMembership(questionShow)) void refreshQuestions();
    });
    questionPending = pending; return pending;
  }
  async function readQuestions(refreshShow) {
    const id = boundary.current().threadId, ticket = ++questionEpoch;
    if (!selectedAuthorized(id)) return;
    try {
      const [shown, reply] = await Promise.all([refreshShow ? session.readShow(id, true) : questionShow || lastShow, cc.promptList({ open: true })]); await checkScope();
      if (ticket !== questionEpoch || !selectedAuthorized(id)) return;
      questionReadKey = questionMembership(shown);
      const candidates = reply?.type === 'prompt.list.ok' && Array.isArray(reply.questions) ? reply.questions.filter(q => q?.state === 'open'
        && questionIds(shown).includes(q.question_id)
        && reply.questions.filter(other => other.question_id === q.question_id).length === 1) : [];
      const verified = await Promise.all(candidates.map(async candidate => {
        try {
          const requestId = env.crypto.randomUUID();
          const exact = await cc.threadQuestion(namespace, candidate.question_id, requestId);
          return exactThreadQuestion(exact, requestId, id, candidate);
        } catch (_) { return null; }
      }));
      await checkScope();
      if (ticket === questionEpoch && selectedAuthorized(id) && questionMembership(shown) === questionMembership(questionShow)) {
        questionRows = verified.filter(Boolean);
        session.rememberSources();
      }
    } catch (_) { if (ticket === questionEpoch) questionRows = []; }
    if (ticket === questionEpoch) publishSummary();
  }
  async function checkTapAccess(id, valid) {
    if (!valid()) return false;
    try { await checkScope(); }
    catch (_) { if (valid()) loseScope(); return false; }
    if (!valid()) return false;
    try { await session.readShow(id, true); }
    catch (_) { return valid(); } // The existing show path revokes actual refusal.
    return valid();
  }
  async function verifyQuestion(target, id) {
    const captured = boundary.captureRead(), ticket = actionEpoch;
    const valid = () => ticket === actionEpoch && captured() && selectedAuthorized(id);
    if (!valid()) return false;
    try {
      const candidate = questionRows.find(q => q.question_id === target.id && q.notification_id === target.notificationId
        && questionRevision(q) === target.revisionId);
      const shown = await session.readShow(id, true);
      if (!candidate || !valid() || shown?.state !== target.threadState || !questionIds(shown).includes(candidate.question_id)
        || (session.snapshot().historyHidden && candidate.origin_thread_id !== id)) return false;
      const requestId = env.crypto.randomUUID();
      const reply = await cc.threadQuestion(namespace, candidate.question_id, requestId);
      await checkScope();
      return valid() && !!exactThreadQuestion(reply, requestId, id, candidate);
    } catch (_) { return false; }
  }
  async function revealLedgerSource(source, valid) {
    while (valid()) {
      const before = session.snapshot();
      if (ledgerSourceId(before.history, source)) return true;
      // Only proof of older rows permits a read. A kept cursor may also mean the end or an unknown.
      if (!before.started || before.hasOlder !== true || !before.nextKey || before.loading || before.error) return false;
      const cursor = JSON.stringify(before.nextKey);
      await session.loadOlder();
      const after = session.snapshot();
      if (!valid() || after.error) return false;
      // A read that leaves the cursor in place may still have brought the row.
      if (JSON.stringify(after.nextKey) === cursor) return !!ledgerSourceId(after.history, source);
    }
    return false;
  }
  async function verifyPending(target, id) {
    const generation = boundary.current().selectionGeneration;
    const current = () => !disposed && !boundary.current().threadId && generation === boundary.current().selectionGeneration
      && session.snapshot().list.some(row => row.id === id && row.threadState === target.threadState && row.rolling?.questionIds.includes(target.id));
    if (!current()) return false;
    try {
      await checkScope();
      if (!current()) return false;
      const [response, prompts] = await Promise.all([
        cc.threadShow(namespace, id, 'composite_v2', 'refresh'), cc.promptList({ open: true }),
      ]);
      const show = decodeThreadShow(response, id);
      if (!current() || show?.state !== target.threadState || !readRolling(show)?.questionIds.includes(target.id)
        || prompts?.type !== 'prompt.list.ok' || !Array.isArray(prompts.questions)) return false;
      const candidates = prompts.questions.filter(q => q.question_id === target.id);
      const [candidate] = candidates;
      if (candidates.length !== 1 || candidate.state !== 'open' || candidate.notification_id !== target.notificationId
        || questionRevision(candidate) !== target.revisionId) return false;
      const requestId = env.crypto.randomUUID();
      const status = await cc.threadQuestion(namespace, target.id, requestId);
      await checkScope();
      return current() && !!exactThreadQuestion(status, requestId, id, candidate);
    } catch (_) { return false; }
  }

  async function refreshReview() {
    if (disposed || !session || addressedRoute) return;
    const selected = boundary.current().threadId;
    const reads = [];
    if (!foregroundReads) reads.push(session.loadList({ passive: true, isCurrent: () => !disposed && !foregroundReads }));
    if (selected && selectedAuthorized(selected)) reads.push(session.refreshLatest({ refreshShow: true }));
    await Promise.allSettled(reads);
  }

  const reviews = createReviewActions({ cc, namespace, checkScope, attempts: reviewAttempts,
    nextId: () => env.crypto.randomUUID(), refresh: refreshReview,
    notice(id, message) {
      if (disposed) return;
      reviewNotice = { id, message };
      view.updatePending(message);
      if (boundary.current().threadId === id) publishSummary();
    } });
  const summaryActions = {
    verifyQuestion, verifyPending, sendReview: reviews.send,
    onOpen(decisions) {
      actionEpoch++; void summarySession.load();
      if (decisions) void summarySession.load({ decisions: true });
      void refreshQuestions(true);
    },
    onFilter(decisions) { actionEpoch++; void summarySession.load({ decisions }); },
    onRetry: decisions => summarySession.load({ decisions }),
    onBack: () => { actionEpoch++; },
    onMore: decisions => summarySession.load({ decisions, more: true }),
    onOlder: () => session.loadOlder(),
    coverNative: since => session.coverNative(since),
    clearExchanges: () => session.clearExchanges(),
    refreshExchanges: () => session.refreshLatest({ refreshShow: true }),
    paintExchangeMedia(row) { hydrateDesignPreviews(row, fetchBlob); images.hydrate(row); },
    exchangePicture: button => images.source(button),
    async onQuestion(id, control) {
      const current = boundary.current().threadId, ticket = ++actionEpoch;
      const valid = () => ticket === actionEpoch && selectedAuthorized(current);
      try { questionEpoch++; questionPending = null; await refreshQuestions(true); } catch (_) { return false; }
      const hidden = session.snapshot().historyHidden;
      if (!valid() || !questionRows.some(q => q.question_id === id && (!hidden || q.origin_thread_id === current))) return false;
      if (!native && control && await view.jumpQuestion?.(id, control, valid)) return true;
      if (valid()) return onQuestion?.(id, control, valid);
      return false;
    },
    async onDesign(target, control) {
      const id = boundary.current().threadId, ticket = ++actionEpoch;
      const valid = () => ticket === actionEpoch && selectedAuthorized(id);
      if (!valid()) return;
      const designKey = JSON.stringify([target.questionId, target.revisionId]);
      const requestId = env.crypto.randomUUID();
      try {
        const reply = await cc.threadQuestion(namespace, target.questionId, requestId); await checkScope();
        if (!valid()) return;
        const design = reviewDesign(reply, requestId, target, id);
        if (!design) throw new Error('Design unavailable');
        const response = await env.fetch(`/api/designs/${target.projectId}/${target.revisionId}`, { credentials: 'same-origin', cache: 'no-store', redirect: 'error' });
        const manifest = response.ok ? await response.json() : null; await checkScope();
        if (!valid()) return;
        const review = retainedScreens(manifest, design);
        if (!review) throw new Error('Design unavailable');
        const images = await Promise.all(review.screens.map(async screen => {
          const response = await env.fetch(screen.url, { credentials: 'same-origin', cache: 'no-store', redirect: 'error' });
          if (!response.ok || response.headers.get('content-type')?.split(';')[0] !== 'image/png') throw new Error('Design unavailable');
          return { title: screen.title, blob: await response.blob() };
        }));
        await checkScope(); if (!valid()) return;
        control.showDesign({ title: review.title, screens: images }, async () => {
          if (await checkTapAccess(id, valid)) { hiddenDesigns.add(designKey); control.back(); publishSummary(); }
        }, designKey);
      } catch (_) {
        if (await checkTapAccess(id, valid)) { hiddenDesigns.add(designKey); publishSummary(); }
      }
    },
    async onSource(source, control) {
      const id = boundary.current().threadId;
      if (!selectedAuthorized(id)) return;
      const captured = boundary.captureRead(), ticket = ++actionEpoch;
      const valid = () => ticket === actionEpoch && captured() && selectedAuthorized(id);
      const key = sourceKey(source);
      if (native && await jumpNativeSource?.(id, source, control, valid)) return;
      if (!valid()) return;
      if (!native && await view.jumpSource?.(source, control, valid)) return;
      if (!valid()) return;
      const requestId = env.crypto.randomUUID();
      try {
        const reply = await cc.threadSource(namespace, id, requestId, key); await checkScope();
        const exact = decodeThreadSource(reply, key, requestId);
        if (exact && valid()) {
          if (!native && await revealLedgerSource(source, valid) && await view.jumpSource?.(source, control, valid)) return;
          if (valid()) control.showSource();
        }
        else if (await checkTapAccess(id, valid)) control.showSource();
      } catch (_) { if (await checkTapAccess(id, valid)) control.showSource(); }
    },
  };
  let refreshTimer = null, refreshEpoch = 0;
  let combinedSource = null, combinedTarget = null, combinedLink = null;
  let selectionLead = null, selectionRecord = false, selectionObserved = false, selectionLocked = false, preparationTail = Promise.resolve();
  function acquirePreparation() {
    const selected = boundary.current(), previous = preparationTail;
    let release; preparationTail = new Promise(resolve => { release = resolve; });
    let released = false;
    const unlock = () => { if (!released) { released = true; release(); } };
    return previous.then(() => {
      const current = boundary.current();
      if (disposed || selectionLocked || !selected.threadId || current.threadId !== selected.threadId
        || current.selectionGeneration !== selected.selectionGeneration || current.scope !== selected.scope
        || current.connectionGeneration !== selected.connectionGeneration) { unlock(); throw new Error('Thread selection unavailable'); }
      return unlock;
    });
  }
  function stopRefresh() {
    refreshEpoch++;
    if (refreshTimer != null) env.clearTimeout(refreshTimer);
    refreshTimer = null; combinedSource = null; combinedTarget = null; combinedLink = null;
  }
  let foregroundReads = 0;
  function enableOpening(result) {
    opening.enable(result.start_protocol === 'composite_v2', result.media_protocol === 'thread_media_v1',
      result.chat_spawn === true);
  }
  async function loadList() {
    // A background read must never supersede a newly created thread's lookup.
    foregroundReads++;
    try { await session.loadList({ onAccepted: enableOpening }); }
    finally { foregroundReads--; }
  }
  function refreshBrowse(epoch) {
    const current = () => !disposed && epoch === refreshEpoch && !boundary.current().threadId
      && boundary.current().scope === namespace;
    if (!current()) return;
    const visible = () => current() && !foregroundReads && !host.ownerDocument.hidden;
    const read = visible() ? session.loadList({ passive: true, isCurrent: visible, onAccepted: enableOpening }) : Promise.resolve();
    void read.finally(() => {
      if (current()) refreshTimer = env.setTimeout(() => refreshBrowse(epoch), 5000);
    });
  }
  function scheduleBrowse() {
    if (disposed || boundary.current().threadId || refreshTimer != null) return;
    const epoch = refreshEpoch;
    refreshTimer = env.setTimeout(() => refreshBrowse(epoch), 5000);
  }
  function scheduleRefresh(threadId, epoch) {
    if (disposed || epoch !== refreshEpoch || boundary.current().threadId !== threadId) return;
    refreshTimer = env.setTimeout(async () => {
      refreshTimer = null;
      if (disposed || epoch !== refreshEpoch || boundary.current().threadId !== threadId) return;
      try {
        // The manual-change composer already rechecks show in its serialized
        // status refresh. Reuse that reading while it still owns the route.
        const refreshed = await session.refreshLatest({ refreshShow: native, refreshFiling: !change || selectionLocked });
        if (disposed || epoch !== refreshEpoch || refreshed === false) return;
        await activeComposer?.refreshStatuses?.();
      } catch (_) {} finally { scheduleRefresh(threadId, epoch); }
    }, 5000);
  }
  // The combined source keeps its selection, but no longer owns a history or
  // composer. Passive shows cannot grant a send or replace a different route.
  function hasCombinedDetail(row) {
    // shared_view deliberately returns a successful public overview, including
    // the merge pointer. Only the authorized contextual reply has these fields.
    return row?.filing && typeof row.stream_id === 'string' && !!row.stream_id.trim()
      && typeof row.revision === 'string' && !!row.revision.trim();
  }
  async function checkCombined(id, first, tapped) {
    if (disposed || scopeLost || (tapped && tapped !== combinedLink)) return;
    const hadLink = !!combinedLink, priorTarget = first?.merged_into || combinedTarget;
    stopRefresh();
    const epoch = refreshEpoch;
    const current = () => {
      if (disposed || scopeLost || epoch !== refreshEpoch) return false;
      const state = session.snapshot();
      return state.selected === id && state.denied;
    };
    const read = async key => {
      const reply = await cc.threadShow(namespace, key, 'composite_v2', 'refresh');
      assertConnection();
      return decodeThreadShow(reply, key);
    };
    if (!current()) return;
    combinedSource = id; combinedTarget = priorTarget;
    if (hadLink) refresh(session.snapshot());
    try {
      await checkScope();
      if (!current()) return;
      const source = first || await read(id);
      if (!current() || !hasCombinedDetail(source) || source.state === 'unregistered') return;
      const target = source.merged_into;
      if (target === null && source.canonical_thread_id === id) {
        await checkScope();
        if (current()) view.openChecked(id);
        return;
      }
      if (source.state !== 'finished' || !/^thr-[a-f0-9]{32}$/.test(target)
        || target === id || target !== source.canonical_thread_id || (tapped && target !== tapped.id)) return;
      combinedTarget = target;
      const destination = await read(target);
      if (!current() || !hasCombinedDetail(destination) || destination.merged_into !== null
        || destination.canonical_thread_id !== target || !['open', 'parked', 'finished'].includes(destination.state)
        || !destination.title?.trim()) return;
      // A slow target response can straddle an undo or a second combination.
      const confirmed = await read(id);
      if (!current() || !hasCombinedDetail(confirmed) || confirmed.state !== 'finished' || confirmed.merged_into !== target
        || confirmed.canonical_thread_id !== target || confirmed.revision !== source.revision) return;
      await checkScope();
      if (!current()) return;
      if (tapped) { view.openChecked(target); return; }
      const link = { id: target, title: destination.title, open: () => void checkCombined(id, null, link) };
      combinedLink = link;
      refresh(session.snapshot());
    } catch (_) {
      // An unanswered or denied read has the same presentation as a missing thread.
    } finally {
      if (current()) refreshTimer = env.setTimeout(() => void checkCombined(id), 5000);
    }
  }
  function revokeHistory(threadId) {
    clearSummary();
    stopRefresh(); selectionLocked = true; lastShow = null; sends = new Map();
    factsShowEpoch++; factsAcceptedShow = null;
    boundary.select(null);
    if (native) onBinding?.(threadId, null);
    session.denySelection(threadId);
    onRevoke?.(threadId);
  }
  function loseScope() {
    if (disposed || scopeLost) return;
    scopeLost = true;
    clearSummary();
    stopRefresh(); selectionLocked = true; lastShow = null; sends = new Map();
    factsShowEpoch++; factsAcceptedShow = null;
    boundary.invalidate();
    session?.clear();
    onScopeLost();
  }
  async function checkScope(detached = false) {
    const value = await cc.threadScopeGet();
    if ((!detached && disposed) || !value || value.namespace !== namespace || value.connectionGeneration !== initial.connectionGeneration
      || (!detached && (boundary.current().scope !== namespace || boundary.current().connectionGeneration !== initial.connectionGeneration))) {
      loseScope();
      throw new Error('Thread scope unavailable');
    }
  }
  // Blob and transcription calls use the Web bridge, which can change accounts.
  const scoped = name => async payload => {
    await checkScope();
    const result = await cc[name](payload);
    await checkScope();
    return result;
  };
  const media = {chatUploadBlob: scoped('chatUploadBlob'), chatTranscribeBlob: scoped('chatTranscribeBlob')};
  const fetchBlob = scoped('chatFetchBlob');
  const images = createImageAttachments(fetchBlob);
  const scopedStore = { async transact(work) {
    await checkScope(); const result = await store.transact(work); await checkScope(); return result;
  } };
  // Previously accepted keystrokes may finish after an ordinary close or
  // selection switch, but only under the same still-authenticated socket scope.
  const detachedStore = { async transact(work) {
    await checkScope(true); const result = await store.transact(work); await checkScope(true); return result;
  } };
  const draftOutbox = createThreadOutbox({ store: detachedStore, scope: namespace, clientId: 'web-profile' });
  const draftQueue = createThreadDraftQueue({ namespace, outbox: draftOutbox });
  const chat = createThreadChat({ namespace, store: scopedStore, cc });
  let native = false, change = null;
  const currentChange = () => change && leadChange(boundary.current().threadId, change);
  async function startChat(choice) {
    try {
      const receipt = await chat.start(choice);
      await loadList();
      if (disposed || !session.snapshot().list.some(row => row.id === receipt.id)) throw new Error();
      await receipt.complete();
      if (!disposed) view.open(receipt.id);
      return { ok: true };
    } catch {
      return { ok: false, error: 'Thread start unconfirmed. Retry with the same selection.' };
    }
  }
  const opening = threadOpeningView({ doc: host.ownerDocument, env, cc, media, namespace, recorderOptions,
    store: scopedStore, checkScope, onNew: () => onNavigate?.(null, startChat), async refresh(openId) {
      await loadList();
      if (!disposed && openId && !boundary.current().threadId) view.open(openId);
    } });
  function assertConnection() {
    const connection = cc.webConnectionState?.();
    if (disposed || boundary.current().scope !== namespace || boundary.current().connectionGeneration !== initial.connectionGeneration
      || (connection && (!connection.open || String(connection.epoch) !== initial.connectionGeneration))) {
      loseScope(); throw new Error('Thread scope unavailable');
    }
  }
  const request = async (payload, passive = false, filingOnly = false, listTicket = null) => {
    const started = boundary.current();
    const showRequest = payload.type === 'thread_ledger.thread.show';
    const factsTicket = showRequest && !filingOnly ? ++factsShowEpoch : null;
    const filingTicket = showRequest ? ++filingShowEpoch : null;
    try {
      if (payload.type === 'thread_ledger.thread.list') {
        const reply = await (readList ? readList(initial, passive, listTicket) : cc.threadList(namespace, payload.view, ...(passive ? ['refresh'] : [])));
        assertConnection(); return reply;
      }
      if (payload.type === 'thread_ledger.thread.show') {
        const selection = boundary.current();
        const result = await cc.threadShow(namespace, payload.thread_id, 'composite_v2', ...(filingOnly ? ['refresh'] : []));
        assertConnection();
        if (readDenied(result)) throw result;
        const decoded = decodeThreadShow(result, payload.thread_id);
        const now = boundary.current();
        const selected = now.threadId === payload.thread_id && now.selectionGeneration === selection.selectionGeneration;
        if (!disposed && !addressedRoute && selected && filingTicket >= filingBindingTicket && decoded?.merged_into) {
          revokeHistory(payload.thread_id);
          void checkCombined(payload.thread_id, decoded);
          return result;
        }
        if (!disposed && selectionObserved && selected && filingTicket >= filingBindingTicket
          && ((result?.type === 'thread_ledger.thread.show.ok' && result.thread_id === payload.thread_id && result.state === 'unregistered')
            || decoded?.merged_into || (decoded && decoded.canonical_thread_id !== payload.thread_id))) {
          revokeHistory(payload.thread_id);
          return result;
        }
        const signature = filingBindingKey(decoded);
        if (selected) {
          if (filingTicket < filingBindingTicket && signature !== filingBinding) throw new Error('Thread binding changed');
          if (filingTicket >= filingBindingTicket) {
            if (filingBinding !== null && signature !== filingBinding) {
              if (native) session.clearExchanges();
              session.invalidateFiling(payload.thread_id); clearSummary(payload.thread_id);
            }
            filingBinding = signature; filingBindingTicket = filingTicket;
            const previousQuestions = questionMembership(questionShow);
            questionShow = decoded ? result : null;
            // Keep the existing note mounted during revalidation only when
            // the accepted binding and the entire projection are unchanged.
            const unchanged = recapShow?.rolling?.recap
              && JSON.stringify(recapShow.rolling.recap) === JSON.stringify(questionShow?.rolling?.recap);
            recapShow = filingTicket === filingShowEpoch && signature && signature === recapBinding
              && (filingOnly || unchanged) ? questionShow : null;
            if (selectedAuthorized(payload.thread_id)) {
              publishSummary();
              if (previousQuestions !== questionMembership(questionShow)) void refreshQuestions();
            }
          }
        }
        // Ledger filing refresh uses the authorized contextual read without
        // changing the composer's captured send capability or detail facts.
        if (filingOnly) return result;
        const binding = await chat.resolve(payload.thread_id, result, () => {
          assertConnection();
          const active = boundary.current();
          return active.threadId === payload.thread_id && active.selectionGeneration === selection.selectionGeneration
            && factsTicket === factsShowEpoch && filingTicket === filingBindingTicket;
        });
        const current = boundary.current();
        if (!disposed && current.threadId === payload.thread_id && current.selectionGeneration === selection.selectionGeneration
          && !(factsAcceptedShow && factsAcceptedShow.ticket > factsTicket)) {
          if (filingTicket < filingBindingTicket && signature !== filingBinding) throw new Error('Thread binding changed');
          const eligible = boundary.applyShow(result), { lead, record } = boundary.current();
          if (factsTicket === factsShowEpoch) {
            const prior = factsAcceptedShow?.reply;
            if (prior && (prior.append_protocol !== result.append_protocol
              || prior.lead?.stream_id !== result.lead?.stream_id || prior.lead?.generation !== result.lead?.generation
              || prior.chat?.stream_id !== result.chat?.stream_id || prior.chat?.generation !== result.chat?.generation
              || prior.append_target?.stream_id !== result.append_target?.stream_id
              || prior.append_target?.generation !== result.append_target?.generation)) session.invalidateDetailFacts();
            factsAcceptedShow = decoded ? { reply: result, ticket: factsTicket } : null;
          }
          // Only a fresh, authorized ledger route can retire the native face.
          // Once shown, pin that lead even for V2, whose append target is null.
          const switchRoute = !change && eligible && binding.change && (native || !selectionObserved)
            && leadChange(payload.thread_id, binding.change);
          if (switchRoute) {
            change = binding.change;
            native = false; selectionLocked = false; selectionObserved = false;
            onBinding?.(payload.thread_id, null);
          }
          if (change && (!currentChange() || change.lead.stream_id !== binding.change?.lead.stream_id
            || change.lead.generation !== binding.change?.lead.generation
            || change.prior.stream_id !== binding.change?.prior.stream_id
            || change.prior.generation !== binding.change?.prior.generation)) selectionLocked = true;
          if (!selectionObserved) {
            selectionObserved = true;
            selectionRecord = record;
            if (lead) selectionLead = { ...lead };
          }
          if (!eligible || record !== selectionRecord || (!record && (!lead || !selectionLead
            || selectionLead.stream_id !== lead.stream_id || selectionLead.generation !== lead.generation))) selectionLocked = true;
          if (addressedRoute) {
            const route = replyRoute(decoded, payload.thread_id);
            if (JSON.stringify(route) !== JSON.stringify(addressedRoute)) selectionLocked = true;
          }
          lastShow = result;
          if (switchRoute) activeComposer?.reveal();
          if (!change) native ||= binding.native || !!binding.change;
          if (native) {
            selectionLocked = true;
            onBinding?.(payload.thread_id, binding.chat, result.promise_receipts);
          }
          if (filingTicket === filingShowEpoch && questionShow === result) {
            const verified = native ? binding.chat : !result.chat && !binding.change;
            recapBinding = verified ? signature : null;
            recapShow = recapBinding ? result : null;
            if (result.rolling?.recap) publishSummary();
          }
        }
        return result;
      }
      if (payload.type === 'thread_ledger.timeline') {
        const result = await cc.threadTimeline(namespace, payload.thread, payload.after_key || null, true);
        assertConnection();
        if (readDenied(result)) throw result;
        if (native) await checkScope();
        return result;
      }
      throw new Error('Unsupported thread read');
    } catch (error) {
      const now = boundary.current();
      const superseded = started.threadId !== now.threadId || started.selectionGeneration !== now.selectionGeneration;
      // An earlier contextual read may finish after a newer authorized show.
      // Its result must not revoke the newer read's facts or selection.
      const olderShow = factsTicket !== null && factsAcceptedShow?.ticket > factsTicket;
      if (!disposed && !superseded && !olderShow && (filingTicket === null || filingTicket >= filingBindingTicket)) {
        // Keep the question controller intact on a failed refresh. A late
        // success from an older request cannot restore this revision.
        if (showRequest && filingTicket === filingShowEpoch && now.threadId === payload.thread_id) {
          recapShow = null;
          publishSummary();
        }
        if (factsTicket !== null && factsTicket === factsShowEpoch) {
          factsAcceptedShow = null; session.invalidateDetailFacts();
        }
        if (readDenied(error) && now.threadId && (payload.thread_id ?? payload.thread) === now.threadId)
          revokeHistory(now.threadId);
        let currentScope = null;
        try { currentScope = await cc.threadScopeGet(); } catch (_) {}
        if (!currentScope || currentScope.namespace !== namespace
          || currentScope.connectionGeneration !== initial.connectionGeneration) loseScope();
      }
      throw error;
    }
  };
  function refresh(state, { filingOnly = false } = {}) {
    if (disposed || !view) return;
    if (addressedRoute) {
      if (state.denied) {
        if (addressedDelivery) { addressedDelivery.replaceChildren(); addressedDelivery.hidden = true; }
        void activeComposer?.dispose();
        host.textContent = 'Thread unavailable. Your draft is saved.';
      } else if (addressedDelivery) {
        renderLedgerDelivery(addressedDelivery, state.history, sends, state.latestAccepted);
        images.hydrate(addressedDelivery);
        activeComposer?.historyRendered(addressedDelivery);
      }
      return;
    }
    if (!state.selected && boundary.current().threadId) { boundary.select(null); lastShow = null; clearSummary(); }
    if (state.selected && selectedAuthorized(state.selected) && summaryBinding !== filingBinding) {
      summaryBinding = filingBinding; void summarySession.load(); void refreshQuestions(); void refreshCatalog();
    }
    const rows = state.list.slice();
    // Only the detail face can use this placeholder. It never enters the
    // browser, destination list or outbox, and show still owns authority.
    if (state.selected && !rows.some(row => row.id === state.selected)) {
      rows.push({ id: state.selected, title: '' });
    }
    const combined = state.denied && combinedSource === state.selected ? combinedLink : null;
    const hue = state.context?.hue || 'neutral';
    const markHue = state.selected ? onFiling?.(state.selected, hue) ?? hue : 'neutral';
    view.update(rows.map(row => row.id !== state.selected ? row : {
      ...row, ...(state.context || {}),
      ...(state.error && !state.context ? { subtitle: '', lane: '' } : {}),
      ...summaryModel(state), hue: markHue, combined,
      title: combined ? 'Combined into ' + combined.title : state.context?.title || (state.error ? 'Thread unavailable' : row.title),
      linkedFrom: state.context && lastShow?.linked_from,
      canLink: state.context && selectionRecord && opening.canLink(),
      history: native ? state.history.filter(row => !homeEntry(row, lastShow?.stream_id)) : state.history,
      sends, latestAccepted: state.latestAccepted,
      historyError: !!state.error && !combined,
      historyRevoked: state.denied, historyPosition: state.cachedPosition, hasOlder: state.hasOlder, loadingOlder: state.loading,
    }), { filingOnly });
    if (state.selected && selectedAuthorized(state.selected)) onSummary?.(state.selected, summaryModel(state), summaryActions);
  }
  session = createFixtureReadAdapter({ request, env, onChange: refresh, getInventory, filings: filingsFor?.(initial),
    cache: cacheFor?.(initial), ownsCache,
    currentQuestions: () => questionRows.filter(q => questionIds(questionShow).includes(q.question_id)),
    onHistoryHidden() { actionEpoch++; },
    onSourceDenied(id, separate = false) {
      if (combinedSource && (id === combinedSource || id === combinedTarget)) stopRefresh();
      const reread = questionPending || (separate && questionRows.some(q => q.origin_thread_id === id));
      questionEpoch++; questionPending = null; actionEpoch++;
      questionRows = questionRows.filter(question => question.origin_thread_id !== id);
      if (reread) void refreshQuestions(true);
    },
    onScopeLost: loseScope, onSelectionLost(id) { if (boundary.current().threadId === id) revokeHistory(id); },
    requestList: readList && ((ticket, passive) => request({ type: 'thread_ledger.thread.list', view: 'open_attention' }, passive, false, ticket)),
    factsCurrent(reply, threadId) {
    const current = boundary.current();
    const connection = cc.webConnectionState?.();
    return !disposed && factsAcceptedShow?.reply === reply && current.threadId === threadId && current.scope === namespace
      && (!connection || (connection.open && String(connection.epoch) === initial.connectionGeneration))
      && current.connectionGeneration === initial.connectionGeneration;
  } });
  function mountComposer(hostNode, thread, _drafts, conversation) {
    let closed = false, composer = null;
    const threadId = thread.id, ready = selectedReady;
    const refreshHistory = () => { void session.refreshLatest(); };
    let started = false;
    const activate = async () => {
      if (started) return;
      if (closed || disposed || boundary.current().threadId !== threadId) return;
      if (native || (addressedRoute && (selectionLocked || !lastShow))) {
        if (addressedRoute) hostNode.textContent = 'Thread unavailable. Your draft is saved.';
        else hostNode.hidden = true;
        return;
      }
      started = true;
      hostNode.hidden = false;
      const readCurrent = boundary.captureRead();
      const confirmationReads = new Map();
      const latestRead = () => session.snapshot().latestRequested;
      const onConfirmed = (id, position) => { if (!confirmationReads.has(id)) confirmationReads.set(id, position); };
      let writeCapability = null;
      try { if (!selectionLocked) writeCapability = boundary.capture(); } catch (_) {}
      const outbox = createThreadOutbox({ store: scopedStore, scope: namespace, clientId: 'web-profile' });
      const canWrite = (capability, intent) => !selectionLocked && capability?.isCurrent(intent) === true
        && (!change || !!currentChange());
      const actions = createThreadActions({ outbox, isCurrent: intent => canWrite(writeCapability, intent),
        captureWrite: () => { const captured = writeCapability; return intent => canWrite(captured, intent); },
        isCurrentRead: readCurrent, allowDetachedReceipts: true, latestRead, onConfirmed, nextId: () => env.crypto.randomUUID(),
        online: () => env.navigator?.onLine !== false,
        transport(prefix, payload) {
          const { thread_id, original_request_id, request_id } = payload;
          switch (prefix) {
            case 'thread_ledger.thread.append.v1':
            case 'thread_ledger.thread.append.v2': return cc.threadAppend(namespace, payload);
            case 'thread_ledger.thread.append.status': return cc.threadStatus(namespace, thread_id, original_request_id, request_id);
            case 'thread_ledger.thread.append.status.v2': return cc.threadStatusV2(namespace, thread_id, original_request_id, request_id);
            case 'thread_ledger.thread.pending.v2': return cc.threadPending(namespace, thread_id, request_id, payload.after_key);
            default: throw new Error('Unsupported thread command');
          }
        } });
      const selectedState = session.snapshot();
      const composerThread = selectedState.error && !selectedState.context ? { ...thread, title: 'Thread unavailable' } : thread;
      const mounted = await conversation.composeLedger(hostNode, { thread: composerThread, outbox, draftQueue, actions, env, pictures: pagePictures(env, namespace, threadId), recorderOptions, confirmationReads, latestRead,
        leadChange: change ? currentChange : null, transcriptHost: addressedVoice,
        recordEnabled: selectionRecord, cc: media, mediaEnabled: selectionRecord && lastShow?.media_protocol === 'thread_media_v1',
        pendingEnabled: selectionRecord || (selectedState.context && lastShow?.pending_protocol === 'composite_v2'),
        onSends(next) {
          if (closed || disposed || !readCurrent()) return;
          onDeliveryStates(next);
          if (sends.size === next.size && [...next].every(([id, turn]) => {
            const prior = sends.get(id);
            return prior && prior.local === turn.local && prior.happenedAt === turn.happenedAt && prior.confirmedAfter === turn.confirmedAfter && prior.sendState === turn.sendState
              && prior.receiptCaption === turn.receiptCaption && prior.optimisticId === turn.optimisticId;
          })) return;
          sends = next;
          refresh(session.snapshot());
        },
        onReply: refreshHistory, onSaved: refreshHistory, onDelivery,
        isCurrent: () => canWrite(writeCapability), isCurrentRead: readCurrent, acquirePreparation,
        getShow: async () => {
          if (!readCurrent() || selectionLocked) throw new Error('Thread unavailable');
          try {
            await session.readShow(threadId);
          } catch (error) {
            if (change) writeCapability = null;
            throw error;
          }
          if (!readCurrent()) throw new Error('Thread unavailable');
          if (selectionLocked) {
            writeCapability = null; throw new Error('Thread destination changed. Reselect the thread.');
          }
          try { writeCapability = boundary.capture(); } catch (_) { writeCapability = null; }
          if (!writeCapability?.isCurrent() || !lastShow) throw new Error('Thread unavailable');
          return lastShow;
        },
        makeIntent: (id, input, show, decision, media, requestId) => {
          const intent = { thread_id: id, request_id: requestId || env.crypto.randomUUID(), input, ...media, ...(decision && {closed_decision: decision}) };
          return selectionRecord ? threadRecordAppend(intent) : { ...intent, expected_lead: { ...show.append_target } };
        } });
      if (closed || disposed || !readCurrent()) { actions.invalidate(); await mounted.dispose(); }
      else {
        composer = { async dispose() { actions.invalidate(); await mounted.dispose(); },
          async refreshStatuses() { await mounted.refreshStatuses(); },
          setPlaceholder: mounted.setPlaceholder, recording: mounted.recording, cancelRecording: mounted.cancelRecording,
          historyRendered(node) { mounted.historyRendered(node, session.snapshot().latestAccepted); } };
        if (host.ownerDocument.activeElement === host.ownerDocument.body && !host.closest('[hidden]'))
          hostNode.querySelector('[data-next-message]')?.focus();
      }
    };
    const reveal = () => void ready.then(activate).catch(() => {
      if (!closed && !disposed) hostNode.textContent = 'Thread draft unavailable.';
    });
    reveal();
    const control = { reveal, async dispose() { closed = true; if (activeComposer === control) activeComposer = null; await composer?.dispose(); },
      async refreshStatuses() { await composer?.refreshStatuses?.(); },
      setPlaceholder(value) { composer?.setPlaceholder?.(value); },
      recording() { return composer?.recording?.(); },
      cancelRecording() { return composer?.cancelRecording?.(); },
      historyRendered(node) { composer?.historyRendered?.(node); } };
    activeComposer = control; return control;
  }
  const markers = promiseMarkers(cc, env);
  function selectThread(id) {
      stopRefresh(); markers.clear(); sends = new Map(); native = false; change = null;
      selectionLead = null; selectionRecord = false; selectionObserved = false; selectionLocked = false; preparationTail = Promise.resolve();
      factsShowEpoch++; factsAcceptedShow = null;
      filingBinding = null; filingBindingTicket = ++filingShowEpoch;
      boundary.select(id); lastShow = null; clearSummary(id);
      if (!id) { session.deselect(); selectedReady = Promise.resolve(); return; }
      const epoch = refreshEpoch;
      const cached = session.hasCachedPage(id);
      let showReady;
      if (cached) selectedReady = new Promise(resolve => { showReady = resolve; });
      const complete = Promise.resolve().then(() => session.select(id, showReady)).finally(() => {
        showReady?.(); scheduleRefresh(id, epoch);
      });
      if (!cached) selectedReady = complete;
  }
  if (addressedRoute) {
    host.replaceChildren();
    if (addressedVoice) {
      addressedDelivery = host.ownerDocument.createElement('div');
      addressedDelivery.className = 'assistant-thread-delivery';
      addressedDelivery.hidden = true; addressedVoice.append(addressedDelivery);
    }
    view = { destroy() { addressedDelivery?.remove(); return activeComposer?.dispose(); } };
    selectThread(initialThreadId);
    const thread = { id: initialThreadId, title: '' };
    void selectedReady.then(() => {
      if (!disposed && boundary.current().threadId === initialThreadId) {
        thread.title = session.snapshot().context?.title || 'Thread';
        mountComposer(host, thread, undefined, addressedConversation);
      }
    });
    return { invalidateFiling: id => session.invalidateFiling(id),
      recording: () => activeComposer?.recording(),
      cancelRecording: () => activeComposer?.cancelRecording(),
      destroy() {
        if (disposed) return; disposed = true; stopRefresh(); opening.dispose(); boundary.invalidate();
        session.destroy(); clearSummary();
        return Promise.resolve(view.destroy()).catch(() => {}).then(() => draftQueue.close()).finally(() => store.close());
      } };
  }
  view = mountThreads(host, { summaryActions, questionController, browseState: browseStateFor?.(initial), icons, switchFrom, onFullScreen, onNavigate, onSwitch, attachTranscriptScroll, onClose, opening: opening.node, onLink: opening.setSource, conversation: {
      actions: { historyRendered(node) { activeComposer?.historyRendered(node); } },
      extras: { paintMedia(node, entries) {
        hydrateDesignPreviews(node, fetchBlob);
        images.hydrate(node);
        node.ownerDocument.defaultView?.PentacleChatView?.hydrateVideoAttachments(node);
        markLinks(node);
        markers.showHistory(node, 'thread', boundary.current().threadId, entries);
      } },
    },
    onHistoryPosition: (id, position) => session.rememberPosition(id, position),
    mountDraftComposer: mountComposer, composerNote: '', onOlder: () => { void session.loadOlder(); },
    onOrder: scheduleBrowse,
    onSelect: selectThread });
  let notificationKey = '', pendingKey = '';
  const unsubscribeQuestions = questionController?.()?.subscribe?.(snapshot => {
    const visible = (snapshot?.list || []).filter(item => !['sent', 'answered', 'closed'].includes(item.state?.phase));
    const next = JSON.stringify(visible.map(item => [item.id, item.notification?.notification_id, item.title, item.card?.design?.revision_id]));
    if (pendingKey !== next) {
      const changed = pendingKey !== '';
      pendingKey = next;
      view.updatePending();
      if (changed && !boundary.current().threadId && session.snapshot().list.some(row => row.rolling)) void refreshReview();
    }
    const ids = new Set(questionIds(questionShow));
    const key = JSON.stringify(visible.filter(item => ids.has(item.id)).map(item => [item.id,
      item.notification?.notification_id, item.notification?.question?.state, item.card?.design?.revision_id]).sort());
    if (key === notificationKey) return;
    const prior = notificationKey; notificationKey = key;
    if (prior && ids.size && selectedAuthorized(boundary.current().threadId)) {
      questionEpoch++; questionPending = null; void refreshQuestions(true);
    }
  }) || (() => {});
  const unsubscribeInventory = subscribeInventory(() => {
    if (disposed) return;
    const current = boundary.current();
    const connection = cc.webConnectionState?.();
    if (current.scope !== namespace || current.connectionGeneration !== initial.connectionGeneration
      || (connection && (!connection.open || String(connection.epoch) !== initial.connectionGeneration))) {
      loseScope(); return;
    }
    session.refreshInventory({ invalidateFacts: !getInventory().inventoryCurrent });
  });
  function refreshOnFocus() {
    if (combinedSource && !disposed && !host.ownerDocument.hidden) { void checkCombined(combinedSource); return; }
    if (!disposed && !host.ownerDocument.hidden && boundary.current().threadId) {
      const read = native ? session.refreshLatest({ refreshShow: true }) : session.refreshFiling();
      void read.then(() => { void summarySession.load(); void refreshQuestions(); }).catch(() => {});
    }
  }
  host.ownerDocument.addEventListener('visibilitychange', refreshOnFocus);
  host.ownerDocument.defaultView?.addEventListener('focus', refreshOnFocus);
  if (session.hasCachedList()) refresh(session.snapshot());
  const openedCachedThread = initialThreadId && session.hasCachedPage(initialThreadId);
  if (openedCachedThread) {
    refresh({ ...session.snapshot(), selected: initialThreadId });
    view.open(initialThreadId);
  }
  await loadList();
  if (!disposed && initialThreadId && !openedCachedThread && !boundary.current().threadId && !session.snapshot().error) {
    refresh({ ...session.snapshot(), selected: initialThreadId });
    view.open(initialThreadId);
  }
  if (!switchFrom && !initialThreadId) scheduleBrowse();
  void opening.restore().then(() => { if (boundary.current().threadId) refresh(session.snapshot()); });
  return { refreshReview, invalidateFiling: id => session.invalidateFiling(id), rememberPosition: () => view.rememberHistoryPosition(), destroy() {
    if (disposed) return; view.rememberHistoryPosition(); disposed = true; unsubscribeQuestions(); unsubscribeInventory(); stopRefresh(); markers.clear(); opening.dispose(); boundary.invalidate();
    host.ownerDocument.removeEventListener('visibilitychange', refreshOnFocus);
    host.ownerDocument.defaultView?.removeEventListener('focus', refreshOnFocus);
    session.destroy();
    clearSummary();
    const cleanup = view.destroy();
    return Promise.resolve(cleanup).catch(() => {}).then(() => draftQueue.close()).finally(() => store.close());
  } };
}
module.exports = { mountThreadPanel };
