"""Clock abstraction so the same session engine runs in real time against a
live frontend and in virtual time inside the simulator."""

from __future__ import annotations

import asyncio
import heapq
import time
from typing import Protocol


class Clock(Protocol):
    def now_ms(self) -> int: ...

    async def sleep(self, ms: int) -> None: ...


class RealClock:
    def __init__(self) -> None:
        self._t0 = time.monotonic()

    def now_ms(self) -> int:
        return int((time.monotonic() - self._t0) * 1000)

    async def sleep(self, ms: int) -> None:
        await asyncio.sleep(max(ms, 0) / 1000)


class VirtualClock:
    """Deterministic clock. ``advance_to`` releases sleepers whose deadline passed.

    The simulator owns the timeline: it advances the clock to the next
    scheduled event, so a 90-second scenario runs in milliseconds and
    timing policies (hold-progress, quiet-window delivery) stay testable.
    """

    def __init__(self) -> None:
        self._now = 0
        self._sleepers: list[tuple[int, int, asyncio.Future]] = []
        self._seq = 0

    def now_ms(self) -> int:
        return self._now

    async def sleep(self, ms: int) -> None:
        if ms <= 0:
            await asyncio.sleep(0)
            return
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._seq += 1
        heapq.heappush(self._sleepers, (self._now + ms, self._seq, fut))
        await fut

    def next_deadline(self) -> int | None:
        return self._sleepers[0][0] if self._sleepers else None

    async def advance_to(self, t_ms: int) -> None:
        """Move time forward, waking sleepers in deadline order and yielding so
        that woken coroutines run before time moves further."""
        t_ms = max(t_ms, self._now)
        while self._sleepers and self._sleepers[0][0] <= t_ms:
            deadline, _, fut = heapq.heappop(self._sleepers)
            self._now = deadline
            if not fut.done():
                fut.set_result(None)
            # let the woken coroutine (and anything it spawns) settle
            for _ in range(8):
                await asyncio.sleep(0)
        self._now = t_ms
        for _ in range(8):
            await asyncio.sleep(0)

    async def drain(self, max_ms: int) -> None:
        """Run the virtual timeline until no sleeper remains or ``max_ms``."""
        while True:
            nxt = self.next_deadline()
            if nxt is None or nxt > max_ms:
                await self.advance_to(min(max_ms, max(self._now, nxt or self._now)))
                return
            await self.advance_to(nxt)
