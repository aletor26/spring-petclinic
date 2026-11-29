"""Compara decisiones de cuatro configuraciones sobre las mismas corridas."""

import argparse
import csv
import json
from pathlib import Path


CONFIGS = ("A", "B", "C_sin_IF", "C_completa")


def summarize(rows, config):
    counts = dict(tp=0, fp=0, tn=0, fn=0, sin_decision=0)
    for row in rows:
        actual, expected = row[config], row["esperada"]
        if actual == "":
            counts["sin_decision"] += 1
        elif actual == "1":
            counts["tp" if expected == "1" else "fp"] += 1
        else:
            counts["fn" if expected == "1" else "tn"] += 1
    tp, fp, tn, fn = (counts[k] for k in ("tp", "fp", "tn", "fn"))
    def ratio(n, d):
        return n / d if d else None
    return dict(**counts, total=len(rows), cobertura=ratio(tp + fp + tn + fn, len(rows)),
                deteccion=ratio(tp, tp + fn), tasa_fp=ratio(fp, fp + tn), precision=ratio(tp, tp + fp))


def compare(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        required = {"run_id", "escenario", "esperada", *CONFIGS}
        if not required.issubset(reader.fieldnames or []):
            raise ValueError(f"Se requieren las columnas {sorted(required)}")
        rows = list(reader)
    if not rows:
        raise ValueError("Faltan corridas")
    runs = set()
    for row in rows:
        run = row["run_id"]
        if not run.strip() or run in runs or not row["escenario"].strip():
            raise ValueError(f"Corrida duplicada o metadatos sin completar: {run}")
        runs.add(run)
        if row["esperada"] not in ("0", "1") or any(row[c] not in ("0", "1", "") for c in CONFIGS):
            raise ValueError(f"Decisión inválida: {run}")
    scenarios = sorted({r["escenario"] for r in rows})
    return {c: {"global": summarize(rows, c), "por_escenario":
               {s: summarize([r for r in rows if r["escenario"] == s], c) for s in scenarios}}
            for c in CONFIGS}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("csv", type=Path)
    args = cli.parse_args()
    try:
        print(json.dumps(compare(args.csv), indent=2, allow_nan=False))
    except (ValueError, OSError) as exc:
        cli.exit(1, f"Error: {exc}\n")
