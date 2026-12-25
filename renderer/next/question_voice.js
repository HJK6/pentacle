'use strict';

const { make } = require('./question_blocks');
const { durationLabel } = require('./composer');

const VOICE_SAMPLE_MS = 70;
const VOICE_VISIBLE_BARS = 110;
const UNSEEN_MS = 1800; // with the next look a microphone nobody sees is closed within two seconds

// A recording made in a question's box (review feedback, a report's reason or comment). It is drawn with
// the chat composer's recording panel and sent as said, without showing the words first (operator,
// 2026-12-15). `rec` is the box's own state: { phase: idle | starting | recording | sending, error,
// levels, durationMs, seq }, and `take` until its words are there. A redraw keeps `rec`, a box opened again has
// another one. Words go to `rec.text` or `rec.add(words)`; `rec.paint` draws a box that is in no form.

const live = rec => !!rec && (rec.phase === 'starting' || rec.phase === 'recording' || rec.phase === 'sending');
const joinWords = (typed, said) => [typed.trim(), said].filter(Boolean).join('\n');

function createQuestionRecordings({ doc, dictation, repaint }) {
  const running = new Set();

  function paint(rec) {
    repaint(rec.questionId);
    rec.paint?.();
  }

  function unwatch(rec) {
    doc.defaultView.clearInterval(rec.tick);
    if (rec.tick != null) doc.removeEventListener('visibilitychange', rec.pageChanged);
    rec.tick = null;
  }

  // The one way out; the box comes back with what was typed and the error, if any. The take goes first, so
  // whatever is still awaited finds that it is no longer the box's own.
  function end(rec, error = '') {
    const take = rec?.take;
    if (!take) return;
    rec.take = null;
    running.delete(rec);
    unwatch(rec);
    rec.phase = 'idle';
    rec.error = error;
    void take.cancel();
    paint(rec);
  }

  async function start(questionId, rec) {
    if (!rec || rec.take) return;
    const take = rec.take = dictation().take(() => { if (rec.take === take) end(rec); });
    Object.assign(rec, { questionId, phase: 'starting', error: '', levels: [], samples: 0, durationMs: 0, seq: (rec.seq || 0) + 1, seenAt: Date.now(), sent: false });
    running.add(rec);
    rec.pageChanged = () => {
      if (rec.phase === 'starting') take.recheck?.();
      else if (doc.hidden) void keepWords(rec);
    };
    doc.addEventListener('visibilitychange', rec.pageChanged);
    rec.tick = doc.defaultView.setInterval(() => sample(rec), VOICE_SAMPLE_MS);
    paint(rec);
    try {
      await take.start();
      if (rec.take !== take) return;
      rec.phase = 'recording';
      paint(rec);
    } catch (error) {
      if (rec.take === take) end(rec, error?.message || 'The microphone could not be started.');
    }
  }

  function sample(rec) {
    const now = Date.now();
    if (rec.phase === 'recording') {
      const reading = rec.take.poll?.() || {};
      const level = Number(reading.level);
      rec.levels.push(Number.isFinite(level) ? Math.max(0, Math.min(1, level)) : 0);
      if (rec.levels.length > VOICE_VISIBLE_BARS) rec.levels.shift();
      rec.samples += 1;
      rec.durationMs = Math.max(0, Number(reading.durationMs) || 0);
    }
    rec.panel?.paint(rec);
    if (rec.seenAt < now) paint(rec); // that panel is gone or hidden: does another one show the box?
    if (now - rec.seenAt > UNSEEN_MS) end(rec);
  }

  // Stops the recording and turns it into words. Null when it failed, nothing was heard or the box moved
  // on; the box then shows the error and nothing is sent.
  async function finish(rec) {
    const { take } = rec;
    unwatch(rec);
    rec.phase = 'sending';
    paint(rec);
    let words = '', failure = 'Nothing was heard.';
    try {
      words = await take.stop();
    } catch (error) {
      failure = error?.message || 'The recording could not be turned into text.';
    }
    if (rec.take !== take) return null;
    end(rec, words ? '' : failure);
    return words || null;
  }

  // The page was hidden: the words wait behind the typed text, for the person to send.
  async function keepWords(rec) {
    const words = await finish(rec);
    if (!words) return;
    if (rec.add) rec.add(words); else rec.text = joinWords(rec.text, words);
    paint(rec);
  }

  // Leaving a question ends its recording; without an id, any.
  function leave(questionId) {
    for (const rec of [...running]) if (!questionId || rec.questionId === questionId) end(rec);
  }

  return { start, finish, end, leave };
}

// The chat composer's recording panel: cancel, the dot, the time and the sound as bars.
function mountVoicePanel(doc, parent, onCancel) {
  const panel = make(doc, 'div', 'next-voice-panel nq-voice-panel', parent);
  panel.hidden = true;
  panel.setAttribute('aria-live', 'off');
  make(doc, 'span', 'next-voice-sr-only', panel, 'Recording');
  const cancel = make(doc, 'button', 'next-voice-cancel', panel, '×');
  cancel.type = 'button';
  cancel.setAttribute('aria-label', 'Cancel recording');
  cancel.addEventListener('click', onCancel);
  make(doc, 'span', 'next-voice-recording-dot', panel).setAttribute('aria-hidden', 'true');
  const time = make(doc, 'span', 'next-voice-time', panel, '0:00');
  time.setAttribute('role', 'timer');
  const bars = make(doc, 'div', 'next-voice-bars', panel);
  bars.setAttribute('aria-hidden', 'true');
  // Redrawn per sample: once the bars fill the strip the list keeps its length, so its length says nothing.
  let shown = null;
  // In the page, and neither an attribute nor a style around it hides it.
  const seen = () => panel.isConnected && !panel.closest('[hidden]') && panel.checkVisibility?.({ visibilityProperty: true }) !== false;
  const ui = {
    panel,
    paint(rec) {
      panel.hidden = !live(rec);
      if (!rec) return;
      if (live(rec) && seen()) { rec.seenAt = Date.now(); rec.panel = ui; }
      panel.classList.toggle('is-sending', rec.phase === 'sending');
      time.textContent = durationLabel(rec.durationMs / 1000);
      const at = `${rec.seq}:${rec.samples}:${rec.levels.length}`;
      if (shown === at) return;
      shown = at;
      bars.replaceChildren(...rec.levels.map((level, index, all) => {
        const bar = doc.createElement('span');
        bar.className = 'next-voice-bar';
        bar.style.height = `${Math.max(1, Math.round(level * 26))}px`;
        bar.style.opacity = String(0.2 + 0.8 * (index + 1) / all.length);
        return bar;
      }));
    },
  };
  return ui;
}

module.exports = { createQuestionRecordings, joinWords, live, mountVoicePanel };
