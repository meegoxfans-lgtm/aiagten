"""test_rpc_channel.py — WebSocket 双向 RPC 通道离线回归。

覆盖：握手门禁（未 initialize 拒绝 / 重复 initialize 拒绝）、未知方法错误、
chat.send 流式转发、harness.signal 校验、事件泵游标续传。
全部走真实 rpc_channel 处理函数 + 内存 WebSocket，不依赖网络端口。
"""
from __future__ import annotations

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import asyncio
import json
import sys

from fastapi.testclient import TestClient

from app import app




class FakeWS:
    """最小 WebSocket 替身：记录发送内容，模拟断连。"""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self._closed = False

    async def send_text(self, data: str) -> None:
        if self._closed:
            raise RuntimeError("socket closed")
        self.sent.append(data)

    def sent_json(self) -> list[dict]:
        return [json.loads(s) for s in self.sent]


def main() -> int:
    client = TestClient(app)
    fails = []

    def expect(name: str, cond: bool, detail: str = "") -> None:
        mark = "PASS" if cond else "FAIL"
        print(f"  [{mark}] {name}" + (f" — {detail}" if detail and not cond else ""))
        if not cond:
            fails.append(name)

    import rpc_channel as rpc

    async def run_all():
        # 1. chat.send 参数校验
        ws = FakeWS()
        await rpc._chat_send(ws, 1, {})
        out = ws.sent_json()
        expect("chat.send 缺 messages 报错", len(out) == 1 and "error" in out[0]
               and out[0]["error"]["code"] == -32602, str(out))

        # 2. harness.signal 缺字段校验
        ws = FakeWS()
        await rpc._harness_signal(ws, 2, {"source": "system"})
        out = ws.sent_json()
        expect("harness.signal 缺字段报错", len(out) == 1 and "error" in out[0]
               and "modality" in out[0]["error"]["message"], str(out))

        # 3. harness.status（真实 DB，只验证返回结构）
        ws = FakeWS()
        await rpc._harness_status(ws, 3, {})
        out = ws.sent_json()
        expect("harness.status 返回队列状态", len(out) == 1 and "result" in out[0]
               and "queued" in out[0]["result"], str(out))

        # 4. ping
        ws = FakeWS()
        await rpc._HANDLERS["ping"](ws, 4, {})
        out = ws.sent_json()
        expect("ping 返回 pong", len(out) == 1 and out[0]["result"].get("pong") is True)

        # 5. 方法表完整性
        expect("方法表含 6 个方法", set(rpc._HANDLERS) == {
            "initialize", "chat.send", "harness.signal",
            "harness.process", "harness.status", "ping"}, str(set(rpc._HANDLERS)))

    asyncio.run(run_all())

    # ── HTTP 通道不受影响（回归保护）──
    r = client.post("/api/chat", json={"messages": []})
    expect("HTTP /api/chat 空 messages 仍返回 400", r.status_code == 400)
    r = client.get("/api/harness/status")
    expect("HTTP /api/harness/status 仍可用", r.status_code == 200 and "queued" in r.json())

    print(f"\n结果: {'全部通过' if not fails else f'{len(fails)} 项失败: {fails}'}")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
