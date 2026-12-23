"""Suite versions: immutable lists of tasks, including their hidden tests."""

from evalry.access.errors import AccessError, Conflict, NotFound
from evalry.access.model import Action, Created
from evalry.access.scoped.base import ScopedBase
from evalry.runner.images import check_image
from evalry.schemas import SuiteSource, Task
from evalry.storage.backend import suite_hash


class SuitesMixin(ScopedBase):
    def put_suite(
        self, project_id: str, version: str, tasks: list[Task], source: SuiteSource | None = None
    ) -> Created:
        """Create an immutable suite version (author or higher). Returns the content hash a gate can pin."""
        self._resolve(project_id, Action.SUBMIT)
        if not tasks and not (
            source and source.held_out
        ):  # a held-out suite's tasks are read by the worker at run time
            raise ValueError("A suite needs at least one task.")
        if len({t.id for t in tasks}) != len(tasks):
            raise ValueError("Task ids in a suite must be unique.")
        for t in tasks:
            if t.repo:
                try:
                    check_image(t.repo.image)
                except ValueError as e:
                    raise AccessError(f"Task {t.id!r}: {e}") from e
        digest = self._b.put_suite(self._p.tenant_id, project_id, version, tasks, self._p.subject, source)
        if digest is None:
            existing = self._b.get_suite(self._p.tenant_id, project_id, version)
            same_source = self._b.get_suite_source(self._p.tenant_id, project_id, version) == source
            if existing is not None and suite_hash(existing) == suite_hash(tasks) and same_source:
                return Created(
                    suite_hash(tasks), False
                )  # the same suite again: nothing changes, nothing is audited
            raise Conflict(
                f"Suite {version!r} already exists with different content; suite versions are immutable. "
                "Use a new version."
            )
        built_from = f"{source.dataset_id}@{source.version}" if source else ""
        self._record(
            "suite.created",
            project_id,
            version,
            content_hash=digest,
            tasks=str(len(tasks)),
            dataset=built_from,
        )
        return Created(digest, True)

    def get_suite(self, project_id: str, version: str) -> list[Task]:
        """The tasks including hidden tests, so author or higher; viewers can list versions only."""
        self._resolve(project_id, Action.SUBMIT)
        found = self._b.get_suite(self._p.tenant_id, project_id, version)
        if found is None:
            raise NotFound(f"Suite {version!r} was not found in project {project_id!r}.")
        source = self._b.get_suite_source(self._p.tenant_id, project_id, version)
        if (
            not found
            and source
            and self._b.get_dataset_erasure(self._p.tenant_id, project_id, source.dataset_id, source.version)
        ):
            raise Conflict(
                f"Suite {version!r} was built from dataset {source.dataset_id!r} version {source.version!r}, whose content was "
                "erased on request, so its tasks are gone. Build a new suite from another dataset version."
            )
        return found

    def get_suite_source(self, project_id: str, version: str) -> SuiteSource | None:
        """The approved dataset version a suite was built from, or None for a hand-written suite."""
        self._resolve(project_id, Action.SUBMIT)
        return self._b.get_suite_source(self._p.tenant_id, project_id, version)

    def list_suites(self, project_id: str) -> list[str]:
        self._resolve(project_id, Action.READ)
        return self._b.list_suites(self._p.tenant_id, project_id)
