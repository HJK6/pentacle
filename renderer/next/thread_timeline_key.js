'use strict';

// The service writes UTC timestamps. Validate the calendar date without
// rounding away the sub-millisecond part of the key used for ordering.
function validTime(value) {
  if (typeof value !== 'string' || !/^(?!0000)\d{4}-\d\d-\d\dT[0-2]\d:[0-5]\d:[0-5]\d(?:\.\d{1,6})?Z$/.test(value)) return false;
  const date = new Date(value);
  return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 19) === value.slice(0, 19);
}

// SQLite orders time descending and the remaining UTF-8 fields ascending.
function advances(cursor, next) {
  if (!validTime(cursor[0]) || !validTime(next[0])) return false;
  if (next[0] !== cursor[0]) return next[0] < cursor[0];
  for (let i = 1; i < 4; i++) {
    if (next[i] === cursor[i]) continue;
    const encoder = new TextEncoder();
    const a = encoder.encode(next[i]), b = encoder.encode(cursor[i]);
    for (let j = 0; j < Math.min(a.length, b.length); j++) if (a[j] !== b[j]) return a[j] > b[j];
    return a.length > b.length;
  }
  return false;
}

module.exports = { validTime, advances };
