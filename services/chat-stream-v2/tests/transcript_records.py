"""The transcript record a real provider writes for one fake-pane paste (S2 PR 2).

For tests whose subject is delivery (`real_transcript_proof`): the fake pane's
paste writes what Claude or Codex would, and the real reader proves it. An
idle seat echoes its user record through the store, as ingest appends it; a
busy Claude seat writes an `enqueue`, which ingest hands to the queue map.
"""

from __future__ import annotations

import uuid

from claude_jsonl_norm import strip_peer_delivery_envelope
from queue_map import QueueMap


def write_provider_records(comms, tmux, *, host: str, provider: str = "claude", queued: bool = False,
                           when=None) -> None:
    """Wrap `tmux.paste`; `when(text)` (default: always) says whether this paste submits."""
    paste = tmux.paste
    if queued and comms.queue_map is None:
        comms.queue_map = QueueMap()

    async def paste_and_record(name, text, *args, **kwargs):
        result = await paste(name, text, *args, **kwargs)
        if when is None or when(text):
            stream_id = f"{host}:{name}"
            if queued:
                comms.queue_map.add(stream_id, text)
            else:
                record = uuid.uuid4().hex  # each record is its own transcript line
                event = {"kind": "USER", "stream_id": stream_id, "provider": provider, "uuid": record,
                         "text": strip_peer_delivery_envelope(text), "timestamp": "2026-11-29T08:00:00Z"}
                await comms.store.append_session_event(stream_id, event, identity=f"echo-{record}", limit=500)
        return result

    tmux.paste = paste_and_record
