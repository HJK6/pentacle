import test from 'node:test';
import assert from 'node:assert/strict';
import { ChatStoreController } from '../renderer/src/chat_store_controller';

// The assistant chat's working time is its front desk's current turn. Owed
// inputs stay counted but never hold or restart the clock.
const COMPOSITE = 'fixture:assistant';
const NOW = Date.UTC(2026, 11, 18, 15, 26, 11);
const SEVEN_HOURS_AGO = new Date(NOW - 7 * 3600 * 1000).toISOString();

function session(over: Record<string, unknown> = {}) {
  return { stream_id: COMPOSITE, host: 'fixture', session_name: 'assistant', provider: 'composite',
    session_kind: 'assistant_composite', session_generation: 'composite-generation', working: false,
    ...over };
}

function activity(pending = 1) {
  return { version: 1, pending_count: pending, waiting_for_operator_count: 0,
    oldest_pending_at: pending ? SEVEN_HOURS_AGO : null, inputs: {}, has_more: false };
}

function frame(started: number | null, elapsed: number, over: Record<string, unknown> = {}) {
  return { type: 'working.state', stream_id: COMPOSITE, timestamp: new Date(NOW).toISOString(),
    tokens_input: 0, tokens_output: 0, tokens_cache_read: 0, tokens_cache_creation: 0,
    tokens_phase: started === null ? 'idle' : 'down', shell_count_started: 0, tasks: [],
    task_summary: { total: 0, done: 0, in_progress: 0, open: 0 }, elapsed_ms: elapsed,
    working_turn_started_ms: started, assistant_activity: activity(), ...over };
}

function controller(sessionOver: Record<string, unknown> = {}) {
  const store = new ChatStoreController();
  let now = NOW;
  store.setClockForTests(() => now);
  store.applyFrame({ type: 'snapshot', sessions: [session(sessionOver)], events: [] });
  return { store, at: (ms: number) => { now = ms; } };
}

const row = (store: ChatStoreController) => store.getState().sessions.find(s => s.stream_id === COMPOSITE)!;

test('an idle front desk hides the time while the owed input stays counted', () => {
  const { store } = controller({ working: true, assistant_activity: activity() });
  store.applyFrame(frame(null, 0));
  assert.equal(store.getWorkingElapsedMs(COMPOSITE, NOW), null, 'no fallback to the oldest owed input');
  assert.equal(row(store).working, false);
  assert.equal(row(store).working_turn_started_ms, null);
  assert.equal(row(store).assistant_activity?.pending_count, 1);
  assert.equal(row(store).assistant_activity?.oldest_pending_at, SEVEN_HOURS_AGO);
});

test('each front-desk turn resets the time, with or without an idle frame between', () => {
  const { store, at } = controller();
  store.applyFrame(frame(NOW - 12_000, 12_000));
  assert.equal(row(store).working, true);
  assert.equal(store.getWorkingElapsedMs(COMPOSITE, NOW + 3_000), 15_000);
  // The next turn starts with no idle observed.
  at(NOW + 4_000);
  store.applyFrame(frame(NOW + 3_000, 1_000));
  assert.equal(store.getWorkingElapsedMs(COMPOSITE, NOW + 4_000), 1_000);
  // A turn at 0 s is active, unlike idle.
  at(NOW + 4_500);
  store.applyFrame(frame(NOW + 4_500, 0));
  assert.equal(row(store).working, true);
  assert.equal(store.getWorkingElapsedMs(COMPOSITE, NOW + 4_500), 0);
  at(NOW + 6_000);
  store.applyFrame(frame(null, 0));
  assert.equal(store.getWorkingElapsedMs(COMPOSITE, NOW + 6_000), null);
  assert.equal(row(store).working, false);
});

test('the live anchor, not the device clock, times a turn once a frame arrives', () => {
  const { store, at } = controller();
  // The daemon clock runs 2 s ahead of this device; elapsed_ms carries no skew.
  at(NOW + 1_000);
  store.applyFrame(frame(NOW + 2_000 - 12_000, 12_000));
  assert.equal(store.getWorkingElapsedMs(COMPOSITE, NOW + 4_000), 15_000);
  // No heartbeat is needed while the turn runs.
  assert.equal(store.getWorkingElapsedMs(COMPOSITE, NOW + 61_000), 72_000);
});

test('a fresh tab seeded only from the cached session row shows the turn at once', () => {
  // The host cache keeps sessions but not working_states.
  const { store } = controller({ working: true, working_turn_started_ms: NOW - 9_000,
    assistant_activity: activity() });
  assert.equal(store.getState().workingStates?.[COMPOSITE], undefined);
  assert.equal(store.getWorkingElapsedMs(COMPOSITE, NOW), 9_000);
  // After a reset the same cached row seeds an idle front desk as idle.
  store.applyFrame({ type: 'snapshot', sessions: [session({ working_turn_started_ms: null,
    assistant_activity: activity() })], events: [] });
  assert.equal(store.getWorkingElapsedMs(COMPOSITE, NOW), null);
});

test('a mobile summary frame without activity still follows the turn', () => {
  const { store } = controller({ assistant_activity: activity() });
  const { assistant_activity: _omitted, ...summary } = frame(NOW - 5_000, 5_000);
  store.applyFrame(summary);
  assert.equal(row(store).working, true);
  assert.equal(row(store).working_turn_started_ms, NOW - 5_000);
  assert.equal(row(store).assistant_activity?.pending_count, 1, 'counts are untouched');
  const { assistant_activity: _idle, ...idle } = frame(null, 0);
  store.applyFrame(idle);
  assert.equal(row(store).working, false);
});

test('an older daemon without the turn start keeps its reported elapsed and no oldest-pending clock', () => {
  const { store } = controller({ working: true, assistant_activity: activity() });
  const { working_turn_started_ms: _absent, ...legacy } = frame(null, 4_000, { tokens_phase: 'down' });
  store.applyFrame(legacy);
  assert.equal(row(store).working, true, 'legacy pending count still drives working');
  assert.equal(store.getWorkingElapsedMs(COMPOSITE, NOW + 1_000), 5_000);
});

test('an older daemon\'s composite keeps its time while working, past the ordinary expiry, until idle', () => {
  const { store, at } = controller({ working: true, assistant_activity: activity() });
  // That daemon sends the composite's elapsed only when its activity changes.
  const { working_turn_started_ms: _absent, ...legacy } = frame(null, 25_200_000, { tokens_phase: 'down' });
  store.applyFrame(legacy);
  for (const offset of [0, 15_000, 15_001, 60_000]) {
    at(NOW + offset);
    assert.equal(row(store).working, true);
    assert.equal(store.getWorkingElapsedMs(COMPOSITE, NOW + offset), 25_200_000 + offset);
  }
  const { working_turn_started_ms: _gone, ...idle } = frame(null, 0, { assistant_activity: activity(0) });
  store.applyFrame(idle);
  assert.equal(row(store).working, false);
  assert.equal(store.getWorkingElapsedMs(COMPOSITE, NOW + 61_000), null);
});

test('an ordinary session\'s working time still expires without a fresh frame', () => {
  const store = new ChatStoreController();
  store.setClockForTests(() => NOW);
  store.applyFrame({ type: 'snapshot', events: [], sessions: [{ stream_id: 'worker-host:worker', host: 'worker-host',
    session_name: 'worker', provider: 'claude', session_generation: 'worker-generation', working: true }] });
  const { working_turn_started_ms: _absent, assistant_activity: _none, ...ordinary } =
    frame(null, 4_000, { tokens_phase: 'down', stream_id: 'worker-host:worker' });
  store.applyFrame(ordinary);
  assert.equal(store.getWorkingElapsedMs('worker-host:worker', NOW + 15_000), 19_000);
  assert.equal(store.getWorkingElapsedMs('worker-host:worker', NOW + 15_001), null);
});
