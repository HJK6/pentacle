import type { WorkLane, WorkLaneMember } from './workLanes';

/** Web-only lane and item words. The shared lanes rules do not carry these. */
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

const itemStageWords = new Map([
  ['backlog', 'Backlog'],
  ['ready_for_dev', 'Ready for dev'],
  ['analysis', 'Analysis'],
  ['in_progress', 'Ready'],
  ['needs_qa', 'Needs QA'],
  ['blocked', 'Blocked'],
  ['completed', 'Done'],
  ['done', 'Done'],
  ['deprecated', 'Deprecated'],
]);

/** The item stage word, also for a missing member, a terminal state and `done`. */
export function readableItemStage(member: WorkLaneMember | null | undefined): string | null {
  if (member?.status === 'waiting') {
    const state = member.expected_wait?.state;
    return state === 'waiting' ? 'Waiting' : state === 'due' || state === 'ended' ? 'Review due' : 'Unverified';
  }
  if (member?.lead_seat) return 'In progress';
  // readableWaiting in readableLanes; this file is required as source by the web renderer, so it stays import-free.
  if (member?.status === 'blocked' && member.expected_wait?.state === 'waiting') return 'Waiting';
  const status = member?.status || member?.terminal;
  return status ? itemStageWords.get(status) ?? null : null;
}
