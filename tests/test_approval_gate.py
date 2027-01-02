"""高危执行动作「执行前确认门禁」单元测试。"""
from __future__ import annotations

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sys
from pathlib import Path


import asyncio  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402
import tempfile  # noqa: E402
import time  # noqa: E402

import approval_gate  # noqa: E402



def test_classify() -> None:
    assert approval_gate.classify_tool_risk("local_text_read", {"path": "a.py"})[0] == "read"
    assert approval_gate.classify_tool_risk("local-text-read", {"filename": "README.md"})[0] == "read"
    assert approval_gate.classify_tool_risk("web_search", {"q": "x"})[0] == "read"
    assert approval_gate.classify_tool_risk("write_file", {"path": "app.py"})[0] == "write"
    assert approval_gate.classify_tool_risk("file_edit", {"path": "rpi_worker_task.py"})[0] == "write"
    assert approval_gate.classify_tool_risk("shell", {"command": "ls"})[0] == "danger"
    assert approval_gate.classify_tool_risk("delete_file", {"path": "db.sqlite3"})[0] == "danger"
    assert not approval_gate.is_gated("local_text_read", {})
    assert approval_gate.is_gated("write_file", {"path": "x.py"})
    # 飞书只读文件咨询工具不能被 path 参数误判为写操作（否则会卡在人工审批）
    for name, args in (
        ("feishu_list_files", {"path": "tools"}),
        ("feishu_read_file", {"path": "README.md"}),
        ("feishu_search_files", {"query": "FEISHU_GROUP_ENABLED"}),
    ):
        assert approval_gate.classify_tool_risk(name, args)[0] == "read"
        assert not approval_gate.is_gated(name, args)


def test_snapshot_roundtrip() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        target = os.path.join(tmp, "core.py")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("ORIGINAL")
        sid = approval_gate.make_snapshot([target])
        assert sid and os.path.exists(os.path.join("data", "snapshots", sid, "core.py"))
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("MUTATED")
        result = approval_gate.restore_snapshot(sid)
        assert result["ok"] and result["restored"] == 1
        with open(target, encoding="utf-8") as fh:
            assert fh.read() == "ORIGINAL"
        shutil.rmtree(os.path.join("data", "snapshots", sid), ignore_errors=True)


def test_approval_flow() -> None:
    rec = approval_gate.request_approval("sess-test", "write_file", {"path": "probe_gate.py"})
    assert rec and rec["risk"] == "write" and rec["approval_id"]
    pending = approval_gate.list_pending(session_id="sess-test")
    assert any(p["id"] == rec["approval_id"] for p in pending)
    denied = approval_gate.decide(rec["approval_id"], approved=False)
    assert denied["ok"]
    decision = approval_gate.await_decision(rec["approval_id"], timeout=3)
    assert decision == {"approved": False, "reason": "用户拒绝或超时"}
    again = approval_gate.decide(rec["approval_id"], approved=True)
    assert not again["ok"]


def test_approval_timeout_autodeny() -> None:
    rec = approval_gate.request_approval("sess-test", "shell", {"command": "ls"})
    assert rec["risk"] == "danger"
    decision = approval_gate.await_decision(rec["approval_id"], timeout=1)
    assert decision["approved"] is False
    assert "超时" in decision["reason"]
    row_status = approval_gate.list_pending()
    assert all(r["id"] != rec["approval_id"] for r in row_status)


def test_turn_hook_registers_gate() -> None:
    import turn_hooks

    turn_hooks._config_mtime = None  # 强制重读配置
    outcomes = turn_hooks.fire_before_tool_call(turn_hooks.HookContext(
        session_id="sess-test", tool_name="write_file", tool_args={"path": "probe_hook.py"}))
    gated = [o for o in outcomes if (o.detail or {}).get("approval_id")]
    assert gated, "high_risk_gate 应登记审批"
    approval_gate.decide(gated[0].detail["approval_id"], approved=True)


def main() -> None:
    test_classify()
    test_snapshot_roundtrip()
    test_approval_flow()
    test_approval_timeout_autodeny()
    test_turn_hook_registers_gate()
    print("全部通过：分级 / 快照 / 审批流 / 超时自动拒绝 / 钩子登记")


if __name__ == "__main__":
    main()
