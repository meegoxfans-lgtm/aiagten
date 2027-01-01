"""SQLite outbox shared by the API and independent workers."""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import closing
from typing import Any, AsyncIterator, Callable

TOPICS = ("tasks", "harness")
# 事件溯源升级：保留期默认 7 天（EVENT_RETENTION_SECONDS 可调），过期先归档再删。
RETENTION_SECONDS = float(os.getenv("EVENT_RETENTION_SECONDS", str(7 * 24 * 3600)))
CLEANUP_SECONDS = 60
MAX_RETAINED_EVENTS = 2000  # Existing outbox capacity safeguard.


def resolve_cursor(after: str | None, last_event_id: str | None, latest: int, *, native: bool = True) -> int:
    values = (last_event_id, after) if native else (after, last_event_id)
    for value in values:
        text = (value or "").strip()
        if re.fullmatch(r"[0-9]{1,19}", text):
            seq = int(text)
            if seq <= 2**63 - 1:
                return min(seq, latest)
    return latest


class SQLiteEventBus:
    def __init__(self, connect: Callable[[], sqlite3.Connection], initialize: Callable[[], None]):
        self._connect = connect
        self._initialize = initialize
        self._next_cleanup = 0.0

    @staticmethod
    def install(conn: sqlite3.Connection) -> None:
        # Called under BEGIN IMMEDIATE. Preserve existing seq (the public SSE id).
        conn.execute("""CREATE TABLE IF NOT EXISTS system_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL, source TEXT NOT NULL DEFAULT '', entity_id TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL,
            topic TEXT NOT NULL, event_type TEXT NOT NULL
        )""")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(system_events)")}
        if "topic" not in columns:
            conn.execute("ALTER TABLE system_events ADD COLUMN topic TEXT NOT NULL DEFAULT ''")
        if "event_type" not in columns:
            conn.execute("ALTER TABLE system_events ADD COLUMN event_type TEXT NOT NULL DEFAULT ''")
        # Also backfill rows written by an old process during a rolling restart.
        conn.execute("UPDATE system_events SET topic=CASE WHEN source='worker' OR kind LIKE 'task_%' OR kind='drawcast_render_completed' THEN 'tasks' ELSE 'harness' END, event_type=kind WHERE topic='' OR event_type=''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_system_events_created ON system_events(created_at, seq)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_system_events_topic_seq ON system_events(topic, seq)")

    def cleanup(self) -> None:
        self._initialize()
        with closing(self._connect()) as conn:
            conn.execute("DELETE FROM system_events WHERE created_at < ?", (time.time() - RETENTION_SECONDS,))

    def publish(self, topic: str, event_type: str, entity_id: str, payload: dict[str, Any], *,
                source: str = "", conn: sqlite3.Connection | None = None, now: float | None = None) -> str:
        if topic not in TOPICS or not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", event_type):
            raise ValueError("Invalid event topic or type")
        timestamp = time.time() if now is None else now
        if conn is None:
            self._initialize()
            with closing(self._connect()) as owned:
                owned.execute("BEGIN IMMEDIATE")
                with owned:
                    return self.publish(topic, event_type, entity_id, payload, source=source, conn=owned, now=timestamp)
        seq = conn.execute(
            "INSERT INTO system_events(event_id,kind,source,entity_id,payload_json,created_at,topic,event_type) VALUES(?,?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), event_type, source[:80], entity_id[:160], json.dumps(payload, ensure_ascii=False, default=str), timestamp, topic, event_type),
        ).lastrowid
        conn.execute("DELETE FROM system_events WHERE seq <= ?", (seq - MAX_RETAINED_EVENTS,))
        if time.monotonic() >= self._next_cleanup:
            conn.execute("DELETE FROM system_events WHERE created_at < ?", (timestamp - RETENTION_SECONDS,))
            self._next_cleanup = time.monotonic() + CLEANUP_SECONDS
        return str(seq)

    def latest_seq(self) -> int:
        self._initialize()
        with closing(self._connect()) as conn:
            # sqlite_sequence survives TTL cleanup, so a reconnect never rewinds on an empty outbox.
            row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='system_events'").fetchone()
            return int(row[0]) if row else 0

    def events_after(self, seq: int, limit: int = 200, topic: str | None = None) -> list[dict[str, Any]]:
        self._initialize()
        where = "seq>? AND created_at>=?"
        args: list[Any] = [seq, time.time() - RETENTION_SECONDS]
        if topic is not None:
            where += " AND topic=?"
            args.append(topic)
        args.append(max(1, min(500, limit)))
        with closing(self._connect()) as conn:
            rows = conn.execute(f"SELECT * FROM system_events WHERE {where} ORDER BY seq LIMIT ?", args).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            try:
                payload = json.loads(item.pop("payload_json"))
            except (TypeError, ValueError):
                payload = {}
            item["payload"] = payload if isinstance(payload, dict) else {}
            result.append(item)
        return result

    async def subscribe_sse(self, after: str | None, last_event_id: str | None, *,
                            topic: str | None, named: bool, poll: float, heartbeat: float) -> AsyncIterator[str]:
        latest = await asyncio.to_thread(self.latest_seq)
        cursor = resolve_cursor(after, last_event_id, latest, native=named)
        last_sent = time.monotonic()
        yield f"retry: 2000\n: connected\nid: {cursor}\n\n"
        while True:
            rows = await asyncio.to_thread(self.events_after, cursor, 200, topic)
            for row in rows:
                cursor = row["seq"]
                event = {**row["payload"], "id": str(cursor), "kind": row["kind"], "topic": row["topic"],
                         "entity_id": row["entity_id"], "created_at": row["created_at"]}
                event.setdefault("source", row["source"])
                name = f"event: {row['event_type']}\n" if named else ""
                yield f"id: {cursor}\n{name}data: {json.dumps(event, ensure_ascii=False)}\n\n"
            if rows:
                last_sent = time.monotonic()
            elif time.monotonic() - last_sent >= heartbeat:
                last_sent = time.monotonic()
                yield ": heartbeat\n\n"
            if len(rows) < 200:
                await asyncio.sleep(poll)

    async def cleanup_forever(self, archiver: Callable[[], Any] | None = None) -> None:
        """周期清理；archiver（若提供）在删除前先归档过期事件（事件溯源）。"""
        while True:
            try:
                if archiver is not None:
                    await asyncio.to_thread(archiver)
                else:
                    await asyncio.to_thread(self.cleanup)
            except sqlite3.Error:
                # A transient lock must not stop scheduled cleanup.
                pass
            await asyncio.sleep(CLEANUP_SECONDS)
