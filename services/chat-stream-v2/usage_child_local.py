"""Independent forward-only child usage observer for local Claude sessions."""
from __future__ import annotations

import asyncio
import logging
import os
from time import time
from typing import Any

from commit_wake import CommitWake
from provider_accounts import transcript_allowed
from store_specs import _session_row
from usage_admission import iso_ms
from usage_child_reader import ChildReader, sanitize_record
from usage_provenance import source_file_identity_digest

log = logging.getLogger('chat_streamd_v2.usage_child_local')
SCAN_INTERVAL_S = 1.0


class LocalChildUsage:
    """Scan at most one bound source per pass, away from the chat ingest task."""
    def __init__(self, store, sessions, ingest, *, local_host: str):
        self.store, self.sessions, self.ingest = store, sessions, ingest
        self.local_host = local_host
        self.reader = ChildReader()
        self.signal = CommitWake()
        self.frontier: str | None = None
        self.ready: dict[str, str] = {}

    def wake(self, stream_id: str) -> None:
        row = self.sessions.get(stream_id)
        if isinstance(row, dict) and row.get('session_generation'):
            self.ready[stream_id] = str(row['session_generation'])
        self.signal.wake()

    async def run_forever(self) -> None:
        loop = asyncio.get_running_loop()
        next_scan = 0.0
        try:
            while True:
                await self.signal.wait(SCAN_INTERVAL_S)
                delay = next_scan - loop.time()
                if delay > 0:
                    await asyncio.sleep(delay)
                try:
                    await self.run_once()
                except Exception as exc:
                    log.warning('local child pass failed: %s', type(exc).__name__)
                next_scan = loop.time() + SCAN_INTERVAL_S

        finally:
            self.reader.close()

    async def run_once(self) -> None:
        rows = sorted((row for row in self.sessions.list_open()
                       if row.get('host') == self.local_host and row.get('provider') == 'claude'
                       and row.get('stream_id') in self.ingest._streams
                       and self.ready.get(row['stream_id']) == str(row.get('session_generation') or '')),
                      key=lambda row: row['stream_id'])
        live = {row.get('stream_id') for row in self.sessions.list_open()}
        self.ready = {sid: generation for sid, generation in self.ready.items() if sid in live}
        active = {(st.path, st.generation) for st in self.ingest._streams.values() if st.path and st.generation}
        for parent, generation in list(self.reader.parents):
            if (parent, generation) not in active:
                self.reader.forget(parent, generation)
        if not rows:
            return
        row = next((r for r in rows if self.frontier is None or r['stream_id'] > self.frontier), rows[0])
        self.frontier = row['stream_id']
        await self._scan(row)

    async def _mark(self, sid: str, generation: str, activation: str | None, status: str) -> None:
        await self.store.note_child_coverage(host=self.local_host, stream_id=sid, generation=generation,
                                             producer='local', activated_at=activation, status=status)

    async def _session(self, name: str) -> dict[str, Any] | None:
        return await self.store.read_feature(lambda conn: _session_row(conn, conn.execute(
            'SELECT * FROM sessions WHERE host=? AND session_name=?', (self.local_host, name)).fetchone()))

    async def _scan(self, row: dict[str, Any]) -> None:
        sid = str(row.get('stream_id') or '')
        current = self.sessions.get(sid) or row
        generation = str(current.get('session_generation') or '')
        st = self.ingest._streams.get(sid)
        binding = current.get('observer_binding')
        account = current.get('account_binding')
        transcript = binding.get('transcript') if isinstance(binding, dict) else None
        if (not generation or current.get('status') != 'open' or not st or not st.path
                or not st.session_id or st.fd is None or not isinstance(transcript, dict)
                or not isinstance(account, dict) or st.identity_incident_id or st.checkpoint_hold):
            return
        try:
            persisted = await self._session(str(current.get('session_name') or ''))
            if not persisted or persisted.get('session_generation') != generation:
                return
            if persisted.get('observer_binding') != binding:
                current = persisted
                binding = current.get('observer_binding')
                account = current.get('account_binding')
                transcript = binding.get('transcript') if isinstance(binding, dict) else None
                self.sessions.apply_durable(sid, expected_generation=generation, observer_binding=binding)
            if (current.get('status') != 'open' or not isinstance(transcript, dict)
                    or transcript.get('path') != st.path or transcript.get('session_id') != st.session_id
                    or not isinstance(account, dict) or not transcript_allowed(st.path, 'claude', account)):
                return
            _, name = self.sessions.split(sid)
            if await self.ingest._prove_provider_root(current, name) is None:
                return
            opened = await asyncio.to_thread(os.fstat, st.fd)
            path_stat = await asyncio.to_thread(os.stat, st.path, follow_symlinks=False)
            bound_id = transcript.get('file_id')
            if (not isinstance(bound_id, (list, tuple)) or len(bound_id) < 2
                    or tuple(bound_id[:2]) != (opened.st_dev, opened.st_ino)
                    or (opened.st_dev, opened.st_ino) != (path_stat.st_dev, path_stat.st_ino)):
                raise ValueError('parent_source_changed')
            source_digest = source_file_identity_digest(st.path)
            after = await asyncio.to_thread(os.stat, st.path, follow_symlinks=False)
            if (opened.st_dev, opened.st_ino) != (after.st_dev, after.st_ino):
                raise ValueError('parent_source_changed')
            result = await asyncio.to_thread(self.reader.poll, st.path, st.session_id, generation, not_before=time())
            activation = result['activation']
            await self._mark(sid, generation, iso_ms(activation) if activation is not None else None,
                             'unknown' if result['gap'] else 'active_unknown')
            for span in result['spans']:
                records = [sanitize_record(record) for record in span['records']]
                if any(record is None for record in records):
                    await self._mark(sid, generation, iso_ms(activation), 'unknown')
                    records = [record for record in records if record is not None]
                if records:
                    now = time()
                    outcome = await self.store.record_usage_checked(current, records,
                        native_session_id=st.session_id, collection_host=self.local_host,
                        source_file_identity_digest=source_digest, source_class='child', child_digest=span['digest'],
                        source_origin='local',
                        timing={'clock': {'offset_s': 0.0, 'rtt_s': 0.0, 'server_now': iso_ms(now)},
                                'receipt_now': now})
                    if not outcome.get('accepted') or outcome.get('refused') or any(
                        fate not in ('recorded', 'replayed') for fate in outcome.get('merge_outcomes', ())
                    ):
                        await self._mark(sid, generation, iso_ms(activation), 'unknown')
                        if not outcome.get('accepted') or any(item.get('transient') for item in outcome.get('refused', ())):
                            continue
                    refreshed = await self._session(current['session_name'])
                    if refreshed:
                        current = refreshed
                        self.sessions.apply_durable(sid, expected_generation=generation,
                                                    observer_binding=current.get('observer_binding'),
                                                    usage=current.get('usage'))
                self.reader.acknowledge(st.path, generation, span)
        except Exception as exc:
            log.warning('local child usage unavailable stream=%s: %s', sid, type(exc).__name__)
            try:
                if generation:
                    await self._mark(sid, generation, None, 'unknown')
            except Exception:
                pass  # absent marker is unknown too
