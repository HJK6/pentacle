'use strict';

const { localizeQuestionOptions } = require('../pentacle-chat-core/src/services/questionCardTime.ts');
const { utcLocalizer } = require('../pentacle-chat-core/src/services/utcProse.ts');

function durableQuestionNotificationId(notification) {
  return String(notification?.notification_id || notification?.id || '').trim();
}

function mergeDurableQuestionNotification(previous, notification) {
  const merged = { ...previous, ...notification, question: { ...previous?.question, ...notification?.question } };
  if (merged.producer !== 'agent_question.v1' || !String(merged.answer_to_stream_id || merged.question?.producer_stream_id || '').trim()) return null;
  const open = value => String(value?.state || 'open') === 'open' && String(value?.question?.state || 'open') === 'open';
  if (previous && !open(previous) && open(merged)) return null;
  return merged;
}


function durableQuestionOptionBModel(notification) {
  const question = notification?.question || {};
  // What the model carries is what the card draws: UTC times in the device zone, against the time the question was asked.
  const createdAt = notification?.created_at;
  const localize = utcLocalizer(createdAt);
  let options = Array.isArray(question.options) ? question.options : [];
  if (!options.length && question.response_mode === 'ack') {
    options = [{ label: 'Acknowledge', value: 'ack' }];
  }
  // Only the drawn label and description are converted; each value, and the label a value falls back to, is as delivered.
  const drawn = localizeQuestionOptions(options, createdAt);
  // Older payloads may omit the flag. Even an unreadable secret card must never fall back to a text field.
  const allowCustom = question.card?.subkind !== 'secret';
  return {
    ...question,
    free_text: allowCustom,
    // Legacy choices may accept words without accepting the reserved Skip answer.
    canSkip: question.response_mode === 'free_text' || question.allow_custom === true ||
      question.allowCustom === true || question.card?.subkind === 'secret',
    _unavailable: Array.isArray(question.questions) && question.questions.length > 0,
    question_key: question.question_id || durableQuestionNotificationId(notification),
    header: localize(notification?.title || 'Question'),
    prompt: localize(notification?.body || ''),
    multiSelect: question.response_mode === 'multi_choice',
    customText: allowCustom && question.response_mode !== 'free_text',
    options: options.map((opt, index) => ({
      index: index + 1,
      label: drawn[index]?.label || String(opt?.value ?? `Option ${index + 1}`),
      value: Object.prototype.hasOwnProperty.call(opt || {}, 'value')
        ? opt.value
        : (opt?.label || String(index + 1)),
      description: typeof drawn[index]?.description === 'string' ? drawn[index].description : undefined,
      // The typed card's extras travel with the option; only its reader decides what they mean.
      ...Object.fromEntries(['group', 'chip', 'entry', 'image'].filter(key => opt?.[key] !== undefined).map(key => [key, opt[key]])),
    })),
  };
}


module.exports = { durableQuestionNotificationId, durableQuestionOptionBModel, mergeDurableQuestionNotification };
