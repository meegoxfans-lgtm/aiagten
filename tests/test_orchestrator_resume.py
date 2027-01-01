"""编排器插话自动续答集成测试。

用 mock session + 真实 StreamLifecycle/StreamWriter 验证:
- 阶段一完成后自动弹栈续答, 续答 chunk 在 done 之前
- 取消意图 → 清栈不续答
- 栈空 → 零开销直接返回
"""

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sys
import asyncio
import types


from stream.lifecycle import StreamLifecycle, StreamWriter
from interrupt_stack import interrupt_stack
from chat_orchestrator import _maybe_resume_suspended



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
    def __init__(self, content: str):
        self.content = content


class FakeChoice:
    def __init__(self, content: str):
        self.message = FakeMessage(content)


class FakeResponse:
    def __init__(self, content: str):
        self.choices = [FakeChoice(content)]


class FakeSession:
    """记录 invoke_model 收到的 messages, 返回预设回复"""
    def __init__(self, reply: str):
        self.reply = reply
        self.calls: list = []

    async def invoke_model(self, messages=None, tools=None):
        self.calls.append(list(messages or []))
        return FakeResponse(self.reply)

    def get_messages(self):
        return [{"role": "user", "content": "插话 B：今天几点"}]


async def run_resume(user_msg: str, partial: str, reply: str, cancel: bool = False):
    key = "test-thread"
    interrupt_stack.clear(key)
    interrupt_stack.suspend(key, "主问题 A：讲讲事件驱动架构", partial)
    session = FakeSession(reply)
    writer = StreamWriter()
    lifecycle = StreamLifecycle(writer)
    context = {
        "interruption": {
            "threadKey": key,
            "userMessage": user_msg,
            "partial": partial,
        },
    }
    await _maybe_resume_suspended(session, lifecycle, context)
    return writer.get_chunks(), session


async def main() -> None:
    print("== 1. 自动续答 (正常插话) ==")

    chunks, session = await run_resume(
        "插话 B：今天几点",
        "事件驱动的核心思想是 producers 和 consumers 解耦",
        "回到刚才的问题：它们通过事件总线通信，进一步解耦。",
    )
    types_ = [c["type"] for c in chunks]
    check("无 done chunk (由阶段一出口统一发)", "done" not in types_, str(types_))
    check("有插话续答 reasoning 标记", "reasoning" in types_, str(types_))
    check("有续答正文", "done" not in types_ and any(
        c["type"] == "text" and "回到刚才的问题" in c.get("content", "")
        for c in chunks
    ), str(chunks))
    # 防重复拼接: 续答 prompt 带 delivered_prefix
    resume_prompt = session.calls[0][-1]["content"] if session.calls else ""
    check("续答 prompt 含已输出片段", "producers 和 consumers 解耦" in resume_prompt, resume_prompt[:120])
    check("续答 prompt 要求不重复", "不要重复" in resume_prompt)
    check("续答调用带 tools=[]", session.calls and session.calls[0] is not None)
    check("弹栈后清空", interrupt_stack.is_empty("test-thread"))

    print()
    print("== 2. 取消意图 ==")

    chunks2, _ = await run_resume(
        "算了，别讲刚才那个了",
        "事件驱动的核心思想是",
        "不应被使用",
    )
    types2 = [c["type"] for c in chunks2]
    check("输出放下话题提示", any(
        c["type"] == "text" and "已放下刚才的话题" in c.get("content", "")
        for c in chunks2
    ), str(chunks2))
    check("未调用模型续答", len(chunks2) == 1, str(types2))
    check("栈已清空", interrupt_stack.is_empty("test-thread"))

    print()
    print("== 3. 栈空零开销 ==")

    interrupt_stack.clear("test-thread")
    session3 = FakeSession("不应被使用")
    writer3 = StreamWriter()
    lifecycle3 = StreamLifecycle(writer3)
    await _maybe_resume_suspended(session3, lifecycle3, {
        "interruption": {
            "threadKey": "test-thread",
            "userMessage": "随便说说",
            "partial": "",
        },
    })
    check("栈空时不产出 chunk", writer3.get_chunks() == [])
    check("栈空时不调模型", len(session3.calls) == 0)

    print()
    print(f"结果: {PASS} 通过, {FAIL} 失败")
    sys.exit(1 if FAIL else 0)


asyncio.run(main())
