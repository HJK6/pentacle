'use strict';

function statusDate(value) {
  if (!value) return '';
  const date = new Date(value);
  return date.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric',
    ...(date.getFullYear() !== new Date().getFullYear() ? { year: 'numeric' } : {}) });
}
function eventText(row) {
  switch (row.kind) {
    case 'objective': return row.text;
    case 'check': return row.text;
    case 'decision': return row.choice;
    case 'progress': return row.outcome ?? row.result;
    default: return row.text;
  }
}
function historyLabel(row) {
  if (row.milestone?.kind === 'design_review') return 'Design review';
  if (row.milestone?.kind === 'design_result') return row.milestone.outcome === 'approved' ? 'Design approved' : 'Design response';
  if (row.milestone?.kind === 'goal_linked' || row.detail === 'filed') return 'Filing changed';
  if (row.subjectKind === 'question') return 'Question';
  if (row.subjectKind === 'answer') return 'Answer';
  if (row.subjectKind === 'thread_event') return ({ opened: 'Thread opened', renamed: 'Title changed', title_set: 'Title changed',
    closed: 'Thread closed', reopened: 'Thread reopened', parked: 'Thread parked', finished: 'Thread finished',
    merged: 'Thread merged', merge_undo_open: 'Merge undone · Thread reopened', merge_undo_finished: 'Merge undone · Thread finished', returned: 'Thread returned',
    held: 'Thread held', resolved: 'Thread resolved', lead_set: 'Lead changed', lead_cleared: 'Lead removed' })[row.detail];
  return null;
}
function mountThreadSummary(root, { body, composer, onTab = () => {}, onMore = () => {}, onOlder = () => {},
  onSource = () => {}, onQuestion = () => {}, onDesign = () => {}, onBack = () => {} } = {}) {
  const doc = root.ownerDocument;
  const node = (tag, cls, text) => {
    const el = doc.createElement(tag); el.className = cls; if (text != null) el.textContent = text; return el;
  };
  const action = (cls, text, click) => {
    const el = node('button', cls, text); el.type = 'button'; el.addEventListener('click', click); return el;
  };
  const tabs = node('nav', 'thread-summary-tabs'); tabs.setAttribute('aria-label', 'Thread views');
  const panel = node('div', 'thread-summary-panel'); panel.setAttribute('aria-label', 'Thread details');
  const content = node('div', 'thread-summary-content'); panel.append(content);
  let model = {}, tab = 'thread', filter = false, enabled = true, source = null, expanded = new Set();
  let tapPlace = null, returnPlace = null, highlighted = null, bodyTop = 0;
  function clearSource() {
    for (const screen of source?.review?.screens || []) doc.defaultView?.URL.revokeObjectURL(screen.url);
    source = null;
  }
  let hiding = false, previousBodyHidden = false, previousComposerHidden = false;
  const buttons = new Map();
  for (const [id, label] of [['thread', 'Thread'], ['status', 'Status'], ['events', 'Event log']]) {
    const button = action('', label, () => choose(id)); buttons.set(id, button); tabs.append(button);
  }
  const backButton = action('thread-summary-link thread-summary-back', '‹ Back', () => back()); backButton.hidden = true; tabs.append(backButton);
  if (body.before) body.before(tabs, panel); else root.append(tabs, panel);
  function markPlace(element, key) { element.setAttribute('data-summary-row', key); return element; }
  function capturePlace() {
    const viewport = panel.getBoundingClientRect?.();
    const row = viewport?.height && [...(content.querySelectorAll?.('[data-summary-row]') || [])].find(item => {
      const rect = item.getBoundingClientRect(); return rect.height > 0 && rect.bottom > viewport.top && rect.top < viewport.bottom;
    });
    return { tab, filter, panelTop: panel.scrollTop, bodyTop,
      rowKey: row ? row.getAttribute('data-summary-row') : null, offset: row ? row.getBoundingClientRect().top - viewport.top : null };
  }
  function restorePlace(place) {
    if (!place) return;
    panel.scrollTop = place.panelTop;
    const viewport = panel.getBoundingClientRect?.();
    const row = place.rowKey && [...(content.querySelectorAll?.('[data-summary-row]') || [])].find(item => item.getAttribute('data-summary-row') === place.rowKey);
    if (viewport?.height && row?.getBoundingClientRect().height > 0) panel.scrollTop += row.getBoundingClientRect().top - viewport.top - place.offset;
  }
  function tap(action) { tapPlace = capturePlace(); action(); }
  function section(title, extra) {
    const cap = markPlace(node('div', 'thread-summary-cap'), 'section:' + title); cap.append(node('h3', '', title)); if (extra) cap.append(extra); content.append(cap);
  }
  function line(parent, label, value) {
    if (!value) return;
    const p = node('p', '', ''); p.append(node('strong', '', label), node('span', '', value)); parent.append(p);
  }
  function sourceLink(row, host) {
    if (row.source) host.append(action('thread-summary-link', 'Open source ↗', () => tap(() => onSource(row.source, api))));
  }
  function record(row, host, label, clock = false) {
    const item = node('div', `thread-summary-record${row.active === false ? ' superseded' : ''}`);
    markPlace(item, 'record:' + row.sequence);
    const title = node('div', '');
    const meta = node('small', '', [label, clock ? '' : statusDate(row.saved_at), row.active === false ? 'Superseded' : ''].filter(Boolean).join(' · '));
    if (clock) meta.append(timeLabel(row.saved_at));
    title.append(meta, node('b', '', eventText(row)));
    const hasDetails = row.reason || row.source;
    if (hasDetails) {
      const button = action('thread-summary-record-toggle', '', () => {
        if (expanded.has(row.sequence)) expanded.delete(row.sequence); else expanded.add(row.sequence);
        paint();
      });
      button.setAttribute('aria-expanded', String(expanded.has(row.sequence))); button.append(title, node('span', '', expanded.has(row.sequence) ? '⌄' : '›')); item.append(button);
      if (expanded.has(row.sequence)) {
        const detail = node('div', 'thread-summary-record-detail');
        if (row.reason) detail.append(node('p', '', row.reason)); sourceLink(row, detail); item.append(detail);
      }
    } else item.append(title);
    host.append(item);
  }
  function freshness() {
    const f = model.summary?.freshness;
    if (!f) return;
    let label = f.last_visible_save_at ? `Updated ${statusDate(f.last_visible_save_at)}` : f.objective_present === false ? 'No status yet' : 'Status date unknown';
    if (f.operator_messages_since_save > 0) label += ` · ${f.operator_messages_since_save} ${f.operator_messages_since_save === 1 ? 'message' : 'messages'} since save`;
    if (f.last_visible_save_at && f.operator_messages_since_save === null) label += ' · Message count unknown';
    if (f.objective_present === null) label += ' · Objective unknown';
    const age = node('p', 'thread-summary-age', label);
    if (f.operator_messages_since_save >= 3) age.append(node('strong', 'thread-summary-warning', 'May be behind'));
    content.append(age);
  }
  function status() {
    const data = model.summary?.current;
    freshness();
    if (data?.objective) {
      section('Objective'); content.append(markPlace(node('h2', 'thread-summary-objective', data.objective.text), 'objective'));
      sourceLink(data.objective, content);
    }
    if (data?.progress || model.waiting || model.questions?.length) {
      const box = markPlace(node('div', 'thread-summary-box'), 'result');
      if (data?.progress) {
        const p = data.progress; box.append(node('small', '', `Result${model.summary.freshness.progress_at && model.summary.freshness.progress_at !== model.summary.freshness.last_visible_save_at ? ' · ' + statusDate(model.summary.freshness.progress_at) : ''}`));
        box.append(node('b', '', p.outcome ?? p.result)); line(box, 'Next', p.next); line(box, 'Owner', p.owner);
      }
      if (model.waiting || model.questions?.length) {
        box.append(node('h4', 'thread-summary-warning', 'Needs you'));
        for (const q of model.questions || []) box.append(action('thread-summary-link thread-summary-warning', q.title || 'Open question', () => onQuestion(q.id)));
      }
      content.append(box);
    }
    if (data?.checks.length) {
      section('Checks');
      const list = node('div', 'thread-summary-checks');
      for (const check of data.checks) {
        const row = markPlace(node('div', 'thread-summary-check'), 'check:' + check.check_id);
        row.append(node('span', check.state === 'met' ? 'met' : '', check.state === 'met' ? '✓ Met' : '○ Open'), node('span', '', check.text)); sourceLink(check, row); list.append(row);
      }
      content.append(list);
    }
    if (data?.decisions.length) {
      section('Recent decisions', action('thread-summary-link', 'All decisions ›', () => { filter = true; choose('events'); }));
      const list = node('div', 'thread-summary-box thread-summary-records'); data.decisions.forEach(row => record(row, list, 'Decision')); content.append(list);
    }
    if (model.design) {
      section('Accepted design'); const box = node('div', 'thread-summary-box'); box.append(action('thread-summary-link', model.design.title || 'Open accepted design ↗', () => tap(() => onDesign(model.design, api)))); content.append(box);
    }
  }
  function timeLabel(value) {
    const label = node('time', '', new Date(value).toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' }));
    label.setAttribute('datetime', value); return label;
  }
  function history() {
    const filters = node('div', 'thread-summary-filters');
    for (const [value, label] of [[false, 'All events'], [true, 'Decisions']]) {
      const button = action('', label, () => { tapPlace = null; filter = value; paint(); onTab('events', filter); }); button.setAttribute('aria-pressed', String(filter === value)); filters.append(button);
    }
    content.append(filters);
    const state = model.summary || {};
    const rows = (filter ? state.decisions : state.events) || [];
    const authored = rows.map(row => ({ row, key: String(row.sequence), when: row.saved_at, label: ({ objective: 'Objective', check: row.state === 'met' ? 'Check met' : 'Check open', decision: 'Decision', progress: 'Progress' })[row.kind] }));
    const native = filter ? [] : (model.eventHistory || []).filter(row => row.kind === 'event' && !row.sourceMissing && historyLabel(row))
      .map(row => ({ row, key: JSON.stringify(row.identity), when: row.happenedAt, label: historyLabel(row) }));
    const combined = [...authored, ...native].sort((a, b) => Date.parse(b.when) - Date.parse(a.when) || a.key.localeCompare(b.key));
    let day = null, list = null, designLinked = false;
    for (const item of combined) {
      const date = statusDate(item.when);
      if (date !== day) {
        day = date; content.append(node('p', 'thread-summary-day', day));
        list = node('div', 'thread-summary-box thread-summary-records'); content.append(list);
      }
      if (item.row.sequence) record(item.row, list, item.label, true);
      else {
        const row = markPlace(node('div', 'thread-summary-record'), 'timeline:' + item.key);
        const meta = node('small', '', item.row.text ? item.label : ''); meta.append(timeLabel(item.when));
        row.append(meta, node('b', '', item.row.text || item.label));
        const milestone = item.row.milestone, design = model.design;
        if (!designLinked && milestone?.kind === 'design_result' && milestone.outcome === 'approved' && design
          && milestone.question_id === design.questionId && milestone.revision_id === design.revisionId) {
          row.append(action('thread-summary-link', design.title || 'Open accepted design ↗', () => tap(() => onDesign(design, api)))); designLinked = true;
        }
        list.append(row);
      }
    }
    const missingTimeline = !filter && (model.timelineStarted === false || model.timelineError);
    if (filter ? state.moreDecisions : state.moreEvents || model.hasOlder || missingTimeline) content.append(node('p', 'thread-summary-age', 'Partial history'));
    if (filter ? state.moreDecisions : state.moreEvents) content.append(action('thread-summary-link', filter ? 'More decisions' : 'More status events', () => onMore(filter)));
    if (!filter && model.timelineError) content.append(node('p', 'thread-summary-warning', 'History unavailable'), action('thread-summary-link', 'Retry thread history', onOlder));
    else if (!filter && model.timelineLoading) content.append(node('p', 'thread-summary-age', 'Loading thread events…'));
    else if (!filter && model.hasOlder) content.append(action('thread-summary-link', 'More thread events', onOlder));
  }
  function paint(force = false) {
    if (panel.hidden) return;
    const selecting = doc.defaultView?.getSelection?.();
    if (!force && selecting && !selecting.isCollapsed && panel.contains?.(selecting.anchorNode)) return;
    const scrolled = panel.scrollTop;
    content.replaceChildren();
    if (source?.review) {
      content.append(action('thread-summary-link', '‹ Back', () => back()), node('h3', '', source.review.title));
      for (const screen of source.review.screens) {
        const figure = node('figure', 'thread-summary-review'); const image = node('img', '', '');
        image.alt = screen.title; image.src = screen.url; image.addEventListener('error', source.onMissing);
        figure.append(image, node('figcaption', '', screen.title)); content.append(figure);
      }
    } else if (source) {
      content.append(action('thread-summary-link', '‹ Back', () => back()), node('h3', '', source.text ? 'Source' : 'Source unavailable'));
      if (source.text) content.append(node('p', 'thread-summary-source', source.text));
    } else if (tab === 'status' || tab === 'events') {
      if (tab === 'events' && filter ? model.summary?.decisionsError : model.summary?.error) content.append(node('p', 'thread-summary-warning', 'Status unavailable'), action('thread-summary-link', 'Retry', () => onTab(tab, filter)));
      else if ((model.summary?.loading || model.summary?.loadingDecisions) && !model.summary.current) content.append(node('p', 'thread-summary-age', 'Loading status…'));
      if (tab === 'status') status(); else history();
    }
    panel.scrollTop = scrolled;
  }
  function sync(force = false) {
    tabs.hidden = !enabled;
    const showPanel = enabled && (tab !== 'thread' || !!source);
    if (!showPanel) content.replaceChildren();
    panel.hidden = !showPanel;
    if (showPanel && !hiding) { previousBodyHidden = body.hidden; previousComposerHidden = composer.hidden; bodyTop = body.scrollTop; }
    if (showPanel) { body.hidden = true; composer.hidden = true; }
    else if (hiding) { body.hidden = previousBodyHidden; composer.hidden = previousComposerHidden; body.scrollTop = bodyTop; }
    hiding = showPanel;
    for (const [id, button] of buttons) button.setAttribute('aria-pressed', String(id === tab));
    backButton.hidden = !returnPlace || !!source;
    paint(force);
  }
  function choose(id, refresh = true) {
    clearSource(); tapPlace = null;
    highlighted?.classList.remove('thread-source-highlight'); highlighted = null; returnPlace = null;
    if (id !== tab) panel.scrollTop = 0;
    tab = id; sync(); if (refresh) onTab(id, filter);
  }
  function back(notify = true) {
    clearSource();
    const place = returnPlace;
    if (place) {
      highlighted?.classList.remove('thread-source-highlight'); highlighted = null;
      body.scrollTop = place.bodyTop; tab = place.tab; filter = place.filter;
      returnPlace = null;
    }
    if (notify) tapPlace = null;
    sync(true); restorePlace(place); if (notify) onBack();
  }
  async function jump(findRow, current = () => true) {
    if (!findRow() || !current()) return false;
    const place = tapPlace || capturePlace(); returnPlace = place;
    tab = 'thread'; sync();
    const frame = () => new Promise(resolve => doc.defaultView?.requestAnimationFrame ? doc.defaultView.requestAnimationFrame(resolve) : setTimeout(resolve, 0));
    await frame();
    if (!current()) { if (returnPlace === place) back(false); return false; }
    const row = findRow();
    if (row) row.scrollIntoView?.({ block: 'center', inline: 'nearest' });
    await frame();
    if (!current()) { if (returnPlace === place) back(false); return false; }
    const checked = findRow(), viewport = body.getBoundingClientRect?.(), bounds = checked?.getBoundingClientRect?.();
    if (!checked || !viewport || !bounds || bounds.height <= 0 || viewport.height <= 0 || bounds.bottom <= viewport.top || bounds.top >= viewport.bottom) {
      if (returnPlace === place) back(false); return false;
    }
    highlighted = checked; highlighted.classList.add('thread-source-highlight'); return true;
  }
  const api = { update(value) {
    const changed = model.generation !== value?.generation || (value?.summary?.error && !value?.summary?.current)
      || (source?.review && source.reviewKey !== value?.design?.questionId);
    if (changed) { clearSource(); tapPlace = null; returnPlace = null; highlighted?.classList.remove('thread-source-highlight'); highlighted = null; expanded.clear(); }
    if (!changed && source) { model = value || {}; return; }
    // Routine conversation updates can have identical supplemental content.
    const same = JSON.stringify(model) === JSON.stringify(value);
    model = value || {}; if (changed || !same) sync(changed);
  }, setEnabled(value) {
    if (enabled === value) return; enabled = value; if (!enabled) { tab = 'thread'; filter = false; clearSource(); tapPlace = null; returnPlace = null; highlighted?.classList.remove('thread-source-highlight'); highlighted = null; expanded.clear(); } sync();
  }, choose, showSource(value) { returnPlace = tapPlace || capturePlace(); tapPlace = null; clearSource(); source = value || {}; sync(true); },
  jump, showDesign(review, onMissing, reviewKey) {
    returnPlace = tapPlace || capturePlace(); tapPlace = null; clearSource();
    const screens = review.screens.map(screen => ({ title: screen.title, url: doc.defaultView.URL.createObjectURL(screen.blob) }));
    source = { review: { title: review.title, screens }, onMissing, reviewKey }; sync();
  },
  get tab() { return tab; }, get filter() { return filter; }, get panel() { return panel; }, back,
  destroy() { clearSource(); highlighted?.classList.remove('thread-source-highlight'); tabs.remove?.(); panel.remove?.(); } };
  sync(); return api;
}
module.exports = { mountThreadSummary, statusDate };
