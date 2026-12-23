import pytest
from logquill import ConsoleTransport

from evalry.log import build_transports


def test_console_only_by_default() -> None:
    assert [type(t) for t in build_transports({})] == [ConsoleTransport]


def test_otlp_endpoint_adds_a_logs_exporter() -> None:
    pytest.importorskip("opentelemetry.sdk")
    names = [type(t).__name__ for t in build_transports({"EVALRY_OTLP_ENDPOINT": "http://localhost:4318"})]
    assert names == ["ConsoleTransport", "OTelLogsTransport"]


def test_otlp_endpoint_without_the_otel_extra_fails_loudly() -> None:
    try:
        import opentelemetry.sdk  # type: ignore[import-not-found,unused-ignore]  # noqa: F401
    except ImportError:
        with pytest.raises(RuntimeError, match=r"logquill\[otel\]"):
            build_transports({"EVALRY_OTLP_ENDPOINT": "http://localhost:4318"})
    else:
        pytest.skip("otel extra installed")
