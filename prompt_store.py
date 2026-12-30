"""Behavior preference overlay and compatibility adapter for the Prompt loop."""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any

from evolution_base import BaseOverlayStore, atomic_json

ROOT = Path(__file__).resolve().parent
DEFAULT_SKILLS = ('utility-skill', 'reader-skill')
_LAYER_HEADER = '\n\n## 行为偏好层（v{version}，自动优化，可回滚）\n'


def data_dir() -> Path:
    raw = os.environ.get('SELF_IMPROVE_DIR', '').strip()
    return Path(raw) if raw else ROOT / 'data' / 'self_improve'


def _empty_store():
    return {'activeVersion': None, 'versions': {}, 'history': []}


def _normalize(value):
    if not isinstance(value, dict):
        raise ValueError('无效的 Prompt 版本仓库')
    data = {**_empty_store(), **value}
    if not isinstance(data['versions'], dict) or not isinstance(data['history'], list):
        raise ValueError('无效的 Prompt 版本或历史')
    return data


class PromptStore(BaseOverlayStore):
    def load(self):
        path = self.active_path()
        if not path.exists():
            path = data_dir() / 'prompt_versions.json'
        return self.read(path, _empty_store, _normalize)

    def save(self, store):
        previous = self.load()
        if len(store['history']) <= len(previous['history']) or store['history'][:-1] != previous['history']:
            raise ValueError('Prompt 版本已被其他进程更新，请重试')
        for entry in store['versions'].values():
            self.archive(entry)
        atomic_json(self.active_path(), store)
        if len(store['history']) > len(previous['history']):
            row = store['history'][-1]
            action = {'promote': 'PROMOTE', 'rollback': 'ROLLBACK'}.get(row['action'], row['action'].upper())
            self.audit(action, store['activeVersion'], previous['activeVersion'], row.get('note', ''))

    def active(self):
        store = self.load()
        return store['versions'].get(str(store['activeVersion']))

    def status(self, *, profile=None):
        store = self.load()
        version = store['activeVersion']
        value = store['versions'].get(str(version)) or {}
        result = self.describe(value)
        promotions = [row for row in store['history'] if row.get('action') == 'promote' and row.get('version') == version]
        if result['parent'] is None and promotions:
            result['parent'] = promotions[-1].get('fromVersion')
        if result['lastChange'] is None:
            changes = [row for row in store['history'] if row.get('action') in ('promote', 'rollback')]
            if changes:
                row = changes[-1]
                result['lastChange'] = {'timestamp': row.get('at'), 'action': row['action'].upper()}
        return result

    def rollback(self, version=None, *, profile=None):
        with self.lock():
            store = load_store()
            current = store['activeVersion']
            if current is None:
                raise ValueError('当前没有生效版本，无法回滚')
            versions = store['versions']
            if version is None:
                older = [int(v) for v in versions if int(v) < int(current)]
                if not older:
                    raise ValueError('没有更早的版本可回滚；要停用当前版本请用 rollback --to none')
                selected = max(older)
            elif isinstance(version, str) and version.strip().lower() in ('none', 'base', '0'):
                selected = None
            else:
                selected = int(version)
            if selected == current:
                raise ValueError('目标版本就是当前生效版本')
            if selected is not None and str(selected) not in versions:
                raise ValueError(f'版本 {selected} 不存在')
            entry = versions.get(str(selected), {'version': None, 'fingerprint': None})
            store['activeVersion'] = selected
            store['history'].append({'at': datetime.now().astimezone().isoformat(timespec='seconds'), 'action': 'rollback',
                                     'fromVersion': current, 'toVersion': selected, 'fingerprint': entry.get('fingerprint')})
            self.save(store)
            return dict(entry)


STORE = PromptStore(data_dir)
_CACHE = STORE.cache
status = STORE.status
rollback = STORE.rollback


def store_path() -> Path:
    return STORE.active_path()


def load_store() -> dict[str, Any]:
    # Callers edit the returned compatibility view before committing it.
    from copy import deepcopy
    return deepcopy(STORE.load())


def save_store(store: dict[str, Any]) -> None:
    with STORE.lock():
        STORE.save(store)


def get_active() -> dict[str, Any] | None:
    return STORE.active()


def get_active_version() -> int | None:
    active = get_active()
    return int(active['version']) if active else None


def get_active_prompt() -> str | None:
    prompt = (get_active() or {}).get('prompt')
    return prompt if isinstance(prompt, str) and prompt.strip() else None


def compose_system_prompt(skill_id: str, base_prompt: str) -> str:
    active = get_active()
    if not active or skill_id not in (active.get('skills') or DEFAULT_SKILLS):
        return base_prompt
    layer = active.get('prompt')
    if not isinstance(layer, str) or not layer.strip():
        return base_prompt
    return base_prompt + _LAYER_HEADER.format(version=active.get('version', '?')) + layer.strip()
