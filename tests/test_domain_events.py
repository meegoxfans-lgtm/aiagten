"""test_domain_events.py — DomainEventStore 长期审计时间轴回归。

覆盖：append_event（before/after 快照）、replay_entity_timeline（耗时计算）、
revert_to_seq（精准撤回 + 投影回写 + reverted 事件追加）、API 端点。
"""
from __future__ import annotations

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path


import event_sourcing




def main() -> int:
    fails = []

    def expect(name: str, cond: bool, detail: str = "") -> None:
        mark = "PASS" if cond else "FAIL"
        print(f"  [{mark}] {name}" + (f" — {detail}" if detail and not cond else ""))
        if not cond:
            fails.append(name)

    tmp = tempfile.mkdtemp()
    db = Path(tmp) / "harness.sqlite3"

    # 建业务表（与 harness.py schema 对齐的最小子集）
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE memory_entries(id TEXT PRIMARY KEY, kind TEXT, title TEXT,
            summary TEXT, details TEXT, confirmed INTEGER DEFAULT 0, updated_at REAL);
        CREATE TABLE background_tasks(id TEXT PRIMARY KEY, kind TEXT, title TEXT,
            status TEXT, current_step TEXT, result_json TEXT, updated_at REAL);
    """)
    conn.commit()
    conn.close()

    # 用临时 DB 初始化 DomainEventStore
    store = event_sourcing.DomainEventStore(db_path=str(db))

    # ── 1. append_event：before/after 快照 ──
    seq1 = store.append_event(
        entity_type="wiki_memory", entity_id="mem-1", event_type="confirmed",
        before_state={"status": "pending"},
        after_state={"id": "mem-1", "title": "蓝莓项目", "confirmed": 1},
        actor="user", note="用户确认候选写入 Wiki",
    )
    seq2 = store.append_event(
        entity_type="task", entity_id="task-1", event_type="status_changed",
        before_state={"status": "PENDING"},
        after_state={"status": "RUNNING"},
        actor="worker", note="PENDING → RUNNING",
    )
    expect("append_event 返回递增 seq", 0 < seq1 < seq2, f"{seq1},{seq2}")

    # ── 2. replay_entity_timeline：完整轨迹 + 耗时 ──
    timeline = store.replay_entity_timeline("mem-1")
    expect("时间轴回放返回轨迹", timeline["event_count"] == 1 and "timeline" in timeline)
    expect("时间轴含 before/after 快照",
           timeline["timeline"][0]["before_state"] == {"status": "pending"}
           and timeline["timeline"][0]["after_state"]["title"] == "蓝莓项目")
    expect("时间轴含 actor", timeline["timeline"][0]["actor"] == "user")
    expect("时间轴含 note", timeline["timeline"][0]["note"] == "用户确认候选写入 Wiki")
    expect("首步耗时为 0", timeline["timeline"][0]["elapsed_from_prev_ms"] == 0.0)

    # 第二条事件计算耗时
    time.sleep(0.05)
    store.append_event(
        entity_type="wiki_memory", entity_id="mem-1", event_type="updated",
        before_state={"title": "蓝莓项目"},
        after_state={"title": "蓝莓项目V2"},
        actor="user", note="修改标题",
    )
    tl2 = store.replay_entity_timeline("mem-1")
    expect("第二步耗时 > 0", tl2["timeline"][1]["elapsed_from_prev_ms"] > 0,
           str(tl2["timeline"][1]["elapsed_from_prev_ms"]))
    expect("current_state 取最后一步 after", tl2["current_state"]["title"] == "蓝莓项目V2")

    # ── 3. revert_to_seq：精准撤回 ──
    # 先写入一条 memory_entries 记录（模拟投影）
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO memory_entries VALUES('mem-1','project','蓝莓项目V2','','',1,1.0)")
    conn.commit()
    conn.close()

    # 撤回至 seq1（confirmed 状态）
    result = store.revert_to_seq("mem-1", target_seq=seq1)
    expect("revert_to_seq 返回 ok", result["ok"] is True)
    expect("revert 追加 reverted 事件",
           store.replay_entity_timeline("mem-1")["event_count"] == 3)
    expect("revert 恢复标题", result["restored_state"]["title"] == "蓝莓项目")

    # 验证投影回写：memory_entries 被 UPDATE
    conn = sqlite3.connect(db)
    row = conn.execute("SELECT title FROM memory_entries WHERE id='mem-1'").fetchone()
    conn.close()
    expect("投影回写 memory_entries", row and row[0] == "蓝莓项目", str(row))

    # ── 4. revert_to_seq：撤回上一步（不传 target_seq）──
    result2 = store.revert_to_seq("mem-1")
    expect("撤回上一步返回 ok", result2["ok"] is True)
    expect("撤回上一步恢复标题", result2["restored_state"]["title"] == "蓝莓项目V2")

    # ── 5. API 端点 ──
    from fastapi.testclient import TestClient
    from app import app

    with TestClient(app) as client:
        r = client.get("/api/harness/events/history/mem-api-test")
        expect("GET /events/history/{entity_id}",
               r.status_code == 200 and r.json().get("event_count", -1) >= 0,
               f"status={r.status_code} body={r.text[:200]}")

        r = client.post("/api/harness/events/history/nonexistent/revert", json={})
        expect("POST /events/history/{id}/revert 不存在实体 404", r.status_code == 404)

    # ── 6. 清理 ──
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n结果: {'全部通过' if not fails else f'{len(fails)} 项失败: {fails}'}")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
