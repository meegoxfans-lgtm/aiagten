"""Atomic multi-profile workflow overlays; legacy per-profile files are read-only fallbacks."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from evolution_base import BaseOverlayStore, atomic_json
from workflow_engine import validate_workflow

ROOT = Path(__file__).resolve().parent
PROFILES = ('eco', 'balanced', 'pro')


def data_dir() -> Path:
    return Path(os.getenv('WORKFLOW_DATA_DIR', str(ROOT / 'data' / 'workflow_improve')))


def workflows_dir() -> Path:
    return data_dir() / 'workflows'


def check_profile(profile: str) -> str:
    if profile not in PROFILES:
        raise ValueError('profile 必须是 eco、balanced 或 pro')
    return profile


def default_workflow(profile: str = 'balanced') -> dict[str, Any]:
    base = json.loads((ROOT / 'workflow.json').read_text(encoding='utf-8'))
    return {**base, 'id': f'default-{profile}', 'profile': profile, 'version': int(base.get('version', 1))}


def _validated(value):
    validate_workflow(value)
    return value


def _bundle(value):
    if not isinstance(value, dict) or not set(value).issubset(PROFILES):
        raise ValueError('无效的 workflow 档位清单')
    return {profile: _validated(flow) for profile, flow in value.items()}


class WorkflowStore(BaseOverlayStore):
    def load(self, profile):
        check_profile(profile)
        bundle = self.read(self.active_path(), dict, _bundle, strict=True)
        if profile in bundle:
            return bundle[profile]
        return self.read(self.directory() / 'workflows' / f'{profile}.json', lambda: default_workflow(profile), _validated, strict=True)

    def publish(self, candidates, *, source_run='', expected=None, action='PROMOTE', metadata=None):
        if not candidates or not set(candidates).issubset(PROFILES):
            raise ValueError('缺少合法工作流档位')
        with self.lock():
            prior = {p: self.load(p) for p in PROFILES}
            if expected is not None and any(prior[p] != flow for p, flow in expected.items()):
                raise ValueError('活跃工作流已变化，请重新评估')
            saved = {}
            for profile, workflow in candidates.items():
                directory = self.versions_dir() / profile
                previous = prior[profile]
                versions = self.versions(directory)
                version = max([int(previous['version']), *versions]) + 1
                saved[profile] = _validated({**workflow, 'profile': profile, 'version': version,
                                             'parentVersion': int(previous['version']), 'source_run': source_run})
            for profile in saved:
                self.archive(prior[profile], self.versions_dir() / profile)
            atomic_json(self.active_path(), {**prior, **saved})
            self.audit(action, {p: v['version'] for p, v in saved.items()},
                       {p: prior[p]['version'] for p in saved}, profiles=list(saved), source_run=source_run, **(metadata or {}))
            return saved

    def status(self, *, profile=None):
        if profile is not None:
            return self.describe(self.load(profile), profile=profile)
        return {p: self.status(profile=p) for p in PROFILES}

    def rollback(self, version=None, *, profile=None):
        profile = check_profile(profile or 'balanced')
        current = self.load(profile)
        directory = self.versions_dir() / profile
        choices = [n for n in self.versions(directory) if n < int(current['version'])]
        selected = int(version) if version is not None else current.get('parentVersion') or max(choices, default=None)
        path = directory / f'v{selected}.json'
        if selected is None or not path.is_file() or selected == current['version']:
            return {'rolledBack': False, 'rolled_back': False, 'reason': '没有匹配的历史 workflow'}
        restored = _validated(json.loads(path.read_text(encoding='utf-8')))
        saved = self.publish({profile: {**restored, 'rollback_from': selected}}, expected={profile: current}, action='ROLLBACK')[profile]
        return {'rolledBack': True, 'rolled_back': True, 'version': saved['version'], 'rollback_from': selected}


STORE = WorkflowStore(data_dir)
_ACTIVE = STORE.cache


def active_path(profile: str = 'balanced') -> Path:
    check_profile(profile)
    return STORE.active_path()


def load_workflow(profile: str = 'balanced') -> dict[str, Any]:
    return STORE.load(profile)


def promote_many(candidates, **kwargs):
    return STORE.publish(candidates, **kwargs)


def promote(profile: str, workflow: dict[str, Any], *, source_run: str = '') -> dict[str, Any]:
    return promote_many({profile: workflow}, source_run=source_run)[profile]


def status(*, profile=None):
    return STORE.status(profile=profile)


def rollback(profile: str = 'balanced', version: int | None = None) -> dict[str, Any]:
    return STORE.rollback(version, profile=profile)


def save_candidate(name: str, workflow: dict[str, Any]) -> Path:
    validate_workflow(workflow)
    if not name or Path(name).name != name or name in {'.', '..'}:
        raise ValueError('候选名称无效')
    path = data_dir() / 'candidates' / f'{name}.json'
    atomic_json(path, workflow)
    return path
