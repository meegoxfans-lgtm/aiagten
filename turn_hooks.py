"""Turn 内生命周期钩子（Hooks）— 对标 Codex 的 Turn 内 Hooks 层。

Codex 把事件驱动拆成两层：Turn 内 Hooks（微观动作拦截，并发不互斥）+ 回合外
Automations（宏观后台任务）。本模块补齐前者：在每个 Turn 的关键节点暴露可配置
钩子，钩子是数据不是权重（改 JSON 即生效），本地规则实现、零模型调用。

生命周期点：
- before_tool_call  工具执行前（同步快速，可否决调用）
- after_tool_call   工具执行后（记录/审计）
- after_file_edit   文件编辑工具执行后（自动语法校验）
- on_turn_complete  Turn 结束后（后台异步，绝不阻塞回复）

内置钩子：
- audit          before/after_tool_call：工具调用写审计日志 + 事件总线
- syntax_check   after_file_edit：对 .py 内容做 compile() 语法校验
- high_risk_gate before_tool_call：高危写操作门禁（分级拦截 + 自动快照
                 + SSE 推送审批卡 + 等待允许/拒绝 + 一键还原）
- memory_refine  on_turn_complete：从本轮对话本地提炼候选（pending，待用户确认）
- fts_refresh    on_turn_complete：幂等刷新 wiki_memory_fts 索引

配置：data/turn_hooks.json（mtime 热重载），结构：
{"hooks": {"audit": {"enabled": true}, ...}}
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_HOOKS_DIR = Path(__file__).resolve().parent / "data"
_CONFIG_PATH = _HOOKS_DIR / "turn_hooks.json"

# 文件编辑类工具名：执行后触发 after_file_edit（当前 chat 工具集未包含，
# 注册钩子点后 MCP/未来工具接入即自动生效）
FILE_EDIT_TOOLS = {"file_edit", "write_file", "edit_file", "apply_patch"}


@dataclass
class HookOutcome:
    """单个钩子的执行结果。"""

    hook_id: str
    veto: bool = False
    error: str = ""
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class HookContext:
    """钩子执行上下文（只读快照）。"""

    session_id: str
    user_text: str = ""
    tool_name: str = ""
    tool_args: dict[str, Any] = field(default_factory=dict)
    tool_result: str = ""
    file_path: str = ""
    file_content: str = ""
    reply: str = ""


# ─── 配置（mtime 热重载） ─────────────────────────────────

_config_mtime: float | None = None
_config_cache: dict[str, dict[str, Any]] = {}


def _load_config() -> dict[str, dict[str, Any]]:
    """读取钩子配置；文件缺失时回退全默认（内置钩子按各自默认开关）。"""
    global _config_mtime, _config_cache
    try:
        mtime = _CONFIG_PATH.stat().st_mtime
    except OSError:
        return _config_cache or {}
    if mtime == _config_mtime:
        return _config_cache
    try:
        raw = json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
        hooks = {hid: {"enabled": bool(h.get("enabled", True))}
                 for hid, h in (raw.get("hooks") or {}).items()}
        _config_cache = hooks
        _config_mtime = mtime
        return hooks
    except (OSError, json.JSONDecodeError):
        return _config_cache or {}


def is_enabled(hook_id: str) -> bool:
    cfg = _load_config()
    return cfg.get(hook_id, {}).get("enabled", True)


def list_hooks() -> list[dict[str, Any]]:
    """全部钩子及其开关（管理 API 用）。"""
    builtin = ["audit", "syntax_check", "high_risk_gate", "memory_refine", "fts_refresh"]
    cfg = _load_config()
    return [{"id": hid, "enabled": cfg.get(hid, {}).get("enabled", True),
             "builtin": True} for hid in builtin]


def set_enabled(hook_id: str, enabled: bool) -> bool:
    """写配置并立即失效缓存。返回该钩子是否存在。"""
    if hook_id not in {"audit", "syntax_check", "high_risk_gate", "memory_refine", "fts_refresh"}:
        return False
    cfg = _load_config()
    cfg[hook_id] = {"enabled": bool(enabled)}
    _CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    _CONFIG_PATH.write_text(
        json.dumps({"hooks": cfg}, ensure_ascii=False, indent=2), encoding="utf-8")
    global _config_mtime
    _config_mtime = None
    return True


# ─── 内置钩子实现 ────────────────────────────────────────

_AUDIT_LOG = _HOOKS_DIR / "turn_hooks_audit.log"


def _hook_audit_before(ctx: HookContext) -> HookOutcome:
    """工具调用审计：写本地日志（失败不影响主流程）。"""
    try:
        with open(_AUDIT_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.time(), "phase": "before",
                                 "session": ctx.session_id, "tool": ctx.tool_name,
                                 "args": ctx.tool_args}, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return HookOutcome("audit")


def _hook_audit_after(ctx: HookContext) -> HookOutcome:
    try:
        with open(_AUDIT_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.time(), "phase": "after",
                                 "session": ctx.session_id, "tool": ctx.tool_name,
                                 "ok": not ctx.tool_result.startswith('{"error"'),
                                 "result_head": ctx.tool_result[:120]},
                                ensure_ascii=False) + "\n")
    except OSError:
        pass
    return HookOutcome("audit")


def _hook_high_risk_gate(ctx: HookContext) -> HookOutcome:
    """高危写操作门禁：只读放行；写文件/终端/删除类自动快照 + 登记审批。

    登记结果挂在 detail.approval_id 上，由编排器（async 上下文）调用
    approval_gate.await_decision 等待用户「允许/拒绝」——钩子本身保持同步快速。
    """
    try:
        import approval_gate

        if not approval_gate.is_gated(ctx.tool_name, ctx.tool_args):
            return HookOutcome("high_risk_gate", detail={"level": "read"})
        rec = approval_gate.request_approval(
            ctx.session_id, ctx.tool_name, ctx.tool_args)
        if rec is None:
            return HookOutcome("high_risk_gate", detail={"level": "read"})
        return HookOutcome("high_risk_gate", detail={
            "level": rec["risk"], "approval_id": rec["approval_id"],
            "snapshot_id": rec["snapshot_id"], "targets": rec["targets"],
        })
    except Exception as exc:  # noqa: BLE001 — 门禁故障不阻断主流程
        return HookOutcome("high_risk_gate", error=str(exc))


def _hook_syntax_check(ctx: HookContext) -> HookOutcome:
    """文件编辑后语法校验：.py 内容 compile()，非 .py 跳过。"""
    if not ctx.file_path.endswith(".py") or not ctx.file_content.strip():
        return HookOutcome("syntax_check", detail={"skipped": True})
    try:
        compile(ctx.file_content, ctx.file_path, "exec")
        return HookOutcome("syntax_check", detail={"ok": True})
    except SyntaxError as exc:
        return HookOutcome("syntax_check", error=f"语法错误: 第 {exc.lineno} 行 {exc.msg}")


def _hook_memory_refine(ctx: HookContext) -> HookOutcome:
    """Turn 结束后的本地记忆提炼：从对话内容提取候选（pending，待确认）。

    复用 harness 的候选提取逻辑——确认前绝不入 Wiki，保持闭环沉淀纪律。
    """
    if not (ctx.user_text or ctx.reply):
        return HookOutcome("memory_refine", detail={"skipped": "empty"})
    try:
        import harness
        from harness import _extract_candidates

        now = time.time()
        event = {"id": f"chat-{ctx.session_id}-{int(now * 1000)}",
                 "source": "chat", "session_id": ctx.session_id,
                 "content": f"[chat] {ctx.user_text}",
                 "priority": 2, "urgent": 0}
        from contextlib import closing

        with closing(sqlite3.connect(harness.DB_PATH)) as conn, conn:
            _extract_candidates(conn, event,
                               {"action": "tell_now",
                                "reason": "从本轮对话提炼，待确认后生效"}, now)
        return HookOutcome("memory_refine")
    except Exception as exc:  # noqa: BLE001
        return HookOutcome("memory_refine", error=str(exc))


def _hook_fts_refresh(ctx: HookContext) -> HookOutcome:
    """幂等刷新 Wiki FTS5 索引（修复 ensure_index 静默失败导致索引缺失）。"""
    try:
        import harness
        import wiki_recall
        from contextlib import closing

        with closing(sqlite3.connect(harness.DB_PATH)) as conn, conn:
            wiki_recall.ensure_index(conn)
        return HookOutcome("fts_refresh")
    except Exception as exc:  # noqa: BLE001
        return HookOutcome("fts_refresh", error=str(exc))


# ─── 生命周期点 ──────────────────────────────────────────

_BEFORE_HOOKS = {"audit": _hook_audit_before, "high_risk_gate": _hook_high_risk_gate}
_AFTER_HOOKS = {"audit": _hook_audit_after}
_FILE_HOOKS = {"syntax_check": _hook_syntax_check}
_TURN_HOOKS = {"memory_refine": _hook_memory_refine, "fts_refresh": _hook_fts_refresh}


def fire_before_tool_call(ctx: HookContext) -> list[HookOutcome]:
    """工具执行前：任一钩子否决则调用被拦截。"""
    outcomes: list[HookOutcome] = []
    for hook_id, fn in _BEFORE_HOOKS.items():
        if not is_enabled(hook_id):
            continue
        try:
            outcomes.append(fn(ctx))
        except Exception as exc:  # noqa: BLE001
            outcomes.append(HookOutcome(hook_id, error=str(exc)))
    vetoed = any(o.veto for o in outcomes)
    return outcomes + [HookOutcome("veto", veto=True)] if vetoed else outcomes


def fire_after_tool_call(ctx: HookContext) -> list[HookOutcome]:
    outcomes: list[HookOutcome] = []
    for hook_id, fn in _AFTER_HOOKS.items():
        if not is_enabled(hook_id):
            continue
        try:
            outcomes.append(fn(ctx))
        except Exception as exc:  # noqa: BLE001
            outcomes.append(HookOutcome(hook_id, error=str(exc)))
    # 文件编辑类工具自动触发 after_file_edit 钩子
    if ctx.tool_name in FILE_EDIT_TOOLS:
        outcomes.extend(fire_after_file_edit(ctx))
    return outcomes


def fire_after_file_edit(ctx: HookContext) -> list[HookOutcome]:
    outcomes: list[HookOutcome] = []
    for hook_id, fn in _FILE_HOOKS.items():
        if not is_enabled(hook_id):
            continue
        try:
            outcomes.append(fn(ctx))
        except Exception as exc:  # noqa: BLE001
            outcomes.append(HookOutcome(hook_id, error=str(exc)))
    return outcomes


def fire_on_turn_complete(ctx: HookContext) -> list[HookOutcome]:
    """Turn 结束钩子：同步返回结果，但约定由调用方在 emit_done 后后台执行。"""
    outcomes: list[HookOutcome] = []
    for hook_id, fn in _TURN_HOOKS.items():
        if not is_enabled(hook_id):
            continue
        try:
            outcomes.append(fn(ctx))
        except Exception as exc:  # noqa: BLE001
            outcomes.append(HookOutcome(hook_id, error=str(exc)))
    return outcomes
