// Rewrites unambiguous UTC times written inside message prose into the
// viewing device's zone. The daemon and agents write UTC; the reader sees
// local time. No zone is configured: with no `timeZone` argument the Intl
// default (the device zone) applies. The argument exists for tests.

// Spans that are never rewritten: fenced code, inline code and URLs.
const PROTECTED = /```[\s\S]*?```|`[^`\n]*`|https?:\/\/[^\s)<>]+/g;

const MONTH = '(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)';
const WEEKDAY = '(?:mon|tue|tues|wed|weds|thu|thur|thurs|fri|sat|sun)(?:day|sday|nesday|rsday|urday)?';
// A weekday written just before a date, as in `Tue Dec 15` or `Tuesday, 2026-12-15`.
const WEEKDAY_PREFIX = `(?:(${WEEKDAY})\\.?,?\\s+)?`;
// The ISO pattern stays case-sensitive (`T`, `Z`, `UTC`), so its weekday spells out both cases.
const anyCase = (pattern: string) => pattern.replace(/[a-z]/g, (c) => `[${c}${c.toUpperCase()}]`);

// An ISO date and time, with `T` or a space between them, ending in a UTC
// marker. An explicit offset after the marker (`UTC+5`, `UTC +5`) is not UTC.
const ISO_UTC = new RegExp(`(?<![\\w.:/-])(?:(${anyCase(WEEKDAY)})\\.?,?\\s+)?(\\d{4})-(\\d{2})-(\\d{2})[T ](\\d{2}):(\\d{2})(?::(\\d{2})(?:\\.\\d+)?)?(?:Z|\\+00:?00|\\s?UTC)(?![\\w+-]|:\\d|\\s[+-]\\d|\\.\\d)`, 'g');
// A written date with a marked UTC clock: `Dec 15 at 02:00 UTC`, `Tue, 15 Dec 2026 02:00Z`,
// or a range on that date, `Dec 15 02:00–03:00 UTC`. The date and clock are one instant, so the
// whole phrase is rewritten. Numeric dates (`12/15`, `15-12-2026`) stay ambiguous and never match.
const RANGE_JOIN = '\\s*(?:–|—|-{1,2}|~|→)\\s*|\\s+(?:to|until|till|through|thru)\\s+';
// A bare clock time with a UTC marker, or an undated range whose last end carries the marker
// (`15:00–16:00Z`, `15:00 to 16:00 UTC`, `15:00Z-16:00Z`): the first end may carry its own marker
// or none. A marked clock that starts a range whose far end is a bare clock (`15:00Z – 16:00`) is
// not converted alone; one followed by any other number (`12:00Z – 79%`) is. Whether the text
// before it makes the conversion unsafe is decided in `unsafeBefore`.
const CLOCK_MARK = '(?:\\s?UTC|Z)';
const CLOCK_UTC = new RegExp(`(?<![\\w.:-])(\\d{1,2}):(\\d{2})(?::[0-5]\\d)?(?:${CLOCK_MARK}?(${RANGE_JOIN})(\\d{1,2}):(\\d{2})(?::[0-5]\\d)?${CLOCK_MARK}(?![\\w+-]|:\\d|\\s[+-]\\d|\\.\\d)|${CLOCK_MARK}(?![\\w+-]|:\\d|\\s[+-]\\d|\\.\\d)(?!(?:${RANGE_JOIN})\\d{1,2}:\\d{2}))`, 'g');
const DATE_PHRASE_UTC = new RegExp([
  `(?<![\\w.:/-])${WEEKDAY_PREFIX}`,
  `(?:(${MONTH})\\.?\\s+(\\d{1,2})(?:st|nd|rd|th)?|(\\d{1,2})(?:st|nd|rd|th)?\\s+(?:of\\s+)?(${MONTH})\\.?)`,
  '(?:,?\\s+(\\d{4})(?!:))?',
  '(?:(?:\\s*,\\s*|\\s+)(?:at\\s+|@\\s*)?|\\s*@\\s*)',
  '(\\d{1,2}):(\\d{2})(?::(\\d{2}))?',
  // The first clock's own marker, unless an offset follows it (`UTC+5`, `UTC-05:00`).
  '((?:\\s?UTC|Z)(?![\\w+]|:\\d|-\\d|\\s[+-]\\d|\\.\\d))?',
  `(?:(${RANGE_JOIN})(\\d{1,2}):(\\d{2})(?::(\\d{2}))?(?:\\s?UTC|Z)(?![\\w+-]|:\\d|\\s[+-]\\d|\\.\\d))?`,
  // A range whose far end has no marker is not converted at all.
  `(?!(?:${RANGE_JOIN})\\d)`,
].join(''), 'gi');
// A relative day or weekday attached to a dated phrase (`tomorrow, Dec 15 …`, `Tue: 2026-12-15T…`),
// with only spaces, punctuation or `at` between them, would sit beside a shifted date, so the phrase
// is left as written. One elsewhere in the line before it (`We ship Thursday, window opens 2026-12-…`)
// does not name the phrase's day: the phrase converts and always shows its own weekday and date.
const DAY_WORD_IN = new RegExp(`\\b(?:today|tonight|tomorrow|yesterday|${WEEKDAY})\\b`, 'i');
const DAY_WORD_ATTACHED = new RegExp(`${DAY_WORD_IN.source}(?:[\\W_]|\\bat\\b)*$`, 'i');
const RANGE_JOIN_ONLY = new RegExp(`^(?:${RANGE_JOIN})$`, 'i');
const MONTHS = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'];
const WEEKDAYS = ['sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat'];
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

// `dated` always prints the date; `weekday` and `year` add those to a printed date.
type DateParts = { dated?: boolean; weekday?: boolean; year?: boolean };
// `dayWordBlocks` leaves a full date and time as written near any day word, attached or not: the user's
// own messages. `datedOnly` leaves bare clocks as written: a context that is not the text's own time.
export type UtcProseRules = { dayWordBlocks?: boolean; datedOnly?: boolean };
type ZoneFormatter = (instant: number, contextInstant: number, show?: DateParts) => string;

function validZone(timeZone?: string): string | undefined {
  if (!timeZone) return undefined;
  try {
    new Intl.DateTimeFormat('en-US', { timeZone });
    return timeZone;
  } catch {
    return undefined;
  }
}

// Built per conversion (one call, or one card's texts through `utcLocalizer`), never cached:
// a device that changes zone while the app runs must not keep formatting in the previous zone.
function makeFormatter(timeZone?: string): ZoneFormatter {
  const zone = validZone(timeZone);
  const clock = new Intl.DateTimeFormat('en-US', {
    timeZone: zone, hour: 'numeric', minute: '2-digit', hour12: true, timeZoneName: 'short',
  });
  const day = new Intl.DateTimeFormat('en-US', { timeZone: zone, year: 'numeric', month: 'short', day: 'numeric' });
  // Building a formatter costs more than formatting a time, so the two that few texts need are built on first use.
  const later = (options: Intl.DateTimeFormatOptions) => {
    let built: Intl.DateTimeFormat | undefined;
    return () => (built ||= new Intl.DateTimeFormat('en-US', { timeZone: zone, ...options }));
  };
  const weekday = later({ weekday: 'short' });
  // The zone's wall clock, to the second, read without relying on a zone name.
  const wall = later({ hour12: false, year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: 'numeric', second: 'numeric' });
  // Hermes and JavaScriptCore name a zone without a US abbreviation just "GMT"
  // (Node says "GMT+5:30"). Fill the real offset in when the name carries none.
  const zoneName = (instant: number, name: string) => {
    if (name !== 'GMT' && name !== 'UTC') return name;
    const fields: Record<string, number> = {};
    for (const part of wall().formatToParts(instant)) if (part.type !== 'literal') fields[part.type] = Number(part.value);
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
  return (instant, contextInstant, show = {}) => {
    const parts = clock.formatToParts(instant);
    const part = (type: string) => parts.find((p) => p.type === type)?.value || '';
    const time = `${part('hour')}:${part('minute')} ${part('dayPeriod').toUpperCase()} ${zoneName(instant, part('timeZoneName'))}`;
    if (!show.dated && dayKey(instant) === dayKey(contextInstant)) return time;
    const dayParts = day.formatToParts(instant);
    const dayPart = (type: string) => dayParts.find((p) => p.type === type)?.value || '';
    const name = show.weekday ? `${weekday().formatToParts(instant).find((p) => p.type === 'weekday')?.value || ''}, ` : '';
    return `${name}${dayPart('month')} ${dayPart('day')}${show.year ? `, ${dayPart('year')}` : ''}, ${time}`;
  };
}

function inRange(hour: number, minute: number) {
  return hour >= 0 && hour <= 23 && minute >= 0 && minute <= 59;
}

// The UTC instant of a written date and clock, or NaN when the date does not exist.
function utcInstant(year: number, month: number, day: number, hour: number, minute: number, second: number): number {
  if (!inRange(hour, minute) || second > 59) return NaN;
  const instant = Date.UTC(year, month, day, hour, minute, second);
  const check = new Date(instant);
  return check.getUTCFullYear() === year && check.getUTCMonth() === month && check.getUTCDate() === day ? instant : NaN;
}

// A written weekday must name the written date's own (UTC) day.
function weekdayMatches(written: string | undefined, instant: number): boolean {
  return !written || WEEKDAYS.indexOf(written.slice(0, 3).toLowerCase()) === new Date(instant).getUTCDay();
}

// Reads the day words before each dated phrase of one text, in order: `keep` when a relative day or
// weekday in the line just before `at` leaves the phrase as written, `near` when it only asks for the
// phrase's own weekday and date. The end of a range stays as written with its start.
function dayWordReader(dayWordBlocks?: boolean) {
  let keptEnd = -1;
  return (text: string, at: number, match: string): 'keep' | 'near' | null => {
    const lineStart = text.lastIndexOf('\n', at - 1) + 1;
    const before = text.slice(Math.max(lineStart, at - LOOKBACK), at);
    // A dash that begins a line starts a list item, not the end of a range.
    const join = text.slice(keptEnd, at);
    const rangeEnd = keptEnd >= 0 && RANGE_JOIN_ONLY.test(join) && !/\n\s*(?:–|—|-)/.test(join);
    if (!rangeEnd && !DAY_WORD_IN.test(before)) return null;
    if (!dayWordBlocks && !rangeEnd && !DAY_WORD_ATTACHED.test(before)) return 'near';
    keptEnd = at + match.length;
    return 'keep';
  };
}

// `before` is text that sits before `text` on the same line but was split off by the
// caller (for example an earlier inline node). It is matched as context only and never
// rewritten: matches that start inside it are left as they are.
// `held` is true when a written-date phrase already appeared earlier on this line, before the
// truncated `before` (for example ahead of a code span or URL): later marked clocks stay as written.
function convertSegment(text: string, before: string, contextInstant: number, format: () => ZoneFormatter, held = false, rules: UtcProseRules = {}): string {
  const boundary = before.length;
  const isoDayWord = dayWordReader(rules.dayWordBlocks);
  const iso = (before + text).replace(ISO_UTC, (match, wk, y, mo, d, h, mi, s, offset: number, whole: string) => {
    const dayWord = isoDayWord(whole, offset, match);
    if (offset < boundary || dayWord === 'keep') return match;
    const instant = utcInstant(Number(y), Number(mo) - 1, Number(d), Number(h), Number(mi), Number(s || 0));
    if (!Number.isFinite(instant) || !weekdayMatches(wk, instant)) return match;
    return format()(instant, contextInstant, wk || dayWord ? { dated: true, weekday: true } : {});
  });
  // A marked clock later on the line than a written-date phrase belongs to that date (or is its
  // range end), however long the phrase, so it is never converted against the message date.
  const phraseStarts = [...iso.matchAll(DATE_PHRASE_UTC)].map((match) => match.index ?? 0);
  const afterPhrase = (offset: number) => (held && !iso.slice(0, offset).includes('\n'))
    || phraseStarts.some((start) => start < offset && !iso.slice(start, offset).includes('\n'));
  // Clock times are rewritten only outside text the ISO pass already produced:
  // an ISO result contains no "UTC"/"Z" marker, so the passes cannot overlap.
  const convertClock = (match: string, h: string, mi: string, join: string | undefined, h2: string, mi2: string, offset: number, whole: string) => {
    const hour = Number(h);
    const minute = Number(mi);
    if (rules.datedOnly || !inRange(hour, minute) || unsafeBefore(whole, offset) || afterPhrase(offset)) return match;
    const context = new Date(contextInstant);
    const onContextDay = (hh: number, mm: number) => Date.UTC(context.getUTCFullYear(), context.getUTCMonth(), context.getUTCDate(), hh, mm);
    const instant = onContextDay(hour, minute);
    if (!join) return format()(instant, contextInstant);
    if (!inRange(Number(h2), Number(mi2))) return match;
    // An end before the start is on the next UTC day.
    let end = onContextDay(Number(h2), Number(mi2));
    if (end < instant) end += 24 * 60 * 60 * 1000;
    // As on a dated range, the end carries a date only when its device-zone day differs from the start's.
    return `${format()(instant, contextInstant)}${join}${format()(end, instant)}`;
  };
  // The search starts at the segment: a range whose first end is in `before` is not matched as a whole,
  // so its last end converts alone as a single clock does.
  const clockPattern = new RegExp(CLOCK_UTC.source, 'g');
  clockPattern.lastIndex = boundary;
  let clocks = iso.slice(0, boundary);
  let copied = boundary;
  for (let found = clockPattern.exec(iso); found; found = clockPattern.exec(iso)) {
    const [match, h, mi, join, h2, mi2] = found;
    clocks += iso.slice(copied, found.index) + convertClock(match, h, mi, join, h2, mi2, found.index, iso);
    copied = found.index + match.length;
  }
  clocks += iso.slice(copied);
  const phraseDayWord = dayWordReader(rules.dayWordBlocks);
  return clocks.replace(DATE_PHRASE_UTC, (match, ...groups) => {
    const [wk, monthA, dayA, dayB, monthB, year, h, mi, s, marker, join, h2, mi2, s2] = groups as Array<string | undefined>;
    const offset = groups[groups.length - 2] as number;
    const whole = groups[groups.length - 1] as string;
    const dayWord = phraseDayWord(whole, offset, match);
    if (offset < boundary || (!marker && !join) || dayWord === 'keep') return match;
    const month = MONTHS.indexOf(String(monthA || monthB).slice(0, 3).toLowerCase());
    const day = Number(dayA || dayB);
    const at = (y: number) => utcInstant(y, month, day, Number(h), Number(mi), Number(s || 0));
    // No year written: the real date nearest the message, across the new year either way.
    const contextYear = new Date(contextInstant).getUTCFullYear();
    const start = year ? at(Number(year)) : [contextYear - 1, contextYear, contextYear + 1].map(at)
      .filter(Number.isFinite).sort((a, b) => Math.abs(a - contextInstant) - Math.abs(b - contextInstant))[0];
    if (start === undefined || !Number.isFinite(start) || !weekdayMatches(wk, start)) return match;
    const show = { dated: true, weekday: Boolean(wk || dayWord), year: Boolean(year) };
    const first = format()(start, contextInstant, show);
    if (!join) return first;
    const startDate = new Date(start);
    let end = utcInstant(startDate.getUTCFullYear(), startDate.getUTCMonth(), startDate.getUTCDate(), Number(h2), Number(mi2), Number(s2 || 0));
    if (!Number.isFinite(end)) return match;
    // An end before the start is on the next UTC day.
    if (end < start) end += 24 * 60 * 60 * 1000;
    return `${first}${join}${format()(end, start, { weekday: show.weekday, year: show.year })}`;
  }).slice(boundary);
}

/**
 * Convert UTC times in `text` to the viewing device's zone. Only runs when a
 * valid `contextTimestamp` (the message's own timestamp) is given; without one
 * the text is returned unchanged. Code spans, fenced code and URLs are kept.
 * `before` is the text that precedes `text` on the same line when a caller
 * splits a line into pieces; it informs the date and range checks only.
 * `rules` narrows what converts; without it the rules for agent text apply.
 */
export function localizeUtcInText(text: string, contextTimestamp?: string, timeZone?: string, before = '', rules?: UtcProseRules): string {
  return utcLocalizer(contextTimestamp, timeZone, rules)(text, before);
}

// `localizeUtcInText` for many texts with one context, such as the texts of one question card:
// the zone's formatters are built once, when a text first needs them, and serve the rest.
export function utcLocalizer(contextTimestamp?: string, timeZone?: string, rules?: UtcProseRules): (text: string, before?: string) => string {
  const contextInstant = Date.parse(String(contextTimestamp || ''));
  let formatter: ZoneFormatter | null = null;
  const format = () => (formatter ||= makeFormatter(timeZone));
  return (text, before = '') => {
    // Every form rewritten here has a clock (`H:MM`): text without one is returned before any other work.
    if (!text || !/\d:\d\d/.test(text) || !Number.isFinite(contextInstant)) return text;
    let out = '';
    let last = 0;
    const pieceBefore = (upTo: number) => (before + text.slice(0, upTo)).slice(-LOOKBACK * 2);
    // Whether a date phrase sits earlier on the current line, however far back.
    const heldBefore = (upTo: number) => {
      const line = before + text.slice(0, upTo);
      return line.slice(line.lastIndexOf('\n') + 1).search(DATE_PHRASE_UTC) >= 0;
    };
    for (const match of text.matchAll(PROTECTED)) {
      const at = match.index ?? 0;
      out += convertSegment(text.slice(last, at), pieceBefore(last), contextInstant, format, heldBefore(last), rules) + match[0];
      last = at + match[0].length;
    }
    return out + convertSegment(text.slice(last), pieceBefore(last), contextInstant, format, heldBefore(last), rules);
  };
}
