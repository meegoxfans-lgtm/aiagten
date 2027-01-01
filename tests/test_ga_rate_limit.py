"""GA 评估器 429 自适应退避与节流测试（不调用真实模型）。"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import prompt_ga


def test_rate_limit_detection():
    assert prompt_ga.Evaluator._is_rate_limit(RuntimeError("Error code: 429 - rpm exhausted"))
    assert prompt_ga.Evaluator._is_rate_limit(RuntimeError("quota_exceeded_error"))
    assert not prompt_ga.Evaluator._is_rate_limit(RuntimeError("invalid api key"))


def test_backoff_retry_on_429():
    async def run():
        old = os.environ.get("PROMPT_GA_MIN_INTERVAL")
        os.environ["PROMPT_GA_MIN_INTERVAL"] = "0"
        os.environ["PROMPT_GA_RATE_RETRIES"] = "3"
        try:
            ev = prompt_ga.Evaluator("rule", [], concurrency=1)
            ev._max_retries = 3
            calls = []

            async def fake_chat(**kwargs):
                calls.append(1)
                if len(calls) <= 2:
                    raise RuntimeError("Error code: 429 - rpm exhausted")
                return "OK"

            resp = await ev._chat_with_retry(fake_chat, {})
            assert resp == "OK"
            assert len(calls) == 3
            assert ev.retries == 2 and ev.rate_limit_hits == 2
            assert ev._min_interval > ev._base_interval
        finally:
            if old is None:
                os.environ.pop("PROMPT_GA_MIN_INTERVAL", None)
            else:
                os.environ["PROMPT_GA_MIN_INTERVAL"] = old
            os.environ.pop("PROMPT_GA_RATE_RETRIES", None)

    asyncio.run(run())


def test_non_rate_limit_error_not_retried():
    async def run():
        os.environ["PROMPT_GA_MIN_INTERVAL"] = "0"
        try:
            ev = prompt_ga.Evaluator("rule", [], concurrency=1)
            calls = []

            async def fake_chat(**kwargs):
                calls.append(1)
                raise ValueError("bad request")

            try:
                await ev._chat_with_retry(fake_chat, {})
            except ValueError:
                pass
            else:
                raise AssertionError("应抛出 ValueError")
            assert len(calls) == 1 and ev.retries == 0
        finally:
            os.environ.pop("PROMPT_GA_MIN_INTERVAL", None)

    asyncio.run(run())
