"""``python -m evalry.api.contract``: print this build's OpenAPI document."""

import sys

from evalry.api.contract import openapi_spec, render

sys.stdout.write(render(openapi_spec()))
