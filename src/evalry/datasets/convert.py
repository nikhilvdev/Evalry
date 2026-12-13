"""Turn task files into dataset items (plan §5): the way an existing suite becomes a versioned, checked, approvable dataset."""

import ast
import hashlib
from datetime import date

from evalry.datasets.model import CodeTaskContent, DatasetItem, Provenance, Split
from evalry.schemas import Task


def stub_for(reference: str) -> str | None:
    """A solution that does nothing: every function the reference defines, returning None. Reference validation requires it to
    fail the tests, so a test that a do-nothing solution passes is found before the dataset is approved. None when the
    reference defines no function (or is not valid Python), because then there is nothing to stub."""
    try:
        names = [n.name for n in ast.parse(reference).body if isinstance(n, ast.FunctionDef)]
    except SyntaxError:
        return None
    return "\n".join(f"def {n}(*args, **kwargs):\n    return None" for n in names) or None


def assign_splits(ids: list[str], held_out_share: float, validation_share: float) -> dict[str, Split]:
    """A split decided by each id's own hash, never by the other items: the same id lands in the same split in every version of
    every dataset, so adding or removing tasks cannot move a held-out item into dev (which would leak it). The shares are
    therefore targets, not exact: 107 ids at 0.2 hold out about 21, not necessarily 21."""
    if not (
        0 <= held_out_share < 1 and 0 <= validation_share < 1 and held_out_share + validation_share <= 0.9
    ):
        raise ValueError("Shares must be between 0 and 1 and leave at least 10% of the items in dev.")
    out: dict[str, Split] = {}
    for i in ids:
        h = int(hashlib.sha256(i.encode()).hexdigest()[:8], 16) / 2**32  # uniform in [0, 1)
        out[i] = (
            "held_out"
            if h < held_out_share
            else "validation"
            if h < held_out_share + validation_share
            else "dev"
        )
    return out


def tasks_to_items(
    tasks: list[Task],
    *,
    source: str,
    author: str,
    licence: str,
    created: date,
    synthetic: bool,
    held_out_share: float = 0.2,
    validation_share: float = 0.1,
) -> list[DatasetItem]:
    """One ``code_task`` item per task, with the same provenance on each and a split from ``assign_splits``. A task's tags carry
    over, plus ``language:<language>``. A reference with functions also gets a generated do-nothing stub."""
    splits = assign_splits([t.id for t in tasks], held_out_share, validation_share)
    items = []
    for t in tasks:
        tags = list(t.tags)
        if f"language:{t.language}" not in tags:
            tags.append(f"language:{t.language}")
        content = CodeTaskContent(
            kind="code_task", prompt=t.prompt, language=t.language, tests=t.tests, reference=t.reference,
            stub=stub_for(t.reference) if t.reference else None,
        )  # fmt: skip
        provenance = Provenance(
            source=source, author=author, licence=licence, created=created, synthetic=synthetic,
            sensitivity=t.sensitivity,
        )  # fmt: skip
        items.append(
            DatasetItem(id=t.id, split=splits[t.id], tags=tags, content=content, provenance=provenance)
        )
    return items
