"""Evaluate a synthetic cooling trajectory against a published power history."""
import json

from . import power
from .store import one

SCHEMA = '''
CREATE TABLE IF NOT EXISTS cooling_checks (
    id TEXT PRIMARY KEY, board TEXT, forecast TEXT, temperatures TEXT
);
'''


def simulate(loads, fan, ambient, start):
    temperatures = []
    for load, setting in zip(loads, fan):
        start = max(ambient, start + load - setting)
        temperatures.append(start)
    return temperatures


def handle(db, event):
    if event['op'] != 'cooling-check':
        return {'decision': 'unknown_operation'}
    board = event['board']
    ambient, start, limit = event['ambient'], event['start'], event['limit']
    estimate, fan = event['forecast'], event['fan']
    if (not isinstance(board, str) or not board or
            any(type(value) is not int for value in (ambient, start, limit)) or not 0 <= ambient <= start <= limit or
            not isinstance(estimate, list) or not isinstance(fan, list) or not estimate or len(estimate) != len(fan) or
            any(type(value) is not int or not 0 <= value <= 100 for value in estimate + fan)):
        return {'decision': 'cooling_invalid'}
    if one(db, 'SELECT 1 FROM cooling_checks WHERE id=?', (event['id'],)):
        return {'decision': 'cooling_check_exists'}
    actual = power.history(db, board, len(estimate))
    loads = [actual.get(tick, default) for tick, default in enumerate(estimate)]
    temperatures = simulate(loads, fan, ambient, start)
    db.execute('INSERT INTO cooling_checks VALUES (?,?,?,?)',
               (event['id'], board, json.dumps(loads), json.dumps(temperatures)))
    peak = max(temperatures)
    return {'decision': 'cooling_limit_exceeded' if peak > limit else 'cooling_within_limit',
            'temperatures': temperatures, 'peak': peak, 'actual_ticks': sorted(actual)}
