"""Personal Agent 对话式定制工具：动态规则与重点关注。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from tool_registry import tool_registry, ChatToolDefinition


def _split_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [part.strip() for part in value.replace("，", ",").replace("、", ",").split(",") if part.strip()]
    if isinstance(value, list):
        return [str(part).strip() for part in value if str(part).strip()]
    return []


async def harness_rule(args: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """把用户自然语言转换成已确认的提醒规则，写入后立即生效。"""
    import harness

    instruction = str(args.get("instruction") or "").strip()
    if not instruction:
        return {"error": "instruction 不能为空，请给出完整的规则描述"}
    parsed = harness.parse_rule_instruction(instruction)
    action = str(args.get("action") or "").strip() or parsed["action"]
    if action not in harness.VALID_ACTIONS:
        return {"error": f"不支持的动作：{action}", "allowed": list(harness.VALID_ACTIONS)}
    keywords = _split_list(args.get("keywords")) or parsed["keywords"]
    sources = _split_list(args.get("sources")) or parsed["sources"]
    if not keywords:
        return {"error": "缺少触发关键词，请补充 keywords", "needsReview": True, "action": action, "instruction": instruction}
    if args.get("dry_run"):
        return {"ok": True, "dryRun": True, "needsReview": True, "instruction": instruction, "action": action, "keywords": keywords, "sources": sources}
    result = await asyncio.to_thread(harness.create_rule_record, instruction, action, keywords, sources)
    result["effective"] = "immediate"
    return result


async def harness_focus(args: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """设置重点关注内容，写入版本化用户指南并立即生效。"""
    import harness

    topic = str(args.get("topic") or "").strip()
    if not topic:
        return {"error": "topic 不能为空，请给出需要重点关注的主题"}
    result = await asyncio.to_thread(harness.set_focus, topic, str(args.get("note") or "").strip())
    result["effective"] = "immediate"
    return result


def register() -> None:
    tool_registry.register(ChatToolDefinition(
        name="harness_rule",
        description=(
            "为 Personal Agent 设置或修改信号处理/提醒规则。用户说“以后群聊里提到 XX 别提醒我 / "
            "这类消息先攒着汇总 / 忽略这类通知 / 提到 XX 立即提醒我”时调用。"
            "注意：只有面向未来的规则设置（“以后/今后/都别/别再”）才调用本工具；"
            "当下的随口否定（“别查天气了”“先别算了”）不是规则设置，直接确认放下即可，不调用本工具。"
            "规则写入后立即生效：tell_now 立即提醒、follow_up 稍后跟进、digest 晚点汇总、"
            "silent 静默记录、ignore 忽略。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "instruction": {"type": "string", "description": "用户原话或规则描述，如“以后群聊里提到广告别提醒我”"},
                "action": {
                    "type": "string",
                    "enum": ["tell_now", "follow_up", "digest", "silent", "ignore"],
                    "description": "可选，显式指定路由动作；不传则从 instruction 自动解析",
                },
                "keywords": {"type": "array", "items": {"type": "string"}, "description": "可选，触发关键词；不传则自动抽取"},
                "sources": {"type": "array", "items": {"type": "string"}, "description": "可选，限定来源（如 email、群聊、日历、camera）"},
                "dry_run": {"type": "boolean", "description": "为 true 时只返回解析预览，不保存规则"},
            },
            "required": ["instruction"],
        },
        execute=harness_rule,
        format_input=lambda args: f"设置提醒规则：{args.get('instruction', '')}",
        format_output=lambda r: json.dumps(r, ensure_ascii=False, default=str),
        result_is_authoritative=True,
        planning_category="utility",
        decision_weight=0.9,
        keywords=["提醒规则", "别提醒", "不要提醒", "免打扰", "静默", "汇总", "忽略", "过滤"],
    ))
    tool_registry.register(ChatToolDefinition(
        name="harness_focus",
        description=(
            "设置 Personal Agent 的重点关注内容。用户说“重点关注项目 Alpha / "
            "以后有 XX 的消息第一时间提醒我”时调用，写入用户提醒指南并立即生效。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "需要重点关注的主题、项目或人物，如“项目 Alpha”"},
                "note": {"type": "string", "description": "可选备注说明"},
            },
            "required": ["topic"],
        },
        execute=harness_focus,
        format_input=lambda args: f"设置重点关注：{args.get('topic', '')}",
        format_output=lambda r: json.dumps(r, ensure_ascii=False, default=str),
        result_is_authoritative=True,
        planning_category="utility",
        decision_weight=0.9,
        keywords=["重点关注", "关注", "重点提醒", "第一时间提醒"],
    ))
