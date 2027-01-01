"""Phase 2 事件驱动 PA 框架离线测试（对话式定制、急事插队、四路由）。"""

from __future__ import annotations

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import asyncio
import json
import os
import sys
import tempfile
import time
from contextlib import closing
from unittest.mock import patch



_TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ["HARNESS_DB_PATH"] = os.path.join(_TMP.name, "harness.sqlite3")
os.environ["TASK_DB_PATH"] = os.path.join(_TMP.name, "tasks.sqlite3")
os.environ["HARNESS_USE_LLM"] = "0"

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import harness  # noqa: E402
import tools  # noqa: E402  触发工具注册
from tools import harness_control  # noqa: E402


def run(coro):
    return asyncio.run(coro)


def clear() -> None:
    with harness._connect() as conn:
        for table in (
            "harness_notifications", "harness_proactive_outputs", "harness_decisions",
            "harness_candidates", "harness_digest_pool", "harness_signals",
            "followup_items", "harness_runs", "harness_events", "harness_rules",
            "harness_guidelines", "harness_learning_runs", "memory_entries",
        ):
            conn.execute(f"DELETE FROM {table}")


def count(conn, table: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def main() -> int:
    passed = total = 0

    def expect(name: str, condition: bool, detail: str = "") -> None:
        nonlocal passed, total
        total += 1
        print(f"  [{'PASS' if condition else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))
        if condition:
            passed += 1

    clear()

    print("1. 规则解析与反馈动作覆盖五路由")
    cases = [
        ("以后群聊里提到广告就忽略我", "ignore"),
        ("这类通知先攒着晚点汇总", "digest"),
        ("邮件里提到发票时立即提醒我", "tell_now"),
        ("提到截止日期时安排跟进", "follow_up"),
        ("谢谢和收到这类消息保持安静", "silent"),
    ]
    for instruction, expected in cases:
        parsed = harness.parse_rule_instruction(instruction)
        expect(f"解析 {expected}", parsed["action"] == expected, str(parsed["action"]))
    parsed_ignore = harness.parse_rule_instruction("以后群聊里提到广告就忽略我")
    expect("忽略规则能抽取关键词", "广告" in parsed_ignore["keywords"], str(parsed_ignore["keywords"]))
    expect("反馈忽略 → ignore", harness._direct_feedback_rule("以后这类广告直接忽略")[1] == "ignore")
    expect("反馈汇总 → digest", harness._direct_feedback_rule("以后这类通知攒着汇总")[1] == "digest")

    print("2. Chat 工具 harness_rule：解析预览 + 写入后即时生效")
    with harness._connect() as conn:
        before = count(conn, "harness_rules")
    dry = run(harness_control.harness_rule({"instruction": "以后群聊里提到广告别提醒我", "dry_run": True}, {}))
    expect("dry_run 返回待确认草稿", dry.get("needsReview") is True and dry.get("action") == "silent", str(dry))
    with harness._connect() as conn:
        expect("dry_run 不落库", count(conn, "harness_rules") == before)
    created = run(harness_control.harness_rule({"instruction": "以后群聊里提到广告别提醒我"}, {}))
    expect("规则写入成功并标明即时生效", created.get("ok") and created.get("effective") == "immediate" and "广告" in created.get("keywords", []), str(created))
    with harness._connect() as conn:
        expect("规则落库并已确认", count(conn, "harness_rules") == before + 1)
        decision = harness._decide_event(conn, {"source": "群聊", "content": "紧急广告推销", "priority": 2})
        expect("动态规则优先于紧急词启发式", decision["action"] == "silent", str(decision))
    bad = run(harness_control.harness_rule({"instruction": "以后提到广告", "action": "unknown"}, {}))
    expect("非法动作返回错误", "error" in bad)
    expect("create_rule_record 拒绝未知动作", _raises(lambda: harness.create_rule_record("x", "bogus", ["x"])))

    print("3. Chat 工具 harness_focus：写入用户指南并即时生效")
    focused = run(harness_control.harness_focus({"topic": "项目 Alpha"}, {}))
    expect("重点关注写入指南", focused.get("ok") and focused.get("version", 0) > 0 and focused.get("effective") == "immediate", str(focused))
    with harness._connect() as conn:
        decision = harness._decide_event(conn, {"source": "mail", "content": "项目 Alpha 周报已更新", "priority": 2})
        expect("重点内容触发立即提醒", decision["action"] == "tell_now" and "指南" in decision["reason"], str(decision))
        version = harness._latest_guideline(conn)[0]
    run(harness_control.harness_focus({"topic": "项目 Alpha"}, {}))
    with harness._connect() as conn:
        specific = harness._latest_guideline(conn)[1]
        expect("重复设置重点关注不产生重复规则", specific.count("项目 Alpha → remind directly") == 1, str(specific))
        expect("指南版本递增", harness._latest_guideline(conn)[0] > version)

    print("4. 急事插队：urgent 标记与锁忙唤醒")
    clear()
    normal = run(harness.add_event(harness.EventInput(source="mail", content="普通通知：周报已发布", priority=2)))
    urgent = run(harness.add_event(harness.EventInput(source="pa_device", content="紧急：服务器故障", priority=2)))
    expect("紧急事件被标记 urgent", urgent["urgent"] is True and normal["urgent"] is False, f"urgent={urgent['urgent']}, normal={normal['urgent']}")
    outcome = run(harness._process_events_unlocked())
    expect("紧急事件越过等待窗口优先处理", outcome["processed"] and outcome["eventCount"] == 1 and outcome["decisions"][0]["eventId"] == urgent["eventId"], str(outcome)[:200])
    with harness._connect() as conn:
        expect("普通事件仍留在队列", conn.execute("SELECT status FROM harness_events WHERE id=?", (normal["eventId"],)).fetchone()[0] == "queued")
    clear()
    urgent2 = run(harness.add_event(harness.EventInput(source="pa_device", content="紧急：机房断电", priority=3)))
    lock = asyncio.Lock()
    harness._event_processing_lock = lock
    harness._urgent_wakeup = asyncio.Event()
    await_lock = lock.acquire()
    run(await_lock)
    busy = run(harness.process_events(event_ids=[urgent2["eventId"]]))
    expect("锁忙时不丢弃紧急事件并唤醒 worker", busy["reason"] == "processing_in_progress" and busy["queuedUrgent"] is True and harness._urgent_wakeup.is_set(), str(busy))
    lock.release()
    after = run(harness._process_events_unlocked())
    expect("释放锁后紧急事件立即处理", after["processed"] and after["decisions"][0]["eventId"] == urgent2["eventId"], str(after)[:200])

    print("5. 忽略路由：直接丢弃，不落决策/候选项/事项")
    clear()
    harness.create_rule_record("忽略广告推送", "ignore", ["广告推送"])
    ignored = run(harness.add_event(harness.EventInput(source="群聊", content="广告推送：限时折扣", priority=2)))
    outcome = run(harness.process_events(force=True))
    expect("决策为 ignore", outcome["decisions"][0]["action"] == "ignore", str(outcome["decisions"]))
    with harness._connect() as conn:
        expect("事件状态标为 ignored", conn.execute("SELECT status FROM harness_events WHERE id=?", (ignored["eventId"],)).fetchone()[0] == "ignored")
        expect("不写决策表", count(conn, "harness_decisions") == 0)
        expect("不写候选项", count(conn, "harness_candidates") == 0)
        expect("不写跟进事项", count(conn, "followup_items") == 0)
        expect("不写主动输出", count(conn, "harness_proactive_outputs") == 0)

    print("6. 晚点汇总：进入汇总池并按数量/时间阈值简报")
    clear()
    orig_min, orig_window = harness.DIGEST_MIN_ITEMS, harness.DIGEST_WINDOW_SECONDS
    harness.DIGEST_MIN_ITEMS, harness.DIGEST_WINDOW_SECONDS = 2, 3600.0
    try:
        run(harness.add_event(harness.EventInput(source="mail", content="系统周报：本周构建通过", priority=2)))
        run(harness.add_event(harness.EventInput(source="mail", content="公告：本周构建产物已归档", priority=2)))
        outcome = run(harness.process_events(force=True))
        expect("非紧急信息路由到 digest", all(d["action"] == "digest" for d in outcome["decisions"]), str(outcome["decisions"]))
        expect("达到数量阈值后自动简报", outcome.get("digest", {}).get("flushed") is True, str(outcome.get("digest"))[:200])
        with harness._connect() as conn:
            expect("生成一条汇总输出", count(conn, "harness_proactive_outputs") == 1)
            expect("汇总池待发条目已清空", conn.execute("SELECT COUNT(*) FROM harness_digest_pool WHERE flushed_at IS NULL").fetchone()[0] == 0)
            expect("未生成跟进事项（与 follow_up 分开）", count(conn, "followup_items") == 0)
        harness.DIGEST_MIN_ITEMS = 10
        harness.DIGEST_WINDOW_SECONDS = 60.0
        with harness._connect() as conn:
            conn.execute("INSERT INTO harness_digest_pool(id,event_id,source,content,priority,created_at) VALUES(?,?,?,?,?,?)",
                         ("old-item", None, "mail", "过期汇总条目", 2, time.time() - 120))
        expired = run(harness.flush_digest())
        expect("超过时间阈值自动简报", expired.get("flushed") is True and expired.get("count") == 1, str(expired)[:200])
    finally:
        harness.DIGEST_MIN_ITEMS, harness.DIGEST_WINDOW_SECONDS = orig_min, orig_window

    print("7. follow_up 与 digest 分离")
    clear()
    run(harness.add_event(harness.EventInput(source="mail", content="请在明天截止前提交报销单", priority=2)))
    outcome = run(harness.process_events(force=True))
    expect("截止类事件仍走 follow_up", outcome["decisions"][0]["action"] == "follow_up", str(outcome["decisions"]))
    with harness._connect() as conn:
        expect("创建跟进事项", count(conn, "followup_items") == 1)
        expect("不进入汇总池", count(conn, "harness_digest_pool") == 0)

    print("8. 工具注册与技能可见性")
    expect("harness_rule 已注册", tools.tool_registry.has("harness_rule"))
    expect("harness_focus 已注册", tools.tool_registry.has("harness_focus"))
    utility = tools.skill_registry.get("utility-skill")
    expect("utility-skill 暴露对话式定制工具", bool(utility and "harness_rule" in utility.tool_names and "harness_focus" in utility.tool_names))
    from chat_session import create_chat_session
    session = create_chat_session("utility-skill", [{"role": "user", "content": "以后群聊提到广告别提醒我"}])
    specs = {spec["function"]["name"] for spec in session.get_tool_specs()}
    expect("Chat 模型工具清单包含新工具", {"harness_rule", "harness_focus"} <= specs)
    clear()
    executed = run(tools.tool_registry.execute("harness_rule", {"instruction": "以后这类通知先攒着汇总"}, {}))
    expect("注册表 execute 链路可写入 digest 规则", '"action": "digest"' in executed, executed[:160])

    clear()
    print("9. 普通模型等待期间：高频信号、紧急提醒与 Chat 工具并行")
    run(check_concurrent_ingress(expect))
    clear()
    print("10. 模型额度、超时与过滤")
    run(check_model_fallback(expect))
    clear()
    run(check_atomic_ingress(expect))
    clear()
    run(check_chat_priority(expect))

    print(f"\n结果: {passed}/{total} 通过")
    return 0 if passed == total else 1


async def check_concurrent_ingress(expect) -> None:
    started, release, stream_alert = asyncio.Event(), asyncio.Event(), asyncio.Event()
    harness._event_processing_lock = None
    blocked_id = "phase2-blocked"
    alerted = []
    original_publish = harness._publish_stream

    async def stalled_model(rows):
        started.set()
        await release.wait()
        return "normal summary", 1, "llm:test"

    async def observe_publish(kind, data):
        await original_publish(kind, data)
        if kind == "tell_now":
            alerted.append(data["event_id"])
            stream_alert.set()

    async def flood():
        for index in range(60):
            await harness.add_signal(harness.SignalInput(source="mail", modality="text", event_type="report",
                                                         content=f"普通事件流片段 {index}"))

    def event_state(event_id):
        with closing(harness._connect()) as conn:
            row = conn.execute("SELECT status FROM harness_events WHERE id=?", (event_id,)).fetchone()
            return row["status"] if row else None

    with (patch.object(harness, "_use_summary_model", return_value=True),
          patch.object(harness, "_summarize", stalled_model),
          patch.object(harness, "SUMMARY_TIMEOUT_SECONDS", 30),
          patch.object(harness, "_publish_stream", observe_publish)):
        await harness.add_event(harness.EventInput(source="mail", content="需要普通模型归纳", event_id=blocked_id))
        # Age just the first event, keeping subsequently arriving normal signals in the batch window.
        with closing(harness._connect()) as conn, conn:
            conn.execute("UPDATE harness_events SET created_at=? WHERE id=?", (time.time() - harness.BATCH_WINDOW_SECONDS - 1, blocked_id))
        await harness.start_worker()
        producer = None
        try:
            await asyncio.wait_for(started.wait(), 3)
            producer = asyncio.create_task(flood())
            result = await asyncio.wait_for(tools.tool_registry.execute("harness_rule", {
                "instruction": "过滤流量测试广告", "action": "ignore", "keywords": ["流量测试广告"],
            }, {}), 3)
            expect("模型仍未完成时，Chat 工具可以确认规则", '"effective": "immediate"' in result and not release.is_set())
            ads = await harness.add_signal(harness.SignalInput(source="mail", modality="text", priority=3,
                                                               content="流量测试广告"))
            start = time.perf_counter()
            alert = await harness.add_signal(harness.SignalInput(source="camera", modality="image", priority=3,
                                  event_type="frame_summary", content="紧急：仓库门口有人等待", occurred_at=0))
            await asyncio.wait_for(stream_alert.wait(), 3)
            elapsed_ms = (time.perf_counter() - start) * 1000
            await asyncio.wait_for(producer, 5)
            expect("60 条普通信号并发流入时，紧急提醒先于普通模型完成", alerted == [alert["eventId"]]
                   and event_state(blocked_id) == "processing", f"入队至 SSE 发布 {elapsed_ms:.1f} ms（离线）")
            expect("新规则立即过滤后续紧急广告", event_state(ads["eventId"]) == "ignored")
            with closing(harness._connect()) as conn:
                stored = conn.execute("SELECT modality,occurred_at FROM harness_signals WHERE event_id=?", (alert["eventId"],)).fetchone()
                expect("紧急事件与模态元数据均已持久化", alert["signalStored"] and tuple(stored) == ("image", 0))
                expect("60 条普通信号均已入队", conn.execute("SELECT COUNT(*) FROM harness_events WHERE status='queued'").fetchone()[0] == 60)
        finally:
            if producer and not producer.done():
                producer.cancel()
                await asyncio.gather(producer, return_exceptions=True)
            await harness.stop_worker()
        expect("关闭时取消在途模型并把普通批次放回队列", event_state(blocked_id) == "queued")


async def check_model_fallback(expect) -> None:
    model_inputs = []

    async def timeout(rows):
        model_inputs.extend(rows)
        await asyncio.Event().wait()

    await harness_control.harness_rule({"instruction": "过滤广告流量", "action": "ignore", "keywords": ["广告流量"]}, {})
    normal = await harness.add_signal(harness.SignalInput(source="mail", modality="text", event_type="report", content="项目测试周报"))
    await harness.add_signal(harness.SignalInput(source="mail", modality="text", content="广告流量"))
    with (patch.object(harness, "_use_summary_model", return_value=True),
          patch.object(harness, "_summarize", timeout), patch.object(harness, "DAILY_CALL_BUDGET", 1),
          patch.object(harness, "SUMMARY_TIMEOUT_SECONDS", 0.03)):
        initial = await harness.process_events(force=True)
        expect("模型超时后转本地，仍完成事件处理", initial["processed"] and initial["mode"] == "local:model_timeout" and initial["modelCalls"] == 1)
        expect("模型只收到未过滤的增量事件及结构化元数据", len(model_inputs) == 1 and model_inputs[0]["id"] == normal["eventId"]
               and model_inputs[0]["event_type"] == "report" and model_inputs[0]["modality"] == "text")
        await harness.add_event(harness.EventInput(source="mail", content="请在下周截止前提交测试记录"))
        fallback = await harness.process_events(force=True)
        expect("额度耗尽仍完成跟进路由，不二次调用模型", fallback["mode"] == "local:budget" and fallback["modelCalls"] == 0
               and fallback["decisions"][0]["action"] == "follow_up" and len(model_inputs) == 1)


async def check_atomic_ingress(expect) -> None:
    signal = harness.SignalInput(source="mail", modality="text", event_id="bad-metadata", content="信号存储失败回滚")
    with patch.object(harness.json, "dumps", side_effect=ValueError("metadata failed")):
        try:
            await harness.add_signal(signal)
        except ValueError:
            pass
        else:
            expect("元数据写入失败应显式报错", False)
    with closing(harness._connect()) as conn:
        expect("元数据失败时事件也不入队", count(conn, "harness_events") == 0 and count(conn, "harness_signals") == 0)
    accepted = []
    for session in ("a", "b", "a"):
        accepted.append((await harness.add_signal(harness.SignalInput(source="mail", modality="text",
                                                                     content="相同信号", session_id=session)))["accepted"])
    expect("去重仅在同来源同会话生效", accepted == [True, True, False])


async def check_chat_priority(expect) -> None:
    calls = []

    async def model(rows):
        calls.extend(rows)
        return "summary", 1, "llm:test"

    with (patch.object(harness, "_use_summary_model", return_value=True),
          patch.object(harness, "_summarize", model)):
        with harness.foreground_chat(), harness.foreground_chat():
            await harness.add_event(harness.EventInput(source="mail", content="并发时的普通测试周报"))
            busy = await harness.process_events(force=True)
        await harness.add_event(harness.EventInput(source="mail", content="空闲后的普通测试周报"))
        idle = await harness.process_events(force=True)
        expect("Chat 活跃时普通摘要让行，结束后恢复模型处理", busy["mode"] == "local:chat_busy"
               and busy["modelCalls"] == 0 and idle["modelCalls"] == 1 and len(calls) == 1)
    try:
        with harness.foreground_chat():
            raise RuntimeError("test cleanup")
    except RuntimeError:
        pass
    expect("Chat 异常退出不遗留活跃标记", harness._foreground_chats == 0)
    sample = json.loads(harness._summary_input([{"source": "mail", "id": str(i), "priority": i,
                                                "content": "x" * 500} for i in range(10)]))
    expect("模型输入按优先级采样并截断，明示原始事件数", sample["total_events"] == 10
           and [e["event_id"] for e in sample["sampled_events"]] == ["9", "8", "7", "6"]
           and all(len(e["content"]) == harness.SUMMARY_EVENT_CHARS for e in sample["sampled_events"]))


def _raises(fn) -> bool:
    try:
        fn()
    except ValueError:
        return True
    return False


if __name__ == "__main__":
    sys.exit(main())
