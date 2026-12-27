import {
  initialPentacleStreamState,
  mutatePentacleEventBuckets,
  applyPentacleEvent,
  applyFetchedStreamEvents,
  decodeThreadOrigin,
  replaceThreadOrigins,
  applyPentacleWorkingState,
  applyPentacleHostStatus,
  applyPentacleMachineStats,
  applyPentacleMachineStatsInventory,
  applyPentacleSessionInventory,
  applySnapshotWithOptimisticReconciliation,
  sendOptimisticMessage,
  retryOptimisticSend as rearmOptimisticSend,
  markOptimisticDispatchedByRequestId,
  markOptimisticProviderQueuedByRequestId,
  markOptimisticAckedByRequestId,
  markOptimisticFailedByRequestId,
  markOptimisticIndeterminateByRequestId,
  recordOptimisticSendAcceptanceByRequestId,
  markOptimisticCancelledByOptimisticId,
  pruneOptimisticSend,
  reconcileOptimisticSendWithServerEvent,
  beginPentacleTurn,
  clearPentacleTurn,
  clearPentacleStreamDraft,
  onReconnect,
  selectChatList,
  selectSessionDetail,
  selectPentacleDerivedEventIndex,
  applyPentacleMessageSummary,
  applyPentacleMessageDuty,
  optimisticMatchesServerUser,
  OPTIMISTIC_RECONCILE_WINDOW_MS,
  logTelemetry,
  TELEMETRY_EVENTS,
} from 'pentacle-chat-core';
import { validVoiceMetadata, type VoiceMetadata } from './voice_metadata';
import {
  eligibleReconnectReplayOptimisticIds,
  markDaemonRestartSurvivorsIndeterminate,
  rotateOptimisticSendRequestId,
  RECONNECT_REPLAY_MAX_AGE_MS,
} from './chat_reconnect_replay';
import type {
  PentacleStreamState,
  ThreadOriginWithdrawal,
  PentacleEvent,
  PentacleHostStatus,
  PentacleSessionSummary,
  PentacleMachineStats,
  PentacleUpdateMessage,
  PentacleNotification,
  WorkingStateData,
  PentacleChatListItem,
  PentacleSessionDetail,
  PentacleQuestion,
  TurnState,
  ChatAttachment,
} from 'pentacle-chat-core';

type RawFrame = { type?: string; [key: string]: unknown };
type OriginProjection = { page: readonly PentacleEvent[]; publish: () => void };

function plainEvent(event: PentacleEvent): PentacleEvent {
  if (!event?.raw || typeof event.raw !== 'object' || !('thread_origin' in event.raw)) return event;
  const { thread_origin: _private, ...raw } = event.raw;
  return { ...event, raw };
}

export type PentacleLimit = {
  id: 'claude' | 'fable' | 'codex';
  label: 'Claude' | 'Fable' | 'Codex';
  pct: number | null;
  resets_at_iso: string | null;
  resets_text: string | null;
  upstream_reported_at: string | null;
  probed_at: string | null;
};

export type PentacleLimitsHealth = {
  schema_version: 1;
  claude: {
    attempted_at: string | null;
    outcome: 'never' | 'ok' | 'auth_error' | 'parser_error' | 'provider_error'
      | 'timeout' | 'transport_error' | 'internal_error' | 'store_error';
    error: { code: string; message: string } | null;
    upstream_reported_at: string | null;
    probed_at: string | null;
    stale_after_seconds: number;
  };
};

// One runtime validator serves both the socket cache and the bundled renderer cache.
import { nullLimits, validatedLimits, validatedLimitsHealth } from '../../main/limits_contract';

function limitsHealthFromFrame(frame: RawFrame): { valid: boolean; value: PentacleLimitsHealth | null } {
  if (!Object.prototype.hasOwnProperty.call(frame, 'limits_health')) return { valid: true, value: null };
  const value = validatedLimitsHealth(frame.limits_health);
  return { valid: value !== undefined, value: value ?? null };
}

export type ChatStoreListener = (state: PentacleStreamState) => void;

// Stale-turn settle (spec_pentacle_desktop_chat_ui_e2e_walk_harness): a turn is
// transitioned to 'idle' by an end-of-turn signal — claude emits a turn-summary
// SYSTEM event; codex emits a "Worked for…" divider. But some real turns never
// produce that marker (e.g. a trivial codex reply with no "Worked for" summary,
// leaving the daemon's tokens_phase stuck at 'down'). Without a settle the turn
// stays 'working' forever and the composer is PERMANENTLY disabled — the user
// can never send again. This safety net settles a 'working' turn locally once a
// reply has started AND the stream has been quiet (no server events / working
// updates) for the grace window. Client-side only (no daemon/shared-reducer
// change); uses the shared clearPentacleTurn. Generous so a silent in-turn pause
// (e.g. a slow tool) re-arms rather than settles prematurely. NOTE: correctness
// of "quiet == done" depends on the daemon emitting working.state heartbeats /
// events during long work; if the daemon can go fully silent >grace mid-tool,
// the composer re-enables early (worst case benign — no data loss/double-send,
// just an early-usable composer). The root cause (daemon codex turn-end on
// trivial replies) is tracked separately.
export const STALE_TURN_GRACE_MS = 12000;

// B2 (chat_send_turn_lifecycle_batch2): how long a daemon working-elapsed anchor
// stays authoritative without a refreshing frame. The daemon heartbeats
// working.state every ~5s (working_state.py HEARTBEAT_MS) while a turn is
// active, so an anchor older than ~3× that means the daemon has gone silent
// (turn likely ended without an explicit idle frame, or a long no-output pause).
// Past this window getWorkingElapsedMs returns null so the timer falls back to
// the legacy client clock (seeded from the last daemon value → smooth
// continuation) instead of free-running a stale interpolation. The next real
// frame re-anchors and the daemon value resumes authority.
export const WORKING_ELAPSED_STALE_MS = 15000;

// Phase 6b (desktop_chat_ui_mobile_parity) — OPTIONAL diagnostics hook.
//
// When the dev/CI harness is armed it installs a diagnostics hook to observe
// per-`chat.event` flow (inbound + persisted-delta), mirroring mobile's
// flow-diagnostics. The hook is NEVER installed in shipped runs (gated by the
// harness flag at the install site), so the read path stays byte-for-byte
// identical and zero-overhead in production. The controller calls the hook ONLY
// when one is set; otherwise this is completely inert.
export type ChatStoreDiagnosticsHook = (info: {
  event: PentacleEvent;
  /** Net change in the persisted event ring for this event's stream. */
  persistedDelta: number;
  /** True when the daemon_seq was already present (reducer dedup no-op). */
  duplicate: boolean;
}) => void;

// Phase 5: how the controller dispatches a correlated send onto the wire. The
// renderer OWNS request_id; main passes it through (chat-stream:send →
// chatStreamClient.sendMessage({ ..., requestId })). Returns the IPC result so
// the controller can mark dispatched/failed. Injectable for tests.
type VoiceMeta = { voice: { duration_s: number } };
// `waits`: verify itself waits for the present connection, so a send may outlive the one it began on.
// Only a thread's own Chat has a `registration`; it names the agent the message was written to.
type RegisteredSend = { verify: (() => Promise<void>) & { registration?: { threadId: string; generation: string } }; waits?: boolean; onAdmitted?: () => void; onRefused?: (error: unknown) => void };

export type ChatSendBridge = (args: {
  streamId: string;
  text: string;
  requestId: string;
  optimisticId: string;
  attachments?: ChatAttachment[];
  meta?: VoiceMeta;
  replyToMessageId?: string;
  replyToQuestionId?: string;
  expectedChat?: { thread_id: string; generation: string };
}) => Promise<{ ok?: boolean; error?: string; code?: string; provider_queued?: boolean; reason?: string; delivery?: string; action_committed?: boolean; confirmation_pending?: boolean } | undefined>;

// B3 (chat_send_turn_lifecycle_batch2): how the controller asks main to
// interrupt the RUNNING turn for a stream (daemon injects Escape into the agent
// pane). Resolves host+session from the stream like the send bridge. Injectable
// for tests; absent → cancelTurn still does its local UI cleanup.
export type ChatCancelBridge = (args: {
  streamId: string;
  expectedSessionGeneration?: string;
}) => Promise<ChatInterruptResult | undefined>;

export type ChatQueuedSendNowBridge = (args: {
  streamId: string;
  originalRequestId: string;
  optimisticId: string;
  expectedSessionGeneration: string;
}) => Promise<ChatInterruptResult | undefined>;

export type ChatInterruptConfirm =
  | 'interrupted'
  | 'interrupt_unconfirmed'
  | 'not_working'
  | 'pane_unavailable'
  | 'coalesced';

export type ChatInterruptResult = {
  ok?: boolean;
  error?: string;
  code?: string;
  interrupted?: boolean;
  landed?: boolean;
  confirm?: string;
  coalesced?: boolean;
};

export type ChatInterruptState = {
  streamId: string;
  turnId: string;
  expectedSessionGeneration?: string;
  optimisticId?: string;
  pending: boolean;
  retryable: boolean;
  confirm?: ChatInterruptConfirm;
  message: string;
  requestedAt: number;
  resolvedAt?: number;
  error?: string;
};

export type ReturnedToPromptDraft = {
  optimisticId: string;
  text: string;
  returnedAt: number;
};

type QueueEscapeBudget = { generation: string; rows: Set<string> };
type SendAttempt = { created_at: number; attempt_started_at?: number };
function approvalWaiting(send: unknown): boolean {
  return !!(send as { approval_prompt_waiting?: boolean } | undefined)?.approval_prompt_waiting;
}
function markApprovalWaiting(state: PentacleStreamState, optimisticId: string): PentacleStreamState {
  const send = state.optimisticSends?.[optimisticId];
  if (!send) return state;
  return { ...state, optimisticSends: { ...state.optimisticSends, [optimisticId]: { ...send, status: 'indeterminate', approval_prompt_waiting: true } } };
}
type SummaryFields = Pick<PentacleSessionSummary, 'last_text' | 'last_kind' | 'last_event_at' | 'last_text_provenance'>;
type SummaryWrite = { streamId: string; generation?: string; previous: SummaryFields; previousOwner?: string; written: SummaryFields };

function summaryFields(session: PentacleSessionSummary): SummaryFields {
  return { last_text: session.last_text, last_kind: session.last_kind, last_event_at: session.last_event_at,
    last_text_provenance: session.last_text_provenance };
}
function sameSummary(a: SummaryFields, b: SummaryFields): boolean {
  return a.last_text === b.last_text && a.last_kind === b.last_kind && a.last_event_at === b.last_event_at;
}

export class ChatStoreController {
  private state: PentacleStreamState;
  private limits: PentacleLimit[] = nullLimits();
  private limitsHealth: PentacleLimitsHealth | null = null;
  private readonly listeners = new Set<ChatStoreListener>();
  // Phase 5: monotonic socket generation, advanced by the main-forwarded
  // `__reconnect` frame's next_generation. Optimistic sends are stamped with
  // the current generation so onReconnect re-arms only the right ones.
  private socketGeneration = 0;
  private voiceMetas = new Map<string, VoiceMeta>();
  private sendSessionGenerations = new Map<string, string>();
  private registeredSends = new Map<string, RegisteredSend>();
  private sendBridge: ChatSendBridge | null = null;
  private receiptBridge: ((args: { streamId: string; requestId: string; originalRequest?: unknown }) => Promise<any>) | null = null;
  private receiptTracking = new Map<string, { optimisticId: string; committedAt?: number; assumedSent: boolean; timer?: ReturnType<typeof setTimeout>; step: number; inFlight: boolean; reconnectPending: boolean }>();
  // Follow-up I/O is bounded separately from known commitment and its proof deadline.
  private proofBoundTimers = new Map<string, ReturnType<typeof setTimeout>>();
  // A local Sent caption survives its own correlated USER echo.
  private echoedSentCaptions = new Map<string, { streamId: string; latestUserKey: string }>();
  private originalRequests = new Map<string, unknown>();
  private summaryWrites = new Map<string, SummaryWrite>();
  private summaryOwners = new Map<string, string>();
  private sendDispatches = new Set<string>();
  private reconcilingDispatches = new Set<string>();
  private webRecovery = new Map<string, { optimisticId: string; lostEpoch: number; attemptedEpoch?: number }>();
  private webEpoch = 0;
  private webReady = false;
  private disposed = false;
  private cancelBridge: ChatCancelBridge | null = null;
  private queuedSendNowBridge: ChatQueuedSendNowBridge | null = null;
  private queuedSendNowDispatches = new Set<string>();
  private interruptStates: Record<string, ChatInterruptState> = {};
  // Explicit Stop reserves Escape for its provider-owned queued rows.
  // A replacement generation discards the previous generation's entire budget.
  private queueEscapes = new Map<string, QueueEscapeBudget>();
  // Composer notice per stream (delivery / stopped with queued rows).
  private composerNotices: Record<string, string> = {};
  // A Stop notice outlives the turn it stopped (the turn clears at once); the next send or turn clears it.
  private stoppedNoticeStreams = new Set<string>();
  // Phase 6b: optional diagnostics hook (harness-only). null in production.
  private diagnosticsHook: ChatStoreDiagnosticsHook | null = null;
  // Stale-turn settle timers, keyed by streamId (re-armed on each server
  // activity; firing == quiet for the grace window).
  private staleTurnTimers: Record<string, ReturnType<typeof setTimeout>> = {};
  // B2 (chat_send_turn_lifecycle_batch2): per-stream anchor for the daemon's
  // authoritative working elapsed. The daemon's working.state frame carries an
  // integer `elapsed_ms` (now − assistant_turn_started_ms, computed server-side
  // per turn). We anchor that value against the local receipt time so the chat
  // UI can show the REAL per-turn elapsed (matching claude/codex) interpolated
  // locally between the daemon's ~5s heartbeats, instead of a client clock
  // seeded from a parsed label string. The anchor is cleared when the daemon
  // reports elapsed_ms 0 (turn idle) or the turn settles, so the timer resets
  // per turn automatically.
  private workingElapsedAnchors: Record<string, { elapsedMs: number; receivedAt: number; turnStartedMs?: number }> = {};
  // Injectable monotonic-ish clock (tests override for deterministic
  // interpolation assertions). Production uses Date.now.
  private clock: () => number = () => Date.now();

  constructor(seed: PentacleStreamState = initialPentacleStreamState) {
    this.state = seed;
  }

  /** Install the send IPC bridge used by sendTurn. */
  setSendBridge(bridge: ChatSendBridge | null): void {
    this.sendBridge = bridge;
  }

  setSendReceiptBridge(bridge: typeof this.receiptBridge): void { this.receiptBridge = bridge; }

  private attemptStartedAt(send: SendAttempt): number {
    return typeof send.attempt_started_at === 'number' ? send.attempt_started_at : send.created_at;
  }

  private startFreshAttempt(state: PentacleStreamState, optimisticId: string, requestId: string, now: number): PentacleStreamState {
    const rotated = rotateOptimisticSendRequestId(state, optimisticId, requestId);
    const send = rotated.optimisticSends?.[optimisticId];
    return send ? { ...rotated, optimisticSends: { ...rotated.optimisticSends,
      [optimisticId]: { ...send, attempt_started_at: now, approval_prompt_waiting: false } } } : rotated;
  }

  private stopReceiptTracking(requestId: string): void {
    const tracking = this.receiptTracking.get(requestId);
    if (tracking?.timer) clearTimeout(tracking.timer);
    this.receiptTracking.delete(requestId);
  }

  private scheduleExpiredProof(requestId: string, optimisticId: string, proofAt: number): void {
    const send = this.state.optimisticSends?.[optimisticId];
    if (this.proofBoundTimers.has(requestId) || !send || send.request_id !== requestId
        || send.action_committed !== true || send.status !== 'indeterminate' || approvalWaiting(send)) return;
    const finish = () => {
      const current = this.state.optimisticSends?.[optimisticId];
      if (this.disposed || !current || current.request_id !== requestId || current.action_committed !== true
          || current.status !== 'indeterminate' || approvalWaiting(current)) { this.proofBoundTimers.delete(requestId); return; }
      const remaining = proofAt - Date.now();
      if (remaining > 0) { this.proofBoundTimers.set(requestId, setTimeout(finish, remaining)); return; }
      this.proofBoundTimers.delete(requestId);
      this.setState(markOptimisticAckedByRequestId(this.state, requestId, Date.now()));
    };
    this.proofBoundTimers.set(requestId, setTimeout(finish, Math.max(1, proofAt - Date.now())));
  }

  private expireReceiptTracking(requestId: string): void {
    const tracking = this.receiptTracking.get(requestId);
    const send = tracking && this.state.optimisticSends?.[tracking.optimisticId];
    const proofAt = tracking?.committedAt === undefined ? undefined : tracking.committedAt + 20000;
    this.stopReceiptTracking(requestId);
    if (!tracking || !send || send.request_id !== requestId || send.action_committed !== true
        || tracking.assumedSent || send.status !== 'indeterminate' || proofAt === undefined) return;
    this.scheduleExpiredProof(requestId, tracking.optimisticId, proofAt);
  }

  private trackReceipt(requestId: string, optimisticId: string, committed = false): void {
    const send = this.state.optimisticSends?.[optimisticId];
    if (!send || send.request_id !== requestId) return;
    // Never restart receipt I/O after its age bound, but a newly learned
    // commitment still owns its independent 20-second display deadline.
    if (Date.now() - this.attemptStartedAt(send) >= RECONNECT_REPLAY_MAX_AGE_MS) {
      if (committed) {
        const tracking = this.receiptTracking.get(requestId);
        const committedAt = tracking?.committedAt ?? Date.now();
        if (tracking && tracking.committedAt === undefined) tracking.committedAt = committedAt;
        if (send.action_committed !== true) this.setState(recordOptimisticSendAcceptanceByRequestId(this.state, requestId, { action_committed: true }));
        if (tracking && this.receiptTracking.get(requestId) === tracking) this.expireReceiptTracking(requestId);
        else this.scheduleExpiredProof(requestId, optimisticId, committedAt + 20000);
      }
      return;
    }
    let tracking = this.receiptTracking.get(requestId);
    if (!tracking) {
      tracking = { optimisticId, assumedSent: false, step: 0, inFlight: false, reconnectPending: false };
      this.receiptTracking.set(requestId, tracking);
    }
    if (committed && tracking.committedAt === undefined) {
      tracking.committedAt = Date.now();
      if (tracking.timer) clearTimeout(tracking.timer);
      tracking.timer = undefined; tracking.step = 0;
      if (send.action_committed !== true) this.setState(recordOptimisticSendAcceptanceByRequestId(this.state, requestId, { action_committed: true }));
    }
    if (!tracking.timer) this.scheduleReceipt(requestId);
    void this.queryReceipt(requestId, false);
  }

  private scheduleReceipt(requestId: string): void {
    const tracking = this.receiptTracking.get(requestId);
    if (!tracking) return;
    const delays = [20000, 15000, 30000, 60000, 120000, 240000];
    const send = this.state.optimisticSends?.[tracking.optimisticId];
    if (!send || send.request_id !== requestId) { this.stopReceiptTracking(requestId); return; }
    const remaining = this.attemptStartedAt(send) + RECONNECT_REPLAY_MAX_AGE_MS - Date.now();
    if (remaining <= 0) { this.expireReceiptTracking(requestId); return; }
    const backoff = delays[Math.min(tracking.step, delays.length - 1)];
    const proofRemaining = tracking.committedAt !== undefined && !tracking.assumedSent && !approvalWaiting(send)
      ? Math.max(1, tracking.committedAt + 20000 - Date.now()) : Infinity;
    const delay = Math.min(backoff, remaining, proofRemaining);
    // An early wake must re-arm the proof bound without consuming its next backoff.
    if (tracking.step === 0 || delay === backoff) tracking.step++;
    tracking.timer = setTimeout(() => {
      tracking.timer = undefined;
      const send = this.state.optimisticSends?.[tracking.optimisticId];
      if (!send || send.request_id !== requestId || Date.now() - this.attemptStartedAt(send) >= RECONNECT_REPLAY_MAX_AGE_MS) {
        this.expireReceiptTracking(requestId); return;
      }
      if (tracking.committedAt !== undefined && Date.now() - tracking.committedAt >= 20000 && !tracking.assumedSent && !approvalWaiting(send)) {
        tracking.assumedSent = true;
        this.setState(markOptimisticAckedByRequestId(this.state, requestId, Date.now()));
      }
      void this.queryReceipt(requestId, false);
      this.scheduleReceipt(requestId);
    }, delay);
  }

  private async queryReceipt(requestId: string, reconnect: boolean): Promise<void> {
    const tracking = this.receiptTracking.get(requestId);
    if (!tracking || !this.receiptBridge || this.disposed) return;
    if (reconnect) tracking.reconnectPending = true;
    if (tracking.inFlight || this.sendDispatches.has(requestId) || this.reconcilingDispatches.has(requestId)) return;
    const send = this.state.optimisticSends?.[tracking.optimisticId];
    if (!send || send.request_id !== requestId || Date.now() - this.attemptStartedAt(send) >= RECONNECT_REPLAY_MAX_AGE_MS) { this.expireReceiptTracking(requestId); return; }
    const afterReconnect = tracking.reconnectPending;
    tracking.reconnectPending = false;
    tracking.inFlight = true;
    try {
      const result = await this.receiptBridge({ streamId: send.stream_id, requestId, originalRequest: this.originalRequests.get(tracking.optimisticId) });
      if (this.disposed) return;
      if (this.receiptTracking.get(requestId) !== tracking) {
        // A read issued inside the follow-up window can finish after expiry.
        // It may still establish commitment, but cannot restart polling or
        // apply absence/failure to a replacement attempt.
        const current = this.state.optimisticSends?.[tracking.optimisticId];
        const receipt = result?.ok !== false && result?.found === true && Array.isArray(result.receipts)
          && result.receipts.length === 1 ? result.receipts[0] : null;
        const status = receipt?.state || receipt?.receipt_state || receipt?.delivery;
        if (!this.receiptTracking.has(requestId) && current?.request_id === requestId
            && approvalWaiting(current) && receipt?.request_id === requestId && receipt?.to_stream_id === current.stream_id) {
          if (status === 'landed' || receipt.delivery === 'landed') {
            this.setState(markOptimisticAckedByRequestId(this.state, requestId, Date.now()));
            return;
          }
          if (status === 'not_landed' || receipt.delivery === 'not_landed') {
            this.failOptimisticSend(requestId, String(receipt.reason || 'not_landed'));
            return;
          }
        }
        if (!this.receiptTracking.has(requestId) && current?.request_id === requestId
            && (current.status === 'indeterminate' || (current.status === 'acked' && tracking.assumedSent && receipt?.reason === 'provider_prompt_waiting'))
            && Date.now() - this.attemptStartedAt(current) >= RECONNECT_REPLAY_MAX_AGE_MS
            && receipt?.request_id === requestId && receipt?.to_stream_id === current.stream_id
            && receipt?.delivery !== 'not_landed' && receipt?.receipt_state !== 'not_landed'
            && (status === 'accepted' || status === 'committed_pending_proof')) {
          const committedAt = tracking.committedAt ?? Date.now();
          let next = recordOptimisticSendAcceptanceByRequestId(this.state, requestId, { action_committed: true });
          if (receipt.reason === 'provider_prompt_waiting') next = markApprovalWaiting(next, tracking.optimisticId);
          this.setState(next);
          this.scheduleExpiredProof(requestId, tracking.optimisticId, committedAt + 20000);
        }
        return;
      }
      if (result?.ok === false) return;
      if (result?.found === false && afterReconnect && !this.sendDispatches.has(requestId) && !this.reconcilingDispatches.has(requestId)) {
        this.failOptimisticSend(requestId, 'receipt_not_found'); this.stopReceiptTracking(requestId); return;
      }
      const receipt = result?.found === true && Array.isArray(result.receipts) && result.receipts.length === 1 ? result.receipts[0] : null;
      if (!receipt || receipt.request_id !== requestId || receipt.to_stream_id !== send.stream_id) return;
      const status = receipt.state || receipt.receipt_state || receipt.delivery;
      if (status === 'landed' || receipt.delivery === 'landed') {
        this.stopReceiptTracking(requestId);
        this.originalRequests.delete(tracking.optimisticId);
        this.setState(markOptimisticAckedByRequestId(this.state, requestId, Date.now()));
      } else if (status === 'not_landed' || receipt.delivery === 'not_landed') {
        this.failOptimisticSend(requestId, String(receipt.reason || 'not_landed'));
        this.stopReceiptTracking(requestId);
      } else if (status === 'accepted' || status === 'committed_pending_proof') {
        if (receipt.reason === 'provider_prompt_waiting') {
          this.setState(markApprovalWaiting(this.state, tracking.optimisticId));
        }
        if (tracking.committedAt === undefined) {
          tracking.committedAt = Date.now();
          if (tracking.timer) clearTimeout(tracking.timer);
          tracking.timer = undefined; tracking.step = 0;
          this.setState(recordOptimisticSendAcceptanceByRequestId(this.state, requestId, { action_committed: true }));
          this.scheduleReceipt(requestId);
        }
      }
    } catch { /* A failed lookup is not evidence of non-delivery. */ }
    finally {
      tracking.inFlight = false;
      if (this.receiptTracking.get(requestId) === tracking && tracking.reconnectPending) void this.queryReceipt(requestId, true);
    }
  }

  /** Install the cancel/interrupt IPC bridge used by cancelTurn (B3). */
  setCancelBridge(bridge: ChatCancelBridge | null): void {
    this.cancelBridge = bridge;
  }

  setQueuedSendNowBridge(bridge: ChatQueuedSendNowBridge | null): void {
    this.queuedSendNowBridge = bridge;
  }

  /**
   * Phase 6b: install (or clear with null) the harness diagnostics hook. Only
   * the dev/CI harness calls this; production never does, so the read path is
   * unchanged and zero-overhead in shipped runs.
   */
  setDiagnosticsHook(hook: ChatStoreDiagnosticsHook | null): void {
    this.diagnosticsHook = hook;
  }

  /** Override the internal clock (tests only) for deterministic timing. */
  setClockForTests(clock: () => number): void {
    this.clock = clock;
  }

  /**
   * B2: the daemon-authoritative working elapsed for a stream, interpolated
   * locally since the last working.state frame. Returns null when no in-flight
   * turn is anchored (the caller should then hide the timer or fall back). The
   * value self-corrects on every frame and resets per turn (the daemon resets
   * its per-turn `assistant_turn_started_ms`, so a new turn re-anchors at a
   * small elapsed). This is the value the chat-slot timer should display so it
   * matches claude/codex's own reported time.
   */
  getWorkingElapsedMs(streamId: string, now: number = this.clock()): number | null {
    const session = this.state.sessions.find(item => item.stream_id === streamId);
    // The assistant's time is its front desk's current turn (null when idle),
    // never its oldest owed input. Frames from this turn give a skew-free
    // anchor; a fresh tab has only the session row's start until one arrives.
    if (session?.session_kind === 'assistant_composite' && session.working_turn_started_ms !== undefined) {
      const started = session.working_turn_started_ms;
      if (typeof started !== 'number') return null;
      const turnAnchor = this.workingElapsedAnchors[streamId];
      return turnAnchor?.turnStartedMs === started
        ? turnAnchor.elapsedMs + Math.max(0, now - turnAnchor.receivedAt) : Math.max(0, now - started);
    }
    const anchor = this.workingElapsedAnchors[streamId];
    if (!anchor) return null;
    // An older daemon sends a composite's elapsed only when its activity
    // changes, so that anchor holds while the composite works and ends on idle.
    if (session?.session_kind === 'assistant_composite') {
      return session.working ? Math.max(0, anchor.elapsedMs + (now - anchor.receivedAt)) : null;
    }
    // Stale anchor (daemon went silent) → defer to the legacy fallback rather
    // than free-running a value we can no longer trust.
    if (now - anchor.receivedAt > WORKING_ELAPSED_STALE_MS) return null;
    return Math.max(0, anchor.elapsedMs + (now - anchor.receivedAt));
  }

  /** Set/clear the working-elapsed anchor from a daemon-reported elapsed_ms. */
  private updateWorkingElapsedAnchor(streamId: string, elapsedMsRaw: unknown, turnStartedMsRaw?: unknown): void {
    if (!streamId) return;
    const elapsedMs = Number(elapsedMsRaw);
    // A projected turn is active even at 0 s; it ends only on an explicit null.
    if (typeof turnStartedMsRaw === 'number' && Number.isFinite(turnStartedMsRaw) && Number.isFinite(elapsedMs)) {
      this.workingElapsedAnchors[streamId] = {
        elapsedMs: Math.max(0, elapsedMs), receivedAt: this.clock(), turnStartedMs: turnStartedMsRaw,
      };
      return;
    }
    // elapsed_ms 0 / absent / non-finite == no active turn → clear the anchor so
    // getWorkingElapsedMs returns null (timer hidden / falls back, resets per
    // turn). A positive value re-anchors against the local receipt time.
    if (!Number.isFinite(elapsedMs) || elapsedMs <= 0) {
      delete this.workingElapsedAnchors[streamId];
      return;
    }
    this.workingElapsedAnchors[streamId] = { elapsedMs, receivedAt: this.clock() };
  }

  private focusedChatStreams = new Set<string>();

  // The desktop has up to four attached chat panes. Reuse the shared cache's
  // existing focus pin so traffic in other streams cannot evict their history.
  setFocusedChatStreams(streamIds: readonly string[]): void {
    const focused = new Set(streamIds.filter(Boolean));
    let next = this.state;
    for (const streamId of focused) {
      if (next.eventBucketsByStream?.[streamId]?.explicitPins?.focused) continue;
      next = mutatePentacleEventBuckets(next, { type: 'set-pin', streamId, pin: 'focused', pinned: true });
    }
    for (const streamId of this.focusedChatStreams) {
      if (focused.has(streamId) || !next.eventBucketsByStream?.[streamId]?.explicitPins?.focused) continue;
      next = mutatePentacleEventBuckets(next, { type: 'set-pin', streamId, pin: 'focused', pinned: false });
    }
    this.focusedChatStreams = focused;
    // History expansion lasts only while the chat stays attached.
    const expanded = next.historyExpandedStreamIds ?? [];
    if (expanded.some((streamId) => !focused.has(streamId))) {
      next = { ...next, historyExpandedStreamIds: expanded.filter((streamId) => focused.has(streamId)) };
    }
    if (next !== this.state) {
      logTelemetry('chat.history.pins_changed', {
        subsystem: 'chat_history', bug_ref: 'web_stream_history_recurrence', stream_ids: [...focused],
      });
      this.setState(next);
    }
  }

  // The operator paged older history for this stream: lift its per-stream event
  // cap (otherwise the cap evicts the just-fetched older pages) until detached.
  setHistoryExpanded(streamId: string): void {
    const current = this.state.historyExpandedStreamIds ?? [];
    if (current.includes(streamId)) return;
    this.setState({ ...this.state, historyExpandedStreamIds: [...current, streamId] });
  }

  /** Current immutable read-path state. */
  getState(): PentacleStreamState {
    return this.state;
  }

  getLimits(): PentacleLimit[] {
    return this.limits.map((limit) => ({ ...limit }));
  }

  getLimitsHealth(): PentacleLimitsHealth | null {
    if (!this.limitsHealth) return null;
    return {
      schema_version: 1,
      claude: {
        ...this.limitsHealth.claude,
        error: this.limitsHealth.claude.error ? { ...this.limitsHealth.claude.error } : null,
      },
    };
  }

  /**
   * Subscribe to state changes. Returns an unsubscribe function. Mirrors the
   * mobile store's subscribe contract (listeners are called after each applied
   * frame that produced a new state object).
   */
  subscribe(listener: ChatStoreListener): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  // ── Chat-model selectors (for Phase 4 consumption) ──────────────
  selectChatList(filter: 'all' | string = 'all'): PentacleChatListItem[] {
    return selectChatList(this.state, filter);
  }

  selectSessionDetail(
    streamId: string,
    options?: Parameters<typeof selectSessionDetail>[2],
  ): PentacleSessionDetail | null {
    const detail = selectSessionDetail(this.state, streamId, options);
    if (!detail) return null;
    // Renderer-local bridge for now: rebuilding this map on each render belongs
    // in chat-core when its shared event-to-row projection carries meta.voice.
    const voices = new Map<string, VoiceMetadata>();
    for (const event of selectPentacleDerivedEventIndex(this.state).byStream.get(streamId) ?? []) {
      const voice = validVoiceMetadata((event as PentacleEvent & { meta?: { voice?: unknown } }).meta?.voice);
      if (!voice) continue;
      // Match the core's stable row identity, including reconciled echoes.
      // Top-level meta.voice is persisted on both live and history wire events.
      const seq = event.correlatedDaemonSeq ?? event.daemon_seq;
      if (Number.isFinite(seq) && seq >= 0) voices.set(`${streamId}:${seq}`, voice);
      if (event.optimistic_id) voices.set(`${streamId}:optimistic:${event.optimistic_id}`, voice);
    }
    return { ...detail, transcriptItems: detail.transcriptItems.map(item => {
      const voice = voices.get(item.eventKey || '');
      const send = item.optimisticId && this.state.optimisticSends?.[item.optimisticId];
      const sent = (send?.status === 'acked' && send.provider_queued !== true)
        || (!!item.optimisticId && this.echoedSentCaptions.get(item.optimisticId)?.streamId === streamId);
      const waiting = send?.status === 'indeterminate' && approvalWaiting(send);
      if (!voice && !sent && !waiting) return item;
      return { ...item,
        ...(waiting ? { approvalPromptWaiting: true } : {}),
        ...(sent ? { receiptCaption: 'sent' as const } : {}),
        ...(voice && (item.isUser || item.displayRule === 'bubble:user') ? { voice } : {}),
      };
    }) };
  }

  // Phase 6b harness helper: count persisted (non-DRAFT) events for a stream.
  // Only called when the diagnostics hook is installed.
  private countEventsForStream(streamId: string): number {
    let count = 0;
    for (const event of this.state.events) {
      if (event.stream_id === streamId && event.kind !== 'DRAFT') count += 1;
    }
    return count;
  }

  private setState(next: PentacleStreamState, beforeNotify?: () => void): void {
    if (next === this.state) { beforeNotify?.(); return; }
    for (const streamId of Object.keys(this.workingElapsedAnchors)) {
      const previous = this.state.sessions.find(item => item.stream_id === streamId);
      const session = next.sessions.find(item => item.stream_id === streamId);
      if (session?.session_kind === 'assistant_composite') continue;
      const priorTurn = this.state.workingByStream?.[streamId];
      const turn = next.workingByStream?.[streamId];
      if (!session || previous?.session_generation !== session.session_generation
          || (priorTurn && priorTurn.phase !== 'idle' && (!turn || turn.phase === 'idle'))
          || (this.hasConfirmedWork(previous, this.state) && !this.hasConfirmedWork(session, next))) {
        delete this.workingElapsedAnchors[streamId];
      }
    }
    // The shared reducer prunes optimistic state on echo. Retain only captions
    // that were already Sent and now have a correlated local USER row.
    let nextEvents: ReturnType<typeof selectPentacleDerivedEventIndex> | undefined;
    const events = () => nextEvents ??= selectPentacleDerivedEventIndex(next);
    const latestKeys = new Map<string, string | undefined>();
    const latestUserKey = (streamId: string): string | undefined => {
      if (!latestKeys.has(streamId)) {
        const detail = selectSessionDetail(next, streamId);
        const latest = detail?.transcriptItems.filter(item => item.isUser).at(-1);
        latestKeys.set(streamId, latest ? (latest.optimisticId ? `optimistic:${latest.optimisticId}` : `event:${latest.eventKey || latest.id}`) : undefined);
      }
      return latestKeys.get(streamId);
    };
    for (const [id, send] of Object.entries(this.state.optimisticSends ?? {})) {
      if (send.status !== 'acked' || send.provider_queued || next.optimisticSends?.[id]) continue;
      const correlated = events().byStream.get(send.stream_id)?.some(event => event.optimistic_id === id
        && event.client_origin === true && Number.isFinite(event.correlatedDaemonSeq));
      const latest = correlated && latestUserKey(send.stream_id);
      if (latest) this.echoedSentCaptions.set(id, { streamId: send.stream_id, latestUserKey: latest });
    }
    for (const [id, saved] of this.echoedSentCaptions) {
      const live = next.optimisticSends?.[id];
      if ((live && live.status !== 'acked') || saved.latestUserKey !== latestUserKey(saved.streamId)
          || !events().byStream.get(saved.streamId)?.some(event => event.optimistic_id === id)) {
        this.echoedSentCaptions.delete(id);
      }
    }
    this.state = next;
    for (const [streamId, id] of this.summaryOwners) {
      const record = this.summaryWrites.get(id);
      const session = next.sessions.find(item => item.stream_id === streamId);
      if (!record || !session || session.session_generation !== record.generation
          || !next.optimisticSends?.[id] || !sameSummary(summaryFields(session), record.written)) this.summaryOwners.delete(streamId);
    }
    for (const [id, record] of this.summaryWrites) {
      if (next.optimisticSends?.[id]) continue;
      // A pruned predecessor became authoritative; retain its summary as a
      // value, but no longer treat its local identity as an owner.
      for (const other of this.summaryWrites.values()) if (other.previousOwner === id) other.previousOwner = undefined;
      this.summaryWrites.delete(id);
    }
    for (const [requestId, timer] of this.proofBoundTimers) {
      const id = next.optimisticByRequestId?.[requestId];
      const send = id && next.optimisticSends?.[id];
      if (!send || send.request_id !== requestId || send.status !== 'indeterminate') {
        clearTimeout(timer); this.proofBoundTimers.delete(requestId);
      }
    }
    for (const [requestId, tracking] of this.receiptTracking) {
      const send = next.optimisticSends?.[tracking.optimisticId];
      if (!send || send.request_id !== requestId || ['echoed', 'reconciled', 'cancelled'].includes(send.status)) this.stopReceiptTracking(requestId);
    }
    for (const id of this.originalRequests.keys()) if (!next.optimisticSends?.[id]) this.originalRequests.delete(id);
    for (const id of this.voiceMetas.keys()) {
      const send = next.optimisticSends?.[id];
      if (!send || (send.status === 'acked' && !this.receiptTracking.get(send.request_id)?.assumedSent) || send.status === 'cancelled') this.voiceMetas.delete(id);
    }
    for (const [id, recovery] of this.webRecovery) {
      const send = next.optimisticSends?.[recovery.optimisticId];
      if (!send || send.request_id !== id || send.provider_queued
          || ['acked', 'echoed', 'reconciled', 'failed', 'cancelled'].includes(send.status)) this.webRecovery.delete(id);
    }
    for (const id of this.sendSessionGenerations.keys()) {
      if (!next.optimisticSends?.[id]) this.sendSessionGenerations.delete(id);
    }
    for (const id of this.registeredSends.keys()) if (!next.optimisticSends?.[id]) this.registeredSends.delete(id);
    this.reconcileQueueEscapesAndNotices();
    beforeNotify?.();
    this.notifyListeners();
  }

  private reconcileQueueEscapesAndNotices(): void {
    for (const streamId of this.queueEscapes.keys()) this.queueEscapeBudget(streamId);
    for (const streamId of Object.keys(this.composerNotices)) {
      const idle = this.getTurnPhase(streamId) === 'idle';
      // A Stop notice outlives its cleared turn and ends when a new turn starts; any other notice ends with its turn.
      if (idle !== this.stoppedNoticeStreams.has(streamId)) this.setComposerNotice(streamId, '');
    }
  }

  private notifyListeners(): void {
    for (const listener of this.listeners) listener(this.state);
  }

  // ── Phase 5: optimistic send + turn phase ───────────────────────

  /**
   * Current turn/working phase for a stream (for send-button gating). Returns
   * 'idle' when no turn is in flight. Mirrors mobile's
   * workingByStream[streamId]?.phase read in the composer.
   */
  getTurnPhase(streamId: string): 'idle' | 'pending' | 'working' {
    if (this.state.sessions.some(session => session.stream_id === streamId && session.session_kind === 'assistant_composite')) return 'idle';
    return (this.state.workingByStream?.[streamId] as TurnState | undefined)?.phase ?? 'idle';
  }

  private hasConfirmedWork(session: PentacleSessionSummary | undefined, state = this.state): boolean {
    if (!session) return false;
    const id = session.stream_id;
    return session.working === true || state.drafts?.[id]?.raw?.working === true
      || state.workingByStream?.[id]?.phase === 'working';
  }

  /** Full turn state for a stream (or undefined when idle/unknown). */
  getTurnState(streamId: string): TurnState | undefined {
    return this.state.workingByStream?.[streamId] as TurnState | undefined;
  }

  /** Delivery or interrupt notice for the composer. */
  getComposerNotice(streamId: string): string {
    return streamId ? this.composerNotices[streamId] ?? '' : '';
  }

  private hasProviderQueuedRows(streamId: string): boolean {
    const generation = this.state.sessions.find(session => session.stream_id === streamId)?.session_generation;
    return !!generation && this.providerQueuedIds(streamId, generation).length > 0;
  }

  private providerQueuedIds(streamId: string, generation: string): string[] {
    return Object.keys(this.state.optimisticSends ?? {}).filter(id => this.providerQueueRowPending(streamId, id, generation));
  }

  private providerQueueRowPending(streamId: string, optimisticId: string, generation: string): boolean {
    const send = this.state.optimisticSends?.[optimisticId];
    // Uncertain delivery disables its button but does not prove the native queue drained.
    return this.sendSessionGenerations.get(optimisticId) === generation
      && !!send && send.stream_id === streamId && send.provider_queued === true
      && !['failed', 'cancelled', 'echoed', 'reconciled'].includes(send.status);
  }

  private queueEscapeBudget(streamId: string): QueueEscapeBudget | undefined {
    const budget = this.queueEscapes.get(streamId);
    if (!budget) return undefined;
    const session = this.state.sessions.find(item => item.stream_id === streamId);
    if (!session || session.session_generation !== budget.generation || session.status === 'closed') {
      this.queueEscapes.delete(streamId);
      return undefined;
    }
    for (const id of budget.rows) {
      if (!this.providerQueueRowPending(streamId, id, budget.generation)) budget.rows.delete(id);
    }
    if (!budget.rows.size) this.queueEscapes.delete(streamId);
    return budget.rows.size ? budget : undefined;
  }

  private reserveQueueEscape(streamId: string, generation?: string): QueueEscapeBudget | undefined {
    if (!generation || this.state.sessions.find(item => item.stream_id === streamId)?.session_generation !== generation) return undefined;
    const rows = new Set(this.providerQueuedIds(streamId, generation));
    if (!rows.size) return undefined;
    const budget = { generation, rows };
    this.queueEscapes.set(streamId, budget);
    return budget;
  }

  private releaseQueueEscape(streamId: string, budget: QueueEscapeBudget | undefined): void {
    if (budget && this.queueEscapes.get(streamId) === budget) this.queueEscapes.delete(streamId);
  }

  private setComposerNotice(streamId: string, notice: string, afterTurn = false): void {
    if (notice) this.composerNotices[streamId] = notice;
    else delete this.composerNotices[streamId];
    if (afterTurn && notice) this.stoppedNoticeStreams.add(streamId);
    else this.stoppedNoticeStreams.delete(streamId);
  }

  getInterruptState(streamId: string): ChatInterruptState | null {
    if (!streamId) return null;
    this.reconcileInterruptStateForStream(streamId);
    return this.interruptStates[streamId] ?? null;
  }

  getReturnedToPromptDraft(streamId: string): ReturnedToPromptDraft | null {
    if (!streamId) return null;
    let best: ReturnedToPromptDraft | null = null;
    for (const send of Object.values(this.state.optimisticSends ?? {})) {
      if (!send || send.stream_id !== streamId || send.status !== 'returned_to_prompt') continue;
      const text = String(send.text || '');
      if (!text.trim()) continue;
      const returnedAt = typeof send.returned_at === 'number' ? send.returned_at : send.created_at;
      if (!best || returnedAt >= best.returnedAt) {
        best = { optimisticId: send.optimistic_id, text, returnedAt };
      }
    }
    return best;
  }

  /**
   * The pending agent-asked question for a stream (claude AskUserQuestion
   * selector), as set by the daemon on the session summary. Returns null when
   * no question is pending. Backward-compatible: reads the same `question`
   * field the daemon writes onto the session summary frame.
   */
  getQuestion(streamId: string): PentacleQuestion | null {
    const session = this.state.sessions.find((item) => item.stream_id === streamId);
    return session?.question ?? null;
  }

  /**
   * Pure: is this turn eligible for a stale-settle? Only a turn that is actively
   * 'working' AND has already produced a server reply (firstServerEventAt set)
   * is eligible — a 'pending' turn (send not yet acknowledged) or one with no
   * reply yet is left alone. Exported-via-static for unit testing.
   */
  static isTurnStaleEligible(turn: TurnState | undefined): boolean {
    return !!turn && turn.phase === 'working' && typeof turn.firstServerEventAt === 'number';
  }

  /**
   * (Re)arm the stale-turn settle timer for a stream. Called after each server
   * event / working.state for a stream with an in-flight turn; re-arming means
   * the timer only fires after the grace window of NO further activity.
   */
  private armStaleTurnSettle(streamId: string): void {
    if (typeof setTimeout !== 'function' || !streamId) return;
    const existing = this.staleTurnTimers[streamId];
    if (existing) clearTimeout(existing);
    if (this.state.sessions.some(session => session.stream_id === streamId && session.session_kind === 'assistant_composite')) return;
    const turn = this.getTurnState(streamId);
    if (!ChatStoreController.isTurnStaleEligible(turn)) {
      delete this.staleTurnTimers[streamId];
      return;
    }
    // Capture this turn's identity so a timer armed for turn A can never settle
    // a later turn B for the same stream (e.g. if A was already cleared by a
    // snapshot/inventory falling edge and B started before A's timer fired).
    const armedId = ChatStoreController.turnIdentity(turn);
    this.staleTurnTimers[streamId] = setTimeout(() => {
      delete this.staleTurnTimers[streamId];
      this.maybeSettleStaleTurn(streamId, armedId);
    }, STALE_TURN_GRACE_MS);
    // Don't keep the event loop alive for this timer (Node/tests).
    const t = this.staleTurnTimers[streamId] as unknown as { unref?: () => void };
    if (typeof t?.unref === 'function') t.unref();
  }

  /** Stable per-turn identity used to guard the settle against stale timers. */
  private static turnIdentity(turn: TurnState | undefined): string {
    return turn ? `${turn.optimisticId ?? ''}:${turn.sentAt ?? ''}:${turn.firstServerEventAt ?? ''}` : '';
  }

  /**
   * Settle a still-'working' turn to idle (composer re-enable) if it is still
   * eligible AND still the same turn the timer was armed for (identity match).
   */
  private maybeSettleStaleTurn(streamId: string, armedId: string): void {
    if (this.state.sessions.some(session => session.stream_id === streamId && session.session_kind === 'assistant_composite')) return;
    const turn = this.getTurnState(streamId);
    if (!ChatStoreController.isTurnStaleEligible(turn)) return;
    if (ChatStoreController.turnIdentity(turn) !== armedId) return;
    // B2: a settled turn has no live elapsed — drop the anchor so the timer
    // hides/resets rather than continuing to interpolate a stale value.
    delete this.workingElapsedAnchors[streamId];
    this.setState(clearPentacleTurn(this.state, streamId));
  }

  /** Clear all pending settle timers (tests / teardown). */
  dispose(): void {
    this.sendSessionGenerations.clear();
    this.registeredSends.clear();
    for (const id of this.receiptTracking.keys()) this.stopReceiptTracking(id);
    this.originalRequests.clear();
    for (const timer of this.proofBoundTimers.values()) clearTimeout(timer);
    this.proofBoundTimers.clear();
    this.echoedSentCaptions.clear();
    this.summaryWrites.clear();
    this.summaryOwners.clear();
    this.sendDispatches.clear();
    this.reconcilingDispatches.clear();
    this.webRecovery.clear();
    this.webReady = false;
    this.disposed = true;
    this.queueEscapes.clear();
    for (const id of Object.keys(this.staleTurnTimers)) {
      clearTimeout(this.staleTurnTimers[id]);
      delete this.staleTurnTimers[id];
    }
  }

  private nextOptimisticId(streamId: string): string {
    const short = String(streamId || 'stream').replace(/[^a-zA-Z0-9_-]/g, '_').slice(0, 48) || 'stream';
    // All input IDs must remain distinct across tabs, clients and reloads: a
    // delayed echo can settle a same-stream send by ID alone. getRandomValues
    // also works on HTTP hosts where randomUUID may be unavailable. Retries
    // and reconnect replays reuse the stored ID rather than allocating again.
    const nonce = Array.from(globalThis.crypto.getRandomValues(new Uint32Array(4)),
      word => word.toString(16).padStart(8, '0')).join('');
    return `optimistic_${short}_${nonce}`;
  }

  private nextRequestId(prefix: string): string {
    return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  }

  /**
   * Mobile-faithful server-USER-echo reconciliation. Finds an in-flight
   * optimistic send matching this server event (same stream + text within the
   * reconcile window) and, if found, drops the client row + keeps the server
   * event + prunes the optimistic via reconcileOptimisticSendWithServerEvent.
   * Otherwise applies the event plainly. Returns the next state (does NOT call
   * setState; callers do).
   */
  private applyServerUserEventWithReconciliation(event: PentacleEvent): PentacleStreamState {
    const optimisticId = this.findMatchingOptimisticId(event);
    if (!optimisticId) {
      return applyPentacleEvent(this.state, event);
    }
    // Optimistic reconciled by the server USER echo (the send is now 'echoed':
    // client row dropped, server event kept, optimistic pruned). Mirrors
    // mobile's optimistic_reconciled beacon.
    logTelemetry(TELEMETRY_EVENTS.CHAT_COMPOSE_OPTIMISTIC_RECONCILED, {
      stream_id: event.stream_id,
      optimistic_id: optimisticId,
      daemon_seq: event.daemon_seq,
    });
    return reconcileOptimisticSendWithServerEvent(this.state, optimisticId, event);
  }

  private findMatchingOptimisticId(event: PentacleEvent): string | null {
    for (const [optimisticId, optimistic] of Object.entries(this.state.optimisticSends ?? {})) {
      // B4: a HELD (turn_queued) send is not on the wire — exclude it from
      // reconciliation so a server echo of a different in-flight message with
      // the same text cannot prune the queued message before it is dispatched.
      if (optimistic.turn_queued === true) continue;
      const reconcilable = optimistic.status === 'queued'
        || optimistic.status === 'dispatched'
        || optimistic.status === 'acked'
        || optimistic.status === 'indeterminate'
        || optimistic.status === 'echoed';
      if (!reconcilable) continue;
      if (optimisticMatchesServerUser(optimistic, event, OPTIMISTIC_RECONCILE_WINDOW_MS)) {
        return optimisticId;
      }
    }
    return null;
  }

  /**
   * Optimistic send entry point (the desktop analogue of mobile's sendTurn →
   * appendOptimisticUserMessage → sendPentacleMessage). Synchronously:
   *   1. insert the optimistic USER event + dispatch a correlated
   *      (renderer-owned request_id) send immediately;
   *   2. start a local pending turn only when the stream was idle before this
   *      send. If the agent is already working, the provider CLI owns the
   *      native queue; the operator's message is transmitted without replacing
   *      the visible running turn.
   * Returns the optimistic_id ('' only on empty/invalid input).
   */
  sendTurn(streamId: string, text: string, attachments: ChatAttachment[] = [], reply: { reply_to_message_id?: string; reply_to_question_id?: string; meta?: VoiceMeta; identity?: { requestId: string; optimisticId: string; originalRequest?: unknown }; registered?: RegisteredSend } = {}): string {
    const literal = String(text || '');
    const composite = this.state.sessions.find(item => item.stream_id === streamId)?.session_kind === 'assistant_composite';
    if (this.disposed) return '';
    const sendText = composite ? literal : literal.trim();
    const sendAttachments = Array.isArray(attachments) ? structuredClone(attachments.filter((item) => item && item.key && item.mime)) : [];
    if (!streamId || (!sendText.trim() && sendAttachments.length === 0)) return '';
    // A genuinely new USER send starts the normal latest-row caption policy.
    for (const [id, saved] of this.echoedSentCaptions) if (saved.streamId === streamId) this.echoedSentCaptions.delete(id);

    // A committed outbound unit the daemon gave back keeps its identity, so receipts coalesce.
    const optimisticId = reply.identity?.optimisticId || this.nextOptimisticId(streamId);
    const requestId = reply.identity?.requestId || this.nextRequestId('send');
    const now = Date.now();
    const generation = this.socketGeneration;
    const beginTurn = this.getTurnPhase(streamId) === 'idle';
    this.setComposerNotice(streamId, '');
    const sessionGeneration = this.state.sessions.find(item => item.stream_id === streamId)?.session_generation;
    if (sessionGeneration) this.sendSessionGenerations.set(optimisticId, sessionGeneration);

    const previousSession = this.state.sessions.find(item => item.stream_id === streamId);
    const previousOwner = this.summaryOwners.get(streamId);
    let optimistic = sendOptimisticMessage(this.state, {
      streamId,
      text: sendText,
      optimisticId,
      requestId,
      createdAt: now,
      windowStartedAt: this.state.connected ? now : null,
      socketGeneration: generation,
      beginTurn,
      replyToMessageId: reply.reply_to_message_id,
      replyToQuestionId: reply.reply_to_question_id,
      ...(sendAttachments.length ? { attachments: sendAttachments } : {}),
    });
    // The ordinary send reducer owns the row and its lifecycle. Seed only its
    // additive renderer metadata before listeners see the optimistic row.
    const voice = validVoiceMetadata(reply.meta?.voice);
    if (voice) {
      const event = selectPentacleDerivedEventIndex(optimistic).byStream.get(streamId)?.find(item => item.optimistic_id === optimisticId);
      if (event) optimistic = mutatePentacleEventBuckets(optimistic, {
        type: 'optimistic-replace', streamId, optimisticId,
        event: { ...event, meta: { voice } } as PentacleEvent,
      });
    }
    const writtenSession = optimistic.sessions.find(item => item.stream_id === streamId);
    const ownEvent = selectPentacleDerivedEventIndex(optimistic).byStream.get(streamId)?.find(item => item.optimistic_id === optimisticId);
    if (previousSession && writtenSession && ownEvent && ownEvent.client_origin === true
        && writtenSession.last_text === ownEvent.text && writtenSession.last_kind === ownEvent.kind
        && writtenSession.last_event_at === ownEvent.timestamp) {
      const previousRecord = previousOwner && this.summaryWrites.get(previousOwner);
      const priorOwner = previousRecord && sameSummary(summaryFields(previousSession), previousRecord.written) ? previousOwner : undefined;
      this.summaryWrites.set(optimisticId, { streamId, generation: writtenSession.session_generation,
        previous: summaryFields(previousSession), previousOwner: priorOwner, written: summaryFields(writtenSession) });
      this.summaryOwners.set(streamId, optimisticId);
    }
    if (reply.registered) this.registeredSends.set(optimisticId, reply.registered);
    this.setState(optimistic);

    // Optimistic-send lifecycle telemetry (mirrors mobile's beacons). Routed
    // through the shared sink; the dev/CI harness captures it. The default sink
    // only logs, so production rendering is unaffected.
    logTelemetry(TELEMETRY_EVENTS.CHAT_COMPOSE_OPTIMISTIC_INSERT, {
      stream_id: streamId,
      optimistic_id: optimisticId,
      request_id: requestId,
    });

    if (reply.meta?.voice) this.voiceMetas.set(optimisticId, structuredClone(reply.meta));
    if (reply.identity?.originalRequest) this.originalRequests.set(optimisticId, structuredClone(reply.identity.originalRequest));
    this.recordOperatorRoute('ordinary', streamId, requestId);
    this.dispatchOptimistic(streamId, optimisticId, requestId, sendText, generation, sendAttachments);

    return optimisticId;
  }

  /** Known failures start a new attempt; uncertain sends reconcile the original. */
  retryOptimisticSend(optimisticId: string): boolean {
    const send = this.state.optimisticSends?.[optimisticId];
    if (!send || (send.status !== 'failed' && send.status !== 'indeterminate')) return false;
    const uncertain = send.status === 'indeterminate';
    if (this.sendDispatches.has(send.request_id)) return false;
    if (uncertain && send.action_committed === true) {
      if (!this.receiptTracking.has(send.request_id)) return false;
      void this.queryReceipt(send.request_id, false);
      return true;
    }
    const requestId = uncertain ? send.request_id : this.nextRequestId('retry');
    const session = this.state.sessions.find(item => item.stream_id === send.stream_id);
    const generation = session?.session_generation;
    if (generation) this.sendSessionGenerations.set(optimisticId, generation);
    else this.sendSessionGenerations.delete(optimisticId);
    if (!uncertain) {
      this.stopReceiptTracking(send.request_id);
      const now = Date.now();
      let next = rearmOptimisticSend(this.state, optimisticId, now);
      next = recordOptimisticSendAcceptanceByRequestId(next, send.request_id, { action_committed: false });
      next = this.startFreshAttempt(next, optimisticId, requestId, now);
      if (session?.session_kind !== 'assistant_composite' && this.getTurnPhase(send.stream_id) === 'idle'
          && !this.hasConfirmedWork(session) && !this.hasProviderQueuedRows(send.stream_id)) {
        next = beginPentacleTurn(next, send.stream_id, optimisticId, now);
      }
      this.setState(next);
    }
    const retry = this.state.optimisticSends?.[optimisticId];
    if (!retry) return false;
    this.dispatchOptimistic(retry.stream_id, optimisticId, requestId, retry.text, this.socketGeneration, retry.attachments ?? [], uncertain);
    logTelemetry(TELEMETRY_EVENTS.CHAT_COMPOSE_OPTIMISTIC_INSERT, {
      stream_id: retry.stream_id,
      optimistic_id: optimisticId,
      request_id: requestId,
      retry: true,
    });
    return true;
  }

  discardFailedOptimisticSend(optimisticId: string): boolean {
    const send = this.state.optimisticSends?.[optimisticId];
    if (!send || (send.status !== 'failed' && !(send.status === 'indeterminate' && approvalWaiting(send)))) return false;
    this.stopReceiptTracking(send.request_id);
    this.webRecovery.delete(send.request_id);
    this.voiceMetas.delete(optimisticId);
    this.originalRequests.delete(optimisticId);
    this.sendSessionGenerations.delete(optimisticId);
    this.registeredSends.delete(optimisticId);
    const write = this.summaryWrites.get(optimisticId);
    const ownerId = this.summaryOwners.get(send.stream_id);
    const owner = ownerId && this.summaryWrites.get(ownerId);
    let next = pruneOptimisticSend(this.state, optimisticId);
    next = mutatePentacleEventBuckets(next, { type: 'optimistic-remove', streamId: send.stream_id, optimisticId });
    const session = next.sessions.find(item => item.stream_id === send.stream_id);
    if (owner && session && session.session_generation === owner.generation
        && sameSummary(summaryFields(session), owner.written)) {
      // Walk past every still-local predecessor: even a remaining failed row
      // must not become the list preview after a discard.
      let predecessor = owner;
      let restored = predecessor.previous;
      const visited = new Set<string>();
      while (predecessor.previousOwner && !visited.has(predecessor.previousOwner)) {
        visited.add(predecessor.previousOwner);
        const prior = this.summaryWrites.get(predecessor.previousOwner);
        if (!prior || !sameSummary(restored, prior.written)) break;
        predecessor = prior;
        restored = prior.previous;
      }
      let restoredAt = Date.parse(String(restored.last_event_at || ''));
      for (const event of selectPentacleDerivedEventIndex(next).byStream.get(send.stream_id) ?? []) {
        const at = Date.parse(String(event.timestamp || ''));
        // Local optimistic rows are not history until correlated with a daemon
        // event. A surviving failed row must never become a summary fallback.
        if ((event.client_origin === true && !Number.isFinite(event.correlatedDaemonSeq))
            || event.kind === 'DRAFT' || !event.text || !Number.isFinite(at)
            || (Number.isFinite(restoredAt) && (at < restoredAt || (at === restoredAt && !!restored.last_text)))) continue;
        restored = { ...restored, last_text: event.text, last_kind: event.kind, last_event_at: event.timestamp };
        restoredAt = at;
      }
      next = { ...next, sessions: next.sessions.map(item => item === session ? { ...item, ...restored } : item) };
      this.summaryOwners.delete(send.stream_id);
    }
    // A later optimistic summary may have used this discarded row as its
    // predecessor. Skip it rather than resurrecting it on a later discard.
    if (write) for (const other of this.summaryWrites.values()) if (other.previousOwner === optimisticId) {
      other.previous = write.previous; other.previousOwner = write.previousOwner;
    }
    this.summaryWrites.delete(optimisticId);
    this.setState(next);
    return true;
  }

  /** Explicit USER-row action after the host refuses a question binding. */
  sendVoiceAsPlainNote(optimisticId: string): boolean {
    const send = this.state.optimisticSends?.[optimisticId];
    if (!send || send.status !== 'failed' || send.failure_reason !== 'voice_answers_invalid') return false;
    const meta = this.voiceMetas.get(optimisticId);
    if (!meta || !Object.prototype.hasOwnProperty.call(meta, 'voice_answers')) return false;
    const voice = validVoiceMetadata(meta.voice);
    if (!voice) return false;

    // Replace rather than mutate the captured metadata. Re-arm synchronously
    // before notifying listeners so another click cannot dispatch this twice.
    this.voiceMetas.set(optimisticId, { voice });
    const requestId = this.nextRequestId('retry');
    const now = Date.now();
    const rearmed = rearmOptimisticSend(this.state, optimisticId, now);
    const fresh = recordOptimisticSendAcceptanceByRequestId(rearmed, send.request_id, { action_committed: false });
    this.setState(this.startFreshAttempt(fresh, optimisticId, requestId, now));
    this.dispatchOptimistic(send.stream_id, optimisticId, requestId, send.text, this.socketGeneration, send.attachments ?? []);
    return true;
  }

  /** Browser transport epochs never alter the daemon reconnect generation. */
  webHostDisconnected(epoch: number): void {
    if (!Number.isInteger(epoch) || epoch < this.webEpoch || this.disposed) return;
    this.webEpoch = epoch;
    this.webReady = false;
    this.dropPushedFacts();
  }

  // A change may have been missed; the next accepted history read carries what is saved.
  private dropPushedFacts(): void {
    if (this.state.messageDuties || this.state.messageSummaries) {
      this.setState({ ...this.state, messageDuties: undefined, messageSummaries: undefined });
    }
  }

  /** Called only after a current, authenticated connected snapshot is merged. */
  webHostReady(epoch: number): void {
    if (!Number.isInteger(epoch) || epoch < this.webEpoch || this.disposed) return;
    this.webEpoch = epoch;
    this.webReady = true;
    this.drainWebRecovery();
    for (const id of this.receiptTracking.keys()) void this.queryReceipt(id, true);
  }

  private drainWebRecovery(): void {
    if (!this.webReady || this.disposed) return;
    for (const [requestId, recovery] of this.webRecovery) {
      const send = this.state.optimisticSends?.[recovery.optimisticId];
      if (!send || send.request_id !== requestId || send.provider_queued
          || ['acked', 'echoed', 'reconciled', 'failed', 'cancelled'].includes(send.status)) {
        this.webRecovery.delete(requestId);
        continue;
      }
      if (send.status !== 'indeterminate' || this.webEpoch <= recovery.lostEpoch
          || recovery.attemptedEpoch === this.webEpoch
          || Date.now() - this.attemptStartedAt(send) >= RECONNECT_REPLAY_MAX_AGE_MS) continue;
      if (send.action_committed === true) {
        this.webRecovery.delete(requestId);
        void this.queryReceipt(requestId, true);
        continue;
      }
      if (this.sendDispatches.has(requestId)) {
        // An explicit uncertain Retry joins this epoch's recovery. The original
        // interrupted invocation instead drains when its finally releases it.
        if (this.reconcilingDispatches.has(requestId)) recovery.attemptedEpoch = this.webEpoch;
        continue;
      }
      recovery.attemptedEpoch = this.webEpoch;
      this.dispatchOptimistic(send.stream_id, recovery.optimisticId, requestId,
        send.text, this.socketGeneration, send.attachments ?? [], true);
    }
  }

  private replayReconnectSurvivors(generation: number): void {
    // The replay helper orders by original row time, but its age predicate
    // must inspect the current attempt rather than the original row.
    const optimisticSends = Object.fromEntries(Object.entries(this.state.optimisticSends ?? {}).map(([id, send]) => [id,
      { ...send, created_at: this.attemptStartedAt(send), queued_at: send.queued_at ?? send.created_at }]));
    const replayState = { ...this.state, optimisticSends };
    for (const optimisticId of eligibleReconnectReplayOptimisticIds(replayState, generation)) {
      const send = this.state.optimisticSends?.[optimisticId];
      if (!send || this.webRecovery.has(send.request_id) || send.action_committed === true) continue;
      this.dispatchOptimistic(send.stream_id, optimisticId, send.request_id, send.text, generation, send.attachments ?? [], false, true);
      logTelemetry(TELEMETRY_EVENTS.CHAT_COMPOSE_OPTIMISTIC_INSERT, {
        stream_id: send.stream_id,
        optimistic_id: optimisticId,
        request_id: send.request_id,
        replay: true,
      });
    }
  }

  /**
   * Put an optimistic send on the wire via the injected bridge and resolve its
   * lifecycle: dispatched on success, failed/indeterminate on error.
   */
  private dispatchOptimistic(streamId: string, optimisticId: string, requestId: string, text: string, generation: number, attachments: ChatAttachment[] = [], reconciling = false, reconnectReplay = false): void {
    if (this.disposed || !this.sendBridge || this.sendDispatches.has(requestId)) return;
    this.sendDispatches.add(requestId);
    if (reconciling) this.reconcilingDispatches.add(requestId);
    let refused: RegisteredSend['onRefused'];
    Promise.resolve()
      .then(async () => {
        const eligible = () => {
          const current = this.state.optimisticSends?.[optimisticId];
          return !this.disposed && current?.request_id === requestId
            && !['acked', 'echoed', 'reconciled', 'cancelled', 'failed'].includes(current.status)
            && !((reconciling || reconnectReplay) && current.action_committed === true);
        };
        if (!eligible()) return undefined;
        const registered = this.registeredSends.get(optimisticId);
        if (registered) {
          try {
            await registered.verify();
            if (registered.waits) generation = this.socketGeneration;
            else if (this.socketGeneration !== generation) throw new Error("Couldn’t verify the thread’s agent. Your draft is saved.");
          } catch (error) {
            try { registered.onRefused?.(error); } catch (_) { /* The delivery state still records the refusal. */ }
            delete registered.onRefused;
            if (eligible()) this.setComposerNotice(streamId, error instanceof Error ? error.message : String(error));
            throw Object.assign(error instanceof Error ? error : new Error(String(error)), { registeredRefusal: true });
          }
          if (!eligible()) return undefined;
        }
        const chat = registered?.verify.registration;
        refused = registered?.onRefused;
        const result = this.sendBridge!({
        streamId,
        text,
        requestId,
        optimisticId,
        meta: this.voiceMetas.get(optimisticId),
        replyToMessageId: this.state.optimisticSends?.[optimisticId]?.reply_to_message_id,
        replyToQuestionId: this.state.optimisticSends?.[optimisticId]?.reply_to_question_id,
        ...(chat ? { expectedChat: { thread_id: chat.threadId, generation: chat.generation } } : {}),
        ...(attachments.length ? { attachments } : {}),
        });
        if (registered) {
          const admitted = registered.onAdmitted;
          delete registered.onAdmitted;
          delete registered.onRefused;
          try { admitted?.(); } catch (_) { /* A local view callback cannot change the delivery receipt. */ }
        }
        return result;
      })
      .then((result) => {
        if (this.disposed) return;
        if (result && result.ok === false) {
          const changed = result.code === 'thread_chat_stale' ? 'The thread’s agent changed.' : '';
          if (changed) try { refused?.(new Error(changed)); } catch (_) { /* The failed row still records the refusal. */ }
          this.resolveSendDispatchError(streamId, optimisticId, requestId, changed || String('error_code' in result && result.error_code === 'voice_answers_invalid' ? result.error_code : result.error || 'send_error'), reconciling);
          return;
        }
        if (result?.reason === 'provider_prompt_waiting' && result.action_committed === true) {
          this.applyFrame({ ...result, type: 'send.result', request_id: requestId });
          return;
        }
        let next = markOptimisticDispatchedByRequestId(this.state, requestId, Date.now(), generation);
        if (result?.provider_queued === true) next = markOptimisticProviderQueuedByRequestId(next, requestId);
        this.setState(next);
      })
      .catch((error: unknown) => {
        const transport = error as { code?: unknown; webEpoch?: unknown; registeredRefusal?: boolean } | null;
        const lostEpoch = transport?.code === 'pentacle_web_host_connection_lost'
          && Number.isInteger(transport.webEpoch) && error instanceof Error
          && error.message === 'pentacle web host connection lost' ? Number(transport.webEpoch) : undefined;
        this.resolveSendDispatchError(streamId, optimisticId, requestId,
          error instanceof Error ? error.message : String(error || 'send_error'), reconciling || (reconnectReplay && transport?.registeredRefusal === true), lostEpoch);
      })
      .finally(() => {
        this.sendDispatches.delete(requestId);
        this.reconcilingDispatches.delete(requestId);
        this.drainWebRecovery();
        void this.queryReceipt(requestId, false);
      });
  }

  canSendQueuedNow(streamId: string, optimisticId: string): boolean {
    const session = this.state.sessions.find(item => item.stream_id === streamId);
    const send = this.state.optimisticSends?.[optimisticId];
    return !this.disposed && !!this.queuedSendNowBridge && session?.status !== 'closed'
      && session?.capabilities?.queued_send_now === true && !!session.session_generation
      && this.providerQueueRowPending(streamId, optimisticId, session.session_generation)
      && !!send?.request_id && !['indeterminate', 'retrying'].includes(send.status)
      && !this.queuedSendNowDispatches.has(send.request_id);
  }

  sendQueuedNow(streamId: string, optimisticId: string): boolean {
    if (!this.canSendQueuedNow(streamId, optimisticId)) return false;
    const requestId = this.state.optimisticSends![optimisticId].request_id;
    const generation = this.state.sessions.find(item => item.stream_id === streamId)!.session_generation!;
    this.queuedSendNowDispatches.add(requestId);
    this.recordOperatorRoute('queued_now', streamId, requestId);
    this.notifyListeners();
    Promise.resolve().then(async () => {
      const registered = this.registeredSends.get(optimisticId);
      if (registered) await registered.verify();
      const session = this.state.sessions.find(item => item.stream_id === streamId);
      const send = this.state.optimisticSends?.[optimisticId];
      if (this.disposed || session?.session_generation !== generation || session?.status === 'closed'
          || session?.capabilities?.queued_send_now !== true || send?.request_id !== requestId
          || !this.providerQueueRowPending(streamId, optimisticId, generation) || send.status === 'indeterminate') return;
      return this.queuedSendNowBridge!({ streamId, originalRequestId: requestId, optimisticId,
        expectedSessionGeneration: generation });
    }).then(result => {
      if (!this.disposed && result?.ok === false) this.setComposerNotice(streamId, result.error || 'Send now did not take.');
    }).catch(error => {
      if (!this.disposed) this.setComposerNotice(streamId, error instanceof Error ? error.message : 'Send now did not take.');
    }).finally(() => {
      this.queuedSendNowDispatches.delete(requestId);
      if (!this.disposed) this.notifyListeners();
    });
    return true;
  }

  private recordOperatorRoute(action: 'ordinary' | 'queued_now', streamId: string, identity: string): void {
    const session = this.state.sessions.find(item => item.stream_id === streamId);
    // A bounded correlation hash, never message text or attachment/account data.
    let hash = 2166136261;
    for (let i = 0; i < identity.length; i++) hash = Math.imul(hash ^ identity.charCodeAt(i), 16777619);
    console.info('[send_now]', {
      subsystem: 'send_now', bug_ref: 'send_now_interrupt_loss_2026_10_28',
      origin: 'operator_renderer', action, route: action === 'ordinary' ? 'ordinary_intake' : 'provider_send_now',
      provider: session?.provider || 'unknown',
      provider_version: (session as (PentacleSessionSummary & { provider_version?: string }) | undefined)?.provider_version || 'unknown',
      generation: session?.session_generation || null, request_hash: (hash >>> 0).toString(16).padStart(8, '0'),
      cancel_dispatches: 0,
    });
  }

  private static normalizeInterruptConfirm(result: ChatInterruptResult | undefined): ChatInterruptConfirm {
    const confirm = String(result?.confirm || '');
    if (
      confirm === 'interrupted'
      || confirm === 'interrupt_unconfirmed'
      || confirm === 'not_working'
      || confirm === 'pane_unavailable'
      || confirm === 'coalesced'
    ) {
      return confirm;
    }
    if (result?.coalesced === true) return 'coalesced';
    if (result?.ok === false) return 'pane_unavailable';
    if (result?.interrupted === false) return 'not_working';
    return 'interrupted';
  }

  private static interruptMessageFor(confirm: ChatInterruptConfirm, error?: string): string {
    if (confirm === 'interrupt_unconfirmed' || confirm === 'pane_unavailable') {
      return error
        ? `Stop did not take (${error}). Press Esc again to retry.`
        : 'Stop did not take. Press Esc again to retry.';
    }
    return '';
  }

  private setInterruptState(streamId: string, state: ChatInterruptState | null): void {
    if (!streamId) return;
    if (state) this.interruptStates[streamId] = state;
    else delete this.interruptStates[streamId];
    this.notifyListeners();
  }

  private reconcileInterruptStateForStream(streamId: string): void {
    const state = this.interruptStates[streamId];
    if (!state) return;
    const budget = this.queueEscapeBudget(streamId);
    if (budget && budget.generation === state.expectedSessionGeneration) return;
    const turn = this.getTurnState(streamId);
    if (!turn) return;
    const currentTurnId = ChatStoreController.turnIdentity(turn);
    if (currentTurnId && currentTurnId !== state.turnId) {
      delete this.interruptStates[streamId];
    }
  }

  private requestInterrupt(streamId: string, turnId: string, optimisticId?: string, expectedSessionGeneration?: string): void {
    if (!this.cancelBridge) return;
    const requestedAt = Date.now();
    const budget = this.reserveQueueEscape(streamId, expectedSessionGeneration);
    const request: ChatInterruptState = {
      streamId,
      turnId,
      expectedSessionGeneration,
      optimisticId,
      pending: true,
      retryable: false,
      message: 'Stopping...',
      requestedAt,
    };
    this.setInterruptState(streamId, request);
    Promise.resolve()
      .then(() => this.cancelBridge!({ streamId, expectedSessionGeneration }))
      .then((result) => {
        if (this.interruptStates[streamId] !== request) return;
        const confirm = ChatStoreController.normalizeInterruptConfirm(result);
        const failed = result?.ok === false || confirm === 'pane_unavailable' || confirm === 'not_working';
        if (failed) this.releaseQueueEscape(streamId, budget);
        const retryable = (!budget || failed) && (confirm === 'interrupt_unconfirmed' || confirm === 'pane_unavailable');
        const error = result?.ok === false ? String(result.error || '') : undefined;
        this.setInterruptState(streamId, {
          streamId,
          turnId,
          expectedSessionGeneration,
          optimisticId,
          pending: false,
          retryable,
          confirm,
          message: budget && !failed && confirm === 'interrupt_unconfirmed'
            ? 'Stop requested. Waiting for queued messages to start.'
            : ChatStoreController.interruptMessageFor(confirm, error),
          requestedAt,
          resolvedAt: Date.now(),
          ...(error ? { error } : {}),
        });
        if (result && result.ok === false) {
          logTelemetry(TELEMETRY_EVENTS.CHAT_COMPOSE_OPTIMISTIC_FAILED, {
            stream_id: streamId, optimistic_id: optimisticId, reason: `interrupt_failed:${result.error || ''}`,
          });
        }
      })
      .catch((error: unknown) => {
        if (this.interruptStates[streamId] !== request) return;
        this.releaseQueueEscape(streamId, budget);
        const message = error instanceof Error ? error.message : String(error || '');
        this.setInterruptState(streamId, {
          streamId,
          turnId,
          expectedSessionGeneration,
          optimisticId,
          pending: false,
          retryable: true,
          confirm: 'pane_unavailable',
          message: ChatStoreController.interruptMessageFor('pane_unavailable', message),
          requestedAt,
          resolvedAt: Date.now(),
          error: message,
        });
        logTelemetry(TELEMETRY_EVENTS.CHAT_COMPOSE_OPTIMISTIC_FAILED, {
          stream_id: streamId, optimistic_id: optimisticId,
          reason: `interrupt_error:${message}`,
        });
      });
  }

  /**
   * B3: cancel "the latest chat" for a stream — the ESC / cancel-control entry
   * point. Two cases:
   *   A. An in-flight turn → interrupt the RUNNING agent (cancelBridge → daemon
   *      injects Escape, the ESC-in-terminal equivalent), and IMMEDIATELY clear
   *      the working/waiting indicator (don't wait for the 12s stale settle). If
   *      the turn's optimistic send had not yet confirmed delivery, mark it
   *      'cancelled'; if it was already echoed/acked the user message genuinely
   *      landed, so the bubble stays sent and only the response is interrupted.
   *      Native-queued sends have already been transmitted to the provider CLI,
   *      so they are not treated as local cancellable drafts.
   * Returns true if something was cancelled.
   */
  cancelTurn(streamId: string): boolean {
    if (!streamId) return false;
    if (this.queueEscapeBudget(streamId)) return true;
    const turn = this.getTurnState(streamId);

    if (turn) {
      const turnId = ChatStoreController.turnIdentity(turn);
      const existing = this.interruptStates[streamId];
      const generation = this.state.sessions.find(session => session.stream_id === streamId)?.session_generation;
      if (existing && existing.expectedSessionGeneration === generation
          && existing.turnId === turnId && (existing.pending || !existing.retryable)) {
        return true;
      }
      // Preserve the legacy Stop retry's target, without granting it ownership
      // of rows sent to a replacement process.
      const hasCurrentQueue = !!generation && this.providerQueuedIds(streamId, generation).length > 0;
      const selectedGeneration = existing?.turnId === turnId && existing.retryable && !hasCurrentQueue
        ? existing.expectedSessionGeneration
        : generation;
      const expectedSessionGeneration = typeof selectedGeneration === 'string' && selectedGeneration
        ? selectedGeneration : undefined;
      const optimisticId = turn.optimisticId;
      // Reserve native ownership before changing the local turn or its row.
      this.requestInterrupt(streamId, turnId, optimisticId, expectedSessionGeneration);
      // Clear the indicator promptly: drop the elapsed anchor + any pending
      // stale-settle timer, then clear the turn.
      delete this.workingElapsedAnchors[streamId];
      const timer = this.staleTurnTimers[streamId];
      if (timer) {
        clearTimeout(timer);
        delete this.staleTurnTimers[streamId];
      }
      let next = clearPentacleTurn(this.state, streamId);
      if (optimisticId) {
        const send = this.state.optimisticSends?.[optimisticId];
        const confirmed = send && (send.provider_queued === true
          || send.status === 'acked' || send.status === 'echoed' || send.status === 'reconciled');
        if (send && !confirmed) {
          next = markOptimisticCancelledByOptimisticId(next, optimisticId, Date.now());
        }
      }
      this.setState(next);
      // Stop never clears the provider queue: say so while queued rows remain.
      this.setComposerNotice(streamId, this.hasProviderQueuedRows(streamId) ? 'Stopped. Queued messages run next' : '', true);
      logTelemetry(TELEMETRY_EVENTS.CHAT_COMPOSE_OPTIMISTIC_FAILED, {
        stream_id: streamId,
        optimistic_id: optimisticId,
        reason: 'cancelled',
      });
      return true;
    }

    const existing = this.interruptStates[streamId];
    if (existing?.pending) return true;
    if (existing?.retryable) {
      this.requestInterrupt(streamId, existing.turnId, existing.optimisticId, existing.expectedSessionGeneration);
      return true;
    }

    return false;
  }

  private failOptimisticSend(requestId: string, reason: string): void {
    const optimisticId = this.state.optimisticByRequestId?.[requestId];
    const send = optimisticId ? this.state.optimisticSends?.[optimisticId] : undefined;
    if (!send || send.request_id !== requestId) return;
    const next = markOptimisticFailedByRequestId(this.state, requestId, reason);
    if (next === this.state) return;

    const streamId = send.stream_id;
    const turn = this.getTurnState(streamId);
    const session = this.state.sessions.find(item => item.stream_id === streamId);
    const ownsPending = turn?.phase === 'pending' && turn.optimisticId === optimisticId
      && session && session.session_generation === this.sendSessionGenerations.get(send.optimistic_id)
      && session.session_kind !== 'assistant_composite' && !send.provider_queued
      && !this.hasConfirmedWork(session);
    this.setState(ownsPending ? clearPentacleTurn(next, streamId) : next);
  }

  /**
   * Resolve a send-dispatch error (IPC rejected or returned ok:false). Mirrors
   * mobile: a TRANSIENT failure (the ws is down / reconnecting, or the error
   * looks like a disconnect) must NOT permanently fail the optimistic — it is
   * marked INDETERMINATE so the daemon's server USER echo (if it received the
   * send) or a send.result/send.indeterminate frame can still reconcile it after
   * the reconnect. A refused question binding is terminal even while offline;
   * other errors retain their existing connected/transient handling.
   */
  private resolveSendDispatchError(streamId: string, optimisticId: string, requestId: string, reason: string, reconciling = false, webLossEpoch?: number): void {
    const send = this.state.optimisticSends?.[optimisticId];
    // A late reconciliation error cannot undo authoritative receipt evidence.
    if (this.disposed || !send || send.request_id !== requestId || ['failed', 'cancelled', 'acked', 'echoed', 'reconciled'].includes(send.status)) return;
    if (webLossEpoch !== undefined) {
      const previous = this.webRecovery.get(requestId);
      this.webRecovery.set(requestId, { ...previous, optimisticId, lostEpoch: Math.max(previous?.lostEpoch ?? 0, webLossEpoch) });
    }
    const transient = webLossEpoch !== undefined || reconciling || (reason !== 'voice_answers_invalid'
      && (send.status === 'indeterminate' || this.state.connected !== true
        || /disconnect|closed|not open|reconnect|socket|ECONN|timed out/i.test(reason)));
    if (transient) {
      this.setState(markOptimisticIndeterminateByRequestId(this.state, requestId, Date.now()));
      this.trackReceipt(requestId, optimisticId);
      return;
    }
    this.failOptimisticSend(requestId, reason);
    logTelemetry(TELEMETRY_EVENTS.CHAT_COMPOSE_OPTIMISTIC_FAILED, {
      stream_id: streamId, optimistic_id: optimisticId, request_id: requestId, reason,
    });
  }

  replaceThreadOrigins(streamId: string, page: readonly PentacleEvent[] | null, withdrawal?: ThreadOriginWithdrawal, publish?: () => void): void {
    if (this.disposed) return;
    const next = replaceThreadOrigins(this.state, streamId, page, withdrawal);
    // Losing the accepted origins loses the pushed states too: the next read carries them.
    const { [streamId]: dropped, ...kept } = next.messageDuties ?? {};
    this.setState(!page && !withdrawal && dropped ? { ...next, messageDuties: kept } : next, publish);
  }

  /**
   * Apply one RAW daemon frame. Switches on `frame.type` exactly like mobile's
   * handleMessage and dispatches to the matching reducer entry point. Unknown
   * or non-read-path frame types are ignored (no-op), keeping this purely
   * additive. Returns the resulting state.
   */
  applyFrame(frame: RawFrame | null | undefined, projection?: OriginProjection): PentacleStreamState {
    if (this.disposed || !frame || typeof frame !== 'object') return this.state;
    const type = frame.type;

    if (type === 'snapshot') {
      if (Object.prototype.hasOwnProperty.call(frame, 'limits')) {
        const limits = validatedLimits(frame.limits);
        if (limits) {
          const health = limitsHealthFromFrame(frame);
          if (health.valid) {
            this.limits = limits;
            this.limitsHealth = health.value;
          }
        }
      }
      // Mirror mobile: feed the snapshot's component arrays/maps into the
      // snapshot reducer. We pass the raw snake_case fields straight through;
      // the reducer normalizes. No locally-closing-stream filtering (Phase 3
      // has no close/optimistic state) and no optimistic reconciliation side
      // effects beyond what the reducer does with an empty optimistic set.
      const next = applySnapshotWithOptimisticReconciliation(this.state, {
        events: Array.isArray(frame.events) ? frame.events.map(plainEvent) : undefined,
        drafts: frame.drafts as Record<string, PentacleEvent> | undefined,
        hosts: frame.hosts as Record<string, PentacleHostStatus> | undefined,
        machine_stats: frame.machine_stats as Record<string, PentacleMachineStats> | undefined,
        sessions: frame.sessions as PentacleSessionSummary[] | undefined,
        updates: frame.updates as PentacleUpdateMessage[] | undefined,
        notifications: frame.notifications as PentacleNotification[] | undefined,
        working_states: frame.working_states as Record<string, WorkingStateData> | undefined,
      });
      this.setState(next);
      // B2: seed working-elapsed anchors from the snapshot so a freshly-opened
      // session that is mid-turn shows the real daemon elapsed immediately.
      const snapWorking = frame.working_states as Record<string, WorkingStateData> | undefined;
      if (snapWorking && typeof snapWorking === 'object') {
        for (const [sid, ws] of Object.entries(snapWorking)) {
          this.updateWorkingElapsedAnchor(sid, ws?.elapsed_ms, ws?.working_turn_started_ms);
        }
      }
      return this.state;
    }

    if (type === 'limits.update') {
      const limits = validatedLimits(frame.limits);
      const health = limitsHealthFromFrame(frame);
      if (limits && health.valid) {
        this.limits = limits;
        this.limitsHealth = health.value;
        this.notifyListeners();
      }
      return this.state;
    }

    if (type === 'machine.stats' && frame.stats) {
      this.setState(
        applyPentacleMachineStats(this.state, frame.stats as PentacleMachineStats),
      );
      return this.state;
    }

    if (type === 'machine.stats.inventory' && frame.machine_stats) {
      this.setState(
        applyPentacleMachineStatsInventory(
          this.state,
          frame.machine_stats as Record<string, PentacleMachineStats>,
        ),
      );
      return this.state;
    }

    if (type === 'chat.event' && frame.event) {
      // Phase 5 (desktop_chat_ui_mobile_parity): route server USER echoes
      // through the optimistic-reconciliation variant exactly like mobile's
      // handleMessage. A server-origin USER event (client_origin !== true) may
      // be the daemon echo of an optimistic send — reconcile it (drop the
      // client row, keep the server event, prune the optimistic). Every other
      // event applies plainly. The reconciliation path is a safe superset: with
      // no optimistic sends it falls back to applyPentacleEvent (no-op match).
      const wire = frame.event as PentacleEvent;
      const event = plainEvent(wire);
      // Phase 6b: snapshot the per-stream persisted count ONLY when the harness
      // diagnostics hook is installed. In production (hook null) we skip this
      // entirely — no extra work on the hot read path.
      const hook = this.diagnosticsHook;
      const beforeCount = hook ? this.countEventsForStream(event.stream_id) : 0;
      const isServerUser = String(event.kind || '').toUpperCase() === 'USER' && event.client_origin !== true;
      const owner = this.summaryOwners.get(event.stream_id);
      const matchedOwner = isServerUser && owner && this.findMatchingOptimisticId(event) === owner;
      const next = isServerUser ? this.applyServerUserEventWithReconciliation(event) : applyPentacleEvent(this.state, event);
      if (owner && isServerUser && !matchedOwner) {
        const summary = next.sessions.find(item => item.stream_id === event.stream_id);
        // A distinct authoritative USER may have the same text and timestamp.
        // Its identity, not those values alone, determines summary ownership.
        if (summary && summary.last_text === event.text && summary.last_kind === event.kind
            && summary.last_event_at === event.timestamp) this.summaryOwners.delete(event.stream_id);
      }
      const proof = frame.thread_origins_v1 === true && projection?.page[0] === wire && decodeThreadOrigin(wire);
      if (proof && proof.direction === 'from' && proof.title) {
        this.setState(replaceThreadOrigins(next, event.stream_id, [wire]), projection?.publish);
      } else this.setState(next);
      if (hook) {
        const afterCount = this.countEventsForStream(event.stream_id);
        const persistedDelta = afterCount - beforeCount;
        hook({ event, persistedDelta, duplicate: persistedDelta <= 0 });
      }
      // Re-arm the stale-turn settle on each server event for this stream.
      this.armStaleTurnSettle(event.stream_id);
      return this.state;
    }

    if (type === 'stream_events' && Array.isArray(frame.events)) {
      // Desktop lazy-load backfill: the daemon ships no events under
      // events_mode:'summary', so opening a transcript triggers a
      // request_stream_events RPC whose result main forwards here as a
      // 'stream_events' frame. Merge the fetched history into the reducer state
      // (dedupe + per-stream content-version bump) WITHOUT touching session /
      // working / draft state — this is historical backfill, not live events.
      // Without this, the fetched ring lands only in the legacy renderer store
      // and the parity chat UI (which renders from this reducer state) shows an
      // empty transcript — just the session-summary fallback divider.
      let next = this.state;
      const remaining: PentacleEvent[] = [];
      for (const wire of frame.events as PentacleEvent[]) {
        const event = plainEvent(wire);
        const id = event.optimistic_id;
        const original = id && (next.optimisticSends?.[id]?.stream_id === event.stream_id
          || next.events.some(prior => prior.optimistic_id === id && prior.stream_id === event.stream_id));
        if (original && event.kind === 'USER' && event.client_origin !== true
            && (!frame.stream_id || event.stream_id === frame.stream_id)) {
          // Use the existing identity-aware event merge for our own input. A
          // correlated composite row may already be settled and pruned from
          // optimisticSends; adding its raw history twin would paint it twice.
          next = applyPentacleEvent(next, event);
        } else remaining.push(event);
      }
      next = applyFetchedStreamEvents(next, remaining, {
        requestedStreamId: typeof frame.stream_id === 'string' ? frame.stream_id : undefined,
      });
      // Both reductions precede the first notification, including for the
      // optimistic USER reconciliation path above. A raw frame cannot opt in.
      if (projection && typeof frame.stream_id === 'string')
        next = replaceThreadOrigins(next, frame.stream_id, projection.page);
      this.setState(next, projection?.publish);
      return this.state;
    }

    if ((type === 'send.result' || type === 'send.indeterminate') && typeof frame.request_id === 'string') {
      const requestId = frame.request_id;
      const optimisticId = this.state.optimisticByRequestId?.[requestId];
      const send = optimisticId ? this.state.optimisticSends?.[optimisticId] : undefined;
      if (!send || send.request_id !== requestId || ['failed', 'cancelled'].includes(send.status)) return this.state;

      const tracking = this.receiptTracking.get(requestId);
      if (type === 'send.result' && frame.delivery === 'landed') {
        this.stopReceiptTracking(requestId);
        this.originalRequests.delete(optimisticId!);
        this.setState(markOptimisticAckedByRequestId(this.state, requestId, Date.now(), { providerQueued: frame.provider_queued === true }));
      } else if (!['failed', 'cancelled', 'echoed', 'reconciled'].includes(send.status) && (send.status !== 'acked' || tracking?.assumedSent)) {
        if (frame.delivery === 'not_landed' || frame.state === 'not_landed') {
          this.failOptimisticSend(requestId, String(frame.reason || 'not_landed'));
          this.stopReceiptTracking(requestId);
        } else if (type === 'send.indeterminate' || frame.delivery === 'accepted' || frame.delivery === 'committed_pending_proof' || frame.action_committed === true || frame.confirmation_pending === true) {
          const committed = type === 'send.indeterminate' || frame.delivery === 'accepted'
            || frame.delivery === 'committed_pending_proof' || frame.action_committed === true;
          let next = tracking?.assumedSent ? this.state : markOptimisticIndeterminateByRequestId(this.state, requestId, Date.now());
          // Publish commitment atomically with the unresolved state: listeners
          // may synchronously invoke retry as soon as they see that state.
          if (committed) next = recordOptimisticSendAcceptanceByRequestId(next, requestId, { action_committed: true });
          if (committed && frame.reason === 'provider_prompt_waiting') next = markApprovalWaiting(next, optimisticId!);
          this.setState(next);
          this.trackReceipt(requestId, optimisticId!, committed);
        } else {
          this.failOptimisticSend(requestId, String(frame.reason || frame.delivery || 'send_failed'));
          this.stopReceiptTracking(requestId);
        }
      }
      return this.state;
    }

    if (type === '__reconnect') {
      // Phase 5: synthetic reconnect signal from main. Run onReconnect for the
      // generation whose optimistic sends survived the drop, then advance our
      // tracked generation so subsequent sends stamp the new value. Mirrors
      // mobile's ws.onopen pendingReconnectSurvivorGeneration handling.
      const generation = Number(frame.generation);
      const nextGeneration = Number.isFinite(Number(frame.next_generation))
        ? Number(frame.next_generation)
        : generation + 1;
      this.limits = nullLimits();
      this.limitsHealth = null;
      this.dropPushedFacts();
      if (Number.isFinite(generation)) {
        if (frame.daemon_restarted === true) {
          this.setState(markDaemonRestartSurvivorsIndeterminate(this.state, generation));
        } else {
          this.setState(onReconnect(this.state, generation, Date.now(), nextGeneration));
          this.replayReconnectSurvivors(nextGeneration);
        }
      }
      this.socketGeneration = nextGeneration;
      for (const send of Object.values(this.state.optimisticSends ?? {})) {
        if (send.status === 'indeterminate' && !this.receiptTracking.has(send.request_id)) this.trackReceipt(send.request_id, send.optimistic_id);
      }
      for (const id of this.receiptTracking.keys()) void this.queryReceipt(id, true);
      return this.state;
    }

    if (type === 'working.state') {
      // Mobile casts the whole frame as WorkingStateData — the working-state
      // fields are top-level on the frame, not nested. Mirror that exactly.
      const wsStreamId = typeof frame.stream_id === 'string' ? (frame.stream_id as string) : '';
      if (wsStreamId) {
        // B2: anchor the daemon's authoritative per-turn elapsed for the timer.
        this.updateWorkingElapsedAnchor(wsStreamId, frame.elapsed_ms, frame.working_turn_started_ms);
        this.armStaleTurnSettle(wsStreamId);
      }
      this.setState(applyPentacleWorkingState(this.state, frame as unknown as WorkingStateData));
      return this.state;
    }

    if (type === 'message.duty') {
      const next = applyPentacleMessageDuty(this.state, frame);
      if (next !== this.state) this.setState(next);
      return this.state;
    }

    if (type === 'message.summary') {
      const next = applyPentacleMessageSummary(this.state, frame);
      if (next !== this.state) this.setState(next);
      return this.state;
    }

    if (type === 'host.status' && frame.host) {
      this.setState(applyPentacleHostStatus(this.state, frame.host as PentacleHostStatus));
      return this.state;
    }

    if (type === 'session.inventory' && Array.isArray(frame.sessions)) {
      const sessions = frame.sessions as PentacleSessionSummary[];
      let current = this.state;
      for (const session of sessions) {
        if (!session.session_generation || !current.drafts[session.stream_id]) continue;
        const previous = current.sessions.find(item => item.stream_id === session.stream_id);
        if (previous?.session_generation && previous.session_generation !== session.session_generation) {
          // Inventory carries drafts forward by stream ID. The old draft belongs to the replaced pane.
          current = clearPentacleStreamDraft(current, session.stream_id);
        }
      }
      this.setState(applyPentacleSessionInventory(current, sessions));
      return this.state;
    }

    // Any other frame type (send.result, *.ok/.error, ping, …) is
    // outside Phase 3's read-path scope — ignore it here.
    return this.state;
  }
}
