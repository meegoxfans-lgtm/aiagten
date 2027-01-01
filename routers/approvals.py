"""高危执行动作「执行前确认门禁」接口：决策审批 + 一键还原快照 + 刷新恢复。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import approval_gate

router = APIRouter(prefix="/api/approvals", tags=["Approval Gate"])


class DecideReq(BaseModel):
    approved: bool
    reason: str = ""


@router.post("/{approval_id}/decide")
def decide(approval_id: str, req: DecideReq) -> dict[str, Any]:
    """用户对高危操作做出允许/拒绝决策（SSE 卡片与聊天内门禁共用）。"""
    result = approval_gate.decide(approval_id, approved=req.approved, reason=req.reason)
    if not result.get("ok"):
        raise HTTPException(404, "审批已决策或不存在")
    return result


@router.post("/snapshots/{snapshot_id}/restore")
def restore(snapshot_id: str) -> dict[str, Any]:
    """一键后悔：还原执行前自动快照。"""
    result = approval_gate.restore_snapshot(snapshot_id)
    if not result.get("ok"):
        raise HTTPException(404, result.get("error", "快照还原失败"))
    return result


@router.get("/pending")
def pending(session_id: str = "") -> dict[str, Any]:
    """列出待决策审批（前端刷新后恢复审批卡）。"""
    return {"approvals": approval_gate.list_pending(session_id=session_id)}
