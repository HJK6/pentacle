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
  assert.deepEqual(innerBox(0, 0, 'K9'), [-23, -23, 23, 53]);
  assert.deepEqual(outerBox(0, 0, 'K9'), [-20, -20, 20, 36]);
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
test('swing: a place that does not move is drawn exactly where it stands at every point', () => {
  const a = {x: 171.85965761093115, y: 44.32854596403871};
  for (let i = 0; i <= 15; i++) assert.deepEqual(mapSwing(a, {...a}, i / 15), a);
});
test('swing: every intermediate point stays between endpoint radii', () => {
  const a = {x: 100, y: 0}, b = {x: 0, y: 150};
  for (let i = 0; i <= 100; i++) { const p = mapSwing(a, b, i / 100), r = Math.hypot(p.x, p.y); assert.ok(r >= 100 - 1e-9 && r <= 150 + 1e-9); }
});

const clock = (p: {x:number;y:number}) => (Math.atan2(p.x,-p.y)*180/Math.PI+360)%360;
const turned = (a: number, b: number) => ((b-a+540)%360)-180;
/** Two busy entries, one a project, and ten quiet ones, one a project, with names of everyday lengths. */
const fleet = () => {
  const titled = (id:string, title:string, cls:'working'|'idle'|'paused', i:number, project?:string) => { const l = lane(id, cls, new Date(Date.UTC(2026,0,30-i)).toISOString(), false, project); l.lane.title = title; return l; };
  const projects: WorkProject[] = [{project_id:'lanterns',title:'Lanterns',icon:'eye',version:1,lanes:['lant','lwax']},{project_id:'k7',title:'K7',icon:'shield',version:1,lanes:['yak','quill']}];
  return readableLaneEntries({projects}, [titled('tow','Lighthouse tidepools','working',0), titled('lant','Lanterns','working',1,'lanterns'), titled('lwax','Lanterns candle','paused',2,'lanterns'),
    titled('ferns','Ferns and hedgerow','idle',3), titled('kite','Maple Watercolour festivals','idle',4), titled('ox','Ox painting','idle',5), titled('owl','Pebble towers','idle',6), titled('heron','Gulls','idle',7),
    titled('fox','Starling observatory','idle',8), titled('elk','Maple Elm','idle',9), titled('moth','Driftwood','idle',10), titled('wren','Snowdrop','idle',11), titled('yak','Butterscotch meadow','idle',12,'k7'), titled('quill','Marshlands','idle',13,'k7')]);
};
const outerIds = (at: Record<string,{ring:string}>) => Object.keys(at).filter(id => at[id].ring === 'out');
test('states: a project that opens on the inner circle leaves every outer place where it stood', () => {
  const s = lanesMapStates(fleet(), 440), closed = s.at[''], open = s.at.lanterns;
  assert.equal(closed.lanterns.ring, 'in');
  assert.deepEqual(outerIds(open).sort(), outerIds(closed).sort());
  for (const id of outerIds(closed)) assert.deepEqual({x:open[id].x,y:open[id].y}, {x:closed[id].x,y:closed[id].y}, id);
});
test('states: with no projects every place is measured from the hub, as with projects', () => {
  const entries = readableLaneEntries({projects: []}, [lane('x', 'working'), lane('z', 'moving'), lane('y', 'idle')]);
  for (const [name, list] of [['one circle', entries.slice(0, 2)], ['two circles', entries]] as const) {
    const s = lanesMapStates(list, 390), plan = s.plans[''];
    plan.inner.forEach((p, i) => assert.deepEqual({x: s.at[''][list[i].id].x + plan.cx, y: s.at[''][list[i].id].y + plan.cy}, p, name));
    for (const o of plan.outer ?? []) if (o.kind === 'lane') assert.deepEqual({x: s.at[''][o.id].x + plan.cx, y: s.at[''][o.id].y + plan.cy}, {x: o.x, y: o.y}, name);
  }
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
/* The frozen reference still decides the closed map. An open project now follows the rules tested above, so the reference is asked
   for its closed plan alone, searched from the radius the map settled on. */
const closedPlaces = (plan: {inner:{x:number;y:number}[];outer?:{x:number;y:number}[];radius:number;outerRadius:number;size:number}, cx = 0, cy = 0) => {
  const from = (p: {x:number;y:number}) => ({x:Math.round((p.x-cx)*1e6)/1e6+0,y:Math.round((p.y-cy)*1e6)/1e6+0});
  return {radius:plan.radius,outerRadius:plan.outerRadius,size:plan.size,inner:plan.inner.map(from),outer:(plan.outer ?? []).map(from)};
};
type ReferencePlace = {x:number;y:number;node?:{id:string};chip?:{tone:string;ids:string[]}};
const equalsClosedReference = (entries: ReturnType<typeof readableLaneEntries>, closedMapPlan: (entries: never, width: number, minRadius: number) => {inner:ReferencePlace[];outer:ReferencePlace[];radius:number;outerRadius:number;size:number}) => {
  const result = lanesMapStates(entries, 440), plan = result.plans[''], reference = closedMapPlan(entries as never, 440, plan.outerRadius);
  assert.deepEqual(closedPlaces(plan, plan.cx, plan.cy), closedPlaces(reference));
  assert.deepEqual(plan.outer.map(o => o.kind === 'lane' ? o.id : [o.tone, o.ids]), reference.outer.map(o => o.node ? o.node.id : [o.chip!.tone, o.chip!.ids]));
};
test('large fixture: closed placement remains stable when its search is optimized', async () => {
  const {closedMapPlan}=await import('./support/lanesMapExhaustive');
  const projects:WorkProject[]=Array.from({length:6},(_,i)=>({project_id:`p${i}`,title:`Project ${i}`,icon:'eye',version:1,lanes:Array.from({length:5},(_,j)=>`l${i*5+j}`)}));
  const lanes=Array.from({length:70},(_,i)=>lane(`l${i}`,i<30?'working':'idle',null,false,i<30?`p${Math.floor(i/5)}`:undefined));
  for(const l of lanes) l.lane.title=`Lane ${l.lane.lane_id.slice(1)}`;
  equalsClosedReference(readableLaneEntries({projects},lanes), closedMapPlan as never);
});

test('optimized closed states equal the exhaustive reference across named, roadmap, project and large fixtures', async () => {
  const {lanesMapStates: exhaustive, closedMapPlan} = await import('./support/lanesMapExhaustive');
  const make = (id:string, cls:'working'|'moving'|'idle'|'paused', i:number, project?:string) => lane(id,cls,new Date(Date.UTC(2026,0,1+i)).toISOString(), i===3, project);
  const named = ['Fernwood','Harbor','Lighthouse','Orchards','Inn','Observatory','Workshop','Riverside','K9','Mills','Cottages'].map((title,i)=>{const l=make(title,i===1||i===2?'moving':'paused',i);l.lane.title=title;return l;});
  const roadmap = Array.from({length:20},(_,i)=>make(`road${i}`,i===0?'working':i<7?'moving':i<10?'idle':'paused',i));
  const projects:WorkProject[]=[{project_id:'p',title:'Fernwood',icon:'pentacle',version:1,lanes:['Fernwood','Harbor']},{project_id:'j',title:'K9',icon:'shield',version:1,lanes:['K9','Inactive']}];
  const two = [...named.map(l=>({...l,lane:{...l.lane,project_id:['Fernwood','Harbor'].includes(l.lane.lane_id)?'p':l.lane.lane_id==='K9'?'j':undefined}})),make('Inactive','paused',14,'j')];
  const six:WorkProject[]=Array.from({length:6},(_,i)=>({project_id:`p${i}`,title:`Project ${i}`,icon:'eye',version:1,lanes:Array.from({length:5},(_,j)=>`l${i*5+j}`)}));
  const large=Array.from({length:70},(_,i)=>make(`l${i}`,i<30?'working':'idle',i,i<30?`p${Math.floor(i/5)}`:undefined));
  const cases: [{projects:WorkProject[]}, typeof named][] = [[{projects:[]},named],[{projects:[]},roadmap],[{projects},two],[{projects:six},large]];
  for(const [inventory,items] of cases) {
    const entries=readableLaneEntries(inventory,items);
    if (inventory.projects.length) equalsClosedReference(entries, closedMapPlan as never); else assert.deepEqual(lanesMapStates(entries,440).plans,exhaustive(entries,440).plans);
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

/* Rings hold still (spec_pentacle__web_lanes_graph_cleanup_2026_12, Target State rules 1 to 6). Every fleet here is synthetic. */
type Cls = 'working' | 'moving' | 'idle' | 'paused';
type Laned = { id: string; title: string; cls: Cls; question?: boolean };
/** Solo lanes and projects, newest first in the order given. */
const fleetOf = (solos: Laned[], projects: { id: string; title: string; lanes: Laned[] }[] = []) => {
  const all = [...projects.flatMap(p => p.lanes.map(l => ({ ...l, project: p.id }))), ...solos.map(l => ({ ...l, project: undefined as string | undefined }))];
  const lanes = all.map((l, i) => { const v = lane(l.id, l.cls, new Date(Date.UTC(2026, 11, 20, 12) - i * 3600e3).toISOString(), !!l.question, l.project); v.lane.title = l.title; return v; });
  return readableLaneEntries({ projects: projects.map(p => ({ project_id: p.id, title: p.title, icon: 'eye', version: 1, lanes: p.lanes.map(l => l.id) })) }, lanes);
};
const WORDS = ['Garden', 'Trading desk', 'Phone build', 'Web release', 'Meadow', 'Design library', 'Riverbend', 'Customer records', 'Music', 'Print farm', 'Voice', 'Docs', 'Kites', 'Lamplight', 'Snowfall', 'Billing'];
const solo = (id: string, cls: Cls, i: number, title = WORDS[i % WORDS.length]) => ({ id, title, cls });
const quietSolos = (n: number, from = 0) => Array.from({ length: n }, (_, i) => solo(`q${from + i}`, i % 2 ? 'paused' : 'idle', from + i));
const RING_FLEETS: [string, ReturnType<typeof fleetOf>][] = [
  ['two inner projects', fleetOf([solo('w0', 'working', 0), ...quietSolos(9)], [
    { id: 'pa', title: 'Atlas', lanes: [solo('a0', 'working', 1, 'Atlas web'), solo('a1', 'idle', 2, 'Atlas phone')] },
    { id: 'pb', title: 'Beacon', lanes: [solo('b0', 'moving', 3, 'Beacon relay'), solo('b1', 'paused', 4, 'Beacon docs')] }])],
  ['an outer project', fleetOf([solo('w0', 'working', 0), ...quietSolos(6)], [{ id: 'po', title: 'Orchard', lanes: [solo('o0', 'idle', 5, 'Orchard north'), solo('o1', 'idle', 6, 'Orchard south'), solo('o2', 'paused', 7, 'Orchard press')] }])],
  ['two outer projects', fleetOf([solo('w0', 'working', 0), solo('w1', 'moving', 1), ...quietSolos(5)], [
    { id: 'pq', title: 'Quarry', lanes: [solo('k0', 'idle', 2, 'Quarry east'), solo('k1', 'idle', 3, 'Quarry west')] },
    { id: 'pr', title: 'Relay', lanes: [solo('r0', 'paused', 4, 'Relay one'), solo('r1', 'idle', 5, 'Relay two'), solo('r2', 'idle', 6, 'Relay three')] }])],
  ['two inner and two outer projects', fleetOf([...quietSolos(6)], [
    { id: 'pa', title: 'Atlas', lanes: [solo('a0', 'working', 1, 'Atlas web'), solo('a1', 'idle', 2, 'Atlas phone')] },
    { id: 'pb', title: 'Beacon', lanes: [solo('b0', 'moving', 3, 'Beacon relay'), solo('b1', 'paused', 4, 'Beacon docs')] },
    { id: 'pq', title: 'Quarry', lanes: [solo('k0', 'idle', 5, 'Quarry east'), solo('k1', 'idle', 6, 'Quarry west')] },
    { id: 'pr', title: 'Relay', lanes: [solo('r0', 'paused', 7, 'Relay one'), solo('r1', 'idle', 8, 'Relay two')] }])],
  ['a crowded outer circle', fleetOf([solo('w0', 'working', 0), solo('w1', 'moving', 1), solo('w2', 'working', 2), ...quietSolos(25)], [{ id: 'po', title: 'Orchard', lanes: [solo('o0', 'idle', 5, 'Orchard north'), solo('o1', 'idle', 6, 'Orchard south')] }])],
  ['six busy entries with a four-lane project and no quiet lane', fleetOf([0, 1, 2, 3, 4].map(i => solo(`w${i}`, 'working', i)), [
    { id: 'pa', title: 'Atlas', lanes: [solo('a0', 'working', 1, 'Atlas web'), solo('a1', 'idle', 2, 'Atlas phone'), solo('a2', 'moving', 3, 'Atlas desk'), solo('a3', 'paused', 4, 'Atlas docs')] }])],
  ['seven busy entries with an inner project', fleetOf([...[0, 1, 2, 3, 4, 5].map(i => solo(`w${i}`, i % 2 ? 'moving' : 'working', i)), ...quietSolos(4)], [
    { id: 'pa', title: 'Atlas', lanes: [solo('a0', 'working', 1, 'Atlas web'), solo('a1', 'idle', 2, 'Atlas phone')] }])],
  ['the large fleet', readableLaneEntries({ projects: Array.from({ length: 6 }, (_, i) => ({ project_id: `p${i}`, title: `Project ${i}`, icon: 'eye', version: 1, lanes: Array.from({ length: 5 }, (_, j) => `l${i * 5 + j}`) })) },
    Array.from({ length: 70 }, (_, i) => { const l = lane(`l${i}`, i < 30 ? 'working' : 'idle', new Date(Date.UTC(2026, 0, 1 + i)).toISOString(), false, i < 30 ? `p${Math.floor(i / 5)}` : undefined); l.lane.title = `Lane ${i}`; return l; }))],
  ['an outer project with one shown lane', fleetOf([solo('w0', 'working', 0), ...quietSolos(5)], [{ id: 'po', title: 'Orchard', lanes: [solo('o0', 'idle', 5, 'Orchard north')] }])],
  ['long titles', fleetOf([solo('w0', 'working', 0, 'Implementation documentation and release notes'), ...quietSolos(6).map(l => ({ ...l, title: `${l.title} with a much longer working title` }))], [
    { id: 'pa', title: 'Atlas of the northern territories', lanes: [solo('a0', 'working', 1, 'Atlas web application rebuild'), solo('a1', 'idle', 2, 'Atlas phone application')] },
    { id: 'po', title: 'Orchard cooperative planning', lanes: [solo('o0', 'idle', 5, 'Orchard north field survey'), solo('o1', 'idle', 6, 'Orchard south field survey')] }])],
];
const RING_WIDTHS = [375, 390, 393, 402, 430, 440];
/** From this width up an open inner project hides, fades or moves nothing on the outer ring. */
const OUTER_STAYS = 440;
/** A seeded set of random fleets. */
const randomFleets = (count: number, seed = 20261223) => {
  let x = seed;
  const next = () => (x = (x * 1103515245 + 12345) % 2147483648) / 2147483648, pick = <T>(xs: readonly T[]) => xs[Math.floor(next() * xs.length)];
  const classes: Cls[] = ['working', 'moving', 'idle', 'paused', 'idle', 'paused'];
  return Array.from({ length: count }, (_, f) => {
    let id = 0;
    const one = (): Laned => ({ id: `r${id++}`, title: `${pick(WORDS)}${next() < 0.3 ? ` ${pick(WORDS).toLowerCase()}` : ''}`, cls: pick(classes), question: next() < 0.1 });
    const projects = Array.from({ length: Math.floor(next() * 4) }, (_, i) => ({ id: `rp${i}`, title: pick(WORDS), lanes: Array.from({ length: 1 + Math.floor(next() * 4) }, one) }));
    return [`random fleet ${f}`, fleetOf(Array.from({ length: Math.floor(next() * 24) }, one), projects), pick(RING_WIDTHS)] as const;
  });
};

const near = (a: readonly number[], b: readonly number[], gap: number) => a[0] < b[2] + gap - 1e-6 && b[0] < a[2] + gap - 1e-6 && a[1] < b[3] + gap - 1e-6 && b[1] < a[3] + gap - 1e-6;
const placeId = (o: { kind: string; id?: string; tone?: string }) => o.kind === 'lane' ? o.id! : `+${o.tone}`;
const ringIds = (at: Record<string, { ring: string }>, ring: string) => Object.keys(at).filter(id => at[id].ring === ring);
const memberIds = (entries: ReturnType<typeof readableLaneEntries>, key: string) => entries.find(e => e.id === key)?.lanes.map(l => l.lane.lane_id) ?? [];
/** Rules 1, 2, 3 and 6 for one fleet at one width; returns the states for further checks. */
const ringRules = (entries: ReturnType<typeof readableLaneEntries>, width: number, label: string) => {
  const s = lanesMapStates(entries, width), closed = s.plans[''], C = s.at[''];
  // The stepped-back list is checked after the places, so a plan without one fails on where things stand first.
  for (const [key, plan] of Object.entries(s.plans)) {
    const at = s.at[key], back = s.back?.[key] ?? [], ring = key ? C[key].ring : '', members = memberIds(entries, key), tag = `${label} ${width} ${key || 'closed'}`;
    // Rule 2 and 6: one hub, one height and one outer circle in every state.
    assert.deepEqual([plan.cx, plan.cy, plan.hub, plan.size, plan.height, plan.outerRadius], [closed.cx, closed.cy, closed.hub, closed.size, closed.height, closed.outerRadius], `${tag}: hub, height and radii`);
    // Rule 1: nothing changes ring, and each ring holds what the closed map has on it, the project replaced by its lanes.
    for (const id of Object.keys(at)) if (C[id]) assert.equal(at[id].ring, C[id].ring, `${tag}: ${id} keeps its ring`);
    for (const id of members) if (at[id]) assert.equal(at[id].ring, ring, `${tag}: member ${id} stands on its project's ring`);
    const closedInner = ringIds(C, 'in'), swap = (ids: string[]) => ids.flatMap(id => id === key ? members : [id]);
    const kept = ring === 'in' ? new Set([...members, ...closedInner.filter(id => id !== key)].slice(0, 8)) : null;
    const wantInner = ring === 'in' ? swap(closedInner).filter(id => kept!.has(id)) : closedInner;
    assert.deepEqual(ringIds(at, 'in'), wantInner, `${tag}: inner ring`);
    const leftOut = ring === 'in' ? swap(closedInner).filter(id => !kept!.has(id)) : [];
    if (ring === 'in') {
      // Rule 2: the outer circle is the closed map's, place for place.
      assert.deepEqual(plan.outer, closed.outer, `${tag}: outer places`);
      for (const id of ringIds(C, 'out')) assert.deepEqual([at[id].x, at[id].y], [C[id].x, C[id].y], `${tag}: ${id} stands still`);
    }
    if (ring === 'out') {
      assert.deepEqual([plan.radius, plan.inner, plan.innerBoxes], [closed.radius, closed.inner, closed.innerBoxes], `${tag}: inner places`);
      for (const id of closedInner) assert.deepEqual([at[id].x, at[id].y], [C[id].x, C[id].y], `${tag}: ${id} stands still`);
      const outerOf = (p: typeof plan) => p.outer.flatMap(o => o.kind === 'lane' ? [o.id] : o.ids);
      assert.deepEqual(outerOf(plan).sort(), swap(outerOf(closed)).sort(), `${tag}: outer circle holds the closed map's lanes`);
    }
    // Accounting: every lane and entry is shown, counted in a +N, stepped back or left out by the cap, exactly once.
    const chips = plan.outer.flatMap(o => o.kind === 'more' && !back.includes(placeId(o)) ? o.ids : []);
    const steppedChips = plan.outer.flatMap(o => o.kind === 'more' && back.includes(placeId(o)) ? o.ids : []);
    const shown = Object.keys(at).filter(id => !back.includes(id)), stepped = back.filter(id => !id.startsWith('+'));
    const universe = entries.flatMap(e => e.id === key ? members : [e.id]);
    assert.deepEqual([...shown, ...chips, ...stepped, ...steppedChips, ...leftOut].sort(), [...universe].sort(), `${tag}: every lane once`);
    // No shown outer place touches the edge, an inner name (3 here, 5 where the circle was searched) or another shown one.
    // From OUTER_STAYS wide an open inner project keeps every outer place, also those whose box comes within 3 of an inner box
    // (the drawn rings and names do not meet there); only for those the gap to the inner names is not claimed.
    const visible = plan.outer.filter(o => !back.includes(placeId(o))), gap = ring === 'in' ? 3 : 5;
    const stays = (o: typeof plan.outer[number]) => ring === 'in' && width >= OUTER_STAYS && (plan.innerBoxes ?? []).some(b => near(o.box, b, 3));
    visible.forEach((o, i) => {
      assert.ok(o.box[0] >= 3 - 1e-6 && o.box[2] <= width - 3 + 1e-6, `${tag}: edge`);
      assert.ok(Math.abs(Math.hypot(o.x - plan.cx, o.y - plan.cy) - plan.outerRadius) < 1e-6, `${tag}: on the circle`);
      if (!stays(o)) for (const b of plan.innerBoxes ?? []) assert.ok(!near(o.box, b, gap), `${tag}: ${placeId(o)} clear of the inner names`);
      for (const other of visible.slice(i + 1)) assert.ok(!near(o.box, other.box, 3), `${tag}: ${placeId(o)} clear of ${placeId(other)}`);
    });
  }
  // Rule 3: under OUTER_STAYS wide each state's stepped-back list is exactly the closed outer places within 3 of an inner box of
  // that state; from OUTER_STAYS wide nothing steps back.
  for (const [key, plan] of Object.entries(s.plans)) {
    const want = key && width < OUTER_STAYS && C[key].ring === 'in' ? closed.outer.filter(o => plan.innerBoxes!.some(b => near(o.box, b, 3))).map(placeId) : [];
    assert.ok(s.back, `${label}: the plan names stepped-back places`);
    assert.deepEqual([...s.back[key]].sort(), want.sort(), `${label} ${width} ${key || 'closed'}: stepped back`);
  }
  return s;
};
/** Rule 5 in every fleet: an opened outer project's shown lanes stand together in dot order, its line ends at them, its name is clear. */
const outerProjectRules = (entries: ReturnType<typeof readableLaneEntries>, s: ReturnType<typeof lanesMapStates>, width: number, label: string) => {
  for (const key of Object.keys(s.plans).filter(k => k && s.at[''][k].ring === 'out')) {
    const plan = s.plans[key], at = s.at[key], tag = `${label} ${width} ${key}`;
    const shown = s.dots[key].filter(id => at[id]), round = plan.outer.map(o => ({ id: placeId(o), deg: clock({ x: o.x - plan.cx, y: o.y - plan.cy }) })).sort((a, b) => a.deg - b.deg).map(o => o.id);
    const first = round.indexOf(shown[0]), run = [...round.slice(first), ...round.slice(0, first)].slice(0, shown.length);
    assert.deepEqual(run, shown, `${tag}: lanes stand together in dot order`);
    if (shown.length > 1) for (let i = 1; i < shown.length; i++) assert.ok(turned(clock(at[shown[i - 1]]), clock(at[shown[i]])) > 0, `${tag}: clockwise`);
    const line = projectConnector(s.dots[key], new Map(shown.map(id => [id, at[id]])), 0, 0);
    if (shown.length < 2) assert.equal(line, null, `${tag}: one lane has no line`);
    else {
      const ends = line!.match(/-?[\d.e+-]+ -?[\d.e+-]+(?= A|$)/g)!, last = line!.trim().split(' ').slice(-2).map(Number);
      assert.deepEqual(ends[0].split(' ').map(Number), [at[shown[0]].x, at[shown[0]].y], `${tag}: the line starts at the first lane`);
      assert.deepEqual(last, [at[shown[shown.length - 1]].x, at[shown[shown.length - 1]].y], `${tag}: the line ends at the last lane`);
    }
    const name = s.names[key];
    if (name) {
      const w = 14 + 6.9 * name.title.length, box = [name.x - w / 2, name.y - 7, name.x + w / 2, name.y + 7];
      assert.ok(box[0] > 4 - width / 2 && box[2] < width / 2 - 4, `${tag}: name inside the map`);
      assert.ok(plan.cy + box[1] >= 0 && plan.cy + box[3] <= plan.height, `${tag}: name inside the height`);
      const boxes = [...(plan.innerBoxes ?? []), ...plan.outer.map(o => o.box)].map(b => [b[0] - plan.cx, b[1] - plan.cy, b[2] - plan.cx, b[3] - plan.cy]);
      for (const b of boxes) assert.ok(!near(box, b, 1), `${tag}: name clear`);
    }
  }
};
test('rings: membership, stillness and stepping back hold for every committed fleet at every width', () => {
  for (const [label, entries] of RING_FLEETS) for (const width of RING_WIDTHS) outerProjectRules(entries, ringRules(entries, width, label), width, label);
});
test('rings: at 440 opening any inner project of a committed fleet steps nothing back and leaves every outer place and +N where the closed map has it; at 439 the stepping back is as before', () => {
  let steppedAt439 = 0, chipWithInner = 0;
  for (const [label, entries] of RING_FLEETS) {
    const wide = lanesMapStates(entries, 440), closed = wide.plans[''];
    for (const key of Object.keys(wide.plans).filter(k => k && wide.at[''][k].ring === 'in')) {
      if (closed.outer.some(o => o.kind === 'more')) chipWithInner += 1;
      assert.deepEqual(wide.back[key], [], `${label} 440 ${key}: nothing steps back`);
      assert.deepEqual(wide.plans[key].outer.map(o => [placeId(o), o.x, o.y]), closed.outer.map(o => [placeId(o), o.x, o.y]), `${label} 440 ${key}: the outer ring as closed`);
      for (const id of ringIds(wide.at[''], 'out')) assert.deepEqual([wide.at[key][id].x, wide.at[key][id].y], [wide.at[''][id].x, wide.at[''][id].y], `${label} 440 ${key}: ${id} stays`);
    }
    const narrow = lanesMapStates(entries, 439), shut = narrow.plans[''];
    for (const [key, plan] of Object.entries(narrow.plans)) {
      const want = key && narrow.at[''][key].ring === 'in' ? shut.outer.filter(o => plan.innerBoxes!.some(b => near(o.box, b, 3))).map(placeId) : [];
      assert.deepEqual([...narrow.back[key]].sort(), want.sort(), `${label} 439 ${key || 'closed'}: stepped back as before`);
      steppedAt439 += want.length;
    }
  }
  assert.ok(steppedAt439 > 0, 'at 439 some outer place still steps back');
  assert.ok(chipWithInner > 0, 'at 440 some fleet has a +N on the outer ring while an inner project is open');
});
test('rings: membership, stillness and stepping back hold for seeded random fleets', () => {
  for (const [label, entries, width] of randomFleets(60)) outerProjectRules(entries, ringRules(entries, width, label), width, label);
});
test('rings: opening one inner project and then the other leaves every outer place where it stood', () => {
  const entries = RING_FLEETS[0][1];
  for (const width of RING_WIDTHS) {
    const s = lanesMapStates(entries, width);
    assert.equal(s.at[''].pa.ring, 'in'); assert.equal(s.at[''].pb.ring, 'in');
    for (const id of ringIds(s.at[''], 'out')) for (const key of ['pa', 'pb']) assert.deepEqual([s.at[key][id].x, s.at[key][id].y], [s.at[''][id].x, s.at[''][id].y], `${width} ${key} ${id}`);
  }
});
test('rings: an inner project that would make nine leaves the excess out while open, its own lanes first', () => {
  const entries = RING_FLEETS[5][1], s = lanesMapStates(entries, 390);
  assert.equal(s.plans[''].outerRadius, 0);
  assert.equal(ringIds(s.at.pa, 'in').length, 8);
  assert.equal(ringIds(s.at.pa, 'in').filter(id => id.startsWith('w')).length, 4, 'one other entry is left out');
  for (const id of ['a0', 'a1', 'a2', 'a3']) assert.ok(s.at.pa[id], id);
  assert.equal(ringIds(s.at.pa, 'out').length, 0);
});
test('rings: with seven busy entries an opened inner project pulls no outer lane inside', () => {
  const entries = RING_FLEETS[6][1], s = lanesMapStates(entries, 440), out = ringIds(s.at[''], 'out');
  assert.equal(s.at[''].pa.ring, 'in');
  assert.ok(out.some(id => entries.find(e => e.id === id)?.cls === 'moving' || entries.find(e => e.id === id)?.cls === 'working'), 'a busy lane stands outside');
  for (const id of out) assert.equal(s.at.pa[id].ring, 'out', id);
});
test('rings: an outer project on a roomy map opens centred where it stood, its lanes as close as their names allow', () => {
  for (const [label, entries] of [RING_FLEETS[1], RING_FLEETS[2]]) for (const width of [430, 440]) {
    const s = lanesMapStates(entries, width);
    for (const key of Object.keys(s.plans).filter(k => k && s.at[''][k].ring === 'out')) {
      const at = s.at[key], ids = s.dots[key], anchor = clock(s.at[''][key]), r = s.plans[key].outerRadius, tag = `${label} ${width} ${key}`;
      assert.ok(ids.every(id => at[id]), `${tag}: every lane shown`);
      const degs = ids.map(id => clock(at[id])), centre = degs[0] + turned(degs[0], degs[degs.length - 1]) / 2;
      assert.ok(Math.abs(turned(anchor, centre)) <= 2 + 1e-6, `${tag}: centred within one step`);
      const boxAt = (id: string, deg: number) => { const t = deg * Math.PI / 180; return outerBox(r * Math.sin(t), -r * Math.cos(t), at[id].node.title); };
      for (let i = 1; i < ids.length; i++) {
        const step = turned(degs[i - 1], degs[i]);
        assert.ok(!near(boxAt(ids[i - 1], degs[i - 1]), boxAt(ids[i], degs[i]), 8), `${tag}: ${ids[i]} 8 clear`);
        // One step tighter and centred again, the lanes before this one turn half a step on and the rest half a step back.
        assert.ok(step <= 2 + 1e-6 || near(boxAt(ids[i - 1], degs[i - 1] + 1), boxAt(ids[i], degs[i] - 1), 8), `${tag}: ${ids[i]} no further than one step past 8`);
      }
    }
  }
  // A short name on the line of a roomy map stands on the circle between its two middle lanes.
  for (const width of [430, 440]) {
    const s = lanesMapStates(RING_FLEETS[1][1], width), name = s.names.po, mid = s.at.po.o1;
    assert.ok(name, `${width}: the name has a place`);
    assert.ok(Math.abs(Math.hypot(name!.x, name!.y) - s.plans.po.outerRadius) < 1e-6 || Math.abs(turned(clock(mid), clock(name!))) < 30, `${width}: on the line by the middle lanes`);
  }
});
/** Pairs of an opened outer project's shown lanes whose name boxes, on the circle, come closer than 8. */
const crowdedMembers = (entries: ReturnType<typeof readableLaneEntries>, width: number) => {
  const s = lanesMapStates(entries, width), found: string[] = [];
  for (const key of Object.keys(s.plans).filter(k => k && s.at[''][k].ring === 'out')) {
    const at = s.at[key], ids = memberIds(entries, key).filter(id => at[id]), box = (id: string) => outerBox(at[id].x, at[id].y, at[id].node.title);
    ids.forEach((a, i) => ids.slice(i + 1).forEach(b => { if (near(box(a), box(b), 8)) found.push(`${key} ${a} ${b}`); }));
  }
  return found;
};
test('rings: two lanes of an outer project opened at 440 stand 8 clear where they are centred, as tight as steps of 2 allow', () => {
  // Relay on the map with two inner and two outer projects: measured off-centre, then centred, its lanes stood 7.6 apart.
  const entries = RING_FLEETS[3][1], s = lanesMapStates(entries, 440), at = s.at.pr, r = s.plans.pr.outerRadius;
  assert.equal(s.at[''].pr.ring, 'out');
  assert.deepEqual(crowdedMembers(entries, 440), []);
  const degs = ['r0', 'r1'].map(id => clock(at[id])), boxAt = (id: string, deg: number) => { const t = deg * Math.PI / 180; return outerBox(r * Math.sin(t), -r * Math.cos(t), at[id].node.title); };
  assert.ok(!near(boxAt('r0', degs[0]), boxAt('r1', degs[1]), 8), 'Relay one and Relay two 8 clear');
  const centre = degs[0] + turned(degs[0], degs[1]) / 2, gap = turned(degs[0], degs[1]);
  assert.ok(near(boxAt('r0', centre - gap / 2 + 1), boxAt('r1', centre + gap / 2 - 1), 8), 'one step tighter, centred, they would be closer than 8');
});
test('rings: no two lanes of an opened outer project stand closer than 8, on every committed fleet at every width and on random fleets', () => {
  for (const [label, entries] of RING_FLEETS) for (const width of RING_WIDTHS) assert.deepEqual(crowdedMembers(entries, width), [], `${label} ${width}`);
  for (const [label, entries, width] of randomFleets(60)) assert.deepEqual(crowdedMembers(entries, width), [], `${label} ${width}`);
});
test('rings: a single shown lane of an outer project has its name beside it', () => {
  const entries = RING_FLEETS[8][1];
  for (const width of [402, 430, 440]) {
    const s = lanesMapStates(entries, width), lone = s.at.po.o0, name = s.names.po;
    assert.ok(name, `${width}: the name has a place`);
    assert.ok(Math.abs(turned(clock(lone), clock(name!))) <= 60 + 1e-6, `${width}: beside the lane`);
  }
});
test('rings: a fleet with no projects returns places relative to the hub and steps nothing back', () => {
  const entries = fleetOf([solo('w0', 'working', 0), solo('w1', 'moving', 1), ...quietSolos(6)]);
  for (const width of RING_WIDTHS) {
    const s = lanesMapStates(entries, width), plan = s.plans[''];
    for (const o of plan.outer ?? []) if (o.kind === 'lane') assert.deepEqual([s.at[''][o.id].x + plan.cx, s.at[''][o.id].y + plan.cy], [o.x, o.y]);
    assert.deepEqual(s.back, { '': [] });
  }
});
test('rings: a single lane\'s name stands no further than its neighbours, so with the only clear place beyond one it is left out', () => {
  const rows: Laned[] = [solo('w0', 'working', 0), solo('q0', 'idle', 1), solo('q1', 'paused', 2), { id: 'o0', title: 'Orchard north', cls: 'idle' }, ...quietSolos(10, 2).map((l, i) => ({ ...l, id: `q${i + 2}`, title: WORDS[(i + 3) % WORDS.length] }))];
  const lanes = rows.map((r, i) => { const l = lane(r.id, r.cls, new Date(Date.UTC(2026, 11, 20, 12) - i * 3600e3).toISOString(), false, r.id === 'o0' ? 'po' : undefined); l.lane.title = r.title; return l; });
  const title = 'Orchard cooperative society', s = lanesMapStates(readableLaneEntries({ projects: [{ project_id: 'po', title, icon: 'eye', version: 1, lanes: ['o0'] }] }, lanes), 440);
  const plan = s.plans.po, lone = s.at.po.o0, r = Math.hypot(lone.x, lone.y), w = 14 + 6.9 * title.length;
  const boxes = [...plan.innerBoxes!, ...plan.outer.map(o => o.box)].map(b => [b[0] - plan.cx, b[1] - plan.cy, b[2] - plan.cx, b[3] - plan.cy]);
  const offs = plan.outer.map(o => (clock({ x: o.x - plan.cx, y: o.y - plan.cy }) - clock(lone) + 360) % 360).filter(d => d > 1e-9);
  const limit = { 1: Math.min(...offs), [-1]: Math.min(...offs.map(d => 360 - d)) } as Record<number, number>;
  // The nearest clear place for the name, ignoring the neighbours: it lies past the neighbour on its side.
  let nearest: { k: number; side: number } | null = null;
  for (let k = 1; k <= 30 && !nearest; k++) for (const side of [1, -1]) for (const dr of [0, 18, -18, 28, -28, 38, -38, 48]) {
    const a = Math.atan2(lone.y, lone.x) + side * k * 2 * Math.PI / 180, x = (r + dr) * Math.cos(a), y = (r + dr) * Math.sin(a), box = [x - w / 2, y - 7, x + w / 2, y + 7];
    if (!nearest && box[0] > 4 - 220 && box[2] < 220 - 4 && !boxes.some(b => near(box, b, 1))) nearest = { k, side };
  }
  assert.ok(nearest, 'a clear place exists somewhere round the circle');
  assert.ok(nearest!.k * 2 >= limit[nearest!.side], `the nearest clear place, ${nearest!.k * 2} degrees away, lies at or past the neighbour ${limit[nearest!.side]} degrees away`);
  assert.equal(s.names.po, null);
});


// Line widths and vertical extents captured from this fixture in Chromium.
// At a given text size the same names wrap differently in the two fonts.
for (const font of [
  { name: 'system',
    inner: [[[63.23,27,42],[46,42,54]],[[64.95,27,42],[44.52,41,56],[46,56,68]],[[97.09,27,42],[46,42,54]],[[42.0,27,42],[63.83,41,56],[46,56,68]],[[70.78,27,42],[46,42,54]],[[60.38,27,42],[58.3,41,56],[46,56,68]],[[84.86,27,42],[46,42,54]],[[80.45,27,42],[65.33,41,56],[46,56,68]]],
    outer: [[[57.14,23,37]],[[58.72,23,37],[39.86,36,50]],[[50.27,23,37],[41.95,36,50]],[[37.55,23,37],[57.69,36,50]],[[64.11,23,37]],[[54.5,23,37],[52.58,36,50]],[[77.09,23,37]],[[73.05,23,37],[59.08,36,50]],[[46.86,23,37]],[[77.03,23,37]],[[44.25,23,37]],[[40.47,23,37]]],
    single: [[[67.33,32,48],[46,48,60]],[[111.22,32,48],[46,48,60]],[[103.8,32,48],[46,48,60]],[[107.31,32,48],[46,48,60]],[[75.45,32,48],[46,48,60]],[[121.12,32,48],[46,48,60]],[[90.61,32,48],[46,48,60]],[[150.33,32,48],[46,48,60]]],
  },
  { name: 'phone',
    inner: [[[49.0,27,43],[46,42,54]],[[80,27,43],[46,42,54]],[[74,27,43],[46,42,54]],[[75.0,27,43],[46,42,54]],[[55.0,27,43],[46,42,54]],[[85.0,27,43],[46,42,54]],[[64,27,43],[46,42,54]],[[63.0,27,43],[51.0,41,57],[46,56,68]]],
    outer: [[[43.0,23,38]],[[70,23,38]],[[65.0,23,38]],[[69.0,23,38]],[[49.0,23,38]],[[76,23,38]],[[58,23,38]],[[55.0,23,38],[44,36,51]],[[36,23,38]],[[58,23,38]],[[34,23,38]],[[31.0,23,38]]],
    single: [[[51.0,31,49],[46,48,60]],[[82,31,49],[46,48,60]],[[75.0,31,49],[46,48,60]],[[80,31,49],[46,48,60]],[[58,31,49],[46,48,60]],[[88,31,49],[46,48,60]],[[68,31,49],[46,48,60]],[[112,31,49],[46,48,60]]],
  },
 ]) test('measured names stay clear with the ' + font.name + ' font at 440', () => {
  type Box = [number, number, number, number];
  for (let n = 1; n <= 8; n++) for (let m = 0; m <= 12; m++) {
    const tag = n + '/' + m;
    const lanes = Array.from({ length: n }, (_, i) => solo('a' + i, 'working', i));
    const entries = fleetOf(quietSolos(m), [{ id: 'pa', title: 'Atlas', lanes }]);
    const initial = lanesMapStates(entries, 440);
    const boxes: Record<string, Box[]> = {};
    for (const [id, p] of Object.entries(initial.at.pa)) {
      const source = p.ring === 'out' ? font.outer : m ? font.inner : font.single;
      boxes[id] = source[Number(id.slice(1))].map(([w,t,b]) => [-w/2,t,w/2,b]);
    }
    const result = lanesMapStates(entries, 440, { project: 'pa', boxes });
    assert.deepEqual(result.plans.pa.outer, initial.plans[''].outer);
    assert.deepEqual(result.back.pa, []);
    const crossed = (s: typeof initial, heading: boolean) => {
      const captions: Box[][] = [];
      const name = s.names.pa;
      if (heading && name) captions.push([[name.x - 40, name.y - 7, name.x + 40, name.y + 7]]);
      for (const [id, p] of Object.entries(s.at.pa)) {
        if (p.hideLabel) { assert.equal(p.ring, 'out'); continue; }
        const lines = boxes[id].map(([l,t,r,b]): Box => [p.x+l,p.y+t,p.x+r,p.y+b]);
        if (captions.some(other => lines.some(a => other.some(b => near(a, b, 0))))) return true;
        captions.push(lines);
      }
      return false;
    };
    assert.equal(result.names.pa?.title, 'Atlas', tag);
    assert.ok(!crossed(result, true), tag);
    const angle = (p: {x:number;y:number}) => Math.atan2(p.y,p.x);
    const delta = angle(result.at.pa.a0) - angle(initial.at.pa.a0);
    assert.ok(Math.cos(delta) >= Math.SQRT1_2 - 1e-10, tag);
    if (!crossed(initial, false)) assert.deepEqual(result.at.pa, initial.at.pa, tag);
  }
});
