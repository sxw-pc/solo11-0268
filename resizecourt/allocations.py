"""Absorb committed growth once an absolute node sample accounts for it."""
from .store import one

SCHEMA = '''
CREATE TABLE IF NOT EXISTS allocation_samples (
    node TEXT, generation INTEGER, cpu INTEGER, allocated INTEGER,
    PRIMARY KEY (node, generation)
);
CREATE TABLE IF NOT EXISTS allocation_adoptions (
    request TEXT PRIMARY KEY, reservation TEXT UNIQUE, node TEXT, generation INTEGER,
    delta INTEGER
);
'''


def reconcile(db, event):
    node_id = event['node']
    generation = event['generation']
    cpu, allocated = event['cpu'], event['allocated']
    included = event['included']
    current = one(db, 'SELECT * FROM node_capacity WHERE id=?', (node_id,))
    if not current or current['status'] != 'active' or generation <= current['generation']:
        return {'decision': 'sample_stale'}
    if not (0 <= allocated <= cpu) or len(set(included)) != len(included):
        return {'decision': 'sample_invalid'}

    reservations = []
    for request_id in included:
        reservation = one(db, '''
            SELECT n.id, n.delta FROM node_reservations n
            JOIN resize_requests r ON r.id=n.request
            JOIN capacity_claims c ON c.request=r.id AND c.node=n.node
            WHERE n.node=? AND r.id=? AND r.status='effective' AND c.status='consumed'
              AND n.status='active'
        ''', (node_id, request_id))
        adopted = one(db, 'SELECT * FROM allocation_adoptions WHERE request=?', (request_id,))
        if adopted and adopted['node'] == node_id:
            reservations.append((request_id, None, adopted['delta']))
        elif reservation:
            reservations.append((request_id, reservation['id'], reservation['delta']))
        else:
            return {'decision': 'sample_unproven', 'request': request_id}

    previous = one(db, 'SELECT COUNT(*) n FROM allocation_adoptions WHERE node=?', (node_id,))
    if sum(reservation_id is None for _, reservation_id, _ in reservations) != previous['n']:
        return {'decision': 'sample_lost_adoption'}
    if sum(delta for _, _, delta in reservations) > allocated:
        return {'decision': 'sample_understates_growth'}

    db.execute('INSERT INTO allocation_samples VALUES (?,?,?,?)', (node_id, generation, cpu, allocated))
    db.execute('UPDATE node_capacity SET generation=?,cpu=?,allocated=? WHERE id=?', (generation, cpu, allocated, node_id))
    db.execute("UPDATE capacity_claims SET status='review' WHERE node=? AND status='held'", (node_id,))
    newly_adopted = []
    for request_id, reservation_id, delta in reservations:
        if reservation_id is None:
            continue
        db.execute('INSERT INTO allocation_adoptions VALUES (?,?,?,?,?)', (request_id, reservation_id, node_id, generation, delta))
        db.execute("UPDATE node_reservations SET status='adopted' WHERE id=?", (reservation_id,))
        newly_adopted.append(request_id)
    return {'decision': 'sample_reconciled', 'adopted': sorted(newly_adopted)}
