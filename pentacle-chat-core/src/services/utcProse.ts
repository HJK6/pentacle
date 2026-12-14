// Rewrites unambiguous UTC times written inside message prose into the
// viewing device's zone. The daemon and agents write UTC; the reader sees
// local time. No zone is configured: with no `timeZone` argument the Intl
// default (the device zone) applies. The argument exists for tests.

// Spans that are never rewritten: fenced code, inline code and URLs.
const PROTECTED = /```[\s\S]*?```|`[^`\n]*`|https?:\/\/[^\s)<>]+/g;

// An ISO date and time, with `T` or a space between them, ending in a UTC
// marker. An explicit offset after the marker (`UTC+5`) is not UTC: skip it.
const ISO_UTC = /(?<![\w.:/-])(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?(?:Z|\+00:?00|\s?UTC)(?![\w:+-]|\.\d)/g;
// A bare clock time with a UTC marker. Not matched: after a written date (the
// date would stay while the time shifts), after the start of a range whose
// first end has no marker (`18:00–19:00 UTC`), or before an explicit offset.
const CLOCK_UTC = new RegExp([
  '(?<![\\w.:/-])',
  '(?<!\\d{4}-\\d{2}-\\d{2}[T ])',
  '(?<!\\d{1,2}/\\d{1,2}(?:/\\d{2,4})?\\s)',
  '(?<!\\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\\.?\\s+\\d{1,2}(?:,?\\s+\\d{4})?,?\\s+)',
  '(?<!\\d{1,2}:\\d{2}\\s?[\\u2013\\u2014-]\\s?)',
  '(\\d{1,2}):(\\d{2})(?::\\d{2})?(?:\\s?UTC|Z)',
  '(?![\\w:+-]|\\.\\d)',
].join(''), 'g');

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
  const dayKey = (instant: number) => {
    const parts = day.formatToParts(instant);
    return parts.map((part) => part.value).join('');
  };
  return (instant, contextInstant) => {
    const parts = clock.formatToParts(instant);
    const part = (type: string) => parts.find((p) => p.type === type)?.value || '';
    const time = `${part('hour')}:${part('minute')} ${part('dayPeriod').toUpperCase()} ${part('timeZoneName')}`;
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

function convertSegment(text: string, contextInstant: number, format: () => ZoneFormatter): string {
  const iso = text.replace(ISO_UTC, (match, y, mo, d, h, mi, s) => {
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
  return iso.replace(CLOCK_UTC, (match, h, mi) => {
    const hour = Number(h);
    const minute = Number(mi);
    if (!inRange(hour, minute)) return match;
    const context = new Date(contextInstant);
    const instant = Date.UTC(context.getUTCFullYear(), context.getUTCMonth(), context.getUTCDate(), hour, minute);
    return format()(instant, contextInstant);
  });
}

/**
 * Convert UTC times in `text` to the viewing device's zone. Only runs when a
 * valid `contextTimestamp` (the message's own timestamp) is given; without one
 * the text is returned unchanged. Code spans, fenced code and URLs are kept.
 */
export function localizeUtcInText(text: string, contextTimestamp?: string, timeZone?: string): string {
  const contextInstant = Date.parse(String(contextTimestamp || ''));
  if (!text || !Number.isFinite(contextInstant)) return text;
  let formatter: ZoneFormatter | null = null;
  const format = () => (formatter ||= makeFormatter(timeZone));
  let out = '';
  let last = 0;
  for (const match of text.matchAll(PROTECTED)) {
    const at = match.index ?? 0;
    out += convertSegment(text.slice(last, at), contextInstant, format) + match[0];
    last = at + match[0].length;
  }
  return out + convertSegment(text.slice(last), contextInstant, format);
}
