#!/usr/bin/env bash
# Importa UNA exportación terminada, guarda su veredicto y lo observa con Argo.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
FOLDER=${1:?Uso: observe.sh /ruta/exportacion-completa [salida.json]}
CLUSTER=${CLUSTER:-petclinic}
PYTHON=${PYTHON:-python3}
k() { kubectl --context "kind-$CLUSTER" -n petclinic "$@"; }
run_id=$("$PYTHON" - "$FOLDER/metadata.json" <<'PY'
import json,re,sys
m=json.load(open(sys.argv[1],encoding='utf-8-sig'))
r=m['run_id']
if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}',r):
    raise SystemExit('run_id inválido')
print(r)
PY
)
case "$FOLDER" in *.partial) echo 'Exportación parcial'; exit 1;; esac
[ -f "$FOLDER/metrics.json" ] && [ -f "$FOLDER/logs.jsonl" ]
OUTPUT=${2:-"$REPO/records/aiops/$run_id.json"}
mkdir -p "$(dirname "$OUTPUT")"
# Solo modifica recursos de C. Un bloqueo propio permite invocarlo desde una
# campaña de A que ya conserva cluster.lock; no promueve ni modifica PetClinic.
exec 9>"$HOME/aiops-observation.lock"
flock -w 180 9 || { echo 'Otra importación de C sigue ocupada'; exit 1; }
IMPORTER="aiops-import-$$"
trap 'k delete pod "$IMPORTER" --ignore-not-found --wait=false >/dev/null' EXIT
k run "$IMPORTER" --image=busybox:1.37 --restart=Never --overrides='{"spec":{"containers":[{"name":"import","image":"busybox:1.37","command":["sleep","300"],"volumeMounts":[{"name":"evidence","mountPath":"/evidence"}]}],"volumes":[{"name":"evidence","persistentVolumeClaim":{"claimName":"aiops-evidence"}}]}}'
k wait --for=condition=Ready "pod/$IMPORTER" --timeout=120s
k exec "$IMPORTER" -- mkdir -p /evidence/runs
if ! k exec "$IMPORTER" -- test -d "/evidence/runs/$run_id"; then
  k cp "$FOLDER" "$IMPORTER:/evidence/.incoming-$run_id"
  k exec "$IMPORTER" -- chmod -R a+rX "/evidence/.incoming-$run_id"
  k exec "$IMPORTER" -- mv "/evidence/.incoming-$run_id" "/evidence/runs/$run_id"
fi
# Una repetición nunca debe ocultar cambios en una evidencia ya importada.
for name in metadata.json metrics.json logs.jsonl; do
  local_sha=$(sha256sum "$FOLDER/$name" | cut -d' ' -f1)
  remote_sha=$(k exec "$IMPORTER" -- sha256sum "/evidence/runs/$run_id/$name" | cut -d' ' -f1)
  [ "$local_sha" = "$remote_sha" ] || { echo "Evidencia modificada: $run_id/$name"; exit 1; }
done
k exec deployment/aiops-analyzer -- python submit_export.py "/evidence/runs/$run_id/metadata.json" \
  --api http://127.0.0.1:8000 > "$OUTPUT"
"$PYTHON" "$REPO/analyzer/create_observation.py" "$OUTPUT" --context "kind-$CLUSTER" --output "$OUTPUT.argo.json"
echo "Evidencias: $OUTPUT y $OUTPUT.argo.json. No se promovió ni abortó el Rollout."
