"""Operate Prompt, RDM and Workflow evolution from one CLI."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from evolution_base import file_lock
import prompt_store
import rdm_store
import workflow_store

TARGETS = ('prompt', 'rdm', 'workflow')
STORES = {'prompt': prompt_store.STORE, 'rdm': rdm_store.STORE, 'workflow': workflow_store.STORE}


async def loop(args):
    target = TARGETS if args.target == 'all' else (args.target,)
    results = {}
    for name in target:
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
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('status')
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
    rollback.add_argument('--target', required=True, choices=TARGETS)
    rollback.add_argument('--to', help='历史版本号；Prompt/RDM 可使用 base')
    rollback.add_argument('--profile', choices=workflow_store.PROFILES)
    args = parser.parse_args(argv)
    if getattr(args, 'profile', None) and args.target != 'workflow':
        parser.error('--profile 仅用于 workflow')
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
                if args.command == 'loop':
                    result = asyncio.run(loop(args))
                    code = int(any(item.get('promoted') is False or item.get('skipped') for item in result.values()))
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
