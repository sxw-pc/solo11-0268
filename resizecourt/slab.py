"""Model a small page bank, reference-stable extent moves and page leases."""
import json

from .store import one, rows

SCHEMA = """
CREATE TABLE IF NOT EXISTS page_banks(id TEXT PRIMARY KEY, end_page INTEGER, original_end INTEGER, revision INTEGER);
CREATE TABLE IF NOT EXISTS page_extents(bank TEXT, id TEXT, start INTEGER, length INTEGER, content TEXT, fixed INTEGER, PRIMARY KEY(bank, id));
CREATE TABLE IF NOT EXISTS page_leases(bank TEXT, id TEXT, start INTEGER, length INTEGER, holder TEXT, PRIMARY KEY(bank, id));
"""


def occupied(db, bank):
    return {p for extent in rows(db, 'SELECT start,length FROM page_extents WHERE bank=?', (bank,))
            for p in range(extent['start'], extent['start'] + extent['length'])}


def leased(db, bank):
    """Pages pinned by leases other processes hold against this bank."""
    return {p for lease in rows(db, 'SELECT start,length FROM page_leases WHERE bank=?', (bank,))
            for p in range(lease['start'], lease['start'] + lease['length'])}


def move(db, bank, extent, start):
    # A full object only: the destination run must be completely empty at move
    # time, inside the bank, disjoint from the source, and free of leases.
    cells = set(range(start, start + extent['length']))
    if (extent['fixed'] or start < 0 or start + extent['length'] > bank['end_page']
            or cells & occupied(db, bank['id']) or cells & leased(db, bank['id'])):
        return False
    db.execute('UPDATE page_extents SET start=? WHERE bank=? AND id=?', (start, bank['id'], extent['id']))
    db.execute('UPDATE page_banks SET revision=revision+1 WHERE id=?', (bank['id'],))
    return True


def handle(db, command):
    op = command['op']
    key = command['bank']
    bank = one(db, 'SELECT * FROM page_banks WHERE id=?', (key,))
    if op == 'bank':
        if bank or command['size'] < 1:
            return {'decision': 'bank_denied'}
        db.execute('INSERT INTO page_banks VALUES (?,?,?,0)', (key, command['size'], command['size']))
        return {'decision': 'bank_ready'}
    if not bank:
        return {'decision': 'bank_denied'}
    if op == 'lease':
        start, length = command['start'], command['length']
        cells = set(range(start, start + length))
        lease = one(db, 'SELECT * FROM page_leases WHERE bank=? AND id=?', (key, command['id']))
        if (lease or length <= 0 or start < 0 or start + length > bank['end_page']
                or cells & leased(db, key)):
            return {'decision': 'lease_denied'}
        db.execute('INSERT INTO page_leases VALUES (?,?,?,?,?)',
                   (key, command['id'], start, length, command.get('holder', command['id'])))
        db.execute('UPDATE page_banks SET revision=revision+1 WHERE id=?', (key,))
        return {'decision': 'lease_held', 'start': start, 'length': length}
    if op == 'release':
        lease = one(db, 'SELECT * FROM page_leases WHERE bank=? AND id=?', (key, command['id']))
        if not lease:
            return {'decision': 'release_denied'}
        db.execute('DELETE FROM page_leases WHERE bank=? AND id=?', (key, command['id']))
        db.execute('UPDATE page_banks SET revision=revision+1 WHERE id=?', (key,))
        return {'decision': 'lease_released', 'start': lease['start'], 'length': lease['length']}
    extent = one(db, 'SELECT * FROM page_extents WHERE bank=? AND id=?', (key, command['id']))
    if op == 'place':
        start, data = command['start'], command['data']
        cells = set(range(start, start + len(data)))
        if (not data or extent or start < 0 or start + len(data) > bank['end_page']
                or cells & occupied(db, key) or cells & leased(db, key)):
            return {'decision': 'placement_denied'}
        db.execute('INSERT INTO page_extents VALUES (?,?,?,?,?,?)',
                   (key, command['id'], start, len(data), json.dumps(data), int(command.get('fixed', False))))
        db.execute('UPDATE page_banks SET revision=revision+1 WHERE id=?', (key,))
        return {'decision': 'extent_placed'}
    if op == 'read' and extent:
        return {'decision': 'extent_read', 'start': extent['start'], 'data': json.loads(extent['content'])}
    if op == 'move' and extent:
        return {'decision': 'extent_moved' if move(db, bank, extent, command['start']) else 'move_denied'}
    return {'decision': 'extent_denied'}
