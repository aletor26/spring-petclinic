"""Recolecta sin supervisión las ventanas sanas de train y calibration.

Requiere una preview sana en pausa (bg.sh deploy sin --fault, sin promover). En cada corrida:
limpia las visitas de k6, reinicia los pods de ambas versiones, ejecuta el mismo Job de k6
que usa el AnalysisTemplate y guarda solo la fila de active.

Reiniciar los pods hace independientes las corridas y deja a active en las mismas condiciones
que las previews que se evaluarán: recién iniciada y con el mismo calentamiento.

Se puede volver a ejecutar si se corta: continúa con las filas que faltan.
"""

import argparse
import csv
import json
import re
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from evidence import PODS_PER_VERSION, EvidenceError
from export_window import (DATA, REPO, delete_reader, ensure_reader, export_run, git_commit,
                           kubectl, kubectl_json, seconds)

LOADS = (3, 5, 10)
# Con 5 turnos de partición y 3 cargas, cada 15 corridas hay 9 de train y 6 de
# calibration, repartidas por igual entre las cargas.
SPLITS = ("train", "calibration", "train", "calibration", "train")
MAX_FAILURES = 3
HASH_LABEL = "rollouts-pod-template-hash"


def log(message):
    print(f"[{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC] {message}", flush=True)


def build_plan(total):
    return [(SPLITS[i % len(SPLITS)], LOADS[i % len(LOADS)]) for i in range(total)]


def remaining(plan, dataset):
    """Corridas del plan que todavía no tienen una fila válida, en el mismo orden."""
    done = Counter()
    if dataset.exists():
        with dataset.open(encoding="utf-8", newline="") as stream:
            done.update((row["split"], row["load_profile"]) for row in csv.DictReader(stream))
    pending = []
    for split, rate in plan:
        if done[split, f"r{rate}"] > 0:
            done[split, f"r{rate}"] -= 1
        else:
            pending.append((split, rate))
    return pending


def container_env(pod_spec, name):
    return next((e.get("value", "") for e in pod_spec["containers"][0].get("env", [])
                 if e["name"] == name), "")


def ready_pods(pod_hash):
    """Pods listos de una versión; None mientras haya pods que no estén listos."""
    items = kubectl_json("get", "pods", "-l", f"app=petclinic,{HASH_LABEL}={pod_hash}")["items"]
    for pod in items:
        ready = any(c["type"] == "Ready" and c["status"] == "True"
                    for c in pod["status"].get("conditions", []))
        if pod["metadata"].get("deletionTimestamp") or not ready:
            return None
    return items


def rollout_state():
    """Comprueba que haya dos versiones sanas y una promoción en pausa."""
    rollout = kubectl_json("get", "rollout", "petclinic")
    status = rollout["status"]
    stable, preview = status.get("stableRS"), status.get("currentPodHash")
    if status.get("phase") != "Paused" or not stable or stable == preview:
        raise RuntimeError("se necesita una preview sana en pausa: usa bg.sh deploy y no la promuevas")
    versions = {}
    for target, pod_hash in (("active", stable), ("preview", preview)):
        pods = ready_pods(pod_hash)
        if not pods or len(pods) != PODS_PER_VERSION:
            raise RuntimeError(f"{target} no tiene {PODS_PER_VERSION} pods listos")
        if any(container_env(pod["spec"], "FAULT") for pod in pods):
            raise RuntimeError(f"{target} tiene una falla activada: no sirve para entrenar")
        annotations = pods[0]["metadata"].get("annotations", {})
        versions[target] = {"hash": pod_hash,
                            "version": container_env(pods[0]["spec"], "INFO_APP_VERSION"),
                            "image": pods[0]["spec"]["containers"][0]["image"],
                            "commit": annotations.get("petclinic/commit", "")}
    return versions


def restart_pods(versions, timeout=300):
    hashes = [info["hash"] for info in versions.values()]
    kubectl("delete", "pod", "-l", f"app=petclinic,{HASH_LABEL} in ({','.join(hashes)})",
            "--timeout=120s", timeout=150)
    deadline = time.time() + timeout
    while time.time() < deadline:
        pods = [ready_pods(pod_hash) for pod_hash in hashes]
        if all(found and len(found) == PODS_PER_VERSION for found in pods):
            return
        time.sleep(5)
    raise RuntimeError("los pods no estuvieron listos a tiempo después del reinicio")


def build_job(template, name, args):
    """Job con la misma especificación de k6 que usa el análisis previo."""
    metric = next(m for m in template["spec"]["metrics"] if m["name"] == "k6-window")
    text = json.dumps(metric["provider"]["job"]["spec"])
    for key, value in args.items():
        if not re.fullmatch(r"[\w.-]+", value):
            raise ValueError(f"valor inválido para {key}: {value!r}")
        text = text.replace("{{args.%s}}" % key, value)
    if "{{" in text:
        raise ValueError("el AnalysisTemplate tiene argumentos que el recolector no conoce")
    spec = json.loads(text)
    spec["activeDeadlineSeconds"] = seconds(args["warmup"]) + seconds(args["window"]) + 300
    return {"apiVersion": "batch/v1", "kind": "Job",
            "metadata": {"name": name, "labels": {"app": "dataset-k6"}}, "spec": spec}


def run_job(job):
    """Ejecuta el Job y devuelve (terminó bien, nombre del archivo de k6)."""
    name = job["metadata"]["name"]
    limit = job["spec"]["activeDeadlineSeconds"] + 120
    kubectl("create", "-f", "-", stdin=json.dumps(job).encode())
    try:
        deadline = time.time() + limit
        while time.time() < deadline:
            time.sleep(10)
            conditions = kubectl_json("get", "job", name)["status"].get("conditions", [])
            finished = {c["type"] for c in conditions if c["status"] == "True"}
            if finished & {"Complete", "Failed"}:
                output = kubectl("logs", f"job/{name}").decode("utf-8", "replace")
                found = re.search(r"-> /results/([\w.-]+\.json\.gz)", output)
                return "Complete" in finished, found[1] if found else None
        raise RuntimeError(f"el Job {name} no terminó a tiempo")
    finally:
        kubectl("delete", "job", name, "--ignore-not-found")


def collect_one(split, rate, window, warmup, dataset, commit):
    before = rollout_state()
    subprocess.run(["bash", str(REPO / "k8s/bluegreen/bg.sh"), "clean"], check=True,
                   capture_output=True, timeout=120)
    restart_pods(before)
    ensure_reader()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")
    run_id = f"{split}-r{rate}-{stamp}"
    active, preview = before["active"], before["preview"]
    template = kubectl_json("get", "analysistemplate", "smoke-tests")
    job = build_job(template, f"k6-{run_id}", {
        "window": window, "warmup": warmup, "rate": str(rate),
        "preview-version": preview["version"], "preview-hash": preview["hash"],
        "stable-hash": active["hash"],
    })
    succeeded, k6_name = run_job(job)

    problems = [] if succeeded else ["el Job de k6 falló o superó sus umbrales"]
    try:
        if rollout_state() != before:
            problems.append("las versiones cambiaron durante la corrida")
    except RuntimeError as exc:
        problems.append(f"el clúster cambió durante la corrida: {exc}")
    metadata = {
        "run_id": run_id, "split": split, "condition": "healthy", "fault": "none",
        "load_profile": f"r{rate}", "rate": str(rate), "window": window, "warmup": warmup,
        "active_version": active["version"], "preview_version": preview["version"],
        "active_hash": active["hash"], "preview_hash": preview["hash"],
        "commit": active["commit"], "image": active["image"],
        "collector_commit": commit, "pods_restarted": True,
    }
    result, _, _ = export_run(metadata, k6_name, "active", dataset, problems=problems)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--total", type=int, default=50,
                        help="50 = 30 train + 20 calibration; 30 = 18 + 12")
    parser.add_argument("--window", default="10m")
    parser.add_argument("--warmup", default="2m")
    parser.add_argument("--max-hours", type=float, default=12,
                        help="no empieza corridas nuevas que terminarían después de este límite")
    parser.add_argument("--dataset", type=Path, default=DATA / "ventanas.csv")
    parser.add_argument("--dry-run", action="store_true",
                        help="comprobar el clúster y mostrar lo pendiente, sin ejecutar nada")
    args = parser.parse_args()
    try:
        pending = remaining(build_plan(args.total), args.dataset)
        per_run = seconds(args.warmup) + seconds(args.window) + 120
        versions = rollout_state()
        commit = git_commit()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Error: {exc}\n")
    count = Counter(split for split, _ in pending)
    log(f"active={versions['active']['version']} preview={versions['preview']['version']} "
        f"commit={commit}")
    log(f"Pendientes: {len(pending)} ({count['train']} train, {count['calibration']} calibration); "
        f"~{len(pending) * per_run / 3600:.1f} h")
    if commit.endswith("-dirty"):
        parser.exit(1, "Error: hay cambios sin commit; no se podría reproducir el dataset\n")
    if args.dry_run:
        log("Primeras corridas: " + ", ".join(f"{s} r{r}" for s, r in pending[:6]))
        return 0

    limit = time.time() + args.max_hours * 3600
    failures = 0
    try:
        while pending:
            if time.time() + per_run > limit:
                log("Límite de tiempo alcanzado")
                break
            split, rate = pending[0]
            log(f"Empieza {split} r{rate}; quedan {len(pending)}")
            try:
                result = collect_one(split, rate, args.window, args.warmup, args.dataset, commit)
                valid = result["valid_window"]
                log(f"{result['run_id']}: " + ("válida" if valid
                    else "descartada: " + " | ".join(result["problems"])))
            except (EvidenceError, KeyError, OSError, RuntimeError, ValueError,
                    subprocess.SubprocessError) as exc:
                valid = False
                log(f"Error en la corrida: {exc}")
            failures = 0 if valid else failures + 1
            if failures == MAX_FAILURES:
                log(f"{MAX_FAILURES} corridas seguidas sin éxito: se detiene para revisarlas")
                return 1
            pending = remaining(build_plan(args.total), args.dataset)
    finally:
        try:
            delete_reader()
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            log(f"Aviso: no se pudo borrar el pod lector: {exc}")
    log("Recolección completa" if not pending else f"Quedaron {len(pending)} corridas pendientes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
