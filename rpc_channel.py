"""WebSocket 双向 RPC 通道 — JSON-RPC 2.0 风格，单条长连接承载双向指令。

与 HTTP + NDJSON/SSE 的关系：HTTP 通道保持原样（浏览器兼容），本通道面向
桌面传感器、本地 CLI 和需要实时插话/审批应答的高频客户端——一次握手后，
chat 事件流、信号上报、队列状态都在同一条连接上完成，无需多次 HTTP POST。

协议（每条消息一个 JSON 对象，一行一条）：
- 请求（带 id，必须应答）：{"id": 1, "method": "...", "params": {...}}
- 通知（无 id，服务端单向推送）：{"method": "chat.event", "params": {...}}
- 应答：{"id": 1, "result": {...}} / {"id": 1, "error": {"code": -32601, "message": "..."}}

方法面：
- initialize {clientInfo}                     → serverInfo（握手，先于一切）
- chat.send {messages, sessionId?}            → 流式 chat.event 通知 + result{usage}
- harness.signal {source, session_id, ...}    → result（同 POST /api/harness/signals）
- harness.process {force?}                    → result（同 POST /api/harness/process）
- harness.status {}                           → result（同 GET /api/harness/status）
- ping {}                                     → result{time}

连接建立后，服务端自动推送 harness.event 通知（复用持久化事件总线，
seq 游标续传，与 /api/events/stream 同源）。
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

import task_queue
from harness import ProcessInput, SignalInput, process_events

router = APIRouter(tags=["RPC"])

_RPC_NOTIFY_POLL_SECONDS = 0.3   # harness.event 通知轮询间隔
_RPC_MAX_MESSAGE_BYTES = 1 << 20  # 单条消息上限 1MB


async def _send(ws: WebSocket, payload: dict[str, Any]) -> None:
    await ws.send_text(json.dumps(payload, ensure_ascii=False))


async def _send_result(ws: WebSocket, req_id: Any, result: Any) -> None:
    await _send(ws, {"id": req_id, "result": result})


async def _send_error(ws: WebSocket, req_id: Any, code: int, message: str,
                      data: Any = None) -> None:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    await _send(ws, {"id": req_id, "error": error})


async def _chat_send(ws: WebSocket, req_id: Any, params: dict[str, Any]) -> None:
    """chat.send：复用 chat_service.stream_chat 的 NDJSON 流，转成通知逐条下发。"""
    from app import chat_service  # 局部导入避免循环依赖

    messages = params.get("messages")
    if not isinstance(messages, list) or not messages:
        await _send_error(ws, req_id, -32602, "messages 必须为非空数组")
        return
    body = {"messages": messages}
    if params.get("sessionId"):
        body["sessionId"] = str(params["sessionId"])

    usage: dict[str, Any] = {}
    try:
        stream = chat_service.stream_chat(body, "rpc-client")
        async for chunk_line in stream:
            chunk_line = chunk_line.strip()
            if not chunk_line:
                continue
            try:
                chunk = json.loads(chunk_line)
            except json.JSONDecodeError:
                continue
            if chunk.get("type") == "usage":
                usage = {k: v for k, v in chunk.items() if k != "type"}
            await _send(ws, {"method": "chat.event", "params": chunk})
        await _send_result(ws, req_id, {"ok": True, "usage": usage})
    except WebSocketDisconnect:
        raise
    except Exception as exc:  # noqa: BLE001
        await _send(ws, {"method": "chat.event",
                         "params": {"type": "error", "error": str(exc)}})
        await _send_error(ws, req_id, -32603, f"chat.send 失败: {exc}")


async def _harness_signal(ws: WebSocket, req_id: Any, params: dict[str, Any]) -> None:
    """harness.signal：信号上报，与 HTTP POST /api/harness/signals 同语义。"""
    required = ("source", "session_id", "modality", "event_type", "content")
    missing = [k for k in required if not params.get(k)]
    if missing:
        await _send_error(ws, req_id, -32602, f"缺少必填字段: {', '.join(missing)}")
        return
    try:
        payload = SignalInput(
            source=str(params["source"]),
            session_id=str(params["session_id"]),
            modality=str(params["modality"]),
            event_type=str(params["event_type"]),
            content=str(params["content"]),
            priority=int(params.get("priority", 2)),
            event_id=params.get("event_id") or None,
        )
        result = await _call_signal(payload)
        await _send_result(ws, req_id, result)
    except Exception as exc:  # noqa: BLE001
        await _send_error(ws, req_id, -32603, f"harness.signal 失败: {exc}")


async def _call_signal(payload: SignalInput) -> dict[str, Any]:
    """直接复用路由函数，语义与 HTTP 完全一致。"""
    from harness import add_signal

    return await add_signal(payload)


async def _harness_process(ws: WebSocket, req_id: Any, params: dict[str, Any]) -> None:
    try:
        result = await process_events(force=bool(params.get("force", False)))
        await _send_result(ws, req_id, result)
    except Exception as exc:  # noqa: BLE001
        await _send_error(ws, req_id, -32603, f"harness.process 失败: {exc}")


async def _harness_status(ws: WebSocket, req_id: Any, params: dict[str, Any]) -> None:
    from harness import status

    await _send_result(ws, req_id, status())


async def _harness_event_pump(ws: WebSocket, stop: asyncio.Event,
                              last_seq: list[int]) -> None:
    """harness.event 通知泵：轮询持久化事件总线，seq 游标续传。"""
    while not stop.is_set():
        try:
            events = task_queue.event_bus.events_after(last_seq[0], limit=100)
            for event in events:
                last_seq[0] = int(event.get("seq", last_seq[0]))
                await _send(ws, {"method": "harness.event", "params": event})
        except WebSocketDisconnect:
            return
        except Exception:  # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(stop.wait(), timeout=_RPC_NOTIFY_POLL_SECONDS)
        except asyncio.TimeoutError:
            continue


async def _initialize(ws: WebSocket, req_id: Any, params: dict[str, Any]) -> None:
    await _send_result(ws, req_id, {"server": "personal-agent-harness",
                                    "protocol": "jsonrpc/2.0-ws",
                                    "rpcVersion": 1})


async def _ping(ws: WebSocket, req_id: Any, params: dict[str, Any]) -> None:
    await _send_result(ws, req_id, {"time": time.time(), "pong": True})


_HANDLERS = {
    "initialize": _initialize,
    "chat.send": _chat_send,
    "harness.signal": _harness_signal,
    "harness.process": _harness_process,
    "harness.status": _harness_status,
    "ping": _ping,
}


@router.websocket("/ws/rpc")
async def rpc_socket(websocket: WebSocket) -> None:
    """双向 RPC 长连接：一条连接承载 chat 流 + 信号上报 + 事件推送。"""
    await websocket.accept()
    initialized = False
    last_seq = [task_queue.event_bus.latest_seq()]
    stop = asyncio.Event()
    pump = asyncio.create_task(_harness_event_pump(websocket, stop, last_seq))

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                await _send_error(websocket, None, -32700, "JSON 解析失败")
                continue
            if not isinstance(msg, dict):
                await _send_error(websocket, None, -32600, "消息必须是 JSON 对象")
                continue

            method = msg.get("method")
            req_id = msg.get("id", None)
            params = msg.get("params") or {}

            if method == "initialize":
                if initialized:
                    await _send_error(req_id, -32600, "Already initialized")
                    continue
                initialized = True
                handler = _HANDLERS["initialize"]
                await handler(websocket, req_id, params)
                continue

            if not initialized:
                await _send_error(req_id, -32600, "Not initialized（先发送 initialize）")
                continue

            handler = _HANDLERS.get(method)
            if handler is None:
                await _send_error(req_id, -32000, f"未知方法: {method}")
                continue
            await handler(websocket, req_id, params)
    except WebSocketDisconnect:
        pass
    finally:
        stop.set()
        pump.cancel()
        try:
            await pump
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
