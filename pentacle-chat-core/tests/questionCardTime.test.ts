import assert from 'node:assert/strict';
import test from 'node:test';

import { localizeQuestionCard, localizeQuestionOptions, localizeUtcInText } from '../src/index.ts';

const CT = 'America/Chicago';
const KO = 'Asia/Kolkata';
// The question card's own created time: 4:17 AM in Chicago, 3:47 PM in Kolkata.
const CREATED = '2026-12-15T10:17:01Z';

test('card text is the chat converter against the card created time in two zones', () => {
  assert.equal(localizeUtcInText('Our Claude hits 90% around 13:30 UTC', CREATED, CT), 'Our Claude hits 90% around 7:30 AM CST');
  assert.equal(localizeUtcInText('Our Claude hits 90% around 13:30 UTC', CREATED, KO), 'Our Claude hits 90% around 7:00 PM GMT+5:30');
  assert.equal(localizeUtcInText('window 15:00–16:00Z', CREATED, CT), 'window 9:00 AM CST–10:00 AM CST');
  assert.equal(localizeUtcInText('window 15:00–16:00Z', CREATED, KO), 'window 8:30 PM GMT+5:30–9:30 PM GMT+5:30');
  // The same words on a card created the day before resolve against that day, never today.
  assert.equal(localizeUtcInText('at 03:00 UTC', '2026-12-14T10:00:00Z', CT), 'at Dec 13, 9:00 PM CST');
  // No created time, no conversion.
  assert.equal(localizeUtcInText('at 13:30 UTC', undefined, CT), 'at 13:30 UTC');
  assert.equal(localizeUtcInText('at 13:30 UTC', 'not a time', CT), 'at 13:30 UTC');
});

test('option labels and descriptions convert and the answer value stays raw', () => {
  const options = [
    { label: 'Wait until 16:00 UTC', value: 'wait-16:00 UTC', description: 'Back at 13:30Z', group: 'g', chip: '16:00 UTC' },
    { label: 'Now', value: 'now' },
  ];
  const out = localizeQuestionOptions(options, CREATED, CT);
  assert.deepEqual(out, [
    { label: 'Wait until 10:00 AM CST', value: 'wait-16:00 UTC', description: 'Back at 7:30 AM CST', group: 'g', chip: '16:00 UTC' },
    { label: 'Now', value: 'now' },
  ]);
  // Nothing is changed in place.
  assert.equal(options[0].label, 'Wait until 16:00 UTC');
  // Options with nothing to convert come back as they were.
  const plain = [{ label: 'Now', value: 'now' }];
  assert.deepEqual(localizeQuestionOptions(plain, CREATED, CT), plain);
});

test('every text block of a card converts and urls, ids and keys are kept', () => {
  const blob = { sha: 'a'.repeat(64), mime: 'image/png', bytes: 10 };
  const card = {
    v: 1, kind: 'decision', deadline: 'by 16:00 UTC',
    blocks: [
      { type: 'amount', value: '$40', caption: 'resets 16:00 UTC' },
      { type: 'facts', rows: [{ label: 'Reset 16:00Z', value: '15:00–16:00Z' }] },
      { type: 'text', text: 'Hits 90% around 13:30 UTC', label: 'Why 13:30 UTC' },
      { type: 'flag', text: 'Drill 16:25-17:45 UTC' },
      { type: 'meter', value: 5, cap: 90, caption: 'at 13:30 UTC' },
      { type: 'steps', items: ['At 13:30 UTC', 'Then 16:00 UTC'] },
      { type: 'list', style: 'bullet', label: 'Until 16:00 UTC', items: ['one 13:30 UTC'] },
      { type: 'link', label: 'Log 13:30 UTC', url: 'https://x.test/?t=13:30Z' },
      { type: 'image', blob, alt: 'shot 13:30 UTC', title: 'At 13:30 UTC', lines: ['16:00 UTC'] },
      { type: 'preview', title: 'T 13:30 UTC', body: 'B 16:00 UTC', meta: 'M 13:30Z', label: 'L 16:00Z' },
    ],
    blocks_after: [{ type: 'text', text: 'after 13:30 UTC' }],
  };
  const raw = JSON.parse(JSON.stringify(card));
  const out = localizeQuestionCard(card as never, CREATED, CT) as typeof card;
  assert.deepEqual(card, raw, 'the input card is not changed in place');
  assert.equal(out.deadline, 'by 10:00 AM CST');
  const [amount, facts, text, flag, meter, steps, list, link, image, preview] = out.blocks as Array<Record<string, any>>;
  assert.equal(amount.value, '$40');
  assert.equal(amount.caption, 'resets 10:00 AM CST');
  assert.deepEqual(facts.rows, [{ label: 'Reset 10:00 AM CST', value: '9:00 AM CST–10:00 AM CST' }]);
  assert.equal(text.text, 'Hits 90% around 7:30 AM CST');
  assert.equal(text.label, 'Why 7:30 AM CST');
  assert.equal(flag.text, 'Drill 10:25 AM CST-11:45 AM CST');
  assert.equal(meter.caption, 'at 7:30 AM CST');
  assert.deepEqual(steps.items, ['At 7:30 AM CST', 'Then 10:00 AM CST']);
  assert.equal(list.label, 'Until 10:00 AM CST');
  assert.deepEqual(list.items, ['one 7:30 AM CST']);
  assert.equal(link.label, 'Log 7:30 AM CST');
  assert.equal(link.url, 'https://x.test/?t=13:30Z');
  assert.equal(image.title, 'At 7:30 AM CST');
  assert.deepEqual(image.lines, ['10:00 AM CST']);
  assert.equal(image.alt, 'shot 13:30 UTC');
  assert.deepEqual(image.blob, blob);
  assert.deepEqual([preview.title, preview.body, preview.meta, preview.label], ['T 7:30 AM CST', 'B 10:00 AM CST', 'M 7:30 AM CST', 'L 10:00 AM CST']);
  assert.equal((out.blocks_after as Array<Record<string, any>>)[0].text, 'after 7:30 AM CST');
  assert.equal(out.kind, 'decision');
  const kolkata = localizeQuestionCard(card as never, CREATED, KO) as typeof card;
  assert.equal(kolkata.deadline, 'by 9:30 PM GMT+5:30');
});

test('a card with nothing to convert, or no card, comes back as it was', () => {
  const card = { v: 1, kind: 'check', blocks: [{ type: 'text', text: 'plain' }] };
  assert.deepEqual(localizeQuestionCard(card as never, CREATED, CT), card);
  assert.equal(localizeQuestionCard(null, CREATED, CT), null);
});

test('one card builds the zone formatters once for all its texts, not once per text', () => {
  const card = { v: 1, kind: 'decision', deadline: 'by 16:00 UTC', blocks: [{ type: 'steps', items: Array.from({ length: 10 }, (_, at) => `Step at 1${at}:00 UTC`) }] };
  const Real = Intl.DateTimeFormat;
  let built = 0;
  const Counting = function (this: unknown, ...args: ConstructorParameters<typeof Intl.DateTimeFormat>) { built += 1; return new Real(...args); } as unknown as typeof Intl.DateTimeFormat;
  Intl.DateTimeFormat = Counting;
  try {
    const out = localizeQuestionCard(card as never, CREATED, CT) as typeof card;
    assert.equal(out.blocks[0].items[9], 'Step at 1:00 PM CST');
  } finally {
    Intl.DateTimeFormat = Real;
  }
  // The zone check, the clock and the day: three, for eleven texts with a time.
  assert.ok(built <= 3, `built ${built}`);
});
