"""API de integración en modo lectura, con historial persistente por corrida."""

from datetime import datetime, timezone
from contextlib import contextmanager
import json
import logging
from pathlib import Path
import sqlite3
from threading import Lock
from typing import Literal

from fastapi import HTTPException, Query
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from verdict import evaluate
from decision_config import copy_parameters, verify_files


IDENTIFIER = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"
HASH = r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$"
LOGGER = logging.getLogger(__name__)


class AnalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str = Field(pattern=IDENTIFIER)
    stable_hash: str = Field(pattern=HASH)
    preview_hash: str = Field(pattern=HASH)
    mock_scenario: Literal["aprobado", "rechazado", "dudoso", "dudoso_sin_evidencia", "no_disponible"] | None = None

    @model_validator(mode="after")
    def distinct_hashes(self):
        if self.stable_hash == self.preview_hash:
            raise ValueError("stable_hash y preview_hash deben ser diferentes")
        return self


class History:
    """Una fila inmutable por run_id; SQLite permite reinicios y lecturas concurrentes."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS analyses ("
                       "id INTEGER PRIMARY KEY, run_id TEXT UNIQUE NOT NULL, "
                       "stable TEXT NOT NULL, preview TEXT NOT NULL, record TEXT NOT NULL)")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def find(self, run_id=None, stable=None, preview=None, limit=100):
        clauses, values = [], []
        for column, value in (("run_id", run_id), ("stable", stable), ("preview", preview)):
            if value is not None:
                clauses.append(column + " = ?")
                values.append(value)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self.connect() as db:
            rows = db.execute("SELECT record FROM analyses" + where + " ORDER BY id DESC LIMIT ?",
                              [*values, limit]).fetchall()
        return [json.loads(row[0]) for row in rows]

    def save(self, record):
        with self.connect() as db:
            cursor = db.execute("INSERT OR IGNORE INTO analyses(run_id, stable, preview, record) VALUES(?,?,?,?)",
                                (record["run_id"], record["stable_hash"], record["preview_hash"],
                                 json.dumps(record, ensure_ascii=False, allow_nan=False)))
            return cursor.rowcount == 1


def mock_signals(scenario):
    """Señales inventadas solo para verificar el contrato de integración."""
    signals = [dict(name=name, status="ok", severity=0., critical=False,
                    regression=False, comparable=True, reasons=[])
               for name in ("guardrails", "latency", "memory", "logs", "isolation_forest")]
    memory = signals[2]
    if scenario == "rechazado":
        memory.update(severity=.8, regression=True, reasons=["Regresión simulada de memoria"])
    elif scenario == "dudoso":
        memory.update(severity=1., reasons=["Señal simulada sin regresión confirmada"])
    elif scenario in ("dudoso_sin_evidencia", "no_disponible"):
        memory.update(status="error" if scenario == "no_disponible" else "insufficient",
                      severity=None, comparable=False, reasons=["Evidencia simulada no disponible"])
    return signals


def install_routes(app, *, runs_root, mode, model_path, model_version, analyzer_commit):
    if mode not in ("signals", "mock"):
        raise ValueError("PETCLINIC_ANALYZER_MODE debe ser signals o mock")
    root = Path(runs_root).resolve()
    lock = Lock()

    def history():
        return app.state.history

    def replay(request, record):
        if record["request"] != request.model_dump() or record["mode"] != mode:
            raise HTTPException(409, "run_id ya pertenece a otra evaluación; usa un identificador nuevo")
        current = app.state.configuration
        if current and (record.get("configuration") or {}).get("configuration_sha256") != current["configuration_sha256"]:
            raise HTTPException(409, "La corrida ya se evaluó con otra configuración; conserva su historial y usa una base de pruebas nueva")
        return record

    @app.get("/healthz")
    def health():
        history().find(limit=1)
        if app.state.configuration_error:
            return JSONResponse(dict(status="configuration_error", reason=app.state.configuration_error), status_code=503)
        try:
            verify_files(app.state.configuration, app.state.configuration_paths)
        except (OSError, ValueError) as exc:
            return JSONResponse(dict(status="configuration_error", reason=str(exc)), status_code=503)
        return dict(status="ok", mode=mode, synthetic=mode == "mock")

    @app.get("/livez")
    def live():
        return dict(status="ok")

    @app.post("/analyses")
    def analyze(request: AnalysisRequest):
        if mode == "signals" and request.mock_scenario is not None:
            raise HTTPException(422, "La simulación solo está habilitada en modo mock")
        if mode == "mock" and request.mock_scenario is None:
            raise HTTPException(422, "El modo mock requiere mock_scenario explícito")
        with lock:
            previous = history().find(run_id=request.run_id)
            if previous:
                return replay(request, previous[0])
            signals, metadata, shared_outage, configuration_error = [], {}, False, None
            configuration = app.state.configuration
            try:
                try:
                    if app.state.configuration_error:
                        raise ValueError(app.state.configuration_error)
                    verify_files(configuration, app.state.configuration_paths)
                except (OSError, ValueError) as exc:
                    configuration_error = str(exc)
                    raise
                if mode == "mock":
                    signals = mock_signals(request.mock_scenario)
                else:
                    directory = (root / request.run_id).resolve()
                    if not directory.is_relative_to(root):
                        raise ValueError("Carpeta fuera de la raíz de evidencias")
                    metadata = json.loads((directory / "metadata.json").read_text(encoding="utf-8-sig"))
                    if not isinstance(metadata, dict):
                        raise ValueError("metadata.json debe contener un objeto")
                    from signals.export_reader import hashes
                    revisions = hashes(metadata)
                    if (metadata.get("run_id") != request.run_id
                            or revisions["active"] != request.stable_hash
                            or revisions["preview"] != request.preview_hash):
                        raise ValueError("La corrida o sus hashes no coinciden con metadata.json")
                    if configuration["evidence_version"] is not None and metadata.get("evidence_version") != configuration["evidence_version"]:
                        raise ValueError("Versión de evidencia distinta del manifiesto")
                    from signals.runner import run
                    signals = run(directory, model_path=Path(model_path) if model_path else None,
                                  parameters=copy_parameters(configuration))
                    metrics = json.loads((directory / "metrics.json").read_text(encoding="utf-8-sig"))
                    shared_outage = metrics.get("health", {}).get("postgres_shared_outage") is True
                decision = evaluate(signals, isolation_mode=configuration["isolation_mode"],
                                    threshold=configuration["decision_threshold"])
                if decision["weights"] != configuration["weights"]:
                    raise ValueError("Los pesos calculados difieren de la configuración congelada")
            except Exception:
                LOGGER.exception("No se pudo evaluar %s", request.run_id)
                # Una señal malformada tampoco debe impedir guardar no_disponible.
                signals = []
                configuration_error = configuration_error or app.state.configuration_error
                decision = dict(score=None, verdict="no_disponible",
                                reasons=["No se pudo leer o evaluar la evidencia; revisar el registro del servicio"],
                                isolation_mode=configuration["isolation_mode"] if configuration else None,
                                weights=configuration["weights"] if configuration else None,
                                threshold=configuration["decision_threshold"] if configuration else None)
            shared_problem = shared_outage and decision["verdict"] == "dudoso_sin_evidencia" and any(
                s["name"] == "guardrails" and s["status"] == "insufficient" and not s["comparable"] for s in signals)
            detection = True if shared_problem or decision["verdict"] == "rechazado" else (
                False if decision["verdict"] == "aprobado" else None)
            evaluation = dict(problem_type="postgres_shared_outage" if shared_problem else None,
                              detection=detection, evaluable=detection is not None,
                              would_block_promotion=decision["verdict"] != "aprobado")
            # No se incorporan fault ni condition en las entradas del veredicto.
            trace = {k: metadata[k] for k in ("commit", "collector_commit", "image", "load_profile", "start", "end", "evidence_version", "k6_sha256")
                     if isinstance(metadata, dict) and k in metadata}
            record = dict(**decision, **request.model_dump(exclude={"mock_scenario"}),
                          request=request.model_dump(), signals=signals, trace=trace,
                          mode=mode, synthetic=mode == "mock", action="observacion",
                          proposed_action="bloquear_promocion" if evaluation["would_block_promotion"] else "permitir_promocion_manual",
                          effective_action="ninguna", evaluation=evaluation,
                          configuration=configuration, configuration_error=configuration_error,
                          model_version=configuration["model_version"] if configuration else model_version,
                          analyzer_commit=analyzer_commit,
                          created_at=datetime.now(timezone.utc).isoformat())
            if not history().save(record):
                return replay(request, history().find(run_id=request.run_id)[0])
            return JSONResponse(record, status_code=201)

    @app.get("/verdict")
    def verdict(run_id: str | None = Query(None, pattern=IDENTIFIER),
                stable: str | None = Query(None, pattern=HASH),
                preview: str | None = Query(None, pattern=HASH),
                configuration_sha256: str | None = Query(None, pattern=r"^[0-9a-f]{64}$")):
        if not run_id and not (stable and preview):
            raise HTTPException(400, "Indica run_id o los dos hashes stable y preview")
        rows = history().find(run_id=run_id, stable=stable, preview=preview, limit=2)
        if not rows:
            return JSONResponse(dict(score=None, verdict="no_disponible",
                                     reasons=["Todavía no hay un resultado para esa corrida"]), status_code=503)
        if len(rows) > 1:
            raise HTTPException(409, "Hay varias corridas con esos hashes; indica run_id")
        record = rows[0]
        if configuration_sha256 and (record.get("configuration") or {}).get("configuration_sha256") != configuration_sha256:
            return JSONResponse(dict(score=None, verdict="no_disponible", reasons=["La configuración del resultado no coincide"]), status_code=503)
        if record["mode"] != mode:
            return JSONResponse(dict(score=None, verdict="no_disponible",
                                     reasons=["El resultado pertenece a otro modo del servicio"]), status_code=503)
        return JSONResponse(record, status_code=503 if record["verdict"] == "no_disponible" else 200)

    @app.get("/analyses")
    def analyses(limit: int = Query(20, ge=1, le=100)):
        return dict(items=history().find(limit=limit))

    @app.get("/metrics", response_class=PlainTextResponse)
    def metrics():
        rows = history().find(limit=1)
        rows = [row for row in rows if row["mode"] == mode and row.get("configuration")]
        lines = ["# HELP aiops_analyzer_score Puntaje de la ultima corrida evaluada.",
                 "# TYPE aiops_analyzer_score gauge",
                 "# HELP aiops_analyzer_available Veredicto disponible para la ultima corrida.",
                 "# TYPE aiops_analyzer_available gauge"]
        synthetic = str(mode == "mock").lower()
        available = bool(rows and rows[0]["verdict"] != "no_disponible")
        lines.append(f'aiops_analyzer_available{{synthetic="{synthetic}"}} {int(available)}')
        if rows and rows[0]["score"] is not None:
            row = rows[0]
            labels = f'version="{row["preview_hash"]}",synthetic="{str(row["synthetic"]).lower()}"'
            lines.append(f'aiops_analyzer_score{{{labels}}} {row["score"]}')
        if rows:
            row = rows[0]
            labels = f'version="{row["preview_hash"]}",synthetic="{str(row["synthetic"]).lower()}"'
            lines += ["# TYPE aiops_analyzer_shared_problem gauge",
                      f'aiops_analyzer_shared_problem{{{labels}}} {int(row["evaluation"]["problem_type"] is not None)}',
                      "# TYPE aiops_analyzer_would_block_promotion gauge",
                      f'aiops_analyzer_would_block_promotion{{{labels}}} {int(row["evaluation"]["would_block_promotion"])}']
        return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")
