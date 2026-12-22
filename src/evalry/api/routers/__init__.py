"""The routers, one module per area. ``ROUTERS`` is the order they are registered in (and so the order of the OpenAPI paths)."""

from fastapi import APIRouter

from evalry.api.routers import (
    audit,
    baselines,
    datasets,
    gates,
    health,
    judges,
    labeling,
    monitoring,
    projects,
    retention,
    runs,
    saml,
    suites,
    worker_keys,
)

ROUTERS: list[APIRouter] = [
    health.router,
    projects.router,
    runs.router,
    suites.router,
    baselines.router,
    worker_keys.router,
    retention.router,
    saml.router,
    audit.router,
    datasets.router,
    judges.router,
    labeling.router,
    gates.router,
    monitoring.router,
]
