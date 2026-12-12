"""The ``evalry`` command line (plan §18): local runs, comparison and gating, the worker, node checks, reports and operator actions.

``parser`` builds the parser from ``commands`` (one module per area), and ``api_client`` is the one place the CLI calls the API.
"""

from evalry.cli.parser import main

__all__ = ["main"]
