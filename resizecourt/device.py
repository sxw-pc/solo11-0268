"""Synthetic persistent CPU-mask device: an independent durable library.

The device is deliberately separate from the control-plane SQLite ledger.
It owns the *real* group masks, a durable instruction queue whose writes
survive disconnects, epoch fencing (real device isolation) and probe
receipts with immutable attribution.

The court is only allowed three physical moves against this library:
read the real board, replace one group mask at a time, and run one probe
round. Every call carries a client-generated idempotency token, so a
ledger replay gets back the recorded evidence instead of mutating the
device a second time.
"""
import json
import sqlite3

PAIRS = ('a', 'b', 'c', 's')
GROUPS = ('X', 'Y')
INITIAL_BOARD = {'X': ['a'], 'Y': ['b']}
# Instruction states that can still reach the mask in the future.
PENDING_STATES = ('queued', 'unknown')
TERMINAL_STATES = ('applied', 'fenced', 'conflict')


class DeviceError(RuntimeError):
    pass


class DeviceLost(DeviceError):
    """Raised when the response vanished after the write entered the queue."""


_SCHEMA = '''
CREATE TABLE IF NOT EXISTS device_meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS device_masks(
    group_name TEXT PRIMARY KEY, mask_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS device_instructions(
    instr_id TEXT PRIMARY KEY, seq INTEGER, group_name TEXT, mask_json TEXT,
    epoch INTEGER, state TEXT, result_json TEXT);
CREATE TABLE IF NOT EXISTS device_reads(token TEXT PRIMARY KEY, snapshot_json TEXT);
CREATE TABLE IF NOT EXISTS device_ops(token TEXT PRIMARY KEY, result_json TEXT);
CREATE TABLE IF NOT EXISTS device_probe_rounds(
    round_id TEXT PRIMARY KEY, board_json TEXT, result_json TEXT);
CREATE TABLE IF NOT EXISTS device_receipts(
    receipt_id TEXT PRIMARY KEY, round_id TEXT, group_name TEXT,
    actor TEXT, pair TEXT, ok INTEGER);
'''


class Device:
    def __init__(self, path):
        self.path = path
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA busy_timeout=5000')
        self.db.executescript(_SCHEMA)
        # The fault switch is persisted: a disconnect/reopen must not erase
        # the fact that a reply was lost after the write entered the queue.
        if not self._meta('ready'):
            for group, mask in INITIAL_BOARD.items():
                self.db.execute('INSERT INTO device_masks VALUES(?,?)',
                                (group, json.dumps(mask)))
            self._meta('epoch', '0')
            self._meta('seq', '0')
            self._meta('fault', '')
            self._meta('ready', '1')

    def set_fault(self, mode):
        self._meta('fault', mode or '')

    def close(self):
        self.db.close()

    def _meta(self, key, value=None):
        if value is not None:
            self.db.execute('INSERT INTO device_meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, str(value)))
            return value
        row = self.db.execute('SELECT value FROM device_meta WHERE key=?', (key,)).fetchone()
        return row['value'] if row else None

    @property
    def epoch(self):
        return int(self._meta('epoch'))

    def _board(self):
        return {r['group_name']: json.loads(r['mask_json'])
                for r in self.db.execute('SELECT * FROM device_masks ORDER BY group_name')}

    def _pending(self):
        rows = self.db.execute(
            'SELECT * FROM device_instructions WHERE state IN (?,?) ORDER BY seq',
            PENDING_STATES).fetchall()
        return [{'instr_id': r['instr_id'], 'group': r['group_name'],
                 'mask': json.loads(r['mask_json']), 'state': r['state']}
                for r in rows]

    def read_board(self):
        """Live, un-tokenized, strictly read-only view of the real device."""
        return {'board': self._board(), 'epoch': self.epoch,
                'pending': self._pending()}

    def keyed_read(self, token):
        """Idempotent evidence read: first call snapshots reality, later
        calls with the same token return that snapshot unchanged."""
        row = self.db.execute('SELECT snapshot_json FROM device_reads WHERE token=?', (token,)).fetchone()
        if row:
            return json.loads(row['snapshot_json'])
        snapshot = self.read_board()
        self.db.execute('INSERT INTO device_reads VALUES(?,?)',
                        (token, json.dumps(snapshot, sort_keys=True)))
        return snapshot

    def _finish(self, row, state, result):
        self.db.execute(
            'UPDATE device_instructions SET state=?, result_json=? WHERE instr_id=?',
            (state, json.dumps(result, sort_keys=True), row['instr_id']))
        return result

    def _apply_row(self, row):
        board = self._board()
        mask = json.loads(row['mask_json'])
        base = {'instr_id': row['instr_id'], 'group': row['group_name'], 'mask': mask}
        if row['epoch'] < self.epoch:
            return self._finish(row, 'fenced', dict(base, decision='fenced'))
        if not mask:
            return self._finish(row, 'conflict', dict(base, decision='empty_mask'))
        if any(pair not in PAIRS for pair in mask):
            return self._finish(row, 'conflict', dict(base, decision='unknown_pair'))
        other = 'Y' if row['group_name'] == 'X' else 'X'
        if set(mask) & set(board[other]):
            return self._finish(row, 'conflict', dict(base, decision='pair_conflict',
                                                      other_mask=board[other]))
        before = board[row['group_name']]
        self.db.execute('UPDATE device_masks SET mask_json=? WHERE group_name=?',
                        (json.dumps(mask), row['group_name']))
        return self._finish(row, 'applied', dict(
            base, decision='applied', before=before,
            after=self._board()[row['group_name']], epoch=self.epoch))

    def pump(self):
        """Apply every instruction that can still reach the masks."""
        results = []
        rows = self.db.execute(
            'SELECT * FROM device_instructions WHERE state IN (?,?) ORDER BY seq',
            PENDING_STATES).fetchall()
        for row in rows:
            results.append(self._apply_row(row))
        return results

    def queue_write(self, instr_id, group, mask):
        """Plant a durable replacement instruction (e.g. the queued old write)."""
        if group not in GROUPS or any(pair not in PAIRS for pair in mask):
            raise DeviceError('bad instruction')
        seq = int(self._meta('seq')) + 1
        self._meta('seq', seq)
        self.db.execute(
            'INSERT INTO device_instructions VALUES(?,?,?,?,?,?,?)',
            (instr_id, seq, group, json.dumps(sorted(mask)), self.epoch,
             'queued', None))
        return {'instr_id': instr_id, 'state': 'queued', 'seq': seq}

    def replace(self, token, group, mask):
        """Single-group replacement, idempotent on token."""
        existing = self.db.execute(
            'SELECT * FROM device_instructions WHERE instr_id=?', (token,)).fetchone()
        if existing:
            return json.loads(existing['result_json'])
        mask = sorted(set(mask))
        self.queue_write(token, group, mask)
        if self._meta('fault') == 'lost':
            row = self.db.execute(
                'SELECT * FROM device_instructions WHERE instr_id=?', (token,)).fetchone()
            result = {'instr_id': token, 'group': group, 'mask': mask,
                      'decision': 'device_unreachable'}
            self._finish(row, 'unknown', result)
            self._meta('fault', '')
            raise DeviceLost(token)
        row = self.db.execute(
            'SELECT * FROM device_instructions WHERE instr_id=?', (token,)).fetchone()
        return self._apply_row(row)

    def recover(self, token, old_id):
        """Drain an unknown/queued prior write under a new idempotency token."""
        row = self.db.execute('SELECT * FROM device_ops WHERE token=?', (token,)).fetchone()
        if row:
            return json.loads(row['result_json'])
        old = self.db.execute(
            'SELECT * FROM device_instructions WHERE instr_id=?', (old_id,)).fetchone()
        drained = self._apply_row(old) if old and old['state'] in PENDING_STATES else None
        result = {'decision': 'recovered', 'drained': drained,
                  'board': self._board(), 'epoch': self.epoch}
        self.db.execute('INSERT INTO device_ops VALUES(?,?)',
                        (token, json.dumps(result, sort_keys=True)))
        return result

    def fence(self):
        """Real device isolation: retire every pending pre-epoch write."""
        epoch = self.epoch + 1
        self._meta('epoch', epoch)
        rows = self.db.execute(
            'SELECT * FROM device_instructions WHERE state IN (?,?)',
            PENDING_STATES).fetchall()
        for row in rows:
            if row['epoch'] < epoch:
                self._finish(row, 'fenced',
                             {'instr_id': row['instr_id'], 'group': row['group_name'],
                              'mask': json.loads(row['mask_json']), 'decision': 'fenced'})
        return {'decision': 'fenced', 'epoch': epoch}

    def probe(self, round_id):
        """One real probe round against the actual masks; receipts are
        insert-only and attributed to the group that actually answers."""
        row = self.db.execute(
            'SELECT * FROM device_probe_rounds WHERE round_id=?', (round_id,)).fetchone()
        if row:
            return json.loads(row['result_json'])
        board = self._board()
        receipts = []
        for group in GROUPS:
            for pair in board[group]:
                receipt = {'round_id': round_id, 'group': group,
                           'actor': group, 'pair': pair, 'ok': 1}
                receipts.append(receipt)
                self.db.execute(
                    'INSERT INTO device_receipts VALUES(?,?,?,?,?,?)',
                    (f'{round_id}:{group}:{pair}', round_id, group, group, pair, 1))
        ok = all(board[group] for group in GROUPS)
        result = {'decision': 'probe_ok' if ok else 'probe_failed',
                  'board': board, 'receipts': receipts}
        self.db.execute('INSERT INTO device_probe_rounds VALUES(?,?,?)',
                        (round_id, json.dumps(board, sort_keys=True),
                         json.dumps(result, sort_keys=True)))
        return result
