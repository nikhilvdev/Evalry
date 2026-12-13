"""``evalry suite-push``: validation before any network call, the request it makes, and how it reports the API's answer."""

import io
import json
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any, Self

import pytest

from evalry.cli import main

SUITE = Path(__file__).resolve().parents[3] / "suites" / "seed-python"


class Resp:
    def __init__(self, status: int, body: dict[str, str]) -> None:
        self.status, self._body = status, json.dumps(body).encode()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *a: object) -> None: ...

    def read(self) -> bytes:
        return self._body


def task_dir(tmp_path: Path, *ids: str) -> Path:
    for i in ids:
        (tmp_path / f"{i}.yaml").write_text(
            f"id: {i}\nlanguage: python\nprompt: Write f().\ntests: assert f() == 1\n"
        )
    return tmp_path


def push(tmp_path: Path, *extra: str) -> list[str]:
    return [
        "suite-push",
        str(tmp_path),
        "--api",
        "http://localhost:8000",
        "--project",
        "app",
        "--version",
        "v1",
        *extra,
    ]


def test_it_puts_the_validated_tasks_with_the_token_and_reports_whether_they_are_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    task_dir(tmp_path, "a", "b")
    seen: dict[str, Any] = {}
    status = [201]

    def fake_open(req: Any, timeout: float) -> Resp:
        seen.update(
            method=req.get_method(),
            url=req.full_url,
            auth=req.get_header("Authorization"),
            body=json.loads(req.data),
        )
        return Resp(status[0], {"suite_version": "v1", "content_hash": "ab" * 32})

    monkeypatch.setattr(urllib.request, "urlopen", fake_open)
    assert main(push(tmp_path)) == 2 and "EVALRY_TOKEN" in capsys.readouterr().err  # no token, no call
    assert seen == {}
    monkeypatch.setenv("EVALRY_TOKEN", "tok")
    assert main(push(tmp_path)) == 0
    out = capsys.readouterr().out
    assert out.startswith("stored: suite 'v1', 2 tasks, content hash abab")
    assert (seen["method"], seen["url"], seen["auth"]) == (
        "PUT",
        "http://localhost:8000/v1/projects/app/suites/v1",
        "Bearer tok",
    )
    assert [t["id"] for t in seen["body"]["tasks"]] == ["a", "b"] and seen["body"]["tasks"][0][
        "tests"
    ] == "assert f() == 1"
    status[0] = 200
    assert main(push(tmp_path)) == 0 and "already stored with this content" in capsys.readouterr().out


def test_bad_task_files_are_refused_before_any_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EVALRY_TOKEN", "tok")

    def no_network(*a: Any, **k: Any) -> Any:
        raise AssertionError("must not call the API")

    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    assert main(push(tmp_path)) == 2 and "No task YAML files" in capsys.readouterr().err  # an empty directory
    (tmp_path / "broken.yaml").write_text("id: x\nlanguage: python\n")  # no prompt or tests
    assert main(push(tmp_path)) == 2
    (tmp_path / "broken.yaml").unlink()
    task_dir(tmp_path, "a")
    (tmp_path / "copy.yaml").write_text((tmp_path / "a.yaml").read_text())
    assert main(push(tmp_path)) == 2 and "Duplicate task ids" in capsys.readouterr().err
    assert (
        main(["suite-push", str(tmp_path), "--api", "http://example.com", "--project", "p", "--version", "v"])
        == 2
    )  # plain http


def test_an_api_refusal_is_reported_with_its_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    task_dir(tmp_path, "a")
    monkeypatch.setenv("EVALRY_TOKEN", "tok")

    def conflict(req: Any, timeout: float) -> Any:
        raise urllib.error.HTTPError(
            req.full_url, 409, "Conflict", Message(), io.BytesIO(b'{"error": "Suite v1 already exists"}')
        )

    monkeypatch.setattr(urllib.request, "urlopen", conflict)
    assert main(push(tmp_path)) == 2
    assert "the API returned 409" in capsys.readouterr().err


def test_the_bundled_seed_suite_is_pushed_whole(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body: dict[str, Any] = {}

    def capture(req: Any, timeout: float) -> Resp:
        body.update(json.loads(req.data))
        return Resp(201, {"suite_version": "seed", "content_hash": "cd" * 32})

    monkeypatch.setattr(urllib.request, "urlopen", capture)
    monkeypatch.setenv("EVALRY_TOKEN", "tok")
    args = [
        "suite-push",
        str(SUITE),
        "--api",
        "http://localhost:8000",
        "--project",
        "app",
        "--version",
        "seed",
    ]
    assert main(args) == 0 and "107 tasks" in capsys.readouterr().out
    assert len(body["tasks"]) == 107 and all(t["reference"] for t in body["tasks"])
