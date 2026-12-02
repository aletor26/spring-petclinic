"""Crea un AnalysisRun independiente en dryRun para un veredicto ya guardado."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import time


def analysis_run(template, record):
    spec = template['spec']
    names = {metric['name'] for metric in spec['metrics']}
    if names != {'aiops-verdict'} or spec.get('dryRun') != [{'metricName': 'aiops-verdict'}]:
        raise ValueError('Solo se permite la métrica de observación en dryRun')
    values = {'run-id': record['run_id'], 'stable-hash': record['stable_hash'],
              'preview-hash': record['preview_hash'],
              'configuration-sha256': record['configuration']['configuration_sha256']}
    identity = json.dumps(dict(values=values, analyzer_commit=record.get('analyzer_commit'),
                               created_at=record.get('created_at')), sort_keys=True).encode()
    return dict(apiVersion='argoproj.io/v1alpha1', kind='AnalysisRun',
                metadata=dict(name='aiops-observe-' + hashlib.sha256(identity).hexdigest()[:24], namespace='petclinic',
                              labels={'app': 'aiops-analyzer', 'mode': 'observation'},
                              annotations={'aiops/run-id': record['run_id']}),
                spec={**spec, 'args': [dict(name=name, value=value) for name, value in values.items()]})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('record', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--context', default='kind-petclinic')
    parser.add_argument('--timeout', type=int, default=120)
    args = parser.parse_args()
    record = json.loads(args.record.read_text(encoding='utf-8-sig'))
    command = ['kubectl', '--context', args.context, '-n', 'petclinic']
    def kubectl(*parts, payload=None):
        output = subprocess.check_output(command + list(parts), input=payload, timeout=30)
        return json.loads(output) if output.strip() else None
    template = kubectl('get', 'analysistemplate', 'aiops-observation', '-o', 'json')
    desired = analysis_run(template, record)
    existing = kubectl('get', 'analysisrun', desired['metadata']['name'], '--ignore-not-found', '-o', 'json')
    if existing:
        if existing['spec'] != desired['spec']:
            # Argo puede agregar valores por defecto; comparar la identidad y el dryRun.
            if (existing['spec'].get('args') != desired['spec']['args']
                    or existing['spec'].get('dryRun') != desired['spec']['dryRun']
                    or existing['metadata'].get('annotations', {}).get('aiops/run-id') != record['run_id']):
                raise ValueError('AnalysisRun existente con identidad distinta')
        run = existing
    else:
        run = kubectl('create', '-f', '-', '-o', 'json', payload=json.dumps(desired).encode())
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        run = kubectl('get', 'analysisrun', run['metadata']['name'], '-o', 'json')
        if run.get('status', {}).get('phase') in ('Successful', 'Failed', 'Error', 'Inconclusive'):
            break
        time.sleep(2)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(run, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    metric = next((m for m in run.get('status', {}).get('metricResults', []) if m['name'] == 'aiops-verdict'), {})
    expected = {'aprobado': 'Successful', 'rechazado': 'Failed', 'dudoso': 'Inconclusive',
                'dudoso_sin_evidencia': 'Inconclusive', 'no_disponible': 'Error'}[record['verdict']]
    print(json.dumps(dict(run_id=record['run_id'], analysis_run=run['metadata']['name'],
                          phase=run.get('status', {}).get('phase'), metric_phase=metric.get('phase'),
                          expected_metric_phase=expected, effective_action='ninguna')))
    if run.get('status', {}).get('phase') != 'Successful' or metric.get('phase') != expected:
        raise SystemExit('Resultado de dryRun distinto del esperado; revisar la evidencia')


if __name__ == '__main__':
    main()
