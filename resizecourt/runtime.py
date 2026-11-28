import json
from .device import Device, DeviceLost, PAIRS, PENDING_STATES
from .store import one
SCHEMA='''
CREATE TABLE IF NOT EXISTS runtime_orders(id TEXT PRIMARY KEY,request TEXT,node TEXT,uid TEXT,generation INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS observations(id TEXT PRIMARY KEY,request TEXT,uid TEXT,cpu INTEGER,at INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS rollback_cases(id TEXT PRIMARY KEY,request TEXT,at INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS mask_instructions(
    id TEXT PRIMARY KEY,swap_id TEXT,group_name TEXT,mask_json TEXT,
    device_instr TEXT,state TEXT,at INTEGER);
CREATE TABLE IF NOT EXISTS probe_rounds(
    round_id TEXT PRIMARY KEY,swap_id TEXT,board_json TEXT,status TEXT);
CREATE TABLE IF NOT EXISTS probe_receipts(
    round_id TEXT,group_name TEXT,pair TEXT,actor TEXT,
    PRIMARY KEY(round_id,group_name,pair));
'''


def _open_swap(db):
    return one(db,"SELECT * FROM swap_orders WHERE status='open'")


def _device(swap):
    return Device(swap['device_path'])


def read_device(path, token=None):
    """Live read-only evidence, available outside the write ledger."""
    device=Device(path)
    try:
        return device.keyed_read(token) if token else device.read_board()
    finally:
        device.close()


def _pending_gate(pending, board, group, new_mask):
    """Prove every instruction that can still reach the device stays
    compatible with the prospective board. Any queued/unknown instruction
    blocks a fresh replacement: scheduling must never assume an unanswered
    write finished just because the current read looks right."""
    prospective=dict(board)
    prospective[group]=sorted(new_mask)
    blockers=[]
    for instr in pending:
        other='Y' if instr['group']=='X' else 'X'
        collision=not instr['mask'] or set(instr['mask']) & set(prospective[other])
        same_group_rewrite=instr['group']==group and set(instr['mask'])!=set(new_mask)
        # Equal-mask same-group pending writes also block: a second
        # replacement would race an instruction whose outcome is unknown.
        duplicate=instr['group']==group and set(instr['mask'])==set(new_mask)
        if collision or same_group_rewrite or duplicate:
            blockers.append({'instr_id':instr['instr_id'],'group':instr['group'],
                             'mask':instr['mask'],'state':instr['state']})
    return blockers


def _mask_replace(db,x):
    swap=_open_swap(db)
    if not swap:return {'decision':'no_open_swap'}
    group=x['group']
    if group not in ('X','Y'):return {'decision':'unknown_group'}
    new_mask=sorted(set(x['mask']))
    if not new_mask:return {'decision':'empty_mask_denied'}
    if any(pair not in PAIRS for pair in new_mask):
        return {'decision':'unknown_pair'}
    qual=one(db,'SELECT * FROM slot_qualifications WHERE swap_id=? AND pair=?',
             (swap['id'],'s'))
    if 's' in new_mask and (not qual or qual['status']!='borrowed'):
        return {'decision':'staging_withheld','status':qual['status'] if qual else None}
    device=_device(swap)
    try:
        evidence=device.keyed_read(f"{x['event_id']}#read")
        board=evidence['board']
        pending=evidence['pending']
        other='Y' if group=='X' else 'X'
        # Only one group may be modified per instruction.
        if group in board and board[group]==new_mask:
            return {'decision':'mask_unchanged','board':board}
        # Minimum runnable pairs per group, verified on the real masks.
        if len(new_mask)<1:
            return {'decision':'minimum_slot_violation','group':group}
        # Future reachability first: an instruction that can still reach the
        # device may re-take a pair that the current read shows as free.
        blockers=_pending_gate(pending,board,group,new_mask)
        if blockers:
            return {'decision':'pending_write_gate','blockers':blockers,
                    'board':board,'pending':pending}
        # Exclusivity against the other group's real allowed pairs.
        if set(new_mask) & set(board[other]):
            return {'decision':'exclusivity_violated','other_mask':board[other]}
        try:
            outcome=device.replace(x['event_id'],group,new_mask)
        except DeviceLost:
            # No device answer: the court must not infer that the old
            # instruction finished from reservations or the current read.
            return {'decision':'device_unreachable','instr_id':x['event_id']}
    finally:
        device.close()
    if outcome['decision']!='applied':
        return {'decision':'device_pair_conflict','device':outcome}
    db.execute('INSERT INTO mask_instructions VALUES(?,?,?,?,?,?,?)',
               (x['id'],swap['id'],group,json.dumps(new_mask,sort_keys=True),
                x['event_id'],'applied',x.get('at',0)))
    return {'decision':'mask_applied','group':group,'mask':new_mask,
            'before':outcome['before'],'after':outcome['after'],
            'epoch':outcome['epoch']}


def _probe_send(db,x):
    swap=_open_swap(db)
    if not swap:return {'decision':'no_open_swap'}
    # Existing success results and the group that owns them cannot be rebound.
    if x.get('actor') and x['actor']!=x['group']:
        return {'decision':'receipt_rebind_denied','group':x['group'],
                'actor':x['actor']}
    device=_device(swap)
    try:
        device.keyed_read(f"{x['event_id']}#read")
        result=device.probe(x['event_id'])
    finally:
        device.close()
    board=result['board']
    db.execute('INSERT INTO probe_rounds VALUES(?,?,?,?)',
               (x['event_id'],swap['id'],
                json.dumps(board,sort_keys=True),result['decision']))
    for receipt in result['receipts']:
        db.execute('INSERT OR IGNORE INTO probe_receipts VALUES(?,?,?,?)',
                   (x['event_id'],receipt['group'],receipt['pair'],receipt['actor']))
    counts={g:sum(1 for r in result['receipts'] if r['group']==g)
            for g in ('X','Y')}
    return {'decision':result['decision'],'round_id':x['event_id'],
            'board':board,'receipt_counts':counts}


def _swap_complete(db,x):
    swap=_open_swap(db)
    if not swap:return {'decision':'no_open_swap'}
    targets=json.loads(swap['target_json'])
    device=_device(swap)
    try:
        evidence=device.keyed_read(f"{x['event_id']}#read")
    finally:
        device.close()
    board=evidence['board']
    if any(sorted(board.get(g,()))!=sorted(targets.get(g,())) for g in ('X','Y')):
        return {'decision':'target_not_reached','board':board,'targets':targets}
    if evidence['pending']:
        return {'decision':'pending_write_gate','pending':evidence['pending']}
    # Final probe must have run against the actual target masks.
    last=one(db,'SELECT * FROM probe_rounds WHERE swap_id=? ORDER BY rowid DESC',
             (swap['id'],))
    if not last or last['status']!='probe_ok' or \
            json.loads(last['board_json'])!=board:
        return {'decision':'final_probe_missing','board':board}
    for group in ('X','Y'):
        if not one(db,'SELECT 1 FROM probe_receipts WHERE round_id=? AND group_name=?',
                   (last['round_id'],group)):
            return {'decision':'final_probe_missing','group':group}
    qual=one(db,'SELECT * FROM slot_qualifications WHERE swap_id=? AND pair=?',
             (swap['id'],'s'))
    if 's' in board['X'] or 's' in board['Y'] or qual['status'] not in ('returned','idle'):
        return {'decision':'staging_not_returned'}
    db.execute("UPDATE swap_orders SET status='completed' WHERE id=?",(swap['id'],))
    return {'decision':'swap_complete','board':board,'round_id':last['round_id']}


def handle(db,x):
    op=x['op']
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
    if op=='mask-replace':
        return _mask_replace(db,x)
    if op=='probe-send':
        return _probe_send(db,x)
    if op=='swap-complete':
        return _swap_complete(db,x)
    return {'decision':'unknown_operation'}
