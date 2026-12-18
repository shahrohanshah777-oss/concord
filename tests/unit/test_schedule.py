from datetime import UTC, datetime, time, timedelta

import pytest

from concord.worker.maintenance import is_due

AT = time(3)
NIGHT = datetime(2027, 1, 10, 3, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("now", "last_run", "last_complete", "due"),
    [
        (NIGHT, None, None, True),  # never ran
        (NIGHT, NIGHT - timedelta(days=1), NIGHT - timedelta(days=1), True),
        (NIGHT - timedelta(minutes=1), NIGHT - timedelta(days=1), NIGHT - timedelta(days=1), False),
        (NIGHT + timedelta(hours=9), NIGHT, NIGHT, False),
        # We were down at three, so it happens when we are back.
        (NIGHT + timedelta(hours=9), NIGHT - timedelta(days=1), NIGHT - timedelta(days=1), True),
        # A failed run is repeated, but not at once.
        (NIGHT + timedelta(minutes=30), NIGHT, NIGHT - timedelta(days=1), False),
        (NIGHT + timedelta(minutes=60), NIGHT, NIGHT - timedelta(days=1), True),
        # Someone ran it by hand last evening. The nightly one still happens.
        (NIGHT, NIGHT - timedelta(hours=6), NIGHT - timedelta(hours=6), True),
    ],
)
def test_is_due(
    now: datetime, last_run: datetime | None, last_complete: datetime | None, due: bool
) -> None:
    assert is_due(now, AT, last_run, last_complete) is due
