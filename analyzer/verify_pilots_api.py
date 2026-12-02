"""Evalúa pilotos exportados por la API y guarda respuestas e historial de prueba.

No consulta la VM ni busca resultados finales. No cambia modelos ni parámetros.
"""
import argparse
import json
from pathlib import Path
import tempfile

from fastapi.testclient import TestClient
import httpx

from decision_config import DEFAULT_MANIFEST
from observation_api import create_app
from signals.export_reader import hashes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runs-root', type=Path, required=True)
    parser.add_argument('--model', type=Path, required=True)
    parser.add_argument('--manifest', type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument('--parameters', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--analyzer-commit', default='unrecorded')
    parser.add_argument('--api', help='API ya desplegada; usar historial vacío para exigir HTTP 201')
    args = parser.parse_args()
    expected = {'piloto-01': 'aprobado', 'piloto-02': 'rechazado', 'piloto-03': 'rechazado',
                'piloto-04-b': 'aprobado', 'piloto-05': 'rechazado', 'piloto-06-b': 'aprobado',
                'piloto-07': 'rechazado', 'piloto-08-b': 'dudoso_sin_evidencia', 'piloto-09': 'aprobado'}
    results, found = [], set()
    # Primero se exige una carpeta que contenga solo los nueve pilotos previstos.
    # El nombre se usa para contrastar expectativas de la prueba, nunca para decidir en la API.
    exports = []
    for path in sorted(args.runs_root.glob('*/metadata.json')):
        metadata = json.loads(path.read_text(encoding='utf-8-sig'))
        name = metadata.get('preview_version')
        if name not in expected or name in found:
            raise SystemExit('La carpeta de prueba debe contener solo los nueve pilotos originales')
        found.add(name)
        exports.append((name, metadata))
    if found != set(expected):
        raise SystemExit('Faltan pilotos de la entrega de B')
    with tempfile.TemporaryDirectory() as temp:
        app = create_app(model_path=args.model, history_path=Path(temp) / 'pilots.sqlite3',
                         runs_root=args.runs_root, mode='signals', decision_manifest_path=args.manifest,
                         parameters_path=args.parameters, analyzer_commit=args.analyzer_commit)
        with (httpx.Client(base_url=args.api, timeout=120) if args.api else TestClient(app)) as client:
            health = client.get('/healthz')
            if health.status_code != 200:
                raise SystemExit('Configuración no disponible: ' + health.text)
            for name, metadata in exports:
                revisions = hashes(metadata)
                payload = dict(run_id=metadata['run_id'], stable_hash=revisions['active'], preview_hash=revisions['preview'])
                created = client.post('/analyses', json=payload)
                query = dict(run_id=payload['run_id'], stable=payload['stable_hash'], preview=payload['preview_hash'])
                response = client.get('/verdict', params=query)
                record = response.json()
                success = (created.status_code == 201 and response.status_code == 200
                           and record.get('verdict') == expected[name]
                           and any(s['name'] == 'isolation_forest' and s['status'] == 'ok' for s in record.get('signals', [])))
                if name == 'piloto-08-b':
                    success = success and record['evaluation']['problem_type'] == 'postgres_shared_outage' and record['evaluation']['detection'] is True
                result = dict(pilot=name, POST=created.status_code, GET=response.status_code,
                              expected=expected[name], passed=bool(success), record=record)
                results.append(result)
                print(json.dumps(dict(pilot=name, POST=created.status_code, GET=response.status_code,
                                      verdict=record.get('verdict'), score=record.get('score'),
                                      evaluation=record.get('evaluation'), passed=bool(success))))
            document = dict(pilots=results, history=client.get('/analyses', params={'limit': 100}).json()['items'])
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
    if not all(result['passed'] for result in results):
        raise SystemExit('Hay diferencias respecto a los pilotos esperados; revisar la salida sin ajustar con finales')


if __name__ == '__main__':
    main()
