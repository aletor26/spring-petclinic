"""Exporta la evidencia de un despliegue (piloto o corrida final) a data/runs/<run_id>.

Se ejecuta en la VM después de `bg.sh deploy`. Usa el AnalysisRun como run_id y agrega la
fila de preview al CSV indicado. Los pilotos y las corridas finales van en CSV distintos.
"""

import argparse
import csv
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from evidence import (EVIDENCE_VERSION, FEATURES, EvidenceError, KubectlSource,
                      collect_health, collect_logs, collect_target, epoch, iso, k6_window, log_query,
                      unhealthy_reasons)
from k6_report import json_lines

REPO = Path(__file__).resolve().parents[1]
RECORDS = REPO / "k8s/bluegreen/records/deployments.jsonl"
DATA = REPO / "data"
CONTEXT = "kind-petclinic"
NAMESPACE = "petclinic"
READER = "dataset-reader"
PROMETHEUS = "kps-kube-prometheus-stack-prometheus:9090"
LOKI = "loki:3100"
METADATA = ("run_id", "revision", "target", "load_profile", "split", "condition")
DISCARD_COLUMNS = ("run_id", "split", "load_profile", "condition", "problems")
HEALTHY_FAULTS = {"none", "oups"}
FAULTS = HEALTHY_FAULTS | {"latency", "slow-query", "visit-write", "heap-leak", "postgres-down"}
INGESTION_SECONDS = 30    # margen para que lleguen las últimas métricas y logs


def kubectl(*args, stdin=None, timeout=120):
    command = ["kubectl", "--context", CONTEXT, "-n", NAMESPACE, *args]
    result = subprocess.run(command, input=stdin, capture_output=True, timeout=timeout)
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"kubectl {' '.join(args[:3])}: {detail}")
    return result.stdout


def kubectl_json(*args):
    return json.loads(kubectl(*args, "-o", "json"))


def git_commit():
    def git(*args):
        return subprocess.run(["git", "-C", str(REPO), *args], check=True,
                              capture_output=True, text=True).stdout.strip()
    dirty = git("status", "--porcelain", "--untracked-files=no")
    return git("rev-parse", "HEAD") + ("-dirty" if dirty else "")


def seconds(value):
    match = re.fullmatch(r"(\d+)([sm])", value)
    if not match:
        raise ValueError(f"duración inválida: {value!r}")
    return int(match[1]) * (60 if match[2] == "m" else 1)


# ---------------------------------------------------------------- archivos de k6
def ensure_reader():
    """Pod que monta k6-results para copiar los archivos."""
    found = kubectl("get", "pod", READER, "--ignore-not-found", "-o", "jsonpath={.status.phase}")
    if found.strip() not in (b"", b"Running", b"Pending"):
        kubectl("delete", "pod", READER, "--ignore-not-found")
        found = b""
    if not found.strip():
        pod = {
            "apiVersion": "v1", "kind": "Pod", "metadata": {"name": READER},
            "spec": {
                "restartPolicy": "Always",
                "containers": [{
                    "name": "r", "image": "busybox:1.37",
                    "command": ["sh", "-c", "trap exit TERM; while :; do sleep 5; done"],
                    "volumeMounts": [{"name": "res", "mountPath": "/results", "readOnly": True}],
                }],
                "volumes": [{"name": "res", "persistentVolumeClaim": {"claimName": "k6-results"}}],
            },
        }
        kubectl("apply", "-f", "-", stdin=json.dumps(pod).encode())
    kubectl("wait", "--for=condition=Ready", f"pod/{READER}", "--timeout=120s", timeout=150)


def delete_reader():
    kubectl("delete", "pod", READER, "--ignore-not-found", "--wait=false")


def find_k6_file(suffix):
    names = kubectl("exec", READER, "--", "ls", "-1", "/results").decode().split()
    matches = [name for name in names if name.endswith(suffix)]
    if len(matches) > 1:
        raise RuntimeError(f"hay varios archivos de k6 para {suffix}: usa versiones con nombre nuevo")
    return matches[0] if matches else None


def copy_k6_file(name, destination):
    """Copia y compara el sha256: una copia de kubectl puede cortarse sin dar error."""
    if not re.fullmatch(r"[\w.-]+\.json\.gz", name):
        raise ValueError(f"nombre de archivo inesperado: {name!r}")
    remote = f"/results/{name}"
    for _ in range(3):
        expected = kubectl("exec", READER, "--", "sha256sum", remote).split()[0].decode()
        content = kubectl("exec", READER, "--", "cat", remote, timeout=300)
        if hashlib.sha256(content).hexdigest() == expected:
            destination.write_bytes(content)
            return expected
        time.sleep(2)
    raise RuntimeError(f"la copia de {name} no coincide con el original")


# ---------------------------------------------------------------- salida
def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                    encoding="utf-8")


def append_csv(path, columns, row):
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists() or path.stat().st_size == 0
    if not new:
        with path.open(encoding="utf-8", newline="") as stream:
            key = [name for name in ("run_id", "target") if name in columns]
            if any(all(old[k] == row[k] for k in key) for old in csv.DictReader(stream)):
                raise ValueError(f"{row['run_id']} ya está en {path}")
    with path.open("a", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n")
        if new:
            writer.writeheader()
        writer.writerow(row)
        stream.flush()
        os.fsync(stream.fileno())


def export_run(metadata, k6_name, row_target, dataset, data=DATA, fallback=None, problems=(),
               prometheus=None, loki=None, copy=copy_k6_file, wait=True):
    """Guarda la evidencia completa y, si la ventana es válida, agrega su fila al CSV.

    `fallback` es (inicio, fin) para cuando k6 no dejó un archivo utilizable: la evidencia
    se conserva para evaluar el sistema completo, pero no entra al CSV del modelo.
    `dataset=None` exporta la evidencia sin tocar ningún CSV.
    """
    run_id = metadata["run_id"]
    if not re.fullmatch(r"[A-Za-z0-9][\w.-]*", run_id):
        raise ValueError(f"run_id inválido: {run_id!r}")
    final = data / "runs" / run_id
    if final.exists():
        raise ValueError(f"ya existe {final}")
    prometheus = prometheus or KubectlSource(PROMETHEUS)
    loki = loki or KubectlSource(LOKI)
    partial = final.with_name(f".{run_id}.partial")
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir(parents=True)

    window, rate = seconds(metadata["window"]), int(metadata["rate"])
    run_problems = list(problems)   # detectados durante la corrida; no se pueden recalcular
    problems, k6, digest, span = list(problems), None, None, None
    if k6_name:
        digest = copy(k6_name, partial / k6_name)
        try:
            start, end, k6, found = k6_window(
                partial / k6_name, window, rate,
                require_traffic=metadata["split"] != "evaluation")
            span = (start, end)
            problems += found
        except (EOFError, OSError, ValueError, gzip.BadGzipFile) as exc:
            problems.append(f"archivo de k6 no utilizable: {exc}")
    else:
        problems.append("k6 no generó un archivo")
    if span is None:
        if fallback is None:
            raise RuntimeError("; ".join(problems))
        span = fallback
    start, end = span
    if wait:
        time.sleep(max(0, end + INGESTION_SECONDS - time.time()))

    hashes = {"active": metadata["active_hash"], "preview": metadata["preview_hash"]}
    metrics = {"evidence_version": EVIDENCE_VERSION,
               "start": iso(start), "end": iso(end), "targets": {}}
    for target, pod_hash in hashes.items():
        metrics["targets"][target] = collect_target(prometheus, pod_hash, start, end, rate)
    metrics["health"], metrics["health_detail"] = collect_health(prometheus, hashes, start, end)
    metrics['queries'] = {'logs': log_query(hashes)}
    if metadata["split"] != "evaluation":
        # En la evaluación, estos problemas son justo lo que se quiere detectar.
        problems += unhealthy_reasons(metrics["health"])
    row_evidence = metrics["targets"][row_target]
    problems += row_evidence["quality"]["problems"]
    logs = collect_logs(loki, hashes, start, end)

    complete = {**metadata, "evidence_version": EVIDENCE_VERSION,
                "run_problems": run_problems, "row_target": row_target, "start": iso(start), "end": iso(end),
                "k6_file": k6_name, "k6_sha256": digest, "k6": k6,
                "valid_window": not problems, "problems": problems}
    write_json(partial / "metadata.json", complete)
    write_json(partial / "metrics.json", metrics)
    with (partial / "logs.jsonl").open("w", encoding="utf-8") as stream:
        for entry in logs:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
    os.replace(partial, final)
    write_json(final / "export-completion.json", {"run_id": run_id, "export_finished_at": iso(time.time())})

    if dataset:
        if problems:
            append_csv(data / "descartes.csv", DISCARD_COLUMNS,
                       {**{k: metadata[k] for k in DISCARD_COLUMNS[:-1]},
                        "problems": " | ".join(problems)})
        else:
            row = {"run_id": run_id, "revision": hashes[row_target], "target": row_target,
                   **{k: metadata[k] for k in ("load_profile", "split", "condition")},
                   **row_evidence["features"]}
            append_csv(dataset, METADATA + FEATURES, row)
    return complete, metrics, logs


# ---------------------------------------------------------------- un despliegue
def select_deployment(records, analysis_run=None):
    deploys = [r for r in records if r.get("action") == "deploy"
               and (analysis_run is None or r.get("analysis_run") == analysis_run)]
    if not deploys:
        raise ValueError("no encuentro ese despliegue en deployments.jsonl")
    deploy = deploys[-1]
    missing = [k for k in ("analysis_run", "stable_hash", "preview_hash", "rate", "window")
               if not deploy.get(k)]
    if missing:
        raise ValueError(f"al despliegue le faltan datos: {missing}. ¿Se hizo con el bg.sh anterior?")
    return deploy


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analysis-run", help="por defecto, el del último deploy")
    parser.add_argument("--fault", choices=sorted(FAULTS),
                        help="solo para postgres-down y oups, que bg.sh no registra")
    parser.add_argument("--analyzer-url", help="API opcional con acceso a la misma carpeta de exportaciones")
    parser.add_argument("--no-analyzer", action="store_true", help="solo exportar; no evaluar ni consultar C")
    parser.add_argument("--frozen-commit", help="commit acordado por el equipo, necesario para evaluar finales")
    output = parser.add_mutually_exclusive_group(required=True)
    output.add_argument("--dataset", type=Path, help="p. ej. data/pilotos.csv o data/finales.csv")
    output.add_argument("--solo-evidencia", action="store_true",
                        help="exportar sin agregar filas (pruebas)")
    args = parser.parse_args()
    try:
        deploy = select_deployment([r for _, r in json_lines(RECORDS)], args.analysis_run)
        fault = args.fault or deploy["fault"]
        if deploy["fault"] != "none" and fault != deploy["fault"]:
            raise ValueError(f"el despliegue se hizo con --fault {deploy['fault']}")
        if fault not in FAULTS:
            raise ValueError(f"falla desconocida: {fault}")
        metadata = {
            "run_id": deploy["analysis_run"], "split": "evaluation",
            "condition": "healthy" if fault in HEALTHY_FAULTS else "fault", "fault": fault,
            "load_profile": f"r{deploy['rate']}", "rate": deploy["rate"],
            "window": deploy["window"], "warmup": deploy["warmup"],
            "active_version": deploy["active_version"], "preview_version": deploy["version"],
            "active_hash": deploy["stable_hash"], "preview_hash": deploy["preview_hash"],
            "commit": deploy["commit"], "image": deploy["image"],
            "collector_commit": git_commit(), "analysis_run": deploy["analysis_run"],
            "analysis_phase": deploy["analysis_phase"],
        }
        created = kubectl("get", "analysisrun", deploy["analysis_run"], "--ignore-not-found",
                          "-o", "jsonpath={.metadata.creationTimestamp}").decode()
        fallback = (epoch(created), epoch(deploy["time"])) if created else None
        suffix = (f"_{deploy['version']}_preview-{deploy['preview_hash']}"
                  f"_stable-{deploy['stable_hash']}.json.gz")
        ensure_reader()
        try:
            result, metrics, logs = export_run(metadata, find_k6_file(suffix), "preview",
                                               args.dataset, fallback=fallback)
        finally:
            delete_reader()
    except (EvidenceError, KeyError, OSError, RuntimeError, ValueError,
            subprocess.SubprocessError) as exc:
        parser.exit(1, f"Error: {exc}\n")

    print(f"Evidencia: data/runs/{result['run_id']}  ({result['start']} a {result['end']})")
    for target, evidence in metrics["targets"].items():
        print(f"  {target:8} {json.dumps(evidence['features'])}")
        print(f"           lecturas por pod: {evidence['quality']['samples_by_pod']}")
    print(f"  salud: {json.dumps(metrics['health'])}")
    print(f"  logs WARN/ERROR: {len(logs)}")
    print("Ventana válida" if result["valid_window"]
          else "Ventana NO válida: " + " | ".join(result["problems"]))
    # También se ejecuta cuando k6/AnalysisRun terminó Failed. C no cambia ese resultado.
    if not args.no_analyzer:
        from complete_export import complete_export
        try:
            complete_export(DATA / "runs" / result["run_id"], api=args.analyzer_url,
                            frozen_commit=args.frozen_commit)
        except Exception as exc:
            print(f'Aviso: exportación conservada; falló el aviso a C: {exc}', file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
