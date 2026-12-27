"""Open-model generator served by Ollama (or any server speaking its ``/api/chat``). Runs only inside the generator service.

Same rules as the Anthropic generator: the configured model, no fallback. The seed is the sample index, so a sample is a
reproducible draw and different samples differ. ``Generation.model`` is the name the server reports; Ollama tags are not
content-addressed, so pin by digest (``name@sha256:...``) for anything that gates.
"""

import httpx

from evalry.billing.cost import Rates
from evalry.generation.base import Generation


class OllamaGenerator:
    def __init__(
        self,
        model: str,
        rates: Rates,
        *,
        url: str = "http://127.0.0.1:11434",
        client: httpx.Client | None = None,
        timeout_s: float = 600,
        max_tokens: int = 3000,
    ) -> None:
        self._model, self._rates, self._max_tokens = model, rates, max_tokens
        self._client = client or httpx.Client(base_url=url, timeout=timeout_s)

    def generate(self, prompt: str, *, sample: int) -> Generation:
        resp = self._client.post(
            "/api/chat",
            json={
                "model": self._model,
                "stream": False,
                "options": {"seed": sample, "num_predict": self._max_tokens},
                "messages": [{"role": "user", "content": prompt}],
            },
        )
        resp.raise_for_status()
        data = resp.json()
        t_in, t_out = int(data.get("prompt_eval_count", 0)), int(data.get("eval_count", 0))
        cost = (t_in * self._rates.usd_per_mtok_in + t_out * self._rates.usd_per_mtok_out) / 1_000_000
        return Generation(
            text=str(data["message"]["content"]),
            model=str(data["model"]),
            tokens_in=t_in,
            tokens_out=t_out,
            cost_usd=cost,
        )
