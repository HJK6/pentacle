import assert from 'node:assert/strict';
import test from 'node:test';

import {
  applyFetchedStreamEvents,
  applyPentacleEvent,
  initialPentacleStreamState,
  selectSessionDetail,
  type PentacleEvent,
  type PentacleStreamState,
} from '../src/index.ts';

const STREAM = 'host_c:cursor-chat';
const LINES = {
  cursor_plan: 'Cursor plan: Free. Cursor does not report how much allowance is left.',
  turn_failed: 'Cursor turn failed',
  interrupted: 'Cursor turn interrupted',
  identity_mismatch: 'Cursor chat identity mismatch',
  exit: 'Cursor seat exited',
};
const ENDS = ['turn-summary', 'turn_failed', 'interrupted', 'identity_mismatch', 'exit'];

function event(seq: number, kind: string, text: string, raw: Record<string, unknown> = {}): PentacleEvent {
  return {
    daemon_seq: seq,
    host: 'host_c',
    provider: 'cursor',
    session_id: 'cursor-session',
    session_name: 'cursor-chat',
    stream_id: STREAM,
    timestamp: `2026-12-25T01:00:${String(seq).padStart(2, '0')}.000Z`,
    kind,
    text,
    raw: { source: 'structured', transport: 'cursor-stream-json', provider: 'cursor', ...raw },
  };
}

function state(overrides: Partial<PentacleStreamState> = {}): PentacleStreamState {
  return {
    ...initialPentacleStreamState,
    connected: true,
    hasHydrated: true,
    sessions: [{
      stream_id: STREAM, host: 'host_c', provider: 'cursor', session_name: 'cursor-chat',
      last_event_at: '2026-12-25T01:00:00.000Z', last_text: '', last_kind: '',
      draft: '', pending: false, working: false, online: true,
    }],
    ...overrides,
  };
}

function rows(events: PentacleEvent[], options: Parameters<typeof selectSessionDetail>[2]) {
  return selectSessionDetail(applyFetchedStreamEvents(state(), events), STREAM, options)!.transcriptItems.map((item) => item.text);
}

const transcript = [
  event(1, 'USER', 'ask'),
  event(2, 'ASSIST_TEXT', 'answer', { phase: 'final_answer' }),
  event(3, 'SYSTEM', 'Worked for 1s', { subtype: 'turn-summary' }),
  ...Object.entries(LINES).map(([subtype, text], index) => event(4 + index, 'SYSTEM', text, { subtype })),
  event(9, 'SYSTEM', 'Claude session notice', { transport: 'claude-jsonl', provider: 'claude', subtype: 'informational' }),
  event(10, 'SYSTEM', 'Claude stopped', { transport: 'claude-jsonl', provider: 'claude', subtype: 'interrupted' }),
];

test('the Cursor lines show with the options of the web and of the phone', () => {
  const shown = ['ask', 'answer', ...Object.values(LINES)];
  assert.deepEqual(rows(transcript, { visibleCount: 80, includeDraft: false }), shown);
  assert.deepEqual(rows(transcript, { showToolActions: false }), shown);
});

test('the Cursor lines show beside the turn times', () => {
  assert.deepEqual(
    rows(transcript, { visibleCount: 80, includeDraft: false, includeSystem: true, systemRows: 'timing-only' }),
    ['ask', 'answer', 'Worked for 1s', ...Object.values(LINES)],
  );
});

test('the turn time shows with tool actions off when the phone asks for it', () => {
  const timed = ['ask', 'answer', 'Worked for 1s', ...Object.values(LINES)];
  const untimed = ['ask', 'answer', ...Object.values(LINES)];
  const phone = { showToolActions: false, includeTurnTimes: true };
  assert.deepEqual(rows(transcript, phone), timed);
  assert.deepEqual(rows(transcript, { showToolActions: false }), untimed);
  assert.deepEqual(rows(transcript, phone), timed);
  assert.deepEqual(rows(transcript, { ...phone, showToolActions: true }), rows(transcript, { showToolActions: true }));
});

for (const subtype of ENDS) {
  const turn = [
    event(1, 'USER', 'ask'),
    event(2, 'ASSIST_TEXT', 'answer'),
    event(3, 'SYSTEM', 'the end', { subtype }),
  ];

  test(`a Cursor turn is idle after ${subtype}, live and fetched`, () => {
    const pending = state({ workingByStream: { [STREAM]: { phase: 'pending' } } });
    const answered = turn.slice(0, 2).reduce((current, item) => applyPentacleEvent(current, item), pending);
    assert.equal(answered.workingByStream?.[STREAM]?.phase, 'working');
    assert.equal(applyPentacleEvent(answered, turn[2]).workingByStream?.[STREAM]?.phase, 'idle');

    const working = state({ workingByStream: { [STREAM]: { phase: 'working' } } });
    assert.equal(applyFetchedStreamEvents(working, turn).workingByStream?.[STREAM]?.phase, 'idle');
  });
}

test('the same words from another provider end no turn', () => {
  const working = state({ workingByStream: { [STREAM]: { phase: 'working' } } });
  for (const subtype of ENDS.slice(1)) {
    const other = event(3, 'SYSTEM', 'notice', { transport: 'claude-jsonl', provider: 'claude', subtype });
    assert.equal(applyPentacleEvent(working, other).workingByStream?.[STREAM]?.phase, 'working', subtype);
  }
});

test('resuming a pre-upgrade Cursor chat keeps its history above the new turn', () => {
  const first = { ...event(1, 'USER', 'first question'), timestamp: '' };
  const answer = { ...event(2, 'ASSIST_TEXT', 'first answer'), timestamp: '' };
  const resumed = [
    { ...event(3, 'USER', 'next question'), session_id: 'resumed' },
    { ...event(4, 'ASSIST_TEXT', 'next answer'), session_id: 'resumed' },
  ];
  const history = [answer, first, ...resumed];
  assert.deepEqual(rows(history, { visibleCount: 'all' }), [
    'first question', 'first answer', 'next question', 'next answer',
  ]);
  assert.deepEqual(rows(history, { visibleCount: 2 }), ['next question', 'next answer']);
});

test('untimed recovery rows of other providers still follow timed messages', () => {
  const history = [
    { ...event(1, 'ASSIST_TEXT', 'recovered', { transport: 'codex-rollout', provider: 'codex' }), provider: 'codex', timestamp: '' },
    { ...event(2, 'USER', 'timed', { transport: 'codex-rollout', provider: 'codex' }), provider: 'codex' },
  ];
  assert.deepEqual(rows(history, { visibleCount: 'all' }), ['timed', 'recovered']);
});
