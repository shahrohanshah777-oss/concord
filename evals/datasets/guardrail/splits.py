"""The listing guardrail's cases, their splits, and the hash that seals the test split.

    uv run python -m evals.datasets.guardrail.splits          # assign new cases, print counts
    uv run python -m evals.datasets.guardrail.splits --hash   # the test split's hash

Rohan's approved cases are in cases.json; drafts.json holds drafts that don't count yet. Half of the
cases are held out as the test split, evenly within each category, as CLAUDE.md asks. A case keeps
its split once assigned: splits.json is committed. The rules and prompt are tuned on train and dev.
"""

import argparse
import hashlib
import json
import random
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from concord.ai.guardrail.rules import Facts

HERE = Path(__file__).parent
CASES = HERE / "cases.json"
DRAFTS = HERE / "drafts.json"
SPLITS = ("train", "dev", "test")
# Of every four cases in a category: two for test, one each for train and dev.
PATTERN = ("test", "train", "test", "dev")


@dataclass(frozen=True)
class Case:
    raw: dict[str, Any]

    @property
    def id(self) -> str:
        return str(self.raw["id"])

    @property
    def category(self) -> str:
        return str(self.raw["category"])

    @property
    def outcome(self) -> str:
        return str(self.raw["expect"]["outcome"])

    def facts(self) -> Facts:
        private = self.raw["private"]
        inspection = private.get("inspection_date")
        return Facts(
            description=self.raw["description"],
            internal_notes=private.get("internal_notes") or "",
            owner_email=private.get("owner_email"),
            inspection_date=date.fromisoformat(inspection) if inspection else None,
            dd_status=private.get("dd_status") or "NotStarted",
            asking_price=self.raw["public"].get("asking_price"),
        )


def cases(path: Path = CASES) -> list[Case]:
    if not path.exists():
        return []
    return [Case(raw) for raw in json.loads(path.read_text(encoding="utf-8"))["cases"]]


def load_splits() -> dict[str, str]:
    path = HERE / "splits.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def in_split(split: str) -> list[Case]:
    assigned = load_splits()
    return [case for case in cases() if assigned.get(case.id) == split]


def assign() -> dict[str, str]:
    assigned = load_splits()
    groups: dict[str, list[Case]] = defaultdict(list)
    for case in cases():
        if case.id not in assigned:
            groups[case.category].append(case)
    shuffle = random.Random(11)  # noqa: S311 - a fixed order, not a secret
    for category in sorted(groups):
        members = sorted(groups[category], key=lambda c: c.id)
        shuffle.shuffle(members)
        already = sum(1 for c in cases() if c.category == category and c.id in assigned)
        for n, case in enumerate(members, already):
            assigned[case.id] = PATTERN[n % len(PATTERN)]
    ordered = dict(sorted(assigned.items()))
    (HERE / "splits.json").write_text(json.dumps(ordered, indent=1) + "\n", encoding="utf-8")
    return ordered


def test_hash() -> str:
    """Of every test case as stored, in id order."""
    digest = hashlib.sha256()
    for case in sorted(in_split("test"), key=lambda c: c.id):
        digest.update(json.dumps(case.raw, sort_keys=True, ensure_ascii=False).encode())
    return digest.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--hash", action="store_true", help="print the test split's hash")
    args = parser.parse_args()
    if args.hash:
        print(test_hash())
        return
    assigned = assign()
    for split in SPLITS:
        print(f"{split:5} {list(assigned.values()).count(split)}")


if __name__ == "__main__":
    main()
