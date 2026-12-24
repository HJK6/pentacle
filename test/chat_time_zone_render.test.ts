import test from 'node:test';
import assert from 'node:assert/strict';
import { JSDOM } from 'jsdom';
import { ChatStoreController } from '../renderer/src/chat_store_controller';
import { renderTranscriptTimelineHtml } from '../renderer/src/shared_transcript_view';

const cardModel = require('../renderer/next/question_card_model.js');
const { durableQuestionOptionBModel } = require('../renderer/durable_question_model.js');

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

function proseOf(markdown: string, zone = 'America/Chicago'): string {
  let out = '';
  under(zone, () => {
    const controller = new ChatStoreController();
    controller.applyFrame({ type: 'snapshot', connected: true, sessions: [{
      host: 'example', session_name: 'assistant', stream_id: streamId,
      session_kind: 'assistant_composite', provider: 'composite', visibility: 'visible',
      capabilities: { pane: false, terminal: false, assistant_composite_v1: true },
    }], events: [{
      host: 'example', session_name: 'assistant', session_id: 'assistant', stream_id: streamId,
      kind: 'ASSIST_TEXT', provider: 'composite', daemon_seq: 1, timestamp: '2026-12-14T20:00:00Z', message_id: 'message-1', text: markdown,
    }] });
    const dom = new JSDOM(renderTranscriptTimelineHtml(controller.selectSessionDetail(streamId)));
    out = (dom.window.document.querySelector('.slot-chat-line')?.textContent || '').replace(/\s+/g, ' ').trim();
    dom.window.close();
    controller.dispose();
  });
  return out;
}

test('a time inside emphasis, code or a link sees the text before it, across inline nodes', () => {
  // A written date or range start in another node keeps the clock as written.
  for (const markdown of [
    'Dec 15 at **02:00 UTC**', 'Dec 15 at *02:00 UTC*', 'Dec 15 at `x` 02:00 UTC', 'see [Dec 15](https://x.test) at 02:00 UTC',
    '18:00 to **19:00 UTC**', '**Dec 15** 02:00 UTC', 'tomorrow, **02:00 UTC**',
  ]) assert.equal(proseOf(markdown), markdown.replace(/\*+|`|\[|\]\(https:\/\/x\.test\)/g, ''), markdown);
  // Plain emphasis and a fully marked range still convert.
  assert.equal(proseOf('ok **18:30 UTC**'), 'ok 12:30 PM CST');
  assert.equal(proseOf('**Due** 18:30 UTC'), 'Due 12:30 PM CST');
  assert.equal(proseOf('18:00 UTC to **19:00 UTC**'), '12:00 PM CST to 1:00 PM CST');
  assert.equal(proseOf('**18:00 UTC**–**19:00 UTC**'), '12:00 PM CST–1:00 PM CST');
  // Another zone converts the same markdown differently.
  assert.equal(proseOf('ok **18:30 UTC**', 'Asia/Kolkata'), 'ok 12:00 AM GMT+5:30');
});

test('a full time near a day word converts in agent prose and stays as written in the user bubble', () => {
  const near = 'Tomorrow the build starts at 2026-12-24T04:00Z.', timestamp = '2026-12-23T23:45:00Z';
  const user = [near, 'tomorrow at 2026-12-24T22:00Z', 'We ship Thursday, window opens Dec 24 at 22:00 UTC'];
  const base = { host: 'example', session_name: 'assistant', session_id: 'assistant', stream_id: streamId, provider: 'composite', timestamp };
  for (const [zone, local] of [['America/Chicago', 'Wed, Dec 23, 10:00 PM CST'], ['Asia/Kolkata', 'Thu, Dec 24, 9:30 AM GMT+5:30']]) under(zone, () => {
    const controller = new ChatStoreController();
    controller.applyFrame({ type: 'snapshot', connected: true, sessions: [{
      host: 'example', session_name: 'assistant', stream_id: streamId,
      session_kind: 'assistant_composite', provider: 'composite', visibility: 'visible',
      capabilities: { pane: false, terminal: false, assistant_composite_v1: true },
    }], events: [
      ...user.map((text, index) => ({ ...base, kind: 'USER', daemon_seq: index + 1, message_id: `user-${index}`, text })),
      { ...base, kind: 'ASSIST_TEXT', daemon_seq: 9, message_id: 'agent', text: near.replace('Tomorrow', '**Tomorrow**') },
    ] });
    const dom = new JSDOM(renderTranscriptTimelineHtml(controller.selectSessionDetail(streamId)));
    try {
      const doc = dom.window.document;
      assert.deepEqual([...doc.querySelectorAll('.slot-chat-user-bubble')].map((el) => el.textContent), user);
      assert.ok((doc.body.textContent || '').includes(`Tomorrow the build starts at ${local}.`), zone);
    } finally { dom.window.close(); controller.dispose(); }
  });
});

test('chat renders prose colons following UTC times, including bold and ranges', () => {
  assert.equal(proseOf('about 2026-12-23T07:05Z: the list'), 'about Dec 23, 1:05 AM CST: the list');
  assert.equal(proseOf('about **2026-12-23T07:05Z: the list**'), 'about Dec 23, 1:05 AM CST: the list');
  assert.equal(proseOf('window 07:05Z–08:05Z: the list'), 'window 1:05 AM CST–2:05 AM CST: the list');
});

test('chat prose converts an undated range whose last end is marked, with the zone shown, in the device zone', () => {
  // The operator's own forms: en dash, hyphen and `to`, with Z or UTC, and a single time.
  const cases: Array<[string, string, string]> = [
    ['no heavy work 15:00–16:00Z today', 'no heavy work 9:00 AM CST–10:00 AM CST today', 'no heavy work Dec 14, 8:30 PM GMT+5:30–9:30 PM GMT+5:30 today'],
    ['drill window 16:25-17:45Z', 'drill window 10:25 AM CST-11:45 AM CST', 'drill window Dec 14, 9:55 PM GMT+5:30-11:15 PM GMT+5:30'],
    ['drill window 16:25–17:45 UTC', 'drill window 10:25 AM CST–11:45 AM CST', 'drill window Dec 14, 9:55 PM GMT+5:30–11:15 PM GMT+5:30'],
    ['from 15:00 to 16:00 UTC', 'from 9:00 AM CST to 10:00 AM CST', 'from Dec 14, 8:30 PM GMT+5:30 to 9:30 PM GMT+5:30'],
    ['**15:00–16:00Z**', '9:00 AM CST–10:00 AM CST', 'Dec 14, 8:30 PM GMT+5:30–9:30 PM GMT+5:30'],
    ['15:00Z-16:00Z today', '9:00 AM CST-10:00 AM CST today', 'Dec 14, 8:30 PM GMT+5:30-9:30 PM GMT+5:30 today'],
    ['reset at 16:00Z', 'reset at 10:00 AM CST', 'reset at Dec 14, 9:30 PM GMT+5:30'],
    ['reset at 16:00 UTC', 'reset at 10:00 AM CST', 'reset at Dec 14, 9:30 PM GMT+5:30'],
  ];
  for (const [markdown, chicago, kolkata] of cases) {
    assert.equal(proseOf(markdown), chicago, markdown);
    assert.equal(proseOf(markdown, 'Asia/Kolkata'), kolkata, markdown);
  }
});

// Cards use the chat converter and nothing else: the same words must read the same in a chat
// message and on every text a question card draws, in every zone. Chat messages here carry the
// card's own created time (the proseOf timestamp).
test('a question card draws the same words as chat for the same text, in two zones', () => {
  const CREATED = '2026-12-14T20:00:00Z';
  const texts = [
    'around 13:30 UTC', 'around 08:30Z', 'no heavy work 15:00–16:00Z today', 'drill window 16:25-17:45Z', 'drill window 16:25–17:45 UTC',
    'from 15:00 to 16:00 UTC', 'Dec 15 at 16:25–17:45 UTC', 'Dec 15 at 02:00 UTC', 'restart at 2026-12-15T12:20Z', 'between 15:00 and 16:00 UTC',
    'tomorrow 02:00 UTC', 'Tue 02:00 UTC', 'ends 23:00–01:00Z', 'plain words',
  ];
  for (const zone of ['America/Chicago', 'Asia/Kolkata']) {
    for (const text of texts) {
      const chat = proseOf(text, zone);
      const notification = {
        created_at: CREATED, title: text, body: text,
        question: {
          question_id: 'q', producer_stream_id: 'x:y', response_mode: 'single_choice', state: 'open',
          options: [{ label: text, value: 'v', description: text }],
          card: {
            v: 1, kind: 'decision', deadline: text,
            blocks: [{ type: 'text', text }, { type: 'facts', rows: [{ label: 'When', value: text }] }],
            blocks_after: [{ type: 'text', text }],
          },
        },
      };
      under(zone, () => {
        const card = cardModel.cardOf(notification);
        const model = durableQuestionOptionBModel(notification);
        const [option] = cardModel.rawOptions(cardModel.shownNotification(notification));
        const drawn = [
          card.deadline, card.blocks[0].text, card.blocks[1].rows[0].value, card.blocks_after[0].text,
          model.header, model.prompt, model.options[0].label, model.options[0].description, option.label, option.description,
        ];
        for (const words of drawn) assert.equal(words, chat, `${zone}: ${text}`);
        assert.equal(model.options[0].value, 'v');
      });
    }
  }
});

test('a line break resets the text before a clock', () => {
  assert.equal(proseOf('Dec 15  \nok **18:30 UTC**'), 'Dec 15ok 12:30 PM CST');
});

function rowsOf(markdown: string, zone = 'America/Chicago'): string[] {
  let out: string[] = [];
  under(zone, () => {
    const controller = new ChatStoreController();
    controller.applyFrame({ type: 'snapshot', connected: true, sessions: [{
      host: 'example', session_name: 'assistant', stream_id: streamId,
      session_kind: 'assistant_composite', provider: 'composite', visibility: 'visible',
      capabilities: { pane: false, terminal: false, assistant_composite_v1: true },
    }], events: [{
      host: 'example', session_name: 'assistant', session_id: 'assistant', stream_id: streamId,
      kind: 'ASSIST_TEXT', provider: 'composite', daemon_seq: 1, timestamp: '2026-12-14T20:00:00Z', message_id: 'message-1', text: markdown,
    }] });
    const dom = new JSDOM(renderTranscriptTimelineHtml(controller.selectSessionDetail(streamId)));
    out = [...dom.window.document.querySelectorAll('tbody tr')].map((tr) => [...tr.querySelectorAll('td')].map((td) => td.textContent?.trim()).join(' | '));
    dom.window.close();
    controller.dispose();
  });
  return out;
}

test('a table cell sees the earlier cells of its row, and rows do not leak into each other', () => {
  // A date or range start in an earlier cell keeps the clock as written.
  assert.deepEqual(rowsOf('| Date | Time |\n|---|---|\n| Dec 15 | 02:00 UTC |'), ['Dec 15 | 02:00 UTC']);
  assert.deepEqual(rowsOf('| Date | Time |\n|---|---|\n| Dec 15 | 02:00 UTC |', 'Asia/Kolkata'), ['Dec 15 | 02:00 UTC']);
  assert.deepEqual(rowsOf('| Day | From | To |\n|---|---|---|\n| 2026-12-15 | 18:00 | 19:00 UTC |'), ['2026-12-15 | 18:00 | 19:00 UTC']);
  assert.deepEqual(rowsOf('| From | To |\n|---|---|\n| 18:00 | 19:00 UTC |'), ['18:00 | 19:00 UTC']);
  assert.deepEqual(rowsOf('| When |\n|---|\n| **Dec 15** |'), ['Dec 15']);
  // Independent cells and marked ranges convert.
  assert.deepEqual(rowsOf('| Task | Due |\n|---|---|\n| Deploy | 18:30 UTC |'), ['Deploy | 12:30 PM CST']);
  assert.deepEqual(rowsOf('| From | To |\n|---|---|\n| 18:00 UTC | 19:00 UTC |'), ['12:00 PM CST | 1:00 PM CST']);
  assert.deepEqual(rowsOf('| Date | Time |\n|---|---|\n| Dec 15 | 02:00 UTC |\n| ok | 18:30 UTC |'), ['Dec 15 | 02:00 UTC', 'ok | 12:30 PM CST']);
});

test('a table row checks every earlier date-like cell, not just the nearest 30 characters', () => {
  // A date or weekday column far from the time column still keeps the clock as written.
  for (const row of [
    '| Dec 15 | Deploy payments service | 02:00 UTC |',
    '| Dec 15 | Rotate the database credentials | 02:00 UTC |',
    '| Tue | Database failover drill | 02:00 UTC |',
    '| 2026-12-15 | Run the nightly reconciliation job | 18:00 | 19:00 UTC |',
  ]) {
    const cells = row.split('|').slice(1, -1).map((cell) => cell.trim());
    const table = `| ${cells.map((_, i) => `C${i}`).join(' | ')} |\n|${cells.map(() => '---').join('|')}|\n${row}`;
    assert.deepEqual(rowsOf(table), [cells.join(' | ')], row);
  }
  // A long description with no date still converts, and so does the next row.
  assert.deepEqual(rowsOf('| What | When |\n|---|---|\n| Deploy the payments service everywhere | 18:30 UTC |'), ['Deploy the payments service everywhere | 12:30 PM CST']);
  assert.deepEqual(rowsOf('| A | B | C |\n|---|---|---|\n| Dec 15 | Deploy payments service | 02:00 UTC |\n| x | Deploy payments service | 18:30 UTC |'),
    ['Dec 15 | Deploy payments service | 02:00 UTC', 'x | Deploy payments service | 12:30 PM CST']);
});

test('a written date and UTC clock in one text piece convert together; copy text keeps the original', () => {
  assert.equal(proseOf('Freeze Dec 15 at 02:00 UTC.'), 'Freeze Dec 14, 8:00 PM CST.');
  assert.equal(proseOf('Freeze Dec 15 at 02:00 UTC.', 'Asia/Kolkata'), 'Freeze Dec 15, 7:30 AM GMT+5:30.');
  assert.equal(proseOf('**Dec 15 at 02:00 UTC**'), 'Dec 14, 8:00 PM CST');
  // A day word in an earlier node keeps the phrase as written.
  assert.equal(proseOf('**Tue** Dec 15 at 02:00 UTC'), 'Tue Dec 15 at 02:00 UTC');
  under('America/Chicago', () => {
    const controller = new ChatStoreController();
    controller.applyFrame({ type: 'snapshot', connected: true, sessions: [{
      host: 'example', session_name: 'assistant', stream_id: streamId,
      session_kind: 'assistant_composite', provider: 'composite', visibility: 'visible',
      capabilities: { pane: false, terminal: false, assistant_composite_v1: true },
    }], events: [{
      host: 'example', session_name: 'assistant', session_id: 'assistant', stream_id: streamId,
      kind: 'ASSIST_TEXT', provider: 'composite', daemon_seq: 1, timestamp: '2026-12-14T20:00:00Z', message_id: 'message-1', text: 'Freeze Dec 15 at 02:00 UTC.',
    }] });
    const dom = new JSDOM(renderTranscriptTimelineHtml(controller.selectSessionDetail(streamId)));
    try {
      const copies = [...dom.window.document.querySelectorAll('[data-copy-text]')].map((el) => el.getAttribute('data-copy-text') || '');
      assert.ok(copies.some((copy) => copy.includes('Dec 15 at 02:00 UTC')), JSON.stringify(copies));
      assert.ok(copies.every((copy) => !/CST/.test(copy)));
    } finally { dom.window.close(); controller.dispose(); }
  });
});
