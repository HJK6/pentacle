'use strict';

const { createBrowserRecorder, uploadVoiceBlob } = require('../web_voice');
const { claimCapture, releaseCaptureOwner } = require('./composer');

// Speech to text for the review feedback box. It records with the browser recorder and the saved
// microphone preference, uploads and transcribes the recording, and hands back the words to send. It never
// delivers anything to a chat and never answers a question. One recording runs at a time on the page.
function createDictation({ env, cc, recorderOptions, recorder, claim = claimCapture, release = releaseCaptureOwner, upload = uploadVoiceBlob }) {
  const capture = recorder || createBrowserRecorder(env, recorderOptions);
  let phase = 'idle'; // idle | starting | recording | stopping
  let generation = 0;
  // Another recorder on the page took the microphone: stop, and tell whoever showed this recording.
  const owner = { stopForHandoff: () => { const stopped = cancel(); api.onHandoff?.(); return stopped; } };

  function supported() {
    return !!env?.isSecureContext && typeof env?.navigator?.mediaDevices?.getUserMedia === 'function';
  }

  async function start() {
    if (phase !== 'idle') return;
    if (!supported()) throw new Error('Microphone recording is unavailable in this browser.');
    const mine = ++generation;
    phase = 'starting';
    try {
      await claim(owner);
      if (mine !== generation) { release(owner); return; }
      await capture.start();
      if (mine !== generation) { await capture.discard(); release(owner); return; }
      phase = 'recording';
    } catch (error) {
      if (mine === generation) phase = 'idle';
      release(owner);
      throw error;
    }
  }

  // Ends the recording and returns what was said ('' when nothing was recognised).
  async function stop() {
    if (phase !== 'recording') return '';
    const mine = generation;
    phase = 'stopping';
    try {
      const { blob } = await capture.stop();
      release(owner);
      if (mine !== generation) return '';
      const uploaded = await upload(cc, blob);
      if (mine !== generation) return '';
      if (!uploaded?.ok || !uploaded.blob_sha) throw new Error('The recording could not be uploaded.');
      const result = await cc.chatTranscribeBlob({ request_id: `feedback-${mine}-${Date.now()}`, blob_sha: uploaded.blob_sha, mime: blob.type });
      if (mine !== generation) return '';
      if (!result || result.ok === false) throw new Error('The recording could not be transcribed.');
      return String(result.text || '').trim();
    } finally {
      if (phase === 'stopping' && mine === generation) phase = 'idle';
    }
  }

  async function cancel() {
    generation += 1;
    const was = phase;
    phase = 'idle';
    if (was === 'recording' || was === 'starting') {
      try { await capture.discard(); } catch (_) { /* nothing left to stop */ }
    }
    release(owner);
  }

  // The recorder's current sound level and length, for the recording panel's bars and time.
  function poll() {
    return phase === 'recording' ? capture.poll?.() || {} : {};
  }

  const api = { supported, start, stop, cancel, poll, onHandoff: null, get recording() { return phase === 'recording'; } };
  return api;
}

module.exports = { createDictation };
