"""后台任务通用接口：查看持久化队列、Worker 存活状态、任务详情与取消。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query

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
