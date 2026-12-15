'use strict';

const { icon, make } = require('./question_blocks');
const model = require('./question_card_model');
const { durationLabel } = require('./composer');

const VOICE_SAMPLE_MS = 70;
const VOICE_VISIBLE_BARS = 110;

// A design review on its card: the screens on the card, the design opened beside it, a newer-revision
// line, and feedback typed or spoken. Approving and sending feedback are answers like any other.
// Spoken feedback is drawn with the chat composer's recording panel and sent as said, without
// showing the words first (operator, 2026-12-15).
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
  // draft.feedback: { text, phase: idle | starting | recording | sending, error, levels, durationMs }
  let feedbackBox = null;
  let micButton = null;
  let panel = null;
  let panelTime = null;
  let panelBars = null;
  let sendFeedback = null;
  let errorLine = null;
  let feedbackHost = null;
  let focusNext = false;

  const live = feedback => feedback.phase === 'starting' || feedback.phase === 'recording' || feedback.phase === 'sending';

  function startFeedback() {
    draft.feedback = { text: '', phase: 'idle', error: '', levels: [], durationMs: 0 };
    draft.feedbackSeq += 1;
    focusNext = true;
    api.syncForms(item.id);
  }

  function stopTicks(feedback) {
    if (feedback?.tick != null) api.doc.defaultView?.clearInterval(feedback.tick);
    if (feedback) feedback.tick = null;
  }

  // Throws the recording away; the box comes back with what was typed.
  async function dropRecording(feedback, error = '') {
    draft.feedbackSeq += 1;
    stopTicks(feedback);
    feedback.phase = 'idle';
    feedback.error = error;
    api.releaseDictation(item.id);
    api.syncForms(item.id);
    await api.dictation()?.cancel();
  }

  async function cancelFeedback() {
    const feedback = draft.feedback;
    draft.feedbackSeq += 1;
    stopTicks(feedback);
    draft.feedback = null;
    api.releaseDictation(item.id);
    api.syncForms(item.id);
    await api.dictation()?.cancel();
  }

  async function startRecording() {
    const feedback = draft.feedback;
    const dictation = api.dictation();
    if (!feedback || !dictation || live(feedback)) return;
    const seq = ++draft.feedbackSeq;
    feedback.error = '';
    feedback.levels = [];
    feedback.durationMs = 0;
    feedback.phase = 'starting';
    // Leaving the question stops the recording and keeps the typed text.
    api.claimDictation(item.id, () => { if (draft.feedback === feedback && live(feedback)) void dropRecording(feedback); });
    api.syncForms(item.id);
    try {
      await dictation.start();
      if (seq !== draft.feedbackSeq || draft.feedback !== feedback) return;
      feedback.phase = 'recording';
      const win = api.doc.defaultView;
      feedback.tick = win?.setInterval(() => {
        if (draft.feedback !== feedback || feedback.phase !== 'recording') { stopTicks(feedback); return; }
        const reading = dictation.poll?.() || {};
        const level = Number(reading.level);
        feedback.levels.push(Number.isFinite(level) ? Math.max(0, Math.min(1, level)) : 0);
        if (feedback.levels.length > VOICE_VISIBLE_BARS) feedback.levels.shift();
        feedback.durationMs = Math.max(0, Number(reading.durationMs) || 0);
        paintPanel();
      }, VOICE_SAMPLE_MS);
    } catch (error) {
      if (seq !== draft.feedbackSeq || draft.feedback !== feedback) return;
      feedback.phase = 'idle';
      feedback.error = error?.message || 'The microphone could not be started.';
      api.releaseDictation(item.id);
    }
    api.syncForms(item.id);
  }

  // Send feedback while recording: stop, turn it into text, and answer with the typed text and the words.
  async function sendSpoken(feedback) {
    const dictation = api.dictation();
    const seq = draft.feedbackSeq;
    stopTicks(feedback);
    feedback.phase = 'sending';
    api.syncForms(item.id);
    let words = '';
    try {
      words = await dictation.stop();
    } catch (error) {
      if (seq === draft.feedbackSeq && draft.feedback === feedback) await dropRecording(feedback, error?.message || 'The recording could not be turned into text.');
      return;
    }
    if (seq !== draft.feedbackSeq || draft.feedback !== feedback) return;
    if (!words) { await dropRecording(feedback, 'Nothing was heard.'); return; }
    feedback.phase = 'idle';
    api.releaseDictation(item.id);
    feedback.text = [feedback.text.trim(), words].filter(Boolean).join('\n');
    const prepared = model.feedbackAnswer(feedback.text);
    if (prepared) await api.send(item, false, prepared);
    else api.syncForms(item.id);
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
      micButton.setAttribute('aria-label', 'Speak');
      micButton.appendChild(icon(doc, 'mic', 16));
      micButton.addEventListener('click', () => { void startRecording(); });
      // The chat composer's recording panel: cancel, the dot, the time and the sound as bars.
      panel = make(doc, 'div', 'next-voice-panel nq-voice-panel', feedbackHost);
      panel.hidden = true;
      panel.setAttribute('aria-live', 'off');
      make(doc, 'span', 'next-voice-sr-only', panel, 'Recording');
      const cancel = make(doc, 'button', 'next-voice-cancel', panel, '×');
      cancel.type = 'button';
      cancel.setAttribute('aria-label', 'Cancel recording');
      cancel.addEventListener('click', () => { if (draft.feedback) void dropRecording(draft.feedback); });
      make(doc, 'span', 'next-voice-recording-dot', panel).setAttribute('aria-hidden', 'true');
      panelTime = make(doc, 'span', 'next-voice-time', panel, '0:00');
      panelTime.setAttribute('role', 'timer');
      panelBars = make(doc, 'div', 'next-voice-bars', panel);
      panelBars.setAttribute('aria-hidden', 'true');
    }
    errorLine = make(doc, 'p', 'nq-feedback-error', feedbackHost);
    errorLine.setAttribute('role', 'alert');
    const foot = make(doc, 'div', 'next-question-actions nq-footer', feedbackHost);
    const cancel = make(doc, 'button', 'next-question-skip nq-feedback-cancel', foot, 'Cancel');
    cancel.type = 'button';
    cancel.addEventListener('click', () => { void cancelFeedback(); });
    sendFeedback = make(doc, 'button', 'next-question-send nq-primary nq-feedback-send', foot, 'Send feedback');
    sendFeedback.type = 'button';
    sendFeedback.addEventListener('click', () => {
      const feedback = draft.feedback;
      if (!feedback) return;
      if (feedback.phase === 'recording') { void sendSpoken(feedback); return; }
      if (live(feedback)) return;
      const prepared = model.feedbackAnswer(feedback.text);
      if (prepared) void api.send(item, false, prepared);
    });
  }

  let shownBars = null;
  function paintPanel() {
    const feedback = draft.feedback;
    if (!panel || !feedback) return;
    panelTime.textContent = durationLabel(feedback.durationMs / 1000);
    if (shownBars === feedback.levels && panelBars.children.length === feedback.levels.length) return;
    shownBars = feedback.levels;
    panelBars.replaceChildren(...feedback.levels.map((level, index, all) => {
      const bar = doc.createElement('span');
      bar.className = 'next-voice-bar';
      bar.style.height = `${Math.max(1, Math.round(level * 26))}px`;
      bar.style.opacity = String(0.2 + 0.8 * (index + 1) / all.length);
      return bar;
    }));
  }

  function paintFeedback() {
    const feedback = draft.feedback;
    feedbackHost.hidden = !feedback;
    if (!feedback) return;
    const recording = live(feedback);
    if (feedbackBox.value !== feedback.text) feedbackBox.value = feedback.text;
    feedbackBox.parentElement.hidden = recording;
    if (panel) { panel.hidden = !recording; panel.classList.toggle('is-sending', feedback.phase === 'sending'); paintPanel(); }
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

module.exports = { mountReview };
