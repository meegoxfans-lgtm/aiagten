"""Shared on-disk primitives for hot-reloadable evolution overlays."""
from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, Callable


def file_key(path: Path):
    try:
        stat = path.stat()
        return str(path.resolve()), stat.st_mtime_ns, stat.st_size
    except FileNotFoundError:
        return str(path.resolve()), None, None


def atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


@contextmanager
def file_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as stream:
        if os.name == 'nt':
            import msvcrt
            stream.seek(0, os.SEEK_END)
            if not stream.tell():
                stream.write(b'0'); stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == 'nt':
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


_held_overlay_locks = ContextVar('held_overlay_locks', default=frozenset())


@contextmanager
def lock_overlays(stores):
    """Hold store locks for a batch, including calls delegated via asyncio.to_thread."""
    from contextlib import ExitStack

    paths = {store.lock_path() for store in stores}
    with ExitStack() as stack:
        for path in sorted(paths):
            stack.enter_context(file_lock(path))
        token = _held_overlay_locks.set(_held_overlay_locks.get() | paths)
        try:
            yield
        finally:
            _held_overlay_locks.reset(token)


class BaseOverlayStore:
    def __init__(self, directory: Callable[[], Path]):
        self.directory = directory
        self.cache = {}

    def active_path(self) -> Path:
        return self.directory() / 'active_overlay.json'

    def versions_dir(self) -> Path:
        return self.directory() / 'versions'

    def audit_path(self) -> Path:
        return self.directory() / 'audit.jsonl'

    def lock_path(self) -> Path:
        return (self.directory() / '.overlay.lock').resolve()

    def lock(self):
        path = self.lock_path()
        return nullcontext() if path in _held_overlay_locks.get() else file_lock(path)

    def read(self, path: Path, default: Callable, normalize: Callable = lambda v: v, *, strict: bool = False):
        key = file_key(path)
        if key[1] is None:
            self.cache.pop(key[0], None)
            return default()
        cached = self.cache.get(key[0])
        if cached and cached[0] == key:
            return cached[1]
        try:
            value = normalize(json.loads(path.read_text(encoding='utf-8')))
        except (OSError, ValueError, TypeError):
            if cached:
                return cached[1]
            if strict:
                raise
            return default()
        self.cache[key[0]] = key, value
        return value

    def archive(self, value: dict, directory: Path | None = None) -> None:
        path = (directory or self.versions_dir()) / f'v{int(value["version"])}.json'
        if not path.exists():
            atomic_json(path, value)

    @staticmethod
    def versions(directory: Path) -> list[int]:
        return sorted(int(path.stem[1:]) for path in directory.glob('v*.json') if path.stem[1:].isdigit())

    def audit(self, action: str, target: Any, previous: Any, note: str = '', **details) -> None:
        path = self.audit_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        row = dict(timestamp=datetime.now().astimezone().isoformat(timespec='seconds'), action=action,
                   **{'from': previous, 'to': target}, note=note, **details)
        with path.open('a', encoding='utf-8', newline='\n') as stream:
            stream.write(json.dumps(row, ensure_ascii=False, default=str) + '\n')
            stream.flush()
            os.fsync(stream.fileno())

    def last_change(self, *, profile: str | None = None):
        try:
            with self.audit_path().open(encoding='utf-8') as stream:
                last = None
                for line in stream:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if row.get('action') in {'PROMOTE', 'ROLLBACK', 'ROLLBACK_TO_BASE'} and (profile is None or profile in row.get('profiles', [])):
                        last = row
                return last
        except FileNotFoundError:
            return None

    def status(self, *, profile: str | None = None) -> dict:
        raise NotImplementedError

    def rollback(self, version: int | str | None = None, *, profile: str | None = None) -> dict:
        raise NotImplementedError

    def describe(self, value: dict, *, profile: str | None = None) -> dict:
        return {'version': value.get('version'), 'parent': value.get('parentVersion'),
                'lastChange': self.last_change(profile=profile)}
