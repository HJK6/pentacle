"""Methods of the Satellite class in satellite.py@5bc27a19 that resend a closed source, unmodified but for the
indentation. `old_satellite` in test_satellite_resend_place.py runs them with the names of today's module."""
def _capture_chat_source(self, tail):
    """Keep an integrity anchor for the retained bytes before sending."""
    if tail.binding:
        birth = self._source_file_birth(tail.path)
        if self._source_file_identity_digest(tail.path) == tail.binding['file_digest']:
            # Local-only: a boot may renumber st_dev, never inode or birth time.
            if birth is not None:
                tail.binding.setdefault('file_identity', birth)
        elif birth is None or tail.binding.get('file_identity') != birth:
            tail.recovery_gap = 'source_file_replaced'
            return
    size = os.path.getsize(tail.path)
    if tail.observed_size and (size < tail.observed_size or
            self._prefix_digest(tail.path, tail.observed_size) != tail.observed_digest):
        tail.recovery_gap = 'source_truncated_or_changed'
        return
    if size != tail.observed_size or not tail.observed_digest:
        tail.observed_size = size
        tail.observed_digest = self._prefix_digest(tail.path, size)


def _collect_chat_recovery(self, budget, events, high_water):
    # A save below can retire finished tails over the cap; skip those, never resend them.
    for key, tail in list(self._recovering.items()):
        if tail.recovery_gap or self._recovering.get(key) is not tail:
            continue
        if not tail.binding:
            tail.recovery_gap = 'original_identity_unproven'
            continue
        try:
            self._capture_chat_source(tail)
            if tail.recovery_gap:
                continue
            wire = {k: v for k, v in tail.binding.items() if k != 'file_identity'}
            if tail.recovery_range is None:
                if tail.recovery_parent:
                    # Live ACKs may have moved farther ahead; replay that
                    # bridge through the shared dedupe sink for exact range continuity.
                    tail.offset = tail.recovery_parent['end']
                    if self._prefix_digest(tail.path, tail.offset) != tail.recovery_parent['digest']:
                        tail.recovery_gap = 'recovery_prefix_changed'
                        continue
                # Capture complete-record EOF once. Incomplete trailing bytes
                # stay explicit/non-green and are never silently acknowledged.
                size = os.path.getsize(tail.path)
                with open(tail.path, 'rb') as f:
                    f.seek(max(0, size - self.config.max_read_bytes))
                    suffix = f.read()
                end = size - len(suffix) + suffix.rfind(b'\n') + 1
                if end < tail.offset:
                    tail.recovery_gap = 'incomplete_source_record'
                    continue
                tail.partial_tail_bytes = size - end
                if end == tail.offset and tail.recovery_parent:
                    continue  # retained identity at EOF; no empty range loop
                tail.recovery_range_id = os.urandom(16).hex()
                tail.recovery_range = {'start': tail.offset, 'end': end,
                    'digest': self._prefix_digest(tail.path, end)}
                # Fixed range and original binding reach disk before wire.
                self._save_chat_checkpoint()
            fixed = tail.recovery_range
            if self._prefix_digest(tail.path, fixed['end']) != fixed['digest']:
                tail.recovery_gap = 'recovery_range_changed'
                continue
            if tail.offset >= fixed['end']:
                # Empty ranges and lost final ACKs still need their durable
                # handoff response. Never discard proof before that receipt.
                self._pass_recovery.append({**wire, 'range_id': tail.recovery_range_id,
                    'predecessor': tail.recovery_parent, 'range': fixed,
                    'from_offset': tail.offset, 'next_offset': tail.offset})
                continue
            before = len(events)
            pending, _ = self._collect_stream(tail, budget, events)
            budget -= len(events) - before
            self._pass_recovery.append({**wire, 'range_id': tail.recovery_range_id,
                    'predecessor': tail.recovery_parent, 'range': fixed,
                'from_offset': tail.offset, 'next_offset': pending})
            if pending != tail.offset:
                high_water[tail.path] = pending
        except (OSError, ValueError) as exc:
            tail.recovery_gap = 'source_unavailable'
            log.error('chat recovery gap stream=%s: %s', tail.session_name, exc)
        if budget <= 0:
            break
    return budget


def _apply_ack(self, ack: dict, high_water: dict[str, int]) -> str | None:
    """Advance acked offsets and read the version verdict. Returns a target
    SHA to update to, or None."""
    kind = str(ack.get("type") or "")
    try:
        self._apply_child_ack(ack, kind)
    except Exception as exc:
        log.warning('child usage ack failed: %s', type(exc).__name__)
        self._child_failed()
    self._apply_unfenced_ack(ack)
    if kind == "event.push.error":
        log.warning("push rejected: %s", ack.get("error"))
        version = ack.get("version") if isinstance(ack.get("version"), dict) else {}
        if version.get("status") == "update_required":
            return str(version.get("target_sha") or "") or None
        return None
    if kind != "event.push.ok":
        return None
    usage_was_acknowledged = "usage_recorded" in ack or "usage_replayed" in ack or "usage_rejected" in ack
    provenance_ack = ack.get("usage_provenance")
    if getattr(self, "_provenance_probe_inflight", False):
        self._provenance_probe_inflight = False
        if not isinstance(provenance_ack, dict):
            self._provenance_supported = False  # predates provenance entirely
        else:
            granted = negotiated_version(provenance_ack)
            if granted is not None:
                self._provenance_version = granted
                self._provenance_reprobe_at = time.monotonic() + PROVENANCE_REPROBE_S
    elif isinstance(provenance_ack, dict) and provenance_ack.get("error") == "unsupported_version":
        # A rolled-back daemon: resend the kept batch as version 1, re-probe later.
        self._provenance_version = 1
        self._provenance_reprobe_at = time.monotonic() + PROVENANCE_REPROBE_S
    if getattr(self, "_inflight_provenance", None):
        # A daemon that ignores the block (older release) stops further
        # attachment until reconnect; backfill recovers what it missed.
        self._provenance_supported = isinstance(provenance_ack, dict)
    if isinstance(provenance_ack, dict) and not provenance_ack.get("error"):
        # Per-item rejections are final (backfill is the authority); only a
        # whole-block error keeps the batch for the next push.
        pending_provenance = getattr(self, "_pending_provenance", {})
        for key, sent in getattr(self, "_inflight_provenance", {}).items():
            if pending_provenance.get(key) is sent:  # never drop a newer replacement
                pending_provenance.pop(key, None)
    self._inflight_provenance = {}
    # Record-level v2 refusals (`index`) are final or already held; only
    # an item-level rejection keeps the stream's offset and pending item.
    usage_rejected_streams = {
        str(item.get("stream_id") or "")
        for item in (ack.get("usage_rejected") or ())
        if isinstance(item, dict) and item.get("stream_id") and "index" not in item
    } - getattr(self, "_rehoused_streams", set())
    if usage_was_acknowledged:
        pending_usage = getattr(self, "_pending_usage", {})
        for stream_id in list(pending_usage):
            if stream_id not in usage_rejected_streams:
                pending_usage.pop(stream_id, None)
    dropped_streams: set[str] = set()
    refused_recovery_tokens: set[str] = set()
    refused_recovery_streams: set[str] = set()
    for item in ack.get("dropped") or ():
        if isinstance(item, dict):
            if item.get('checkpoint_id') is not None:
                refused_recovery_tokens.add(str(item['checkpoint_id']))
                refused_recovery_streams.add(str(item.get('stream_id') or ''))
                continue  # historical refusal never freezes a later live generation
            stream_id = str(item.get("stream_id") or "")
            if stream_id.startswith(f"{self.config.host}:"):
                tail = self._tails.get(stream_id.removeprefix(f"{self.config.host}:"))
                if tail is not None:
                    tail.source_pane_pid = f"!{tail.source_pane_pid.removeprefix('!')}"
                    dropped_streams.add(stream_id)
    # A frozen tail has no events to prove its own recovery.  The daemon
    # therefore names only streams whose previously closed row has opened
    # again; leave a stream named in this same ack's drop list frozen.
    for stream_id in ack.get("reopened") or ():
        if not isinstance(stream_id, str) or stream_id in dropped_streams:
            continue
        if not stream_id.startswith(f"{self.config.host}:"):
            continue
        tail = self._tails.get(stream_id.removeprefix(f"{self.config.host}:"))
        if tail is not None and tail.source_pane_pid.startswith("!"):
            tail.source_pane_pid = tail.source_pane_pid.removeprefix("!")
            log.info("tail resumed after daemon-confirmed row reopen stream=%s", stream_id)
    # Durable accept confirmed → advance each acked file's offset.
    for name, st in self._tails.items():
        stream_id = f"{self.config.host}:{name}"
        if (
            stream_id not in dropped_streams
            and stream_id not in usage_rejected_streams
            and st.path in high_water
        ):
            self._replay_offset(st)
            st.offset = high_water[st.path]
    rid, sent = getattr(self, '_inflight_chat_sources', (None, []))
    if ack.get('request_id') != rid:
        sent = []
    self._inflight_chat_sources = (None, [])
    for binding in ack.get('chat_bindings') or ():
        if not isinstance(binding, dict):
            continue
        if binding.get('status') != 'bound':
            log.error('chat checkpoint refused stream=%s reason=%s',
                      binding.get('stream_id'), binding.get('status'))
            continue
        stream_id = binding.get('stream_id', '')
        if stream_id in dropped_streams:
            continue
        for source, tail, token, replay in sent:
            name = stream_id.removeprefix(f'{self.config.host}:')
            if (self._tails.get(name) is not tail
                    or any(binding.get(k) != source.get(k) for k in chat_recovery.SOURCE_FIELDS)
                    or tail.provider_session_id != source.get('native_session_id')
                    or tail.provider != source.get('provider')
                    or tail.source_pane_pid != source.get('pane_pid')
                    or tail.binding.get('checkpoint_id') != token
                    or (token and binding.get('checkpoint_id') != token)
                    or not isinstance(binding.get('checkpoint_id'), str)
                    or chat_recovery.HEX32.fullmatch(binding['checkpoint_id']) is None
                    or source.get('start_offset') != replay
                    or (token and self._replay_offset(tail) != replay)):
                continue
            fence = self._usage_fences.get(stream_id) or {}
            if (fence.get('session_generation') != source.get('generation')
                    or fence.get('session_created_at') != source.get('session_created_at')):
                continue
            try:
                if self._source_file_identity_digest(tail.path) != source.get('file_digest'):
                    continue
            except OSError:
                continue
            tail.binding = {key: value for key, value in binding.items() if key != 'status'}
            birth = self._source_file_birth(tail.path)
            if birth is not None:
                tail.binding['file_identity'] = birth
            # A source binding remains useful proof even when independent
            # usage admission keeps delivery behind. Conservatively replay
            # from the lesser proven prefix; never outrun delivery.
            self._set_replay_offset(tail, min(source['next_offset'], tail.offset))
            break
    for result in ack.get('chat_recovery') or ():
        if (result.get('checkpoint_id') in refused_recovery_tokens
                or result.get('stream_id') in refused_recovery_streams):
            continue
        tail = self._recovering.get(result.get('checkpoint_id'))
        if (tail is not None and tail.recovery_range is not None
                and result.get('range_id') == tail.recovery_range_id
                and result.get('status') in {'pending', 'drained'}):
            through = result.get('through')
            if type(through) is int and tail.offset <= through <= tail.recovery_range['end']:
                tail.offset = through
                if result.get('status') == 'drained' and through == tail.recovery_range['end']:
                    tail.recovery_parent = {'range_id': tail.recovery_range_id,
                        'end': through, 'digest': tail.recovery_range['digest']}
                    tail.recovery_range, tail.recovery_range_id = None, ''
                    # Keep the original live-issued identity even when the
                    # source is closed. Later bytes get a new immutable range.
    self._save_chat_checkpoint()
    version = ack.get("version") if isinstance(ack.get("version"), dict) else {}
    if version.get("status") == "update_required":
        return str(version.get("target_sha") or "") or None
    return None
