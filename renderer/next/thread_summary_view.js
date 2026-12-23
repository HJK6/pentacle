'use strict';
const { revealChatRow } = require('./chat');
const { renderThreadStatusContent, statusProgress, statusDate } = require('./thread_status_content');

// Status is an extra on the mounted Chat. Its scroll area remains independent
// of the conversation, and a source tap remembers both reading positions.
function mountThreadStatus(root, { head, body, onOpen = () => {}, onFilter = () => {}, onMore = () => {},
  onOlder = () => {}, onRetry = () => {}, onSource = () => {}, onQuestion = () => {},
  onDesign = () => {}, onBack = () => {} } = {}) {
  const doc = root.ownerDocument, env = doc.defaultView;
  const node = (tag, cls, text) => {
    const el = doc.createElement(tag); el.className = cls; if (text != null) el.textContent = text; return el;
  };
  const button = (cls, label, click) => {
    const el = node('button', cls, label); el.type = 'button'; el.addEventListener('click', click); return el;
  };
  const svg = (tag, attrs) => {
    const el = doc.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, String(value));
    return el;
  };
  const chip = button('thread-status-chip', '', () => open ? close() : show());
  chip.setAttribute('aria-label', 'Status');
  const badge = node('span', 'thread-status-chip-ring');
  const ring = svg('svg', { viewBox: '0 0 20 20', 'aria-hidden': true });
  const track = svg('circle', { cx: 10, cy: 10, r: 8, class: 'thread-status-ring-track' });
  const progress = svg('circle', { cx: 10, cy: 10, r: 8, pathLength: 1, transform: 'rotate(-90 10 10)', class: 'thread-status-ring-progress' });
  ring.append(track, progress); badge.append(ring);
  const attention = node('span', 'thread-status-chip-attention'); attention.setAttribute('aria-hidden', 'true'); badge.append(attention);
  const cross = node('span', 'thread-status-chip-close', '×'); cross.setAttribute('aria-hidden', 'true');
  chip.append(badge, node('span', '', 'Status'), cross);
  (head || root.querySelector('header') || root).append(chip);
  const panel = node('aside', 'thread-status-panel'); panel.setAttribute('aria-label', 'Thread status');
  const tools = node('div', 'thread-status-tools');
  const backButton = button('thread-status-link', '‹ Back', () => back());
  const banner = node('span', 'thread-status-notice'); banner.setAttribute('role', 'status');
  tools.append(backButton, banner);
  const content = node('div', 'thread-status-content'); panel.append(tools, content); root.append(panel);
  let model = {}, enabled = true, open = false, filter = false, expanded = new Set();
  let tapPlace = null, returnPlace = null, highlighted = null, review = null, notice = '', action = 0;

  function capturePlace() {
    const viewport = panel.getBoundingClientRect();
    const row = viewport.height && [...content.querySelectorAll('[data-summary-row]')].find(item => {
      const rect = item.getBoundingClientRect(); return rect.height > 0 && rect.bottom > viewport.top && rect.top < viewport.bottom;
    });
    return { filter, panelTop: panel.scrollTop, bodyTop: body.scrollTop,
      rowKey: row?.dataset?.summaryRow, offset: row ? row.getBoundingClientRect().top - viewport.top : 0 };
  }
  function restorePlace(place) {
    if (!place) return;
    panel.scrollTop = place.panelTop;
    const viewport = panel.getBoundingClientRect();
    const row = place.rowKey && [...content.querySelectorAll('[data-summary-row]')].find(item => item.dataset.summaryRow === place.rowKey);
    if (viewport.height && row?.getBoundingClientRect().height > 0) panel.scrollTop += row.getBoundingClientRect().top - viewport.top - place.offset;
  }
  function clearReview() {
    for (const screen of review?.screens || []) env.URL.revokeObjectURL(screen.url);
    review = null;
  }
  function clearHighlight() { highlighted?.classList.remove('thread-source-highlight'); highlighted = null; }
  function paint(force = false) {
    const ratio = statusProgress(model.summary?.current).ratio;
    progress.style.display = ratio === null ? 'none' : ''; progress.setAttribute('stroke-dasharray', `${ratio ?? 0} 1`);
    attention.hidden = model.waiting !== true;
    chip.title = 'Status' + (model.waiting ? ' · Needs you' : '');
    chip.hidden = !enabled; chip.setAttribute('aria-pressed', String(open)); chip.setAttribute('aria-expanded', String(open));
    cross.hidden = !open;
    if (!enabled || !open) { delete content.dataset.reviewKey; content.replaceChildren(); tools.hidden = true; panel.hidden = true; root.classList.remove('thread-status-open'); return; }
    panel.hidden = false; root.classList.add('thread-status-open');
    backButton.hidden = !returnPlace; banner.textContent = notice; banner.hidden = !notice;
    tools.hidden = backButton.hidden && banner.hidden;
    const selection = env.getSelection?.();
    if (!force && selection && !selection.isCollapsed && panel.contains(selection.anchorNode)) return;
    const place = capturePlace();
    if (review) {
      if (content.dataset.reviewKey === review.key) return;
      content.dataset.reviewKey = review.key;
      content.replaceChildren(node('h3', '', review.title));
      for (const screen of review.screens) {
        const figure = node('figure', 'thread-status-review'); const image = node('img', '');
        image.alt = screen.title; image.src = screen.url; image.addEventListener('error', review.onMissing);
        figure.append(image, node('figcaption', '', screen.title)); content.append(figure);
      }
    } else {
      delete content.dataset.reviewKey;
      renderThreadStatusContent(content, model, {
      decisionsOnly: filter, expanded,
      onFilter(value) { action++; tapPlace = null; filter = value; notice = ''; paint(true); onFilter(value); },
      onToggle(key) { if (expanded.has(key)) expanded.delete(key); else expanded.add(key); paint(true); },
      onMore, onOlder, onRetry,
      onSource: source => tap(() => onSource(source, api)),
      onDesign: target => tap(() => onDesign(target, api)),
      onQuestion: id => tap(async () => {
        const ticket = action;
        if (await onQuestion(id, api) === false && open && ticket === action) { notice = 'Question unavailable'; paint(true); }
      }),
      });
    }
    restorePlace(place);
  }
  function tap(fn) { action++; tapPlace = capturePlace(); notice = ''; fn(); }
  function show() { if (!enabled || open) return; open = true; action++; paint(true); onOpen(filter); }
  function close(focus = true) {
    if (!open) return;
    action++; open = false; clearReview(); clearHighlight(); returnPlace = tapPlace = null; notice = '';
    paint(true); onBack(); if (focus) chip.focus({ preventScroll: true });
  }
  function back() {
    action++; clearReview(); clearHighlight(); notice = '';
    const place = returnPlace || tapPlace; returnPlace = tapPlace = null;
    if (place) { filter = place.filter; body.scrollTop = place.bodyTop; }
    paint(true); restorePlace(place); onBack();
  }
  async function jump(findRow, current = () => true) {
    if (!open || !findRow() || !current()) return false;
    const ticket = action, place = tapPlace || capturePlace();
    const row = await revealChatRow(body, findRow, () => open && ticket === action && current());
    if (!row) return false;
    returnPlace = place; clearHighlight(); highlighted = row; row.classList.add('thread-source-highlight');
    notice = ''; paint(true); return true;
  }
  function escape(event) { if (event.key === 'Escape' && open) { event.preventDefault(); event.stopPropagation(); close(); } }
  panel.addEventListener('keydown', escape); chip.addEventListener('keydown', escape);
  const api = {
    update(value) {
      const changed = model.generation !== value?.generation;
      const prior = model.summary || {}, next = value?.summary || {};
      const withdrawn = (prior.current && !next.current) || (prior.freshness && !next.freshness)
        || (next.error && !prior.error) || (next.decisionsError && !prior.decisionsError)
        || model.questions?.some(question => !value?.questions?.some(row => row.id === question.id))
        || model.designs?.some(design => !value?.designs?.some(row => row.questionId === design.questionId && row.revisionId === design.revisionId));
      if (changed) { close(false); filter = false; expanded.clear(); }
      model = value || {};
      if (review && !model.designs?.some(item => JSON.stringify([item.questionId, item.revisionId]) === review.key)) back();
      // A held text selection must never retain withdrawn authorized facts.
      paint(changed || withdrawn);
    },
    setEnabled(value) {
      if (enabled === value) return;
      enabled = value;
      if (!enabled) { close(false); clearReview(); clearHighlight(); tapPlace = returnPlace = null; notice = ''; filter = false; expanded.clear(); }
      paint(true);
    },
    show, close, back, jump,
    showSource() { if (!open) return; notice = 'Source unavailable'; paint(true); restorePlace(tapPlace); },
    showDesign(value, onMissing, key) {
      if (!open) return;
      clearReview(); returnPlace = tapPlace || capturePlace();
      const screens = value.screens.map(screen => ({ title: screen.title, url: env.URL.createObjectURL(screen.blob) }));
      review = { title: value.title, screens, onMissing, key }; notice = '';
      paint(true); panel.scrollTop = 0;
    },
    get panel() { return panel; },
    get chip() { return chip; },
    get open() { return open; },
    destroy() { close(false); clearReview(); clearHighlight(); chip.remove(); panel.remove(); },
  };
  paint(true);
  return api;
}
module.exports = { mountThreadStatus, statusDate };
