"""Queue helpers shared by the PostgreSQL job tests."""

from evalry.scheduler.jobs import Job, Stage, job_key
from evalry.storage.pgjobs import PostgresJobQueue
from tests.conftest import PgDb


def job(task: str = "t", sample: int = 0, tenant: str = "acme", project: str = "app", **kw: object) -> Job:
    return Job(
        key=job_key(project, "s1", task, sample, Stage.GRADE, "g", tenant),
        tenant_id=tenant, project_id=project, task_id=task, sample=sample, **kw,  # type: ignore[arg-type]
    )  # fmt: skip


def enqueue(db: PgDb, *jobs: Job) -> None:
    """Submit the way production does: through the tenant-bound API role. Workers cannot insert."""
    for tenant in {j.tenant_id for j in jobs}:
        api = PostgresJobQueue(db.app_dsn, tenant_id=tenant)
        try:
            for j in jobs:
                if j.tenant_id == tenant:
                    api.submit(j)
        finally:
            api.close()
