'use strict';

// Ledger delivery behind the Chat pane's own editor, with its authorized outbox and actions.
const { createThreadRecordRecovery } = require('./thread_record_recovery');
const { threadMedia, closedDecision } = require('../../pentacle-chat-core/src/services/threadRecord.ts');
const { mountDeliveryRow, mountDeliveryWorking } = require('./delivery_controls');
const { ALREADY_SENDING, DRAFT_CHANGED } = require('./draft_claim');
const { createDraftPictures } = require('./draft_records');

async function mountLedgerComposer(host, { compose, thread, outbox, draftQueue, actions, makeIntent, getShow, isCurrent, isCurrentRead = isCurrent,
  leadChange, transcriptHost,
  cc, mediaEnabled = false, recordEnabled = false, pendingEnabled = false, onSends = () => {}, onSaved = () => {}, onReply = () => {}, onDelivery = () => {}, acquirePreparation = async () => () => {}, env = host.ownerDocument.defaultView, pictures = createDraftPictures(env), recorderOptions, confirmationReads, latestRead }) {
  if (typeof compose !== 'function' || !thread?.id || !outbox || !draftQueue || !actions || typeof makeIntent !== 'function' || typeof getShow !== 'function'
      || typeof isCurrent !== 'function' || typeof isCurrentRead !== 'function' || typeof acquirePreparation !== 'function') throw new TypeError('Thread composer dependencies required');
  const draft = await draftQueue.load(thread.id, outbox);
  const restored = await actions.restore(thread.id);
  let resumedIntent = null;
  if (draft.resumeId) {
    const prior = (await outbox.records.list(thread.id)).find(item => item.intent.request_id === draft.resumeId);
    if (prior?.state !== 'draft' || prior.intent.input !== draft.text) throw new Error('Draft no longer available');
    resumedIntent = prior.intent;
  }
  // The messages this device holds, once a picture may have left with one. Their pictures leave the draft.
  async function storedMessages() {
    if (!pictures.carried()) return [];
    const rows = await outbox.records?.list(thread.id).catch(() => []) ?? [];
    const ids = rows.filter(row => row.state !== 'draft').map(row => row.intent.request_id);
    pictures.left(ids);
    return ids;
  }
  await storedMessages();
  if (isCurrentRead() !== true) throw new Error('Thread scope unavailable');
  const drafts = new Map([[`thread:${thread.id}`, { text: draft.text ?? '', version: 0, pictures }]]);
  const transcript = transcriptHost || host.parentElement?.querySelector('.threads-history');
  const ownVoice = transcriptHost ? null : host.ownerDocument.createElement('div'), claim = draftQueue.claim(thread.id);
  if (ownVoice) ownVoice.className = 'voice-host';
  const composer = compose({ host, transcript: transcriptHost || (transcript ? ownVoice : undefined), cc, streamId: mediaEnabled ? `thread:${thread.id}` : '', draftKey: `thread:${thread.id}`, drafts,
    placeholder: `Message ${thread.title}`, env, recorderOptions, submitText: submit,
    submitMedia: mediaEnabled ? submit : undefined, claimSubmission: claim.take, onClaimUnavailable: settleDuplicate, onImagesChanged: () => update(), onSavedImageRemoved: () => changed() });
  if (ownVoice) transcript?.append(ownVoice);
  const input = host.querySelector('[data-next-message]');
  const send = host.querySelector('[data-next-send]');
  const status = host.ownerDocument.createElement('span'); status.setAttribute('aria-live', 'polite');
  const recovery = host.ownerDocument.createElement('div'); recovery.setAttribute('aria-label', 'Pending thread inputs');
  recovery.className = 'thread-recovery';
  const saveAgain = host.ownerDocument.createElement('button'); saveAgain.type = 'button'; saveAgain.textContent = 'Save draft';
  status.className = 'next-working';
  host.append(status, saveAgain, recovery);
  const sendAction = async event => {
    const button = event.target.closest('.slot-chat-send-retry,.slot-chat-send-discard');
    if (!button || button.disabled || !records) return;
    button.disabled = true;
    try { await records.act(button.dataset.optimisticId, button.matches('.slot-chat-send-discard')); }
    catch {
      if (readable()) { intentError = 'Could not remove the unsent message.'; announce(); }
    } finally { button.disabled = false; }
  };
  transcript?.addEventListener('click', sendAction);
  const working = mountDeliveryWorking(host, env);
  const onWorking = id => working.update(id);
  const recordHost = host.ownerDocument.createElement('div'); recordHost.className = 'thread-recovery';
  let records;
  // The stored revision a Send takes. None is left once a message has taken it.
  let pending = draft.version ? Promise.resolve(draft.version) : null, disposed = false, sending = false, storageFailed = draft.failed === true;
  let draftVersion = 0, attemptedVersion = -1, sendGeneration = 0, intentError = '';
  let submittingVersion;
  let voiceHandoff;
  const turnStates = new Map(restored.map(item => [item.intent.request_id, item.state]));
  let statusChecks = new Map(), recoveryRevision = 0;
  function announce() {
    const states = [...turnStates.values()];
    if (storageFailed) status.textContent = 'Draft could not be saved.';
    else if (intentError) status.textContent = intentError;
    else if (states.some(value => value === 'unresolved')) status.textContent = 'Delivery unresolved.';
    else if (states.some(value => value === 'pending')) status.textContent = 'Pending.';
    else if (states.some(value => value === 'admitted')) status.textContent = 'Admitted.';
    else if (states.some(value => value === 'delivered')) status.textContent = 'Delivered.';
    else if (states.some(value => value === 'not_delivered')) status.textContent = 'Not delivered.';
    else if (states.some(value => value === 'failed_after_delivery')) status.textContent = 'Delivery failed after admission.';
    else if (states.some(value => value === 'refused_stale_lead')) status.textContent = 'Not sent: thread lead changed.';
    else if (states.some(value => value === 'answered')) status.textContent = 'Answered.';
    else if (states.some(value => value === 'unstarted')) status.textContent = 'Unsent draft.';
    else status.textContent = '';
    if (sending && !status.textContent) status.textContent = 'Sending';
  }
  if (restored.some(item => ['pending', 'admitted', 'delivered'].includes(item.state))) status.textContent = 'Pending.';
  const usable = () => !disposed && isCurrent() === true;
  const readable = () => !disposed && isCurrentRead() === true;
  async function refreshRecovery() {
    const ticket = ++recoveryRevision;
    const saved = await actions.restore(thread.id);
    if (readable() && ticket === recoveryRevision) renderRecovery(saved, true);
  }
  function renderRecovery(items, refresh = false) {
    const rowRevision = ++recoveryRevision;
    recovery.replaceChildren(); statusChecks = new Map();
    const hasSuccessor = new Set(items.map(item => item.intent.retry_of).filter(Boolean));
    for (const item of items) {
      if (hasSuccessor.has(item.intent.request_id)) { turnStates.set(item.intent.request_id, 'superseded'); continue; }
      const unstarted = item.started === false && item.state === 'pending';
      turnStates.set(item.intent.request_id, unstarted ? 'unstarted' : item.state);
      if (!['pending', 'admitted', 'delivered', 'failed_after_delivery', 'not_delivered', 'refused_stale_lead'].includes(item.state)) continue;
      const delivery = mountDeliveryRow(recovery, { id: item.intent.request_id, text: item.intent.input });
      const { row, button: action } = delivery;
      let mode = unstarted ? 'resume' : 'check', proof = null;
      function setState(state, unresolved = false) {
        const labels = {
          unstarted: ['Unsent draft', 'Saved on this device'], resumed: ['Draft restored', 'Unsent'],
          pending: ['Pending', 'Delivery unknown'], admitted: ['Pending', 'Waiting for delivery'],
          delivered: ['Delivered', 'Waiting for a reply'], not_delivered: ['Not delivered', `Original message · ${thread.title}`],
          refused_stale_lead: ['Refused', 'Request declined'], failed_after_delivery: ['Failed after delivery', 'No reply received'],
          answered: ['Settled', 'Reply received'],
        };
        const pair = labels[unresolved ? 'pending' : state] || labels.pending;
        mode = state === 'unstarted' ? 'resume' : state === 'not_delivered' && !unresolved && proof && !hasSuccessor.has(item.intent.request_id)
          ? 'retry' : ['refused_stale_lead', 'failed_after_delivery', 'answered', 'resumed'].includes(state) ? '' : 'check';
        delivery.update({ heading: pair[0], detail: pair[1], label: mode ? mode === 'resume' ? 'Resume' : mode === 'retry' ? 'Retry' : 'Check status' : '' });
      }
      setState(unstarted ? 'unstarted' : item.state);
      const checkStatus = async () => {
        if (!readable() || action.disabled || unstarted) return; action.disabled = true; proof = null;
        try {
          const result = await actions.reconcile(thread.id, item.intent.request_id);
          if (!readable() || rowRevision !== recoveryRevision) return;
          proof = result; const state = result.state.state, unresolved = result.response?.state === 'unknown';
          turnStates.set(item.intent.request_id, unresolved ? 'unresolved' : state); announce(); setState(state, unresolved);
          if (!unresolved && ['answered', 'not_delivered', 'failed_after_delivery'].includes(state)) statusChecks.delete(item.intent.request_id);
          if (!unresolved && state === 'answered') { row.remove(); onReply(item.intent.request_id); }
        } catch (_) { if (readable() && rowRevision === recoveryRevision) { turnStates.set(item.intent.request_id, 'unresolved'); announce(); setState('pending', true); } }
        finally { if (readable()) action.disabled = false; }
      };
      const retryNow = async () => {
        if (!usable() || !proof || sending) return; action.disabled = true; sending = true; update();
        const generation = ++sendGeneration; let nextId = null, committed = false, release = () => {};
        try {
          release = await acquirePreparation();
          const show = await getShow(thread.id); if (!usable()) throw new Error('Thread scope unavailable');
          const next = makeIntent(thread.id, item.intent.input, show); nextId = next.request_id;
          const result = await actions.retry({ threadId: thread.id, originalRequestId: item.intent.request_id, newRequestId: nextId,
            statusRequestId: proof.statusRequestId, response: proof.response, show, fresh: true, confirmed: true,
            onCommitted() { committed = true; turnStates.set(nextId, 'unstarted'); announce();
              if (sendGeneration === generation) { sending = false; update(); } },
            onStarted() { void refreshRecovery().catch(() => {}); }, onHandoff() { release(); } });
          if (readable()) { turnStates.set(nextId, result.state); announce(); if (result.state === 'answered') onReply(nextId); }
        } catch (_) { if (readable() && committed) { turnStates.set(nextId, 'unresolved'); announce(); } }
        finally {
          release();
          if (nextId && readable()) { try { await refreshRecovery(); } catch (_) {} }
          if (sendGeneration === generation) sending = false; if (readable()) { action.disabled = false; update(); }
        }
      };
      action.addEventListener('click', () => {
        if (mode === 'check') { void checkStatus(); return; }
        if (mode === 'retry') { void retryNow(); return; }
        if (mode !== 'resume' || !readable()) return;
        if (input.value) { intentError = 'A newer draft is already open.'; announce(); return; }
        resumedIntent = item.intent; composer.setText(item.intent.input); draftVersion++; attemptedVersion = -1;
        intentError = ''; setState('resumed'); update();
      });
      if (!unstarted && ['pending', 'admitted', 'delivered'].includes(item.state)) statusChecks.set(item.intent.request_id, checkStatus);
      if (refresh && !unstarted && mode === 'check') void checkStatus();
    }
    announce();
  }
  // The thread changed after the read behind this Send and nothing was saved.
  // Read it again and submit the same request once more.
  async function followConflict(result) {
    if (result?.state !== 'draft' || !result.conflict || !usable()) return result;
    const release = await acquirePreparation();
    try {
      const show = await getShow(thread.id);
      return await actions.retryRecord({ intent: result.intent, show, fresh: true, confirmed: true,
        onStarted: () => { void records.reload().catch(() => {}); }, onHandoff: release });
    } finally { release(); }
  }
  async function retryRecord(intent) {
    if (!usable() || sending) return;
    sending = true; intentError = ''; update();
    let release = () => {};
    try {
      release = await acquirePreparation();
      const show = await getShow(thread.id);
      if (!usable()) throw new Error('Thread unavailable');
      const result = await followConflict(await actions.retryRecord({ intent, show, fresh: true, confirmed: true,
        onStarted: () => { void records.reload().catch(() => {}); }, onHandoff: () => release() }));
      if (readable() && result.state === 'answered') onReply(intent.request_id);
      else if (readable() && result.state === 'saved') onSaved();
    } catch (_) {
      if (readable()) { intentError = 'Could not retry. Check the thread and try again.'; announce(); }
    }
    finally {
      release(); sending = false;
      if (readable()) { announce(); update(); await records.reload().catch(() => {}); }
    }
  }
  if (outbox.records && pendingEnabled) {
    recordHost.setAttribute('aria-live', 'polite');
    host.append(recordHost);
    // Allow status checks after a manual reassignment, never background replay.
    records = createThreadRecordRecovery({ host: recordHost, threadId: thread.id, records: outbox.records, actions,
      getShow: leadChange ? undefined : getShow, confirmationReads, latestRead,
      readable, writable: () => recordEnabled && usable() && !sending, retry: retryRecord, onSends, onWorking, onReply,
      resume: intent => {
        if (!usable() || sending || input.value || composer.snapshot().attachmentCount) return;
        composer.setText(intent.input); composer.setSavedImages(intent.attachments);
        resumedIntent = intent; draftVersion++; intentError = ''; saveCurrent();
      } });
    void records.refresh().catch(() => {});
  }
  let notice, restore, restoring = false;
  const transition = leadChange?.();
  if (transition) {
    notice = host.ownerDocument.createElement('div'); notice.className = 'thread-recovery';
    const row = host.ownerDocument.createElement('div'); row.className = 'thread-recovery-card';
    row.textContent = transition.name + ' is now leading this thread.';
    notice.append(row); host.append(notice);
    if (transition.text) {
      restore = host.ownerDocument.createElement('button'); restore.type = 'button';
      restore.textContent = 'Restore draft'; row.append(restore);
      restore.onclick = async () => {
        if (restoring || restore.disabled || !usable() || sending || input.value) return;
        const version = draftVersion;
        restoring = true; restore.disabled = true;
        let release;
        try {
          release = await acquirePreparation();
          await getShow(thread.id);
          if (!usable() || sending || input.value || composer.snapshot().attachmentCount || version !== draftVersion
            || leadChange()?.text !== transition.text) return;
          composer.setText(transition.text); changed(); restore.remove(); input.focus();
        } catch (_) {
          if (readable()) { intentError = 'Could not restore draft. Reopen the thread.'; announce(); }
        } finally { restoring = false; release?.(); if (readable()) update(); }
      };
    }
  }
  host.append(composer.element);
  renderRecovery(restored, true);
  const update = () => { send.disabled = !usable() || sending || attemptedVersion === draftVersion || storageFailed || (!input.value.trim() && !composer.snapshot().attachmentCount && !resumedIntent?.attachments);
    if (notice && !usable()) notice.remove();
    else if (notice && !notice.parentNode) host.insertBefore(notice, composer.element);
    if (restore) restore.disabled = restoring || !usable() || sending || !!input.value || !!composer.snapshot().attachmentCount;
    saveAgain.hidden = !storageFailed; saveAgain.disabled = !readable(); };
  const saveCurrent = () => {
    if (!readable()) { storageFailed = true; announce(); update(); return; }
    const value = input.value, localVersion = draftVersion;
    const id = resumedIntent?.type === 'thread_ledger.thread.append.v2' ? resumedIntent.request_id : undefined;
    pending = draftQueue.save(thread.id, value, id, composer.savedImages(),
      () => localVersion !== draftVersion && localVersion !== submittingVersion);
    pending.then(() => {
      if (localVersion === draftVersion) { storageFailed = false; if (!disposed) {
        announce(); update();
      } } },
    () => { if (localVersion === draftVersion) { storageFailed = true; if (!disposed) { announce(); update(); } } });
    update();
  };
  const changed = () => { resumedIntent = null; draftVersion++; intentError = ''; saveCurrent(); };
  composer.setSavedImages(draft.attachments ?? resumedIntent?.attachments);
  async function settleDuplicate() {
    const revision = draftVersion, settled = claim.settled();
    intentError = ALREADY_SENDING; announce();
    try {
      const version = await pending;
      await settled;
      if (!readable() || draftVersion !== revision) return;
      if (intentError === ALREADY_SENDING) { intentError = ''; announce(); }
      const saved = await outbox.readDraftSnapshot(thread.id);
      if (!readable() || draftVersion !== revision) return;
      if (saved.version > version && !saved.text && !saved.attachments?.length) {
        composer.setText(''); composer.setSavedImages(); draftVersion++; pending = null; resumedIntent = null;
        onSaved(); void records?.reload().catch(() => {}); update();
      }
    } catch (_) { /* The original draft remains available for a later explicit send. */ }
  }
  async function submit(text, media, recordingId, consumeImages, claimed) {
    if (!usable() || sending || storageFailed || (!recordingId && attemptedVersion === draftVersion)
      || (!text.trim() && !media?.attachments && !resumedIntent?.attachments)) return false;
    const releaseDraft = recordingId ? () => {} : claimed || claim.take();
    if (!releaseDraft) { await settleDuplicate(); return false; }
    sending = true; intentError = ''; announce(); update();
    if (recordingId && recordEnabled) voiceHandoff = { id: recordingId, complete: consumeImages };
    const version = draftVersion, generation = ++sendGeneration;
    submittingVersion = version;
    const same = !media || JSON.stringify(threadMedia(media)) === JSON.stringify(threadMedia({ attachments: resumedIntent?.attachments }));
    const prior = resumedIntent?.input === text && !recordingId && same ? resumedIntent : null;
    let intent, result, record = false, committed = false, persisting = false, release = () => {};
    const delivery = left => onDelivery({ id: intent.request_id, left, result, clear: composer.isClear(recordingId), closeBox: composer.dispose });
    try {
      if (!recordingId && !prior && !pending) {
        // This box has stored no words of its own. Another one may have, and they are not replaced.
        const stored = await draftQueue.load(thread.id, outbox);
        if (draftVersion === version && stored.text) {
          composer.setText(stored.text); draftVersion++;
          pending = stored.version ? Promise.resolve(stored.version) : null;
        }
        if (draftVersion !== version) throw new Error(DRAFT_CHANGED);
        saveCurrent();
      }
      const persistedVersion = await pending;
      if (!usable()) throw new Error('Thread scope unavailable');
      release = await acquirePreparation();
      if (!usable()) throw new Error('Thread scope unavailable');
      const show = await getShow(thread.id);
      if (!usable()) throw new Error('Thread scope unavailable');
      const recordDraft = prior?.type === 'thread_ledger.thread.append.v2';
      if (recordDraft && !recordEnabled) throw new Error('Thread unavailable');
      const resumed = prior && !recordDraft ? prior : null;
      intent = resumed || makeIntent(thread.id, text, show, closedDecision(show, thread.id, recordDraft ? prior.closed_decision : undefined), media || (recordDraft ? threadMedia(prior) : undefined), recordingId);
      if (recordDraft) intent = { ...intent, request_id: prior.request_id };
      record = intent.type === 'thread_ledger.thread.append.v2';
      if (!recordingId) await storedMessages();
      if (!recordingId && consumeImages?.(intent.request_id) === false) throw new Error(DRAFT_CHANGED);
      const callbacks = {
        onBeforePersist() { persisting = true; },
        onCommitted() {
          committed = true; releaseDraft();
          if (!recordingId) pictures.left([intent.request_id]);
          else if (!record) consumeImages?.();
          if (!recordingId) { attemptedVersion = version; resumedIntent = null; }
          if (record) records.track(intent.request_id);
          else turnStates.set(intent.request_id, 'pending');
          if (!recordingId && readable() && draftVersion === version) { composer.setText(''); draftVersion++; pending = null; }
          if (sendGeneration === generation) { sending = false; update(); }
          announce();
          if (!record) void refreshRecovery().catch(() => {});
        },
        onStarted() { void (record ? records.reload() : refreshRecovery()).catch(() => {}); },
        onHandoff() { release(); delivery(true); },
      };
      result = resumed
        ? await actions.sendUnstarted({ threadId: thread.id, requestId: resumed.request_id, input: text, show, fresh: true,
          confirmed: true, ...callbacks })
        : await actions.send({ intent, show, fresh: true, draftVersion: recordingId ? undefined : persistedVersion, confirmed: true, ...callbacks });
      if (record) result = await followConflict(result);
      if (readable() && !record) { turnStates.set(intent.request_id, result.state); announce(); }
      if (result?.state === 'answered' && readable()) onReply(intent.request_id);
      else if (record && result?.state === 'saved' && readable()) onSaved();
    } catch (error) {
      if (error?.message === DRAFT_CHANGED) throw error;
      const stored = !committed && !recordingId && (await storedMessages()).includes(intent?.request_id);
      if (stored) committed = true;
      if (readable() && (stored || error?.code === 'draft_claimed')) {
        if (draftVersion === version) {
          composer.setSavedImages(); composer.setText(''); draftVersion++; pending = null; resumedIntent = null;
        }
        void records?.reload().catch(() => {});
        onSaved();
      } else if (readable() && !(committed && record)) {
        if (committed) turnStates.set(intent.request_id, 'unresolved');
        else if (persisting) intentError = 'Could not save input. Try again.';
        else intentError = 'Thread unavailable; reselect the thread.';
        announce();
      }
    }
    finally {
      release(); releaseDraft();
      if (!committed && voiceHandoff?.id === recordingId) voiceHandoff = null;
      if (committed && readable()) {
        try {
          if (record) await records.reload();
          else await refreshRecovery();
        } catch (_) { if (readable() && !record) { turnStates.set(intent.request_id, 'unresolved'); announce(); } }
      }
      if (sendGeneration === generation) sending = false;
      if (!disposed) { announce(); update(); }
      if (committed) delivery(false);
    }
    return committed && intent.request_id;
  }
  input.addEventListener('input', changed);
  saveAgain.addEventListener('click', saveCurrent); update();
  return { historyRendered(node, latestAccepted) {
    if (!voiceHandoff) return;
    const { id, complete } = voiceHandoff;
    const row = [...node.querySelectorAll('.slot-chat-row.is-user[data-thread-request-id]')].find(item => item.dataset.threadRequestId === id);
    const confirmedAfter = confirmationReads?.get(id);
    if (row || (confirmedAfter !== undefined && latestAccepted > confirmedAfter)) {
      voiceHandoff = null; complete?.();
    }
  }, setPlaceholder: composer.setPlaceholder, recording: composer.recording, cancelRecording: composer.cancelRecording, async dispose() { disposed = true; voiceHandoff = null;
    working.dispose();
    transcript?.removeEventListener('click', sendAction);
    input.removeEventListener('input', changed);
    saveAgain.removeEventListener('click', saveCurrent);
    await composer.dispose(); ownVoice?.remove(); await pending?.catch(() => {});
    notice?.remove(); status.remove(); saveAgain.remove(); recovery.remove(); recordHost.remove(); }, flush: () => pending,
  async refreshStatuses() {
    if (leadChange && readable()) {
      // A poll shares the action queue so it cannot supersede an explicit
      // Restore or Send read, or restore a grant after a newer refusal.
      let release;
      try {
        release = await acquirePreparation();
        if (readable()) await getShow(thread.id);
      } catch (_) {
        // The panel retired write authority. Keep the readable draft in place.
      } finally {
        release?.();
        if (readable()) update();
      }
    }
    if (!readable()) return;
    await records?.refresh().catch(() => {});
    for (const check of [...statusChecks.values()]) { if (!readable()) return; await check(); }
  } };
}
module.exports = { mountLedgerComposer };
