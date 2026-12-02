"""Cierre automático, tiempos/trazabilidad y entrega única de notificaciones."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from complete_export import complete_export
from integration_api import History, mock_signals
from observation_api import create_app
from signal_examples import write_case


class CompletionTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runs = self.root / 'runs'
        self.runs.mkdir()
        self.payload = dict(run_id='run-1', stable_hash='aaa', preview_hash='bbb')
        write_case(self.runs / 'run-1', 'sana')
        path = self.runs / 'run-1/metadata.json'
        metadata = json.loads(path.read_text())
        metadata.update(run_id='run-1', preview_version='piloto-01')
        path.write_text(json.dumps(metadata))

    def app(self, **kwargs):
        return create_app(history_path=self.root / 'history.sqlite3', runs_root=self.runs,
                          mode='signals', decision_manifest_path=None, **kwargs)

    def sink(self, code=200):
        received = []
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append((self.path, json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                self.send_response(code)
                self.end_headers()
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        self.addCleanup(stop)
        return f'http://127.0.0.1:{server.server_port}', received

    def test_queries_and_evidence_hashes_persist_with_processing_time(self):
        metrics_path = self.runs / 'run-1/metrics.json'
        metrics = json.loads(metrics_path.read_text())
        metrics['targets'] = {'active': {'queries': {'features': {'heap': 'sum(heap{version="aaa"})'}}}}
        metrics_path.write_text(json.dumps(metrics))
        marker = dict(run_id='run-1', export_finished_at=datetime.now(timezone.utc).isoformat())
        (self.runs / 'run-1/export-completion.json').write_text(json.dumps(marker))
        with TestClient(self.app()) as client, patch('signals.runner.run', return_value=mock_signals('aprobado')):
            record = client.post('/analyses', json=self.payload).json()
            self.assertEqual(record['verdict'], 'aprobado')
            self.assertEqual(record['trace']['queries']['targets']['active'], metrics['targets']['active']['queries'])
            for name, digest in record['trace']['evidence_sha256'].items():
                self.assertEqual(digest, hashlib.sha256((self.runs / 'run-1' / name).read_bytes()).hexdigest())
            timing = record['timing']
            self.assertGreaterEqual(timing['processing_seconds'], 0)
            self.assertGreaterEqual(timing['export_to_decision_seconds'], timing['processing_seconds'])
            self.assertIsNone(timing['online_mttd_seconds'])
            self.assertEqual(record, client.post('/analyses', json=self.payload).json())
            self.assertIn('verdict="aprobado",synthetic="false"} 1', client.get('/metrics').text)
            self.assertIn('aiops_analyzer_processing_seconds_count{synthetic="false"} 1', client.get('/metrics').text)

    def test_report_keeps_online_mttd_empty_and_counts_only_accepted_notifications(self):
        from report_history import export_history
        import csv
        with TestClient(self.app()) as client:
            client.post('/analyses', json=self.payload)
        output = self.root / 'report.csv'
        self.assertEqual(export_history(self.root / 'history.sqlite3', output), 1)
        with output.open(newline='', encoding='utf-8') as stream:
            row, = csv.DictReader(stream)
        self.assertEqual(row['online_mttd_seconds'], '')
        self.assertEqual(row['notification_http_accepted'], '0')
        self.assertEqual(row['notification_status'], 'disabled')

    def test_one_http_notice_across_retries_restart_and_two_app_instances(self):
        url, received = self.sink()
        with TestClient(self.app(alertmanager_url=url)) as first, TestClient(self.app(alertmanager_url=url)) as second:
            with ThreadPoolExecutor(max_workers=4) as pool:
                responses = list(pool.map(lambda i: (first if i % 2 else second).post('/analyses', json=self.payload), range(8)))
            self.assertEqual(sum(r.status_code == 201 for r in responses), 1)
            status = first.get('/analyses/run-1/notification').json()
            self.assertEqual(status['status'], 'sent')
        with TestClient(self.app(alertmanager_url=url)) as client:
            self.assertEqual(client.post('/analyses', json=self.payload).status_code, 200)
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0][0], '/api/v2/alerts')
        self.assertEqual(received[0][1][0]['labels']['run_id'], 'run-1')

    def test_failed_notice_does_not_change_decision_or_retry_uncertain_delivery(self):
        url, received = self.sink(code=500)
        with TestClient(self.app(alertmanager_url=url)) as client:
            result = client.post('/analyses', json=self.payload)
            self.assertEqual(result.status_code, 201)
            self.assertEqual(result.json()['verdict'], 'aprobado')
            self.assertEqual(client.get('/analyses/run-1/notification').json()['status'], 'failed')
            client.post('/analyses', json=self.payload)
        self.assertEqual(len(received), 1)

    def test_baseline_disabled_is_not_backfilled_when_alerts_are_enabled(self):
        url, received = self.sink()
        with TestClient(self.app()) as client:
            client.post('/analyses', json=self.payload)
            self.assertEqual(client.get('/analyses/run-1/notification').json()['status'], 'disabled')
        with TestClient(self.app(alertmanager_url=url)) as client:
            client.post('/analyses', json=self.payload)
        self.assertEqual(received, [])

    def test_sending_before_crash_is_visible_and_never_assumed_sent(self):
        url, received = self.sink()
        with TestClient(self.app()) as client:
            client.post('/analyses', json=self.payload)
        history = History(self.root / 'history.sqlite3')
        with history.connect() as db:
            db.execute("UPDATE notifications SET status='sending'")
        with TestClient(self.app(alertmanager_url=url)) as client:
            client.post('/analyses', json=self.payload)
            self.assertEqual(client.get('/analyses/run-1/notification').json()['status'], 'sending')
        self.assertEqual(received, [])

    def test_final_is_not_evaluated_before_team_freeze(self):
        metadata_path = self.runs / 'run-1/metadata.json'
        metadata = json.loads(metadata_path.read_text())
        metadata['preview_version'] = 'final-01'
        metadata_path.write_text(json.dumps(metadata))
        with patch('complete_export.subprocess.run') as command:
            receipt = complete_export(metadata_path.parent, receipts=self.root / 'receipts')
        self.assertEqual(receipt['status'], 'awaiting_team_freeze')
        command.assert_not_called()

    def test_cluster_failure_is_saved_for_retry_without_losing_export(self):
        folder = self.runs / 'run-1'
        with patch('complete_export.subprocess.run', side_effect=OSError('cluster unavailable')):
            receipt = complete_export(folder, receipts=self.root / 'receipts')
        self.assertEqual(receipt['status'], 'failed')
        self.assertTrue((folder / 'metrics.json').is_file())
        with patch('complete_export.subprocess.run') as command:
            receipt = complete_export(folder, receipts=self.root / 'receipts')
        self.assertEqual(receipt['status'], 'delivered')
        self.assertEqual(command.call_args.args[0][0], 'bash')

    def test_partial_export_is_never_notified(self):
        folder = self.runs / 'run-1.partial'
        (self.runs / 'run-1').rename(folder)
        with self.assertRaises(ValueError), patch('complete_export.subprocess.run') as command:
            complete_export(folder, receipts=self.root / 'receipts')
        command.assert_not_called()

    def test_malformed_metrics_still_save_unavailable_instead_of_http_500(self):
        (self.runs / 'run-1/metrics.json').write_text('[]')
        with TestClient(self.app()) as client, self.assertLogs('integration_api', level='ERROR'):
            result = client.post('/analyses', json=self.payload)
        self.assertEqual(result.status_code, 201)
        self.assertEqual(result.json()['verdict'], 'no_disponible')


if __name__ == '__main__':
    unittest.main()
