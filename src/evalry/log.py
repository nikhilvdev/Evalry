"""Single entry point for logging; all Evalry code logs through LogQuill (see CLAUDE.md)."""

import importlib.util
import os
from collections.abc import Mapping

from logquill import (
    ConsoleTransport,
    Level,
    Logger,
    OTelLogsTransport,
    PIIRedactPlugin,
    RedactPlugin,
    Transport,
)


def build_transports(env: Mapping[str, str] | None = None) -> list[Transport]:
    """Console always; add an OTLP logs exporter when ``EVALRY_OTLP_ENDPOINT`` is set (staging, production, §11).

    Raises if the endpoint is set but ``logquill[otel]`` is not installed: shipping nothing silently would
    leave staging and production without the audit-adjacent logs the operator believes they have.
    """
    env = os.environ if env is None else env
    transports: list[Transport] = [ConsoleTransport()]
    endpoint = env.get("EVALRY_OTLP_ENDPOINT")
    if endpoint:
        # LogQuill imports OpenTelemetry lazily, so construction would succeed and the first emit would fail later.
        if importlib.util.find_spec("opentelemetry.sdk") is None:
            raise RuntimeError(
                "EVALRY_OTLP_ENDPOINT is set but OpenTelemetry is not installed; run `pip install 'logquill[otel]'`."
            )
        transports.append(
            OTelLogsTransport(endpoint=endpoint, service_name=env.get("EVALRY_SERVICE_NAME", "evalry"))
        )
    return transports


_root = Logger("evalry", level=Level.INFO, transports=build_transports())


def get_logger(component: str) -> Logger:
    """Return ``evalry.<component>`` with redaction on.

    LogQuill children share the parent's transports but not its plugins, so redaction must be attached to
    every child or secrets reach the transport in plain text. Bind run/tenant context with ``logquill.bind_context``.
    """
    return _root.child(component).use(RedactPlugin()).use(PIIRedactPlugin())
