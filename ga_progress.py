"""受控自我改进闭环的实时进度发布器。

把进度原子写到两处：
- data/self_improve/progress.json：供程序/API 读取
- static/ga-progress-data.js：window.GA_PROGRESS = {...}，供进度面板以
  <script src="...?t=时间戳"> 方式自动刷新（file:// 与 http:// 均无需 CORS）

写盘做节流（默认 0.4s），并吞掉所有异常，绝不干扰进化主链路。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
STATE_DIR = Path(os.getenv("SELF_IMPROVE_DIR", str(ROOT / "data" / "self_improve")))
JSON_PATH = STATE_DIR / "progress.json"
JS_PATH = ROOT / "static" / "ga-progress-data.js"

_LOCK = threading.Lock()
_STATE: dict[str, Any] = {}
_LAST_WRITE = 0.0
_MIN_INTERVAL = 0.4


def _now() -> float:
    return time.time()


def init(config: dict[str, Any], phase: str = "init", phase_label: str = "初始化") -> None:
    """开始一轮新闭环，重置状态。"""
    global _STATE, _LAST_WRITE
    with _LOCK:
        _STATE = {
            "sessionId": time.strftime("%Y%m%d-%H%M%S"),
            "phase": phase,
            "phaseLabel": phase_label,
            "startedAt": _now(),
            "updatedAt": _now(),
            "config": dict(config),
            "progress": {
                "generation": 0,
                "generations": int(config.get("gen", 0)),
                "evaluatedChromosomes": 0,
                "uniqueChromosomes": 0,
                "modelCalls": 0,
                "modelErrors": 0,
                "cases": int(config.get("cases", 0)),
                "estimatedCalls": 0,
                "pct": 0,
            },
            "history": [],
            "best": None,
            "gate": None,
            "result": None,
            "log": [],
        }
        _LAST_WRITE = 0.0
        _flush(force=True)
        _LAST_WRITE = 0.0  # 允许紧随其后的首次 update 立即落盘


def log(text: str) -> None:
    with _LOCK:
        entry = {"at": time.strftime("%H:%M:%S"), "text": str(text)}
        _STATE.setdefault("log", []).append(entry)
        _STATE["log"] = _STATE["log"][-60:]
        _flush(force=True)


def update(phase: str | None = None, phase_label: str | None = None,
           progress: dict[str, Any] | None = None,
           history: list[dict[str, Any]] | None = None,
           best: dict[str, Any] | None = None,
           gate: dict[str, Any] | None = None,
           result: dict[str, Any] | None = None,
           log_text: str | None = None,
           force: bool = False) -> None:
    """增量更新状态，非强制时按 _MIN_INTERVAL 节流。"""
    with _LOCK:
        if not _STATE:
            return
        if phase is not None:
            _STATE["phase"] = phase
        if phase_label is not None:
            _STATE["phaseLabel"] = phase_label
        if progress:
            _STATE.setdefault("progress", {}).update(progress)
        if history is not None:
            _STATE["history"] = history
        if best is not None:
            _STATE["best"] = best
        if gate is not None:
            _STATE["gate"] = gate
        if result is not None:
            _STATE["result"] = result
        if log_text:
            _STATE.setdefault("log", []).append(
                {"at": time.strftime("%H:%M:%S"), "text": str(log_text)}
            )
            _STATE["log"] = _STATE["log"][-60:]
        p = _STATE.get("progress") or {}
        if "pct" not in p:
            calls = int(p.get("modelCalls") or 0)
            est = int(p.get("estimatedCalls") or 0)
            p["pct"] = min(99, round(calls * 100 / est, 1)) if est > 0 else 0
        p["elapsedSec"] = round(_now() - float(_STATE.get("startedAt", _now())), 1)
        _STATE["updatedAt"] = _now()
        _flush(force=force)


def note_model_case(total_calls: int, error: bool = False) -> None:
    """Evaluator 每评估完一道题调用一次，同步真实模型调用计数。"""
    with _LOCK:
        if not _STATE:
            return
        p = _STATE.setdefault("progress", {})
        p["modelCalls"] = int(total_calls)
        if error:
            p["modelErrors"] = int(p.get("modelErrors") or 0) + 1
        _STATE["updatedAt"] = _now()
        _flush(force=False)


def _flush(force: bool = False) -> None:
    global _LAST_WRITE
    now = _now()
    if not force and now - _LAST_WRITE < _MIN_INTERVAL:
        return
    _LAST_WRITE = now
    payload = dict(_STATE)
    payload["updatedAt"] = now
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = JSON_PATH.with_suffix(".json.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, JSON_PATH)
        JS_PATH.parent.mkdir(parents=True, exist_ok=True)
        js_tmp = JS_PATH.with_suffix(".js.tmp")
        js_tmp.write_text("window.GA_PROGRESS = " + text + ";\n", encoding="utf-8")
        os.replace(js_tmp, JS_PATH)
    except Exception:
        pass  # 进度写盘失败绝不影响进化主流程
