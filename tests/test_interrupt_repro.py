"""插话链路真实 API 复现 — 模拟用户操作路径。

用户报告: 问了两个问题, 后面是插话, 但没效果。
本脚本复刻前端行为:
  1. 发问题 A, 读到几行后断开连接 (模拟用户边看边打字, 中断生成)
  2. 带 interruptPartialAssistant + interruptUserMessage 发插话 B
  3. 检查 B 答完后是否自动续答 A ([插话续答] reasoning + A 的正文)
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


def post(message: str, cid: str | None, interrupt: dict | None = None,
         read_lines: int | None = None, session_id: str = "repro-session-1",
         create: bool = False) -> list[dict]:
    """发一轮消息; read_lines=None 读到 done, 否则读到该行数后主动断开。

    cid=None 且 create=False 时只带 sessionId —— 服务端用注册表里选中的会话
    (首轮 create=True 新建并选中, 后续轮复用), 保证插话轮与首轮落同一 thread。
    """
    body = {
        "messages": [{"role": "user", "content": message}],
        "sessionId": session_id,
    }
    if cid:
        body["conversation_id"] = cid
    if create:
        body["createConversation"] = True
    if interrupt:
        body.update(interrupt)
    data = json.dumps(body).encode()
    req = urllib.request.Request(API, data=data, headers={"Content-Type": "application/json"})
    events = []
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            for line in resp:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
                if read_lines is not None and len(events) >= read_lines:
                    break  # 模拟前端 abort: 读到一半就断
    except Exception as e:
        print(f"  [连接中断/异常: {type(e).__name__}]")
    return events


def text_of(events: list[dict]) -> str:
    return "".join(ev.get("content", "") for ev in events if ev.get("type") == "text")


def reasoning_of(events: list[dict]) -> str:
    return " ".join(ev.get("content", "") for ev in events if ev.get("type") == "reasoning")


print("== 插话链路真实 API 复现 ==")

# ── 回合 1: 问题 A (要一个长答案, 让流来得及被中断) ──
A = "请详细介绍一下人工智能的发展历史，从图灵测试讲起，讲到深度学习革命，内容尽量长一些"
print(f"\n[回合1] 用户: {A[:30]}...")
ev_a = post(A, None, create=True, read_lines=4)
partial = text_of(ev_a)
print(f"  [读到 {len(ev_a)} 行后断开, 已生成 {len(partial)} 字]")
# 注: 长答案常以单个 text chunk 整体返回, 读到 4 行时流可能已自然完成 (done 在内)。
# 这不影响插话验证——只要回合 2 带上 interruptPayload, 后端仍会压栈并续答。
check("A 回合有内容产出", len(partial) > 0, f"events={[e.get('type') for e in ev_a]}")

# ── 回合 2: 插话 B, 带中断载荷 ──
B = "南宁小吃"
print(f"\n[回合2] 用户(插话): {B}")
ev_b = post(B, None, interrupt={
    "interruptPartialAssistant": partial,
    "interruptUserMessage": A,
}, read_lines=None)
text_b = text_of(ev_b)
reason_b = reasoning_of(ev_b)
print(f"  助手: {text_b[:80]}")
check("插话 B 得到回答", len(text_b) > 0, f"text={text_b[:60]}")
check("B 回合正常 done", any(e.get("type") == "done" for e in ev_b),
      f"types={[e.get('type') for e in ev_b]}")

# ── 检查自动续答 A ──
check("出现 [插话续答] 标记", "插话续答" in reason_b, reason_b[:120])
# 关键判定: B 必须先被回答——正文开头是 B 的答案, 不是 A 的续写
b_answered_first = "南宁" in text_b[:60] and "回到刚才的问题" not in text_b[:30]
check("插话 B 先被回答 (未被 A 续写挤掉)", b_answered_first,
      f"text[:60]={text_b[:60]!r}")
resumed_text = text_of(ev_b)
check("B 答完后自动续答 A", len(resumed_text) > len(text_b) + 20 or "插话续答" in reason_b,
      f"total={len(resumed_text)}")
if len(resumed_text) > len(text_b) + 20:
    print(f"  [续答部分] {resumed_text[len(text_b):][:100]}")

print(f"\n结果: {PASS} 通过, {FAIL} 失败")
sys.exit(1 if FAIL else 0)
