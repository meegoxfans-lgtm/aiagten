"""模糊澄清分级测试 — 三类信息缺失模式 + 选项式反问。

覆盖:
1. missing_city: 「天气怎么样」→ clarify 带城市选项
2. missing_expression: 「帮我算一下」→ clarify
3. missing_subject: 「今天比赛成绩」→ clarify 带联赛选项; 「CBA 比赛成绩」不误伤
4. 正常查询不受干扰 (回归保护)
5. _build_clarify_text 模板
"""

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sys


from rdm import decide, _detect_missing, resolve_clarify_reply
from chat_orchestrator import _build_clarify_text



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


print("== 1. 三类缺失模式识别 ==")

d = _detect_missing("天气怎么样")
check("缺城市识别", d is not None and d[0] == "missing_city", repr(d))
check("缺城市带选项", d is not None and len(d[1]) > 0, repr(d))

d = _detect_missing("帮我算一下")
check("缺算式识别", d is not None and d[0] == "missing_expression", repr(d))

d = _detect_missing("今天比赛成绩")
check("缺联赛识别", d is not None and d[0] == "missing_subject", repr(d))
check("缺联赛带选项", d is not None and "CBA" in d[1], repr(d))

check("说了 CBA 不算缺对象", _detect_missing("CBA 比赛成绩") is None)
check("说了男篮不算缺对象(别名映射)", _detect_missing("今天男篮比赛成绩") is None)
check("无关文本不命中", _detect_missing("帮我写一首诗") is None)
check("空文本不命中", _detect_missing("") is None)

print()
print("== 2. 决策树产出 clarify 决策 ==")

d = decide("天气怎么样")
check("天气缺城市 → clarify", d.choice == "clarify", f"{d.choice} {d.reason}")
check("clarify 带 missing 参数", (d.args or {}).get("missing") == "missing_city", repr(d.args))
check("clarify 带 options", "北京" in (d.args or {}).get("options", []), repr(d.args))

d = decide("帮我算一下")
check("缺算式 → clarify", d.choice == "clarify" and (d.args or {}).get("missing") == "missing_expression",
      f"{d.choice} {d.args}")

d = decide("今天比赛成绩")
check("缺联赛 → clarify", d.choice == "clarify" and (d.args or {}).get("missing") == "missing_subject",
      f"{d.choice} {d.args}")

print()
print("== 3. 回归保护: 正常查询不误伤 ==")

d = decide("今天男篮比赛成绩")
check("男篮赛果仍走 web_search", d.choice == "web_search", f"{d.choice} {d.reason}")

d = decide("北京天气怎么样")
check("有城市的天气走 get_weather", d.choice == "get_weather", f"{d.choice}")

d = decide("12+3 等于多少")
check("有算式走 calculator", d.choice == "calculator", f"{d.choice}")

d = decide("5 公里等于多少英里")
check("有单位的换算走 unit_convert", d.choice == "unit_convert", f"{d.choice}")

d = decide("现在几点")
check("时间查询不受影响", d.choice == "datetime", f"{d.choice}")

d = decide("帮我写一首关于秋天的诗")
# 创作类不该被工具/澄清拦截：走 direct 或升级 LLM (__llm__) 都算正确
check("创作类不受影响", d.choice in ("direct", "__llm__"), f"{d.choice}")

print()
print("== 4. 选项式反问模板 ==")

t = _build_clarify_text("missing_city", ["北京", "上海"])
check("城市反问含选项", "北京" in t and "上海" in t, t)
check("城市反问引导明确", "城市" in t, t)

t = _build_clarify_text("missing_expression", [])
check("算式反问给示例", "12 × 34" in t, t)

t = _build_clarify_text("missing_subject", ["CBA", "NBA"])
check("联赛反问含选项", "CBA" in t and "NBA" in t, t)

t = _build_clarify_text("unknown_thing", [])
check("未知缺失走通用话术", "具体" in t, t)

print()
prompt = _build_clarify_text("missing_city", ["北京", "上海"])
weather = decide(resolve_clarify_reply("天气怎么样", prompt, "上海"))
check("选上海后直接查该地天气", weather.choice == "get_weather" and "上海" in str(weather.args))
check("不把新问题拼接到旧查询", resolve_clarify_reply("天气怎么样", prompt, "现在几点") == "现在几点")
check("没有实际追问时不补旧槽位", resolve_clarify_reply("天气怎么样", "之前的闲聊", "上海") == "上海")
print(f"结果: {PASS} 通过, {FAIL} 失败")
sys.exit(1 if FAIL else 0)
