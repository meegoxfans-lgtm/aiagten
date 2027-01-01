"""插话挂起栈 + 自动续答测试。

覆盖:
1. suspend/pop/peek/clear 基本语义
2. 护栏 1: max_depth=2 — 续答 A 时又插话 C, 栈不无限膨胀
3. 护栏 2: 取消意图识别 — "算了/别讲了/换个话题" 命中, 普通插话不命中
4. build_resume_prompt 防重复拼接 Prompt (含 delivered_prefix)
"""

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sys


from interrupt_stack import (


    InterruptStack, MAX_DEPTH,
    detect_cancel_intent, build_resume_prompt,
)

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


print("== 1. 基本语义 ==")

s = InterruptStack()
check("空栈 peek 为 None", s.peek("k") is None)
check("空栈 is_empty", s.is_empty("k"))

s.suspend("k", "主问题 A：讲讲事件驱动架构", "事件驱动的核心思想是")
task = s.peek("k")
check("peek 返回栈顶任务", task is not None and task.user_message.startswith("主问题 A"))
check("peek 不弹出", s.peek("k") is not None)

popped = s.pop("k")
check("pop 返回任务", popped is not None and popped.user_message.startswith("主问题 A"))
check("pop 后栈空", s.is_empty("k"))
check("pop 后再 pop 为 None", s.pop("k") is None)

s.clear("k")
check("clear 幂等", s.is_empty("k"))

print()
print("== 2. 护栏 1: 最大栈深度 ==")

s2 = InterruptStack()
s2.suspend("k", "问题 A", "片段 A")
s2.suspend("k", "问题 B（续答 A 时又插话）", "片段 B")
s2.suspend("k", "问题 C", "片段 C")
stack_len = len(s2._stacks["k"])
check(f"深度上限 {MAX_DEPTH}", stack_len == MAX_DEPTH, f"实际 {stack_len}")
top = s2.peek("k")
check("栈顶是最新的 C", top is not None and top.user_message == "问题 C", repr(top))
second = s2.pop("k")
second = s2.pop("k")
check("最旧的 A 已被丢弃", second is None or second.user_message != "问题 A", repr(second))

print()
print("== 3. 护栏 2: 取消意图识别 ==")

for text in ("算了，别讲刚才那个了", "换个话题吧", "不用继续讲了", "先不聊这个了"):
    check(f"命中取消意图: {text}", detect_cancel_intent(text))

for text in ("等等，今天几点", "帮我查下北京天气", "CBA 比分多少", "补充一下，第二点展开讲讲"):
    check(f"普通插话不误伤: {text}", not detect_cancel_intent(text))

check("空文本不命中", not detect_cancel_intent(""))
check("无关长文不命中", not detect_cancel_intent("请详细解释一下操作系统中的页面置换算法"))

print()
print("== 4. 续答 Prompt (防重复拼接) ==")

prompt = build_resume_prompt(
    "主问题 A：讲讲事件驱动架构",
    "插话 B：今天几点",
    "事件驱动的核心思想是 producers 和 consumers 解耦",
)
check("含主问题", "主问题 A" in prompt)
check("含插话", "插话 B" in prompt or "插问" in prompt, prompt)
check("含已输出片段", "producers 和 consumers 解耦" in prompt)
check("要求自然过渡", "过渡语" in prompt)
check("禁止重复前文", "不要重复" in prompt)

prompt_empty = build_resume_prompt("主问题 A", "插话 B", "")
check("无片段时提示直接完整回答", "直接完整回答" in prompt_empty, prompt_empty)

print()
print(f"结果: {PASS} 通过, {FAIL} 失败")
sys.exit(1 if FAIL else 0)
