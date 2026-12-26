'use strict';

const { parseQuestionCard } = require('../../pentacle-chat-core/src/services/questionCard.ts');
const { decodeThreadShow } = require('../../pentacle-chat-core/src/services/threadTimeline.ts');
const present = word => typeof word === 'string' && !!word.trim();
const approvals = { close: 'closed', defer: 'deferred', merge: 'merged' };

// The service chooses what is ready. Never infer a recommendation from a
// status string, an old waiting flag or the absence of a prompt in the UI.
function readRolling(row) {
  const facts = row?.rolling, id = row?.thread_id;
  if (!present(id) || !['open', 'finished'].includes(row.state) || row.canonical_thread_id !== id || row.merged_into !== null
    || !Array.isArray(facts?.question_ids) || !facts.question_ids.every(present)) return null;
  const result = { questionIds: [...new Set(facts.question_ids)] };
  const { hold, proposal } = facts;
  if (row.state !== 'open') return result;
  if (hold) {
    if (present(hold.revision) && (hold.until === null || Number.isFinite(Date.parse(hold.until)))) result.hold = hold;
    return result;
  }
  if (result.questionIds.length || !proposal || row.waiting === true || row.waiting_for_operator?.length) return result;
  const { kind, revision, reason, dismissed, preview, question } = proposal;
  const envelope = question?.envelope;
  if (!Object.hasOwn(approvals, kind) || !present(revision) || !present(reason) || typeof dismissed !== 'boolean'
    || question?.current_thread_id !== id || question.origin_thread_id !== id || question.state !== 'open'
    || !present(question.question_id) || !present(question.notification_id) || envelope?.question_id !== question.question_id
    || envelope.response_mode !== 'single_choice' || envelope.allow_custom !== true || !present(envelope.title)
    || !present(envelope.body) || parseQuestionCard(envelope)?.kind !== 'decision' || envelope.card.recommended !== undefined
    || envelope.options?.length !== 3 || !['approve', 'not_now', 'keep_open'].every(value =>
      envelope.options.some(option => option.value === value && present(option.label)))) return result;
  if (kind === 'merge' && (!present(preview?.survivor_id) || preview.survivor_id === id
    || !present(preview.survivor_title) || !Number.isSafeInteger(preview.link_count) || preview.link_count < 0
    || !(preview.released_lead === null || (present(preview.released_lead?.stream_id) && present(preview.released_lead.generation))))) return result;
  if (kind === 'defer' && (!present(proposal.due_at) || !Number.isFinite(Date.parse(proposal.due_at)))) return result;
  result.proposal = proposal;
  return result;
}

// Only the shared controller owns ordinary questions, including their
// outstanding sends, Later state and receipts. Join the open list by ID.
function pendingDecisions(threads, snapshot) {
  const questions = new Map((snapshot?.list || []).map(item => [item.id, item]));
  const needs = [], review = [], seen = new Set();
  for (const thread of threads) {
    for (const id of thread.rolling?.questionIds || []) {
      const item = questions.get(id), notificationId = item?.notification?.notification_id;
      if (!present(notificationId) || seen.has(id) || ['sent', 'answered', 'closed'].includes(item.state?.phase)) continue;
      seen.add(id);
      needs.push({ thread, id, title: item.title, notificationId, revisionId: item.card?.design?.revision_id ?? null });
    }
    const proposal = thread.rolling?.proposal;
    if (proposal && !proposal.dismissed && !seen.has(proposal.question.question_id)) {
      seen.add(proposal.question.question_id);
      review.push({ thread, id: proposal.question.question_id, title: proposal.reason, proposal });
    }
  }
  return { needs, review };
}

function proposalNotification({ question }) {
  return { notification_id: question.notification_id, title: question.envelope.title, body: question.envelope.body,
    created_at: question.created_at, question: { ...question.envelope, state: question.state } };
}

const changed = 'Thread changed. Review the latest details before deciding.';
const unknown = 'Couldn’t confirm this decision. Check the thread before trying again.';
const messages = { feedback: 'Feedback sent. No action approved.', released: 'Hold released. Checking again.',
  held: 'Thread kept open.', dismissed: 'Suggestion dismissed.', closed: 'Thread closed.', deferred: 'Thread deferred.', merged: 'Threads merged.' };

// A retry of the same explicit Send uses the same request ID even across
// panel changes and reconnects. No replay or write is triggered by refresh.
function createReviewActions({ cc, namespace, checkScope, nextId, attempts, refresh, notice }) {
  async function send(id, target, answer, current) {
    const release = answer === null;
    const value = answer?.selections?.[0];
    const words = [answer?.custom_text, answer?.text, answer?.note].filter(word => word !== undefined);
    if (words.some(word => typeof word !== 'string') || (answer?.selections !== undefined
      && (!Array.isArray(answer.selections) || answer.selections.length > 1))) return false;
    const text = words.filter(present).join('\n');
    const expected = release ? 'released' : text?.trim() ? 'feedback' : value === 'approve'
      ? approvals[target.kind] : value === 'not_now' ? 'dismissed' : value === 'keep_open' ? 'held' : null;
    if (!expected || !current()) return false;
    const command = { type: 'thread_ledger.thread.review.answer', thread_id: id, revision: target.revision,
      ...(release ? { release_hold: true } : { question_id: target.question.question_id,
        notification_id: target.question.notification_id, ...(value && { selections: [value] }), ...(text && { text }) }) };
    const key = JSON.stringify(command);
    let message = unknown, success = false;
    try {
      await checkScope();
      if (!current()) return false;
      const shown = decodeThreadShow(await cc.threadShow(namespace, id, 'composite_v2', 'refresh'), id);
      await checkScope();
      if (!current()) return false;
      const facts = readRolling(shown);
      const fresh = release ? facts?.hold : facts?.proposal;
      if (fresh?.revision !== target.revision || (!release && (fresh.kind !== target.kind
        || fresh.dismissed !== target.dismissed || fresh.due_at !== target.due_at
        || fresh.preview?.survivor_id !== target.preview?.survivor_id
        || fresh.question.question_id !== target.question.question_id || fresh.question.notification_id !== target.question.notification_id))) {
        message = changed;
        return false;
      }
      const request_id = attempts.get(key) || nextId();
      attempts.set(key, request_id);
      const reply = await cc.threadReviewAnswer(namespace, { ...command, request_id });
      await checkScope();
      if (reply?.thread_id !== id || reply.request_id !== request_id) return false;
      if (reply.type === command.type + '.error' && reply.error_code === 'thread_revision_conflict') message = changed;
      else if (reply.type === command.type + '.ok' && reply.outcome === expected) {
        message = messages[expected];
        success = true;
      } else return false;
      attempts.delete(key);
      return success;
    } catch (_) { return false; }
    finally {
      if (current()) notice(id, message);
      await refresh(id);
    }
  }
  return { send };
}

module.exports = { readRolling, pendingDecisions, proposalNotification, createReviewActions };
