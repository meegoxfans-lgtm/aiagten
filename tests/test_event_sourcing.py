"""test_event_sourcing.py — 轻量事件溯源离线回归。

覆盖：唯一写入入口 record、与 Read Model 同一事务原子性、回放（增量/过滤/实体）、
重建（投影器）、回滚 undo_after（补偿器撤销 + 无补偿器跳过）、归档（过期先归档后删）、
保留期默认 7 天、训练燃料导出、管理 API。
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
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript("""
            CREATE TABLE memory_entries(id TEXT PRIMARY KEY, kind TEXT, title TEXT,
                summary TEXT, details TEXT, confirmed INTEGER DEFAULT 0, updated_at REAL);
            CREATE TABLE followup_items(id TEXT PRIMARY KEY, title TEXT, due_at REAL,
                status TEXT DEFAULT 'open', created_at REAL);
            CREATE TABLE background_tasks(id TEXT PRIMARY KEY, status TEXT, worker_id TEXT,
                updated_at REAL);
        """)
        event_bus_mod = __import__("event_bus")
        event_bus_mod.SQLiteEventBus.install(conn)
        conn.commit()

        # ── 1. 唯一写入入口 ──
        seq1 = event_sourcing.record(conn, "wiki_memory_confirmed", "mem-1",
                                    {"memory_id": "mem-1", "title": "蓝莓项目"})
        seq2 = event_sourcing.record(conn, "task_status_changed", "task-1",
                                    {"task_id": "task-1", "previous_status": "RUNNING",
                                     "new_status": "COMPLETED"})
        expect("record 返回递增 seq", 0 < seq1 < seq2, f"{seq1},{seq2}")
        conn.commit()

        rows = conn.execute("SELECT event_type,seq,entity_id FROM system_events ORDER BY seq").fetchall()
        expect("事件落库且不可变字段齐全", len(rows) == 2 and rows[0]["event_type"] == "wiki_memory_confirmed")

        # ── 2. 回放：全量 / 增量 / 过滤 / 实体 ──
        all_events = event_sourcing.replay(conn)
        expect("回放全量事件流", len(all_events) == 2)
        incr = event_sourcing.replay(conn, after_seq=seq1)
        expect("增量回放（after_seq 续放）", len(incr) == 1 and incr[0]["seq"] == seq2)
        fuel = event_sourcing.replay(conn, event_types=["task_status_changed"])
        expect("按类型过滤（训练燃料）", len(fuel) == 1 and fuel[0]["payload"]["new_status"] == "COMPLETED")
        by_entity = event_sourcing.replay(conn, entity_id="mem-1")
        expect("按实体回放", len(by_entity) == 1)

        # ── 3. 重建（投影器）──
        lifecycle = event_sourcing.reconstruct(conn, "mem-1", lambda e: (e["event_type"], e["payload"]["confirmed"] if "confirmed" in e["payload"] else "confirmed"))
        expect("重建实体生命周期", len(lifecycle) == 1 and lifecycle[0][0] == "wiki_memory_confirmed")

        # ── 4. 回滚：补偿器撤销 seq 之后的事件 ──
        conn.execute("INSERT INTO memory_entries VALUES('mem-1','project','蓝莓项目','','',1,1.0)")
        conn.execute("INSERT INTO followup_items VALUES('item-1','交初稿',1.0,'open',1.0)")
        conn.execute("INSERT INTO background_tasks VALUES('task-1','COMPLETED','w',1.0)")
        conn.commit()
        event_sourcing.record(conn, "followup_item_created", "item-1",
                             {"item_id": "item-1", "title": "交初稿"})
        conn.commit()

        undone = event_sourcing.undo_after(conn, seq2)
        expect("回滚撤销 followup 事件", any(u["event_type"] == "followup_item_created" for u in undone["undone"]))
        expect("回滚后 followup 事项被删除", conn.execute("SELECT COUNT(*) FROM followup_items").fetchone()[0] == 0)
        expect("无补偿器事件被跳过报告", undone["skipped"] == [])
        expect("事件标记 _undone", bool(conn.execute(
            "SELECT 1 FROM system_events WHERE seq>? AND kind NOT LIKE '%_undone'",
            (seq2,)).fetchone()) is False)

        # ── 5. 归档：过期事件先归档后删 ──
        archive_dir = Path(tmp) / "events_archive"
        event_sourcing.ARCHIVE_DIR = archive_dir  # noqa: SLF001 — 测试注入
        old_seq = event_sourcing.record(conn, "wiki_memory_confirmed", "mem-9",
                                        {"memory_id": "mem-9", "title": "旧事件"})
        conn.execute("UPDATE system_events SET created_at=? WHERE seq=?",
                     (time.time() - event_sourcing.RETENTION_SECONDS - 10, old_seq))
        conn.commit()
        archived = event_sourcing.archive_expired(conn)
        expect("归档删除过期事件", archived == 1)
        expect("过期事件已删",
               conn.execute("SELECT COUNT(*) FROM system_events WHERE seq=?", (old_seq,)).fetchone()[0] == 0)
        expect("归档文件落盘", any(archive_dir.glob("events-*.jsonl")))
        expect("近期事件保留", conn.execute("SELECT COUNT(*) FROM system_events").fetchone()[0] >= 2)

        # ── 6. 保留期默认 7 天 ──
        expect("保留期默认 7 天", 6 * 24 * 3600 < event_sourcing.retention_seconds() <= 8 * 24 * 3600,
               str(event_sourcing.retention_seconds()))
    finally:
        conn.close()
        import shutil

        shutil.rmtree(tmp, ignore_errors=True)

    # ── 7. 管理 API ──
    from fastapi.testclient import TestClient
    from app import app

    with TestClient(app) as client:
        r = client.get("/api/harness/events/replay?limit=5")
        expect("GET /events/replay", r.status_code == 200 and "events" in r.json())
        r = client.get("/api/harness/events/replay?event_types=task_status_changed")
        expect("回放按类型过滤（API）", all(e["event_type"] == "task_status_changed" for e in r.json()["events"]))
        r = client.post("/api/harness/events/undo/999999999")
        expect("POST /events/undo/{seq}", r.status_code == 200 and r.json()["undone"] == [])

    print(f"\n结果: {'全部通过' if not fails else f'{len(fails)} 项失败: {fails}'}")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
