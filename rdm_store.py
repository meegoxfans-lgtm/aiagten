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
    'version': 1, 'threshold': 0.72, 'confidence_margin': 0.12,
    'semantic': {'agree_min': 0.50, 'agree_margin': 0.10, 'agree_bonus': 0.40},
    'weights': {}, 'enabled_keywords': {}, 'enabled_patterns': {}, 'added_patterns': {},
    # 联网搜索查询改写规则 (数据配置, 非硬编码): 别名替换 + 体育词表
    'search_aliases': {'男篮': 'CBA', '女篮': 'WCBA'},
    'sport_score_keywords': [
        '男篮', '女篮', '篮球', 'CBA', 'NBA', '排球', '足球', '世界杯',
        '奥运', '亚运', '全运', '比赛', '赛程', '赛况', '战报',
        '中超', '中甲', '英超', '西甲', '意甲', '德甲', '法甲', '亚冠',
        'WCBA', 'NBL', '总决赛',
    ],
    # 模糊澄清规则 (数据配置): 三类信息缺失模式 → 选项式反问
    'clarify_patterns': {
        'missing_city': {
            'intent_keywords': ['天气', '气温', '下雨', '预报', '多少度', '冷不冷', '热不热'],
            'options': ['北京', '上海', '广州', '深圳', '杭州', '成都', '武汉', '西安'],
        },
        'missing_expression': {
            'intent_keywords': ['算一下', '帮我算', '计算一下', '算个', '算算', '等于多少'],
            'options': [],
        },
        'missing_subject': {
            'intent_keywords': ['比赛成绩', '比赛结果', '赛果', '赛程', '战况', '战报', '比分', '赛况'],
            # 出现这些联赛/项目关键词时不算缺对象 (男篮走别名映射, 也要算有对象)
            'absent_keywords': ['CBA', 'NBA', 'WCBA', 'NBL', '中超', '中甲', '英超', '西甲',
                               '意甲', '德甲', '法甲', '亚冠', '世界杯', '奥运', '亚运',
                               '全运', '男篮', '女篮', '村BA'],
            'options': ['CBA', 'NBA', '中超', '英超', '西甲', '意甲'],
        },
    },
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
    # 旧版配置可继续加载，但不再保留或启用语义独立补盲参数。
    merged['semantic'] = {key: semantic.get(key, default) for key, default in DEFAULTS['semantic'].items()}
    for key in ('weights', 'enabled_keywords', 'enabled_patterns', 'added_patterns'):
        if not isinstance(merged.get(key), dict):
            raise ValueError(f'{key} 必须是 JSON 对象')
    # 搜索改写规则校验: 别名映射必须 {str: str}, 体育词表必须全字符串
    aliases = merged.get('search_aliases')
    if not isinstance(aliases, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and k and v for k, v in aliases.items()
    ):
        raise ValueError('search_aliases 必须是 {非空字符串: 非空字符串} 映射')
    sport_words = merged.get('sport_score_keywords')
    if not isinstance(sport_words, list) or not all(isinstance(w, str) and w for w in sport_words):
        raise ValueError('sport_score_keywords 必须是非空字符串列表')
    # 模糊澄清规则校验: 三类模式各自需要 intent_keywords, options/absent_keywords 可选
    clarify_patterns = merged.get('clarify_patterns')
    if not isinstance(clarify_patterns, dict) or not clarify_patterns:
        raise ValueError('clarify_patterns 必须是至少含一个模式的 JSON 对象')
    for name, spec in clarify_patterns.items():
        if not isinstance(spec, dict):
            raise ValueError(f'clarify_patterns.{name} 必须是 JSON 对象')
        intents = spec.get('intent_keywords')
        if not isinstance(intents, list) or not intents or not all(
            isinstance(k, str) and k for k in intents
        ):
            raise ValueError(f'clarify_patterns.{name}.intent_keywords 必须是非空字符串列表')
        for key in ('options', 'absent_keywords'):
            val = spec.get(key, [])
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                raise ValueError(f'clarify_patterns.{name}.{key} 必须是字符串列表')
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
