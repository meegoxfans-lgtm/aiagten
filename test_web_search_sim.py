"""web_search 模拟测试：注入假赛果数据，验证 RDM 快速通道全链路。"""

import asyncio
import json
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

FAKE_RESULTS = [
    {
        "title": "CBA常规赛：广东宏远 108-96 击败浙江稠州",
        "url": "https://example-cba.com/gd-zj",
        "snippet": "今晚CBA常规赛，广东宏远主场108比96战胜浙江稠州银行外援砍下32分...",
    },
    {
        "title": "中国男篮国家队热身赛 79-71 险胜新西兰",
        "url": "https://example-nba.com/china-nz",
        "snippet": "中国男篮在佛山热身赛中79比71击败新西兰队，易建联贡献18分...",
    },
    {
        "title": "NBA常规赛战报：湖人112-109逆转勇士",
        "url": "https://example-nba.com/lal-gsw",
        "snippet": "湖人主场112比109逆转勇士，詹姆斯砍下三双...",
    },
]


async def fake_search(query, max_results, api_key=None):
    """模拟成功的联网搜索（跳过真实网络）"""
    return FAKE_RESULTS[:max_results]


async def main() -> None:
    import tools  # noqa: F401
    import tools.web_search as ws
    from rdm import decide
    from tool_registry import tool_registry

    # 1. 注入模拟数据（三个通道全部 mock，不走真实网络）
    ws._search_tavily = fake_search
    ws._search_bocha = fake_search
    ws._search_bing = fake_search
    print("=" * 60)
    print("模拟联网搜索已注入（3 条假赛果数据）")
    print("=" * 60)

    # 2. RDM 决策路径
    decision = decide("今天男篮比赛成绩")
    print(f"\n[1] RDM 决策: {decision.choice} (置信 {decision.confidence:.0%})")
    print(f"    查询参数: {decision.args}")
    assert decision.choice == "web_search" and not decision.escalated

    # 3. 工具调用（走注册表，模拟编排器行为）
    tool = tool_registry.get("web_search")
    result = await tool.execute(decision.args, {})
    print(f"\n[2] 工具调用: ok={result['ok']} engine={result['engine']} count={result['count']}")
    assert result['engine'] == 'bing'
    for item in result["results"]:
        print(f"    - {item['title'][:38]}")
    assert result["ok"] and result["count"] == 3

    # 4. 断言：赛果数据结构完整，可供模型总结
    first = result["results"][0]
    assert all(k in first for k in ("title", "url", "snippet"))
    print(f"\n[3] 数据结构完整: title/url/snippet 齐全")
    print(f"    示例来源: {first['url']}")

    # 5. 模拟编排器失败降级路径（搜索挂掉时）
    async def failing_search(query, max_results, api_key=None):
        raise RuntimeError("模拟网络故障")

    ws._search_bing = failing_search
    result2 = await tool.execute({"query": "测试"}, {})
    print(f"\n[4] 失败降级: ok={result2['ok']} error={result2['error'][:40]}")
    assert not result2["ok"] and "模拟网络故障" in result2["error"]

    print("\n模拟测试: 全部通过")
    print("结论: 搜索成功时赛果数据可完整进入模型总结；")
    print("      搜索失败时返回结构化错误，由模型转成可读提示。")


if __name__ == "__main__":
    asyncio.run(main())
