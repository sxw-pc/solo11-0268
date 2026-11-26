from . import allocations
from .store import one
SCHEMA='''
CREATE TABLE IF NOT EXISTS node_capacity(id TEXT PRIMARY KEY,generation INTEGER,cpu INTEGER,allocated INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS node_reservations(id TEXT PRIMARY KEY,node TEXT,request TEXT,delta INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS capacity_claims(id TEXT PRIMARY KEY,request TEXT,node TEXT,generation INTEGER,status TEXT);
''' + allocations.SCHEMA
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
    return {'decision':'unknown_operation'}
