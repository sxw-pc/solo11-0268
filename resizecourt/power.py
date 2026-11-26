"""Keep consecutive synthetic board power samples for cooling tests."""
from .store import one, rows

SCHEMA = '''
CREATE TABLE IF NOT EXISTS board_power (
    board TEXT, tick INTEGER, load INTEGER,
    PRIMARY KEY (board, tick)
);
'''


def handle(db, event):
    if event['op'] != 'power-sample':
        return {'decision': 'unknown_operation'}
    board, tick, load = event['board'], event['tick'], event['load']
    if (not isinstance(board, str) or not board or type(tick) is not int or tick < 0
            or type(load) is not int or not 0 <= load <= 100):
        return {'decision': 'power_invalid'}
    tail = one(db, 'SELECT MAX(tick) AS tick FROM board_power WHERE board=?', (board,))['tick']
    if tick != (0 if tail is None else tail + 1):
        return {'decision': 'power_tick_not_next'}
    db.execute('INSERT INTO board_power VALUES (?,?,?)', (board, tick, load))
    return {'decision': 'power_sampled', 'tick': tick}


def history(db, board, horizon):
    return {sample['tick']: sample['load'] for sample in rows(db, '''
        SELECT tick,load FROM board_power WHERE board=? AND tick<? ORDER BY tick
    ''', (board, horizon))}
