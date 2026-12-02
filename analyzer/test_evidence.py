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
import reexport
import reference_model

START = evidence.epoch("2026-11-29T22:00:00Z")
WINDOW = 60
RATE = 5


def raw(pod, values, start=None):
    """Serie con lecturas originales cada 15 s; por defecto empiezan dentro de la ventana."""
    first = START + 5 if start is None else start
    return {"metric": {"pod": pod} if pod else {},
            "values": [[first + 15 * i, value] for i, value in enumerate(values)]}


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
        if query.startswith("kube_"):
            value = "0" if "restarts" in query else "2" if "replicaset" in query else "1"
            pods = ("p1", "p2") if "restarts" in query else (None,)
            return [raw(pod, [value] * 4) for pod in pods]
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

    def test_pool_uses_accumulated_time_and_divides_by_window(self):
        query = evidence.feature_queries("abc1", 600)["pool_active_mean"]
        self.assertIn("increase(hikaricp_connections_usage_seconds_sum{", query)
        self.assertTrue(query.endswith("[600s]))) / 600"), query)
        self.assertNotIn("hikaricp_connections_active", query)

    def health(self, overrides=None):
        prometheus = FakePrometheus(overrides)
        return evidence.collect_health(prometheus, {"active": "aaa", "preview": "bbb"},
                                       START, START + WINDOW)

    def test_healthy_window_has_explicit_zeros(self):
        health, _ = self.health()
        self.assertEqual(health, {"postgres_shared_outage": False,
                                  "active": {"pods_down": 0, "restarts": 0},
                                  "preview": {"pods_down": 0, "restarts": 0}})
        self.assertEqual(evidence.unhealthy_reasons(health), [])

    def test_missing_or_partial_observations_are_omitted(self):
        for response in ([], [raw("p1", ["1"])]):
            overrides = {"statefulset_status": response, "replicaset_status": [],
                         "restarts_total": [raw("p1", ["0"])]}
            health, _ = self.health(overrides)
            self.assertEqual(health, {"active": {}, "preview": {}})

    def test_observed_failures_are_reported_even_with_gaps(self):
        health, detail = self.health({
            "statefulset_status": [raw(None, ["0"])],
            'replicaset="petclinic-bbb"': [raw(None, ["2", "1"])],
            "petclinic-bbb-.+": [raw("p1", ["3", "4"])],
        })
        self.assertIs(health["postgres_shared_outage"], True)
        self.assertEqual(health["preview"], {"pods_down": 1, "restarts": 1})
        self.assertEqual(health["active"], {"pods_down": 0, "restarts": 0})
        self.assertEqual(detail["postgres"]["first_not_ready"], evidence.iso(START + 5))
        self.assertEqual(len(evidence.unhealthy_reasons(health)), 3)

    def test_only_restarts_inside_the_window_count(self):
        before = START - 10    # la segunda lectura ya está dentro de la ventana
        cases = (([raw("p1", ["2"] * 5, before), raw("p2", ["0"] * 5, before)], 0),
                 ([raw("p1", ["2", "3", "3", "3", "3"], before), raw("p2", ["0"] * 5, before)], 1),
                 ([raw("p1", ["5"] * 4), raw("p2", ["0"] * 4)], 0))
        for series, expected in cases:
            health, _ = self.health({"petclinic-bbb-.+": series})
            self.assertEqual(health["preview"]["restarts"], expected)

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

    def test_low_traffic_only_discards_reference_windows(self):
        path = self.data / "run.json.gz"
        path.write_bytes(k6_content(per_second=RATE - 1))
        _, _, _, problems = evidence.k6_window(path, WINDOW, RATE)
        self.assertEqual(len(problems), 2)
        _, _, summary, problems = evidence.k6_window(path, WINDOW, RATE, require_traffic=False)
        self.assertEqual(problems, [])
        self.assertEqual(summary["low_traffic"], [
            f"k6 hizo {summary['requests'][target]} solicitudes a {target} de {RATE * WINDOW:.0f} previstas"
            for target in ("active", "preview")])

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
                         {"metadata.json", "metrics.json", "logs.jsonl", "run.json.gz", "export-completion.json"})
        completion = json.loads((run / 'export-completion.json').read_text())
        self.assertEqual(completion['run_id'], result['run_id'])
        self.assertGreater(evidence.epoch(completion['export_finished_at']), 0)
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

    def test_unhealthy_window_is_not_used_for_training(self):
        outage = {"statefulset_status": [raw(None, ["1", "0", "0", "1"])]}
        result, metrics, _ = self.export(overrides=outage)
        self.assertIs(metrics["health"]["postgres_shared_outage"], True)
        self.assertIn("PostgreSQL no estuvo listo", result["problems"])
        self.assertFalse((self.data / "ventanas.csv").exists())

    def old_format(self, run_id="train-r5-1"):
        """Convierte una exportación en una de la versión 1, con el pool en 0."""
        run = self.data / "runs" / run_id
        for name in ("metadata.json", "metrics.json"):
            document = json.loads((run / name).read_text(encoding="utf-8"))
            document.pop("evidence_version")
            document.pop("run_problems", None)
            for target in document.get("targets", {}).values():
                target["features"]["pool_active_mean"] = 0.0
            export_window.write_json(run / name, document)

    def reexport(self, overrides=None):
        return reexport.reexport(self.data, self.data.parent / f"{self.data.name}-v2",
                                 "commit", FakePrometheus(overrides), FakeLoki())

    def test_reexport_replaces_pool_without_touching_the_source(self):
        self.export()
        self.old_format()
        self.addCleanup(lambda: __import__("shutil").rmtree(output, ignore_errors=True))
        output = self.data.parent / f"{self.data.name}-v2"
        before = {p: p.read_bytes() for p in self.data.rglob("*") if p.is_file()}
        report = self.reexport({"usage_seconds_sum": [{"metric": {}, "value": [0, "0.003"]}]})
        self.assertEqual((report["recovered"], report["failed"]), (1, []))
        self.assertEqual(before, {p: p.read_bytes() for p in self.data.rglob("*") if p.is_file()})
        with (output / "ventanas.csv").open(encoding="utf-8", newline="") as stream:
            row, = csv.DictReader(stream)
        self.assertEqual((row["pool_active_mean"], row["heap_mib"]), ("0.003", "0.5"))
        metadata = json.loads((output / "runs/train-r5-1/metadata.json").read_text(encoding="utf-8"))
        self.assertEqual((metadata["evidence_version"], metadata["source_evidence_version"]), (2, 1))
        with self.assertRaises(ValueError):
            self.reexport()

    def test_reexport_detects_expired_or_changed_data(self):
        for overrides, text in (({"jvm_memory_used_bytes": []}, "heap_mib"),
                                ({"process_cpu_usage": [{"metric": {}, "value": [0, "0.9"]}]},
                                 "process_cpu_ratio")):
            with self.subTest(text), tempfile.TemporaryDirectory() as folder:
                self.data = Path(folder) / "data"
                self.export()
                self.old_format()
                report = self.reexport(overrides)
                self.assertEqual(report["recovered"], 0)
                self.assertIn(text, report["failed"][0])

    def test_reexport_keeps_discards_out_of_the_dataset(self):
        with tempfile.TemporaryDirectory() as folder:
            self.data = Path(folder) / "data"
            self.export(problems=["el Job de k6 falló o superó sus umbrales"])
            self.old_format()
            report = self.reexport()
            output = Path(folder) / "data-v2"
            self.assertEqual((report["recovered"], report["failed"]), (1, []))
            self.assertFalse((output / "ventanas.csv").exists())
            self.assertIn("train-r5-1", (output / "descartes.csv").read_text(encoding="utf-8"))
            metadata = json.loads((output / "runs/train-r5-1/metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["problems"], ["el Job de k6 falló o superó sus umbrales"])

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
