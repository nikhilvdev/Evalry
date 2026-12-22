"""``ScopedStore``: the one data-access layer every request goes through (plan §2, §9), assembled from one mixin per domain.

Roles are checked at a single choke point (``ScopedBase._resolve``); each domain module holds only its own operations. They do not
call each other, so a domain can be read, changed and tested on its own.
"""

from evalry.access.scoped.audit import AuditMixin
from evalry.access.scoped.base import ScopedBase
from evalry.access.scoped.baselines import BaselinesMixin
from evalry.access.scoped.datasets import DatasetsMixin
from evalry.access.scoped.disputes import DisputesMixin
from evalry.access.scoped.judges import JudgesMixin
from evalry.access.scoped.labeling import LabelingMixin
from evalry.access.scoped.monitoring import MonitoringMixin
from evalry.access.scoped.projects import ProjectsMixin
from evalry.access.scoped.quotas import QuotasMixin
from evalry.access.scoped.retention import RetentionMixin
from evalry.access.scoped.runs import RunsMixin
from evalry.access.scoped.suites import SuitesMixin
from evalry.access.scoped.worker_keys import WorkerKeysMixin


class ScopedStore(
    ProjectsMixin,
    RunsMixin,
    RetentionMixin,
    QuotasMixin,
    SuitesMixin,
    BaselinesMixin,
    WorkerKeysMixin,
    AuditMixin,
    DatasetsMixin,
    JudgesMixin,
    LabelingMixin,
    DisputesMixin,
    MonitoringMixin,
    ScopedBase,
):
    """What a handler may do for one caller: every method checks their role, stays inside their tenant, and is audited."""
