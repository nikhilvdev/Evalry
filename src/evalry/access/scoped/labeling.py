"""Blind human labeling (plan §20): batches, reviews, adjudication and the golden labels they produce."""

import uuid
from datetime import UTC, datetime

from evalry.access.errors import Conflict, NotFound, PermissionDenied
from evalry.access.model import Action
from evalry.access.scoped.base import ScopedBase
from evalry.evalops import labeling
from evalry.judge.calibration import Labeled


class LabelingMixin(ScopedBase):
    def _batch(self, project_id: str, batch_id: str) -> labeling.LabelBatch:
        found = self._b.get_label_batch(self._p.tenant_id, project_id, batch_id)
        if found is None:
            raise NotFound(f"Labeling batch {batch_id!r} was not found in project {project_id!r}.")
        return found

    def create_label_batch(
        self, project_id: str, guideline: str, items: list[labeling.LabelItemIn], double_share: float
    ) -> labeling.LabelBatch:
        """Approver or higher: the eval owner picks what is labeled and under which guideline. Items are blind by schema."""
        self._resolve(project_id, Action.APPROVE)
        batch = labeling.LabelBatch(
            batch_id=uuid.uuid4().hex, guideline=guideline, items=labeling.make_items(items, double_share),
            created_by=self._p.subject, created_at=datetime.now(UTC),
        )  # fmt: skip
        self._b.put_label_batch(self._p.tenant_id, project_id, batch)
        self._record(
            "labeling.batch_created", project_id, batch.batch_id, items=str(len(items)),
            double_reviewed=str(sum(i.reviews_needed == 2 for i in batch.items)),
        )  # fmt: skip
        return batch

    def next_label_item(self, project_id: str, batch_id: str) -> tuple[str, labeling.LabelItem | None]:
        """The guideline and the caller's next item to score, if any. Author or higher."""
        self._resolve(project_id, Action.SUBMIT)
        batch = self._batch(project_id, batch_id)
        labels = self._b.list_labels(self._p.tenant_id, project_id, batch_id)
        return batch.guideline, labeling.next_item(batch, labels, self._p.subject)

    def put_label(self, project_id: str, batch_id: str, item_id: int, score: int) -> None:
        self._resolve(project_id, Action.SUBMIT)
        batch = self._batch(project_id, batch_id)
        item = next((i for i in batch.items if i.item_id == item_id), None)
        if item is None:
            raise NotFound(f"Item {item_id} is not in batch {batch_id!r}.")
        labels = self._b.list_labels(self._p.tenant_id, project_id, batch_id)
        if any(x.item_id == item_id and x.reviewer == self._p.subject for x in labels):
            raise Conflict(f"You already scored item {item_id}; labels are immutable.")
        if labeling.state(item, labels) != "open":
            raise Conflict(f"Item {item_id} already has all the reviews it needs. Ask for your next item.")
        label = labeling.Label(
            batch_id=batch_id, item_id=item_id, reviewer=self._p.subject, score=score, created_at=datetime.now(UTC)
        )  # fmt: skip
        if not self._b.put_label(self._p.tenant_id, project_id, label):
            raise Conflict(f"You already scored item {item_id}; labels are immutable.")
        self._record(
            "labeling.reviewed", project_id, batch_id, item_id=str(item_id)
        )  # never the score: review is blind

    def adjudicate(self, project_id: str, batch_id: str, item_id: int, score: int) -> None:
        """Approver or higher settles a disagreement; the two reviewers cannot settle their own."""
        self._resolve(project_id, Action.APPROVE)
        batch = self._batch(project_id, batch_id)
        item = next((i for i in batch.items if i.item_id == item_id), None)
        if item is None:
            raise NotFound(f"Item {item_id} is not in batch {batch_id!r}.")
        labels = self._b.list_labels(self._p.tenant_id, project_id, batch_id)
        if labeling.state(item, labels) != "disagreement":
            raise Conflict(f"Item {item_id} has no open disagreement to adjudicate.")
        if any(x.item_id == item_id and x.reviewer == self._p.subject for x in labels):
            raise PermissionDenied("You scored this item yourself, so another approver must adjudicate it.")
        label = labeling.Label(
            batch_id=batch_id, item_id=item_id, reviewer=self._p.subject, score=score, kind="adjudication",
            created_at=datetime.now(UTC),
        )  # fmt: skip
        self._b.put_label(self._p.tenant_id, project_id, label)
        self._record("labeling.adjudicated", project_id, batch_id, item_id=str(item_id))

    def label_status(self, project_id: str, batch_id: str) -> labeling.Status:
        self._resolve(project_id, Action.READ)
        batch = self._batch(project_id, batch_id)
        return labeling.status(batch, self._b.list_labels(self._p.tenant_id, project_id, batch_id))

    def export_labels(self, project_id: str, batch_id: str) -> list[Labeled]:
        """Golden labels for ``evalry judge-calibrate`` (approver or higher: they contain the code)."""
        self._resolve(project_id, Action.APPROVE)
        batch = self._batch(project_id, batch_id)
        out = labeling.export(batch, self._b.list_labels(self._p.tenant_id, project_id, batch_id))
        self._record("labeling.exported", project_id, batch_id, items=str(len(out)))
        return out
