"""Shared by the eval runners: bootstrap intervals and percentiles."""

import random
from collections.abc import Callable, Sequence
from typing import Any

RESAMPLES = 1_000


def bootstrap(
    scored: Sequence[Any], measure: Callable[[Sequence[Any]], dict[str, float | None]]
) -> dict[str, list[float | None]]:
    """95% intervals: the metric over cases drawn again with replacement, 1,000 times."""
    pick = random.Random(0)  # noqa: S311 - reproducible, not secret
    samples: dict[str, list[float]] = {}
    for _ in range(RESAMPLES):
        drawn = [pick.choice(scored) for _ in scored]
        for name, value in measure(drawn).items():
            if value is not None:
                samples.setdefault(name, []).append(value)
    intervals: dict[str, list[float | None]] = {}
    for name, values in samples.items():
        values.sort()
        intervals[name] = [values[int(0.025 * len(values))], values[int(0.975 * len(values)) - 1]]
    return intervals


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(fraction * len(ordered)))]
