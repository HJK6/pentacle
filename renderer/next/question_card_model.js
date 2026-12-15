'use strict';

const { parseQuestionCard } = require('../../pentacle-chat-core/src/services/questionCard.ts');
const { localizeQuestionCard, localizeQuestionOptions } = require('../../pentacle-chat-core/src/services/questionCardTime.ts');

// What a typed card means for the web: which card an open question carries, how it reads on the
// kind line, and what an answer sends. Nothing here draws or talks to the daemon.

const KIND_NAMES = { approval: 'APPROVAL', decision: 'DECISION', action: 'ACTION', input: 'INPUT', check: 'CHECK', review: 'REVIEW' };
const SUBKIND_NAMES = { spend: 'SPEND', send: 'SEND', limit: 'LIMIT', permission: 'PERMISSION', routine: 'ROUTINE', code: 'CODE', secret: 'SECRET' };

// The card as this build reads it, or null: the question is then drawn with today's form.
// Its text is drawn in the device zone, against the time the card was asked.
function cardOf(notification) {
  try { return localizeQuestionCard(parseQuestionCard(notification?.question) || null, notification?.created_at) || null; } catch (_) { return null; }
}

// The notification the typed form reads: option labels and descriptions in the device zone, every
// `value` and everything else as delivered, so answers send what the agent wrote.
function shownNotification(notification) {
  const options = notification?.question?.options;
  if (!Array.isArray(options)) return notification;
  return { ...notification, question: { ...notification.question, options: localizeQuestionOptions(options, notification.created_at) } };
}

function kindLine(card) {
  if (!card) return 'Question';
  const sub = card.kind === 'review' ? (card.subkind === 'report' ? 'REPORT' : 'DESIGN') : SUBKIND_NAMES[card.subkind];
  return [KIND_NAMES[card.kind], sub].filter(Boolean).join(' · ');
}

function rawOptions(notification) {
  return Array.isArray(notification?.question?.options) ? notification.question.options : [];
}

function entryOption(notification) {
  return rawOptions(notification).find(option => option?.entry) || null;
}

// Rows in the order given: an option on its own, or a group of adjacent options sharing a row.
function optionRows(options) {
  const rows = [];
  for (let at = 0; at < options.length; at += 1) {
    const option = options[at];
    if (option.group === undefined) { rows.push({ option }); continue; }
    const group = [];
    while (at < options.length && options[at].group === option.group) { group.push(options[at]); at += 1; }
    at -= 1;
    rows.push({ group: option.group, options: group });
  }
  return rows;
}

function hasPictures(options) {
  return options.length > 0 && options.every(option => option.image);
}

function emptyTypedDraft() {
  return { clicked: false, seeded: false, entry: null, value: '', unit: '', screen: 0, feedback: null, feedbackSeq: 0 };
}

function units(card) {
  return Array.isArray(card?.input?.units) ? card.input.units : [];
}

function currentUnit(card, draft) {
  return draft.unit || units(card)[0] || '';
}

function entryNumber(option, draft) {
  return draft.entry ?? option.entry.initial;
}

function entryWords(option, draft) {
  return `${entryNumber(option, draft)}${option.entry.unit}`;
}

function valueWords(card, draft) {
  const value = draft.value.trim();
  if (!value) return '';
  const unit = card.input.type === 'number' ? currentUnit(card, draft) : '';
  return unit ? `${value} ${unit}` : value;
}

const joinLines = parts => parts.filter(Boolean).join('\n');

function labelsFor(options, values) {
  return values.map(value => {
    const option = options.find(candidate => String(candidate.value) === String(value));
    return (typeof option?.label === 'string' && option.label.trim()) || String(value);
  });
}

// One answer of the card: the arguments for notification.resolve and the words the receipt shows.
function answer(options, values, words) {
  const payload = { ...(values.length ? { selections: values.map(String) } : {}), ...(words ? { custom_text: words } : {}), submit: true };
  return { payload, label: joinLines([labelsFor(options, values).join(', '), words]), hasNote: values.length > 0 && !!words };
}

// What the default footer's primary sends, from what the card shows right now; null while there is nothing to send.
function primaryAnswer(notification, card, draft, multiSelect) {
  const options = rawOptions(notification);
  const note = draft.text.trim();
  if (card.kind === 'input') {
    const first = valueWords(card, draft);
    const words = joinLines([first, note]);
    return words ? { payload: { text: words, submit: true }, label: words, hasNote: false } : null;
  }
  if (card.kind === 'action' && card.input) {
    const code = draft.value.trim();
    return code ? answer(options, [], code) : null;
  }
  const values = multiSelect ? draft.values.map(String) : draft.values.slice(0, 1).map(String);
  const entry = entryOption(notification);
  const entryChosen = entry && values.includes(String(entry.value));
  const words = entryChosen ? joinLines([entryWords(entry, draft), note]) : note;
  if (!values.length && !words) return null;
  return answer(options, values, words);
}

// One option sent on its own button: with the note when the card has one, alone otherwise.
function optionAnswer(notification, value, note = '') {
  const options = rawOptions(notification);
  const entry = entryOption(notification);
  const words = String(entry?.value) === String(value) ? joinLines([`${entry.entry.initial}${entry.entry.unit}`, note]) : note;
  return answer(options, [String(value)], words);
}

// The action card without a code field: the done option is the primary while the field is empty.
function actionAnswer(notification, card, draft) {
  const note = draft.text.trim();
  const done = rawOptions(notification)[0];
  if (!note) return optionAnswer(notification, done.value);
  return answer(rawOptions(notification), [], note);
}

// A secret entry card (input, subkind secret): its values never enter the draft, an answer or a receipt.
function isSecretCard(card) {
  return card?.kind === 'input' && card.subkind === 'secret' && !!card.secret;
}

// The values Save sends, exactly as typed, or null while a field is blank.
function secretValues(card, values) {
  const out = {};
  for (const field of card.secret.fields) {
    const value = typeof values?.[field.id] === 'string' ? values[field.id] : '';
    if (!value.trim()) return null;
    out[field.id] = value;
  }
  return out;
}

function feedbackAnswer(text) {
  const words = text.trim();
  return words ? { payload: { custom_text: words, submit: true }, label: words, hasNote: false } : null;
}

module.exports = {
  actionAnswer, cardOf, currentUnit, emptyTypedDraft, entryNumber, entryOption, entryWords, feedbackAnswer,
  hasPictures, isSecretCard, joinLines, kindLine, optionAnswer, optionRows, primaryAnswer, rawOptions, secretValues, shownNotification, units, valueWords,
};
