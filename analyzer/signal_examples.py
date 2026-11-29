"""Genera cuatro exportaciones sintéticas en un directorio de pruebas nuevo."""

import argparse
from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path


CASES = ("sana", "regresion", "incompleta", "postgres-compartida")
TARGETS = ("active", "preview")


def write_case(folder, case):
    folder.mkdir()
    short = case == "incompleta"
    outage = case == "postgres-compartida"
    slots = 4 if short else 60
    health = {target: {"pods_down": 0, "restarts": 0} for target in TARGETS}
    health["postgres_shared_outage"] = outage
    heap = {}
    for target in TARGETS:
        if short and target == "preview":
            continue
        growth = int(target == "preview" and case == "regresion")
        heap[target] = {f"{target}-{pod}": [[15*i, 60 + i % 4 + i*growth] for i in range(40)]
                        for pod in range(2)}
    meta = dict(stable_hash="aaa", preview_hash="bbb", run_id=f"sintetica-{case}")
    metrics = dict(health=health, heap_mib=heap, requests=dict.fromkeys(TARGETS, slots),
                   logs_complete=dict.fromkeys(TARGETS, not short))
    for name, doc in (("metadata", meta), ("metrics", metrics)):
        (folder / f"{name}.json").write_text(json.dumps(doc, indent=2), encoding="utf-8")
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with gzip.open(folder / "sintetica_v2_preview-bbb_stable-aaa.json.gz", "wt", encoding="utf-8") as file:
        for slot in range(slots):
            stamp = (start + timedelta(seconds=10 * slot)).isoformat()
            for target in TARGETS:
                tags = dict(target=target, version="v1" if target == "active" else "v2", method="POST",
                            route="POST /owners/{id}/pets/{id}/visits/new", status="503" if outage else "200")
                duration = 130 if target == "preview" and case == "regresion" else 80
                for metric, value, labels in (("http_req_duration", duration, tags),
                                              ("checks", int(not outage), dict(tags, check="visita registrada"))):
                    point = dict(type="Point", metric=metric, data=dict(time=stamp, value=value, tags=labels))
                    file.write(json.dumps(point) + "\n")
    event = json.dumps(dict(hash="bbb", level="ERROR", message="Fallo HTTP al guardar visita"))
    (folder / "logs.jsonl").write_text((event + "\n") * 3 if case == "regresion" else "", encoding="utf-8")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("destination", type=Path)
    args = cli.parse_args()
    args.destination.mkdir(parents=True, exist_ok=False)
    for case in CASES:
        write_case(args.destination / case, case)
