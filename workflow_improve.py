"""Workflow evolution gates: evaluate, rehearse in isolation, then atomically publish."""
from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import workflow_ga
import workflow_store
from workflow_engine import validate_workflow

ROOT = Path(__file__).resolve().parent


def _metric(metrics, key):
    value = metrics.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError(f'缺少或无效的指标：{key}')
    return value


def _check_graph(workflow, max_hops, max_tokens):
    validate_workflow(workflow)
    remaining = {node['id']: set(node.get('depends_on', [])) for node in workflow['nodes']}
    depth = 0
    while remaining:
        ready = {key for key, deps in remaining.items() if not deps}
        remaining = {key: deps - ready for key, deps in remaining.items() if key not in ready}
        depth += 1
    configured_hops = workflow.get('max_hops', len(workflow['nodes']))
    token_limit = workflow.get('max_total_tokens', 0)
    if not depth <= configured_hops <= max_hops or not 0 < token_limit <= max_tokens:
        raise ValueError('工作流配置触发跳数或 token 红线；自动晋升不允许无限 token')


def gate_and_promote(report: dict[str, Any], *, profiles=workflow_store.PROFILES, accuracy_min=.85, budget_max=1.0,
                     latency_max_ms=5000.0, max_hops=12, max_tokens=6000, timeout=300, source_run='') -> dict:
    profiles = tuple(dict.fromkeys(profiles))
    required = tuple(dict.fromkeys(('balanced', *profiles)))
    if not profiles or any(p not in workflow_store.PROFILES for p in profiles):
        return {'promoted': False, 'reason': '档位无效'}
    try:
        expected = {p: workflow_store.load_workflow(p) for p in workflow_store.PROFILES}
        baseline = report['baseline']
        if baseline['workflow'] != expected['balanced']:
            raise ValueError('评估基线不是当前 balanced 版本，请重新运行 GA')
        floor = max(accuracy_min, _metric(baseline['metrics'], 'accuracy'))
        count = _metric(baseline['metrics'], 'case_count')
        if floor > 1 or count < 1:
            raise ValueError('基线评估无效')
        candidates = {}
        for profile in required:
            workflow = report['recommendations'][profile]
            metrics = report['recommendation_metrics'][profile]
            if not isinstance(workflow, dict) or not isinstance(metrics, dict):
                raise ValueError(f'{profile} 缺少帕累托可行解')
            _check_graph(workflow, max_hops, max_tokens)
            if not any(item.get('workflow') == workflow and item.get('metrics') == metrics for item in report['pareto']):
                raise ValueError(f'{profile} 不在报告的帕累托候选中')
            if (metrics.get('feasible') is not True or not floor <= _metric(metrics, 'accuracy') <= 1
                or _metric(metrics, 'case_count') != count or _metric(metrics, 'truncated_cases')
                or _metric(metrics, 'failed_cases') or _metric(metrics, 'average_cost') > budget_max
                or _metric(metrics, 'latency_p95_ms') > latency_max_ms
                or _metric(metrics, 'max_tokens') > workflow['max_total_tokens']):
                raise ValueError(f'{profile} 未通过质量、预算或运行门禁')
            candidates[profile] = workflow
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        return {'promoted': False, 'gate': 'pareto', 'reason': str(exc)}

    # Rehearse activation under a separate store: production readers cannot see an untested graph.
    with tempfile.TemporaryDirectory(prefix='workflow-gate-') as directory:
        staging = workflow_store.WorkflowStore(lambda: Path(directory))
        # `load` uses this store's directory for bundle files. Seed its initial set explicitly.
        from evolution_base import atomic_json
        atomic_json(staging.active_path(), expected)
        staging.publish(candidates, source_run=source_run)
        env = {**os.environ, 'WORKFLOW_DATA_DIR': directory, 'WORKFLOW_GATE_PROFILES': ','.join(required), 'PYTHONIOENCODING': 'utf-8'}
        failure = None
        try:
            result = subprocess.run([sys.executable, str(ROOT / 'tests' / 'test_workflow.py')], cwd=ROOT, env=env,
                                    capture_output=True, encoding='utf-8', errors='replace', timeout=timeout)
            if result.returncode:
                failure = (result.stdout + '\n' + result.stderr)[-4000:]
        except (OSError, subprocess.TimeoutExpired) as exc:
            failure = str(exc)
        if failure is not None:
            restored = [staging.rollback(profile=profile) for profile in required]
            return {'promoted': False, 'gate': 'regression',
                    'stagingRolledBack': all(row['rolledBack'] for row in restored), 'reason': failure}
    try:
        saved = workflow_store.promote_many({p: candidates[p] for p in profiles}, expected=expected, source_run=source_run)
    except ValueError as exc:
        return {'promoted': False, 'gate': 'concurrency', 'reason': str(exc)}
    return {'promoted': True, 'versions': {p: row['version'] for p, row in saved.items()}}


async def run_loop(*, report_path=None, cases_path=None, evaluator_spec=None, profiles=workflow_store.PROFILES):
    if report_path:
        report = json.loads(Path(report_path).read_text(encoding='utf-8'))
        if not isinstance(report, dict):
            raise ValueError('Workflow GA 报告必须是 JSON 对象')
        source = str(report_path)
    elif cases_path and evaluator_spec:
        module, separator, attr = evaluator_spec.partition(':')
        if not separator:
            raise ValueError('evaluator 使用 module:function 格式，仅加载本机可信评估函数')
        evaluator = getattr(importlib.import_module(module), attr)
        cases = json.loads(Path(cases_path).read_text(encoding='utf-8'))
        if not isinstance(cases, list) or not cases or not all(isinstance(case, dict) for case in cases):
            raise ValueError('评估集必须是非空 JSON 对象数组')
        report = await workflow_ga.evolve(workflow_store.load_workflow('balanced'), cases, evaluator)
        source = str(cases_path)
    else:
        return {'promoted': False, 'skipped': True, 'reason': '需要 --report，或提供 --cases 与 --evaluator；不会以模拟评分晋升'}
    return await asyncio.to_thread(gate_and_promote, report, profiles=profiles, source_run=source)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--report', type=Path)
    group.add_argument('--cases', type=Path)
    parser.add_argument('--evaluator')
    parser.add_argument('--profile', action='append', choices=workflow_store.PROFILES)
    args = parser.parse_args(argv)
    result = asyncio.run(run_loop(report_path=args.report, cases_path=args.cases, evaluator_spec=args.evaluator,
                                  profiles=args.profile or workflow_store.PROFILES))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['promoted'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
