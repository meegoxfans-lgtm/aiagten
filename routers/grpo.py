"""GRPO 退化组监控测试接口（供 static/grpo-test.html 调用）。

全部复用 `verifiable_fitness` 的纯函数，不调用模型、不写业务状态：
- GET  /api/grpo/overview        最近 GA 运行的逐代退化指标 + 验证器契约
- POST /api/grpo/degeneracy      奖励矩阵 → frac_degenerate / effectiveTracks 等
- POST /api/grpo/simulate        按模式生成奖励矩阵并计算指标
- POST /api/grpo/reward-vector   单题轨迹 → 可验证奖励向量与分量
"""
from __future__ import annotations

import json
import math
import os
import random
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import verifiable_fitness as vf

router = APIRouter(prefix="/api/grpo", tags=["GRPO"])

ROOT = Path(__file__).resolve().parent.parent
PROMPT_RUNS_DIR = ROOT / "data" / "prompt_evolution" / "runs"
SELF_IMPROVE_DIR = Path(os.getenv("SELF_IMPROVE_DIR", str(ROOT / "data" / "self_improve")))
PROGRESS_PATH = SELF_IMPROVE_DIR / "progress.json"

MAX_GROUPS = 400
MAX_POPULATION = 200
MAX_RUNS = 8


# ── 请求模型 ──────────────────────────────────────────────

class DegeneracyRequest(BaseModel):
    rewardsByCase: dict[str, list[float]] = Field(default_factory=dict)
    population: int | None = Field(default=None, ge=1, le=MAX_POPULATION)
    elapsedSec: float = Field(default=0.0, ge=0.0)
    tolerance: float = Field(default=1e-9, ge=0.0)


class SimulateRequest(BaseModel):
    cases: int = Field(default=12, ge=1, le=MAX_GROUPS)
    population: int = Field(default=8, ge=2, le=MAX_POPULATION)
    mode: str = Field(default="mixed")
    seed: int | None = Field(default=None, ge=0, le=2**31 - 1)
    degenerateRatio: float = Field(default=0.25, ge=0.0, le=1.0)


class RewardVectorRequest(BaseModel):
    case: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] = Field(default_factory=dict)
    reward: float | None = None
    judgeScore: float | None = None


# ── 工具函数 ──────────────────────────────────────────────

def _clean_matrix(raw: dict[str, list[float]]) -> dict[str, list[float]]:
    """裁剪到 [0,1] 并剔除 nan/inf，防止异常值污染统计。"""
    out: dict[str, list[float]] = {}
    for idx, (case_id, values) in enumerate(raw.items()):
        if idx >= MAX_GROUPS:
            raise HTTPException(status_code=400, detail=f"题目数量超过上限 {MAX_GROUPS}")
        if not isinstance(values, list):
            raise HTTPException(status_code=400, detail=f"题 {case_id} 的奖励必须是数组")
        if len(values) > MAX_POPULATION:
            raise HTTPException(status_code=400, detail=f"题 {case_id} 的个体数超过上限 {MAX_POPULATION}")
        cleaned: list[float] = []
        for v in values:
            try:
                f = float(v)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(f):
                continue
            cleaned.append(min(1.0, max(0.0, round(f, 6))))
        if cleaned:
            out[str(case_id)] = cleaned
    return out


def _group_details(rewards_by_case: dict[str, list[float]], tolerance: float) -> list[dict[str, Any]]:
    """每题一组：给出奖励条带、极差与退化类型，供页面逐组可视化。"""
    groups: list[dict[str, Any]] = []
    for case_id, values in rewards_by_case.items():
        spread = max(values) - min(values)
        degenerate = spread <= tolerance
        if degenerate:
            kind = "all_correct" if min(values) >= 1.0 - tolerance else (
                "all_zero" if max(values) <= tolerance else "identical"
            )
        else:
            kind = "mixed"
        groups.append({
            "caseId": case_id,
            "rewards": [round(float(v), 4) for v in values],
            "spread": round(spread, 4),
            "degenerate": degenerate,
            "kind": kind,
            "mean": round(sum(values) / len(values), 4),
        })
    return groups


def _verifier_contract() -> dict[str, Any]:
    return {
        "id": vf.VERIFIER_ID,
        "version": vf.VERIFIER_VERSION,
        "judgePromptVersion": vf.JUDGE_PROMPT_VERSION,
        "componentWeights": vf.COMPONENT_WEIGHTS,
        "statuses": [vf.STATUS_PASS, vf.STATUS_FAIL, vf.STATUS_TIMEOUT, vf.STATUS_UNJUDGEABLE],
    }


def _generation_row(rec: dict[str, Any]) -> dict[str, Any]:
    deg = rec.get("degeneracy") or {}
    return {
        "generation": rec.get("generation"),
        "best": rec.get("best"),
        "avg": rec.get("avg"),
        "worst": rec.get("worst"),
        "diversity": rec.get("diversity"),
        "bestOrigin": rec.get("bestOrigin"),
        "fracDegenerate": deg.get("fracDegenerate", rec.get("fracDegenerate")),
        "effectiveGroupRatio": deg.get("effectiveGroupRatio", rec.get("effectiveGroupRatio")),
        "datums": deg.get("datums"),
        "effectiveTracks": deg.get("effectiveTracks"),
        "allCorrectGroups": deg.get("allCorrectGroups"),
        "allZeroGroups": deg.get("allZeroGroups"),
        "mixedGroups": deg.get("mixedGroups"),
        "meanReward": deg.get("meanReward"),
        "zeroSignal": deg.get("zeroSignal"),
        "exploration": rec.get("exploration"),
        "note": rec.get("note"),
    }


def _load_runs(limit: int = MAX_RUNS) -> list[dict[str, Any]]:
    """扫描 prompt_evolution/runs，读取带 history.json 的运行记录（新→旧）。"""
    runs: list[dict[str, Any]] = []
    if not PROMPT_RUNS_DIR.is_dir():
        return runs
    dirs = sorted(
        (p for p in PROMPT_RUNS_DIR.iterdir() if p.is_dir()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for d in dirs:
        hist_path = d / "history.json"
        if not hist_path.is_file():
            continue
        try:
            hist = json.loads(hist_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(hist, list):
            continue
        cfg: dict[str, Any] = {}
        cfg_path = d / "config.json"
        if cfg_path.is_file():
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            except Exception:
                cfg = {}
        gens = [_generation_row(h) for h in hist if isinstance(h, dict)]
        runs.append({
            "runId": d.name,
            "judge": cfg.get("judge") or ("mock" if d.name.endswith("-mock") else "rule"),
            "config": cfg,
            "updatedAt": round(d.stat().st_mtime, 3),
            "generations": gens,
        })
        if len(runs) >= limit:
            break
    return runs


def _load_live() -> dict[str, Any] | None:
    if not PROGRESS_PATH.is_file():
        return None
    try:
        data = json.loads(PROGRESS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    gate = data.get("gate") or {}
    checks = gate.get("checks") or {}
    history = [
        _generation_row(h) for h in (data.get("history") or []) if isinstance(h, dict)
    ]
    progress = data.get("progress") or {}
    return {
        "sessionId": data.get("sessionId"),
        "phase": data.get("phase"),
        "phaseLabel": data.get("phaseLabel"),
        "updatedAt": data.get("updatedAt"),
        "config": data.get("config"),
        "progress": progress,
        "history": history,
        "gate": {
            "passed": gate.get("passed"),
            "reasons": gate.get("reasons") or [],
            "effectiveGroupRatio": checks.get("effectiveGroupRatio"),
            "unjudgeableRate": checks.get("unjudgeableRate"),
        },
    }


def _simulate_matrix(
    cases: int, population: int, mode: str, rng: random.Random, degenerate_ratio: float
) -> dict[str, list[float]]:
    matrix: dict[str, list[float]] = {}
    for i in range(cases):
        cid = f"case-{i + 1:02d}"
        if mode == "all_correct":
            vals = [1.0] * population
        elif mode == "all_zero":
            vals = [0.0] * population
        elif mode == "noisy":
            vals = [round(rng.random(), 4) for _ in range(population)]
        elif mode == "binary":
            p = rng.choice([0.0, 0.15, 0.4, 0.6, 0.85, 1.0])
            vals = [1.0 if rng.random() < p else 0.0 for _ in range(population)]
        else:  # mixed：一部分题组内奖励完全相同，其余题有区分度
            if rng.random() < degenerate_ratio:
                base = round(rng.choice([0.0, 0.5, 1.0]) if rng.random() < 0.6 else rng.random(), 4)
                vals = [base] * population
            else:
                center = rng.uniform(0.2, 0.8)
                vals = [round(min(1.0, max(0.0, rng.gauss(center, 0.18))), 4) for _ in range(population)]
                if max(vals) - min(vals) <= 1e-9:
                    vals[0] = round(min(1.0, vals[0] + 0.1), 4)
        matrix[cid] = vals
    return matrix


# ── 接口 ──────────────────────────────────────────────────

@router.get("/overview")
async def grpo_overview() -> dict[str, Any]:
    return {
        "verifier": _verifier_contract(),
        "runs": _load_runs(),
        "live": _load_live(),
        "serverTime": round(time.time(), 3),
    }


@router.post("/degeneracy")
async def grpo_degeneracy(req: DegeneracyRequest) -> dict[str, Any]:
    cleaned = _clean_matrix(req.rewardsByCase)
    if not cleaned:
        raise HTTPException(status_code=400, detail="至少需要一道题的一组奖励")
    population = req.population or max(len(v) for v in cleaned.values())
    metrics = vf.degeneracy_metrics(
        cleaned, population, elapsed_sec=req.elapsedSec, tolerance=req.tolerance
    )
    return {
        "metrics": metrics,
        "groups": _group_details(cleaned, req.tolerance),
        "population": population,
        "tolerance": req.tolerance,
    }


@router.post("/simulate")
async def grpo_simulate(req: SimulateRequest) -> dict[str, Any]:
    mode = req.mode if req.mode in {"mixed", "binary", "noisy", "all_correct", "all_zero"} else "mixed"
    rng = random.Random(req.seed)
    matrix = _simulate_matrix(req.cases, req.population, mode, rng, req.degenerateRatio)
    metrics = vf.degeneracy_metrics(matrix, req.population, elapsed_sec=1.0)
    return {
        "mode": mode,
        "seed": req.seed,
        "metrics": metrics,
        "groups": _group_details(matrix, 1e-9),
        "matrix": matrix,
    }


@router.post("/reward-vector")
async def grpo_reward_vector(req: RewardVectorRequest) -> dict[str, Any]:
    if not req.case:
        raise HTTPException(status_code=400, detail="case 不能为空")
    vector = vf.build_reward_vector(
        req.case,
        req.result,
        reward=req.reward,
        judge_score=req.judgeScore,
    )
    return {
        "vector": vector.to_dict(),
        "componentReward": vf.component_reward(vector.components),
        "summary": vf.summarise_vectors([vector]),
    }
