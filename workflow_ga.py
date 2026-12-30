"""Multi-objective workflow evolution with NSGA-II ranking and safe promotion gates."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from workflow_engine import execute_workflow, validate_workflow

ROOT = Path(__file__).resolve().parent
OUT_DIR = Path(os.getenv("WORKFLOW_DATA_DIR", str(ROOT / "data" / "workflow_improve")))


@dataclass
class Individual:
    workflow: dict[str, Any]
    metrics: dict[str, Any] = field(default_factory=dict)
    objectives: tuple[float, float, float] = (0.0, 0.0, 0.0)
    feasible: bool = False
    rank: int = 10**9
    crowding: float = 0.0

    def fingerprint(self) -> str:
        raw = json.dumps(self.workflow, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def cost_from_usage(usage: dict[str, Any], pricing: dict[str, float]) -> float:
    """Compute provider cost in the caller-selected currency from versioned per-million rates."""
    required = {"prompt_uncached_per_million", "prompt_cached_per_million", "completion_per_million"}
    if not isinstance(pricing, dict) or not required.issubset(pricing):
        raise ValueError(f"pricing 必须提供 {', '.join(sorted(required))}")
    uncached = max(0, int(usage.get("uncached_prompt_tokens", max(0, int(usage.get("prompt_tokens", 0)) - int(usage.get("cached_tokens", 0))))))
    cached = max(0, int(usage.get("cached_tokens", 0)))
    completion = max(0, int(usage.get("completion_tokens", 0)))
    return (uncached * float(pricing["prompt_uncached_per_million"]) + cached * float(pricing["prompt_cached_per_million"]) + completion * float(pricing["completion_per_million"])) / 1_000_000


def normalize_metrics(accuracy: float, cost: float, latency_p95_ms: float, *, cost_max: float, latency_max_ms: float) -> dict[str, float]:
    if cost_max <= 0 or latency_max_ms <= 0:
        raise ValueError("cost_max 与 latency_max_ms 必须大于 0")
    if not 0 <= accuracy <= 1 or cost < 0 or latency_p95_ms < 0:
        raise ValueError("原始质量、成本或延迟指标无效")
    return {
        "S_acc": float(accuracy),
        "S_cost": max(0.0, 1.0 - cost / cost_max),
        "S_lat": max(0.0, 1.0 - latency_p95_ms / latency_max_ms),
    }


def evaluate_summary(workflow: dict[str, Any], cases: list[dict[str, Any]], *, cost_max: float, latency_max_ms: float, accuracy_min: float, budget_max: float, runner: Callable[..., Any] | None = None) -> dict[str, Any]:
    if not cases:
        raise ValueError("评估集不能为空")
    accuracies: list[float] = []
    costs: list[float] = []
    latencies: list[float] = []
    token_counts: list[int] = []
    truncated = failed = 0
    for case in cases:
        result = case.get("result")
        if result is None:
            raise ValueError("同步 evaluate_summary 需要每条 case 已包含 result")
        ok = bool(case.get("ok", result.get("status") == "completed"))
        score = float(case.get("score", 1.0 if ok else 0.0))
        if not 0 <= score <= 1:
            raise ValueError("case score 必须在 [0, 1] 范围内")
        accuracies.append(score)
        usage = result.get("usage", {})
        tokens = int(result.get("total_tokens", 0))
        token_counts.append(tokens)
        if "cost" not in case and "cost" not in result:
            raise ValueError("每个评估结果必须携带按版本化价格表计算的真实 cost")
        costs.append(float(case.get("cost", result.get("cost", 0.0))))
        if costs[-1] < 0:
            raise ValueError("case cost 不能为负数")
        latencies.append(float(result.get("critical_path_ms", result.get("wall_ms", 0.0))))
        truncated += int(bool(result.get("truncated")))
        failed += int(not ok)
    accuracy = sum(accuracies) / len(accuracies)
    cost = sum(costs) / len(costs)
    ordered = sorted(latencies)
    p95_index = max(0, min(len(ordered) - 1, int(__import__("math").ceil(0.95 * len(ordered)) - 1)))
    latency_p95 = ordered[p95_index]
    scores = normalize_metrics(accuracy, cost, latency_p95, cost_max=cost_max, latency_max_ms=latency_max_ms)
    node_count = max(1, sum(1 for node in workflow.get("nodes", []) if node.get("type") != "transform"))
    truncation_ratio = truncated / len(cases)
    penalty = min(1.0, 0.50 * int(accuracy < accuracy_min) + 0.50 * truncation_ratio + 0.005 * node_count)
    token_limit = int(workflow.get("max_total_tokens", 0) or 0)
    tokens_exceeded = bool(token_limit and any(value > token_limit for value in token_counts))
    feasible = accuracy >= accuracy_min and cost <= budget_max and truncated == 0 and failed == 0 and not tokens_exceeded
    scalar = 0.55 * scores["S_acc"] + 0.30 * scores["S_cost"] + 0.15 * scores["S_lat"] - penalty
    return {
        "accuracy": accuracy, "average_cost": cost, "latency_p95_ms": latency_p95,
        "scores": scores, "penalty": penalty, "scalar": scalar, "feasible": feasible,
        "truncated_cases": truncated, "failed_cases": failed, "node_complexity": node_count,
        "token_average": sum(token_counts) / len(token_counts), "max_tokens": max(token_counts), "case_count": len(cases),
    }


def dominates(a: Individual, b: Individual) -> bool:
    if a.feasible != b.feasible:
        return a.feasible
    if not a.feasible:
        return False
    av, bv = a.objectives, b.objectives
    return all(x >= y for x, y in zip(av, bv)) and any(x > y for x, y in zip(av, bv))


def nondominated_sort(population: list[Individual]) -> list[list[Individual]]:
    dominates_set: dict[int, list[int]] = {i: [] for i in range(len(population))}
    dominated_count = [0] * len(population)
    fronts: list[list[int]] = [[]]
    for i, left in enumerate(population):
        for j, right in enumerate(population):
            if i == j:
                continue
            if dominates(left, right):
                dominates_set[i].append(j)
            elif dominates(right, left):
                dominated_count[i] += 1
        if dominated_count[i] == 0:
            left.rank = 0
            fronts[0].append(i)
    front_index = 0
    while front_index < len(fronts) and fronts[front_index]:
        next_front: list[int] = []
        for i in fronts[front_index]:
            for j in dominates_set[i]:
                dominated_count[j] -= 1
                if dominated_count[j] == 0:
                    population[j].rank = front_index + 1
                    next_front.append(j)
        if next_front:
            fronts.append(next_front)
        front_index += 1
    result = [[population[i] for i in front] for front in fronts if front]
    # Equal objective vectors retain the structurally simpler representative.
    for front in result:
        best_by_vector: dict[tuple[bool, tuple[float, float, float]], Individual] = {}
        for item in front:
            key = (item.feasible, item.objectives)
            current = best_by_vector.get(key)
            if current is None or item.metrics.get("node_complexity", 10**6) < current.metrics.get("node_complexity", 10**6):
                best_by_vector[key] = item
        front[:] = list(best_by_vector.values())
    return result


def _crowding(front: list[Individual]) -> None:
    for item in front:
        item.crowding = 0.0
    if len(front) <= 2:
        for item in front:
            item.crowding = float("inf")
        return
    for axis in range(3):
        ordered = sorted(front, key=lambda item: item.objectives[axis])
        ordered[0].crowding = ordered[-1].crowding = float("inf")
        low, high = ordered[0].objectives[axis], ordered[-1].objectives[axis]
        if high == low:
            continue
        for index in range(1, len(ordered) - 1):
            ordered[index].crowding += (ordered[index + 1].objectives[axis] - ordered[index - 1].objectives[axis]) / (high - low)


def choose_recommendations(front: list[Individual], *, budget_max: float, accuracy_min: float) -> dict[str, Individual | None]:
    feasible = [item for item in front if item.feasible and item.metrics.get("accuracy", 0) >= accuracy_min and item.metrics.get("average_cost", float("inf")) <= budget_max]
    eco = max(feasible, key=lambda item: (item.objectives[1], item.objectives[2], -item.metrics.get("node_complexity", 0)), default=None)
    balanced = max(feasible, key=lambda item: (item.metrics.get("scalar", -float("inf")), -item.metrics.get("node_complexity", 0)), default=None)
    pro = max(feasible, key=lambda item: (item.metrics.get("accuracy", 0), item.objectives[2], -item.metrics.get("node_complexity", 0)), default=None)
    return {"eco": eco, "balanced": balanced, "pro": pro}


def _mutate(workflow: dict[str, Any], rng: random.Random) -> dict[str, Any]:
    child = json.loads(json.dumps(workflow))
    nodes = child["nodes"]
    if len(nodes) > 1 and rng.random() < 0.5:
        node = rng.choice(nodes[1:])
        available = [candidate["id"] for candidate in nodes if candidate["id"] != node["id"]]
        node["depends_on"] = [rng.choice(available)] if available and rng.random() < 0.5 else []
    else:
        node = rng.choice(nodes)
        node["max_retries"] = min(5, max(0, int(node.get("max_retries", 0)) + rng.choice([-1, 1])))
    try:
        validate_workflow(child)
        return child
    except ValueError:
        return workflow


async def evolve(base: dict[str, Any], cases: list[dict[str, Any]], evaluator: Callable[[dict[str, Any], dict[str, Any]], Any], *, population_size: int = 8, generations: int = 6, seed: int = 42, concurrency: int = 4, accuracy_min: float = 0.85, cost_max: float = 1.0, budget_max: float = 1.0, latency_max_ms: float = 5000.0, max_total_tokens: int = 6000) -> dict[str, Any]:
    """Evaluate constrained DAG mutations; evaluator(case, workflow) returns score/cost/result."""
    validate_workflow(base)
    if population_size < 2 or generations < 1 or concurrency < 1 or max_total_tokens < 1:
        raise ValueError("population_size>=2、generations>=1、concurrency>=1、max_total_tokens>=1")
    rng = random.Random(seed)
    semaphore = asyncio.Semaphore(concurrency)
    cache: dict[str, tuple[tuple[float, float, float], dict[str, Any], bool]] = {}
    inflight: dict[str, asyncio.Task[Any]] = {}
    calls = 0

    async def evaluate_one(workflow: dict[str, Any]) -> Individual:
        nonlocal calls
        candidate = Individual(workflow)
        fp = candidate.fingerprint()
        if fp in cache:
            candidate.objectives, candidate.metrics, candidate.feasible = cache[fp]
            return candidate
        if fp not in inflight:
            async def run() -> tuple[tuple[float, float, float], dict[str, Any], bool]:
                nonlocal calls
                results: list[dict[str, Any]] = []
                # Reject malformed offspring before any evaluation side effect.
                validate_workflow(workflow)
                async def one(case: dict[str, Any]) -> None:
                    nonlocal calls
                    async with semaphore:
                        calls += 1
                        value = evaluator(case, workflow)
                        value = await value if asyncio.iscoroutine(value) else value
                        if not isinstance(value, dict) or not isinstance(value.get("result"), dict):
                            raise ValueError("evaluator 必须返回 {result: workflow_result, score?: 0..1, cost?: number}")
                        results.append(value)
                await asyncio.gather(*(one(case) for case in cases))
                bounded_workflow = {**workflow, "max_total_tokens": min(int(workflow.get("max_total_tokens", max_total_tokens) or max_total_tokens), max_total_tokens)}
                summary = evaluate_summary(bounded_workflow, results, cost_max=cost_max, latency_max_ms=latency_max_ms, accuracy_min=accuracy_min, budget_max=budget_max)
                summary["evaluation_token_budget"] = max_total_tokens
                scores = summary["scores"]
                objectives = (scores["S_acc"], scores["S_cost"], scores["S_lat"])
                result = (objectives, summary, summary["feasible"])
                cache[fp] = result
                return result
            inflight[fp] = asyncio.create_task(run())
        try:
            candidate.objectives, candidate.metrics, candidate.feasible = await inflight[fp]
        finally:
            inflight.pop(fp, None)
        return candidate

    started = time.perf_counter()
    baseline = await evaluate_one(base)
    bounded_base = {**base, "max_total_tokens": min(int(base.get("max_total_tokens") or max_total_tokens), max_total_tokens)}
    population = [Individual(bounded_base)]
    while len(population) < population_size:
        population.append(Individual(_mutate(bounded_base, rng)))
    for _ in range(generations):
        population = await asyncio.gather(*(evaluate_one(item.workflow) for item in population))
        fronts = nondominated_sort(population)
        next_population: list[Individual] = []
        for front in fronts:
            _crowding(front)
            ordered = sorted(front, key=lambda item: item.crowding, reverse=True)
            for item in ordered:
                if len(next_population) < max(1, population_size // 2):
                    next_population.append(item)
        while len(next_population) < population_size:
            parent = rng.choice(next_population or population)
            next_population.append(Individual(_mutate(parent.workflow, rng)))
        population = next_population
    evaluated = await asyncio.gather(*(evaluate_one(item.workflow) for item in population))
    fronts = nondominated_sort(evaluated)
    front = fronts[0] if fronts else []
    recommendations = choose_recommendations(front, budget_max=budget_max, accuracy_min=accuracy_min)
    directory = Path(os.getenv("WORKFLOW_DATA_DIR", str(OUT_DIR)))
    directory.mkdir(parents=True, exist_ok=True)
    artifacts: dict[str, str | None] = {}
    for name, item in recommendations.items():
        if item is None:
            artifacts[name] = None
            continue
        path = directory / f"{name}.json"
        path.write_text(json.dumps(item.workflow, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        artifacts[name] = str(path)
    return {
        "pareto": [{"fingerprint": item.fingerprint(), "objectives": item.objectives, "metrics": item.metrics, "workflow": item.workflow} for item in front],
        "recommendations": {name: item.workflow if item else None for name, item in recommendations.items()},
        "baseline": {"workflow": base, "metrics": baseline.metrics},
        "recommendation_metrics": {name: item.metrics if item else None for name, item in recommendations.items()},
        "artifacts": artifacts, "stats": {"evaluations": calls, "cache_size": len(cache), "elapsed_seconds": round(time.perf_counter() - started, 3)},
    }


def gate_and_promote(profile: str, candidate: dict[str, Any], metrics: dict[str, Any], *, regressions: list[dict[str, Any]], accuracy_min: float, budget_max: float, latency_max_ms: float, source_run: str = "") -> dict[str, Any]:
    """Hard gates must pass before workflow_store atomically promotes the candidate."""
    try:
        validate_workflow(candidate)
    except ValueError as exc:
        return {"promoted": False, "reason": f"结构校验失败：{exc}"}
    if not metrics.get("feasible") or metrics.get("accuracy", 0) < accuracy_min:
        return {"promoted": False, "reason": "质量、截断或失败率门禁未通过"}
    if metrics.get("average_cost", float("inf")) > budget_max:
        return {"promoted": False, "reason": "成本超过预算上限"}
    if metrics.get("latency_p95_ms", float("inf")) > latency_max_ms:
        return {"promoted": False, "reason": "P95 延迟超过 SLA"}
    if not regressions:
        return {"promoted": False, "reason": "缺少固定回归集结果，拒绝自动晋升"}
    failed = [item for item in regressions if not item.get("ok")]
    if failed:
        return {"promoted": False, "reason": "回归门禁失败", "details": failed[:5]}
    import workflow_store
    saved = workflow_store.promote(profile, candidate, source_run=source_run)
    return {"promoted": True, "version": saved["version"], "profile": profile}
