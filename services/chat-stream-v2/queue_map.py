"""Claude `enqueue` records as in-memory submission proof (S2 PR 2 (a)).

Ingest hands each consumed `queue-operation` `enqueue` here; nothing is stored
as an event. An entry proves one send: keyed by the `[send:]`/`[tell:]` marker
of each delivery header it carries (a merged enqueue carries several), or, with
no header, by the normalized-text digest. An entry counts for a send only if
its per-stream ingest counter is above the snapshot that send took just before
its paste, and each key is consumed once, oldest first.
"""

from __future__ import annotations

import re
import time
from collections import Counter, deque
from typing import Callable

from provider_wrappers import normalize_provider_user_text
from submission_events import provider_text_digest


MAX_ENTRIES = 256
MAX_AGE_S = 600.0
# Only a delivery header at a line start names a send; a marker quoted inside a
# body does not.
_HEADER_RE = re.compile(r"^\[from [^\]\n]+\] \[(send|tell):([^\]\s]+)\]", re.MULTILINE)


def header_markers(text: str) -> list[str]:
    return [f"{kind}:{ident}" for kind, ident in _HEADER_RE.findall(text)]


def _digest(text: str) -> str:
    content, _wrapper = normalize_provider_user_text(text, provider="claude", authenticated=True)
    return provider_text_digest(content.strip())


class _Entry:
    __slots__ = ("seq", "markers", "digest", "at", "live", "used")

    def __init__(self, seq: int, markers: list[str], digest: str, at: float, live: bool) -> None:
        self.seq, self.markers, self.digest, self.at, self.live = seq, markers, digest, at, live
        self.used: set[str] = set()


class QueueMap:
    """Bounded per-stream map; loop-local, so a check and a release with no
    await between them cannot interleave with `add`."""

    def __init__(self, *, on_unclaimed: Callable[[str, str], None] | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.on_unclaimed = on_unclaimed
        self._clock = clock
        self._seq: dict[str, int] = {}
        self._entries: dict[str, deque[_Entry]] = {}
        self._watched: dict[str, Counter] = {}

    def snapshot(self, stream_id: str) -> int:
        return self._seq.get(stream_id, 0)

    def add(self, stream_id: str, content: str, *, live: bool = True) -> None:
        seq = self._seq[stream_id] = self._seq.get(stream_id, 0) + 1
        now = self._clock()
        entries = self._entries.setdefault(stream_id, deque(maxlen=MAX_ENTRIES))
        while entries and now - entries[0].at > MAX_AGE_S:
            entries.popleft()
        markers = header_markers(content)
        digest = "" if markers else _digest(content)
        entries.append(_Entry(seq, markers, digest, now, live))
        if not live or self.on_unclaimed is None:
            return
        # A send's enqueue that lands after its waiter returned promotes its
        # pending receipt in the background, by the request id in its header.
        # A no-header (operator or desktop) enqueue promotes nothing; that
        # receipt waits for its echo.
        watched = self._watched.get(stream_id) or Counter()
        for marker in markers:
            if marker.startswith("send:") and not watched[marker]:
                self.on_unclaimed(stream_id, marker[len("send:"):])

    def _key(self, wire: str) -> str:
        markers = header_markers(wire)
        return markers[0] if markers else _digest(wire)

    def claim(self, stream_id: str, wire: str, snapshot: int) -> bool:
        key = self._key(wire)
        for entry in self._entries.get(stream_id, ()):
            # A replayed (historical) entry proves no send.
            if entry.seq <= snapshot or not entry.live or key in entry.used:
                continue
            if key in entry.markers or (not entry.markers and entry.digest == key):
                entry.used.add(key)
                return True
        return False

    def watch(self, stream_id: str, wire: str) -> None:
        self._watched.setdefault(stream_id, Counter())[self._key(wire)] += 1

    def unwatch(self, stream_id: str, wire: str) -> None:
        watched = self._watched.get(stream_id)
        if watched is None:
            return
        key = self._key(wire)
        watched[key] -= 1
        if watched[key] <= 0:
            del watched[key]
        if not watched:
            del self._watched[stream_id]

    def forget(self, stream_id: str) -> None:
        """A closed or rotated stream's entries never prove a later send."""
        self._entries.pop(stream_id, None)
        # Its counter goes too, unless a waiter still holds a snapshot of it.
        if stream_id not in self._watched:
            self._seq.pop(stream_id, None)
