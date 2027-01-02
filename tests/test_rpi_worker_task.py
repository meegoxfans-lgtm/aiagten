"""RPI 假完成回归测试：Mock/空产物不得标记 COMPLETED，模型配置跟随 active_model.json。"""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import rpi_worker_task as rpi
from worker import PermanentTaskError


class FakeCtx:
    def __init__(self, payload, task_id="rpi-test"):
        self.task_id = task_id
        self.payload = payload
        self._ckpt = {}
        self.progress_log = []

    def load_checkpoint(self):
        return dict(self._ckpt)

    def checkpoint(self, patch, msg=""):
        self._ckpt.update(patch)
        return dict(self._ckpt)

    def progress(self, percent, msg=""):
        self.progress_log.append((percent, msg))

    def check_cancelled(self):
        return None


def test_model_config_follows_active_model(monkeypatch, tmp_path):
    active = tmp_path / "active_model.json"
    active.write_text(json.dumps({"provider": "cloud"}), encoding="utf-8")
    monkeypatch.setattr(rpi, "_ACTIVE_MODEL_PATH", active)
    cfg = rpi._model_config()
    assert cfg["model"] == "sensenova-6.8-flash-lite"
    assert cfg["api_base"] == "https://token.sensenova.cn/v1"
    assert not str(cfg["api_key"]).startswith("sk-local")

    active.write_text(json.dumps({"provider": "local"}), encoding="utf-8")
    local_cfg = rpi._model_config()
    assert local_cfg["api_key"] == "sk-local-llama"
    assert local_cfg["disable_thinking"] is True


def test_ensure_not_mock_rejects_mock_and_empty(monkeypatch):
    monkeypatch.delenv("RPI_ALLOW_MOCK", raising=False)
    with pytest.raises(PermanentTaskError, match="Research"):
        rpi._ensure_not_mock("[Mock 产物] 未配置可用模型", "Research")
    with pytest.raises(PermanentTaskError, match="Plan"):
        rpi._ensure_not_mock("", "Plan")
    assert rpi._ensure_not_mock("真实研究简报", "Research") == "真实研究简报"

    monkeypatch.setenv("RPI_ALLOW_MOCK", "1")
    assert rpi._ensure_not_mock("[Mock 产物] 空跑", "Plan").startswith("[Mock 产物]")


def test_call_llm_step_with_placeholder_key_returns_mock(monkeypatch):
    monkeypatch.setattr(rpi, "_model_config", lambda: {
        "api_base": "https://example.invalid/v1",
        "api_key": "sk-local-llama",
        "model": "MiniCPM5-2B",
    })
    out = asyncio.run(rpi._call_llm_step("sys", "usr", [], task_id="rpi-test"))
    assert out.startswith(rpi.MOCK_PREFIX)


@pytest.mark.parametrize("stage", ["Research", "Plan", "Implement"])
def test_rpi_stage_mock_never_completes(monkeypatch, stage):
    monkeypatch.delenv("RPI_ALLOW_MOCK", raising=False)
    docs = {
        "Research": "真实研究简报",
        "Plan": "真实实施计划",
        "Implement": "真实实施报告",
    }
    docs[stage] = "[Mock 产物] API 不可用（ConnectError），未执行任何修改"

    async def fake_llm(system_prompt, user_prompt, allowed_tools, *, task_id=""):
        if "Research 研究阶段" in system_prompt:
            return docs["Research"]
        if "Plan 规划阶段" in system_prompt:
            return docs["Plan"]
        return docs["Implement"]

    monkeypatch.setattr(rpi, "_call_llm_step", fake_llm)
    ctx = FakeCtx({"goal": "增加一个语言包", "auto_approve": True})
    with pytest.raises(PermanentTaskError, match=stage):
        asyncio.run(rpi.execute_rpi_background_task(ctx))
    # 失败阶段产物不得写入 checkpoint
    key = {"Research": "research_doc", "Plan": "plan_doc", "Implement": "impl_report"}[stage]
    if key in ctx._ckpt:
        assert not str(ctx._ckpt[key]).startswith(rpi.MOCK_PREFIX)


def test_rpi_tool_names_are_registered():
    import tools  # noqa: F401  触发工具注册
    from tool_registry import tool_registry

    research = tool_registry.get_openai_tool_specs(rpi._READONLY_TOOLS)
    implement = tool_registry.get_openai_tool_specs(rpi._READONLY_TOOLS + ["write_file", "file_edit"])
    assert {s["function"]["name"] for s in research} == set(rpi._READONLY_TOOLS)
    assert {"write_file", "file_edit"}.issubset({s["function"]["name"] for s in implement})


def test_call_llm_step_rejects_unregistered_tools(monkeypatch):
    monkeypatch.setattr(rpi, "_model_config", lambda: {
        "api_base": "https://token.sensenova.cn/v1",
        "api_key": "sk-zqEnusOQ6gPEFjwFiKhElIXcRbn8Gqjt",
        "model": "sensenova-6.8-flash-lite",
    })
    out = asyncio.run(rpi._call_llm_step("sys", "usr", ["nonexistent_tool"], task_id="rpi-test"))
    assert out.startswith(rpi.MOCK_PREFIX)


def test_file_write_tools(monkeypatch, tmp_path):
    import tools.file_write as fw

    monkeypatch.setattr(fw, "ROOT", tmp_path.resolve())
    created = asyncio.run(fw.execute_write_file({"path": "demo.txt", "content": "hello\n"}))
    assert created["ok"] is True and created["created"] is True
    edited = asyncio.run(fw.execute_file_edit(
        {"path": "demo.txt", "old_text": "hello", "new_text": "world"}))
    assert edited["ok"] is True
    assert (tmp_path / "demo.txt").read_text(encoding="utf-8") == "world\n"

    for bad in ("../escape.txt", "C:/Windows/x.txt", ".env", "data/tasks.sqlite3", "a/b.png"):
        with pytest.raises(ValueError):
            asyncio.run(fw.execute_write_file({"path": bad, "content": "x"}))


def test_rpi_real_docs_complete(monkeypatch):
    monkeypatch.delenv("RPI_ALLOW_MOCK", raising=False)

    async def fake_llm(system_prompt, user_prompt, allowed_tools, *, task_id=""):
        assert task_id == "rpi-test"
        if "Research 研究阶段" in system_prompt:
            return "真实研究简报"
        if "Plan 规划阶段" in system_prompt:
            return "真实实施计划"
        return "真实实施报告"

    monkeypatch.setattr(rpi, "_call_llm_step", fake_llm)
    ctx = FakeCtx({"goal": "增加一个语言包", "auto_approve": True})
    result = asyncio.run(rpi.execute_rpi_background_task(ctx))
    assert result["status"] == "completed"
    assert result["research_doc"] == "真实研究简报"
    assert result["plan_doc"] == "真实实施计划"
    assert result["impl_report"] == "真实实施报告"


class _FakeResp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._body


class _FakeClient:
    def __init__(self, seq):
        self.seq = list(seq)
        self.calls = 0

    async def post(self, *args, **kwargs):
        self.calls += 1
        return self.seq.pop(0)


def test_retry_on_429_then_success():
    client = _FakeClient([_FakeResp(429), _FakeResp(503), _FakeResp(200, {"ok": True})])
    resp = asyncio.run(rpi._post_with_retry(client, "http://x", {}, {}, retries=3, backoff=0))
    assert resp.status_code == 200
    assert client.calls == 3


def test_non_retryable_400_raises_immediately():
    client = _FakeClient([_FakeResp(400)])
    with pytest.raises(RuntimeError, match="HTTP 400"):
        asyncio.run(rpi._post_with_retry(client, "http://x", {}, {}, retries=3, backoff=0))
    assert client.calls == 1
