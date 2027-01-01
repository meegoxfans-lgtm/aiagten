"""聊天服务"""

import json
import re
from contextlib import aclosing
from typing import Any, AsyncIterator

from chat_session import create_chat_session
from chat_orchestrator import orchestrate_chat
from interrupt_stack import interrupt_stack
from deepseek import reset_usage, get_usage
from stream import StreamWriter, create_ndjson_stream
from thread_state import (
    thread_store,
    session_store,
    compact_thread,
    TextCollectingWriter,
)


_URL_PATTERN = re.compile(r"(https?://|www\.|github\.com/)", re.IGNORECASE)
_FILE_PATTERN = re.compile(r"[\w\-.]+\.(?:md|txt|pdf|docx?|xlsx?|pptx?|json|ya?ml|csv|log|py|tsx?|js)\b", re.IGNORECASE)


def _needs_reader(user_message: str) -> bool:
    """消息是否明显需要网页浏览或文件读取能力。"""
    if _URL_PATTERN.search(user_message):
        return True
    # 本地文件名（排除 docs:// 这类应用内伪 URI）
    if "://" not in user_message and _FILE_PATTERN.search(user_message):
        return True
    lower = user_message.lower()
    return any(k in lower for k in ("链接", "网址", "网页", "网站", "浏览", "讲什么", "仓库", "readme", "repo", "url"))


def _interrupt_system_hint(interrupt_partial: str, interrupt_user_msg: str) -> str:
    """构造插话 system 提示：阶段一优先答新问题，主问题由挂起栈自动续答。

    旧文案写的是「先补完上一轮再答新问题」——与挂起栈机制（阶段一答插话、
    阶段二自动弹栈续答主问题）相反，会导致模型先去补 A、插话 B 被挤到最后
    甚至不答。改为明确要求：优先答新问题，不要补答上一轮（稍后自动续答）。
    """
    hint = "[插话提示] 用户中断了上一轮回复"
    if interrupt_user_msg:
        hint += f"。上一轮问题：{interrupt_user_msg}"
    hint += "。请优先完整回答用户的新问题（消息开头已标注【用户的新问题】）；"
    hint += "不要接着补答上一轮（系统稍后会自动续答），答完新问题即可结束本轮。"
    return hint


def _extract_interrupt_fields(request_body: dict[str, Any]) -> tuple[str, str]:
    """提取插话载荷：被中断轮次的用户原消息 + 已生成的部分回复。"""
    partial = ""
    user_msg = ""
    if isinstance(request_body.get("interruptPartialAssistant"), str):
        partial = request_body["interruptPartialAssistant"].strip()
    if isinstance(request_body.get("interruptUserMessage"), str):
        user_msg = request_body["interruptUserMessage"].strip()
    return partial, user_msg


def resolve_skill(explicit_skill: str | None, user_message: str) -> str:
    """根据用户消息自动检测技能。

    explicit_skill 支持 utility-skill / reader-skill / auto（或空）；
    auto 时完全按消息内容判断。即使显式指定 utility-skill，消息里明显包含
    链接或文件时仍自动升级为 reader-skill，避免只能用天气/定位等工具答非所问。
    """
    explicit = (explicit_skill or "").strip().lower()
    if explicit not in ("utility-skill", "reader-skill", "feishu-chat"):
        explicit = ""  # "auto"、空值或未知技能都按自动识别处理
    if explicit in ("reader-skill", "feishu-chat"):
        return explicit

    utility_keywords = ["计算", "时间", "日期", "换算", "convert", "datetime",
                        "calculator", "math", "unit", "天气", "weather", "city"]
    reader_keywords = ["文件", "读取", "目录", "read", "file", "directory", "location"]
    web_keywords = ["比分", "比赛成绩", "赛果", "赛程", "新闻", "最新", "搜索",
                    "search", "score", "news", "直播", "实时"]

    lower_msg = user_message.lower()
    utility_matches = sum(1 for k in utility_keywords if k in lower_msg)
    reader_matches = sum(1 for k in reader_keywords if k in lower_msg)
    needs_reader = _needs_reader(user_message)
    needs_web = any(k in lower_msg for k in web_keywords)

    if explicit:
        if needs_reader or needs_web:
            return "reader-skill"
        return explicit

    if needs_reader or needs_web or reader_matches > utility_matches or reader_matches > 0:
        return "reader-skill"
    return "utility-skill"


class ChatService:
    """聊天服务"""

    async def stream_chat(
        self,
        request_body: dict[str, Any],
        client_ip: str = "127.0.0.1",
    ) -> AsyncIterator[str]:
        """
        处理聊天请求，返回 NDJSON 流。

        集成多会话短期记忆 (v0.4.4):
        - 会话归属: createConversation (新建) 或 conversationId (已有)，互斥
        - 上下文隔离: 模型上下文只来自当前选中会话的 ThreadState
        - 写入隔离: 最终回复写入流开始时捕获的会话 (不随 UI 切换变动)
        - 流级错误不写入记忆 (安全降级)
        - 超 8 条触发 compaction
        """
        # 重置本回合 token 用量累计（异步上下文隔离，多会话串线安全）
        reset_usage()

        messages = request_body.get("messages", [])
        skill = request_body.get("skill")
        client_ip_req = request_body.get("clientIP") or client_ip

        # ── 多会话参数 ──
        session_id = request_body.get("sessionId", "")
        conversation_id = request_body.get("conversationId", "")
        create_conversation = request_body.get("createConversation", False)

        if not isinstance(messages, list):
            raise ValueError("messages 必须是数组")

        # 提取当前用户消息和结构化请求
        user_message = ""
        structured = None
        current_user_msg = None
        if messages:
            current_user_msg = messages[-1]
            user_message = current_user_msg.get("content", "")
            structured = current_user_msg.get("structured")

        resolved_skill = resolve_skill(skill, user_message)

        # ── 插话: 前端中断生成时携带的部分回复与被中断轮次的用户原消息 ──
        # 部分回复写入 ThreadState 记忆并注入上下文，保证模型知道已生成到哪
        interrupt_partial, interrupt_user_msg = _extract_interrupt_fields(request_body)

        # ── 会话归属解析 (服务端校验) ──
        thread_state = None
        resolved_conversation_id = ""

        if session_id:
            registry = session_store.get_or_create(session_id)

            if create_conversation:
                # 新建会话 (首条消息触发)
                conv = registry.create(user_message[:40] if user_message else "新对话")
                thread_store.get_or_create(conv.thread_id)
                registry.select(conv.conversation_id)
                resolved_conversation_id = conv.conversation_id
                thread_state = thread_store.get(conv.thread_id)
            elif conversation_id:
                # 已有会话 — 服务端校验
                conv = registry.get(conversation_id)
                if not conv:
                    # 前端传来的 conversationId 在服务端已不存在（localStorage 旧 ID /
                    # 会话被裁剪或删除 / 服务重启后注册表不一致）——兜底新建会话，
                    # 避免落入"无会话归属"分支导致消息不落盘（静默丢数据）。
                    conv = registry.create(user_message[:40] if user_message else "新对话")
                    thread_store.get_or_create(conv.thread_id)
                    registry.select(conv.conversation_id)
                resolved_conversation_id = conv.conversation_id
                thread_state = thread_store.get_or_create(conv.thread_id)
                # touch 活跃时间
                registry.touch(conversation_id if registry.get(conversation_id) else conv.conversation_id)
            else:
                # 传了 sessionId 但没有 conversationId：选中已有会话或新建，
                # 保证有 thread_state 可写，消息不丢。
                conv = registry.get(registry.selected_conversation_id) if registry.selected_conversation_id else None
                if not conv:
                    conv = registry.create(user_message[:40] if user_message else "新对话")
                    registry.select(conv.conversation_id)
                thread_store.get_or_create(conv.thread_id)
                resolved_conversation_id = conv.conversation_id
                thread_state = thread_store.get_or_create(conv.thread_id)

        # ── 构建模型上下文 ──
        if thread_state:
            # 从 ThreadState 构建历史上下文 (纯文本，不含运行时状态)
            context_messages = thread_state.build_model_context()
            # 插话: 被中断轮次的用户原消息 + 部分回复写入记忆并注入上下文
            if interrupt_user_msg:
                thread_state.append("user", interrupt_user_msg)
                context_messages.append({"role": "user", "content": interrupt_user_msg})
            if interrupt_partial:
                thread_state.append("assistant", interrupt_partial)
                # 上下文里给片段加「勿续写」标记：partial 结尾常是半句话，
                # 不标记的话模型续写本能会压过 system 提示，直接接着补 A 而跳过新问题
                context_messages.append({
                    "role": "assistant",
                    "content": f"[以下是上一轮已生成的片段，请勿续写] {interrupt_partial}",
                })
            # 插话提示: 告知模型上一轮被中断，先补完再答新问题 (放最前，system 约定在开头)
            if interrupt_user_msg or interrupt_partial:
                context_messages.insert(0, {
                    "role": "system",
                    "content": _interrupt_system_hint(interrupt_partial, interrupt_user_msg),
                })
            # 追加当前用户消息 (保留 structured/files 供工具增强和 Agent 检测)
            if current_user_msg:
                if interrupt_user_msg or interrupt_partial:
                    # 插话: 给当前消息加优先级标记，让新问题在上下文里「喊得更大声」，
                    # 防止模型被 partial 带偏去续答主问题
                    marked = dict(current_user_msg) if isinstance(current_user_msg, dict) else {
                        "role": "user", "content": str(current_user_msg),
                    }
                    marked["content"] = f"【用户的新问题，请优先完整回答】{marked.get('content', '')}"
                    context_messages.append(marked)
                else:
                    context_messages.append(current_user_msg)
            session = create_chat_session(resolved_skill, context_messages)
        else:
            # 无会话归属，回退到前端 messages (兼容)
            if interrupt_user_msg:
                # 插话兜底：前端 messages 缺被中断的用户原消息，手动补上
                messages = [{"role": "user", "content": interrupt_user_msg}, *messages]
            session = create_chat_session(resolved_skill, messages)

        # 将结构化请求传入 context，供 Agent Runtime 检测
        agent_context: dict[str, Any] = {"clientIP": client_ip_req}
        if current_user_msg and current_user_msg.get("role", "user") == "user":
            agent_context["wiki_query"] = user_message
        if structured:
            agent_context["structured"] = structured

        # ── 插话: 主问题 A 压入挂起栈，编排器答完插话 B 后自动续答 ──
        if interrupt_user_msg or interrupt_partial:
            interrupt_key = (
                thread_state.thread_id if thread_state
                else (f"session:{session_id}" if session_id else "default")
            )
            interrupt_stack.suspend(interrupt_key, interrupt_user_msg, interrupt_partial)
            agent_context["interruption"] = {
                "threadKey": interrupt_key,
                "userMessage": user_message,
                "partial": interrupt_partial,
            }

        # ── 捕获流开始时的会话归属 (写入不串线) ──
        write_conversation_id = resolved_conversation_id
        write_thread_state = thread_state

        async def on_start(writer: StreamWriter) -> None:
            # 用 TextCollectingWriter 包装，收集最终文本
            collector = TextCollectingWriter(writer)
            from harness import foreground_chat

            with foreground_chat():
                await orchestrate_chat(session, collector, agent_context)

            # ── 回合完成后写入 ThreadState ──
            # 只在无流级错误时写入 (cancelled/failed 不写)
            # 写入流开始时捕获的会话 (不随 UI 切换变动)
            if write_thread_state and not collector.has_error():
                final_text = collector.get_collected_text()

                # 写入用户文本
                write_thread_state.append("user", user_message)

                # 写入助手最终文本
                if final_text.strip():
                    write_thread_state.append("assistant", final_text)

                # 触发压缩 (超 8 条)
                if write_thread_state.should_compact():
                    await compact_thread(write_thread_state)

                # 落盘 (append 增量; compact 内部截断后已自行落盘)
                thread_store.persist_thread(write_thread_state.thread_id)

                # touch 会话活跃时间
                if write_conversation_id and session_id:
                    registry = session_store.get(session_id)
                    if registry:
                        registry.touch(write_conversation_id)

        async with aclosing(create_ndjson_stream(on_start, usage_provider=get_usage)) as stream:
            async for chunk_line in stream:
                yield chunk_line


def create_chat_service() -> ChatService:
    """创建聊天服务实例"""
    return ChatService()
