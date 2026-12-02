"""Un intento HTTP por evaluación, con estado persistente y etiquetas estables.

No se reintenta un envío incierto: HTTP no permite garantizar exactamente una entrega.
El estado sending tras una caída requiere revisión; nunca se convierte en sent por suposición.
"""
from datetime import datetime, timedelta
import json
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


def alert(record):
    created = datetime.fromisoformat(record['created_at'])
    return dict(labels=dict(alertname='AiopsVerdict', run_id=record['run_id'],
                            version=record['preview_hash'], stable_hash=record['stable_hash'],
                            verdict=record['verdict'], mode='observation',
                            synthetic=str(record['synthetic']).lower(),
                            severity='info' if record['verdict'] == 'aprobado' else 'warning'),
                annotations=dict(summary=f"{record['run_id']}: {record['verdict']}",
                                 configuration_sha256=(record.get('configuration') or {}).get('configuration_sha256', ''),
                                 effective_action='ninguna'),
                startsAt=record['created_at'], endsAt=(created + timedelta(minutes=5)).isoformat())


def dispatch(history, record, base_url):
    if not history.claim_notification(record['run_id']):
        return
    try:
        parts = urlsplit(base_url)
        if parts.scheme not in ('http', 'https') or not parts.netloc or parts.query or parts.fragment:
            raise ValueError('URL de Alertmanager inválida')
        request = Request(base_url.rstrip('/') + '/api/v2/alerts',
                          data=json.dumps([alert(record)], allow_nan=False).encode(),
                          headers={'Content-Type': 'application/json'}, method='POST')
        with urlopen(request, timeout=5) as response:
            if not 200 <= response.status < 300:
                raise ValueError('Alertmanager no aceptó el aviso')
        history.finish_notification(record['run_id'], 'sent')
    except Exception as exc:
        # El fallo de notificación no altera el veredicto ni su HTTP de creación.
        history.finish_notification(record['run_id'], 'failed', str(exc)[:500])
        if hasattr(exc, 'close'):
            exc.close()
