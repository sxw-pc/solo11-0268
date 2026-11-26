from . import workload
from .store import one,rows
SCHEMA='''
CREATE TABLE IF NOT EXISTS tenant_limits(tenant TEXT PRIMARY KEY,cpu INTEGER,memory INTEGER);
CREATE TABLE IF NOT EXISTS resize_requests(id TEXT PRIMARY KEY,pod TEXT,container TEXT,uid TEXT,tenant TEXT,generation INTEGER,old_cpu INTEGER,target_cpu INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS quota_holds(id TEXT PRIMARY KEY,request TEXT,tenant TEXT,delta INTEGER,status TEXT);
''' + workload.SCHEMA
def handle(db,x):
    op=x['op']
    if op=='workload-profile':
        return workload.declare(db,x)
    if op=='limit':
        if x['cpu']<0:return {'decision':'invalid_limit'}
        db.execute('INSERT INTO tenant_limits VALUES(?,?,?) ON CONFLICT(tenant) DO UPDATE SET cpu=excluded.cpu,memory=excluded.memory',(x['tenant'],x['cpu'],x.get('memory',0)))
        return {'decision':'limit_recorded'}
    if op=='resize-propose':
        if x['old_cpu']<1 or x['target_cpu']<1:return {'decision':'invalid_target'}
        old=one(db,'SELECT MAX(generation) g FROM resize_requests WHERE container=? AND uid=?',(x['container'],x['uid']))
        if old['g'] is not None and x['generation']<=old['g']:return {'decision':'stale_request'}
        pending=one(db,"SELECT 1 FROM resize_requests WHERE container=? AND uid=? AND status IN ('proposed','held','dispatched','observing')",(x['container'],x['uid']))
        if pending:return {'decision':'conflicting_request'}
        db.execute('INSERT INTO resize_requests VALUES(?,?,?,?,?,?,?,?,?)',(x['id'],x['pod'],x['container'],x['uid'],x['tenant'],x['generation'],x['old_cpu'],x['target_cpu'],'proposed'))
        return {'decision':'resize_proposed'}
    if op=='quota-hold':
        r=one(db,'SELECT * FROM resize_requests WHERE id=?',(x['request'],))
        limit=one(db,'SELECT * FROM tenant_limits WHERE tenant=?',(r['tenant'],)) if r else None
        if not r or r['status']!='proposed' or not limit:return {'decision':'hold_denied'}
        delta=max(0,r['target_cpu']-r['old_cpu'])
        used=one(db,"SELECT COALESCE(SUM(delta),0) n FROM quota_holds WHERE tenant=? AND status='active'",(r['tenant'],))['n']
        if used+delta>limit['cpu']:return {'decision':'quota_exceeded'}
        db.execute('INSERT INTO quota_holds VALUES(?,?,?,?,?)',(x['id'],r['id'],r['tenant'],delta,'active'))
        db.execute("UPDATE resize_requests SET status='held' WHERE id=?",(r['id'],))
        return {'decision':'quota_held','delta':delta}
    if op=='cancel':
        r=one(db,'SELECT * FROM resize_requests WHERE id=?',(x['request'],))
        if not r or r['status'] not in ('proposed','held'):return {'decision':'cancel_denied'}
        db.execute("UPDATE resize_requests SET status='cancelled' WHERE id=?",(r['id'],))
        db.execute("UPDATE quota_holds SET status='released' WHERE request=?",(r['id'],))
        db.execute("UPDATE node_reservations SET status='released' WHERE request=? AND status='active'",(r['id'],))
        db.execute("UPDATE capacity_claims SET status='cancelled' WHERE request=? AND status='held'",(r['id'],))
        return {'decision':'resize_cancelled'}
    return {'decision':'unknown_operation'}
