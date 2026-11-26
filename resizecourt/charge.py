"""Post and reverse charges for finalized local resize work."""
from . import rates
from .store import one

SCHEMA = '''
CREATE TABLE IF NOT EXISTS resize_charges (
    id TEXT PRIMARY KEY, request TEXT, starts INTEGER, ends INTEGER, amount INTEGER
);
CREATE TABLE IF NOT EXISTS resize_charge_lines (
    charge TEXT, tariff TEXT, starts INTEGER, ends INTEGER, amount INTEGER,
    PRIMARY KEY (charge, tariff)
);
CREATE TABLE IF NOT EXISTS resize_credits (
    id TEXT PRIMARY KEY, charge TEXT UNIQUE, amount INTEGER
);
'''


def handle(db, event):
    if event['op'] == 'charge-reverse':
        charge = one(db, 'SELECT * FROM resize_charges WHERE id=?', (event['charge'],))
        exists = one(db, 'SELECT 1 FROM resize_credits WHERE id=? OR charge=?', (event['id'], event['charge']))
        if not charge or exists:
            return {'decision': 'credit_denied'}
        db.execute('INSERT INTO resize_credits VALUES (?,?,?)', (event['id'], charge['id'], -charge['amount']))
        return {'decision': 'charge_reversed', 'credit': -charge['amount']}
    if event['op'] != 'charge-post':
        return {'decision': 'unknown_operation'}
    request = one(db, "SELECT * FROM resize_requests WHERE id=? AND status='effective'", (event['request'],))
    start, end = event['starts'], event['ends']
    if not request or any(type(v) is not int for v in (start, end)) or start<0 or start>=end:
        return {'decision': 'charge_denied'}
    if one(db, 'SELECT 1 FROM resize_charges WHERE id=? OR (request=? AND starts<? AND ends>?)',
           (event['id'], request['id'], end, start)):
        return {'decision': 'charge_conflict'}
    lines = rates.calculate(db, request['tenant'], start, end, max(0, request['target_cpu']-request['old_cpu']))
    if lines is None:
        return {'decision': 'tariff_gap'}
    amount = sum(line['amount'] for line in lines)
    db.execute('INSERT INTO resize_charges VALUES (?,?,?,?,?)', (event['id'], request['id'], start, end, amount))
    db.executemany('INSERT INTO resize_charge_lines VALUES (?,?,?,?,?)', (
        (event['id'], line['tariff'], line['from'], line['to'], line['amount']) for line in lines))
    return {'decision': 'charge_posted', 'amount': amount, 'lines': lines}
