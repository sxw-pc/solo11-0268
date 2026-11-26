"""Deterministic offline CPU workload probe for opted-in resize requests."""
from .store import one

SCHEMA = '''
CREATE TABLE IF NOT EXISTS workload_profiles (
    request TEXT PRIMARY KEY, required INTEGER, deadline INTEGER
);
CREATE TABLE IF NOT EXISTS workload_proofs (
    id TEXT PRIMARY KEY, request TEXT, order_id TEXT, node_generation INTEGER,
    cpu INTEGER, completed INTEGER
);
'''


def declare(db, event):
    request = one(db, 'SELECT status, target_cpu FROM resize_requests WHERE id=?', (event['request'],))
    if not request or request['status'] not in ('proposed', 'held'):
        return {'decision': 'workload_profile_denied'}
    required, deadline = event['required'], event['deadline']
    if not all(type(v) is int and v > 0 for v in (required, deadline)) or required > deadline * request['target_cpu']:
        return {'decision': 'workload_profile_invalid'}
    if one(db, 'SELECT 1 FROM workload_profiles WHERE request=?', (event['request'],)):
        return {'decision': 'workload_profile_exists'}
    db.execute('INSERT INTO workload_profiles VALUES (?,?,?)', (event['request'], required, deadline))
    return {'decision': 'workload_profile_recorded'}


def probe(db, event):
    request_id = event['request']
    profile = one(db, 'SELECT * FROM workload_profiles WHERE request=?', (request_id,))
    order = one(db, 'SELECT * FROM runtime_orders WHERE id=? AND request=?', (event['order'], request_id))
    request = one(db, 'SELECT * FROM resize_requests WHERE id=?', (request_id,))
    if not profile or not order or request['status'] != 'observing' or event['uid'] != order['uid']:
        return {'decision': 'workload_probe_denied'}
    node = one(db, "SELECT * FROM node_capacity WHERE id=? AND status='active'", (order['node'],))
    claim = one(db, "SELECT * FROM capacity_claims WHERE request=? AND status='held'", (request_id,))
    if not node or not claim or node['generation'] != claim['generation']:
        return {'decision': 'workload_capacity_stale'}
    available, demand = event['available'], event['demand']
    if (type(available) is not list or type(demand) is not list or len(available) != profile['deadline']
            or len(demand) != profile['deadline'] or any(type(v) is not int or v < 0 for v in available + demand)
            or any(v > node['cpu'] for v in available) or event['cpu'] != request['target_cpu']):
        return {'decision': 'workload_probe_invalid'}
    queue = completed = 0
    for limit, arrivals in zip(available, demand):
        queue += arrivals
        work = min(queue, limit, event['cpu'])
        completed += work
        queue -= work
    if completed < profile['required']:
        return {'decision': 'workload_shortfall', 'completed': completed, 'pending': queue}
    db.execute('INSERT INTO workload_proofs VALUES (?,?,?,?,?,?)', (event['id'], request_id, order['id'], node['generation'], event['cpu'], completed))
    return {'decision': 'workload_proved', 'completed': completed, 'pending': queue}


def proves_observation(db, event, order, node):
    if not one(db, 'SELECT 1 FROM workload_profiles WHERE request=?', (order['request'],)):
        return True
    return one(db, '''
        SELECT 1 FROM workload_proofs WHERE id=? AND order_id=? AND request=? AND node_generation=? AND cpu=?
    ''', (event.get('workload_proof'), order['id'], order['request'], node['generation'], event['cpu'])) is not None
