"""Plugin loading with interface versions (plan §10, §17): a plugin declares the interface version it targets, and one that does
not fit this platform is refused at load time instead of failing later in a run.

A plugin is a Python package that registers an entry point in the ``evalry.plugins`` group. The entry point resolves to an
object with a ``manifest`` attribute (a ``PluginManifest`` or the same fields as a dict). Compatibility follows semantic
versioning: the major version must match, and the plugin may not need a newer minor than the platform provides.

What the platform consumes, by kind:

- ``generator``: the generator service serves it when ``EVALRY_GEN_PLUGIN=<name>`` is set (``generation.service.build_backend``).
  The plugin object needs ``create_generator(model, rates) -> Generator``, where ``Generator`` has
  ``generate(prompt, *, sample) -> Generation`` and ``Generation.model`` is the identifier the provider reports.
- ``grader``, ``language-profile``, ``source``, ``sink``: loaded and listed, not yet consumed. A grader would receive
  model-written code, which may run only inside the sandbox (CLAUDE.md rule 5); that needs the §10 plugin sandbox first.

shortcut: loading an entry point imports the plugin's module inside this process, so install only plugins you trust. The plan's
own-sandbox, declared-permissions model (§10) is not built; do it before accepting third-party plugins from other tenants.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from evalry.log import get_logger

log = get_logger("plugins")

ENTRY_POINT_GROUP = "evalry.plugins"
Kind = Literal["generator", "grader", "language-profile", "source", "sink"]
INTERFACE_VERSIONS: dict[str, str] = {
    "generator": "1.0", "grader": "1.0", "language-profile": "1.0", "source": "1.0", "sink": "1.0",
}  # fmt: skip


class PluginManifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,62}$")
    kind: Kind
    interface: str = Field(
        pattern=r"^\d+\.\d+$", description="The interface version the plugin targets, as MAJOR.MINOR."
    )


class EntryPoint(Protocol):
    name: str

    def load(self) -> Any: ...


@dataclass(frozen=True)
class Refusal:
    plugin: str
    reason: str


@dataclass
class Loaded:
    accepted: dict[tuple[str, str], Any] = field(default_factory=dict)  # (kind, name) -> the plugin object
    refused: list[Refusal] = field(default_factory=list)


def incompatibility(manifest: PluginManifest) -> str | None:
    """Why this plugin cannot run on this platform, or None if it can. Says what to do about it."""
    have = INTERFACE_VERSIONS[manifest.kind]
    want_major, want_minor = (int(x) for x in manifest.interface.split("."))
    have_major, have_minor = (int(x) for x in have.split("."))
    if want_major != have_major:
        return (
            f"it targets {manifest.kind} interface {manifest.interface} but this platform provides {have}; "
            "install a plugin release built for this platform version."
        )
    if want_minor > have_minor:
        return (
            f"it needs {manifest.kind} interface {manifest.interface} but this platform only provides {have}; "
            "upgrade Evalry or use an older plugin release."
        )
    return None


def load_plugins(points: Iterable[EntryPoint] | None = None) -> Loaded:
    """Load every plugin entry point; refuse (and log) any that fails to import, has no valid manifest, or does not fit."""
    result = Loaded()
    for point in entry_points(group=ENTRY_POINT_GROUP) if points is None else points:
        reason = _check(point, result)
        if reason:
            result.refused.append(Refusal(point.name, reason))
            log.error("plugin refused", plugin=point.name, reason=reason)
    return result


def _check(point: EntryPoint, result: Loaded) -> str | None:
    try:
        obj = point.load()
    except Exception as e:  # noqa: BLE001  # a plugin may raise anything while importing; one bad plugin must not stop the platform
        return f"it could not be imported ({type(e).__name__}); fix or uninstall the plugin."
    raw = getattr(obj, "manifest", None)
    try:
        manifest = raw if isinstance(raw, PluginManifest) else PluginManifest.model_validate(raw)
    except ValidationError as e:
        return f"it has no valid manifest ({e.errors()[0]['loc'] or 'missing'}); declare name, kind and interface version."
    if reason := incompatibility(manifest):
        return reason
    key = (manifest.kind, manifest.name)
    if key in result.accepted:
        return f"another plugin already registered {manifest.kind} {manifest.name!r}; rename one."
    result.accepted[key] = obj
    log.info("plugin loaded", plugin=manifest.name, kind=manifest.kind, interface=manifest.interface)
    return None
