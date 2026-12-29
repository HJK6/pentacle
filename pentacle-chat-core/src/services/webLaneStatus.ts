import type { WorkLane } from './workLanes';

/** Web-only lane words. The shared lanes rules do not carry these. */
function daemonLaneWord(lane: Pick<WorkLane, 'activity' | 'external'>): string | null {
  if (lane.activity === 'waiting_on_dot') return `waiting on ${lane.external?.label ?? 'Dot'}`;
  return lane.activity === 'blocked' ? 'blocked' : null;
}

const laneLifecycleLabels = { active: 'In progress', blocked: 'Blocked', paused: 'Paused', done: 'Done' };

/** Lifecycle follows stored state; activity and questions remain separate. */
export function readableLaneRowStatus(lane: WorkLane, current = true, placedQuestion = false) {
  const lifecycle = lane.state === 'paused' && lane.parked ? 'Parked' : laneLifecycleLabels[lane.state] ?? null;
  const detail = lane.parked?.reason ?? (lane.state === 'blocked' ? lane.blocker : null);
  if (!current) return { primary: 'Connection lost', lifecycle, detail, secondaryActivity: null, lead: null, questionRoute: false };
  const word = daemonLaneWord(lane);
  const activity = lane.activity === 'working' ? 'Working now'
    : lane.activity === 'waiting_on_you' ? 'Waiting on you'
    : word ? word[0].toUpperCase() + word.slice(1) : null;
  return {
    primary: lifecycle, lifecycle, detail,
    secondaryActivity: activity && activity !== lifecycle ? activity : null,
    lead: null,
    questionRoute: lane.activity === 'waiting_on_you' || placedQuestion
      || (lane.progress?.members ?? []).some(member => (member.open_questions?.count ?? 0) > 0),
  };
}
