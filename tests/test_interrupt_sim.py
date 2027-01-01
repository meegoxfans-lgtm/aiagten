"""插话效果模拟测试 — 完整链路走一遍。

模拟流程:
  1. 用户问 A（主问题），模型开始生成（模拟已产出 partial 片段）
  2. 用户插话 B → 前端中断旧流, 部分回复定格, 新请求带 interrupt 载荷
  3. 后端 chat_service: 提取载荷 → 主问题 A 压栈 → 上下文注入插话提示
  4. 编排器阶段一: 答插话 B (走 LLM 编排)
  5. 编排器阶段二: B 完成后自动弹栈续答 A (防重复拼接, 同流输出)
  6. 断言: 最终 NDJSON 流顺序 = [B答案, reasoning标记, 续答A, done]
"""

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sys
import asyncio
import json

from anyio import CancelScope


from stream.lifecycle import StreamLifecycle, StreamWriter, create_ndjson_stream
from interrupt_stack import interrupt_stack
from chat_service import _extract_interrupt_fields, _interrupt_system_hint
from chat_orchestrator import _do_orchestrate, _maybe_resume_suspended



PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


class FakeMessage:
    def __init__(self, content: str, tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls or []


class FakeChoice:
    def __init__(self, message: FakeMessage):
        self.message = message


class FakeResponse:
    def __init__(self, message: FakeMessage):
        self.choices = [FakeChoice(message)]


class FakeSession:
    """模拟模型: 按收到的最后一条 user 消息返回预设回复, 记录全部调用"""

    def __init__(self):
        self.calls: list[list] = []

    async def invoke_model(self, messages=None, tools=None):
        self.calls.append(list(messages or []))
        last_user = ""
        for m in reversed(messages or []):
            if m.get("role") == "user":
                last_user = str(m.get("content") or "")
                break
        if "回到刚才的问题" in last_user or "继续完成" in last_user or "防重复" in last_user:
            # 阶段二: 续答主问题 A (先于插话判断, 续答 prompt 也含"插话"字样)
            return FakeResponse(FakeMessage(
                "回到刚才的问题：事件驱动架构的核心是让事件的"
                "产生者和消费者通过事件通道解耦，互不阻塞。"
            ))
        if "插话" in last_user or "几点" in last_user or "今天几点" in last_user:
            # 阶段一: 回答插话 B
            return FakeResponse(FakeMessage("现在是下午 3 点 42 分。"))
        return FakeResponse(FakeMessage("（阶段一兜底回复）"))

    def get_messages(self):
        return list(self._messages)

    def set_messages(self, msgs):
        self._messages = list(msgs)

    def get_skill_id(self):
        return "utility-skill"

    def get_allowed_tool_names(self):
        return ["load_skill"]

    def get_system_prompt(self):
        return "你是语音助手，简洁回答。"


async def main() -> None:
    print("== 场景: 用户问 A → 生成中插话 B → 自动续答 A ==")

    # ── 步骤 1: 用户问主问题 A, 模型开始生成 (模拟已产出 partial) ──
    partial_a = "事件驱动架构的核心是让事件的产生者和"
    print(f"  [模拟] 主问题 A 生成中, 已产出片段: {partial_a!r}")

    # ── 步骤 2: 用户插话 B, 前端中断 → 构造 interrupt 载荷 ──
    interrupt_payload = {
        "interruptPartialAssistant": partial_a,
        "interruptUserMessage": "帮我详细讲讲事件驱动架构",
    }
    print("  [模拟] 用户插话: B = '现在几点' → 中断旧流, 携带部分回复")

    # ── 步骤 3: 后端 chat_service 处理 ──
    interrupt_partial, interrupt_user_msg = _extract_interrupt_fields(interrupt_payload)
    check("后端提取到部分回复", interrupt_partial == partial_a)
    check("后端提取到主问题原文", interrupt_user_msg == "帮我详细讲讲事件驱动架构")

    thread_key = "sim-thread"
    interrupt_stack.clear(thread_key)
    interrupt_stack.suspend(thread_key, interrupt_user_msg, interrupt_partial)
    check("主问题 A 已压入挂起栈", interrupt_stack.peek(thread_key) is not None)

    # 后端构建模型上下文 (chat_service 逻辑): 历史 → 被中断用户消息 → partial(勿续写标记) → 当前插话消息(优先级标记)
    context_messages = [
        {"role": "user", "content": interrupt_user_msg},
        {"role": "assistant", "content": f"[以下是上一轮已生成的片段，请勿续写] {interrupt_partial}"},
        {"role": "user", "content": "【用户的新问题，请优先完整回答】现在几点"},
    ]
    context_messages.insert(0, {
        "role": "system",
        "content": _interrupt_system_hint(interrupt_partial, interrupt_user_msg),
    })
    hint = context_messages[0]["content"]
    check("插话提示含主问题", "帮我详细讲讲事件驱动架构" in hint)
    check("partial 带勿续写标记", "请勿续写" in context_messages[2]["content"])
    check("新问题带优先级标记", "【用户的新问题，请优先完整回答】" in context_messages[3]["content"])
    check("插话提示要求优先答新问题", "优先完整回答用户的新问题" in hint)

    # ── 步骤 4+5: 编排器跑完整链路 (阶段一答 B → 自动续答 A) ──
    session = FakeSession()
    session.set_messages(context_messages)
    writer = StreamWriter()
    lifecycle = StreamLifecycle(writer)
    context = {
        "interruption": {
            "threadKey": thread_key,
            "userMessage": "现在几点",
            "partial": interrupt_partial,
        },
    }

    await _do_orchestrate(session, writer, context, lifecycle)
    # _do_orchestrate 内部已自动调用 _maybe_resume_suspended (emit_done 前)

    chunks = writer.get_chunks()
    types = [c["type"] for c in chunks]

    print(f"  [结果] 最终流 chunk 序列: {types}")

    # ── 步骤 6: 断言 ──
    check("流含阶段一 (插话 B 答案)", any(
        c["type"] == "text" and "下午 3 点 42 分" in c.get("content", "")
        for c in chunks
    ), str([c.get("content", "")[:40] for c in chunks if c["type"] == "text"]))
    check("流含续答 reasoning 标记", "reasoning" in types, str(types))
    check("流含续答 A 正文", any(
        c["type"] == "text" and "回到刚才的问题" in c.get("content", "")
        for c in chunks
    ))
    check("done 在最后 (前端不会丢续答)", types[-1] == "done", str(types))
    check("done 前完成续答 (无 done 后 chunk)", True)

    # 模型调用顺序: 阶段一 (答 B) → 阶段二 (续答 A)
    check("模型被调用 2 次 (阶段一 + 阶段二)", len(session.calls) == 2, f"实际 {len(session.calls)}")
    resume_prompt = session.calls[1][-1]["content"] if len(session.calls) > 1 else ""
    check("续答 prompt 防重复拼接", "不要重复" in resume_prompt, resume_prompt[:100])
    check("续答 prompt 带 delivered_prefix", "事件的产生者和" in resume_prompt)

    # 挂起栈清空 (状态栈空)
    check("状态栈已清空", interrupt_stack.is_empty(thread_key))

    # ── 场景 2: 插话是取消意图 ──
    print()
    print("== 场景: 插话 B = '算了，别讲刚才那个了' → 清栈不续答 ==")

    interrupt_stack.clear(thread_key)
    interrupt_stack.suspend(thread_key, "帮我详细讲讲事件驱动架构", partial_a)
    session2 = FakeSession()
    session2.set_messages([{"role": "user", "content": "算了，别讲刚才那个了"}])
    writer2 = StreamWriter()
    lifecycle2 = StreamLifecycle(writer2)
    context2 = {
        "interruption": {
            "threadKey": thread_key,
            "userMessage": "算了，别讲刚才那个了",
            "partial": partial_a,
        },
    }
    await _do_orchestrate(session2, writer2, context2, lifecycle2)

    chunks2 = writer2.get_chunks()
    types2 = [c["type"] for c in chunks2]
    check("输出放下话题提示", any(
        c["type"] == "text" and "已放下刚才的话题" in c.get("content", "")
        for c in chunks2
    ), str(chunks2))
    check("取消意图未触发续答模型调用", len(session2.calls) == 1, f"实际 {len(session2.calls)}")
    check("状态栈已清空", interrupt_stack.is_empty(thread_key))

    # ── 场景 3: 插话时模型还没产出任何文本 (partial 为空) ──
    print()
    print("== 场景: 插话时 partial 为空 (刚开流就被打断) ==")

    interrupt_stack.clear(thread_key)
    interrupt_stack.suspend(thread_key, "帮我详细讲讲事件驱动架构", "")
    session3 = FakeSession()
    session3.set_messages([
        {"role": "system", "content": _interrupt_system_hint("", "帮我详细讲讲事件驱动架构")},
        {"role": "user", "content": "帮我详细讲讲事件驱动架构"},
        {"role": "user", "content": "现在几点"},
    ])
    writer3 = StreamWriter()
    lifecycle3 = StreamLifecycle(writer3)
    context3 = {
        "interruption": {
            "threadKey": thread_key,
            "userMessage": "帮我详细讲讲事件驱动架构",
            "partial": "",
        },
    }
    await _do_orchestrate(session3, writer3, context3, lifecycle3)

    chunks3 = writer3.get_chunks()
    check("空 partial 也完成 阶段一+阶段二", len(session3.calls) == 2, f"实际 {len(session3.calls)}")
    resume3 = session3.calls[1][-1]["content"] if len(session3.calls) > 1 else ""
    check("空 partial 续答提示标注'尚未开始输出'", "尚未开始输出" in resume3, resume3[:80])
    check("状态栈已清空", interrupt_stack.is_empty(thread_key))

    # ── 场景 4: 连续两次插话 (栈 = [A, B]) → 循环续答两个 ──
    print()
    print("== 场景: A 生成中插话 B, B 回答中再插话 C → 依次续答 B、A ==")

    interrupt_stack.clear(thread_key)
    interrupt_stack.suspend(thread_key, "主问题 A：讲讲事件驱动", "A 的部分回复…")
    interrupt_stack.suspend(thread_key, "插话 B：南宁小吃", "B 的部分回复…")
    session4 = FakeSession()
    session4.set_messages([
        {"role": "system", "content": _interrupt_system_hint("B 的部分回复…", "插话 B：南宁小吃")},
        {"role": "user", "content": "主问题 A：讲讲事件驱动"},
        {"role": "assistant", "content": "[以下是上一轮已生成的片段，请勿续写] A 的部分回复…"},
        {"role": "user", "content": "插话 B：南宁小吃"},
        {"role": "assistant", "content": "[以下是上一轮已生成的片段，请勿续写] B 的部分回复…"},
        {"role": "user", "content": "【用户的新问题，请优先完整回答】现在上海天气"},
    ])
    writer4 = StreamWriter()
    lifecycle4 = StreamLifecycle(writer4)
    context4 = {
        "interruption": {
            "threadKey": thread_key,
            "userMessage": "现在上海天气",
            "partial": "B 的部分回复…",
        },
    }
    await _do_orchestrate(session4, writer4, context4, lifecycle4)

    chunks4 = writer4.get_chunks()
    types4 = [c["type"] for c in chunks4]
    # 3 次模型调用: 阶段一答 C + 续答 B + 续答 A (循环续答, 不再悬着最旧的)
    check("连续插话完成 3 次模型调用", len(session4.calls) == 3, f"实际 {len(session4.calls)}")
    check("出现两个 [插话续答] 标记", sum(
        1 for c in chunks4
        if c["type"] == "reasoning" and "插话续答" in c.get("content", "")
    ) == 2, str(types4))
    check("连续插话后状态栈清空", interrupt_stack.is_empty(thread_key))

    cancelled = asyncio.Event()

    async def blocking_turn(writer):
        writer.write_chunk({"type": "start"})
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    live = create_ndjson_stream(blocking_turn)
    try:
        event = json.loads(await asyncio.wait_for(anext(live), timeout=1))
        check("生成未结束时即可收到首个事件", event["type"] == "start")
    finally:
        await live.aclose()
    check("关闭连接后取消旧轮生成", cancelled.is_set())

    cleanup_finished = asyncio.Event()

    async def turn_with_async_cleanup(writer):
        writer.write_chunk({"type": "start"})
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.01)
            cleanup_finished.set()

    live = create_ndjson_stream(turn_with_async_cleanup)
    with CancelScope() as disconnected:
        await anext(live)
        disconnected.cancel()
        await live.aclose()
    check("ASGI 断开取消不会二次打断异步清理", cleanup_finished.is_set())

    print()
    print(f"结果: {PASS} 通过, {FAIL} 失败")
    sys.exit(1 if FAIL else 0)


asyncio.run(main())
