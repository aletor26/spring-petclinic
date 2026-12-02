# Integración C: veredicto, API e historial

La API conecta el exportador de A con `signals.runner.run` de B y aplica la
Tabla 10. La referencia vigente es `if-v2-referencia-02`, con scikit-learn
1.9.1 e Isolation Forest en `observation`. Se conservan los parámetros y pesos
entregados por B e incorporados a main; este cambio no los recalibra.

## Configuración verificada

`config/referencia-decision.json` identifica la referencia. La API comprueba los
SHA-256 de los bytes del modelo y de `config/parametros-senales.json` antes de
cargar el `.joblib`. Comprueba versión de scikit-learn, umbral guardado, versión
de evidencia y pesos efectivos. Conserva las etiquetas exactas de operaciones,
incluyendo `GET POST` y `POST POST`. Una configuración ausente, incompatible o
modificada causa HTTP 503 en `/healthz` y `no_disponible` al evaluar. `/livez`
solo comprueba que el proceso siga vivo.

Desde la raíz del repositorio, con Python 3.12 y el modelo de confianza de B:

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r analyzer/requirements-test.txt -c analyzer/constraints-model02.txt
$env:PETCLINIC_ANALYZER_MODE = 'signals'
$env:PETCLINIC_RUNS_ROOT = 'C:\ruta\pilotos\runs'
$env:PETCLINIC_MODEL = 'C:\ruta\if-v2-referencia-02.joblib'
$env:PETCLINIC_MODEL_VERSION = 'if-v2-referencia-02'
$env:PETCLINIC_ISOLATION_MODE = 'observation'
$env:PETCLINIC_HISTORY = 'records/pilotos-modelo02.sqlite3'
.venv/Scripts/python.exe -m uvicorn observation_api:app --app-dir analyzer --host 127.0.0.1 --port 8000
```

`PETCLINIC_PARAMETERS` y `PETCLINIC_DECISION_MANIFEST` permiten montar los JSON
en otras rutas; sus huellas deben coincidir. El servicio solo se publica en
loopback o en un Service interno. Datos crudos y modelo permanecen fuera de Git.

## API e historial

Abrir `localhost:8000/docs`. Ejemplo de `POST /analyses`:

```json
{"run_id":"petclinic-55849c4fd4-8-pre","stable_hash":"7bd944f4f5","preview_hash":"55849c4fd4"}
```

La carpeta leída es `PETCLINIC_RUNS_ROOT/<run_id>/`. `hashes(metadata)` acepta
`active_hash` o `stable_hash` y rechaza discrepancias entre ambos. Se validan
independientemente run_id y preview_hash. No se usan `fault`, `condition`,
nombres de versión ni records para decidir.

- POST crea el registro con 201, también para no disponible. Un reintento
  idéntico devuelve el resultado guardado con 200. Cambiar identidad o
  configuración para un identificador ya evaluado devuelve 409.
- `GET /verdict?run_id=...&stable=...&preview=...` solo lee el resultado. Devuelve
  503 para no disponible. Con hashes repetidos exige run_id. El parámetro
  `configuration_sha256` permite exigir la configuración exacta del resultado.
- `GET /analyses` lista el historial; `limit` acepta de 1 a 100.
- `/metrics` publica puntaje, disponibilidad, problema compartido y bloqueo
  propuesto. Las simulaciones llevan `synthetic=true`.

Cada registro conserva parámetros aplicados y su SHA-256, versión y SHA-256 del
modelo, umbrales de modelo y decisión, pesos, modo, versiones numéricas, huellas
del manifiesto y configuración, señales, motivos, commit del analizador y
trazabilidad de la evidencia. Una corrida es inmutable: usar otra base de
pruebas para repetirla con código/configuración diferentes.

En observation, IF tiene peso cero y las otras tres señales pesan 100/3. La
señal individual de IF queda guardada. Una regresión confirmada rechaza incluso
con puntaje alto. Los guardarraíles críticos no suman puntos.

PostgreSQL compartido conserva `dudoso_sin_evidencia`. Solo con
`metrics.health.postgres_shared_outage=true` y guardarraíl no comparable se
registra `evaluation.problem_type=postgres_shared_outage`, `detection=true` y
la acción propuesta de bloquear. Otros casos sin evidencia tienen
`detection=null`, `evaluable=false` y deben incluirse en la cobertura.
`proposed_action` expresa lo que se habría hecho; `effective_action=ninguna`
confirma que la API no modifica el Rollout.

## Pruebas con pilotos

```shell
python -m unittest discover -s analyzer -v
python analyzer/verify_pilots_api.py --runs-root /ruta/pilotos/runs --model /ruta/if-v2-referencia-02.joblib --output records/pilotos-api.json --analyzer-commit COMMIT
```

La prueba usa SQLite temporal y contrasta los nueve pilotos. Su salida incluye
respuestas e historial. Se espera piloto-02 rechazado, piloto-04-b aprobado
pese a las excepciones de `/oups`, y piloto-08-b como problema compartido.
No se ejecuta sobre las finales.

Para desarrollo sin evidencia/modelo usar `PETCLINIC_ANALYZER_MODE=mock`, otra
base SQLite y `mock_scenario` explícito: aprobado, rechazado, dudoso,
dudoso_sin_evidencia o no_disponible. Signals rechaza las simulaciones.
`decision_manifest_path=None` en la fábrica se reserva a pruebas sintéticas;
el proceso de servicio siempre usa el manifiesto configurado.

## VM, Kubernetes y Argo en observación

Con turno de VM confirmado y sin mediciones activas:

```shell
bash k8s/aiops/deploy.sh /ruta/if-v2-referencia-02.joblib /ruta/pilotos/runs
bash k8s/aiops/observe.sh /ruta/data/runs/RUN_ID
```

El despliegue toma `~/cluster.lock`, construye la imagen con Python 3.12 y las
versiones fijadas, la carga en kind y configura el Service interno en petclinic.
Monta k6 en solo lectura, copia exportaciones a aiops-evidence y usa aiops-state
para SQLite y modelo. Configura PodMonitor y dashboard de Grafana. No aplica
`alerts.optional.yaml`. No cambia PetClinic ni elimina evidencias.

`export_window.py` llama automáticamente al cierre de C tras guardar una exportación.
Esto también sucede cuando el AnalysisRun/k6 terminó con fallo. Por defecto usa
`observe.sh`: no necesita compartir el filesystem de A con la API. Los deploy
directos de bg.sh exportan al finalizar si C está desplegada. scenario.sh coordina
una sola exportación después de terminar sus inyecciones; los pilotos notifican C.
`AIOPS_OBSERVATION=off` desactiva el enlace de bg/scenario durante una línea base.
`--no-analyzer` permite solo exportar. Las campañas finales usan esa opción y
conservan sus resultados cerrados hasta el congelamiento del equipo.

`observe.sh` importa una carpeta completa sin sobrescribir las existentes,
llama a POST/GET y crea un AnalysisRun independiente en dryRun. Guarda el
veredicto y Argo, con identidad y configuración exactas. Comprueba las huellas si
la carpeta ya existía. El AnalysisRun tiene nombre determinista: repetir la
entrega conserva la evaluación y reutiliza Argo. Usa aiops-observation.lock,
independiente del bloqueo de la campaña de A, y no modifica PetClinic.

Los recibos quedan en `records/aiops-delivery/`. Un fallo no cambia el resultado
de k6 ni borra datos. Para recuperarlo, ejecutar:

```shell
python analyzer/complete_export.py /ruta/exportada/RUN_ID
```

El recibo solo dice delivered después de terminar la evaluación y la comprobación
de Argo. Para finales, `--frozen-commit SHA_COMPLETO` es una declaración explícita
del acuerdo del equipo; exige que coincida con HEAD y no haya cambios rastreados.
La herramienta no busca ni abre otras carpetas y no decide el congelamiento.

**Limitación temporal:** A exporta después del análisis original. Este flujo
observa la corrida terminada y no fue un bloqueo preventivo de esa misma
corrida. El informe debe describir la evaluación posterior a la exportación.
Con una API que comparte la carpeta del exportador, `--analyzer-url` notifica
después del renombrado definitivo, incluyendo k6/AnalysisRun fallidos. Fallar
la notificación no cambia ni borra la exportación. Para el servicio en PVC se
usa automáticamente observe.sh, que importa la carpeta antes de notificar.

## Trazabilidad, tiempos y avisos

Cada evaluación nueva guarda consultas de los targets y detalle de salud, SHA-256
de metadata/metrics/logs, y del marcador export-completion.json si existe. A crea
ese marcador después del renombrado final. Los pilotos antiguos carecen del
marcador: no se inventa su hora de exportación.

timing guarda inicio/fin de evaluación, processing_seconds y, cuando hay marcador,
export_to_decision_seconds. detection_observed_at indica cuándo C terminó de
observar una detección; no representa el inicio de la falla. online_mttd_seconds
permanece null porque este flujo evalúa después de exportar. Para el informe:

```shell
python analyzer/report_history.py records/analyses.sqlite3 records/tiempos-C.csv
```

El lector abre SQLite en solo lectura y no recalcula. Conserva vacíos los tiempos
ausentes de registros anteriores. /metrics suma decisiones persistidas y el
tiempo de procesamiento aunque haya varias entre scrapes. El gauge del puntaje
sigue representando la última evaluación. Grafana incluye contadores y tiempo
medio de procesamiento, etiquetado explícitamente como distinto de MTTD.

El envío directo a Alertmanager usa PETCLINIC_ALERTS_ENABLED=true y
PETCLINIC_ALERTMANAGER_URL. Ambos manifiestos dejan el emisor desactivado por
defecto. No activar a la vez alerts.optional.yaml: es una alternativa por gauge.
La tabla notifications se crea en la misma base del historial; evaluación y
notificación pendiente se guardan en una transacción. GET
/analyses/RUN_ID/notification muestra disabled, pending, sending, sent o failed.

Hay un único intento POST /api/v2/alerts por corrida, con etiquetas estables,
incluidos avisos de aprobado. Repetir POST /analyses o reiniciar no duplica el
envío, y activar alertas no envía registros de una línea base pasada. Un fallo
HTTP no altera el veredicto. HTTP no permite garantizar una entrega exactamente
una vez ante una caída de conexión: sending/failed requiere revisión y no se
reintenta automáticamente. sent significa aceptación HTTP, no recepción por un
destinatario. Los avisos expiran a los cinco minutos.

El despliegue usa una etiqueta de imagen con el commit y exige cambios rastreados
guardados. HISTORY_FILE permite una base separada al validar una versión nueva,
conservando el archivo anterior. No sobrescribir registros históricos para añadir
los campos nuevos.

bg.sh identifica el AnalysisRun propietario de la revisión y excluye los
análisis independientes. Paused con Inconclusive no se registra como aprobado;
promote exige Successful. También reconoce Healthy con análisis exitoso.

El workflow prueba Python 3.12, construye la imagen y valida los cinco estados
de API y Argo v1.10.0 en un kind aislado con simulaciones. Esa comprobación no
sustituye la prueba en la VM compartida con el modelo real.

## Cierre

Conservar salidas de pilotos, un historial completo y AnalysisRun de prueba.
Antes de abrir finales, los tres deben confirmar el commit congelado de main.
Este trabajo no abre las finales ni aprueba acuerdos en nombre del equipo.

La promoción asistida/automática requiere una integración anterior a la
promoción y pruebas de fallos del servicio. Retirar dryRun de un análisis
independiente posterior no bloquea el Rollout. No se activa autoPromotionEnabled.

Referencias: [dryRun e Inconclusive](https://argo-rollouts.readthedocs.io/en/stable/features/analysis/)
y [proveedor web](https://argo-rollouts.readthedocs.io/en/stable/analysis/web/).

## Validación en la VM compartida

La implementación del commit `9544bed34cc85f0cf832bd94368d656513b80c57` quedó
desplegada en `vm-devops-2`, Kubernetes v1.37.0 y Argo Rollouts v1.10.0. Pasaron
las 86 pruebas y los nueve pilotos por HTTP; los tres casos requeridos de Argo
produjeron Failed, Successful e Inconclusive, respectivamente, en dryRun.
El historial de nueve evaluaciones persistió idéntico tras reiniciar el pod.
Prometheus tiene el target activo y Grafana cargó los seis paneles del
dashboard `aiops-observation`. La alerta opcional permanece desactivada.

La entrega completa funciona bajo el bloqueo externo de A y repetirla reutiliza
el AnalysisRun existente. Alertmanager v0.35.1 aislado con receptor vacío aceptó
el aviso; once repeticiones/reinicio conservaron una sola alerta. Esa prueba no
usó el Alertmanager de la línea base ni envió mensajes a personas.

La imagen es `aiops-analyzer:9544bed34cc8`. Se usa
`/state/analyses-c-complete.sqlite3` para las nueve evaluaciones con campos nuevos.
El archivo anterior `/state/analyses.sqlite3` conserva su huella original.

Se utiliza un checkout separado en `/home/ubuntu/spring-petclinic-c`. El
checkout original del equipo y la especificación de PetClinic se conservaron.
Las evidencias nuevas están en `records/vm-C-complete/` de esa copia; las anteriores
siguen en `records/vm-C/`. El resumen publicable y el cierre están en
`docs/evidencias/fase5-integracion-C/validacion-vm.json` y `cierre-pendientes.json`.
La sesión tmux `aiops-c-api` mantiene un port-forward solo en loopback de la VM,
puerto 18002. Desde SSH puede consultarse `localhost:18002/docs` mediante túnel.
Esta validación no abrió resultados finales ni hizo merge a main.
