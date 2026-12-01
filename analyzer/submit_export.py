"""Notifica una exportación completa al analizador; no consulta ni modifica Argo."""
import argparse
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from signals.export_reader import hashes


def submit(metadata_path, base_url):
    path = Path(metadata_path)
    if path.parent.name.endswith('.partial'):
        raise ValueError('La exportación todavía es parcial')
    metadata = json.loads(path.read_text(encoding='utf-8-sig'))
    revisions = hashes(metadata)
    payload = dict(run_id=metadata['run_id'], stable_hash=revisions['active'], preview_hash=revisions['preview'])
    base = base_url.rstrip('/')
    request = Request(base + '/analyses', data=json.dumps(payload).encode(),
                      headers={'Content-Type': 'application/json'}, method='POST')
    with urlopen(request, timeout=120) as response:
        created = json.load(response)
    query = dict(run_id=payload['run_id'], stable=payload['stable_hash'], preview=payload['preview_hash'])
    if created.get('configuration'):
        query['configuration_sha256'] = created['configuration']['configuration_sha256']
    try:
        response = urlopen(base + '/verdict?' + urlencode(query), timeout=30)
    except HTTPError as exc:
        if exc.code != 503:
            raise
        response = exc
    with response:
        record = json.load(response)
    if record.get('run_id') != payload['run_id']:
        raise ValueError('La respuesta no identifica la corrida solicitada')
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('metadata', type=Path)
    parser.add_argument('--api', required=True)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    record = submit(args.metadata, args.api)
    text = json.dumps(record, ensure_ascii=False, indent=2, allow_nan=False)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + '\n', encoding='utf-8')
    print(text)


if __name__ == '__main__':
    main()
