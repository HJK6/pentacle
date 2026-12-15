import assert from 'node:assert/strict';
import test from 'node:test';
import { workLaneProjectGroups } from '../src/services/laneProjects';
import type { LaneViewLane, LaneViewProject } from '../src/types/laneViewTypes';

const lane = (lane_id: string, project_id?: string | null): LaneViewLane => ({ lane_id, title: lane_id, state: 'active', ...(project_id === undefined ? {} : { project_id }) });
const project = (project_id: string, lanes: string[]): LaneViewProject => ({ project_id, title: project_id, lanes });
const ids = (groups: ReturnType<typeof workLaneProjectGroups>) => groups.map(g => [g.project?.project_id ?? null, g.lanes.map(l => l.lane_id)]);

test('projects absent reads as none: every lane stands alone in frame order', () => {
  assert.deepEqual(ids(workLaneProjectGroups({ lanes: [lane('a'), lane('b')] })), [[null, ['a']], [null, ['b']]]);
  assert.deepEqual(ids(workLaneProjectGroups({ projects: [], lanes: [lane('a', 'p')] })), [[null, ['a']]]);
});

test('a project sits at its first lane and lists its lanes in its stored order', () => {
  const groups = workLaneProjectGroups({ projects: [project('p', ['c', 'a'])], lanes: [lane('a', 'p'), lane('b'), lane('c', 'p')] });
  assert.deepEqual(ids(groups), [['p', ['c', 'a']], [null, ['b']]]);
});

test('only mutually confirmed references group; every lane appears exactly once', () => {
  const lanes = [lane('a', 'p'), lane('b', 'missing'), lane('c', 'p'), lane('d', null)];
  const groups = workLaneProjectGroups({ projects: [project('p', ['c'])], lanes });
  assert.deepEqual(ids(groups), [[null, ['a']], [null, ['b']], ['p', ['c']], [null, ['d']]]);
  assert.deepEqual(groups.flatMap(g => g.lanes.map(l => l.lane_id)).sort(), ['a', 'b', 'c', 'd']);
});

test('a lane listed twice by a project, or sent twice, is not dropped or doubled by the project', () => {
  const groups = workLaneProjectGroups({ projects: [project('p', ['c', 'c', 'a'])], lanes: [lane('a', 'p'), lane('c', 'p'), lane('c', 'p')] });
  assert.deepEqual(ids(groups), [['p', ['c', 'c', 'a']]]);
  assert.equal(groups[0].lanes.length, 3);
});

test('a project id with spaces or case is kept verbatim', () => {
  const groups = workLaneProjectGroups({ projects: [project(' p ', ['a'])], lanes: [lane('a', ' p ')] });
  assert.equal(groups[0].project?.project_id, ' p ');
});
