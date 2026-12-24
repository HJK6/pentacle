'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { decodeThreadSummary, decodeThreadSource, sourceKey } = require('../pentacle-chat-core/src/services/threadSummary.ts');
const { createThreadSummarySession } = require('../renderer/next/thread_summary_session');
const { mountThreadStatus: rawMountThreadSummary } = require('../renderer/next/thread_summary_view');
function mountThreadStatus(root, options) { require('./fixtures/shared_chat_view.cjs').installSharedChatView(root.ownerDocument.defaultView); return rawMountThreadSummary(root, options); }
const { ledgerSourceId, nativeSourceId, renderedSourceRow } = require('../renderer/next/thread_sources');
const { acceptedDesign, reviewDesign, retainedScreens } = require('../renderer/next/thread_design');
const stamp = '2026-12-22T17:30:00Z';
const source = { happened_at: stamp, subject_id: 'request-1', subject_kind: 'direct_message', subject_stream: 'example:chat' };
const common = sequence => ({ sequence, saved_at: stamp, source });
const objective = { ...common(1), kind: 'objective', text: 'Verify the published view' };
const decision = (sequence, active = true) => ({ ...common(sequence), kind: 'decision', choice: `Choice ${sequence}`, reason: 'Shared rationale', active });
const progress = { ...common(30), source: null, kind: 'progress', result: 'Passed', next: 'Review', owner: 'Reviewer' };
const checks = [{ ...common(29), kind: 'check', check_id: 'view', state: 'met', text: 'View checked' }];
const decisions = [decision(28), decision(20), decision(7, false), decision(4, false)];
const current = { objective, progress, checks, decisions: decisions.slice(0, 2) };
const freshness = { objective_present: true, last_visible_save_at: stamp, progress_at: stamp, operator_messages_since_save: 2 };
const events = Array.from({ length: 30 }, (_, i) => {
  const n = 30 - i; return [progress, objective, ...checks, ...decisions].find(row => row.sequence === n) || { ...common(n), kind: 'progress', result: 'Working', next: 'Continue', owner: 'Reviewer' };
});
function reply(id = 'thread-a', request = 'req', overrides = {}) {
  return { type: 'thread_ledger.thread.status.ok', thread_id: id, request_id: request, current, freshness, events: events.slice(0, 25), next_before: 6, ...overrides };
}
const flush = () => new Promise(resolve => setImmediate(resolve));

test('a page with a scope fact is read, with or without it in the current values', () => {
  const scope = { ...common(31), kind: 'scope', text: 'Web only' };
  const page = overrides => decodeThreadSummary(reply('thread-a', 'req', { events: [scope, ...events.slice(0, 24)], next_before: 7, ...overrides }), 'thread-a', 'req');
  assert.ok(page({ current: { ...current, scope } }));
  assert.ok(page({}));
  assert.equal(page({ current: { ...current, scope: objective } }), null);
  assert.equal(page({ events: [{ ...scope, source: null }, ...events.slice(0, 24)] }), null);
});

test('status page binds correlation and thread, validates exclusive cursors and current independently', () => {
  assert.ok(decodeThreadSummary(reply(), 'thread-a', 'req'));
  assert.equal(decodeThreadSummary(reply(), 'thread-b', 'req'), null);
  assert.equal(decodeThreadSummary(reply(), 'thread-a', 'different'), null);
  assert.equal(decodeThreadSummary(reply('thread-a', 'req', { next_before: 7 }), 'thread-a', 'req'), null);
  assert.equal(decodeThreadSummary(reply('thread-a', 'req', { events: [...events.slice(0, 24), events[23]] }), 'thread-a', 'req'), null);
  assert.equal(decodeThreadSummary(reply(), 'thread-a', 'req', 6), null);
  assert.equal(decodeThreadSummary(reply(), 'thread-a', 'req', null, true), null);
  assert.ok(decodeThreadSummary(reply('thread-a', 'req', { events: decisions, next_before: null }), 'thread-a', 'req', null, true));
  assert.ok(decodeThreadSummary(reply('thread-a', 'req', { freshness: { ...freshness, objective_present: null, operator_messages_since_save: null } }), 'thread-a', 'req'));
  assert.ok(decodeThreadSummary(reply('thread-a', 'req', { current: { objective: null, progress: null, checks: [], decisions: [] }, freshness: { objective_present: false, last_visible_save_at: null, progress_at: null, operator_messages_since_save: null }, events: [], next_before: null }), 'thread-a', 'req'));
});

test('independent feeds keep their own exclusive cursors, coalesce reads and ignore older pages after a refresh', async () => {
  const pending = [], sent = []; let sequence = 0, selection = 'thread-a';
  const session = createThreadSummarySession({ request: frame => { sent.push(frame); return new Promise(resolve => pending.push({ frame, resolve })); }, nextId: () => String(++sequence), onChange() {}, isCurrent: id => id === selection });
  session.clear(selection);
  const first = session.load(); assert.equal(first, session.load()); await flush();
  assert.equal(sent.length, 1);
  const done = (index, overrides = {}) => pending[index].resolve(reply(pending[index].frame.thread_id, pending[index].frame.request_id, overrides));
  done(0); await first;
  const more = session.load({ more: true }), filtered = session.load({ decisions: true }); await flush();
  assert.equal(sent[1].before, 6); assert.equal(sent[2].decisions, true); assert.equal(sent[2].before, undefined);
  done(2, { events: decisions, next_before: null }); await filtered;
  done(1, { events: events.slice(25), next_before: null, current: { ...current, progress: null } }); await more;
  assert.equal(session.snapshot().events.length, 30); assert.equal(session.snapshot().decisions.length, 4);
  assert.equal(session.snapshot().current.progress.result, 'Passed');
  assert.equal(session.snapshot().moreEvents, false);
  const recent = session.load(); await flush();
  selection = 'thread-b'; session.clear(selection); const next = session.load(); await flush();
  done(3); await recent; assert.equal(session.snapshot().current, null);
  done(4, { current: { ...current, progress: { ...progress, result: 'Second thread only' } } }); await next;
  assert.equal(session.snapshot().current.progress.result, 'Second thread only');
});

test('an unsupported or denied supplemental read clears authored data and permits retry', async () => {
  let denied = false, seq = 0;
  const session = createThreadSummarySession({ request: async frame => denied ? { type: 'error' } : reply(frame.thread_id, frame.request_id), nextId: () => String(++seq), isCurrent: () => true, onChange() {} });
  session.clear('thread-a'); await session.load(); assert.ok(session.snapshot().current);
  denied = true; await session.load(); assert.equal(session.snapshot().error, true); assert.equal(session.snapshot().current, null); assert.deepEqual(session.snapshot().events, []);
  denied = false; await session.load(); assert.equal(session.snapshot().error, false); assert.ok(session.snapshot().current);
});

test('exact source rejects a neighbor, preview, missing body and wrong correlation', () => {
  const row = { ...source, entry_kind: 'message', author: 'Operator', opening_words: 'Preview', detail: '', pointer: {}, source_missing: false, full_text: true, text: 'Exact body' };
  const result = { type: 'thread_ledger.timeline.ok', request_id: 'source-read', entries: [row], next_key: sourceKey(row) };
  assert.equal(decodeThreadSource(result, sourceKey(source), 'source-read').text, 'Exact body');
  for (const patch of [{ subject_id: 'adjacent' }, { full_text: false }, { source_missing: true }, { text: '' }]) {
    const changed = { ...row, ...patch }; assert.equal(decodeThreadSource({ ...result, entries: [changed], next_key: sourceKey(changed) }, sourceKey(source), 'source-read'), null);
  }
  assert.equal(decodeThreadSource(result, sourceKey(source), 'other-read'), null);
  assert.equal(decodeThreadSource({ ...result, entries: [row, row] }, sourceKey(source), 'source-read'), null);
});

test('loaded native and ledger source lookup uses occurrence identity and the rendered echo key', () => {
  const native = [{ id: 'optimistic-ui-id', isUser: true, threadSourceRequestId: source.subject_id }, { id: 'unrelated', isUser: true, messageId: source.subject_id }];
  assert.equal(nativeSourceId(native, source.subject_stream, source), 'optimistic-ui-id');
  assert.equal(nativeSourceId(native.slice(1), source.subject_stream, source), null);
  assert.equal(nativeSourceId(native, 'example:other', source), null);
  assert.equal(nativeSourceId([...native, { ...native[0], id: 'ambiguous' }], source.subject_stream, source), null);
  const answer = { ...source, subject_kind: 'direct_reply', subject_id: '42' };
  assert.equal(nativeSourceId([{ id: 'rendered', kind: 'ASSIST_TEXT', daemonSeq: 42 }], source.subject_stream, answer), 'rendered');
  assert.equal(nativeSourceId([{ id: 'wrong', kind: 'ASSIST_TEXT', messageId: '42' }], source.subject_stream, answer), null);
  const routed = { ...source, subject_kind: 'operator_message', subject_id: 'route-input' };
  assert.equal(nativeSourceId([{ id: 'saved', isUser: true, daemonSeq: 1, messageId: 'route-input' }], source.subject_stream, routed), 'saved');
  assert.equal(nativeSourceId([{ id: 'unsaved', isUser: true, messageId: 'route-input' }], source.subject_stream, routed), null);
  const publication = { ...source, subject_kind: 'publication', subject_id: 'posted' };
  assert.equal(nativeSourceId([{ id: 'published', kind: 'ASSIST_TEXT', messageId: 'publication:posted' }], source.subject_stream, publication), 'published');
  assert.equal(nativeSourceId([{ id: 'neighbor', kind: 'ASSIST_TEXT', messageId: 'posted' }], source.subject_stream, publication), null);
  const entry = { happenedAt: stamp, subjectKind: source.subject_kind, subjectId: source.subject_id, subjectStream: source.subject_stream,
    identity: [source.subject_kind, source.subject_stream, source.subject_id], chatIdentity: ['outgoing', source.subject_id] };
  assert.equal(ledgerSourceId([entry], source), JSON.stringify(entry.chatIdentity));
  assert.equal(ledgerSourceId([entry, entry], source), null);
  assert.equal(ledgerSourceId([entry], { ...source, happened_at: 'wrong' }), null);
  const doc = new JSDOM('<div><p></p></div>').window.document, row = doc.querySelector('p');
  row.dataset.transcriptKey = JSON.stringify(['', JSON.stringify(entry.chatIdentity)]);
  assert.equal(renderedSourceRow(doc.querySelector('div'), '', ledgerSourceId([entry], source)), row);
});

test('accepted design requires paired proof, a unique retained complete revision and original board membership on tap', () => {
  const revision = 'a'.repeat(64), key = { question_id: 'question', revision_id: revision };
  const review = { happenedAt: stamp, milestone: { ...key, kind: 'design_review' } };
  const approval = { happenedAt: stamp, milestone: { ...key, kind: 'design_result', outcome: 'approved' } };
  const project = { id: 'example', sync: 'verified', revision_id: 'b'.repeat(64), revisions: [{ revision_id: revision, complete: true }] };
  const catalog = { schema: 'design-catalog.v1', projects: [project] };
  assert.equal(acceptedDesign([approval], catalog), null);
  assert.equal(acceptedDesign([review, { ...approval, milestone: { ...approval.milestone, outcome: 'feedback' } }], catalog), null);
  assert.equal(acceptedDesign([review, approval], { ...catalog, projects: [] }), null);
  assert.equal(acceptedDesign([review, approval], { ...catalog, projects: [project, { ...project, id: 'other' }] }), null);
  const target = acceptedDesign([review, approval], catalog); assert.equal(target.revisionId, revision);
  const design = { project_id: 'example', design_id: 'review', revision_id: revision, screens: [{ view_id: 'overview', title: 'Overview' }] };
  const question = { type: 'prompt.status.ok', request_id: 'status', question: { question_id: 'question', current_thread_id: 'thread-a', envelope: { card: { kind: 'review', design } } } };
  assert.equal(reviewDesign(question, 'status', target, 'thread-b'), null);
  assert.equal(reviewDesign(question, 'status', { ...target, revisionId: 'b'.repeat(64) }, 'thread-a'), null);
  assert.equal(reviewDesign(question, 'status', target, 'thread-a'), design);
  const manifest = { project_id: 'example', revision_id: revision, complete: true, views: [{ id: 'overview', screenshots: [{ path: 'screen.png' }] }], designs: [{ id: 'review', title: 'Review', nodes: [{ type: 'screen', view: 'overview' }] }] };
  assert.match(retainedScreens(manifest, design).screens[0].url, /design-preview\/review\/overview$/);
  assert.equal(retainedScreens({ ...manifest, designs: [{ ...manifest.designs[0], id: 'other' }] }, design), null);
  assert.equal(retainedScreens({ ...manifest, designs: undefined }, design), null);
});

test('view preserves mounted draft, exact source return and freshness states', async () => {
  const dom = new JSDOM('<section><div class="chat"><div class="row">Exact source</div></div><div><textarea></textarea></div></section>', { pretendToBeVisual: true });
  const doc = dom.window.document, root = doc.querySelector('section'), body = doc.querySelector('.chat'), composer = root.lastElementChild;
  const view = mountThreadStatus(root, { body, composer }); const draft = composer.querySelector('textarea'); draft.value = 'Draft';
  view.update({ summary: { current, freshness, events: events.slice(0, 25), decisions, moreEvents: true }, generation: 1 });
  view.show(); assert.match(view.panel.textContent, /2 messages since save/); assert.doesNotMatch(view.panel.textContent, /May be behind/);
  view.update({ summary: { current, freshness: { ...freshness, operator_messages_since_save: 3 } }, generation: 1 }); assert.match(view.panel.textContent, /May be behind/);
  view.update({ summary: { current, freshness: { ...freshness, operator_messages_since_save: null } }, generation: 1 }); assert.doesNotMatch(view.panel.textContent, /Message count unknown/);
  assert.equal(root.querySelector('.thread-status-chip svg, .thread-status-chip [class*=ring]'), null, 'the Status button has no ring');
  const row = body.querySelector('.row'); row.getBoundingClientRect = () => ({ height: 20, top: 30, bottom: 50 }); body.getBoundingClientRect = () => ({ height: 100, top: 0, bottom: 100 });
  assert.equal(await view.jump(() => row), true); assert.ok(row.classList.contains('thread-source-highlight')); assert.equal(view.open, true);
  view.back(); assert.equal(view.open, true); assert.equal(row.classList.contains('thread-source-highlight'), false); assert.equal(draft.value, 'Draft');
  row.getBoundingClientRect = () => ({ height: 20, top: 120, bottom: 140 }); assert.equal(await view.jump(() => row), false); assert.equal(view.open, true);
  view.showSource(); assert.match(view.panel.textContent, /Source unavailable/); view.back();
  view.close(); assert.equal(composer.hidden, false); assert.equal(body.hidden, false); assert.equal(draft.value, 'Draft');
  view.destroy(); dom.window.close();
});
