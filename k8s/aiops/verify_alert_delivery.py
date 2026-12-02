"""Prueba contra un Alertmanager AISLADO con receptor vacío; nunca usar el de A."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'analyzer'))
from fastapi.testclient import TestClient
from observation_api import create_app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--isolated-alertmanager', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    base = args.isolated_alertmanager.rstrip('/')
    with urlopen(base + '/api/v2/alerts', timeout=10) as response:
        if json.load(response):
            raise SystemExit('La instancia debe estar aislada y vacía')
    payload = dict(run_id='c-notification-check', stable_hash='aaa', preview_hash='bbb', mock_scenario='rechazado')
    with tempfile.TemporaryDirectory() as folder:
        def app():
            return create_app(history_path=Path(folder) / 'history.sqlite3', mode='mock',
                              decision_manifest_path=None, alertmanager_url=base)
        with TestClient(app()) as client:
            created = client.post('/analyses', json=payload)
            assert created.status_code == 201 and created.json()['verdict'] == 'rechazado'
            for _ in range(10):
                assert client.post('/analyses', json=payload).status_code == 200
            notification = client.get('/analyses/c-notification-check/notification').json()
            assert notification['status'] == 'sent'
        with TestClient(app()) as client:
            assert client.post('/analyses', json=payload).status_code == 200
        with urlopen(base + '/api/v2/alerts', timeout=10) as response:
            alerts = json.load(response)
        assert len(alerts) == 1 and alerts[0]['labels']['run_id'] == payload['run_id']
        assert alerts[0]['labels']['synthetic'] == 'true'
        document = dict(validated_at=datetime.now(timezone.utc).isoformat(),
                        instance='isolated_discard_receiver', production_alertmanager_used=False,
                        initial_post_http=created.status_code, replay_requests=11,
                        notification=notification, active_alerts=len(alerts),
                        labels=alerts[0]['labels'], effective_action='ninguna')
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(document, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print(json.dumps(document, ensure_ascii=False))


if __name__ == '__main__':
    main()
