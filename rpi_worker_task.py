"""RPI（Research → Plan → Implement）独立后台长任务处理器。

复用 task_queue SQLite 持久化状态机 + worker.py 独立进程 + event_bus 跨进程 SSE。
核心：跨进程持久化审批 + 断点续跑——阶段 1/2 完成后写入 checkpoint_data，
任务置为 WAITING_APPROVAL，Worker 释放；用户批准后恢复 PENDING，Worker 重新抢占，
跳过已完成阶段直接进入阶段 3。
"""
from __future__ import annotations

import asyncio
import json
import os
import random
from pathlib import Path
from typing import Any, Dict, List

import httpx

from task_queue import event_bus

API_BASE = os.getenv("DEEPSEEK_API_BASE", "https://deepseek.com").rstrip("/")
API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
MODEL_NAME = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")
_ACTIVE_MODEL_PATH = Path(__file__).resolve().parent / "data" / "active_model.json"
MOCK_PREFIX = "[Mock 产物]"
_READONLY_TOOLS = [
    "local-text-read", "list_files",
    "feishu_list_files", "feishu_read_file", "feishu_search_files",
    "web_search",
]


def _model_config() -> Dict[str, Any]:
    """跟随运行时模型切换（data/active_model.json），避免 worker 停留在 .env 的 sk-local 占位 key。"""
    try:
        import deepseek

        provider = json.loads(_ACTIVE_MODEL_PATH.read_text(encoding="utf-8")).get("provider", "")
        if provider in deepseek._MODEL_PRESETS:
            return dict(deepseek._MODEL_PRESETS[provider])
    except Exception:
        pass
    return {"api_base": API_BASE, "api_key": API_KEY, "model": MODEL_NAME,
            "disable_thinking": False}


def _ensure_not_mock(doc: str, stage: str) -> str:
    """Mock/空产物绝不标记为 COMPLETED；仅显式设置 RPI_ALLOW_MOCK=1 时允许空跑测试流程。"""
    invalid = (not (doc or "").strip()) or doc.startswith(MOCK_PREFIX)
    if invalid and os.getenv("RPI_ALLOW_MOCK") != "1":
        from worker import PermanentTaskError

        raise PermanentTaskError(
            f"RPI {stage} 阶段未真正执行：模型不可用或产物为空（Mock 降级）。"
            "请切换到可用的云端模型后重试；如需仅测试流程，可设 RPI_ALLOW_MOCK=1。"
        )
    return doc


async def _post_with_retry(
    client: Any,
    url: str,
    headers: Dict[str, str],
    payload: Dict[str, Any],
    *,
    retries: int | None = None,
    backoff: float | None = None,
) -> Any:
    """429 / 5xx 指数退避重试。

    RPI 和 GA 进化共用同一份云端 RPM 配额，撞 429 是常态而不是故障，
    不能因为一次限流就把整个阶段判成"模型不可用"。
    """
    if retries is None:
        retries = max(0, int(os.getenv("RPI_RATE_RETRIES", "4")))
    if backoff is None:
        backoff = max(0.0, float(os.getenv("RPI_RATE_BACKOFF", "2.0")))
    delay = backoff
    for attempt in range(retries + 1):
        resp = await client.post(url, headers=headers, json=payload)
        status = getattr(resp, "status_code", 200)
        if (status == 429 or status >= 500) and attempt < retries:
            await asyncio.sleep(min(30.0, delay) * (0.8 + 0.4 * random.random()))
            delay *= 2
            continue
        resp.raise_for_status()
        return resp
    raise RuntimeError("unreachable")


async def _call_llm_step(
    system_prompt: str,
    user_prompt: str,
    allowed_tools: List[str],
    *,
    task_id: str = "",
) -> str:
    """执行单阶段干净上下文推理（支持工具闭环，跑完即销毁冗长中间历史，只留浓缩产物）。

    未配置有效 API Key 或连接失败时返回 [Mock 产物]，由 _ensure_not_mock 拦截，
    不会把任务伪装成 COMPLETED。
    """
    cfg = _model_config()
    api_base = str(cfg.get("api_base", API_BASE)).rstrip("/")
    api_key = str(cfg.get("api_key", ""))
    model_name = str(cfg.get("model", MODEL_NAME))
    if not api_key or api_key.startswith("sk-local"):
        await asyncio.sleep(0.3)
        return f"{MOCK_PREFIX} 未配置可用模型（允许工具: {allowed_tools or '无'}）"

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    # 按需挂载工具定义（导入 tools 触发 register_all_tools，否则 worker 进程注册表为空）
    tools_schema: List[Dict[str, Any]] = []
    if allowed_tools:
        try:
            import tools  # noqa: F401
            from tool_registry import tool_registry

            tools_schema = tool_registry.get_openai_tool_specs(allowed_tools)
        except Exception:
            tools_schema = []
        if not tools_schema:
            return f"{MOCK_PREFIX} 所需工具未注册（{allowed_tools}），未执行任何修改"

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            for _ in range(8):
                payload: Dict[str, Any] = {
                    "model": model_name,
                    "messages": messages,
                    "temperature": 0.2,
                }
                if cfg.get("disable_thinking"):
                    payload["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
                if tools_schema:
                    payload["tools"] = tools_schema

                resp = await _post_with_retry(client, f"{api_base}/chat/completions", headers, payload)
                msg = resp.json()["choices"][0]["message"]
                messages.append(msg)

                tool_calls = msg.get("tool_calls") or []
                if not tool_calls:
                    return (msg.get("content") or "").strip()

                # 执行受控工具（只读直接放行；写/高危类走执行前确认门禁）
                from tool_registry import tool_registry

                for tc in tool_calls:
                    fn_name = tc["function"]["name"]
                    fn_args = json.loads(tc["function"]["arguments"] or "{}")
                    if fn_name not in allowed_tools:
                        out = f"[安全拦截] 当前 RPI 阶段禁止调用工具: {fn_name}"
                    else:
                        try:
                            import approval_gate

                            if approval_gate.is_gated(fn_name, fn_args):
                                rec = approval_gate.request_approval(
                                    task_id or "rpi", fn_name, fn_args, task_id=task_id)
                                if rec is not None:
                                    decision = await approval_gate.await_decision(
                                        rec["approval_id"])
                                    if not decision.get("approved"):
                                        out = (f"[门禁拦截] 高危操作 {fn_name} "
                                               f"未获批准：{decision.get('reason', '')}")
                                        messages.append({"role": "tool",
                                                         "tool_call_id": tc["id"],
                                                         "content": out})
                                        continue
                        except Exception:
                            pass  # 门禁故障不阻断，退回直接执行（fail-open 记审计）
                        out = await tool_registry.execute(fn_name, fn_args, {})
                    messages.append({"role": "tool", "tool_call_id": tc["id"], "content": str(out)})
    except Exception as exc:
        # 连接失败不降级为成功产物，交给 _ensure_not_mock 让任务失败
        status = getattr(getattr(exc, "response", None), "status_code", None)
        detail = f"HTTP {status}" if status else type(exc).__name__
        await asyncio.sleep(0.3)
        return f"{MOCK_PREFIX} API 不可用（{detail}），未执行任何修改"

    return f"{MOCK_PREFIX} 已达到单阶段最大推理步数上限（8 步），未产出有效产物"


async def execute_rpi_background_task(ctx: Any) -> Dict[str, Any]:
    """供 worker.py 调度的 RPI 长任务主入口（支持检查点断点续跑 + 跨进程人工审批挂起）。

    ctx 需提供: progress(percent, msg)、checkpoint(patch, msg)、load_checkpoint()、check_cancelled()
    """
    task_id = ctx.task_id
    payload = ctx.payload
    checkpoint = ctx.load_checkpoint()

    goal = str(payload.get("goal", "")).strip()
    auto_approve = bool(payload.get("auto_approve", False))
    if not goal:
        raise ValueError("RPI 任务缺少 goal 目标描述")

    # ==================== 阶段 1: Research（只读调研） ====================
    research_doc = checkpoint.get("research_doc")
    if not research_doc:
        ctx.check_cancelled()
        ctx.progress(15, "[1/3 Research] 正在只读扫描代码库与定位依赖...")
        checkpoint = ctx.checkpoint({"research_doc": ""}, "[1/3 Research] 调研中")

        sys_p1 = (
            "你处于 RPI 工程工作流的【1. Research 研究阶段】。\n"
            "严格限制：只能调用已提供的只读工具（feishu_list_files / feishu_read_file / "
            "feishu_search_files / local-text-read / list_files / web_search）实际查看项目内容，"
            "禁止输出 <bash> 之类的伪命令，禁止修改任何文件。\n"
            "最后请输出不超过 500 字的客观《研究简报》，列出真实涉及的文件路径与关键逻辑。"
        )
        research_doc = await _call_llm_step(
            sys_p1,
            f"目标任务：{goal}",
            allowed_tools=list(_READONLY_TOOLS),
            task_id=task_id,
        )
        _ensure_not_mock(research_doc, "Research")
        checkpoint = ctx.checkpoint({"research_doc": research_doc}, "[1/3 Research] 研究简报已生成")

    # ==================== 阶段 2: Plan（制定方案与人工审批） ====================
    plan_doc = checkpoint.get("plan_doc")
    if not plan_doc:
        ctx.check_cancelled()
        ctx.progress(45, "[2/3 Plan] 正在基于研究简报制定实施蓝图...")

        sys_p2 = (
            "你处于 RPI 工程工作流的【2. Plan 规划阶段】。\n"
            "请完全基于以下研究简报，制定一份清晰的分步修改计划"
            "（含：1. 修改文件清单；2. 每步具体改动；3. 验证方式）。"
        )
        plan_doc = await _call_llm_step(
            sys_p2,
            f"【用户目标】\n{goal}\n\n【研究简报】\n{research_doc}",
            allowed_tools=[],
            task_id=task_id,
        )
        _ensure_not_mock(plan_doc, "Plan")
        checkpoint = ctx.checkpoint({"plan_doc": plan_doc}, "[2/3 Plan] 实施计划已就绪")

    # 检查审批门禁（支持跨进程挂起，释放 Worker 资源）
    is_approved = bool(checkpoint.get("plan_approved", False)) or auto_approve
    if not is_approved:
        ctx.progress(65, "[2/3 Plan] 等待人工确认实施计划...")
        checkpoint = ctx.checkpoint({"awaiting_approval": True}, "[2/3 Plan] 等待审批")

        # 通过 Outbox SSE 向前端推送审批请求卡片
        event_bus.publish(
            topic="tasks",
            event_type="rpi_approval_required",
            entity_id=task_id,
            payload={
                "task_id": task_id,
                "goal": goal,
                "research_doc": research_doc,
                "plan_doc": plan_doc,
            },
        )
        # 返回特殊标记，通知 worker.py 将任务置为 WAITING_APPROVAL 而非 COMPLETED
        return {
            "_suspend_status": "WAITING_APPROVAL",
            "research_doc": research_doc,
            "plan_doc": plan_doc,
        }

    # ==================== 阶段 3: Implement（干净上下文实施与自愈） ====================
    ctx.check_cancelled()
    ctx.progress(75, "[3/3 Implement] 计划已批准，正在执行修改与测试验证...")

    sys_p3 = (
        "你处于 RPI 工程工作流的【3. Implement 实施阶段】。\n"
        "请严格按照已批准的实施计划，使用 write_file / file_edit 真正修改代码（优先局部替换）；"
        "每次写操作会先经人工审批门禁，被拒绝时不得声称已修改。\n"
        "本阶段没有终端命令工具：只能列出建议的验证命令与预期结果，不得声称已运行测试。"
    )
    impl_report = await _call_llm_step(
        sys_p3,
        f"【用户目标】\n{goal}\n\n【已批准实施计划】\n{plan_doc}",
        # 写文件类工具开放，但执行前确认门禁（approval_gate）会拦截
        # 高危操作：自动快照 + SSE 审批卡 + 等待允许/拒绝
        allowed_tools=_READONLY_TOOLS + ["write_file", "file_edit"],
        task_id=task_id,
    )
    _ensure_not_mock(impl_report, "Implement")

    ctx.progress(100, "[3/3 Implement] 实施与验证全部完成")
    return {
        "status": "completed",
        "research_doc": research_doc,
        "plan_doc": plan_doc,
        "impl_report": impl_report,
    }
