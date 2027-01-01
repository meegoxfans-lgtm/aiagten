"""后台任务通用接口：查看持久化队列、Worker 存活状态、任务详情与取消。"""
from __future__ import annotations

from typing import Any
import os
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, UploadFile, File, Form
from pydantic import BaseModel

import broker
import task_queue

router = APIRouter(prefix="/api/tasks", tags=["Background Tasks"])


@router.get("")
def list_tasks(
    limit: int = Query(50, ge=1, le=200),
    status: str | None = None,
    kind: str | None = None,
) -> dict[str, Any]:
    return {
        "tasks": task_queue.list_tasks(limit=limit, kind_prefix=kind, status=status),
        "stats": task_queue.stats(),
    }


@router.get("/worker")
def worker_status() -> dict[str, Any]:
    return task_queue.stats()


@router.post("/perception/audio")
async def submit_audio(
    file: UploadFile = File(...),
    session_id: str = Form(default=""),
) -> dict[str, Any]:
    name = Path(file.filename or "audio.bin").name
    suffix = Path(name).suffix.lower()
    if suffix not in {".wav", ".mp3", ".m4a", ".ogg", ".webm", ".flac", ".mp4"}:
        raise HTTPException(415, "音频格式暂不支持")
    root = Path(task_queue.BASE_DIR) / "data" / "perception_uploads"
    root.mkdir(parents=True, exist_ok=True)
    target = root / f"{uuid.uuid4().hex}{suffix}"
    size = 0
    with target.open("wb") as output:
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > 25 * 1024 * 1024:
                target.unlink(missing_ok=True)
                raise HTTPException(413, "音频文件超过 25 MB")
            output.write(chunk)
    task_id = await broker.enqueue_task("perception:transcribe", "语音转写并接入 Harness", {"path": str(target), "session_id": session_id[:120]})
    return {"ok": True, "taskId": task_id, "status": "queued", "bytes": size}


# ─── RPI（Research → Plan → Implement）长任务 ──────────────────────


class RPITaskCreate(BaseModel):
    goal: str
    auto_approve: bool = False


class RPIApproveReq(BaseModel):
    approved: bool = True
    modified_plan: str | None = None


@router.post("/rpi")
async def submit_rpi_task(req: RPITaskCreate) -> dict[str, Any]:
    """提交后台 RPI（研究→规划→实施）长任务。"""
    task_id = task_queue.enqueue(
        "rpi:execute",
        f"RPI: {req.goal[:40]}",
        {"goal": req.goal, "auto_approve": req.auto_approve},
    )
    return {"ok": True, "taskId": task_id, "status": "PENDING"}


@router.post("/{task_id}/approve")
async def approve_rpi_task(task_id: str, req: RPIApproveReq) -> dict[str, Any]:
    """审批实施计划（支持用户在审批前微调 plan_doc 文本），唤醒 Worker 执行第 3 阶段。"""
    ok = task_queue.approve_and_resume(task_id, approved=req.approved, modified_plan=req.modified_plan)
    if not ok:
        raise HTTPException(status_code=404, detail="任务不存在或当前不在等待审批状态")
    return {"ok": True, "taskId": task_id, "resumed": req.approved}


@router.get("/{task_id}")
def get_task(task_id: str) -> dict[str, Any]:
    task = task_queue.get_task(task_id)
    if task is None:
        raise HTTPException(404, "后台任务不存在")
    return task


@router.post("/{task_id}/cancel")
def cancel_task(task_id: str) -> dict[str, Any]:
    status = task_queue.cancel(task_id)
    if status is None:
        raise HTTPException(404, "后台任务不存在")
    return {"ok": True, "taskId": task_id, "status": status}
