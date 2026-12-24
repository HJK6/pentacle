'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const lane_reads = require('../renderer/next/lane_reads');

// A slices read (withSlices, one member, no goal) is not a detail read: it goes to its own list, answered as a lane without
// slices, so every case here counts its detail calls only. The slices reads are asserted in next_lane_reads_slices.test.js.
const sliceCalls = [];
const createLaneReads = options => lane_reads.createLaneReads({ ...options,
  show: (laneId, request) => (request?.withSlices
    ? (sliceCalls.push({ laneId, request }), Promise.resolve({ type: 'work_lanes.show.ok', lane: { lane_id: laneId }, slices: [], slice_links: {} }))
    : options.show(laneId, request)) });

const LANE_ID = 'lane_fixture';
const GOAL_ID = 'goal_fixture';
const REV_A = 'a'.repeat(64);
const REV_B = 'b'.repeat(64);
const REV_C = 'c'.repeat(64);

function lane(revision = REV_A, extra = {}) {
  return { lane_id: LANE_ID, detail_revision: revision, goals: [], goals_total: 0, ...extra };
}

function inventory(item) {
  return { lanes: item ? [item] : [] };
}

function member(specId) {
  return { spec_id: specId, status: 'in_progress', summary_line: `Summary ${specId}` };
}

function reply({ revision = REV_A, goals = [], goalsTotal = goals.length, members = [], total = members.length,
  next = null, goalId = null, laneId = LANE_ID } = {}) {
  const summaryMembers = members.map(({ spec_id }) => ({ spec_id }));
  return {
    type: 'work_lanes.show.ok',
    lane: { lane_id: laneId, members: members.map(item => item.spec_id) },
    projection: {
      lane_id: laneId,
      goals,
      goals_total: goalsTotal,
      members: summaryMembers,
      members_total: total,
      members_next: next,
      ...(goalId ? { selected_goal: { goal_id: goalId, title: 'Fixture goal' } } : {}),
    },
    members,
    members_total: total,
    members_next: next,
    detail_revision: revision,
  };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

test('a version-only change refreshes active detail even when its revision is unchanged', async () => {
  let calls=0;
  const reads=createLaneReads({show:async()=>{calls++;return reply();}});
  reads.updateInventory(inventory(lane(REV_A,{version:1}))); await reads.requestMembers(LANE_ID);
  reads.updateInventory(inventory(lane(REV_A,{version:2})));
  assert.equal(calls,2,'a version-only change refreshes');
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(reads.getRead(LANE_ID,'members').status,'held');
});

test('a matching cursor delta reconstructs the full detail after add remove reorder and live changes', async () => {
  const a=member('spec_fixture__a'), b=member('spec_fixture__b'), c=member('spec_fixture__c');
  const calls=[], events=[{event_id:'event_a'}];
  const first={...reply({members:[a,b]}),cursor:'cursor_a',events,events_total:1,updates:[],work_index:{available:true},explicit_member_positions:{[a.spec_id]:0,[b.spec_id]:1}};
  const bChanged={...b,status:'blocked'}, live={
    [b.spec_id]:{worked:11,status_behind:false,lead_seat:null,open_questions:0},
    [c.spec_id]:{worked:12,status_behind:true,lead_seat:null,open_questions:1},
  };
  const delta={type:'work_lanes.show.delta',lane_id:LANE_ID,base_cursor:'cursor_a',cursor:'cursor_b',detail_revision:REV_B,
    lane:{lane_id:LANE_ID},projection:{lane_id:LANE_ID,goals:[],goals_total:0},member_ids:[b.spec_id,c.spec_id],
    members:[bChanged,c],live,events:[{event_id:'event_b'}],events_total:2,updates:[{id:'u'}],work_index:{available:true},
    explicit_member_positions:{[b.spec_id]:1,[c.spec_id]:0}};
  const reads=createLaneReads({show:async (_lane,options)=>{calls.push(options); return calls.length===1 ? first : delta;}});
  reads.updateInventory(inventory(lane(REV_A,{version:1}))); await reads.requestMembers(LANE_ID);
  reads.updateInventory(inventory(lane(REV_B,{version:2}))); await new Promise(resolve=>setImmediate(resolve));
  const bFull={...bChanged,...live[b.spec_id]}, cFull={...c,...live[c.spec_id]};
  const expected={...reply({revision:REV_B,members:[bFull,cFull]}),cursor:'cursor_b',events:[...events,{event_id:'event_b'}],events_total:2,
    updates:[{id:'u'}],work_index:{available:true},explicit_member_positions:delta.explicit_member_positions,
    projection:{...delta.projection,members:[bFull,cFull].map(({status_behind,summary_line,...row})=>row),members_total:2,members_next:null}};
  assert.deepEqual(reads.getRead(LANE_ID,'members').reply,expected);
  assert.deepEqual(calls[1],{membersLimit:32,changedAfter:'cursor_a',eventsAfter:'event_a'});
});

test('a mismatched delta cursor is discarded and triggers exactly one full read', async () => {
  const calls=[]; const first={...reply(),cursor:'cursor_a',events:[],events_total:0,updates:[],work_index:{},explicit_member_positions:{}};
  const reads=createLaneReads({show:async (_lane,options)=>{calls.push(options); return calls.length===1 ? first : calls.length===2
    ? {type:'work_lanes.show.delta',lane_id:LANE_ID,base_cursor:'wrong',cursor:'cursor_b',detail_revision:REV_B,
      lane:{lane_id:LANE_ID},projection:{lane_id:LANE_ID,goals:[],goals_total:0},member_ids:[],members:[],live:{},events:[],events_total:0,updates:[],work_index:{},explicit_member_positions:{}}
    : reply({revision:REV_B});}});
  reads.updateInventory(inventory(lane())); await reads.requestMembers(LANE_ID);
  reads.updateInventory(inventory(lane(REV_B))); await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls.length,3); assert.equal(reads.getRead(LANE_ID,'members').detailRevision,REV_B);
  assert.equal(calls[2].changedAfter,undefined,'fallback is an unconditional full read');
});

test('a successful reply for an unseen revision times out and settles all joined callers', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  const reads=createLaneReads({show:async()=>reply({revision:REV_B})});
  reads.updateInventory(inventory(lane(REV_A)));
  const first=reads.requestGoals(LANE_ID), joined=reads.requestGoals(LANE_ID);
  let settled=false; first.then(()=>{settled=true;});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(reads.getRead(LANE_ID,'goals').status,'loading');
  t.mock.timers.tick(5000);
  await Promise.resolve(); assert.equal(settled,true,'the waiting promise settles within the bound');
  const [a,b]=await Promise.all([first,joined]);
  assert.equal(a.status,'failed'); assert.equal(b.status,'failed');
});

test('a hidden inventory update settles the waiter and refreshes when the tab returns', async t => {
  t.mock.timers.enable({apis:['setTimeout']}); const doc=visibilityDocument();
  let calls = 0;
  const reads = createLaneReads({ document: doc, show: async () => {
    calls += 1;
    return reply({ revision: REV_B });
  } });
  reads.updateInventory(inventory(lane(REV_A))); const pending=reads.requestGoals(LANE_ID);
  let settled=false; pending.then(()=>{settled=true;}); await new Promise(resolve=>setImmediate(resolve));
  doc.set('hidden'); reads.updateInventory(inventory(lane(REV_B))); t.mock.timers.tick(5000);
  await Promise.resolve(); assert.equal(settled,true,'hidden invalidation must not strand the existing waiter');
  assert.equal((await pending).status,'failed');
  assert.equal(calls, 1);
  doc.set('visible');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls, 2);
  const state = reads.getRead(LANE_ID, 'goals');
  assert.equal(state.status, 'held');
  assert.equal(state.detailRevision, REV_B);
});

test('a waiting reply at an old version is not promoted by a newer inventory version', async () => {
  let calls=0;
  const reads=createLaneReads({show:async()=>({...reply({revision:REV_B}),lane:{lane_id:LANE_ID,version:++calls===1?2:3}})});
  reads.updateInventory(inventory(lane(REV_A,{version:1}))); const pending=reads.requestGoals(LANE_ID);
  await new Promise(resolve=>setImmediate(resolve));
  reads.updateInventory(inventory(lane(REV_B,{version:3}))); await pending;
  assert.equal(calls,2); assert.equal(reads.getRead(LANE_ID,'goals').reply.lane.version,3);
});

test('a malformed goal delta recovers with one full reply, never another delta', async () => {
  const calls=[]; const first={...reply(),cursor:'cursor_a',events:[],events_total:0};
  const malformed={type:'work_lanes.show.delta',lane_id:LANE_ID,base_cursor:'cursor_a',cursor:'cursor_b',detail_revision:REV_A,
    lane:{lane_id:LANE_ID},projection:{lane_id:LANE_ID,goals:[],goals_total:-1},member_ids:[],members:[],live:{},events:[],events_total:0,updates:[],work_index:{},explicit_member_positions:{}};
  const reads=createLaneReads({show:async (_lane,options)=>{calls.push(options);return calls.length===1?first:calls.length===2?malformed:reply();}});
  reads.updateInventory(inventory(lane(REV_A,{version:1}))); await reads.requestGoals(LANE_ID);
  reads.updateInventory(inventory(lane(REV_A,{version:2}))); await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls.length,3); assert.equal(calls[2].changedAfter,undefined);
  assert.equal(reads.getRead(LANE_ID,'goals').status,'held');
});

test('an unconditional recovery request must reject a delta even with a matching base', async () => {
  const calls=[]; const first={...reply(),cursor:'cursor_a',events:[],events_total:0};
  const valid={type:'work_lanes.show.delta',lane_id:LANE_ID,base_cursor:'cursor_a',cursor:'cursor_b',detail_revision:REV_B,
    lane:{lane_id:LANE_ID},projection:{lane_id:LANE_ID,goals:[],goals_total:0},member_ids:[],members:[],live:{},events:[],events_total:0,updates:[],work_index:{},explicit_member_positions:{}};
  const reads=createLaneReads({show:async (_lane,options)=>{calls.push(options);return calls.length===1?first:calls.length===2?{...valid,base_cursor:'wrong'}:valid;}});
  reads.updateInventory(inventory(lane())); await reads.requestMembers(LANE_ID);
  reads.updateInventory(inventory(lane(REV_B))); await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls.length,3); assert.equal(calls[2].changedAfter,undefined);
  assert.equal(reads.getRead(LANE_ID,'members').status,'failed');
});

test('member recovery accepts only the lane-show full reply type', async () => {
  const calls=[], first={...reply(),cursor:'cursor_a',events:[],events_total:0,updates:[],work_index:{},explicit_member_positions:{}};
  const wrongBase={type:'work_lanes.show.delta',lane_id:LANE_ID,base_cursor:'wrong',cursor:'cursor_b',detail_revision:REV_B,
    lane:{lane_id:LANE_ID},projection:{lane_id:LANE_ID,goals:[],goals_total:0},member_ids:[],members:[],live:{},events:[],events_total:0,updates:[],work_index:{},explicit_member_positions:{}};
  const reads=createLaneReads({show:async (_lane,options)=>{calls.push(options);return calls.length===1?first:calls.length===2?wrongBase
    :{...reply({revision:REV_B}),type:'unrelated.ok'};}});
  reads.updateInventory(inventory(lane())); await reads.requestMembers(LANE_ID);
  reads.updateInventory(inventory(lane(REV_B))); await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls.length,3); assert.equal(calls[2].changedAfter,undefined);
  assert.equal(reads.getRead(LANE_ID,'members').status,'failed');
});

test('goal-preview recovery rejects a delta where a full reply is required', async () => {
  const calls=[], first={...reply(),cursor:'cursor_a',events:[],events_total:0,updates:[],work_index:{},explicit_member_positions:{}};
  const valid={type:'work_lanes.show.delta',lane_id:LANE_ID,base_cursor:'cursor_a',cursor:'cursor_b',detail_revision:REV_A,
    lane:{lane_id:LANE_ID},projection:{lane_id:LANE_ID,goals:[],goals_total:0},member_ids:[],members:[],live:{},events:[],events_total:0,updates:[],work_index:{},explicit_member_positions:{}};
  const reads=createLaneReads({show:async (_lane,options)=>{calls.push(options);return calls.length===1?first:calls.length===2?{...valid,base_cursor:'wrong'}:valid;}});
  reads.updateInventory(inventory(lane(REV_A,{version:1}))); await reads.requestGoals(LANE_ID);
  reads.updateInventory(inventory(lane(REV_A,{version:2}))); await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls.length,3); assert.equal(calls[2].changedAfter,undefined);
  assert.equal(reads.getRead(LANE_ID,'goals').status,'failed');
});

test('overlapping event IDs force a complete fallback even when totals balance', async () => {
  const calls=[], first={...reply(),cursor:'cursor_a',events:[{event_id:'event_a'}],events_total:1};
  const bad={type:'work_lanes.show.delta',lane_id:LANE_ID,base_cursor:'cursor_a',cursor:'cursor_b',detail_revision:REV_B,
    lane:{lane_id:LANE_ID},projection:{lane_id:LANE_ID,goals:[],goals_total:0},member_ids:[],members:[],live:{},events:[{event_id:'event_a'}],events_total:2,updates:[],work_index:{},explicit_member_positions:{}};
  const full={...reply({revision:REV_B}),events:[{event_id:'event_a'},{event_id:'event_b'}],events_total:2};
  const reads=createLaneReads({show:async (_lane,options)=>{calls.push(options);return calls.length===1?first:calls.length===2?bad:full;}});
  reads.updateInventory(inventory(lane())); await reads.requestMembers(LANE_ID);
  reads.updateInventory(inventory(lane(REV_B))); await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls.length,3); assert.deepEqual(reads.getRead(LANE_ID,'members').reply.events,full.events);
});

test('duplicate IDs within a delta force a complete fallback', async () => {
  const calls=[], first={...reply(),cursor:'cursor_a',events:[],events_total:0};
  const bad={type:'work_lanes.show.delta',lane_id:LANE_ID,base_cursor:'cursor_a',cursor:'cursor_b',detail_revision:REV_B,
    lane:{lane_id:LANE_ID},projection:{lane_id:LANE_ID,goals:[],goals_total:0},member_ids:[],members:[],live:{},events:[{event_id:'event_b'},{event_id:'event_b'}],events_total:2,updates:[],work_index:{},explicit_member_positions:{}};
  const reads=createLaneReads({show:async (_lane,options)=>{calls.push(options);return calls.length===1?first:calls.length===2?bad:reply({revision:REV_B});}});
  reads.updateInventory(inventory(lane())); await reads.requestMembers(LANE_ID);
  reads.updateInventory(inventory(lane(REV_B))); await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls.length,3); assert.equal(reads.getRead(LANE_ID,'members').status,'held');
});

test('a delta missing a live field falls back to a complete read', async () => {
  const item=member('spec_fixture__a'),calls=[];
  const first={...reply({members:[item]}),cursor:'cursor_a',events:[],events_total:0};
  const delta={type:'work_lanes.show.delta',lane_id:LANE_ID,base_cursor:'cursor_a',cursor:'cursor_b',detail_revision:REV_B,
    lane:{lane_id:LANE_ID},projection:{lane_id:LANE_ID,goals:[],goals_total:0},member_ids:[item.spec_id],members:[],
    live:{[item.spec_id]:{worked:1}},events:[],events_total:0,updates:[],work_index:{},explicit_member_positions:{}};
  const reads=createLaneReads({show:async (_lane,options)=>{calls.push(options);return calls.length===1?first:calls.length===2?delta:reply({revision:REV_B,members:[item]});}});
  reads.updateInventory(inventory(lane())); await reads.requestMembers(LANE_ID);
  reads.updateInventory(inventory(lane(REV_B))); await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls.length,3,'incomplete live data cannot silently reuse stale fields');
  assert.equal(reads.getRead(LANE_ID,'members').detailRevision,REV_B);
});

test('a delta with a gap in the event sequence falls back to a complete read', async () => {
  const calls=[], first={...reply(),cursor:'cursor_a',events:[{event_id:'event_a'}],events_total:1};
  const delta={type:'work_lanes.show.delta',lane_id:LANE_ID,base_cursor:'cursor_a',cursor:'cursor_b',detail_revision:REV_B,
    lane:{lane_id:LANE_ID},projection:{lane_id:LANE_ID,goals:[],goals_total:0},member_ids:[],members:[],live:{},
    events:[{event_id:'event_c'}],events_total:3,updates:[],work_index:{},explicit_member_positions:{}};
  const reads=createLaneReads({show:async (_lane,options)=>{calls.push(options);return calls.length===1?first:calls.length===2?delta:reply({revision:REV_B});}});
  reads.updateInventory(inventory(lane())); await reads.requestMembers(LANE_ID);
  reads.updateInventory(inventory(lane(REV_B))); await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls.length,3,'a missing event cannot silently truncate the held history');
  assert.equal(reads.getRead(LANE_ID,'members').detailRevision,REV_B);
});

test('an unknown daemon cursor falls back to a full reply without an extra request', async () => {
  const calls=[]; const first={...reply(),cursor:'old_cursor',events:[]};
  const reads=createLaneReads({show:async (_lane,options)=>{calls.push(options); return calls.length===1 ? first
    : {...reply({revision:REV_B}),cursor:'new_cursor',events:[]};}});
  reads.updateInventory(inventory(lane())); await reads.requestMembers(LANE_ID);
  reads.updateInventory(inventory(lane(REV_B))); await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls.length,2); assert.equal(calls[1].changedAfter,'old_cursor');
  assert.equal(reads.getRead(LANE_ID,'members').reply.cursor,'new_cursor');
});

test('a daemon without cursors continues with full reads after the initial capability probe', async () => {
  const calls=[]; const reads=createLaneReads({show:async (_lane,options)=>{calls.push(options);return reply({revision:calls.length===1?REV_A:REV_B});}});
  reads.updateInventory(inventory(lane())); await reads.requestMembers(LANE_ID);
  reads.updateInventory(inventory(lane(REV_B))); await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls[0].changedAfter,''); assert.equal(calls[1].changedAfter,undefined);
  assert.equal(reads.getRead(LANE_ID,'members').detailRevision,REV_B);
});

test('settled goal previews use the cheap delta and preserve the one-member page shape', async () => {
  const a=member('spec_fixture__a'), b=member('spec_fixture__b'), calls=[];
  const first={...reply({members:[a],total:2,next:a.spec_id}),cursor:'cursor_a',events:[],events_total:0,updates:[],work_index:{},explicit_member_positions:{[a.spec_id]:0}};
  const live={worked:1,status_behind:false,lead_seat:null,open_questions:0};
  const delta={type:'work_lanes.show.delta',lane_id:LANE_ID,base_cursor:'cursor_a',cursor:'cursor_b',detail_revision:REV_A,
    lane:{lane_id:LANE_ID},projection:{lane_id:LANE_ID,goals:[],goals_total:0},member_ids:[a.spec_id,b.spec_id],members:[],
    live:{[a.spec_id]:live,[b.spec_id]:live},events:[],events_total:0,updates:[],work_index:{},explicit_member_positions:{[a.spec_id]:0,[b.spec_id]:1}};
  let now=0; const reads=createLaneReads({now:()=>now,show:async (_lane,options)=>{calls.push(options);return calls.length===1?first:delta;}});
  reads.updateInventory(inventory(lane(REV_A,{version:1}))); await reads.requestGoals(LANE_ID);
  now=600001; reads.updateInventory(inventory(lane(REV_A,{version:1,working:1}))); await new Promise(resolve=>setImmediate(resolve));
  const result=reads.getRead(LANE_ID,'goals').reply;
  assert.equal(calls[1].changedAfter,'cursor_a'); assert.equal(calls.length,2);
  assert.equal(result.members.length,1); assert.equal(result.members_total,2); assert.equal(result.members_next,a.spec_id);
  assert.equal(result.members[0].worked,1); assert.deepEqual(result.explicit_member_positions,{[a.spec_id]:0});
});

test('daemon delta fixture reconstructs the same full state across every scripted change and goal scope', async () => {
  const fixture=require('./fixtures/lane_delta_frames.json');
  const detailOnly=new Set(['blockers_text','blocked_line','checkpoint_state','checkpoint_deficiencies','checkpoint_revision',
    'checkpoint_policy_revision','checkpoint_changed_at','checkpoint_first_observed_at','goal_text','goal_text_truncated',
    'goal_source','progress_at','summary_line','estimate_first','unblocks','recent','latest_event','status_behind']);
  assert.deepEqual([...detailOnly].sort(),[...fixture.detail_member_keys].sort());
  const scopes=[null,fixture.steps.find(step=>step.request.goal_id).request.goal_id];
  for (const goalId of scopes) {
    const steps=fixture.steps.filter(step=>(step.request.goal_id || null)===goalId);
    let current=steps[0], page=0, now=0, calls=[];
    const laneId=current.reply.lane.lane_id;
    const reads=createLaneReads({now:()=>now,show:async (_lane,options)=>{
      calls.push(options);
      if (options.membersAfter) return current.full_ok_pages[++page];
      page=0; return current.reply;
    }});
    const expected=pages=>{
      const first=pages[0], members=pages.flatMap(item=>item.members), summaries=pages.flatMap(item=>item.projection.members);
      const positions=Object.assign({},...pages.map(item=>item.explicit_member_positions || {}));
      return {...first,lane:{...first.lane,members:members.map(item=>item.spec_id)},members,members_total:members.length,members_next:null,
        explicit_member_positions:positions,projection:{...first.projection,members:summaries,members_total:members.length,members_next:null}};
    };
    const clean=value=>{const {request_id,cursor,...rest}=value; return rest;};
    for (let index=0;index<steps.length;index++) {
      current=steps[index]; now+=600001; const row=current.reply.lane;
      reads.updateInventory({lanes:[{...row,detail_revision:current.reply.detail_revision,working:index}]});
      if(index===0) await (goalId ? reads.requestGoal(laneId,goalId) : reads.requestMembers(laneId));
      else await new Promise(resolve=>setImmediate(resolve));
      const state=reads.getRead(laneId,goalId?'goal':'members',goalId);
      assert.equal(state.status,'held',`${current.step} is held`);
      assert.deepEqual(clean(state.reply),clean(expected(current.full_ok_pages)),`${current.step} matches the full read`);
      if(index>0) {
        const request=calls.findLast(item=>!item.membersAfter);
        assert.equal(request.changedAfter,current.request.changed_after,`${current.step} uses held cursor`);
        assert.equal(request.eventsAfter ?? null,current.request.events_after ?? null,`${current.step} uses held event cursor`);
      }
    }
  }
});

function visibilityDocument() {
  let listener;
  return { visibilityState: 'visible', addEventListener(name, fn) { if (name === 'visibilitychange') listener = fn; },
    set(state) { this.visibilityState = state; listener?.(); } };
}

test('hidden inventory revision waits until visible, then reads once only if due', async () => {
  const doc = visibilityDocument(); let revision = REV_A, calls = 0, clock = 0;
  const reads = createLaneReads({ document: doc, now: () => clock, show: async () => { calls++; return reply({revision}); } });
  reads.updateInventory(inventory(lane())); await reads.requestMembers(LANE_ID);
  doc.set('hidden'); revision = REV_B; reads.updateInventory(inventory(lane(REV_B)));
  assert.equal(calls, 1, 'hidden revision changes do not issue a show');
  doc.set('visible'); await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls, 2, 'one due refresh on becoming visible');
  assert.equal(reads.getRead(LANE_ID, 'members').detailRevision, REV_B);
  doc.set('hidden'); doc.set('visible'); await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls, 2, 'a visibility flip alone does not refresh');
  clock += 600001; doc.set('hidden'); doc.set('visible'); await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls, 3, 'a result older than ten minutes refreshes once');
});

test('a paged lane read pauses its next page while hidden and resumes its original waiter', async () => {
  const doc = visibilityDocument(), first = deferred(), calls=[];
  const members = Array.from({length: 33}, (_, i) => member(`spec_fixture__${String(i).padStart(2,'0')}`));
  const reads = createLaneReads({ document: doc, show: (_lane, options) => {
    calls.push(options); return calls.length === 1 ? first.promise : Promise.resolve(reply({members:members.slice(32),total:33}));
  }});
  reads.updateInventory(inventory(lane()));
  const waiting=reads.requestMembers(LANE_ID), joined=reads.requestMembers(LANE_ID);
  doc.set('hidden'); first.resolve(reply({members:members.slice(0,32),total:33,next:members[31].spec_id}));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls.length,1,'no next page while hidden');
  doc.set('visible'); const [result, shared] = await Promise.all([waiting,joined]);
  assert.equal(calls.length,2); assert.equal(result.status,'held'); assert.deepEqual(shared,result);
});

test('new hidden demand waits and a rapid re-hide cannot release a paused page', async () => {
  const doc=visibilityDocument(), calls=[];
  const members=Array.from({length:33},(_,i)=>member(`spec_fixture__${String(i).padStart(2,'0')}`));
  const reads=createLaneReads({document:doc,show:async (_lane, options)=>{
    calls.push(options); return options.membersAfter ? reply({members:members.slice(32),total:33})
      : reply({members:members.slice(0,32),total:33,next:members[31].spec_id});
  }});
  reads.updateInventory(inventory(lane())); doc.set('hidden');
  const waiting=reads.requestMembers(LANE_ID);
  assert.equal(calls.length,0,'new demand is deferred while hidden');
  doc.set('visible'); doc.set('hidden'); await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls.length,1,'the next page stays paused after a rapid re-hide');
  doc.set('visible'); doc.set('hidden'); await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls.length,1,'a second rapid re-hide does not release the paused page');
  doc.set('visible'); assert.equal((await waiting).status,'held'); assert.equal(calls.length,2);
});

test('hidden revision change preserves joined waiters and refreshes only the current revision', async () => {
  const doc=visibilityDocument(), first=deferred(); let calls=0;
  const reads=createLaneReads({document:doc,show:()=>++calls===1 ? first.promise : Promise.resolve(reply({revision:REV_B}))});
  reads.updateInventory(inventory(lane()));
  const waiting=reads.requestMembers(LANE_ID), joined=reads.requestMembers(LANE_ID);
  doc.set('hidden'); reads.updateInventory(inventory(lane(REV_B)));
  first.resolve(reply()); await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls,1,'changed revision does not restart while hidden');
  doc.set('visible'); const [result, shared]=await Promise.all([waiting,joined]);
  assert.equal(calls,2); assert.equal(result.detailRevision,REV_B); assert.deepEqual(shared,result);
});

test('goals read requests one member and accepts only a complete identified projection', async () => {
  const goals = Array.from({ length: 11 }, (_, i) => ({ goal_id: `goal_${i}`, title: `Goal ${i}` }));
  const calls = [];
  const reads = createLaneReads({ show: async (...args) => { calls.push(args); return reply({ goals }); } });
  reads.updateInventory(inventory(lane()));

  const state = await reads.requestGoals(LANE_ID);

  assert.deepEqual(calls, [[LANE_ID, { membersLimit: 1, changedAfter: '' }]]);
  assert.equal(state.status, 'held');
  assert.equal(state.reply.projection.goals.length, 11);
  assert.equal(state.detailRevision, REV_A);
});

test('goals reads reject mismatched lane identities and malformed detail revisions', async () => {
  let calls = 0;
  const reads = createLaneReads({ show: async () => {
    calls += 1;
    if (calls === 1) return { ...reply(), lane: { lane_id: 'lane_other' } };
    if (calls === 2) return { ...reply(), projection: { ...reply().projection, lane_id: 'lane_other' } };
    if (calls === 3) return reply({ revision: 'not-a-sha256' });
    return reply();
  } });
  reads.updateInventory(inventory(lane()));

  for (let attempt = 1; attempt <= 3; attempt += 1) {
    await reads.requestGoals(LANE_ID);
    assert.equal(reads.getRead(LANE_ID, 'goals').status, 'failed');
    await reads.retry(LANE_ID, 'goals');
    if (attempt < 3) assert.equal(reads.getRead(LANE_ID, 'goals').status, 'failed');
  }
  assert.equal(reads.getRead(LANE_ID, 'goals').status, 'held');
  assert.equal(calls, 4);
});

test('incomplete goal replies stay failed and Retry recovers without treating them as empty', async () => {
  let calls = 0;
  const reads = createLaneReads({ show: async () => {
    calls += 1;
    if (calls === 1) return reply({ goals: [{ goal_id: 'goal_fixture' }], goalsTotal: 2, revision: REV_A });
    if (calls === 2) return reply({ goals: [{ goal_id: 'goal_fixture' }], revision: REV_A });
    throw { error_code: 'work_lane_not_found' };
  } });
  reads.updateInventory(inventory(lane()));

  await reads.requestGoals(LANE_ID);
  assert.equal(reads.getRead(LANE_ID, 'goals').status, 'failed', 'a partial goal list is not a valid empty answer');
  assert.equal(reads.getRead(LANE_ID, 'goals').reply, null);
  await reads.retry(LANE_ID, 'goals');
  assert.equal(reads.getRead(LANE_ID, 'goals').status, 'held');
  const held = reads.getRead(LANE_ID, 'goals').reply;
  await reads.retry(LANE_ID, 'goals');
  assert.equal(reads.getRead(LANE_ID, 'goals').status, 'failed', 'daemon failures stay explicit');
  assert.strictEqual(reads.getRead(LANE_ID, 'goals').reply, held, 'failed refresh retains current held data');
  assert.equal(calls, 3);
});

test('members read pages at 32, validates cursors, and holds a complete aggregate that also serves goals', async () => {
  const members = Array.from({ length: 33 }, (_, i) => member(`spec_fixture__${String(i).padStart(2, '0')}`));
  const goals = [{ goal_id: GOAL_ID, title: 'Fixture goal' }];
  const calls = [];
  const reads = createLaneReads({ show: async (laneId, options) => {
    calls.push([laneId, options]);
    if (calls.length === 1) return reply({ goals, members: members.slice(0, 32), total: 33,
      next: members[31].spec_id });
    return reply({ goals, members: members.slice(32), total: 33 });
  } });
  reads.updateInventory(inventory(lane()));

  const state = await reads.requestMembers(LANE_ID);

  assert.deepEqual(calls, [
    [LANE_ID, { membersLimit: 32, changedAfter: '' }],
    [LANE_ID, { membersLimit: 32, membersAfter: members[31].spec_id }],
  ]);
  assert.equal(state.status, 'held');
  assert.equal(state.reply.members.length, 33);
  assert.equal(state.reply.projection.members.length, 33);
  assert.equal(state.reply.members_total, 33);
  assert.equal(state.reply.members_next, null);
  assert.strictEqual(reads.getRead(LANE_ID, 'goals').reply, state.reply);
  assert.equal((await reads.requestGoals(LANE_ID)).reply, state.reply);
  assert.equal(calls.length, 2, 'a held members read supplies the complete goals');
});

test('goal read filters every page and holds the selected goal with its complete members', async () => {
  const first = member('spec_fixture__a');
  const second = member('spec_fixture__b');
  const calls = [];
  const reads = createLaneReads({ show: async (laneId, options) => {
    calls.push([laneId, options]);
    return calls.length === 1
      ? reply({ goals: [{ goal_id: GOAL_ID }], members: [first], total: 2, next: first.spec_id, goalId: GOAL_ID })
      : reply({ goals: [{ goal_id: GOAL_ID }], members: [second], total: 2, goalId: GOAL_ID });
  } });
  reads.updateInventory(inventory(lane()));

  const state = await reads.requestGoal(LANE_ID, GOAL_ID);

  assert.deepEqual(calls, [
    [LANE_ID, { membersLimit: 32, goalId: GOAL_ID, changedAfter: '' }],
    [LANE_ID, { membersLimit: 32, goalId: GOAL_ID, membersAfter: first.spec_id }],
  ]);
  assert.equal(state.status, 'held');
  assert.deepEqual(state.reply.members.map(item => item.spec_id), [first.spec_id, second.spec_id]);
  assert.equal(state.reply.projection.selected_goal.goal_id, GOAL_ID);
});

test('bad cursors, duplicate IDs, and count mismatches fail visibly; Retry can recover', async () => {
  let calls = 0;
  const a = member('spec_fixture__a');
  const b = member('spec_fixture__b');
  const reads = createLaneReads({ show: async () => {
    calls += 1;
    if (calls === 1) return reply({ members: [a], total: 2, next: 'spec_fixture__z' });
    if (calls === 2) return reply({ members: [a], total: 2, next: a.spec_id });
    if (calls === 3) return reply({ members: [a], total: 2 });
    if (calls === 4) return reply({ members: [a, b], total: 3 });
    return reply({ members: [a, b], total: 2 });
  } });
  reads.updateInventory(inventory(lane()));

  await reads.requestMembers(LANE_ID);
  assert.equal(reads.getRead(LANE_ID, 'members').status, 'failed');
  assert.equal(reads.getRead(LANE_ID, 'members').reply, null);
  await reads.retry(LANE_ID, 'members');
  assert.equal(reads.getRead(LANE_ID, 'members').status, 'failed', 'repeated page IDs are rejected');
  await reads.retry(LANE_ID, 'members');
  assert.equal(reads.getRead(LANE_ID, 'members').status, 'failed', 'a short aggregate is not held');
  await reads.retry(LANE_ID, 'members');
  assert.equal(reads.getRead(LANE_ID, 'members').status, 'held');
  assert.equal(reads.getRead(LANE_ID, 'members').reply.members.length, 2);
  assert.equal(calls, 5);
});

// The bridge can serve its cached first page until inventory advances, while
// an uncached continuation already sees the daemon's new membership.
for (const change of ['reorder', 'replace', 'legacy replacement']) {
  for (const inventoryFirst of [false, true]) {
    test(`paged ${change} recovers once with inventory ${inventoryFirst ? 'before' : 'after'} the continuation`, async () => {
      const ids = Array.from({ length: 33 }, (_, i) => `spec_fixture__n${String(i).padStart(2, '0')}`);
      const order = change === 'reorder' ? [ids[32], ...ids.slice(0, 32)] : [ids[0] + 'b', ...ids.slice(1)];
      const revision = change === 'reorder' ? REV_A : REV_B;
      const goalId = inventoryFirst ? GOAL_ID : null;
      const calls = [];
      const continuation = deferred();
      let inventoryVersion = 1;
      function page(after, version) {
        const stored = version === 1 ? ids : order;
        const sorted = [...stored].sort();
        const pageIds = after ? sorted.slice(32) : sorted.slice(0, 32);
        const result = reply({ revision: version === 1 ? REV_A : revision, members: pageIds.map(member),
          next: after ? null : sorted[31], total: 33, goalId });
        if (change !== 'legacy replacement') result.lane.version = version;
        result.explicit_member_positions = Object.fromEntries(pageIds.map(id => [id, stored.indexOf(id)]));
        return result;
      }
      const reads = createLaneReads({ show: (laneId, options) => {
        assert.equal(laneId, LANE_ID);
        assert.equal(options.goalId ?? null, goalId);
        calls.push(options.membersAfter ?? null);
        if (calls.length === 2) return continuation.promise;
        return Promise.resolve(page(options.membersAfter, inventoryVersion));
      } });
      const states = [];
      reads.subscribe(() => states.push(reads.getRead(LANE_ID, goalId ? 'goal' : 'members', goalId)));
      reads.updateInventory(inventory(lane(REV_A, { version: 1 })));
      const pending = goalId ? reads.requestGoal(LANE_ID, goalId) : reads.requestMembers(LANE_ID);
      const joined = goalId ? reads.requestGoal(LANE_ID, goalId) : reads.requestGoals(LANE_ID);
      await new Promise(resolve => setImmediate(resolve));
      assert.deepEqual(calls, [null, ids[31]]);
      function advance() {
        inventoryVersion = 2;
        reads.updateInventory(inventory(lane(revision, { version: 2 })));
      }
      if (inventoryFirst) advance();
      continuation.resolve(page(ids[31], 2));
      if (!inventoryFirst) {
        await new Promise(resolve => setImmediate(resolve));
        assert.deepEqual(calls, [null, ids[31]], 'wait until the cached first page is invalidated');
        advance();
      }
      const state = await pending;
      assert.deepEqual(await joined, state);
      assert.equal(state.status, 'held');
      assert.equal(state.detailRevision, revision);
      assert.equal(state.reply.lane.version, change === 'legacy replacement' ? undefined : 2);
      assert.deepEqual(state.reply.members.map(row => row.spec_id), [...order].sort());
      const positions = Object.fromEntries(order.map((id, i) => [id, i]));
      assert.deepEqual(state.reply.explicit_member_positions, positions);
      assert.deepEqual(calls, [null, ids[31], null, ids[31]]);
      assert.equal(states.some(s => s.status === 'failed' || (s.reply && s.reply !== state.reply)), false);
    });
  }
}

test('a mixed read waits through presence updates and releases joined callers at its deadline', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const a = member('a');
  let calls = 0;
  const reads = createLaneReads({ show: async () => ++calls === 1
    ? reply({ members: [a], total: 2, next: a.spec_id })
    : reply({ revision: REV_B, members: [member('b')], total: 2 }) });
  reads.updateInventory(inventory(lane()));
  const pending = reads.requestMembers(LANE_ID), joined = reads.requestGoals(LANE_ID);
  await new Promise(resolve => setImmediate(resolve));
  reads.updateInventory(inventory(lane(REV_A, { working: 1 })));
  assert.equal(reads.getRead(LANE_ID, 'members').status, 'loading');
  t.mock.timers.tick(5000);
  assert.equal((await pending).status, 'failed');
  assert.equal((await joined).reply, null);
  assert.equal(calls, 2);
});

test('a hidden recovery retains its budget when the new read sees another change', async () => {
  const doc = visibilityDocument();
  const a = member('a'), b = member('b');
  const responses = [
    reply({ members: [a], total: 2, next: a.spec_id }),
    reply({ revision: REV_B, members: [b], total: 2 }),
    reply({ revision: REV_C, members: [b] }),
  ];
  let calls = 0;
  const reads = createLaneReads({ document: doc, show: async () => responses[calls++] });
  reads.updateInventory(inventory(lane()));
  const pending = reads.requestMembers(LANE_ID);
  await new Promise(resolve => setImmediate(resolve));
  doc.set('hidden');
  reads.updateInventory(inventory(lane(REV_B)));
  assert.equal(calls, 2);
  doc.set('visible');
  assert.equal((await pending).status, 'failed');
  assert.equal(reads.getRead(LANE_ID, 'members').reply, null);
  assert.equal(calls, 3);
});

test('a page revision change restarts once from page one and a second change fails', async () => {
  const a = member('spec_fixture__a');
  const b = member('spec_fixture__b');
  let call = 0;
  const reads = createLaneReads({ show: async () => {
    call += 1;
    if (call === 1) return reply({ members: [a], total: 2, next: a.spec_id, revision: REV_A });
    if (call === 2) return reply({ members: [b], total: 2, revision: REV_B });
    if (call === 3) return reply({ members: [a], total: 2, next: a.spec_id, revision: REV_B });
    return reply({ members: [b], total: 2, revision: REV_C });
  } });
  reads.updateInventory(inventory(lane(REV_A)));

  const pending = reads.requestMembers(LANE_ID);
  await new Promise(resolve => setImmediate(resolve));
  reads.updateInventory(inventory(lane(REV_B)));
  await pending;

  assert.equal(call, 4, 'after one restart, a second page revision change fails');
  assert.equal(reads.getRead(LANE_ID, 'members').status, 'failed');
  assert.equal(reads.getRead(LANE_ID, 'members').reply, null);
});

test('an in-flight reply for a superseded frame is discarded and re-read at once', async () => {
  const requests = [];
  const reads = createLaneReads({ show: () => {
    const item = deferred();
    requests.push(item);
    return item.promise;
  } });
  reads.updateInventory(inventory(lane(REV_A)));
  const pending = reads.requestMembers(LANE_ID);
  assert.equal(requests.length, 1);

  reads.updateInventory(inventory(lane(REV_B)));
  assert.equal(requests.length, 2);
  assert.deepEqual(reads.getRead(LANE_ID, 'members'), {
    status: 'loading', reply: null, detailRevision: null, error: null,
  });
  requests[0].resolve(reply({ revision: REV_A, members: [member('spec_fixture__old')] }));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(reads.getRead(LANE_ID, 'members').reply, null, 'old detail is never exposed at the new revision');

  requests[1].resolve(reply({ revision: REV_B, members: [member('spec_fixture__new')] }));
  const state = await pending;
  assert.equal(state.status, 'held');
  assert.equal(state.detailRevision, REV_B);
  assert.deepEqual(state.reply.members.map(item => item.spec_id), ['spec_fixture__new']);
});

test('a goals demand coalesces into the restarted in-flight B members read', async () => {
  const requests = [];
  const reads = createLaneReads({ show: (laneId, options) => {
    const item = deferred();
    requests.push({ laneId, options, ...item });
    return item.promise;
  } });
  reads.updateInventory(inventory(lane(REV_A)));
  const members = reads.requestMembers(LANE_ID);
  reads.updateInventory(inventory(lane(REV_B)));
  const goals = reads.requestGoals(LANE_ID);
  assert.deepEqual(requests.map(row => row.options), [{ membersLimit: 32, changedAfter: '' }, { membersLimit: 32, changedAfter: '' }]);
  assert.equal(reads.getRead(LANE_ID, 'goals').status, 'loading');
  requests[0].resolve(reply({ revision: REV_A, goals: [{goal_id: 'old'}] }));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(reads.getRead(LANE_ID, 'goals').reply, null);
  requests[1].resolve(reply({ revision: REV_B, goals: [{ goal_id: GOAL_ID, title: 'Fixture goal' }] }));
  const [membersResult, goalsResult] = await Promise.all([members, goals]);
  assert.equal(membersResult.detailRevision, REV_B);
  assert.equal(goalsResult.detailRevision, REV_B);
  assert.strictEqual(reads.getRead(LANE_ID, 'goals').reply, membersResult.reply);
  assert.equal(requests.length, 2);
});

test('a mismatched reply waits hidden for its exact frame; any other frame restarts the read', async () => {
  const calls = [];
  const reads = createLaneReads({ show: async () => {
    calls.push(calls.length + 1);
    return calls.length === 1
      ? reply({ revision: REV_B, members: [member('spec_fixture__b')] })
      : reply({ revision: REV_C, members: [member('spec_fixture__c')] });
  } });
  reads.updateInventory(inventory(lane(REV_A)));
  const pending = reads.requestMembers(LANE_ID);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(reads.getRead(LANE_ID, 'members').status, 'loading');
  assert.equal(reads.getRead(LANE_ID, 'members').reply, null);

  reads.updateInventory(inventory(lane(REV_C)));
  const state = await pending;
  assert.equal(calls.length, 2);
  assert.equal(state.status, 'held');
  assert.equal(state.detailRevision, REV_C);
  assert.deepEqual(state.reply.members.map(item => item.spec_id), ['spec_fixture__c']);
});

test('a matching revision frame holds a previously hidden candidate', async () => {
  const reads = createLaneReads({ show: async () => reply({ revision: REV_B, members: [member('spec_fixture__b')] }) });
  reads.updateInventory(inventory(lane(REV_A)));
  const pending = reads.requestMembers(LANE_ID);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(reads.getRead(LANE_ID, 'members').reply, null);

  reads.updateInventory(inventory(lane(REV_B)));
  const state = await pending;
  assert.equal(state.status, 'held');
  assert.equal(state.detailRevision, REV_B);
});

test('a presence-only inventory change keeps held data without a read until it is ten minutes old', async () => {
  let clock = 0;
  let calls = 0;
  const reads = createLaneReads({ now: () => clock, show: async () => {
    calls += 1;
    return reply({ members: [member(`spec_fixture__${calls}`)] });
  } });
  reads.updateInventory(inventory(lane(REV_A)));
  await reads.requestMembers(LANE_ID);
  await reads.requestGoals(LANE_ID);
  const original = reads.getRead(LANE_ID, 'members').reply;
  assert.equal(calls, 1, 'the members read also serves goals');

  // Inventory pushes carry presence and working counts, which detail_revision excludes.
  for (let push = 0; push < 20; push++) {
    clock += 30 * 1000;
    reads.updateInventory(inventory(lane(REV_A, { working: push % 2, last_activity: String(clock) })));
  }
  assert.equal(calls, 1, 'twenty presence pushes over ten minutes read nothing');
  assert.equal(reads.getRead(LANE_ID, 'members').status, 'held');
  assert.strictEqual(reads.getRead(LANE_ID, 'members').reply, original);

  // Worked time is also outside the revision, so held data older than ten minutes refreshes once.
  clock += 1000;
  reads.updateInventory(inventory(lane(REV_A, { working: 3 })));
  assert.equal(calls, 2);
  assert.strictEqual(reads.getRead(LANE_ID, 'members').reply, original, 'the refresh keeps showing held data');
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(reads.getRead(LANE_ID, 'members').reply.members.map(item => item.spec_id), ['spec_fixture__2']);
  reads.updateInventory(inventory(lane(REV_A, { working: 4 })));
  assert.equal(calls, 2);

  // A new detail revision still reads at once.
  clock += 1000;
  reads.updateInventory(inventory(lane(REV_B)));
  assert.equal(calls, 3);
});

test('a failed read waits for Retry, a new revision or ten minutes, not for presence pushes', async () => {
  let clock = 0;
  let calls = 0;
  const reads = createLaneReads({ now: () => clock, show: async () => { calls += 1; throw new Error('refused'); } });
  reads.updateInventory(inventory(lane(REV_A)));
  await reads.requestGoals(LANE_ID);
  assert.equal(reads.getRead(LANE_ID, 'goals').status, 'failed');
  for (let push = 0; push < 20; push++) {
    clock += 30 * 1000;
    reads.updateInventory(inventory(lane(REV_A, { working: push })));
  }
  assert.equal(calls, 1, 'presence pushes do not retry a failed read');
  clock += 1000;
  reads.updateInventory(inventory(lane(REV_A, { working: 99 })));
  assert.equal(calls, 2, 'ten minutes on, the next push tries again');
  await new Promise(resolve => setImmediate(resolve));
  reads.updateInventory(inventory(lane(REV_B)));
  assert.equal(calls, 3, 'a new revision tries again at once');
});

test('same-revision entry changes refresh while preserving held data; failure keeps data and Retry recovers', async () => {
  const refreshed = deferred();
  let calls = 0;
  let clock = 0;
  const reads = createLaneReads({ now: () => clock, show: async () => {
    calls += 1;
    if (calls === 1) return reply({ members: [member('spec_fixture__a')] });
    if (calls === 2) return refreshed.promise;
    return reply({ members: [member('spec_fixture__b')] });
  } });
  reads.updateInventory(inventory(lane(REV_A)));
  await reads.requestMembers(LANE_ID);
  const original = reads.getRead(LANE_ID, 'members').reply;

  clock += 10 * 60 * 1000 + 1000;
  reads.updateInventory(inventory(lane(REV_A, { activity: 'working' })));
  const loading = reads.getRead(LANE_ID, 'members');
  assert.equal(loading.status, 'loading');
  assert.strictEqual(loading.reply, original);
  refreshed.reject(new Error('temporary read failure'));
  await new Promise(resolve => setImmediate(resolve));
  const failed = reads.getRead(LANE_ID, 'members');
  assert.equal(failed.status, 'failed');
  assert.strictEqual(failed.reply, original);

  await reads.retry(LANE_ID, 'members');
  assert.equal(reads.getRead(LANE_ID, 'members').status, 'held');
  assert.deepEqual(reads.getRead(LANE_ID, 'members').reply.members.map(item => item.spec_id), ['spec_fixture__b']);
  assert.equal(calls, 3);
});

test('held data is dropped on a new detail revision and on lane removal', async () => {
  let calls = 0;
  const reads = createLaneReads({ show: async (laneId) => {
    calls += 1;
    return reply({ revision: calls === 1 ? REV_A : REV_B, members: [member(`spec_fixture__${calls}`)] });
  } });
  reads.updateInventory(inventory(lane(REV_A)));
  await reads.requestMembers(LANE_ID);

  reads.updateInventory(inventory(lane(REV_B)));
  assert.equal(reads.getRead(LANE_ID, 'members').reply, null);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(reads.getRead(LANE_ID, 'members').status, 'held');
  assert.equal(reads.getRead(LANE_ID, 'members').detailRevision, REV_B);

  reads.updateInventory(inventory(null));
  assert.deepEqual(reads.getRead(LANE_ID, 'members'), {
    status: 'idle', reply: null, detailRevision: null, error: null,
  });
});

test('subscribers are notified for loading, held, failed, and retry transitions', async () => {
  let calls = 0;
  const reads = createLaneReads({ show: async () => {
    calls += 1;
    if (calls === 1) throw new Error('offline');
    return reply({ members: [] });
  } });
  reads.updateInventory(inventory(lane()));
  let notifications = 0;
  const unsubscribe = reads.subscribe(() => { notifications += 1; });

  await reads.requestMembers(LANE_ID);
  assert.equal(reads.getRead(LANE_ID, 'members').status, 'failed');
  await reads.retry(LANE_ID, 'members');
  assert.equal(reads.getRead(LANE_ID, 'members').status, 'held');
  assert.ok(notifications >= 4);
  unsubscribe();
  const before = notifications;
  reads.updateInventory(inventory(lane(REV_B)));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(notifications, before);
});

test('presence pushes do not restart an in-flight paged read', async () => {
  const calls = [];
  const reads = createLaneReads({ show: (_laneId, options) => {
    const item = deferred(); calls.push({ options, ...item }); return item.promise;
  } });
  reads.updateInventory(inventory(lane(REV_A, { working: 0 })));
  const pending = reads.requestMembers(LANE_ID);
  const first = member('spec_fixture__a');
  calls[0].resolve(reply({ members: [first], total: 2, next: first.spec_id }));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls.length, 2);
  for (let push = 1; push <= 4; push++) reads.updateInventory(inventory(lane(REV_A, { working: push })));
  assert.equal(calls.length, 2, 'unchanged detail does not start page one again');
  calls[1].resolve(reply({ members: [member('spec_fixture__b')], total: 2 }));
  const state = await pending;
  assert.equal(state.status, 'held');
  assert.deepEqual(state.reply.members.map(item => item.spec_id), ['spec_fixture__a', 'spec_fixture__b']);
});

test('presence pushes preserve a reply waiting for its matching revision', async () => {
  let calls = 0;
  const reads = createLaneReads({ show: async () => { calls++; return reply({ revision: REV_B, members: [member('spec_fixture__b')] }); } });
  reads.updateInventory(inventory(lane(REV_A, { working: 0 })));
  const pending = reads.requestMembers(LANE_ID);
  await new Promise(resolve => setImmediate(resolve));
  reads.updateInventory(inventory(lane(REV_A, { working: 1 })));
  assert.equal(calls, 1, 'unchanged detail continues waiting');
  reads.updateInventory(inventory(lane(REV_B, { working: 2 })));
  assert.equal((await pending).detailRevision, REV_B);
  assert.equal(calls, 1);
});

test('seat-only inventory changes refresh an open detail without waiting ten minutes', async () => {
  const lead = { stream_id: 'host:lead', activity: 'idle' };
  let calls = 0;
  const reads = createLaneReads({ show: async () => { calls++; return reply({ members: [{ ...member('spec-a'), lead_seat: calls === 1 ? null : lead }] }); } });
  const initial = lane(REV_A, { version: 1, progress: { members: [{ spec_id: 'spec-a', lead_seat: null }] } });
  reads.updateInventory(inventory(initial)); await reads.requestMembers(LANE_ID);
  reads.updateInventory(inventory({ ...initial, progress: { members: [{ spec_id: 'spec-a', lead_seat: lead }] } }));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls, 2);
  assert.deepEqual(reads.getRead(LANE_ID, 'members').reply.members[0].lead_seat, lead);
});

test('seat change during a pending read triggers a fresh read after it settles', async () => {
  const first = deferred(); let calls = 0;
  const lead = { stream_id: 'host:lead', activity: 'idle' };
  const reads = createLaneReads({ show: async () => { calls++; return calls === 1 ? first.promise : reply({ members: [{ ...member('spec-a'), lead_seat: lead }] }); } });
  const initial = lane(REV_A, { version: 1, progress: { members: [{ spec_id: 'spec-a', lead_seat: null }] } });
  reads.updateInventory(inventory(initial)); const pending = reads.requestMembers(LANE_ID);
  reads.updateInventory(inventory({ ...initial, progress: { members: [{ spec_id: 'spec-a', lead_seat: lead }] } }));
  first.resolve(reply({ members: [{ ...member('spec-a'), lead_seat: null }] })); await pending;
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls, 2);
  assert.deepEqual(reads.getRead(LANE_ID, 'members').reply.members[0].lead_seat, lead);
});
