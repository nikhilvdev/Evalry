"""Deleting stored run code (plan §8): the scheduled purge of expired code, and deletion on request.

One implementation behind two callers: a tenant admin through the API (``ScopedStore``) and the operator's scheduled and
on-request commands (``Store``). Only raw code in object storage is removed. Run records, scores, gate decisions and the audit
log stay, so aggregates and approvals outlive the code they came from. A legal hold stops both.

shortcut: objects are content-addressed, so identical code is shared between runs. We keep an object any other run still
references, but a run recorded in the instant between that check and the delete could lose its code. The window is a few
milliseconds; close it with a database lock if deletions become frequent.
"""

from datetime import datetime

from evalry.access.errors import AccessError, Conflict, NotFound
from evalry.audit.chain import AuditLog
from evalry.datasets import DatasetEvent, current_state
from evalry.retention import ContentDeletion, DatasetErasure, current, purgeable_digests
from evalry.schemas import RunRecord
from evalry.storage.backend import Backend
from evalry.storage.objects import ObjectStore


def _runs(b: Backend, tenant: str, project: str) -> list[RunRecord]:
    """The project's runs whose code is still wanted: a run deleted on request no longer needs any object, so it must not keep a
    shared one alive after every other run using it is gone."""
    deleted = {d.run_id for d in b.list_deletions(tenant, project)}
    return [
        r
        for rid in b.list_runs(tenant, project)
        if rid not in deleted and (r := b.get_run(tenant, project, rid)) is not None
    ]


def _digests(run: RunRecord) -> set[str]:
    return {r.code_digest for r in run.results if r.code_digest}


def purge_expired(
    b: Backend,
    objects: ObjectStore | None,
    audit: AuditLog,
    tenant: str,
    project: str,
    *,
    actor: str,
    source: str,
    now: datetime,
) -> int:
    """Delete the stored code of runs past the project's window; returns how many objects went. Safe to repeat. Does nothing,
    and audits that it did nothing, under a legal hold or without a window."""
    setting = current(b.list_retention(tenant, project))
    if setting is None or setting.hold or setting.code_days is None:
        audit.append(
            actor, "retention.purge_skipped", "-", source=source, tenant_id=tenant, project_id=project,
            details={"why": "hold" if setting and setting.hold else "no window"},
        )  # fmt: skip
        return 0
    if objects is None:
        raise AccessError("No object store is configured, so there is no stored code to purge.")
    removed = sum(
        objects.delete(tenant, project, d) for d in purgeable_digests(setting, _runs(b, tenant, project), now)
    )
    audit.append(
        actor, "retention.purged", str(setting.version), source=source, tenant_id=tenant, project_id=project,
        details={"objects": str(removed)},
    )  # fmt: skip
    return removed


def _refuse_under_hold(b: Backend, tenant: str, project: str) -> None:
    if (setting := current(b.list_retention(tenant, project))) and setting.hold:
        raise Conflict(
            f"Project {project!r} is under a legal hold ({setting.reason[:100]}), so its content cannot be deleted. "
            "Ask a tenant admin to release the hold first."
        )


def erase_dataset(
    b: Backend, audit: AuditLog, tenant: str, project: str, dataset_id: str, version: str, *, actor: str, source: str,
    reason: str, now: datetime,
) -> tuple[DatasetErasure, bool]:  # fmt: skip
    """Erase a dataset version's content on request, with the task content of every suite built from it. Run records, scores,
    baselines, gate decisions and the audit log stay, and so do the version's id and content hash. The version is deprecated
    first, so even a half-finished erasure cannot gate; asking again finishes it. Refused under a legal hold."""
    _refuse_under_hold(b, tenant, project)
    if b.get_dataset_record(tenant, project, dataset_id, version) is None:
        raise NotFound(f"Dataset {dataset_id!r} version {version!r} was not found in project {project!r}.")
    if current_state(b.list_dataset_events(tenant, project, dataset_id, version)) != "deprecated":
        b.put_dataset_event(
            tenant, project,
            DatasetEvent(
                dataset_id=dataset_id, version=version, state="deprecated", actor=actor, at=now,
                note="content erased on request",
            ),
        )  # fmt: skip
    found = b.erase_dataset(
        tenant, project, dataset_id, version, requested_by=actor, requested_at=now, reason=reason
    )
    if found is None:  # deleted between the check and now: nothing left to erase
        raise NotFound(f"Dataset {dataset_id!r} version {version!r} was not found in project {project!r}.")
    erasure, is_new = found
    if is_new:
        audit.append(
            actor, "dataset.erased", f"{dataset_id}@{version}", source=source, tenant_id=tenant, project_id=project,
            details={"items": str(erasure.items), "suites": str(len(erasure.suites)), "reason": reason[:200]},
        )  # fmt: skip
    return found


def delete_run_content(
    b: Backend, objects: ObjectStore | None, audit: AuditLog, tenant: str, project: str, run_id: str, *,
    actor: str, source: str, reason: str, now: datetime,
) -> tuple[ContentDeletion, bool]:  # fmt: skip
    """Delete one run's stored code on request. Returns the deletion record and whether it is new; asking again returns the
    first record. Refused while a legal hold is on."""
    _refuse_under_hold(b, tenant, project)
    run = b.get_run(tenant, project, run_id)
    if run is None:
        raise NotFound(f"Run {run_id!r} was not found in project {project!r}.")
    if existing := next((d for d in b.list_deletions(tenant, project) if d.run_id == run_id), None):
        return existing, False
    if objects is None:
        raise AccessError("No object store is configured, so there is no stored code to delete.")
    keep: set[str] = set()
    for other in _runs(b, tenant, project):
        if other.run_id != run_id:
            keep |= _digests(other)
    removed = sum(objects.delete(tenant, project, d) for d in _digests(run) - keep)
    deletion = ContentDeletion(
        run_id=run_id, requested_by=actor, requested_at=now, reason=reason, objects=removed
    )
    if not b.put_deletion(tenant, project, deletion):  # a concurrent request won: report its record
        return next(d for d in b.list_deletions(tenant, project) if d.run_id == run_id), False
    audit.append(
        actor, "run.content_deleted", run_id, source=source, tenant_id=tenant, project_id=project,
        details={"objects": str(removed), "reason": reason[:200]},
    )  # fmt: skip
    return deletion, True


def delete_project_content(
    b: Backend, objects: ObjectStore | None, audit: AuditLog, tenant: str, project: str, *, actor: str, source: str,
    reason: str, now: datetime,
) -> tuple[int, int]:  # fmt: skip
    """Delete the stored code of every run in a project. Returns (runs newly deleted, objects removed). Safe to repeat: a run
    already deleted is skipped, so a half-finished request is finished by asking again."""
    runs = objects_removed = 0
    for run_id in b.list_runs(tenant, project):
        deletion, is_new = delete_run_content(
            b, objects, audit, tenant, project, run_id, actor=actor, source=source, reason=reason, now=now
        )
        if is_new:
            runs, objects_removed = runs + 1, objects_removed + deletion.objects
    return runs, objects_removed
