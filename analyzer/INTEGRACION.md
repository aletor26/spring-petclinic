# Integración de Persona C

Primera entrega local: API, veredicto de la Tabla 10, historial SQLite, métricas,
simulación y adaptador para `signals.runner.run` de B. No recolecta datos ni
entrena el modelo. No despliega ni modifica el Rollout de la VM.

## Probar la API sin esperar el modelo

Desde la raíz del repositorio, en PowerShell con Python 3.12:

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r analyzer/requirements-test.txt
$env:PETCLINIC_ANALYZER_MODE = 'mock'
$env:PETCLINIC_HISTORY = 'records/mock.sqlite3'
.venv/Scripts/python.exe -m uvicorn observation_api:app --app-dir analyzer --host 127.0.0.1 --port 8000
```

Abrir `localhost:8000/docs`. En `POST /analyses`, enviar:

```json
{
  "run_id": "demo-001",
  "stable_hash": "aaa",
  "preview_hash": "bbb",
  "mock_scenario": "aprobado"
}
```

El resultado nuevo devuelve HTTP 201 y `synthetic: true`. Consultarlo con
`GET /verdict?run_id=demo-001`. También se pueden indicar `stable` y `preview`
para comprobar los hashes. `GET /analyses` lista el historial y `/metrics`
expone la disponibilidad y el último puntaje. `/healthz` comprueba el proceso
y el acceso al historial, sin afirmar que el modelo o los datos estén listos.

Repetir con un `run_id` diferente para cada `mock_scenario`:
`aprobado`, `rechazado`, `dudoso`, `dudoso_sin_evidencia`, `no_disponible`.
Los dos casos dudosos devuelven HTTP 200 con su veredicto; `no_disponible`
devuelve HTTP 503 al consultar `/verdict`. Crear el registro siempre devuelve
201, incluso si el análisis terminó sin evidencia disponible.

Los reintentos del mismo POST devuelven el registro existente con HTTP 200.
Un `run_id` es inmutable: cambiar hashes o escenario da HTTP 409. Una consulta
solo por hashes también da 409 si hay varias corridas coincidentes: incluir
`run_id` evita leer por accidente una evaluación de otra ventana. GET nunca
ejecuta las señales ni el modelo. Se conserva el resultado al reiniciar.
Una evaluación `no_disponible` se conserva como evidencia del fallo; esta
versión no reevalúa automáticamente el mismo identificador.

Las simulaciones sirven para pruebas del software; no son datos de entrenamiento
ni evidencias de rendimiento o precisión. Usar otra base SQLite para el modo
real. El servicio no tiene autenticación: usar loopback local o Service interno,
y no publicarlo en internet.

## Conectar la entrega de A y B

1. A entrega una carpeta por corrida bajo `PETCLINIC_RUNS_ROOT/<run_id>/`,
   con `metadata.json`, el archivo original de k6, `metrics.json` y `logs.jsonl`.
   El formato de campos está documentado en `signals/README.md`.
2. `metadata.json` debe tener `run_id`, `stable_hash` y `preview_hash` idénticos
   al POST. A debe terminar de exportar los archivos antes de notificar.
3. Reiniciar con `PETCLINIC_ANALYZER_MODE=signals` (valor predeterminado), otra
   ruta `PETCLINIC_HISTORY` y la raíz de evidencias real. Enviar el mismo JSON
   del ejemplo sin `mock_scenario`. El modo signals rechaza las simulaciones.
4. La API llama al módulo de B; no duplica sus cálculos. No usa `fault` ni
   `condition` para decidir. Conserva las señales, motivos y datos de trazabilidad
   disponibles (`commit`, `image`, `load_profile`, `start`, `end`). Acordar esos
   nombres con A: no se ha validado su exportador en la VM.
5. Cuando B entregue un modelo de confianza compatible con el entorno, montar
   el archivo, configurar `PETCLINIC_MODEL`, `PETCLINIC_MODEL_VERSION` y acordar
   el cambio `PETCLINIC_ISOLATION_MODE=required`.

Inicialmente IF está en `observation`: se conserva su señal pero no decide,
incluyendo cuando falta el modelo. Los pesos se redistribuyen a 100/3 por señal
de latencia, memoria y logs. En `required` se usan 28/28/28/16 y la falta del
modelo produce `dudoso_sin_evidencia`. Un error de una señal participante produce
`no_disponible`. Los guardarraíles no suman puntos. Pesos y umbral 75 son
provisionales, pendientes de aprobar y calibrar con pilotos.

La Tabla 10 se aplica en este orden: error, límite crítico, evidencia
insuficiente/no comparable, regresión confirmada, puntaje suficiente, dudoso.
Una regresión confirmada rechaza incluso con puntaje superior a 75.

## Docker y Kubernetes preparados

Construir desde la raíz, con Docker iniciado:

```shell
docker build -t aiops-analyzer:integration -f analyzer/Dockerfile analyzer
kind load docker-image aiops-analyzer:integration --name petclinic
```

Coordinar estos pasos y cualquier despliegue con A; no ejecutarlos durante
las mediciones. El contexto es `analyzer/`, para no incluir la app Java ni datos.

`k8s/aiops/analyzer.yaml` prepara un Deployment y Service internos en `petclinic`,
monta `k6-results` en solo lectura y usa otro PVC para SQLite y, cuando se copie,
el modelo en `/state`. La imagen se carga con kind antes de desplegar.
El volumen `/evidence` está vacío a propósito en esta primera entrega: se debe
reemplazar por el volumen del exportador de A, montado en solo lectura. El PVC
de k6 por sí solo no contiene las métricas y logs requeridos por B. Hasta cerrar
ese montaje, el servicio informará `no_disponible` para corridas reales.

`k8s/aiops/podmonitor.yaml` prepara el scraping con `honorLabels: true`.
Requiere los CRD de Prometheus Operator y el namespace `monitoring` existentes.
No se incluyó ninguna alerta del veredicto para mantenerla desactivada durante
la línea base. Grafana puede consultar `aiops_analyzer_score{synthetic="false"}`.

`k8s/aiops/analysis-template.example.yaml` es un ejemplo independiente para
consultar una corrida terminada, con `run-id` y hashes exactos. Usa `dryRun`:
los resultados no deciden promociones. Todavía no se enlaza al Rollout actual
ni se cambia `bg.sh`. Según la documentación de Argo, si no se cumple ni la
condición de éxito ni la de fallo, la medición es Inconclusive; el estado final
de un análisis en dryRun no equivale a la aprobación de esa métrica.

Referencias oficiales: [dryRun y estados de análisis](https://argo-rollouts.readthedocs.io/en/stable/features/analysis/)
y [proveedor web](https://argo-rollouts.readthedocs.io/en/stable/analysis/web/).

## Validación y pendientes para cerrar la integración

```shell
python -m unittest discover -s analyzer -v
```

Las pruebas cubren la Tabla 10 y su prioridad, rechazo con 77.6 puntos,
persistencia tras reinicios, idempotencia concurrente, consulta sin recálculo,
aislamiento de simulaciones y el adaptador real de B con evidencia sintética.
El workflow `analyzer-tests.yml` ejecuta la suite en Python 3.12 y construye
la imagen en CI. La prueba local usa el Python disponible en la PC.

Queda para la integración con la entrega real del equipo:

- Acordar y montar la exportación de A, con todos sus campos de trazabilidad.
- Instalar el modelo final de B y aprobar el modo y parámetros de IF.
- Notificar desde k6/exportador después del renombrado y exportación final,
  también cuando k6 falle, conservando su código de salida original.
- Incorporar la métrica al AnalysisTemplate actual y coordinar el momento de
  consulta con calentamiento y ventana; evitar un retraso fijo para toda ventana.
- Corregir `bg.sh` para inspeccionar la fase del AnalysisRun y sus métricas,
  distinguiendo `Inconclusive` de aprobado.
- Probar contra Argo Rollouts v1.10.0 y los PVC del clúster, crear el panel y
  capturar evidencias reales. No habilitar promoción automática en esta entrega.
