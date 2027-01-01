"""工具模块 - 注册所有工具到全局注册表"""

import os
from pathlib import Path

from .calculator import register as register_calculator
from .datetime_tool import register as register_datetime
from .text_transform import register as register_text_transform
from .unit_convert import register as register_unit_convert
from .get_location import register as register_get_location
from .get_weather import register as register_get_weather
from .web_browse import register as register_web_browse
from .web_search import register as register_web_search
from .local_text_read import register as register_local_text_read
from .list_files import register as register_list_files
from .drawcast import register as register_drawcast
from .harness_control import register as register_harness_control
from .feishu_local_files import register as register_feishu_local_files

from tool_registry import tool_registry
from skill_registry import skill_registry, SkillMeta


def register_all_tools():
    """注册所有工具和技能"""
    # 注册工具
    register_calculator()
    register_datetime()
    register_text_transform()
    register_unit_convert()
    register_get_location()
    register_get_weather()
    register_web_browse()
    register_web_search()
    register_local_text_read()
    register_list_files()
    register_drawcast()
    register_harness_control()
    register_feishu_local_files()

    skill_registry.register(_feishu_chat_skill())
    skill_registry.register(_utility_skill())
    skill_registry.register(_reader_skill())
    skill_registry.register(_video_skill())


def _fs_enabled() -> bool:
    """Read only this flag from .env when import order precedes load_dotenv."""
    value = os.getenv("FEISHU_FS_ENABLED")
    if value is None:
        from dotenv import dotenv_values
        value = dotenv_values(Path(__file__).resolve().parent.parent / ".env").get("FEISHU_FS_ENABLED")
    return value == "1"


_FS_TOOLS = ["feishu_list_files", "feishu_read_file", "feishu_search_files"]
_FS_PROMPT = (
    "你可以只读查询本机项目目录：询问目录结构时用 feishu_list_files，"
    "查看具体文件内容时用 feishu_read_file，按关键词定位代码或文档时用 feishu_search_files。"
    "路径统一使用项目根目录内的相对路径；只依据工具返回的真实内容作答，不臆造文件路径或内容，"
    "不执行任何命令、不修改文件，也不回答允许目录之外的内容。"
)


def _feishu_chat_skill() -> SkillMeta:
    """飞书问答只使用只读工具；本地文件咨询默认关闭，由 FEISHU_FS_ENABLED=1 显式开启。"""
    tool_names = ["calculator", "datetime", "unit_convert", "get_weather", "web_search"]
    prompt = "你是飞书私聊问答助手。用简洁的纯文本回答；不确定时说明，不声称执行过操作。"
    if _fs_enabled():
        tool_names += _FS_TOOLS
        prompt += " " + _FS_PROMPT
    return SkillMeta(
        id="feishu-chat", name="飞书问答",
        description="本人私聊与白名单群聊的文字问答",
        system_prompt=prompt,
        tool_names=tool_names,
        output_policy="concise-utility", result_policy="tool-first",
    )


def _utility_skill() -> SkillMeta:
    tool_names = ["calculator", "datetime", "unit_convert", "get_location", "get_weather", "harness_rule", "harness_focus", "web_search"]
    prompt = (
        "你是一个实用工具助手，擅长使用各种工具解决用户问题。"
        "对于数学计算、日期查询、单位换算等问题，请使用相应工具获取准确结果。"
        "当用户要求调整提醒规则、免打扰、静默、汇总策略或重点关注内容时，"
        "调用 harness_rule 或 harness_focus 立即生效，不要只口头承诺。"
    )
    routing_hints = ["计算", "时间", "换算", "天气", "位置", "提醒", "规则", "关注"]
    if _fs_enabled():
        tool_names += _FS_TOOLS
        prompt += " " + _FS_PROMPT
        routing_hints += ["读取", "文件", "目录"]
    return SkillMeta(
        id="utility-skill",
        name="实用工具",
        description="提供计算器、日期时间、单位换算、提醒规则与本地项目文件只读查询能力",
        system_prompt=prompt,
        tool_names=tool_names,
        output_policy="concise-utility",
        result_policy="tool-first",
        routing_hints=routing_hints,
        tags=["utility", "calculator", "datetime", "weather"],
        fallback_policy="direct-answer",
        default=True,
    )


def _reader_skill() -> SkillMeta:
    tool_names = ["web_browse", "web_search", "get_weather", "get_location"]
    prompt = (
        "你是一个信息读取助手，擅长读取本地文件和浏览网页。"
        "遇到 http/https 链接或网址时，必须先使用 web_browse 工具抓取网页内容再回答；"
        "对于需要查看本地文件内容的请求，请使用相应工具。"
    )
    if _fs_enabled():
        tool_names += _FS_TOOLS
        prompt += " " + _FS_PROMPT
    else:
        tool_names += ["local-text-read", "list_files"]
    return SkillMeta(
        id="reader-skill",
        name="信息读取",
        description="提供本地文件读取、网页浏览等信息获取能力",
        system_prompt=prompt,
        tool_names=tool_names,
        output_policy="detailed-explanation",
        result_policy="summary-first",
        routing_hints=["文件", "读取", "浏览", "查看", "内容"],
        tags=["reader", "file", "web", "information"],
        fallback_policy="skip-capability",
    )


def _video_skill() -> SkillMeta:
    return SkillMeta(
        id="video-skill",
        name="白板视频",
        description="生成带旁白的白板讲解视频（drawcast 动画）",
        system_prompt=(
            "你是白板视频导演，擅长把概念、算法和流程编排成边画边讲的白板动画。"
            "当用户要求制作讲解视频、动画演示或画板视频时，使用 drawcast 工具："
            "把主题拆成 8-14 个步骤，每步一句旁白配一个绘图动作。"
            "生成完成后告知用户视频已就绪，并简要说明视频内容结构。"
        ),
        tool_names=["drawcast"],
        output_policy="creative",
        result_policy="tool-first",
        routing_hints=["视频", "画板", "动画", "讲解视频", "演示", "drawcast"],
        tags=["video", "drawcast", "media", "animation"],
        fallback_policy="direct-answer",
    )


# 导入时自动注册
register_all_tools()
