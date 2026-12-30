"""RDM overlay with hot reload, version snapshots and compatible legacy paths."""
from __future__ import annotations

import json
import os
from copy import deepcopy
from pathlib import Path
from typing import Any

from evolution_base import BaseOverlayStore, atomic_json as _atomic_json, file_key

ROOT = Path(__file__).resolve().parent
DEFAULTS: dict[str, Any] = {
    'version': 1, 'threshold': 0.72, 'confidence_margin': 0.08,
    'semantic': {'agree_min': 0.50, 'agree_margin': 0.10, 'agree_bonus': 0.40,
                 'only_min': 0.65, 'only_margin': 0.15, 'override_max_rule': 0.72},
    'weights': {}, 'enabled_keywords': {}, 'enabled_patterns': {}, 'added_patterns': {},
}


def data_dir() -> Path:
    raw = os.getenv('RDM_DATA_DIR', '').strip()
    return Path(raw) if raw else ROOT / 'data' / 'rdm'


def _normalize(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError('RDM 配置根节点必须是 JSON 对象')
    merged = {**deepcopy(DEFAULTS), **deepcopy(value)}
    semantic = value.get('semantic', {})
    if not isinstance(semantic, dict):
        raise ValueError('semantic 必须是 JSON 对象')
    merged['semantic'] = {**DEFAULTS['semantic'], **semantic}
    for key in ('weights', 'enabled_keywords', 'enabled_patterns', 'added_patterns'):
        if not isinstance(merged.get(key), dict):
            raise ValueError(f'{key} 必须是 JSON 对象')
    threshold, margin = float(merged['threshold']), float(merged['confidence_margin'])
    if not 0 < threshold <= 1 or not 0 <= margin <= 1:
        raise ValueError('threshold/confidence_margin 超出合法范围')
    merged.update(threshold=threshold, confidence_margin=margin)
    for key, val in merged['weights'].items():
        weight = float(val)
        if not 0.1 <= weight <= 3.0:
            raise ValueError(f'规则权重超出范围：{key}')
        merged['weights'][key] = weight
    for key, patterns in merged['enabled_patterns'].items():
        if not isinstance(patterns, dict) or not all(isinstance(p, str) and isinstance(v, bool) for p, v in patterns.items()):
            raise ValueError(f'正则开关格式无效：{key}')
    return merged


class RDMStore(BaseOverlayStore):
    def active_path(self):
        explicit = os.getenv('RDM_ACTIVE_CONFIG', '').strip()
        return Path(explicit) if explicit else super().active_path()

    def read_path(self):
        path = self.active_path()
        legacy = data_dir() / 'active_rules.json'
        return legacy if not os.getenv('RDM_ACTIVE_CONFIG', '').strip() and not path.exists() and legacy.exists() else path

    def load(self):
        return self.read(self.read_path(), lambda: deepcopy(DEFAULTS),
                         lambda v: deepcopy(DEFAULTS) if v == {'base': True} else _normalize(v))

    def status(self, *, profile=None):
        return self.describe(self.load())

    def persist(self, config, *, backup=True, action='PROMOTE', note='', **details):
        previous = self.load()
        if backup and self.read_path().is_file():
            self.archive(previous)
        version = int(config.get('version', previous['version']))
        if action == 'PROMOTE' and version > int(previous['version']):
            version = max(version, max(self.versions(self.versions_dir()), default=0) + 1)
        saved = _normalize({**config, 'version': version, 'parentVersion': previous['version']})
        _atomic_json(self.active_path(), saved)
        self.audit(action, str(saved['version']), str(previous['version']), note, **details)
        return saved

    def rollback(self, version=None, *, profile=None):
        if isinstance(version, str) and version.lower() in {'base', 'none'}:
            return reset_to_base()
        with self.lock():
            current = self.load()
            choices = [row['version'] for row in list_versions() if row['version'] < int(current['version'])]
            chosen = int(version) if version is not None else max(choices, default=None)
            path = self.versions_dir() / f'v{chosen}.json'
            if chosen is None or not path.is_file() or chosen == current['version']:
                return {'rolledBack': False, 'reason': '没有匹配的历史 RDM 配置'}
            restored = json.loads(path.read_text(encoding='utf-8'))
            next_version = max([int(current['version']), *self.versions(self.versions_dir())]) + 1
            saved = self.persist({**restored, 'version': next_version, 'rollbackFrom': chosen},
                                 action='ROLLBACK', note=f'restore v{chosen}', rollback_from=chosen)
            return {'rolledBack': True, 'version': saved['version'], 'rollbackFrom': chosen}


STORE = RDMStore(data_dir)
_CACHE = STORE.cache
active_path = STORE.active_path
versions_dir = STORE.versions_dir
audit_path = STORE.audit_path
_store_lock = STORE.lock
_append_audit = STORE.audit
load_active = STORE.load
status = STORE.status
rollback = STORE.rollback


def config_key():
    return file_key(STORE.read_path())


def save_active(config, *, backup=True, action='PROMOTE', note='', source_run=''):
    with STORE.lock():
        return STORE.persist(config, backup=backup, action=action, note=note, source_run=source_run)


def list_versions():
    rows = []
    for version in reversed(STORE.versions(versions_dir())):
        path = versions_dir() / f'v{version}.json'
        try:
            _normalize(json.loads(path.read_text(encoding='utf-8')))
        except (OSError, TypeError, ValueError):
            continue
        rows.append({'version': version, 'path': str(path)})
    return rows


def reset_to_base(note=''):
    with STORE.lock():
        previous = load_active()
        if STORE.read_path().exists():
            STORE.archive(previous)
        explicit = os.getenv('RDM_ACTIVE_CONFIG', '').strip()
        if explicit or not (data_dir() / 'active_rules.json').exists():
            active_path().unlink(missing_ok=True)
        else:
            _atomic_json(active_path(), {'base': True})
        STORE.audit('ROLLBACK_TO_BASE', 'base', str(previous['version']), note or 'active overlay removed')
        return {'rolledBack': True, 'version': 'base'}
