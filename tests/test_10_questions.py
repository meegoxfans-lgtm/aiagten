"""模拟 10 条提问：覆盖 RDM 快速通道、LLM 编排、搜索、闲聊等场景。"""

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import asyncio
import json
import sys
import os




QUESTIONS = [
    "今天男篮比赛成绩",
    "北京今天天气怎么样",
    "5公里等于多少英里",
    "现在几点了",
    "最新的科技新闻",
    "昨晚CBA比分是多少",
    "帮我算一下 123乘以456",
    "你好呀",
    "世界杯赛况怎么样",
    "我的位置在哪里",
]


async def main():
    import tools  # noqa: F401
    from rdm import decide
    from tool_registry import tool_registry

    print(f"{'=' * 70}")
    print(f"模拟 10 条提问 - RDM 决策路径")
    print(f"{'=' * 70}")

    for i, q in enumerate(QUESTIONS, 1):
        d = decide(q)
        tool = tool_registry.get(d.choice) if d.choice != "__llm__" else None
        tool_name = d.choice if d.choice != "__llm__" else "(升级 LLM)"
        args_str = json.dumps(d.args, ensure_ascii=False) if d.args else "{}"
        conf = f"{d.confidence:.0%}"
        esc = " [升级]" if d.escalated else ""
        print(f"\n[{i}] {q}")
        print(f"    → {tool_name} (置信 {conf}{esc})")
        if d.args:
            print(f"    参数: {args_str}")
        if tool and d.choice != "__llm__":
            # 模拟工具执行（不调真实网络）
            if d.choice == "web_search":
                print(f"    [模拟] 搜索返回 3 条相关结果")
            elif d.choice == "get_weather":
                print(f"    [模拟] 北京 晴 25°C")
            elif d.choice == "calculator":
                print(f"    [模拟] 123 × 456 = {123 * 456}")
            elif d.choice == "unit_convert":
                print(f"    [模拟] 5 公里 = 3.107 英里")
            elif d.choice == "datetime":
                print(f"    [模拟] 当前时间 17:00")
            elif d.choice == "get_location":
                print(f"    [模拟] 位置：北京市")
            else:
                print(f"    [模拟] 工具执行成功")
        elif d.escalated:
            print(f"    [模拟] RDM 信心不足，升级到 LLM 编排")

    print(f"\n{'=' * 70}")
    print(f"10 条提问全部处理完毕")


if __name__ == "__main__":
    asyncio.run(main())
