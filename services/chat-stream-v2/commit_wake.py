"""Schedule one feature's passes from committed work, and wake proof waiters on commit."""

from asyncio import Event, get_running_loop, timeout_at
from contextvars import ContextVar
from functools import wraps
from math import inf


# A detached spawn may return admission before it finishes, or finish before
# its caller has built the reply. Neither side should wait on an observation.
pending_replies = ContextVar("pending_replies", default=())


def reply_scope(method):
    @wraps(method)
    async def answer(*args, **kwargs):
        done = get_running_loop().create_future()
        parents = tuple(reply for reply in pending_replies.get() if not reply.done())
        token = pending_replies.set((*parents, done))
        try:
            return await method(*args, **kwargs)
        finally:
            pending_replies.reset(token)
            done.set_result(None)
    return answer


class CommitWake:
    """Loop-local signal with one consumer and an initial boot pass."""

    def __init__(self, *, boot: bool = True) -> None:
        self._work = boot
        self._deadline = inf
        self._changed = Event()

    def wake(self) -> None:
        """Signal committed work without waiting for the pass."""
        self._work = True
        self._changed.set()

    def schedule_at(self, when: float) -> None:
        """Offer a deadline in the event loop's monotonic time."""
        if when < self._deadline:
            self._deadline = when
            self._changed.set()

    async def wait(self, idle_s: float) -> None:
        """Consume work and any due deadline before the consumer starts a pass."""
        clock = get_running_loop().time
        idle_at = clock() + idle_s
        while True:
            self._changed.clear()
            now = clock()
            due = self._deadline <= now
            if due:
                self._deadline = inf
            if self._work or due or idle_at <= now:
                self._work = False
                return
            try:
                async with timeout_at(min(idle_at, self._deadline)):
                    await self._changed.wait()
            except TimeoutError:
                continue


class ProofWake:
    """Per-stream commit signal for proof waiters (S2 PR 2).

    Raised right after an append commit returns, before projection; a signal
    only prompts a read, it never certifies proof. Subscribe before reading,
    then wait from the version seen, so a commit between the read and the wait
    is not lost. A stream with no subscriber holds no state.
    """

    def __init__(self) -> None:
        self._streams: dict[str, list] = {}  # stream -> [version, subscribers, Event]

    def subscribe(self, stream_id: str) -> int:
        slot = self._streams.setdefault(stream_id, [0, 0, Event()])
        slot[1] += 1
        return slot[0]

    def unsubscribe(self, stream_id: str) -> None:
        slot = self._streams.get(stream_id)
        if slot is not None:
            slot[1] -= 1
            if slot[1] <= 0:
                del self._streams[stream_id]

    def signal(self, stream_id: str) -> None:
        slot = self._streams.get(stream_id)
        if slot is not None:
            slot[0] += 1
            slot[2].set()

    async def wait(self, stream_id: str, seen: int, timeout_s: float) -> int:
        """Return the current version once it differs from `seen`, or at the timeout."""
        slot = self._streams.get(stream_id)
        if slot is None:
            return seen
        loop = get_running_loop()
        until = loop.time() + max(0.0, timeout_s)
        while slot[0] == seen:
            slot[2].clear()
            try:
                async with timeout_at(until):
                    await slot[2].wait()
            except TimeoutError:
                break
        return slot[0]
