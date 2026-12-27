'use strict';

const fs = require('fs');
const os = require('os');
const path = require('path');
const crypto = require('node:crypto');
const { execFileSync } = require('node:child_process');
const WebSocket = require('ws');
const perf = require('./perf_telemetry');
const { markCommandTimeout } = require('./command_timeout');
const { validateVoiceAnswers } = require('./voice_answers_meta');
const { runtimeDirectory, desktopRuntimePath } = require('./runtime_paths');
const { OrdinaryRequestQueue, BYPASS, BACKGROUND } = require('./chat_stream_request_queue');
const {
  SOURCE_STATE_TO_UI,
  SCHEDULE_LIFECYCLE_EVENT_SOURCE_STATE,
  projectScheduleRow,
  projectScheduleInventory,
  scheduleLifecycleEventType,
  RECURRING_EDIT_FIELDS,
  projectRecurringRow,
  projectRecurringInventory,
} = require('./schedule_projection');

const DESKTOP_PROTOCOL_RANGE = { min: 2, max: 2 };

const OPERATOR_AUTH_V2_PREFIX = 'pentacle-auth-v2:';
const OPERATOR_AUTH_V2_SCHEME = 'hmac-sha256-v2';
const OPERATOR_AUTH_V2_CLIENT_KIND = 'pentacle';
const OPERATOR_AUTH_V2_WELCOME_TIMEOUT_MS = 5000;
// A normal daemon shutdown is usually shorter than one native turn. Keep its
// current chat view while reconnecting; a persistent outage still surfaces.
const RESTART_RECOVERY_MS = 5000;
// The daemon reads history 8 events a page on one worker shared by every
// client, so a 500-event read is 63 pages. Every tab's read passes through
// here, including tabs still running older script that ask with no limit.
const HISTORY_REQUEST_MAX_EVENTS = 64;
const HISTORY_READ_TIMEOUT_MS = 120000;
const HISTORY_ANSWERS = new Set(['request_stream_events.chunk', 'request_stream_events.ok', 'request_stream_events.error']);
const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const { nullLimits, validatedLimits, limitsHealthFromFrame } = require('./limits_contract');

// Ordinary frames and the shared host cache keep the underlying chat event
// only. Authorized delivery adds the proof back at the reader boundary.
// The daemon keeps these copies of an event's source for its own proofs. No renderer reads
// them, and they are most of a tool result's size.
const UNREAD_RAW_COPIES = ['source_record', 'legacy_input_events', 'tool_content'];

function rendererEvent(event) {
  const raw = event?.raw;
  if (!raw || (!Object.hasOwn(raw, 'thread_origin') && !(raw.assistant_composite === true && Object.hasOwn(raw, 'thread'))
    && !UNREAD_RAW_COPIES.some(key => Object.hasOwn(raw, key)))) return event;
  const safe = { ...raw };
  for (const key of UNREAD_RAW_COPIES) delete safe[key];
  delete safe.thread_origin;
  if (safe.assistant_composite === true) delete safe.thread;
  return { ...event, raw: safe };
}

function operatorAuthError(code) {
  const error = new Error(code);
  error.code = code;
  return error;
}

function decodeBase64Url(value, expectedBytes, code = 'operator_auth_v2_invalid') {
  if (typeof value !== 'string' || !value || value.includes('=') || !/^[A-Za-z0-9_-]+$/.test(value) || value.length % 4 === 1) {
    throw operatorAuthError(code);
  }
  const decoded = Buffer.from(value, 'base64url');
  if (decoded.toString('base64url') !== value || (expectedBytes !== undefined && decoded.length !== expectedBytes)) {
    throw operatorAuthError(code);
  }
  return decoded;
}

function parseDesktopAuthV2Envelope(value) {
  if (typeof value !== 'string' || !value.startsWith(OPERATOR_AUTH_V2_PREFIX)) {
    throw operatorAuthError('operator_auth_v2_invalid');
  }
  let record;
  try {
    record = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(
      decodeBase64Url(value.slice(OPERATOR_AUTH_V2_PREFIX.length)),
    ));
  } catch (_) {
    throw operatorAuthError('operator_auth_v2_invalid');
  }
  if (!record || typeof record !== 'object' || Array.isArray(record)
    || Object.keys(record).sort().join(',') !== 'client_kind,credential_id,proof_key,version'
    || record.version !== 2
    || record.client_kind !== OPERATOR_AUTH_V2_CLIENT_KIND
    || typeof record.credential_id !== 'string'
    || !UUID_PATTERN.test(record.credential_id)) {
    throw operatorAuthError('operator_auth_v2_invalid');
  }
  const proofKey = decodeBase64Url(record.proof_key, 32);
  const canonical = OPERATOR_AUTH_V2_PREFIX + Buffer.from(JSON.stringify({
    client_kind: OPERATOR_AUTH_V2_CLIENT_KIND,
    credential_id: record.credential_id,
    proof_key: proofKey.toString('base64url'),
    version: 2,
  })).toString('base64url');
  if (canonical !== value) throw operatorAuthError('operator_auth_v2_invalid');
  return { credentialId: record.credential_id, proofKey };
}

function localThreadIdentity(stream, credential) {
  const match = typeof stream.url === 'string' && /^ws:\/\/127\.0\.0\.1:([1-9]\d{0,4})\/?$/.exec(stream.url);
  if (!match || Number(match[1]) > 65535 || typeof stream.tokenPath !== 'string') return null;
  const file = stream.tokenPath.replace(/^~\//, () => os.homedir() + '/');
  if (file !== file.trim() || path.resolve(file) !== file) return null;
  return crypto.createHash('sha256')
    .update('pentacle-local-thread-operator-v1\0')
    .update(JSON.stringify([stream.url.replace(/\/$/, ''), file, credential.credentialId]))
    .update(credential.proofKey)
    .digest('hex');
}

function createDesktopAuthV2Hello(credential, welcome) {
  const operator = welcome?.auth?.operator;
  if (!operator || operator.protocol_version !== 2 || operator.scheme !== OPERATOR_AUTH_V2_SCHEME
    || typeof operator.expires_at !== 'number' || !Number.isFinite(operator.expires_at)
    || operator.expires_at <= Date.now() / 1000) {
    throw operatorAuthError('operator_auth_v2_required');
  }
  decodeBase64Url(operator.nonce, 32, 'operator_auth_v2_required');
  const transcript = `pentacle-operator-v2\0chat-streamd\0${operator.nonce}\0${credential.credentialId}\0${OPERATOR_AUTH_V2_CLIENT_KIND}`;
  return {
    scheme: OPERATOR_AUTH_V2_SCHEME,
    credential_id: credential.credentialId,
    proof: crypto.createHmac('sha256', credential.proofKey).update(transcript, 'utf8').digest('base64url'),
  };
}

function assetMessage(type, args) {
  const a = args && typeof args === 'object' ? args : {};
  const payload = { type };
  if (a.stream_id !== undefined) payload.stream_id = a.stream_id;
  if (a.streamId !== undefined) payload.stream_id = a.streamId;
  if (a.host !== undefined) payload.host = a.host;
  if (a.session_name !== undefined) payload.session_name = a.session_name;
  if (a.sessionName !== undefined) payload.session_name = a.sessionName;
  if (a.asset_id !== undefined) payload.asset_id = a.asset_id;
  if (a.expected_revision !== undefined) payload.expected_revision = a.expected_revision;
  if (a.assetId !== undefined) payload.asset_id = a.assetId;
  if (a.spec_id !== undefined) payload.spec_id = a.spec_id;
  if (a.specId !== undefined) payload.spec_id = a.specId;
  if (a.spec_ids !== undefined) payload.spec_ids = a.spec_ids;
  if (a.specIds !== undefined) payload.spec_ids = a.specIds;
  if (a.from_stream_id !== undefined) payload.from_stream_id = a.from_stream_id;
  if (a.fromStreamId !== undefined) payload.from_stream_id = a.fromStreamId;
  if (a.caller_stream_id !== undefined) payload.caller_stream_id = a.caller_stream_id;
  if (a.callerStreamId !== undefined) payload.caller_stream_id = a.callerStreamId;
  if (a.stream_token !== undefined) payload.stream_token = a.stream_token;
  if (a.streamToken !== undefined) payload.stream_token = a.streamToken;
  return payload;
}

function _backoff(attempt) {
  const base = Math.min(30, [1, 2, 5, 10, 30][Math.min(attempt, 4)]);
  const jitter = base * Math.random() * 0.30;
  return (base + jitter) * 1000;
}

// Resolve this host's build SHA from available release metadata:
//  1. an explicit `pentacleBuildSha` in package.json;
//  2. a deployed web release — built with `git archive <sha>`, which has no
//     `.git` and no packaged metadata, so `build-sha.txt` carries the SHA via
//     the `export-subst` rule in `.gitattributes`;
//  3. a source checkout (dev / E2E gate) — fall back to `git rev-parse HEAD`.
// Returns a 40-char lowercase SHA, or '' when none is resolvable.
function resolveBuildSha() {
  const fromPackage = String(require('../package.json').pentacleBuildSha || '').trim();
  if (/^[0-9a-f]{40}$/.test(fromPackage)) return fromPackage;
  try {
    const stamped = fs.readFileSync(path.resolve(__dirname, '..', 'build-sha.txt'), 'utf8').trim();
    if (/^[0-9a-f]{40}$/.test(stamped)) return stamped;
  } catch (_) { /* no export-subst stamp in a source checkout */ }
  try {
    const fromGit = execFileSync('git', ['-C', path.resolve(__dirname, '..'), 'rev-parse', 'HEAD'], {
      encoding: 'utf8',
    }).trim();
    if (/^[0-9a-f]{40}$/.test(fromGit)) return fromGit;
  } catch (_) { /* git unavailable */ }
  return '';
}

class ChatStreamClient {
  #localThreadSession = null;

  constructor() {
    this._ws = null;
    this._cfg = null;
    this._destroyed = false;
    this._reconnectAttempt = 0;
    this._events = [];
    this._drafts = {};
    this._sessions = [];
    this._capabilities = {};
    this._hostedDashboardPolicy = null;
    this._schedules = [];
    this._recurring = [];
    this._limits = nullLimits();
    this._limitsHealth = null;
    this._hostsStats = {};
    // Latest work_lanes.inventory frame; null until a lane-aware daemon sends one.
    this._workLanes = null;
    this._recentLimit = 500;
    // Bound the report/asset read RPCs so an unresponsive daemon yields a
    // visible error instead of an infinite loading spinner (75 KB replies land
    // in ~30 ms; the largest report in the store is ~823 KB). Overridable in
    // tests. See sendCommand(timeoutMs).
    this._assetRpcTimeoutMs = 20000;
    // Bound the spawn-catalog read the same way. A slow-consumer client that is
    // 1011-dropped mid-reply (the daemon inventory-broadcast overflow) never
    // drains its spawn_catalog_get reply, so an unbounded pending would spin the
    // New Chat dialog forever. On expiry the loader's in-flight clears and the
    // request stays retryable. Overridable in tests.
    this._spawnCatalogRpcTimeoutMs = 15000;
    this._pending = new Map();
    this._sendPages = new Map(); // request id -> the page that sent, for results that follow the first.
    this._streamEventChunks = new Map();
    this._unnamedRows = new Set(); // Chats whose history held a row that names none, logged once each.
    this._livenessProbeInFlight = false;
    this._fetchBlobChunks = new Map();
    this._reconnectTimer = null;
    this._restartRecoveryTimer = null;
    this._restartRecoveryPending = false;
    this._welcomeTimer = null;
    this._pendingHandshakeLimitsUpdate = null;
    this._heartbeatTimer = null;
    this._heartbeatMs = 30000;
    this._isAlive = false;
    this.connected = false;
    this._connectionError = null;
    this._stateVersion = 0;
    this._handshakeState = 'idle';
    this._emitFrame = null;
    this._socketGeneration = 0;
    this._buildSha = resolveBuildSha();
    // The connected daemon's checkout SHA, captured from its `welcome` frame;
    // refreshed on every (re)connect, '' until a welcome arrives.
    this._runtimeSha = '';
  }

  init(cfg, emitFrame) {
    this._cfg = cfg || {};
    this._emitFrame = typeof emitFrame === 'function' ? emitFrame : null;
    this._recentLimit = Math.min(500, this._cfg.chatStream?.recentLimit || 500);
    const raw = Number(this._cfg?.chatStream?.heartbeatMs ?? 30000);
    this._heartbeatMs = Math.min(120000, Math.max(5000, Number.isFinite(raw) ? raw : 30000));
    this._connect();
  }

  snapshot({ includeEvents = true } = {}) {
    const connected = this.connected || this._restartRecoveryTimer !== null;
    return {
      connected,
      hostedDashboardPolicy: connected ? this._hostedDashboardPolicy : null,
      ...(connected && this._dashboardVisibility ? { dashboard_visibility: this._dashboardVisibility } : {}),
      error: connected ? null : this._connectionError,
      state_version: this._stateVersion,
      // The cache is bounded across *all* streams. It is not an authoritative
      // transcript snapshot for a renderer: treating a nonempty partial ring as
      // one makes the shared reducer discard a chat's fetched older events.
      // Chat views fetch their own history with requestStreamEvents instead.
      events: includeEvents ? this._events.slice(-500) : [],
      drafts: { ...this._drafts },
      // Inventories contain active sessions. Summary wire rows omit persistence
      // status; preserve any explicit value, including null or closed.
      sessions: this._sessions.map(session => session && typeof session === 'object'
        && !Object.hasOwn(session, 'status') ? { ...session, status: 'open' } : session),
      capabilities: { ...this._capabilities },
      schedules: this._schedules.slice(),
      recurring: this._recurring.slice(),
      limits: validatedLimits(this._limits),
      limits_health: this._limitsHealth,
      hosts_stats: { ...this._hostsStats },
      ...(this._workLanes ? { work_lanes: this._workLanes } : {}),
      // Version info for the Settings footer (issue #13): this host's own build
      // SHA and the connected daemon's checkout SHA. Both ride the snapshot so
      // the renderer reads them from one place.
      build_sha: this._buildSha,
      runtime_sha: this._runtimeSha,
    };
  }

  destroy() {
    this._destroyed = true;
    this._clearRestartRecovery();
    if (this._reconnectTimer) {
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
    }
    this._clearWelcomeTimer();
    if (this._heartbeatTimer) {
      clearInterval(this._heartbeatTimer);
      this._heartbeatTimer = null;
    }
    this._rejectPending('Chat stream client stopped');
    if (this._ws) {
      try { this._ws.terminate(); } catch (_) {}
    }
  }

  forceReconnect(reason) {
    if (this._destroyed) return;
    const ws = this._ws;
    if (!ws) return;
    if (reason) console.log('[ChatStream] forceReconnect:', reason);
    if (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING) {
      // Peer presumed dead, no close frame.
      ws.terminate();
    }
  }

  _readToken() {
    const streamCfg = this._cfg.chatStream || {};
    const inline = String(streamCfg.token || '').trim();
    if (inline) return inline;
    try {
      const tokenPath = path.resolve('~/.config/pentacle-stream/token'.replace(/^~/, os.homedir()));
      return fs.readFileSync(tokenPath, 'utf8').trim();
    } catch (_) {}
    return '';
  }

  _assertNoSymlinkParent(tokenPath) {
    const parsed = path.parse(tokenPath);
    const parentParts = path.relative(parsed.root, path.dirname(tokenPath)).split(path.sep).filter(Boolean);
    let current = parsed.root;
    for (const part of parentParts) {
      current = path.join(current, part);
      if (fs.lstatSync(current).isSymbolicLink()) throw operatorAuthError('operator_auth_v2_private_path_required');
    }
  }

  _windowsPrivateTokenProbe(tokenPath) {
    const script = String.raw`
$ErrorActionPreference = 'Stop'
$tokenPath = [Environment]::GetEnvironmentVariable('PENTACLE_OPERATOR_TOKEN_PATH', 'Process')
if ([string]::IsNullOrWhiteSpace($tokenPath)) { exit 1 }
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
using System.Security.AccessControl;
public static class PentacleAuthHandle {
  [StructLayout(LayoutKind.Sequential)] public struct AttributeTag { public UInt32 Attributes; public UInt32 Tag; }
  [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
  static extern SafeFileHandle CreateFile(string path, UInt32 access, UInt32 share, IntPtr security, UInt32 creation, UInt32 flags, IntPtr template);
  [DllImport("kernel32.dll", SetLastError=true)]
  static extern bool GetFileInformationByHandleEx(SafeFileHandle handle, int type, out AttributeTag info, UInt32 size);
  [DllImport("kernel32.dll", SetLastError=true)]
  static extern UInt32 GetFileType(SafeFileHandle handle);
  [DllImport("advapi32.dll")]
  static extern UInt32 GetSecurityInfo(SafeFileHandle handle, int objectType, UInt32 securityInfo,
    out IntPtr owner, out IntPtr group, out IntPtr dacl, out IntPtr sacl, out IntPtr descriptor);
  [DllImport("advapi32.dll")]
  static extern UInt32 GetSecurityDescriptorLength(IntPtr descriptor);
  [DllImport("kernel32.dll")]
  static extern IntPtr LocalFree(IntPtr memory);
  public static SafeFileHandle OpenNoReparse(string path) {
    SafeFileHandle handle = CreateFile(path, 0x80000000, 0x00000001, IntPtr.Zero, 3, 0x00200080, IntPtr.Zero);
    if (handle.IsInvalid) throw new System.ComponentModel.Win32Exception();
    return handle;
  }
  public static UInt32 AttributesFor(SafeFileHandle handle) {
    AttributeTag info;
    if (!GetFileInformationByHandleEx(handle, 9, out info, (UInt32)Marshal.SizeOf(typeof(AttributeTag)))) throw new System.ComponentModel.Win32Exception();
    return info.Attributes;
  }
  public static bool IsRegularDiskFile(SafeFileHandle handle) { return GetFileType(handle) == 1; }
  public static bool HasOnlyAllowedDacl(SafeFileHandle handle, string currentSid) {
    IntPtr owner, group, dacl, sacl, descriptor;
    UInt32 result = GetSecurityInfo(handle, 1, 0x00000004, out owner, out group, out dacl, out sacl, out descriptor);
    if (result != 0 || descriptor == IntPtr.Zero) return false;
    try {
      UInt32 length = GetSecurityDescriptorLength(descriptor);
      if (length == 0 || length > Int32.MaxValue) return false;
      byte[] bytes = new byte[(int)length];
      Marshal.Copy(descriptor, bytes, 0, bytes.Length);
      RawAcl acl = new RawSecurityDescriptor(bytes, 0).DiscretionaryAcl;
      if (acl == null) return false;
      bool hasCurrentAllow = false;
      foreach (GenericAce ace in acl) {
        QualifiedAce qualified = ace as QualifiedAce;
        if (qualified == null || qualified.AceQualifier != AceQualifier.AccessAllowed) continue;
        string sid = qualified.SecurityIdentifier == null ? null : qualified.SecurityIdentifier.Value;
        if (sid != currentSid && sid != "S-1-5-18" && sid != "S-1-5-32-544") return false;
        if (sid == currentSid) hasCurrentAllow = true;
      }
      return hasCurrentAllow;
    } finally { LocalFree(descriptor); }
  }
}
'@
$handle = [PentacleAuthHandle]::OpenNoReparse($tokenPath)
$stream = [System.IO.FileStream]::new($handle, [System.IO.FileAccess]::Read, 4096, $false)
try {
  if (([PentacleAuthHandle]::AttributesFor($stream.SafeFileHandle) -band 0x400) -ne 0) { exit 1 }
  if (!([PentacleAuthHandle]::IsRegularDiskFile($stream.SafeFileHandle))) { exit 1 }
  $current = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
  if (!([PentacleAuthHandle]::HasOnlyAllowedDacl($stream.SafeFileHandle, $current))) { exit 1 }
  $reader = [System.IO.StreamReader]::new($stream, [System.Text.Encoding]::UTF8, $true, 4096, $true)
  try { [Console]::Out.Write('OK:' + [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($reader.ReadToEnd()))) } finally { $reader.Dispose() }
} finally { $stream.Dispose(); $handle.Dispose() }
`;
    return execFileSync('powershell.exe', [
      '-NoLogo', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-Command', script,
    ], {
      encoding: 'utf8',
      env: { ...process.env, PENTACLE_OPERATOR_TOKEN_PATH: tokenPath },
      windowsHide: true,
      stdio: ['ignore', 'pipe', 'ignore'],
    });
  }

  _readWindowsPrivateToken(tokenPath) {
    try {
      const result = String(this._windowsPrivateTokenProbe(tokenPath) || '').trim();
      const encoded = result.startsWith('OK:') ? result.slice(3) : '';
      if (!encoded || !/^[A-Za-z0-9+/]+={0,2}$/.test(encoded)) throw operatorAuthError('operator_auth_v2_private_path_required');
      const token = Buffer.from(encoded, 'base64');
      if (token.toString('base64') !== encoded) throw operatorAuthError('operator_auth_v2_private_path_required');
      return token.toString('utf8').trim();
    } catch (error) {
      if (error?.code === 'operator_auth_v2_private_path_required') throw error;
      throw operatorAuthError('operator_auth_v2_private_path_required');
    }
  }

  _readPrivateToken(tokenPath, privacy) {
    const resolved = path.resolve(String(tokenPath).replace(/^~/, os.homedir()));
    let before;
    try {
      before = fs.lstatSync(resolved);
    } catch (error) {
      if (error?.code === 'ENOENT') return '';
      throw operatorAuthError('operator_auth_v2_private_path_required');
    }
    if (process.platform === 'win32') return this._readWindowsPrivateToken(resolved);
    let descriptor;
    try {
      if (!before.isFile() || before.isSymbolicLink()) throw operatorAuthError('operator_auth_v2_private_path_required');
      this._assertNoSymlinkParent(resolved);
      descriptor = fs.openSync(resolved, fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW || 0));
      const opened = fs.fstatSync(descriptor);
      if (!opened.isFile() || opened.dev !== before.dev || opened.ino !== before.ino) {
        throw operatorAuthError('operator_auth_v2_private_path_required');
      }
      const mode = opened.mode & 0o777;
      const uid = typeof process.getuid === 'function' ? process.getuid() : undefined;
      const parent = fs.realpathSync(path.dirname(resolved));
      const directory = fs.statSync(parent);
      if (mode !== 0o600 || (uid !== undefined && opened.uid !== uid) || directory.mode & 0o077) {
        throw operatorAuthError('operator_auth_v2_private_path_required');
      }
      const after = fs.lstatSync(resolved);
      if (!after.isFile() || after.isSymbolicLink() || after.dev !== opened.dev || after.ino !== opened.ino) {
        throw operatorAuthError('operator_auth_v2_private_path_required');
      }
      // Local Threads requires a single private file in an owner-only directory.
      // Ordinary Chat keeps its existing credential policy on every platform.
      if (privacy) {
        privacy.localThreads = uid !== undefined && parent === path.dirname(resolved)
          && directory.uid === uid && (directory.mode & 0o7777) === 0o700
          && (opened.mode & 0o7777) === 0o600 && opened.nlink === 1 && after.nlink === 1;
      }
      return fs.readFileSync(descriptor, 'utf8').trim();
    } catch (error) {
      if (error?.code === 'operator_auth_v2_private_path_required') throw error;
      throw operatorAuthError('operator_auth_v2_private_path_required');
    } finally {
      if (descriptor !== undefined) {
        try { fs.closeSync(descriptor); } catch (_) {}
      }
    }
  }

  _authMaterial() {
    const streamCfg = this._cfg?.chatStream || {};
    const inline = String(streamCfg.token || '').trim();
    const explicitTokenPath = String(streamCfg.tokenPath || '').trim();
    let value = inline;
    let privacy = null;
    if (!value && explicitTokenPath) {
      privacy = {};
      value = this._readPrivateToken(explicitTokenPath, privacy);
    } else if (!value) {
      value = this._readToken();
    }
    if (value.startsWith(OPERATOR_AUTH_V2_PREFIX)) {
      if (!privacy) throw operatorAuthError('operator_auth_v2_private_path_required');
      const credential = parseDesktopAuthV2Envelope(value);
      const identity = privacy.localThreads ? localThreadIdentity(streamCfg, credential) : null;
      return { kind: 'v2', credential, identity };
    }
    return { kind: 'v1', token: value };
  }

  localThreadOperator() {
    const session = this.#localThreadSession;
    if (!session || this._destroyed || !this.connected || this._handshakeState !== 'ready'
      || session.ws !== this._ws || session.ws.readyState !== WebSocket.OPEN) return null;
    try {
      const stream = this._cfg?.chatStream;
      if (typeof stream?.tokenPath === 'string' && stream.tokenPath.trim()
        && this._authMaterial().identity === session.operator.identity) return session.operator;
    } catch (_) { /* A missing or unsafe credential revokes only local Threads. */ }
    // Restoring the file cannot revive an old socket's authority.
    this.#localThreadSession = null;
    return null;
  }

  _helloPayload(welcome, material = this._authMaterial()) {
    // include_subagents:true so the client receives nested/hidden sessions
    // alongside default ones; the renderer's sidebar filter relies on having
    // visibility metadata for every tmux session chat_streamd knows about.
    // events_mode:'summary' opts out of the hello-time recent-events bundle
    // (up to recent_limit per stream × every stream); per-stream events are
    // fetched on demand via requestStreamEvents when chat view opens.
    const payload = {
      type: 'hello',
      client: 'pentacle',
      capabilities: { assistant_composite_v1: this._cfg?.features?.chatUi === true, work_lanes_v1: true, work_lane_updates_v1: true },
      build_sha: this._buildSha,
      subscribe: this._helloSubscribePayload(),
    };
    if (material.kind === 'v2') {
      payload.auth_v2 = createDesktopAuthV2Hello(material.credential, welcome);
    } else if (material.token) {
      payload.token = material.token;
    }
    return payload;
  }

  _helloSubscribePayload() {
    const cfg = this._cfg || {};
    const chatStream = cfg.chatStream || {};
    const subscribe = { include_subagents: true, events_mode: 'summary' };
    const localHostId = chatStream.hostMap && chatStream.hostMap.local;

    if (chatStream.openedByLocal === true && localHostId) {
      subscribe.opened_by_host_ids = [localHostId];
    }
    if (chatStream.snapshot === false) subscribe.snapshot = false;

    const excludeEventTypes = [];
    if (cfg.features && cfg.features.usage === false) {
      excludeEventTypes.push('limits.update');
    }
    if (excludeEventTypes.length > 0) {
      subscribe.exclude_event_types = excludeEventTypes;
    }

    if (!subscribe.opened_by_host_ids && !subscribe.exclude_event_types && subscribe.snapshot !== false) {
      return { all: true, include_subagents: true, events_mode: 'summary' };
    }
    return subscribe;
  }

  _requestId(prefix) {
    return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  }

  _rejectPending(errorMessage) {
    this._ordinaryRequests?.close();
    this._ordinaryRequests = null;
    for (const [requestId, pending] of this._pending.entries()) {
      this._streamEventChunks.delete(requestId);
      pending.reject({
        type: `${pending.prefix}.error`,
        request_id: requestId,
        error: errorMessage,
      });
    }
    this._pending.clear();
  }

  _handleFetchBlobChunk(msg) {
    if (!msg || msg.type !== 'fetch_blob.chunk' || typeof msg.request_id !== 'string') return false;
    const requestId = msg.request_id;
    if (!this._pending.has(requestId) || this._pending.get(requestId).expired) return true;
    const entry = this._fetchBlobChunks.get(requestId) || {
      blob_sha: msg.blob_sha,
      size_bytes: msg.size_bytes,
      chunks: [],
    };
    if (typeof msg.content_b64 === 'string') entry.chunks.push(msg.content_b64);
    if (msg.blob_sha) entry.blob_sha = msg.blob_sha;
    if (Number.isFinite(Number(msg.size_bytes))) entry.size_bytes = Number(msg.size_bytes);
    this._fetchBlobChunks.set(requestId, entry);
    return true;
  }

  // One frame of a history page: it names the chat, and no row of it names another one.
  // No sequence stands for two rows or lies outside the part that was asked for, and
  // all frames of a read are of one session generation. The same row may be repeated.
  _historyAnswerFits(read, msg) {
    if (msg.stream_id !== read.stream_id) return false;
    const { before, generation, answer } = read.history;
    const answered = msg.session_generation || null;
    if ((answer.frames++ && answered !== answer.generation) || (generation && answered && answered !== generation)) return false;
    answer.generation = answered;
    return (Array.isArray(msg.events) ? msg.events : []).every(event => {
      const seq = event?.daemon_seq, row = JSON.stringify([event?.kind, event?.message_id ?? null]);
      if ((event?.stream_id || read.stream_id) !== read.stream_id || !Number.isSafeInteger(seq) || seq >= before
        || (answer.seen.get(seq) ?? row) !== row) return false;
      answer.seen.set(seq, row);
      return true;
    });
  }

  _handleCommandResponse(msg) {
    const asked = this._pending.get(msg?.request_id);
    const read = asked?.prefix === 'request_stream_events' ? asked : null;
    if (read || String(msg?.type || '').startsWith('request_stream_events.')) {
      // A history answer belongs to the one read that asked for it, and that read
      // takes nothing else. One with a spent, unknown or missing id, of another
      // kind or for another chat, goes nowhere.
      if (!read || !HISTORY_ANSWERS.has(msg.type) || (msg.stream_id != null && msg.stream_id !== read.stream_id)) return true;
      if (!read.expired && msg.type !== 'request_stream_events.error' && !this._historyAnswerFits(read, msg)) {
        console.warn('[ChatStream] history answer does not fit its read:', read.stream_id);
        read.fail({ type: 'request_stream_events.error', request_id: msg.request_id, error: 'history_answer_mismatch' },
          msg.type === 'request_stream_events.ok');
        return true;
      }
    }
    if (msg?.type === 'request_stream_events.chunk') {
      if (read.expired) return true;
      const chunks = this._streamEventChunks.get(msg.request_id) || [];
      if (Array.isArray(msg.events)) chunks.push(...msg.events);
      this._streamEventChunks.set(msg.request_id, chunks);
      return true;
    }
    if (!msg || typeof msg.request_id !== 'string') return false;
    const type = String(msg.type || '');
    const pending = this._pending.get(msg.request_id);
    // `close` replies with `close.already_closed` (success) or an honest
    // `close.failed` (row left open); both must settle the pending promise.
    const isSendReceipt = type === 'send.result' || type === 'send.indeterminate';
    const isOk = type.endsWith('.ok') || type.endsWith('.already_closed') || isSendReceipt
      || (type === 'work_lanes.show.delta' && pending?.prefix === 'work_lanes.show');
    const isError = type.endsWith('.error') || type.endsWith('.failed');
    if (!isOk && !isError) return false;
    const upload = this._uploadRefusals?.get(msg.request_id);
    if (isError && upload) upload.error = msg;
    if (!pending) return false;
    if (pending.prefix === 'send.receipt.get' && !['send.receipt.get.ok', 'send.receipt.get.error'].includes(type)) {
      if (isSendReceipt) { this._forwardFrame(msg, pending.deliver); return true; }
      return false;
    }
    if (isError && pending.retry?.(msg)) return true;
    this._pending.delete(msg.request_id);
    if (type === 'request_stream_events.ok') {
      const chunks = this._streamEventChunks.get(msg.request_id);
      this._streamEventChunks.delete(msg.request_id);
      if (chunks?.length) msg.events = [...chunks, ...(Array.isArray(msg.events) ? msg.events : [])];
    }
    if (type === 'fetch_blob.ok') {
      const chunks = this._fetchBlobChunks.get(msg.request_id);
      if (chunks) {
        this._fetchBlobChunks.delete(msg.request_id);
        // Each daemon frame is independently base64-encoded and may end in
        // padding. Concatenating those strings makes atob stop at the first
        // frame; join the decoded bytes, then encode the complete blob once.
        if (!msg.content_b64) msg.content_b64 = Buffer.concat(chunks.chunks.map((part) => Buffer.from(part, 'base64'))).toString('base64');
        if (!msg.blob_sha && chunks.blob_sha) msg.blob_sha = chunks.blob_sha;
        if (!msg.size_bytes && Number.isFinite(chunks.size_bytes)) msg.size_bytes = chunks.size_bytes;
      }
    }
    if (isSendReceipt) this._forwardFrame(msg, pending.deliver);
    if (isError) {
      this._streamEventChunks.delete(msg.request_id);
      this._fetchBlobChunks.delete(msg.request_id);
      pending.reject(msg);
    } else {
      const session = msg.session || msg;
      const resolved = type === 'spawn.ok' && msg.state
        ? { ...session, state: msg.state } : session;
      pending.resolve(pending.rawResponse ? msg : resolved);
    }
    return true;
  }

  sendCommand(payload, prefix, options = {}) {
    const ws = this._ws;
    if (!this.connected || !ws || ws.readyState !== WebSocket.OPEN) {
      return Promise.reject({ type: `${prefix}.error`, error: prefix === 'send' && this._restartRecoveryTimer !== null
        ? 'Stream disconnected' : 'Chat stream is not connected' });
    }
    // Phase 5 (desktop_chat_ui_mobile_parity): let the caller OWN the request_id
    // so the renderer's optimistic reducer can correlate send.result frames back
    // to its optimistic_id. Backward-compatible: absent → main generates one as
    // before, so every legacy caller (and existing tests) is unchanged.
    const request_id = (options && typeof options.requestId === 'string' && options.requestId)
      ? options.requestId
      : this._requestId(prefix);
    if (this._pending.has(request_id)) {
      return Promise.reject({ type: `${prefix}.error`, request_id, error: 'Request is already pending' });
    }
    // A finite timeoutMs bounds the pending promise so a daemon that never
    // sends a matching reply (dropped/mismatched frame, unresponsive satellite,
    // a handler that raises before replying) surfaces a rejection the caller
    // can render — instead of hanging the pending forever (the report/asset tab
    // "loading spinner that never resolves"). The timer is cleared on any
    // settle (reply via _handleReply, disconnect via _rejectPending, or the
    // send throw below), so it never fires against an already-resolved request.
    const timeoutMs = Number.isFinite(options?.timeoutMs) && options.timeoutMs > 0
      ? options.timeoutMs : null;
    const ordinary = !BYPASS.has(payload.type);
    if (ordinary && (!Object.hasOwn(this, '_ordinaryRequests') || !this._ordinaryRequests)) {
      this._ordinaryRequests = new OrdinaryRequestQueue();
    }
    const queue = ordinary ? this._ordinaryRequests : null;
    const sendWire = payload.type === 'send' ? JSON.stringify({ ...payload, request_id }) : null;
    const generation = this._socketGeneration;
    return new Promise((resolve, reject) => {
      let timer = null, retryTimer = null, graceTimer = null, retries = 0;
      const clear = () => {
        for (const handle of [timer, retryTimer, graceTimer]) if (handle) clearTimeout(handle);
        timer = retryTimer = graceTimer = null;
      };
      const release = () => { if (queue) queue.release(job); };
      const retryDiagnostic = outcome => {
        if (sendWire && retries) console.info('[client_send_retry]', {
          subsystem: 'client_send_retry',
          bug_ref: 'spec_pentacle__daemon_send_latency_dashboard_outage_2026_10_28',
          request_id, optimistic_id: payload.optimistic_id || payload.msg_id,
          attempt: retries + 1, outcome,
        });
      };
      const settleResolve = value => { clear(); release(); retryDiagnostic('resolved'); resolve(value); };
      const settleReject = error => { clear(); release(); retryDiagnostic('rejected'); reject(error); };
      const pending = {
        prefix, resolve: settleResolve, reject: settleReject, expired: false, stream_id: payload.stream_id,
        rawResponse: options?.rawResponse === true,
        deliver: options?.deliver,
      };
      if (prefix === 'send' && options?.deliver) {
        this._sendPages.set(request_id, options.deliver);
        if (this._sendPages.size > this._recentLimit) this._sendPages.delete(this._sendPages.keys().next().value);
      }
      const beginAnswer = () => {
        if (prefix === 'request_stream_events') pending.history = { before: payload.before_daemon_seq ?? Infinity,
          generation: payload.generation, answer: { frames: 0, generation: null, seen: new Map() } };
      };
      beginAnswer();
      pending.fail = (error, ended) => {
        if (this._pending.get(request_id) !== pending) return;
        pending.expired = true;
        if (retryTimer) { clearTimeout(retryTimer); retryTimer = null; }
        this._streamEventChunks.delete(request_id);
        this._fetchBlobChunks.delete(request_id);
        if (queue && job.state === 'active' && !ended) {
          // A failed caller says nothing about the daemon's credit. Keep a
          // bounded tombstone, without dropping the shared web-host socket.
          if (timer) { clearTimeout(timer); timer = null; }
          reject(error);
          graceTimer = setTimeout(() => {
            if (this._pending.get(request_id) !== pending) return;
            this._pending.delete(request_id);
            release();
          }, 60000);
          graceTimer.unref?.();
        } else {
          this._pending.delete(request_id);
          settleReject(error);
        }
      };
      const timeout = () => {
        if (this._pending.get(request_id) !== pending) return;
        const error = { type: `${prefix}.error`, request_id, error: 'timed_out',
          message: `${prefix} timed out after ${timeoutMs || 30000}ms` };
        markCommandTimeout(error, this, ws, generation);
        pending.fail(error);
      };
      const armQueueTimeout = () => { if (!timeoutMs) { timer = setTimeout(timeout, 30000); timer.unref?.(); } };
      const job = { bytes: Buffer.byteLength(sendWire || JSON.stringify({ ...payload, request_id })),
        background: BACKGROUND.has(payload.type), state: 'new', run: () => {
          if (!timeoutMs && timer) { clearTimeout(timer); timer = null; }
          try {
            if (ws !== this._ws || !this.connected || ws.readyState !== WebSocket.OPEN
              || (sendWire && generation !== this._socketGeneration)) throw Error('Stream disconnected');
            options.beforeSend?.();
            retryDiagnostic('dispatch');
            ws.send(sendWire || JSON.stringify({ ...payload, request_id }));
          } catch (e) {
            this._pending.delete(request_id);
            settleReject(e?.error_code ? e : { type: `${prefix}.error`, request_id, error: e.message || String(e) });
          }
        } };
      const enqueue = () => {
        if (this._pending.get(request_id) !== pending || pending.expired) return;
        const error = queue.add(job);
        if (error) {
          this._pending.delete(request_id);
          settleReject({ type: `${prefix}.error`, request_id, error });
        }
      };
      pending.retry = error => {
        if (pending.expired || retries || error.error_code !== 'server_overloaded' || error.retryable !== true
          || ws !== this._ws || this._pending.get(request_id) !== pending) return false;
        const refusedSend = sendWire && error.type === 'send.error'
          && !error.action_committed && !error.confirmation_pending && !error.provider_queued
          && !error.do_not_resubmit && !error.accepted && !('state' in error) && !('delivery' in error);
        const refusedRead = queue && (BACKGROUND.has(payload.type) || payload.type === 'upload_blob_init');
        if (!refusedSend && !refusedRead) return false;
        retries++;
        release();
        beginAnswer();
        this._streamEventChunks.delete(request_id);
        this._fetchBlobChunks.delete(request_id);
        if (queue) armQueueTimeout();
        retryDiagnostic('scheduled');
        retryTimer = setTimeout(() => {
          retryTimer = null;
          if (this._pending.get(request_id) !== pending || pending.expired) return;
          if (queue) enqueue();
          else job.run(); // Send keeps its independent bypass lane.
        }, 250);
        retryTimer.unref?.();
        return true;
      };
      // Correlation is installed before queueing, including a waiting final
      // upload chunk. An earlier nonfinal refusal must cancel that job.
      this._pending.set(request_id, pending);
      if (timeoutMs) { timer = setTimeout(timeout, timeoutMs); timer.unref?.(); }
      else if (queue) armQueueTimeout();
      if (queue) enqueue();
      else job.run();
    });
  }

  spawnSession({ host, provider, account, model, effort, spawnProfile, catalogVersion, resolutionSource, openedByHostId, objective, initialPrompt, idempotencyKey } = {}) {
    const payload = { type: 'spawn', host, provider };
    // A desktop manual spawn is always a complete, daemon-validated tuple.
    // Keep legacy agent-orch callers working by only adding the V2 fields when
    // the caller supplies the desktop profile.
    if (spawnProfile) {
      payload.schema = 'SpawnRequestV2';
      payload.spawn_profile = spawnProfile;
      payload.model = model;
      payload.effort = effort;
      payload.catalog_version = catalogVersion;
      payload.resolution_source = resolutionSource;
    }
    if (openedByHostId) payload.opened_by_host_id = openedByHostId;
    if (objective !== undefined) payload.objective = objective;
    if (initialPrompt !== undefined) payload.initial_prompt = initialPrompt;
    if (idempotencyKey !== undefined) payload.idempotency_key = idempotencyKey;
    if (account !== undefined) payload.account = account;
    return this.sendCommand(payload, 'spawn');
  }

  getSpawnCatalog() {
    return this.sendCommand({ type: 'spawn_catalog_get' }, 'spawn_catalog_get', { timeoutMs: this._spawnCatalogRpcTimeoutMs });
  }

  getProviderAccounts() {
    return this.sendCommand({ type: 'account', action: 'status' }, 'account');
  }

  sendMessage({ host, sessionName, streamId, text, requestId, optimisticId, attachments, meta, replyToMessageId, replyToQuestionId, expectedChat, urgent } = {}, deliver = undefined) {
    // requestId (optional) flows through to sendCommand so a renderer-owned
    // optimistic send_id is used on the wire. Absent → legacy main-generated id.
    const targetId = streamId || `${host}:${sessionName}`;
    const session = this._sessions.find(item => item.stream_id === targetId);
    const composite = session?.session_kind === 'assistant_composite';
    if (composite && (typeof optimisticId !== 'string' || !optimisticId)) {
      return Promise.reject(new Error('Composite input requires a stable message ID'));
    }
    const payload = composite
      ? { type: 'send', stream_id: targetId, message: text, msg_id: optimisticId }
      : { type: 'send', host, session_name: sessionName, text };
    if (composite && session.capabilities?.thread_home_v2 === true) payload.thread_home_v2 = true;
    if (composite && session.capabilities?.protected_home_v1 === true) payload.protected_home_v1 = true;
    if (!composite && typeof optimisticId === 'string' && optimisticId) payload.optimistic_id = optimisticId;
    // Intentional lower-level agent callers may request one guarded Escape.
    // Operator IPC drops urgency; the composite branch never carries it.
    if (!composite && urgent === true) payload.urgent = true;
    // The daemon refuses the message unless this session still is the thread's Chat.
    if (!composite && expectedChat) payload.expected_chat = { thread_id: expectedChat.thread_id, generation: expectedChat.generation };
    if (Array.isArray(attachments) && attachments.length > 0) payload.attachments = attachments;
    if (typeof replyToMessageId === 'string' && replyToMessageId) payload.reply_to_message_id = replyToMessageId;
    if (typeof replyToQuestionId === 'string' && replyToQuestionId) payload.reply_to_question_id = replyToQuestionId;
    if (meta?.voice && Number.isFinite(meta.voice.duration_s) && meta.voice.duration_s > 0 && meta.voice.duration_s <= 300) {
      payload.meta = { voice: { duration_s: meta.voice.duration_s } };
    }
    const va = validateVoiceAnswers(meta?.voice_answers);
    if (meta && Object.hasOwn(meta, 'voice_answers') && !va) {
      return Promise.resolve({ ok: false, error_code: 'voice_answers_invalid', error: 'Voice answers binding is invalid' });
    }
    if (va) payload.meta = { ...(payload.meta || {}), voice_answers: va };
    this.noteInteraction();
    return this.sendCommand(
      payload,
      'send',
      { requestId, deliver },
    );
  }

  getSendReceipt({ streamId, requestId, originalRequest } = {}, deliver = undefined) {
    return this.sendCommand({ type: 'send.receipt.get', to_stream_id: streamId,
      ...(originalRequest ? { original_request: originalRequest } : {}) },
    'send.receipt.get', { requestId, rawResponse: true, deliver });
  }

  // The wire id is the host's own: a page's id could let a late answer settle another page's request.
  // A retry stays cheap because the service caches transcripts by audio.
  async transcribeBlob({ request_id, blob_sha, mime } = {}) {
    const reply = await this.sendCommand({ type: 'transcribe_blob', blob_sha, mime }, 'transcribe_blob', { timeoutMs: 120000 });
    return request_id ? { ...reply, request_id } : reply;
  }

  // Committed outbound send (docs/committed-outbound-send.md). A daemon that
  // does not advertise outbound_commit_v1 gets no frame: the caller keeps its own path.
  outboundCommit({ voice_operation, send_mandate } = {}) {
    if (this._capabilities.outbound_commit_v1 !== true) return Promise.reject({ error_code: 'unsupported' });
    return this.sendCommand({ type: 'outbound.commit', voice_operation, send_mandate }, 'outbound.commit');
  }

  outboundGet(operationId) {
    return this.sendCommand({ type: 'outbound.get', operation_id: operationId }, 'outbound.get');
  }

  outboundCancel(operationId) {
    return this.sendCommand({ type: 'outbound.cancel', operation_id: operationId }, 'outbound.cancel');
  }

  async uploadBlob({ data, sizeHintBytes, requestId, timeoutMs = 120000 } = {}) {
    const buffer = Buffer.isBuffer(data) ? data : Buffer.from(data || []);
    const uploadRequestId = typeof requestId === 'string' && requestId ? requestId : this._requestId('upload');
    await this.sendCommand(
      { type: 'upload_blob_init', size_hint_bytes: Number.isFinite(Number(sizeHintBytes)) ? Number(sizeHintBytes) : buffer.length },
      'upload_blob.init',
      { requestId: uploadRequestId, timeoutMs: Math.min(timeoutMs, 30000) },
    );
    // The daemon accepts at most 1 MiB of decoded bytes per chunk and answers
    // only the final one. Send nonfinal frames directly on the same socket;
    // awaiting each as an RPC would hang forever. Register the final reply via
    // sendCommand so disconnect or a lost final response remains a visible error.
    if (!Object.hasOwn(this, '_uploadRefusals')) this._uploadRefusals = new Map();
    const upload = { error: null };
    this._uploadRefusals.set(uploadRequestId, upload);
    try {
      const chunkBytes = 1024 * 1024;
      const ws = this._ws;
      for (let offset = 0; offset + chunkBytes < buffer.length; offset += chunkBytes) {
        if (upload.error) throw upload.error;
        if (!this.connected || ws !== this._ws || ws?.readyState !== WebSocket.OPEN) {
          throw new Error('Chat stream disconnected during image upload');
        }
        ws.send(JSON.stringify({
          type: 'upload_blob_chunk', request_id: uploadRequestId,
          data_b64: buffer.subarray(offset, offset + chunkBytes).toString('base64'), final: false,
        }));
      }
      const finalOffset = buffer.length > 0 ? Math.floor((buffer.length - 1) / chunkBytes) * chunkBytes : 0;
      const receipt = await this.sendCommand(
        { type: 'upload_blob_chunk', data_b64: buffer.subarray(finalOffset).toString('base64'), final: true },
        'upload_blob', { requestId: uploadRequestId, timeoutMs,
          beforeSend: () => { if (upload.error) throw upload.error; } },
      );
      if (upload.error) throw upload.error;
      if (receipt.blob_sha !== crypto.createHash('sha256').update(buffer).digest('hex')) {
        throw new Error('Image upload could not be verified. Try sending again.');
      }
      return receipt;
    } finally {
      if (this._uploadRefusals.get(uploadRequestId) === upload) this._uploadRefusals.delete(uploadRequestId);
    }
  }

  fetchBlob({ blobSha, requestId } = {}) {
    return this.sendCommand(
      { type: 'fetch_blob', blob_sha: String(blobSha || '') },
      'fetch_blob',
      { requestId },
    );
  }

  // B3 (chat_send_turn_lifecycle_batch2): interrupt the RUNNING turn for a
  // session (daemon injects Escape into the agent pane — the ESC-in-terminal
  // equivalent). msg_id is optional; the desktop chat send path does not carry
  // one, so the interrupt is driven purely by host+session.
  interruptMessage({ host, sessionName, msgId, expectedSessionGeneration } = {}) {
    const payload = { type: 'send.interrupt', host, session_name: sessionName };
    if (typeof msgId === 'number' && Number.isFinite(msgId)) payload.msg_id = msgId;
    if (typeof expectedSessionGeneration === 'string' && expectedSessionGeneration) {
      payload.expected_session_generation = expectedSessionGeneration;
    }
    return this.sendCommand(payload, 'send.interrupt').catch((error) => {
      // The daemon uses `error_code`; the IPC command wrapper forwards `code`.
      if (error && typeof error === 'object' && error.error_code && !error.code) {
        throw { ...error, code: error.error_code };
      }
      throw error;
    });
  }

  queuedSendNow({ host, sessionName, originalRequestId, optimisticId, expectedSessionGeneration } = {}) {
    if (![originalRequestId, optimisticId, expectedSessionGeneration].every(value => typeof value === 'string' && value)) {
      return Promise.reject(new Error('Selected queued identity required'));
    }
    const requestId = 'queued-now-' + crypto.createHash('sha256')
      .update(JSON.stringify([host, sessionName, expectedSessionGeneration, originalRequestId])).digest('hex');
    return this.sendCommand({ type: 'send.interrupt', host, session_name: sessionName,
      expected_session_generation: expectedSessionGeneration,
      queued_send_now: { original_request_id: originalRequestId, optimistic_id: optimisticId } },
      'send.interrupt', { requestId, timeoutMs: 15000 });
  }

  // Settle an agent-asked question (claude AskUserQuestion selector). Optional
  // text is the shared-builder answer message; absent text is Cancel-only.
  dismissQuestion({ host, sessionName, questionKey, text } = {}) {
    const payload = {
      type: 'question.dismiss',
      host,
      session_name: sessionName,
      question_key: questionKey,
    };
    if (text !== undefined) payload.text = text;
    return this.sendCommand(payload, 'question.dismiss');
  }

  renameSession({ host, sessionName, displayName, source } = {}) {
    const payload = { type: 'rename', host, session_name: sessionName, display_name: displayName };
    if (source) payload.source = source;
    return this.sendCommand(payload, 'rename');
  }

  async scheduleGet(scheduleId) {
    const reply = await this.sendCommand(
      { type: 'schedule.get', schedule_id: String(scheduleId || '') },
      'schedule',
    );
    const raw = reply?.schedule || reply;
    let schedule = projectScheduleRow(raw, { includePrompt: true, applyTerminalGrace: false });
    if (schedule.initial_prompt_blob_sha && !schedule.initial_prompt_b64) {
      const blob = await this.fetchBlob({ blobSha: schedule.initial_prompt_blob_sha });
      if (typeof blob?.content_b64 !== 'string') {
        throw new Error('schedule_prompt_blob_missing_content');
      }
      schedule = { ...schedule, initial_prompt_b64: blob.content_b64, prompt_storage: 'blob' };
    }
    return reply?.schedule ? { ...reply, schedule } : schedule;
  }

  async scheduleCancel(scheduleId) {
    const reply = await this.sendCommand(
      { type: 'schedule.cancel', schedule_id: String(scheduleId || '') },
      'schedule',
      { requestId: crypto.randomUUID() },
    );
    return this._projectScheduleReply(reply);
  }

  async scheduleRun(scheduleId) {
    const reply = await this.sendCommand(
      { type: 'schedule.run', schedule_id: String(scheduleId || '') },
      'schedule',
      { requestId: crypto.randomUUID() },
    );
    return this._projectScheduleReply(reply);
  }

  async scheduleReschedule(scheduleId, firesAtUtc) {
    const reply = await this.sendCommand({
      type: 'schedule.reschedule',
      schedule_id: String(scheduleId || ''),
      fires_at_utc: String(firesAtUtc || ''),
    }, 'schedule', { requestId: crypto.randomUUID() });
    return this._projectScheduleReply(reply);
  }

  // Recurring rules: the app may pause, resume and edit (create, run and delete stay CLI-only).
  async _recurringCommand(verb, recurringId, fields = {}) {
    const reply = await this.sendCommand({
      type: `schedule.recurring.${verb}`, recurring_id: String(recurringId || ''), ...fields,
    }, 'schedule', { requestId: crypto.randomUUID() });
    const recurring = projectRecurringRow(reply?.recurring);
    return recurring ? { ...reply, recurring } : reply;
  }

  recurringGet(recurringId) { return this._recurringCommand('get', recurringId); }

  recurringPause(recurringId) { return this._recurringCommand('pause', recurringId); }

  recurringResume(recurringId) { return this._recurringCommand('resume', recurringId); }

  recurringUpdate(recurringId, fields) {
    const allowed = {};
    for (const key of RECURRING_EDIT_FIELDS) {
      if (fields && fields[key] !== undefined && fields[key] !== null) allowed[key] = fields[key];
    }
    return this._recurringCommand('update', recurringId, allowed);
  }

  closeSession({ host, sessionName, operatorConfirm, operator_confirm, force }) {
    const payload = { type: 'close', host, session_name: sessionName };
    // operator_confirm must be opt-in from the caller, not defaulted here —
    // the daemon's _close_identity_check assumes the desktop trash-button
    // is the only operator-of-last-resort surface among pentacle callers.
    if (operatorConfirm === true || operator_confirm === true) payload.operator_confirm = true;
    if (force === true) payload.force = true;
    return this.sendCommand(payload, 'close');
  }

  consentKey({action, credentialId, requestId, offerId} = {}) {
    if (!['devices','offer','host_status','cancel'].includes(action)) throw new Error('Unsupported setup action');
    const payload={type:`consent_key.${action}`};
    if(action==='offer') {payload.credential_id=String(credentialId||'');payload.offer_request_id=String(requestId||crypto.randomUUID());}
    if(action==='host_status'||action==='cancel')payload.offer_id=String(offerId||'');
    return this.sendCommand(payload,'consent_key',{requestId:crypto.randomUUID()});
  }

  // Operator designate/revoke of fleet lifecycle authority. The daemon derives
  // the actor from this connection's operator credential; the target
  // generation and grant revision are read back fresh and re-checked in the
  // daemon's mutation transaction.
  async lifecycleAuthority({ action, targetStreamId, reason, requestId } = {}) {
    if (action === 'consent-status') {
      return this.sendCommand({type: 'consent.status', intent_id: String(requestId || '')}, 'consent.status');
    }
    const inspect = { type: 'assistant.lifecycle', action: 'inspect' };
    if (targetStreamId) inspect.target_stream_id = String(targetStreamId);
    const current = await this.sendCommand(inspect, 'assistant.lifecycle');
    if (action === 'inspect') return current;
    if (action !== 'designate' && action !== 'revoke') {
      throw { type: 'assistant.lifecycle.error', error: 'unsupported lifecycle action' };
    }
    const payload = {
      type: 'assistant.lifecycle', action, reason: String(reason || ''),
      expected_revision: Number(current?.grant?.revision || 0),
    };
    if (action === 'designate') {
      payload.target_stream_id = String(targetStreamId || '');
      payload.target_generation = String(current?.target?.session_generation || '');
    }
    return this.sendCommand(payload, 'assistant.lifecycle', { requestId: crypto.randomUUID() });
  }

  householdCommand(verb, fields) {
    if (typeof verb !== 'string' || !verb.startsWith('household.')) throw new Error('Invalid household verb');
    return this.sendCommand({ ...fields, type: verb }, 'household', { timeoutMs: 12000, rawResponse: true });
  }

  async assistantBinding() {
    return this.sendCommand({ type: 'assistant.binding' }, 'assistant.binding', {
      timeoutMs: 5000,
    });
  }

  async requestStreamEventsRaw({ streamId, generation, limit, beforeDaemonSeq, chunkLimit, includeThreadOrigins } = {}) {
    const stream_id = String(streamId || '');
    if (!stream_id) {
      return { ok: false, error: 'streamId is required' };
    }
    const payload = { type: 'request_stream_events', stream_id };
    if (includeThreadOrigins === true && !generation && this._primaryHistoryStream() === stream_id) payload.include_thread_origins = true;
    // A closed lane chat is served only for the exact visible-chat generation.
    if (generation) payload.generation = String(generation);
    const effectiveLimit = Number.isFinite(limit) ? Math.min(Number(limit), HISTORY_REQUEST_MAX_EVENTS) : HISTORY_REQUEST_MAX_EVENTS;
    payload.limit = effectiveLimit;
    // The daemon reads a whole number and takes one below zero for no bound. What is sent is
    // also what the answer is checked against, so it is made that number here.
    const before = Number.isFinite(beforeDaemonSeq) ? Math.trunc(beforeDaemonSeq) : -1;
    if (before >= 0) payload.before_daemon_seq = before;
    if (Number.isFinite(chunkLimit)) payload.chunk_limit = Number(chunkLimit);
    // A read whose answer never ends must fail, so the renderer's bounded retry can ask again.
    return this.sendCommand(payload, 'request_stream_events', { rawResponse: true, timeoutMs: HISTORY_READ_TIMEOUT_MS });
  }

  _primaryHistoryStream() {
    const composites = this._sessions.filter(session => session?.session_kind === 'assistant_composite'
      && session.visibility !== 'hidden' && session.closed_at == null && session.status !== 'closed');
    return composites.length === 1 ? composites[0].stream_id : null;
  }

  // `deliver` receives the page for the renderer that asked; without it every renderer gets the page.
  async requestStreamEvents({ streamId, generation, limit, beforeDaemonSeq, chunkLimit, includeThreadOrigins, originsOnly, atomicThreadOrigins } = {}, deliver = undefined) {
    const stream_id = String(streamId || '');
    const effectiveLimit = Number.isFinite(limit) ? Math.min(Number(limit), HISTORY_REQUEST_MAX_EVENTS) : HISTORY_REQUEST_MAX_EVENTS;
    const origins = includeThreadOrigins === true && !generation && this._primaryHistoryStream() === stream_id;
    const socketGeneration = this._socketGeneration;
    const originSessionGeneration = this._sessions.find(session => session.stream_id === stream_id)?.session_generation;
    try {
      const reply = await this.requestStreamEventsRaw({ streamId, generation, limit, beforeDaemonSeq, chunkLimit, includeThreadOrigins: origins });
      if (reply?.ok === false) return { ok: false, error: reply.error };
      const answered = Array.isArray(reply?.events) ? reply.events : [];
      // A row that names no chat is left out, but it still counts for where the page ends.
      const received = answered.filter(event => event?.stream_id);
      if (received.length < answered.length && !this._unnamedRows.has(stream_id)) {
        this._unnamedRows.add(stream_id);
        console.warn('[ChatStream] history rows without a chat are left out:', stream_id, answered.find(event => !event?.stream_id)?.daemon_seq);
      }
      // Origins are an opt-in read-time association. Only the requesting
      // renderer receives them; never keep or broadcast them with ordinary history.
      const events = received.map(rendererEvent);
      const complete = reply?.complete === true && Array.isArray(reply.events);
      let originEvents;
      const incomplete = reply?.thread_origins_incomplete === true;
      if (origins && complete && !incomplete && !reply.history_limited && socketGeneration === this._socketGeneration && this._primaryHistoryStream() === stream_id
        && reply.stream_id === stream_id
        && this._sessions.find(session => session.stream_id === stream_id)?.session_generation === originSessionGeneration
        && (!originSessionGeneration || reply.session_generation === originSessionGeneration)
        && received.every(event => event?.stream_id === stream_id && Number.isSafeInteger(event.daemon_seq))
        && new Set(received.map(event => event.daemon_seq)).size === received.length) {
        originEvents = received.map(event => ({
          stream_id: event.stream_id, daemon_seq: event.daemon_seq, message_id: event.message_id, kind: event.kind,
          client_origin: event.client_origin, reply_to_message_id: event.reply_to_message_id, reply_to_message_ids: event.reply_to_message_ids,
          raw: { assistant_composite: event.raw?.assistant_composite, reply_to_message_ids: event.raw?.reply_to_message_ids,
            ...(Object.hasOwn(event.raw || {}, 'thread_origin') && { thread_origin: event.raw.thread_origin }) },
        }));
      }
      const merged = this._mergeStreamEvents(events);
      // A new page and its evidence cross the browser's scope check in one
      // response. Older pages of the Web app still expect a separate push.
      const paired = (atomicThreadOrigins ?? origins) === true && originsOnly !== true;
      if (!paired && events.length > 0 && originsOnly !== true) this._forwardFrame({ type: 'stream_events', stream_id, events }, deliver);
      // A limited answer is short because the daemon held back, not because history ends.
      const limited = reply?.history_limited === true;
      const exhausted = !limited && answered.length < effectiveLimit;
      return { ok: true, stream_id, count: merged, received: answered.length, complete, exhausted,
        nextBeforeDaemonSeq: answered.length ? Math.min(...answered.map(event => Number(event?.daemon_seq)).filter(Number.isFinite)) : null,
        ...(paired && { events }), ...(origins && incomplete && { threadOriginsIncomplete: true }),
        ...(originEvents && { originEvents }), ...(limited && { historyLimited: true }),
        ...(reply?.session_generation && { sessionGeneration: reply.session_generation }) };
    } catch (err) {
      return { ok: false, error: err?.error || err?.message || String(err) };
    }
  }

  /** Read first-class lane detail without reshaping the daemon's reply. */
  workLanesShow(laneId, { goalId, membersAfter, membersLimit, changedAfter, eventsAfter, withSlices } = {}) {
    // The daemon refuses slices with any cursor or goal key, the empty change cursor included; refuse here before sending.
    if (withSlices === true && [goalId, membersAfter, changedAfter, eventsAfter].some(value => value !== undefined && value !== null)) {
      throw new TypeError('withSlices needs a full lane read: no goalId, membersAfter, changedAfter or eventsAfter');
    }
    const payload = { type: 'work_lanes.show', lane_id: laneId };
    if (goalId !== undefined && goalId !== null) payload.goal_id = goalId;
    if (membersAfter !== undefined && membersAfter !== null) payload.members_after = membersAfter;
    if (membersLimit !== undefined && membersLimit !== null) payload.members_limit = membersLimit;
    if (changedAfter !== undefined && changedAfter !== null) payload.changed_after = changedAfter;
    if (eventsAfter !== undefined && eventsAfter !== null) payload.events_after = eventsAfter;
    if (withSlices === true) payload.with_slices = true;
    return this.sendCommand(payload, 'work_lanes.show', { rawResponse: true, timeoutMs: 120000 });
  }

  /**
   * One page of the lane updates feed. Only the feed's selectors are sent, and nothing at all until this connection's
   * snapshot confirmed `work_lane_updates_v1`. The daemon's reply comes back as it is, refusals included.
   */
  workLanesUpdates({ lane_id, goal_id, kinds, limit, before } = {}) {
    if (this._capabilities.work_lane_updates_v1 !== true) return Promise.reject({ error_code: 'unsupported' });
    const payload = { type: 'work_lanes.updates' };
    if (lane_id !== undefined && lane_id !== null) payload.lane_id = lane_id;
    if (goal_id !== undefined && goal_id !== null) payload.goal_id = goal_id;
    if (kinds !== undefined && kinds !== null) payload.kinds = kinds;
    if (limit !== undefined && limit !== null) payload.limit = limit;
    if (before !== undefined && before !== null) payload.before = before;
    return this.sendCommand(payload, 'work_lanes.updates', { rawResponse: true });
  }

  /** Mark updates seen: the shown lines by id, or a list's scope through the head of its first page. */
  workLanesUpdatesSeen({ update_ids, scope, through } = {}) {
    if (this._capabilities.work_lane_updates_v1 !== true) return Promise.reject({ error_code: 'unsupported' });
    const payload = update_ids !== undefined ? { type: 'work_lanes.updates.seen', update_ids }
      : { type: 'work_lanes.updates.seen', scope, through };
    return this.sendCommand(payload, 'work_lanes.updates.seen', { rawResponse: true });
  }

  // Read methods only. The web bridge must independently establish a verified
  // principal boundary before exposing these replies to a viewer.
  threadList() {
    return this.sendCommand({ type: 'thread_ledger.thread.list', include_context: true, overview: true },
      'thread_ledger.thread.list', { rawResponse: true });
  }

  threadShow(threadId) {
    if (typeof threadId !== 'string' || !threadId) throw new TypeError('threadId is required');
    return this.sendCommand({ type: 'thread_ledger.thread.show', thread_id: threadId, include_context: true },
      'thread_ledger.thread.show', { rawResponse: true });
  }

  threadTimeline(threadId, afterKey) {
    if (typeof threadId !== 'string' || !threadId) throw new TypeError('threadId is required');
    const payload = { type: 'thread_ledger.timeline', thread: threadId, full: true };
    if (afterKey != null) {
      if (!Array.isArray(afterKey) || afterKey.length !== 4 || afterKey.some(part => typeof part !== 'string')) {
        throw new TypeError('invalid thread timeline cursor');
      }
      payload.after_key = afterKey.slice();
    }
    return this.sendCommand(payload, 'thread_ledger.timeline', { rawResponse: true });
  }

  _mergeStreamEvents(events) {
    if (!Array.isArray(events) || events.length === 0) return 0;
    const seen = new Set();
    for (const existing of this._events) {
      const seq = existing?.daemon_seq;
      if (Number.isFinite(seq)) seen.add(seq);
    }
    let added = 0;
    for (const event of events) {
      const seq = event?.daemon_seq;
      if (Number.isFinite(seq)) {
        if (seen.has(seq)) continue;
        seen.add(seq);
      } else {
        // Daemon broadcasts always carry daemon_seq; absence is unexpected.
        // Insert without dedup; the _recentLimit cap still bounds the ring.
        console.warn('[ChatStream] event missing daemon_seq during merge:', event?.stream_id);
      }
      this._events.push(event);
      added += 1;
    }
    if (added > 0) {
      this._events.sort((a, b) => Number(a?.daemon_seq || 0) - Number(b?.daemon_seq || 0));
      if (this._events.length > this._recentLimit) {
        this._events.splice(0, this._events.length - this._recentLimit);
      }
    }
    return added;
  }

  killSessionRpc({ agentId, host, sessionName }) {
    const payload = { type: 'kill' };
    if (agentId) payload.agent_id = agentId;
    if (host) payload.host = host;
    if (sessionName) payload.session_name = sessionName;
    return this.sendCommand(payload, 'kill');
  }

  // ── Specs subsystem RPCs ──────────────────────────────────────
  // The daemon emits `specs.list.ok` etc. on success, and `specs.error`
  // (single type, request_id routed) on failure. The base sendCommand
  // resolves to `msg.session || msg`; specs responses have no `.session`
  // field so that fallback returns the full payload — including
  // `error_code` and any per-error extras — which is what specs.js needs.

  specsList(filter) {
    const payload = { type: 'specs.list' };
    if (filter && typeof filter === 'object') payload.filter = filter;
    return this.sendCommand(payload, 'specs.list');
  }

  specsGet(specId) {
    return this.sendCommand({ type: 'specs.get', spec_id: String(specId || '') }, 'specs.get');
  }

  specsDrive(specId, options, callerStreamId) {
    const payload = {
      type: 'specs.drive',
      spec_id: String(specId || ''),
      options: options && typeof options === 'object' ? options : {},
    };
    if (callerStreamId) payload.caller_stream_id = String(callerStreamId);
    return this.sendCommand(payload, 'specs.drive');
  }

  specsCapabilities() {
    return this.sendCommand({ type: 'specs.capabilities' }, 'specs.capabilities');
  }

  // ── Notifications subsystem RPCs ──────────────────────────────
  // The daemon emits `notification.list.ok` / `notification.resolve.ok` /
  // `notification.create.ok` on success and `notification.<verb>.error` on
  // failure. _handleCommandResponse routes by request_id and the `.ok`/`.error`
  // suffix, so the `notification` prefix works regardless of the verb. Replies
  // carry top-level fields (`notifications`, `notification`) and no `.session`,
  // so sendCommand's `msg.session || msg` fallback returns the full payload —
  // which is what notifications.js needs.

  notificationList(args) {
    const payload = { type: 'notification.list' };
    if (args && typeof args === 'object') {
      if (args.states !== undefined) payload.states = args.states;
      if (args.limit !== undefined) payload.limit = args.limit;
    }
    return this.sendCommand(payload, 'notification');
  }

  promptList(args) {
    const payload = { type: 'prompt.list' };
    if (args && typeof args === 'object') {
      if (args.producer_stream_id !== undefined) payload.producer_stream_id = args.producer_stream_id;
      else if (args.producerStreamId !== undefined) payload.producer_stream_id = args.producerStreamId;
      if (args.spec_id !== undefined) payload.spec_id = args.spec_id;
      else if (args.specId !== undefined) payload.spec_id = args.specId;
      if (args.open !== undefined) payload.open = args.open;
      if (args.limit !== undefined) payload.limit = args.limit;
    }
    return this.sendCommand(payload, 'prompt.list');
  }

  promptSnooze({ question_id, until } = {}) {
    return this.sendCommand({ type: 'prompt.snooze', question_id, until }, 'prompt.snooze');
  }

  // secret.put: the values of a secret entry card, to the daemon's store. Nothing here logs the payload.
  secretPut({ question_id, values } = {}) {
    // The store writes can be slow; a reply that never comes leaves the outcome unknown, not failed.
    return this.sendCommand({ type: 'secret.put', question_id, values }, 'secret.put', { timeoutMs: 90000 });
  }

  notificationResolve(args) {
    const a = args && typeof args === 'object' ? args : {};
    const payload = {
      type: 'notification.resolve',
      notification_id: a.notification_id,
      action_kind: a.action_kind,
      by: a.by || 'operator',
    };
    if (a.action_id !== undefined && a.action_id !== null) payload.action_id = a.action_id;
    if (a.choice !== undefined) payload.choice = a.choice;
    if (a.selections !== undefined) payload.selections = a.selections;
    if (a.text !== undefined) payload.text = a.text;
    if (a.custom_text !== undefined) payload.custom_text = a.custom_text;
    else if (a.customText !== undefined) payload.custom_text = a.customText;
    if (a.note !== undefined) payload.note = a.note;
    if (a.submit !== undefined) payload.submit = a.submit;
    if (a.spawn !== undefined && a.spawn !== null) payload.spawn = a.spawn;
    return this.sendCommand(payload, 'notification');
  }

  notificationCreate(args) {
    const a = args && typeof args === 'object' ? args : {};
    const payload = { type: 'notification.create' };
    for (const key of ['producer', 'title', 'body', 'severity', 'dedup_key', 'actions', 'ttl_seconds']) {
      if (a[key] !== undefined) payload[key] = a[key];
    }
    return this.sendCommand(payload, 'notification');
  }

  assetList(args) {
    const a = args && typeof args === 'object' ? args : {};
    const payload = assetMessage('asset.list', a);
    // Bounded reader-selection keys for dashboard report boards (the daemon
    // applies prefix/producer filters and the id sort before the limit).
    for (const key of ['limit', 'asset_id_prefix', 'producer', 'sort']) {
      if (a[key] !== undefined) payload[key] = a[key];
    }
    return this.sendCommand(payload, 'asset');
  }

  assetGet(args) {
    const payload = assetMessage('asset.get', args);
    if (args?.report_schema === 2) {
      Object.assign(payload, { report_schema: 2, client_name: args.client_name, client_build: args.client_build });
    }
    return this.sendCommand(payload, 'asset', { timeoutMs: this._assetRpcTimeoutMs });
  }

  assetCommentsList(args) {
    const payload = assetMessage('asset.comments.list', args);
    if (args && typeof args === 'object' && args.unresolved !== undefined) payload.unresolved = !!args.unresolved;
    return this.sendCommand(payload, 'asset', { timeoutMs: this._assetRpcTimeoutMs });
  }

  assetSectionAccept(args) {
    const payload = assetMessage('asset.section.accept', args);
    return this.sendCommand({ ...payload, section_id: args.section_id, accepted: args.accepted }, 'asset');
  }

  assetReviewSubmit(args) {
    const payload = assetMessage('asset.review.submit', args);
    return this.sendCommand({ ...payload, question_id: args.question_id, submit_id: args.submit_id }, 'asset');
  }

  assetCommentAdd(args) {
    const a = args && typeof args === 'object' ? args : {};
    const payload = assetMessage('asset.comment.add', a);
    for (const key of ['section_id', 'block_id', 'part', 'run_index', 'excerpt', 'body', 'author', 'parent_comment_id', 'comment_id']) {
      if (a[key] !== undefined) payload[key] = a[key];
    }
    return this.sendCommand(payload, 'asset');
  }

  assetCommentEdit(args) {
    const a = args && typeof args === 'object' ? args : {};
    const payload = assetMessage('asset.comment.edit', a);
    if (a.comment_id !== undefined) payload.comment_id = a.comment_id;
    if (a.body !== undefined) payload.body = a.body;
    return this.sendCommand(payload, 'asset');
  }

  assetCommentDelete(args) {
    const a = args && typeof args === 'object' ? args : {};
    const payload = assetMessage('asset.comment.delete', a);
    if (a.comment_id !== undefined) payload.comment_id = a.comment_id;
    return this.sendCommand(payload, 'asset');
  }

  assetDelete(args) {
    const a = args && typeof args === 'object' ? args : {};
    const payload = assetMessage('asset.delete', a);
    return this.sendCommand(payload, 'asset');
  }

  assetCommentResolve(args) {
    const a = args && typeof args === 'object' ? args : {};
    const payload = assetMessage('asset.comment.resolve', a);
    if (a.comment_id !== undefined) payload.comment_id = a.comment_id;
    if (a.resolved !== undefined) payload.resolved = !!a.resolved;
    if (a.resolved_by !== undefined) payload.resolved_by = a.resolved_by;
    if (a.note !== undefined) payload.note = a.note;
    return this.sendCommand(payload, 'asset');
  }

  assetReviewSet(args) {
    const a = args && typeof args === 'object' ? args : {};
    const payload = assetMessage('asset.review.set', a);
    if (a.review_status !== undefined) payload.review_status = a.review_status;
    if (a.status !== undefined) payload.status = a.status;
    return this.sendCommand(payload, 'asset');
  }

  assetReadSet(args) {
    const a = args && typeof args === 'object' ? args : {};
    const payload = assetMessage('asset.read.set', a);
    if (a.read !== undefined) payload.read = !!a.read;
    return this.sendCommand(payload, 'asset');
  }

  assetCommentsSendToChat(args) {
    return this.sendCommand(assetMessage('asset.comments.send_to_chat', args), 'asset');
  }

  _replaceSchedules(schedules) {
    this._schedules = projectScheduleInventory(schedules);
  }

  _projectScheduleReply(reply) {
    if (!reply?.schedule || typeof reply.schedule !== 'object') return reply;
    return {
      ...reply,
      schedule: projectScheduleRow(reply.schedule, { applyTerminalGrace: false }),
    };
  }

  _applyScheduleEvent(msg) {
    const scheduleId = String(msg?.schedule_id || '');
    if (!scheduleId) return;
    const idx = this._schedules.findIndex((s) => String(s?.schedule_id || '') === scheduleId);
    const current = idx >= 0 ? this._schedules[idx] : {};
    const next = { ...current, ...Object.fromEntries(Object.entries(msg).filter(([key]) => key !== 'type')) };
    const preservesLegacyReason = msg?.__legacy_error_reason === true;
    if (!preservesLegacyReason) delete next.__legacy_error_reason;
    if (!preservesLegacyReason
        && !['error', 'indeterminate'].includes(String(next.state || ''))) {
      delete next.error_reason;
    }
    if (['pending', 'firing', 'retry_pending'].includes(String(next.state || ''))) {
      delete next.terminal_at;
    }
    if (idx >= 0) this._schedules.splice(idx, 1, next);
    else this._schedules.push(next);
  }

  _applyUnderscoreScheduleEvent(msg) {
    // The preserved chat-stream v1 contract predates the v2 inventory shape:
    // it calls the retry state pending_retry and terminal events do not carry
    // terminal_at. Normalize that wire shape at the compatibility boundary so
    // the strict eight-state projection can stay strict for native v2 frames.
    const legacyState = String(msg?.state || '');
    const normalizedLegacyState = legacyState === 'pending_retry' ? 'retry_pending' : legacyState;
    const sourceState = SCHEDULE_LIFECYCLE_EVENT_SOURCE_STATE[String(msg?.type || '')];
    let event = msg;
    if (sourceState && Object.hasOwn(SOURCE_STATE_TO_UI, sourceState)) {
      if (normalizedLegacyState !== sourceState) {
        console.warn(
          `[ChatStream] legacy schedule event/state disagreement type=${msg.type}`
          + ` state=${legacyState || '<missing>'} projected_state=${sourceState}`,
        );
      }
      const scheduleId = String(msg?.schedule_id || '');
      const current = this._schedules.find(
        (schedule) => String(schedule?.schedule_id || '') === scheduleId,
      ) || {};
      const normalized = { ...current, ...msg, state: sourceState };
      if (msg.type === 'schedule_retry_scheduled' && typeof msg?.next_fire_at_utc === 'string') {
        normalized.fires_at_utc = msg.next_fire_at_utc;
      }
      if (['fired', 'cancelled', 'failed', 'indeterminate', 'expired'].includes(sourceState)
          && !normalized.terminal_at) {
        normalized.terminal_at = new Date().toISOString();
      }
      const legacyReason = msg?.last_error_code ?? msg?.error_reason;
      const preservesLegacyReason = [
        'schedule_retry_scheduled',
        'schedule_failed',
        'schedule_expired',
        'schedule_indeterminate',
      ].includes(String(msg?.type || ''))
        && legacyReason !== undefined
        && legacyReason !== null
        && String(legacyReason);
      const projected = projectScheduleRow(normalized, {
        preserveErrorReason: Boolean(preservesLegacyReason),
      });
      if (!Object.hasOwn(msg, 'prompt_preview')) delete projected.prompt_preview;
      if (preservesLegacyReason) projected.__legacy_error_reason = true;
      event = { type: msg.type, ...projected };
    }
    this._applyScheduleEvent(event);
    this._forwardFrame(event);
  }

  _applyRecurringLifecycle(msg) {
    const rule = projectRecurringRow(msg.recurring);
    if (!rule) return;
    this._recurring = msg.event === 'recurring_deleted'
      ? this._recurring.filter((row) => row.recurring_id !== rule.recurring_id)
      : projectRecurringInventory([
        ...this._recurring.filter((row) => row.recurring_id !== rule.recurring_id), rule,
      ]);
    this._forwardFrame({ type: 'recurring.inventory', recurring: this._recurring.slice() });
  }

  _applyScheduleLifecycle(msg) {
    const raw = msg?.schedule && typeof msg.schedule === 'object'
      ? msg.schedule
      : Object.fromEntries(Object.entries(msg || {}).filter(([key]) => ![
        'type', 'event_type', 'event', 'lifecycle', 'mutation',
      ].includes(key)));
    const sourceState = String(raw?.state || '');
    const projected = projectScheduleRow(raw);
    const scheduleId = String(raw?.schedule_id || '');
    if (!projected) {
      this._schedules = this._schedules.filter(
        (schedule) => String(schedule?.schedule_id || '') !== scheduleId,
      );
      this._forwardFrame({ type: 'schedule.inventory', schedules: this._schedules.slice() });
      return;
    }
    const eventType = scheduleLifecycleEventType(msg, sourceState);
    if (!eventType) throw new Error(`schedule_projection_error: lifecycle event missing for ${sourceState}`);
    this._applyScheduleEvent(projected);
    this._forwardFrame({ type: eventType, ...projected });
  }

  _clearWelcomeTimer() {
    if (this._welcomeTimer) {
      clearTimeout(this._welcomeTimer);
      this._welcomeTimer = null;
    }
  }

  _setConnected(connected) {
    const next = !!connected;
    if (this.connected !== next) {
      this.connected = next;
      this._stateVersion += 1;
    }
    if (!next) this._dashboardVisibility = null;
    if (!next && this._hostedDashboardPolicy !== null) {
      this._hostedDashboardPolicy = null;
      // Restart recovery preserves chat state, never hosted URL authority.
      this._forwardFrame({ connected: this._restartRecoveryTimer !== null, hostedDashboardPolicy: null });
    }
  }

  _setConnectionError(error) {
    const next = error == null ? null : String(error);
    if (this._connectionError !== next) {
      this._connectionError = next;
      this._stateVersion += 1;
    }
  }

  _clearRestartRecovery() {
    if (this._restartRecoveryTimer !== null) clearTimeout(this._restartRecoveryTimer);
    this._restartRecoveryTimer = null;
  }

  _beginRestartRecovery() {
    this._restartRecoveryPending = true;
    if (this._restartRecoveryTimer !== null) return; // failed reconnects cannot renew the deadline
    this._restartRecoveryTimer = setTimeout(() => {
      this._restartRecoveryTimer = null;
      if (!this.connected && !this._destroyed) {
        this._forwardFrame({ connected: false, error: this._connectionError });
      }
    }, RESTART_RECOVERY_MS);
    this._restartRecoveryTimer.unref?.();
  }

  _completeHandshake(ws) {
    if (ws !== this._ws || this._handshakeState !== 'hello_sent') return;
    this._handshakeState = 'ready';
    this._reconnectAttempt = 0;
    this._setConnected(true);
    this._setConnectionError(null);
    const daemonRestarted = this._restartRecoveryPending === true;
    this._restartRecoveryPending = false;
    this._clearRestartRecovery();
    this._isAlive = true;
    this._clearWelcomeTimer();
    this._checkHistoryCredential = false;
    if (this._heartbeatTimer) clearInterval(this._heartbeatTimer);
    this._heartbeatTimer = setInterval(() => this._heartbeatTick(), this._heartbeatMs);
    const runtimeDir = runtimeDirectory();
    const runtimeFile = desktopRuntimePath();
    try {
      fs.mkdirSync(runtimeDir, { recursive: true });
      fs.writeFileSync(runtimeFile, JSON.stringify({
        sha: this._buildSha,
        pid: process.pid,
        connected_at: new Date().toISOString(),
      }) + '\n');
    } catch (error) {
      if (!process.env.PENTACLE_RUNTIME_DIR) throw error;
      const failure = new Error(`PENTACLE_RUNTIME_DIR cannot write ${runtimeFile}: ${error.code || error.message}`, { cause: error });
      failure.code = error.code;
      throw failure;
    }
    // Reconnect survivors reuse their original request IDs. Signal them only
    // once the authenticated transport can actually reach durable receipts.
    const prevGeneration = this._socketGeneration;
    this._socketGeneration += 1;
    this._forwardFrame({ type: '__reconnect', generation: prevGeneration, next_generation: this._socketGeneration, ...(daemonRestarted ? { daemon_restarted: true } : {}) });
  }

  _queueHandshakeLimitsUpdate(msg) {
    const limits = validatedLimits(msg?.limits);
    if (!limits) return;
    const health = limitsHealthFromFrame(msg);
    if (!health.valid) return;
    this._pendingHandshakeLimitsUpdate = { ...msg, limits, _validatedLimitsHealth: health.value };
  }

  _flushHandshakeLimitsUpdate() {
    const msg = this._pendingHandshakeLimitsUpdate;
    this._pendingHandshakeLimitsUpdate = null;
    if (!msg) return;
    const { _validatedLimitsHealth, ...frame } = msg;
    this._forwardFrame(frame);
    this._limits = msg.limits;
    this._limitsHealth = _validatedLimitsHealth;
  }

  _failHandshake(ws, error, timedOut = false) {
    if (ws !== this._ws || this._handshakeState === 'failed') return;
    const message = String(error?.code || error?.message || error || 'operator_auth_v2_required');
    this._handshakeState = 'failed';
    this._clearRestartRecovery();
    this._pendingHandshakeLimitsUpdate = null;
    this._setConnected(false);
    this._setConnectionError(message);
    this._isAlive = false;
    this._clearWelcomeTimer();
    this._rejectPending(message);
    this._forwardFrame({ connected: false, error: message, ...(!timedOut && { threadOriginsDenied: true }) });
    try { ws.terminate(); } catch (_) {}
    this._scheduleReconnect();
  }

  _push(event) {
    this._events.push(rendererEvent(event));
    if (this._events.length > this._recentLimit) {
      this._events.splice(0, this._events.length - this._recentLimit);
    }
  }

  _forwardFrame(msg, emit = this._emitFrame) {
    if (!emit) return;
    const frame = { ...msg, state_version: this._stateVersion };
    delete frame.thread_origins_v1;
    delete frame.threadOriginNamespace;
    if (frame.type === 'chat.event') {
      const event = msg.event;
      frame.event = rendererEvent(event);
      if (msg.thread_origins_v1 === true && event?.kind === 'ASSIST_TEXT' && !event.client_origin
        && Number.isSafeInteger(event.daemon_seq) && event.daemon_seq > 0 && typeof event.message_id === 'string' && event.message_id
        && event.raw?.assistant_composite === true && event.raw.thread_origin?.direction === 'from'
        && event.stream_id && this._primaryHistoryStream() === event.stream_id
        && (!event.session_generation || event.session_generation === this._sessions.find(row => row.stream_id === event.stream_id)?.session_generation)) {
        frame.thread_origins_v1 = true;
        frame.event = { ...frame.event, raw: { ...frame.event.raw, thread_origin: event.raw.thread_origin } };
      }
    }
    if (Array.isArray(frame.events)) frame.events = frame.events.map(rendererEvent);
    delete frame.originEvents;
    emit(frame);
  }

  // User sends are a focused interaction. If a socket has silently missed its
  // prior pong, recover now through the ordinary close/reconnect path instead of
  // letting a new optimistic send wait for the next periodic heartbeat.
  noteInteraction() {
    const ws = this._ws;
    if (!ws || ws.readyState !== WebSocket.OPEN || this._handshakeState !== 'ready') return false;
    // A prior focused ping has intentionally set _isAlive false while awaiting
    // pong. Coalesce rapid/queued interactions onto that probe rather than
    // treating the transient state as a real half-open socket.
    if (this._livenessProbeInFlight) return true;
    if (!this._isAlive) {
      perf.record('chat-stream:half-open-recovery');
      ws.terminate();
      return false;
    }
    if (!this._livenessProbeInFlight) {
      this._livenessProbeInFlight = true;
      this._isAlive = false;
      perf.record('chat-stream:focused-liveness-probe');
      try { ws.ping(); } catch (_) { this._livenessProbeInFlight = false; }
    }
    return true;
  }

  _connect() {
    if (this._destroyed) return;
    this.#localThreadSession = null;
    if (this._reconnectTimer) {
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
    }
    let authMaterial;
    try {
      authMaterial = this._authMaterial();
    } catch (error) {
      const message = String(error?.code || error?.message || 'operator_auth_v2_required');
      this._clearRestartRecovery();
      this._setConnected(false);
      this._setConnectionError(message);
      this._rejectPending(message);
      this._forwardFrame({ connected: false, error: message });
      this._scheduleReconnect();
      return;
    }
    const url = this._cfg.chatStream?.url || 'ws://127.0.0.1:7791';
    let ws;
    let snapshotDisabled = false;
    try {
      ws = new WebSocket(url);
    } catch (e) {
      console.error('[ChatStream] constructor error:', e.message);
      this._scheduleReconnect();
      return;
    }
    this._ws = ws;
    this._handshakeState = 'idle';
    perf.record('chat-stream:ws-connect-attempt', { url, attempt: this._reconnectAttempt });
    ws.on('open', () => {
      perf.record('chat-stream:ws-open');
      this._setConnected(false);
      this._isAlive = false;
      this._handshakeState = 'await_welcome';
      this._clearWelcomeTimer();
      this._welcomeTimer = setTimeout(() => {
        this._failHandshake(ws, operatorAuthError('operator_auth_v2_required'), true);
      }, OPERATOR_AUTH_V2_WELCOME_TIMEOUT_MS);
      this._pendingHandshakeLimitsUpdate = null;
      if (this._socketGeneration > 0) {
        this._limits = nullLimits();
        this._limitsHealth = null;
      }
    });
    ws.on('pong', () => {
      if (ws !== this._ws) return;
      this._isAlive = true;
      this._livenessProbeInFlight = false;
    });
    ws.on('message', (rawData) => {
      if (ws !== this._ws) return;
      let msg;
      try { msg = JSON.parse(rawData.toString()); } catch (_) { return; }
      if (this._handshakeState === 'await_welcome') {
        if (msg.type !== 'welcome') {
          this._failHandshake(ws, operatorAuthError('operator_auth_v2_required'));
          return;
        }
        const hasMin = Object.hasOwn(msg, 'min_protocol_version');
        const hasMax = Object.hasOwn(msg, 'max_protocol_version');
        const min = hasMin ? msg.min_protocol_version : 2;
        const max = hasMax ? msg.max_protocol_version : 2;
        if (hasMin !== hasMax || !Number.isInteger(min) || !Number.isInteger(max) || min > max) {
          this._failHandshake(ws, operatorAuthError('operator_auth_v2_required'));
          return;
        }
        if (DESKTOP_PROTOCOL_RANGE.max < min || DESKTOP_PROTOCOL_RANGE.min > max) {
          this._failHandshake(ws, DESKTOP_PROTOCOL_RANGE.max < min ? 'app_too_old' : 'daemon_too_old');
          return;
        }
        this._runtimeSha = typeof msg.runtime_sha === 'string' ? msg.runtime_sha.trim() : '';
        try {
          const hello = this._helloPayload(msg, authMaterial);
          snapshotDisabled = hello.subscribe?.snapshot === false;
          ws.send(JSON.stringify(hello));
          if (hello.auth_v2 && authMaterial.identity) {
            this.#localThreadSession = { ws, operator: Object.freeze({ identity: authMaterial.identity }) };
          }
          this._handshakeState = 'hello_sent';
          perf.record('chat-stream:hello-sent');
        } catch (error) {
          this._failHandshake(ws, error);
        }
        return;
      }
      if (msg.type === 'auth.error' || msg.type === 'hello.error') {
        this._failHandshake(ws, msg.error || msg.error_code || 'operator_auth_v2_required');
        return;
      }
      if (this._handshakeState === 'hello_sent') {
        if (msg.type === 'limits.update') {
          this._queueHandshakeLimitsUpdate(msg);
          return;
        }
        if (msg.type === 'snapshot') {
          this._completeHandshake(ws);
        } else if (snapshotDisabled && msg.type === 'ready' && msg.snapshot === false) {
          this._hostedDashboardPolicy = msg.hostedDashboardPolicy || null;
          this._completeHandshake(ws);
          this._forwardFrame({ ...msg, connected: true, hostedDashboardPolicy: this._hostedDashboardPolicy });
          this._flushHandshakeLimitsUpdate();
          return;
        } else {
          return;
        }
      }
      if (this._handshakeState !== 'ready') return;
      if (msg.type === 'thread_ledger.assistant.home.history.ok') this._checkHistoryCredential = true;
      if (this._handleFetchBlobChunk(msg)) {
        return;
      }
      if (this._handleCommandResponse(msg)) {
        return;
      }
      // A later result for a send still belongs to the page that sent it.
      if ((msg.type === 'send.result' || msg.type === 'send.indeterminate') && this._sendPages.has(msg.request_id)) {
        this._forwardFrame(msg, this._sendPages.get(msg.request_id));
        return;
      }
      // An answer nobody waits for any more goes nowhere: forwarded, every open page would get it.
      if (typeof msg.request_id === 'string' && /\.(ok|error|failed|already_closed|chunk)$|^send\.(result|indeterminate)$|^work_lanes\.show\.delta$/.test(msg.type)) {
        return;
      }
      if (msg.type === 'pong' && !msg.request_id) {
        if (this._checkHistoryCredential) this._forwardFrame(msg);
        return;
      }
      if (msg.type === 'ping') {
        if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: 'pong' }));
        return;
      }
      if (msg.type === 'snapshot') {
        perf.record('chat-stream:snapshot-received', {
          events: Array.isArray(msg.events) ? msg.events.length : 0,
          sessions: Array.isArray(msg.sessions) ? msg.sessions.length : 0,
        });
        this._events = Array.isArray(msg.events) ? msg.events.slice(-this._recentLimit).map(rendererEvent) : [];
        this._drafts = Object.fromEntries(Object.entries(msg.drafts || {}).map(([streamId, event]) =>
          [streamId, rendererEvent(event)]));
        this._sessions = Array.isArray(msg.sessions) ? msg.sessions : [];
        this._capabilities = msg.capabilities && typeof msg.capabilities === 'object' ? { ...msg.capabilities } : {};
        this._hostedDashboardPolicy = msg.hostedDashboardPolicy || null;
        this._dashboardVisibility = msg.dashboard_visibility || null;
        this._workLanes = msg.work_lanes && typeof msg.work_lanes === 'object' ? msg.work_lanes : null;
        this._replaceSchedules(msg.schedules);
        this._recurring = projectRecurringInventory(msg.recurring);
        if (Object.prototype.hasOwnProperty.call(msg, 'limits')) {
          const limits = validatedLimits(msg.limits);
          if (limits) {
            const health = limitsHealthFromFrame(msg);
            if (health.valid) {
              this._limits = limits;
              this._limitsHealth = health.value;
            }
          }
        }
        this._forwardFrame({
          ...msg,
          connected: true,
          hostedDashboardPolicy: this._hostedDashboardPolicy,
          events: this._events,
          drafts: this._drafts,
          schedules: this._schedules,
          recurring: this._recurring,
        });
        this._flushHandshakeLimitsUpdate();
      } else if (msg.type === 'dashboard.visibility.changed') {
        if (Array.isArray(msg.hidden_boards) && msg.boards_revision > (this._dashboardVisibility?.boards_revision || 0)) {
          this._dashboardVisibility = { hidden_boards: msg.hidden_boards, boards_revision: msg.boards_revision };
          this._forwardFrame(msg);
        }
      } else if (msg.type === 'limits.update') {
        this._forwardFrame(msg);
        const limits = validatedLimits(msg.limits);
        const health = limitsHealthFromFrame(msg);
        if (limits && health.valid) {
          this._limits = limits;
          this._limitsHealth = health.value;
        }
      } else if (msg.type === 'session.inventory' && Array.isArray(msg.sessions)) {
        this._sessions = msg.sessions;
        this._forwardFrame(msg);
      } else if (msg.type === 'work_lanes.inventory' && Array.isArray(msg.lanes)) {
        this._workLanes = msg;
        this._forwardFrame(msg);
      } else if (msg.type === 'schedule.inventory' && Array.isArray(msg.schedules)) {
        this._replaceSchedules(msg.schedules);
        this._forwardFrame({ type: 'schedule.inventory', schedules: this._schedules.slice() });
      } else if (msg.type === 'schedule.lifecycle' && msg.recurring && typeof msg.recurring === 'object') {
        this._applyRecurringLifecycle(msg);
      } else if (msg.type === 'schedule.lifecycle') {
        this._applyScheduleLifecycle(msg);
      } else if (typeof msg.type === 'string' && msg.type.startsWith('schedule_')) {
        this._applyUnderscoreScheduleEvent(msg);
      } else if (msg.type === 'hosts.stats' && msg.hosts && typeof msg.hosts === 'object') {
        this._forwardFrame(msg);
        this._hostsStats = { ...msg.hosts };
      } else if (msg.type === 'chat.event' && msg.event) {
        this._forwardFrame(msg);
        if (msg.event.kind === 'DRAFT' && msg.event.stream_id) {
          this._drafts[msg.event.stream_id] = rendererEvent(msg.event);
        }
        this._push(msg.event);
      } else {
        this._forwardFrame(msg);
      }
    });
    ws.on('close', (code) => {
      if (ws !== this._ws || this._handshakeState === 'failed') return;
      const recovering = this._handshakeState !== 'failed'
        && ((code === 1001 && (this.connected || this._restartRecoveryTimer !== null))
          || (code === 1006 && this._restartRecoveryTimer !== null));
      if (recovering) this._beginRestartRecovery();
      else this._clearRestartRecovery();
      const message = this._connectionError || 'Stream disconnected';
      this._setConnected(false);
      this._setConnectionError(message);
      this._isAlive = false;
      this._handshakeState = 'idle';
      this._pendingHandshakeLimitsUpdate = null;
      this._clearWelcomeTimer();
      if (this._heartbeatTimer) {
        clearInterval(this._heartbeatTimer);
        this._heartbeatTimer = null;
      }
      this._rejectPending('Stream disconnected');
      if (!recovering) this._forwardFrame({ connected: false, error: message });
      this._scheduleReconnect();
    });
    ws.on('error', (err) => {
      if (ws !== this._ws) return;
      console.error('[ChatStream] WS error:', err.message);
    });
  }

  _heartbeatTick() {
    const ws = this._ws;
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    if (!this._isAlive) {
      console.log('[ChatStream] heartbeat timeout — terminating socket');
      ws.terminate();
      return;
    }
    this._isAlive = false;
    ws.ping();
    if (this._checkHistoryCredential) ws.send(JSON.stringify({ type: 'ping' }));
  }

  _scheduleReconnect() {
    if (this._destroyed) return;
    if (this._reconnectTimer) {
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
    }
    const delay = _backoff(this._reconnectAttempt++);
    this._reconnectTimer = setTimeout(() => {
      if (this._destroyed) return;
      this._connect();
    }, delay);
  }
}

module.exports = new ChatStreamClient();
