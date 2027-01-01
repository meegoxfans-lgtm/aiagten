"""Read-only project file consultation tools for the Feishu gateway.

Scope is strictly limited to FEISHU_FS_ROOT (default: the new-agten project root),
with path traversal, hidden files, sensitive files and binary/data directories denied.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from tool_registry import tool_registry, ChatToolDefinition

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
ALLOWED_EXTENSIONS = frozenset({
    ".py", ".js", ".ts", ".jsx", ".tsx", ".md", ".json", ".yaml", ".yml",
    ".toml", ".txt", ".html", ".css", ".scss", ".sql", ".sh", ".bat", ".cmd",
    ".xml", ".ini", ".cfg", ".c", ".cpp", ".h", ".hpp", ".java", ".go",
    ".rs", ".vue", ".svelte", ".kt", ".rb", ".php",
})
DENY_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
    "data", "outputs", "dist", "build",
})
DENY_NAME_PATTERNS = (
    re.compile(r"^\.env", re.I),
    re.compile(r"\.(secret|key|pem|p12|pfx)$", re.I),
    re.compile(r"^id_(rsa|dsa|ed25519)", re.I),
    re.compile(r"\.(sqlite3?|db|bin|pyc|log|zip|tar|gz)$", re.I),
)
REDACT_PATTERNS = (
    re.compile(r"(?i)(api[_-]?key|secret|token|password|authorization)\s*[:=]\s*[\"']?[A-Za-z0-9_\-./+]{8,}"),
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"(?i)Bearer\s+[A-Za-z0-9_\-./+]{16,}"),
)
MAX_FILE_BYTES = 512 * 1024
MAX_CHARS = 12000
MAX_ENTRIES = 100
MAX_SEARCH_HITS = 20
MAX_SCAN_FILES = 300


def root_dir() -> Path:
    raw = os.getenv("FEISHU_FS_ROOT", "").strip()
    return Path(raw).resolve() if raw else DEFAULT_ROOT.resolve()


def _denied_name(name: str) -> bool:
    return any(pattern.search(name) for pattern in DENY_NAME_PATTERNS)


def _allowed_extension(name: str) -> bool:
    return Path(name).suffix.lower() in ALLOWED_EXTENSIONS


def _safe_path(relative: str) -> Path:
    if not isinstance(relative, str):
        raise ValueError("路径格式无效")
    rel = relative.strip().replace("\\", "/")
    if not rel:
        return root_dir()
    if len(rel) > 200 or rel.startswith("/") or re.match(r"^[a-zA-Z]:", rel):
        raise ValueError("只允许项目根目录内的相对路径")
    parts = [part for part in rel.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ValueError("不允许路径遍历")
    if any(part.startswith(".") or part in DENY_DIRS or _denied_name(part) for part in parts):
        raise ValueError("该目录或文件不在允许访问范围内")
    base = root_dir()
    candidate = base.joinpath(*parts).resolve()
    try:
        candidate.relative_to(base)
    except ValueError:
        raise ValueError("访问超出允许目录") from None
    # Reject symlinks that point outside the allowed root at any level.
    probe = base
    for part in parts:
        probe = probe / part
        if probe.is_symlink():
            try:
                probe.resolve().relative_to(base)
            except ValueError:
                raise ValueError("不允许通过符号链接访问外部路径") from None
    return candidate


def _redact(text: str) -> str:
    for pattern in REDACT_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


def _relative(path: Path) -> str:
    return path.relative_to(root_dir()).as_posix()


def _list_dir(relative: str) -> dict[str, Any]:
    directory = _safe_path(relative)
    if not directory.is_dir():
        return {"error": "目录不存在或不可访问"}
    entries: list[str] = []
    for item in sorted(directory.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        if item.name.startswith(".") or item.name in DENY_DIRS or _denied_name(item.name):
            continue
        if item.is_symlink():
            try:
                item.resolve().relative_to(root_dir())
            except ValueError:
                continue
        entries.append(item.name + ("/" if item.is_dir() else ""))
        if len(entries) >= MAX_ENTRIES:
            break
    return {"path": _relative(directory) or ".", "entries": entries,
            "truncated": len(entries) >= MAX_ENTRIES}


def _read_file(filename: str) -> dict[str, Any]:
    path = _safe_path(filename)
    if not path.is_file():
        return {"error": "文件不存在或不可访问"}
    if not _allowed_extension(path.name):
        return {"error": "不支持的文件类型"}
    size = path.stat().st_size
    if size > MAX_FILE_BYTES:
        return {"error": "文件超出大小限制（最大 512KB）"}
    content = _redact(path.read_text(encoding="utf-8", errors="replace"))
    truncated = len(content) > MAX_CHARS
    return {"path": _relative(path), "content": content[:MAX_CHARS], "truncated": truncated}


def _search_files(query: str, relative: str) -> dict[str, Any]:
    if not isinstance(query, str) or not query.strip() or len(query.strip()) > 100:
        return {"error": "请提供 1~100 字的搜索关键词"}
    needle = query.strip().lower()
    directory = _safe_path(relative)
    if not directory.is_dir():
        return {"error": "目录不存在或不可访问"}
    hits: list[dict[str, str]] = []
    scanned = 0
    for path in sorted(directory.rglob("*")):
        if scanned >= MAX_SCAN_FILES or len(hits) >= MAX_SEARCH_HITS:
            break
        if any(part.startswith(".") or part in DENY_DIRS for part in path.relative_to(root_dir()).parts):
            continue
        if not path.is_file() or path.is_symlink() or _denied_name(path.name) or not _allowed_extension(path.name):
            continue
        if path.stat().st_size > MAX_FILE_BYTES:
            continue
        scanned += 1
        text = _redact(path.read_text(encoding="utf-8", errors="replace"))
        low = text.lower()
        start = 0
        while len(hits) < MAX_SEARCH_HITS:
            pos = low.find(needle, start)
            if pos < 0:
                break
            snippet = text[max(0, pos - 80):pos + len(needle) + 120].replace("\n", " ")
            hits.append({"path": _relative(path), "snippet": snippet})
            start = pos + len(needle)
    return {"query": query.strip(), "hits": hits,
            "truncated": len(hits) >= MAX_SEARCH_HITS or scanned >= MAX_SCAN_FILES}


async def execute_list(args: dict[str, Any], _context: dict[str, Any]) -> dict[str, Any]:
    try:
        return _list_dir(args.get("path", ""))
    except ValueError as exc:
        return {"error": str(exc)}


async def execute_read(args: dict[str, Any], _context: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(args.get("path"), str) or not args["path"].strip():
        return {"error": "文件路径不能为空"}
    try:
        return _read_file(args["path"])
    except ValueError as exc:
        return {"error": str(exc)}


async def execute_search(args: dict[str, Any], _context: dict[str, Any]) -> dict[str, Any]:
    try:
        return _search_files(args.get("query", ""), args.get("path", ""))
    except ValueError as exc:
        return {"error": str(exc)}


def register() -> None:
    tool_registry.register(ChatToolDefinition(
        name="feishu_list_files",
        description="列出允许访问的本地项目目录内容（相对路径，仅目录与文本类文件）",
        parameters={"type": "object", "properties": {
            "path": {"type": "string", "description": "相对目录路径，留空表示项目根目录"},
        }},
        execute=execute_list,
        format_input=lambda args: f"列出目录: {args.get('path', '.')}",
        format_output=lambda r: json.dumps(r, ensure_ascii=False, default=str),
        result_is_authoritative=True,
        planning_category="information",
        keywords=["目录", "文件", "文件夹", "列表"],
    ))
    tool_registry.register(ChatToolDefinition(
        name="feishu_read_file",
        description="读取允许访问的本地项目文本文件（相对路径，只读）",
        parameters={"type": "object", "properties": {
            "path": {"type": "string", "description": "相对文件路径，例如 README.md 或 tools/feishu_local_files.py"},
        }, "required": ["path"]},
        execute=execute_read,
        format_input=lambda args: f"读取文件: {args.get('path', '')}",
        format_output=lambda r: json.dumps(r, ensure_ascii=False, default=str),
        result_is_authoritative=True,
        planning_category="information",
        keywords=["读取", "文件", "内容", "代码"],
    ))
    tool_registry.register(ChatToolDefinition(
        name="feishu_search_files",
        description="在允许访问的本地项目文本文件中按关键词检索片段（只读）",
        parameters={"type": "object", "properties": {
            "query": {"type": "string", "description": "搜索关键词"},
            "path": {"type": "string", "description": "相对目录路径，留空表示整个项目根目录"},
        }, "required": ["query"]},
        execute=execute_search,
        format_input=lambda args: f"搜索文件: {args.get('query', '')}",
        format_output=lambda r: json.dumps(r, ensure_ascii=False, default=str),
        result_is_authoritative=True,
        planning_category="information",
        keywords=["搜索", "查找", "哪个文件", "在哪"],
    ))
