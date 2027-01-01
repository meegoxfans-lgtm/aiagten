"""Offline validation of read-only Feishu local file consultation tools."""

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tools
from tools import feishu_local_files as flf
from tool_registry import tool_registry


def run(name, args):
    return json.loads(asyncio.run(tool_registry.execute(name, args)))


class FeishuLocalFilesTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))
        self.root = Path(tmp)
        (self.root / "README.md").write_text("# 项目说明\n飞书网关入口\n", encoding="utf-8")
        (self.root / "tools").mkdir()
        (self.root / "tools" / "demo.py").write_text("def hello():\n    return 'FEISHU_MARKER'\n", encoding="utf-8")
        (self.root / ".env").write_text("FEISHU_APP_SECRET=sk-abcdefghijklmnopqrstuvwxyz\n", encoding="utf-8")
        (self.root / "data").mkdir()
        (self.root / "data" / "tasks.sqlite3").write_bytes(b"sqlite-data")
        (self.root / "node_modules").mkdir()
        (self.root / "node_modules" / "index.js").write_text("console.log(1)", encoding="utf-8")
        (self.root / "key.pem").write_text("PRIVATE KEY", encoding="utf-8")
        (self.root / "image.bin").write_bytes(b"\x00\x01")
        (self.root / "big.txt").write_text("x" * (flf.MAX_FILE_BYTES + 10), encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {"FEISHU_FS_ROOT": str(self.root)}))

    def test_list_read_and_search(self):
        listed = run("feishu_list_files", {})
        self.assertIn("README.md", listed["entries"])
        self.assertIn("tools/", listed["entries"])
        for denied in (".env", "data/", "node_modules/", "key.pem", "image.bin"):
            self.assertNotIn(denied, listed["entries"])
        sub = run("feishu_list_files", {"path": "tools"})
        self.assertEqual(sub["entries"], ["demo.py"])

        read = run("feishu_read_file", {"path": "tools/demo.py"})
        self.assertEqual(read["path"], "tools/demo.py")
        self.assertIn("FEISHU_MARKER", read["content"])

        found = run("feishu_search_files", {"query": "FEISHU_MARKER"})
        self.assertEqual(len(found["hits"]), 1)
        self.assertEqual(found["hits"][0]["path"], "tools/demo.py")

    def test_denies_traversal_absolute_hidden_sensitive_and_binary(self):
        denied_paths = (
            "../outside.txt", "tools/../../outside.txt", "/etc/passwd",
            "C:/Windows/win.ini", ".env", ".git/config", ".env.local",
            "data/tasks.sqlite3", "node_modules/index.js", "key.pem",
            "image.bin", "big.txt", "tools\\..\\.env",
        )
        for path in denied_paths:
            with self.subTest(path=path):
                result = run("feishu_read_file", {"path": path})
                self.assertIn("error", result)
        for path in ("..", ".env", "data", "node_modules", "/abs"):
            with self.subTest(list_path=path):
                result = run("feishu_list_files", {"path": path})
                self.assertIn("error", result)

    def test_redacts_secrets_in_content_and_snippets(self):
        (self.root / "notes.txt").write_text(
            "api_key = sk-1234567890abcdef1234\nAuthorization: Bearer abcdefghijklmnopqrst\n",
            encoding="utf-8",
        )
        read = run("feishu_read_file", {"path": "notes.txt"})
        self.assertNotIn("sk-1234567890abcdef1234", read["content"])
        self.assertIn("[REDACTED]", read["content"])
        found = run("feishu_search_files", {"query": "sk-1234567890"})
        self.assertEqual(found["hits"], [])

    def test_symlink_outside_root_denied(self):
        outside = self.root.parent / "feishu_local_files_outside.txt"
        outside.write_text("secret", encoding="utf-8")
        try:
            (self.root / "link.txt").symlink_to(outside)
        except OSError:
            self.skipTest("当前环境不允许创建符号链接")
        result = run("feishu_read_file", {"path": "link.txt"})
        self.assertIn("error", result)

    def test_skill_tool_names_follow_feature_flag(self):
        with patch.dict(os.environ, {"FEISHU_FS_ENABLED": "0"}):
            off = tools._feishu_chat_skill()
        self.assertFalse(any(name.startswith("feishu_") for name in off.tool_names))
        with patch.dict(os.environ, {"FEISHU_FS_ENABLED": "1"}):
            on = tools._feishu_chat_skill()
        self.assertTrue({"feishu_list_files", "feishu_read_file", "feishu_search_files"} <= set(on.tool_names))
        self.assertIn("只读查询本机项目目录", on.system_prompt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
