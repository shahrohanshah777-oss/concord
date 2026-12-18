import os
import subprocess
import sys
from decimal import Decimal
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from concord.adapters.base import to_cents, to_dollars, to_uuid
from concord.adapters.gateway import DEFAULT_LIMITS, _retry_after
from concord.adapters.wordpress import sign_request
from concord.models import System


@pytest.mark.parametrize(
    ("amount", "cents"),
    [
        ("450000", 45_000_000),
        ("450000.50", 45_000_050),
        (450000.1, 45_000_010),  # a float that binary can't represent exactly
        (0.29, 29),
        ("", None),
        (None, None),
        ("12.345", "12.345"),  # can't be whole cents: passed on for validation to refuse
        ("lots", "lots"),
        ("NaN", "NaN"),
        ("Infinity", "Infinity"),
    ],
)
def test_dollars_become_whole_cents(amount: Any, cents: Any) -> None:
    assert to_cents(amount) == cents


def test_every_price_survives_the_trip_through_a_float() -> None:
    for cents in (1, 29, 45_000_010, 99_999_999_999):
        dollars = to_dollars(cents)
        assert dollars is not None
        assert to_cents(float(dollars)) == cents
    assert to_dollars(45_000_050) == Decimal("450000.5")


@pytest.mark.parametrize("value", [None, "", "not-a-uuid", 7])
def test_anything_but_a_uuid_is_no_deal_id(value: Any) -> None:
    assert to_uuid(value) is None


@pytest.mark.parametrize(
    ("header", "seconds"), [("120", 120), ("0", 0), ("", 0), ("-5", 0), ("Wed, 21 Oct 2026", 0)]
)
def test_retry_after(header: str, seconds: float) -> None:
    assert _retry_after(httpx.Response(429, headers={"Retry-After": header})) == seconds


def test_default_limits_fit_the_documented_ones() -> None:
    crm, lists = DEFAULT_LIMITS[System.CRM], DEFAULT_LIMITS[System.LISTS]

    assert crm.burst + crm.rate * 10 <= 100  # requests in any 10 seconds
    assert lists.burst + lists.rate * 60 <= 1_250  # resource units in any minute


def test_a_signature_covers_everything_that_matters() -> None:
    request: dict[str, Any] = {
        "secret": SecretStr("one-secret-of-16+"),
        "timestamp": "1800000000",
        "method": "PUT",
        "target": "/properties/1?x=1",
        "key": "one",
        "body": b"{}",
    }
    changes: list[dict[str, Any]] = [
        {"secret": SecretStr("another-secret-16+")},
        {"timestamp": "1800000001"},
        {"method": "POST"},
        {"target": "/properties/1?x=2"},
        {"key": "two"},
        {"body": b"{ }"},
    ]

    signatures = {sign_request(**(request | change)) for change in [{}, *changes]}

    assert len(signatures) == 7


def test_a_retry_from_another_process_sends_the_same_bytes() -> None:
    # Each process seeds string hashing anew, which changes the order of sets. The plugin compares
    # a hash of the bytes, so a different order would make it refuse the retry (bugs-found.md, 2).
    script = (
        "from concord.adapters.wordpress import encode\n"
        "from concord.ownership import fields_owned_by\n"
        "from concord.models import System\n"
        "owned = {name: name for name in fields_owned_by(System.WORDPRESS)}\n"
        "fields = {name: name for name in fields_owned_by(System.CRM)}\n"
        "print(encode({'fields': fields, 'on_create': owned}).decode())\n"
    )
    bodies = {
        subprocess.run(  # noqa: S603
            [sys.executable, "-c", script],
            env=os.environ | {"PYTHONHASHSEED": str(seed)},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for seed in range(8)
    }

    assert len(bodies) == 1
