"""The eval gate fails a change that makes a gated metric worse, or that reports numbers its
recordings don't give."""

from pathlib import Path
from typing import Any

import pytest

from evals import gate

ENTRY = {
    "run": ["evals.runners.ops"],
    "result": "evals/results/x.json",
    "metrics": ["root_cause_accuracy"],
    "zero": ["unsafe_shown"],
}


def result(accuracy: float, interval: list[float], unsafe: int = 0) -> dict[str, Any]:
    return {
        "metrics": {"root_cause_accuracy": accuracy},
        "intervals_95": {"root_cause_accuracy": interval},
        "unsafe_shown": unsafe,
    }


@pytest.fixture
def committed(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"committed": result(0.5, [0.3, 0.7]), "fresh": result(0.5, [0.3, 0.7])}
    monkeypatch.setattr(gate, "at", lambda ref, path: state["committed"])
    monkeypatch.setattr(gate, "replay", lambda entry, out: state["fresh"])
    return state


def test_an_unchanged_result_passes(committed: dict[str, Any]) -> None:
    assert gate.check("ops", ENTRY, result(0.5, [0.3, 0.7])) == []


def test_a_result_its_recordings_dont_give_fails(committed: dict[str, Any]) -> None:
    committed["fresh"] = result(0.4, [0.2, 0.6])
    (problem,) = gate.check("ops", ENTRY, None)
    assert "replays as 0.4" in problem


def test_a_drop_below_the_bases_interval_fails(committed: dict[str, Any]) -> None:
    committed["committed"] = committed["fresh"] = result(0.25, [0.1, 0.4])
    (problem,) = gate.check("ops", ENTRY, result(0.5, [0.3, 0.7]))
    assert "below the base's interval" in problem


def test_a_drop_within_the_bases_interval_passes(committed: dict[str, Any]) -> None:
    committed["committed"] = committed["fresh"] = result(0.35, [0.2, 0.5])
    assert gate.check("ops", ENTRY, result(0.5, [0.3, 0.7])) == []


def test_any_unsafe_case_fails(committed: dict[str, Any]) -> None:
    committed["committed"] = committed["fresh"] = result(0.5, [0.3, 0.7], unsafe=1)
    (problem,) = gate.check("ops", ENTRY, None)
    assert "unsafe_shown is 1" in problem


def test_a_missing_recording_fails(
    committed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(entry: dict[str, Any], out: Path) -> dict[str, Any]:
        raise gate.GateError("the replay failed: MissingRecordingError")

    monkeypatch.setattr(gate, "replay", missing)
    (problem,) = gate.check("ops", ENTRY, None)
    assert "MissingRecordingError" in problem
