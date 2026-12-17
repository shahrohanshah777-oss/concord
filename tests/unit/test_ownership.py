from pathlib import Path

from concord.models import PropertyDeal, System
from concord.ownership import OWNERSHIP, fields_owned_by, fields_written_to, markdown_table


def test_every_field_has_a_rule() -> None:
    assert OWNERSHIP.keys() == (PropertyDeal.model_fields.keys() - {"deal_id"}) | {"published"}


def test_every_field_has_one_source_and_never_flows_back_to_it() -> None:
    for name, rule in OWNERSHIP.items():
        assert (rule.owner is None) != (rule.derived_from is None), name
        assert rule.owner not in rule.flows_to, name


def test_private_fields_are_never_written_to_wordpress() -> None:
    # Spelled out here on purpose: an edit to the table must not be able to relax this test.
    private = {"internal_notes", "dd_status", "inspection_date", "owner_email"}

    assert not private & fields_written_to(System.WORDPRESS)


def test_no_system_is_sent_a_field_it_owns() -> None:
    for system in System:
        assert not fields_owned_by(system) & fields_written_to(system)


def test_the_readme_shows_the_current_table() -> None:
    readme = Path(__file__).parents[2] / "README.md"

    assert markdown_table() in readme.read_text(encoding="utf-8")
