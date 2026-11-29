import csv
import gzip
import hashlib
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import collect_runs
import evidence
import export_window
import reference_model

START = evidence.epoch("2026-11-29T22:00:00Z")
WINDOW = 60
RATE = 5


class FakePrometheus:
    """Responde como Prometheus; `overrides` cambia una respuesta según un fragmento."""

    def __init__(self, overrides=None):
        self.overrides = overrides or {}
        self.calls = []

    def get(self, path, **params):
        self.calls.append((path, params))
        query = params["query"]
        if path.endswith("query_range"):
            return []
        for fragment, result in self.overrides.items():
            if fragment in query:
                return result
        if "count_over_time" in query:
            return [{"metric": {"pod": f"p{i}"}, "value": [0, "4"]} for i in (1, 2)]
        if "requests_seconds_count" in query:
            return [{"metric": {}, "value": [0, "45"]}]
        return [{"metric": {}, "value": [0, "0.5"]}]


class FakeLoki:
    def __init__(self, entries=()):
        self.entries = sorted(entries)

    def get(self, path, **params):
        start, end, limit = params["start"], params["end"], params["limit"]
        page = [e for e in self.entries if start <= e[0] < end][:limit]
        return [{"stream": {"rollouts_pod_template_hash": h, "pod": f"pod-{h}", "level": "ERROR"},
                 "values": [[str(at), line]]} for at, h, line in page]


def k6_content(duration=WINDOW, per_second=RATE):
    lines = []
    for target, version in (("active", "v1"), ("preview", "v2")):
        for i in range(duration * per_second + 1):
            lines.append(json.dumps({"type": "Point", "metric": "http_req_duration", "data": {
                "time": evidence.iso(START + i / per_second), "value": 5,
                "tags": {"target": target, "version": version, "route": "/vets.html",
                         "method": "GET", "status": "200"}}}))
    return gzip.compress("\n".join(lines).encode())


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)

    def test_columns_match_the_model(self):
        self.assertEqual(evidence.FEATURES, reference_model.FEATURES)
        self.assertEqual(export_window.METADATA, reference_model.METADATA)

    def test_epoch_accepts_nanoseconds_and_offsets(self):
        self.assertAlmostEqual(evidence.epoch("2026-11-29T22:00:00.123456789Z"), START + 0.123456789, 5)
        self.assertEqual(evidence.epoch("2026-11-29T17:00:00-05:00"), START)
        with self.assertRaises(ValueError):
            evidence.epoch("ayer")

    def collect(self, overrides=None):
        prometheus = FakePrometheus(overrides)
        return evidence.collect_target(prometheus, "abc1", START, START + WINDOW, RATE), prometheus

    def test_queries_use_exact_window_end_and_hash(self):
        result, prometheus = self.collect()
        self.assertEqual(result["quality"]["problems"], [])
        for path, params in prometheus.calls:
            self.assertIn("abc1", params["query"])
            if path == "/api/v1/query":
                self.assertEqual(params["time"], f"{START + WINDOW:.3f}")
                self.assertIn("[60s]", params["query"])
        with self.assertRaises(ValueError):
            evidence.feature_queries('x"} or up{a="', 60)

    def test_missing_data_is_reported_and_never_zero(self):
        nan = [{"metric": {}, "value": [0, "NaN"]}]
        for response in ([], nan):
            result, _ = self.collect({"jvm_gc_pause": response})
            self.assertIsNone(result["features"]["gc_pause_seconds"])
            self.assertIn("falta la señal gc_pause_seconds", result["quality"]["problems"])

    def test_gaps_pods_and_low_traffic_are_reported(self):
        one_pod = [{"metric": {"pod": "p1"}, "value": [0, "2"]}]
        low = [{"metric": {}, "value": [0, "3"]}]
        result, _ = self.collect({"count_over_time": one_pod, "requests_seconds_count": low})
        text = " | ".join(result["quality"]["problems"])
        for expected in ("hay 1", "huecos en p1", "poco tráfico"):
            self.assertIn(expected, text)

    def test_logs_are_paginated_without_losses_or_duplicates(self):
        base = int(START * 1e9)
        # Varias líneas comparten la misma hora justo en el corte de página.
        entries = [(base + (i // 3) * 1000, "aaa" if i % 2 else "bbb", f"línea {i}") for i in range(20)]
        with patch.object(evidence, "LOG_PAGE", 5):
            logs = evidence.collect_logs(FakeLoki(entries), {"active": "aaa", "preview": "bbb"},
                                         START, START + WINDOW)
        self.assertEqual(sorted(x["line"] for x in logs), sorted(e[2] for e in entries))
        self.assertEqual({x["target"] for x in logs if x["hash"] == "bbb"}, {"preview"})

    def test_short_k6_run_is_reported(self):
        path = self.data / "run.json.gz"
        path.write_bytes(k6_content(duration=20))
        start, end, summary, problems = evidence.k6_window(path, WINDOW, RATE)
        self.assertEqual((start, end), (START, START + WINDOW))
        self.assertEqual(summary["requests"]["active"], 101)
        self.assertIn("k6 duró 20 s", " | ".join(problems))

    def export(self, content=None, overrides=None, run_id="train-r5-1", **kwargs):
        metadata = {"run_id": run_id, "split": "train", "condition": "healthy", "fault": "none",
                    "load_profile": "r5", "rate": "5", "window": "60s", "warmup": "0s",
                    "active_hash": "aaa", "preview_hash": "bbb"}

        def copy(name, destination):
            data = k6_content() if content is None else content
            destination.write_bytes(data)
            return hashlib.sha256(data).hexdigest()

        return export_window.export_run(
            metadata, kwargs.pop("k6_name", "run.json.gz"), "active", self.data / "ventanas.csv",
            data=self.data, prometheus=FakePrometheus(overrides), loki=FakeLoki(), copy=copy,
            wait=False, **kwargs)

    def rows(self, name):
        with (self.data / name).open(encoding="utf-8", newline="") as stream:
            return list(csv.DictReader(stream))

    def test_valid_run_writes_evidence_and_row(self):
        result, _, _ = self.export()
        self.assertTrue(result["valid_window"], result["problems"])
        run = self.data / "runs" / "train-r5-1"
        self.assertEqual({p.name for p in run.iterdir()},
                         {"metadata.json", "metrics.json", "logs.jsonl", "run.json.gz"})
        row, = self.rows("ventanas.csv")
        self.assertEqual((row["revision"], row["target"], row["split"]), ("aaa", "active", "train"))
        self.assertNotIn("fault", row)
        self.assertNotIn("fault", json.loads((run / "metrics.json").read_text(encoding="utf-8")))
        with self.assertRaises(ValueError):
            self.export()

    def test_invalid_run_is_kept_but_not_used_for_training(self):
        result, _, _ = self.export(overrides={"hikaricp": []})
        self.assertFalse(result["valid_window"])
        self.assertFalse((self.data / "ventanas.csv").exists())
        self.assertIn("pool_active_mean", self.rows("descartes.csv")[0]["problems"])
        self.assertTrue((self.data / "runs" / "train-r5-1" / "metrics.json").exists())

    def test_truncated_or_missing_k6_uses_fallback_window(self):
        fallback = (START, START + WINDOW)
        cut, _, _ = self.export(content=k6_content()[:200], run_id="cortada", fallback=fallback)
        missing, _, _ = self.export(k6_name=None, run_id="sin-archivo", fallback=fallback)
        self.assertFalse(cut["valid_window"] or missing["valid_window"])
        self.assertEqual(len(self.rows("descartes.csv")), 2)

    def test_exported_rows_can_train_the_model(self):
        dataset = self.data / "ventanas.csv"
        for i, (split, rate) in enumerate(collect_runs.build_plan(15)):
            row = {"run_id": f"{split}-{i}", "revision": "aaa", "target": "active",
                   "load_profile": f"r{rate}", "split": split, "condition": "healthy",
                   **dict.fromkeys(evidence.FEATURES, 0.5)}
            export_window.append_csv(dataset, export_window.METADATA + evidence.FEATURES, row)
        row = {**row, "run_id": "piloto", "target": "preview", "split": "evaluation"}
        export_window.append_csv(dataset, export_window.METADATA + evidence.FEATURES, row)
        model, outcomes = reference_model.fit_reference(dataset, 0.95)
        self.assertEqual(len(model["reference_runs"]["train"]), 9)
        self.assertEqual(len(outcomes), 1)
        with self.assertRaises(ValueError):
            export_window.append_csv(dataset, export_window.METADATA + evidence.FEATURES, row)


class CollectorTest(unittest.TestCase):
    def test_plan_is_balanced_even_if_it_is_cut(self):
        for total, train, calibration in ((15, 9, 6), (30, 18, 12), (50, 30, 20)):
            splits = Counter(split for split, _ in collect_runs.build_plan(total))
            self.assertEqual((splits["train"], splits["calibration"]), (train, calibration))
        self.assertEqual(set(Counter(collect_runs.build_plan(30)).values()), {6, 4})

    def test_resume_skips_only_valid_rows(self):
        with tempfile.TemporaryDirectory() as folder:
            dataset = Path(folder) / "ventanas.csv"
            plan = collect_runs.build_plan(15)
            self.assertEqual(collect_runs.remaining(plan, dataset), plan)
            dataset.write_text("split,load_profile\ntrain,r3\ncalibration,r5\n", encoding="utf-8")
            self.assertEqual(collect_runs.remaining(plan, dataset), plan[2:])

    def template(self, command):
        spec = {"template": {"spec": {"containers": [{"args": [command]}]}}}
        return {"spec": {"metrics": [{"name": "k6-window", "provider": {"job": {"spec": spec}}}]}}

    def test_job_comes_from_the_analysis_template(self):
        args = {"window": "10m", "warmup": "2m", "rate": "5"}
        job = collect_runs.build_job(self.template("k6 {{args.window}} {{args.rate}}"), "k6-x", args)
        self.assertEqual(job["spec"]["template"]["spec"]["containers"][0]["args"], ["k6 10m 5"])
        self.assertEqual(job["spec"]["activeDeadlineSeconds"], 1020)
        with self.assertRaises(ValueError):
            collect_runs.build_job(self.template("{{args.nuevo}}"), "k6-x", args)
        with self.assertRaises(ValueError):
            collect_runs.build_job(self.template("x"), "k6-x", {**args, "rate": "5; rm"})

    def rollout(self, fault="", phase="Paused", preview="bbb"):
        def fake(*args):
            if args[1] == "rollout":
                return {"status": {"phase": phase, "stableRS": "aaa", "currentPodHash": preview}}
            version = args[-1].split("=")[-1]
            env = [{"name": "INFO_APP_VERSION", "value": version},
                   {"name": "FAULT", "value": fault if version == "bbb" else ""}]
            pod = {"metadata": {"annotations": {}},
                   "status": {"conditions": [{"type": "Ready", "status": "True"}]},
                   "spec": {"containers": [{"image": "img", "env": env}]}}
            return {"items": [pod, pod]}
        return patch.object(collect_runs, "kubectl_json", side_effect=fake)

    def test_only_accepts_two_healthy_versions_in_pause(self):
        with self.rollout():
            self.assertEqual(collect_runs.rollout_state()["preview"]["version"], "bbb")
        for case in ({"fault": "heap-leak"}, {"phase": "Healthy"}, {"preview": "aaa"}):
            with self.subTest(case), self.rollout(**case), self.assertRaises(RuntimeError):
                collect_runs.rollout_state()


class DeploymentTest(unittest.TestCase):
    def test_selects_deploy_and_rejects_old_records(self):
        new = {"action": "deploy", "analysis_run": "b", "stable_hash": "1", "preview_hash": "2",
               "rate": "5", "window": "10m"}
        old = {**new, "analysis_run": "a"}
        del old["rate"]
        records = [old, new, {"action": "promote"}]
        self.assertEqual(export_window.select_deployment(records)["analysis_run"], "b")
        with self.assertRaises(ValueError):
            export_window.select_deployment(records, "a")
        with self.assertRaises(ValueError):
            export_window.select_deployment(records, "otro")


if __name__ == "__main__":
    unittest.main()
