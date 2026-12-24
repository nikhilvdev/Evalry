"""``evalry api``: a command for every API operation, generated from the contract, and the requests they make."""

import argparse
import io
import json
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any, Self

import pytest

from evalry.api.contract import openapi_spec
from evalry.cli import main
from evalry.cli.commands.api import build_parser, command_name

API = "http://localhost:8000"


@pytest.fixture(scope="module")
def spec() -> dict[str, Any]:
    return openapi_spec()


class Resp:
    def __init__(self, status: int, body: Any) -> None:
        self.status, self._body = status, b"" if body is None else json.dumps(body).encode()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *a: object) -> None: ...

    def read(self) -> bytes:
        return self._body


class Server:
    """Stands in for urllib's opener and records the one request made."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, status: int = 200, body: Any = None, error: int | None = None
    ) -> None:
        self.seen: dict[str, Any] = {}
        self.status, self.body, self.error = status, body, error
        monkeypatch.setattr(urllib.request, "urlopen", self._open)

    def _open(self, req: Any, timeout: float) -> Resp:
        self.seen = {
            "url": req.full_url, "method": req.get_method(), "auth": req.get_header("Authorization"),
            "body": json.loads(req.data) if req.data else None,
        }  # fmt: skip
        if self.error:
            raise urllib.error.HTTPError(
                req.full_url, self.error, "x", Message(), io.BytesIO(json.dumps(self.body).encode())
            )
        return Resp(self.status, self.body)


def test_every_api_operation_has_a_command(spec: dict[str, Any]) -> None:
    operations = {op["operationId"] for item in spec["paths"].values() for op in item.values()}
    actions = [a for a in build_parser(spec)._actions if isinstance(a, argparse._SubParsersAction)]
    commands = set(actions[0].choices)
    assert commands == {command_name(o) for o in operations}, (
        "An API operation has no `evalry api` command (or the reverse). Commands are generated from the contract, so a name "
        "clash or an unsupported body type is the cause."
    )
    assert len(operations) > 50  # the contract is really being read


def test_names_are_readable_kebab_case() -> None:
    assert command_name("listDatasetItems") == "list-dataset-items"
    assert command_name("healthz") == "healthz"
    assert command_name("exportAudit") == "export-audit"


def test_path_parameters_are_arguments_query_parameters_are_flags_and_the_token_is_sent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EVALRY_TOKEN", "tok")
    server = Server(monkeypatch, body={"items": ["r1"], "next_cursor": None})
    assert main(["api", "list-runs", "my-app", "--limit", "5", "--cursor", "a b", "--api", API]) == 0
    assert server.seen["url"] == f"{API}/v1/projects/my-app/runs?limit=5&cursor=a+b"
    assert (server.seen["method"], server.seen["auth"], server.seen["body"]) == ("GET", "Bearer tok", None)
    out, err = capsys.readouterr()
    assert json.loads(out) == {"items": ["r1"], "next_cursor": None} and "HTTP 200" in err


def test_body_flags_are_typed_and_override_the_body_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EVALRY_TOKEN", "tok")
    server = Server(monkeypatch, status=201, body={"version": 1})
    file = tmp_path / "body.json"
    file.write_text(json.dumps({"code_days": 90, "reason": "from file"}))
    args = [
        "api",
        "set-retention",
        "app",
        "--body-file",
        str(file),
        "--reason",
        "case 42",
        "--hold",
        "true",
        "--api",
        API,
    ]
    assert main(args) == 0
    assert server.seen["method"] == "PUT" and server.seen["url"] == f"{API}/v1/projects/app/retention"
    assert server.seen["body"] == {
        "code_days": 90,
        "reason": "case 42",
        "hold": True,
    }  # flags win, types are real
    assert "HTTP 201" in capsys.readouterr().err
    assert main(["api", "set-retention", "app", "--code-days", "null", "--api", API]) == 0
    assert server.seen["body"] == {"code_days": None}  # null clears a nullable field


def test_a_path_parameter_cannot_escape_its_segment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EVALRY_TOKEN", "tok")
    server = Server(monkeypatch, body={})
    main(["api", "get-run", "app", "../../x?y=1", "--api", API])
    assert server.seen["url"] == f"{API}/v1/projects/app/runs/..%2F..%2Fx%3Fy%3D1"


def test_a_body_field_that_shares_a_name_with_a_path_parameter_does_not_clash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EVALRY_TOKEN", "tok")
    server = Server(monkeypatch, status=201, body={})
    args = [
        "api",
        "create-suite-from-dataset",
        "app",
        "s1",
        "--dataset-id",
        "ds",
        "--version",
        "v1",
        "--api",
        API,
    ]
    assert main(args) == 0
    assert server.seen["url"] == f"{API}/v1/projects/app/suites/s1/from-dataset"
    assert server.seen["body"] == {"dataset_id": "ds", "version": "v1"}


def test_the_api_url_can_come_from_the_environment_and_public_operations_need_no_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("EVALRY_TOKEN", raising=False)
    monkeypatch.setenv("EVALRY_API", API)
    server = Server(monkeypatch, body={"status": "ok"})
    assert main(["api", "healthz"]) == 0
    assert server.seen["auth"] is None and server.seen["url"] == f"{API}/healthz"


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["api", "list-runs", "app"], "pass --api URL or set EVALRY_API"),
        (["api", "list-runs", "app", "--api", API], "set EVALRY_TOKEN"),
        (["api", "list-runs", "app", "--api", "http://example.com"], "https"),
        (["api", "set-retention", "app", "--hold", "maybe", "--api", API], "--hold takes boolean"),
        (["api", "set-retention", "app", "--code-days", "x", "--api", API], "--code-days takes integer"),
        (["api", "set-retention", "app", "--body", "[1]", "--api", API], "must be a JSON object"),
        (["api", "set-retention", "app", "--body", "{", "--api", API], "not valid JSON"),
        (["api", "set-retention", "app", "--body-file", "/no/such/file", "--api", API], "No such file"),
    ],
)
def test_bad_input_is_refused_before_any_request_with_a_message_that_says_what_to_do(
    argv: list[str], message: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("EVALRY_API", raising=False)
    if "set EVALRY_TOKEN" not in message:
        monkeypatch.setenv("EVALRY_TOKEN", "tok")
    else:
        monkeypatch.delenv("EVALRY_TOKEN", raising=False)
    server = Server(monkeypatch)
    assert main(argv) == 2
    assert message in capsys.readouterr().err and server.seen == {}


def test_an_api_error_is_reported_with_its_status_and_exit_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EVALRY_TOKEN", "tok")
    Server(monkeypatch, error=409, body={"error": "Project is under a legal hold."})
    assert main(["api", "delete-project-content", "app", "--reason", "x", "--api", API]) == 2
    err = capsys.readouterr().err
    assert "the API returned 409" in err and "legal hold" in err


def test_an_empty_answer_prints_only_the_status(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EVALRY_TOKEN", "tok")
    Server(monkeypatch, status=204, body=None)
    assert main(["api", "revoke-role", "app", "bob", "--api", API]) == 0
    out, err = capsys.readouterr()
    assert out == "" and "HTTP 204" in err


def test_the_token_never_appears_in_output_or_as_a_flag(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EVALRY_TOKEN", "s3cret-token-value")
    Server(monkeypatch, error=401, body={"error": "bad token"})
    main(["api", "list-runs", "app", "--api", API])
    out, err = capsys.readouterr()
    assert "s3cret-token-value" not in out + err
    with pytest.raises(SystemExit):
        main(["api", "list-runs", "app", "--token", "x", "--api", API])


def test_api_with_no_operation_lists_them_and_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["api"]) == 2
    assert "list-runs" in capsys.readouterr().err
