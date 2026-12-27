'use strict';

// A page keeps its own DOM and drafts. A different viewer starts at the root,
// without inheriting this page's URL, opener, queued actions or thread state.
function coverPage(doc) {
  const lock = doc.createElement('dialog');
  const link = doc.createElement('a');
  link.href = '/';
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  link.textContent = 'Open a new page';
  const style = doc.createElement('style');
  style.textContent = 'body > :not(.web-page-lock), body dialog:not(.web-page-lock) { display:none !important }';
  lock.className = 'web-page-lock';
  lock.style.cssText = 'padding:32px;text-align:center';
  link.style.color = 'inherit';
  lock.append(style, 'This page is waiting for its original login. ', link);
  // A hidden modal still makes the rest of the document inert. Put the
  // lock above it so the new-page link works even over an open picture.
  lock.addEventListener('cancel', event => event.preventDefault());
  doc.body.append(lock);
  if (lock.showModal) lock.showModal();
  else lock.setAttribute('open', '');
  return () => { lock.close?.(); lock.remove(); };
}

// A WebSocket remembers its upgrade identity. Only another authenticated
// upgrade can tell us who is at the browser now. A check has no RPC bridge.
function createPageViewer(env, url, release, disconnect, reconnect) {
  const doc = env.document;
  let owner, probe, timeout, scheduled = false, connected = false;
  let recheck = false;
  let uncover = coverPage(doc);

  function cancel() {
    clearTimeout(timeout);
    const old = probe;
    probe = null;
    old?.close();
  }
  function cover() {
    cancel();
    uncover ??= coverPage(doc);
  }
  function verified() {
    if (doc.hidden) return cover();
    uncover?.();
    uncover = null;
    release();
  }

  // Batch simultaneous submissions. A later submission or focus must
  // invalidate any earlier proof, including one still in transit.
  function check() {
    // A reconnect already in progress may predate this send or focus.
    if (!connected) { recheck = true; return; }
    if (doc.hidden) return cover();
    cancel();
    if (scheduled) return;
    scheduled = true;
    queueMicrotask(() => {
      scheduled = false;
      if (!connected || doc.hidden) return;
      const current = probe = new WebSocket(url, 'pentacle-check-v1');
      function failed() {
        if (probe === current) disconnect();
      }
      timeout = setTimeout(failed, 5000);
      current.addEventListener('error', failed);
      current.addEventListener('close', failed);
      current.addEventListener('message', event => {
        if (probe !== current) return;
        let tag;
        try { tag = JSON.parse(event.data)?.pageViewer; } catch {}
        if (tag !== owner) return disconnect();
        cancel();
        verified();
      });
    });
  }
  function resume() {
    if (doc.hidden) cover();
    else if (connected) check();
    else { recheck = true; reconnect(); }
  }
  doc.addEventListener('visibilitychange', resume);
  env.addEventListener('focus', resume);

  return {
    accept(tag) {
      if (typeof tag !== 'string' || !/^[a-f0-9-]{36}$/.test(tag)) return disconnect();
      owner ??= tag;
      if (tag !== owner) return disconnect();
      connected = true;
      if (recheck) { recheck = false; check(); }
      else verified();
    },
    get held() { return !connected || scheduled || !!(probe || uncover); },
    check,
    lost() { connected = false; cover(); },
    dispose() {
      connected = false;
      cancel();
      env.removeEventListener('focus', resume);
      doc.removeEventListener('visibilitychange', resume);
    },
  };
}

module.exports = { createPageViewer };
