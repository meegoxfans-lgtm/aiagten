"""轻量级事件溯源（Light Event Sourcing）— 统一写入中心 + 回放/重建/回滚。

设计原则（务实落地，不推翻现有表结构）：
1. 现有业务表（memory_entries / followup_items / background_tasks…）继续作
   **只读查询视图（Read Model）**，前端与现有查询接口零改动。
2. 所有状态变更走**唯一写入入口** `record()`：先向 system_events 追加一条
   不可变领域事件，再由同一事务更新 Read Model —— 事件与投影天然原子一致，
   中途崩溃不会出现"状态改了但事件丢"或"事件写了但投影没落"。
3. 保留期默认 7 天（EVENT_RETENTION_SECONDS 可调），过期事件先归档到
   data/events_archive/events-YYYY-MM.jsonl 再删除，支持按业务审计。
4. 事件流即训练燃料：replay() 输出完整中间状态转移，喂给 rdm_ga / coach。

事件类型注册表（含投影器与补偿器）：
- wiki_memory_confirmed   确认候选 → memory_entries(confirmed=1)
- followup_item_created  确认 followup 候选 → followup_items(open)
- task_status_changed    任务状态转移（projector 打印，补偿器回退状态）
- rpi_plan_approved      RPI 计划批准
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import event_bus

ARCHIVE_DIR = Path(__file__).resolve().parent / "data" / "events_archive"

# 保留期：默认 7 天（此前 1 小时）。事件溯源的审计/回放价值远超 outbox 推送。
RETENTION_SECONDS = float(os.getenv("EVENT_RETENTION_SECONDS", str(7 * 24 * 3600)))


def retention_seconds() -> float:
    return RETENTION_SECONDS


# ─── 唯一写入入口 ──────────────────────────────────────

def record(conn: sqlite3.Connection, event_type: str, entity_id: str,
           payload: dict[str, Any], *, topic: str = "harness",
           source: str = "") -> int:
    """追加一条不可变领域事件，返回 seq。

    必须在调用方持有的事务内执行（BEGIN IMMEDIATE 由调用方管理），
    事件写入与 Read Model 更新天然原子。
    """
    event_bus.SQLiteEventBus.install(conn)
    seq = conn.execute(
        "INSERT INTO system_events(event_id,kind,source,entity_id,payload_json,"
        "created_at,topic,event_type) VALUES(?,?,?,?,?,?,?,?)",
        (f"{event_type}-{int(time.time() * 1000)}-{abs(hash(entity_id)) % 10**8}",
         event_type, source[:80], entity_id[:160],
         json.dumps(payload, ensure_ascii=False, default=str), time.time(),
         topic, event_type),
    ).lastrowid
    return int(seq)


def record_with(conn: sqlite3.Connection, event_type: str, entity_id: str,
                payload: dict[str, Any], *, topic: str = "harness",
                source: str = "") -> int:
    """record 的语义别名：强调"先事件后投影"的写入纪律。"""
    return record(conn, event_type, entity_id, payload, topic=topic, source=source)


# ─── 回放 / 重建 / 回滚 ────────────────────────────────

def replay(conn: sqlite3.Connection, after_seq: int = 0, *,
           event_types: list[str] | None = None,
           entity_id: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
    """按 seq 回放事件流（时光倒流的"进度条"）。

    after_seq=0 从头开始；传上次 seq 增量续放。event_types 过滤训练燃料。
    """
    event_bus.SQLiteEventBus.install(conn)
    where = "seq>?"
    args: list[Any] = [int(after_seq)]
    if event_types:
        where += f" AND event_type IN ({','.join('?' * len(event_types))})"
        args.extend(event_types)
    if entity_id:
        where += " AND entity_id=?"
        args.append(entity_id)
    args.append(max(1, min(5000, limit)))
    rows = conn.execute(
        f"SELECT seq,event_id,kind,source,entity_id,payload_json,created_at,"
        f"topic,event_type FROM system_events WHERE {where} ORDER BY seq LIMIT ?",
        args,
    ).fetchall()
    events = []
    for row in rows:
        item = dict(row)
        try:
            payload = json.loads(item.pop("payload_json"))
        except (TypeError, ValueError):
            payload = {}
        item["payload"] = payload if isinstance(payload, dict) else {}
        events.append(item)
    return events


def reconstruct(conn: sqlite3.Connection, entity_id: str,
                projector: Callable[[dict[str, Any]], Any] | None = None
                ) -> list[Any]:
    """按事件流重建某实体的完整生命周期（投影器逐事件应用）。"""
    results: list[Any] = []
    for event in replay(conn, entity_id=entity_id, limit=5000):
        if projector is not None:
            results.append(projector(event))
    return results


# ─── 回滚（撤销某时间点之后的事件）─────────────────────

# 事件类型 → 补偿动作（conn, payload) -> bool。返回 False 表示无法补偿。
_COMPENSATORS: dict[str, Callable[[sqlite3.Connection, dict[str, Any]], bool]] = {}


def register_compensator(event_type: str,
                        fn: Callable[[sqlite3.Connection, dict[str, Any]], bool]
                        ) -> None:
    _COMPENSATORS[event_type] = fn


def _compensate_wiki_memory_confirmed(conn, payload) -> bool:
    memory_id = payload.get("memory_id")
    if not memory_id:
        return False
    conn.execute("UPDATE memory_entries SET confirmed=0 WHERE id=?", (memory_id,))
    return True


def _compensate_followup_item_created(conn, payload) -> bool:
    item_id = payload.get("item_id")
    if not item_id:
        return False
    conn.execute("DELETE FROM followup_items WHERE id=?", (item_id,))
    return True


def _compensate_task_status_changed(conn, payload) -> bool:
    task_id, previous = payload.get("task_id"), payload.get("previous_status")
    if not task_id or previous is None:
        return False
    conn.execute("UPDATE background_tasks SET status=? WHERE id=?", (previous, task_id))
    return True


register_compensator("wiki_memory_confirmed", _compensate_wiki_memory_confirmed)
register_compensator("followup_item_created", _compensate_followup_item_created)
register_compensator("task_status_changed", _compensate_task_status_changed)


def undo_after(conn: sqlite3.Connection, seq: int) -> dict[str, Any]:
    """时光倒流：撤销 seq 之后所有有补偿器的领域事件。

    只补偿注册过补偿器的事件类型；无补偿器的事件（如纯审计）跳过并报告。
    调用方负责在事务内执行本函数，撤销与事件标记天然原子。
    """
    undone, skipped = [], []
    for event in replay(conn, after_seq=int(seq), limit=5000):
        comp = _COMPENSATORS.get(event["event_type"])
        if comp is None:
            skipped.append(event["event_type"])
            continue
        payload = event.get("payload") or {}
        if comp(conn, payload):
            conn.execute("UPDATE system_events SET kind=kind || '_undone' WHERE seq=?",
                         (event["seq"],))
            undone.append({"seq": event["seq"], "event_type": event["event_type"]})
    return {"undone": undone, "skipped": skipped,
            "cutoff_seq": int(seq)}


# ─── 归档与保留 ────────────────────────────────────────

def archive_expired(conn: sqlite3.Connection) -> int:
    """把超过保留期的事件导出到按月 JSONL 归档文件后删除。

    归档失败不阻断清理（审计文件尽力而为，事件 TTL 由调用方兜底）。
    """
    cutoff = time.time() - RETENTION_SECONDS
    rows = conn.execute(
        "SELECT seq,event_id,kind,source,entity_id,payload_json,created_at,"
        "topic,event_type FROM system_events WHERE created_at<? ORDER BY seq",
        (cutoff,),
    ).fetchall()
    if not rows:
        return 0
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    month = datetime.fromtimestamp(rows[0]["created_at"], tz=timezone.utc).strftime("%Y-%m")
    archive_path = ARCHIVE_DIR / f"events-{month}.jsonl"
    try:
        with open(archive_path, "a", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(dict(row), ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass  # 归档尽力而为
    placeholders = ",".join("?" * len(rows))
    conn.execute(f"DELETE FROM system_events WHERE seq IN ({placeholders})",
                 [row["seq"] for row in rows])
    return len(rows)


def hook_cleanup(event_bus_instance: event_bus.SQLiteEventBus) -> int:
    """替换 event_bus.cleanup：先归档过期事件再删除（保留期 7 天）。"""
    event_bus_instance._initialize()
    with closing(event_bus_instance._connect()) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            return archive_expired(conn)


# ─── DomainEventStore：长期审计时间轴（独立于 system_events 短保留队列）─────────

class DomainEventStore:
    """轻量级事件溯源存储（长期审计时间轴）。

    与 record()/replay()（system_events 短保留推送队列）互补：
    - system_events：高频推送、7 天 TTL、事件总线消费
    - domain_event_log：长期留存、before/after 快照、时间轴回放 + 精准撤回

    每次状态变更顺手记一笔不可变事件（含 before_state / after_state 差量快照），
    支持按 entity_id 回放完整生命周期轨迹与一键时光倒流撤回。
    """

    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or os.getenv("HARNESS_DB_PATH", "data/harness.db")
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS domain_event_log (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    actor TEXT DEFAULT 'system',
                    before_json TEXT,
                    after_json TEXT NOT NULL,
                    note TEXT DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_domain_events_entity
                ON domain_event_log(entity_id, seq ASC);
                """
            )

    def append_event(
        self,
        entity_type: str,
        entity_id: str,
        event_type: str,
        after_state: dict[str, Any],
        before_state: dict[str, Any] | None = None,
        actor: str = "system",
        note: str = "",
    ) -> int:
        """追加一条不可变历史事件，返回全局递增序号 seq。"""
        now = time.time()
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                """
                INSERT INTO domain_event_log
                (entity_type, entity_id, event_type, actor, before_json, after_json, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entity_type,
                    entity_id,
                    event_type,
                    actor,
                    json.dumps(before_state, ensure_ascii=False) if before_state is not None else None,
                    json.dumps(after_state, ensure_ascii=False),
                    note,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def replay_entity_timeline(self, entity_id: str) -> dict[str, Any]:
        """按 entity_id 一键回放完整历史轨迹，计算每步耗时差与状态演变。"""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT seq, entity_type, entity_id, event_type, actor,
                       before_json, after_json, note, created_at
                FROM domain_event_log
                WHERE entity_id = ?
                ORDER BY seq ASC
                """,
                (entity_id,),
            ).fetchall()

        if not rows:
            return {"entity_id": entity_id, "event_count": 0, "timeline": [], "current_state": None}

        timeline: list[dict[str, Any]] = []
        prev_ts: float | None = None

        for r in rows:
            ts = float(r["created_at"])
            elapsed_ms = round((ts - prev_ts) * 1000, 1) if prev_ts is not None else 0.0
            prev_ts = ts

            after_obj = json.loads(r["after_json"])
            before_obj = json.loads(r["before_json"]) if r["before_json"] else None

            timeline.append(
                {
                    "seq": r["seq"],
                    "timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)),
                    "elapsed_from_prev_ms": elapsed_ms,
                    "event_type": r["event_type"],
                    "actor": r["actor"],
                    "note": r["note"],
                    "before_state": before_obj,
                    "after_state": after_obj,
                }
            )

        return {
            "entity_id": entity_id,
            "entity_type": rows[0]["entity_type"],
            "event_count": len(timeline),
            "timeline": timeline,
            "current_state": timeline[-1]["after_state"],
        }

    def revert_to_seq(
        self, entity_id: str, target_seq: int | None = None
    ) -> dict[str, Any]:
        """精准时光倒流（Undo）：
        - 指定 target_seq：精确还原到该 seq 刚执行完时的状态
        - 未指定：撤回最近一次修改（还原到倒数第二条事件状态）
        撤回本身追加一条 reverted 事件，保证审计链永不断裂。
        """
        history = self.replay_entity_timeline(entity_id)
        timeline = history["timeline"]
        if not timeline:
            raise ValueError(f"找不到实体 {entity_id} 的任何历史事件")

        current_state = timeline[-1]["after_state"]
        entity_type = history["entity_type"]

        if target_seq is None:
            if len(timeline) < 2:
                restored_state = {"_deleted": True, "id": entity_id}
                ref_note = f"撤回初始创建事件 (seq={timeline[-1]['seq']})"
            else:
                target_item = timeline[-2]
                restored_state = dict(target_item["after_state"])
                ref_note = f"撤回至上一状态 (seq={target_item['seq']})"
        else:
            matched = [item for item in timeline if item["seq"] == target_seq]
            if not matched:
                raise ValueError(f"实体 {entity_id} 不存在序号为 {target_seq} 的历史事件")
            restored_state = dict(matched[0]["after_state"])
            ref_note = f"时光倒流还原至指定节点 (seq={target_seq})"

        self._apply_projection(entity_type, entity_id, restored_state)

        new_seq = self.append_event(
            entity_type=entity_type,
            entity_id=entity_id,
            event_type="reverted",
            before_state=current_state,
            after_state=restored_state,
            actor="user_undo",
            note=ref_note,
        )

        return {
            "ok": True,
            "entity_id": entity_id,
            "new_seq": new_seq,
            "note": ref_note,
            "restored_state": restored_state,
        }

    def _apply_projection(
        self, entity_type: str, entity_id: str, state: dict[str, Any]
    ) -> None:
        """将回滚后的状态同步写回业务主表 + FTS5 索引。"""
        if entity_type == "wiki_memory":
            conn = sqlite3.connect(self.db_path, timeout=10.0)
            try:
                if state.get("_deleted"):
                    conn.execute("DELETE FROM memory_entries WHERE id=?", (entity_id,))
                else:
                    conn.execute(
                        """
                        INSERT INTO memory_entries
                            (id, kind, title, summary, details, confirmed, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            kind=excluded.kind, title=excluded.title,
                            summary=excluded.summary, details=excluded.details,
                            confirmed=excluded.confirmed, updated_at=excluded.updated_at
                        """,
                        (
                            entity_id,
                            state.get("kind", "project"),
                            state.get("title", ""),
                            state.get("summary", ""),
                            state.get("details", ""),
                            state.get("confirmed", 0),
                            time.time(),
                        ),
                    )
                conn.commit()
                try:
                    import wiki_recall

                    wiki_recall.ensure_index(conn)
                except Exception:
                    pass
            finally:
                conn.close()

        elif entity_type == "task":
            conn = sqlite3.connect(self.db_path, timeout=10.0)
            try:
                conn.execute(
                    """
                    UPDATE background_tasks
                    SET status=?, current_step=?, result_json=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        state.get("status", "PENDING"),
                        state.get("current_step", ""),
                        json.dumps(state.get("result", {}), ensure_ascii=False),
                        time.time(),
                        entity_id,
                    ),
                )
                conn.commit()
            finally:
                conn.close()


domain_events = DomainEventStore()
