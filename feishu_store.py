"""SQLite ledgers for Feishu DM deduplication, imports and replies."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator, Literal

from task_queue import TaskTransaction, task_transaction

MAX_REPLY_ATTEMPTS = 6
MAX_PENDING_IMPORTS = 200
MessageKey = tuple[str, str, str, str]
Scope = tuple[str, str]
ReplyPhase = Literal["ack", "result"]
_KEY = "WHERE (app_id,owner_id,chat_id,message_id)=(?,?,?,?)"
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS feishu_dm_commands (
      app_id TEXT NOT NULL, owner_id TEXT NOT NULL, chat_id TEXT NOT NULL, message_id TEXT NOT NULL,
      task_id TEXT UNIQUE, reply TEXT NOT NULL, received_at REAL NOT NULL,
      ack_attempts INTEGER NOT NULL DEFAULT 0, ack_next REAL NOT NULL DEFAULT 0, ack_sent INTEGER NOT NULL DEFAULT 0,
      result_attempts INTEGER NOT NULL DEFAULT 0, result_next REAL NOT NULL DEFAULT 0, result_sent INTEGER NOT NULL DEFAULT 0,
      PRIMARY KEY (app_id, owner_id, chat_id, message_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_feishu_dm_pending ON feishu_dm_commands(app_id,owner_id,ack_sent,result_sent)",
    """CREATE TABLE IF NOT EXISTS feishu_dm_imports (
      app_id TEXT NOT NULL, owner_id TEXT NOT NULL, chat_id TEXT NOT NULL, message_id TEXT NOT NULL,
      content TEXT NOT NULL, occurred_at REAL NOT NULL, received_at REAL NOT NULL,
      next_attempt REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, imported INTEGER NOT NULL DEFAULT 0,
      PRIMARY KEY (app_id, owner_id, chat_id, message_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_feishu_dm_import_pending ON feishu_dm_imports(app_id,owner_id,imported,next_attempt)",
)


class FeishuTransaction:
    """Shares the task transaction so an accepted command and its effects commit together."""

    def __init__(self, tasks: TaskTransaction) -> None:
        self.tasks = tasks
        self._conn = tasks.connection

    def seen(self, key: MessageKey) -> bool:
        return bool(self._conn.execute(f"SELECT 1 FROM feishu_dm_commands {_KEY} UNION ALL SELECT 1 FROM feishu_dm_imports {_KEY}", (*key, *key)).fetchone())

    def queue_import(self, key: MessageKey, content: str, occurred_at: float, now: float) -> bool:
        pending = self._conn.execute("SELECT COUNT(*) FROM feishu_dm_imports WHERE app_id=? AND owner_id=? AND imported=0", key[:2]).fetchone()[0]
        if pending >= MAX_PENDING_IMPORTS:
            return False
        self._conn.execute("INSERT INTO feishu_dm_imports(app_id,owner_id,chat_id,message_id,content,occurred_at,received_at) VALUES(?,?,?,?,?,?,?)",
                           (*key, content, occurred_at, now))
        return True

    def record_reply(self, key: MessageKey, task_id: str | None, reply: str, now: float) -> None:
        self._conn.execute("INSERT INTO feishu_dm_commands(app_id,owner_id,chat_id,message_id,task_id,reply,received_at) VALUES(?,?,?,?,?,?,?)",
                           (*key, task_id, reply, now))

    def active_count(self, scope: tuple[str, str, str]) -> int:
        return self._conn.execute("""SELECT COUNT(*) FROM feishu_dm_commands c JOIN background_tasks t ON t.id=c.task_id
            WHERE (c.app_id,c.owner_id,c.chat_id)=(?,?,?) AND t.status IN ('PENDING','RUNNING','CANCELLING')""", scope).fetchone()[0]

    def owned_task(self, scope: tuple[str, str, str], task_id: str) -> sqlite3.Row | None:
        return self._conn.execute("""SELECT t.id,t.status,t.progress,t.result_json FROM feishu_dm_commands c
            JOIN background_tasks t ON t.id=c.task_id WHERE (c.app_id,c.owner_id,c.chat_id,c.task_id)=(?,?,?,?)""", (*scope, task_id)).fetchone()


class FeishuStore:
    def __init__(self, app_id: str, owner_id: str) -> None:
        self.scope: Scope = (app_id, owner_id)
        with task_transaction() as tx:
            for statement in _SCHEMA:
                tx.connection.execute(statement)

    @contextmanager
    def transaction(self) -> Iterator[FeishuTransaction]:
        with task_transaction() as tx:
            yield FeishuTransaction(tx)

    def lease_import(self, now: float) -> sqlite3.Row | None:
        with task_transaction() as tx:
            conn = tx.connection
            row = conn.execute("""SELECT * FROM feishu_dm_imports WHERE app_id=? AND owner_id=? AND imported=0 AND next_attempt<=?
                ORDER BY received_at LIMIT 1""", (*self.scope, now)).fetchone()
            if row is not None:
                key = (*self.scope, row["chat_id"], row["message_id"])
                retry = min(900, 45 * 2 ** min(row["attempts"], 5))
                conn.execute(f"UPDATE feishu_dm_imports SET attempts=attempts+1,next_attempt=? {_KEY}", (now + retry, *key))
            return row

    def mark_imported(self, key: MessageKey) -> None:
        with task_transaction() as tx:
            tx.connection.execute(f"UPDATE feishu_dm_imports SET imported=1,content='' {_KEY}", key)

    def lease_reply(self, now: float) -> sqlite3.Row | None:
        with task_transaction() as tx:
            conn = tx.connection
            row = conn.execute("""SELECT c.*,t.id,t.status,t.progress,t.result_json,
                       CASE WHEN c.ack_sent=0 AND c.ack_attempts<? AND c.ack_next<=? THEN 'ack' ELSE 'result' END AS phase
                FROM feishu_dm_commands c LEFT JOIN background_tasks t ON t.id=c.task_id
                WHERE c.app_id=? AND c.owner_id=? AND (
                    (c.ack_sent=0 AND c.ack_attempts<? AND c.ack_next<=?) OR
                    ((c.ack_sent=1 OR (c.ack_attempts>=? AND c.ack_next<=?)) AND c.result_sent=0
                     AND c.result_attempts<? AND c.result_next<=? AND t.status IN ('COMPLETED','FAILED','CANCELLED'))
                ) ORDER BY c.received_at LIMIT 1""",
                (MAX_REPLY_ATTEMPTS, now, *self.scope, MAX_REPLY_ATTEMPTS, now,
                 MAX_REPLY_ATTEMPTS, now, MAX_REPLY_ATTEMPTS, now)).fetchone()
            if row is not None:
                phase = row["phase"]
                key = (*self.scope, row["chat_id"], row["message_id"])
                # Lease spans the normal HTTP timeout; external delivery runs after commit.
                delay = 45 * 2 ** row[f"{phase}_attempts"]
                conn.execute(f"UPDATE feishu_dm_commands SET {phase}_attempts={phase}_attempts+1,{phase}_next=? {_KEY}", (now + delay, *key))
            return row

    def mark_sent(self, key: MessageKey, phase: ReplyPhase) -> None:
        if phase not in ("ack", "result"):
            raise ValueError("invalid Feishu reply phase")
        with task_transaction() as tx:
            tx.connection.execute(f"UPDATE feishu_dm_commands SET {phase}_sent=1 {_KEY}", key)
