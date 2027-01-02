"""分层可验证奖励（RLVR）与退化组监控（frac_degenerate）回归测试（纯离线）。"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import coach_agent
import prompt_ga
import self_improve
import verifiable_fitness as vf


def test_reward_vector_separates_system_failure_from_policy_failure():
    case = {"id": "m", "question": "1+1", "expectTool": "calculator", "expectKeyword": "2"}
    ok = vf.build_reward_vector(case, {"called": ["calculator"], "content": "答案是 2", "error": None})
    assert ok.status == vf.STATUS_PASS and ok.reward == 1.0
    assert ok.components["tool_select"] == 1.0 and ok.components["answer"] == 1.0

    bad = vf.build_reward_vector(case, {"called": [], "content": "2", "error": None})
    assert bad.status == vf.STATUS_FAIL
    assert bad.components["tool_select"] == 0.0 and bad.components["answer"] == 1.0

    timeout = vf.build_reward_vector(case, {"called": [], "content": "", "error": "工具执行超时"})
    assert timeout.status == vf.STATUS_TIMEOUT
    assert timeout.reason == "工具执行超时"

    feedback = vf.build_reward_vector({"id": "fb", "feedbackType": "regenerate"},
                                      {"called": [], "content": "x" * 40, "error": None})
    assert feedback.status == vf.STATUS_UNJUDGEABLE
    assert feedback.reward == 0.5


def test_verifier_summary_reports_coverage_and_versions():
    case = {"id": "a", "expectTool": "calculator"}
    vectors = [
        vf.build_reward_vector(case, {"called": ["calculator"], "content": "", "error": None}),
        vf.build_reward_vector({"id": "fb", "feedbackType": "regenerate"},
                               {"called": [], "content": "abc", "error": None}),
        vf.build_reward_vector(case, {"called": [], "content": "", "error": "timeout"}),
    ]
    summary = vf.summarise_vectors(vectors)
    assert summary["verifierVersion"] == vf.VERIFIER_VERSION
    assert abs(summary["passRate"] - 1 / 3) < 1e-3
    assert abs(summary["unjudgeableRate"] - 1 / 3) < 1e-3
    assert abs(summary["timeoutRate"] - 1 / 3) < 1e-3
    assert abs(summary["componentCoverage"] - 2 / 3) < 1e-3
    assert summary["verifierVersions"] == [vf.VERIFIER_VERSION]


def test_degeneracy_metrics_match_grpo_group_definition():
    # 3 道题 × 4 个体：一道全 1、一道全 0、一道有区分度
    rewards = {
        "easy": [1.0, 1.0, 1.0, 1.0],
        "hard": [0.0, 0.0, 0.0, 0.0],
        "mixed": [0.25, 0.5, 0.75, 1.0],
    }
    m = vf.degeneracy_metrics(rewards, population=4, elapsed_sec=2.0)
    assert abs(m["fracDegenerate"] - 2 / 3) < 1e-3
    assert abs(m["effectiveGroupRatio"] - 1 / 3) < 1e-3
    assert m["datums"] == 4 and m["effectiveTracks"] == 4
    assert m["effectiveTrackThroughput"] == 2.0
    assert m["allCorrectGroups"] == 1 and m["allZeroGroups"] == 1 and m["mixedGroups"] == 1
    assert not m["zeroSignal"]

    zero = vf.degeneracy_metrics({"easy": [1.0, 1.0], "hard": [0.0, 0.0]}, population=2)
    assert zero["fracDegenerate"] == 1.0
    assert zero["datums"] == 0 and zero["zeroSignal"] is True

    empty = vf.degeneracy_metrics({}, population=4)
    assert empty["fracDegenerate"] == 0.0 and empty["zeroSignal"] is False


class _Msg:
    def __init__(self, content=None):
        self.content = content
        self.tool_calls = []


class _Resp:
    def __init__(self, content):
        self.choices = [type("C", (), {"message": _Msg(content)})()]


def test_llm_judge_is_on_demand_cached_and_budgeted(monkeypatch):
    import deepseek

    calls = []

    async def fake_chat(**kwargs):
        calls.append(1)
        return _Resp('{"score": 4, "reason": "ok"}')

    monkeypatch.setattr(deepseek, "chat_completion", fake_chat)
    cases = [
        {"id": "hard", "question": "算一下", "expectTool": "calculator"},
        {"id": "fb", "question": "重写", "feedbackType": "regenerate"},
    ]
    results = [
        {"id": "hard", "called": ["calculator"], "content": "2", "error": None},
        {"id": "fb", "called": [], "content": "改进后的回答", "error": None},
    ]
    ev = prompt_ga.Evaluator("llm", cases, concurrency=1)
    vectors = [vf.build_reward_vector(c, r) for c, r in zip(cases, results)]
    first = asyncio.run(ev._judge_all(results, vectors=vectors))
    assert first["mode"] == "on-demand"
    assert first["judgedCount"] == 1, "只有反馈题需要 L2 裁判"
    assert first["perCase"] == [-1.0, 0.8]

    second = asyncio.run(ev._judge_all(results, vectors=vectors))
    assert second["cacheHits"] == 1 and second["judgedCount"] == 0
    assert len(calls) == 1, "轨迹哈希命中缓存后不应再调用裁判"

    # 预算上限在按需模式下生效：两道不可判定题只放行 1 道
    cases2 = cases + [{"id": "fb2", "question": "再重写", "feedbackType": "regenerate"}]
    results2 = results + [{"id": "fb2", "called": [], "content": "再改一版", "error": None}]
    ev2 = prompt_ga.Evaluator("llm", cases2, concurrency=1)
    ev2._judge_budget = 1
    vectors2 = [vf.build_reward_vector(c, r) for c, r in zip(cases2, results2)]
    third = asyncio.run(ev2._judge_all(results2, vectors=vectors2))
    assert third["budgetCapped"] is True and third["judgedCount"] == 1


def test_evaluator_attaches_reward_vectors_and_no_judge_penalty(monkeypatch):
    import deepseek
    import tool_registry as tr

    class TC:
        def __init__(self, call_id, name, arguments):
            self.id = call_id
            self.function = type("F", (), {"name": name, "arguments": arguments})()

    class TMsg:
        def __init__(self, content=None, tool_calls=None):
            self.content = content
            self.tool_calls = tool_calls or []

    class TResp:
        def __init__(self, msg):
            self.choices = [type("C", (), {"message": msg})()]

    calls = []

    async def fake_chat(**kwargs):
        calls.append(1)
        if len(calls) == 1:
            return TResp(TMsg(None, [TC("c1", "calculator", '{"expression": "1+1"}')]))
        return TResp(TMsg("答案是 2"))

    async def fake_exec(name, args, ctx=None):
        return '{"result": 2}'

    monkeypatch.setattr(deepseek, "chat_completion", fake_chat)
    monkeypatch.setattr(tr.tool_registry, "execute", fake_exec)
    os.environ["PROMPT_GA_MIN_INTERVAL"] = "0"
    try:
        case = {"id": "m", "question": "1+1", "expectTool": "calculator", "expectKeyword": "2"}
        ev = prompt_ga.Evaluator("llm", [case], concurrency=1)
        score, detail = asyncio.run(ev.evaluate(prompt_ga.Chromosome(genome=dict(prompt_ga.GENOME_BASELINE))))
    finally:
        os.environ.pop("PROMPT_GA_MIN_INTERVAL", None)

    assert score == 1.0, "无需 L2 裁判时不能凭空扣掉一半规则分"
    assert detail["judgeMode"] == "on-demand" and detail["judgedCount"] == 0
    assert detail["verifier"]["verifierVersion"] == vf.VERIFIER_VERSION
    assert len(detail["rewardVectors"]) == 1
    assert detail["rewardVectors"][0]["status"] == vf.STATUS_PASS


def test_live_backfills_judge_score_into_reward_vector(monkeypatch):
    """L2 一旦成功返回分数，必须能回填到 RewardVector（camelCase 键不可直接展开构造）。"""
    import deepseek
    import tool_registry as tr

    class TMsg:
        def __init__(self, content=None, tool_calls=None):
            self.content = content
            self.tool_calls = tool_calls or []

    class TResp:
        def __init__(self, content):
            self.choices = [type("C", (), {"message": TMsg(content)})()]

    async def fake_chat(**kwargs):
        if "评分标准" in kwargs["messages"][0]["content"]:
            return TResp('{"score": 4, "reason": "ok"}')
        return TResp("已改进的回答")

    async def fake_exec(name, args, ctx=None):
        return "{}"

    monkeypatch.setattr(deepseek, "chat_completion", fake_chat)
    monkeypatch.setattr(tr.tool_registry, "execute", fake_exec)
    os.environ["PROMPT_GA_MIN_INTERVAL"] = "0"
    try:
        case = {"id": "fb", "question": "重写", "feedbackType": "regenerate"}
        ev = prompt_ga.Evaluator("llm", [case], concurrency=1)
        score, detail = asyncio.run(ev.evaluate(prompt_ga.Chromosome(genome=dict(prompt_ga.GENOME_BASELINE))))
    finally:
        os.environ.pop("PROMPT_GA_MIN_INTERVAL", None)

    vec = detail["rewardVectors"][0]
    assert vec["judgeScore"] == 0.8
    assert vec["status"] == vf.STATUS_UNJUDGEABLE
    assert abs(vec["reward"] - 0.8) < 1e-3, "不可判定题应以 L2 裁判分为准，不被长度代理稀释"
    assert detail["judgeFailures"] == 0


def test_exploration_reinjects_missing_alleles_and_counts_generations(monkeypatch):
    import random

    cfg = prompt_ga.GAConfig(population=6, generations=4, elite=2, patience=5, judge="mock")

    async def zero_signal_eval(self, chrom):
        vectors = [{"caseId": c.get("id", "?"), "reward": 1.0, "status": vf.STATUS_PASS}
                   for c in self.cases]
        return 1.0, {"mode": "mock", "rewardVectors": vectors, "verifier": vf.summarise_vectors([])}

    monkeypatch.setattr(prompt_ga.Evaluator, "evaluate", zero_signal_eval)
    result = asyncio.run(prompt_ga.evolve(cfg, prompt_ga.DEFAULT_CASES[:4]))
    gen_records = [h for h in result["history"] if "best" in h]
    assert gen_records[0]["fracDegenerate"] == 1.0
    assert gen_records[0]["degeneracy"]["zeroSignal"] is True
    assert result["stats"]["explorationGenerations"] >= 1
    assert any("零信号代" in h.get("note", "") for h in result["history"])

    rng = random.Random(42)
    pop = [prompt_ga.Chromosome(genome=dict(prompt_ga.GENOME_BASELINE)) for _ in range(6)]
    injected = prompt_ga.next_population(pop, rng, cfg, exploration=True)
    assert any(c.origin == "explore" for c in injected)
    assert len({c.fingerprint() for c in injected}) > 1


def test_gate_rejects_degenerate_population_and_unjudgeable_evidence(monkeypatch):
    genome = dict(prompt_ga.GENOME_BASELINE)
    cases = [{"id": "a", "question": "q", "expectTool": "calculator"}]
    monkeypatch.setattr(self_improve, "run_regression_tests", lambda timeout=300: [])

    class FakeEvaluator:
        def __init__(self, mode, cs, concurrency=2):
            self.calls = 0

        async def evaluate(self, chrom):
            return 0.9, {"mode": "rule", "errors": 0, "verifier": {
                "verifierVersion": vf.VERIFIER_VERSION, "unjudgeableRate": 0.0}}

    monkeypatch.setattr(prompt_ga, "Evaluator", FakeEvaluator)
    degenerate = {"fracDegenerate": 1.0, "effectiveGroupRatio": 0.0, "datums": 0}
    gate = asyncio.run(self_improve.gate_candidate(
        genome, judge="rule", min_delta=0.01, cases=cases, run_tests=False,
        population_metrics=degenerate,
    ))
    assert not gate["passed"]
    assert any("有效区分度不足" in r for r in gate["reasons"])

    class BadVerifierEvaluator(FakeEvaluator):
        async def evaluate(self, chrom):
            return 0.9, {"mode": "rule", "errors": 0, "verifier": {
                "verifierVersion": vf.VERIFIER_VERSION, "unjudgeableRate": 0.8}}

    monkeypatch.setattr(prompt_ga, "Evaluator", BadVerifierEvaluator)
    gate2 = asyncio.run(self_improve.gate_candidate(
        genome, judge="rule", min_delta=0.01, cases=cases, run_tests=False,
    ))
    assert not gate2["passed"]
    assert any("不可判定率" in r for r in gate2["reasons"])


def test_coach_verifiable_verdict_skips_llm_judge():
    case = {"query": "算一下 1+1", "expected_tool": "calc",
            "verifiable_checks": [{"type": "tool_called", "tool": "calculator"}]}
    trace = {"actual_tools": ["calculator"], "actual_reply": "2", "timeline_summary": "#1 (chat) -> tool_call"}
    verdict = coach_agent.deterministic_verdict(case, trace)
    assert verdict is not None and verdict["passed"] is True
    assert verdict["judgeMode"] == "verifiable"

    bad_trace = {"actual_tools": [], "actual_reply": "2", "timeline_summary": "#1 (chat) -> error | timeout"}
    fail = coach_agent.deterministic_verdict(case, bad_trace)
    assert fail is not None and fail["passed"] is False
    assert fail["failed_stage"] == "tool_execution"

    semantic = {"query": "写首诗", "expected_behavior": "意境优美"}
    assert coach_agent.deterministic_verdict(semantic, trace) is None, "语义题应降级给 LLM 裁判"
