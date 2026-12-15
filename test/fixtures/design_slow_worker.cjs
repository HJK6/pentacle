'use strict';
// The verification worker, holding its thread for HOLD_MS on every verify job
// so a test can show the web server answers meanwhile.
const { parentPort } = require('node:worker_threads');
const { runJob } = require('../../lib/design_verify_worker.cjs');
const HOLD_MS = Number(process.env.PENTACLE_TEST_VERIFY_HOLD_MS || 2000);
parentPort.on('message', ({ id, job }) => {
  if (job.type === 'verify') { const until = Date.now() + HOLD_MS; while (Date.now() < until) { /* hold the thread */ } }
  try { parentPort.postMessage({ id, result: runJob(job) }); }
  catch (error) { parentPort.postMessage({ id, error: error.message, signature: error.signature }); }
});
