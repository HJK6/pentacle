'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { createThreadPopover } = require('../renderer/next/thread_popover');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');
const flush = () => new Promise(resolve => setImmediate(resolve));

function fixture(t) {
  const dom = new JSDOM('<div class="popover threads-popover"></div>');
  const env = dom.window, host = env.document.querySelector('.popover');
  const clipboard = [];
  Object.defineProperty(env.navigator, 'clipboard', {value: {async writeText(text) { clipboard.push(text); }}});
  const calls = [];
  const cc = {
    async threadScopeGet() { return {namespace:'a'.repeat(64),connectionGeneration:'1'}; },
    threadList(_scope, _view, mode) { return new Promise(resolve => { resolve.mode = mode; calls.push(resolve); }); },
    async threadShow() { return wire.show; },
    async threadTimeline() { return wire.timeline; },
  };
  const transcriptView = { renderTranscriptTimelineHtml() {
    return '<button class="slot-chat-copy-btn" data-copy-text="exact&#10;reply"><span>Copy</span></button>';
  } };
  const makeHost = createThreadPopover(cc);
  let current;
  async function open(options = {}) {
    current = makeHost(host, {env,transcriptView,openStore:async () => ({
      close() {}, async transact(work) { return work({get: async () => undefined}); },
    }), ...options});
    await flush();
    return current;
  }
  t.after(() => { current?.destroy(); env.close(); });
  return {host, calls, open, clipboard, cc, readBrowse: makeHost.readBrowse, subscribeBrowse: makeHost.subscribeBrowse};
}

test('late list completion cannot replace Settings', async t => {
  const {host, calls, open} = fixture(t);
  const first = await open();
  first.destroy();
  host.textContent = 'Settings';
  calls[0](wire.list);
  await flush();
  assert.equal(host.textContent, 'Settings');
});

test('a stale mount cannot destroy a newer thread and its composer', async t => {
  const {host, calls, open} = fixture(t);
  (await open()).destroy();
  await open();
  calls[1](wire.list);
  await flush();
  host.querySelector('[aria-label="Open Existing"]').click();
  await flush();
  const input = host.querySelector('[data-next-message]');
  assert.ok(input);
  calls[0](wire.list);
  await flush();
  assert.equal(host.querySelector('[data-next-message]'), input);
});

test('copy from a nested transcript button uses the exact message', async t => {
  const {host, calls, open, clipboard} = fixture(t);
  await open();
  calls[0](wire.list);
  await flush();
  host.querySelector('[aria-label="Open Existing"]').click();
  await flush();
  host.querySelector('.slot-chat-copy-btn span').click();
  await flush();
  assert.deepEqual(clipboard, ['exact\nreply']);
});

test('closing during initial list does not permit a namespace switch on reopen', async t => {
  const {host, calls, open, cc} = fixture(t);
  (await open()).destroy();
  cc.threadScopeGet = async () => ({namespace: 'b'.repeat(64), connectionGeneration: '2'});
  await open();
  assert.equal(calls.length, 1);
  calls[0](wire.list);
  await flush();
  assert.equal(host.textContent, 'Threads unavailable.');
});

test('browse tab, lane identity and list scroll survive closing and reopening within one scope', async t => {
  const {host, calls, open, cc} = fixture(t);
  const source = require('../pentacle-chat-core/tests/fixtures/thread-list-preview-v1.json');
  const options = { getInventory: () => ({ inventory: source.inventory, inventoryCurrent: true }) };
  const first = await open(options);
  calls[0](source.list); await flush();
  const tabs = () => [...host.querySelectorAll('.threads-tabs button')];
  const groups = () => [...host.querySelectorAll('.threads-group')];
  assert.equal(tabs()[0].getAttribute('aria-pressed'), 'true');
  tabs()[1].click();
  assert.equal(groups()[0].getAttribute('aria-expanded'), 'true');
  groups()[0].click(); groups()[1].click();
  assert.equal(groups()[0].getAttribute('aria-expanded'), 'false');
  host.querySelector('.threads-list').scrollTop = 73;
  first.destroy();
  const second = await open(options); calls[1](source.list); await flush();
  assert.equal(tabs()[1].getAttribute('aria-pressed'), 'true');
  assert.equal(groups()[0].getAttribute('aria-expanded'), 'false');
  assert.equal(groups()[1].getAttribute('aria-expanded'), 'true');
  assert.equal(host.querySelector('.threads-list').scrollTop, 73);
  second.destroy();
  cc.threadScopeGet = async () => ({ namespace: 'a'.repeat(64), connectionGeneration: '2' });
  await open(options); calls[2](source.list); await flush();
  assert.equal(tabs()[1].getAttribute('aria-pressed'), 'true');
  assert.equal(groups()[0].getAttribute('aria-expanded'), 'false');
  assert.equal(groups()[1].getAttribute('aria-expanded'), 'true');
  assert.equal(host.querySelector('.threads-list').scrollTop, 73);
});

test('reopening a confirmed list paints it before the next list reply, then refreshes', async t => {
  const {host, calls, open, cc} = fixture(t);
  const first = await open(); calls[0](wire.list); await flush();
  assert.ok(host.querySelector('[aria-label="Open Existing"]'));
  first.destroy();
  const second = await open();
  assert.equal(calls.length, 2, 'the next list request is pending');
  assert.ok(host.querySelector('[aria-label="Open Existing"]'), 'confirmed rows are visible before refresh finishes');
  assert.doesNotMatch(host.textContent, /Loading threads/);
  calls[1]({ ...wire.list, threads: [{ ...wire.list.threads[0], title: 'Refreshed' }] }); await flush();
  assert.ok(host.querySelector('[aria-label="Open Refreshed"]'));
  second.destroy();
  cc.threadScopeGet = async () => ({ namespace: 'a'.repeat(64), connectionGeneration: '2' });
  await open();
  assert.equal(host.querySelector('[aria-label="Open Refreshed"]'), null, 'a new connection must verify its own list');
  calls[2](wire.list); await flush();
});

test('reopening a confirmed conversation paints its page before show and timeline refresh, and a refusal retires it', async t => {
  const {host, calls, open, cc} = fixture(t);
  const transcriptView = { renderTranscriptTimelineHtml: ({ transcriptItems }) => transcriptItems.map(row => `<p>${row.text}</p>`).join('') };
  const first = await open({transcriptView}); calls[0](wire.list); await flush();
  host.querySelector('[aria-label="Open Existing"]').click(); await flush(); await flush();
  assert.match(host.textContent, /Both checks passed/);
  first.destroy();
  let showReply, pageReply;
  cc.threadShow = () => new Promise(resolve => { showReply = resolve; });
  cc.threadTimeline = () => new Promise(resolve => { pageReply = resolve; });
  const second = await open({transcriptView, initialThreadId: wire.show.thread_id});
  assert.match(host.textContent, /Both checks passed/, 'cached page is visible while list and show are pending');
  assert.equal(host.querySelector('[data-next-message]'), null, 'cached history grants no write capability');
  assert.equal(typeof showReply, 'function');
  calls[1](wire.list); showReply(wire.show); await flush(); await flush();
  assert.match(host.textContent, /Both checks passed/, 'fresh show does not blank the cached page');
  assert.equal(typeof pageReply, 'function');
  const updated = { ...wire.timeline, entries: wire.timeline.entries.map((entry, index) => index ? entry
    : { ...entry, text: 'Refreshed answer' }) };
  pageReply(updated); await flush(); await flush();
  assert.match(host.textContent, /Refreshed answer/);
  second.destroy();
  const third = await open({transcriptView, initialThreadId: wire.show.thread_id});
  assert.match(host.textContent, /Refreshed answer/);
  showReply({ code: 'thread_unavailable' }); await flush(); await flush();
  assert.doesNotMatch(host.textContent, /Refreshed answer/);
  calls[2](wire.list); await flush();
  third.destroy();
  await open({transcriptView});
  assert.equal(host.querySelector('[aria-label="Open Existing"]'), null, 'a pre-denial list cannot restore the refused row');
  assert.doesNotMatch(host.textContent, /Refreshed answer/);
  calls[3](wire.list); await flush();
});

test('Assistant browse and the mounted picker share one scoped passive list and the refusal fence', async t => {
  const {host, calls, open, cc, readBrowse, subscribeBrowse} = fixture(t);
  const notices = [];
  const unsubscribe = subscribeBrowse(() => notices.push('changed'));
  t.after(unsubscribe);
  const first = readBrowse(), joined = readBrowse({ refresh: true }); await flush();
  assert.equal(calls.length, 1); assert.equal(calls[0].mode, 'refresh');
  calls[0](wire.list);
  const [a, b] = await Promise.all([first, joined]);
  assert.deepEqual(a, b); assert.equal(a[0].id, wire.show.thread_id);
  assert.equal((await readBrowse())[0].mark, a[0].mark);
  assert.equal(calls.length, 1, 'an accepted overview is reused without another RPC');

  const mounted = await open();
  assert.ok(host.querySelector('[aria-label="Open Existing"]'));
  assert.equal(calls[1].mode, undefined, 'opening still performs its own foreground read');
  const beforeDenial = readBrowse({ refresh: true }); await flush();
  assert.equal(calls.length, 2, 'a passive reader joins the foreground request');
  cc.threadShow = async () => ({ code: 'thread_unavailable' });
  host.querySelector('[aria-label="Open Existing"]').click(); await flush(); await flush();
  const remaining = a.filter(row => row.id !== wire.show.thread_id).map(row => row.id);
  assert.deepEqual((await readBrowse()).map(row => row.id), remaining, 'explicit denial immediately retires the refused row');
  const afterDenialJoin = readBrowse({ refresh: true }); await flush();
  assert.equal(calls.length, 2, 'joining a pending read does not issue another RPC');
  calls[1](wire.list); assert.deepEqual((await beforeDenial).map(row => row.id), remaining, 'a joined pre-denial RPC retains its original issue ticket');
  assert.deepEqual((await afterDenialJoin).map(row => row.id), remaining, 'joining after denial cannot reauthorize the old response');
  await flush(); mounted.destroy();
  const fresh = readBrowse({ refresh: true }); await flush(); calls[2](wire.list);
  assert.equal((await fresh)[0].id, wire.show.thread_id, 'a genuinely newer authorized overview can return the row');
  cc.threadScopeGet = async () => ({ namespace: 'b'.repeat(64), connectionGeneration: '2' });
  assert.equal(await readBrowse(), null);
  assert.ok(notices.length > 0, 'browse consumers are notified of changes and refusal');
});

test('cached direct link verifies by ID while the attention list filters it, and late reads respect Back', async t => {
  const {host, calls, open, cc} = fixture(t);
  const transcriptView = { renderTranscriptTimelineHtml: ({ transcriptItems }) => transcriptItems.map(row => `<p>${row.text}</p>`).join('') };
  const first = await open({transcriptView}); calls[0](wire.list); await flush();
  host.querySelector('[aria-label="Open Existing"]').click(); await flush(); await flush();
  assert.match(host.textContent, /Both checks passed/); first.destroy();
  let showReply, showCount = 0;
  cc.threadShow = () => { showCount++; return new Promise(resolve => { showReply = resolve; }); };
  const second = await open({transcriptView, initialThreadId: wire.show.thread_id});
  assert.match(host.textContent, /Both checks passed/);
  calls[1]({ ...wire.list, view: 'open_attention', threads: [] }); await flush();
  assert.equal(showCount, 1, 'the pending exact show owns the filtered selection');
  assert.match(host.textContent, /Both checks passed/);
  showReply(wire.show); await flush(); await flush();
  assert.match(host.textContent, /Both checks passed/); second.destroy();

  await open({transcriptView, initialThreadId: wire.show.thread_id});
  assert.match(host.textContent, /Both checks passed/);
  host.querySelector('.threads-back').click();
  calls[2](wire.list); showReply(wire.show); await flush(); await flush();
  assert.equal(host.querySelector('.threads-history'), null, 'a late refresh does not reopen a thread after Back');
  assert.ok(host.querySelector('[aria-label="Open Existing"]'));
});

test('QA cache: old passive browse cannot return a removed row after a newer foreground list', async t => {
  const {host,calls,open,readBrowse}=fixture(t);
  const id=wire.show.thread_id;
  const initial=readBrowse();await flush();calls[0](wire.list);await initial;
  const older=readBrowse({refresh:true});await flush();
  assert.equal(calls[1].mode,'refresh');
  await open();assert.equal(calls[2].mode,undefined);
  const removed={...wire.list,threads:wire.list.threads.filter(r=>r.thread_id!==id)};
  calls[2](removed);await flush();await flush();
  assert.equal(host.querySelector('[aria-label="Open Existing"]'),null);
  assert.ok(!(await readBrowse()).some(r=>r.id===id));
  calls[1](wire.list);
  const late=await older;
  assert.ok(!late?.some(r=>r.id===id),'late label consumer must not receive removed row');
});

test('QA cache: explicit list authority denial clears the already mounted picker and count', async t => {
  const {host,calls,open,readBrowse}=fixture(t);
  const list={...wire.list,threads:[{...wire.list.threads[0],waiting:true,status_preview:'Previously authorized progress'}]};
  await open();calls[0](list);await flush();
  assert.equal(host.querySelector('.threads-needs-you')?.textContent,'Needs you · 1');
  const refresh=readBrowse({refresh:true});await flush();
  calls[1]({type:'error',code:'thread_ledger_unauthorized'});
  assert.equal(await refresh,null);
  await flush();
  assert.equal(host.querySelector('.threads-row'),null);
  assert.equal(host.querySelector('.threads-needs-you'),null);
});

test('QA cache: discovering a replacement account clears the mounted old-account picker immediately', async t => {
  const {host,calls,open,cc,readBrowse}=fixture(t);
  const list={...wire.list,threads:[{...wire.list.threads[0],waiting:true,status_preview:'Private progress from old account'}]};
  await open();calls[0](list);await flush();
  assert.equal(host.querySelector('.threads-row strong')?.textContent,'Existing');
  assert.equal(host.querySelector('.threads-needs-you')?.textContent,'Needs you · 1');
  cc.threadScopeGet=async()=>({namespace:'b'.repeat(64),connectionGeneration:'1'});
  assert.equal(await readBrowse(),null,'replacement account cannot obtain old cache');
  await flush();
  assert.equal(host.querySelector('.threads-row'),null,'already-mounted rows are revoked along with the cache');
  assert.equal(host.querySelector('.threads-needs-you'),null);
});

test('QA cache: full-list confirmed removal retires off-list saved page before direct reopen', async t => {
  const {host,calls,open,cc,readBrowse}=fixture(t);
  const id=wire.show.thread_id;
  const transcriptView={renderTranscriptTimelineHtml:({transcriptItems})=>transcriptItems.map(r=>'<p>'+r.text+'</p>').join('')};
  const first=await open({transcriptView});calls[0](wire.list);await flush();
  host.querySelector('[aria-label="Open Existing"]').click();await flush();await flush();
  assert.match(host.textContent,/Both checks passed/);first.destroy();
  // This old-daemon full list has no open_attention view filter and no removed ID.
  const refresh=readBrowse({refresh:true});await flush();
  calls[1]({...wire.list,threads:[]});
  assert.deepEqual(await refresh,[]);
  let deliver;
  cc.threadShow=()=>new Promise(resolve=>{deliver=resolve;});
  const second=await open({transcriptView,initialThreadId:id});
  const stale=host.textContent;
  second.destroy();
  calls[2]({...wire.list,threads:[]});
  if(deliver)deliver({code:'thread_not_found'});
  await flush();
  assert.doesNotMatch(stale,/Both checks passed/,'confirmed removed thread cannot display its prior page while waiting for show');
});

test('QA cache: same-scope saved conversation retains its reading offset on reopen', async t => {
  const {host,calls,open,cc}=fixture(t);
  const id=wire.show.thread_id;
  const transcriptView={renderTranscriptTimelineHtml:({transcriptItems})=>transcriptItems.map(r=>'<p>'+r.text+'</p>').join('')};
  const first=await open({transcriptView});calls[0](wire.list);await flush();
  host.querySelector('[aria-label="Open Existing"]').click();await flush();await flush();
  const history=host.querySelector('.threads-history');
  assert.ok(history);
  Object.defineProperty(history,'clientHeight',{value:400,configurable:true});
  Object.defineProperty(history,'scrollHeight',{value:1000,configurable:true});
  history.scrollTop=73;history.dispatchEvent(new host.ownerDocument.defaultView.Event('scroll'));
  const input=host.querySelector('[data-next-message]');
  input.value='Persisted draft';input.dispatchEvent(new host.ownerDocument.defaultView.Event('input',{bubbles:true}));
  await flush();first.destroy();
  let deliver;
  cc.threadShow=()=>new Promise(resolve=>{deliver=resolve;});
  const second=await open({transcriptView,initialThreadId:id});
  const reopened=host.querySelector('.threads-history');assert.ok(reopened);
  const offset=reopened.scrollTop;
  second.destroy();calls[1](wire.list);deliver(wire.show);await flush();
  assert.equal(offset,73,'new mounted pane preserves previous position within retained page');
});

test('QA cache: late foreground reply cannot paint old-account rows after replacement was verified', async t => {
  const {host,calls,open,cc,readBrowse}=fixture(t);
  cc.webConnectionState=()=>({open:true,epoch:1});
  await open();assert.equal(calls.length,1);
  assert.equal(host.querySelector('.threads-row'),null,'foreground reply has not landed');
  cc.threadScopeGet=async()=>({namespace:'b'.repeat(64),connectionGeneration:'1'});
  assert.equal(await readBrowse(),null);
  calls[0]({...wire.list,threads:[{...wire.list.threads[0],waiting:true,status_preview:'Old account late reply'}]});
  await flush();await flush();
  assert.equal(host.querySelector('.threads-row'),null);
});

test('QA cache: detected replacement account revokes already mounted saved conversation', async t => {
  const {host,calls,open,cc,readBrowse}=fixture(t);
  const transcriptView={renderTranscriptTimelineHtml:({transcriptItems})=>transcriptItems.map(r=>'<p>'+r.text+'</p>').join('')};
  await open({transcriptView});calls[0](wire.list);await flush();
  host.querySelector('[aria-label="Open Existing"]').click();await flush();await flush();
  assert.match(host.textContent,/Both checks passed/);
  cc.threadScopeGet=async()=>({namespace:'b'.repeat(64),connectionGeneration:'1'});
  assert.equal(await readBrowse(),null);
  await flush();
  assert.doesNotMatch(host.textContent,/Both checks passed/);
  assert.equal(host.querySelector('[data-next-message]'),null);
});

test('QA cache: retained draft is visible after current show even while fresh timeline is pending', async t => {
  const {host,calls,open,cc}=fixture(t);
  const id=wire.show.thread_id;
  const stored=new Map();let tail=Promise.resolve();
  const store={close(){},transact(fn){const work=tail.then(async()=>fn({get:async key=>structuredClone(stored.get(key)),put:async(key,value)=>stored.set(key,structuredClone(value))}));tail=work.catch(()=>{});return work;}};
  const transcriptView={renderTranscriptTimelineHtml:({transcriptItems})=>transcriptItems.map(r=>'<p>'+r.text+'</p>').join('')};
  const options={transcriptView,openStore:async()=>store};
  const first=await open(options);calls[0](wire.list);await flush();
  host.querySelector('[aria-label="Open Existing"]').click();await flush();await flush();
  const input=host.querySelector('[data-next-message]');assert.ok(input);
  input.value='Keep my cached draft';input.dispatchEvent(new host.ownerDocument.defaultView.Event('input',{bubbles:true}));
  await flush();await flush();first.destroy();await flush();
  let showReply,pageReply;
  cc.threadShow=()=>new Promise(resolve=>{showReply=resolve;});
  cc.threadTimeline=()=>new Promise(resolve=>{pageReply=resolve;});
  await open({...options,initialThreadId:id});
  assert.match(host.textContent,/Both checks passed/);
  assert.equal(host.querySelector('[data-next-message]'),null,'no send grant from cached show');
  calls[1](wire.list);showReply(wire.show);await flush();await flush();
  assert.equal(typeof pageReply,'function');
  const before=host.querySelector('[data-next-message]')?.value;
  pageReply(wire.timeline);await flush();await flush();
  const after=host.querySelector('[data-next-message]')?.value;
  assert.equal(after,'Keep my cached draft','storage positive control');
  assert.equal(before,'Keep my cached draft','draft visible once fresh show is accepted, timeline may refresh behind');
});

test('QA cache: older passive reply cannot publish a removed row after foreground list authority denied', async t => {
  const {host,calls,open,readBrowse}=fixture(t);
  const initial=readBrowse();await flush();calls[0](wire.list);await initial;
  const older=readBrowse({refresh:true});await flush();
  await open();
  calls[2]({type:'error',code:'thread_ledger_unauthorized'});await flush();await flush();
  assert.equal(host.querySelector('.threads-row'),null);
  calls[1](wire.list);
  const late=await older;
  assert.ok(!late?.length,'old list reply cannot expose rows after current authority denied');
});

test('QA cache: passive accepted removal retires the existing picker count immediately', async t => {
  const {host,calls,open,readBrowse}=fixture(t);
  const list={...wire.list,threads:[{...wire.list.threads[0],waiting:true,status_preview:'Previously authorized progress'}]};
  await open();calls[0](list);await flush();
  assert.equal(host.querySelector('.threads-needs-you').textContent,'Needs you · 1');
  const refresh=readBrowse({refresh:true});await flush();
  calls[1]({...wire.list,threads:[]});assert.deepEqual(await refresh,[]);
  await flush();
  assert.equal(host.querySelector('.threads-row'),null);
  assert.equal(host.querySelector('.threads-needs-you'),null);
});
