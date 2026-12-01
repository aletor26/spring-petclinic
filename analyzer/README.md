# Latencias de k6 por revisión de PetClinic

La API también ofrece veredictos persistidos, simulaciones y un adaptador para
las señales de B. Ver [la guía de integración de C](INTEGRACION.md).

Desde la raíz del repositorio, con Python 3, se puede analizar un archivo de la
carpeta `k6/results/` del artefacto `bluegreen-evidencias`. El mismo formato
se obtiene del clúster con `k8s/bluegreen/bg.sh results`.

```sh
python analyzer/k6_report.py RUTA_AL_JSON_GZ --deployments RUTA_A_DEPLOYMENTS_JSONL
python analyzer/k6_report.py RUTA_AL_JSON_GZ --samples > corrida.json
python -m unittest discover -s analyzer
```

El informe JSON agrupa las mediciones de `http_req_duration` por ruta etiquetada
y método HTTP efectivo. Conserva los errores HTTP y distingue el POST de una
visita del GET posterior a la redirección. Para cada destino muestra el número
de peticiones, la mediana y el p95 en milisegundos (interpolación lineal).
Cuando falta un destino, sus percentiles quedan en `null`. El campo
`both_targets_present` solo comprueba la presencia de muestras en ambos lados.

`--samples` agrega cada latencia con su hora, versión, destino, método, ruta y
estado HTTP para el análisis estadístico posterior. `--deployments` enlaza el
nombre original del archivo comprimido con el evento `deploy` mediante la
versión y los hashes de preview y stable. Comprueba las versiones observadas
y requiere una coincidencia única. Se pueden usar ambas opciones juntas.

Estos datos describen las peticiones durante la corrida. Para preparar la
referencia de Isolation Forest se deben cruzar las ventanas saludables con
las métricas de CPU, memoria, GC y conexiones de Prometheus.

## Análisis en modo lectura

Desde la raíz del repositorio, con Python 3.11 o 3.12 y un entorno virtual activo:

```sh
python -m pip install -r analyzer/requirements-test.txt
python -m unittest discover -s analyzer -v
python analyzer/latency_analysis.py RUTA_AL_JSON_GZ --deployments RUTA_A_DEPLOYMENTS_JSONL
```

Por operación obtendrás el número de observaciones, la diferencia de medianas
(preview menos active, en ms), U de preview y el valor p unilateral de
Mann-Whitney para la hipótesis de latencias mayores en preview. Se conservan
las peticiones de todos los estados HTTP. El valor p es exploratorio, sin
corrección por comparaciones múltiples. El mínimo técnico por lado es dos y
se ajusta con `--min-samples`; el mínimo operativo se calibra con carga real.

`--block-seconds N` usa la mediana de cada intervalo UTC de N segundos,
sin solapamiento y con datos de ambos destinos. El mínimo pasa a contar
bloques. Las cargas compartidas pueden seguir correlacionadas tras agrupar.
Para interpretar una regresión se necesitan cobertura, independencia defendible,
magnitud relevante y persistencia en corridas repetidas.

## Referencia de Isolation Forest

La entrada CSV tiene esta cabecera:

```csv
run_id,revision,target,load_profile,split,condition,vets_p95_ms,process_cpu_ratio,heap_mib,gc_pause_seconds,pool_active_mean
```

Una fila representa una revisión durante una ventana poscalentamiento de
10 minutos. Usa como `run_id` el AnalysisRun, conserva el hash de la revisión
en `revision` y registra el perfil de carga aplicado. Antes de exportar,
comprueba cobertura temporal, mínimo de peticiones y réplicas comparables.
Descarta ventanas con huecos. Las columnas numéricas propuestas son:

| Columna | Medición durante la ventana para esa revisión |
|---|---|
| vets_p95_ms | p95 de GET /vets.html en ms a partir del histograma HTTP agregado de la revisión |
| process_cpu_ratio | Media temporal del uso de CPU del proceso, promediado entre réplicas, de 0 a 1 |
| heap_mib | Heap usado en MiB, sumando áreas heap por pod y promediando entre réplicas y en el tiempo |
| gc_pause_seconds | Aumento acumulado de segundos en pausas de GC por pod, promediado entre réplicas |
| pool_active_mean | Conexiones activas del pool de PetClinic, promediadas entre réplicas y en el tiempo |

Usa `train` para corridas activas saludables a distintas cargas y
`calibration` para otras corridas activas saludables. Reserva `evaluation`
para corridas posteriores, saludables y con fallas conocidas. Cada corrida
pertenece a una única partición, aunque incluya active y preview.
`condition` acepta `healthy` y `fault`. El entrenamiento usa solo las cinco
columnas numéricas, con idéntica definición en entrenamiento e inferencia.

```sh
python analyzer/reference_model.py ventanas.csv referencia.joblib --quantile 0.95
```

El cuantil 0.95 ilustra un valor a calibrar. El entrenamiento fija la semilla,
calcula el umbral sobre el grupo de calibración y muestra las desviaciones
en evaluación. Un valor de desviación mayor indica una ventana más atípica
respecto de la referencia saludable. Conserva el CSV, las consultas de origen
y el resumen junto al modelo. Carga únicamente modelos generados localmente
por el equipo con la misma versión de scikit-learn.

## Servicio FastAPI

En PowerShell, apunta el servicio a los archivos del análisis y ejecútalo
desde la raíz del repositorio:

```powershell
$env:PETCLINIC_K6_FILE = 'C:\ruta\corrida.json.gz'
$env:PETCLINIC_DEPLOYMENTS = 'C:\ruta\deployments.jsonl'
python -m uvicorn observation_api:app --app-dir analyzer --host 127.0.0.1 --port 8000
```

En http://127.0.0.1:8000/docs puedes ejecutar `GET /observation/latency`.
Admite los parámetros opcionales `min_samples` y `block_seconds`. El registro
de despliegues también es opcional. Para puntuar una ventana, configura
`PETCLINIC_MODEL` con la ruta del modelo de confianza antes de iniciar el
servicio. `POST /observation/deviation` recibe las cinco columnas numéricas
como objeto JSON. Si todavía falta la referencia devuelve HTTP 503. Los dos
endpoints devuelven observaciones y carecen de acciones sobre Argo Rollouts.

## Recolección del dataset

Estos scripts se ejecutan en la VM, desde la raíz del repo. Consultan Prometheus y Loki con
`kubectl`, sin port-forward, y solo usan la biblioteca estándar de Python.

| Archivo | Uso |
|---|---|
| `evidence.py` | Consultas de señales, series y logs. **La inferencia debe usar este mismo módulo** (`HttpSource` dentro del clúster) |
| `collect_runs.py` | Recolecta ventanas sanas de `train` y `calibration` sin supervisión |
| `export_window.py` | Exporta un despliegue real: un piloto o una corrida final |
| `reexport.py` | Recalcula ventanas ya exportadas en una carpeta nueva, con las consultas actuales |

Antes de recolectar, despliega una preview sana y **no la promuevas**:

```bash
python3 analyzer/collect_runs.py --dry-run        # revisa el clúster y muestra lo pendiente
flock -n ~/cluster.lock python3 analyzer/collect_runs.py --total 50
```

- `--total 50` recolecta 30 ventanas de `train` y 20 de `calibration`; `--total 30`, 18 y 12.
  Las cargas (3, 5 y 10 iteraciones/s) y las particiones se intercalan.
- Antes de cada ventana se borran las visitas de k6 y se **reinician los pods de ambas versiones**.
  Así las corridas no comparten el estado de la JVM, y active se mide igual que una preview:
  recién iniciada y con el mismo calentamiento. Siguen compartiendo la VM y PostgreSQL.
- El Job de k6 sale del AnalysisTemplate instalado en el clúster.
- Si se corta, se vuelve a ejecutar el mismo comando y continúa con lo que falta. Se detiene
  después de 3 corridas seguidas sin éxito.

Después de cada piloto o corrida final, y de su `promote` o `abort`:

```bash
python3 analyzer/export_window.py --dataset data/pilotos.csv   # data/finales.csv para las finales
```

Para la caída de PostgreSQL y `/oups`, agrega `--fault postgres-down` o `--fault oups`. Para
probar el exportador sin agregar filas, usa `--solo-evidencia` en lugar de `--dataset`. Cada
corrida se exporta una sola vez. `reference_model.py` necesita un CSV que una `ventanas.csv` con
los pilotos o con las corridas finales, **nunca con ambos**.

Cada corrida se guarda en `data/runs/<run_id>/`: `metadata.json`, `metrics.json`, `logs.jsonl` y
el archivo original de k6. Las ventanas con datos faltantes, huecos, poco tráfico o una cantidad
incorrecta de pods se conservan ahí, pero van a `data/descartes.csv` y no al dataset.
En la evaluación, que k6 envíe menos solicitudes de las previstas no descarta la ventana: si la
app está lenta o caída, es un efecto de la falla. Queda registrado en `k6.low_traffic`.

`fault` solo aparece en `metadata.json`, para evaluar los resultados. **No debe llegar a las
señales ni al veredicto.** Los logs se guardan completos, así que quien los analice debe excluir
los mensajes que contengan `FAULT=`.

### Salud de PostgreSQL y de los pods

`metrics.json` incluye `health`, con el formato que leen los guardarraíles (`signals/`):

```json
{"postgres_shared_outage": false,
 "active": {"pods_down": 0, "restarts": 0},
 "preview": {"pods_down": 0, "restarts": 0}}
```

| Campo | Significado | Fuente (kube-state-metrics) |
|---|---|---|
| `postgres_shared_outage` | `true` si PostgreSQL no estuvo listo en al menos una lectura | `kube_statefulset_status_replicas_ready`, la misma que usa la alerta `PostgresDown` |
| `pods_down` | Máximo de pods esperados (2) que faltaron **a la vez** | `kube_replicaset_status_ready_replicas` del ReplicaSet de cada hash |
| `restarts` | Reinicios del contenedor `petclinic` **dentro de la ventana** | `kube_pod_container_status_restarts_total` |

- Un problema observado siempre se informa. Para informar `false` o `0` se necesita al menos el 90 %
  de las lecturas. **Si faltan datos, el campo se omite** y el guardarraíl queda en `insufficient`.
- `health_detail` guarda las lecturas disponibles y esperadas, los reinicios por pod, la primera y
  última lectura sin PostgreSQL y las consultas usadas.
- `health` no asigna responsabilidades: eso lo decide el guardarraíl. En `train` y `calibration`,
  una ventana con alguno de estos problemas se descarta. En la evaluación se conserva.
- **Límites:** hay una lectura cada 15 s, así que una caída más corta puede no verse. Los reinicios
  son un contador, por lo que suelen detectarse aunque sean breves. La lectura de PostgreSQL muestra
  si el servidor estaba listo, no si cada pod podía conectarse ni si las consultas eran lentas.

### Cálculo del pool (`evidence_version` 2)

`pool_active_mean` es el promedio de conexiones ocupadas por pod:

```text
aumento de hikaricp_connections_usage_seconds_sum en la ventana / segundos de la ventana
```

La versión 1 promediaba `hikaricp_connections_active`, leído cada 15 s. Los usos duran unos
milisegundos, por lo que el valor era casi siempre 0. El tiempo acumulado sí los incluye.
El uso se suma **cuando se devuelve la conexión**. Si una sigue ocupada al final de la ventana, ese
uso aún no aparece. Por eso también se guardan `pool_pending`, `pool_max` y `pool_timeouts_total`.

**No mezcles versiones de evidencia** entre entrenamiento, calibración, pilotos y corridas finales.
Para actualizar ventanas anteriores, usa el reexportador **antes de que venza la retención de 48 h y
nunca durante una medición**:

```bash
python3 analyzer/reexport.py --source data --output data-v2
```

La carpeta original no cambia. El script falla si las otras 4 señales dan otro valor, si cambia la
cantidad de logs o si una fila deja de ser válida. En ese caso, **no uses la carpeta nueva para
entrenar**. Las corridas descartadas nunca vuelven al dataset.
