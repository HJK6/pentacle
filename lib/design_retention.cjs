'use strict';

const { execFileSync } = require('node:child_process');
const DAY = 86400000;
const LIMIT = 2000;
const TIMEOUT = 10000;
const CLOSED = new Set(['answered', 'consumed', 'dismissed', 'expired']);

function readQuestions() {
  // Never copy a transport error's stdout/stderr (private questions) to the log.
  const reply = JSON.parse(execFileSync('agent-orch', ['prompt', 'list', '--limit', String(LIMIT)], {
    encoding: 'utf8', timeout: TIMEOUT, killSignal: 'SIGKILL', maxBuffer: 64 * 1024 * 1024,
    stdio: ['ignore', 'pipe', 'pipe'],
  }));
  if (reply.type !== 'prompt.list.ok' || reply.ok !== true) throw new Error('prompt list failed');
  return reply.questions;
}

// One snapshot per command, including a sweep of several projects.
function reviewSnapshot(read = readQuestions, now = Date.now()) {
  let rows;
  const start = performance.now();
  try { rows = read(); }
  catch { return { refused: 'prompt list failed or timed out' }; }
  if (!Array.isArray(rows) || performance.now() - start > TIMEOUT) return { refused: 'invalid or late prompt list' };
  let count = 0, oldest = Infinity;
  const reviews = [];
  for (const row of rows) {
    if (!row || typeof row !== 'object' || Array.isArray(row)) return { refused: 'invalid question row' };
    if (row.state === 'held') continue;
    count++;
    if (!row.created_at) continue;
    const asked = Date.parse(row.created_at);
    if (Number.isFinite(asked)) oldest = Math.min(oldest, asked);
    const card = row.envelope?.card;
    if (card?.kind !== 'review' || card.subkind === 'report' || asked < now - 30 * DAY) continue;
    const { project_id, design_id, revision_id } = card.design || {};
    if (!Number.isFinite(asked) || ![project_id, design_id, revision_id].every(id => typeof id === 'string' && id.trim())) {
      return { refused: 'malformed design review' };
    }
    const closed = CLOSED.has(row.state) ? Date.parse(row.answered_at || row.envelope.expired_at || row.updated_at) : Infinity;
    if (Number.isNaN(closed)) return { refused: 'missing review closing time' };
    const option = row.envelope.options?.[0]?.value;
    const approved = ['answered', 'consumed'].includes(row.state) && typeof option === 'string' &&
      Array.isArray(row.answer?.selections) && row.answer.selections.includes(option);
    reviews.push({ project_id, design_id, revision_id, asked, closed, approved });
  }
  if (count >= LIMIT && oldest >= now - 34 * DAY) return { refused: 'prompt list does not cover 34 days' };
  return { now, reviews: reviews.sort((a, b) => a.asked - b.asked) };
}

// Rows arrive in ask order. Each board needs only its latest run. Approval
// closes even an overlapping open question; otherwise any open row holds it.
function activeRuns(project, { reviews, now }) {
  const boards = new Map();
  for (const row of reviews) {
    if (row.project_id !== project) continue;
    let run = boards.get(row.design_id);
    if (!run || row.asked >= run.end) {
      run = { rows: [], approval: Infinity, last: -Infinity };
      boards.set(row.design_id, run);
    }
    run.rows.push(row);
    if (row.approved) run.approval = Math.min(run.approval, row.closed);
    run.last = Math.max(run.last, row.asked, row.closed);
    run.end = Math.min(run.approval, run.last + 3 * DAY);
  }
  return [...boards.values()].filter(run => now < run.end);
}

// Keep gaps in order: an unreadable predecessor cannot be replaced by an
// earlier one. An absent revision still occupies its place in review ranking.
function retentionPlan({ project, order, available, snapshot, keep = 3 }) {
  const runs = activeRuns(project, snapshot);
  const originals = new Set();
  for (const { rows: [first] } of runs) {
    const index = order.findLastIndex(entry => entry.id === first.revision_id && entry.start <= first.asked);
    if (index > 0 && available.has(order[index - 1].id)) originals.add(order[index - 1].id);
  }
  const latest = runs.flatMap(run => run.rows).sort((a, b) => b.asked - a.asked);
  const iterations = [...new Set(latest.map(row => row.revision_id))].slice(0, 3).filter(id => available.has(id));
  const held = new Set([...originals, ...iterations]);
  const selected = [...new Set(order.map(entry => entry.id).reverse())].filter(id => available.has(id));
  const history = selected.filter(id => !held.has(id)).slice(0, Math.min(3, keep));
  const retained = [...history, ...held];
  const remove = selected.filter(id => !retained.includes(id)).reverse();
  return { keep: retained, history, originals: [...originals], iterations, remove };
}

module.exports = { reviewSnapshot, retentionPlan };
