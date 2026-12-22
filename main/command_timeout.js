'use strict';

// Only a locally expired command can be distinguished from a daemon refusal.
// Never trust an error code or message arriving over the wire for this.
const deadlines = new WeakMap();

function markCommandTimeout(error, client, socket, generation) {
  deadlines.set(error, { client, socket, generation });
}

function isCurrentCommandTimeout(error) {
  const deadline = deadlines.get(error);
  if (!deadline) return false;
  const { client, socket, generation } = deadline;
  return client.connected && client._ws === socket && client._socketGeneration === generation && socket.readyState === 1;
}

module.exports = { markCommandTimeout, isCurrentCommandTimeout };
