"""Blind human labeling that produces golden labels for judge calibration."""

from fastapi import APIRouter, Response

from evalry.access import Conflict
from evalry.api.core.deps import Scope
from evalry.api.core.params import ProjectId, SubjectId
from evalry.api.schemas.labeling import LabelBatchRequest, NextLabelItem, Score
from evalry.evalops import labeling
from evalry.judge.calibration import Labeled

router = APIRouter(prefix="/v1/projects/{project_id}/label-batches")


@router.post("", status_code=201)
def create_label_batch(project_id: ProjectId, body: LabelBatchRequest, scope: Scope) -> dict[str, str | int]:
    """Start a blind labeling batch (approver or higher). Items carry only prompt and code."""
    batch = scope.create_label_batch(project_id, body.guideline, body.items, body.double_share)
    return {"batch_id": batch.batch_id, "items": len(batch.items)}


@router.get("/{batch_id}/next")
def next_label_item(project_id: ProjectId, batch_id: SubjectId, scope: Scope) -> NextLabelItem:
    guideline, item = scope.next_label_item(project_id, batch_id)
    return NextLabelItem(guideline=guideline, item=item)


@router.put("/{batch_id}/items/{item_id}/label", status_code=204)
def put_label(
    project_id: ProjectId, batch_id: SubjectId, item_id: int, body: Score, scope: Scope
) -> Response:
    scope.put_label(project_id, batch_id, item_id, body.score)
    return Response(status_code=204)


@router.put("/{batch_id}/items/{item_id}/adjudication", status_code=204)
def adjudicate_label(
    project_id: ProjectId, batch_id: SubjectId, item_id: int, body: Score, scope: Scope
) -> Response:
    scope.adjudicate(project_id, batch_id, item_id, body.score)
    return Response(status_code=204)


@router.get("/{batch_id}")
def label_status(project_id: ProjectId, batch_id: SubjectId, scope: Scope) -> labeling.Status:
    return scope.label_status(project_id, batch_id)


@router.get("/{batch_id}/export")
def export_labels(project_id: ProjectId, batch_id: SubjectId, scope: Scope) -> list[Labeled]:
    """Golden labels, ready for ``evalry judge-calibrate``. 409 until every item is final."""
    try:
        return scope.export_labels(project_id, batch_id)
    except ValueError as e:
        raise Conflict(str(e)) from e
