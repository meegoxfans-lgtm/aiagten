"""Validated async DAG workflow execution with bounded retries and usage accounting."""
from __future__ import annotations

import asyncio
import json
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable


class WorkflowError(ValueError):
    """Invalid workflow definition or execution state."""


class WorkflowBudgetExceeded(WorkflowError):
    """The workflow cannot safely send another paid model request."""


_USAGE_KEYS = ('prompt_tokens', 'cached_tokens', 'uncached_prompt_tokens', 'completion_tokens')


class _Budget:
    def __init__(self, limit: int):
        self.limit = limit
        self.spent = self.reserved = self.unconfirmed = 0
        self.denied = False
        self.changed = asyncio.Event()


@dataclass
class _NodeBudget:
    shared: _Budget
    cap: int | None
    usage: dict[str, int] = field(default_factory=lambda: dict.fromkeys(_USAGE_KEYS, 0))
    calls: int = 0


_node_budget: ContextVar[_NodeBudget | None] = ContextVar('workflow_node_budget', default=None)


def _estimate_input(messages, tools):
    # Count UTF-8 bytes of the full serialized input plus protocol overhead.
    # This is conservative for common tokenizers, not a provider-side guarantee.
    def serialize(value):
        return value.model_dump(mode='json') if hasattr(value, 'model_dump') else str(value)

    payload = json.dumps({'messages': messages, 'tools': tools or []}, ensure_ascii=False, default=serialize)
    return len(payload.encode('utf-8')) + 32 + 8 * (len(messages) + len(tools or []))


async def budgeted_model_call(send, messages, tools, max_tokens):
    """Reserve each provider call, including tool continuations and explicit retries."""
    node = _node_budget.get()
    if node is None:
        return await send(max_tokens, False)
    cap = min(max_tokens, node.cap) if node.cap is not None else max_tokens
    budget = node.shared
    if not budget.limit:
        return await send(cap, False)
    estimate = _estimate_input(messages, tools)
    while True:
        remaining = budget.limit - budget.spent
        if remaining <= estimate:
            budget.denied = True
            raise WorkflowBudgetExceeded('剩余 token 不足以发送下一次模型请求')
        output_cap = min(cap, remaining - estimate)
        reservation = estimate + output_cap
        if reservation <= remaining - budget.reserved:
            # No await between checking and reserving: all nodes run on this loop.
            budget.reserved += reservation
            break
        await budget.changed.wait()
    node.calls += 1
    actual = None
    try:
        response = await send(output_cap, True)
        usage = getattr(response, 'usage', None)
        prompt = getattr(usage, 'prompt_tokens', None)
        completion = getattr(usage, 'completion_tokens', None)
        if all(type(value) is int and value >= 0 for value in (prompt, completion)):
            cached = min(prompt, max(0, int(getattr(getattr(usage, 'prompt_tokens_details', None), 'cached_tokens', 0) or 0)))
            for key, value in zip(_USAGE_KEYS, (prompt, cached, prompt - cached, completion)):
                node.usage[key] += value
            actual = prompt + completion
        return response
    finally:
        budget.reserved -= reservation
        # A timed-out request may still be billed. Never reuse its allowance blindly.
        budget.spent += reservation if actual is None else actual
        if actual is None:
            budget.unconfirmed += reservation
        budget.changed.set()
        budget.changed = asyncio.Event()


@dataclass
class NodeResult:
    output: Any = None
    usage: dict[str, int] = field(default_factory=dict)


NodeRunner = Callable[[dict[str, Any], dict[str, Any]], Awaitable[NodeResult | dict[str, Any] | Any]]


def _path_value(root: Any, path: str) -> Any:
    value = root
    for part in path.split(".") if path else []:
        if isinstance(value, dict):
            value = value.get(part)
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return None
    return value


def _condition_matches(condition: Any, context: dict[str, Any]) -> bool:
    if condition is None:
        return True
    if not isinstance(condition, dict):
        raise WorkflowError("节点 when 必须是对象")
    path = condition.get("path")
    if not isinstance(path, str) or not path:
        raise WorkflowError("节点 when.path 必须是非空字符串")
    actual = _path_value(context, path)
    op = condition.get("op", "truthy")
    expected = condition.get("value")
    if op == "truthy":
        return bool(actual)
    if op == "eq":
        return actual == expected
    if op == "ne":
        return actual != expected
    if op == "in":
        return actual in expected if isinstance(expected, (list, tuple, set, str)) else False
    if op == "gte":
        return isinstance(actual, (int, float)) and actual >= expected
    if op == "lte":
        return isinstance(actual, (int, float)) and actual <= expected
    raise WorkflowError(f"不支持的条件操作符：{op}")


def validate_workflow(workflow: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(workflow, dict):
        raise WorkflowError("workflow 根节点必须是对象")
    nodes = workflow.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        raise WorkflowError("workflow.nodes 必须是非空数组")
    max_nodes = workflow.get("max_nodes", 32)
    if not isinstance(max_nodes, int) or isinstance(max_nodes, bool) or max_nodes < 1:
        raise WorkflowError("max_nodes 必须是正整数")
    if len(nodes) > max_nodes:
        raise WorkflowError("工作流节点数超过 max_nodes")
    ids: set[str] = set()
    for node in nodes:
        if not isinstance(node, dict):
            raise WorkflowError("每个节点必须是对象")
        node_id = node.get("id")
        if not isinstance(node_id, str) or not node_id or node_id in ids:
            raise WorkflowError(f"节点 id 无效或重复：{node_id}")
        ids.add(node_id)
        if node.get("type") not in {"agent", "tool", "transform"}:
            raise WorkflowError(f"节点 {node_id} type 无效")
        deps = node.get("depends_on", [])
        if not isinstance(deps, list) or any(not isinstance(dep, str) for dep in deps):
            raise WorkflowError(f"节点 {node_id} depends_on 必须是字符串数组")
        if len(set(deps)) != len(deps) or node_id in deps:
            raise WorkflowError(f"节点 {node_id} 依赖重复或自引用")
        retries = node.get("max_retries", 0)
        timeout = node.get("timeout_seconds", 90)
        if not isinstance(retries, int) or isinstance(retries, bool) or not 0 <= retries <= 5:
            raise WorkflowError(f"节点 {node_id} max_retries 必须在 0 到 5 之间")
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 0 < timeout <= 600:
            raise WorkflowError(f"节点 {node_id} timeout_seconds 必须在 (0, 600] 范围内")
        if node.get("when") is not None:
            _condition_matches(node["when"], {})
        if node["type"] == "tool" and (not isinstance(node.get("tool"), str) or not node["tool"]):
            raise WorkflowError(f"工具节点 {node_id} 必须指定 tool")
        if node["type"] == "agent":
            limit = node.get("max_tokens", 800)
            if type(limit) is not int or limit < 1:
                raise WorkflowError(f"Agent 节点 {node_id} max_tokens 必须是正整数")
            tools = node.get("tools", [])
            if not isinstance(tools, list) or any(not isinstance(name, str) or not name for name in tools):
                raise WorkflowError(f"Agent 节点 {node_id} tools 必须是工具名数组")
            if not isinstance(node.get("max_tool_calls", 5), int) or not 0 <= node.get("max_tool_calls", 5) <= 20:
                raise WorkflowError(f"Agent 节点 {node_id} max_tool_calls 必须在 0 到 20 之间")
    for node in nodes:
        missing = set(node.get("depends_on", [])) - ids
        if missing:
            raise WorkflowError(f"节点 {node['id']} 依赖不存在的节点：{sorted(missing)}")

    pending = {node["id"]: set(node.get("depends_on", [])) for node in nodes}
    completed: set[str] = set()
    while pending:
        ready = {node_id for node_id, deps in pending.items() if deps <= completed}
        if not ready:
            raise WorkflowError("工作流包含依赖环")
        completed.update(ready)
        for node_id in ready:
            pending.pop(node_id)
    max_hops = workflow.get("max_hops", len(nodes))
    if not isinstance(max_hops, int) or isinstance(max_hops, bool) or max_hops < 1:
        raise WorkflowError("max_hops 必须是正整数")
    max_tokens = workflow.get("max_total_tokens", 0)
    if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens < 0:
        raise WorkflowError("max_total_tokens 必须是非负整数，0 表示不限制")
    return workflow


async def _default_runner(node: dict[str, Any], context: dict[str, Any]) -> NodeResult:
    kind = node["type"]
    if kind == "transform":
        return NodeResult(output=node.get("value"))
    if kind == "tool":
        import tools  # noqa: F401
        from tool_registry import tool_registry
        args = node.get("args", {})
        if not isinstance(args, dict):
            raise WorkflowError(f"节点 {node['id']} args 必须是对象")
        output = await tool_registry.execute(node.get("tool", ""), args, context)
        return NodeResult(output=output)
    import tools  # noqa: F401
    from deepseek import chat_completion
    from tool_registry import tool_registry
    messages = [{"role": "system", "content": str(node.get("system", "你是一个严谨的任务执行 Agent。"))}]
    prompt = node.get("prompt", "")
    messages.append({"role": "user", "content": json.dumps({"task": prompt, "context": context}, ensure_ascii=False, default=str)})
    allowed_tools = node.get("tools", [])
    if not isinstance(allowed_tools, list) or any(not isinstance(name, str) for name in allowed_tools):
        raise WorkflowError(f"节点 {node['id']} tools 必须是工具名数组")
    specs = tool_registry.get_openai_tool_specs(allowed_tools)
    usage_totals = {"prompt_tokens": 0, "cached_tokens": 0, "uncached_prompt_tokens": 0, "completion_tokens": 0}
    max_tool_calls = int(node.get("max_tool_calls", 5))
    tool_calls_used = 0
    while True:
        response = await chat_completion(messages=messages, tools=specs or None, temperature=0.0, max_tokens=int(node.get("max_tokens", 800)))
        usage = getattr(response, "usage", None)
        details = getattr(usage, "prompt_tokens_details", None) if usage else None
        usage_totals["prompt_tokens"] += int(getattr(usage, "prompt_tokens", 0) or 0)
        cached = int(getattr(details, "cached_tokens", 0) or 0)
        usage_totals["cached_tokens"] += cached
        usage_totals["uncached_prompt_tokens"] += max(0, int(getattr(usage, "prompt_tokens", 0) or 0) - cached)
        usage_totals["completion_tokens"] += int(getattr(usage, "completion_tokens", 0) or 0)
        message = response.choices[0].message
        calls = list(getattr(message, "tool_calls", None) or [])
        if not calls or tool_calls_used + len(calls) > max_tool_calls:
            return NodeResult(output=message.content or "", usage=usage_totals)
        messages.append({"role": "assistant", "content": message.content or "", "tool_calls": calls})
        for call in calls:
            name = call.function.name
            if name not in allowed_tools:
                result = json.dumps({"error": "tool not allowed"})
            else:
                try:
                    args = json.loads(call.function.arguments or "{}")
                    result = await tool_registry.execute(name, args, context)
                except Exception as exc:
                    result = json.dumps({"error": str(exc)}, ensure_ascii=False)
            messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
            tool_calls_used += 1


async def execute_workflow(
    workflow: dict[str, Any],
    inputs: dict[str, Any] | None = None,
    *,
    runner: NodeRunner | None = None,
    concurrency: int = 8,
) -> dict[str, Any]:
    """Execute ready DAG layers concurrently; all branch and failure paths are bounded."""
    validate_workflow(workflow)
    if not isinstance(concurrency, int) or concurrency < 1:
        raise WorkflowError("concurrency 必须是正整数")
    nodes = {node["id"]: node for node in workflow["nodes"]}
    pending = set(nodes)
    states: dict[str, str] = {}
    outputs: dict[str, Any] = {}
    records: dict[str, dict[str, Any]] = {}
    aggregate = {"prompt_tokens": 0, "cached_tokens": 0, "uncached_prompt_tokens": 0, "completion_tokens": 0}
    semaphore = asyncio.Semaphore(concurrency)
    started = time.perf_counter()
    max_hops = int(workflow.get("max_hops", len(nodes)))
    max_total_tokens = int(workflow.get("max_total_tokens", 0))
    budget = _Budget(max_total_tokens)
    truncated = False
    hop_index = 0

    async def run_node(node: dict[str, Any]) -> dict[str, Any]:
        node_id = node["id"]
        node_context = {**(inputs or {}), "nodes": dict(outputs)}
        if not _condition_matches(node.get("when"), node_context):
            return {"id": node_id, "status": "skipped", "output": None, "usage": {}, "duration_ms": 0, "attempts": 0}
        local_started = time.perf_counter()
        last_error = ""
        meter = _NodeBudget(budget, node.get('max_tokens', 800) if node['type'] == 'agent' else None)
        def record(status, attempts, output=None, usage=None, error=None):
            return dict(id=node_id, status=status, output=output, usage=meter.usage if meter.calls else usage or {},
                        duration_ms=round((time.perf_counter() - local_started) * 1000, 2), attempts=attempts,
                        **({'error': error} if error else {}))

        token = _node_budget.set(meter)
        retries = int(node.get('max_retries', 0))
        try:
            for attempt in range(retries + 1):
                try:
                    async with semaphore:
                        raw = await asyncio.wait_for((runner or _default_runner)(node, node_context), timeout=float(node.get('timeout_seconds', 90)))
                    result = raw if isinstance(raw, NodeResult) else NodeResult(**raw) if isinstance(raw, dict) and 'output' in raw else NodeResult(output=raw)
                    usage = {key: max(0, int(result.usage.get(key, 0) or 0)) for key in aggregate}
                    return record('completed', attempt + 1, result.output, usage)
                except WorkflowBudgetExceeded as exc:
                    return record('truncated', attempt + 1, error=str(exc))
                except Exception as exc:
                    last_error = f'{type(exc).__name__}: {exc}'[:500]
            return record('failed', retries + 1, error=last_error)
        finally:
            _node_budget.reset(token)

    while pending:
        ready = [node_id for node_id in nodes if node_id in pending and all(dep in states for dep in nodes[node_id].get('depends_on', []))]
        if not ready:
            raise WorkflowError("执行状态无法前进；工作流依赖状态损坏")
        # A failed dependency blocks descendants; skipped branch nodes are considered resolved.
        blocked = [node_id for node_id in ready if any(states.get(dep) in {"failed", "blocked", "truncated"} for dep in nodes[node_id].get("depends_on", []))]
        for node_id in blocked:
            states[node_id] = "blocked"
            records[node_id] = {"id": node_id, "status": "blocked", "output": None, "usage": {}, "duration_ms": 0, "attempts": 0}
            pending.remove(node_id)
        ready = [node_id for node_id in ready if node_id not in blocked]
        if not ready:
            continue
        hop_index += 1
        if hop_index > max_hops:
            truncated = True
            for node_id in ready:
                states[node_id] = "truncated"
                records[node_id] = {"id": node_id, "status": "truncated", "output": None, "usage": {}, "duration_ms": 0, "attempts": 0}
                pending.remove(node_id)
            continue
        if max_total_tokens and max(budget.spent, aggregate['prompt_tokens'] + aggregate['completion_tokens']) >= max_total_tokens:
            budget.denied = True
            truncated = True
            for node_id in ready:
                states[node_id] = "truncated"
                records[node_id] = {"id": node_id, "status": "truncated", "output": None, "usage": {}, "duration_ms": 0, "attempts": 0}
                pending.remove(node_id)
            continue
        batch = await asyncio.gather(*(run_node(nodes[node_id]) for node_id in ready))
        for item in batch:
            node_id = item["id"]
            states[node_id] = item['status']
            truncated |= item['status'] == 'truncated'
            records[node_id] = item
            pending.remove(node_id)
            if item["status"] == "completed":
                outputs[node_id] = item.get("output")
            for key in aggregate:
                aggregate[key] += int(item.get('usage', {}).get(key, 0) or 0)
        # External runners that bypass chat_completion can only report usage afterward.
        budget.spent = max(budget.spent, aggregate['prompt_tokens'] + aggregate['completion_tokens'] + budget.unconfirmed)
        if max_total_tokens and budget.spent > max_total_tokens:
            budget.denied = True
            truncated = True
            for node_id in list(pending):
                states[node_id] = "truncated"
                records[node_id] = {"id": node_id, "status": "truncated", "output": None, "usage": {}, "duration_ms": 0, "attempts": 0}
                pending.remove(node_id)

    # Longest dependency path based on observed node wall time; skipped/blocked nodes cost zero.
    critical: dict[str, float] = {}
    for node in workflow["nodes"]:
        node_id = node["id"]
        own = float(records.get(node_id, {}).get("duration_ms", 0))
        critical[node_id] = own + max((critical.get(dep, 0) for dep in node.get("depends_on", [])), default=0)
    total_ms = (time.perf_counter() - started) * 1000
    return {
        "workflow_id": workflow.get("id", "unnamed"),
        "version": workflow.get("version", 1),
        "status": "completed" if all(value in {"completed", "skipped"} for value in states.values()) and not truncated else "failed",
        "outputs": outputs,
        "nodes": [records[node["id"]] for node in workflow["nodes"]],
        "usage": aggregate,
        "total_tokens": aggregate["prompt_tokens"] + aggregate["completion_tokens"],
        'truncated': truncated,
        'budget_exhausted': budget.denied,
        'unconfirmed_tokens': budget.unconfirmed,
        'active_nodes': sum(1 for item in records.values() if item.get("status") == "completed"),
        "wall_ms": round(total_ms, 2),
        "critical_path_ms": round(max(critical.values(), default=0), 2),
    }
