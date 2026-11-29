import tempfile
import unittest
from pathlib import Path
from compare_runs import compare


class CompareTest(unittest.TestCase):
    def test_independent_runs_and_missing_decisions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "final.csv"
            rows = ("run_id,escenario,esperada,A,B,C_sin_IF,C_completa\n"
                    "uno,latency,1,0,1,1,1\ndos,healthy,0,0,0,0,1\ntres,latency,1,0,1,1,\n")
            path.write_text(rows, encoding="utf-8")
            report = compare(path)
            full = report["C_completa"]["global"]
            self.assertEqual((full["tp"], full["fp"], full["sin_decision"]), (1, 1, 1))
            self.assertEqual(full["cobertura"], 2 / 3)
            self.assertEqual(full["precision"], .5)
            self.assertEqual(report["A"]["por_escenario"]["latency"]["fn"], 2)
            self.assertIsNone(report["A"]["por_escenario"]["latency"]["tasa_fp"])
            path.write_text(rows + "uno,latency,1,0,1,1,1\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                compare(path)
