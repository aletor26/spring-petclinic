"""Ejecuta las señales sobre una exportación local de A."""

import json
import pickle
import zlib

from k6_report import json_lines
from reference_model import load_model
from .guardrails import guardrails
from .export_reader import checked_targets, hashes, heap_series, log_entries
from .isolation import isolation
from .latency import latency
from .logs import logs
from .memory import memory
from .result import Insufficient, signal


def document(path):
    with path.open(encoding="utf-8-sig") as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError(f"{path.name}: se esperaba un objeto")
    return data


def run(directory, model_path=None, parameters=None):
    parameters = parameters or {}
    if not isinstance(parameters, dict) or set(parameters) - {"latency", "memory", "logs"}:
        raise ValueError("Parámetros esperados para latency, memory o logs")
    def k6_file():
        files = list(directory.glob("*.json.gz"))
        if len(files) != 1:
            raise Insufficient("Se requiere exactamente un archivo de k6 por carpeta")
        meta = document(directory / "metadata.json")
        revisions = hashes(meta)
        if not files[0].name.endswith(f"_preview-{revisions['preview']}_stable-{revisions['active']}.json.gz"):
            raise ValueError("Los hashes del archivo de k6 difieren de metadata.json")
        return files[0]

    def metrics():
        return document(directory / "metrics.json")

    @signal("logs")
    def read_logs():
        meta = document(directory / "metadata.json")
        revisions = hashes(meta)
        evidence = metrics()
        entries = (row for _, row in json_lines(directory / "logs.jsonl"))
        if "targets" in evidence:
            checked_targets(evidence, meta)
            requests = (meta.get("k6") or {}).get("requests", {})
            # El exportador publica el directorio definitivo después de paginar Loki.
            complete = evidence.get("logs_complete", dict.fromkeys(revisions, not directory.name.endswith(".partial")))
            entries = log_entries(entries, revisions)
        else:
            requests, complete = evidence.get("requests", {}), evidence.get("logs_complete", {})
        return logs(entries, revisions, requests, complete, **parameters.get("logs", {}))

    @signal("guardrails")
    def read_guardrails():
        return guardrails(k6_file(), metrics().get("health", {}))

    @signal("latency")
    def read_latency():
        return latency(k6_file(), **parameters.get("latency", {}))

    @signal("memory")
    def read_memory():
        evidence = metrics()
        heap = evidence.get("heap_mib", {})
        if "targets" in evidence:
            heap = heap_series(evidence, checked_targets(evidence, document(directory / "metadata.json")))
        return memory(heap, **parameters.get("memory", {}))

    @signal("isolation_forest")
    def read_isolation():
        try:
            model = load_model(model_path) if model_path else None
        except (pickle.UnpicklingError, zlib.error, ImportError) as exc:
            raise ValueError("Modelo ilegible o incompatible con este entorno") from exc
        evidence = metrics()
        row = evidence.get("preview_features")
        if "targets" in evidence:
            row = checked_targets(evidence, document(directory / "metadata.json"))["preview"].get("features")
        return isolation(model, row)

    return [read_guardrails(), read_latency(), read_memory(), read_logs(), read_isolation()]
