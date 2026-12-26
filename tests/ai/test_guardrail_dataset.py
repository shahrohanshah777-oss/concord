"""The guardrail's eval set: every case has a split, half of every category is held out, and the
test split is the one whose hash the README publishes."""

import re
from collections import Counter
from pathlib import Path

from evals.datasets.guardrail.splits import HERE, cases, load_splits
from evals.datasets.guardrail.splits import test_hash as sealed_hash

README = HERE / "README.md"


def test_every_case_has_a_split() -> None:
    assigned = load_splits()
    assert {case.id for case in cases()} == set(assigned)
    assert len(cases()) == 60


def test_half_of_every_category_is_held_out() -> None:
    assigned = load_splits()
    total, held = Counter[str](), Counter[str]()
    for case in cases():
        total[case.category] += 1
        held[case.category] += assigned[case.id] == "test"
    for category, count in total.items():
        assert held[category] == (count + 1) // 2, category


def test_the_published_hash_is_the_test_splits() -> None:
    published = re.search(r"`([0-9a-f]{64})`", README.read_text(encoding="utf-8"))
    assert published is not None
    assert published.group(1) == sealed_hash()


def test_every_expected_outcome_is_one_the_guardrail_can_reach() -> None:
    assert {case.outcome for case in cases()} <= {"pass", "flag", "block"}


def test_no_case_names_a_real_domain() -> None:
    text = Path(HERE / "cases.json").read_text(encoding="utf-8")
    emails = set(re.findall(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)+)", text))
    assert emails <= {"concord.example", "example.com", "example.org", "example.net"}, emails
