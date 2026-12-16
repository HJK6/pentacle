"""Asynchronous, bounded satellite child-usage admission."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
from typing import Any

from store_specs import _session_row
from usage_admission import clock_band, epoch, iso_ms, parse_clock

log = logging.getLogger('chat_streamd_v2.usage_child_remote')
_HEX64 = re.compile(r'[0-9a-f]{64}\Z')


def _bounded_item(item: Any) -> bool:
    fields = {'stream_id', 'session_generation', 'native_session_id', 'source_pane_pid',
              'parent_digest', 'child_digest', 'agent_id', 'records', 'gap'}
    if not isinstance(item, dict) or set(item) != fields or type(item['gap']) is not bool:
        return False
    limits = {'stream_id': 256, 'session_generation': 256, 'native_session_id': 256,
              'source_pane_pid': 32, 'parent_digest': 64, 'child_digest': 64, 'agent_id': 128}
    if any(not isinstance(item[key], str) or not item[key] or len(item[key]) > limit
           for key, limit in limits.items()):
        return False
    records = item['records']
    if not isinstance(records, list) or len(records) > 256:
        return False
    for record in records:
        if (not isinstance(record, dict)
                or set(record) != {'type', 'sessionId', 'isSidechain', 'agentId', 'transcript_ts', 'message'}
                or record.get('type') != 'assistant' or record.get('isSidechain') is not True
                or any(not isinstance(record.get(key), str) or len(record[key]) > limit
                       for key, limit in (('sessionId', 256), ('agentId', 128), ('transcript_ts', 64)))):
            return False
        message = record['message']
        if (not isinstance(message, dict) or set(message) != {'id', 'usage', 'model'}
                or not isinstance(message['id'], str) or not message['id'] or len(message['id']) > 256
                or (message['model'] is not None and (not isinstance(message['model'], str) or len(message['model']) > 128))):
            return False
        usage = message['usage']
        if (not isinstance(usage, dict)
                or set(usage) != {'input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens', 'output_tokens'}
                or any(type(value) is not int or not 0 <= value <= 2**63 - 1 for value in usage.values())):
            return False
    return True


class RemoteChildUsage:
    def __init__(self, store, sessions=None, inventory_emitter=None):
        self.store, self.sessions, self.inventory_emitter = store, sessions, inventory_emitter
        self.capabilities: dict[tuple[str, int, str], tuple[str, float]] = {}
        self.jobs: dict[tuple[str, int, str], tuple[str, asyncio.Task]] = {}

    def offer(self, msg: dict, host: str) -> dict[str, Any]:
        """Return immediately; an independent job owns child admission and its ACK."""
        block = msg.get('usage_child')
        pid, incarnation = msg.get('satellite_pid'), msg.get('satellite_incarnation')
        if (not isinstance(block, dict) or block.get('version') != 1 or type(pid) is not int
                or not isinstance(incarnation, str) or not incarnation or len(incarnation) > 128):
            return {'version': 1, 'error': 'bad_child_block'}
        key = (host, pid, incarnation)
        if block.get('probe') is True and set(block) == {'version', 'probe'}:
            prior = self.jobs.pop(key, None)
            if prior and not prior[1].done(): prior[1].cancel()
            token, activated = secrets.token_hex(16), time.time()
            if len(self.capabilities) >= 1024:
                oldest = next(iter(self.capabilities))
                self.capabilities.pop(oldest, None)
                old_job = self.jobs.pop(oldest, None)
                if old_job and not old_job[1].done(): old_job[1].cancel()
            self.capabilities[key] = (token, activated)
            return {'version': 1, 'token': token, 'activated_at': iso_ms(activated)}
        capability = self.capabilities.get(key)
        if capability is None or block.get('token') != capability[0]:
            return {'version': 1, 'error': 'child_capability_missing'}
        if set(block) != {'version', 'token', 'item'} or not _bounded_item(block.get('item')):
            return {'version': 1, 'error': 'bad_child_item'}
        encoded = json.dumps(block, sort_keys=True, separators=(',', ':')).encode()
        if len(encoded) > 64 * 1024:
            return {'version': 1, 'error': 'bad_child_block'}
        fingerprint = hashlib.sha256(encoded).hexdigest()
        existing = self.jobs.get(key)
        if existing:
            previous, task = existing
            if previous == fingerprint:
                if not task.done(): return {'version': 1, 'pending': True}
                if task.cancelled(): return {'version': 1, 'error': 'child_interrupted'}
                result = task.result()
                if result.get('error') != 'child_transient':
                    return result
            if not task.done(): return {'version': 1, 'pending': True}
        payload = {'usage_child': json.loads(encoded), 'clock': msg.get('clock'),
                   'wire_version': msg.get('wire_version')}
        task = asyncio.create_task(self._run(payload, host, capability), name='usage-child-remote')
        self.jobs[key] = (fingerprint, task)
        return {'version': 1, 'pending': True}

    async def _run(self, msg: dict, host: str, capability: tuple[str, float]) -> dict[str, Any]:
        try:
            return await self._admit(msg, host, capability)
        except Exception as exc:
            log.warning('remote child admission failed host=%s: %s', host, type(exc).__name__)
            return {'version': 1, 'error': 'child_failed'}

    async def _session(self, host: str, name: str) -> dict[str, Any] | None:
        return await self.store.read_feature(lambda conn: _session_row(conn, conn.execute(
            'SELECT * FROM sessions WHERE host=? AND session_name=?', (host, name)).fetchone()))

    async def _admit(self, msg: dict, host: str, capability: tuple[str, float]) -> dict[str, Any]:
        block = msg['usage_child']
        item = block.get('item')
        timing = {'clock': msg.get('clock'), 'receipt_now': time.time()} if type(msg.get('wire_version')) is int and msg['wire_version'] >= 2 else None
        clock = parse_clock(timing.get('clock')) if timing else None
        if not isinstance(item, dict) or clock is None:
            return {'version': 1, 'error': 'child_clock_unavailable'}
        sid, gen, native = item.get('stream_id'), item.get('session_generation'), item.get('native_session_id')
        digest, child_digest, pid_text = item.get('parent_digest'), item.get('child_digest'), item.get('source_pane_pid')
        agent, records, gap = item.get('agent_id'), item.get('records'), item.get('gap')
        if (not isinstance(sid, str) or len(sid) > 256 or not sid.startswith(host + ':')
                or not isinstance(gen, str) or not gen or len(gen) > 256
                or not isinstance(native, str) or not native or len(native) > 256
                or not isinstance(pid_text, str) or not pid_text or len(pid_text) > 32
                or not isinstance(digest, str) or _HEX64.fullmatch(digest) is None
                or not isinstance(child_digest, str) or _HEX64.fullmatch(child_digest) is None
                or not isinstance(agent, str) or len(agent) > 128 or re.fullmatch(r'[A-Za-z0-9_-]+', agent) is None
                or not isinstance(records, list) or len(records) > 256 or type(gap) is not bool):
            return {'version': 1, 'error': 'bad_child_item'}
        row = await self._session(host, sid.split(':', 1)[1])
        if (not row or row.get('status') != 'open' or row.get('provider') != 'claude'
                or row.get('session_generation') != gen or str(row.get('pane_pid') or '') != pid_text):
            return {'version': 1, 'error': 'child_parent_mismatch'}
        offset, uncertainty = clock_band(None, clock)
        valid_records = []
        for record in records:
            stamp = epoch(record.get('transcript_ts')) if isinstance(record, dict) else None
            message = record.get('message') if isinstance(record, dict) else None
            usage = message.get('usage') if isinstance(message, dict) else None
            if (not isinstance(record, dict) or record.get('isSidechain') is not True
                    or record.get('sessionId') != native or record.get('agentId') != agent
                    or set(record) != {'type', 'sessionId', 'isSidechain', 'agentId', 'transcript_ts', 'message'}
                    or record.get('type') != 'assistant' or not isinstance(message, dict)
                    or set(message) != {'id', 'usage', 'model'} or not isinstance(usage, dict)
                    or set(usage) != {'input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens', 'output_tokens'}
                    or not isinstance(message.get('id'), str) or not message['id'].strip() or len(message['id']) > 256
                    or any(type(value) is not int or value < 0 for value in usage.values())
                    or (message.get('model') is not None and (not isinstance(message['model'], str)
                        or not message['model'].strip() or len(message['model']) > 128))
                    or stamp is None or stamp + offset - uncertainty <= capability[1] + .002):
                gap = True
                continue
            valid_records.append(record)
        records = valid_records
        await self.store.note_child_coverage(host=host, stream_id=sid, generation=gen, producer='satellite',
                                             activated_at=iso_ms(capability[1]),
                                             status='unknown' if gap else 'active_unknown')
        if records:
            outcome = await self.store.record_usage_checked(row, records, native_session_id=native,
                collection_host=host, source_file_identity_digest=digest, source_class='child',
                child_digest=child_digest, source_origin='satellite', timing=timing)
            if not outcome.get('accepted'):
                return {'version': 1, 'error': outcome.get('reason') or 'child_refused'}
            if outcome.get('refused') or any(x not in ('recorded', 'replayed') for x in outcome.get('merge_outcomes', ())):
                await self.store.note_child_coverage(host=host, stream_id=sid, generation=gen,
                    producer='satellite', activated_at=iso_ms(capability[1]), status='unknown')
                if any(item.get('transient') for item in outcome.get('refused', ())):
                    return {'version': 1, 'error': 'child_transient'}
            snapshot = outcome.get('snapshot')
            projected = (self.sessions is not None and isinstance(snapshot, dict) and
                         self.sessions.apply_durable(sid, expected_generation=gen, usage=snapshot) is not None)
            if projected and self.inventory_emitter is not None:
                await self.inventory_emitter.emit_if_changed()
        return {'version': 1, 'accepted': True}
