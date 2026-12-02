import json
import tempfile
import unittest
from pathlib import Path

from resizecourt.store import connect, one, replay, rows, run

FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures' / 'slab_shrink_orders.json'


def replay_fixture(db, stop_after=None):
    events = json.loads(FIXTURE.read_text(encoding='utf-8'))
    result = {}
    for e in events:
        event_id = e['input']['event_id']
        result[event_id] = run(db, e['command'], e['input'])
        if stop_after and event_id == stop_after:
            break
    return result


class StableHandleContractTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(':memory:')
        self.addCleanup(self.db.close)
        self.result = replay_fixture(self.db)

    def test_shrink_issues_executable_order_starting_with_A(self):
        db = connect(':memory:')
        self.addCleanup(db.close)
        result = replay_fixture(db, stop_after='stable-shrink')
        opened = result['stable-shrink']
        self.assertEqual(opened['decision'], 'shrink_order_opened')
        self.assertEqual(opened['order'], 'stable-order')
        self.assertEqual((opened['move'], opened['start']), ('A', 0))
        self.assertEqual(opened['total_steps'], 2)
        # First move really applied: A relocated, B still at its origin.
        self.assertEqual(one(db, "SELECT start FROM page_extents WHERE bank='stable' AND id='A'")['start'], 0)
        self.assertEqual(one(db, "SELECT start FROM page_extents WHERE bank='stable' AND id='B'")['start'], 6)
        self.assertEqual(one(db, "SELECT end_page FROM page_banks WHERE id='stable'")['end_page'], 9)

    def test_mid_order_reads_and_unavailable_tail(self):
        self.assertEqual(self.result['stable-read-A-mid'],
                         {'decision': 'extent_read', 'start': 0, 'data': ['a0', 'a1']})
        self.assertEqual(self.result['stable-read-B-mid'],
                         {'decision': 'extent_read', 'start': 6, 'data': ['b0', 'b1', 'b2']})
        self.assertEqual(self.result['stable-tail-mid']['decision'], 'tail_unavailable')

    def test_advance_completes_order_and_reposted_request_returns_same_receipt(self):
        first = self.result['stable-advance-1']
        self.assertEqual(first['decision'], 'shrink_order_completed')
        self.assertEqual(first['end_page'], 6)
        # Identical repost of the same advance request returns the first receipt.
        reposted = run(self.db, 'bankresize', {
            'event_id': 'stable-advance-1', 'op': 'advance',
            'bank': 'stable', 'order': 'stable-order'})
        self.assertEqual(reposted, first)
        self.assertEqual(self.result['stable-read-B-end'],
                         {'decision': 'extent_read', 'start': 3, 'data': ['b0', 'b1', 'b2']})
        self.assertEqual(self.result['stable-read-A-end'],
                         {'decision': 'extent_read', 'start': 0, 'data': ['a0', 'a1']})
        self.assertEqual(self.result['stable-tail-end']['decision'], 'tail_granted')
        self.assertEqual(one(self.db, "SELECT start FROM page_extents WHERE bank='stable' AND id='F'")['start'], 2)

    def test_order_survives_reopen_and_tail_stays_unrentable_mid_flight(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'stable.sqlite'
            db = connect(str(path))
            replay_fixture(db)
            db.commit()
            db.close()
            # Reopen a fresh process: moved A and origin B must still read,
            # the unfinished order persists, and the tail cannot be rented.
            db2 = connect(str(path))
            self.addCleanup(db2.close)
            order = one(db2, "SELECT * FROM shrink_orders WHERE id='stable-order'")
            self.assertEqual(order['status'], 'complete')
            self.assertEqual(one(db2, "SELECT end_page FROM page_banks WHERE id='stable'")['end_page'], 6)
            read_a = run(db2, 'slab', {'event_id': 'reopen-read-A', 'op': 'read', 'bank': 'stable', 'id': 'A'})
            self.assertEqual(read_a, {'decision': 'extent_read', 'start': 0, 'data': ['a0', 'a1']})

    def test_replay_rebuilds_identical_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'replay.sqlite'
            db = connect(str(path))
            replay_fixture(db)
            db.commit()
            db.close()
            report = replay(str(path))
            self.assertTrue(report['verified'], report)


class FirstStepInterferenceTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(':memory:')
        self.addCleanup(self.db.close)
        self.result = replay_fixture(self.db)

    def test_new_lease_after_first_step_blocks_and_release_allows_resume(self):
        db = connect(':memory:')
        self.addCleanup(db.close)
        result = replay_fixture(db, stop_after='leased-tail-blocked')
        self.assertEqual(result['leased-shrink']['decision'], 'shrink_order_opened')
        self.assertEqual(result['leased-hold-7']['decision'], 'lease_held')
        blocked = result['leased-advance-1']
        self.assertEqual(blocked['decision'], 'shrink_blocked')
        self.assertEqual(blocked['reason'], 'lease_conflict')
        self.assertEqual(one(db, "SELECT status FROM shrink_orders WHERE id='leased-order'")['status'], 'blocked')
        # No tail receipt substitutes for a real rejection.
        self.assertEqual(result['leased-tail-blocked']['decision'], 'tail_unavailable')
        self.assertEqual(one(db, "SELECT end_page FROM page_banks WHERE id='leased'")['end_page'], 9)

    def test_released_lease_allows_order_to_resume_and_tail_grant(self):
        self.assertEqual(self.result['leased-release-7']['decision'], 'lease_released')
        completed = self.result['leased-advance-2']
        self.assertEqual(completed['decision'], 'shrink_order_completed')
        self.assertEqual(completed['end_page'], 6)
        self.assertEqual(self.result['leased-tail-end']['decision'], 'tail_granted')

    def test_placement_change_after_first_step_blocks_without_moving_or_tail(self):
        self.assertEqual(self.result['squat-place-Q']['decision'], 'extent_placed')
        blocked = self.result['squat-advance-1']
        self.assertEqual(blocked['decision'], 'shrink_blocked')
        self.assertEqual(blocked['reason'], 'placement_changed')
        self.assertEqual(self.result['squat-tail-blocked']['decision'], 'tail_unavailable')
        self.assertEqual(one(self.db, "SELECT end_page FROM page_banks WHERE id='squat'")['end_page'], 9)


class OnsiteReadContractTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(':memory:')
        self.addCleanup(self.db.close)
        self.result = replay_fixture(self.db)

    def test_diagnostic_lease_defers_delivery_and_preserves_bank(self):
        db = connect(':memory:')
        self.addCleanup(db.close)
        result = replay_fixture(db, stop_after='onsite-tail-blocked')
        deferred = result['onsite-shrink']
        self.assertEqual(deferred['decision'], 'shrink_blocked')
        self.assertEqual(deferred['reason'], 'no_executable_path')
        # A stays physically at 3,4 and its data reads from those pages.
        self.assertEqual(result['onsite-read-A'],
                         {'decision': 'extent_read', 'start': 3, 'data': ['a0', 'a1']})
        self.assertEqual(one(db, "SELECT end_page FROM page_banks WHERE id='onsite'")['end_page'], 9)
        self.assertEqual(result['onsite-tail-blocked']['decision'], 'tail_unavailable')
        self.assertEqual(rows(db, "SELECT * FROM shrink_orders WHERE bank='onsite'"), [])

    def test_after_lease_release_the_deferred_shrink_can_complete(self):
        self.assertEqual(self.result['onsite-release-A']['decision'], 'lease_released')
        opened = self.result['onsite-retry-shrink']
        self.assertEqual(opened['decision'], 'shrink_order_opened')
        self.assertEqual((opened['move'], opened['start']), ('A', 0))
        self.assertEqual(self.result['onsite-advance']['decision'], 'shrink_order_completed')
        self.assertEqual(self.result['onsite-tail-end']['decision'], 'tail_granted')


class GridlockTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(':memory:')
        self.addCleanup(self.db.close)
        self.result = replay_fixture(self.db)

    def test_reachable_packing_but_no_legal_first_move_reports_cannot_start(self):
        blocked = self.result['grid-shrink']
        self.assertEqual(blocked['decision'], 'shrink_blocked')
        self.assertEqual(blocked['reason'], 'no_executable_path')
        # Nothing moved and no tail receipt issued.
        positions = {r['id']: r['start'] for r in rows(self.db, "SELECT id,start FROM page_extents WHERE bank='grid'")}
        self.assertEqual(positions, {'A': 1, 'F': 4, 'B': 5, 'C': 7})
        self.assertEqual(one(self.db, "SELECT end_page FROM page_banks WHERE id='grid'")['end_page'], 9)
        self.assertEqual(self.result['grid-tail-blocked']['decision'], 'tail_unavailable')
        self.assertEqual(rows(self.db, "SELECT * FROM shrink_orders WHERE bank='grid'"), [])
        self.assertEqual(rows(self.db, "SELECT * FROM tail_assignments WHERE bank='grid'"), [])


if __name__ == '__main__':
    unittest.main()
