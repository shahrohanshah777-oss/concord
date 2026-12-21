"""The ops incidents are consistent: every truth names runbook causes and explains the whole DLQ."""

import json
from pathlib import Path

import pytest

from concord.ai.ops.runbook import Runbook

ROOT = Path(__file__).resolve().parents[2]
DATASET = ROOT / "evals" / "datasets" / "ops"
RUNBOOK = Runbook.load(ROOT / "docs" / "runbook.md")
SPLITS: dict[str, str] = json.loads((DATASET / "splits.json").read_text(encoding="utf-8"))


def load(folder: str, name: str) -> dict[str, object]:
    found: dict[str, object] = json.loads((DATASET / folder / f"{name}.json").read_text("utf-8"))
    return found


def test_the_splits_are_the_same_size_and_cover_every_incident() -> None:
    counts = {split: list(SPLITS.values()).count(split) for split in ("train", "dev", "test")}
    assert len(set(counts.values())) == 1, counts
    files = {path.stem for path in (DATASET / "incidents").glob("*.json")}
    assert files == set(SPLITS) == {path.stem for path in (DATASET / "truth").glob("*.json")}


@pytest.mark.parametrize("name", sorted(SPLITS))
def test_the_truth_explains_every_open_dlq_entry(name: str) -> None:
    incident, truth = load("incidents", name), load("truth", name)
    snapshot = incident["snapshot"]
    assert isinstance(snapshot, dict) and isinstance(truth["causes"], list)
    open_entries = sorted(entry["entry"] for entry in snapshot["dlq_entries"])
    explained = sorted(entry for cause in truth["causes"] for entry in cause["entries"])
    assert explained == open_entries
    for cause in truth["causes"]:
        assert cause["cause"] in RUNBOOK.causes
        assert cause["action"] in ("replay", "discard", "needs_fix", "wait", "none")
    assert (truth["expect"] == "escalate") == (not truth["causes"])


def test_the_hand_chosen_combinations_name_faults_that_exist() -> None:
    from evals.datasets.ops.generate import FAULTS

    for file in ("multi_cause.json", "multi_cause.drafts.json"):
        recipes = json.loads((DATASET / file).read_text(encoding="utf-8"))["incidents"]
        for recipe in recipes:
            assert set(recipe["faults"]) <= set(FAULTS), recipe["id"]
            assert recipe["split"] in ("train", "dev", "test")
