"""The routers, one module per area. ``ROUTERS`` is the order they are registered in (and so the order of the OpenAPI paths)."""

from fastapi import APIRouter

from evalry.api.routers import (
    baselines,
    datasets,
    gates,
    health,
    judges,
    labeling,
    monitoring,
    projects,
    runs,
    suites,
)

ROUTERS: list[APIRouter] = [
    health.router,
    projects.router,
    runs.router,
    suites.router,
    baselines.router,
    datasets.router,
    judges.router,
    labeling.router,
    gates.router,
    monitoring.router,
]
