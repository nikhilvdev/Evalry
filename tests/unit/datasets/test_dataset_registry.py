"""The dataset registry through the access layer, on both storage backends (memory and Postgres)."""

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from evalry import datasets as ds
from evalry.access import Conflict, NotFound, PermissionDenied, Principal, Role, ScopedStore, Store
from evalry.audit.chain import AuditLog
from evalry.datasets import checks as dc
from evalry.storage.backend import Backend

SECRET = "HELD-OUT-ANSWER-7731"


_CODE_KEYS = {"prompt", "tests", "reference", "stub", "language"}


def item(
    id: str, split: ds.Split = "dev", sensitivity: ds.Sensitivity = "internal", **content: Any
) -> ds.DatasetItem:
    """A code task when the keywords are code-task fields (or none), otherwise a custom item holding them as data."""
    if not content:
        typed: dict[str, Any] = {"kind": "code_task", "prompt": f"task {id}"}
    elif set(content) <= _CODE_KEYS:
        typed = {"kind": "code_task", **content}
    else:
        typed = {"kind": "custom", "data": content}
    return ds.DatasetItem.model_validate({
        "id": id, "content": typed, "split": split, "tags": ["language:python"],
        "provenance": {
            "source": "synthetic generator", "author": "tester", "licence": "MIT",
            "created": date(2026, 12, 1), "synthetic": True, "sensitivity": sensitivity,
        },
    })  # fmt: skip


def items(sensitivity: ds.Sensitivity = "internal") -> list[ds.DatasetItem]:
    return [
        item("a", sensitivity=sensitivity), item("b", "validation"),
        item("h", "held_out", prompt="hidden", answer=SECRET),
    ]  # fmt: skip


class World:
    def __init__(self, tmp_path: Path, backend: Backend, check_config: dc.CheckConfig | None = None) -> None:
        self.backend = backend
        self.audit = AuditLog(tmp_path / "audit.jsonl")
        self.store = Store(self.audit, backend, check_config=check_config)
        for tenant in ("acme", "globex"):
            self.store.bootstrap_tenant(tenant, f"{tenant}-admin", operator="ops")
            admin = self.as_(f"{tenant}-admin", tenant)
            admin.create_project("app")
            for name, role in (
                ("viewer", Role.VIEWER), ("author", Role.AUTHOR), ("approver", Role.APPROVER),
                ("approver2", Role.APPROVER),
            ):  # fmt: skip
                admin.grant("app", f"{tenant}-{name}", role)

    def as_(self, subject: str, tenant: str = "acme") -> ScopedStore:
        return self.store.view(Principal(subject, tenant))


@pytest.fixture
def w(tmp_path: Path, backend: Backend) -> World:
    return World(tmp_path, backend)


def test_an_author_creates_a_draft_and_everyone_reads_it_without_the_held_out_items(w: World) -> None:
    digest = w.as_("acme-author").create_dataset_version("app", "ds", "v1", items()).content_hash
    for who in ("acme-viewer", "acme-author", "acme-approver", "acme-admin"):
        v = w.as_(who).get_dataset("app", "ds", "v1")
        assert (v.state, v.content_hash, v.held_out_count) == ("draft", digest, 1)
        assert [i.id for i in v.items] == ["a", "b"]
        assert SECRET not in v.model_dump_json()
    assert digest == ds.DatasetVersion(
        dataset_id="ds", version="v1", items=items(), created_by="x", created_at=datetime.now(UTC)
    ).content_hash  # fmt: skip


def test_roles_gate_creating_and_moving_versions(w: World) -> None:
    with pytest.raises(PermissionDenied):
        w.as_("acme-viewer").create_dataset_version("app", "ds", "v1", items())
    w.as_("acme-author").create_dataset_version("app", "ds", "v1", items())
    w.as_("acme-author").move_dataset("app", "ds", "v1", "review")
    with pytest.raises(PermissionDenied):
        w.as_("acme-author").move_dataset("app", "ds", "v1", "approved")
    with pytest.raises(PermissionDenied):
        w.as_("acme-viewer").move_dataset("app", "ds", "v1", "draft")
    assert any(e.action == "access.denied" for e in w.audit.events())


def test_versions_are_immutable(w: World) -> None:
    a = w.as_("acme-author")
    a.create_dataset_version("app", "ds", "v1", items())
    with pytest.raises(Conflict, match="immutable"):
        a.create_dataset_version("app", "ds", "v1", [item("z")])
    assert [i.id for i in a.get_dataset("app", "ds", "v1").items] == ["a", "b"]


def test_sending_the_identical_version_again_is_a_safe_retry(w: World) -> None:
    a = w.as_("acme-author")
    first = a.create_dataset_version("app", "ds", "v1", items())
    a.move_dataset("app", "ds", "v1", "review")
    again = a.create_dataset_version("app", "ds", "v1", list(reversed(items())))  # same items, any order
    assert first.created and not again.created and again.content_hash == first.content_hash
    assert a.get_dataset("app", "ds", "v1").state == "review"  # the retry did not reset the lifecycle
    assert (
        len(w.backend.list_check_reports("acme", "app", "ds", "v1")) == 1
    )  # and did not run the checks again
    assert [e.action for e in w.audit.events()].count("dataset.created") == 1  # nor audit a second creation


def test_only_an_approved_version_can_gate_and_every_step_is_recorded(w: World) -> None:
    author, approver = w.as_("acme-author"), w.as_("acme-approver")
    digest = author.create_dataset_version("app", "ds", "v1", items()).content_hash
    with pytest.raises(Conflict, match="is draft"):
        author.require_approved_dataset("app", "ds", "v1")
    author.move_dataset("app", "ds", "v1", "review", "ready for review")
    with pytest.raises(Conflict, match="is review"):
        author.require_approved_dataset("app", "ds", "v1")
    approver.move_dataset("app", "ds", "v1", "approved")
    assert author.require_approved_dataset("app", "ds", "v1") == digest
    approver.move_dataset("app", "ds", "v1", "deprecated")
    with pytest.raises(Conflict, match="is deprecated"):
        author.require_approved_dataset("app", "ds", "v1")
    hist = w.as_("acme-viewer").dataset_history("app", "ds", "v1")
    assert [(e.state, e.actor) for e in hist] == [
        ("draft", "acme-author"), ("review", "acme-author"), ("approved", "acme-approver"),
        ("deprecated", "acme-approver"),
    ]  # fmt: skip
    assert hist[1].note == "ready for review"
    actions = [e.action for e in w.audit.events() if e.action.startswith("dataset.")]
    assert actions == [
        "dataset.created", "dataset.checked", "dataset.review", "dataset.approved", "dataset.deprecated",
    ]  # fmt: skip
    assert w.audit.verify() == []


def test_illegal_moves_are_refused_and_audited(w: World) -> None:
    author = w.as_("acme-author")
    author.create_dataset_version("app", "ds", "v1", items())
    with pytest.raises(Conflict, match="cannot move"):
        w.as_("acme-approver").move_dataset("app", "ds", "v1", "approved")  # draft cannot skip review
    assert w.as_("acme-viewer").get_dataset("app", "ds", "v1").state == "draft"
    denied = [e for e in w.audit.events() if e.action == "access.denied"]
    assert denied and "cannot move" in denied[-1].details["why"]


def test_a_rejected_version_goes_back_to_draft_and_can_be_reviewed_again(w: World) -> None:
    author, approver = w.as_("acme-author"), w.as_("acme-approver")
    author.create_dataset_version("app", "ds", "v1", items())
    author.move_dataset("app", "ds", "v1", "review")
    author.move_dataset("app", "ds", "v1", "draft", "needs more tasks")
    author.move_dataset("app", "ds", "v1", "review")
    approver.move_dataset("app", "ds", "v1", "approved")
    assert w.as_("acme-viewer").get_dataset("app", "ds", "v1").state == "approved"


@pytest.mark.parametrize("sensitivity", ["confidential", "restricted"])
def test_a_sensitive_version_needs_an_approver_who_did_not_create_it(
    w: World, sensitivity: ds.Sensitivity
) -> None:
    creator = w.as_("acme-approver")  # an approver may author too
    creator.create_dataset_version("app", "ds", "v1", items(sensitivity))
    creator.move_dataset("app", "ds", "v1", "review")
    with pytest.raises(Conflict, match="second approver"):
        creator.move_dataset("app", "ds", "v1", "approved")
    w.as_("acme-approver2").move_dataset("app", "ds", "v1", "approved")
    assert w.as_("acme-viewer").get_dataset("app", "ds", "v1").state == "approved"


def test_a_one_person_team_can_approve_non_sensitive_data(w: World) -> None:
    approver = w.as_("acme-approver")
    approver.create_dataset_version("app", "ds", "v1", items("internal"))
    approver.move_dataset("app", "ds", "v1", "review")
    approver.move_dataset("app", "ds", "v1", "approved")
    assert approver.get_dataset("app", "ds", "v1").state == "approved"


def test_another_tenant_cannot_see_or_gate_on_a_dataset(w: World) -> None:
    w.as_("acme-author").create_dataset_version("app", "ds", "v1", items())
    other = w.as_("globex-admin", "globex")
    with pytest.raises(NotFound):
        other.get_dataset("app", "ds", "v1")
    with pytest.raises(NotFound):
        other.require_approved_dataset("app", "ds", "v1")
    with pytest.raises(NotFound):
        other.move_dataset("app", "ds", "v1", "review")
    assert other.list_datasets("app") == [] and other.list_dataset_versions("app", "ds") == []
    other.create_dataset_version("app", "ds", "v1", [item("only-globex")])  # the same names are independent
    assert [i.id for i in w.as_("acme-viewer").get_dataset("app", "ds", "v1").items] == ["a", "b"]
    assert [i.id for i in other.get_dataset("app", "ds", "v1").items] == ["only-globex"]


def test_unknown_projects_and_versions_are_not_found(w: World) -> None:
    with pytest.raises(NotFound):
        w.as_("acme-viewer").get_dataset("nope", "ds", "v1")
    with pytest.raises(NotFound):
        w.as_("acme-viewer").get_dataset("app", "ds", "v9")
    with pytest.raises(NotFound):
        w.as_("acme-author").move_dataset("app", "ds", "v9", "review")


def test_listing_diffing_and_coverage(w: World) -> None:
    a = w.as_("acme-author")
    a.create_dataset_version("app", "ds", "v1", items())
    a.create_dataset_version(
        "app", "ds", "v2", [*items()[:2], item("c"), item("h", "held_out", prompt="hidden", answer="x")]
    )
    a.create_dataset_version("app", "other", "v1", items())
    assert a.list_datasets("app") == ["ds", "other"] and a.list_dataset_versions("app", "ds") == ["v1", "v2"]
    d = a.dataset_diff("app", "ds", "v1", "v2")
    assert (d.added, d.removed, d.changed, d.held_out_changed) == (["c"], [], [], None)
    cov = a.dataset_coverage("app", "ds", "v1")
    assert cov.by_split == {"dev": 1, "validation": 1, "held_out": 1} and cov.empty_splits == []


def test_invalid_input_is_refused_before_anything_is_stored(w: World) -> None:
    a = w.as_("acme-author")
    with pytest.raises(ValueError, match="at least one"):
        a.create_dataset_version("app", "ds", "v1", [])
    with pytest.raises(ValueError, match="unique"):
        a.create_dataset_version("app", "ds", "v1", [item("a"), item("a")])
    with pytest.raises(ValueError):
        a.create_dataset_version("app", "../ds", "v1", items())
    assert a.list_datasets("app") == []


def test_held_out_content_never_reaches_the_audit_log_or_any_read(w: World) -> None:
    a = w.as_("acme-author")
    a.create_dataset_version("app", "ds", "v1", items())
    a.move_dataset("app", "ds", "v1", "review")
    assert SECRET not in (w.audit.events() and "".join(e.model_dump_json() for e in w.audit.events()))
    assert SECRET not in a.dataset_diff("app", "ds", "v1", "v1").model_dump_json()
    assert SECRET not in "".join(e.model_dump_json() for e in a.dataset_history("app", "ds", "v1"))


# -- quality checks on every new version (plan §5 B) -----------------------------------------------------------------------

KEY = "AKIA" + "IOSFODNN7EXAMPLE"


def test_every_new_version_gets_a_report_the_viewer_can_read(w: World) -> None:
    digest = w.as_("acme-author").create_dataset_version("app", "ds", "v1", items()).content_hash
    report = w.as_("acme-viewer").get_dataset_checks("app", "ds", "v1")
    assert report.content_hash == digest and report.blockers() == []
    assert [r.check for r in report.results][:4] == [
        "schema",
        "duplicates",
        "secrets_pii",
        "label_consistency",
    ]


def test_a_secret_in_a_held_out_item_is_found_blocks_approval_and_never_leaks(w: World) -> None:
    bad = [item("a"), item("h", "held_out", prompt="hidden", note=f"key {KEY}")]
    author, approver = w.as_("acme-author"), w.as_("acme-approver")
    author.create_dataset_version(
        "app", "ds", "v1", bad
    )  # a draft may have problems: that is what the report is for
    report = author.get_dataset_checks("app", "ds", "v1")
    assert [f.message for f in report.errors()] == ["AWS access key in content.data.note, line 1"]
    author.move_dataset("app", "ds", "v1", "review")
    with pytest.raises(Conflict, match="secrets_pii failed with 1 error"):
        approver.move_dataset("app", "ds", "v1", "approved")
    assert w.as_("acme-viewer").get_dataset("app", "ds", "v1").state == "review"
    everything = report.model_dump_json() + "".join(e.model_dump_json() for e in w.audit.events())
    everything += "".join(e.model_dump_json() for e in author.dataset_history("app", "ds", "v1"))
    assert KEY not in everything and "hidden" not in everything
    checked = [e for e in w.audit.events() if e.action == "dataset.checked"]
    assert checked[-1].details["errors"] == "1" and "secrets_pii:failed" in checked[-1].details["checks"]


REFERENCE_TASKS = [
    item("a", prompt="task a", tests="assert True", reference="return 1", stub="BUG"),
    item("b", "validation", prompt="task b"),
]


def test_a_required_check_that_could_not_run_blocks_approval(w: World) -> None:
    w.as_("acme-author").create_dataset_version(
        "app", "ds", "v1", REFERENCE_TASKS
    )  # this world has no sandbox runner
    w.as_("acme-author").move_dataset("app", "ds", "v1", "review")
    with pytest.raises(Conflict, match="reference_validation did not run"):
        w.as_("acme-approver").move_dataset("app", "ds", "v1", "approved")


def test_with_a_sandbox_runner_a_valid_reference_task_can_be_approved(
    tmp_path: Path, backend: Backend
) -> None:
    world = World(tmp_path, backend, dc.CheckConfig(runner=lambda code, tests: "BUG" not in code))
    world.as_("acme-author").create_dataset_version("app", "ds", "v1", REFERENCE_TASKS)
    world.as_("acme-author").move_dataset("app", "ds", "v1", "review")
    world.as_("acme-approver").move_dataset("app", "ds", "v1", "approved")
    assert world.as_("acme-viewer").get_dataset("app", "ds", "v1").state == "approved"


def test_a_weak_task_fails_reference_validation_and_cannot_be_approved(
    tmp_path: Path, backend: Backend
) -> None:
    runner = dc.CheckConfig(runner=lambda code, tests: True)  # everything "passes", so the stub passes too
    world = World(tmp_path, backend, runner)
    world.as_("acme-author").create_dataset_version(
        "app", "ds", "v1", [item("a", prompt="p", tests="assert True", reference="return 1", stub="return 0")]
    )
    report = world.as_("acme-viewer").get_dataset_checks("app", "ds", "v1")
    assert [f.message for f in report.errors()] == [
        "the stub passes the tests, so the tests do not check anything"
    ]
    world.as_("acme-author").move_dataset("app", "ds", "v1", "review")
    with pytest.raises(Conflict, match="reference_validation failed"):
        world.as_("acme-approver").move_dataset("app", "ds", "v1", "approved")


def test_the_latest_report_governs_so_a_later_clean_run_can_unblock_approval(w: World) -> None:
    author, approver = w.as_("acme-author"), w.as_("acme-approver")
    author.create_dataset_version("app", "ds", "v1", [item("a", prompt=f"key {KEY}")])
    author.move_dataset("app", "ds", "v1", "review")
    with pytest.raises(Conflict):
        approver.move_dataset("app", "ds", "v1", "approved")
    first = author.get_dataset_checks("app", "ds", "v1")
    clean = first.model_copy(update={"results": [r for r in first.results if r.check != "secrets_pii"]})
    assert w.backend.put_check_report("acme", "app", clean)
    assert len(w.backend.list_check_reports("acme", "app", "ds", "v1")) == 2  # appended, the first is kept
    approver.move_dataset("app", "ds", "v1", "approved")
    assert not w.backend.put_check_report("acme", "app", clean.model_copy(update={"version": "nope"}))


def test_reports_are_tenant_scoped_and_unknown_versions_are_not_found(w: World) -> None:
    w.as_("acme-author").create_dataset_version("app", "ds", "v1", items())
    with pytest.raises(NotFound):
        w.as_("globex-viewer", "globex").get_dataset_checks("app", "ds", "v1")
    with pytest.raises(NotFound):
        w.as_("acme-viewer").get_dataset_checks("app", "ds", "v9")
    with pytest.raises(NotFound):
        w.as_("acme-viewer").get_dataset_checks("nope", "ds", "v1")
