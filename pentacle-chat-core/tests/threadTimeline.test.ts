import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import {
  decodeThreadList, decodeThreadShow, hasThreadAppendTarget, decodeThreadTimeline,
  threadEntryBody, threadEntryPresentation, decodeThreadAppend, decodeThreadAppendStatus,
  orderThreadsByRecent, threadTurnDisplayState,
} from '../src/services/threadTimeline';
import type { ThreadTimelineEntry } from '../src/services/threadTimeline';

const bytes = readFileSync(new URL('./fixtures/thread-wire-v1.json', import.meta.url));
const fixture = JSON.parse(bytes.toString('utf8'));
const thread = fixture.show.thread_id as string;
const original = fixture.append_request.request_id as string;

test('common fixture is the frozen six-row wire and preserves merge and overview facts', () => {
  assert.equal(createHash('sha256').update(bytes).digest('hex'), '5c30b3fbe88bddabd3d1f525b88413b269c33d0486057eee9175bfc5507b34a9');
  const list = decodeThreadList(fixture.list);
  assert.ok(list); assert.equal(list.threads.length, 2);
  assert.equal(list.threads[0].thread_id, thread);
  assert.equal(list.threads[0].canonical_thread_id, thread);
  assert.equal(list.threads[0].state, 'open');
  assert.equal(list.threads[1].state, 'finished');
  assert.equal(list.threads[1].merged_into, thread);
  assert.equal(list.threads[1].canonical_thread_id, thread);
  assert.notEqual(list.threads[1].thread_id, thread);
  assert.equal(list.threads[0].waiting, false);
  assert.equal(list.threads[0].last_visible_at, '2026-12-20T03:00:06Z');
  assert.deepEqual(list.threads[0].qualified_lead, fixture.show.lead);
  assert.equal('qualified_lead' in list.threads[1], false);
  const page = decodeThreadTimeline(fixture.timeline);
  assert.ok(page); assert.equal(page.entries.length, 6);
  for (let i = 0; i < page.entries.length; i++) {
    const row: ThreadTimelineEntry = page.entries[i];
    const expected = fixture.timeline.entries[i];
    assert.equal(row.author, expected.author);
    assert.deepEqual(row.pointer, expected.pointer);
    assert.equal(row.request_id, expected.request_id);
    assert.equal(row.subject_id, expected.subject_id);
    assert.equal(row.subject_stream, expected.subject_stream);
    assert.equal(threadEntryBody(row).text, expected.full_text === true ? expected.text : expected.opening_words);
  }
  assert.equal(threadEntryBody(page.entries[0]).text, 'Both checks passed.\nReady.');
  assert.equal(threadEntryBody(page.entries[3]).full, false);
  assert.equal(threadEntryBody(page.entries[3]).sourceMissing, true);
  assert.equal(page.entries[3].author, 'unknown');
  assert.deepEqual(page.next_key, fixture.timeline.next_key);
  assert.deepEqual(page.entries.map(threadEntryPresentation), ['reply', 'input', 'activity', 'reply', 'input', 'reply']);
});

test('show capability fails closed on stale, old, changed and merged targets', () => {
  const show = decodeThreadShow(fixture.show, thread);
  assert.ok(show); assert.equal(hasThreadAppendTarget(show, thread, true), true);
  assert.equal(hasThreadAppendTarget(show, thread, false), false);
  const stale = decodeThreadShow(fixture.stale_show, thread);
  assert.ok(stale); assert.equal(hasThreadAppendTarget(stale, thread, true), false);
  assert.equal(decodeThreadShow(fixture.show, 'another-thread'), null);
  for (const changed of [
    { append_protocol: undefined }, { append_protocol: 'legacy' }, { append_target: null },
    { lead_qualifies: false }, { state: 'finished' },
    { canonical_thread_id: 'other', merged_into: 'other' },
  ]) {
    const decoded = decodeThreadShow({ ...fixture.show, ...changed }, thread);
    assert.ok(decoded); assert.equal(hasThreadAppendTarget(decoded, thread, true), false);
  }
  assert.equal(decodeThreadShow({ ...fixture.show, append_target: { stream_id: 'seat' } }, thread), null);
});

test('pagination validates final source tuple before display ordering, including ties and empty pages', () => {
  const source = fixture.timeline;
  assert.ok(decodeThreadTimeline(source));
  assert.equal(decodeThreadTimeline({ ...source, next_key: ['wrong', ...source.next_key.slice(1)] }), null);
  assert.equal(decodeThreadTimeline({ ...source, next_key: null }), null);
  assert.ok(decodeThreadTimeline({ type: 'thread_ledger.timeline.ok', entries: [], next_key: null }));
  assert.equal(decodeThreadTimeline({ type: 'thread_ledger.timeline.ok', entries: [], next_key: source.next_key }), null);
  const last = source.entries[5], tied = { ...source.entries[4], happened_at: last.happened_at };
  const pair = { type: 'thread_ledger.timeline.ok', entries: [tied, last], next_key: source.next_key };
  assert.ok(decodeThreadTimeline(pair));
  assert.equal(decodeThreadTimeline({ ...pair, next_key: [tied.happened_at, tied.subject_id, tied.subject_kind, tied.subject_stream] }), null);
  assert.equal(decodeThreadTimeline({ ...source, entries: [{ ...source.entries[0], author: null }] }), null);
  assert.equal(decodeThreadTimeline({ ...source, entries: [{ ...source.entries[0], pointer: null }] }), null);
});

test('append and pure status replies require exact type, destination and correlation echoes', () => {
  assert.ok(decodeThreadAppend(fixture.append, thread, original));
  assert.equal(decodeThreadAppend({ ...fixture.append, thread_id: 'other' }, thread, original), null);
  assert.equal(decodeThreadAppend({ ...fixture.append, request_id: 'other' }, thread, original), null);
  assert.equal(decodeThreadAppend({ ...fixture.append, type: 'send.result' }, thread, original), null);
  for (const status of fixture.status_examples) {
    const parsed = decodeThreadAppendStatus(status, thread, status.request_id, original);
    assert.ok(parsed); assert.equal(parsed.state, status.state);
    assert.equal(threadTurnDisplayState(parsed), status.state === 'unknown' ? 'pending' : status.state);
  }
  const status = fixture.status;
  assert.ok(decodeThreadAppendStatus(status, thread, 'read-01', original));
  assert.equal(decodeThreadAppendStatus({ ...status, original_request_id: 'other' }, thread, 'read-01', original), null);
  assert.equal(decodeThreadAppendStatus({ ...status, request_id: 'other' }, thread, 'read-01', original), null);
  assert.equal(decodeThreadAppendStatus({ ...status, thread_id: 'other' }, thread, 'read-01', original), null);
  assert.equal(decodeThreadAppendStatus({ ...status, type: 'thread_ledger.thread.append.v1.ok' }, thread, 'read-01', original), null);
  assert.equal(decodeThreadAppendStatus({ ...status, request_id: original }, thread, original, original), null);
  assert.equal(decodeThreadAppendStatus({ ...status, state: 'invented' }, thread, 'read-01', original), null);
});

test('recent sorts waiting first, then supplied activity, with deterministic ties and unknown last', () => {
  const base = fixture.list.threads[0];
  const rows = [
    { ...base, thread_id: 'z', waiting: false, last_visible_at: null },
    { ...base, thread_id: 'b', waiting: false, last_visible_at: '2026-01-02T00:00:00Z' },
    { ...base, thread_id: 'a', waiting: false, last_visible_at: '2026-01-02T00:00:00Z' },
    { ...base, thread_id: 'w', waiting: true, last_visible_at: '2026-01-01T00:00:00Z' },
  ];
  assert.deepEqual(orderThreadsByRecent(rows).map(row => row.thread_id), ['w', 'a', 'b', 'z']);
  assert.deepEqual(rows.map(row => row.thread_id), ['z', 'b', 'a', 'w']);
});

for (const operation of ['append', 'status'] as const) {
  const decode = (value: unknown, expected?: string) => operation === 'append'
    ? decodeThreadAppend(value, thread, original, expected)
    : decodeThreadAppendStatus(value, thread, fixture.status.request_id, original, expected);
  const base = fixture[operation];
  const dispatch = fixture.append.dispatch_id;

  test(operation + ' requires a dispatch ID for every known state', () => {
    for (const { state } of fixture.status_examples) {
      if (state === 'unknown') continue;
      const valid = { ...base, state };
      assert.equal(decode(valid)?.dispatch_id, dispatch);
      assert.equal(decode(valid, dispatch)?.state, state);
      const missing = { ...valid };
      delete missing.dispatch_id;
      assert.equal(decode(missing), null, state);
      for (const invalid of [null, '', '   ', 42]) {
        assert.equal(decode({ ...valid, dispatch_id: invalid }), null, state);
      }
    }
  });

  test(operation + ' rejects a changed dispatch ID for the same request', () => {
    assert.equal(decode({ ...base, dispatch_id: dispatch + '-other' }, dispatch), null);
  });

  test(operation + ' treats unknown as pending without accepting a dispatch ID', () => {
    const unknown = { ...base, state: 'unknown' };
    delete unknown.dispatch_id;
    assert.equal(threadTurnDisplayState(decode(unknown)!), 'pending');
    assert.equal(threadTurnDisplayState(decode(unknown, dispatch)!), 'pending');
    assert.equal(decode({ ...unknown, dispatch_id: dispatch }), null);
    assert.equal(decode({ ...unknown, dispatch_id: null }), null);
  });
}

test('list status preview and attention are optional independent fields', () => {
  const source = JSON.parse(readFileSync(new URL('./fixtures/thread-list-preview-v1.json', import.meta.url), 'utf8')).list;
  const decoded = decodeThreadList(source);
  assert.ok(decoded);
  assert.deepEqual(decoded.threads.map(row => row.thread_id), source.threads.map((row: any) => row.thread_id));
  assert.equal(decoded.threads[0].status_preview, 'The scroll fix is in review.');
  assert.equal(decoded.threads[1].waiting, true);
  assert.equal(decoded.threads[3].waiting, undefined);
  assert.equal(decoded.threads[4].waiting, undefined);
  assert.equal(decoded.threads[4].status_preview, undefined);
  assert.equal(source.threads[4].waiting, 'true');
});

test('malformed or oversized preview alone is omitted and Unicode codepoint limits are exact', () => {
  const row = fixture.list.threads[0];
  const valid = '🎵'.repeat(159) + '…';
  for (const status_preview of [null, false, 7, {}, [], '', '  ', 'a\nb', 'a\t b', 'a  b', 'a\u00a0b', '🎵'.repeat(161)]) {
    const list = decodeThreadList({ ...fixture.list, threads: [{ ...row, status_preview }] });
    assert.ok(list);
    assert.equal(list.threads[0].status_preview, undefined);
    assert.equal(list.threads[0].thread_id, row.thread_id);
    assert.equal(list.threads[0].waiting, row.waiting);
  }
  assert.equal(decodeThreadList({ ...fixture.list, threads: [{ ...row, status_preview: valid }] })?.threads[0].status_preview, valid);
});


test('malformed optional visible time is omitted independently from the browse row', () => {
  const row = { ...fixture.list.threads[0], waiting: true, status_preview: 'Proven progress' };
  for (const last_visible_at of [17, false, {}, [], '', 'not a timestamp']) {
    const list = decodeThreadList({ ...fixture.list, threads: [{ ...row, last_visible_at }, fixture.list.threads[1]] });
    assert.ok(list);
    assert.equal(list.threads.length, 2);
    assert.equal(list.threads[0].thread_id, row.thread_id);
    assert.equal(list.threads[0].last_visible_at, undefined);
    assert.equal(list.threads[0].waiting, true);
    assert.equal(list.threads[0].status_preview, 'Proven progress');
  }
  for (const last_visible_at of [null, '2026-12-20T03:00:06Z']) {
    assert.equal(decodeThreadList({ ...fixture.list, threads: [{ ...row, last_visible_at }] })?.threads[0].last_visible_at, last_visible_at);
  }
});

test('invalid optional publication request IDs do not remove a page or give it an input identity', () => {
  const { entries, next_key } = fixture.timeline;
  for (const request_id of [null, '', '  ', 0, false, [], {}]) {
    const publication = Object.freeze({ ...entries[0], subject_kind: 'publication', entry_kind: 'publication', request_id });
    const wire = { ...fixture.timeline, entries: [publication, ...entries.slice(1)] };
    const page = decodeThreadTimeline(wire);
    assert.ok(page);
    assert.equal('request_id' in page.entries[0], false);
    assert.deepEqual(page.entries[0], (({request_id, ...row}) => row)(publication));
    assert.equal(page.entries[1], entries[1]);
    assert.equal(page.next_key, next_key);
    assert.equal(decodeThreadTimeline({ ...wire, next_key: null }), null);
    assert.equal(decodeThreadTimeline({ ...wire, entries: [{ ...publication, subject_id: '' }, ...entries.slice(1)] }), null);
  }
  assert.equal(decodeThreadTimeline(fixture.timeline), fixture.timeline);
});
