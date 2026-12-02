#!/usr/bin/env bash
# Ejecuta un escenario del catálogo siempre con los mismos tiempos.
#
#   ./scenario.sh <escenario> <versión-nueva> [--pilot|--final]
#
# Escenarios: sana latency slow-query visit-write heap-leak postgres-down oups
#
#   postgres-down  PostgreSQL se apaga en el minuto 3 de la ventana medida y vuelve en el 6.
#   oups           Una solicitud por segundo a /oups de PREVIEW durante la ventana medida.
#
# Sin opción, termina después del análisis: una persona decide promote o abort.
# --pilot y --final descartan PREVIEW siempre, aunque esté sana, para no cambiar la versión
# activa. Ese abort no es una decisión. Exportan a data/pilotos.csv o data/finales.csv.
# Las horas de cada falla quedan en records/injections.jsonl.
#
# No toma el bloqueo del clúster. Usarlo así, desde la raíz del repo:
#   flock -n ~/cluster.lock bash k8s/bluegreen/scenario.sh sana piloto-sana-1 --pilot
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
RECORDS="$HERE/records/deployments.jsonl"
EVENTS="$HERE/records/injections.jsonl"
PREVIEW_URL=http://localhost:8081
WINDOW=10m
RATE=5
OUTAGE_START=180      # segundos desde el inicio de la ventana medida
OUTAGE_SECONDS=180

log()  { printf '\033[1;33m[escenario]\033[0m %s\n' "$*"; }
fail() { printf '\033[1;31m[escenario] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }
k()    { kubectl --context kind-petclinic -n petclinic "$@"; }

scenario="${1:-}" version="${2:-}" mode="${3:-}"
case "$scenario" in
  sana|postgres-down|oups) fault="" ;;
  latency|slow-query|visit-write|heap-leak) fault="$scenario" ;;
  *) sed -n '2,19p' "$0"; exit 1 ;;
esac
[[ "$version" =~ ^[a-z0-9][a-z0-9.-]*$ ]] || fail "versión inválida: '$version'"
case "$mode" in
  "") dataset="" ;;
  --pilot) dataset="$REPO/data/pilotos.csv" ;;
  --final) dataset="$REPO/data/finales.csv" ;;
  *) fail "opción desconocida: $mode" ;;
esac
command -v jq >/dev/null || fail "falta jq"
mkdir -p "$(dirname "$RECORDS")"
touch "$RECORDS"
if jq -en --arg v "$version" 'any(inputs; .action == "deploy" and .version == $v)' "$RECORDS" >/dev/null; then
  fail "la versión $version ya se usó: elige un nombre nuevo"
fi
[ "$(k get statefulset petclinic-db -o jsonpath='{.status.readyReplicas}')" = 1 ] \
  || fail "PostgreSQL no está listo"
phase="$(k get rollout petclinic -o jsonpath='{.status.phase}')"
case "$phase" in
  Healthy|Degraded) ;;
  *) fail "el Rollout está en '$phase': otra corrida sigue en curso o espera una decisión" ;;
esac

event() {  # event <nombre> [detalle]
  jq -nc --arg time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" --arg version "$version" \
    --arg scenario "$scenario" --arg event "$1" --arg detail "${2:-}" \
    '{time:$time,version:$version,scenario:$scenario,event:$event,detail:$detail}' >> "$EVENTS"
}
happened() {  # happened <evento>: ocurrió en esta corrida
  [ -f "$EVENTS" ] && jq -en --arg v "$version" --arg e "$1" \
    'any(inputs; .version == $v and .event == $e)' "$EVENTS" >/dev/null
}
last_k6_job() {
  k get jobs --sort-by=.metadata.creationTimestamp -o name | sed -n '/k6-window/p' | tail -n 1
}

last_analysis() {
  k get analysisrun --sort-by=.metadata.creationTimestamp -o name | tail -n 1
}

wait_window() {  # espera a que termine el calentamiento del Job nuevo
  local job output
  while :; do
    job="$(last_k6_job || true)"
    if [ -n "$job" ] && [ "$job" != "$previous_job" ]; then
      output="$(k logs "$job" 2>/dev/null || true)"
      if [[ "$output" == *"Ventana "* ]]; then return 0; fi
    fi
    sleep 2
  done
}

inject_postgres() {
  wait_window
  event ventana
  sleep "$OUTAGE_START"
  k scale statefulset petclinic-db --replicas=0 >/dev/null
  event postgres_apagado
  sleep "$OUTAGE_SECONDS"
  k scale statefulset petclinic-db --replicas=1 >/dev/null
  event postgres_encendido
}

inject_oups() {
  wait_window
  event ventana
  event oups_inicio
  while :; do
    curl -s -m 5 -o /dev/null "$PREVIEW_URL/oups" || true
    sleep 1
  done
}

injector=""
cleanup() {
  local code=$?
  trap - EXIT INT TERM
  if [ -n "$injector" ]; then
    kill "$injector" 2>/dev/null || true
    wait "$injector" 2>/dev/null || true
  fi
  if [ "$scenario" = postgres-down ]; then
    # Pase lo que pase, la base compartida debe quedar encendida.
    k scale statefulset petclinic-db --replicas=1 >/dev/null \
      || log "REVISAR: no se pudo encender PostgreSQL"
  fi
  exit "$code"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

previous_job="$(last_k6_job)"
previous_analysis="$(last_analysis)"
log "$scenario -> $version (carga $RATE/s, ventana $WINDOW)"
case "$scenario" in
  postgres-down) inject_postgres & injector=$! ;;
  oups)          inject_oups & injector=$! ;;
esac

args=("$version" --window "$WINDOW" --rate "$RATE")
[ -z "$fault" ] || args+=(--fault "$fault")
deploy_code=0
AIOPS_EXPORT_OWNER=scenario bash "$HERE/bg.sh" deploy "${args[@]}" || deploy_code=$?

if [ -n "$injector" ]; then
  [ "$scenario" != oups ] || { happened oups_inicio && event oups_fin; } || true
  kill "$injector" 2>/dev/null || true
  wait "$injector" 2>/dev/null || true
  injector=""
fi

# bg.sh también falla si el análisis rechaza la versión: eso es un resultado válido.
record="$(jq -c 'select(.action == "deploy")' "$RECORDS" | tail -n 1)"
[ -n "$record" ] && [ "$(jq -r .version <<<"$record")" = "$version" ] \
  || fail "no se registró el despliegue de $version (código $deploy_code)"
result="$(jq -r .result <<<"$record")"
analysis="$(jq -r .analysis_run <<<"$record")"
[ -n "$analysis" ] && [ "${previous_analysis##*/}" != "$analysis" ] \
  || fail "el registro no corresponde al análisis de $version: no uses esta corrida"
# bg.sh solo mira el Rollout, que puede quedar Degraded con el análisis sin terminar.
# Repetir la corrida depende de si el análisis terminó, nunca de si detectó la falla.
analysis_phase="$(jq -r .analysis_phase <<<"$record")"
case "$result/$analysis_phase" in
  analysis-ok/Successful|analysis-failed/Failed|analysis-failed/Error|analysis-inconclusive/Inconclusive) ;;
  *)
    [ -z "$mode" ] || bash "$HERE/bg.sh" abort || log "REVISAR: no se pudo descartar PREVIEW"
    fail "el análisis no terminó ($result, $analysis_phase): no uses esta corrida" ;;
esac

if [ "$scenario" = postgres-down ]; then
  happened postgres_apagado && happened postgres_encendido \
    || fail "la caída de PostgreSQL no se aplicó completa: no uses esta corrida"
  k rollout status statefulset/petclinic-db --timeout=180s
elif [ "$scenario" = oups ]; then
  happened oups_inicio || fail "no se enviaron solicitudes a /oups: no uses esta corrida"
fi
log "Análisis de $version: $result ($analysis)"

if [ -z "$mode" ]; then
  export_args=(--analysis-run "$analysis" --solo-evidencia)
  case "$scenario" in postgres-down|oups) export_args+=(--fault "$scenario");; esac
  if [ "${AIOPS_OBSERVATION:-on}" = off ]; then export_args+=(--no-analyzer); fi
  "${PYTHON:-python3}" "$REPO/analyzer/export_window.py" "${export_args[@]}" \
    || log 'Aviso: falló la exportación; se conserva el resultado del despliegue'
  log "Falta la decisión: bg.sh promote o bg.sh abort"
  exit 0
fi

if [ "$result" = analysis-ok ]; then
  bash "$HERE/bg.sh" abort
fi
export_args=(--analysis-run "$analysis" --dataset "$dataset")
# Las finales quedan cerradas hasta el congelamiento. No se evalúan durante la campaña.
if [ "$mode" = --final ]; then export_args+=(--no-analyzer); fi
if [ "${AIOPS_OBSERVATION:-on}" = off ]; then export_args+=(--no-analyzer); fi
case "$scenario" in
  postgres-down|oups) export_args+=(--fault "$scenario") ;;
esac
"${PYTHON:-python3}" "$REPO/analyzer/export_window.py" "${export_args[@]}"
log "CORRIDA COMPLETA: $scenario ($version)"
