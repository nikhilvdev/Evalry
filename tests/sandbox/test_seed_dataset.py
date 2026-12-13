"""The seed dataset checked end to end with the real sandbox, through the same command a person runs. Opt-in (about a minute):
set EVALRY_SEED_FULL=1. Needs Docker."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from evalry.cli import main

pytestmark = [
    pytest.mark.skipif(
        shutil.which("docker") is None
        or subprocess.run(["docker", "info"], check=False, capture_output=True).returncode != 0,
        reason="Docker is not available",
    ),
    pytest.mark.skipif(
        os.environ.get("EVALRY_SEED_FULL") != "1", reason="set EVALRY_SEED_FULL=1 (takes about a minute)"
    ),
]

SEED = Path(__file__).resolve().parents[2] / "suites" / "seed-python"


def test_every_seed_reference_passes_and_every_stub_fails_and_nothing_blocks_approval(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "seed-dataset.json"
    convert = [
        "dataset-from-tasks",
        str(SEED),
        "--out",
        str(out),
        "--source",
        "evalry seed suite",
        "--author",
        "maintainers",
    ]
    assert main([*convert, "--licence", "Apache-2.0", "--synthetic"]) == 0
    capsys.readouterr()
    assert main(["dataset-check", str(out), "--sandbox", "--timeout", "20"]) == 0
    text = capsys.readouterr().out
    assert (
        "reference_validation   passed" in text
        and "secrets_pii            passed" in text
        and "duplicates             passed" in text
    )
    assert "Nothing blocks approval." in text and "The sandbox check still has to run" not in text
