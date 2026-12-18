import pytest

from concord.reconcile.judge import is_believable


@pytest.mark.parametrize(
    ("missing", "known", "believable"),
    [
        (0, 0, True),
        (1, 1, True),
        (3, 3, True),
        (4, 4, False),
        (4, 39, False),
        (4, 40, True),
        (100, 1000, True),
        (101, 1000, False),
        (1000, 1000, False),
    ],
)
def test_many_missing_records_are_suspicious(missing: int, known: int, believable: bool) -> None:
    assert is_believable(missing, known=known) is believable
