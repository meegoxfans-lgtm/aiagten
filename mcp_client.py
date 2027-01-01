"""MCP (Model Context Protocol) 客户端：stdio 子进程与远程 SSE 两种传输。

协议层只实现 JSON-RPC 工具调用子集：
initialize → notifications/initialized → tools/list → tools/call。
stdio 按官方 SDK 约定使用换行分隔 JSON；SSE 走 HTTP POST + 响应流解析。
"""

import asyncio
import json
from typing import Any

import httpx

PROTOCOL_VERSION = "2024-11-05"
CLIENT_INFO = {"name": "new-agten", "version": "0.1.0"}


class McpError(RuntimeError):
    """MCP 传输或协议错误。"""


class StdioMcpClient:
    """本地 stdio MCP Server：asyncio 子进程，换行分隔 JSON-RPC。"""

    def __init__(self, command: list[str], env: dict[str, str] | None = None, cwd: str | None = None):
        self._command = list(command)
        self._env = env
        self._cwd = cwd
        self._proc: asyncio.subprocess.Process | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._reader_task: asyncio.Task | None = None

    async def connect(self) -> None:
        import os

        env = dict(os.environ)
        if self._env:
            env.update({k: str(v) for k, v in self._env.items()})
        self._proc = await asyncio.create_subprocess_exec(
            *self._command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
            cwd=self._cwd,
        )
        self._reader_task = asyncio.create_task(self._read_loop())
        await self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": CLIENT_INFO,
        })
        await self._notify("notifications/initialized", {})

    async def _read_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                line = await self._proc.stdout.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                msg_id = msg.get("id")
                if msg_id is not None and msg_id in self._pending:
                    fut = self._pending.pop(msg_id)
                    if "error" in msg:
                        fut.set_exception(McpError(str(msg["error"].get("message", "MCP error"))))
                    else:
                        fut.set_result(msg.get("result"))
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(McpError("MCP stdio 连接已关闭"))

    async def _send(self, method: str, params: Any, msg_id: int | None = None) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if msg_id is not None:
            payload["id"] = msg_id
        self._proc.stdin.write((json.dumps(payload) + "\n").encode())
        await self._proc.stdin.drain()

    async def _request(self, method: str, params: Any) -> Any:
        loop = asyncio.get_running_loop()
        msg_id = len(self._pending) + 1
        fut: asyncio.Future = loop.create_future()
        self._pending[msg_id] = fut
        await self._send(method, params, msg_id)
        return await fut

    async def _notify(self, method: str, params: Any) -> None:
        await self._send(method, params)

    async def list_tools(self) -> list[dict[str, Any]]:
        result = await self._request("tools/list", {})
        tools = result.get("tools") if isinstance(result, dict) else None
        return tools if isinstance(tools, list) else []

    async def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        result = await self._request("tools/call", {"name": name, "arguments": args})
        if not isinstance(result, dict):
            return {"ok": False, "error": "MCP 工具返回结构无效"}
        if result.get("isError"):
            return {"ok": False, "error": "MCP 工具执行失败", "raw": result}
        text = ""
        for item in result.get("content", []) or []:
            if isinstance(item, dict) and item.get("type") == "text":
                text += str(item.get("text", ""))
        return {"ok": True, "content": text, "structured": result.get("structuredContent")}

    async def close(self) -> None:
        if self._reader_task:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
        if self._proc is not None:
            self._proc.kill()
            try:
                await self._proc.wait()
            except Exception:
                pass


class SseMcpClient:
    """远程 SSE MCP Server：HTTP POST 发请求，响应体按 SSE data 行解析。"""

    def __init__(self, url: str, headers: dict[str, str] | None = None, timeout: float = 30.0):
        self._url = url
        self._headers = {"Accept": "text/event-stream", **(headers or {})}
        self._timeout = timeout
        self._client: httpx.AsyncClient | None = None
        self._msg_id = 0

    async def connect(self) -> None:
        self._client = httpx.AsyncClient(timeout=self._timeout)
        await self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": CLIENT_INFO,
        })
        await self._request("notifications/initialized", {})

    async def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        assert self._client is not None
        headers = dict(self._headers)
        headers["Content-Type"] = "application/json"
        resp = await self._client.post(self._url, json=payload, headers=headers)
        resp.raise_for_status()
        text = (resp.text or "").strip()
        if not text:
            raise McpError("MCP SSE 响应为空")
        msg: dict[str, Any] | None = None
        if text.startswith("{"):
            msg = json.loads(text)
        else:
            for line in text.splitlines():
                if line.startswith("data: "):
                    msg = json.loads(line[6:])
                    break
        if msg is None:
            raise McpError("MCP SSE 响应缺少 data 事件")
        if "error" in msg:
            raise McpError(str(msg["error"].get("message", "MCP error")))
        return msg

    async def _request(self, method: str, params: Any) -> Any:
        self._msg_id += 1
        msg = await self._post({"jsonrpc": "2.0", "id": self._msg_id, "method": method, "params": params})
        return msg.get("result")

    async def list_tools(self) -> list[dict[str, Any]]:
        result = await self._request("tools/list", {})
        tools = result.get("tools") if isinstance(result, dict) else None
        return tools if isinstance(tools, list) else []

    async def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        result = await self._request("tools/call", {"name": name, "arguments": args})
        if not isinstance(result, dict):
            return {"ok": False, "error": "MCP 工具返回结构无效"}
        if result.get("isError"):
            return {"ok": False, "error": "MCP 工具执行失败", "raw": result}
        text = ""
        for item in result.get("content", []) or []:
            if isinstance(item, dict) and item.get("type") == "text":
                text += str(item.get("text", ""))
        return {"ok": True, "content": text, "structured": result.get("structuredContent")}

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
