"""SQLite WAL Outbox（system_events）+ SSE 游标续传 + 断线续传测试。

覆盖架构链路：
  独立进程 worker.py / harness 写 system_events（自增 seq 游标 + WAL）
    -> Web 进程 app.py 每 200ms 增量读
    -> GET /api/events/stream（Last-Event-ID 断点续传）
    -> 浏览器 EventSource 消费（局部刷新 / 即时提醒 Toast / 断线降级轮询）
"""

from __future__ import annotations

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time



_TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ["HARNESS_DB_PATH"] = os.path.join(_TMP.name, "harness.sqlite3")
os.environ["TASK_DB_PATH"] = os.path.join(_TMP.name, "tasks.sqlite3")
os.environ["HARNESS_USE_LLM"] = "0"
os.environ["EVENT_RETENTION_SECONDS"] = "3600"  # 本测试按 1 小时保留期验证物理清理

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import harness  # noqa: E402
import task_queue  # noqa: E402


class FakeRequest:
    """最小 ASGI Request 替身，仅提供 events_stream 需要的 headers 与断连检测。"""

    def __init__(self, headers: dict[str, str] | None = None):
        self.headers = headers or {}
        self._checks = 0

    async def is_disconnected(self) -> bool:
        self._checks += 1
        return False


async def collect_frames(response, min_frames: int, timeout: float = 3.0) -> list[dict]:
    """从 SSE StreamingResponse 收集至少 min_frames 条 data 帧。"""
    frames: list[dict] = []

    async def _read() -> None:
        async for chunk in response.body_iterator:
            text = chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
            for block in text.split("\n\n"):
                lines = block.splitlines()
                event_id = next((line[4:].strip() for line in lines if line.startswith("id: ")), None)
                data_line = next((line[6:] for line in lines if line.startswith("data: ")), None)
                if data_line is None:
                    continue
                data = json.loads(data_line)
                frames.append({"id": event_id, "data": data})
            if len(frames) >= min_frames:
                break

    try:
        await asyncio.wait_for(_read(), timeout)
    except asyncio.TimeoutError:
        pass
    finally:
        await response.body_iterator.aclose()
    return frames


def emit(kind: str, source: str, entity_id: str, payload: dict) -> int:
    return int(task_queue.publish_system_event(kind, source, entity_id, payload))


def main() -> int:
    passed = total = 0

    def expect(name: str, condition: bool, detail: str = "") -> None:
        nonlocal passed, total
        total += 1
        print(f"  [{'PASS' if condition else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))
        if condition:
            passed += 1

    with harness._connect() as conn:
        pass
    task_queue.init_db()
    with task_queue._connect() as conn:
        conn.execute("DELETE FROM system_events")

    print("1. 游标解析与 WAL 事件表基础语义")
    expect("after 优先于 Last-Event-ID", harness.resolve_stream_cursor("12", "5", latest=20) == 12)
    expect("无 after 时读取 Last-Event-ID", harness.resolve_stream_cursor(None, "5", latest=20) == 5)
    expect("非法 after 回退到 Last-Event-ID", harness.resolve_stream_cursor("bad", "7", latest=20) == 7)
    expect("首次连接从最新 seq 开始（不重放历史）", harness.resolve_stream_cursor(None, None, latest=20) == 20)
    expect("显式 after=0 可全量回放", harness.resolve_stream_cursor("0", None, latest=20) == 0)
    with task_queue._connect() as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    expect("SQLite 开启 WAL 模式", str(mode).lower() == "wal", str(mode))
    expect("空表 latest_event_seq=0", task_queue.latest_event_seq() == 0)

    seq1 = emit("task_progress", "worker", "task-1", {"task_id": "task-1", "progress": 20, "message": "准备素材"})
    seq2 = emit("task_progress", "worker", "task-1", {"task_id": "task-1", "progress": 60, "message": "合成语音"})
    seq3 = emit("tell_now", "harness", "evt-1", {"event_id": "evt-1", "content": "合同下午三点前必须签字"})
    expect("自增 seq 严格递增", seq1 < seq2 < seq3, f"{seq1},{seq2},{seq3}")
    expect("latest_event_seq 与最大 seq 一致", task_queue.latest_event_seq() == seq3)
    expect("events_after 按游标增量返回", [e["seq"] for e in task_queue.events_after(seq1, 10)] == [seq2, seq3])
    snap = harness.status()
    expect("status 暴露 eventStream.latestSeq", snap["eventStream"]["latestSeq"] == seq3, str(snap["eventStream"]))
    expect("status 暴露 200ms 轮询间隔", abs(snap["eventStream"]["pollSeconds"] - 0.2) < 1e-6, str(snap["eventStream"]["pollSeconds"]))

    async def sse_cases() -> None:
        print("2. SSE 游标续传与 Last-Event-ID 断点续传")
        response = await harness.events_stream(FakeRequest({"last-event-id": str(seq1)}), None)
        frames = await collect_frames(response, 2)
        expect("Last-Event-ID 续传只取后续事件", [int(f["id"]) for f in frames] == [seq2, seq3], str([f["id"] for f in frames]))
        expect("SSE 事件体保留 payload 字段", frames[0]["data"]["message"] == "合成语音" and frames[1]["data"]["kind"] == "tell_now")

        response = await harness.events_stream(FakeRequest({"last-event-id": str(seq3)}), str(seq1))
        frames = await collect_frames(response, 2)
        expect("显式 after 优先于 Last-Event-ID", [int(f["id"]) for f in frames] == [seq2, seq3], str([f["id"] for f in frames]))

        response = await harness.events_stream(FakeRequest(), None)
        frames = await collect_frames(response, 1, timeout=1.0)
        expect("首次无游标连接不重放历史事件", frames == [], str(frames))

        print("3. 跨进程 worker -> SQLite WAL -> Web SSE 增量读（200ms 轮询）")
        before = task_queue.latest_event_seq()
        payload = {"task_id": "cross-proc", "progress": 88, "message": "独立进程写入完成", "status": "RUNNING"}
        code = (
            "import json,sys; sys.path.insert(0,sys.argv[1]); "
            "import task_queue; task_queue.init_db(); "
            "task_queue.publish_system_event('task_progress','worker','cross-proc',json.loads(sys.argv[2]))"
        )
        response = await harness.events_stream(FakeRequest(), str(before))
        started = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", code, ROOT, json.dumps(payload, ensure_ascii=False),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        expect("独立进程写入成功", proc.returncode == 0, stderr.decode("utf-8", "replace"))
        frames = await collect_frames(response, 1, timeout=2.0)
        elapsed = time.monotonic() - started
        expect("独立进程写入的进度事件被 SSE 收到", len(frames) == 1 and frames[0]["data"]["progress"] == 88, str(frames))
        expect("跨进程推送延迟 < 1.5s（200ms 增量读）", elapsed < 1.5, f"{elapsed:.3f}s")
        expect("事件游标连续无重复", bool(frames) and int(frames[0]["id"]) == before + 1)

    asyncio.run(sse_cases())

    print("4. 前端断线重连 / Toast / 局部进度刷新契约")
    html = open(os.path.join(ROOT, "static", "harness.html"), encoding="utf-8").read()
    expect("静态页监听 task_progress 并局部刷新", "applyTaskProgress" in html and 'data-task-id' in html)
    expect("静态页弹出即时提醒 Toast", "popToast" in html and "toastStack" in html and "tell_now" in html)
    from pathlib import Path
    helper = (Path(ROOT) / "static/system-events.js").read_text(encoding="utf-8")
    expect("静态页复用原生断线重连与五秒兜底", "subscribeSystemEvents" in html and "setInterval(onFallback, 5000)" in helper and "source.onerror = startFallback" in helper)
    react = open(os.path.join(ROOT, "frontend", "src", "components", "Harness.tsx"), encoding="utf-8").read()
    expect("React 版局部进度刷新 + Toast + 统一订阅", all(k in react for k in ("applyTaskProgress", "pushToast", "harness-toast", "subscribeSystemEvents")))

    async def named_cases():
        from routers.events import stream
        response = await stream(FakeRequest({"last-event-id": str(seq2)}), "harness", str(seq1))
        iterator = response.body_iterator
        try:
            await anext(iterator)
            body = await asyncio.wait_for(anext(iterator), 2)
            expect("命名 SSE + 主题过滤 + 请求头优先", f"id: {seq3}\nevent: tell_now\n" in body)
        finally:
            await iterator.aclose()
    async def heartbeat_case():
        iterator = task_queue.event_bus.subscribe_sse(None, None, topic="tasks", named=True, poll=0.01, heartbeat=0.03)
        try:
            await anext(iterator)
            expect("空闲连接发送 SSE 注释心跳", await asyncio.wait_for(anext(iterator), 1) == ": heartbeat\n\n")
        finally:
            await iterator.aclose()
    asyncio.run(named_cases())
    asyncio.run(heartbeat_case())
    with task_queue._connect() as conn:
        conn.execute("UPDATE system_events SET created_at=? WHERE seq=?", (time.time() - 3601, seq1))
    task_queue.event_bus.cleanup()
    with task_queue._connect() as conn:
        expect("物理清理超过一小时的事件", conn.execute("SELECT 1 FROM system_events WHERE seq=?", (seq1,)).fetchone() is None)
    expect("topics 订阅不会收到其他主题", all(row["kind"] == "task_progress" for row in task_queue.event_bus.events_after(0, topic="tasks")))
    import sqlite3
    from contextlib import closing
    from event_bus import SQLiteEventBus
    with closing(sqlite3.connect(":memory:")) as legacy:
        legacy.executescript("""CREATE TABLE system_events(seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, source TEXT NOT NULL, entity_id TEXT NOT NULL, payload_json TEXT NOT NULL, created_at REAL NOT NULL);
            INSERT INTO system_events VALUES(42,'old','task_progress','worker','task-old','{}',1);""")
        SQLiteEventBus.install(legacy)
        SQLiteEventBus.install(legacy)
        expect("旧表原位迁移且保留序号", legacy.execute("SELECT seq,topic,event_type FROM system_events").fetchone() == (42, "tasks", "task_progress"))

    print(f"\n结果: {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
