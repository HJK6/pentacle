'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { createFixtureReadAdapter } = require('../renderer/next/thread_read_session');
const flush = () => new Promise(resolve => setImmediate(resolve));
const list = threads => ({ type: 'thread_ledger.thread.list.ok', threads });
const row = { thread_id: 'a', title: 'Thread A', state: 'open', canonical_thread_id: 'a', merged_into: null };
const event = { subject_kind: 'direct_reply', subject_stream: 'fixture:lead', subject_id: '1',
  entry_kind: 'direct_reply', happened_at: '2026-01-01T00:00:00Z', author: 'fixture',
  opening_words: 'Synthetic answer', detail: '', source_missing: false, pointer: {},
  full_text: true, text: 'Synthetic answer' };
const page = { type: 'thread_ledger.timeline.ok', paused: false, reached: {}, text: '', entries: [event],
  next_key: [event.happened_at, event.subject_id, event.subject_kind, event.subject_stream] };

for (const scenario of ['removed', 'merged']) {
  test(`list refresh ${scenario} invalidates a selected thread and discards its late page`, async () => {
    let current = [row], completePage;
    const requests = [];
    const adapter = createFixtureReadAdapter({ request: async payload => {
      requests.push(payload);
      if (payload.type === 'thread_ledger.thread.list') return list(current);
      if (payload.type === 'thread_ledger.thread.show') return { type: 'thread_ledger.thread.show.ok', ...row };
      if (payload.type === 'thread_ledger.timeline') return new Promise(resolve => { completePage = resolve; });
      throw new Error('Unexpected fixture request');
    } });
    await adapter.loadList();
    const pending = adapter.select('a'); await flush();
    assert.equal(typeof completePage, 'function', 'timeline request was actually started');
    current = scenario === 'removed' ? [] : [{ ...row, canonical_thread_id: 'b', merged_into: 'b' }];
    await adapter.loadList();
    const invalid = adapter.snapshot();
    assert.equal(invalid.selected, null); assert.equal(invalid.context, null);
    assert.deepEqual(invalid.history, []); assert.equal(invalid.error, 'Thread unavailable');
    completePage(page); await pending;
    const after = adapter.snapshot();
    assert.equal(after.selected, null); assert.deepEqual(after.history, []); assert.equal(after.nextKey, null);
    assert.equal(requests.some(request => request.thread_id === 'b' || request.thread === 'b'), false);
  });
}

test('unchanged selected thread accepts its own late page after a valid list refresh', async () => {
  let completePage;
  const adapter = createFixtureReadAdapter({ request: async payload => {
    if (payload.type === 'thread_ledger.thread.list') return list([row]);
    if (payload.type === 'thread_ledger.thread.show') return { type: 'thread_ledger.thread.show.ok', ...row };
    if (payload.type === 'thread_ledger.timeline') return new Promise(resolve => { completePage = resolve; });
    throw new Error('Unexpected fixture request');
  } });
  await adapter.loadList(); const pending = adapter.select('a'); await flush();
  await adapter.loadList();
  assert.equal(adapter.snapshot().selected, 'a');
  completePage(page); await pending;
  assert.equal(adapter.snapshot().selected, 'a');
  assert.equal(adapter.snapshot().history[0].text, 'Synthetic answer');
  assert.deepEqual(adapter.snapshot().nextKey, page.next_key);
});

test('a failed list refresh clears the selected data instead of retaining stale authorization', async () => {
  let unavailable = false;
  const adapter = createFixtureReadAdapter({ request: async payload => {
    if (payload.type === 'thread_ledger.thread.list') {
      if (unavailable) throw new Error('unavailable');
      return list([row]);
    }
    if (payload.type === 'thread_ledger.thread.show') return { type: 'thread_ledger.thread.show.ok', ...row };
    if (payload.type === 'thread_ledger.timeline') return page;
    throw new Error('Unexpected fixture request');
  } });
  await adapter.loadList(); await adapter.select('a'); unavailable = true; await adapter.loadList();
  assert.equal(adapter.snapshot().selected, null); assert.equal(adapter.snapshot().context, null);
  assert.deepEqual(adapter.snapshot().history, []); assert.equal(adapter.snapshot().error, 'List unavailable');
});


test('minimal unregistered show keeps original selection unavailable without loading history or redirecting', async () => {
  const requests = [];
  const adapter = createFixtureReadAdapter({ request: async payload => {
    requests.push(payload);
    if (payload.type === 'thread_ledger.thread.show') return { type: 'thread_ledger.thread.show.ok', thread_id: 'a', state: 'unregistered' };
    throw new Error('Unexpected request');
  } });
  await adapter.select('a');
  const state = adapter.snapshot();
  assert.equal(state.selected, 'a'); assert.equal(state.context, null);
  assert.deepEqual(state.history, []); assert.equal(state.nextKey, null);
  assert.equal(state.error, 'Thread unavailable');
  assert.deepEqual(requests.map(request => request.type), ['thread_ledger.thread.show']);
});

test('refresh adds a correlated answer without losing the earlier source cursor', async () => {
  let current = page;
  const adapter = createFixtureReadAdapter({ request: async payload => {
    if (payload.type === 'thread_ledger.thread.show') return { type: 'thread_ledger.thread.show.ok', ...row };
    if (payload.type === 'thread_ledger.timeline') return current;
    throw new Error('unexpected');
  } });
  await adapter.select('a'); const cursor = adapter.snapshot().nextKey;
  const answer = { ...event, subject_id: '2', request_id: 'request-2', text: 'Correlated reply' };
  current = { ...page, entries: [answer, event], next_key: page.next_key };
  await adapter.refreshLatest();
  const result = adapter.snapshot();
  assert.deepEqual(result.nextKey, cursor);
  assert.equal(result.history.find(item => item.text === 'Correlated reply').requestId, 'request-2');
  assert.equal(result.history.length, 2);
});

test('open_attention refresh revalidates a filtered selection by ID without losing history', async () => {
  let visible = true, allowed = true;
  const adapter = createFixtureReadAdapter({ request: async payload => {
    if (payload.type === 'thread_ledger.thread.list') {
      assert.equal(payload.view, 'open_attention');
      return { ...list(visible ? [row] : []), view: payload.view };
    }
    if (payload.type === 'thread_ledger.thread.show' && allowed) {
      return { type: 'thread_ledger.thread.show.ok', ...row, state: visible ? 'open' : 'finished' };
    }
    if (payload.type === 'thread_ledger.timeline') return page;
    throw new Error('Revoked');
  } });
  await adapter.loadList();
  assert.equal(adapter.snapshot().list.length, 1);
  await adapter.select('a');
  visible = false;
  await adapter.loadList();
  const state = adapter.snapshot();
  assert.deepEqual(state.list, []);
  assert.equal(state.selected, 'a');
  assert.equal(state.context.threadState, 'finished');
  assert.equal(state.history.length, 1);
  allowed = false;
  await adapter.loadList();
  assert.equal(adapter.snapshot().selected, null);
  assert.deepEqual(adapter.snapshot().history, []);
});

test('a late revalidation of a filtered thread keeps the name of a newer reading', async () => {
  let visible = true, hold = false, answerOld;
  const show = title => ({ type: 'thread_ledger.thread.show.ok', ...row, title, state: visible ? 'open' : 'finished' });
  const adapter = createFixtureReadAdapter({ request: async payload => {
    if (payload.type === 'thread_ledger.thread.list') return { ...list(visible ? [row] : []), view: payload.view };
    if (payload.type === 'thread_ledger.timeline') return page;
    return hold ? new Promise(resolve => { answerOld = () => resolve(show('Thread A')); }) : show(visible ? 'Thread A' : 'New name');
  } });
  await adapter.loadList(); await adapter.select('a');
  visible = false; hold = true;
  const filtered = adapter.loadList(); await flush();
  assert.equal(typeof answerOld, 'function', 'the older read is on its way');
  hold = false;
  await adapter.refreshLatest({ refreshFiling: true });
  assert.equal(adapter.snapshot().context.title, 'New name');
  answerOld(); await filtered;
  assert.equal(adapter.snapshot().context.title, 'New name');
  assert.equal(adapter.snapshot().context.threadState, 'finished', 'the revalidation still brings its state');
});

test('inventory refresh reprojects only the last accepted rows with stable group identities', async () => {
  let inventory = { inventory: { lanes: [{ lane_id: 'x', title: 'Old' }] }, inventoryCurrent: true };
  const filed = { ...row, filing: { home_lane: 'x', color_key: 'gray' } }, requests = [];
  let release;
  const adapter = createFixtureReadAdapter({ getInventory: () => inventory, request(payload) {
    requests.push(payload);
    if (requests.length === 1) return Promise.resolve(list([filed]));
    return new Promise(resolve => { release = resolve; });
  } });
  await adapter.loadList();
  assert.equal(adapter.snapshot().list[0].lane, 'Old');
  const delayed = adapter.loadList();
  inventory = { inventory: { lanes: [{ lane_id: 'x', title: 'Renamed' }] }, inventoryCurrent: true };
  adapter.refreshInventory();
  assert.equal(adapter.snapshot().list[0].lane, 'Renamed');
  assert.equal(requests.length, 2);
  inventory = { ...inventory, inventoryCurrent: false };
  adapter.refreshInventory();
  assert.equal(adapter.snapshot().list[0].lane, 'Lane unavailable');
  release(list([filed])); await delayed;
  assert.equal(adapter.snapshot().list[0].laneGroupKey, 'lane:x');
  assert.equal(adapter.snapshot().list[0].lane, 'Lane unavailable');
  adapter.clear(); adapter.refreshInventory();
  assert.deepEqual(adapter.snapshot().list, []);
});

test('initial and native show supplement facts; timeline refresh and stale detail clear them without changing history', async () => {
  const filed = { ...row, filing: { home_lane: null, color_key: 'gray' }, waiting: true };
  let shown = { type: 'thread_ledger.thread.show.ok', ...filed, revision: 'r1', waiting_for_operator: ['q1'] };
  let failTimeline = false; const requests = [];
  const adapter = createFixtureReadAdapter({ request: async payload => {
    requests.push(payload);
    if (payload.type === 'thread_ledger.thread.list') return list([filed]);
    if (payload.type === 'thread_ledger.thread.show') return shown;
    if (failTimeline) throw new Error('offline');
    return page;
  } });
  await adapter.loadList(); await adapter.select('a');
  assert.deepEqual(adapter.snapshot().context.detailFacts.linkedOpenQuestionIds, ['q1']);
  assert.equal(adapter.snapshot().context.appendTarget, null);
  await adapter.refreshLatest();
  assert.equal(adapter.snapshot().context.detailFacts, null);
  assert.equal(requests.filter(p => p.type === 'thread_ledger.thread.show').length, 1);
  shown = { ...shown, revision: 'r2', waiting_for_operator: [] };
  await adapter.refreshLatest({ refreshShow: true });
  assert.deepEqual(adapter.snapshot().context.detailFacts.linkedOpenQuestionIds, []);
  assert.equal(adapter.snapshot().list[0].waiting, true);
  assert.equal(requests.filter(p => p.type === 'thread_ledger.thread.show').length, 2);
  failTimeline = true;
  await adapter.refreshLatest({ refreshShow: true });
  assert.equal(adapter.snapshot().context.detailFacts, null);
  assert.deepEqual(adapter.snapshot().nextKey, page.next_key);
  assert.equal(adapter.snapshot().history[0].text, event.text);
});

test('superseded contextual replies cannot replace or clear newer selection facts', async () => {
  const make = id => ({ ...row, thread_id: id, canonical_thread_id: id, filing: { home_lane: null, color_key: 'gray' } });
  const a = make('a'), b = make('b'), completes = [];
  const adapter = createFixtureReadAdapter({ request: payload => {
    if (payload.type === 'thread_ledger.thread.list') return Promise.resolve(list([a, b]));
    if (payload.type === 'thread_ledger.thread.show') return new Promise(resolve => completes.push(resolve));
    return Promise.resolve(page);
  } });
  await adapter.loadList();
  const first = adapter.select('a'); await flush();
  const second = adapter.select('b'); await flush();
  completes[1]({ type: 'thread_ledger.thread.show.ok', ...b, revision: 'r2', waiting_for_operator: ['new'] });
  await second;
  completes[0]({ type: 'thread_ledger.thread.show.ok', ...a, revision: 'r1', waiting_for_operator: ['old'] });
  await first;
  assert.equal(adapter.snapshot().context.detailFacts.threadId, 'b');
  assert.deepEqual(adapter.snapshot().context.detailFacts.linkedOpenQuestionIds, ['new']);
  adapter.denySelection('b');
  assert.equal(adapter.snapshot().context, null);
});

test('two native refreshes for one selection keep only the newest show and do not clear it on a stale failure', async () => {
  const filed = { ...row, filing: { home_lane: null, color_key: 'gray' }, waiting: true };
  const response = revision => ({ type: 'thread_ledger.thread.show.ok', ...filed, revision,
    waiting_for_operator: [revision] });
  let initial = true; const pending = [];
  const adapter = createFixtureReadAdapter({ request: payload => {
    if (payload.type === 'thread_ledger.thread.list') return Promise.resolve(list([filed]));
    if (payload.type === 'thread_ledger.thread.show') {
      if (initial) { initial = false; return Promise.resolve(response('initial')); }
      return new Promise((resolve, reject) => pending.push({ resolve, reject }));
    }
    return Promise.resolve(page);
  } });
  await adapter.loadList(); await adapter.select('a');
  const older = adapter.refreshLatest({ refreshShow: true }); await flush();
  const newer = adapter.refreshLatest({ refreshShow: true }); await flush();
  pending[1].resolve(response('newer')); await newer;
  pending[0].reject(new Error('superseded')); await older;
  assert.deepEqual(adapter.snapshot().context.detailFacts.linkedOpenQuestionIds, ['newer']);
  const late = adapter.refreshLatest({ refreshShow: true }); await flush();
  adapter.clear();
  pending[2].resolve(response('late')); await late;
  assert.equal(adapter.snapshot().context, null);
  assert.deepEqual(adapter.snapshot().list, []);
});

test('changed selected overview and rejected scope invalidate the in-flight show proof', async () => {
  const filed = { ...row, filing: { home_lane: null, color_key: 'gray' }, waiting: true };
  let rows = [filed], complete, scopeCurrent = true;
  const adapter = createFixtureReadAdapter({ factsCurrent: () => scopeCurrent, request: payload => {
    if (payload.type === 'thread_ledger.thread.list') return Promise.resolve(list(rows));
    if (payload.type === 'thread_ledger.thread.show') return new Promise(resolve => { complete = resolve; });
    return Promise.resolve(page);
  } });
  const response = { type: 'thread_ledger.thread.show.ok', ...filed, revision: 'stale', waiting_for_operator: ['old-question'] };
  await adapter.loadList();
  const pending = adapter.select('a'); await flush();
  rows = [{ ...filed, waiting: false }];
  await adapter.loadList();
  complete(response); await pending;
  assert.equal(adapter.snapshot().context.detailFacts, null);
  assert.equal(adapter.snapshot().list[0].waiting, false);
  const fresh = adapter.select('a'); await flush();
  scopeCurrent = false;
  complete({ ...response, revision: 'new' }); await fresh;
  assert.equal(adapter.snapshot().context.detailFacts, null);
  assert.equal(adapter.snapshot().context.appendTarget, null);
});

test('a newer list without a progress preview retires its old preview and a delayed older list cannot restore it', async () => {
  let reads = 0, release;
  const adapter = createFixtureReadAdapter({ request: async () => {
    if (++reads === 1) return list([{ ...row, status_preview: 'Visible old progress' }]);
    if (reads === 2) return new Promise(resolve => { release = resolve; });
    if (reads === 3) return list([row]);
    throw new Error('scope denied');
  } });
  await adapter.loadList();
  assert.equal(adapter.snapshot().list[0].preview, 'Visible old progress');
  const late = adapter.loadList(); await flush();
  await adapter.loadList(); assert.equal(adapter.snapshot().list[0].preview, undefined);
  release(list([{ ...row, status_preview: 'Stale progress' }])); await late;
  assert.equal(adapter.snapshot().list[0].preview, undefined);
  await adapter.loadList(); assert.deepEqual(adapter.snapshot().list, []);
  adapter.destroy();
});

test('one scoped denial retires mounted rows, fences delayed rows, and permits a fresh authorized list', async () => {
  const { createFilingFreshness } = require('../renderer/next/thread_filing');
  const filings = createFilingFreshness();
  const attention = { ...row, waiting: true, status_preview: 'Old progress' };
  const other = { ...row, thread_id: 'b', canonical_thread_id: 'b', waiting: false, title: 'Other' };
  let release;
  const detail = createFixtureReadAdapter({ filings, request: async payload => {
    if (payload.type === 'thread_ledger.thread.list') return list([attention, other]);
    if (payload.type === 'thread_ledger.thread.show') return { ...row, type: 'thread_ledger.thread.show.ok' };
    return page;
  } });
  let newList = list([attention, other]);
  const browser = createFixtureReadAdapter({ filings, request: async () => newList });
  const pending = createFixtureReadAdapter({ filings, request: async () => new Promise(resolve => { release = resolve; }) });
  await detail.loadList(); await detail.select('a'); await browser.loadList();
  const stale = pending.loadList(); await flush();
  assert.equal(browser.snapshot().list[0].preview, 'Old progress');
  detail.denySelection('a');
  assert.deepEqual(detail.snapshot().list.map(row => row.id), ['b']);
  assert.deepEqual(browser.snapshot().list.map(row => row.id), ['b']);
  browser.refreshInventory();
  assert.deepEqual(browser.snapshot().list.map(row => row.id), ['b']);
  detail.deselect(); assert.deepEqual(detail.snapshot().list.map(row => row.id), ['b']);
  newList = list([{ ...attention, status_preview: 'Newly authorized progress' }, other]);
  await browser.loadList();
  assert.equal(browser.snapshot().list[0].preview, 'Newly authorized progress');
  release(list([attention, other])); await stale;
  assert.deepEqual(pending.snapshot().list.map(row => row.id), ['b']);
  assert.deepEqual(detail.snapshot().list.map(row => row.id), ['b']);
  detail.destroy(); browser.destroy(); pending.destroy();
});

test('the scoped read cache retains only the last twenty newest pages', async () => {
  const {createThreadReadCache}=require('../renderer/next/thread_read_session');
  const {createFilingFreshness}=require('../renderer/next/thread_filing');
  const cache=createThreadReadCache(),filings=createFilingFreshness();
  const adapter=createFixtureReadAdapter({cache,filings,request:async payload=>{
    if(payload.type==='thread_ledger.thread.show')return {...row,type:'thread_ledger.thread.show.ok',thread_id:payload.thread_id,canonical_thread_id:payload.thread_id};
    if(payload.type==='thread_ledger.timeline')return page;
    throw new Error('Unexpected request');
  }});
  const sizes=[];
  for(let i=0;i<1024;i++){
    await adapter.select('thread-'+i);adapter.deselect();
    if([255,511,1023].includes(i))sizes.push(cache.pages.size);
  }
  assert.deepEqual(sizes,[20,20,20]);
  assert.deepEqual([...cache.pages.keys()], Array.from({length:20}, (_, i) => 'thread-' + (1004 + i)));
  adapter.destroy();
});

test('an older timeline reply cannot replace a newer accepted page from a sibling reader', async () => {
  const { createThreadReadCache } = require('../renderer/next/thread_read_session');
  const { createFilingFreshness } = require('../renderer/next/thread_filing');
  const cache = createThreadReadCache(), filings = createFilingFreshness();
  let release;
  const old = createFixtureReadAdapter({ cache, filings, request: async payload => payload.type === 'thread_ledger.thread.show'
    ? { type: 'thread_ledger.thread.show.ok', ...row }
    : new Promise(resolve => { release = resolve; }) });
  const newerPage = { ...page, entries: [{ ...event, text: 'Newer confirmed reply' }] };
  const newer = createFixtureReadAdapter({ cache, filings, request: async payload => payload.type === 'thread_ledger.thread.show'
    ? { type: 'thread_ledger.thread.show.ok', ...row } : newerPage });
  const pending = old.select('a'); await flush();
  await newer.select('a');
  release(page); await pending;
  assert.equal(old.snapshot().history[0].text, 'Newer confirmed reply');
  assert.equal(cache.pages.get('a').page.entries[0].text, 'Newer confirmed reply');
  old.destroy(); newer.destroy();
});

test('evicting a confirmed page fences an older in-flight page until it returns', () => {
  const { createThreadReadCache } = require('../renderer/next/thread_read_session');
  const cache = createThreadReadCache();
  const finish = cache.beginPage('old', 1);
  cache.savePage('old', { ticket: 2 });
  for (let i = 0; i < 20; i++) cache.savePage('other-' + i, { ticket: i + 3 });
  assert.equal(cache.pages.size, 20);
  assert.equal(cache.pages.has('old'), false);
  cache.savePage('old', { ticket: 1 }); finish();
  assert.equal(cache.pages.has('old'), false);
  cache.savePage('old', { ticket: 23 });
  assert.equal(cache.pages.get('old').ticket, 23);
  assert.equal(cache.pages.size, 20);
});
