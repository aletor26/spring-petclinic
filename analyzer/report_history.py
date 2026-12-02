"""Exporta trazabilidad y tiempos sin recalcular veredictos ni inventar MTTD."""
import argparse
from contextlib import closing
import csv
import json
from pathlib import Path
import sqlite3


def export_history(database, output):
    database, output = Path(database).resolve(), Path(output)
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
        records = [json.loads(row[0]) for row in db.execute('SELECT record FROM analyses ORDER BY id')]
        has_notifications = db.execute("SELECT 1 FROM sqlite_master WHERE name='notifications'").fetchone()
        notifications = dict(db.execute('SELECT run_id,status FROM notifications')) if has_notifications else {}
    columns = ['run_id', 'verdict', 'score', 'detection', 'problem_type', 'synthetic', 'analyzer_commit',
               'configuration_sha256', 'evaluation_started_at', 'evaluation_finished_at',
               'processing_seconds', 'export_finished_at', 'export_to_decision_seconds',
               'online_mttd_seconds', 'notification_status', 'notification_http_accepted',
               'effective_action']
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open('w', newline='', encoding='utf-8') as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for record in records:
            timing = record.get('timing', {})
            status = notifications.get(record['run_id'], 'legacy_unrecorded')
            row = {key: record.get(key) for key in columns[:3] + ['synthetic', 'analyzer_commit', 'effective_action']}
            row.update({key: record.get('evaluation', {}).get(key) for key in ('detection', 'problem_type')})
            row.update({key: timing.get(key) for key in columns[8:14]})
            row.update(configuration_sha256=(record.get('configuration') or {}).get('configuration_sha256'),
                       notification_status=status, notification_http_accepted=int(status == 'sent'))
            writer.writerow(row)
    return len(records)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    print(f'{export_history(args.database, args.output)} evaluaciones exportadas; MTTD en línea permanece vacío.')
