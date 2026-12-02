"""Shrink an extent bank through an executable, recoverable move work order.

A shrink only hands out the released tail once every move of the order has
really been applied.  Before the first receipt is issued the planner proves an
actual step-by-step path: each step moves one whole movable object into a run
of pages that is completely empty *at that moment*, inside the bank, disjoint
from its source and free of leases.  A target packing that cannot be reached
from the live layout blocks the shrink instead of issuing an undeliverable
receipt.
"""
import json

from . import slab
from .store import one, rows

SCHEMA = """
CREATE TABLE IF NOT EXISTS tail_assignments(id TEXT PRIMARY KEY, bank TEXT, start INTEGER, length INTEGER, consumer TEXT);
CREATE TABLE IF NOT EXISTS shrink_orders(id TEXT PRIMARY KEY, bank TEXT, target_end INTEGER, plan TEXT, step INTEGER, status TEXT);
"""


def _snapshot(db, bank_id):
    extents = rows(db, 'SELECT * FROM page_extents WHERE bank=? ORDER BY id', (bank_id,))
    leases = rows(db, 'SELECT * FROM page_leases WHERE bank=?', (bank_id,))
    return extents, leases


def _plan_path(extents, leases, cap, bank_end):
    """Return a list of (extent_id, dest_start) moves proving the shrink.

    Returns None when no legal sequence leads to a layout inside cap.
    Only fixed extents cannot move; leased pages are permanent barriers for
    every move destination but never freeze the object sitting on them.
    """
    leased_pages = {p for lease in leases for p in range(lease['start'], lease['start'] + lease['length'])}
    # Only the fixed flag pins an object in place.  A lease never freezes the
    # object currently sitting on those pages: it merely makes the pages an
    # unusable barrier for every move destination.
    immovable = {e['id'] for e in extents if e['fixed']}
    movers = sorted((e for e in extents if e['id'] not in immovable), key=lambda e: e['id'])
    barrier_pages = set(leased_pages)
    for e in extents:
        if e['id'] in immovable:
            barrier_pages.update(range(e['start'], e['start'] + e['length']))

    start_positions = tuple(e['start'] for e in movers)
    sizes = [e['length'] for e in movers]

    # Goal: every movable extent, together with the immovable barriers, fits
    # inside cap without any overlap or leased page.
    def fits(state):
        occupied = set(barrier_pages)
        for start, size in zip(state, sizes):
            run = set(range(start, start + size))
            if run & occupied or start + size > cap:
                return False
            occupied |= run
        return True

    if fits(start_positions):
        return []
    # Depth-first, ordered by extent id then destination: the proven path keeps
    # the lowest object number moving first (A before B), which is exactly the
    # relocation order the stable-handle contract signs out.
    stack = [start_positions]
    seen = {start_positions}
    parent = {start_positions: None}
    while stack:
        state = stack.pop()
        occupied = set(barrier_pages)
        for start, size in zip(state, sizes):
            occupied.update(range(start, start + size))
        # Push branches so the lowest extent id and lowest destination are
        # popped first: A is signed out before B, matching the stable-handle
        # contract's work order.
        for index in range(len(movers) - 1, -1, -1):
            current, size = state[index], sizes[index]
            for dest in range(bank_end - size, -1, -1):
                if dest == current:
                    continue
                cells = set(range(dest, dest + size))
                # Completely empty at this moment: any occupied cell (the
                # object's own source included) makes source and destination
                # overlap or the target non-empty.
                if cells & occupied or cells & leased_pages:
                    continue
                nxt = list(state)
                nxt[index] = dest
                nxt = tuple(nxt)
                if nxt in seen:
                    continue
                seen.add(nxt)
                parent[nxt] = (state, movers[index]['id'], dest)
                if fits(nxt):
                    path = []
                    node = nxt
                    while parent[node] is not None:
                        prev, extent_id, move_dest = parent[node]
                        path.append((extent_id, move_dest))
                        node = prev
                    path.reverse()
                    return path
                stack.append(nxt)
    return None


def _apply_next(db, bank, order):
    """Re-validate live state against the next planned step and apply it.

    Returns (status, detail).  A plan that has been invalidated by another
    process (new lease, changed placement) blocks here; no stale empty page is
    treated as move authority.
    """
    plan = json.loads(order['plan'])
    step = order['step']
    extent_id, dest = plan[step]
    extent = one(db, 'SELECT * FROM page_extents WHERE bank=? AND id=?', (bank['id'], extent_id))
    if not extent:
        return 'blocked', {'reason': 'extent_missing', 'extent': extent_id}
    live_leases = rows(db, 'SELECT * FROM page_leases WHERE bank=?', (bank['id'],))
    leased_pages = {p for lease in live_leases for p in range(lease['start'], lease['start'] + lease['length'])}
    target = set(range(dest, dest + extent['length']))
    if extent['fixed']:
        return 'blocked', {'reason': 'extent_fixed', 'extent': extent_id}
    if target & leased_pages:
        return 'blocked', {'reason': 'lease_conflict', 'extent': extent_id, 'start': dest}
    if target & slab.occupied(db, bank['id']):
        return 'blocked', {'reason': 'placement_changed', 'extent': extent_id, 'start': dest}
    if not slab.move(db, bank, extent, dest):
        return 'blocked', {'reason': 'move_rejected', 'extent': extent_id, 'start': dest}
    step += 1
    if step == len(plan):
        db.execute('UPDATE page_banks SET end_page=?,revision=revision+1 WHERE id=?',
                   (order['target_end'], bank['id']))
        db.execute('UPDATE shrink_orders SET step=?,status=? WHERE id=?',
                   (step, 'complete', order['id']))
        return 'complete', None
    db.execute('UPDATE shrink_orders SET step=?,status=? WHERE id=?',
               (step, 'active', order['id']))
    return 'active', None


def _claim_tail(db, bank, command):
    start, length = command['start'], command['length']
    used = one(db, 'SELECT id FROM tail_assignments WHERE bank=? AND start+length>? AND start<?',
               (bank['id'], start, start + length))
    leased_pages = slab.leased(db, bank['id'])
    tail = set(range(start, start + length))
    open_order = one(db, "SELECT id FROM shrink_orders WHERE bank=? AND status!='complete'", (bank['id'],))
    # The tail is real only after the shrink finished: the whole suffix must be
    # inside the released region, free of leases and not already assigned.
    if (start < bank['end_page'] or length <= 0 or start + length > bank['original_end']
            or used or open_order or tail & leased_pages):
        return {'decision': 'tail_unavailable'}
    db.execute('INSERT INTO tail_assignments VALUES (?,?,?,?,?)',
               (command['id'], bank['id'], start, length, command['consumer']))
    return {'decision': 'tail_granted', 'start': start, 'length': length}


def handle(db, command):
    bank = one(db, 'SELECT * FROM page_banks WHERE id=?', (command['bank'],))
    if not bank:
        return {'decision': 'bank_denied'}
    if command['op'] == 'claim-tail':
        return _claim_tail(db, bank, command)
    if command['op'] == 'advance':
        order = one(db, 'SELECT * FROM shrink_orders WHERE id=?', (command['order'],))
        if not order or order['bank'] != bank['id']:
            return {'decision': 'order_unknown'}
        if order['status'] == 'complete':
            return {'decision': 'shrink_order_completed', 'order': order['id'],
                    'end_page': order['target_end'], 'step': order['step']}
        status, detail = _apply_next(db, bank, order)
        order = one(db, 'SELECT * FROM shrink_orders WHERE id=?', (command['order'],))
        if status == 'blocked':
            db.execute("UPDATE shrink_orders SET status='blocked' WHERE id=?", (command['order'],))
            return {'decision': 'shrink_blocked', 'order': order['id'], **detail}
        if status == 'complete':
            return {'decision': 'shrink_order_completed', 'order': order['id'],
                    'end_page': order['target_end'], 'step': order['step']}
        return {'decision': 'shrink_step_receipt', 'order': order['id'],
                'step': order['step'],
                'move': json.loads(order['plan'])[order['step'] - 1][0],
                'start': json.loads(order['plan'])[order['step'] - 1][1]}
    if command['op'] != 'shrink':
        return {'decision': 'unknown_operation'}
    cap = command['size']
    if not 0 < cap < bank['end_page']:
        return {'decision': 'shrink_denied'}
    open_order = one(db, "SELECT * FROM shrink_orders WHERE bank=? AND status!='complete'", (bank['id'],))
    if open_order:
        return {'decision': 'shrink_order_open', 'order': open_order['id'], 'status': open_order['status']}
    extents, leases = _snapshot(db, bank['id'])
    plan = _plan_path(extents, leases, cap, bank['end_page'])
    if plan is None:
        # No executable path from the live layout: keep the bank untouched and
        # never issue a tail receipt against a packing that cannot be reached.
        return {'decision': 'shrink_blocked', 'extent': None,
                'reason': 'no_executable_path', 'target_end': cap}
    order_id = command.get('id', command['event_id'])
    db.execute('INSERT INTO shrink_orders VALUES (?,?,?,?,?,?)',
               (order_id, bank['id'], cap, json.dumps(plan), 0, 'active'))
    if not plan:
        db.execute('UPDATE page_banks SET end_page=?,revision=revision+1 WHERE id=?', (cap, bank['id']))
        db.execute("UPDATE shrink_orders SET status='complete' WHERE id=?", (order_id,))
        return {'decision': 'bank_shrunk', 'end_page': cap, 'moved': []}
    order = one(db, 'SELECT * FROM shrink_orders WHERE id=?', (order_id,))
    status, detail = _apply_next(db, bank, order)
    if status == 'blocked':
        db.execute("UPDATE shrink_orders SET status='blocked' WHERE id=?", (order_id,))
        return {'decision': 'shrink_blocked', 'order': order_id, **detail}
    order = one(db, 'SELECT * FROM shrink_orders WHERE id=?', (order_id,))
    first = plan[0]
    if status == 'complete':
        return {'decision': 'shrink_order_completed', 'order': order_id,
                'end_page': cap, 'step': order['step'], 'moves': [first[0]]}
    return {'decision': 'shrink_order_opened', 'order': order_id, 'target_end': cap,
            'step': order['step'], 'total_steps': len(plan),
            'move': first[0], 'start': first[1]}
