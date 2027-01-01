"""受控自我改进闭环回归测试（纯离线，不依赖服务器和模型）。

覆盖：门禁规则、晋升、驳回、回滚、失败案例入库、运行时提示词拼接。
"""

from __future__ import annotations

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import asyncio
import itertools
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch



ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import prompt_ga  # noqa: E402
import prompt_store  # noqa: E402
import self_improve  # noqa: E402


def _all_genomes() -> list[dict[str, str]]:
    loci = prompt_ga.LOCUS_ORDER
    combos = itertools.product(*[[a.id for a in prompt_ga.LOCI[locus]] for locus in loci])
    return [dict(zip(loci, combo)) for combo in combos]


def _mock_score(genome: dict[str, str]) -> float:
    chrom = prompt_ga.Chromosome(genome=genome)
    evaluator = prompt_ga.Evaluator("mock", prompt_ga.DEFAULT_CASES)
    return evaluator._mock(chrom.render(), chrom)[0]


def main() -> int:
    passed = 0
    total = 0

    def expect(name: str, condition: bool, detail: str = "") -> None:
        nonlocal passed, total
        total += 1
        ok = bool(condition)
        if ok:
            passed += 1
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not ok else ""))

    tmp = tempfile.TemporaryDirectory()
    old_dir = os.environ.get("SELF_IMPROVE_DIR")
    os.environ["SELF_IMPROVE_DIR"] = tmp.name
    try:
        cases = prompt_ga.DEFAULT_CASES
        baseline_genome = dict(prompt_ga.GENOME_BASELINE)
        baseline_score = _mock_score(baseline_genome)

        scored = sorted(((_mock_score(g), g) for g in _all_genomes()), key=lambda item: item[0])
        worse_score, worse_genome = scored[0]
        mid_score, mid_genome = next((s, g) for s, g in scored if s >= baseline_score + 0.05)
        best_score, best_genome = scored[-1]

        print("1. 初始状态与提示词拼接")
        expect("初始没有生效版本", prompt_store.get_active_version() is None)
        expect("没有活跃版本时基础提示词原样返回", prompt_store.compose_system_prompt("utility-skill", "BASE") == "BASE")
        expect("mock 分数分布符合预期", best_score > mid_score > baseline_score > worse_score,
               f"best={best_score} mid={mid_score} base={baseline_score} worse={worse_score}")

        print("2. 候选校验")
        bad_genome = dict(best_genome)
        bad_genome["tool_policy"] = "invented"
        expect("未知等位基因被拒绝", any("不在候选池" in e for e in self_improve.validate_genome(bad_genome)))
        missing = {k: v for k, v in best_genome.items() if k != "brevity"}
        expect("缺少位点被拒绝", any("缺少位点" in e for e in self_improve.validate_genome(missing)))
        extra = {**best_genome, "extra": "x"}
        expect("多余位点被拒绝", any("未知位点" in e for e in self_improve.validate_genome(extra)))
        expect("合法基因组通过校验", self_improve.validate_genome(best_genome) == [])

        print("3. 门禁：mock 不允许直接晋升")
        gate_mock = asyncio.run(self_improve.gate_candidate(best_genome, judge="mock", cases=cases, run_tests=False))
        expect("mock 无 --allow-mock 被拒绝", not gate_mock["passed"])
        expect("拒绝原因说明 mock 限制", any("mock" in r for r in gate_mock["reasons"]))

        print("4. 门禁：回归测试失败则直接驳回")
        original_runner = self_improve.run_regression_tests
        self_improve.run_regression_tests = lambda timeout=300: [
            {"name": "fake_test", "ok": False, "exitCode": 1, "tail": "boom"}
        ]
        try:
            gate_tests = asyncio.run(self_improve.gate_candidate(
                best_genome, judge="mock", allow_mock=True, cases=cases, run_tests=True,
            ))
        finally:
            self_improve.run_regression_tests = original_runner
        expect("回归测试失败时门禁不通过", not gate_tests["passed"])
        expect("拒绝原因指出失败的测试", any("fake_test" in r for r in gate_tests["reasons"]))
        expect("测试失败时不调用评估", gate_tests["candidate"] is None)

        print("5. 门禁：分数更低的候选被驳回")
        gate_worse = asyncio.run(self_improve.gate_candidate(
            worse_genome, judge="mock", allow_mock=True, cases=cases, run_tests=False,
        ))
        expect("低分候选不通过", not gate_worse["passed"])
        expect("拒绝原因指出分数未达门槛", any("未达晋升门槛" in r for r in gate_worse["reasons"]))
        expect("低分候选分数被记录", gate_worse["candidate"]["score"] == worse_score)
        self_improve.record_rejection(worse_genome, gate_worse["reasons"], judge="mock", note="test")
        store = prompt_store.load_store()
        expect("驳回写入审计历史", store["history"][-1]["action"] == "rejected")
        expect("驳回不产生版本", prompt_store.get_active_version() is None)

        print("6. 晋升 v1 并检查运行时提示词拼接")
        gate_mid = asyncio.run(self_improve.gate_candidate(
            mid_genome, judge="mock", allow_mock=True, cases=cases, run_tests=False,
        ))
        expect("中分候选通过门禁", gate_mid["passed"], str(gate_mid["reasons"]))
        entry_v1 = self_improve.promote_candidate(mid_genome, gate_mid, judge="mock", note="test v1")
        expect("v1 生效", prompt_store.get_active_version() == 1 and entry_v1["version"] == 1)
        composed = prompt_store.compose_system_prompt("utility-skill", "BASE")
        expect("utility-skill 拼上行为偏好层", "BASE" in composed and "行为偏好层（v1" in composed and entry_v1["prompt"] in composed)
        expect("reader-skill 同样生效", "行为偏好层（v1" in prompt_store.compose_system_prompt("reader-skill", "BASE"))
        expect("video-skill 不受影响", prompt_store.compose_system_prompt("video-skill", "BASE") == "BASE")
        expect("历史记录有晋升事件", prompt_store.load_store()["history"][-1]["action"] == "promote")

        print("7. 会话层实际生效（ChatSession.get_system_prompt）")
        import tools  # noqa: F401  触发技能与工具注册
        from chat_session import ChatSession

        utility_session = ChatSession("utility-skill", [{"role": "user", "content": "hi"}])
        video_session = ChatSession("video-skill", [{"role": "user", "content": "hi"}])
        utility_prompt = utility_session.get_system_prompt()
        expect("ChatSession 注入行为偏好层", "行为偏好层（v1" in utility_prompt)
        expect("ChatSession 保留原有可视化指令", "对话可视化" in utility_prompt)
        expect("视频技能会话不被注入", "行为偏好层" not in video_session.get_system_prompt())
        feishu_prompt = ChatSession("feishu-chat", []).get_system_prompt()
        expect("飞书保留纯文本规则且不注入可视化", "纯文本" in feishu_prompt and "对话可视化" not in feishu_prompt)
        with patch("viz_prompt.VIZ_ENABLED", False):
            expect("关闭可视化后不注入", "对话可视化" not in utility_session.get_system_prompt())

        zone = timezone(timedelta(hours=5, minutes=30))
        before = datetime(2026, 12, 31, 0, 1, tzinfo=zone)
        later = before.replace(hour=23)
        next_day = before + timedelta(days=1)
        with patch("chat_session.datetime") as clock:
            clock.now.return_value.astimezone.side_effect = [before, later, next_day]
            morning, evening, tomorrow = [utility_session.get_system_prompt() for _ in range(3)]
        prefix, _, tail = morning.partition("\n\n## 当前日期\n")
        expect("同日不同时刻提示词完全相同", morning == evening)
        expect("跨日只更新日期尾缀", tomorrow.startswith(prefix + "\n\n## 当前日期\n") and tomorrow != morning)
        expect("日期尾缀使用本地日期、正确星期和实际偏移", "2026-12-31（星期四，UTC+05:30）" in tail and "2027-01-01（星期五，UTC+05:30）" in tomorrow)
        expect("可视化在热加载偏好之前", 0 <= prefix.find("对话可视化") < prefix.find("行为偏好层"))

        from tools import datetime_tool

        with patch("tools.datetime_tool.datetime") as clock:
            clock.now.return_value = before
            time_result = asyncio.run(datetime_tool.execute({"format": "星期"}, {}))
        expect("时间工具返回正确星期且接口不变", time_result == {"currentTime": "四", "weekday": "四"})

        async def check_requests():
            specs = utility_session.get_tool_specs()
            reverse_specs = list(reversed(specs))
            history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
            with patch("chat_session.chat_completion", new_callable=AsyncMock) as completion, patch("chat_session.datetime") as clock:
                clock.now.return_value = before
                await utility_session.invoke_model(messages=history)
                await utility_session.invoke_model(messages=history, tools=reverse_specs)
                await utility_session.invoke_model(messages=history, tools=[])
            default, explicit, empty = [call.kwargs for call in completion.await_args_list]
            names = [spec["function"]["name"] for spec in default["tools"]]
            expect("默认和显式工具顺序不同也发出相同请求", default == explicit and names == sorted(names))
            expect("排序不改动调用方列表", reverse_specs == list(reversed(specs)))
            expect("显式空工具不回填，历史顺序不变", empty["tools"] is None and empty["messages"][1:] == history)

        asyncio.run(check_requests())

        print("8. 相同候选不重复晋升；更好的候选晋升为 v2 并回滚")
        gate_same = asyncio.run(self_improve.gate_candidate(
            mid_genome, judge="mock", allow_mock=True, cases=cases, run_tests=False,
        ))
        expect("与当前版本相同的候选被拒绝", not gate_same["passed"] and any("相同" in r for r in gate_same["reasons"]))
        gate_best = asyncio.run(self_improve.gate_candidate(
            best_genome, judge="mock", allow_mock=True, cases=cases, run_tests=False,
        ))
        expect("高分候选通过门禁", gate_best["passed"], str(gate_best["reasons"]))
        entry_v2 = self_improve.promote_candidate(best_genome, gate_best, judge="mock", note="test v2")
        expect("v2 生效", prompt_store.get_active_version() == 2 and entry_v2["version"] == 2)
        updated_prompt = utility_session.get_system_prompt()
        expect("原会话热加载 v2，静态前缀不变", "行为偏好层（v2" in updated_prompt and updated_prompt.split("## 行为偏好层", 1)[0] == utility_prompt.split("## 行为偏好层", 1)[0])
        rolled = self_improve.rollback()
        expect("回滚退回 v1", rolled["version"] == 1 and prompt_store.get_active_version() == 1)
        expect("回滚写入审计历史", prompt_store.load_store()["history"][-1]["action"] == "rollback")
        expect("回滚后提示词切回 v1", "行为偏好层（v1" in prompt_store.compose_system_prompt("utility-skill", "BASE"))
        try:
            self_improve.rollback()
            no_earlier = False
        except ValueError:
            no_earlier = True
        expect("没有更早版本时回滚报错", no_earlier)
        try:
            self_improve.rollback(to_version=99)
            bad_target = False
        except ValueError:
            bad_target = True
        expect("回滚到不存在的版本报错", bad_target)
        disabled = self_improve.rollback("none")
        expect("rollback --to none 停用当前版本", disabled["version"] is None and prompt_store.get_active_version() is None)
        expect("停用后提示词回到基础版", prompt_store.compose_system_prompt("utility-skill", "BASE") == "BASE")

        print("9. 失败案例写入评估集")
        cases_path = Path(tmp.name) / "eval_cases.json"
        added = self_improve.record_failure(
            "这个网页讲了什么 https://example.com/a", expect_tool="web_browse",
            note="线上答成天气", cases_path=cases_path,
        )
        expect("新失败案例被追加", added["added"] and added["case"]["expectTool"] == "web_browse")
        expect("评估集包含默认用例", added["total"] == len(prompt_ga.DEFAULT_CASES) + 1)
        duplicate = self_improve.record_failure(
            "这个网页讲了什么 https://example.com/a", expect_tool="web_browse", cases_path=cases_path,
        )
        expect("重复问题不重复追加", not duplicate["added"])
        try:
            self_improve.record_failure("没有预期的问题", cases_path=cases_path)
            no_expect = False
        except ValueError:
            no_expect = True
        expect("没有预期条件时报错", no_expect)
        saved = json.loads(cases_path.read_text(encoding="utf-8"))
        expect("评估集文件已落盘", any(c.get("id") == added["case"]["id"] for c in saved))

        print("10. 一轮闭环（离线 mock）")
        loop_outcome = asyncio.run(self_improve.run_loop(
            judge="mock", pop=4, gen=2, seed=42, allow_mock=True, run_tests=False,
        ))
        expect("闭环返回记录文件", Path(loop_outcome["recordPath"]).is_file())
        expect("闭环记录含门禁结果", "gate" in json.loads(Path(loop_outcome["recordPath"]).read_text(encoding="utf-8")))
        expect("闭环结果包含晋升或驳回结论", isinstance(loop_outcome["promoted"], bool))
        status_text = self_improve.format_status()
        expect("状态输出包含生效版本信息", "当前生效版本" in status_text and "审计记录" in status_text)

        print(f"\n结果: {passed}/{total} 通过")
        return 0 if passed == total else 1
    finally:
        if old_dir is None:
            os.environ.pop("SELF_IMPROVE_DIR", None)
        else:
            os.environ["SELF_IMPROVE_DIR"] = old_dir
        prompt_store._CACHE.update(key=None, active=None)
        tmp.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
