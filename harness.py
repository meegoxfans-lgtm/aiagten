"""Personal Agent Harness: event intake, memory wiki and follow-up tasks."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/harness", tags=["Personal Agent"])
DB_PATH = os.getenv("HARNESS_DB_PATH", os.path.join(os.path.dirname(__file__), "data", "harness.sqlite3"))
BATCH_WINDOW_SECONDS = max(2, int(os.getenv("HARNESS_BATCH_WINDOW_SECONDS", "12")))
DAILY_CALL_BUDGET = max(0, int(os.getenv("HARNESS_DAILY_CALL_BUDGET", "20")))
MAX_QUEUED_EVENTS = max(1, int(os.getenv("HARNESS_MAX_QUEUED_EVENTS", "1000")))
MAX_BATCH_EVENTS = 20
_event_processing_lock: asyncio.Lock | None = None
_worker: asyncio.Task | None = None
_task_workers: dict[str, asyncio.Task] = {}


def _connect() -> sqlite3.Connection:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS harness_events (
      id TEXT PRIMARY KEY, source TEXT NOT NULL, content TEXT NOT NULL,
      priority INTEGER NOT NULL, fingerprint TEXT NOT NULL, status TEXT NOT NULL,
      created_at REAL NOT NULL, processed_at REAL, result TEXT, call_mode TEXT DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_harness_events_queue ON harness_events(status, priority DESC, created_at ASC);
    CREATE TABLE IF NOT EXISTS harness_signals (
      event_id TEXT PRIMARY KEY, modality TEXT NOT NULL, event_type TEXT NOT NULL,
      payload_json TEXT NOT NULL DEFAULT '{}', occurred_at REAL, schema_version INTEGER NOT NULL DEFAULT 1,
      FOREIGN KEY(event_id) REFERENCES harness_events(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS harness_runs (
      id TEXT PRIMARY KEY, event_ids TEXT NOT NULL, event_count INTEGER NOT NULL,
      priority INTEGER NOT NULL, status TEXT NOT NULL, result TEXT NOT NULL,
      model_calls INTEGER NOT NULL, input_chars INTEGER NOT NULL, created_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS memory_entries (
      id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '',
      details TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '', source_event_id TEXT,
      confirmed INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL,
      FOREIGN KEY(source_event_id) REFERENCES harness_events(id) ON DELETE SET NULL
    );
    CREATE INDEX IF NOT EXISTS idx_memory_kind ON memory_entries(kind, updated_at DESC);
    CREATE TABLE IF NOT EXISTS followup_items (
      id TEXT PRIMARY KEY, title TEXT NOT NULL, details TEXT NOT NULL DEFAULT '', due_at REAL,
      priority INTEGER NOT NULL DEFAULT 2, status TEXT NOT NULL DEFAULT 'open',
      memory_id TEXT, source_event_id TEXT, reminder_sent_at REAL,
      created_at REAL NOT NULL, updated_at REAL NOT NULL,
      FOREIGN KEY(memory_id) REFERENCES memory_entries(id) ON DELETE SET NULL,
      FOREIGN KEY(source_event_id) REFERENCES harness_events(id) ON DELETE SET NULL
    );
    CREATE INDEX IF NOT EXISTS idx_followup_due ON followup_items(status, due_at);
    CREATE TABLE IF NOT EXISTS harness_decisions (
      id TEXT PRIMARY KEY, run_id TEXT NOT NULL, event_id TEXT NOT NULL,
      action TEXT NOT NULL, reason TEXT NOT NULL, memory_ids TEXT NOT NULL DEFAULT '[]',
      created_at REAL NOT NULL,
      FOREIGN KEY(run_id) REFERENCES harness_runs(id) ON DELETE CASCADE,
      FOREIGN KEY(event_id) REFERENCES harness_events(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS harness_candidates (
      id TEXT PRIMARY KEY, event_id TEXT NOT NULL, kind TEXT NOT NULL,
      title TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '', details TEXT NOT NULL DEFAULT '',
      due_at REAL, priority INTEGER NOT NULL DEFAULT 2, status TEXT NOT NULL DEFAULT 'pending',
      created_at REAL NOT NULL,
      FOREIGN KEY(event_id) REFERENCES harness_events(id) ON DELETE CASCADE
    );
    CREATE INDEX IF NOT EXISTS idx_candidates_status ON harness_candidates(status, created_at DESC);
    CREATE TABLE IF NOT EXISTS harness_tasks (
      id TEXT PRIMARY KEY, title TEXT NOT NULL, prompt TEXT NOT NULL, status TEXT NOT NULL,
      progress INTEGER NOT NULL DEFAULT 0, current_step TEXT NOT NULL DEFAULT '',
      result TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
      created_at REAL NOT NULL, started_at REAL, finished_at REAL, cancel_requested INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_tasks_created ON harness_tasks(created_at DESC);
    CREATE TABLE IF NOT EXISTS harness_task_updates (
      id TEXT PRIMARY KEY, task_id TEXT NOT NULL, progress INTEGER NOT NULL,
      message TEXT NOT NULL, created_at REAL NOT NULL,
      FOREIGN KEY(task_id) REFERENCES harness_tasks(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS harness_notifications (
      id TEXT PRIMARY KEY, item_id TEXT NOT NULL, title TEXT NOT NULL, message TEXT NOT NULL,
      created_at REAL NOT NULL, read_at REAL,
      FOREIGN KEY(item_id) REFERENCES followup_items(id) ON DELETE CASCADE
    );
    """)
    return conn


class EventInput(BaseModel):
    source: str = Field(default="chat", min_length=1, max_length=40)
    content: str = Field(min_length=1, max_length=12000)
    priority: int = Field(default=2, ge=1, le=3)
    event_id: str | None = Field(default=None, max_length=120)


class ProcessInput(BaseModel):
    force: bool = False


class SignalInput(BaseModel):
    source: str = Field(min_length=1, max_length=40)
    modality: str = Field(pattern="^(text|audio|image|video|telemetry|system)$")
    event_type: str = Field(default="notification", min_length=1, max_length=60)
    content: str = Field(min_length=1, max_length=12000)
    payload: dict[str, Any] = Field(default_factory=dict)
    priority: int = Field(default=2, ge=1, le=3)
    occurred_at: float | None = None
    event_id: str | None = Field(default=None, max_length=120)


class TaskInput(BaseModel):
    title: str = Field(min_length=1, max_length=180)
    prompt: str = Field(min_length=1, max_length=12000)
    task_type: str = Field(default="memory_summary", pattern="^(memory_summary|event_digest)$")


class MemoryInput(BaseModel):
    kind: str = Field(pattern="^(person|project|topic|meeting)$")
    title: str = Field(min_length=1, max_length=180)
    summary: str = Field(default="", max_length=3000)
    details: str = Field(default="", max_length=12000)
    source: str = Field(default="user confirmed", max_length=120)
    source_event_id: str | None = None
    confirmed: bool = True


class MemoryPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=180)
    summary: str | None = Field(default=None, max_length=3000)
    details: str | None = Field(default=None, max_length=12000)
    source: str | None = Field(default=None, max_length=120)
    confirmed: bool | None = None


class FollowupInput(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    details: str = Field(default="", max_length=12000)
    due_at: float | None = None
    priority: int = Field(default=2, ge=1, le=3)
    memory_id: str | None = None
    source_event_id: str | None = None


class CandidateDecision(BaseModel):
    decision: str = Field(pattern="^(confirm|reject)$")
    title: str | None = Field(default=None, min_length=1, max_length=240)
    summary: str | None = Field(default=None, max_length=3000)
    details: str | None = Field(default=None, max_length=12000)
    due_at: float | None = None
    priority: int | None = Field(default=None, ge=1, le=3)


class FollowupPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=240)
    details: str | None = Field(default=None, max_length=12000)
    due_at: float | None = None
    priority: int | None = Field(default=None, ge=1, le=3)
    memory_id: str | None = None
    status: str | None = Field(default=None, pattern="^(open|done|dismissed)$")


def _dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


def _fingerprint(source: str, content: str) -> str:
    normalized = " ".join(content.casefold().split())
    return hashlib.sha256(f"{source.casefold()}\0{normalized}".encode()).hexdigest()


def _daily_calls(conn: sqlite3.Connection) -> int:
    day_start = time.time() - (time.time() % 86400)
    row = conn.execute("SELECT COALESCE(SUM(model_calls),0) AS n FROM harness_runs WHERE created_at >= ?", (day_start,)).fetchone()
    return int(row["n"])


def _decide_event(conn: sqlite3.Connection, event: dict[str, Any]) -> dict[str, Any]:
    """Explainable system-1 decision using event text, memories and open follow-ups."""
    content = event["content"].strip()
    lowered = content.casefold()
    all_memories = conn.execute("SELECT id,kind,title,summary,details FROM memory_entries WHERE confirmed=1 ORDER BY updated_at DESC LIMIT 100").fetchall()
    memories = [row for row in all_memories if row["title"].casefold() in lowered or any(part and part.casefold() in lowered for part in row["summary"].split()[:8])]
    memories = memories[:8]
    # For English or space-delimited names, also use a conservative SQLite text search.
    if not memories:
        tokens = [token for token in content.replace("，", " ").replace("。", " ").split() if len(token) >= 2][:12]
        if tokens:
            clauses = " OR ".join("title LIKE ? OR summary LIKE ? OR details LIKE ?" for _ in tokens)
            args = [value for token in tokens for value in (f"%{token}%", f"%{token}%", f"%{token}%")]
            memories = conn.execute(f"SELECT id,kind,title,summary,details FROM memory_entries WHERE confirmed=1 AND ({clauses}) ORDER BY updated_at DESC LIMIT 8", args).fetchall()
    memory_ids = [row["id"] for row in memories]
    urgent_words = ("立即", "马上", "紧急", "尽快", "现在处理", "今天必须", "取消", "故障", "逾期")
    follow_words = ("截止", "之前", "前发", "记得", "跟进", "回复", "等待", "准备", "安排", "明天", "周五", "下周", "会议")
    silent_words = ("谢谢", "收到", "好的", "了解", "已完成", "不用了", "仅供参考")
    if event["priority"] >= 3 or any(word in content for word in urgent_words):
        action, reason = "tell_now", "事件标记为紧急，或包含需要立即处理的表达。"
    elif any(word in content for word in silent_words) and not any(word in content for word in follow_words):
        action, reason = "silent", "内容像确认、感谢或已完成反馈，没有发现新的行动。"
    elif any(word in content for word in follow_words):
        action, reason = "follow_up", "检测到截止时间、等待回复或后续动作；先安排跟进，避免立刻打扰。"
    else:
        action, reason = "silent", "当前没有检测到紧急性或明确后续动作。"
    if memory_ids:
        reason += f" 已匹配 {len(memory_ids)} 条已确认记忆：" + "、".join(row["title"] for row in memories[:3]) + "。"
    return {"action": action, "reason": reason, "memory_ids": memory_ids}


def _extract_candidates(conn: sqlite3.Connection, event: dict[str, Any], decision: dict[str, Any], created_at: float) -> None:
    """Create reviewable candidates; nothing enters Wiki until the user confirms."""
    content = event["content"].strip()
    person_match = next((part for part in content.replace("，", " ").replace("。", " ").split() if any(mark in part for mark in ("老师", "同学", "客户", "经理", "医生"))), None)
    if person_match:
        conn.execute("INSERT INTO harness_candidates(id,event_id,kind,title,summary,details,priority,created_at) VALUES(?,?,?,?,?,?,?,?)",
                     (str(uuid.uuid4()), event["id"], "person", person_match[:80], "从事件中识别到的人物，待确认后写入 Wiki。", content, event["priority"], created_at))
    if any(word in content for word in ("项目", "申请", "课程", "装修", "旅行")):
        title = next((part for part in content.replace("，", " ").replace("。", " ").split() if any(mark in part for mark in ("项目", "申请", "课程", "装修", "旅行"))), "相关事项")
        conn.execute("INSERT INTO harness_candidates(id,event_id,kind,title,summary,details,priority,created_at) VALUES(?,?,?,?,?,?,?,?)",
                     (str(uuid.uuid4()), event["id"], "project", title[:80], "从事件中识别到的项目背景，待确认后写入 Wiki。", content, event["priority"], created_at))
    if decision["action"] in ("tell_now", "follow_up"):
        conn.execute("INSERT INTO harness_candidates(id,event_id,kind,title,summary,details,due_at,priority,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                     (str(uuid.uuid4()), event["id"], "followup", content[:120], "从事件中识别到的潜在跟进事项，确认后才会建立正式待办。", decision["reason"], (created_at if decision["action"] == "tell_now" else created_at + 86400), event["priority"], created_at))


def _send_due_reminders(conn: sqlite3.Connection, now: float | None = None) -> int:
    current = now or time.time()
    due = conn.execute("SELECT id,title,due_at FROM followup_items WHERE status='open' AND due_at IS NOT NULL AND due_at<=? AND reminder_sent_at IS NULL", (current,)).fetchall()
    for item in due:
        conn.execute("INSERT INTO harness_notifications(id,item_id,title,message,created_at) VALUES(?,?,?,?,?)",
                     (str(uuid.uuid4()), item["id"], "跟进提醒", f"{item['title']} · 已到提醒时间", current))
        conn.execute("UPDATE followup_items SET reminder_sent_at=?,updated_at=? WHERE id=?", (current,current,item["id"]))
    return len(due)


@router.get("/status")
def status() -> dict[str, Any]:
    with _connect() as conn:
        _send_due_reminders(conn)
        queued = conn.execute("SELECT COUNT(*) AS n FROM harness_events WHERE status='queued'").fetchone()["n"]
        recent = conn.execute("SELECT id,source,content,priority,status,created_at,processed_at,result,call_mode FROM harness_events ORDER BY created_at DESC LIMIT 30").fetchall()
        runs = conn.execute("SELECT id,event_count,priority,status,result,model_calls,input_chars,created_at FROM harness_runs ORDER BY created_at DESC LIMIT 20").fetchall()
        open_items = conn.execute("SELECT f.*,m.title AS memory_title FROM followup_items f LEFT JOIN memory_entries m ON m.id=f.memory_id ORDER BY CASE WHEN f.status='open' THEN 0 ELSE 1 END, f.due_at IS NULL, f.due_at ASC, f.updated_at DESC LIMIT 100").fetchall()
        memories = conn.execute("SELECT * FROM memory_entries ORDER BY updated_at DESC LIMIT 100").fetchall()
        notifications = conn.execute("SELECT * FROM harness_notifications ORDER BY created_at DESC LIMIT 30").fetchall()
        decisions = conn.execute("SELECT * FROM harness_decisions ORDER BY created_at DESC LIMIT 50").fetchall()
        candidates = conn.execute("SELECT c.*,e.source AS event_source,e.content AS event_content FROM harness_candidates c LEFT JOIN harness_events e ON e.id=c.event_id WHERE c.status='pending' ORDER BY c.created_at DESC LIMIT 50").fetchall()
        tasks = conn.execute("SELECT * FROM harness_tasks ORDER BY created_at DESC LIMIT 50").fetchall()
        task_updates = conn.execute("SELECT * FROM harness_task_updates ORDER BY created_at DESC LIMIT 100").fetchall()
        return {"queued": queued, "dailyCalls": _daily_calls(conn), "dailyBudget": DAILY_CALL_BUDGET,
                "windowSeconds": BATCH_WINDOW_SECONDS, "queueLimit": MAX_QUEUED_EVENTS, "modelConfigured": bool(os.getenv("DEEPSEEK_API_KEY")),
                "events": _dicts(recent), "runs": _dicts(runs), "items": _dicts(open_items),
                "memories": _dicts(memories), "notifications": _dicts(notifications), "decisions": _dicts(decisions), "candidates": _dicts(candidates), "tasks": _dicts(tasks), "taskUpdates": _dicts(task_updates)}


@router.post("/events")
def add_event(payload: EventInput) -> dict[str, Any]:
    now = time.time()
    event_id = payload.event_id or str(uuid.uuid4())
    fp = _fingerprint(payload.source, payload.content)
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        duplicate = conn.execute("SELECT id FROM harness_events WHERE fingerprint=? AND created_at>? AND status IN ('queued','processing','processed') ORDER BY created_at DESC LIMIT 1", (fp, now - 86400)).fetchone()
        if duplicate:
            return {"accepted": False, "duplicate": True, "duplicateOf": duplicate["id"], "queued": conn.execute("SELECT COUNT(*) FROM harness_events WHERE status='queued'").fetchone()[0]}
        queued = conn.execute("SELECT COUNT(*) AS n FROM harness_events WHERE status='queued'").fetchone()["n"]
        if queued >= MAX_QUEUED_EVENTS:
            raise HTTPException(429, {"code": "event_queue_full", "message": "事件队列已满，请稍后重试", "queued": queued, "limit": MAX_QUEUED_EVENTS})
        try:
            conn.execute("INSERT INTO harness_events(id,source,content,priority,fingerprint,status,created_at) VALUES(?,?,?,?,?,'queued',?)", (event_id,payload.source.strip(),payload.content.strip(),payload.priority,fp,now))
        except sqlite3.IntegrityError:
            return {"accepted": False, "duplicate": True, "duplicateOf": event_id}
        count = conn.execute("SELECT COUNT(*) FROM harness_events WHERE status='queued'").fetchone()[0]
    return {"accepted": True, "eventId": event_id, "queued": count, "readyAfterSeconds": BATCH_WINDOW_SECONDS}


@router.post("/signals")
def add_signal(payload: SignalInput) -> dict[str, Any]:
    modality = payload.modality
    source = payload.source.strip()
    if source.casefold() in {"glasses", "camera", "wearable", "mic", "microphone", "smart_glasses"} and modality not in {"audio", "image", "video"}:
        raise HTTPException(422, "硬件来源必须使用 audio、image 或 video 模态")
    if source.casefold() in {"device", "pa_device", "system_monitor", "os"} and modality != "system":
        raise HTTPException(422, "PA 运行设备来源必须使用 system 模态")
    event_id = payload.event_id or str(uuid.uuid4())
    now = time.time()
    content = f"[{modality}/{payload.event_type}] {payload.content.strip()}"
    event = add_event(EventInput(source=source, content=content, priority=payload.priority, event_id=event_id))
    if not event.get("accepted"):
        return {**event, "signalStored": False}
    try:
        with _connect() as conn:
            conn.execute("INSERT INTO harness_signals(event_id,modality,event_type,payload_json,occurred_at,schema_version) VALUES(?,?,?,?,?,1)",
                         (event_id, modality, payload.event_type, json.dumps(payload.payload, ensure_ascii=False), payload.occurred_at or now))
    except Exception:
        with _connect() as conn:
            conn.execute("UPDATE harness_events SET status='failed',result=? WHERE id=?", ("signal metadata persistence failed", event_id))
        raise
    return {**event, "signalStored": True, "schemaVersion": 1}


@router.get("/memories")
def list_memories(kind: str | None = None) -> dict[str, Any]:
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM memory_entries WHERE (? IS NULL OR kind=?) ORDER BY updated_at DESC", (kind,kind)).fetchall()
        return {"memories": _dicts(rows)}


@router.post("/memories")
def create_memory(payload: MemoryInput) -> dict[str, Any]:
    now, entry_id = time.time(), str(uuid.uuid4())
    with _connect() as conn:
        if payload.source_event_id and not conn.execute("SELECT 1 FROM harness_events WHERE id=?", (payload.source_event_id,)).fetchone():
            raise HTTPException(404, "来源事件不存在")
        conn.execute("INSERT INTO memory_entries(id,kind,title,summary,details,source,source_event_id,confirmed,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (entry_id,payload.kind,payload.title.strip(),payload.summary.strip(),payload.details.strip(),payload.source.strip(),payload.source_event_id,int(payload.confirmed),now,now))
        return {"ok": True, "id": entry_id}


@router.patch("/memories/{memory_id}")
def update_memory(memory_id: str, payload: MemoryPatch) -> dict[str, Any]:
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        return {"ok": True}
    changes["updated_at"] = time.time()
    changes = {k: (int(v) if k == "confirmed" else v) for k,v in changes.items()}
    with _connect() as conn:
        if not conn.execute("SELECT 1 FROM memory_entries WHERE id=?", (memory_id,)).fetchone():
            raise HTTPException(404, "记忆页面不存在")
        conn.execute(f"UPDATE memory_entries SET {','.join(f'{k}=?' for k in changes)} WHERE id=?", (*changes.values(),memory_id))
    return {"ok": True}


@router.delete("/memories/{memory_id}")
def delete_memory(memory_id: str) -> dict[str, Any]:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM memory_entries WHERE id=?", (memory_id,))
        if cur.rowcount == 0:
            raise HTTPException(404, "记忆页面不存在")
    return {"ok": True}


@router.get("/memories/search")
def search_memories(q: str = Query(min_length=1, max_length=300)) -> dict[str, Any]:
    query = f"%{q.strip()}%"
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM memory_entries WHERE title LIKE ? OR summary LIKE ? OR details LIKE ? ORDER BY confirmed DESC, updated_at DESC LIMIT 20",
            (query, query, query),
        ).fetchall()
        return {"memories": _dicts(rows)}


def _task_cancelled(task_id: str) -> bool:
    with _connect() as conn:
        row = conn.execute("SELECT cancel_requested FROM harness_tasks WHERE id=?", (task_id,)).fetchone()
        return not row or bool(row["cancel_requested"])


def _update_task(task_id: str, progress: int, message: str) -> None:
    now = time.time()
    with _connect() as conn:
        conn.execute("UPDATE harness_tasks SET progress=?,current_step=? WHERE id=?", (progress, message, task_id))
        conn.execute("INSERT INTO harness_task_updates VALUES(?,?,?,?,?)", (str(uuid.uuid4()), task_id, progress, message, now))


def _query_terms(prompt: str) -> list[str]:
    import re
    text = prompt.casefold()
    for phrase in ("帮我", "请把", "请帮我", "整理", "总结", "汇总", "相关", "最近", "本周", "本月", "上周", "进展", "情况", "当前", "内容", "记录", "信息", "数据", "哪些", "如何", "一下"):
        text = text.replace(phrase, " ")
    tokens = re.findall(r"[a-z0-9][a-z0-9._-]*|[\u4e00-\u9fff]+", text)
    terms: list[str] = []
    for token in tokens:
        if re.fullmatch(r"[\u4e00-\u9fff]+", token):
            terms.append(token)
        elif len(token) >= 2:
            terms.append(token)
    stop = {"项目", "最近", "情况", "内容", "记录", "跟进", "事项", "当前", "关于", "以及", "和", "的", "了", "吗", "吧", "这个", "那个"}
    return list(dict.fromkeys(term for term in terms if term not in stop and len(term) >= 2))


def _rank_records(records: list[sqlite3.Row], fields: tuple[str, ...], terms: list[str]) -> list[tuple[int, sqlite3.Row]]:
    if not terms:
        return [(0, row) for row in records]
    ranked = []
    for row in records:
        text = " ".join(str(row[field] or "").casefold() for field in fields)
        matched = {term for term in terms if term in text}
        if matched:
            title = str(row[fields[0]] or "").casefold()
            score = sum(2 if term in title else 1 for term in matched)
            ranked.append((score, row))
    return sorted(ranked, key=lambda pair: pair[0], reverse=True)


def _load_task_sources(prompt: str) -> tuple[list[tuple[int, sqlite3.Row]], list[tuple[int, sqlite3.Row]], list[tuple[int, sqlite3.Row]], int]:
    terms = _query_terms(prompt)
    with _connect() as conn:
        memories = conn.execute("SELECT kind,title,summary,details,source,updated_at FROM memory_entries WHERE confirmed=1 ORDER BY updated_at DESC LIMIT 100").fetchall()
        events = conn.execute("SELECT source,content,priority,created_at FROM harness_events WHERE status='processed' ORDER BY created_at DESC LIMIT 50").fetchall()
        items = conn.execute("SELECT title,details,due_at,priority,status FROM followup_items WHERE status='open' ORDER BY priority DESC,due_at ASC LIMIT 50").fetchall()
    return (_rank_records(memories, ("title", "summary", "details"), terms),
            _rank_records(events, ("content", "source"), terms),
            _rank_records(items, ("title", "details"), terms), len(terms))


def _relevance_note(score: int, term_count: int) -> str:
    if term_count == 0:
        return "未指定检索词，按最近记录展示"
    matched = (score + 1) // 2
    return f"关键词覆盖 {matched}/{term_count}，加权分 {score}"


def _dedupe_ranked(records: list[tuple[int, sqlite3.Row]], fields: tuple[str, ...], limit: int) -> list[tuple[int, sqlite3.Row]]:
    result = []
    seen = set()
    for score, row in records:
        signature = " ".join(str(row[field] or "").casefold() for field in fields)
        if signature in seen:
            continue
        seen.add(signature)
        result.append((score, row))
        if len(result) >= limit:
            break
    return result


def _build_memory_summary(prompt: str, sources: tuple[list[tuple[int, sqlite3.Row]], list[tuple[int, sqlite3.Row]], list[tuple[int, sqlite3.Row]], int] | None = None) -> str:
    memories, events, items, term_count = sources or _load_task_sources(prompt)
    memories = _dedupe_ranked(memories, ("title", "summary", "details"), 20)
    items = _dedupe_ranked(items, ("title", "details"), 20)
    events = _dedupe_ranked(events, ("source", "content"), 10)
    lines = [f"个人记忆总结：{prompt}", "", "## 已确认 Wiki"]
    lines += [f"- [{m['kind']}] {m['title']}：{m['summary'] or m['details'][:240]}（来源：{m['source'] or '未填写'}；更新：{time.strftime('%Y-%m-%d', time.localtime(m['updated_at']))}；{_relevance_note(score, term_count)}）" for score, m in memories] or ["- 没有找到匹配的已确认记忆。"]
    lines += ["", "## 相关待跟进事项"]
    lines += [f"- {i['title']}：{i['details'][:220]}（优先级 {i['priority']}；提醒时间：{time.strftime('%Y-%m-%d %H:%M', time.localtime(i['due_at'])) if i['due_at'] else '未设置'}；{_relevance_note(score, term_count)}）" for score, i in items] or ["- 没有找到匹配的未完成事项。"]
    lines += ["", "## 相关事件线索"]
    lines += [f"- [{e['source']}] {e['content'][:280]}（{_relevance_note(score, term_count)}）" for score, e in events] or ["- 没有找到匹配的已处理事件。"]
    lines += ["", "以上内容来自本地已确认记忆、处理记录和开放事项；相关度用于说明关键词命中，不代表事实置信度。"]
    return "\n".join(lines)


def _build_event_digest(prompt: str, sources: tuple[list[tuple[int, sqlite3.Row]], list[tuple[int, sqlite3.Row]], list[tuple[int, sqlite3.Row]], int] | None = None) -> str:
    _, events, items, term_count = sources or _load_task_sources(prompt)
    events = _dedupe_ranked(events, ("source", "content"), 30)
    items = _dedupe_ranked(items, ("title", "details"), 20)
    lines = [f"相关事件摘要：{prompt}", "", "## 已处理事件"]
    lines += [f"- {time.strftime('%Y-%m-%d %H:%M', time.localtime(e['created_at']))} [{e['source']}] {e['content'][:360]}（优先级 {e['priority']}；{_relevance_note(score, term_count)}）" for score, e in events] or ["- 没有找到匹配的已处理事件。"]
    lines += ["", "## 仍开放的后续事项"]
    lines += [f"- {i['title']}：{i['details'][:220]}（{_relevance_note(score, term_count)}）" for score, i in items] or ["- 没有找到匹配的开放事项。"]
    lines += ["", "本摘要只整理已有记录，不推断事件之间的因果关系；相关度反映关键词命中，不代表事实置信度。"]
    return "\n".join(lines)


async def _run_background_task(task_id: str, title: str, prompt: str, task_type: str) -> None:
    try:
        with _connect() as conn:
            conn.execute("UPDATE harness_tasks SET status='running',started_at=? WHERE id=?", (time.time(), task_id))
        _update_task(task_id, 10, "解析任务要求")
        await asyncio.sleep(0)
        if _task_cancelled(task_id):
            with _connect() as conn:
                conn.execute("UPDATE harness_tasks SET status='cancelled',finished_at=?,current_step=? WHERE id=?", (time.time(), "已停止", task_id))
            return
        _update_task(task_id, 35, "检索本地记忆、事件和事项")
        sources = await asyncio.to_thread(_load_task_sources, prompt)
        if _task_cancelled(task_id):
            with _connect() as conn:
                conn.execute("UPDATE harness_tasks SET status='cancelled',finished_at=?,current_step=? WHERE id=?", (time.time(), "已停止", task_id))
            return
        _update_task(task_id, 70, "根据任务类型整理结果")
        result = await asyncio.to_thread(_build_memory_summary if task_type == "memory_summary" else _build_event_digest, prompt, sources)
        if _task_cancelled(task_id):
            with _connect() as conn:
                conn.execute("UPDATE harness_tasks SET status='cancelled',finished_at=?,current_step=? WHERE id=?", (time.time(), "已停止", task_id))
            return
        with _connect() as conn:
            conn.execute("UPDATE harness_tasks SET status='completed',progress=100,current_step=?,result=?,finished_at=? WHERE id=?", ("已完成", result, time.time(), task_id))
            conn.execute("INSERT INTO harness_task_updates VALUES(?,?,?,?,?)", (str(uuid.uuid4()), task_id, 100, "结果已生成", time.time()))
    except Exception as exc:
        with _connect() as conn:
            conn.execute("UPDATE harness_tasks SET status='failed',error=?,finished_at=?,current_step=? WHERE id=?", (f"{type(exc).__name__}: {exc}",time.time(),"执行失败",task_id))
    finally:
        _task_workers.pop(task_id, None)


@router.post("/tasks")
async def create_background_task(payload: TaskInput) -> dict[str, Any]:
    task_id, now = str(uuid.uuid4()), time.time()
    with _connect() as conn:
        conn.execute("INSERT INTO harness_tasks(id,title,prompt,status,progress,current_step,created_at) VALUES(?,?,?,?,?,?,?)", (task_id,payload.title.strip(),payload.prompt.strip(),"queued",0,"等待后台执行",now))
    worker = asyncio.create_task(_run_background_task(task_id,payload.title.strip(),payload.prompt.strip(),payload.task_type))
    _task_workers[task_id] = worker
    return {"ok": True, "taskId": task_id, "status": "queued"}


@router.post("/tasks/{task_id}/stop")
async def stop_background_task(task_id: str) -> dict[str, Any]:
    with _connect() as conn:
        row = conn.execute("SELECT status FROM harness_tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            raise HTTPException(404, "后台任务不存在")
        if row["status"] in ("completed", "failed", "cancelled"):
            return {"ok": True, "status": row["status"]}
        conn.execute("UPDATE harness_tasks SET cancel_requested=1,current_step=? WHERE id=?", ("等待停止",task_id))
    return {"ok": True, "status": "cancelling"}


@router.post("/candidates/{candidate_id}")
def decide_candidate(candidate_id: str, payload: CandidateDecision) -> dict[str, Any]:
    now = time.time()
    with _connect() as conn:
        candidate = conn.execute("SELECT * FROM harness_candidates WHERE id=? AND status='pending'", (candidate_id,)).fetchone()
        if not candidate:
            raise HTTPException(404, "候选项不存在或已经处理")
        if payload.decision == "reject":
            conn.execute("UPDATE harness_candidates SET status='rejected' WHERE id=?", (candidate_id,))
            return {"ok": True, "decision": "reject"}
        title = (payload.title or candidate["title"]).strip()
        summary = (payload.summary if payload.summary is not None else candidate["summary"]).strip()
        details = (payload.details if payload.details is not None else candidate["details"]).strip()
        due_at = payload.due_at if payload.due_at is not None else candidate["due_at"]
        priority = payload.priority if payload.priority is not None else candidate["priority"]
        if candidate["kind"] == "followup":
            item_id = str(uuid.uuid4())
            conn.execute("INSERT INTO followup_items(id,title,details,due_at,priority,status,source_event_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                         (item_id, title, details, due_at, priority, "open", candidate["event_id"], now, now))
            output = {"type": "item", "id": item_id}
        else:
            memory_id = str(uuid.uuid4())
            conn.execute("INSERT INTO memory_entries(id,kind,title,summary,details,source,source_event_id,confirmed,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (memory_id, candidate["kind"], title, summary, details, "用户确认的事件候选", candidate["event_id"], 1, now, now))
            output = {"type": "memory", "id": memory_id}
        conn.execute("UPDATE harness_candidates SET status='confirmed' WHERE id=?", (candidate_id,))
        return {"ok": True, "decision": "confirm", **output}


@router.post("/items")
def create_item(payload: FollowupInput) -> dict[str, Any]:
    now, item_id = time.time(), str(uuid.uuid4())
    with _connect() as conn:
        if payload.memory_id and not conn.execute("SELECT 1 FROM memory_entries WHERE id=?", (payload.memory_id,)).fetchone():
            raise HTTPException(404, "关联记忆不存在")
        if payload.source_event_id and not conn.execute("SELECT 1 FROM harness_events WHERE id=?", (payload.source_event_id,)).fetchone():
            raise HTTPException(404, "来源事件不存在")
        conn.execute("INSERT INTO followup_items(id,title,details,due_at,priority,memory_id,source_event_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                     (item_id,payload.title.strip(),payload.details.strip(),payload.due_at,payload.priority,payload.memory_id,payload.source_event_id,now,now))
    return {"ok": True, "id": item_id}


@router.patch("/items/{item_id}")
def update_item(item_id: str, payload: FollowupPatch) -> dict[str, Any]:
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        return {"ok": True}
    changes["updated_at"] = time.time()
    with _connect() as conn:
        if not conn.execute("SELECT 1 FROM followup_items WHERE id=?", (item_id,)).fetchone():
            raise HTTPException(404, "跟进事项不存在")
        conn.execute(f"UPDATE followup_items SET {','.join(f'{k}=?' for k in changes)} WHERE id=?", (*changes.values(),item_id))
    return {"ok": True}


async def _summarize(events: list[dict[str, Any]]) -> tuple[str, int, str]:
    text = "\n".join(f"[{e['source']} / priority {e['priority']}] {e['content']}" for e in events)
    if os.getenv("HARNESS_USE_LLM", "0") != "1" or not os.getenv("DEEPSEEK_API_KEY"):
        distinct: list[str] = []
        seen: set[str] = set()
        for event in events:
            content = event["content"].strip()
            key = " ".join(content.casefold().split())
            if key not in seen:
                seen.add(key)
                distinct.append(content)
        return f"演示处理：合并 {len(events)} 条事件。\n\n重点：\n" + "\n".join(f"- {s[:360]}" for s in distinct), 0, "mock"
    from deepseek import chat_completion
    response = await chat_completion(messages=[
        {"role": "system", "content": "你是个人事项跟进助手。归纳事件事实、潜在待办和需要用户确认的信息。不得将推测写成事实，不要擅自添加日期。"},
        {"role": "user", "content": text},
    ], tools=[], temperature=0.1, max_tokens=1200)
    usage = getattr(response, "usage", None)
    tokens = int(getattr(usage, "total_tokens", 0) or 0) if usage else 0
    return response.choices[0].message.content or "模型未返回内容。", 1, f"llm:{tokens} tokens"


async def _process_events_unlocked(force: bool = False) -> dict[str, Any]:
    now = time.time()
    with _connect() as conn:
        candidates = conn.execute("SELECT * FROM harness_events WHERE status='queued' AND (? OR created_at<=?) ORDER BY priority DESC, created_at ASC LIMIT ?", (1 if force else 0, now - BATCH_WINDOW_SECONDS, MAX_BATCH_EVENTS)).fetchall()
        if not candidates:
            return {"processed": False, "reason": "no_ready_events"}
        rows = _dicts(candidates)
        calls_used = _daily_calls(conn)
        will_call_model = os.getenv("HARNESS_USE_LLM", "0") == "1" and bool(os.getenv("DEEPSEEK_API_KEY"))
        if will_call_model and calls_used >= DAILY_CALL_BUDGET:
            return {"processed": False, "reason": "daily_model_budget_exhausted", "dailyCalls": calls_used, "dailyBudget": DAILY_CALL_BUDGET}
        ids = [r["id"] for r in rows]
        placeholders = ",".join("?" for _ in ids)
        conn.execute(f"UPDATE harness_events SET status='processing' WHERE id IN ({placeholders}) AND status='queued'", ids)
    try:
        result, calls, mode = await _summarize(rows)
        status_value = "processed"
    except Exception as exc:
        result, calls, mode = f"处理失败：{type(exc).__name__}: {exc}", 0, "error"
        status_value = "failed"
    finished, run_id = time.time(), str(uuid.uuid4())
    highest, input_chars = max(r["priority"] for r in rows), sum(len(r["content"]) for r in rows)
    decisions: list[dict[str, Any]] = []
    with _connect() as conn:
        conn.execute("INSERT INTO harness_runs VALUES(?,?,?,?,?,?,?,?,?)", (run_id,json.dumps([r["id"] for r in rows],ensure_ascii=False),len(rows),highest,status_value,result,calls,input_chars,finished))
        conn.execute(f"UPDATE harness_events SET status=?,processed_at=?,result=?,call_mode=? WHERE id IN ({placeholders})", (status_value,finished,result,mode,*[r["id"] for r in rows]))
        for event in rows:
            decision = _decide_event(conn, event)
            decisions.append({"eventId": event["id"], **decision})
            _extract_candidates(conn, event, decision, finished)
            conn.execute("INSERT INTO harness_decisions(id,run_id,event_id,action,reason,memory_ids,created_at) VALUES(?,?,?,?,?,?,?)",
                         (str(uuid.uuid4()), run_id, event["id"], decision["action"], decision["reason"], json.dumps(decision["memory_ids"], ensure_ascii=False), finished))
            if decision["action"] == "tell_now":
                item_id = str(uuid.uuid4())
                conn.execute("INSERT INTO followup_items(id,title,details,due_at,priority,status,memory_id,source_event_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                             (item_id, "立即关注：" + event["content"][:120], decision["reason"], finished, event["priority"], "open", decision["memory_ids"][0] if decision["memory_ids"] else None, event["id"], finished, finished))
                _send_due_reminders(conn, finished)
            elif decision["action"] == "follow_up":
                item_id = str(uuid.uuid4())
                conn.execute("INSERT INTO followup_items(id,title,details,due_at,priority,status,memory_id,source_event_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                             (item_id, "跟进：" + event["content"][:120], decision["reason"], finished + 86400, event["priority"], "open", decision["memory_ids"][0] if decision["memory_ids"] else None, event["id"], finished, finished))
    return {"processed": True, "runId": run_id, "eventCount": len(rows), "priority": highest, "modelCalls": calls, "mode": mode, "decisions": decisions}


async def process_events(force: bool = False) -> dict[str, Any]:
    global _event_processing_lock
    if _event_processing_lock is None:
        _event_processing_lock = asyncio.Lock()
    if _event_processing_lock.locked():
        return {"processed": False, "reason": "processing_in_progress"}
    async with _event_processing_lock:
        return await _process_events_unlocked(force)


async def _worker_loop() -> None:
    while True:
        try:
            await process_events()
            with _connect() as conn:
                _send_due_reminders(conn)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        await asyncio.sleep(1)


@router.post("/notifications/{notification_id}/read")
def mark_notification_read(notification_id: str) -> dict[str, Any]:
    with _connect() as conn:
        cur = conn.execute("UPDATE harness_notifications SET read_at=? WHERE id=? AND read_at IS NULL", (time.time(), notification_id))
        if cur.rowcount == 0 and not conn.execute("SELECT 1 FROM harness_notifications WHERE id=?", (notification_id,)).fetchone():
            raise HTTPException(404, "提醒不存在")
    return {"ok": True}


@router.post("/process")
async def process_now(payload: ProcessInput) -> dict[str, Any]:
    return await process_events(force=payload.force)


async def start_worker() -> None:
    global _worker
    if _worker is None or _worker.done():
        _worker = asyncio.create_task(_worker_loop())


async def stop_worker() -> None:
    global _worker
    if _worker and not _worker.done():
        _worker.cancel()
        try:
            await _worker
        except asyncio.CancelledError:
            pass
    _worker = None
