#!/usr/bin/env bash
# Despliegue de C en kind; usar con el turno de la VM y sin mediciones en curso.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
MODEL=${1:?Uso: deploy.sh /ruta/modelo02.joblib /ruta/pilotos/runs}
RUNS=${2:?Falta carpeta de exportaciones completas}
CLUSTER=${CLUSTER:-petclinic}
IMAGE=${IMAGE:-aiops-analyzer:$(git -C "$REPO" rev-parse --short=12 HEAD)}
HISTORY_FILE=${HISTORY_FILE:-analyses.sqlite3}
[[ "$HISTORY_FILE" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*\.sqlite3$ ]] || { echo 'HISTORY_FILE inválido'; exit 1; }
git -C "$REPO" diff --quiet HEAD || { echo 'Guardar los cambios en un commit antes de desplegar'; exit 1; }
IMPORTER="aiops-import-$$"
kc() { kubectl --context "kind-$CLUSTER" "$@"; }
k() { kc -n petclinic "$@"; }
[ -d "$RUNS" ] && [ -f "$MODEL" ]
# Validar bytes con biblioteca estándar, antes de construir o tocar el clúster.
python3 - "$REPO" "$MODEL" <<'PY'
import hashlib,json,pathlib,sys
repo,model=map(pathlib.Path,sys.argv[1:])
manifest=json.loads((repo/'analyzer/config/referencia-decision.json').read_text())
for path,key in ((model,'model_sha256'),(repo/'analyzer/config/parametros-senales.json','parameters_sha256')):
    if hashlib.sha256(path.read_bytes()).hexdigest()!=manifest[key]:
        raise SystemExit('Huella no coincide: '+str(path))
PY
exec 9>"$HOME/cluster.lock"
flock -n 9 || { echo 'Clúster ocupado'; exit 1; }
docker build --build-arg "ANALYZER_COMMIT=$(git -C "$REPO" rev-parse HEAD)" -t "$IMAGE" -f "$REPO/analyzer/Dockerfile" "$REPO/analyzer"
kind load docker-image "$IMAGE" --name "$CLUSTER"
k create configmap aiops-config --from-file="$REPO/analyzer/config/parametros-senales.json" \
  --from-file="$REPO/analyzer/config/referencia-decision.json" --dry-run=client -o yaml | k apply -f -
sed -e "s|image: aiops-analyzer:integration|image: $IMAGE|" \
    -e "s|/state/analyses.sqlite3|/state/$HISTORY_FILE|" "$HERE/analyzer.yaml" | kc apply -f -
trap 'k delete pod "$IMPORTER" --ignore-not-found --wait=false >/dev/null' EXIT
k run "$IMPORTER" --image=busybox:1.37 --restart=Never --overrides='{"spec":{"securityContext":{"fsGroup":10001},"containers":[{"name":"import","image":"busybox:1.37","command":["sleep","600"],"volumeMounts":[{"name":"state","mountPath":"/state"},{"name":"evidence","mountPath":"/evidence"}]}],"volumes":[{"name":"state","persistentVolumeClaim":{"claimName":"aiops-state"}},{"name":"evidence","persistentVolumeClaim":{"claimName":"aiops-evidence"}}]}}'
k wait --for=condition=Ready "pod/$IMPORTER" --timeout=120s
k exec "$IMPORTER" -- mkdir -p /state/model /evidence/runs
kc -n petclinic cp "$MODEL" "$IMPORTER:/state/model/if-v2-referencia-02.joblib"
for directory in "$RUNS"/*; do
  [ -d "$directory" ] || continue
  [ -f "$directory/metadata.json" ] && [ -f "$directory/metrics.json" ] && [ -f "$directory/logs.jsonl" ]
  case "$directory" in *.partial) echo 'Exportación parcial'; exit 1;; esac
  name=$(basename "$directory")
  # No sobrescribir una exportación ya importada: conservar evidencia e identidad.
  if k exec "$IMPORTER" -- test -e "/evidence/runs/$name"; then
    echo "Ya importada, se conserva: $name"
  else
    kc -n petclinic cp "$directory" "$IMPORTER:/evidence/runs/"
  fi
done
k exec "$IMPORTER" -- sh -c 'chown 10001:10001 /state; chmod 2770 /state; chmod -R a+rX /state/model /evidence/runs'
k rollout restart deployment/aiops-analyzer
k rollout status deployment/aiops-analyzer --timeout=180s
kc apply -f "$HERE/podmonitor.yaml"
kc apply -f "$HERE/analysis-template.yaml"
kc -n monitoring create configmap dashboard-aiops-observation --from-file="$REPO/k8s/observability/dashboards/aiops-observation.json" \
  --dry-run=client -o yaml | kc label --local -f - grafana_dashboard=1 -o yaml | kc apply -f -
echo 'API lista. Promoción automática y alerta del veredicto permanecen desactivadas.'
echo 'Acceso local: kubectl --context kind-petclinic -n petclinic port-forward svc/aiops-analyzer 8000:80'
