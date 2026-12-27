import json
from typing import Any

import httpx
import pytest

from evalry.billing.cost import Rates
from evalry.judge.ollama import OllamaJudge

RATES = Rates(usd_per_mtok_in=0, usd_per_mtok_out=0)


def _judge(content: str, seen: list[dict[str, Any]]) -> OllamaJudge:
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={"model": "m:7b", "message": {"content": content}, "prompt_eval_count": 12, "eval_count": 3},
        )

    return OllamaJudge(
        "m:7b",
        "rubric",
        RATES,
        client=httpx.Client(transport=httpx.MockTransport(handler), base_url="http://x"),
    )


def test_verdict_and_pinned_request() -> None:
    seen: list[dict[str, Any]] = []
    v = _judge('{"score": 4, "rationale": "ok"}', seen).judge("task", "code", sample=0)
    assert (v.score, v.model, v.tokens_in, v.tokens_out) == (4, "m:7b", 12, 3)
    assert seen[0]["options"]["temperature"] == 0 and seen[0]["stream"] is False


@pytest.mark.parametrize("content", ["not json", '{"score": 9, "rationale": "x"}', '{"rationale": "x"}', ""])
def test_malformed_or_out_of_range_verdict_is_an_error_not_a_score(content: str) -> None:
    with pytest.raises(ValueError, match="invalid verdict"):
        _judge(content, []).judge("t", "c", sample=0)


def test_version_differs_from_the_anthropic_judge_for_the_same_name_and_rubric() -> None:
    from evalry.judge.base import judge_version

    assert _judge('{"score": 4, "rationale": "ok"}', []).version != judge_version("m:7b", "rubric")
