"""声明式 MCP Server 挂载器。

配置文件 data/mcp_servers.json（可用 MCP_SERVERS_PATH 覆盖）::

    {"servers": [
        {"name": "filesystem", "transport": "stdio",
         "command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "D:/data"],
         "rdmWhitelist": false},
        {"name": "weather", "transport": "sse", "url": "https://example.com/mcp",
         "rdmWhitelist": true}
    ]}

- 新增服务只改 JSON，不动业务代码；
- 工具自动注册为 mcp_<服务名>_<工具名>，与本地工具命名空间隔离；
- 默认归入系统 2（LLM 编排），RDM 确定性路径不接管未知外部工具；
- 服务级 rdmWhitelist=true 可把该服务全部工具加入 RDM 白名单。
"""

import asyncio
import json
import logging
import os
import re
from typing import Any

from mcp_client import McpError, SseMcpClient, StdioMcpClient
from tool_registry import ChatToolDefinition, tool_registry

logger = logging.getLogger("mcp_loader")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.getenv("MCP_SERVERS_PATH", os.path.join(BASE_DIR, "data", "mcp_servers.json"))

_rdm_tools: set[str] = set()
_clients: dict[str, Any] = {}


def load_config() -> dict[str, Any]:
    """读取配置；缺失或损坏时返回空配置，不让启动失败。"""
    if not os.path.isfile(CONFIG_PATH):
        return {"servers": []}
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            cfg = json.load(fh)
        if isinstance(cfg, dict):
            return cfg
    except Exception as exc:
        logger.warning("MCP 配置读取失败：%s", exc)
    return {"servers": []}


def _prefixed(server: str, name: str) -> str:
    raw = re.sub(r"[^A-Za-z0-9_]", "_", f"mcp_{server}_{name}")
    return raw[:120] or "mcp_tool"


def _convert_tool(server: str, tool: dict[str, Any]) -> tuple[ChatToolDefinition, str]:
    raw_name = str(tool.get("name", "")).strip()
    schema = tool.get("inputSchema")
    if not isinstance(schema, dict):
        schema = {}
    schema = dict(schema)
    schema.setdefault("type", "object")
    if not isinstance(schema.get("properties"), dict):
        schema["properties"] = {}

    async def execute(args: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        client = _clients.get(server)
        if client is None:
            return {"ok": False, "error": f"MCP 服务 {server} 未连接"}
        try:
            return await client.call_tool(raw_name, args or {})
        except McpError as exc:
            return {"ok": False, "error": str(exc)}

    definition = ChatToolDefinition(
        name=_prefixed(server, raw_name),
        description=str(tool.get("description", ""))[:1500],
        parameters=schema,
        execute=execute,
        format_input=lambda a, _n=raw_name: f"MCP 调用: {_n}",
        format_output=lambda r: json.dumps(r, ensure_ascii=False, default=str),
        planning_category="information",
        decision_weight=0.6,
        keywords=[str(tool.get("description", ""))[:60]],
    )
    return definition, raw_name


async def _connect(server_cfg: dict[str, Any]) -> Any:
    transport = str(server_cfg.get("transport") or ("sse" if server_cfg.get("url") else "stdio")).lower()
    if transport == "sse":
        url = str(server_cfg.get("url", "")).strip()
        if not url:
            raise ValueError("SSE 服务需要 url")
        client = SseMcpClient(url, headers=server_cfg.get("headers"), timeout=float(server_cfg.get("timeout", 30)))
    else:
        command = str(server_cfg.get("command", "")).strip()
        if not command:
            raise ValueError("stdio 服务需要 command")
        args = server_cfg.get("args") or []
        if not isinstance(args, list):
            args = []
        client = StdioMcpClient(
            [command, *[str(a) for a in args]],
            env=server_cfg.get("env"),
            cwd=server_cfg.get("cwd"),
        )
    await asyncio.wait_for(client.connect(), timeout=float(server_cfg.get("connectTimeout", 30)))
    return client


async def load_mcp_tools() -> dict[str, Any]:
    """挂载配置中启用的 MCP 服务；单个服务失败不影响其他服务与主流程。"""
    summary: dict[str, Any] = {"servers": [], "tools": 0, "rdmTools": 0}
    for server_cfg in load_config().get("servers", []):
        if not isinstance(server_cfg, dict) or not server_cfg.get("enabled", True):
            continue
        server = str(server_cfg.get("name", "")).strip() or "server"
        try:
            client = await _connect(server_cfg)
            tools = await client.list_tools()
            registered = 0
            for tool in tools:
                if not isinstance(tool, dict):
                    continue
                definition, _raw = _convert_tool(server, tool)
                tool_registry.register(definition)
                registered += 1
                if server_cfg.get("rdmWhitelist"):
                    _rdm_tools.add(definition.name)
            _clients[server] = client
            summary["servers"].append({"name": server, "tools": registered, "status": "ok"})
            summary["tools"] += registered
            summary["rdmTools"] += sum(1 for t in tools if server_cfg.get("rdmWhitelist"))
            logger.info("MCP 服务 %s 已挂载 %d 个工具", server, registered)
        except Exception as exc:
            summary["servers"].append({"name": server, "tools": 0, "status": f"failed: {exc}"})
            logger.warning("MCP 服务 %s 挂载失败：%s", server, exc)
    return summary


def rdm_tool_names() -> set[str]:
    """返回配置为 rdmWhitelist 的 MCP 工具全名集合。"""
    return set(_rdm_tools)


async def shutdown() -> None:
    for client in list(_clients.values()):
        try:
            await client.close()
        except Exception:
            pass
    _clients.clear()
    _rdm_tools.clear()
