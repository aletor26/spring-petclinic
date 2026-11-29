"""Contrato de la sección 9 de la bitácora."""

from functools import wraps
from math import isfinite


class Insufficient(ValueError):
    """La consulta terminó pero su evidencia no permite comparar."""


def number(value, label):
    if type(value) not in (int, float) or not isfinite(value) or value < 0:
        raise ValueError(f"{label} debe ser un número finito no negativo")
    return value


def result(name, reasons=(), *, status="ok", severity=0.0, critical=False, regression=False):
    return dict(name=name, status=status, severity=severity, critical=critical,
                regression=regression, comparable=status == "ok", reasons=list(reasons))


def signal(name):
    def decorate(function):
        @wraps(function)
        def evaluate(*args, **kwargs):
            try:
                return function(*args, **kwargs)
            except Insufficient as exc:
                return result(name, [str(exc)], status="insufficient", severity=None)
            except (OSError, EOFError, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
                return result(name, [str(exc)], status="error", severity=None)
        return evaluate
    return decorate
