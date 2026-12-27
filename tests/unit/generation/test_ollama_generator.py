import json
from typing import Any

import httpx
import pytest

from evalry.billing.cost import Rates
from evalry.generation.ollama import OllamaGenerator


def _gen(seen: list[dict[str, Any]]) -> OllamaGenerator:
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "model": "m:7b",
                "message": {"content": "def f(): pass"},
                "prompt_eval_count": 5,
                "eval_count": 4,
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://x")
    return OllamaGenerator("m:7b", Rates(usd_per_mtok_in=0, usd_per_mtok_out=0), client=client)


def test_generation_reports_the_server_model_and_seeds_by_sample() -> None:
    seen: list[dict[str, Any]] = []
    g = _gen(seen)
    out = g.generate("write f", sample=3)
    g.generate("write f", sample=4)
    assert (out.text, out.model, out.tokens_in, out.tokens_out) == ("def f(): pass", "m:7b", 5, 4)
    assert [r["options"]["seed"] for r in seen] == [3, 4]


def test_server_error_raises_not_empty_text() -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)), base_url="http://x")
    with pytest.raises(httpx.HTTPStatusError):
        OllamaGenerator("m", Rates(usd_per_mtok_in=0, usd_per_mtok_out=0), client=client).generate(
            "p", sample=0
        )
