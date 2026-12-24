'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const clientSingleton = require('../main/chat_stream_client');

test('request-id dispatch resolves a lane-show delta but never another pending command', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  const fixture=require('./fixtures/lane_delta_frames.json');
  const frame=fixture.steps.find(step=>step.reply.type==='work_lanes.show.delta').reply;
  const client=new clientSingleton.constructor(), sent=[];
  client._ws={readyState:1,send:raw=>sent.push(JSON.parse(raw))}; client.connected=true;
  const pending=client.workLanesShow(frame.lane_id,{changedAfter:frame.base_cursor});
  const delta={...frame,request_id:sent[0].request_id};
  const consumed=client._handleCommandResponse(delta);
  const outcome=pending.catch(error=>error.error);
  if(!consumed) t.mock.timers.tick(120000);
  assert.equal(consumed,true,'the actual request router recognizes the delta');
  assert.equal((await outcome).type,'work_lanes.show.delta');
  const other=client.sendCommand({type:'fixture.other'},'fixture.other',{rawResponse:true}).catch(()=>{});
  assert.equal(client._handleCommandResponse({...delta,request_id:sent[1].request_id}),false,'delta cannot settle an unrelated request');
  client._rejectPending('test cleanup'); await other;
});

test('workLanesShow forwards an opaque cursor and event cursor without dropping an empty start cursor', async () => {
  const client=new clientSingleton.constructor(), sent=[];
  client.sendCommand=async payload=>{sent.push(payload);return {type:'work_lanes.show.ok'};};
  await client.workLanesShow('lane_fixture',{goalId:'goal_fixture',changedAfter:'',eventsAfter:'event_fixture'});
  assert.deepEqual(sent[0],{type:'work_lanes.show',lane_id:'lane_fixture',goal_id:'goal_fixture',changed_after:'',events_after:'event_fixture'});
});

test('workLanesShow maps options to one daemon request and preserves success and failure', async () => {
  const client = new clientSingleton.constructor();
  const requests = [];
  const detail = {
    type: 'work_lanes.show.ok',
    lane: { lane_id: 'lane_fixture' },
    projection: { lane_id: 'lane_fixture', goals: [], goals_total: 0 },
    detail_revision: 'a'.repeat(64),
  };
  client.sendCommand = async (...args) => { requests.push(args); return detail; };

  const options = { goalId: 'goal_fixture', membersAfter: 'spec_fixture__a', membersLimit: 1 };
  const reply = await client.workLanesShow('lane_fixture', options);
  assert.deepEqual(requests[0], [{ type: 'work_lanes.show', lane_id: 'lane_fixture', goal_id: 'goal_fixture',
    members_after: 'spec_fixture__a', members_limit: 1 }, 'work_lanes.show', { rawResponse: true, timeoutMs: 120000 }]);
  assert.strictEqual(reply, detail);

  const failure = { type: 'work_lanes.show.error', error_code: 'work_lane_not_found' };
  client.sendCommand = async (...args) => { requests.push(args); throw failure; };
  await assert.rejects(client.workLanesShow('missing_lane'), error => error === failure);
  assert.deepEqual(requests[1], [{ type: 'work_lanes.show', lane_id: 'missing_lane' },
    'work_lanes.show', { rawResponse: true, timeoutMs: 120000 }]);
});

test('workLanesShow sends the slices option as asked and no cursor or filter key with it', async () => {
  const client=new clientSingleton.constructor(), sent=[];
  client.sendCommand=async payload=>{sent.push(payload);return {type:'work_lanes.show.ok'};};
  await client.workLanesShow('lane_fixture',{withSlices:true,membersLimit:1,goalId:null,membersAfter:null,changedAfter:null,eventsAfter:null});
  assert.deepEqual(sent[0],{type:'work_lanes.show',lane_id:'lane_fixture',members_limit:1,with_slices:true});
  await client.workLanesShow('lane_fixture',{withSlices:false,membersLimit:32});
  await client.workLanesShow('lane_fixture',{membersLimit:32});
  assert.deepEqual(sent.slice(1),[{type:'work_lanes.show',lane_id:'lane_fixture',members_limit:32},{type:'work_lanes.show',lane_id:'lane_fixture',members_limit:32}],
    'a read without slices never names the option');
});

test('R4: workLanesShow refuses slices with any cursor or goal key before sending, the empty change cursor included', async () => {
  const client=new clientSingleton.constructor(), sent=[];
  client.sendCommand=async payload=>{sent.push(payload);return {type:'work_lanes.show.ok'};};
  for (const [key,value] of [['goalId','goal_fixture'],['membersAfter','spec_fixture__a'],['changedAfter',''],['changedAfter','cursor_a'],['eventsAfter','event_a']]) {
    let refused=null;
    try { await client.workLanesShow('lane_fixture',{withSlices:true,membersLimit:1,[key]:value}); } catch (error) { refused=error; }
    assert.ok(refused instanceof TypeError, `${key}=${JSON.stringify(value)} is refused locally`);
  }
  assert.equal(sent.length,0,'nothing was sent');
  await client.workLanesShow('lane_fixture',{withSlices:true,membersLimit:1,goalId:undefined,changedAfter:null});
  assert.deepEqual(sent,[{type:'work_lanes.show',lane_id:'lane_fixture',members_limit:1,with_slices:true}],'undefined and null keys are not conflicts');
});
