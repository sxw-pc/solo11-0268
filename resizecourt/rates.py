"""Synthetic, time-scoped rates for chargeable extra CPU."""
from .store import one, rows

SCHEMA = '''
CREATE TABLE IF NOT EXISTS cpu_tariffs (
    id TEXT PRIMARY KEY, tenant TEXT, starts INTEGER, ends INTEGER, units_per_cpu_tick INTEGER
);
'''


def handle(db, event):
    if event['op'] != 'tariff-publish':
        return {'decision': 'unknown_operation'}
    start, end, amount = event['starts'], event['ends'], event['units_per_cpu_tick']
    if any(type(v) is not int for v in (start, end, amount)) or start < 0 or start >= end or amount < 0:
        return {'decision': 'tariff_invalid'}
    if one(db, 'SELECT 1 FROM cpu_tariffs WHERE id=? OR (tenant=? AND starts<? AND ends>?)',
           (event['id'], event['tenant'], end, start)):
        return {'decision': 'tariff_conflict'}
    db.execute('INSERT INTO cpu_tariffs VALUES (?,?,?,?,?)', (event['id'], event['tenant'], start, end, amount))
    return {'decision': 'tariff_published'}


def calculate(db, tenant, starts, ends, delta):
    tariffs = rows(db, 'SELECT * FROM cpu_tariffs WHERE tenant=? AND starts<? AND ends>? ORDER BY starts',
                   (tenant, ends, starts))
    cursor, lines = starts, []
    for tariff in tariffs:
        if tariff['starts'] > cursor:
            return None
        stop = min(tariff['ends'], ends)
        lines.append({'tariff': tariff['id'], 'from': cursor, 'to': stop,
                      'amount': (stop-cursor)*delta*tariff['units_per_cpu_tick']})
        cursor = stop
    return lines if cursor == ends else None
