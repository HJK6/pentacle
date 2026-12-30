"""Front-desk-only admission, backed by the existing notice outbox.

Held rows and reserved batches cannot be claimed for standalone delivery.
Ready batches can accompany an immediate input or become due notices.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import logging
import math
import os
import re
import secrets
import time
from bisect import bisect_right
from datetime import UTC, datetime

from commit_wake import CommitWake

from message_envelopes import build_message_envelope
from screen_monitor_principal import ACTOR as SCREEN_MONITOR_ACTOR
from sessions import VerbError, input_begins
from store import physical_send_user_occurrence
from store_routing import _insert_outbound_notice_conn, _outbound_notice_digest
from submission_events import provider_text_digest
from tell_proof import delivery_wire, operator_dispatch, trigger_wire
from tmux_transport import assert_injectable
from v2_runtime import env_number, iso_now, primary_assistant_name

log = logging.getLogger('chat_streamd_v2.front_desk_digest')
HELD_KIND = 'front_desk_held'
DIGEST_TOKEN = object()
# Set in-process by the notice queue for an immediate work-lane alert (lost lead);
# no wire input can carry this object.
WAKE_TOKEN = object()
# A tell from a seat the operator typed in within this window wakes the desk.
OPERATOR_CHAT_WINDOW_S = 12 * 3600
CONTEXT_BYTES = 16_128
# An attempted digest whose carrier never proves ends this long after its deadline.
# No digest has settled after its deadline (454 genuine wakes to 2026-12-14); one
# more deadline span is the margin.
UNPROVED_CARRIER_GRACE_S = 3600.0
# Ingress notes a lead tell; the same tell's delivery reads it seconds later.
LEAD_TELL_MEMO_S = 120.0
MODE_ENV = 'PENTACLE_FRONT_DESK_HELD_NEXT_WAKE_MODE'


def legacy_sanitize_source(msg, body):
    """The pre-sanitize caller text an upgrade-era record may have retained, or None.

    Before caller-keyed identity, `Server._on_tell` held/recorded a sanitize=true
    tell's RAW text. An identical retry now arrives with the routed (cleaned) `body`,
    so only for such old records the raw text is an alternate match. It qualifies
    only when sanitizing it reproduces exactly the already-validated routed body,
    so a differing message/text pair or a changed payload cannot use this branch."""
    if not msg.get('sanitize'):
        return None
    from tmux_transport import sanitize_injectable
    raw = str(msg.get('text') or msg.get('message') or '')
    return raw if raw != body and sanitize_injectable(raw) == body else None


@dataclass(frozen=True)
class ResolvedTiming:
    timing: str
    subject: tuple


class FrontDeskDigest:
    def __init__(self, store, config, sessions=lambda: None):
        self.store = store
        self.config = config
        self.sessions = sessions
        self.signal = CommitWake()
        self.pass_lock = asyncio.Lock()
        self.offers = {}
        self.inflight = {}
        self.offer_revision = 0
        self.last_binding = None
        self.observed = None
        self.thread_ledger = None
        self.served_revision = None
        # (target, sender stream, sender generation) -> (lane, monotonic expiry).
        self.lead_tells = {}
        configured = os.environ.get(MODE_ENV)
        self._mode = configured.strip().lower() if configured is not None else None
        if self._mode not in {None, 'off', 'observe', 'on'}:
            log.warning('subsystem=front_desk_digest action=invalid_mode effective=off')
            self._mode = 'off'

    @property
    def mode(self):
        if self._mode is not None:
            return self._mode
        return 'on' if self.enabled() and self.binding() else 'off'

    @mode.setter
    def mode(self, value):
        self._mode = value

    def binding(self):
        cfg = self.config()
        if cfg.enabled and cfg.name == primary_assistant_name() and cfg.direct_primary:
            return cfg.direct_primary_stream_id, cfg.direct_primary_generation
        return None

    def matches(self, target):
        binding = self.binding()
        return bool(binding and target == binding[0])

    def delivery(self, target, msg, verb, identity):
        binding = self.binding()
        if not binding or binding[0] != target:
            return None
        auth = msg.get('_auth_context') or {}
        sender = auth.get('stream_id') if auth.get('token_verified') is True else None
        sessions = self.sessions()
        session = sessions.get(sender) if sender and sessions is not None else None
        work_item = (session or {}).get('assigned_spec_id') if (session and auth.get('session_generation')
                     and session.get('session_generation') == auth['session_generation']) else None
        kind = msg.get('_outbound_notice_kind')
        return {
            'id': msg.get('_outbound_notice_id') or 'fd:' + secrets.token_hex(16),
            'event_id': identity, 'event_time': iso_now(),
            'source_kind': 'notice' if kind else verb,
            'source_detail': kind,
            'authenticated_sender': sender or ('operator' if auth.get('operator_authenticated') else None),
            'sender_generation': auth.get('session_generation') if sender else None,
            'work_item': work_item, 'lane': None,
            'attribution_basis': 'unknown',
            'attribution_reason': ('current_membership_unverified' if work_item
                                   else 'no_current_authenticated_assignment'),
            'logical_recipient': self.config().stream_id,
            'recipient': target, 'generation': binding[1], 'mode': self.mode, 'timing': 'immediate',
        }

    @staticmethod
    def record(delivery, disposition, **data):
        if delivery is not None:
            log.info('subsystem=front_desk_digest event=%s', json.dumps(
                {**delivery, 'disposition': disposition, **data}, sort_keys=True))

    def record_notice(self, row, disposition, **data):
        if row['kind'] != 'lane_digest':
            return
        metadata = json.loads(row['metadata'])
        if not metadata.get('front_desk_digest'):
            return
        self._record_batch(row['notice_id'], row['recipient_stream_id'], metadata, disposition,
                           delivery_path='deadline', receipt_id=row['tell_id'], receipt_kind='tell', **data)

    def _record_batch(self, nid, target, metadata, disposition, **data):
        self.record({
            'id': nid, 'event_id': nid, 'event_time': iso_now(),
            'source_kind': 'notice', 'source_detail': 'lane_digest',
            'logical_recipient': metadata.get('logical_recipient') or self.config().stream_id,
            'recipient': target, 'generation': metadata.get('root_generation'),
            'mode': self.mode, 'timing': 'next_wake', 'member_ids': metadata.get('member_notice_ids'),
            'oldest_created_at': metadata.get('oldest_created_at'), 'deadline': metadata.get('deadline'),
        }, disposition, **data)

    def record_attachment(self, attachment, receipt_id, receipt_kind):
        """Record the take after the original input receipt commits."""
        for nid in attachment['batch_ids']:
            offer = self.inflight[nid]
            self._record_batch(nid, offer['target'], offer['metadata'], 'attached',
                               delivery_path='genuine_wake', receipt_id=receipt_id,
                               receipt_kind=receipt_kind,
                               trigger_id=attachment['trigger_id'], custody='original_input_receipt')

    @staticmethod
    def enabled():
        return os.environ.get('PENTACLE_FRONT_DESK_DIGEST_ENABLED', '1').strip().lower() not in {
            '0', 'false', 'no', 'off',
        }

    @staticmethod
    def deadline_s():
        return max(0.0, env_number(os.environ, 'PENTACLE_FRONT_DESK_DIGEST_S', 3600.0, float))

    async def ingress(self, *, target_stream_id, body, msg, verb):
        if not self.matches(target_stream_id):
            return None
        resolved = msg.get("_thread_desk_timing")
        if (resolved is None and self.thread_ledger is not None and self.thread_ledger.subscriber_timing
                and verb == "tell" and not msg.get("_outbound_notice_kind")):
            from thread_delivery_cutover import inline_desk_timing, inline_notice_source

            source = inline_notice_source(msg)
            desk = self.binding()
            if source and desk and desk[0] == target_stream_id:
                old = self._legacy_disposition(target_stream_id, body, msg, verb)
                old_timing = {"bypass": "immediate", "hold": "next_wake", "drop": "dropped"}[old]
                selected = await self.thread_ledger.write(lambda conn: inline_desk_timing(conn, source, desk, old_timing))
                if selected:
                    resolved = msg["_thread_desk_timing"] = ResolvedTiming(*selected)
        if not self.enabled() and not (isinstance(resolved, ResolvedTiming)
                                       and resolved.timing in {"record_only", "dropped"}):
            return None
        # Only marked sends come from Comms.send_assistant_backend. Composite
        # peer tells also carry this marker, but are not operator dispatches.
        # Server strips private wire fields, so a copied header cannot use it.
        if verb == 'send' and msg.get('_assistant_composite_backend_dispatch') is True:
            return None
        # The compact handler pins this authenticated self target; Server strips
        # private wire fields. A ready seat's compact request is immediate input.
        if verb == 'send' and msg.get('_self_compact_stream_id') == target_stream_id:
            return None
        if msg.get('_front_desk_digest_token') is DIGEST_TOKEN:
            return None
        # A caller-keyed tell's retained hold is checked BEFORE wake/drop
        # classification, so a changed body cannot reuse the key to wake.
        tell_key = str(msg.get('tell_id') or '') if verb == 'tell' else ''
        if tell_key:
            held = await self._retained_tell_hold(target_stream_id, body, msg, tell_key)
            if held is not None:
                return held
        if verb == 'tell':
            await self._note_lead_tell(target_stream_id, msg)
        if isinstance(resolved, ResolvedTiming):
            decision = {"immediate": "bypass", "next_wake": "hold", "dropped": "drop",
                        "record_only": "record_only"}[resolved.timing]
        else:
            decision = self._disposition(target_stream_id, body, msg, verb)
        if decision == 'bypass':
            return None
        identity = str(msg.get('tell_id') or msg.get('request_id') or hashlib.sha256(body.encode()).hexdigest())
        nid = msg.get('_front_desk_hold_candidate') or 'frontdesk-held:' + secrets.token_hex(32)
        if decision == 'hold':
            dedupe = self._hold_dedupe(target_stream_id, verb, identity, msg)
            metadata = {'root_generation': self.binding()[1]}
            if notice_id := msg.get('_outbound_notice_id'):
                metadata['logical_delivery_id'] = notice_id
            if isinstance(resolved, ResolvedTiming):
                metadata['thread_subject'] = list(resolved.subject)
            input_begins()  # Once stored, the next wake types it.
            try:
                await self.store.enqueue_outbound_notice(notice_id=nid, tell_id=nid,
                    kind=HELD_KIND, dedupe_key=dedupe, recipient_stream_id=target_stream_id,
                    source_stream_id=msg.get('from_stream_id'), body=body, metadata=metadata,
                    **({"outcome_claim": (identity, msg["_outcome_claim"])} if "_outcome_claim" in msg else {}))
            except ValueError as exc:
                if str(exc).startswith('outbound_notice_conflict'):
                    retained = await self._retained_tell_hold(target_stream_id, body, msg, identity, verb=verb)
                    if retained is not None:
                        return retained
                    if tell_key:
                        from comms import Comms
                        raise Comms._conflict(tell_key) from None
                raise
            self.signal.wake()
        log.info('subsystem=front_desk_digest bug_ref=front_desk_wake_reduction action=%s target=%s',
                 decision, target_stream_id)
        return {**self._held_reply(verb, nid if decision == 'hold' else None),
                'front_desk_disposition': decision}

    @staticmethod
    def _lead_key(target, msg):
        auth = msg.get('_auth_context') or {}
        stream, generation = auth.get('stream_id'), auth.get('session_generation')
        if (auth.get('token_verified') is not True or not stream or not generation
                or msg.get('_outbound_notice_kind') or msg.get('from_stream_id', stream) != stream):
            return None
        return target, stream, generation

    async def _note_lead_tell(self, target, msg):
        """Note whether a tell's verified sender leads an open lane.

        Kept by sender, not on the message: Comms copies the message after
        ingress, and lead status belongs to the sender's binding.
        """
        if (key := self._lead_key(target, msg)) is None:
            return
        self.lead_tells.pop(key, None)
        from thread_delivery_resolver import led_lane
        try:
            lane = await self.store.read_feature(lambda conn: led_lane(conn, key[1], key[2]))
        except Exception:
            log.warning('subsystem=front_desk_digest action=lead_lookup_failed stream=%s', key[1])
            return
        now = time.monotonic()
        self.lead_tells = {k: v for k, v in self.lead_tells.items() if v[1] > now}
        if lane:
            self.lead_tells[key] = (lane, now + LEAD_TELL_MEMO_S)

    def _lead_tell(self, target, msg):
        entry = self.lead_tells.get(self._lead_key(target, msg))
        return bool(entry and entry[1] > time.monotonic())

    def _disposition(self, target_stream_id, body, msg, verb):
        return self._legacy_disposition(target_stream_id, body, msg, verb)

    def _legacy_disposition(self, target_stream_id, body, msg, verb):
        kind = msg.get('_outbound_notice_kind')
        # The authenticated service dispatcher retains its sanitized original
        # before stamping. Queue replay carries explicit durable provenance;
        # copied peer headers and legacy queue rows cannot supply this field.
        original = msg.get('_wmi_brief_ingress_body')
        classification_body = original if isinstance(original, str) else body
        text = re.sub(r'^\[pentacle-notice:[^\]]+\]\s*', '', classification_body).lstrip()
        drop = kind == 'tree_idle' or (
            text.startswith('context_advisory:') and not text.startswith('context_advisory: '+target_stream_id+' '))
        if kind == 'assistant_lane_ruling_result':
            try:
                ruling = json.loads(text.split('] ', 1)[1])
            except (ValueError, IndexError):
                ruling = {}
            if ruling.get('state') == 'done' and ruling.get('action') == 'spawn' and not ruling.get('conditions'):
                drop = True
            else:
                return 'bypass'
        auth = msg.get('_auth_context') or {}
        wake = (auth.get('operator_authenticated') is True
                or (verb == 'tell' and self._from_operator_chat(msg, auth))
                or msg.get('_assistant_operator_authenticated') is True
                or (verb == 'tell' and msg.get('from_stream_id') == SCREEN_MONITOR_ACTOR
                    and isinstance(original, str)
                    and original.startswith(('CODEX RESET SIGNAL ', 'CODEX RESET WATCHER FAILURE:')))
                or (verb == 'tell' and not kind
                    and text.upper().startswith(('GATE', 'BLOCKER', 'START', 'END')))
                # A lane's qualifying bound lead reaches the desk without a prefix.
                or (verb == 'tell' and not kind and self._lead_tell(target_stream_id, msg))
                # Preserve the existing classification for typed notices and sends.
                or re.match(r'^(GATE|BLOCKER)\b', text, re.I)
                or kind in {'report', 'notification_answer', 'wake', 'wake_urgent', 'wake_missed', 'external_work_due', 'owed_due', 'spawn_delivery_failed',
                            'screen_lease_contended', 'screen_lease_revoked'}
                or msg.get('_front_desk_wake_token') is WAKE_TOKEN
                or text.startswith('[child_report_ready'))
        return 'drop' if drop else 'bypass' if wake else 'hold'

    def take_context(self, target, generation, trigger, classification_body, msg, verb, delivery):
        """Take ready batches without I/O. The receipt owns them after possible input."""
        desk = self.binding() == (target, generation)
        lead_offer = any((offer['target'], offer['generation']) == (target, generation)
                         for offer in self.offers.values())
        if (self.mode == 'off' or not self.enabled() or not (desk or lead_offer)
                or msg.get('_front_desk_digest_token') is DIGEST_TOKEN
                or msg.get('_outbound_notice_kind') == 'lane_digest'
                or msg.get('_self_compact_stream_id') == target):
            return None
        dispatch = verb == 'send' and msg.get('_assistant_composite_backend_dispatch') is True
        auth = msg.get('_auth_context') or {}
        if not (dispatch or auth.get('token_verified') is True
                or auth.get('operator_authenticated') is True or auth.get('service_authenticated') is True
                or msg.get('_assistant_operator_authenticated') is True
                or msg.get('_outbound_notice_id') or msg.get('_front_desk_wake_token') is WAKE_TOKEN):
            return None
        timing = msg.get("_thread_desk_timing")
        if isinstance(timing, ResolvedTiming):
            if timing.timing != "immediate":
                return None
        elif desk and not dispatch and self._disposition(target, classification_body, msg, verb) != 'bypass':
            return None
        if self.mode == 'observe':
            if self.observed and self.observed[0] == (target, generation):
                ids, deadline = self.observed[1:]
                if deadline > time.time():
                    self.record(delivery, 'would_attach', proposed_timing='next_wake',
                                timing='immediate', members=ids, deadline=deadline)
            return None
        now = time.time()
        extra = ''
        ids = []
        desk_offer = desk and any((offer['target'], offer['generation']) == (target, generation)
                                  and not offer['metadata'].get('subscriber_lane') and offer['deadline'] > now
                                  for offer in self.offers.values())
        for nid, offer in self.offers.items():
            if desk_offer and offer['metadata'].get('subscriber_lane'):
                continue
            if (offer['generation'] != generation or offer['target'] != target
                    or offer['deadline'] <= now):
                continue
            block = self._context_block(offer['body'])
            if len((extra + block).encode()) > CONTEXT_BYTES:
                break
            extra += block
            ids.append(nid)
        if not ids:
            return None
        wire = trigger + extra
        try:
            assert_injectable(wire)
            trigger_bytes = trigger.encode()
        except (UnicodeError, VerbError):
            log.warning('subsystem=front_desk_digest action=context_unavailable reason=unsafe_summary')
            return None
        for nid in ids:
            self.inflight[nid] = self.offers.pop(nid)
        self.offer_revision += 1
        trigger_id = (delivery or {}).get('id')
        if not desk:
            trigger_id = msg.get('_outbound_notice_id') or msg.get('tell_id') or msg.get('request_id')
        return wire, {'batch_ids': ids, 'trigger_id': trigger_id,
                      'trigger_bytes': len(trigger_bytes),
                      'trigger_sha256': hashlib.sha256(trigger_bytes).hexdigest()}

    def finish_context(self, attachment):
        for nid in attachment['batch_ids']:
            self.inflight.pop(nid, None)
        self.signal.wake()

    def _from_operator_chat(self, msg, auth):
        """Whether the token-verified sender is a seat the operator typed in recently.

        Only the authenticated sender context counts; a claimed `from_stream_id`
        that differs from it, or any text/header, never does. The activity must
        be finite, not in the future, inside the window and from the sender's
        current generation, which the token's generation must also match."""
        sender = str(auth.get('stream_id') or '') if auth.get('token_verified') is True else ''
        sessions = self.sessions()
        if not sender or str(msg.get('from_stream_id') or sender) != sender or sessions is None:
            return False
        row = sessions.operator_activity(sender)
        if not row:
            return False
        generation, at = row.get('session_generation'), row.get('operator_activity_at')
        if (not generation or row.get('operator_activity_generation') != generation
                or auth.get('session_generation') != generation
                or isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at)):
            return False
        return 0 <= time.time() - at <= OPERATOR_CHAT_WINDOW_S

    @staticmethod
    def _held_id(target, verb, identity):
        return 'frontdesk-held:'+hashlib.sha256((target+'\0'+verb+'\0'+identity).encode()).hexdigest()

    def _hold_dedupe(self, target, verb, identity, msg):
        # Native sends are scoped to their resolved recipient. A readdressed
        # send is a new operation. A durable outbox notice keeps its custody
        # when its binding changes.
        recipient = self.config().stream_id if msg.get('_outbound_notice_id') else target
        return self._held_id(recipient, verb, identity)

    @staticmethod
    def _held_reply(verb, hold_id=None):
        # `front_desk_hold_id` names the durable held notice (absent for a drop),
        # so a queued composite tell can be dequeued only on a hold that survives
        # a restart.
        reply = {'type':verb+'.ok', 'delivery_status':'persisted', 'submission_confirmed':False,
                 'action_committed':True, 'assistant_backend_ingress':'persisted_suppressed'}
        if hold_id:
            reply['front_desk_hold_id'] = hold_id
        return reply

    async def _retained_tell_hold(self, target, body, msg, identity, *, verb='tell'):
        """Recover a held input by its existing admission scope or legacy key."""
        nid = self._held_id(target, verb, identity)
        dedupe = self._hold_dedupe(target, verb, identity, msg)
        row = await self.store.submit(lambda conn: conn.execute(
            "SELECT notice_id,body,source_stream_id FROM v2_outbound_notices "
            "WHERE kind=? AND (notice_id=? OR dedupe_key=?) ORDER BY notice_id=? DESC LIMIT 1",
            (HELD_KIND, nid, dedupe, nid)).fetchone())
        if row is None:
            return None
        if (row['body'] not in (body, legacy_sanitize_source(msg, body))
                or (row['source_stream_id'] or '') != (msg.get('from_stream_id') or '')):
            if verb == 'tell' and msg.get('tell_id'):
                from comms import Comms
                raise Comms._conflict(identity)
            return None
        return {**self._held_reply(verb, row['notice_id']), 'front_desk_disposition': 'hold'}

    async def _rows(self, target):
        return await self.store.submit(lambda conn: [dict(row) for row in conn.execute(
            "SELECT * FROM v2_outbound_notices WHERE kind=? AND recipient_stream_id=? "
            "AND delivered_at IS NULL AND terminal_at IS NULL ORDER BY created_at,notice_id", (HELD_KIND,target))])

    def _block(self, rows, nid, references=None, cases=None, pointer=None):
        return build_message_envelope('lane_digest', notice_id=nid,
            lanes=[{'stream_id':r.get('source_stream_id'), 'text':r['body']} for r in rows],
            evaluated_at=rows[-1]['created_at'], **({'pending_thread_status': references} if references else {}),
            **({'open_message_cases': cases} if cases else {}),
            **({'due_threads': pointer} if pointer else {}))

    @staticmethod
    def _context_block(body):
        return f'\n\n[held front-desk context: {len(body.encode())} bytes]\n{body}'

    @staticmethod
    def _held(conn, target, lane=None):
        """Read members for one logical subscriber without touching other batches."""
        if lane is None:
            import store_lifecycle_authority
            from store_assistant_binding import front_desk_aliases_conn

            recipients = sorted({target} | front_desk_aliases_conn(conn, store_lifecycle_authority.configured(conn)))
            marks = ','.join('?' * len(recipients))
            query = (f"kind=? AND recipient_stream_id IN ({marks}) "
                     "AND json_extract(metadata,'$.subscriber_lane') IS NULL")
            args = (HELD_KIND, *recipients)
        else:
            query = "kind='thread_delivery' AND json_extract(metadata,'$.subscriber_lane')=?"
            args = (lane,)
        pending = [dict(row) for row in conn.execute(
            f"SELECT * FROM v2_outbound_notices WHERE {query} AND delivered_at IS NULL AND terminal_at IS NULL "
            "ORDER BY created_at,notice_id", args)]
        typed, plain = [], []
        for row in pending:
            metadata = json.loads(row['metadata'])
            if metadata.get('error_alert_v1'):
                typed.append(row)
            elif not metadata.get('reserved_into_notice_id'):
                plain.append(row)
        return typed, plain

    @staticmethod
    def _deadline(rows, deadline_s):
        return datetime.fromisoformat(rows[0]['created_at']).timestamp() + deadline_s

    def _due(self, rows, now, deadline_s):
        return bool(rows) and (not self.enabled() or now >= self._deadline(rows, deadline_s))

    @staticmethod
    def _attempts(conn, earliest):
        """Use the existing pre-input receipts as the durable attempt fence."""
        by_batch = {}
        for row in conn.execute(
            "SELECT json_extract(reply,'$.delivery') FROM v2_tell_deliveries "
            "WHERE created_at >= ? AND json_extract(reply,'$.delivery.front_desk_attachment') IS NOT NULL",
            (earliest,),
        ):
            delivery = json.loads(row[0])
            if delivery.get('front_desk_no_input'):
                continue
            for nid in delivery['front_desk_attachment']['batch_ids']:
                by_batch.setdefault(nid, []).append(delivery)
        sends = {}
        for row in conn.execute(
            "SELECT to_stream_id,request_id,receipt_id,meta_json FROM v2_send_receipts WHERE created_at >= ? "
            "AND json_extract(meta_json,'$._input_proof.front_desk_attachment') IS NOT NULL ORDER BY rowid",
            (datetime.fromtimestamp(earliest, UTC).isoformat(),),
        ):
            meta = json.loads(row['meta_json'])
            source = row['to_stream_id'], row['request_id'], row['receipt_id']
            sends[source] = None if meta.get('pool_input_not_started') else meta['_input_proof']
        for (_target, request, receipt), proof in sends.items():
            if proof is not None:
                delivery = {**proof, 'text': proof['wire_text'], 'send_request_id': request,
                            'send_receipt_id': receipt}
                for nid in proof['front_desk_attachment']['batch_ids']:
                    by_batch.setdefault(nid, []).append(delivery)
        return by_batch

    @staticmethod
    def _recipient_proof(conn, attempt):
        """Use one exact, post-watermark native input occurrence in the original seat."""
        if attempt.get('proof_watermark_state') != 'reachable':
            return None
        target = attempt['to_stream_id']
        host, _, name = target.partition(':')
        birth = attempt.get('proof_session_created_at')
        generation = attempt.get('proof_generation')
        bound = conn.execute(
            "SELECT g.generation FROM sessions s JOIN v2_session_generations g USING(host,session_name) "
            "WHERE s.host=?1 AND s.session_name=?2 AND s.created_at=?3 UNION "
            "SELECT c.generation FROM v2_chat_checkpoints c JOIN v2_session_generation_history h "
            "USING(host,session_name,generation) WHERE c.host=?1 AND c.session_name=?2 AND c.session_created_at=?3",
            (host, name, birth),
        ).fetchall()
        if len(bound) != 1 or bound[0]['generation'] != generation:
            return None
        if attempt.get('proof_state') == 'proven' and attempt.get('proof_event_id'):
            return attempt['proof_event_id']  # the carrier's own native-input proof
        cursor = conn.execute(
            "SELECT event_id,event_json FROM session_event_tail "
            "WHERE stream_id=? AND session_created_at=? AND event_id>? ORDER BY event_id",
            (target, birth, attempt['proof_watermark']),
        )
        wire = attempt['text']
        # Intake projects an attached dispatch to its trigger. Only the dispatch whose
        # route owns that exact trigger wire may claim it; a bare send trigger never does.
        dispatch_id = attempt.get('front_desk_dispatch_id')
        trigger = trigger_wire(attempt) if dispatch_id else None
        route = trigger and operator_dispatch(conn, target, trigger, generation)
        send_source = (attempt.get('send_request_id'), attempt.get('send_receipt_id'))
        # A picture's trigger starts with its staged paths, so no route owns that wire.
        # Its own physical send can still prove it.
        materialized = trigger is not None and route is None and dispatch_id == send_source[0]
        trigger = trigger if route and route['dispatch_id'] == dispatch_id else None
        send_digest = (provider_text_digest(wire) if all(send_source)
                       and (not dispatch_id or materialized) else None)
        # A running turn echoes a queued input once. Only this send's own stamp proves it.
        owns_queued = all(send_source) and (not dispatch_id or materialized
                                            or trigger is not None and dispatch_id == send_source[0])
        matches = []
        for row in cursor:
            event = json.loads(row['event_json'])
            raw = event.get('raw') or {}
            if owns_queued and event.get('kind') == 'USER' and raw.get('subtype') == 'queued-command':
                occurrence = physical_send_user_occurrence(
                    conn, target, send_source, wire, scope=(birth, generation), queue_echo=True,
                )
                if occurrence and row['event_id'] in occurrence.member_ids:
                    return occurrence.anchor
                continue
            native = (event.get('kind') == 'USER' or
                      (event.get('kind') == 'TELL' and isinstance(raw.get('peer_wire_text'), str)))
            if (not native or raw.get('is_sidechain')
                    or raw.get('subtype') in {'queued-command', 'synthetic-user'}):
                continue
            exact_wire = delivery_wire(event) == wire
            if (send_digest is not None and event['kind'] == 'USER'
                    and (event.get('provider_text_digest') == send_digest
                         or exact_wire and (event.get('request_id') or event.get('receipt_id')))):
                # Ingest may retain only the send's caption. The C4 resolver
                # validates the native occurrence and its physical receipt.
                occurrence = physical_send_user_occurrence(
                    conn, target, send_source, wire, scope=(birth, generation),
                )
                return occurrence.anchor if occurrence and row['event_id'] in occurrence.member_ids else None
            if exact_wire or trigger is not None and delivery_wire(event) == trigger:
                matches.append(row['event_id'])
                if len(matches) > 1:
                    return None
        return matches[0] if matches else None

    @staticmethod
    def _fold_members(conn, nid, ids, stamp, *, delivered=False):
        conn.executemany(
            "UPDATE v2_outbound_notices SET terminal_at=?, terminal_reason='folded_into_digest', "
            "metadata=json_set(json_remove(metadata,'$.reserved_into_notice_id'),'$.folded_into_notice_id',?), "
            "delivered_at=CASE WHEN ? THEN ? ELSE delivered_at END WHERE notice_id=? AND terminal_at IS NULL",
            [(stamp, nid, int(delivered), stamp, member) for member in ids],
        )

    def _tick_plan(self, conn, binding, now, deadline_s, inflight, lane=None):
        typed, pending = self._held(conn, binding[0], lane) if lane else self._held(conn, binding[0])
        reserved = list(conn.execute(
            "SELECT * FROM v2_outbound_notices WHERE delivered_at IS NULL AND terminal_at IS NULL "
            "AND kind='lane_digest' AND json_extract(metadata,'$.front_desk_reserved')=1 "
            "AND json_extract(metadata,'$.subscriber_lane') IS ? ORDER BY created_at,notice_id", (lane,)
        ))
        attempts = self._attempts(conn, min(datetime.fromisoformat(r['created_at']).timestamp()
                                           for r in reserved) - 1) if reserved else {}
        ready, unattempted, proved, ended = {}, [], [], []
        for row in reserved:
            nid = row['notice_id']
            if nid in inflight:
                continue
            meta = json.loads(row['metadata'])
            if live_attempts := attempts.get(nid):
                host, _, name = row['recipient_stream_id'].partition(':')
                # A proof in the original binding settles even after that seat closed or rotated.
                if len(live_attempts) == 1 and (proof := self._recipient_proof(conn, live_attempts[0])):
                    proved.append((row, meta, proof, live_attempts[0]))
                elif not conn.execute(
                        "SELECT 1 FROM sessions s JOIN v2_session_generations g USING(host,session_name) "
                        "WHERE s.host=? AND s.session_name=? AND s.status='open' AND g.generation=?",
                        (host, name, meta['root_generation'])).fetchone():
                    ended.append((row, meta, 'superseded_binding'))
                elif now >= meta['deadline'] + UNPROVED_CARRIER_GRACE_S:
                    ended.append((row, meta, 'unconfirmed_after_bound'))
                continue
            unattempted.append((row, meta))
            if (self.mode == 'on' and self.enabled() and now < meta['deadline']
                    and (row['recipient_stream_id'], meta['root_generation']) == binding):
                ready[nid] = self._offer(row['body'], meta, binding)
        return typed, pending, ready, unattempted, proved, ended

    @staticmethod
    def _offer(body, metadata, binding):
        return {'body': body, 'deadline': metadata['deadline'], 'target': binding[0],
                'generation': binding[1], 'metadata': metadata}

    def _reserve(self, conn, rows, binding, deadline, *, due, reservations, lane=None):
        # Preserve the oldest unattempted identity when adding new members.
        # A previously fenced draft can become unattempted again after a
        # definite no-input outcome. Merge those drafts before any delivery.
        nid = reservations[0][0]['notice_id'] if reservations else 'd2:' + secrets.token_hex(32)
        from thread_home_route import open_cases
        from thread_status_reminders import desk_pointer, desk_references

        pointer = desk_pointer(conn, self.thread_ledger, binding[0]) if lane is None else None
        body = self._block(rows, nid, pointer=pointer)
        tail = []
        if (self.mode == 'on' and not due and len(rows) > 1
                and len(self._context_block(body).encode()) > CONTEXT_BYTES):
            def prefix_bytes(count):
                return len(self._context_block(self._block(rows[:count], nid, pointer=pointer)).encode())

            # Leave a too-large oldest member in deadline custody. It still
            # joins the tail if the timer wins before any attachment.
            count = max(1, bisect_right(range(1, len(rows)), CONTEXT_BYTES, key=prefix_bytes))
            rows, tail = rows[:count], rows[count:]
            body = self._block(rows, nid, pointer=pointer)
        references = desk_references(conn, self.thread_ledger, binding) if lane is None else []
        cases = open_cases(conn, self.config().stream_id) if lane is None else []
        if references or cases:
            annotated = self._block(rows, nid, references, cases, pointer)
            if len(self._context_block(annotated).encode()) <= CONTEXT_BYTES:
                body = annotated
        target, generation = binding
        ids = [row['notice_id'] for row in rows]
        metadata = {'root_generation': generation, 'front_desk_digest': True,
                    'member_notice_ids': ids, 'deadline': deadline,
                    'oldest_created_at': rows[0]['created_at'], 'front_desk_reserved': not due,
                    'event_kind': 'delivery', 'event_detail': 'next_wake',
                    'logical_recipient': self.config().stream_id}
        if any(json.loads(row['metadata']).get('report_warning') for row in rows):
            metadata['report_warnings'] = True
        if lane is not None:
            metadata['subscriber_lane'] = lane
        if due:
            metadata['delivery_path'] = 'deadline'
        if tail:
            metadata['next_member_notice_id'] = tail[0]['notice_id']
        if reservations:
            metadata_json = json.dumps(metadata, sort_keys=True, separators=(',', ':'))
            payload_digest = _outbound_notice_digest('lane_digest', nid, target, nid, body, metadata_json, '', '')
            conn.execute("UPDATE v2_outbound_notices SET recipient_stream_id=?, body=?, metadata=?, "
                         "payload_digest=? WHERE notice_id=?", (target, body, metadata_json, payload_digest, nid))
            for retired, _ in reservations[1:]:
                conn.execute("UPDATE v2_outbound_notices SET terminal_at=?, terminal_reason='folded_into_digest', "
                             "metadata=json_set(metadata,'$.folded_into_notice_id',?) WHERE notice_id=?",
                             (iso_now(), nid, retired['notice_id']))
        else:
            _insert_outbound_notice_conn(conn, notice_id=nid, tell_id=nid, kind='lane_digest', dedupe_key=nid,
                                        recipient_stream_id=target, body=body, metadata=metadata)
        if due:
            self._fold_members(conn, nid, ids, iso_now())
        else:
            conn.executemany(
                "UPDATE v2_outbound_notices SET metadata=json_set(metadata,'$.reserved_into_notice_id',?) "
                "WHERE notice_id=?", [(nid, member) for member in ids],
            )
            if tail:
                conn.executemany(
                    "UPDATE v2_outbound_notices SET metadata=json_remove(metadata,'$.reserved_into_notice_id') "
                    "WHERE notice_id=? AND json_extract(metadata,'$.reserved_into_notice_id') IS NOT NULL",
                    [(row['notice_id'],) for row in tail],
                )
        return nid, self._offer(body, metadata, binding)

    def _settle_reservation(self, conn, row, meta, proof, attempt):
        nid = row['notice_id']
        stamp = iso_now()
        meta.update(delivery_path='genuine_wake', proof_event_id=proof,
                    root_generation=attempt['proof_generation'],
                    proof_session_created_at=attempt['proof_session_created_at'],
                    trigger_id=attempt['front_desk_attachment'].get('trigger_id'),
                    trigger_receipt_kind='send' if attempt.get('send_receipt_id') else 'tell',
                    trigger_receipt_id=attempt.get('tell_id') or attempt.get('send_receipt_id'))
        conn.execute("UPDATE v2_outbound_notices SET delivered_at=?, recipient_stream_id=?, metadata=? "
                     "WHERE notice_id=?", (stamp, attempt['to_stream_id'], json.dumps(meta), nid))
        self._fold_members(conn, nid, meta['member_notice_ids'], stamp, delivered=True)

    def _draft_changes(self, pending, reservations, binding, now, deadline_s):
        deadlines = [meta['deadline'] for _, meta in reservations]
        if pending:
            deadlines.append(self._deadline(pending, deadline_s))
        deadline = min(deadlines, default=math.inf)
        due = bool(deadlines) and (not self.enabled() or now >= deadline)
        changed = due or len(reservations) > 1 or any(
            (row['recipient_stream_id'], meta['root_generation']) != binding for row, meta in reservations)
        if not changed and self.mode == 'on' and self.enabled():
            draft, metadata = reservations[0] if reservations else (None, {})
            # A previously excluded oldest member still blocks the later tail.
            new_prefix = bool(pending and pending[0]['notice_id'] != metadata.get('next_member_notice_id'))
            oversized_draft = (draft is not None and len(metadata['member_notice_ids']) > 1
                                and len(self._context_block(draft['body']).encode()) > CONTEXT_BYTES)
            changed = new_prefix or oversized_draft
        return changed, deadline, due

    async def tick(self, now=None):
        """Reserve, reconcile or hand due work to the existing outbox."""
        async with self.pass_lock:
            binding = self.binding()
            effective = self.mode if self.enabled() else 'off'
            if self.last_binding != (binding, effective):
                self.last_binding = (binding, effective)
                log.info('subsystem=front_desk_digest action=mode mode=%s effective=%s master=%s '
                         'owner=%s binding=%s pid=%s revision=%s', self.mode, effective, self.enabled(),
                         self.config().stream_id, binding, os.getpid(), self.served_revision)
            now = time.time() if now is None else now
            try:
                subscribers = await self.store.read_feature(self._subscriber_bindings)
            except Exception:
                subscribers = await self.store.submit(self._subscriber_bindings)
            plans = ([(None, binding)] if binding else []) + subscribers
            current = dict(plans)
            self.offers = {nid: offer for nid, offer in self.offers.items()
                           if effective == 'on' and offer['deadline'] > now
                           and current.get(offer['metadata'].get('subscriber_lane'))
                           == (offer['target'], offer['generation'])}

            # Attribute the plan's reader and writer to this digest tick.
            async def read_tick_plan(lane, target, deadline_s, inflight):
                def read(conn):
                    from parent_report_notice import uncertain

                    warning_due = lane is None and uncertain(conn, now, unqueued=True).fetchone() is not None
                    return warning_due, self._tick_plan(conn, target, now, deadline_s, inflight, lane)
                return await self.store.read_feature(read)

            for lane, target in plans:
                prepared = await self._prepare_subscriber(lane, target, now, effective, read_tick_plan)
                if prepared is None:
                    continue
                revision, write = prepared
                offers, records = await self.store.submit(lambda conn: write(conn))
                for nid, receiver, metadata, disposition, data in records:
                    self._record_batch(nid, receiver, metadata, disposition, **data)
                if self.offer_revision == revision:
                    self._replace_offers(lane, offers)

    @staticmethod
    def _subscriber_bindings(conn):
        from thread_delivery_cutover import role_binding

        rows = conn.execute("""SELECT DISTINCT json_extract(metadata,'$.subscriber_lane')
            FROM v2_outbound_notices
            WHERE terminal_at IS NULL AND delivered_at IS NULL AND kind IN ('thread_delivery','lane_digest')
              AND json_extract(metadata,'$.subscriber_lane') IS NOT NULL""")
        return [(lane, binding) for (lane,) in rows if (binding := role_binding(conn, lane)) is not None]

    def _replace_offers(self, lane, replacement):
        self.offers = {nid: offer for nid, offer in self.offers.items()
                       if offer['metadata'].get('subscriber_lane') != lane}
        self.offers.update(replacement)

    async def _prepare_subscriber(self, lane, binding, now, effective, read_tick_plan):
        from thread_delivery_cutover import role_binding

        deadline_s = 3600.0 if lane is not None else self.deadline_s()
        revision = self.offer_revision
        inflight = frozenset(self.inflight)
        try:
            warning_due, plan = await read_tick_plan(lane, binding, deadline_s, inflight)
            typed, pending, ready, reservations, proved, ended = plan
            if effective == 'observe' and lane is None:
                self.observed = ((binding, [row['notice_id'] for row in pending], self._deadline(pending, deadline_s))
                                 if pending else None)
            changed, _, _ = self._draft_changes(pending, reservations, binding, now, deadline_s)
            if not (warning_due or proved or ended or changed or self._due(typed, now, deadline_s)):
                if self.offer_revision == revision:
                    self._replace_offers(lane, ready)
                return
        except Exception:
            pass

        self._replace_offers(lane, {})
        revision = self.offer_revision
        inflight = frozenset(self.inflight)

        def op(conn):
            with conn:
                current = role_binding(conn, lane) if lane else self.binding()
                if current != binding:
                    return {}, []
                if lane is None:
                    from parent_report_notice import enqueue_warnings
                    enqueue_warnings(conn, current, now)
                typed, pending, ready, reservations, proved, ended = self._tick_plan(
                    conn, current, now, deadline_s, inflight, lane)
                self._fold_errors(conn, typed, *current, now, deadline_s)
                records = []
                for row, metadata, reason in ended:
                    stamp = iso_now()
                    conn.execute("UPDATE v2_outbound_notices SET terminal_at=?, terminal_reason=? WHERE notice_id=?",
                                 (stamp, reason, row['notice_id']))
                    self._fold_members(conn, row['notice_id'], metadata['member_notice_ids'], stamp)
                    records.append((row['notice_id'], row['recipient_stream_id'], metadata, reason, {}))
                for row, metadata, proof, attempt in proved:
                    self._settle_reservation(conn, row, metadata, proof, attempt)
                    target = attempt['to_stream_id']
                    records.append((row['notice_id'], target, metadata, 'settled', {
                        'delivery_path': 'genuine_wake', 'receipt_id': metadata['trigger_receipt_id'],
                        'receipt_kind': metadata['trigger_receipt_kind'],
                        'trigger_id': metadata['trigger_id'], 'proof_event_id': proof,
                        'late_proof': current != (target, attempt['proof_generation']) or now >= metadata['deadline'],
                    }))
                changed, deadline, due = self._draft_changes(pending, reservations, current, now, deadline_s)
                if changed:
                    rows = list(pending)
                    if reservations:
                        ids = [row['notice_id'] for row, _ in reservations]
                        marks = ','.join('?' * len(ids))
                        rows.extend(dict(row) for row in conn.execute(
                            "SELECT * FROM v2_outbound_notices WHERE kind IN (?, 'thread_delivery') AND terminal_at IS NULL "
                            f"AND json_extract(metadata,'$.reserved_into_notice_id') IN ({marks})",
                            (HELD_KIND, *ids)))
                        rows.sort(key=lambda row: (row['created_at'], row['notice_id']))
                        reservations.sort(key=lambda pair: (pair[1]['deadline'], pair[0]['notice_id']))
                    nid, offer = self._reserve(conn, rows, current, deadline, due=due, reservations=reservations, lane=lane)
                    records.append((nid, current[0], offer['metadata'], 'deadline_ready' if due else 'reserved', {
                        'custody': 'outbox' if due else 'held_members', 'delivery_path': 'deadline' if due else None,
                    }))
                    for retired, metadata in reservations[1:]:
                        records.append((retired['notice_id'], retired['recipient_stream_id'], metadata, 'folded', {
                            'folded_into_id': nid,
                        }))
                    ready.clear()
                    if not due and effective == 'on':
                        ready[nid] = offer
                return ready, records
        return revision, op

    def _fold_errors(self, conn, rows, target, generation, now, deadline_s):
        """Bound typed members separately; commit digest and member links together."""
        if not self._due(rows, now, deadline_s):
            return
        batches = []
        batch = []
        batch_key = None
        size = len('Error alert digest. Awareness only; review=#error-alerts\n'.encode())
        for row in rows:
            member = json.loads(row['metadata'])
            key = (member.get('family') == 'work_lane.v1', member['intent_kind'], bool(member.get('awareness')), member.get('policy_mode'))
            line = row['body'] + '\n'
            length = len(line.encode())
            if batch and (key != batch_key or len(batch) >= 100 or size + length > 16128):
                batches.append(batch)
                batch = []
                size = len('Error alert digest. Awareness only; review=#error-alerts\n'.encode())
            if size + length > 16128:
                raise ValueError('error_digest_member_oversize')
            batch.append(row)
            batch_key = key
            size += length
        if batch:
            batches.append(batch)
        for batch in batches:
            ids = [r['notice_id'] for r in batch]
            nid = 'error-digest:' + hashlib.sha256(('\0'.join(ids) + '\0' + target + '\0' + generation).encode()).hexdigest()
            lane = json.loads(batch[0]['metadata']).get('family') == 'work_lane.v1'
            header = 'Work update digest. Awareness only.\n' if lane else 'Error alert digest. Awareness only; review=#error-alerts\n'
            body = header + '\n'.join(r['body'] for r in batch)
            metas = [json.loads(r['metadata']) for r in batch]
            meta = {'error_alert_v1': True, 'typed_digest': True, 'front_desk_digest': True,
                    'root_generation': generation, 'member_notice_ids': ids,
                    'members': list(dict.fromkeys(m['notification_id'] for m in metas)),
                    'intent_kind': metas[0]['intent_kind'], 'awareness': bool(metas[0].get('awareness')),
                    'policy_mode': metas[0].get('policy_mode'),
                    'family': 'work_lane.v1' if lane else None}
            _insert_outbound_notice_conn(conn, notice_id=nid, tell_id=nid, kind='error_alert', dedupe_key=nid,
                recipient_stream_id=target, body=body, metadata=meta)
            for row, member in zip(batch, metas):
                member['folded_into_notice_id'] = nid
                conn.execute("UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='folded_into_digest',metadata=? WHERE notice_id=?",
                    (iso_now(), json.dumps(member,sort_keys=True), row['notice_id']))
