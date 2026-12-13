"""Where things are in the repository, independent of how deep a test file sits."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "tests" / "golden"
DEPLOY = ROOT / "deploy"
