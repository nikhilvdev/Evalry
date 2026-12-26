"""A generator plugin served by the generator service (``EVALRY_GEN_PLUGIN``): the only place a plugin is consumed so far."""

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from evalry.billing.cost import Rates
from evalry.generation.base import FakeGenerator, Generation
from evalry.generation.service import ConfigError, build_backend, create_generator_app, load_settings
from evalry.plugins import Loaded, Refusal, load_plugins

TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BASE = {
    "EVALRY_GEN_MODEL": "m-1", "EVALRY_GEN_USD_PER_MTOK_IN": "2", "EVALRY_GEN_USD_PER_MTOK_OUT": "10",
    "EVALRY_GEN_TOKEN": TOKEN,
}  # fmt: skip


def plugin(create: Any = None, name: str = "acme-gen") -> Any:
    return SimpleNamespace(
        manifest={"name": name, "kind": "generator", "interface": "1.0"}, create_generator=create
    )


def serve(
    monkeypatch: pytest.MonkeyPatch,
    accepted: dict[tuple[str, str], Any],
    refused: list[Refusal] | None = None,
) -> None:
    monkeypatch.setattr(
        "evalry.generation.service.load_plugins", lambda: Loaded(accepted=accepted, refused=refused or [])
    )


def test_the_plugin_setting_is_optional_and_read_from_the_environment() -> None:
    assert load_settings(BASE).plugin is None
    assert load_settings({**BASE, "EVALRY_GEN_PLUGIN": "acme-gen"}).plugin == "acme-gen"


def test_the_plugin_gets_the_configured_model_and_rates_and_there_is_no_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, Rates]] = []

    def create(model: str, rates: Rates) -> FakeGenerator:
        seen.append((model, rates))
        return FakeGenerator(["def f(): pass"], model="acme-model-9")

    serve(monkeypatch, {("generator", "acme-gen"): plugin(create)})
    generator, agent = build_backend(load_settings({**BASE, "EVALRY_GEN_PLUGIN": "acme-gen"}))
    assert seen == [("m-1", Rates(usd_per_mtok_in=2.0, usd_per_mtok_out=10.0))]
    assert agent is None
    assert (
        generator.generate("write f", sample=0).model == "acme-model-9"
    )  # the plugin's own identifier is kept


def test_an_unknown_or_refused_plugin_stops_startup_and_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    serve(
        monkeypatch,
        {},
        [Refusal("old-gen", "it targets generator interface 2.0 but this platform provides 1.0")],
    )
    with pytest.raises(ConfigError) as e:
        build_backend(load_settings({**BASE, "EVALRY_GEN_PLUGIN": "old-gen"}))
    msg = str(e.value)
    assert (
        "'old-gen'" in msg and "accepted: none" in msg and "interface 2.0" in msg and "evalry plugins" in msg
    )


def test_a_plugin_without_a_factory_or_with_a_bad_one_is_refused_at_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = load_settings({**BASE, "EVALRY_GEN_PLUGIN": "acme-gen"})
    serve(monkeypatch, {("generator", "acme-gen"): plugin(None)})
    with pytest.raises(ConfigError, match="create_generator"):
        build_backend(s)
    serve(monkeypatch, {("generator", "acme-gen"): plugin(lambda m, r: object())})
    with pytest.raises(ConfigError, match="no generate"):
        build_backend(s)


def test_without_the_setting_nothing_is_loaded_and_anthropic_stays_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom() -> Loaded:
        raise AssertionError("plugins must not be loaded when none is requested")

    monkeypatch.setattr("evalry.generation.service.load_plugins", boom)
    monkeypatch.setattr(
        "evalry.generation.service.AnthropicGenerator", lambda m, r: FakeGenerator([], model=m)
    )
    monkeypatch.setattr("evalry.generation.service.AnthropicAgent", lambda m, r: "agent")
    generator, agent = build_backend(load_settings(BASE))
    assert isinstance(generator, FakeGenerator) and agent is not None


def test_the_service_gates_classified_data_before_the_plugin_sees_it_and_never_echoes_its_errors() -> None:
    calls: list[str] = []

    class Backend:
        def generate(self, prompt: str, *, sample: int) -> Generation:
            calls.append(prompt)
            if "boom" in prompt:
                raise RuntimeError("provider key sk-secret and the prompt leaked here")
            return Generation(text="ok", model="acme-model-9")

    client = TestClient(
        create_generator_app(Backend(), token=TOKEN, allowed=frozenset({"public"}), agent=None)
    )
    restricted = client.post(
        "/v1/generate", headers=AUTH, json={"prompt": "x", "sample": 0, "sensitivity": "restricted"}
    )
    assert restricted.status_code == 403 and calls == []  # refused before the plugin was called
    ok = client.post(
        "/v1/generate", headers=AUTH, json={"prompt": "hi", "sample": 0, "sensitivity": "public"}
    )
    assert ok.status_code == 200 and ok.json()["model"] == "acme-model-9"
    bad = client.post(
        "/v1/generate", headers=AUTH, json={"prompt": "boom", "sample": 0, "sensitivity": "public"}
    )
    assert bad.status_code == 502 and "sk-secret" not in bad.text and "prompt" not in bad.text
    assert (
        client.post(
            "/v1/agent-step",
            headers=AUTH,
            json={"system": "s", "messages": [{"role": "user", "content": "x"}]},
        ).status_code
        == 501
    )


def test_a_real_entry_point_plugin_goes_through_the_loader_into_the_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Point:
        name = "acme"

        def load(self) -> Any:
            return plugin(lambda m, r: FakeGenerator(["x"], model="from-entry-point"))

    monkeypatch.setattr("evalry.generation.service.load_plugins", lambda: load_plugins([Point()]))
    generator, _ = build_backend(load_settings({**BASE, "EVALRY_GEN_PLUGIN": "acme-gen"}))
    assert generator.generate("p", sample=0).model == "from-entry-point"


def test_the_service_process_exits_2_when_the_named_plugin_is_unusable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from evalry.generation.service import main

    serve(monkeypatch, {})
    for k, v in {**BASE, "EVALRY_GEN_PLUGIN": "missing"}.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(SystemExit) as e:
        main()
    assert e.value.code == 2
