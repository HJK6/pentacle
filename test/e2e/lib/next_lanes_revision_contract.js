'use strict';
function revisionRequestsCoalesce(calls, laneId, revisionA, revisionB) {
  // It guards against a goals or members read at B; a slices read (withSlices, also one member) is neither.
  const rows = calls.filter(call => call.laneId === laneId && !call.withSlices);
  return rows.some(call => call.membersLimit === 32 && call.revision === revisionA)
    && rows.some(call => call.membersLimit === 32 && call.revision === revisionB)
    && !rows.some(call => call.membersLimit === 1 && call.revision === revisionB);
}
module.exports = { revisionRequestsCoalesce };
