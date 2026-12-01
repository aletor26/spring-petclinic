import json
import tempfile
import unittest
from pathlib import Path

from signal_examples import write_case
from signals.runner import run


class ExportReaderTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name) / "corrida"
        write_case(self.folder, "regresion")
        original = json.loads((self.folder / "metrics.json").read_text())
        start = 1767225600
        self.meta = {"active_hash": "aaa", "preview_hash": "bbb", "k6": {"requests": original["requests"]},
                     "start": "2026-01-01T00:00:00Z", "end": "2026-01-01T00:10:00Z"}
        self.metrics = {"start": self.meta["start"], "end": self.meta["end"], "targets": {}}
        for target, pods in original["heap_mib"].items():
            series = [{"metric": {"pod": pod}, "values": [[start+t, str(v*1048576)] for t,v in points]}
                      for pod, points in pods.items()]
            self.metrics["targets"][target] = {"hash": "aaa" if target == "active" else "bbb",
                                              "series": {"heap_used_bytes": series, "heap_after_gc": []}}
        (self.folder / "logs.jsonl").write_text("")

    def read(self):
        for name, value in (("metadata", self.meta), ("metrics", self.metrics)):
            (self.folder / f"{name}.json").write_text(json.dumps(value))
        return {s["name"]: s for s in run(self.folder)}

    def test_export_heap_missing_health_and_empty_logs(self):
        s = self.read()
        self.assertTrue(s["memory"]["regression"])
        self.assertTrue(s["latency"]["regression"])
        self.assertEqual((s["logs"]["status"], s["logs"]["regression"]), ("ok", False))
        self.assertEqual(s["guardrails"]["status"], "insufficient")
        self.meta.update(fault="unrelated", condition="healthy", run_id="unrelated", preview_version="unrelated")
        self.assertEqual(s, self.read())

    def test_wrong_revision_and_mismatched_window(self):
        self.metrics["targets"]["active"]["hash"] = "foreign"
        self.assertEqual(self.read()["memory"]["status"], "error")
        self.metrics["targets"]["active"]["hash"] = "aaa"
        self.metrics["end"] = "2026-01-01T00:03:00Z"
        self.assertEqual(self.read()["logs"]["status"], "error")

    def test_ecs_logs_use_message_and_exclude_expected_failures(self):
        def write(message):
            item = {"time_ns":"123", "target":"preview", "hash":"bbb", "pod":"p", "level":"ERROR",
                    "line":json.dumps({"message":message, "version":"unused"})}
            (self.folder / "logs.jsonl").write_text((json.dumps(item) + "\n") * 3)
        write("GET /oups 500")
        self.assertFalse(self.read()["logs"]["regression"])
        write("GET /visits 503")
        self.assertTrue(self.read()["logs"]["regression"])

    def test_oups_signature_preserves_other_http_errors(self):
        expected = "Expected: controller used to showcase what happens when an exception is thrown"
        frame = "at org.springframework.samples.petclinic.system.CrashController.triggerException(CrashController.java:31)"
        for reason, stack, regression in ((expected, frame, False), ("SQL timeout", frame, True),
                                          (expected, "at VisitController.save(VisitController.java:42)", True)):
            with self.subTest(reason=reason, stack=stack):
                ecs = {"message": "Servlet.service() threw exception", "error.type": "java.lang.RuntimeException",
                       "error.message": reason, "error.stack_trace": stack}
                row = {"target": "preview", "hash": "bbb", "level": "ERROR", "line": json.dumps(ecs)}
                (self.folder / "logs.jsonl").write_text((json.dumps(row) + "\n") * 3)
                self.assertEqual(self.read()["logs"]["regression"], regression)
                ecs["error"] = {"type": ecs.pop("error.type"), "message": ecs.pop("error.message"),
                                "stack_trace": ecs.pop("error.stack_trace")}
                row["line"] = json.dumps(ecs)
                (self.folder / "logs.jsonl").write_text((json.dumps(row) + "\n") * 3)
                self.assertEqual(self.read()["logs"]["regression"], regression)
