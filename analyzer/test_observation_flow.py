import json
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest

from create_observation import analysis_run


class ObservationFlowTest(unittest.TestCase):
    def test_deploy_notifies_after_success_or_k6_failure_and_preserves_exit(self):
        git_bash = Path(os.environ.get('ProgramFiles', '')) / 'Git/bin/bash.exe'
        bash = str(git_bash) if git_bash.is_file() else shutil.which('bash')
        if not bash:
            self.skipTest('bash no está disponible')
        script = Path(__file__).resolve().parents[1] / 'k8s/bluegreen/bg.sh'
        program = r'''
source "$1"
RECORDS="$2/deployments.jsonl"
TEST_PHASE="$3"
TEST_NOTICE_CODE="$4"
AIOPS_EXPORT_OWNER="$5"
build_and_push() { IMAGE_REF=fake-image; }
apply_k6_script() { :; }
apply_analysis_template() { :; }
clean_visits() { :; }
set_version() { :; }
wait_observed() { :; }
sleep() { :; }
current_analysis_run() { echo pilot-analysis; }
analysis_arg() { echo 5; }
version_at() { echo v1; }
commit_id() { echo abc123; }
ro() { :; }
k() {
  if [[ "$*" == *"get analysisrun"* ]]; then echo "$TEST_PHASE"
  elif [[ "$*" == *"status.phase"* ]]; then echo Paused
  else echo aaa; fi
}
TEST_OUTPUT="$2/notification.txt"
fake_python() { printf '%s\n' "$*" > "$TEST_OUTPUT"; return "$TEST_NOTICE_CODE"; }
PYTHON=fake_python
cmd_deploy pilot-test --window 10m --rate 5 --warmup 0s
'''
        for phase, notice_code, owner in [('Successful', 0, ''), ('Failed', 0, ''),
                                           ('Failed', 8, ''), ('Successful', 0, 'scenario')]:
            with self.subTest(phase=phase, notice_code=notice_code, owner=owner), tempfile.TemporaryDirectory() as folder:
                result = subprocess.run([bash, '-c', program, '--', script.as_posix(),
                                         Path(folder).as_posix(), phase, str(notice_code), owner],
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0 if phase == 'Successful' else 1, result.stderr)
                receipt = Path(folder) / 'notification.txt'
                self.assertEqual(receipt.exists(), owner != 'scenario')
                if receipt.exists():
                    self.assertIn('--analysis-run pilot-analysis --solo-evidencia', receipt.read_text())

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
