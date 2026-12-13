"""``dataset-from-tasks``, ``dataset-check``, ``dataset-push`` and ``dataset-move``: the steps from task files to an approver."""

import io
import json
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any, Self

import pytest

from evalry.cli import main
from evalry.datasets.checks import SandboxUnavailable

AUTHOR = [
    "--source",
    "unit tests",
    "--author",
    "tester",
    "--licence",
    "MIT",
    "--synthetic",
    "--created",
    "2026-12-13",
]
CARD = (
    "4111" + "1111" + "1111" + "1111"
)  # a public test card number, split so no scanner trips over this source file


def task_dir(root: Path, n: int = 5, extra_test: str = "") -> Path:
    """n different tasks (the duplicates check rightly rejects identical ones); ``extra_test`` is one more line for every test."""
    d = root / "tasks"
    d.mkdir(exist_ok=True)
    words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet"]
    for i in range(n):
        name = f"{words[i % len(words)]}{i}"
        tests = f"assert {name}() == {i}\nassert {name}() != {i + 1}" + (
            f"\n{extra_test}" if extra_test else ""
        )
        (d / f"{name}.yaml").write_text(
            f"id: {name}\nlanguage: python\nprompt: Write {name}() returning the number {i}, which is {words[(i * 3) % 10]} to a {words[(i * 7) % 10]}.\n"
            f"reference: |\n  def {name}():\n      return {i}\ntests: |\n"
            + "".join(f"  {line}\n" for line in tests.splitlines())
        )
    return d


def dataset_file(tmp_path: Path, **kw: Any) -> Path:
    out = tmp_path / "ds.json"
    assert main(["dataset-from-tasks", str(task_dir(tmp_path, **kw)), "--out", str(out), *AUTHOR]) == 0
    return out


class Resp:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status, self._body = status, json.dumps(body).encode()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *a: object) -> None: ...

    def read(self) -> bytes:
        return self._body


# --- dataset-from-tasks ------------------------------------------------------------------------------------------------


def test_tasks_become_a_dataset_file_with_provenance_a_stub_and_a_stable_split(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = dataset_file(tmp_path, n=40)
    body = json.loads(out.read_text())
    assert len(body["items"]) == 40 and "wrote" in capsys.readouterr().out
    item = body["items"][0]
    assert item["provenance"] == {
        "source": "unit tests",
        "author": "tester",
        "licence": "MIT",
        "created": "2026-12-13",
        "synthetic": True,
        "sensitivity": "internal",
    }
    assert item["content"]["stub"].endswith("(*args, **kwargs):\n    return None")
    assert item["tags"] == ["language:python"]
    assert {i["split"] for i in body["items"]} == {"dev", "validation", "held_out"}
    again = tmp_path / "again.json"
    main(["dataset-from-tasks", str(tmp_path / "tasks"), "--out", str(again), *AUTHOR])
    assert again.read_text() == out.read_text()  # the same tasks always give the same file


def test_bad_options_and_task_directories_are_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    d, out = task_dir(tmp_path), str(tmp_path / "o.json")
    assert main(["dataset-from-tasks", str(d), "--out", out, *AUTHOR, "--held-out-share", "0.95"]) == 2
    assert "Shares must be" in capsys.readouterr().err
    assert (
        main(
            [
                "dataset-from-tasks",
                str(d),
                "--out",
                out,
                "--source",
                "s",
                "--author",
                "a",
                "--licence",
                "MIT",
                "--created",
                "13/12/2026",
            ]
        )
        == 2
    )
    assert main(["dataset-from-tasks", str(tmp_path / "nothing"), "--out", out, *AUTHOR]) == 2
    assert (
        main(
            ["dataset-from-tasks", str(d), "--out", out, "--source", "", "--author", "a", "--licence", "MIT"]
        )
        == 2
    )  # empty provenance
    assert not Path(out).exists()


# --- dataset-check ----------------------------------------------------------------------------------------------------------


def test_a_clean_file_passes_locally_with_the_sandbox_check_pending(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["dataset-check", str(dataset_file(tmp_path))]) == 0
    out = capsys.readouterr().out
    assert (
        "Checked 5 items" in out
        and "secrets_pii            passed" in out
        and "reference_validation   not_run" in out
    )
    assert "Nothing blocks approval. The sandbox check still has to run" in out


def test_a_card_number_blocks_approval_and_is_reported_by_place_never_echoed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["dataset-check", str(dataset_file(tmp_path, extra_test=f"assert {CARD} > 0"))]) == 1
    out = capsys.readouterr().out
    assert "secrets_pii            failed" in out and "payment card number in content.tests, line 3" in out
    assert "Blocks approval:" in out and "secrets_pii failed with 5 errors" in out
    assert CARD not in out


def test_an_invalid_file_is_reported_without_echoing_its_content(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "id": "x",
                        "split": "dev",
                        "content": {"kind": "code_task", "prompt": "SECRET-PROMPT-TEXT"},
                    }
                ]
            }
        )
    )
    assert main(["dataset-check", str(bad)]) == 2
    err = capsys.readouterr().err
    assert "not a valid dataset file" in err and "provenance" in err and "SECRET-PROMPT-TEXT" not in err
    assert main(["dataset-check", str(tmp_path / "missing.json")]) == 2
    dup = json.loads(dataset_file(tmp_path).read_text())
    dup["items"].append(dup["items"][0])
    bad.write_text(json.dumps(dup))
    assert main(["dataset-check", str(bad)]) == 2 and "Item ids must be unique" in capsys.readouterr().err


def test_with_the_sandbox_a_failing_reference_blocks_and_an_unavailable_sandbox_is_not_a_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ds = dataset_file(tmp_path, n=3)
    target = "evalry.cli.commands.dataset_authoring.sandbox_runner"
    monkeypatch.setattr(
        target, lambda timeout: lambda code, tests: "return None" not in code
    )  # references pass, stubs fail
    assert (
        main(["dataset-check", str(ds), "--sandbox"]) == 0
        and "reference_validation   passed" in capsys.readouterr().out
    )
    monkeypatch.setattr(
        target, lambda timeout: lambda code, tests: False
    )  # everything fails, but the canary does too
    assert (
        main(["dataset-check", str(ds), "--sandbox"]) == 2
        and "Nothing was checked" in capsys.readouterr().err
    )
    calls: list[str] = []

    def runner(timeout: float) -> Any:
        def run(code: str, tests: str) -> bool:
            calls.append(code)
            return (
                "return None" in code or len(calls) == 1
            )  # the canary passes; then references fail and stubs pass

        return run

    monkeypatch.setattr(target, runner)
    assert main(["dataset-check", str(ds), "--sandbox"]) == 1
    out = capsys.readouterr().out
    assert "the reference solution fails its own tests" in out and "the stub passes the tests" in out

    def down(timeout: float) -> Any:
        def run(code: str, tests: str) -> bool:
            raise SandboxUnavailable("Docker is not running")

        return run

    monkeypatch.setattr(target, down)
    assert (
        main(["dataset-check", str(ds), "--sandbox"]) == 2
        and "Docker is not running" in capsys.readouterr().err
    )


# --- dataset-push and dataset-move ----------------------------------------------------------------------------------------


def push_args(file: Path, api: str = "http://localhost:8000") -> list[str]:
    return [
        "dataset-push",
        str(file),
        "--api",
        api,
        "--project",
        "app",
        "--dataset-id",
        "ds",
        "--version",
        "v1",
    ]


def test_push_sends_the_items_and_says_what_has_to_happen_before_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ds = dataset_file(tmp_path)
    seen: dict[str, Any] = {}
    status = [201]

    def fake_open(req: Any, timeout: float) -> Resp:
        seen.update(
            method=req.get_method(),
            url=req.full_url,
            auth=req.get_header("Authorization"),
            body=json.loads(req.data),
        )
        blockers = [
            "reference_validation did not run: a worker with the sandbox runs it (evalry dataset-validate); the version cannot be approved until it has"
        ]
        return Resp(
            status[0], {"content_hash": "ab" * 32, "state": "draft", "errors": 0, "blockers": blockers}
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_open)
    assert main(push_args(ds)) == 2 and "EVALRY_TOKEN" in capsys.readouterr().err
    monkeypatch.setenv("EVALRY_TOKEN", "tok")
    assert main(push_args(ds)) == 0
    out = capsys.readouterr().out
    assert (seen["method"], seen["url"], seen["auth"]) == (
        "PUT",
        "http://localhost:8000/v1/projects/app/datasets/ds/versions/v1",
        "Bearer tok",
    )
    assert len(seen["body"]["items"]) == 5 and seen["body"]["items"][0]["provenance"]["licence"] == "MIT"
    assert out.startswith("stored: ds@v1, 5 items") and "Cannot be approved yet:" in out
    assert "1. an operator's `evalry dataset-validate` has run" in out and "3. an approver approves it" in out
    status[0] = 200
    assert main(push_args(ds)) == 0 and "already stored with this content" in capsys.readouterr().out


def test_push_refuses_bad_files_and_plain_http_before_any_request_and_reports_api_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EVALRY_TOKEN", "tok")
    ds = dataset_file(tmp_path)
    calls: list[Any] = []

    def refuse(req: Any, timeout: float) -> Any:
        calls.append(req)
        raise urllib.error.HTTPError(
            req.full_url, 409, "Conflict", Message(), io.BytesIO(b'{"error": "different content"}')
        )

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    assert main(push_args(ds, api="http://example.com")) == 2 and calls == []  # plain http is refused locally
    dup = json.loads(ds.read_text())
    dup["items"].append(dup["items"][0])
    bad = tmp_path / "dup.json"
    bad.write_text(json.dumps(dup))
    assert main(push_args(bad)) == 2 and calls == [] and "Item ids must be unique" in capsys.readouterr().err
    assert main(push_args(ds)) == 2 and len(calls) == 1
    assert "the API returned 409" in capsys.readouterr().err


def test_move_posts_the_new_state_and_reports_a_refused_approval(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EVALRY_TOKEN", "tok")
    seen: dict[str, Any] = {}

    def fake_open(req: Any, timeout: float) -> Resp:
        seen.update(method=req.get_method(), url=req.full_url, body=json.loads(req.data))
        return Resp(200, {"state": "approved", "content_hash": "cd" * 32, "item_count": 3})

    monkeypatch.setattr(urllib.request, "urlopen", fake_open)
    args = [
        "dataset-move",
        "--api",
        "http://localhost:8000",
        "--project",
        "app",
        "--dataset-id",
        "ds",
        "--version",
        "v1",
    ]
    assert main([*args, "--to", "approved", "--note", "reviewed"]) == 0
    assert seen == {
        "method": "POST",
        "url": "http://localhost:8000/v1/projects/app/datasets/ds/versions/v1/state",
        "body": {"to": "approved", "note": "reviewed"},
    }
    assert "ds@v1 is now approved" in capsys.readouterr().out

    def blocked(req: Any, timeout: float) -> Any:
        raise urllib.error.HTTPError(
            req.full_url,
            409,
            "Conflict",
            Message(),
            io.BytesIO(b'{"error": "approval is blocked by: secrets_pii"}'),
        )

    monkeypatch.setattr(urllib.request, "urlopen", blocked)
    assert main([*args, "--to", "approved"]) == 2 and "blocked by: secrets_pii" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main([*args, "--to", "deleted"])  # not a state
