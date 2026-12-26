'use strict';

// Videos in chat (contract 2): the still, the player made on the first tap and
// its states. The browser's own <video controls> plays the film straight from
// the Web host route; no film data is fetched before a tap. One film plays at a
// time, and a film whose chat is gone or hidden stops.
const VIDEO_ID = /^vid-[0-9a-f]{32}$/;
const SHA256 = /^[0-9a-f]{64}$/;
const MEDIA_ERR_DECODE = 3;
const MEDIA_ERR_SRC_NOT_SUPPORTED = 4;
const STATUS_TEXT = {
  loading: 'Loading video',
  unavailable: 'Not available right now',
  gone: 'No longer stored',
  unsupported: 'This browser cannot play this video. Save it to watch it.',
};

function videoRoute(id) { return `/api/chat/video/${id}`; }

// One instance per renderer. Stills are scoped to mounted nodes like chat pictures.
function createChatVideos({ fetchBlob, fetchImpl = (...args) => globalThis.fetch(...args) } = {}) {
  const bound = new WeakSet();
  const players = new Set();
  const gone = new Set();
  let observer;

  function setState(card, state) {
    if (state) card.dataset.videoState = state; else delete card.dataset.videoState;
    const status = card.querySelector('.slot-chat-video-status');
    if (status) status.textContent = STATUS_TEXT[state] || '';
  }

  function dropPlayer(card) {
    const video = card.querySelector('video.slot-chat-video-player');
    if (video) {
      video.pause();
      video.removeAttribute('src');
      video.load();
      video.remove();
    }
    card.removeAttribute('data-video-live');
    players.delete(card);
  }

  function markGone(card) {
    dropPlayer(card);
    setState(card, 'gone');
    card.querySelector('.slot-chat-video-play')?.remove();
    card.querySelector('.slot-chat-video-save')?.remove();
  }

  // A failed film says why: the route's answer separates a missing store from a
  // browser that cannot decode the film (HEVC in some browsers).
  async function explain(card, video) {
    const current = () => card.querySelector('video.slot-chat-video-player') === video;
    if (!current()) return;
    const id = card.dataset.videoId;
    const code = video.error?.code;
    let status = 0;
    try {
      status = (await fetchImpl(videoRoute(id), { method: 'HEAD', credentials: 'same-origin', cache: 'no-store' })).status;
    } catch {}
    if (!card.isConnected || !current()) return;
    if (status === 410) { gone.add(id); markGone(card); return; }
    dropPlayer(card);
    const decodable = status >= 200 && status < 300 && (code === MEDIA_ERR_DECODE || code === MEDIA_ERR_SRC_NOT_SUPPORTED);
    setState(card, decodable ? 'unsupported' : 'unavailable');
  }

  // Across every chat on the page, panes and threads alike.
  function pauseOthers(card) {
    for (const other of card.ownerDocument.querySelectorAll('video.slot-chat-video-player')) {
      if (!card.contains(other)) other.pause();
    }
  }

  function prune() {
    for (const card of players) {
      const video = card.querySelector('video.slot-chat-video-player');
      if (!card.isConnected) dropPlayer(card);
      else if (video && !video.paused && !card.getClientRects().length) video.pause();
    }
    if (!players.size && observer) { observer.disconnect(); observer = undefined; }
  }

  function watch(doc) {
    if (!observer && doc.defaultView?.MutationObserver) {
      observer = new doc.defaultView.MutationObserver(prune);
      observer.observe(doc.body, { childList: true, subtree: true, attributes: true, attributeFilter: ['hidden'] });
    }
  }

  function play(card) {
    const id = card.dataset.videoId;
    if (!VIDEO_ID.test(id || '') || card.dataset.videoState === 'gone' || card.dataset.videoState === 'unsupported') return;
    let video = card.querySelector('video.slot-chat-video-player');
    if (!video) {
      const doc = card.ownerDocument;
      video = doc.createElement('video');
      video.className = 'slot-chat-video-player';
      video.setAttribute('controls', '');
      video.setAttribute('preload', 'none');
      video.setAttribute('playsinline', '');
      const still = card.querySelector('.slot-chat-video-still');
      if (still?.getAttribute('src')) video.setAttribute('poster', still.getAttribute('src'));
      video.addEventListener('play', () => pauseOthers(card));
      video.addEventListener('playing', () => setState(card, ''));
      video.addEventListener('error', () => void explain(card, video));
      // Sound without picture means the browser cannot decode the film.
      video.addEventListener('loadedmetadata', () => {
        if (video.videoWidth === 0 && Number(card.dataset.videoWidth) > 0) {
          dropPlayer(card);
          setState(card, 'unsupported');
        }
      });
      video.setAttribute('src', videoRoute(id));
      card.querySelector('.slot-chat-video-frame')?.append(video);
      card.setAttribute('data-video-live', '');
      players.add(card);
      watch(doc);
    }
    setState(card, 'loading');
    pauseOthers(card);
    void video.play()?.catch(() => {});
  }

  async function loadStill(card, img) {
    const key = img.dataset.stillKey || '';
    img.removeAttribute('data-needs-blob');
    try {
      if (!SHA256.test(key) || typeof fetchBlob !== 'function') throw new Error('still_invalid');
      const response = await fetchBlob(key);
      if (!response?.ok || typeof response.content_b64 !== 'string' || !response.content_b64) throw new Error('still_failed');
      if (!img.isConnected) return;
      img.src = `data:image/jpeg;base64,${response.content_b64}`;
      const video = card.querySelector('video.slot-chat-video-player');
      if (video && !video.hasAttribute('poster')) video.setAttribute('poster', img.src);
    } catch {
      if (img.isConnected) card.classList.add('is-still-missing');
    }
  }

  function hydrate(root) {
    if (!root) return;
    for (const card of root.querySelectorAll('.slot-chat-video')) {
      if (bound.has(card)) continue;
      bound.add(card);
      if (gone.has(card.dataset.videoId)) markGone(card);
      const img = card.querySelector('.slot-chat-video-still[data-needs-blob="1"]');
      if (img) void loadStill(card, img);
      card.querySelector('.slot-chat-video-play')?.addEventListener('click', () => play(card));
    }
  }

  return { hydrate, play, prune };
}

module.exports = { createChatVideos, videoRoute };
