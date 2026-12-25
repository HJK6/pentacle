'use strict';

// A drawn Atlas page keeps what it showed while its lane is read again, and the lane's question cards are drawn in every
// state of the page, with an open card keeping its typed words and its running recording. The page is the card over the
// real read controller and the real questions module, over a fake daemon whose reads can be held. Every name is invented.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const { mountLanesCard } = require('../renderer/next/lanes');
const { createLaneReads } = require('../renderer/next/lane_reads');
const { createQuestions } = require('../renderer/next/questions');

const LANE_ID = 'lane_harbour';
const REV_A = 'a'.repeat(64);
const REV_B = 'b'.repeat(64);
const ITEMS = 12;
const QUESTION_ID = 'q-harbour-review';
const QUESTION_SPEC = 'spec-harbour-10'; // past the inventory's eight-item preview: placed through the lane read only
const TYPED = 'Raise the north rail';
const SAID = 'and paint the bollards';

const FIXTURE = path.join(__dirname, '..', 'services', 'chat-stream-v2', 'tests', 'fixtures', 'typed_cards_v1.json');
const REVIEW = JSON.parse(fs.readFileSync(FIXTURE, 'utf8')).cards.find(card => card.id === 'review');
const SHA = n => String(n).repeat(64).slice(0, 64);

/** A review question on one item, as the daemon sends it, with the fixture's zero hashes made distinct. */
function reviewNotice(id = QUESTION_ID, specId = QUESTION_SPEC) {
  let counter = 0;
  const card = JSON.parse(JSON.stringify(REVIEW).replace(/0{64}/g, () => SHA((counter++ % 9) + 1)));
  card.card.design.current = true;
  return {
    notification_id: `notice-${id}`, producer: 'agent_question.v1', state: 'open', severity: 'info',
    created_at: new Date(Date.now() - 5 * 60000).toISOString(), title: card.title, body: card.body, actions: [{ kind: 'yes_no' }],
    question: { question_id: id, producer_stream_id: 'fixture:v2-lead', response_mode: card.response_mode, options: card.options,
      state: 'open', answer: null, snoozed_until: null, allow_custom: true, card: card.card, spec_id: specId },
  };
}

const OTHER_ID = 'lane_anchorage';

/**
 * A lane of twelve items on two goals; reads answer at once or are held until released or failed. With `other`, a second
 * lane comes first in the inventory, its preview short of its nine items, so the questions read it before the harbour.
 */
function createWorld({ other = false } = {}) {
  const world = { revision: REV_A, version: 1, hold: false, held: [], calls: [], goalTitle: 'South quay', itemTitle: null, movedTo: null, other, seat: 'idle' };
  world.members = () => Array.from({ length: ITEMS }, (_, index) => {
    const n = String(index + 1).padStart(2, '0');
    const specId = `spec-harbour-${n}`;
    const goalId = specId === QUESTION_SPEC && world.movedTo ? world.movedTo : index < 6 ? 'g-north' : 'g-south';
    return { spec_id: specId, goal_id: goalId, title: specId === QUESTION_SPEC && world.itemTitle ? world.itemTitle : `Mooring ${n}`,
      status: 'in_progress', progress_at: '2026-12-20T12:00:00Z', ac_checked: 1, ac_total: 3 };
  });
  world.goals = () => [
    { goal_id: 'g-north', title: 'North quay', rank: 1, pos: 0, state: 'in_progress', total: 6, done: 0, moving: 6, blocked: 0, working: false },
    { goal_id: 'g-south', title: world.goalTitle, rank: 2, pos: 1, state: 'in_progress', total: 6, done: 0, moving: 6, blocked: 0, working: false },
  ];
  // As the service (work_lane_progress.py): the inventory previews the first eight items only.
  world.lane = () => ({
    lane_id: LANE_ID, title: 'Harbour moorings', icon: 'flask', detail_revision: world.revision, version: world.version,
    goals: world.goals(), goals_total: 2, goal_road: 'mm', goal_classes: 'mm-',
    progress: { members: world.members().slice(0, 8), members_total: ITEMS },
  });
  world.otherMembers = () => Array.from({ length: 9 }, (_, index) => ({ spec_id: `spec-anchor-${String(index + 1).padStart(2, '0')}`, goal_id: 'g-east',
    title: `Buoy ${index + 1}`, status: 'in_progress', ...(index === 0 ? { lead_seat: { stream_id: 'fixture:anchor-lead', activity: world.seat } } : {}) }));
  world.otherGoals = () => [{ goal_id: 'g-east', title: 'East buoys', rank: 1, pos: 0, state: 'in_progress', total: 9, done: 0, moving: 9, blocked: 0, working: false }];
  world.otherLane = () => ({
    lane_id: OTHER_ID, title: 'Anchorage buoys', icon: 'flask', detail_revision: REV_A, version: 1, goals: world.otherGoals(), goals_total: 1,
    goal_road: 'm', goal_classes: 'm-', progress: { members: world.otherMembers().slice(0, 8), members_total: 9 },
  });
  world.inventory = () => ({ lanes: [...(world.other ? [world.otherLane()] : []), world.lane()], truncated: false, counts: { open: world.other ? 2 : 1 } });
  // A full page as the daemon answers it; without a cursor the controller reads in full each time.
  world.reply = (options, laneId = LANE_ID) => {
    const other = laneId === OTHER_ID;
    const all = (other ? world.otherMembers() : world.members()).filter(member => !options.goalId || member.goal_id === options.goalId);
    const start = options.membersAfter ? all.findIndex(member => member.spec_id === options.membersAfter) + 1 : 0;
    const page = all.slice(start, start + (options.membersLimit || 32));
    const next = start + page.length < all.length ? page[page.length - 1].spec_id : null;
    const goals = other ? world.otherGoals() : world.goals();
    const projection = { lane_id: laneId, goals, goals_total: goals.length, goal_classes: other ? 'm-' : 'mm-', goal_road: other ? 'm' : 'mm',
      members: page.map(member => ({ spec_id: member.spec_id, goal_id: member.goal_id, title: member.title })), members_total: all.length, members_next: next,
      ...(options.goalId ? { selected_goal: goals.find(goal => goal.goal_id === options.goalId) } : {}) };
    return {
      type: 'work_lanes.show.ok', lane: { lane_id: laneId, version: other ? 1 : world.version, members: page.map(member => member.spec_id) },
      projection, members: page, members_total: all.length, members_next: next, detail_revision: other ? REV_A : world.revision,
      events: [], events_total: 0, updates: [], work_index: { available: true }, explicit_member_positions: {},
      ...(options.withSlices ? { slices: [], slice_links: {} } : {}),
    };
  };
  world.show = (laneId, options) => {
    world.calls.push({ laneId, options });
    const reply = world.reply(options, laneId);
    if (!world.hold || options.withSlices) return Promise.resolve(reply);
    return new Promise((resolve, reject) => world.held.push({ resolve: () => resolve(reply), reject }));
  };
  world.release = () => { world.hold = false; for (const read of world.held.splice(0)) read.resolve(); };
  world.fail = () => { world.hold = false; for (const read of world.held.splice(0)) read.reject(new Error('timed out')); };
  return world;
}

const settle = async () => { for (let i = 0; i < 40; i += 1) await new Promise(resolve => setImmediate(resolve)); };

/** The recording as the typed question tests fake it: it starts at once and gives its words when finished. */
function dictation() {
  const log = [];
  let resolveStop;
  const controller = {
    log,
    supported: () => true,
    start: async () => { log.push('start'); },
    stop: () => { log.push('stop'); return new Promise(resolve => { resolveStop = () => resolve(SAID); }); },
    cancel: async () => { log.push('cancel'); },
    poll: () => ({ level: 0.5, durationMs: 1500 }),
    finish: () => resolveStop(),
    take: () => controller,
  };
  return controller;
}

/**
 * jsdom has no layout, so a scroll offset never clamps. As in a browser, the Atlas body here holds an offset only as far
 * as what it holds reaches: forty pixels for each drawn part of the page past the first three.
 */
function clampScroll(window) {
  const native = Object.getOwnPropertyDescriptor(window.Element.prototype, 'scrollTop');
  Object.defineProperty(window.HTMLElement.prototype, 'scrollTop', {
    configurable: true,
    get() { return this.classList.contains('next-lanes-scroll') ? this.heldOffset || 0 : native ? native.get.call(this) : 0; },
    set(value) {
      if (!this.classList.contains('next-lanes-scroll')) { native?.set.call(this, value); return; }
      const parts = this.querySelectorAll('[data-testid^="next-lanes-"]').length;
      this.heldOffset = Math.max(0, Math.min(Number(value) || 0, (parts - 3) * 40));
    },
  });
}

function mount(t, world = createWorld(), { question = true, readFirst = null } = {}) {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  let clock = 100000;
  const dom = new JSDOM('<!doctype html><html><body><div id="root"></div></body></html>', { url: 'https://example.test/' });
  const { window } = dom;
  clampScroll(window);
  let visibility = 'visible';
  Object.defineProperty(window.document, 'visibilityState', { configurable: true, get: () => visibility });
  const root = window.document.getElementById('root');
  const reads = createLaneReads({ show: world.show, now: () => clock, document: window.document });
  reads.updateInventory(world.inventory());
  // A lane read before anything else (opened earlier, say) comes first among the controller's reads.
  if (readFirst) void reads.requestMembers(readFirst);
  const voice = dictation();
  const sent = [];
  let shown = null;
  const questions = createQuestions({
    document: window.document, inventory: world.inventory(), notifications: question ? [reviewNotice()] : [], laneReads: reads, storage: null, dictation: voice,
    design: { open: target => { shown = target; }, showing: () => shown, close: () => { shown = null; }, navigate: target => { shown = target; } },
    cc: {
      notificationResolve: async (...args) => { sent.push(args); return { ok: true }; },
      chatFetchBlob: async () => ({ ok: true, content_b64: 'AAAA' }),
      promptList: async () => ({ ok: true, questions: [] }),
    },
  });
  let card = null;
  questions.subscribe(() => card?.render());
  card = mountLanesCard(root, { getState: () => ({ inventory: world.inventory(), current: true }), reads, questions, now: () => clock });
  t.after(() => { card.destroy(); questions.dispose(); window.close(); });
  // Every drawn state: each draw the card makes on a change of the reads or of the questions is looked at right after it,
  // inside the same synchronous run (these listeners come after the card's own), and the observer adds every other change.
  const frames = [];
  questions.subscribe(() => frames.push(look()));
  reads.subscribe(() => frames.push(look()));
  const observer = new window.MutationObserver(() => frames.push(look()));
  observer.observe(root, { childList: true, subtree: true });
  t.after(() => observer.disconnect());
  function look() {
    const q = testid => root.querySelector(`[data-testid="${testid}"]`);
    const cardNode = root.querySelector(`.next-lanes-scroll .next-question-card[data-question-id="${QUESTION_ID}"]`);
    return {
      level: root.querySelector('.next-lanes-scroll')?.dataset.level || null,
      lanePage: !!q('next-lanes-lane'),
      loading: !!(q('next-lanes-lane-loading') || q('next-lanes-item-loading')),
      paging: !!q('next-lanes-members-paging'),
      retry: q('next-lanes-detail-retry')?.textContent || q('next-lanes-goal-retry')?.textContent || null,
      goals: [...root.querySelectorAll('[data-lanes-action="open-goal"]')].map(node => node.dataset.goalTitle),
      items: [...root.querySelectorAll('[data-testid^="next-lanes-spec-row-"]')].map(node => node.dataset.specTitle),
      card: !!cardNode,
      cardFirst: !!cardNode && !!root.querySelector('.next-lanes-scroll .next-lanes-question-cards')
        && [...root.querySelector('.next-lanes-scroll').querySelectorAll('.next-lanes-question-cards, [data-testid="next-lanes-detail-retry"], [data-testid="next-lanes-lane-loading"]')][0]?.classList.contains('next-lanes-question-cards'),
      draft: cardNode?.querySelector('.nq-feedback-text')?.value ?? null,
      recording: !!cardNode && cardNode.querySelector('.nq-feedback .next-voice-panel')?.hidden === false,
      title: root.querySelector('[data-testid="next-lanes-header-title"]')?.textContent || null,
      scrollTop: root.querySelector('.next-lanes-scroll')?.scrollTop ?? null,
    };
  }
  const placements = [];
  questions.subscribe(snapshot => {
    const item = snapshot.list.find(entry => entry.id === QUESTION_ID);
    placements.push(item ? `${item.placement.kind}:${item.placement.goalId || ''}` : 'none');
  });
  return {
    world, root, card, reads, questions, voice, sent, frames, placements, look, window,
    tick(ms) { clock += ms; t.mock.timers.tick(ms); },
    // An inventory push, as entry.js applies it to the reads and the questions.
    push() { reads.updateInventory(world.inventory()); questions.update({ inventory: world.inventory() }); card.render(); },
    setVisibility(state) { visibility = state; window.document.dispatchEvent(new window.Event('visibilitychange')); },
    scroller: () => root.querySelector('.next-lanes-scroll'),
  };
}

/** Opens the question's feedback box on the page, types into it, and starts a recording. */
async function speakFeedback(page) {
  const node = page.root.querySelector(`.next-question-card[data-question-id="${QUESTION_ID}"]`);
  assert.ok(node, 'the question card is on the page');
  const give = [...node.querySelectorAll('.nq-secondary')].find(button => button.textContent === 'Give feedback');
  assert.ok(give, 'the card offers Give feedback');
  give.click();
  const box = page.root.querySelector('.nq-feedback-text');
  box.value = TYPED;
  box.dispatchEvent(new page.window.Event('input', { bubbles: true }));
  page.root.querySelector('.nq-mic').click();
  await settle();
  assert.deepEqual(page.voice.log, ['start']);
  assert.equal(page.look().recording, true, 'the recording runs');
}

/** The lane changes (a new detail revision and version), and every detail read it starts is held. */
async function changeLane(page, change = () => {}, { read = true } = {}) {
  page.world.hold = true;
  page.world.revision = REV_B;
  page.world.version += 1;
  change(page.world);
  const before = page.world.calls.length;
  page.frames.length = 0;
  page.placements.length = 0;
  page.push();
  await settle();
  if (!read) return;
  assert.ok(page.world.held.length > 0, 'the change starts a held read');
  assert.ok(page.world.calls.length > before);
}

/** The hold of 2.5 s, step by step; at each step the page must still be what `still` says. */
async function holdFor(page, still) {
  for (let ms = 0; ms < 2500; ms += 100) {
    page.tick(100);
    await settle();
    still(page.look(), `${ms + 100} ms into the read`);
  }
  for (const [index, frame] of page.frames.entries()) still(frame, `drawn state ${index} during the read`);
}

async function openLanePage(t) {
  const page = mount(t);
  page.card.openLane(LANE_ID);
  await settle();
  const first = page.look();
  assert.equal(first.lanePage, true, 'the lane page is drawn');
  assert.ok(first.goals.includes('South quay'));
  assert.equal(first.card, true, 'the card of the tenth item is on the lane page, placed through the lane read');
  page.scroller().scrollTop = 120;
  assert.equal(page.scroller().scrollTop, 120, 'the drawn page holds the offset');
  return page;
}

test('a drawn lane page keeps its goals, its open card, the typed words, the recording and its offset while the lane is read again', async t => {
  const page = await openLanePage(t);
  await speakFeedback(page);
  await changeLane(page, world => { world.goalTitle = 'South quay, rebuilt'; });
  await holdFor(page, (state, when) => {
    assert.equal(state.loading, false, `${when}: no Loading lane`);
    assert.equal(state.lanePage, true, `${when}: the page stays`);
    assert.deepEqual(state.goals, ['North quay', 'South quay'], `${when}: the goals it showed`);
    assert.equal(state.card, true, `${when}: the card stays`);
    assert.equal(state.draft, TYPED, `${when}: with its typed words`);
    assert.equal(state.recording, true, `${when}: and its recording`);
    assert.equal(state.scrollTop, 120, `${when}: at the same offset`);
  });
  assert.deepEqual(page.voice.log, ['start'], 'nothing stopped or threw away the recording');
  assert.ok(page.placements.every(placement => placement === 'lane_goal:g-south'), page.placements.join(' '));

  page.frames.length = 0;
  page.world.release();
  await settle();
  const drawnNew = page.frames.findIndex(frame => frame.goals.includes('South quay, rebuilt'));
  assert.ok(drawnNew >= 0, 'the answer is drawn');
  assert.ok(page.frames.slice(0, drawnNew).every(frame => frame.goals.includes('South quay')), 'the old page until the answer');
  assert.ok(page.frames.every(frame => frame.lanePage && frame.card && !frame.loading), 'the answer replaces the page in one draw');
  assert.equal(page.look().scrollTop, 120);

  page.root.querySelector('.nq-feedback-send').click();
  await settle();
  assert.deepEqual(page.voice.log, ['start', 'stop']);
  page.voice.finish();
  await settle();
  assert.deepEqual(page.voice.log, ['start', 'stop', 'cancel'], 'the finished take is let go once');
  assert.equal(page.sent.length, 1, 'the feedback is sent');
  assert.deepEqual(page.sent[0][2], { custom_text: `${TYPED}\n${SAID}`, submit: true }, 'with the typed and the spoken words');
});

test('when the read again fails, the card stays with its words and recording, above the retry line that stands for the page', async t => {
  const page = await openLanePage(t);
  await speakFeedback(page);
  await changeLane(page);
  page.frames.length = 0;
  page.world.fail();
  await settle();
  const state = page.look();
  assert.match(state.retry || '', /^Request timed out · Retry$/, 'the retry line, as F13');
  assert.equal(state.lanePage, false, 'in place of the page, as F13');
  assert.equal(state.loading, false);
  assert.equal(state.card, true, 'the card stays');
  assert.equal(state.cardFirst, true, 'above the retry line');
  assert.equal(state.draft, TYPED);
  assert.equal(state.recording, true);
  assert.ok(page.frames.every(frame => frame.card), 'no draw went without the card');
  assert.deepEqual(page.voice.log, ['start']);
  assert.ok(page.placements.every(placement => placement === 'lane_goal:g-south'), page.placements.join(' '));
});

test('before the first answer of a visit the lane page says Loading lane, with its question cards above it', async t => {
  const world = createWorld();
  const page = mount(t, world);
  // The question is placed through a first, answered read; the page itself is opened while its own read is held.
  await settle();
  assert.deepEqual(page.placements.at(-1), 'lane_goal:g-south');
  world.hold = true;
  world.revision = REV_B;
  page.push();
  page.card.openLane(LANE_ID);
  await settle();
  const state = page.look();
  assert.equal(state.loading, true, 'the first draw of a visit still waits');
  assert.equal(state.lanePage, false);
  assert.equal(state.card, true, 'the lane\'s card is drawn before the answer');
  assert.equal(state.cardFirst, true, 'above Loading lane');
  world.release();
  await settle();
  assert.equal(page.look().lanePage, true);
});

test('a drawn goal page keeps its items, its open card and offset while the lane is read again', async t => {
  const page = await openLanePage(t);
  page.root.querySelector('[data-testid="next-lanes-goal-head-g-south"]').click();
  await settle();
  const first = page.look();
  assert.equal(first.level, 'goal');
  assert.ok(first.items.includes('Mooring 10'), 'the goal page lists its items');
  assert.equal(first.card, true);
  page.scroller().scrollTop = 120;
  assert.equal(page.scroller().scrollTop, 120);
  await speakFeedback(page);
  await changeLane(page, world => { world.itemTitle = 'Mooring 10, relined'; });
  await holdFor(page, (state, when) => {
    assert.equal(state.level, 'goal', when);
    assert.equal(state.paging, false, `${when}: no Loading more specs`);
    assert.equal(state.loading, false, when);
    assert.ok(state.items.includes('Mooring 10') && state.items.length === 6, `${when}: the items it showed`);
    assert.equal(state.card, true, `${when}: the card stays`);
    assert.equal(state.draft, TYPED, when);
    assert.equal(state.recording, true, when);
    assert.equal(state.scrollTop, 120, `${when}: at the same offset`);
  });
  page.frames.length = 0;
  page.world.release();
  await settle();
  assert.ok(page.look().items.includes('Mooring 10, relined'), 'the answer is drawn');
  assert.ok(page.frames.every(frame => frame.card && !frame.paging), 'in one draw, with the card');
  assert.deepEqual(page.voice.log, ['start']);
});

test('a drawn item page of an item past the preview keeps its page and card while the lane is read again, and when it fails', async t => {
  const page = mount(t);
  page.card.openSpec({ laneId: LANE_ID, goalId: 'g-south', specId: QUESTION_SPEC, specTitle: 'Mooring 10' });
  await settle();
  assert.equal(page.look().title, 'Mooring 10');
  assert.equal(page.look().card, true);
  await speakFeedback(page);
  await changeLane(page);
  await holdFor(page, (state, when) => {
    assert.equal(state.level, 'spec', when);
    assert.equal(state.loading, false, `${when}: no Loading lane`);
    assert.equal(state.title, 'Mooring 10', when);
    assert.equal(state.card, true, `${when}: the card stays`);
    assert.equal(state.draft, TYPED, when);
  });
  page.world.fail();
  await settle();
  const failed = page.look();
  assert.match(failed.retry || '', /^Request timed out · Retry$/, 'the retry line');
  assert.equal(failed.title, 'Mooring 10', 'above the item it kept');
  assert.ok(page.root.querySelector('[data-testid="next-lanes-spec-bar"]'), 'the kept item is drawn below it');
  assert.equal(failed.card, true, 'the card stays when the read fails');
  assert.equal(failed.cardFirst, true, 'above the retry line');
  assert.equal(failed.draft, TYPED);
  assert.equal(failed.recording, true);
  assert.deepEqual(page.voice.log, ['start']);
});

test('a question keeps its lane place while the lane is read again, follows the answer in that same draw, and is first placed only by a current read', async t => {
  const page = await openLanePage(t);
  await changeLane(page, world => { world.movedTo = 'g-north'; });
  // A second question arrives while the read is out; its item is past the preview too, so it has no place yet.
  const late = reviewNotice('q-harbour-late', 'spec-harbour-11');
  page.questions.update({ notifications: [reviewNotice(), late] });
  await settle();
  const placed = id => page.questions.getSnapshot().list.find(item => item.id === id)?.placement || null;
  assert.equal(placed(QUESTION_ID).kind, 'lane_goal');
  assert.equal(placed(QUESTION_ID).goalId, 'g-south', 'the place it had, while the read is out');
  assert.equal(placed('q-harbour-late').kind, 'unplaced', 'a first place needs a current read');
  assert.ok((page.questions.getSnapshot().byGoal.get(LANE_ID)?.get('g-south') || []).some(item => item.id === QUESTION_ID), 'the goal and its marks keep it');
  page.world.release();
  await settle();
  assert.equal(placed(QUESTION_ID).goalId, 'g-north', 'the answer moves it');
  assert.equal(placed('q-harbour-late').goalId, 'g-south');
  const sequence = page.placements.filter((value, index, all) => index === 0 || value !== all[index - 1]);
  assert.deepEqual(sequence.slice(-2), ['lane_goal:g-south', 'lane_goal:g-north'], `straight from the old place to the new: ${sequence.join(' ')}`);
});

/** Every draw seen since `from` kept the page, the card with its words, and the offset. */
function everyDraw(page, from, { level = 'lane', offset = 120 } = {}) {
  const seen = page.frames.slice(from);
  assert.ok(seen.length > 0, 'draws were seen');
  for (const [index, frame] of seen.entries()) {
    const at = `draw ${index} of ${seen.length}`;
    assert.equal(frame.level, level, at);
    assert.equal(frame.loading, false, `${at}: no Loading lane`);
    assert.equal(frame.card, true, `${at}: the card`);
    assert.equal(frame.draft, TYPED, `${at}: its typed words`);
    if (level === 'lane') assert.equal(frame.lanePage, true, `${at}: the page`);
    if (level === 'goal') assert.ok(frame.items.includes('Mooring 10') && !frame.paging, `${at}: the items`);
    if (offset != null) assert.equal(frame.scrollTop, offset, `${at}: the offset`);
  }
}

test('a second lane earlier in the reads that changes its seat in the same push never takes the page or the card away, at any draw', async t => {
  const page = mount(t, createWorld({ other: true }), { readFirst: OTHER_ID });
  await settle();
  assert.ok(page.world.calls.findIndex(call => call.laneId === OTHER_ID) < page.world.calls.findIndex(call => call.laneId === LANE_ID),
    `the other lane is read first, so its read comes first in the controller: ${page.world.calls.map(call => `${call.laneId}/${call.options.membersLimit}${call.options.withSlices ? 's' : ''}`).join(' ')}`);
  page.card.openLane(LANE_ID);
  await settle();
  assert.equal(page.look().card, true);
  page.scroller().scrollTop = 120;
  await speakFeedback(page);
  page.world.seat = 'working';
  await changeLane(page);
  everyDraw(page, 0);
  await holdFor(page, () => {});
  everyDraw(page, 0);
  page.world.release();
  await settle();
  everyDraw(page, 0);
  assert.ok(page.placements.every(placement => placement === 'lane_goal:g-south'), page.placements.join(' '));
  assert.deepEqual(page.voice.log, ['start']);
});

test('a goal read made before the lane\'s members read keeps the goal page and the card at every draw of a new revision', async t => {
  const page = mount(t, createWorld(), { question: false });
  page.card.openGoal(LANE_ID, 'g-south', 'South quay');
  await settle();
  // The question comes after the goal page made its goal read, so the members read the questions need comes second.
  page.questions.update({ notifications: [reviewNotice()] });
  await settle();
  const first = page.world.calls.findIndex(call => call.options.goalId === 'g-south');
  const members = page.world.calls.findIndex(call => !call.options.goalId && !call.options.withSlices && call.options.membersLimit !== 1);
  assert.ok(first >= 0 && members > first, 'the goal read first, then the members read');
  assert.equal(page.look().card, true);
  page.scroller().scrollTop = 120;
  await speakFeedback(page);
  await changeLane(page);
  everyDraw(page, 0, { level: 'goal' });
  await holdFor(page, () => {});
  page.world.release();
  await settle();
  everyDraw(page, 0, { level: 'goal' });
  assert.ok(page.placements.every(placement => placement === 'lane_goal:g-south'), page.placements.join(' '));
});

test('a lane that changes while the tab is hidden keeps its page, card and offset at every draw, hidden and after the return', async t => {
  const page = await openLanePage(t);
  await speakFeedback(page);
  page.setVisibility('hidden');
  await changeLane(page, undefined, { read: false });
  // Hidden, the controller does not read again: the read is held with no answer of the new pair.
  assert.equal(page.world.held.length, 0, 'no detail read while hidden');
  assert.equal(page.reads.getRead(LANE_ID, 'members').status, 'held');
  assert.equal(page.reads.getRead(LANE_ID, 'members').reply, null);
  everyDraw(page, 0);
  page.setVisibility('visible');
  await settle();
  assert.equal(page.reads.getRead(LANE_ID, 'members').status, 'loading', 'seen again, the lane is read again');
  await holdFor(page, () => {});
  page.world.release();
  await settle();
  everyDraw(page, 0);
  assert.ok(page.placements.every(placement => placement === 'lane_goal:g-south'), page.placements.join(' '));
});

test('one press of Retry on a kept page after a failed read reads once again, and the page and card stay through it', async t => {
  const page = await openLanePage(t);
  await speakFeedback(page);
  await changeLane(page);
  page.world.fail();
  await settle();
  const retry = page.root.querySelector('[data-testid="next-lanes-detail-retry"]');
  assert.ok(retry, 'the retry line');
  const before = page.world.calls.filter(call => !call.options.withSlices).length;
  page.world.hold = true;
  page.frames.length = 0;
  retry.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true }));
  await settle();
  assert.equal(page.world.calls.filter(call => !call.options.withSlices).length, before + 1, 'one read for one press');
  everyDraw(page, 0, { offset: null });
  page.world.release();
  await settle();
  everyDraw(page, 0, { offset: null });
  assert.ok(page.look().goals.includes('South quay'), 'the answer is drawn');
  assert.equal(page.look().retry, null, 'and the retry line is gone');
});
