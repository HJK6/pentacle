import assert from 'node:assert/strict';
import test from 'node:test';

import { localizeUtcInText } from '../src/index.ts';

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
