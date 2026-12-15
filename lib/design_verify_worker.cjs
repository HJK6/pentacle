'use strict';

// Verification and file sweeps hash or stat every file of a revision, so the
// web server runs them here, off its event loop (lib/design_live_library.cjs).
const { parentPort, isMainThread } = require('node:worker_threads');
const L = require('./design_library.cjs');

const jobs = {
  // A revision whose files still match a failed attempt is not hashed again.
  verify({ dir, project, revision, failedSignature }) {
    const before = L.revisionSnapshot(dir);
    if (failedSignature && before.signature === failedSignature) return { skipped: true, signature: before.signature };
    try {
      const manifest = L.verifyRevision(dir, revision);
      if (manifest.project_id !== project) throw new Error('project mismatch');
      if (L.revisionSnapshot(dir).signature !== before.signature) throw new Error('revision changed during verification');
      return { manifest, signature: before.signature, fileStates: before.fileStates };
    } catch (error) { error.signature = before.signature; throw error; }
  },
  sweep({ revisions, projects }) {
    const signatures = {}, conflicts = {};
    for (const { key, dir } of revisions) {
      try { signatures[key] = L.revisionSnapshot(dir).signature; } catch { signatures[key] = null; }
    }
    for (const { project, dir } of projects) {
      try { conflicts[project] = L.nestedConflict(dir); } catch { conflicts[project] = false; }
    }
    return { signatures, conflicts };
  },
};

function runJob(job) {
  const handler = jobs[job.type];
  if (!handler) throw new Error('unknown job ' + job.type);
  return handler(job);
}

if (!isMainThread && parentPort && require.main === module) {
  parentPort.on('message', ({ id, job }) => {
    try { parentPort.postMessage({ id, result: runJob(job) }); }
    catch (error) { parentPort.postMessage({ id, error: error.message, signature: error.signature }); }
  });
}
module.exports = { runJob, jobs };
