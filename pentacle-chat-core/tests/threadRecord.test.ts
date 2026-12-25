import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  createThreadReplayBackoff, canWriteThreadRecord, closedDecision, threadRecordAppend, threadRecordLookup, decodeThreadRecord, matchesRecordTarget,
  threadRecordPresentation, threadPendingLookup, decodeThreadPending, createThreadOpening, type ThreadOpening,
} from '../src/services/threadRecord';
import { hasThreadAppendTarget } from '../src/services/threadTimeline';
import type { ThreadShow } from '../src/services/threadTimeline';

test('recovery paces a cold backlog, backs off and clears the clock on a receipt', t => {
  let now = 10;
  t.mock.method(Date, 'now', () => now);
  const due = createThreadReplayBackoff();
  assert.equal(due('a', true), false);
  assert.equal(due('b', true), false);
  now += 4999;
  assert.equal(due('a', true), false);
  now++;
  assert.equal(due('a', true), true);
  assert.equal(due('b', true), false);
  now += 5000;
  assert.equal(due('a', true), false);
  assert.equal(due('b', true), true);
  now += 5000;
  assert.equal(due('a', true), true);
  assert.equal(due('a', false), false);
  now += 60000;
  assert.equal(due('a', true), false);
});

const show: ThreadShow = {
  type: 'thread_ledger.thread.show.ok', title: 'Tempo', thread_id: 't',
  state: 'open', canonical_thread_id: 't', merged_into: null,
  append_protocol: 'composite_v2', lead_qualifies: false, append_target: null,
};
const original = { thread_id: 't', request_id: 'a', input: 'Two\nlines' };

test('a finished thread continues itself and an older saved choice keeps its destination', () => {
  const closed = {...show, state:'finished', revision:'r', closed_protocol:'composite_v2'};
  assert.deepEqual(closedDecision(closed, 't'), {route:'reopen', expected_revision:'r'});
  assert.deepEqual(closedDecision(closed, 't', {route:'reopen', expected_revision:'old'}), {route:'reopen', expected_revision:'r'});
  assert.equal(closedDecision(show, 't'), undefined);
  assert.equal(closedDecision(show, 't', {route:'reopen', expected_revision:'old'}), undefined);
  assert.equal(closedDecision({...closed, merged_into:'other'}, 't'), undefined);
  const existing = {route:'existing', destination_id:'d', expected_revision:'old'} as const;
  assert.deepEqual(closedDecision(closed, 't', existing), {...existing, expected_revision:'r'});
  assert.deepEqual(closedDecision(show, 't', existing), existing);
});

test('closed decisions bind the original source, revision and destination through recovery', () => {
  const closed = {...show, state:'finished', revision:'r', closed_protocol:'composite_v2'};
  const choice = {route:'existing', expected_revision:'r', destination_id:'d'} as const;
  assert.equal(matchesRecordTarget(closed, 't', true), false);
  assert.equal(matchesRecordTarget(closed, 't', true, choice), true);
  assert.equal(matchesRecordTarget(show, 't', true, choice), false);
  assert.equal(matchesRecordTarget({...closed, merged_into:'other'}, 't', true, choice), false);
  assert.equal(matchesRecordTarget(closed, 't', true, {...choice,expected_revision:'old'}), false);
  assert.throws(() => threadRecordAppend({...original,closed_decision:{...choice,destination_id:'t'}}));
  const write = threadRecordAppend({...original, closed_decision:choice});
  const read = threadRecordLookup(original, 'b');
  const saved = {type:read.type+'.ok',request_id:'b',thread_id:'t',original_request_id:'a',state:'saved',dispatch_id:'work'};
  assert.equal(decodeThreadRecord(saved, read, undefined, choice), null);
  assert.equal(decodeThreadRecord({...saved,destination_thread_id:'wrong'}, read, undefined, choice), null);
  assert.deepEqual(decodeThreadRecord({...saved,destination_thread_id:'d'}, read, undefined, write.closed_decision),
    {state:'saved', dispatch_id:'work', destination_thread_id:'d'});
});

test('first message keeps an offline ID, rejects competing changes and preserves a newer draft', async () => {
  const input = '  One\n two  ';
  let saved: ThreadOpening = {draft: input};
  let online = false, id = 0, calls = 0;
  const service = createThreadOpening({
    nextId: () => String(++id), online: () => online,
    update: async change => saved = change(saved),
    async transport(frame) {
      calls++;
      assert.equal(saved.pending?.state, 'sending');
      if ('input' in frame) {
        assert.equal(frame.input, input);
        assert.equal(frame.request_id, '1');
        throw new Error('Acknowledgment lost');
      }
      return {type: frame.type + '.ok', request_id: frame.request_id, state: 'saved',
        original_request_id: calls === 2 ? 'wrong' : '1', thread_id: 'first', dispatch_id: 'dispatch'};
    },
  });
  assert.equal((await service.submit(input)).saved.pending?.state, 'failed');
  assert.equal(calls, 0);
  online = true;
  await service.edit('newer');
  await assert.rejects(service.submit('changed', '1'));
  await service.submit(input, '1');
  assert.equal(saved.pending?.state, 'sending');
  await assert.rejects(service.submit(input, '1'));
  assert.equal((await service.check('1')).threadId, undefined);
  assert.equal(saved.pending?.input, input);
  assert.equal((await service.check('1')).threadId, 'first');
  assert.deepEqual(saved, {draft:'newer'});
  assert.equal(calls, 3);
});

test('ambiguous start errors cannot unlock a new submission, even across restart', async () => {
  const denied = {type: 'thread_ledger.thread.start.v2.error', request_id: 'opening', error_code: 'thread_append_v2_disabled'};
  for (const patch of [{type:'error'}, {request_id:'other'}, {error_code:'timeout'}, {dispatch_id:'route'},
    {thread_id:'somewhere'}, {error_code:'thread_public_append_request_conflict'}]) {
    let saved: ThreadOpening = {draft:'exact'};
    const service = createThreadOpening({online: () => true, nextId: () => 'opening',
      update: async change => saved = change(saved), transport: async () => ({...denied, ...patch})});
    await service.submit('exact');
    assert.deepEqual(saved.pending, {request_id:'opening', input:'exact', state:'sending'});
    await assert.rejects(service.resume('opening'));
    await assert.rejects(service.submit('exact', 'opening'));
  }
});

test('only an explicitly capable, freshly selected thread can save without a lead', () => {
  assert.equal(canWriteThreadRecord(show, 't', true), true);
  assert.equal(hasThreadAppendTarget(show, 't', true), false);
  assert.equal(canWriteThreadRecord(show, 't', false), false);
  assert.equal(canWriteThreadRecord(show, 'other', true), false);
  assert.equal(canWriteThreadRecord({...show, state: 'parked'}, 't', true), true);
  for (const patch of [{state: 'finished'}, {state: 'parked', append_protocol: undefined}, {merged_into: 'other'},
    {canonical_thread_id: 'other'}, {append_protocol: 'composite_v1'}, {append_protocol: undefined}]) {
    assert.equal(canWriteThreadRecord({...show, ...patch}, 't', true), false);
  }
});

test('wire excludes stale lead, retry chain and draft metadata. Retry keeps the same ID', () => {
  const stale = {...original, expected_lead: {stream_id: 'old'}, retry_of: 'old', local: true};
  const append = threadRecordAppend(stale);
  assert.deepEqual(append, {type: 'thread_ledger.thread.append.v2', ...original});
  assert.deepEqual(threadRecordAppend(original), append);
  assert.deepEqual(threadRecordLookup(stale, 'b'), {type: 'thread_ledger.thread.append.status.v2',
    thread_id: 't', request_id: 'b', original_request_id: 'a'});
  assert.throws(() => threadRecordLookup(stale, 'a'));
  assert.throws(() => threadRecordLookup(stale, ' '));
  assert.throws(() => threadRecordAppend({...original, input: ' '}));
});

const save = {type: 'thread_ledger.thread.append.v2.ok', thread_id: 't',
  request_id: 'a', dispatch_id: 'route', state: 'saved'};
const status = {...save, type: 'thread_ledger.thread.append.status.v2.ok', original_request_id: 'a', request_id: 'b'};
const lookup = threadRecordLookup(original, 'b');
const append = threadRecordAppend(original);

test('a missing acknowledgment permits lookup only, and only proven pre-submit failure offers Retry', () => {
  const unknown = {type: status.type, request_id: 'b', thread_id: 't', original_request_id: 'a', state: 'unknown'};
  assert.equal(decodeThreadRecord(unknown, lookup)?.state, 'unknown');
  assert.equal(decodeThreadRecord({...unknown, dispatch_id: 'route'}, lookup), null);
  assert.equal(decodeThreadRecord({...save, state:'unknown'}, append), null);
  assert.deepEqual(threadRecordPresentation('unknown'), {state:'sending', working:false, retry:false});
  assert.deepEqual(threadRecordPresentation('not_submitted'), {state:'failed', working:false, retry:true});
  assert.deepEqual(threadRecordPresentation('draft'), {state:'draft', working:false, retry:false});
});

test('a saved message stays sent through late lookups. Resolving changes only Working', () => {
  assert.equal(decodeThreadRecord(save, append)?.state, 'saved');
  for (const state of ['saved', 'answered', 'dropped'] as const) {
    const record = decodeThreadRecord({...status, state}, lookup, 'route');
    assert.equal(record?.state, state);
    assert.deepEqual(threadRecordPresentation(state), {state:'sent', working:state==='saved', retry:false});
  }
  for (const patch of [{state:'not_delivered'}, {state:'delivered'}, {state:'failed_after_delivery'},
    {dispatch_id:'other'}, {dispatch_id:' '}, {thread_id:'other'}, {request_id:'a'},
    {original_request_id:'other'}, {type:save.type}, {type:'thread_ledger.thread.append.status.ok'}]) {
    assert.equal(decodeThreadRecord({...status, ...patch}, lookup, 'route'), null);
  }
  assert.equal(decodeThreadRecord(status, append), null);
  assert.equal(decodeThreadRecord({...save,original_request_id:'other'}, append), null);
  assert.equal(decodeThreadRecord({...status,state:'unknown',dispatch_id:undefined}, lookup, 'route'), null);
  const {dispatch_id, ...noDispatch} = status;
  assert.equal(decodeThreadRecord({...noDispatch,state:'unknown'}, lookup, dispatch_id), null);
});

test('pending pages cannot mix conversations, repeat IDs, or loop through old cursors', () => {
  const read = threadPendingLookup('t', 'read', 4);
  assert.deepEqual(read, {type:'thread_ledger.thread.pending.v2', thread_id:'t', request_id:'read', after_key:4});
  assert.throws(() => threadPendingLookup('t', 'read', 0));
  assert.throws(() => threadPendingLookup('t', 'read', Number.MAX_SAFE_INTEGER + 1));
  const item = {thread_id:'t', request_id:'a', dispatch_id:'route', state:'saved'};
  const page = {type:read.type+'.ok', thread_id:'t', request_id:'read', pending:[item], next_key:6};
  assert.deepEqual(decodeThreadPending(page, read), {pending:[item], next_key:6});
  assert.deepEqual(decodeThreadPending({...page, pending:[], next_key:null}, read), {pending:[], next_key:null});
  for (const patch of [{thread_id:'elsewhere'}, {request_id:'older'}, {next_key:4}, {next_key:3},
    {pending:[item,item]}, {pending:[{...item,thread_id:'elsewhere'}]}, {pending:[{...item,state:'answered'}]},
    {pending:[{...item,request_id:''}]}, {pending:[{...item,dispatch_id:null}]}]) {
    assert.equal(decodeThreadPending({...page,...patch}, read), null);
  }
});

test('opening consumption follows durable transition and precedes transport; failed writes do not consume', async () => {
  let saved: ThreadOpening = { draft: 'exact' };
  const events: string[] = [];
  const service = createThreadOpening({ nextId: () => 'opening', online: () => true,
    update: async change => { saved = change(saved); events.push('stored'); return saved; },
    transport: async () => { events.push('transport'); throw Error('offline'); } });
  await service.submit('exact', undefined, state => {
    events.push('consumed');
    assert.equal(state.draft, '');
    assert.equal(state.pending?.request_id, 'opening');
  });
  assert.deepEqual(events.slice(0, 3), ['stored', 'consumed', 'transport']);
  let consumed = false;
  const failed = createThreadOpening({ nextId: () => 'other', online: () => true,
    update: async () => { throw Error('disk'); }, transport: async () => { throw Error('unexpected transport'); } });
  await assert.rejects(failed.submit('exact', undefined, () => { consumed = true; }));
  assert.equal(consumed, false);
});

test('a linked opening keeps its source across offline retry, restart and replay', async t => {
  let now = 1000, id = 0, online = false;
  t.mock.method(Date, 'now', () => now);
  const linked_from = 'thr-' + 'a'.repeat(32);
  let saved: ThreadOpening = {draft: ''};
  const sent: unknown[] = [];
  const bind = () => createThreadOpening({
    nextId: () => String(++id), online: () => online,
    update: async change => saved = change(saved),
    async transport(frame) {
      if ('input' in frame) { sent.push(frame); throw new Error('Lost reply'); }
      return {...frame, type: frame.type + '.ok', state: 'unknown'};
    },
  });
  const first = bind();
  await first.setSource(linked_from);
  await first.edit('Question');
  await assert.rejects(first.submit('Question'));
  await first.submit('Question', undefined, undefined, linked_from);
  assert.equal(saved.pending?.linked_from, linked_from);
  assert.equal(saved.linked_from, undefined);
  const request = saved.pending!.request_id;
  await assert.rejects(first.setSource('thr-' + 'b'.repeat(32)));
  online = true;
  const second = bind();
  await second.edit('Unrelated draft');
  await second.submit('Question', request);
  await second.check(request);
  now += 5000;
  await second.check(request);
  const expected = {type: 'thread_ledger.thread.start.v2', request_id: request, input: 'Question', linked_from};
  assert.deepEqual(sent, [expected, expected]);
  assert.equal(saved.draft, 'Unrelated draft');
  assert.equal(saved.linked_from, undefined);
});

test('a refused linked opening keeps the original link for explicit resume', async () => {
  let saved: ThreadOpening = {draft: ''};
  const service = createThreadOpening({
    nextId: () => 'open', online: () => true, update: async change => saved = change(saved),
    transport: async frame => ({type: frame.type + '.error', request_id: frame.request_id,
      error_code: 'thread_public_append_unauthorized'}),
  });
  const source = 'thr-' + 'b'.repeat(32);
  await assert.rejects(service.setSource('invalid'));
  await service.setSource(source);
  await service.edit('Question');
  await service.submit('Question', undefined, undefined, source);
  assert.equal(saved.refused?.[0].linked_from, source);
  assert.equal((await service.resume('open')).linked_from, source);
  await assert.rejects(service.setSource('thr-' + 'a'.repeat(32)));
  assert.equal((await service.setSource(undefined)).draft, 'Question');
  assert.equal(saved.linked_from, undefined);
});
