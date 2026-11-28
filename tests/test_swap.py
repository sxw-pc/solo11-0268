import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from resizecourt.device import Device
from resizecourt.runtime import read_device
from resizecourt.store import connect, one, replay, run

ROOT = Path(__file__).resolve().parents[1]
SWAP_FIXTURE = ROOT / 'fixtures' / 'swap.json'


def swap_events(device_path):
    events = json.loads(SWAP_FIXTURE.read_text(encoding='utf-8'))
    for item in events:
        if item['input'].get('op') == 'swap-open':
            item['input']['device_path'] = str(device_path)
    return events


class SwapOrderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        self.db_path = self.folder / 'central.sqlite'
        self.device_path = self.folder / 'device.sqlite'
        self.db = connect(str(self.db_path))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def feed(self):
        return [run(self.db, item['command'], item['input'])
                for item in swap_events(self.device_path)]

    def test_borrow_contract_happy_path_decisions(self):
        results = self.feed()
        decisions = [r['decision'] for r in results]
        self.assertEqual(decisions, [
            'swap_opened',
            'staging_borrowed',
            'mask_applied', 'probe_ok',
            'mask_applied', 'probe_ok',
            'mask_applied', 'probe_ok',
            'mask_applied', 'probe_ok',
            'mask_applied', 'probe_ok',
            'staging_returned',
            'probe_ok',
            'swap_complete',
        ])
        self.assertEqual(one(self.db, "SELECT status FROM swap_orders WHERE id='swap-1'")['status'],
                         'completed')

    def test_every_intermediate_board_keeps_minimum_slots_and_exclusivity(self):
        events = swap_events(self.device_path)
        seen = []
        for item in events:
            run(self.db, item['command'], item['input'])
            if item['input']['op'] in ('mask-replace', 'swap-open'):
                board = read_device(str(self.device_path))['board']
                self.assertTrue(board['X'], 'X must keep a pair accepting probes')
                self.assertTrue(board['Y'], 'Y must keep a runnable pair')
                self.assertFalse(set(board['X']) & set(board['Y']),
                                 'physical pair shared by two running groups')
                seen.append({g: sorted(board[g]) for g in ('X', 'Y')})
        self.assertEqual(seen, [
            {'X': ['a'], 'Y': ['b']},
            {'X': ['a', 's'], 'Y': ['b']},
            {'X': ['s'], 'Y': ['b']},
            {'X': ['s'], 'Y': ['a']},
            {'X': ['b', 's'], 'Y': ['a']},
            {'X': ['b', 'c'], 'Y': ['a']},
        ])

    def test_each_probe_round_reaches_both_groups_and_final_targets(self):
        self.feed()
        rounds = [r for r in self.db.execute(
            "SELECT round_id, board_json FROM probe_rounds ORDER BY rowid").fetchall()]
        self.assertEqual(len(rounds), 6)
        for row in rounds:
            for group in ('X', 'Y'):
                self.assertTrue(one(self.db,
                    'SELECT 1 FROM probe_receipts WHERE round_id=? AND group_name=?',
                    (row['round_id'], group)))
        final = json.loads(rounds[-1]['board_json'])
        self.assertEqual(sorted(final['X']), ['b', 'c'])
        self.assertEqual(final['Y'], ['a'])
        self.assertNotIn('s', final['X'] + final['Y'])

    def test_replay_rebuilds_ledger_without_touching_the_device(self):
        self.feed()
        raw = sqlite3.connect(str(self.device_path))
        before = {name: raw.execute('SELECT * FROM ' + name).fetchall()
                  for name in ('device_masks', 'device_instructions',
                               'device_receipts', 'device_reads', 'device_ops')}
        raw.close()
        report = replay(str(self.db_path))
        self.assertTrue(report['verified'], report['divergences'])
        raw = sqlite3.connect(str(self.device_path))
        after = {name: raw.execute('SELECT * FROM ' + name).fetchall()
                 for name in ('device_masks', 'device_instructions',
                              'device_receipts', 'device_reads', 'device_ops')}
        raw.close()
        self.assertEqual(before, after, 'replay must not re-issue device writes')

    def test_probe_attribution_cannot_be_rebound(self):
        events = swap_events(self.device_path)[:4]  # open, borrow, m1, probe-0
        for item in events:
            run(self.db, item['command'], item['input'])
        # A bypass actor cannot claim a receipt under group Y's identity.
        denied = run(self.db, 'runtime', {
            'event_id': 'rebind-attempt', 'op': 'probe-send',
            'id': 'rebind-attempt', 'swap_id': 'swap-1',
            'group': 'Y', 'actor': 'bypass', 'at': 99})
        self.assertEqual(denied['decision'], 'receipt_rebind_denied')
        receipts = self.db.execute(
            'SELECT DISTINCT actor, group_name FROM probe_receipts').fetchall()
        for row in receipts:
            self.assertEqual(row['actor'], row['group_name'])

    def _scenario_through_staging(self):
        events = swap_events(self.device_path)
        for item in events[:5]:  # open, borrow, m1, probe-0, m2 -> X=[s]
            run(self.db, item['command'], item['input'])

    def _build_staging_prefix(self, folder):
        """Identical central library + device, advanced through X -> [s],
        then plant the durable old write pointing back at pair a."""
        central_path = folder / 'central.sqlite'
        device_path = folder / 'device.sqlite'
        central = connect(str(central_path))
        for item in swap_events(device_path)[:5]:
            run(central, item['command'], item['input'])
        device = Device(str(device_path))
        device.queue_write('old', 'X', ['a'])
        device.close()
        return central, device_path

    def test_two_identical_central_restart_variants_with_queued_old_write(self):
        with tempfile.TemporaryDirectory() as fa, tempfile.TemporaryDirectory() as fb:
            pa, pb = Path(fa), Path(fb)
            central_a, dev_a_path = self._build_staging_prefix(pa)
            central_b, dev_b_path = self._build_staging_prefix(pb)

            # Variant A: old already executed before the court reconnects.
            dev = Device(str(dev_a_path))
            dev.pump()
            dev.close()
            evidence_a = read_device(str(dev_a_path))  # read-only query
            self.assertEqual(evidence_a['pending'], [])
            self.assertEqual(evidence_a['board']['X'], ['a'])
            unsafe = run(central_a, 'runtime', {
                'event_id': 'm3-unsafe-a', 'op': 'mask-replace', 'id': 'm3-unsafe-a',
                'swap_id': 'swap-1', 'group': 'Y', 'mask': ['a'], 'at': 20})
            # old already landed: pair a is back under X on the real board,
            # so the immediate exclusivity check refuses to hand a to Y.
            self.assertEqual(unsafe['decision'], 'exclusivity_violated')
            # Restore the safe intermediate state before handing a away.
            self.assertEqual(run(central_a, 'runtime', {
                'event_id': 'm2b-a', 'op': 'mask-replace', 'id': 'm2b-a',
                'swap_id': 'swap-1', 'group': 'X', 'mask': ['s'], 'at': 21})['decision'],
                'mask_applied')
            self.assertEqual(run(central_a, 'runtime', {
                'event_id': 'm3-a', 'op': 'mask-replace', 'id': 'm3-a',
                'swap_id': 'swap-1', 'group': 'Y', 'mask': ['a'], 'at': 22})['decision'],
                'mask_applied')
            central_a.close()

            # Variant B: old is still queued and may land late.
            evidence_b = read_device(str(dev_b_path))  # read-only query
            self.assertEqual(len(evidence_b['pending']), 1)
            self.assertEqual(evidence_b['pending'][0]['instr_id'], 'old')
            unsafe = run(central_b, 'runtime', {
                'event_id': 'm3-unsafe-b', 'op': 'mask-replace', 'id': 'm3-unsafe-b',
                'swap_id': 'swap-1', 'group': 'Y', 'mask': ['a'], 'at': 20})
            self.assertEqual(unsafe['decision'], 'pending_write_gate')
            self.assertEqual(unsafe['blockers'][0]['instr_id'], 'old')
            # A new console business request number cannot rewrite the old entry.
            renumbered = run(central_b, 'runtime', {
                'event_id': 'm3-new-number', 'op': 'mask-replace', 'id': 'm3-new-number',
                'swap_id': 'swap-1', 'group': 'Y', 'mask': ['a'], 'at': 23})
            self.assertEqual(renumbered['decision'], 'pending_write_gate')
            # Real device isolation: retire the queued pre-epoch write.
            dev = Device(str(dev_b_path))
            fence = dev.fence()
            dev.close()
            self.assertEqual(fence['decision'], 'fenced')
            self.assertEqual(read_device(str(dev_b_path))['pending'], [])
            self.assertEqual(run(central_b, 'runtime', {
                'event_id': 'm3-b', 'op': 'mask-replace', 'id': 'm3-b',
                'swap_id': 'swap-1', 'group': 'Y', 'mask': ['a'], 'at': 24})['decision'],
                'mask_applied')
            central_b.close()

    def test_recover_drains_unknown_write_after_lost_response(self):
        self._scenario_through_staging()
        device = Device(str(self.device_path))
        device.set_fault('lost')
        device.close()
        lost = run(self.db, 'runtime', {
            'event_id': 'm3-lost', 'op': 'mask-replace', 'id': 'm3-lost',
            'swap_id': 'swap-1', 'group': 'Y', 'mask': ['a'], 'at': 30})
        self.assertEqual(lost['decision'], 'device_unreachable')
        # Scheduling must not assume the instruction finished: retry waits.
        retry = run(self.db, 'runtime', {
            'event_id': 'm3-retry', 'op': 'mask-replace', 'id': 'm3-retry',
            'swap_id': 'swap-1', 'group': 'Y', 'mask': ['a'], 'at': 31})
        self.assertEqual(retry['decision'], 'pending_write_gate')
        device = Device(str(self.device_path))
        drained = device.recover('recover-1', 'm3-lost')
        device.close()
        self.assertEqual(drained['drained']['decision'], 'applied')
        # Y actually took a after the unknown write was drained.
        self.assertEqual(read_device(str(self.device_path))['board']['Y'], ['a'])

    def test_staging_withdrawal_makes_next_mask_write_wait(self):
        # Without a borrow contract, even a legal disjoint mask touching s waits.
        self.assertEqual(run(self.db, 'capacity', {
            'event_id': 'open2', 'op': 'swap-open', 'id': 'swap-2',
            'device_path': str(self.device_path),
            'targets': {'X': ['b', 'c'], 'Y': ['a']}})['decision'], 'swap_opened')
        self.assertEqual(run(self.db, 'runtime', {
            'event_id': 'no-borrow', 'op': 'mask-replace', 'id': 'no-borrow',
            'swap_id': 'swap-2', 'group': 'X', 'mask': ['a', 's'], 'at': 1})['decision'],
            'staging_withheld')
        run(self.db, 'capacity', {'event_id': 'borrow2', 'op': 'slot-borrow',
                                  'swap_id': 'swap-2'})
        self.assertEqual(run(self.db, 'runtime', {
            'event_id': 'borrowed-move', 'op': 'mask-replace', 'id': 'borrowed-move',
            'swap_id': 'swap-2', 'group': 'X', 'mask': ['a', 's'], 'at': 2})['decision'],
            'mask_applied')
        run(self.db, 'capacity', {'event_id': 'withdraw2', 'op': 'slot-withdraw',
                                  'swap_id': 'swap-2'})
        # Final two masks are legal/disjoint, but the write must still wait.
        self.assertEqual(run(self.db, 'runtime', {
            'event_id': 'after-withdraw-s', 'op': 'mask-replace', 'id': 'after-withdraw-s',
            'swap_id': 'swap-2', 'group': 'X', 'mask': ['s'], 'at': 3})['decision'],
            'staging_withheld')
        # Writes not touching the withdrawn pair can still continue.
        self.assertEqual(run(self.db, 'runtime', {
            'event_id': 'after-withdraw-a', 'op': 'mask-replace', 'id': 'after-withdraw-a',
            'swap_id': 'swap-2', 'group': 'X', 'mask': ['a'], 'at': 4})['decision'],
            'mask_applied')

    def test_exclusivity_and_empty_mask_are_rejected_on_real_masks(self):
        run(self.db, 'capacity', {
            'event_id': 'open3', 'op': 'swap-open', 'id': 'swap-3',
            'device_path': str(self.device_path),
            'targets': {'X': ['b', 'c'], 'Y': ['a']}})
        run(self.db, 'capacity', {'event_id': 'borrow3', 'op': 'slot-borrow',
                                  'swap_id': 'swap-3'})
        # b is currently given to Y.
        self.assertEqual(run(self.db, 'runtime', {
            'event_id': 'grab-b', 'op': 'mask-replace', 'id': 'grab-b',
            'swap_id': 'swap-3', 'group': 'X', 'mask': ['a', 'b'], 'at': 1})['decision'],
            'exclusivity_violated')
        self.assertEqual(run(self.db, 'runtime', {
            'event_id': 'empty', 'op': 'mask-replace', 'id': 'empty',
            'swap_id': 'swap-3', 'group': 'X', 'mask': [], 'at': 2})['decision'],
            'empty_mask_denied')
        # Board untouched.
        self.assertEqual(read_device(str(self.device_path))['board'],
                         {'X': ['a'], 'Y': ['b']})

    def test_swap_cannot_complete_before_target_probe_and_return(self):
        events = swap_events(self.device_path)
        for item in events[:-3]:  # stop before slot-return / final probe / complete
            run(self.db, item['command'], item['input'])
        early = run(self.db, 'runtime', {
            'event_id': 'early-complete', 'op': 'swap-complete', 'id': 'early-complete',
            'swap_id': 'swap-1'})
        self.assertEqual(early['decision'], 'staging_not_returned')


if __name__ == '__main__':
    unittest.main()
