/**
 * The lane fields the shared lanes rules read, and nothing else. Each app turns its own inventory into this shape in
 * local code, so the rules never import the wire types. A full wire lane is assignable to these by structure.
 */
export type LaneViewGoalState = 'in_progress' | 'not_started' | 'done';
export type LaneViewDefaultGoal = {
  state: LaneViewGoalState;
  done: number;
  total: number;
  moving?: number;
  blocked?: number;
  working?: boolean;
  left_h?: number | null;
  progress_at?: string | null;
  wait_projection_version?: number;
  waiting?: number;
  wait?: { items: number; next_check: string };
};
export type LaneViewGoal = LaneViewDefaultGoal & { goal_id: string; title: string; rank: number; pos?: number; parked_at?: string };
export type LaneViewSeat = { activity: 'working' | 'idle' | 'offline' | 'unknown' };
export type LaneViewExternal = { state: 'working' | 'queued' | 'review'; label: string };
export type LaneViewDisposition = 'open' | 'done' | 'waived' | 'tracked' | 'parked';
/** Every acceptance check of an item by result, over its whole list. The daemon reads it together with `criteria`. */
export type LaneViewChecks = { passed: number; waived: number; tracked: number; parked: number; open: number };
export type LaneViewMember = {
  spec_id: string;
  goal_id?: string | null;
  status?: string | null;
  terminal?: 'completed' | 'deprecated' | null;
  lead_seat?: object | null;
  seats?: LaneViewSeat[];
  /** Open seats on the item; absent when the daemon could not count them. */
  seats_total?: number;
  external?: LaneViewExternal[];
  open_questions?: { count: number; first_question_id?: string | null };
  status_line?: string | null;
  blocked_line?: string | null;
  next_line?: string | null;
  next_action_text?: string | null;
  expected_wait?: { state: string; until: string; reason: string } | null;
  estimate?: { median: number } | null;
  /** Passed and waived checks of `ac_total`. */
  ac_checked?: number | null;
  ac_total?: number | null;
  checks?: LaneViewChecks;
  /** Why nobody can say what the checks are; the counts are null then. */
  acceptance_error?: string | null;
  /** The listed checks: possibly fewer than `ac_total`, and absent outside a detail read. */
  criteria?: Array<{ title: string; disposition: LaneViewDisposition }>;
  estimate_first?: { p25: number; median: number; p75: number } | null;
  worked?: { elapsed_h: number | null; censored: boolean; active_h: number | null; seats: number; qa_rounds: number; as_of: string } | null;
  transitions?: Array<{ status: string; at: string }>;
  recent?: Array<{ kind: string; count?: number; waived?: number }>;
};
/** All that grouping reads: a lane's identity and its project, a project's identity and its lanes. */
export type LaneViewLaneRef = { lane_id: string; project_id?: string | null };
export type LaneViewProjectRef = { project_id: string; lanes: readonly string[] };
export type LaneViewLane = {
  lane_id: string;
  project_id?: string | null;
  title: string;
  state: string;
  activity?: string | null;
  external?: { label: string; working: number; queued: number; review: number; verified_at: string };
  parked?: object | null;
  goals?: LaneViewGoal[];
  goals_total?: number;
  default_goal?: LaneViewDefaultGoal;
  goal_classes?: string;
  /** Moving, blocked, queued, done. */
  goal_counts?: readonly [number, number, number, number];
  /** One class letter per named goal, in goal order, excluding the default goal. */
  goal_road?: string;
  /** Expected waits over the full membership; activity says whether they alone would have shown Blocked. */
  waiting?: { items: number; next_check: string; activity?: string | null };
  progress_at?: string | null;
  state_at?: string | null;
};
export type LaneViewProject = LaneViewProjectRef & { title: string; icon?: string; version?: number | null };
export type LaneViewInventory<L extends LaneViewLane = LaneViewLane, P extends LaneViewProject = LaneViewProject> = { projects?: readonly P[]; lanes: readonly L[] };
