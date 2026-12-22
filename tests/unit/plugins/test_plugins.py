from types import SimpleNamespace
from typing import Any

import pytest

from evalry.plugins import INTERFACE_VERSIONS, PluginManifest, incompatibility, load_plugins


class Point:
    def __init__(self, name: str, obj: Any = None, error: Exception | None = None) -> None:
        self.name, self._obj, self._error = name, obj, error

    def load(self) -> Any:
        if self._error:
            raise self._error
        return self._obj


def plugin(name: str = "p", kind: str = "generator", interface: str = "1.0") -> Any:
    return SimpleNamespace(manifest={"name": name, "kind": kind, "interface": interface})


def test_a_plugin_for_this_interface_version_is_accepted() -> None:
    got = load_plugins([Point("a", plugin("claude-gen"))])
    assert list(got.accepted) == [("generator", "claude-gen")] and got.refused == []


@pytest.mark.parametrize(
    ("interface", "fragment"), [("2.0", "provides 1.0"), ("0.9", "provides 1.0"), ("1.1", "upgrade Evalry")]
)
def test_a_plugin_for_another_major_or_a_newer_minor_is_refused_with_what_to_do(
    interface: str, fragment: str
) -> None:
    got = load_plugins([Point("a", plugin(interface=interface))])
    assert got.accepted == {} and fragment in got.refused[0].reason


def test_an_older_minor_still_works_on_a_newer_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(INTERFACE_VERSIONS, "grader", "1.3")
    assert incompatibility(PluginManifest(name="g", kind="grader", interface="1.1")) is None
    assert incompatibility(PluginManifest(name="g", kind="grader", interface="1.4")) is not None


@pytest.mark.parametrize(
    "obj",
    [
        SimpleNamespace(),
        plugin(kind="nope"),
        plugin(interface="one"),
        SimpleNamespace(manifest={"name": "x"}),
    ],
)
def test_a_plugin_without_a_valid_manifest_is_refused(obj: Any) -> None:
    got = load_plugins([Point("a", obj)])
    assert got.accepted == {} and "manifest" in got.refused[0].reason


def test_a_plugin_that_fails_to_import_is_refused_and_does_not_stop_the_others() -> None:
    got = load_plugins([Point("bad", error=ImportError("secret path /x")), Point("ok", plugin("good"))])
    assert list(got.accepted) == [("generator", "good")]
    assert "ImportError" in got.refused[0].reason and "secret path" not in got.refused[0].reason


def test_a_second_plugin_with_the_same_kind_and_name_is_refused() -> None:
    got = load_plugins([Point("a", plugin("same")), Point("b", plugin("same"))])
    assert len(got.accepted) == 1 and got.refused[0].plugin == "b"
