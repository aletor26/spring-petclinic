import json
from pathlib import Path
import os
import shutil
import subprocess
import unittest

from create_observation import analysis_run


class ObservationFlowTest(unittest.TestCase):
    def test_analysis_is_detached_from_rollout_and_always_dryrun(self):
        template = {'spec': {'dryRun': [{'metricName': 'aiops-verdict'}],
                             'metrics': [{'name': 'aiops-verdict'}]}}
        record = dict(run_id='pilot-01', stable_hash='aaa', preview_hash='bbb',
                      configuration={'configuration_sha256': '1' * 64})
        run = analysis_run(template, record)
        self.assertEqual(run['spec']['dryRun'], template['spec']['dryRun'])
        self.assertNotIn('ownerReferences', run['metadata'])
        self.assertEqual(run['spec']['args'][0]['value'], 'pilot-01')
        template['spec']['dryRun'] = []
        with self.assertRaises(ValueError):
            analysis_run(template, record)

    def test_paused_and_healthy_require_successful_current_analysis(self):
        git_bash = Path(os.environ.get('ProgramFiles', '')) / 'Git/bin/bash.exe'
        bash = str(git_bash) if git_bash.is_file() else shutil.which('bash')
        if not bash:
            self.skipTest('bash no está disponible')
        script = Path(__file__).resolve().parents[1] / 'k8s/bluegreen/analysis_state.sh'
        cases = [('Paused', 'Inconclusive', 'inconclusive'), ('Paused', 'Running', 'pending'),
                 ('Paused', 'Successful', 'successful'), ('Healthy', 'Successful', 'successful'),
                 ('Progressing', 'Successful', 'pending'), ('Paused', 'Error', 'failed'),
                 ('Degraded', 'Failed', 'failed')]
        for phase, analysis, expected in cases:
            with self.subTest(phase=phase, analysis=analysis):
                value = subprocess.check_output([bash, '-c', '. "$1"; analysis_decision "$2" "$3"',
                                                 '--', script.as_posix(), phase, analysis], text=True, timeout=10)
                self.assertEqual(value.strip(), expected)
