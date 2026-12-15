import type { LaneViewLaneRef, LaneViewProjectRef } from '../types/laneViewTypes';

/** Group only mutually confirmed references; preserve every lane exactly once. `projects` absent reads as none. */
export function workLaneProjectGroups<L extends LaneViewLaneRef, P extends LaneViewProjectRef>(inventory: { projects?: readonly P[]; lanes: readonly L[] }): { project: P | null; lanes: L[] }[] {
  const projects = new Map((inventory.projects ?? []).map((project) => [project.project_id, project]));
  const lanes = new Map<string, L[]>();
  for (const lane of inventory.lanes) lanes.set(lane.lane_id, [...(lanes.get(lane.lane_id) ?? []), lane]);
  const emitted = new Set<string>();
  const groups: { project: P | null; lanes: L[] }[] = [];
  for (const lane of inventory.lanes) {
    const project = lane.project_id ? projects.get(lane.project_id) : undefined;
    if (!project || !project.lanes.includes(lane.lane_id)) {
      groups.push({ project: null, lanes: [lane] });
    } else if (!emitted.has(project.project_id)) {
      emitted.add(project.project_id);
      const used = new Set<string>();
      const members = project.lanes.flatMap((id) => {
        if (used.has(id)) return [];
        used.add(id);
        return (lanes.get(id) ?? []).filter((member) => member.project_id === project.project_id);
      });
      groups.push({ project, lanes: members });
    }
  }
  return groups;
}
