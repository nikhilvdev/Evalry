"""Dataset versions (plan §5 A): create with quality checks, read without held-out items, move through the lifecycle."""

from datetime import UTC, datetime

from evalry import datasets
from evalry.access.errors import Conflict, NotFound
from evalry.access.model import Action, Created
from evalry.access.scoped.base import ScopedBase
from evalry.datasets import checks as dataset_checks


class DatasetsMixin(ScopedBase):
    def create_dataset_version(
        self, project_id: str, dataset_id: str, version: str, items: list[datasets.DatasetItem]
    ) -> Created:
        """Create an immutable dataset version in draft (author or higher). Returns the content hash a gate can pin.

        The creator and time come from the caller's identity, never from the request. Held-out items are stored apart and are
        never returned by any read here.
        """
        self._resolve(project_id, Action.SUBMIT)
        full = datasets.DatasetVersion(
            dataset_id=dataset_id,
            version=version,
            items=items,
            created_by=self._p.subject,
            created_at=datetime.now(UTC),
        )
        record, held_out = datasets.split_version(full)
        existing = self._b.get_dataset_record(self._p.tenant_id, project_id, dataset_id, version)
        if existing is not None:
            if existing.content_hash == record.content_hash:
                return Created(
                    record.content_hash, False
                )  # the same version again: no second check run, no audit event
            raise Conflict(
                f"Dataset {dataset_id!r} version {version!r} already exists with different content; dataset versions are "
                "immutable. Use a new version."
            )
        first = datasets.DatasetEvent(
            dataset_id=dataset_id, version=version, state="draft", actor=self._p.subject, at=full.created_at
        )
        # The checks need every item, held-out ones included, and the API can never read those back: so they run now, here.
        report = dataset_checks.run_checks(full, self._s._check_config)
        if not self._b.put_dataset_version(self._p.tenant_id, project_id, record, held_out, first, report):
            raise Conflict(
                f"Dataset {dataset_id!r} version {version!r} already exists; dataset versions are immutable. Use a new version."
            )
        target = f"{dataset_id}@{version}"
        self._record(
            "dataset.created", project_id, target, content_hash=record.content_hash,
            items=str(len(items)), held_out=str(record.held_out_count), sensitivity=record.sensitivity,
        )  # fmt: skip
        self._record_checks(project_id, target, report)
        return Created(record.content_hash, True)

    def _record_checks(self, project_id: str, target: str, report: dataset_checks.CheckReport) -> None:
        """Audit the outcome by counts and statuses only: never a finding's text, so no item content can reach the log."""
        self._record(
            "dataset.checked",
            project_id,
            target,
            errors=str(len(report.errors())),
            checks=",".join(f"{r.check}:{r.status}" for r in report.results),
        )

    def get_dataset_checks(
        self, project_id: str, dataset_id: str, version: str
    ) -> dataset_checks.CheckReport:
        """The latest quality-check report for a version: what was found, what did not run and why."""
        self._resolve(project_id, Action.READ)
        self._dataset(project_id, dataset_id, version)
        reports = self._b.list_check_reports(self._p.tenant_id, project_id, dataset_id, version)
        if not reports:
            raise NotFound(
                f"Dataset {dataset_id!r} version {version!r} has no check report in project {project_id!r}."
            )
        return reports[-1]

    def _dataset(self, project_id: str, dataset_id: str, version: str) -> datasets.DatasetRecord:
        found = self._b.get_dataset_record(self._p.tenant_id, project_id, dataset_id, version)
        if found is None:
            raise NotFound(
                f"Dataset {dataset_id!r} version {version!r} was not found in project {project_id!r}."
            )
        return found

    def _dataset_state(self, project_id: str, dataset_id: str, version: str) -> datasets.State:
        state = datasets.current_state(
            self._b.list_dataset_events(self._p.tenant_id, project_id, dataset_id, version)
        )
        if state is None:
            raise NotFound(
                f"Dataset {dataset_id!r} version {version!r} was not found in project {project_id!r}."
            )
        return state

    def get_dataset(self, project_id: str, dataset_id: str, version: str) -> datasets.DatasetView:
        """The visible items and state. Held-out items are never included, for any role: only the runner reads them."""
        self._resolve(project_id, Action.READ)
        record = self._dataset(project_id, dataset_id, version)
        return datasets.view(record, self._dataset_state(project_id, dataset_id, version))

    def list_datasets(self, project_id: str) -> list[str]:
        self._resolve(project_id, Action.READ)
        return self._b.list_datasets(self._p.tenant_id, project_id)

    def list_dataset_versions(self, project_id: str, dataset_id: str) -> list[str]:
        self._resolve(project_id, Action.READ)
        return self._b.list_dataset_versions(self._p.tenant_id, project_id, dataset_id)

    def dataset_history(self, project_id: str, dataset_id: str, version: str) -> list[datasets.DatasetEvent]:
        self._resolve(project_id, Action.READ)
        self._dataset(project_id, dataset_id, version)
        return self._b.list_dataset_events(self._p.tenant_id, project_id, dataset_id, version)

    def move_dataset(
        self, project_id: str, dataset_id: str, version: str, to: datasets.State, note: str = ""
    ) -> None:
        """Move a version through draft, review, approved, deprecated. Review and back to draft need an author; approving or
        deprecating needs an approver, and a confidential or restricted version needs an approver who is not its creator."""
        self._resolve(project_id, Action.APPROVE if to in ("approved", "deprecated") else Action.SUBMIT)
        record = self._dataset(project_id, dataset_id, version)
        try:
            datasets.check_transition(
                self._dataset_state(project_id, dataset_id, version), to, actor=self._p.subject,
                creator=record.created_by, sensitivity=record.sensitivity,
            )  # fmt: skip
        except ValueError as e:
            self._deny(project_id, Action.APPROVE if to == "approved" else Action.SUBMIT, str(e))
            raise Conflict(str(e)) from e
        if to == "approved":
            blockers = self.get_dataset_checks(project_id, dataset_id, version).blockers()
            if blockers:
                msg = (
                    f"Dataset {dataset_id!r} version {version!r} cannot be approved: {'; '.join(blockers)}. "
                    "See its check report, then create a corrected version (versions are immutable)."
                )
                # The caller gets the full text; the audit log takes ids only (it refuses long details), so it names the checks.
                names = ", ".join(b.split(" ", 1)[0] for b in blockers)
                self._deny(project_id, Action.APPROVE, f"approval blocked by: {names}")
                raise Conflict(msg)
        event = datasets.DatasetEvent(
            dataset_id=dataset_id,
            version=version,
            state=to,
            actor=self._p.subject,
            at=datetime.now(UTC),
            note=note,
        )
        self._b.put_dataset_event(self._p.tenant_id, project_id, event)
        self._record(f"dataset.{to}", project_id, f"{dataset_id}@{version}", content_hash=record.content_hash)

    def require_approved_dataset(self, project_id: str, dataset_id: str, version: str) -> str:
        """The content hash of an approved version; anything else (draft, review, deprecated) cannot gate (plan §5)."""
        self._resolve(project_id, Action.READ)
        record = self._dataset(project_id, dataset_id, version)
        state = self._dataset_state(project_id, dataset_id, version)
        if state != "approved":
            raise Conflict(
                f"Dataset {dataset_id!r} version {version!r} is {state}; only an approved version can gate. "
                "Ask an approver to review and approve it, or gate on an approved version."
            )
        return record.content_hash

    def held_out_task_ids(
        self, project_id: str, dataset_id: str, version: str, tags: list[str] | None = None
    ) -> list[str]:
        """Ids of the held-out code tasks a worker can grade, so a run can queue one job each. With ``tags``, only those
        carrying at least one of them. Ids and labels only: the API can never read a held-out item, and the ids appear in run
        results anyway."""
        self._resolve(project_id, Action.SUBMIT)
        record = self._dataset(project_id, dataset_id, version)
        if not tags:
            return list(record.held_out_gradable)
        wanted = set(tags)
        return [i for i in record.held_out_gradable if wanted & set(record.held_out_tags.get(i, []))]

    def dataset_diff(self, project_id: str, dataset_id: str, old: str, new: str) -> datasets.Diff:
        self._resolve(project_id, Action.READ)
        return datasets.diff(
            self._dataset(project_id, dataset_id, old), self._dataset(project_id, dataset_id, new)
        )

    def dataset_coverage(self, project_id: str, dataset_id: str, version: str) -> datasets.DatasetCoverage:
        self._resolve(project_id, Action.READ)
        return datasets.coverage(self._dataset(project_id, dataset_id, version))
