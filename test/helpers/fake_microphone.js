'use strict';

// Synthetic media for createBrowserRecorder. `media.open` and `media.resume` hold the microphone's
// opening and the start of its audio until they are resolved.
const deferred = () => { let resolve; const promise = new Promise(done => { resolve = done; }); return { promise, resolve }; };

function fakeMicrophone() {
  const opened = [], resumes = [], recorders = [], media = { open: null, resume: null };
  const env = {
    isSecureContext: true, performance: { now: () => 1000 },
    navigator: { mediaDevices: { async getUserMedia() {
      const track = { stopped: false, stop() { this.stopped = true; }, addEventListener() {}, removeEventListener() {} };
      opened.push(track);
      if (media.open) await media.open.promise;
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

function setHidden(document, hidden) {
  Object.defineProperty(document, 'hidden', { configurable: true, value: hidden });
  document.dispatchEvent(new document.defaultView.Event('visibilitychange'));
}

module.exports = { deferred, fakeMicrophone, setHidden };
