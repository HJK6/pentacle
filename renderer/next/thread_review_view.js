'use strict';

const { setLaneHue } = require('./thread_filing');
const { localizeUtcInText } = require('../../pentacle-chat-core/src/services/utcProse.ts');

function add(host, tag, cls, label) {
  const node = host.ownerDocument.createElement(tag);
  node.className = cls;
  if (label) node.textContent = label;
  host.append(node);
  return node;
}

function button(host, cls, label, action) {
  const node = add(host, 'button', cls, label);
  node.type = 'button';
  node.addEventListener('click', action);
  return node;
}

// Both native and ledger chats and the selected queue row use this exact
// mount. The controller owns the form, choice, note, submission and focus.
function mountThreadDecision(host, controller, context) {
  const { threadId, review, threadScope } = context;
  if (!review) return controller.mountCards(host, context);
  const { proposal, hold, notice, back, sendReview, recap } = review;
  if (recap) {
    const note = add(host, 'section', 'thread-recap');
    add(note, 'small', '', 'Recap');
    add(note, 'strong', '', localizeUtcInText(recap.summary));
    if (recap.owner) add(note, 'span', '', 'Owner · ' + recap.owner);
    if (recap.next) add(note, 'span', '', 'Next · ' + localizeUtcInText(recap.next));
  }
  if (back) button(host, 'threads-review-link', '‹ All pending', back);
  if (notice) add(host, 'p', 'threads-review-notice', notice).setAttribute('role', 'status');
  if (hold) {
    const line = add(host, 'div', 'threads-review-hold');
    add(line, 'span', '', hold.until ? localizeUtcInText('On hold until ' + hold.until) : 'On hold');
    const release = button(line, 'threads-review-link', 'Release hold', async () => {
      release.disabled = true;
      try { await sendReview(threadId, hold, null, () => threadScope.active); }
      finally { release.disabled = false; }
    });
  }
  let unmount;
  function mount() {
    if (proposal) {
      const { preview, kind } = proposal;
      if (kind === 'merge') {
        const info = add(host, 'div', 'threads-merge-preview');
        add(info, 'strong', '', 'Merge into ' + preview.survivor_title);
        add(info, 'span', '', preview.link_count + (preview.link_count === 1 ? ' link' : ' links')
          + (preview.released_lead ? ' · Lead released: ' + preview.released_lead.stream_id : ''));
      }
      if (kind === 'defer') add(host, 'p', 'threads-review-date', localizeUtcInText('Return ' + proposal.due_at));
      Object.assign(context, { proposal, sendReview });
    }
    const cards = add(host, 'div', 'threads-decision');
    unmount = controller.mountCards(cards, context);
    if (review?.focusQuestion && !proposal && context.questions?.some(q => q.id === review.focusQuestion)) {
      controller.selectContextQuestion?.(context, review.focusQuestion);
    }
    if (proposal) add(host, 'p', 'threads-review-hint', 'Adding a note sends feedback only. No action will be taken.');
  }
  if (proposal?.dismissed) {
    const reveal = button(host, 'threads-review-link', 'View suggestion', () => {
      if (!threadScope.active) return;
      reveal.remove();
      mount();
    });
  } else if (proposal || context.questions?.length) mount();
  const dispose = () => { threadScope.active = false; unmount?.(); };
  return dispose;
}

function mountAllPending(root, { controller, mark, browseState, onBack, onThread, verify, sendReview }) {
  const head = add(root, 'header', 'threads-pending-head');
  const back = button(head, 'threads-review-link', '‹', onBack);
  back.setAttribute('aria-label', 'Back to threads');
  const title = add(head, 'div', '');
  add(title, 'h2', '', 'All pending');
  const count = add(title, 'span', '');
  const body = add(root, 'div', 'threads-pending-body');
  const list = add(body, 'div', 'threads-pending-list');
  const doc = root.ownerDocument;
  let prior, unmount, current, editorKey, suspended;

  // The list can refresh again while an ordinary answer is still being
  // verified. Keep the original editor position until the latest check ends.
  function takeEditor() {
    const saved = suspended;
    suspended = null;
    saved?.stop();
    return saved;
  }

  function suspendEditor(focus) {
    const box = doc.activeElement;
    const saved = { focus, top: box.scrollTop, refocus: true };
    const cancel = () => { saved.refocus = false; };
    doc.addEventListener('focusin', cancel, true);
    doc.addEventListener('pointerdown', cancel, true);
    doc.defaultView?.addEventListener('blur', cancel);
    saved.stop = () => {
      doc.removeEventListener('focusin', cancel, true);
      doc.removeEventListener('pointerdown', cancel, true);
      doc.defaultView?.removeEventListener('blur', cancel);
    };
    suspended = saved;
  }

  function update(decisions, notice) {
    const { needs, review } = decisions, items = [...needs, ...review];
    const active = items.find(item => item.id === browseState.pendingId) || items[0];
    const signature = JSON.stringify([active?.id, notice, needs.length, items.map(item => [item.id, item.title,
      item.notificationId, item.revisionId, item.proposal, item.thread.id, item.thread.title, item.thread.threadState, item.thread.hue, item.thread.mark])]);
    if (prior === signature) return;
    const top = prior ? body.scrollTop : browseState.pendingTop || 0;
    const focus = list.contains(doc.activeElement) ? controller.captureFocus?.() : null;
    const nextKey = active && !active.proposal ? JSON.stringify([active.thread.id, active.thread.threadState,
      active.id, active.notificationId, active.revisionId]) : null;
    if (nextKey !== editorKey) takeEditor();
    else if (nextKey && focus?.questionId === active.id && !suspended) suspendEditor(focus);
    editorKey = nextKey;
    prior = signature;
    unmount?.(); unmount = null;
    list.replaceChildren();
    count.textContent = items.length + (items.length === 1 ? ' decision' : ' decisions');
    if (notice) add(list, 'p', 'threads-review-notice', notice).setAttribute('role', 'status');
    if (!items.length) add(list, 'p', 'threads-empty', 'Nothing pending.');
    current = active?.id;
    for (const [label, entries] of [['Needs you', needs], ['Review', review]]) {
      if (!entries.length) continue;
      add(list, 'h3', 'threads-section-title' + (entries === needs ? ' threads-needs-you' : ''), label + ' · ' + entries.length);
      for (const item of entries) {
        const { thread, proposal, id, title, notificationId, revisionId } = item;
        const row = add(list, 'div', 'threads-pending-row');
        row.dataset.questionId = id;
        const select = button(row, 'threads-pending-select', '', () => {
          if (current === id) return;
          browseState.pendingId = id;
          update(decisions, notice);
          const next = list.querySelector('[aria-expanded="true"]');
          next?.focus({ preventScroll: true });
          next?.scrollIntoView?.({ block: 'nearest' });
        });
        select.setAttribute('aria-expanded', String(item === active));
        const glyph = mark(thread);
        setLaneHue(glyph, thread.hue);
        select.append(glyph);
        const words = add(select, 'span', 'threads-row-body');
        add(words, 'strong', '', thread.title);
        add(words, 'span', 'threads-preview', localizeUtcInText(title));
        const link = button(row, 'threads-review-link', 'Open chat ›', () => onThread(thread.id, id));
        link.setAttribute('aria-label', 'Open ' + thread.title + ' in chat');
        if (item !== active) continue;
        browseState.pendingId = id;
        const context = { level: 'thread', threadId: thread.id, verify,
          questions: proposal ? [] : [{ id, notificationId, revisionId, threadState: thread.threadState }],
          review: proposal ? { proposal, sendReview } : undefined };
        context.threadScope = { active: true, context };
        const host = add(list, 'div', 'threads-pending-answer');
        if (proposal) unmount = mountThreadDecision(host, controller, context);
        else {
          host.textContent = 'Checking question…';
          unmount = () => { context.threadScope.active = false; };
          void verify(context.questions[0], thread.id).catch(() => false).then(valid => {
            if (!context.threadScope.active) return;
            const saved = takeEditor();
            host.textContent = valid ? '' : 'Question unavailable in this thread.';
            if (valid) {
              unmount = mountThreadDecision(host, controller, context);
              if (saved) controller.restoreFocus?.(saved.focus, { host, top: saved.top, refocus: saved.refocus });
            } else button(host, 'threads-review-link', 'Retry', () => {
              prior = null;
              browseState.pendingTop = body.scrollTop;
              update(decisions, notice);
            });
          });
        }
      }
    }
    body.scrollTop = top;
    if (active?.proposal && focus?.questionId === active.id) controller.restoreFocus?.(focus);
  }
  return { update, destroy() { takeEditor(); browseState.pendingTop = body.scrollTop; unmount?.(); } };
}

module.exports = { mountThreadDecision, mountAllPending };
