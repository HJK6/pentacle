'use strict';

// The verified viewer behind the identity gate. `viewerFor` mints one frozen
// viewer per request from the auth's verified login; only a minted viewer can
// pass `isOperator`, so a look-alike object never does.
function createOperatorViewer(operatorLogin) {
  const viewers = new WeakMap();
  const minted = new WeakSet();
  function viewerFor(req, auth) {
    if (!viewers.has(req)) {
      const login = auth?.verifiedLogin?.(req);
      const viewer = login ? Object.freeze({ login }) : null;
      if (viewer) minted.add(viewer);
      viewers.set(req, viewer);
    }
    return viewers.get(req);
  }
  function isOperator(verifiedViewer) {
    return Boolean(operatorLogin && minted.has(verifiedViewer) && verifiedViewer.login === operatorLogin);
  }
  return { viewerFor, isOperator };
}

module.exports = { createOperatorViewer };
