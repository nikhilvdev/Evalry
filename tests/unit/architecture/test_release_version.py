"""The version lives in four places and the release workflow refuses a tag unless they agree. Checking here means a mismatch fails an
ordinary pull request, not the release job after the tag is already pushed (which is how v0.0.1.dev2 failed)."""

import re
import tomllib
from pathlib import Path

import evalry

ROOT = Path(__file__).resolve().parents[3]


def pyproject_version() -> str:
    return str(tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"])


def test_the_code_and_pyproject_report_the_same_version() -> None:
    assert evalry.__version__ == pyproject_version(), (
        "bump src/evalry/__init__.py and pyproject.toml together"
    )
    in_source = re.search(r'__version__ = "([^"]+)"', (ROOT / "src" / "evalry" / "__init__.py").read_text())
    assert (
        in_source and in_source.group(1) == pyproject_version()
    )  # the release workflow reads the file, not the import


def test_the_lockfile_records_the_projects_current_version() -> None:
    """CI installs with ``uv sync --locked``, which refuses a lockfile still naming the old version: run ``uv lock``."""
    packages = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    assert [p["version"] for p in packages if p["name"] == "evalry"] == [pyproject_version()]


def test_the_changelog_has_a_heading_for_this_version() -> None:
    """The release workflow greps for exactly this: a line starting with ``## <version> `` (a space follows the version)."""
    version = pyproject_version()
    assert re.search(rf"^## {re.escape(version)} ", (ROOT / "CHANGELOG.md").read_text(), re.MULTILINE), (
        f"CHANGELOG.md needs a '## {version} - ...' heading before this version can be tagged"
    )


def test_the_version_is_a_plain_pep_440_version_without_a_leading_v() -> None:
    """The tag is ``v`` plus the version, so the version itself must not start with one."""
    version = pyproject_version()
    assert re.fullmatch(r"\d+\.\d+\.\d+((a|b|rc)\d+)?(\.dev\d+)?", version), (
        f"{version!r} is not a plain PEP 440 version"
    )
