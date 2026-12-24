import assert from 'node:assert/strict';
import test from 'node:test';
import { laneSliceCount, laneSliceGroups, laneSliceStateLine, parseLaneSlices } from '../src/services/laneSlices';
import type { LaneSlices } from '../src/services/laneSlices';

const slice = (slice_id: string, name: string, lane_id = 'lane_orchard') => ({ lane_id, slice_id, name });
const wire = (extra: Record<string, unknown> = {}) => ({
  type: 'work_lanes.show.ok', lane: { lane_id: 'lane_orchard' }, projection: { lane_id: 'lane_orchard' },
  slices: [slice('sl-pears', 'Pears'), slice('sl-apples', 'Apples')], slice_links: { g1: 'sl-apples', g2: 'sl-pears' }, ...extra,
});
const goal = (goal_id: string | null) => ({ goal_id, title: `Goal ${goal_id}` });
const ids = (goals: Array<{ goal_id: string | null }>) => goals.map(g => g.goal_id);

test('a reply without a slices array has no slices, and nothing throws', () => {
  for (const reply of [undefined, null, 7, 'slices', [], {}, { slices: null }, { slices: {} }, wire({ slices: 'x' })]) {
    assert.equal(parseLaneSlices(reply), null);
  }
});

test('slices keep the order sent, with links from goal to slice, for a wire or a parsed reply', () => {
  const parsed = parseLaneSlices(wire())!;
  assert.deepEqual(parsed.slices, [{ slice_id: 'sl-pears', name: 'Pears' }, { slice_id: 'sl-apples', name: 'Apples' }]);
  assert.deepEqual([...parsed.links], [['g1', 'sl-apples'], ['g2', 'sl-pears']]);
  const flat = parseLaneSlices({ lane_id: 'lane_orchard', slices: [slice('sl-b', 'B'), slice('sl-a', 'A')], slice_links: {} })!;
  assert.deepEqual(flat.slices.map(s => s.slice_id), ['sl-b', 'sl-a']);
  assert.equal(flat.links.size, 0);
  assert.deepEqual(parseLaneSlices(wire({ slices: [], slice_links: undefined })), { slices: [], links: new Map() });
});

test('a bad slice or link is dropped alone', () => {
  const parsed = parseLaneSlices(wire({
    slices: [slice('sl-plums', '  Plums  '), slice('sl-figs', 'Figs', 'lane_meadow'), slice('sl-plums', 'Plums again'),
      slice('sl-empty', '   '), slice('', 'No id'), { lane_id: 'lane_orchard', slice_id: 7, name: 'Number' }, null, 'sl-x',
      { lane_id: 'lane_orchard', slice_id: 'sl-noname' }, slice('sl-cherries', 'Cherries')],
    slice_links: { g1: 'sl-plums', g2: 7, g3: '', '': 'sl-plums', g4: null, g5: 'sl-cherries', g6: 'sl-gone' },
  }))!;
  assert.deepEqual(parsed.slices, [{ slice_id: 'sl-plums', name: 'Plums' }, { slice_id: 'sl-cherries', name: 'Cherries' }]);
  assert.deepEqual([...parsed.links], [['g1', 'sl-plums'], ['g5', 'sl-cherries'], ['g6', 'sl-gone']]);
  assert.deepEqual(parseLaneSlices(wire({ slice_links: ['sl-pears'] }))!.links, new Map());
  assert.deepEqual(parseLaneSlices({ slices: [slice('sl-a', 'A')] })!.slices, [], 'a reply naming no lane keeps no slice');
});

test('groups follow the slices order, keep the goals order, leave out empty slices and put the rest in no slice', () => {
  const slices = parseLaneSlices(wire({
    slices: [slice('sl-pears', 'Pears'), slice('sl-quince', 'Quince'), slice('sl-apples', 'Apples')],
    slice_links: { g1: 'sl-apples', g2: 'sl-pears', g3: 'sl-apples', g4: 'sl-unknown', g6: 'sl-pears' },
  }));
  const goals = [goal('g1'), goal('g2'), goal('g3'), goal('g4'), goal('g5'), goal(null), goal('g6')];
  const { groups, loose } = laneSliceGroups(goals, slices, g => g.goal_id);
  assert.deepEqual(groups.map(g => [g.slice.name, ids(g.goals)]), [['Pears', ['g2', 'g6']], ['Apples', ['g1', 'g3']]]);
  assert.deepEqual(ids(loose), ['g4', 'g5', null], 'an unknown slice, no link and the default goal are in no slice');
  const out = [...groups.flatMap(g => g.goals), ...loose];
  assert.equal(out.length, goals.length);
  assert.equal(new Set(out).size, goals.length, 'every goal once');
  assert.ok(groups[0].goals[0] === goals[1], 'the caller\'s own goal objects come back');
});

test('without slices every goal is in no slice', () => {
  const goals = [goal('g1'), goal('g2')];
  for (const slices of [null, { slices: [], links: new Map([['g1', 'sl-a']]) } as LaneSlices]) {
    const { groups, loose } = laneSliceGroups(goals, slices, g => g.goal_id);
    assert.deepEqual(groups, []);
    assert.deepEqual(ids(loose), ['g1', 'g2']);
  }
});

test('a large lane comes out whole: 13, 22 and 59 goals in three slices and one in none', () => {
  const sizes = [['sl-c', 13], ['sl-a', 22], ['sl-b', 59]] as const;
  const links: Record<string, string> = {};
  const goals = sizes.flatMap(([sliceId, n]) => Array.from({ length: n }, (_, i) => { links[`${sliceId}-g${i}`] = sliceId; return goal(`${sliceId}-g${i}`); }));
  goals.splice(40, 0, goal('loose-g'));
  const slices = parseLaneSlices({ lane_id: 'lane_orchard', slices: sizes.map(([id]) => slice(id, id.toUpperCase())), slice_links: links });
  const { groups, loose } = laneSliceGroups(goals, slices, g => g.goal_id);
  assert.deepEqual(groups.map(g => [g.slice.slice_id, g.goals.length]), [['sl-c', 13], ['sl-a', 22], ['sl-b', 59]]);
  assert.deepEqual(ids(loose), ['loose-g']);
});

test('the state line counts working, in progress, blocked and waiting, in that order, non-zero parts only', () => {
  assert.equal(laneSliceStateLine(['waiting', 'blocked', 'moving', 'working', 'moving', 'working']), '2 working · 2 in progress · 1 blocked · 1 waiting');
  assert.equal(laneSliceStateLine(['moving', 'waiting', 'queued', 'done', 'parked']), '1 in progress · 1 waiting');
  assert.equal(laneSliceStateLine(['blocked']), '1 blocked');
  assert.equal(laneSliceStateLine(['queued', 'done', 'parked']), null, 'up next, finished and parked are not in the line');
  assert.equal(laneSliceStateLine([]), null);
});

test('the count names every goal, one goal in the singular', () => {
  assert.equal(laneSliceCount(1), '1 goal');
  assert.equal(laneSliceCount(13), '13 goals');
  assert.equal(laneSliceCount(0), '0 goals');
});
