"""``baseline-approve``, ``baseline-retire`` and ``baseline-list``: the requests they send, and the real API's answers."""

import io
import json
import urllib.error
import urllib.request
from email.message import Message
from typing import Any, Self

import pytest

from evalry.access import Principal
from evalry.cli import main
from tests.helpers.api import Env, run_json
from tests.helpers.regression_runs import make_run, tasks

API = "http://localhost:8000"
BASE = ["--api", API, "--project", "app"]


class Resp:
    def __init__(self, status: int, body: bytes) -> None:
        self.status, self._body = status, body

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *a: object) -> None: ...

    def read(self) -> bytes:
        return self._body


def baseline(
    bid: str = "b1", *, retired: str | None = None, run: str = "r" * 16, by: str = "boss"
) -> dict[str, Any]:
    return {
        "baseline_id": bid, "run_id": run, "suite_version": "s1", "environment": "production", "approved_by": by,
        "approved_at": "2026-12-12T10:00:00Z", "note": "",
        **({"retirement": {"baseline_id": bid, "retired_by": "boss", "retired_at": "2026-12-14T10:00:00Z", "reason": retired}} if retired else {}),
    }  # fmt: skip


# --- the requests, with a fake network ------------------------------------------------------------------------------------------


def test_approve_sends_the_run_and_note_and_says_whether_it_is_new(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}
    status = [201]

    def fake(req: Any, timeout: float) -> Resp:
        seen.update(
            method=req.get_method(),
            url=req.full_url,
            auth=req.get_header("Authorization"),
            body=json.loads(req.data),
        )
        return Resp(status[0], json.dumps(baseline()).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    args = ["baseline-approve", *BASE, "--baseline-id", "b1", "--run-id", "r1", "--note", "release 1.4"]
    assert main(args) == 2 and "EVALRY_TOKEN" in capsys.readouterr().err
    monkeypatch.setenv("EVALRY_TOKEN", "tok")
    assert main(args) == 0
    assert (seen["method"], seen["url"], seen["auth"]) == (
        "PUT",
        f"{API}/v1/projects/app/baselines/b1",
        "Bearer tok",
    )
    assert seen["body"] == {"run_id": "r1", "note": "release 1.4"}
    assert capsys.readouterr().out.startswith(
        "approved: baseline 'b1' is run rrrrrrrrrrrr of suite 's1' (production), approved by boss"
    )
    status[0] = 200
    assert main(args) == 0 and "already approved" in capsys.readouterr().out


def test_retire_sends_the_reason_and_confirms_what_it_means(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EVALRY_TOKEN", "tok")
    seen: dict[str, Any] = {}
    status = [201]

    def fake(req: Any, timeout: float) -> Resp:
        seen.update(method=req.get_method(), url=req.full_url, body=json.loads(req.data))
        return Resp(status[0], json.dumps(baseline(retired="the model changed")).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    args = ["baseline-retire", *BASE, "--baseline-id", "b1", "--reason", "the model changed"]
    assert main(args) == 0
    assert (seen["method"], seen["url"], seen["body"]) == (
        "PUT",
        f"{API}/v1/projects/app/baselines/b1/retirement",
        {"reason": "the model changed"},
    )
    out = capsys.readouterr().out
    assert out.startswith("retired: baseline 'b1' by boss (the model changed)") and "now refused" in out
    status[0] = 200
    assert main(args) == 0 and "already retired" in capsys.readouterr().out


def test_list_follows_every_page_hides_retired_ones_and_shows_them_with_all(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EVALRY_TOKEN", "tok")
    urls: list[str] = []
    pages = {
        None: {"items": [baseline("a"), baseline("b", retired="superseded")], "next_cursor": "c/1+2"},
        "c/1+2": {"items": [baseline("c")], "next_cursor": None},
    }

    def fake(req: Any, timeout: float) -> Resp:
        urls.append(req.full_url)
        cursor = urllib.parse.parse_qs(urllib.parse.urlparse(req.full_url).query).get("cursor", [None])[0]
        return Resp(200, json.dumps(pages[cursor]).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert main(["baseline-list", *BASE]) == 0
    out = capsys.readouterr().out
    assert [u.split("?")[1] for u in urls] == [
        "limit=100",
        "limit=100&cursor=c%2F1%2B2",
    ]  # the cursor is URL-encoded
    assert "a " in out and "c " in out and "superseded" not in out and "in use" in out
    assert main(["baseline-list", *BASE, "--all"]) == 0
    all_out = capsys.readouterr().out
    assert "RETIRED 2026-12-14 by boss: superseded" in all_out and all_out.count("in use") == 2


def test_an_empty_or_fully_retired_project_says_so(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EVALRY_TOKEN", "tok")
    body: dict[str, Any] = {"items": [], "next_cursor": None}
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout: Resp(200, json.dumps(body).encode()))
    assert main(["baseline-list", *BASE]) == 0 and capsys.readouterr().out.strip() == "No baselines."
    body["items"] = [baseline("a", retired="old")]
    assert main(["baseline-list", *BASE]) == 0 and "No baselines in use. Use --all" in capsys.readouterr().out


def test_an_api_refusal_or_plain_http_is_exit_2_with_the_reason(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EVALRY_TOKEN", "tok")

    def refuse(req: Any, timeout: float) -> Any:
        raise urllib.error.HTTPError(
            req.full_url, 409, "Conflict", Message(), io.BytesIO(b'{"error": "not graded by the platform"}')
        )

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    for cmd in (
        ["baseline-approve", *BASE, "--baseline-id", "b", "--run-id", "r"],
        ["baseline-retire", *BASE, "--baseline-id", "b", "--reason", "x"],
        ["baseline-list", *BASE],
    ):
        assert main(cmd) == 2 and "the API returned 409" in capsys.readouterr().err
    assert (
        main(["baseline-list", "--api", "http://example.com", "--project", "app"]) == 2
    )  # plain http is refused
    with pytest.raises(SystemExit):
        main(["baseline-retire", *BASE, "--baseline-id", "b"])  # a reason is required


# --- against the real API --------------------------------------------------------------------------------------------------------


@pytest.fixture
def api(env: Env, monkeypatch: pytest.MonkeyPatch) -> Env:
    """The CLI's HTTP calls answered by the real in-process API (routes, roles, error messages), with no network."""
    env.setup_project()

    def bridge(req: Any, timeout: float) -> Resp:
        r = env.client.request(
            req.get_method(), req.full_url.removeprefix(API), content=req.data,
            headers={"Authorization": req.get_header("Authorization"), "Content-Type": "application/json"},
        )  # fmt: skip
        if r.status_code >= 400:
            raise urllib.error.HTTPError(
                req.full_url, r.status_code, "error", Message(), io.BytesIO(r.content)
            )
        return Resp(r.status_code, r.content)

    monkeypatch.setattr(urllib.request, "urlopen", bridge)
    return env


def as_user(env: Env, who: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EVALRY_TOKEN", env.h(who)["Authorization"].removeprefix("Bearer "))


def test_the_commands_work_against_the_real_api_end_to_end(
    api: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    api.store.view(Principal("acme-author", "acme")).put_run("app", make_run("base", tasks(3)))
    as_user(api, "acme-approver", monkeypatch)
    assert (
        main(["baseline-approve", *BASE, "--baseline-id", "release-1", "--run-id", "base", "--note", "first"])
        == 0
    )
    assert (
        "approved: baseline 'release-1' is run base of suite 's1' (staging), approved by acme-approver"
        in capsys.readouterr().out
    )
    assert (
        main(["baseline-approve", *BASE, "--baseline-id", "release-1", "--run-id", "base", "--note", "first"])
        == 0
    )
    assert "already approved" in capsys.readouterr().out

    assert main(["baseline-list", *BASE]) == 0
    listed = capsys.readouterr().out
    assert "release-1" in listed and "acme-approver" in listed and "in use" in listed

    assert (
        main(["baseline-retire", *BASE, "--baseline-id", "release-1", "--reason", "the model changed"]) == 0
    )
    assert "retired: baseline 'release-1' by acme-approver" in capsys.readouterr().out
    assert main(["baseline-retire", *BASE, "--baseline-id", "release-1", "--reason", "another reason"]) == 2
    assert "cannot change" in capsys.readouterr().err
    assert main(["baseline-list", *BASE]) == 0 and "No baselines in use" in capsys.readouterr().out
    assert main(["baseline-list", *BASE, "--all"]) == 0 and "RETIRED" in capsys.readouterr().out


def test_the_real_api_refuses_what_the_cli_cannot_check(
    api: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    uploaded = api.client.post(
        "/v1/projects/app/runs", json=run_json("uploaded"), headers=api.h("acme-author")
    )
    assert uploaded.status_code == 201
    as_user(api, "acme-approver", monkeypatch)
    assert main(["baseline-approve", *BASE, "--baseline-id", "b", "--run-id", "uploaded"]) == 2
    assert (
        "not graded by the platform" in capsys.readouterr().err
    )  # an uploaded run is history, never a baseline
    assert (
        main(["baseline-approve", *BASE, "--baseline-id", "b", "--run-id", "nope"]) == 2
        and "was not found" in capsys.readouterr().err
    )
    assert (
        main(["baseline-retire", *BASE, "--baseline-id", "ghost", "--reason", "x"]) == 2
        and "was not found" in capsys.readouterr().err
    )
    as_user(api, "acme-author", monkeypatch)  # an author may read, not approve or retire
    assert (
        main(["baseline-approve", *BASE, "--baseline-id", "b", "--run-id", "uploaded"]) == 2
        and "403" in capsys.readouterr().err
    )
    assert (
        main(["baseline-retire", *BASE, "--baseline-id", "b", "--reason", "x"]) == 2
        and "403" in capsys.readouterr().err
    )
    assert main(["baseline-list", *BASE]) == 0 and "No baselines." in capsys.readouterr().out.splitlines()
