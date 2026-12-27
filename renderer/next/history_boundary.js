'use strict';

const { advances, validTime } = require('./thread_timeline_key');

// Each reader owns one boundary for its authorized rows. Only a read reaching
// that position can change its evidence. A confirmed end withdraws the tail.
function rememberBoundary(previous, page) {
  const retained = previous?.cursor ?? null;
  if (!page || (page.nextKey && !validTime(page.nextKey[0]))) return { cursor: retained, state: 'unknown' };
  const cursor = page.nextKey;
  if (!page.exhausted && retained && cursor && advances(cursor, retained)) return previous;
  const state = page.exhausted ? 'finished' : page.hasOlder ? 'more' : 'unknown';
  // Pending continuations use this object's identity to detect a superseding read.
  if (retained && cursor && state === previous.state && cursor.every((part, i) => part === retained[i]))
    return previous;
  return { cursor: cursor ?? retained, state };
}

module.exports = { rememberBoundary };
