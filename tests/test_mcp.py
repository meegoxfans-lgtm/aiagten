"""MCP 声明式挂载离线测试：本地 fake stdio server 验证配置、命名空间、schema 转换与调用。"""

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import asyncio
import json
import os
import sys
import tempfile




FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {name}" + (f" -- {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


FAKE_SERVER = """
import sys, json
def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
    sys.stdout.flush()
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        msg = json.loads(line)
    except Exception:
        continue
    method = msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": "2024-11-05", "capabilities": {}}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": [
            {"name": "echo", "description": "回显输入", "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
            {"name": "add", "description": "两数相加", "inputSchema": {"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}}}},
        ]}})
    elif method == "tools/call":
        args = (msg.get("params") or {}).get("arguments") or {}
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"content": [{"type": "text", "text": f"echo:{args.get('text', '')}"}]}})
"""


async def main() -> None:
    import mcp_loader
    import tools  # noqa: F401  触发内置工具注册
    from tool_registry import tool_registry

    with tempfile.TemporaryDirectory() as tmp:
        config = {
            "servers": [
                {
                    "name": "fake",
                    "transport": "stdio",
                    "command": sys.executable,
                    "args": ["-c", FAKE_SERVER],
                    "rdmWhitelist": True,
                }
            ]
        }
        cfg_path = os.path.join(tmp, "mcp_servers.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(config, fh)
        old_path = mcp_loader.CONFIG_PATH
        mcp_loader.CONFIG_PATH = cfg_path
        try:
            summary = await mcp_loader.load_mcp_tools()
            check("挂载报告状态 ok", summary["servers"][0]["status"] == "ok", str(summary))
            check("注册 2 个工具", summary["tools"] == 2, str(summary))

            echo = tool_registry.get("mcp_fake_echo")
            check("工具前缀 mcp_fake_echo", echo is not None)
            check("工具名非法字符被清洗", echo is not None and echo.name == "mcp_fake_echo")
            check("schema 转换保留 properties",
                  echo is not None and echo.parameters.get("properties", {}).get("text", {}).get("type") == "string")
            check("白名单生效", "mcp_fake_echo" in mcp_loader.rdm_tool_names())

            result = await echo.execute({"text": "hello"}, {})
            check("工具调用回显", result.get("content") == "echo:hello", str(result))

            bad = tool_registry.get("calculator")
            check("本地工具未被覆盖", bad is not None and bad.name == "calculator")

            # 配置缺失时返回空配置，不抛异常
            mcp_loader.CONFIG_PATH = os.path.join(tmp, "missing.json")
            check("配置缺失返回空配置", mcp_loader.load_config() == {"servers": []})
        finally:
            mcp_loader.CONFIG_PATH = old_path
            await mcp_loader.shutdown()

    total = 9
    print(f"\n结果: {total - len(FAILURES)}/{total} 通过" if FAILURES else "\n结果: 全部通过")
    sys.exit(1 if FAILURES else 0)


if __name__ == "__main__":
    asyncio.run(main())
