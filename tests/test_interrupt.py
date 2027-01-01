"""插话功能测试：中断生成后部分回复作为上下文继续对话。

覆盖:
1. _extract_interrupt_fields 载荷解析 (正常/缺失/空串/非字符串)
2. ThreadState 插话写入: 用户原消息 + 部分回复按序进入记忆与模型上下文
3. 无插话载荷时上下文不受影响 (回归保护)
"""

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sys


from chat_service import _extract_interrupt_fields, _interrupt_system_hint
from thread_state import ThreadState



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


print("== 1. 插话载荷解析 ==")

partial, user_msg = _extract_interrupt_fields({
    "interruptPartialAssistant": "北京今天晴，气温 25 度，",
    "interruptUserMessage": "北京天气怎么样",
})
check("正常载荷: 部分回复", partial == "北京今天晴，气温 25 度，", repr(partial))
check("正常载荷: 用户原消息", user_msg == "北京天气怎么样", repr(user_msg))

partial, user_msg = _extract_interrupt_fields({"messages": []})
check("无载荷: 部分回复为空", partial == "", repr(partial))
check("无载荷: 用户原消息为空", user_msg == "", repr(user_msg))

partial, user_msg = _extract_interrupt_fields({
    "interruptPartialAssistant": "   ",
    "interruptUserMessage": 123,
})
check("空白部分回复被 strip 为空", partial == "", repr(partial))
check("非字符串用户消息被忽略", user_msg == "", repr(user_msg))

# 部分回复为空但用户原消息在 — 插话时模型仍要知道上一轮问题
partial, user_msg = _extract_interrupt_fields({
    "interruptPartialAssistant": "",
    "interruptUserMessage": "北京天气怎么样",
})
check("部分回复为空时用户原消息仍保留", user_msg == "北京天气怎么样", repr(user_msg))
check("部分回复为空时 partial 为空串", partial == "", repr(partial))

print()
print("== 2. ThreadState 插话写入与上下文构建 ==")

state = ThreadState(thread_id="t-interrupt")
state.append("user", "早期历史问题")
state.append("assistant", "早期历史回答")

# 模拟插话回合：被中断的用户原消息 + 部分回复写入记忆
state.append("user", "北京天气怎么样")
state.append("assistant", "北京今天晴，气温 25 度，")

context = state.build_model_context()
roles = [m["role"] for m in context]
texts = [m["content"] for m in context]

check("上下文包含全部 4 条消息", len(context) == 4, f"实际 {len(context)}")
check("顺序: user 原消息在前", roles[0] == "user" and texts[0] == "早期历史问题", str(roles))
check("顺序: 插话用户原消息在部分回复之前",
      roles[2] == "user" and texts[2] == "北京天气怎么样", str(roles))
check("顺序: 部分回复在最后",
      roles[3] == "assistant" and texts[3] == "北京今天晴，气温 25 度，", str(roles))

# 去重保护：重复写入相同消息不膨胀
before = len(state.messages)
state.append("assistant", "北京今天晴，气温 25 度，")
check("去重: 相同部分回复不重复写入", len(state.messages) == before, f"{before} -> {len(state.messages)}")

print()
print("== 3. 无插话时回归保护 ==")

state2 = ThreadState(thread_id="t-normal")
state2.append("user", "你好")
state2.append("assistant", "你好！有什么可以帮你？")
ctx2 = state2.build_model_context()
check("普通回合上下文不受影响", len(ctx2) == 2 and ctx2[1]["content"] == "你好！有什么可以帮你？", str(ctx2))

print()
print("== 4. 插话 system 提示 ==")

hint = _interrupt_system_hint("北京今天晴，", "北京天气怎么样")
check("提示包含上一轮问题", "北京天气怎么样" in hint, hint)
check("提示不再内嵌部分回复(由标记消息承载)", "北京今天晴，" not in hint, hint)
check("提示要求优先答新问题", "优先完整回答用户的新问题" in hint, hint)

hint_empty = _interrupt_system_hint("", "北京天气怎么样")
check("部分回复为空时提示仍含上一轮问题", "北京天气怎么样" in hint_empty and "已回答到" not in hint_empty, hint_empty)

hint_user_empty = _interrupt_system_hint("北京今天晴，", "")
check("无上一轮问题时提示不含问题标记", "上一轮问题：" not in hint_user_empty, hint_user_empty)

print()
print(f"结果: {PASS} 通过, {FAIL} 失败")
sys.exit(1 if FAIL else 0)
