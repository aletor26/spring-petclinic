"""Límites críticos atribuibles a preview a partir de k6 y de la salud de pods."""

from collections import Counter
from urllib.parse import urlsplit

from k6_report import json_lines, read_samples
from .result import Insufficient, result, signal


@signal("guardrails")
def guardrails(k6_path, health):
    shared = health.get("postgres_shared_outage")
    if shared is True:
        raise Insufficient("PostgreSQL afecta a ambas versiones")
    if shared is None:
        raise Insufficient("Falta la observación de PostgreSQL en la ventana")
    if shared is not False:
        raise ValueError("postgres_shared_outage debe ser booleano")

    counts = {target: Counter() for target in ("active", "preview")}
    for sample in read_samples(k6_path):
        route = urlsplit(sample["route"].split(" ")[-1]).path
        if route == "/oups" or route == "/actuator" or route.startswith("/actuator/"):
            continue
        c = counts[sample["target"]]
        c["requests"] += 1
        c["5xx"] += 500 <= int(sample["status"]) < 600
    for _, point in json_lines(k6_path):
        if point.get("type") != "Point" or point.get("metric") != "checks":
            continue
        data = point["data"]
        tags = data["tags"]
        if tags.get("check") == "visita registrada" and tags.get("target") in counts:
            if data["value"] not in (0, 1):
                raise ValueError("check de visita inválido")
            c = counts[tags["target"]]
            c["visits"] += 1
            c["failed_visits"] += 1 - data["value"]

    issues = {}
    for target, c in counts.items():
        pods = health.get(target, {})
        observed = {}
        for field in ("restarts", "pods_down"):
            value = pods.get(field)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"{field} debe ser un conteo no negativo")
            observed[field] = None if value is None else value > 0
        observed["errores HTTP 5xx"] = c["5xx"] / c["requests"] > .01 if c["requests"] else None
        observed["visitas fallidas"] = c["failed_visits"] / c["visits"] > .005 if c["visits"] else None
        issues[target] = observed
    active, preview = issues["active"], issues["preview"]
    attributed = [k for k, bad in preview.items() if bad is True and active[k] is False]
    if attributed:
        return result("guardrails", attributed, critical=True)
    if any(v is None for side in issues.values() for v in side.values()):
        raise Insufficient("Faltan solicitudes, checks de visita o salud de pods")
    if any(active.values()):
        raise Insufficient("La versión de referencia también incumple un guardarraíl")
    return result("guardrails")
