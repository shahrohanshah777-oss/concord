"""The rate limit that applies even when no fault is switched on."""

import time
from collections import deque


class RollingLimit:
    """Allows `units` of work in any period of `seconds`."""

    def __init__(self, units: int, seconds: float) -> None:
        self.units = units
        self.seconds = seconds
        self._spent: deque[tuple[float, int]] = deque()

    def remaining(self) -> int:
        oldest = time.monotonic() - self.seconds
        while self._spent and self._spent[0][0] <= oldest:
            self._spent.popleft()
        return self.units - sum(cost for _, cost in self._spent)

    def take(self, cost: int = 1) -> float:
        """Spend `cost` units and return 0, or return the seconds to wait if they aren't free."""
        missing = cost - self.remaining()
        if missing <= 0:
            self._spent.append((time.monotonic(), cost))
            return 0.0
        for spent_at, freed in self._spent:
            missing -= freed
            if missing <= 0:
                return max(0.001, spent_at + self.seconds - time.monotonic())
        raise ValueError(f"a request of cost {cost} can never fit in a limit of {self.units}")

    def clear(self) -> None:
        self._spent.clear()
