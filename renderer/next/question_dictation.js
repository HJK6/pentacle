'use strict';

const { createBrowserRecorder, uploadVoiceBlob } = require('../web_voice');
const { claimCapture, HIDDEN_START, releaseCaptureOwner } = require('./composer');

// Speech to text for the question boxes. It records with the browser recorder and the saved
// microphone preference, uploads and transcribes the recording, and hands back the words to send. It never
// delivers anything to a chat and never answers a question.
function createDictation({ env, cc, recorderOptions, upload = uploadVoiceBlob }) {
  function supported() {
    return !!env?.isSecureContext && typeof env?.navigator?.mediaDevices?.getUserMedia === 'function';
  }

  return { supported, take: onLost => createTake({ env, cc, upload, capture: createBrowserRecorder(env, recorderOptions), onLost }) };
}

// One recording with a recorder to itself, so whatever ends late closes only its own. It owns the page's
// microphone until its device is closed. `onLost`: another recorder on the page took the microphone.
function createTake({ env, cc, upload, capture, onLost }) {
  let closed = null, hidden = false;
  const owner = { stopForHandoff: () => { onLost(); return closed; } };
  // The composers' rule: nothing records unseen, or once it was cancelled.
  const allowed = () => !closed && !(hidden ||= !!env.document?.hidden);

  async function start() {
    try {
      if (!await claimCapture(owner)) { onLost(); return; }
      if (!allowed()) throw new Error('Recording is no longer allowed.');
      await capture.start(allowed);
    } catch (error) {
      releaseCaptureOwner(owner);
      throw hidden ? new Error(HIDDEN_START) : error;
    }
  }

  // Ends the recording and returns what was said ('' when nothing was recognised).
  async function stop() {
    const { blob } = await capture.stop();
    releaseCaptureOwner(owner);
    if (closed) return '';
    const uploaded = await upload(cc, blob);
    if (closed) return '';
    if (!uploaded?.ok || !uploaded.blob_sha) throw new Error('The recording could not be uploaded.');
    const result = await cc.chatTranscribeBlob({ request_id: `feedback-${uploaded.blob_sha.slice(0, 8)}-${Date.now()}`, blob_sha: uploaded.blob_sha, mime: blob.type });
    if (!result || result.ok === false) throw new Error('The recording could not be transcribed.');
    return String(result.text || '').trim();
  }

  function cancel() {
    closed ??= capture.discard().catch(() => { /* nothing left to stop */ }).then(() => releaseCaptureOwner(owner));
    return closed;
  }

  // `poll`: the current sound level and length. `recheck` asks a start whose audio still waits.
  return { start, stop, cancel, poll: capture.poll, recheck: capture.recheck };
}

module.exports = { createDictation };
