"""Open-model judge served by Ollama (or any server speaking its ``/api/chat``). Runs only inside the judge service.

Same rules as the Anthropic judge: the configured model, no fallback, schema-checked JSON validated again here. Temperature is
pinned to 0 so a local model scores the same input the same way. The judge version hashes the model *name*, not its weights:
re-pulling a tag can change the weights silently, so pin by digest (``name@sha256:...``) for anything that gates.
"""

import json

import httpx

from evalry.billing.cost import Rates
from evalry.judge.base import SCHEMA, SYSTEM, Verdict, judge_version, user_prompt

_BREVITY = "\n\nAnswer with JSON only. Keep the rationale to at most two short sentences."


class OllamaJudge:
    def __init__(
        self,
        model: str,
        rubric: str,
        rates: Rates,
        *,
        url: str = "http://127.0.0.1:11434",
        client: httpx.Client | None = None,
        timeout_s: float = 300,
    ) -> None:
        self._model, self._rubric, self._rates = model, rubric, rates
        self._version = judge_version(
            f"ollama:{model}", rubric + _BREVITY
        )  # the extra instruction is part of the judge
        self._client = client or httpx.Client(base_url=url, timeout=timeout_s)

    @property
    def version(self) -> str:
        return self._version

    def judge(self, prompt: str, code: str, *, sample: int) -> Verdict:
        resp = self._client.post(
            "/api/chat",
            json={
                "model": self._model,
                "stream": False,
                "format": SCHEMA,
                "options": {
                    "temperature": 0,
                    "seed": 0,
                    "num_predict": 800,
                },  # cap: a rambling rationale must not hang the job
                "messages": [
                    {"role": "system", "content": SYSTEM.format(rubric=self._rubric) + _BREVITY},
                    {"role": "user", "content": user_prompt(prompt, code)},
                ],
            },
        )
        resp.raise_for_status()
        try:
            data = resp.json()
            raw = json.loads(data["message"]["content"])
            t_in, t_out = int(data.get("prompt_eval_count", 0)), int(data.get("eval_count", 0))
            return Verdict(
                score=raw["score"], rationale=str(raw["rationale"]), model=str(data["model"]),
                judge_version=self._version, tokens_in=t_in, tokens_out=t_out,
                cost_usd=(t_in * self._rates.usd_per_mtok_in + t_out * self._rates.usd_per_mtok_out) / 1_000_000,
            )  # fmt: skip
        except (ValueError, KeyError, TypeError) as e:
            raise ValueError(
                f"The judge returned an invalid verdict ({type(e).__name__}); the job will be retried."
            ) from e
