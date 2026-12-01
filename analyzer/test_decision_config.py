"""Configuración congelada, formato real de A y acciones de observación de C."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sklearn.ensemble import IsolationForest
import sklearn

from decision_config import DEFAULT_MANIFEST, load_configuration, sha256
from integration_api import mock_signals
from observation_api import create_app
from reference_model import FEATURES, save_model
from signal_examples import write_case


class ConfigurationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.parameters = self.root / 'parametros-senales.json'
        self.parameters.write_bytes((DEFAULT_MANIFEST.parent / 'parametros-senales.json').read_bytes())
        self.model = self.root / 'model.joblib'
        save_model(dict(estimator=IsolationForest(random_state=42).fit([[0.] * 5, [1.] * 5]),
                        features=FEATURES, threshold=.56, sklearn_version=sklearn.__version__), self.model)
        self.manifest = json.loads(DEFAULT_MANIFEST.read_text())
        self.manifest.update(model_sha256=sha256(self.model), model_version='test-02', model_threshold=.56,
                             scikit_learn_version=sklearn.__version__, parameters_sha256=sha256(self.parameters))
        self.manifest_path = self.root / 'referencia-decision.json'
        self.write_manifest()

    def write_manifest(self):
        self.manifest_path.write_text(json.dumps(self.manifest))

    def configuration(self):
        return load_configuration(manifest_path=self.manifest_path, parameters_path=self.parameters,
                                  model_path=self.model, model_version='test-02', isolation_mode='observation')[0]

    def app(self):
        return create_app(model_path=self.model, model_version='test-02', mode='signals',
                          history_path=self.root / 'history.sqlite3', runs_root=self.root / 'runs',
                          decision_manifest_path=self.manifest_path, parameters_path=self.parameters,
                          analyzer_commit='test-commit')

    def export(self):
        runs = self.root / 'runs'
        runs.mkdir(exist_ok=True)
        write_case(runs / 'run-1', 'sana')
        path = runs / 'run-1' / 'metadata.json'
        metadata = json.loads(path.read_text())
        metadata['active_hash'] = metadata.pop('stable_hash')
        metadata.update(run_id='run-1', evidence_version=2, fault='must-not-use', preview_version='unknown')
        path.write_text(json.dumps(metadata))
        return dict(run_id='run-1', stable_hash='aaa', preview_hash='bbb')

    def test_snapshot_includes_exact_calibrated_parameters_and_hashes(self):
        cfg = self.configuration()
        self.assertEqual(cfg['parameters'], json.loads(self.parameters.read_text()))
        self.assertEqual(cfg['parameters_sha256'], sha256(self.parameters))
        self.assertEqual(cfg['model_sha256'], sha256(self.model))
        self.assertEqual(cfg['model_threshold'], .56)
        self.assertEqual(cfg['weights']['isolation_forest'], 0.)
        self.assertIn('GET POST /owners/{id}/pets/{id}/visits/new', cfg['parameters']['latency']['min_ms_by_operation'])

    def test_bad_model_hash_is_rejected_before_deserialization(self):
        self.model.write_bytes(b'not-a-model')
        with patch('reference_model.load_model', side_effect=AssertionError('No deserializar')), self.assertRaisesRegex(ValueError, 'SHA-256 del modelo'):
            self.configuration()

    def test_missing_parameters_and_tampered_weights_are_rejected(self):
        self.manifest['score_weights']['isolation_forest'] = 16
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, 'pesos efectivos'):
            self.configuration()
        self.parameters.unlink()
        with self.assertRaises(OSError):
            self.configuration()

    def test_empty_manifest_cannot_disable_integrity_validation(self):
        self.manifest_path.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'incompleto'):
            self.configuration()

    def test_version_or_mode_cannot_override_frozen_reference(self):
        for changes in ({'model_version': 'other'}, {'isolation_mode': 'required'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.reject_override(changes)

    def reject_override(self, changes):
        options = dict(manifest_path=self.manifest_path, parameters_path=self.parameters,
                       model_path=self.model, model_version='test-02', isolation_mode='observation')
        load_configuration(**dict(options, **changes))

    def test_active_hash_runner_parameters_and_full_history(self):
        payload = self.export()
        with TestClient(self.app()) as client, patch('signals.runner.run', return_value=mock_signals('aprobado')) as runner:
            response = client.post('/analyses', json=payload)
            self.assertEqual(response.status_code, 201)
            record = response.json()
            self.assertEqual(record['verdict'], 'aprobado')
            self.assertEqual(runner.call_args.kwargs['parameters'], json.loads(self.parameters.read_text()))
            self.assertEqual(record['analyzer_commit'], 'test-commit')
            self.assertEqual(record['configuration']['model_sha256'], sha256(self.model))
            self.assertNotIn('must-not-use', response.text)
            self.assertEqual(client.get('/analyses').json()['items'][0], record)
            with patch('signals.runner.run', side_effect=AssertionError('No recalcular')):
                self.assertEqual(client.get('/verdict', params={'run_id': 'run-1', 'stable': 'aaa', 'preview': 'bbb'}).status_code, 200)

    def test_real_conflicting_hashes_do_not_reach_runner(self):
        payload = self.export()
        path = self.root / 'runs/run-1/metadata.json'
        metadata = json.loads(path.read_text())
        metadata['stable_hash'] = 'conflict'
        path.write_text(json.dumps(metadata))
        with TestClient(self.app()) as client, patch('signals.runner.run') as runner, self.assertLogs('integration_api', level='ERROR'):
            response = client.post('/analyses', json=payload)
            self.assertEqual(response.json()['verdict'], 'no_disponible')
            runner.assert_not_called()

    def test_configuration_changed_after_start_is_unavailable(self):
        payload = self.export()
        with TestClient(self.app()) as client:
            self.parameters.write_bytes(self.parameters.read_bytes() + b'\n')
            self.assertEqual(client.get('/healthz').status_code, 503)
            self.assertEqual(client.get('/livez').status_code, 200)
            with self.assertLogs('integration_api', level='ERROR'):
                record = client.post('/analyses', json=payload).json()
            self.assertEqual(record['verdict'], 'no_disponible')
            self.assertIn('parameters', record['configuration_error'])

    def test_shared_postgres_detection_depends_on_health_not_fault_label(self):
        payload = self.export()
        path = self.root / 'runs/run-1/metrics.json'
        metrics = json.loads(path.read_text())
        metrics['health']['postgres_shared_outage'] = True
        path.write_text(json.dumps(metrics))
        signals = mock_signals('aprobado')
        signals[0].update(status='insufficient', comparable=False, severity=None)
        with TestClient(self.app()) as client, patch('signals.runner.run', return_value=signals):
            record = client.post('/analyses', json=payload).json()
            self.assertEqual(record['verdict'], 'dudoso_sin_evidencia')
            self.assertEqual(record['evaluation']['problem_type'], 'postgres_shared_outage')
            self.assertTrue(record['evaluation']['detection'])
            self.assertEqual(record['proposed_action'], 'bloquear_promocion')
            self.assertEqual(record['effective_action'], 'ninguna')

    def test_other_noncomparable_case_has_no_detection_decision(self):
        payload = self.export()
        signals = mock_signals('dudoso_sin_evidencia')
        with TestClient(self.app()) as client, patch('signals.runner.run', return_value=signals):
            record = client.post('/analyses', json=payload).json()
            self.assertIsNone(record['evaluation']['detection'])
            self.assertFalse(record['evaluation']['evaluable'])
