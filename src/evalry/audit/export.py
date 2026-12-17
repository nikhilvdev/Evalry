"""A tenant's audit chain as one file an auditor can check offline (plan §8, §9, §17).

The chain's own hashes catch an edited or removed event, but whoever can write the database can rebuild every hash after the
edit. So the bundle is also signed with the server's key over the chain's head, and the head can be kept somewhere the
writers cannot reach (``expected_head``). Checking needs no database and no API.
"""

import hashlib
import hmac
import json
from collections.abc import Sequence
from datetime import datetime

from pydantic import BaseModel, ConfigDict

from evalry.audit.chain import GENESIS, AuditEvent, verify_chain
from evalry.gates.keys import first_match


class AuditExport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    exported_at: datetime
    exported_by: str
    count: int
    head: str
    events: list[AuditEvent]
    signature: str = ""  # empty when the server has no signing key (dev only)


def _canonical(b: AuditExport) -> bytes:
    body = b.model_dump(mode="json", include={"tenant_id", "exported_at", "exported_by", "count", "head"})
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def build_export(
    tenant_id: str, events: list[AuditEvent], *, exported_by: str, exported_at: datetime, key: bytes | None
) -> AuditExport:
    bundle = AuditExport(
        tenant_id=tenant_id, exported_at=exported_at, exported_by=exported_by, count=len(events),
        head=events[-1].hash if events else GENESIS, events=events,
    )  # fmt: skip
    if key is None:
        return bundle
    return bundle.model_copy(
        update={"signature": hmac.new(key, _canonical(bundle), hashlib.sha256).hexdigest()}
    )


def signed_by(bundle: AuditExport, keys: Sequence[bytes]) -> int | None:
    """Which of ``keys`` (current first, then retired) signed the bundle, or None."""
    return first_match(
        keys,
        lambda k: (
            bool(bundle.signature)
            and hmac.compare_digest(
                bundle.signature, hmac.new(k, _canonical(bundle), hashlib.sha256).hexdigest()
            )
        ),
    )


def verify_export(
    bundle: AuditExport, *, keys: Sequence[bytes] = (), expected_head: str | None = None
) -> list[str]:
    """Problems found, empty when the bundle is intact. With ``keys`` the signature must be present and made by one of them;
    without any the signature is not checked, so the caller must say so. ``expected_head`` also catches events cut off the end."""
    problems = verify_chain(bundle.events, expected_head)
    if bundle.count != len(bundle.events):
        problems.append(f"the bundle says {bundle.count} events but holds {len(bundle.events)}")
    if bundle.head != (bundle.events[-1].hash if bundle.events else GENESIS):
        problems.append("the bundle's head is not the hash of its last event")
    if wrong := sorted({e.tenant_id or "" for e in bundle.events} - {bundle.tenant_id}):
        problems.append(f"events of another tenant are in this bundle: {wrong}")
    if keys:
        if not bundle.signature:
            problems.append("the bundle is not signed, but a key was given to check it")
        elif signed_by(bundle, keys) is None:
            problems.append(
                "the signature does not match: the bundle was changed, or none of the given keys is the server's"
            )
    return problems
