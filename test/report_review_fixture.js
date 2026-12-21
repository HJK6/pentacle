'use strict';

// Synthetic publications for the card, shared by jsdom and the browser walk.
const sample = require('../services/chat-stream-v2/tests/fixtures/reports/all-options.v2.json');
const template = require('../services/chat-stream-v2/tests/fixtures/typed_cards_report_v1.json').cards[0];

function publication(revision = 1) {
  const body = structuredClone(sample);
  body.title = 'Build fleet · capacity plan';
  const pool = body.sections[0];
  pool.title = 'Raise the worker limit';
  const charts = pool.blocks.splice(0, 3);
  const table = pool.blocks.pop();
  table.rows.push([['Central'], 5, 12, { text: 'Ready', tone: 'add' }]);
  pool.blocks.push({ type: 'list', id: 'steps', items: [['Start two workers'], ['Check the queue']] });
  body.intro[0].items.push({ label: 'workers', value: '4' }, { label: 'waiting', value: '8' }, { label: 'regions', value: '3' });
  body.intro.push({ type: 'para', id: 'summary', runs: ['Two more workers could clear the queue before the next release.'] });
  body.sections.push({ id: 'metrics', title: 'Queue and load', summary: 'Compare the three regions.', group: 'Fleet', needs_decision: true, blocks: [...charts, table] });
  for (let i = 0; i < 16; i++) body.sections.push({
    id: 'region' + i, title: 'Region ' + (i + 1), group: i < 5 ? 'Rollout' : 'Inventory',
    summary: 'Confirm capacity and availability.', needs_decision: i < 5, blocks: [],
  });
  const review = { revision, accepts: [], comments: [], unsent: { accepts: 0, entries: 0 },
    asked: body.sections.filter(s => s.needs_decision).map(s => ({ section_id: s.id, state: 'open' })), left: 7 };
  const card = structuredClone(template.card);
  Object.assign(card.report, { revision, title: body.title });
  const notice = {
    notification_id: 'plan-' + revision, producer: 'agent_question.v1', state: 'open', severity: 'info',
    title: 'Review the capacity plan', body: 'Check the proposed limits and rollout for the build fleet.',
    created_at: new Date().toISOString(), actions: [{ kind: 'yes_no' }],
    question: { question_id: 'review-' + revision, producer_stream_id: card.report.stream_id, response_mode: template.response_mode,
      options: template.options, state: 'open', answer: null, snoozed_until: null, allow_custom: true, card },
  };
  const asset = { ...card.report, body: JSON.stringify(body), updated_at: new Date(Date.now() - 240000).toISOString() };
  return { notice, asset, review };
}

// Stand in for the asset transport. The viewer must use the returned review, including states
// that cannot be inferred from the current document (e.g. a resolved answer).
function transport(data) {
  const log = [];
  const state = { ...data, log };
  const cc = {};
  for (const name of ['assetGet', 'assetCommentAdd', 'assetCommentDelete', 'assetCommentResolve', 'assetSectionAccept', 'assetReviewSubmit']) {
    cc[name] = async args => {
      log.push([name, args]);
      const { asset, review } = state;
      if (name === 'assetGet') return state.failRead ? { ok: false, error: 'unavailable' } : structuredClone({ ok: true, asset, review });
      if (state.failWrite) return { ok: false, error: state.failWrite };
      if (args.expected_revision !== asset.revision) return { ok: false, error: 'report_stale' };
      if (name === 'assetSectionAccept') {
        review.accepts = review.accepts.filter(a => a.section_id !== args.section_id);
        if (args.accepted) review.accepts.push({ section_id: args.section_id, sent: false });
      }
      if (name === 'assetCommentAdd') {
        const entry = { comment_id: 'note' + log.length, author: 'operator', text: args.body, sent_revision: null };
        if (args.parent_comment_id) {
          const parent = review.comments.find(c => c.comment_id === args.parent_comment_id);
          parent.replies.push(entry);
          parent.waits_on = 'author';
        } else review.comments.push({ ...entry, section_id: args.section_id, block_id: args.block_id ?? null,
          part: args.part ?? null, replies: [], waits_on: 'author' });
      }
      if (name === 'assetCommentResolve' || name === 'assetCommentDelete') {
        review.comments = review.comments.filter(c => c.comment_id !== args.comment_id);
        for (const c of review.comments) c.replies = c.replies.filter(r => r.comment_id !== args.comment_id);
      }
      const entries = review.comments.flatMap(c => [c, ...c.replies]);
      if (name === 'assetReviewSubmit') {
        const result = { ok: true, accepted: review.unsent.accepts, comments: review.unsent.entries,
          left: review.left, outcome: review.left ? 'partial' : review.comments.length ? 'feedback' : 'accept' };
        if (state.submitDelivery) result.delivery_status = state.submitDelivery;
        review.accepts.forEach(a => { a.sent = true; });
        entries.forEach(e => { e.sent_revision ??= asset.revision; });
        review.unsent = { accepts: 0, entries: 0 };
        return result;
      }
      review.unsent = { accepts: review.accepts.filter(a => !a.sent).length, entries: entries.filter(e => e.sent_revision === null).length };
      for (const row of review.asked) {
        const notes = review.comments.filter(c => c.section_id === row.section_id);
        row.state = notes.some(c => c.waits_on === 'operator') ? 'open'
          : review.accepts.some(a => a.section_id === row.section_id) ? 'accepted'
          : notes.length ? 'commented' : 'open';
      }
      review.left = review.asked.filter(a => a.state === 'open').length;
      return { ok: true };
    };
  }
  return { cc, state };
}

module.exports = { publication, transport };
