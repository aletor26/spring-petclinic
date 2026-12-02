"""API de lectura para una corrida de k6 y una referencia opcional de PetClinic."""

import os
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat

from latency_analysis import latency_analysis
from reference_model import load_model, score_window
from integration_api import History, install_routes
from decision_config import DEFAULT_MANIFEST, load_configuration


class Window(BaseModel):
    model_config = ConfigDict(extra="forbid")
    vets_p95_ms: FiniteFloat = Field(ge=0)
    process_cpu_ratio: FiniteFloat = Field(ge=0, le=1)
    heap_mib: FiniteFloat = Field(ge=0)
    gc_pause_seconds: FiniteFloat = Field(ge=0)
    pool_active_mean: FiniteFloat = Field(ge=0)


def create_app(k6_path=None, deployments_path=None, model_path=None, *,
               history_path="records/analyses.sqlite3", runs_root="data/runs",
               mode="signals", isolation_mode=None, model_version="pendiente",
               decision_manifest_path=DEFAULT_MANIFEST, parameters_path=None, analyzer_commit="unrecorded",
               alertmanager_url=None):
    @asynccontextmanager
    async def lifespan(app):
        app.state.history = History(history_path)
        app.state.configuration_error = None
        app.state.configuration = None
        app.state.configuration_paths = None
        try:
            app.state.configuration, app.state.configuration_paths = load_configuration(
                manifest_path=decision_manifest_path if mode == "signals" else None,
                parameters_path=parameters_path, model_path=model_path,
                model_version=model_version, isolation_mode=isolation_mode)
        except Exception as exc:
            app.state.configuration_error = str(exc)
            logging.getLogger(__name__).exception("Configuración del analizador no disponible")
        app.state.reference = None
        if model_path and app.state.configuration_error is None:
            try:
                app.state.reference = load_model(Path(model_path))
            except Exception:
                logging.getLogger(__name__).exception("Referencia no disponible")
        yield

    app = FastAPI(title="PetClinic AIOps", lifespan=lifespan)
    install_routes(app, runs_root=runs_root, mode=mode,
                   model_path=model_path, model_version=model_version, analyzer_commit=analyzer_commit,
                   alertmanager_url=alertmanager_url)

    @app.get("/observation/latency")
    def latency(min_samples: int = Query(2, ge=2), block_seconds: int | None = Query(None, ge=1)):
        if not k6_path:
            raise HTTPException(503, "No se ha configurado una corrida de k6")
        try:
            return latency_analysis(Path(k6_path), Path(deployments_path) if deployments_path else None,
                                    min_samples, block_seconds)
        except (OSError, EOFError, ValueError, KeyError) as exc:
            raise HTTPException(503, "Evidencia k6 incompleta, ilegible o incompatible") from exc

    @app.post("/observation/deviation")
    def deviation(window: Window):
        if app.state.reference is None:
            raise HTTPException(503, "Referencia de Isolation Forest pendiente")
        return score_window(app.state.reference, window.model_dump())

    return app


app = create_app(os.getenv("PETCLINIC_K6_FILE"), os.getenv("PETCLINIC_DEPLOYMENTS"),
                 os.getenv("PETCLINIC_MODEL"),
                 history_path=os.getenv("PETCLINIC_HISTORY", "records/analyses.sqlite3"),
                 runs_root=os.getenv("PETCLINIC_RUNS_ROOT", "data/runs"),
                 mode=os.getenv("PETCLINIC_ANALYZER_MODE", "signals"),
                 isolation_mode=os.getenv("PETCLINIC_ISOLATION_MODE"),
                 model_version=os.getenv("PETCLINIC_MODEL_VERSION", "pendiente"),
                 decision_manifest_path=os.getenv("PETCLINIC_DECISION_MANIFEST") or str(DEFAULT_MANIFEST),
                 parameters_path=os.getenv("PETCLINIC_PARAMETERS"),
                 analyzer_commit=os.getenv("PETCLINIC_ANALYZER_COMMIT", "unrecorded"),
                 alertmanager_url=(os.getenv('PETCLINIC_ALERTMANAGER_URL')
                                   if os.getenv('PETCLINIC_ALERTS_ENABLED', 'false') == 'true' else None))
