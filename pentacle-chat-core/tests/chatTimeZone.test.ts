import assert from 'node:assert/strict';
import test from 'node:test';

import { isDateOrRangeStartText, localizeUtcInText } from '../src/index.ts';

const CT = 'America/Chicago';
const AT = '2026-12-14T20:00:00Z';

test('ISO UTC and "HH:MM UTC" forms convert to the given zone', () => {
  assert.equal(localizeUtcInText('Due 2026-12-14T18:30:00Z.', AT, CT), 'Due 12:30 PM CST.');
  assert.equal(localizeUtcInText('Due 2026-12-14T18:30:00+00:00.', AT, CT), 'Due 12:30 PM CST.');
  assert.equal(localizeUtcInText('Done at 18:30 UTC today', AT, CT), 'Done at 12:30 PM CST today');
  assert.equal(localizeUtcInText('Done at 18:30Z today', AT, CT), 'Done at 12:30 PM CST today');
  assert.equal(localizeUtcInText('From 14:00 UTC to 15:00 UTC', AT, CT), 'From 8:00 AM CST to 9:00 AM CST');
});

test('the same message shows different local times under different device zones', () => {
  assert.equal(localizeUtcInText('at 18:30 UTC', AT, 'America/New_York'), 'at 1:30 PM EST');
  assert.equal(localizeUtcInText('at 18:30 UTC', AT, 'Asia/Kolkata'), 'at 12:00 AM GMT+5:30');
  assert.equal(localizeUtcInText('at 18:30 UTC', AT, 'UTC'), 'at 6:30 PM UTC');
});

test('with no zone argument the device zone (process TZ) applies', () => {
  const saved = process.env.TZ;
  try {
    process.env.TZ = CT;
    assert.equal(localizeUtcInText('at 18:30 UTC', AT), 'at 12:30 PM CST');
    process.env.TZ = 'Asia/Kolkata';
    assert.equal(localizeUtcInText('at 18:30 UTC', AT), 'at 12:00 AM GMT+5:30');
  } finally {
    if (saved === undefined) delete process.env.TZ; else process.env.TZ = saved;
  }
});

test('a date-less time uses the context date for DST', () => {
  assert.equal(localizeUtcInText('at 18:30 UTC', '2027-07-01T20:00:00Z', CT), 'at 1:30 PM CDT');
});

test('DST boundaries', () => {
  // 2027-03-14 02:00 CST springs forward to 03:00 CDT (08:00Z).
  assert.equal(localizeUtcInText('2027-03-14T07:59:00Z', '2027-03-14T12:00:00Z', CT), '1:59 AM CST');
  assert.equal(localizeUtcInText('2027-03-14T08:00:00Z', '2027-03-14T12:00:00Z', CT), '3:00 AM CDT');
  // 2027-11-07 02:00 CDT falls back to 01:00 CST (07:00Z).
  assert.equal(localizeUtcInText('2027-11-07T06:59:00Z', '2027-11-07T12:00:00Z', CT), '1:59 AM CDT');
  assert.equal(localizeUtcInText('2027-11-07T07:00:00Z', '2027-11-07T12:00:00Z', CT), '1:00 AM CST');
});

test('a device-zone day different from the context day adds the date', () => {
  assert.equal(localizeUtcInText('2026-12-14T03:30:00Z', AT, CT), 'Dec 13, 9:30 PM CST');
});

test('ambiguous or already-zoned text is left alone', () => {
  for (const text of ['at 18:30', '1:15 PM CT', 'build 2026-12-14', 'ratio 18:30:45 abc', 'v1.18:30Z.9', 'at 25:61 UTC']) {
    assert.equal(localizeUtcInText(text, AT, CT), text);
  }
});

test('code, inline code and URLs are not rewritten', () => {
  const code = '```\nlog 2026-12-14T18:30:00Z\n```';
  assert.equal(localizeUtcInText(code, AT, CT), code);
  assert.equal(localizeUtcInText('run `date 18:30 UTC` now', AT, CT), 'run `date 18:30 UTC` now');
  const url = 'see https://example.com/a?t=2026-12-14T18:30:00Z ok';
  assert.equal(localizeUtcInText(url, AT, CT), url);
});

test('without a valid context timestamp nothing is rewritten', () => {
  const text = 'at 18:30 UTC and 2026-12-14T18:30:00Z';
  assert.equal(localizeUtcInText(text, undefined, CT), text);
  assert.equal(localizeUtcInText(text, '', CT), text);
  assert.equal(localizeUtcInText(text, 'not a date', CT), text);
});

test('an invalid zone argument falls back to the device zone without throwing', () => {
  const saved = process.env.TZ;
  try {
    process.env.TZ = CT;
    assert.equal(localizeUtcInText('at 18:30 UTC', AT, 'Not/AZone'), 'at 12:30 PM CST');
  } finally {
    if (saved === undefined) delete process.env.TZ; else process.env.TZ = saved;
  }
});

test('a UTC time after a written date converts as one instant, never against the message date', () => {
  // 2026-12-15 02:00Z is Dec 14, 8:00 PM Central, the same day as the context.
  assert.equal(localizeUtcInText('due 2026-12-15 02:00 UTC', AT, CT), 'due 8:00 PM CST');
  assert.equal(localizeUtcInText('due 2026-12-15 02:00:00Z', AT, CT), 'due 8:00 PM CST');
  assert.equal(localizeUtcInText('due 2026-12-16 02:00 UTC', AT, CT), 'due Dec 15, 8:00 PM CST');
  // Other written dates are not parsed: the time is left alone rather than garbled.
  for (const text of ['Dec 15 02:00 UTC', 'Dec 15, 2026 02:00 UTC', 'on 12/15 02:00 UTC', 'due 2026-13-15 02:00 UTC']) {
    assert.equal(localizeUtcInText(text, AT, CT), text);
  }
});

test('an explicit offset after UTC is left alone', () => {
  for (const text of ['10:00 UTC+5', '10:00 UTC-05:00 window', '10:00Z+2']) {
    assert.equal(localizeUtcInText(text, AT, CT), text);
  }
});

test('a range with one UTC marker is left alone, a fully marked range converts both ends', () => {
  for (const text of ['range 18:00–19:00 UTC', 'range 18:00 – 19:00 UTC', 'range 18:00—19:00 UTC', '18:00-19:00 UTC', '02:30-06:15Z']) {
    assert.equal(localizeUtcInText(text, AT, CT), text);
  }
  assert.equal(localizeUtcInText('18:00 UTC–19:00 UTC', AT, CT), '12:00 PM CST–1:00 PM CST');
  assert.equal(localizeUtcInText('Deploy - 18:30 UTC', AT, CT), 'Deploy - 12:30 PM CST');
});

// Round-2 QA probes. A clock that follows a date, a relative day, or the first end of a
// range written without a marker cannot be converted safely, so it is left exactly as written.
const LEFT_ALONE = [
  'Dec 15 at 02:00 UTC', '2026-12-15 at 02:00 UTC', 'on 2026-12-15, 02:00 UTC', '15 Dec 02:00 UTC',
  '15 Dec 2026 02:00 UTC', 'Dec 15th 02:00 UTC', 'DEC 15 02:00 UTC', '15.12.2026 02:00 UTC',
  'December 15, 2026 at 02:00 UTC', '15th of December 02:00 UTC', '2026/12/15 02:00 UTC',
  '18:00 to 19:00 UTC', 'between 18:00 and 19:00 UTC', '18:00 -- 19:00 UTC', '18:00~19:00 UTC',
  '18:00 until 19:00 UTC', '10:00 UTC +5', '10:00 UTC -05:00',
  'tomorrow 02:00 UTC', 'tomorrow at 02:00 UTC', 'today 18:30 UTC', 'yesterday at 18:30 UTC', 'Tue 02:00 UTC', 'on Friday at 18:30 UTC',
];

test('probe table: forms that would pair a written date or day with a shifted time are left alone', () => {
  for (const text of LEFT_ALONE) assert.equal(localizeUtcInText(text, AT, CT), text, text);
});

test('probe table: marked ranges and slash pairs convert both ends', () => {
  assert.equal(localizeUtcInText('18:30 UTC/19:30 UTC', AT, CT), '12:30 PM CST/1:30 PM CST');
  assert.equal(localizeUtcInText('18:00 UTC to 19:00 UTC', AT, CT), '12:00 PM CST to 1:00 PM CST');
  assert.equal(localizeUtcInText('18:00Z–19:00Z', AT, CT), '12:00 PM CST–1:00 PM CST');
});

test('probe table: a date far enough back, or on another line, does not block a later clock', () => {
  assert.equal(localizeUtcInText('Released 2026-12-01 and nothing else happened for a long while, then at 18:30 UTC we met', AT, CT),
    'Released 2026-12-01 and nothing else happened for a long while, then at 12:30 PM CST we met');
  assert.equal(localizeUtcInText('Due 2026-12-15\nat 18:30 UTC', AT, CT), 'Due 2026-12-15\nat 12:30 PM CST');
  assert.equal(localizeUtcInText('we may start at 18:30 UTC', AT, CT), 'we may start at 12:30 PM CST');
  assert.equal(localizeUtcInText('Market opens at 18:30 UTC', AT, CT), 'Market opens at 12:30 PM CST');
});

// Hermes and JavaScriptCore name a zone without a US abbreviation just "GMT" where Node
// says "GMT+5:30". Simulate the engine and require the offset to be filled in.
function withBareGmtNames<T>(fn: () => T): T {
  const original = Intl.DateTimeFormat.prototype.formatToParts;
  Intl.DateTimeFormat.prototype.formatToParts = function patched(this: Intl.DateTimeFormat, date?: Date | number) {
    return original.call(this, date).map((part) => (part.type === 'timeZoneName' && /^(GMT|UTC)[+-]/.test(part.value) ? { ...part, value: 'GMT' } : part));
  };
  try { return fn(); } finally { Intl.DateTimeFormat.prototype.formatToParts = original; }
}

test('a bare GMT zone name from the engine gets the real offset appended', () => {
  withBareGmtNames(() => {
    assert.equal(localizeUtcInText('at 18:30 UTC', AT, 'Asia/Kolkata'), 'at 12:00 AM GMT+5:30');
    assert.equal(localizeUtcInText('at 18:30 UTC', AT, 'Asia/Kathmandu'), 'at 12:15 AM GMT+5:45');
    assert.equal(localizeUtcInText('at 18:30 UTC', AT, 'Asia/Tokyo'), 'at 3:30 AM GMT+9');
    assert.equal(localizeUtcInText('at 18:30 UTC', AT, 'Europe/Paris'), 'at 7:30 PM GMT+1');
    assert.equal(localizeUtcInText('at 18:30 UTC', AT, 'America/Sao_Paulo'), 'at 3:30 PM GMT-3');
    assert.equal(localizeUtcInText('at 18:30 UTC', '2027-01-10T20:00:00Z', 'America/St_Johns'), 'at 3:00 PM GMT-3:30');
  });
});

test('a bare GMT or UTC name at a zero offset is left as the engine gave it', () => {
  withBareGmtNames(() => {
    assert.equal(localizeUtcInText('at 18:30 UTC', AT, 'UTC'), 'at 6:30 PM UTC');
    assert.equal(localizeUtcInText('at 18:30 UTC', AT, 'Europe/London'), 'at 6:30 PM GMT');
  });
});

test('an engine that already names the offset is not changed', () => {
  assert.equal(localizeUtcInText('at 18:30 UTC', AT, 'Asia/Kolkata'), 'at 12:00 AM GMT+5:30');
});

// Round-4 QA: more written-date shapes, invalid seconds, and text that came before the segment.
const MORE_LEFT_ALONE = [
  '15-12-2026 02:00 UTC', '12-15-2026 02:00 UTC', '2026.12.15 02:00 UTC', 'the 15th at 02:00 UTC', 'on the 15th, 02:00 UTC',
  '15-Dec-2026 02:00 UTC', 'Dec-15 02:00 UTC', '15-Dec 02:00 UTC', '20261215 02:00 UTC', 'Weds 02:00 UTC', 'Wednesday at 02:00 UTC',
  '18:30:99 UTC', '18:30:60Z',
];

test('round-4 probe table: more date shapes and invalid seconds are left alone', () => {
  for (const text of MORE_LEFT_ALONE) assert.equal(localizeUtcInText(text, AT, CT), text, text);
  assert.equal(localizeUtcInText('at 18:30:59 UTC', AT, CT), 'at 12:30 PM CST');
});

test('text that came before the segment on the same line counts as context', () => {
  // The segment is what a renderer sees after the date node: the check must look at `before`.
  assert.equal(localizeUtcInText('02:00 UTC', AT, CT, 'Dec 15 at '), '02:00 UTC');
  assert.equal(localizeUtcInText('19:00 UTC', AT, CT, '18:00 to '), '19:00 UTC');
  assert.equal(localizeUtcInText('19:00 UTC', AT, CT, '18:00 UTC to '), '1:00 PM CST');
  assert.equal(localizeUtcInText('18:30 UTC', AT, CT, 'ok '), '12:30 PM CST');
  assert.equal(localizeUtcInText('18:30 UTC', AT, CT, 'Dec 15\nok '), '12:30 PM CST');
  // A preceding word character or colon still blocks a match that starts the segment.
  assert.equal(localizeUtcInText('18:30 UTC', AT, CT, 'v1.'), '18:30 UTC');
  assert.equal(localizeUtcInText('18:30 UTC', AT, CT), '12:30 PM CST');
});

test('isDateOrRangeStartText accepts dates, relative days and a trailing bare clock only', () => {
  for (const text of ['Dec 15', '2026-12-15', 'Tue', 'tomorrow', '18:00', 'From 18:00']) assert.equal(isDateOrRangeStartText(text), true, text);
  for (const text of ['Deploy payments service', '18:00 UTC', 'ok', '']) assert.equal(isDateOrRangeStartText(text), false, text);
});
