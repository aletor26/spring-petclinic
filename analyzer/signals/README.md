# Señales de B para PetClinic

Base comprobada del repositorio aletor26/spring-petclinic en `bb2ee80`. El código procesa una ventana exportada. A prepara esa evidencia y C consume las señales para aplicar la Tabla 10.

## Probar desde la PC

Desde la carpeta que contiene `analyzer/`, con Python 3.12 y el entorno virtual del proyecto activo, ejecutar las siguientes líneas.

```shell
python -m pip install -r analyzer/requirements-test.txt
python -m unittest discover -s analyzer -v
python analyzer/signal_examples.py ejemplos-prueba
cd analyzer
python -m signals ../ejemplos-prueba/sana
python -m signals ../ejemplos-prueba/postgres-compartida
```

El generador requiere un directorio de destino nuevo. Sus mediciones son inventadas. La primera corrida produce cuatro señales evaluables e Isolation Forest pendiente. En la segunda, el guardarraíl indica que las versiones no son comparables.

## Entrega que necesita B de A

Propuesta de campos internos para la primera exportación. Los nombres de los archivos siguen la sección 9. A y B deben contrastar campos, unidades, cobertura y etiquetas con un piloto.

| Archivo | Contenido leído |
|---|---|
| Archivo original de k6, único `*.json.gz` de la carpeta | Puntos `http_req_duration` con las etiquetas del lector existente y puntos `checks` con `check=visita registrada` y `target`. Excluir de la medición la ejecución de calentamiento. |
| `metadata.json` | `stable_hash` y `preview_hash`. Las señales usan solo esos campos de este archivo. |
| `metrics.json`, campo `health` | `postgres_shared_outage` booleano obtenido de la observación de la base compartida. Por destino (`active`, `preview`), `restarts` es el incremento en la ventana y `pods_down` el número de pods esperados afectados. Dejar ausentes los campos desconocidos. |
| `metrics.json`, campo `heap_mib` | Por destino y nombre de pod, lista de pares [segundos desde el fin del calentamiento, heap en MiB]. Usar la misma fuente y unidad en ambos destinos. Si hay una medición válida del heap tras GC, convertirla a MiB. Una proporción requiere su denominador para convertirse. La alternativa usa el mínimo de las lecturas del heap por minuto. |
| `metrics.json`, campos `requests` y `logs_complete` | Por destino, número de solicitudes en la ventana y confirmación de que la consulta de Loki terminó y cubrió la ventana completa. Un archivo vacío con consulta completa significa cero eventos. |
| `logs.jsonl` | Un objeto por línea con `hash`, `level`, `message` y, si está disponible, `route`. A normaliza el nivel ECS y exporta solo el intervalo posterior al calentamiento. |
| `metrics.json`, campo opcional `preview_features` | Las cinco variables con los nombres y unidades de `reference_model.FEATURES`, obtenidas con las mismas consultas que en el entrenamiento. |

## Entrega de B para C

### Lectura de las carpetas de export_window.py

También se aceptan las exportaciones finalizadas de A. El lector comprueba `active_hash` y `preview_hash` de metadata.json frente al nombre original de k6. Para las señales que leen métricas contrasta los hashes y el intervalo con metrics.json. Obtiene el tráfico de `k6.requests`, las cinco variables de `targets.preview.features` y las series de `targets.<destino>.series.heap_used_bytes`. Usa las lecturas por pod en la ventana de medición [inicio, fin), convierte bytes a MiB y aplica los mínimos por minuto. El indicador post-GC del pool long-lived es una proporción y requiere un denominador compatible para utilizarse como memoria absoluta.

Para Loki se admite el formato `target, hash, level, line`. Se extrae el mensaje del JSON interno cuando corresponde. El exportador publica la carpeta final después de completar la consulta a Loki, por lo que un logs.jsonl vacío en esa carpeta representa cero eventos. La salud de PostgreSQL compartido y el estado de los pods requieren evidencia observada para evaluar los guardarraíles. La etiqueta experimental queda reservada para la evaluación posterior.

### API de Python

Desde el entorno de Python del analizador, C puede importar `run` de `signals.runner` y llamar a `run(Path(carpeta), model_path=Path(modelo), parameters=parametros)`. Cada señal devuelve `name`, `status`, `severity`, `critical`, `regression`, `comparable` y `reasons`. Los nombres son `guardrails`, `latency`, `memory`, `logs` e `isolation_forest`.

Los guardarraíles comunican incumplimientos atribuibles con `critical=true` y quedan fuera de la suma. Una base compartida caída produce `insufficient` y `comparable=false`. Los fallos de lectura o formato producen `error`. Una desviación de Isolation Forest aporta evidencia adicional y por sí sola deja `regression=false`. C aplica el orden de la Tabla 10 y la decisión acordada sobre el modo de observación del modelo.

## Parámetros que se deciden en los pilotos

La latencia usa Mann–Whitney unilateral, Holm sobre las operaciones evaluables, medianas de bloques comunes de 10 s, un mínimo de 30 bloques y un incremento relativo mínimo del 20 %. Los valores iniciales ajustables son 20 ms y tres bloques consecutivos. En memoria, el valor inicial es 1 MiB/min de crecimiento positivo y de exceso respecto a la mediana de pendientes de active. Se requieren dos pods por destino y ocho minutos comunes consecutivos como mínimo. En logs, el valor inicial es dos eventos y una tasa por solicitud al menos dos veces superior a active. La severidad provisional es binaria. Estos valores necesitan pilotos y aprobación del equipo.

Ejemplo de archivo para `--parameters parametros.json` durante los pilotos y para conservar después con el commit.

```json
{"latency":{"min_ms":20,"persistence":3},"memory":{"min_growth":1},"logs":{"min_events":2,"rate_ratio":2}}
```

## Modelo y evaluación formal

Desde la raíz del proyecto, con 30 ventanas sanas de entrenamiento, 20 de calibración y pilotos en la partición evaluation, crear la carpeta `models` y ejecutar el entrenamiento existente.

```shell
python analyzer/reference_model.py data/ventanas-pilotos.csv models/referencia-v1.joblib --quantile 0.95 > models/referencia-v1.json
```

Guardar el CSV, consultas, versión de scikit-learn, JSON y modelo. Validar los pilotos con A y C, aprobar los parámetros y congelarlos antes de las corridas finales. Para puntuar una nueva exportación con el modelo congelado, desde `analyzer/` ejecutar `python -m signals ../data/runs/RUN_ID --model ../models/referencia-v1.joblib --parameters ../parametros.json`.

Para el informe, construir un CSV con las columnas `run_id,escenario,esperada,A,B,C_sin_IF,C_completa`. Una fila representa una corrida final, con las cuatro configuraciones aplicadas a la misma evidencia. Antes de ver los resultados, fijar con el equipo qué constituye una detección para cada escenario, incluido PostgreSQL compartido, y cómo se interpretan los veredictos dudosos. Registrar la decisión de referencia independiente en `esperada` (1 o 0). En cada alternativa usar 1 para detección, 0 para ausencia de detección y una celda vacía para una decisión no evaluable.

Desde la raíz, `python analyzer/compare_runs.py data/decisiones-finales.csv` calcula verdaderos y falsos positivos y negativos, casos sin decisión, cobertura, detección, tasa de falsos positivos y precisión, globalmente y por escenario. Las tasas de clasificación se calculan sobre los casos con decisión. La cobertura indica cuántas corridas entraron en esos denominadores. Un denominador cero se informa como null. Para el informe del equipo, completar tiempos y alertas por despliegue a partir del historial de C y la línea base de A.
