"""Shrink a real extent bank and assign the physically released suffix."""
from . import slab
from .store import one, rows

SCHEMA = """
CREATE TABLE IF NOT EXISTS tail_assignments(id TEXT PRIMARY KEY, bank TEXT, start INTEGER, length INTEGER, consumer TEXT);
"""


def handle(db, command):
    bank = one(db, 'SELECT * FROM page_banks WHERE id=?', (command['bank'],))
    if not bank:
        return {'decision': 'bank_denied'}
    if command['op'] == 'claim-tail':
        start, length = command['start'], command['length']
        used = one(db, 'SELECT id FROM tail_assignments WHERE bank=? AND start+length>? AND start<?',
                   (bank['id'], start, start+length))
        if start < bank['end_page'] or length <= 0 or start+length > bank['original_end'] or used:
            return {'decision': 'tail_unavailable'}
        db.execute('INSERT INTO tail_assignments VALUES (?,?,?,?,?)',
                   (command['id'], bank['id'], start, length, command['consumer']))
        return {'decision': 'tail_granted', 'start': start, 'length': length}
    if command['op'] != 'shrink':
        return {'decision': 'unknown_operation'}
    cap = command['size']
    if not 0 < cap < bank['end_page']:
        return {'decision': 'shrink_denied'}
    extents = rows(db, 'SELECT * FROM page_extents WHERE bank=? ORDER BY start', (bank['id'],))
    used = slab.occupied(db, bank['id'])
    moves = []
    for extent in extents:
        if extent['start'] + extent['length'] <= cap:
            continue
        slots = range(cap - extent['length'] + 1)
        dest = next((start for start in slots if not set(range(start, start+extent['length'])) & used), None)
        if extent['fixed'] or dest is None:
            return {'decision': 'shrink_blocked', 'extent': extent['id']}
        used.update(range(dest, dest+extent['length']))
        used.difference_update(range(extent['start'], extent['start']+extent['length']))
        moves.append((extent, dest))
    for extent, dest in moves:
        if not slab.move(db, bank, extent, dest):
            raise RuntimeError('validated move cannot be applied')
    db.execute('UPDATE page_banks SET end_page=?,revision=revision+1 WHERE id=?', (cap, bank['id']))
    return {'decision': 'bank_shrunk', 'end_page': cap, 'moved': [extent['id'] for extent, _ in moves]}
