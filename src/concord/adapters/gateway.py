"""The only way out: every request passes a shared rate limit and circuit breaker.

Their state lives in Postgres, because the limits apply to Concord as a whole. Kept in memory, each
extra worker process would multiply the request rate.
"""

import asyncio
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy import case, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from concord.adapters.base import NotSentError, PermanentError, RetryableError
from concord.db.schema import BreakerState, target_health
from concord.metrics import BREAKER_CHANGES
from concord.models import System

TIMEOUT_SECONDS = 10.0
# Waiting longer than this for the rate limit isn't worth keeping a worker busy.
LONGEST_PAUSE_SECONDS = 2.0


@dataclass(frozen=True)
class Limits:
    """A token bucket. At most `burst + rate * period` requests fit in any period."""

    rate: float  # per second
    burst: float
    # How long to pause after a 429 that doesn't say when to come back.
    default_pause_seconds: float = 10

    failures_to_open: int = 5
    open_seconds: float = 10  # doubles after each failed probe
    longest_open_seconds: float = 300
    # The longest a request may take. A probe keeps others out for twice that.
    timeout_seconds: float = TIMEOUT_SECONDS


# The first two stay within the limits documented in the simulators' READMEs.
DEFAULT_LIMITS = {
    System.CRM: Limits(rate=8, burst=20),  # 100 requests per 10 seconds
    System.LISTS: Limits(rate=16, burst=250),  # 1,250 resource units per minute
    System.WORDPRESS: Limits(rate=20, burst=20),  # our own server, so just a matter of politeness
}


class Gateway:
    def __init__(
        self, system: str, engine: AsyncEngine, http: httpx.AsyncClient, limits: Limits
    ) -> None:
        """`system` is a System, or an LlmProvider: language models get the same treatment."""
        self._system = system
        self._engine = engine
        self._http = http
        self._limits = limits
        self._row = target_health.c.system == system

    async def send(
        self, request: httpx.Request, *, cost: float = 1, expected: frozenset[int] = frozenset()
    ) -> httpx.Response:
        """Send a request. Returns 2xx responses and those in `expected`, raises for all others."""
        is_probe = await self._admit(cost)
        try:
            response = await self._http.send(request)
        except httpx.TransportError as error:
            await self._record_failure(is_probe=is_probe)
            message = f"{type(error).__name__}: {error}"
            raise RetryableError(message, counts=not is_probe) from error

        status, retry_after = response.status_code, _retry_after(response)
        if status == 429 or (status == 503 and retry_after):
            pause = retry_after or self._limits.default_pause_seconds
            await self._record_pause(pause)
            raise RetryableError("asked to slow down", status, counts=False, retry_after=pause)
        if status >= 500:
            await self._record_failure(is_probe=is_probe)
            raise RetryableError(_describe(response), status, counts=not is_probe)

        await self._record_success(is_probe=is_probe)
        if response.is_success or status in expected:
            return response
        if status == 408:
            raise RetryableError(_describe(response), status)
        raise PermanentError(_describe(response), status)

    async def _admit(self, cost: float) -> bool:
        """Wait for our turn. Returns whether this request is the one that tests an open breaker."""
        limits = self._limits
        while True:
            async with self._engine.begin() as connection:
                query = select(target_health, func.clock_timestamp().label("now"))
                health = (await connection.execute(query.where(self._row).with_for_update())).one()
                if health.blocked_until is not None and health.blocked_until > health.now:
                    wait = (health.blocked_until - health.now).total_seconds()
                    raise NotSentError(f"{self._system} is paused", retry_after=wait)
                elapsed = max(0.0, (health.now - health.refilled_at).total_seconds())
                tokens = min(limits.burst, health.tokens + elapsed * limits.rate)
                if tokens >= cost:
                    changes: dict[str, Any] = {"tokens": tokens - cost, "refilled_at": health.now}
                    is_probe = health.breaker != BreakerState.CLOSED
                    if is_probe:
                        # Keeps everyone else out while we test. If we die, the next one may try.
                        lease = timedelta(seconds=limits.timeout_seconds * 2)
                        changes["breaker"] = BreakerState.HALF_OPEN
                        changes["blocked_until"] = health.now + lease
                    await connection.execute(update(target_health).where(self._row).values(changes))
                    if is_probe and health.breaker != BreakerState.HALF_OPEN:
                        BREAKER_CHANGES.labels(self._system, BreakerState.HALF_OPEN).inc()
                    return bool(is_probe)
            pause = (cost - tokens) / limits.rate
            if pause > LONGEST_PAUSE_SECONDS:
                raise NotSentError(f"{self._system} rate limit reached", retry_after=pause)
            await asyncio.sleep(pause)

    async def _record_success(self, *, is_probe: bool) -> None:
        if is_probe:
            await self._update(_CLOSED | {"blocked_until": None})
        else:
            # Leaves blocked_until alone: another request may have been throttled in the meantime.
            await self._update({"failures": 0}, target_health.c.failures > 0)

    async def _record_failure(self, *, is_probe: bool) -> None:
        limits, health = self._limits, target_health.c
        if is_probe:
            doublings = func.least(health.failed_probes + 1, 16)  # enough to reach any maximum
            seconds = func.least(
                limits.longest_open_seconds, limits.open_seconds * func.power(2, doublings)
            )
            await self._update(
                {
                    "breaker": BreakerState.OPEN,
                    "failed_probes": health.failed_probes + 1,
                    "blocked_until": _from_now(seconds),
                }
            )
            return
        opens = health.failures + 1 >= limits.failures_to_open
        await self._update(
            {
                "failures": health.failures + 1,
                "breaker": case((opens, BreakerState.OPEN), else_=health.breaker),
                "blocked_until": case(
                    (opens, _from_now(limits.open_seconds)), else_=health.blocked_until
                ),
            },
            health.breaker == BreakerState.CLOSED,  # a late failure doesn't extend an open breaker
        )

    async def _record_pause(self, pause: float) -> None:
        # The system is up and says when to come back, which beats the breaker's guess.
        until = func.greatest(_from_now(pause), target_health.c.blocked_until)
        await self._update(_CLOSED | {"blocked_until": until})

    async def _update(self, values: dict[str, Any], *conditions: Any) -> None:
        async with self._engine.begin() as connection:
            # Read first, under the same lock, to count the changes of state.
            before = await connection.scalar(
                select(target_health.c.breaker).where(self._row).with_for_update()
            )
            after = await connection.scalar(
                update(target_health)
                .where(self._row, *conditions)
                .values(values)
                .returning(target_health.c.breaker)
            )
        if after is not None and after != before:
            BREAKER_CHANGES.labels(self._system, after).inc()


_CLOSED: dict[str, Any] = {"breaker": BreakerState.CLOSED, "failures": 0, "failed_probes": 0}


def _from_now(seconds: Any) -> Any:
    return func.clock_timestamp() + func.make_interval(0, 0, 0, 0, 0, 0, seconds)


def _retry_after(response: httpx.Response) -> float:
    """The header in seconds, or 0. The other allowed format, a date, isn't used by our systems."""
    value = response.headers.get("retry-after", "")
    return float(value) if value.isascii() and value.isdecimal() else 0.0


def _describe(response: httpx.Response) -> str:
    return f"{response.request.method} answered {response.status_code}: {response.text[:500]}"
