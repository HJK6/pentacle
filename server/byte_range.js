'use strict';

/** The one byte range a request asks of `size` bytes, all of them without a header, or null for a 416. */
function byteRange(header, size) {
  let start = 0, end = size - 1;
  if (!header) return { start, end };
  const match = /^bytes=(\d*)-(\d*)$/.exec(header);
  if (!match || (!match[1] && !match[2])) return null;
  if (match[1]) { start = Number(match[1]); end = match[2] ? Math.min(Number(match[2]), end) : end; }
  else start = Math.max(0, size - Number(match[2]));
  if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start > end || start >= size || Number(match[2]) === 0 && !match[1]) return null;
  return { start, end };
}

module.exports = { byteRange };
