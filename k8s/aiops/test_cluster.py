"""Prueba aislada de los cinco estados de API y proveedor web de Argo v1.10.0."""
import json
import argparse
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

root = Path(__file__).resolve().parents[2]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--context', default='kind-petclinic')
parser.add_argument('--api', default='http://127.0.0.1:18000')
args = parser.parse_args()
output = root / 'records/cluster-smoke'
output.mkdir(parents=True, exist_ok=True)
base = args.api.rstrip('/')
for attempt in range(30):
    try:
        with urlopen(base + '/healthz', timeout=2) as response:
            assert response.status == 200
        break
    except OSError:
        time.sleep(1)
else:
    raise SystemExit('La API no quedó lista')
for scenario in ('aprobado', 'rechazado', 'dudoso', 'dudoso_sin_evidencia', 'no_disponible'):
    payload = dict(run_id='cluster-' + scenario, stable_hash='aaa', preview_hash='bbb', mock_scenario=scenario)
    request = Request(base + '/analyses', data=json.dumps(payload).encode(),
                      headers={'Content-Type': 'application/json'}, method='POST')
    with urlopen(request, timeout=30) as response:
        assert response.status == 201
    try:
        response = urlopen(base + '/verdict?' + urlencode({'run_id': payload['run_id']}), timeout=10)
    except HTTPError as exc:
        response = exc
    with response:
        assert response.status == (503 if scenario == 'no_disponible' else 200)
        record = json.load(response)
        assert record['verdict'] == scenario and record['synthetic'] is True
    path = output / (scenario + '.json')
    path.write_text(json.dumps(record), encoding='utf-8')
    subprocess.run([sys.executable, str(root / 'analyzer/create_observation.py'), str(path),
                    '--context', args.context, '--output', str(output / (scenario + '.argo.json'))], check=True)
