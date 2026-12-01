#!/usr/bin/env bash
# Ejecuta sin supervisión todos los pilotos o todas las corridas finales.
#
#   flock -n ~/cluster.lock bash k8s/bluegreen/campaign.sh pilotos
#   flock -n ~/cluster.lock bash k8s/bluegreen/campaign.sh finales
#
# pilotos: 3 sanas, 1 de /oups y 1 por cada falla (9).
# finales: 5 sanas, 3 de /oups y 3 por cada falla (23), intercaladas.
#
# Los nombres de versión son neutros (final-01...) para no revelar el escenario.
# Si se corta, se vuelve a ejecutar y continúa con las corridas que faltan. Una corrida
# fallida se repite con otro nombre. Se detiene tras 3 fallos seguidos.
#
# PREVIEW siempre se descarta, así que en data/alertas-<campaña>.csv NO son válidas las
# columnas de decisión (decision, hora_decision, detectada, falso_positivo y decidido_por).
# Ese archivo solo sirve para las alertas. La decisión de la alternativa A se calcula
# después, con una regla fija.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
RECORDS="$HERE/records/deployments.jsonl"
PROGRESS="$HERE/records/campaign.jsonl"
MAX_FAILURES=3

log()  { printf '\033[1;32m[campaña %s UTC]\033[0m %s\n' "$(date -u +%H:%M:%S)" "$*"; }
fail() { printf '\033[1;31m[campaña] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }

campaign="${1:-}"
case "$campaign" in
  pilotos)
    prefix=piloto mode=--pilot
    plan=(sana latency slow-query oups visit-write sana heap-leak postgres-down sana) ;;
  finales)
    prefix=final mode=--final
    plan=(sana latency slow-query visit-write oups heap-leak postgres-down
          slow-query sana heap-leak latency sana postgres-down visit-write oups
          visit-write oups sana postgres-down latency heap-leak sana slow-query) ;;
  *) sed -n '2,20p' "$0"; exit 1 ;;
esac
[ -z "$(git -C "$REPO" status --porcelain --untracked-files=no)" ] \
  || fail "hay cambios sin commit: no se podría reproducir la campaña"
mkdir -p "$(dirname "$RECORDS")" "$REPO/data"
touch "$RECORDS" "$PROGRESS"

completed() {  # completed <número>
  jq -en --arg c "$campaign" --arg s "$1" 'any(inputs; .campaign == $c and .slot == $s)' \
    "$PROGRESS" >/dev/null
}
new_version() {  # primer nombre sin usar: final-01, final-01-b, final-01-c...
  local suffix
  for suffix in "" -b -c -d -e -f; do
    if ! jq -en --arg v "$prefix-$1$suffix" \
        'any(inputs; .action == "deploy" and .version == $v)' "$RECORDS" >/dev/null; then
      echo "$prefix-$1$suffix"
      return 0
    fi
  done
  return 1
}

commit="$(git -C "$REPO" rev-parse HEAD)"
failures=0 missing=0
log "$campaign: ${#plan[@]} corridas, commit $commit"
for i in "${!plan[@]}"; do
  slot="$(printf '%02d' $((i + 1)))"
  scenario="${plan[$i]}"
  if completed "$slot"; then continue; fi
  version="$(new_version "$slot")" || fail "demasiados intentos de la corrida $slot"
  log "Corrida $slot de ${#plan[@]}: $version"
  if bash "$HERE/scenario.sh" "$scenario" "$version" "$mode"; then
    failures=0
    alerts_fault="$scenario"
    [ "$scenario" != sana ] || alerts_fault=ninguna
    python3 "$REPO/k8s/observability/baseline/linea_base.py" registrar --corrida "$slot" \
      --fault "$alerts_fault" --csv "$REPO/data/alertas-$campaign.csv" >/dev/null \
      || log "Aviso: no se guardaron las alertas de $version; recupéralas de Loki antes de 48 h"
    jq -nc --arg campaign "$campaign" --arg slot "$slot" --arg scenario "$scenario" \
      --arg version "$version" --arg commit "$commit" \
      --arg time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
      '{time:$time,campaign:$campaign,slot:$slot,scenario:$scenario,version:$version,commit:$commit}' \
      >> "$PROGRESS"
  else
    failures=$((failures + 1)) missing=$((missing + 1))
    log "Falló la corrida $slot ($version)"
    [ "$failures" -lt "$MAX_FAILURES" ] || fail "$MAX_FAILURES fallos seguidos: revisa antes de continuar"
  fi
done
[ "$missing" -eq 0 ] || fail "faltan $missing corridas: vuelve a ejecutar el mismo comando"
log "CAMPAÑA COMPLETA: $campaign"
