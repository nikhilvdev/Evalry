"""Dataset items as the HTTP API takes them: JSON builders shared by the dataset route tests."""

from typing import Any

SECRET = "HELD-OUT-ANSWER-7731"
BASE = "/v1/projects/app/datasets"

CODE_KEYS = {"prompt", "tests", "reference", "stub", "language"}


def typed(id: str, content: dict[str, Any]) -> dict[str, Any]:
    if not content:
        return {"kind": "code_task", "prompt": f"task {id}"}
    return (
        {"kind": "code_task", **content} if set(content) <= CODE_KEYS else {"kind": "custom", "data": content}
    )


def item(id: str, split: str = "dev", **content: Any) -> dict[str, Any]:
    return {
        "id": id, "content": typed(id, content), "split": split, "tags": ["language:python"],
        "provenance": {
            "source": "synthetic generator", "author": "tester", "licence": "MIT", "created": "2026-12-01",
            "synthetic": True, "sensitivity": "internal",
        },
    }  # fmt: skip
