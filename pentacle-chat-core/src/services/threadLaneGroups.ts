import type { ThreadOverview } from './threadTimeline';
import type { WorkLane } from './workLanes';

type LaneInventory = { readonly lanes: readonly Pick<WorkLane, 'lane_id' | 'title'>[] };

export interface ThreadLaneGroup {
  readonly key: string;
  readonly homeLaneId: string | null | undefined;
  readonly title?: string;
  readonly colorKey?: string;
  readonly rows: readonly ThreadOverview[];
  readonly threadIds: readonly string[];
  readonly visibleCount: number;
  readonly waitingCount: number;
}

/** Pass the decoded list in its scoped order and only current authorized inventory. */
export function groupThreadsByLane(rows: readonly ThreadOverview[], inventory?: LaneInventory): ThreadLaneGroup[] {
  const titles = new Map(inventory?.lanes.map(lane => [lane.lane_id, lane.title]));
  const groups = new Map<string, ThreadOverview[]>();
  for (const row of rows) {
    const id = row.filing?.home_lane;
    const key = id === undefined ? 'unknown' : id === null ? 'none' : `lane:${id}`;
    const members = groups.get(key);
    if (members) members.push(row);
    else groups.set(key, [row]);
  }
  return [...groups].map(([key, members]) => {
    const filing = members[0].filing;
    const homeLaneId = filing?.home_lane;
    const title = typeof homeLaneId === 'string' ? titles.get(homeLaneId) : undefined;
    return {
      key, homeLaneId,
      title: typeof title === 'string' && title.length > 0 ? title : undefined,
      colorKey: filing?.color_key,
      rows: members,
      threadIds: members.map(row => row.thread_id),
      visibleCount: members.length,
      waitingCount: members.filter(row => row.waiting === true).length,
    };
  });
}
