'use strict';

const { durableQuestionNotificationId, durableQuestionOptionBModel } = require('../durable_question_model');
const { filterSidebarSessions } = require('../sidebar_filter');
const { QUESTION_SKIP_TEXT } = require('../../pentacle-chat-core/src/services/questionAnswerFormat.ts');
const { futureQuestionSnooze } = require('../../pentacle-chat-core/src/services/questionSnooze.ts');
const { localizeUtcInText } = require('../../pentacle-chat-core/src/services/utcProse.ts');
const { proposalNotification } = require('./thread_review');
const { createQuestionLater } = require('./question_later');
const { createQuestionPictures } = require('./question_pictures');
const { mountTypedForm } = require('./question_typed');
const { createQuestionReports } = require('./question_reports');
const { createQuestionRecordings } = require('./question_voice');
const { mountAnswerBar } = require('./question_answer_bar');
const cardModel = require('./question_card_model');
const { icon } = require('./question_blocks');
const { renderLaneIcon } = require('./lane_glyph');

const RECEIPT_MS = 2600;
const ANSWERED_STATES = new Set(['answered', 'consumed']);
const BLOCKED_PHASES = ['sending', 'checking', 'sent', 'answered', 'closed', 'check_failed'];
const SNOOZED_PRESENTATION_KEY = 'pentacle.next.questions.observedSnoozes';
// What a secret card says when Save does not go through: fixed words per daemon rule, never a reply's text.
const SECRET_ERRORS = {
  secret_unauthorized: 'Saving a secret needs the operator’s own connection.',
  secret_disabled: 'Secret cards are not turned on yet.',
  secret_question_unknown: 'This card is no longer known.',
  secret_not_secret_card: 'This card is no longer known.',
  secret_question_closed: 'This card is no longer open.',
  secret_values_invalid: 'Each field needs one line of text, up to 4096 bytes.',
  secret_write_failed: 'The secret store did not take it. Some fields may not be saved: check and enter the whole set again.',
  secret_record_failed: 'It was saved but the card could not be answered. Try again.',
  unavailable: 'Saving is unavailable here.',
  // No reply: the daemon may still have saved it and answered the card.
  timed_out: 'No reply came back, so it may or may not be saved. If the card stays open, try again.',
  failed: 'No reply came back, so it may or may not be saved. If the card stays open, try again.',
};

function text(value) {
  return typeof value === 'string' ? value.trim() : '';
}

function questionId(notification) {
  return text(notification?.question?.question_id || notification?.question_id);
}

function questionSpecId(notification) {
  const question = notification?.question || {};
  return text(question.spec_id || question.envelope?.spec_id || notification?.spec_id || notification?.envelope?.spec_id);
}

function questionProducerId(notification) {
  const question = notification?.question || {};
  return text(question.producer_stream_id || question.envelope?.producer_stream_id || notification?.producer_stream_id);
}

function isOpenDurableQuestion(notification) {
  if (!notification || typeof notification !== 'object' || !notification.question) return false;
  if (!questionId(notification)) return false;
  if (notification.producer && notification.producer !== 'agent_question.v1') return false;
  if (notification.state != null && notification.state !== 'open') return false;
  if (notification.question.state != null && notification.question.state !== 'open') return false;
  return !notification.question.answered_at && !notification.question.answer?.at;
}

function isQuestionOpen(notification) {
  return isOpenDurableQuestion(notification) && !futureQuestionSnooze(notification.question);
}

function asArray(value) {
  if (Array.isArray(value)) return value;
  if (value instanceof Map) return [...value.values()];
  if (Array.isArray(value?.notifications)) return value.notifications;
  if (value && typeof value === 'object') return Object.values(value);
  return [];
}

function uniqueOpenNotifications(notifications, isOpen = isQuestionOpen) {
  const byId = new Map();
  for (const notification of asArray(notifications)) {
    if (!isOpen(notification)) continue;
    const id = questionId(notification);
    byId.set(id, notification);
  }
  return [...byId.values()];
}

function currentHeldRead(read, lane) {
  if (!read?.reply) return false;
  const listedRevision = text(lane?.detail_revision);
  const readRevision = text(read?.detailRevision);
  return !listedRevision || readRevision === listedRevision;
}

function readProjection(read) {
  return read?.reply?.projection || read?.reply?.data?.projection || read?.projection || {};
}

function safeRead(laneReads, laneId, kind, goalId) {
  if (typeof laneReads?.getRead !== 'function') return { status: 'idle' };
  try {
    return laneReads.getRead(laneId, kind, goalId) || { status: 'idle' };
  } catch (_) {
    return { status: 'failed' };
  }
}

function listGoals(lane, laneReads) {
  const goals = Array.isArray(lane?.goals) ? [...lane.goals] : [];
  const read = safeRead(laneReads, lane?.lane_id, 'goals');
  if (!currentHeldRead(read, lane)) return { goals, read };
  const detailGoals = readProjection(read).goals;
  if (Array.isArray(detailGoals)) return { goals: detailGoals, read };
  if (Array.isArray(read?.reply?.goals)) return { goals: read.reply.goals, read };
  return { goals, read };
}

function laneMembers(lane, laneReads) {
  const preview = Array.isArray(lane?.progress?.members) ? lane.progress.members : (Array.isArray(lane?.members) ? lane.members : []);
  const read = safeRead(laneReads, lane?.lane_id, 'members');
  const all = new Map();
  for (const member of preview) {
    if (text(member?.spec_id)) all.set(text(member.spec_id), member);
  }
  if (currentHeldRead(read, lane)) {
    const detailMembers = readProjection(read).members;
    if (Array.isArray(detailMembers)) {
      for (const member of detailMembers) {
        if (text(member?.spec_id)) all.set(text(member.spec_id), member);
      }
    }
  }
  const rawTotal = Number(lane?.progress?.members_total ?? lane?.members_total);
  const previewComplete = Number.isFinite(rawTotal) && rawTotal <= preview.length;
  return {
    members: [...all.values()],
    read,
    known: previewComplete || currentHeldRead(read, lane),
  };
}

function questionTitle(notification) {
  return localizeUtcInText(text(notification?.title || notification?.question?.title) || 'Question', notification?.created_at);
}

// What a question draws: its model, typed card, title and the options its typed form reads, with UTC times in the device zone. Converting
// them costs more than drawing, so they are built once per change of the notification or of the
// device zone, not on every frame that repeats it.
const drawnById = new Map();
function drawnParts(notification, zone = Intl.DateTimeFormat().resolvedOptions().timeZone) {
  const id = questionId(notification);
  const key = `${zone} ${JSON.stringify(notification)}`;
  const held = drawnById.get(id);
  if (held?.key === key) return held.parts;
  const parts = {
    model: durableQuestionOptionBModel(notification), card: cardModel.cardOf(notification), title: questionTitle(notification),
    shown: cardModel.shownNotification(notification),
  };
  drawnById.set(id, { key, parts });
  return parts;
}

function sessionIndex(sessions) {
  const visible = filterSidebarSessions(asArray(sessions));
  const byStream = new Map();
  for (const session of visible) {
    const id = text(session?.stream_id);
    if (id) byStream.set(id, session);
  }
  return byStream;
}

function placementFor(notification, lanes, laneReads, listedSessions) {
  const specId = questionSpecId(notification);
  const producerId = questionProducerId(notification);
  if (notification?.question_identity_pending) return { kind: 'unplaced', retryIdentity: !!notification.question_identity_failed, retryReads: [], retryLaneIds: [] };
  if (!specId) {
    const chat = producerId ? listedSessions.get(producerId) : null;
    if (chat) {
      return {
        kind: 'chat', chatId: producerId,
        chatTitle: text(chat.display_name || chat.title || chat.session_name || chat.name),
        retryReads: [], retryLaneIds: [],
      };
    }
    return { kind: 'title', retryReads: [], retryLaneIds: [] };
  }

  for (const lane of lanes) {
    const memberState = laneMembers(lane, laneReads);
    const member = memberState.members.find((candidate) => text(candidate?.spec_id) === specId);
    if (!member) continue;
    const laneId = text(lane?.lane_id);
    const laneTitle = text(lane?.title);
    const specTitle = text(member?.title);
    const goalId = text(member?.goal_id);
    if (!goalId) {
      return {
        kind: 'lane', laneId, laneTitle, laneIcon: lane?.icon || null, specId, specTitle,
        retryReads: [], retryLaneIds: [],
      };
    }

    const { goals, read } = listGoals(lane, laneReads);
    const goal = goals.find((candidate) => text(candidate?.goal_id) === goalId);
    if (goal) {
      return {
        kind: 'lane_goal', laneId, laneTitle, laneIcon: lane?.icon || null,
        goalId, goalTitle: text(goal.title), specId, specTitle,
        retryReads: [], retryLaneIds: [],
      };
    }

    const retryReads = read?.status === 'failed' ? [{ laneId, kind: 'goals' }] : [];
    return {
      kind: 'unplaced', specId, retryReads, retryLaneIds: retryReads.map((entry) => entry.laneId),
    };
  }

  const retryReads = [];
  for (const lane of lanes) {
    const memberState = laneMembers(lane, laneReads);
    if (memberState.read?.status === 'failed') {
      retryReads.push({ laneId: text(lane?.lane_id), kind: 'members' });
    }
  }
  return {
    kind: 'unplaced', specId, retryReads,
    retryLaneIds: [...new Set(retryReads.map((entry) => entry.laneId))],
  };
}

function buildQuestionPlacement({ inventory, notifications, sessions, laneReads } = {}) {
  const lanes = Array.isArray(inventory?.lanes) ? inventory.lanes : [];
  const listedSessions = sessionIndex(sessions);
  const questions = [];
  const snoozed = [];
  let nextReturn = Infinity;
  const now = Date.now();
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  for (const notification of uniqueOpenNotifications(notifications, isOpenDurableQuestion)) {
    if (notification.question?.card && (notification.question.card.subkind === 'secret_view' || Object.hasOwn(notification.question.card, 'secret_view'))) continue;
    const returnAt = futureQuestionSnooze(notification.question, now);
    const item = {
      id: questionId(notification),
      notification,
      ...drawnParts(notification, zone),
      specId: questionSpecId(notification),
      producerId: questionProducerId(notification),
      placement: placementFor(notification, lanes, laneReads, listedSessions),
    };
    if (returnAt) {
      snoozed.push({ ...item, returnAt });
      nextReturn = Math.min(nextReturn, Date.parse(returnAt));
    } else {
      questions.push(item);
    }
  }
  // A question this frame no longer lists leaves the drawn parts with it.
  const listed = new Set([...questions, ...snoozed].map((item) => item.id));
  for (const id of drawnById.keys()) if (!listed.has(id)) drawnById.delete(id);

  const requestedMembers = new Set();
  const requestedGoals = new Set();
  const hasUnlocatedSpec = questions.some((item) => item.specId && !lanes.some((lane) =>
    laneMembers(lane, laneReads).members.some((member) => text(member?.spec_id) === item.specId)));
  if (hasUnlocatedSpec && lanes.length) {
    const searchOrder = lanes.map((lane, index) => ({ lane, index }))
      .sort((a, b) => Number((b.lane.progress?.members || b.lane.members || []).some((member) => Number(member?.open_questions?.count) > 0))
        - Number((a.lane.progress?.members || a.lane.members || []).some((member) => Number(member?.open_questions?.count) > 0)) || a.index - b.index);
    for (const { lane } of searchOrder) {
      const state = laneMembers(lane, laneReads);
      if (!state.known && state.read?.status === 'idle' && text(lane?.lane_id)) requestedMembers.add(text(lane.lane_id));
    }
  }

  for (const item of questions) {
    if (item.placement.kind !== 'unplaced' || !item.specId) continue;
    // A member visible in a preview can require the uncapped goals read even
    // while another question remains unplaced elsewhere.
    for (const lane of lanes) {
      const state = laneMembers(lane, laneReads);
      if (!state.members.some((member) => text(member?.spec_id) === item.specId)) continue;
      const member = state.members.find((candidate) => text(candidate?.spec_id) === item.specId);
      const goalId = text(member?.goal_id);
      if (!goalId) break;
      const goals = listGoals(lane, laneReads);
      if (goals.goals.some((goal) => text(goal?.goal_id) === goalId)) break;
      if (goals.read?.status === 'idle' && text(lane?.lane_id)) requestedGoals.add(text(lane.lane_id));
      break;
    }
  }

  return { questions, snoozed, nextReturn, requestedMembers: [...requestedMembers], requestedGoals: [...requestedGoals] };
}

function questionActionKind(notification) {
  const question = notification?.question || {};
  if (question.response_mode === 'free_text') return 'resolved';
  const actions = Array.isArray(notification?.actions) ? notification.actions : [];
  const action = actions.find((candidate) => candidate && candidate.kind);
  if (action?.kind) return action.kind;
  return question.response_mode === 'ack' ? 'ack' : 'yes_no';
}

function recordAnswer(record) {
  return record?.answer || record?.envelope?.answer || record?.question?.answer || null;
}

function isStoredSkip(record) {
  const answer = recordAnswer(record);
  if (!answer || typeof answer !== 'object') return false;
  const words = answer.text ?? answer.custom_text;
  return words === QUESTION_SKIP_TEXT && !(Array.isArray(answer.selections) && answer.selections.length) && answer.choice == null && answer.value == null;
}

function storedAnswerText(record, questionModel) {
  const answer = recordAnswer(record);
  if (!answer || typeof answer !== 'object') return '';
  const words = typeof answer.text === 'string' ? answer.text : (typeof answer.custom_text === 'string' ? answer.custom_text : '');
  const envelope = record?.envelope || record?.question?.envelope || {};
  let values = Array.isArray(answer.selections) ? answer.selections : [];
  if (!values.length && typeof answer.value?.answer === 'string') values = [answer.value.answer];
  if (!values.length && typeof answer.value === 'string') values = [answer.value];
  if (!values.length) return isStoredSkip(record) ? 'Skipped' : words;
  const options = Array.isArray(envelope.options) ? envelope.options : (questionModel?.options || []);
  const labels = values.map((value) => {
    const option = options.find((candidate) => String(candidate?.value) === String(value));
    return text(option?.label) || String(value);
  });
  // Older desktop clients stored the modifier in note instead of custom_text.
  const note = typeof answer.note === 'string' && envelope.card?.subkind !== 'secret' ? answer.note : '';
  return [labels.join(', '), words || note].filter(Boolean).join('\n');
}

function answerTimestamp(record) {
  return text(record?.answered_at || record?.envelope?.answered_at || record?.answer?.at || record?.envelope?.answer?.at);
}

function hasStoredAnswer(record) {
  const answer = recordAnswer(record);
  if (!answer || typeof answer !== 'object') return false;
  return (typeof answer.text === 'string' && !!answer.text.trim())
    || (typeof answer.custom_text === 'string' && !!answer.custom_text.trim())
    || (Array.isArray(answer.selections) && answer.selections.length > 0)
    || typeof answer.value?.answer === 'string'
    || typeof answer.value === 'string';
}

function latestAnsweredRecord(records) {
  return asArray(records)
    .filter((record) => ANSWERED_STATES.has(record?.state) && hasStoredAnswer(record))
    .sort((a, b) => {
      const left = Date.parse(answerTimestamp(a)); const right = Date.parse(answerTimestamp(b));
      if (Number.isFinite(left) && Number.isFinite(right)) return right - left;
      return answerTimestamp(b).localeCompare(answerTimestamp(a));
    })[0] || null;
}

function createQuestions(options = {}) {
  const doc = options.document || (typeof document !== 'undefined' ? document : null);
  const cc = options.cc || {};
  const laneReads = options.laneReads || null;
  const stateById = new Map();
  const answeredIds = new Set();
  const pageByScope = new Map();
  const mounts = new Map();
  const formsById = new Map();
  const saidBySpec = new Map();
  const saidLoads = new Map();
  const listeners = new Set();
  let data = { inventory: options.inventory || null, notifications: options.notifications || [], sessions: options.sessions || [] };
  const dataOverrides = new Set();
  let projection;
  const later = createQuestionLater({
    ...options, document: doc, cc, redraw: renderAll,
    // A secret card whose Save is in flight cannot be sent to Later.
    isBusy: id => secretEntries.get(id)?.saving === true,
    onSnoozed: (item, until) => {
      localSnoozes.set(item.id, until);
      leaveQuestion(item.id);
      // Sent to Later from the Questions card: it moves on at once to the next question, or the list.
      if (until && view.mode === 'one' && view.id === item.id) {
        const next = nextAfter(item.id, view.order, view.order.filter(id => id !== item.id));
        view.mode = next ? 'one' : 'list';
        view.id = next;
      }
      refresh();
    },
  });
  const snoozedIds = new Set();
  try {
    const held = JSON.parse(options.storage?.getItem(SNOOZED_PRESENTATION_KEY) || '[]');
    if (Array.isArray(held)) {
      for (const id of held) if (typeof id === 'string' && id) snoozedIds.add(id);
    }
  } catch { /* storage may be unavailable in this browser */ }
  let unsubscribeReads = null;
  let disposed = false;

  function saveObservedSnoozes() {
    try { options.storage?.setItem(SNOOZED_PRESENTATION_KEY, JSON.stringify([...snoozedIds])); }
    catch { /* live presentation still works without storage */ }
  }

  function currentData() {
    if (!dataOverrides.has('inventory') && typeof options.getInventory === 'function') data.inventory = options.getInventory();
    if (!dataOverrides.has('notifications') && typeof options.getNotifications === 'function') data.notifications = options.getNotifications();
    if (!dataOverrides.has('sessions') && typeof options.getSessions === 'function') data.sessions = options.getSessions();
    return data;
  }

  function stateFor(id) {
    let current = stateById.get(id);
    if (!current) {
      current = { draft: { mode: null, values: [], text: '', ...cardModel.emptyTypedDraft() }, phase: 'open', receiptText: '', retryMessage: '', timer: null, notification: null };
      stateById.set(id, current);
    }
    return current;
  }

  // A draft can appear in several places. Keep each editor's viewport local to
  // that surface and field, including when a refresh replaces its entire host.
  const editorViews = new WeakMap();
  function editorScope(mount) {
    return mount.kind === 'cards' ? scopeKey(mount.context) : mount.kind;
  }

  function editorLayout(mount, save) {
    for (const form of mount.formRefs.values()) {
      const draft = stateById.get(form.dataset.questionId)?.draft;
      if (!draft) continue;
      let views = editorViews.get(draft);
      for (const box of form.querySelectorAll('textarea.next-question-own')) {
        const key = editorScope(mount) + ':' + ownRole(box);
        if (save) {
          if (!box.style.height && !box.scrollTop && !views?.has(key)) continue;
          if (!views) {
            views = new Map();
            editorViews.set(draft, views);
          }
          views.set(key, { height: box.style.height, top: box.scrollTop });
        } else {
          const view = views?.get(key);
          if (!view) continue;
          if (view.height) box.style.height = view.height;
          box.scrollTop = view.top;
        }
      }
    }
  }

  function releaseMountForms(mount) {
    editorLayout(mount, true);
    for (const id of mount.formIds || []) {
      const forms = formsById.get(id);
      if (!forms) continue;
      for (const form of [...forms]) if (form === mount.formRefs?.get(id)) forms.delete(form);
      if (!forms.size) formsById.delete(id);
    }
    mount.formIds = new Set();
    mount.formRefs = new Map();
  }

  function setFormState(form, item) {
    if (form.__typed) { form.__typed.paint(); return; }
    const current = stateFor(item.id);
    const draft = current.draft;
    const selected = new Set(draft.values.map(String));
    for (const button of form.querySelectorAll('[data-option-index]')) {
      const index = Number(button.dataset.optionIndex);
      const option = item.model.options?.find((candidate) => Number(candidate.index) === index);
      const on = !!option && selected.has(String(option.value));
      button.classList.toggle('is-selected', on);
      button.setAttribute('aria-checked', String(on));
    }
    const own = form.querySelector(':scope > .next-question-own');
    if (own) {
      if (own.value !== draft.text) own.value = draft.text;
      own.classList.toggle('is-active', !!draft.text.trim());
      own.classList.remove('is-dimmed');
      own.placeholder = draft.values.length ? 'Add a note' : 'Or write your own answer';
      own.setAttribute('aria-label', draft.values.length ? 'Add a note' : 'Your own answer');
    }
    const send = form.querySelector('.next-question-send');
    const blocked = BLOCKED_PHASES.includes(current.phase);
    if (send) {
      send.disabled = !hasAnswer(item.model, draft) || blocked;
    }
    form.querySelectorAll('button,textarea').forEach((control) => {
      if (control === send) return;
      control.disabled = blocked || control.dataset.laterDisabled === 'true';
    });
  }

  function syncForms(id) {
    for (const form of formsById.get(id) || []) {
      const item = form.__questionItem;
      if (item) setFormState(form, item);
    }
  }

  function registerForm(mount, form, item) {
    form.__questionItem = item;
    const forms = formsById.get(item.id) || new Set();
    forms.add(form);
    formsById.set(item.id, forms);
    mount.formIds.add(item.id);
    mount.formRefs.set(item.id, form);
  }

  function emit() {
    if (disposed) return;
    const snapshot = getSnapshot();
    if (typeof options.onChange === 'function') options.onChange(snapshot);
    for (const listener of listeners) listener(snapshot);
  }

  function requestRead(laneId, kind) {
    const method = kind === 'members' ? laneReads?.requestMembers : laneReads?.requestGoals;
    if (typeof method !== 'function') return;
    try { Promise.resolve(method.call(laneReads, laneId)).catch(() => {}); } catch (_) { /* the read controller exposes failure state */ }
  }

  // A snooze or "Bring back now" he just made shows at once; the daemon's own value replaces it when it arrives.
  function withLocalSnoozes(notifications) {
    if (!localSnoozes.size) return notifications;
    const same = (a, b) => (a == null || b == null ? a == b : Date.parse(a) === Date.parse(b));
    return notifications.map((notification) => {
      const id = questionId(notification);
      if (!localSnoozes.has(id)) return notification;
      const held = localSnoozes.get(id);
      const own = notification.question?.snoozed_until;
      if (!isOpenDurableQuestion(notification) || same(own, held)) { localSnoozes.delete(id); return notification; }
      return { ...notification, question: { ...notification.question, snoozed_until: held } };
    });
  }

  // A question placed on a lane keeps that place while the lane is read again: when the only reason it is unplaced is that
  // the lane, still listed, has a members read that is not idle and holds no answer. Its first place needs a current read.
  // A failed read's Retry goes with the kept place.
  const keptPlacements = new Map();
  function keepPlacements(lanes) {
    const listed = new Set();
    for (const item of [...projection.questions, ...projection.snoozed]) {
      listed.add(item.id);
      const kept = keptPlacements.get(item.id);
      const lane = kept && lanes.find((candidate) => text(candidate?.lane_id) === kept.laneId);
      const read = lane && safeRead(laneReads, kept.laneId, 'members');
      if (item.placement.kind === 'lane' || item.placement.kind === 'lane_goal') keptPlacements.set(item.id, item.placement);
      else if (read && item.placement.kind === 'unplaced' && kept.specId === item.specId && read.status !== 'idle' && !read.reply && !currentHeldRead(read, lane)) {
        item.placement = { ...kept, retryReads: item.placement.retryReads, retryLaneIds: item.placement.retryLaneIds };
      }
      else keptPlacements.delete(item.id);
    }
    for (const id of [...keptPlacements.keys()]) if (!listed.has(id)) keptPlacements.delete(id);
  }

  function computeProjection() {
    const data = currentData();
    projection = buildQuestionPlacement({ ...data, notifications: withLocalSnoozes(asArray(data.notifications)), laneReads });
    keepPlacements(asArray(data.inventory?.lanes));
    let changed = false;
    for (const item of projection.snoozed) {
      if (snoozedIds.has(item.id)) continue;
      snoozedIds.add(item.id);
      changed = true;
    }
    for (const notification of asArray(data.notifications)) {
      if (durableQuestionNotificationId(notification) && !isOpenDurableQuestion(notification)) {
        changed = snoozedIds.delete(questionId(notification)) || changed;
      }
    }
    if (changed) saveObservedSnoozes();
  }

  function refresh() {
    if (disposed) return;
    computeProjection();
    retireThreadReviews();
    renderAll();
    for (const laneId of projection.requestedMembers) requestRead(laneId, 'members');
    for (const laneId of projection.requestedGoals) requestRead(laneId, 'goals');
    emit();
  }

  function visibleProjectionQuestions() {
    const now = Date.now();
    const all = projection.questions.map((item) => ({ ...item, state: stateFor(item.id) }));
    const byId = new Map(all.map((item) => [item.id, item]));
    for (const id of answeredIds) {
      const current = stateById.get(id);
      if (current?.phase !== 'sent' || current.receiptExpiresAt <= now) byId.delete(id);
    }
    const receipts = [];
    for (const [id, current] of stateById) {
      if (current.phase !== 'sent' || !current.notification || current.receiptExpiresAt <= now) continue;
      if (!byId.has(id)) {
        const source = projection.questions.find((item) => item.id === id);
        if (source) byId.set(id, { ...source, state: current });
        else {
          const placement = placementFor(current.notification, data.inventory?.lanes || [], laneReads, sessionIndex(data.sessions));
          byId.set(id, { id, notification: current.notification, ...drawnParts(current.notification), specId: questionSpecId(current.notification), producerId: questionProducerId(current.notification), placement, state: current });
        }
      }
      const item = byId.get(id);
      if (item) { item.state = current; item.receiptText = current.receiptText; receipts.push(id); }
    }
    const list = [...byId.values()];
    const snoozed = projection.snoozed.filter(item => !answeredIds.has(item.id))
      .map(item => ({ ...item, state: stateFor(item.id) }));
    const openCount = projection.questions.reduce((count, item) => {
      const current = stateFor(item.id);
      return count + (answeredIds.has(item.id) || ['sent', 'answered', 'closed'].includes(current.phase) ? 0 : 1);
    }, 0);
    return { openCount, list, snoozed, byLane: new Map(), byGoal: new Map(), bySpec: new Map(), youSaidBySpec: new Map(saidBySpec), _receipts: receipts };
  }

  function indexSnapshot(snapshot) {
    for (const item of snapshot.list) {
      const placement = item.placement;
      if (placement.kind !== 'lane' && placement.kind !== 'lane_goal') continue;
      appendMap(snapshot.byLane, placement.laneId, item);
      if (placement.kind === 'lane_goal') {
        let goals = snapshot.byGoal.get(placement.laneId);
        if (!goals) { goals = new Map(); snapshot.byGoal.set(placement.laneId, goals); }
        appendMap(goals, placement.goalId, item);
      }
      if (placement.specId) appendMap(snapshot.bySpec, placement.specId, item);
    }
    return snapshot;
  }

  function getSnapshot() {
    if (!projection || projection.nextReturn <= Date.now()) computeProjection();
    return indexSnapshot(visibleProjectionQuestions());
  }

  function appendMap(map, key, value) {
    if (!key) return;
    const list = map.get(key) || [];
    list.push(value);
    map.set(key, list);
  }

  function mountForm(parent, mount, item, isLater = false, formOptions = {}) {
    const current = stateFor(item.id);
    current.notification = item.notification;
    const model = item.model || {};
    if (item.card && !model._unavailable) return mountTypedForm(typedApi, parent, mount, item, item.card, { isLater, ...formOptions });
    const form = doc.createElement('div');
    form.className = 'next-question-form';
    form.dataset.questionId = item.id;
    const prompt = doc.createElement('p');
    prompt.className = 'next-question-prompt';
    prompt.textContent = text(model.prompt) || text(item.notification?.body);
    if (prompt.textContent) form.appendChild(prompt);

    if (model._unavailable) {
      parent.appendChild(form);
      return;
    }

    const options = Array.isArray(model.options) ? model.options.filter((option) => option && !option.meta) : [];
    if (options.length) {
      const group = doc.createElement('div');
      group.className = 'next-question-options';
      group.setAttribute('role', model.multiSelect ? 'group' : 'radiogroup');
      group.setAttribute('aria-label', 'Answers');
      for (const option of options) {
        const button = doc.createElement('button');
        button.type = 'button';
        button.className = 'next-question-option';
        button.dataset.optionIndex = String(option.index);
        button.setAttribute('role', model.multiSelect ? 'checkbox' : 'radio');
        button.setAttribute('aria-checked', 'false');
        const marker = doc.createElement('span');
        marker.className = 'next-question-mark';
        marker.setAttribute('aria-hidden', 'true');
        const label = doc.createElement('span');
        label.className = 'next-question-option-label';
        label.textContent = text(option.label) || String(option.value ?? '');
        button.append(marker, label);
        if (text(option.description)) {
          const description = doc.createElement('span');
          description.className = 'next-question-option-description';
          description.textContent = text(option.description);
          button.appendChild(description);
        }
        button.addEventListener('click', () => {
          const draft = stateFor(item.id).draft;
          const value = String(option.value ?? option.label ?? '');
          if (model.multiSelect) {
            const values = new Set(draft.values.map(String));
            if (values.has(value)) values.delete(value); else values.add(value);
            draft.values = [...values];
            draft.mode = draft.values.length ? 'pick' : null;
          } else if (draft.values.length === 1 && String(draft.values[0]) === value) {
            draft.values = [];
            draft.mode = null;
          } else {
            draft.values = [value];
            draft.mode = 'pick';
          }
          syncForms(item.id);
        });
        group.appendChild(button);
      }
      form.appendChild(group);
    }

    if (model.free_text === true) {
      const own = doc.createElement('textarea');
      own.className = 'next-question-own';
      own.rows = 2;
      own.placeholder = 'Or write your own answer';
      own.setAttribute('aria-label', 'Your own answer');
      own.addEventListener('input', () => {
        const draft = stateFor(item.id).draft;
        draft.text = own.value;
        syncForms(item.id);
      });
      own.addEventListener('keydown', (event) => {
        if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return;
        event.preventDefault();
        void send(item);
      });
      form.appendChild(own);
    }

    const actions = doc.createElement('div');
    actions.className = 'next-question-actions';
    if (model.canSkip) {
      const skip = doc.createElement('button');
      skip.type = 'button'; skip.className = 'next-question-skip'; skip.textContent = 'Skip';
      skip.addEventListener('click', () => { void send(item, true); });
      actions.appendChild(skip);
    }
    const sendButton = doc.createElement('button');
    sendButton.type = 'button';
    sendButton.className = 'next-question-send';
    sendButton.textContent = 'Send answer';
    sendButton.addEventListener('click', () => { void send(item); });
    actions.appendChild(sendButton);
    form.appendChild(actions);
    later.mount(form, actions, item, isLater);
    parent.appendChild(form);
    registerForm(mount, form, item);
    setFormState(form, item);
  }

  function hasAnswer(model, draft) {
    return draft.values.length > 0 || (model.free_text === true && !!draft.text.trim());
  }

  function answerPayload(item) {
    const draft = stateFor(item.id).draft;
    const words = item.model.free_text === true ? draft.text.trim() : '';
    if (draft.values.length) return { selections: draft.values.map(String), ...(words ? { custom_text: words } : {}), submit: true };
    if (words) return item.model.response_mode === 'free_text' ? { text: words, submit: true } : { custom_text: words, submit: true };
    return null;
  }

  function answerLabel(item) {
    const draft = stateFor(item.id).draft;
    const labels = draft.values.map((value) => {
      const option = item.model.options?.find((candidate) => String(candidate.value) === String(value));
      return text(option?.label) || String(value);
    });
    return [labels.join(', '), draft.text.trim()].filter(Boolean).join('\n');
  }

  function readArgs(item) {
    if (item.specId) return { spec_id: item.specId, open: false };
    if (item.producerId) return { producer_stream_id: item.producerId, open: false };
    return { open: false };
  }

  function findQuestionRecord(reply, id) {
    if (!Array.isArray(reply?.questions)) return null;
    return reply.questions.find((record) => text(record?.question_id) === id) || null;
  }

  function rememberYouSaid(specId, value) {
    if (!specId || !value?.text) return;
    const current = saidBySpec.get(specId);
    const previousAt = Date.parse(current?.answeredAt || '');
    const nextAt = Date.parse(value.answeredAt || '');
    if (current && Number.isFinite(previousAt) && Number.isFinite(nextAt) && previousAt > nextAt) return;
    saidBySpec.set(specId, value);
  }

  function markSent(item, answerText, record = null, promptConfirmed = false, skipped = false, hasNote = false) {
    const current = stateFor(item.id);
    current.phase = 'sent';
    current.receiptText = answerText || storedAnswerText(record, item.model) || '';
    current.skipping = skipped || isStoredSkip(record);
    if (current.skipping) current.draft = { mode: null, values: [], text: '', ...cardModel.emptyTypedDraft(), seeded: true };
    const stored = recordAnswer(record);
    current.receiptHasNote = hasNote || !!(stored && (stored.selections?.length || stored.value?.answer || typeof stored.value === 'string') && (stored.custom_text || stored.text || stored.note));
    current.notification = item.notification;
    current.receiptExpiresAt = Date.now() + (Number.isFinite(options.receiptMs) ? options.receiptMs : RECEIPT_MS);
    answeredIds.add(item.id);
    if (current.timer) clearTimeout(current.timer);
    // An answer sent from Design's answer bar keeps Design open for the bar's receipt.
    const inDesign = current.answeredIn === 'design' || current.answeredIn === 'design-card';
    leaveQuestion(item.id, inDesign);
    if (item.specId) {
      if (promptConfirmed && record && hasStoredAnswer(record)) {
        const entry = { text: storedAnswerText(record, item.model), answeredAt: answerTimestamp(record), record };
        rememberYouSaid(item.specId, entry);
        saidLoads.set(item.specId, { status: 'held', value: entry, promise: null });
      } else {
        // The normal success reply settles the receipt. You said is hydrated
        // from prompt.list when the spec is mounted, so it survives reloads.
        saidLoads.delete(item.specId);
      }
    }
    const snapshot = getSnapshot();
    for (const mount of mounts.values()) {
      if (mount.kind !== 'cards') continue;
      if (itemsForContext(snapshot, mount.context).some((candidate) => candidate.id === item.id)) {
        pageByScope.set(scopeKey(mount.context), item.id);
      }
    }
    current.timer = setTimeout(() => {
      if (current.phase !== 'sent') return;
      current.phase = 'answered';
      current.timer = null;
      // After the bar's receipt a Design this card opened closes with its question; one opened from Home or
      // an address goes Home by itself.
      renderAll();
      if (inDesign) releaseDesign(item.id);
      emit();
    }, Math.max(0, Number.isFinite(options.receiptMs) ? options.receiptMs : RECEIPT_MS));
    renderAll();
    emit();
  }

  async function reconcileAfterUncertain(item) {
    const current = stateFor(item.id);
    if (typeof cc.promptList !== 'function') {
      current.phase = 'check_failed';
      current.retryMessage = 'Answer status could not be checked.';
      renderAll(); emit();
      return;
    }
    current.phase = 'checking';
    renderAll(); emit();
    try {
      const reply = await cc.promptList(readArgs(item));
      if (!reply || reply.ok === false || !Array.isArray(reply.questions)) throw new Error(reply?.error || 'Question status could not be checked.');
      const record = findQuestionRecord(reply, item.id);
      if (record && hasStoredAnswer(record)) {
        markSent(item, storedAnswerText(record, item.model), record, true);
        return;
      }
      if (record?.state === 'open') {
        current.phase = 'not_sent';
        current.retryMessage = '';
        renderAll(); emit();
        return;
      }
      if (record) {
        current.phase = 'closed';
        answeredIds.add(item.id);
        renderAll(); emit();
        return;
      }
      throw new Error('Question status did not include this question.');
    } catch (_) {
      current.phase = 'check_failed';
      current.retryMessage = 'Answer status could not be checked.';
      renderAll(); emit();
    }
  }

  // `prepared` is an answer a typed card has already worked out: its resolve arguments and the words
  // the receipt shows. Without it the draft of the plain form is the answer.
  async function send(item, skip = false, prepared = null) {
    if (skip && !item.model.canSkip) return;
    const current = stateFor(item.id);
    if (BLOCKED_PHASES.includes(current.phase)) return;
    if (!skip && !prepared && !hasAnswer(item.model, current.draft)) return;
    const notificationId = durableQuestionNotificationId(item.notification);
    if (!notificationId || (!item.proposal && typeof cc.notificationResolve !== 'function')) {
      current.phase = 'not_sent';
      current.retryMessage = 'Answer sending is unavailable.';
      renderAll(); emit();
      return;
    }
    const payload = skip ? { [item.model.response_mode === 'free_text' ? 'text' : 'custom_text']: QUESTION_SKIP_TEXT, submit: true }
      : prepared ? prepared.payload : answerPayload(item);
    if (!payload) return;
    const receiptText = skip ? 'Skipped' : prepared ? prepared.label : answerLabel(item);
    current.receiptLabel = !skip && prepared?.receiptLabel ? prepared.receiptLabel : '';
    const hasNote = !skip && (prepared ? !!prepared.hasNote : current.draft.values.length > 0 && !!current.draft.text.trim());
    current.skipping = skip;
    current.phase = 'sending';
    current.notification = item.notification;
    renderAll(); emit();
    // A proposal is a scoped question, never a second notification. Its
    // receipt belongs to the thread and must not enter the Questions inbox.
    if (item.proposal) {
      const { threadScope, threadId, proposal, sendReview } = item;
      const active = () => threadScope.active && threadScope.context.proposal === proposal;
      try {
        if (!skip && active() && await sendReview(threadId, proposal, payload, active)) {
          current.draft = { mode: null, values: [], text: '', ...cardModel.emptyTypedDraft() };
        }
      } finally {
        current.phase = 'open';
        renderAll(); emit();
      }
      return;
    }
    if (item.threadGuard) {
      let valid = false;
      try { valid = await item.threadGuard(item); } catch (_) {}
      if (!valid) {
        current.phase = 'not_sent';
        current.retryMessage = 'Question no longer available in this thread.';
        renderAll(); emit();
        return;
      }
    }
    try {
      const result = await cc.notificationResolve(notificationId, questionActionKind(item.notification), payload);
      if (!result || result.ok === false) throw new Error(result?.error || 'Question answer failed.');
      markSent(item, receiptText, result.question || result.notification?.question || null, false, skip, hasNote);
    } catch (_) {
      await reconcileAfterUncertain(item);
    }
  }

  function ensureYouSaid(specId) {
    const id = text(specId);
    if (!id || typeof cc.promptList !== 'function') return Promise.resolve(null);
    const existing = saidLoads.get(id);
    if (existing?.status === 'loading' || existing?.status === 'held' || existing?.status === 'failed') return existing.promise || Promise.resolve(existing.value || null);
    const load = { status: 'loading', promise: null, value: null };
    saidLoads.set(id, load);
    load.promise = Promise.resolve().then(() => cc.promptList({ spec_id: id, open: false })).then((reply) => {
      if (!reply || reply.ok === false || !Array.isArray(reply.questions)) throw new Error(reply?.error || 'Question status could not be checked.');
      const record = latestAnsweredRecord(reply.questions);
      const entry = record ? {
        text: storedAnswerText(record),
        answeredAt: answerTimestamp(record),
        record,
      } : null;
      load.status = 'held';
      load.value = entry;
      if (entry?.text) rememberYouSaid(id, entry);
      renderAll(); emit();
      return entry;
    }).catch(() => {
      load.status = 'failed';
      load.value = null;
      load.promise = null;
      renderAll(); emit();
      return null;
    });
    return load.promise;
  }

  function retryForQuestion(id) {
    const { list, snoozed } = getSnapshot();
    const item = list.find(candidate => candidate.id === id) || snoozed.find(candidate => candidate.id === id);
    if (!item) return Promise.resolve(false);
    if (item.placement.retryIdentity && typeof options.retryQuestionIdentity === 'function') {
      return Promise.resolve(options.retryQuestionIdentity()).catch(() => false);
    }
    if (typeof laneReads?.retry !== 'function') return Promise.resolve(false);
    const reads = item.placement.retryReads || [];
    const tasks = reads.map(({ laneId, kind, goalId }) => {
      try { return Promise.resolve(laneReads.retry(laneId, kind, goalId)).catch(() => false); }
      catch (_) { return Promise.resolve(false); }
    });
    refresh();
    return Promise.all(tasks).then(() => { refresh(); return tasks.length > 0; });
  }

  // ---- what typed cards need around them: pictures, a design beside the card, dictation, Later
  const pictures = createQuestionPictures({ cc, document: doc, mounts });
  const localSnoozes = new Map();
  let dictation = null;
  let dictationTried = false;
  const recordings = createQuestionRecordings({ doc, dictation: getDictation, repaint: syncForms });

  function sameBoard(shown, board) {
    return !!shown && !!board && shown.project_id === board.project_id && shown.design_id === board.design_id;
  }

  // `target` is the board, with the review's screens as `view_ids` when it opens as a set. Design keeps the
  // card's question as the owner of what it shows (`showing().owner`) until it goes Home, to another board or
  // to another set.
  const threadReviewGuards = new Map();
  function matchesThreadQuestion(item, target) {
    return item?.id === target.id && durableQuestionNotificationId(item.notification) === target.notificationId
      && (item.card?.design?.revision_id ?? null) === target.revisionId;
  }
  function threadPinCurrent(pin, item) {
    const current = pin.scope?.context;
    return pin.scope?.active && current.questions.some(target => target.id === pin.target.id
      && target.notificationId === pin.target.notificationId && target.revisionId === pin.target.revisionId)
      && (!item || matchesThreadQuestion(item, pin.target))
      && getSnapshot().list.some(candidate => matchesThreadQuestion(candidate, pin.target));
  }
  async function verifyThreadPin(pin, item) {
    if (!threadPinCurrent(pin, item)) return false;
    const current = pin.scope.context;
    return await current.verify(pin.target, current.threadId) && threadPinCurrent(pin, item);
  }
  function retireThreadReviews(scope) {
    if (designPick?.threadPin && (!scope || designPick.threadPin.scope === scope) && !threadPinCurrent(designPick.threadPin)) designPick = null;
    for (const [id, owned] of threadReviewGuards) {
      if ((!scope || owned.pin.scope === scope) && !threadPinCurrent(owned.pin)) {
        threadReviewGuards.delete(id);
        if (options.design?.showing?.()?.owner?.id === id) releaseDesign(id);
      }
    }
  }
  function designOpen(item, target, viewId) {
    if (!options.design?.open) return;
    if (item.threadPin) {
      if (!threadPinCurrent(item.threadPin, item)) return;
      threadReviewGuards.set(item.id, { pin: item.threadPin, item, target: { ...target, ...(viewId ? { view_id: viewId } : {}) } });
    } else threadReviewGuards.delete(item.id);
    options.design.open({ ...target, ...(viewId ? { view_id: viewId } : {}) }, { review: item.id });
  }

  // Stepping the screens on the card moves Design to the same screen only while this question owns it,
  // keeping its set and its owner; Design owned by another review, or by none, is left as it is.
  function designStep(item, board, viewId) {
    if (!options.design?.open) return;
    const shown = options.design.showing?.();
    const owner = shown?.owner;
    if (owner?.id !== item.id || !sameBoard(shown, board) || shown.revision_id !== board.revision_id) return;
    const scoped = threadReviewGuards.get(item.id);
    if (scoped && !threadPinCurrent(scoped.pin, item)) return;
    options.design.open({ ...board, view_id: viewId, ...(shown.view_ids ? { view_ids: shown.view_ids } : {}) },
      { review: item.id, origin: owner.origin, view_ids: owner.ids });
  }

  // A picture click re-reads before it opens Design. Each click holds a token; leaving its question and any
  // newer click take it back, and after the read the click opens Design only with its token still held, its
  // question not answered or dismissed, and its Later state what it was at the click. Where the card is
  // mounted (the Questions card, a lane, a spec page, the Later list) does not matter.
  let designPick = null;
  function pickDesign(item) {
    designPick = { id: item.id, place: questionPlace(item.id), ...(item.threadPin && { threadPin: item.threadPin }) };
    return designPick;
  }
  function pickStands(pick) {
    return pick === designPick && pick.place !== null && questionPlace(pick.id) === pick.place
      && (!pick.threadPin || threadPinCurrent(pick.threadPin));
  }
  // 'open' or 'later' while the question waits, null once it is answered, dismissed or gone.
  function questionPlace(id) {
    if (answeredIds.has(id) || ['sent', 'answered', 'closed'].includes(stateById.get(id)?.phase)) return null;
    const snapshot = getSnapshot();
    if (snapshot.snoozed.some(item => item.id === id)) return 'later';
    return snapshot.list.some(item => item.id === id) ? 'open' : null;
  }

  // Design this question's card opened closes with it while Design still shows that board.
  function releaseDesign(onlyId) {
    const owner = options.design?.showing?.()?.owner;
    if (owner?.origin !== 'card' || (onlyId && owner.id !== onlyId)) return;
    threadReviewGuards.delete(owner.id);
    options.design.close?.();
  }

  // Leaving a question (answered, sent to Later, another question, the list, the seat closed) closes
  // the Design opened for it and stops a recording made for it.
  function leaveQuestion(onlyId, keepDesign = false) {
    if (designPick && (!onlyId || designPick.id === onlyId)) designPick = null;
    forgetSecret(onlyId);
    if (!keepDesign) releaseDesign(onlyId);
    reports.release(onlyId);
    recordings.leave(onlyId);
  }

  // What is typed on a secret entry card: kept here and not in the draft, so it is in no snapshot,
  // storage or answer, and thrown away when the question is answered, skipped, sent to Later or left.
  // `values` and `shown` inherit nothing, so no field id reads as already typed or shown.
  const secretEntries = new Map();
  function secretEntry(id) {
    if (!secretEntries.has(id)) secretEntries.set(id, { values: Object.create(null), shown: Object.create(null), saving: false, error: '' });
    return secretEntries.get(id);
  }
  // A card whose Save is in flight keeps its entry, emptied of what was typed, so leaving and reopening it
  // still shows Saving… with Skip, the decline and Later inactive until the reply comes.
  function forgetSecret(onlyId) {
    for (const [id, entry] of [...secretEntries]) {
      if (onlyId && id !== onlyId) continue;
      if (!entry.saving) { secretEntries.delete(id); continue; }
      entry.values = Object.create(null);
      entry.shown = Object.create(null);
    }
  }

  // Save on a secret card: the values go to the store with secret.put, never through notification.resolve.
  // The daemon answers the card itself once every value is written; a refusal keeps the card and its values.
  async function saveSecret(item, card) {
    const current = stateFor(item.id);
    const entry = secretEntry(item.id);
    if (BLOCKED_PHASES.includes(current.phase) || entry.saving) return;
    const values = cardModel.secretValues(card, entry.values);
    const questionId = item.notification?.question?.question_id;
    if (!values || !questionId) return;
    if (typeof cc.secretPut !== 'function') { entry.error = SECRET_ERRORS.unavailable; syncForms(item.id); return; }
    entry.saving = true;
    entry.error = '';
    syncForms(item.id);
    let reply = null;
    try { reply = await cc.secretPut({ question_id: questionId, values }); } catch (_) { reply = null; }
    entry.saving = false;
    if (secretEntries.get(item.id) !== entry) return;
    if (!reply || reply.ok !== true) {
      entry.error = SECRET_ERRORS[reply?.error] || SECRET_ERRORS.failed;
      syncForms(item.id);
      return;
    }
    forgetSecret(item.id);
    current.receiptLabel = 'Saved';
    current.skipping = false;
    markSent(item, `Saved as ${card.secret.name}`, null, false, false, false);
  }

  // The report a report review card opens beside it, in the dashboard seat (options.report).
  const reportCards = new Map();
  const reports = createQuestionReports({ cc, doc, seat: options.report, buildId: options.buildId,
    authorName: id => text(asArray(data.sessions).find(s => s?.stream_id === id)?.display_name) || id,
    onChange: () => { for (const id of reportCards.keys()) syncForms(id); } });

  // The report pane's head: where the question comes from and the report's age.
  function reportTitle(item, info) {
    const placement = item.placement || {};
    const source = placement.goalTitle || placement.laneTitle || placement.chatTitle || info.asset?.title || item.title;
    const at = Date.parse(info.asset?.updated_at || '');
    const age = Number.isFinite(at) ? ageLabel(info.asset.updated_at) : '';
    return age ? `${source} · ${age === 'now' ? 'just now' : `${age} ago`}` : source;
  }

  // The question as the page has it now, or the one given once it has left the list.
  function latestItem(item) {
    const latest = getSnapshot().list.find(candidate => candidate.id === item.id) ?? item;
    if (!item.threadPin) return latest;
    return matchesThreadQuestion(latest, item.threadPin.target) ? { ...latest, threadPin: item.threadPin, threadGuard: item.threadGuard } : item;
  }

  // The card's design flag read again from the daemon at the click. The page's notification store
  // (`options.notificationStore`, as the entry passes it) takes the record as one more arrival, ordered
  // against every delivery, and the card and the bar read the latest question from it; nothing is kept here.
  // Without a store the read decides only this click. Resolves to the flag this click should use: the latest
  // question's after the store took the read, the read's own without a store (null when the record has none),
  // or undefined when nothing was read, so the latest question stands.
  async function rereadDesign(item) {
    if (item.threadGuard) {
      let valid = false;
      try { valid = await item.threadGuard(item); } catch (_) {}
      if (!valid) { designPick = null; return undefined; }
    }
    const id = durableQuestionNotificationId(item.notification);
    if (!id || typeof cc.notificationList !== 'function') return undefined;
    const store = options.notificationStore;
    const startedAt = store?.readVersion();
    try {
      const reply = await cc.notificationList({ notification_ids: [id] });
      const record = Array.isArray(reply?.notifications) ? reply.notifications.find(candidate => durableQuestionNotificationId(candidate) === id) : null;
      if (!record) return undefined;
      if (store) {
        store.ingest([record], startedAt);
        return latestItem(item).card?.design?.current ?? null;
      }
      return record.question?.card?.design?.current ?? null;
    } catch (_) { return undefined; }
  }

  // ---- design reviews for Design: the open ones, for Home's row and to know a set's review, and their answer bar
  function designReviews() {
    return getSnapshot().list.filter(item => isWaiting(item) && item.card?.kind === 'review' && item.card.design && item.card.subkind !== 'report')
      .map(item => ({
        id: item.id, title: item.title, created_at: item.notification?.created_at,
        project_id: item.card.design.project_id, design_id: item.card.design.design_id,
        revision_id: item.card.design.revision_id, screens: item.card.design.screens,
      }));
  }

  // The bar is drawn for the question's one draft: it repaints with every place that draws the question.
  function mountDesignAnswer(host, id, handlers = {}) {
    let item = getSnapshot().list.find(candidate => candidate.id === id);
    if (!item?.card?.design) return null;
    const owner = options.design?.showing?.()?.owner;
    if (owner?.id === id && owner.origin === 'card' && threadReviewGuards.has(id)) {
      const owned = threadReviewGuards.get(id);
      const validDesign = () => {
        const shown = options.design?.showing?.();
        return threadReviewGuards.get(id) === owned && shown?.owner?.id === id && shown.owner.origin === 'card'
          && sameBoard(shown, owned.target) && shown.revision_id === owned.target.revision_id
          && (!shown.view_id || (owned.target.view_ids || [owned.target.view_id]).includes(shown.view_id));
      };
      if (!threadPinCurrent(owned.pin, item) || !validDesign()) return null;
      item = { ...item, threadPin: owned.pin, threadGuard: async actual => validDesign()
        && await verifyThreadPin(owned.pin, actual) && validDesign() };
    }
    stateFor(id).notification = item.notification;
    // The bar reads the question as the card has it now: a later list can bring its date, its current flag
    // or its source.
    const latest = () => latestItem(item);
    const bar = mountAnswerBar(typedApi, host, item, { ...handlers, latest, source: () => sourceLabel(latest().placement) });
    const form = { __questionItem: item, __typed: { paint: () => bar.paint() } };
    const forms = formsById.get(id) || new Set();
    forms.add(form);
    formsById.set(id, forms);
    return {
      id, paint: bar.paint, holding: bar.holding,
      destroy() {
        const held = formsById.get(id);
        held?.delete(form);
        if (held && !held.size) formsById.delete(id);
        bar.destroy();
      },
    };
  }

  function getDictation() {
    if (dictationTried) return dictation;
    dictationTried = true;
    if (options.dictation) dictation = options.dictation;
    else if (doc?.defaultView) {
      const { createDictation } = require('./question_dictation');
      dictation = createDictation({ env: doc.defaultView, cc, recorderOptions: options.recorderOptions });
    }
    return dictation;
  }

  const typedApi = {
    doc,
    pictures,
    later,
    stateFor,
    syncForms,
    send,
    reconcile: reconcileAfterUncertain,
    registerForm,
    designOpen,
    designStep,
    rereadDesign,
    pickDesign,
    pickStands,
    latest: latestItem,
    dictation: getDictation,
    recordings,
    reports,
    trackReport: (id, report) => reportCards.set(id, report),
    secretEntry,
    forgetSecret,
    saveSecret,
    reportTitle,
    reportOpened: item => syncForms(item.id),
    reportSent(item, outcome, title) {
      stateFor(item.id).receiptLabel = outcome === 'accept' ? 'Accepted' : 'Feedback sent';
      markSent(item, title);
    },
    isBlocked: item => BLOCKED_PHASES.includes(stateFor(item.id).phase),
  };
  const formOptions = {};

  function element(tag, className, parent, content) {
    const node = doc.createElement(tag);
    if (className) node.className = className;
    if (content !== undefined && content !== null) node.textContent = String(content);
    if (parent) parent.appendChild(node);
    return node;
  }

  function appendLaneIcon(parent, lane) {
    if (typeof options.renderLaneIcon === 'function') {
      try {
        const rendered = options.renderLaneIcon(lane, doc);
        if (rendered?.nodeType) { parent.appendChild(rendered); return; }
      } catch (_) { /* draw the table's symbol */ }
    }
    parent.appendChild(renderLaneIcon(lane, doc));
  }

  function renderQuestionHeading(parent, item) {
    const placement = item.placement;
    if (placement.kind === 'lane' || placement.kind === 'lane_goal') {
      const link = element('button', 'next-question-heading-link', parent);
      link.type = 'button';
      link.dataset.testid = `next-question-heading-${item.id}`;
      const lane = (data.inventory?.lanes || []).find((candidate) => candidate.lane_id === placement.laneId)
        || { lane_id: placement.laneId, title: placement.laneTitle, icon: placement.laneIcon };
      appendLaneIcon(link, lane);
      element('strong', 'next-question-lane-title', link, placement.laneTitle);
      if (placement.kind === 'lane_goal' && placement.goalTitle) {
        element('span', 'next-question-heading-separator', link, '·');
        element('span', 'next-question-goal-title', link, placement.goalTitle);
      }
      link.addEventListener('click', () => options.onOpenSpec?.(placement.specId, placement));
      return;
    }
    if (placement.kind === 'chat' && placement.chatId && placement.chatTitle) {
      const link = element('button', 'next-question-heading-link next-question-chat-link', parent, placement.chatTitle);
      link.type = 'button';
      link.dataset.testid = `next-question-heading-${item.id}`;
      link.addEventListener('click', () => options.onOpenChat?.(placement.chatId));
      return;
    }
    element('div', 'next-question-heading-title', parent, item.title);
  }

  function renderReceipt(parent, item, inCard) {
    const current = stateFor(item.id);
    if (current.phase === 'sent' && current.receiptExpiresAt > Date.now()) {
      const sent = element('div', 'next-question-sent', parent);
      if (current.skipping) { if (!inCard) element('span', 'next-question-skipped-label', sent, 'Skipped'); }
      else {
        element('span', 'next-question-sent-label', sent, current.receiptLabel || 'Answer sent');
        const [label, ...note] = current.receiptHasNote ? current.receiptText.split('\n') : [current.receiptText];
        const answer = element('span', 'next-question-sent-answer', sent, label);
        if (note.length) element('span', 'next-question-sent-note', answer, note.join('\n'));
      }
      return true;
    }
    if (current.phase === 'not_sent') element('div', 'next-question-not-sent', parent, 'Not sent');
    if (current.phase === 'check_failed') {
      const row = element('div', 'next-question-check-failed', parent);
      element('span', '', row, current.retryMessage || 'Answer status could not be checked.');
      const check = element('button', 'next-question-check', row, 'Check answer status');
      check.type = 'button';
      check.addEventListener('click', () => { void reconcileAfterUncertain(item); });
    }
    if (current.phase === 'sending' || current.phase === 'checking') {
      element('div', 'next-question-pending', parent, current.phase === 'checking' ? 'Checking answer status…' : current.skipping ? 'Skipping…' : 'Sending answer…');
    }
    return current.phase === 'sent' || current.phase === 'answered' || current.phase === 'closed' || (inCard && ['sending', 'checking'].includes(current.phase));
  }

  function renderListItem(parent, mount, item, isLater = false) {
    const row = element('article', 'next-question-list-item', parent);
    row.dataset.testid = `next-question-item-${item.id}`;
    row.dataset.questionId = item.id;
    const head = element('div', 'next-question-list-heading', row);
    renderQuestionHeading(head, item);
    const placement = item.placement;
    if (placement.kind === 'unplaced' && (placement.retryIdentity || placement.retryReads?.length)) {
      const retry = element('button', 'next-question-retry', head, 'Retry');
      retry.type = 'button';
      retry.addEventListener('click', () => { void retryForQuestion(item.id); });
    }
    if (isLater) {
      const time = element('time', 'next-question-placement', row, new Date(item.returnAt).toLocaleString());
      time.dateTime = item.returnAt;
    }
    const hasReceipt = renderReceipt(row, item, false);
    if (!hasReceipt && !['closed', 'answered'].includes(item.state.phase)) mountForm(row, mount, item, isLater);
  }

  function itemsForContext(snapshot, context) {
    const level = context?.level;
    let items = [];
    if (level === 'lane') items = snapshot.byLane.get(text(context.laneId)) || [];
    else if (level === 'goal') items = snapshot.byGoal.get(text(context.laneId))?.get(text(context.goalId)) || [];
    else if (level === 'spec') items = snapshot.bySpec.get(text(context.specId)) || [];
    else if (level === 'thread') {
      if (context.proposal && context.threadScope?.active && typeof context.sendReview === 'function') {
        const notification = proposalNotification(context.proposal), id = questionId(notification);
        if (snapshot.list.some(item => item.id === id)) return [];
        return [{ ...drawnParts(notification), notification, id, state: stateFor(id), placement: {},
          proposal: context.proposal, threadId: context.threadId, threadScope: context.threadScope, sendReview: context.sendReview }];
      }
      const targets = new Map((context.questions || []).map(question => [question.id, question]));
      items = snapshot.list.flatMap(item => {
        const target = targets.get(item.id);
        if (!target || !matchesThreadQuestion(item, target)) return [];
        const pin = { scope: context.threadScope, target };
        return [{ ...item, threadPin: pin, threadGuard: actual => verifyThreadPin(pin, actual) }];
      });
    }
    if (context?.noGoal) items = items.filter((item) => item.placement.kind === 'lane');
    return items;
  }

  function scopeKey(context) {
    if (context?.level === 'thread') return `thread:${text(context.threadId)}`;
    if (context?.level === 'lane') return `lane:${text(context.laneId)}${context.noGoal ? ':no-goal' : ''}`;
    if (context?.level === 'goal') return `goal:${text(context.laneId)}:${text(context.goalId)}`;
    return `spec:${text(context?.specId)}`;
  }

  function renderAbout(parent, item, context) {
    if (context.level === 'spec') return;
    const placement = item.placement;
    const about = placement.kind === 'lane_goal' && context.level === 'lane'
      ? [placement.goalTitle, placement.specTitle].filter(Boolean).join(' · ')
      : placement.specTitle;
    if (!about) return;
    const link = element('button', 'next-question-about', parent, about);
    link.type = 'button';
    link.addEventListener('click', () => options.onOpenSpec?.(placement.specId, placement));
  }

  function renderCardItem(parent, mount, items, index, context) {
    const item = items[index];
    if (!item) return;
    const current = stateFor(item.id);
    const card = element('article', 'next-question-card', parent);
    card.classList.add(current.phase === 'sent' ? (current.skipping ? 'is-skipped' : 'is-sent') : 'is-attention');
    card.dataset.testid = `next-question-card-${item.id}`;
    card.dataset.questionId = item.id;
    const header = element('header', 'next-question-card-header', card);
    if (!(current.phase === 'sent' && current.skipping)) {
      const mark = element('span', 'next-question-card-mark', header, current.phase === 'sent' ? '✓' : '?');
      mark.setAttribute('aria-hidden', 'true');
    }
    const label = element('span', 'next-question-card-label', header,
      current.phase === 'sent' ? (current.skipping ? 'Skipped' : 'Answer sent') : items.length > 1 ? `Question ${index + 1} of ${items.length}` : 'Needs your answer');
    label.dataset.testid = 'next-question-card-label';
    if (items.length > 1 && current.phase !== 'sent' && !['sending', 'checking', 'check_failed'].includes(current.phase)) {
      const spacer = element('span', 'next-question-card-spacer', header);
      spacer.setAttribute('aria-hidden', 'true');
      const previous = element('button', 'next-question-page next-question-prev', header, '‹');
      previous.type = 'button'; previous.setAttribute('aria-label', 'Previous question'); previous.dataset.testid = 'next-question-prev';
      previous.addEventListener('click', () => changePage(context, -1));
      const next = element('button', 'next-question-page next-question-next', header, '›');
      next.type = 'button'; next.setAttribute('aria-label', 'Next question'); next.dataset.testid = 'next-question-next';
      next.addEventListener('click', () => changePage(context, 1));
    }
    if (!(current.phase === 'sent' && current.skipping)) renderAbout(card, item, context);
    const receipt = renderReceipt(card, item, true);
    if (!receipt && !['closed', 'answered'].includes(current.phase)) mountForm(card, mount, item);
  }

  function changePage(context, delta) {
    const key = scopeKey(context);
    const snapshot = getSnapshot();
    const items = itemsForContext(snapshot, context);
    if (!items.length) return;
    const selectedId = pageByScope.get(key);
    const foundIndex = items.findIndex((item) => item.id === selectedId);
    const current = foundIndex < 0 ? 0 : foundIndex;
    const nextIndex = (current + delta + items.length) % items.length;
    pageByScope.set(key, items[nextIndex].id);
    for (const mount of mounts.values()) {
      if (mount.kind === 'cards' && mount.container && scopeKey(mount.context) === key) renderMount(mount);
    }
  }

  // ---- the Questions card: the waiting questions by title, then one at a time
  const view = { mode: 'list', id: null, order: [] };

  function ageLabel(createdAt) {
    const at = Date.parse(createdAt || '');
    if (!Number.isFinite(at)) return '';
    const minutes = Math.max(0, Math.floor((Date.now() - at) / 60000));
    if (minutes < 1) return 'now';
    if (minutes < 60) return `${minutes}m`;
    if (minutes < 60 * 24) return `${Math.floor(minutes / 60)}h`;
    return `${Math.floor(minutes / 1440)}d`;
  }

  function sourceLabel(placement) {
    if (placement.kind === 'lane' || placement.kind === 'lane_goal') {
      return [placement.laneTitle, placement.kind === 'lane_goal' ? placement.goalTitle : ''].filter(Boolean).join(' · ');
    }
    if (placement.kind === 'chat') return placement.chatTitle || '';
    return '';
  }

  const isWaiting = item => !['sent', 'answered', 'closed'].includes(item.state.phase);

  function setView(mode, id) {
    if (view.mode === 'one' && (mode !== 'one' || view.id !== id)) leaveQuestion(view.id);
    view.mode = mode;
    view.id = mode === 'one' ? id : null;
    renderAll();
    emit();
  }

  function nextAfter(id, order, ids) {
    const from = order.indexOf(id);
    if (from < 0) return ids[0] || null;
    for (let step = 1; step <= order.length; step += 1) {
      const candidate = order[(from + step) % order.length];
      if (ids.includes(candidate)) return candidate;
    }
    return null;
  }

  function turn(snapshot, by) {
    const waiting = snapshot.list.filter(isWaiting);
    const at = waiting.findIndex(item => item.id === view.id);
    if (at < 0 || waiting.length < 2) return;
    setView('one', waiting[(at + by + waiting.length) % waiting.length].id);
  }

  function renderRow(parent, item, later) {
    const row = element('button', `nq-row${later ? ' is-later' : ''}`, parent);
    row.type = 'button';
    row.dataset.testid = `next-question-row-${item.id}`;
    row.dataset.questionId = item.id;
    const mark = element('span', 'nq-row-icon', row);
    mark.appendChild(icon(doc, item.card?.kind || 'approval', 16));
    const words = element('span', 'nq-row-words', row);
    element('span', 'nq-row-kind', words, cardModel.kindLine(item.card).toUpperCase());
    element('b', 'nq-row-title', words, item.title);
    if (later) element('span', 'nq-row-source', words, `Back ${new Date(item.returnAt).toLocaleString()}`);
    else if (sourceLabel(item.placement)) element('span', 'nq-row-source', words, sourceLabel(item.placement));
    const age = ageLabel(item.notification?.created_at);
    if (age) element('time', 'nq-row-age', row, age);
    row.addEventListener('click', () => {
      localSnoozes.delete(item.id);
      setView('one', item.id);
    });
  }

  function renderSource(parent, item) {
    const placement = item.placement;
    if (placement.kind === 'lane' || placement.kind === 'lane_goal' || (placement.kind === 'chat' && placement.chatId && placement.chatTitle)) {
      const source = element('div', 'nq-source', parent);
      renderQuestionHeading(source, item);
      source.lastChild.appendChild(icon(doc, 'chevron', 13));
    }
    if (placement.kind === 'unplaced' && (placement.retryIdentity || placement.retryReads?.length)) {
      const retry = element('button', 'next-question-retry', parent, 'Retry');
      retry.type = 'button';
      retry.dataset.testid = 'next-question-identity-retry';
      retry.addEventListener('click', () => { void retryForQuestion(item.id); });
    }
  }

  function renderCardHeader(parent, mount, snapshot, waiting) {
    const head = element('header', 'nq-card-head', parent);
    const close = () => mount.handlers?.onClose?.();
    if (view.mode === 'list') {
      element('span', 'nq-card-title', head, 'Questions');
      element('span', 'nq-count', head, `${waiting.length} waiting`);
      element('span', 'nq-grow', head);
    } else {
      const back = element('button', 'nq-back', head);
      back.type = 'button';
      back.appendChild(icon(doc, 'left', 15, 2.2));
      back.append('All questions');
      back.addEventListener('click', () => setView('list'));
      element('span', 'nq-grow', head);
      const at = waiting.findIndex(item => item.id === view.id);
      if (at >= 0 && waiting.length > 1) {
        element('span', 'nq-count', head, `${at + 1} of ${waiting.length}`);
        const previous = element('button', 'nq-head-button next-question-prev', head);
        previous.type = 'button'; previous.setAttribute('aria-label', 'Previous question'); previous.dataset.testid = 'next-question-prev';
        previous.appendChild(icon(doc, 'left', 15, 2.2));
        previous.addEventListener('click', () => turn(snapshot, -1));
        const next = element('button', 'nq-head-button next-question-next', head);
        next.type = 'button'; next.setAttribute('aria-label', 'Next question'); next.dataset.testid = 'next-question-next';
        next.appendChild(icon(doc, 'chevron', 15, 2.2));
        next.addEventListener('click', () => turn(snapshot, 1));
      }
    }
    const shut = element('button', 'nq-head-button nq-close', head);
    shut.type = 'button'; shut.setAttribute('aria-label', 'Close'); shut.dataset.testid = 'next-question-close';
    shut.appendChild(icon(doc, 'close', 16));
    shut.addEventListener('click', close);
  }

  // An answer on its way keeps its question on the card even when the daemon's frame has already closed it,
  // so the receipt can show where he sent it.
  function inFlightItem(id, snapshot) {
    const current = stateById.get(id);
    if (!current?.notification || !['sending', 'checking'].includes(current.phase)) return null;
    if (snapshot.list.some(item => item.id === id)) return null;
    const notification = current.notification;
    return {
      id, notification, ...drawnParts(notification),
      specId: questionSpecId(notification), producerId: questionProducerId(notification),
      placement: placementFor(notification, data.inventory?.lanes || [], laneReads, sessionIndex(data.sessions)),
    };
  }

  function renderQuestionsCard(mount, snapshot) {
    const container = mount.container;
    container.classList.add('next-questions-card');
    const waiting = snapshot.list.filter(isWaiting);
    const ids = snapshot.list.map(item => item.id);
    const inFlight = view.mode === 'one' ? inFlightItem(view.id, snapshot) : null;
    if (view.mode === 'one' && !inFlight && !ids.includes(view.id) && !snapshot.snoozed.some(item => item.id === view.id)) {
      // Answered or closed elsewhere while showing: the next question after it in order, else the list.
      const next = nextAfter(view.id, view.order, ids);
      leaveQuestion(view.id);
      if (next) view.id = next; else { view.mode = 'list'; view.id = null; }
    }
    view.order = ids;
    renderCardHeader(container, mount, snapshot, waiting);
    const body = element('div', `nq-page${view.mode === 'one' ? ' is-one' : ''}`, container);
    if (view.mode === 'list') {
      if (options.questionReadFailed?.()) {
        const error = element('div', 'next-question-check-failed', body, 'Questions could not be refreshed. ');
        const retry = element('button', 'next-question-retry', error, 'Retry');
        retry.type = 'button';
        retry.addEventListener('click', () => { void options.retryQuestionIdentity?.(); });
      } else if (!waiting.length) element('div', 'next-question-empty', body, 'No questions waiting.');
      for (const item of waiting) renderRow(body, item, false);
      if (snapshot.snoozed.length) {
        element('div', 'nq-fold', body, `Later · ${snapshot.snoozed.length}`);
        for (const item of snapshot.snoozed) renderRow(body, item, true);
      }
      return;
    }
    const item = snapshot.list.find(candidate => candidate.id === view.id) || snapshot.snoozed.find(candidate => candidate.id === view.id) || inFlight;
    const current = stateFor(item.id);
    const isLater = !snapshot.list.includes(item) && !!item.returnAt && snapshot.snoozed.some(candidate => candidate.id === item.id);
    body.dataset.questionId = item.id;
    if (current.phase === 'sent') body.classList.add('is-done');
    // The receipt says "Answer sent" itself; a skip has no receipt line of its own on the card.
    if (current.phase === 'sent' && current.skipping && current.receiptExpiresAt > Date.now()) {
      element('div', 'next-question-card-label nq-done-label', body, 'Skipped');
    }
    const receipt = renderReceipt(body, item, true);
    if (receipt && ['sent', 'answered', 'closed'].includes(current.phase)) {
      element('p', 'nq-title nq-done-title', body, item.title);
      return;
    }
    if (item.card) {
      mountForm(body, mount, item, isLater, { renderSource: parent => renderSource(parent, item) });
      return;
    }
    // A question without a card the web can read: today's form inside the new card.
    element('div', 'nq-kind', body, 'QUESTION');
    renderSource(body, item);
    element('p', 'nq-title', body, item.title);
    if (!receipt) mountForm(body, mount, item, isLater);
  }

  // Opening the card shows the one waiting question directly when nothing else is waiting or in Later.
  function openCard() {
    const snapshot = getSnapshot();
    const waiting = snapshot.list.filter(isWaiting);
    if (view.mode === 'list' && waiting.length === 1 && !snapshot.snoozed.length) { view.mode = 'one'; view.id = waiting[0].id; }
    renderAll();
  }

  function leaveCard() { leaveQuestion(); }

  function showQuestion(id) { setView('one', id); }

  function mountCard(container, handlers = {}) {
    return registerMount(container, { kind: 'card', container, handlers, formIds: new Set(), formRefs: new Map() });
  }

  function renderSaid(container, specId) {
    const entry = saidBySpec.get(specId);
    container.replaceChildren();
    if (!entry?.text) return;
    const line = element('div', 'next-question-you-said', container);
    element('span', 'next-question-you-said-label', line, 'You said');
    element('span', 'next-question-you-said-answer', line, entry.text);
  }

  function renderMount(mount) {
    if (!doc || !mount.container || disposed) return;
    const active = mount.container.contains(doc.activeElement) ? doc.activeElement : null;
    const focus = active && captureEditableFocus();
    const restorePicture = pictures.captureFocus(active);
    releaseMountForms(mount);
    drawMount(mount);
    editorLayout(mount, false);
    restoreEditableFocus(focus);
    restorePicture?.();
  }

  function drawMount(mount) {
    if (mount.kind === 'said') {
      renderSaid(mount.container, mount.specId);
      return;
    }
    mount.container.replaceChildren();
    const snapshot = getSnapshot();
    if (mount.kind === 'card') { renderQuestionsCard(mount, snapshot); return; }
    if (mount.kind === 'list') {
      mount.container.classList.add('next-questions-list');
      if (options.questionReadFailed?.()) {
        const error = element('div', 'next-question-check-failed', mount.container, 'Questions could not be refreshed. ');
        const retry = element('button', 'next-question-retry', error, 'Retry');
        retry.type = 'button';
        retry.addEventListener('click', () => { void options.retryQuestionIdentity?.(); });
      }
      if (!snapshot.list.length && !options.questionReadFailed?.()) {
        element('div', 'next-question-empty', mount.container, 'No questions waiting.');
      }
      for (const item of snapshot.list) renderListItem(mount.container, mount, item);
      if (snapshot.snoozed.length) {
        const group = element('details', 'next-question-later-group', mount.container);
        group.open = !!mount.laterOpen;
        const label = element('summary', 'next-question-list-heading', group, `Later · ${snapshot.snoozed.length}`);
        label.addEventListener('click', () => { mount.laterOpen = !group.open; });
        group.addEventListener('toggle', () => { mount.laterOpen = group.open; });
        for (const item of snapshot.snoozed) renderListItem(group, mount, item, true);
      }
      return;
    }
    mount.container.classList.add('next-question-cards');
    if (mount.context?.level === 'spec') void ensureYouSaid(mount.context.specId);
    const items = itemsForContext(snapshot, mount.context);
    if (!items.length) return;
    const key = scopeKey(mount.context);
    const returned = items.find(item => snoozedIds.has(item.id));
    const selectedId = returned?.id || pageByScope.get(key);
    let index = selectedId ? items.findIndex((item) => item.id === selectedId) : 0;
    if (index < 0) index = 0;
    pageByScope.set(key, items[index].id);
    renderCardItem(mount.container, mount, items, index, mount.context);
    if (returned && !mount.container.closest('[hidden]') && snoozedIds.delete(returned.id)) saveObservedSnoozes();
  }

  function renderAll() {
    // A secret card answered or closed elsewhere takes what was typed on it with it.
    if (secretEntries.size || reportCards.size) {
      const snapshot = getSnapshot();
      const open = new Set(snapshot.list.map(item => item.id));
      for (const id of reportCards.keys()) {
        if (!open.has(id) && !snapshot.snoozed.some(item => item.id === id)) {
          reports.release(id);
          reports.forget(reportCards.get(id));
          reportCards.delete(id);
        }
      }
      for (const id of [...secretEntries.keys()]) if (!open.has(id)) secretEntries.delete(id);
    }
    for (const [container, mount] of [...mounts]) {
      if (container.isConnected === false && container.ownerDocument?.documentElement?.contains(container) === false) {
        releaseMountForms(mount);
        mounts.delete(container);
        continue;
      }
      renderMount(mount);
    }
  }

  // A redraw replaces the form. Restore the active field and selection within the same question and mount.
  // A form can hold several such boxes (answer note, Later, review feedback); focus goes back only to the same one.
  function ownRole(box) {
    if (box.closest('.next-question-later')) return 'later';
    if (box.classList.contains('nq-feedback-text')) return 'feedback';
    if (box.classList.contains('nq-reject-text')) return 'reject';
    return 'note';
  }

  function captureEditableFocus() {
    const active = doc?.activeElement;
    if (!active?.classList?.contains('next-question-own')) return null;
    const form = active.closest('.next-question-form');
    const container = [...mounts.keys()].find(candidate => candidate.contains(active));
    if (!form || !container) return null;
    const mount = mounts.get(container);
    return {
      container,
      kind: mount.kind,
      scope: mount.kind === 'cards' ? scopeKey(mount.context) : '',
      questionId: form.dataset.questionId || '',
      role: ownRole(active),
      scrollTop: active.scrollTop,
      pageTop: active.closest('.nq-page')?.scrollTop,
      selectionStart: active.selectionStart,
      selectionEnd: active.selectionEnd,
      selectionDirection: active.selectionDirection,
    };
  }

  function restoreEditableFocus(focus, pending) {
    if (!focus?.questionId) return;
    // A verified queue reply belongs only to its replacement mount. Another
    // surface may show the same question while the status read is in flight.
    let container = pending ? pending.host : focus.container;
    if (!mounts.has(container) || container.isConnected === false) {
      if (pending) return;
      container = [...mounts].find(([, mount]) => mount.kind === focus.kind
        && (mount.kind !== 'cards' || scopeKey(mount.context) === focus.scope))?.[0];
    }
    const form = container && [...container.querySelectorAll('.next-question-form')]
      .find(candidate => candidate.dataset.questionId === focus.questionId);
    const target = form && [...form.querySelectorAll('.next-question-own')].find(candidate => ownRole(candidate) === focus.role);
    if (!target || target === doc.activeElement || target.disabled || typeof target.focus !== 'function') return;
    if (!pending || (pending.refocus && doc.activeElement === doc.body)) target.focus({ preventScroll: true });
    if (Number.isFinite(focus.selectionStart) && Number.isFinite(focus.selectionEnd)) {
      target.setSelectionRange(focus.selectionStart, focus.selectionEnd, focus.selectionDirection);
    }
    // Focusing and restoring a range can each scroll the new textarea.
    target.scrollTop = pending ? pending.top : focus.scrollTop;
    const page = target.closest('.nq-page');
    if (page && focus.pageTop) page.scrollTop = focus.pageTop;
  }

  function registerMount(container, mount) {
    if (!container || !doc) return () => {};
    const prior = mounts.get(container);
    if (prior) { if (prior.context?.threadScope) { prior.context.threadScope.active = false; retireThreadReviews(prior.context.threadScope); } releaseMountForms(prior); }
    mounts.set(container, mount);
    renderMount(mount);
    return () => {
      const current = mounts.get(container);
      if (current !== mount) return;
      if (mount.context?.threadScope) { mount.context.threadScope.active = false; retireThreadReviews(mount.context.threadScope); }
      releaseMountForms(mount);
      mounts.delete(container);
      container.replaceChildren();
    };
  }

  function mountList(container) {
    return registerMount(container, { kind: 'list', container, formIds: new Set(), formRefs: new Map() });
  }

  function mountCards(container, context = {}) {
    const mount = { kind: 'cards', container, context: { ...context }, formIds: new Set(), formRefs: new Map() };
    const unmount = registerMount(container, mount);
    if (context.threadScope) unmount.update = next => {
      mount.context = { ...next }; retireThreadReviews(next.threadScope); renderMount(mount);
    };
    return unmount;
  }

  function selectContextQuestion(context, id) {
    if (!itemsForContext(getSnapshot(), context).some(item => item.id === id)) return false;
    const key = scopeKey(context);
    pageByScope.set(key, id);
    for (const mount of mounts.values()) {
      if (mount.kind === 'cards' && scopeKey(mount.context) === key) renderMount(mount);
    }
    return true;
  }

  function mountYouSaid(container, specId) {
    const id = text(specId);
    const unmount = registerMount(container, { kind: 'said', container, specId: id, formIds: new Set(), formRefs: new Map() });
    void ensureYouSaid(id);
    return unmount;
  }

  function update(next = {}) {
    const owner = options.design?.showing?.()?.owner;
    const wasLater = owner && questionPlace(owner.id) === 'later';
    if (Object.prototype.hasOwnProperty.call(next, 'inventory')) { data.inventory = next.inventory; dataOverrides.add('inventory'); }
    if (Object.prototype.hasOwnProperty.call(next, 'notifications')) { data.notifications = next.notifications; dataOverrides.add('notifications'); }
    if (Object.prototype.hasOwnProperty.call(next, 'sessions')) {
      data.sessions = next.sessions;
      dataOverrides.add('sessions');
      reports.refreshNames();
    }
    refresh();
    // Sent to Later elsewhere: a Design its card opened closes, as a Later from the card closes it. A card
    // already in Later when it opened Design keeps it.
    if (owner?.origin === 'card' && !wasLater && questionPlace(owner.id) === 'later') leaveQuestion(owner.id);
    return getSnapshot();
  }

  function subscribe(listener) {
    if (typeof listener !== 'function') return () => {};
    listeners.add(listener);
    listener(getSnapshot());
    return () => listeners.delete(listener);
  }

  function dispose() {
    leaveQuestion();
    disposed = true;
    unsubscribeReads?.();
    unsubscribeReads = null;
    for (const current of stateById.values()) if (current.timer) clearTimeout(current.timer);
    for (const [container, mount] of mounts) {
      releaseMountForms(mount);
      container.replaceChildren();
    }
    mounts.clear();
    listeners.clear();
  }

  if (typeof laneReads?.subscribe === 'function') {
    try { unsubscribeReads = laneReads.subscribe(() => refresh()); } catch (_) { unsubscribeReads = null; }
  }
  refresh();

  // The daemon's asset frames reach an open report and the count on its card; the seat says when it
  // closed the report by itself.
  const assetFrame = frame => reports.frame(frame);
  const reportClosed = () => { reports.closed(); for (const id of reportCards.keys()) syncForms(id); };

  return {
    update, getSnapshot, mountList, mountCards, selectContextQuestion, mountCard, mountYouSaid, openCard, leaveCard, showQuestion, retryForQuestion, subscribe, dispose,
    designReviews, mountDesignAnswer, picture: (blob, title, className) => pictures.frame(blob, title, className),
    assetFrame, reportClosed, captureFocus: captureEditableFocus, restoreFocus: restoreEditableFocus,
  };
}

module.exports = {
  ANSWERED_STATES,
  RECEIPT_MS,
  buildQuestionPlacement,
  createQuestions,
  hasStoredAnswer,
  isQuestionOpen,
  latestAnsweredRecord,
  questionActionKind,
  questionId,
  storedAnswerText,
  uniqueOpenNotifications,
};
