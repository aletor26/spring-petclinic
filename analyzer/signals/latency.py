"""Prueba unilateral sobre medianas de bloques comunes de diez segundos."""

from statistics import median
from latency_analysis import latency_analysis
from .result import Insufficient, result, signal


def holm(p_values):
    adjusted = [0.0] * len(p_values)
    maximum = 0.0
    for rank, index in enumerate(sorted(range(len(p_values)), key=p_values.__getitem__)):
        maximum = max(maximum, (len(p_values) - rank) * p_values[index])
        adjusted[index] = min(1.0, maximum)
    return adjusted


@signal("latency")
def latency(path, *, min_ms=20.0, persistence=3):
    if not 0 < min_ms < float("inf") or type(persistence) is not int or persistence < 1:
        raise ValueError("Parámetros de latencia inválidos")
    try:
        report = latency_analysis(path, min_samples=30, block_seconds=10, include_blocks=True)
    except ValueError as exc:
        if str(exc).startswith("sin muestras de latencia"):
            raise Insufficient(str(exc)) from exc
        raise
    eligible = [op for op in report["operations"] if op["comparison"]["p_value"] is not None]
    corrected = holm([op["comparison"]["p_value"] for op in eligible])
    reasons = []
    for op, p in zip(eligible, corrected):
        blocks = op["blocks"]
        baseline = median(active for _, active, _ in blocks)
        delta = op["comparison"]["delta_median_ms"]
        if p >= .05 or delta < max(min_ms, .2 * baseline):
            continue
        previous, streak = None, 0
        for slot, active, preview in blocks:
            if previous is None or slot != previous + 1:
                streak = 0
            streak = streak + 1 if preview - active >= max(min_ms, .2 * active) else 0
            if streak >= persistence:
                reasons.append(f"{op['method']} {op['route']}: +{delta:.1f} ms, p-Holm={p:.4g}")
                break
            previous = slot
    if not reasons and len(eligible) < len(report["operations"]):
        raise Insufficient("Alguna operación tiene menos de 30 bloques comunes")
    return result("latency", reasons, severity=float(bool(reasons)), regression=bool(reasons))
