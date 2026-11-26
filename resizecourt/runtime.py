from . import workload
from .store import one
SCHEMA='''
CREATE TABLE IF NOT EXISTS runtime_orders(id TEXT PRIMARY KEY,request TEXT,node TEXT,uid TEXT,generation INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS observations(id TEXT PRIMARY KEY,request TEXT,uid TEXT,cpu INTEGER,at INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS rollback_cases(id TEXT PRIMARY KEY,request TEXT,at INTEGER,status TEXT);
'''
def handle(db,x):
    op=x['op']
    if op=='workload-probe':
        return workload.probe(db,x)
    if op=='runtime-apply':
        r=one(db,'SELECT * FROM resize_requests WHERE id=?',(x['request'],))
        c=one(db,"SELECT * FROM capacity_claims WHERE request=? AND status='held'",(x['request'],))
        reserve=one(db,"SELECT * FROM node_reservations WHERE request=? AND status='active'",(x['request'],))
        if not r or r['status']!='held' or not c or not reserve or reserve['node']!=c['node']:
            return {'decision':'apply_denied'}
        n=one(db,'SELECT * FROM node_capacity WHERE id=?',(c['node'],))
        if not n or n['generation']!=c['generation'] or n['status']!='active':return {'decision':'capacity_stale'}
        db.execute('INSERT INTO runtime_orders VALUES(?,?,?,?,?,?)',(x['id'],r['id'],c['node'],r['uid'],r['generation'],'dispatched'))
        db.execute("UPDATE resize_requests SET status='observing' WHERE id=?",(r['id'],))
        return {'decision':'apply_dispatched'}
    if op=='observe-limit':
        r=one(db,'SELECT * FROM resize_requests WHERE id=?',(x['request'],))
        order=one(db,'SELECT * FROM runtime_orders WHERE request=?',(x['request'],))
        if not r or r['status']!='observing' or not order or x['uid']!=r['uid'] or x['generation']!=r['generation']:
            return {'decision':'observation_denied'}
        claim=one(db,'SELECT * FROM capacity_claims WHERE request=?',(r['id'],))
        node=one(db,'SELECT * FROM node_capacity WHERE id=?',(order['node'],))
        if not claim or claim['status']!='held' or not node or node['status']!='active' or node['generation']!=claim['generation']:
            return {'decision':'capacity_stale'}
        if x['cpu']==r['target_cpu'] and not workload.proves_observation(db,x,order,node):
            return {'decision':'workload_unproven'}
        status='matched' if x['cpu']==r['target_cpu'] else 'mismatch'
        db.execute('INSERT INTO observations VALUES(?,?,?,?,?,?)',(x['id'],r['id'],x['uid'],x['cpu'],x['at'],status))
        if status=='matched':
            db.execute("UPDATE resize_requests SET status='effective' WHERE id=?",(r['id'],))
            db.execute("UPDATE capacity_claims SET status='consumed' WHERE request=?",(r['id'],))
        return {'decision':'resize_effective' if status=='matched' else 'limit_mismatch'}
    if op=='rollback':
        r=one(db,'SELECT * FROM resize_requests WHERE id=?',(x['request'],))
        if not r or r['status']!='observing':return {'decision':'rollback_denied'}
        db.execute('INSERT INTO rollback_cases VALUES(?,?,?,?)',(x['id'],r['id'],x['at'],'pending'))
        db.execute("UPDATE resize_requests SET status='rolling_back' WHERE id=?",(r['id'],))
        return {'decision':'rollback_pending'}
    if op=='rollback-observe':
        case=one(db,'SELECT * FROM rollback_cases WHERE id=?',(x['case'],))
        r=one(db,'SELECT * FROM resize_requests WHERE id=?',(case['request'],)) if case else None
        if not r or case['status']!='pending' or r['status']!='rolling_back' or x['uid']!=r['uid'] or x['cpu']!=r['old_cpu']:
            return {'decision':'rollback_unproven'}
        db.execute("UPDATE rollback_cases SET status='done' WHERE id=?",(case['id'],))
        db.execute("UPDATE resize_requests SET status='rolled_back' WHERE id=?",(r['id'],))
        db.execute("UPDATE node_reservations SET status='released' WHERE request=?",(r['id'],))
        db.execute("UPDATE quota_holds SET status='released' WHERE request=?",(r['id'],))
        return {'decision':'rollback_complete'}
    return {'decision':'unknown_operation'}
