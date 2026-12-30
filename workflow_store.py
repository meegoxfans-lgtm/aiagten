"""Hot-reloadable workflow definitions with atomic promotion and rollback."""
from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from workflow_engine import validate_workflow

ROOT = Path(__file__).resolve().parent
_DATA_DIR = Path(os.getenv("WORKFLOW_DATA_DIR", str(ROOT / "data" / "workflow_improve")))
_ACTIVE: dict[str, tuple[tuple[str, int, int], dict[str, Any]]] = {}


def data_dir() -> Path:
    return Path(os.getenv("WORKFLOW_DATA_DIR", str(_DATA_DIR)))


def workflows_dir() -> Path:
    return data_dir() / "workflows"


def active_path(profile: str = "balanced") -> Path:
    if profile not in {"eco", "balanced", "pro"}:
        raise ValueError("profile 必须是 eco、balanced 或 pro")
    return workflows_dir() / f"{profile}.json"


def _key(path: Path) -> tuple[str, int, int]:
    stat = path.stat()
    return str(path.resolve()), stat.st_mtime_ns, stat.st_size


def load_workflow(profile: str = "balanced") -> dict[str, Any]:
    path = active_path(profile)
    try:
        key = _key(path)
    except OSError:
        return default_workflow(profile)
    cached = _ACTIVE.get(profile)
    if cached and cached[0] == key:
        return cached[1]
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        validate_workflow(value)
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        if cached:
            return cached[1]
        if path.is_file():
            raise ValueError(f"活跃 workflow 无效且没有 last-known-good 缓存：{path}")
        return default_workflow(profile)
    _ACTIVE[profile] = (key, value)
    return value


def default_workflow(profile: str = "balanced") -> dict[str, Any]:
    # Safe single-agent baseline: callers can explicitly promote richer graphs.
    base = json.loads((ROOT / "workflow.json").read_text(encoding="utf-8"))
    return {**base, "id": f"default-{profile}", "profile": profile}


@contextmanager
def _file_lock() -> Iterator[None]:
    path = data_dir() / ".workflow-store.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0, os.SEEK_END)
            if lock.tell() == 0:
                lock.write(b"0"); lock.flush()
            lock.seek(0); msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                lock.seek(0); msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n"); stream.flush(); os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass


def promote(profile: str, workflow: dict[str, Any], *, source_run: str = "") -> dict[str, Any]:
    validate_workflow(workflow)
    path = active_path(profile)
    with _file_lock():
        current = load_workflow(profile)
        version = int(current.get("version", 1)) + 1
        versions = data_dir() / "versions" / profile
        versions.mkdir(parents=True, exist_ok=True)
        current_path = versions / f"v{int(current.get('version', 1))}.json"
        if not current_path.exists():
            _atomic_json(current_path, current)
        saved = {**workflow, "profile": profile, "version": version, "source_run": source_run}
        validate_workflow(saved)
        _atomic_json(path, saved)
        _ACTIVE.pop(profile, None)
        return saved


def rollback(profile: str, version: int | None = None) -> dict[str, Any]:
    with _file_lock():
        current = load_workflow(profile)
        root = data_dir() / "versions" / profile
        candidates: list[tuple[int, Path]] = []
        if root.is_dir():
            for path in root.glob("v*.json"):
                try:
                    candidates.append((int(path.stem[1:]), path))
                except ValueError:
                    continue
        wanted = [(v, p) for v, p in candidates if v == version] if version is not None else [(v, p) for v, p in candidates if v < int(current.get("version", 1))]
        if not wanted:
            return {"rolled_back": False, "reason": "没有匹配的历史 workflow"}
        target_version, target_path = max(wanted, key=lambda item: item[0])
        restored = json.loads(target_path.read_text(encoding="utf-8"))
        validate_workflow(restored)
        restored = {**restored, "version": int(current.get("version", 1)) + 1, "rollback_from": target_version}
        _atomic_json(active_path(profile), restored)
        _ACTIVE.pop(profile, None)
        return {"rolled_back": True, "version": restored["version"], "rollback_from": target_version}


def save_candidate(name: str, workflow: dict[str, Any]) -> Path:
    validate_workflow(workflow)
    path = data_dir() / "candidates" / f"{name}.json"
    _atomic_json(path, workflow)
    return path
