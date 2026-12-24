'use strict';
const { setLaneHue } = require('./thread_filing');
const { threadFactLabel } = require('../../pentacle-chat-core/src/services/threadFactLabels.ts');
const { objectiveMark, scopeMark } = require('./objective_mark');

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
function statusProgress(current) {
  const checks = Array.isArray(current?.checks) ? current.checks : [];
  const met = checks.filter(check => check.state === 'met').length;
  return { checks, met, total: checks.length, ratio: checks.length ? met / checks.length : null };
}

function approvedDesign(row) {
  return row.milestone?.kind === 'design_result' && row.milestone.outcome === 'approved';
}

function statusHistory(model, decisionsOnly) {
  const state = model.summary || {};
  const authored = (decisionsOnly ? state.decisions : state.events) || [];
  const rows = authored.map(row => ({
    row, key: 'record:' + row.sequence, when: row.saved_at,
    label: threadFactLabel(row) ?? { check: row.state === 'met' ? 'Criterion met' : 'Criterion open', progress: 'Status updated' }[row.kind],
    keyEvent: row.kind === 'decision',
  }));
  for (const row of model.eventHistory || []) {
    if (row.kind !== 'event' || row.sourceMissing || (decisionsOnly && !approvedDesign(row))) continue;
    const label = historyLabel(row) || 'Activity';
    const question = row.subjectKind === 'question' && model.questions?.find(q => q.id === row.subjectId);
    rows.push({
      row, key: 'timeline:' + JSON.stringify(row.identity), when: row.happenedAt,
      label: question ? 'Open question' : approvedDesign(row) ? 'Design accepted' : label,
      keyEvent: approvedDesign(row), question: question || null,
    });
  }
  return [...new Map(rows.map(item => [item.key, item])).values()]
    .sort((a, b) => Date.parse(b.when) - Date.parse(a.when) || a.key.localeCompare(b.key));
}

function renderThreadStatusContent(root, model, {
  decisionsOnly = false, expanded = new Set(), onFilter = () => {}, onToggle = () => {},
  onMore = () => {}, onOlder = () => {}, onRetry = () => {},
  onSource = () => {}, onDesign = () => {}, onQuestion = () => {},
} = {}) {
  const doc = root.ownerDocument;
  const node = (tag, cls, text) => {
    const el = doc.createElement(tag);
    el.className = cls;
    if (text != null) el.textContent = text;
    return el;
  };
  const button = (cls, text, click) => {
    const el = node('button', cls, text);
    el.type = 'button';
    el.addEventListener('click', click);
    return el;
  };
  const markPlace = (el, key) => {
    el.setAttribute('data-summary-row', key);
    return el;
  };
  const svg = (tag, attrs) => {
    const el = doc.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, String(value));
    return el;
  };

  root.replaceChildren();
  root.className = 'thread-status-content';
  setLaneHue(root, model.hue);
  const state = model.summary || {}, current = state.current;
  const { checks, met, total, ratio } = statusProgress(current);

  const hero = markPlace(node('section', 'thread-status-hero'), 'objective');
  const seal = node('span', 'thread-status-seal');
  seal.setAttribute('role', 'img');
  seal.setAttribute('aria-label', total ? `${met} of ${total} success criteria met` : 'Success criteria unknown');
  const ring = svg('svg', { viewBox: '0 0 44 44', class: 'thread-status-ring', 'aria-hidden': 'true' });
  ring.append(svg('circle', { cx: 22, cy: 22, r: 20, class: 'thread-status-ring-track' }));
  if (ratio !== null) ring.append(svg('circle', {
    cx: 22, cy: 22, r: 20, pathLength: 1, 'stroke-dasharray': `${ratio} 1`, transform: 'rotate(-90 22 22)', class: 'thread-status-ring-progress',
  }));
  seal.append(ring);
  if (model.mark) {
    const symbol = svg('svg', { viewBox: '0 0 16 16', class: 'thread-status-symbol', 'aria-hidden': 'true' });
    symbol.append(svg('path', { d: model.mark, fill: 'none', stroke: 'currentColor', 'stroke-width': 1.8, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' }));
    seal.append(symbol);
  }
  const objective = node('div', 'thread-status-objective');
  objective.append(node('small', '', 'Objective'), node('h2', '', current?.objective?.text
    || (state.freshness?.objective_present === false ? 'No status yet' : 'Objective unknown')));
  hero.append(seal, objective);
  root.append(hero);

  if (current?.progress) {
    const progress = markPlace(node('section', 'thread-status-progress'), 'progress');
    const result = current.progress.outcome ?? current.progress.result;
    if (result) progress.append(node('b', '', result));
    if (current.progress.next) {
      const next = node('p', '');
      next.append(node('strong', '', 'Next '), doc.createTextNode(current.progress.next));
      progress.append(next);
    }
    root.append(progress);
  }

  for (const question of model.questions || []) {
    const ask = button('thread-status-ask', '', () => onQuestion(question.id));
    const copy = node('span', '');
    copy.append(node('small', '', 'Needs you'), node('b', '', question.title || 'Open question'));
    ask.append(copy, node('span', 'thread-status-chevron', '›'));
    ask.lastElementChild.setAttribute('aria-hidden', 'true');
    root.append(markPlace(ask, 'question:' + question.id));
  }

  if (total) {
    const section = markPlace(node('section', 'thread-status-criteria'), 'criteria');
    const heading = node('div', 'thread-status-cap');
    heading.append(node('h3', '', 'Success criteria'), node('small', 'thread-status-count', `${met} of ${total}`));
    section.append(heading);
    for (const check of checks) {
      const met = check.state === 'met';
      const row = markPlace(node('div', 'thread-status-check' + (met ? ' met' : '')), 'check:' + check.check_id);
      const icon = node('span', 'thread-status-check-icon', met ? '✓' : '○');
      icon.setAttribute('aria-label', met ? 'Met' : 'Open');
      row.append(icon, node('span', '', check.text));
      section.append(row);
    }
    root.append(section);
  }

  const heading = markPlace(node('div', 'thread-status-cap thread-status-events-cap'), 'events');
  heading.append(node('h3', '', 'Event log'));
  const filters = node('div', 'thread-status-filters');
  for (const [value, label] of [[false, 'All'], [true, 'Decisions']]) {
    const filter = button('', label, () => onFilter(value));
    filter.setAttribute('aria-pressed', String(value === decisionsOnly));
    filters.append(filter);
  }
  heading.append(filters);
  root.append(heading);

  const log = node('section', 'thread-status-log');
  let day;
  const renderedReviews = new Set();
  const history = statusHistory(model, decisionsOnly);
  const statusComplete = decisionsOnly
    ? state.decisionsLoaded && !state.decisionsError && !state.loadingDecisions && !state.moreDecisions
    : state.eventsLoaded && !state.error && !state.loading && !state.moreEvents;
  const timelineComplete = model.timelineStarted && !model.timelineLoading && !model.timelineError && !model.hasOlder;
  if (!history.length && statusComplete && timelineComplete) log.append(node('p', 'thread-status-notice', 'No events yet'));
  for (const item of history) {
    const row = item.row;
    const date = new Date(item.when);
    const dayKey = date.toDateString();
    if (dayKey !== day) {
      day = dayKey;
      log.append(node('p', 'thread-status-day', date.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })));
    }
    const design = approvedDesign(row) && model.designs?.find(d => d.questionId === row.milestone.question_id && d.revisionId === row.milestone.revision_id);
    const designKey = design && JSON.stringify([design.questionId, design.revisionId]);
    const availableDesign = design && !renderedReviews.has(designKey);
    if (availableDesign) renderedReviews.add(designKey);
    const isSuperseded = row.active === false;
    const isOpen = expanded.has(item.key);
    const element = markPlace(node('article', `thread-status-event${item.keyEvent ? ' key-event' : ''}${item.question ? ' question-event' : ''}${isSuperseded ? ' superseded' : ''}${isOpen ? ' expanded' : ''}`), item.key);
    const dot = node('span', 'thread-status-dot');
    dot.setAttribute('aria-hidden', 'true');
    if (row.kind === 'objective') { dot.className += ' is-objective'; dot.append(objectiveMark(doc)); }
    if (row.kind === 'scope') { dot.className += ' is-scope'; dot.append(scopeMark(doc)); }
    const toggle = row.reason || row.source;
    const copy = item.question
      ? button('thread-status-event-copy', '', () => onQuestion(item.question.id))
      : toggle ? button('thread-status-event-copy', '', () => onToggle(item.key))
        : node('div', 'thread-status-event-copy');
    if (toggle && !item.question) copy.setAttribute('aria-expanded', String(isOpen));
    copy.append(node('small', '', item.label),
      node('b', '', eventText(row) || item.question?.title || item.label));
    const time = node('time', '', date.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' }));
    time.setAttribute('datetime', item.when);
    element.append(dot, copy, time);
    if (isOpen && toggle) {
      const detail = node('div', 'thread-status-event-detail');
      if (row.reason) detail.append(node('p', '', row.reason));
      if (row.source) detail.append(button('thread-status-link', 'Show in thread', () => onSource(row.source)));
      element.append(detail);
    }
    if (availableDesign) {
      const detail = node('div', 'thread-status-event-detail');
      detail.append(button('thread-status-link', design.title || 'Open accepted design', () => onDesign(design)));
      element.append(detail);
    }
    log.append(element);
  }
  root.append(log);
  if (decisionsOnly ? state.decisionsError : state.error) {
    root.append(node('p', 'thread-status-notice', 'Status unavailable'), button('thread-status-link', 'Retry status', () => onRetry(decisionsOnly)));
  } else if (decisionsOnly ? state.loadingDecisions : state.loading) root.append(node('p', 'thread-status-notice', 'Loading status…'));
  if (decisionsOnly ? state.moreDecisions : state.moreEvents) root.append(button('thread-status-link', decisionsOnly ? 'More decisions' : 'More status events', () => onMore(decisionsOnly)));
  if (model.timelineError) {
    root.append(node('p', 'thread-status-notice', 'History unavailable'), button('thread-status-link', 'Retry thread history', onOlder));
  } else if (model.timelineLoading) root.append(node('p', 'thread-status-notice', 'Loading thread events…'));
  else if (model.hasOlder) root.append(button('thread-status-link', 'More thread events', onOlder));
  else if (model.timelineStarted === false) root.append(node('p', 'thread-status-notice', 'History has not loaded'), button('thread-status-link', 'Retry thread history', onOlder));

  const f = state.freshness;
  const updated = f?.last_visible_save_at ? `Updated ${statusDate(f.last_visible_save_at)} · ${new Date(f.last_visible_save_at).toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' })}` : 'Update unknown';
  const count = f?.operator_messages_since_save;
  const countText = Number.isInteger(count) && count >= 0
    ? `${count} ${count === 1 ? 'message' : 'messages'} since save` : 'Message count unknown';
  root.append(node('p', 'thread-status-freshness', `${updated} · ${countText}${count >= 3 ? ' · May be behind' : ''}`));
}

module.exports = { renderThreadStatusContent, statusProgress, statusHistory, statusDate, eventText, historyLabel };
