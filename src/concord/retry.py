"""When to try again, and when to give up."""

import random
from dataclasses import dataclass
from datetime import UTC, datetime

from concord.adapters.base import CallError, NotSentError, PermanentError, RetryableError
from concord.models import Fields


@dataclass(frozen=True)
class RetryPolicy:
    base_seconds: float = 1
    longest_seconds: float = 300
    max_attempts: int = 8

    def delay(self, attempts: int) -> float:
        """Exponential backoff with full jitter, so failed calls don't all come back at once."""
        doublings = min(attempts - 1, 32)  # keeps the power from overflowing
        return random.uniform(0, min(self.longest_seconds, self.base_seconds * 2**doublings))  # noqa: S311

    def next_try(self, error: Exception, attempts: int) -> float | None:
        """Seconds to wait, or None to give up. `attempts` counts the one that just failed."""
        if isinstance(error, PermanentError):
            return None
        if isinstance(error, RetryableError):
            if not error.counts:
                return error.retry_after or self.delay(1)
            retry_after = error.retry_after
        else:
            retry_after = 0  # a bug or a database problem; give it the same chances
        if attempts >= self.max_attempts:
            return None
        return max(retry_after, self.delay(attempts))


def describe(error: Exception) -> str:
    return str(error) if isinstance(error, CallError) else f"{type(error).__name__}: {error}"


@dataclass(frozen=True)
class Failure:
    """What to record about a failed attempt at a job or a write."""

    attempts: int
    attempt_log: list[Fields]
    error: str
    retry_in: float | None  # None means: give up


def assess(
    error: Exception, attempts: int, attempt_log: list[Fields], retry: RetryPolicy
) -> Failure:
    counts = not isinstance(error, RetryableError) or error.counts
    attempts += counts
    message = describe(error)
    if not isinstance(error, NotSentError):
        entry = {
            "at": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "status": getattr(error, "status", None),
            "error": message,
        }
        attempt_log = [*attempt_log, entry]
    return Failure(attempts, attempt_log, message, retry.next_try(error, attempts))
