'use strict';
const { fetchBlobReply } = require('./blob_fetch_reply');

// ── Shared `window.cc` handler registration ──────────────────────────────────
// Handlers use an `(event, ...args)` signature. The web host passes a
// per-connection stand-in for `event.sender`, which is what gives
// `main/terminal_adapter.js` — whose slots are keyed by `event.sender.id` —
// correct per-socket isolation and per-socket pty output for free.
//
const path = require('node:path');
const os = require('node:os');
const fs = require('node:fs');

const { registerAssetIpcHandlers } = require('./asset_ipc_bridge');
const { registerScheduleIpcHandlers } = require('./schedule_ipc_bridge');
const { registerNotificationIpcHandlers } = require('./notification_ipc_bridge');
const { registerTerminalIpc } = require('./terminal_adapter');
const { isProtectedAssistantRename } = require('./assistant_role_guard');
const { probeMicServer } = require('./mic-url');
const { createMicRequest } = require('./mic_request');

// Channels the browser answers itself rather than sending to the host. The
// clipboard is the important one: a round trip would read the SERVER's
// clipboard, not the viewer's. The websocket dispatcher refuses these, so a
// shim that forgets to implement one fails loudly instead of silently reading
// the wrong machine.
// Each entry carries the channel's mode, because a refusal must obey
// the same contract as a real dispatch: answering a `send` channel would push
// an unsolicited frame at a caller that never asked for one.
const WEB_LOCAL = {
  'clipboard:read-text': { mode: 'invoke', reason: 'the viewer\'s own clipboard, via navigator.clipboard' },
  'clipboard:write-text': { mode: 'invoke', reason: 'the viewer\'s own clipboard, via navigator.clipboard' },
  'open-external': { mode: 'invoke', reason: 'the browser opens the tab itself' },
  'app:reload': { mode: 'send', reason: 'location.reload()' },
};

// Channels with no host-side browser equivalent: the host still refuses them
// (a safety net if anything reaches this transport), but the *web layer*
// (renderer/web_cc.js) now answers each with a browser behavior — the reason
// records what that is. `context-menu` renders an HTML menu that fires the same
// assign-slot/action events; `meeting:open` toasts.
const WEB_UNSUPPORTED = {
  'context-menu': { mode: 'send', reason: 'native Menu popup — web: HTML context menu (web_cc.js) firing assign-slot/action' },
  'meeting:open': { mode: 'send', reason: 'native window — web: "not available in web mode" toast' },
  'meeting:close': { mode: 'send', reason: 'native window — web: no-op' },
};

// Host → renderer push channels sent as `{event, args}` frames.
const PUSH_EVENTS = [
  'pty:data',
  'pty:exit',
  'assign-slot',
  'action',
  'chat-stream:frame',
  'asset-popout:init',
  'asset:dock',
  'chat:popout-dock',
];

const UNIMPLEMENTED = {
  'chat-stream:chat-pop-out': 'no handler on either transport; web popout (window.open) deferred to the web-mode popout follow-up spec',
  'chat-stream:chat-dock': 'no handler on either transport; paired with chat-pop-out, deferred to the web-mode popout follow-up spec',
};

// Handlers with no `window.cc` caller. `dashboard:list` is the board-discovery
// channel the renderer does not consume yet.
const UNCALLED = {
  'dashboard:list': 'registered for board discovery; no window.cc method calls it yet',
};

function safeString(value, fallback = '') { return String(value ?? '').trim() || fallback; }
function nowIso() { return new Date().toISOString(); }
function normalizeChatStreamError(error) {
  for (const value of [error?.error, error?.message, error]) {
    if (typeof value === 'string' && value) return value;
  }
  if (error?.error_code === 'server_overloaded' || error?.code === 'server_overloaded') {
    return 'Server is busy. Try sending again.';
  }
  // Some daemon refusal frames carry only an error_code. Never coerce the
  // frame itself (or a nested error object) into user-visible text.
  return typeof error?.error_code === 'string' && error.error_code
    ? error.error_code.replace(/_/g, ' ') : 'Daemon unavailable';
}
function resultError(message) { return { ok: false, error: normalizeChatStreamError(message) }; }

function householdErrorCode(error) {
  if (typeof error?.error_code === 'string' && error.error_code) return error.error_code;
  if (error?.error === 'timed_out') return 'timed_out';
  // Client connection rejections use the RPC prefix; daemon errors include the verb.
  if (error?.type === 'household.error') return 'disconnected';
  return 'unknown_outcome';
}

// Frames that answer one renderer's request go to that renderer alone, and to nobody once it is gone.
const answerTo = event => (event?.sender
  ? frame => { if (!event.sender.isDestroyed?.()) event.sender.send('chat-stream:frame', frame); }
  : undefined);

async function command(action, passThrough = []) {
  try { return { ok: true, ...await action() }; }
  catch (error) {
    const kept = Object.fromEntries(passThrough.filter(key => error?.[key] !== undefined).map(key => [key, error[key]]));
    const code = error?.code || error?.error_code;
    if (code === 'server_overloaded') {
      console.warn('[chat-stream.command-rejected]', {
        subsystem: 'web_composer',
        bug_ref: 'spec_pentacle__web_composer_attachment_precommit_failure_2026_10',
        code: 'server_overloaded',
      });
    }
    return { ...resultError(error), code, remediation: error?.remediation, ...kept };
  }
}

const LANE_SHOW_ERROR_REASONS = ['disconnected', 'send_rejected', 'timeout', 'daemon_error', 'invalid_full', 'sync_throw', 'other'];
const LANE_SHOW_DISCONNECTED = new Set(['Stream disconnected', 'Chat stream is not connected', 'Chat stream client stopped']);
const LANE_SHOW_SEND_REJECTED = new Set(['Server is busy. Try sending again.',
  'Request exceeds the client request window', 'Request is already pending']);
const LANE_SHOW_MAX_ERROR_CODES = 8;

// Name a rejected lane read from the shape the stream client rejects with. A
// daemon code wins; the rest are the client's own fixed strings. Never throws.
function classifyLaneShowError(error) {
  const code = error?.error_code;
  if (typeof code === 'string' && code) return { reason: 'daemon_error', code };
  const text = error?.error;
  if (text === 'timed_out') return { reason: 'timeout' };
  if (LANE_SHOW_DISCONNECTED.has(text)) return { reason: 'disconnected' };
  if (LANE_SHOW_SEND_REJECTED.has(text)) return { reason: 'send_rejected' };
  return { reason: 'other' };
}

/**
 * Build the portable half of the `window.cc` surface.
 *
 * `register(target)` takes the websocket collector's `handle`/`on` interface
 * and returns the terminal adapter's stop
 * function, which the caller wires to its own shutdown.
 */
function createCcHandlers({
  CONFIG,
  chatStreamClient,
  assetPopouts = null,
  configError = null,
  configWarnings = [],
  harness = process.env.PENTACLE_HARNESS === '1',
  terminalOptions = undefined,
  startMicServer = null,
  micRequest = null,
  buildId = null,
  hostedDashboardAuthMode = 'unknown',
  authorizeLaneShow = () => false,
  monotonicNow = () => performance.now(),
  wallNow = () => Date.now(),
}) {
  const telemetry = [];
  const laneShows = new Map();
  let laneShowSummary = null;
  function ensureLaneShowSummary() {
    if (!laneShowSummary) {
      laneShowSummary = { calls: 0, joins: 0, reuse: 0, shared_hits: 0,
        misses: { cold: 0, revision_changed: 0, version_changed: 0, expired: 0, unknown_revision: 0, error: 0 },
        window_start: new Date(wallNow()).toISOString(), window_end: null, delta_replies: 0, full_replies: 0,
        error_reasons: Object.fromEntries(LANE_SHOW_ERROR_REASONS.map(reason => [reason, 0])), daemon_error_codes: {},
        senders: new Set(), lanes: new Set() };
      const timer = setTimeout(() => {
        const { senders, lanes, ...counts } = laneShowSummary;
        laneShowSummary = null;
        console.info({ subsystem: 'work_lanes', event: 'lane_show_summary', ...counts,
          window_end: new Date(wallNow()).toISOString(), senders: senders.size, lanes: lanes.size });
      }, 60000);
      timer.unref?.();
    }
  }
  function laneShowCall(sender, laneId) {
    ensureLaneShowSummary();
    laneShowSummary.calls++;
    if (sender) laneShowSummary.senders.add(sender);
    laneShowSummary.lanes.add(laneId);
  }
  function laneShowError(error, forcedReason) {
    ensureLaneShowSummary();
    laneShowSummary.misses.error++;
    const { reason, code } = forcedReason ? { reason: forcedReason } : classifyLaneShowError(error);
    laneShowSummary.error_reasons[reason]++;
    if (reason !== 'daemon_error') return;
    const codes = laneShowSummary.daemon_error_codes;
    const key = /^[a-z][a-z0-9_.:-]{0,39}$/i.test(code) && (Object.hasOwn(codes, code) || Object.keys(codes).length < LANE_SHOW_MAX_ERROR_CODES)
      ? code : 'other_codes';
    codes[key] = (Object.hasOwn(codes, key) ? codes[key] : 0) + 1;
  }
  function laneShowReply(reply) {
    ensureLaneShowSummary();
    if (reply?.type === 'work_lanes.show.delta') laneShowSummary.delta_replies++;
    else if (reply?.type === 'work_lanes.show.ok') laneShowSummary.full_replies++;
  }
  let unknownRevisionCount = 0;
  let unknownRevisionLastLog = -Infinity;
  let unknownRevisionTimer = null;
  function flushUnknownRevisions() {
    unknownRevisionTimer = null;
    if (!unknownRevisionCount) return;
    console.info({ subsystem: 'work_lanes', event: 'unknown_revision_passthrough', count: unknownRevisionCount });
    unknownRevisionCount = 0;
    unknownRevisionLastLog = monotonicNow();
  }
  function countUnknownRevision() {
    unknownRevisionCount += 1;
    const remaining = 60000 - (monotonicNow() - unknownRevisionLastLog);
    if (remaining <= 0) {
      if (unknownRevisionTimer !== null) clearTimeout(unknownRevisionTimer);
      flushUnknownRevisions();
    } else if (unknownRevisionTimer === null) {
      unknownRevisionTimer = setTimeout(flushUnknownRevisions, remaining);
      unknownRevisionTimer.unref?.();
    }
  }
  function trimLaneShows(entries) {
    let completed = [...entries.values()].filter(entry => !entry.pending).length;
    for (const [key, entry] of entries) {
      if (completed <= 64) break;
      if (!entry.pending) { entries.delete(key); completed -= 1; }
    }
  }

  function publicConfig() {
    const { token, tokenPath, ...chatStream } = CONFIG.chatStream || {};
    const { startCommand, ...mic } = CONFIG.mic || {};
    // Keep private paths, server modules and hub settings on the host.
    const { catalogRoot, designLibraryRoot, serverModules, ...dashboards } = CONFIG.dashboards || {};
    return { ...CONFIG, mic, chatStream, ...(CONFIG.dashboards ? { dashboards } : {}), hostIds: CONFIG.chatStream?.hosts || ['local'], platform: process.platform,
      hostname: os.hostname(), isClient: Boolean(CONFIG.remote), configError: configError?.message || null, configWarnings,
      buildId, hostedDashboardAuthMode };
  }

  function protectedAssistantRenameError(host, sessionName) {
    return isProtectedAssistantRename(CONFIG, chatStreamClient.snapshot(), host, sessionName)
      ? resultError('This configured assistant cannot be renamed')
      : null;
  }

  function register(target) {
    target.handle('get-config', () => publicConfig());
    // The build id of the currently-running host (update-available refresh).
    target.handle('get-build', () => ({ buildId }));

    target.handle('chat-stream:get-state', () => chatStreamClient.snapshot({ includeEvents: false }));
    target.handle('chat-stream:assistant-binding', async () => {
      try { return { ok: true, ...await chatStreamClient.assistantBinding() }; }
      catch (error) {
        return { ok: false, error_code: error?.error_code || error?.code || 'assistant_binding_lookup_failed',
          error: normalizeChatStreamError(error) };
      }
    });
    target.handle('chat-stream:spawn-catalog', () => command(async () => {
      const [catalog, accounts] = await Promise.all([
        chatStreamClient.getSpawnCatalog(),
        chatStreamClient.getProviderAccounts?.().catch(error => {
          // Keep protocol refusals visible instead of presenting a default-only picker.
          if (error?.type === 'account.error' || error?.error_code || error?.code) throw error;
          return null;
        }),
      ]);
      return { catalog: accounts ? { ...catalog, account_status: accounts } : catalog };
    }));
    target.handle('chat-stream:spawn', (_event, request, legacyHostId) => spawnChat(request, legacyHostId));
    async function spawnChat(request, legacyHostId) {
      const input = request && typeof request === 'object' ? request : { provider: request, host: legacyHostId };
      const spawnProfile = input.spawnProfile || input.spawn_profile;
      if (spawnProfile === 'desktop_manual' && (!input.model || !input.effort)) return resultError('A model and effort are required');
      return command(async () => {
        const response = await chatStreamClient.spawnSession(
          { ...input, host: input.hostId || input.host || 'local', spawnProfile });
        if (response?.state === 'queued') return { ...response, streamId: response.stream_id };
        const session = response.session || response;
        return { ...response, session, streamId: response.stream_id || session?.stream_id,
          requested: session?.requested_launch_tuple, resolved: session?.resolved_launch_tuple,
          actualLaunch: session?.actual_launch_tuple };
      }, ['action_committed']); // a committed start keeps its key, whatever the code
    }
    target.handle('chat-stream:send', (event, host, sessionName, text, requestId, optimisticId, attachments, reply = {}) =>
      command(async () => {
        // Operator IPC always uses ordinary intake, including requests from stale tabs.
        // Intentional agent/CLI/wake urgency remains below this producer boundary.
        if (reply?.urgent === true) console.info('[send_now]', {
          subsystem: 'send_now', bug_ref: 'send_now_interrupt_loss_2026_10_28',
          origin: 'operator_ipc', action: 'drop_urgency', route: 'ordinary_intake', cancel_dispatches: 0,
          request_hash: require('node:crypto').createHash('sha256').update(String(requestId || '')).digest('hex').slice(0, 16),
        });
        const receipt = await chatStreamClient.sendMessage({ host, sessionName, streamId: reply?.stream_id, text, requestId, optimisticId, attachments, meta: reply?.meta, replyToMessageId: reply?.reply_to_message_id, replyToQuestionId: reply?.reply_to_question_id, expectedChat: reply?.expected_chat }, answerTo(event));
        return { ...receipt, ok: receipt.delivery === 'landed' || receipt.action_committed === true,
          ...(receipt.delivery === 'not_landed' && !receipt.action_committed ? { error: receipt.reason || 'Message was not delivered' } : {}) };
      }));
    target.handle('chat-stream:send-receipt', (event, streamId, requestId, originalRequest) =>
      command(() => chatStreamClient.getSendReceipt({ streamId, requestId, originalRequest }, answerTo(event))));
    // A history page can be large: it goes to the renderer that asked, not to every open one.
    target.handle('chat-stream:request-stream-events', (event, args) => command(() => chatStreamClient.requestStreamEvents(
      args, answerTo(event))));
    target.handle('chat-stream:work-lanes-show', (event, laneId, options = {}) => {
      const page = options || {};
      const sender = event?.sender;
      // Web senders enter the bridge only after the authenticated upgrade;
      // verify that the connection is still registered before any cache access.
      if (!authorizeLaneShow(sender)) return Promise.reject(new Error('Lane show unauthorized'));
      laneShowCall(sender, laneId);
      const lane = chatStreamClient.snapshot?.({ includeEvents: false }).work_lanes?.lanes
        ?.find(item => item.lane_id === laneId);
      const value = lane?.detail_revision;
      const version = lane?.version ?? null;
      const revision = typeof value === 'string' && /^[a-f0-9]{64}$/.test(value) ? value : null;
      if (!sender || (typeof sender !== 'object' && typeof sender !== 'function')) {
        laneShowSummary.misses[revision === null ? 'unknown_revision' : 'cold']++;
        if (revision === null) countUnknownRevision();
        try { return Promise.resolve(chatStreamClient.workLanesShow(laneId, page)).catch(error => { laneShowError(error); throw error; }); }
        catch (error) { laneShowError(error, 'sync_throw'); throw error; }
      }
      const entries = laneShows;
      const conditional = page.changedAfter !== undefined && page.changedAfter !== null;
      const conditionalRefresh = conditional && !(page.changedAfter === '' && page.eventsAfter == null && page.membersAfter == null);
      // A slices answer may join a read in flight but is never served again once complete: a slice link can go and the
      // lane's revision and version come back to the same pair, which the cache cannot see.
      const slices = page.withSlices === true;
      const key = JSON.stringify([laneId, page.goalId ?? null, page.membersAfter ?? null, page.membersLimit ?? 32,
        page.changedAfter ?? null, page.eventsAfter ?? null, slices]);
      const previous = entries.get(key);
      if (previous?.revision === revision && previous.version === version && (previous.pending
        || (!conditionalRefresh && !slices && revision !== null && monotonicNow() - previous.completedAt < 1800000))) {
        laneShowSummary[previous.pending ? 'joins' : 'reuse']++;
        if (previous.senderRef?.deref() !== sender) laneShowSummary.shared_hits++;
        entries.delete(key); entries.set(key, previous);
        return previous.promise;
      }
      laneShowSummary.misses[revision === null ? 'unknown_revision' : !previous ? 'cold'
        : previous.revision !== revision ? 'revision_changed' : previous.version !== version ? 'version_changed' : 'expired']++;
      if (revision === null) countUnknownRevision();
      // workLanesShow serializes only lane/page inputs onto the one host daemon
      // connection; its reply has no browser-sender field or authorization scope.
      const entry = { revision, version, pending: true, completedAt: null, promise: null, senderRef: new WeakRef(sender) };
      entries.delete(key);
      let request;
      try { request = chatStreamClient.workLanesShow(laneId, page); }
      catch (error) { laneShowError(error, 'sync_throw'); throw error; }
      entry.promise = Promise.resolve(request).then(reply => {
        entry.pending = false;
        entry.completedAt = monotonicNow();
        const validDetail = reply?.type === 'work_lanes.show.ok'
          && typeof reply.detail_revision === 'string' && /^[a-f0-9]{64}$/.test(reply.detail_revision)
          && reply.lane?.lane_id === laneId && reply.projection?.lane_id === laneId;
        const validDelta = conditional && reply?.type === 'work_lanes.show.delta';
        laneShowReply(reply);
        if (!validDetail && !validDelta) laneShowError(reply, 'invalid_full');
        // Reuse is keyed by the inventory pair seen at request start; retain the
        // reply only when its own identity is that same pair.
        const sameIdentity = validDetail && reply.detail_revision === revision && (reply.lane.version ?? null) === version;
        if (entries.get(key) === entry) {
          // A completed slices read is never served again, so it leaves the cache and evicts no reusable page.
          if (conditionalRefresh || slices || revision === null || !sameIdentity) entries.delete(key);
          else { entries.delete(key); entries.set(key, entry); trimLaneShows(entries); }
        }
        return reply;
      }, error => {
        laneShowError(error);
        if (entries.get(key) === entry) entries.delete(key);
        throw error;
      });
      entries.set(key, entry);
      return entry.promise;
    });
    // The lane updates feed: a daemon refusal is the caller's reply, so only a transport failure rejects.
    const laneFeed = (method, channel) => target.handle(channel, (event, request = {}) => {
      if (!authorizeLaneShow(event?.sender)) return Promise.reject(new Error('Lane updates unauthorized'));
      return Promise.resolve(chatStreamClient[method](request || {})).catch(error => {
        if (typeof error?.type === 'string' && error.type.startsWith('work_lanes.updates')) return error;
        throw error;
      });
    });
    laneFeed('workLanesUpdates', 'chat-stream:work-lanes-updates');
    laneFeed('workLanesUpdatesSeen', 'chat-stream:work-lanes-updates-seen');
    target.handle('chat-stream:queued-send-now', (_event, host, sessionName, originalRequestId, optimisticId, expectedSessionGeneration) =>
      command(() => chatStreamClient.queuedSendNow({ host, sessionName, originalRequestId, optimisticId, expectedSessionGeneration })));
    target.handle('chat-stream:interrupt', (_event, host, sessionName, expectedSessionGeneration) =>
      command(() => chatStreamClient.interruptMessage({ host, sessionName, expectedSessionGeneration })));
    target.handle('chat-stream:dismiss-question', (_event, host, sessionName, payload = {}) =>
      command(() => chatStreamClient.dismissQuestion({ host, sessionName, questionKey: payload.questionKey || payload.question_key, text: payload.text })));
    target.handle('chat-stream:rename', (_event, host, sessionName, displayName) => {
      const protectedError = protectedAssistantRenameError(host, sessionName);
      return protectedError || command(() => chatStreamClient.renameSession({ host, sessionName, displayName, source: 'manual' }));
    });
    target.handle('chat-stream:close', (_event, host, sessionName, options) => command(() => chatStreamClient.closeSession({ ...options, host, sessionName })));
    target.handle('chat-stream:kill', (_event, args) => command(() => chatStreamClient.killSessionRpc(args)));
    target.handle('chat-stream:consent-key', (_event,args)=>command(()=>chatStreamClient.consentKey(args||{})));
    target.handle('chat-stream:lifecycle-authority', (_event, args) => command(() => chatStreamClient.lifecycleAuthority(args || {})));
    target.handle('chat-stream:household', async (_event, verb, fields) => {
      try { return { ok: true, reply: await chatStreamClient.householdCommand(verb, fields || {}) }; }
      catch (error) {
        return { ok: false, error_code: householdErrorCode(error), error: normalizeChatStreamError(error) };
      }
    });
    target.handle('chat-stream:upload-blob', (_event, payload) => command(() => {
      const encoded = typeof payload?.dataBase64 === 'string' ? payload.dataBase64 : payload?.data;
      const maxBytes = 25 * 1024 * 1024;
      if (typeof encoded === 'string' && (encoded.length > Math.ceil(maxBytes / 3) * 4 || !/^[A-Za-z0-9+/]*={0,2}$/.test(encoded))) {
        throw new Error('Only JPEG or PNG images up to 25 MiB are supported.');
      }
      const data = typeof encoded === 'string' ? Buffer.from(encoded, 'base64') : Buffer.isBuffer(encoded) ? encoded : Buffer.from(encoded || []);
      if (!data.length || data.length > maxBytes || (typeof encoded === 'string' && data.toString('base64') !== encoded)) {
        throw new Error('Image data is empty, invalid or exceeds 25 MiB.');
      }
      return chatStreamClient.uploadBlob({ ...payload, data, sizeHintBytes: data.length });
    }));
    target.handle('chat-stream:transcribe-blob', async (_event, payload) => {
      try { return { ...(await chatStreamClient.transcribeBlob(payload || {})), ok: true }; }
      catch (error) { return { ok: false, error_code: error?.error_code || error?.code || normalizeChatStreamError(error) }; }
    });
    for (const [channel, call] of [
      ['chat-stream:outbound-commit', payload => chatStreamClient.outboundCommit(payload || {})],
      ['chat-stream:outbound-get', operationId => chatStreamClient.outboundGet(operationId)],
      ['chat-stream:outbound-cancel', operationId => chatStreamClient.outboundCancel(operationId)],
    ]) {
      target.handle(channel, async (_event, arg) => {
        try { return { ...(await call(arg)), ok: true }; }
        catch (error) { return { ok: false, error_code: error?.error_code || error?.code || normalizeChatStreamError(error) }; }
      });
    }
    target.handle('chat-stream:fetch-blob', (_event, blobSha) => fetchBlobReply(chatStreamClient, blobSha));

    registerAssetIpcHandlers(target, chatStreamClient, normalizeChatStreamError, assetPopouts);
    registerScheduleIpcHandlers(target, chatStreamClient, normalizeChatStreamError);
    registerNotificationIpcHandlers(target, chatStreamClient, normalizeChatStreamError);

    target.handle('tmux:kill-session', (_event, host, sessionName) => command(() => chatStreamClient.killSessionRpc({ host, sessionName })));
    target.handle('tmux:set-window-title', (_event, host, sessionName, displayName) => {
      const protectedError = protectedAssistantRenameError(host, sessionName);
      return protectedError || command(() => chatStreamClient.renameSession({ host, sessionName, displayName, source: 'manual' }));
    });
    if (harness) target.handle('harness:force-reconnect', () => { chatStreamClient.forceReconnect('harness'); return { ok: true }; });

    const stopTerminals = registerTerminalIpc(target, CONFIG, chatStreamClient, terminalOptions);

    target.handle('pty:save-image', (_event, base64Data) => {
      try {
        const value = Buffer.from(safeString(base64Data), 'base64');
        const filePath = path.join(os.tmpdir(), 'desktop-paste-' + Date.now() + '.png');
        fs.writeFileSync(filePath, value);
        return { ok: true, path: filePath };
      } catch {
        return resultError('could not save image');
      }
    });

    target.handle('dashboard:list', () => ({ ok: true, boards: [] }));
    target.handle('specs:list', (_event, filter) => command(() => chatStreamClient.specsList(filter)));
    target.handle('specs:get', (_event, id) => command(() => chatStreamClient.specsGet(id)));
    target.handle('specs:drive', (_event, id, options, caller) => command(() => chatStreamClient.specsDrive(id, options, caller)));
    target.handle('specs:capabilities', () => command(() => chatStreamClient.specsCapabilities()));

    // Microphone service ownership stays external to the public desktop.
    target.handle('mic:start-server', () => startMicServer ? startMicServer() : probeMicServer(CONFIG));
    const requestMic = micRequest || createMicRequest(CONFIG);
    target.handle('mic:request', (_event, method, path, body) => requestMic(method, path, body));

    target.on('perf-telemetry:record', (_event, value) => {
      if (telemetry.length >= 1000) telemetry.shift();
      telemetry.push({ at: nowIso(), event: safeString(value && value.event, 'unknown') });
    });
    target.handle('perf-telemetry:state', () => ({
      enabled: false,
      log_path: null,
      buffered_events: telemetry.length,
    }));

    return async () => {
      stopTerminals();
    };
  }

  return { register, publicConfig, telemetry };
}

/**
 * Record handlers into a table: 'invoke' answers, 'send' does not.
 */
function createCollector(table = {}) {
  return {
    table,
    handle(channel, fn) { table[channel] = { mode: 'invoke', handler: fn }; },
    on(channel, fn) { table[channel] = { mode: 'send', handler: fn }; },
  };
}

module.exports = {
  createCcHandlers,
  createCollector,
  WEB_LOCAL,
  WEB_UNSUPPORTED,
  UNIMPLEMENTED,
  UNCALLED,
  PUSH_EVENTS,
  safeString,
  normalizeChatStreamError,
  resultError,
  command,
};
