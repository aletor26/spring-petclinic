"""Corridas sintéticas. No usar como datos de entrenamiento ni evidencias formales."""

import csv
import gzip
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from signals.runner import run
from signals.guardrails import guardrails
from signals.latency import holm, latency
from signals.logs import logs
from signals.memory import memory
from reference_model import FEATURES, METADATA, fit_reference, save_model
from signals.isolation import isolation
from test_k6_report import point


TARGETS = ("active", "preview")


def pod_health():
    return {**{t: {"pods_down": 0, "restarts": 0} for t in TARGETS},
            "postgres_shared_outage": False}


def heap(growth=0):
    return {t: {f"{t}-{pod}": [[15 * i, 20 + (i % 4) + (growth * i / 4 if t == "preview" else 0)]
                               for i in range(40)] for pod in range(2)} for t in TARGETS}


class SignalsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.k6 = self.root / "stamp_v2_preview-b_stable-a.json.gz"

    def write_k6(self, delays=None, bad_target=None, bad_route="/vets.html", visit=True, slots=None):
        if delays is None:
            delays = [0] * 60
        if slots is None:
            slots = range(len(delays))
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with gzip.open(self.k6, "wt", encoding="utf-8") as output:
            for slot, delta in zip(slots, delays):
                for target in TARGETS:
                    request = point(target, 100 + (delta if target == "preview" else 0), "GET")
                    request["data"]["time"] = (start + timedelta(seconds=10 * slot)).isoformat()
                    request["data"]["tags"].update(route="/vets.html", status="200")
                    output.write(json.dumps(request) + "\n")
                    if bad_target == target:
                        request["data"]["tags"].update(route=bad_route, status="503")
                        output.write(json.dumps(request) + "\n")
                    if visit:
                        check = {"type": "Point", "metric": "checks", "data": {"value": 1, "tags": {
                            "check": "visita registrada", "target": target}}}
                        output.write(json.dumps(check) + "\n")

    def test_guardrails_and_shared_postgres(self):
        self.write_k6()
        health = pod_health()
        self.assertEqual(guardrails(self.k6, health)["status"], "ok")
        self.write_k6(bad_target="preview", bad_route="/oups")
        self.assertFalse(guardrails(self.k6, health)["critical"])
        self.write_k6(bad_target="preview")
        self.assertTrue(guardrails(self.k6, health)["critical"])
        health["postgres_shared_outage"] = True
        s = guardrails(self.k6, health)
        self.assertEqual((s["status"], s["comparable"], s["critical"]), ("insufficient", False, False))

    def test_visits_are_functional_checks(self):
        self.write_k6()
        with gzip.open(self.k6, "at", encoding="utf-8") as output:
            output.write(json.dumps({"type": "Point", "metric": "checks", "data": {"value": 0, "tags": {
                "check": "visita registrada", "target": "preview"}}}) + "\n")
        self.assertIn("visitas fallidas", guardrails(self.k6, pod_health())["reasons"])
        self.write_k6(visit=False)
        self.assertEqual(guardrails(self.k6, pod_health())["status"], "insufficient")

    def test_holm_and_latency(self):
        self.assertEqual(holm([.009, .005, .12]), [.018, .015, .12])
        for delta, expected in ((0, False), (10, False), (35, True)):
            self.write_k6([delta] * 60)
            self.assertEqual(latency(self.k6)["regression"], expected)
        self.write_k6([50] * 20)
        self.assertEqual(latency(self.k6)["status"], "insufficient")
        self.write_k6([50] * 40, slots=range(0, 80, 2))
        self.assertFalse(latency(self.k6)["regression"])

    def test_latency_minimum_by_method_and_route(self):
        self.write_k6([30] * 60)
        self.assertFalse(latency(self.k6, min_ms=40)["regression"])
        self.assertTrue(latency(self.k6, min_ms=40, min_ms_by_operation={"GET /vets.html": 25})["regression"])
        self.assertFalse(latency(self.k6, min_ms=40, min_ms_by_operation={"POST /vets.html": 25})["regression"])
        self.assertEqual(latency(self.k6, min_ms_by_operation={"GET /vets.html": 0})["status"], "error")

    def test_memory_growth_and_gaps(self):
        self.assertFalse(memory(heap())["regression"])
        self.assertTrue(memory(heap(3))["regression"])
        data = heap(3)
        data["active"]["active-0"] = data["active"]["active-0"][:12]
        self.assertEqual(memory(data)["status"], "insufficient")
        self.assertEqual(memory({"active": {"a": []}})["status"], "insufficient")

    def test_logs_exclusions_and_rates(self):
        hashes = {"active": "a", "preview": "b"}
        traffic = {"active": 100, "preview": 100}
        complete = dict.fromkeys(TARGETS, True)
        events = [{"hash": "b", "level": "ERROR", "message": msg} for msg in
                  ["GET /oups 500", "FAULT=test", "GET /oups 500", "FAULT=test"]]
        self.assertFalse(logs(events, hashes, traffic, complete)["regression"])
        error = {"hash": "b", "level": "ERROR", "message": "GET /visits 503"}
        events.extend([error, error])
        self.assertTrue(logs(events, hashes, traffic, complete)["regression"])
        events.append(dict(error, hash="a"))
        self.assertFalse(logs(events, hashes, dict(traffic, preview=200), complete)["regression"])
        self.assertEqual(logs([], hashes, traffic, dict(complete, preview=False))["status"], "insufficient")

    def test_export_contract_and_failures_are_isolated(self):
        self.write_k6()
        (self.root / "metadata.json").write_text(json.dumps(
            {"stable_hash": "a", "preview_hash": "b", "fault": "heap-leak"}))
        (self.root / "metrics.json").write_text(json.dumps({"health": pod_health(), "heap_mib": heap(),
            "requests": dict.fromkeys(TARGETS, 120), "logs_complete": dict.fromkeys(TARGETS, True)}))
        (self.root / "logs.jsonl").write_text("")
        signals = run(self.root)
        self.assertEqual([s["status"] for s in signals], ["ok"] * 4 + ["insufficient"])
        for s in signals:
            self.assertEqual(set(s), {"name", "status", "severity", "critical", "regression", "comparable", "reasons"})
            self.assertFalse(s["regression"])
        (self.root / "logs.jsonl").write_text("{broken")
        self.assertEqual([s["status"] for s in run(self.root)], ["ok", "ok", "ok", "error", "insufficient"])

    def test_reference_signal_uses_saved_threshold_without_confirming_regression(self):
        windows = self.root / "ventanas.csv"
        with windows.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=METADATA + FEATURES)
            writer.writeheader()
            for i, split in enumerate(("train", "train", "calibration", "evaluation")):
                writer.writerow(dict(run_id=str(i), revision="hash", load_profile=str(i),
                                     target="preview" if split == "evaluation" else "active",
                                     split=split, condition="healthy", **dict.fromkeys(FEATURES, i / 4)))
        ref, outcomes = fit_reference(windows, .95)
        path = self.root / "ref.joblib"
        save_model(ref, path)
        row = dict.fromkeys(FEATURES, .75)
        (self.root / "metrics.json").write_text(json.dumps({"preview_features": row}))
        s = run(self.root, path)[-1]
        self.assertEqual((s["status"], s["severity"], s["regression"]),
                         ("ok", float(outcomes[0]["above_threshold"]), False))
        self.assertEqual(isolation(ref, {})["status"], "insufficient")

    def test_wrong_revisions_cannot_contribute_k6_evidence(self):
        self.write_k6(bad_target="preview")
        (self.root / "metadata.json").write_text('{"stable_hash":"a","preview_hash":"foreign"}')
        (self.root / "metrics.json").write_text(json.dumps({"health": pod_health(), "heap_mib": heap()}))
        g, l, m, _, _ = run(self.root)
        self.assertEqual((g["status"], l["status"], m["status"]), ("error", "error", "ok"))
        self.assertFalse(g["critical"])

    def test_damaged_reference_reports_signal_error(self):
        path = self.root / "invalid.joblib"
        path.write_bytes(b"\x80\x04!")
        self.assertEqual(run(self.root, path)[-1]["status"], "error")


if __name__ == "__main__":
    unittest.main()
