"""Reglas ordenadas de la Tabla 10; pesos provisionales para los pilotos."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat


class Signal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: Literal["guardrails", "latency", "memory", "logs", "isolation_forest"]
    status: Literal["ok", "insufficient", "error"]
    severity: FiniteFloat | None = Field(ge=0, le=1)
    critical: bool
    regression: bool
    comparable: bool
    reasons: list[str]


def evaluate(signals, *, isolation_mode="observation", threshold=75):
    """No usa etiquetas fault ni cambia pesos según los datos recibidos.

    En observation, IF se conserva para auditoría pero no participa en la
    decisión; sus 16 puntos se redistribuyen entre las otras tres señales.
    """
    if isolation_mode not in ("observation", "required"):
        raise ValueError("isolation_mode debe ser observation o required")
    if not 0 <= threshold <= 100:
        raise ValueError("threshold debe estar entre 0 y 100")
    parsed = [Signal.model_validate(s) for s in signals]
    if len({s.name for s in parsed}) != len(parsed):
        raise ValueError("No se permiten señales duplicadas")
    by_name = {s.name: s for s in parsed}
    weights = dict(latency=28., memory=28., logs=28., isolation_forest=16.)
    if isolation_mode == "observation":
        weights = dict.fromkeys(("latency", "memory", "logs"), 100 / 3)
    expected = {"guardrails", *weights}
    effective = [s for s in parsed if s.name in expected]
    reasons = [r for s in effective for r in s.reasons]
    complete = expected <= by_name.keys() and all(
        s.status == "ok" and s.comparable and s.severity is not None for s in effective)
    score = round(100 - sum(weights[n] * by_name[n].severity for n in weights), 4) if complete else None
    if any(s.status == "error" for s in effective):
        verdict, score = "no_disponible", None
    elif any(s.critical for s in effective):
        verdict = "rechazado"
    elif not complete:
        verdict = "dudoso_sin_evidencia"
        if expected - by_name.keys():
            reasons.append("Faltan señales: " + ", ".join(sorted(expected - by_name.keys())))
    elif any(s.regression for s in effective):
        verdict = "rechazado"
    elif score >= threshold:
        verdict = "aprobado"
    else:
        verdict = "dudoso"
    return dict(score=score, verdict=verdict, reasons=reasons,
                isolation_mode=isolation_mode, weights={**weights, "isolation_forest": weights.get("isolation_forest", 0.)},
                threshold=threshold)
