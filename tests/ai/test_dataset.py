"""The intake eval's dataset is what its generator makes, and its truth is consistent."""

import json
from pathlib import Path

from evals.datasets.intake import generate
from evals.datasets.intake.splits import HERE, SPLITS, cases, load_splits


def test_the_generator_reproduces_the_committed_documents_byte_for_byte(tmp_path: Path) -> None:
    generate.main(tmp_path)
    made = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*") if p.is_file())
    assert made, "the generator wrote nothing"
    for path in made:
        assert (tmp_path / path).read_bytes() == (HERE / path).read_bytes(), path


def test_every_document_has_a_split_and_its_truth_names_real_deals() -> None:
    deals = {d["deal_id"] for d in json.loads((HERE / "deals.json").read_text())["deals"]}
    assigned = load_splits()
    found = cases()
    assert {case.id for case in found} == set(assigned)
    assert set(assigned.values()) == set(SPLITS)
    for case in found:
        truth = case.truth
        assert case.file.is_file(), case.id
        assert truth["expect"] in ("matched", "new", "abstain"), case.id
        assert (truth["deal_id"] in deals) == (truth["expect"] == "matched"), case.id
        for name, value in truth["fields"].items():
            assert value["page"] >= 1, (case.id, name)
