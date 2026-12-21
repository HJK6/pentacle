import assert from 'node:assert/strict';
import test from 'node:test';
import { initialPentacleStreamState, selectSessionDetail, type PentacleEvent, type PentacleStreamState } from '../src/index.ts';

const stream = 'fixture:assistant';
const stamp = '2026-12-01T12:00:00.000Z';
const event: PentacleEvent = {
  daemon_seq: 1, host: 'fixture', provider: 'composite', session_id: stream, session_name: 'assistant',
  stream_id: stream, timestamp: stamp, kind: 'USER', message_id: 'input-a', text: 'First request',
};
const publication = (seq: number, key: string, fields: Partial<PentacleEvent>): PentacleEvent => ({
  ...event, daemon_seq: seq, kind: 'ASSIST_TEXT', message_id: `publication:${key}`, ...fields,
});
const provenance = { assistant_composite: true, actor_stream_id: 'fixture:original-producer' };
const history = [
  event,
  { ...event, daemon_seq: 2, message_id: 'input-b', text: 'Second request' },
  publication(3, 'ack', { text: 'Checking', publish_kind: 'status', reply_to_message_id: 'input-a',
    raw: { ...provenance, response_state: 'acknowledged' } }),
  publication(4, 'note', { text: 'Independent progress', publish_kind: 'prose',
    raw: { ...provenance, note_type: 'result', ref: 'message:input-a' } }),
  publication(5, 'batch', { text: 'Both requests are ready', publish_kind: 'prose', reply_to_message_id: 'input-b',
    raw: { ...provenance, response_state: 'final', reply_to_message_ids: ['input-a', 'input-b'] } }),
];

function rows(shared: boolean) {
  const value: PentacleStreamState = {
    ...initialPentacleStreamState,
    sessions: [{ stream_id: stream, host: 'fixture', provider: 'composite', session_name: 'assistant',
      session_kind: 'assistant_composite', capabilities: { shared_home_history_v1: shared },
      last_event_at: stamp, last_text: '', last_kind: '', draft: '', pending: false, working: false, online: true }],
    events: history,
  };
  return selectSessionDetail(value, stream, { visibleCount: 'all', emitRenderTelemetry: false })!.transcriptItems;
}

test('shared assistant history keeps stream order and frozen reply members', () => {
  const current = rows(true);
  const previous = rows(false);
  assert.deepEqual(current.map(row => [row.id, row.text]), previous.map(row => [row.id, row.text]));
  assert.ok(previous.every(row => row.assistantPublication === undefined));
  assert.equal(current.find(row => row.messageId === 'publication:ack')?.assistantPublication?.responseState, 'acknowledged');
  const note = current.find(row => row.messageId === 'publication:note')?.assistantPublication;
  assert.deepEqual(note?.replyToMessageIds, []);
  assert.equal(note?.responseState, undefined);
  assert.equal(note?.ref, 'message:input-a');
  const batch = current.find(row => row.messageId === 'publication:batch')?.assistantPublication;
  assert.equal(batch?.sourceStreamId, stream);
  assert.equal(batch?.actorStreamId, 'fixture:original-producer');
  assert.equal(batch?.responseState, 'final');
  assert.deepEqual(batch?.replyToMessageIds, ['input-a', 'input-b']);
});
