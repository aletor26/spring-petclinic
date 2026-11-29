"""Transforma la observación del modelo en la señal acordada con C."""

from reference_model import FEATURES, score_window
from .result import Insufficient, result, signal


@signal("isolation_forest")
def isolation(model, row):
    if model is None or row is None or any(row.get(k) is None for k in FEATURES):
        raise Insufficient("Falta el modelo de referencia o la ventana de preview")
    observation = score_window(model, row)
    atypical = observation["above_threshold"]
    reasons = ["Desviación superior al umbral calibrado"] if atypical else []
    return result("isolation_forest", reasons, severity=float(atypical))
