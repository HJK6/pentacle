'use strict';

const { make } = require('./question_blocks');
const { durationLabel } = require('./composer');

const VOICE_SAMPLE_MS = 70;
const VOICE_VISIBLE_BARS = 110;

// A recording made in a question's box (review feedback, a report's reason or comment). It is drawn with
// the chat composer's recording panel and sent as said, without showing the words first (operator,
// 2026-12-15). `rec` is the box's own state: { phase: idle | starting | recording | sending, error,
// levels, durationMs, seq }; `isCurrent(rec)` says whether the box still holds it.

const live = rec => !!rec && (rec.phase === 'starting' || rec.phase === 'recording' || rec.phase === 'sending');

function stopTicks(api, rec) {
  if (rec?.tick != null) api.doc.defaultView?.clearInterval(rec.tick);
  if (rec) rec.tick = null;
}

// Throws the recording away; the box comes back with what was typed and the error, if any.
async function dropRecording(api, item, rec, error = '') {
  rec.seq = (rec.seq || 0) + 1;
  stopTicks(api, rec);
  rec.phase = 'idle';
  rec.error = error;
  api.releaseDictation(item.id);
  api.syncForms(item.id);
  await api.dictation()?.cancel();
}

async function startRecording(api, item, rec, { isCurrent, onTick }) {
  const dictation = api.dictation();
  if (!rec || !dictation || live(rec)) return;
  const seq = rec.seq = (rec.seq || 0) + 1;
  rec.error = '';
  rec.levels = [];
  rec.samples = 0;
  rec.durationMs = 0;
  rec.phase = 'starting';
  // Leaving the question stops the recording and keeps the typed text.
  api.claimDictation(item.id, () => { if (isCurrent(rec) && live(rec)) void dropRecording(api, item, rec); });
  api.syncForms(item.id);
  try {
    await dictation.start();
    if (seq !== rec.seq || !isCurrent(rec)) return;
    rec.phase = 'recording';
    rec.tick = api.doc.defaultView?.setInterval(() => {
      if (!isCurrent(rec) || rec.phase !== 'recording') { stopTicks(api, rec); return; }
      const reading = dictation.poll?.() || {};
      const level = Number(reading.level);
      rec.levels.push(Number.isFinite(level) ? Math.max(0, Math.min(1, level)) : 0);
      if (rec.levels.length > VOICE_VISIBLE_BARS) rec.levels.shift();
      rec.samples += 1;
      rec.durationMs = Math.max(0, Number(reading.durationMs) || 0);
      onTick?.();
    }, VOICE_SAMPLE_MS);
  } catch (error) {
    if (seq !== rec.seq || !isCurrent(rec)) return;
    rec.phase = 'idle';
    rec.error = error?.message || 'The microphone could not be started.';
    api.releaseDictation(item.id);
  }
  api.syncForms(item.id);
}

// Stops the recording and turns it into words. Null when it failed, nothing was heard or the box moved
// on; the box then shows the error and nothing is sent.
async function finishRecording(api, item, rec, isCurrent) {
  const dictation = api.dictation();
  const seq = rec.seq;
  stopTicks(api, rec);
  rec.phase = 'sending';
  api.syncForms(item.id);
  let words = '';
  try {
    words = await dictation.stop();
  } catch (error) {
    if (seq === rec.seq && isCurrent(rec)) await dropRecording(api, item, rec, error?.message || 'The recording could not be turned into text.');
    return null;
  }
  if (seq !== rec.seq || !isCurrent(rec)) return null;
  if (!words) { await dropRecording(api, item, rec, 'Nothing was heard.'); return null; }
  rec.phase = 'idle';
  api.releaseDictation(item.id);
  return words;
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
  return {
    panel,
    paint(rec) {
      panel.hidden = !live(rec);
      if (!rec) return;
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
}

module.exports = { dropRecording, finishRecording, live, mountVoicePanel, startRecording, stopTicks };
