"""Delivers webhooks the way real senders do: batched, at least once and in no certain order."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine

from simulators.shared.faults import FaultInjector, Faults

# Events created this close together travel in one request.
BATCH_WINDOW_SECONDS = 0.02


class Courier[E, F: Faults]:
    """`send` gets a batch and the attempt number, and returns whether the receiver accepted it."""

    def __init__(
        self,
        send: Callable[[list[E], int], Awaitable[bool]],
        faults: FaultInjector[F],
        *,
        batch_size: int,
        max_retries: int,
        retry_base_seconds: float,
    ) -> None:
        self._send = send
        self._faults = faults
        self._batch_size = batch_size
        self._max_retries = max_retries
        self._retry_base_seconds = retry_base_seconds
        self._buffer: list[E] = []
        self._tasks: set[asyncio.Task[None]] = set()
        self.dropped = 0
        self.given_up = 0

    @property
    def pending(self) -> int:
        """0 once every event was accepted, dropped or given up on."""
        return len(self._tasks)

    def publish(self, event: E) -> None:
        faults = self._faults
        if faults.happens(faults.active.drop_webhooks_rate):
            self.dropped += 1
            return
        for _ in range(faults.active.duplicate_webhooks):
            delay = faults.random.uniform(0, faults.active.delay_webhooks_seconds)
            self._start(self._collect(event, delay))

    def clear(self) -> None:
        for task in self._tasks:
            task.cancel()
        self._buffer.clear()
        self.dropped = self.given_up = 0

    def _start(self, work: Coroutine[None, None, None]) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _collect(self, event: E, delay: float) -> None:
        if delay:
            await asyncio.sleep(delay)
        self._buffer.append(event)
        if len(self._buffer) > 1:
            return  # the first event in the buffer sends it for everyone
        reorder_window = self._faults.active.reorder_window_seconds
        await asyncio.sleep(max(BATCH_WINDOW_SECONDS, reorder_window))
        events, self._buffer = self._buffer, []
        if reorder_window and self._faults.active.newest_first:
            events.reverse()
        elif reorder_window:
            self._faults.random.shuffle(events)
        for start in range(0, len(events), self._batch_size):
            self._start(self._deliver(events[start : start + self._batch_size]))

    async def _deliver(self, batch: list[E]) -> None:
        for attempt in range(self._max_retries + 1):
            if await self._send(batch, attempt):
                return
            if attempt < self._max_retries:
                backoff = self._retry_base_seconds * 2**attempt
                await asyncio.sleep(backoff * self._faults.random.uniform(0.5, 1))
        self.given_up += len(batch)
