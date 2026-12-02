"""Entrega una exportación completa a C y registra un recibo recuperable.

Sin --api, importa al PVC y crea automáticamente la observación dryRun.
No busca carpetas: solo procesa la exportación indicada por A o el usuario.
"""
import argparse
from datetime import datetime, timezone
import json
import re
from pathlib import Path
import subprocess
import sys

REPO = Path(__file__).resolve().parents[1]


def authorize(metadata, frozen_commit):
    # Las finales no se puntúan antes del congelamiento acordado por el equipo.
    if str(metadata.get('preview_version', '')).startswith('final-'):
        if not frozen_commit:
            return False
        head = subprocess.check_output(['git', '-C', str(REPO), 'rev-parse', 'HEAD'], text=True).strip()
        if frozen_commit != head:
            raise ValueError('El commit indicado no coincide con el checkout congelado')
        subprocess.run(['git', '-C', str(REPO), 'diff', '--quiet', 'HEAD'], check=True)
    return True


def complete_export(folder, *, api=None, frozen_commit=None, receipts=None):
    folder = Path(folder).resolve()
    metadata = json.loads((folder / 'metadata.json').read_text(encoding='utf-8-sig'))
    run_id = metadata['run_id']
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', run_id) or folder.name.endswith('.partial'):
        raise ValueError('Identidad o exportación parcial inválida')
    receipts = Path(receipts) if receipts else REPO / 'records/aiops-delivery'
    receipts.mkdir(parents=True, exist_ok=True)
    receipt = dict(run_id=run_id, folder=str(folder), status='pending', transport='api' if api else 'cluster',
                   requested_at=datetime.now(timezone.utc).isoformat(), frozen_commit=frozen_commit)
    path = receipts / (run_id + '.json')
    def save():
        import os
        temporary = path.with_suffix(f'.{os.getpid()}.tmp')
        temporary.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        temporary.replace(path)
    try:
        if not authorize(metadata, frozen_commit):
            receipt['status'] = 'awaiting_team_freeze'
            save()
            print('Final conservada sin evaluar: falta confirmar el commit congelado del equipo.')
            return receipt
        for name in ('metrics.json', 'logs.jsonl'):
            if not (folder / name).is_file():
                raise ValueError('Exportación incompleta: ' + name)
        save()
        if api:
            from submit_export import submit
            record = submit(folder / 'metadata.json', api)
            output = receipts / (run_id + '.verdict.json')
            output.write_text(json.dumps(record, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        else:
            output = receipts / (run_id + '.verdict.json')
            subprocess.run(['bash', str(REPO / 'k8s/aiops/observe.sh'), str(folder), str(output)], check=True)
        receipt.update(status='delivered', verdict_file=str(output),
                       finished_at=datetime.now(timezone.utc).isoformat())
        save()
        print('Observación C guardada: ' + str(output))
    except Exception as exc:
        receipt.update(status='failed', error=str(exc), finished_at=datetime.now(timezone.utc).isoformat())
        save()
        print('Aviso: exportación conservada; reintentar complete_export.py para ' + run_id + ': ' + str(exc), file=sys.stderr)
    return receipt


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--api')
    parser.add_argument('--frozen-commit')
    parser.add_argument('--receipts', type=Path)
    args = parser.parse_args()
    receipt = complete_export(args.folder, api=args.api, frozen_commit=args.frozen_commit, receipts=args.receipts)
    raise SystemExit(0 if receipt['status'] == 'delivered' else 2)
