"""Evidencia de una versión durante una ventana: señales, series y logs.

El entrenamiento y la inferencia deben usar este módulo, para que las señales se
calculen siempre con las mismas consultas. Solo usa la biblioteca estándar.

Este módulo no recibe la falla inyectada: revelaría la respuesta al analizador.
"""

import json
import math
import re
import subprocess
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from k6_report import read_samples

# Mismo orden que reference_model.FEATURES (lo comprueba test_evidence.py).
FEATURES = ("vets_p95_ms", "process_cpu_ratio", "heap_mib", "gc_pause_seconds",
            "pool_active_mean")
# 1: pool_active_mean era el promedio de un indicador leído cada 15 s (casi siempre 0).
# 2: usa el tiempo acumulado de uso de las conexiones y agrega `health`.
# No se deben mezclar versiones entre entrenamiento, calibración y evaluación.
EVIDENCE_VERSION = 2
SCRAPE_SECONDS = 15
PODS_PER_VERSION = 2
MIN_COVERAGE = 0.9        # lecturas de Prometheus por pod
MIN_TRAFFIC = 0.7         # solicitudes a /vets.html frente a las esperadas
MIN_K6_COVERAGE = 0.95    # duración y cantidad de solicitudes de k6
VETS_SHARE = 0.9 / 6      # load.js: 90 % navega entre 6 rutas
LOG_PAGE = 1000


class EvidenceError(Exception):
    """No se pudo consultar Prometheus o Loki."""


class HttpSource:
    """Acceso directo por URL; es el que se usa dentro del clúster."""

    def __init__(self, base_url):
        self.base_url = base_url.rstrip("/")

    def get(self, path, **params):
        url = f"{self.base_url}{path}?{urllib.parse.urlencode(params)}"
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                return check_response(json.load(response))
        except (OSError, ValueError) as exc:
            raise EvidenceError(f"{path}: {exc}") from exc


class KubectlSource:
    """Acceso desde la VM por la API de Kubernetes, sin port-forward."""

    def __init__(self, service, namespace="monitoring", context="kind-petclinic"):
        self.context = context
        self.prefix = f"/api/v1/namespaces/{namespace}/services/{service}/proxy"

    def get(self, path, **params):
        url = f"{self.prefix}{path}?{urllib.parse.urlencode(params)}"
        command = ["kubectl", "--context", self.context, "--request-timeout=30s",
                   "get", "--raw", url]
        try:
            result = subprocess.run(command, check=True, capture_output=True, timeout=60)
            return check_response(json.loads(result.stdout))
        except subprocess.CalledProcessError as exc:
            detail = exc.stderr.decode("utf-8", "replace").strip()
            raise EvidenceError(f"{path}: {detail}") from exc
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            raise EvidenceError(f"{path}: {exc}") from exc


def check_response(body):
    if not isinstance(body, dict) or body.get("status") != "success":
        raise EvidenceError(f"respuesta inválida: {str(body)[:200]}")
    return body["data"]["result"]


def epoch(value):
    """Hora ISO 8601, incluso con nanosegundos, en segundos desde 1970."""
    match = re.fullmatch(r"(.+T\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)", value)
    if not match:
        raise ValueError(f"hora inválida: {value}")
    base, fraction, zone = match.groups()
    moment = datetime.fromisoformat(base + ("+00:00" if zone == "Z" else zone))
    return moment.timestamp() + float(f"0.{fraction or 0}")


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="milliseconds")


def selector(pod_hash):
    if not re.fullmatch(r"[a-z0-9]+", pod_hash):
        raise ValueError(f"hash de pods inválido: {pod_hash!r}")
    return f'namespace="petclinic",rollouts_pod_template_hash="{pod_hash}"'


def feature_queries(pod_hash, window):
    s = selector(pod_hash)
    w = f"[{window}s]"
    return {
        "vets_p95_ms": "1000 * histogram_quantile(0.95, sum by (le) (increase("
                       f'http_server_requests_seconds_bucket{{{s},uri="/vets.html",method="GET"}}{w})))',
        "process_cpu_ratio": f"avg(avg_over_time(process_cpu_usage{{{s}}}{w}))",
        "heap_mib": "avg(sum by (pod) (avg_over_time("
                    f'jvm_memory_used_bytes{{{s},area="heap"}}{w}))) / 1048576',
        "gc_pause_seconds": f"avg(sum by (pod) (increase(jvm_gc_pause_seconds_sum{{{s}}}{w})))",
        # Segundos de uso / segundos de ventana = conexiones ocupadas en promedio por pod.
        # El uso se suma al devolver la conexión, así que no depende del instante de lectura.
        "pool_active_mean": "avg(sum by (pod) (increase("
                            f"hikaricp_connections_usage_seconds_sum{{{s}}}{w}))) / {window}",
    }


def quality_queries(pod_hash, window):
    s = selector(pod_hash)
    w = f"[{window}s]"
    return {
        "samples_by_pod": f"sum by (pod) (count_over_time(process_cpu_usage{{{s}}}{w}))",
        "vets_requests": "sum(increase(http_server_requests_seconds_count"
                         f'{{{s},uri="/vets.html",method="GET"}}{w}))',
    }


def series_queries(pod_hash):
    s = selector(pod_hash)
    return {
        "up": f"up{{{s}}}",
        "heap_used_bytes": f'sum by (pod) (jvm_memory_used_bytes{{{s},area="heap"}})',
        "heap_max_bytes": f'sum by (pod) (jvm_memory_max_bytes{{{s},area="heap"}} > 0)',
        # Puede no existir con todos los recolectores: en ese caso queda vacía.
        "heap_after_gc": f'{{__name__=~"jvm_memory_usage_after_gc.*",{s}}}',
        "process_cpu_ratio": f"process_cpu_usage{{{s}}}",
        "gc_pause_seconds_total": f"sum by (pod) (jvm_gc_pause_seconds_sum{{{s}}})",
        "pool_active": f"hikaricp_connections_active{{{s}}}",
        "pool_pending": f"hikaricp_connections_pending{{{s}}}",
        "pool_max": f"hikaricp_connections_max{{{s}}}",
        "pool_usage_seconds_total": f"hikaricp_connections_usage_seconds_sum{{{s}}}",
        "pool_usage_count": f"hikaricp_connections_usage_seconds_count{{{s}}}",
        "pool_timeouts_total": f"hikaricp_connections_timeout_total{{{s}}}",
        "http_requests_total": "sum by (pod, uri, method, status) "
                               f"(http_server_requests_seconds_count{{{s}}})",
        "restarts_total": "kube_pod_container_status_restarts_total"
                          f'{{namespace="petclinic",pod=~"petclinic-{pod_hash}-.+"}}',
    }


def instant(prometheus, query, at):
    return prometheus.get("/api/v1/query", query=query, time=f"{at:.3f}")


def single_value(result):
    """Valor único y finito; None si falta. Un dato faltante nunca se reemplaza por 0."""
    if len(result) != 1:
        return None
    value = float(result[0]["value"][1])
    return value if math.isfinite(value) else None


def collect_target(prometheus, pod_hash, start, end, rate):
    """Señales, calidad y series de una versión en [start, end]."""
    window = round(end - start)
    if window <= 0:
        raise ValueError("la ventana debe terminar después de empezar")
    queries = feature_queries(pod_hash, window)
    checks = quality_queries(pod_hash, window)
    features = {name: single_value(instant(prometheus, query, end))
                for name, query in queries.items()}
    samples = {row["metric"].get("pod", "?"): float(row["value"][1])
               for row in instant(prometheus, checks["samples_by_pod"], end)}
    requests = single_value(instant(prometheus, checks["vets_requests"], end))

    problems = [f"falta la señal {name}" for name, value in features.items() if value is None]
    problems += [f"señal negativa: {name}" for name, value in features.items()
                 if value is not None and value < 0]
    cpu = features["process_cpu_ratio"]
    if cpu is not None and cpu > 1:
        problems.append("CPU mayor que 1")
    if len(samples) != PODS_PER_VERSION:
        problems.append(f"se esperaban {PODS_PER_VERSION} pods y hay {len(samples)}")
    needed = MIN_COVERAGE * window / SCRAPE_SECONDS
    problems += [f"huecos en {pod}: {count:.0f} lecturas de {window / SCRAPE_SECONDS:.0f}"
                 for pod, count in sorted(samples.items()) if count < needed]
    expected = rate * VETS_SHARE * window
    if requests is None or requests < MIN_TRAFFIC * expected:
        found = "ninguna" if requests is None else f"{requests:.0f}"
        problems.append(f"poco tráfico en /vets.html: {found} de {expected:.0f} esperadas")

    all_series = series_queries(pod_hash)
    series = {name: prometheus.get("/api/v1/query_range", query=query, start=f"{start:.3f}",
                                   end=f"{end:.3f}", step=SCRAPE_SECONDS)
              for name, query in all_series.items()}
    return {
        "hash": pod_hash,
        "features": features,
        "quality": {"samples_by_pod": samples, "vets_requests": requests,
                    "vets_requests_expected": expected, "problems": problems},
        "series": series,
        "queries": {"features": queries, "quality": checks, "series": all_series},
    }


def health_queries(pod_hash):
    selector(pod_hash)  # valida el hash
    return {
        "ready_replicas": "kube_replicaset_status_ready_replicas"
                          f'{{namespace="petclinic",replicaset="petclinic-{pod_hash}"}}',
        "restarts": "kube_pod_container_status_restarts_total"
                    f'{{namespace="petclinic",container="petclinic",pod=~"petclinic-{pod_hash}-.+"}}',
    }


# La misma fuente que la alerta PostgresDown. La serie sigue existiendo al escalar a 0.
POSTGRES_QUERY = ('kube_statefulset_status_replicas_ready'
                  '{namespace="petclinic",statefulset="petclinic-db"}')


def raw_samples(prometheus, query, start, end, label=None):
    """Lecturas originales en (start, end], agrupadas por etiqueta, y la última anterior.

    No usa query_range porque repite el último valor hasta 5 min y ocultaría los huecos.
    """
    lookback = round(end - start) + 2 * SCRAPE_SECONDS
    inside, before = {}, {}
    for row in instant(prometheus, f"{query}[{lookback}s]", end):
        key = row["metric"].get(label, "") if label else ""
        for at, value in row["values"]:
            at, value = float(at), float(value)
            if not math.isfinite(value):
                continue
            if at > start:
                inside.setdefault(key, []).append((at, value))
            elif key not in before or at > before[key][0]:
                before[key] = (at, value)
    return {key: sorted(values) for key, values in inside.items()}, before


def collect_health(prometheus, hashes, start, end):
    """Salud observada, en el formato que leen los guardarraíles, y su detalle.

    Un problema observado siempre se informa. Para afirmar que no hubo problemas se exige
    cobertura suficiente; si falta, el campo queda ausente (nunca 0 ni false).
    Solo describe lo observado: decidir a qué versión se atribuye le toca al guardarraíl.
    """
    expected = (end - start) / SCRAPE_SECONDS
    needed = MIN_COVERAGE * expected
    health, detail = {}, {}

    found, _ = raw_samples(prometheus, POSTGRES_QUERY, start, end)
    samples = found.get("", [])
    down = [at for at, value in samples if value < 1]
    if down or len(samples) >= needed:
        health["postgres_shared_outage"] = bool(down)
    detail["postgres"] = {
        "samples": len(samples), "samples_expected": expected,
        "not_ready_samples": len(down),
        "first_not_ready": iso(down[0]) if down else None,
        "last_not_ready": iso(down[-1]) if down else None,
        "query": POSTGRES_QUERY,
    }

    for target, pod_hash in hashes.items():
        queries = health_queries(pod_hash)
        found, _ = raw_samples(prometheus, queries["ready_replicas"], start, end)
        ready = [value for _, value in found.get("", [])]
        missing = max((PODS_PER_VERSION - value for value in ready), default=0)
        observed = health[target] = {}
        if missing > 0 or len(ready) >= needed:
            observed["pods_down"] = int(max(missing, 0))

        counters, before = raw_samples(prometheus, queries["restarts"], start, end, "pod")
        restarts = {}
        for pod, values in counters.items():
            # Sin lectura previa, la primera sirve de base: no se cuentan reinicios anteriores.
            steps = ([before[pod]] if pod in before else []) + values
            restarts[pod] = int(sum(max(0, b[1] - a[1]) for a, b in zip(steps, steps[1:])))
        total = sum(restarts.values())
        count = sum(len(values) for values in counters.values())
        if total or count >= needed * PODS_PER_VERSION:
            observed["restarts"] = total
        detail[target] = {
            "pods_expected": PODS_PER_VERSION, "ready_samples": len(ready),
            "min_ready": int(min(ready)) if ready else None,
            "not_ready_samples": sum(value < PODS_PER_VERSION for value in ready),
            "restarts_by_pod": restarts, "restart_samples": count,
            "samples_expected": expected, "queries": queries,
        }
    return health, detail


def unhealthy_reasons(health):
    """Problemas observados que impiden usar una ventana como referencia sana."""
    reasons = ["PostgreSQL no estuvo listo"] if health.get("postgres_shared_outage") else []
    for target in ("active", "preview"):
        for field in ("pods_down", "restarts"):
            if health[target].get(field):
                reasons.append(f"{target}: {field}={health[target][field]}")
    return reasons


def log_query(hashes):
    pattern = "|".join(sorted(hashes.values()))
    for pod_hash in hashes.values():
        selector(pod_hash)  # valida antes de construir la consulta
    return ('{namespace="petclinic",app="petclinic",level=~"WARN|ERROR",'
            f'rollouts_pod_template_hash=~"{pattern}"}}')


def collect_logs(loki, hashes, start, end):
    """Logs WARN y ERROR de ambas versiones, en orden. `hashes` es {target: hash}."""
    targets = {pod_hash: target for target, pod_hash in hashes.items()}
    query = log_query(hashes)
    cursor, finish = int(start * 1e9), int(end * 1e9)
    seen, logs = set(), []
    while cursor < finish:
        streams = loki.get("/loki/api/v1/query_range", query=query, start=cursor, end=finish,
                           limit=LOG_PAGE, direction="forward")
        page = [(int(at), line, stream["stream"]) for stream in streams
                for at, line in stream["values"]]
        fresh = 0
        for at, line, labels in sorted(page, key=lambda item: item[0]):
            pod_hash = labels["rollouts_pod_template_hash"]
            key = (at, labels.get("pod"), line)
            if key in seen:
                continue
            seen.add(key)
            fresh += 1
            logs.append({"time_ns": str(at), "target": targets[pod_hash], "hash": pod_hash,
                         "pod": labels.get("pod"), "level": labels.get("level"), "line": line})
        if len(page) < LOG_PAGE:
            return logs
        if not fresh:
            raise EvidenceError("más logs con la misma hora de los que entran en una página")
        # Se repite la última hora: varias líneas pueden compartirla.
        cursor = max(at for at, _, _ in page)
    return logs


def k6_window(path, window, rate, require_traffic=True):
    """(inicio, fin, resumen, problemas) de la ventana medida, según el archivo de k6.

    En la evaluación, una app lenta o caída hace que k6 envíe menos solicitudes. Es un efecto
    de la falla: con require_traffic=False queda en el resumen y no invalida la ventana.
    """
    first = last = None
    counts = {"active": 0, "preview": 0}
    versions = {}
    for sample in read_samples(path):
        at = epoch(sample["time"])
        first = at if first is None else min(first, at)
        last = at if last is None else max(last, at)
        counts[sample["target"]] += 1
        versions.setdefault(sample["target"], set()).add(sample["version"])
    if first is None:
        raise ValueError("el archivo de k6 no tiene solicitudes")
    problems, low_traffic = [], []
    if last - first < MIN_K6_COVERAGE * window:
        problems.append(f"k6 duró {last - first:.0f} s de {window} s")
    for target, count in counts.items():
        if count < MIN_K6_COVERAGE * rate * window:
            low_traffic.append(f"k6 hizo {count} solicitudes a {target} de "
                               f"{rate * window:.0f} previstas")
        if len(versions.get(target, ())) != 1:
            problems.append(f"se esperaba una sola versión en {target}")
    summary = {"requests": counts, "last_request": iso(last),
               "versions": {target: sorted(found) for target, found in versions.items()},
               "low_traffic": low_traffic}
    if require_traffic or not all(counts.values()):
        problems += low_traffic
    return first, first + window, summary, problems
