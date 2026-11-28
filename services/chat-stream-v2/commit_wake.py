"""Schedule one feature's passes from committed work and recovery deadlines."""

from asyncio import Event, get_running_loop, timeout_at
from math import inf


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
