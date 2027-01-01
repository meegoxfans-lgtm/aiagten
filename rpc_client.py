"""rpc_client.py — WebSocket 双向 RPC 通道演示客户端。

用法（本地 CLI / 桌面传感器接入示例）：
    python rpc_client.py                    # 默认 http://127.0.0.1:8000
    python rpc_client.py --url ws://host:8000/ws/rpc

流程：initialize → chat.send（流式接收 chat.event）→ harness.signal →
harness.process → 持续接收 harness.event 通知（事件总线 seq 续传）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

import websockets


async def request(ws, req_id: int, method: str, params: dict | None = None):
    """发一条请求并等待对应 id 的应答（期间不阻塞通知接收）。"""
    await ws.send(json.dumps({"id": req_id, "method": method,
                              "params": params or {}}))


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="ws://127.0.0.1:8000/ws/rpc")
    args = parser.parse_args()

    async with websockets.connect(args.url, max_size=2**20) as ws:
        # 1. 握手
        await ws.send(json.dumps({"id": 0, "method": "initialize",
                                  "params": {"clientInfo": {"name": "rpc-client", "version": "0.1"}}}))
        print("== initialize 握手 ==")

        # 2. chat.send：流式接收 chat.event 通知
        print("\n== chat.send: 查一下北京今天几度 ==")
        await ws.send(json.dumps({"id": 1, "method": "chat.send", "params": {
            "messages": [{"role": "user", "content": "北京今天多少度？"}]}}))
        chat_done = asyncio.Event()
        async for raw in ws:
            msg = json.loads(raw)
            if msg.get("method") == "chat.event":
                chunk = msg["params"]
                ctype = chunk.get("type")
                if ctype == "tool_call":
                    print(f"  [tool_call] {chunk.get('toolName')} {chunk.get('toolArgs')}")
                elif ctype == "text":
                    print(f"  [text] {chunk.get('content', '')[:80]}")
                elif ctype == "done":
                    print("  [done] 本轮结束")
                    chat_done.set()
            elif "result" in msg and msg.get("id") == 1:
                print(f"  [result] usage={msg['result'].get('usage')}")
                chat_done.set()
            elif "error" in msg:
                print(f"  [error] {msg['error']}")
                chat_done.set()
            if chat_done.is_set():
                break

        # 3. harness.signal：信号上报（桌面传感器/网关同语义）
        print("\n== harness.signal: 桌面传感器上报 ==")
        await ws.send(json.dumps({"id": 2, "method": "harness.signal", "params": {
            "source": "system", "session_id": "rpc-demo", "modality": "system",
            "event_type": "battery_low", "content": "电量低于 15%，建议接充电器"}}))
        async for raw in ws:
            msg = json.loads(raw)
            if "result" in msg and msg.get("id") == 2:
                print(f"  [result] accepted={msg['result'].get('accepted')} "
                      f"eventId={msg['result'].get('eventId','')[:8]} urgent={msg['result'].get('urgent')}")
                break
            if "error" in msg:
                print(f"  [error] {msg['error']}")
                break

        # 4. 强制处理 + 5. 持续接收 harness.event 通知（3 秒采样）
        print("\n== harness.process + harness.event 推送（3 秒采样）==")
        await ws.send(json.dumps({"id": 3, "method": "harness.process", "params": {"force": True}}))
        got_process = asyncio.Event()
        async def collect_3s():
            async for raw in ws:
                msg = json.loads(raw)
                if "result" in msg and msg.get("id") == 3:
                    print(f"  [process] modelCalls={msg['result'].get('modelCalls')}")
                    got_process.set()
                elif msg.get("method") == "harness.event":
                    ev = msg["params"]
                    print(f"  [harness.event] seq={ev.get('seq')} kind={ev.get('kind')} "
                          f"source={ev.get('source')}")
                if got_process.is_set():
                    break
        task = asyncio.create_task(collect_3s())
        try:
            await asyncio.wait_for(task, timeout=8)
        except asyncio.TimeoutError:
            task.cancel()

        print("\nRPC 通道演示完成。")
        return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
