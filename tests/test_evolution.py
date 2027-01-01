"""Isolated evolution promotion/rollback tests; never touch the live overlays."""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import evolution
import prompt_store
import rdm_store
import workflow_improve
import workflow_store
from evolution_base import atomic_json

ROOT = Path(__file__).resolve().parent.parent  # 仓库根（evolution.py 所在）




class EvolutionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {'WORKFLOW_DATA_DIR': str(self.root / 'workflows'),
                                     'RDM_DATA_DIR': str(self.root / 'rdm'), 'SELF_IMPROVE_DIR': str(self.root / 'prompt'),
                                     'RDM_ACTIVE_CONFIG': '', 'EVOLUTION_LOCK_PATH': str(self.root / '.lock'), 'PYTHONIOENCODING': 'utf-8'})
        env.start()
        self.addCleanup(env.stop)
        base = workflow_store.load_workflow('balanced')
        candidate = {**base, 'id': 'rehearsal'}
        metrics = dict(accuracy=.95, feasible=True, case_count=10, truncated_cases=0, failed_cases=0,
                       average_cost=.01, latency_p95_ms=10, max_tokens=55)
        self.report = dict(baseline=dict(workflow=base, metrics=dict(accuracy=.95, case_count=10)),
                           pareto=[dict(workflow=candidate, metrics=metrics)],
                           recommendations={p: candidate for p in workflow_store.PROFILES},
                           recommendation_metrics={p: metrics for p in workflow_store.PROFILES})

    def test_three_profiles_real_regression_and_rollback(self):
        result = workflow_improve.gate_and_promote(self.report)
        self.assertTrue(result['promoted'], result)
        self.assertEqual(result['versions'], dict.fromkeys(workflow_store.PROFILES, 2))
        self.assertEqual(workflow_store.load_workflow('eco')['id'], 'rehearsal')
        self.assertTrue(workflow_store.rollback('eco', 1)['rolledBack'])
        self.assertEqual(workflow_store.load_workflow('eco')['id'], 'default-eco')
        self.assertEqual(workflow_store.load_workflow('balanced')['id'], 'rehearsal')
        self.assertEqual(workflow_store.status(profile='eco')['lastChange']['action'], 'ROLLBACK')

    def test_regression_failure_does_not_publish(self):
        with patch('workflow_improve.subprocess.run', return_value=subprocess.CompletedProcess([], 1, 'fixture fail', '')):
            result = workflow_improve.gate_and_promote(self.report)
        self.assertTrue(result['stagingRolledBack'])
        self.assertFalse(workflow_store.active_path().exists())

    def test_red_lines_and_stale_baseline(self):
        for field, value in [('accuracy', .94), ('max_tokens', 6001), ('average_cost', 1.1), ('truncated_cases', 1)]:
            with self.subTest(field=field):
                report = copy.deepcopy(self.report)
                report['recommendation_metrics']['balanced'][field] = value
                self.assertEqual(workflow_improve.gate_and_promote(report)['gate'], 'pareto')
        report = copy.deepcopy(self.report)
        report['recommendations']['balanced']['max_hops'] = 99
        self.assertEqual(workflow_improve.gate_and_promote(report)['gate'], 'pareto')
        workflow_store.promote('balanced', self.report['recommendations']['balanced'])
        self.assertEqual(workflow_improve.gate_and_promote(self.report)['gate'], 'pareto')

    def test_legacy_profiles_and_status_cli(self):
        atomic_json(workflow_store.workflows_dir() / 'eco.json', {**workflow_store.default_workflow('eco'), 'version': 7})
        result = subprocess.run([sys.executable, 'evolution.py', 'status'], cwd=ROOT,
                                capture_output=True, encoding='utf-8', check=True)
        status = json.loads(result.stdout)
        self.assertEqual(status['workflow']['eco']['version'], 7)
        self.assertEqual(set(status), {'workflow', 'rdm', 'prompt'})

    def _batch(self, fail_workflow=False):
        from contextlib import redirect_stdout
        from io import StringIO

        async def prompt(**_):
            store = prompt_store.load_store()
            store['versions']['1'] = {'version': 1, 'prompt': 'new prompt'}
            store['activeVersion'] = 1
            store['history'].append({'action': 'promote', 'version': 1})
            prompt_store.save_store(store)
            return {'promoted': True, 'version': 1}

        async def workflow(**_):
            if fail_workflow:
                raise RuntimeError('simulated workflow failure')
            workflow_store.promote_many(self.report['recommendations'])
            return {'promoted': True}

        def rdm(_):
            saved = rdm_store.save_active({'version': 2, 'threshold': .85})
            return {'promoted': True, 'version': saved['version']}

        with (patch('self_improve.run_loop', prompt), patch('rdm_improve.run_ga', return_value={}),
              patch('rdm_improve.promote_result', rdm), patch('workflow_improve.run_loop', workflow),
              redirect_stdout(StringIO()) as out):
            code = evolution.main(['loop', '--target', 'all', '--workflow-report', 'fixture.json'])
        return code, json.loads(out.getvalue())

    def test_batch_failure_and_one_command_restore(self):
        code, batch = self._batch(fail_workflow=True)
        self.assertEqual((code, batch['state']), (1, 'failed'))
        self.assertEqual(batch['after']['rdm'], 2)
        self.assertEqual(batch['after']['prompt'], 1)
        run = batch['runId']
        lock = self.root / '.lock'
        listing = subprocess.run([sys.executable, 'evolution.py', 'runs'], cwd=ROOT,
                                 capture_output=True, encoding='utf-8', check=True)
        self.assertEqual(json.loads(listing.stdout)[0]['runId'], run)
        restored = subprocess.run([sys.executable, 'evolution.py', 'rollback', '--target', 'all', '--run', run],
                                  cwd=ROOT, capture_output=True, encoding='utf-8', check=True)
        self.assertEqual(json.loads(restored.stdout)['state'], 'rolled_back')
        self.assertIsNone(prompt_store.get_active())
        self.assertIn('1', prompt_store.load_store()['versions'])
        self.assertEqual(rdm_store.load_active()['threshold'], .72)
        self.assertEqual(evolution._restore_batch(lock, run)['state'], 'rolled_back')

    def test_restore_refuses_newer_changes_before_any_write(self):
        _, batch = self._batch()
        workflow_store.promote('eco', workflow_store.default_workflow('eco'))
        newest = workflow_store.load_workflow('eco')
        with self.assertRaisesRegex(ValueError, 'workflow 不再匹配'):
            evolution._restore_batch(self.root / '.lock', batch['runId'])
        self.assertEqual(workflow_store.load_workflow('eco'), newest)
        self.assertEqual(prompt_store.get_active_version(), 1)
        self.assertEqual(rdm_store.load_active()['threshold'], .85)

    def test_uncheckpointed_change_refuses_unsafe_restore(self):
        _, batch = self._batch(fail_workflow=True)
        lock = self.root / '.lock'
        path = evolution._batch_dir(lock) / f"{batch['runId']}.json"
        record = json.loads(path.read_text(encoding='utf-8'))
        record['state'] = 'running'
        record['after']['rdm'] = record['before']['rdm']
        atomic_json(path, record)
        with self.assertRaisesRegex(ValueError, '未记录的中断'):
            evolution._restore_batch(lock, batch['runId'])
        self.assertEqual(prompt_store.get_active_version(), 1)
        self.assertEqual(rdm_store.load_active()['threshold'], .85)

    def test_restore_preserves_legacy_and_resumes_after_write_failure(self):
        atomic_json(workflow_store.workflows_dir() / 'eco.json', {**workflow_store.default_workflow('eco'), 'version': 7})
        _, batch = self._batch()
        run = batch['runId']
        lock = self.root / '.lock'
        with patch.object(rdm_store.STORE, 'audit', side_effect=OSError('simulated interruption')):
            with self.assertRaisesRegex(OSError, 'simulated interruption'):
                evolution._restore_batch(lock, run)
        self.assertEqual(rdm_store.load_active()['threshold'], .72)
        self.assertEqual(evolution._restore_batch(lock, run)['state'], 'rolled_back')
        self.assertFalse(workflow_store.active_path().exists())
        self.assertEqual(workflow_store.load_workflow('eco')['version'], 7)
        self.assertTrue((workflow_store.STORE.versions_dir() / 'eco' / 'v8.json').is_file())


if __name__ == '__main__':
    unittest.main()
