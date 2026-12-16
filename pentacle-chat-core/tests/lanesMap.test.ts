import { test } from 'node:test';
import assert from 'node:assert/strict';
import type { LaneViewLane as WorkLane, LaneViewProject as WorkProject } from '../src/types/laneViewTypes';
import { projectConnector, mapLayout, innerBox, outerBox, ringedMapLayout } from '../src/services/lanesMap';

test('geometry: single ring preserves mobile constants and link distances', () => {
  for (const width of [375, 390, 430, 440]) for (let count = 1; count <= 6; count++) {
    const map = mapLayout(count, width);
    assert.deepEqual([map.hub, map.size, map.radius, map.cx, map.cy, map.height], [52, 52, 108, width / 2, 190, 404]);
    for (const [i, p] of map.inner.entries()) {
      assert.ok(Math.abs(Math.hypot(p.x - map.cx, p.y - map.cy) - 108) < 1e-6);
      assert.ok(Math.abs(Math.hypot(map.links[i].to.x - p.x, map.links[i].to.y - p.y) - 26) < 1e-6);
    }
  }
});

test('geometry: mobile name box estimates', () => {
  assert.deepEqual(innerBox(0, 0, 'Pentacle mobile'), [-49, -23, 49, 67]);
  assert.deepEqual(innerBox(0, 0, 'J3'), [-23, -23, 23, 53]);
  assert.deepEqual(outerBox(0, 0, 'J3'), [-20, -20, 20, 36]);
  assert.deepEqual(outerBox(0, 0, 'Implementation documentation'), [-39, -20, 39, 49]);
});

test('geometry: two-circle layout preserves mobile radius, spacing and coverage', () => {
  for (const width of [375, 390, 402, 430, 440]) for (const busy of [0, 1, 2, 4, 6, 7, 9, 12, 16, 30]) for (const count of [3, 9, 14, 24, 40]) {
    const names = Array.from({ length: busy + count }, (_, i) => ({ id: `l${i}`, title: `Lane ${i}` }));
    const inner = names.slice(0, Math.min(6, busy)), extra = names.slice(inner.length, busy), quiet = names.slice(busy);
    const map = ringedMapLayout(inner, extra, quiet, width);
    assert.equal(map.radius, inner.length <= 4 ? 94 : inner.length === 5 ? 96 : 98);
    const ids = map.outer.flatMap(o => o.kind === 'lane' ? [o.id] : o.ids);
    assert.deepEqual(ids.sort(), [...extra, ...quiet].map(x => x.id).sort());
    for (const o of map.outer) assert.ok(Math.abs(Math.hypot(o.x - map.cx, o.y - map.cy) - map.outerRadius) < 1e-6);
  }
});

test('geometry: mobile overflow retains busy and quiet counts', () => {
  const lanes = Array.from({ length: 39 }, (_, i) => ({ id: `l${i}`, title: `Lane ${i}` }));
  const map = ringedMapLayout(lanes.slice(0, 6), lanes.slice(6, 30), lanes.slice(30), 440);
  assert.ok(map.outer.some(o => o.kind === 'more' && o.tone === 'busy'));
  const quiet = map.outer.find(o => o.kind === 'more' && o.tone === 'quiet');
  assert.deepEqual(quiet?.kind === 'more' && quiet.ids, lanes.slice(30).map(l => l.id));
});

import { readableLaneEntries, readableLaneSections, readableMapEntries } from '../src/services/lanesMap';
const lane = (id: string, cls: 'working' | 'moving' | 'idle' | 'paused' | 'parked', stamp: string | null = null, question = false, project_id?: string) =>
  ({ lane: { lane_id: id, title: id, project_id } as WorkLane, cls, question, stamp });
const project: WorkProject = { project_id: 'p', title: 'Project', icon: 'eye', version: 1, lanes: ['park', 'b', 'a'] };
const inventory = { projects: [project] };

test('entries: a project stands where its first unparked lane stands and holds its unparked lanes in stored order', () => {
  const entries = readableLaneEntries(inventory, [lane('park', 'parked', null, false, 'p'), lane('x', 'idle'), lane('a', 'moving', null, false, 'p'), lane('b', 'idle', null, false, 'p')]);
  assert.deepEqual(entries.map(e => e.id), ['x', 'p']);
  assert.deepEqual(entries[1].lanes.map(l => l.lane.lane_id), ['b', 'a']);
});

test('entries: a project takes its busiest class, most recent time, and any needs-you flag', () => {
  const entries = readableLaneEntries(inventory, [lane('a', 'working', '2026-01-01', false, 'p'), lane('b', 'paused', '2026-02-01', true, 'p')]);
  assert.equal(entries[0].cls, 'working'); assert.equal(entries[0].stamp, '2026-02-01'); assert.equal(entries[0].question, true);
});

test('entries: a project with only parked lanes makes no entry; parked lanes are absent', () => {
  assert.deepEqual(readableLaneEntries(inventory, [lane('park', 'parked', null, false, 'p')]), []);
});

test('entries: with no projects, unparked lanes remain in frame order', () => {
  assert.deepEqual(readableLaneEntries({ projects: [] }, [lane('a', 'idle'), lane('p', 'parked'), lane('b', 'moving')]).map(e => e.id), ['a', 'b']);
});

test('sections: each entry is in the section of its class', () => {
  const entries = readableLaneEntries({ projects: [] }, [lane('a', 'working'), lane('b', 'moving'), lane('c', 'idle'), lane('d', 'paused')]);
  const sections = readableLaneSections(entries);
  assert.deepEqual(sections.map(s => s.entries.map(e => e.id)), [['a'], ['b'], ['c'], ['d']]);
});

test('sections: every section is newest first with frame ties and no stamp last', () => {
  for (const cls of ['working', 'moving', 'idle', 'paused'] as const) {
    const entries = readableLaneEntries({ projects: [] }, [lane('old', cls, '2026-01-01'), lane('tie1', cls, '2026-03-01'), lane('none', cls), lane('tie2', cls, '2026-03-01')]);
    assert.deepEqual(readableLaneSections(entries).find(s => s.entries.length)?.entries.map(e => e.id), ['tie1', 'tie2', 'old', 'none']);
  }
});

test('sections: a project sorts by its most recent lane while keeping stored lane order', () => {
  const entries = readableLaneEntries(inventory, [lane('a', 'idle', '2026-01-01', false, 'p'), lane('x', 'idle', '2026-02-01'), lane('b', 'idle', '2026-03-01', false, 'p')]);
  const rows = readableLaneSections(entries)[2].entries;
  assert.deepEqual(rows.map(e => e.id), ['p', 'x']); assert.deepEqual(rows[0].lanes.map(l => l.lane.lane_id), ['b', 'a']);
});

test('sections: needs you entries are first and sorted by activity among themselves', () => {
  const entries = readableLaneEntries({ projects: [] }, [lane('normal', 'idle', '2026-04-01'), lane('older', 'idle', '2026-01-01', true), lane('newer', 'idle', '2026-02-01', true)]);
  assert.deepEqual(readableLaneSections(entries)[2].entries.map(e => e.id), ['newer', 'older', 'normal']);
});

test('sections: held order retains existing places and inserts new entries by the rule', () => {
  const initial = readableLaneEntries({ projects: [] }, [lane('a', 'idle', '2026-03-01'), lane('b', 'idle', '2026-01-01')]);
  const held = readableLaneSections(initial);
  const updated = readableLaneEntries({ projects: [] }, [lane('a', 'idle', '2026-01-01'), lane('b', 'idle', '2026-04-01'), lane('c', 'idle', '2026-02-01')]);
  assert.deepEqual(readableLaneSections(updated, held)[2].entries.map(e => e.id), ['c', 'a', 'b']);
});

test('map entries: a project counts once toward six inner places and seventh follows existing ranking', () => {
  const entries = readableLaneEntries(inventory, [lane('a', 'working', null, false, 'p'), lane('b', 'working', null, false, 'p'), ...Array.from({ length: 6 }, (_, i) => lane(`x${i}`, 'moving', `2026-01-0${i+1}`, i === 5))]);
  const map = readableMapEntries(entries);
  assert.equal(map.inner.length, 6); assert.equal(map.extra.length, 1); assert.equal(map.inner[0].id, 'x5');
  assert.equal([...map.inner, ...map.extra].filter(e => e.id === 'p').length, 1);
});

import { lanesMapStates, projectDotAt, mapSwing } from '../src/services/lanesMap';
const projected = () => readableLaneEntries(inventory, [lane('a', 'working', null, false, 'p'), lane('b', 'idle', null, false, 'p'), lane('x', 'idle')]);
test('states: closed and each visible project share hub, height and outer radius', () => {
  const states = lanesMapStates(projected(), 390);
  assert.deepEqual(Object.keys(states.plans).sort(), ['', 'p']);
  assert.equal(states.plans[''].outerRadius, states.plans.p.outerRadius);
  assert.equal(states.plans[''].cx, states.plans.p.cx);
  assert.equal(states.plans[''].cy, states.plans.p.cy);
  assert.equal(states.plans[''].height, states.plans.p.height);
});
test('states: open lanes stay on their project circle in stored order and include quiet members', () => {
  const states = lanesMapStates(projected(), 390), closed = states.at[''].p, opened = states.at.p;
  assert.equal(opened.a.ring, closed.ring); assert.equal(opened.b.ring, closed.ring);
  assert.deepEqual(states.dots.p, ['b', 'a']);
});
test('states: no projects equals existing closed layout', () => {
  const entries = readableLaneEntries({projects: []}, [lane('x', 'working'), lane('y', 'idle')]);
  const states = lanesMapStates(entries, 390);
  const original = ringedMapLayout([{id:'x', title:'x'}], [], [{id:'y', title:'y'}], 390);
  assert.deepEqual(states.plans[''], original);
});
test('dots: a single dot faces away from the hub and every dot follows its ordered index', () => {
  assert.deepEqual(projectDotAt({x: 100, y: 0}, 46, 0, 1), {x: 130, y: 0});
  const a = projectDotAt({x: 100, y: 0}, 46, 0, 2), b = projectDotAt({x: 100, y: 0}, 46, 1, 2);
  assert.ok(a.y < b.y);
});
test('swing: every intermediate point stays between endpoint radii', () => {
  const a = {x: 100, y: 0}, b = {x: 0, y: 150};
  for (let i = 0; i <= 100; i++) { const p = mapSwing(a, b, i / 100), r = Math.hypot(p.x, p.y); assert.ok(r >= 100 - 1e-9 && r <= 150 + 1e-9); }
});

test('states: opening an outer project chooses the least movement among fitting arrangements', () => {
  const fixture = { projects: [{ project_id:'p', title:'P', icon:'eye' as const, version:1, lanes:['a','b'] }] };
  const entries = readableLaneEntries(fixture, [lane('a','idle',null,false,'p'), lane('x','idle'), lane('b','idle',null,false,'p')]);
  const s = lanesMapStates(entries, 390), closed = s.at[''], open = s.at.p;
  const clock = (x:number,y:number) => (Math.atan2(x,-y)*180/Math.PI+360)%360;
  const apart = (a:number,b:number) => Math.min(Math.abs(a-b),360-Math.abs(a-b));
  const score = (a:{x:number;y:number}, b:{x:number;y:number}, x:{x:number;y:number}, r:number) => apart(clock(x.x,x.y),clock(closed.x.x,closed.x.y))**2 + 4*(r-Math.hypot(closed.x.x,closed.x.y))**2 + 4*(apart(clock(a.x+b.x,a.y+b.y),clock(closed.p.x,closed.p.y))**2 + 4*(r-Math.hypot(closed.p.x,closed.p.y))**2);
  let best = Infinity;
  for (let k=3;k<=7;k++) for(let r=150;r<=169;r+=4) for(let turn=0;turn<360/k;turn+=180/k) for(const dir of [1,-1]) {
    const points=Array.from({length:k},(_,i)=>{const rad=(720+dir*(turn+i*360/k))%360*Math.PI/180;return {x:r*Math.sin(rad),y:-r*Math.cos(rad)};});
    const placed: typeof points=[];
    for(const p of points) {
      const box=outerBox(p.x,p.y,'a');
      if(box[0]<-192 || box[2]>192 || placed.some(q=>{const b=outerBox(q.x,q.y,'a');return box[0]<b[2]+3 && b[0]<box[2]+3 && box[1]<b[3]+3 && b[1]<box[3]+3;})) continue;
      placed.push(p); if(placed.length===3) break;
    }
    if(placed.length===3) best=Math.min(best,score(placed[0],placed[1],placed[2],r));
  }
  assert.ok(Math.abs(score(open.a,open.b,open.x,Math.hypot(open.x.x,open.x.y))-best)<1e-6);
});
test('title: occupies a free gap between lanes, or is absent when no gap exists', () => {
  const p: WorkProject = {project_id:'p',title:'X',icon:'eye',version:1,lanes:['a','b']};
  const entries=readableLaneEntries({projects:[p]},[lane('a','working',null,false,'p'),lane('b','working',null,false,'p')]);
  const s=lanesMapStates(entries,390), title=s.names.p;
  assert.ok(title); assert.equal(title.title,'X');
  assert.ok(title.y < 0, 'the title sits on the upper arc when the two lanes are opposite');
  const a=s.at.p.a,b=s.at.p.b;
  assert.ok(Math.abs(Math.hypot(title.x,title.y)-(Math.hypot(a.x,a.y)+Math.hypot(b.x,b.y))/2)<1e-6);
  const one=lanesMapStates(readableLaneEntries({projects:[{...p,lanes:['a']}]},[lane('a','working',null,false,'p')]),390);
  assert.equal(one.names.p,null);
});
test('geometry: project padding protects dots without widening a longer text label', () => {
  const p: WorkProject={project_id:'p',title:'Implementation documentation',icon:'eye',version:1,lanes:['a']};
  const state=lanesMapStates(readableLaneEntries({projects:[p]},[lane('a','idle',null,false,'p')]),390);
  const node=state.plans[''].outer.find(o=>o.kind==='lane' && o.id==='p'); assert.ok(node);
  const ordinary=outerBox(0,0,p.title);
  assert.equal(node.box[2]-node.box[0],Math.max(ordinary[2]-ordinary[0],62));
});
test('states: an open inner project may use eight inner places, including a quiet member', () => {
  const p:WorkProject={project_id:'p',title:'Project',icon:'eye',version:1,lanes:['a','b','c']};
  const inputs=[lane('a','working',null,false,'p'),lane('b','idle',null,false,'p'),lane('c','moving',null,false,'p'),...Array.from({length:5},(_,i)=>lane(`x${i}`,'working'))];
  const s=lanesMapStates(readableLaneEntries({projects:[p]},inputs),440);
  assert.equal(s.plans.p.inner.length,8); assert.equal(s.at.p.b.ring,'in');
  assert.equal(s.plans.p.radius,118);
});
test('large fixture: placement remains stable when its search is optimized', async () => {
  const {lanesMapStates: exhaustive}=await import('./support/lanesMapExhaustive');
  const projects:WorkProject[]=Array.from({length:6},(_,i)=>({project_id:`p${i}`,title:`Project ${i}`,icon:'eye',version:1,lanes:Array.from({length:5},(_,j)=>`l${i*5+j}`)}));
  const lanes=Array.from({length:70},(_,i)=>lane(`l${i}`,i<30?'working':'idle',null,false,i<30?`p${Math.floor(i/5)}`:undefined));
  for(const l of lanes) l.lane.title=`Lane ${l.lane.lane_id.slice(1)}`;
  const entries=readableLaneEntries({projects},lanes), result=lanesMapStates(entries,440);
  assert.deepEqual(result,exhaustive(entries,440));
});

test('optimized states equal the exhaustive reference across real, roadmap, project and large fixtures', async () => {
  const {lanesMapStates: exhaustive} = await import('./support/lanesMapExhaustive');
  const make = (id:string, cls:'working'|'moving'|'idle'|'paused', i:number, project?:string) => lane(id,cls,new Date(Date.UTC(2026,0,1+i)).toISOString(), i===3, project);
  const real = ['Pentacle','Mobile','Government','Business','CRM','Automations','Printing','Animation','J3','Hosts','Personal'].map((title,i)=>{const l=make(title,i===1||i===2?'moving':'paused',i);l.lane.title=title;return l;});
  const roadmap = Array.from({length:20},(_,i)=>make(`road${i}`,i===0?'working':i<7?'moving':i<10?'idle':'paused',i));
  const projects:WorkProject[]=[{project_id:'p',title:'Pentacle',icon:'pentacle',version:1,lanes:['Pentacle','Mobile']},{project_id:'j',title:'J3',icon:'shield',version:1,lanes:['J3','Inactive']}];
  const two = [...real.map(l=>({...l,lane:{...l.lane,project_id:['Pentacle','Mobile'].includes(l.lane.lane_id)?'p':l.lane.lane_id==='J3'?'j':undefined}})),make('Inactive','paused',14,'j')];
  const six:WorkProject[]=Array.from({length:6},(_,i)=>({project_id:`p${i}`,title:`Project ${i}`,icon:'eye',version:1,lanes:Array.from({length:5},(_,j)=>`l${i*5+j}`)}));
  const large=Array.from({length:70},(_,i)=>make(`l${i}`,i<30?'working':'idle',i,i<30?`p${Math.floor(i/5)}`:undefined));
  const cases: [{projects:WorkProject[]}, typeof real][] = [[{projects:[]},real],[{projects:[]},roadmap],[{projects},two],[{projects:six},large]];
  for(const [inventory,items] of cases) {
    const entries=readableLaneEntries(inventory,items); assert.deepEqual(lanesMapStates(entries,440),exhaustive(entries,440));
  }
});
test('closed project map ranks missing timestamps after even pre-epoch activity', () => {
  const p:WorkProject={project_id:'p',title:'Project',icon:'eye',version:1,lanes:['a']};
  const inputs=[lane('a','working','2026-01-01',false,'p'), ...Array.from({length:4},(_,i)=>lane(`n${i}`,'working','2026-01-01')), lane('missing','working'), lane('old','working','1969-12-31T00:00:00Z')];
  const entries=readableLaneEntries({projects:[p]},inputs), selected=readableMapEntries(entries).inner.map(e=>e.id);
  const state=lanesMapStates(entries,440);const inner=Object.values(state.at['']).filter(x=>x.ring==='in').map(x=>x.node.id);
  assert.deepEqual(inner,selected);assert.ok(inner.includes('old'));assert.ok(!inner.includes('missing'));
});

test('project connector needs two visible lanes and joins each gap in order', () => {
  const positions = new Map([['a', { x: -10, y: 0 }], ['b', { x: 0, y: -10 }], ['c', { x: 10, y: 0 }]]);
  assert.equal(projectConnector(['hidden', 'a'], positions, 20, 20), null);
  assert.equal(projectConnector(['a', 'b', 'c'], positions, 20, 20), 'M 10 20 A 10 10 0 0 1 20 10 A 10 10 0 0 1 30 20');
  assert.equal(projectConnector(['c', 'b'], positions, 20, 20), 'M 30 20 A 10 10 0 0 0 20 10');
});
