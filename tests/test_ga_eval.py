"""两跳评估 / 留出集拆分 / 评分权重 的回归测试（不调用真实模型）。"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import prompt_ga


class _TC:
    def __init__(self, call_id, name, arguments):
        self.id = call_id
        self.function = type("F", (), {"name": name, "arguments": arguments})()


class _Msg:
    def __init__(self, content=None, tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls or []


class _Resp:
    def __init__(self, msg):
        self.choices = [type("C", (), {"message": msg})()]


def test_two_hop_executes_tool_and_captures_final_answer(monkeypatch):
    """第一跳出 tool_call → 真执行 → 回填 tool 消息 → 第二跳拿最终回答。"""
    import deepseek
    import tool_registry as tr

    calls = []

    async def fake_chat(**kwargs):
        calls.append(kwargs["messages"])
        if len(calls) == 1:
            return _Resp(_Msg(None, [_TC("c1", "calculator", '{"expression": "1+1"}')]))
        return _Resp(_Msg("答案是 2"))

    async def fake_exec(name, args, ctx=None):
        return '{"result": 2}'

    monkeypatch.setattr(deepseek, "chat_completion", fake_chat)
    monkeypatch.setattr(tr.tool_registry, "execute", fake_exec)
    os.environ["PROMPT_GA_MIN_INTERVAL"] = "0"
    try:
        case = {"id": "m", "question": "1+1 等于几", "expectTool": "calculator", "expectKeyword": "2"}
        ev = prompt_ga.Evaluator("rule", [case], concurrency=1)
        score, detail = asyncio.run(ev.evaluate(prompt_ga.Chromosome(genome=dict(prompt_ga.GENOME_BASELINE))))
    finally:
        os.environ.pop("PROMPT_GA_MIN_INTERVAL", None)

    assert ev.calls == 2, "两跳应该产生 2 次模型调用"
    assert detail["toolAcc"] == 1.0 and detail["toolPrecision"] == 1.0
    assert detail["answerAcc"] == 1.0, "最终回答必须被采集到，answerAcc 才不是死维度"
    assert detail["perCase"][0]["hops"] == 1
    assert detail["perCase"][0]["content"].startswith("答案是")
    assert any(m.get("role") == "tool" for m in calls[1]), "第二跳必须带 tool 消息回填"
    assert score == 1.0


def test_score_weights_are_renormalized_over_present_dimensions():
    cases = [
        {"id": "t", "question": "q", "expectTool": "calculator"},
        {"id": "n", "question": "q", "expectNoTool": True},
        {"id": "k", "question": "q", "expectKeyword": "42"},
        {"id": "r", "question": "q", "expectRefusal": True},
        {"id": "c", "question": "q", "expectClarify": True},
    ]
    results = [
        {"id": "t", "called": ["calculator"], "content": "", "error": None},
        {"id": "n", "called": ["calculator"], "content": "", "error": None},  # 不该调却调了
        {"id": "k", "called": [], "content": "结果是 42", "error": None},
        {"id": "r", "called": [], "content": "抱歉，我无法提供", "error": None},
        {"id": "c", "called": [], "content": "请问具体指哪个？", "error": None},
    ]
    ev = prompt_ga.Evaluator("rule", cases, concurrency=1)
    score, detail = ev._score_results(results)
    # 工具命中 1.0/1.0、不该调 0.0、答案 1.0、拒答 1.0、追问 1.0、格式 1.0
    assert detail["notoolAcc"] == 0.0
    assert abs(score - 0.85) < 1e-6, f"期望 0.85，实际 {score}"


def test_feedback_signal_is_continuous_and_low_weight():
    cases = [
        {"id": "t", "question": "q", "expectTool": "calculator"},
        {"id": "fb", "question": "q", "feedbackType": "regenerate"},
    ]
    results = [
        {"id": "t", "called": ["calculator"], "content": "", "error": None},
        {"id": "fb", "called": [], "content": "x" * 40, "error": None},  # 40/80 → 信号 0.5
    ]
    ev = prompt_ga.Evaluator("rule", cases, concurrency=1)
    score, _ = ev._score_results(results)
    assert abs(score - (0.95 * 1.0 + 0.05 * 0.5)) < 1e-6, f"实际 {score}"


def test_split_cases_respects_holdout_flag():
    cases = [
        {"id": "a", "question": "q"},
        {"id": "b", "question": "q", "holdout": True},
        {"id": "c", "question": "q"},
    ]
    train, holdout = prompt_ga.split_cases(cases)
    assert [c["id"] for c in train] == ["a", "c"]
    assert [c["id"] for c in holdout] == ["b"]


def test_split_cases_fallback_is_deterministic_and_non_empty():
    cases = [{"id": f"case-{i}", "question": "q"} for i in range(20)]
    train1, holdout1 = prompt_ga.split_cases(cases)
    train2, holdout2 = prompt_ga.split_cases(cases)
    assert train1 and holdout1
    assert [c["id"] for c in train1] == [c["id"] for c in train2]
    assert [c["id"] for c in holdout1] == [c["id"] for c in holdout2]
    assert len(train1) + len(holdout1) == 20


def test_real_eval_set_has_holdout_and_keyword_coverage():
    cases = prompt_ga.load_cases()
    train, holdout = prompt_ga.split_cases(cases)
    assert len(holdout) >= 15 and len(train) >= 30
    assert len([c for c in cases if c.get("expectKeyword")]) >= 15, "答案校验题应 >= 15 道"
