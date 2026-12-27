'use strict';

// ── window.cc over a websocket ───────────────────────────────────────────────
// Dispatches the shared handler table (main/cc_handlers.js) from browser
// requests and pushes main→renderer events back out.
//
// Wire protocol (JSON, one message per frame):
//   request   { id, method, args }            browser → host
//   response  { id, ok: true,  result }       host → browser
//             { id, ok: false, error: { message, code } }
//   push      { event, args }                 host → browser
//
// `send`-mode methods (pty:write, pty:resize, …) are fire-and-forget
// and get no response.
//
// Each connection gets its own `event.sender` adapter, which is what
// makes per-tab isolation fall out for free: main/terminal_adapter.js keys its
// slots by `event.sender.id` and pushes pty output through `event.sender.send`,
// so one tab's terminals and output can never reach another's. Closing a socket
// emits `destroyed`, which is the same signal the adapter already listens for
// to tear a window's attachments down.

const { isCurrentCommandTimeout } = require('../main/command_timeout');
const { WEB_LOCAL, WEB_UNSUPPORTED } = require('../main/cc_handlers');
const { createSessionListEncoder } = require('../main/session_list_changes');

function errorPayload(id, code, message) {
  return { id, ok: false, error: { code, message } };
}

// The page shows a chat's newest status update and reads neither its older ones,
// its usage nor who granted its specs. Together they are over half of the list.
function browserSessionFrame(frame) {
  if (!frame || typeof frame !== 'object' || !Array.isArray(frame.sessions)) return frame;
  return { ...frame, sessions: frame.sessions.map((row) => {
    if (!row || typeof row !== 'object') return row;
    const { usage: _usage, spec_binding_provenance: _grants, ...shown } = row;
    if (row.status_card && typeof row.status_card === 'object') {
      const { updates: _updates, ...card } = row.status_card;
      shown.status_card = card;
    }
    return shown;
  }) };
}

function createWsBridge({ table, logger = console, authorizeScopedResponse, authorizeThreadOrigins, dashboardViewer } = {}) {
  // Several tabs share the host socket. Only the host's verified operator
  // inherits its mapped list, never an unidentified browser.
  function forViewer(connection, frame) {
    if (!frame?.dashboard_visibility || dashboardViewer?.(connection.sender)) return frame;
    const { dashboard_visibility: _selection, ...shared } = frame;
    return shared;
  }
  const connections = new Map();
  const authorizedSenders = new WeakSet();
  const encodeSessionList = createSessionListEncoder();
  let nextSenderId = 1;

  // An open tab cannot silently exchange its reader for another namespace.
  // The authority checks the actual sender again immediately before delivery.
  function originReader(connection) {
    const current = authorizeThreadOrigins?.(connection.event);
    if (typeof current !== 'function') return null;
    if (current.namespace) {
      connection.originNamespace ||= current.namespace;
      if (connection.originNamespace !== current.namespace) return null;
    }
    return current;
  }

  function rawSend(socket, payload) {
    try {
      socket.send(JSON.stringify(payload));
    } catch (e) {
      logger.warn(`[web] send failed: ${e.message}`);
    }
  }

  // A tab that missed a list would stay wrong until the next change. Dropping its
  // socket makes the page reconnect and start with a complete list.
  function sendList(socket, payload) {
    const drop = (error) => {
      if (!error) return;
      logger.warn(`[web] session list send failed: ${error.message}`);
      try { if (typeof socket.terminate === 'function') socket.terminate(); else socket.close(); } catch { /* already gone */ }
    };
    try { socket.send(JSON.stringify(payload), drop); } catch (error) { drop(error); }
  }

  /** Per-connection sender interface used by the shared handlers. */
  function createSender(socket) {
    let destroyed = false;
    const listeners = new Map();
    return {
      id: `web-${nextSenderId++}`,
      send(channel, ...args) { if (!destroyed) rawSend(socket, { event: channel, args }); },
      isDestroyed() { return destroyed; },
      once(name, fn) {
        if (!listeners.has(name)) listeners.set(name, []);
        listeners.get(name).push(fn);
      },
      destroy() {
        if (destroyed) return;
        destroyed = true;
        const callbacks = listeners.get('destroyed') || [];
        listeners.clear();
        for (const fn of callbacks) {
          try { fn(); } catch (e) { logger.warn(`[web] destroyed handler threw: ${e.message}`); }
        }
      },
    };
  }

  const bridge = {
    connections,

    addSocket(socket, { micStartAllowed = false, sessionListChanges = false } = {}) {
      const sender = createSender(socket);
      authorizedSenders.add(sender);
      connections.set(socket, { sender, event: { sender }, micStartAllowed, sessionListChanges, listVersion: null });
      return sender;
    },

    removeSocket(socket) {
      const connection = connections.get(socket);
      connections.delete(socket);
      if (connection) authorizedSenders.delete(connection.sender);
      // Tears down this tab's terminal attachments through the adapter's own
      // lifecycle hook, so a reload cannot leak them.
      connection?.sender.destroy();
    },

    isAuthorizedSender(sender) { return !!sender && authorizedSenders.has(sender); },

    /** Handle one raw websocket frame from `socket`. */
    async handleMessage(socket, raw) {
      const connection = connections.get(socket);
      if (!connection) return undefined;

      let message;
      try {
        message = JSON.parse(typeof raw === 'string' ? raw : String(raw));
      } catch {
        return rawSend(socket, errorPayload(null, 'bad_request', 'message is not JSON'));
      }
      if (!message || typeof message !== 'object' || typeof message.method !== 'string') {
        return rawSend(socket, errorPayload(message && message.id, 'bad_request', 'missing method'));
      }

      const { id, method } = message;
      const args = Array.isArray(message.args) ? message.args : [];

      // A refusal obeys the same invoke/send contract as a real dispatch: a
      // send-mode channel is never answered, so refusing one stays silent
      // rather than pushing an unsolicited error frame at a caller that is not
      // listening for a reply.
      const refuse = (code, entry, describe) => {
        if (entry.mode === 'send') return undefined;
        return rawSend(socket, errorPayload(id, code, describe(entry.reason)));
      };
      // A WEB_LOCAL channel arriving here means the browser shim failed to
      // answer it locally. Refusing is deliberate: silently serving
      // clipboard:read-text would hand back the HOST's clipboard.
      if (WEB_LOCAL[method]) {
        return refuse('web_local', WEB_LOCAL[method], (reason) => `${method} is answered in the browser: ${reason}`);
      }
      if (WEB_UNSUPPORTED[method]) {
        return refuse('web_unsupported', WEB_UNSUPPORTED[method], (reason) => `${method} is not available in web mode: ${reason}`);
      }

      if ((method === 'mic:start-server' || method === 'mic:request') && !connection.micStartAllowed)
        return rawSend(socket, errorPayload(id, 'mic_origin_refused', 'Microphone recovery requires the web page on this origin.'));

      const entry = table[method];
      if (!entry) return rawSend(socket, errorPayload(id, 'unknown_method', `unknown method: ${method}`));

      try {
        const history = method === 'chat-stream:request-stream-events';
        const wantsOrigins = history && args[0]?.includeThreadOrigins === true;
        // The host uses one daemon operator connection for all Web sockets.
        // Only the requesting, currently authorized Web operator may opt in.
        const paired = wantsOrigins && args[0].atomicThreadOrigins === true;
        const originsCurrent = wantsOrigins ? originReader(connection) : null;
        if (wantsOrigins) args[0] = { ...args[0], includeThreadOrigins: !!originsCurrent, atomicThreadOrigins: paired };
        let result = await entry.handler(connection.event, ...args);
        if (history && result && (paired || Object.hasOwn(result, 'originEvents'))) {
          if (connections.get(socket) !== connection || !authorizedSenders.has(connection.sender)) return undefined;
          if (!originsCurrent || originsCurrent() !== true) {
            const { originEvents: _privateOrigins, ...ordinary } = result;
            result = paired ? { ...ordinary, threadOriginsDenied: true } : ordinary;
          } else if (paired && originsCurrent.namespace) {
            result = { ...result, threadOriginNamespace: originsCurrent.namespace };
          }
        }
        if (entry.mode === 'send') return undefined;  // fire-and-forget, like ipcRenderer.send
        if (method === 'thread-scope:get' || method.startsWith('thread-ledger:')) {
          if (connections.get(socket) !== connection || !authorizedSenders.has(connection.sender)) return undefined;
          if (method === 'thread-scope:get' && result?.namespace) connection.originNamespace ||= result.namespace;
          if (result != null && (typeof authorizeScopedResponse !== 'function'
            || !authorizeScopedResponse(connection.sender, method, args, result))) {
            return rawSend(socket, errorPayload(id, 'thread_unavailable', 'Thread scope unavailable'));
          }
        }
        const outward = method === 'chat-stream:get-state' ? forViewer(connection, browserSessionFrame(result)) : result;
        return rawSend(socket, { id, ok: true, result: outward === undefined ? null : outward });
      } catch (e) {
        if (method === 'thread-scope:get' || method.startsWith('thread-ledger:')) {
          if (connections.get(socket) !== connection || !authorizedSenders.has(connection.sender)) return undefined;
          if (method === 'thread-ledger:show' && args[3] === 'refresh'
            && ['thread_ledger_source_unavailable', 'server_overloaded'].includes(e?.error_code ?? e?.code)
            && authorizeScopedResponse?.(connection.sender, method, args, null) === true)
            return rawSend(socket, errorPayload(id, 'thread_read_interrupted', 'Thread read interrupted'));
          if (method === 'thread-ledger:show' && args[3] === 'refresh'
            && ['Stream disconnected', 'Chat stream is not connected'].includes(e?.error)
            && authorizeScopedResponse?.(connection.sender, method, args, null) === true)
            return rawSend(socket, errorPayload(id, 'disconnected', 'Thread read interrupted'));
          if ((['thread-ledger:show', 'thread-ledger:timeline', 'thread-ledger:threadSummary', 'thread-ledger:threadSource', 'thread-ledger:threadQuestion'].includes(method))
            && isCurrentCommandTimeout(e) && authorizeScopedResponse?.(connection.sender, method, args, null) === true)
            return rawSend(socket, errorPayload(id, 'thread_read_timeout', 'Thread read timed out'));
          return rawSend(socket, errorPayload(id, 'thread_unavailable', 'Thread unavailable'));
        }
        logger.warn(`[web] ${method} threw: ${e && e.message}`);
        if (entry.mode === 'send') return undefined;
        return rawSend(socket, errorPayload(id, 'handler_error', String((e && e.message) || e)));
      }
    },

    /** Push an event to every connected socket. */
    broadcast(event, ...args) {
      const outward = event === 'chat-stream:frame' && ['snapshot', 'session.inventory'].includes(args[0]?.type)
        ? [browserSessionFrame(args[0]), ...args.slice(1)] : args;
      const list = event === 'chat-stream:frame' && args[0]?.type === 'session.inventory'
        && [...connections.values()].some(connection => connection.sessionListChanges) ? encodeSessionList(outward[0]) : null;
      const type = event === 'chat-stream:frame' ? args[0]?.type : undefined;
      const live = type === 'chat.event' && args[0];
      let plain;
      if (live?.event && (live.thread_origins_v1 || Object.hasOwn(live.event.raw || {}, 'thread_origin')
        || (live.event.raw?.assistant_composite === true && live.event.raw.thread))) {
        const { thread_origins_v1, threadOriginNamespace, originEvents, ...frame } = live;
        const { thread_origin, thread, ...raw } = frame.event.raw || {};
        plain = { ...frame, event: { ...frame.event, raw } };
      }
      for (const [socket, connection] of connections) {
        if (list && connection.sessionListChanges) {
          const known = list.base !== null && connection.listVersion === list.base;
          connection.listVersion = list.version;
          sendList(socket, { event, args: [known ? list.changes : list.full] });
          continue;
        }
        if (plain) {
          const current = live.thread_origins_v1 === true && live.event.raw?.thread_origin && originReader(connection);
          if (current && current() === true && connections.get(socket) === connection) {
            rawSend(socket, { event, args: [{ ...plain, thread_origins_v1: true,
              event: { ...plain.event, raw: { ...plain.event.raw, thread_origin: live.event.raw.thread_origin } },
              ...(current.namespace && { threadOriginNamespace: current.namespace }) }] });
          } else if (connections.get(socket) === connection) {
            const lost = live.thread_origins_v1 === true && connection.originNamespace;
            rawSend(socket, { event, args: [lost ? { ...plain, threadOriginsDenied: true } : plain] });
          }
          continue;
        }
        if (['assistant.thread_origins.changed', 'message.duty'].includes(type)
          || (type === 'message.summary' && String(args[0].stream_id).startsWith('thread:'))) {
          const current = originReader(connection);
          if (typeof current !== 'function' || current() !== true) {
            if (connection.originNamespace && connections.get(socket) === connection)
              rawSend(socket, { event, args: [{ threadOriginsDenied: true }] });
            continue;
          }
        }
        if (type === 'dashboard.visibility.changed' && !dashboardViewer?.(connection.sender)) continue;
        const argsForViewer = type === 'snapshot' && outward[0]?.dashboard_visibility
          ? [forViewer(connection, outward[0]), ...outward.slice(1)] : outward;
        rawSend(socket, { event, args: argsForViewer });
      }
    },

    /** Tear every connection down (host shutdown). */
    closeAll() {
      for (const socket of [...connections.keys()]) bridge.removeSocket(socket);
    },
  };

  return bridge;
}

module.exports = { createWsBridge };
