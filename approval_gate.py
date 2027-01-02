"""高危执行动作「执行前确认门禁」— 分级审批 + 自动快照 + 一键还原。

痛点：本机网页端执行写文件 / 终端命令 / RPI 阶段 3（Implement）时，模型可能
一次性修改多个核心文件，缺少「改前自动备份 + 高危操作弹窗审批」的硬保险。

设计：
- 风险分级：只读工具直接放行；写文件 / 终端命令 / 删除类工具走门禁；
- 门禁流程：自动快照目标文件 → SQLite 审批表落库（跨进程安全）→ SSE 推送
  tool_approval_required → 等待用户「允许 / 拒绝」→ 超时自动拒绝（fail-safe）；
- 一键还原：审批卡与任务结果都可触发快照还原（restore_snapshot）；
- 复用 event_bus 的 SQLite outbox：API 进程（聊天）与 Worker 进程（RPI）
  都能发布事件，前端 EventSource 统一接收。

审批表 tool_approvals 存于 tasks.sqlite3，与 background_tasks 同库，
跨进程读写天然安全（API 进程写决策，Worker 进程轮询决策）。
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

from task_queue import _write_tx, _connect, event_bus

# ─── 风险分级 ─────────────────────────────────────────────

# 只读工具：直接放行（本地内置 + 常见只读 MCP 工具名）
READONLY_TOOLS = {
    "local_text_read", "local-text-read", "list_files", "web_search", "web_browse",
    "calculator", "datetime_tool", "get_weather", "get_location",
    "unit_convert", "text_transform", "file_read", "grep", "glob",
    "read_file", "ls", "cat", "search",
    # 飞书本地项目文件只读咨询工具（带 path/query 参数，不能被误判为写操作）
    "feishu_list_files", "feishu_read_file", "feishu_search_files",
}

# 写文件类工具：触发门禁（改前快照 + 审批）
WRITE_TOOLS = {
    "file_edit", "write_file", "edit_file", "apply_patch",
    "create_file", "save_file", "file_write", "str_replace",
}

# 高危工具：删除 / 终端命令 / 任意执行类（门禁 + 更醒目的审批卡）
DANGER_TOOLS = {
    "shell", "terminal", "run_command", "execute_command", "bash",
    "delete_file", "rm", "remove_file", "unlink",
    "git_push", "git_commit", "drop_table", "truncate",
}

# 核心代码文件后缀：修改这些文件一律走门禁（不论工具名）
CORE_SUFFIXES = (".py", ".js", ".ts", ".jsx", ".tsx", ".json", ".toml",
                 ".yaml", ".yml", ".sql", ".sh", ".env", ".cfg", ".ini")

APPROVAL_TIMEOUT = 180.0   # 等待人工决策秒数；超时自动拒绝（fail-safe）
POLL_INTERVAL = 0.4        # 轮询决策间隔
MAX_SNAPSHOT_FILES = 32    # 单次快照上限（防止误传海量路径）

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_approvals (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL DEFAULT '',
    tool_name TEXT NOT NULL,
    args_json TEXT NOT NULL DEFAULT '{}',
    risk TEXT NOT NULL,
    targets_json TEXT NOT NULL DEFAULT '[]',
    snapshot_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'PENDING',
    created_at REAL NOT NULL,
    decided_at REAL
)
"""


def _ensure_schema() -> None:
    # 注意：不能用 executescript（它会隐式 COMMIT，破坏 _write_tx 的事务）
    with _write_tx() as conn:
        conn.execute(_SCHEMA)


def classify_tool_risk(tool_name: str, tool_args: dict[str, Any]) -> tuple[str, str]:
    """风险分级：返回 (level, reason)。level ∈ read / write / danger。"""
    name = str(tool_name or "").lower()
    args = tool_args or {}

    # 1) 工具名命中分级表
    if name in DANGER_TOOLS:
        return "danger", f"高危工具 {name}"
    if name in WRITE_TOOLS:
        return "write", f"写文件工具 {name}"
    if name in READONLY_TOOLS:
        return "read", ""

    # 2) 参数里出现目标路径：写类参数名 → write；删除/执行类参数名 → danger
    path_keys = ("path", "file", "file_path", "target", "filename", "dest")
    for key in path_keys:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            lowered = val.lower()
            if any(lowered.endswith(s) for s in CORE_SUFFIXES):
                if name in {"delete_file", "rm", "remove_file", "unlink"}:
                    return "danger", f"删除核心文件 {val}"
                return "write", f"修改核心文件 {val}"
            if name in {"delete_file", "rm", "remove_file", "unlink"}:
                return "danger", f"删除文件 {val}"
            return "write", f"写文件 {val}"

    # 3) 命令执行类参数
    if name in {"shell", "terminal", "run_command", "execute_command", "bash"}:
        return "danger", "终端命令执行"
    cmd = args.get("command") or args.get("cmd") or args.get("script")
    if isinstance(cmd, str) and cmd.strip() and name not in READONLY_TOOLS:
        return "danger", "命令执行参数"

    # 4) 未知工具默认放行（只读优先，避免误伤 MCP 只读工具）
    return "read", ""


def is_gated(tool_name: str, tool_args: dict[str, Any]) -> bool:
    """是否需要门禁（只读工具直接放行）。"""
    level, _ = classify_tool_risk(tool_name, tool_args)
    return level in ("write", "danger")


def _extract_targets(tool_name: str, tool_args: dict[str, Any]) -> list[str]:
    """从参数中提取目标文件路径（用于快照）。"""
    args = tool_args or {}
    for key in ("path", "file", "file_path", "target", "filename", "dest", "paths"):
        val = args.get(key)
        if isinstance(val, list):
            return [str(v) for v in val if str(v).strip()][:MAX_SNAPSHOT_FILES]
        if isinstance(val, str) and val.strip():
            return [val.strip()][:MAX_SNAPSHOT_FILES]
    return []


# ─── 快照备份 ─────────────────────────────────────────────

def make_snapshot(targets: list[str], snapshot_id: str | None = None) -> str:
    """把目标文件复制到 data/snapshots/{id}/，返回快照 ID（失败返回空串）。

    已不存在的文件跳过；目录展开只取文件。git 仓库内的改动另有 git 兜底，
    快照负责非 git 跟踪文件与「一键后悔」的确定性还原。
    """
    if not targets:
        return ""
    sid = snapshot_id or f"snap-{uuid.uuid4().hex[:12]}"
    root = Path("data") / "snapshots" / sid
    manifest: list[dict[str, Any]] = []
    try:
        root.mkdir(parents=True, exist_ok=True)
        for raw in targets[:MAX_SNAPSHOT_FILES]:
            p = Path(raw)
            if p.is_dir():
                files = [f for f in p.rglob("*") if f.is_file()]
            elif p.is_file():
                files = [p]
            else:
                continue
            for f in files:
                rel = f.relative_to(p.parent) if f.parent == p.parent else f
                dest = root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dest)
                manifest.append({"original": str(f), "backup": str(dest)})
        (root / "manifest.json").write_text(
            json.dumps({"snapshot_id": sid, "created_at": time.time(),
                        "files": manifest}, ensure_ascii=False, indent=2),
            encoding="utf-8")
        return sid
    except OSError:
        return ""


def restore_snapshot(snapshot_id: str) -> dict[str, Any]:
    """一键还原：把快照里的文件复制回原路径。"""
    root = Path("data") / "snapshots" / snapshot_id
    if not root.is_dir():
        return {"ok": False, "error": "快照不存在"}
    manifest = root / "manifest.json"
    if not manifest.is_file():
        return {"ok": False, "error": "快照清单缺失"}
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        restored = 0
        for item in data.get("files", []):
            src = Path(item["backup"])
            if not src.is_file():
                continue
            dst = Path(item["original"])
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            restored += 1
        return {"ok": True, "restored": restored, "snapshot_id": snapshot_id}
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": str(exc)}


# ─── 审批流程（SQLite 跨进程安全） ─────────────────────────

def request_approval(
    session_id: str,
    tool_name: str,
    tool_args: dict[str, Any],
    *,
    task_id: str = "",
) -> dict[str, Any] | None:
    """登记审批请求并发布 SSE 事件。返回审批记录；非门禁工具返回 None。"""
    if not is_gated(tool_name, tool_args):
        return None
    _ensure_schema()
    level, reason = classify_tool_risk(tool_name, tool_args)
    targets = _extract_targets(tool_name, tool_args)
    snapshot_id = make_snapshot(targets) if targets else ""
    approval_id = f"appr-{uuid.uuid4().hex[:12]}"

    with _write_tx() as conn:
        conn.execute(
            "INSERT INTO tool_approvals(id,session_id,tool_name,args_json,risk,"
            "targets_json,snapshot_id,status,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (approval_id, session_id[:80], tool_name[:80],
             json.dumps(tool_args, ensure_ascii=False, default=str)[:4000],
             level, json.dumps(targets, ensure_ascii=False), snapshot_id,
             "PENDING", time.time()),
        )
    event_bus.publish(
        topic="tasks",
        event_type="tool_approval_required",
        entity_id=approval_id,
        payload={
            "approval_id": approval_id,
            "session_id": session_id,
            "task_id": task_id,
            "tool_name": tool_name,
            "args_preview": json.dumps(tool_args, ensure_ascii=False, default=str)[:600],
            "risk": level,
            "reason": reason,
            "targets": targets,
            "snapshot_id": snapshot_id,
            "created_at": time.time(),
        },
    )
    return {
        "approval_id": approval_id, "risk": level, "reason": reason,
        "snapshot_id": snapshot_id, "targets": targets,
    }


def await_decision(approval_id: str, timeout: float = APPROVAL_TIMEOUT) -> dict[str, Any]:
    """等待人工决策（轮询 SQLite，API / Worker 两进程通用）。超时自动拒绝。"""
    deadline = time.monotonic() + max(5.0, timeout)
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT status FROM tool_approvals WHERE id=?", (approval_id,)
        ).fetchone()
    if row is None:
        return {"approved": False, "reason": "审批记录不存在"}
    while time.monotonic() < deadline:
        with closing(_connect()) as conn:
            row = conn.execute(
                "SELECT status FROM tool_approvals WHERE id=?", (approval_id,)
            ).fetchone()
        if row and row["status"] != "PENDING":
            return {"approved": row["status"] == "APPROVED",
                    "reason": "" if row["status"] == "APPROVED" else "用户拒绝或超时"}
        time.sleep(POLL_INTERVAL)
    # fail-safe：无人决策视为拒绝
    decide(approval_id, approved=False, reason="超时未决策，自动拒绝")
    return {"approved": False, "reason": "审批超时，已自动拒绝"}


def decide(approval_id: str, approved: bool, reason: str = "") -> dict[str, Any]:
    """写入决策并发布 tool_approval_decided 事件（前端可关闭卡片）。"""
    with _write_tx() as conn:
        cur = conn.execute(
            "UPDATE tool_approvals SET status=?, decided_at=? WHERE id=? AND status='PENDING'",
            ("APPROVED" if approved else "DENIED", time.time(), approval_id),
        )
        if cur.rowcount == 0:
            return {"ok": False, "error": "审批已决策或不存在"}
    event_bus.publish(
        topic="tasks",
        event_type="tool_approval_decided",
        entity_id=approval_id,
        payload={"approval_id": approval_id, "approved": approved,
                 "reason": reason[:200], "decided_at": time.time()},
    )
    return {"ok": True, "approved": approved}


def list_pending(session_id: str = "", limit: int = 20) -> list[dict[str, Any]]:
    """列出待决策审批（前端刷新恢复用）。"""
    _ensure_schema()
    query = "SELECT * FROM tool_approvals WHERE status='PENDING'"
    args: tuple[Any, ...] = ()
    if session_id:
        query += " AND session_id=?"
        args = (session_id,)
    with closing(_connect()) as conn:
        rows = conn.execute(query + " ORDER BY created_at LIMIT ?", (*args, limit)).fetchall()
    return [dict(r) for r in rows]
