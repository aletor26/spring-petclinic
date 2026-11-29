# Pruebas de la persona B en la VM

## 1. Actualizar la copia del equipo

Entrar por SSH y acordar con A un momento sin mediciones. En la VM compartida ejecutar cada bloque por separado. El primer bloque debe mostrar la rama main. Si hay cambios locales o alguien tiene una tanda activa, coordinar con quien la está usando antes de actualizar.

```bash
cd ~/spring-petclinic
git status --short --branch
```

```bash
git pull --ff-only origin main
git log -1 --oneline
test -f analyzer/signal_examples.py && echo "Código de B presente"
```

Registrar el commit que se va a probar. Si Git indica que las ramas divergieron, conservar los cambios locales y revisar la copia del equipo antes de continuar.

## 2. Instalar y probar en Python 3.12

Usar el entorno del analizador preparado en la bitácora.

```bash
source ~/.venvs/aiops/bin/activate
python --version
python -m pip install -r analyzer/requirements-test.txt
python -m pip check
python -m unittest discover -s analyzer -v
```

El último comando debe terminar en `OK`. Guardar el recuento y el commit. Los pasos 2 y 3 se pueden ejecutar antes de recibir archivos de A.

## 3. Probar cuatro casos de extremo a extremo

Desde la raíz del repositorio crear un directorio temporal nuevo. Mantener la misma sesión Bash para los bloques siguientes.

```bash
B_TMP=$(mktemp -d)
python analyzer/signal_examples.py "$B_TMP/ejemplos"
for caso in sana regresion incompleta postgres-compartida; do
  (cd analyzer && python -m signals "$B_TMP/ejemplos/$caso") > "$B_TMP/$caso.json" || break
  echo "$caso"
  jq -r '.[] | [.name,.status,.critical,.regression,.comparable] | @tsv' "$B_TMP/$caso.json"
done
```

| Caso | Resultado esperado |
|---|---|
| sana | Guardarraíles, latencia, memoria y logs en ok. Ninguna regresión. |
| regresion | Latencia, memoria y logs en ok con regression=true. |
| incompleta | Latencia, memoria y logs en insufficient. |
| postgres-compartida | Guardarraíl en insufficient con comparable=false y critical=false. |

Isolation Forest queda en insufficient en los cuatro casos al ejecutarlos sin modelo. El CLI puede devolver código de salida 0 aunque una señal tenga status=error. Revisar siempre el JSON.

## 4. Verificar qué métrica de memoria existe

Hacer esta lectura breve con A, fuera de medición y cuando active y preview tengan revisiones distintas. Desde la raíz del repo consultar los puertos locales de PetClinic.

```bash
for puerto in 8080 8081; do
  curl -fsS "http://127.0.0.1:$puerto/actuator/info" || break
  curl -fsS "http://127.0.0.1:$puerto/actuator/prometheus" -o "$B_TMP/metricas-$puerto.txt" || break
  grep -E '^# (HELP|TYPE) jvm_(memory_usage_after_gc|gc_live_data_size_bytes|memory_used_bytes)( |$)' "$B_TMP/metricas-$puerto.txt"
done
```

Anotar nombre, unidad y descripción en las dos revisiones. Si el valor post-GC es una fracción, hace falta un denominador compatible por pod y pool para convertirla a MiB. Si falta una serie post-GC comparable, acordar con A el mínimo por minuto de la suma de `jvm_memory_used_bytes{area="heap"}` por pod, convertida de bytes a MiB. En Prometheus verificar series para los dos pods de cada hash dentro de la ventana. Consultar el Service una vez por puerto permite identificar métricas candidatas, pero la cobertura por pod se verifica en la exportación.

## 5. Probar el primer piloto real de A

Pedir a A el identificador de la exportación tras el calentamiento. Desde la raíz ejecutar lo siguiente e ingresar el identificador entregado.

```bash
read -r -p "run_id del piloto: " RUN_ID
B_RUN="$PWD/data/runs/$RUN_ID"
ls -lh "$B_RUN"
(cd analyzer && python -m signals "$B_RUN") > "$B_TMP/piloto.json"
jq '.[] | {name,status,critical,regression,comparable,reasons}' "$B_TMP/piloto.json"
```

La carpeta debe contener un único archivo original de k6, metadata.json, metrics.json y logs.jsonl. En un piloto sano completo, comprobar que las cuatro primeras señales sean evaluables. Investigar cualquier error leyendo reasons. Si hay una regresión en un piloto sano, revisar los datos, el calentamiento y los umbrales. Guardar el JSON con el identificador de corrida y commit. En un piloto con falla, contrastar las señales con el escenario conocido al evaluar los resultados. C recibe las señales sin la etiqueta del escenario.

## 6. Entrenar con datos de A y entregar a C

Con la base de 30 ventanas sanas de active en train, 20 en calibration y pilotos separados en evaluation, continuar desde la raíz. Ajustar la ruta CSV al nombre que entregó A. El directorio nuevo permite conservar juntos los artefactos de cada entrenamiento.

```bash
B_MODEL=$(mktemp -d "$B_TMP/modelo-XXXXXX")
python analyzer/reference_model.py data/ventanas-pilotos.csv "$B_MODEL/referencia.joblib" --quantile 0.95 > "$B_MODEL/resumen.json"
python -m pip freeze > "$B_MODEL/versiones.txt"
jq '{threshold,quantile,reference_runs}' "$B_MODEL/resumen.json"
(cd analyzer && python -m signals "$B_RUN" --model "$B_MODEL/referencia.joblib") > "$B_TMP/piloto-con-modelo.json"
jq '.[] | select(.name=="isolation_forest")' "$B_TMP/piloto-con-modelo.json"
```

Se espera status=ok si metrics.json incluye las cinco variables de preview. Si ya se acordaron parámetros de señales, agregar `--parameters /ruta/al/archivo.json` al comando de señales. Comparar pilotos sanos y por falla, justificar la elección de pesos y decidir con A y C si el modelo cuenta en el puntaje. Copiar el modelo, resumen, CSV, consultas, parámetros, commit y versiones fuera del directorio temporal y de la VM al almacenamiento acordado. C necesita el modelo y la versión exacta de scikit-learn para cargarlo.

## 7. Cerrar con las corridas finales

Después del dryRun de C, congelar el código, modelo, consultas, pesos y umbrales. A entrega las 28 corridas y el equipo registra sus decisiones independientes. C entrega las decisiones de cada alternativa sobre las mismas ventanas. Registrar en el CSV los casos sin decisión e incluir su cobertura en el informe.

```bash
python analyzer/compare_runs.py data/decisiones-finales.csv > "$B_TMP/comparacion-final.json"
jq 'map_values(.global)' "$B_TMP/comparacion-final.json"
```

Entregar al equipo las tablas globales y por falla, con los conteos, precisión, detección, falsos positivos y cobertura. El README de esta carpeta contiene el contrato de entrada y salida y los encabezados exactos del CSV.
