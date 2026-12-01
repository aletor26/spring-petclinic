"""Carga y verifica la configuración congelada de B antes de cargar el modelo."""

from copy import deepcopy
import hashlib
from importlib.metadata import version
import json
import math
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat

from verdict import evaluate


DEFAULT_MANIFEST = Path(__file__).parent / "config" / "referencia-decision.json"


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class LatencyParameters(Parameters):
    min_ms: FiniteFloat = Field(default=20., gt=0)
    persistence: int = Field(default=3, ge=1)
    min_ms_by_operation: dict[str, FiniteFloat] = Field(default_factory=dict)


class MemoryParameters(Parameters):
    min_growth: FiniteFloat = Field(default=1., gt=0)


class LogParameters(Parameters):
    min_events: int = Field(default=2, ge=1)
    rate_ratio: FiniteFloat = Field(default=2., gt=1)


class SignalParameters(Parameters):
    latency: LatencyParameters = Field(default_factory=LatencyParameters)
    memory: MemoryParameters = Field(default_factory=MemoryParameters)
    logs: LogParameters = Field(default_factory=LogParameters)


def sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def json_object(path):
    def invalid(value):
        raise ValueError(f"Número no finito en JSON: {value}")
    value = json.loads(Path(path).read_text(encoding="utf-8-sig"), parse_constant=invalid)
    if not isinstance(value, dict):
        raise ValueError("La configuración debe ser un objeto JSON")
    return value


def load_configuration(*, manifest_path, parameters_path, model_path, model_version, isolation_mode):
    """Devuelve una instantánea serializable; None solo se usa en pruebas sintéticas."""
    manifest = json_object(manifest_path) if manifest_path else None
    if manifest is not None:
        required = {"parameters_file", "parameters_sha256", "model_version", "model_sha256",
                    "model_threshold", "scikit_learn_version", "isolation_mode",
                    "decision_threshold", "score_weights", "evidence_version"}
        if not required <= manifest.keys():
            raise ValueError("Manifiesto de decisión incompleto")
        if manifest["evidence_version"] != 2:
            raise ValueError("Versión de evidencia del manifiesto no compatible")
        if parameters_path is None:
            name = Path(manifest["parameters_file"])
            if name.is_absolute() or ".." in name.parts:
                raise ValueError("parameters_file debe estar dentro de la carpeta de configuración")
            parameters_path = Path(manifest_path).parent / name
        if sha256(parameters_path) != manifest["parameters_sha256"]:
            raise ValueError("SHA-256 de parámetros distinto del manifiesto")
        if not model_path:
            raise ValueError("Falta PETCLINIC_MODEL para la configuración congelada")
        if sha256(model_path) != manifest["model_sha256"]:
            raise ValueError("SHA-256 del modelo distinto del manifiesto")
        if version("scikit-learn") != manifest["scikit_learn_version"]:
            raise ValueError("Versión de scikit-learn distinta de la referencia de B")
        if model_version not in ("pendiente", manifest["model_version"]):
            raise ValueError("PETCLINIC_MODEL_VERSION contradice el manifiesto")
        if isolation_mode is not None and isolation_mode != manifest["isolation_mode"]:
            raise ValueError("PETCLINIC_ISOLATION_MODE contradice el manifiesto")
        model_version, isolation_mode = manifest["model_version"], manifest["isolation_mode"]
    parameters = SignalParameters.model_validate(json_object(parameters_path) if parameters_path else {}).model_dump()
    for operation, minimum in parameters["latency"]["min_ms_by_operation"].items():
        if " " not in operation or minimum <= 0:
            raise ValueError("Mínimo de latencia por operación inválido")
    isolation_mode = isolation_mode or "observation"
    threshold = manifest["decision_threshold"] if manifest else 75
    if type(threshold) not in (int, float) or not math.isfinite(threshold):
        raise ValueError("Umbral de decisión no finito")
    weights = evaluate([], isolation_mode=isolation_mode, threshold=threshold)["weights"]
    if manifest:
        expected = manifest["score_weights"]
        if set(expected) != set(weights) or any(
                type(expected[k]) not in (int, float) or not math.isfinite(expected[k]) or
                not math.isclose(weights[k], expected[k], abs_tol=1e-12) for k in weights):
            raise ValueError("Los pesos efectivos contradicen el manifiesto")
        # La deserialización ocurre después de comprobar la huella de B.
        from reference_model import load_model
        reference = load_model(Path(model_path))
        if not math.isclose(reference["threshold"], manifest["model_threshold"], rel_tol=1e-12):
            raise ValueError("Umbral del modelo distinto del manifiesto")
    snapshot = dict(parameters=parameters, parameters_sha256=sha256(parameters_path) if parameters_path else None,
                    model_version=model_version, model_sha256=sha256(model_path) if model_path else None,
                    model_threshold=manifest["model_threshold"] if manifest else None,
                    isolation_mode=isolation_mode, weights=weights, decision_threshold=threshold,
                    manifest_sha256=sha256(manifest_path) if manifest_path else None,
                    evidence_version=manifest["evidence_version"] if manifest else None,
                    runtime_versions={name: version(name) for name in ("scikit-learn", "numpy", "scipy", "joblib")})
    snapshot["configuration_sha256"] = hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    return snapshot, dict(manifest=manifest_path, parameters=parameters_path, model=model_path)


def verify_files(snapshot, paths):
    for name in ("manifest", "parameters", "model"):
        if paths[name] and sha256(paths[name]) != snapshot[name + "_sha256"]:
            raise ValueError(f"Cambió el archivo de {name} después de iniciar el servicio")


def copy_parameters(snapshot):
    return deepcopy(snapshot["parameters"])
