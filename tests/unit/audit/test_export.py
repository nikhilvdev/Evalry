"""An exported audit chain can be checked anywhere: edits, cut-off tails, foreign events and a forged signature all show up."""

from datetime import UTC, datetime
from pathlib import Path

from evalry.audit.chain import GENESIS, AuditEvent, AuditLog
from evalry.audit.export import AuditExport, build_export, verify_export

KEY = b"server-key"
NOW = datetime(2026, 12, 1, tzinfo=UTC)


def chain(tmp_path: Path, n: int = 4, tenant: str = "acme", name: str = "a.jsonl") -> list[AuditEvent]:
    log = AuditLog(tmp_path / name)
    for i in range(n):
        log.append("alice", "thing.done", f"t{i}", source="api", tenant_id=tenant, details={"i": str(i)})
    return log.events()


def export(events: list[AuditEvent], key: bytes | None = KEY) -> AuditExport:
    return build_export("acme", events, exported_by="admin", exported_at=NOW, key=key)


def test_an_untouched_signed_export_verifies_with_and_without_the_key(tmp_path: Path) -> None:
    bundle = export(chain(tmp_path))
    assert bundle.count == 4 and bundle.head == bundle.events[-1].hash and bundle.signature
    assert verify_export(bundle, keys=[KEY], expected_head=bundle.head) == []
    assert verify_export(bundle) == []  # the chain alone is checkable without the key
    assert AuditExport.model_validate_json(bundle.model_dump_json()) == bundle  # survives the file round trip


def test_an_empty_chain_exports_and_verifies() -> None:
    bundle = export([])
    assert (bundle.count, bundle.head) == (0, GENESIS)
    assert verify_export(bundle, keys=[KEY]) == []


def test_an_edited_event_is_found(tmp_path: Path) -> None:
    bundle = export(chain(tmp_path))
    edited = bundle.events[1].model_copy(update={"actor": "mallory"})
    forged = bundle.model_copy(update={"events": [bundle.events[0], edited, *bundle.events[2:]]})
    assert any("edited" in p for p in verify_export(forged, keys=[KEY]))


def test_events_cut_off_the_end_are_found_by_the_count_the_pinned_head_or_the_signature(
    tmp_path: Path,
) -> None:
    bundle = export(chain(tmp_path))
    cut = bundle.model_copy(update={"events": bundle.events[:-1]})
    assert verify_export(cut) != []  # the bundle's own count and head no longer match
    fixed = cut.model_copy(
        update={"count": 3, "head": cut.events[-1].hash}
    )  # an attacker who also fixes those
    assert verify_export(fixed) == []
    assert any("expected head" in p for p in verify_export(fixed, expected_head=bundle.head))
    assert any("signature" in p for p in verify_export(fixed, keys=[KEY]))


def test_a_rebuilt_chain_is_caught_by_the_signature_even_if_every_hash_is_consistent(tmp_path: Path) -> None:
    real = export(chain(tmp_path, 3))
    other = chain(tmp_path, 3, name="other.jsonl")
    forged = build_export("acme", other, exported_by="admin", exported_at=NOW, key=None)
    assert verify_export(forged) == []  # a perfectly valid chain...
    assert any(
        "not signed" in p for p in verify_export(forged, keys=[KEY])
    )  # ...that the server never signed
    resigned = forged.model_copy(update={"signature": real.signature})
    assert any("signature does not match" in p for p in verify_export(resigned, keys=[KEY]))


def test_a_wrong_key_and_a_changed_header_fail_the_signature(tmp_path: Path) -> None:
    bundle = export(chain(tmp_path))
    assert any("signature does not match" in p for p in verify_export(bundle, keys=[b"another-key"]))
    relabelled = bundle.model_copy(update={"exported_by": "someone-else"})
    assert any("signature does not match" in p for p in verify_export(relabelled, keys=[KEY]))


def test_another_tenants_events_in_a_bundle_are_reported(tmp_path: Path) -> None:
    bundle = export(chain(tmp_path, tenant="globex"))
    assert any("another tenant" in p and "globex" in p for p in verify_export(bundle))


def test_a_bundle_that_lies_about_its_count_or_head_is_reported(tmp_path: Path) -> None:
    bundle = export(chain(tmp_path))
    assert any("says 9 events" in p for p in verify_export(bundle.model_copy(update={"count": 9})))
    assert any(
        "head is not the hash" in p for p in verify_export(bundle.model_copy(update={"head": "f" * 64}))
    )
