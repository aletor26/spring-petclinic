"""Compara las pendientes del heap en MiB por minuto para cada pod."""

from statistics import median
from scipy.stats import linregress
from .result import Insufficient, number, result, signal


@signal("memory")
def memory(heap, *, min_growth=1.0):
    if number(min_growth, "min_growth") == 0:
        raise ValueError("min_growth debe ser positivo")
    by_target = {target: heap.get(target, {}) for target in ("active", "preview")}
    if any(len(pods) < 2 for pods in by_target.values()):
        raise Insufficient("Se requieren al menos dos pods por versión")
    series = {}
    for target, pods in by_target.items():
        for pod, points in pods.items():
            buckets = {}
            for timestamp, value in points:
                minute = int(number(timestamp, "segundos") // 60)
                mib = number(value, "heap MiB")
                buckets[minute] = min(buckets.get(minute, mib), mib)
            series[target, pod] = buckets
    common = sorted(set.intersection(*(set(s) for s in series.values())))
    if len(common) < 8 or any(b != a + 1 for a, b in zip(common, common[1:])):
        raise Insufficient("Se requieren al menos ocho minutos consecutivos comunes después del calentamiento")
    slopes = {target: [] for target in by_target}
    for (target, pod), buckets in series.items():
        slope = float(linregress(common, [buckets[i] for i in common]).slope)
        slopes[target].append((pod, slope))
    baseline = median(slope for _, slope in slopes["active"])
    reasons = [f"{pod}: {slope:.2f} MiB/min, referencia {baseline:.2f}"
               for pod, slope in slopes["preview"]
               if slope >= min_growth and slope - baseline >= min_growth]
    return result("memory", reasons, severity=float(bool(reasons)), regression=bool(reasons))
