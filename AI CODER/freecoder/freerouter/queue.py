"""Priority admission control.

The SaaS design used Redis + BullMQ worker pools to give paying users priority.
Single-user, the same idea reduces to: interactive work must never wait behind a
background automation job. A counting semaphore with a priority-ordered waiter
queue does that in ~40 lines and no broker process.

Concurrency defaults to 2 to match this machine's 2 cores - more in-flight
requests would just thrash.
"""
from __future__ import annotations

import heapq
import itertools
import threading

INTERACTIVE = 0
BACKGROUND = 10


class PrioritySemaphore:
    def __init__(self, slots: int = 2):
        self._slots = slots
        self._free = slots
        self._cv = threading.Condition()
        self._waiters = []               # heap of (priority, seq)
        self._seq = itertools.count()

    def acquire(self, priority: int = INTERACTIVE, timeout: float | None = None) -> bool:
        with self._cv:
            # Keep a reference to the exact tuple pushed: heappush does NOT leave
            # it at index -1, so re-reading the list to find "mine" is wrong.
            mine = (priority, next(self._seq))
            heapq.heappush(self._waiters, mine)

            def ready():
                # Free slot AND nobody higher-priority is ahead of me.
                return self._free > 0 and self._waiters and self._waiters[0] == mine

            if not self._cv.wait_for(ready, timeout=timeout):
                try:
                    self._waiters.remove(mine)
                    heapq.heapify(self._waiters)
                except ValueError:
                    pass
                return False
            heapq.heappop(self._waiters)
            self._free -= 1
            return True

    def release(self) -> None:
        with self._cv:
            self._free = min(self._slots, self._free + 1)
            self._cv.notify_all()

    @property
    def in_flight(self) -> int:
        return self._slots - self._free

    @property
    def queued(self) -> int:
        return len(self._waiters)


class Slot:
    """Context manager: `with Slot(sem, INTERACTIVE): ...`"""
    def __init__(self, sem: PrioritySemaphore, priority: int = INTERACTIVE, timeout=None):
        self.sem, self.priority, self.timeout, self.got = sem, priority, timeout, False

    def __enter__(self):
        self.got = self.sem.acquire(self.priority, self.timeout)
        if not self.got:
            raise TimeoutError("timed out waiting for a slot")
        return self

    def __exit__(self, *exc):
        if self.got:
            self.sem.release()
        return False
