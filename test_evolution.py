"""Isolated evolution promotion/rollback tests; never touch the live overlays."""
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import workflow_improve
import workflow_store
from evolution_base import atomic_json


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
        result = subprocess.run([sys.executable, 'evolution.py', 'status'], cwd=Path(__file__).parent,
                                capture_output=True, encoding='utf-8', check=True)
        status = json.loads(result.stdout)
        self.assertEqual(status['workflow']['eco']['version'], 7)
        self.assertEqual(set(status), {'workflow', 'rdm', 'prompt'})


if __name__ == '__main__':
    unittest.main()
