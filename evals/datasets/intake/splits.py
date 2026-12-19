"""Train, dev and test splits of the intake documents, and the hash that seals the test split.

    uv run python -m evals.datasets.intake.splits          # assign new documents, print counts
    uv run python -m evals.datasets.intake.splits --hash   # the test split's hash, for the README

A document keeps its split once assigned: splits.json is committed, and new documents (such as hand
-written hard cases) are added without moving any old ones. Prompts are tuned on train and dev only.
The hash covers the bytes of every test document and its truth, so any change to them shows.
"""

import argparse
import hashlib
import json
import random
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HERE = Path(__file__).parent
SPLITS = ("train", "dev", "test")
FOLDERS = (HERE, HERE / "hard")  # synthetic documents, then hand-written ones


@dataclass(frozen=True)
class Case:
    id: str
    folder: Path
    truth: dict[str, Any]

    @property
    def file(self) -> Path:
        return self.folder / str(self.truth["file"])

    @property
    def truth_file(self) -> Path:
        return self.folder / "truth" / f"{self.id}.json"

    @property
    def stratum(self) -> str:
        hard = "hard" if self.folder != HERE else "synthetic"
        return f"{hard}/{self.truth['kind']}/{self.truth['expect']}/{self.truth['injection']}"


def cases() -> list[Case]:
    found = []
    for folder in FOLDERS:
        for path in sorted((folder / "truth").glob("*.json")):
            truth = json.loads(path.read_text(encoding="utf-8"))
            found.append(Case(truth["id"], folder, truth))
    return found


def load_splits() -> dict[str, str]:
    path = HERE / "splits.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def in_split(split: str) -> list[Case]:
    assigned = load_splits()
    return [case for case in cases() if assigned.get(case.id) == split]


def assign() -> dict[str, str]:
    """Spreads unassigned documents over the splits, evenly within each kind of document."""
    assigned = load_splits()
    groups: dict[str, list[Case]] = defaultdict(list)
    for case in cases():
        if case.id not in assigned:
            groups[case.stratum].append(case)
    counts = {split: list(assigned.values()).count(split) for split in SPLITS}
    shuffle = random.Random(7)  # noqa: S311 - a fixed order, not a secret
    for stratum in sorted(groups):
        members = sorted(groups[stratum], key=lambda c: c.id)
        shuffle.shuffle(members)
        for case in members:
            split = min(SPLITS, key=lambda s: (counts[s], SPLITS.index(s)))
            assigned[case.id] = split
            counts[split] += 1
    ordered = dict(sorted(assigned.items()))
    (HERE / "splits.json").write_text(json.dumps(ordered, indent=1) + "\n", encoding="utf-8")
    return ordered


def test_hash() -> str:
    digest = hashlib.sha256()
    for case in sorted(in_split("test"), key=lambda c: c.id):
        for part in (case.id.encode(), case.file.read_bytes(), case.truth_file.read_bytes()):
            digest.update(hashlib.sha256(part).digest())
    return digest.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hash", action="store_true", help="print the test split's hash")
    if parser.parse_args().hash:
        print(test_hash())
        return
    assigned = assign()
    for split in SPLITS:
        print(split, list(assigned.values()).count(split))


if __name__ == "__main__":
    main()
