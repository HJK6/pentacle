'use strict';
const assert = require('node:assert/strict');
const test = require('node:test');
const { JSDOM } = require('jsdom');
const { acceptedDesigns } = require('../renderer/next/thread_design');
const { renderThreadStatusContent, statusProgress } = require('../renderer/next/thread_status_content');

const stamp = '2026-12-23T09:40:00Z';
const source = { happened_at: stamp, subject_kind: 'operator_message', subject_id: 'original-input', subject_stream: 'thread:music' };
const checks = [
  { check_id: 'sync', state: 'met', text: 'Both tracks stay in sync' },
  { check_id: 'phone', state: 'open', text: 'Edit every step on a phone in portrait' },
];
const current = {
  objective: { text: 'Write a beat and melody on a phone', source },
  progress: { result: 'The editor is ready for a phone test.', next: 'Assistant will check the phone.' },
  checks,
};
const decision = { sequence: 2, kind: 'decision', saved_at: '2026-12-22T09:11:00Z', active: true, choice: 'Keep two tracks', reason: 'First release', source };
const oldDecision = { ...decision, sequence: 1, active: false, choice: 'Keep three tracks', saved_at: '2026-12-21T09:11:00Z' };
const progress = { sequence: 3, kind: 'progress', saved_at: stamp, result: current.progress.result };
const review = (id, revision, kind, happenedAt, outcome) => ({
  kind: 'event', identity: [kind, '', id], subjectKind: kind === 'design_review' ? 'question' : 'answer', subjectId: id,
  happenedAt, text: id, milestone: { kind, question_id: id, revision_id: revision, ...(outcome && { outcome }) },
});
const revisions = ['a'.repeat(64), 'b'.repeat(64)];
const approvals = [
  review('One grid', revisions[0], 'design_result', '2026-12-22T09:28:00Z', 'approved'),
  review('Older mock', revisions[1], 'design_result', '2026-12-20T09:28:00Z', 'approved'),
];
const reviewRows = approvals.map(row => review(row.subjectId, row.milestone.revision_id, 'design_review', '2026-12-19T09:00:00Z'));
const catalog = { schema: 'design-catalog.v1', projects: [
  { id: 'music', title: 'Music', sync: 'verified', revisions: revisions.map(revision_id => ({ revision_id, complete: true })) },
] };
const model = {
  mark: 'M2 10c2.5-6 4.5-6 6 0s3.5 6 6 0', hue: 'violet', waiting: true, questions: [{ id: 'pending', title: 'Which phone should I test first?' }],
  summary: { current, freshness: { last_visible_save_at: stamp, operator_messages_since_save: 0 }, events: [progress, decision, oldDecision], decisions: [decision, oldDecision], moreEvents: true, moreDecisions: true },
  eventHistory: [...approvals, ...reviewRows, { kind: 'event', identity: ['question', '', 'pending'], subjectKind: 'question', subjectId: 'pending', happenedAt: stamp, text: 'Which phone should I test first?' },
    { kind: 'event', identity: ['thread_event', '', 'blank'], subjectKind: 'thread_event', happenedAt: stamp, text: '' }],
  designs: acceptedDesigns([...approvals, ...reviewRows], catalog), hasOlder: true, timelineStarted: true,
};
function fixture(t) {
  const dom = new JSDOM('<main></main>');
  t.after(() => dom.window.close());
  return dom.window.document.querySelector('main');
}

test('status ring, objective, progress, exact question, criteria and freshness render together', t => {
  const root = fixture(t);
  const questions = [];
  renderThreadStatusContent(root, model, { onQuestion: id => questions.push(id) });
  assert.deepEqual(statusProgress(current), { checks, met: 1, total: 2, ratio: 0.5 });
  assert.equal(root.querySelector('.thread-status-ring-progress').getAttribute('stroke-dasharray'), '0.5 1');
  assert.match(root.querySelector('.thread-status-seal').getAttribute('aria-label'), /1 of 2/);
  assert.match(root.querySelector('.thread-status-objective').textContent, /Write a beat and melody/);
  assert.match(root.querySelector('.thread-status-progress').textContent, /The editor is ready.*Next Assistant will check/);
  assert.equal(root.querySelector('.thread-status-count').textContent, '1 of 2');
  root.querySelector('.thread-status-ask').click();
  assert.deepEqual(questions, ['pending']);
  assert.equal(root.querySelectorAll('.thread-status-check.met').length, 1);
  assert.equal(root.querySelectorAll('.thread-status-event.question-event').length, 1);
  assert.match(root.querySelector('[data-summary-row*=blank]').textContent, /Activity/);
  assert.match(root.lastElementChild.textContent, /0 messages since save/);
  assert.doesNotMatch(root.textContent, /Recent decisions|Accepted design/);
});

test('Decisions includes every authorized accepted design, superseded choices and both independent cursors', t => {
  const root = fixture(t), selected = [], sources = [], more = [];
  const expanded = new Set(['record:2']);
  renderThreadStatusContent(root, model, { decisionsOnly: true, expanded, onDesign: target => selected.push(target), onSource: row => sources.push(row), onMore: value => more.push(value), onOlder: () => more.push('older') });
  const rows = [...root.querySelectorAll('.thread-status-event')];
  assert.deepEqual(rows.map(row => row.querySelector('b').textContent), ['One grid', 'Keep two tracks', 'Keep three tracks', 'Older mock']);
  assert.equal(root.querySelector('.thread-status-filters [aria-pressed=true]').textContent, 'Decisions');
  assert.equal(rows[2].classList.contains('superseded'), true);
  assert.match(rows[1].textContent, /First release/);
  for (const row of [rows[0], rows[3]]) row.querySelector('.thread-status-link').click();
  rows[1].querySelector('.thread-status-link').click();
  assert.deepEqual(selected.map(d => d.revisionId), revisions);
  assert.deepEqual(sources, [source]);
  [...root.querySelectorAll('button')].find(b => b.textContent === 'More decisions').click();
  [...root.querySelectorAll('button')].find(b => b.textContent === 'More thread events').click();
  assert.deepEqual(more, [true, 'older']);
  assert.doesNotMatch(root.textContent, /Open question|Criterion met/);
});

test('older review proof adds an exact link, withdrawn or ambiguous pictures retain the decision label', t => {
  const root = fixture(t);
  const partial = acceptedDesigns([...approvals, reviewRows[0]], catalog);
  assert.deepEqual(partial.map(d => d.revisionId), [revisions[0]]);
  renderThreadStatusContent(root, {...model, designs: partial}, { decisionsOnly: true });
  assert.match(root.textContent, /Older mock/);
  assert.equal(root.querySelectorAll('.thread-status-event-detail button').length, 1);
  const complete = acceptedDesigns([...approvals, ...reviewRows, approvals[0]], catalog);
  assert.deepEqual(complete.map(d => d.revisionId), revisions);
  const ambiguous = acceptedDesigns([...approvals, ...reviewRows], {...catalog, projects: [...catalog.projects, {...catalog.projects[0], id: 'duplicate'}]});
  assert.deepEqual(ambiguous, []);
  renderThreadStatusContent(root, {...model, designs: ambiguous}, { decisionsOnly: true });
  assert.match(root.textContent, /Older mock/);
  assert.equal(root.querySelectorAll('.thread-status-event-detail button').length, 0);
});

test('unknown denominator has no arc, waiting without an exact card has no amber card, and failure/revocation clears content', t => {
  const root = fixture(t), retry = [];
  renderThreadStatusContent(root, model);
  renderThreadStatusContent(root, {
    waiting: true, questions: [], summary: { current: null, freshness: null, decisionsError: true },
    timelineError: true, eventHistory: [], designs: [],
  }, { decisionsOnly: true, onRetry: value => retry.push(value), onOlder: () => retry.push('older') });
  assert.equal(root.querySelector('.thread-status-ring-progress'), null);
  assert.equal(root.querySelector('.thread-status-ask'), null);
  assert.match(root.textContent, /Objective unknown/);
  assert.match(root.textContent, /Message count unknown/);
  assert.doesNotMatch(root.textContent, /Keep two tracks|Which phone|One grid/);
  [...root.querySelectorAll('button')].find(b => b.textContent === 'Retry status').click();
  [...root.querySelectorAll('button')].find(b => b.textContent === 'Retry thread history').click();
  assert.deepEqual(retry, [true, 'older']);
});

test('empty Event log is asserted only after both selected feeds complete successfully', t => {
  const root = fixture(t);
  const unresolved = { summary: { events: [], decisions: [], error: true, decisionsError: true }, eventHistory: [], timelineStarted: false, timelineError: true };
  for (const decisionsOnly of [false, true]) {
    renderThreadStatusContent(root, unresolved, { decisionsOnly });
    assert.doesNotMatch(root.textContent, /No events yet/);
    assert.match(root.textContent, /Status unavailable/);
    assert.match(root.textContent, /History unavailable/);
    const settled = { ...unresolved, summary: { events: [], decisions: [], eventsLoaded: true, decisionsLoaded: true }, timelineStarted: true, timelineError: false };
    renderThreadStatusContent(root, settled, { decisionsOnly });
    assert.match(root.textContent, /No events yet/);
    renderThreadStatusContent(root, { ...settled, hasOlder: true }, { decisionsOnly });
    assert.doesNotMatch(root.textContent, /No events yet/);
  }
});
