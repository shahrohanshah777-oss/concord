import base64
import hashlib
import hmac

import pytest
from pydantic import SecretStr, ValidationError

from concord.ingress.verification import (
    RejectedError,
    sign_wordpress,
    verify_client_state,
    verify_hubspot,
    verify_wordpress,
)
from concord.settings import IngressSettings

SECRET = SecretStr("the-right-secret")
URL = "https://concord.example/webhooks/crm"
BODY = b'[{"objectId": 1}]'
NOW = 1_800_000_000.0


def hubspot(
    *, secret: str = "the-right-secret", url: str = URL, body: bytes = BODY, age: float = 0
) -> dict[str, str]:
    timestamp = str(int((NOW - age) * 1000))
    message = b"POST" + url.encode() + body + timestamp.encode()
    digest = hmac.new(secret.encode(), message, hashlib.sha256).digest()
    return {"signature": base64.b64encode(digest).decode(), "timestamp": timestamp}


def check_hubspot(headers: dict[str, str]) -> None:
    verify_hubspot(secret=SECRET, url=URL, body=BODY, now=NOW, **headers)


@pytest.mark.parametrize("age", [0, 299, -299])
def test_hubspot_accepts_a_recent_signed_webhook(age: float) -> None:
    check_hubspot(hubspot(age=age))


@pytest.mark.parametrize(
    ("headers", "reason"),
    [
        (hubspot(secret="another-secret"), "bad_signature"),
        (hubspot(body=b'[{"objectId": 2}]'), "bad_signature"),
        (hubspot(url="https://elsewhere.example/webhooks/crm"), "bad_signature"),
        (hubspot(age=1) | {"timestamp": hubspot()["timestamp"]}, "bad_signature"),
        (hubspot() | {"signature": ""}, "bad_signature"),
        (hubspot() | {"signature": "sígnature"}, "bad_signature"),
        (hubspot(age=301), "stale_timestamp"),
        (hubspot(age=-301), "stale_timestamp"),
    ],
    ids=[
        "wrong secret",
        "tampered body",
        "other url",
        "newer timestamp on an old signature",
        "no signature",
        "signature that isn't ascii",
        "too old",
        "from the future",
    ],
)
def test_hubspot_refuses(headers: dict[str, str], reason: str) -> None:
    with pytest.raises(RejectedError, match=reason) as rejection:
        check_hubspot(headers)
    assert rejection.value.status == 401


@pytest.mark.parametrize(
    ("timestamp", "secret", "reason"),
    [
        (str(int(NOW)), "another-secret", "bad_signature"),
        (str(int(NOW) - 301), "the-right-secret", "stale_timestamp"),
        ("yesterday", "the-right-secret", "bad_timestamp"),
        ("", "the-right-secret", "bad_timestamp"),
    ],
)
def test_wordpress_refuses(timestamp: str, secret: str, reason: str) -> None:
    signature = sign_wordpress(SecretStr(secret), timestamp, BODY)

    with pytest.raises(RejectedError, match=reason):
        verify_wordpress(
            secret=SECRET, body=BODY, signature=signature, timestamp=timestamp, now=NOW
        )


def test_the_wordpress_signature_has_the_format_the_plugin_must_produce() -> None:
    # A fixed example, so the PHP side can be tested against the same values.
    signature = sign_wordpress(SecretStr("example-secret-for-tests"), "1800000000", b'{"a":1}')

    expected = hmac.new(b"example-secret-for-tests", b'1800000000.{"a":1}', "sha256").hexdigest()
    assert signature == f"sha256={expected}"


@pytest.mark.parametrize("received", [None, "", "wrong", 7, ["the-right-secret"]])
def test_a_wrong_client_state_is_refused(received: object) -> None:
    with pytest.raises(RejectedError, match="bad_client_state"):
        verify_client_state(received, SECRET)


def test_weak_secrets_stop_the_service_from_starting() -> None:
    values = {
        "postgres_db": "x",
        "postgres_user": "x",
        "postgres_password": "x",
        "crm_webhook_url": URL,
        "crm_webhook_secret": "change-me",
        "lists_client_state": "",
        "wordpress_shared_secret": "long-enough-to-be-accepted",
    }

    with pytest.raises(ValidationError) as error:
        IngressSettings.model_validate(values)

    assert {problem["loc"][0] for problem in error.value.errors()} == {
        "crm_webhook_secret",
        "lists_client_state",
    }
