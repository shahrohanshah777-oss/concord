import pytest

from concord.adapters.base import NotSentError, PermanentError, RetryableError
from concord.retry import RetryPolicy, assess

POLICY = RetryPolicy(base_seconds=1, longest_seconds=300, max_attempts=8)


def longest_delay(attempts: int) -> float:
    return max(POLICY.delay(attempts) for _ in range(2000))


@pytest.mark.parametrize(("attempts", "limit"), [(1, 1), (2, 2), (5, 16), (9, 256), (10, 300)])
def test_delays_double_up_to_the_maximum(attempts: int, limit: float) -> None:
    assert limit * 0.9 < longest_delay(attempts) <= limit


def test_delays_are_spread_over_the_whole_range() -> None:
    delays = [POLICY.delay(5) for _ in range(2000)]

    assert min(delays) < 1
    assert 7 < sum(delays) / len(delays) < 9  # the middle of 0 to 16


def test_a_very_high_attempt_number_does_not_overflow() -> None:
    assert POLICY.delay(100_000) <= 300


def test_a_permanent_error_is_not_retried() -> None:
    assert POLICY.next_try(PermanentError("no", 422), attempts=1) is None


@pytest.mark.parametrize("error", [RetryableError("down", 500), TimeoutError(), ValueError("bug")])
def test_other_errors_are_retried_until_the_attempts_run_out(error: Exception) -> None:
    assert POLICY.next_try(error, attempts=7) is not None
    assert POLICY.next_try(error, attempts=8) is None


def test_retry_after_is_the_shortest_wait() -> None:
    error = RetryableError("later", 503, retry_after=1000)

    assert POLICY.next_try(error, attempts=1) == 1000


def test_waiting_for_a_paused_system_never_runs_out_of_attempts() -> None:
    failure = assess(NotSentError("paused", retry_after=5), 8, [], POLICY)

    assert (failure.attempts, failure.retry_in) == (8, 5)
    assert failure.attempt_log == []  # nothing was sent, so there is nothing to report


def test_a_failure_is_recorded_with_its_status() -> None:
    failure = assess(RetryableError("broken", 502), 1, [{"earlier": True}], POLICY)

    assert failure.attempts == 2
    assert failure.attempt_log[0] == {"earlier": True}
    assert (failure.attempt_log[1]["status"], failure.attempt_log[1]["error"]) == (502, "broken")


def test_an_unexpected_error_is_recorded_with_its_type() -> None:
    assert assess(KeyError("x"), 0, [], POLICY).error == "KeyError: 'x'"
