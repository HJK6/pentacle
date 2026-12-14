// Rewrites unambiguous UTC times written inside message prose into the
// viewing device's zone. The daemon and agents write UTC; the reader sees
// local time. No zone is configured: with no `timeZone` argument the Intl
// default (the device zone) applies. The argument exists for tests.

// Spans that are never rewritten: fenced code, inline code and URLs.
const PROTECTED = /```[\s\S]*?```|`[^`\n]*`|https?:\/\/[^\s)<>]+/g;

// An ISO date and time, with `T` or a space between them, ending in a UTC
// marker. An explicit offset after the marker (`UTC+5`, `UTC +5`) is not UTC.
const ISO_UTC = /(?<![\w.:/-])(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?(?:Z|\+00:?00|\s?UTC)(?![\w:+-]|\s[+-]\d|\.\d)/g;
// A bare clock time with a UTC marker. Whether the text before it makes the
// conversion unsafe is decided in `unsafeBefore`.
const CLOCK_UTC = /(?<![\w.:-])(\d{1,2}):(\d{2})(?::[0-5]\d)?(?:\s?UTC|Z)(?![\w:+-]|\s[+-]\d|\.\d)/g;

const MONTH = '(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)';
const WEEKDAY = '(?:mon|tue|tues|wed|weds|thu|thur|thurs|fri|sat|sun)(?:day|sday|nesday|rsday|urday)?';
// How far back on the same line the check looks.
const LOOKBACK = 30;
// Written dates and relative days: converting the clock alone would leave the
// written day beside a time that may belong to another day.
const DATE_OR_DAY = new RegExp([
  `\\b${MONTH}\\.?[\\s-]*\\d{1,2}(?:st|nd|rd|th)?\\b`,
  `\\b\\d{1,2}(?:st|nd|rd|th)?[\\s-]+(?:of\\s+)?${MONTH}\\b`,
  '\\b\\d{4}[-/.]\\d{1,2}[-/.]\\d{1,2}\\b',
  '\\b\\d{1,2}[-./]\\d{1,2}(?:[-./]\\d{2,4})?\\b',
  '\\b\\d{1,2}(?:st|nd|rd|th)\\b',
  '\\b(?:19|20)\\d{6}\\b',
  `\\b(?:today|tonight|tomorrow|yesterday|${WEEKDAY})\\b`,
].join('|'), 'i');
// The first end of a range whose second end carries the marker.
const RANGE_START = /\d{1,2}:\d{2}(?::\d{2})?\s*(?:(?:to|and|or|until|till|through|thru)\s+|-{1,2}\s*|\s*[–—~→]\s*)$/i;

// True when `text` is, or ends in, something that makes a later marked clock unsafe to convert
// alone: a written date, a relative day, or a bare clock that may start a range. A caller that
// has to drop most of a long row (table cells) keeps only the pieces this accepts.
export function isDateOrRangeStartText(text: string): boolean {
  return DATE_OR_DAY.test(text) || /\d{1,2}:\d{2}(?::\d{2})?\s*$/.test(text);
}

// True when the text before a marked clock makes converting it alone unsafe.
function unsafeBefore(text: string, at: number): boolean {
  const lineStart = text.lastIndexOf('\n', at - 1) + 1;
  const before = text.slice(Math.max(lineStart, at - LOOKBACK), at);
  if (text[at - 1] === '/' && !/(?:UTC|Z)\/$/.test(before)) return true;
  return RANGE_START.test(before) || DATE_OR_DAY.test(before);
}

type ZoneFormatter = (instant: number, contextInstant: number) => string;

function validZone(timeZone?: string): string | undefined {
  if (!timeZone) return undefined;
  try {
    new Intl.DateTimeFormat('en-US', { timeZone });
    return timeZone;
  } catch {
    return undefined;
  }
}

// Built per call, never cached: a device that changes zone while the app runs
// must not keep formatting in the previous zone.
function makeFormatter(timeZone?: string): ZoneFormatter {
  const zone = validZone(timeZone);
  const clock = new Intl.DateTimeFormat('en-US', {
    timeZone: zone, hour: 'numeric', minute: '2-digit', hour12: true, timeZoneName: 'short',
  });
  const day = new Intl.DateTimeFormat('en-US', { timeZone: zone, year: 'numeric', month: 'short', day: 'numeric' });
  // The zone's wall clock, to the second, read without relying on a zone name.
  const wall = new Intl.DateTimeFormat('en-US', {
    timeZone: zone, hour12: false, year: 'numeric', month: 'numeric', day: 'numeric',
    hour: 'numeric', minute: 'numeric', second: 'numeric',
  });
  // Hermes and JavaScriptCore name a zone without a US abbreviation just "GMT"
  // (Node says "GMT+5:30"). Fill the real offset in when the name carries none.
  const zoneName = (instant: number, name: string) => {
    if (name !== 'GMT' && name !== 'UTC') return name;
    const fields: Record<string, number> = {};
    for (const part of wall.formatToParts(instant)) if (part.type !== 'literal') fields[part.type] = Number(part.value);
    const seconds = Math.floor(instant / 1000) * 1000;
    const local = Date.UTC(fields.year, fields.month - 1, fields.day, fields.hour % 24, fields.minute, fields.second);
    const minutes = Math.round((local - seconds) / 60000);
    if (!Number.isFinite(minutes) || minutes === 0) return name;
    const sign = minutes < 0 ? '-' : '+';
    const hours = Math.floor(Math.abs(minutes) / 60);
    const rest = Math.abs(minutes) % 60;
    return `GMT${sign}${hours}${rest ? `:${String(rest).padStart(2, '0')}` : ''}`;
  };
  const dayKey = (instant: number) => {
    const parts = day.formatToParts(instant);
    return parts.map((part) => part.value).join('');
  };
  return (instant, contextInstant) => {
    const parts = clock.formatToParts(instant);
    const part = (type: string) => parts.find((p) => p.type === type)?.value || '';
    const time = `${part('hour')}:${part('minute')} ${part('dayPeriod').toUpperCase()} ${zoneName(instant, part('timeZoneName'))}`;
    if (dayKey(instant) === dayKey(contextInstant)) return time;
    const dayParts = day.formatToParts(instant);
    const month = dayParts.find((p) => p.type === 'month')?.value || '';
    const date = dayParts.find((p) => p.type === 'day')?.value || '';
    return `${month} ${date}, ${time}`;
  };
}

function inRange(hour: number, minute: number) {
  return hour >= 0 && hour <= 23 && minute >= 0 && minute <= 59;
}

// `before` is text that sits before `text` on the same line but was split off by the
// caller (for example an earlier inline node). It is matched as context only and never
// rewritten: matches that start inside it are left as they are.
function convertSegment(text: string, before: string, contextInstant: number, format: () => ZoneFormatter): string {
  const boundary = before.length;
  const iso = (before + text).replace(ISO_UTC, (match, y, mo, d, h, mi, s, offset: number) => {
    if (offset < boundary) return match;
    const hour = Number(h);
    const minute = Number(mi);
    if (!inRange(hour, minute) || Number(s || 0) > 59) return match;
    const instant = Date.UTC(Number(y), Number(mo) - 1, Number(d), hour, minute, Number(s || 0));
    const check = new Date(instant);
    if (!Number.isFinite(instant) || check.getUTCDate() !== Number(d) || check.getUTCMonth() !== Number(mo) - 1) return match;
    return format()(instant, contextInstant);
  });
  // Clock times are rewritten only outside text the ISO pass already produced:
  // an ISO result contains no "UTC"/"Z" marker, so the passes cannot overlap.
  return iso.replace(CLOCK_UTC, (match, h, mi, offset: number, whole: string) => {
    if (offset < boundary) return match;
    const hour = Number(h);
    const minute = Number(mi);
    if (!inRange(hour, minute) || unsafeBefore(whole, offset)) return match;
    const context = new Date(contextInstant);
    const instant = Date.UTC(context.getUTCFullYear(), context.getUTCMonth(), context.getUTCDate(), hour, minute);
    return format()(instant, contextInstant);
  }).slice(boundary);
}

/**
 * Convert UTC times in `text` to the viewing device's zone. Only runs when a
 * valid `contextTimestamp` (the message's own timestamp) is given; without one
 * the text is returned unchanged. Code spans, fenced code and URLs are kept.
 * `before` is the text that precedes `text` on the same line when a caller
 * splits a line into pieces; it informs the date and range checks only.
 */
export function localizeUtcInText(text: string, contextTimestamp?: string, timeZone?: string, before = ''): string {
  const contextInstant = Date.parse(String(contextTimestamp || ''));
  if (!text || !Number.isFinite(contextInstant)) return text;
  let formatter: ZoneFormatter | null = null;
  const format = () => (formatter ||= makeFormatter(timeZone));
  let out = '';
  let last = 0;
  const pieceBefore = (upTo: number) => (before + text.slice(0, upTo)).slice(-LOOKBACK * 2);
  for (const match of text.matchAll(PROTECTED)) {
    const at = match.index ?? 0;
    out += convertSegment(text.slice(last, at), pieceBefore(last), contextInstant, format) + match[0];
    last = at + match[0].length;
  }
  return out + convertSegment(text.slice(last), pieceBefore(last), contextInstant, format);
}
