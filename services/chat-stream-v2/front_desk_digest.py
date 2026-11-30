"""Front-desk-only admission, backed by the existing notice outbox.

Held rows cannot be claimed for delivery. Wake inputs pass through unchanged;
only deadline batches use the ordinary lane_digest delivery path.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import time

from message_envelopes import build_message_envelope
from screen_monitor_principal import ACTOR as SCREEN_MONITOR_ACTOR
from store_routing import _insert_outbound_notice_conn
from v2_runtime import env_number, iso_now, primary_assistant_name

log = logging.getLogger('chat_streamd_v2.front_desk_digest')
HELD_KIND = 'front_desk_held'
DIGEST_TOKEN = object()
# Set in-process by the notice queue for an immediate work-lane alert (lost lead);
# no wire input can carry this object.
WAKE_TOKEN = object()
# A tell from a seat the operator typed in within this window wakes the desk.
OPERATOR_CHAT_WINDOW_S = 12 * 3600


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


class FrontDeskDigest:
    def __init__(self, store, config, sessions=lambda: None):
        self.store = store
        self.config = config
        self.sessions = sessions

    def binding(self):
        cfg = self.config()
        if cfg.enabled and cfg.name == primary_assistant_name() and cfg.direct_primary:
            return cfg.direct_primary_stream_id, cfg.direct_primary_generation
        return None

    def matches(self, target):
        binding = self.binding()
        return bool(binding and target == binding[0])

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
        if not self.enabled():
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
                return None
        auth = msg.get('_auth_context') or {}
        wake = (auth.get('operator_authenticated') is True
                or (verb == 'tell' and self._from_operator_chat(msg, auth))
                or msg.get('_assistant_operator_authenticated') is True
                or (verb == 'tell' and msg.get('from_stream_id') == SCREEN_MONITOR_ACTOR
                    and isinstance(original, str)
                    and original.startswith(('CODEX RESET SIGNAL ', 'CODEX RESET WATCHER FAILURE:')))
                or (verb == 'tell' and not kind
                    and text.upper().startswith(('GATE', 'BLOCKER', 'START', 'END')))
                # Preserve the existing classification for typed notices and sends.
                or re.match(r'^(GATE|BLOCKER)\b', text, re.I)
                or kind in {'report', 'notification_answer', 'wake', 'wake_urgent', 'wake_missed', 'external_work_due', 'owed_due', 'spawn_delivery_failed',
                            'screen_lease_contended', 'screen_lease_revoked'}
                or msg.get('_front_desk_wake_token') is WAKE_TOKEN
                or text.startswith('[child_report_ready'))
        if not drop and wake:
            return None
        identity = str(msg.get('tell_id') or msg.get('request_id') or hashlib.sha256(body.encode()).hexdigest())
        nid = self._held_id(target_stream_id, verb, identity)
        if not drop:
            try:
                await self.store.enqueue_outbound_notice(notice_id=nid, tell_id=nid,
                    kind=HELD_KIND, dedupe_key=nid, recipient_stream_id=target_stream_id,
                    source_stream_id=msg.get('from_stream_id'), body=body,
                    metadata={'root_generation':self.binding()[1]})
            except ValueError as exc:
                if tell_key and str(exc).startswith('outbound_notice_conflict'):
                    from comms import Comms
                    raise Comms._conflict(tell_key) from None
                raise
        log.info('subsystem=front_desk_digest bug_ref=front_desk_wake_reduction action=%s target=%s',
                 'drop' if drop else 'hold', target_stream_id)
        return self._held_reply(verb, None if drop else nid)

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

    async def _retained_tell_hold(self, target, body, msg, tell_key):
        """Recover or refuse a caller-keyed tell whose deterministic hold exists.

        Identical retained body/recipient/source recovers the persisted outcome
        without a second enqueue; anything else is `tell_id_conflict`. The hold
        carries no caller-key or digest metadata, so only what it retained can be
        compared (a cross-recipient change is not detectable here)."""
        nid = self._held_id(target, 'tell', tell_key)
        row = await self.store.submit(lambda conn: conn.execute(
            "SELECT body, recipient_stream_id, source_stream_id FROM v2_outbound_notices WHERE notice_id=?",
            (nid,)).fetchone())
        if row is None:
            return None
        if (row['body'] not in (body, legacy_sanitize_source(msg, body))
                or (row['recipient_stream_id'], row['source_stream_id'] or '') != (
                    target, msg.get('from_stream_id') or '')):
            from comms import Comms
            raise Comms._conflict(tell_key)
        return self._held_reply('tell', nid)

    async def _rows(self, target):
        return await self.store.submit(lambda conn: [dict(row) for row in conn.execute(
            "SELECT * FROM v2_outbound_notices WHERE kind=? AND recipient_stream_id=? "
            "AND delivered_at IS NULL AND terminal_at IS NULL ORDER BY created_at,notice_id", (HELD_KIND,target))])

    def _block(self, rows):
        nid='d2:'+hashlib.sha256('\0'.join(r['notice_id'] for r in rows).encode()).hexdigest()
        body=build_message_envelope('lane_digest', notice_id=nid,
            lanes=[{'stream_id':r.get('source_stream_id'), 'text':r['body']} for r in rows],
            evaluated_at=rows[-1]['created_at'])
        return nid, body

    @staticmethod
    def _held(conn, target):
        """Typed and plain held rows for the binding, oldest first."""
        import store_lifecycle_authority
        from store_assistant_binding import front_desk_aliases_conn
        # Held rows were never attempted, so rows held for a proved former
        # FD seat fold for the current binding with their original deadline.
        recipients = sorted({target} | front_desk_aliases_conn(conn, store_lifecycle_authority.configured(conn)))
        marks = ','.join('?' * len(recipients))
        pending = [dict(row) for row in conn.execute(
            f"SELECT * FROM v2_outbound_notices WHERE kind=? AND recipient_stream_id IN ({marks}) "
            "AND delivered_at IS NULL AND terminal_at IS NULL ORDER BY created_at,notice_id",
            (HELD_KIND, *recipients))]
        typed = [row for row in pending if json.loads(row.get('metadata') or '{}').get('error_alert_v1')]
        return typed, [row for row in pending if row not in typed]

    def _due(self, rows, now, deadline_s):
        """Whether a bucket folds now: its oldest row is past the deadline, or holding is off."""
        from datetime import datetime
        if not rows:
            return False
        oldest = datetime.fromisoformat(rows[0]['created_at'].replace('Z', '+00:00')).timestamp()
        return not self.enabled() or now >= oldest + deadline_s

    async def tick(self, now=None):
        """Atomically fold due held rows into the existing lane_digest outbox."""
        binding = self.binding()
        if not binding:
            return
        now = time.time() if now is None else now
        deadline_s = self.deadline_s()
        # Only a due bucket can change anything. The writer takes the binding
        # afresh and recomputes its own members; an error lets it decide.
        try:
            if not await self.store.read_feature(lambda conn: any(
                    self._due(rows, now, deadline_s) for rows in self._held(conn, binding[0]))):
                return
        except Exception:
            pass
        binding = self.binding()
        if not binding:
            return
        target, generation = binding
        def op(conn):
            with conn:
                typed, pending = self._held(conn, target)
                self._fold_errors(conn, typed, target, generation, now, deadline_s)
                # Turning admission off also drains the pre-existing backlog
                # on the next sweep. A restart retains the original deadline;
                # held rows from a prior generation or a prior bound seat are
                # folded for the current binding rather than stranded forever.
                if not self._due(pending, now, deadline_s):
                    return
                nid, body = self._block(pending)
                _insert_outbound_notice_conn(conn, notice_id=nid, tell_id=nid, kind='lane_digest', dedupe_key=nid,
                    recipient_stream_id=target, body=body,
                    metadata={'root_generation': generation, 'front_desk_digest': True})
                for row in pending:
                    meta = json.loads(row.get('metadata') or '{}')
                    meta['folded_into_notice_id'] = nid
                    conn.execute("UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='folded_into_digest',metadata=? WHERE notice_id=?",
                                 (iso_now(), json.dumps(meta, sort_keys=True), row['notice_id']))
        await self.store.submit(op)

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
