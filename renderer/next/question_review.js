'use strict';

const { icon, make } = require('./question_blocks');
const model = require('./question_card_model');

// A design review on its card: the screens on the card, the design opened beside it, a newer-revision
// line, and feedback typed or spoken. Approving and sending feedback are answers like any other.
function mountReview(api, form, item, card, current) {
  const { doc } = api;
  const draft = current.draft;
  const design = card.design;
  const screens = design.screens;
  const board = { project_id: design.project_id, design_id: design.design_id };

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

  const isStale = () => (current.designCurrent !== undefined ? current.designCurrent : design.current) === false;
  const at = () => Math.max(0, Math.min(screens.length - 1, draft.screen | 0));

  function go(index) {
    draft.screen = (index + screens.length) % screens.length;
    api.designStep(item, board, screens[draft.screen].view_id, isStale());
    api.syncForms(item.id);
  }

  shot.addEventListener('click', async () => {
    // The flag on the card can be missing or old: read it again from the daemon at the click.
    await api.refreshDesignCurrent(item);
    api.syncForms(item.id);
    api.designOpen(item, board, isStale() ? undefined : screens[at()].view_id);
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
    stale.textContent = old ? `A newer version has been published. These pictures are ${design.label}.` : '';
    chip.replaceChildren(icon(doc, 'expand', 12), old ? 'Open the newer version' : 'Open in Design');
    shot.setAttribute('aria-label', old ? 'Open the newer version' : 'Open in Design');
    where.replaceChildren();
    make(doc, 'b', '', where, screens[index].title);
    where.append(` · ${index + 1} / ${screens.length}`);
    thumbs.forEach((thumb, i) => thumb.classList.toggle('on', i === index));
  }

  // ---- feedback
  let feedbackBox = null;
  let micButton = null;
  let listening = null;
  let sendFeedback = null;
  let errorLine = null;
  let feedbackHost = null;
  let focusNext = false;

  function startFeedback() {
    draft.feedback = { text: '', listening: false, error: '' };
    draft.feedbackSeq += 1;
    focusNext = true;
    api.syncForms(item.id);
  }

  async function cancelFeedback() {
    draft.feedbackSeq += 1;
    draft.feedback = null;
    api.syncForms(item.id);
    await api.dictation()?.cancel();
  }

  async function toggleMic() {
    const feedback = draft.feedback;
    const dictation = api.dictation();
    if (!feedback || !dictation) return;
    const seq = draft.feedbackSeq;
    if (!feedback.listening) {
      feedback.error = '';
      try {
        await dictation.start();
        if (seq !== draft.feedbackSeq || draft.feedback !== feedback) { await dictation.cancel(); return; }
        feedback.listening = true;
      } catch (error) {
        feedback.error = error?.message || 'The microphone could not be started.';
      }
      api.syncForms(item.id);
      return;
    }
    feedback.listening = false;
    api.syncForms(item.id);
    try {
      const words = await dictation.stop();
      if (seq !== draft.feedbackSeq || draft.feedback !== feedback) return;
      if (words) feedback.text = [feedback.text.trimEnd(), words].filter(Boolean).join(' ');
    } catch (error) {
      if (seq === draft.feedbackSeq && draft.feedback === feedback) feedback.error = error?.message || 'The recording could not be turned into text.';
    }
    api.syncForms(item.id);
  }

  function mountFeedback(parent) {
    feedbackHost = make(doc, 'div', 'nq-feedback', parent);
    feedbackHost.hidden = true;
    make(doc, 'span', 'nq-label', feedbackHost, 'Your feedback');
    const box = make(doc, 'div', 'nq-fb', feedbackHost);
    feedbackBox = make(doc, 'textarea', 'next-question-own nq-feedback-text', box);
    feedbackBox.rows = 3;
    feedbackBox.placeholder = 'Say or type what to change';
    feedbackBox.setAttribute('aria-label', 'Your feedback');
    feedbackBox.addEventListener('input', () => { if (draft.feedback) { draft.feedback.text = feedbackBox.value; api.syncForms(item.id); } });
    if (api.dictation()?.supported()) {
      micButton = make(doc, 'button', 'nq-mic', box);
      micButton.type = 'button';
      micButton.appendChild(icon(doc, 'mic', 16));
      micButton.addEventListener('click', () => { void toggleMic(); });
    }
    listening = make(doc, 'div', 'nq-listening', feedbackHost, 'Listening. Press the mic to stop');
    listening.setAttribute('role', 'status');
    errorLine = make(doc, 'p', 'nq-feedback-error', feedbackHost);
    errorLine.setAttribute('role', 'alert');
    const foot = make(doc, 'div', 'next-question-actions nq-footer', feedbackHost);
    const cancel = make(doc, 'button', 'next-question-skip nq-feedback-cancel', foot, 'Cancel');
    cancel.type = 'button';
    cancel.addEventListener('click', () => { void cancelFeedback(); });
    sendFeedback = make(doc, 'button', 'next-question-send nq-primary nq-feedback-send', foot, 'Send feedback');
    sendFeedback.type = 'button';
    sendFeedback.addEventListener('click', () => {
      const prepared = model.feedbackAnswer(draft.feedback?.text || '');
      if (prepared) void api.send(item, false, prepared);
    });
  }

  function paintFeedback() {
    const feedback = draft.feedback;
    feedbackHost.hidden = !feedback;
    if (!feedback) return;
    if (feedbackBox.value !== feedback.text) feedbackBox.value = feedback.text;
    feedbackHost.classList.toggle('is-listening', !!feedback.listening);
    listening.hidden = !feedback.listening;
    errorLine.hidden = !feedback.error;
    errorLine.textContent = feedback.error || '';
    micButton?.setAttribute('aria-label', feedback.listening ? 'Stop listening' : 'Speak');
    micButton?.setAttribute('aria-pressed', String(!!feedback.listening));
    sendFeedback.dataset.paintDisabled = String(!feedback.text.trim());
    if (focusNext) { focusNext = false; feedbackBox.focus?.(); }
  }

  return {
    mountFeedback,
    openFeedback: startFeedback,
    paint() { paintReview(); paintFeedback(); },
  };
}

module.exports = { mountReview };
