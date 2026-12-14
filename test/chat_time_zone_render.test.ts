import test from 'node:test';
import assert from 'node:assert/strict';
import { JSDOM } from 'jsdom';
import { ChatStoreController } from '../renderer/src/chat_store_controller';
import { renderTranscriptTimelineHtml } from '../renderer/src/shared_transcript_view';

const streamId = 'example:assistant';
const TEXT = 'Deploy at 18:30 UTC, see `18:30 UTC` and https://x.test/?t=18:30Z';

function render(timestamp: string) {
  const controller = new ChatStoreController();
  controller.applyFrame({ type: 'snapshot', connected: true, sessions: [{
    host: 'example', session_name: 'assistant', stream_id: streamId,
    session_kind: 'assistant_composite', provider: 'composite', visibility: 'visible',
    capabilities: { pane: false, terminal: false, assistant_composite_v1: true },
  }], events: [{
    host: 'example', session_name: 'assistant', session_id: 'assistant', stream_id: streamId,
    kind: 'ASSIST_TEXT', provider: 'composite', daemon_seq: 1, timestamp: '2026-12-14T18:10:00Z', message_id: 'message-0', text: 'Earlier note.',
  }, {
    host: 'example', session_name: 'assistant', session_id: 'assistant', stream_id: streamId,
    kind: 'ASSIST_TEXT', provider: 'composite', daemon_seq: 2, timestamp, message_id: 'message-1', text: TEXT,
  }] });
  const dom = new JSDOM(renderTranscriptTimelineHtml(controller.selectSessionDetail(streamId)));
  controller.dispose();
  return dom;
}

function under(zone: string, fn: () => void) {
  const saved = process.env.TZ;
  process.env.TZ = zone;
  try { fn(); } finally { if (saved === undefined) delete process.env.TZ; else process.env.TZ = saved; }
}

test('the same message shows each device zone for the divider clock and prose, keeping code, URLs and copy text', () => {
  const seen: string[] = [];
  for (const [zone, clock, prose] of [
    ['America/Chicago', /12:30\s?PM/, 'Deploy at 12:30 PM CST,'],
    ['Asia/Kolkata', /12:00\s?AM/, 'Deploy at 12:00 AM GMT+5:30,'],
  ] as const) under(zone, () => {
    const dom = render('2026-12-14T18:30:00Z');
    try {
      const doc = dom.window.document;
      assert.match(doc.querySelector('.slot-chat-timestamp')?.textContent || '', clock);
      const text = doc.body.textContent || '';
      assert.ok(text.includes(prose), `${zone}: ${text}`);
      assert.equal(doc.querySelector('code')?.textContent, '18:30 UTC');
      assert.ok(text.includes('https://x.test/?t=18:30Z'));
      assert.ok(doc.body.innerHTML.includes('18:30 UTC'), 'original UTC stays reachable');
      assert.ok([...doc.querySelectorAll('[data-copy-text]')].every((el) => !/CST|GMT/.test(el.getAttribute('data-copy-text') || '')));
      seen.push(text);
    } finally { dom.window.close(); }
  });
  assert.notEqual(seen[0], seen[1]);
});

test('chat-core timestamp labels follow the device zone and are rebuilt after a zone change', () => {
  const labels: string[] = [];
  for (const zone of ['America/Chicago', 'Asia/Kolkata']) under(zone, () => {
    const controller = new ChatStoreController();
    controller.applyFrame({ type: 'snapshot', connected: true, sessions: [{
      host: 'example', session_name: 'assistant', stream_id: streamId,
      session_kind: 'assistant_composite', provider: 'composite', visibility: 'visible',
      capabilities: { pane: false, terminal: false, assistant_composite_v1: true },
    }], events: [{
      host: 'example', session_name: 'assistant', session_id: 'assistant', stream_id: streamId,
      kind: 'ASSIST_TEXT', provider: 'composite', daemon_seq: 1, timestamp: '2026-12-14T18:30:00Z', message_id: 'message-1', text: 'Hello',
    }] });
    labels.push(String(controller.selectSessionDetail(streamId)?.transcriptItems.at(-1)?.timestampLabel));
    controller.dispose();
  });
  assert.match(labels[0], /12:30\s?PM/);
  assert.match(labels[1], /12:00\s?AM/);
});
