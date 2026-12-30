"""Operate Prompt, RDM and Workflow evolution from one CLI."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from datetime import datetime
from pathlib import Path

from evolution_base import atomic_json, file_lock, lock_overlays
import prompt_store
import rdm_store
import workflow_store

TARGETS = ('prompt', 'rdm', 'workflow')
STORES = {'prompt': prompt_store.STORE, 'rdm': rdm_store.STORE, 'workflow': workflow_store.STORE}


def _now():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def _batch_dir(lock):
    return lock.parent / 'evolution_runs'


def _snapshot(name):
    store = STORES[name]
    path = store.active_path().resolve()
    try:
        active = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(active, dict):
            raise ValueError(f'{name} 活跃配置不是 JSON 对象')
    except FileNotFoundError:
        active = None
    if name == 'workflow':
        effective = {p: store.load(p) for p in workflow_store.PROFILES}
        fallback = [workflow_store.ROOT / 'workflow.json',
                    *(workflow_store.workflows_dir() / f'{p}.json' for p in workflow_store.PROFILES)]
    elif name == 'prompt':
        effective = store.active()
        fallback = [store.directory() / 'prompt_versions.json']
    else:
        effective = store.load()
        fallback = [] if os.getenv('RDM_ACTIVE_CONFIG', '').strip() else [store.directory() / 'active_rules.json']
    legacy = {str(p.resolve()): p.read_text(encoding='utf-8') if p.is_file() else None
              for p in fallback if p.resolve() != path}
    return {'path': str(path), 'active': active, 'effective': effective, 'fallback': legacy}


def _snapshots():
    return {name: _snapshot(name) for name in TARGETS}


def _version_view(name, snapshot):
    value = snapshot['effective'] or {}
    return ({p: value[p]['version'] for p in workflow_store.PROFILES}
            if name == 'workflow' else value.get('version'))


def _public_batch(batch):
    result = {key: batch[key] for key in ('runId', 'state', 'startedAt', 'results')}
    for key in ('before', 'after'):
        result[key] = {name: _version_view(name, snap) for name, snap in batch[key].items()}
    if 'error' in batch:
        result['error'] = batch['error']
    return result


def _run_batch(args, lock):
    with lock_overlays(STORES.values()):
        before = _snapshots()
        run_id = uuid.uuid4().hex
        path = _batch_dir(lock) / f'{run_id}.json'
        batch = dict(runId=run_id, state='running', startedAt=_now(), before=before,
                     after=dict(before), results={})
        atomic_json(path, batch)

        def checkpoint(name, result=None):
            batch['after'][name] = _snapshot(name)
            if result is not None:
                batch['results'][name] = result
            atomic_json(path, batch)

        try:
            asyncio.run(loop(args, checkpoint=checkpoint))
            batch['state'] = 'finished'
        except (Exception, KeyboardInterrupt) as exc:
            batch.update(state='failed', error=str(exc) or type(exc).__name__)
        atomic_json(path, batch)
        return _public_batch(batch)


def _restore_batch(lock, run_id):
    if len(run_id) != 32 or any(c not in '0123456789abcdef' for c in run_id):
        raise ValueError('批次编号无效，请用 runs 查看')
    path = _batch_dir(lock) / f'{run_id}.json'
    batch = json.loads(path.read_text(encoding='utf-8'))
    if batch['state'] == 'rolled_back':
        return _public_batch(batch)
    with lock_overlays(STORES.values()):
        current = _snapshots()
        restore = batch.get('restore', {})
        for name, snap in current.items():
            after = batch['after'][name]
            plan = restore.get(name)
            already_written = (plan is not None and snap['path'] == after['path']
                               and snap['active'] == plan['active'] and snap['fallback'] == after['fallback']
                               and snap['effective'] == batch['before'][name]['effective'])
            if snap != after and not already_written:
                raise ValueError(f'{name} 不再匹配该批次记录；可能有后续更新或未记录的中断，未覆盖当前配置')
            if name in batch.get('restored', []) and not already_written:
                raise ValueError(f'{name} 已恢复后又有变更，未覆盖当前配置')
        if 'restore' not in batch:
            for name, after in current.items():
                before = batch['before'][name]
                if before['effective'] == after['effective']:
                    continue
                active = before['active']
                if name == 'prompt':
                    # Restore the active pointer without deleting newer Prompt versions/history.
                    active = prompt_store.load_store()
                    previous = active['activeVersion']
                    selected = (before['effective'] or {}).get('version')
                    entry = active['versions'].get(str(selected))
                    if entry != before['effective']:
                        raise ValueError('原 Prompt 版本不可用，未修改任何配置')
                    active['activeVersion'] = selected
                    active['history'].append(dict(at=_now(), action='rollback', fromVersion=previous,
                                                  toVersion=selected, runId=run_id))
                restore[name] = {'active': active}
            batch.update(state='rolling_back', restore=restore, restored=[])
            atomic_json(path, batch)
        for name, plan in restore.items():
            if name in batch['restored']:
                continue
            store = STORES[name]
            before, after = batch['before'][name], batch['after'][name]
            if current[name] == after:
                if name == 'workflow':
                    for profile, flow in after['effective'].items():
                        store.archive(flow, store.versions_dir() / profile)
                elif name == 'rdm' and after['active'] is not None:
                    store.archive(after['effective'])
                active_path = store.active_path()
                if plan['active'] is None:
                    active_path.unlink(missing_ok=True)
                else:
                    atomic_json(active_path, plan['active'])
            store.audit('ROLLBACK', _version_view(name, before), _version_view(name, after),
                        batch_run_id=run_id, profiles=list(workflow_store.PROFILES) if name == 'workflow' else [])
            batch['restored'].append(name)
            atomic_json(path, batch)
        batch['state'] = 'rolled_back'
        atomic_json(path, batch)
        return _public_batch(batch)


async def loop(args, checkpoint=None):
    target = TARGETS if args.target == 'all' else (args.target,)
    results = {}
    for name in target:
        try:
            if name == 'prompt':
                import self_improve
                result = await self_improve.run_loop(judge=args.prompt_judge)
                results[name] = {key: result.get(key) for key in ('promoted', 'version', 'gate', 'recordPath')}
            elif name == 'rdm':
                import rdm_improve
                candidate = await asyncio.to_thread(rdm_improve.run_ga, args.rdm_pop, args.rdm_gen, 42, False, True)
                results[name] = await asyncio.to_thread(rdm_improve.promote_result, candidate)
            else:
                import workflow_improve
                results[name] = await workflow_improve.run_loop(report_path=args.workflow_report, cases_path=args.workflow_cases,
                                                                evaluator_spec=args.workflow_evaluator)
        finally:
            if checkpoint is not None:
                checkpoint(name, results.get(name))
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('status')
    commands.add_parser('runs', help='列出最近的全量进化批次')
    run = commands.add_parser('loop')
    run.add_argument('--target', choices=(*TARGETS, 'all'), default='all')
    run.add_argument('--prompt-judge', choices=('rule', 'llm'), default='rule')
    run.add_argument('--rdm-pop', type=int, default=40)
    run.add_argument('--rdm-gen', type=int, default=25)
    inputs = run.add_mutually_exclusive_group()
    inputs.add_argument('--workflow-report', type=Path, default=os.getenv('EVOLUTION_WORKFLOW_REPORT') or None)
    inputs.add_argument('--workflow-cases', type=Path, default=os.getenv('EVOLUTION_WORKFLOW_CASES') or None)
    run.add_argument('--workflow-evaluator', default=os.getenv('EVOLUTION_WORKFLOW_EVALUATOR') or None)
    rollback = commands.add_parser('rollback')
    rollback.add_argument('--target', required=True, choices=(*TARGETS, 'all'))
    rollback.add_argument('--run', help='全量回滚的批次编号，由 runs 列出')
    rollback.add_argument('--to', help='历史版本号；Prompt/RDM 可使用 base')
    rollback.add_argument('--profile', choices=workflow_store.PROFILES)
    args = parser.parse_args(argv)
    if getattr(args, 'profile', None) and args.target != 'workflow':
        parser.error('--profile 仅用于 workflow')
    if args.command == 'rollback':
        if (args.target == 'all') != bool(args.run):
            parser.error('--target all 必须搭配 --run；单项回滚不能传 --run')
        if args.run and args.to is not None:
            parser.error('按批次回滚不能搭配 --to')
    if args.command == 'loop' and bool(args.workflow_cases) != bool(args.workflow_evaluator):
        parser.error('--workflow-cases 和 --workflow-evaluator 必须搭配使用')
    if args.command == 'loop' and args.target in ('all', 'workflow') and not (args.workflow_report or args.workflow_cases):
        parser.error('需要 --workflow-report，或提供 --workflow-cases 和 --workflow-evaluator')
    code = 0
    try:
        if args.command == 'status':
            result = {name: store.status() for name, store in STORES.items()}
        else:
            lock = Path(os.getenv('EVOLUTION_LOCK_PATH', str(Path(__file__).resolve().parent / 'data' / '.evolution.lock')))
            with file_lock(lock):
                if args.command == 'runs':
                    paths = sorted(_batch_dir(lock).glob('*.json'), key=lambda p: p.stat().st_mtime_ns, reverse=True)
                    result = [_public_batch(json.loads(p.read_text(encoding='utf-8'))) for p in paths[:20]]
                elif args.command == 'loop':
                    if args.target == 'all':
                        result = _run_batch(args, lock)
                        outcomes = result['results']
                        code = int(result['state'] == 'failed')
                    else:
                        result = outcomes = asyncio.run(loop(args))
                    code |= int(any(item.get('promoted') is False or item.get('skipped') for item in outcomes.values()))
                elif args.target == 'all':
                    result = _restore_batch(lock, args.run)
                else:
                    result = STORES[args.target].rollback(args.to, profile=args.profile)
                    code = int(result.get('rolledBack') is False)
    except (ValueError, OSError, ImportError, AttributeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
