"""Records changes to Concord's own settings in the audit log, at every worker start.

A failure that begins right after a setting changed was very likely caused by the change, such as a
secret that was rotated on one side only. Secrets are compared by a fingerprint and never stored:
the audit log only says that a secret changed.
"""

import hashlib
from typing import Any

from pydantic import SecretStr
from pydantic_settings import BaseSettings
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from concord.db.records import audit
from concord.db.schema import audit_log

RECORDED = "settings_recorded"  # the fingerprints, for the next comparison; hidden from the agent
CHANGED = "config_changed"
_LOCK = 0x636F6E666967  # "config": two workers starting at once record one change


def fingerprints(settings: BaseSettings) -> dict[str, str]:
    found = {}
    for name in sorted(type(settings).model_fields):
        value = getattr(settings, name)
        if isinstance(value, SecretStr):
            digest = hashlib.sha256(value.get_secret_value().encode()).hexdigest()
            found[name] = f"secret:{digest[:16]}"
        else:
            found[name] = str(value)
    return found


def describe_changes(before: dict[str, str], after: dict[str, str]) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    for name in sorted(before.keys() | after.keys()):
        old, new = before.get(name), after.get(name)
        if old == new:
            continue
        if (old or "").startswith("secret:") or (new or "").startswith("secret:"):
            changes.append({"setting": name, "secret": True})
        else:
            changes.append({"setting": name, "before": old, "after": new})
    return changes


async def record_settings(engine: AsyncEngine, settings: BaseSettings) -> list[dict[str, Any]]:
    """Compare with the settings of the last start, and audit what changed. Returns the changes."""
    current = fingerprints(settings)
    async with engine.begin() as db:
        await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _LOCK})
        last = await db.scalar(
            select(audit_log.c.details)
            .where(audit_log.c.action == RECORDED)
            .order_by(audit_log.c.id.desc())
            .limit(1)
        )
        before = (last or {}).get("fingerprints")
        if before == current:
            return []
        changes = describe_changes(before, current) if before is not None else []
        if changes:
            await audit(db, CHANGED, details={"changes": changes})
        await audit(db, RECORDED, details={"fingerprints": current})
    return changes
