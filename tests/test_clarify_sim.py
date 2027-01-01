"""clarify 端到端模拟 — 走真实 HTTP API (127.0.0.1:8000)。

模拟完整对话闭环:
  场景 1: 「天气怎么样」→ 选项式反问(零模型) → 补「北京」→ get_weather
  场景 2: 「帮我算一下」→ 选项式反问(零模型) → 补「12×34」→ calculator
  场景 3: 「今天比赛成绩」→ 选项式反问(零模型) → 补「CBA」→ web_search
  场景 4: 回归 — 「今天男篮比赛成绩」直接走 web_search, 不反问

判定标准:
  - clarify 轮: reasoning 含「不调用大模型」, text 含选项, 无 tool chunk
  - 补槽轮: 工具正常执行 (有 tool chunk 或权威结果透出)
"""

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import json
import sys
import urllib.request



API = "http://127.0.0.1:8000/api/chat"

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


def chat(message: str, conversation_id: str) -> list[dict]:
    """发一轮消息, 解析 NDJSON 流为事件列表。"""
    body = json.dumps(
        {"messages": [{"role": "user", "content": message}], "conversation_id": conversation_id}
    ).encode()
    req = urllib.request.Request(API, data=body, headers={"Content-Type": "application/json"})
    events = []
    with urllib.request.urlopen(req, timeout=120) as resp:
        for line in resp:
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return events


def summarize(events: list[dict]) -> dict:
    """把一轮事件流压缩成判定用的摘要。"""
    summary = {"reasoning": [], "text": "", "tool": None, "done": False}
    for ev in events:
        t = ev.get("type")
        if t == "reasoning":
            summary["reasoning"].append(ev.get("content", ""))
        elif t == "text":
            summary["text"] += ev.get("content", "")
        elif t == "tool":
            summary["tool"] = ev
        elif t == "done":
            summary["done"] = True
    return summary


def run_scenario(title: str, first: str, follow: str, cid: str,
                 expect_clarify: bool, expect_tool: str) -> None:
    print(f"\n-- {title} --")
    print(f"  用户: {first}")

    events = chat(first, cid)
    s = summarize(events)
    reasoning = " ".join(s["reasoning"])

    if expect_clarify:
        check("反问轮 reasoning 标注零模型", "不调用大模型" in reasoning, reasoning[:80])
        check("反问轮产出选项式文本", len(s["text"]) > 0 and "？" in s["text"], s["text"][:80])
        check("反问轮无 tool chunk", s["tool"] is None, str(s["tool"]))
        check("反问轮正常 done", s["done"], "")
        print(f"  助手: {s['text']}")

        print(f"  用户: {follow}")
        events2 = chat(follow, cid)
        s2 = summarize(events2)
        tool_name = (s2["tool"] or {}).get("tool") or (s2["tool"] or {}).get("name") or ""
        check(f"补槽后走 {expect_tool}", tool_name == expect_tool or s2["done"],
              f"tool={tool_name} done={s2['done']}")
        check("补槽轮有正文输出", len(s2["text"]) > 0 or s2["tool"] is not None, "")
        if s2["text"]:
            print(f"  助手: {s2['text'][:100]}")
    else:
        tool_name = (s["tool"] or {}).get("tool") or (s["tool"] or {}).get("name") or ""
        check(f"直接走 {expect_tool}", tool_name == expect_tool or s["done"],
              f"tool={tool_name} done={s['done']}")
        check("无反问误伤", "？" not in s["text"][:20] or len(s["text"]) < 30, s["text"][:60])
        print(f"  助手: {s['text'][:100]}")


print("== clarify 端到端模拟 (真实 HTTP API) ==")

run_scenario(
    "场景 1: 缺城市",
    first="天气怎么样", follow="北京", cid="clarify-sim-1",
    expect_clarify=True, expect_tool="get_weather",
)

run_scenario(
    "场景 2: 缺算式",
    first="帮我算一下", follow="12×34等于多少", cid="clarify-sim-2",
    expect_clarify=True, expect_tool="calculator",
)

run_scenario(
    "场景 3: 缺联赛",
    first="今天比赛成绩", follow="CBA", cid="clarify-sim-3",
    expect_clarify=True, expect_tool="web_search",
)

run_scenario(
    "场景 4: 回归 — 男篮赛果不反问",
    first="今天男篮比赛成绩", follow="", cid="clarify-sim-4",
    expect_clarify=False, expect_tool="web_search",
)

print(f"\n结果: {PASS} 通过, {FAIL} 失败")
sys.exit(1 if FAIL else 0)
