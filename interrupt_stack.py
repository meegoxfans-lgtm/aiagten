"""插话挂起栈 (pending_stack) — 主问题被插话中断后暂存, 答完插话自动续答。

设计 (参照聊天 interrupt + auto-resume 规格):
- 每个会话 (thread) 一个栈, 最多保留最近 MAX_DEPTH 层挂起任务, 防止无限膨胀
- suspend: 插话发生时把主问题 A 压栈 (用户原消息 + 已输出片段)
- pop/peek: 编排器答完插话 B 后弹栈续答; peek 不弹, 用于检查
- detect_cancel_intent: RDM 式零模型识别"算了/别讲了/换个话题"——直接清栈不续答
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

# 护栏 1: 最大栈深度 — 续答 A 时又插话 C, 最多保留最近 2 层
MAX_DEPTH = 2

# 护栏 2: 取消意图关键词 — 命中即视为用户放弃主问题, 清栈不续答
_CANCEL_KEYWORDS: tuple[str, ...] = (
    "算了", "别讲", "别说了", "不用继续", "不用讲了", "不用再",
    "换个话题", "先不聊", "不聊了", "跳过", "没事了", "打住",
    "先放放", "不说了", "停一下这个", "不用管刚才",
)


@dataclass
class PendingTask:
    """一条被挂起的主问题任务"""
    user_message: str          # 主问题 A 原文
    delivered_prefix: str      # 已输出片段 (delivered_prefix, 防重复拼接)
    created_at: float = field(default_factory=time.time)


class InterruptStack:
    """按会话键管理的挂起任务栈 (服务端进程内)"""

    def __init__(self) -> None:
        self._stacks: dict[str, list[PendingTask]] = {}

    def suspend(self, key: str, user_message: str, delivered_prefix: str) -> None:
        """插话发生时压栈。超过 MAX_DEPTH 时丢弃最旧的一层。"""
        if not user_message and not delivered_prefix:
            return
        stack = self._stacks.setdefault(key, [])
        stack.append(PendingTask(
            user_message=user_message,
            delivered_prefix=delivered_prefix,
        ))
        # 只保留最近 MAX_DEPTH 层, 防止续答 A 时又插话 C 导致无限嵌套
        if len(stack) > MAX_DEPTH:
            del stack[: len(stack) - MAX_DEPTH]

    def peek(self, key: str) -> PendingTask | None:
        """查看栈顶任务 (不弹出)"""
        stack = self._stacks.get(key)
        if not stack:
            return None
        return stack[-1]

    def pop(self, key: str) -> PendingTask | None:
        """弹出栈顶任务 (续答一次后出栈, 防重复续答)"""
        stack = self._stacks.get(key)
        if not stack:
            return None
        task = stack.pop()
        if not stack:
            self._stacks.pop(key, None)
        return task

    def clear(self, key: str) -> None:
        """清空栈 (取消意图命中时调用, 不再强行续答)"""
        self._stacks.pop(key, None)

    def is_empty(self, key: str) -> bool:
        return not self._stacks.get(key)


# 服务端单例
interrupt_stack = InterruptStack()


def detect_cancel_intent(text: str) -> bool:
    """RDM 式取消意图识别: 插话本身是"算了，别讲刚才那个了"→ True。

    零模型调用, 关键词 + 否定语境匹配; 普通插话 ("等等，今天几点") 不命中。
    """
    if not text:
        return False
    return any(k in text for k in _CANCEL_KEYWORDS)


def build_resume_prompt(pending_user_msg: str, interruption_msg: str, delivered_prefix: str) -> str:
    """构造续答指令 (防重复拼接 Prompt)。

    告知模型: 插话已答完, 用自然过渡语紧接着已输出内容继续,
    不要重复前面已经说过的部分; 附上已输出片段 delivered_prefix。
    """
    parts = [
        f"用户刚才在听你回答【{pending_user_msg}】时插问了【{interruption_msg}】，"
        "你已经回答了插话。",
        "现在请用自然的过渡语（如“回到刚才的问题…”）紧接着你已输出的内容"
        "继续完成【主问题】的回答，不要重复前面已经说过的部分。",
    ]
    if delivered_prefix:
        parts.append(f"已输出片段：{delivered_prefix}")
    else:
        parts.append("（主问题尚未开始输出，直接完整回答即可）")
    return "\n".join(parts)
