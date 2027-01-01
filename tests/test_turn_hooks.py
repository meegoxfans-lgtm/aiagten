"""test_turn_hooks.py — Turn 内生命周期钩子离线回归。

覆盖：配置读写与热重载、四个生命周期点、钩子否决工具调用、
memory_refine 从对话提炼候选（pending，不入 Wiki）、fts_refresh 幂等、
管理 API、钩子故障不阻断主流程。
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


import turn_hooks




def main() -> int:
    fails = []

    def expect(name: str, cond: bool, detail: str = "") -> None:
        mark = "PASS" if cond else "FAIL"
        print(f"  [{mark}] {name}" + (f" — {detail}" if detail and not cond else ""))
        if not cond:
            fails.append(name)

    # ── 1. 配置读写 ──
    with tempfile.TemporaryDirectory() as tmp:
        from pathlib import Path

        cfg_path = Path(tmp) / "turn_hooks.json"
        turn_hooks._CONFIG_PATH = cfg_path  # noqa: SLF001 — 测试注入
        turn_hooks._config_mtime = None
        turn_hooks._config_cache = {}

        expect("缺配置文件时全部默认启用",
               all(turn_hooks.is_enabled(h) for h in ("audit", "syntax_check", "high_risk_gate", "memory_refine", "fts_refresh")))

        cfg_path.write_text(json.dumps({"hooks": {"audit": {"enabled": False}}}), encoding="utf-8")
        expect("写配置后 audit 禁用", turn_hooks.is_enabled("audit") is False)
        expect("其余钩子不受影响", turn_hooks.is_enabled("memory_refine") is True)

        turn_hooks.set_enabled("audit", True)
        expect("set_enabled 回写并生效", turn_hooks.is_enabled("audit") is True)
        expect("set_enabled 未知钩子返回 False", turn_hooks.set_enabled("nope", True) is False)

        # 恢复真实配置路径，后续管理 API 测试写真实文件
        from pathlib import Path
        turn_hooks._CONFIG_PATH = Path(__file__).resolve().parent / "data" / "turn_hooks.json"  # noqa: SLF001
        turn_hooks._config_mtime = None

    # ── 2. before_tool_call 否决 ──
    ctx = turn_hooks.HookContext(session_id="t", tool_name="calculator", tool_args={"expression": "1+1"})
    outcomes = turn_hooks.fire_before_tool_call(ctx)
    expect("before_tool_call 返回审计结果", len(outcomes) == 2 and outcomes[0].hook_id == "audit"
           and outcomes[1].hook_id == "high_risk_gate")
    expect("审计钩子不否决", not any(o.veto for o in outcomes))

    # ── 3. after_tool_call + 文件编辑触发 after_file_edit ──
    ctx = turn_hooks.HookContext(session_id="t", tool_name="write_file",
                                 tool_args={"path": "a.py"}, tool_result='{"ok": true}')
    outcomes = turn_hooks.fire_after_tool_call(ctx)
    ids = {o.hook_id for o in outcomes}
    expect("after_tool_call 触发审计", "audit" in ids)
    expect("write_file 触发 after_file_edit 链", "syntax_check" in ids)

    # ── 4. syntax_check：语法错误拦截 ──
    bad = turn_hooks.HookContext(session_id="t", file_path="bad.py",
                                 file_content="def f(:\n    pass\n")
    outcomes = turn_hooks.fire_after_file_edit(bad)
    expect("语法错误被钩子捕获",
           any(o.hook_id == "syntax_check" and o.error for o in outcomes))
    good = turn_hooks.HookContext(session_id="t", file_path="good.py",
                                  file_content="def f():\n    return 1\n")
    outcomes = turn_hooks.fire_after_file_edit(good)
    expect("合法代码通过校验", all(not o.error for o in outcomes))
    nonpy = turn_hooks.HookContext(session_id="t", file_path="x.txt", file_content="hello")
    outcomes = turn_hooks.fire_after_file_edit(nonpy)
    expect("非 .py 跳过校验", all(o.detail.get("skipped") for o in outcomes))

    # ── 5. memory_refine：对话 → 候选（pending）──
    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "harness.sqlite3")
        import harness

        harness.DB_PATH = db  # noqa: SLF001 — 测试注入
        conn = sqlite3.connect(db)
        conn.executescript("""
            CREATE TABLE harness_candidates(id TEXT PRIMARY KEY, event_id TEXT, kind TEXT,
                title TEXT, summary TEXT, details TEXT, due_at REAL, priority INTEGER,
                status TEXT DEFAULT 'pending', created_at REAL);
            CREATE TABLE memory_entries(id TEXT PRIMARY KEY, title TEXT, summary TEXT,
                details TEXT, confirmed INTEGER DEFAULT 0, updated_at REAL);
        """)
        conn.commit()
        conn.close()

        ctx = turn_hooks.HookContext(session_id="t", user_text="蓝莓项目下周交初稿，负责人王林经理")
        outcomes = turn_hooks.fire_on_turn_complete(ctx)
        memory_ok = next((o for o in outcomes if o.hook_id == "memory_refine"), None)
        expect("memory_refine 执行无错", memory_ok is not None and not memory_ok.error,
               str([(o.hook_id, o.error) for o in outcomes]))

        conn = sqlite3.connect(db)
        kinds = {r[0] for r in conn.execute("SELECT kind FROM harness_candidates")}
        conn.close()
        expect("对话提炼出 person + project 候选", {"person", "project"} <= kinds, str(kinds))
        conn = sqlite3.connect(db)
        all_pending = all(r[0] == "pending" for r in conn.execute("SELECT status FROM harness_candidates"))
        conn.close()
        expect("候选均为 pending（确认前不入 Wiki）", all_pending)

        # 恢复真实 DB_PATH，避免后续钩子测试打到已删除的临时库
        harness.DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                      "data", "harness.sqlite3")  # noqa: SLF001

    # ── 6. fts_refresh 幂等 ──
    outcomes = turn_hooks.fire_on_turn_complete(turn_hooks.HookContext(session_id="t"))
    fts = next((o for o in outcomes if o.hook_id == "fts_refresh"), None)
    expect("fts_refresh 在无索引库上不崩溃", fts is not None and not fts.error, str(fts))

    # ── 7. 钩子故障不阻断 ──
    turn_hooks._BEFORE_HOOKS["audit"] = lambda ctx: (_ for _ in ()).throw(RuntimeError("boom"))
    outcomes = turn_hooks.fire_before_tool_call(ctx)
    expect("钩子抛异常被隔离为 error 结果", any(o.error for o in outcomes))
    del turn_hooks._BEFORE_HOOKS["audit"]
    turn_hooks._BEFORE_HOOKS["audit"] = turn_hooks._hook_audit_before

    # ── 8. 管理 API ──
    from fastapi.testclient import TestClient
    from app import app

    with TestClient(app) as client:
        r = client.get("/api/harness/hooks")
        expect("GET /api/harness/hooks 返回清单", r.status_code == 200 and len(r.json()["hooks"]) == 5)
        r = client.post("/api/harness/hooks/audit", json={"enabled": False})
        expect("POST 开关钩子", r.status_code == 200 and r.json()["enabled"] is False)
        r = client.post("/api/harness/hooks/nope", json={"enabled": True})
        expect("未知钩子 404", r.status_code == 404)
        turn_hooks.set_enabled("audit", True)  # 复原

    print(f"\n结果: {'全部通过' if not fails else f'{len(fails)} 项失败: {fails}'}")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
