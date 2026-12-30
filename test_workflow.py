"""Offline regression checks for workflow validation, execution, Pareto ranking and promotion."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
from pathlib import Path

import workflow_ga
import workflow_store
import chat_orchestrator
from workflow_engine import NodeResult, WorkflowError, execute_workflow, validate_workflow


async def run() -> int:
    passed = total = 0

    def expect(name: str, condition: bool) -> None:
        nonlocal passed, total
        total += 1
        passed += int(bool(condition))
        print(f"  [{'PASS' if condition else 'FAIL'}] {name}")

    async def staged_runner(node, context):
        return NodeResult(output='staging-ok', usage={})

    for profile in filter(None, os.getenv('WORKFLOW_GATE_PROFILES', '').split(',')):
        graph = workflow_store.load_workflow(profile)
        result = await execute_workflow(graph, {'text': 'staging regression'}, runner=staged_runner)
        expect(f'staged {profile} executes without truncation', result['status'] == 'completed' and not result['truncated'])

    base = {
        "id": "test-dag", "max_hops": 4, "max_total_tokens": 100,
        "nodes": [
            {"id": "a", "type": "transform", "value": 2},
            {"id": "b", "type": "transform", "value": 3},
            {"id": "sum", "type": "agent", "depends_on": ["a", "b"]},
            {"id": "optional", "type": "transform", "depends_on": ["sum"], "when": {"path": "nodes.sum", "op": "eq", "value": "go"}, "value": "yes"},
        ],
    }
    expect("valid DAG accepted", validate_workflow(base) is base)
    cycle = {"nodes": [{"id": "a", "type": "transform", "depends_on": ["b"]}, {"id": "b", "type": "transform", "depends_on": ["a"]}]}
    try:
        validate_workflow(cycle)
        cycle_rejected = False
    except WorkflowError:
        cycle_rejected = True
    expect("cycle rejected before execution", cycle_rejected)

    active: set[str] = set()
    peak = 0
    async def runner(node, context):
        nonlocal peak
        active.add(node["id"])
        peak = max(peak, len(active))
        await asyncio.sleep(0.01)
        active.remove(node["id"])
        if node["id"] == "sum":
            return NodeResult("stop", {"prompt_tokens": 8, "cached_tokens": 2, "completion_tokens": 3})
        return NodeResult(node.get("value"))
    result = await execute_workflow(base, runner=runner, concurrency=4)
    expect("independent nodes execute concurrently", peak == 2)
    expect("conditional branch skips and terminates cleanly", result["nodes"][-1]["status"] == "skipped" and result["status"] == "completed")
    expect("actual usage is aggregated", result["usage"]["prompt_tokens"] == 8 and result["total_tokens"] == 11)
    expect("critical path and wall time recorded", result["critical_path_ms"] > 0 and result["wall_ms"] > 0)

    attempts = 0
    async def flaky(node, context):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise RuntimeError("transient")
        return NodeResult("ok")
    retry_result = await execute_workflow({"nodes": [{"id": "x", "type": "agent", "max_retries": 2}]}, runner=flaky)
    expect("retry count is bounded and recorded", attempts == 3 and retry_result["nodes"][0]["attempts"] == 3)

    async def costly(node, context):
        return NodeResult("ok", {"prompt_tokens": 60, "completion_tokens": 0})
    token_flow = {"max_total_tokens": 50, "nodes": [{"id": "a", "type": "agent"}, {"id": "b", "type": "agent", "depends_on": ["a"]}]}
    token_result = await execute_workflow(token_flow, runner=costly)
    expect("token hard cap stops downstream work", token_result["truncated"] and token_result["nodes"][1]["status"] == "truncated")

    a = workflow_ga.Individual({"nodes": [{"id": "a", "type": "transform"}]}, {"accuracy": .9, "average_cost": .4, "node_complexity": 1}, (.9, .6, .7), True)
    b = workflow_ga.Individual({"nodes": [{"id": "b", "type": "transform"}]}, {"accuracy": .85, "average_cost": .3, "node_complexity": 1}, (.85, .7, .8), True)
    c = workflow_ga.Individual({"nodes": [{"id": "c", "type": "transform"}]}, {"accuracy": .7, "average_cost": .1, "node_complexity": 1}, (.7, .9, .9), False)
    fronts = workflow_ga.nondominated_sort([a, b, c])
    expect("Pareto front retains accuracy-cost trade-off", len(fronts[0]) == 2)
    expect("infeasible candidate does not dominate feasible", all(item is not c for item in fronts[0]))
    scores = workflow_ga.normalize_metrics(.9, .25, 2500, cost_max=1, latency_max_ms=10000)
    expect("normalization maps cost and latency to higher-is-better", scores == {"S_acc": .9, "S_cost": .75, "S_lat": .75})
    billed = workflow_ga.cost_from_usage({"prompt_tokens": 1000, "cached_tokens": 400, "completion_tokens": 200}, {"prompt_uncached_per_million": 1, "prompt_cached_per_million": .1, "completion_per_million": 2})
    expect("cost uses separate cached, uncached and completion rates", abs(billed - .00104) < 1e-12)
    assert workflow_ga.evaluate_summary({"max_total_tokens": 50, "nodes": [{"id": "a", "type": "agent"}]}, [{"ok": True, "cost": .1, "result": {"status": "completed", "total_tokens": 60, "usage": {}, "critical_path_ms": 10}}], cost_max=1, latency_max_ms=100, accuracy_min=.85, budget_max=1)["feasible"] is False
    expect("total token budget is a hard feasibility gate", True)

    expect("complexity routing picks three bounded profiles", chat_orchestrator._workflow_profile({"taskComplexity": "simple"}) == "eco" and chat_orchestrator._workflow_profile({"task_complexity": 0.9}) == "pro" and chat_orchestrator._workflow_profile({"workflowProfile": "balanced"}) == "balanced")

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["WORKFLOW_DATA_DIR"] = tmp
        workflow_store._ACTIVE.clear()
        promoted = workflow_store.promote("balanced", {"id": "v", "nodes": [{"id": "x", "type": "transform"}]})
        rolled = workflow_store.rollback("balanced", 1)
        expect("store promotion and rollback work", promoted["version"] == 2 and rolled["rolled_back"] and rolled["version"] == 3)
        gate = workflow_ga.gate_and_promote("eco", {"nodes": [{"id": "x", "type": "transform"}]}, {"feasible": True, "accuracy": .9, "average_cost": .1, "latency_p95_ms": 10}, regressions=[{"ok": True}], accuracy_min=.85, budget_max=1, latency_max_ms=1000)
        expect("regression and budget gate permits valid candidate", gate["promoted"])
        denied = workflow_ga.gate_and_promote("pro", {"nodes": [{"id": "x", "type": "transform"}]}, {"feasible": False, "accuracy": .5}, regressions=[{"ok": True}], accuracy_min=.85, budget_max=1, latency_max_ms=1000)
        expect("quality gate rejects low-accuracy candidate", not denied["promoted"])
        no_regression = workflow_ga.gate_and_promote("pro", {"nodes": [{"id": "x", "type": "transform"}]}, {"feasible": True, "accuracy": .9, "average_cost": .1, "latency_p95_ms": 10}, regressions=[], accuracy_min=.85, budget_max=1, latency_max_ms=1000)
        expect("automatic promotion requires a nonempty regression report", not no_regression["promoted"])

        class FakeSession:
            def get_skill_id(self):
                return "utility-skill"
            def get_messages(self):
                return [{"role": "user", "content": "mock workflow request"}]
            def get_tool_specs(self):
                return []
            async def invoke_model(self, messages=None, tools=None):
                class Usage:
                    prompt_tokens = 7
                    completion_tokens = 2
                    class Details:
                        cached_tokens = 1
                    prompt_tokens_details = Details()
                class Message:
                    content = "workflow executed"
                    tool_calls = None
                class Choice:
                    message = Message()
                class Response:
                    choices = [Choice()]
                    usage = Usage()
                return Response()
        chunks = []
        class FakeWriter:
            def write_chunk(self, value):
                chunks.append(value)
        lifecycle = chat_orchestrator.StreamLifecycle(FakeWriter())
        handled = await chat_orchestrator._try_workflow_entry(FakeSession(), lifecycle, {"workflowProfile": "balanced"})
        expect("workflow route runs loaded profile and emits completion", handled and any("workflow executed" in str(value) for value in chunks))

    print(f"结果: {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run()))
