import json
from . import allocations
from .device import Device
from .store import one
SCHEMA='''
CREATE TABLE IF NOT EXISTS node_capacity(id TEXT PRIMARY KEY,generation INTEGER,cpu INTEGER,allocated INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS node_reservations(id TEXT PRIMARY KEY,node TEXT,request TEXT,delta INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS capacity_claims(id TEXT PRIMARY KEY,request TEXT,node TEXT,generation INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS swap_orders(
    id TEXT PRIMARY KEY,device_path TEXT,board_json TEXT,target_json TEXT,
    status TEXT,opened_event TEXT);
CREATE TABLE IF NOT EXISTS slot_qualifications(
    swap_id TEXT,pair TEXT,status TEXT,event_id TEXT,
    PRIMARY KEY(swap_id,pair));
''' + allocations.SCHEMA


def _open_swap(db,x):
    prior=one(db,'SELECT * FROM swap_orders WHERE status IN (?,?)',('open','completed'))
    if prior:return {'decision':'swap_already_open','swap_id':prior['id']}
    device=Device(x['device_path'])
    try:
        evidence=device.keyed_read(f"{x['event_id']}#read")
    finally:
        device.close()
    board=evidence['board']
    if board.get('X')!=['a'] or board.get('Y')!=['b']:
        return {'decision':'board_not_initial'}
    if evidence['pending']:
        return {'decision':'device_queue_not_empty'}
    db.execute('INSERT INTO swap_orders VALUES(?,?,?,?,?,?)',
               (x['id'],x['device_path'],
                json.dumps(board,sort_keys=True),
                json.dumps(x['targets'],sort_keys=True),
                'open',x['event_id']))
    db.execute('INSERT INTO slot_qualifications VALUES(?,?,?,?)',
               (x['id'],'s','idle',x['event_id']))
    return {'decision':'swap_opened','swap_id':x['id'],
            'board':board,'pending':[],'epoch':evidence['epoch']}


def _slot_event(db,x):
    swap=one(db,'SELECT * FROM swap_orders WHERE id=?',(x['swap_id'],))
    if not swap:return {'decision':'unknown_swap'},None
    if swap['status']!='open':return {'decision':'swap_not_open'},None
    if x.get('pair','s')!='s':return {'decision':'slot_not_staging'},None
    qual=one(db,'SELECT * FROM slot_qualifications WHERE swap_id=? AND pair=?',
             (x['swap_id'],'s'))
    return None,(swap,qual)


def handle(db,x):
    op=x['op']
    if op=='allocation-sample':
        return allocations.reconcile(db,x)
    if op=='node':
        old=one(db,'SELECT * FROM node_capacity WHERE id=?',(x['id'],))
        if old and one(db,'SELECT 1 FROM allocation_samples WHERE node=?',(x['id'],)):
            return {'decision':'allocation_sample_required'}
        if old and x['generation']<=old['generation']:return {'decision':'stale_node'}
        if x['cpu']<x['allocated'] or x['allocated']<0:return {'decision':'invalid_capacity'}
        db.execute('INSERT INTO node_capacity VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET generation=excluded.generation,cpu=excluded.cpu,allocated=excluded.allocated,status=excluded.status',(x['id'],x['generation'],x['cpu'],x['allocated'],'active'))
        if old:db.execute("UPDATE capacity_claims SET status='review' WHERE node=? AND generation<>? AND status='held'",(x['id'],x['generation']))
        return {'decision':'node_recorded'}
    if op=='node-reserve':
        r=one(db,'SELECT * FROM resize_requests WHERE id=?',(x['request'],))
        n=one(db,'SELECT * FROM node_capacity WHERE id=?',(x['node'],))
        if not r or r['status']!='held' or not n or n['status']!='active':return {'decision':'reservation_denied'}
        if one(db,"SELECT 1 FROM node_reservations WHERE request=? AND status='active'",(r['id'],)):
            return {'decision':'request_already_reserved'}
        delta=max(0,r['target_cpu']-r['old_cpu'])
        used=one(db,"SELECT COALESCE(SUM(delta),0) n FROM node_reservations WHERE node=? AND status='active'",(n['id'],))['n']
        if n['cpu']-n['allocated']-used<delta:return {'decision':'node_insufficient'}
        db.execute('INSERT INTO node_reservations VALUES(?,?,?,?,?)',(x['id'],n['id'],r['id'],delta,'active'))
        db.execute('INSERT INTO capacity_claims VALUES(?,?,?,?,?)',(x['claim'],r['id'],n['id'],n['generation'],'held'))
        return {'decision':'node_reserved','remaining':n['cpu']-n['allocated']-used-delta}
    if op=='node-fail':
        n=one(db,'SELECT * FROM node_capacity WHERE id=?',(x['node'],))
        if not n:return {'decision':'unknown_node'}
        db.execute("UPDATE node_capacity SET status='offline' WHERE id=?",(n['id'],))
        db.execute("UPDATE capacity_claims SET status='review' WHERE node=? AND status='held'",(n['id'],))
        return {'decision':'node_fenced'}
    if op=='swap-open':
        return _open_swap(db,x)
    if op=='slot-borrow':
        err,state=_slot_event(db,x)
        if err:return err
        swap,qual=state
        if qual['status']!='idle':return {'decision':'staging_not_available','status':qual['status']}
        db.execute("UPDATE slot_qualifications SET status='borrowed',event_id=? WHERE swap_id=? AND pair='s'",
                   (x['event_id'],x['swap_id']))
        return {'decision':'staging_borrowed','pair':'s','status':'borrowed'}
    if op=='slot-withdraw':
        # Temporary qualification is revoked. The next runtime mask write
        # touching s must observe the withdrawn qualification and wait.
        err,state=_slot_event(db,x)
        if err:return err
        swap,qual=state
        if qual['status']=='withdrawn':
            return {'decision':'staging_withdrawn','status':'withdrawn'}
        if qual['status']!='borrowed':
            return {'decision':'withdrawal_denied','status':qual['status']}
        db.execute("UPDATE slot_qualifications SET status='withdrawn',event_id=? WHERE swap_id=? AND pair='s'",
                   (x['event_id'],x['swap_id']))
        return {'decision':'staging_withdrawn','pair':'s','status':'withdrawn'}
    if op=='slot-return':
        err,state=_slot_event(db,x)
        if err:return err
        swap,qual=state
        if qual['status']!='borrowed':
            return {'decision':'return_denied','status':qual['status']}
        db.execute("UPDATE slot_qualifications SET status='returned',event_id=? WHERE swap_id=? AND pair='s'",
                   (x['event_id'],x['swap_id']))
        return {'decision':'staging_returned','pair':'s','status':'returned'}
    return {'decision':'unknown_operation'}
