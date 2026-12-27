'use strict';

// ── Browser implementation of window.cc / window.HOST ────────────────────────
// Uses the websocket the headless host serves at /cc. Invoke-mode calls return
// promises; send-mode calls return nothing.
//
// Installed SYNCHRONOUSLY, before any renderer script runs, because app.js
// reads window.cc and window.HOST at module scope. Calls made before the socket
// opens wait for the host. A dropped socket rejects in-flight requests.
// On shared hosts, unsent frames wait for the page's original viewer.
//
// A few methods never reach the host — see WEB_LOCAL in main/cc_handlers.js.
// The clipboard is the one that matters: routing it over the socket would read
// the SERVER's clipboard, not the viewer's.

const { createSessionListDecoder } = require('../main/session_list_changes');
const { createPageViewer } = require('./web_page_viewer');
const { createLocalThreadPair } = require('./local_thread_pair');

const RECONNECT_MIN_MS = 250;
const RECONNECT_MAX_MS = 5000;
const THREAD_RPC_TIMEOUT_MS = 12000;
const CHAT_DELIVERY = new Set([
  'chat-stream:send', 'chat-stream:send-receipt', 'chat-stream:queued-send-now',
  'chat-stream:transcribe-blob', 'chat-stream:upload-blob', 'chat-stream:outbound-commit',
  'chat-stream:notification-resolve', 'chat-stream:asset-comments-send-to-chat',
]);

function chatPopoutContextFromSearch(search) {
  // URLSearchParams already percent-decodes the value. Decoding a second time
  // would eat a literal % in a title and can turn a valid context into null.
  const raw = new URLSearchParams(search || '').get('pentacle-chat-popout');
  if (!raw) return null;
  try {
    const context = JSON.parse(raw);
    if (!context?.stream_id || !context?.host || !context?.session_name) return null;
    return {
      stream_id: String(context.stream_id),
      host: String(context.host),
      desktop_host: String(context.desktop_host || context.host),
      session_name: String(context.session_name),
      title: String(context.title || context.session_name),
      assistant_source_stream_id: String(context.assistant_source_stream_id || ''),
      assistant_generation: String(context.assistant_generation || ''),
    };
  } catch (_) {
    return null;
  }
}

function createTransport({ url, page, logger = console, setTimer = setTimeout, clearTimer = clearTimeout,
  appendTimeoutMs = THREAD_RPC_TIMEOUT_MS } = {}) {
  const pending = new Map();
  const queued = [];
  const listeners = new Map();
  let socket = null;
  let nextId = 1;
  let attempt = 0;
  let closed = false;
  let hasOpenedBefore = false;
  let reconnectHandler = null;
  let disconnectHandler = null;
  let epoch = 0;
  let reconnectTimer = null;
  let ready = false;
  const viewer = page && createPageViewer(page, url, opened, disconnect, () => {
    if (reconnectTimer != null) { clearTimeout(reconnectTimer); connect(); }
  });
  const isOpen = () => !closed && ready && socket?.readyState === WebSocket.OPEN;
  const canSend = () => isOpen() && !viewer?.held;

  function disconnect() {
    viewer.lost();
    socket.close();
  }

  function submit(frame) {
    // Recheck delivery, including the media and recovery routes, even if
    // focus never changed. Nothing can overtake a pending check.
    if (viewer && CHAT_DELIVERY.has(frame.method)) {
      queued.push(frame);
      viewer.check();
    } else if (canSend()) socket.send(JSON.stringify(frame));
    else queued.push(frame);
  }

  function flush() {
    while (queued.length && canSend()) {
      socket.send(JSON.stringify(queued.shift()));
    }
  }

  function rejectAllPending(reason) {
    // A frame that never left can still go to its writer. Never replay a
    // request that crossed the wire, even if its answer was lost.
    const waiting = new Set();
    for (let i = queued.length - 1; i >= 0; i--) {
      const { id, method } = queued[i];
      if (id == null) continue;
      if (!closed && viewer && CHAT_DELIVERY.has(method)) waiting.add(id);
      else queued.splice(i, 1);
    }
    for (const [id, entry] of pending) {
      if (waiting.has(id)) continue;
      if (entry.timer != null) clearTimer(entry.timer);
      entry.reject(Object.assign(new Error(reason), { code: 'pentacle_web_host_connection_lost', webEpoch: epoch }));
      pending.delete(id);
    }
  }

  function opened() {
    if (closed || socket.readyState !== WebSocket.OPEN) { viewer?.lost(); return; }
    if (ready) { flush(); return; }
    ready = true;
    attempt = 0;
    flush();
    // A RE-open means the /cc host went away and came back — e.g. the web host
    // process was restarted. The fresh host pushes no snapshot on connect and
    // may already have completed its daemon handshake, so no connected:true
    // frame will arrive on its own; notify the app so it can re-pull state and
    // re-enable the input. The initial snapshot belongs to epoch one.
    // If its upgrade failed, the replacement needs its own snapshot too.
    if ((hasOpenedBefore || (viewer && epoch > 1)) && reconnectHandler) {
      try { reconnectHandler({ epoch }); } catch (e) { logger.warn('[web] reconnect handler threw:', e); }
    }
    hasOpenedBefore = true;
  }

  function connect() {
    if (closed) return;
    reconnectTimer = null;
    const current = viewer ? new WebSocket(url, 'pentacle-page-v1') : new WebSocket(url);
    const decodeSessionList = createSessionListDecoder();
    socket = current;
    epoch += 1;
    let greeting = !!viewer;
    const deadline = viewer && setTimeout(disconnect, 10000);
    current.addEventListener('open', () => {
      if (socket === current && !closed && !greeting) opened();
    });
    current.addEventListener('message', (event) => {
      if (socket !== current || closed || current.readyState !== WebSocket.OPEN) return;
      let message;
      try { message = JSON.parse(event.data); } catch { if (greeting) disconnect(); return; }
      if (greeting) {
        clearTimeout(deadline);
        greeting = false;
        viewer.accept(message?.pageViewer);
        return;
      }
      // A verified socket can receive the base list while the page is
      // hidden. Keep the decoder current without dispatching to the page.
      if (message && message.event === 'chat-stream:frame') {
        const frame = decodeSessionList(message.args?.[0]);
        // A change without its base cannot be repaired; a new socket starts with a complete list.
        if (frame === null) { current.close(); return; }
        message.args = [frame, ...(message.args || []).slice(1)];
      }
      if (!ready) return;
      if (message && message.event) {
        const handler = listeners.get(message.event);
        if (handler) {
          try { handler(...(message.args || [])); } catch (e) { logger.warn(`[web] ${message.event} handler threw:`, e); }
        }
        return;
      }
      const entry = message && pending.get(message.id);
      if (!entry) return;
      pending.delete(message.id);
      if (entry.timer != null) clearTimer(entry.timer);
      if (message.ok) entry.resolve(message.result);
      else entry.reject(Object.assign(new Error(message.error?.message || 'request failed'), { code: message.error?.code }));
    });
    current.addEventListener('close', event => {
      if (socket !== current) return;
      clearTimeout(deadline);
      const wasReady = ready;
      ready = false;
      if (!closed) viewer?.lost();
      if (typeof window !== 'undefined') {
        window.hostedDashboardPolicy = null;
        window.hostedDashboardAuthMode = 'unknown';
        window.dispatchEvent(new window.Event('pentacle:hosted-dashboard-invalidate'));
      }
      rejectAllPending('pentacle web host connection lost');
      try { if (wasReady || !viewer) disconnectHandler?.(event?.code === 4003 ? { epoch, code: 4003 } : { epoch }); }
      catch (e) { logger.warn('[web] disconnect handler threw:', e); }
      if (closed) return;
      const delay = Math.min(RECONNECT_MAX_MS, RECONNECT_MIN_MS * 2 ** attempt++);
      reconnectTimer = setTimeout(connect, delay);
    });
    current.addEventListener('error', () => { try { current.close(); } catch {} });
  }

  connect();

  return {
    get socket() { return socket; },
    get connectionState() { return { epoch, open: isOpen() }; },
    /** invoke-mode: resolves with the handler's return value. */
    call(method, ...args) {
      const id = nextId++;
      return new Promise((resolve, reject) => {
        const thread = method === 'thread-scope:get' || method.startsWith('thread-ledger:') || method.startsWith('thread-pair:');
        if ((method === 'chat-stream:household' || thread)
          && !canSend()) {
          reject(Object.assign(new Error('Household connection is unavailable'), { code: 'disconnected' }));
          return;
        }
        const entry = { resolve, reject, timer: null };
        if (thread) {
          const append = method === 'thread-ledger:append';
          entry.timer = setTimer(() => {
            if (pending.get(id) !== entry) return;
            pending.delete(id);
            const error = append ? new Error('Thread delivery unresolved') : new Error('Thread read timed out');
            reject(Object.assign(error, { code: append ? 'thread_unresolved' : 'thread_read_timeout' }));
          }, method === 'thread-ledger:spawn' ? 35000 : append ? appendTimeoutMs : THREAD_RPC_TIMEOUT_MS);
        }
        pending.set(id, entry);
        submit({ id, method, args });
      });
    },
    /** send-mode: fire-and-forget, returns undefined. */
    fire(method, ...args) {
      submit({ method, args });
      return undefined;
    },
    /** Replaces any previous handler for the event. */
    on(event, handler) { listeners.set(event, handler); },
    /**
     * Register a callback fired on every socket RE-open (not the first
     * connect), so app.js can restore state after a host connection drops.
     */
    onReconnect(handler) { reconnectHandler = handler; },
    onDisconnect(handler) { disconnectHandler = handler; },
    /**
     * Deliver an event to the local listener as if the host had pushed it. The
     * web context menu uses this to fire `assign-slot`/`action` through the
     * listeners registered by app.js.
     */
    emit(event, ...args) {
      const handler = listeners.get(event);
      if (!handler) return;
      try { handler(...args); } catch (e) { logger.warn(`[web] ${event} handler threw:`, e); }
    },
    close() {
      closed = true;
      viewer?.dispose();
      clearTimeout(reconnectTimer);
      rejectAllPending('pentacle web host connection lost');
      try { socket?.close(); } catch {}
    },
  };
}

// The viewer's clipboard, never the host's. Clipboard reads are asynchronous.
function browserClipboard() {
  return {
    async writeText(text) {
      const value = String(text ?? '');
      try {
        if (navigator.clipboard?.writeText) return await navigator.clipboard.writeText(value);
      } catch { /* fall through to the legacy path */ }
      try {
        const el = document.createElement('textarea');
        el.value = value;
        el.setAttribute('readonly', '');
        el.style.cssText = 'position:fixed;opacity:0';
        document.body.appendChild(el);
        el.select();
        document.execCommand('copy');
        document.body.removeChild(el);
      } catch { /* nothing else to try */ }
    },
    async readText() {
      try {
        if (navigator.clipboard?.readText) return await navigator.clipboard.readText();
      } catch { /* permission or focus denied */ }
      return '';
    },
  };
}

// Last position a context menu was requested at, captured in installWebCc so the
// menu can open under the pointer. Defaults keep it usable in tests with no DOM.
const contextMenuPointer = { x: 0, y: 0 };

function showWebToast(message, { document: doc = (typeof document !== 'undefined' ? document : null) } = {}) {
  if (!doc || !doc.body) return false;
  const el = doc.createElement('div');
  el.textContent = message;
  el.setAttribute('role', 'status');
  el.style.cssText = 'position:fixed;left:50%;bottom:24px;transform:translateX(-50%);z-index:2147483647;'
    + 'background:#181b22;color:#e6e6e6;padding:10px 16px;border-radius:8px;box-shadow:0 4px 20px rgba(0,0,0,.4);'
    + 'font:14px system-ui,sans-serif;max-width:80vw';
  doc.body.appendChild(el);
  setTimeout(() => { try { el.remove(); } catch (_) {} }, 3200);
  return true;
}

// The viewer's browser, not the host's disk: hand the pasted image to the viewer
// as a download instead of writing it into the host's tmpdir.
function browserDownloadImage(base64Data, { document: doc = (typeof document !== 'undefined' ? document : null) } = {}) {
  if (!doc || !doc.body) return { ok: false, error: 'no document' };
  try {
    const a = doc.createElement('a');
    a.href = `data:image/png;base64,${String(base64Data || '')}`;
    a.download = `pentacle-paste-${Date.now()}.png`;
    doc.body.appendChild(a);
    a.click();
    a.remove();
    return { ok: true };
  } catch (e) {
    return { ok: false, error: String((e && e.message) || e) };
  }
}

// The menu model, independent of the DOM so it can be tested directly. Mirrors
// the actions app.js already listens for: onAssignSlot(slot, session, host) and
// onAction('rename'|'trash', session, extra). The renderer uses four slots.
function webContextMenuItems(sessionName, displayName, hostId, emit) {
  const items = [];
  for (let slot = 0; slot < 4; slot += 1) {
    items.push({ label: `Open in slot ${slot + 1}`, onSelect: () => emit('assign-slot', slot, sessionName, hostId) });
  }
  items.push({ separator: true });
  items.push({ label: 'Rename', onSelect: () => emit('action', 'rename', sessionName, { displayName, hostId }) });
  items.push({ label: 'Delete', onSelect: () => emit('action', 'trash', sessionName, hostId) });
  items.push({ separator: true });
  items.push({ label: 'Request manager approval on phone', onSelect: () => emit('action', 'lifecycle-designate', sessionName, hostId) });
  items.push({ label: 'Request revocation approval on phone', onSelect: () => emit('action', 'lifecycle-revoke', sessionName, hostId) });
  return items;
}

function renderWebContextMenu(items, { document: doc = (typeof document !== 'undefined' ? document : null), x = 0, y = 0 } = {}) {
  if (!doc || !doc.body) return null;
  // Only one menu at a time.
  const existing = doc.getElementById('web-context-menu');
  if (existing) existing.remove();

  const menu = doc.createElement('div');
  menu.id = 'web-context-menu';
  menu.setAttribute('role', 'menu');
  menu.style.cssText = `position:fixed;left:${x}px;top:${y}px;z-index:2147483647;min-width:170px;`
    + 'background:#181b22;color:#e6e6e6;border:1px solid #333;border-radius:8px;padding:4px;'
    + 'box-shadow:0 6px 30px rgba(0,0,0,.45);font:14px system-ui,sans-serif';

  const close = () => { try { menu.remove(); } catch (_) {} doc.removeEventListener('pointerdown', onAway, true); };
  const onAway = (e) => { if (!menu.contains(e.target)) close(); };

  for (const item of items) {
    if (item.separator) {
      const hr = doc.createElement('div');
      hr.style.cssText = 'height:1px;background:#333;margin:4px 2px';
      menu.appendChild(hr);
      continue;
    }
    const row = doc.createElement('div');
    row.textContent = item.label;
    row.setAttribute('role', 'menuitem');
    row.style.cssText = 'padding:7px 12px;border-radius:6px;cursor:pointer';
    row.addEventListener('mouseenter', () => { row.style.background = '#2a2f3a'; });
    row.addEventListener('mouseleave', () => { row.style.background = 'transparent'; });
    row.addEventListener('click', () => { close(); try { item.onSelect(); } catch (_) {} });
    menu.appendChild(row);
  }
  doc.body.appendChild(menu);
  // Dismiss on an outside click / next contextmenu.
  setTimeout(() => doc.addEventListener('pointerdown', onAway, true), 0);
  return menu;
}

function buildCc(transport, { clipboard, chatPopoutContext, assetPopoutContext = null, env = globalThis.window,
  popouts = null, reload = () => window.location.reload(), config = {} }) {
  const call = transport.call.bind(transport);
  const fire = transport.fire.bind(transport);
  const on = transport.on.bind(transport);
  const emit = transport.emit ? transport.emit.bind(transport) : () => {};
  const pair = createLocalThreadPair(transport, env);
  let localScope = null;
  const threadCall = async (method, namespace, ...args) => {
    const before = transport.connectionState;
    if (!before?.open || typeof namespace !== 'string' || !/^[0-9a-f]{64}$/.test(namespace)) throw new Error('Thread scope unavailable');
    const result = await call(method, namespace, ...args);
    const after = transport.connectionState;
    if (!after?.open || after.epoch !== before.epoch) throw new Error('Thread scope unavailable');
    return result;
  };
  // Meeting/mic notices respect the mic feature flag.
  const micFeature = !!(config && config.features && config.features.mic);
  const notInWeb = (label) => { if (micFeature) showWebToast(`${label} is not available in web mode`); };

  return {
    // PTY operations — hostId threads through so each slot knows which tmux
    // server its session lives on. Defaults to 'local' for backcompat.
    createPty: (slot, sessionName, hostId, cols, rows) => call('pty:create', slot, sessionName, hostId || 'local', cols, rows),
    writePty: (slot, data) => fire('pty:write', slot, data),
    pastePty: (slot, data) => call('pty:paste', slot, data),
    tmuxSend: (slot, ...keys) => fire('pty:tmux-send', slot, ...keys),
    resizePty: (slot, cols, rows) => fire('pty:resize', slot, cols, rows),
    scrollTmux: (slot, direction, lines) => fire('pty:scroll', slot, direction, lines || 1),
    exitCopyMode: (slot) => fire('pty:exit-copy-mode', slot),
    killPty: (slot) => call('pty:kill', slot),
    newSession: (agent, location, account) => account === undefined
      ? call('pty:new-session', agent, location || 'local')
      : call('pty:new-session', agent, location || 'local', account),
    checkSession: (sessionName, hostId) => call('pty:check-session', sessionName, hostId || 'local'),

    // PTY events
    onPtyData: (callback) => on('pty:data', (slot, data) => callback(slot, data)),
    onPtyExit: (callback) => on('pty:exit', (slot, exitCode) => callback(slot, exitCode)),

    // Explicit recovery uses the configured web host; no browser-supplied command.
    startMicServer: () => micFeature ? call('mic:start-server') : Promise.resolve(false),
    micRequest: (method, path, body) => micFeature ? call('mic:request', method, path, ...(body === undefined ? [] : [body])) : Promise.resolve(null),
    // The viewer's clipboard, not the host's — see WEB_LOCAL.
    writeClipboard: (text) => clipboard.writeText(String(text ?? '')),
    readClipboard: () => clipboard.readText(),

    // No native meeting window in a browser; both meeting:* surface the toast
    // (per the spec Target State) and never reach the host, which still refuses
    // meeting:* as a safety net.
    openMeeting: () => { notInWeb('The meeting window'); return undefined; },
    closeMeeting: () => { notInWeb('The meeting window'); return undefined; },
    reloadApp: () => { reload(); return undefined; },

    killTmuxSession: (hostId, sessionName) => call('tmux:kill-session', hostId, sessionName),
    setWindowTitle: (hostId, sessionName, title, source) => call('tmux:set-window-title', hostId, sessionName, title, source || 'manual'),
    // Download the pasted image in the viewer's browser.
    saveImage: (base64Data) => Promise.resolve(browserDownloadImage(base64Data)),

    getConfig: () => {
      if (typeof window !== 'undefined' && typeof window.Event === 'function') {
        window.hostedDashboardAuthMode = 'unknown';
        window.dispatchEvent(new window.Event('pentacle:hosted-dashboard-invalidate'));
      }
      return call('get-config');
    },
    getBuild: () => call('get-build'),
    // In a browser the OS browser IS the browser; opening a tab beats a round
    // trip to a channel the host refuses.
    openExternal: (url) => {
      try {
        const u = new URL(String(url || ''));
        if (u.protocol === 'http:' || u.protocol === 'https:') {
          window.open(u.href, '_blank', 'noopener,noreferrer');
          return Promise.resolve({ ok: true });
        }
      } catch (_) { /* malformed / disallowed scheme */ }
      return Promise.resolve({ ok: false, error: 'unsupported URL' });
    },

    chatSpawn: (provider, hostId) => call('chat-stream:spawn', provider, hostId || 'local'),
    chatSpawnV2: (options) => call('chat-stream:spawn', options || {}),
    chatSpawnCatalog: () => call('chat-stream:spawn-catalog'),
    chatSend: (hostId, sessionName, text) => call('chat-stream:send', hostId || 'local', sessionName, text),
    chatSendReceipt: (streamId, requestId, originalRequest) => call('chat-stream:send-receipt', streamId, requestId, originalRequest),
    chatSendCorrelated: (hostId, sessionName, text, requestId, optimisticId, attachments, reply) => call('chat-stream:send', hostId || 'local', sessionName, text, requestId, optimisticId, attachments, reply),
    chatTranscribeBlob: (payload) => call('chat-stream:transcribe-blob', payload || {}),
    chatUploadBlob: (payload) => call('chat-stream:upload-blob', payload || {}),
    chatOutboundCommit: (payload) => call('chat-stream:outbound-commit', payload || {}),
    chatOutboundGet: (operationId) => call('chat-stream:outbound-get', operationId),
    chatOutboundCancel: (operationId) => call('chat-stream:outbound-cancel', operationId),
    chatFetchBlob: (blobSha) => call('chat-stream:fetch-blob', blobSha),
    chatQueuedSendNow: (hostId, sessionName, originalRequestId, optimisticId, expectedSessionGeneration) => call('chat-stream:queued-send-now', hostId || 'local', sessionName, originalRequestId, optimisticId, expectedSessionGeneration),
    chatInterrupt: (hostId, sessionName, expectedSessionGeneration) => call('chat-stream:interrupt', hostId || 'local', sessionName, expectedSessionGeneration),
    chatDismissQuestion: (hostId, sessionName, payload) => call('chat-stream:dismiss-question', hostId || 'local', sessionName, payload || {}),
    chatRename: (hostId, sessionName, displayName) => call('chat-stream:rename', hostId || 'local', sessionName, displayName),
    forceReconnect: () => call('harness:force-reconnect'),
    // Web-only: fires when the /cc websocket reconnects to the host (e.g. after
    // a web host restart). app.js uses it to re-pull chat-stream state so the
    // input re-enables and inventory re-syncs without a manual reload.
    onReconnect: (callback) => transport.onReconnect(callback),
    onDisconnect: (callback) => transport.onDisconnect?.(({ epoch, code }) => {
      if (!localScope?.namespace || localScope.epoch !== epoch) return callback({ epoch, ...(code === 4003 && { revoked: true }) });
      const { namespace } = localScope;
      localScope = null;
      callback({ epoch, localNamespace: namespace, revoked: code === 4003 });
    }),
    webConnectionState: () => transport.connectionState,
    chatClose: (hostId, sessionName, options) => call('chat-stream:close', hostId || 'local', sessionName, options || null),

    chatKill: (args) => call('chat-stream:kill', args || {}),
    chatConsentKey: (args) => call('chat-stream:consent-key', args || {}),
    chatLifecycleAuthority: (args) => call('chat-stream:lifecycle-authority', args || {}),
    householdCommand: (verb, fields) => call('chat-stream:household', verb, fields || {}),
    requestStreamEvents: (args) => call('chat-stream:request-stream-events',
      args?.includeThreadOrigins === true ? { ...args, atomicThreadOrigins: true } : args || {}),
    scheduleGet: (scheduleId) => call('chat-stream:schedule-get', scheduleId),
    scheduleCancel: (scheduleId) => call('chat-stream:schedule-cancel', scheduleId),
    scheduleRun: (scheduleId) => call('chat-stream:schedule-run', scheduleId),
    scheduleReschedule: (scheduleId, options) => call('chat-stream:schedule-reschedule', {
      scheduleId,
      firesAtUtc: options && typeof options === 'object' ? options.at : options,
    }),
    recurringGet: (recurringId) => call('chat-stream:recurring-get', recurringId),
    recurringPause: (recurringId) => call('chat-stream:recurring-pause', recurringId),
    recurringResume: (recurringId) => call('chat-stream:recurring-resume', recurringId),
    recurringUpdate: (recurringId, fields) => call('chat-stream:recurring-update', { recurringId, fields }),

    promptList: (args) => call('chat-stream:prompt-list', args || null),
    promptSnooze: (args) => call('chat-stream:prompt-snooze', args || {}),
    notificationList: (args) => call('chat-stream:notification-list', args || null),
    workLanesShow: (laneId, options) => call('chat-stream:work-lanes-show', laneId, options || {}),
    workLanesUpdates: (request) => call('chat-stream:work-lanes-updates', request || {}),
    workLanesUpdatesSeen: (request) => call('chat-stream:work-lanes-updates-seen', request || {}),
    threadScopeGet: async opening => {
      const { open, epoch } = transport.connectionState || {};
      if (!open) return null;
      const current = () => {
        const state = transport.connectionState;
        return state?.open && state.epoch === epoch;
      };
      let result;
      try {
        result = await call('thread-scope:get');
        if (result === null && current()) {
          if (!(await pair(epoch, opening)) || !current()) return null;
          localScope = { epoch };
          result = await call('thread-scope:get');
        }
      } catch (error) {
        return error?.code === 'thread_read_timeout' || !current() ? undefined : null;
      }
      if (!current() || !result || typeof result !== 'object' || Array.isArray(result)
        || Object.keys(result).length !== 1 || typeof result.namespace !== 'string'
        || !/^[0-9a-f]{64}$/.test(result.namespace)) return null;
      if (localScope?.epoch === epoch) localScope.namespace = result.namespace;
      return { namespace: result.namespace, connectionGeneration: String(epoch) };
    },
    threadList: (namespace, view, mode) => threadCall('thread-ledger:list', namespace,
      ...(view === 'open_attention' ? [view, ...(mode === 'refresh' ? [mode] : [])] : [])),
    promiseCheckins: (namespace, kind, id) => threadCall('thread-ledger:checkins', namespace, kind, id),
    threadShow: (namespace, threadId, protocol, mode) => threadCall('thread-ledger:show', namespace, threadId,
      ...(protocol === 'composite_v2' ? [protocol, ...(mode === 'refresh' ? [mode] : [])] : [])),
    threadTimeline: (namespace, threadId, afterKey, ...milestones) => threadCall('thread-ledger:timeline', namespace, threadId, afterKey, ...milestones),
    threadSummary: (namespace, threadId, requestId, before, decisions) => threadCall('thread-ledger:threadSummary', namespace, threadId, requestId, before, decisions),
    threadSource: (namespace, threadId, requestId, key) => threadCall('thread-ledger:threadSource', namespace, threadId, requestId, key),
    threadQuestion: (namespace, questionId, requestId) => threadCall('thread-ledger:threadQuestion', namespace, questionId, requestId),
    threadReviewAnswer: (namespace, payload) => threadCall('thread-ledger:reviewAnswer', namespace, payload),
    threadHomeResolve: (namespace, threadId, messageId, ...anchor) => threadCall('thread-ledger:homeResolve', namespace, threadId, messageId, ...anchor),
    threadHomeHistory: (namespace, threadId, afterKey, ...anchor) => threadCall('thread-ledger:homeHistory', namespace, threadId, afterKey, ...anchor),
    threadStatus: (namespace, threadId, originalRequestId, requestId) =>
      threadCall('thread-ledger:status', namespace, threadId, originalRequestId, requestId),
    threadStatusV2: (namespace, threadId, originalRequestId, requestId) =>
      threadCall('thread-ledger:statusV2', namespace, threadId, originalRequestId, requestId),
    threadPending: (namespace, threadId, requestId, afterKey) =>
      threadCall('thread-ledger:pending', namespace, threadId, requestId, ...(afterKey === undefined ? [] : [afterKey])),
    threadAppend: (namespace, payload) => threadCall('thread-ledger:append', namespace, payload),
    threadSpawn: (namespace, payload) => threadCall('thread-ledger:spawn', namespace, payload),
    threadStart: (namespace, payload) => threadCall('thread-ledger:start', namespace, payload),
    threadStartStatus: (namespace, original, id) => threadCall('thread-ledger:startStatus', namespace, original, id),
    // A secret entry card's values go only here, to the daemon's secret store; the reply names no value.
    secretPut: (args) => call('chat-stream:secret-put', { question_id: args?.question_id, values: args?.values }),
    notificationResolve: (notificationId, actionKind, options) => call('chat-stream:notification-resolve', {
      notificationId,
      actionKind,
      action_id: options?.action_id,
      choice: options?.choice,
      selections: options?.selections,
      text: options?.text,
      custom_text: options?.custom_text ?? options?.customText,
      note: options?.note,
      submit: options?.submit,
      by: options?.by || 'operator',
      spawn: options?.spawn,
    }),
    notificationCreate: (args) => call('chat-stream:notification-create', args || {}),
    assetList: (args) => call('chat-stream:asset-list', args || null),
    assetSectionAccept: (args) => call('chat-stream:asset-section-accept', args || {}),
    assetReviewSubmit: (args) => call('chat-stream:asset-review-submit', args || {}),
    assetGet: (args) => call('chat-stream:asset-get', args || {}),
    assetCommentsList: (args) => call('chat-stream:asset-comments-list', args || {}),
    assetCommentAdd: (args) => call('chat-stream:asset-comment-add', args || {}),
    assetCommentEdit: (args) => call('chat-stream:asset-comment-edit', args || {}),
    assetCommentDelete: (args) => call('chat-stream:asset-comment-delete', args || {}),
    assetDelete: (args) => call('chat-stream:asset-delete', args || {}),
    assetCommentResolve: (args) => call('chat-stream:asset-comment-resolve', args || {}),
    assetReviewSet: (args) => call('chat-stream:asset-review-set', args || {}),
    assetCommentsSendToChat: (args) => call('chat-stream:asset-comments-send-to-chat', args || {}),
    assetPopOut: (args) => popouts ? popouts.openAsset(args || {}) : call('chat-stream:asset-pop-out', args || {}),
    assetDock: (args) => popouts ? popouts.dockAsset(args || {}) : call('chat-stream:asset-dock', args || {}),
    chatPopoutContext: () => chatPopoutContext,
    chatPopOut: (args) => popouts ? popouts.openChat(args || {}) : call('chat-stream:chat-pop-out', args || {}),
    chatDock: (args) => popouts ? popouts.dockChat(args || {}) : call('chat-stream:chat-dock', args || {}),

    perfRecord: (event, details) => { try { fire('perf-telemetry:record', { event, details: details || null }); } catch (_) {} },
    perfState: () => call('perf-telemetry:state'),

    specsList: (filter) => call('specs:list', filter || null),
    specsGet: (specId) => call('specs:get', specId),
    specsDrive: (specId, options, callerStreamId) => call('specs:drive', specId, options || {}, callerStreamId || null),
    specsCapabilities: () => call('specs:capabilities'),

    getChatStreamState: () => call('chat-stream:get-state'),
    getAssistantBinding: () => call('chat-stream:assistant-binding'),

    // The HTML menu fires assign-slot / action events into app.js listeners.
    showContextMenu: (sessionName, displayName, hostId) => {
      const items = webContextMenuItems(sessionName, displayName, hostId || 'local', emit);
      renderWebContextMenu(items, { x: contextMenuPointer.x, y: contextMenuPointer.y });
      return undefined;
    },

    onAssignSlot: (callback) => on('assign-slot', (slot, sessionName, hostId) => callback(slot, sessionName, hostId || 'local')),
    onAction: (callback) => on('action', (action, sessionName, extra) => callback(action, sessionName, extra)),
    onChatStreamFrame: (callback) => on('chat-stream:frame', (frame) => callback(frame)),
    onAssetPopoutInit: (callback) => {
      on('asset-popout:init', (payload) => callback(payload));
      if (popouts && assetPopoutContext) callback(assetPopoutContext);
    },
    onAssetDock: (callback) => popouts ? popouts.onAssetDock(callback) : on('asset:dock', (payload) => callback(payload)),
    onChatPopoutDock: (callback) => popouts ? popouts.onChatDock(callback) : on('chat:popout-dock', (payload) => callback(payload)),
  };
}

function buildHost(config) {
  return {
    isWeb: true,
    hostname: config.hostname || '',
    platform: config.platform || 'linux',
    isClient: config.isClient !== undefined ? !!config.isClient : !!config.remote,
    hasRemote: !!config.remote,
    hasDashboardHub: !!(config.dashboardHub && config.dashboardHub.url),
    dashboardHubConfig: (config.dashboardHub && config.dashboardHub.url) ? config.dashboardHub : null,
  };
}

/**
 * Install window.cc and window.HOST. Synchronous by contract — app.js reads
 * both at module scope, so this must run before any renderer script.
 */
function installWebCc({
  browserPopouts = null,
  clipboard = browserClipboard(),
  location = window.location,
  logger = console,
} = {}) {
  const config = window.__PENTACLE_CONFIG__;
  if (!config) throw new Error('window.__PENTACLE_CONFIG__ is missing — the page was not served by the Pentacle web host');
  const scheme = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const transport = createTransport({ url: `${scheme}//${location.host}/cc?lists=changes`,
    page: config.verifyPageViewer === true ? window : null, logger });
  const chatPopoutContext = browserPopouts && chatPopoutContextFromSearch(location.search);
  const assetPopoutContext = browserPopouts?.parseAssetContext(location.search);
  const popouts = browserPopouts?.createBrowserPopouts({ win: window, location, chatPopoutContext,
    assetPopoutContext, toast: showWebToast });
  if (popouts) window.PentacleWebPopoutBridge = popouts;
  window.HOST = buildHost(config);
  // Capture where a context menu is requested (capture phase, so it runs before
  // app.js's own contextmenu handler calls showContextMenu).
  if (typeof document !== 'undefined' && document.addEventListener) {
    document.addEventListener('contextmenu', (e) => {
      contextMenuPointer.x = e.clientX;
      contextMenuPointer.y = e.clientY;
    }, true);
  }
  window.cc = buildCc(transport, {
    clipboard,
    chatPopoutContext,
    assetPopoutContext,
    popouts,
    config,
  });
  return transport;
}

module.exports = {
  installWebCc,
  createTransport,
  buildCc,
  buildHost,
  browserClipboard,
  chatPopoutContextFromSearch,
  showWebToast,
  browserDownloadImage,
  webContextMenuItems,
  renderWebContextMenu,
};
