"""Lectura del formato final de export_window.py sin etiquetas experimentales."""

from datetime import datetime
import json
from .result import Insufficient, number


def hashes(meta):
    stable = meta.get("stable_hash")
    active = meta.get("active_hash")
    if stable and active and stable != active:
        raise ValueError("metadata.json contiene hashes activos distintos")
    result = {"active": active or stable, "preview": meta.get("preview_hash")}
    if not all(result.values()) or result["active"] == result["preview"]:
        raise Insufficient("Se requieren dos hashes distintos para atribuir la evidencia")
    return result


def instant(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.utcoffset() is None:
        raise ValueError("La ventana exportada debe incluir zona horaria")
    return stamp.timestamp()


def checked_targets(metrics, meta):
    revisions = hashes(meta)
    targets = metrics["targets"]
    for target, revision in revisions.items():
        if target not in targets:
            raise Insufficient(f"Falta {target} en metrics.json")
        if targets[target].get("hash") != revision:
            raise ValueError(f"Hash distinto para {target} entre metrics.json y metadata.json")
    for field in ("start", "end"):
        if instant(metrics[field]) != instant(meta[field]):
            raise ValueError("metrics.json y metadata.json describen ventanas distintas")
    if instant(metrics["end"]) <= instant(metrics["start"]):
        raise ValueError("Ventana de medición inválida")
    return targets


def heap_series(metrics, targets):
    start, end = instant(metrics["start"]), instant(metrics["end"])
    heap = {}
    for target in ("active", "preview"):
        pods = {}
        for series in targets[target]["series"].get("heap_used_bytes", []):
            pod = series["metric"]["pod"]
            if not pod or pod in pods:
                raise ValueError("Etiqueta de pod vacía o repetida en heap_used_bytes")
            points = []
            for timestamp, value in series["values"]:
                stamp = number(timestamp, "timestamp")
                if start <= stamp < end:
                    mib = number(float(value), "heap usado en bytes") / (1024 ** 2)
                    points.append((stamp - start, mib))
            pods[pod] = points
        heap[target] = pods
    return heap


def log_entries(rows, revisions):
    for row in rows:
        if revisions.get(row["target"]) != row["hash"] or row["target"] not in revisions:
            raise ValueError("Destino y hash de logs.jsonl incompatibles con metadata.json")
        raw = row["line"]
        if not isinstance(raw, str):
            raise ValueError("line debe contener el texto del log")
        try:
            item = json.loads(raw)
        except json.JSONDecodeError:
            item = raw
        event = {"hash": row["hash"], "level": row["level"]}
        if isinstance(item, dict):
            message = item.get("message")
            url = item.get("url")
            route = item.get("url.path", url.get("path") if isinstance(url, dict) else None)
            error = item.get("error")
            for field in ("message", "stack_trace"):
                key = f"error.{field}"
                event[key] = item.get(key, error.get(field) if isinstance(error, dict) else None)
        else:
            message = item if isinstance(item, str) else raw
            route = None
        yield {**event, "message": message, "route": route}
