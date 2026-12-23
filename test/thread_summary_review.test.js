'use strict';
const assert = require('node:assert/strict');
const test = require('node:test');
const { JSDOM } = require('jsdom');
const { mountThreadStatus: rawMountThreadSummary } = require('../renderer/next/thread_summary_view');
function mountThreadStatus(root, options) { require('./fixtures/shared_chat_view.cjs').installSharedChatView(root.ownerDocument.defaultView); return rawMountThreadSummary(root, options); }
const { readTimelinePage } = require('../renderer/next/threads_read_model');
const { mountThreadPanel: rawMountThreadPanel } = require('../renderer/next/thread_panel');
const { installSharedChatView } = require('./fixtures/shared_chat_view.cjs');
function mountThreadPanel(host, options) { installSharedChatView(host.ownerDocument.defaultView); return rawMountThreadPanel(host, options); }
const { createThreadShellBoundary } = require('../renderer/next/thread_shell_boundary');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');
const flush = () => new Promise(resolve => setImmediate(resolve));
function storeFixture() {
  const data = new Map();
  return { async transact(fn) { return fn({ get: async key => data.get(key), put: async (key, item) => data.set(key, structuredClone(item)) }); }, close() {} };
}
test('ordinary Event log represents each actual lifecycle event', () => {
  const dom = new JSDOM('<section><div class="chat"></div><div class="composer"></div></section>');
  try {
    const doc = dom.window.document, root = doc.querySelector('section');
    const v = mountThreadStatus(root, { body: root.firstElementChild, composer: root.lastElementChild });
    // Services use these immutable lifecycle details in thread_registry.resolve and thread_lifecycle.STATE_EVENTS.
    const operations = ['reopened', 'parked', 'finished', 'merge_undo_open', 'merge_undo_finished'];
    const entries = operations.map((detail, i) => ({ subject_kind: 'thread_event', subject_stream: '', subject_id: String(i + 1),
      entry_kind: 'thread_event', happened_at: '2026-12-22T17:30:00Z', author: 'operator', opening_words: '', detail,
      pointer: { thread_id: 'synthetic-thread', sequence: i + 1 }, source_missing: false, full_text: true, text: '' }));
    const last = entries.at(-1);
    const page = readTimelinePage({ type: 'thread_ledger.timeline.ok', entries,
      next_key: [last.happened_at, last.subject_id, last.subject_kind, last.subject_stream] });
    v.update({ generation: 1, eventHistory: page.entries, hasOlder: false });
    v.show();
    console.log('event history:', v.panel.textContent);
    assert.equal(v.panel.querySelectorAll('.thread-status-event').length, operations.length);
  } finally { dom.window.close(); }
});
for (const loseAccess of [false, true]) test('denied optional source read after ' + (loseAccess ? 'actual namespace loss' : 'same-scope refusal'), async t => {
  const dom = new JSDOM('<div id="host"></div>'), namespace = 'a'.repeat(64);
  const threadId = wire.show.thread_id, date = '2026-12-22T17:30:00Z';
  const source = { happened_at: date, subject_id: 'older-request', subject_kind: 'direct_message', subject_stream: 'example:chat' };
  const objective = { sequence: 1, kind: 'objective', text: 'Authorized objective', saved_at: date, source };
  let scopeAvailable = true, lost = 0, scopeChecks = 0;
  const scopeValue = () => scopeAvailable ? { namespace, connectionGeneration: '1' } : null;
  const boundary = createThreadShellBoundary({ readScope: async () => scopeValue() });
  const cc = { async threadScopeGet() { scopeChecks++; return scopeValue(); },
    async threadList() { return wire.list; }, async threadShow() { return wire.show; }, async threadTimeline() { return wire.timeline; },
    async threadSummary(scope, id, requestId) {
      return { type: 'thread_ledger.thread.status.ok', thread_id: id, request_id: requestId,
        current: { objective, checks: [], decisions: [], progress: null },
        freshness: { objective_present: true, last_visible_save_at: date, progress_at: null, operator_messages_since_save: 1 }, events: [objective], next_before: null };
    },
    async promptList() { return { type: 'prompt.list.ok', questions: [] }; },
    async threadSource() {
      if (loseAccess) scopeAvailable = false;
      throw Object.assign(new Error('Thread unavailable'), { code: 'thread_unavailable' });
    }
  };
  const doc = dom.window.document;
  const panel = await mountThreadPanel(doc.getElementById('host'), { cc, boundary, env: dom.window,
    openStore: async () => storeFixture(), onScopeLost: () => lost++ });
  t.after(async () => { await panel.destroy(); dom.window.close(); });
  const button = label => [...doc.querySelectorAll('button')].find(b => (b.textContent === label || b.getAttribute('aria-label') === label) && !b.hidden);
  doc.querySelector('.threads-row').click(); await flush(); await flush(); await flush();
  button('Status').click(); await flush(); await flush();
  assert.match(doc.querySelector('.thread-status-content').textContent, /Authorized objective/);
  const before = scopeChecks;
  doc.querySelector('.thread-status-event-copy[aria-expanded]').click();
  button('Show in thread').click(); await flush(); await flush();
  console.log('source refused:', { loseAccess, lost, scopeChecksDuringTap: scopeChecks - before, composerStillMounted: !!doc.querySelector('[data-next-message]'),
    selectedThread: boundary.current().threadId });
  if (loseAccess) {
    assert.equal(lost, 1, 'actual namespace loss must withdraw selection immediately upon refusal');
    assert.equal(boundary.current().threadId, null);
  } else {
    assert.equal(lost, 0); assert.ok(doc.querySelector('[data-next-message]'));
    assert.match(doc.querySelector('.thread-status-panel').textContent, /Source unavailable/);
  }
});
test('read-only source Back restores position captured at tap despite an asynchronous response', async () => {
  const dom = new JSDOM('<section><div class="chat"><div class="exact-row">Exact reply</div></div><div class="composer"></div></section>', { pretendToBeVisual: true });
  try {
    const root = dom.window.document.querySelector('section');
    let deliver;
    const sourceRow = root.querySelector('.exact-row');
    sourceRow.getBoundingClientRect = () => ({top:10,bottom:30,height:20});
    sourceRow.parentElement.getBoundingClientRect = () => ({top:0,bottom:100,height:100});
    const v = mountThreadStatus(root, { body: root.firstElementChild, composer: root.lastElementChild,
      onSource(_source, control) { deliver = () => control.jump(() => sourceRow); } });
    const stamp = '2026-12-22T17:30:00Z', source = { happened_at: stamp, subject_id: 'one', subject_kind: 'direct_message', subject_stream: 'synthetic:chat' };
    const objective = { sequence: 1, kind: 'objective', text: 'Original objective', saved_at: stamp, source };
    v.update({ generation: 1, summary: { current: { objective, checks: [], decisions: [], progress: null },
      freshness: { objective_present: true, last_visible_save_at: stamp, progress_at: null, operator_messages_since_save: 1 }, events: [objective] } });
    v.show(); v.panel.querySelector('.thread-status-event-copy[aria-expanded]').click(); v.panel.scrollTop = 100;
    [...v.panel.querySelectorAll('button')].find(b => b.textContent === 'Show in thread').click();
    // The old view remains interactive until the scoped source reply comes back.
    v.panel.scrollTop = 250; assert.ok(await deliver()); v.back();
    console.log('source tapped at 100; Back restored', v.panel.scrollTop);
    assert.equal(v.panel.scrollTop, 100);
  } finally { dom.window.close(); }
});
test('proven accepted design has an action in Event log as in approved view', () => {
  const dom = new JSDOM('<section><div class="chat"></div><div class="composer"></div></section>');
  try {
    const root = dom.window.document.querySelector('section');
    const design = { questionId: 'review-q', revisionId: 'a'.repeat(64), projectId: 'example', title: 'Verified design' };
    const v = mountThreadStatus(root, { body: root.firstElementChild, composer: root.lastElementChild, onDesign() {} });
    const stamp = '2026-12-22T17:30:00Z';
    v.update({ generation: 1, designs: [design], eventHistory: [
      { kind: 'event', subjectKind: 'question', identity: ['question','','review-q'], happenedAt: stamp, text: 'Review requested', milestone: {kind:'design_review',question_id:design.questionId,revision_id:design.revisionId} },
      { kind: 'event', subjectKind: 'answer', identity: ['answer','','review-q'], happenedAt: stamp, text: 'Approved choice', milestone: {kind:'design_result',question_id:design.questionId,revision_id:design.revisionId,outcome:'approved'} }
    ] });
    v.show(); assert.ok([...v.panel.querySelectorAll('button')].some(b=>b.textContent==='Verified design'));
    v.show();
    const approved = [...v.panel.querySelectorAll('.thread-status-event')].find(r=>r.textContent.includes('Approved choice'));
    console.log('approved event:', approved.textContent, 'actions:', approved.querySelectorAll('button,a').length);
    assert.ok(approved.querySelector('button,a'), 'the approved Event log provides a review action on the accepted design event');
  } finally { dom.window.close(); }
});
test('Event log marks incomplete history when the independent timeline read times out', async t => {
  const dom = new JSDOM('<div id="host"></div>'), namespace = 'a'.repeat(64);
  const date = '2026-12-22T17:30:00Z', source = { happened_at: date, subject_id: 'older-request', subject_kind: 'direct_message', subject_stream: 'example:chat' };
  const objective = { sequence: 1, kind: 'objective', text: 'Visible authored history', saved_at: date, source };
  const scope = { namespace, connectionGeneration: '1' };
  const boundary = createThreadShellBoundary({ readScope: async () => scope });
  let timelineAvailable = false, timelineReads = 0;
  const cc = { async threadScopeGet() { return scope; },
    async threadList() { return wire.list; }, async threadShow() { return wire.show; },
    async threadTimeline() { timelineReads++; if (timelineAvailable) return wire.timeline; throw Object.assign(new Error('timed out'),{code:'thread_read_timeout'}); },
    async threadSummary(_scope, id, requestId) { return { type:'thread_ledger.thread.status.ok', thread_id:id, request_id:requestId,
      current:{objective,checks:[],decisions:[],progress:null},
      freshness:{objective_present:true,last_visible_save_at:date,progress_at:null,operator_messages_since_save:1},
      events:[objective],next_before:null }; }
  };
  const doc = dom.window.document;
  const panel = await mountThreadPanel(doc.getElementById('host'), { cc, boundary, env: dom.window,
    openStore: async () => storeFixture() });
  t.after(async () => { await panel.destroy(); dom.window.close(); });
  doc.querySelector('.threads-row').click(); await flush(); await flush(); await flush();
  [...doc.querySelectorAll('button')].find(b=>b.getAttribute('aria-label')==='Status').click(); await flush(); await flush();
  const content=doc.querySelector('.thread-status-content').textContent;
  console.log('timeline timeout with complete authored feed:',content);
  assert.match(content,/Visible authored history/);
  assert.match(content,/Partial history|History unavailable/);
  timelineAvailable = true;
  [...doc.querySelectorAll('button')].find(b=>b.textContent==='Retry thread history').click(); await flush(); await flush();
  assert.equal(timelineReads, 2); assert.doesNotMatch(doc.querySelector('.thread-status-content').textContent,/History unavailable/);
});

test('approved Status hierarchy puts result and attention above checks and Event log groups by day with clocks', () => {
  const dom = new JSDOM('<section><div class="chat"></div><div class="composer"></div></section>');
  try {
    const root = dom.window.document.querySelector('section');
    const v = mountThreadStatus(root, { body: root.firstElementChild, composer: root.lastElementChild });
    const saved_at = '2026-12-22T17:30:00Z', source = { happened_at: saved_at, subject_id: 'one', subject_kind: 'direct_message', subject_stream: 'example:chat' };
    const objective = { sequence: 1, kind: 'objective', text: 'Goal text', saved_at, source };
    const check = { sequence: 2, kind: 'check', check_id: 'view', text: 'Success check', state: 'open', saved_at, source };
    const progress = { sequence: 3, kind: 'progress', result: 'Result text', next: 'Next text', owner: 'Reviewer', saved_at: '2026-12-23T17:30:00Z', source: null };
    v.update({ generation: 1, waiting: true, questions: [{ id: 'pending', title: 'Choose an answer' }], summary: { current: { objective, checks: [check], decisions: [], progress }, freshness: { objective_present: true, last_visible_save_at: progress.saved_at, progress_at: progress.saved_at, operator_messages_since_save: 1 }, events: [progress, check, objective] } });
    v.show(); const text = v.panel.textContent;
    assert.ok(text.indexOf('Result text') < text.indexOf('Success check'), 'result precedes checks');
    assert.ok(text.indexOf('Needs you') < text.indexOf('Success check'), 'attention precedes checks');
    assert.equal(v.panel.querySelectorAll('.thread-status-day').length, 2);
    assert.equal(v.panel.querySelectorAll('time').length, 3);
  } finally { dom.window.close(); }
});

for (const loseAccess of [false, true]) test('denied accepted review after ' + (loseAccess ? 'actual namespace loss' : 'same-scope refusal'), async t => {
  const dom = new JSDOM('<div id="host"></div>'), namespace = 'a'.repeat(64), date = '2026-12-22T17:30:00Z';
  const revision = 'a'.repeat(64), id = wire.show.thread_id;
  const milestone = { question_id: 'review-q', revision_id: revision };
  const raw = (subject_kind, subject_id, kind, other = {}) => ({ subject_kind, subject_id, subject_stream:'', entry_kind:subject_kind,
    happened_at:date, author:'Operator', opening_words:'Review', detail:'', source_missing:false, full_text:true, text:'Review', pointer:{},
    milestone:{ ...milestone, kind, ...other } });
  const entries = [raw('answer','review-q','design_result',{outcome:'approved'}), raw('question','review-q','design_review')];
  let available = true, lost = 0, scopeChecks = 0, promptReads = 0;
  const scope = () => available ? { namespace, connectionGeneration: '1' } : null;
  const boundary = createThreadShellBoundary({ readScope: async () => scope() });
  dom.window.fetch = async () => ({ ok: true, json: async () => ({schema:'design-catalog.v1',projects:[{id:'example',title:'Retained design',sync:'verified',revisions:[{revision_id:revision,complete:true}]}]}) });
  const cc = { async threadScopeGet() { scopeChecks++; return scope(); }, async threadList() { return wire.list; }, async threadShow() { return wire.show; },
    async threadTimeline() { return { type:'thread_ledger.timeline.ok',entries,next_key:[date,'review-q','question',''] }; },
    async threadSummary(_scope, thread, request_id) { return {type:'thread_ledger.thread.status.ok',thread_id:thread,request_id,current:{objective:null,checks:[],decisions:[],progress:null},freshness:{objective_present:false,last_visible_save_at:null,progress_at:null,operator_messages_since_save:null},events:[],next_before:null}; },
    async threadQuestion() { promptReads++; if (loseAccess) available = false; throw Object.assign(new Error('Refused'), {code:'thread_unavailable'}); } };
  const doc = dom.window.document;
  const panel = await mountThreadPanel(doc.querySelector('#host'), { cc, boundary, env:dom.window, openStore:async()=>storeFixture(), onScopeLost:()=>lost++ });
  t.after(async()=>{await panel.destroy();dom.window.close();});
  const button = text => [...doc.querySelectorAll('button')].find(b=>b.textContent===text || b.getAttribute('aria-label')===text);
  doc.querySelector('.threads-row').click(); await flush(); await flush(); await flush(); button('Status').click(); await flush(); await flush();
  assert.equal(boundary.current().threadId,id); assert.ok(button('Retained design')); assert.equal(promptReads,0);
  const before = scopeChecks; button('Retained design').click(); await flush(); await flush();
  assert.equal(promptReads,1); assert.ok(scopeChecks>before,'tap refusal must recheck the actual scope');
  assert.equal(lost,loseAccess?1:0);
  if (loseAccess) assert.equal(boundary.current().threadId,null);
  else { assert.equal(boundary.current().threadId,id); assert.ok(doc.querySelector('[data-next-message]')); assert.equal(button('Retained design'),undefined); }
});

test('source Back restores the original visible row and offset after a reflow', async () => {
  const dom = new JSDOM('<section><div class="chat"><div class="exact-row">Exact source</div></div><div class="composer"></div></section>', { pretendToBeVisual: true });
  try {
    const doc=dom.window.document, root=doc.querySelector('section'); let deliver, position=120;
    const sourceRow=root.querySelector('.exact-row');
    const v=mountThreadStatus(root,{body:root.firstElementChild,composer:root.lastElementChild,onSource(_source,control){deliver=()=>control.jump(()=>sourceRow);}});
    const stamp='2026-12-22T17:30:00Z', source={happened_at:stamp,subject_id:'one',subject_kind:'direct_message',subject_stream:'example:chat'};
    const decision={sequence:1,kind:'decision',choice:'Choice',active:true,source,saved_at:stamp};
    v.update({generation:1,summary:{current:{objective:null,checks:[],decisions:[decision],progress:null},freshness:{objective_present:false,last_visible_save_at:stamp,progress_at:null,operator_messages_since_save:1},events:[decision]}});
    v.show();v.panel.querySelector('.thread-status-event-copy[aria-expanded]').click();
    dom.window.HTMLElement.prototype.getBoundingClientRect=function(){if(this===sourceRow)return {top:10,bottom:30,height:20};if(this===sourceRow.parentElement)return {top:0,bottom:100,height:100};if(this===v.panel)return {top:0,bottom:100,height:100};if(this.getAttribute('data-summary-row')==='record:1')return {top:position-v.panel.scrollTop,bottom:position-v.panel.scrollTop+30,height:30};return {top:0,bottom:0,height:0};};
    v.panel.scrollTop=100;
    [...v.panel.querySelectorAll('button')].find(b=>b.textContent==='Show in thread').click();position=180;v.panel.scrollTop=250;assert.ok(await deliver());v.back();
    assert.equal(v.panel.scrollTop,160,'original row returns 20px below the viewport top');
  } finally {dom.window.close();}
});

test('design refusal followed by actual thread-show denial clears hidden supplemental content', async t => {
  const dom = new JSDOM('<div id="host"></div>'), namespace = 'a'.repeat(64), date = '2026-12-22T17:30:00Z';
  const revision = 'a'.repeat(64), id = wire.show.thread_id;
  const milestone = { question_id: 'review-q', revision_id: revision };
  const raw = (subject_kind, kind, text, other = {}) => ({ subject_kind, subject_id:'review-q', subject_stream:'', entry_kind:subject_kind,
    happened_at:date, author:'Operator', opening_words:text, detail:'', source_missing:false, full_text:true, text, pointer:{},
    milestone:{ ...milestone, kind, ...other } });
  const entries = [raw('answer','design_result','Approved choice',{outcome:'approved'}), raw('question','design_review','Requested review')];
  let denyShow = false, revoked = 0, scopeChecks = 0, showReads = 0;
  const scope = {namespace,connectionGeneration:'1'};
  const boundary = createThreadShellBoundary({readScope:async()=>scope});
  dom.window.fetch = async () => ({ok:true,json:async()=>({schema:'design-catalog.v1',projects:[{id:'example',title:'Retained design',sync:'verified',revisions:[{revision_id:revision,complete:true}]}]})});
  const objective = {sequence:1,kind:'objective',text:'Authorized goal',saved_at:date,source:{happened_at:date,subject_id:'old-request',subject_kind:'direct_message',subject_stream:'example:chat'}};
  const cc = { async threadScopeGet(){scopeChecks++;return scope;}, async threadList(){return wire.list;},
    async threadShow(){showReads++;if(denyShow)throw Object.assign(new Error('Thread refused'),{code:'thread_unavailable'});return wire.show;},
    async threadTimeline(){return {type:'thread_ledger.timeline.ok',entries,next_key:[date,'review-q','question','']};},
    async threadSummary(_scope,thread,request_id){return {type:'thread_ledger.thread.status.ok',thread_id:thread,request_id,current:{objective,checks:[],decisions:[],progress:null},freshness:{objective_present:true,last_visible_save_at:date,progress_at:null,operator_messages_since_save:0},events:[objective],next_before:null};},
    async threadQuestion(){denyShow=true;throw Object.assign(new Error('Review refused'),{code:'thread_unavailable'});} };
  const doc=dom.window.document;
  const panel=await mountThreadPanel(doc.querySelector('#host'),{cc,boundary,env:dom.window,openStore:async()=>storeFixture(),onRevoke:()=>revoked++});
  t.after(async()=>{await panel.destroy();dom.window.close();});
  const button = (label,parent=doc) => [...parent.querySelectorAll('button')].find(b=>(b.textContent===label || b.getAttribute('aria-label')===label) && !b.hidden);
  doc.querySelector('.threads-row').click();await flush();await flush();await flush();button('Status').click();await flush();await flush();
  assert.equal(boundary.current().threadId,id);
  const row=[...doc.querySelectorAll('.thread-status-event')].find(r=>r.textContent.includes('Approved choice'));
  assert.ok(row);assert.ok(doc.querySelector('[data-next-message]'));
  const beforeScope=scopeChecks,beforeShow=showReads;button('Retained design',row).click();await flush();await flush();await flush();
  assert.ok(scopeChecks>beforeScope);assert.ok(showReads>beforeShow);assert.equal(revoked,1);assert.equal(boundary.current().threadId,null);
  assert.equal(doc.querySelector('[data-next-message]'),null);assert.equal(doc.querySelector('.thread-status-panel').hidden,true);
  assert.doesNotMatch(doc.body.textContent,/Authorized goal|Approved choice|Requested review/);
  assert.equal(doc.querySelector('.thread-status-content').childElementCount,0);
});

for (const selectedText of [false,true]) test('QA: refused Status refresh withdraws saved facts even during text selection = '+selectedText, async t=>{
  const dom=new JSDOM('<div id="host"></div>',{pretendToBeVisual:true}), namespace='a'.repeat(64);
  const id=wire.show.thread_id, date='2026-12-22T17:30:00Z';
  const source={happened_at:date,subject_id:'original',subject_kind:'direct_message',subject_stream:'example:chat'};
  const objective={sequence:1,kind:'objective',text:'Private saved objective',saved_at:date,source};
  let denied=false, reads=0;
  const scope=()=>({namespace,connectionGeneration:'1'});
  const boundary=createThreadShellBoundary({readScope:async()=>scope()});
  const cc={threadScopeGet:async()=>scope(),threadList:async()=>wire.list,threadShow:async()=>wire.show,threadTimeline:async()=>wire.timeline,
    async threadSummary(_scope,thread_id,request_id){reads++; if(denied) throw Object.assign(new Error('Status refused'),{code:'thread_unavailable'});
      return {type:'thread_ledger.thread.status.ok',thread_id,request_id,current:{objective,checks:[],decisions:[],progress:null},freshness:{objective_present:true,last_visible_save_at:date,progress_at:null,operator_messages_since_save:1},events:[objective],next_before:null};},
    promptList:async()=>({type:'prompt.list.ok',questions:[]})};
  const doc=dom.window.document;
  const panel=await mountThreadPanel(doc.querySelector('#host'),{cc,boundary,env:dom.window,openStore:async()=>storeFixture()});
  t.after(async()=>{await panel.destroy();dom.window.close();});
  doc.querySelector('.threads-row').click();await flush();await flush();await flush();
  doc.querySelector('.thread-status-chip').click();await flush();await flush();
  assert.match(doc.querySelector('.thread-status-content').textContent,/Private saved objective/);
  if(selectedText){const range=doc.createRange();const heading=doc.querySelector('.thread-status-objective h2');range.selectNodeContents(heading);dom.window.getSelection().removeAllRanges();dom.window.getSelection().addRange(range);assert.equal(dom.window.getSelection().isCollapsed,false);}
  const before=reads;denied=true;
  dom.window.dispatchEvent(new dom.window.Event('focus'));
  for(let i=0;i<8;i++)await flush();
  assert.ok(reads>before,'actual refused summary read');
  console.log('status refresh refusal', {selectedText,reads,body:doc.querySelector('.thread-status-content').textContent});
  assert.doesNotMatch(doc.querySelector('.thread-status-content').textContent,/Private saved objective/);
});
