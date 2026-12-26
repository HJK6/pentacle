'use strict';
const wire = require('../../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');

function row(id, rolling, title = id) {
  return { ...wire.list.threads[0], thread_id: id, canonical_thread_id: id, title, rolling,
    status_preview: 'Work continues.', waiting: !!rolling.question_ids.length };
}

function proposal(id, kind = 'close') {
  const reason = { close: 'You asked to review before closing.', defer: 'Stock arrives in January.', merge: 'Same maps.' }[kind];
  const label = { close: 'Close thread', defer: 'Defer to Jan 8', merge: 'Merge threads' }[kind];
  return { kind, revision: 'r-' + id, reason, dismissed: false,
    ...(kind === 'defer' && { due_at: '2027-01-08T15:00:00Z' }),
    ...(kind === 'merge' && { preview: { survivor_id: 'maps', survivor_title: 'Trail maps', link_count: 3, released_lead: null } }),
    question: { question_id: 'q-' + id, notification_id: 'n-' + id, current_thread_id: id, origin_thread_id: id,
      producer_stream_id: 'example:desk', state: 'open', created_at: '2026-12-26T02:25:00Z',
      envelope: { question_id: 'q-' + id, title: label + '?', body: reason, response_mode: 'single_choice',
        card: { v: 1, kind: 'decision' }, allow_custom: true,
        options: [{ value: 'approve', label }, { value: 'not_now', label: 'Not now' }, { value: 'keep_open', label: 'Keep open' }] } } };
}

module.exports = { row, proposal };

// Exercise the real list, panel, status pin and shared question controller
// against service-shaped readbacks. No live sockets, profiles or app data.
async function openReview(env, host) {
  const { mountThreadPanel } = require('../../renderer/next/thread_panel');
  const { createThreadShellBoundary } = require('../../renderer/next/thread_shell_boundary');
  const { createQuestions } = require('../../renderer/next/questions');
  const scope = { namespace: 'a'.repeat(64), connectionGeneration: '1' };
  const questions = ['first', 'finished'].map(id => ({
    question_id: 'ask-' + id, notification_id: 'notice-' + id, state: 'open',
    origin_thread_id: id, current_thread_id: id, producer_stream_id: 'example:desk',
    envelope: { response_mode: 'single_choice', allow_custom: true, title: 'Which phone for ' + id + '?',
      body: 'Choose a device.', card: { v: 1, kind: 'decision' },
      options: [{ label: 'Pixel', value: 'pixel' }, { label: 'iPhone', value: 'iphone' }] },
  }));
  const notifications = questions.map(q => ({ notification_id: q.notification_id, producer: 'agent_question.v1',
    title: q.envelope.title, body: q.envelope.body, answer_to_stream_id: q.producer_stream_id, state: 'open',
    question: { ...q.envelope, question_id: q.question_id, producer_stream_id: q.producer_stream_id, state: 'open' } }));
  const threads = [
    { ...row('first', { question_ids: ['ask-first'] }, 'Music composer'), last_visible_at: '2026-12-21T04:00:00Z' },
    { ...row('finished', { question_ids: ['ask-finished'] }, 'Finished work'), state: 'finished' },
    row('close', { question_ids: [], proposal: proposal('close') }, 'Voice notes'),
    row('merge', { question_ids: [], proposal: proposal('merge', 'merge') }, 'Offline trails'),
    row('return', { question_ids: [], proposal: proposal('return', 'defer') }, 'Garden beds'),
    row('hold', { question_ids: [], hold: { revision: 'h', until: null } }, 'Kitchen lighting'),
    row('ordinary', { question_ids: [] }, 'Practice timer'),
  ];
  const calls = [], answers = [], store = new Map();
  const state = { threads, questions, calls, answers, refusal: '', show: null, changed: false, appends: [] };
  const lookup = id => threads.find(item => item.thread_id === id);
  const cc = {
    threadScopeGet: async () => scope,
    threadList: async () => ({ ...wire.list, view: 'open_attention', threads: structuredClone(threads) }),
    async threadShow(_ns, id) {
      const thread = lookup(id);
      const show = { ...wire.show, ...structuredClone(thread), lead: null, lead_qualifies: false,
        append_protocol: undefined, append_target: null,
        waiting_for_operator: thread.state === 'open' ? thread.rolling.question_ids.slice() : [] };
      return state.show ? state.show(show) : show;
    },
    threadTimeline: async () => ({ type: 'thread_ledger.timeline.ok', entries: [], next_key: null }),
    threadAppend: async (_ns, args) => state.appends.push(args),
    promptList: async () => ({ type: 'prompt.list.ok', questions: structuredClone(questions) }),
    async threadQuestion(_ns, id, request_id) {
      if (state.refusal === 'denied') throw new Error('Thread unavailable');
      const question = structuredClone(questions.find(item => item.question_id === id));
      if (state.refusal === 'moved') question.current_thread_id = 'other';
      if (state.refusal === 'stale') question.notification_id += '-old';
      return { type: 'prompt.status.ok', request_id, question };
    },
    async notificationResolve(id, kind, payload) {
      answers.push({ id, kind, payload });
      const index = questions.findIndex(item => item.notification_id === id);
      const [q] = questions.splice(index, 1);
      const thread = lookup(q.current_thread_id);
      thread.rolling.question_ids = []; thread.waiting = false;
      return { ok: true };
    },
    async threadReviewAnswer(_ns, payload) {
      calls.push(payload);
      const { request_id, thread_id, type, selections, text, release_hold } = payload;
      const thread = lookup(thread_id);
      if (state.changed) return { type: type + '.error', request_id, thread_id, error_code: 'thread_revision_conflict' };
      const { proposal } = thread.rolling;
      const outcome = release_hold ? 'released' : text ? 'feedback' : selections[0] === 'not_now' ? 'dismissed'
        : selections[0] === 'keep_open' ? 'held' : { close: 'closed', merge: 'merged', defer: 'deferred' }[proposal.kind];
      thread.rolling = { question_ids: [] };
      if (outcome === 'held') thread.rolling.hold = { revision: 'new-hold', until: null };
      if (outcome === 'dismissed') {
        const next = structuredClone(proposal);
        next.revision += '-dismissed'; next.dismissed = true;
        next.question.question_id += '-dismissed';
        next.question.envelope.question_id = next.question.question_id;
        next.question.notification_id += '-dismissed';
        thread.rolling.proposal = next;
      }
      if (outcome === 'closed') thread.state = 'finished';
      return { type: type + '.ok', request_id, thread_id, outcome };
    },
  };
  const controller = createQuestions({ document: env.document, cc, notifications });
  const boundary = createThreadShellBoundary({ readScope: cc.threadScopeGet });
  const panel = await mountThreadPanel(host, { env, cc, boundary, questionController: () => controller,
    openStore: async () => ({ close() {}, transact: async fn => fn({ get: async key => store.get(key),
      put: async (key, value) => store.set(key, structuredClone(value)) }) }) });
  return Object.assign(state, { panel, controller, async close() { await panel.destroy(); controller.dispose(); } });
}
module.exports.openReview = openReview;
