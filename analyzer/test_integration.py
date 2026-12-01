"""Pruebas del contrato C con señales inventadas y exportaciones sintéticas de B."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from integration_api import mock_signals
from observation_api import create_app
from signal_examples import write_case
from verdict import evaluate


class VerdictTest(unittest.TestCase):
    def test_all_rows_of_table_10(self):
        for scenario in ("aprobado", "rechazado", "dudoso", "dudoso_sin_evidencia", "no_disponible"):
            with self.subTest(scenario=scenario):
                self.assertEqual(evaluate(mock_signals(scenario))["verdict"], scenario)
        signals = mock_signals("aprobado")
        signals[0]["critical"] = True
        self.assertEqual(evaluate(signals)["verdict"], "rechazado")

    def test_priority_error_critical_insufficient_regression(self):
        signals = mock_signals("no_disponible")
        signals[0]["critical"] = True
        self.assertEqual(evaluate(signals)["verdict"], "no_disponible")
        signals[2]["status"] = "insufficient"
        self.assertEqual(evaluate(signals)["verdict"], "rechazado")
        signals[0]["critical"] = False
        signals[1]["regression"] = True
        self.assertEqual(evaluate(signals)["verdict"], "dudoso_sin_evidencia")

    def test_regression_rejects_score_above_75(self):
        result = evaluate(mock_signals("rechazado"), isolation_mode="required")
        self.assertEqual(result["score"], 77.6)
        self.assertEqual(result["verdict"], "rechazado")

    def test_observation_is_explicit_and_missing_evidence_is_not_zero(self):
        signals = mock_signals("aprobado")
        signals[-1].update(status="insufficient", severity=None, comparable=False)
        self.assertEqual(evaluate(signals)["verdict"], "aprobado")
        self.assertEqual(evaluate(signals, isolation_mode="required")["verdict"], "dudoso_sin_evidencia")
        result = evaluate(signals[:2])
        self.assertIsNone(result["score"])
        self.assertEqual(result["verdict"], "dudoso_sin_evidencia")

    def test_invalid_or_duplicate_signal_is_rejected(self):
        signals = mock_signals("aprobado")
        for invalid in (float("nan"), -1., 1.1):
            signals[1]["severity"] = invalid
            with self.assertRaises(ValueError):
                evaluate(signals)
        with self.assertRaises(ValueError):
            evaluate(mock_signals("aprobado") * 2)


class IntegrationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.payload = dict(run_id="run-1", stable_hash="aaa", preview_hash="bbb", mock_scenario="aprobado")

    def app(self, mode="mock", **options):
        return create_app(history_path=self.root / "history.sqlite3", runs_root=self.root / "runs",
                          mode=mode, decision_manifest_path=None, **options)

    def test_persist_restart_idempotency_and_get_never_recalculates(self):
        with TestClient(self.app()) as client:
            self.assertEqual(client.get("/verdict", params={"run_id": "run-1"}).status_code, 503)
            result = client.post("/analyses", json=self.payload)
            self.assertEqual(result.status_code, 201)
            self.assertTrue(result.json()["synthetic"])
            with patch("integration_api.evaluate", side_effect=AssertionError("No recalcular")):
                self.assertEqual(client.get("/verdict", params={"run_id": "run-1"}).json(), result.json())
                self.assertEqual(client.post("/analyses", json=self.payload).json(), result.json())
            self.assertEqual(len(client.get("/analyses").json()["items"]), 1)
        with TestClient(self.app()) as client:
            self.assertEqual(client.get("/verdict", params={"run_id": "run-1"}).json(), result.json())

    def test_all_scenarios_http_and_metrics(self):
        with TestClient(self.app()) as client:
            for scenario in ("aprobado", "rechazado", "dudoso", "dudoso_sin_evidencia", "no_disponible"):
                payload = dict(self.payload, run_id="case-" + scenario, mock_scenario=scenario)
                created = client.post("/analyses", json=payload)
                self.assertEqual(created.status_code, 201)
                response = client.get("/verdict", params={"run_id": payload["run_id"]})
                self.assertEqual(response.json()["verdict"], scenario)
                self.assertEqual(response.status_code, 503 if scenario == "no_disponible" else 200)
            self.assertNotIn('aiops_analyzer_score{', client.get("/metrics").text)
            self.assertIn('synthetic="true"} 0', client.get("/metrics").text)

    def test_no_stale_pair_or_changed_identity(self):
        with TestClient(self.app()) as client:
            client.post("/analyses", json=self.payload)
            changed = dict(self.payload, preview_hash="ccc")
            self.assertEqual(client.post("/analyses", json=changed).status_code, 409)
            self.assertEqual(client.get("/verdict", params={"run_id": "run-1", "preview": "ccc"}).status_code, 503)
            client.post("/analyses", json=dict(self.payload, run_id="run-2"))
            self.assertEqual(client.get("/verdict", params={"stable": "aaa", "preview": "bbb"}).status_code, 409)
            self.assertEqual(client.get("/verdict").status_code, 400)

    def test_concurrent_retries_create_one_record(self):
        with TestClient(self.app()) as client:
            with ThreadPoolExecutor(max_workers=4) as pool:
                responses = list(pool.map(lambda _: client.post("/analyses", json=self.payload), range(8)))
            self.assertEqual(sum(r.status_code == 201 for r in responses), 1)
            self.assertEqual(len(client.get("/analyses").json()["items"]), 1)

    def test_mock_result_cannot_be_used_after_switching_to_signals(self):
        with TestClient(self.app()) as client:
            client.post("/analyses", json=self.payload)
        with TestClient(self.app("signals")) as client:
            response = client.get("/verdict", params={"run_id": "run-1"})
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["verdict"], "no_disponible")
            self.assertNotIn('version="bbb"', client.get("/metrics").text)

    def test_mock_is_disabled_in_signals_mode_and_path_validation(self):
        with TestClient(self.app("signals")) as client:
            self.assertEqual(client.post("/analyses", json=self.payload).status_code, 422)
            for changes in ({"run_id": "../escape"}, {"stable_hash": "bbb"}, {"fault": "latency"}):
                self.assertEqual(client.post("/analyses", json=dict(self.payload, **changes)).status_code, 422)
        with TestClient(self.app()) as client:
            payload = {k: v for k, v in self.payload.items() if k != "mock_scenario"}
            self.assertEqual(client.post("/analyses", json=payload).status_code, 422)

    def test_connects_to_real_signal_runner_on_synthetic_export(self):
        runs = self.root / "runs"
        runs.mkdir()
        write_case(runs / "run-1", "sana")
        meta = runs / "run-1" / "metadata.json"
        data = json.loads(meta.read_text())
        data["run_id"] = "run-1"
        data["fault"] = "never-pass-to-verdict"
        meta.write_text(json.dumps(data))
        payload = {k: v for k, v in self.payload.items() if k != "mock_scenario"}
        with TestClient(self.app("signals")) as client:
            response = client.post("/analyses", json=payload)
            self.assertEqual(response.status_code, 201)
            result = response.json()
            self.assertEqual(result["verdict"], "aprobado")
            self.assertFalse(result["synthetic"])
            self.assertNotIn("never-pass-to-verdict", response.text)
            self.assertEqual(len(result["signals"]), 5)
            self.assertIn('version="bbb",synthetic="false"', client.get("/metrics").text)

    def test_missing_or_mismatched_evidence_is_saved_as_unavailable(self):
        with TestClient(self.app("signals")) as client, self.assertLogs("integration_api", level="ERROR"):
            payload = {k: v for k, v in self.payload.items() if k != "mock_scenario"}
            result = client.post("/analyses", json=payload)
            self.assertEqual(result.status_code, 201)
            self.assertEqual(result.json()["verdict"], "no_disponible")
            self.assertEqual(client.get("/verdict", params={"run_id": "run-1"}).status_code, 503)

    def test_invalid_metadata_and_wrong_hashes_are_unavailable(self):
        directory = self.root / "runs" / "run-1"
        directory.mkdir(parents=True)
        for metadata in (["commit"], dict(run_id="run-1", stable_hash="wrong", preview_hash="bbb")):
            with self.subTest(metadata=metadata):
                (directory / "metadata.json").write_text(json.dumps(metadata))
                app = create_app(history_path=self.root / ("invalid-" + str(isinstance(metadata, dict)) + ".sqlite3"),
                                 runs_root=self.root / "runs", mode="signals", decision_manifest_path=None)
                payload = {k: v for k, v in self.payload.items() if k != "mock_scenario"}
                with TestClient(app) as client, self.assertLogs("integration_api", level="ERROR"):
                    response = client.post("/analyses", json=payload)
                    self.assertEqual(response.status_code, 201)
                    self.assertEqual(response.json()["verdict"], "no_disponible")

    def test_malformed_signal_still_persists_unavailable(self):
        invalid = mock_signals("aprobado")
        invalid[1]["severity"] = float("nan")
        with TestClient(self.app()) as client, patch("integration_api.mock_signals", return_value=invalid), \
                self.assertLogs("integration_api", level="ERROR"):
            response = client.post("/analyses", json=self.payload)
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json()["verdict"], "no_disponible")
            self.assertEqual(client.get("/verdict", params={"run_id": "run-1"}).status_code, 503)


if __name__ == "__main__":
    unittest.main()
