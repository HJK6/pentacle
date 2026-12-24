// Web work-lanes panel (spec_pentacle__first_class_work_lanes_2026_10 D8, M4):
// header stats line and "Lanes (N)" sidebar section rendered from the daemon projection fixture.
import test from 'node:test';
import assert from 'node:assert/strict';
import { JSDOM } from 'jsdom';
import fixture from '../pentacle-chat-core/tests/fixtures/work-lanes-inventory.json';
import {
  applyWorkLanesFrame, emptyWorkLanesInventory, readableLaneRowStatus, workLaneEtaLabel, workLaneTapTarget,
} from 'pentacle-chat-core';
import { workLanesStatsText, renderWorkLanesPanelHtml } from '../renderer/work_lanes_panel.js';
import { mountLanesCard } from '../renderer/next/lanes.js';

const NOW = Date.parse('2026-10-07T19:01:00Z');
const inventory = applyWorkLanesFrame(emptyWorkLanesInventory(), fixture.inventory_frame);
const helpers = { tapTarget: workLaneTapTarget, etaLabel: workLaneEtaLabel, rowStatus: readableLaneRowStatus, nowMs: NOW };

function mount(html: string) {
  const dom = new JSDOM(`<div id="root">${html}</div>`);
  return dom.window.document;
}

/**
 * A lane's row on the lanes card's first page, as the phone draws it (D20 to D22): a busy lane is a card, a quiet or paused
 * one a row of the Quiet lanes fold, a parked one a row of the Parked lanes fold. The folds are opened first.
 */
function laneRow(root: HTMLElement, laneId: string) {
  for (const key of ['quiet', 'parked']) root.querySelector<HTMLButtonElement>(`[data-testid="next-lanes-fold-${key}"][aria-expanded="false"]`)?.click();
  return root.querySelector<HTMLElement>(`[data-testid="next-lanes-card-${laneId}"], [data-testid="next-lanes-fold-row-${laneId}"]`)!;
}
const foldOf = (row: HTMLElement) => row.closest<HTMLElement>('[data-testid$="-rows"]')?.dataset.testid ?? null;

test('both web rows display lifecycle, activity and question availability independently', () => {
  const source = fixture.inventory_frame.lanes.find(lane => lane.lane_id === 'wl-active-0002')!;
  const closedLead = { ...source.lead!, status: 'closed' as const, presence: { ...source.lead!.presence, online: false } };
  const question = { spec_id: 'spec_fixture__lane_activity', open_questions: { count: 1, first_question_id: 'fixture-question' } };
  const cases = [
    { patch: { activity: 'working', lead: closedLead, members: [question] }, words: ['In progress', 'Working now'], route: true },
    { patch: { activity: 'waiting_on_you', lead: closedLead }, words: ['In progress', 'Waiting on you'], route: true },
    { patch: { activity: 'waiting_on_you', lead: closedLead, state: 'blocked', blocker: 'Review window' }, words: ['Blocked', 'Waiting on you', 'Review window'], route: true },
    { patch: { activity: 'working', lead: closedLead, state: 'paused', parked: { at: '2026-10-07', reason: 'Hold fixture' } }, words: ['Parked', 'Working now', 'Hold fixture'], route: false, hold: true },
    { patch: { activity: 'waiting_on_you', state: 'paused', lead: null }, words: ['Paused', 'Waiting on you'], route: true, hold: true },
    { patch: { activity: 'waiting_on_dot', external: { label: 'Review relay', working: 0, queued: 1, review: 0, verified_at: '2026-10-07T19:01:00Z' }, lead: null }, words: ['In progress', 'Waiting on Review relay'], route: false },
    { patch: { activity: 'future-state', lead: { ...source.lead, qualifies: false } }, words: ['In progress'], route: false },
  ];
  for (const entry of cases) {
    const single = applyWorkLanesFrame(emptyWorkLanesInventory(), {
      ...fixture.inventory_frame, counts: { ...inventory.counts, open: 1 },
      lanes: [{ ...source, members: [], ...entry.patch }],
    });
    const classic = mount(renderWorkLanesPanelHtml(single, helpers));
    const dom = new JSDOM('<div id="next"></div>');
    const next = dom.window.document.getElementById('next')!;
    const control = mountLanesCard(next, { getState: () => ({ inventory: single }) });
    const nextRow = laneRow(next, source.lane_id);
    // The classic row says the lane's activity. The lanes card is the phone's (D21 to D23): a busy lane's card says its state
    // word when it has no newest update, a quiet or parked lane is a fold row without one, and a question on a member marks
    // either with a bare "?" whatever the lifecycle and activity; nothing says Waiting on you. Activity alone marks nothing.
    const lifecycle = readableLaneRowStatus(single.lanes[0]).lifecycle!.toLowerCase();
    const card = nextRow.classList.contains('next-lanes-card-wrap');
    for (const row of [classic.querySelector('.lane-row')!, nextRow]) {
      const text = row.textContent!.toLowerCase();
      for (const word of row === nextRow ? (card ? [lifecycle] : []) : entry.words) assert(text.includes(word.toLowerCase()), word);
      assert.doesNotMatch(text, /lead offline|lead working|lead idle|no visible lead/);
      if (entry.hold && row !== nextRow) assert(text.indexOf(entry.words[0].toLowerCase()) < text.indexOf(entry.words[1].toLowerCase()));
    }
    const link = classic.querySelector('.lane-question-link');
    assert.equal(!!link, entry.route);
    const memberQuestion = !!entry.patch.members?.length;
    assert.equal(!!nextRow.querySelector('.next-lanes-qm'), memberQuestion);
    assert.equal(nextRow.textContent!.includes('Waiting on you'), false);
    if (!card) assert.equal(foldOf(nextRow), single.lanes[0].parked ? 'next-lanes-fold-parked-rows' : 'next-lanes-fold-quiet-rows');
    if (link) {
      assert.equal(link.getAttribute('href'), `/next/?lane=${source.lane_id}`);
      assert.equal(link.closest('[role="button"]'), null);
    }
    control.destroy();
    next.ownerDocument.defaultView?.close();
    classic.defaultView?.close();
  }
});

test('neither web row describes retained activity, lead health or an actionable wait as current', () => {
  const source = inventory.lanes[0];
  const single = { ...inventory, lanes: [{ ...source, activity: 'waiting_on_you' }] };
  const classic = mount(renderWorkLanesPanelHtml(single, { ...helpers, current: false }));
  const dom = new JSDOM('<div id="next"></div>');
  const next = dom.window.document.getElementById('next')!;
  const control = mountLanesCard(next, { getState: () => ({ inventory: single, current: false }) });
  const classicRow = classic.querySelector('.lane-row')!, nextRow = laneRow(next, source.lane_id);
  assert.match(classicRow.textContent!, /Connection lost/);
  assert.match(classicRow.textContent!, /Last known/);
  for (const row of [classicRow, nextRow]) assert.doesNotMatch(row.textContent!, /Waiting on you|Lead idle|Lead offline|Lead working/);
  assert.equal(classic.querySelector('.lane-question-link, .lane-presence'), null);
  assert.equal(next.querySelector('.next-lanes-qm, .next-lanes-row-working'), null);
  control.destroy();
  next.ownerDocument.defaultView?.close();
  classic.defaultView?.close();
});

test('stats line leads with the open-lane count and keeps the session counts', () => {
  assert.equal(workLanesStatsText(inventory, { sessions: 6, needsAnswer: 1, working: 2, search: '', sourceFiltered: 6 }),
    '4 lanes | 6 sessions | 1 need answer | 2 working');
  assert.equal(workLanesStatsText(inventory, { sessions: 2, needsAnswer: 0, working: 0, search: 'x', sourceFiltered: 6 }),
    '4 lanes | 2 of 6 sessions');
});

test('stats line is the legacy session line until a lane inventory has been received', () => {
  assert.equal(workLanesStatsText(null, { sessions: 6, needsAnswer: 1, working: 2, search: '', sourceFiltered: 6 }),
    '6 sessions | 1 need answer | 2 working');
  assert.equal(workLanesStatsText(emptyWorkLanesInventory(), { sessions: 3, needsAnswer: 0, working: 0, search: '', sourceFiltered: 3 }),
    '3 sessions | 0 need answer | 0 working');
});

test('zero open lanes from a received inventory still shows 0 lanes', () => {
  const empty = applyWorkLanesFrame(emptyWorkLanesInventory(), { type: 'work_lanes.inventory', lanes: [],
    counts: { open: 0, active: 0, paused: 0, blocked: 0 }, truncated: false, generated_at: '2026-10-07T19:01:00.000Z' });
  assert.equal(workLanesStatsText(empty, { sessions: 3, needsAnswer: 0, working: 0, search: '', sourceFiltered: 3 }),
    '0 lanes | 3 sessions | 0 need answer | 0 working');
});

test('panel lists lanes in server order under "Lanes (N)" with state badges', () => {
  const doc = mount(renderWorkLanesPanelHtml(inventory, helpers));
  assert.match(doc.querySelector('.sidebar-group-label')!.textContent!, /^Lanes \(4\)$/);
  const rows = [...doc.querySelectorAll<HTMLElement>('.lane-row')];
  assert.deepEqual(rows.map((r) => r.dataset.laneId), fixture.expected.order);
  assert.deepEqual(rows.map((r) => r.querySelector('.lane-state')!.textContent),
    ['Blocked', 'In progress', 'In progress', 'Paused']);
  assert.deepEqual(rows.map((r) => r.dataset.laneState), ['blocked', 'active', 'active', 'paused']);
  assert.equal(doc.querySelector('[data-lane-state="done"]'), null);
});

test('blocked lane shows its blocker and stale ETA marker without owner glyph', () => {
  const doc = mount(renderWorkLanesPanelHtml(inventory, helpers));
  const row = (id: string) => doc.querySelector<HTMLElement>(`.lane-row[data-lane-id="${id}"]`)!;
  assert.match(row('wl-blocked-0001').querySelector('.lane-blocker')!.textContent!, /Waiting for operator deploy window/);
  assert.equal(row('wl-active-0002').querySelector('.lane-blocker'), null);
  for (const id of fixture.expected.order) {
    const stale = row(id).querySelector('.lane-eta.is-stale');
    assert.equal(!!stale, fixture.expected.eta_stale[id as keyof typeof fixture.expected.eta_stale], id);
    if (stale) assert.equal(stale.textContent, 'ETA stale');
  }
  assert.match(row('wl-active-0002').querySelector('.lane-eta')!.textContent!, /^~\d+(m|h)$/);
  assert.equal(row('wl-paused-0003').dataset.ownerKind, 'operator');
  assert.equal(doc.querySelector('.lane-owner'), null);
});

test('lane rows do not expose lead-health dots', () => {
  const doc = mount(renderWorkLanesPanelHtml(inventory, helpers));
  assert.equal(doc.querySelector('.lane-presence'), null);
});

test('each row carries the exact tap target for its visible_chat.available', () => {
  const doc = mount(renderWorkLanesPanelHtml(inventory, helpers));
  for (const [id, tap] of Object.entries(fixture.expected.tap)) {
    const el = doc.querySelector<HTMLElement>(`.lane-row[data-lane-id="${id}"]`)!;
    assert.equal(el.dataset.tapAction, (tap as any).action, id);
    assert.equal(el.dataset.streamId ?? '', (tap as any).stream_id ?? '', id);
    assert.equal(el.dataset.generation ?? '', (tap as any).generation ?? '', id);
  }
  const unavailable = doc.querySelector('.lane-row[data-lane-id="wl-paused-0004"]')!;
  assert.match(unavailable.textContent!, /Chat unavailable/);
  assert.match(doc.querySelector('.lane-row[data-lane-id="wl-paused-0003"]')!.textContent!, /History/);
  assert.ok(doc.querySelector('.lane-row[role="button"][tabindex="0"]'));
});

test('lead status card renders through the supplied card renderer', () => {
  const seen: unknown[] = [];
  const doc = mount(renderWorkLanesPanelHtml(inventory, { ...helpers, renderLeadCard: (session: unknown) => {
    seen.push(session); return '<div class="slot-status-card">card</div>';
  } }));
  assert.equal(doc.querySelectorAll('.lane-row .slot-status-card').length, 4);
  assert.equal((seen[0] as any).status_card.goal, 'Deploy daemon');
  assert.equal(doc.querySelector('.lane-row[data-lane-id="wl-blocked-0001"] .lane-step')!.textContent, 'Await window');
});

test('titles, summaries and blockers are HTML-escaped', () => {
  const evil = { ...fixture.inventory_frame, lanes: [{ ...fixture.inventory_frame.lanes[0],
    title: '<img src=x onerror=alert(1)>', blocker: '<script>x()</script>' }] };
  const html = renderWorkLanesPanelHtml(applyWorkLanesFrame(emptyWorkLanesInventory(), evil), helpers);
  assert.doesNotMatch(html, /<img|<script/);
  assert.match(html, /&lt;img/);
});

test('empty inventory renders nothing; truncated inventory says so', () => {
  assert.equal(renderWorkLanesPanelHtml(null, helpers), '');
  assert.equal(renderWorkLanesPanelHtml(emptyWorkLanesInventory(), helpers), '');
  const truncated = applyWorkLanesFrame(emptyWorkLanesInventory(), { ...fixture.inventory_frame, truncated: true,
    counts: { open: 70, active: 1, paused: 2, blocked: 1 } });
  const doc = mount(renderWorkLanesPanelHtml(truncated, helpers));
  assert.match(doc.querySelector('.sidebar-group-label')!.textContent!, /Lanes \(70\)/);
  assert.match(doc.querySelector('.lanes-truncated')!.textContent!, /Showing 4 of 70/);
});

test('parked pause displays Parked and retains paused state', () => {
  const parked = applyWorkLanesFrame(emptyWorkLanesInventory(), fixture.parked_v1.inventory_frame);
  const doc = mount(renderWorkLanesPanelHtml(parked, helpers));
  assert.equal(doc.querySelector('.lane-state')!.textContent, 'Parked');
  assert.equal(doc.querySelector<HTMLElement>('.lane-row')!.dataset.laneState, 'paused');
});

test('foundation lane states render on both row surfaces without lead health or owner marks', () => {
  const source = fixture.inventory_frame.lanes.find(lane => lane.lane_id === 'wl-active-0002')!;
  for (const [state, parked, expected] of [
    ['active', null, 'In progress'], ['paused', null, 'Paused'],
    ['blocked', null, 'Blocked'], ['paused', { at: '2026-10-07', reason: 'Later' }, 'Parked'],
  ] as const) {
    const single = applyWorkLanesFrame(emptyWorkLanesInventory(), { ...fixture.inventory_frame, lanes: [{ ...source, state, parked, lead: null, state_reason: 'lead_lost', activity: 'waiting_on_you' }] });
    const classic = mount(renderWorkLanesPanelHtml(single, helpers));
    const dom = new JSDOM('<div id="next"></div>'); const next = dom.window.document.getElementById('next')!;
    const control = mountLanesCard(next, { getState: () => ({ inventory: single }) });
    // On the lanes card a busy lane's card line says the state; a quiet, paused or parked lane is a row of its fold, which
    // carries no state word (D21, D22): the fold it sits in says it.
    const nextRow = laneRow(next, source.lane_id);
    if (!nextRow.classList.contains('next-lanes-card-wrap')) assert.equal(foldOf(nextRow), parked ? 'next-lanes-fold-parked-rows' : 'next-lanes-fold-quiet-rows', expected);
    for (const row of [classic.querySelector<HTMLElement>('.lane-row')!, nextRow]) {
      if (row.classList.contains('lane-row') || row.classList.contains('next-lanes-card-wrap')) assert.match(row.textContent!, new RegExp(expected, 'i'));
      if (row.classList.contains('lane-row')) assert.match(row.textContent!, /Waiting on you/i);
      else assert.doesNotMatch(row.textContent!, /Waiting on you/i);
      assert.doesNotMatch(row.textContent!, /lead lost|lead offline|lead idle|lead working|no visible lead/i);
      assert.equal(row.querySelector('.lane-owner, .lane-presence'), null);
    }
    control.destroy(); dom.window.close(); classic.defaultView?.close();
  }
});

test('Done has a lifecycle word but never enters the open board', () => {
  const source = fixture.inventory_frame.lanes.find(lane => lane.lane_id === 'wl-active-0002')!;
  assert.equal(readableLaneRowStatus({ ...source, state: 'done' } as any).lifecycle, 'Done');
  const frame = applyWorkLanesFrame(emptyWorkLanesInventory(), { ...fixture.inventory_frame, lanes: [{ ...source, state: 'done' }] });
  assert.equal(frame.lanes.length, 0);
});

test('lane detail and sidebar separate the owning thread from the current executor', () => {
  const owner = 'thr-' + 'b'.repeat(32);
  for (const executor of [null, { stream_id: 'sample:replacement', generation: 'g2' }]) {
    const source = fixture.inventory_frame.lanes[0];
    const single = applyWorkLanesFrame(emptyWorkLanesInventory(), {
      ...fixture.inventory_frame, lanes: [{ ...source, accountable_thread_id: owner, executor }],
    });
    const classic = mount(renderWorkLanesPanelHtml(single, helpers));
    const next = mount('').getElementById('root')!;
    // The lane page draws once its members read is held (D38); the ownership line follows the lead line, as on the phone.
    const lane = single.lanes[0];
    const reply = { type: 'work_lanes.show.ok', lane: { lane_id: lane.lane_id }, projection: { lane_id: lane.lane_id, goals: lane.goals ?? [], members: [], members_total: 0 },
      members: [], members_total: 0, detail_revision: lane.detail_revision ?? null };
    const reads = { subscribe: () => () => {}, getRead: () => ({ status: 'held', reply }), requestMembers() {}, requestGoal() {} };
    const control = mountLanesCard(next, { getState: () => ({ inventory: single }), reads });
    control.openLane(source.lane_id);
    for (const root of [classic, next]) {
      const row = root.querySelector('.lane-ownership')!;
      assert.ok(row?.textContent?.includes(owner));
      assert.ok(row.textContent.includes(executor?.stream_id ?? 'Unassigned'));
    }
    control.destroy();
  }
});
