"""Local-model smoke load for Chat and PA; no workspace database or cloud calls."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import aclosing, closing
from contextvars import ContextVar
import json
import math
import os
from pathlib import Path
import statistics
import tempfile
import time
from urllib.parse import urlparse

CHAT_COUNT = 6
SIGNAL_COUNT = 72


def distribution(values: list[float]) -> dict:
    ordered = sorted(values)
    return {"n": len(ordered), "p50": round(statistics.median(ordered), 1) if ordered else None,
            "p95": round(ordered[math.ceil(len(ordered) * .95) - 1], 1) if ordered else None}


async def run(args, root: Path) -> dict:
    # Override settings before project imports; do not load production overlays or databases.
    os.environ.update(
        DB_PATH=str(root / "assistant.db"), TASK_DB_PATH=str(root / "tasks.sqlite3"),
        HARNESS_DB_PATH=str(root / "harness.sqlite3"), MODEL_GATE_DB_PATH=str(root / "gate.sqlite3"),
        RDM_DATA_DIR=str(root / "rdm"), WORKFLOW_DATA_DIR=str(root / "workflow"),
        HARNESS_USE_LLM="1", HARNESS_DAILY_CALL_BUDGET="20", MODEL_MAX_CONCURRENCY=str(args.concurrency),
        DEEPSEEK_API_KEY="local-benchmark", DEEPSEEK_API_BASE=args.base, DEEPSEEK_MODEL=args.model,
        AGENT_RDM_ENABLED="0", AGENT_WORKFLOW_ENABLED="0", DISABLE_THINKING="1",
    )
    import deepseek
    import harness
    import httpx
    import tools  # register real Chat tools
    from chat_service import ChatService
    from openai import AsyncOpenAI

    # Ignore a previous UI model selection; never fall back to its provider.
    deepseek.API_KEY, deepseek.API_BASE, deepseek.MODEL = "local-benchmark", args.base, args.model
    deepseek.DISABLE_THINKING = True
    harness.BATCH_WINDOW_SECONDS = .4
    lane = ContextVar("benchmark_lane", default="pa")
    requests: dict[str, int] = {"chat": 0, "pa": 0}
    statuses: dict[int, int] = {}
    model_timings = []
    chat_samples = {}

    async def on_request(request):
        tag = lane.get()
        requests['pa' if tag == 'pa' else 'chat'] += 1
        request.extensions['benchmark_start'] = time.perf_counter()
        if tag != 'pa':
            chat_samples[tag].setdefault('first_model_ms', (time.perf_counter() - chat_samples[tag]['start']) * 1000)

    async def on_response(response):
        statuses[response.status_code] = statuses.get(response.status_code, 0) + 1
        if lane.get() != 'pa':
            model_timings.append((time.perf_counter() - response.request.extensions['benchmark_start']) * 1000)

    client = AsyncOpenAI(api_key="local-benchmark", base_url=args.base, timeout=25, max_retries=0,
                         http_client=httpx.AsyncClient(trust_env=False, event_hooks={"request": [on_request], "response": [on_response]}))
    deepseek._client = client
    service = ChatService()
    alert_times: dict[str, float] = {}
    sent: dict[str, float] = {}
    alerts = set()
    peak_pending = 0
    publish = harness._publish_stream

    async def observe(kind, data):
        await publish(kind, data)
        if kind == "tell_now":
            event_id = data["event_id"]
            alerts.add(event_id)
            if event_id in sent:
                alert_times[event_id] = (time.perf_counter() - sent[event_id]) * 1000

    harness._publish_stream = observe
    harness.create_rule_record("忽略压测噪音", "ignore", ["压测噪音"])

    async def push(i: int):
        nonlocal peak_pending
        urgent = i in (19, 37, 55)
        identity = f"bench-{i}"
        prefix = "紧急：合成巡检异常" if urgent else ("压测噪音" if i % 3 == 0 else "合成周报待归纳")
        if urgent:
            sent[identity] = time.perf_counter()
        result = await harness.add_signal(harness.SignalInput(
            source="camera" if urgent else "mail", modality="image" if urgent else "text",
            event_type="frame_summary" if urgent else "notification", content=f"{prefix} #{i}",
            priority=3 if urgent else 2, session_id="synthetic", event_id=identity))
        if not result.get("signalStored"):
            raise RuntimeError("Synthetic signal rejected")
        peak_pending = max(peak_pending, result["queued"])

    async def produce():
        loop = asyncio.get_running_loop()
        start = loop.time()
        for i in range(8, SIGNAL_COUNT):
            await asyncio.sleep(max(0, start + (i - 8) * .12 - loop.time()))
            await push(i)

    async def chat(i: int):
        await asyncio.sleep(i * .6)
        token = lane.set(f"chat-{i}")
        start = time.perf_counter()
        sample = chat_samples[lane.get()] = {"start": start}
        first = None
        error = False
        done = False
        try:
            async with asyncio.timeout(35):
                async with aclosing(service.stream_chat({"messages": [{"role": "user", "content":
                    f"请用一句不超过十个字的中文问候语打招呼，不使用工具。样本{i + 1}。"}]})) as stream:
                    async for chunk in stream:
                        for line in chunk.splitlines():
                            if not line.strip():
                                continue
                            item = json.loads(line)
                            if first is None and item.get("type") == "text" and item.get("content", "").strip():
                                first = (time.perf_counter() - start) * 1000
                            error |= item.get("type") == "error"
                            done |= item.get("type") == "done"
        except TimeoutError:
            error = True
        finally:
            lane.reset(token)
        return {"first_text_ms": round(first, 1) if first is not None else None,
                "first_model_ms": round(sample['first_model_ms'], 1) if 'first_model_ms' in sample else None,
                "ok": done and not error and first is not None}

    def snapshot():
        with closing(harness._connect()) as conn:
            pending = conn.execute("SELECT COUNT(*) FROM harness_events WHERE status IN ('queued','processing')").fetchone()[0]
            modes = dict(conn.execute("SELECT call_mode, COUNT(*) FROM harness_events GROUP BY call_mode"))
        return pending, modes

    try:
        if not args.no_signals:
            await harness.start_worker()
            for i in range(8):
                await push(i)
            # Let the first regular batch become eligible before starting both streams.
            await asyncio.sleep(1.5)
        async with asyncio.TaskGroup() as group:
            if not args.no_signals:
                group.create_task(produce())
            chats = [group.create_task(chat(i)) for i in range(CHAT_COUNT)]
        results = [job.result() for job in chats]
        drain_start = time.perf_counter()
        pending, modes = await asyncio.to_thread(snapshot)
        pending_at_end = pending
        while pending and time.perf_counter() - drain_start < 25:
            await asyncio.sleep(.2)
            pending, modes = await asyncio.to_thread(snapshot)
        return {"model": args.model, "concurrency": args.concurrency, "signals": 0 if args.no_signals else SIGNAL_COUNT,
                "chat_pre_request_ms": distribution([r['first_model_ms'] for r in results if r['first_model_ms'] is not None]),
                "chat_model_response_headers_ms": distribution(model_timings),
                "chat_ok": sum(r["ok"] for r in results), "chat_total": CHAT_COUNT,
                "chat_first_text_ms": distribution([r["first_text_ms"] for r in results if r["ok"]]),
                "urgent_ms": distribution(list(alert_times.values())), "urgent_hits": len(alerts & set(sent)),
                "urgent_expected": len(sent), "unexpected_alerts": len(alerts - set(sent)),
                "peak_queued_on_ingress": peak_pending, "pending_at_chat_end": pending_at_end,
                "pending_after_drain": pending, "drain_seconds_after_chat": round(time.perf_counter() - drain_start, 2),
                "http_requests": requests, "http_statuses": statuses,
                "event_modes": modes, "chat_samples": results}
    finally:
        await harness.stop_worker()
        await client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--concurrency", type=int, choices=(1, 2), required=True)
    parser.add_argument("--base", default="http://127.0.0.1:18081/v1")
    parser.add_argument("--model", default="MiniCPM5-2B")
    parser.add_argument("--no-signals", action="store_true", help="measure Chat without PA traffic")
    args = parser.parse_args()
    base = urlparse(args.base)
    if base.scheme != "http" or base.hostname not in ("127.0.0.1", "::1") or base.username or base.password:
        parser.error("benchmark only accepts an explicit HTTP loopback model endpoint")
    with tempfile.TemporaryDirectory(prefix="phase2-model-", ignore_cleanup_errors=True) as temp:
        os.chdir(temp)
        print(json.dumps(asyncio.run(run(args, Path(temp))), ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
