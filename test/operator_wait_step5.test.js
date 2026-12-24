'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const { JSDOM } = require('jsdom');
const { mountLanesCard } = require('../renderer/next/lanes');
const { createQuestionNotifications } = require('../renderer/next/question_notifications');

const until = '2099-06-20T09:00:00Z';
const parkDate = '2026-12-03';
const parkReason = 'Resume after the review';

const goal = (rank, extra = {}) => ({
  goal_id: 'goal-' + rank, title: 'Goal ' + rank, rank, state: 'in_progress',
  done: 0, total: 1, moving: 0, blocked: 1, working: false, ...extra,
});

const feedOn = { getFeed: () => ({ read: async () => ({ type: 'work_lanes.updates.ok', rows: [], next: null, new_total: 0, head: 0 }), mark: async () => ({ type: 'work_lanes.updates.seen.ok', mark: 1 }) }), subscribe: () => () => {} };

function mountLanes(t, { goals, preview = goals, selected, members = [], full = true, updates = null } = {}) {
  const dom = new JSDOM('<main></main>');
  const root = dom.window.document.querySelector('main');
  const letter = row => row.blocked ? 'b' : row.moving ? 'm' : 'q';
  const lane = {
    lane_id: 'fixture-lane', title: 'Workspace', state: 'active', detail_revision: 'revision',
    goals: preview, goals_total: goals.length, goal_road: null, goal_classes: preview.map(letter).join('') + '-',
    goal_counts: [goals.filter(row => letter(row) === 'm').length, goals.filter(row => row.blocked).length, goals.filter(row => letter(row) === 'q').length, 0],
    progress: { members: [], members_total: members.length },
  };
  const reply = {
    type: 'work_lanes.show.ok', lane: { lane_id: lane.lane_id }, detail_revision: lane.detail_revision,
    projection: { goals, selected_goal: selected, members }, members, members_total: members.length,
  };
  const control = mountLanesCard(root, {
    getState: () => ({ inventory: { lanes: [lane], counts: { open: 1 } } }),
    reads: { getRead: () => full ? { status: 'held', reply } : null },
    updates,
  });
  t.after(() => { control.destroy(); dom.window.close(); });
  return { root, control, lane };
}

test('full web goal list keeps open goals in sent order, folds a parked goal into Parked with its date, and the goal still lists its items', t => {
  const parked = goal(0, { parked_at: parkDate, blocked: 0 });
  const activeGoals = Array.from({ length: 64 }, (_, index) => goal(index + 1));
  const goals = [...activeGoals, parked];
  const members = [{ spec_id: 'fixture-item', goal_id: parked.goal_id, title: 'Review notes', status: 'backlog' }];
  const { control, root, lane } = mountLanes(t, {
    goals, preview: goals.slice(0, 8), members, selected: { ...parked, parked: { at: parkDate, reason: parkReason } },
  });
  control.openLane(lane.lane_id);
  const titles = [...root.querySelectorAll('[data-testid="next-lanes-lane-group-blocked"] .next-lanes-goalrow-title')];
  assert.deepEqual(titles.map(node => node.textContent), activeGoals.map(row => row.title));
  assert.equal(root.querySelector('[data-testid="next-lanes-goal-meter-goal-1-label"] b').textContent, '0/1');
  assert.equal(root.querySelector('[data-goal-id="goal-0"]'), null, 'a parked goal waits in its fold');
  root.querySelector('[data-testid="next-lanes-fold-parked-goals"]').click();
  assert.equal(root.querySelector('[data-testid="next-lanes-fold-parked-goals-row-goal-0"] .next-lanes-fold-when').textContent, 'parked 2026-12-03');
  control.openGoal(lane.lane_id, parked.goal_id, parked.title);
  assert.equal(root.querySelector('[data-testid="next-lanes-goal-parked-reason"]').textContent, 'Parked 2026-12-03 · Resume after the review');
  assert.match(root.textContent, /Review notes/);
});

test('web home card leads with the first two previews that are neither finished nor parked, and only while the updates feed is on', t => {
  const goals = [goal(1, { moving: 1, blocked: 0 }), goal(2), goal(0, { parked_at: parkDate }), goal(3, { moving: 1, blocked: 0 })];
  const { root } = mountLanes(t, { goals, updates: feedOn });
  const lead = [...root.querySelectorAll('[data-testid^="next-lanes-goal-line-fixture-lane-"]')].map(node => node.textContent);
  assert.equal(lead.length, 2);
  assert.match(lead[0], /^Goal 1/);
  assert.match(lead[1], /^Goal 2/);
  assert.doesNotMatch(lead.join(' '), /Goal 0|Goal 3/);
  const off = mountLanes(t, { goals });
  assert.equal(off.root.querySelector('[data-testid^="next-lanes-goal-line-fixture-lane-"]'), null, 'no lead goals without the feed');
});

const notification = (id, fields = {}) => ({
  notification_id: 'notice-' + id, producer: 'agent_question.v1', state: 'open',
  answer_to_stream_id: 'fixture:asker',
  question: { question_id: id, producer_stream_id: 'fixture:asker', spec_id: null, state: 'open', ...fields },
});
const row = (id, fields = {}) => ({
  question_id: id, state: 'open', notification_id: 'notice-' + id, producer_stream_id: 'fixture:asker',
  envelope: { title: 'Review request', body: 'Check the details' }, ...fields,
});
const hasUntil = record => Object.hasOwn(record.question, 'snoozed_until');

test('web complete read applies the field to held and missing questions and clears null or an absent key', async () => {
  let rows = [row('held', { snoozed_until: until }), ...Array.from({ length: 120 }, (_, n) => row('extra-' + n, { snoozed_until: until }))];
  const index = createQuestionNotifications(() => {}, { promptList: async args => {
    assert.deepEqual(args, { open: true });
    return { questions: rows };
  } });
  const held = () => index.values().find(record => record.question.question_id === 'held');
  index.frame({ type: 'notification', notification: notification('held', { snoozed_until: null }) });
  await index.refreshIdentities();
  assert.equal(held().question.snoozed_until, until);
  assert.equal(index.values().filter(record => record.question.snoozed_until === until).length, 121);

  rows = [row('held', { snoozed_until: null })];
  await index.refreshIdentities();
  assert.equal(held().question.snoozed_until, null);
  rows = [row('held')];
  await index.refreshIdentities();
  assert.equal(hasUntil(held()), false);
  assert.equal(index.values().length, 1);
});

test('slow web complete and capped list rows keep a newer snooze and a newer return', async () => {
  const index = createQuestionNotifications(() => {}, {
    promptList: () => new Promise(resolve => { reply = resolve; }),
  });
  let reply;
  const current = () => index.values()[0];
  for (const [stale, currentFields] of [[null, { snoozed_until: until }], [until, { snoozed_until: null }]]) {
    const before = index.readVersion?.();
    const read = index.refreshIdentities();
    await Promise.resolve();
    index.frame({ type: 'notification', notification: notification('held', currentFields) });
    reply({ questions: [row('held', { snoozed_until: stale })] });
    await read;
    assert.equal(current().question.snoozed_until, currentFields.snoozed_until);
    index.ingest([notification('held', { snoozed_until: stale })], before);
    assert.equal(current().question.snoozed_until, currentFields.snoozed_until);
  }

  index.frame({ type: 'notification', notification: notification('held', { snoozed_until: until }) });
  index.frame({ type: 'notification', notification: notification('held') });
  assert.equal(hasUntil(current()), false);
});

function questionControls(t, { notifications, dom = new JSDOM('<div id="list"></div><div id="card"></div>', { url: 'https://fixture.example' }), ...options } = {}) {
  const { createQuestions } = require('../renderer/next/questions');
  const document = dom.window.document;
  const list = document.querySelector('#list');
  const card = document.querySelector('#card');
  const inventory = { lanes: [{ lane_id: 'fixture-lane', title: 'Workspace', goals: [], goals_total: 0,
    members: [{ spec_id: 'fixture-item', title: 'Review notes', goal_id: null }], members_total: 1 }] };
  const control = createQuestions({ document, inventory, notifications, storage: dom.window.localStorage, ...options });
  control.mountList(list);
  control.mountCards(card, { level: 'lane', laneId: 'fixture-lane' });
  t.after(() => { control.dispose(); dom.window.close(); });
  return { dom, list, card, control };
}

function cardQuestion(id, fields = {}) {
  const record = notification(id, { spec_id: 'fixture-item', ...fields });
  return { ...record, title: 'Question ' + id, body: 'Review the note', actions: [{ kind: 'yes_no' }], question: {
    ...record.question, response_mode: 'single_choice', options: [{ label: 'Approve', value: 'yes' }],
  } };
}

function clickText(root, label) {
  const target = [...root.querySelectorAll('button,summary')].find(node => node.textContent.trim() === label);
  assert.ok(target, 'Expected the action ' + label);
  target.click();
}

test('snoozed web cards leave counts and inline placements, stay in Later and return live', t => {
  const now = '2026-12-03T09:00:00Z';
  t.mock.method(Date, 'now', () => Date.parse(now));
  const due = cardQuestion('due', { snoozed_until: now });
  const sleeping = cardQuestion('sleeping', { snoozed_until: until });
  const { list, card, control } = questionControls(t, { notifications: [sleeping, due] });
  assert.equal(control.getSnapshot().openCount, 1);
  assert.deepEqual(control.getSnapshot().bySpec.get('fixture-item').map(item => item.id), ['due']);
  assert.equal(card.querySelector('article').dataset.questionId, 'due');
  const fold = list.querySelector('details');
  assert.equal(fold?.open, false);
  assert.equal(fold?.querySelector('summary').textContent, 'Later · 1');
  clickText(list, 'Later · 1');
  assert.equal(list.querySelector('time')?.dateTime, until);
  assert.equal(list.querySelector('time')?.textContent, new Date(until).toLocaleString());

  control.update({ notifications: [cardQuestion('sleeping', { snoozed_until: null }), due] });
  assert.equal(control.getSnapshot().openCount, 2);
  assert.equal(list.querySelector('details'), null);
  assert.ok(list.querySelector('[data-question-id="sleeping"]'));
  assert.equal(card.querySelector('article').dataset.questionId, 'sleeping');
});

test('a web restart presents a return once on the opened lane card', t => {
  const ordinary = cardQuestion('ordinary', { snoozed_until: null });
  const sleeping = cardQuestion('sleeping', { snoozed_until: until });
  const returned = cardQuestion('sleeping', { snoozed_until: null });
  const first = questionControls(t, { notifications: [ordinary, sleeping] });
  assert.equal(first.card.querySelector('article').dataset.questionId, 'ordinary');
  first.control.dispose();

  first.card.hidden = true;
  const hiddenRestart = questionControls(t, { dom: first.dom, notifications: [ordinary, returned] });
  hiddenRestart.control.dispose();
  first.card.hidden = false;
  const restarted = questionControls(t, { dom: first.dom, notifications: [ordinary, returned] });
  assert.equal(restarted.control.getSnapshot().openCount, 2);
  assert.equal(restarted.card.querySelector('article').dataset.questionId, 'sleeping');
  restarted.card.querySelector('[aria-label="Previous question"]').click();
  restarted.control.update();
  assert.equal(restarted.card.querySelector('article').dataset.questionId, 'ordinary');
  restarted.control.dispose();

  const nextRestart = questionControls(t, { dom: first.dom, notifications: [ordinary, returned] });
  assert.equal(nextRestart.card.querySelector('article').dataset.questionId, 'ordinary');
});

test('a Later heading passes the displayed lane placement to navigation', t => {
  const onOpenSpec = t.mock.fn();
  const { list } = questionControls(t, {
    notifications: [cardQuestion('later', { snoozed_until: until })], onOpenSpec,
  });
  clickText(list, 'Later · 1');
  list.querySelector('.next-question-heading-link').click();
  assert.equal(onOpenSpec.mock.callCount(), 1);
  const [specId, placement] = onOpenSpec.mock.calls[0].arguments;
  assert.equal(specId, 'fixture-item');
  assert.equal(placement?.laneId, 'fixture-lane');
});

test('a Later card retries its failed placement lookup', t => {
  const retryQuestionIdentity = t.mock.fn(async () => true);
  const card = cardQuestion('later', { spec_id: undefined, snoozed_until: until });
  const { list } = questionControls(t, {
    notifications: [{ ...card, question_identity_pending: true, question_identity_failed: true }],
    retryQuestionIdentity,
  });
  clickText(list, 'Later · 1');
  clickText(list, 'Retry');
  assert.equal(retryQuestionIdentity.mock.callCount(), 1);
});

test('web Later is gated by the durable field and applies the longest preset to the displayed question', async t => {
  const now = Date.parse('2026-12-03T09:00:00Z');
  t.mock.method(Date, 'now', () => now);
  const preset = t.mock.fn(async () => ({ ok: true }));
  const { list, card } = questionControls(t, {
    notifications: [cardQuestion('old'), cardQuestion('current', { snoozed_until: null })],
    cc: { promptSnooze: preset },
  });
  assert.doesNotMatch(list.querySelector('[data-question-id="old"]').textContent, /Later/);
  assert.doesNotMatch(card.textContent, /Later/);
  card.querySelector('[aria-label="Next question"]').click();
  clickText(card, 'Later');
  const presets = [...card.querySelectorAll('button')].map(button => button.textContent).filter(text => /^\d+ (hour|day|week)/.test(text));
  assert.deepEqual(presets, ['1 hour', '4 hours', '1 day', '3 days', '1 week', '30 days']);
  clickText(card, '30 days');
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(preset.mock.calls.map(call => call.arguments[0]), [
    { question_id: 'current', until: new Date(now + 30 * 86_400_000).toISOString() },
  ]);
});

test('web Something else sends one assistant message and uses the existing send retry state', async t => {
  let status = { status: 'dispatched' };
  const send = t.mock.fn(() => 'send-later');
  const retry = t.mock.fn(() => true);
  const snooze = t.mock.fn();
  const { card, control } = questionControls(t, {
    notifications: [cardQuestion('current', { snoozed_until: null })],
    cc: { promptSnooze: snooze }, sendLaterMessage: send, retryLaterMessage: retry,
    laterMessageState: () => status,
  });
  clickText(card, 'Later');
  clickText(card, 'Something else');
  const input = card.querySelector('[aria-label="When should this question return?"]');
  assert.ok(input);
  input.value = 'After the next review';
  input.dispatchEvent(new card.ownerDocument.defaultView.Event('input', { bubbles: true }));
  clickText(card, 'Send to front desk');
  assert.deepEqual(send.mock.calls.map(call => call.arguments[0]), ['Later for question current "Question current": After the next review']);
  assert.equal(snooze.mock.callCount(), 0);
  assert.equal(control.getSnapshot().openCount, 1);
  const sending = [...card.querySelectorAll('button')].find(button => button.textContent === 'Sending…');
  assert.equal(sending?.disabled, true);
  sending.dispatchEvent(new card.ownerDocument.defaultView.MouseEvent('click', { bubbles: true }));
  assert.equal(retry.mock.callCount(), 0);
  assert.doesNotMatch(card.textContent, /Message could not be sent/);

  status = { status: 'failed', error: 'Send failed' };
  control.update();
  assert.match(card.textContent, /Send failed/);
  clickText(card, 'Retry');
  assert.deepEqual(retry.mock.calls.map(call => call.arguments[0]), ['send-later']);
  status = { status: 'sent' };
  control.update();
  assert.match(card.textContent, /Message sent/);
  assert.equal(send.mock.callCount(), 1);
});

test('web Later uses the existing answer route and can bring back a question', async t => {
  const resolve = t.mock.fn(async () => ({ ok: true }));
  const snooze = t.mock.fn(async () => ({ ok: true }));
  const { list, control } = questionControls(t, {
    notifications: [cardQuestion('answer', { snoozed_until: until }), cardQuestion('return', { snoozed_until: until })],
    cc: { notificationResolve: resolve, promptSnooze: snooze },
  });
  clickText(list, 'Later · 2');
  const answer = list.querySelector('article[data-question-id="answer"]');
  clickText(answer, 'Approve');
  clickText(answer, 'Send answer');
  await new Promise(done => setImmediate(done));
  assert.deepEqual(resolve.mock.calls.map(call => call.arguments.slice(0, 2)), [['notice-answer', 'yes_no']]);
  assert.equal(control.getSnapshot().openCount, 0);
  const returned = list.querySelector('article[data-question-id="return"]');
  clickText(returned, 'Bring back now');
  await new Promise(done => setImmediate(done));
  assert.deepEqual(snooze.mock.calls.map(call => call.arguments[0]), [{ question_id: 'return', until: null }]);
});

test('switched Later preserves presets and opens Threads without disclosing question text', t => {
  const open = t.mock.fn(), send = t.mock.fn(), snooze = t.mock.fn();
  const { card } = questionControls(t, {
    notifications: [cardQuestion('current', { snoozed_until: null })],
    cc: { promptSnooze: snooze }, sendLaterMessage: send, threadHome: () => true, openThreads: open,
  });
  clickText(card, 'Later');
  assert.match(card.textContent, /1 hour/);
  assert.doesNotMatch(card.textContent, /Something else/);
  clickText(card, 'Open Threads');
  assert.equal(open.mock.callCount(), 1);
  assert.equal(send.mock.callCount(), 0);
  assert.equal(snooze.mock.callCount(), 0);
});
