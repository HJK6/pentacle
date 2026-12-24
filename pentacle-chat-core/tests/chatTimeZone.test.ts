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

test('a prose colon after a marked UTC time is punctuation, not a clock suffix', () => {
  const context = '2026-12-23T10:00:00Z';
  const cases = [
    ['about 2026-12-23T07:05Z: the list', 'about 1:05 AM CST: the list'],
    ['about **2026-12-23T07:05Z: the list**', 'about **1:05 AM CST: the list**'],
    ['about 07:05 UTC: the list', 'about 1:05 AM CST: the list'],
    ['Dec 23 at 07:05Z: the list', 'Dec 23, 1:05 AM CST: the list'],
    ['window 07:05Z–08:05Z: the list', 'window 1:05 AM CST–2:05 AM CST: the list'],
    ['Dec 23 07:05–08:05 UTC: the list', 'Dec 23, 1:05 AM CST–2:05 AM CST: the list'],
  ];
  for (const [text, expected] of cases) assert.equal(localizeUtcInText(text, context, CT), expected, text);
  for (const text of [
    'about 2026-12-23T07:05Z:12',
    'about 07:05 UTC:12',
    'Dec 23 at 07:05Z:12',
    'window 07:05–08:05Z:12',
    'Dec 23 07:05–08:05 UTC:12',
  ]) assert.equal(localizeUtcInText(text, context, CT), text, text);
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
  // Numeric written dates are not parsed: the time is left alone rather than garbled.
  for (const text of ['on 12/15 02:00 UTC', 'due 2026-13-15 02:00 UTC']) {
    assert.equal(localizeUtcInText(text, AT, CT), text);
  }
});

test('an explicit offset after UTC is left alone', () => {
  for (const text of ['10:00 UTC+5', '10:00 UTC-05:00 window', '10:00Z+2']) {
    assert.equal(localizeUtcInText(text, AT, CT), text);
  }
});

test('a range whose last end is marked converts both ends; a fully marked range converts too', () => {
  assert.equal(localizeUtcInText('range 18:00–19:00 UTC', AT, CT), 'range 12:00 PM CST–1:00 PM CST');
  assert.equal(localizeUtcInText('range 18:00 – 19:00 UTC', AT, CT), 'range 12:00 PM CST – 1:00 PM CST');
  assert.equal(localizeUtcInText('range 18:00—19:00 UTC', AT, CT), 'range 12:00 PM CST—1:00 PM CST');
  assert.equal(localizeUtcInText('18:00-19:00 UTC', AT, CT), '12:00 PM CST-1:00 PM CST');
  assert.equal(localizeUtcInText('02:30-06:15Z', AT, CT), 'Dec 13, 8:30 PM CST-Dec 14, 12:15 AM CST');
  assert.equal(localizeUtcInText('18:00 UTC–19:00 UTC', AT, CT), '12:00 PM CST–1:00 PM CST');
  assert.equal(localizeUtcInText('Deploy - 18:30 UTC', AT, CT), 'Deploy - 12:30 PM CST');
});

// An undated range whose last end is marked: every connector the dated ranges accept, both ends
// on the message's UTC date, in two zones. The first end needs no marker of its own.
test('undated marked ranges convert both ends with every dated-range connector, in two zones', () => {
  const CONTEXT = '2026-12-15T10:17:01Z';
  const cases: Array<[string, string, string]> = [
    ['15:00–16:00Z', '9:00 AM CST–10:00 AM CST', '8:30 PM GMT+5:30–9:30 PM GMT+5:30'],
    ['16:25-17:45Z', '10:25 AM CST-11:45 AM CST', '9:55 PM GMT+5:30-11:15 PM GMT+5:30'],
    ['16:25–17:45 UTC', '10:25 AM CST–11:45 AM CST', '9:55 PM GMT+5:30–11:15 PM GMT+5:30'],
    ['15:00 — 16:00 UTC', '9:00 AM CST — 10:00 AM CST', '8:30 PM GMT+5:30 — 9:30 PM GMT+5:30'],
    ['15:00 -- 16:00 UTC', '9:00 AM CST -- 10:00 AM CST', '8:30 PM GMT+5:30 -- 9:30 PM GMT+5:30'],
    ['15:00~16:00 UTC', '9:00 AM CST~10:00 AM CST', '8:30 PM GMT+5:30~9:30 PM GMT+5:30'],
    ['15:00 → 16:00Z', '9:00 AM CST → 10:00 AM CST', '8:30 PM GMT+5:30 → 9:30 PM GMT+5:30'],
    ['15:00 to 16:00 UTC', '9:00 AM CST to 10:00 AM CST', '8:30 PM GMT+5:30 to 9:30 PM GMT+5:30'],
    ['15:00 until 16:00 UTC', '9:00 AM CST until 10:00 AM CST', '8:30 PM GMT+5:30 until 9:30 PM GMT+5:30'],
    ['15:00 till 16:00 UTC', '9:00 AM CST till 10:00 AM CST', '8:30 PM GMT+5:30 till 9:30 PM GMT+5:30'],
    ['15:00 through 16:00 UTC', '9:00 AM CST through 10:00 AM CST', '8:30 PM GMT+5:30 through 9:30 PM GMT+5:30'],
    ['15:00 thru 16:00 UTC', '9:00 AM CST thru 10:00 AM CST', '8:30 PM GMT+5:30 thru 9:30 PM GMT+5:30'],
    ['no heavy work 15:00–16:00Z today', 'no heavy work 9:00 AM CST–10:00 AM CST today', 'no heavy work 8:30 PM GMT+5:30–9:30 PM GMT+5:30 today'],
    // The start carries its date when its device-zone day is not the message's; the end only when its day differs from the start's, as on a dated range.
    ['02:00–03:00Z', 'Dec 14, 8:00 PM CST–9:00 PM CST', '7:30 AM GMT+5:30–8:30 AM GMT+5:30'],
    // An end before the start is the next UTC day.
    ['23:00–01:00Z', '5:00 PM CST–7:00 PM CST', 'Dec 16, 4:30 AM GMT+5:30–6:30 AM GMT+5:30'],
    // An end on another day than the start carries its date.
    ['20:00–07:00Z', '2:00 PM CST–Dec 16, 1:00 AM CST', 'Dec 16, 1:30 AM GMT+5:30–12:30 PM GMT+5:30'],
    // Both ends marked, with every connector the first end may carry its own marker.
    ['15:00Z-16:00Z', '9:00 AM CST-10:00 AM CST', '8:30 PM GMT+5:30-9:30 PM GMT+5:30'],
    ['16:25Z-17:45Z', '10:25 AM CST-11:45 AM CST', '9:55 PM GMT+5:30-11:15 PM GMT+5:30'],
    ['16:25 UTC-17:45 UTC', '10:25 AM CST-11:45 AM CST', '9:55 PM GMT+5:30-11:15 PM GMT+5:30'],
    ['15:00Z–16:00Z', '9:00 AM CST–10:00 AM CST', '8:30 PM GMT+5:30–9:30 PM GMT+5:30'],
    ['15:00 UTC to 16:00 UTC', '9:00 AM CST to 10:00 AM CST', '8:30 PM GMT+5:30 to 9:30 PM GMT+5:30'],
    ['15:00Z -- 16:00Z', '9:00 AM CST -- 10:00 AM CST', '8:30 PM GMT+5:30 -- 9:30 PM GMT+5:30'],
  ];
  for (const [text, chicago, kolkata] of cases) {
    assert.equal(localizeUtcInText(text, CONTEXT, CT), chicago, text);
    assert.equal(localizeUtcInText(text, CONTEXT, KO), kolkata, text);
  }
});

test('a marked clock followed by a connector and a number that is not a clock converts as on main, in two zones', () => {
  const CONTEXT = '2026-12-15T10:17:01Z';
  const cases: Array<[string, string, string]> = [
    ['12:00Z – 79%, 13:00Z – 81%', '6:00 AM CST – 79%, 7:00 AM CST – 81%', '5:30 PM GMT+5:30 – 79%, 6:30 PM GMT+5:30 – 81%'],
    ['restart 12:20Z - 2 builds live', 'restart 6:20 AM CST - 2 builds live', 'restart 5:50 PM GMT+5:30 - 2 builds live'],
    ['burn check 12:00 UTC - 79 percent', 'burn check 6:00 AM CST - 79 percent', 'burn check 5:30 PM GMT+5:30 - 79 percent'],
    ['at 15:00 UTC to 20 users', 'at 9:00 AM CST to 20 users', 'at 8:30 PM GMT+5:30 to 20 users'],
    ['12:00Z → 3 seats', '6:00 AM CST → 3 seats', '5:30 PM GMT+5:30 → 3 seats'],
  ];
  for (const [text, chicago, kolkata] of cases) {
    assert.equal(localizeUtcInText(text, CONTEXT, CT), chicago, text);
    assert.equal(localizeUtcInText(text, CONTEXT, KO), kolkata, text);
  }
});

test('undated marked ranges keep the never-a-wrong-day guards', () => {
  const CONTEXT = '2026-12-15T10:17:01Z';
  for (const text of [
    'tomorrow 15:00–16:00Z', 'tonight 15:00–16:00 UTC', 'Tue 15:00–16:00Z', 'on Friday at 15:00–16:00 UTC', 'today 15:00–16:00Z',
    '2026-12-15 15:00–16:00 UTC', '15.12.2026 15:00–16:00Z', 'on the 15th, 15:00–16:00Z',
    'between 15:00 and 16:00 UTC', '15:00–16:00 UTC+5', '15:00–16:00 UTC +5', '25:00–26:00Z', '15:00–16:61Z', '15:00–16:00:99Z',
    'at 14:00–15:00–16:00Z', '15:00 UTC-05:00', 'v1.15:00–16:00Z', 'see /15:00–16:00Z', '15:00–16:00',
    // A marked first end whose far end has no marker is a range left as written, as on a dated range, not a single clock.
    '15:00Z – 16:00', '15:00 UTC to 16:00', '15:00Z until 16:00 UTC+5',
  ]) assert.equal(localizeUtcInText(text, CONTEXT, CT), text, text);
  // Code, URLs and a start split into an earlier node stay as written.
  assert.equal(localizeUtcInText('`15:00–16:00Z`', CONTEXT, CT), '`15:00–16:00Z`');
  assert.equal(localizeUtcInText('https://x.test/a?t=15:00–16:00Z', CONTEXT, CT), 'https://x.test/a?t=15:00–16:00Z');
  assert.equal(localizeUtcInText('–16:00Z', CONTEXT, CT, '15:00'), '–16:00Z');
  // A written-date phrase earlier on the line holds a later range, as it holds a later clock.
  assert.equal(localizeUtcInText('Dec 15 at 02:00 UTC, then 15:00–16:00Z', AT, CT), 'Dec 14, 8:00 PM CST, then 15:00–16:00Z');
});

// Round-2 QA probes. A clock that follows a date, a relative day, or the first end of a
// range written without a marker cannot be converted safely, so it is left exactly as written.
const LEFT_ALONE = [
  '2026-12-15 at 02:00 UTC', 'on 2026-12-15, 02:00 UTC', '15.12.2026 02:00 UTC', '2026/12/15 02:00 UTC',
  'between 18:00 and 19:00 UTC', '10:00 UTC +5', '10:00 UTC -05:00',
  'tomorrow 02:00 UTC', 'tomorrow at 02:00 UTC', 'today 18:30 UTC', 'yesterday at 18:30 UTC', 'Tue 02:00 UTC', 'on Friday at 18:30 UTC',
];

test('probe table: forms that would pair a written date or day with a shifted time are left alone', () => {
  for (const text of LEFT_ALONE) assert.equal(localizeUtcInText(text, AT, CT), text, text);
});

test('probe table: marked ranges and slash pairs convert both ends', () => {
  assert.equal(localizeUtcInText('18:00 to 19:00 UTC', AT, CT), '12:00 PM CST to 1:00 PM CST');
  assert.equal(localizeUtcInText('18:00 -- 19:00 UTC', AT, CT), '12:00 PM CST -- 1:00 PM CST');
  assert.equal(localizeUtcInText('18:00~19:00 UTC', AT, CT), '12:00 PM CST~1:00 PM CST');
  assert.equal(localizeUtcInText('18:00 until 19:00 UTC', AT, CT), '12:00 PM CST until 1:00 PM CST');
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

// Operator 2026-12-14: a written date and a UTC clock are one moment, so the whole phrase is
// rewritten in the device zone and always carries its date.
const KO = 'Asia/Kolkata';
const DAY_CT = 'Dec 14, 8:00 PM CST';
const DAY_KO = 'Dec 15, 7:30 AM GMT+5:30';

test('a written date and UTC clock convert together as one instant, always dated', () => {
  const cases: Array<[string, string, string]> = [
    ['Dec 15 at 02:00 UTC', DAY_CT, DAY_KO],
    ['Dec 15 02:00 UTC', DAY_CT, DAY_KO],
    ['Dec 15, 02:00 UTC', DAY_CT, DAY_KO],
    ['Dec 15, at 02:00 UTC', DAY_CT, DAY_KO],
    ['Dec. 15 @ 02:00Z', DAY_CT, DAY_KO],
    ['December 15th at 02:00:00 UTC', DAY_CT, DAY_KO],
    ['DEC 15 02:00UTC', DAY_CT, DAY_KO],
    ['15 Dec 02:00 UTC', DAY_CT, DAY_KO],
    ['15th of December at 02:00 UTC', DAY_CT, DAY_KO],
    ['15 Dec 2026 02:00 UTC', 'Dec 14, 2026, 8:00 PM CST', 'Dec 15, 2026, 7:30 AM GMT+5:30'],
    ['15 Dec, 2026 at 02:00 UTC', 'Dec 14, 2026, 8:00 PM CST', 'Dec 15, 2026, 7:30 AM GMT+5:30'],
    ['Dec 15, 2026 at 02:00 UTC', 'Dec 14, 2026, 8:00 PM CST', 'Dec 15, 2026, 7:30 AM GMT+5:30'],
    ['December 15 2026 02:00Z', 'Dec 14, 2026, 8:00 PM CST', 'Dec 15, 2026, 7:30 AM GMT+5:30'],
    ['Tue Dec 15 at 02:00 UTC', 'Mon, Dec 14, 8:00 PM CST', 'Tue, Dec 15, 7:30 AM GMT+5:30'],
    ['Tuesday, Dec 15 at 02:00 UTC', 'Mon, Dec 14, 8:00 PM CST', 'Tue, Dec 15, 7:30 AM GMT+5:30'],
    ['Tue. 15 Dec 2026 02:00 UTC', 'Mon, Dec 14, 2026, 8:00 PM CST', 'Tue, Dec 15, 2026, 7:30 AM GMT+5:30'],
  ];
  for (const [text, ct, ko] of cases) {
    assert.equal(localizeUtcInText(`Freeze ${text}, then ship.`, AT, CT), `Freeze ${ct}, then ship.`, text);
    assert.equal(localizeUtcInText(`Freeze ${text}, then ship.`, AT, KO), `Freeze ${ko}, then ship.`, text);
  }
  // The operator's own sentence, and a date on the message's own day still shows its date.
  assert.equal(localizeUtcInText('why is the filter leaving Dec 15 at 02:00 UTC?', AT, CT), `why is the filter leaving ${DAY_CT}?`);
  assert.equal(localizeUtcInText('Dec 14 at 22:00 UTC', AT, CT), 'Dec 14, 4:00 PM CST');
});

test('date phrases at UTC midnight edges land on the right device-zone day', () => {
  assert.equal(localizeUtcInText('Dec 15 at 00:00 UTC', AT, CT), 'Dec 14, 6:00 PM CST');
  assert.equal(localizeUtcInText('Dec 15 at 00:00 UTC', AT, KO), 'Dec 15, 5:30 AM GMT+5:30');
  assert.equal(localizeUtcInText('Dec 14 at 23:59 UTC', AT, CT), 'Dec 14, 5:59 PM CST');
  assert.equal(localizeUtcInText('Dec 14 at 23:59 UTC', AT, KO), 'Dec 15, 5:29 AM GMT+5:30');
  assert.equal(localizeUtcInText('Dec 15 at 06:00 UTC', AT, CT), 'Dec 15, 12:00 AM CST');
  assert.equal(localizeUtcInText('Dec 15 at 05:59 UTC', AT, CT), 'Dec 14, 11:59 PM CST');
  assert.equal(localizeUtcInText('Dec 15 at 02:00 UTC', AT, 'UTC'), 'Dec 15, 2:00 AM UTC');
  assert.equal(localizeUtcInText('Dec 31, 2026 at 23:30 UTC', AT, KO), 'Jan 1, 2027, 5:00 AM GMT+5:30');
  assert.equal(localizeUtcInText('Jan 1, 2027 at 02:00 UTC', AT, CT), 'Dec 31, 2026, 8:00 PM CST');
});

test('a missing year resolves to the year nearest the message, across the new year', () => {
  const lateDec = '2026-12-31T20:00:00Z';
  const earlyJan = '2027-01-01T03:00:00Z';
  assert.equal(localizeUtcInText('Jan 1 at 02:00 UTC', lateDec, CT), 'Dec 31, 8:00 PM CST');
  assert.equal(localizeUtcInText('Jan 1 at 02:00 UTC', lateDec, KO), 'Jan 1, 7:30 AM GMT+5:30');
  // 2027-01-01 is a Friday and 2026-01-01 a Thursday: the weekday proves which year was chosen.
  assert.equal(localizeUtcInText('Fri Jan 1 at 02:00 UTC', lateDec, CT), 'Thu, Dec 31, 8:00 PM CST');
  assert.equal(localizeUtcInText('Thu Jan 1 at 02:00 UTC', lateDec, CT), 'Thu Jan 1 at 02:00 UTC');
  assert.equal(localizeUtcInText('Thu Dec 31 at 23:00 UTC', earlyJan, CT), 'Thu, Dec 31, 5:00 PM CST');
  assert.equal(localizeUtcInText('Thu Dec 31 at 23:00 UTC', earlyJan, KO), 'Fri, Jan 1, 4:30 AM GMT+5:30');
});

test('a range on a written date converts both ends; a bare second end leaves the phrase alone', () => {
  assert.equal(localizeUtcInText('Dec 15 02:00–03:00 UTC', AT, CT), 'Dec 14, 8:00 PM CST–9:00 PM CST');
  assert.equal(localizeUtcInText('Dec 15 02:00–03:00 UTC', AT, KO), 'Dec 15, 7:30 AM GMT+5:30–8:30 AM GMT+5:30');
  assert.equal(localizeUtcInText('Dec 15 at 02:00 UTC to 03:00 UTC', AT, CT), 'Dec 14, 8:00 PM CST to 9:00 PM CST');
  assert.equal(localizeUtcInText('Dec 15 05:30 - 06:30 UTC', AT, CT), 'Dec 14, 11:30 PM CST - Dec 15, 12:30 AM CST');
  // An end before the start is the next UTC day.
  assert.equal(localizeUtcInText('Dec 15 23:00 until 01:00 UTC', AT, CT), 'Dec 15, 5:00 PM CST until 7:00 PM CST');
  // Two dated ends convert separately.
  assert.equal(localizeUtcInText('Dec 15 02:00 UTC to Dec 16 03:00 UTC', AT, CT), 'Dec 14, 8:00 PM CST to Dec 15, 9:00 PM CST');
  for (const text of ['Dec 15 at 02:00 UTC to 03:00', 'Dec 15 at 02:00 UTC – 03:00 tomorrow']) {
    assert.equal(localizeUtcInText(text, AT, CT), text, text);
  }
});

test('an impossible date, clock or weekday leaves the whole phrase as written', () => {
  for (const text of [
    'Feb 30 at 02:00 UTC', 'Dec 32 at 02:00 UTC', 'Dec 15 at 24:00 UTC', 'Dec 15 at 02:61 UTC', 'Dec 15 at 02:00:60 UTC',
    'Mon Dec 15 at 02:00 UTC', 'Monday, 15 Dec 2026 02:00 UTC', 'Dec 15 at 02:00 UTC+5', 'Dec 15 at 02:00 UTC +5',
  ]) assert.equal(localizeUtcInText(text, AT, CT), text, text);
});

test('a weekday written before an ISO date-time is checked and rewritten with it', () => {
  assert.equal(localizeUtcInText('Tue 2026-12-15T02:00Z', AT, CT), 'Mon, Dec 14, 8:00 PM CST');
  assert.equal(localizeUtcInText('Tue, 2026-12-15 02:00 UTC', AT, KO), 'Tue, Dec 15, 7:30 AM GMT+5:30');
  assert.equal(localizeUtcInText('on Tuesday 2026-12-15T02:00:00Z', AT, CT), 'on Mon, Dec 14, 8:00 PM CST');
  assert.equal(localizeUtcInText('Mon 2026-12-15T02:00Z', AT, CT), 'Mon 2026-12-15T02:00Z');
});

test('date phrases stay as written in code, URLs, numeric and relative forms, and across pieces', () => {
  for (const text of [
    'run `Dec 15 at 02:00 UTC` now', 'see https://x.test/Dec%2015?at=02:00Z ok', '15-12-2026 02:00 UTC', '12/15 02:00 UTC',
    '15-Dec-2026 02:00 UTC', 'Dec-15 02:00 UTC', 'the 15th at 02:00 UTC', 'tomorrow 02:00 UTC', 'Tue 02:00 UTC',
    'Dec 15 02:00 to 03:00', 'Dec 15–16 02:00 UTC',
  ]) assert.equal(localizeUtcInText(text, AT, CT), text, text);
  // A date in an earlier node (`Dec 15 at **02:00 UTC**`) cannot be rewritten from here.
  assert.equal(localizeUtcInText('02:00 UTC', AT, CT, 'Dec 15 at '), '02:00 UTC');
  assert.equal(localizeUtcInText(' at 02:00 UTC', AT, CT, 'Dec 15'), ' at 02:00 UTC');
});

// Spec QA round 1.
test('a relative day or weekday before the phrase, outside its own prefix, leaves it as written', () => {
  for (const text of ['Tuesday — Dec 15 at 02:00 UTC', 'tomorrow, Dec 15 at 02:00 UTC', 'Tue (Dec 15) 02:00 UTC', 'Tue: 2026-12-15T02:00Z', 'tomorrow 2026-12-15T02:00Z']) {
    assert.equal(localizeUtcInText(text, AT, CT), text, text);
  }
  assert.equal(localizeUtcInText('Dec 15 at 02:00 UTC', AT, CT, 'Tue '), 'Dec 15 at 02:00 UTC');
  assert.equal(localizeUtcInText('Dec 15 at 02:00 UTC', AT, CT, 'tomorrow — '), 'Dec 15 at 02:00 UTC');
});

test('a later clock on the line is checked against the written date, not the rewritten one', () => {
  assert.equal(localizeUtcInText('Dec 15 at 02:00 UTC, then 03:00 UTC', AT, CT), 'Dec 14, 8:00 PM CST, then 03:00 UTC');
  assert.equal(localizeUtcInText('Tue Dec 15 at 02:00 UTC, then 03:00 UTC', AT, KO), 'Tue, Dec 15, 7:30 AM GMT+5:30, then 03:00 UTC');
});

test('Feb 29 converts only in a year that has it', () => {
  assert.equal(localizeUtcInText('Feb 29 at 02:00 UTC', AT, CT), 'Feb 29 at 02:00 UTC');
  assert.equal(localizeUtcInText('Feb 29 at 02:00 UTC', '2028-02-28T12:00:00Z', CT), 'Feb 28, 8:00 PM CST');
  assert.equal(localizeUtcInText('Feb 29, 2027 at 02:00 UTC', AT, CT), 'Feb 29, 2027 at 02:00 UTC');
});

test('a clock is never read as the year', () => {
  assert.equal(localizeUtcInText('Dec 15 20:00 UTC', AT, CT), 'Dec 15, 2:00 PM CST');
  assert.equal(localizeUtcInText('Dec 15 2026 20:00 UTC', AT, CT), 'Dec 15, 2026, 2:00 PM CST');
});

test('an overnight range at the end of a month and year moves the end to the next day', () => {
  const lateDec = '2026-12-31T20:00:00Z';
  assert.equal(localizeUtcInText('Dec 31 23:00 to 01:00 UTC', lateDec, CT), 'Dec 31, 5:00 PM CST to 7:00 PM CST');
  assert.equal(localizeUtcInText('Dec 31 23:00 to 01:00 UTC', lateDec, KO), 'Jan 1, 4:30 AM GMT+5:30 to 6:30 AM GMT+5:30');
  assert.equal(localizeUtcInText('Dec 31, 2026 23:00–01:00 UTC', lateDec, KO), 'Jan 1, 2027, 4:30 AM GMT+5:30–6:30 AM GMT+5:30');
  assert.equal(localizeUtcInText('Nov 30 23:30 to 00:30 UTC', '2026-11-30T12:00:00Z', 'UTC'), 'Nov 30, 11:30 PM UTC to Dec 1, 12:30 AM UTC');
});

// Spec QA round 2: a long phrase must not push its date out of a later clock's check.
test('a later clock or range end after a long date phrase still belongs to that date', () => {
  const early = '2026-12-10T12:00:00Z';
  assert.equal(localizeUtcInText('Tuesday, December 15, 2026 at 02:00 UTC, then 03:00 UTC', early, CT), 'Mon, Dec 14, 2026, 8:00 PM CST, then 03:00 UTC');
  assert.equal(localizeUtcInText('Tuesday, December 15, 2026 at 02:00 UTC, then 03:00 UTC', early, KO), 'Tue, Dec 15, 2026, 7:30 AM GMT+5:30, then 03:00 UTC');
  assert.equal(localizeUtcInText('December 15, 2026 at 22:00 UTC until 03:00 UTC', early, CT), 'Dec 15, 2026, 4:00 PM CST until 9:00 PM CST');
  assert.equal(localizeUtcInText('December 15, 2026 at 22:00 UTC until 03:00 UTC', early, KO), 'Dec 16, 2026, 3:30 AM GMT+5:30 until 8:30 AM GMT+5:30');
  // A phrase left as written (wrong weekday) still holds back the later clock; a new line does not.
  assert.equal(localizeUtcInText('Monday, December 15, 2026 at 02:00 UTC, then a long pause and 03:00 UTC', early, CT), 'Monday, December 15, 2026 at 02:00 UTC, then a long pause and 03:00 UTC');
  assert.equal(localizeUtcInText('December 15, 2026 at 02:00 UTC\nthen 18:30 UTC', AT, CT), 'Dec 14, 2026, 8:00 PM CST\nthen 12:30 PM CST');
});

// Final QA round 1.
test('a code span, URL or long earlier node does not release a later clock from the phrase before it', () => {
  assert.equal(localizeUtcInText('Dec 15 at 02:00 UTC, see `a-much-longer-inline-code-span-here-xx` then 03:00 UTC', AT, CT),
    'Dec 14, 8:00 PM CST, see `a-much-longer-inline-code-span-here-xx` then 03:00 UTC');
  assert.equal(localizeUtcInText('Dec 15 at 02:00 UTC, see https://example.com/a/very/long/path/to/some/page then 03:00 UTC', AT, KO),
    'Dec 15, 7:30 AM GMT+5:30, see https://example.com/a/very/long/path/to/some/page then 03:00 UTC');
  assert.equal(localizeUtcInText('then 03:00 UTC', AT, CT, `Dec 15 at 02:00 UTC ${'and a long aside '.repeat(5)}`), 'then 03:00 UTC');
  // A new line still ends the hold.
  assert.equal(localizeUtcInText('Dec 15 at 02:00 UTC `x`\nthen 18:30 UTC', AT, CT), 'Dec 14, 8:00 PM CST `x`\nthen 12:30 PM CST');
});

test('ISO date-times stay case-sensitive; a weekday before them matches in any case', () => {
  for (const text of ['2026-12-15 02:00 utc', '2026-12-15t02:00z']) assert.equal(localizeUtcInText(text, AT, CT), text, text);
  assert.equal(localizeUtcInText('TUE 2026-12-15T02:00Z', AT, CT), 'Mon, Dec 14, 8:00 PM CST');
  assert.equal(localizeUtcInText('tuesday 2026-12-15T02:00Z', AT, CT), 'Mon, Dec 14, 8:00 PM CST');
});

// Sentences agents wrote on 2026-12-23, with the UTC time left as written because a day word stood near it.
const NEAR_AT = '2026-12-23T23:45Z';
const LA = 'America/Los_Angeles';
const NEAR_DAY_WORD: Array<[text: string, chicago: string, losAngeles: string, kolkata: string]> = [
  ["I'll give you the date in tonight's update at 2026-12-24T03:00Z.", 'Wed, Dec 23, 9:00 PM CST', 'Wed, Dec 23, 7:00 PM PST', 'Thu, Dec 24, 8:30 AM GMT+5:30'],
  // The day word and the reader's day can differ, so the converted time always names its own.
  ['Tomorrow the build starts at 2026-12-24T04:00Z.', 'Wed, Dec 23, 10:00 PM CST', 'Wed, Dec 23, 8:00 PM PST', 'Thu, Dec 24, 9:30 AM GMT+5:30'],
  ['We ship Thursday, window opens 2026-12-24T22:00Z.', 'Thu, Dec 24, 4:00 PM CST', 'Thu, Dec 24, 2:00 PM PST', 'Fri, Dec 25, 3:30 AM GMT+5:30'],
  ['The release window on Thursday evening opens at 2026-12-25T00:45Z.', 'Thu, Dec 24, 6:45 PM CST', 'Thu, Dec 24, 4:45 PM PST', 'Fri, Dec 25, 6:15 AM GMT+5:30'],
  ['Fable accepted the plan today. The report lands at 2026-12-24T02:00Z.', 'Wed, Dec 23, 8:00 PM CST', 'Wed, Dec 23, 6:00 PM PST', 'Thu, Dec 24, 7:30 AM GMT+5:30'],
  ['Tomorrow the build starts Dec 24 at 04:00 UTC.', 'Wed, Dec 23, 10:00 PM CST', 'Wed, Dec 23, 8:00 PM PST', 'Thu, Dec 24, 9:30 AM GMT+5:30'],
  ['The Thursday drill runs Dec 24 05:00–07:00 UTC.', 'Wed, Dec 23, 11:00 PM CST–Thu, Dec 24, 1:00 AM CST', 'Wed, Dec 23, 9:00 PM PST–11:00 PM PST', 'Thu, Dec 24, 10:30 AM GMT+5:30–12:30 PM GMT+5:30'],
];
const ATTACHED_DAY_WORD = [
  'Target today 2026-12-24T01:00Z.', 'tomorrow at 2026-12-24T22:00Z', 'tomorrow, at Dec 24 at 22:00 UTC', 'Thu: 2026-12-24T22:00Z',
  // A range end stays with a start that is left as written.
  'tomorrow 2026-12-24T22:00Z–2026-12-24T23:00Z', 'tomorrow, Dec 24 22:00 UTC to Dec 25 01:00 UTC',
];
const writtenTime = /(?:2026-|Dec )[^.]*(?=\.)/;

test('a full time near an unrelated day word converts with its own weekday and date', () => {
  for (const [text, chicago, losAngeles, kolkata] of NEAR_DAY_WORD) {
    for (const [zone, expected] of [[CT, chicago], [LA, losAngeles], [KO, kolkata]]) {
      assert.equal(localizeUtcInText(text, NEAR_AT, zone), text.replace(writtenTime, expected), text);
    }
  }
  assert.equal(localizeUtcInText('window opens 2026-12-24T22:00Z', NEAR_AT, CT, 'We ship Thursday, '), 'window opens Thu, Dec 24, 4:00 PM CST');
  // Without a day word nothing changes.
  assert.equal(localizeUtcInText('The next phone build is after 2026-12-25T04:00Z.', NEAR_AT, CT), 'The next phone build is after Dec 24, 10:00 PM CST.');
});

test('a day word attached to a full time, and a time in code, stay as written', () => {
  for (const text of [...ATTACHED_DAY_WORD, "tonight's run is `2026-12-24T03:00Z`"]) {
    for (const zone of [CT, LA, KO]) assert.equal(localizeUtcInText(text, NEAR_AT, zone), text, text);
  }
  assert.equal(localizeUtcInText('2026-12-24T22:00Z', NEAR_AT, CT, 'tomorrow at '), '2026-12-24T22:00Z');
});

test('dayWordBlocks keeps a full time as written near any day word', () => {
  const own = (text: string, zone: string) => localizeUtcInText(text, NEAR_AT, zone, '', { dayWordBlocks: true });
  for (const text of [...NEAR_DAY_WORD.map(([near]) => near), ...ATTACHED_DAY_WORD]) for (const zone of [CT, LA, KO]) assert.equal(own(text, zone), text, text);
  assert.equal(own('The next phone build is after 2026-12-25T04:00Z.', CT), 'The next phone build is after Dec 24, 10:00 PM CST.');
  assert.equal(own('Done at 18:30 UTC today', CT), 'Done at 12:30 PM CST today');
});

// A kept range whose day word lies more than the lookback before its end: the end stays with the start.
const KEPT_RANGES = [
  'tomorrow, Dec 24 at 22:00 UTC to Dec 25 01:00 UTC',
  'tomorrow, 2026-12-24T22:00:00Z to 2026-12-25T01:00:00Z',
  'tomorrow, December 24th, 2026 at 22:00:00 UTC through December 25th, 2026 at 01:00:00 UTC',
];

test('the end of a kept range stays as written however far back its day word is', () => {
  for (const rules of [undefined, { dayWordBlocks: false }, { dayWordBlocks: true }]) {
    for (const text of KEPT_RANGES) for (const zone of [CT, LA, KO]) assert.equal(localizeUtcInText(text, NEAR_AT, zone, '', rules), text, text);
    // A later phrase that is not the range's end converts as before.
    const later = `${KEPT_RANGES[0]}; the report lands Dec 26 at 09:00 UTC.`;
    assert.equal(localizeUtcInText(later, NEAR_AT, CT, '', rules), `${KEPT_RANGES[0]}; the report lands Dec 26, 3:00 AM CST.`);
    assert.equal(localizeUtcInText(later, NEAR_AT, KO, '', rules), `${KEPT_RANGES[0]}; the report lands Dec 26, 2:30 PM GMT+5:30.`);
  }
  for (const rules of [undefined, { dayWordBlocks: true }]) {
    // A "to" before a line break still joins the range.
    const broken = 'tomorrow, Dec 24 at 22:00 UTC to\nDec 25 01:00 UTC';
    assert.equal(localizeUtcInText(broken, NEAR_AT, CT, '', rules), broken);
    // A dash that begins a line is a list item, not a range end: every item converts as before.
    const list = (first: string, second: string) => `tomorrow, Dec 24 at 22:00 UTC\n- ${first}: wrap-up\n- ${second}: notes`;
    assert.equal(localizeUtcInText(list('Dec 25 at 01:00 UTC', 'Dec 25 at 02:00 UTC'), NEAR_AT, CT, '', rules), list('Dec 24, 7:00 PM CST', 'Dec 24, 8:00 PM CST'));
    assert.equal(localizeUtcInText(list('Dec 25 at 01:00 UTC', 'Dec 25 at 02:00 UTC'), NEAR_AT, KO, '', rules), list('Dec 25, 6:30 AM GMT+5:30', 'Dec 25, 7:30 AM GMT+5:30'));
  }
  // A day word that is not attached keeps the start only under dayWordBlocks, and then its end too.
  const loose = 'We ship tomorrow; the window is Dec 24 at 22:00 UTC to Dec 25 01:00 UTC.';
  assert.equal(localizeUtcInText(loose, NEAR_AT, CT, '', { dayWordBlocks: true }), loose);
  assert.equal(localizeUtcInText(loose, NEAR_AT, CT), 'We ship tomorrow; the window is Thu, Dec 24, 4:00 PM CST to Dec 24, 7:00 PM CST.');
});

test('datedOnly converts full dates and times and leaves bare clocks as written', () => {
  const dated = (text: string, at?: string) => localizeUtcInText(text, at, CT, '', { datedOnly: true });
  assert.equal(dated('Build lands 2026-12-25T04:00Z', NEAR_AT), 'Build lands Dec 24, 10:00 PM CST');
  assert.equal(dated('Build lands Dec 25 at 04:00 UTC', NEAR_AT), 'Build lands Dec 24, 10:00 PM CST');
  for (const text of ['Build lands 18:30 UTC', 'Quiet 15:00–16:00Z']) assert.equal(dated(text, NEAR_AT), text);
  assert.equal(dated('Build lands 2026-12-25T04:00Z'), 'Build lands 2026-12-25T04:00Z');
});
