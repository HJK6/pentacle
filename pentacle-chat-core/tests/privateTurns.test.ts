import assert from 'node:assert/strict';
import test from 'node:test';

import {
  applyFetchedStreamEvents,
  initialPentacleStreamState,
  selectSessionDetail,
  setTelemetrySink,
  type PentacleEvent,
  type PentacleStreamState,
} from '../src/index.ts';

setTelemetrySink(() => {});

const LEAD = 'host_c:meadow';
const REMINDER = 'thread_status_reminder:c9ab';
const ANSWER = 'The top would be **870 mm** wide (6 × 145 mm).';
type Row = [kind: string, text: string, extra?: Partial<PentacleEvent>];

const user = (text: string): Row => ['USER', text];
const notice = (id: string): Row => ['USER', `[pentacle-notice:${id}]\nCheck the request and decisions.`,
  { message_envelope: { schema_version: 1, kind: 'notice_marker', id } as PentacleEvent['message_envelope'] }];
const says = (text: string, extra?: Partial<PentacleEvent>): Row => ['ASSIST_TEXT', text, extra];
const worked = (seconds: number): Row => ['SYSTEM', `Worked for ${seconds}s`, { raw: { subtype: 'turn-summary' } }];
const asked = [user('How wide would the top be?'), says(ANSWER), worked(2)];

function events(rows: Row[], first = 1): PentacleEvent[] {
  return rows.map(([kind, text, extra], index) => ({
    daemon_seq: first + index, host: 'host_c', provider: 'claude', session_id: LEAD, session_name: 'meadow', stream_id: LEAD,
    timestamp: new Date(Date.UTC(2026, 11, 30, 12, 0, first + index)).toISOString(), kind, text, ...extra,
    raw: { transport: 'claude-jsonl', ...extra?.raw },
  }));
}

function state(rows: Row[], { working = false, last = '' } = {}): PentacleStreamState {
  const session = { stream_id: LEAD, host: 'host_c', provider: 'claude', session_name: 'meadow', last_event_at: '2026-12-30T12:01:00.000Z',
    last_text: last, last_kind: last ? 'ASSIST_TEXT' : '', draft: '', pending: false, working, online: true };
  return applyFetchedStreamEvents({ ...initialPentacleStreamState, connected: true, hasHydrated: true, sessions: [session] }, events(rows));
}

const shown = (from: PentacleStreamState, options = {}) => selectSessionDetail(from, LEAD,
  { visibleCount: 'all', includeDraft: false, includeTurnTimes: true, ...options })!.transcriptItems.map(item => item.text);
const plain = asked.map(row => row[1]);

test('a reminder that needs nothing from the user leaves no row', () => {
  for (const id of [REMINDER, 'plus-lane-thr-1:g', 'plus-title-thr-1:g']) {
    const rows = [...asked, notice(id), says('**Nothing new.**'), worked(38)];
    assert.deepEqual(shown(state(rows, { last: '**Nothing new.**' })), plain);
  }
});

test('the wait for a separate result is hidden and the result itself stands', () => {
  const result = 'The 506 good pencils fill **21 full boxes of 24**.';
  const rows = [...asked, notice('home-question:af8a'), says('Next update in 5 minutes.'), worked(2),
    notice('home-question:72da'), says(result), worked(1)];
  assert.deepEqual(shown(state(rows)), [...plain, result, 'Worked for 1s']);
});

test('the walk-through thread shows only the questions and answers', () => {
  const plan = 'Mid-May is the safe date for tender plants.';
  const rows = [...asked, notice('home-question:f068'), says('That was the complete result.'), worked(2),
    user('I live in Chicago.'), says(plan), worked(20), notice(REMINDER), says('Nothing new.'), worked(56)];
  assert.deepEqual(shown(state(rows)), [...plain, 'I live in Chicago.', plan, 'Worked for 20s']);
});

test('a lead that its own timer woke is hidden only by its own words', () => {
  const woken: Row = ['SYSTEM', '<task-notification>\n<task-id>t1</task-id>\n</task-notification>', { raw: { subtype: 'synthetic-user' } }];
  assert.deepEqual(shown(state([...asked, woken, says('Nothing new.'), worked(1)])), plain);
  assert.deepEqual(shown(state([...asked, woken, says('The ink is dry.'), worked(1)])), [...plain, 'The ink is dry.', 'Worked for 1s']);
  assert.deepEqual(shown(state([...asked, woken, says('Counting the sheets.')], { working: true })), [...plain, 'Counting the sheets.']);
  // A helper that ends while the lead still answers the user begins no turn of its own.
  assert.deepEqual(shown(state([...asked, user('Anything new?'), woken, says('Nothing new.'), worked(1)])),
    [...plain, 'Anything new?', 'Nothing new.', 'Worked for 1s']);
});

test('every row before the last line stays, while the lead works and after the turn', () => {
  for (const line of ['Pick a lane before I can continue.', 'Send the signed ledger by Friday.',
    'The objective is blocked until payment arrives.', 'Please choose a lane for this thread.', 'Bitte wähle eine Lane: Küche oder Garten.',
    'I could not save the thread status: the disk is full.', 'Which day should I book, Friday or Saturday?', 'Need the change format.']) {
    const rows = [...asked, notice(REMINDER), says(line)];
    assert.deepEqual(shown(state(rows, { working: true })), [...plain, line]);
    assert.deepEqual(shown(state([...rows, says('Nothing new.')], { working: true })), [...plain, line]);
    assert.deepEqual(shown(state([...rows, says('Nothing new.'), worked(38)])), [...plain, line, 'Worked for 38s']);
  }
});

test('links and files stay', () => {
  const image = { attachments: [{ kind: 'image', filename: 'plan.png', mime: 'image/png' }] } as unknown as Partial<PentacleEvent>;
  for (const needed of [says('Plan: https://example.test/plan'), says('Drawing', image)]) {
    const rows = [...asked, notice(REMINDER), needed, says('Nothing new.'), worked(38)];
    assert.deepEqual(shown(state(rows)), [...plain, needed[1], 'Worked for 38s']);
  }
});

const card: Row = ['TOOL_RESULT', JSON.stringify({ type: 'prompt.ask.ok', ok: true,
    question: { question_id: 'q1', notification_id: 'n1', prompt: 'Book the hall?', title: 'Book the hall?' } }), { raw: { tool_name: 'Bash' } }];

test('a question card inside a private turn stays', () => {
  const rows = [...asked, notice(REMINDER), card, says('Nothing new.'), worked(9)];
  const after = shown(state(rows));
  assert.equal(after.length, plain.length + 2);
  assert.ok(after[3].includes('Book the hall?'));
  assert.equal(after[4], 'Worked for 9s');
});

test('a last answer with anything else shows the whole turn', () => {
  const rows = [...asked, notice(REMINDER), says('Need the change format.'), says('The hall is closed on Friday.'), worked(38)];
  assert.deepEqual(shown(state(rows)), [...plain, 'Need the change format.', 'The hall is closed on Friday.', 'Worked for 38s']);
});

test('more words in the last row, or a row after it, keep it', () => {
  for (const line of ['Nothing new. The hall is closed on Friday.', 'Nothing new yet.', 'Next update in 5 minutes, then I need the plan.']) {
    assert.deepEqual(shown(state([...asked, notice(REMINDER), says(line), worked(3)])), [...plain, line, 'Worked for 3s']);
  }
  const more = [...asked, notice(REMINDER), says('Nothing new.'), says('The hall is closed on Friday.'), worked(3)];
  assert.deepEqual(shown(state(more)), [...plain, 'Nothing new.', 'The hall is closed on Friday.', 'Worked for 3s']);
});

test('the same words are an answer when the user asked, or when the start of the turn is not loaded', () => {
  for (const [question, answer] of [['Is there anything new?', 'Nothing new.'], ['When do I hear from you?', 'Next update in 5 minutes.'],
    ['Was that the complete result?', 'That was the complete result.']]) {
    const rows = [...asked, notice(REMINDER), says('Nothing new.'), worked(9), user(question), says(answer), worked(1)];
    assert.deepEqual(shown(state(rows)), [...plain, question, answer, 'Worked for 1s']);
  }
  assert.deepEqual(shown(state([says('Need the change format.'), says('Nothing new.'), worked(38), ...asked])),
    ['Need the change format.', 'Nothing new.', 'Worked for 38s', ...plain]);
  const interrupted = [...asked, notice(REMINDER), says('Checking.'), user('Anything new?'), says('Nothing new.'), worked(4)];
  assert.deepEqual(shown(state(interrupted)), [...plain, 'Checking.', 'Anything new?', 'Nothing new.', 'Worked for 4s']);
});

test('a page that begins inside the turn hides the line that the service names', () => {
  const named = says('Nothing new.', { raw: { private_last_line: true } }), after = [user('Thanks'), says('Gladly.'), worked(1)];
  const rest = ['Thanks', 'Gladly.', 'Worked for 1s'];
  assert.deepEqual(shown(state([named, worked(56), ...after])), rest);
  // Only the whole last row of the turn goes, whatever the mark says.
  assert.deepEqual(shown(state([says('The ink is dry.'), named, worked(56), ...after])), ['The ink is dry.', 'Worked for 56s', ...rest]);
  assert.deepEqual(shown(state([says('The ink is dry.', { raw: { private_last_line: true } }), worked(56), ...after])),
    ['The ink is dry.', 'Worked for 56s', ...rest]);
  assert.deepEqual(shown(state([named, says('The hall is closed.'), worked(56)])), ['Nothing new.', 'The hall is closed.', 'Worked for 56s']);
  assert.ok(shown(state([named, worked(56)]), { includeTools: true }).includes('Nothing new.'));
});

test('an opening chat without its history shows no private line from the session list', () => {
  for (const last of ['Nothing new.', '**Next update in 60 minutes.**', 'That was the complete result.']) {
    assert.deepEqual(shown(state([], { last })), []);
    assert.deepEqual(shown(state([], { last }), { includeTools: true }), [last]);
  }
  for (const last of ['Nothing new yet.', ANSWER]) assert.deepEqual(shown(state([], { last })), [last]);
  const asker = state([], { last: 'Nothing new.' });
  assert.deepEqual(shown({ ...asker, sessions: asker.sessions.map(session => ({ ...session, last_kind: 'USER' })) }), ['Nothing new.']);
});

test('older pages, a reload and a saved copy show the same rows', () => {
  const rows = [...asked, notice(REMINDER), says('Nothing new.'), worked(38), user('Thanks'), says('Gladly.'), worked(1)];
  const all = events(rows), expected = [...plain, 'Thanks', 'Gladly.', 'Worked for 1s'];
  const empty = state([]);
  // The page's first load begins inside the private turn. Its rows go as soon as the notice is loaded.
  const tail = applyFetchedStreamEvents(empty, all.slice(4));
  assert.deepEqual(shown(tail), ['Nothing new.', 'Worked for 38s', 'Thanks', 'Gladly.', 'Worked for 1s']);
  assert.deepEqual(shown(applyFetchedStreamEvents(tail, all.slice(0, 4))), expected);
  assert.deepEqual(shown(state(rows)), expected);
  // The phone saves the rows of this view, without the turn times.
  assert.deepEqual(shown(state(rows), { visibleCount: 30, includeTurnTimes: false }), [plain[0], plain[1], 'Thanks', 'Gladly.']);
});

test('the full view keeps every row', () => {
  const rows = [...asked, notice(REMINDER), says('Need the change format.'), says('Nothing new.'), worked(38)];
  assert.ok(shown(state(rows), { includeTools: true }).includes('Nothing new.'));
});

test('only a service-marked start and final line disappear, even on a partial page', () => {
  const pointer = 'Read /tmp/pentacle-prompt-stage/pentacle-initial-prompt-' + 'a'.repeat(64) + '.txt and follow the complete prompt exactly.';
  const wire = `[from host_c:assistant-backend-a171d726b51b] [send:spawn-abc]\n${pointer}`;
  const raw = { input_source_kind: 'TELL', tell_id: 'spawn-abc', peer_wire_text: wire };
  const start: Row = ['USER', wire, { raw: { ...raw, private_thread_start: true } }];
  const quiet = says('Nothing new.', { raw: { private_last_line: true } });
  assert.deepEqual(shown(state([['USER', wire, { raw }], says('Nothing new.'), worked(7)])), [pointer, 'Nothing new.', 'Worked for 7s']);
  assert.deepEqual(shown(state([...asked, start, quiet, worked(7)])), plain);
  assert.deepEqual(shown(state([quiet, worked(7)])), []);
  assert.ok(shown(state([start, quiet]), { includeTools: true }).includes(pointer));
  assert.deepEqual(shown(state([start, says('Nothing new.'), user('Wait')])), ['Nothing new.', 'Wait']);
  const middle = [says('Nothing new.'), card, says(ANSWER)];
  assert.deepEqual(shown(state([start, ...middle, quiet, worked(7)])), shown(state([...middle, worked(7)])));
  assert.deepEqual(shown(state([start, user('Nothing new.'), says(ANSWER)])), ['Nothing new.', ANSWER]);
});
