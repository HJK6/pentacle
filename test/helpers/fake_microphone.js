'use strict';

const { createDictation } = require('../../renderer/next/question_dictation');

// Synthetic media for createBrowserRecorder. `media.open` and `media.resume` hold the microphone's
// opening and the start of its audio until they are resolved, `media.upload` the upload of a recording. A track is `open` from the moment it was given.
const deferred = () => { let resolve, reject; const promise = new Promise((done, fail) => { resolve = done; reject = fail; }); return { promise, resolve, reject }; };

function fakeMicrophone() {
  const opened = [], resumes = [], recorders = [], media = { open: null, resume: null, upload: null };
  const env = {
    isSecureContext: true, performance: { now: () => 1000 },
    navigator: { mediaDevices: { async getUserMedia() {
      const track = { stopped: false, open: false, stop() { this.stopped = true; this.open = false; }, addEventListener() {}, removeEventListener() {} };
      opened.push(track);
      if (media.open) await media.open.promise;
      track.open = true;
      return { getTracks: () => [track] };
    } } },
    AudioContext: class {
      async resume() { resumes.push(this); if (media.resume) await media.resume.promise; }
      async close() {}
      createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
      createAnalyser() { return { getFloatTimeDomainData() {}, disconnect() {} }; }
    },
    MediaRecorder: class {
      static isTypeSupported() { return true; }
      start() { this.state = 'recording'; recorders.push(this); }
      stop() { this.state = 'inactive'; this.ondataavailable({ data: new Blob(['audio']) }); this.onstop(); }
    },
  };
  return { env, media, opened, resumes, recorders };
}

// The question boxes' own dictation on a synthetic microphone. `say` and `lose` end the transcription that has
// waited longest; `watch(document)` gives it the page and counts who listens for a hidden one.
function fakeDictation() {
  const microphone = fakeMicrophone(), waiting = [];
  let page = null, listeners = 0, uploads = 0;
  const env = Object.defineProperty({ ...microphone.env }, 'document', { get: () => page });
  const dictation = createDictation({ env,
    upload: async () => { uploads += 1; if (microphone.media.upload) await microphone.media.upload.promise; return { ok: true, blob_sha: 'a'.repeat(64) }; },
    cc: { chatTranscribeBlob: () => { const words = deferred(); waiting.push(words); return words.promise; } } });
  Object.defineProperty(dictation, 'recording', { get: () => microphone.recorders.some(recorder => recorder.state === 'recording') });
  return Object.assign(dictation, { microphone,
    say: text => waiting.shift().resolve({ ok: true, text }),
    lose: () => waiting.shift().resolve({ ok: false }),
    transcribing: () => waiting.length,
    listeners: () => listeners,
    uploads: () => uploads,
    watch(document) {
      page = document; setHidden(document, false);
      for (const [name, step] of [['addEventListener', 1], ['removeEventListener', -1]]) {
        const original = document[name].bind(document);
        document[name] = (type, ...rest) => { if (type === 'visibilitychange') listeners += step; return original(type, ...rest); };
      }
    } });
}

// The page's clock by hand: `pass(ms)` moves the time and lets the page's repeated timers run once.
function handClock(t, window) {
  const timers = new Map();
  let now = Date.now(), last = 0;
  t.mock.method(Date, 'now', () => now);
  window.setInterval = run => { timers.set(last += 1, run); return last; };
  window.clearInterval = id => { timers.delete(id); };
  return { timers, pass(ms) { now += ms; for (const run of [...timers.values()]) run(); } };
}

function setHidden(document, hidden) {
  Object.defineProperty(document, 'hidden', { configurable: true, value: hidden });
  document.dispatchEvent(new document.defaultView.Event('visibilitychange'));
}

module.exports = { deferred, fakeDictation, fakeMicrophone, handClock, setHidden };
