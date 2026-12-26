'use strict';

const { icon, make } = require('./question_blocks');
const model = require('./question_card_model');
const voice = require('./question_voice');

// The card and the Design bar share a feedback draft. Only an explicit tap includes a choice.
// This still uses Send feedback, which needs words and does not grant approval.
function mountFeedbackChoice(api, host, id, getDraft, getOption) {
  const { doc } = api;
  const button = make(doc, 'button', 'next-question-option', host);
  button.type = 'button';
  button.setAttribute('role', 'checkbox');
  make(doc, 'span', 'next-question-mark', button).setAttribute('aria-hidden', 'true');
  const words = make(doc, 'span', 'nq-option-words', button);
  const label = make(doc, 'span', 'next-question-option-label', words);
  make(doc, 'span', 'next-question-option-description', words, 'Include this choice as feedback only. The design will still need approval.');
  button.addEventListener('click', () => {
    const feedback = getDraft().feedback;
    if (!feedback || voice.live(feedback)) return;
    feedback.choice = feedback.choice == null ? getOption().value : null;
    api.syncForms(id);
  });
  return () => {
    const feedback = getDraft().feedback;
    const picked = feedback?.choice != null;
    label.textContent = getOption().label;
    button.setAttribute('aria-checked', String(picked));
    button.classList.toggle('is-selected', picked);
    button.disabled = voice.live(feedback);
    button.dataset.paintDisabled = String(button.disabled);
  };
}

// A design review on its card: the screens on the card, the design opened beside it, a newer-revision
// line, and feedback typed or spoken. Approving and sending feedback are answers like any other.
// Spoken feedback is drawn with the chat composer's recording panel and sent as said, without
// showing the words first (operator, 2026-12-15).
function mountReview(api, form, item, card, current) {
  const { doc } = api;
  const draft = current.draft;
  const design = card.design;
  const screens = design.screens;
  const board = { project_id: design.project_id, design_id: design.design_id, revision_id: design.revision_id };

  const area = make(doc, 'div', 'nq-review', form);
  const stale = make(doc, 'p', 'nq-stale', area);
  stale.hidden = true;
  const shot = make(doc, 'button', 'nq-shot', area);
  shot.type = 'button';
  shot.dataset.testid = 'next-question-shot';
  const shotPicture = make(doc, 'span', 'nq-shot-pic', shot);
  const chip = make(doc, 'span', 'nq-shot-chip', shot);
  const nav = make(doc, 'div', 'nq-nav', area);
  const previous = make(doc, 'button', 'nq-nav-button', nav);
  previous.type = 'button'; previous.setAttribute('aria-label', 'Previous screen'); previous.appendChild(icon(doc, 'left', 14, 2.2));
  const where = make(doc, 'span', 'nq-nav-where', nav);
  const next = make(doc, 'button', 'nq-nav-button', nav);
  next.type = 'button'; next.setAttribute('aria-label', 'Next screen'); next.appendChild(icon(doc, 'chevron', 14, 2.2));
  const strip = make(doc, 'div', 'nq-strip', area);
  const thumbs = screens.map((screen, index) => {
    const thumb = make(doc, 'button', 'nq-strip-item', strip);
    thumb.type = 'button';
    thumb.setAttribute('aria-label', screen.title);
    thumb.title = screen.title;
    thumb.appendChild(api.pictures.frame(screen.blob, screen.title, 'nq-strip-pic'));
    thumb.addEventListener('click', () => go(index));
    return thumb;
  });
  previous.addEventListener('click', () => go(draft.screen - 1));
  next.addEventListener('click', () => go(draft.screen + 1));

  // The flag and label from the question as the page has it now: a later delivery, or the click's re-read once
  // the page's store has it, can change them after this card drew.
  const latestDesign = () => api.latest(item).card?.design ?? design;
  const isStale = () => latestDesign().current === false;
  const at = () => Math.max(0, Math.min(screens.length - 1, draft.screen | 0));

  function go(index) {
    draft.screen = (index + screens.length) % screens.length;
    api.designStep(item, board, screens[draft.screen].view_id);
    api.syncForms(item.id);
  }

  shot.addEventListener('click', async () => {
    // The flag on the card can be missing or old: read it again from the daemon at the click. The question
    // can be answered, closed, sent to Later or left meanwhile, or clicked again: then this click opens nothing.
    const pick = api.pickDesign(item);
    await api.rereadDesign(item);
    if (!api.pickStands(pick)) return;
    api.syncForms(item.id);
    // The reviewed pictures still name their saved revision when a newer one exists.
    api.designOpen(item, { ...board, view_ids: screens.map(screen => screen.view_id) }, screens[at()].view_id);
  });

  let shownScreen = -1;
  function paintReview() {
    const index = at();
    if (index !== shownScreen) {
      shownScreen = index;
      shotPicture.replaceChildren(api.pictures.frame(screens[index].blob, screens[index].title, 'nq-shot-frame'));
    }
    const old = isStale();
    stale.hidden = !old;
    stale.textContent = old ? `A newer version has been published. These pictures are ${latestDesign().label}.` : '';
    chip.replaceChildren(icon(doc, 'expand', 12), old ? 'Open reviewed version' : 'Open in Design');
    shot.setAttribute('aria-label', old ? 'Open reviewed version' : 'Open in Design');
    where.replaceChildren();
    make(doc, 'b', '', where, screens[index].title);
    where.append(` · ${index + 1} / ${screens.length}`);
    thumbs.forEach((thumb, i) => thumb.classList.toggle('on', i === index));
  }

  // ---- feedback
  // draft.feedback: { text, phase: idle | starting | recording | sending, error, levels, durationMs }
  let paintChoice = null;
  let feedbackBox = null;
  let micButton = null;
  let voicePanel = null;
  let sendFeedback = null;
  let errorLine = null;
  let feedbackHost = null;
  let focusNext = false;

  function startFeedback() {
    draft.feedback = { text: '', phase: 'idle', error: '', levels: [], durationMs: 0, seq: 0 };
    draft.feedbackSeq += 1;
    focusNext = true;
    api.syncForms(item.id);
  }

  function cancelFeedback() {
    api.recordings.end(draft.feedback);
    draft.feedback = null;
    api.syncForms(item.id);
  }

  // Send feedback while recording: stop, turn it into text, and answer with the typed text and the words.
  async function sendSpoken(feedback) {
    const words = await api.recordings.finish(feedback);
    if (!words) return;
    feedback.text = voice.joinWords(feedback.text, words);
    const prepared = model.feedbackAnswer(item.shown, feedback);
    if (prepared) await api.send(item, false, prepared);
    else api.syncForms(item.id);
  }

  function mountFeedback(parent) {
    feedbackHost = make(doc, 'div', 'nq-feedback', parent);
    feedbackHost.hidden = true;
    make(doc, 'span', 'nq-label', feedbackHost, 'Your feedback');
    paintChoice = mountFeedbackChoice(api, feedbackHost, item.id, () => draft, () => model.rawOptions(item.shown)[0]);
    const box = make(doc, 'div', 'nq-fb', feedbackHost);
    feedbackBox = make(doc, 'textarea', 'next-question-own nq-feedback-text', box);
    feedbackBox.rows = 3;
    feedbackBox.placeholder = 'Say or type what to change';
    feedbackBox.setAttribute('aria-label', 'Your feedback');
    feedbackBox.addEventListener('input', () => { if (draft.feedback) { draft.feedback.text = feedbackBox.value; api.syncForms(item.id); } });
    if (api.dictation()?.supported()) {
      micButton = make(doc, 'button', 'nq-mic', box);
      micButton.type = 'button';
      micButton.setAttribute('aria-label', 'Speak');
      micButton.appendChild(icon(doc, 'mic', 16));
      micButton.addEventListener('click', () => { void api.recordings.start(item.id, draft.feedback); });
      voicePanel = voice.mountVoicePanel(doc, feedbackHost, () => api.recordings.end(draft.feedback));
    }
    errorLine = make(doc, 'p', 'nq-feedback-error', feedbackHost);
    errorLine.setAttribute('role', 'alert');
    const foot = make(doc, 'div', 'next-question-actions nq-footer', feedbackHost);
    const cancel = make(doc, 'button', 'next-question-skip nq-feedback-cancel', foot, 'Cancel');
    cancel.type = 'button';
    cancel.addEventListener('click', cancelFeedback);
    sendFeedback = make(doc, 'button', 'next-question-send nq-primary nq-feedback-send', foot, 'Send feedback');
    sendFeedback.type = 'button';
    sendFeedback.addEventListener('click', () => {
      const feedback = draft.feedback;
      if (!feedback) return;
      if (feedback.phase === 'recording') { void sendSpoken(feedback); return; }
      if (voice.live(feedback)) return;
      const prepared = model.feedbackAnswer(item.shown, feedback);
      if (prepared) void api.send(item, false, prepared);
    });
  }

  function paintFeedback() {
    const feedback = draft.feedback;
    feedbackHost.hidden = !feedback;
    if (!feedback) return;
    paintChoice();
    const recording = voice.live(feedback);
    if (feedbackBox.value !== feedback.text) feedbackBox.value = feedback.text;
    feedbackBox.parentElement.hidden = recording;
    voicePanel?.paint(feedback);
    errorLine.hidden = !feedback.error;
    errorLine.textContent = feedback.error || '';
    sendFeedback.dataset.paintDisabled = String(feedback.phase === 'recording' ? false : recording || !feedback.text.trim());
    if (focusNext) { focusNext = false; feedbackBox.focus?.(); }
  }

  return {
    mountFeedback,
    openFeedback: startFeedback,
    paint() { paintReview(); paintFeedback(); },
  };
}

module.exports = { mountReview, mountFeedbackChoice };
