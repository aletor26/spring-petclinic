"""Vuelve a consultar Prometheus y Loki para ventanas ya exportadas.

Aplica las consultas actuales de evidence.py a las mismas ventanas y guarda el resultado en
una carpeta nueva. La carpeta original no se modifica. Hay que ejecutarlo antes de que venza
la retención de 48 h y nunca durante una medición.

Para comprobar que los datos originales siguen disponibles, las señales cuya fórmula no
cambió deben dar el mismo valor que antes y debe haber la misma cantidad de logs. La selección
de corridas tampoco cambia: una corrida descartada nunca vuelve al dataset.
"""

import argparse
import csv
import hashlib
import json
import math
import shutil
import subprocess
import sys
from pathlib import Path

from evidence import EVIDENCE_VERSION, FEATURES, EvidenceError, KubectlSource, epoch
from export_window import (DATA, DISCARD_COLUMNS, LOKI, PROMETHEUS, append_csv, export_run,
                           git_commit)

DISCARDS = "descartes.csv"
# Se vuelven a calcular, así que no se copian de los metadatos anteriores.
DERIVED = ("evidence_version", "run_problems", "row_target", "start", "end", "k6_file",
           "k6_sha256", "k6", "valid_window", "problems")
# La versión 1 no guardaba run_problems aparte.
RUN_PROBLEMS = ("el Job de k6 falló", "las versiones cambiaron", "el clúster cambió")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def run_problems(metadata):
    if "run_problems" in metadata:
        return metadata["run_problems"]
    return [p for p in metadata["problems"] if p.startswith(RUN_PROBLEMS)]


def differences(old, new, old_logs, new_logs):
    """Datos que ya no coinciden con la exportación original."""
    found = []
    same_pool = old.get("evidence_version", 1) == EVIDENCE_VERSION
    for field in ("start", "end"):
        if old[field] != new[field]:
            found.append(f"{field} cambió")
    for target, evidence in old["targets"].items():
        for name in FEATURES:
            if name == "pool_active_mean" and not same_pool:
                continue
            before, after = evidence["features"][name], new["targets"][target]["features"][name]
            equal = before == after if None in (before, after) else \
                math.isclose(before, after, rel_tol=1e-6, abs_tol=1e-12)
            if not equal:
                found.append(f"{target} {name}: {before} -> {after}")
    if old_logs != new_logs:
        found.append(f"logs: {old_logs} -> {new_logs}")
    return found


def reexport(source, output, commit, prometheus=None, loki=None):
    prometheus = prometheus or KubectlSource(PROMETHEUS)
    loki = loki or KubectlSource(LOKI)
    if output.exists():
        raise ValueError(f"ya existe {output}: usa una carpeta nueva")
    runs = [path for path in (source / "runs").glob("*/metadata.json")
            if not path.parent.name.startswith(".")]
    if not runs:
        raise ValueError(f"no hay corridas en {source / 'runs'}")
    documents = sorted(((path.parent, read_json(path)) for path in runs),
                       key=lambda item: epoch(item[1]["start"]))
    datasets, discarded = {}, {}
    for path in sorted(source.glob("*.csv")):
        for row in read_rows(path):
            if path.name == DISCARDS:
                discarded[row["run_id"]] = row
            elif datasets.setdefault(row["run_id"], path.name) != path.name:
                raise ValueError(f"{row['run_id']} aparece en más de un CSV")
    known = {metadata["run_id"] for _, metadata in documents}
    orphans = sorted((datasets.keys() | discarded.keys()) - known)
    if orphans:
        raise ValueError(f"hay filas sin su carpeta de evidencia: {orphans}")

    output.mkdir(parents=True)
    report = {"total": len(documents), "recovered": 0, "rows": 0, "incomplete_health": [],
              "failed": []}
    for folder, old in documents:
        run_id = old["run_id"]

        def copy(name, destination, folder=folder, expected=old["k6_sha256"]):
            shutil.copyfile(folder / name, destination)
            digest = hashlib.sha256(destination.read_bytes()).hexdigest()
            if digest != expected:
                raise ValueError(f"{name} no coincide con su sha256 original")
            return digest

        metadata = {key: value for key, value in old.items() if key not in DERIVED}
        metadata["source_evidence_version"] = old.get("evidence_version", 1)
        metadata["reexport_commit"] = commit
        dataset = output / datasets[run_id] if run_id in datasets else None
        try:
            old_metrics = read_json(folder / "metrics.json")
            with (folder / "logs.jsonl").open(encoding="utf-8") as stream:
                old_logs = sum(1 for _ in stream)
            new, metrics, logs = export_run(
                metadata, old["k6_file"], old["row_target"], dataset, data=output,
                fallback=(epoch(old["start"]), epoch(old["end"])), problems=run_problems(old),
                prometheus=prometheus, loki=loki, copy=copy, wait=False)
            if run_id in discarded and dataset is None:
                append_csv(output / DISCARDS, DISCARD_COLUMNS, discarded[run_id])
            found = differences(old_metrics, metrics, old_logs, len(logs))
            if dataset and not new["valid_window"]:
                found.append("salió del dataset: " + " | ".join(new["problems"]))
        except (EvidenceError, KeyError, OSError, RuntimeError, ValueError) as exc:
            found = [f"error: {exc}"]
        if found:
            report["failed"].append(f"{run_id}: " + "; ".join(found))
            continue
        report["recovered"] += 1
        report["rows"] += dataset is not None
        health = metrics["health"]
        if "postgres_shared_outage" not in health or any(
                len(health[target]) < 2 for target in ("active", "preview")):
            report["incomplete_health"].append(run_id)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, default=DATA)
    parser.add_argument("--output", type=Path, required=True, help="carpeta nueva, p. ej. data-v2")
    args = parser.parse_args()
    try:
        commit = git_commit()
        if commit.endswith("-dirty"):
            raise ValueError("hay cambios sin commit; no se podría reproducir el dataset")
        report = reexport(args.source, args.output, commit)
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Error: {exc}\n")
    print(f"Corridas recuperadas: {report['recovered']} de {report['total']}")
    print(f"Filas en los CSV: {report['rows']}")
    print(f"Con salud incompleta: {len(report['incomplete_health'])}")
    for run_id in report["incomplete_health"]:
        print(f"  {run_id}")
    if report["failed"]:
        print("NO usar esta carpeta para entrenar. Corridas con problemas:")
        for line in report["failed"]:
            print(f"  {line}")
        return 1
    print("Las otras 4 señales y la cantidad de logs coinciden con la exportación original")
    return 0


if __name__ == "__main__":
    sys.exit(main())
