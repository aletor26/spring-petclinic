"""Plantillas WARN y ERROR en ventanas comparables, por solicitud."""

from collections import Counter
import re
from drain3 import TemplateMiner
from drain3.template_miner_config import TemplateMinerConfig
from .result import Insufficient, result, signal


def expected_crash(event):
    stack = event.get("error.stack_trace")
    return (event.get("error.message") == "Expected: controller used to showcase what happens when an exception is thrown"
            and isinstance(stack, str) and "CrashController.triggerException(" in stack)


@signal("logs")
def logs(entries, hashes, requests, complete, *, min_events=2, rate_ratio=2.0):
    if type(min_events) is not int or min_events < 1 or not 1 < rate_ratio < float("inf"):
        raise ValueError("Parámetros de logs inválidos")
    targets = {}
    for target in ("active", "preview"):
        if complete.get(target) is not True or not requests.get(target):
            raise Insufficient(f"Logs incompletos o sin tráfico de {target}")
        if type(requests[target]) is not int or requests[target] < 1:
            raise ValueError(f"Tráfico inválido de {target}")
        revision = hashes.get(target)
        if not revision or revision in targets:
            raise Insufficient("Se requieren dos hashes distintos")
        targets[revision] = target
    miner = TemplateMiner(config=TemplateMinerConfig())
    counts = {target: Counter() for target in targets.values()}
    for event in entries:
        revision = event["hash"]
        if revision not in targets:
            continue
        message, level = event["message"], event["level"].upper()
        if not isinstance(message, str) or not message.strip():
            raise ValueError("Mensaje de log inválido")
        if level not in ("WARN", "ERROR") or "FAULT=" in message:
            continue
        if re.search(r"/oups(?=$|[\s?#\"',;:)])", message) or event.get("route") == "/oups":
            continue
        if expected_crash(event):
            continue
        cluster = miner.add_log_message(message)["cluster_id"]
        counts[targets[revision]][cluster, level] += 1
    reasons = []
    for cluster in miner.drain.clusters:
        for level in ("WARN", "ERROR"):
            key = cluster.cluster_id, level
            active, preview = (counts[target][key] for target in ("active", "preview"))
            if preview >= min_events and preview / requests["preview"] >= rate_ratio * active / requests["active"]:
                reasons.append(f"{level} {cluster.get_template()} (active={active}, preview={preview})")
    return result("logs", reasons, severity=float(bool(reasons)), regression=bool(reasons))
