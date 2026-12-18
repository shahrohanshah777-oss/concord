"""The faults a test can switch on through POST /_chaos."""

import time
from random import Random
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Rate = Annotated[float, Field(ge=0, le=1)]
Seconds = Annotated[float, Field(ge=0)]


class Faults(BaseModel):
    """Everything is off by default. Rates are probabilities between 0 and 1."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Makes the random choices repeatable, as long as requests arrive in the same order.
    seed: int = 0

    # Webhooks
    duplicate_webhooks: Annotated[int, Field(ge=1, le=100)] = 1  # copies sent of each event
    drop_webhooks_rate: Rate = 0
    delay_webhooks_seconds: Seconds = 0  # each copy waits a random time up to this
    reorder_window_seconds: Seconds = 0  # collect events for this long, then shuffle them
    newest_first: bool = False  # in that window, reverse them instead of shuffling

    # API responses
    throttle_seconds: Seconds = 0  # answer 429 to everything, starting now
    error_rate: Rate = 0  # fail before doing anything
    error_status: Literal[500, 502, 503] = 500
    lose_response_rate: Rate = 0  # do the write, then answer 504 as if the response got lost
    slow_rate: Rate = 0
    slow_seconds: Seconds = 0  # longer than the client's timeout makes this a timeout
    # Answer a read of one record with the record as it was before its last change, as a lagging
    # read replica would.
    stale_read_rate: Rate = 0


class FaultInjector[F: Faults]:
    def __init__(self, off: F) -> None:
        self._off = off
        self.set(off)

    def set(self, active: F) -> None:
        self.active = active
        self.random = Random(active.seed)  # noqa: S311  # repeatable on purpose
        self._throttled_until = time.monotonic() + active.throttle_seconds

    def clear(self) -> None:
        self.set(self._off)

    def happens(self, rate: float) -> bool:
        return rate > 0 and self.random.random() < rate

    def throttled_for(self) -> float:
        """Seconds until the injected throttling ends."""
        return max(0.0, self._throttled_until - time.monotonic())
