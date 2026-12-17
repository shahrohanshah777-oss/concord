"""Proves that a webhook comes from the system it claims to come from."""

import base64
import hashlib
import hmac

from pydantic import SecretStr

MAX_AGE_SECONDS = 5 * 60


class RejectedError(Exception):
    """The webhook must not be stored. `reason` goes to logs and metrics, not to the sender."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


def verify_hubspot(
    *, secret: SecretStr, url: str, body: bytes, signature: str, timestamp: str, now: float
) -> None:
    """Check `X-HubSpot-Signature-v3`. `url` must have no query string.

    HubSpot percent-decodes parts of the query before signing, which we have no need to repeat.
    """
    message = b"POST" + url.encode() + body + timestamp.encode()
    digest = hmac.digest(secret.get_secret_value().encode(), message, hashlib.sha256)
    _require_equal(signature, base64.b64encode(digest).decode(), "bad_signature")
    _require_recent(timestamp, now, units_per_second=1000)


def sign_wordpress(secret: SecretStr, timestamp: str, body: bytes) -> str:
    """The signature that our own plugin sends: `sha256=` and the hex HMAC of `timestamp.body`."""
    message = timestamp.encode() + b"." + body
    digest = hmac.new(secret.get_secret_value().encode(), message, hashlib.sha256)
    return f"sha256={digest.hexdigest()}"


def verify_wordpress(
    *, secret: SecretStr, body: bytes, signature: str, timestamp: str, now: float
) -> None:
    _require_equal(signature, sign_wordpress(secret, timestamp, body), "bad_signature")
    _require_recent(timestamp, now, units_per_second=1)


def verify_client_state(received: object, expected: SecretStr) -> None:
    """Graph doesn't sign notifications. It repeats a secret we gave it when subscribing."""
    if not isinstance(received, str):
        raise RejectedError(401, "bad_client_state")
    _require_equal(received, expected.get_secret_value(), "bad_client_state")


def _require_equal(received: str, expected: str, reason: str) -> None:
    # Bytes, because compare_digest refuses text that isn't ASCII, and headers can hold anything.
    if not hmac.compare_digest(received.encode("utf-8", "replace"), expected.encode()):
        raise RejectedError(401, reason)


def _require_recent(timestamp: str, now: float, *, units_per_second: int) -> None:
    """Only called once the signature is verified, so the timestamp is what the sender wrote."""
    if not (timestamp.isascii() and timestamp.isdecimal()):
        raise RejectedError(401, "bad_timestamp")
    if abs(now - int(timestamp) / units_per_second) > MAX_AGE_SECONDS:
        raise RejectedError(401, "stale_timestamp")
